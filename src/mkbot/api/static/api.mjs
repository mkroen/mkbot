const TOKEN_KEY = "mkbot_admin_token";
const LEGACY_KEYS = ["mkbot_admin_password", "mkbot_watch_password"];
const blobCache = new Map();
let authRequired = true;

export function getToken() {
  return sessionStorage.getItem(TOKEN_KEY) || "";
}

export function setToken(value) {
  if (value) sessionStorage.setItem(TOKEN_KEY, value.trim());
  else sessionStorage.removeItem(TOKEN_KEY);
}

export function isAuthRequired() {
  return authRequired;
}

export function clearStoredCredentials() {
  setToken("");
  for (const key of LEGACY_KEYS) {
    try {
      localStorage.removeItem(key);
    } catch { /* ignore */ }
  }
}

export async function detectAuthMode() {
  try {
    const res = await fetch("/healthz", { credentials: "same-origin" });
    if (res.ok) {
      const data = await res.json();
      authRequired = data?.auth_required !== false;
      if (!authRequired) clearStoredCredentials();
      return authRequired;
    }
  } catch { /* fallback to default auth required */ }
  authRequired = true;
  return true;
}

export function clearBlobCache() {
  for (const url of blobCache.values()) URL.revokeObjectURL(url);
  blobCache.clear();
}

export async function api(path, options = {}) {
  const headers = new Headers(options.headers || {});
  const token = authRequired ? getToken() : "";
  if (token) headers.set("Authorization", `Bearer ${token}`);
  let body = options.body;
  if (body && !(body instanceof Uint8Array) && !(body instanceof ArrayBuffer) && !(body instanceof Blob) && typeof body !== "string") {
    headers.set("Content-Type", "application/json");
    body = JSON.stringify(body);
  }
  const res = await fetch(path, { credentials: "same-origin", ...options, headers, body });
  if (res.status === 401) {
    if (authRequired) window.dispatchEvent(new CustomEvent("mkbot:unauthorized"));
    throw new Error("管理令牌无效或已过期");
  }
  if (!res.ok) {
    let detail = `请求失败 (${res.status})`;
    try {
      const payload = await res.json();
      if (payload?.detail) detail = typeof payload.detail === "string" ? payload.detail : JSON.stringify(payload.detail);
    } catch { /* ignore */ }
    throw new Error(detail);
  }
  if (res.status === 204) return null;
  const ctype = res.headers.get("content-type") || "";
  if (ctype.includes("application/json")) return res.json();
  return res;
}

export async function fetchBlobUrl(path, { cacheKey = path } = {}) {
  if (cacheKey && blobCache.has(cacheKey)) return blobCache.get(cacheKey);
  const res = await api(path);
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  if (cacheKey) blobCache.set(cacheKey, url);
  return url;
}

export function toast(message, isError = false) {
  const root = document.getElementById("toast-root");
  if (!root) return;
  const el = document.createElement("div");
  el.className = isError ? "toast error" : "toast";
  el.textContent = message;
  root.appendChild(el);
  setTimeout(() => el.remove(), 3600);
}

export function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, val] of Object.entries(attrs || {})) {
    if (val === null || val === undefined || val === false) continue;
    if (key === "class") el.className = val;
    else if (key.startsWith("on") && typeof val === "function") {
      el.addEventListener(key.slice(2).toLowerCase(), val);
    } else if (key === "value" && ("value" in el)) {
      el.value = String(val);
    } else if (key === "checked" && ("checked" in el)) {
      el.checked = Boolean(val);
    } else if (val === true) {
      el.setAttribute(key, "");
    } else {
      el.setAttribute(key, String(val));
    }
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    el.appendChild(typeof child === "string" || typeof child === "number" ? document.createTextNode(String(child)) : child);
  }
  return el;
}

export function fmtTime(iso) {
  if (!iso) return "";
  try {
    return new Date(iso).toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return String(iso);
  }
}

export function fmtBytes(bytes) {
  if (!bytes) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function newId() {
  if (crypto?.randomUUID) return crypto.randomUUID();
  return `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}
