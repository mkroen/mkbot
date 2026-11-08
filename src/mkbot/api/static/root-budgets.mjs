const $ = (id) => document.getElementById(id);
const names = {
  steps: "累计步骤",
  seconds: "有效执行秒数",
  context_refreshes: "近况刷新次数",
  model_attempts: "模型尝试次数",
  micro_usd: "模型费用（美元）",
  plan_runs: "目标执行轮数",
};
const states = {
  queued: "待执行",
  running: "执行中",
  waiting: "等待中",
  paused: "已暂停",
  completed: "已完成",
  cancelled: "已取消",
  failed: "已失败",
  interrupted: "执行中断",
  unknown: "结果未知",
};
const money = (value) => (Number(value || 0) / 1_000_000).toFixed(6);
const valueLabel = (key, value) =>
  key === "micro_usd"
    ? money(value)
    : Number(value || 0).toLocaleString("zh-CN", { maximumFractionDigits: 3 });
const active = (item) =>
  !["completed", "cancelled", "failed"].includes(item.status);

export function createRootBudgets({
  api,
  action,
  notice,
  navigate,
  openPlan,
  openRecovery,
  escapeHtml: esc,
  when,
}) {
  let selected = null,
    current = null,
    preferredBasis = null,
    editing = null,
    usageCall = null,
    policy = null,
    busy = false,
    sequence = 0;
  const keys = Object.keys(names);
  function closeForms() {
    $("budget-change-editor").hidden = true;
    $("budget-usage-editor").hidden = true;
    editing = null;
    usageCall = null;
  }
  function remainingGrant(grant) {
    const amounts = { ...grant.delta };
    for (const item of current.changes.filter((c) => c.grant_id === grant.id))
      for (const key of keys) amounts[key] += item.delta[key] || 0;
    return amounts;
  }
  function render(data) {
    current = data;
    $("budget-root-title").textContent = data.goal;
    $("budget-root-meta").textContent =
      `${data.root_id}${data.initialized ? ` · 额度版本 ${data.revision} · 原始活动${states[data.root_status] || ""} · 未结束活动 ${data.open_activity_count ?? "—"} 条` : ""}`;
    if (!data.initialized) {
      $("budget-root-detail").innerHTML =
        `<p class="muted">${esc(data.message)}</p>`;
      return;
    }
    const canChange = !data.executing_count && !data.unresolved_work.length;
    const canGrant =
      canChange && data.members.some((x) => active(x) && x.context_valid);
    const metrics = Object.entries(data.metrics)
      .map(
        ([key, item]) =>
          `<div class="budget-metric"><strong>${esc(names[key] || key)}</strong><p class="budget-amount">${valueLabel(key, item.used)} / ${valueLabel(key, item.limit)}</p><p>可用 ${valueLabel(key, item.remaining)}</p><small class="muted">初始 ${valueLabel(key, data.base_limits[key])} · 其中预留 ${valueLabel(key, item.reserved)}</small>${item.over_limit ? `<p class="error">实际占用超出 ${valueLabel(key, item.over_limit)}</p>` : ""}</div>`,
      )
      .join("");
    const blocks = data.blocks
      .map(
        (b) =>
          `<p class="muted">${when(b.created_at)} · ${esc(names[b.metric] || "其他限制")}：${esc(b.reason)}${b.requested != null ? ` · 上次请求 ${valueLabel(b.metric, b.requested)}，当时占用 ${valueLabel(b.metric, b.used)} / ${valueLabel(b.metric, b.limit_value)}` : ""}</p>`,
      )
      .join("");
    const unresolved = data.unresolved_work
      .map(
        (w) =>
          `<div class="plan-run"><span>${esc(w.kind)} · ${esc(states[w.status] || w.status)} · ${esc(w.activity_id || "")}</span>${w.status === "unknown" ? `<button data-budget-recovery="${esc(w.id)}">核对执行结果</button>` : ""}</div>`,
      )
      .join("");
    const members = data.members
      .map(
        (item) =>
          `<div class="row-card"><strong>${esc(item.goal)}</strong><p class="row-meta">${esc(states[item.status] || item.status)} · ${esc(item.kind)} · ${esc(item.id)}</p>${item.reason ? `<p class="muted">${esc(item.reason)}</p>` : ""}<div class="button-row">${item.kind === "long_term_goal" ? `<button data-budget-plan="${esc(item.id)}">查看目标</button>` : item.context_valid && ["paused", "waiting", "interrupted", "queued"].includes(item.status) ? `<button data-budget-run="${esc(item.id)}" data-scheduled="${item.scheduler_status || ""}">${item.scheduler_status === "held" ? "接回原轮次" : item.scheduler_status ? "查看运行调度" : "继续原轮次"}</button>` : ""}</div></div>`,
      )
      .join("");
    const plans = data.plans
      .map(
        (item) =>
          `<div class="row-card"><strong>${esc(item.goal)}</strong><p>${item.limit == null ? "尚未开始，轮数上限将在首次调度时保存" : `已执行 ${item.used} / ${item.limit} 轮，初始上限 ${item.run_limit_base}`}${item.due_at ? ` · 下次 ${when(item.due_at)}` : ""}</p>${item.can_schedule ? `<button data-budget-schedule="${esc(item.activity_id)}" data-plan-version="${item.version}">现在安排下一轮</button>` : ""}</div>`,
      )
      .join("");
    const calls = data.unknown_usage
      .map(
        (call) =>
          `<div class="row-card"><strong>${esc(call.provider)} / ${esc(call.model)}</strong><p class="row-meta">${when(call.started_at)} · ${esc(states[call.status] || call.status)} · ${esc(call.id)}</p><p>原费用预留：${money(call.estimated_micro_usd)} 美元</p>${call.can_confirm ? `<button data-budget-usage="${esc(call.id)}">核对实际用量</button>` : '<p class="muted">先核对执行结果，费用预留继续保留。</p>'}</div>`,
      )
      .join("");
    const reviews = data.usage_reviews
      .map(
        (review) =>
          `<div class="row-card"><strong>人工核对用量 · ${money(review.cost_micro_usd)} 美元</strong><p class="row-meta">${when(review.created_at)} · ${esc(review.call_id)}</p><p>输入 ${review.usage.input_tokens} · 输出 ${review.usage.output_tokens} · 缓存输入 ${review.usage.cached_input_tokens}</p><p class="plan-text">${esc(review.redacted ? "原活动依据已失效，文字说明已清理" : review.reason)}</p></div>`,
      )
      .join("");
    const history = data.changes
      .map((change) => {
        const remaining =
          change.kind === "grant" ? remainingGrant(change) : null;
        const reclaimable =
          remaining &&
          keys.some(
            (key) =>
              remaining[key] > 0 &&
              (key === "plan_runs"
                ? data.plans.find((p) => p.activity_id === change.plan_id)
                    ?.remaining > 0
                : data.metrics[key].remaining > 0),
          );
        const deltas = Object.entries(change.delta)
          .filter(([, v]) => v)
          .map(
            ([key, v]) =>
              `${names[key]} ${v > 0 ? "+" : "−"}${valueLabel(key, Math.abs(v))}（${valueLabel(key, change.before_limits[key])} → ${valueLabel(key, change.after_limits[key])}）`,
          )
          .join("；");
        return `<article class="row-card"><div class="row-top"><strong>${change.kind === "grant" ? "追加额度" : "收回未用额度"}</strong><span class="badge">规则版本 ${change.policy_revision}</span></div><p class="row-meta">${when(change.created_at)} · ${esc(change.id)}</p><p>${esc(deltas)}</p><p class="plan-text">${esc(change.redacted ? "关联依据已失效，文字说明已清理；数值账本保留。" : change.reason)}</p><details><summary>批准时的占用与预留</summary><pre>${esc(JSON.stringify(change.usage_snapshot, null, 2))}</pre></details>${canChange && reclaimable ? `<button data-budget-reclaim="${esc(change.id)}">收回这笔未用额度</button>` : ""}</article>`;
      })
      .join("");
    $("budget-root-detail").innerHTML =
      `<p class="muted">以下是同一根活动及其派生工作的累计占用，包含尚未核实的预留。模型费用使用当次保存的价格；共享每日限额另行生效。</p><div class="budget-metrics">${metrics}</div><details><summary>初始额度的来源</summary><p class="muted">初始额度在工作开始时保存，新的全局默认值只影响新工作。</p><pre>${esc(JSON.stringify(data.source, null, 2))}</pre></details>${!canChange ? '<p class="notice">仍有执行中或未知工作，请先暂停并核对，再变更额度。</p>' : ""}<div class="button-row"><button id="budget-grant-open" class="primary" ${canGrant ? "" : "disabled"}>追加额度</button><button data-go="scheduler">查看运行调度</button></div>${blocks ? `<details><summary>最近触发的限制（历史记录）</summary>${blocks}<p class="muted">共享日限额、单次请求尝试上限、无进展检测和来源失效，不会因追加根额度而解除。</p></details>` : ""}${unresolved ? `<h4>待核对的执行</h4>${unresolved}` : ""}${plans ? `<h4>目标轮数</h4>${plans}<p class="muted">${data.scheduler.enabled && data.scheduler.run_plans ? "已启用到期计划调度。" : "自动调度或计划执行尚未开启，安排会保存到启用后执行。"}</p>` : ""}<details><summary>原活动与后续轮次（${data.members.length}）</summary>${members}</details><h4>额度变更记录</h4>${history || '<p class="muted">尚无人工追加或收回记录。</p>'}${calls ? `<h4>实际用量待核对</h4>${calls}` : ""}${reviews ? `<details><summary>人工用量核对记录（${data.usage_reviews.length}）</summary>${reviews}</details>` : ""}`;
  }
  async function refreshRoot() {
    if (!selected) {
      $("budget-root-panel").hidden = true;
      return;
    }
    const id = selected,
      request = ++sequence;
    const data = await api(`root-budgets/${id}`);
    if (request !== sequence || selected !== id) return;
    $("budget-root-panel").hidden = false;
    render(data);
  }
  async function load() {
    if (!busy) closeForms();
    const [rows, rules] = await Promise.all([
      api("root-budgets"),
      api("config/renewal"),
    ]);
    policy = rules;
    $("budget-policy-version").textContent = `规则版本 ${rules.revision}`;
    $("budget-policy-json").value = JSON.stringify(rules.content, null, 2);
    if (!selected) selected = rows[0]?.root_id || null;
    $("budget-root-select").innerHTML = rows
      .map(
        (row) =>
          `<option value="${esc(row.root_id)}">${esc(row.goal)} · ${esc(row.root_id.slice(0, 8))}</option>`,
      )
      .join("");
    if (selected && !rows.some((row) => row.root_id === selected))
      $("budget-root-select").insertAdjacentHTML(
        "beforeend",
        `<option value="${esc(selected)}">当前查看的根活动 · ${esc(selected.slice(0, 8))}</option>`,
      );
    $("budget-root-select").value = selected || "";
    $("budget-root-empty").hidden = Boolean(selected);
    await refreshRoot();
  }
  function openChange(grantId = null) {
    if (busy || !current?.initialized) return;
    closeForms();
    const grant = grantId
      ? current.changes.find((x) => x.id === grantId)
      : null;
    editing = {
      root: current.root_id,
      revision: current.revision,
      grant,
      requestId: crypto.randomUUID(),
      snapshot: current,
    };
    $("budget-change-title").textContent = grant
      ? "收回当前未用额度"
      : "追加累计额度";
    $("budget-change-summary").textContent =
      `${current.goal} · 版本 ${current.revision}。原累计用量和根活动保持不变。`;
    const basis = current.members.filter((x) => active(x) && x.context_valid);
    $("budget-basis").innerHTML = basis
      .map(
        (x) =>
          `<option value="${esc(x.id)}">${esc(x.goal)} · ${esc(x.id.slice(0, 8))}</option>`,
      )
      .join("");
    if (preferredBasis && basis.some((x) => x.id === preferredBasis))
      $("budget-basis").value = preferredBasis;
    $("budget-plan").innerHTML =
      '<option value="">仅调整共享的根额度</option>' +
      current.plans
        .filter((x) => x.limit != null && active(x))
        .map(
          (x) =>
            `<option value="${esc(x.activity_id)}">${esc(x.goal)} · ${x.used}/${x.limit} 轮</option>`,
        )
        .join("");
    if (
      preferredBasis &&
      current.plans.some(
        (x) => x.activity_id === preferredBasis && x.limit != null && active(x),
      )
    )
      $("budget-plan").value = preferredBasis;
    $("budget-basis-fields").hidden = Boolean(grant);
    $("budget-basis").required = !grant;
    $("budget-basis").disabled = Boolean(grant);
    $("budget-plan").disabled = Boolean(grant);
    const allowed = grant ? remainingGrant(grant) : null;
    for (const key of keys) {
      const input = $("budget-add-" + key);
      input.value = "0";
      if (grant) {
        const available =
          key === "plan_runs"
            ? current.plans.find((x) => x.activity_id === grant.plan_id)
                ?.remaining || 0
            : current.metrics[key].remaining;
        input.max =
          key === "micro_usd"
            ? money(Math.min(allowed[key] || 0, available))
            : Math.floor(Math.min(allowed[key] || 0, available));
      } else
        input.max = {
          steps: 1000,
          seconds: 36000,
          context_refreshes: 40,
          model_attempts: 200,
          micro_usd: 10,
          plan_runs: 100,
        }[key];
    }
    $("budget-change-reason").value = "";
    $("budget-change-save").textContent = grant
      ? "保存收回记录"
      : "保存追加额度";
    $("budget-change-editor").hidden = false;
    preview();
    $("budget-change-editor").scrollIntoView({
      behavior: "smooth",
      block: "start",
    });
  }
  function amounts() {
    return Object.fromEntries(
      keys.map((key) => [
        key,
        key === "micro_usd"
          ? Math.round(Number($("budget-add-" + key).value || 0) * 1_000_000)
          : Number($("budget-add-" + key).value || 0),
      ]),
    );
  }
  function preview() {
    if (!editing) return;
    const values = amounts(),
      sign = editing.grant ? -1 : 1;
    const planId = editing.grant?.plan_id || $("budget-plan").value;
    $("budget-change-preview").textContent =
      Object.entries(values)
        .filter(([, v]) => v)
        .map(([key, value]) => {
          const before =
            key === "plan_runs"
              ? editing.snapshot.plans.find((x) => x.activity_id === planId)
                  ?.limit
              : editing.snapshot.limits[key];
          return `${names[key]}：${before == null ? "请先选择目标" : `${valueLabel(key, before)} → ${valueLabel(key, before + sign * value)}`}`;
        })
        .join("；") || "填写数值后，在这里核对变更后的累计上限。";
  }
  for (const key of keys)
    $("budget-add-" + key).addEventListener("input", preview);
  $("budget-plan").addEventListener("change", preview);
  $("budget-root-select").addEventListener("change", () => {
    selected = $("budget-root-select").value;
    preferredBasis = null;
    closeForms();
    action(refreshRoot);
  });
  $("budget-refresh").addEventListener("click", () =>
    action(async () => {
      closeForms();
      await load();
    }),
  );
  $("budget-change-close").addEventListener("click", closeForms);
  $("budget-usage-close").addEventListener("click", closeForms);
  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-root-budget]");
    if (!button || busy) return;
    selected = button.dataset.rootBudget;
    preferredBasis = button.dataset.budgetBasis || null;
    closeForms();
    action(() => navigate("usage"));
  });
  $("budget-root-detail").addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button || busy) return;
    if (button.id === "budget-grant-open") return openChange();
    if (button.dataset.budgetReclaim)
      return openChange(button.dataset.budgetReclaim);
    if (button.dataset.budgetUsage) {
      closeForms();
      usageCall = {
        id: button.dataset.budgetUsage,
        root: current.root_id,
        requestId: crypto.randomUUID(),
      };
      for (const field of ["input", "output", "cached"])
        $("budget-usage-" + field).value = field === "cached" ? "0" : "";
      $("budget-usage-reason").value = "";
      $("budget-usage-call").textContent = usageCall.id;
      $("budget-usage-editor").hidden = false;
      $("budget-usage-editor").scrollIntoView({
        behavior: "smooth",
        block: "start",
      });
      return;
    }
    action(async () => {
      const root = selected;
      button.disabled = true;
      try {
        if (button.dataset.go) return await navigate(button.dataset.go);
        if (button.dataset.budgetRecovery)
          return await openRecovery(button.dataset.budgetRecovery);
        if (button.dataset.budgetPlan)
          return await openPlan(button.dataset.budgetPlan);
        if (button.dataset.budgetSchedule) {
          await api(
            `plans/${button.dataset.budgetSchedule}/schedule-next`,
            "POST",
            { expected_version: Number(button.dataset.planVersion) },
          );
          notice("已安排原目标的下一轮，仍遵守调度与额度限制");
        } else if (button.dataset.budgetRun) {
          if (button.dataset.scheduled === "held") {
            await api(`scheduler/${button.dataset.budgetRun}/resume`, "POST");
            notice("已接回原轮次，等待调度执行");
          } else if (button.dataset.scheduled)
            return await navigate("scheduler");
          else {
            const result = await api(
              `activities/${button.dataset.budgetRun}/run`,
              "POST",
            );
            notice(
              result.reason ||
                `原轮次：${states[result.status] || result.status}`,
            );
          }
        } else return;
        if (selected === root) await refreshRoot();
      } finally {
        button.disabled = false;
      }
    });
  });
  $("budget-change-form").addEventListener("submit", (event) => {
    event.preventDefault();
    if (busy || !editing) return;
    const edit = editing;
    action(async () => {
      busy = true;
      $("budget-change-save").disabled = true;
      try {
        const body = {
          expected_revision: edit.revision,
          request_id: edit.requestId,
          amounts: amounts(),
          reason: $("budget-change-reason").value,
        };
        if (!Object.values(body.amounts).some((x) => x > 0))
          throw new Error("至少填写一个非零额度");
        let path = `root-budgets/${edit.root}/grants`;
        if (edit.grant) path += `/${edit.grant.id}/reclaim`;
        else {
          body.basis_activity_id = $("budget-basis").value;
          body.plan_id = $("budget-plan").value || null;
          if (body.amounts.plan_runs && !body.plan_id)
            throw new Error("追加轮数需要选择明确目标");
        }
        await api(path, "POST", body);
        closeForms();
        if (selected === edit.root) await refreshRoot();
        notice("额度记录已保存，原用量与已确认结果保留");
      } finally {
        busy = false;
        $("budget-change-save").disabled = false;
      }
    });
  });
  $("budget-usage-form").addEventListener("submit", (event) => {
    event.preventDefault();
    if (busy || !usageCall) return;
    const call = usageCall;
    action(async () => {
      busy = true;
      $("budget-usage-save").disabled = true;
      try {
        await api(`model-calls/${call.id}/usage`, "POST", {
          request_id: call.requestId,
          usage: {
            input_tokens: Number($("budget-usage-input").value),
            output_tokens: Number($("budget-usage-output").value),
            cached_input_tokens: Number($("budget-usage-cached").value),
          },
          reason: $("budget-usage-reason").value,
        });
        closeForms();
        if (selected === call.root) await refreshRoot();
        notice("已按原价格核对用量，执行结果没有重跑");
      } finally {
        busy = false;
        $("budget-usage-save").disabled = false;
      }
    });
  });
  $("budget-policy-form").addEventListener("submit", (event) => {
    event.preventDefault();
    if (busy || !policy) return;
    action(async () => {
      busy = true;
      $("budget-policy-save").disabled = true;
      try {
        const updated = await api("config/renewal", "PUT", {
          expected_revision: policy.revision,
          content: JSON.parse($("budget-policy-json").value),
        });
        policy = updated;
        $("budget-policy-version").textContent = `规则版本 ${updated.revision}`;
        $("budget-policy-json").value = JSON.stringify(
          updated.content,
          null,
          2,
        );
        notice("续期规则已保存，不改写已批准的额度");
      } finally {
        busy = false;
        $("budget-policy-save").disabled = false;
      }
    });
  });
  return { load };
}
