import datetime as dt
import decimal
import json
import os
import uuid
from itertools import combinations
from typing import Any

import networkx as nx
import vertexai
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from google.api_core.client_options import ClientOptions
from google.api_core.exceptions import GoogleAPIError, NotFound
from google.cloud import bigquery
from google.cloud import documentai
from google.cloud import storage
from pydantic import BaseModel
from vertexai.generative_models import GenerationConfig, GenerativeModel


app = FastAPI(title="OrgPulse API", version="1.1")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Cloud Run automatically sets GOOGLE_CLOUD_PROJECT. The hardcoded fallback
# keeps local/demo runs pointed at the hackathon project.
PROJECT_ID = os.getenv("PROJECT_ID") or os.getenv("GOOGLE_CLOUD_PROJECT") or "project-9a0b7283-a970-4dc8-812"
DATASET_ID = os.getenv("DATASET_ID", "orgpulse_analytics")
BQ_LOCATION = os.getenv("BQ_LOCATION", "asia-south1")
RAW_RESUME_BUCKET = os.getenv("RAW_RESUME_BUCKET", f"{PROJECT_ID}-raw-resumes")
DOCUMENT_AI_LOCATION = os.getenv("DOCUMENT_AI_LOCATION", "us")
DOCUMENT_AI_PROCESSOR_ID = os.getenv("DOCUMENT_AI_PROCESSOR_ID", "")
VERTEX_LOCATION = os.getenv("VERTEX_LOCATION", "us-central1")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-1.5-flash")
TABLES_READY = False

PRIORITY_OPTIONS = {"critical", "high", "medium", "low"}
URGENCY_OPTIONS = {"immediate", "urgent", "normal", "low"}
STATUS_OPTIONS = {"open", "assigned", "in_progress", "blocked", "completed", "cancelled"}


FALLBACK_EMPLOYEE_PROFILES = {
    "E001": {"skills": ["Flutter", "Dart", "Firebase", "GCP"], "burnout_risk": 0.35},
    "E002": {"skills": ["Python", "BigQuery", "SQL", "ETL"], "burnout_risk": 0.45},
    "E003": {"skills": ["Python", "ML", "Optimization", "TensorFlow"], "burnout_risk": 0.60},
    "E004": {"skills": ["Node.js", "Python", "GCP", "Backend"], "burnout_risk": 0.85},
    "E005": {"skills": ["Product Management", "Agile", "Jira"], "burnout_risk": 0.50},
}


class AllocationResult(BaseModel):
    task_id: str
    task_title: str
    assigned_to: str
    employee_name: str
    resource_fit_score: int
    reason: str


class EmployeeCreate(BaseModel):
    employee_id: str | None = None
    name: str
    role: str
    team: str
    email: str | None = None
    manager_id: str | None = None
    weekly_capacity_hours: float = 40
    current_assigned_hours: float = 0
    skills: list[str] = []
    domains: list[str] = []
    seniority: str | None = None
    experience_years: int | None = None
    strengths: list[str] = []


class TaskCreate(BaseModel):
    task_id: str | None = None
    title: str
    description: str = ""
    required_skills: list[str] = []
    estimated_hours: float = 1
    priority: str = "medium"
    urgency: str | None = None
    deadline_days: int | None = None
    status: str = "open"


class CommitmentCreate(BaseModel):
    commitment_id: str | None = None
    employee_id: str
    task_id: str | None = None
    title: str
    description: str = ""
    hours_per_week: float = 0
    priority: str = "medium"
    status: str = "active"
    start_date: str | None = None
    due_date: str | None = None


class RecommendationRequest(BaseModel):
    task: TaskCreate
    save_task: bool = True
    top_n: int = 5


class AssignTaskRequest(BaseModel):
    employee_id: str
    commitment_hours: float | None = None
    status: str = "assigned"


class AssignTeamRequest(BaseModel):
    employee_ids: list[str]
    commitment_hours_per_person: float | None = None
    status: str = "assigned"


def bq_client() -> bigquery.Client:
    return bigquery.Client(project=PROJECT_ID, location=BQ_LOCATION)


def run_ddl(sql: str) -> None:
    try:
        bq_client().query(sql).result()
    except GoogleAPIError as exc:
        raise HTTPException(status_code=500, detail=f"BigQuery DDL failed: {exc}") from exc


def ensure_tables() -> None:
    employees_table = table_name("employees")
    tasks_table = table_name("tasks")
    interactions_table = table_name("interactions")
    profiles_table = table_name("employee_profiles")
    commitments_table = table_name("commitments")
    assignments_table = table_name("task_assignments")
    health_table = table_name("org_health_metrics")
    uploads_table = table_name("resume_uploads")

    run_ddl(
        f"""
        CREATE TABLE IF NOT EXISTS `{employees_table}` (
          employee_id STRING NOT NULL,
          name STRING,
          role STRING,
          team STRING,
          weekly_capacity_hours FLOAT64,
          current_assigned_hours FLOAT64,
          skills STRING,
          domains STRING,
          seniority STRING,
          experience_years INT64,
          strengths STRING,
          created_at TIMESTAMP,
          updated_at TIMESTAMP
        )
        """
    )
    for column in [
        "email STRING",
        "manager_id STRING",
        "skills STRING",
        "domains STRING",
        "seniority STRING",
        "experience_years INT64",
        "strengths STRING",
        "created_at TIMESTAMP",
        "updated_at TIMESTAMP",
    ]:
        run_ddl(f"ALTER TABLE `{employees_table}` ADD COLUMN IF NOT EXISTS {column}")

    run_ddl(
        f"""
        CREATE TABLE IF NOT EXISTS `{tasks_table}` (
          task_id STRING NOT NULL,
          title STRING,
          description STRING,
          required_skills STRING,
          estimated_hours FLOAT64,
          priority STRING,
          deadline_days INT64,
          status STRING,
          created_at TIMESTAMP,
          updated_at TIMESTAMP
        )
        """
    )
    for column in [
        "urgency STRING",
        "status STRING",
        "created_at TIMESTAMP",
        "updated_at TIMESTAMP",
    ]:
        run_ddl(f"ALTER TABLE `{tasks_table}` ADD COLUMN IF NOT EXISTS {column}")

    run_ddl(
        f"""
        CREATE TABLE IF NOT EXISTS `{interactions_table}` (
          source_employee_id STRING,
          target_employee_id STRING,
          channel STRING,
          timestamp TIMESTAMP,
          weight FLOAT64,
          after_hours BOOL
        )
        """
    )
    run_ddl(
        f"""
        CREATE TABLE IF NOT EXISTS `{profiles_table}` (
          employee_id STRING NOT NULL,
          skills STRING,
          domains STRING,
          seniority STRING,
          experience_years INT64,
          strengths STRING,
          resume_summary STRING,
          created_at TIMESTAMP
        )
        """
    )
    for column in [
        "resume_summary STRING",
        "created_at TIMESTAMP",
    ]:
        run_ddl(f"ALTER TABLE `{profiles_table}` ADD COLUMN IF NOT EXISTS {column}")

    run_ddl(
        f"""
        CREATE TABLE IF NOT EXISTS `{commitments_table}` (
          commitment_id STRING NOT NULL,
          employee_id STRING NOT NULL,
          task_id STRING,
          title STRING,
          description STRING,
          hours_per_week FLOAT64,
          priority STRING,
          status STRING,
          start_date DATE,
          due_date DATE,
          created_at TIMESTAMP,
          updated_at TIMESTAMP
        )
        """
    )
    run_ddl(f"ALTER TABLE `{commitments_table}` ADD COLUMN IF NOT EXISTS task_id STRING")
    run_ddl(
        f"""
        CREATE TABLE IF NOT EXISTS `{assignments_table}` (
          task_id STRING,
          employee_id STRING,
          score INT64,
          reason STRING,
          created_at TIMESTAMP
        )
        """
    )
    run_ddl(
        f"""
        CREATE TABLE IF NOT EXISTS `{health_table}` (
          employee_id STRING,
          burnout_risk FLOAT64,
          capacity_index INT64,
          centrality_score FLOAT64,
          created_at TIMESTAMP
        )
        """
    )
    run_ddl(
        f"""
        CREATE TABLE IF NOT EXISTS `{uploads_table}` (
          upload_id STRING NOT NULL,
          employee_id STRING,
          file_name STRING,
          gcs_uri STRING,
          processing_status STRING,
          message STRING,
          created_at TIMESTAMP
        )
        """
    )


def ensure_tables_once() -> None:
    global TABLES_READY
    if TABLES_READY:
        return
    ensure_tables()
    TABLES_READY = True


def table_name(table_id: str) -> str:
    return f"{PROJECT_ID}.{DATASET_ID}.{table_id}"


def json_safe(value: Any) -> Any:
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value)
    return value


def row_to_dict(row: bigquery.table.Row) -> dict[str, Any]:
    return {key: json_safe(value) for key, value in dict(row.items()).items()}


def query_records(sql: str) -> list[dict[str, Any]]:
    try:
        rows = bq_client().query(sql).result()
        return [row_to_dict(row) for row in rows]
    except GoogleAPIError as exc:
        raise HTTPException(status_code=500, detail=f"BigQuery query failed: {exc}") from exc


def query_records_with_params(
    sql: str,
    params: list[bigquery.ScalarQueryParameter],
) -> list[dict[str, Any]]:
    try:
        job_config = bigquery.QueryJobConfig(query_parameters=params)
        rows = bq_client().query(sql, job_config=job_config).result()
        return [row_to_dict(row) for row in rows]
    except GoogleAPIError as exc:
        raise HTTPException(status_code=500, detail=f"BigQuery query failed: {exc}") from exc


def table_records(table_id: str, limit: int = 100) -> list[dict[str, Any]]:
    ensure_tables_once()
    sql = f"SELECT * FROM `{table_name(table_id)}` LIMIT {limit}"
    return query_records(sql)


def parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"true", "1", "yes", "y"}


def parse_number(value: Any, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_skill_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed if str(item).strip()]
    except json.JSONDecodeError:
        pass
    return [item.strip() for item in text.split(",") if item.strip()]


def skills_to_storage(skills: list[str] | str | None) -> str:
    if skills is None:
        return "[]"
    if isinstance(skills, str):
        return json.dumps(parse_skill_list(skills))
    return json.dumps([str(skill).strip() for skill in skills if str(skill).strip()])


def new_id(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:8].upper()}"


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def normalize_date(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return dt.date.fromisoformat(value[:10]).isoformat()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid date '{value}'. Use YYYY-MM-DD.") from exc


def normalize_option(value: str | None, allowed: set[str], field_name: str, default: str) -> str:
    normalized = str(value or default).strip().lower()
    if normalized not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {field_name} '{value}'. Allowed values: {', '.join(sorted(allowed))}.",
        )
    return normalized


def deadline_to_due_date(deadline_days: Any) -> str | None:
    days = parse_number(deadline_days, -1)
    if days < 0:
        return None
    return (dt.date.today() + dt.timedelta(days=int(round(days)))).isoformat()


def commitment_is_active(commitment: dict[str, Any]) -> bool:
    status = str(commitment.get("status") or "active").lower()
    if status in {"done", "completed", "cancelled", "canceled", "inactive"}:
        return False
    due_date = commitment.get("due_date")
    if isinstance(due_date, str) and due_date:
        try:
            return dt.date.fromisoformat(due_date[:10]) >= dt.date.today()
        except ValueError:
            return True
    if isinstance(due_date, dt.date):
        return due_date >= dt.date.today()
    return True


def commitment_loads(commitments: list[dict[str, Any]]) -> dict[str, float]:
    loads: dict[str, float] = {}
    for commitment in commitments:
        if not commitment_is_active(commitment):
            continue
        employee_id = str(commitment.get("employee_id"))
        loads[employee_id] = loads.get(employee_id, 0.0) + parse_number(commitment.get("hours_per_week"))
    return loads


def employee_skills(employee: dict[str, Any]) -> list[str]:
    profile = FALLBACK_EMPLOYEE_PROFILES.get(str(employee.get("employee_id")), {})
    skills = parse_skill_list(employee.get("skills"))
    if skills:
        return skills
    return profile.get("skills", [])


def employee_display_team(employee: dict[str, Any]) -> str:
    return str(employee.get("team") or employee.get("department") or "")


def interaction_source(interaction: dict[str, Any]) -> str | None:
    return interaction.get("source_employee_id") or interaction.get("sender_id")


def interaction_target(interaction: dict[str, Any]) -> str | None:
    return interaction.get("target_employee_id") or interaction.get("receiver_id")


def interaction_channel(interaction: dict[str, Any]) -> str:
    return str(interaction.get("channel") or interaction.get("type") or "").lower()


def compute_org_health(
    employees: list[dict[str, Any]],
    interactions: list[dict[str, Any]],
    commitments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    graph = nx.DiGraph()
    loads = commitment_loads(commitments or [])

    for employee in employees:
        employee_id = str(employee.get("employee_id"))
        assigned_hours = parse_number(employee.get("current_assigned_hours")) + loads.get(employee_id, 0.0)
        graph.add_node(
            employee_id,
            name=employee.get("name", employee_id),
            assigned=assigned_hours,
            capacity=parse_number(employee.get("weekly_capacity_hours"), 40.0),
        )

    for interaction in interactions:
        source = interaction_source(interaction)
        target = interaction_target(interaction)
        if not source or not target:
            continue
        graph.add_edge(
            str(source),
            str(target),
            weight=parse_number(interaction.get("weight"), 1.0),
            channel=interaction_channel(interaction),
            after_hours=parse_bool(interaction.get("after_hours")),
        )

    if graph.number_of_nodes() > 1 and graph.number_of_edges() > 0:
        centrality = nx.betweenness_centrality(graph, weight="weight", normalized=True)
    else:
        centrality = {node: 0.0 for node in graph.nodes}

    employee_metrics = []
    for employee in employees:
        employee_id = str(employee.get("employee_id"))
        assigned = parse_number(employee.get("current_assigned_hours")) + loads.get(employee_id, 0.0)
        capacity = parse_number(employee.get("weekly_capacity_hours"), 40.0)
        workload_ratio = min(1.5, assigned / capacity) if capacity else 0.0

        related_interactions = [
            item
            for item in interactions
            if str(interaction_source(item)) == employee_id or str(interaction_target(item)) == employee_id
        ]
        total_interactions = len(related_interactions)
        after_hours_ratio = (
            sum(1 for item in related_interactions if parse_bool(item.get("after_hours"))) / total_interactions
            if total_interactions
            else 0.0
        )
        meeting_load = (
            sum(1 for item in related_interactions if interaction_channel(item) in {"meet", "meeting", "calendar"})
            / total_interactions
            if total_interactions
            else 0.0
        )

        centrality_score = centrality.get(employee_id, 0.0)
        burnout_risk = min(
            1.0,
            (0.35 * workload_ratio)
            + (0.25 * after_hours_ratio)
            + (0.25 * centrality_score)
            + (0.15 * meeting_load),
        )
        capacity_index = max(0, min(100, round(100 - (burnout_risk * 60) - (workload_ratio * 20))))

        if burnout_risk >= 0.70:
            risk_level = "High"
        elif burnout_risk >= 0.40:
            risk_level = "Medium"
        else:
            risk_level = "Low"

        employee_metrics.append(
            {
                "employee_id": employee_id,
                "name": employee.get("name", employee_id),
                "role": employee.get("role", ""),
                "team": employee_display_team(employee),
                "base_assigned_hours": parse_number(employee.get("current_assigned_hours")),
                "commitment_hours": round(loads.get(employee_id, 0.0), 1),
                "total_committed_hours": round(assigned, 1),
                "workload_ratio": round(workload_ratio, 2),
                "after_hours_ratio": round(after_hours_ratio, 2),
                "meeting_load": round(meeting_load, 2),
                "centrality_score": round(centrality_score, 3),
                "burnout_risk": round(burnout_risk, 3),
                "capacity_index": capacity_index,
                "risk_level": risk_level,
            }
        )

    bottlenecks = [
        f"{item['employee_id']} ({item['name']}) - centrality {item['centrality_score']}"
        for item in sorted(employee_metrics, key=lambda entry: entry["centrality_score"], reverse=True)
        if item["centrality_score"] > 0
    ][:3]
    burnout_warnings = [
        f"{item['employee_id']} ({item['name']}) - {item['risk_level']} risk"
        for item in employee_metrics
        if item["risk_level"] in {"Medium", "High"}
    ]
    average_risk = (
        sum(item["burnout_risk"] for item in employee_metrics) / len(employee_metrics)
        if employee_metrics
        else 0.0
    )

    return {
        "overall_risk": "High" if average_risk >= 0.70 else "Medium" if average_risk >= 0.40 else "Low",
        "average_burnout_risk": round(average_risk, 3),
        "bottlenecks": bottlenecks,
        "burnout_warnings": burnout_warnings,
        "employees": employee_metrics,
    }


def priority_rank(priority: Any) -> int:
    ranks = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    return ranks.get(str(priority).lower(), 4)


def score_employee_for_task(
    employee: dict[str, Any],
    task: dict[str, Any],
    health_by_employee: dict[str, dict[str, Any]],
    remaining_hours: dict[str, float],
) -> tuple[int, str]:
    employee_id = str(employee.get("employee_id"))
    required_skills = parse_skill_list(task.get("required_skills"))
    skills = employee_skills(employee)
    normalized_required = {skill.lower() for skill in required_skills}
    normalized_skills = {skill.lower() for skill in skills}
    matched = sorted(normalized_required.intersection(normalized_skills))

    skill_match = len(matched) / len(normalized_required) if normalized_required else 0.3
    estimated_hours = parse_number(task.get("estimated_hours"), 1.0)
    capacity_match = min(1.0, remaining_hours.get(employee_id, 0.0) / estimated_hours) if estimated_hours else 1.0
    health = health_by_employee.get(employee_id, {})
    burnout_risk = parse_number(health.get("burnout_risk"))

    collaboration_fit = 1.0 if employee_display_team(employee).lower() in str(task.get("description", "")).lower() else 0.5
    growth_opportunity = 0.8 if 0 < skill_match < 1 else 0.4

    raw_score = (
        (skill_match * 55)
        + (capacity_match * 25)
        + (collaboration_fit * 10)
        + (growth_opportunity * 10)
        - (burnout_risk * 25)
    )
    score = max(0, min(100, round(raw_score)))

    if matched:
        skill_reason = f"matched skills: {', '.join(matched)}"
    else:
        skill_reason = "limited direct skill match"
    reason = (
        f"{skill_reason}; {round(remaining_hours.get(employee_id, 0.0), 1)}h available; "
        f"{health.get('risk_level', 'Unknown').lower()} burnout risk."
    )
    return score, reason


def save_employee(employee: EmployeeCreate, resume_profile: dict[str, Any] | None = None) -> dict[str, Any]:
    ensure_tables_once()
    employee_id = employee.employee_id or new_id("E")
    profile = resume_profile or {}
    skills = employee.skills or profile.get("skills", [])
    domains = employee.domains or profile.get("domains", [])
    strengths = employee.strengths or profile.get("strengths", [])
    seniority = employee.seniority or profile.get("seniority")
    experience_years = employee.experience_years
    if experience_years is None and profile.get("experience_years") is not None:
        experience_years = int(profile["experience_years"])

    now = utc_now()
    sql = f"""
    MERGE `{table_name("employees")}` target
    USING (
      SELECT
        @employee_id AS employee_id,
        @name AS name,
        @role AS role,
        @team AS team,
        @email AS email,
        @manager_id AS manager_id,
        @weekly_capacity_hours AS weekly_capacity_hours,
        @current_assigned_hours AS current_assigned_hours,
        @skills AS skills,
        @domains AS domains,
        @seniority AS seniority,
        @experience_years AS experience_years,
        @strengths AS strengths,
        @updated_at AS updated_at
    ) source
    ON target.employee_id = source.employee_id
    WHEN MATCHED THEN UPDATE SET
      name = source.name,
      role = source.role,
      team = source.team,
      email = source.email,
      manager_id = source.manager_id,
      weekly_capacity_hours = source.weekly_capacity_hours,
      current_assigned_hours = source.current_assigned_hours,
      skills = source.skills,
      domains = source.domains,
      seniority = source.seniority,
      experience_years = source.experience_years,
      strengths = source.strengths,
      updated_at = source.updated_at
    WHEN NOT MATCHED THEN INSERT (
      employee_id, name, role, team, email, manager_id,
      weekly_capacity_hours, current_assigned_hours,
      skills, domains, seniority, experience_years, strengths,
      created_at, updated_at
    ) VALUES (
      source.employee_id, source.name, source.role, source.team, source.email, source.manager_id,
      source.weekly_capacity_hours, source.current_assigned_hours,
      source.skills, source.domains, source.seniority, source.experience_years, source.strengths,
      source.updated_at, source.updated_at
    )
    """
    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter("employee_id", "STRING", employee_id),
            bigquery.ScalarQueryParameter("name", "STRING", employee.name),
            bigquery.ScalarQueryParameter("role", "STRING", employee.role),
            bigquery.ScalarQueryParameter("team", "STRING", employee.team),
            bigquery.ScalarQueryParameter("email", "STRING", employee.email),
            bigquery.ScalarQueryParameter("manager_id", "STRING", employee.manager_id),
            bigquery.ScalarQueryParameter("weekly_capacity_hours", "INT64", int(round(employee.weekly_capacity_hours))),
            bigquery.ScalarQueryParameter("current_assigned_hours", "INT64", int(round(employee.current_assigned_hours))),
            bigquery.ScalarQueryParameter("skills", "STRING", skills_to_storage(skills)),
            bigquery.ScalarQueryParameter("domains", "STRING", skills_to_storage(domains)),
            bigquery.ScalarQueryParameter("seniority", "STRING", seniority),
            bigquery.ScalarQueryParameter("experience_years", "INT64", experience_years),
            bigquery.ScalarQueryParameter("strengths", "STRING", skills_to_storage(strengths)),
            bigquery.ScalarQueryParameter("updated_at", "TIMESTAMP", now),
        ]
    )
    try:
        bq_client().query(sql, job_config=job_config).result()
    except GoogleAPIError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save employee: {exc}") from exc

    if profile:
        save_employee_profile(employee_id, profile)

    return {
        "employee_id": employee_id,
        "name": employee.name,
        "role": employee.role,
        "team": employee.team,
        "email": employee.email,
        "manager_id": employee.manager_id,
        "weekly_capacity_hours": employee.weekly_capacity_hours,
        "current_assigned_hours": employee.current_assigned_hours,
        "skills": skills,
        "domains": domains,
        "seniority": seniority,
        "experience_years": experience_years,
        "strengths": strengths,
    }


def save_employee_profile(employee_id: str, profile: dict[str, Any]) -> None:
    ensure_tables_once()
    row = {
        "employee_id": employee_id,
        "skills": skills_to_storage(profile.get("skills", [])),
        "domains": skills_to_storage(profile.get("domains", [])),
        "seniority": profile.get("seniority"),
        "experience_years": profile.get("experience_years"),
        "strengths": skills_to_storage(profile.get("strengths", [])),
        "resume_summary": profile.get("resume_summary", ""),
        "created_at": utc_now(),
    }
    errors = bq_client().insert_rows_json(table_name("employee_profiles"), [row])
    if errors:
        raise HTTPException(status_code=500, detail=f"Failed to save resume profile: {errors}")


def save_resume_upload(employee_id: str, file_name: str, gcs_uri: str, status: str, message: str) -> None:
    ensure_tables_once()
    row = {
        "upload_id": new_id("RU"),
        "employee_id": employee_id,
        "file_name": file_name,
        "gcs_uri": gcs_uri,
        "processing_status": status,
        "message": message[:1000],
        "created_at": utc_now(),
    }
    errors = bq_client().insert_rows_json(table_name("resume_uploads"), [row])
    if errors:
        print(f"Failed to save resume upload row: {errors}")


def upload_resume_to_gcs(employee_id: str, file_name: str, file_bytes: bytes, content_type: str) -> str:
    client = storage.Client(project=PROJECT_ID)
    bucket = client.bucket(RAW_RESUME_BUCKET)
    blob_name = f"resumes/{employee_id}/{uuid.uuid4().hex}-{file_name}"
    blob = bucket.blob(blob_name)
    blob.upload_from_string(file_bytes, content_type=content_type)
    return f"gs://{RAW_RESUME_BUCKET}/{blob_name}"


def extract_text_with_document_ai(file_bytes: bytes, mime_type: str) -> str:
    if not DOCUMENT_AI_PROCESSOR_ID:
        raise RuntimeError("DOCUMENT_AI_PROCESSOR_ID is not configured.")
    opts = ClientOptions(api_endpoint=f"{DOCUMENT_AI_LOCATION}-documentai.googleapis.com")
    client = documentai.DocumentProcessorServiceClient(client_options=opts)
    name = client.processor_path(PROJECT_ID, DOCUMENT_AI_LOCATION, DOCUMENT_AI_PROCESSOR_ID)
    raw_document = documentai.RawDocument(content=file_bytes, mime_type=mime_type)
    request = documentai.ProcessRequest(name=name, raw_document=raw_document)
    result = client.process_document(request=request)
    return result.document.text


def structure_resume_with_gemini(raw_text: str) -> dict[str, Any]:
    vertexai.init(project=PROJECT_ID, location=VERTEX_LOCATION)
    model = GenerativeModel(GEMINI_MODEL)
    response_schema = {
        "type": "OBJECT",
        "properties": {
            "skills": {"type": "ARRAY", "items": {"type": "STRING"}},
            "domains": {"type": "ARRAY", "items": {"type": "STRING"}},
            "seniority": {"type": "STRING"},
            "experience_years": {"type": "INTEGER"},
            "strengths": {"type": "ARRAY", "items": {"type": "STRING"}},
            "resume_summary": {"type": "STRING"},
        },
        "required": ["skills", "domains", "seniority", "experience_years", "strengths", "resume_summary"],
    }
    prompt = f"""
Extract a work-allocation profile from this resume.

Rules:
1. Return only JSON matching the schema.
2. Do not extract or infer sensitive attributes.
3. Ignore age, gender, religion, caste, marital status, health, disability, nationality, address, and salary.
4. Focus on skills, domains, seniority, years of experience, strengths, and a short professional summary.

Resume text:
{raw_text}
"""
    response = model.generate_content(
        prompt,
        generation_config=GenerationConfig(
            response_mime_type="application/json",
            response_schema=response_schema,
            temperature=0.1,
        ),
    )
    return json.loads(response.text)


def process_resume(file_bytes: bytes, mime_type: str) -> tuple[dict[str, Any] | None, str, str]:
    try:
        raw_text = extract_text_with_document_ai(file_bytes, mime_type)
        profile = structure_resume_with_gemini(raw_text)
        return profile, "processed", "Resume processed with Document AI and Vertex AI Gemini."
    except Exception as exc:
        try:
            raw_text = file_bytes.decode("utf-8")
            profile = structure_resume_with_gemini(raw_text)
            return profile, "processed_text_fallback", "Resume was processed from plain text fallback."
        except Exception:
            return None, "failed", f"Resume was uploaded, but AI extraction failed: {exc}"


def save_task(task: TaskCreate) -> dict[str, Any]:
    ensure_tables_once()
    task_id = task.task_id or new_id("T")
    priority = normalize_option(task.priority, PRIORITY_OPTIONS, "priority", "medium")
    urgency = normalize_option(task.urgency, URGENCY_OPTIONS, "urgency", "normal") if task.urgency else None
    status = normalize_option(task.status, STATUS_OPTIONS, "status", "open")
    now = utc_now()
    sql = f"""
    MERGE `{table_name("tasks")}` target
    USING (
      SELECT
        @task_id AS task_id,
        @title AS title,
        @description AS description,
        @required_skills AS required_skills,
        @estimated_hours AS estimated_hours,
        @priority AS priority,
        @urgency AS urgency,
        @deadline_days AS deadline_days,
        @status AS status,
        @updated_at AS updated_at
    ) source
    ON target.task_id = source.task_id
    WHEN MATCHED THEN UPDATE SET
      title = source.title,
      description = source.description,
      required_skills = source.required_skills,
      estimated_hours = source.estimated_hours,
      priority = source.priority,
      urgency = source.urgency,
      deadline_days = source.deadline_days,
      status = source.status,
      updated_at = source.updated_at
    WHEN NOT MATCHED THEN INSERT (
      task_id, title, description, required_skills, estimated_hours,
      priority, urgency, deadline_days, status, created_at, updated_at
    ) VALUES (
      source.task_id, source.title, source.description, source.required_skills, source.estimated_hours,
      source.priority, source.urgency, source.deadline_days, source.status, source.updated_at, source.updated_at
    )
    """
    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter("task_id", "STRING", task_id),
            bigquery.ScalarQueryParameter("title", "STRING", task.title),
            bigquery.ScalarQueryParameter("description", "STRING", task.description),
            bigquery.ScalarQueryParameter("required_skills", "STRING", ",".join(task.required_skills)),
            bigquery.ScalarQueryParameter("estimated_hours", "INT64", int(round(task.estimated_hours))),
            bigquery.ScalarQueryParameter("priority", "STRING", priority),
            bigquery.ScalarQueryParameter("urgency", "STRING", urgency),
            bigquery.ScalarQueryParameter("deadline_days", "INT64", task.deadline_days),
            bigquery.ScalarQueryParameter("status", "STRING", status),
            bigquery.ScalarQueryParameter("updated_at", "TIMESTAMP", now),
        ]
    )
    try:
        bq_client().query(sql, job_config=job_config).result()
    except GoogleAPIError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save task: {exc}") from exc

    return {
        "task_id": task_id,
        "title": task.title,
        "description": task.description,
        "required_skills": task.required_skills,
        "estimated_hours": task.estimated_hours,
        "priority": priority,
        "urgency": urgency,
        "deadline_days": task.deadline_days,
        "status": status,
    }


def save_commitment(commitment: CommitmentCreate) -> dict[str, Any]:
    ensure_tables_once()
    commitment_id = commitment.commitment_id or new_id("C")
    priority = normalize_option(commitment.priority, PRIORITY_OPTIONS, "priority", "medium")
    status = str(commitment.status or "active").strip().lower()
    now = utc_now()
    row = {
        "commitment_id": commitment_id,
        "employee_id": commitment.employee_id,
        "task_id": commitment.task_id,
        "title": commitment.title,
        "description": commitment.description,
        "hours_per_week": float(commitment.hours_per_week),
        "priority": priority,
        "status": status,
        "start_date": normalize_date(commitment.start_date),
        "due_date": normalize_date(commitment.due_date),
        "created_at": now,
        "updated_at": now,
    }
    errors = bq_client().insert_rows_json(table_name("commitments"), [row])
    if errors:
        raise HTTPException(status_code=500, detail=f"Failed to save commitment: {errors}")
    return row


def candidate_rankings(task: dict[str, Any], top_n: int = 5) -> list[dict[str, Any]]:
    employees = table_records("employees", limit=500)
    interactions = table_records("interactions", limit=5000)
    commitments = table_records("commitments", limit=5000)
    health = compute_org_health(employees, interactions, commitments)
    health_by_employee = {item["employee_id"]: item for item in health["employees"]}
    loads = commitment_loads(commitments)
    estimated_hours = parse_number(task.get("estimated_hours"), 1.0)

    rankings = []
    for employee in employees:
        employee_id = str(employee.get("employee_id"))
        total_committed = parse_number(employee.get("current_assigned_hours")) + loads.get(employee_id, 0.0)
        weekly_capacity = parse_number(employee.get("weekly_capacity_hours"), 40.0)
        remaining = max(0.0, weekly_capacity - total_committed)
        score, reason = score_employee_for_task(employee, task, health_by_employee, {employee_id: remaining})
        if remaining < estimated_hours:
            score = max(0, score - 15)
            reason += " Capacity is tight for the estimated hours."

        skills = {skill.lower() for skill in employee_skills(employee)}
        required = {skill.lower() for skill in parse_skill_list(task.get("required_skills"))}
        rankings.append(
            {
                "employee_id": employee_id,
                "employee_name": employee.get("name", employee_id),
                "role": employee.get("role", ""),
                "team": employee_display_team(employee),
                "resource_fit_score": score,
                "remaining_hours": round(remaining, 1),
                "capacity_index": health_by_employee.get(employee_id, {}).get("capacity_index"),
                "burnout_risk": health_by_employee.get(employee_id, {}).get("burnout_risk"),
                "risk_level": health_by_employee.get(employee_id, {}).get("risk_level"),
                "matched_skills": sorted(skills.intersection(required)),
                "reason": reason,
            }
        )

    return sorted(rankings, key=lambda item: item["resource_fit_score"], reverse=True)[:top_n]


def team_recommendation(task: dict[str, Any], max_team_size: int = 5) -> dict[str, Any] | None:
    required = {skill.lower() for skill in parse_skill_list(task.get("required_skills"))}
    if not required:
        return None

    candidates = [
        candidate
        for candidate in candidate_rankings(task, top_n=500)
        if set(candidate.get("matched_skills", []))
    ]
    if not candidates:
        return {
            "employee_ids": [],
            "members": [],
            "covered_skills": [],
            "missing_skills": sorted(required),
            "is_complete_coverage": False,
            "team_size": 0,
            "team_score": 0,
            "reason": "No employee has any of the required skills.",
        }

    best_complete = None
    best_partial = None
    max_size = min(max_team_size, len(candidates))

    def combo_summary(combo: tuple[dict[str, Any], ...]) -> dict[str, Any]:
        covered = set().union(*(set(member.get("matched_skills", [])) for member in combo))
        missing = required - covered
        member_count = len(combo)
        burnouts = [parse_number(member.get("burnout_risk")) for member in combo]
        remaining_hours = [parse_number(member.get("remaining_hours")) for member in combo]
        capacity_indices = [parse_number(member.get("capacity_index")) for member in combo]
        scores = [parse_number(member.get("resource_fit_score")) for member in combo]
        return {
            "employee_ids": [member["employee_id"] for member in combo],
            "members": list(combo),
            "covered_skills": sorted(covered),
            "missing_skills": sorted(missing),
            "is_complete_coverage": not missing,
            "team_size": member_count,
            "team_score": round(sum(scores) / member_count) if member_count else 0,
            "max_burnout_risk": round(max(burnouts), 3) if burnouts else 0,
            "average_burnout_risk": round(sum(burnouts) / member_count, 3) if member_count else 0,
            "minimum_remaining_hours": round(min(remaining_hours), 1) if remaining_hours else 0,
            "average_capacity_index": round(sum(capacity_indices) / member_count) if member_count else 0,
        }

    def complete_key(summary: dict[str, Any]) -> tuple:
        return (
            summary["team_size"],
            summary["max_burnout_risk"],
            summary["average_burnout_risk"],
            -summary["minimum_remaining_hours"],
            -summary["average_capacity_index"],
            -summary["team_score"],
        )

    def partial_key(summary: dict[str, Any]) -> tuple:
        return (
            -len(summary["covered_skills"]),
            summary["team_size"],
            summary["max_burnout_risk"],
            summary["average_burnout_risk"],
            -summary["minimum_remaining_hours"],
            -summary["average_capacity_index"],
            -summary["team_score"],
        )

    for size in range(1, max_size + 1):
        for combo in combinations(candidates, size):
            summary = combo_summary(combo)
            if summary["is_complete_coverage"]:
                if best_complete is None or complete_key(summary) < complete_key(best_complete):
                    best_complete = summary
            elif best_partial is None or partial_key(summary) < partial_key(best_partial):
                best_partial = summary

        if best_complete is not None:
            break

    selected = best_complete or best_partial
    if selected is None:
        return None

    if selected["is_complete_coverage"]:
        selected["reason"] = (
            f"Minimum team of {selected['team_size']} covers every required skill "
            f"with max burnout risk {selected['max_burnout_risk']}."
        )
    else:
        selected["reason"] = (
            f"No complete coverage found. This is the lowest-stress partial team, "
            f"missing: {', '.join(selected['missing_skills'])}."
        )
    return selected


def get_task_or_404(task_id: str) -> dict[str, Any]:
    ensure_tables_once()
    rows = query_records_with_params(
        f"SELECT * FROM `{table_name('tasks')}` WHERE task_id = @task_id LIMIT 1",
        [bigquery.ScalarQueryParameter("task_id", "STRING", task_id)],
    )
    if not rows:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' was not found.")
    return rows[0]


def get_employee_or_404(employee_id: str) -> dict[str, Any]:
    ensure_tables_once()
    rows = query_records_with_params(
        f"SELECT * FROM `{table_name('employees')}` WHERE employee_id = @employee_id LIMIT 1",
        [bigquery.ScalarQueryParameter("employee_id", "STRING", employee_id)],
    )
    if not rows:
        raise HTTPException(status_code=404, detail=f"Employee '{employee_id}' was not found.")
    return rows[0]


def update_task_status(task_id: str, status: str) -> None:
    status = normalize_option(status, STATUS_OPTIONS, "status", "assigned")
    sql = f"""
    UPDATE `{table_name("tasks")}`
    SET status = @status, updated_at = @updated_at
    WHERE task_id = @task_id
    """
    params = [
        bigquery.ScalarQueryParameter("task_id", "STRING", task_id),
        bigquery.ScalarQueryParameter("status", "STRING", status),
        bigquery.ScalarQueryParameter("updated_at", "TIMESTAMP", utc_now()),
    ]
    query_records_with_params(sql, params)


def complete_task_and_commitments(task_id: str) -> dict[str, Any]:
    task = get_task_or_404(task_id)
    update_task_status(task_id, "completed")
    sql = f"""
    UPDATE `{table_name("commitments")}`
    SET status = 'completed', updated_at = @updated_at
    WHERE task_id = @task_id
    """
    query_records_with_params(
        sql,
        [
            bigquery.ScalarQueryParameter("task_id", "STRING", task_id),
            bigquery.ScalarQueryParameter("updated_at", "TIMESTAMP", utc_now()),
        ],
    )
    task["status"] = "completed"
    return {"task": normalize_task_record(task), "message": "Task completed and related commitments released."}


def assign_task_to_employee(task_id: str, request: AssignTaskRequest) -> dict[str, Any]:
    task = get_task_or_404(task_id)
    employee = get_employee_or_404(request.employee_id)
    status = normalize_option(request.status, STATUS_OPTIONS, "status", "assigned")
    if status == "open":
        status = "assigned"

    rankings = candidate_rankings(task, top_n=100)
    candidate = next((item for item in rankings if item["employee_id"] == request.employee_id), None)
    if candidate is None:
        candidate = {
            "employee_id": request.employee_id,
            "employee_name": employee.get("name", request.employee_id),
            "resource_fit_score": 0,
            "reason": "Assigned manually without a computed recommendation.",
        }

    update_task_status(task_id, status)
    commitment_hours = request.commitment_hours
    if commitment_hours is None:
        commitment_hours = parse_number(task.get("estimated_hours"), 1.0)

    commitment = save_commitment(
        CommitmentCreate(
            employee_id=request.employee_id,
            task_id=task_id,
            title=f"Assigned task {task_id}: {task.get('title', '')}",
            description=str(task.get("description") or ""),
            hours_per_week=commitment_hours,
            priority=str(task.get("priority") or "medium"),
            status="active",
            start_date=dt.date.today().isoformat(),
            due_date=deadline_to_due_date(task.get("deadline_days")),
        )
    )
    assignment = AllocationResult(
        task_id=task_id,
        task_title=str(task.get("title", "")),
        assigned_to=request.employee_id,
        employee_name=str(employee.get("name", request.employee_id)),
        resource_fit_score=int(candidate.get("resource_fit_score", 0)),
        reason=str(candidate.get("reason", "")),
    )
    log_assignments([assignment])

    task["status"] = status
    return {
        "task": normalize_task_record(task),
        "assigned_employee": normalize_employee_record(employee),
        "assignment": assignment.model_dump(),
        "commitment": commitment,
        "message": "Task assigned. Active commitment now reduces capacity until due_date or task completion.",
    }


def assign_task_to_team(task_id: str, request: AssignTeamRequest) -> dict[str, Any]:
    task = get_task_or_404(task_id)
    employee_ids = list(dict.fromkeys(request.employee_ids))
    if not employee_ids:
        raise HTTPException(status_code=400, detail="employee_ids must include at least one employee.")

    status = normalize_option(request.status, STATUS_OPTIONS, "status", "assigned")
    if status == "open":
        status = "assigned"

    employees = [get_employee_or_404(employee_id) for employee_id in employee_ids]
    rankings = candidate_rankings(task, top_n=500)
    ranking_by_employee = {candidate["employee_id"]: candidate for candidate in rankings}
    update_task_status(task_id, status)

    estimated_hours = parse_number(task.get("estimated_hours"), 1.0)
    commitment_hours = request.commitment_hours_per_person
    if commitment_hours is None:
        commitment_hours = round(estimated_hours / len(employee_ids), 2)

    commitments = []
    assignments = []
    for employee in employees:
        employee_id = str(employee.get("employee_id"))
        candidate = ranking_by_employee.get(
            employee_id,
            {
                "resource_fit_score": 0,
                "reason": "Assigned manually as part of a team without a computed recommendation.",
            },
        )
        commitments.append(
            save_commitment(
                CommitmentCreate(
                    employee_id=employee_id,
                    task_id=task_id,
                    title=f"Team task {task_id}: {task.get('title', '')}",
                    description=str(task.get("description") or ""),
                    hours_per_week=commitment_hours,
                    priority=str(task.get("priority") or "medium"),
                    status="active",
                    start_date=dt.date.today().isoformat(),
                    due_date=deadline_to_due_date(task.get("deadline_days")),
                )
            )
        )
        assignments.append(
            AllocationResult(
                task_id=task_id,
                task_title=str(task.get("title", "")),
                assigned_to=employee_id,
                employee_name=str(employee.get("name", employee_id)),
                resource_fit_score=int(candidate.get("resource_fit_score", 0)),
                reason=str(candidate.get("reason", "")),
            )
        )

    log_assignments(assignments)
    task["status"] = status
    return {
        "task": normalize_task_record(task),
        "assigned_employees": [normalize_employee_record(employee) for employee in employees],
        "assignments": [assignment.model_dump() for assignment in assignments],
        "commitments": commitments,
        "message": (
            f"Task assigned to {len(employee_ids)} people. "
            f"Each active commitment is {commitment_hours}h/week until due_date or completion."
        ),
    }


def log_assignments(assignments: list[AllocationResult]) -> None:
    if not assignments:
        return

    rows = [
        {
            "task_id": assignment.task_id,
            "employee_id": assignment.assigned_to,
            "score": assignment.resource_fit_score,
            "reason": assignment.reason,
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        for assignment in assignments
    ]

    try:
        errors = bq_client().insert_rows_json(table_name("task_assignments"), rows)
    except NotFound:
        print("task_assignments table does not exist yet; skipping log write")
        return
    except GoogleAPIError as exc:
        print(f"Failed to log task assignments: {exc}")
        return

    if errors:
        print(f"BigQuery rejected assignment rows: {errors}")


def normalize_employee_record(employee: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(employee)
    normalized["skills"] = employee_skills(employee)
    normalized["domains"] = parse_skill_list(employee.get("domains"))
    normalized["strengths"] = parse_skill_list(employee.get("strengths"))
    return normalized


def normalize_task_record(task: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(task)
    normalized["required_skills"] = parse_skill_list(task.get("required_skills"))
    return normalized


@app.get("/health")
def health_check():
    return {
        "status": "healthy",
        "service": "OrgPulse Allocator",
        "project_id": PROJECT_ID,
        "dataset_id": DATASET_ID,
        "resume_bucket": RAW_RESUME_BUCKET,
        "document_ai_configured": bool(DOCUMENT_AI_PROCESSOR_ID),
        "allowed_priority_values": sorted(PRIORITY_OPTIONS),
        "allowed_urgency_values": sorted(URGENCY_OPTIONS),
        "allowed_task_status_values": sorted(STATUS_OPTIONS),
    }


@app.get("/employees")
def get_employees():
    return [normalize_employee_record(employee) for employee in table_records("employees", limit=500)]


@app.post("/employees")
def create_employee(employee: EmployeeCreate):
    return save_employee(employee)


@app.post("/employees/upload-resume")
async def create_employee_from_resume(
    name: str = Form(...),
    role: str = Form(...),
    team: str = Form(...),
    employee_id: str | None = Form(None),
    email: str | None = Form(None),
    manager_id: str | None = Form(None),
    weekly_capacity_hours: float = Form(40),
    current_assigned_hours: float = Form(0),
    manual_skills: str = Form(""),
    resume: UploadFile = File(...),
):
    assigned_employee_id = employee_id or new_id("E")
    file_bytes = await resume.read()
    if not file_bytes:
        raise HTTPException(status_code=400, detail="Uploaded resume file is empty.")

    content_type = resume.content_type or "application/pdf"
    gcs_uri = ""
    upload_status = "uploaded"
    upload_message = "Resume uploaded."
    try:
        gcs_uri = upload_resume_to_gcs(assigned_employee_id, resume.filename or "resume", file_bytes, content_type)
    except Exception as exc:
        upload_status = "upload_failed"
        upload_message = f"Could not upload resume to Cloud Storage: {exc}"

    profile, processing_status, processing_message = process_resume(file_bytes, content_type)
    save_resume_upload(
        assigned_employee_id,
        resume.filename or "resume",
        gcs_uri,
        processing_status if upload_status == "uploaded" else upload_status,
        f"{upload_message} {processing_message}",
    )

    manual_skill_list = parse_skill_list(manual_skills)
    employee = EmployeeCreate(
        employee_id=assigned_employee_id,
        name=name,
        role=role,
        team=team,
        email=email,
        manager_id=manager_id,
        weekly_capacity_hours=weekly_capacity_hours,
        current_assigned_hours=current_assigned_hours,
        skills=manual_skill_list,
    )
    saved_employee = save_employee(employee, resume_profile=profile)
    return {
        "employee": saved_employee,
        "resume": {
            "gcs_uri": gcs_uri,
            "processing_status": processing_status,
            "message": processing_message,
            "profile_extracted": bool(profile),
        },
    }


@app.get("/tasks")
def get_tasks():
    return [normalize_task_record(task) for task in table_records("tasks", limit=500)]


@app.post("/tasks")
def create_task(task: TaskCreate):
    return save_task(task)


@app.post("/tasks/{task_id}/assign")
def assign_task(task_id: str, request: AssignTaskRequest):
    return assign_task_to_employee(task_id, request)


@app.post("/tasks/{task_id}/assign-team")
def assign_team(task_id: str, request: AssignTeamRequest):
    return assign_task_to_team(task_id, request)


@app.post("/tasks/{task_id}/complete")
def complete_task(task_id: str):
    return complete_task_and_commitments(task_id)


@app.get("/commitments")
def get_commitments():
    return table_records("commitments", limit=5000)


@app.post("/commitments")
def create_commitment(commitment: CommitmentCreate):
    return save_commitment(commitment)


@app.get("/resume-uploads")
def get_resume_uploads():
    sql = f"""
    SELECT *
    FROM `{table_name("resume_uploads")}`
    ORDER BY created_at DESC
    LIMIT 100
    """
    ensure_tables_once()
    return query_records(sql)


@app.post("/recommend-task")
def recommend_task(request: RecommendationRequest):
    task_dict = save_task(request.task) if request.save_task else request.task.model_dump()
    candidates = candidate_rankings(task_dict, max(1, min(request.top_n, 20)))
    recommended = candidates[0] if candidates else None
    recommended_team = team_recommendation(task_dict)
    return {
        "task": task_dict,
        "recommended_assignee": recommended,
        "recommended_team": recommended_team,
        "candidates": candidates,
    }


@app.get("/assignments")
def get_assignments():
    sql = f"""
    SELECT *
    FROM `{table_name("task_assignments")}`
    ORDER BY created_at DESC
    LIMIT 50
    """
    return query_records(sql)


@app.get("/org-health")
def get_org_health():
    employees = table_records("employees", limit=500)
    interactions = table_records("interactions", limit=5000)
    commitments = table_records("commitments", limit=5000)
    return compute_org_health(employees, interactions, commitments)


@app.post("/allocate-tasks", response_model=list[AllocationResult])
def allocate_tasks():
    employees = table_records("employees", limit=500)
    tasks = [
        task
        for task in table_records("tasks", limit=500)
        if str(task.get("status") or "open").lower() not in {"done", "completed", "cancelled", "canceled"}
    ]
    interactions = table_records("interactions", limit=5000)
    commitments = table_records("commitments", limit=5000)
    org_health = compute_org_health(employees, interactions, commitments)
    health_by_employee = {item["employee_id"]: item for item in org_health["employees"]}
    loads = commitment_loads(commitments)
    remaining_hours = {
        str(employee.get("employee_id")): max(
            0.0,
            parse_number(employee.get("weekly_capacity_hours"), 40.0)
            - parse_number(employee.get("current_assigned_hours"))
            - loads.get(str(employee.get("employee_id")), 0.0),
        )
        for employee in employees
    }

    assignments: list[AllocationResult] = []
    sorted_tasks = sorted(
        tasks,
        key=lambda task: (
            priority_rank(task.get("priority")),
            parse_number(task.get("deadline_days"), 999),
            str(task.get("task_id")),
        ),
    )

    for task in sorted_tasks:
        estimated_hours = parse_number(task.get("estimated_hours"), 1.0)
        candidates = []
        for employee in employees:
            employee_id = str(employee.get("employee_id"))
            health = health_by_employee.get(employee_id, {})
            if remaining_hours.get(employee_id, 0.0) <= 0:
                continue
            if health.get("risk_level") == "High" and estimated_hours > 4:
                continue
            score, reason = score_employee_for_task(employee, task, health_by_employee, remaining_hours)
            if remaining_hours.get(employee_id, 0.0) < estimated_hours:
                score -= 15
                reason += " Capacity is tight, so this is a stretch assignment."
            candidates.append((score, employee, reason))

        if not candidates:
            continue

        best_score, best_employee, best_reason = max(candidates, key=lambda item: item[0])
        employee_id = str(best_employee.get("employee_id"))
        remaining_hours[employee_id] = max(0.0, remaining_hours.get(employee_id, 0.0) - estimated_hours)
        assignments.append(
            AllocationResult(
                task_id=str(task.get("task_id")),
                task_title=str(task.get("title", "")),
                assigned_to=employee_id,
                employee_name=str(best_employee.get("name", employee_id)),
                resource_fit_score=max(0, min(100, best_score)),
                reason=best_reason,
            )
        )

    log_assignments(assignments)
    return assignments
