import { escapeHtml as esc } from "./chat-format.mjs";

const roles = { content: "明确依据", scope: "范围依赖", legacy: "历史未分类" };
const states = {
  active: "有效",
  pending: "待核对",
  superseded: "已替代",
  forgotten: "已遗忘",
};
export function memorySources(item) {
  return item.source_refs
    .map(
      (ref) =>
        `<span class="type-label">${roles[item.source_roles?.[ref]] || "未分用途"}</span><button type="button" class="source-link" data-memory-source="${esc(ref)}">${esc(ref)}</button>`,
    )
    .join(" ");
}

export function createMemoryDependencies({ api, action, notice }) {
  const dialog = document.createElement("dialog");
  dialog.id = "memory-dependencies-dialog";
  dialog.innerHTML =
    '<div class="panel-heading"><h3>记忆依赖</h3><button type="button" data-close>关闭</button></div><div data-body></div>';
  document.body.append(dialog);
  const body = dialog.querySelector("[data-body]");
  const impact = document.getElementById("memory-edit-impact");
  let selected = null,
    generation = 0,
    timer = null,
    signature = "",
    reading = false,
    previewGeneration = 0;
  function related(rows) {
    return (
      rows
        .map(
          (row) =>
            `<div class="row-card"><div class="row-top"><span class="badge">${roles[row.dependency_kind] || "关联记忆"}</span><span>${states[row.status] || esc(row.status)} · v${row.revision}</span></div><p>${esc(row.content || "内容已清理")}</p><button type="button" data-memory-dependencies="${esc(row.id)}">查看此条依赖</button></div>`,
        )
        .join("") || '<p class="muted">没有已登记的关联。</p>'
    );
  }
  function render(data) {
    signature = JSON.stringify(data);
    const count = data.counts;
    body.innerHTML = `<p>${esc(data.memory.content || "内容已清理")}</p><p class="row-meta">版本 ${data.memory.revision} · ${states[data.memory.status] || esc(data.memory.status)}</p><details><summary>用途与遗忘规则</summary><p>${esc(data.note)}</p><p class="muted small-copy">“明确依据”参与来源、时间和有效期判断；“范围依赖”表示接触过的上下文，用于范围限制和遗忘传播。遗忘仍按全部来源检查，不能把范围依赖理解为可以保留私人内容。</p></details><p>依据来源 ${count.evidence_sources} 项 · 范围来源 ${count.scope_sources} 项${count.legacy_sources ? ` · 其中 ${count.legacy_sources} 项历史用途未分类` : ""}</p><p>内容派生 ${count.content_descendants} 条 · 全部派生 ${count.all_descendants} 条</p><details open><summary>来源及用途（${data.sources.length}）</summary>${data.sources.map((source) => `<p><span class="badge">${roles[source.role]}</span> ${source.suppressed ? `<span class="muted">来源内容已遗忘 · ${esc(source.source_id)}</span>` : `<button type="button" data-memory-source="${esc(source.source_id)}">${esc(source.source_id)}</button>`}</p>`).join("")}</details><details><summary>引用的记忆（${count.parents}）</summary>${related(data.parents)}${count.parents > data.parents.length ? `<p class="muted">仅列出前 ${data.related_limit} 条。</p>` : ""}</details><details><summary>直接派生的记忆（${count.children}）</summary>${related(data.children)}${count.children > data.children.length ? `<p class="muted">仅列出前 ${data.related_limit} 条。</p>` : ""}</details>`;
  }
  async function read() {
    if (reading || !selected) return;
    const id = selected,
      version = generation;
    reading = true;
    try {
      const data = await api(`memory/${encodeURIComponent(id)}/dependencies`);
      if (version !== generation || id !== selected) return;
      if (JSON.stringify(data) !== signature) render(data);
    } finally {
      reading = false;
    }
  }
  async function open(id) {
    selected = id;
    const version = ++generation;
    signature = "";
    body.innerHTML = '<p class="muted">正在读取依赖…</p>';
    if (!dialog.open) dialog.showModal();
    const data = await api(`memory/${encodeURIComponent(id)}/dependencies`);
    if (version !== generation || selected !== id) return;
    render(data);
    if (selected && !timer) timer = setInterval(() => action(read), 3000);
  }
  function close() {
    dialog.close();
  }
  dialog.addEventListener("close", () => {
    generation++;
    selected = null;
    signature = "";
    clearInterval(timer);
    timer = null;
    body.replaceChildren();
  });
  dialog.querySelector("[data-close]").addEventListener("click", close);
  document.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (button?.dataset.memoryDependencies)
      return action(() => open(button.dataset.memoryDependencies));
    if (button?.dataset.memorySource && dialog.contains(button)) close();
  });
  function clearImpact() {
    previewGeneration++;
    impact.hidden = true;
    impact.replaceChildren();
  }
  async function preview(id, request) {
    const version = ++previewGeneration;
    const data = await api(
      `memory/${encodeURIComponent(id)}/edit-preview`,
      "POST",
      request,
    );
    if (version !== previewGeneration) return;
    impact.hidden = false;
    impact.innerHTML = `<h4>${data.mode === "unchanged" ? "没有实际变更" : data.mode === "sharing" ? "共享范围变更" : "记录版本更新"}</h4><p>涉及 ${data.affected_memory_count} 条记忆、${data.affected_activity_count} 个活动。</p><p class="muted small-copy">${esc(data.note)}</p>${data.changed_fields.length ? `<p class="row-meta">变更字段：${data.changed_fields.map((key) => ({ content: "内容", tier: "层级", importance: "重要性", valid_until: "有效期", use_scope: "使用范围", disclosure_scope: "披露范围" })[key] || esc(key)).join("、")}</p>` : ""}<details><summary>受影响的记忆与活动</summary>${related(data.memories)}${data.activities.map((a) => `<p>${esc(a.goal)} · ${esc(a.status)} <button type="button" data-diagnostic-activity="${esc(a.id)}">查看活动诊断</button></p>`).join("")}${data.affected_memory_count > data.memories.length || data.affected_activity_count > data.activities.length ? `<p class="muted">每类仅列出前 ${data.related_limit} 项。</p>` : ""}</details>`;
    notice("已计算当前版本的修改影响，尚未保存修改");
  }
  function stop() {
    clearImpact();
    if (dialog.open) close();
    generation++;
    selected = null;
    clearInterval(timer);
    timer = null;
  }
  return { clearImpact, preview, stop };
}
