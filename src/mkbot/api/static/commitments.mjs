import { escapeHtml as esc } from "./chat-format.mjs";

const labels = {
  received: "已收到",
  satisfied: "满意",
  needs_changes: "需要修改",
};
const states = {
  completed: "已交付",
  waiting: "待跟进",
  paused: "已暂停",
  cancelled: "已取消",
  failed: "执行失败",
};
export function feedbackCard(item, conversation = "") {
  if (!item?.beneficiary_id) return "";
  const feedback = item.feedback || {},
    current = feedback.current;
  const canRespond =
    item.can_respond ??
    (item.status === "completed" &&
      (item.fulfillment?.status === "sent" ||
        item.completion_receipt ||
        item.operator_completion));
  const pending = feedback.followups?.some(
    (x) =>
      x.feedback_id === current?.id &&
      !["cancelled", "failed"].includes(x.status),
  );
  return `<div class="commitment-feedback"><p><strong>交付反馈</strong> · ${feedback.needs_changes ? "需要修改" : feedback.resolution ? "修改后已确认满意" : current ? esc(labels[current.kind]) : "尚无明确评价"}</p>
    <p class="muted small-copy">送达只确认消息已发送；满意与否由接收者明确反馈。</p>
    ${(feedback.history || [])
      .slice(0, conversation ? 2 : 5)
      .map(
        (row) =>
          `<div class="relationship-change"><span class="badge">${esc(labels[row.kind])}</span> <span class="muted">${row.actor_kind === "operator" ? "管理员登记" : "接收者直接反馈"} · ${new Date(row.created_at).toLocaleString("zh-CN")}</span><p class="plan-text">${row.redacted ? "反馈内容已移除" : esc(row.note || "未附说明")}</p>${row.redacted ? "" : `<button class="source-link" data-memory-source="${esc(row.source_ref)}">查看反馈来源</button>`}</div>`,
      )
      .join("")}
    ${(feedback.followups || []).map((row) => `<p><button data-commitment-view="${esc(row.plan_id)}">${esc(row.goal)}</button> · ${esc(states[row.status] || row.status)}</p>`).join("")}
    ${feedback.followup_of ? `<p><button data-commitment-view="${esc(feedback.followup_of.plan_id)}">查看原约定</button></p>` : ""}
    <div class="button-row">${canRespond ? `<button data-commitment-feedback="${esc(item.id)}" data-feedback-conversation="${esc(conversation)}">${conversation ? "反馈这次交付" : "登记对方反馈"}</button>` : ""}
    ${!conversation && feedback.needs_changes && !pending ? `<button data-commitment-repair="${esc(item.id)}">建立修改任务并告知</button>` : ""}</div></div>`;
}

export function createCommitments({
  api,
  action,
  notice,
  when,
  refresh,
  openPlan,
}) {
  let editing = null,
    mode = null,
    conversation = "",
    requestId = null,
    saving = false,
    opening = 0;
  const dialog = document.createElement("dialog");
  dialog.id = "commitment-dialog";
  dialog.setAttribute("aria-labelledby", "commitment-dialog-title");
  dialog.innerHTML = `<div class="panel-heading"><h3 id="commitment-dialog-title"></h3><button type="button" data-close>关闭</button></div>
    <p data-goal class="plan-text"></p><p data-hint class="muted"></p>
    <form><div data-feedback-fields><label>反馈结果<select name="kind"><option value="received">已收到</option><option value="satisfied">满意</option><option value="needs_changes">需要修改</option></select></label>
    <label>反馈说明<textarea name="note" rows="4" maxlength="2000"></textarea></label></div>
    <div data-repair-fields><label>修改目标<input name="goal" maxlength="2000"></label><label>下一步<textarea name="next_step" rows="2" maxlength="2000"></textarea></label>
    <label>修改后的交付标准<textarea name="acceptance_criteria" rows="3" maxlength="2000"></textarea></label>
    <label>下次执行时间（可选）<input name="due_at" type="datetime-local"></label></div>
    <p data-error class="notice" role="alert" hidden></p><button type="submit" data-save>保存</button></form>`;
  document.body.append(dialog);
  const find = (selector) => dialog.querySelector(selector),
    form = find("form"),
    field = (name) => form.elements.namedItem(name);
  function rules() {
    field("note").required =
      mode === "feedback" &&
      (!conversation || field("kind").value === "needs_changes");
  }
  find("[data-close]").addEventListener("click", () => {
    if (!saving) dialog.close();
  });
  dialog.addEventListener("cancel", (event) => {
    if (saving) event.preventDefault();
  });
  field("kind").addEventListener("change", rules);
  document.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.dataset.commitmentView)
      return action(() => openPlan(button.dataset.commitmentView));
    const id =
      button.dataset.commitmentFeedback || button.dataset.commitmentRepair;
    if (!id || saving) return;
    action(async () => {
      const generation = ++opening,
        item = await api(`plans/${encodeURIComponent(id)}`);
      if (generation !== opening) return;
      editing = item;
      mode = button.dataset.commitmentRepair ? "repair" : "feedback";
      conversation = button.dataset.feedbackConversation || "";
      requestId = crypto.randomUUID();
      form.reset();
      find("[data-error]").hidden = true;
      find("#commitment-dialog-title").textContent =
        mode === "repair"
          ? "建立修改任务"
          : conversation
            ? "反馈这次交付"
            : "登记对方反馈";
      find("[data-goal]").textContent = item.goal;
      find("[data-hint]").textContent =
        mode === "repair"
          ? `原截止：${when(item.deadline_at)}。修改任务沿用原额度和交付核对方式，告知送达后才执行。需要新截止时间时另行改约。`
          : conversation
            ? "这是你对原会话这次交付的明确反馈，会作为一条新留言交给角色。"
            : "这是管理员代为登记，请写明对方实际反馈的依据。记录会标注来源。";
      find("[data-feedback-fields]").hidden = mode !== "feedback";
      find("[data-repair-fields]").hidden = mode !== "repair";
      for (const name of ["goal", "next_step", "acceptance_criteria", "due_at"])
        field(name).disabled = mode !== "repair";
      for (const name of ["goal", "next_step", "acceptance_criteria"])
        field(name).required = mode === "repair";
      for (const name of ["kind", "note"])
        field(name).disabled = mode !== "feedback";
      if (mode === "repair") {
        field("goal").value = `修改：${item.goal}`;
        field("next_step").value = item.feedback.current?.note || "";
        field("acceptance_criteria").value = item.acceptance_criteria;
      }
      find("[data-save]").textContent =
        mode === "repair" ? "建立修改任务并告知" : "提交反馈";
      rules();
      dialog.showModal();
    });
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (saving) return;
    saving = true;
    find("[data-save]").disabled = true;
    find("[data-error]").hidden = true;
    try {
      if (mode === "feedback") {
        const path = conversation
          ? `chat/conversations/${encodeURIComponent(conversation)}/commitments/${editing.id}/feedback`
          : `plans/${editing.id}/feedback`;
        await api(path, "POST", {
          request_id: requestId,
          expected_terms_revision: editing.terms_revision,
          expected_feedback_revision: editing.feedback_revision,
          kind: field("kind").value,
          note: field("note").value.trim(),
        });
      } else {
        await api("commitment-followups", "POST", {
          request_id: requestId,
          feedback_id: editing.feedback.current.id,
          expected_feedback_revision: editing.feedback_revision,
          goal: field("goal").value.trim(),
          next_step: field("next_step").value.trim(),
          acceptance_criteria: field("acceptance_criteria").value.trim(),
          due_at: field("due_at").value
            ? new Date(field("due_at").value).toISOString()
            : null,
        });
      }
      dialog.close();
      notice(mode === "repair" ? "修改任务已登记，等待告知送达" : "反馈已保存");
      await action(refresh);
    } catch (error) {
      find("[data-error]").textContent = error.message;
      find("[data-error]").hidden = false;
    } finally {
      saving = false;
      find("[data-save]").disabled = false;
    }
  });
  function person(data) {
    return (
      (data?.items || [])
        .map(
          (
            item,
          ) => `<article class="row-card"><div class="row-top"><strong>${esc(item.goal)}</strong><span class="badge">${esc(states[item.status] || item.status)}</span></div>
      <p class="muted small-copy">${esc(item.conversation_id)} · 原截止 ${when(item.deadline_at)}${item.overdue ? " · 已逾期" : ""}</p>
      <p>告知：${item.announcement?.status === "sent" ? "已送达" : item.manually_registered ? "管理员登记的约定" : "尚未确认送达"} · 交付：${item.fulfillment?.status === "sent" ? (item.delivery_timing === "late" ? "截止后送达" : "已送达") : item.operator_completion ? "管理员核对完成" : "尚未确认"}</p>
      ${feedbackCard(item)}<button data-commitment-view="${esc(item.id)}">查看目标与执行记录</button></article>`,
        )
        .join("") || '<p class="muted">这个范围内还没有登记约定。</p>'
    );
  }
  return { details: feedbackCard, person };
}
