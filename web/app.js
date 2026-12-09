const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

const titles = {
  overview: "运行总览",
  review: "发起审查",
  tasks: "任务中心",
  skills: "Skill 注册中心",
  evolution: "演进实验室",
};

const stateLabels = {
  PENDING: "等待中",
  PLANNING: "规划中",
  EXECUTING: "执行中",
  REVIEWING: "汇总中",
  PAUSED_BUDGET: "预算暂停",
  SUCCESS: "已完成",
  FAILED: "失败",
  CANCELLED: "已取消",
};

let selectedTask = null;
let selectedTaskData = null;
let taskPoll = null;
let listPoll = null;
let taskRequest = 0;
let listRequest = 0;
let tasksPage = 1;
let taskFilters = {};
let selectedFinding = null;
let activeFile = null;
let diffPage = null;
let diffRequest = 0;
let findingLimit = 30;
const currentView = () => location.hash.slice(1).split("/")[0] || "overview";
const taskHash = () => `#tasks${selectedTask ? `/${selectedTask}${selectedFinding ? `/${selectedFinding}` : ""}` : ""}`;
const runningStates = new Set(["PENDING", "PLANNING", "EXECUTING", "REVIEWING"]);
const postJson = (path, body = {}) => api(path, {
  method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
});
let accessToken = localStorage.getItem("evoagent_token") || "";
let toastTimer = null;
const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

function escapeHtml(value) {
  const node = document.createElement("div");
  node.textContent = value ?? "";
  return node.innerHTML;
}

function formatTime(value) {
  if (!value) return "时间未知";
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? String(value)
    : new Intl.DateTimeFormat("zh-CN", {
        month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
      }).format(date);
}

function formatJson(value) {
  return JSON.stringify(value, null, 2);
}

async function api(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
  const response = await fetch(path, { ...options, headers });
  const contentType = response.headers.get("content-type") || "";
  const data = contentType.includes("json") ? await response.json() : await response.text();

  if (response.status === 401) {
    $("#login-overlay").classList.remove("hidden");
    $("#logout").classList.add("hidden");
  }
  if (!response.ok) {
    const plainText = typeof data === "string" && !/<[a-z][\s\S]*>/i.test(data) ? data.trim() : "";
    const message = typeof data === "object"
      ? data.error || data.detail
      : plainText || `请求失败 (${response.status})`;
    throw new Error(message || response.statusText || "请求失败");
  }
  return data;
}

function toast(message) {
  const element = $("#toast");
  element.textContent = message;
  element.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => element.classList.remove("show"), 2600);
}

function setButtonBusy(button, busy, busyText) {
  if (!button) return;
  button.setAttribute("aria-busy", String(busy));
  if (busy) {
    button.dataset.label = button.innerHTML;
    button.disabled = true;
    button.textContent = busyText;
  } else {
    button.disabled = false;
    if (button.dataset.label) button.innerHTML = button.dataset.label;
  }
}

function show(view, updateHash = true) {
  const [section, id, finding] = view.split("/");
  view = section;
  if (view === "tasks" && !updateHash) {
    const next = /^[a-f0-9-]+$/.test(id || "") ? id : null;
    if (next !== selectedTask) resetTask(next);
    selectedFinding = /^[a-f0-9]{32}$/.test(finding || "") ? finding : null;
  }
  if (!Object.hasOwn(titles, view)) {
    view = "overview";
    history.replaceState(null, "", "#overview");
  }
  $$(".view").forEach((element) => element.classList.remove("active"));
  $$(".nav-item").forEach((element) => {
    const active = element.dataset.view === view;
    element.classList.toggle("active", active);
    element.setAttribute("aria-current", active ? "page" : "false");
  });
  $(`#view-${view}`).classList.add("active");
  $("#page-title").textContent = titles[view];
  document.title = `${titles[view]} · EvoAgent`;
  if (updateHash) history.replaceState(null, "", view === "tasks" ? taskHash() : `#${view}`);

  if (view === "tasks") {
    loadTasks();
    if (selectedTask) refreshTask(selectedTask);
  } else {
    clearTimeout(taskPoll);
    clearTimeout(listPoll);
  }
  if (view === "skills") loadSkills();
  if (view === "evolution") loadFailures();
  window.scrollTo({ top: 0, behavior: reduceMotion.matches ? "auto" : "smooth" });
}

$$(".nav-item").forEach((button) => button.addEventListener("click", () => show(button.dataset.view)));
$$("[data-jump]").forEach((button) => button.addEventListener("click", () => show(button.dataset.jump)));
window.addEventListener("hashchange", () => show(location.hash.slice(1), false));

function taskRows(tasks) {
  if (!tasks?.length) {
    return '<div class="empty-state"><span><b>还没有审查任务</b>提交一个 Diff 开始首次审查</span></div>';
  }
  return tasks.map((task) => {
    const state = String(task.state || "PENDING").toUpperCase();
    const repository = escapeHtml(task.repository || "未命名仓库");
    const pr = task.pull_request ? `PR #${escapeHtml(task.pull_request)}` : "手动审查";
    return `
      <button class="task-row" data-task="${escapeHtml(task.id)}" type="button">
        <span class="task-main">
          <span class="task-glyph">PR</span>
          <span class="task-copy">
            <span class="task-name">${repository}</span>
            <span class="task-meta"><span>${pr}</span><span>${escapeHtml(formatTime(task.created_at))}</span></span>
          </span>
        </span>
        <span class="status state-${state.toLowerCase()}">${stateLabels[state] || escapeHtml(state)}</span>
      </button>`;
  }).join("");
}

function bindTasks(root) {
  $$("[data-task]", root).forEach((row) => row.addEventListener("click", () => openTask(row.dataset.task)));
}

function statCard(label, value, note, style, icon) {
  return `<article class="stat ${style}">
    <div class="stat-head"><span>${label}</span><i>${icon}</i></div>
    <b>${value}</b><small>${note}</small>
  </article>`;
}

function renderLlmRuntime(llm = {}, runMode = {}) {
  const enabled = Boolean(llm.enabled);
  const failed = Boolean(llm.error);
  const provider = String(llm.provider || "local");
  const model = String(llm.model || "");
  const detail = failed
    ? "暂时无法读取模型配置"
    : enabled
      ? `${provider} / ${model || "默认模型"}，参与上下文审查与风险判断`
      : "未配置模型；agentic 审查暂不可用";
  const state = failed ? "读取失败" : enabled ? "已启用" : "待配置";
  const runtime = failed
    ? "运行时状态未知"
    : enabled
      ? `${provider} / ${model || "模型已配置"}`
      : "agentic / 需要模型配置";

  const chain = $("#execution-chain");
  if (chain) {
    const scanner = '<div class="agent-step"><b>01</b><span><strong>Tool / Scanner</strong><small>规则、AST 与代码搜索提供事实</small></span><em>事实</em></div>';
    const gate = '<i class="flow-line"></i><div class="agent-step"><b>03</b><span><strong>Gate</strong><small>格式、证据、置信度与发布门禁</small></span><em class="done">门禁</em></div>';
    const llmStep = `<i class="flow-line"></i><div class="agent-step is-active" id="llm-agent-step"><b>02</b><span><strong>4-role LLM Agents</strong><small id="llm-agent-detail">${escapeHtml(detail)}</small></span><em id="llm-agent-state">${escapeHtml(state)}</em></div>`;
    chain.innerHTML = scanner + llmStep + gate;
  }

  const step = $("#llm-agent-step");
  if (step) {
    step.classList.remove("is-pending");
    step.classList.toggle("is-active", enabled);
    step.classList.toggle("is-disabled", !enabled && !failed);
    step.classList.toggle("is-error", failed);
    const detailNode = $("#llm-agent-detail");
    const stateNode = $("#llm-agent-state");
    if (detailNode) detailNode.textContent = detail;
    if (stateNode) stateNode.textContent = state;
  }

  const status = $("#llm-runtime-status");
  status.className = `runtime-status ${failed ? "is-error" : enabled ? "is-active" : "is-disabled"}`;
  status.textContent = state;
  const capability = $("#llm-capability");
  capability.classList.toggle("is-active", enabled);
  capability.classList.toggle("is-disabled", !enabled && !failed);
  capability.classList.toggle("is-error", failed);
  $("#llm-capability-detail").textContent = detail;
  $("#llm-runtime-model").textContent = runtime;
}

async function loadDashboard() {
  try {
    const data = await api("/api/dashboard");
    renderLlmRuntime(data.llm, data.run_mode);
    const modeSelect = $("#review-mode");
    if (modeSelect) {
      modeSelect.value = "agentic";
      modeSelect.disabled = !data.llm?.enabled;
    }
    $("#system-status").textContent = `${data.queue} · ${data.orchestrator}`;
    const stats = data.stats || {};
    const rate = Math.round(Number(stats.success_rate || 0) * 100);
    $("#stats").innerHTML = [
      statCard("总任务", stats.tasks_total ?? 0, "累计审查任务", "", "ALL"),
      statCard("已完成", stats.tasks_success ?? 0, "通过质量门禁", "success", "OK"),
      statCard("失败", stats.tasks_failed ?? 0, "需要进一步处理", "failed", "ERR"),
      statCard("成功率", `${rate}%`, "全部任务成功率", "rate", "RATE"),
      statCard("待处理案例", stats.unresolved_failure_cases ?? 0, "未解决反馈", "feedback", "OPEN"),
      statCard("活跃 Skills", stats.active_skill_versions ?? 0, "当前生效版本", "skills", "SK"),
    ].join("");
    $("#recent-tasks").innerHTML = taskRows((data.tasks || []).slice(0, 5));
    bindTasks($("#recent-tasks"));
  } catch (error) {
    renderLlmRuntime({ error: true }, {});
    $("#system-status").textContent = "服务连接异常";
    $("#stats").innerHTML = '<div class="empty-state"><span><b>暂时无法读取数据</b>请检查服务状态后重试</span></div>';
    $("#recent-tasks").innerHTML = '<div class="empty-state"><span>数据加载失败</span></div>';
    toast(error.message);
  }
}

async function loadTasks(quiet = false) {
  clearTimeout(listPoll);
  const root = $("#all-tasks");
  const request = ++listRequest;
  if (!quiet) root.innerHTML = '<div class="list-loading"></div><div class="list-loading"></div>';
  try {
    const data = await api(`/api/tasks?${new URLSearchParams({ ...taskFilters, page: tasksPage })}`);
    if (request !== listRequest || currentView() !== "tasks") return;
    const tasks = data.tasks || [];
    const rows = tasks.length ? taskRows(tasks) : '<p class="muted">当前筛选条件下没有任务。</p>';
    if (root.dataset.rendered !== rows || !quiet) {
      root.innerHTML = rows;
      root.dataset.rendered = rows;
      bindTasks(root);
    }
    markActiveTask();
    $("#task-page").textContent = `第 ${data.page} 页`;
    $("#task-prev").disabled = tasksPage === 1;
    $("#task-next").disabled = !data.has_next;
    if (tasks.some((task) => runningStates.has(task.state))) {
      listPoll = setTimeout(() => loadTasks(true), 4500);
    }
  } catch (error) {
    if (quiet || request !== listRequest) return;
    root.innerHTML = '<div class="empty-state"><span>任务加载失败</span></div>';
    toast(error.message);
  }
}

function markActiveTask() {
  $$("#all-tasks [data-task]").forEach((row) => row.setAttribute("aria-current", row.dataset.task === selectedTask ? "true" : "false"));
}

function resetTask(id) {
  selectedTask = id;
  selectedTaskData = selectedFinding = activeFile = diffPage = null;
  findingLimit = 30;
  ++diffRequest;
  $("#diff-title").textContent = "代码变更";
  $("#diff-prev").disabled = $("#diff-next").disabled = true;
  $("#task-progress").textContent = id ? "正在加载任务…" : "选择一个任务查看进度。";
  $("#task-title").textContent = "任务报告";
  for (const name of ["task-report", "task-pr-meta", "task-coverage", "diff-code", "fix-result"]) {
    $(`#${name}`).textContent = "";
    delete $(`#${name}`).dataset.rendered;
  }
  for (const name of ["feedback-panel", "create-fix", "cancel-review", "resume-review",
    "download-review", "resume-budget", "review-workspace", "fix-result"]) $(`#${name}`).classList.add("hidden");
  markActiveTask();
}

function openTask(id) {
  if (selectedTask !== id) resetTask(id);
  if (location.hash !== taskHash()) history.pushState(null, "", taskHash());
  show(taskHash().slice(1), false);
}

async function refreshTask(id, forceContent = false) {
  clearTimeout(taskPoll);
  const request = ++taskRequest;
  try {
    const endpoint = `/v1/tasks/${encodeURIComponent(id)}`;
    const progress = await api(`${endpoint}/progress`);
    if (request !== taskRequest || selectedTask !== id || currentView() !== "tasks") return;
    const previous = selectedTaskData;
    const needsContent = forceContent || !previous?.content || previous.state !== progress.state;
    selectedTaskData = { ...previous, ...progress };
    renderTaskProgress(selectedTaskData);
    if (needsContent) {
      const content = await api(`${endpoint}/workbench`);
      if (request !== taskRequest || selectedTask !== id || currentView() !== "tasks") return;
      const task = selectedTaskData = { ...progress, ...content, coverage: progress.coverage, content };
      renderReviewWorkspace(task);
      renderTaskProgress(task);
      const feedbackReady = task.state === "SUCCESS" && task.report && task.actions.review;
      $("#feedback-panel").classList.toggle("hidden", !feedbackReady);
      if (feedbackReady && (!previous?.report || previous.state !== task.state)) {
        populateFeedbackFindings(task.report.findings || []);
        loadTaskFeedback(id);
      }
    } else if (selectedFinding !== previous?.visibleFinding) {
      renderFindingList(true);
    }
    if (previous?.state !== progress.state) loadTasks(true);
    if (runningStates.has(progress.state) || progress.cancel_requested && progress.state === "PAUSED_BUDGET") {
      taskPoll = setTimeout(() => refreshTask(id), document.hidden ? 12000 : 2300);
    }
  } catch (error) {
    if (request !== taskRequest || selectedTask !== id || currentView() !== "tasks") return;
    $("#task-progress").textContent = error.message;
    if (runningStates.has(selectedTaskData?.state)) taskPoll = setTimeout(() => refreshTask(id), 5000);
  }
}

$("#task-filters").addEventListener("submit", (event) => {
  event.preventDefault();
  taskFilters = Object.fromEntries([...new FormData(event.currentTarget)].map(([key, value]) => [key, value.trim()]));
  tasksPage = 1;
  loadTasks();
});
$("#task-filters").addEventListener("reset", () => { taskFilters = {}; tasksPage = 1; loadTasks(); });
$("#task-prev").addEventListener("click", () => { if (tasksPage > 1) { tasksPage--; loadTasks(); } });
$("#task-next").addEventListener("click", () => { tasksPage++; loadTasks(); });

function renderTaskProgress(task) {
  const report = task.report;
  const coverage = task.coverage;
  const status = task.cancel_requested && runningStates.has(task.state) ? "正在取消" : stateLabels[task.state] || task.state;
  const meter = task.budget;
  const progress = $("#task-progress");
  const details = [status];
  if (coverage) details.push(coverage.total ? `${coverage.completed} / ${coverage.total} 批已审` : coverage.complete ? "无可审查文本" : "等待分批计划");
  else details.push("历史任务，未记录分批覆盖");
  if (meter) details.push(`${Number(meter.charged_tokens || 0).toLocaleString()} / ${Number(meter.limit).toLocaleString()} Token`);
  const errorHints = { invalid_action: "模型返回了不支持的动作，可重试本批。", invalid_action_payload: "模型返回缺少必要字段，可重试本批。",
    empty_model_content: "模型返回空内容，可重试本批。", invalid_model_json: "模型内容不是有效 JSON，可重试本批。",
    output_truncated: "模型输出被截断，可重试本批。", input_budget: "请求超出角色输入预算，需要检查模型与角色额度。" };
  if (task.error && task.state === "FAILED") details.push(errorHints[task.error_code] || task.error);
  if (task.state === "PAUSED_BUDGET") details.push("追加预算后继续审查剩余批次");
  const phases = { created: "准备中", scanned: "已扫描", delegated: "已分派", "workers-completed": "Worker 已完成", "critic-completed": "Critic 已复核", "revision-1-completed": "已返工", completed: "已汇总" };
  if (task.current?.id && runningStates.has(task.state)) details.push(`当前批次 ${task.current.id}${phases[task.current.phase] ? ` · ${phases[task.current.phase]}` : ""}`);
  const text = details.join(" · ");
  if (progress.textContent !== text) progress.textContent = text;

  $("#cancel-review").classList.toggle("hidden", !task.actions?.cancel);
  $("#resume-review").classList.toggle("hidden", !task.actions?.resume || task.state === "PAUSED_BUDGET");
  $("#resume-budget").classList.toggle("hidden", !task.actions?.resume || task.state !== "PAUSED_BUDGET");
  $("#download-review").classList.toggle("hidden", !report && !task.has_report);
  $("#create-fix").classList.toggle("hidden", !task.actions?.fix || !!task.fix_result);
  $("#task-title").textContent = `${task.repository}${task.pull_request ? ` #${task.pull_request}` : ""}`;
  if (task.fix_result) renderFix(task.fix_result);

  const fullCoverage = task.content?.coverage;
  const batches = fullCoverage?.batches || [];
  const batchLabels = { completed: "已审", running: "审查中", failed: "失败", paused: "暂停", pending: "待审", cancelled: "已取消" };
  renderStable($("#task-coverage"), `
    ${batches.length ? `<details><summary>查看批次与未审范围</summary><ol class="workbench-list">${batches.map((batch) => `
      <li><details><summary>批次 ${escapeHtml(batch.id)} · ${batchLabels[batch.status] || escapeHtml(batch.status)} · ${escapeHtml(batch.files.join("、"))}</summary>
      <ul>${batch.ranges.map((range) => `<li>${escapeHtml(range.path)} · ${range.side === "old" ? "旧" : "新"} ${range.start}${range.end === range.start ? "" : `–${range.end}`}${range.offset ? ` · 偏移 ${range.offset}` : ""}</li>`).join("")}</ul></details></li>`).join("")}</ol></details>` : ""}
    ${fullCoverage?.metadata?.length ? `<details><summary>文件元信息及非文本变更</summary><ul>${fullCoverage.metadata.map((item) => `<li>${escapeHtml(item.detail || `${item.path} (${item.kind})`)}</li>`).join("")}</ul></details>` : ""}
    ${(task.trace || []).length ? `<details><summary>运行时间线</summary><ol class="workbench-list">${task.trace.map((event) => `<li>${escapeHtml(formatTime(event.created_at))} · ${escapeHtml(event.message)}</li>`).join("")}</ol></details>` : ""}
    ${runningStates.has(task.state) && coverage?.completed > (fullCoverage?.completed || 0) ? '<button class="button secondary" type="button" data-load-partial>载入最新部分结果</button>' : ""}`);
  const partial = $("[data-load-partial]");
  if (partial) partial.onclick = () => refreshTask(task.id, true);
}

function renderStable(element, html) {
  if (element.dataset.rendered === html) return;
  const open = [...element.querySelectorAll("details")].map((item) => item.open);
  element.innerHTML = html;
  element.dataset.rendered = html;
  element.querySelectorAll("details").forEach((item, index) => { item.open = !!open[index]; });
}

const severityLabels = { critical: "严重", high: "高", medium: "中", low: "低" };

function githubLink(value, label) {
  try {
    const url = new URL(value);
    if (url.origin === "https://github.com" && !url.username && !url.password) {
      return `<a href="${escapeHtml(url.href)}" target="_blank" rel="noopener noreferrer">${escapeHtml(label)}</a>`;
    }
  } catch { /* A missing provider URL is valid for manually supplied diffs. */ }
  return "";
}

function renderFix(result) {
  const target = $("#fix-result");
  target.classList.remove("hidden");
  const branch = result.branch || result.fix_branch;
  const url = result.draft_pr_url || result.pull_request?.html_url || result.draft_pull_request?.url;
  renderStable(target, `<p><strong>修复结果</strong>${branch ? ` · ${escapeHtml(branch)}` : ""} ${githubLink(url, "查看 Draft PR")}</p>
    ${result.error ? `<p>${escapeHtml(result.error)}</p>` : ""}<details><summary>验证与修复明细</summary><pre>${escapeHtml(formatJson(result))}</pre></details>`);
}

function renderReviewWorkspace(task) {
  const files = task.files || [];
  $("#review-workspace").classList.remove("hidden");
  $("#diff-file-count").textContent = files.length;
  const group = new Map();
  for (const file of files) {
    const slash = file.path.lastIndexOf("/");
    const folder = slash < 0 ? "" : file.path.slice(0, slash);
    if (!group.has(folder)) group.set(folder, []);
    group.get(folder).push({ ...file, label: file.path.slice(slash + 1) });
  }
  function buttons(entries) {
    return entries.map((file) => `<button type="button" class="code-file" data-file="${escapeHtml(file.id)}" title="${escapeHtml(file.path)}">
      <span>${escapeHtml(file.label)}</span><small>${file.kind ? "元信息" : `+${file.added} −${file.removed}`}</small></button>`).join("");
  }
  $("#diff-files").innerHTML = files.length ? [...group].map(([folder, entries]) => folder
    ? `<details open><summary title="${escapeHtml(folder)}">${escapeHtml(folder)}</summary>${buttons(entries)}</details>` : buttons(entries)).join("")
    : '<p class="muted">暂时没有可显示的文件。</p>';
  $$("[data-file]", $("#diff-files")).forEach((button) => button.addEventListener("click", () => {
    selectedFinding = null;
    history.replaceState(null, "", taskHash());
    renderFindingList(false);
    openDiff(button.dataset.file);
  }));
  renderTaskLinks(task);
  renderFindingList(Boolean(selectedFinding));
  if (!activeFile) $("#diff-status").textContent = task.diff_error || "选择文件或发现查看代码。";
}

function renderTaskLinks(task) {
  const target = $("#task-pr-meta");
  target.innerHTML = '<div class="task-links"><button type="button" class="button secondary" data-copy-task>复制任务链接</button></div>';
  $("[data-copy-task]", target).onclick = () => copyReviewLink("#tasks/" + task.id);
}

async function copyReviewLink(hash) {
  const url = new URL(location.href);
  url.hash = hash;
  try {
    await navigator.clipboard.writeText(url.href);
    toast("链接已复制");
  } catch {
    toast("请从地址栏复制当前链接");
  }
}

function renderFindingList(openAnchor) {
  const task = selectedTaskData;
  if (!task?.content) return;
  const all = task.report?.findings || [];
  const severity = $("#finding-severity").value;
  const filtered = all.filter((item) => !severity || severity === item.severity);
  const active = all.find((item) => item.id === selectedFinding);
  const root = $("#finding-list");
  root.innerHTML = `<p class="muted">${task.partial ? "部分结果" : "审查发现"} · ${filtered.length} / ${all.length}</p>`
    + (filtered.length ? filtered.slice(0, findingLimit).map((item) => `<button type="button" class="finding-row" data-finding="${escapeHtml(item.id)}" aria-current="${active?.id === item.id}">
      <span><strong>${escapeHtml(item.title)}</strong><small>${escapeHtml(item.path)} · ${escapeHtml(item.line)}</small></span>
      <small>${escapeHtml(severityLabels[item.severity] || item.severity)}</small></button>`).join("")
      : '<p class="muted">没有符合条件的发现。</p>')
    + (filtered.length > findingLimit ? '<button class="button secondary" type="button" data-more-findings>显示更多</button>' : "");
  $$("[data-finding]", root).forEach((button) => button.addEventListener("click", () => {
    selectedFinding = button.dataset.finding;
    if (location.hash !== taskHash()) history.pushState(null, "", taskHash());
    renderFindingList(true);
    $("[data-finding][aria-current=true]", root)?.focus({ preventScroll: true });
  }));
  if ($("[data-more-findings]", root)) $("[data-more-findings]", root).onclick = () => { findingLimit += 30; renderFindingList(false); };
  task.visibleFinding = selectedFinding;
  renderFindingDetail(task, active);
  if (openAnchor && active?.file_id) openDiff(active.file_id, 0, active.line_side || "new", active.line, true);
}

function renderFindingDetail(task, finding) {
  const target = $("#task-report");
  if (!finding) {
    target.innerHTML = task.report?.summary ? `<p class="muted">${escapeHtml(task.report.summary)}</p>` : "";
    return;
  }
  target.innerHTML = `<section class="finding-detail"><h4>${escapeHtml(finding.title)}</h4>
    <p class="muted">${escapeHtml(finding.path)} · ${finding.line_side === "old" ? "旧行" : "新行"} ${escapeHtml(finding.line)} · ${escapeHtml(finding.rule_id)}</p>
    <p>${escapeHtml(finding.explanation)}</p><pre>${escapeHtml(finding.evidence)}</pre>
    ${!finding.file_id ? '<p class="muted">这条发现没有可定位的 Diff 行。</p>' : ""}
    ${finding.fix ? `<p><strong>修复建议</strong>　${escapeHtml(finding.fix)}</p>` : ""}
    ${finding.test ? `<p><strong>验证建议</strong>　${escapeHtml(finding.test)}</p>` : ""}
    ${(finding.evidence_refs || []).length ? `<details><summary>证据来源</summary><pre>${escapeHtml(formatJson(finding.evidence_refs))}</pre></details>` : ""}
    <button type="button" class="button secondary" data-copy-finding>复制发现链接</button></section>`;
  $("[data-copy-finding]", target).onclick = () => copyReviewLink("#tasks/" + task.id + "/" + finding.id);
}

async function openDiff(file, offset = 0, side = "new", line = 0, jump = false) {
  if (!selectedTask) return;
  const id = selectedTask;
  const request = ++diffRequest;
  activeFile = file;
  $$("[data-file]", $("#diff-files")).forEach((button) => button.setAttribute("aria-current", button.dataset.file === file ? "true" : "false"));
  $("#diff-prev").disabled = $("#diff-next").disabled = true;
  $("#diff-status").textContent = "正在加载代码…";
  try {
    const data = await api(`/v1/tasks/${id}/diff?${new URLSearchParams({ file, offset, side, line })}`);
    if (request !== diffRequest || selectedTask !== id || currentView() !== "tasks") return;
    diffPage = data;
    $("#diff-title").textContent = data.path;
    $("#diff-status").textContent = data.rows.length ? `变更行 ${data.offset + 1}–${data.offset + data.rows.length} / ${data.total}` : "此文件仅有元信息或非文本变更。";
    const code = $("#diff-code");
    code.innerHTML = data.rows.length ? `<div class="diff-columns"><span>旧</span><span>新</span><span>代码</span></div>${data.rows.map((row) => `<div class="diff-line ${row.kind === "+" ? "diff-added" : row.kind === "-" ? "diff-removed" : ""} ${row.id === data.anchor_id ? "diff-anchor" : ""}">
      <span>${row.old ?? ""}</span><span>${row.new ?? ""}</span><code>${escapeHtml(row.kind)}${escapeHtml(row.text)}${row.truncated ? " …（显示截断）" : ""}</code></div>`).join("")}` : "";
    $("#diff-prev").disabled = data.offset === 0;
    $("#diff-next").disabled = data.next_offset === null;
    code.scrollTop = 0;
    const anchor = $(".diff-anchor", code);
    if (anchor) code.scrollTop = Math.max(0, anchor.offsetTop - code.offsetTop - 90);
    if (jump && matchMedia("(max-width: 760px)").matches) $(".diff-pane").scrollIntoView({ block: "nearest" });
  } catch (error) {
    if (request !== diffRequest) return;
    $("#diff-code").textContent = "";
    $("#diff-status").textContent = error.message;
  }
}

$("#finding-severity").onchange = () => { findingLimit = 30; renderFindingList(false); };
$("#diff-prev").onclick = () => { if (activeFile && diffPage) openDiff(activeFile, Math.max(0, diffPage.offset - 100)); };
$("#diff-next").onclick = () => { if (activeFile && diffPage?.next_offset != null) openDiff(activeFile, diffPage.next_offset); };

async function performTaskAction(button, action, data = {}) {
  if (!selectedTask) return;
  const id = selectedTask;
  setButtonBusy(button, true, "正在提交…");
  try {
    await postJson(`/v1/tasks/${encodeURIComponent(id)}/${action}`, data);
    if (selectedTask === id) await refreshTask(id);
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
}

$("#cancel-review").addEventListener("click", (event) => performTaskAction(event.currentTarget, "cancel"));
$("#resume-review").addEventListener("click", (event) => performTaskAction(event.currentTarget, "resume"));
$("#resume-budget").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  performTaskAction($("button", form), "resume", { additional_tokens: Number(new FormData(form).get("additional_tokens")) });
});
$("#download-review").addEventListener("click", async () => {
  const id = selectedTask;
  try {
    const markdown = await api(`/v1/tasks/${encodeURIComponent(id)}/report`);
    const href = URL.createObjectURL(new Blob([markdown], { type: "text/markdown" }));
    const link = Object.assign(document.createElement("a"), { href, download: `evoagent-${id}.md` });
    link.click();
    setTimeout(() => URL.revokeObjectURL(href), 1000);
  } catch (error) { toast(error.message); }
});

const feedbackLabels = {
  false_positive: "误报",
  missed_issue: "漏报",
  bad_fix: "坏修复",
  accepted: "已接受",
};

function populateFeedbackFindings(findings) {
  const select = $("#feedback-finding");
  select.innerHTML = '<option value="">不关联已有结论</option>' + findings.map((finding, index) => {
    const identity = `${finding.rule_id || "未命名规则"} · ${finding.path || "未知文件"}:${finding.line || "?"}`;
    return `<option value="${index}">${escapeHtml(identity)}</option>`;
  }).join("");
  $("#feedback-result").textContent = "";
}

function renderTaskFeedback(cases) {
  const root = $("#task-feedback-history");
  if (!cases.length) {
    root.innerHTML = '<p class="feedback-empty">尚无反馈。提交后，它会在这里保留并进入后续评测。</p>';
    return;
  }
  root.innerHTML = `<p class="list-section-label">本任务反馈</p>${cases.map((item) => {
    const payload = item.payload || {};
    const finding = payload.finding || {};
    const reference = finding.rule_id
      ? `${finding.rule_id}${finding.path ? ` · ${finding.path}:${finding.line || "?"}` : ""}`
      : "未关联审查结论";
    return `<div class="feedback-case">
      <span class="feedback-case-type">${escapeHtml(feedbackLabels[item.category] || item.category)}</span>
      <span class="feedback-case-copy"><b>${escapeHtml(reference)}</b><small>${escapeHtml(payload.note || "未填写说明")}</small></span>
      <span class="status ${item.resolved ? "state-success" : "state-pending"}">${item.resolved ? "已解决" : "待评测"}</span>
    </div>`;
  }).join("")}`;
}

async function loadTaskFeedback(taskId) {
  const root = $("#task-feedback-history");
  root.innerHTML = '<p class="feedback-empty">正在读取本任务反馈…</p>';
  try {
    const data = await api(`/v1/tasks/${encodeURIComponent(taskId)}/feedback`);
    if (selectedTask === taskId) renderTaskFeedback(data.cases || []);
  } catch (error) {
    root.innerHTML = `<p class="feedback-empty">无法读取反馈历史：${escapeHtml(error.message)}</p>`;
  }
}

async function loadSkills() {
  const root = $("#skill-list");
  root.innerHTML = '<div class="skill-card loading"></div><div class="skill-card loading"></div>';
  try {
    const data = await api("/api/skills");
    renderLlmRuntime(data.llm);
    const skills = (data.skills || []).filter((skill) => skill.name !== "llm-review");
    root.innerHTML = skills.length ? skills.map((skill) => `
      <article class="skill-card">
        <span class="skill-label">${skill.sandboxed ? "SANDBOXED SKILL" : "ACTIVE SKILL"}</span>
        <h3>${escapeHtml(skill.name)}</h3>
        <p>${escapeHtml(skill.description || "暂无能力描述")}</p>
        <span class="skill-meta">v${escapeHtml(skill.version)} · ${escapeHtml(skill.source)}</span>
      </article>`).join("") : '<div class="empty-state"><span><b>尚未加载 Skill</b>扫描目录以加载可用能力</span></div>';
  } catch (error) {
    renderLlmRuntime({ error: true });
    root.innerHTML = '<div class="empty-state"><span>Skills 加载失败</span></div>';
    toast(error.message);
  }
}

async function loadFailures() {
  try {
    const [failuresData, status, runsData] = await Promise.all([
      api("/api/failures"),
      api("/v1/evolution/status"),
      api("/v1/evolution/runs?limit=5"),
    ]);
    $("#evolution-status").textContent = formatJson(status);
    const cases = failuresData.cases || [];
    const runs = runsData.runs || [];
    const failureHtml = cases.length
      ? cases.slice(0, 8).map((item) => `
          <div class="task-row">
            <span class="task-main"><span class="task-glyph">FC</span><span class="task-copy">
              <span class="task-name">${escapeHtml(feedbackLabels[item.category] || item.category)}</span>
              <span class="task-meta"><span>${escapeHtml(item.task_id)}</span><span>${escapeHtml((item.payload || {}).note || "无说明")}</span></span>
            </span></span>
            <span class="status ${item.resolved ? "state-success" : "state-pending"}">${item.resolved ? "已解决" : "待处理"}</span>
          </div>`).join("")
      : '<div class="empty-state"><span><b>暂无失败反馈</b>系统当前没有未处理案例</span></div>';
    const historyHtml = runs.length
      ? `<p class="list-section-label">最近评测</p>${runs.map((run) => `
          <div class="task-row">
            <span class="task-main"><span class="task-glyph">V${escapeHtml(run.candidate_version)}</span><span class="task-copy">
              <span class="task-name">${escapeHtml(run.decision)}</span>
              <span class="task-meta">${Number(run.candidate_score).toFixed(3)} vs ${Number(run.baseline_score).toFixed(3)}</span>
            </span></span>
          </div>`).join("")}`
      : "";
    $("#failure-list").innerHTML = failureHtml + historyHtml;
  } catch (error) {
    $("#evolution-status").textContent = "暂时无法读取评测状态。";
    $("#failure-list").innerHTML = '<div class="empty-state"><span>反馈加载失败</span></div>';
    toast(error.message);
  }
}

$("#review-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = $('button[type="submit"]', form);
  const values = new FormData(form);
  const body = { repository: values.get("repository"), diff: values.get("diff"), mode: values.get("mode") };
  if (values.get("pull_request")) body.pull_request = Number(values.get("pull_request"));
  const asyncQuery = values.get("async") ? "?async=true" : "";
  const output = $("#review-result");
  output.classList.remove("empty");
  output.textContent = "正在提交审查任务…";
  setButtonBusy(button, true, "正在提交…");
  try {
    const data = await api(`/v1/reviews${asyncQuery}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    output.textContent = formatJson(data);
    toast("审查任务已成功提交");
    if (data.state === "PAUSED_BUDGET") await openTask(data.task_id);
    loadDashboard();
  } catch (error) {
    output.textContent = error.message;
  } finally {
    setButtonBusy(button, false);
  }
});

$("#create-fix").addEventListener("click", async () => {
  if (!selectedTask) return;
  const id = selectedTask;
  const button = $("#create-fix");
  setButtonBusy(button, true, "正在创建…");
  try {
    const data = await api(`/v1/tasks/${encodeURIComponent(id)}/fix`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    if (selectedTask === id) { renderFix(data); refreshTask(id, true); }
    toast("修复请求已完成，可查看验证结果");
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
});

$("#feedback-category").addEventListener("change", (event) => {
  const missed = event.target.value === "missed_issue";
  $("#feedback-missed-fields").classList.toggle("hidden", !missed);
  $("#feedback-hint").textContent = missed
    ? "补充规则和位置可让候选评测学习更精确的检查点。"
    : "提交后可在本任务和演进实验室查看状态。";
});

$("#feedback-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!selectedTask || !selectedTaskData?.report) return;
  const form = event.currentTarget;
  const button = $('button[type="submit"]', form);
  const values = new FormData(form);
  const category = String(values.get("category"));
  const selectedIndex = values.get("finding_index");
  const findings = selectedTaskData.report.findings || [];
  const finding = selectedIndex === "" ? {} : { ...(findings[Number(selectedIndex)] || {}) };
  if (category === "missed_issue") {
    const ruleId = String(values.get("rule_id") || "").trim();
    const path = String(values.get("path") || "").trim();
    const line = Number(values.get("line"));
    if (ruleId) finding.rule_id = ruleId;
    if (path) finding.path = path;
    if (Number.isInteger(line) && line > 0) finding.line = line;
  }
  const output = $("#feedback-result");
  output.textContent = "正在保存反馈…";
  setButtonBusy(button, true, "正在提交…");
  try {
    const data = await api(`/v1/tasks/${encodeURIComponent(selectedTask)}/feedback`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        category,
        finding: Object.keys(finding).length ? finding : null,
        note: String(values.get("note") || "").trim(),
      }),
    });
    output.textContent = `${feedbackLabels[data.category] || data.category}已记录；可在演进实验室等待候选评测。`;
    form.reset();
    $("#feedback-missed-fields").classList.add("hidden");
    $("#feedback-hint").textContent = "提交后可在本任务和演进实验室查看状态。";
    await Promise.all([loadTaskFeedback(selectedTask), loadDashboard()]);
    toast("反馈已记录");
  } catch (error) {
    output.textContent = `提交失败：${error.message}`;
  } finally {
    setButtonBusy(button, false);
  }
});

$("#reload-skills").addEventListener("click", async () => {
  const button = $("#reload-skills");
  setButtonBusy(button, true, "正在扫描…");
  try {
    await api("/v1/skills/reload", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    await loadSkills();
    toast("Skills 已重新加载");
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
});

$("#evolution-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = $('button[type="submit"]', form);
  const values = new FormData(form);
  setButtonBusy(button, true, "正在评测…");
  try {
    const data = await api("/v1/evolution/propose", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ skill_name: values.get("skill_name"), prompt: values.get("prompt") }),
    });
    $("#evolution-result").classList.remove("empty");
    $("#evolution-result").textContent = formatJson(data);
    toast("新旧版本回放评测已完成");
    loadFailures();
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
});

$("#auto-evolve").addEventListener("click", async () => {
  const button = $("#auto-evolve");
  setButtonBusy(button, true, "正在生成…");
  try {
    const data = await api("/v1/evolution/auto", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ skill_name: "llm-review" }),
    });
    $("#evolution-result").classList.remove("empty");
    $("#evolution-result").textContent = formatJson(data);
    toast("反馈候选评测已完成");
    loadFailures();
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
});

$("#refresh").addEventListener("click", async () => {
  const view = currentView();
  if (view === "overview") await loadDashboard();
  else if (view === "tasks") {
    await Promise.all([loadTasks(), selectedTask ? refreshTask(selectedTask, true) : null]);
  }
  else if (view === "skills") await loadSkills();
  else if (view === "evolution") await loadFailures();
  else await loadDashboard();
  toast("数据已刷新");
});

$("#login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = $('button[type="submit"]', form);
  const values = new FormData(form);
  setButtonBusy(button, true, "正在登录…");
  try {
    const data = await api("/v1/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        username: values.get("username"),
        password: values.get("password"),
        tenant_id: values.get("tenant_id"),
      }),
    });
    accessToken = data.access_token;
    localStorage.setItem("evoagent_token", accessToken);
    $("#login-overlay").classList.add("hidden");
    $("#logout").classList.remove("hidden");
    $("#login-error").textContent = "";
    show(location.hash.slice(1) || "overview", false);
    await loadDashboard();
  } catch (error) {
    $("#login-error").textContent = error.message;
  } finally {
    setButtonBusy(button, false);
  }
});

$("#logout").addEventListener("click", () => {
  accessToken = "";
  localStorage.removeItem("evoagent_token");
  clearTimeout(taskPoll);
  clearTimeout(listPoll);
  ++taskRequest;
  ++listRequest;
  resetTask(null);
  $("#all-tasks").textContent = "";
  $("#login-overlay").classList.remove("hidden");
  $("#logout").classList.add("hidden");
});

const diffInput = $('textarea[name="diff"]', $("#review-form"));
const diffStats = $("#diff-stats");
function updateDiffStats() {
  const value = diffInput.value;
  const lines = value ? value.split(/\r?\n/).length : 0;
  diffStats.textContent = `${lines} 行，${value.length} 字符`;
}
diffInput.addEventListener("input", updateDiffStats);
updateDiffStats();

if (accessToken) $("#logout").classList.remove("hidden");
show(location.hash.slice(1) || "overview", false);
loadDashboard();
