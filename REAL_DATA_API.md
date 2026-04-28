# OrgPulse Real Data API

Base URL:

```text
https://orgpulse-api-99315782485.asia-south1.run.app
```

Open API docs:

```text
https://orgpulse-api-99315782485.asia-south1.run.app/docs
```

## Add an Employee Manually

```powershell
$body = @{
  name = "Neha Sharma"
  role = "Backend Engineer"
  team = "Platform"
  email = "neha@example.com"
  manager_id = "E005"
  weekly_capacity_hours = 40
  current_assigned_hours = 12
  skills = @("Python", "FastAPI", "BigQuery", "GCP")
  domains = @("SaaS", "Data Pipelines")
  seniority = "mid"
  experience_years = 3
  strengths = @("API development", "Cloud integrations")
} | ConvertTo-Json -Depth 5

Invoke-RestMethod `
  -Method Post `
  -Uri "https://orgpulse-api-99315782485.asia-south1.run.app/employees" `
  -ContentType "application/json" `
  -Body $body
```

If you pass an existing `employee_id`, the employee is updated instead of creating a separate person.

## Add an Employee With Resume Upload

```powershell
$form = @{
  name = "Rahul Mehta"
  role = "ML Engineer"
  team = "AI"
  email = "rahul@example.com"
  weekly_capacity_hours = "40"
  current_assigned_hours = "10"
  manual_skills = "Python,Vertex AI,BigQuery"
  resume = Get-Item "D:\path\to\resume.pdf"
}

Invoke-RestMethod `
  -Method Post `
  -Uri "https://orgpulse-api-99315782485.asia-south1.run.app/employees/upload-resume" `
  -Form $form
```

The API uploads the resume to Cloud Storage, tries Document AI + Vertex AI Gemini extraction, then saves the employee. If AI extraction fails, the employee is still created from the manual fields.

## Add Past or Active Commitments

```powershell
$body = @{
  employee_id = "E001"
  title = "Existing dashboard sprint"
  description = "Committed to a product analytics dashboard this week"
  hours_per_week = 8
  priority = "high"
  status = "active"
  start_date = "2026-04-28"
  due_date = "2026-05-05"
} | ConvertTo-Json

Invoke-RestMethod `
  -Method Post `
  -Uri "https://orgpulse-api-99315782485.asia-south1.run.app/commitments" `
  -ContentType "application/json" `
  -Body $body
```

Active commitments reduce the employee's remaining capacity during assignment scoring.

## Add a New Task

```powershell
$body = @{
  title = "Build burnout-safe allocation screen"
  description = "Create a Flutter dashboard view backed by Cloud Run and BigQuery"
  required_skills = @("Flutter", "BigQuery", "GCP")
  estimated_hours = 10
  priority = "high"
  urgency = "urgent"
  deadline_days = 3
  status = "open"
} | ConvertTo-Json -Depth 5

Invoke-RestMethod `
  -Method Post `
  -Uri "https://orgpulse-api-99315782485.asia-south1.run.app/tasks" `
  -ContentType "application/json" `
  -Body $body
```

## Recommend People for a New Task

Use `save_task = false` when you only want a what-if recommendation.

```powershell
$body = @{
  save_task = $false
  top_n = 5
  task = @{
    title = "Real demo AI allocation task"
    description = "Build a BigQuery and Flutter dashboard feature"
    required_skills = @("Flutter", "BigQuery", "GCP")
    estimated_hours = 8
    priority = "high"
    urgency = "urgent"
    deadline_days = 3
    status = "open"
  }
} | ConvertTo-Json -Depth 5

Invoke-RestMethod `
  -Method Post `
  -Uri "https://orgpulse-api-99315782485.asia-south1.run.app/recommend-task" `
  -ContentType "application/json" `
  -Body $body
```

Use `save_task = true` when you want the task saved and returned with a `task_id`.
This still does not assign the task. Assignment happens through `/tasks/{task_id}/assign`.

The response includes both:

```text
recommended_assignee: best single person, even if only partial skill match
recommended_team: minimum number of people whose combined skills cover the required skills
```

If one person covers all required skills, `recommended_team` will contain one person. If nobody covers all skills alone, it returns the smallest team whose union of matched skills covers the full requirement, with lower burnout and higher remaining capacity used as tie-breakers.

## Allowed Option Values

```text
priority: critical, high, medium, low
urgency: immediate, urgent, normal, low
status: open, assigned, in_progress, blocked, completed, cancelled
```

Use `priority` for business importance. Use `urgency` for time pressure.

## Assign a Saved Task

First save the task with `POST /tasks` or call `POST /recommend-task` with `save_task = true`.

Then assign it:

```powershell
$body = @{
  employee_id = "E001"
  status = "assigned"
  commitment_hours = 10
} | ConvertTo-Json

Invoke-RestMethod `
  -Method Post `
  -Uri "https://orgpulse-api-99315782485.asia-south1.run.app/tasks/TASK_ID_HERE/assign" `
  -ContentType "application/json" `
  -Body $body
```

Assignment behavior:

```text
1. The task status changes to assigned.
2. A task_assignments log row is created.
3. A commitment row is created for that employee.
4. Org health and future recommendations subtract that commitment from available capacity.
5. The commitment stops counting after its due_date, which is today + deadline_days.
```

Assigning does not close the task. It moves from `open` to `assigned`. Close it when work is done.

## Assign a Recommended Team

Use this when `recommended_team.employee_ids` has more than one person:

```powershell
$body = @{
  employee_ids = @("E001", "E002")
  status = "assigned"
} | ConvertTo-Json -Depth 5

Invoke-RestMethod `
  -Method Post `
  -Uri "https://orgpulse-api-99315782485.asia-south1.run.app/tasks/TASK_ID_HERE/assign-team" `
  -ContentType "application/json" `
  -Body $body
```

If `commitment_hours_per_person` is omitted, the API splits the task estimate evenly across the team. Example: 10 estimated hours across 2 people creates 5h/week commitment per person.

## Complete a Task Early

```powershell
Invoke-RestMethod `
  -Method Post `
  -Uri "https://orgpulse-api-99315782485.asia-south1.run.app/tasks/TASK_ID_HERE/complete"
```

This changes task status to `completed` and releases related commitments immediately.

## Useful Reads

```text
GET /employees
GET /tasks
GET /commitments
GET /org-health
GET /assignments
GET /resume-uploads
```
