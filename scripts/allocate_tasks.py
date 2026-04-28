import argparse
from pathlib import Path

import pandas as pd
from ortools.linear_solver import pywraplp


ROOT_DIR = Path(__file__).resolve().parents[1]
SAMPLE_DATA_DIR = ROOT_DIR / "sample_data"


FALLBACK_EMPLOYEE_PROFILES = {
    "E001": {"skills": ["Flutter", "Dart", "Firebase", "GCP"], "burnout_risk": 0.35},
    "E002": {"skills": ["Python", "BigQuery", "SQL", "ETL"], "burnout_risk": 0.45},
    "E003": {"skills": ["Python", "ML", "Optimization", "TensorFlow"], "burnout_risk": 0.60},
    "E004": {"skills": ["Node.js", "Python", "GCP", "Backend"], "burnout_risk": 0.85},
    "E005": {"skills": ["Product Management", "Agile", "Jira"], "burnout_risk": 0.50},
}


def parse_skills(value: str) -> list[str]:
    return [skill.strip() for skill in str(value).split(",") if skill.strip()]


def capacity_indices(employees: pd.DataFrame, profiles: dict) -> dict[str, int]:
    indices = {}
    for _, employee in employees.iterrows():
        employee_id = employee["employee_id"]
        risk = profiles[employee_id]["burnout_risk"]
        workload_ratio = employee["current_assigned_hours"] / employee["weekly_capacity_hours"]
        index = 100 - (risk * 60) - (workload_ratio * 20)
        indices[employee_id] = max(0, min(100, round(index)))
    return indices


def resource_fit_scores(employees: pd.DataFrame, tasks: pd.DataFrame, profiles: dict) -> dict[tuple[str, str], int]:
    scores = {}
    for _, task in tasks.iterrows():
        required_skills = set(skill.lower() for skill in parse_skills(task["required_skills"]))
        estimated_hours = float(task["estimated_hours"])

        for _, employee in employees.iterrows():
            employee_id = employee["employee_id"]
            profile = profiles[employee_id]
            employee_skills = set(skill.lower() for skill in profile["skills"])
            matched_skills = required_skills.intersection(employee_skills)

            skill_match = len(matched_skills) / len(required_skills) if required_skills else 0.3
            available_hours = employee["weekly_capacity_hours"] - employee["current_assigned_hours"]
            capacity_match = min(1.0, available_hours / estimated_hours) if estimated_hours else 1.0
            score = (skill_match * 55) + (capacity_match * 25) + 10 - (profile["burnout_risk"] * 25)
            scores[(employee_id, task["task_id"])] = max(0, min(100, round(score)))
    return scores


def allocate(employees_csv: Path, tasks_csv: Path) -> pd.DataFrame:
    employees = pd.read_csv(employees_csv)
    tasks = pd.read_csv(tasks_csv)
    profiles = FALLBACK_EMPLOYEE_PROFILES
    capacity_by_employee = capacity_indices(employees, profiles)
    scores = resource_fit_scores(employees, tasks, profiles)

    solver = pywraplp.Solver.CreateSolver("SCIP")
    if solver is None:
        raise RuntimeError("OR-Tools SCIP solver is not available in this Python environment.")

    decision = {}
    for employee_id in employees["employee_id"]:
        for task_id in tasks["task_id"]:
            decision[employee_id, task_id] = solver.IntVar(0, 1, f"x_{employee_id}_{task_id}")

    for task_id in tasks["task_id"]:
        solver.Add(solver.Sum(decision[employee_id, task_id] for employee_id in employees["employee_id"]) == 1)

    for _, employee in employees.iterrows():
        employee_id = employee["employee_id"]
        available_hours = employee["weekly_capacity_hours"] - employee["current_assigned_hours"]
        solver.Add(
            solver.Sum(
                decision[employee_id, task["task_id"]] * task["estimated_hours"]
                for _, task in tasks.iterrows()
            )
            <= available_hours
        )

    for employee_id, profile in profiles.items():
        if profile["burnout_risk"] >= 0.70:
            for task_id in tasks["task_id"]:
                solver.Add(decision[employee_id, task_id] == 0)

    solver.Maximize(
        solver.Sum(
            scores[(employee_id, task_id)] * decision[employee_id, task_id]
            for employee_id in employees["employee_id"]
            for task_id in tasks["task_id"]
        )
    )

    status = solver.Solve()
    if status not in {pywraplp.Solver.OPTIMAL, pywraplp.Solver.FEASIBLE}:
        raise RuntimeError("No feasible allocation found. Reduce task hours or increase employee capacity.")

    rows = []
    for _, employee in employees.iterrows():
        employee_id = employee["employee_id"]
        for _, task in tasks.iterrows():
            task_id = task["task_id"]
            if decision[employee_id, task_id].solution_value() > 0.5:
                rows.append(
                    {
                        "task_id": task_id,
                        "task_title": task["title"],
                        "employee_id": employee_id,
                        "employee_name": employee["name"],
                        "score": scores[(employee_id, task_id)],
                        "capacity_index": capacity_by_employee[employee_id],
                        "reason": "Optimized for skill match, available hours, and burnout protection.",
                    }
                )

    return pd.DataFrame(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run OrgPulse task allocation on sample CSV data.")
    parser.add_argument("--employees", type=Path, default=SAMPLE_DATA_DIR / "employees.csv")
    parser.add_argument("--tasks", type=Path, default=SAMPLE_DATA_DIR / "tasks.csv")
    parser.add_argument("--output", type=Path, default=SAMPLE_DATA_DIR / "task_assignments_preview.csv")
    args = parser.parse_args()

    assignments = allocate(args.employees, args.tasks)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    assignments.to_csv(args.output, index=False)

    print("\n--- SMART TASK ALLOCATION ---\n")
    print(assignments.to_string(index=False))
    print(f"\nWrote {args.output}")


if __name__ == "__main__":
    main()
