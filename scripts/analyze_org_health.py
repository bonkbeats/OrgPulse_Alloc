import argparse
import datetime as dt
from pathlib import Path

import networkx as nx
import pandas as pd


ROOT_DIR = Path(__file__).resolve().parents[1]
SAMPLE_DATA_DIR = ROOT_DIR / "sample_data"


def parse_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"true", "1", "yes", "y"}


def analyze_org_health(employees_csv: Path, interactions_csv: Path) -> pd.DataFrame:
    employees = pd.read_csv(employees_csv)
    interactions = pd.read_csv(interactions_csv)

    graph = nx.DiGraph()

    for _, employee in employees.iterrows():
        graph.add_node(
            employee["employee_id"],
            name=employee["name"],
            assigned=float(employee["current_assigned_hours"]),
            capacity=float(employee["weekly_capacity_hours"]),
        )

    for _, interaction in interactions.iterrows():
        graph.add_edge(
            interaction["source_employee_id"],
            interaction["target_employee_id"],
            weight=float(interaction.get("weight", 1)),
            channel=str(interaction.get("channel", "")),
            after_hours=parse_bool(interaction.get("after_hours", False)),
        )

    centrality = (
        nx.betweenness_centrality(graph, weight="weight", normalized=True)
        if graph.number_of_edges() > 0
        else {node: 0.0 for node in graph.nodes}
    )

    rows = []
    created_at = dt.datetime.now(dt.timezone.utc).isoformat()

    for _, employee in employees.iterrows():
        employee_id = employee["employee_id"]
        assigned = float(employee["current_assigned_hours"])
        capacity = float(employee["weekly_capacity_hours"])
        workload_ratio = assigned / capacity if capacity else 0.0

        employee_interactions = interactions[
            (interactions["source_employee_id"] == employee_id)
            | (interactions["target_employee_id"] == employee_id)
        ]
        total_interactions = len(employee_interactions)

        if total_interactions:
            after_hours_ratio = employee_interactions["after_hours"].apply(parse_bool).sum() / total_interactions
            meeting_load_score = (
                employee_interactions["channel"].astype(str).str.lower().isin(["meet", "meeting", "calendar"]).sum()
                / total_interactions
            )
        else:
            after_hours_ratio = 0.0
            meeting_load_score = 0.0

        centrality_score = float(centrality.get(employee_id, 0.0))
        burnout_risk = min(
            1.0,
            (0.35 * workload_ratio)
            + (0.25 * after_hours_ratio)
            + (0.25 * centrality_score)
            + (0.15 * meeting_load_score),
        )
        capacity_index = max(0, min(100, round(100 - (burnout_risk * 60) - (workload_ratio * 20))))

        if burnout_risk >= 0.70:
            risk_level = "High"
        elif burnout_risk >= 0.40:
            risk_level = "Medium"
        else:
            risk_level = "Low"

        rows.append(
            {
                "employee_id": employee_id,
                "name": employee["name"],
                "workload_ratio": round(workload_ratio, 2),
                "after_hours_ratio": round(after_hours_ratio, 2),
                "meeting_load": round(meeting_load_score, 2),
                "burnout_risk": round(burnout_risk, 3),
                "capacity_index": capacity_index,
                "centrality_score": round(centrality_score, 3),
                "risk_level": risk_level,
                "created_at": created_at,
            }
        )

    return pd.DataFrame(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description="Calculate OrgPulse org-health metrics from sample CSV data.")
    parser.add_argument("--employees", type=Path, default=SAMPLE_DATA_DIR / "employees.csv")
    parser.add_argument("--interactions", type=Path, default=SAMPLE_DATA_DIR / "interactions.csv")
    parser.add_argument("--output", type=Path, default=SAMPLE_DATA_DIR / "org_health_metrics.csv")
    args = parser.parse_args()

    results = analyze_org_health(args.employees, args.interactions)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    results.to_csv(args.output, index=False)

    print("\n--- ORG HEALTH & BURNOUT ANALYSIS ---\n")
    print(results.to_string(index=False))
    print(f"\nWrote {args.output}")


if __name__ == "__main__":
    main()
