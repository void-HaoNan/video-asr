# -*- coding: utf-8 -*-
"""前端状态行为测试：真实执行 web/app.js + 最小 DOM 夹具（Node 内置能力）。

不引入 npm 依赖：用 Node 的 vm 在沙箱里加载生产脚本，DOM 夹具只实现
app.js 用到的查询/节点/事件最小子集；fetch、EventSource、定时器全部替身，
不联网、不读写真实数据。每个场景在独立 Node 进程中运行，状态互不影响。
场景可通过 argv[4] 传入 {"search": "?vid=…", "items": [...]} 模拟首屏地址与任务列表。

几何场景（如 transcript_geometry）可注入滚动视口、缓冲与行高，验证首/末段居中和滚动边界；
真实像素、浏览器重排时序与播放跟随仍无法由本夹具替代，相关限制在报告中说明。
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_JS = os.path.join(ROOT, "web", "app.js")
NODE = shutil.which("node")

HARNESS_JS = r"""'use strict';
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const appPath = process.argv[2];
const scenarioName = process.argv[3];
const config = JSON.parse(process.argv[4] || '{}');
let listItems = config.items || [];
const location = { search: config.search || '', href: 'http://127.0.0.1:8000/' + (config.search || '') };
const requests = [];
const requestDetails = [];
const appSource = fs.readFileSync(appPath, 'utf8');
const presetPath = path.join(path.dirname(appPath), '..', 'extension', 'presets.js');
const presetSource = fs.readFileSync(presetPath, 'utf8');
const htmlSource = fs.readFileSync(path.join(path.dirname(appPath), 'index.html'), 'utf8');

const camel = s => s.replace(/-([a-z])/g, (_, c) => c.toUpperCase());
const VOID = new Set(['img', 'input', 'br', 'hr', 'meta', 'link', 'source', 'use', 'path',
  'circle', 'rect', 'line', 'polyline', 'polygon', 'stop', 'area', 'base', 'col', 'embed',
  'param', 'track', 'wbr']);

class ClassList {
  constructor(el) { this.el = el; }
  add(...names) { names.forEach(n => this.el._classes.add(String(n))); }
  remove(...names) { names.forEach(n => this.el._classes.delete(String(n))); }
  contains(name) { return this.el._classes.has(String(name)); }
  toggle(name, force) {
    const has = this.contains(name);
    const want = force === undefined ? !has : !!force;
    if (want) this.add(name); else this.remove(name);
    return want;
  }
}

class El {
  constructor(tag) {
    this._tag = String(tag || 'div').toLowerCase();
    this.tagName = this._tag.toUpperCase();
    this._classes = new Set();
    this._nodes = [];
    this.attrs = {};
    this.dataset = {};
    this.classList = new ClassList(this);
    this.style = {
      _p: {},
      setProperty(k, v) { this._p[k] = String(v); },
      getPropertyValue(k) { return this._p[k] || ''; }
    };
    this.parentNode = null;
    this.ownerDocument = null;
    this.hidden = false;
    this.value = '';
    this.checked = false;
    this.disabled = false;
    this.scrollTop = 0;
    this.scrollLeft = 0;
    this.clientHeight = 600;
    this.clientWidth = 800;
    this.readyState = 0;
    this.src = '';
    this.tabIndex = 0;
    this.currentTime = 0;
    this.paused = true;
    this.seeking = false;
    this._listeners = {};
  }
  get className() { return [...this._classes].join(' '); }
  set className(v) { this._classes = new Set(String(v || '').split(/\s+/).filter(Boolean)); }
  get id() { return this.attrs.id || ''; }
  set id(v) {
    this.attrs.id = String(v);
    if (this.ownerDocument && this.ownerDocument._ids) {
      this.ownerDocument._ids.set(String(v), this);
    }
  }
  get firstChild() { return this._nodes.length ? this._nodes[0] : null; }
  get children() { return this._nodes.filter(n => typeof n !== 'string'); }
  get textContent() {
    return this._nodes.map(n => typeof n === 'string' ? n : n.textContent).join('');
  }
  set textContent(v) { this._nodes = [String(v)]; }
  get innerHTML() { return serialize(this); }
  set innerHTML(v) { this._nodes = []; parseFragment(String(v), this); }
  setAttribute(name, value) {
    name = String(name);
    const v = value === undefined || value === null ? '' : String(value);
    this.attrs[name] = v;
    if (name === 'id') this.id = v;
    else if (name === 'class') this.className = v;
    else if (name === 'hidden') this.hidden = true;
    else if (name === 'disabled') this.disabled = true;
    else if (name === 'checked') this.checked = true;
    else if (name === 'value') this.value = v;
    else if (name.startsWith('data-')) this.dataset[camel(name.slice(5))] = v;
  }
  getAttribute(name) {
    if (name === 'class') return this.className || null;
    return Object.prototype.hasOwnProperty.call(this.attrs, name) ? this.attrs[name] : null;
  }
  removeAttribute(name) {
    delete this.attrs[name];
    if (name === 'id' && this.ownerDocument && this.ownerDocument._ids) {
      this.ownerDocument._ids.delete(this.id);
    }
    if (name === 'hidden') this.hidden = false;
    if (name === 'disabled') this.disabled = false;
    if (name === 'src') this.src = '';
    if (name.startsWith('data-')) delete this.dataset[camel(name.slice(5))];
  }
  hasAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attrs, name); }
  appendChild(node) {
    if (typeof node === 'string') { this._nodes.push(node); return node; }
    node.parentNode = this;
    this._nodes.push(node);
    return node;
  }
  insertBefore(node, ref) {
    if (ref === null || ref === undefined) return this.appendChild(node);
    const i = this._nodes.indexOf(ref);
    node.parentNode = this;
    if (i < 0) this._nodes.push(node); else this._nodes.splice(i, 0, node);
    return node;
  }
  removeChild(node) {
    const i = this._nodes.indexOf(node);
    if (i >= 0) { this._nodes.splice(i, 1); node.parentNode = null; }
    return node;
  }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  addEventListener(type, fn) { (this._listeners[type] = this._listeners[type] || []).push(fn); }
  removeEventListener(type, fn) {
    const arr = this._listeners[type];
    if (arr) { const i = arr.indexOf(fn); if (i >= 0) arr.splice(i, 1); }
  }
  querySelector(sel) { return selectAll([this], sel)[0] || null; }
  querySelectorAll(sel) { return selectAll([this], sel); }
  closest(sel) {
    let el = this;
    while (el) {
      if (matchCompound(el, sel)) return el;
      el = el.parentNode;
    }
    return null;
  }
  focus(opts) {
    if (this.ownerDocument) this.ownerDocument.activeElement = this;
    // 模拟浏览器：聚焦窗格内元素默认会把它滚进视口（本夹具取顶部），
    // preventScroll 才保持当前 scrollTop；用来锁定筛选重建后的滚动恢复。
    if (!(opts && opts.preventScroll)) {
      const pane = this.closest('#pane');
      if (pane) pane.scrollTop = 0;
    }
  }
  select() {}
  blur() {
    if (this.ownerDocument && this.ownerDocument.activeElement === this) {
      this.ownerDocument.activeElement = this.ownerDocument.body;
    }
  }
  click() { if (typeof this.onclick === 'function') this.onclick({ target: this, stopPropagation() {} }); }
  showModal() { this.open = true; this.setAttribute('open', ''); }
  close() { this.open = false; this.removeAttribute('open'); }
  load() {}
  play() { this.paused = false; return Promise.resolve(); }
  pause() { this.paused = true; }
  setPointerCapture() {}
  releasePointerCapture() {}
  hasPointerCapture() { return false; }
  scrollTo(opts) { if (opts && typeof opts.top === 'number') this.scrollTop = opts.top; }
  getBoundingClientRect() {
    return { top: 0, left: 0, right: 1000, bottom: 600, width: 1000, height: 600, x: 0, y: 0 };
  }
}

function serialize(el) {
  return el._nodes.map(n => {
    if (typeof n === 'string') return n;
    const cls = n.className ? ` class="${n.className}"` : '';
    return `<${n._tag}${cls}>${serialize(n)}</${n._tag}>`;
  }).join('');
}

const TOKEN_RE = /<!--[\s\S]*?-->|<!DOCTYPE[^>]*>|<\/\s*([a-zA-Z][\w:-]*)\s*>|<([a-zA-Z][\w:-]*)((?:"[^"]*"|'[^']*'|[^>"'])*?)(\/?)>|([^<]+)/gi;

function parseFragment(html, root) {
  const stack = [root];
  let m;
  TOKEN_RE.lastIndex = 0;
  while ((m = TOKEN_RE.exec(html))) {
    if (m[1]) {
      const tag = m[1].toLowerCase();
      for (let i = stack.length - 1; i >= 1; i--) {
        if (stack[i]._tag === tag) { stack.length = i; break; }
      }
    } else if (m[2]) {
      const el = new El(m[2]);
      el.ownerDocument = document;
      const attrText = m[3] || '';
      const attrRe = /([^\s=\/]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+)))?/g;
      let a;
      while ((a = attrRe.exec(attrText))) {
        const name = a[1];
        const value = a[2] !== undefined ? a[2]
          : a[3] !== undefined ? a[3]
          : a[4] !== undefined ? a[4] : '';
        el.setAttribute(name, value);
      }
      stack[stack.length - 1].appendChild(el);
      if (!m[4] && !VOID.has(el._tag)) stack.push(el);
    } else if (m[5] !== undefined) {
      if (m[5]) stack[stack.length - 1].appendChild(m[5]);
    }
  }
}

function descendants(root) {
  const out = [];
  const walk = el => {
    for (const n of el._nodes) {
      if (typeof n !== 'string') { out.push(n); walk(n); }
    }
  };
  walk(root);
  return out;
}

function matchCompound(el, part) {
  part = part.replace(/:[\w-]+(?:\([^)]*\))?/g, '');
  const tag = part.match(/^[a-zA-Z][\w-]*/);
  if (tag && el._tag !== tag[0].toLowerCase()) return false;
  for (const c of part.matchAll(/\.([\w-]+)/g)) if (!el._classes.has(c[1])) return false;
  for (const idm of part.matchAll(/#([\w-]+)/g)) if (el.id !== idm[1]) return false;
  for (const am of part.matchAll(/\[([\w-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]*)))?\]/g)) {
    const name = am[1];
    const want = am[2] !== undefined ? am[2] : am[3] !== undefined ? am[3] : am[4];
    const actual = name.startsWith('data-')
      ? el.dataset[camel(name.slice(5))]
      : el.getAttribute(name);
    if (want === undefined) {
      if (actual === undefined || actual === null) return false;
    } else if (String(actual) !== want) return false;
  }
  return true;
}

function selectAll(roots, selector) {
  const result = [];
  for (const group of String(selector).split(',')) {
    const parts = group.trim().split(/\s+/).filter(Boolean);
    if (!parts.length) continue;
    let pool = roots.slice();
    for (const part of parts) {
      const next = [];
      for (const root of pool) {
        for (const el of descendants(root)) if (matchCompound(el, part)) next.push(el);
      }
      pool = next;
    }
    for (const el of pool) if (!result.includes(el)) result.push(el);
  }
  return result;
}

const document = {
  _ids: new Map(),
  _listeners: {},
  hidden: false,
  documentElement: null,
  body: null,
  createElement(tag) {
    const el = new El(tag);
    el.ownerDocument = this;
    return el;
  },
  createTextNode(text) { return String(text); },
  querySelector(sel) { return selectAll([this.body], sel)[0] || null; },
  querySelectorAll(sel) { return selectAll([this.body], sel); },
  addEventListener(type, fn) {
    (this._listeners[type] = this._listeners[type] || []).push(fn);
  },
  removeEventListener() {}
};
document.documentElement = new El('html');
document.documentElement.ownerDocument = document;
document.body = new El('body');
document.body.ownerDocument = document;
document.activeElement = document.body;

(function parseDocument(html) {
  const bodyStart = html.search(/<body[^>]*>/i);
  const bodyEnd = html.search(/<\/body>/i);
  if (bodyStart >= 0 && bodyEnd > bodyStart) {
    const openEnd = html.indexOf('>', bodyStart) + 1;
    parseFragment(html.slice(openEnd, bodyEnd), document.body);
  }
})(htmlSource);

let searchItems = [];
let searchBySrc = config.searchBySrc || null;
// 动态时间线：用于模拟「另一个标签页已推进的新轮次」；不传则沿用 config.data。
let timelineOverride = null;
// 可控定时器：只记录回调，场景按需手动 tick，避免真实等待与定时器泄漏。
let timerSeq = 0;
const intervals = new Map();
function intervalSpecs() { return [...intervals.values()].map(item => item.ms); }
function tickIntervals() { [...intervals.values()].forEach(item => item.fn()); }
// 生产脚本不得再调用原生 prompt/confirm/alert：被调用时只记录，由场景断言为空
const nativeCalls = [];
// 失败注入：让后续单个请求返回错误，验证前端错误提示路径
let failSpeakersOnce = false;
let failDeleteOnce = false;
let failCreateOnce = false;
let failPauseOnce = false;
let failTimelineOnce = false;

function jsonResponse(body) {
  return Promise.resolve({
    ok: true,
    status: 200,
    json: async () => body,
    text: async () => JSON.stringify(body)
  });
}

function errorResponse(status, detail) {
  return Promise.resolve({
    ok: false,
    status,
    json: async () => ({ detail }),
    text: async () => JSON.stringify({ detail })
  });
}

function fetchImpl(url, opts) {
  const method = (opts && opts.method) || 'GET';
  url = String(url);
  requests.push(method + ' ' + url);
  requestDetails.push({ method, url, body: opts && opts.body ? JSON.parse(opts.body) : null });
  if (method === 'PUT' && /\/speakers\//.test(url) && failSpeakersOnce) {
    failSpeakersOnce = false;
    return errorResponse(500, '保存说话人姓名失败（模拟）');
  }
  if (url === '/api/videos' && method === 'POST' && failCreateOnce) {
    failCreateOnce = false;
    return errorResponse(500, '创建失败（模拟）');
  }
  if (/\/pause$/.test(url) && method === 'POST' && failPauseOnce) {
    failPauseOnce = false;
    return errorResponse(409, '暂停失败（模拟）');
  }
  if (method === 'DELETE' && failDeleteOnce) {
    failDeleteOnce = false;
    return errorResponse(500, '删除失败（模拟）');
  }
  if (url === '/api/videos' && method === 'GET') return jsonResponse({ items: listItems });
  if (url === '/api/videos' && method === 'POST') return jsonResponse({ id: 'new1', reused: false });
  if (url === '/api/settings' && method === 'GET') {
    return jsonResponse(Object.assign({
      provider: 'deepseek', model: 'deepseek-chat', api_base: '', web_search: false,
      asr_enabled: true, ocr_enabled: true, diarization_enabled: false, vision_enabled: false,
      task_preset: 'asr_ocr',
      vision_api_base: '', vision_model: '', api_key: '', asr_backend: 'local',
      asr_doubao_key: '', vision_api_key: ''
    }, config.settings || {}));
  }
  if (url === '/api/providers' && method === 'GET') {
    return jsonResponse(config.providers || { providers: [] });
  }
  if (url === '/api/settings/models' && method === 'POST') {
    return jsonResponse(config.models || { models: [] });
  }
  const timeline = url.match(/^\/api\/videos\/([^/]+)\/timeline$/);
  if (timeline) {
    const timelineId = decodeURIComponent(timeline[1]);
    if ((config.missingTimeline || []).includes(timelineId)) {
      return errorResponse(404, '视频不存在（模拟）');
    }
    if (failTimelineOnce) {
      failTimelineOnce = false;
      return errorResponse(500, '时间线加载失败（模拟）');
    }
    // 每次响应深拷贝：避免时间线数组被前端追加段后反向污染下一次响应
    const d = baseData(JSON.parse(JSON.stringify(timelineOverride || config.data || {})));
    d.video = Object.assign({}, d.video, { id: decodeURIComponent(timeline[1]) });
    return jsonResponse(d);
  }
  if (/^\/api\/videos\/[^/]+\/summary$/.test(url)) return jsonResponse(config.summary || { status: 'none' });
  if (url.startsWith('/api/search')) {
    if (searchBySrc) {
      const src = (url.match(/[?&]src=([^&]+)/) || [])[1] || '';
      return jsonResponse({ items: searchBySrc[decodeURIComponent(src)] || [] });
    }
    return jsonResponse({ items: searchItems });
  }
  if (/\/continue$/.test(url)) return jsonResponse({});
  if (/\/reprocess$/.test(url)) return jsonResponse({ backend: null });
  if (method === 'DELETE') return jsonResponse({ ok: true });
  return jsonResponse({});
}

const openedStreams = [];
class EventSource {
  constructor(url) {
    this.url = url;
    this.onmessage = null;
    this.onerror = null;
    this.closed = false;
    openedStreams.push(this);
  }
  close() { this.closed = true; }
  addEventListener() {}
}

const sandbox = {
  document,
  localStorage: {
    _m: new Map(),
    getItem(k) { return this._m.has(k) ? this._m.get(k) : null; },
    setItem(k, v) { this._m.set(k, String(v)); },
    removeItem(k) { this._m.delete(k); }
  },
  getComputedStyle: () => ({ getPropertyValue: () => '' }),
  requestAnimationFrame: fn => { fn(0); return 0; },
  cancelAnimationFrame() {},
  performance: { now: () => Date.now() },
  setTimeout: () => 0,
  clearTimeout() {},
  setInterval: (fn, ms) => { const id = ++timerSeq; intervals.set(id, { fn, ms }); return id; },
  clearInterval: id => { intervals.delete(id); },
  fetch: fetchImpl,
  requests,
  requestDetails,
  setListItems: items => { listItems = items; },
  setTimeline: data => { timelineOverride = data; },
  intervalSpecs,
  tickIntervals,
  EventSource,
  openedStreams,
  location,
  URLSearchParams,
  console,
  prompt() { nativeCalls.push('prompt'); return null; },
  confirm() { nativeCalls.push('confirm'); return true; },
  alert() { nativeCalls.push('alert'); },
  nativeCalls
};
sandbox.window = sandbox;
for (const [key, value] of Object.entries(config.storage || {})) {
  sandbox.localStorage.setItem(key, value);
}

const epilogue = `
globalThis.__app = {
  fns: { onSpeakers, onSegment, doSearch, render, renderPane, renderSpeakerTabs,
         jobAction, onDeleted, onOcrStatus, onVisionStatus, speakerLabel,
         centerActiveSubtitle, syncPaneBuffers, switchTab, tickElapsed,
         renderSummary, showSummaryPending, showSummaryError, onSummary, onDone,
         loadSummary, seek, resetViewState, loadList, openReprocessDialog, submitReprocess,
         openRenameDialog, submitRename, openDeleteDialog, submitDelete,
         select, openStream, closeStream, fmtDurationSeconds },
  emitStream: payload => {
    const source = openedStreams[openedStreams.length - 1];
    if (!source || typeof source.onmessage !== 'function') throw new Error('no open stream');
    source.onmessage({ data: JSON.stringify(payload) });
  },
  streamCount: () => openedStreams.length,
  streamUrls: () => openedStreams.map(source => source.url),
  peek: () => ({ current, data, tab, speakerFilter, searchActive, lastIdx, lastSeq,
                 streamOn, resumeWaitId, followEnabled, lastActiveIdx, summary: summary ? 1 : 0,
                 summaryPhase, summaryError, nativeCalls: nativeCalls.slice(),
                 views: Object.fromEntries(Object.entries(viewState).map(([k,v]) =>
                   [k, { query:v.query, active:!!v.active, items:(v.items||[]).length,
                         scrollTop:v.scrollTop||0, error:v.error||'' }])) }),
  requests: () => requests.slice(),
  details: () => requestDetails.slice(),
  setListItems,
  setTimeline,
  intervalSpecs,
  tickIntervals,
  fire: (el, type, evt) => (el._listeners[type] || []).forEach(fn => fn(evt || { target: el })),
  set(patch) {
    if (Object.prototype.hasOwnProperty.call(patch, 'current')) current = patch.current;
    if (Object.prototype.hasOwnProperty.call(patch, 'data')) data = patch.data;
    if (Object.prototype.hasOwnProperty.call(patch, 'tab')) tab = patch.tab;
    if (Object.prototype.hasOwnProperty.call(patch, 'speakerFilter')) speakerFilter = patch.speakerFilter;
    if (Object.prototype.hasOwnProperty.call(patch, 'searchActive')) searchActive = patch.searchActive;
    if (Object.prototype.hasOwnProperty.call(patch, 'lastIdx')) lastIdx = patch.lastIdx;
    if (Object.prototype.hasOwnProperty.call(patch, 'lastSeq')) lastSeq = patch.lastSeq;
    if (Object.prototype.hasOwnProperty.call(patch, 'streamOn')) streamOn = patch.streamOn;
    if (Object.prototype.hasOwnProperty.call(patch, 'resumeWaitId')) resumeWaitId = patch.resumeWaitId;
    if (Object.prototype.hasOwnProperty.call(patch, 'followEnabled')) followEnabled = patch.followEnabled;
    if (Object.prototype.hasOwnProperty.call(patch, 'lastActiveIdx')) lastActiveIdx = patch.lastActiveIdx;
    if (Object.prototype.hasOwnProperty.call(patch, 'summary')) summary = patch.summary;
    if (Object.prototype.hasOwnProperty.call(patch, 'summaryPhase')) summaryPhase = patch.summaryPhase;
    if (Object.prototype.hasOwnProperty.call(patch, 'summaryError')) summaryError = patch.summaryError;
  }
};
globalThis.__app
`;

vm.createContext(sandbox);
vm.runInContext(presetSource, sandbox, { filename: presetPath });
const APP = vm.runInContext(appSource + '\n' + epilogue, sandbox, { filename: appPath });

function baseData(overrides) {
  return Object.assign({
    video: {
      id: 'v1', status: 'done', tags: [], ocr_status: 'ok', ocr_error: '',
      vision_status: 'skipped', vision_error: ''
    },
    segments: [
      { idx: 0, start: 0, end: 1, text: '第一段', speaker: null },
      { idx: 1, start: 1, end: 2, text: '第二段', speaker: null }
    ],
    speakers: [],
    ocr: [],
    visual: [],
    llm_entities: []
  }, overrides || {});
}

function spkLabel(row) {
  const spk = row.querySelector('.spk');
  return spk ? spk.textContent : null;
}

// 让 app.js 末尾的首屏 loadList / 深链 select 及其后续微任务全部落地
async function flush(rounds = 4) {
  for (let i = 0; i < rounds; i++) await new Promise(r => setImmediate(r));
}

function rowOf(id) {
  return [...document.querySelectorAll('#list .job')].find(r => r.dataset.id === id) || null;
}

function linkOf(id) {
  const row = rowOf(id);
  return row ? row.querySelector('a.job-link') : null;
}

const scenarios = {
  async import_uses_global_settings() {
    await flush();
    const preset = document.querySelector('#taskPreset');
    if (!preset) return { exists: false };
    const titles = [...preset.querySelectorAll('option')].map(option => option.textContent);
    const names = {
      preset: preset.getAttribute('name'),
      asr: document.querySelector('#taskAsr').getAttribute('name'),
      ocr: document.querySelector('#taskOcr').getAttribute('name'),
      vision: document.querySelector('#taskVision').getAttribute('name'),
      diarization: document.querySelector('#taskDiarization').getAttribute('name')
    };
    const boxes = () => ['Asr', 'Ocr', 'Vision', 'Diarization'].map(
      suffix => document.querySelector('#task' + suffix).checked);
    const initial = { preset: preset.value, boxes: boxes() };
    // 修改未保存的草稿，导入仍应交给后端按已保存的全局设置执行，不在请求里夹带局部选项
    preset.value = 'full';
    APP.fire(preset, 'change', { target: preset });
    const draft = { preset: preset.value, boxes: boxes() };
    document.querySelector('#url').value = 'D:\\videos\\lesson.mp4';
    await document.querySelector('#go').onclick();
    const body = APP.details()
      .find(request => request.method === 'POST' && request.url === '/api/videos').body;
    return {
      exists: true, titles, names, initial, draft, body,
      inHeader: !!document.querySelector('header #taskPreset'),
      inSettings: !!document.querySelector('#settings #taskPreset'),
      customHidden: document.querySelector('#taskCustom').hidden,
      cloudElement: !!document.querySelector('#taskCloud')
    };
  },

  async provider_model_flow() {
    await flush();
    const optionRows = el => [...el.querySelectorAll('option')]
      .map(option => ({ value: option.value, label: option.textContent }));
    const provider = document.querySelector('#setProvider');
    const model = document.querySelector('#setModel');
    const base = document.querySelector('#setBase');
    const initial = {
      provider: provider.value, model: model.value, base: base.value,
      providers: optionRows(provider), modelTag: model.tagName.toLowerCase()
    };
    provider.value = 'moonshot';
    APP.fire(provider, 'change', { target: provider });
    const switched = {
      provider: provider.value, model: model.value, base: base.value,
      options: optionRows(model).map(option => option.value)
    };
    const modelRequestCount = () => APP.details()
      .filter(request => request.method === 'POST' && request.url === '/api/settings/models').length;
    const postsBeforeClick = modelRequestCount();
    await document.querySelector('#setModelFetch').onclick();
    const fetched = {
      posts: modelRequestCount(),
      request: APP.details()
        .find(request => request.method === 'POST' && request.url === '/api/settings/models'),
      model: model.value,
      options: optionRows(model).map(option => option.value),
      toast: document.querySelector('#toast').textContent,
      toastClass: document.querySelector('#toast').className
    };
    const manual = document.querySelector('#setModelManual');
    manual.value = 'relay-custom';
    await document.querySelector('#setModelAdd').onclick();
    const added = {
      model: model.value,
      options: optionRows(model).map(option => option.value),
      toast: document.querySelector('#toast').textContent,
      toastClass: document.querySelector('#toast').className,
      input: manual.value
    };
    return { initial, switched, postsBeforeClick, fetched, added };
  },

  async model_fetch_error() {
    await flush();
    document.querySelector('#setKey').value = 'draft-key';
    await document.querySelector('#setModelFetch').onclick();
    return {
      toast: document.querySelector('#toast').textContent,
      toastClass: document.querySelector('#toast').className,
      body: APP.details()
        .find(request => request.method === 'POST' && request.url === '/api/settings/models').body
    };
  },

  async saved_provider_values() {
    await flush();
    const optionRows = el => [...el.querySelectorAll('option')]
      .map(option => ({ value: option.value, label: option.textContent }));
    const provider = document.querySelector('#setProvider');
    return {
      provider: provider.value,
      providers: optionRows(provider),
      model: document.querySelector('#setModel').value,
      base: document.querySelector('#setBase').value,
      modelPosts: APP.details()
        .filter(request => request.method === 'POST' && request.url === '/api/settings/models').length
    };
  },

  async task_settings_sync_and_save() {
    await flush();
    const preset = document.querySelector('#taskPreset');
    const boxes = () => ({
      Asr: document.querySelector('#taskAsr').checked,
      Ocr: document.querySelector('#taskOcr').checked,
      Vision: document.querySelector('#taskVision').checked,
      Diarization: document.querySelector('#taskDiarization').checked
    });
    const snapshot = () => ({
      preset: preset.value,
      boxes: boxes(),
      summary: document.querySelector('#taskOptionSummary').textContent,
      diarizationDisabled: document.querySelector('#taskDiarization').disabled
    });
    const choosePreset = key => {
      preset.value = key;
      APP.fire(preset, 'change', { target: preset });
    };
    const toggle = suffix => {
      APP.fire(document.querySelector('#task' + suffix), 'change', { target: document.querySelector('#task' + suffix) });
    };

    const initial = snapshot();
    choosePreset('interview');
    const interview = snapshot();
    document.querySelector('#taskVision').checked = true;
    toggle('Vision');
    const full = snapshot();
    document.querySelector('#taskOcr').checked = false;
    toggle('Ocr');
    const custom = snapshot();

    await document.querySelector('#setSave').onclick();
    const put = APP.details().find(request => request.method === 'PUT' && request.url === '/api/settings');
    const toast = document.querySelector('#toast');
    return {
      initial, interview, full, custom,
      body: put && put.body && put.body.values,
      toast: { text: toast ? toast.textContent : '', className: toast ? toast.className : '' },
      legacyMessage: !!document.querySelector('#setMsg')
    };
  },

  async task_preset_updates_vision_box() {
    await flush();
    const preset = document.querySelector('#taskPreset');
    const choosePreset = key => {
      preset.value = key;
      APP.fire(preset, 'change', { target: preset });
    };
    const snapshot = () => ({
      preset: preset.value,
      visionChecked: document.querySelector('#taskVision').checked,
      visionHidden: document.querySelector('#visionBox').hidden
    });
    const initial = snapshot();
    choosePreset('full');
    const full = snapshot();
    for (const checked of [false, true]) {
      document.querySelector('#taskVision').checked = checked;
      APP.fire(document.querySelector('#taskVision'), 'change', { target: document.querySelector('#taskVision') });
    }
    choosePreset('interview');
    const interview = snapshot();
    return { initial, full, interview };
  },

  async reprocess_options_customized() {
    await flush();
    const dialog = document.querySelector('#reprocessDialog');
    if (!dialog) return { exists: false };
    const snapshot = () => ({
      backend: document.querySelector('#reprocessBackend').value,
      Asr: document.querySelector('#reprocessAsr').checked,
      Ocr: document.querySelector('#reprocessOcr').checked,
      Vision: document.querySelector('#reprocessVision').checked,
      Diarization: document.querySelector('#reprocessDiarization').checked
    });
    const currentData = baseData();
    Object.assign(currentData.video, {
      backend: 'local', asr_backend_override: null, options_customized: 0,
      asr_enabled: 0, ocr_enabled: 1, vision_enabled: 1, diarization_enabled: 0
    });
    APP.set({ current: 'v1', data: currentData });
    await APP.fns.openReprocessDialog('v1');
    const legacy = snapshot();
    document.querySelector('#reprocessCancel').onclick();

    Object.assign(currentData.video, { options_customized: 1 });
    APP.set({ current: 'v1', data: currentData });
    await APP.fns.openReprocessDialog('v1');
    const customized = snapshot();
    document.querySelector('#reprocessCancel').onclick();
    return { exists: true, legacy, customized };
  },

  async duration_format() {
    const f = APP.fns.fmtDurationSeconds;
    return {
      long: f(132.6),
      minutes: f(1062),
      short: f(12.3),
      whole: f(5),
      zero: f(0)
    };
  },

  async queue_positions() {
    const item = (id, status, position) => ({
      id, title: '任务 ' + id, platform: 'local', status, progress: 0,
      cover_path: '', ocr_enabled: 1, duration: 60,
      source: 'D:\\videos\\' + id + '.mp4', queue_position: position
    });
    listItems = [
      item('run1run1run1', 'processing', null),
      item('que1que1que1', 'pending', 1),
      item('que2que2que2', 'pending', 2)
    ];
    await APP.fns.loadList();
    const before = {
      running: rowOf('run1run1run1').querySelector('.m').textContent,
      first: rowOf('que1que1que1').querySelector('.m').textContent,
      second: rowOf('que2que2que2').querySelector('.m').textContent
    };
    listItems[1].queue_position = 2;
    listItems[2].queue_position = 1;
    await APP.fns.loadList();
    const swapped = {
      first: rowOf('que1que1que1').querySelector('.m').textContent,
      second: rowOf('que2que2que2').querySelector('.m').textContent
    };
    listItems[1].queue_position = null;
    await APP.fns.loadList();
    return { before, swapped, removed: rowOf('que1que1que1').querySelector('.m').textContent };
  },

  async module_status_is_independent() {
    const currentData = baseData();
    Object.assign(currentData.video, {
      status: 'processing', ocr_status: 'pending', vision_status: 'pending'
    });
    APP.set({ current: 'v1', data: currentData });
    document.querySelector('#stageText').textContent = '本地字幕转写中';
    APP.fns.render();
    const status = document.querySelector('#moduleStatus');
    const waiting = status ? { hidden: status.hidden, text: status.textContent } : null;
    APP.fns.onOcrStatus({ id: 'v1', status: 'running' });
    APP.fns.onVisionStatus({ id: 'v1', status: 'running' });
    const running = status ? {
      hidden: status.hidden, text: status.textContent,
      mainStage: document.querySelector('#stageText').textContent
    } : null;
    APP.fns.onOcrStatus({ id: 'v1', status: 'ok' });
    const ocrDone = status ? { hidden: status.hidden, text: status.textContent } : null;
    APP.fns.onVisionStatus({ id: 'v1', status: 'ok' });
    return { waiting, running, ocrDone,
      allDone: status ? { hidden: status.hidden, text: status.textContent } : null };
  },

  async ocr_frame_progress() {
    const mk = (patch) => {
      const currentData = baseData();
      Object.assign(currentData.video, { status: 'processing' }, patch || {});
      return currentData;
    };
    const read = () => {
      const el = document.querySelector('#moduleStatus');
      const video = (APP.peek().data && APP.peek().data.video) || {};
      return {
        hidden: el.hidden, text: el.textContent,
        ariaLive: el.getAttribute('aria-live'),
        total: video.frames_total === undefined ? null : video.frames_total,
        done: video.frames_done === undefined ? null : video.frames_done,
        reused: video.frames_reused === undefined ? null : video.frames_reused
      };
    };
    APP.set({ current: 'v1', data: mk({ ocr_status: 'pending', vision_status: 'running' }) });
    document.querySelector('#stageText').textContent = '本地字幕转写中';
    APP.fns.render();
    const pending = read();
    APP.fns.onOcrStatus({ id: 'v1', status: 'running',
      frames_total: 12, frames_done: 3, frames_reused: 2 });
    const running = Object.assign(read(), {
      mainStage: document.querySelector('#stageText').textContent
    });
    APP.fns.onOcrStatus({ id: 'v1', status: 'running',
      frames_total: 12, frames_done: 7, frames_reused: 0 });
    const noReuse = read();
    // 刷新：时间线不带帧字段时不得虚构 0/0
    APP.set({ current: 'v1', data: mk({ ocr_status: 'running', vision_status: 'running' }) });
    APP.fns.render();
    const refreshed = read();
    // 迟到的 running 事件没有字段：旧进度必须清掉，回到简短文案
    APP.set({ current: 'v1', data: mk({ ocr_status: 'running', vision_status: 'running',
      frames_total: 9, frames_done: 4, frames_reused: 1 }) });
    APP.fns.render();
    APP.fns.onOcrStatus({ id: 'v1', status: 'running' });
    const cleared = read();
    return { pending, running, noReuse, refreshed, cleared };
  },

  async ocr_progress_stream() {
    const currentData = baseData();
    Object.assign(currentData.video, {
      status: 'processing', ocr_status: 'running', vision_status: 'skipped'
    });
    APP.set({ current: 'v1', data: currentData, streamOn: true });
    APP.fns.openStream('v1', 0, 0);
    APP.emitStream({ type: 'ocr_progress', id: 'v1',
      frames_total: 10, frames_done: 4, reused: 1 });
    const el = document.querySelector('#moduleStatus');
    const video = APP.peek().data.video;
    return {
      text: el.textContent,
      total: video.frames_total === undefined ? null : video.frames_total,
      done: video.frames_done === undefined ? null : video.frames_done,
      reused: video.frames_reused === undefined ? null : video.frames_reused
    };
  },

  async speakers_preserve() {
    const pane = document.querySelector('#pane');
    APP.set({ current: 'v1', data: baseData(), tab: 'asr', speakerFilter: null, searchActive: false });
    APP.fns.render();
    const rows = [...pane.querySelectorAll('.row')];
    pane.scrollTop = 137;
    rows[1].classList.add('on');
    APP.fns.onSpeakers({
      speakers: ['0', '1'],
      speaker_defs: [{ id: '0', label: '张三', name: '张三' }, { id: '1', label: '李四', name: '李四' }]
    });
    const after = [...pane.querySelectorAll('.row')];
    return {
      sameNodes: rows.length === after.length && rows.every((r, i) => r === after[i]),
      scrollTop: pane.scrollTop,
      highlight: !!after[1] && after[1].classList.contains('on'),
      labels: after.map(spkLabel),
      speakerBarHidden: document.querySelector('#speakerBar').hidden
    };
  },

  async search_no_insert() {
    const pane = document.querySelector('#pane');
    const sumState = document.querySelector('#sumState');
    APP.set({
      current: 'v1', data: baseData(), tab: 'asr', speakerFilter: null,
      searchActive: false, lastIdx: 1
    });
    APP.fns.render();
    searchItems = [{ src: 'asr', text: '第一段', start: 0, video_id: 'v1' }];
    document.querySelector('#search').value = '第一段';
    await APP.fns.doSearch();
    const rowsBefore = [...pane.querySelectorAll('.row')];
    const htmlBefore = serialize(pane);
    const sumBefore = sumState.textContent;
    APP.fns.onSpeakers({
      speakers: ['0', '1'],
      speaker_defs: [{ id: '0', label: '张三' }, { id: '1', label: '李四' }]
    });
    const paneKeptOnSpeakers = htmlBefore === serialize(pane);
    const sumAfterSpeakers = sumState.textContent;
    APP.fns.onSegment({ idx: 2, progress: 55, segment: { start: 2, end: 3, text: '第一段 新增', speaker: null } });
    const rowsAfter = [...pane.querySelectorAll('.row')];
    return {
      searchActive: !!APP.peek().searchActive,
      rowCountBefore: rowsBefore.length,
      rowCountAfter: rowsAfter.length,
      htmlUnchanged: htmlBefore === serialize(pane),
      paneKeptOnSpeakers,
      sumBefore,
      sumAfterSpeakers,
      sumAfterSegment: sumState.textContent,
      dataSegments: APP.peek().data.segments.length,
      lastIdx: APP.peek().lastIdx
    };
  },

  async search_clear_restores_speakers() {
    const bar = document.querySelector('#speakerBar');
    APP.set({
      current: 'v1',
      data: baseData({
        segments: [{ idx: 0, start: 0, end: 1, text: '你好世界', speaker: 0 }],
        speakers: [{ id: 0, label: '张三' }]
      }),
      tab: 'asr', speakerFilter: null, searchActive: false
    });
    APP.fns.render();
    const visibleBefore = !bar.hidden;
    searchItems = [];
    document.querySelector('#search').value = '你好';
    await APP.fns.doSearch();
    const hiddenDuring = bar.hidden;
    document.querySelector('#search').value = '';
    await APP.fns.doSearch();
    return {
      visibleBefore,
      hiddenDuring,
      hiddenAfterClear: bar.hidden,
      searchActive: !!APP.peek().searchActive
    };
  },

  async continue_resets() {
    APP.set({
      current: 'v1',
      data: baseData({
        segments: [{ idx: 0, start: 0, end: 1, text: '旧段', speaker: 0 }],
        speakers: [{ id: 0, label: '张三' }],
        ocr: [{ start: 0, text: '字' }],
        visual: [{ start: 0, text: '画面' }],
        llm_entities: [{ type: 'person', name: '甲' }]
      }),
      tab: 'asr', speakerFilter: '0', searchActive: true, lastIdx: 4,
      followEnabled: false, lastActiveIdx: 0
    });
    document.querySelector('#search').value = '旧';
    await document.querySelector('#continueBtn').onclick();
    const s = APP.peek();
    return {
      segments: s.data.segments.length,
      ocr: s.data.ocr.length,
      visual: s.data.visual.length,
      speakers: s.data.speakers.length,
      llmEntities: s.data.llm_entities.length,
      speakerFilter: s.speakerFilter,
      searchActive: !!s.searchActive,
      searchValue: document.querySelector('#search').value,
      lastActiveIdx: s.lastActiveIdx,
      followEnabled: !!s.followEnabled,
      lastIdx: s.lastIdx,
      speakerBarHidden: document.querySelector('#speakerBar').hidden,
      followHidden: document.querySelector('#followCurrent').hidden,
      sumBody: document.querySelector('#sumBody').innerHTML,
      views: s.views
    };
  },

  async reprocess_resets() {
    APP.set({
      current: 'v1',
      data: baseData({
        segments: [{ idx: 0, start: 0, end: 1, text: '旧段', speaker: 0 }],
        speakers: [{ id: 0, label: '张三' }],
        ocr: [{ start: 0, text: '字' }],
        visual: [{ start: 0, text: '画面' }],
        llm_entities: [{ type: 'person', name: '甲' }]
      }),
      tab: 'asr', speakerFilter: '0', searchActive: true, lastIdx: 4,
      followEnabled: false, lastActiveIdx: 0
    });
    await APP.fns.jobAction('reprocess', 'v1');
    await APP.fns.submitReprocess();
    const s = APP.peek();
    return {
      segments: s.data.segments.length,
      ocr: s.data.ocr.length,
      visual: s.data.visual.length,
      speakers: s.data.speakers.length,
      llmEntities: s.data.llm_entities.length,
      speakerFilter: s.speakerFilter,
      searchActive: !!s.searchActive,
      searchValue: document.querySelector('#search').value,
      lastActiveIdx: s.lastActiveIdx,
      followEnabled: !!s.followEnabled,
      lastIdx: s.lastIdx,
      speakerBarHidden: document.querySelector('#speakerBar').hidden,
      followHidden: document.querySelector('#followCurrent').hidden,
      sumBody: document.querySelector('#sumBody').innerHTML,
      views: s.views
    };
  },

  async delete_state() {
    const pane = document.querySelector('#pane');
    const bar = document.querySelector('#speakerBar');
    APP.set({
      current: 'v1',
      data: baseData({
        segments: [{ idx: 0, start: 0, end: 1, text: '旧段', speaker: 0 }],
        speakers: [{ id: 0, label: '张三' }]
      }),
      tab: 'asr', speakerFilter: null, searchActive: false
    });
    APP.fns.render();
    const visibleBefore = !bar.hidden;
    const deletesBeforeOpen = APP.details().filter(r => r.method === 'DELETE').length;
    await APP.fns.jobAction('del', 'v1');
    const deletesOnOpen = APP.details().filter(r => r.method === 'DELETE').length;
    // 只打开对话框不得删除；取消后也不得删除
    document.querySelector('#deleteCancel').onclick();
    const deletesAfterCancel = APP.details().filter(r => r.method === 'DELETE').length;
    await APP.fns.jobAction('del', 'v1');
    await document.querySelector('#deleteConfirm').onclick();
    const s = APP.peek();
    const paneHtml = serialize(pane);
    const barHidden = bar.hidden;
    let error = null;
    try {
      APP.fns.onSpeakers({ speakers: ['0'], speaker_defs: [{ id: '0', label: 'X' }] });
      APP.fns.onSegment({ idx: 3, segment: { start: 3, end: 4, text: '迟到', speaker: 0 } });
      APP.fns.onOcrStatus({ id: 'v1', status: 'failed' });
    } catch (e) {
      error = String(e);
    }
    return {
      visibleBefore,
      barHidden,
      current: s.current,
      dataNull: s.data === null,
      paneHtmlUnchanged: paneHtml === serialize(pane),
      deletesBeforeOpen,
      deletesOnOpen,
      deletesAfterCancel,
      deletesAfterConfirm: APP.details().filter(r => r.method === 'DELETE').length,
      nativeCalls: s.nativeCalls,
      error
    };
  },

  async sse_deleted() {
    const bar = document.querySelector('#speakerBar');
    APP.set({
      current: 'v1',
      data: baseData({
        segments: [{ idx: 0, start: 0, end: 1, text: '旧段', speaker: 0 }],
        speakers: [{ id: 0, label: '张三' }]
      }),
      tab: 'asr', speakerFilter: null, searchActive: false
    });
    APP.fns.render();
    const visibleBefore = !bar.hidden;
    APP.fns.onDeleted('v1');
    const s = APP.peek();
    return { visibleBefore, barHidden: bar.hidden, current: s.current, dataNull: s.data === null };
  },

  async deep_link_selects() {
    await flush();
    const s = APP.peek();
    const rows = [...document.querySelectorAll('#list .job')];
    return {
      current: s.current,
      dataVideoId: s.data && s.data.video ? s.data.video.id : null,
      rowIds: rows.map(r => r.dataset.id),
      activeIds: rows.filter(r => r.classList.contains('active')).map(r => r.dataset.id),
      stageText: document.querySelector('#stageText').textContent,
      timelineRequests: requests.filter(r => /\/timeline$/.test(r))
    };
  },

  async deep_link_missing() {
    await flush();
    const s = APP.peek();
    const toastEl = document.querySelector('#toast');
    return {
      current: s.current,
      dataNull: s.data === null,
      toast: toastEl ? toastEl.textContent : '',
      timelineRequests: requests.filter(r => /\/timeline$/.test(r))
    };
  },

  async deep_link_missing_race() {
    await flush();
    const snapshotRows = () => {
      const rows = [...document.querySelectorAll('#list .job')];
      return {
        active: rows.filter(r => r.classList.contains('active')).map(r => r.dataset.id),
        current: rows.filter(r => r.getAttribute('aria-current') === 'true')
          .map(r => r.dataset.id),
        selectedId: APP.peek().current,
        dataNull: APP.peek().data === null,
        stageText: document.querySelector('#stageText').textContent,
        toast: document.querySelector('#toast') ? document.querySelector('#toast').textContent : ''
      };
    };
    // 列表先渲染出目标行，timeline 的 404 后到：不能留下幽灵 active/aria-current。
    const afterLateTimeline404 = snapshotRows();
    // 反向竞态：timeline 404 先落地，列表稍后才重绘，同样不能重新点亮旧选中。
    APP.fns.select('ffffffffffff', { deepLink: true });
    APP.fns.loadList();
    await flush();
    const afterLateListRepaint = snapshotRows();
    return { afterLateTimeline404, afterLateListRepaint };
  },

  async deep_link_invalid() {
    await flush();
    const s = APP.peek();
    return {
      current: s.current,
      timelineRequests: requests.filter(r => /\/timeline$/.test(r)),
      toastEl: !!document.querySelector('#toast')
    };
  },

  async transcript_geometry() {
    const pane = document.querySelector('#pane');
    const N = 80, mid = Math.floor(N / 2);
    const longText = '超长字幕没有空格' + '很长的一段字幕内容'.repeat(10) +
      'https://example.com/' + 'a'.repeat(120);
    const segments = [];
    for (let i = 0; i < N; i++) {
      segments.push({
        idx: i, start: i * 2, end: i * 2 + 1.8,
        text: (i === 0 || i === mid || i === N - 1) ? longText : ('第' + i + '段字幕'),
        speaker: i % 2
      });
    }
    // 真实卡片：360px 高，扣掉 tabs/说话人栏/搜索框后字幕视口约 219px
    pane.clientHeight = 219;
    pane.clientWidth = 520;
    APP.set({
      current: 'v1',
      data: baseData({
        segments,
        speakers: [{ id: '0', label: '张三' }, { id: '1', label: '李四' }]
      }),
      tab: 'asr', speakerFilter: null, searchActive: false, followEnabled: true,
      lastActiveIdx: null
    });
    APP.fns.render();
    const rows = [...pane.querySelectorAll('.row')];
    const buffers = [...pane.querySelectorAll('.pane-buffer')];
    const bufferHeight = el => el ? (parseFloat(el.style.height) || 0) : 0;
    // 长行按真实排版约 180px，普通行 44px，中间长行 104px
    const heights = rows.map((_, i) => i === 0 ? 180 : ((i === mid || i === N - 1) ? 104 : 44));
    const paneTop = 300, paneWidth = 520, viewH = pane.clientHeight;
    pane.getBoundingClientRect = () => ({
      top: paneTop, left: 0, right: paneWidth, bottom: paneTop + viewH,
      width: paneWidth, height: viewH, x: 0, y: paneTop
    });
    // 先给行高，再让生产代码按真实首/末行高重算缓冲，最后按缓冲起点排布行
    rows.forEach((row, i) => {
      row._h = heights[i];
      row._y = 0;
      row.getBoundingClientRect = () => {
        const top = paneTop + row._y - pane.scrollTop;
        return { top, left: 0, right: paneWidth, bottom: top + row._h,
                 width: paneWidth, height: row._h, x: 0, y: top };
      };
    });
    APP.fns.syncPaneBuffers();
    const topBuffer = bufferHeight(buffers[0]);
    const bottomBuffer = bufferHeight(buffers[buffers.length - 1]);
    let cursor = topBuffer;
    rows.forEach((row, i) => {
      row._y = cursor;
      cursor += heights[i];
    });
    const contentBottom = cursor;
    pane.scrollHeight = contentBottom + bottomBuffer;
    const maxScroll = pane.scrollHeight - pane.clientHeight;
    pane.scrollTo = opts => {
      const want = opts && typeof opts.top === 'number' ? opts.top : pane.scrollTop;
      pane.scrollTop = Math.max(0, Math.min(maxScroll, want));
    };
    function centerError(index) {
      rows.forEach((row, i) => row.classList.toggle('on', i === index));
      pane.scrollTop = 0;
      APP.fns.centerActiveSubtitle();
      const rr = rows[index].getBoundingClientRect();
      const pr = pane.getBoundingClientRect();
      return {
        index,
        error: Math.abs((rr.top + rr.height / 2) - (pr.top + pr.height / 2)),
        scrollTop: pane.scrollTop
      };
    }
    const first = centerError(0);
    const middle = centerError(mid);
    const last = centerError(N - 1);
    // 首/末行在滚动范围内且完整落在实际视口内
    const rowInside = index => {
      const rr = rows[index].getBoundingClientRect();
      const pr = pane.getBoundingClientRect();
      return rr.top >= pr.top - 0.5 && rr.bottom <= pr.bottom + 0.5;
    };
    const rowCenterError = index => {
      const rr = rows[index].getBoundingClientRect();
      const pr = pane.getBoundingClientRect();
      return Math.abs((rr.top + rr.height / 2) - (pr.top + pr.height / 2));
    };
    // 用户把滚动条拖到顶/底时不调用居中逻辑，首/末行也应完整居中可见
    pane.scrollTop = 0;
    const firstAtTop = { error: rowCenterError(0), inside: rowInside(0) };
    pane.scrollTop = maxScroll;
    const lastAtMax = { error: rowCenterError(N - 1), inside: rowInside(N - 1) };
    rows.forEach((row, i) => row.classList.toggle('on', i === 0));
    pane.scrollTop = 0;
    APP.fns.centerActiveSubtitle();
    const firstInside = rowInside(0);
    rows.forEach((row, i) => row.classList.toggle('on', i === N - 1));
    pane.scrollTop = maxScroll;
    APP.fns.centerActiveSubtitle();
    const lastInside = rowInside(N - 1);
    return {
      rowCount: rows.length,
      bufferCount: buffers.length,
      viewport: viewH,
      topBuffer,
      bottomBuffer,
      scrollHeight: pane.scrollHeight,
      maxScroll,
      longRowHeight: heights[0],
      longLastRowHeight: heights[N - 1],
      first, middle, last,
      firstAtTop,
      lastAtMax,
      firstInside,
      lastInside,
      paneHorizontalOverflow: pane.scrollWidth > pane.clientWidth
    };
  },

  async panel_isolation() {
    const data = baseData({
      segments: [
        { idx: 0, start: 0, end: 1, text: '第一段', speaker: 0 },
        { idx: 1, start: 1, end: 2, text: '第二段', speaker: 1 }
      ],
      speakers: [{ id: '0', label: '张三' }, { id: '1', label: '李四' }],
      ocr: [{ start: 0.5, frame: 'f_0001.jpg', text: '画面字' }],
      visual: [{ start: 1.5, frame: 'f_0003.jpg', text: '图表事实', verbatim: '图表原文' }],
      llm_entities: [{ type: 'person', name: '甲', t: 1, score: 90 }]
    });
    APP.set({ current: 'v1', data, tab: 'asr', speakerFilter: null, searchActive: false });
    APP.fns.render();
    const pane = document.querySelector('#pane');
    const tabEls = [...document.querySelectorAll('.tab')];
    const tabs = tabEls.map(t => t.textContent.trim());
    const tabAria = tabEls.map(t => t.getAttribute('aria-label') || '');
    const tabTitles = tabEls.map(t => t.getAttribute('title') || '');
    const bar = document.querySelector('#speakerBar');
    const follow = document.querySelector('#followCurrent');
    const asrTab = document.querySelector('.tab[data-tab="asr"]');
    const ocrTab = document.querySelector('.tab[data-tab="ocr"]');
    const entTab = document.querySelector('.tab[data-tab="ent"]');
    pane.scrollTop = 137;
    follow.hidden = false;
    const transcriptRows = pane.querySelectorAll('.row').length;
    const speakerVisible = !bar.hidden;
    APP.fns.switchTab(ocrTab);
    const visualRows = pane.querySelectorAll('.visual-row').length;
    const speakerHiddenOnVisual = bar.hidden;
    const followHiddenOnVisual = follow.hidden;
    const searchValueOnVisual = document.querySelector('#search').value;
    APP.fns.switchTab(entTab);
    const entityChips = pane.querySelectorAll('.ent-chip').length;
    const speakerHiddenOnEntity = bar.hidden;
    const followHiddenOnEntity = follow.hidden;
    APP.fns.switchTab(asrTab);
    const transcriptScrollRestored = pane.scrollTop;
    const speakerVisibleAgain = !bar.hidden;
    const followHiddenAgain = follow.hidden;
    const speakerTabs = document.querySelector('#speakerTabs');
    const speakerBtn = speakerTabs.querySelector('[data-speaker="0"]');
    speakerTabs.onclick({ target: speakerBtn, stopPropagation() {} });
    const filteredRows = pane.querySelectorAll('.row').length;
    APP.fns.switchTab(ocrTab);
    const visualRowsWithFilter = pane.querySelectorAll('.visual-row').length;
    const speakerHiddenAfterFilter = bar.hidden;
    APP.fns.switchTab(asrTab);
    return {
      tabs, transcriptRows, speakerVisible, visualRows, entityChips, tabAria, tabTitles,
      speakerHiddenOnVisual, followHiddenOnVisual, searchValueOnVisual,
      speakerHiddenOnEntity, followHiddenOnEntity,
      transcriptScrollRestored, speakerVisibleAgain, followHiddenAgain,
      filteredRows, visualRowsWithFilter, speakerHiddenAfterFilter,
      searchPlaceholderAsr: document.querySelector('#search').placeholder
    };
  },

  async visual_timeline() {
    const data = baseData({
      ocr: [
        { start: 5, end: 6, text: '后出现的画面字', frame: 'f_0006.jpg' },
        { start: 1, end: 2, text: '先出现的画面字' }
      ],
      visual: [
        { start: 3, end: 4, text: '三点图表事实', verbatim: '图表原文', frame: 'f_0004.jpg' },
        { start: 1, end: 1.5, text: '同起点视觉事实', verbatim: '', frame: 'f_0002.jpg' }
      ]
    });
    data.video.ocr_status = 'ok';
    data.video.vision_status = 'ok';
    APP.set({ current: 'v1', data, tab: 'ocr', speakerFilter: null, searchActive: false });
    APP.fns.render();
    const pane = document.querySelector('#pane');
    const rows = [...pane.querySelectorAll('.visual-row')];
    document.querySelector('#player').src = '/api/videos/v1/stream';
    rows[0].onclick();
    return {
      rows: rows.map(row => ({
        t: Number(row.dataset.t),
        src: row.querySelector('.src-tag') ? row.querySelector('.src-tag').textContent.trim() : '',
        frame: row.querySelector('.frame-tag') ? row.querySelector('.frame-tag').textContent.trim() : '',
        text: row.querySelector('.txt').textContent
      })),
      startsSorted: rows.map(row => Number(row.dataset.t)),
      seekedTo: document.querySelector('#player').currentTime,
      playerState: !!document.querySelector('#player').src
    };
  },

  async view_search_isolation() {
    searchBySrc = {
      asr: [{ src: 'asr', start: 0, text: 'alpha 语音结果', video_id: 'v1' }],
      ocr: [{ src: 'ocr', start: 2, text: 'beta 画面结果', video_id: 'v1' },
            { src: 'visual', start: 2.5, text: '视觉事实结果', video_id: 'v1' }],
      ent: [{ src: 'ent', start: 3, text: '[term] gamma 实体', video_id: 'v1' }]
    };
    const data = baseData({
      segments: [{ idx: 0, start: 0, end: 1, text: '普通语音', speaker: null }],
      ocr: [{ start: 2, text: '普通画面' }],
      visual: [],
      llm_entities: [{ type: 'term', name: '普通实体', t: 0, score: 80 }]
    });
    APP.set({ current: 'v1', data, tab: 'asr', speakerFilter: null, searchActive: false });
    APP.fns.render();
    const pane = document.querySelector('#pane');
    const input = document.querySelector('#search');
    const asrTab = document.querySelector('.tab[data-tab="asr"]');
    const ocrTab = document.querySelector('.tab[data-tab="ocr"]');
    const entTab = document.querySelector('.tab[data-tab="ent"]');
    input.value = 'alpha';
    await APP.fns.doSearch();
    const asrSearchText = pane.textContent;
    const asrState = APP.peek().views.asr;
    APP.fns.switchTab(ocrTab);
    const visualInputOnSwitch = input.value;
    input.value = 'beta';
    await APP.fns.doSearch();
    const visualSearchText = pane.textContent;
    const visualSources = [...pane.querySelectorAll('.search-row .chip')].map(c => c.textContent.trim());
    APP.fns.switchTab(entTab);
    const entityInputOnSwitch = input.value;
    input.value = 'gamma';
    await APP.fns.doSearch();
    const entitySearchText = pane.textContent;
    APP.fns.switchTab(asrTab);
    const asrInputRestored = input.value;
    const asrResultsRestored = pane.textContent;
    input.value = '';
    await APP.fns.doSearch();
    const normalAfterClear = pane.textContent;
    const searchActiveAfterClear = !!APP.peek().searchActive;
    APP.fns.switchTab(ocrTab);
    const visualInputPreserved = input.value;
    const visualResultsPreserved = pane.textContent;
    return {
      asrSearchText, visualInputOnSwitch, visualSearchText,
      entityInputOnSwitch, entitySearchText,
      asrInputRestored, asrResultsRestored, normalAfterClear,
      searchActiveAfterClear, visualInputPreserved, visualResultsPreserved,
      visualSources,
      asrState,
      requests: APP.requests().filter(r => r.includes('/api/search'))
    };
  },

  async entity_states_jump() {
    const data = baseData({
      segments: [{ idx: 0, start: 1, end: 2, text: '语音', speaker: null }],
      llm_entities: [
        { type: 'person', name: '张三', t: 1, score: 92, context: '讲者' },
        { type: 'tool', name: '工具甲', t: 2, score: 75 }
      ]
    });
    APP.set({ current: 'v1', data, tab: 'asr', speakerFilter: null, searchActive: false });
    APP.fns.render();
    const pane = document.querySelector('#pane');
    pane.scrollTop = 88;
    APP.fns.switchTab(document.querySelector('.tab[data-tab="ent"]'));
    const chips = [...pane.querySelectorAll('.ent-chip')];
    document.querySelector('#player').src = '/api/videos/v1/stream';
    chips[0].querySelector('.ent-play').onclick();
    const afterJump = {
      tab: APP.peek().tab,
      time: document.querySelector('#player').currentTime,
      transcriptScroll: APP.peek().views.asr.scrollTop,
      followHidden: document.querySelector('#followCurrent').hidden
    };
    APP.fns.onSummary({ status: 'running', id: 'v1' });
    APP.fns.renderPane();
    const runningText = pane.textContent;
    APP.fns.showSummaryError('模型连接超时');
    APP.fns.renderPane();
    const failedText = pane.textContent;
    data.llm_entities = [];
    APP.set({ summaryPhase: 'none', summaryError: '' });
    APP.fns.renderPane();
    const emptyText = pane.textContent;
    return {
      chipCount: chips.length, afterJump,
      runningText, failedText, emptyText,
      speakerHidden: document.querySelector('#speakerBar').hidden
    };
  },

  async entity_tool_filter_and_no_tool_list() {
    const entities = [
      { type: 'tool', name: 'Workbuddy', t: 1, score: 85, context: '演示' },
      { type: 'tool', name: 'Python', t: 2, score: 72, context: '语言' },
      { type: 'ai', name: 'Whisper', t: 3, score: 82, context: '转写' },
      { type: 'term', name: 'Agent', t: 4, score: 70, context: '概念' }
    ];
    const data = baseData({ segments: [], llm_entities: entities });
    APP.set({ current: 'v1', data, tab: 'asr', speakerFilter: null, searchActive: false });
    APP.fns.render();
    const pane = document.querySelector('#pane');
    APP.fns.switchTab(document.querySelector('.tab[data-tab="ent"]'));
    const allText = pane.textContent;
    const filterLabels = [...pane.querySelectorAll('[data-ent-filter]')].map(b => b.textContent);
    pane.querySelector('[data-ent-filter="tool"]').onclick();
    const toolText = pane.textContent;
    const toolChips = [...pane.querySelectorAll('.ent-chip')].map(el => el.textContent);
    APP.set({ summary: {
      status: 'done', model: 'mock', provider: 'test', overview: '概要',
      highlights: [], chapters: [], tools: ['Workbuddy', 'Python'], takeaways: [],
      sources: [], entities, scoring: {}
    } });
    APP.fns.renderSummary();
    const sumText = document.querySelector('#sumBody').textContent;
    return {
      allText, toolText, toolChips, filterLabels,
      sumText, sumHasToolList: sumText.includes('工具清单'),
      sumChipNames: [...document.querySelectorAll('#sumBody .ent-chip')].map(el => el.textContent)
    };
  },

  async entity_url_chips() {
    const entities = [
      { type: 'tool', name: '官网工具', t: 5, score: 88, context: '演示',
        url: 'https://example.com/tool' },
      { type: 'term', name: '危险实体', t: 9, score: 70, url: 'javascript:alert(1)' },
      { type: 'term', name: '相对路径', t: 10, score: 65, url: '/relative/path' },
      { type: 'term', name: '锚点实体', t: 11, score: 64, url: '#fragment' },
      { type: 'term', name: '无链接实体', t: 12, score: 66 }
    ];
    const data = baseData({
      segments: [{ idx: 0, start: 0, end: 1, text: '语音', speaker: null }],
      llm_entities: entities
    });
    APP.set({ current: 'v1', data, tab: 'asr', speakerFilter: null, searchActive: false });
    APP.fns.render();
    const pane = document.querySelector('#pane');
    APP.fns.switchTab(document.querySelector('.tab[data-tab="ent"]'));
    const chips = [...pane.querySelectorAll('.ent-chip')];
    const byName = name => chips.find(c => c.textContent.includes(name));
    const linkChip = byName('官网工具');
    const unsafe = byName('危险实体');
    const relative = byName('相对路径');
    const fragment = byName('锚点实体');
    const plain = byName('无链接实体');
    const pick = (chip, cls) => chip.querySelector(cls);
    const link = pick(linkChip, '.ent-link');
    const linkSearch = pick(linkChip, '.ent-search');
    const linkPlay = pick(linkChip, '.ent-play');
    const unsafeLink = pick(unsafe, '.ent-link');
    const relativeLink = pick(relative, '.ent-link');
    const fragmentLink = pick(fragment, '.ent-link');
    const plainLink = pick(plain, '.ent-link');
    const plainSearch = pick(plain, '.ent-search');
    const plainPlay = pick(plain, '.ent-play');
    const player = document.querySelector('#player');
    player.src = '/api/videos/v1/stream';
    player.currentTime = 0;
    linkPlay.onclick();
    const linkJumped = player.currentTime;
    plainPlay.onclick();
    const plainJumped = player.currentTime;

    APP.set({ summary: {
      status: 'done', model: 'mock', provider: 'test', overview: '概要',
      highlights: [], chapters: [], tools: [], takeaways: [], sources: [],
      entities, scoring: {}
    } });
    APP.fns.renderSummary();
    const sumLink = document.querySelector('#sumBody .ent-link');
    const sumPlay = document.querySelector('#sumBody .ent-play');
    return {
      linkTag: linkChip._tag,
      linkHref: link.getAttribute('href'),
      linkTarget: link.getAttribute('target'),
      linkRel: link.getAttribute('rel'),
      linkAria: link.getAttribute('aria-label'),
      linkSearchHref: linkSearch.getAttribute('href'),
      linkPlayDataT: linkPlay.getAttribute('data-t'),
      linkJumped,
      seekCount: pane.querySelectorAll('.ent-play[data-t]').length,
      unsafeLinkHref: unsafeLink.getAttribute('href'),
      relativeLinkHref: relativeLink.getAttribute('href'),
      fragmentLinkHref: fragmentLink.getAttribute('href'),
      plainLinkHref: plainLink.getAttribute('href'),
      plainSearchHref: plainSearch.getAttribute('href'),
      plainPlayDataT: plainPlay.getAttribute('data-t'),
      plainJumped,
      sumLinkHref: sumLink ? sumLink.getAttribute('href') : null,
      sumLinkRel: sumLink ? sumLink.getAttribute('rel') : null,
      sumPlayDataT: sumPlay ? sumPlay.getAttribute('data-t') : null
    };
  },

  async entity_game_type_link() {
    const entities = [
      { type: 'game', name: '示例游戏', t: 7, score: 90, context: '试玩',
        url: 'https://example.com/game' },
      { type: 'resource', name: '示例课程', t: 9, score: 80, context: '推荐',
        url: 'javascript:alert(1)' }
    ];
    const data = baseData({
      segments: [{ idx: 0, start: 0, end: 1, text: '语音', speaker: null }],
      llm_entities: entities
    });
    APP.set({ current: 'v1', data, tab: 'asr', speakerFilter: null, searchActive: false });
    APP.fns.render();
    const pane = document.querySelector('#pane');
    APP.fns.switchTab(document.querySelector('.tab[data-tab="ent"]'));
    const chips = [...pane.querySelectorAll('.ent-chip')];
    const byName = name => chips.find(c => c.textContent.includes(name));
    const game = byName('示例游戏');
    const resource = byName('示例课程');
    const gameLink = game.querySelector('.ent-link');
    const gameSearch = game.querySelector('.ent-search');
    const gamePlay = game.querySelector('.ent-play');
    const resourceLink = resource.querySelector('.ent-link');
    const keyOf = el => el.querySelector('.k') ? el.querySelector('.k').textContent : '';
    APP.set({ summary: {
      status: 'done', model: 'mock', provider: 'test', overview: '概要',
      highlights: [], chapters: [], tools: [], takeaways: [], sources: [],
      entities, scoring: {}
    } });
    APP.fns.renderSummary();
    const sumGame = [...document.querySelectorAll('#sumBody .ent-chip')]
      .find(el => el.textContent.includes('示例游戏'));
    const sumGameLink = sumGame ? sumGame.querySelector('.ent-link') : null;
    return {
      chipCount: chips.length,
      gameTag: game._tag,
      gameHref: gameLink.getAttribute('href'),
      gameSearchHref: gameSearch.getAttribute('href'),
      gamePlayDataT: gamePlay.getAttribute('data-t'),
      gameClass: game.className,
      gameLabel: keyOf(game),
      gameText: game.textContent,
      resourceTag: resource._tag,
      resourceHref: resourceLink.getAttribute('href'),
      resourceClass: resource.className,
      resourceLabel: keyOf(resource),
      groups: [...pane.querySelectorAll('.ent-group')].map(el => el.textContent),
      sumGameHref: sumGameLink ? sumGameLink.getAttribute('href') : null,
      sumGameClass: sumGame ? sumGame.className : ''
    };
  },

  async summary_running_restores_persisted_start() {
    await flush();
    const startedAt = '2026-11-29 10:00:00';
    return {
      phase: APP.peek().summaryPhase,
      started: document.querySelector('#sumElapsed').dataset.start || '',
      expected: new Date(startedAt.replace(' ', 'T')).toISOString(),
      body: document.querySelector('#sumBody').textContent,
      summarizePosts: APP.details().filter(r => r.method === 'POST' && /\/summarize/.test(r.url)).length
    };
  },

  async summary_timing_single_trigger() {
    const data = baseData();
    data.video.finished_at = new Date(Date.now() - 15000).toISOString();
    APP.set({ current: 'v1', data, tab: 'asr', speakerFilter: null, searchActive: false });
    APP.fns.onSummary({ status: 'running', id: 'v1' });
    const elapsed = document.querySelector('#sumElapsed');
    const running = {
      hidden: elapsed.hidden,
      live: elapsed.classList.contains('live'),
      text: elapsed.textContent,
      started: elapsed.dataset.start,
      phase: APP.peek().summaryPhase
    };
    APP.fns.tickElapsed();
    const afterTick = elapsed.textContent;
    APP.set({ summary: {
      status: 'done', model: 'deepseek-chat', overview: '概要',
      highlights: [], chapters: [], entities: [], tools: [], takeaways: [], sources: [],
      scoring: { total_ms: 12345, search_ms: 1000, map_ms: 2000, reduce_ms: 3000,
                 min_entity: 50, min_highlight: 45 }
    } });
    APP.fns.renderSummary();
    const done = {
      hidden: elapsed.hidden,
      live: elapsed.classList.contains('live'),
      text: elapsed.textContent,
      bodyHasTotal: document.querySelector('#sumBody').textContent.includes('12.3s')
    };
    APP.fns.showSummaryError('网络失败');
    const failed = { hidden: elapsed.hidden, model: document.querySelector('#sumModel').textContent };
    APP.fns.onSummary({ status: 'skipped', id: 'v1' });
    const skipped = {
      hidden: elapsed.hidden,
      body: document.querySelector('#sumBody').textContent,
      model: document.querySelector('#sumModel').textContent
    };
    const before = APP.requests().length;
    await APP.fns.onDone('v1');
    await APP.fns.onDone('v1');
    await APP.fns.onSummary({ status: 'running', id: 'v1' });
    const newRequests = APP.requests().slice(before);
    return {
      running, afterTick, done, failed, skipped,
      newRequests,
      summarizePosts: newRequests.filter(r => /\/summarize/.test(r))
    };
  },

  async job_source_link() {
    await flush();
    const remote = linkOf('aaaa11112222');
    const local = linkOf('bbbb33334444');
    const unsafe = linkOf('cccc55556666');
    const plainHttp = linkOf('dddd77778888');
    const acts = rowOf('aaaa11112222') ? rowOf('aaaa11112222').querySelector('.job-acts') : null;
    const kids = acts ? [...acts.children] : [];
    const linkIndex = remote ? kids.indexOf(remote) : -1;
    const delIndex = kids.findIndex(el => el.getAttribute('data-act') === 'del');
    let stopped = false;
    if (remote && typeof remote.onclick === 'function') {
      remote.onclick({ target: remote, stopPropagation() { stopped = true; } });
    }
    return {
      remoteHref: remote ? remote.getAttribute('href') : null,
      remoteTarget: remote ? remote.getAttribute('target') : null,
      remoteRel: remote ? remote.getAttribute('rel') : null,
      remoteAria: remote ? remote.getAttribute('aria-label') : null,
      plainHttpHref: plainHttp ? plainHttp.getAttribute('href') : null,
      localLink: !!local,
      unsafeLink: !!unsafe,
      linkBeforeDelete: linkIndex >= 0 && delIndex >= 0 && linkIndex < delIndex,
      deleteTag: delIndex >= 0 ? kids[delIndex]._tag : null,
      stopped,
      current: APP.peek().current
    };
  },

  async job_stage_timings() {
    await flush();
    const stagesOf = id => [...rowOf(id).querySelectorAll('.job-stage')].map(el => el.textContent);
    const elapsedOf = id => {
      const chip = rowOf(id).querySelector('.chip-elapsed');
      return chip ? chip.textContent : '';
    };
    const stageTextOf = async id => {
      APP.set({ current: id, data: baseData() });
      await APP.fns.loadList();
      const el = document.querySelector('#stageText');
      return {
        text: el.textContent,
        hasTitle: Object.prototype.hasOwnProperty.call(el, 'title')
      };
    };
    const item = (id, patch) => Object.assign({
      id, title: '任务 ' + id, platform: 'local', status: 'done', progress: 100,
      cover_path: '', ocr_enabled: 1, duration: 60, source: 'D:\\videos\\' + id + '.mp4'
    }, patch);
    listItems = [
      item('stg1', {
        backend: 'local', started_at: '2026-11-29 10:00:00', finished_at: '2026-11-29 10:02:00',
        stage_timings: { asr: 12345, diarize: 40, ocr: 8200, vision: 3100 }
      }),
      item('stg2', {
        backend: 'doubao', status: 'processing', stage: '字幕转写',
        started_at: '2026-11-29 10:00:00',
        stage_timings: { asr: 5000, diarize: 1000, ocr: 0 }
      }),
      item('stg3', {
        backend: 'local', status: 'failed', stage: '', error: '识别失败',
        started_at: '2026-11-29 10:00:00', finished_at: '2026-11-29 10:00:30',
        stage_timings: { asr: 0, diarize: 0, ocr: 0, vision: 0 }
      })
    ];
    await APP.fns.loadList();
    const main = rowOf('stg1').querySelector('.job-main');
    const kids = [...main.children];
    const local = {
      stages: stagesOf('stg1'),
      elapsed: elapsedOf('stg1'),
      acts: [...rowOf('stg1').querySelectorAll('.job-act')].map(el =>
        el.getAttribute('data-act') || (el.classList.contains('job-link') ? 'link' : el._tag)),
      stagesBeforeActs: kids.indexOf(main.querySelector('.job-stages')) >= 0 &&
        kids.indexOf(main.querySelector('.job-stages')) < kids.indexOf(main.querySelector('.job-acts'))
    };
    const cloud = { stages: stagesOf('stg2'), elapsed: elapsedOf('stg2') };
    const zero = { stages: stagesOf('stg3') };
    const localText = await stageTextOf('stg1');
    const cloudText = await stageTextOf('stg2');
    const failedText = await stageTextOf('stg3');
    return { local, cloud, zero, localText, cloudText, failedText };
  },

  async job_stage_patch() {
    await flush();
    const base = {
      id: 'pat1', title: '局部更新任务', platform: 'local', status: 'done', progress: 100,
      cover_path: '', ocr_enabled: 1, duration: 60, source: 'D:\\videos\\pat1.mp4',
      backend: 'local', started_at: '2026-11-29 10:00:00', finished_at: '2026-11-29 10:01:00'
    };
    const snapshot = el => ({
      stages: [...el.querySelectorAll('.job-stage')].map(node => node.textContent),
      elapsed: (el.querySelector('.chip-elapsed') || {}).textContent || '',
      acts: el.querySelectorAll('.job-act').length
    });
    const setTimings = timings => {
      listItems = [Object.assign({}, base, { stage_timings: timings })];
    };
    setTimings({ asr: 1000 });
    await APP.fns.loadList();
    const first = rowOf('pat1');
    const before = snapshot(first);
    setTimings({ asr: 9000, ocr: 2000, vision: 1500 });
    await APP.fns.loadList();
    const second = rowOf('pat1');
    const after = snapshot(second);
    setTimings({ asr: 0 });
    await APP.fns.loadList();
    const third = rowOf('pat1');
    const cleared = snapshot(third);
    return {
      sameNodes: first === second && second === third,
      before, after, cleared
    };
  },

  async job_active_selection() {
    await flush();
    const read = () => [...document.querySelectorAll('#list .job')].map(el => ({
      id: el.dataset.id,
      active: el.classList.contains('active'),
      current: el.getAttribute('aria-current'),
      acts: el.querySelectorAll('.job-act').length
    }));
    const activeIds = rows => rows.filter(x => x.active).map(x => x.id);
    const a = listItems[0].id, b = listItems[1].id;
    const rowA = rowOf(a), rowB = rowOf(b);
    const actsBefore = [rowA.querySelectorAll('.job-act').length, rowB.querySelectorAll('.job-act').length];
    const initial = read();
    await rowA.onclick();
    await flush();
    const afterA = read();
    await rowB.onclick();
    await flush();
    const afterB = read();
    await APP.fns.loadList();
    const afterPatch = read();
    const sameNodes = rowOf(a) === rowA && rowOf(b) === rowB;
    // 改标题使 canPatch 失效，走全量重绘
    listItems = listItems.map((it, i) => i === 0 ? Object.assign({}, it, { title: it.title + ' 改名' }) : it);
    await APP.fns.loadList();
    const afterRedraw = read();
    return {
      a, b, initial, afterA, afterB, afterPatch, afterRedraw, sameNodes, actsBefore,
      actsAfter: [rowOf(a).querySelectorAll('.job-act').length, rowOf(b).querySelectorAll('.job-act').length],
      activeIds: {
        initial: activeIds(initial), afterA: activeIds(afterA), afterB: activeIds(afterB),
        afterPatch: activeIds(afterPatch), afterRedraw: activeIds(afterRedraw)
      }
    };
  },

  async visual_error_dedupe() {
    const pane = document.querySelector('#pane');
    const data = baseData();
    const count = (text, token) => text.split(token).length - 1;
    data.video.ocr_status = 'failed';
    data.video.ocr_error = '画面文字转写失败（已跳过）：模型加载失败';
    APP.set({ current: 'v1', data, tab: 'ocr', speakerFilter: null, searchActive: false });
    APP.fns.render();
    const modern = pane.textContent;
    data.video.ocr_error = '画面识别失败（已跳过）：模型加载失败';
    APP.fns.render();
    const legacy = pane.textContent;
    data.video.ocr_status = 'ok';
    data.video.vision_status = 'failed';
    data.video.vision_error = '画面语义转写失败（已降级）：请求超时';
    APP.fns.render();
    const semantic = pane.textContent;
    data.video.vision_error = '视觉增强失败（已降级）：请求超时';
    APP.fns.render();
    const semanticLegacy = pane.textContent;
    return {
      modern, legacy, semantic, semanticLegacy,
      modernCount: count(modern, '画面文字转写失败'),
      legacyCount: count(legacy, '画面文字转写失败'),
      semanticCount: count(semantic, '画面语义转写失败'),
      semanticLegacyCount: count(semanticLegacy, '画面语义转写失败'),
      modernRetired: modern.includes('画面识别失败'),
      semanticRetired: semantic.includes('视觉增强')
    };
  },

  async speaker_fallback_chinese() {
    const pane = document.querySelector('#pane');
    APP.set({
      current: 'v1',
      data: baseData({
        segments: [
          { idx: 0, start: 0, end: 1, text: '甲', speaker: 0 },
          { idx: 1, start: 1, end: 2, text: '乙', speaker: 1 }
        ],
        speakers: []
      }),
      tab: 'asr', speakerFilter: null, searchActive: false
    });
    APP.fns.render();
    return { labels: [...pane.querySelectorAll('.row')].map(spkLabel) };
  },

  async summary_button_labels() {
    const label = () => document.querySelector('#sumRefreshLabel').textContent;
    APP.set({
      current: 'v1', data: baseData(), tab: 'asr', speakerFilter: null,
      searchActive: false, summary: null, summaryPhase: 'none'
    });
    await APP.fns.loadSummary();
    const idle = { label: label(), body: document.querySelector('#sumBody').textContent };
    APP.set({ summary: {
      status: 'done', model: 'deepseek-chat', overview: '概要',
      highlights: [], chapters: [], entities: [], tools: [], takeaways: [], sources: [],
      scoring: { total_ms: 1000 }
    } });
    APP.fns.renderSummary();
    const done = { label: label(), body: document.querySelector('#sumBody').textContent };
    APP.fns.showSummaryError('网络失败');
    const failed = { label: label(), body: document.querySelector('#sumBody').textContent };
    return { idle, done, failed };
  },

  async job_labels() {
    await flush();
    const rows = {};
    [...document.querySelectorAll('#list .job')].forEach(row => {
      const parts = [...row.querySelector('.m').children]
        .map(el => el.textContent.trim()).filter(Boolean);
      const chip = row.querySelector('.chip');
      rows[row.dataset.id] = { status: chip ? chip.textContent.trim() : '', parts };
    });
    const platforms = [...document.querySelectorAll('#platformFilter option')]
      .map(o => o.textContent.trim());
    return { rows, platforms };
  },

  async reprocess_dialog_defaults() {
    const dialog = document.querySelector('#reprocessDialog');
    if (!dialog) return { exists: false };
    const currentData = baseData();
    Object.assign(currentData.video, {
      backend: 'doubao', asr_backend_override: null, options_customized: 1,
      asr_enabled: 0, ocr_enabled: 1, vision_enabled: 1, diarization_enabled: 0
    });
    APP.set({ current: 'v1', data: currentData, tab: 'asr', speakerFilter: null, searchActive: false });
    const beforePosts = APP.details().filter(r => r.method === 'POST' && /\/reprocess$/.test(r.url)).length;
    await APP.fns.jobAction('reprocess', 'v1');
    const before = {
      open: dialog.hasAttribute('open'),
      backend: document.querySelector('#reprocessBackend').value,
      asr: document.querySelector('#reprocessAsr').checked,
      ocr: document.querySelector('#reprocessOcr').checked,
      vision: document.querySelector('#reprocessVision').checked,
      diarization: document.querySelector('#reprocessDiarization').checked,
      posts: APP.details().filter(r => r.method === 'POST' && /\/reprocess$/.test(r.url)).length - beforePosts,
      nativeCalls: APP.peek().nativeCalls
    };
    document.querySelector('#reprocessBackend').value = 'local';
    for (const [suffix, checked] of Object.entries({Asr: true, Ocr: false, Vision: false, Diarization: true})) {
      document.querySelector('#reprocess' + suffix).checked = checked;
    }
    await APP.fns.submitReprocess();
    const request = APP.details().find(r => r.method === 'POST' && /\/reprocess$/.test(r.url));
    return {
      exists: true, before, body: request && request.body,
      closed: !dialog.hasAttribute('open'),
      sumBody: document.querySelector('#sumBody').textContent,
      stageText: document.querySelector('#stageText').textContent
    };
  },

  async delete_confirm_wording() {
    const dialog = document.querySelector('#deleteDialog');
    if (!dialog) return { exists: false };
    APP.set({
      current: 'v1', data: baseData(), tab: 'asr',
      speakerFilter: null, searchActive: false
    });
    await APP.fns.jobAction('del', 'v1');
    const opened = {
      open: dialog.hasAttribute('open'),
      message: document.querySelector('#deleteMessage').textContent,
      deletes: APP.details().filter(r => r.method === 'DELETE').length,
      current: APP.peek().current
    };
    document.querySelector('#deleteCancel').onclick();
    return {
      exists: true, opened,
      closed: !dialog.hasAttribute('open'),
      deletesAfterCancel: APP.details().filter(r => r.method === 'DELETE').length,
      current: APP.peek().current,
      nativeCalls: APP.peek().nativeCalls
    };
  },

  async speaker_rename_dialog() {
    const dialog = document.querySelector('#renameDialog');
    const input = document.querySelector('#renameSpeakerName');
    const error = document.querySelector('#renameError');
    const form = document.querySelector('#renameForm');
    if (!dialog || !input || !error || !form) return { exists: false };
    const puts = () => APP.details().filter(r => r.method === 'PUT' && /\/speakers\//.test(r.url));
    const speakers = [
      { id: '0', label: '张三', name: '张三' },
      { id: '1', label: '李四', name: '李四' }
    ];
    APP.set({
      current: 'v1',
      data: baseData({
        segments: [
          { idx: 0, start: 0, end: 1, text: '甲', speaker: 0 },
          { idx: 1, start: 1, end: 2, text: '乙', speaker: 1 }
        ],
        speakers
      }),
      tab: 'asr', speakerFilter: '0', searchActive: false
    });
    APP.fns.render();
    const labelFor = [...document.querySelectorAll('#renameDialog label')]
      .map(el => el.getAttribute('for')).filter(Boolean);
    document.querySelector('#renameSpeaker').onclick();
    const opened = {
      open: dialog.hasAttribute('open'),
      value: input.value,
      name: input.getAttribute('name'),
      labels: labelFor,
      title: document.querySelector('#renameTitle') ? document.querySelector('#renameTitle').textContent : ''
    };
    // 空白不提交
    input.value = '   ';
    APP.fire(form, 'submit', { preventDefault() {} });
    await flush(8);
    const blank = {
      open: dialog.hasAttribute('open'),
      puts: puts().length,
      error: error.textContent
    };
    // 取消不发 PUT
    document.querySelector('#renameCancel').onclick();
    const cancelled = {
      open: dialog.hasAttribute('open'),
      puts: puts().length,
      label: speakers[0].label
    };
    // 重新打开应回填当前姓名，正常提交走 PUT
    document.querySelector('#renameSpeaker').onclick();
    const reopened = { value: input.value, error: error.textContent };
    input.value = '  王五  ';
    APP.fire(form, 'submit', { preventDefault() {} });
    await flush(8);
    const saved = {
      open: dialog.hasAttribute('open'),
      puts: puts().length,
      body: (puts()[0] || {}).body || null,
      url: (puts()[0] || {}).url || '',
      label: speakers[0].label,
      tabLabels: [...document.querySelectorAll('#speakerTabs [data-speaker]')]
        .map(el => el.textContent),
      rowSpeaker: spkLabel(document.querySelector('#pane .row')),
      error: error.textContent
    };
    // 失败在对话框内提示，且不关闭对话框
    failSpeakersOnce = true;
    document.querySelector('#renameSpeaker').onclick();
    input.value = '失败名';
    APP.fire(form, 'submit', { preventDefault() {} });
    await flush(8);
    const failed = {
      open: dialog.hasAttribute('open'),
      puts: puts().length,
      error: error.textContent,
      label: speakers[0].label,
      submitDisabled: document.querySelector('#renameSubmit').disabled
    };
    return {
      exists: true, opened, blank, cancelled, reopened, saved, failed,
      nativeCalls: APP.peek().nativeCalls
    };
  },

  async delete_dialog_failure_toast() {
    const dialog = document.querySelector('#deleteDialog');
    if (!dialog) return { exists: false };
    APP.set({
      current: 'v1', data: baseData(), tab: 'asr',
      speakerFilter: null, searchActive: false
    });
    await APP.fns.jobAction('del', 'v1');
    failDeleteOnce = true;
    await document.querySelector('#deleteConfirm').onclick();
    const toastEl = document.querySelector('#toast');
    return {
      exists: true,
      deletes: APP.details().filter(r => r.method === 'DELETE').length,
      open: dialog.hasAttribute('open'),
      current: APP.peek().current,
      dataNull: APP.peek().data === null,
      toast: toastEl ? toastEl.textContent : '',
      toastClass: toastEl ? toastEl.className : '',
      nativeCalls: APP.peek().nativeCalls
    };
  },

  async failure_toasts() {
    await flush();
    failCreateOnce = true;
    document.querySelector('#url').value = 'https://example.com/video';
    await document.querySelector('#go').onclick();
    const createToast = document.querySelector('#toast');
    const created = {
      text: createToast ? createToast.textContent : '',
      cls: createToast ? createToast.className : '',
      goDisabled: document.querySelector('#go').disabled
    };
    listItems = [{
      id: 'fail1fail1fa', title: '失败操作任务', platform: 'local', status: 'processing',
      progress: 10, cover_path: '', ocr_enabled: 1, duration: 60,
      source: 'D:\\videos\\fail1.mp4'
    }];
    await APP.fns.loadList();
    failPauseOnce = true;
    await APP.fns.jobAction('pause', 'fail1fail1fa');
    const pauseToast = document.querySelector('#toast');
    return {
      created,
      pause: {
        text: pauseToast ? pauseToast.textContent : '',
        cls: pauseToast ? pauseToast.className : ''
      },
      nativeCalls: APP.peek().nativeCalls
    };
  },

  async empty_states_naming() {
    const pane = document.querySelector('#pane');
    const data = baseData({ segments: [], ocr: [], visual: [], llm_entities: [] });
    data.video.ocr_status = 'skipped';
    data.video.vision_status = 'skipped';
    APP.set({ current: 'v1', data, tab: 'asr', speakerFilter: null, searchActive: false });
    APP.fns.render();
    const transcript = pane.textContent;
    APP.fns.switchTab(document.querySelector('.tab[data-tab="ocr"]'));
    const visual = pane.textContent;
    APP.fns.switchTab(document.querySelector('.tab[data-tab="ent"]'));
    const entities = pane.textContent;
    return { transcript, visual, entities };
  },

  async sse_snapshot_seq_ordering() {
    const data = baseData();
    data.video.status = 'processing';
    data.video.stage = '字幕转写';
    APP.set({
      current: 'v1', data, tab: 'asr', speakerFilter: null,
      searchActive: false, lastSeq: 0, streamOn: true
    });
    APP.fns.openStream('v1', 0, 0);
    const stage = () => document.querySelector('#stageText').textContent;
    const status = () => APP.peek().data && APP.peek().data.video
      ? APP.peek().data.video.status : null;
    APP.emitStream({ type: 'snapshot', id: 'v1', seq: 10, status: 'processing',
                     stage: '字幕转写', progress: 40, error: '' });
    const snapshot = { stage: stage(), status: status(), lastSeq: APP.peek().lastSeq };
    APP.emitStream({ type: 'status', status: 'paused', seq: 8 });
    APP.emitStream({ type: 'stage', stage: '旧阶段', seq: 9 });
    const stale = { stage: stage(), status: status(), lastSeq: APP.peek().lastSeq };
    APP.emitStream({ type: 'status', status: 'paused', seq: 11 });
    const newerStatus = { stage: stage(), status: status(), lastSeq: APP.peek().lastSeq };
    APP.emitStream({ type: 'stage', stage: '新阶段', seq: 12 });
    const newerStage = { stage: stage(), lastSeq: APP.peek().lastSeq };
    APP.emitStream({ type: 'segment', idx: 7,
                     segment: { start: 7, end: 8, text: '无序号的补发段', speaker: null } });
    const noSeqSegment = {
      lastIdx: APP.peek().lastIdx,
      rows: [...document.querySelectorAll('#pane .row')].map(row => row.textContent)
    };
    // 握手补发的非状态事件（如 ready）即使 seq 早于快照也必须生效，
    // 否则断线期间到达的 ready/speakers/deleted 会被整段丢弃。
    APP.emitStream({ type: 'ready', id: 'v1', seq: 9 });
    const replayReady = { src: document.querySelector('#player').src };
    return { snapshot, stale, newerStatus, newerStage, noSeqSegment, replayReady,
             streamCount: APP.streamCount() };
  },

  async sse_snapshot_without_seq_keeps_events() {
    const data = baseData();
    data.video.status = 'processing';
    data.video.stage = '字幕转写';
    APP.set({
      current: 'v1', data, tab: 'asr', speakerFilter: null,
      searchActive: false, lastSeq: 0, streamOn: true
    });
    APP.fns.openStream('v1', 0, 0);
    APP.emitStream({ type: 'snapshot', id: 'v1', status: 'processing',
                     stage: '字幕转写', progress: 10, error: '' });
    const afterSnapshot = {
      stage: document.querySelector('#stageText').textContent,
      lastSeq: APP.peek().lastSeq
    };
    APP.emitStream({ type: 'status', status: 'paused', seq: 4 });
    return {
      afterSnapshot,
      stage: document.querySelector('#stageText').textContent,
      status: APP.peek().data.video.status,
      lastSeq: APP.peek().lastSeq
    };
  },

  async select_clears_previous_task_view() {
    const old = baseData({
      segments: [{ idx: 0, start: 0, end: 1, text: '旧任务字幕', speaker: 0 }],
      speakers: [{ id: 0, label: '旧说话人' }],
      ocr: [{ start: 0, text: '旧画面字' }],
      visual: [{ start: 0, text: '旧语义' }],
      llm_entities: [{ type: 'person', name: '旧实体' }]
    });
    old.video.status = 'done';
    old.video.id = 'old';
    APP.set({
      current: 'old', data: old, tab: 'asr', speakerFilter: null, searchActive: false,
      summaryPhase: 'done', summary: {
        status: 'done', overview: '旧任务总结', highlights: [], chapters: [],
        entities: [], tools: [], takeaways: [], sources: [], scoring: {}
      }
    });
    APP.fns.render();
    APP.fns.renderSummary();
    document.querySelector('#stageText').textContent = '已完成';
    document.querySelector('#banner').classList.add('show');
    document.querySelector('#bannerText').textContent = '旧横幅';
    document.querySelector('#sumState').textContent = '分段 1 · 实体 1';
    const player = document.querySelector('#player');
    player.src = '/api/videos/old/stream';
    player.currentTime = 12;
    player.paused = false;
    const pane = document.querySelector('#pane');
    const sumBody = document.querySelector('#sumBody');
    const pending = APP.fns.select('v1');
    const immediate = {
      pane: pane.textContent,
      sum: sumBody.textContent,
      stage: document.querySelector('#stageText').textContent,
      banner: document.querySelector('#banner').classList.contains('show'),
      speakerHidden: document.querySelector('#speakerBar').hidden,
      playerSrc: player.src,
      paused: player.paused,
      sumState: document.querySelector('#sumState').textContent,
      elapsedHidden: document.querySelector('#sumElapsed').hidden,
      refreshLabel: document.querySelector('#sumRefreshLabel').textContent,
      dataNull: APP.peek().data === null
    };
    await pending;
    await flush();
    return {
      immediate,
      after: {
        pane: pane.textContent,
        dataVideo: APP.peek().data && APP.peek().data.video.id,
        stage: document.querySelector('#stageText').textContent
      }
    };
  },

  async select_failure_safe_empty() {
    const old = baseData({
      segments: [{ idx: 0, start: 0, end: 1, text: '旧任务字幕', speaker: 0 }],
      speakers: [{ id: 0, label: '旧说话人' }]
    });
    old.video.status = 'done';
    old.video.id = 'old';
    APP.set({
      current: 'old', data: old, tab: 'asr', speakerFilter: null,
      searchActive: false, summaryPhase: 'done'
    });
    APP.fns.render();
    document.querySelector('#stageText').textContent = '已完成';
    document.querySelector('#banner').classList.add('show');
    document.querySelector('#bannerText').textContent = '旧横幅';
    document.querySelector('#sumBody').textContent = '旧任务总结';
    document.querySelector('#sumState').textContent = '分段 1 · 实体 0';
    const player = document.querySelector('#player');
    player.src = '/api/videos/old/stream';
    player.paused = false;
    listItems = [{
      id: 'v1', title: '新任务', platform: 'local', status: 'processing',
      progress: 10, cover_path: '', ocr_enabled: 1, duration: 60,
      source: 'D:\\videos\\v1.mp4'
    }];
    await APP.fns.loadList();
    failTimelineOnce = true;
    await rowOf('v1').onclick();
    await flush();
    const s = APP.peek();
    const toastEl = document.querySelector('#toast');
    return {
      current: s.current,
      dataNull: s.data === null,
      pane: document.querySelector('#pane').textContent,
      sum: document.querySelector('#sumBody').textContent,
      sumState: document.querySelector('#sumState').textContent,
      stage: document.querySelector('#stageText').textContent,
      banner: document.querySelector('#banner').classList.contains('show'),
      playerSrc: player.src,
      paused: player.paused,
      toast: toastEl ? toastEl.textContent : '',
      toastClass: toastEl ? toastEl.className : '',
      rows: document.querySelectorAll('#pane .row').length
    };
  },

  async delete_cleanup_paths() {
    const setup = () => {
      APP.set({
        current: 'v1',
        data: baseData({
          segments: [{ idx: 0, start: 0, end: 1, text: '待删字幕', speaker: 0 }],
          speakers: [{ id: 0, label: '张三' }]
        }),
        tab: 'asr', speakerFilter: null, searchActive: false,
        summaryPhase: 'done', summary: {
          status: 'done', overview: '待删总结', highlights: [], chapters: [],
          entities: [], tools: [], takeaways: [], sources: [], scoring: {}
        }
      });
      APP.fns.render();
      APP.fns.renderSummary();
      document.querySelector('#stageText').textContent = '已完成';
      document.querySelector('#banner').classList.add('show');
      document.querySelector('#bannerText').textContent = '横幅';
      document.querySelector('#sumState').textContent = '分段 1 · 实体 0';
      const player = document.querySelector('#player');
      player.src = '/api/videos/v1/stream';
      player.paused = false;
    };
    const snapshot = () => ({
      current: APP.peek().current,
      dataNull: APP.peek().data === null,
      pane: document.querySelector('#pane').textContent,
      sum: document.querySelector('#sumBody').textContent,
      sumState: document.querySelector('#sumState').textContent,
      stage: document.querySelector('#stageText').textContent,
      banner: document.querySelector('#banner').classList.contains('show'),
      playerSrc: document.querySelector('#player').src,
      paused: document.querySelector('#player').paused,
      speakerHidden: document.querySelector('#speakerBar').hidden
    });
    setup();
    APP.fns.onDeleted('v1');
    const sse = snapshot();
    setup();
    await APP.fns.jobAction('del', 'v1');
    await document.querySelector('#deleteConfirm').onclick();
    const local = snapshot();
    return { sse, local };
  },

  async summary_draft_key() {
    await flush();
    const key = document.querySelector('#setKey');
    const lastBody = (method, url) => {
      const rows = APP.details().filter(row => row.method === method && row.url === url);
      return rows.length ? rows[rows.length - 1].body : null;
    };
    key.value = 'sk-typed-draft';
    await document.querySelector('#setTest').onclick();
    const typedTest = lastBody('POST', '/api/settings/test');
    key.value = '';
    await document.querySelector('#setTest').onclick();
    const blankTest = lastBody('POST', '/api/settings/test');
    key.value = 'sk-***masked';
    await document.querySelector('#setTest').onclick();
    const maskedTest = lastBody('POST', '/api/settings/test');
    key.value = 'sk-models-draft';
    await document.querySelector('#setModelFetch').onclick();
    const models = lastBody('POST', '/api/settings/models');
    return { typedTest, blankTest, maskedTest, models };
  },

  async speaker_tab_focus_restore() {
    const data = baseData({
      segments: [
        { idx: 0, start: 0, end: 1, text: '甲说话', speaker: 0 },
        { idx: 1, start: 1, end: 2, text: '乙说话', speaker: 1 }
      ],
      speakers: [{ id: '0', label: '张三' }, { id: '1', label: '李四' }]
    });
    APP.set({ current: 'v1', data, tab: 'asr', speakerFilter: null, searchActive: false });
    APP.fns.render();
    const tabs = () => [...document.querySelectorAll('#speakerTabs .speaker-tab')];
    const second = tabs()[2];
    second.focus();
    document.querySelector('#speakerTabs').onclick({ target: second, stopPropagation() {} });
    const selected = document.querySelector('#speakerTabs .speaker-tab[aria-selected="true"]');
    const clicked = {
      speakerFilter: APP.peek().speakerFilter,
      activeIsSelected: document.activeElement === selected,
      activeSpeaker: document.activeElement ? document.activeElement.dataset.speaker : null,
      activeTabIndex: document.activeElement ? document.activeElement.getAttribute('tabindex') : null,
      activeTag: document.activeElement ? document.activeElement._tag : null,
      selectedText: selected ? selected.textContent : '',
      tabIndexes: tabs().map(tab => tab.getAttribute('tabindex')),
      tabTags: tabs().map(tab => tab._tag)
    };
    const first = tabs()[0];
    first.focus();
    APP.fire(document.querySelector('#speakerTabs'), 'keydown',
             { key: 'ArrowRight', preventDefault() {}, target: first });
    const arrow = {
      activeSpeaker: document.activeElement ? document.activeElement.dataset.speaker : null,
      activeTag: document.activeElement ? document.activeElement._tag : null
    };
    // 不预先聚焦也能把焦点落到新选中的 tab（Safari/脚本点击路径）
    document.querySelector('#speakerTabs').onclick({ target: tabs()[0], stopPropagation() {} });
    const unfocusedClick = {
      activeIsSelected: document.activeElement === document.querySelector(
        '#speakerTabs .speaker-tab[aria-selected="true"]'),
      selectedText: document.querySelector('#speakerTabs .speaker-tab[aria-selected="true"]').textContent
    };
    return { clicked, arrow, unfocusedClick };
  },

  async entity_filter_focus_restore() {
    const entities = [
      { type: 'tool', name: 'Workbuddy', t: 1, score: 80, context: '工具' },
      { type: 'person', name: '张三', t: 2, score: 70, context: '人物' }
    ];
    const data = baseData({ segments: [], llm_entities: entities });
    APP.set({ current: 'v1', data, tab: 'asr', speakerFilter: null, searchActive: false });
    APP.fns.render();
    const pane = document.querySelector('#pane');
    APP.fns.switchTab(document.querySelector('.tab[data-tab="ent"]'));
    const toolButton = pane.querySelector('[data-ent-filter="tool"]');
    toolButton.focus();
    toolButton.click();
    const selected = pane.querySelector('[data-ent-filter="tool"]');
    const toolState = {
      activeIsSelected: document.activeElement === selected,
      activePressed: document.activeElement ? document.activeElement.getAttribute('aria-pressed') : null,
      activeText: document.activeElement ? document.activeElement.textContent : '',
      selectedPressed: selected ? selected.getAttribute('aria-pressed') : null,
      chipText: [...pane.querySelectorAll('.ent-chip')].map(el => el.textContent)
    };
    pane.querySelector('[data-ent-filter="all"]').click();
    const allButton = pane.querySelector('[data-ent-filter="all"]');
    return Object.assign({}, toolState, {
      allActiveIsSelected: document.activeElement === allButton,
      allPressed: allButton ? allButton.getAttribute('aria-pressed') : null,
      allChipCount: pane.querySelectorAll('.ent-chip').length
    });
  },

  async hint_escape_focus() {
    await flush();
    const settings = document.querySelector('#settings');
    const trigger = document.querySelector('#settingsBtn');
    const hint = document.querySelector('#settings .hint-icon');
    const provider = document.querySelector('#setProvider');
    const escape = { key: 'Escape' };
    trigger.focus();
    trigger.onclick();
    const opened = settings.classList.contains('show');
    const focusedOnOpen = document.activeElement === provider;
    APP.fire(document, 'keydown', escape);
    const plainEscape = {
      open: settings.classList.contains('show'),
      activeIsTrigger: document.activeElement === trigger,
      dismissedCount: document.querySelectorAll('.hint-icon.tip-dismissed').length
    };
    trigger.onclick();
    const reopened = settings.classList.contains('show');
    hint.focus();
    APP.fire(document, 'keydown', escape);
    const tipEscape = {
      open: settings.classList.contains('show'),
      activeIsHint: document.activeElement === hint,
      dismissed: hint.classList.contains('tip-dismissed'),
      tipOpen: hint.classList.contains('tip-open')
    };
    APP.fire(document, 'keydown', escape);
    const afterSecond = {
      open: settings.classList.contains('show'),
      activeIsTrigger: document.activeElement === trigger
    };
    return { opened, focusedOnOpen, plainEscape, reopened, tipEscape, afterSecond };
  },

  async local_round_preset_no_second_reset() {
    const old = baseData({
      segments: [
        { idx: 0, start: 0, end: 1, text: '旧段一', speaker: null },
        { idx: 1, start: 1, end: 2, text: '旧段二', speaker: null }
      ]
    });
    old.video.status = 'done';
    old.video.stage = '已完成';
    APP.set({ current: 'v1', data: old, tab: 'asr', speakerFilter: null,
              searchActive: false, lastIdx: 1, lastSeq: 9, streamOn: true,
              resumeWaitId: null });
    APP.fns.openStream('v1', 2, 9);
    await APP.fns.jobAction('reprocess', 'v1');
    const streamsBefore = APP.streamCount();
    await APP.fns.submitReprocess();
    const reprocessSubmit = {
      status: APP.peek().data.video.status,
      stage: APP.peek().data.video.stage,
      lastIdx: APP.peek().lastIdx,
      streams: APP.streamCount() - streamsBefore
    };
    APP.emitStream({ type: 'snapshot', id: 'v1', stream_id: 'boot-a', seq: 10,
                     status: 'processing', stage: '重新处理中 · doubao',
                     progress: 10, error: '' });
    await flush();
    const reprocessSnapshot = {
      status: APP.peek().data.video.status,
      stage: APP.peek().data.video.stage,
      segments: (APP.peek().data.segments || []).length,
      lastIdx: APP.peek().lastIdx,
      streams: APP.streamCount() - streamsBefore
    };

    const cdata = baseData({
      segments: [{ idx: 0, start: 0, end: 1, text: '中断前旧段', speaker: null }]
    });
    cdata.video.status = 'interrupted';
    cdata.video.stage = '已中断';
    APP.fns.closeStream();
    APP.set({ current: 'v1', data: cdata, tab: 'asr', speakerFilter: null,
              searchActive: false, lastIdx: 0, lastSeq: 20, streamOn: false,
              resumeWaitId: null });
    const continueBefore = APP.streamCount();
    await document.querySelector('#continueBtn').onclick();
    const continueSubmit = {
      status: APP.peek().data.video.status,
      stage: APP.peek().data.video.stage,
      lastIdx: APP.peek().lastIdx,
      streams: APP.streamCount() - continueBefore
    };
    APP.emitStream({ type: 'snapshot', id: 'v1', stream_id: 'boot-a', seq: 21,
                     status: 'processing', stage: '重试中', progress: 5, error: '' });
    await flush();
    const continueSnapshot = {
      status: APP.peek().data.video.status,
      stage: APP.peek().data.video.stage,
      segments: (APP.peek().data.segments || []).length,
      lastIdx: APP.peek().lastIdx,
      streams: APP.streamCount() - continueBefore
    };
    return { reprocessSubmit, reprocessSnapshot, continueSubmit, continueSnapshot };
  },

  async terminal_tab_idle_poll_detects_remote_round() {
    const idleStatus = config.idleStatus || 'done';
    const idleStage = idleStatus === 'failed' ? '失败'
      : idleStatus === 'interrupted' ? '已中断' : '已完成';
    const terminalItem = { id: 'v1', title: '已完成任务', platform: 'local', status: idleStatus,
                       stage: idleStage, progress: idleStatus === 'done' ? 100 : 40,
                       cover_path: '', duration: 60, source: 'D:\\videos\\v1.mp4' };
    APP.setListItems([terminalItem]);
    APP.setTimeline({ video: { id: 'v1', status: 'processing', stage: '继续处理',
                               tags: [], ocr_status: 'ok', ocr_error: '',
                               vision_status: 'skipped', vision_error: '' },
                      segments: [{ idx: 0, start: 0, end: 1, text: '新轮段', speaker: null }] });
    const old = baseData({
      segments: [{ idx: 0, start: 0, end: 1, text: '旧轮段', speaker: null }]
    });
    old.video.status = idleStatus;
    old.video.stage = idleStage;
    APP.set({ current: 'v1', data: old, tab: 'asr', speakerFilter: null,
              searchActive: false, lastIdx: 0, lastSeq: 9, streamOn: false });
    await APP.fns.loadList();
    const idleMs = APP.intervalSpecs().filter(ms => ms >= 5000);
    APP.setListItems([Object.assign({}, terminalItem, {
      status: 'processing', stage: '继续处理', progress: 5 })]);
    const streamsBefore = APP.streamCount();
    APP.tickIntervals();
    await flush(8);
    const s = APP.peek();
    const urls = APP.streamUrls();
    return {
      idleMs,
      status: s.data.video.status,
      stage: s.data.video.stage,
      segments: (s.data.segments || []).map(seg => seg.text),
      lastIdx: s.lastIdx,
      streams: APP.streamCount() - streamsBefore,
      url: urls[urls.length - 1] || '',
      idleAfter: APP.intervalSpecs().filter(ms => ms >= 5000)
    };
  },

  async remote_round_restores_full_timeline() {
    const segments = Array.from({ length: 1500 }, (_, i) =>
      ({ idx: i, start: i, end: i + 1, text: '新段' + i, speaker: null }));
    APP.setTimeline({ video: { id: 'v1', status: 'processing', stage: '继续处理',
                               tags: [], ocr_status: 'ok', ocr_error: '',
                               vision_status: 'skipped', vision_error: '' },
                      segments });
    const old = baseData({
      segments: [{ idx: 0, start: 0, end: 1, text: '旧段', speaker: null }]
    });
    old.video.status = 'done';
    old.video.stage = '已完成';
    APP.set({ current: 'v1', data: old, tab: 'asr', speakerFilter: null,
              searchActive: false, lastIdx: 0, lastSeq: 9, streamOn: true });
    APP.fns.openStream('v1', 1, 9);
    const streamsBefore = APP.streamCount();
    APP.emitStream({ type: 'status', status: 'processing', stage: '继续处理', seq: 10 });
    await flush(10);
    const s = APP.peek();
    const urls = APP.streamUrls();
    return {
      size: (s.data.segments || []).length,
      lastIdx: s.lastIdx,
      lastSeq: s.lastSeq,
      streams: APP.streamCount() - streamsBefore,
      url: urls[urls.length - 1] || '',
      first: s.data.segments.length ? s.data.segments[0].text : '',
      last: s.data.segments.length ? s.data.segments[s.data.segments.length - 1].text : '',
      paneRows: document.querySelectorAll('#pane .row').length
    };
  },

  async entity_filter_focus_keeps_scroll() {
    const entities = Array.from({ length: 40 }, (_, i) =>
      ({ type: 'tool', name: '工具' + i, t: i, score: 70, context: '工具' }));
    const data = baseData({ segments: [], llm_entities: entities });
    APP.set({ current: 'v1', data, tab: 'ent', speakerFilter: null,
              searchActive: false, lastIdx: -1, streamOn: false });
    APP.fns.render();
    const pane = document.querySelector('#pane');
    const tool = pane.querySelector('[data-ent-filter="tool"]');
    tool.focus();
    tool.click();
    pane.scrollTop = 320;
    APP.fire(pane, 'scroll', { target: pane });
    const saved = APP.peek().views.ent.scrollTop;
    const next = baseData({
      segments: [],
      llm_entities: entities.concat([{ type: 'person', name: '新人物', t: 1, score: 60 }])
    });
    APP.set({ data: next, summaryPhase: 'done' });
    APP.fns.renderPane();
    return {
      saved,
      after: pane.scrollTop,
      focused: document.activeElement ? document.activeElement.getAttribute('data-ent-filter') : null,
      focusedTag: document.activeElement ? document.activeElement._tag : null
    };
  },

  async other_tab_resume_marker() {
    APP.setTimeline({ video: { id: 'v1', status: 'processing', stage: '继续处理',
                                tags: [], ocr_status: 'ok', ocr_error: '',
                                vision_status: 'skipped', vision_error: '' }, segments: [] });
    const data = baseData({
      segments: [
        { idx: 0, start: 0, end: 1, text: '旧段一', speaker: null },
        { idx: 1, start: 1, end: 2, text: '旧段二', speaker: null }
      ]
    });
    APP.set({ current: 'v1', data, tab: 'asr', speakerFilter: null, searchActive: false,
              lastIdx: 1, streamOn: true, resumeWaitId: null });
    APP.fns.openStream('v1', 2, 0);
    const streamsBefore = APP.streamCount();
    APP.emitStream({ type: 'status', status: 'processing', stage: '继续处理' });
    await flush();
    const cleared = {
      marker: APP.peek().resumeWaitId,
      segments: (APP.peek().data.segments || []).map(seg => seg.text),
      lastIdx: APP.peek().lastIdx,
      streams: APP.streamCount() - streamsBefore
    };
    APP.emitStream({ type: 'segment', idx: 0,
                     segment: { start: 0, end: 1, text: '从头重跑段', speaker: null } });
    const afterRestart = {
      segments: (APP.peek().data.segments || []).map(seg => seg.text),
      lastIdx: APP.peek().lastIdx
    };
    const snapshotData = baseData({
      segments: [{ idx: 0, start: 0, end: 1, text: '快照旧段', speaker: null }]
    });
    APP.set({ current: 'v1', data: snapshotData, lastIdx: 0, streamOn: true, resumeWaitId: null });
    APP.fns.closeStream();
    APP.fns.openStream('v1', 1, 0);
    APP.emitStream({ type: 'snapshot', id: 'v1', seq: 1, status: 'processing',
                     stage: '继续处理', progress: 5, error: '' });
    await flush();
    const snapshotCleared = {
      marker: APP.peek().resumeWaitId,
      segments: (APP.peek().data.segments || []).map(seg => seg.text),
      lastIdx: APP.peek().lastIdx
    };
    return { cleared, afterRestart, snapshotCleared };
  },

  async other_tab_new_round_resets_cursor() {
    const stage = config.roundStage || '继续处理';
    const source = config.roundSource || 'status';
    APP.setTimeline({ video: { id: 'v1', status: 'processing', stage,
                               tags: [], ocr_status: 'ok', ocr_error: '',
                               vision_status: 'skipped', vision_error: '' }, segments: [] });
    const old = baseData({
      segments: [
        { idx: 0, start: 0, end: 1, text: '旧轮段一', speaker: null },
        { idx: 1, start: 1, end: 2, text: '旧轮段二', speaker: null }
      ],
      ocr: [{ start: 0, end: 1, text: '旧轮画面字' }],
      llm_entities: [{ type: 'person', name: '旧轮实体' }]
    });
    old.video.status = config.oldStatus || 'done';
    old.video.stage = config.oldStage || '已完成';
    const seedSummary = prefix => {
      APP.set({ summary: { overview: prefix + '总结', model: prefix + '模型' },
                summaryPhase: 'done', summaryError: prefix + '错误' });
      document.querySelector('#sumBody').innerHTML = prefix + '总结正文';
      document.querySelector('#sumModel').textContent = prefix + '模型';
      document.querySelector('#sumState').textContent = '分段 2 · 实体 1';
      const elapsed = document.querySelector('#sumElapsed');
      elapsed.hidden = false;
      elapsed.textContent = '⏱ 12.3秒';
      elapsed.dataset.start = '2026-11-29T10:00:00.000Z';
    };
    const summaryView = () => ({
      phase: APP.peek().summaryPhase,
      error: APP.peek().summaryError,
      hasSummary: APP.peek().summary,
      entities: (APP.peek().data.llm_entities || []).length,
      body: document.querySelector('#sumBody').textContent,
      model: document.querySelector('#sumModel').textContent,
      state: document.querySelector('#sumState').textContent,
      elapsedHidden: document.querySelector('#sumElapsed').hidden,
      elapsedText: document.querySelector('#sumElapsed').textContent,
      elapsedStart: document.querySelector('#sumElapsed').dataset.start || ''
    });
    APP.set({ current: 'v1', data: old, tab: 'asr', speakerFilter: null,
              searchActive: false, lastIdx: 1, lastSeq: 9, streamOn: true,
              resumeWaitId: '旧标记' });
    seedSummary('旧轮');
    const sendRoundEvent = async seq => {
      if (source.startsWith('snapshot')) {
        APP.emitStream({ type: 'snapshot', id: 'v1', stream_id: 'boot-x', seq,
                         status: 'processing',
                         stage: source === 'snapshotNoStage' ? '' : stage,
                         progress: 5, error: '' });
      } else {
        const payload = { type: 'status', status: 'processing', seq };
        if (source !== 'statusNoStage') payload.stage = stage;
        APP.emitStream(payload);
      }
      await flush();
    };
    APP.fns.openStream('v1', 2, 9);
    const streamsBefore = APP.streamCount();
    await sendRoundEvent(10);
    const afterStage = Object.assign(summaryView(), {
      segments: (APP.peek().data.segments || []).map(seg => seg.text),
      lastIdx: APP.peek().lastIdx,
      resumeWaitId: APP.peek().resumeWaitId,
      lastSeq: APP.peek().lastSeq,
      reconnected: APP.streamCount() - streamsBefore,
      pane: document.querySelector('#pane').textContent
    });
    // 同一轮次重复回放同一阶段（重连快照/补发）不得再清一次
    seedSummary('第二轮');
    const streamsAfterReset = APP.streamCount();
    await sendRoundEvent(11);
    const afterDuplicate = Object.assign(summaryView(), {
      reconnected: APP.streamCount() - streamsAfterReset
    });
    APP.emitStream({ type: 'segment', idx: 0,
                     segment: { start: 0, end: 1, text: '新轮段一', speaker: null },
                     progress: 41, seq: 12 });
    APP.emitStream({ type: 'segment', idx: 1,
                     segment: { start: 1, end: 2, text: '新轮段二', speaker: null },
                     progress: 42, seq: 13 });
    const afterSegments = {
      segments: (APP.peek().data.segments || []).map(seg => seg.text),
      lastIdx: APP.peek().lastIdx,
      rows: [...document.querySelectorAll('#pane .row')]
        .map(row => row.querySelector('.txt').textContent)
    };
    return { stage, source, afterStage, afterDuplicate, afterSegments };
  },

  async sse_processing_transition_keeps_round() {
    const old = baseData({
      segments: [{ idx: 0, start: 0, end: 1, text: '本轮已下载段', speaker: null }]
    });
    old.video.status = 'downloading';
    old.video.stage = '下载视频中';
    APP.set({ current: 'v1', data: old, tab: 'asr', speakerFilter: null,
              searchActive: false, lastIdx: 0, lastSeq: 9, streamOn: true,
              resumeWaitId: null,
              summary: { overview: '本轮总结', model: '本轮模型' },
              summaryPhase: 'done', summaryError: '本轮提示' });
    document.querySelector('#sumBody').innerHTML = '本轮总结正文';
    document.querySelector('#sumModel').textContent = '本轮模型';
    document.querySelector('#sumState').textContent = '分段 1 · 实体 0';
    const elapsed = document.querySelector('#sumElapsed');
    elapsed.hidden = false;
    elapsed.textContent = '⏱ 8.1秒';
    elapsed.dataset.start = '2026-11-29T10:00:00.000Z';
    APP.fns.openStream('v1', 1, 9);
    const streamsBefore = APP.streamCount();
    APP.emitStream({ type: 'status', status: 'processing', stage: '字幕转写', seq: 10 });
    return {
      segments: (APP.peek().data.segments || []).map(seg => seg.text),
      lastIdx: APP.peek().lastIdx,
      lastSeq: APP.peek().lastSeq,
      reconnected: APP.streamCount() - streamsBefore,
      summaryPhase: APP.peek().summaryPhase,
      summaryError: APP.peek().summaryError,
      hasSummary: APP.peek().summary,
      sumBody: document.querySelector('#sumBody').textContent,
      sumModel: document.querySelector('#sumModel').textContent,
      sumState: document.querySelector('#sumState').textContent,
      elapsedHidden: document.querySelector('#sumElapsed').hidden,
      elapsedStart: document.querySelector('#sumElapsed').dataset.start || ''
    };
  },

  async sse_stream_id_reset() {
    const data = baseData();
    data.video.status = 'processing';
    APP.set({
      current: 'v1', data, tab: 'asr', speakerFilter: null,
      searchActive: false, lastSeq: 0, streamOn: true
    });
    APP.fns.openStream('v1', 0, 0);
    const stage = () => document.querySelector('#stageText').textContent;
    APP.emitStream({ type: 'snapshot', id: 'v1', stream_id: 'boot-a', seq: 10,
                     status: 'processing', stage: '旧进程', progress: 10, error: '' });
    const before = { lastSeq: APP.peek().lastSeq, stage: stage() };
    APP.emitStream({ type: 'snapshot', id: 'v1', stream_id: 'boot-b', seq: 2,
                     status: 'processing', stage: '新进程', progress: 1, error: '' });
    const reset = { lastSeq: APP.peek().lastSeq, stage: stage() };
    APP.emitStream({ type: 'stage', stage: '重启后阶段', seq: 3 });
    const afterEvent = { lastSeq: APP.peek().lastSeq, stage: stage() };
    APP.emitStream({ type: 'snapshot', id: 'v1', stream_id: 'boot-b', seq: 5,
                     status: 'processing', stage: '同进程', progress: 2, error: '' });
    const sameStream = { lastSeq: APP.peek().lastSeq, stage: stage() };
    return { before, reset, afterEvent, sameStream };
  },

  async sse_reconnect_after_cursor_ahead() {
    const data = baseData();
    data.video.status = 'processing';
    APP.set({
      current: 'v1', data, tab: 'asr', speakerFilter: null,
      searchActive: false, lastSeq: 0, streamOn: true
    });
    APP.fns.openStream('v1', 0, 0);
    // 旧连接已推进到 seq=50；服务重启或缓存清理后本进程 current_seq 更低。
    APP.emitStream({ type: 'snapshot', id: 'v1', stream_id: 'boot-a', seq: 50,
                     status: 'processing', stage: '字幕转写', progress: 40, error: '' });
    const beforeReconnect = APP.peek().lastSeq;
    // 客户端按本地游标重连；新服务端把 after>current_seq 视为不可信并从 0 补发。
    APP.fns.openStream('v1', 0, 50);
    const reconnectUrl = APP.streamUrls()[APP.streamUrls().length - 1];
    APP.emitStream({ type: 'snapshot', id: 'v1', stream_id: 'boot-a', seq: 2,
                     status: 'processing', stage: '字幕转写', progress: 40, error: '' });
    const afterSnapshot = APP.peek().lastSeq;
    // 补发中排在快照之后、但序号仍小于旧游标的状态事件不能被吞掉。
    APP.emitStream({ type: 'status', status: 'paused', stage: '已暂停', seq: 3 });
    const afterReplay = {
      lastSeq: APP.peek().lastSeq,
      status: APP.peek().data.video.status,
      stageText: document.querySelector('#stageText').textContent
    };
    return { beforeReconnect, reconnectUrl, afterSnapshot, afterReplay };
  },

  async entity_aria_escaping() {
    const entities = [
      { type: 'tool', name: 'Tom & Jerry <Live>', t: 5, score: 88, context: 'A&B' }
    ];
    const data = baseData({ segments: [], llm_entities: entities });
    APP.set({ current: 'v1', data, tab: 'asr', speakerFilter: null, searchActive: false });
    APP.fns.render();
    const pane = document.querySelector('#pane');
    APP.fns.switchTab(document.querySelector('.tab[data-tab="ent"]'));
    const chip = pane.querySelector('.ent-chip');
    const link = chip.querySelector('.ent-link');
    const search = chip.querySelector('.ent-search');
    const play = chip.querySelector('.ent-play');
    const icon = (el) => el.querySelector('.ent-ico');
    const use = (el) => {
      const svg = icon(el);
      const node = svg ? svg.querySelector('use') : null;
      return node ? node.getAttribute('href') : null;
    };
    return {
      linkAria: link.getAttribute('aria-label'),
      searchAria: search.getAttribute('aria-label'),
      playAria: play.getAttribute('aria-label'),
      linkTag: link._tag,
      searchTag: search._tag,
      playTag: play._tag,
      linkIconTag: icon(link) ? icon(link)._tag : null,
      linkIconHref: use(link),
      searchIconTag: icon(search) ? icon(search)._tag : null,
      searchIconHref: use(search),
      playIconTag: icon(play) ? icon(play)._tag : null,
      playIconHref: use(play)
    };
  },

  async theme_state() {
    const root = document.documentElement;
    const snapshot = () => ({
      theme: root.dataset.theme,
      accent: root.dataset.accent,
      storedTheme: sandbox.localStorage.getItem('theme'),
      storedAccent: sandbox.localStorage.getItem('accent'),
      pressed: Object.fromEntries([...document.querySelectorAll('.swatch')]
        .map(button => [button.dataset.a, button.getAttribute('aria-pressed')])),
      labels: Object.fromEntries([...document.querySelectorAll('.swatch')]
        .map(button => [button.dataset.a, button.getAttribute('aria-label')]))
    });
    const initial = snapshot();
    const rose = document.querySelector('.swatch[data-a="rose"]');
    if (!rose) throw new Error('缺少玫瑰红色块');
    rose.onclick();
    const afterClick = snapshot();
    document.querySelector('#darkToggle').onclick();
    const afterDark = snapshot();
    return { initial, afterClick, afterDark };
  }
};

(async () => {
  let payload;
  try {
    if (!scenarios[scenarioName]) throw new Error('unknown scenario: ' + scenarioName);
    payload = { ok: true, result: await scenarios[scenarioName]() };
  } catch (e) {
    payload = { ok: false, error: String((e && e.stack) || e) };
  }
  process.stdout.write(JSON.stringify(payload) + '\n');
})();
"""


# 任务行夹具：一条远程原链接、一条本地文件、一条非法伪协议（后端不应产出，前端仍须拒渲染）
LIST_ITEMS = [
    {"id": "aaaa11112222", "title": "远程视频", "platform": "bilibili", "status": "done",
     "progress": 100, "cover_path": "", "ocr_enabled": 1, "duration": 60,
     "source": "https://www.bilibili.com/video/BV1xx411c7mD"},
    {"id": "bbbb33334444", "title": "本地文件", "platform": "local", "status": "done",
     "progress": 100, "cover_path": "", "ocr_enabled": 1, "duration": 0,
     "source": "D:\\videos\\local.mp4"},
    {"id": "cccc55556666", "title": "可疑链接", "platform": "unknown", "status": "done",
     "progress": 100, "cover_path": "", "ocr_enabled": 1, "duration": 0,
     "source": "javascript:alert(1)"},
    {"id": "dddd77778888", "title": "HTTP 原链接", "platform": "web", "status": "done",
     "progress": 100, "cover_path": "", "ocr_enabled": 1, "duration": 0,
     "source": "http://example.com/watch"},
]

# 选中态夹具：两条同状态任务，专门验证切换后旧 active 是否残留
ACTIVE_LIST_ITEMS = [
    {"id": "act1act1act1", "title": "任务甲", "platform": "local", "status": "done",
     "progress": 100, "cover_path": "", "ocr_enabled": 1, "duration": 60,
     "source": "D:\\videos\\act1.mp4"},
    {"id": "act2act2act2", "title": "任务乙", "platform": "local", "status": "done",
     "progress": 100, "cover_path": "", "ocr_enabled": 1, "duration": 60,
     "source": "D:\\videos\\act2.mp4"},
]


PROVIDER_FIXTURE = {"providers": [
    {"id": "deepseek", "label": "DeepSeek", "api_base": "https://api.deepseek.com/v1",
     "default_model": "deepseek-chat"},
    {"id": "moonshot", "label": "月之暗面 Kimi", "api_base": "https://api.moonshot.cn/v1",
     "default_model": "moonshot-v1-8k"},
    {"id": "zhipu", "label": "智谱 GLM", "api_base": "https://open.bigmodel.cn/api/paas/v4",
     "default_model": "glm-4-flash"},
]}

MODEL_FIXTURE = {"models": [
    {"id": "moonshot-v1-32k"}, {"id": "moonshot-v1-128k"}, "kimi-latest"
]}

JOB_LABEL_ITEMS = [
    {"id": "pen1pen1pen1", "title": "排队任务", "platform": "douyin", "status": "pending",
     "progress": 0, "cover_path": "", "ocr_enabled": 1, "duration": 60},
    {"id": "dow1dow1dow1", "title": "下载任务", "platform": "bilibili", "status": "downloading",
     "progress": 10, "cover_path": "", "ocr_enabled": 1, "duration": 60},
    {"id": "pro1pro1pro1", "title": "处理任务", "platform": "youtube", "status": "processing",
     "progress": 40, "cover_path": "", "ocr_enabled": 1, "duration": 60},
    {"id": "awt1awt1awt1", "title": "确认任务", "platform": "local", "status": "awaiting_confirm",
     "progress": 25, "cover_path": "", "ocr_enabled": 1, "duration": 60},
    {"id": "pau1pau1pau1", "title": "暂停任务", "platform": "douyin", "status": "paused",
     "progress": 40, "cover_path": "", "ocr_enabled": 1, "duration": 60},
    {"id": "int1int1int1", "title": "中断任务", "platform": "bilibili", "status": "interrupted",
     "progress": 40, "cover_path": "", "ocr_enabled": 1, "duration": 60},
    {"id": "don1don1don1", "title": "完成任务", "platform": "youtube", "status": "done",
     "progress": 100, "cover_path": "", "ocr_enabled": 1, "duration": 60},
    {"id": "fai1fai1fai1", "title": "失败任务", "platform": "local", "status": "failed",
     "progress": 40, "cover_path": "", "ocr_enabled": 1, "duration": 60},
]


@unittest.skipUnless(NODE, "需要本机 Node.js 才能执行前端行为测试")
class FrontendBehaviorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.harness = os.path.join(cls.tmp.name, "harness.js")
        with open(cls.harness, "w", encoding="utf-8") as f:
            f.write(HARNESS_JS)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_scenario(self, name, config=None):
        cmd = [NODE, self.harness, APP_JS, name]
        if config is not None:
            cmd.append(json.dumps(config, ensure_ascii=False))
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, cwd=ROOT)
        lines = [line for line in (proc.stdout or "").splitlines() if line.strip()]
        if not lines:
            self.fail("harness 无输出：rc=%s stderr=%s" % (proc.returncode, proc.stderr))
        try:
            payload = json.loads(lines[-1])
        except ValueError:
            self.fail("harness 输出不是 JSON：%r stderr=%s" % (lines[-1], proc.stderr))
        if not payload.get("ok"):
            self.fail("场景 %s 执行失败：%s" % (name, payload.get("error")))
        return payload["result"]

    def test_web_import_uses_global_settings_and_never_sends_local_options(self):
        r = self.run_scenario("import_uses_global_settings")
        self.assertTrue(r["exists"], "网页缺少处理方式选择器")
        self.assertEqual(r["titles"], ["字幕转写", "字幕图文", "画面理解",
                                       "访谈对话", "全量分析", "自定义"])
        self.assertFalse(r["inHeader"], "顶栏不应再出现处理方式控件")
        self.assertTrue(r["inSettings"], "处理方式控件应迁移到设置面板")
        self.assertFalse(r["customHidden"], "四个处理项开关应始终可见并可直接勾选")
        self.assertFalse(r["cloudElement"], "付费说明应使用提示气泡，不应占据文档流")
        self.assertEqual(r["names"], {
            "preset": "task_preset", "asr": "asr_enabled", "ocr": "ocr_enabled",
            "vision": "vision_enabled", "diarization": "diarization_enabled"})
        self.assertEqual(r["initial"], {"preset": "asr_ocr",
                                        "boxes": [True, True, False, False]})
        self.assertEqual(r["draft"], {"preset": "full",
                                      "boxes": [True, True, True, True]})
        self.assertEqual(set(r["body"]), {"url"},
                         "导入不得携带处理项，避免形成任务级局部覆盖")
        self.assertEqual(r["body"]["url"], r"D:\videos\lesson.mp4")

    def test_task_settings_presets_sync_summary_and_save_global_switches(self):
        r = self.run_scenario("task_settings_sync_and_save")
        self.assertEqual(r["initial"]["preset"], "asr_ocr")
        self.assertEqual(r["initial"]["boxes"],
                         {"Asr": True, "Ocr": True, "Vision": False, "Diarization": False})
        self.assertEqual(r["interview"]["preset"], "interview")
        self.assertEqual(r["interview"]["boxes"],
                         {"Asr": True, "Ocr": True, "Vision": False, "Diarization": True})
        self.assertIn("说话人分离", r["interview"]["summary"])
        self.assertEqual(r["full"]["preset"], "full")
        self.assertEqual(r["full"]["boxes"],
                         {"Asr": True, "Ocr": True, "Vision": True, "Diarization": True})
        self.assertIn("画面语义转写", r["full"]["summary"])
        self.assertEqual(r["custom"]["preset"], "custom",
                         "不匹配任何预设的勾选组合必须精确回落到自定义")
        self.assertEqual(r["custom"]["boxes"],
                         {"Asr": True, "Ocr": False, "Vision": True, "Diarization": True})
        self.assertIn("字幕转写", r["custom"]["summary"])
        self.assertNotIn("画面文字转写", r["custom"]["summary"])
        self.assertEqual(r["body"]["task_preset"], "custom")
        self.assertEqual([r["body"][key] for key in
                          ("asr_enabled", "ocr_enabled", "vision_enabled",
                           "diarization_enabled")], [True, False, True, True])
        self.assertIn("已保存", r["toast"]["text"])
        self.assertIn("ok", r["toast"]["className"])
        self.assertFalse(r["legacyMessage"], "保存提示应走非文档流 toast，不再占用面板高度")

    def test_task_preset_changes_update_vision_settings_visibility(self):
        r = self.run_scenario("task_preset_updates_vision_box")
        self.assertTrue(r["initial"]["visionHidden"])
        self.assertFalse(r["initial"]["visionChecked"])
        self.assertEqual(r["full"], {
            "preset": "full", "visionChecked": True, "visionHidden": False})
        self.assertEqual(r["interview"], {
            "preset": "interview", "visionChecked": False, "visionHidden": True})

    def test_provider_switch_fills_api_base_and_default_model(self):
        r = self.run_scenario("provider_model_flow", {
            "providers": PROVIDER_FIXTURE, "models": MODEL_FIXTURE,
            "settings": {"provider": "deepseek", "model": "deepseek-chat",
                         "api_base": "https://api.deepseek.com/v1"}})
        self.assertEqual(r["initial"]["modelTag"], "select", "模型必须使用下拉框")
        self.assertEqual([row["value"] for row in r["initial"]["providers"]],
                         ["deepseek", "moonshot", "zhipu"],
                         "服务商下拉应来自 GET /api/providers 的预设列表")
        self.assertEqual(r["initial"]["provider"], "deepseek")
        self.assertEqual(r["initial"]["model"], "deepseek-chat")
        self.assertEqual(r["switched"], {
            "provider": "moonshot",
            "model": "moonshot-v1-8k",
            "base": "https://api.moonshot.cn/v1",
            "options": ["moonshot-v1-8k"],
        }, "切换国产服务商时应自动填 API 地址与默认主模型")

    def test_model_list_posts_draft_only_after_click_and_keeps_current(self):
        r = self.run_scenario("provider_model_flow", {
            "providers": PROVIDER_FIXTURE, "models": MODEL_FIXTURE,
            "settings": {"provider": "deepseek", "model": "deepseek-chat",
                         "api_base": "https://api.deepseek.com/v1"}})
        self.assertEqual(r["postsBeforeClick"], 0,
                         "未点击「获取模型列表」前不得请求模型接口")
        self.assertEqual(r["fetched"]["posts"], 1, "点击后应且只应请求一次模型接口")
        request = r["fetched"]["request"]
        self.assertEqual(request["method"], "POST")
        self.assertEqual(request["url"], "/api/settings/models")
        self.assertEqual(request["body"], {"values": {
            "provider": "moonshot", "model": "moonshot-v1-8k",
            "api_base": "https://api.moonshot.cn/v1"}},
            "模型接口必须收到当前草稿而不是已保存配置")
        self.assertEqual(r["fetched"]["options"],
                         ["moonshot-v1-8k", "moonshot-v1-32k",
                          "moonshot-v1-128k", "kimi-latest"],
                         "成功获取后应填充全部模型并保留当前值")
        self.assertEqual(r["fetched"]["model"], "moonshot-v1-8k",
                         "刷新模型列表不得丢掉当前选中的模型")
        self.assertIn("3", r["fetched"]["toast"])
        self.assertIn("ok", r["fetched"]["toastClass"])

    def test_manual_model_id_is_added_for_relay_station(self):
        r = self.run_scenario("provider_model_flow", {
            "providers": PROVIDER_FIXTURE, "models": MODEL_FIXTURE,
            "settings": {"provider": "deepseek", "model": "deepseek-chat",
                         "api_base": "https://api.deepseek.com/v1"}})
        self.assertEqual(r["added"]["model"], "relay-custom")
        self.assertIn("relay-custom", r["added"]["options"],
                      "手动添加的模型 ID 必须进入下拉框")
        self.assertEqual(r["added"]["input"], "", "添加后应清空输入框")
        self.assertIn("已添加", r["added"]["toast"])
        self.assertIn("ok", r["added"]["toastClass"])

    def test_model_fetch_uses_typed_key_and_reports_backend_error_via_toast(self):
        message = "API Key 无效或无权限，请在设置中检查后重试"
        r = self.run_scenario("model_fetch_error", {
            "providers": PROVIDER_FIXTURE,
            "models": {"ok": False, "error": message},
            "settings": {"provider": "deepseek", "model": "deepseek-chat",
                         "api_base": "https://api.deepseek.com/v1"}})
        self.assertEqual(r["body"]["values"]["api_key"], "draft-key",
                         "获取模型列表时必须提交当前输入框中的密钥草稿")
        self.assertIn(message, r["toast"],
                      "后端返回的具体错误必须原样提示，而不是笼统的未获取到模型")
        self.assertIn("warn", r["toastClass"])

    def test_saved_custom_provider_values_survive_initialization(self):
        r = self.run_scenario("saved_provider_values", {
            "providers": PROVIDER_FIXTURE,
            "settings": {"provider": "relay", "model": "relay-model",
                         "api_base": "https://relay.example.com/v1"}})
        self.assertEqual(r["provider"], "relay",
                         "已保存但不在预设中的服务商不得被初始化覆盖")
        self.assertIn("relay", [row["value"] for row in r["providers"]],
                      "保存的自定义服务商应补进下拉框")
        self.assertEqual(r["model"], "relay-model",
                         "已保存的自定义模型不得被默认模型覆盖")
        self.assertEqual(r["base"], "https://relay.example.com/v1",
                         "已保存的 API 地址不得被初始化覆盖")
        self.assertEqual(r["modelPosts"], 0,
                         "初始化阶段不得自动请求模型列表")

    def test_reprocess_uses_task_options_only_when_marked_customized(self):
        r = self.run_scenario("reprocess_options_customized")
        self.assertTrue(r["exists"], "缺少原生重新处理对话框")
        self.assertEqual(r["legacy"], {
            "backend": "local", "Asr": True, "Ocr": True, "Vision": False, "Diarization": False
        }, "旧任务的非空处理项不得被误认为主动定制，应跟随最新全局设置")
        self.assertEqual(r["customized"], {
            "backend": "local", "Asr": False, "Ocr": True, "Vision": True, "Diarization": False
        }, "只有 options_customized=1 的重新处理任务才带入局部覆盖")

    def test_stage_duration_formatter_uses_minutes_and_seconds(self):
        r = self.run_scenario("duration_format")
        self.assertEqual(r["long"], "2分12.6秒")
        self.assertEqual(r["minutes"], "17分42秒")
        self.assertEqual(r["short"], "12.3秒")
        self.assertEqual(r["whole"], "5秒")
        self.assertEqual(r["zero"], "0秒")

    def test_speakers_event_patches_rows_without_rebuilding_pane(self):
        r = self.run_scenario("speakers_preserve")
        self.assertTrue(r["sameNodes"], "onSpeakers 重建了 pane 行节点")
        self.assertEqual(r["scrollTop"], 137, "onSpeakers 丢失了滚动位置")
        self.assertTrue(r["highlight"], "onSpeakers 丢失了当前行 .on 高亮")
        self.assertEqual(r["labels"], ["张三", "李四"], "说话人标签未就地更新")
        self.assertFalse(r["speakerBarHidden"], "有说话人时说话人栏应显示")

    def test_segment_in_search_mode_does_not_touch_search_results(self):
        r = self.run_scenario("search_no_insert")
        self.assertTrue(r["searchActive"])
        self.assertEqual(r["rowCountBefore"], r["rowCountAfter"], "搜索态收到了新的转写行")
        self.assertTrue(r["htmlUnchanged"], "搜索态 pane 内容被 segment 覆盖")
        self.assertTrue(r["paneKeptOnSpeakers"], "搜索态 onSpeakers 改动了搜索结果 pane")
        self.assertEqual(r["sumAfterSpeakers"], r["sumBefore"], "搜索态 onSpeakers 覆盖了搜索计数")
        self.assertEqual(r["sumAfterSegment"], r["sumBefore"], "搜索态 segment 覆盖了搜索计数")
        self.assertEqual(r["dataSegments"], 3, "segment 仍应进入 data.segments")
        self.assertEqual(r["lastIdx"], 2)

    def test_clearing_search_restores_speaker_bar(self):
        r = self.run_scenario("search_clear_restores_speakers")
        self.assertTrue(r["visibleBefore"], "初始有说话人时 speakerBar 应显示")
        self.assertTrue(r["hiddenDuring"], "搜索态应隐藏 speakerBar")
        self.assertFalse(r["hiddenAfterClear"], "清空搜索后 speakerBar 未恢复")
        self.assertFalse(r["searchActive"])

    def test_continue_clears_visual_speakers_filter_and_round_state(self):
        r = self.run_scenario("continue_resets")
        self.assertEqual(r["segments"], 0)
        self.assertEqual(r["ocr"], 0)
        self.assertEqual(r["visual"], 0, "继续后未清理 visual")
        self.assertEqual(r["speakers"], 0, "继续后未清理 speakers")
        self.assertEqual(r["llmEntities"], 0)
        self.assertIsNone(r["speakerFilter"], "继续后未清空 speakerFilter")
        self.assertFalse(r["searchActive"], "继续后未退出搜索态")
        self.assertEqual(r["searchValue"], "", "继续后未清空搜索框")
        self.assertIsNone(r["lastActiveIdx"], "继续后未清空当前行标记")
        self.assertTrue(r["followEnabled"], "继续后未恢复字幕跟随")
        self.assertEqual(r["lastIdx"], -1)
        self.assertTrue(r["speakerBarHidden"], "继续后说话人栏未隐藏")
        self.assertTrue(r["followHidden"], "继续后「回到当前」按钮未隐藏")
        self.assertIn("继续处理", r["sumBody"])
        self.assertTrue(all(v["query"] == "" and not v["active"] and v["scrollTop"] == 0
                            for v in r["views"].values()), "继续后视图搜索/滚动状态未清空")

    def test_queue_positions_follow_the_fifo_snapshot_without_stale_labels(self):
        r = self.run_scenario("queue_positions")
        self.assertNotIn("队列第", r["before"]["running"])
        self.assertIn("队列第 1 位", r["before"]["first"])
        self.assertIn("队列第 2 位", r["before"]["second"])
        self.assertIn("队列第 2 位", r["swapped"]["first"])
        self.assertIn("队列第 1 位", r["swapped"]["second"])
        self.assertNotIn("队列第", r["removed"])

    def test_module_status_is_visible_independent_and_never_overwrites_main_stage(self):
        r = self.run_scenario("module_status_is_independent")
        self.assertIsNotNone(r["waiting"], "缺少独立画面模块状态区")
        self.assertFalse(r["waiting"]["hidden"])
        self.assertIn("画面文字转写等待中", r["waiting"]["text"])
        self.assertIn("画面语义转写等待中", r["waiting"]["text"])
        self.assertIn("画面文字转写中", r["running"]["text"])
        self.assertIn("画面语义转写中", r["running"]["text"])
        self.assertEqual(r["running"]["mainStage"], "本地字幕转写中")
        self.assertNotIn("画面文字转写", r["ocrDone"]["text"])
        self.assertIn("画面语义转写中", r["ocrDone"]["text"])
        self.assertTrue(r["allDone"]["hidden"])

    def test_module_status_shows_real_ocr_frame_progress(self):
        r = self.run_scenario("ocr_frame_progress")
        self.assertIn("画面文字转写等待中", r["pending"]["text"])
        self.assertNotIn("已完成", r["pending"]["text"])
        self.assertEqual(r["pending"]["ariaLive"], "polite",
                         "首次状态出现应允许读屏播报")
        self.assertEqual(r["running"]["ariaLive"], "polite",
                         "状态从等待中切到处理中应播报")
        self.assertEqual(r["noReuse"]["ariaLive"], "off",
                         "仅帧数刷新不应反复打断读屏")
        self.assertEqual(r["running"]["total"], 12)
        self.assertEqual(r["running"]["done"], 3)
        self.assertEqual(r["running"]["reused"], 2)
        self.assertIn("画面文字转写中 已完成 3/12（复用 2）", r["running"]["text"])
        self.assertIn("画面语义转写中", r["running"]["text"])
        self.assertEqual(r["running"]["mainStage"], "本地字幕转写中")
        self.assertIn("已完成 7/12", r["noReuse"]["text"])
        self.assertNotIn("复用", r["noReuse"]["text"])
        # 刷新后的时间线没有帧字段：保持简短文案，绝不虚构 0/0
        self.assertIn("画面文字转写中", r["refreshed"]["text"])
        self.assertNotIn("已完成", r["refreshed"]["text"])
        self.assertNotIn("0/0", r["refreshed"]["text"])
        self.assertIsNone(r["refreshed"]["total"])
        self.assertIsNone(r["refreshed"]["done"])
        # 没有帧字段的迟到事件不能沿用上一轮的旧进度
        self.assertIsNone(r["cleared"]["total"])
        self.assertIsNone(r["cleared"]["done"])
        self.assertIsNone(r["cleared"]["reused"])
        self.assertIn("画面文字转写中", r["cleared"]["text"])
        self.assertNotIn("已完成", r["cleared"]["text"])

    def test_ocr_progress_sse_event_updates_module_status(self):
        r = self.run_scenario("ocr_progress_stream")
        self.assertEqual(r["total"], 10)
        self.assertEqual(r["done"], 4)
        self.assertEqual(r["reused"], 1)
        self.assertIn("画面文字转写中 已完成 4/10（复用 1）", r["text"])

    def test_reprocess_clears_visual_speakers_filter_and_round_state(self):
        r = self.run_scenario("reprocess_resets")
        self.assertEqual(r["segments"], 0)
        self.assertEqual(r["ocr"], 0)
        self.assertEqual(r["visual"], 0, "重跑后未清理 visual")
        self.assertEqual(r["speakers"], 0, "重跑后未清理 speakers")
        self.assertEqual(r["llmEntities"], 0)
        self.assertIsNone(r["speakerFilter"], "重跑后未清空 speakerFilter")
        self.assertFalse(r["searchActive"], "重跑后未退出搜索态")
        self.assertEqual(r["searchValue"], "", "重跑后未清空搜索框")
        self.assertIsNone(r["lastActiveIdx"], "重跑后未清空当前行标记")
        self.assertTrue(r["followEnabled"], "重跑后未恢复字幕跟随")
        self.assertEqual(r["lastIdx"], -1)
        self.assertTrue(r["speakerBarHidden"], "重跑后说话人栏未隐藏")
        self.assertTrue(r["followHidden"], "重跑后「回到当前」按钮未隐藏")
        self.assertIn("重新处理", r["sumBody"])
        self.assertTrue(all(v["query"] == "" and not v["active"] and v["scrollTop"] == 0
                            for v in r["views"].values()), "重跑后视图搜索/滚动状态未清空")

    def test_delete_current_task_hides_speaker_bar_and_guards_handlers(self):
        r = self.run_scenario("delete_state")
        self.assertTrue(r["visibleBefore"])
        self.assertEqual(r["deletesBeforeOpen"], 0)
        self.assertEqual(r["deletesOnOpen"], 0, "仅打开删除对话框就发出了 DELETE")
        self.assertEqual(r["deletesAfterCancel"], 0, "取消删除对话框仍发出了 DELETE")
        self.assertEqual(r["deletesAfterConfirm"], 1, "确认后应只发出一次 DELETE")
        self.assertTrue(r["barHidden"], "删除当前任务后说话人栏未隐藏")
        self.assertIsNone(r["current"])
        self.assertTrue(r["dataNull"])
        self.assertTrue(r["paneHtmlUnchanged"], "删除后迟到事件改写了 pane")
        self.assertEqual(r["nativeCalls"], [], "删除流程仍调用了原生 confirm/alert")
        self.assertIsNone(r["error"])

    def test_sse_deleted_hides_speaker_bar(self):
        r = self.run_scenario("sse_deleted")
        self.assertTrue(r["visibleBefore"])
        self.assertTrue(r["barHidden"], "SSE deleted 后说话人栏未隐藏")
        self.assertIsNone(r["current"])
        self.assertTrue(r["dataNull"])

    def test_deep_link_selects_existing_task_on_load(self):
        r = self.run_scenario("deep_link_selects",
                              {"search": "?vid=aaaa11112222", "items": LIST_ITEMS})
        self.assertEqual(r["current"], "aaaa11112222", "?vid= 未自动选中任务")
        self.assertEqual(r["dataVideoId"], "aaaa11112222", "深链未加载目标任务时间线")
        self.assertEqual(r["activeIds"], ["aaaa11112222"], "深链选中的任务行未高亮")
        self.assertEqual(r["rowIds"],
                         ["aaaa11112222", "bbbb33334444", "cccc55556666", "dddd77778888"])
        self.assertEqual(r["timelineRequests"], ["GET /api/videos/aaaa11112222/timeline"])
        self.assertEqual(r["stageText"], "已完成")

    def test_deep_link_opens_task_outside_latest_list(self):
        r = self.run_scenario("deep_link_selects",
                              {"search": "?vid=eeee55556666", "items": LIST_ITEMS})
        self.assertEqual(r["current"], "eeee55556666",
                         "合法深链不应因任务不在最新列表里而被丢弃")
        self.assertEqual(r["dataVideoId"], "eeee55556666", "深链未加载目标任务时间线")
        self.assertEqual(r["timelineRequests"],
                         ["GET /api/videos/eeee55556666/timeline"])
        self.assertEqual(r["activeIds"], [], "未出现在当前列表的深链任务没有可高亮的行")

    def test_deep_link_missing_task_is_judged_by_timeline_404(self):
        r = self.run_scenario("deep_link_missing", {
            "search": "?vid=ffffffffffff", "items": LIST_ITEMS,
            "missingTimeline": ["ffffffffffff"]})
        self.assertEqual(r["timelineRequests"],
                         ["GET /api/videos/ffffffffffff/timeline"],
                         "深链应直接以时间线请求判定任务是否存在")
        self.assertIn("未找到", r["toast"], "时间线 404 时应提示任务缺失")
        self.assertIsNone(r["current"], "404 后不应保留幽灵选中任务")
        self.assertTrue(r["dataNull"])

    def test_deep_link_rejects_invalid_id(self):
        r = self.run_scenario("deep_link_invalid",
                              {"search": "?vid=..%2F..%2Fetc%2Fpasswd", "items": LIST_ITEMS})
        self.assertIsNone(r["current"], "非法深链 id 不应选中任务")
        self.assertEqual(r["timelineRequests"], [], "非法深链 id 不应拼进 API 路径")
        self.assertFalse(r["toastEl"], "非法深链 id 不应提示成任务缺失")

    def test_deep_link_timeline_404_clears_active_and_aria_current_in_both_race_orders(self):
        items = LIST_ITEMS + [{
            "id": "ffffffffffff", "title": "列表里仍有、服务端已删", "platform": "local",
            "status": "done", "progress": 100, "cover_path": "", "ocr_enabled": 1,
            "duration": 0, "source": "D:\\videos\\gone.mp4"}]
        r = self.run_scenario("deep_link_missing_race", {
            "search": "?vid=ffffffffffff", "items": items,
            "missingTimeline": ["ffffffffffff"]})
        for key, label in (("afterLateTimeline404", "列表先渲染、timeline 404 后到"),
                           ("afterLateListRepaint", "timeline 404 先到、列表后重绘")):
            state = r[key]
            self.assertEqual(state["active"], [],
                             "%s：残留了 .active 选中行" % label)
            self.assertEqual(state["current"], [],
                             "%s：残留了 aria-current=true" % label)
            self.assertIsNone(state["selectedId"], "%s：仍保留幽灵 current" % label)
            self.assertTrue(state["dataNull"], "%s：仍保留幽灵任务数据" % label)
            self.assertIn("未找到", state["toast"], "%s：缺少任务缺失提示" % label)
            self.assertIn("未选择", state["stageText"], "%s：未回到未选择状态" % label)

    def test_subtitle_follow_centers_long_first_and_last_rows_in_real_viewport(self):
        r = self.run_scenario("transcript_geometry")
        self.assertEqual(r["rowCount"], 80)
        self.assertEqual(r["bufferCount"], 2, "缺少首/末段滚动缓冲，首末段无法居中")
        self.assertAlmostEqual(
            r["topBuffer"], r["viewport"] / 2 - r["longRowHeight"] / 2, delta=1,
            msg="顶部缓冲应按实际视口与首行行高计算")
        self.assertAlmostEqual(
            r["bottomBuffer"], r["viewport"] / 2 - r["longLastRowHeight"] / 2, delta=1,
            msg="底部缓冲应按实际视口与末行行高计算")
        self.assertGreater(r["longRowHeight"], r["viewport"] / 2,
                           "长行场景未按多行高度模拟")
        for key in ("first", "middle", "last"):
            self.assertLess(r[key]["error"], 1.0,
                            f"{key} 段未严格垂直居中：误差 {r[key]['error']}px")
            self.assertGreaterEqual(r[key]["scrollTop"], 0)
            self.assertLessEqual(r[key]["scrollTop"], r["maxScroll"])
        self.assertLess(r["firstAtTop"]["error"], 1.0,
                        "滚到顶部时首段未居中")
        self.assertLess(r["lastAtMax"]["error"], 1.0,
                        "滚到底部时末段未居中")
        self.assertTrue(r["firstAtTop"]["inside"], "滚到顶部时首段未完整可见")
        self.assertTrue(r["lastAtMax"]["inside"], "滚到底部时末段未完整可见")
        self.assertTrue(r["firstInside"], "首段虽居中但未完整落在视口内")
        self.assertTrue(r["lastInside"], "末段虽居中但未完整落在视口内")
        self.assertLessEqual(r["scrollHeight"], r["maxScroll"] + r["viewport"] + 0.5)

    def test_panel_views_are_isolated_and_follow_button_is_transcript_only(self):
        r = self.run_scenario("panel_isolation")
        self.assertEqual(r["tabs"], ["字幕转写", "画面转写", "关键实体"])
        self.assertTrue(all("：" in a for a in r["tabAria"]), "tab 短名之外应有 aria 说明")
        self.assertIn("说话人", r["tabAria"][0])
        self.assertIn("画面", r["tabAria"][1])
        self.assertIn("实体", r["tabAria"][2])
        self.assertTrue(all(len(t) > 0 for t in r["tabTitles"]), "tab 说明还应通过 title 提供")
        self.assertEqual(r["transcriptRows"], 2)
        self.assertTrue(r["speakerVisible"])
        self.assertEqual(r["visualRows"], 2, "画面视图应只渲染 OCR+视觉时间轴")
        self.assertEqual(r["entityChips"], 1)
        self.assertTrue(r["speakerHiddenOnVisual"], "画面视图不应残留说话人栏")
        self.assertTrue(r["followHiddenOnVisual"], "非转写面板不应显示「回到当前」")
        self.assertEqual(r["searchValueOnVisual"], "", "切换面板不应带出转写搜索词")
        self.assertTrue(r["speakerHiddenOnEntity"], "实体视图不应残留说话人栏")
        self.assertTrue(r["followHiddenOnEntity"], "实体视图不应显示「回到当前」")
        self.assertEqual(r["transcriptScrollRestored"], 137, "转写滚动位置在切换后未恢复")
        self.assertTrue(r["speakerVisibleAgain"], "回到转写后说话人栏应恢复")
        self.assertTrue(r["followHiddenAgain"], "切回转写不得凭空显示「回到当前」")
        self.assertEqual(r["filteredRows"], 1, "说话人筛选应只作用于转写")
        self.assertEqual(r["visualRowsWithFilter"], 2, "说话人筛选不得影响画面时间轴")
        self.assertTrue(r["speakerHiddenAfterFilter"], "画面面板不应因转写筛选显示说话人栏")
        self.assertIn("字幕转写", r["searchPlaceholderAsr"])

    def test_visual_view_merges_ocr_and_visual_facts_by_start_with_source_and_frame(self):
        r = self.run_scenario("visual_timeline")
        rows = r["rows"]
        self.assertEqual(len(rows), 4, "OCR 与视觉事实未合并到同一时间轴")
        self.assertEqual(r["startsSorted"], [1, 1, 3, 5], "画面时间轴未按 start 归并")
        self.assertEqual([row["src"] for row in rows],
                         ["画面文字", "画面语义", "画面语义", "画面文字"])
        self.assertTrue(all(row["frame"] for row in rows), "画面行缺少帧名")
        self.assertIn("f_0002.jpg", rows[1]["frame"])
        self.assertIn("图表原文", rows[2]["text"])
        self.assertIn("先出现的画面字", rows[0]["text"])
        self.assertEqual(r["seekedTo"], 1, "点击画面时间轴未跳转到对应时间")
        self.assertTrue(r["playerState"])

    def test_search_state_is_per_view_and_does_not_bleed_on_switch_or_clear(self):
        r = self.run_scenario("view_search_isolation")
        self.assertIn("alpha 语音结果", r["asrSearchText"])
        self.assertEqual(r["visualInputOnSwitch"], "", "画面视图继承了转写搜索词")
        self.assertIn("beta 画面结果", r["visualSearchText"])
        self.assertEqual(r["entityInputOnSwitch"], "", "实体视图继承了画面搜索词")
        self.assertIn("gamma 实体", r["entitySearchText"])
        self.assertEqual(r["asrInputRestored"], "alpha", "回到转写未恢复自己的搜索词")
        self.assertIn("alpha 语音结果", r["asrResultsRestored"])
        self.assertIn("普通语音", r["normalAfterClear"], "清空当前搜索未恢复转写内容")
        self.assertFalse(r["searchActiveAfterClear"])
        self.assertEqual(r["visualInputPreserved"], "beta", "清空转写搜索串到了画面视图")
        self.assertIn("beta 画面结果", r["visualResultsPreserved"])
        self.assertIn("画面语义", r["visualSources"], "画面搜索未区分画面语义来源")
        self.assertTrue(all("src=asr" in req or "src=ocr" in req or "src=ent" in req
                            for req in r["requests"]))
        self.assertTrue(any("src=asr" in req for req in r["requests"]))
        self.assertTrue(any("src=ocr" in req for req in r["requests"]))
        self.assertTrue(any("src=ent" in req for req in r["requests"]))

    def test_entity_view_owns_loading_error_empty_and_jump_state(self):
        r = self.run_scenario("entity_states_jump")
        self.assertEqual(r["chipCount"], 2)
        self.assertEqual(r["afterJump"]["tab"], "ent", "实体跳转不应切换面板")
        self.assertEqual(r["afterJump"]["time"], 1, "实体 chip 未跳转到时间点")
        self.assertEqual(r["afterJump"]["transcriptScroll"], 88, "实体跳转改写了转写滚动位置")
        self.assertTrue(r["afterJump"]["followHidden"])
        self.assertIn("正在提取关键实体", r["runningText"])
        self.assertIn("模型连接超时", r["failedText"])
        self.assertIn("尚未生成关键实体", r["emptyText"])
        self.assertTrue(r["speakerHidden"])

    def test_entity_tools_live_in_one_filterable_list_without_tool_list_section(self):
        r = self.run_scenario("entity_tool_filter_and_no_tool_list")
        self.assertIn("全部 4", r["filterLabels"][0])
        self.assertIn("工具 2", r["filterLabels"][1])
        self.assertIn("Workbuddy", r["allText"])
        self.assertIn("Whisper", r["allText"])
        self.assertIn("Workbuddy", r["toolText"])
        self.assertIn("Python", r["toolText"])
        self.assertNotIn("Whisper", r["toolText"], "工具筛选不应带出 AI 实体")
        self.assertEqual(len(r["toolChips"]), 2)
        self.assertTrue(any("Workbuddy" in text for text in r["toolChips"]))
        self.assertTrue(any("Python" in text for text in r["toolChips"]))
        self.assertFalse(r["sumHasToolList"], "右侧总结不应再出现独立的工具清单区块")
        self.assertEqual(len(r["sumChipNames"]), 4, "工具与实体只应渲染一份")

    def test_entity_chip_links_only_valid_urls_and_never_binds_seek(self):
        r = self.run_scenario("entity_url_chips")
        self.assertEqual(r["linkTag"], "span", "实体 chip 是动作容器，不再整块当链接")
        self.assertEqual(r["linkHref"], "https://example.com/tool")
        self.assertEqual(r["linkTarget"], "_blank", "实体链接应在新标签打开")
        self.assertIn("noopener", r["linkRel"])
        self.assertIn("noreferrer", r["linkRel"])
        self.assertIn("打开官网", r["linkAria"])
        self.assertTrue(r["linkSearchHref"].startswith("https://www.bing.com/search?q="),
                        "每个实体都应带搜索动作")
        self.assertEqual(r["linkPlayDataT"], "5")
        self.assertEqual(r["linkJumped"], 5, "播放图标应跳到实体时间点")
        self.assertEqual(r["seekCount"], 5, "每个实体都应有播放图标")
        self.assertTrue(r["unsafeLinkHref"].startswith("https://www.bing.com/search?q="),
                        "伪协议/无有效链接时，链接图标应退回搜索")
        self.assertNotIn("javascript", r["unsafeLinkHref"].lower())
        self.assertTrue(r["relativeLinkHref"].startswith("https://www.bing.com/search?q="))
        self.assertTrue(r["fragmentLinkHref"].startswith("https://www.bing.com/search?q="))
        self.assertTrue(r["plainLinkHref"].startswith("https://www.bing.com/search?q="),
                        "无链接实体应退回浏览器搜索")
        self.assertTrue(r["plainSearchHref"].startswith("https://www.bing.com/search?q="))
        self.assertEqual(r["plainPlayDataT"], "12")
        self.assertEqual(r["plainJumped"], 12)
        # 右侧总结面板与中栏实体视图共用 entityChip，契约一致
        self.assertEqual(r["sumLinkHref"], "https://example.com/tool")
        self.assertIn("noopener", r["sumLinkRel"])
        self.assertEqual(r["sumPlayDataT"], "5")

    def test_entity_game_type_renders_link_and_game_label(self):
        r = self.run_scenario("entity_game_type_link")
        self.assertEqual(r["chipCount"], 2)
        self.assertEqual(r["gameTag"], "span", "实体 chip 是动作容器")
        self.assertEqual(r["gameHref"], "https://example.com/game")
        self.assertTrue(r["gameSearchHref"].startswith("https://www.bing.com/search?q="))
        self.assertEqual(r["gamePlayDataT"], "7")
        self.assertIn("ent-game", r["gameClass"], "game 实体应使用 ent-game 胶囊")
        self.assertEqual(r["gameLabel"], "游戏", "game 类型的标签应为「游戏」")
        self.assertIn("示例游戏", r["gameText"])
        self.assertEqual(r["resourceTag"], "span",
                         "resource 实体无有效官网 url 时仍渲染为实体 chip")
        self.assertTrue(r["resourceHref"].startswith("https://www.bing.com/search?q="),
                        "无有效官网 url 时链接图标应退回搜索")
        self.assertIn("ent-resource", r["resourceClass"])
        self.assertEqual(r["resourceLabel"], "资料课程")
        self.assertEqual(r["groups"], ["游戏 · 1", "资料课程 · 1"],
                         "新增类型应按固定顺序单独分组")
        self.assertEqual(r["sumGameHref"], "https://example.com/game",
                         "右侧总结面板与实体视图共用同一套类型与链接渲染")
        self.assertIn("ent-game", r["sumGameClass"])

    def test_entity_action_aria_labels_are_escaped_once_and_icons_stay_svg(self):
        r = self.run_scenario("entity_aria_escaping")
        base = "工具 Tom &amp; Jerry &lt;Live&gt;"
        self.assertEqual(r["linkAria"], base + "，未找到官网，搜索（新标签页）",
                         "链接动作 aria-label 必须单次转义")
        self.assertEqual(r["searchAria"], base + "，搜索（新标签页）",
                         "搜索动作 aria-label 被重复转义")
        self.assertEqual(r["playAria"], base + "，播放 00:05",
                         "播放动作 aria-label 被重复转义")
        for key in ("linkAria", "searchAria", "playAria"):
            self.assertNotIn("&amp;amp;", r[key], "%s 出现双重转义" % key)
        for prefix, href in (("link", "#i-external"), ("search", "#i-search"),
                             ("play", "#i-seek")):
            self.assertEqual(r[prefix + "IconTag"], "svg",
                             "%s 动作的图标必须是矢量 SVG" % prefix)
            self.assertEqual(r[prefix + "IconHref"], href)
        self.assertEqual(r["linkTag"], "a")
        self.assertEqual(r["searchTag"], "a")
        self.assertEqual(r["playTag"], "button", "播放动作必须是原生 button")

    def test_speaker_tabs_restore_focus_to_selected_tab_after_redraw(self):
        r = self.run_scenario("speaker_tab_focus_restore")
        clicked = r["clicked"]
        self.assertEqual(clicked["speakerFilter"], "1")
        self.assertTrue(clicked["activeIsSelected"],
                        "说话人 tab 重绘后焦点落回未重建的旧节点或 body")
        self.assertEqual(clicked["activeSpeaker"], "1")
        self.assertEqual(clicked["activeTabIndex"], "0", "选中 tab 应保持 roving tabindex 0")
        self.assertEqual(clicked["activeTag"], "button", "说话人 tab 必须是原生 button")
        self.assertEqual(clicked["tabIndexes"].count("0"), 1,
                         "说话人 tab 只允许一个 tabindex=0")
        self.assertTrue(all(tag == "button" for tag in clicked["tabTags"]))
        self.assertEqual(r["arrow"]["activeSpeaker"], "0",
                         "左右方向键应移动焦点到下一个说话人 tab")
        self.assertEqual(r["arrow"]["activeTag"], "button")
        self.assertTrue(r["unfocusedClick"]["activeIsSelected"],
                        "点击未预先聚焦的说话人 tab 时，焦点仍应落到新选中项")
        self.assertEqual(r["unfocusedClick"]["selectedText"], "完整字幕")

    def test_entity_filter_restores_focus_to_pressed_button_after_redraw(self):
        r = self.run_scenario("entity_filter_focus_restore")
        self.assertTrue(r["activeIsSelected"],
                        "实体筛选重绘后焦点落回未重建的旧节点或 body")
        self.assertEqual(r["activePressed"], "true")
        self.assertEqual(r["activeText"], "工具 1")
        self.assertEqual(r["selectedPressed"], "true")
        self.assertEqual(len(r["chipText"]), 1, "工具筛选应只保留工具实体")
        self.assertTrue(r["allActiveIsSelected"],
                        "点击未预先聚焦的筛选按钮时，焦点仍应落到新选中项")
        self.assertEqual(r["allPressed"], "true")
        self.assertEqual(r["allChipCount"], 2)

    def test_summary_test_connection_sends_typed_key_and_backend_handles_blank_or_mask(self):
        r = self.run_scenario("summary_draft_key", {"models": MODEL_FIXTURE})
        typed = r["typedTest"]["values"]
        self.assertEqual(typed["api_key"], "sk-typed-draft",
                         "测试连接必须提交当前输入框中的密钥草稿")
        self.assertEqual(typed["provider"], "deepseek")
        self.assertEqual(set(typed), {"provider", "model", "api_base", "api_key"})
        self.assertNotIn("api_key", r["blankTest"]["values"],
                         "空白密钥不应发给后端覆盖已保存密钥")
        self.assertEqual(r["maskedTest"]["values"]["api_key"], "sk-***masked",
                         "掩码应由后端识别并回退到已保存密钥")
        self.assertEqual(r["models"]["values"]["api_key"], "sk-models-draft",
                         "获取模型列表同样必须提交密钥草稿")

    def test_other_tab_resume_stage_immediately_discards_old_round(self):
        r = self.run_scenario("other_tab_resume_marker")
        self.assertIsNone(r["cleared"]["marker"],
                          "新轮次开始时必须清掉上一轮的 resumeWaitId")
        self.assertEqual(r["cleared"]["segments"], [],
                         "stage=继续处理 到达时应立即作废旧段，不能等首个新段才清")
        self.assertEqual(r["cleared"]["lastIdx"], -1, "新轮次未重置 lastIdx")
        self.assertEqual(r["cleared"]["streams"], 1,
                         "新轮次未从 0 重连补发，旧快照可能与新段混合")
        self.assertEqual(r["afterRestart"]["segments"], ["从头重跑段"],
                         "resume 后首个 idx=0 新段未触发从头重跑")
        self.assertEqual(r["afterRestart"]["lastIdx"], 0)
        self.assertIsNone(r["snapshotCleared"]["marker"],
                          "重连快照的 stage=继续处理 也必须立即开新轮次")
        self.assertEqual(r["snapshotCleared"]["segments"], [], "快照旧段未被作废")
        self.assertEqual(r["snapshotCleared"]["lastIdx"], -1)

    def test_other_tab_retry_and_reprocess_stages_also_start_a_new_round(self):
        for source in ("status", "snapshot"):
            for stage in ("继续处理", "重试中", "重新处理中", "重新处理中 · doubao"):
                with self.subTest(source=source, stage=stage):
                    r = self.run_scenario("other_tab_new_round_resets_cursor", {
                        "roundStage": stage, "roundSource": source})
                    after_stage = r["afterStage"]
                    self.assertEqual(after_stage["segments"], [],
                                     "%s/%s：旧段没有立即作废" % (source, stage))
                    self.assertEqual(after_stage["lastIdx"], -1,
                                     "%s/%s：lastIdx 未重置" % (source, stage))
                    self.assertIsNone(after_stage["resumeWaitId"],
                                      "%s/%s：resumeWaitId 未重置" % (source, stage))
                    self.assertEqual(after_stage["lastSeq"], 10,
                                     "%s/%s：新轮次应保留服务端 seq 游标并等重放" % (source, stage))
                    self.assertEqual(after_stage["reconnected"], 1,
                                     "%s/%s：没有从 0 重连补发" % (source, stage))
                    self.assertNotIn("旧轮段", after_stage["pane"],
                                     "%s/%s：旧段仍留在 pane" % (source, stage))
                    self.assertEqual(after_stage["hasSummary"], 0,
                                     "%s/%s：新轮次仍保留旧 summary 对象" % (source, stage))
                    self.assertEqual(after_stage["phase"], "none",
                                     "%s/%s：新轮次未重置 summaryPhase" % (source, stage))
                    self.assertEqual(after_stage["error"], "",
                                     "%s/%s：新轮次未清空 summaryError" % (source, stage))
                    self.assertEqual(after_stage["entities"], 0,
                                     "%s/%s：新轮次仍保留旧实体" % (source, stage))
                    self.assertNotIn("旧轮总结", after_stage["body"],
                                     "%s/%s：旧总结正文残留在总结面板" % (source, stage))
                    self.assertEqual(after_stage["model"], "",
                                     "%s/%s：旧总结模型残留" % (source, stage))
                    self.assertNotIn("实体 1", after_stage["state"],
                                     "%s/%s：旧实体计数残留在 sumState" % (source, stage))
                    self.assertTrue(after_stage["elapsedHidden"],
                                    "%s/%s：旧总结计时残留在新轮次" % (source, stage))
                    self.assertEqual(after_stage["elapsedText"], "")
                    self.assertEqual(after_stage["elapsedStart"], "")
                    duplicate = r["afterDuplicate"]
                    self.assertEqual(duplicate["reconnected"], 0,
                                     "%s/%s：重复快照/补发又误开了新轮次" % (source, stage))
                    self.assertEqual(duplicate["phase"], "done",
                                     "%s/%s：同一轮次重复回放误清了总结阶段" % (source, stage))
                    self.assertEqual(duplicate["hasSummary"], 1,
                                     "%s/%s：同一轮次重复回放误清了 summary" % (source, stage))
                    self.assertEqual(duplicate["body"], "第二轮总结正文",
                                     "%s/%s：同一轮次重复回放误清了总结正文" % (source, stage))
                    self.assertEqual(duplicate["model"], "第二轮模型")
                    self.assertEqual(duplicate["state"], "分段 2 · 实体 1")
                    self.assertFalse(duplicate["elapsedHidden"],
                                     "%s/%s：同一轮次重复回放误清了总结计时" % (source, stage))
                    after_segments = r["afterSegments"]
                    self.assertEqual(after_segments["segments"], ["新轮段一", "新轮段二"],
                                     "%s/%s：新段与旧段混合或新段被游标吞掉" % (source, stage))
                    self.assertEqual(after_segments["lastIdx"], 1)
                    self.assertEqual(after_segments["rows"], ["新轮段一", "新轮段二"],
                                     "%s/%s：pane 仍残留旧行" % (source, stage))

    def test_local_reprocess_and_continue_preset_processing_without_second_stream(self):
        r = self.run_scenario("local_round_preset_no_second_reset")
        submit = r["reprocessSubmit"]
        self.assertEqual(submit["status"], "processing",
                         "本机重新处理成功后应立即把本地状态预置为 processing")
        self.assertEqual(submit["stage"], "重新处理中")
        self.assertEqual(submit["lastIdx"], -1)
        self.assertEqual(submit["streams"], 1, "本机重新处理应只建立一条新流")
        snapshot = r["reprocessSnapshot"]
        self.assertEqual(snapshot["streams"], 1,
                         "首个 snapshot 不得把刚预置的 processing 再次当成跨标签页新轮次重连")
        self.assertEqual(snapshot["status"], "processing")
        self.assertIn("重新处理中", snapshot["stage"])
        self.assertEqual(snapshot["segments"], 0)
        self.assertEqual(snapshot["lastIdx"], -1)

        resumed = r["continueSubmit"]
        self.assertEqual(resumed["status"], "processing",
                         "本机继续处理成功后应立即把本地状态预置为 processing")
        self.assertEqual(resumed["stage"], "重试中")
        self.assertEqual(resumed["streams"], 1)
        snapshot = r["continueSnapshot"]
        self.assertEqual(snapshot["streams"], 1,
                         "继续处理后的首个 snapshot 不得再次清空重连")
        self.assertEqual(snapshot["status"], "processing")
        self.assertEqual(snapshot["segments"], 0)
        self.assertEqual(snapshot["lastIdx"], -1)

    def test_terminal_tab_keeps_low_frequency_poll_for_remote_new_round(self):
        for status in ("done", "failed", "interrupted"):
            with self.subTest(status=status):
                r = self.run_scenario("terminal_tab_idle_poll_detects_remote_round",
                                      {"idleStatus": status})
                self.assertTrue(r["idleMs"],
                                "%s 终态任务标签页没有任何轮询，跨标签页新轮次永远不可见" % status)
                self.assertTrue(all(ms >= 5000 for ms in r["idleMs"]),
                                "%s 终态标签页不应继续 2 秒高频轮询，应使用低频探活" % status)
                self.assertEqual(r["status"], "processing",
                                 "%s 终态未感知到其他标签页开启的新轮次" % status)
                self.assertIn("继续处理", r["stage"])
                self.assertEqual(r["segments"], ["新轮段"], "新轮次恢复的时间线未替换旧结果")
                self.assertEqual(r["lastIdx"], 0)
                self.assertEqual(r["streams"], 1, "感知新轮次后应恢复且只恢复一条实时流")
                self.assertIn("since=1", r["url"],
                              "恢复实时流应从事务时间线末尾继续，不能再次从 0 依赖 1000 段补发上限")
                self.assertNotIn("since=0", r["url"])
                self.assertFalse(r["idleAfter"], "已开始实时流后低频探活应停止，避免重复请求")

    def test_remote_new_round_restores_full_timeline_without_second_reconnect(self):
        r = self.run_scenario("remote_round_restores_full_timeline")
        self.assertEqual(r["size"], 1500,
                         "跨标签页新轮次只依赖 segments_since(0) 的 1000 条上限，丢失了后续段")
        self.assertEqual(r["first"], "新段0")
        self.assertEqual(r["last"], "新段1499")
        self.assertEqual(r["lastIdx"], 1499)
        self.assertEqual(r["streams"], 1, "时间线恢复后应只重连一次实时流")
        self.assertIn("since=1500", r["url"],
                      "恢复后的实时流应从事务时间线末尾继续，不能从 0 重放")
        self.assertEqual(r["paneRows"], 1500, "恢复的完整时间线没有落到字幕窗格")

    def test_entity_filter_focus_keeps_restored_scroll_position(self):
        r = self.run_scenario("entity_filter_focus_keeps_scroll")
        self.assertEqual(r["saved"], 320)
        self.assertEqual(r["after"], 320,
                         "实体筛选重建后恢复焦点把字幕窗格滚回了顶部")
        self.assertEqual(r["focused"], "tool", "筛选重建后焦点未落回同值按钮")
        self.assertEqual(r["focusedTag"], "button")

    def test_interrupted_retry_without_stage_notice_still_starts_new_round(self):
        # 中断重试的 /continue 接口只改库里的 stage=重试中，跨标签页可能收不到
        # 阶段事件；旧状态（interrupted）重新回到 processing 本身就是新轮次信号。
        for source in ("statusNoStage", "snapshotNoStage"):
            with self.subTest(source=source):
                r = self.run_scenario("other_tab_new_round_resets_cursor", {
                    "roundStage": "重试中", "roundSource": source,
                    "oldStatus": "interrupted", "oldStage": "已中断"})
                self.assertEqual(r["afterStage"]["segments"], [],
                                 "%s：没有阶段事件时旧段未作废" % source)
                self.assertEqual(r["afterStage"]["lastIdx"], -1)
                self.assertIsNone(r["afterStage"]["resumeWaitId"])
                self.assertEqual(r["afterStage"]["reconnected"], 1)
                self.assertEqual(r["afterSegments"]["segments"],
                                 ["新轮段一", "新轮段二"],
                                 "%s：重试新段与旧段混合" % source)

    def test_normal_downloading_to_processing_transition_keeps_current_round(self):
        r = self.run_scenario("sse_processing_transition_keeps_round")
        self.assertEqual(r["segments"], ["本轮已下载段"],
                         "同一轮内 downloading→processing 被误判成新轮次并清空")
        self.assertEqual(r["lastIdx"], 0)
        self.assertEqual(r["lastSeq"], 10)
        self.assertEqual(r["reconnected"], 0, "正常阶段推进不应重连重放")
        self.assertEqual(r["hasSummary"], 1, "正常阶段推进误清了本轮 summary")
        self.assertEqual(r["summaryPhase"], "done", "正常阶段推进误重置了总结阶段")
        self.assertEqual(r["summaryError"], "本轮提示")
        self.assertEqual(r["sumBody"], "本轮总结正文", "正常阶段推进误清了总结正文")
        self.assertEqual(r["sumModel"], "本轮模型")
        self.assertEqual(r["sumState"], "分段 1 · 实体 0")
        self.assertFalse(r["elapsedHidden"], "正常阶段推进误清了总结计时")
        self.assertEqual(r["elapsedStart"], "2026-11-29T10:00:00.000Z")

    def test_reconnect_cursor_ahead_is_rewound_to_snapshot_and_replay_applies(self):
        r = self.run_scenario("sse_reconnect_after_cursor_ahead")
        self.assertEqual(r["beforeReconnect"], 50)
        self.assertIn("after=50", r["reconnectUrl"],
                      "重连没有带上本地事件游标")
        self.assertIn("stream_id=boot-a", r["reconnectUrl"],
                      "重连没有带上上次的 stream_id，服务端无法识别旧进程游标")
        self.assertEqual(r["afterSnapshot"], 2,
                         "after>current_seq 的快照未把游标回退到新进程序号，补发事件会被吞")
        self.assertEqual(r["afterReplay"]["lastSeq"], 3)
        self.assertEqual(r["afterReplay"]["status"], "paused",
                         "补发中序号低于旧游标的状态事件未生效")
        self.assertIn("已暂停", r["afterReplay"]["stageText"])

    def test_sse_stream_id_change_resets_seq_cursor_after_restart(self):
        r = self.run_scenario("sse_stream_id_reset")
        self.assertEqual(r["before"]["lastSeq"], 10)
        self.assertEqual(r["reset"]["lastSeq"], 2,
                         "服务重启换 stream_id 后必须重置 lastSeq，否则新事件被吞")
        self.assertIn("新进程", r["reset"]["stage"])
        self.assertEqual(r["afterEvent"]["lastSeq"], 3)
        self.assertEqual(r["afterEvent"]["stage"], "重启后阶段",
                         "新 stream 的低序号事件仍被旧游标丢弃")
        self.assertEqual(r["sameStream"]["lastSeq"], 5,
                         "同一 stream_id 内的快照不得重置游标")

    def test_escape_dismisses_only_expanded_hint_and_keeps_focus(self):
        r = self.run_scenario("hint_escape_focus")
        self.assertTrue(r["opened"])
        self.assertTrue(r["focusedOnOpen"])
        plain = r["plainEscape"]
        self.assertFalse(plain["open"], "没有展开提示时 Esc 应直接关闭设置")
        self.assertTrue(plain["activeIsTrigger"], "关闭设置后焦点应回到入口按钮")
        self.assertEqual(plain["dismissedCount"], 0, "未展开的提示不应被误 dismiss")
        self.assertTrue(r["reopened"])
        tip = r["tipEscape"]
        self.assertTrue(tip["open"], "收起提示时不应同时关闭设置")
        self.assertTrue(tip["activeIsHint"], "收起提示不得把焦点丢到 body")
        self.assertTrue(tip["dismissed"])
        self.assertFalse(tip["tipOpen"])
        self.assertFalse(r["afterSecond"]["open"], "提示收起后再次 Esc 才关闭设置")
        self.assertTrue(r["afterSecond"]["activeIsTrigger"])

    def test_summary_running_restores_persisted_start_after_reload(self):
        r = self.run_scenario("summary_running_restores_persisted_start", {
            "search": "?vid=aaaa11112222", "items": LIST_ITEMS,
            "summary": {"status": "running", "started_at": "2026-11-29 10:00:00"}
        })
        self.assertEqual(r["phase"], "running")
        self.assertEqual(r["started"], r["expected"], "刷新后未使用数据库中的总结开始时间")
        self.assertIn("正在生成总结", r["body"])
        self.assertEqual(r["summarizePosts"], 0, "恢复运行态不应重复发起付费总结")

    def test_summary_running_shows_live_elapsed_done_shows_total_and_no_duplicate_trigger(self):
        r = self.run_scenario("summary_timing_single_trigger")
        self.assertFalse(r["running"]["hidden"])
        self.assertTrue(r["running"]["live"])
        self.assertIn("秒", r["running"]["text"])
        self.assertTrue(r["running"]["started"])
        self.assertEqual(r["running"]["phase"], "running")
        self.assertIn("秒", r["afterTick"])
        self.assertFalse(r["done"]["hidden"])
        self.assertFalse(r["done"]["live"], "done 后计时器应停止跳动")
        self.assertIn("12.3s", r["done"]["text"])
        self.assertTrue(r["done"]["bodyHasTotal"], "done 未显示 scoring.total_ms")
        self.assertTrue(r["failed"]["hidden"], "失败后仍显示实时耗时")
        self.assertIn("生成失败", r["failed"]["model"])
        self.assertTrue(r["skipped"]["hidden"], "跳过仍显示实时耗时")
        self.assertIn("跳过", r["skipped"]["body"])
        self.assertEqual(r["summarizePosts"], [], "前端重复触发了 summarize")
        self.assertTrue(any("/timeline" in req for req in r["newRequests"]),
                        "done 事件未刷新时间线")

    def test_job_row_source_link_is_http_only_and_opens_safely(self):
        r = self.run_scenario("job_source_link", {"items": LIST_ITEMS})
        self.assertEqual(r["remoteHref"], "https://www.bilibili.com/video/BV1xx411c7mD")
        self.assertEqual(r["remoteTarget"], "_blank", "原链接应在新标签打开")
        self.assertIn("noopener", r["remoteRel"])
        self.assertIn("noreferrer", r["remoteRel"])
        self.assertTrue(r["remoteAria"])
        self.assertEqual(r["plainHttpHref"], "http://example.com/watch", "http 原链接也应可跳转")
        self.assertFalse(r["localLink"], "本地文件任务不应显示原链接跳转")
        self.assertFalse(r["unsafeLink"], "非 http/https 来源不应渲染成链接")
        self.assertTrue(r["linkBeforeDelete"], "原链接应位于删除按钮之前")
        self.assertEqual(r["deleteTag"], "button", "删除仍是按钮，不应被链接替换")
        self.assertTrue(r["stopped"], "点击原链接不得冒泡触发行选中")
        self.assertIsNone(r["current"], "渲染链接不应改变当前选中任务")

    def test_job_row_shows_only_active_stage_timings_and_stage_text_stays_concise(self):
        r = self.run_scenario("job_stage_timings")
        self.assertEqual(r["local"]["stages"],
                         ["本地字幕转写 12.3秒", "画面文字转写 8.2秒", "画面语义转写 3.1秒"],
                         "本地任务行阶段耗时标签/顺序错误，或 0 秒阶段未被隐藏")
        self.assertIn("⏱", r["local"]["elapsed"], "任务行应保留总耗时")
        self.assertEqual(r["local"]["acts"], ["reprocess", "pause", "del"],
                         "处理项由设置与重新处理负责，任务行不再保留 OCR 局部开关")
        self.assertTrue(r["local"]["stagesBeforeActs"], "阶段耗时区应位于操作按钮之前")
        self.assertEqual(r["cloud"]["stages"], ["云端字幕转写 5秒", "说话人分离 1秒"],
                         "云端任务应显示云端字幕转写，0 秒 OCR/缺失视觉应隐藏")
        self.assertIn("⏱", r["cloud"]["elapsed"])
        self.assertEqual(r["zero"]["stages"], [], "0 秒阶段不应显示")
        self.assertEqual(r["localText"]["text"], "已完成",
                         "stageText 只应保留状态/阶段/错误")
        self.assertEqual(r["cloudText"]["text"], "处理中 · 字幕转写",
                         "stageText 不应拼接引擎名、总耗时或阶段耗时")
        self.assertEqual(r["failedText"]["text"], "失败 · 识别失败")
        for key in ("localText", "cloudText", "failedText"):
            text = r[key]["text"]
            self.assertFalse(r[key]["hasTitle"], "stageText 不应再用 title 藏完整耗时")
            for token in ("⏱", "local", "doubao", "12.3s", "5.0s", "1.0s", "s"):
                self.assertNotIn(token, text, "stageText 混入了耗时/引擎信息")

    def test_job_row_stage_timings_refresh_on_partial_update(self):
        r = self.run_scenario("job_stage_patch")
        self.assertTrue(r["sameNodes"], "阶段耗时更新不应重建任务行节点")
        self.assertEqual(r["before"]["stages"], ["本地字幕转写 1秒"])
        self.assertIn("⏱", r["before"]["elapsed"])
        self.assertEqual(r["after"]["stages"],
                         ["本地字幕转写 9秒", "画面文字转写 2秒", "画面语义转写 1.5秒"],
                         "局部更新未刷新阶段耗时，界面残留旧值")
        self.assertEqual(r["cleared"]["stages"], [], "阶段耗时清零后仍显示旧值")
        self.assertEqual(r["before"]["acts"], r["cleared"]["acts"],
                         "阶段耗时区内联更新不得改变操作按钮数量")

    def test_selected_job_row_stays_unique_across_partial_update_and_full_redraw(self):
        r = self.run_scenario("job_active_selection", {"items": ACTIVE_LIST_ITEMS})
        a, b = r["a"], r["b"]

        def selectable(state):
            # 选中态必须同时有 .active 与可访问的 aria-current=true，不能只靠颜色
            return {row["id"]: row for row in state
                    if row["active"] or row["current"] == "true"}

        for key, expected in (("initial", []), ("afterA", [a]), ("afterB", [b]),
                              ("afterPatch", [b]), ("afterRedraw", [b])):
            selected = selectable(r[key])
            self.assertEqual(sorted(selected), expected,
                             "%s 阶段选中行错误：%s" % (key, sorted(selected)))
            for vid, row in selected.items():
                self.assertTrue(row["active"], "%s 阶段 %s 只标记了 aria-current，没有 .active" % (key, vid))
                self.assertEqual(row["current"], "true",
                                 "%s 阶段选中行 %s 缺少 aria-current=true" % (key, vid))
        self.assertEqual(r["activeIds"]["afterPatch"], [b], "局部刷新重新点亮了旧任务或丢失当前任务")
        self.assertEqual(r["activeIds"]["afterRedraw"], [b], "全量重绘没有保持当前选中任务")
        self.assertTrue(r["sameNodes"], "局部刷新重建了任务行节点")
        self.assertEqual(r["actsBefore"], r["actsAfter"], "局部刷新改变了操作按钮数量")

    def test_visual_errors_do_not_repeat_the_feature_prefix(self):
        r = self.run_scenario("visual_error_dedupe")
        self.assertEqual(r["modernCount"], 1, "画面文字转写失败前缀被重复拼接")
        self.assertFalse(r["modernRetired"], "画面文字转写错误仍暴露旧称「画面识别失败」")
        self.assertEqual(r["legacyCount"], 1, "旧后端错误前缀未去重")
        self.assertEqual(r["semanticCount"], 1, "画面语义转写失败前缀被重复拼接")
        self.assertFalse(r["semanticRetired"], "画面语义错误仍暴露旧称「视觉增强」")
        self.assertEqual(r["semanticLegacyCount"], 1, "旧视觉错误前缀未去重")

    def test_speaker_fallback_numbers_are_chinese(self):
        r = self.run_scenario("speaker_fallback_chinese")
        self.assertEqual(r["labels"], ["说话人一", "说话人二"],
                         "说话人编号应与后端一致使用中文数字")

    def test_summary_button_switches_between_generate_and_regenerate(self):
        r = self.run_scenario("summary_button_labels")
        self.assertEqual(r["idle"]["label"], "生成总结")
        self.assertIn("生成总结", r["idle"]["body"])
        self.assertEqual(r["done"]["label"], "重新生成总结",
                         "已有总结时按钮应显示重新生成总结")
        self.assertEqual(r["failed"]["label"], "重新生成总结",
                         "重新生成失败后仍应保留旧总结入口文案")
        self.assertIn("重试", r["failed"]["body"])

    def test_status_and_platform_labels_use_agreed_names(self):
        r = self.run_scenario("job_labels", {"items": JOB_LABEL_ITEMS})
        expected = {
            "pen1pen1pen1": "排队中", "dow1dow1dow1": "下载中", "pro1pro1pro1": "处理中",
            "awt1awt1awt1": "等待确认", "pau1pau1pau1": "已暂停", "int1int1int1": "已中断",
            "don1don1don1": "已完成", "fai1fai1fai1": "失败",
        }
        for vid, label in expected.items():
            self.assertEqual(r["rows"][vid]["status"], label, "任务状态文案未按约定显示")
        self.assertIn("抖音", r["rows"]["pen1pen1pen1"]["parts"])
        self.assertIn("B站", r["rows"]["dow1dow1dow1"]["parts"])
        self.assertIn("YouTube", r["rows"]["pro1pro1pro1"]["parts"])
        self.assertIn("本地文件", r["rows"]["awt1awt1awt1"]["parts"])
        self.assertEqual(sorted(r["platforms"]),
                         sorted(["全部平台", "B站", "抖音", "YouTube", "本地文件"]),
                         "平台筛选未显示约定的四个平台名")

    def test_reprocess_dialog_defaults_to_saved_options_and_actual_backend(self):
        r = self.run_scenario("reprocess_dialog_defaults")
        self.assertTrue(r["exists"], "缺少原生重新处理对话框")
        self.assertTrue(r["before"]["open"])
        self.assertEqual(r["before"]["backend"], "doubao", "未默认任务实际云端字幕转写引擎")
        self.assertEqual([r["before"][key] for key in ("asr", "ocr", "vision", "diarization")],
                         [False, True, True, False], "未带入任务保存的四项配置")
        self.assertEqual(r["before"]["posts"], 0, "仅打开对话框不应提交重新处理")
        self.assertEqual(r["before"]["nativeCalls"], [], "重新处理不应调用原生 prompt/confirm/alert")
        self.assertEqual(r["body"], {
            "backend": "local", "asr_enabled": True, "ocr_enabled": False,
            "vision_enabled": False, "diarization_enabled": True})
        self.assertTrue(r["closed"])
        self.assertIn("重新处理", r["sumBody"])
        self.assertIn("重新处理", r["stageText"])

    def test_delete_confirmation_uses_native_dialog_with_irreversible_wording(self):
        r = self.run_scenario("delete_confirm_wording")
        self.assertTrue(r["exists"], "缺少原生删除确认对话框")
        self.assertTrue(r["opened"]["open"], "删除确认对话框未打开")
        self.assertEqual(r["opened"]["deletes"], 0, "仅打开删除对话框就发出了 DELETE")
        self.assertIn("字幕转写", r["opened"]["message"])
        self.assertIn("画面文字", r["opened"]["message"])
        self.assertIn("不可撤销", r["opened"]["message"])
        self.assertNotIn("全部转写", r["opened"]["message"])
        self.assertTrue(r["closed"], "取消后删除对话框未关闭")
        self.assertEqual(r["deletesAfterCancel"], 0, "取消后仍发出了 DELETE")
        self.assertEqual(r["current"], "v1", "取消删除不应清空当前任务")
        self.assertEqual(r["nativeCalls"], [], "删除确认仍调用原生 confirm")

    def test_speaker_rename_uses_accessible_native_dialog(self):
        r = self.run_scenario("speaker_rename_dialog")
        self.assertTrue(r["exists"], "缺少原生说话人改名对话框")
        self.assertTrue(r["opened"]["open"], "改名对话框未打开")
        self.assertEqual(r["opened"]["value"], "张三", "改名输入框未回填当前姓名")
        self.assertEqual(r["opened"]["name"], "speaker_name", "改名输入框缺少 name")
        self.assertIn("renameSpeakerName", r["opened"]["labels"], "改名输入框缺少关联 label")
        self.assertTrue(r["opened"]["title"], "改名对话框缺少标题")
        self.assertTrue(r["blank"]["open"], "空白姓名提交后对话框不应关闭")
        self.assertEqual(r["blank"]["puts"], 0, "空白姓名不应发出 PUT")
        self.assertIn("请输入", r["blank"]["error"], "空白姓名未在对话框内提示")
        self.assertFalse(r["cancelled"]["open"], "取消后改名对话框未关闭")
        self.assertEqual(r["cancelled"]["puts"], 0, "取消改名仍发出了 PUT")
        self.assertEqual(r["cancelled"]["label"], "张三", "取消改名胜过了原姓名")
        self.assertEqual(r["reopened"]["value"], "张三", "重新打开未回填当前姓名")
        self.assertEqual(r["reopened"]["error"], "", "重新打开残留旧错误")
        self.assertFalse(r["saved"]["open"], "保存成功后对话框未关闭")
        self.assertEqual(r["saved"]["puts"], 1, "保存姓名应只发一次 PUT")
        self.assertEqual(r["saved"]["body"], {"name": "王五"}, "提交姓名未去除首尾空白")
        self.assertIn("/api/videos/v1/speakers/0", r["saved"]["url"])
        self.assertEqual(r["saved"]["label"], "王五", "保存后说话人标签未更新")
        self.assertIn("王五", r["saved"]["tabLabels"])
        self.assertEqual(r["saved"]["rowSpeaker"], "王五", "保存后字幕行说话人未更新")
        self.assertTrue(r["failed"]["open"], "改名失败后对话框不应关闭")
        self.assertEqual(r["failed"]["puts"], 2, "失败前应已尝试一次 PUT")
        self.assertIn("改名失败", r["failed"]["error"])
        self.assertIn("保存说话人姓名失败", r["failed"]["error"], "失败原因未显示在对话框")
        self.assertEqual(r["failed"]["label"], "王五", "失败后不应改写本地姓名")
        self.assertFalse(r["failed"]["submitDisabled"], "失败后提交按钮应恢复可用")
        self.assertEqual(r["nativeCalls"], [], "改名流程仍调用了原生 prompt")

    def test_delete_failure_is_reported_by_warn_toast(self):
        r = self.run_scenario("delete_dialog_failure_toast")
        self.assertTrue(r["exists"], "缺少原生删除确认对话框")
        self.assertEqual(r["deletes"], 1)
        self.assertFalse(r["open"], "删除失败后对话框应关闭，避免 toast 被模态层遮挡")
        self.assertEqual(r["current"], "v1", "删除失败不应清空当前任务")
        self.assertFalse(r["dataNull"])
        self.assertIn("操作失败", r["toast"])
        self.assertIn("删除失败", r["toast"])
        self.assertIn("warn", r["toastClass"])
        self.assertEqual(r["nativeCalls"], [], "删除失败仍弹了原生 alert")

    def test_create_and_job_action_failures_use_warn_toast(self):
        r = self.run_scenario("failure_toasts")
        self.assertIn("创建失败", r["created"]["text"])
        self.assertIn("创建失败（模拟）", r["created"]["text"])
        self.assertIn("warn", r["created"]["cls"])
        self.assertFalse(r["created"]["goDisabled"], "创建失败后导入按钮应恢复可用")
        self.assertIn("操作失败", r["pause"]["text"])
        self.assertIn("暂停失败（模拟）", r["pause"]["text"])
        self.assertIn("warn", r["pause"]["cls"])
        self.assertEqual(r["nativeCalls"], [], "失败提示仍使用原生 alert")

    def test_empty_states_use_agreed_feature_names(self):
        r = self.run_scenario("empty_states_naming")
        self.assertIn("暂无字幕内容", r["transcript"])
        self.assertIn("画面文字转写已关闭或已跳过", r["visual"])
        self.assertIn("尚未生成关键实体", r["entities"])

    def test_snapshot_seq_stops_late_status_and_stage_events_from_overriding_it(self):
        r = self.run_scenario("sse_snapshot_seq_ordering")
        self.assertEqual(r["snapshot"]["status"], "processing")
        self.assertIn("字幕转写", r["snapshot"]["stage"])
        self.assertEqual(r["snapshot"]["lastSeq"], 10, "快照携带的 seq 未被记录为断线游标")
        self.assertEqual(r["stale"]["status"], "processing",
                         "迟到的 paused 事件覆盖了新快照状态")
        self.assertIn("字幕转写", r["stale"]["stage"])
        self.assertNotIn("旧阶段", r["stale"]["stage"], "迟到的 stage 事件覆盖了新快照阶段")
        self.assertEqual(r["stale"]["lastSeq"], 10, "迟到事件不应回退 lastSeq")
        self.assertEqual(r["newerStatus"]["status"], "paused", "seq 更大的新事件被误丢")
        self.assertIn("已暂停", r["newerStatus"]["stage"])
        self.assertEqual(r["newerStage"]["stage"], "新阶段", "seq 更大的 stage 事件未生效")
        self.assertEqual(r["newerStage"]["lastSeq"], 12)
        self.assertEqual(r["noSeqSegment"]["lastIdx"], 7, "无 seq 的补发段被误丢")
        self.assertIn("无序号的补发段", "".join(r["noSeqSegment"]["rows"]))
        self.assertIn("/api/videos/v1/stream", r["replayReady"]["src"],
                      "握手补发的 ready 事件被快照 seq 误丢")

    def test_snapshot_without_seq_keeps_existing_event_flow(self):
        # 后端补齐 seq 前保持兼容：无 seq 快照不能清空/篡改游标，普通事件照常生效
        r = self.run_scenario("sse_snapshot_without_seq_keeps_events")
        self.assertEqual(r["afterSnapshot"]["lastSeq"], 0)
        self.assertEqual(r["status"], "paused")
        self.assertIn("已暂停", r["stage"])
        self.assertEqual(r["lastSeq"], 4)

    def test_select_clears_old_task_view_before_timeline_arrives(self):
        r = self.run_scenario("select_clears_previous_task_view")
        immediate = r["immediate"]
        self.assertTrue(immediate["dataNull"], "切换任务时仍保留上一任务的数据")
        self.assertNotIn("旧任务字幕", immediate["pane"], "切换任务时旧 pane 未清空")
        self.assertNotIn("旧任务总结", immediate["sum"], "切换任务时旧总结未清空")
        self.assertNotIn("已完成", immediate["stage"], "切换任务时旧阶段文字未清空")
        self.assertFalse(immediate["banner"], "切换任务时旧横幅未隐藏")
        self.assertTrue(immediate["speakerHidden"], "切换任务时旧说话人栏未隐藏")
        self.assertEqual(immediate["playerSrc"], "", "切换任务时旧视频仍在播放器里")
        self.assertTrue(immediate["paused"], "切换任务时旧视频未停止")
        self.assertEqual(immediate["sumState"], "", "切换任务时旧计数未清空")
        self.assertTrue(immediate["elapsedHidden"], "切换任务时旧总结耗时未隐藏")
        self.assertEqual(immediate["refreshLabel"], "生成总结", "切换任务后总结按钮未复位")
        self.assertEqual(r["after"]["dataVideo"], "v1")
        self.assertIn("第一段", r["after"]["pane"])

    def test_timeline_failure_shows_error_and_restores_safe_empty_state(self):
        r = self.run_scenario("select_failure_safe_empty")
        self.assertEqual(r["current"], "v1", "加载失败后应保留目标任务以便重试")
        self.assertTrue(r["dataNull"], "加载失败后仍保留旧任务数据")
        self.assertIn("加载任务失败", r["pane"])
        self.assertNotIn("旧任务字幕", r["pane"], "加载失败后旧字幕仍残留")
        self.assertNotIn("旧任务总结", r["sum"], "加载失败后旧总结仍残留")
        self.assertEqual(r["sumState"], "", "加载失败后旧计数未清空")
        self.assertIn("失败", r["stage"])
        self.assertFalse(r["banner"], "加载失败后旧横幅未隐藏")
        self.assertEqual(r["playerSrc"], "", "加载失败后旧视频仍在播放器里")
        self.assertTrue(r["paused"], "加载失败后旧视频未停止")
        self.assertEqual(r["rows"], 0, "加载失败后 pane 仍残留旧行")
        self.assertIn("加载任务失败", r["toast"])
        self.assertIn("warn", r["toastClass"])

    def test_sse_deleted_and_local_delete_share_full_cleanup(self):
        r = self.run_scenario("delete_cleanup_paths")
        for key in ("sse", "local"):
            state = r[key]
            self.assertIsNone(state["current"], "%s 删除后未清空当前任务" % key)
            self.assertTrue(state["dataNull"], "%s 删除后仍保留任务数据" % key)
            self.assertIn("任务已删除", state["pane"])
            self.assertNotIn("待删字幕", state["pane"], "%s 删除后旧字幕残留" % key)
            self.assertIn("任务已删除", state["sum"])
            self.assertNotIn("待删总结", state["sum"], "%s 删除后旧总结残留" % key)
            self.assertEqual(state["sumState"], "", "%s 删除后总结计数未清空" % key)
            self.assertEqual(state["stage"], "任务已删除")
            self.assertFalse(state["banner"], "%s 删除后横幅未隐藏" % key)
            self.assertEqual(state["playerSrc"], "", "%s 删除后播放器未释放" % key)
            self.assertTrue(state["paused"], "%s 删除后播放器未停止" % key)
            self.assertTrue(state["speakerHidden"], "%s 删除后说话人栏未隐藏" % key)
        self.assertEqual(r["sse"], r["local"], "SSE deleted 与本地删除的清理结果不一致")

    def test_retired_accent_in_storage_falls_back_to_miku_and_rewrites_key(self):
        labels = {
            "miku": "初音绿", "orange": "暖橙", "sky": "天蓝", "cream": "奶油黄",
            "lavender": "薰衣草", "sakura": "樱花粉", "rose": "玫瑰红"
        }
        for retired in ("blue", "violet", "teal", "amber"):
            with self.subTest(accent=retired):
                r = self.run_scenario(
                    "theme_state",
                    {"storage": {"accent": retired, "theme": "dark"}})["initial"]
                self.assertEqual(r["accent"], "miku", "旧强调色 %s 未回退到初音绿" % retired)
                self.assertEqual(r["storedAccent"], "miku",
                                 "旧强调色 %s 仍残留在 localStorage" % retired)
                self.assertEqual(r["theme"], "dark", "回退强调色不应重置深浅模式")
                self.assertEqual(r["pressed"]["miku"], "true")
                for key in labels:
                    self.assertEqual(r["pressed"][key], "true" if key == "miku" else "false")
                self.assertEqual(r["labels"], labels, "色块标签必须是用户指定的中文名")

    def test_theme_defaults_to_miku_and_supported_values_survive_reload(self):
        default = self.run_scenario("theme_state")["initial"]
        self.assertEqual(default["accent"], "miku", "首次访问默认主题不是初音绿")
        self.assertEqual(default["theme"], "light")
        self.assertEqual(default["storedAccent"], "miku")

        kept = self.run_scenario("theme_state", {"storage": {"accent": "cream"}})["initial"]
        self.assertEqual(kept["accent"], "cream", "已支持的主题不应被回退")
        self.assertEqual(kept["storedAccent"], "cream")
        self.assertEqual(kept["pressed"]["cream"], "true")
        self.assertEqual(kept["pressed"]["miku"], "false")

    def test_swatch_click_persists_accent_and_dark_toggle_persists_mode(self):
        r = self.run_scenario("theme_state", {"storage": {"accent": "miku"}})
        after_click = r["afterClick"]
        self.assertEqual(after_click["accent"], "rose")
        self.assertEqual(after_click["storedAccent"], "rose")
        self.assertEqual(after_click["pressed"]["rose"], "true")
        self.assertEqual(after_click["pressed"]["miku"], "false")
        after_dark = r["afterDark"]
        self.assertEqual(after_dark["theme"], "dark")
        self.assertEqual(after_dark["storedTheme"], "dark")
        self.assertEqual(after_dark["accent"], "rose", "切换深浅模式不应重置强调色")


if __name__ == "__main__":
    unittest.main()
