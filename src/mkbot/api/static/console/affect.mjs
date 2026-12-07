export function createAffect({
  api,
  action,
  notice,
  escapeHtml,
  when,
  memoryCard,
}) {
  const $ = (id) => document.getElementById(id);
  const axes = ["valence", "tension", "curiosity"];
  const fields = [
    "baseline_valence",
    "baseline_tension",
    "baseline_curiosity",
    "daily_change_limit",
    "half_life_hours",
    "duration_hours",
    "max_context_changes",
  ];
  const signals = {
    encouraged: "受到鼓舞",
    disappointed: "有些失落",
    unsettled: "感到不安",
    reassured: "感到安心",
    intrigued: "产生好奇",
    satisfied: "问题得到满足",
    manual: "人工校准",
  };
  const statuses = {
    pending: "等待本轮收尾",
    applied: "已记录",
    discarded: "已放弃",
  };
  let generation = 0,
    timer,
    revision = 0,
    editRevision = 0,
    content = {},
    inspecting = 0;
  let lastHistory = "";
  let audience = "";
  let requestId = 0;
  async function refresh(fill = false, expected = generation) {
    const request = ++requestId;
    const suffix = audience ? `?audience=${encodeURIComponent(audience)}` : "";
    const data = await api(`character/affect${suffix}`);
    if (expected !== generation || request !== requestId) return;
    $("affect-scope-status").textContent = audience
      ? `受众预览：${audience === "@self" ? "角色内部" : audience === "*" ? "公开可用部分" : audience}`
      : "管理总览 · 汇集不同范围";
    $("affect-enabled-status").textContent = data.enabled
      ? "感受参考已开启"
      : "感受参考已关闭";
    $("affect-updated").textContent =
      `读取于 ${when(data.as_of)} · ${data.evidence.length} 条当前依据${data.more_available ? " · 还有未选入的记录" : ""}`;
    for (const axis of axes) {
      $(`affect-${axis}`).textContent = data.scores[axis].toFixed(1);
      $(`affect-${axis}-meter`).value = data.scores[axis];
    }
    $("affect-guidance").innerHTML =
      data.guidance.map((text) => `<li>${escapeHtml(text)}</li>`).join("") ||
      "<li>当前不向模型提供感受建议。</li>";
    $("affect-conflict").hidden = fill || editRevision === data.edit_revision;
    $("affect-config-version").textContent =
      `配置版本 ${data.settings.revision}`;
    $("affect-edit-version").textContent = `管理版本 ${data.edit_revision}`;
    if (fill) {
      revision = data.settings.revision;
      content = data.settings.content;
      editRevision = data.edit_revision;
      for (const field of fields) $(`affect-${field}`).value = content[field];
      for (const field of ["enabled", "automatic_updates"])
        $(`affect-setting-${field}`).checked = content[field];
      for (const axis of axes)
        $(`affect-edit-${axis}`).value = data.scores[axis];
      $("affect-edit-reason").value = "";
    }
    const evidence = new Set(
      data.evidence
        .filter((item) => item.weight > 0)
        .map((item) => item.memory_id),
    );
    const signature = JSON.stringify([data.history, [...evidence]]);
    if (signature !== lastHistory) {
      lastHistory = signature;
      $("affect-history").innerHTML =
        data.history
          .map(
            (item) => `<article class="row-card">
        <div class="row-top"><strong>${escapeHtml(signals[item.signal] || item.signal)}</strong><span class="badge">${escapeHtml(statuses[item.status] || item.status)}${evidence.has(item.memory_id) ? " · 当前参考" : ""}</span></div>
        <p>${escapeHtml(item.reason)}</p><div class="row-meta">${when(item.created_at)} · 感受影响至 ${when(item.expires_at)} · ${escapeHtml(item.scope.join("、"))}</div>
        ${item.evidence_valid ? `<button data-affect-evidence="${escapeHtml(item.memory_id)}">查看依据与来源</button>` : ""}</article>`,
          )
          .join("") || '<div class="empty">这个范围暂时没有感受记录。</div>';
    }
  }
  $("affect-filter").addEventListener("submit", (event) => {
    event.preventDefault();
    audience = $("affect-audience").value.trim();
    action(() => refresh());
  });
  $("affect-reload").addEventListener("click", () =>
    action(() => refresh(true)),
  );
  $("affect-settings").addEventListener("submit", (event) => {
    event.preventDefault();
    action(async () => {
      const updated = { ...content };
      for (const field of fields)
        updated[field] = Number($(`affect-${field}`).value);
      for (const field of ["enabled", "automatic_updates"])
        updated[field] = $(`affect-setting-${field}`).checked;
      await api("config/affect", "PUT", {
        expected_revision: revision,
        content: updated,
      });
      await refresh(true);
      notice("感受规则已保存。既有记录保留原先的衰减和影响期限。");
    });
  });
  $("affect-adjust").addEventListener("submit", (event) => {
    event.preventDefault();
    action(async () => {
      const request = {
        expected_revision: editRevision,
        reason: $("affect-edit-reason").value.trim(),
        scope: $("affect-edit-scope")
          .value.split(/[,，\n]/)
          .map((value) => value.trim())
          .filter(Boolean),
      };
      for (const axis of axes)
        request[axis] = Number($(`affect-edit-${axis}`).value);
      await api("character/affect/adjust", "POST", request);
      await refresh(true);
      notice("已记录范围内的人工基准，后续感受仍会逐渐平复。");
    });
  });
  $("affect-history").addEventListener("click", (event) => {
    const button = event.target.closest("[data-affect-evidence]");
    if (!button) return;
    action(async () => {
      const current = ++inspecting;
      const record = await api(
        `memory/${encodeURIComponent(button.dataset.affectEvidence)}`,
      );
      if (current !== inspecting) return;
      $("affect-evidence-content").innerHTML = memoryCard(record, false);
      $("affect-evidence-dialog").showModal();
    });
  });
  $("affect-evidence-close").addEventListener("click", () =>
    $("affect-evidence-dialog").close(),
  );
  $("affect-evidence-dialog").addEventListener("close", () => {
    inspecting += 1;
    $("affect-evidence-content").replaceChildren();
  });
  async function enter() {
    stop();
    const current = generation;
    await refresh(true, current);
    if (current !== generation) return;
    timer = setInterval(() => {
      refresh(false, current).catch(() => {
        if (current !== generation) return;
        $("affect-updated").textContent = "更新暂时失败，保留上次读取的资料。";
      });
    }, 10000);
  }
  function stop() {
    generation += 1;
    inspecting += 1;
    clearInterval(timer);
  }
  return { enter, stop };
}
