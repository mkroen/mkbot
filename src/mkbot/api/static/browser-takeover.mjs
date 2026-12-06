import { api, fetchBlobUrl, h, toast } from "./api.mjs";

const QUICK_SITES = [
  { label: "B站", url: "https://www.bilibili.com/" },
  { label: "豆瓣", url: "https://www.douban.com/" },
  { label: "知乎", url: "https://www.zhihu.com/" },
  { label: "IT之家", url: "https://www.ithome.com/" },
];

export function mountBrowserTakeoverView(container) {
  const page = h("div", { class: "page takeover-page" });
  container.replaceChildren(page);

  let destroyed = false;
  let browserState = null;
  let busy = false;
  let pollTimer = null;
  let currentBlobUrl = null;
  let wheelTimer = null;
  let wheelDeltaY = 0;
  let wheelX = 640;
  let wheelY = 400;

  function revokeShot() {
    if (currentBlobUrl) {
      URL.revokeObjectURL(currentBlobUrl);
      currentBlobUrl = null;
    }
  }

  function isTakeover() {
    return browserState && browserState.owner === "operator";
  }

  // Header & control state banner
  const statusBadge = h("span", { class: "tag" }, "加载中…");
  const actionHint = h("span", { class: "small-muted" }, "");
  const takeoverBtn = h("button", { type: "button", class: "btn btn-primary" }, "🖐️ 人工接管");
  const closeBtn = h("button", { type: "button", class: "btn btn-danger btn-sm hidden" }, "关闭浏览器");
  const refreshFrameBtn = h("button", { type: "button", class: "btn btn-sm" }, "刷新画面");

  const banner = h(
    "div",
    { class: "takeover-banner" },
    h("div", { class: "takeover-banner-left" }, statusBadge, actionHint),
    h("div", { class: "row" }, refreshFrameBtn, closeBtn, takeoverBtn)
  );

  // Chrome toolbar
  const backBtn = h("button", { type: "button", class: "btn btn-sm", disabled: true }, "← 后退");
  const fwdBtn = h("button", { type: "button", class: "btn btn-sm", disabled: true }, "→ 前进");
  const reloadBtn = h("button", { type: "button", class: "btn btn-sm", disabled: true }, "↻ 刷新");
  const urlInput = h("input", {
    type: "url",
    class: "takeover-url-input",
    placeholder: "输入网址（如 https://www.bilibili.com/）按回车或点前往",
  });
  const goBtn = h("button", { type: "button", class: "btn btn-primary btn-sm" }, "前往");
  const quickRow = h(
    "div",
    { class: "row takeover-quick-row" },
    h("span", { class: "small-muted" }, "快捷打开："),
    ...QUICK_SITES.map((site) =>
      h(
        "button",
        {
          type: "button",
          class: "btn btn-sm btn-ghost",
          onClick: () => navigateTo(site.url),
        },
        site.label
      )
    )
  );

  const chromeBar = h(
    "div",
    { class: "takeover-chrome" },
    h("div", { class: "takeover-nav-row" }, backBtn, fwdBtn, reloadBtn, urlInput, goBtn),
    quickRow
  );

  // Interactive viewport
  const shotImg = h("img", {
    class: "takeover-img hidden",
    alt: "浏览器实时交互画面",
    draggable: "false",
  });
  const emptyBox = h(
    "div",
    { class: "takeover-empty" },
    "浏览器尚未打开。点击上方「人工接管」或输入网址「前往」即可打开并直接操作。"
  );
  const viewport = h("div", { class: "takeover-viewport" }, shotImg, emptyBox);

  // Keyboard & scroll controls (visible during takeover)
  const textInput = h("input", {
    type: "text",
    class: "takeover-text-input",
    placeholder: "先点击画面中的网页输入框，再在此输入文字发送…",
  });
  const sendTextBtn = h("button", { type: "button", class: "btn btn-sm btn-primary" }, "输入文字");
  const sendEnterBtn = h("button", { type: "button", class: "btn btn-sm" }, "输入并回车");

  const keyButtons = [
    { label: "回车", action: "key", key: "Enter" },
    { label: "退格", action: "key", key: "Backspace" },
    { label: "Esc", action: "key", key: "Escape" },
    { label: "全选", action: "key", key: "Control+a" },
    { label: "↑ 上滚", action: "wheel", delta_y: -520 },
    { label: "↓ 下滚", action: "wheel", delta_y: 520 },
  ].map((item) =>
    h(
      "button",
      {
        type: "button",
        class: "btn btn-sm",
        onClick: () => {
          if (item.action === "key") sendInteract({ action: "key", key: item.key }, `按键 ${item.label}`);
          else sendInteract({ action: "wheel", delta_y: item.delta_y }, item.label);
        },
      },
      item.label
    )
  );

  const inputBar = h(
    "div",
    { class: "takeover-input-bar hidden" },
    h("div", { class: "takeover-text-row" }, textInput, sendTextBtn, sendEnterBtn),
    h("div", { class: "row takeover-key-row" }, ...keyButtons)
  );

  const tipBox = h(
    "div",
    { class: "small-muted takeover-tip" },
    "提示：点击「人工接管」后可直接在下方画面中鼠标点击、滚轮滚动、打字或手机扫码登录（推荐专用小号）；登录态 Cookie 会持久保留，操作完请记得点「交回千夜子」。"
  );

  page.replaceChildren(
    h("div", { class: "page-header" }, h("h2", {}, "🌐 浏览器人工接管")),
    h("section", { class: "card takeover-card" }, banner, chromeBar, viewport, inputBar, tipBox)
  );

  function updateControls() {
    const taking = isTakeover();
    const hasUrl = Boolean(browserState && browserState.url);
    banner.className = taking ? "takeover-banner active" : "takeover-banner";
    viewport.className = taking ? "takeover-viewport interactive" : "takeover-viewport";

    if (!browserState) {
      statusBadge.textContent = "加载中…";
      statusBadge.className = "tag";
    } else if (taking) {
      statusBadge.textContent = `🖐️ 人工接管中 · ${browserState.state}`;
      statusBadge.className = "tag tag-warn";
      takeoverBtn.textContent = "✅ 操作完成，交回千夜子";
      takeoverBtn.className = "btn btn-success";
    } else {
      statusBadge.textContent = `🤖 ${browserState.owner ? "角色使用中" : "空闲"} · ${browserState.state}`;
      statusBadge.className = "tag tag-primary";
      takeoverBtn.textContent = "🖐️ 人工接管";
      takeoverBtn.className = "btn btn-primary";
    }

    closeBtn.classList.toggle("hidden", !hasUrl);
    inputBar.classList.toggle("hidden", !taking || !hasUrl);
    backBtn.disabled = !taking || !hasUrl || busy;
    fwdBtn.disabled = !taking || !hasUrl || busy;
    reloadBtn.disabled = !taking || !hasUrl || busy;
    goBtn.disabled = busy;
    takeoverBtn.disabled = busy;
    closeBtn.disabled = busy;

    if (browserState?.url && document.activeElement !== urlInput) {
      urlInput.value = browserState.url;
    }
  }

  async function refreshScreenshot() {
    if (destroyed) return;
    if (!browserState || !browserState.url || browserState.state === "closed") {
      shotImg.classList.add("hidden");
      emptyBox.classList.remove("hidden");
      return;
    }
    try {
      const url = await fetchBlobUrl(`/api/browser/preview?live=true&t=${Date.now()}`, { cacheKey: null });
      if (destroyed) {
        URL.revokeObjectURL(url);
        return;
      }
      revokeShot();
      currentBlobUrl = url;
      shotImg.src = url;
      shotImg.classList.remove("hidden");
      emptyBox.classList.add("hidden");
    } catch {
      if (shotImg.classList.contains("hidden")) {
        emptyBox.textContent = "画面准备中… 如刚重启服务，点「人工接管」或「前往」即可加载网页。";
        emptyBox.classList.remove("hidden");
      }
    }
  }

  async function refreshStatus(withShot = true) {
    if (destroyed) return;
    try {
      browserState = await api("/api/browser");
      updateControls();
      if (withShot) await refreshScreenshot();
    } catch (err) {
      if (!destroyed) actionHint.textContent = err.message || "获取浏览器状态失败";
    }
    resetPollTimer();
  }

  function resetPollTimer() {
    if (pollTimer) clearInterval(pollTimer);
    if (destroyed) return;
    const interval = isTakeover() ? 1500 : 4000;
    pollTimer = setInterval(() => {
      if (!busy && !destroyed) refreshStatus(true);
    }, interval);
  }

  async function navigateTo(rawUrl) {
    const target = (rawUrl || "").trim();
    if (!target) {
      toast("请输入有效网址", true);
      return;
    }
    if (busy) return;
    busy = true;
    actionHint.textContent = `正在打开 ${target}…`;
    updateControls();
    try {
      await api("/api/browser/navigate", { method: "POST", body: { url: target } });
      urlInput.value = target;
      toast("已打开并进入人工接管");
      actionHint.textContent = "已加载页面，可直接点击画面交互";
      await refreshStatus(true);
    } catch (err) {
      toast(err.message || "打开网页失败", true);
      actionHint.textContent = err.message || "打开失败";
    } finally {
      busy = false;
      updateControls();
    }
  }

  async function sendInteract(payload, label = "") {
    if (!isTakeover()) {
      toast("请先点击「人工接管」", true);
      return;
    }
    if (busy) return;
    busy = true;
    actionHint.textContent = label ? `执行：${label}…` : "执行交互中…";
    updateControls();
    try {
      const res = await api("/api/browser/interact", { method: "POST", body: payload });
      if (res.url && document.activeElement !== urlInput) urlInput.value = res.url;
      actionHint.textContent = label ? `已完成：${label}` : "交互完成";
      await refreshScreenshot();
    } catch (err) {
      toast(err.message || "交互失败", true);
      actionHint.textContent = err.message || "交互失败";
      await refreshStatus(false);
    } finally {
      busy = false;
      updateControls();
    }
  }

  takeoverBtn.addEventListener("click", async () => {
    if (busy) return;
    if (!browserState?.url) {
      await navigateTo(urlInput.value.trim() || "https://www.bilibili.com/");
      return;
    }
    busy = true;
    updateControls();
    try {
      const nextOwner = isTakeover() ? "free" : "operator";
      await api("/api/browser/control", {
        method: "POST",
        body: { expected_revision: browserState.revision, owner: nextOwner },
      });
      toast(nextOwner === "operator" ? "已进入人工接管，可直接点击画面操作" : "已交回千夜子使用");
      actionHint.textContent = nextOwner === "operator" ? "人工接管已就绪" : "已交回角色";
      await refreshStatus(true);
    } catch (err) {
      toast(err.message || "切换控制权失败", true);
      await refreshStatus(false);
    } finally {
      busy = false;
      updateControls();
    }
  });

  closeBtn.addEventListener("click", async () => {
    if (busy || !browserState) return;
    busy = true;
    updateControls();
    try {
      await api("/api/browser/close", {
        method: "POST",
        body: { expected_revision: browserState.revision },
      });
      toast("浏览器已关闭");
      actionHint.textContent = "浏览器已关闭";
      await refreshStatus(true);
    } catch (err) {
      toast(err.message || "关闭失败", true);
    } finally {
      busy = false;
      updateControls();
    }
  });

  refreshFrameBtn.addEventListener("click", () => refreshStatus(true));
  goBtn.addEventListener("click", () => navigateTo(urlInput.value));
  urlInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      navigateTo(urlInput.value);
    }
  });

  backBtn.addEventListener("click", () => sendInteract({ action: "back" }, "后退"));
  fwdBtn.addEventListener("click", () => sendInteract({ action: "forward" }, "前进"));
  reloadBtn.addEventListener("click", () => sendInteract({ action: "reload" }, "刷新页面"));

  function imageCoords(ev) {
    const rect = shotImg.getBoundingClientRect();
    if (!rect.width || !rect.height || !shotImg.naturalWidth || !shotImg.naturalHeight) return null;
    const x = Math.round(((ev.clientX - rect.left) / rect.width) * shotImg.naturalWidth);
    const y = Math.round(((ev.clientY - rect.top) / rect.height) * shotImg.naturalHeight);
    return {
      x: Math.max(0, Math.min(shotImg.naturalWidth, x)),
      y: Math.max(0, Math.min(shotImg.naturalHeight, y)),
    };
  }

  shotImg.addEventListener("click", (ev) => {
    if (!isTakeover()) {
      toast("请先点上方「人工接管」再点击画面");
      return;
    }
    const pt = imageCoords(ev);
    if (!pt) return;
    sendInteract({ action: "click", x: pt.x, y: pt.y, click_count: 1 }, `点击 (${pt.x}, ${pt.y})`);
  });

  shotImg.addEventListener("dblclick", (ev) => {
    if (!isTakeover()) return;
    const pt = imageCoords(ev);
    if (!pt) return;
    sendInteract({ action: "click", x: pt.x, y: pt.y, click_count: 2 }, `双击 (${pt.x}, ${pt.y})`);
  });

  shotImg.addEventListener(
    "wheel",
    (ev) => {
      if (!isTakeover()) return;
      ev.preventDefault();
      const pt = imageCoords(ev);
      if (pt) {
        wheelX = pt.x;
        wheelY = pt.y;
      }
      wheelDeltaY += ev.deltaY;
      if (wheelTimer) clearTimeout(wheelTimer);
      wheelTimer = setTimeout(() => {
        const dy = Math.max(-2400, Math.min(2400, Math.round(wheelDeltaY)));
        wheelDeltaY = 0;
        if (dy) sendInteract({ action: "wheel", x: wheelX, y: wheelY, delta_y: dy }, dy > 0 ? "向下滚动" : "向上滚动");
      }, 220);
    },
    { passive: false }
  );

  async function submitText(withEnter) {
    const val = textInput.value;
    if (!val && !withEnter) return;
    await sendInteract({ action: "type", text: val, submit: withEnter }, withEnter ? "输入并回车" : "输入文字");
    textInput.value = "";
  }

  sendTextBtn.addEventListener("click", () => submitText(false));
  sendEnterBtn.addEventListener("click", () => submitText(true));
  textInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      submitText(true);
    }
  });

  refreshStatus(true);

  return () => {
    destroyed = true;
    if (pollTimer) clearInterval(pollTimer);
    if (wheelTimer) clearTimeout(wheelTimer);
    revokeShot();
  };
}
