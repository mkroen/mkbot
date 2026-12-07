const $ = (id) => document.getElementById(id);
const modes = {
  reported: "报告完成",
  evidence: "核对工具依据",
  delivered: "核对送达回执",
  delivered_evidence: "工具依据及送达回执",
};
const receipts = {
  pending: "待发送",
  sending: "发送中",
  sent: "已送达",
  unknown: "结果未知，需核对",
  failed: "确认失败",
  cancelled: "已取消发送",
};

export function createPlanFollowup({ escapeHtml: esc, when, localDate }) {
  let rows = [],
    editing = null;
  function dependencies() {
    const selected = new Set(
      Array.from($("plan-dependencies").selectedOptions, (x) => x.value),
    );
    const conversation = $("plan-conversation").value.trim() || null;
    const candidates = rows.filter(
      (x) => x.id !== editing?.id && x.conversation_id === conversation,
    );
    $("plan-dependencies").innerHTML = candidates
      .map(
        (x) =>
          `<option value="${esc(x.id)}" ${selected.has(x.id) ? "selected" : ""}>${esc(x.goal)} · ${esc(x.status)} · ${esc(x.id.slice(0, 8))}</option>`,
      )
      .join("");
    $("plan-dependencies").disabled = !candidates.length;
    $("plan-dependencies-hint").textContent = candidates.length
      ? "只显示同一会话的目标；可多选。等待前置目标时保留原进度，不重复调用模型。"
      : "当前会话暂无其他目标。可先建立前置目标，再回来关联。";
  }
  $("plan-conversation").addEventListener("change", dependencies);
  $("plan-conversation").addEventListener("input", dependencies);
  $("plan-beneficiary").addEventListener("input", () => {
    if (
      $("plan-beneficiary").value.trim() &&
      $("plan-mode").value === "reported"
    )
      $("plan-mode").value = "delivered";
  });
  function fill(item, all) {
    rows = [...all];
    editing = item;
    for (const dependency of item?.dependencies || []) {
      if (!rows.some((x) => x.id === dependency.id))
        rows.push({ ...dependency, conversation_id: item.conversation_id });
    }
    $("plan-deadline").value = localDate(item?.deadline_at);
    $("plan-priority").value = item?.priority ?? 0;
    $("plan-criteria").value = item?.acceptance_criteria || "";
    $("plan-mode").value = item?.completion_mode || "reported";
    $("plan-beneficiary").value = item?.beneficiary_id || "";
    $("plan-commitment-note").value = item?.commitment_note || "";
    $("plan-completion-note").value = item?.completion_note || "";
    $("plan-completion-receipt").value = item?.completion_receipt || "";
    $("plan-manual-completion").hidden = !item;
    dependencies();
    for (const option of $("plan-dependencies").options)
      option.selected = item?.depends_on?.includes(option.value) || false;
    const fixed = Boolean(item?.beneficiary_id || item?.announcement_text);
    for (const id of [
      "plan-goal",
      "plan-deadline",
      "plan-criteria",
      "plan-beneficiary",
      "plan-commitment-note",
    ])
      $(id).readOnly = fixed;
    $("plan-mode").disabled = fixed || Boolean(item?.runs?.length);
    $("plan-promise-fixed").hidden = !fixed;
  }
  function read() {
    return {
      deadline_at:
        editing &&
        (editing.beneficiary_id ||
          editing.announcement_text ||
          $("plan-deadline").value === localDate(editing.deadline_at))
          ? editing.deadline_at
          : $("plan-deadline").value
            ? new Date($("plan-deadline").value).toISOString()
            : null,
      priority: Number($("plan-priority").value),
      acceptance_criteria: $("plan-criteria").value,
      completion_mode: $("plan-mode").value,
      beneficiary_id: $("plan-beneficiary").value.trim() || null,
      commitment_note: $("plan-commitment-note").value,
      depends_on: Array.from(
        $("plan-dependencies").selectedOptions,
        (x) => x.value,
      ),
    };
  }
  function receipt(item, title, value) {
    if (!value) return "";
    const retry =
      value.status === "failed" &&
      value.attempts < 3 &&
      !["completed", "cancelled", "failed"].includes(item.status);
    return `<dt>${title}</dt><dd>${esc(receipts[value.status] || value.status)}${value.sent_at ? ` · ${when(value.sent_at)}` : ""}${value.error ? `<p class="muted">最近失败原因：${esc(value.error)}</p>` : ""}${retry ? `<button data-plan-retry="${esc(value.id)}" data-plan-id="${esc(item.id)}">重试原投递</button>` : ""}${value.status === "unknown" ? "<button data-plan-activities>查看运行活动并核对</button>" : ""}${value.receipt ? `<details><summary>确认回执</summary><pre>${esc(JSON.stringify(value.receipt, null, 2))}</pre></details>` : ""}</dd>`;
  }
  function details(item) {
    const deps = item.dependencies || [];
    const evidence = item.evidence || [];
    return `${item.progress_terms_revision !== item.terms_revision && item.progress ? `<p class="muted">上方进度属于约定 ${item.progress_terms_revision}；当前约定为 ${item.terms_revision}，原结果保留，需按新标准核对。</p>` : ""}${item.overdue ? '<p class="notice">已超过截止时间，原约定仍保留。</p>' : ""}${item.blockers?.length ? `<p class="muted">等待原因：${item.blockers.map(esc).join("；")}</p>` : ""}<dl class="memory-details"><dt>截止与优先级</dt><dd>${item.deadline_at ? when(item.deadline_at) : "未设截止"} · ${item.priority}</dd><dt>完成核对</dt><dd>${esc(modes[item.completion_mode] || item.completion_mode)}${item.acceptance_criteria ? `<p class="plan-text">${esc(item.acceptance_criteria)}</p>` : ""}</dd>${item.beneficiary_id ? `<dt>承诺对象</dt><dd>${esc(item.beneficiary_id)}${item.commitment_note ? `<p>人工登记：${esc(item.commitment_note)}</p>` : ""}${item.status === "cancelled" ? '<p class="muted">目标已取消；此状态不代表已告知对方。</p>' : ""}</dd>` : ""}${deps.length ? `<dt>前置目标</dt><dd><ul>${deps.map((d) => `<li>${esc(d.goal)} · ${esc(d.blocker || "已完成，可复用")}${d.snapshot_version ? ` · 已选入版本 ${d.snapshot_version}` : ""}</li>`).join("")}</ul></dd>` : ""}${evidence.length ? `<dt>工具依据</dt><dd>${evidence.map((e) => `<p>${e.valid || e.source_valid ? `<button class="source-link" data-memory-source="${esc(e.source_id)}">${esc(e.tool)} · 查看原始回执</button>${e.reason ? `<span class="muted"> ${esc(e.reason)}</span>` : ""}` : "依据已失效，不能用于完成核对"}</p>`).join("")}</dd>` : ""}${receipt(item, "承诺告知", item.announcement)}${receipt(item, "成果交付", item.fulfillment)}${(item.notices || []).map((value) => receipt(item, "进展告知", value)).join("")}${item.completion_note ? `<dt>人工完成确认</dt><dd class="plan-text">${esc(item.completion_note)}${item.completion_receipt ? `<p>人工登记的交付记录：${esc(item.completion_receipt)}</p>` : ""}</dd>` : ""}</dl>`;
  }
  return { fill, read, details };
}
