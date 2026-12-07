import { createChat } from "./chat.mjs";
import { createConsolidation } from "./consolidation.mjs";
import { createSelfContext } from "./self-context.mjs";
import { createBody } from "./body.mjs";
import { createAffect } from "./affect.mjs";
import { createMemoryReview } from "./memory-review.mjs";
import { createPlanFollowup } from "./plan-followup.mjs";
import { createPlanChanges } from "./plan-changes.mjs";
import { createRootBudgets } from "./root-budgets.mjs";
import { createCommitments } from "./commitments.mjs";
import { createOutreach } from "./outreach.mjs";
import { createCuriosity } from "./curiosity.mjs";
import { createDiagnostics } from "./diagnostics.mjs";
import {
  createMemoryDependencies,
  memorySources,
} from "./memory-dependencies.mjs";
const $ = (id) => document.getElementById(id);
let authRequired = true;
let entered = false;
let token = sessionStorage.getItem("mkbot-token") || "";
let revision = 0;
let modelsRevision = 0;
let currentView = "overview";
let schedulerRevision = 0;
let schedulerContent = {};
let personaContent = {};
let statisticsHours = 24;
let memoryOffset = 0;
let memoryRevision = 0;
let editingMemory = null;
let forgettingMemory = null;
let editingPlan = null;
let planRows = [];
let peopleOffset = 0;
let selectedPerson = null;
let editingPerson = null;
let personRequest = 0;
let relationshipRevision = 0;
let relationshipContent = {};
let recoveringWork = null;
let recoveryRequest = 0;
const titles = {
  chat: "内部聊天",
  overview: "运行概览",
  scheduler: "运行调度",
  body: "作息与状态",
  affect: "感受与好奇",
  activities: "运行活动",
  plans: "目标与计划",
  inbox: "留言收件箱",
  persona: "人格配置",
  self: "自我近况",
  memory: "记忆与画像",
  consolidation: "记忆整理",
  reviews: "记忆核对",
  people: "人物关系",
  outreach: "主动联系",
  curiosity: "兴趣与问题",
  diagnostics: "单轮诊断",
  models: "模型与路由",
  plugins: "能力插件",
  usage: "资源额度",
  audit: "运行记录",
};
const labels = {
  model: "模型请求",
  tool: "工具操作",
  delivery: "消息投递",
  ready: "待执行",
  yielded: "已让出前台",
  held: "需要处理",
  done: "已结束",
  chat: "会话留言",
  idle: "自主活动",
  plan: "计划",
  memory: "记忆整理",
  succeeded: "成功",
  awake: "清醒",
  winding_down: "正在收尾",
  sleeping: "睡眠",
  waking: "正在醒来",
  pending: "待审阅",
  deferred: "稍后处理",
  reviewed: "已审阅",
  ignored: "已忽略",
  running: "执行中",
  unknown: "待核对",
  queued: "待安排",
  completed: "已完成",
  cancelled: "已取消",
  failed: "失败",
  paused: "已暂停",
  waiting: "等待中",
  interrupted: "执行中断",
  active: "有效记录",
  superseded: "已更正",
  forgotten: "已遗忘",
  recent: "近期",
  long: "长期",
  archived: "已归档",
  fact: "事实陈述",
  preference: "偏好",
  boundary: "边界",
  current_state: "临时近况",
  experience: "经历",
  opinion: "观点",
  inference: "推断",
  self_report: "本人陈述",
  third_party: "第三方陈述",
  operator: "人工来源",
  inferred: "推断",
  tool_report: "工具回执",
};
const escapeHtml = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
const when = (value) =>
  value ? new Date(value).toLocaleString("zh-CN", { hour12: false }) : "—";
function notice(text, error = false) {
  $("notice").hidden = false;
  $("notice").className = error ? "error" : "";
  $("notice").textContent = text;
}
async function api(path, method = "GET", body) {
  const headers = { "Content-Type": "application/json" };
  if (authRequired && token) headers.Authorization = `Bearer ${token}`;
  const response = await fetch(`/api/${path}`, {
    method,
    credentials: "same-origin",
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  let result = null;
  try {
    result = await response.json();
  } catch {
    result = { detail: `请求失败 (${response.status})` };
  }
  if (!response.ok)
    throw new Error(
      typeof result?.detail === "string"
        ? result.detail
        : JSON.stringify(result?.detail ?? `请求失败 (${response.status})`),
    );
  return result;
}
async function action(callback) {
  try {
    await callback();
  } catch (error) {
    notice(error.message, true);
  }
}
function empty(text) {
  return `<div class="empty">${escapeHtml(text)}</div>`;
}
const descriptions = {
  chat: "在内部会话中交流、使用附件，并查看每一轮活动。",
  overview: "照看角色的日常，也看清每一次行动。",
  activities: "查看每轮执行、暂停原因和实际结果。",
  plans: "记下想做的事，把每一次进展留给之后的自己。",
  inbox: "按会话查看留言与审阅结果，无需逐条回应。",
  persona: "定义角色是谁、如何表达，以及对什么感兴趣。",
  self: "看看自己经历了什么、正在想什么，以及还有哪些事情没做完。",
  body: "安排一天的节奏，照看精力与相处中的负荷。",
  affect: "看见经历带来的感受，也为新的兴趣留一点空间。",
  memory: "管理相处中的记忆、来源和分享边界。",
  consolidation: "从相处与真实观察中留下值得记住的经历。",
  reviews: "对照新旧陈述，决定保留什么，以及如何解释变化。",
  people: "看看认识的人、相处的变化，以及彼此的边界。",
  plugins: "通过能力描述和工具，让角色学会新的技能。",
  scheduler: "安排清醒时的活动，留出等待和休息的时间。",
  models: "统一管理主会话与能力调用的模型、价格和备用路由。",
  usage: "查看已结算用量与预留额度，未知用量会继续占用预留。",
  audit: "从持久记录中追踪状态变化、模型请求和工具行动。",
  diagnostics: "查看当时的输入、执行依据和回执，找到停顿与失败发生的位置。",
};
const iconPaths = {
  home: '<path d="m3 10 9-7 9 7v10H3Z"/><path d="M9 20v-7h6v7"/>',
  layers: '<path d="m12 3 9 5-9 5-9-5 9-5Zm-9 9 9 5 9-5M3 16l9 5 9-5"/>',
  chat: '<path d="M4 4h16v12H9l-5 4V4Z"/><path d="M8 8h8M8 12h5"/>',
  person: '<circle cx="12" cy="8" r="4"/><path d="M4 21v-2a8 8 0 0 1 16 0v2"/>',
  people:
    '<circle cx="9" cy="8" r="3"/><path d="M3 21v-3a6 6 0 0 1 12 0v3M16 5a3 3 0 0 1 0 6m2 3a5 5 0 0 1 3 4v3"/>',
  memory:
    '<path d="M8 3h8l5 5v8l-5 5H8l-5-5V8Z"/><circle cx="12" cy="12" r="3"/><path d="M12 3v6m0 6v6M3 12h6m6 0h6"/>',
  cube: '<path d="m12 3 9 5v9l-9 5-9-5V8l9-5Zm-9 5 9 5 9-5m-9 5v9M7 5l10 6"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v6l4 2"/>',
  sliders:
    '<path d="M3 6h7m4 0h7M3 12h12m4 0h2M3 18h3m4 0h11M10 3v6m5 0v6M6 15v6"/>',
  chart: '<path d="M4 3v17h17M8 15v-4m5 4V6m5 9V9"/>',
  file: '<path d="M5 3h9l5 5v13H5Z"/><path d="M14 3v6h5M9 13h6m-6 4h6"/>',
  moon: '<path d="M20 14A9 9 0 0 1 10 3a9 9 0 1 0 10 11Z"/>',
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1 1m12 12 1 1M5 19l1-1M18 6l1-1"/>',
  menu: '<path d="M4 6h16M4 12h16M4 18h16"/>',
  refresh:
    '<path d="M20 7v5h-5M4 17v-5h5M5 8a8 8 0 0 1 14-2l1 3M4 15l1 3a8 8 0 0 0 14-2"/>',
  wallet: '<path d="M3 5h16v15H3V5Zm0 0 13-2v2M15 10h6v6h-6Z"/>',
};
const icon = (name) =>
  `<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${iconPaths[name] || iconPaths.file}</svg>`;
document.querySelectorAll("[data-icon]").forEach((element) => {
  element.innerHTML = icon(element.dataset.icon);
});
function setTheme(theme) {
  document.documentElement.dataset.theme = theme;
  localStorage.setItem("mkbot-theme", theme);
  $("theme-toggle").innerHTML = icon(theme === "dark" ? "sun" : "moon");
  $("theme-toggle").setAttribute(
    "aria-label",
    theme === "dark" ? "切换到浅色主题" : "切换到深色主题",
  );
}
function setCollapsed(collapsed) {
  $("workspace").classList.toggle("sidebar-collapsed", collapsed);
  $("sidebar").inert =
    collapsed && window.matchMedia("(max-width: 700px)").matches;
  $("toggle-sidebar").setAttribute("aria-expanded", String(!collapsed));
  $("toggle-sidebar").setAttribute(
    "aria-label",
    collapsed ? "展开导航" : "收起导航",
  );
}
setTheme(localStorage.getItem("mkbot-theme") === "dark" ? "dark" : "light");
setCollapsed(window.matchMedia("(max-width: 700px)").matches);
window.matchMedia("(max-width: 700px)").addEventListener("change", (event) => {
  setCollapsed(event.matches);
});
$("theme-toggle").addEventListener("click", () =>
  setTheme(
    document.documentElement.dataset.theme === "dark" ? "light" : "dark",
  ),
);
$("toggle-sidebar").addEventListener("click", () =>
  setCollapsed(!$("workspace").classList.contains("sidebar-collapsed")),
);
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && window.matchMedia("(max-width: 700px)").matches)
    setCollapsed(true);
});
const shortNumber = (value) =>
  new Intl.NumberFormat("en", {
    notation: "compact",
    maximumFractionDigits: 1,
  }).format(value);
const money = (value) =>
  "$" +
  (Number(value) / 1_000_000).toLocaleString("en", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 6,
  });
function renderChart(id, points, kind) {
  const total = points.reduce(
    (sum, point) =>
      sum +
      (kind === "calls"
        ? point.calls
        : point.input_tokens + point.output_tokens),
    0,
  );
  const values = points.map((point) =>
    kind === "calls" ? point.calls : point.input_tokens + point.output_tokens,
  );
  const top = Math.max(1, ...values);
  const w = 530,
    h = 180,
    left = 38,
    right = 12,
    bottom = 27,
    yTop = 10;
  const plotH = h - bottom - yTop,
    plotW = w - left - right;
  const x = (index) => left + (index * plotW) / Math.max(1, points.length - 1);
  const y = (value) => yTop + plotH * (1 - value / top);
  let svg = `<svg viewBox="0 0 ${w} ${h}" role="img" aria-label="${kind === "calls" ? "请求" : "Token"}趋势，总计 ${total}">`;
  for (let i = 0; i < 4; i++) {
    const value = (top * i) / 3;
    svg += `<line class="gridline" x1="${left}" x2="${w - right}" y1="${y(value)}" y2="${y(value)}"/><text x="${left - 8}" y="${y(value) + 3}" text-anchor="end">${shortNumber(value)}</text>`;
  }
  if (total && kind === "calls") {
    const path = values
      .map((value, index) => `${index ? "L" : "M"}${x(index)},${y(value)}`)
      .join(" ");
    svg += `<path class="trend-fill" d="${path} L${x(points.length - 1)},${y(0)} L${left},${y(0)} Z"/><path class="trend-line" d="${path}"/>`;
  } else if (total) {
    const width = plotW / points.length;
    points.forEach((point, index) => {
      const xpos = left + width * index + width * 0.2;
      const inputH = (plotH * point.input_tokens) / top,
        outputH = (plotH * point.output_tokens) / top;
      svg += `<rect class="bar-input" x="${xpos}" y="${y(0) - inputH}" width="${width * 0.6}" height="${inputH}"/><rect class="bar-output" x="${xpos}" y="${y(0) - inputH - outputH}" width="${width * 0.6}" height="${outputH}"/>`;
    });
  }
  for (const index of [
    ...new Set([
      0,
      Math.floor(points.length / 4),
      Math.floor(points.length / 2),
      Math.floor(points.length * 0.75),
      points.length - 1,
    ]),
  ]) {
    const date = new Date(points[index].at);
    const label =
      statisticsHours === 24
        ? date.toLocaleTimeString("zh-CN", {
            hour: "2-digit",
            minute: "2-digit",
            hour12: false,
          })
        : `${date.getMonth() + 1}/${date.getDate()}`;
    svg += `<text x="${x(index)}" y="${h - 4}" text-anchor="${index === 0 ? "start" : index === points.length - 1 ? "end" : "middle"}">${label}</text>`;
  }
  $(id).innerHTML =
    svg +
    "</svg>" +
    (total
      ? ""
      : `<div class="chart-empty"><span>${kind === "calls" ? "此时段暂无模型请求" : "此时段暂无已报告的 Token 用量"}</span></div>`);
}
async function statistics() {
  const data = await api(`statistics?hours=${statisticsHours}`);
  const summary = data.summary;
  $("stat-calls").textContent = summary.calls.toLocaleString("zh-CN");
  $("stat-result").textContent =
    `成功 ${summary.succeeded} · 失败 ${summary.failed} · 执行中 ${summary.running}`;
  $("stat-tokens").textContent = shortNumber(
    summary.input_tokens + summary.output_tokens,
  );
  $("stat-token-detail").textContent =
    `输入 ${shortNumber(summary.input_tokens)} / 输出 ${shortNumber(summary.output_tokens)}`;
  $("stat-cost").textContent = money(summary.settled_micro_usd);
  $("stat-reserved").textContent =
    `另有 ${money(summary.reserved_micro_usd)} 预留待结算`;
  $("stat-latency").textContent =
    summary.average_ms === null
      ? "—"
      : `${(summary.average_ms / 1000).toFixed(2)} s`;
  $("stat-unknown").textContent = summary.unknown_usage
    ? `${summary.unknown_usage} 次请求用量未知`
    : "成功请求的完整耗时";
  renderChart("request-chart", data.trend, "calls");
  renderChart("token-chart", data.trend, "tokens");
  document.querySelectorAll("[data-hours]").forEach((button) => {
    const selected = Number(button.dataset.hours) === statisticsHours;
    button.classList.toggle("selected", selected);
    button.setAttribute("aria-pressed", String(selected));
  });
}
function lifecycleView(state) {
  $("phase-badge").textContent = state.paused
    ? "运行已暂停"
    : labels[state.phase];
  $("instance-state").textContent =
    `本地实例 · ${state.paused ? "已暂停" : labels[state.phase]}`;
  $("app-version").textContent = `mkbot · ${state.app_version || "alpha"}`;
  document.querySelectorAll("[data-action]").forEach((button) => {
    const allowed = {
      wake: !state.paused && ["sleeping", "winding_down"].includes(state.phase),
      awake: !state.paused && state.phase === "waking",
      pause: !state.paused,
      resume: state.paused,
    };
    button.disabled = !allowed[button.dataset.action];
  });
  const copy = {
    awake: [
      "清醒着，看看近况",
      "可以查看留言、继续计划，也可以安静地等一会儿。",
    ],
    winding_down: [
      "把手头的事做完",
      "等待当前工作收尾，随后按保存的计划入睡。",
    ],
    sleeping: ["正在休息", "留言会先保存，醒来之后再决定回应哪些内容。"],
    waking: ["醒来，看看新留言", "按会话审阅积压留言，再安排接下来的活动。"],
  };
  $("phase-title").textContent = state.paused
    ? "运行已暂停"
    : copy[state.phase][0];
  $("phase-description").textContent = state.paused
    ? "状态已经保留，可以在准备好后恢复。"
    : copy[state.phase][1];
  $("pending-count").textContent = state.inbox_counts
    .filter((x) => ["pending", "deferred"].includes(x.status))
    .reduce((sum, x) => sum + x.count, 0);
  $("running-count").textContent =
    state.activity_counts.find((x) => x.status === "running")?.count || 0;
  $("work-count").textContent = state.work.length;
  $("wake-description").textContent = state.wake_at
    ? `计划醒来：${when(state.wake_at)}`
    : "目前没有唤醒计划";
  $("work-list").innerHTML = state.work.length
    ? state.work
        .map(
          (x) =>
            `<div class="job-line"><div><strong>${escapeHtml(labels[x.kind] || x.kind)}</strong><p>${when(x.started_at)} · ${escapeHtml(x.detail || (x.status === "unknown" ? "结果待核对" : "正在执行"))}</p>${x.status === "unknown" ? `<button class="text-button" data-recover="${escapeHtml(x.id)}">核对结果 →</button>` : ""}</div><span class="badge">${labels[x.status]}</span></div>`,
        )
        .join("")
    : empty("没有执行中或待核对的工作");
}
function jobLines(jobs, controls = false) {
  return jobs.length
    ? jobs
        .map(
          (job) =>
            `<div class="job-line"><div><strong title="${escapeHtml(job.goal)}">${escapeHtml(job.goal)}</strong><p>${escapeHtml(labels[job.lane])} · ${escapeHtml(job.reason)}${job.due_at ? ` · ${when(job.due_at)}` : ""}</p>${controls && job.status === "held" ? `<button class="text-button" data-scheduler-resume="${escapeHtml(job.activity_id)}">核对后继续调度 →</button>` : ""}</div><span class="badge">${escapeHtml(labels[job.status] || job.status)}</span></div>`,
        )
        .join("")
    : empty("还没有调度活动");
}
function recoveryFields() {
  if (!recoveringWork) return;
  const kind = recoveringWork.resolution_kind;
  const needsResult =
    $("recovery-outcome").value === "succeeded" && kind !== "work";
  $("recovery-result-field").hidden = !needsResult;
  $("recovery-result").required = needsResult;
  $("recovery-usage-field").hidden = kind !== "model";
  $("recovery-cancel-option").hidden = kind === "delivery";
  $("recovery-cancel-option").disabled = kind === "delivery";
  $("recovery-result-label").textContent =
    kind === "delivery" ? "平台发送回执（JSON）" : "实际返回结果（JSON）";
  $("recovery-result").placeholder =
    kind === "model"
      ? '{"text": "原模型实际返回的文本", "tool_calls": []}'
      : kind === "tool"
        ? '{"ok": true, "data": {"receipt_id": "实际回执编号"}}'
        : '{"message_id": "平台确认的消息编号"}';
}
async function openRecovery(workId) {
  const request = ++recoveryRequest;
  const item = await api(`work/${encodeURIComponent(workId)}`);
  if (request !== recoveryRequest) return;
  if (item.work.status !== "unknown")
    throw new Error("该工作状态已变化，请刷新后检查");
  recoveringWork = item;
  $("recovery-form").reset();
  const record = item.record || {};
  $("recovery-summary").textContent = [
    labels[item.work.kind] || item.work.kind,
    record.provider,
    record.model,
    record.tool,
    record.conversation_id,
    item.work.activity_id ? `活动 ${item.work.activity_id}` : "",
  ]
    .filter(Boolean)
    .join(" · ");
  recoveryFields();
  $("recovery-editor").hidden = false;
  $("recovery-editor").scrollIntoView({ behavior: "smooth", block: "start" });
}
function schedulerSummary(state) {
  $("scheduler-badge").textContent = state.settings.enabled
    ? "已开启"
    : "未开启";
  $("scheduler-reason").textContent = state.settings.enabled
    ? state.last_reason
    : "模型自动调度未开启；内部聊天、记忆整理与作息使用各自的规则。";
  $("scheduler-next").textContent = state.next_at
    ? when(state.next_at)
    : "等待事件";
  $("scheduler-count").textContent =
    `${state.idle_started_today ?? state.idle_started} / ${state.settings.idle_max_runs_per_day}`;
  $("recent-jobs").innerHTML = jobLines(state.jobs.slice(0, 3));
  $("scheduler-job-list").innerHTML = jobLines(state.jobs.slice(0, 20), true);
}
async function overview() {
  const [state, schedule] = await Promise.all([
    api("status"),
    api("scheduler"),
    statistics(),
  ]);
  lifecycleView(state);
  schedulerSummary(schedule);
}
function fillScheduler(config) {
  schedulerRevision = config.revision;
  schedulerContent = config.content;
  $("scheduler-revision").textContent = `版本 ${schedulerRevision}`;
  for (const [id, key] of [
    ["enabled", "enabled"],
    ["chat", "chat_enabled"],
    ["idle", "autonomous_enabled"],
    ["plans", "run_plans"],
  ])
    $("scheduler-" + id).checked = config.content[key];
  $("scheduler-debounce").value = config.content.debounce_seconds;
  $("scheduler-cooldown").value = config.content.conversation_cooldown_seconds;
  $("scheduler-idle-interval").value =
    config.content.idle_interval_seconds / 60;
  $("scheduler-idle-limit").value = config.content.idle_max_runs_per_day;
  $("scheduler-goal").value = config.content.idle_goal;
  $("scheduler-json").value = JSON.stringify(config.content, null, 2);
}
async function scheduler() {
  const [config, schedule, state] = await Promise.all([
    api("config/scheduler"),
    api("scheduler"),
    api("status"),
  ]);
  fillScheduler({
    ...config,
    content: { ...schedule.settings, ...config.content },
  });
  schedulerSummary(schedule);
  lifecycleView(state);
}
async function saveScheduler(content) {
  const saved = await api("config/scheduler", "PUT", {
    expected_revision: schedulerRevision,
    content,
  });
  fillScheduler(saved);
  schedulerSummary(await api("scheduler"));
  notice("调度配置已保存，下一次安全调度时生效");
}
function activityButtons(item) {
  if (["completed", "cancelled", "failed"].includes(item.status)) return "";
  const id = escapeHtml(item.id);
  if (item.kind === "memory_consolidation")
    return `<a class="source-link" href="#consolidation">查看整理批次</a><button data-transition="${id}" data-status="cancelled">取消</button>`;
  let controls = `<button data-run="${id}" class="primary">运行这一轮</button>`;
  if (["queued", "paused", "waiting", "interrupted"].includes(item.status))
    controls += `<button data-claim="${id}">手动接取</button>`;
  if (item.status === "running")
    controls += `<button data-transition="${id}" data-status="completed">标记完成</button>`;
  if (item.status !== "paused")
    controls += `<button data-transition="${id}" data-status="paused">暂停活动</button>`;
  return (
    controls +
    `<button data-transition="${id}" data-status="cancelled">取消</button>`
  );
}
async function activities() {
  const rows = (await api("activities")).filter(
    (item) => item.kind !== "long_term_goal",
  );
  $("activity-list").innerHTML = rows.length
    ? rows
        .map(
          (x) =>
            `<article class="row-card"><div class="row-top"><strong>${escapeHtml(x.goal)}</strong><span class="badge">${escapeHtml(labels[x.status] || x.status)}</span></div><div class="row-meta">${escapeHtml(x.kind)} · ${when(x.created_at)} · ${x.steps} 步</div>${x.checkpoint.agent?.result?.text ? `<p>${escapeHtml(x.checkpoint.agent.result.text)}</p>` : ""}${x.checkpoint.agent?.stopped_reason ? `<p class="muted">${escapeHtml(x.checkpoint.agent.stopped_reason)}</p>` : ""}<div class="button-row">${activityButtons(x)}<button data-diagnostic-activity="${escapeHtml(x.id)}">查看单轮诊断</button><button data-root-budget="${escapeHtml(x.root_id)}" data-budget-basis="${escapeHtml(x.id)}">查看执行额度</button></div></article>`,
        )
        .join("")
    : empty("还没有运行活动");
}
async function plans() {
  const rows = await api("plans");
  planRows = rows;
  const active = rows.filter(
    (item) => !["completed", "cancelled", "failed"].includes(item.status),
  );
  $("plan-summary").textContent =
    `${active.length} 个未结束目标 · ${active.filter((item) => item.beneficiary_id).length} 个承诺 · ${active.filter((item) => item.overdue).length} 个逾期 · ${active.filter((item) => item.blockers?.length).length} 个等待条件 · ${rows.flatMap((item) => item.changes || []).filter((c) => (c.notice ? ["pending", "sending", "failed", "unknown"].includes(c.notice.status) : ["pending", "cancelling", "cancelled"].includes(c.status))).length} 条变更告知待送达或核对`;
  $("plan-list").innerHTML =
    rows
      .map((item) => {
        const ended = ["completed", "cancelled", "failed"].includes(
          item.status,
        );
        const runs = item.runs
          .map(
            (run) =>
              `<div class="plan-run"><span>${when(run.created_at)} · ${escapeHtml(labels[run.status] || run.status)}${run.reason ? ` · ${escapeHtml(run.reason)}` : ""}</span>${run.scheduler_status === "held" ? `<button data-plan-resume="${escapeHtml(run.id)}">继续这一轮</button>` : ""}</div>`,
          )
          .join("");
        return `<article class="row-card" data-plan-card="${escapeHtml(item.id)}"><div class="row-top"><strong>${escapeHtml(item.goal)}</strong><span class="badge">${escapeHtml(labels[item.status] || item.status)}</span></div><div class="row-meta">${escapeHtml(item.conversation_id || "角色自己的目标")} · ${item.due_at ? `下次 ${when(item.due_at)}` : "未安排下次时间"} · 已执行 ${item.runs.length} 轮</div><dl class="memory-details"><dt>下一步</dt><dd class="plan-text">${escapeHtml(item.next_step || "尚未安排")}</dd><dt>目前进度</dt><dd class="plan-text">${escapeHtml(item.progress || "还没有进展记录")}</dd>${item.last_result ? `<dt>最近结果</dt><dd class="plan-text">${escapeHtml(item.last_result)}</dd>` : ""}</dl>${planFollowup.details(item)}${planChanges.details(item)}${commitments.details(item)}<div class="button-row"><button data-root-budget="${escapeHtml(item.root_id)}" data-budget-basis="${escapeHtml(item.id)}">查看执行额度</button></div>${runs ? `<details><summary>执行记录（${item.runs.length}）</summary>${runs}<button data-plan-activities>查看运行活动</button></details>` : ""}${!ended ? `<div class="button-row"><button data-plan-edit="${escapeHtml(item.id)}">编辑目标</button></div>` : ""}</article>`;
      })
      .join("") || empty("还没有持续目标，可以先记下一件想慢慢完成的事");
}
function planEditor(item = null) {
  editingPlan = item;
  $("plan-editor").hidden = false;
  $("plan-editor-title").textContent = item ? "编辑目标" : "新建目标";
  $("plan-editor-version").textContent = item
    ? `版本 ${item.version} · 已有执行尚未收尾时不能改写目标`
    : "保存目标不会立即调用模型；需开启自动调度与到期计划。";
  $("plan-goal").value = item?.goal || "";
  $("plan-next").value = item?.next_step || "";
  $("plan-next").required = !item || item.status === "waiting";
  $("plan-conversation").value = item?.conversation_id || "";
  $("plan-conversation").disabled = Boolean(item);
  $("plan-due").value = localDate(item?.due_at);
  $("plan-status").value = item?.status || "waiting";
  $("plan-progress").value = item?.progress || "";
  $("plan-status-field").hidden = $("plan-progress-field").hidden = !item;
  $("plan-due").disabled = Boolean(item && item.status !== "waiting");
  planFollowup.fill(item, planRows);
  $("plan-editor").scrollIntoView({ behavior: "smooth", block: "start" });
}
async function inbox() {
  const rows = await api("inbox");
  $("inbox-list").innerHTML = rows.length
    ? rows
        .map(
          (x) =>
            `<article class="row-card"><div class="row-top"><strong>${escapeHtml(x.conversation_id)}</strong><span class="badge">${escapeHtml(labels[x.status] || x.status)}</span></div><p>${escapeHtml(x.payload.text)}</p><div class="row-meta">${escapeHtml(x.sender_id)} · ${when(x.received_at)}${x.reason ? ` · ${escapeHtml(x.reason)}` : ""}</div>${["pending", "deferred"].includes(x.status) ? `<div class="button-row"><button data-review="${x.id}">看过了，无需回复</button></div>` : ""}</article>`,
        )
        .join("")
    : empty("收件箱很安静");
}
function fillPersona(item) {
  revision = item.revision;
  personaContent = item.content || {};
  $("config-revision").textContent = `版本 ${revision}`;
  $("persona-json").value = JSON.stringify(personaContent, null, 2);
  $("persona-name").value = personaContent.name || "";
  $("persona-identity").value = personaContent.identity || "";
  const extraKeys = Object.keys(personaContent).filter(
    (k) => !["name", "identity", "style", "interests"].includes(k),
  );
  $("persona-identity").placeholder =
    !personaContent.identity && extraKeys.length
      ? personaContent.tagline
        ? `当前使用下方结构化完整人设（共 ${extraKeys.length} 项扩展字段）：${personaContent.tagline}`
        : `当前使用下方结构化完整人设（共 ${extraKeys.length} 项扩展字段）`
      : "填写角色自我设定，或在下方完整配置中编辑";
  $("persona-style").value = personaContent.style || "";
  $("persona-interests").value = Array.isArray(personaContent.interests)
    ? personaContent.interests.join("，")
    : "";
  const fullDetails = $("persona-full-details");
  if (fullDetails && extraKeys.length > 0) fullDetails.open = true;
}
async function persona() {
  fillPersona(await api("config/persona"));
}
async function usage() {
  const rows = await api("usage");
  $("usage-list").innerHTML = rows.length
    ? `<table><thead><tr><th>范围</th><th>计量项</th><th>上限</th><th>已结算</th><th>预留</th></tr></thead><tbody>${rows.map((x) => `<tr><td>${escapeHtml(x.scope)}</td><td>${escapeHtml(x.metric)}</td><td>${x.limit_value}</td><td>${x.settled}</td><td>${x.reserved}</td></tr>`).join("")}</tbody></table>`
    : empty("尚未配置资源额度");
  await rootBudgets.load();
}
async function audit() {
  const rows = await api("audit");
  $("audit-list").innerHTML =
    rows
      .map(
        (x) =>
          `<div class="log-row"><time>${when(x.occurred_at)}</time><div>${escapeHtml(x.event_type)}<p>${escapeHtml(JSON.stringify(x.data))}</p></div></div>`,
      )
      .join("") || empty("暂无运行记录");
}
async function models() {
  const [config, calls] = await Promise.all([
    api("config/models"),
    api("model-calls"),
  ]);
  modelsRevision = config.revision;
  $("models-revision").textContent = `版本 ${modelsRevision}`;
  $("models-json").value = JSON.stringify(config.content, null, 2);
  $("model-call-list").innerHTML = calls.length
    ? calls
        .map(
          (call) =>
            `<div class="row-card"><div class="row-top"><strong>${escapeHtml(call.model)}</strong><span class="badge">${escapeHtml(labels[call.status] || call.status)}</span></div><p>${escapeHtml(call.provider)} · ${escapeHtml(call.role)} · 第 ${call.attempt} 次 · ${call.elapsed_ms ?? "—"} ms</p><div class="row-meta">${when(call.started_at)} · ${call.usage ? `输入 ${call.usage.input_tokens} / 输出 ${call.usage.output_tokens} token` : "用量未知，保留预留"}${call.error_kind ? ` · ${escapeHtml(call.error_kind)}` : ""}</div><div class="button-row"><button data-diagnostic-call="${escapeHtml(call.id)}">查看调用输入与结果</button></div></div>`,
        )
        .join("")
    : empty("还没有模型调用记录");
}
async function plugins() {
  const rows = await api("plugins");
  $("plugin-list").innerHTML = rows.length
    ? rows
        .map(
          (item) =>
            `<article class="row-card"><div class="row-top"><strong>${escapeHtml(item.name)}</strong><span class="badge">${escapeHtml(item.version)}</span></div><p>${escapeHtml(item.description)}</p><p class="muted">${escapeHtml(item.instructions)}</p><div class="row-meta">${escapeHtml(item.tools.join(" · "))}</div></article>`,
        )
        .join("")
    : empty("还没有加载能力插件");
}
const splitIds = (value) =>
  value
    .split(/[,，\n]/)
    .map((x) => x.trim())
    .filter(Boolean);
const scopeText = (scope) =>
  scope
    .map((x) => (x === "*" ? "所有会话" : x === "@self" ? "角色内部" : x))
    .join("、");
function memoryCard(item, editable = true) {
  const expired = item.valid_until && new Date(item.valid_until) <= new Date();
  return `<article class="row-card memory-card">
    <div class="row-top"><strong>${escapeHtml(item.subjects.join(" · ") || "已清理人物信息")}<span class="type-label">${escapeHtml(labels[item.kind])}</span></strong><span class="badge">${escapeHtml(labels[item.tier] || "长期")}${item.bucket === "protected" ? " · 保护中" : ""}${expired ? " · 已过期" : ""}${item.status === "pending" ? " · 待核对" : item.status && item.status !== "active" ? " · " + escapeHtml(labels[item.status] || item.status) : ""}</span></div>
    <p>${escapeHtml(item.content || "内容已遗忘")}</p>
    ${item.recall_explanation ? `<p class="muted small-copy">${item.recall_explanation.mode === "browse" ? "浏览结果：按重要性、活跃度与时间选择。" : `匹配词：${escapeHtml(item.recall_explanation.matched_terms.slice(0, 8).join("、"))}${item.recall_explanation.matched_terms.length > 8 ? " 等" : ""}。关键词匹配不代表内容已经核实。`}</p>` : ""}
    <div class="row-meta">${escapeHtml(labels[item.confidence])} · 版本 ${item.revision}${item.current_activation !== undefined ? ` · 当前活跃度 ${Number(item.current_activation).toFixed(2)}` : ""} · ${when(item.occurred_at)}</div>
    <details><summary>范围与来源</summary><dl class="memory-details">
      ${item.use_scope ? `<dt>可用于</dt><dd>${escapeHtml(scopeText(item.use_scope))}</dd><dt>可表达给</dt><dd>${escapeHtml(scopeText(item.disclosure_scope))}</dd>` : ""}
      <dt>有效至</dt><dd>${item.valid_until ? when(item.valid_until) : "未设截止时间"}</dd>
      <dt>根来源</dt><dd>${memorySources(item)}</dd>
      <dt>记录编号</dt><dd>${escapeHtml(item.id)}</dd></dl></details>
    ${editable ? `<div class="button-row">${item.status === "active" ? `<button data-memory-edit="${item.id}">编辑</button><button data-memory-forget="${item.id}" class="danger-text">遗忘</button>` : `<span class="badge">${escapeHtml(labels[item.status])}</span>`}<button data-memory-history="${item.id}">修订记录</button><button data-memory-dependencies="${item.id}">查看依赖</button></div>` : ""}
  </article>`;
}
async function memoryList() {
  const params = new URLSearchParams({
    limit: "20",
    offset: String(memoryOffset),
  });
  for (const [key, id] of [
    ["tier", "memory-tier"],
    ["status", "memory-status"],
    ["subject", "memory-subject"],
  ]) {
    if ($(id).value.trim()) params.set(key, $(id).value.trim());
  }
  const rows = await api(`memory?${params}`);
  $("memory-list").innerHTML =
    rows.map((item) => memoryCard(item)).join("") ||
    empty("这个范围还没有记忆");
  $("memory-page").textContent =
    `第 ${memoryOffset / 20 + 1} 页 · ${rows.length} 条`;
  $("memory-prev").disabled = memoryOffset === 0;
  $("memory-next").disabled = rows.length < 20;
}
async function memory() {
  await memoryList();
  const config = await api("config/memory");
  memoryRevision = config.revision;
  $("memory-settings-json").value = JSON.stringify(config.content, null, 2);
  $("memory-settings-version").textContent = `版本 ${memoryRevision}`;
}
function localDate(value) {
  if (!value) return "";
  const date = new Date(value);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000)
    .toISOString()
    .slice(0, 16);
}
function memoryEditor(item = null) {
  editingMemory = item;
  memoryDependencies.clearImpact();
  $("memory-edit-preview").hidden = !item;
  $("memory-editor").hidden = false;
  $("memory-editor-title").textContent = item ? "修改记忆" : "录入记忆";
  $("memory-editor-version").textContent = item
    ? `基于版本 ${item.revision}`
    : "新建人工来源";
  $("memory-kind").value = item?.kind || "preference";
  $("memory-subjects").value = item?.subjects.join(", ") || "";
  $("memory-kind").disabled = $("memory-subjects").disabled = Boolean(item);
  $("memory-edit-tier").value = item?.tier === "long" ? "long" : "recent";
  $("memory-importance").value = item?.importance ?? 0.5;
  $("memory-content").value = item?.content || "";
  $("memory-use").value = item?.use_scope.join(", ") || "@self";
  $("memory-disclosure").value = item?.disclosure_scope.join(", ") || "";
  $("memory-expiry").value = localDate(item?.valid_until);
  $("memory-expiry").required = item?.kind === "current_state";
  $("memory-disclosure-field").hidden = $("memory-sharing-label").hidden =
    !item;
  $("memory-disclosure").required = Boolean(item);
  $("memory-use-label").textContent = item
    ? "可以用于哪些会话"
    : "可用与表达范围";
  $("memory-sharing").checked = false;
  $("memory-editor").scrollIntoView({ behavior: "smooth", block: "start" });
}
const relationshipAxes = {
  familiarity: "熟悉程度",
  affinity: "亲近倾向",
  trust: "信任倾向",
};
function relationshipScores(scores) {
  return Object.entries(relationshipAxes)
    .map(([axis, label]) => {
      const value = Number(scores[axis]);
      const minimum = axis === "familiarity" ? 0 : -100;
      return `<div class="relationship-score"><span>${label}</span><strong>${value}</strong><meter min="${minimum}" max="100" value="${value}" aria-label="${label} ${value}"></meter><small>${minimum} ～ 100</small></div>`;
    })
    .join("");
}
function renderPerson(item) {
  $("person-name").textContent =
    selectedPerson.label || selectedPerson.subject_id;
  $("person-identity").textContent = selectedPerson.subject_id;
  $("person-version").textContent = `版本 ${selectedPerson.version}`;
  $("person-scores").innerHTML = relationshipScores(item.scores);
  $("person-commitments").innerHTML = commitments.person(item.commitments);
  $("person-preview-caption").textContent = item.audience
    ? `当前范围：${item.audience} · 仅显示该受众可用的关系依据。`
    : "管理者总览包含各个会话的有效依据。角色聊天时会按受众重新筛选。";
  $("person-changes").innerHTML =
    item.changes
      .map((change) => {
        let status = change.status === "pending" ? "等待本轮完成" : "已记录";
        if (change.status === "discarded") status = "未采用";
        else if (change.status === "applied" && !change.evidence_valid)
          status = "依据已失效";
        else if (change.status === "applied" && !change.contributes)
          status = "已被新基准替代";
        const requested = change.status === "pending";
        const scores = Object.entries(relationshipAxes)
          .map(([axis, label]) => {
            const value = Number(
              requested ? change.requested[axis] : change[axis],
            );
            return `${label} ${change.kind === "delta" && value > 0 ? "+" : ""}${value}`;
          })
          .join(" · ");
        return `<div class="relationship-change"><div class="row-top"><strong>${change.kind === "baseline" ? "人工设定基准" : "相处中的变化"}</strong><span class="badge">${status}</span></div><p>${escapeHtml(change.reason)}</p><div class="row-meta">${escapeHtml(scores)}<br>${when(change.applied_at || change.created_at)} · ${escapeHtml(change.use_scope.join("、"))}</div></div>`;
      })
      .join("") || empty("这个范围里还没有可用的关系记录");
}
async function selectPerson(subject) {
  const request = ++personRequest;
  const changed = selectedPerson?.subject_id !== subject;
  const item = await api(`people/${encodeURIComponent(subject)}`);
  if (request !== personRequest) return;
  selectedPerson = item;
  if (changed) {
    $("person-preview-mode").value = "all";
    $("person-audience-field").hidden = true;
    $("person-audience").required = false;
  }
  $("person-detail").hidden = false;
  $("person-empty").hidden = true;
  document.querySelectorAll("[data-person]").forEach((button) => {
    const selected = button.dataset.person === subject;
    button.classList.toggle("selected", selected);
    button.setAttribute("aria-pressed", String(selected));
  });
  const mode = $("person-preview-mode").value;
  const audience =
    mode === "self" ? "@self" : $("person-audience").value.trim();
  const view =
    mode === "all"
      ? item
      : await api(
          `people/${encodeURIComponent(subject)}?${new URLSearchParams({ audience })}`,
        );
  if (request === personRequest) renderPerson(view);
}
async function peopleList() {
  const params = new URLSearchParams({
    query: $("people-query").value.trim(),
    offset: String(peopleOffset),
  });
  const rows = await api(`people?${params}`);
  $("people-list").innerHTML =
    rows
      .map(
        (item) =>
          `<button class="person-entry" data-person="${escapeHtml(item.subject_id)}"><span class="person-avatar">${icon("person")}</span><span><strong>${escapeHtml(item.label || item.subject_id)}</strong><small>${escapeHtml(item.subject_id)}</small><small>熟悉 ${Number(item.scores.familiarity)} · 亲近 ${Number(item.scores.affinity)}</small></span></button>`,
      )
      .join("") || empty("还没有匹配的人物");
  $("people-count").textContent = `本页 ${rows.length} 人`;
  $("people-page").textContent = `第 ${peopleOffset / 50 + 1} 页`;
  $("people-prev").disabled = peopleOffset === 0;
  $("people-next").disabled = rows.length < 50;
  const chosen =
    rows.find((item) => item.subject_id === selectedPerson?.subject_id) ||
    rows[0];
  if (chosen) await selectPerson(chosen.subject_id);
  else {
    personRequest++;
    selectedPerson = null;
    $("person-detail").hidden = true;
    $("person-empty").hidden = false;
  }
}
function fillRelationshipSettings(config) {
  relationshipRevision = config.revision;
  relationshipContent = config.content;
  $("relationship-version").textContent = `版本 ${config.revision}`;
  $("relationship-auto").checked = config.content.automatic_updates;
  $("relationship-bonus").value = config.content.attention_bonus;
  $("relationship-commitment-bonus").value =
    config.content.commitment_bonus ?? 5;
  for (const axis of Object.keys(relationshipAxes))
    for (const period of ["step", "daily"]) {
      $(`relationship-${axis}-${period}`).value =
        config.content[`${axis}_${period}`];
    }
}
async function people() {
  const [config] = await Promise.all([
    api("config/relationships"),
    peopleList(),
  ]);
  fillRelationshipSettings(config);
}
function personEditor(item = null) {
  editingPerson = item;
  $("person-editor").hidden = false;
  $("person-editor-title").textContent = item ? "调整关系基准" : "登记人物";
  $("person-editor-version").textContent = item
    ? `基于版本 ${item.version}`
    : "初次登记";
  $("person-id").value = item?.subject_id || "";
  $("person-id").disabled = Boolean(item);
  $("person-label").value = item?.label || "";
  for (const axis of Object.keys(relationshipAxes))
    $(`person-${axis}`).value = item?.scores[axis] ?? 0;
  $("person-scope").value = "@self";
  $("person-reason").value = "";
  $("person-editor").scrollIntoView({ behavior: "smooth", block: "start" });
}
const chat = createChat({
  api,
  getToken: () => (authRequired ? token : ""),
  isActive: () => currentView === "chat" && entered,
  navigate,
  notice,
});
const consolidation = createConsolidation({
  api,
  action,
  notice,
  escapeHtml,
  when,
  memoryCard,
});
const selfContext = createSelfContext({
  api,
  action,
  notice,
  escapeHtml,
  when,
  memoryCard,
  addMemory: async () => {
    await navigate("memory");
    memoryEditor();
    $("memory-subjects").value = "self";
    $("memory-kind").value = "experience";
    $("memory-expiry").required = false;
  },
  manageMemories: async () => {
    memoryOffset = 0;
    $("memory-subject").value = "self";
    $("memory-tier").value = "";
    $("memory-status").value = "active";
    await navigate("memory");
  },
});
const body = createBody({
  api,
  action,
  notice,
  escapeHtml,
  when,
  onStatus: lifecycleView,
});
const affect = createAffect({
  api,
  action,
  notice,
  escapeHtml,
  when,
  memoryCard,
});
const memoryReview = createMemoryReview({
  api,
  action,
  notice,
  escapeHtml,
  when,
  memoryCard,
});
const rootBudgets = createRootBudgets({
  api,
  action,
  notice,
  navigate,
  escapeHtml,
  when,
  openPlan: async (id) => {
    await navigate("plans");
    planEditor(await api(`plans/${id}`));
  },
  openRecovery: async (id) => {
    await navigate("overview");
    await openRecovery(id);
  },
});
const loaders = {
  diagnostics: () => diagnostics.enter(),
  curiosity: () => curiosity.enter(),
  outreach: () => outreach.enter(),
  chat: () => chat.enter(),
  consolidation: () => consolidation.enter(),
  reviews: () => memoryReview.enter(),
  self: () => selfContext.enter(),
  body: () => body.enter(),
  affect: () => affect.enter(),
  overview,
  plans,
  scheduler,
  activities,
  inbox,
  persona,
  memory,
  people,
  models,
  plugins,
  usage,
  audit,
};
const outreach = createOutreach({ api, action, notice, navigate, when });
const curiosity = createCuriosity({
  api,
  action,
  notice,
  navigate,
  when,
  openPlan: async (id, edit) => {
    await navigate("plans");
    if (edit) planEditor(await api(`plans/${id}`));
    else
      document
        .querySelector(`[data-plan-card="${CSS.escape(id)}"]`)
        ?.scrollIntoView({ behavior: "smooth", block: "start" });
  },
});
const memoryDependencies = createMemoryDependencies({ api, action, notice });
const diagnostics = createDiagnostics({
  api,
  action,
  notice,
  navigate,
  when,
  isActive: () => currentView === "diagnostics",
  openRecovery: async (id) => {
    await navigate("overview");
    await openRecovery(id);
  },
});
async function loadView() {
  await loaders[currentView]();
  $("updated").textContent =
    `更新于 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`;
}
async function enter() {
  lifecycleView(await api("status"));
  entered = true;
  if (authRequired && token) sessionStorage.setItem("mkbot-token", token);
  else sessionStorage.removeItem("mkbot-token");
  $("login").hidden = true;
  $("workspace").hidden = false;
  await navigate(location.hash.slice(1) || "overview");
}
$("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  token = $("token").value.trim();
  try {
    await enter();
    $("token").value = "";
  } catch (error) {
    $("login-error").textContent = error.message;
  }
});
$("logout").addEventListener("click", () => {
  sessionStorage.removeItem("mkbot-token");
  token = "";
  entered = false;
  location.reload();
});
async function navigate(view) {
  memoryDependencies.stop();
  diagnostics.stop();
  chat.stop();
  consolidation.stop();
  memoryReview.stop();
  selfContext.stop();
  body.stop();
  affect.stop();
  currentView = titles[view] ? view : "overview";
  document.body.classList.toggle("chat-mode", currentView === "chat");
  document.querySelectorAll(".view").forEach((element) => {
    element.hidden = element.id !== currentView;
  });
  document.querySelectorAll("nav button").forEach((button) => {
    const selected = button.dataset.view === currentView;
    button.classList.toggle("selected", selected);
    if (selected) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  });
  $("page-title").textContent = $("breadcrumb-title").textContent =
    titles[currentView];
  $("page-description").textContent = descriptions[currentView];
  $("notice").hidden = true;
  history.replaceState(null, "", "#" + currentView);
  if (window.matchMedia("(max-width: 700px)").matches) setCollapsed(true);
  window.scrollTo({ top: 0 });
  await loadView();
}
document.querySelectorAll("nav button").forEach((button) => {
  button.title = titles[button.dataset.view];
  button.setAttribute("aria-label", titles[button.dataset.view]);
  button.addEventListener("click", () =>
    action(() => navigate(button.dataset.view)),
  );
});
document
  .querySelectorAll("[data-go]")
  .forEach((button) =>
    button.addEventListener("click", () =>
      action(() => navigate(button.dataset.go)),
    ),
  );
document.querySelectorAll("[data-hours]").forEach((button) =>
  button.addEventListener("click", () =>
    action(async () => {
      statisticsHours = Number(button.dataset.hours);
      await statistics();
    }),
  ),
);
$("sidebar")
  .querySelector(".brand")
  .addEventListener("click", (event) => {
    event.preventDefault();
    action(() => navigate("overview"));
  });
window.addEventListener("hashchange", () => {
  if (entered) action(() => navigate(location.hash.slice(1) || "overview"));
});
$("scheduler-form").addEventListener("submit", (event) => {
  event.preventDefault();
  action(() =>
    saveScheduler({
      ...schedulerContent,
      enabled: $("scheduler-enabled").checked,
      chat_enabled: $("scheduler-chat").checked,
      autonomous_enabled: $("scheduler-idle").checked,
      run_plans: $("scheduler-plans").checked,
      debounce_seconds: Number($("scheduler-debounce").value),
      conversation_cooldown_seconds: Number($("scheduler-cooldown").value),
      idle_interval_seconds: Math.round(
        Number($("scheduler-idle-interval").value) * 60,
      ),
      idle_max_runs_per_day: Number($("scheduler-idle-limit").value),
      idle_goal: $("scheduler-goal").value,
    }),
  );
});
$("reload-scheduler").addEventListener("click", () => action(scheduler));
$("save-scheduler-json").addEventListener("click", () =>
  action(() => saveScheduler(JSON.parse($("scheduler-json").value))),
);
$("scheduler-job-list").addEventListener("click", (event) => {
  const button = event.target.closest("[data-scheduler-resume]");
  if (button)
    action(async () => {
      await api(`scheduler/${button.dataset.schedulerResume}/resume`, "POST");
      await scheduler();
      notice("已接回调度；原有预算与步骤计数继续保留");
    });
});
$("persona-fields-form").addEventListener("submit", (event) => {
  event.preventDefault();
  action(async () => {
    const content = {
      ...personaContent,
      name: $("persona-name").value,
      style: $("persona-style").value,
      interests: splitIds($("persona-interests").value),
    };
    const identityVal = $("persona-identity").value.trim();
    if (identityVal) content.identity = identityVal;
    else if ("identity" in content && Object.keys(content).length <= 4) content.identity = "";
    else delete content.identity;
    fillPersona(
      await api("config/persona", "PUT", {
        expected_revision: revision,
        content,
      }),
    );
    notice("人格配置已保存，新活动将读取这个版本");
  });
});
$("refresh").addEventListener("click", () => action(loadView));
document.querySelectorAll("[data-action]").forEach((button) =>
  button.addEventListener("click", () =>
    action(async () => {
      await api(`lifecycle/${button.dataset.action}`, "POST");
      lifecycleView(await api("status"));
      schedulerSummary(await api("scheduler"));
      notice("状态已更新");
    }),
  ),
);
$("sleep-form").addEventListener("submit", (e) => {
  e.preventDefault();
  action(async () => {
    const wake = new Date($("wake-time").value).toISOString();
    await api("lifecycle/sleep", "POST", {
      earliest_wake_at: wake,
      latest_wake_at: wake,
      reason: "管理面板设置的休息计划",
    });
    lifecycleView(await api("status"));
    schedulerSummary(await api("scheduler"));
    notice("睡眠计划已保存");
  });
});
$("activity-form").addEventListener("submit", (e) => {
  e.preventDefault();
  action(async () => {
    await api("activities", "POST", {
      kind: "plan",
      goal: $("goal").value,
      origin: "operator",
    });
    $("goal").value = "";
    await activities();
    notice("活动已保存");
  });
});
const planFollowup = createPlanFollowup({ escapeHtml, when, localDate });
const commitments = createCommitments({
  api,
  action,
  notice,
  when,
  refresh: loadView,
  openPlan: async (id) => {
    await navigate("plans");
    document
      .querySelector(`[data-plan-card="${CSS.escape(id)}"]`)
      ?.scrollIntoView({ behavior: "smooth", block: "start" });
  },
});
const planChanges = createPlanChanges({
  api,
  action,
  notice,
  refresh: plans,
  escapeHtml,
  when,
  localDate,
});
$("plan-new").addEventListener("click", () => planEditor());
$("plan-editor-close").addEventListener("click", () => {
  $("plan-editor").hidden = true;
});
$("plan-status").addEventListener("change", () => {
  const stopped = $("plan-status").value !== "waiting";
  $("plan-next").required = !stopped;
  $("plan-due").disabled = stopped;
  if (stopped) $("plan-due").value = "";
});
$("plan-form").addEventListener("submit", (event) => {
  event.preventDefault();
  action(async () => {
    const data = {
      ...planFollowup.read(),
      goal: $("plan-goal").value,
      next_step: $("plan-next").value,
      due_at: $("plan-due").value
        ? editingPlan && $("plan-due").value === localDate(editingPlan.due_at)
          ? editingPlan.due_at
          : new Date($("plan-due").value).toISOString()
        : null,
    };
    if (editingPlan) {
      await api(`plans/${editingPlan.id}`, "PUT", {
        ...data,
        expected_version: editingPlan.version,
        progress: $("plan-progress").value,
        status: $("plan-status").value,
        completion_note: $("plan-completion-note").value,
        completion_receipt: $("plan-completion-receipt").value,
      });
    } else {
      await api("plans", "POST", {
        ...data,
        conversation_id: $("plan-conversation").value.trim() || null,
      });
    }
    $("plan-editor").hidden = true;
    await plans();
    notice("目标已保存");
  });
});
$("plan-list").addEventListener("click", (event) => {
  const button = event.target.closest("button");
  if (!button) return;
  action(async () => {
    if (button.dataset.planEdit)
      planEditor(await api(`plans/${button.dataset.planEdit}`));
    else if (button.dataset.planRetry) {
      await api(
        `plans/${button.dataset.planId}/deliveries/${button.dataset.planRetry}/retry`,
        "POST",
      );
      await plans();
      notice("已重新排队原投递，目标执行不会重做");
    } else if (button.dataset.planResume) {
      await api(`scheduler/${button.dataset.planResume}/resume`, "POST");
      await plans();
      notice("已接回原来的执行轮次，累计额度保留");
    } else if (button.hasAttribute("data-plan-activities"))
      await navigate("activities");
  });
});
$("work-list").addEventListener("click", (event) => {
  const button = event.target.closest("[data-recover]");
  if (button) action(() => openRecovery(button.dataset.recover));
});
$("recovery-outcome").addEventListener("change", recoveryFields);
$("recovery-close").addEventListener("click", () => {
  recoveryRequest++;
  recoveringWork = null;
  $("recovery-editor").hidden = true;
});
$("recovery-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const item = recoveringWork;
  const button = $("recovery-save");
  if (!item || button.disabled) return;
  action(async () => {
    button.disabled = true;
    try {
      const outcome = $("recovery-outcome").value;
      const detail = $("recovery-detail").value.trim();
      if (!detail) throw new Error("请填写核对依据");
      let response;
      if (item.resolution_kind === "delivery") {
        response = await api(`deliveries/${item.record.id}/reconcile`, "POST", {
          status: outcome === "succeeded" ? "sent" : "failed",
          detail,
          receipt:
            outcome === "succeeded"
              ? JSON.parse($("recovery-result").value)
              : null,
        });
      } else {
        const payload = { outcome, detail };
        if (
          outcome === "succeeded" &&
          ["model", "tool"].includes(item.resolution_kind)
        )
          payload[
            item.resolution_kind === "model" ? "model_reply" : "tool_result"
          ] = JSON.parse($("recovery-result").value);
        if (
          item.resolution_kind === "model" &&
          $("recovery-usage").value.trim()
        )
          payload.usage = JSON.parse($("recovery-usage").value);
        response = await api(`work/${item.work.id}/resolve`, "POST", payload);
      }
      if (recoveringWork?.work.id === item.work.id) {
        recoveringWork = null;
        $("recovery-editor").hidden = true;
      }
      await overview();
      notice(
        item.resolution_kind === "delivery"
          ? "投递回执已保存，消息和工作状态已同步。"
          : response.context_valid === false
            ? "核对已保存；原资料已失效，旧结果已丢弃，请重新建立活动。"
            : "核对已保存，可从运行活动或调度页继续原活动；累计费用与次数保留。",
      );
    } finally {
      button.disabled = false;
    }
  });
});
$("activity-list").addEventListener("click", (e) => {
  const button = e.target.closest("button");
  if (
    !button ||
    !(button.dataset.run || button.dataset.claim || button.dataset.transition)
  )
    return;
  action(async () => {
    button.disabled = true;
    try {
      if (button.dataset.run) {
        notice("正在执行这一轮活动…");
        const result = await api(
          `activities/${button.dataset.run}/run`,
          "POST",
        );
        notice(result.reason || "这一轮活动已完成");
      } else if (button.dataset.claim)
        await api(`activities/${button.dataset.claim}/claim`, "POST");
      else
        await api(
          `activities/${button.dataset.transition}/transition`,
          "POST",
          { status: button.dataset.status },
        );
      await activities();
    } finally {
      button.disabled = false;
    }
  });
});
$("message-form").addEventListener("submit", (e) => {
  e.preventDefault();
  action(async () => {
    await api("inbox", "POST", {
      source: "local-panel",
      external_id: crypto.randomUUID(),
      conversation_id: $("conversation").value,
      sender_id: "local-friend",
      text: $("message").value,
      occurred_at: new Date().toISOString(),
    });
    $("message").value = "";
    await inbox();
    notice("留言已保存");
  });
});
$("inbox-list").addEventListener("click", (e) => {
  const button = e.target.closest("[data-review]");
  if (button)
    action(async () => {
      await api("inbox/review", "POST", {
        event_ids: [button.dataset.review],
        decision: "no_reply",
        reason: "操作者已查看，无需回复",
      });
      await inbox();
    });
});
$("persona-form").addEventListener("submit", (e) => {
  e.preventDefault();
  action(async () => {
    const content = JSON.parse($("persona-json").value);
    const saved = await api("config/persona", "PUT", {
      expected_revision: revision,
      content,
    });
    fillPersona(saved);
    notice("人格完整配置已保存，新活动将读取这个版本");
  });
});
$("reload-persona").addEventListener("click", () => action(persona));
$("models-form").addEventListener("submit", (e) => {
  e.preventDefault();
  action(async () => {
    const content = JSON.parse($("models-json").value);
    const saved = await api("config/models", "PUT", {
      expected_revision: modelsRevision,
      content,
    });
    modelsRevision = saved.revision;
    $("models-revision").textContent = `版本 ${modelsRevision}`;
    notice("模型配置已保存，下一次新请求生效");
  });
});
$("reload-models").addEventListener("click", () => action(models));
$("memory-filter").addEventListener("submit", (e) => {
  e.preventDefault();
  memoryOffset = 0;
  action(memoryList);
});
$("memory-prev").addEventListener("click", () => {
  memoryOffset = Math.max(0, memoryOffset - 20);
  action(memoryList);
});
$("memory-next").addEventListener("click", () => {
  memoryOffset += 20;
  action(memoryList);
});
$("memory-new").addEventListener("click", () => memoryEditor());
$("memory-editor-close").addEventListener("click", () => {
  memoryDependencies.clearImpact();
  $("memory-editor").hidden = true;
});
$("memory-history-close").addEventListener("click", () => {
  $("memory-history").hidden = true;
});
$("memory-kind").addEventListener("change", () => {
  $("memory-expiry").required = $("memory-kind").value === "current_state";
});
function memoryContentValues() {
  const expiry = $("memory-expiry").value;
  return {
    content: $("memory-content").value,
    tier: $("memory-edit-tier").value,
    importance: Number($("memory-importance").value),
    valid_until:
      editingMemory && expiry === localDate(editingMemory.valid_until)
        ? editingMemory.valid_until
        : expiry
          ? new Date(expiry).toISOString()
          : null,
  };
}
function memoryEditValues() {
  return {
    ...memoryContentValues(),
    expected_revision: editingMemory.revision,
    use_scope: splitIds($("memory-use").value),
    disclosure_scope: splitIds($("memory-disclosure").value),
    allow_wider_sharing: $("memory-sharing").checked,
  };
}
$("memory-edit-form").addEventListener("input", () =>
  memoryDependencies.clearImpact(),
);
$("memory-edit-preview").addEventListener("click", () =>
  action(async () => {
    if (editingMemory)
      await memoryDependencies.preview(editingMemory.id, memoryEditValues());
  }),
);
$("memory-edit-form").addEventListener("submit", (e) => {
  e.preventDefault();
  action(async () => {
    const content = memoryContentValues();
    if (editingMemory) {
      await api(`memory/${editingMemory.id}`, "PUT", memoryEditValues());
    } else {
      await api("memory", "POST", {
        ...content,
        kind: $("memory-kind").value,
        subjects: splitIds($("memory-subjects").value),
        scope: splitIds($("memory-use").value),
      });
    }
    $("memory-editor").hidden = true;
    await memoryList();
    $("memory-preview-result").replaceChildren();
    memoryDependencies.clearImpact();
    notice("记忆已保存；有实际变更时按已登记依赖处理旧版本");
  });
});
$("memory-list").addEventListener("click", (e) => {
  const button = e.target.closest("button");
  if (!button) return;
  action(async () => {
    if (button.dataset.memoryEdit)
      memoryEditor(await api(`memory/${button.dataset.memoryEdit}`));
    if (button.dataset.memoryHistory) {
      const rows = await api(`memory/${button.dataset.memoryHistory}/history`);
      $("memory-history-content").innerHTML = rows
        .map((row) => memoryCard(row, false))
        .join("");
      $("memory-history").hidden = false;
      $("memory-history").scrollIntoView({
        behavior: "smooth",
        block: "start",
      });
    }
    if (button.dataset.memoryForget) {
      forgettingMemory = await api(
        `memory/${button.dataset.memoryForget}/forget-preview`,
      );
      $("memory-forget-impact").textContent =
        `将遗忘 ${forgettingMemory.affected_ids.length} 条记忆，阻止从 ${forgettingMemory.source_count} 个旧来源重新提炼，其中 ${forgettingMemory.context_source_count || 0} 项为范围依赖。遗忘覆盖全部实际输入，这些数量不等于事实确认次数。`;
      $("memory-forget-dialog").showModal();
    }
  });
});
$("memory-forget-cancel").addEventListener("click", () => {
  $("memory-forget-dialog").close();
  forgettingMemory = null;
});
$("memory-forget-confirm").addEventListener("click", () =>
  action(async () => {
    if (!forgettingMemory) return;
    const result = await api(`memory/${forgettingMemory.id}/forget`, "POST", {
      expected_revision: forgettingMemory.expected_revision,
    });
    $("memory-forget-dialog").close();
    forgettingMemory = null;
    $("memory-editor").hidden = $("memory-history").hidden = true;
    $("memory-preview-result").replaceChildren();
    $("memory-history-content").replaceChildren();
    $("memory-content").value = "";
    await memoryList();
    notice(`已遗忘 ${result.affected_ids.length} 条相关记忆，原始聊天日志保留`);
  }),
);
let memoryReplayReport = null;
$("memory-replay-run").addEventListener("click", () =>
  action(async () => {
    $("memory-replay-run").disabled = true;
    $("memory-replay-status").textContent = "正在独立临时实例中回放，请稍候…";
    try {
      const report = await api("memory/replay", "POST");
      memoryReplayReport = report;
      $("memory-replay-status").textContent =
        `${report.passed} / ${report.cases} 个场景通过，${report.failed} 项未通过。真实模型调用：${report.real_model_calls}。`;
      $("memory-replay-download").hidden = false;
      $("memory-replay-result").innerHTML = [
        ["召回", report.retrieval],
        ["整理输出", report.consolidation],
      ]
        .map(
          ([name, rows]) =>
            `<details><summary>${name} · ${rows.filter((row) => row.passed).length} / ${rows.length} 通过</summary>${rows.map((row) => `<article class="row-card"><div class="row-top"><strong>${escapeHtml(row.id)} · ${escapeHtml(row.description || "回放场景")}</strong><span class="badge">${row.passed ? "通过" : "未通过"}</span></div>${row.passed ? "" : `<p class="error">${escapeHtml(row.error || "与标注结果不同，请下载报告查看缺失、额外内容和属性差异。")}</p>`}</article>`).join("")}</details>`,
        )
        .join("");
    } catch (error) {
      $("memory-replay-status").textContent = memoryReplayReport
        ? "本次回放未完成，上一份报告仍可下载。"
        : "本次回放未完成，请查看错误提示。";
      throw error;
    } finally {
      $("memory-replay-run").disabled = false;
    }
  }),
);
$("memory-replay-download").addEventListener("click", () => {
  if (!memoryReplayReport) return;
  const url = URL.createObjectURL(
    new Blob([JSON.stringify(memoryReplayReport, null, 2)], {
      type: "application/json;charset=utf-8",
    }),
  );
  const link = document.createElement("a");
  link.href = url;
  link.download = "mkbot-memory-replay.json";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});
$("memory-preview-form").addEventListener("submit", (e) => {
  e.preventDefault();
  action(async () => {
    const audience = $("memory-audience").value.trim();
    const subject = $("memory-preview-subject").value.trim();
    let rows;
    let caption = "";
    if ($("memory-preview-mode").value === "profile") {
      if (!subject) throw new Error("查看画像需要填写人物 ID");
      const profile = await api("memory/profile", "POST", {
        subject,
        audience,
      });
      rows = profile.items;
      caption = `<p class="muted">当前范围内有 ${rows.length} 条长期记录，来自 ${profile.independent_sources} 个独立根来源。</p>`;
    } else {
      rows = await api("memory/search", "POST", {
        audience,
        query: $("memory-query").value,
        subjects: subject ? [subject] : null,
      });
    }
    $("memory-preview-result").innerHTML =
      caption +
      (rows.map((row) => memoryCard(row, false)).join("") ||
        empty("此受众范围内没有符合条件的记忆"));
  });
});
$("memory-settings-form").addEventListener("submit", (e) => {
  e.preventDefault();
  action(async () => {
    const config = await api("config/memory", "PUT", {
      expected_revision: memoryRevision,
      content: JSON.parse($("memory-settings-json").value),
    });
    memoryRevision = config.revision;
    $("memory-settings-version").textContent = `版本 ${memoryRevision}`;
    notice("记忆规则已保存");
  });
});
$("people-filter").addEventListener("submit", (e) => {
  e.preventDefault();
  peopleOffset = 0;
  action(peopleList);
});
$("people-prev").addEventListener("click", () => {
  peopleOffset = Math.max(0, peopleOffset - 50);
  action(peopleList);
});
$("people-next").addEventListener("click", () => {
  peopleOffset += 50;
  action(peopleList);
});
$("people-list").addEventListener("click", (e) => {
  const button = e.target.closest("[data-person]");
  if (button) action(() => selectPerson(button.dataset.person));
});
$("person-new").addEventListener("click", () => personEditor());
$("person-editor-close").addEventListener("click", () => {
  $("person-editor").hidden = true;
});
$("person-edit").addEventListener("click", () =>
  action(async () => {
    personEditor(
      await api(`people/${encodeURIComponent(selectedPerson.subject_id)}`),
    );
  }),
);
$("person-form").addEventListener("submit", (e) => {
  e.preventDefault();
  action(async () => {
    const subject = $("person-id").value.trim();
    const payload = {
      expected_version: editingPerson?.version ?? 0,
      label: $("person-label").value.trim(),
      reason: $("person-reason").value,
      scope: splitIds($("person-scope").value),
    };
    for (const axis of Object.keys(relationshipAxes))
      payload[axis] = Number($(`person-${axis}`).value);
    selectedPerson = await api(
      `people/${encodeURIComponent(subject)}`,
      "PUT",
      payload,
    );
    $("person-editor").hidden = true;
    $("person-preview-mode").value = "all";
    $("person-audience-field").hidden = true;
    $("person-audience").required = false;
    $("people-query").value = subject;
    peopleOffset = 0;
    await peopleList();
    notice("已保存关系基准，后续变化从此开始。");
  });
});
$("person-preview-mode").addEventListener("change", () => {
  const conversation = $("person-preview-mode").value === "conversation";
  $("person-audience-field").hidden = !conversation;
  $("person-audience").required = conversation;
});
$("person-preview-form").addEventListener("submit", (e) => {
  e.preventDefault();
  if (selectedPerson) action(() => selectPerson(selectedPerson.subject_id));
});
$("person-memories").addEventListener("click", () =>
  action(async () => {
    $("memory-subject").value = selectedPerson.subject_id;
    $("memory-tier").value = "";
    $("memory-status").value = "active";
    memoryOffset = 0;
    await navigate("memory");
  }),
);
$("relationship-settings-form").addEventListener("submit", (e) => {
  e.preventDefault();
  action(async () => {
    const content = {
      ...relationshipContent,
      automatic_updates: $("relationship-auto").checked,
      attention_bonus: Number($("relationship-bonus").value),
      commitment_bonus: Number($("relationship-commitment-bonus").value),
    };
    for (const axis of Object.keys(relationshipAxes))
      for (const period of ["step", "daily"]) {
        content[`${axis}_${period}`] = Number(
          $(`relationship-${axis}-${period}`).value,
        );
      }
    fillRelationshipSettings(
      await api("config/relationships", "PUT", {
        expected_revision: relationshipRevision,
        content,
      }),
    );
    notice("已保存关系变化规则。");
  });
});
async function boot() {
  try {
    const res = await fetch("/healthz", { credentials: "same-origin" });
    if (res.ok) {
      const data = await res.json();
      authRequired = data?.auth_required !== false;
    }
  } catch {
    authRequired = true;
  }
  if (!authRequired) {
    token = "";
    sessionStorage.removeItem("mkbot-token");
    $("logout").hidden = true;
    try {
      await enter();
    } catch (error) {
      notice(error.message || "无法连接实例", true);
    }
    return;
  }
  const saved = token;
  token = "";
  try {
    await enter();
    return;
  } catch {
    if (saved) {
      token = saved;
      try {
        await enter();
        return;
      } catch {
        token = "";
        sessionStorage.removeItem("mkbot-token");
      }
    }
    $("login").hidden = false;
  }
}

boot();
