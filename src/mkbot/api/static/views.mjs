import { api, fetchBlobUrl, fmtTime, h, toast } from "./api.mjs";

const MODEL_PRESETS = {
  local_2080ti: {
    label: "本地 2×2080Ti (vLLM/Ollama · $0)",
    content: {
      providers: {
        local_qwen: {
          protocol: "openai_chat",
          base_url: "http://127.0.0.1:8000/v1",
          api_key_env: null,
          proxy_url: null,
          use_system_proxy: false,
        },
      },
      roles: {
        planner: [
          {
            provider: "local_qwen",
            model: "Qwen/Qwen2.5-32B-Instruct-AWQ",
            supports_images: false,
            stream: true,
            parameters: { temperature: 0.7, repetition_penalty: 1.05 },
          },
        ],
      },
      daily_limit_micro_usd: 10000000,
    },
  },
  google_gemini: {
    label: "Google Gemini API (支持代理)",
    content: {
      providers: {
        gemini: {
          protocol: "google_gemini",
          base_url: "https://generativelanguage.googleapis.com/v1beta",
          api_key_env: "GEMINI_API_KEY",
          proxy_url: "http://127.0.0.1:7890",
          use_system_proxy: false,
        },
      },
      roles: {
        planner: [
          {
            provider: "gemini",
            model: "gemini-2.5-flash",
            supports_images: true,
            supports_audio: true,
            stream: true,
            prices: { input_usd_per_million: "0.30", output_usd_per_million: "2.50" },
          },
        ],
      },
      daily_limit_micro_usd: 2000000,
    },
  },
  openai_proxy: {
    label: "OpenAI 兼容 API (支持代理)",
    content: {
      providers: {
        openai: {
          protocol: "openai_chat",
          base_url: "https://api.openai.com/v1",
          api_key_env: "OPENAI_API_KEY",
          proxy_url: "http://127.0.0.1:7890",
          use_system_proxy: false,
        },
      },
      roles: {
        planner: [
          {
            provider: "openai",
            model: "gpt-4o-mini",
            supports_images: true,
            stream: true,
            prices: { input_usd_per_million: "0.15", output_usd_per_million: "0.60" },
          },
        ],
      },
      daily_limit_micro_usd: 2000000,
    },
  },
};

export function mountLifeView(container) {
  const page = h("div", { class: "page" });
  container.replaceChildren(page);

  async function render() {
    try {
      const [body, journal, plans, browser] = await Promise.all([
        api("/api/character/body"),
        api("/api/journal?limit=20"),
        api("/api/plans"),
        api("/api/browser"),
      ]);
      const rt = body.runtime || {};
      const state = body.state || {};
      const energy = Math.round(state.energy ?? 100);
      const load = Math.round(state.social_load ?? 0);

      const urlInput = h("input", { type: "url", value: browser.url || "", placeholder: "https://example.com" });
      const shotImg = h("img", { class: "browser-shot hidden", alt: "浏览器实时画面（只读）" });
      if (browser.state === "ready" && browser.url) {
        fetchBlobUrl(`/api/browser/preview?t=${Date.now()}`, { cacheKey: null })
          .then((u) => { shotImg.src = u; shotImg.classList.remove("hidden"); })
          .catch(() => {});
      }

      const jTitle = h("input", { type: "text", placeholder: "标题，例如：今晚想查天文资料" });
      const jKind = h(
        "select",
        {},
        h("option", { value: "wakeup_note" }, "醒后便签 (wakeup_note)"),
        h("option", { value: "thread" }, "待续线索 (thread)"),
        h("option", { value: "diary" }, "随笔日记 (diary)"),
        h("option", { value: "thought" }, "零散想法 (thought)")
      );
      const jBody = h("textarea", { rows: 3, placeholder: "写给角色或记录此刻的想法…" });

      page.replaceChildren(
        h(
          "div",
          { class: "page-header" },
          h("h2", {}, "生活动态与自主状态"),
          h(
            "div",
            { class: "row" },
            h("button", { type: "button", class: "btn btn-sm", onClick: () => lifecycleAct("wake") }, "唤醒"),
            h("button", { type: "button", class: "btn btn-sm", onClick: () => lifecycleAct(rt.paused ? "resume" : "pause") }, rt.paused ? "恢复运行" : "暂停全部活动"),
            h("button", { type: "button", class: "btn btn-sm", onClick: render }, "刷新")
          )
        ),
        h(
          "div",
          { class: "grid-2" },
          h(
            "div",
            { class: "card" },
            h("div", { class: "card-title" }, h("span", {}, "昼夜节律与精力"), h("span", { class: "tag tag-primary" }, rt.paused ? "已暂停" : (rt.phase || "awake"))),
            h("div", { class: "small-muted" }, `精力 ${energy}% · 社交负荷 ${load}%`),
            meter(energy),
            meter(load),
            rt.wake_at ? h("div", { class: "small-muted" }, `计划唤醒：${fmtTime(rt.wake_at)}`) : null,
            h(
              "div",
              { class: "row" },
              h("button", {
                type: "button",
                class: "btn btn-sm",
                onClick: async () => {
                  const wake = new Date(Date.now() + 8 * 3600 * 1000).toISOString();
                  await api("/api/lifecycle/sleep", {
                    method: "POST",
                    body: { earliest_wake_at: wake, latest_wake_at: wake, reason: "手动进入夜间休息" },
                  });
                  toast("已请求进入睡眠");
                  render();
                },
              }, "睡 8 小时")
            )
          ),
          h(
            "div",
            { class: "card" },
            h(
              "div",
              { class: "card-title" },
              h("span", {}, "实时浏览器工作区"),
              h(
                "div",
                { class: "row" },
                h("span", { class: "tag" }, `${browser.state} · 控制方：${browser.owner || "空闲"}`),
                h("a", { href: "#browser", class: "btn btn-sm btn-primary" }, "交互式接管 →")
              )
            ),
            h(
              "div",
              { class: "row" },
              h("div", { class: "row" }, urlInput),
              h("button", {
                type: "button",
                class: "btn btn-primary btn-sm",
                onClick: async () => {
                  if (!urlInput.value.trim()) return;
                  try {
                    await api("/api/browser/navigate", { method: "POST", body: { url: urlInput.value.trim() } });
                    toast("已跳转网页");
                    render();
                  } catch (err) { toast(err.message, true); }
                },
              }, "前往"),
              h("button", {
                type: "button",
                class: "btn btn-sm",
                onClick: async () => {
                  try {
                    const nextOwner = browser.owner === "operator" ? "free" : "operator";
                    await api("/api/browser/control", {
                      method: "POST",
                      body: { expected_revision: browser.revision, owner: nextOwner },
                    });
                    toast(nextOwner === "operator" ? "已人工接管浏览器" : "已交回角色使用");
                    render();
                  } catch (err) { toast(err.message, true); }
                },
              }, browser.owner === "operator" ? "交回角色" : "人工接管"),
              browser.url
                ? h("button", {
                    type: "button",
                    class: "btn btn-danger btn-sm",
                    onClick: async () => {
                      await api("/api/browser/close", { method: "POST", body: { expected_revision: browser.revision } });
                      toast("浏览器已关闭");
                      render();
                    },
                  }, "关闭")
                : null
            ),
            shotImg
          )
        ),
        h(
          "div",
          { class: "grid-2" },
          h(
            "div",
            { class: "card" },
            h("div", { class: "card-title" }, h("span", {}, "角色手记与醒后便签"), h("span", { class: "small-muted" }, `${journal.length} 条`)),
            h("div", { class: "row" }, jKind, jTitle),
            jBody,
            h("button", {
              type: "button",
              class: "btn btn-primary btn-sm",
              onClick: async () => {
                if (!jTitle.value.trim() || !jBody.value.trim()) return;
                try {
                  await api("/api/journal", {
                    method: "POST",
                    body: { kind: jKind.value, title: jTitle.value.trim(), content: jBody.value.trim() },
                  });
                  toast("已写入手记");
                  render();
                } catch (err) { toast(err.message, true); }
              },
            }, "写一条手记"),
            h(
              "div",
              { class: "list-stack" },
              ...(journal.length
                ? journal.map((item) =>
                    h(
                      "div",
                      { class: "list-item" },
                      h(
                        "div",
                        { class: "row-between" },
                        h("strong", {}, item.title),
                        h("div", { class: "row" },
                          h("span", { class: `tag ${item.status === "open" ? "tag-primary" : "tag-success"}` }, `${item.kind} · ${item.status}`),
                          item.status === "open"
                            ? h("button", {
                                type: "button",
                                class: "btn btn-sm",
                                onClick: async () => {
                                  await api(`/api/journal/${encodeURIComponent(item.id)}/resolve`, {
                                    method: "POST",
                                    body: { note_id: item.id, status: "done" },
                                  });
                                  render();
                                },
                              }, "完成")
                            : null,
                          h("button", {
                            type: "button",
                            class: "btn btn-danger btn-sm",
                            onClick: async () => {
                              await api(`/api/journal/${encodeURIComponent(item.id)}`, { method: "DELETE" });
                              render();
                            },
                          }, "删除")
                        )
                      ),
                      h("div", {}, item.content),
                      h("div", { class: "small-muted" }, fmtTime(item.updated_at))
                    )
                  )
                : [h("p", { class: "muted" }, "还没有手记。角色在独处或睡前也会自主写下想法和醒后便签。")])
            )
          ),
          h(
            "div",
            { class: "card" },
            h("div", { class: "card-title" }, h("span", {}, "自主计划与约定"), h("span", { class: "small-muted" }, `${plans.length} 项`)),
            h(
              "div",
              { class: "list-stack" },
              ...(plans.length
                ? plans.slice(0, 12).map((p) =>
                    h(
                      "div",
                      { class: "list-item" },
                      h("div", { class: "row-between" }, h("strong", {}, p.goal), h("span", { class: "tag" }, p.status)),
                      p.next_step ? h("div", { class: "small-muted" }, `下一步：${p.next_step}`) : null,
                      p.due_at ? h("div", { class: "small-muted" }, `计划时间：${fmtTime(p.due_at)}`) : null
                    )
                  )
                : [h("p", { class: "muted" }, "当前没有待进行的自主计划。")])
            )
          )
        )
      );
    } catch (err) {
      toast(err.message, true);
    }
  }

  async function lifecycleAct(action) {
    try {
      await api(`/api/lifecycle/${action}`, { method: "POST" });
      toast("状态已更新");
      render();
    } catch (err) {
      toast(err.message, true);
    }
  }

  render();
  return () => {};
}

function meter(pct) {
  const fill = h("div", { class: "meter-fill" });
  fill.style.width = `${Math.max(0, Math.min(100, pct))}%`;
  return h("div", { class: "meter-track" }, fill);
}

export function mountMemoryView(container) {
  const page = h("div", { class: "page" });
  container.replaceChildren(page);
  let statusFilter = "active";

  async function render() {
    try {
      const [memories, people] = await Promise.all([
        api(`/api/memory?limit=60&status=${encodeURIComponent(statusFilter)}`),
        api("/api/people"),
      ]);
      const mContent = h("input", { type: "text", placeholder: "例如：喜欢手冲浅烘咖啡" });
      const mKind = h(
        "select",
        {},
        h("option", { value: "preference" }, "长期偏好 (preference)"),
        h("option", { value: "fact" }, "事实 (fact)"),
        h("option", { value: "current_state" }, "近期状态 (current_state)")
      );
      const mScope = h("input", { type: "text", value: "@self", placeholder: "可见范围（@self 或会话 ID）" });

      page.replaceChildren(
        h(
          "div",
          { class: "page-header" },
          h("h2", {}, "记忆与人物关系"),
          h(
            "div",
            { class: "row" },
            ...["active", "expired", "forgotten"].map((st) =>
              h("button", {
                type: "button",
                class: `btn btn-sm ${statusFilter === st ? "btn-primary" : ""}`,
                onClick: () => { statusFilter = st; render(); },
              }, st === "active" ? "有效" : st === "expired" ? "已过期" : "已遗忘")
            )
          )
        ),
        h(
          "div",
          { class: "grid-2" },
          h(
            "div",
            { class: "card" },
            h("div", { class: "card-title" }, h("span", {}, "记忆库"), h("span", { class: "small-muted" }, `${memories.length} 条`)),
            h("div", { class: "row" }, mKind, mScope),
            h("div", { class: "row" }, mContent, h("button", {
              type: "button",
              class: "btn btn-primary btn-sm",
              onClick: async () => {
                if (!mContent.value.trim()) return;
                try {
                  await api("/api/memory", {
                    method: "POST",
                    body: {
                      kind: mKind.value,
                      subjects: ["self"],
                      content: mContent.value.trim(),
                      scope: [mScope.value.trim() || "@self"],
                      tier: mKind.value === "current_state" ? "recent" : "long",
                    },
                  });
                  toast("记忆已保存");
                  render();
                } catch (err) { toast(err.message, true); }
              },
            }, "添加记忆")),
            h(
              "div",
              { class: "list-stack" },
              ...(memories.length
                ? memories.map((m) =>
                    h(
                      "div",
                      { class: "list-item" },
                      h("div", { class: "row-between" },
                        h("div", { class: "row" },
                          h("span", { class: "tag tag-primary" }, m.kind),
                          h("span", { class: "tag" }, (m.use_scope || []).join(", "))
                        ),
                        m.status !== "forgotten"
                          ? h("button", {
                              type: "button",
                              class: "btn btn-danger btn-sm",
                              onClick: async () => {
                                await api(`/api/memory/${encodeURIComponent(m.id)}/forget`, {
                                  method: "POST",
                                  body: { expected_revision: m.revision },
                                });
                                toast("已遗忘并隔离来源");
                                render();
                              },
                            }, "遗忘")
                          : null
                      ),
                      h("div", {}, m.content),
                      h("div", { class: "small-muted" }, `修订 v${m.revision} · ${fmtTime(m.updated_at)}`)
                    )
                  )
                : [h("p", { class: "muted" }, "该分类下暂无记忆。")])
            )
          ),
          h(
            "div",
            { class: "card" },
            h("div", { class: "card-title" }, h("span", {}, "认识的人物"), h("span", { class: "small-muted" }, `${(people.items || []).length} 位`)),
            h(
              "div",
              { class: "list-stack" },
              ...((people.items || []).length
                ? people.items.map((p) =>
                    h(
                      "div",
                      { class: "list-item" },
                      h("div", { class: "row-between" },
                        h("strong", {}, p.label || p.subject_id),
                        h("span", { class: "tag" }, `熟悉 ${p.familiarity} · 信任 ${p.trust}`)
                      ),
                      h("div", { class: "small-muted" }, p.subject_id)
                    )
                  )
                : [h("p", { class: "muted" }, "还没有建立人物档案，聊天后会自动记录。")])
            )
          )
        )
      );
    } catch (err) {
      toast(err.message, true);
    }
  }

  render();
  return () => {};
}

export function mountChannelsView(container) {
  const page = h("div", { class: "page" });
  container.replaceChildren(page);

  async function render() {
    try {
      const [channels, routes] = await Promise.all([
        api("/api/channels"),
        api("/api/channels/conversations"),
      ]);
      const cards = [];
      for (const ch of channels) {
        let cfg = null;
        try { cfg = await api(`/api/config/${encodeURIComponent(ch.config_key)}`); } catch { /* ignore */ }
        const editor = h("textarea", { class: "code-area", value: JSON.stringify(cfg?.content || {}, null, 2) });
        cards.push(
          h(
            "div",
            { class: "card" },
            h("div", { class: "card-title" }, h("span", {}, ch.name), h("span", { class: "tag tag-success" }, `插件 · ${ch.id}`)),
            h("div", { class: "small-muted" }, `配置键：${ch.config_key}${ch.status_path ? ` · 状态接口：${ch.status_path}` : ""}`),
            editor,
            h("div", { class: "row" },
              h("button", {
                type: "button",
                class: "btn btn-primary btn-sm",
                onClick: async () => {
                  try {
                    const parsed = JSON.parse(editor.value);
                    await api(`/api/config/${encodeURIComponent(ch.config_key)}`, {
                      method: "PUT",
                      body: { expected_revision: cfg?.revision || 0, content: parsed },
                    });
                    toast(`${ch.name} 配置已保存`);
                    render();
                  } catch (err) { toast(err.message, true); }
                },
              }, "保存渠道配置")
            )
          )
        );
      }

      page.replaceChildren(
        h("div", { class: "page-header" }, h("h2", {}, "消息渠道插件"), h("button", { type: "button", class: "btn btn-sm", onClick: render }, "刷新")),
        ...(cards.length
          ? cards
          : [
              h(
                "div",
                { class: "card" },
                h("div", { class: "card-title" }, h("span", {}, "未安装外部消息渠道插件")),
                h("p", { class: "muted" }, "QQ（OneBot v11 / 腾讯官方 QQ 机器人）已完全拆分为独立插件，按需安装即可自动出现在此页面："),
                h("pre", { class: "pre-box" }, "# 安装 OneBot v11 (NapCat / Lagrange / LLOneBot)\nuv pip install -e contrib/channels/mkbot-channel-onebot\n\n# 安装腾讯官方 QQ 机器人\nuv pip install -e contrib/channels/mkbot-channel-tencent")
              ),
            ]),
        h(
          "div",
          { class: "card" },
          h("div", { class: "card-title" }, h("span", {}, "已接入会话路由"), h("span", { class: "small-muted" }, `${routes.length} 个`)),
          h(
            "div",
            { class: "list-stack" },
            ...(routes.length
              ? routes.slice(0, 20).map((r) =>
                  h("div", { class: "list-item" }, h("div", { class: "row-between" }, h("strong", {}, r.id), h("span", { class: "tag" }, `${r.channel} · ${r.kind}`)))
                )
              : [h("p", { class: "muted" }, "暂无活跃渠道路由。")])
          )
        )
      );
    } catch (err) {
      toast(err.message, true);
    }
  }

  render();
  return () => {};
}

export function mountPluginsView(container) {
  const page = h("div", { class: "page" });
  container.replaceChildren(page);

  async function render() {
    try {
      const [plugins, mcpServers, mcpCfg] = await Promise.all([
        api("/api/plugins"),
        api("/api/mcp/servers"),
        api("/api/config/mcp"),
      ]);
      const mcpEditor = h("textarea", { class: "code-area", value: JSON.stringify(mcpCfg.content, null, 2) });

      page.replaceChildren(
        h("div", { class: "page-header" }, h("h2", {}, "插件、技能与 MCP 生态"), h("button", { type: "button", class: "btn btn-sm", onClick: render }, "刷新")),
        h(
          "div",
          { class: "grid-2" },
          h(
            "div",
            { class: "card" },
            h("div", { class: "card-title" }, h("span", {}, "已注册插件与技能"), h("span", { class: "small-muted" }, `${plugins.length} 项`)),
            h("p", { class: "small-muted" }, "支持将 Python 插件放入 .data/plugins/*.py，或将 Markdown 技能卡放入 .data/skills/*.md。"),
            h(
              "div",
              { class: "list-stack" },
              ...plugins.map((p) =>
                h(
                  "div",
                  { class: "list-item" },
                  h(
                    "div",
                    { class: "row-between" },
                    h("div", { class: "row" }, h("strong", {}, p.name || p.id), h("span", { class: "tag" }, p.source)),
                    p.revision
                      ? h("button", {
                          type: "button",
                          class: `btn btn-sm ${p.enabled ? "" : "btn-primary"}`,
                          onClick: async () => {
                            try {
                              await api(`/api/plugins/${encodeURIComponent(p.id)}`, {
                                method: "PUT",
                                body: { enabled: !p.enabled, expected_revision: p.revision },
                              });
                              toast(`${p.id} 已${p.enabled ? "停用" : "启用"}`);
                              render();
                            } catch (err) { toast(err.message, true); }
                          },
                        }, p.enabled ? "停用" : "启用")
                      : null
                  ),
                  h("div", { class: "small-muted" }, p.description || p.reason || ""),
                  p.tools?.length ? h("div", { class: "small-muted" }, `工具：${p.tools.join(", ")}`) : null
                )
              )
            )
          ),
          h(
            "div",
            { class: "card" },
            h("div", { class: "card-title" }, h("span", {}, "MCP 外部工具服务器"), h("span", { class: "small-muted" }, `${mcpServers.length} 个`)),
            h(
              "div",
              { class: "list-stack" },
              ...(mcpServers.length
                ? mcpServers.map((s) =>
                    h(
                      "div",
                      { class: "list-item" },
                      h(
                        "div",
                        { class: "row-between" },
                        h("strong", {}, `${s.name} (${s.transport})`),
                        h("button", {
                          type: "button",
                          class: "btn btn-primary btn-sm",
                          onClick: async () => {
                            try {
                              const res = await api(`/api/mcp/servers/${encodeURIComponent(s.name)}/sync`, { method: "POST" });
                              toast(`已同步 ${res.tool_count} 个工具`);
                              render();
                            } catch (err) { toast(err.message, true); }
                          },
                        }, "同步工具")
                      ),
                      h("div", { class: "small-muted" }, s.synced ? `已挂载 ${s.tool_count} 个工具：${(s.tools || []).join(", ")}` : (s.last_error || "尚未同步"))
                    )
                  )
                : [h("p", { class: "muted" }, "在下方 JSON 中添加 stdio 或 http MCP 服务器，保存后点击「同步工具」。")])
            ),
            mcpEditor,
            h("button", {
              type: "button",
              class: "btn btn-primary btn-sm",
              onClick: async () => {
                try {
                  const parsed = JSON.parse(mcpEditor.value);
                  await api("/api/config/mcp", {
                    method: "PUT",
                    body: { expected_revision: mcpCfg.revision, content: parsed },
                  });
                  toast("MCP 配置已保存");
                  render();
                } catch (err) { toast(err.message, true); }
              },
            }, "保存 MCP 配置")
          )
        )
      );
    } catch (err) {
      toast(err.message, true);
    }
  }

  render();
  return () => {};
}

export function mountSettingsView(container) {
  const page = h("div", { class: "page" });
  container.replaceChildren(page);

  async function render() {
    try {
      const [persona, models, scheduler, browserCfg, calls, backupState] = await Promise.all([
        api("/api/config/persona"),
        api("/api/config/models"),
        api("/api/config/scheduler"),
        api("/api/config/browser"),
        api("/api/model-calls"),
        api("/api/backups"),
      ]);

      const pName = h("input", { type: "text", value: persona.content.name || "" });
      const extraPersonaKeys = Object.keys(persona.content || {}).filter(
        (k) => !["name", "identity", "style", "interests"].includes(k)
      );
      const pIdentity = h("textarea", {
        rows: 3,
        value: persona.content.identity || "",
        placeholder:
          !persona.content.identity && extraPersonaKeys.length
            ? persona.content.tagline
              ? `当前使用下方完整结构化人设（${extraPersonaKeys.length} 项扩展字段）：${persona.content.tagline}`
              : `当前使用下方完整结构化人设（${extraPersonaKeys.length} 项扩展字段）`
            : "输入角色身份与设定",
      });
      const pStyle = h("input", { type: "text", value: persona.content.style || "" });
      const pJson = h("textarea", { class: "code-area", value: JSON.stringify(persona.content, null, 2) });
      const mEditor = h("textarea", { class: "code-area", value: JSON.stringify(models.content, null, 2) });
      const sEnabled = h("input", { type: "checkbox", checked: Boolean(scheduler.content.enabled) });
      const sAuto = h("input", { type: "checkbox", checked: Boolean(scheduler.content.autonomous_enabled) });
      const bAutoNav = h("input", { type: "checkbox", checked: Boolean(browserCfg.content.allow_autonomous_navigation) });
      const bBlocked = h("input", { type: "text", value: (browserCfg.content.blocked_domains || []).join(", "), placeholder: "逗号分隔禁止域名" });

      page.replaceChildren(
        h("div", { class: "page-header" }, h("h2", {}, "设置、模型与备份"), h("button", { type: "button", class: "btn btn-sm", onClick: render }, "刷新")),
        h(
          "div",
          { class: "grid-2" },
          h(
            "div",
            { class: "card" },
            h("div", { class: "card-title" }, h("span", {}, "角色人格"), h("span", { class: "small-muted" }, `v${persona.revision}`)),
            h("label", { class: "field" }, h("span", {}, "角色名称"), pName),
            h("label", { class: "field" }, h("span", {}, "身份与设定"), pIdentity),
            h("label", { class: "field" }, h("span", {}, "说话风格"), pStyle),
            h("button", {
              type: "button",
              class: "btn btn-primary btn-sm",
              onClick: async () => {
                try {
                  const nextContent = { ...persona.content, name: pName.value.trim(), style: pStyle.value.trim() };
                  const idVal = pIdentity.value.trim();
                  if (idVal) nextContent.identity = idVal;
                  else delete nextContent.identity;
                  await api("/api/config/persona", {
                    method: "PUT",
                    body: { expected_revision: persona.revision, content: nextContent },
                  });
                  toast("角色人格已更新");
                  render();
                } catch (err) { toast(err.message, true); }
              },
            }, "保存基础字段"),
            h("label", { class: "field" }, h("span", {}, `完整人格配置 JSON（含世界观 / 外貌 / 关系等共 ${Object.keys(persona.content || {}).length} 项字段）`), pJson),
            h("button", {
              type: "button",
              class: "btn btn-sm",
              onClick: async () => {
                try {
                  const parsed = JSON.parse(pJson.value);
                  await api("/api/config/persona", {
                    method: "PUT",
                    body: { expected_revision: persona.revision, content: parsed },
                  });
                  toast("完整人格配置已保存");
                  render();
                } catch (err) { toast(err.message, true); }
              },
            }, "保存完整人格 JSON")
          ),
          h(
            "div",
            { class: "card" },
            h("div", { class: "card-title" }, h("span", {}, "调度与浏览器策略")),
            h("label", { class: "row" }, sEnabled, h("span", {}, "开启自动调度器（自动回复消息与推进计划）")),
            h("label", { class: "row" }, sAuto, h("span", {}, "开启空闲自主活动（独处时自己上网、写手记、探索兴趣）")),
            h("label", { class: "row" }, bAutoNav, h("span", {}, "允许角色自主打开新网址与搜索")),
            h("label", { class: "field" }, h("span", {}, "浏览器禁止域名"), bBlocked),
            h("button", {
              type: "button",
              class: "btn btn-primary btn-sm",
              onClick: async () => {
                try {
                  await api("/api/config/scheduler", {
                    method: "PUT",
                    body: {
                      expected_revision: scheduler.revision,
                      content: { ...scheduler.content, enabled: sEnabled.checked, autonomous_enabled: sAuto.checked },
                    },
                  });
                  await api("/api/config/browser", {
                    method: "PUT",
                    body: {
                      expected_revision: browserCfg.revision,
                      content: {
                        ...browserCfg.content,
                        allow_autonomous_navigation: bAutoNav.checked,
                        blocked_domains: bBlocked.value.split(",").map((s) => s.trim()).filter(Boolean),
                      },
                    },
                  });
                  toast("策略已保存");
                  render();
                } catch (err) { toast(err.message, true); }
              },
            }, "保存策略")
          )
        ),
        h(
          "div",
          { class: "card" },
          h("div", { class: "card-title" }, h("span", {}, "模型网关与代理配置"), h("span", { class: "small-muted" }, `v${models.revision}`)),
          h(
            "div",
            { class: "row" },
            ...Object.values(MODEL_PRESETS).map((preset) =>
              h("button", {
                type: "button",
                class: "btn btn-sm",
                onClick: () => {
                  mEditor.value = JSON.stringify({ ...models.content, ...preset.content }, null, 2);
                  toast(`已填入模板：${preset.label}（点击保存生效）`);
                },
              }, preset.label)
            )
          ),
          mEditor,
          h("div", { class: "row" },
            h("button", {
              type: "button",
              class: "btn btn-primary btn-sm",
              onClick: async () => {
                try {
                  const parsed = JSON.parse(mEditor.value);
                  await api("/api/config/models", {
                    method: "PUT",
                    body: { expected_revision: models.revision, content: parsed },
                  });
                  toast("模型配置已保存");
                  render();
                } catch (err) { toast(err.message, true); }
              },
            }, "保存模型配置")
          )
        ),
        h(
          "div",
          { class: "grid-2" },
          h(
            "div",
            { class: "card" },
            h("div", { class: "card-title" }, h("span", {}, "快照备份"), h("span", { class: "small-muted" }, `${(backupState.points || []).length} 个快照`)),
            h("div", { class: "small-muted" }, backupState.latest ? `最新快照：${backupState.latest.point.slice(0, 12)} · ${fmtTime(backupState.latest.saved_at)}` : "尚未创建快照"),
            h("div", { class: "row" },
              h("button", {
                type: "button",
                class: "btn btn-primary btn-sm",
                onClick: async () => {
                  try {
                    const res = await api("/api/backups", { method: "POST" });
                    toast(`快照创建成功：${res.point.slice(0, 12)}`);
                    render();
                  } catch (err) { toast(err.message, true); }
                },
              }, "一键创建快照"),
              backupState.latest
                ? h("button", {
                    type: "button",
                    class: "btn btn-sm",
                    onClick: async () => {
                      try {
                        await api("/api/backups/verify", {
                          method: "POST",
                          body: { point: backupState.latest.point },
                        });
                        toast("最新快照完整性校验通过");
                      } catch (err) { toast(err.message, true); }
                    },
                  }, "校验最新快照")
                : null
            )
          ),
          h(
            "div",
            { class: "card" },
            h("div", { class: "card-title" }, h("span", {}, "近期模型调用记录"), h("span", { class: "small-muted" }, `${calls.length} 次`)),
            h(
              "div",
              { class: "list-stack" },
              ...(calls.length
                ? calls.slice(0, 8).map((c) =>
                    h("div", { class: "list-item" },
                      h("div", { class: "row-between" }, h("strong", {}, `${c.provider} / ${c.model}`), h("span", { class: "tag" }, c.status)),
                      h("div", { class: "small-muted" }, `${c.operation} · ${fmtTime(c.created_at)}`)
                    )
                  )
                : [h("p", { class: "muted" }, "尚无模型调用记录。")])
            )
          )
        )
      );
    } catch (err) {
      toast(err.message, true);
    }
  }

  render();
  return () => {};
}
