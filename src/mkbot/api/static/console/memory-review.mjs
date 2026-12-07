export function createMemoryReview({
  api,
  action,
  notice,
  escapeHtml,
  when,
  memoryCard,
}) {
  const $ = (id) => document.getElementById(id);
  const relations = {
    equivalent: "疑似同义",
    conflict: "存在分歧",
    update: "可能更新",
  };
  const statuses = {
    pending: "待核对",
    deduplicated: "已自动去重",
    keep_existing: "已保留旧记录",
    replace: "已采用候选",
    merge: "已人工合并",
  };
  const memoryStates = {
    active: "有效",
    pending: "候选待核对",
    superseded: "已更正",
    forgotten: "已遗忘",
  };
  let generation = 0,
    timer,
    offset = 0,
    current = null,
    inspecting = 0,
    manual = null,
    snapshot = "";
  const excerpt = (text) =>
    escapeHtml((text || "内容已清理").slice(0, 200)) +
    (text?.length > 200 ? "…" : "");
  async function refresh(expected = generation) {
    const data = await api(
      `memory-reviews?status=${$("review-status").value}&offset=${offset}`,
    );
    if (expected !== generation) return;
    $("review-count").textContent = `${data.pending_count} 项待核对`;
    $("review-page").textContent = `第 ${Math.floor(offset / 30) + 1} 页`;
    $("review-prev").disabled = offset === 0;
    $("review-next").disabled = data.items.length < 30;
    const found = current && data.items.find((item) => item.id === current.id);
    if (
      found &&
      (found.revision !== current.revision ||
        found.candidate.revision !== current.candidate.revision ||
        found.existing.revision !== current.existing.revision)
    )
      $("review-changed").hidden = false;
    const next = JSON.stringify(data.items);
    if (next === snapshot) return;
    snapshot = next;
    $("review-list").innerHTML =
      data.items
        .map(
          (item) => `<article class="row-card">
      <div class="row-top"><strong>${escapeHtml(relations[item.relation])} · ${escapeHtml(item.candidate.subjects.join("、") || "已清理")}</strong><span class="badge">${escapeHtml(statuses[item.status])}</span></div>
      <div class="review-pair"><div><h4>旧记录</h4><p>${excerpt(item.existing.content)}</p></div><div><h4>候选</h4><p>${excerpt(item.candidate.content)}</p></div></div>
      <p class="muted small-copy">${when(item.created_at)}${item.stale ? " · 依据已有变化" : ""}</p><button data-review-open="${escapeHtml(item.id)}">查看并核对</button></article>`,
        )
        .join("") || '<div class="empty">当前筛选下没有核对记录。</div>';
  }
  async function open(id) {
    const request = ++inspecting;
    const data = await api(`memory-reviews/${encodeURIComponent(id)}`);
    if (request !== inspecting) return;
    current = data;
    $("review-detail").hidden = false;
    $("review-detail-status").textContent =
      `${statuses[data.status]} · 版本 ${data.revision}`;
    $("review-explanation").textContent = data.reason || "原判断依据已清理。";
    $("review-resolution-note").textContent = data.resolution_reason;
    $("review-existing").innerHTML =
      `<p class="muted">状态：${escapeHtml(memoryStates[data.existing.status] || data.existing.status)}</p>${memoryCard(data.existing, false)}`;
    $("review-candidate").innerHTML =
      `<p class="muted">状态：${escapeHtml(memoryStates[data.candidate.status] || data.candidate.status)}</p>${memoryCard(data.candidate, false)}`;
    $("review-result").innerHTML = data.result
      ? `<h3>处理结果</h3>${memoryCard(data.result, false)}`
      : "";
    $("review-changed").hidden = !data.stale;
    const closed = data.status !== "pending";
    $("review-resolution").hidden = closed;
    $("review-resolution")
      .querySelectorAll("input,textarea,select,button")
      .forEach((element) => {
        element.disabled = closed;
      });
    const expired =
      data.candidate.valid_until &&
      new Date(data.candidate.valid_until) <= new Date();
    $("review-decision")
      .querySelectorAll("option")
      .forEach((option) => {
        option.disabled =
          option.value !== "keep_existing" &&
          (data.candidate.status !== "pending" ||
            data.existing.status !== "active" ||
            expired ||
            (option.value === "merge" &&
              data.candidate.kind !== data.existing.kind));
      });
    $("review-decision").value = "keep_existing";
    $("review-merged-field").hidden = true;
    $("review-merged").required = false;
    $("review-merged").value = $("review-resolution-reason").value = "";
    $("review-reopen").hidden = data.status !== "deduplicated";
    $("review-detail").scrollIntoView({ behavior: "smooth", block: "start" });
  }
  $("review-filter").addEventListener("submit", (event) => {
    event.preventDefault();
    offset = 0;
    action(() => refresh());
  });
  $("review-prev").addEventListener("click", () => {
    offset = Math.max(0, offset - 30);
    action(() => refresh());
  });
  $("review-next").addEventListener("click", () => {
    offset += 30;
    action(() => refresh());
  });
  $("review-list").addEventListener("click", (event) => {
    const button = event.target.closest("[data-review-open]");
    if (button) action(() => open(button.dataset.reviewOpen));
  });
  $("review-detail-refresh").addEventListener("click", () => {
    if (current) action(() => open(current.id));
  });
  $("review-decision").addEventListener("change", () => {
    const merge = $("review-decision").value === "merge";
    $("review-merged-field").hidden = !merge;
    $("review-merged").required = merge;
  });
  $("review-resolution").addEventListener("submit", (event) => {
    event.preventDefault();
    if (!current) return;
    action(async () => {
      const id = current.id;
      await api(`memory-reviews/${encodeURIComponent(id)}/resolve`, "POST", {
        expected_revision: current.revision,
        candidate_revision: current.candidate.revision,
        existing_revision: current.existing.revision,
        decision: $("review-decision").value,
        reason: $("review-resolution-reason").value.trim(),
        merged_content:
          $("review-decision").value === "merge"
            ? $("review-merged").value.trim()
            : null,
      });
      await refresh();
      if (current?.id === id) await open(id);
      notice("核对结果已保存，旧版本和原始来源仍可追溯。");
    });
  });
  $("review-reopen").addEventListener("click", () =>
    action(async () => {
      const id = current.id;
      await api(`memory-reviews/${encodeURIComponent(id)}/reopen`, "POST", {
        expected_revision: current.revision,
        candidate_revision: current.candidate.revision,
        existing_revision: current.existing.revision,
      });
      await refresh();
      if (current?.id === id) await open(id);
      notice("已重新打开自动去重记录，请按当前内容核对。");
    }),
  );
  function clearManual() {
    manual = null;
    $("review-manual-preview").replaceChildren();
    $("review-manual-create").hidden = true;
  }
  for (const id of ["review-manual-candidate", "review-manual-existing"])
    $(id).addEventListener("input", clearManual);
  $("review-manual").addEventListener("submit", (event) => {
    event.preventDefault();
    action(async () => {
      const candidateId = $("review-manual-candidate").value.trim();
      const existingId = $("review-manual-existing").value.trim();
      const [candidate, existing] = await Promise.all([
        api(`memory/${encodeURIComponent(candidateId)}`),
        api(`memory/${encodeURIComponent(existingId)}`),
      ]);
      if (
        candidateId !== $("review-manual-candidate").value.trim() ||
        existingId !== $("review-manual-existing").value.trim()
      )
        return;
      manual = { candidate, existing };
      $("review-manual-preview").innerHTML =
        `<div class="review-pair"><div><h4>旧记录</h4>${memoryCard(existing, false)}</div><div><h4>候选</h4>${memoryCard(candidate, false)}</div></div>`;
      $("review-manual-create").hidden = false;
    });
  });
  $("review-manual-create").addEventListener("click", () =>
    action(async () => {
      if (!manual || !$("review-manual").reportValidity()) return;
      const saved = await api("memory-reviews", "POST", {
        candidate_id: manual.candidate.id,
        candidate_revision: manual.candidate.revision,
        existing_id: manual.existing.id,
        existing_revision: manual.existing.revision,
        relation: $("review-manual-relation").value,
        reason: $("review-manual-reason").value.trim(),
      });
      clearManual();
      await refresh();
      await open(saved.id);
      notice("已建立核对，候选暂不进入召回。");
    }),
  );
  async function enter() {
    stop();
    const expected = generation;
    await refresh(expected);
    const memories = await api("memory?status=active&limit=200");
    if (expected !== generation) return;
    $("review-memory-options").innerHTML = memories
      .filter((item) => ["recent", "long"].includes(item.tier))
      .map(
        (item) =>
          `<option value="${escapeHtml(item.id)}">${escapeHtml(item.subjects.join("、"))} · ${escapeHtml(item.content.slice(0, 80))}</option>`,
      )
      .join("");
    timer = setInterval(
      () =>
        refresh(expected).catch(() => {
          if (expected === generation)
            $("review-count").textContent = "更新暂时失败，可重新读取。";
        }),
      10000,
    );
  }
  function stop() {
    generation += 1;
    inspecting += 1;
    clearInterval(timer);
  }
  return { enter, stop };
}
