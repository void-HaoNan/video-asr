const $ = selector => document.querySelector(selector);
const MESSAGE_TIMEOUT_MS = 45000;
const CONSOLE_BASE = "http://127.0.0.1:8000/";
const CUSTOM_PRESET = "custom";
const PRESET_KEYS = ["asr", "asr_ocr", "ocr_vision", "interview", "full"];
const OPTION_KEYS = ["asr_enabled", "ocr_enabled", "vision_enabled", "diarization_enabled"];
const KEEPALIVE_PORT = "keepalive";
const STORAGE_KEYS = ["currentTaskId"];
const REPROCESS_STATUSES = new Set(["done", "failed", "interrupted", "awaiting_confirm"]);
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
const MISSING_SCRIPT_TEXT = "插件脚本未注入当前页面，请刷新页面后重试";
const VISION_CONSENT_REQUIRED = "请先勾选确认：画面语义转写会把视频抽帧上传到所配置的云端模型，并产生费用。";
const SETTINGS_UNAVAILABLE_TEXT = "尚未读取全局处理设置，请重新配对或稍后重试";
let currentVideo = null;
let currentTaskId = "";
let settingsLoaded = false;
let pairing = false;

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

function friendlyError(error) {
  const message = String((error && error.message) || "");
  if (/Could not establish connection|Receiving end does not exist|message port closed|Extension context invalidated/i.test(message)) {
    return "插件后台未响应，请重新打开插件后重试";
  }
  return message || "插件请求失败，请重试";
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
  const invalid = !settingsLoaded || !currentVideo || !enabled.length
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

async function call(message, timeoutMs = MESSAGE_TIMEOUT_MS) {
  let port = null;
  try {
    if (chrome.runtime && typeof chrome.runtime.connect === "function") {
      port = chrome.runtime.connect({name: KEEPALIVE_PORT});
    }
  } catch {
    port = null;
  }
  let timer = null;
  try {
    const response = await Promise.race([
      chrome.runtime.sendMessage(message),
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error(
          `插件后台响应超时（${Math.round(timeoutMs / 1000)} 秒）：请确认视频信息提取台已启动后重试`)), timeoutMs);
      }),
    ]);
    if (!response) throw new Error("插件后台未响应，请重新打开插件后重试");
    if (!response.ok) throw new Error(response.error || "本机服务请求失败");
    return response.result;
  } catch (error) {
    throw new Error(friendlyError(error));
  } finally {
    if (timer) clearTimeout(timer);
    if (port) {
      try {
        port.disconnect();
      } catch {
        // 端口已随弹窗关闭时无需再次处理。
      }
    }
  }
}

function globalSettings() {
  const value = options();
  const preset = $("#preset").value === CUSTOM_PRESET ? CUSTOM_PRESET : matchingPreset(value);
  return {task_preset: preset, ...value};
}

async function loadGlobalSettings() {
  try {
    const settings = await call({type: "GET_SETTINGS"});
    if (!settings || typeof settings !== "object") throw new Error("本机服务未返回全局处理设置");
    applyGlobalSettings(settings);
    settingsLoaded = true;
  } catch (error) {
    settingsLoaded = false;
    setStatus(friendlyError(error), "error");
  }
  updateSummary();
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
  if (canReprocess(result.status)) {
    setStatus("该视频已存在，未重复处理；可按新配置重新处理。");
    $("#reprocess").hidden = false;
    $("#reprocess").dataset.id = result.id;
    return;
  }
  setStatus(`该视频已在任务列表中（状态：${statusText(result.status)}），不会重复处理；请打开视频信息提取台查看进度。`);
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
      setStatus(friendlyError(error), "error");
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
      setStatus(friendlyError(error), "error");
    } finally {
      updateSummary();
    }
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
      $("#pairToken").value = "";
      setStatus("插件配对成功", "ok");
      await loadGlobalSettings();
    } catch (error) {
      setStatus(friendlyError(error), "error");
    } finally {
      pairing = false;
      $("#pair").disabled = false;
    }
  });
}

async function loadCurrentVideo() {
  currentVideo = null;
  let tab = null;
  try {
    [tab] = await chrome.tabs.query({active: true, currentWindow: true});
  } catch {
    $("#video").textContent = UNSUPPORTED_PAGE_TEXT;
    return;
  }
  if (tab && tab.url && !supportedUrl(tab.url)) {
    $("#video").textContent = UNSUPPORTED_PAGE_TEXT;
    return;
  }
  try {
    const info = await chrome.tabs.sendMessage(tab.id, {type: "GET_VIDEO_INFO"});
    if (!info || !info.url) {
      currentVideo = null;
      $("#video").textContent = UNSUPPORTED_PAGE_TEXT;
      return;
    }
    currentVideo = info;
    $("#video").textContent = info.title;
  } catch (error) {
    currentVideo = null;
    const message = String((error && error.message) || error || "");
    const missing = /Receiving end does not exist|Could not establish connection|message port closed/i.test(message);
    $("#video").textContent = missing ? MISSING_SCRIPT_TEXT : UNSUPPORTED_PAGE_TEXT;
  }
}

async function init() {
  bindEvents();
  clearBadge();
  populatePresets();
  updateSummary();
  let stored = {};
  try {
    stored = await chrome.storage.local.get(STORAGE_KEYS) || {};
  } catch {
    stored = {};
  }
  if (stored && stored.currentTaskId) currentTaskId = String(stored.currentTaskId);
  $("#openConsole").dataset.id = currentTaskId;
  await loadCurrentVideo();
  await loadGlobalSettings();
  updateSummary();
}

const ready = typeof document !== "undefined" ? init() : Promise.resolve();
if (typeof module !== "undefined") {
  module.exports = {
    MESSAGE_TIMEOUT_MS, CONSOLE_BASE, CUSTOM_PRESET, PRESET_KEYS, OPTION_KEYS,
    call, canReprocess, consoleUrl, statusText, friendlyError, setStatus,
    options, updateSummary, applyGlobalSettings, matchingPreset, syncOptionsFromPreset,
    syncPresetFromOptions, loadGlobalSettings, ready,
    needsVisionConsent, resetVisionConsent, supportedUrl,
  };
}
