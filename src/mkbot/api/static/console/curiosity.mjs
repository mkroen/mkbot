import { escapeHtml as esc } from "./chat-format.mjs";

const memoryLabels = {
  fact: "事实陈述",
  opinion: "观点",
  inference: "推断",
  experience: "经历",
  operator: "人工录入",
  inferred: "推断",
  self_report: "本人陈述",
  third_party: "他人陈述",
  tool_report: "工具报告",
};
const sourceLabels = {
  activity: "范围记录",
  delivery: "历史回复范围",
  operator: "人工来源",
  event: "原始留言",
  tool: "工具回执",
};

const states = {
  open: "尚未安排",
  scheduled: "已安排探索",
  paused: "暂停等待",
  pending_record: "等待收获确认",
  resolved: "已记录结论",
  needs_review: "结论需要核对",
  awaiting_record: "执行已结束，待登记收获",
  dropped: "已放下",
  invalidated: "依据需要核对",
};
const kinds = {
  finding: "资料中的发现",
  perspective: "自己的观点",
  practice: "实践经历",
  unresolved: "尚未解决",
  manual: "人工登记收获",
  control: "人工安排",
};
const bases = {
  operator: "管理员提出",
  spontaneous: "自发问题",
  persona: "初始兴趣",
  interest: "已有兴趣记录",
  observation: "读到的资料或观察",
};

export function createCuriosity({
  api,
  action,
  notice,
  navigate,
  openPlan,
  when,
}) {
  const root = document.getElementById("curiosity");
  root.innerHTML = `<article class="panel"><div class="panel-heading"><h3>兴趣与问题</h3><button type="button" data-refresh>刷新进展</button></div><p class="muted">记录想继续了解的方向，把问题交给已有计划推进。发现、观点、实践与尚未解决的原因分别保存；做完一轮工作不自动等于已经学会。</p>
    <form data-settings><label class="check-label"><input name="enabled" type="checkbox">允许角色提出问题与自主安排</label><p class="muted small-copy">已经安排的探索由目标页和运行调度继续管理；可以逐项暂停或放下。</p><div class="form-grid">
    <label>未结束问题上限<input name="max_open_questions" type="number" min="1" max="100" required></label><label>24 小时新增问题上限<input name="max_new_daily" type="number" min="1" max="50" required></label>
    <label>每次提供的问题数量<input name="context_questions" type="number" min="0" max="10" required></label><label>问题资料字符上限<input name="context_chars" type="number" min="500" max="12000" required></label>
    <label>新探索默认优先级<input name="default_priority" type="number" min="-100" max="0" required></label></div><button type="submit">保存问题规则</button><span data-config-version class="muted"></span></form></article>
    <div class="grid-two"><article class="panel"><h3>从兴趣到问题</h3><div data-interests></div><p class="muted small-copy">初始兴趣来自人格配置，经历中的兴趣来自自身偏好记录。提出问题和反复查看不会自动增加兴趣分数。</p><div class="button-row"><button type="button" data-persona>管理初始兴趣</button><button type="button" data-memory>管理自身记忆</button></div></article>
    <article class="panel"><h3>登记想了解的问题</h3><form data-question><label>适用范围<select name="audience"></select></label><label>相关兴趣（可选）<select name="interest"><option value="">自发想法或人工提出</option></select></label>
    <label>想弄清楚什么<textarea name="question" rows="2" maxlength="1500" required></textarea></label><label>为什么值得继续了解<textarea name="reason" rows="2" maxlength="1500" required></textarea></label>
    <label>具体下一步<textarea name="next_step" rows="2" maxlength="1500" required></textarea></label><label>最早执行时间（可选）<input name="due_at" type="datetime-local"></label><p class="muted small-copy">不设时间先保存问题，角色之后可在空闲时选择继续；执行仍受自动调度、作息和原预算约束。</p><button type="submit">登记探索问题</button></form></article></div>
    <article class="panel"><div class="panel-heading"><h3>问题与收获</h3><span data-count class="panel-kicker"></span></div><label>查看范围<select data-filter><option value="">管理者总览</option><option value="@self">角色内部</option></select></label><div data-questions></div></article>`;
  const dialog = document.createElement("dialog");
  dialog.id = "curiosity-record-dialog";
  dialog.setAttribute("aria-labelledby", "curiosity-record-title");
  dialog.innerHTML = `<div class="panel-heading"><h3 id="curiosity-record-title">用已有记录登记收获</h3><button type="button" data-close>关闭</button></div><p data-question-title class="plan-text"></p><p class="muted">选择这个范围内有效的自身记录，保留原来源。人工登记会单独标明，不冒充角色自行观察的结果。</p><form><label>已有收获记录<select name="memory" required></select></label><p data-preview class="plan-text muted"></p><label>人工核对说明<textarea name="reason" rows="3" maxlength="1500" required></textarea></label><label data-receipt-field>原计划要求的交付回执或对方确认<textarea name="completion_receipt" rows="2" maxlength="2000"></textarea></label><p data-error role="alert" class="notice" hidden></p><button type="submit">登记这份收获</button></form>`;
  document.body.append(dialog);
  const q = (selector) => root.querySelector(selector),
    d = (selector) => dialog.querySelector(selector);
  const settings = q("[data-settings]"),
    creation = q("[data-question]"),
    recording = d("form"),
    field = (form, name) => form.elements.namedItem(name);
  const fields = [
    "max_open_questions",
    "max_new_daily",
    "context_questions",
    "context_chars",
    "default_priority",
  ];
  let snapshot = null,
    chats = [],
    resources = [],
    recordResources = [],
    selected = null,
    requestId = crypto.randomUUID(),
    saving = false,
    recordingNow = false,
    generation = 0,
    requestSequence = 0,
    recordSequence = 0;
  const audienceName = (id) =>
    id === "@self" ? "角色内部" : chats.find((x) => x.id === id)?.title || id;
  function memorySummary(memory) {
    if (!memory) return "";
    const scoped = (ref) =>
      ["activity", "delivery"].includes(ref.split(":")[0]);
    const evidence = memory.source_refs.filter((ref) => !scoped(ref));
    const scopes = memory.source_refs.filter(scoped);
    const links = (refs) =>
      refs
        .map(
          (ref) =>
            `<button class="source-link" data-memory-source="${esc(ref)}">查看${esc(sourceLabels[ref.split(":")[0]] || "来源")}</button>`,
        )
        .join("");
    return `<p class="plan-text">${esc(memory.content)}</p><p class="row-meta">${esc(memoryLabels[memory.kind] || memory.kind)} · ${esc(memoryLabels[memory.confidence] || memory.confidence)}${memory.valid_until ? ` · 有效期至 ${when(memory.valid_until)}` : ""}</p>${memory.valid ? `<div class="button-row">${links(evidence.slice(0, 8))}</div>${evidence.length > 8 ? `<p class="muted small-copy">还有 ${evidence.length - 8} 项资料来源，可在记忆页查看完整记录。</p>` : ""}${scopes.length ? `<details><summary>范围与活动关联（${scopes.length}）</summary><p class="muted small-copy">用于追溯适用会话与遗忘影响。</p><div class="button-row">${links(scopes.slice(0, 12))}</div>${scopes.length > 12 ? `<p class="muted">完整关联可在记忆页查看。</p>` : ""}</details>` : ""}` : ""}`;
  }
  async function loadInterests() {
    const current = ++generation,
      audience = field(creation, "audience").value || "@self";
    const rows = await api(
      `curiosity-resources?audience=${encodeURIComponent(audience)}`,
    );
    if (current !== generation) return;
    resources = rows;
    const initial = (snapshot.persona.content.interests || []).filter(
      (x) => typeof x === "string",
    );
    field(creation, "interest").innerHTML =
      '<option value="">自发想法或人工提出</option>' +
      initial
        .map(
          (x, i) =>
            `<option value="persona:${i}">初始兴趣 · ${esc(x)}</option>`,
        )
        .join("") +
      rows
        .filter((x) => x.kind === "preference")
        .map(
          (x) =>
            `<option value="memory:${esc(x.id)}">已有兴趣 · ${esc(x.content.slice(0, 100))}</option>`,
        )
        .join("");
    q("[data-interests]").innerHTML =
      `<p><strong>初始兴趣</strong></p><p>${initial.length ? initial.map(esc).join("、") : "还没有设置初始兴趣，也可以从实际经历或自发问题开始。"}</p><p><strong>${esc(audienceName(audience))}的兴趣记录</strong></p>${
        rows
          .filter((x) => x.kind === "preference")
          .map((x) => `<p class="plan-text">${esc(x.content)}</p>`)
          .join("") || '<p class="muted">这个范围暂时没有自身偏好记录。</p>'
      }`;
  }
  function render() {
    q("[data-count]").textContent = `最近 ${snapshot.questions.length} 项`;
    q("[data-questions]").innerHTML =
      snapshot.questions
        .map((item) => {
          const live = ["open", "paused", "scheduled"].includes(item.state);
          const recordable = ![
            "invalidated",
            "dropped",
            "pending_record",
          ].includes(item.state);
          const updates = item.updates
            .slice(0, 10)
            .map(
              (update) =>
                `<div class="relationship-change"><div class="row-top"><strong>${esc(kinds[update.kind] || update.kind)}</strong><span class="badge">${update.status === "applied" ? "已记录" : update.status === "pending" ? "等待本轮完成" : "未采用"}</span></div><p class="row-meta">${when(update.applied_at || update.created_at)} · ${update.origin === "operator" ? "管理员登记" : "角色记录"}</p>${update.note ? `<p class="plan-text">${esc(update.note)}</p>` : ""}${memorySummary(update.memory)}</div>`,
            )
            .join("");
          return `<article class="row-card" data-question-card="${esc(item.id)}"><div class="row-top"><strong>${esc(item.question)}</strong><span class="badge">${esc(states[item.state] || item.state)}</span></div><p class="row-meta">${esc(audienceName(item.audience))} · ${esc(bases[item.basis_kind] || item.basis_kind)} · 问题版本 ${item.revision} · 安排过 ${item.plan.runs.length} 轮</p><p class="plan-text">${esc(item.reason || "原起因已从可用资料中移除")}</p>
      ${item.persona_interest ? `<p class="muted">起始兴趣：${esc(item.persona_interest)}</p>` : ""}<dl class="memory-details"><dt>下一步</dt><dd class="plan-text">${esc(["completed", "cancelled", "failed"].includes(item.plan.status) ? "原计划已结束" : item.plan.next_step || "等待新的安排或资料")}</dd><dt>下次时间</dt><dd>${item.plan.due_at ? when(item.plan.due_at) : "尚未安排"}</dd><dt>当前进度</dt><dd class="plan-text">${esc(item.plan.progress || "还没有进展记录")}</dd></dl>
      ${item.plan.blockers.length ? `<p class="notice">${item.plan.blockers.map(esc).join("；")}</p>` : ""}${item.resolution ? `<div class="section-heading"><h4>当前关联结论</h4></div>${memorySummary(item.resolution)}` : ""}
      ${updates ? `<details><summary>收获与安排记录（${item.updates.length}）</summary>${updates}</details>` : ""}
      ${item.children.length ? `<p class="muted">由此产生的后续问题：</p>${item.children.map((child) => `<p><button data-plan="${esc(child.id)}">${esc(child.question)}</button></p>`).join("")}` : ""}
      <div class="button-row"><button data-plan="${esc(item.id)}">查看执行计划</button>${live ? `<button data-edit-plan="${esc(item.id)}">安排下一步</button>` : ""}${recordable ? `<button data-record="${esc(item.id)}">登记已有收获</button>` : ""}<button data-root-budget="${esc(item.plan.root_id)}" data-budget-basis="${esc(item.id)}">查看原执行与额度</button>${live ? `<button data-control="pause" data-question="${esc(item.id)}">暂停探索</button><button data-control="drop" data-question="${esc(item.id)}">放下这个问题</button>` : ""}</div></article>`;
        })
        .join("") ||
      '<p class="muted">这个范围还没有探索问题。可以先登记一个，或让角色从经历和兴趣中提出。</p>';
  }
  async function enter() {
    const loadId = ++requestSequence;
    const audience = q("[data-filter]").value;
    const [data, nextChats] = await Promise.all([
      api(
        `curiosity${audience ? `?audience=${encodeURIComponent(audience)}` : ""}`,
      ),
      api("chat/conversations"),
    ]);
    if (loadId !== requestSequence) return;
    snapshot = data;
    chats = nextChats;
    field(settings, "enabled").checked = snapshot.config.content.enabled;
    for (const name of fields)
      field(settings, name).value = snapshot.config.content[name];
    q("[data-config-version]").textContent =
      `配置版本 ${snapshot.config.revision}`;
    const previous = field(creation, "audience").value;
    field(creation, "audience").innerHTML =
      '<option value="@self">角色内部</option>' +
      chats
        .map((x) => `<option value="${esc(x.id)}">${esc(x.title)}</option>`)
        .join("");
    field(creation, "audience").value = previous || "@self";
    q("[data-filter]").innerHTML =
      '<option value="">管理者总览</option><option value="@self">角色内部</option>' +
      chats
        .map((x) => `<option value="${esc(x.id)}">${esc(x.title)}</option>`)
        .join("");
    q("[data-filter]").value = audience;
    await loadInterests();
    if (loadId !== requestSequence) return;
    render();
    if (!root.hidden)
      document.getElementById("updated").textContent =
        `更新于 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`;
  }
  settings.addEventListener("submit", (event) => {
    event.preventDefault();
    action(async () => {
      const content = {
        ...snapshot.config.content,
        enabled: field(settings, "enabled").checked,
      };
      for (const name of fields)
        content[name] = Number(field(settings, name).value);
      await api("config/curiosity", "PUT", {
        expected_revision: snapshot.config.revision,
        content,
      });
      notice("问题规则已保存");
      await enter();
    });
  });
  creation.addEventListener("submit", (event) => {
    event.preventDefault();
    if (saving) return;
    action(async () => {
      saving = true;
      const button = creation.querySelector('button[type="submit"]');
      button.disabled = true;
      try {
        const selection = field(creation, "interest").value;
        const data = {
          request_id: requestId,
          question: field(creation, "question").value.trim(),
          reason: field(creation, "reason").value.trim(),
          next_step: field(creation, "next_step").value.trim(),
          conversation_id:
            field(creation, "audience").value === "@self"
              ? null
              : field(creation, "audience").value,
          due_at: field(creation, "due_at").value
            ? new Date(field(creation, "due_at").value).toISOString()
            : null,
        };
        if (selection.startsWith("memory:")) {
          const memory = resources.find((x) => x.id === selection.slice(7));
          data.interest = { id: memory.id, revision: memory.revision };
        }
        if (selection.startsWith("persona:"))
          data.persona_interest = snapshot.persona.content.interests.filter(
            (x) => typeof x === "string",
          )[Number(selection.slice(8))];
        const result = await api("curiosity", "POST", data);
        requestId = crypto.randomUUID();
        notice(
          result.duplicate ? "已有相同问题，继续保留原记录" : "问题已登记",
        );
        await enter();
      } finally {
        saving = false;
        button.disabled = false;
      }
    });
  });
  creation.addEventListener("input", () => {
    requestId = crypto.randomUUID();
  });
  field(creation, "audience").addEventListener("change", () =>
    action(loadInterests),
  );
  q("[data-filter]").addEventListener("change", () => action(enter));
  q("[data-refresh]").addEventListener("click", () => action(enter));
  q("[data-persona]").addEventListener("click", () =>
    action(() => navigate("persona")),
  );
  q("[data-memory]").addEventListener("click", () =>
    action(() => navigate("memory")),
  );
  root.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.dataset.plan || button.dataset.editPlan)
      return action(() =>
        openPlan(
          button.dataset.plan || button.dataset.editPlan,
          Boolean(button.dataset.editPlan),
        ),
      );
    if (button.dataset.control)
      return action(async () => {
        const item = snapshot.questions.find(
          (x) => x.id === button.dataset.question,
        );
        button.disabled = true;
        try {
          await api(`curiosity/${item.id}/control`, "POST", {
            expected_plan_version: item.plan.version,
            decision: button.dataset.control,
            reason:
              button.dataset.control === "pause"
                ? "管理员暂停，等待新的资料或安排"
                : "管理员决定放下本问题",
          });
          notice("探索安排已更新");
          await enter();
        } finally {
          button.disabled = false;
        }
      });
    if (button.dataset.record)
      return action(async () => {
        const openId = ++recordSequence;
        const item = await api(`curiosity/${button.dataset.record}`);
        const available = (
          await api(
            `curiosity-resources?audience=${encodeURIComponent(item.audience)}`,
          )
        ).filter((x) =>
          ["fact", "opinion", "inference", "experience"].includes(x.kind),
        );
        if (openId !== recordSequence || recordingNow) return;
        selected = item;
        recordResources = available;
        recording.reset();
        d("[data-error]").hidden = true;
        d("[data-question-title]").textContent = selected.question;
        field(recording, "memory").innerHTML =
          '<option value="">选择实际可用的记录</option>' +
          recordResources
            .map(
              (x) =>
                `<option value="${esc(x.id)}">${esc(x.content.slice(0, 100))} · v${x.revision}</option>`,
            )
            .join("");
        d("[data-preview]").textContent = recordResources.length
          ? "选择后可核对内容。"
          : "此范围没有可关联的自身记录，可先到记忆页录入或修订。";
        const receipt =
          selected.plan.completion_mode.includes("delivered") &&
          selected.plan.status !== "completed";
        d("[data-receipt-field]").hidden = !receipt;
        field(recording, "completion_receipt").required = receipt;
        dialog.showModal();
      });
  });
  field(recording, "memory").addEventListener("change", () => {
    const item = recordResources.find(
      (x) => x.id === field(recording, "memory").value,
    );
    d("[data-preview]").textContent = item?.content || "请选择记录。";
  });
  d("[data-close]").addEventListener("click", () => {
    if (!recordingNow) dialog.close();
  });
  dialog.addEventListener("cancel", (event) => {
    if (recordingNow) event.preventDefault();
  });
  recording.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (recordingNow) return;
    recordingNow = true;
    const button = recording.querySelector('button[type="submit"]');
    button.disabled = true;
    d("[data-error]").hidden = true;
    try {
      const memory = recordResources.find(
        (x) => x.id === field(recording, "memory").value,
      );
      await api(`curiosity/${selected.id}/record`, "POST", {
        expected_revision: selected.revision,
        expected_plan_version: selected.plan.version,
        memory: { id: memory.id, revision: memory.revision },
        reason: field(recording, "reason").value.trim(),
        completion_receipt: field(recording, "completion_receipt").value.trim(),
      });
      dialog.close();
      notice("收获已关联，原来源和人工登记方式已保留");
      await action(enter);
    } catch (error) {
      d("[data-error]").textContent = error.message;
      d("[data-error]").hidden = false;
    } finally {
      recordingNow = false;
      button.disabled = false;
    }
  });
  return { enter };
}
