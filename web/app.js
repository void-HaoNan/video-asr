const $ = s => document.querySelector(s);
// localStorage 在禁用存储/配额异常时会抛错；顶层初始化不能因此整体中断。
const store = {
  get(key){ try{ return localStorage.getItem(key); }catch(e){ return null; } },
  set(key,value){ try{ localStorage.setItem(key,value); }catch(e){} }
};
const isImeEnter = e => e.isComposing || e.keyCode === 229;
// 轻量提示条：短暂显示一条消息，不打断操作（P1 磁盘清理失败 / P5 重复提交复用）
let toastTimer = null;
function toast(msg, kind){
  let el = $("#toast");
  if(!el){ el=document.createElement("div"); el.id="toast"; el.className="toast";
    el.setAttribute("role","status"); el.setAttribute("aria-live","polite"); document.body.appendChild(el); }
  el.textContent = msg;
  el.className = "toast show" + (kind ? " "+kind : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(()=>{ el.className = "toast"; }, 3200);
}
let current = null, data = null, tab = "asr", timer = null, summary = null, speakerFilter = null;
// 请求代次：切换任务/重新发起后，晚到的旧响应一律丢弃，避免 A 的数据写进 B
let selectSeq = 0, summarySeq = 0;
// 新轮次恢复代次：时间线拉取期间若有更新的轮次/任务切换，旧响应不得回写
let roundSeq = 0, roundPending = false;
// 终态标签页低频探活：其他标签页开启新轮次时仍能发现，不长期停更
const IDLE_POLL_MS = 12000;
const IDLE_STATUSES = new Set(["done", "failed", "interrupted"]);
let idleTimer = null;
// 实时流状态：es=EventSource, lastIdx=已收最大段号, lastSeq=当前连接的事件游标
let es = null, lastIdx = -1, lastSeq = 0, lastStreamId = null, reconnectTimer = null, streamOn = false;
// resume 后待判定的任务 id：首个真正新段决定「原地继续」还是「让出后从头重新处理」
let resumeWaitId = null;
// 步骤7b：搜索模式——只属于当前视图，切面板不清空其他视图的搜索与滚动
let searchActive = false;
// 三个结果视图各自持有搜索词、搜索结果、滚动位置；切换面板互不串状态
const VIEW_KEYS = ["asr", "ocr", "ent"];
const VIEW_LABELS = {asr:"字幕转写", ocr:"画面转写", ent:"关键实体"};
const SEARCH_PLACEHOLDER = {
  asr:"搜索字幕转写…",
  ocr:"搜索画面文字与画面语义…",
  ent:"搜索关键实体…"
};
const viewState = {
  asr:{query:"",active:false,items:[],seq:0,scrollTop:0,error:""},
  ocr:{query:"",active:false,items:[],seq:0,scrollTop:0,error:""},
  ent:{query:"",active:false,items:[],seq:0,scrollTop:0,error:"",filter:"all"}
};
let lastActiveIdx = null, followEnabled = true, followSuppressedUntil = 0, followScroll = false;
let pendingSeek = null;   // 跨任务搜索点击后，等目标任务播放器就绪再跳，避免 300ms 猜测
let listSeq = 0;
let settingsLoaded = false;                  // 设置读取成功前禁止保存，避免默认值覆盖真实配置
let summaryTimer = null, summaryWatch = 0;   // 自动总结兜底轮询（SSE 断线时仍能自动呈现）
let searchTimer = null;                      // 当前视图搜索防抖
// 总结阶段只由真实事件驱动：running 显示实时耗时，done 才显示总耗时，失败/跳过不冒充成功
let summaryPhase = "none", summaryError = "";
let moduleStatusKey = null;   // 只有状态词变化才让读屏播报，纯帧数刷新不打断
const STATUS = {pending:"排队中", downloading:"下载中", processing:"处理中", awaiting_confirm:"等待确认",
                paused:"已暂停", interrupted:"已中断", done:"已完成", failed:"失败"};
const ACTIVE = ["pending","downloading","processing"];
// 平台内部值保持不变（local/douyin/bilibili/youtube/generic），只在这里映射显示名
const PLATFORM_LABELS = {local:"本地文件", douyin:"抖音", bilibili:"B站", youtube:"YouTube"};
const platformLabel = p => PLATFORM_LABELS[String(p||"").toLowerCase()] || p || "";
const CN_NUMERALS = "一二三四五六七八九十";
const fmt = t => { t = Math.max(0,t|0); const h=(t/3600)|0,m=((t%3600)/60)|0,s=t%60;
  return h?`${h}:${String(m).padStart(2,'0')}:${String(s).padStart(2,'0')}`:`${String(m).padStart(2,'0')}:${String(s).padStart(2,'0')}`; };
// 处理时长：started_at/finished_at 由后端在状态流转时写入；进行中的用每秒本地计时
const _parseTs = s => s ? new Date(String(s).replace(" ","T")) : null;
const fmtElapsed = ms => { const t=Math.max(0,(ms/1000)|0);
  return t>=3600?`${(t/3600)|0}小时${((t%3600)/60)|0}分`:t>=60?`${(t/60)|0}分${t%60}秒`:`${t}秒`; };
// 任务行阶段耗时：只列实际发生且显示值大于 0.0秒 的阶段，ASR 标签随实际引擎区分本地/云端
const JOB_STAGE_LABELS = {diarize:"说话人分离", ocr:"画面文字转写", vision:"画面语义转写"};
// 统一的分秒格式：不足一分钟只显示秒，超过一分钟显示 X分Y秒；整数秒不补 .0
function fmtDurationSeconds(value){
  const total=Math.max(0,Math.round((Number(value)||0)*10));
  if(total<600){
    const seconds=total/10;
    return `${Number.isInteger(seconds)?seconds:seconds.toFixed(1)}秒`;
  }
  const minutes=Math.floor(total/600), rest=(total-minutes*600)/10;
  return `${minutes}分${Number.isInteger(rest)?rest:rest.toFixed(1)}秒`;
}
function jobStageTimings(v){
  const timings=v.stage_timings||{};
  const secs=k=>{const n=Number(timings[k]); if(!Number.isFinite(n)||n<=0) return "";
    const tenths=Math.round(n/100); if(tenths<=0) return "";
    return fmtDurationSeconds(tenths/10);};
  const out=[], asr=secs("asr");
  if(asr) out.push(`${String(v.backend||"").toLowerCase()==="doubao"?"云端字幕转写":"本地字幕转写"} ${asr}`);
  ["diarize","ocr","vision"].forEach(k=>{
    const s=secs(k); if(s) out.push(`${JOB_STAGE_LABELS[k]} ${s}`);
  });
  return out;
}
const jobStageHtml = v => jobStageTimings(v).map(t=>`<span class="job-stage">${t}</span>`).join("");
const queueChip = v => v.status==="pending"&&Number.isInteger(v.queue_position)&&v.queue_position>0
  ? `<span class="queue-position">队列第 ${v.queue_position} 位</span>` : "";
const elapsedChip = v => {
  const st=_parseTs(v.started_at); if(!st) return "";
  const active=["downloading","processing","paused","awaiting_confirm"].includes(v.status);
  if(active) return `<span class="chip-elapsed live" data-start="${esc(v.started_at)}">⏱ ${fmtElapsed(Date.now()-st)}</span>`;
  const fin=_parseTs(v.finished_at); if(!fin) return "";
  const ms=fin-st; return ms>0?`<span class="chip-elapsed" title="本次处理总耗时">⏱ ${fmtElapsed(ms)}</span>`:"";
};
let elapsedTimer=null;
function tickElapsed(){
  clearTimeout(elapsedTimer);
  document.querySelectorAll(".chip-elapsed.live").forEach(el=>{
    const st=_parseTs(el.dataset.start); if(!st)return;
    el.textContent=`⏱ ${fmtElapsed(Date.now()-st)}`;
  });
  elapsedTimer=setTimeout(tickElapsed,1000-(Date.now()%1000)+20);
}
document.addEventListener("visibilitychange",()=>{if(!document.hidden)tickElapsed();});
tickElapsed();
// 步骤7：补引号转义——esc 也被用在双引号属性里（title/href/aria-label），
// 不转义引号会导致属性注入。补上 " 和 ' 的实体编码。
const esc = s => (s||"").replace(/[<>&"']/g,c=>({'<':'&lt;','>':'&gt;','&':'&amp;','"':'&quot;',"'":'&#39;'}[c]));
// URL 白名单：只允许完整的 http/https；相对路径、协议相对 //host、#锚点与伪协议一律拒绝。
const safeUrl = u => { const s=String(u||'').trim(); return /^https?:\/\/[^\s]+$/i.test(s)?s:''; };
// 任务行「原链接」：只认 http/https，本地文件（D:\... 或 /path）不显示跳转
const externalUrl = u => /^https?:\/\//i.test(String(u||'').trim()) ? String(u).trim() : '';
// 步骤：统一实体分类体系——全站只认以下固定类别（与 LLM schema 对齐），一处定义处处使用
const ENTITY_TYPES = ["person","company","ai","tool","term","game","music","media","resource"];
const ENTITY_LABELS = {person:"人物",company:"公司",ai:"AI",tool:"工具",term:"术语",
                       game:"游戏",music:"音乐",media:"影视书籍",resource:"资料课程",
                       link:"链接",method:"方法"};  // link/method 仅旧规则数据兼容
const label = t => ENTITY_LABELS[t] || t;
// 实体动作：链接（无官网时退回搜索）、搜索、播放时间点；三者都是独立可聚焦控件。
const ENTITY_SEARCH_BASE = "https://www.bing.com/search?q=";
const entitySearchUrl = name => ENTITY_SEARCH_BASE + encodeURIComponent(String(name || "").trim());
function entityChip(e, cls){
  const type=ENTITY_TYPES.includes(e.type)?e.type:'term';
  const name=String(e.name||e.value||'');
  const href=safeUrl(e.url);
  const search=entitySearchUrl(name);
  const target=href||search;
  const action=href?'打开官网（新标签页）':`用 Bing 搜索（新标签页）`;
  const title=esc(e.context||'')+(e.evidence?'｜原文：'+esc(e.evidence):'')+`｜${action}`;
  const aria=label(type)+' '+name;
  const linkLabel=href?`${aria}，打开官网（新标签页）`:`${aria}，未找到官网，搜索（新标签页）`;
  return `<span class="ent-chip ent-${type} ${cls||''}" title="${title}">`+
    `<span class="k">${label(type)}</span>${esc(name)}<span class="escore">${e.score||''}</span>`+
    `<a class="ent-act ent-link" href="${esc(target)}" target="_blank" rel="noopener noreferrer" title="${esc(label(type)+' '+name+'，'+(href?'打开官网':'搜索'))}" aria-label="${esc(linkLabel)}"><svg class="ent-ico ent-ext" aria-hidden="true"><use href="#i-external"/></svg></a>`+
    `<a class="ent-act ent-search" href="${esc(search)}" target="_blank" rel="noopener noreferrer" title="${esc('用 Bing 搜索 '+name)}" aria-label="${esc(aria+'，搜索（新标签页）')}"><svg class="ent-ico" aria-hidden="true"><use href="#i-search"/></svg></a>`+
    `<button type="button" class="ent-act ent-play" data-t="${e.t||0}" title="${esc('播放 '+fmt(e.t||0))}" aria-label="${esc(aria+'，播放 '+fmt(e.t||0))}"><svg class="ent-ico ent-seek" aria-hidden="true"><use href="#i-seek"/></svg></button>`+
    `</span>`;
}
// FastAPI 错误体是 {"detail": "..."}：解析出 detail 文案，别把原始 JSON 糊到界面
const api = async (p,o) => {
  const r=await fetch(p,o);
  if(!r.ok){
    const raw=(await r.text()).slice(0,2000);
    let msg=raw;
    try{
      const d=JSON.parse(raw).detail;
      if(typeof d==='string' && d) msg=d;
      else if(Array.isArray(d)) msg=d.map(x=>x&&x.msg?x.msg:JSON.stringify(x)).join('；');
    }catch(e){}
    const er=new Error(msg.slice(0,200)); er.status=r.status; throw er;
  }
  return r.json();
};
const seek = t => { const p=$("#player"); if(!p.src)return; p.currentTime=Math.max(0,t); p.play().catch(()=>{}); };
function consumePendingSeek(id){
  if(!pendingSeek || pendingSeek.vid!==id) return;
  const p=$("#player"); if(!p.src) return;
  const target=pendingSeek.t;
  const run=()=>{
    if(!pendingSeek || pendingSeek.vid!==id) return;
    pendingSeek=null; seek(target);
  };
  if(p.readyState>0) run();
  else p.addEventListener("loadedmetadata",run,{once:true});
}

/* ---- 主题 ---- */
const THEME_ACCENTS=["miku","orange","sky","cream","lavender","sakura","rose"];
function applyTheme(){
  const savedTheme=store.get("theme"), savedAccent=store.get("accent");
  const t=savedTheme==="dark"?"dark":"light";
  const a=THEME_ACCENTS.includes(savedAccent)?savedAccent:"miku";
  if(savedAccent!==a) store.set("accent",a);
  document.documentElement.dataset.theme=t; document.documentElement.dataset.accent=a;
  document.querySelectorAll(".swatch").forEach(b=>b.setAttribute("aria-pressed",b.dataset.a===a));
}
document.querySelectorAll(".swatch").forEach(b=>b.onclick=()=>{store.set("accent",b.dataset.a);applyTheme();});
$("#darkToggle").onclick=()=>{const t=document.documentElement.dataset.theme==="dark"?"light":"dark";store.set("theme",t);applyTheme();};
applyTheme();

/* ---- 可拖拽分栏 ---- */
(function initSplit(){
  const root=document.documentElement;
  const savedL=store.get("wLeft"), savedR=store.get("wRight");
  if(savedL) root.style.setProperty("--w-left",savedL+"px");
  if(savedR) root.style.setProperty("--w-right",savedR+"px");
  function bind(el,which,min,max,invert){
    const prop=which==="left"?"--w-left":"--w-right";
    const storage=which==="left"?"wLeft":"wRight";
    let pointerId=null;
    el.tabIndex=0; el.setAttribute("aria-valuemin",min); el.setAttribute("aria-valuemax",max);
    function current(){return parseFloat(getComputedStyle(root).getPropertyValue(prop))||min;}
    function persist(){store.set(storage,Math.round(current()));}
    function setValue(value){
      const rect=$("main").getBoundingClientRect();
      const other=parseFloat(getComputedStyle(root).getPropertyValue(
        which==="left"?"--w-right":"--w-left"))||0;
      const dynamicMax=Math.max(min,Math.min(max,rect.width-other-360-24));
      const valueClamped=Math.max(min,Math.min(dynamicMax,value));
      root.style.setProperty(prop,valueClamped+"px");
      el.setAttribute("aria-valuenow",Math.round(valueClamped));
    }
    el.setAttribute("aria-valuenow",Math.round(current()));
    el.addEventListener("pointerdown",e=>{
      if(e.button!==0)return;
      e.preventDefault(); pointerId=e.pointerId; el.setPointerCapture(pointerId);
      el.classList.add("drag"); document.body.style.cursor="col-resize";
    });
    el.addEventListener("pointermove",e=>{
      if(e.pointerId!==pointerId)return;
      setValue(invert?$("main").getBoundingClientRect().right-e.clientX:
        e.clientX-$("main").getBoundingClientRect().left);
    });
    function finish(e){
      if(e.pointerId!==pointerId)return;
      if(el.hasPointerCapture(pointerId))el.releasePointerCapture(pointerId);
      pointerId=null; el.classList.remove("drag"); document.body.style.cursor=""; persist();
    }
    el.addEventListener("pointerup",finish);
    el.addEventListener("pointercancel",finish);
    el.addEventListener("keydown",e=>{
      if(e.key!=="ArrowLeft"&&e.key!=="ArrowRight")return;
      e.preventDefault();
      const delta=(e.key==="ArrowRight"?10:-10)*(invert?-1:1);
      setValue(current()+delta); persist();
    });
  }
  bind($("#s1"),"left",190,460,false);
  bind($("#s2"),"right",260,620,true);
})();

/* ---- 视频/字幕停靠卡片的垂直分隔 ---- */
(function initStackSplit(){
  const el=$("#stackSplit"), root=document.documentElement;
  const saved=store.get("hVideo");
  if(saved) root.style.setProperty("--h-video",saved+"px");
  let pointerId=null;
  el.setAttribute("aria-valuemin","160");
  function current(){return $(".video-card").getBoundingClientRect().height;}
  function setValue(value){
    const rect=$(".center-stack").getBoundingClientRect();
    const max=Math.max(160,rect.height-310);
    const next=Math.max(160,Math.min(max,value));
    root.style.setProperty("--h-video",next+"px");
    el.setAttribute("aria-valuemax",Math.round(max));
    el.setAttribute("aria-valuenow",Math.round(next));
  }
  function persist(){store.set("hVideo",Math.round(current()));}
  el.addEventListener("pointerdown",e=>{
    if(e.button!==0)return;
    e.preventDefault(); pointerId=e.pointerId; el.setPointerCapture(pointerId); el.classList.add("drag");
  });
  el.addEventListener("pointermove",e=>{
    if(e.pointerId!==pointerId)return;
    const rect=$(".center-stack").getBoundingClientRect();
    setValue(e.clientY-rect.top);
  });
  function finish(e){
    if(e.pointerId!==pointerId)return;
    if(el.hasPointerCapture(pointerId))el.releasePointerCapture(pointerId);
    pointerId=null; el.classList.remove("drag"); persist();
  }
  el.addEventListener("pointerup",finish); el.addEventListener("pointercancel",finish);
  el.addEventListener("keydown",e=>{
    if(e.key!=="ArrowUp"&&e.key!=="ArrowDown")return;
    e.preventDefault(); setValue(current()+(e.key==="ArrowDown"?10:-10)); persist();
  });
  el.setAttribute("aria-valuenow",Math.round(current()));
})();

/* ---- 设置面板 ---- */
let settingsReturnFocus=null;
let hoverTip=null;   // 只有真正悬停的提示才算展开；不能用 :hover 查询，避免误吞 Esc
function settingsFocusables(){
  const panel=$("#settings"); if(!panel)return [];
  return [...panel.querySelectorAll(
    'button:not([disabled]),a[href],input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])'
  )].filter(el=>!el.hidden &&
    (typeof el.getClientRects!=="function" || el.getClientRects().length>0));
}
function trapSettingsFocus(e){
  if(e.key!=="Tab")return;
  const panel=$("#settings");
  if(!panel||!panel.classList.contains("show"))return;
  const items=settingsFocusables();
  if(!items.length)return;
  const first=items[0], last=items[items.length-1];
  if(e.shiftKey&&document.activeElement===first){
    e.preventDefault(); last.focus();
  }else if(!e.shiftKey&&document.activeElement===last){
    e.preventDefault(); first.focus();
  }
}
function setSettingsOpen(open,restoreFocus=true){
  const panel=$("#settings"), trigger=$("#settingsBtn");
  const wasOpen=panel.classList.contains("show");
  if(open&&!wasOpen) settingsReturnFocus=document.activeElement;
  panel.classList.toggle("show",open);
  trigger.setAttribute("aria-expanded",String(open));
  if(open){
    document.addEventListener("keydown",trapSettingsFocus);
    $("#setProvider").focus();
  }else{
    document.removeEventListener("keydown",trapSettingsFocus);
    const target=settingsReturnFocus; settingsReturnFocus=null;
    if(restoreFocus){
      const focusTarget=target&&target.focus&&target!==document.body?target:trigger;
      try{ focusTarget.focus(); }
      catch(e){ trigger.focus(); }
    }
  }
}
$("#settingsBtn").onclick=()=>setSettingsOpen(!$("#settings").classList.contains("show"));
$("#settingsClose").onclick=()=>setSettingsOpen(false);
$("#setExtensionToken").onclick=async()=>{
  try{
    const result=await api("/api/settings/extension-token",{method:"POST"});
    $("#extensionPairField").hidden=false;
    $("#extensionPairCode").value=result.token;
    $("#extensionPairCode").focus();$("#extensionPairCode").select();
    toast("插件配对码仅本次显示；生成新码会使旧插件配对失效","ok");
  }catch(e){toast("生成插件配对码失败："+e.message,"warn");}
};
document.addEventListener("click",e=>{
  const panel=$("#settings");
  if(panel.classList.contains("show") && !panel.contains(e.target) && !e.target.closest("#settingsBtn"))
    setSettingsOpen(false,false);
});
function expandedHintIcon(){
  const active=document.activeElement;
  const isHint=el=>!!(el&&el.classList&&el.classList.contains("hint-icon"));
  const dismissed=el=>!!(el&&el.classList&&el.classList.contains("tip-dismissed"));
  if(isHint(active)) return dismissed(active)?null:active;
  const open=document.querySelector(".hint-icon.tip-open");
  if(open&&!dismissed(open)) return open;
  if(hoverTip&&!dismissed(hoverTip)) return hoverTip;
  return null;
}
document.addEventListener("keydown",e=>{
  if(e.key!=="Escape")return;
  const openTip=expandedHintIcon();
  if(openTip){
    openTip.classList.remove("tip-open");openTip.classList.add("tip-dismissed");
    // 焦点留在原控件：blur 会把焦点丢到 body，下一次 Esc 也无法继续关设置
    return;
  }
  if($("#settings").classList.contains("show")) setSettingsOpen(false);
});
document.querySelectorAll(".hint-icon").forEach(button=>{
  button.addEventListener("mouseenter",()=>{hoverTip=button;button.classList.remove("tip-dismissed");});
  button.addEventListener("mouseleave",()=>{if(hoverTip===button)hoverTip=null;});
  button.onclick=e=>{
    e.stopPropagation(); button.classList.remove("tip-dismissed");
    const open=!button.classList.contains("tip-open");
    document.querySelectorAll(".hint-icon.tip-open").forEach(el=>el.classList.remove("tip-open"));
    button.classList.toggle("tip-open",open);
  };
});
document.addEventListener("click",e=>{
  if(!e.target.closest(".hint-icon"))
    document.querySelectorAll(".hint-icon.tip-open").forEach(el=>el.classList.remove("tip-open"));
});
function summaryDraft(){
  const values={provider:$("#setProvider").value,model:$("#setModel").value.trim(),
    api_base:$("#setBase").value.trim()};
  // 测试连接/获取模型必须带上输入框里的草稿密钥；空白不提交，掩码交给后端识别后回退
  const key=$("#setKey").value.trim(); if(key)values.api_key=key;
  return values;
}
/* ---- 服务商预设与模型选择 ---- */
// 国产服务商优先；/api/providers 不可用时仍保留可用的本地预设
const PROVIDER_PRESETS = [
  {id:"deepseek",label:"DeepSeek",api_base:"https://api.deepseek.com/v1",default_model:"deepseek-chat"},
  {id:"moonshot",label:"月之暗面 Kimi",api_base:"https://api.moonshot.cn/v1",default_model:"moonshot-v1-8k"},
  {id:"zhipu",label:"智谱 GLM",api_base:"https://open.bigmodel.cn/api/paas/v4",default_model:"glm-4-flash"},
  {id:"dashscope",label:"通义千问",api_base:"https://dashscope.aliyuncs.com/compatible-mode/v1",default_model:"qwen-plus"},
  {id:"volcengine",label:"火山方舟（豆包）",api_base:"https://ark.cn-beijing.volces.com/api/v3",default_model:"doubao-pro-32k"},
  {id:"siliconflow",label:"硅基流动",api_base:"https://api.siliconflow.cn/v1",default_model:"deepseek-ai/DeepSeek-V3"},
  {id:"openai",label:"OpenAI 兼容",api_base:"https://api.openai.com/v1",default_model:"gpt-4o-mini"},
  {id:"custom",label:"自定义 / 中转站",api_base:"",default_model:""}
];
let providerPresets = PROVIDER_PRESETS.slice();
function normalizeProviders(raw){
  let rows=[];
  if(Array.isArray(raw)) rows=raw;
  else if(raw&&Array.isArray(raw.providers)) rows=raw.providers;
  else if(raw&&Array.isArray(raw.items)) rows=raw.items;
  else if(raw&&typeof raw==="object")
    rows=Object.entries(raw).filter(([,v])=>v&&typeof v==="object"&&!Array.isArray(v))
      .map(([id,v])=>Object.assign({id},v));
  return rows.map(row=>{
    if(typeof row==="string") return {id:row,label:row,api_base:"",default_model:"",models:[]};
    if(!row||typeof row!=="object") return null;
    const id=String(row.id||row.value||row.provider||"").trim();
    if(!id) return null;
    return {id,label:String(row.label||row.name||id),
      api_base:String(row.api_base||row.base_url||row.baseURL||""),
      default_model:String(row.default_model||row.model||""),
      models:Array.isArray(row.models)?row.models.map(m=>typeof m==="string"?m:String(m&&(m.id||m.name)||"")).filter(Boolean):[]};
  }).filter(Boolean);
}
function providerPreset(id){
  return providerPresets.find(p=>String(p.id)===String(id))||null;
}
function renderProviderOptions(selected){
  const sel=$("#setProvider"); if(!sel)return;
  const current=selected===undefined?sel.value:String(selected||"");
  const rows=providerPresets.slice();
  if(current&&!rows.some(p=>String(p.id)===current))
    rows.unshift({id:current,label:current,api_base:"",default_model:"",models:[]});
  sel.innerHTML=rows.map(p=>`<option value="${esc(p.id)}">${esc(p.label)}</option>`).join("");
  sel.value=current||(rows[0]&&rows[0].id)||"";
}
function normalizeModelIds(raw){
  let rows=[];
  if(Array.isArray(raw)) rows=raw;
  else if(raw&&Array.isArray(raw.models)) rows=raw.models;
  else if(raw&&Array.isArray(raw.data)) rows=raw.data;
  return rows.map(m=>typeof m==="string"?m:String(m&&(m.id||m.name)||""))
    .map(id=>id.trim()).filter((id,index,all)=>id&&all.indexOf(id)===index);
}
function setModelOptions(models,selected){
  const sel=$("#setModel"); if(!sel)return;
  const current=selected===undefined?String(sel.value||""):String(selected||"");
  const ids=normalizeModelIds(models);
  if(current&&!ids.includes(current)) ids.unshift(current);
  sel.innerHTML=ids.map(id=>`<option value="${esc(id)}">${esc(id)}</option>`).join("");
  sel.value=current||ids[0]||"";
}
function setModelValue(model){
  const sel=$("#setModel"); if(!sel)return;
  const value=String(model||"");
  if(value&&!Array.from(sel.querySelectorAll("option")).some(option=>option.value===value)){
    const option=document.createElement("option");
    option.value=value; option.textContent=value; sel.appendChild(option);
  }
  sel.value=value;
}
async function loadProviders(){
  try{
    const list=normalizeProviders(await api("/api/providers"));
    if(list.length) providerPresets=list;
  }catch(e){}
  renderProviderOptions();
}
const providersReady=loadProviders();
renderProviderOptions("deepseek");
setModelOptions(["deepseek-chat"],"deepseek-chat");
$("#setProvider").addEventListener("change",()=>{
  const preset=providerPreset($("#setProvider").value);
  if(!preset) return;
  if(preset.api_base) $("#setBase").value=preset.api_base;
  const models=preset.models&&preset.models.length
    ?preset.models:(preset.default_model?[preset.default_model]:[]);
  setModelOptions(models,preset.default_model||"");
});
async function withDisabled(selector, task){
  const button=$(selector);
  if(!button||button.disabled) return;   // 连点只发一次请求，避免重复计费
  button.disabled=true;
  try{ await task(); }
  finally{ button.disabled=false; }
}
$("#setModelFetch").onclick=()=>withDisabled("#setModelFetch",async()=>{
  toast("正在获取模型列表…");
  try{
    const values=summaryDraft();
    const key=$("#setKey").value.trim();
    if(key) values.api_key=key;
    const raw=await api("/api/settings/models",{method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({values})});
    if(raw&&raw.ok===false){ toast(String(raw.error||"获取模型列表失败"),"warn"); return; }
    const models=normalizeModelIds(raw);
    if(!models.length){ toast("未获取到模型，请检查服务商、API 地址与密钥","warn"); return; }
    setModelOptions(models,$("#setModel").value);
    toast(`已获取 ${models.length} 个模型`,"ok");
  }catch(e){ toast("获取模型失败："+e.message,"warn"); }
});
$("#setModelAdd").onclick=()=>{
  const input=$("#setModelManual");
  const id=(input.value||"").trim();
  if(!id){ toast("请输入模型 ID","warn"); return; }
  setModelValue(id);
  input.value="";
  toast("已添加模型："+id,"ok");
};
$("#setModelManual").addEventListener("keydown",e=>{
  if(isImeEnter(e))return;
  if(e.key==="Enter"){ e.preventDefault(); $("#setModelAdd").click(); }
});
function asrDraft(){
  const values={asr_backend:$("#setAsrBackend").value};
  const key=$("#setAsrKey").value.trim(); if(key)values.asr_doubao_key=key;
  return values;
}
function visionDraft(){
  const values={vision_api_base:$("#setVisionBase").value.trim(),
    vision_model:$("#setVisionModel").value.trim()};
  const key=$("#setVisionKey").value.trim(); if(key)values.vision_api_key=key;
  return values;
}
const TASK_OPTION_KEYS = ["asr_enabled","ocr_enabled","vision_enabled","diarization_enabled"];
// 网页与插件共用 extension/presets.js（经 /presets.js 加载）；这里的 fallback
// 只用于脚本加载失败时保持可用，不再维护第二份可编辑预设表。
const TASK_PRESETS = (typeof VideoPresets === "object" && VideoPresets) ? VideoPresets : {
  asr: {title:"字幕转写", options:{asr_enabled:true, ocr_enabled:false,
    vision_enabled:false, diarization_enabled:false}},
  asr_ocr: {title:"字幕图文", options:{asr_enabled:true, ocr_enabled:true,
    vision_enabled:false, diarization_enabled:false}},
  ocr_vision: {title:"画面理解", options:{asr_enabled:false, ocr_enabled:true,
    vision_enabled:true, diarization_enabled:false}},
  interview: {title:"访谈对话", options:{asr_enabled:true, ocr_enabled:true,
    vision_enabled:false, diarization_enabled:true}},
  full: {title:"全量分析", options:{asr_enabled:true, ocr_enabled:true,
    vision_enabled:true, diarization_enabled:true}},
  custom: {title:"自定义", options:null}
};
function syncTaskOptionInputs(value){
  $("#taskAsr").checked=!!value.asr_enabled;
  $("#taskOcr").checked=!!value.ocr_enabled;
  $("#taskVision").checked=!!value.vision_enabled;
  $("#taskDiarization").checked=!!value.diarization_enabled;
  $("#taskDiarization").disabled=!value.asr_enabled;
}
function taskOptionsFromInputs(){
  return {
    asr_enabled:$("#taskAsr").checked,
    ocr_enabled:$("#taskOcr").checked,
    vision_enabled:$("#taskVision").checked,
    diarization_enabled:$("#taskDiarization").checked
  };
}
function presetForOptions(value){
  for(const [key,preset] of Object.entries(TASK_PRESETS)){
    if(key==="custom"||!preset.options) continue;
    if(TASK_OPTION_KEYS.every(
      k=>!!preset.options[k]===!!value[k])) return key;
  }
  return "custom";
}
function updateTaskOptionSummary(){
  updateVisionBox();
  const value=taskOptionsFromInputs();
  $("#taskDiarization").disabled=!value.asr_enabled;
  const enabled=[value.asr_enabled&&"字幕转写",value.ocr_enabled&&"画面文字转写",
    value.vision_enabled&&"画面语义转写",value.diarization_enabled&&"说话人分离"].filter(Boolean);
  const cost=value.vision_enabled?"高":value.ocr_enabled||value.diarization_enabled?"中":"低";
  $("#taskOptionSummary").textContent=`${enabled.join(" · ")||"未选择处理项"}｜成本 ${cost}`;
}
function applyTaskPreset(key,syncInputs=true){
  if(syncInputs && key!=="custom" && TASK_PRESETS[key])
    syncTaskOptionInputs(TASK_PRESETS[key].options);
  updateTaskOptionSummary();
}
function applyGlobalTaskOptions(s){
  const value={asr_enabled:s.asr_enabled!==false, ocr_enabled:s.ocr_enabled!==false,
    vision_enabled:!!s.vision_enabled, diarization_enabled:!!s.diarization_enabled};
  syncTaskOptionInputs(value);
  $("#taskPreset").value=presetForOptions(value);
  updateTaskOptionSummary();
}
async function loadSettings(){
  const saveBtn=$("#setSave");
  settingsLoaded=false;
  if(saveBtn) saveBtn.disabled=true;
  try{
    const [s]=await Promise.all([api("/api/settings"),providersReady]);
    renderProviderOptions(s.provider||"deepseek");
    setModelValue(s.model||"");
    $("#setBase").value=s.api_base||"";
    $("#setWeb").checked=!!s.web_search;
    applyGlobalTaskOptions(s);
    $("#setVisionBase").value=s.vision_api_base||"";
    $("#setVisionModel").value=s.vision_model||"qwen3.8-omni-flash";
    $("#visionKeyHint").dataset.tip=s.vision_api_key?("当前密钥："+s.vision_api_key):"未配置画面语义模型密钥";
    updateVisionBox();
    $("#keyHint").dataset.tip = s.api_key ? ("当前密钥："+s.api_key) : "未配置密钥，总结将失败";
    // ASR 配置（step44：无云开关/回退开关，引擎选择 + Key + 进阶词表）
    $("#setAsrBackend").value=s.asr_backend||"local";
    $("#asrKeyHint").dataset.tip = s.asr_doubao_key ? ("当前密钥："+s.asr_doubao_key) : "未配置豆包密钥，云端字幕转写不可用";
    updateAsrCloudBox();
    settingsLoaded=true;
    if(saveBtn) saveBtn.disabled=false;
  }catch(e){
    settingsLoaded=false;
    if(saveBtn) saveBtn.disabled=true;
    toast("读取设置失败，请刷新页面后重试："+(e.message||"未知错误"),"warn");
  }
}
// 选中本地引擎时隐藏豆包配置，避免误操作云端参数
function updateAsrCloudBox(){
  const box=$("#asrCloudBox"); if(!box) return;
  box.hidden=$("#setAsrBackend").value!=="doubao";
}
$("#setAsrBackend").addEventListener("change", updateAsrCloudBox);
function updateVisionBox(){
  const box=$("#visionBox"); if(!box)return;
  box.hidden=!$("#taskVision").checked;
}
$("#taskVision").addEventListener("change",updateVisionBox);
$("#setSave").onclick=async()=>{
  if(!settingsLoaded){ toast("设置尚未读取成功，请刷新页面后重试","warn"); return; }
  const options=taskOptionsFromInputs();
  if(!options.asr_enabled&&!options.ocr_enabled&&!options.vision_enabled){
    toast("保存失败：字幕转写、画面文字转写和画面语义转写不能同时关闭","warn");
    return;
  }
  if(options.diarization_enabled&&!options.asr_enabled){
    toast("保存失败：开启说话人分离前，请先开启字幕转写","warn");
    return;
  }
  const values={...summaryDraft(),...asrDraft(),task_preset:presetForOptions(options),
    web_search:$("#setWeb").checked,...options,
    vision_api_base:$("#setVisionBase").value.trim(),vision_model:$("#setVisionModel").value.trim()};
  const k=$("#setKey").value.trim(); if(k) values.api_key=k;
  const ak=$("#setAsrKey").value.trim(); if(ak) values.asr_doubao_key=ak;
  const vk=$("#setVisionKey").value.trim(); if(vk) values.vision_api_key=vk;
  try{ const saved=await api("/api/settings",{method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify({values})});
    $("#setKey").value=""; $("#setAsrKey").value=""; $("#setVisionKey").value="";
    toast("已保存，影响下次新建的任务；当前任务可在任务行点「重新处理」应用","ok");
    if(saved&&typeof saved==="object"&&"asr_enabled" in saved) applyGlobalTaskOptions(saved);
    else loadSettings(); }
  catch(e){ toast("保存失败："+e.message,"warn"); }
};
$("#setVisionTest").onclick=()=>withDisabled("#setVisionTest",async()=>{
  toast("测试中…");
  try{ const r=await api("/api/settings/test-vision",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({values:visionDraft()})});
    if(r.ok) toast("画面语义模型可用："+r.model,"ok");
    else toast("画面语义模型不可用："+r.error,"warn"); }
  catch(e){ toast("画面语义模型测试失败："+e.message,"warn"); }
});
$("#setVisionKeyClear").onclick=async()=>{
  try{ await api("/api/settings",{method:"PUT",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({values:{vision_api_key:"__CLEAR__"}})});
    $("#setVisionKey").value=""; toast("已清除画面语义模型密钥","ok"); loadSettings(); }
  catch(e){ toast("清除失败："+e.message,"warn"); }
};
$("#setAsrKeyClear").onclick=async()=>{
  try{ await api("/api/settings",{method:"PUT",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({values:{asr_doubao_key:"__CLEAR__"}})});
    $("#setAsrKey").value=""; toast("已清除豆包密钥","ok"); loadSettings(); }
  catch(e){ toast("清除失败："+e.message,"warn"); }
};
$("#setAsrTest").onclick=()=>withDisabled("#setAsrTest",async()=>{
  toast("测试中…");
  try{ const r=await api("/api/settings/test-asr",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({values:asrDraft()})});
    if(r.ok) toast("连接成功："+r.message,"ok");
    else toast("连接失败："+r.error,"warn"); }
  catch(e){ toast("连接失败："+e.message,"warn"); }
});
$("#setKeyClear").onclick=async()=>{
  try{ await api("/api/settings",{method:"PUT",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({values:{api_key:"__CLEAR__"}})});
    $("#setKey").value=""; toast("已清除，改用环境变量","ok"); loadSettings(); }
  catch(e){ toast("清除失败："+e.message,"warn"); }
};
$("#setTest").onclick=()=>withDisabled("#setTest",async()=>{
  toast("测试中…");
  try{ const r=await api("/api/settings/test",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({values:summaryDraft()})});
    if(r.ok) toast("连接成功："+r.model+" → "+r.reply,"ok");
    else toast("连接失败："+r.error,"warn"); }
  catch(e){ toast("连接失败："+e.message,"warn"); }
});

/* ---- 任务操作：暂停/继续、OCR 开关、删除 ---- */
let reprocessId="";
function updateReprocessOptions(){
  const asr=$("#reprocessAsr").checked;
  $("#reprocessDiarization").disabled=!asr;
}
async function openReprocessDialog(id){
  const pendingSettings=api("/api/settings");
  const video=current===id&&data&&data.video?data.video:(await api(`/api/videos/${id}/timeline`)).video;
  const settings=await pendingSettings;
  // 旧任务的非空处理项不是主动定制：只有 options_customized=1 才作为局部覆盖带入
  const customized=Number(video.options_customized)===1;
  const option=(key,fallback)=>customized&&video[key]!==null&&video[key]!==undefined
    ?!!Number(video[key]):!!fallback;
  const actual=["local","doubao"].includes(video.backend)?video.backend:
    ["local","doubao"].includes(video.asr_backend_override)?video.asr_backend_override:
    settings.asr_backend||"local";
  $("#reprocessBackend").value=actual;
  $("#reprocessAsr").checked=option("asr_enabled",settings.asr_enabled!==false);
  $("#reprocessOcr").checked=option("ocr_enabled",settings.ocr_enabled!==false);
  $("#reprocessVision").checked=option("vision_enabled",!!settings.vision_enabled);
  $("#reprocessDiarization").checked=option("diarization_enabled",!!settings.diarization_enabled);
  $("#reprocessError").textContent="";
  reprocessId=id;
  updateReprocessOptions();
  const dialog=$("#reprocessDialog");
  if(!dialog.open)dialog.showModal();
}
async function submitReprocess(){
  const id=reprocessId;
  if(!id)return;
  const backend=$("#reprocessBackend").value;
  const values={
    asr_enabled:$("#reprocessAsr").checked,
    ocr_enabled:$("#reprocessOcr").checked,
    vision_enabled:$("#reprocessVision").checked,
    diarization_enabled:$("#reprocessDiarization").checked
  };
  if(!values.asr_enabled&&!values.ocr_enabled&&!values.vision_enabled){
    $("#reprocessError").textContent="至少开启字幕转写、画面文字转写或画面语义转写中的一项";
    return;
  }
  if(values.diarization_enabled&&!values.asr_enabled){
    $("#reprocessError").textContent="开启说话人分离前，请先开启字幕转写";
    return;
  }
  $("#reprocessSubmit").disabled=true;
  $("#reprocessError").textContent="";
  try{
    await api(`/api/videos/${id}/reprocess`,{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({backend,...values})});
  }catch(e){
    $("#reprocessError").textContent="操作失败："+e.message;
    $("#reprocessSubmit").disabled=false;
    return;
  }
  $("#reprocessDialog").close();
  reprocessId="";
  $("#reprocessSubmit").disabled=false;
  if(current===id){
    // 重新处理后 idx 从 0 开始：必须清零守卫并重连 SSE，否则新段落被 lastIdx 吞掉。
    // 本地先预置 processing：首个 snapshot 到达时不会被误判成「跨标签页新轮次」再清空重连。
    roundSeq++; roundPending=false; stopIdlePoll();   // 作废可能在途的跨标签页时间线恢复
    if(data&&data.video){data.video.status='processing';data.video.stage='重新处理中';}
    lastIdx=-1; lastSeq=0; resumeWaitId=null;
    resetViewState();
    speakerFilter=null; lastActiveIdx=null; followEnabled=true; followSuppressedUntil=0;
    summary=null; summaryPhase="none"; summaryError=""; stopSummaryWatch();
    hideSummaryElapsed(); setSummaryButtonLabel();
    if(data){ data.segments=[]; data.ocr=[]; data.visual=[]; data.speakers=[]; data.llm_entities=[]; }
    $("#followCurrent").hidden=true;
    render();
    $("#sumBody").innerHTML='<div class="empty">重新处理中…</div>';
    $("#sumModel").textContent='';
    closeStream(); streamOn=false;
    openStream(id,0,0); streamOn=true;
    $("#stageText").textContent='重新处理中…';
    $("#sumState").textContent='重新处理中…';
  }
  await loadList();
}
$("#reprocessForm").addEventListener("submit",e=>{e.preventDefault();submitReprocess();});
$("#reprocessCancel").onclick=()=>{$("#reprocessDialog").close();reprocessId="";};
$("#reprocessDialog").addEventListener("close",()=>{
  reprocessId=""; $("#reprocessSubmit").disabled=false; $("#reprocessError").textContent="";
});
$("#reprocessAsr").addEventListener("change",()=>{
  if(!$("#reprocessAsr").checked)$("#reprocessDiarization").checked=false;
});
["#reprocessAsr","#reprocessVision","#reprocessDiarization"].forEach(selector=>{
  $(selector).addEventListener("change",updateReprocessOptions);
});
/* ---- 删除任务：原生确认对话框，打开不删除，确认后才执行 ---- */
let deleteTarget="";
function openDeleteDialog(id,name){
  deleteTarget=id;
  $("#deleteMessage").textContent=
    `确定删除任务「${name}」及其全部字幕转写、画面文字与总结结果？此操作不可撤销。`;
  const btn=$("#deleteConfirm"); btn.disabled=false;
  const dialog=$("#deleteDialog");
  if(!dialog.open)dialog.showModal();
}
// 删除任务（本地确认与 SSE deleted）共用：停流、清总结/视图、隐藏横幅并停止播放器
function clearDeletedTaskView(reason){
  closeStream(); streamOn=false;
  roundSeq++; roundPending=false; stopIdlePoll();
  stopSummaryWatch();
  current=null; data=null; speakerFilter=null; summary=null;
  summaryPhase="none"; summaryError="";
  renderModuleStatus();
  resetViewState(); hideSummaryElapsed(); setSummaryButtonLabel();
  renderSpeakerTabs();
  $("#followCurrent").hidden=true;
  $("#videoTags").hidden=true; $("#videoTags").innerHTML="";
  $("#banner").classList.remove("show");
  $("#bannerText").textContent=""; $("#bannerHint").textContent="";
  const player=$("#player");
  player.pause(); player.removeAttribute("src"); player.load();
  $("#stageText").textContent=reason;
  $("#pane").innerHTML=`<div class="empty">${esc(reason)}</div>`;
  $("#sumBody").innerHTML=`<div class="empty">${esc(reason)}</div>`;
  $("#sumModel").textContent="";
  $("#sumState").textContent="";
  $("#speakerBar").hidden=true; $("#speakerTabs").innerHTML=""; $("#renameSpeaker").hidden=true;
}
async function submitDelete(){
  const id=deleteTarget;
  if(!id)return;
  const btn=$("#deleteConfirm");
  btn.disabled=true;
  try{
    const delResult=await api(`/api/videos/${id}`,{method:'DELETE'});
    // 任务已删成功；仅当磁盘产物清理失败时提示（P1：不能因磁盘失败就报整体失败）
    if(delResult && delResult.disk_error) toast('任务已删除，但磁盘文件清理失败，可手动删除 work/'+id+' 目录','warn');
  }catch(e){
    // 失败先关对话框：toast 永远在模态层之下，开着 dialog 用户看不到提示
    $("#deleteDialog").close(); deleteTarget="";
    btn.disabled=false;
    toast('操作失败：'+e.message,'warn');
    await loadList();
    return;
  }
  deleteTarget="";
  btn.disabled=false;
  $("#deleteDialog").close();
  if(current===id) clearDeletedTaskView('任务已删除');
  renderModuleStatus();   // 与既有删除契约一致：删后状态区立即收口
  await loadList();
}
$("#deleteCancel").onclick=()=>{$("#deleteDialog").close();deleteTarget="";};
$("#deleteDialog").addEventListener("close",()=>{
  deleteTarget=""; $("#deleteConfirm").disabled=false;
});
$("#deleteConfirm").onclick=submitDelete;
async function jobAction(act,id){
  const job=$(`.job[data-id="${id}"]`);
  const name=job?job.querySelector('.t').textContent:id;
  try{
    if(act==='pause'){
      const paused=job&&job.dataset.status==='paused';
      await api(`/api/videos/${id}/${paused?'resume':'pause'}`,{method:'POST'});
      if(current===id){
        $("#stageText").textContent=paused?'继续处理':'已暂停 · 可继续处理';
        if(paused){
          resumeWaitId=id;   // 等首个新段判断原地继续/从头重新处理，不得在 resume 时盲目清空
          if(!streamOn){ streamOn=true; openStream(id,lastIdx+1,lastSeq); }
        }
      }
    }else if(act==='reprocess'){
      await openReprocessDialog(id);
      return;
    }else if(act==='del'){
      openDeleteDialog(id,name);
      return;
    }
    await loadList();
  }catch(e){ toast('操作失败：'+e.message,'warn'); await loadList(); }
}

/* ---- 列表 ---- */
let taskPlatform="all", taskStatus="all", taskQuery="", taskFilterTimer=null;
/* ---- 深链：地址带 ?vid=<id> 时首屏自动选中该任务（插件「在视频信息提取台打开」入口） ---- */
// 任务 id 由 db.new_id() 生成为 12 位十六进制；严格校验，避免任意字符串拼进 API 路径
function deepLinkVid(){
  try{
    const vid=(new URLSearchParams(location.search||"").get("vid")||"").trim();
    return /^[0-9a-f]{12}$/i.test(vid)?vid:"";
  }catch(e){ return ""; }   // 旧浏览器没有 URLSearchParams：当作没有深链
}
let pendingVid=deepLinkVid();   // 首屏列表就绪后消费一次，轮询不会重复选中
function syncTaskFilters(items){
  const select=$("#platformFilter");
  const platforms=[...new Set(items.map(v=>v.platform).filter(Boolean))].sort();
  if(taskPlatform!=="all"&&!platforms.includes(taskPlatform))taskPlatform="all";
  const options=["all",...platforms];
  const nextKey=options.join("\u0000");
  const currentKey=[...select.querySelectorAll("option")].map(option=>option.value).join("\u0000");
  // 轮询期间选项没变就不重建 innerHTML，避免打断正在展开的下拉与丢焦点。
  if(currentKey!==nextKey){
    select.innerHTML=options.map(p=>`<option value="${esc(p)}">${p==="all"?"全部平台":esc(platformLabel(p))}</option>`).join("");
  }
  select.value=taskPlatform;
}
// 选中行只按 current 判定：整体重绘与局部轮询共用同一规则，
// 否则切换两个同状态任务时 canPatch 分支不会改 active，旧高亮会残留。
// aria-current 给选中行一个不依赖颜色的可访问状态。
function syncJobActive(box){
  box.querySelectorAll(".job").forEach(el=>{
    const on=el.dataset.id===current;
    el.classList.toggle("active",on);
    if(on)el.setAttribute("aria-current","true"); else el.removeAttribute("aria-current");
  });
}
// 终态任务没有实时流：保留低频探活，另一个标签页开始新一轮时由 loadList 统一识别。
function stopIdlePoll(){
  if(idleTimer){ clearInterval(idleTimer); idleTimer=null; }
}
function syncIdlePoll(){
  const v=data&&data.video&&data.video.id===current?data.video:null;
  const terminal=!!v&&!streamOn&&IDLE_STATUSES.has(v.status);
  // 列表本身已有 2 秒轮询时不再叠加低频探活，避免重复请求
  if(terminal&&!timer){
    if(!idleTimer)
      idleTimer=setInterval(()=>{ loadList().catch(()=>{}); },IDLE_POLL_MS);
  }else stopIdlePoll();
}
async function loadList(){
  const seq=++listSeq;
  const d=await api("/api/videos");
  if(seq!==listSeq)return;
  const openId=pendingVid; pendingVid=null;   // 深链只消费一次
  // 深链不依赖「最新 100 条」列表：直接按 id 请求 timeline，404 再判定任务不存在。
  if(openId)
    select(openId,{deepLink:true}).catch(e=>toast("打开任务失败："+e.message,"warn"));
  syncTaskFilters(d.items);
  const total=d.items.length;
  const allItems=d.items;   // 选中任务的状态不受列表筛选影响，必须从原始列表取
  d.items=d.items.filter(v=>(taskPlatform==="all"||v.platform===taskPlatform)&&
    (taskStatus==="all"||(taskStatus==="active"?ACTIVE.includes(v.status):v.status===taskStatus))&&
    (!taskQuery||(v.title||v.source||"").toLowerCase().includes(taskQuery)));
  const box=$("#list");
  $("#taskCount").textContent=d.items.length===total?`${total} 条`:`${d.items.length}/${total} 条`;
  // 轮询开关必须在空列表提前返回之前收口，否则筛到空列表后定时器永不停止。
  const busy=d.items.some(x=>ACTIVE.includes(x.status));
  if(busy&&!timer) timer=setInterval(loadList,2000);
  if(!busy&&timer){clearInterval(timer);timer=null;}
  syncIdlePoll();
  if(!d.items.length){ box.innerHTML='<div class="empty">暂无任务</div>'; return; }
  const existing=[...box.querySelectorAll(".job")];
  const canPatch=existing.length===d.items.length&&d.items.every((v,i)=>{
    const el=existing[i];
    return el&&el.dataset.id===v.id&&el.dataset.status===v.status&&
      el.dataset.queuePosition===String(v.queue_position||"")&&
      el.dataset.cover===(v.cover_path||"")&&
      el.querySelector('.t')?.textContent===(v.title||v.source);
  });
  if(canPatch){
    d.items.forEach((v,i)=>{
      const el=existing[i];
      const chip=el.querySelector('.chip-elapsed');
      if(chip)chip.outerHTML=elapsedChip(v);
      const stages=el.querySelector('.job-stages');
      if(stages)stages.innerHTML=jobStageHtml(v);
      const bar=el.querySelector('.bar i'); if(bar)bar.style.width=`${v.progress||0}%`;
    });
    syncJobActive(box);
  }else box.innerHTML=d.items.map(v=>{
    const canPause=ACTIVE.includes(v.status), isPaused=v.status==='paused';
    const canReprocess=['done','failed','interrupted','awaiting_confirm'].includes(v.status);
    const srcUrl=externalUrl(v.source);   // 本地文件任务为空，不显示原链接
    const sourceLink=srcUrl?`<a class="job-act job-link" href="${esc(srcUrl)}" target="_blank" rel="noopener noreferrer"
          title="打开原始页面" aria-label="打开原始页面（新标签）">
          <svg class="ico"><use href="#i-link"/></svg></a>`:'';
    const actions=`
      <div class="job-acts">
        ${canReprocess?`<button class="job-act reprocess" data-act="reprocess" data-id="${v.id}"
          title="重新处理（可换引擎）" aria-label="重新处理">
          <svg class="ico"><use href="#i-refresh"/></svg></button>`:''}
        <button class="job-act ${isPaused?'paused':''}" data-act="pause" data-id="${v.id}"
          title="${isPaused?'继续任务':'暂停任务'}" aria-label="${isPaused?'继续任务':'暂停任务'}"
          ${canPause||isPaused?'':'disabled'}>
          <svg class="ico"><use href="#${isPaused?'i-play':'i-pause'}"/></svg></button>
        ${sourceLink}
        <button class="job-act danger" data-act="del" data-id="${v.id}"
          title="删除任务及结果" aria-label="删除任务">
          <svg class="ico"><use href="#i-trash"/></svg></button>
      </div>`;
    return `<div class="job" data-id="${v.id}" data-status="${v.status}" data-queue-position="${v.queue_position||''}" data-cover="${esc(v.cover_path||'')}" role="listitem" tabindex="0"
         aria-label="打开任务 ${esc(v.title||v.source)}">
      <div class="job-cover"><img src="/api/videos/${v.id}/cover?v=${encodeURIComponent(v.cover_path||'placeholder')}" alt="" loading="lazy"
        onerror="this.style.display='none'" /></div>
      <div class="job-main">
        <div class="t" title="${esc(v.title||v.source)}">${esc(v.title||v.source)}</div>
        <div class="m"><span class="chip ${v.status}">${STATUS[v.status]||v.status}</span>${queueChip(v)}
          <span>${esc(platformLabel(v.platform))}</span><span>${v.duration?fmt(v.duration):''}</span>${elapsedChip(v)}</div>
        <div class="job-stages">${jobStageHtml(v)}</div>
        ${v.status==='done'?'':`<div class="bar"><i style="width:${v.progress||0}%"></i></div>`}
        ${actions}
      </div>
    </div>`;
  }).join("");
  syncJobActive(box);
  box.querySelectorAll(".job").forEach(el=>{
    el.onclick=()=>select(el.dataset.id).catch(e=>toast("打开任务失败："+e.message,"warn"));
    el.onkeydown=e=>{if(e.target!==el)return;if(e.key==="Enter"||e.key===" "){e.preventDefault();
      select(el.dataset.id).catch(err=>toast("打开任务失败："+err.message,"warn"));}};
  });
  // 操作按钮：阻止冒泡，避免触发行选中（原链接是 <a>，单独绑定，不能进 jobAction）
  box.querySelectorAll("button.job-act").forEach(btn=>{
    btn.onclick=e=>{e.stopPropagation(); jobAction(btn.dataset.act,btn.dataset.id);};
  });
  // 原链接：新标签打开原页面；阻止冒泡，点到链接不改变当前任务
  box.querySelectorAll(".job-link").forEach(a=>{
    a.onclick=e=>{e.stopPropagation();};
  });
  const v=allItems.find(x=>x.id===current);
  if(v){
    if(data&&data.video&&data.video.id===current){
      // 列表轮询也可能先看到其他标签页触发的新轮次阶段（如重试中）
      noteStreamStage(v.stage,v.status);
      Object.assign(data.video,{
        status:v.status,stage:v.stage,progress:v.progress,ocr_status:v.ocr_status,
        vision_status:v.vision_status,ocr_error:v.ocr_error,vision_error:v.vision_error});
    }
    renderModuleStatus();
    const stage=(v.stage&&v.stage!==STATUS[v.status])?` · ${v.stage}`:"";
    $("#stageText").textContent=`${STATUS[v.status]||v.status}${stage}${v.error?` · ${v.error}`:""}`;
    const waiting=v.status==="awaiting_confirm", broken=v.status==="interrupted";
    $("#banner").classList.toggle("show",waiting||broken);
    $("#bannerText").textContent=waiting?`该视频时长 ${(v.duration/3600).toFixed(1)} 小时，超过 2 小时提醒线。`:broken?"上次处理因服务重启中断。":"";
    $("#bannerHint").textContent=waiting?"继续处理会显著增加耗时与显存占用。":broken?"将重新处理该视频；已生成的内容会先保留，失败时自动恢复。":"";
    $("#continueBtn").textContent=waiting?"继续处理":"重新处理";
  }
  syncIdlePoll();
}

// step34 P3：视频/封面未就绪时的占位控制
function showPlayerPh(text){
  const ph=$("#playerPh");
  if(!ph)return;
  if(text){ $("#playerPhText").textContent=text; ph.hidden=false; }
  else ph.hidden=true;
}
// 切任务先清空上一任务的视图：旧段落/总结/说话人/阶段/横幅绝不残留到新任务
function clearSelectedTaskView(){
  data=null; summary=null; summaryPhase="none"; summaryError="";
  moduleStatusKey=null;   // 新任务首次状态仍要让读屏播报
  speakerFilter=null; lastActiveIdx=null; lastIdx=-1; lastSeq=0; resumeWaitId=null;
  roundSeq++; roundPending=false; stopIdlePoll();
  followEnabled=true; followSuppressedUntil=0;
  hideSummaryElapsed();
  renderModuleStatus(); renderSpeakerTabs();
  $("#moduleStatus").hidden=true;
  $("#videoTags").hidden=true; $("#videoTags").innerHTML="";
  $("#banner").classList.remove("show");
  $("#bannerText").textContent=""; $("#bannerHint").textContent="";
  $("#stageText").textContent='加载任务中…';
  $("#pane").innerHTML='<div class="empty">加载任务中…</div>';
  $("#sumBody").innerHTML='<div class="empty">加载总结…</div>';
  $("#sumModel").textContent="未生成";
  $("#sumState").textContent="";
  $("#followCurrent").hidden=true;
  $("#speakerBar").hidden=true; $("#speakerTabs").innerHTML=""; $("#renameSpeaker").hidden=true;
  showPlayerPh("视频准备中…");
}
async function select(id, opts={}){
  const seq=++selectSeq;   // 选择代次：晚到的旧 timeline 不得覆盖当前任务
  pendingSeek=null;        // 手动切换任务时丢弃上一任务未消费的跳转
  closeStream(); streamOn=false;
  stopSummaryWatch();
  savePaneScroll();
  resetViewState();                        // 切换任务：三个视图的搜索/滚动全部归零
  clearSelectedTaskView();                 // 旧 pane/总结/说话人/阶段/横幅全部清空
  current=id;
  renderModuleStatus();
  setSummaryButtonLabel();
  // 先不盲目加载视频流：任务刚建好时还没有 video_path，加载会 404 黑屏（step34 P3）
  $("#player").pause(); $("#player").removeAttribute("src"); $("#player").load();
  let d;
  try{
    d=await api(`/api/videos/${id}/timeline`);
  }catch(e){
    if(seq!==selectSeq||current!==id) return;   // 用户已切走：丢弃过期失败
    clearSelectedTaskView();                     // 回到安全空态，不保留旧任务内容
    if(opts.deepLink&&e.status===404){
      // 深链以 timeline 404 为准：目标已删除时不留下幽灵选中任务。
      // 列表可能先于 timeline 渲染并点亮了该行，这里必须同步清掉 active/aria-current。
      current=null;
      syncJobActive($("#list"));
      $("#stageText").textContent='未选择视频';
      $("#pane").innerHTML='<div class="empty">未找到链接中的任务，可能已删除</div>';
      $("#sumBody").innerHTML='<div class="empty">未找到链接中的任务，可能已删除</div>';
      $("#sumModel").textContent="未生成";
      showPlayerPh("视频加载失败");
      toast("未找到链接中的任务，可能已删除","warn");
      return;
    }
    $("#stageText").textContent='加载任务失败：'+e.message;
    $("#pane").innerHTML=`<div class="empty">加载任务失败：${esc(e.message)}</div>`;
    $("#sumBody").innerHTML='<div class="empty">无法加载任务，请刷新后重试</div>';
    showPlayerPh("视频加载失败");
    toast("加载任务失败："+e.message,"warn");
    return;
  }
  if(seq!==selectSeq||current!==id) return;   // 用户已切走：丢弃过期响应
  data=d;
  // 断点位置：已有段的最后 idx；实时流从这里之后补发，不重复
  lastIdx=data.segments.length
    ? Math.max(...data.segments.map(s=>s.idx!=null?s.idx:0)) : -1;
  lastSeq=0;
  render(); loadList(); loadSummary();
  const st=data.video.status;
  // 视频文件已就绪才加载播放器；否则等 SSE ready 事件（onReady 会加载并隐藏占位）
  if(data.video && data.video.video_path){
    $("#player").src=`/api/videos/${id}/stream`; $("#player").load(); showPlayerPh(null);
  }else{
    showPlayerPh(ACTIVE.includes(st)?'视频下载中，完成后自动播放':'视频尚未就绪');
  }
  if(ACTIVE.includes(st)||st==='paused'){
    streamOn=true; openStream(id, lastIdx+1, 0);
  }
  syncIdlePoll();   // 终态任务选中后保持低频探活，等待其他标签页开启新轮次
}

function renderModuleStatus(){
  const el=$("#moduleStatus"); if(!el)return;
  const v=data&&data.video&&data.video.id===current?data.video:null;
  const modules=[["ocr_status","画面文字转写"],["vision_status","画面语义转写"]];
  const labels=v&&v.status==="processing"?modules.flatMap(([key,name])=>{
    if(v[key]==="pending")return [name+"等待中"];
    if(v[key]!=="running")return [];
    if(key==="ocr_status"){
      // 只有拿到真实总帧数才显示明细；没有数据时保持简短文案，不虚构 0/0
      const total=Number(v.frames_total), done=Number(v.frames_done), reused=Number(v.frames_reused);
      if(v.frames_total!=null&&v.frames_done!=null&&Number.isFinite(total)&&Number.isFinite(done)&&total>0&&done>=0){
        const reuse=Number.isFinite(reused)&&reused>0?`（复用 ${reused}）`:"";
        return [`${name}中 已完成 ${done}/${total}${reuse}`];
      }
    }
    return [name+"中"];
  }):[];
  const stateKey=v?`${v.status}|${v.ocr_status||""}|${v.vision_status||""}`:"";
  const stateChanged=stateKey!==moduleStatusKey;
  moduleStatusKey=stateKey;
  // 帧进度每推进一帧都会重绘；先切 aria-live 再写文本，只有 pending/running/终态
  // 切换才播报，纯数字刷新保持 off，避免读屏被连续数字淹没。
  el.setAttribute("aria-live", stateChanged ? "polite" : "off");
  el.textContent=labels.join(" · ");
  el.hidden=!labels.length;
}
function render(){
  renderModuleStatus();
  if(!data)return;
  const v=data.video;
  const box=$("#videoTags");
  const tags=v.tags||[];
  box.hidden=!tags.length;
  box.innerHTML=tags.slice(0,6).map(t=>`<span class="chip">#${esc(t)}</span>`).join("");
  renderSpeakerTabs();
  renderPane();
  if(!searchActive) updateCounts();
}

function speakerLabel(id){
  const speaker=(data&&data.speakers||[]).find(s=>String(s.id)===String(id));
  if(speaker) return speaker.label;
  const n=Number(id)+1;
  return `说话人${CN_NUMERALS[n-1]||String(n)}`;
}
function activeView(){ return viewState[tab] || viewState.asr; }
function savePaneScroll(){
  const pane=$("#pane");
  if(pane && viewState[tab]) viewState[tab].scrollTop=pane.scrollTop||0;
}
function resetViewState(){
  VIEW_KEYS.forEach(key=>{
    const view=viewState[key];
    view.seq++;                 // 使在途搜索响应失效
    view.query=""; view.active=false; view.items=[]; view.scrollTop=0; view.error="";
    if(key==="ent") view.filter="all";
  });
  searchActive=false;
  clearTimeout(searchTimer); searchTimer=null;
  const input=$("#search"); if(input) input.value="";
  updateSearchPlaceholder();
}
function updateSearchPlaceholder(){
  const input=$("#search"); if(input) input.placeholder=SEARCH_PLACEHOLDER[tab]||SEARCH_PLACEHOLDER.asr;
}
function updateCounts(){
  if(!data)return;
  $("#sumState").textContent=`分段 ${data.segments.length} · 实体 ${(data.llm_entities||[]).length}`;
}
function renderSpeakerTabs(){
  const speakers=data&&data.speakers||[], visible=tab==="asr"&&!searchActive&&speakers.length>0;
  // 重绘会销毁当前按钮：先记住焦点所在的说话人 key，重建后把焦点还给新节点
  const focusedEl=document.activeElement;
  const inside=focusedEl&&focusedEl.closest?focusedEl.closest("#speakerTabs"):null;
  const focusedSpeaker=inside&&focusedEl.dataset&&focusedEl.dataset.speaker!==undefined
    ? focusedEl.dataset.speaker:null;
  $("#speakerBar").hidden=!visible;
  if(!visible)return;
  if(speakerFilter!==null&&!speakers.some(s=>String(s.id)===String(speakerFilter)))speakerFilter=null;
  $("#speakerTabs").innerHTML=`<button type="button" class="speaker-tab ${speakerFilter===null?'on':''}" data-speaker="" role="tab" aria-controls="pane" aria-selected="${speakerFilter===null}" tabindex="${speakerFilter===null?0:-1}">完整字幕</button>`+
    speakers.map(s=>{
      const active=String(speakerFilter)===String(s.id);
      return `<button type="button" class="speaker-tab ${active?'on':''}" data-speaker="${esc(s.id)}" role="tab" aria-controls="pane" aria-selected="${active}" tabindex="${active?0:-1}">${esc(s.label)}</button>`;
    }).join("");
  $("#renameSpeaker").hidden=speakerFilter===null;
  if(focusedSpeaker!==null){
    const tabs=[...$("#speakerTabs").querySelectorAll('[role="tab"]')];
    const target=tabs.find(tab=>tab.dataset.speaker===focusedSpeaker)||
      tabs.find(tab=>tab.getAttribute("aria-selected")==="true");
    if(target)target.focus();
  }
}
$("#speakerTabs").addEventListener("keydown",e=>{
  if(e.key!=="ArrowLeft"&&e.key!=="ArrowRight")return;
  const tabs=[...$("#speakerTabs").querySelectorAll('[role="tab"]')];
  const index=tabs.indexOf(document.activeElement);
  if(index<0)return;
  e.preventDefault();
  const next=tabs[(index+(e.key==="ArrowRight"?1:-1)+tabs.length)%tabs.length];
  next.focus();
});
$("#speakerTabs").onclick=e=>{
  const button=e.target.closest("[data-speaker]");if(!button)return;
  speakerFilter=button.dataset.speaker===""?null:button.dataset.speaker;
  lastActiveIdx=null;renderSpeakerTabs();renderPane();
  // 点击/键盘激活后把焦点明确放到新的选中 tab：Safari 或脚本点击不会自动聚焦
  const selected=$("#speakerTabs").querySelector('[aria-selected="true"]');
  if(selected)selected.focus();
};
/* ---- 说话人改名：原生对话框；取消不发 PUT，空白不提交 ---- */
let renameTarget=null;
function openRenameDialog(){
  if(speakerFilter===null||!data)return;
  const speaker=(data.speakers||[]).find(s=>String(s.id)===String(speakerFilter));
  renameTarget=String(speakerFilter);
  const input=$("#renameSpeakerName");
  input.value=speaker?speaker.label:"";
  $("#renameError").textContent="";
  const dialog=$("#renameDialog");
  if(!dialog.open)dialog.showModal();
  input.focus(); input.select();
}
async function submitRename(){
  const target=renameTarget, name=$("#renameSpeakerName").value.trim();
  if(target===null||!current)return;
  if(!name){ $("#renameError").textContent="请输入说话人姓名"; return; }
  const speaker=(data&&data.speakers||[]).find(s=>String(s.id)===String(target));
  const submit=$("#renameSubmit");
  submit.disabled=true;
  $("#renameError").textContent="";
  try{
    await api(`/api/videos/${current}/speakers/${encodeURIComponent(target)}`,{method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify({name})});
  }catch(e){
    $("#renameError").textContent="改名失败："+e.message;
    submit.disabled=false;
    return;
  }
  if(speaker){speaker.name=name;speaker.label=name;speaker.confirmed=true;speaker.source="manual";}
  renameTarget=null;
  submit.disabled=false;
  $("#renameDialog").close();
  renderSpeakerTabs();renderPane();
}
$("#renameSpeaker").onclick=openRenameDialog;
$("#renameForm").addEventListener("submit",e=>{e.preventDefault();submitRename();});
$("#renameCancel").onclick=()=>{$("#renameDialog").close();renameTarget=null;$("#renameError").textContent="";};
function bindRows(){ $("#pane").querySelectorAll(".row").forEach(el=>el.onclick=()=>seek(+el.dataset.t)); }
// 首/末段滚动缓冲：半视口减半行高，顶/底滚动位置也能让首/末行完整居中
const PANE_BUFFER='<div class="pane-buffer" aria-hidden="true"></div>';
function paneFrame(html){ return PANE_BUFFER+html+PANE_BUFFER; }
function syncPaneBuffers(){
  const pane=$("#pane"); if(!pane)return;
  const buffers=pane.querySelectorAll(".pane-buffer"); if(!buffers.length)return;
  const rows=pane.querySelectorAll(".row"), half=Math.max(0,pane.clientHeight/2);
  // 缓冲 = 半视口 - 半行高：顶/底滚动位置本身就能让首/末行完整居中
  const pad=row=>row?Math.max(0,half-row.getBoundingClientRect().height/2):0;
  buffers[0].style.height=pad(rows[0])+"px";
  buffers[buffers.length-1].style.height=pad(rows[rows.length-1])+"px";
}
// 各视图只写自己的内容，并在重绘后恢复自己的滚动位置
function setPaneContent(key, html, bind){
  const pane=$("#pane");
  pane.innerHTML=html;
  if(bind)bind(pane);
  pane.scrollTop=(viewState[key]&&viewState[key].scrollTop)||0;
}
function transcriptEmptyHtml(){
  const v=data.video||{};
  if(v.status==="failed")
    return `<div class="empty">字幕转写失败${v.error?`：${esc(v.error)}`:""}</div>`;
  if(ACTIVE.includes(v.status)||v.status==="paused")
    return '<div class="empty">正在转写字幕…</div>';
  return '<div class="empty">暂无字幕内容（可能仍在处理中，或为纯音乐/静音）</div>';
}
function renderTranscriptView(){
  const view=viewState.asr;
  if(view.active) return renderSearchResults();
  const segments=speakerFilter===null?data.segments:data.segments.filter(s=>String(s.speaker)===String(speakerFilter));
  let html;
  if(!segments.length) html=speakerFilter===null?transcriptEmptyHtml():'<div class="empty">该说话人暂无字幕</div>';
  else html=segments.map((s,i)=>
    `<div class="row" data-t="${s.start}" data-i="${s.idx!=null?s.idx:i}"><div class="ts">${fmt(s.start)}</div>
     <div class="txt">${s.speaker!==null&&s.speaker!==undefined?`<span class="spk">${esc(speakerLabel(s.speaker))}</span>`:''}${esc(s.text)}</div></div>`).join("");
  setPaneContent("asr",paneFrame(html),()=>{ bindRows(); syncPaneBuffers(); });
}
// 画面文字与画面语义共用一条画面时间轴：按 start 归并，保留各自来源与帧名
function visualTimeline(){
  const items=[];
  (data.ocr||[]).forEach((b,i)=>items.push(Object.assign({},b,{_kind:"ocr",_i:i})));
  (data.visual||[]).forEach((b,i)=>items.push(Object.assign({},b,{_kind:"visual",_i:i})));
  items.sort((a,b)=>Number(a.start||0)-Number(b.start||0)||
    (a._kind===b._kind?a._i-b._i:(a._kind==="ocr"?-1:1)));
  return items;
}
function visualRowHtml(b){
  const source=b._kind==="visual"?"画面语义":"画面文字";
  const frame=`<span class="frame-tag">帧 ${esc(b.frame||"—")}</span>`;
  const verbatim=b.verbatim?`<span class="sub"> 原文：${esc(b.verbatim)}</span>`:"";
  return `<div class="row visual-row" data-t="${b.start}" data-src="${b._kind}">
    <div class="ts">${fmt(b.start)}</div>
    <div class="txt"><span class="src-tag src-${b._kind}">${source}</span>${frame}${esc(b.text)}${verbatim}</div></div>`;
}
// 画面类错误前缀去重：后端错误可能已带新旧术语的失败前缀，前端不再重复拼接
const VISUAL_ERROR_RENAMES = [
  ["画面识别失败","画面文字转写失败"], ["画面识别","画面文字转写"],
  ["视觉增强失败","画面语义转写失败"], ["视觉增强","画面语义转写"]
];
function visualErrorText(prefix, err){
  let text=String(err||"").trim();
  for(const [oldName,newName] of VISUAL_ERROR_RENAMES){
    if(text.startsWith(oldName)){ text=newName+text.slice(oldName.length); break; }
  }
  if(!text) return prefix;
  const root=prefix.replace(/(失败|部分完成)$/,"");
  return text.startsWith(root) ? text : `${prefix}：${text}`;
}
function renderVisualView(){
  const view=viewState.ocr;
  if(view.active) return renderSearchResults();
  const v=data.video||{};
  const os=v.ocr_status||((data.ocr||[]).length?"ok":"pending");
  const vs=v.vision_status||"skipped";
  const parts=[];
  if(os==="pending"||os==="running") parts.push('<div class="empty">正在转写画面文字…</div>');
  else if(os==="skipped") parts.push('<div class="empty">画面文字转写已关闭或已跳过</div>');
  else if(os==="failed") parts.push(`<div class="empty">${esc(visualErrorText("画面文字转写失败", v.ocr_error))}</div>`);
  else if(os==="partial") parts.push(`<div class="empty">${esc(visualErrorText("画面文字转写部分完成", v.ocr_error))}</div>`);
  if(vs==="running") parts.push('<div class="empty">画面语义转写进行中…</div>');
  else if(vs==="failed"||vs==="partial")
    parts.push(`<div class="empty">${esc(visualErrorText(vs==="failed"?"画面语义转写失败":"画面语义转写部分完成", v.vision_error))}</div>`);
  const timeline=visualTimeline();
  if(timeline.length) parts.push(timeline.map(visualRowHtml).join(""));
  else if(!parts.length) parts.push('<div class="empty">暂无画面文字或画面语义</div>');
  setPaneContent("ocr",paneFrame(parts.join("")),()=>bindRows());
}
function renderEntityView(){
  const view=viewState.ent;
  if(view.active) return renderSearchResults();
  // 筛选按钮会在重绘中重建：记住焦点来源，重建后把焦点还给同值按钮
  const focusedEl=document.activeElement;
  const inside=focusedEl&&focusedEl.closest?focusedEl.closest("#pane"):null;
  const focusedFilter=inside&&focusedEl.dataset&&focusedEl.dataset.entFilter!==undefined
    ? focusedEl.dataset.entFilter:null;
  const ents=data.llm_entities||[];
  const tools=ents.filter(e=>e.type==="tool");
  const filter=view.filter==="tool"?"tool":"all";
  let html="";
  if(summaryPhase==="running") html+='<div class="empty">AI 正在提取关键实体…</div>';
  else if(summaryPhase==="skipped") html+='<div class="empty">自动总结已跳过：已有总结正在生成，完成后会自动更新</div>';
  else if(summaryPhase==="failed")
    html+=`<div class="empty">${errHtml(summaryError||"总结生成失败")}</div>`;
  if(ents.length){
    html+='<div class="ent-filters" role="group" aria-label="实体筛选">'
      +`<button type="button" class="ent-filter" data-ent-filter="all" aria-pressed="${filter==="all"}">全部 ${ents.length}</button>`
      +`<button type="button" class="ent-filter" data-ent-filter="tool" aria-pressed="${filter==="tool"}">工具 ${tools.length}</button>`
      +'</div>';
    html+='<div class="ent-legend" aria-hidden="true"><svg class="ent-ico ent-ext"><use href="#i-external"/></svg> 链接/搜索 · <svg class="ent-ico"><use href="#i-search"/></svg> 搜索 · <svg class="ent-ico ent-seek"><use href="#i-seek"/></svg> 播放</div>';
    if(filter==="tool"){
      html+=tools.length
        ? `<div class="ent-group">工具 · ${tools.length}</div>`+tools.map(e=>entityChip(e,'')).join("")
        : '<div class="empty">本视频没有识别到工具</div>';
    }else{
      for(const type of ENTITY_TYPES){
        const arr=ents.filter(e=>e.type===type); if(!arr.length)continue;
        html+=`<div class="ent-group">${label(type)} · ${arr.length}</div>`;
        html+=arr.map(e=>entityChip(e,'')).join("");
      }
    }
  }else if(summaryPhase!=="running"&&summaryPhase!=="failed"&&summaryPhase!=="skipped"){
    html+='<div class="empty">尚未生成关键实体，请先在右侧生成总结</div>';
  }
  setPaneContent("ent",paneFrame(html),pane=>{
    pane.querySelectorAll(".ent-play[data-t]").forEach(el=>{
      el.onclick=()=>seek(+el.dataset.t);
    });
    pane.querySelectorAll("[data-ent-filter]").forEach(button=>{
      button.onclick=()=>{
        const filter=button.dataset.entFilter==="tool"?"tool":"all";
        viewState.ent.filter=filter;
        viewState.ent.scrollTop=0;
        renderEntityView();
        // 与说话人 tab 一致：重绘后显式把焦点放到新的选中筛选按钮
        const selected=$("#pane").querySelector(`[data-ent-filter="${filter}"]`);
        if(selected)selected.focus({preventScroll:true});
      };
    });
  });
  if(focusedFilter!==null){
    const target=$("#pane").querySelector(`[data-ent-filter="${focusedFilter}"]`)||
      $("#pane").querySelector(`[data-ent-filter="${filter}"]`);
    // 焦点恢复不能把 setPaneContent 已恢复的滚动位置滚回顶部
    if(target)target.focus({preventScroll:true});
    const pane=$("#pane");
    if(pane)pane.scrollTop=(viewState.ent&&viewState.ent.scrollTop)||0;
  }
}
function renderSearchResults(){
  const view=viewState[tab];
  const p=$("#pane");
  if(!view)return;
  if(view.error){
    p.innerHTML=`<div class="empty">搜索失败：${esc(view.error)}</div>`;
    $("#sumState").textContent=`搜索失败 · ${VIEW_LABELS[tab]||""}`;
    return;
  }
  const items=view.items||[];
  const hq=esc(view.query||"");
  const srcName={asr:"字幕",ocr:"画面文字",visual:"画面语义",ent:"实体"};
  const html=items.length?items.map(it=>{
    const sname=srcName[it.src]||'结果';
    const txt=esc(it.text||'').replace(new RegExp(hq.replace(/[.*+?^${}()|[\]\\]/g,'\\$&'),'gi'),m=>`<mark>${m}</mark>`);
    return `<div class="row search-row" data-t="${it.start}" data-v="${esc(it.video_id)}" data-src="${esc(it.src)}">
      <div class="ts">${fmt(it.start)} <span class="chip">${sname}</span></div><div class="txt">${txt}</div></div>`;
  }).join(''):`<div class="empty">在「${VIEW_LABELS[tab]||""}」中未找到“${hq}”</div>`;
  p.innerHTML=paneFrame(html);
  p.querySelectorAll(".search-row").forEach(el=>el.onclick=()=>{
    const vid=el.dataset.v, t=+el.dataset.t;
    if(vid && vid!==current){
      select(vid).then(()=>{
        if(current!==vid) return;
        pendingSeek={vid,t};
        consumePendingSeek(vid);
      }).catch(e=>toast("打开任务失败："+e.message,"warn"));
    }
    else seek(t);
  });
  $("#sumState").textContent=`搜索“${(view.query||"").slice(0,20)}” · ${items.length} 条结果`;
}
function renderPane(){
  if(!data)return;
  if(tab!=="asr"||searchActive) $("#followCurrent").hidden=true;   // 「回到当前」只属于转写正文
  const view=viewState[tab];
  if(view&&view.active) return renderSearchResults();
  if(tab==="asr") renderTranscriptView();
  else if(tab==="ocr") renderVisualView();
  else renderEntityView();
}

/* ---- 实时转写流（SSE） ---- */
// 事件定序：快照携带当前 seq 后，早于它的「状态类」迟到事件绝不能覆盖新状态；
// 快照不覆盖 ready/speakers/extras/deleted 等一次性事件，握手补发的旧事件仍需放行。
const STREAM_STATE_EVENTS = new Set(["status","stage","summary"]);
// 其他标签页触发新一轮（暂停后继续、中断重试、重新处理）时，后端会清空本轮结果
// 并从 idx=0 重新写入。这些阶段一出现就作废本地旧段与游标，避免新旧两轮混排。
function isNewRoundStage(stage){
  return stage==="继续处理" || stage==="重试中" ||
    (typeof stage==="string" &&
      (stage.startsWith("重新处理中") || stage.endsWith("继续处理")));
}
function roundStageKey(stage){
  return typeof stage==="string"&&stage.startsWith("重新处理中")?"重新处理中":(stage||"");
}
// 这些状态都已停下；再次回到 processing 只能是另一个标签页开了新一轮。
// downloading/pending/processing 是同一轮内的正常推进，不能据此清空。
const ROUND_RESET_STATUSES = new Set(["done","failed","interrupted","awaiting_confirm","paused"]);
function restartRoundFromRemote(){
  const id=current;
  const round=++roundSeq;
  roundPending=!!id;
  stopIdlePoll();
  lastIdx=-1;
  resumeWaitId=null;
  // 新轮次与本地重新处理一致：旧总结、计时和实体都属于上一轮，不能留到新轮次。
  summary=null; summaryPhase="none"; summaryError=""; stopSummaryWatch();
  hideSummaryElapsed(); setSummaryButtonLabel();
  if(data){
    data.segments=[]; data.ocr=[]; data.visual=[]; data.speakers=[]; data.llm_entities=[];
  }
  resetViewState();   // 旧搜索结果同样属于上一轮，不能留到新轮次
  speakerFilter=null; lastActiveIdx=null;
  render();
  $("#sumBody").innerHTML='<div class="empty">新一轮处理中…</div>';
  $("#sumModel").textContent='';
  $("#sumState").textContent='';
  closeStream(); streamOn=false;
  if(id) restoreRoundTimeline(id,round);
}
// 新轮次结果用完整时间线恢复，不再依赖 /events?since=0 的 segments_since 1000 条上限。
// 拉取期间实时流保持关闭；恢复后从时间线末尾续流，期间产生的段由 since 补发，不会二次重连。
async function restoreRoundTimeline(id,round){
  let timeline=null;
  try{ timeline=await api(`/api/videos/${id}/timeline`); }catch(e){}
  if(round!==roundSeq||current!==id||!data||!data.video||data.video.id!==id) return;
  if(timeline){
    data.segments=timeline.segments||[];
    data.ocr=timeline.ocr||[];
    data.visual=timeline.visual||[];
    data.speakers=timeline.speakers||[];
    data.llm_entities=timeline.llm_entities||[];
    lastIdx=data.segments.length
      ? Math.max(...data.segments.map(s=>s.idx!=null?s.idx:0)) : -1;
    render();   // 完整时间线立即落到窗格，不等补发
  }
  roundPending=false;
  if(current!==id) return;
  streamOn=true; openStream(id,lastIdx+1,lastSeq);
}
// 只在阶段/状态真正切换时开新轮次：重连快照/事件回放会重复同一阶段，不能反复清空。
function noteStreamStage(stage,status){
  if(!data||!data.video)return false;
  const prevStage=data.video.stage||"";
  const prevStatus=data.video.status||"";
  if(stage!==undefined&&stage!==null)data.video.stage=stage;
  // 时间线恢复期间同一新轮次的快照/阶段回放只更新阶段，不再触发第二次清空与重连。
  if(roundPending&&status==="processing")return false;
  const sameRound=roundStageKey(stage)===roundStageKey(prevStage) &&
    (status===undefined||status===prevStatus);
  const statusRestart=status==="processing"&&ROUND_RESET_STATUSES.has(prevStatus);
  if(!statusRestart&&(!isNewRoundStage(stage)||sameRound))return false;
  restartRoundFromRemote();
  return true;
}
function acceptStreamEvent(m){
  // 服务重启后 snapshot 的 stream_id 会变化，旧 seq 游标必须清零，
  // 否则新进程从低序号重新累计的事件会被当成迟到事件全部吞掉。
  if(m.type==="snapshot"&&m.stream_id!==undefined&&m.stream_id!==null){
    const streamId=String(m.stream_id);
    if(lastStreamId!==null&&lastStreamId!==streamId) lastSeq=0;
    lastStreamId=streamId;
  }
  if(m.seq===null||m.seq===undefined) return true;
  const seq=Number(m.seq);
  if(!Number.isFinite(seq)) return true;
  // 快照是本次连接的服务端当前状态：服务端在 after>current_seq 时会从 0 补发，
  // 快照序号可能低于本地旧游标，必须回退到快照序号，否则补发的新事件会被吞。
  if(m.type==="snapshot"){ lastSeq=seq; return true; }
  if(seq<=lastSeq) return !STREAM_STATE_EVENTS.has(m.type);
  lastSeq=seq;
  return true;
}
function setLive(state){
  const b=$("#liveBadge"); if(!b)return;
  b.hidden=(state==="off");
  b.dataset.state=state;
  b.textContent=state==="retry"?"重连中":state==="live"?"实时":"";
}
function closeStream(){
  if(es){ es.close(); es=null; }
  if(reconnectTimer){ clearTimeout(reconnectTimer); reconnectTimer=null; }
  setLive("off");
}
function updateProgress(pct){
  const bar=document.querySelector(`.job[data-id="${current}"] .bar i`);
  if(bar) bar.style.width=Math.min(100,Math.max(0,pct))+'%';
}
function appendSegmentRow(seg, idx){
  if(speakerFilter!==null&&String(seg.speaker)!==String(speakerFilter))return;
  const p=$("#pane");
  const empty=p.querySelector('.empty'); if(empty) p.removeChild(empty);
  const row=document.createElement('div');
  row.className='row live-in'; row.dataset.t=seg.start; row.dataset.i=idx;
  row.innerHTML=`<div class="ts">${fmt(seg.start)}</div><div class="txt">${seg.speaker!==null&&seg.speaker!==undefined?`<span class="spk">${esc(speakerLabel(seg.speaker))}</span>`:''}${esc(seg.text)}</div>`;
  row.onclick=()=>seek(seg.start);
  const before=[...p.querySelectorAll('.row')].find(el=>+el.dataset.i>idx);
  const buffers=p.querySelectorAll('.pane-buffer'), bottom=buffers[buffers.length-1];
  if(before) p.insertBefore(row,before);
  else if(bottom) p.insertBefore(row,bottom);
  else p.appendChild(row);
  syncPaneBuffers();
}
function onSegment(m){
  if(m.progress!=null) updateProgress(m.progress);   // 重复段也不能阻断进度条刷新
  if(!data) return;
  // idx=0 一定是新一轮的第一段（重新处理/重试/让出后从头继续）：旧段与游标全部作废。
  // 即使跨标签页的阶段事件没收到，也不会把旧段和新段混在一起。
  if(m.idx===0 && lastIdx>=0){
    data.segments=[]; lastIdx=-1; resumeWaitId=null; render();
  }else if(resumeWaitId===current){
    // 原地继续：idx>lastIdx 视为新一轮正常推进；旧段/重复事件继续等待，不误判
    if(m.idx>lastIdx){ resumeWaitId=null; }
    else { return; }
  }
  if(m.idx<=lastIdx) return;
  const seg=Object.assign({},m.segment,{idx:m.idx});
  if(!data.segments.some(s=>s.idx===m.idx)){
    const pos=data.segments.findIndex(s=>s.idx>m.idx);
    if(pos<0) data.segments.push(seg); else data.segments.splice(pos,0,seg);
  }
  lastIdx=Math.max(lastIdx,m.idx);
  // 搜索态 pane 归所属视图的搜索结果所有：只更新数据，不写计数、不插行
  if(!searchActive)updateCounts();
  if(tab==='asr'&&!searchActive) appendSegmentRow(seg,m.idx);
}
function onReady(id){
  if(current!==id)return;
  const p=$("#player");
  // 步骤3：SSE 补发可能重放 ready；若播放器已指向本任务则不再重载，避免视频回到 0 秒
  const want=`/api/videos/${id}/stream`;
  if(p.src && p.src.indexOf(want)>=0 && p.readyState>0){ showPlayerPh(null); return; }
  p.src=want; p.load(); showPlayerPh(null);   // ready=视频文件已就绪，撤掉占位层
  consumePendingSeek(id);
}
// 说话人到达时就地补标签：不重建 pane，保留滚动位置与当前行高亮
function syncPaneSpeakers(){
  if(!data||searchActive||tab!=='asr')return;
  $("#pane").querySelectorAll(".row").forEach(el=>{
    const idx=Number(el.dataset.i);
    const seg=data.segments.find(s=>s.idx===idx);
    const txt=el.querySelector(".txt"); if(!seg||!txt)return;
    let spk=txt.querySelector(".spk");
    if(seg.speaker===null||seg.speaker===undefined){ if(spk)spk.remove(); return; }
    if(!spk){ spk=document.createElement("span"); spk.className="spk"; txt.insertBefore(spk,txt.firstChild||null); }
    spk.textContent=speakerLabel(seg.speaker);
  });
}
function onSpeakers(m){
  if(!data)return;
  (m.speakers||[]).forEach((sp,i)=>{
    const s=data.segments.find(x=>x.idx===i);if(s)s.speaker=sp;
  });
  if(m.speaker_defs)data.speakers=m.speaker_defs;
  renderSpeakerTabs();syncPaneSpeakers();
  if(!searchActive)updateCounts();
}
async function onExtras(){
  const id=current; if(!id)return;
  try{
    const d=await api(`/api/videos/${id}/timeline`);
    if(current!==id||!data||data.video.id!==id)return;
    data.ocr=d.ocr; data.visual=d.visual||[]; render();
  }catch(e){}
}
function onSnapshot(m){
  if(current!==m.id)return;
  // 另一个标签页触发的新轮次会以快照阶段到达，同样要立即作废旧段。
  noteStreamStage(m.stage,m.status);
  if(data&&data.video)Object.assign(data.video,{status:m.status,stage:m.stage,progress:m.progress,error:m.error});
  const stage=m.stage&&m.stage!==STATUS[m.status]?` · ${m.stage}`:"";
  $("#stageText").textContent=`${STATUS[m.status]||m.status}${stage}${m.error?` · ${m.error}`:""}`;
  updateProgress(m.progress||0);
  renderModuleStatus();
  if(m.status==='failed'||m.status==='interrupted'){closeStream();streamOn=false;}
  loadList();
  if(m.summary&&m.summary.status&&m.summary.status!=='none')
    onSummary({id:m.id,...m.summary});
}
function onStatus(m){
  // 其他标签页触发的继续/重试/重新处理：先按新轮次清空旧段和游标，再更新状态。
  noteStreamStage(m.stage,m.status);
  if(data&&data.video)data.video.status=m.status;
  renderModuleStatus();
  if(m.status==='failed'){ $("#stageText").textContent='失败 · '+(m.error||'未知错误');
    closeStream(); streamOn=false;   // 终态不再重连，避免无意义的重试循环
    loadList(); }
  else if(m.status==='interrupted'){
    $("#stageText").textContent='已中断 · 可点击继续处理';
    closeStream(); streamOn=false;   // 终态改由低频探活感知其他标签页的新轮次
    loadList();
  }
  else if(m.status==='paused'){ $("#stageText").textContent='已暂停 · 点击任务行的继续按钮恢复'; loadList(); }
  else if(isNewRoundStage(m.stage)){
    $("#stageText").textContent=
      m.stage==='继续处理'?'继续处理中…':
      m.stage.startsWith('重新处理中')?'重新处理中…':m.stage+'…';
    loadList();
  }
}
function setSummaryElapsed(start){
  const el=$("#sumElapsed"); if(!el)return;
  const st=start instanceof Date?start:(_parseTs(String(start||""))||new Date());
  el.dataset.start=st.toISOString();
  el.hidden=false; el.className="chip-elapsed live";
  el.textContent=`⏱ ${fmtElapsed(Date.now()-st)}`;
}
function hideSummaryElapsed(){
  const el=$("#sumElapsed"); if(!el)return;
  el.hidden=true; el.className="chip-elapsed"; el.textContent=""; delete el.dataset.start;
}
function setSummaryTotal(s){
  const el=$("#sumElapsed"); if(!el)return;
  const total=Number(s&&s.scoring&&s.scoring.total_ms);
  if(Number.isFinite(total)&&total>=0){
    el.hidden=false; el.className="chip-elapsed";
    el.textContent=`总结耗时 ${(total/1000).toFixed(1)}s`;
    delete el.dataset.start;
  }else hideSummaryElapsed();
}
function summaryStart(){
  const finished=_parseTs(data&&data.video&&data.video.finished_at);
  const age=finished?Date.now()-finished.getTime():Infinity;
  // 自动总结紧跟任务完成；超过 10 分钟的旧完成时间不拿来冒充本轮总结起点
  return age>=0&&age<600000?finished:new Date();
}
function showSummaryPending(opts={}){
  summaryPhase="running"; summaryError="";
  if(!opts.manual) $("#stageText").textContent='生成总结中';
  $("#sumModel").textContent='生成中…';
  $("#sumBody").innerHTML=opts.manual
    ? '<div class="empty">大模型正在分析，请稍候…<br>（通常 10–40 秒）</div>'
    : '<div class="empty">视频分析完成，AI 正在生成总结…<br>（通常 10–40 秒，完成后自动显示）</div>';
  setSummaryElapsed(opts.since||summaryStart());
}
function showSummarySkipped(msg){
  summaryPhase="skipped"; summaryError="";
  hideSummaryElapsed();
  $("#sumModel").textContent='生成中…';
  $("#sumBody").innerHTML=`<div class="empty">${esc(msg||"自动总结已跳过：已有总结正在生成，完成后会自动显示，无需重复点击")}</div>`;
}
// step34 P2：错误文案拆分——主消息友好显示，技术详情折叠，不让英文 JSON 糊满界面
function errDetail(msg){
  const m=String(msg||'');
  const i=m.indexOf('｜详情：');
  return i<0 ? {main:m||'未知错误', detail:''}
             : {main:m.slice(0,i), detail:m.slice(i+4)};
}
function errHtml(msg){
  const {main,detail}=errDetail(msg);
  return `<div>${esc(main)}</div>`+(detail?`<details class="err-detail"><summary>查看详情</summary><pre>${esc(detail)}</pre></details>`:'');
}
function showSummaryError(msg){
  summaryPhase="failed"; summaryError=String(msg||"未知错误");
  hideSummaryElapsed();
  $("#sumModel").textContent='生成失败';
  $("#sumBody").innerHTML=`<div class="empty">${errHtml(msg)}<br>可点击右上角按钮重试</div>`;
  setSummaryButtonLabel();
}
function stopSummaryWatch(){
  if(summaryTimer){clearInterval(summaryTimer);summaryTimer=null;}
  summaryWatch++;   // 使在途轮询响应失效，切任务后不会再写回旧总结
}
function watchSummary(id){
  stopSummaryWatch();
  const watch=summaryWatch;   // 轮询代次：切任务/新总结后旧响应直接丢弃
  let tries=0;
  summaryTimer=setInterval(async()=>{
    if(watch!==summaryWatch||current!==id||++tries>60){
      if(watch===summaryWatch) stopSummaryWatch();
      return;
    }
    try{
      const s=await api(`/api/videos/${id}/summary`);
      if(watch!==summaryWatch||current!==id) return;
      if(s.status==='done'&&s.overview){ summary=s; summaryPhase="done";
        summaryError=s.error||""; renderSummary();
        if(data){ data.llm_entities=s.entities||[]; updateCounts();
          if(tab==='ent'&&!searchActive) renderPane(); }
        stopSummaryWatch();closeStream();streamOn=false; }
      else if(s.status==='failed'){ showSummaryError(s.error);
        stopSummaryWatch();closeStream();streamOn=false; }
    }catch(e){}
  },3000);
}
function onSummary(m){
  if(current!==m.id)return;
  if(m.status==='running'){ showSummaryPending({since:m.started_at||summaryStart()}); watchSummary(m.id); return; }
  stopSummaryWatch();
  if(m.status==='failed'){ showSummaryError(m.error); }
  else if(m.status==='done'){ loadSummary(); }
  else if(m.status==='skipped'){ showSummarySkipped(); watchSummary(m.id); }
  closeStream(); streamOn=false;
  syncIdlePoll();   // 总结结束后终态任务继续低频探活，等待其他标签页新轮次
}
async function onDone(id){
  if(current!==id)return;
  // 不关闭流：自动总结由后台线程完成，稍后会推送 summary 终态
  try{ const d=await api(`/api/videos/${id}/timeline`); if(d.video.id===current){data=d;render();} }catch(e){}
  if(current!==id) return;   // 拉取期间已切走：不得改写当前任务的总结区
  showSummaryPending(); watchSummary(id); loadList();
}
function onDeleted(id){
  if(current!==id)return;
  clearDeletedTaskView('任务已删除');
  loadList();
}
function onOcrStatus(m){
  if(current!==m.id||!data)return;
  data.video.ocr_status=m.status;
  data.video.ocr_error=m.error||"";
  // 真实帧进度：事件带才落库；缺字段时清掉旧值，避免沿用上一轮或虚构 0/0
  ["frames_total","frames_done","frames_reused"].forEach(key=>{
    const raw=key==="frames_reused"&&m.frames_reused==null?m.reused:m[key];
    const n=Number(raw);
    if(raw!=null&&raw!==""&&Number.isFinite(n)) data.video[key]=n;
    else delete data.video[key];
  });
  renderModuleStatus();
  if(tab==='ocr'&&!searchActive) renderPane();
}
// ocr_progress 只带帧数，不改变状态：沿用当前 ocr_status
function onOcrProgress(m){
  if(!data)return;
  onOcrStatus(Object.assign({},m,{status:(data.video&&data.video.ocr_status)||"running"}));
}
function onVisionStatus(m){
  if(current!==m.id||!data)return;
  data.video.vision_status=m.status;
  data.video.vision_error=m.error||"";
  renderModuleStatus();
  if(tab==='ocr'&&!searchActive)renderPane();
}
function openStream(id, since, after){
  closeStream();
  // 带上上次的进程级 stream_id：服务重启后即使 after 看似有效，服务端也能识别
  // 旧进程游标并从 0 补发 ready/extras 等一次性事件。
  const streamId=lastStreamId?`&stream_id=${encodeURIComponent(lastStreamId)}`:"";
  const source=new EventSource(`/api/videos/${id}/events?since=${since}&after=${after}${streamId}`);
  es=source;
  setLive("live");
  es.onmessage=evt=>{
    // 任务已切换/旧连接残留：事件仍按发生时判断归属，绝不写进当前任务
    if(es!==source || !streamOn || current!==id) return;
    let m; try{m=JSON.parse(evt.data)}catch(e){return}
    if(!acceptStreamEvent(m)) return;
    switch(m.type){
      case 'snapshot': onSnapshot(m); break;
      case 'segment': onSegment(m); break;
      case 'ready': onReady(id); break;
      case 'stage': noteStreamStage(m.stage);
                    $("#stageText").textContent=m.stage||'处理中';
                    if(m.progress!=null) updateProgress(m.progress); break;
      case 'speakers': onSpeakers(m); break;
      case 'extras': onExtras(); break;
      case 'ocr': loadList(); break;
      case 'ocr_status':onOcrStatus(m); break;
      case 'ocr_progress':onOcrProgress(m); break;
      case 'vision_status':onVisionStatus(m); break;
      case 'status': onStatus(m); break;
      case 'summary': onSummary(m); break;
      case 'done': onDone(id); break;
      case 'cover': loadList(); break;
      case 'deleted': onDeleted(id); break;
    }
  };
  // 主动重建而非用浏览器自动重连：必须把最新 since/after 带上，否则会重复推送
  es.onerror=()=>{
    if(es!==source) return;          // 旧连接/已被新流替换：不得触发重连
    es.close(); es=null;
    if(streamOn && current===id){ setLive("retry"); }
    if(streamOn && current===id && !reconnectTimer){
      reconnectTimer=setTimeout(()=>{
        reconnectTimer=null;
        if(streamOn && current===id) openStream(id, Math.max(0,lastIdx+1), lastSeq);
      }, 1500);
    }
  };
}

/* ---- AI 总结 ---- */
const scoreCls=n=>n>=85?'high':(n>=70?'mid':'low');
const scoreHtml=n=>`<span class="score ${scoreCls(n)}" title="重要度 ${n}/100">${n}</span>`;
const SUMMARY_LABEL_IDLE="生成总结", SUMMARY_LABEL_REDO="重新生成总结";
function setSummaryButtonLabel(){
  const label=$("#sumRefreshLabel");
  if(label) label.textContent=(summary&&summary.overview)?SUMMARY_LABEL_REDO:SUMMARY_LABEL_IDLE;
}
async function loadSummary(pending=false){
  const id=current; if(!id)return;
  const seq=++summarySeq;   // 总结代次：晚到的旧总结不得覆盖当前任务
  if(!pending) $("#sumBody").innerHTML='<div class="empty">加载总结…</div>';
  try{
    const s=await api(`/api/videos/${id}/summary`);
    if(seq!==summarySeq||current!==id) return;
    if(s.status==="done"&&s.overview){
      summary=s; summaryPhase="done"; summaryError=s.error||""; renderSummary();
      // 同步中间「实体」tab 的数据源，保证两处实体分类一致
      if(data){ data.llm_entities=s.entities||[]; updateCounts();
        if(tab==='ent'&&!searchActive) renderPane(); }
    }
    else if(s.status==="running"){ showSummaryPending({since:s.started_at||summaryStart()}); watchSummary(id); }
    else if(s.status==="skipped"){ showSummarySkipped(); watchSummary(id); }
    else if(pending) showSummaryPending();
    else if(s.status==="failed"){ summaryPhase="failed";
      summaryError=s.error||'未知错误'; showSummaryError(s.error||'未知错误'); }
    else { summaryPhase="none"; hideSummaryElapsed();
      $("#sumBody").innerHTML='<div class="empty">尚未生成总结<br>点击右上角「生成总结」由大模型总结</div>'; }
  }catch(e){
    if(seq!==summarySeq||current!==id) return;
    summaryPhase="none"; hideSummaryElapsed();
    $("#sumBody").innerHTML='<div class="empty">总结加载失败</div>';
  }
  setSummaryButtonLabel();
}
function renderSummary(){
  if(!summary)return;
  const s=summary;
  summaryPhase="done";
  summaryError=s.error||"";
  setSummaryTotal(s);
  $("#sumModel").textContent=(s.model||"大模型")+" · AI 生成";
  let html='<div class="sum-body">';
  // 第1批-2：上次生成失败但保留了旧总结时，给出提示（不阻断查看旧结果）
  if(s.error && s.overview) html+=`<div class="sum-note" style="color:var(--warn)">上次生成失败：${errHtml(s.error)}（下方为之前成功的结果）</div>`;
  if(s.overview) html+=`<div class="sum-sec"><h4>全文概要</h4><div class="sum-overview">${esc(s.overview)}</div></div>`;
  if(s.highlights?.length) html+=`<div class="sum-sec"><h4>要点速览</h4>${s.highlights.map(h=>{
    const o=typeof h==='string'?{text:h,t:0,score:0}:h;
    return `<div class="sum-item" data-t="${o.t||0}"><div class="body"><span class="t">${fmt(o.t||0)}</span>${esc(o.text||'')}</div>${scoreHtml(o.score||0)}</div>`;
  }).join("")}</div>`;
  if(s.chapters?.length) html+=`<div class="sum-sec"><h4>章节速览</h4>${s.chapters.map(c=>
    `<div class="sum-chapter" data-t="${c.t||0}"><b><span class="t" style="color:var(--accent-ink)">${fmt(c.t||0)}</span> ${esc(c.title||'')}</b>${scoreHtml(c.score||0)}<p>${esc(c.summary||'')}</p></div>`).join("")}</div>`;
  if(s.entities?.length){
    html+='<div class="sum-sec"><h4>关键实体</h4>';
    html+='<div class="ent-legend" aria-hidden="true"><svg class="ent-ico ent-ext"><use href="#i-external"/></svg> 链接/搜索 · <svg class="ent-ico"><use href="#i-search"/></svg> 搜索 · <svg class="ent-ico ent-seek"><use href="#i-seek"/></svg> 播放</div>';
    for(const type of ENTITY_TYPES){
      const arr=s.entities.filter(e=>e.type===type); if(!arr.length)continue;
      html+=`<div style="font-size:var(--fs-aux);color:var(--text-3);margin:var(--s2) 0 var(--s1)">${label(type)} · ${arr.length}</div>`;
      html+=arr.map(e=>entityChip(e,'')).join("");
    }
    html+='</div>';
  }
  if(s.takeaways?.length) html+=`<div class="sum-sec"><h4>结论与行动项</h4>${s.takeaways.map(t=>
    `<div class="takeaway">${esc(t)}</div>`).join("")}</div>`;
  const sourceLinks=(s.sources||[]).filter(src=>safeUrl(src.url));
  if(sourceLinks.length) html+=`<div class="sum-sec"><h4>联网参考来源</h4>${sourceLinks.map(src=>
    `<a class="src-link" href="${esc(safeUrl(src.url))}" target="_blank" rel="noopener noreferrer">↗ ${esc(src.title||src.url)}</a>`).join("")}</div>`;
  const sc=s.scoring||{};
  html+=`<div class="sum-note">重要度 0–100（实体≥${sc.min_entity||50}、要点≥${sc.min_highlight||45}）：≥85 核心 · 70–84 重点 · 50–69 提及；未通过原文验证的结果已隐藏。</div>`;
  if(Number.isFinite(sc.total_ms)) html+=`<div class="sum-note">总结耗时 ${(sc.total_ms/1000).toFixed(1)}s · 检索 ${(sc.search_ms/1000).toFixed(1)}s · 分段 ${(sc.map_ms/1000).toFixed(1)}s · 汇总 ${(sc.reduce_ms/1000).toFixed(1)}s</div>`;
  if(sc.layered) html+=`<div class="sum-note">已对全部 ${sc.segments_total||0} 段做分层总结（覆盖开头/中间/结尾）${sc.degraded?'；部分分段分析失败，已自动降级为均匀采样':'；耗时与调用次数高于短视频'}。</div>`;
  html+='</div>';
  $("#sumBody").innerHTML=html;
  $("#sumBody").querySelectorAll("[data-t]").forEach(el=>{
    el.onclick=()=>seek(+el.dataset.t);
  });
  setSummaryButtonLabel();
}
const refreshBtn=$("#sumRefresh"), refreshHTML=refreshBtn.innerHTML;
refreshBtn.onclick=async()=>{
  const id=current; if(!id)return;
  const seq=++summarySeq;   // 手动重新生成同样受代次保护
  refreshBtn.disabled=true; refreshBtn.innerHTML='生成中…';
  showSummaryPending({manual:true, since:new Date()});
  try{ const s=await api(`/api/videos/${id}/summarize?force=1`,{method:"POST"});
    if(seq!==summarySeq||current!==id) return;
    summary=s; renderSummary();
    // 手动生成成功后同步中间「实体」面板（与 loadSummary/watchSummary 同一契约）
    if(data){ data.llm_entities=s.entities||[]; updateCounts();
      if(tab==='ent'&&!searchActive) renderPane(); } }
  catch(e){
    if(seq!==summarySeq||current!==id) return;
    // step34 P4：409=正在生成中（正常并发保护），不当成失败吓唬用户
    if(e.status===409 || /正在生成中/.test(e.message||'')){
      showSummarySkipped('总结正在生成中，请稍候…完成后会自动显示，无需重复点击');
      watchSummary(id);
    }else{
      showSummaryError(e.message);
    }
  }
  finally{ refreshBtn.disabled=false; refreshBtn.innerHTML=refreshHTML; setSummaryButtonLabel(); }
};

function centerActiveSubtitle(){
  const pane=$("#pane"), on=pane.querySelector(".row.on");
  if(!on)return;
  syncPaneBuffers();   // 视口变化后先按实际 clientHeight 校正缓冲
  const rowRect=on.getBoundingClientRect(), paneRect=pane.getBoundingClientRect();
  const top=pane.scrollTop+rowRect.top-paneRect.top+rowRect.height/2-pane.clientHeight/2;
  followScroll=true;
  pane.scrollTo({top,behavior:"auto"});
  requestAnimationFrame(()=>{followScroll=false;});
}
if(typeof window!=="undefined"&&window.addEventListener)window.addEventListener("resize",syncPaneBuffers);
$("#player").addEventListener("seeking",()=>{followSuppressedUntil=Number.POSITIVE_INFINITY;});
$("#player").addEventListener("seeked",()=>{followSuppressedUntil=performance.now()+1000;});
$("#player").addEventListener("timeupdate",()=>{
  const player=$("#player");
  if(tab!=="asr"||!data||searchActive)return;
  const t=player.currentTime; let activeIdx=null;
  data.segments.forEach((s,i)=>{if(s.start<=t&&t<=s.end+0.3)activeIdx=s.idx??i;});
  document.querySelectorAll("#pane .row").forEach(el=>
    el.classList.toggle("on",Number(el.dataset.i)===activeIdx));
  if(player.paused||player.seeking||!followEnabled||
     performance.now()<followSuppressedUntil||activeIdx===lastActiveIdx)return;
  lastActiveIdx=activeIdx;
  centerActiveSubtitle();
});
$("#pane").addEventListener("scroll",()=>{
  if(viewState[tab]) viewState[tab].scrollTop=$("#pane").scrollTop||0;
  if(followScroll)return;
  if(tab!=="asr"||searchActive){ $("#followCurrent").hidden=true; return; }
  followEnabled=false; $("#followCurrent").hidden=false;
});
$("#followCurrent").onclick=()=>{
  followEnabled=true; $("#followCurrent").hidden=true; lastActiveIdx=null;
  centerActiveSubtitle();
};
function switchTab(el){
  savePaneScroll();                       // 离开前保存本视图滚动位置
  clearTimeout(searchTimer);              // 取消上一视图尚未触发的防抖搜索
  document.querySelectorAll(".tab").forEach(t=>{t.classList.toggle("on",t===el);t.setAttribute("aria-selected",t===el);t.tabIndex=t===el?0:-1;});
  tab=el.dataset.tab; lastActiveIdx=null;
  const pane=$("#pane"); if(pane) pane.setAttribute("aria-labelledby","tab-"+tab);
  const view=viewState[tab]||viewState.asr;
  searchActive=!!view.active;             // 每个视图保留自己的搜索态
  const input=$("#search");
  input.value=view.query||"";
  updateSearchPlaceholder();
  $("#followCurrent").hidden=true;        // 「回到当前」只属于转写，切面板绝不残留
  renderSpeakerTabs();
  renderPane();
  if(!searchActive) updateCounts();
}
$("#tabs").addEventListener("click",e=>{if(e.target.classList.contains("tab"))switchTab(e.target);});
$("#tabs").addEventListener("keydown",e=>{
  if(!e.target.classList.contains("tab"))return;
  const tabs=[...document.querySelectorAll(".tab")];
  const currentTab=tabs.indexOf(e.target);
  if(e.key==="ArrowLeft"||e.key==="ArrowRight"){
    e.preventDefault();
    const next=tabs[(currentTab+(e.key==="ArrowRight"?1:-1)+tabs.length)%tabs.length];
    switchTab(next); next.focus();
  }else if(e.key==="Enter"||e.key===" "){e.preventDefault();switchTab(e.target);}
});
/* ---- 步骤7b：转写/画面文字/实体搜索，各自隔离 ---- */
async function doSearch(){
  const key=tab;
  const view=viewState[key]||viewState.asr;
  const q=$("#search").value.trim();
  view.query=q;
  if(!q){                                  // 清空只恢复当前视图，不影响其他视图
    view.seq++;                            // 使在途搜索响应失效
    view.active=false; view.items=[]; view.error=""; view.scrollTop=0;
    if(tab===key){ searchActive=false; renderSpeakerTabs(); renderPane(); updateCounts(); }
    return;
  }
  const seq=++view.seq;
  try{
    const src=(key==='asr'||key==='ocr'||key==='ent')?key:'asr';
    const url=`/api/search?q=${encodeURIComponent(q)}&src=${src}`+(current?`&vid=${encodeURIComponent(current)}`:'');
    const d=await api(url);
    if(seq!==view.seq) return;              // 该视图已有更新的搜索
    view.active=true; view.items=d.items||[]; view.error=""; view.scrollTop=0;
    if(tab===key){ searchActive=true; renderSpeakerTabs(); renderPane(); }
  }catch(e){
    if(seq!==view.seq) return;
    view.active=true; view.items=[]; view.error=e.message; view.scrollTop=0;
    if(tab===key){ searchActive=true; renderSpeakerTabs(); renderPane(); }
  }
}
$("#search").addEventListener("input",()=>{
  if(viewState[tab]) viewState[tab].query=$("#search").value.trim();
  clearTimeout(searchTimer);
  searchTimer=setTimeout(doSearch,300);   // 防抖
});
$("#search").addEventListener("keydown",e=>{
  if(isImeEnter(e))return;
  if(e.key!=="Enter")return;
  e.preventDefault();
  clearTimeout(searchTimer);
  doSearch();
});

$("#taskPreset").innerHTML=Object.entries(TASK_PRESETS).map(
  ([key,preset])=>`<option value="${key}">${preset.title}</option>`).join("");
$("#taskPreset").value="asr";
syncTaskOptionInputs(TASK_PRESETS.asr.options);
$("#taskPreset").addEventListener("change",()=>applyTaskPreset($("#taskPreset").value));
["#taskAsr","#taskOcr","#taskVision","#taskDiarization"].forEach(selector=>{
  $(selector).addEventListener("change",()=>{
    if(!$("#taskAsr").checked)$("#taskDiarization").checked=false;
    const value=taskOptionsFromInputs();
    $("#taskPreset").value=presetForOptions(value);
    updateTaskOptionSummary();
  });
});
updateTaskOptionSummary();

$("#go").onclick=async()=>{
  const url=$("#url").value.trim(); if(!url)return;
  $("#go").disabled=true;
  try{ const r=await api("/api/videos",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({url})});
    $("#url").value=""; await loadList(); await select(r.id);
    // step34 P5：重复提交时后端返回 message，明确告知用户是复用而非失败
    if(r.reused && r.message) toast(r.message,'ok'); }
  catch(e){ toast("创建失败："+e.message,'warn'); }
  finally{ $("#go").disabled=false; }
};
$("#url").addEventListener("keydown",e=>{if(isImeEnter(e))return;if(e.key==="Enter")$("#go").click();});
/* 分享文案粘贴即解析：自动改成规范链接，标题/标签写入输入框提示，导入无需二次编辑 */
let previewSeq=0;
const previewCache=new Map();
function applyPreview(m,raw,rewrite){
  if($("#url").value.trim()!==raw)return;
  if(rewrite&&m.source&&m.source!==raw)$("#url").value=m.source;
  const tags=m.tags?.length?' · #'+m.tags.slice(0,2).join(' #'):'';
  $("#url").placeholder=m.title?`已识别：${m.title.slice(0,56)}${tags}`:'粘贴视频链接（B站 / 抖音 / YouTube），或本地文件路径';
  $("#url").title=m.title?`标题：${m.title}\n标签：${(m.tags||[]).join('、')||'无'}`:'';
}
async function previewLink(rewrite=true){
  const raw=$("#url").value.trim(); const seq=++previewSeq;
  if(!raw)return;
  // 本地文件路径：不做联网解析（也避免把 D:\... 误判为无效链接）
  if(/^[A-Za-z]:[\\/]/.test(raw)||raw.startsWith('/')||raw.startsWith('file:'))return;
  // step34 P7：明显不是链接/分享文案的纯文本，直接给提示，不叫后端（后端 parse 会原文回显导致误报"已识别"）
  const looksLikeLink=/https?:\/\/|\bwww\.|b23\.tv|youtu\.be|\.com\/|\.cn\//i.test(raw);
  if(!looksLikeLink){
    $("#url").placeholder='未识别为视频链接，请粘贴B站/抖音/YouTube 链接或本地文件路径';
    return;
  }
  // 粘贴与失焦会各触发一次；同一原始输入只请求一次 `/api/parse`。
  if(previewCache.has(raw)){
    if(seq===previewSeq) applyPreview(previewCache.get(raw),raw,rewrite);
    return;
  }
  try{
    const m=await api("/api/parse",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({url:raw})});
    if(seq!==previewSeq||$("#url").value.trim()!==raw)return;
    previewCache.set(raw,m);
    if(previewCache.size>20) previewCache.delete(previewCache.keys().next().value);
    applyPreview(m,raw,rewrite);
  }catch(e){
    // step34 P7：解析失败给温和提示，不静默。不覆盖已输入内容，用户可直接点导入由后端兜底报错。
    if(seq===previewSeq && $("#url").value.trim()===raw)
      $("#url").placeholder='未识别为视频链接，可仍点「导入」尝试，或改填本地文件路径';
  }
}
$("#url").addEventListener("paste",()=>setTimeout(()=>previewLink(true),80));
$("#url").addEventListener("change",()=>previewLink(false));
$("#continueBtn").onclick=async()=>{
  const id=current; if(!id)return;
  const wasInterrupted=!!(data&&data.video&&data.video.status==='interrupted');
  try{
    await api(`/api/videos/${id}/continue`,{method:"POST"});
  }catch(e){
    // 400/409：状态已变或已在处理中——温和提示并刷新列表，恢复按钮与任务状态
    toast('继续处理失败：'+e.message,'warn');
    await loadList();
    return;
  }
  if(current!==id) return;   // 请求期间已切走：不得改动当前任务
  // 本机从头重新处理（旧结果已备份、主表清空）：游标必须清零并重连 SSE。
  // 先记下本轮对应的阶段并预置 processing，避免服务端快照/阶段回放把刚清空的轮次再当成新轮次。
  roundSeq++; roundPending=false; stopIdlePoll();   // 作废可能在途的跨标签页时间线恢复
  if(data&&data.video){
    data.video.status='processing';
    data.video.stage=wasInterrupted?'重试中':'已确认，继续处理';
  }
  lastIdx=-1; lastSeq=0; resumeWaitId=null;
  resetViewState();
  speakerFilter=null; lastActiveIdx=null; followEnabled=true; followSuppressedUntil=0;
  summary=null; summaryPhase="none"; summaryError=""; stopSummaryWatch();
  hideSummaryElapsed(); setSummaryButtonLabel();
  if(data){ data.segments=[]; data.ocr=[]; data.visual=[]; data.speakers=[]; data.llm_entities=[]; }
  $("#followCurrent").hidden=true;
  render();   // 清空旧段落/OCR/视觉/说话人/实体，避免新段与旧行交错
  $("#sumBody").innerHTML='<div class="empty">继续处理中…</div>';
  $("#sumModel").textContent='';
  closeStream(); streamOn=false;
  openStream(id,0,0); streamOn=true;
  $("#banner").classList.remove("show");
  $("#stageText").textContent='继续处理中…';
  $("#sumState").textContent='继续处理中…';
  loadList();
};
$("#taskSearch").addEventListener("input",()=>{
  clearTimeout(taskFilterTimer);
  taskFilterTimer=setTimeout(()=>{taskQuery=$("#taskSearch").value.trim().toLowerCase();loadList();},200);
});
$("#taskSearch").addEventListener("keydown",e=>{
  if(isImeEnter(e))return;
  if(e.key!=="Enter")return;
  e.preventDefault();
  clearTimeout(taskFilterTimer);
  taskQuery=$("#taskSearch").value.trim().toLowerCase();
  loadList();
});
$("#platformFilter").addEventListener("change",e=>{taskPlatform=e.target.value;loadList();});
$("#statusFilter").addEventListener("change",e=>{taskStatus=e.target.value;loadList();});
loadList(); loadSettings();
