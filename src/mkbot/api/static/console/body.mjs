export function createBody({
  api,
  action,
  notice,
  escapeHtml,
  when,
  onStatus,
}) {
  const $ = (id) => document.getElementById(id);
  const labels = {
    awake: "清醒",
    waking: "正在醒来",
    winding_down: "正在收尾",
    sleeping: "睡眠",
  };
  const kinds = {
    model: "模型执行",
    tool: "工具执行",
    interaction: "新输入审阅",
    manual: "人工调整",
  };
  const numbers = [
    "wake_window_minutes",
    "chat_quiet_seconds",
    "maximum_delay_minutes",
    "minimum_sleep_minutes",
    "minimum_awake_minutes",
    "fatigue_threshold",
    "nap_minutes",
    "nap_daily_limit",
    "nap_cooldown_minutes",
    "awake_energy_per_hour",
    "sleep_recovery_per_hour",
    "model_energy_per_minute",
    "tool_energy_cost",
    "input_social_cost",
    "social_recovery_per_hour",
    "idle_energy_threshold",
    "idle_social_threshold",
    "idle_slowdown_factor",
  ];
  let generation = 0;
  let timer;
  let revision = 0;
  let editRevision = 0;
  let content = {};
  let lastHistory = "";
  let lastRead = "";
  const zoned = (value, zone) => {
    if (!value) return "—";
    try {
      return new Date(value).toLocaleString("zh-CN", {
        timeZone: zone,
        hour12: false,
      });
    } catch {
      return new Date(value).toISOString();
    }
  };
  const signed = (value) =>
    `${value > 0 ? "+" : ""}${Number(value).toFixed(2)}`;

  async function refresh(fill = false, expected = generation) {
    const data = await api("character/body");
    if (expected !== generation) return;
    onStatus(data.runtime);
    const { state, settings, lifecycle, summary } = data;
    const zone = settings.content.timezone;
    $("body-state-status").textContent = lifecycle.paused
      ? "运维暂停"
      : labels[lifecycle.phase];
    $("body-tracking").textContent = settings.content.enabled
      ? "状态记录已开启"
      : "状态记录已关闭";
    $("body-clock-status").textContent = settings.content.circadian_enabled
      ? "自动作息已开启"
      : "自动作息已关闭";
    $("body-energy").textContent = state.energy.toFixed(1);
    $("body-social").textContent = state.social_load.toFixed(1);
    $("body-energy-meter").value = state.energy;
    $("body-social-meter").value = state.social_load;
    $("body-energy-hint").textContent =
      state.energy <= settings.content.idle_energy_threshold
        ? "更适合休息或轻量活动"
        : "可以按常规节奏活动";
    $("body-social-hint").textContent =
      state.social_load >= settings.content.idle_social_threshold
        ? "适合放慢自主活动，留出安静时间"
        : "当前社交负荷较低";
    $("body-local-time").textContent =
      `${zoned(summary.as_of, zone)} · ${zone}`;
    $("body-last-reason").textContent = state.last_reason;
    $("body-next").textContent = data.next_check_at
      ? zoned(data.next_check_at, zone)
      : "等待状态变化";
    $("body-next-reason").textContent = data.reason;
    $("body-override-status").textContent =
      state.keep_awake_until &&
      new Date(state.keep_awake_until) > new Date(summary.as_of)
        ? `临时保持清醒至 ${zoned(state.keep_awake_until, zone)}`
        : "目前没有临时清醒安排";
    $("body-wake-button").disabled =
      lifecycle.paused ||
      !["sleeping", "winding_down"].includes(lifecycle.phase);
    $("body-keep-awake").disabled = lifecycle.paused;
    $("body-clock-warning").hidden = !data.clock_adjusted;
    $("body-window").textContent = data.window
      ? `下一轮窗口预览：${zoned(data.window.start, zone)} 入睡；${zoned(data.window.earliest, zone)} ～ ${zoned(data.window.latest, zone)} 起床`
      : "没有可显示的下一轮窗口";
    $("body-saved-plan").textContent = data.sleep_plan
      ? `已保存唤醒：${zoned(data.sleep_plan.selected_wake_at, zone)}。${data.sleep_plan.reason}`
      : "当前没有已经保存的睡眠计划";
    $("body-state-conflict").hidden =
      fill || editRevision === data.edit_revision;
    if (fill) {
      revision = settings.revision;
      editRevision = data.edit_revision;
      content = settings.content;
      for (const field of [
        "enabled",
        "circadian_enabled",
        "fatigue_sleep_enabled",
      ])
        $(`body-${field}`).checked = content[field];
      for (const field of ["timezone", "sleep_time", "wake_time", ...numbers])
        $(`body-${field}`).value = content[field];
      $("body-edit-energy").value = state.energy;
      $("body-edit-social").value = state.social_load;
      $("body-config-revision").textContent = `配置版本 ${revision}`;
      $("body-edit-revision").textContent = `管理版本 ${editRevision}`;
    }
    const history = JSON.stringify(data.history);
    if (history !== lastHistory) {
      lastHistory = history;
      $("body-history").innerHTML =
        data.history
          .map(
            (item) =>
              `<article class="row-card"><div class="row-top"><strong>${escapeHtml(kinds[item.kind] || item.kind)}</strong><span class="muted small-copy">${when(item.occurred_at)}</span></div><p>精力 ${signed(item.energy_delta)} · 社交负荷 ${signed(item.social_delta)}</p><p class="muted">${escapeHtml(item.detail)}${item.unmeasured ? "（耗时未知）" : ""}</p></article>`,
          )
          .join("") ||
        '<div class="empty">还没有离散状态变化记录；时间推演仍按当前规则生效。</div>';
    }
    lastRead = when(summary.as_of);
    $("body-updated").textContent =
      `读取于 ${lastRead} · 时间推演与离散记录共同形成当前状态`;
  }
  async function poll(expected) {
    if (expected !== generation) return;
    try {
      if (!document.hidden) await refresh(false, expected);
    } catch {
      if (expected === generation)
        $("body-updated").textContent =
          `暂时无法更新，上次读取于 ${lastRead || "尚未读取"}`;
    }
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
    await refresh(true, expected);
    if (expected === generation)
      timer = setTimeout(() => poll(expected), 10000);
  }
  $("body-settings-form").addEventListener("submit", (event) => {
    event.preventDefault();
    action(async () => {
      const updated = { ...content };
      for (const field of [
        "enabled",
        "circadian_enabled",
        "fatigue_sleep_enabled",
      ])
        updated[field] = $(`body-${field}`).checked;
      for (const field of ["timezone", "sleep_time", "wake_time"])
        updated[field] = $(`body-${field}`).value.trim();
      for (const field of numbers)
        updated[field] = Number($(`body-${field}`).value);
      const saved = await api("config/body", "PUT", {
        expected_revision: revision,
        content: updated,
      });
      revision = saved.revision;
      content = saved.content;
      $("body-config-revision").textContent = `配置版本 ${revision}`;
      await refresh();
      notice("作息与状态规则已保存。已经选定的唤醒时刻保持原计划。");
    });
  });
  $("body-adjust-form").addEventListener("submit", (event) => {
    event.preventDefault();
    action(async () => {
      const saved = await api("character/body/adjust", "POST", {
        expected_revision: editRevision,
        energy: Number($("body-edit-energy").value),
        social_load: Number($("body-edit-social").value),
        reason: $("body-adjust-reason").value.trim(),
      });
      editRevision = saved.edit_revision;
      $("body-edit-revision").textContent = `管理版本 ${editRevision}`;
      $("body-adjust-reason").value = "";
      await refresh();
      notice("已记录人工调整，后续继续按时间和实际活动变化。");
    });
  });
  $("body-awake-form").addEventListener("submit", (event) => {
    event.preventDefault();
    action(async () => {
      const saved = await api("character/body/keep-awake", "POST", {
        expected_revision: editRevision,
        minutes: Number($("body-override-minutes").value),
      });
      editRevision = saved.edit_revision;
      $("body-edit-revision").textContent = `管理版本 ${editRevision}`;
      await refresh();
      notice("临时清醒安排已保存，结束后继续按作息规则检查。");
    });
  });
  $("body-wake-button").addEventListener("click", () =>
    action(async () => {
      await api("lifecycle/wake", "POST");
      await refresh();
    }),
  );
  $("body-reload").addEventListener("click", () => action(() => refresh(true)));
  return { enter, stop };
}
