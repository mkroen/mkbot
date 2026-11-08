import { escapeHtml as esc } from "./chat-format.mjs";

const statuses = {
  waiting: "等待评估",
  reviewing: "正在评估",
  drafted: "草稿待发送",
  held: "需要处理",
  sent: "已送达",
  skipped: "本次不联系",
  cancelled: "已取消",
  expired: "已过期",
  invalidated: "资料已失效",
};
const ended = (state) =>
  ["sent", "skipped", "cancelled", "expired", "invalidated"].includes(state);

export function createOutreach({ api, action, notice, navigate, when }) {
  const root = document.getElementById("outreach");
  root.innerHTML = `<article class="panel"><div class="panel-heading"><h3>主动联系与分享</h3><button type="button" data-refresh>刷新记录</button></div>
    <p class="muted">先允许联系对象，再由角色判断内容是否值得分享。候选会回到目标会话重新组织消息；安静时段、频率、来信和资料范围都会在发送前再次检查。</p>
    <form data-settings><label class="check-label"><input name="enabled" type="checkbox">启用主动联系（同时需要开启自动调度）</label><div class="form-grid">
    <label>24 小时主动联系总上限<input name="max_contacts_daily" type="number" min="1" max="30" required></label>
    <label>同一内容 24 小时最多联系几个对象<input name="same_content_daily_targets" type="number" min="1" max="5" required></label>
    <label>24 小时新增候选上限<input name="max_candidates_daily" type="number" min="1" max="100" required></label>
    <label>每项原工作最多提出几个候选<input name="max_candidates_per_root" type="number" min="1" max="10" required></label>
    <label>候选默认有效期（小时）<input name="candidate_ttl_hours" type="number" min="1" max="168" required></label>
    <label>相同资料去重天数<input name="duplicate_days" type="number" min="1" max="90" required></label>
    <label>单个候选最多评估几次<input name="max_reviews" type="number" min="1" max="5" required></label>
    </div><button type="submit">保存主动联系规则</button><span data-config-version class="muted"></span></form></article>
    <div class="grid-two"><article class="panel"><h3>允许联系的对象</h3><p class="muted">目前先使用内部会话。关闭某个对象会取消其尚未发送的候选；已发送或结果未知的记录仍按实际回执保留。</p>
    <form data-target><label>内部会话<select name="conversation_id" required></select></label><label>对象名称<input name="label" maxlength="120" required></label>
    <label class="check-label"><input name="enabled" type="checkbox">允许主动联系此对象</label><div class="button-row">
    <label class="check-label"><input name="allow_shares" type="checkbox" checked>允许分享资料</label><label class="check-label"><input name="allow_check_ins" type="checkbox">允许主动问候</label></div>
    <label>适合这个对象的话题与联系习惯<textarea name="topics" rows="3" maxlength="1500"></textarea></label>
    <div class="form-grid"><label>对象所在时区<input name="timezone" value="Asia/Shanghai" required></label><label>两次主动联系至少间隔（小时）<input name="minimum_interval_hours" type="number" min="1" max="720" step="any" value="24" required></label>
    <label>此对象 24 小时联系上限<input name="max_daily" type="number" min="1" max="10" value="1" required></label><label>最近来信后安静等待（分钟）<input name="after_message_minutes" type="number" min="0" max="1440" value="30" required></label></div>
    <label class="check-label"><input name="quiet_enabled" type="checkbox" checked>遵守对象的安静时段</label><div class="form-grid"><label>安静时段开始（当地小时）<input name="quiet_start_hour" type="number" min="0" max="23" value="22" required></label><label>安静时段结束（当地小时）<input name="quiet_end_hour" type="number" min="0" max="23" value="8" required></label></div>
    <button type="submit">保存对象许可</button><span data-target-version class="muted"></span></form></article>
    <article class="panel"><h3>提出一个候选</h3><p class="muted">这里登记待评估事项，不直接发送消息。只有目标会话可使用且可披露的资料才会列出；来源更新后需要重新选择版本。</p>
    <form data-proposal><label>联系对象<select name="conversation_id" required></select></label><label>联系类型<select name="kind"><option value="share">分享资料</option><option value="check_in">主动问候</option></select></label>
    <label>分享资料（最多三条，可多选）<select name="memories" multiple size="6"></select></label><div data-source-preview class="small-copy muted"></div>
    <label>为何值得联系这个对象<textarea name="rationale" rows="3" maxlength="1500" required></textarea></label><p class="muted small-copy">这份提议说明留在管理记录中，跨会话时只重新读取允许的资料，不把原活动的自由文字复制给对方。</p>
    <div class="form-grid"><label>最早评估时间（可选）<input name="not_before" type="datetime-local"></label><label>候选有效期至（可选）<input name="expires_at" type="datetime-local"></label></div>
    <button type="submit">登记候选</button></form></article></div>
    <article class="panel"><div class="panel-heading"><h3>候选与投递记录</h3><span data-count class="panel-kicker"></span></div><div data-requests></div></article>`;
  const q = (selector) => root.querySelector(selector),
    settingsForm = q("[data-settings]"),
    targetForm = q("[data-target]"),
    proposalForm = q("[data-proposal]");
  const field = (form, name) => form.elements.namedItem(name);
  let snapshot = null,
    conversations = [],
    sources = [],
    targetRevision = 0,
    requestId = crypto.randomUUID(),
    loading = 0,
    saving = false;
  const settingsNames = [
    "max_contacts_daily",
    "same_content_daily_targets",
    "max_candidates_daily",
    "max_candidates_per_root",
    "candidate_ttl_hours",
    "duplicate_days",
    "max_reviews",
  ];
  const policyNumbers = [
    "quiet_start_hour",
    "quiet_end_hour",
    "minimum_interval_hours",
    "max_daily",
    "after_message_minutes",
  ];
  const policyChecks = [
    "enabled",
    "allow_shares",
    "allow_check_ins",
    "quiet_enabled",
  ];
  const policyText = ["label", "topics", "timezone"];

  function fillTarget() {
    const id = field(targetForm, "conversation_id").value;
    const target = snapshot.targets.find((x) => x.conversation_id === id);
    targetRevision = target?.revision || 0;
    const policy = target?.policy || {
      label: conversations.find((x) => x.id === id)?.title || "",
      topics: "",
      timezone: "Asia/Shanghai",
      enabled: false,
      allow_shares: true,
      allow_check_ins: false,
      quiet_enabled: true,
      quiet_start_hour: 22,
      quiet_end_hour: 8,
      minimum_interval_hours: 24,
      max_daily: 1,
      after_message_minutes: 30,
    };
    for (const name of policyChecks)
      field(targetForm, name).checked = policy[name];
    for (const name of [...policyNumbers, ...policyText])
      field(targetForm, name).value = policy[name];
    q("[data-target-version]").textContent = target
      ? `配置版本 ${targetRevision}`
      : "尚未登记许可";
  }
  function sourcePreview() {
    const selected = new Set(
      Array.from(
        field(proposalForm, "memories").selectedOptions,
        (x) => x.value,
      ),
    );
    q("[data-source-preview]").innerHTML = sources
      .filter((x) => selected.has(x.id))
      .map(
        (x) =>
          `<p class="plan-text">${esc(x.content.slice(0, 500))}${x.content.length > 500 ? "…" : ""}</p>`,
      )
      .join("");
  }
  async function loadSources() {
    const generation = ++loading,
      id = field(proposalForm, "conversation_id").value;
    const checkIn = field(proposalForm, "kind").value === "check_in";
    field(proposalForm, "memories").disabled = checkIn;
    if (!id || checkIn) {
      sources = [];
      field(proposalForm, "memories").innerHTML = "";
      sourcePreview();
      return;
    }
    const rows = await api(
      `outreach/sources?conversation_id=${encodeURIComponent(id)}`,
    );
    if (generation !== loading) return;
    sources = rows;
    field(proposalForm, "memories").innerHTML = rows
      .map(
        (x) =>
          `<option value="${esc(x.id)}">${esc(x.content.slice(0, 90))} · 版本 ${x.revision}</option>`,
      )
      .join("");
    q("[data-source-preview]").textContent = rows.length
      ? "请选择与这个对象有关的资料。"
      : "此范围暂无可分享资料，可先到记忆页录入或检查披露范围。";
  }
  function render() {
    q("[data-count]").textContent = `最近 ${snapshot.requests.length} 条`;
    q("[data-requests]").innerHTML =
      snapshot.requests
        .map((item) => {
          const delivery = item.delivery,
            unknown =
              delivery && ["sending", "unknown"].includes(delivery.status);
          return `<article class="row-card"><div class="row-top"><strong>${esc(item.target.policy.label)} · ${item.kind === "share" ? "分享资料" : "主动问候"}</strong><span class="badge">${esc(statuses[item.status] || item.status)}</span></div>
      <div class="row-meta">${esc(item.conversation_id)} · 第 ${item.reviews} 轮评估 · 有效期至 ${when(item.expires_at)}</div>
      <p>${esc(ended(item.status) ? item.last_reason || item.decision_reason || item.waiting_reason : item.waiting_reason)}</p>${item.ready_at && !ended(item.status) ? `<p class="muted">最早可评估或投递：${when(item.ready_at)}</p>` : ""}
      <details><summary>提议、评估与投递依据</summary><dl class="memory-details"><dt>内部提议说明</dt><dd class="plan-text">${esc(item.rationale || "已清理")}</dd><dt>目标会话评估</dt><dd class="plan-text">${esc(item.decision_reason || "尚未形成决定")}</dd><dt>资料版本</dt><dd>${item.memories.length ? item.memories.map((x) => `<span>${esc(x.id.slice(0, 8))} · v${x.revision}</span>`).join("；") : "问候使用目标会话的近况"}</dd><dt>实际投递</dt><dd>${delivery ? `${esc(delivery.status)}${delivery.sent_at ? ` · ${when(delivery.sent_at)}` : ""}` : "尚无发送记录"}</dd></dl>${delivery?.payload?.text ? `<p class="plan-text">${esc(delivery.payload.text)}</p>` : ""}${delivery?.error ? `<p class="muted">${esc(delivery.error)}</p>` : ""}</details>
      <div class="button-row"><button data-root-budget="${esc(item.root_id)}" data-budget-basis="${esc(item.activity_id)}">查看原执行与额度</button>${unknown ? "<button data-open-activities>查看活动并核对投递</button>" : ""}${item.status === "held" && !unknown ? `<button data-retry="${esc(item.id)}" data-revision="${item.revision}">${delivery?.status === "failed" ? "重试原投递" : "重新评估"}</button>` : ""}${!ended(item.status) ? `<button data-cancel="${esc(item.id)}" data-revision="${item.revision}">取消本次候选</button>` : ""}</div></article>`;
        })
        .join("") ||
      '<p class="muted">暂无主动联系候选。允许对象后，角色可以在自己的活动中提出，也可在上方手动登记。</p>';
  }
  async function enter() {
    const previousTarget = field(targetForm, "conversation_id").value,
      previousProposal = field(proposalForm, "conversation_id").value;
    [snapshot, conversations] = await Promise.all([
      api("outreach"),
      api("chat/conversations"),
    ]);
    field(settingsForm, "enabled").checked = snapshot.config.content.enabled;
    for (const name of settingsNames)
      field(settingsForm, name).value = snapshot.config.content[name];
    q("[data-config-version]").textContent =
      `配置版本 ${snapshot.config.revision}`;
    field(targetForm, "conversation_id").innerHTML =
      '<option value="">选择已有内部会话</option>' +
      conversations
        .map((x) => `<option value="${esc(x.id)}">${esc(x.title)}</option>`)
        .join("");
    field(targetForm, "conversation_id").value =
      previousTarget || conversations[0]?.id || "";
    fillTarget();
    field(proposalForm, "conversation_id").innerHTML =
      '<option value="">选择允许联系的对象</option>' +
      snapshot.targets
        .filter((x) => x.policy.enabled)
        .map(
          (x) =>
            `<option value="${esc(x.conversation_id)}">${esc(x.policy.label)}</option>`,
        )
        .join("");
    field(proposalForm, "conversation_id").value = previousProposal;
    await loadSources();
    render();
  }
  settingsForm.addEventListener("submit", (event) => {
    event.preventDefault();
    action(async () => {
      const content = {
        ...snapshot.config.content,
        enabled: field(settingsForm, "enabled").checked,
      };
      for (const name of settingsNames)
        content[name] = Number(field(settingsForm, name).value);
      await api("config/outreach", "PUT", {
        expected_revision: snapshot.config.revision,
        content,
      });
      notice("主动联系规则已保存");
      await enter();
    });
  });
  targetForm.addEventListener("submit", (event) => {
    event.preventDefault();
    action(async () => {
      const content = { expected_revision: targetRevision };
      for (const name of policyNumbers)
        content[name] = Number(field(targetForm, name).value);
      for (const name of policyChecks)
        content[name] = field(targetForm, name).checked;
      for (const name of policyText)
        content[name] = field(targetForm, name).value.trim();
      await api(
        `outreach/targets/${encodeURIComponent(field(targetForm, "conversation_id").value)}`,
        "PUT",
        content,
      );
      notice("对象许可已保存");
      await enter();
    });
  });
  proposalForm.addEventListener("submit", (event) => {
    event.preventDefault();
    if (saving) return;
    action(async () => {
      saving = true;
      const submit = proposalForm.querySelector('button[type="submit"]');
      submit.disabled = true;
      try {
        const selected = new Set(
          Array.from(
            field(proposalForm, "memories").selectedOptions,
            (x) => x.value,
          ),
        );
        const memories = sources
          .filter((x) => selected.has(x.id))
          .map((x) => ({ id: x.id, revision: x.revision }));
        const kind = field(proposalForm, "kind").value;
        if (kind === "share" && (!memories.length || memories.length > 3))
          throw new Error("分享请选择一至三条资料。");
        const data = {
          request_id: requestId,
          conversation_id: field(proposalForm, "conversation_id").value,
          kind,
          memories: kind === "share" ? memories : [],
          rationale: field(proposalForm, "rationale").value.trim(),
        };
        for (const name of ["not_before", "expires_at"])
          data[name] = field(proposalForm, name).value
            ? new Date(field(proposalForm, name).value).toISOString()
            : null;
        const result = await api("outreach", "POST", data);
        requestId = crypto.randomUUID();
        notice(
          result.duplicate
            ? "已有相同候选，保留原记录"
            : "候选已登记，等待目标会话评估",
        );
        await enter();
      } finally {
        saving = false;
        submit.disabled = false;
      }
    });
  });
  field(targetForm, "conversation_id").addEventListener("change", fillTarget);
  field(proposalForm, "conversation_id").addEventListener("change", () =>
    action(loadSources),
  );
  field(proposalForm, "kind").addEventListener("change", () =>
    action(loadSources),
  );
  field(proposalForm, "memories").addEventListener("change", sourcePreview);
  proposalForm.addEventListener("input", () => {
    requestId = crypto.randomUUID();
  });
  q("[data-refresh]").addEventListener("click", () => action(enter));
  root.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.hasAttribute("data-open-activities"))
      return action(() => navigate("activities"));
    const id = button.dataset.cancel || button.dataset.retry;
    if (!id) return;
    action(async () => {
      button.disabled = true;
      try {
        await api(
          `outreach/${id}/${button.dataset.cancel ? "cancel" : "retry"}`,
          "POST",
          {
            expected_revision: Number(button.dataset.revision),
            reason: button.dataset.cancel
              ? "管理员取消本次候选"
              : "管理员请求继续核对并评估",
          },
        );
        notice(
          button.dataset.cancel
            ? "候选已取消；在途和已送达状态仍按实际回执保留"
            : "处理请求已登记",
        );
        await enter();
      } finally {
        button.disabled = false;
      }
    });
  });
  return { enter };
}
