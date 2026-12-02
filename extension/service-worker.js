const SERVER = "http://127.0.0.1:8000";
// 元数据解析（yt-dlp）后端超时约 25 秒，取 40 秒留出排队与网络余量。
const TIMEOUT_MS = 40000;
const ERROR_TEXT = {
  timeout: "本机服务响应超时（40 秒），已取消本次等待；服务可能正在解析视频，请稍后重试",
  canceled: "请求已取消，本次等待已终止，请重新发起操作",
  network: "无法连接本机服务（127.0.0.1:8000），请确认视频信息提取台已启动",
  unpaired: "插件未配对或配对已失效，请重新配对",
  unknown: "本机服务请求失败，请稍后重试",
};

function detailText(detail) {
  if (detail === undefined || detail === null || detail === "") return "";
  if (Array.isArray(detail)) {
    return detail.map(item => {
      if (item && typeof item === "object") {
        const loc = Array.isArray(item.loc)
          ? item.loc.filter(part => part !== "body").join(".")
          : "";
        const message = item.msg || item.message || JSON.stringify(item);
        return loc ? `${loc}：${message}` : String(message);
      }
      return String(item);
    }).filter(Boolean).join("；");
  }
  if (typeof detail === "object") {
    return detail.msg || detail.message || JSON.stringify(detail);
  }
  return String(detail);
}

function httpError(status, detail) {
  const text = detailText(detail);
  if (text) return text;
  if (status === 401 || status === 403) return ERROR_TEXT.unpaired;
  return `本机服务返回错误（HTTP ${status}）`;
}

function mapError(error) {
  if (!error) return ERROR_TEXT.unknown;
  if (error.name === "AbortError" || error.name === "TimeoutError") return ERROR_TEXT.timeout;
  const message = String(error.message || "");
  if (error.name === "TypeError" || /Failed to fetch|NetworkError|fetch failed|Load failed/i.test(message)) {
    return ERROR_TEXT.network;
  }
  if (/abort/i.test(message)) return ERROR_TEXT.timeout;
  return message || ERROR_TEXT.unknown;
}

async function request(path, method, body, authenticate = true, timeoutMs = TIMEOUT_MS) {
  const controller = new AbortController();
  let timedOut = false;
  const timer = setTimeout(() => { timedOut = true; controller.abort(); }, timeoutMs);
  try {
    const stored = authenticate ? await chrome.storage.local.get("pairToken") : {};
    const headers = {"Content-Type": "application/json"};
    if (authenticate) headers.Authorization = `Bearer ${(stored && stored.pairToken) || ""}`;
    const requestInit = {method, headers, signal: controller.signal};
    if (method !== "GET" && method !== "HEAD") {
      requestInit.body = JSON.stringify(body || {});
    }
    const response = await fetch(SERVER + path, requestInit);
    const result = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = new Error(httpError(response.status, result.detail));
      error.status = response.status;
      throw error;
    }
    return result;
  } catch (error) {
    if (error && error.name === "AbortError") {
      throw new Error(timedOut ? ERROR_TEXT.timeout : ERROR_TEXT.canceled);
    }
    const mapped = new Error(mapError(error));
    if (error && error.status) mapped.status = error.status;
    throw mapped;
  } finally {
    clearTimeout(timer);
  }
}

async function handle(message) {
  if (message.type === "PAIR") {
    const result = await request("/api/extension/pair", "POST", {token: message.token}, false);
    await chrome.storage.local.set({pairToken: message.token});
    return result;
  }
  if (message.type === "GET_SETTINGS") {
    return await request("/api/settings", "GET");
  }
  if (message.type === "PUT_SETTINGS") {
    return await request("/api/settings", "PUT", {values: message.values || {}});
  }
  if (message.type === "SUBMIT_VIDEO") {
    return await request("/api/videos", "POST", {url: message.url, ...message.options});
  }
  if (message.type === "REPROCESS_VIDEO") {
    return await request(`/api/videos/${encodeURIComponent(message.id)}/reprocess`, "POST", message.options);
  }
  throw new Error("未知操作");
}

function setBadge(text) {
  try {
    if (!chrome.action || typeof chrome.action.setBadgeText !== "function") return;
    const pending = chrome.action.setBadgeText({text});
    if (pending && typeof pending.catch === "function") pending.catch(() => {});
  } catch {
    // 徽标只是辅助提示，失败不得影响消息回复。
  }
}

function registerKeepAlive() {
  if (typeof chrome === "undefined" || !chrome.runtime || !chrome.runtime.onConnect) return;
  chrome.runtime.onConnect.addListener(port => {
    if (!port || port.name !== "keepalive") return;
    if (port.onDisconnect && typeof port.onDisconnect.addListener === "function") {
      port.onDisconnect.addListener(() => {});
    }
  });
}

if (typeof module !== "undefined") {
  module.exports = {
    SERVER, TIMEOUT_MS, ERROR_TEXT, detailText, httpError, mapError, request, handle,
    setBadge, registerKeepAlive,
  };
}

if (typeof chrome !== "undefined" && chrome.runtime && chrome.runtime.onMessage) {
  chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
    (async () => {
      try {
        const result = await handle(message);
        setBadge("OK");
        sendResponse({ok: true, result});
      } catch (error) {
        setBadge("ERR");
        const reply = {ok: false, error: mapError(error)};
        if (error && error.status) reply.status = error.status;
        sendResponse(reply);
      }
    })();
    return true;
  });
  registerKeepAlive();
}
