const $ = (id) => document.getElementById(id);
const states = {
  pending: "等待回应",
  cancelling: "正在结束当前轮次",
  cancelled: "已停止目标",
  accepted: "对方已接受",
  rejected: "对方已拒绝",
  withdrawn: "提议已撤回",
  expired: "回应期限已过",
  invalidated: "依据已失效",
};
const deliveryStates = {
  pending: "待发送",
  sending: "发送中",
  sent: "确认送达",
  failed: "确认失败",
  unknown: "结果未知，需核对",
  cancelled: "发送已取消",
};

export function createPlanChanges({
  api,
  action,
  notice,
  refresh,
  escapeHtml: esc,
  when,
  localDate,
}) {
  let plan = null,
    change = null,
    kind = "reschedule",
    requestId = null,
    busy = false;
  const waiting = (item) =>
    item.changes?.some((c) => ["pending", "cancelling"].includes(c.status));
  function details(item) {
    const changes = item.changes || [];
    const canChange =
      item.beneficiary_id &&
      !["completed", "failed"].includes(item.status) &&
      !waiting(item);
    const canCancel = !changes.some(
      (c) =>
        c.kind === "cancel" &&
        c.base_terms_revision === item.terms_revision &&
        c.status !== "invalidated",
    );
    const controls = canChange
      ? `<div class="button-row">${item.status !== "cancelled" ? `<button data-plan-change="${esc(item.id)}" data-change-kind="reschedule">提出改约</button>` : ""}${canCancel ? `<button data-plan-change="${esc(item.id)}" data-change-kind="cancel">${item.status === "cancelled" ? "补发取消说明" : "停止并告知"}</button>` : ""}</div>`
      : "";
    const history = changes
      .map((c) => {
        const before = c.previous_terms || {},
          after = c.proposed_terms || {},
          receipt = c.notice;
        return `<article class="row-card"><div class="row-top"><strong>${c.kind === "cancel" ? "取消说明" : "改约提议"} · 原约定 ${c.base_terms_revision}</strong><span class="badge">${esc(states[c.status] || c.status)}</span></div><p class="muted">${when(c.created_at)}${c.expires_at ? ` · 回应期限 ${when(c.expires_at)}` : ""}</p>${c.reason ? `<p class="plan-text">${esc(c.reason)}</p>` : ""}${c.status !== "invalidated" ? `<dl class="memory-details"><dt>原约定</dt><dd class="plan-text">${esc(before.goal || "")}<p>${esc(before.acceptance_criteria || "")} · ${when(before.deadline_at)}</p></dd>${c.kind === "reschedule" ? `<dt>提议改为</dt><dd class="plan-text">${esc(after.goal || "")}<p>${esc(after.acceptance_criteria || "")} · ${when(after.deadline_at)}</p></dd>` : ""}<dt>告知状态</dt><dd>${receipt ? esc(deliveryStates[receipt.status] || receipt.status) : "等待清醒后排队"}${receipt?.sent_at ? ` · ${when(receipt.sent_at)}` : ""}${receipt?.status === "failed" && receipt.attempts < 3 && ["pending", "cancelled"].includes(c.status) ? `<button data-plan-retry="${esc(receipt.id)}" data-plan-id="${esc(item.id)}">重试原投递</button>` : ""}${receipt?.status === "unknown" ? "<button data-plan-activities>核对原发送结果</button>" : ""}</dd>${c.resolution_kind ? `<dt>回应依据</dt><dd>${c.resolution_kind === "internal_action" ? "原会话参与者明确操作" : "管理员登记的对方回应"}${c.response_note ? `<p class="plan-text">${esc(c.response_note)}</p>` : ""}</dd>` : c.response_note ? `<dt>处理说明</dt><dd class="plan-text">${esc(c.response_note)}</dd>` : ""}</dl>` : '<p class="muted">内容已失效，不再用于改约；实际发送状态保留在投递账本。</p>'}${c.status === "pending" ? `<div class="button-row"><button data-change-response="${esc(c.id)}">登记对方回应</button><button data-change-withdraw="${esc(c.id)}">撤回提议</button></div>` : ""}${c.kind === "cancel" ? '<p class="muted">停止目标、告知送达和对方是否同意分别记录。</p>' : ""}</article>`;
      })
      .join("");
    return `${controls}${changes.length ? `<details class="plan-change-history"><summary>约定变更记录（${changes.length}）</summary>${history}</details>` : ""}`;
  }
  async function openPlan(id, selectedKind) {
    plan = await api(`plans/${id}`);
    change = null;
    kind = selectedKind;
    requestId = crypto.randomUUID();
    $("plan-change-editor").hidden = false;
    $("plan-change-title").textContent =
      kind === "cancel" ? "停止目标并告知对方" : "提出新的约定";
    $("plan-change-summary").textContent =
      `${plan.goal} · 约定 ${plan.terms_revision} · ${plan.beneficiary_id} · 原截止 ${when(plan.deadline_at)}`;
    $("plan-change-form").hidden = false;
    $("plan-change-response-form").hidden = true;
    $("plan-change-terms").hidden = kind === "cancel";
    for (const id of [
      "plan-change-goal",
      "plan-change-criteria",
      "plan-change-deadline",
      "plan-change-next",
    ])
      $(id).required = kind !== "cancel";
    $("plan-change-goal").value = plan.goal;
    $("plan-change-criteria").value = plan.acceptance_criteria;
    $("plan-change-deadline").value = localDate(plan.deadline_at);
    $("plan-change-next").value = plan.next_step;
    $("plan-change-due").value = "";
    $("plan-change-expires").value = "";
    $("plan-change-reason").value = "";
    $("plan-change-save").textContent =
      kind === "cancel" ? "停止并发送说明" : "发送改约提议";
    $("plan-change-editor").scrollIntoView({
      behavior: "smooth",
      block: "start",
    });
  }
  async function openResponse(id, withdraw) {
    change = await api(`plan-changes/${id}`);
    plan = null;
    kind = withdraw ? "withdraw" : "response";
    $("plan-change-editor").hidden = false;
    $("plan-change-title").textContent = withdraw
      ? "撤回改约提议"
      : "登记对方的实际回应";
    $("plan-change-summary").textContent =
      `原约定：${change.previous_terms.goal}；提议：${change.proposed_terms.goal}，截止 ${when(change.proposed_terms.deadline_at)}`;
    $("plan-change-form").hidden = true;
    $("plan-change-response-form").hidden = false;
    $("plan-change-response-choice").hidden = withdraw;
    $("plan-change-response-decision").value = "accept";
    $("plan-change-response-note").value = "";
    $("plan-change-response-save").textContent = withdraw
      ? "撤回提议"
      : "保存已核实的回应";
    $("plan-change-editor").scrollIntoView({
      behavior: "smooth",
      block: "start",
    });
  }
  $("plan-change-close").addEventListener("click", () => {
    $("plan-change-editor").hidden = true;
  });
  $("plan-list").addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.dataset.planChange)
      action(() =>
        openPlan(button.dataset.planChange, button.dataset.changeKind),
      );
    else if (button.dataset.changeResponse)
      action(() => openResponse(button.dataset.changeResponse, false));
    else if (button.dataset.changeWithdraw)
      action(() => openResponse(button.dataset.changeWithdraw, true));
  });
  $("plan-change-form").addEventListener("submit", (event) => {
    event.preventDefault();
    if (busy || !plan) return;
    const target = plan,
      requestedKind = kind;
    action(async () => {
      busy = true;
      $("plan-change-save").disabled = true;
      try {
        const body = {
          plan_id: target.id,
          expected_version: target.version,
          request_id: requestId,
          kind: requestedKind,
          reason: $("plan-change-reason").value,
        };
        if (requestedKind === "reschedule")
          Object.assign(body, {
            goal: $("plan-change-goal").value,
            acceptance_criteria: $("plan-change-criteria").value,
            deadline_at: new Date(
              $("plan-change-deadline").value,
            ).toISOString(),
            next_step: $("plan-change-next").value,
            due_at: $("plan-change-due").value
              ? new Date($("plan-change-due").value).toISOString()
              : null,
            expires_at: $("plan-change-expires").value
              ? new Date($("plan-change-expires").value).toISOString()
              : null,
          });
        await api("plan-changes", "POST", body);
        $("plan-change-editor").hidden = true;
        await refresh();
        notice(
          requestedKind === "cancel"
            ? "目标已停止，说明的送达状态单独跟踪"
            : "提议已登记，接受前原约定不变",
        );
      } finally {
        busy = false;
        $("plan-change-save").disabled = false;
      }
    });
  });
  $("plan-change-response-form").addEventListener("submit", (event) => {
    event.preventDefault();
    if (busy || !change) return;
    const target = change,
      withdraw = kind === "withdraw";
    action(async () => {
      busy = true;
      $("plan-change-response-save").disabled = true;
      try {
        const body = { expected_revision: target.revision };
        if (withdraw) body.reason = $("plan-change-response-note").value;
        else
          Object.assign(body, {
            decision: $("plan-change-response-decision").value,
            note: $("plan-change-response-note").value,
          });
        await api(
          `plan-changes/${target.id}/${withdraw ? "withdraw" : "response"}`,
          "POST",
          body,
        );
        $("plan-change-editor").hidden = true;
        await refresh();
        notice(withdraw ? "提议已撤回，原约定保留" : "已保存回应及依据");
      } finally {
        busy = false;
        $("plan-change-response-save").disabled = false;
      }
    });
  });
  return { details };
}
