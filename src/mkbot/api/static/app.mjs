import { api, clearBlobCache, clearStoredCredentials, detectAuthMode, getToken, isAuthRequired, setToken, toast } from "./api.mjs";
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
const botPowerBtn = document.getElementById("bot-power-btn");
const modelBadge = document.getElementById("model-badge");
const logoutBtn = document.getElementById("logout-btn");

let cleanupView = null;
let statusTimer = null;
let currentPaused = false;
let powerBusy = false;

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

function updatePowerButton(paused) {
  currentPaused = Boolean(paused);
  if (!botPowerBtn) return;
  botPowerBtn.classList.remove("hidden", "bot-power-on", "bot-power-off");
  botPowerBtn.disabled = powerBusy;
  if (currentPaused) {
    botPowerBtn.classList.add("bot-power-on");
    botPowerBtn.textContent = powerBusy ? "正在启动…" : "▶ 启动 Bot";
    botPowerBtn.title = "恢复千夜子自主活动与 QQ 对话处理";
  } else {
    botPowerBtn.classList.add("bot-power-off");
    botPowerBtn.textContent = powerBusy ? "正在关闭…" : "⏸ 关闭 Bot";
    botPowerBtn.title = "暂停自主活动与 QQ 回复并释放显存（面板保持在线）";
  }
}

async function refreshStatus() {
  try {
    const [st, route] = await Promise.all([api("/api/status"), api("/api/chat/route")]);
    const phase = st.paused ? "paused" : (st.phase || "awake");
    const labels = { awake: "清醒在线", waking: "苏醒中", sleeping: "睡眠中", paused: "已关闭（面板在线）" };
    statusPill.className = `status-pill ${phase}`;
    statusLabel.textContent = labels[phase] || phase;
    updatePowerButton(st.paused);
    modelBadge.textContent = route.model ? `模型：${route.model}` : "尚未配置模型";
  } catch { /* handled by api() */ }
}

if (botPowerBtn) {
  botPowerBtn.addEventListener("click", async () => {
    if (powerBusy) return;
    powerBusy = true;
    const targetResume = currentPaused;
    updatePowerButton(currentPaused);
    try {
      await api(targetResume ? "/api/lifecycle/resume" : "/api/lifecycle/pause", { method: "POST" });
      toast(targetResume ? "千夜子已启动运行" : "千夜子已关闭待机（面板保持在线，模型显存自动释放）");
      await refreshStatus();
      if (currentTab() === "life") mountCurrentRoute();
    } catch (err) {
      toast(err.message || "切换 Bot 状态失败", true);
    } finally {
      powerBusy = false;
      updatePowerButton(currentPaused);
    }
  });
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
  clearStoredCredentials();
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
  if (!isAuthRequired()) return;
  const wasLoggedIn = !appShell.classList.contains("hidden");
  clearAdminKey();
  if (wasLoggedIn) showAuth("密码无效或已更改，请重新输入");
});

async function boot() {
  const required = await detectAuthMode();
  if (!required) {
    logoutBtn?.classList.add("hidden");
    try {
      await enterApp();
    } catch (err) {
      toast(err.message || "无法连接服务", true);
    }
    return;
  }
  const saved = savedAdminKey();
  setToken("");
  try {
    await enterApp();
    clearAdminKey();
    return;
  } catch {
    if (saved) {
      setToken(saved);
      try {
        await enterApp();
        return;
      } catch {
        clearAdminKey();
      }
    }
    showAuth();
  }
}

boot();
