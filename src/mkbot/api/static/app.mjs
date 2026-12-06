import { api, clearBlobCache, getToken, setToken, toast } from "./api.mjs";
import { mountChatView } from "./chat.mjs";
import { mountChannelsView, mountLifeView, mountMemoryView, mountPluginsView, mountSettingsView } from "./views.mjs";
import { mountWatchView } from "./watch.mjs";

const ROUTES = {
  watch: mountWatchView,
  chat: mountChatView,
  life: mountLifeView,
  memory: mountMemoryView,
  channels: mountChannelsView,
  plugins: mountPluginsView,
  settings: mountSettingsView,
};

const authGate = document.getElementById("auth-gate");
const appShell = document.getElementById("app-shell");
const loginForm = document.getElementById("login-form");
const tokenInput = document.getElementById("token-input");
const authError = document.getElementById("auth-error");
const viewRoot = document.getElementById("view-root");
const statusPill = document.getElementById("character-pill");
const statusLabel = document.getElementById("status-label");
const modelBadge = document.getElementById("model-badge");
const logoutBtn = document.getElementById("logout-btn");

let cleanupView = null;
let statusTimer = null;

function currentTab() {
  const hash = (window.location.hash || "#chat").replace(/^#/, "");
  return ROUTES[hash] ? hash : "chat";
}

function showAuth(message = "") {
  if (cleanupView) { cleanupView(); cleanupView = null; }
  if (statusTimer) { clearInterval(statusTimer); statusTimer = null; }
  appShell.classList.add("hidden");
  authGate.classList.remove("hidden");
  if (message) {
    authError.textContent = message;
    authError.classList.remove("hidden");
  } else {
    authError.classList.add("hidden");
  }
}

async function refreshStatus() {
  try {
    const [st, route] = await Promise.all([api("/api/status"), api("/api/chat/route")]);
    const phase = st.paused ? "paused" : (st.phase || "awake");
    const labels = { awake: "清醒在线", waking: "苏醒中", sleeping: "睡眠中", paused: "已暂停" };
    statusPill.className = `status-pill ${phase}`;
    statusLabel.textContent = labels[phase] || phase;
    modelBadge.textContent = route.model ? `模型：${route.model}` : "尚未配置模型";
  } catch { /* handled by api() */ }
}

function mountCurrentRoute() {
  const tab = currentTab();
  for (const link of document.querySelectorAll(".nav-item")) {
    link.classList.toggle("active", link.dataset.tab === tab);
  }
  if (cleanupView) { cleanupView(); cleanupView = null; }
  cleanupView = ROUTES[tab](viewRoot);
}

async function enterApp() {
  await api("/api/status");
  authGate.classList.add("hidden");
  appShell.classList.remove("hidden");
  mountCurrentRoute();
  refreshStatus();
  if (statusTimer) clearInterval(statusTimer);
  statusTimer = setInterval(refreshStatus, 8000);
}

loginForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const val = tokenInput.value.trim();
  if (!val) return;
  try {
    const adminRes = await fetch("/api/status", {
      headers: { Authorization: `Bearer ${val}` },
    });
    if (adminRes.ok) {
      setToken(val);
      await enterApp();
      tokenInput.value = "";
      return;
    }
    const watchRes = await fetch("/api/live?limit=5", {
      headers: { Authorization: `Bearer ${val}` },
    });
    if (watchRes.ok) {
      localStorage.setItem("mkbot_watch_password", val);
      setToken(val);
      window.location.replace("/watch");
      return;
    }
    setToken("");
    showAuth("令牌或围观密码无效");
  } catch (err) {
    setToken("");
    showAuth(err.message || "验证失败");
  }
});

logoutBtn.addEventListener("click", () => {
  setToken("");
  clearBlobCache();
  showAuth();
  toast("已退出当前令牌");
});

window.addEventListener("hashchange", () => {
  if (!appShell.classList.contains("hidden")) mountCurrentRoute();
});

window.addEventListener("mkbot:unauthorized", () => {
  setToken("");
  showAuth("令牌无效或已失效，请重新输入");
});

if (getToken()) {
  enterApp().catch(() => {
    if (window.location.hash === "#watch" && localStorage.getItem("mkbot_watch_password")) {
      window.location.replace("/watch");
      return;
    }
    showAuth();
  });
} else if (window.location.hash === "#watch" && localStorage.getItem("mkbot_watch_password")) {
  window.location.replace("/watch");
} else {
  showAuth();
}
