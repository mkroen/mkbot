export function createSelfContext({
  api,
  action,
  notice,
  escapeHtml,
  when,
  memoryCard,
  addMemory,
  manageMemories,
}) {
  const $ = (id) => document.getElementById(id);
  const labels = {
    awake: "清醒",
    waking: "正在醒来",
    winding_down: "准备休息",
    sleeping: "睡眠",
    queued: "待安排",
    running: "进行中",
    paused: "已暂停",
    waiting: "等待继续",
    interrupted: "执行中断",
    completed: "本轮已结束",
    cancelled: "已取消",
    failed: "失败",
  };
  const ended = (item) =>
    ["completed", "cancelled", "failed"].includes(item.status);
  const settingsFields = [
    "recent_days",
    "max_memories",
    "max_activities",
    "max_context_chars",
  ];
  const rendered = new Map();
  let generation = 0;
  let timer;
  let revision = 0;
  let settings = {};
  let chats = [];
  let appliedQuery = { audience: null, days: 7 };
  let requestSequence = 0;
  const audienceName = (id) =>
    chats.find((chat) => chat.id === id)?.title ||
    (id === "@self" ? "角色内部" : id === "*" ? "公开可用部分" : id);
  const empty = (text) => `<div class="empty">${escapeHtml(text)}</div>`;
  function render(id, html) {
    if (rendered.get(id) === html) return;
    rendered.set(id, html);
    $(id).innerHTML = html;
  }
  function query() {
    return {
      audience:
        $("self-mode").value === "management"
          ? null
          : $("self-audience").value.trim(),
      days: Number($("self-days").value),
    };
  }
  function workCard(item) {
    const observations = item.confirmed_observations
      .map(
        (observation) =>
          `<details><summary>最近一次成功观察${observation.truncated ? "（节选）" : ""}</summary><p class="row-meta">${escapeHtml(observation.tool)} · ${when(observation.observed_at)}</p><pre class="source-text">${escapeHtml(observation.result_excerpt)}</pre><button data-memory-source="${escapeHtml(observation.source_ref)}">查看完整来源</button></details>`,
      )
      .join("");
    return `<article class="row-card"><div class="row-top"><strong>当时的目标</strong><span class="badge">${escapeHtml(labels[item.status] || item.status)}</span></div><p class="plan-text">${escapeHtml(item.goal)}${item.goal_truncated ? "［目标节选］" : ""}</p><p class="row-meta">${escapeHtml(audienceName(item.audience))} · ${when(item.updated_at)} · ${item.steps} 步</p>${item.context_stale ? '<p class="muted">继续前需要更新活动近况。</p>' : ""}${item.unresolved_work ? `<p class="muted">还有 ${item.unresolved_work} 项工作执行中或等待核对。</p>` : ""}${observations || '<p class="muted small-copy">这一轮没有可展示的成功工具观察。</p>'}</article>`;
  }
  function planCard(item) {
    return `<article class="row-card"><div class="row-top"><strong>${escapeHtml(item.goal)}</strong><span class="badge">${escapeHtml(labels[item.status] || item.status)}</span></div><p class="row-meta">${escapeHtml(audienceName(item.audience))} · ${item.due_at ? `下次 ${when(item.due_at)}` : "尚未安排时间"}</p>${item.context_stale ? '<p class="muted">创建活动的近况需要先更新，计划暂不执行。</p>' : ""}<dl class="memory-details"><dt>下一步</dt><dd class="plan-text">${escapeHtml(item.next_step || "待补充")}</dd><dt>进度记录</dt><dd class="plan-text">${escapeHtml(item.progress || "还没有进度陈述")}</dd></dl></article>`;
  }
  async function refresh(expected = generation) {
    const sequence = ++requestSequence;
    let data;
    try {
      data = await api("character/self-context", "POST", appliedQuery);
    } catch (error) {
      if (expected === generation) throw error;
      return;
    }
    if (expected !== generation || sequence !== requestSequence) return;
    const content = data.persona.content || {};
    $("self-name").textContent = content.name || "角色";
    const identitySummary =
      content.identity ||
      [
        content.tagline,
        content.appearance_and_personality?.appearance,
        content.worldview?.city_and_time,
      ]
        .filter(Boolean)
        .join("\n\n");
    $("self-identity").textContent = identitySummary || "尚未填写自我设定";
    $("self-style").textContent = content.style || "尚未填写表达风格";
    $("self-persona-interests").textContent =
      Array.isArray(content.interests) && content.interests.length
        ? content.interests.join("、")
        : "尚未填写初始兴趣";
    $("self-phase").textContent = data.state.paused
      ? "运维暂停"
      : labels[data.state.phase] || data.state.phase;
    $("self-health").textContent =
      data.state.health === "healthy" ? "运行正常" : "有工作等待核对";
    $("self-wake").textContent = data.state.wake_at
      ? `计划唤醒：${when(data.state.wake_at)}`
      : "目前没有唤醒计划";
    $("self-scope").textContent =
      data.mode === "management"
        ? "管理总览 · 所有范围"
        : `受众预览 · ${audienceName(data.audience)}`;
    $("self-as-of").textContent = `近况读取于 ${when(data.as_of)}`;
    $("self-more").hidden = !data.has_more;
    $("self-open-count").textContent = data.activities.filter(
      (item) => !ended(item),
    ).length;
    $("self-plan-count").textContent = data.plans.length;
    $("self-experience-count").textContent = data.memories.experience.length;
    const scopes = new Set(["@self", "*", ...chats.map((chat) => chat.id)]);
    for (const rows of Object.values(data.memories))
      for (const row of rows)
        for (const scope of row.use_scope) scopes.add(scope);
    for (const item of [...data.activities, ...data.plans])
      scopes.add(item.audience);
    render(
      "self-audiences",
      [...scopes]
        .map(
          (scope) =>
            `<option value="${escapeHtml(scope)}">${escapeHtml(audienceName(scope))}</option>`,
        )
        .join(""),
    );
    for (const [key, title] of [
      ["current_state", "有效的临时近况"],
      ["interest", "有来源的兴趣"],
      ["perspective", "观点或推断"],
      ["fact", "其他自我记录"],
    ]) {
      render(
        `self-${key}`,
        data.memories[key].map((item) => memoryCard(item, false)).join("") ||
          empty(`这个范围还没有${title}`),
      );
    }
    const days = new Map();
    for (const item of data.memories.experience) {
      const day = new Date(item.occurred_at).toLocaleDateString("zh-CN");
      if (!days.has(day)) days.set(day, []);
      days.get(day).push(item);
    }
    render(
      "self-experiences",
      [...days]
        .map(
          ([day, rows]) =>
            `<section class="self-day"><h4>${escapeHtml(day)}</h4>${rows.map((item) => memoryCard(item, false)).join("")}</section>`,
        )
        .join("") || empty("这个时间范围还没有可展示的自身经历"),
    );
    render(
      "self-work",
      data.activities
        .filter((item) => !ended(item))
        .map(workCard)
        .join("") || empty("当前范围没有未完成的非聊天活动"),
    );
    render(
      "self-results",
      data.activities.filter(ended).map(workCard).join("") ||
        empty("这个时间范围没有已结束的非聊天活动"),
    );
    render(
      "self-plans",
      data.plans.map(planCard).join("") || empty("当前范围没有未结束的目标"),
    );
    $("self-preview-panel").hidden = data.mode === "management";
    $("self-context-preview").textContent = data.context_preview
      ? JSON.stringify(data.context_preview, null, 2)
      : "";
  }
  async function poll(expected) {
    if (expected !== generation) return;
    if (!document.hidden) await action(() => refresh(expected));
    if (expected === generation)
      timer = setTimeout(() => poll(expected), 10000);
  }
  function stop() {
    generation += 1;
    clearTimeout(timer);
  }
  async function enter() {
    stop();
    const expected = generation;
    const [config, conversations] = await Promise.all([
      api("config/self_context"),
      api("chat/conversations"),
    ]);
    if (expected !== generation) return;
    revision = config.revision;
    settings = config.content;
    chats = conversations;
    $("self-enabled").checked = settings.enabled;
    for (const field of settingsFields)
      $(`self-setting-${field}`).value = settings[field];
    $("self-settings-version").textContent = `版本 ${revision}`;
    await refresh(expected);
    if (expected === generation)
      timer = setTimeout(() => poll(expected), 10000);
  }
  $("self-mode").addEventListener("change", () => {
    $("self-audience").disabled = $("self-mode").value === "management";
    $("self-audience").required = !$("self-audience").disabled;
    if (!$("self-audience").value.trim()) $("self-audience").value = "@self";
    appliedQuery = query();
    action(() => refresh());
  });
  $("self-filter").addEventListener("submit", (event) => {
    event.preventDefault();
    appliedQuery = query();
    action(() => refresh());
  });
  $("self-add-memory").addEventListener("click", () => action(addMemory));
  $("self-manage-memories").addEventListener("click", () =>
    action(manageMemories),
  );
  $("self-settings-form").addEventListener("submit", (event) => {
    event.preventDefault();
    action(async () => {
      const content = { ...settings, enabled: $("self-enabled").checked };
      for (const field of settingsFields)
        content[field] = Number($(`self-setting-${field}`).value);
      const saved = await api("config/self_context", "PUT", {
        expected_revision: revision,
        content,
      });
      revision = saved.revision;
      settings = saved.content;
      $("self-settings-version").textContent = `版本 ${revision}`;
      await refresh();
      notice("已保存自我近况规则，下一次新活动使用新配置。");
    });
  });
  return { enter, stop };
}
