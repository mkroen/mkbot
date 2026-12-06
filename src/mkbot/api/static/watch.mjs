import { api, fetchBlobUrl, h } from "./api.mjs";

const CATEGORIES = [
  { id: "all", label: "全部" },
  { id: "browse", label: "🌐 浏览" },
  { id: "journal", label: "📓 手记" },
  { id: "chat", label: "💬 对话" },
  { id: "memory", label: "🧠 记忆" },
  { id: "activity", label: "⚡ 动态" },
];

const STATE_LABELS = {
  running: "正在活动",
  idle: "清醒空闲",
  sleeping: "睡眠中",
  paused: "已关闭（面板在线）",
};

function fmtClock(iso) {
  if (!iso) return "";
  try {
    return new Date(iso).toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    });
  } catch {
    return String(iso);
  }
}

function fmtShortTime(iso) {
  if (!iso) return "";
  try {
    return new Date(iso).toLocaleTimeString("zh-CN", {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    });
  } catch {
    return String(iso);
  }
}

function safeHttpUrl(url) {
  if (typeof url !== "string") return null;
  return url.startsWith("http://") || url.startsWith("https://") ? url : null;
}

export function mountWatchView(container, { standalone = false } = {}) {
  const root = h("div", { class: standalone ? "watch-page watch-standalone" : "page watch-page" });
  container.replaceChildren(root);

  let category = "all";
  let autoRefresh = true;
  let timer = null;
  let destroyed = false;
  let inflight = false;
  let selectedPageId = null;
  let lastSnapshot = null;
  let lastPreviewKey = "";
  let currentBlobUrl = null;

  function revokePreview() {
    if (currentBlobUrl) {
      URL.revokeObjectURL(currentBlobUrl);
      currentBlobUrl = null;
    }
  }

  // Persistent DOM sections so screenshot img never flickers unnecessarily
  const heroTitle = h("h2", { class: "watch-title" }, "实时状态");
  const liveBadge = h("span", { class: "watch-pill idle" }, h("span", { class: "pulse-dot" }), h("span", {}, "连接中…"));
  const summaryLine = h("div", { class: "watch-summary" }, "正在拉取实时状态…");
  const metricsRow = h("div", { class: "watch-metrics" });
  const updatedLabel = h("span", { class: "small-muted" }, "");

  const autoBtn = h("button", {
    type: "button",
    class: "btn btn-sm btn-primary",
    onClick: () => {
      autoRefresh = !autoRefresh;
      autoBtn.textContent = autoRefresh ? "自动刷新：开 (3s)" : "自动刷新：关";
      autoBtn.className = autoRefresh ? "btn btn-sm btn-primary" : "btn btn-sm";
      resetTimer();
    },
  }, "自动刷新：开 (3s)");

  const refreshBtn = h("button", {
    type: "button",
    class: "btn btn-sm",
    onClick: () => poll(true),
  }, "立即刷新");

  const modeBadge = h("span", { class: "tag tag-success" }, "只读围观 · 不干预");

  const headerActions = h("div", { class: "row watch-actions" }, modeBadge, updatedLabel, autoBtn, refreshBtn);
  if (!standalone) {
    headerActions.appendChild(
      h("a", { href: "/watch", target: "_blank", rel: "noopener noreferrer", class: "btn btn-sm btn-ghost" }, "独立只读页 ↗")
    );
  }

  const heroCard = h(
    "section",
    { class: "card watch-hero" },
    h(
      "div",
      { class: "watch-hero-top" },
      h("div", { class: "watch-hero-id" }, heroTitle, liveBadge),
      headerActions
    ),
    summaryLine,
    metricsRow
  );

  // Left: Browser live mirror (read-only)
  const browserUrlBar = h("div", { class: "watch-url-bar" }, "暂未打开网页");
  const browserShot = h("img", { class: "watch-browser-img hidden", alt: "角色浏览器只读实时画面" });
  const browserPlaceholder = h(
    "div",
    { class: "watch-browser-empty" },
    "等待角色打开网页，开启后将自动显示只读实时画面（不抢占控制权）"
  );
  const browserCaption = h("div", { class: "small-muted watch-browser-caption" }, "");
  const excerptHeader = h("div", { class: "watch-subhead" });
  const excerptBox = h("pre", { class: "watch-excerpt" }, "暂无网页正文记录");
  const pagesList = h("div", { class: "watch-pages-list" });

  const browserCard = h(
    "section",
    { class: "card watch-browser-card" },
    h(
      "div",
      { class: "card-title" },
      h("span", {}, "📺 正在浏览的内容（只读画面）"),
      h("span", { class: "tag" }, "纯查看 · 零干扰")
    ),
    browserUrlBar,
    h("div", { class: "watch-viewport" }, browserShot, browserPlaceholder),
    browserCaption,
    excerptHeader,
    excerptBox,
    h("div", { class: "watch-subhead" }, h("span", {}, "最近逛过的页面（点击可只读查看正文）")),
    pagesList
  );

  // Right: Unified live timeline
  const filterRow = h("div", { class: "watch-filters" });
  const timelineList = h("div", { class: "watch-timeline" });

  function renderFilters() {
    filterRow.replaceChildren(
      ...CATEGORIES.map((c) =>
        h(
          "button",
          {
            type: "button",
            class: c.id === category ? "btn btn-sm btn-primary" : "btn btn-sm",
            onClick: () => {
              if (category === c.id) return;
              category = c.id;
              renderFilters();
              poll(false);
            },
          },
          c.label
        )
      )
    );
  }
  renderFilters();

  const timelineCard = h(
    "section",
    { class: "card watch-timeline-card" },
    h(
      "div",
      { class: "card-title" },
      h("span", {}, "🕒 实时时间线"),
      filterRow
    ),
    timelineList
  );

  root.replaceChildren(heroCard, h("div", { class: "watch-grid" }, browserCard, timelineCard));

  function renderExcerpt(snap) {
    const pages = snap.browser.recent_pages || [];
    const chosen = selectedPageId ? pages.find((p) => p.id === selectedPageId) : null;
    if (chosen) {
      excerptHeader.replaceChildren(
        h("span", {}, `历史页面正文 · ${chosen.title}`),
        h(
          "button",
          {
            type: "button",
            class: "btn btn-sm btn-ghost",
            onClick: () => {
              selectedPageId = null;
              if (lastSnapshot) renderExcerpt(lastSnapshot);
              if (lastSnapshot) renderRecentPages(lastSnapshot);
            },
          },
          "回到当前页面"
        )
      );
      excerptBox.textContent = chosen.excerpt || "（该次页面未提取到纯文本内容）";
    } else {
      const title = snap.browser.title || snap.browser.host || "当前页面";
      excerptHeader.replaceChildren(h("span", {}, `当前阅读正文摘录 · ${title}`));
      excerptBox.textContent = snap.browser.excerpt || "（角色尚未抓取网页正文，稍等下一次冲浪即可看到）";
    }
  }

  function renderRecentPages(snap) {
    const pages = snap.browser.recent_pages || [];
    if (!pages.length) {
      pagesList.replaceChildren(h("div", { class: "small-muted" }, "还没有浏览记录"));
      return;
    }
    pagesList.replaceChildren(
      ...pages.map((p) => {
        const active = selectedPageId === p.id;
        const safeUrl = safeHttpUrl(p.url);
        return h(
          "div",
          {
            class: active ? "watch-page-row active" : "watch-page-row",
            onClick: () => {
              selectedPageId = active ? null : p.id;
              renderExcerpt(snap);
              renderRecentPages(snap);
            },
          },
          h("span", { class: "watch-page-time" }, fmtShortTime(p.timestamp)),
          h("span", { class: "watch-page-host" }, p.host || ""),
          h("span", { class: "watch-page-title" }, p.title || p.url),
          safeUrl
            ? h(
                "a",
                {
                  href: safeUrl,
                  target: "_blank",
                  rel: "noopener noreferrer",
                  class: "watch-ext-link",
                  onClick: (ev) => ev.stopPropagation(),
                },
                "原网页 ↗"
              )
            : null
        );
      })
    );
  }

  async function refreshPreviewImage(snap, force = false) {
    const b = snap.browser;
    if (!b.has_preview) {
      browserShot.classList.add("hidden");
      browserPlaceholder.classList.remove("hidden");
      browserCaption.textContent = b.url
        ? `最近浏览：${b.title || b.url}（下次加载/翻页后将自动刷新截图）`
        : "角色打开浏览器后，这里会实时同步当前页面截图";
      return;
    }
    const key = `${b.url || ""}|${b.preview_updated_at || ""}|${snap.activity.state === "running" ? Math.floor(Date.now() / 4000) : "static"}`;
    if (!force && key === lastPreviewKey && !browserShot.classList.contains("hidden")) return;
    try {
      const url = await fetchBlobUrl(`/api/browser/preview?live=true&t=${Date.now()}`, { cacheKey: null });
      if (destroyed) {
        URL.revokeObjectURL(url);
        return;
      }
      revokePreview();
      currentBlobUrl = url;
      browserShot.src = url;
      browserShot.classList.remove("hidden");
      browserPlaceholder.classList.add("hidden");
      lastPreviewKey = key;
      browserCaption.textContent = `只读视口镜像 · 更新于 ${fmtClock(b.preview_updated_at || snap.as_of)}`;
    } catch {
      if (browserShot.classList.contains("hidden")) {
        browserPlaceholder.classList.remove("hidden");
      }
    }
  }

  function renderSnapshot(snap) {
    lastSnapshot = snap;
    const ch = snap.character;
    const act = snap.activity;
    const br = snap.browser;
    const st = snap.stats;

    heroTitle.textContent = `${ch.name} · 实时状态`;
    liveBadge.className = `watch-pill ${act.state}`;
    liveBadge.replaceChildren(
      h("span", { class: "pulse-dot" }),
      h("span", {}, STATE_LABELS[act.state] || act.state)
    );
    summaryLine.textContent = act.summary;
    updatedLabel.textContent = `更新于 ${fmtShortTime(snap.as_of)}`;

    const metricNodes = [
      h("span", { class: "watch-chip" }, `精力 ${Math.round(ch.energy)}%`),
      h("span", { class: "watch-chip" }, `社交负荷 ${Math.round(ch.social_load)}%`),
      act.next_idle_at
        ? h("span", { class: "watch-chip" }, `下次自主活动 ${fmtShortTime(act.next_idle_at)}`)
        : null,
      h("span", { class: "watch-chip" }, `浏览 ${st.pages_browsed} 页`),
      h("span", { class: "watch-chip" }, `手记 ${st.journals} 篇`),
      h("span", { class: "watch-chip" }, `记忆 ${st.memories} 条`),
      st.cache_hit_pct !== null && st.cache_hit_pct !== undefined
        ? h("span", { class: "watch-chip" }, `KV 缓存 ${st.cache_hit_pct}%`)
        : null,
    ];
    for (const c of act.channels || []) {
      const ok = c.state === "connected" || c.state === "ready";
      metricNodes.push(
        h("span", { class: ok ? "watch-chip ok" : "watch-chip" }, `${c.title}：${ok ? "已连接" : c.state}`)
      );
    }
    metricsRow.replaceChildren(...metricNodes.filter(Boolean));

    // URL bar
    const safeUrl = safeHttpUrl(br.url);
    if (safeUrl) {
      browserUrlBar.replaceChildren(
        h("span", { class: br.page_state === "ready" ? "watch-dot ok" : "watch-dot" }),
        h("span", { class: "watch-url-title" }, br.title || br.host),
        h(
          "a",
          { href: safeUrl, target: "_blank", rel: "noopener noreferrer", class: "watch-url-link" },
          safeUrl
        )
      );
    } else {
      browserUrlBar.textContent = "角色当前尚未打开网页";
    }

    renderExcerpt(snap);
    renderRecentPages(snap);

    // Timeline
    const items = snap.timeline || [];
    if (!items.length) {
      timelineList.replaceChildren(h("div", { class: "small-muted" }, "该分类下暂无记录"));
    } else {
      timelineList.replaceChildren(
        ...items.map((item) => {
          const link = safeHttpUrl(item.url);
          const isFailed = item.status && item.status !== "succeeded" && item.status !== "sent";
          return h(
            "article",
            { class: `tl-item tl-${item.category}` },
            h("div", { class: "tl-rail" }, h("span", { class: "tl-icon" }, item.icon || "•")),
            h(
              "div",
              { class: "tl-body" },
              h(
                "div",
                { class: "tl-head" },
                h("strong", { class: "tl-title" }, item.title),
                isFailed ? h("span", { class: "tag tag-warn" }, item.status) : null,
                h("span", { class: "tl-time" }, fmtClock(item.timestamp))
              ),
              link
                ? h(
                    "a",
                    { href: link, target: "_blank", rel: "noopener noreferrer", class: "tl-url" },
                    link
                  )
                : null,
              item.detail ? h("div", { class: "tl-detail" }, item.detail) : null
            )
          );
        })
      );
    }
  }

  async function poll(forcePreview = false) {
    if (destroyed || inflight) return;
    inflight = true;
    try {
      const snap = await api(`/api/live?limit=80&category=${encodeURIComponent(category)}`);
      if (destroyed) return;
      renderSnapshot(snap);
      await refreshPreviewImage(snap, forcePreview);
    } catch (err) {
      if (!destroyed && !lastSnapshot) {
        summaryLine.textContent = `拉取实时状态失败：${err.message || err}`;
      }
    } finally {
      inflight = false;
    }
  }

  function resetTimer() {
    if (timer) {
      clearInterval(timer);
      timer = null;
    }
    if (autoRefresh && !destroyed) {
      timer = setInterval(() => poll(false), 3000);
    }
  }

  poll(true);
  resetTimer();

  return () => {
    destroyed = true;
    if (timer) clearInterval(timer);
    revokePreview();
  };
}
