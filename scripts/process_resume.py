import argparse
import datetime as dt
import json
import os
from pathlib import Path

import vertexai
from google.api_core.client_options import ClientOptions
from google.cloud import bigquery
from google.cloud import documentai
from vertexai.generative_models import GenerationConfig
from vertexai.generative_models import GenerativeModel


ROOT_DIR = Path(__file__).resolve().parents[1]
SAMPLE_DATA_DIR = ROOT_DIR / "sample_data"


def extract_text_from_pdf(project_id: str, location: str, processor_id: str, file_path: Path) -> str:
    opts = ClientOptions(api_endpoint=f"{location}-documentai.googleapis.com")
    client = documentai.DocumentProcessorServiceClient(client_options=opts)
    name = client.processor_path(project_id, location, processor_id)

    with file_path.open("rb") as file:
        raw_document = documentai.RawDocument(content=file.read(), mime_type="application/pdf")

    request = documentai.ProcessRequest(name=name, raw_document=raw_document)
    print("Processing resume with Document AI...")
    result = client.process_document(request=request)
    return result.document.text


def structure_resume_with_gemini(project_id: str, location: str, raw_text: str) -> dict:
    vertexai.init(project=project_id, location=location)
    model = GenerativeModel("gemini-1.5-flash")

    response_schema = {
        "type": "OBJECT",
        "properties": {
            "skills": {"type": "ARRAY", "items": {"type": "STRING"}},
            "domains": {"type": "ARRAY", "items": {"type": "STRING"}},
            "seniority": {"type": "STRING"},
            "experience_years": {"type": "INTEGER"},
            "strengths": {"type": "ARRAY", "items": {"type": "STRING"}},
        },
        "required": ["skills", "domains", "seniority", "experience_years", "strengths"],
    }

    prompt = f"""
Analyze the resume text and extract a professional profile.

Rules:
1. Return only JSON that matches the schema.
2. Do not extract or infer sensitive personal attributes.
3. Ignore age, gender, religion, caste, marital status, health, disability, and nationality.
4. Focus only on technical skills, professional domains, seniority, years of experience, and strengths.

Resume text:
{raw_text}
"""

    print("Structuring resume with Gemini...")
    response = model.generate_content(
        prompt,
        generation_config=GenerationConfig(
            response_mime_type="application/json",
            response_schema=response_schema,
            temperature=0.1,
        ),
    )
    return json.loads(response.text)


def ensure_employee_profiles_table(project_id: str, dataset_id: str) -> None:
    client = bigquery.Client(project=project_id)
    table_id = f"{project_id}.{dataset_id}.employee_profiles"

    schema = [
        bigquery.SchemaField("employee_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("skills", "STRING"),
        bigquery.SchemaField("domains", "STRING"),
        bigquery.SchemaField("seniority", "STRING"),
        bigquery.SchemaField("experience_years", "INT64"),
        bigquery.SchemaField("strengths", "STRING"),
        bigquery.SchemaField("created_at", "TIMESTAMP"),
    ]

    try:
        client.get_table(table_id)
    except Exception:
        print("Creating employee_profiles table...")
        client.create_table(bigquery.Table(table_id, schema=schema))


def load_profile_to_bigquery(project_id: str, dataset_id: str, employee_id: str, profile: dict) -> None:
    ensure_employee_profiles_table(project_id, dataset_id)
    client = bigquery.Client(project=project_id)
    table_id = f"{project_id}.{dataset_id}.employee_profiles"

    row = {
        "employee_id": employee_id,
        "skills": json.dumps(profile["skills"]),
        "domains": json.dumps(profile["domains"]),
        "seniority": profile["seniority"],
        "experience_years": int(profile["experience_years"]),
        "strengths": json.dumps(profile["strengths"]),
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }

    print("Loading AI profile into BigQuery employee_profiles...")
    errors = client.insert_rows_json(table_id, [row])
    if errors:
        raise RuntimeError(f"BigQuery insert failed: {errors}")
    print("Profile loaded successfully.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Extract a resume profile with Document AI and Gemini.")
    parser.add_argument("--employee-id", required=True)
    parser.add_argument("--file", type=Path, default=SAMPLE_DATA_DIR / "sample_resumes" / "test_resume.pdf")
    parser.add_argument("--project-id", default=os.getenv("PROJECT_ID", "project-9a0b7283-a970-4dc8-812"))
    parser.add_argument("--dataset-id", default=os.getenv("DATASET_ID", "orgpulse_analytics"))
    parser.add_argument("--processor-id", default=os.getenv("DOCUMENT_AI_PROCESSOR_ID", "a9d466ca0ff64b12"))
    parser.add_argument("--document-location", default=os.getenv("DOCUMENT_AI_LOCATION", "us"))
    parser.add_argument("--vertex-location", default=os.getenv("VERTEX_LOCATION", "us-central1"))
    args = parser.parse_args()

    raw_text = extract_text_from_pdf(args.project_id, args.document_location, args.processor_id, args.file)
    profile = structure_resume_with_gemini(args.project_id, args.vertex_location, raw_text)

    print("\nGemini output:\n")
    print(json.dumps(profile, indent=2))
    load_profile_to_bigquery(args.project_id, args.dataset_id, args.employee_id, profile)


if __name__ == "__main__":
    main()
