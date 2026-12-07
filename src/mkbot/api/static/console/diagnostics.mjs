import { escapeHtml as esc, sizeLabel } from "./chat-format.mjs";

const labels = {
  awake: "清醒",
  sleeping: "睡眠",
  winding_down: "正在收尾",
  waking: "正在醒来",
  chat: "会话",
  task: "任务",
  model: "模型请求",
  tool: "工具操作",
  delivery: "消息投递",
  running: "进行中",
  unknown: "结果待核对",
  failed: "失败",
  succeeded: "成功",
  invalidated: "依据失效",
  completed: "已完成",
  paused: "已暂停",
  waiting: "等待中",
  queued: "已排队",
  interrupted: "执行中断",
  captured: "已记录输入",
  not_recorded: "没有历史输入快照",
  disabled: "当时未启用记录",
  oversize: "超过记录上限",
  expired: "快照已到期",
  evicted: "按容量清理",
  redacted: "内容已清理",
  pending: "待发送",
  sending: "发送中",
  sent: "已送达",
  cancelled: "已取消",
  reserved: "已预留",
  settled: "已结算",
  released: "已释放",
  no_reply: "无需回复",
  reply: "已选择回复",
  defer: "已暂缓",
  external_input: "外部调用提供的消息",
  rules: "运行规则",
  persona: "人格配置",
  capabilities: "能力说明",
};
const label = (value) => labels[value] || value;
const pretty = (value) => esc(JSON.stringify(value, null, 2));

export function createDiagnostics({
  api,
  action,
  notice,
  navigate,
  when,
  isActive,
  openRecovery,
}) {
  const root = document.getElementById("diagnostics");
  root.innerHTML = `<article class="panel"><div class="panel-heading"><h3>单轮诊断</h3><button data-refresh>刷新记录</button></div><p class="muted">查看调用当时保存的可见输入、来源依赖、执行决定与回执。诊断不会重跑模型；没有留存的历史输入会明确标出。</p>
    <label>选择活动<select data-activity><option value="">全部模型调用</option></select></label><div data-activity-report></div>
    <details><summary>输入快照的保留规则</summary><p class="muted small-copy">关闭后停止保存新快照内容。新调用或查看诊断时，按期限和容量清理既有快照；限制的是保留内容大小，不是数据库文件大小。原始聊天、检查点与已有调用结果有独立的保留规则。图片字节、身份验证头和协议推理字段不额外复制。</p>
    <form data-settings><label class="check-label"><input name="enabled" type="checkbox">保留新的可见输入快照</label><div class="form-grid"><label>保留时间（小时）<input name="retention_hours" type="number" min="1" max="720" required></label><label>最多保留快照数<input name="max_snapshots" type="number" min="1" max="2000" required></label><label>单份内容上限（字节）<input name="max_snapshot_bytes" type="number" min="1024" max="2000000" required></label><label>保留内容总上限（字节）<input name="max_total_bytes" type="number" min="1024" max="200000000" required></label></div><button type="submit">保存快照规则</button><span data-storage class="muted"></span></form></details></article>
    <article class="panel"><div class="panel-heading"><h3>模型调用</h3><span data-page></span></div><div data-calls></div><div class="button-row"><button data-prev>上一页</button><button data-next>下一页</button></div></article>
    <article class="panel" data-inspector hidden></article>
    <article class="panel" data-extra hidden></article>`;
  const q = (selector) => root.querySelector(selector),
    settings = q("[data-settings]"),
    field = (name) => settings.elements.namedItem(name);
  const activityLabel = (a) =>
    `${when(a.created_at)} · ${label(a.kind)} · ${a.goal.slice(0, 40)} · ${label(a.status)}`;
  let config = null,
    selectedActivity = "",
    selectedCall = null,
    activityReport = null,
    calls = [],
    offset = 0,
    hasMore = false,
    timer = null,
    generation = 0,
    viewGeneration = 0,
    callGeneration = 0,
    extraGeneration = 0,
    polling = false,
    signature = "",
    activitySignature = "";
  function storageView(data) {
    config = data.config;
    field("enabled").checked = config.content.enabled;
    for (const name of [
      "retention_hours",
      "max_snapshots",
      "max_snapshot_bytes",
      "max_total_bytes",
    ])
      field(name).value = config.content[name];
    q("[data-storage]").textContent =
      `${data.retained_snapshots} 份 · ${sizeLabel(data.stored_bytes)} · 配置版本 ${config.revision}`;
  }
  function renderChoices(activities) {
    const rows = [...activities];
    if (activityReport && !rows.some((a) => a.id === selectedActivity))
      rows.push(activityReport.activity);
    const markup =
      '<option value="">全部模型调用</option>' +
      rows
        .map(
          (a) =>
            `<option value="${esc(a.id)}">${esc(activityLabel(a))}</option>`,
        )
        .join("");
    if (q("[data-activity]").innerHTML !== markup)
      q("[data-activity]").innerHTML = markup;
    q("[data-activity]").value = selectedActivity;
  }
  function renderActivity(data) {
    activityReport = data;
    if (!data) {
      q("[data-activity-report]").innerHTML = "";
      return;
    }
    const a = data.activity;
    q("[data-activity-report]").innerHTML =
      `<div class="row-card"><div class="row-top"><strong>${esc(a.goal)}</strong><span class="badge">${esc(label(a.status))}</span></div><p>${esc(data.diagnosis.reason)}</p><p class="row-meta">${esc(label(a.kind))} · ${esc(a.conversation_id || "角色内部")} · 活动版本 ${a.version} · 当前阶段 ${esc(label(data.lifecycle.phase))}</p>
      ${data.is_plan_container ? '<p class="muted">这是长期目标容器，实际请求记录在下面的执行轮次中。</p>' : ""}
      <div class="button-row"><button data-root-budget="${esc(a.root_id)}" data-budget-basis="${esc(a.id)}">查看原执行与额度</button><button data-checkpoint="${esc(a.id)}">查看保存的检查点消息</button>${a.parent_id ? `<button data-diagnostic-activity="${esc(a.parent_id)}">查看上级活动</button>` : ""}</div>
      <details><summary>执行与消息回执</summary><dl class="memory-details"><dt>当前上下文</dt><dd>${esc(data.context.reason || "已登记依赖仍可用")}</dd><dt>刷新次数</dt><dd>${data.checkpoint_summary.context_refreshes}</dd><dt>保存的决定</dt><dd><pre class="source-text">${pretty(data.decision || data.inbox_review || "没有额外终止决定")}</pre></dd></dl>
      ${data.work.map((w) => `<p>${esc(label(w.kind))} · ${esc(label(w.status))}${w.detail ? ` · ${esc(w.detail)}` : ""}${w.status === "unknown" ? ` <button data-diag-recovery="${esc(w.id)}">查看待核对工作</button>` : ""}</p>`).join("")}
      ${data.tools.map((t) => `<p><button data-diag-tool="${esc(t.id)}">${esc(t.tool)} · ${esc(label(t.status))}</button></p>`).join("")}
      ${data.deliveries.map((d) => `<p>投递 · ${esc(label(d.status))}${d.sent_at ? ` · ${when(d.sent_at)}` : ""}${d.error ? ` · ${esc(d.error)}` : ""}</p>`).join("")}</details>
      ${data.children.length ? `<details><summary>关联执行（${data.children.length}）</summary>${data.children.map((child) => `<p><button data-diagnostic-activity="${esc(child.id)}">${esc(child.goal)}</button> · ${esc(label(child.status))}</p>`).join("")}</details>` : ""}
      <details><summary>当前依赖与事件时间线</summary><p class="muted small-copy">当前依赖可能累计多轮。调用当时的依赖保存在相应输入快照中。</p><pre class="source-text">${pretty(data.current_references)}</pre><ol>${data.timeline.map((e) => `<li><strong>${esc(e.event_type)}</strong> · ${when(e.occurred_at)}<pre class="source-text">${pretty(e.data)}</pre></li>`).join("")}</ol></details></div>`;
  }
  function renderCalls() {
    q("[data-page]").textContent =
      `第 ${Math.floor(offset / 25) + 1} 页 · 本页 ${calls.length} 次`;
    q("[data-prev]").disabled = !offset;
    q("[data-next]").disabled = !hasMore;
    q("[data-calls]").innerHTML =
      calls
        .map(
          (call) =>
            `<div class="row-card"><div class="row-top"><strong>${esc(call.model)}</strong><span class="badge">${esc(label(call.status))}</span></div><p class="row-meta">${when(call.started_at)} · ${esc(call.provider)} · ${esc(call.role)} · 第 ${call.attempt} 次尝试${call.error_kind ? ` · ${esc(call.error_kind)}` : ""}</p><p>${esc(label(call.snapshot_status))}${call.metrics ? ` · 正文 ${call.metrics.text_characters} 字符 · 工具定义 ${sizeLabel(call.metrics.tool_schema_bytes)} · 图片 ${call.metrics.images}` : ""}</p><div class="button-row"><button data-diagnostic-call="${esc(call.id)}">查看实际可见输入</button><button data-diagnostic-activity="${esc(call.activity_id)}">查看这一轮</button></div></div>`,
        )
        .join("") ||
      '<p class="muted">没有模型调用记录。查看诊断不会创建新请求。</p>';
  }
  const callSignature = (data) =>
    JSON.stringify([
      data.status,
      data.finished_at,
      data.input.status,
      data.input.removed_at,
      data.response_available,
      data.context_invalidated,
      data.usage,
    ]);
  function renderCall(data) {
    selectedCall = data;
    signature = callSignature(data);
    q("[data-inspector]").hidden = false;
    const snap = data.input,
      payload = snap.payload,
      metrics = snap.metrics || {},
      provenance = snap.provenance;
    const usage = data.usage
      ? `输入 ${data.usage.input_tokens} / 输出 ${data.usage.output_tokens} token`
      : "供应商未报告用量";
    q("[data-inspector]").innerHTML =
      `<div class="panel-heading"><h3>调用当时的可见输入</h3><span class="badge">${esc(label(snap.status))}</span></div><p>${esc(data.provider)} / ${esc(data.model)} · 第 ${data.attempt} 次尝试 · ${when(data.started_at)}</p><p class="muted">${usage} · 路由配置版本 ${data.route_revision}</p><p class="muted small-copy">保存的是交给适配器前的网关结构，图片使用编号与校验信息。协议推理字段及身份验证头不展示；未保留的字段会明确标注。</p>
      <div class="button-row"><button data-diagnostic-activity="${esc(data.activity_id)}">查看所属活动与回执</button></div>
      ${snap.removal_reason ? `<p class="notice">${esc(snap.removal_reason)}</p>` : ""}
      ${
        payload
          ? `<div class="button-row"><button data-export>导出这份可见记录</button></div><p class="row-meta">结构化请求 ${sizeLabel(metrics.request_bytes)} · 可见正文 ${metrics.text_characters} 字符 · 工具定义 ${sizeLabel(metrics.tool_schema_bytes)} · 图片 ${metrics.images}</p>
      <div class="diagnostic-sections">${snap.sections.map((section) => `<details><summary>${section.index + 1}. ${esc(section.label)} · ${section.characters} 字符 / ${sizeLabel(section.message_bytes || section.utf8_bytes)}</summary>${section.reasoning_omitted ? '<p class="muted small-copy">此消息含未复制的协议推理字段。</p>' : ""}${section.spans ? `<div class="button-row">${section.spans.map((span) => `<button data-span-message="${section.index}" data-span-start="${span.start}" data-span-end="${span.end}" data-span-kind="${esc(span.kind)}">查看${esc(label(span.kind))}${span.config_revision ? ` v${span.config_revision}` : ""}</button>`).join("")}</div>` : ""}<pre class="source-text">${pretty(payload.messages[section.index])}</pre></details>`).join("")}</div>
      <details><summary>本次提供的工具定义（${payload.tools.length}）</summary><pre class="source-text">${pretty(payload.tools)}</pre></details>
      <details><summary>模型参数与省略说明</summary><pre class="source-text">${pretty({ max_output_tokens: payload.max_output_tokens, parameters: payload.parameters, omissions: payload.omissions })}</pre></details>`
          : ""
      }
      ${
        provenance
          ? `<details><summary>当次登记的来源依赖</summary><p>记忆 ${provenance.memories.length} 项 · 材料来源 ${provenance.independent_source_count} 项 · 范围来源 ${provenance.scope_source_count} 项</p><p class="muted small-copy">依赖可能包含此前已确认动作使用过的资料。来源数量不等于事实确认次数，消息正文以快照为准。</p><div class="button-row">${provenance.sources
              .filter((s) => s.independent)
              .slice(0, 12)
              .map(
                (s) =>
                  `<button data-memory-source="${esc(s.id)}">查看来源 ${esc(s.kind)}</button>`,
              )
              .join(
                "",
              )}</div><pre class="source-text">${pretty(provenance)}</pre></details>`
          : ""
      }
      <details><summary>该次模型的可见返回</summary><pre class="source-text">${pretty(data.reply || "尚无已确认返回，或内容已按失效规则清理")}</pre></details>
      <details><summary>原调用与费用账本</summary><p class="muted small-copy">价格来自开始调用时保存的配置，各范围是同一请求的不同约束。</p><pre class="source-text">${pretty({ id: data.id, request_key: data.request_key, status: data.status, error_kind: data.error_kind, elapsed_ms: data.elapsed_ms, prices: data.prices, usage: data.usage, reservations: data.reservations })}</pre></details>`;
  }
  function clearInput() {
    selectedCall = null;
    signature = "";
    q("[data-inspector]").innerHTML = "";
    q("[data-inspector]").hidden = true;
    q("[data-extra]").innerHTML = "";
    q("[data-extra]").hidden = true;
    extraGeneration++;
  }
  async function loadCalls() {
    const id = ++generation;
    const data = await api(
      `diagnostics/calls?offset=${offset}&limit=25${selectedActivity ? `&activity_id=${encodeURIComponent(selectedActivity)}` : ""}`,
    );
    if (id !== generation || !isActive()) return;
    calls = data.items;
    hasMore = data.has_more;
    renderCalls();
  }
  async function inspectActivity(id) {
    clearInput();
    selectedActivity = id;
    offset = 0;
    activitySignature = "";
    const version = ++callGeneration;
    if (!id) {
      renderActivity(null);
      q("[data-activity]").value = "";
      await loadCalls();
      return;
    }
    const data = await api(`diagnostics/activities/${encodeURIComponent(id)}`);
    if (version !== callGeneration || !isActive()) return;
    if (!Array.from(q("[data-activity]").options).some((x) => x.value === id))
      q("[data-activity]").add(new Option(activityLabel(data.activity), id));
    q("[data-activity]").value = id;
    activitySignature = JSON.stringify(data);
    renderActivity(data);
    await loadCalls();
  }
  async function inspectCall(id) {
    clearInput();
    const version = ++callGeneration;
    const data = await api(`diagnostics/calls/${encodeURIComponent(id)}`);
    if (version !== callGeneration || !isActive()) return;
    if (selectedActivity !== data.activity_id) {
      const report = await api(
        `diagnostics/activities/${encodeURIComponent(data.activity_id)}`,
      );
      if (version !== callGeneration || !isActive()) return;
      selectedActivity = data.activity_id;
      offset = 0;
      if (
        !Array.from(q("[data-activity]").options).some(
          (x) => x.value === selectedActivity,
        )
      )
        q("[data-activity]").add(
          new Option(activityLabel(report.activity), selectedActivity),
        );
      q("[data-activity]").value = selectedActivity;
      activitySignature = JSON.stringify(report);
      renderActivity(report);
      await loadCalls();
      if (version !== callGeneration || !isActive()) return;
    }
    renderCall(data);
    q("[data-inspector]").scrollIntoView({
      behavior: "smooth",
      block: "start",
    });
  }
  async function poll() {
    if (polling || !isActive()) return;
    polling = true;
    const version = callGeneration;
    try {
      const choices = await api("diagnostics/activities");
      if (!isActive() || version !== callGeneration) return;
      renderChoices(choices);
      if (selectedCall) {
        const id = selectedCall.id,
          status = await api(
            `diagnostics/calls/${encodeURIComponent(id)}/state`,
          );
        if (!isActive() || version !== callGeneration) return;
        const next = JSON.stringify([
          status.status,
          status.finished_at,
          status.snapshot_status,
          status.removed_at,
          status.response_available,
          status.context_invalidated,
          status.usage,
        ]);
        if (next !== signature) {
          const data = await api(`diagnostics/calls/${encodeURIComponent(id)}`);
          if (isActive() && version === callGeneration) {
            renderCall(data);
            q("[data-extra]").innerHTML = "";
            q("[data-extra]").hidden = true;
            extraGeneration++;
          }
        }
      }
      if (selectedActivity) {
        const data = await api(
          `diagnostics/activities/${encodeURIComponent(selectedActivity)}`,
        );
        if (!isActive() || version !== callGeneration) return;
        const next = JSON.stringify(data);
        if (next !== activitySignature) {
          activitySignature = next;
          renderActivity(data);
          if (data.context.status === "invalidated") {
            q("[data-extra]").innerHTML = "";
            q("[data-extra]").hidden = true;
            extraGeneration++;
          }
        }
      }
    } catch (error) {
      if (isActive()) notice(`诊断状态刷新失败：${error.message}`, true);
    } finally {
      polling = false;
    }
  }
  async function enter() {
    const viewId = viewGeneration;
    const loadId = ++generation;
    const [storage, activities] = await Promise.all([
      api("diagnostics"),
      api("diagnostics/activities"),
    ]);
    if (!isActive() || loadId !== generation) return;
    storageView(storage);
    renderChoices(activities);
    await loadCalls();
    if (viewId !== viewGeneration || !isActive()) return;
    if (selectedActivity) {
      const data = await api(
        `diagnostics/activities/${encodeURIComponent(selectedActivity)}`,
      );
      if (viewId === viewGeneration && isActive()) {
        renderActivity(data);
        activitySignature = JSON.stringify(data);
      }
    }
    if (viewId === viewGeneration && isActive() && !timer)
      timer = setInterval(poll, 3000);
  }
  function stop() {
    viewGeneration++;
    generation++;
    callGeneration++;
    extraGeneration++;
    clearInterval(timer);
    timer = null;
    clearInput();
    renderActivity(null);
    calls = [];
    q("[data-calls]").innerHTML = "";
    activitySignature = "";
  }
  settings.addEventListener("submit", (event) => {
    event.preventDefault();
    action(async () => {
      const content = { enabled: field("enabled").checked };
      for (const name of [
        "retention_hours",
        "max_snapshots",
        "max_snapshot_bytes",
        "max_total_bytes",
      ])
        content[name] = Number(field(name).value);
      await api("config/diagnostics", "PUT", {
        expected_revision: config.revision,
        content,
      });
      notice("快照规则已保存");
      storageView(await api("diagnostics"));
      await poll();
    });
  });
  q("[data-activity]").addEventListener("change", () =>
    action(() => inspectActivity(q("[data-activity]").value)),
  );
  q("[data-refresh]").addEventListener("click", () =>
    action(async () => {
      await loadCalls();
      await poll();
    }),
  );
  q("[data-prev]").addEventListener("click", () =>
    action(async () => {
      offset = Math.max(0, offset - 25);
      await loadCalls();
    }),
  );
  q("[data-next]").addEventListener("click", () =>
    action(async () => {
      offset += 25;
      await loadCalls();
    }),
  );
  document.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    const activity = button.dataset.diagnosticActivity,
      call = button.dataset.diagnosticCall;
    if (activity || call)
      return action(async () => {
        if (!isActive()) await navigate("diagnostics");
        if (isActive())
          await (activity ? inspectActivity(activity) : inspectCall(call));
      });
    if (!root.contains(button)) return;
    if (button.dataset.diagRecovery)
      return action(() => openRecovery(button.dataset.diagRecovery));
    if (button.dataset.checkpoint || button.dataset.diagTool)
      return action(async () => {
        const id = ++extraGeneration;
        const data = await api(
          button.dataset.checkpoint
            ? `diagnostics/activities/${encodeURIComponent(button.dataset.checkpoint)}/checkpoint`
            : `diagnostics/tools/${encodeURIComponent(button.dataset.diagTool)}`,
        );
        if (id !== extraGeneration || !isActive()) return;
        q("[data-extra]").hidden = false;
        q("[data-extra]").innerHTML =
          `<h3>${button.dataset.checkpoint ? "原检查点保存的消息" : "原工具调用记录"}</h3><pre class="source-text">${pretty(data)}</pre>`;
        q("[data-extra]").scrollIntoView({
          behavior: "smooth",
          block: "start",
        });
      });
    if (
      button.hasAttribute("data-span-message") &&
      selectedCall?.input.payload
    ) {
      extraGeneration++;
      const message =
        selectedCall.input.payload.messages[Number(button.dataset.spanMessage)];
      const part = Array.from(message.content)
        .slice(Number(button.dataset.spanStart), Number(button.dataset.spanEnd))
        .join("");
      q("[data-extra]").hidden = false;
      q("[data-extra]").innerHTML =
        `<h3>${esc(label(button.dataset.spanKind))} · 调用时片段</h3><pre class="source-text">${esc(part)}</pre>`;
      q("[data-extra]").scrollIntoView({ behavior: "smooth", block: "start" });
    }
    if (button.hasAttribute("data-export") && selectedCall) {
      return action(async () => {
        const id = selectedCall.id,
          version = callGeneration;
        const current = await api(
          `diagnostics/calls/${encodeURIComponent(id)}`,
        );
        if (version !== callGeneration || !isActive()) return;
        renderCall(current);
        const url = URL.createObjectURL(
          new Blob([JSON.stringify(current, null, 2)], {
            type: "application/json",
          }),
        );
        const link = document.createElement("a");
        link.href = url;
        link.download = `mkbot-call-${id}.json`;
        link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      });
    }
  });
  return { enter, stop, inspectActivity, inspectCall };
}
