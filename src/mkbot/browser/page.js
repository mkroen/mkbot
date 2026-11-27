(function (action, origin, observation, control, maxBytes, allowCrossOrigin, textInput, scrollDelta) {
  if (!allowCrossOrigin && origin && location.origin !== origin) {
    return {refused: "页面已离开绑定的网站"};
  }
  if (action === "capture") {
    const url = new URL(location.href);
    if (url.username || url.password || url.href.length > 4096)
      return {refused: "网页地址含有账号信息或超过保存长度"};
    const body = document.body;
    const text = body?.checkVisibility({visibilityProperty: true, opacityProperty: true})
      ? body.innerText.toWellFormed() : "";
    if (!text.trim()) return {refused: "当前页面没有可见正文"};
    if (text.length > maxBytes || new TextEncoder().encode(text).byteLength > maxBytes)
      return {refused: "当前页面超过 1 MiB，未保存此版本"};
    return {url: url.href, title: document.title.slice(0, 180).toWellFormed(), text};
  }
  if (action === "scroll") {
    window.scrollBy(0, Number(scrollDelta) || 0);
    return {
      scrolled: true,
      scroll_y: Math.round(window.scrollY || 0),
      scroll_height: Math.round(document.documentElement?.scrollHeight || 0),
    };
  }
  const label = element => (
    element.getAttribute("aria-label")
    || element.innerText
    || element.placeholder
    || element.value
    || element.getAttribute("title")
    || element.getAttribute("name")
    || ""
  ).trim().replace(/\s+/g, " ").slice(0, 160);

  function elementKind(element) {
    if (element instanceof HTMLInputElement) return `input:${element.type || "text"}`;
    if (element instanceof HTMLTextAreaElement) return "textarea";
    if (element instanceof HTMLSelectElement) return "select";
    if (element instanceof HTMLAnchorElement) return "link";
    return "button";
  }

  function available(element) {
    if (!element.isConnected || element.matches(":disabled, [aria-disabled=true]") ||
        element.closest("[inert]") || !element.checkVisibility({visibilityProperty: true, opacityProperty: true}))
      return false;
    if (element instanceof HTMLAnchorElement) {
      if (element.hasAttribute("download")) return false;
      if (!allowCrossOrigin) {
        return element.origin === origin && ["", "_self"].includes(element.target.toLowerCase());
      }
      return element.protocol === "http:" || element.protocol === "https:";
    }
    return element instanceof HTMLElement;
  }

  if (action === "observe") {
    const items = [];
    const selector = allowCrossOrigin
      ? "button, input:not([type=hidden]), textarea, select, a[href], [role=button], [role=link], [role=textbox]"
      : "button, input[type=button], input[type=submit], a[href], [role=button]";
    const limit = allowCrossOrigin ? 50 : 32;
    for (const element of document.querySelectorAll(selector)) {
      if (items.length === limit) break;
      if (!available(element)) continue;
      const kind = elementKind(element);
      const name = label(element) || (kind.startsWith("input:") || kind === "textarea" ? kind : "");
      if (name) {
        items.push({element, name, kind, href: element.href || ""});
      }
    }
    globalThis.mkbotObservation = {observation, href: location.href, items};
    const controls = items.map((item, index) => {
      const entry = {control: index + 1, label: item.name};
      if (allowCrossOrigin) {
        entry.kind = item.kind;
        if (item.href) entry.href = item.href.slice(0, 200);
      }
      return entry;
    });
    return {
      url: location.href,
      title: document.title.slice(0, 180),
      text: (document.body?.innerText || "").slice(0, allowCrossOrigin ? 6000 : 4000),
      scroll_y: Math.round(window.scrollY || 0),
      scroll_height: Math.round(document.documentElement?.scrollHeight || 0),
      controls,
    };
  }

  const view = globalThis.mkbotObservation;
  if (!view || view.observation !== observation || view.href !== location.href)
    return {refused: "页面或观察记录已变化，请重新观察"};
  const item = view.items[control - 1];
  if (!item || !available(item.element))
    return {refused: "该控件已变化，请重新观察"};

  if (action === "type") {
    const el = item.element;
    if (!(el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement || el.isContentEditable)) {
      return {refused: "所选控件不是可输入的文本框"};
    }
    el.focus();
    if (el.isContentEditable) {
      el.textContent = String(textInput ?? "");
    } else {
      el.value = String(textInput ?? "");
    }
    el.dispatchEvent(new Event("input", {bubbles: true}));
    el.dispatchEvent(new Event("change", {bubbles: true}));
    globalThis.mkbotObservation = null;
    return {typed: true};
  }

  if (label(item.element) !== item.name || (item.element.href || "") !== item.href)
    return {refused: "该控件已变化，请重新观察"};
  globalThis.mkbotObservation = null;
  if (allowCrossOrigin && item.element instanceof HTMLAnchorElement && item.element.target === "_blank") {
    item.element.target = "_self";
  }
  HTMLElement.prototype.click.call(item.element);
  return {clicked: true};
})
