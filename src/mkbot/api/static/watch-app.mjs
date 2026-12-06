import { api, getToken, setToken } from "./api.mjs";
import { mountWatchView } from "./watch.mjs";

const WATCH_STORAGE_KEY = "mkbot_watch_password";
const authGate = document.getElementById("auth-gate");
const watchShell = document.getElementById("watch-shell");
const watchRoot = document.getElementById("watch-root");
const loginForm = document.getElementById("login-form");
const tokenInput = document.getElementById("token-input");
const authError = document.getElementById("auth-error");

let cleanup = null;

function savedWatchKey() {
  return getToken() || localStorage.getItem(WATCH_STORAGE_KEY) || "";
}

function clearWatchKey() {
  setToken("");
  localStorage.removeItem(WATCH_STORAGE_KEY);
}

function showAuth(message = "") {
  if (cleanup) {
    cleanup();
    cleanup = null;
  }
  watchShell.classList.add("hidden");
  authGate.classList.remove("hidden");
  if (message) {
    authError.textContent = message;
    authError.classList.remove("hidden");
  } else {
    authError.classList.add("hidden");
  }
}

async function enterWatch() {
  await api("/api/live?limit=5");
  authGate.classList.add("hidden");
  watchShell.classList.remove("hidden");
  if (cleanup) cleanup();
  cleanup = mountWatchView(watchRoot, { standalone: true });
}

loginForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const val = tokenInput.value.trim();
  setToken(val);
  try {
    await enterWatch();
    localStorage.setItem(WATCH_STORAGE_KEY, val);
    tokenInput.value = "";
  } catch (err) {
    clearWatchKey();
    showAuth(err.message || "密码验证失败");
  }
});

window.addEventListener("mkbot:unauthorized", () => {
  const wasLoggedIn = !watchShell.classList.contains("hidden");
  clearWatchKey();
  if (wasLoggedIn) showAuth("密码无效或已更改，请重新输入");
});

const initial = savedWatchKey();
if (initial) {
  setToken(initial);
  enterWatch().catch(() => {
    clearWatchKey();
    enterWatch().catch(() => showAuth());
  });
} else {
  enterWatch().catch(() => showAuth());
}
