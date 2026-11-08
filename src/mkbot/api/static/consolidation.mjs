export function createConsolidation({
  api,
  action,
  notice,
  escapeHtml,
  when,
  memoryCard,
}) {
  const $ = (id) => document.getElementById(id);
  const fields = [
    "minimum_sources",
    "quiet_seconds",
    "maximum_wait_seconds",
    "max_batch_sources",
    "max_input_chars",
    "max_records",
    "max_output_tokens",
    "lookback_days",
    "max_jobs_per_day",
    "max_job_runs",
    "temporary_max_hours",
    "comparison_max_items",
    "comparison_max_chars",
  ];
  const labels = {
    ready: "待整理",
    running: "整理中",
    yielded: "等待前台结束",
    waiting: "等待重试",
    held: "需要处理",
    completed: "已完成",
    cancelled: "已取消",
    invalidated: "来源已失效",
  };
  let revision = 0;
  let settings = {};
  let audiences = new Map();
  let timer;
  let generation = 0;
  let inspecting = 0;
  let pendingSnapshot = "";
  let jobsSnapshot = "";
  let audienceSnapshot = "";
  const audienceName = (id) =>
    audiences.get(id) || (id === "@self" ? "角色自己的经历" : id);
  const sourceButton = (ref, index) =>
    `<button class="source-link" data-memory-source="${escapeHtml(ref)}">查看来源 ${index + 1}</button>`;

  async function refresh(expected = generation) {
    const [data, chats, state] = await Promise.all([
      api("memory-consolidation"),
      api("chat/conversations"),
      api("status"),
    ]);
    if (expected !== generation) return;
    audiences = new Map(chats.map((chat) => [chat.id, chat.title]));
    const candidates = new Set([
      "@self",
      ...audiences.keys(),
      ...data.pending.map((p) => p.audience),
    ]);
    const nextAudiences = JSON.stringify([[...audiences], [...candidates]]);
    if (nextAudiences !== audienceSnapshot) {
      audienceSnapshot = nextAudiences;
      $("consolidation-audiences").innerHTML = [...candidates]
        .map(
          (id) =>
            `<option value="${escapeHtml(id)}">${escapeHtml(audienceName(id))}</option>`,
        )
        .join("");
    }
    const phase = state.paused
      ? "运行暂停"
      : state.phase === "awake"
        ? "清醒"
        : "等待清醒";
    $("consolidation-status").textContent =
      `${data.settings.enabled ? "自动整理已开启" : "自动整理已关闭"} · ${phase}`;
    $("consolidation-count").textContent =
      `今日已建立 ${data.jobs_today} / ${data.settings.max_jobs_per_day} 批 · 按 UTC 日期统计`;
    $("consolidation-next").textContent = data.next_at
      ? `下次检查：${when(data.next_at)}（清醒且有额度时执行）`
      : "目前没有已安排的自动批次";
    $("consolidation-submit").disabled =
      state.paused || state.phase !== "awake";
    const nextPending = JSON.stringify([
      data.pending,
      nextAudiences,
      state.paused,
      state.phase,
    ]);
    if (nextPending !== pendingSnapshot) {
      pendingSnapshot = nextPending;
      $("consolidation-pending").innerHTML =
        data.pending
          .map(
            (item) =>
              `<div class="row-card"><div class="row-top"><strong>${escapeHtml(audienceName(item.audience))}</strong><span class="badge">${item.count} 条</span></div><p class="muted">${item.status === "oversized" ? "单条资料超出输入上限，保留待处理；调整限制后会重新检查。" : "等待本会话单独整理。已有批次完成后再接取剩余资料。"}</p><button data-consolidate-audience="${escapeHtml(item.audience)}" ${state.paused || state.phase !== "awake" ? "disabled" : ""}>整理这个会话</button></div>`,
          )
          .join("") ||
        '<div class="empty">没有已登记的待处理资料。关闭自动整理时，可以指定会话手动检查。</div>';
    }
    const nextJobs = JSON.stringify([data.jobs, nextAudiences]);
    if (nextJobs === jobsSnapshot) return;
    jobsSnapshot = nextJobs;
    const opened = new Set(
      [...$("consolidation-jobs").querySelectorAll("details[open]")].map(
        (el) => el.dataset.job,
      ),
    );
    $("consolidation-jobs").innerHTML =
      data.jobs
        .map((job) => {
          const ended = ["completed", "cancelled", "invalidated"].includes(
            job.status,
          );
          const status = ended ? job.status : job.scheduler_status;
          const retry = !ended && job.scheduler_status === "held";
          return `<article class="row-card"><div class="row-top"><strong>${escapeHtml(audienceName(job.audience))}</strong><span class="badge">${escapeHtml(labels[status] || status)}</span></div><p>${job.created_count} 条新增 · ${job.duplicate_count} 条重复跳过 · ${job.source_refs.length} 条来源${job.reviews?.some((item) => item.status === "pending") ? " · 有候选待核对" : ""}</p><p class="row-meta">${when(job.created_at)} · 已使用 ${job.attempts} / ${job.settings.max_job_runs} 次整理机会</p><p class="muted">${escapeHtml(job.reason)}</p><div class="button-row">${job.reviews?.length ? `<button data-go="reviews">查看记忆核对</button>` : ""}${job.outputs.length ? `<button data-consolidation-output="${escapeHtml(job.activity_id)}">查看整理结果</button>` : ""}${retry ? `<button data-consolidation-retry="${escapeHtml(job.activity_id)}" ${job.attempts >= job.settings.max_job_runs ? "disabled" : ""}>继续本批整理</button>` : ""}</div><details data-job="${escapeHtml(job.activity_id)}" ${opened.has(job.activity_id) ? "open" : ""}><summary>本批来源与追踪</summary><p class="muted small-copy">${escapeHtml(job.activity_id)} · ${escapeHtml(job.audience)}</p><div class="button-row">${job.source_refs.map(sourceButton).join("")}</div></details></article>`;
        })
        .join("") || '<div class="empty">还没有整理批次</div>';
  }

  async function enter() {
    stop();
    const expected = generation;
    const [config, effective] = await Promise.all([
      api("config/consolidation"),
      api("memory-consolidation"),
    ]);
    if (expected !== generation) return;
    revision = config.revision;
    settings = { ...effective.settings, ...config.content };
    $("consolidation-enabled").checked = settings.enabled;
    $("consolidation-compare-existing").checked = settings.compare_existing;
    $("consolidation-auto-deduplicate").checked = settings.auto_deduplicate;
    $("consolidation-role").value = settings.model_role;
    for (const field of fields)
      $(`consolidation-${field}`).value = settings[field];
    $("consolidation-revision").textContent = `配置版本 ${revision}`;
    await refresh(expected);
    if (expected === generation)
      timer = setInterval(() => action(() => refresh(expected)), 5000);
  }

  function stop() {
    generation += 1;
    clearInterval(timer);
  }

  async function request(audience) {
    const result = await api("memory-consolidation", "POST", { audience });
    await refresh();
    notice(
      result.scheduler_status === "held"
        ? "这个会话已有需要处理的批次，请查看原因后继续。"
        : "已安排本会话的整理批次。",
    );
  }

  $("consolidation-form").addEventListener("submit", (event) => {
    event.preventDefault();
    action(async () => {
      const content = {
        ...settings,
        enabled: $("consolidation-enabled").checked,
        compare_existing: $("consolidation-compare-existing").checked,
        auto_deduplicate: $("consolidation-auto-deduplicate").checked,
        model_role: $("consolidation-role").value.trim(),
      };
      for (const field of fields)
        content[field] = Number($(`consolidation-${field}`).value);
      const saved = await api("config/consolidation", "PUT", {
        expected_revision: revision,
        content,
      });
      revision = saved.revision;
      settings = saved.content;
      $("consolidation-revision").textContent = `配置版本 ${revision}`;
      await refresh();
      notice("已保存整理规则。新批次使用新规则；已有批次保留原来的限制。");
    });
  });
  $("consolidation-manual").addEventListener("submit", (event) => {
    event.preventDefault();
    action(() => request($("consolidation-audience").value.trim()));
  });
  $("consolidation-pending").addEventListener("click", (event) => {
    const button = event.target.closest("[data-consolidate-audience]");
    if (button) action(() => request(button.dataset.consolidateAudience));
  });
  $("consolidation-jobs").addEventListener("click", (event) => {
    const retry = event.target.closest("[data-consolidation-retry]");
    if (retry)
      action(async () => {
        await api(
          `memory-consolidation/${encodeURIComponent(retry.dataset.consolidationRetry)}/retry`,
          "POST",
        );
        await refresh();
        notice("已继续原批次，沿用原活动的累计额度。");
      });
    const output = event.target.closest("[data-consolidation-output]");
    if (output)
      action(async () => {
        const key = ++inspecting;
        const job = await api(
          `memory-consolidation/${encodeURIComponent(output.dataset.consolidationOutput)}`,
        );
        const records = await Promise.all(
          job.outputs.map((item) => api(`memory/${item.memory_id}`)),
        );
        if (key !== inspecting) return;
        $("consolidation-output-body").innerHTML = records
          .map((item) => memoryCard(item, false))
          .join("");
        $("consolidation-output-dialog").showModal();
      });
  });
  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-memory-source]");
    if (!button) return;
    action(async () => {
      const key = ++inspecting;
      const source = await api(
        `memory-sources/${encodeURIComponent(button.dataset.memorySource)}`,
      );
      if (key !== inspecting) return;
      $("memory-source-id").textContent = source.source_ref;
      $("memory-source-status").textContent = source.redacted
        ? "来源已被遗忘或失效，不再展示内容。"
        : `${when(source.occurred_at)} · ${audienceName(source.audience || (source.scope || []).join("、"))}`;
      $("memory-source-text").textContent = source.redacted
        ? ""
        : (source.text ?? JSON.stringify(source.result, null, 2));
      $("memory-source-meta").textContent = source.redacted
        ? ""
        : JSON.stringify(source, null, 2);
      $("memory-source-details").hidden = Boolean(source.redacted);
      $("memory-source-dialog").showModal();
    });
  });
  for (const name of ["memory-source", "consolidation-output"]) {
    $(`${name}-close`).addEventListener("click", () =>
      $(`${name}-dialog`).close(),
    );
    $(`${name}-dialog`).addEventListener("close", () => {
      inspecting += 1;
      if (name === "memory-source") {
        $("memory-source-text").textContent = $(
          "memory-source-meta",
        ).textContent = "";
      } else $("consolidation-output-body").replaceChildren();
    });
  }
  return { enter, stop };
}
