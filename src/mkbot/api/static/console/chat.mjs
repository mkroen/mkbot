import {
  escapeHtml as esc,
  renderMarkdown,
  sizeLabel,
} from "./chat-format.mjs";
import { feedbackCard } from "./commitments.mjs";

const $ = (id) => document.getElementById(id);
const labels = {
  running: "执行中",
  unknown: "待核对",
  failed: "失败",
  succeeded: "成功",
  invalidated: "资料已失效",
  paused: "已暂停",
  waiting: "等待中",
  queued: "已排队",
  completed: "已完成",
  cancelled: "已取消",
  interrupted: "执行中断",
  held: "需要处理",
  yielded: "等待继续",
};
const access = {
  image: "图片输入",
  text: "读取文本节选",
  metadata: "保存附件",
};

export function createChat({ api, getToken, isActive, navigate, notice }) {
  let selected = null,
    snapshot = null,
    generation = 0,
    timer = null,
    posting = false,
    creating = null;
  let conversations = [],
    modelConfigured = false;
  let editingConversation = null,
    refreshRequest = 0,
    pollError = false;
  $("chat-rename").disabled = true;
  const drafts = new Map(),
    blobs = new Map(),
    nodes = new Map();
  const draft = (id = selected) => {
    if (!drafts.has(id))
      drafts.set(id, { text: "", assets: [], uploading: 0, requestId: null });
    return drafts.get(id);
  };
  const endpoint = (id = selected) =>
    `chat/conversations/${encodeURIComponent(id)}`;
  const displayError = (error, transient = false) => {
    pollError = transient;
    $("chat-error").hidden = false;
    $("chat-error").textContent = error.message;
  };
  const task = async (work) => {
    try {
      $("chat-error").hidden = true;
      await work();
    } catch (error) {
      displayError(error);
    }
  };

  function list() {
    const query = $("chat-search").value.trim().toLowerCase();
    $("chat-conversation-list").innerHTML =
      conversations
        .filter((item) => item.title.toLowerCase().includes(query))
        .map(
          (item) =>
            `<button type="button" data-conversation="${esc(item.id)}" class="chat-thread ${item.id === selected ? "selected" : ""}" ${item.id === selected ? 'aria-current="true"' : ""}><strong>${esc(item.title)}</strong><small>${new Date(item.updated_at).toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" })}</small></button>`,
        )
        .join("") ||
      '<div class="chat-empty-list">还没有对话，开始聊聊吧。</div>';
  }

  function composer() {
    const current = draft();
    $("chat-input").disabled = posting;
    $("chat-attach").disabled = posting;
    $("chat-send").disabled =
      posting ||
      current.uploading > 0 ||
      (!current.text.trim() && !current.assets.length);
    $("chat-draft-assets").innerHTML =
      current.assets
        .map(
          (asset) =>
            `<div class="chat-draft-file">${asset.kind === "image" ? `<img data-draft-media="${esc(asset.id)}" alt="${esc(asset.name)}">` : ""}<span>${esc(asset.name)}<small>${sizeLabel(asset.size)} · ${access[asset.model_access] || "附件"}</small></span><button type="button" data-remove-asset="${esc(asset.id)}" aria-label="移除附件 ${esc(asset.name)}">×</button></div>`,
        )
        .join("") +
      (current.uploading
        ? `<p class="chat-hint">正在上传 ${current.uploading} 个附件…</p>`
        : "");
    const conversationId = selected;
    for (const image of $("chat-draft-assets").querySelectorAll(
      "[data-draft-media]",
    ))
      blob(image.dataset.draftMedia, conversationId)
        .then((url) => {
          if (image.isConnected && selected === conversationId) image.src = url;
        })
        .catch(() => {});
  }

  function attachments(items = []) {
    return items
      .map((item) => {
        const media =
          item.kind === "image"
            ? `<img data-media="${esc(item.id)}" alt="${esc(item.name)}" loading="lazy">`
            : item.kind === "audio"
              ? `<audio data-media="${esc(item.id)}" controls preload="metadata" aria-label="${esc(item.name)}"></audio>`
              : item.kind === "video"
                ? `<video data-media="${esc(item.id)}" controls preload="metadata" aria-label="${esc(item.name)}"></video>`
                : "";
        return `<div class="chat-attachment">${media}<button type="button" data-download="${esc(item.id)}" data-filename="${esc(item.name)}"><strong>${esc(item.name)}</strong><small>${sizeLabel(item.size)} · ${access[item.model_access] || "附件"} · 下载</small></button></div>`;
      })
      .join("");
  }

  function trace(activity) {
    if (!activity) return "";
    const calls = activity.model_calls || [],
      tools = activity.tools || [];
    return `<details class="chat-trace"><summary>本轮过程 · ${activity.steps} 步 · ${calls.length} 次模型调用${tools.length ? ` · ${tools.length} 次工具调用` : ""}</summary><div class="button-row"><button type="button" data-diagnostic-activity="${esc(activity.id)}">查看单轮诊断</button></div><ol>${calls.map((call) => `<li><strong>${esc(call.model)}</strong><span>${esc(labels[call.status] || call.status)}${call.error_kind ? ` · ${esc(call.error_kind)}` : ""}${call.usage ? ` · ${call.usage.input_tokens + call.usage.output_tokens} token` : " · 用量未知"}</span><button type="button" data-diagnostic-call="${esc(call.id)}">查看输入</button></li>`).join("")}${tools.map((tool) => `<li><strong>${esc(tool.tool)}</strong><span>${esc(labels[tool.status] || tool.status)}</span></li>`).join("")}</ol></details>`;
  }

  function runCard(activity) {
    const ended = ["completed", "cancelled", "failed"].includes(
      activity.status,
    );
    const held = activity.scheduler_status === "held";
    const status = activity.pause_requested
      ? "正在收尾，随后暂停"
      : held
        ? "需要处理"
        : labels[activity.status] || activity.status;
    return `<div class="chat-run ${held ? "chat-run-error" : ""}"><div><span class="${activity.status === "running" ? "chat-spinner" : "chat-run-dot"}"></span><strong>${esc(status)}</strong></div><p>${esc(activity.reason || (ended ? "本轮结束，未发送回复。" : "这一轮会在当前活动中继续。"))}</p>${trace(activity)}${!ended ? `<div class="chat-run-actions">${held ? `<button type="button" data-chat-resume="${esc(activity.id)}">继续这一轮</button>` : `<button type="button" data-chat-pause="${esc(activity.id)}" ${activity.pause_requested ? "disabled" : ""}>暂停</button>`}<button type="button" data-chat-config>模型设置</button><button type="button" data-chat-recovery>查看待核对工作</button></div>` : ""}</div>`;
  }

  async function blob(assetId, conversationId) {
    const key = conversationId + "/" + assetId;
    if (!blobs.has(key)) {
      const promise = (async () => {
        const tok = getToken();
        const response = await fetch(
          `/api/${endpoint(conversationId)}/assets/${encodeURIComponent(assetId)}`,
          {
            credentials: "same-origin",
            headers: tok ? { Authorization: `Bearer ${tok}` } : {},
          },
        );
        if (!response.ok) throw new Error("附件暂时不可用");
        return URL.createObjectURL(await response.blob());
      })();
      blobs.set(key, promise);
      promise.catch(() => {
        if (blobs.get(key) === promise) blobs.delete(key);
      });
    }
    return blobs.get(key);
  }

  function changeActions(change) {
    if (!change) return "";
    const states = {
      pending: "等待明确回应",
      cancelling: "正在停止",
      cancelled: "目标已停止",
      accepted: "新约定已接受",
      rejected: "已拒绝改约",
      withdrawn: "提议已撤回",
      expired: "回应期限已过",
      invalidated: "提议依据已失效",
    };
    return `<div class="chat-plan-change"><p class="muted">${esc(states[change.status] || change.status)}${change.resolution_kind === "operator" ? " · 管理员登记" : ""}</p>${change.can_respond ? `<div class="button-row"><button data-chat-plan-change="${esc(change.id)}" data-change-revision="${change.revision}" data-change-decision="accept">接受改约并继续</button><button data-chat-plan-change="${esc(change.id)}" data-change-revision="${change.revision}" data-change-decision="reject">拒绝改约</button></div><p class="muted">接受后更新约定并继续；拒绝则保留原约定，等待重新安排。</p>` : ""}</div>`;
  }

  function render(data) {
    snapshot = data;
    $("chat-rename").disabled = false;
    modelConfigured = Boolean(data.model);
    $("chat-title").textContent = data.conversation.title;
    $("chat-model").textContent = data.model || "未配置模型";
    $("chat-model-banner").hidden = modelConfigured;
    $("chat-lifecycle").textContent = data.state.paused
      ? "运行已暂停"
      : data.state.phase === "sleeping"
        ? "角色正在睡眠，消息会保留到醒来"
        : "内部会话";
    const box = $("chat-messages");
    const atBottom = box.scrollHeight - box.clientHeight - box.scrollTop < 100;
    const runs = new Map(data.activities.map((item) => [item.id, item]));
    const replied = new Set(
      data.messages
        .filter((message) => message.role === "assistant")
        .map((message) => message.activity_id),
    );
    const rows = [];
    for (const message of data.messages) {
      const activity = runs.get(message.activity_id);
      rows.push({
        id: message.id,
        signature: JSON.stringify([message, activity, data.character_name]),
        html: `<div class="chat-message ${message.role === "user" ? "chat-user" : "chat-assistant"}"><div class="chat-message-meta"><strong>${message.role === "user" ? "你" : esc(data.character_name || "mkbot")}</strong><time>${new Date(message.at).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })}</time></div><div class="chat-message-body"><div class="chat-markdown">${renderMarkdown(message.text)}</div><div class="chat-attachments">${attachments(message.attachments)}</div>${changeActions(message.plan_change)}${feedbackCard(message.commitment, selected)}${message.role === "assistant" ? trace(activity) : ""}</div></div>`,
      });
      if (message.role === "user") {
        for (const run of [...data.activities].reverse()) {
          if (
            !replied.has(run.id) &&
            run.trigger_event_ids.at(-1) === message.id.slice(6)
          )
            rows.push({
              id: "run:" + run.id,
              signature: JSON.stringify(run),
              html: runCard(run),
            });
        }
      }
    }
    $("chat-welcome").hidden = rows.length > 0;
    const keep = new Set(rows.map((row) => row.id));
    for (const [id, node] of nodes)
      if (!keep.has(id)) {
        node.element.remove();
        nodes.delete(id);
      }
    let prior = null;
    for (const row of rows) {
      let node = nodes.get(row.id);
      if (!node) {
        node = { element: document.createElement("div"), signature: null };
        nodes.set(row.id, node);
      }
      if (node.signature !== row.signature) {
        const expanded = Boolean(node.element.querySelector("details[open]"));
        node.element.innerHTML = row.html;
        if (expanded && node.element.querySelector("details"))
          node.element.querySelector("details").open = true;
        node.signature = row.signature;
      }
      const expected = prior ? prior.nextElementSibling : box.firstElementChild;
      if (expected !== node.element) box.insertBefore(node.element, expected);
      prior = node.element;
    }
    for (const media of box.querySelectorAll("[data-media]:not([src])")) {
      const conversationId = selected;
      blob(media.dataset.media, conversationId)
        .then((url) => {
          if (media.isConnected && selected === conversationId) media.src = url;
        })
        .catch(() => {
          media.replaceWith(document.createTextNode("附件预览暂不可用"));
        });
    }
    if (atBottom) box.scrollTop = box.scrollHeight;
    const pending = data.messages.some((message) =>
      ["pending", "deferred"].includes(message.status),
    );
    const active = data.activities.some(
      (activity) =>
        !["completed", "cancelled", "failed"].includes(activity.status),
    );
    $("chat-live-state").textContent = data.state.paused
      ? "解除运行暂停后继续"
      : data.state.phase === "sleeping"
        ? "已保存，等待醒来"
        : pending || active
          ? "消息已保留，可查看本轮过程"
          : "对话已保存";
    composer();
  }

  async function refresh() {
    if (!selected || !isActive()) return;
    const id = selected,
      current = generation;
    const request = ++refreshRequest;
    const data = await api(endpoint(id));
    if (
      request === refreshRequest &&
      current === generation &&
      selected === id &&
      isActive()
    ) {
      render(data);
      if (pollError) {
        $("chat-error").hidden = true;
        pollError = false;
      }
    }
  }

  function schedule() {
    clearTimeout(timer);
    if (!isActive()) return;
    timer = setTimeout(
      async () => {
        try {
          if (document.visibilityState === "visible") await refresh();
        } catch (error) {
          displayError(error, true);
        }
        schedule();
      },
      document.visibilityState === "visible" ? 1500 : 5000,
    );
  }

  async function choose(id) {
    generation++;
    $("chat-rename").disabled = true;
    draft().text = $("chat-input").value;
    selected = id;
    snapshot = null;
    for (const [key, value] of blobs)
      if (!key.startsWith(id + "/")) {
        value.then((url) => URL.revokeObjectURL(url)).catch(() => {});
        blobs.delete(key);
      }
    nodes.clear();
    $("chat-messages").replaceChildren();
    $("chat-input").value = draft().text;
    $("chat-layout").classList.remove("chat-show-threads");
    list();
    composer();
    await refresh();
  }

  async function newConversation() {
    if (creating) return creating;
    creating = (async () => {
      const item = await api("chat/conversations", "POST", {});
      conversations.unshift(item);
      await choose(item.id);
      $("chat-input").focus();
      return item.id;
    })();
    try {
      return await creating;
    } finally {
      creating = null;
    }
  }

  async function upload(files) {
    if (!files.length) return;
    if (!selected) {
      const unsent = $("chat-input").value;
      await newConversation();
      draft().text = unsent;
      $("chat-input").value = unsent;
    }
    const id = selected,
      current = draft(id);
    if (current.assets.length + current.uploading + files.length > 8)
      throw new Error("每条消息最多附加 8 个文件，其中静态图片最多 4 张");
    if (files.some((file) => file.size > 20 * 1048576))
      throw new Error("单个文件最大 20 MiB");
    current.uploading += files.length;
    composer();
    for (const file of files) {
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 60000);
      try {
        const tok = getToken();
        const uploadHeaders = { "Content-Type": "application/octet-stream" };
        if (tok) uploadHeaders.Authorization = `Bearer ${tok}`;
        const response = await fetch(
          `/api/${endpoint(id)}/assets?${new URLSearchParams({ name: file.name })}`,
          {
            method: "POST",
            credentials: "same-origin",
            headers: uploadHeaders,
            body: file,
            signal: controller.signal,
          },
        );
        const result = await response.json();
        if (!response.ok)
          throw new Error(
            typeof result.detail === "string" ? result.detail : "附件上传失败",
          );
        current.assets.push(result);
        current.requestId = null;
      } catch (error) {
        displayError(
          error.name === "AbortError"
            ? new Error("附件上传超时，请重试")
            : error,
        );
      } finally {
        clearTimeout(timeout);
        current.uploading--;
        if (selected === id) composer();
      }
    }
  }

  async function send() {
    if (posting || draft().uploading) return;
    if (!$("chat-input").value.trim() && !draft().assets.length) return;
    posting = true;
    composer();
    try {
      if (!selected) {
        const unsent = $("chat-input").value;
        await newConversation();
        draft().text = unsent;
        $("chat-input").value = unsent;
      }
      const id = selected,
        current = draft(id);
      current.text = $("chat-input").value;
      current.requestId ||= crypto.randomUUID();
      await api(`${endpoint(id)}/messages`, "POST", {
        request_id: current.requestId,
        text: current.text,
        asset_ids: current.assets.map((asset) => asset.id),
      });
      current.text = "";
      current.assets = [];
      current.requestId = null;
      if (selected === id) {
        $("chat-input").value = "";
        $("chat-input").style.height = "";
      }
      conversations = await api("chat/conversations");
      list();
      await refresh();
      $("chat-messages").scrollTop = $("chat-messages").scrollHeight;
    } finally {
      posting = false;
      composer();
      $("chat-input").focus();
    }
  }

  $("chat-new").addEventListener("click", () => {
    if (!posting) task(newConversation);
  });
  $("chat-search").addEventListener("input", list);
  $("chat-conversation-list").addEventListener("click", (event) => {
    const button = event.target.closest("[data-conversation]");
    if (button && !posting) task(() => choose(button.dataset.conversation));
  });
  $("chat-toggle-threads").addEventListener("click", () =>
    $("chat-layout").classList.toggle("chat-show-threads"),
  );
  $("chat-model-settings").addEventListener("click", () => navigate("models"));
  $("chat-model-banner")
    .querySelector("button")
    .addEventListener("click", () => navigate("models"));
  $("chat-rename").addEventListener("click", () => {
    if (!snapshot) return;
    editingConversation = { ...snapshot.conversation };
    $("chat-rename-input").value = editingConversation.title;
    $("chat-rename-error").hidden = true;
    $("chat-rename-dialog").showModal();
    $("chat-rename-input").focus();
    $("chat-rename-input").select();
  });
  $("chat-rename-cancel").addEventListener("click", () =>
    $("chat-rename-dialog").close(),
  );
  $("chat-rename-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!editingConversation || $("chat-rename-save").disabled) return;
    const editing = editingConversation;
    $("chat-rename-save").disabled = true;
    try {
      const title = $("chat-rename-input").value.trim();
      if (!title) throw new Error("对话名称不能为空");
      await api(endpoint(editing.id), "PUT", {
        title,
        expected_version: editing.version,
      });
      $("chat-rename-dialog").close();
      conversations = await api("chat/conversations");
      list();
      await refresh();
    } catch (error) {
      $("chat-rename-error").textContent = error.message;
      $("chat-rename-error").hidden = false;
    } finally {
      $("chat-rename-save").disabled = false;
    }
  });
  $("chat-rename-dialog").addEventListener("close", () => {
    editingConversation = null;
  });
  $("chat-input").addEventListener("input", () => {
    draft().text = $("chat-input").value;
    draft().requestId = null;
    $("chat-input").style.height = "auto";
    $("chat-input").style.height =
      Math.min($("chat-input").scrollHeight, 220) + "px";
    composer();
  });
  $("chat-input").addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      task(send);
    }
  });
  $("chat-form").addEventListener("submit", (event) => {
    event.preventDefault();
    task(send);
  });
  $("chat-attach").addEventListener("click", () => $("chat-files").click());
  $("chat-files").addEventListener("change", () => {
    const files = [...$("chat-files").files];
    $("chat-files").value = "";
    task(() => upload(files));
  });
  $("chat-input").addEventListener("paste", (event) => {
    const files = [...event.clipboardData.items]
      .filter((item) => item.kind === "file")
      .map((item) => item.getAsFile())
      .filter(Boolean);
    if (files.length) {
      event.preventDefault();
      task(() => upload(files));
    }
  });
  $("chat-layout").addEventListener("dragover", (event) => {
    if (event.dataTransfer.types.includes("Files")) {
      event.preventDefault();
      $("chat-layout").classList.add("chat-dragging");
    }
  });
  $("chat-layout").addEventListener("dragleave", (event) => {
    if (!$("chat-layout").contains(event.relatedTarget))
      $("chat-layout").classList.remove("chat-dragging");
  });
  $("chat-layout").addEventListener("drop", (event) => {
    event.preventDefault();
    $("chat-layout").classList.remove("chat-dragging");
    task(() => upload([...event.dataTransfer.files]));
  });
  $("chat-draft-assets").addEventListener("click", (event) => {
    const button = event.target.closest("[data-remove-asset]");
    if (button && !posting) {
      draft().assets = draft().assets.filter(
        (item) => item.id !== button.dataset.removeAsset,
      );
      draft().requestId = null;
      composer();
    }
  });
  $("chat-messages").addEventListener("click", (event) =>
    task(async () => {
      const image = event.target.closest("img[data-media]");
      if (image) {
        $("chat-lightbox-image").src = await blob(
          image.dataset.media,
          selected,
        );
        $("chat-lightbox-image").alt = image.alt;
        $("chat-lightbox-title").textContent = image.alt;
        $("chat-lightbox").showModal();
        return;
      }
      const button = event.target.closest("button");
      if (!button) return;
      if (button.dataset.chatPlanChange) {
        const conversation = selected;
        button.disabled = true;
        try {
          await api(
            `${endpoint(conversation)}/plan-changes/${button.dataset.chatPlanChange}/response`,
            "POST",
            {
              expected_revision: Number(button.dataset.changeRevision),
              decision: button.dataset.changeDecision,
            },
          );
          if (selected === conversation) await refresh();
        } finally {
          button.disabled = false;
        }
      } else if (button.hasAttribute("data-copy-code")) {
        await navigator.clipboard.writeText(
          button.closest(".chat-code").querySelector("code").textContent,
        );
        notice("代码已复制");
      } else if (button.dataset.download) {
        const url = await blob(button.dataset.download, selected),
          anchor = document.createElement("a");
        anchor.href = url;
        anchor.download = button.dataset.filename;
        anchor.click();
      } else if (button.hasAttribute("data-chat-config"))
        await navigate("models");
      else if (button.hasAttribute("data-chat-recovery"))
        await navigate("overview");
      else {
        const id = button.dataset.chatResume || button.dataset.chatPause;
        if (!id) return;
        button.disabled = true;
        try {
          await api(
            `${endpoint()}/activities/${id}/${button.dataset.chatResume ? "resume" : "pause"}`,
            "POST",
          );
          await refresh();
        } finally {
          button.disabled = false;
        }
      }
    }),
  );
  $("chat-lightbox-close").addEventListener("click", () =>
    $("chat-lightbox").close(),
  );
  $("chat-lightbox").addEventListener("click", (event) => {
    if (event.target === $("chat-lightbox")) $("chat-lightbox").close();
  });
  $("chat-lightbox").addEventListener("close", () =>
    $("chat-lightbox-image").removeAttribute("src"),
  );

  return {
    async enter() {
      $("chat-error").hidden = true;
      conversations = await api("chat/conversations");
      if (!selected || !conversations.some((item) => item.id === selected))
        selected = conversations[0]?.id || null;
      list();
      composer();
      if (selected) await choose(selected);
      else {
        $("chat-welcome").hidden = false;
        const config = await api("config/models");
        modelConfigured = Boolean(config.content.roles?.planner?.length);
        $("chat-model-banner").hidden = modelConfigured;
        $("chat-model").textContent =
          config.content.roles?.planner?.[0]?.model || "未配置模型";
      }
      schedule();
    },
    stop() {
      generation++;
      clearTimeout(timer);
      for (const media of $("chat-messages").querySelectorAll("audio,video"))
        media.pause();
    },
  };
}
