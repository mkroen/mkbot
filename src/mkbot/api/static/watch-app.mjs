import { api, getToken, setToken } from "./api.mjs";
import { mountWatchView } from "./watch.mjs";

const authGate = document.getElementById("auth-gate");
const watchShell = document.getElementById("watch-shell");
const watchRoot = document.getElementById("watch-root");
const loginForm = document.getElementById("login-form");
const tokenInput = document.getElementById("token-input");
const authError = document.getElementById("auth-error");

let cleanup = null;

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
  setToken(tokenInput.value);
  try {
    await enterWatch();
    tokenInput.value = "";
  } catch (err) {
    setToken("");
    showAuth(err.message || "令牌验证失败");
  }
});

window.addEventListener("mkbot:unauthorized", () => {
  setToken("");
  showAuth("令牌无效或已失效，请重新输入");
});

if (getToken()) {
  enterWatch().catch(() => showAuth());
} else {
  showAuth();
}
