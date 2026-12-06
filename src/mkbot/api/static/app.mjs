import { api, clearBlobCache, getToken, setToken, toast } from "./api.mjs";
import { mountBrowserTakeoverView } from "./browser-takeover.mjs";
import { mountChatView } from "./chat.mjs";
import { mountChannelsView, mountLifeView, mountMemoryView, mountPluginsView, mountSettingsView } from "./views.mjs";

const ROUTES = {
  chat: mountChatView,
  life: mountLifeView,
  browser: mountBrowserTakeoverView,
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

const ADMIN_STORAGE_KEY = "mkbot_admin_password";

function savedAdminKey() {
  return getToken() || localStorage.getItem(ADMIN_STORAGE_KEY) || "";
}

function clearAdminKey() {
  setToken("");
  localStorage.removeItem(ADMIN_STORAGE_KEY);
}

loginForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const val = tokenInput.value.trim();
  if (!val) return;
  setToken(val);
  try {
    await enterApp();
    localStorage.setItem(ADMIN_STORAGE_KEY, val);
    tokenInput.value = "";
  } catch (err) {
    clearAdminKey();
    showAuth(err.message || "密码验证失败");
  }
});

logoutBtn.addEventListener("click", () => {
  clearAdminKey();
  clearBlobCache();
  showAuth();
  toast("已退出登录");
});

window.addEventListener("hashchange", () => {
  if (!appShell.classList.contains("hidden")) mountCurrentRoute();
});

window.addEventListener("mkbot:unauthorized", () => {
  const wasLoggedIn = !appShell.classList.contains("hidden");
  clearAdminKey();
  if (wasLoggedIn) showAuth("密码无效或已更改，请重新输入");
});

const initial = savedAdminKey();
if (initial) {
  setToken(initial);
  enterApp().catch(() => {
    clearAdminKey();
    enterApp().catch(() => showAuth());
  });
} else {
  enterApp().catch(() => showAuth());
}
