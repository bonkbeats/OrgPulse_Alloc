CREATE TABLE IF NOT EXISTS `project-9a0b7283-a970-4dc8-812.orgpulse_analytics.employee_profiles` (
  employee_id STRING NOT NULL,
  skills STRING,
  domains STRING,
  seniority STRING,
  experience_years INT64,
  strengths STRING,
  created_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS `project-9a0b7283-a970-4dc8-812.orgpulse_analytics.task_assignments` (
  task_id STRING,
  employee_id STRING,
  score INT64,
  reason STRING,
  created_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS `project-9a0b7283-a970-4dc8-812.orgpulse_analytics.org_health_metrics` (
  employee_id STRING,
  burnout_risk FLOAT64,
  capacity_index INT64,
  centrality_score FLOAT64,
  created_at TIMESTAMP
);
