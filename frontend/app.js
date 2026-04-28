const API_BASE = "https://orgpulse-api-99315782485.asia-south1.run.app";

const state = {
  employees: [],
  healthByEmployee: new Map(),
  commitments: [],
  currentRecommendation: null,
  currentTask: null,
};

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => Array.from(document.querySelectorAll(selector));

function showToast(message, type = "info") {
  const toast = $("#toast");
  toast.textContent = message;
  toast.className = `toast visible ${type === "error" ? "error" : ""}`;
  window.clearTimeout(showToast.timer);
  showToast.timer = window.setTimeout(() => {
    toast.className = "toast";
  }, 4200);
}

function setApiStatus(text, ok = true) {
  const status = $("#apiStatus");
  status.textContent = text;
  status.className = `status-pill ${ok ? "ok" : "error"}`;
}

async function apiRequest(path, options = {}) {
  const response = await fetch(`${API_BASE}${path}`, options);
  const contentType = response.headers.get("content-type") || "";
  const payload = contentType.includes("application/json")
    ? await response.json()
    : await response.text();

  if (!response.ok) {
    const detail = typeof payload === "object" ? payload.detail || JSON.stringify(payload) : payload;
    throw new Error(detail || `Request failed with ${response.status}`);
  }
  return payload;
}

function splitCsv(value) {
  return String(value || "")
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
}

function formObject(form) {
  return Object.fromEntries(new FormData(form).entries());
}

function numberValue(value, fallback = 0) {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
}

function riskClass(value) {
  return String(value || "low").toLowerCase();
}

function asArrayText(value) {
  if (Array.isArray(value)) {
    return value.length ? value.join(", ") : "-";
  }
  if (!value) return "-";
  return String(value);
}

function activeCommitmentLoad(employeeId) {
  const today = new Date();
  today.setHours(0, 0, 0, 0);

  return state.commitments.reduce((total, commitment) => {
    if (commitment.employee_id !== employeeId) return total;
    const status = String(commitment.status || "active").toLowerCase();
    if (["completed", "done", "cancelled", "canceled", "inactive"].includes(status)) return total;
    if (commitment.due_date) {
      const dueDate = new Date(commitment.due_date);
      dueDate.setHours(0, 0, 0, 0);
      if (dueDate < today) return total;
    }
    return total + numberValue(commitment.hours_per_week);
  }, 0);
}

function switchView(viewId) {
  $$(".view").forEach((view) => view.classList.toggle("active", view.id === viewId));
  $$(".nav-button").forEach((button) => {
    button.classList.toggle("active", button.dataset.view === viewId);
  });
}

async function loadContext() {
  const [employees, health, commitments] = await Promise.all([
    apiRequest("/employees"),
    apiRequest("/org-health"),
    apiRequest("/commitments"),
  ]);

  state.employees = employees;
  state.commitments = commitments;
  state.healthByEmployee = new Map(
    (health.employees || []).map((employee) => [employee.employee_id, employee])
  );
  renderEmployees();
}

function renderEmployees() {
  const body = $("#employeeTableBody");
  if (!state.employees.length) {
    body.innerHTML = `<tr><td colspan="10" class="muted">No employees found.</td></tr>`;
    return;
  }

  body.innerHTML = state.employees
    .map((employee) => {
      const health = state.healthByEmployee.get(employee.employee_id) || {};
      const weekly = numberValue(employee.weekly_capacity_hours, 40);
      const baseAssigned = numberValue(employee.current_assigned_hours);
      const activeLoad = activeCommitmentLoad(employee.employee_id);
      const committed = numberValue(health.total_committed_hours, baseAssigned + activeLoad);
      const available = Math.max(0, weekly - committed);
      const risk = health.risk_level || "Unknown";
      return `
        <tr>
          <td>${employee.employee_id || "-"}</td>
          <td><strong>${employee.name || "-"}</strong><br><span class="muted">${employee.email || ""}</span></td>
          <td>${employee.role || "-"}</td>
          <td>${employee.team || "-"}</td>
          <td>${asArrayText(employee.skills)}</td>
          <td>${weekly}h</td>
          <td>${committed}h</td>
          <td>${available}h</td>
          <td>${health.capacity_index ?? "-"}</td>
          <td><span class="risk ${riskClass(risk)}">${risk}</span></td>
        </tr>
      `;
    })
    .join("");
}

function taskPayloadFromForm(form, saveTaskOverride = null) {
  const data = formObject(form);
  const saveTask = saveTaskOverride ?? Boolean(form.elements.save_task?.checked);
  return {
    save_task: saveTask,
    top_n: numberValue(data.top_n, 5),
    task: {
      title: data.title,
      description: data.description,
      required_skills: splitCsv(data.required_skills),
      estimated_hours: numberValue(data.estimated_hours, 1),
      priority: data.priority,
      urgency: data.urgency,
      deadline_days: numberValue(data.deadline_days, 0),
      status: data.status,
    },
  };
}

function renderCandidates(response) {
  state.currentRecommendation = response;
  state.currentTask = response.task;
  $("#currentTaskId").textContent = response.task?.task_id || "Unsaved task";

  const hint = $("#recommendationHint");
  if (response.recommended_team?.members?.length) {
    const teamNames = response.recommended_team.members.map((member) => member.employee_name).join(", ");
    hint.textContent = `Minimum coverage team: ${teamNames}. Assign the team or choose one individual.`;
  } else if (response.recommended_assignee) {
    hint.textContent = `Best fit: ${response.recommended_assignee.employee_name}. Click a candidate to assign.`;
  } else {
    hint.textContent = "No candidates returned.";
  }

  renderTeamRecommendation(response.recommended_team);

  const list = $("#candidateList");
  const candidates = response.candidates || [];
  if (!candidates.length) {
    list.innerHTML = `<p class="muted">No recommendation available.</p>`;
    return;
  }

  list.innerHTML = candidates
    .map((candidate, index) => `
      <button class="candidate-card" type="button" data-employee-id="${candidate.employee_id}">
        <div class="candidate-main">
          <div>
            <strong>${index + 1}. ${candidate.employee_name}</strong>
            <span class="muted">${candidate.role || "-"} · ${candidate.team || "-"}</span>
          </div>
          <span class="score">${candidate.resource_fit_score}</span>
        </div>
        <div class="candidate-meta">
          <span class="tag">${candidate.remaining_hours}h available</span>
          <span class="tag">Capacity ${candidate.capacity_index ?? "-"}</span>
          <span class="risk ${riskClass(candidate.risk_level)}">${candidate.risk_level || "Unknown"} risk</span>
        </div>
        <div class="skill-list">
          ${(candidate.matched_skills || []).length
            ? candidate.matched_skills.map((skill) => `<span class="tag">${skill}</span>`).join("")
            : `<span class="tag">No direct skill overlap</span>`}
        </div>
        <p>${candidate.reason || ""}</p>
      </button>
    `)
    .join("");

  $$(".candidate-card").forEach((button) => {
    button.addEventListener("click", () => assignCandidate(button.dataset.employeeId));
  });
}

function renderTeamRecommendation(team) {
  const container = $("#teamRecommendation");
  if (!team || !team.members || !team.members.length) {
    container.className = "team-card";
    container.innerHTML = "";
    return;
  }

  const covered = team.covered_skills?.length ? team.covered_skills.join(", ") : "-";
  const missing = team.missing_skills?.length ? team.missing_skills.join(", ") : "None";
  const teamLabel = team.team_size === 1 ? "1 person" : `${team.team_size} people`;
  container.className = "team-card visible";
  container.innerHTML = `
    <div class="candidate-main">
      <div>
        <h4>Recommended skill-coverage team</h4>
        <p>${team.reason || ""}</p>
      </div>
      <span class="score">${team.team_score ?? 0}</span>
    </div>
    <div class="candidate-meta">
      <span class="tag">${teamLabel}</span>
      <span class="tag">Covers: ${covered}</span>
      <span class="tag">Missing: ${missing}</span>
      <span class="tag">Max burnout ${team.max_burnout_risk ?? "-"}</span>
    </div>
    <div class="team-grid">
      ${team.members
        .map((member) => `
          <div class="team-member">
            <div>
              <strong>${member.employee_name}</strong>
              <div class="muted">${member.role || "-"} · ${member.team || "-"}</div>
              <div class="skill-list">
                ${(member.matched_skills || []).map((skill) => `<span class="tag">${skill}</span>`).join("")}
              </div>
            </div>
            <span class="risk ${riskClass(member.risk_level)}">${member.risk_level || "Unknown"}</span>
          </div>
        `)
        .join("")}
    </div>
    <button class="primary-button" id="assignTeamButton" type="button">Assign recommended team</button>
  `;

  $("#assignTeamButton").addEventListener("click", assignRecommendedTeam);
}

async function ensureTaskSaved() {
  if (state.currentTask?.task_id) {
    return state.currentTask;
  }

  const form = $("#recommendForm");
  const payload = taskPayloadFromForm(form, true);
  const saved = await apiRequest("/recommend-task", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  state.currentRecommendation = saved;
  state.currentTask = saved.task;
  renderCandidates(saved);
  return saved.task;
}

async function assignCandidate(employeeId) {
  const candidate = (state.currentRecommendation?.candidates || []).find(
    (item) => item.employee_id === employeeId
  );
  if (!candidate) return;

  const confirmMessage = `Assign "${state.currentTask?.title || "this task"}" to ${candidate.employee_name}?`;
  if (!window.confirm(confirmMessage)) return;

  try {
    const task = await ensureTaskSaved();
    const commitmentHours = numberValue(task.estimated_hours, 1);
    const result = await apiRequest(`/tasks/${encodeURIComponent(task.task_id)}/assign`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        employee_id: employeeId,
        status: "assigned",
        commitment_hours: commitmentHours,
      }),
    });
    showToast(`Assigned to ${result.assigned_employee.name}. Availability updated.`);
    await loadContext();
    switchView("employeesView");
  } catch (error) {
    showToast(error.message, "error");
  }
}

async function assignRecommendedTeam() {
  const team = state.currentRecommendation?.recommended_team;
  if (!team?.employee_ids?.length) return;

  const names = team.members.map((member) => member.employee_name).join(", ");
  const confirmMessage = `Assign "${state.currentTask?.title || "this task"}" to ${names}?`;
  if (!window.confirm(confirmMessage)) return;

  try {
    const task = await ensureTaskSaved();
    const result = await apiRequest(`/tasks/${encodeURIComponent(task.task_id)}/assign-team`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        employee_ids: team.employee_ids,
        status: "assigned",
      }),
    });
    showToast(`${result.message} Availability updated.`);
    await loadContext();
    switchView("employeesView");
  } catch (error) {
    showToast(error.message, "error");
  }
}

async function handleRecommendation(event) {
  event.preventDefault();
  try {
    const payload = taskPayloadFromForm(event.currentTarget);
    const response = await apiRequest("/recommend-task", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    renderCandidates(response);
    showToast("Recommendation ready.");
    await loadContext();
  } catch (error) {
    showToast(error.message, "error");
  }
}

async function handleEmployeeSubmit(event) {
  event.preventDefault();
  const data = formObject(event.currentTarget);
  const payload = {
    employee_id: data.employee_id || null,
    name: data.name,
    role: data.role,
    team: data.team,
    email: data.email || null,
    manager_id: data.manager_id || null,
    weekly_capacity_hours: numberValue(data.weekly_capacity_hours, 40),
    current_assigned_hours: numberValue(data.current_assigned_hours),
    skills: splitCsv(data.skills),
    domains: splitCsv(data.domains),
    seniority: data.seniority || null,
    experience_years: data.experience_years ? numberValue(data.experience_years) : null,
    strengths: splitCsv(data.strengths),
  };

  try {
    const employee = await apiRequest("/employees", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    showToast(`Saved ${employee.name}.`);
    event.currentTarget.reset();
    await loadContext();
    switchView("employeesView");
  } catch (error) {
    showToast(error.message, "error");
  }
}

async function handleResumeSubmit(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const payload = new FormData(form);

  try {
    const response = await apiRequest("/employees/upload-resume", {
      method: "POST",
      body: payload,
    });
    showToast(`Created ${response.employee.name}. ${response.resume.processing_status}.`);
    form.reset();
    await loadContext();
    switchView("employeesView");
  } catch (error) {
    showToast(error.message, "error");
  }
}

async function init() {
  $$(".nav-button").forEach((button) => {
    button.addEventListener("click", () => switchView(button.dataset.view));
  });

  $("#recommendForm").addEventListener("submit", handleRecommendation);
  $("#employeeForm").addEventListener("submit", handleEmployeeSubmit);
  $("#resumeForm").addEventListener("submit", handleResumeSubmit);
  $("#refreshEmployeesButton").addEventListener("click", async () => {
    try {
      await loadContext();
      showToast("Employee list refreshed.");
    } catch (error) {
      showToast(error.message, "error");
    }
  });
  $("#refreshContextButton").addEventListener("click", async () => {
    try {
      await loadContext();
      showToast("Context refreshed.");
    } catch (error) {
      showToast(error.message, "error");
    }
  });

  try {
    const health = await apiRequest("/health");
    setApiStatus(`API ready · ${health.dataset_id}`);
    await loadContext();
  } catch (error) {
    setApiStatus("API unavailable", false);
    showToast(error.message, "error");
  }
}

document.addEventListener("DOMContentLoaded", init);
