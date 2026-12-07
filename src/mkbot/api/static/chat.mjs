import { api, fetchBlobUrl, fmtBytes, fmtTime, getToken, h, isAuthRequired, newId, toast } from "./api.mjs";

export function mountChatView(container) {
  let conversations = [];
  let activeId = null;
  let snapshot = null;
  let draftFiles = [];
  let replyTo = null;
  let streamText = "";
  let streamController = null;
  let pollTimer = null;
  let sending = false;

  const convListEl = h("div", { class: "conv-list" });
  const titleEl = h("strong", {}, "选择或新建对话");
  const routeInfoEl = h("span", { class: "small-muted" });
  const messagesEl = h("div", { class: "chat-messages" });
  const draftBarEl = h("div", { class: "draft-bar" });
  const inputEl = h("textarea", { placeholder: "输入消息，支持粘贴截图或拖入图片 / 视频 / 语音 / 文件（Enter 发送，Shift+Enter 换行）" });
  const modeSelect = h(
    "select",
    { title: "发送方式" },
    h("option", { value: "direct" }, "直接对话"),
    h("option", { value: "ordinary" }, "留言不打断")
  );
  const fileInput = h("input", { type: "file", multiple: true, class: "hidden" });
  const sendBtn = h("button", { type: "button", class: "btn btn-primary", onClick: sendMessage }, "发送");

  const composerEl = h(
    "div",
    { class: "chat-composer" },
    draftBarEl,
    h(
      "div",
      { class: "composer-row" },
      h("button", { type: "button", class: "btn", title: "上传图片、视频、音频或文档", onClick: () => fileInput.click() }, "📎 附件"),
      fileInput,
      inputEl,
      h("div", {}, modeSelect),
      sendBtn
    )
  );

  const layout = h(
    "div",
    { class: "chat-layout" },
    h(
      "aside",
      { class: "chat-sidebar" },
      h(
        "div",
        { class: "chat-sidebar-head" },
        h("strong", {}, "私聊会话"),
        h("button", { type: "button", class: "btn btn-primary btn-sm", onClick: createConversation }, "+ 新对话")
      ),
      convListEl
    ),
    h(
      "section",
      { class: "chat-main" },
      h(
        "header",
        { class: "chat-topbar" },
        h("div", { class: "row" }, titleEl, routeInfoEl),
        h(
          "div",
          { class: "row" },
          h("button", { type: "button", class: "btn btn-sm", onClick: renameConversation }, "重命名"),
          h("button", { type: "button", class: "btn btn-sm", onClick: () => loadSnapshot() }, "刷新")
        )
      ),
      messagesEl,
      composerEl
    )
  );
  container.replaceChildren(layout);

  fileInput.addEventListener("change", async () => {
    if (fileInput.files?.length) {
      await uploadFiles(Array.from(fileInput.files));
      fileInput.value = "";
    }
  });
  inputEl.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendMessage();
    }
  });
  inputEl.addEventListener("paste", async (e) => {
    const files = Array.from(e.clipboardData?.files || []);
    if (files.length) {
      e.preventDefault();
      await uploadFiles(files);
    }
  });
  composerEl.addEventListener("dragover", (e) => {
    e.preventDefault();
    composerEl.classList.add("dragover");
  });
  composerEl.addEventListener("dragleave", () => composerEl.classList.remove("dragover"));
  composerEl.addEventListener("drop", async (e) => {
    e.preventDefault();
    composerEl.classList.remove("dragover");
    const files = Array.from(e.dataTransfer?.files || []);
    if (files.length) await uploadFiles(files);
  });

  async function ensureConversation() {
    if (activeId) return activeId;
    const created = await api("/api/chat/conversations", { method: "POST", body: { title: "新对话" } });
    activeId = created.id;
    await loadConversations(false);
    return activeId;
  }

  async function createConversation() {
    try {
      const created = await api("/api/chat/conversations", { method: "POST", body: { title: "新对话" } });
      activeId = created.id;
      draftFiles = [];
      replyTo = null;
      await loadConversations();
      renderDraftBar();
    } catch (err) {
      toast(err.message, true);
    }
  }

  async function renameConversation() {
    if (!snapshot?.conversation) return;
    const next = window.prompt("修改对话标题", snapshot.conversation.title);
    if (!next || !next.trim()) return;
    try {
      await api(`/api/chat/conversations/${encodeURIComponent(activeId)}`, {
        method: "PUT",
        body: { title: next.trim(), expected_version: snapshot.conversation.version },
      });
      await loadConversations();
    } catch (err) {
      toast(err.message, true);
    }
  }

  async function uploadFiles(files) {
    try {
      const cid = await ensureConversation();
      for (const file of files) {
        const buf = await file.arrayBuffer();
        const uploaded = await api(
          `/api/chat/conversations/${encodeURIComponent(cid)}/assets?name=${encodeURIComponent(file.name)}`,
          { method: "POST", body: new Uint8Array(buf) }
        );
        draftFiles.push(uploaded);
      }
      renderDraftBar();
      toast(`已添加 ${files.length} 个附件`);
    } catch (err) {
      toast(err.message, true);
    }
  }

  function renderDraftBar() {
    draftBarEl.replaceChildren();
    if (replyTo) {
      draftBarEl.appendChild(
        h(
          "span",
          { class: "draft-pill" },
          `引用：${replyTo.snippet.slice(0, 36)}`,
          h("button", { type: "button", class: "msg-action", onClick: () => { replyTo = null; renderDraftBar(); } }, "✕")
        )
      );
    }
    for (const item of draftFiles) {
      draftBarEl.appendChild(
        h(
          "span",
          { class: "draft-pill" },
          `${mediaIcon(item.kind)} ${item.name} (${fmtBytes(item.size)})`,
          h(
            "button",
            {
              type: "button",
              class: "msg-action",
              onClick: () => {
                draftFiles = draftFiles.filter((f) => f.id !== item.id);
                renderDraftBar();
              },
            },
            "✕"
          )
        )
      );
    }
  }

  function mediaIcon(kind) {
    if (kind === "image") return "🖼️";
    if (kind === "video") return "🎬";
    if (kind === "audio") return "🎙️";
    return "📄";
  }

  async function sendMessage() {
    if (sending) return;
    const text = inputEl.value.trim();
    if (!text && !draftFiles.length) return;
    sending = true;
    sendBtn.disabled = true;
    try {
      const cid = await ensureConversation();
      await api(`/api/chat/conversations/${encodeURIComponent(cid)}/messages`, {
        method: "POST",
        body: {
          request_id: newId(),
          text,
          attention: modeSelect.value,
          asset_ids: draftFiles.map((f) => f.id),
          reply_to: replyTo?.ref || null,
        },
      });
      inputEl.value = "";
      draftFiles = [];
      replyTo = null;
      renderDraftBar();
      await loadSnapshot();
      await loadConversations(false);
    } catch (err) {
      toast(err.message, true);
    } finally {
      sending = false;
      sendBtn.disabled = false;
    }
  }

  function renderAttachments(cid, attachments) {
    if (!attachments?.length) return null;
    const box = h("div", { class: "msg-attachments" });
    for (const att of attachments) {
      if (!att.id) {
        box.appendChild(h("span", { class: "tag" }, `${att.name || "附件"} (${att.model_access || "待处理"})`));
        continue;
      }
      const inlinePath = `/api/chat/conversations/${encodeURIComponent(cid)}/assets/${encodeURIComponent(att.id)}?inline=true`;
      const dlPath = `/api/chat/conversations/${encodeURIComponent(cid)}/assets/${encodeURIComponent(att.id)}`;

      if (att.kind === "image") {
        const img = h("img", { alt: att.name });
        const card = h("div", { class: "media-card" }, img, h("span", { class: "small-muted" }, `${att.name} · ${fmtBytes(att.size)}`));
        fetchBlobUrl(inlinePath).then((url) => {
          img.src = url;
          img.addEventListener("click", () => window.open(url, "_blank", "noopener"));
        }).catch(() => {});
        box.appendChild(card);
      } else if (att.kind === "video") {
        const vid = h("video", { controls: true, preload: "metadata" });
        const card = h("div", { class: "media-card" }, vid, h("span", { class: "small-muted" }, `🎬 ${att.name} · ${fmtBytes(att.size)}`));
        fetchBlobUrl(inlinePath).then((url) => { vid.src = url; }).catch(() => {});
        box.appendChild(card);
      } else if (att.kind === "audio") {
        const aud = h("audio", { controls: true });
        const card = h("div", { class: "media-card" }, aud, h("span", { class: "small-muted" }, `🎙️ ${att.name} · ${fmtBytes(att.size)}`));
        fetchBlobUrl(inlinePath).then((url) => { aud.src = url; }).catch(() => {});
        box.appendChild(card);
      } else {
        const link = h("button", {
          type: "button",
          class: "file-chip",
          onClick: async () => {
            try {
              const url = await fetchBlobUrl(dlPath, { cacheKey: `dl:${att.id}` });
              const a = h("a", { href: url, download: att.name });
              a.click();
            } catch (err) {
              toast(err.message, true);
            }
          },
        }, `📄 ${att.name} (${fmtBytes(att.size)})`);
        box.appendChild(link);
      }
    }
    return box;
  }

  async function playSpeech(cid, deliveryId) {
    try {
      const res = await api(`/api/chat/conversations/${encodeURIComponent(cid)}/replies/${encodeURIComponent(deliveryId)}/speech`, {
        method: "POST",
      });
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const audio = new Audio(url);
      audio.addEventListener("ended", () => URL.revokeObjectURL(url));
      await audio.play();
    } catch (err) {
      toast(err.message, true);
    }
  }

  function renderMessages() {
    const atBottom = messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight < 120;
    messagesEl.replaceChildren();
    if (!snapshot) {
      messagesEl.appendChild(h("p", { class: "muted" }, "点击左上角「+ 新对话」开始聊天。"));
      return;
    }
    const cid = snapshot.conversation.id;
    titleEl.textContent = snapshot.conversation.title;
    const msgs = snapshot.messages || [];
    if (!msgs.length && !streamText) {
      messagesEl.appendChild(h("p", { class: "muted" }, "还没有消息。发一句话，或者拖入图片 / 视频 / 语音 / 文件试试吧。"));
    }
    for (const msg of msgs) {
      const isUser = msg.role === "user";
      const ref = msg.source_ref || (isUser ? `event:${msg.id}` : `delivery:${msg.id}`);
      const quoteNode = msg.quoted_message?.text
        ? h("div", { class: "msg-quote" }, `引用：${msg.quoted_message.text.slice(0, 120)}`)
        : null;
      const bubble = h("div", { class: "msg-bubble" }, msg.text || (msg.attachments?.length ? "" : "(空消息)"));
      const actions = [
        h("span", {}, fmtTime(msg.occurred_at || msg.created_at)),
        h("button", {
          type: "button",
          class: "msg-action",
          onClick: () => {
            replyTo = { ref, snippet: msg.text || "[附件]" };
            renderDraftBar();
            inputEl.focus();
          },
        }, "引用"),
      ];
      if (!isUser && msg.id && msg.text) {
        actions.push(
          h("button", {
            type: "button",
            class: "msg-action",
            onClick: () => playSpeech(cid, msg.id),
          }, "🔊 朗读")
        );
      }
      if (msg.decision && msg.decision !== "reply") {
        actions.push(h("span", { class: "tag" }, msg.reason || msg.decision));
      }
      messagesEl.appendChild(
        h(
          "div",
          { class: `msg-row ${isUser ? "user" : "assistant"}` },
          quoteNode,
          msg.text ? bubble : null,
          renderAttachments(cid, msg.attachments),
          h("div", { class: "msg-meta" }, ...actions)
        )
      );
    }
    if (streamText) {
      messagesEl.appendChild(
        h(
          "div",
          { class: "msg-row assistant streaming" },
          h("div", { class: "msg-bubble" }, streamText),
          h("div", { class: "msg-meta" }, "正在回复…")
        )
      );
    }
    if (atBottom) messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  function renderConvList() {
    convListEl.replaceChildren();
    for (const c of conversations) {
      convListEl.appendChild(
        h(
          "button",
          {
            type: "button",
            class: `conv-item ${c.id === activeId ? "active" : ""}`,
            onClick: () => {
              activeId = c.id;
              streamText = "";
              draftFiles = [];
              replyTo = null;
              renderConvList();
              renderDraftBar();
              loadSnapshot();
              connectStream();
            },
          },
          h("div", { class: "conv-title" }, c.title),
          h("div", { class: "small-muted" }, fmtTime(c.updated_at))
        )
      );
    }
  }

  async function loadConversations(refreshSnap = true) {
    conversations = await api("/api/chat/conversations");
    if (!activeId && conversations.length) activeId = conversations[0].id;
    renderConvList();
    if (refreshSnap && activeId) {
      await loadSnapshot();
      connectStream();
    }
  }

  async function loadSnapshot() {
    if (!activeId) return;
    try {
      const [snap, route] = await Promise.all([
        api(`/api/chat/conversations/${encodeURIComponent(activeId)}`),
        api("/api/chat/route"),
      ]);
      snapshot = snap;
      const caps = [route.supports_images ? "看图/视频" : "", route.supports_audio ? "听音" : ""].filter(Boolean).join(" · ");
      routeInfoEl.textContent = route.model ? `${route.model}${caps ? ` (${caps})` : ""}` : "未配置聊天模型";
      renderMessages();
    } catch (err) {
      toast(err.message, true);
    }
  }

  function connectStream() {
    if (streamController) streamController.abort();
    if (!activeId) return;
    streamController = new AbortController();
    const { signal } = streamController;
    const url = `/api/chat/conversations/${encodeURIComponent(activeId)}/stream`;
    (async () => {
      try {
        const tok = isAuthRequired() ? getToken() : "";
        const res = await fetch(url, {
          credentials: "same-origin",
          headers: tok ? { Authorization: `Bearer ${tok}` } : {},
          signal,
        });
        if (!res.ok || !res.body) return;
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const parts = buffer.split("\n\n");
          buffer = parts.pop() || "";
          for (const frame of parts) {
            const dataLine = frame.split("\n").find((l) => l.startsWith("data:"));
            if (!dataLine) continue;
            try {
              const evt = JSON.parse(dataLine.slice(5).trim());
              if (evt.text !== undefined) {
                streamText = evt.text || "";
                renderMessages();
              }
              if (evt.done || evt.finished) {
                streamText = "";
                await loadSnapshot();
              }
            } catch { /* ignore */ }
          }
        }
      } catch { /* aborted or offline */ }
    })();
  }

  loadConversations();
  pollTimer = setInterval(() => { if (activeId) loadSnapshot(); }, 4000);

  return () => {
    if (streamController) streamController.abort();
    if (pollTimer) clearInterval(pollTimer);
  };
}
