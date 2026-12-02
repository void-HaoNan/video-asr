const $ = selector => document.querySelector(selector);
const MESSAGE_TIMEOUT_MS = 45000;
// 标签页探测只走本机浏览器进程，3 秒足够；超时按未注入处理，避免弹窗一直卡在加载态。
const TAB_TIMEOUT_MS = 3000;
const CONSOLE_BASE = "http://127.0.0.1:8000/";
const CUSTOM_PRESET = "custom";
const PRESET_KEYS = ["asr", "asr_ocr", "ocr_vision", "interview", "full"];
const OPTION_KEYS = ["asr_enabled", "ocr_enabled", "vision_enabled", "diarization_enabled"];
const KEEPALIVE_PORT = "keepalive";
const STORAGE_KEYS = ["currentTaskId"];
const REPROCESS_STATUSES = new Set(["done", "failed", "interrupted", "awaiting_confirm"]);
const ACTIVE_STATUSES = new Set(["pending", "downloading", "processing"]);
const STATUS_TEXT = {
  pending: "排队中",
  downloading: "下载中",
  processing: "处理中",
  paused: "已暂停",
  done: "已完成",
  failed: "失败",
  interrupted: "已中断",
  awaiting_confirm: "等待确认",
};
const SUPPORTED_HOSTS = [
  "bilibili.com", "b23.tv", "bili2233.cn",
  "douyin.com", "iesdouyin.com",
  "youtube.com", "youtu.be", "youtube-nocookie.com",
];
const UNSUPPORTED_PAGE_TEXT = "当前页面不是支持的视频详情页（支持 B站 / 抖音 / YouTube）";
const VIDEO_LOADING_TEXT = "正在读取当前视频…";
const MISSING_SCRIPT_TEXT = "插件脚本未注入当前页面，请刷新页面后重试";
const VISION_CONSENT_REQUIRED = "请先勾选确认：画面语义转写会把视频抽帧上传到所配置的云端模型，并产生费用。本次处理方式将保存为全局默认设置。";
const SETTINGS_UNAVAILABLE_TEXT = "尚未读取全局处理设置，请重新配对或稍后重试";
const SETTINGS_LOADING_TEXT = "正在读取全局处理设置…";
const SETTINGS_EMPTY_TEXT = "本机服务未返回全局处理设置";
const CHANNEL_ERROR_PATTERN = /Could not establish connection|Receiving end does not exist|message port closed|Extension context invalidated/i;
const UNPAIRED_PATTERN = /未配对|配对已失效|配对码无效|配对码已被使用/;
// 只有幂等读取与按来源去重的创建允许自动重连重试；一次性码与有副作用的写入绝不重试。
const AUTO_RETRY_TYPES = new Set(["GET_SETTINGS", "SUBMIT_VIDEO"]);
let currentVideo = null;
let currentTaskId = "";
let settingsLoaded = false;
let settingsLoading = false;
let settingsGeneration = 0;
let pairing = false;
let pairingRequired = false;
const pendingSubmissions = new Map();
const recoveredSubmissions = new WeakSet();

function presetTable() {
  return typeof VideoPresets === "object" && VideoPresets ? VideoPresets : {};
}

function presetKeys() {
  const table = presetTable();
  const known = PRESET_KEYS.filter(key => table[key] && table[key].options);
  if (known.length) return known;
  return Object.keys(table).filter(key => key !== CUSTOM_PRESET && table[key] && table[key].options);
}

function presetTitle(key) {
  if (key === CUSTOM_PRESET) return (presetTable()[CUSTOM_PRESET] || {}).title || "自定义";
  return (presetTable()[key] || {}).title || key;
}

function optionsForPreset(key) {
  if (key === CUSTOM_PRESET) return null;
  const preset = presetTable()[key];
  if (!preset || !preset.options) return null;
  const value = {};
  for (const option of OPTION_KEYS) value[option] = Boolean(preset.options[option]);
  return value;
}

function checkboxOptions() {
  const value = {};
  value.asr_enabled = $("#asr").checked;
  value.ocr_enabled = $("#ocr").checked;
  value.vision_enabled = $("#vision").checked;
  value.diarization_enabled = $("#diarization").checked;
  return value;
}

function options() {
  return optionsForPreset($("#preset").value) || checkboxOptions();
}

function sameOptions(left, right) {
  return OPTION_KEYS.every(key => Boolean(left[key]) === Boolean(right[key]));
}

function matchingPreset(value) {
  for (const key of presetKeys()) {
    const preset = optionsForPreset(key);
    if (preset && sameOptions(preset, value)) return key;
  }
  return CUSTOM_PRESET;
}

function setCheckboxes(value) {
  $("#asr").checked = Boolean(value.asr_enabled);
  $("#ocr").checked = Boolean(value.ocr_enabled);
  $("#vision").checked = Boolean(value.vision_enabled);
  $("#diarization").checked = Boolean(value.diarization_enabled);
}

function syncOptionsFromPreset() {
  const value = optionsForPreset($("#preset").value);
  if (value) setCheckboxes(value);
  updateSummary();
}

function syncPresetFromOptions() {
  $("#preset").value = matchingPreset(checkboxOptions());
  updateSummary();
}

function applyGlobalSettings(settings) {
  const source = settings || {};
  const value = {};
  for (const option of OPTION_KEYS) value[option] = Boolean(source[option]);
  setCheckboxes(value);
  const requested = String(source.task_preset || "");
  const requestedOptions = optionsForPreset(requested);
  if (requested === CUSTOM_PRESET) {
    $("#preset").value = CUSTOM_PRESET;
  } else if (requestedOptions && sameOptions(requestedOptions, value)) {
    $("#preset").value = requested;
  } else {
    $("#preset").value = matchingPreset(value);
  }
}

function consoleUrl(id) {
  return id ? `${CONSOLE_BASE}?vid=${encodeURIComponent(id)}` : CONSOLE_BASE;
}

function canReprocess(status) {
  return REPROCESS_STATUSES.has(String(status || ""));
}

function statusText(status) {
  return STATUS_TEXT[status] || (status ? String(status) : "未知");
}

function isChannelError(error) {
  if (!error) return false;
  if (error.channel === true) return true;
  return CHANNEL_ERROR_PATTERN.test(String(error.message || error));
}

function friendlyError(error) {
  const message = String((error && error.message) || "");
  if (isChannelError(error)) {
    return "插件后台未响应，请重新打开插件后重试";
  }
  return message || "插件请求失败，请重试";
}

function isUnpairedError(error) {
  if (!error) return false;
  // 只有真实的未配对/鉴权错误才进入配对态：普通跨站 403（如“跨站请求被拒绝”）
  // 必须按普通失败展示，不能误判成配对失效。
  if (error.status === 401) return true;
  return UNPAIRED_PATTERN.test(String(error.message || error));
}

function pairingHint(message) {
  const base = String(message || "")
    .replace(/[，,。]?请重新配对。?$/, "")
    .replace(/[。.]$/, "");
  const text = base || "插件未配对或配对已失效";
  return `${text}。请在下方输入新配对码并点击“配对”。`;
}

function requirePairing(message) {
  pairingRequired = true;
  const details = $("#pairing");
  if (details) details.open = true;
  const note = $("#pairStatus");
  if (note) {
    note.hidden = false;
    note.textContent = pairingHint(message);
  }
  setStatus(message || "插件未配对或配对已失效，请重新配对", "error");
  updateSummary();
}

function clearPairingRequirement() {
  pairingRequired = false;
  const details = $("#pairing");
  if (details) details.open = false;
  const note = $("#pairStatus");
  if (note) {
    note.hidden = true;
    note.textContent = "";
  }
}

function channelFailure(message) {
  const error = new Error(message);
  error.channel = true;
  return error;
}

function timeoutFailure(message) {
  const error = new Error(message);
  error.timeout = true;
  return error;
}

function normalizeFailure(error) {
  const wrapped = new Error(friendlyError(error));
  if (isChannelError(error)) wrapped.channel = true;
  if (error && error.timeout) wrapped.timeout = true;
  if (error && error.status) wrapped.status = error.status;
  return wrapped;
}

function withTimeout(promise, timeoutMs, message) {
  let timer = null;
  const guard = new Promise((_, reject) => {
    timer = setTimeout(() => reject(timeoutFailure(message)), timeoutMs);
  });
  return Promise.race([Promise.resolve(promise), guard]).finally(() => {
    if (timer) clearTimeout(timer);
  });
}

function setStatus(text, tone = "info") {
  const node = $("#status");
  node.textContent = text;
  node.dataset.tone = tone;
  return text;
}

function needsVisionConsent(value) {
  return Boolean(value.vision_enabled) && !$("#visionConsent").checked;
}

function resetVisionConsent() {
  $("#visionConsent").checked = false;
}

function supportedUrl(raw) {
  let host;
  try {
    host = new URL(raw).hostname.toLowerCase();
  } catch {
    return false;
  }
  return SUPPORTED_HOSTS.some(suffix => host === suffix || host.endsWith("." + suffix));
}

function updateSummary() {
  const value = options();
  const enabled = [value.asr_enabled && "字幕转写", value.ocr_enabled && "画面文字转写",
    value.vision_enabled && "画面语义转写", value.diarization_enabled && "说话人分离"].filter(Boolean);
  const cost = value.vision_enabled ? "高" : value.ocr_enabled || value.diarization_enabled ? "中" : "低";
  $("#summary").textContent = `${enabled.join(" · ") || "未选择处理项"}｜成本 ${cost}`;
  $("#custom").hidden = $("#preset").value !== CUSTOM_PRESET;
  $("#cloud").hidden = !value.vision_enabled;
  $("#preset").disabled = !settingsLoaded;
  $("#asr").disabled = !settingsLoaded;
  $("#ocr").disabled = !settingsLoaded;
  $("#vision").disabled = !settingsLoaded;
  $("#diarization").disabled = !settingsLoaded || !value.asr_enabled;
  const invalid = !settingsLoaded || !currentVideo || !enabled.length || pairingRequired
    || (value.diarization_enabled && !value.asr_enabled)
    || needsVisionConsent(value);
  $("#process").disabled = invalid;
  $("#reprocess").disabled = invalid;
}

function clearBadge() {
  try {
    if (chrome.action && typeof chrome.action.setBadgeText === "function") {
      const pending = chrome.action.setBadgeText({text: ""});
      if (pending && typeof pending.catch === "function") pending.catch(() => {});
    }
  } catch {
    // 徽标只是辅助提示，失败不影响弹窗。
  }
}

function openKeepAlivePort() {
  try {
    if (chrome.runtime && typeof chrome.runtime.connect === "function") {
      return chrome.runtime.connect({name: KEEPALIVE_PORT});
    }
  } catch {
    // 无法建立保活端口时仍然尝试发送消息。
  }
  return null;
}

function sendOnce(message, timeoutMs) {
  const port = openKeepAlivePort();
  let timer = null;
  return new Promise((resolve, reject) => {
    let settled = false;
    const finish = (settle, value) => {
      if (settled) return;
      settled = true;
      if (timer) {
        clearTimeout(timer);
        timer = null;
      }
      settle(value);
    };
    const fail = error => finish(reject, error);
    if (port && port.onDisconnect && typeof port.onDisconnect.addListener === "function") {
      try {
        port.onDisconnect.addListener(() => {
          let detail = "";
          try {
            const lastError = chrome.runtime && chrome.runtime.lastError;
            detail = String((lastError && lastError.message) || "");
          } catch {
            detail = "";
          }
          fail(channelFailure(
            `插件后台连接已断开（${detail || "message port closed"}）`));
        });
      } catch {
        // 端口已关闭时不再注册。
      }
    }
    timer = setTimeout(() => fail(timeoutFailure(
      `插件后台响应超时（${Math.round(timeoutMs / 1000)} 秒）：请确认视频信息提取台已启动后重试`)), timeoutMs);
    let request = null;
    try {
      request = chrome.runtime.sendMessage(message);
    } catch (error) {
      fail(error);
      return;
    }
    Promise.resolve(request).then(value => finish(resolve, value), fail);
  }).finally(() => {
    if (port) {
      try {
        port.disconnect();
      } catch {
        // 端口已随弹窗关闭时无需再次处理。
      }
    }
  });
}

async function callOnce(message, timeoutMs) {
  try {
    const response = await sendOnce(message, timeoutMs);
    if (!response) throw new Error("插件后台未响应，请重新打开插件后重试");
    if (!response.ok) {
      const error = new Error(response.error || "本机服务请求失败");
      if (response.status) error.status = response.status;
      throw error;
    }
    return response.result;
  } catch (error) {
    throw normalizeFailure(error);
  }
}

function autoRetryable(message) {
  return Boolean(message) && AUTO_RETRY_TYPES.has(message.type);
}

async function callWithRetry(message, timeoutMs) {
  try {
    return await callOnce(message, timeoutMs);
  } catch (error) {
    if (!autoRetryable(message) || !isChannelError(error)) throw error;
    const recovered = await callOnce(message, timeoutMs);
    if (message.type === "SUBMIT_VIDEO" && recovered && typeof recovered === "object") {
      recoveredSubmissions.add(recovered);
    }
    return recovered;
  }
}

function submissionSource(message) {
  return String((message && (message.url || message.source)) || "");
}

async function call(message, timeoutMs = MESSAGE_TIMEOUT_MS) {
  if (!message || message.type !== "SUBMIT_VIDEO") {
    return callWithRetry(message, timeoutMs);
  }
  const source = submissionSource(message);
  const pending = pendingSubmissions.get(source);
  if (pending) return pending;
  const task = callWithRetry(message, timeoutMs);
  pendingSubmissions.set(source, task);
  try {
    return await task;
  } finally {
    pendingSubmissions.delete(source);
  }
}

function globalSettings() {
  const value = options();
  const preset = $("#preset").value === CUSTOM_PRESET ? CUSTOM_PRESET : matchingPreset(value);
  return {task_preset: preset, ...value};
}

function clearLoadingStatus() {
  if ($("#status").textContent === SETTINGS_LOADING_TEXT) setStatus("");
}

async function loadGlobalSettings(options) {
  const force = Boolean(options && options.force);
  // 配对成功必须发起一次新读取；在途读取以代次区分，旧响应不得回写新状态。
  if (settingsLoading && !force) return settingsLoaded;
  const generation = ++settingsGeneration;
  settingsLoading = true;
  setStatus(SETTINGS_LOADING_TEXT);
  $("#retrySettings").hidden = true;
  try {
    const settings = await call({type: "GET_SETTINGS"});
    if (generation !== settingsGeneration) return settingsLoaded;
    if (!settings || typeof settings !== "object") throw new Error(SETTINGS_EMPTY_TEXT);
    applyGlobalSettings(settings);
    settingsLoaded = true;
    clearPairingRequirement();
    clearLoadingStatus();
  } catch (error) {
    if (generation !== settingsGeneration) return settingsLoaded;
    settingsLoaded = false;
    const message = friendlyError(error);
    if (isUnpairedError(error)) requirePairing(message);
    else setStatus(message, "error");
  } finally {
    if (generation === settingsGeneration) {
      settingsLoading = false;
      $("#retrySettings").hidden = settingsLoaded;
      updateSummary();
    }
  }
  return settingsLoaded;
}

async function rememberTask(id) {
  if (!id) return;
  currentTaskId = String(id);
  $("#openConsole").dataset.id = currentTaskId;
  try {
    await chrome.storage.local.set({currentTaskId});
  } catch {
    // 存储失败不阻断当前操作。
  }
}

async function showReused(result) {
  await rememberTask(result.id);
  const status = String(result.status || "");
  const recovered = recoveredSubmissions.delete(result);
  if (canReprocess(status)) {
    // 自动重连回来也可能命中已结束的旧任务，此时不能当成本次提交成功。
    setStatus("该视频已存在，未重复处理；可按新配置重新处理。");
    $("#reprocess").hidden = false;
    $("#reprocess").dataset.id = result.id;
    return;
  }
  if (recovered && ACTIVE_STATUSES.has(status)) {
    setStatus(`已提交任务 ${result.id}（状态：${statusText(status)}），可关闭插件，本机继续处理。`, "ok");
  } else {
    setStatus(`该视频已在任务列表中（状态：${statusText(status)}），不会重复处理；请打开视频信息提取台查看进度。`);
  }
  $("#reprocess").hidden = true;
  $("#reprocess").dataset.id = "";
}

function populatePresets() {
  const keys = presetKeys();
  const optionsHtml = keys.map(key => `<option value="${key}">${presetTitle(key)}</option>`);
  optionsHtml.push(`<option value="${CUSTOM_PRESET}">${presetTitle(CUSTOM_PRESET)}</option>`);
  $("#preset").innerHTML = optionsHtml.join("");
  $("#preset").value = keys[0] || CUSTOM_PRESET;
}

function bindEvents() {
  $("#preset").addEventListener("change", syncOptionsFromPreset);
  $("#asr").addEventListener("change", () => {
    if (!$("#asr").checked) $("#diarization").checked = false;
    syncPresetFromOptions();
  });
  for (const selector of ["#ocr", "#vision", "#diarization"]) {
    $(selector).addEventListener("change", syncPresetFromOptions);
  }
  $("#visionConsent").addEventListener("change", updateSummary);

  $("#process").addEventListener("click", async () => {
    const selected = options();
    if (!settingsLoaded) {
      setStatus(SETTINGS_UNAVAILABLE_TEXT, "error");
      return;
    }
    if (!currentVideo) {
      setStatus(UNSUPPORTED_PAGE_TEXT, "error");
      return;
    }
    if (needsVisionConsent(selected)) {
      setStatus(VISION_CONSENT_REQUIRED, "error");
      return;
    }
    $("#process").disabled = true;
    $("#reprocess").hidden = true;
    setStatus("正在提交…");
    try {
      await call({type: "PUT_SETTINGS", values: globalSettings()});
      const result = await call({type: "SUBMIT_VIDEO", url: currentVideo.url});
      resetVisionConsent();
      if (result.reused) {
        await showReused(result);
      } else {
        await rememberTask(result.id);
        setStatus(`已提交任务 ${result.id}，可关闭插件，本机继续处理。`, "ok");
        $("#reprocess").hidden = true;
        $("#reprocess").dataset.id = "";
      }
    } catch (error) {
      const message = friendlyError(error);
      if (isUnpairedError(error)) requirePairing(message);
      else setStatus(message, "error");
    } finally {
      updateSummary();
    }
  });

  $("#reprocess").addEventListener("click", async () => {
    const selected = options();
    if (!settingsLoaded) {
      setStatus(SETTINGS_UNAVAILABLE_TEXT, "error");
      return;
    }
    if (needsVisionConsent(selected)) {
      setStatus(VISION_CONSENT_REQUIRED, "error");
      return;
    }
    $("#reprocess").disabled = true;
    try {
      const id = $("#reprocess").dataset.id;
      const result = await call({type: "REPROCESS_VIDEO", id, options: selected});
      const next = result.id || id;
      resetVisionConsent();
      await rememberTask(next);
      setStatus(`已开始重新处理任务 ${next}`, "ok");
      $("#reprocess").hidden = true;
    } catch (error) {
      const message = friendlyError(error);
      if (isUnpairedError(error)) requirePairing(message);
      else setStatus(message, "error");
    } finally {
      updateSummary();
    }
  });

  $("#retrySettings").addEventListener("click", async () => {
    await loadGlobalSettings();
  });

  $("#openConsole").addEventListener("click", () => {
    chrome.tabs.create({url: consoleUrl(currentTaskId)});
  });
  $("#openConsolePair").addEventListener("click", () => {
    chrome.tabs.create({url: consoleUrl("")});
  });

  $("#pair").addEventListener("click", async () => {
    if (pairing) return;
    const token = $("#pairToken").value.trim();
    if (!token) return;
    pairing = true;
    $("#pair").disabled = true;
    try {
      await call({type: "PAIR", token});
      clearPairingRequirement();
      $("#pairToken").value = "";
      await loadGlobalSettings({force: true});
      if (settingsLoaded) setStatus("插件配对成功", "ok");
    } catch (error) {
      const message = friendlyError(error);
      if (isUnpairedError(error)) requirePairing(message);
      else setStatus(message, "error");
    } finally {
      pairing = false;
      $("#pair").disabled = false;
    }
  });
}

async function loadCurrentVideo() {
  currentVideo = null;
  $("#video").textContent = VIDEO_LOADING_TEXT;
  let tab = null;
  try {
    const tabs = await withTimeout(
      chrome.tabs.query({active: true, currentWindow: true}),
      TAB_TIMEOUT_MS,
      "读取当前标签页超时",
    );
    tab = tabs && tabs[0] ? tabs[0] : null;
  } catch {
    $("#video").textContent = MISSING_SCRIPT_TEXT;
    updateSummary();
    return;
  }
  if (tab && tab.url && !supportedUrl(tab.url)) {
    $("#video").textContent = UNSUPPORTED_PAGE_TEXT;
    updateSummary();
    return;
  }
  try {
    const info = await withTimeout(
      chrome.tabs.sendMessage(tab.id, {type: "GET_VIDEO_INFO"}),
      TAB_TIMEOUT_MS,
      "读取页面视频信息超时",
    );
    if (!info || !info.url) {
      currentVideo = null;
      $("#video").textContent = UNSUPPORTED_PAGE_TEXT;
      return;
    }
    currentVideo = info;
    $("#video").textContent = info.title;
  } catch (error) {
    currentVideo = null;
    const missing = Boolean(error && error.timeout) || isChannelError(error);
    $("#video").textContent = missing ? MISSING_SCRIPT_TEXT : UNSUPPORTED_PAGE_TEXT;
  } finally {
    updateSummary();
  }
}

async function restoreTaskId() {
  let stored = {};
  try {
    stored = await chrome.storage.local.get(STORAGE_KEYS) || {};
  } catch {
    stored = {};
  }
  if (stored && stored.currentTaskId) currentTaskId = String(stored.currentTaskId);
  $("#openConsole").dataset.id = currentTaskId;
}

function reportInitFailure(error) {
  try {
    setStatus(friendlyError(error), "error");
    $("#retrySettings").hidden = false;
  } catch {
    // 初始化失败时同样不得留下未处理异常。
  }
  return null;
}

async function init() {
  bindEvents();
  clearBadge();
  populatePresets();
  $("#retrySettings").hidden = true;
  $("#pairStatus").hidden = true;
  $("#pairing").open = false;
  updateSummary();
  await Promise.all([loadGlobalSettings(), loadCurrentVideo(), restoreTaskId()]);
  updateSummary();
}

const ready = typeof document !== "undefined" ? init().catch(reportInitFailure) : Promise.resolve();
if (typeof module !== "undefined") {
  module.exports = {
    MESSAGE_TIMEOUT_MS, TAB_TIMEOUT_MS, CONSOLE_BASE, CUSTOM_PRESET, PRESET_KEYS, OPTION_KEYS,
    SETTINGS_LOADING_TEXT, AUTO_RETRY_TYPES,
    call, canReprocess, consoleUrl, statusText, friendlyError, isChannelError, setStatus,
    options, updateSummary, applyGlobalSettings, matchingPreset, syncOptionsFromPreset,
    syncPresetFromOptions, loadGlobalSettings, loadCurrentVideo, withTimeout, ready,
    needsVisionConsent, resetVisionConsent, supportedUrl,
  };
}
