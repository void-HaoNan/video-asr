const $ = s => document.querySelector(s);
// 轻量提示条：短暂显示一条消息，不打断操作（P1 磁盘清理失败 / P5 重复提交复用）
let toastTimer = null;
function toast(msg, kind){
  let el = $("#toast");
  if(!el){ el=document.createElement("div"); el.id="toast"; el.className="toast"; document.body.appendChild(el); }
  el.textContent = msg;
  el.className = "toast show" + (kind ? " "+kind : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(()=>{ el.className = "toast"; }, 3200);
}
let current = null, data = null, tab = "asr", timer = null, summary = null;
// 请求代次：切换任务/重新发起后，晚到的旧响应一律丢弃，避免 A 的数据写进 B
let selectSeq = 0, summarySeq = 0;
// 实时流状态：es=EventSource, lastIdx=已收最大段号, lastSeq=已收最大事件号
let es = null, lastIdx = -1, lastSeq = 0, reconnectTimer = null, streamOn = false;
// resume 后待判定的任务 id：首个真正新段决定「原地继续」还是「让出后从头重跑」
let resumeWaitId = null;
// 步骤7b：搜索模式——激活时 pane 显示搜索结果，实时渲染跳过覆盖
let searchActive = false;
let lastActiveIdx = null, followEnabled = true, followSuppressedUntil = 0, followScroll = false;
let listSeq = 0;
let summaryTimer = null, summaryWatch = 0;   // 自动总结兜底轮询（SSE 断线时仍能自动呈现）
const STATUS = {pending:"排队", downloading:"下载中", processing:"处理中", awaiting_confirm:"待确认",
                paused:"已暂停", interrupted:"已中断", done:"完成", failed:"失败"};
const ACTIVE = ["pending","downloading","processing"];
const fmt = t => { t = Math.max(0,t|0); const h=(t/3600)|0,m=((t%3600)/60)|0,s=t%60;
  return h?`${h}:${String(m).padStart(2,'0')}:${String(s).padStart(2,'0')}`:`${String(m).padStart(2,'0')}:${String(s).padStart(2,'0')}`; };
// 处理时长：started_at/finished_at 由后端在状态流转时写入；进行中的用每秒本地计时
const _parseTs = s => s ? new Date(String(s).replace(" ","T")) : null;
const fmtElapsed = ms => { const t=Math.max(0,(ms/1000)|0);
  return t>=3600?`${(t/3600)|0}小时${((t%3600)/60)|0}分`:t>=60?`${(t/60)|0}分${t%60}秒`:`${t}秒`; };
const STAGE_LABELS = {download:"下载",extract_audio:"抽音频",asr:"转写",diarize:"分离",ocr:"OCR",finalize:"整理"};
function stageTimingSummary(v, all=false){
  const timings=v.stage_timings||{};
  const order=all?Object.keys(STAGE_LABELS):["asr","diarize","ocr"];
  return order.filter(k=>Number.isFinite(Number(timings[k]))&&Number(timings[k])>=0)
    .map(k=>`${STAGE_LABELS[k]} ${(Number(timings[k])/1000).toFixed(1)}s`).join(" · ");
}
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
// URL 白名单：只允许 http/https（及相对路径），拦截 javascript:/data:/vbscript: 等伪协议
const safeUrl = u => { const s=String(u||'').trim(); return /^(https?:\/\/|\/|#)/i.test(s)?s:''; };
// 步骤：统一实体分类体系——全站只认以下五类（与 LLM schema 对齐），一处定义处处使用
const ENTITY_TYPES = ["person","company","ai","tool","term"];
const ENTITY_LABELS = {person:"人物",company:"公司",ai:"AI",tool:"工具",term:"术语",
                       link:"链接",method:"方法"};  // link/method 仅旧规则数据兼容
const label = t => ENTITY_LABELS[t] || t;
// 公共实体 chip 渲染：中间面板与右侧「关键实体」共用，保证分类/字段/样式完全一致
function entityChip(e, cls){
  const type=ENTITY_TYPES.includes(e.type)?e.type:'term';
  const title=esc(e.context||'')+(e.evidence?'｜原文：'+esc(e.evidence):'');
  return `<span class="ent-chip ent-${type} ${cls||''}" data-t="${e.t||0}" title="${title}">`+
         `<span class="k">${label(type)}</span>${esc(e.name||e.value||'')}`+
         `<span class="escore">${e.score||''}</span></span>`;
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

/* ---- 主题 ---- */
function applyTheme(){
  const t=localStorage.getItem("theme")||"light", a=localStorage.getItem("accent")||"blue";
  document.documentElement.dataset.theme=t; document.documentElement.dataset.accent=a;
  document.querySelectorAll(".swatch").forEach(b=>b.setAttribute("aria-pressed",b.dataset.a===a));
}
document.querySelectorAll(".swatch").forEach(b=>b.onclick=()=>{localStorage.setItem("accent",b.dataset.a);applyTheme();});
$("#darkToggle").onclick=()=>{const t=document.documentElement.dataset.theme==="dark"?"light":"dark";localStorage.setItem("theme",t);applyTheme();};
applyTheme();

/* ---- 可拖拽分栏 ---- */
(function initSplit(){
  const root=document.documentElement;
  const savedL=localStorage.getItem("wLeft"), savedR=localStorage.getItem("wRight");
  if(savedL) root.style.setProperty("--w-left",savedL+"px");
  if(savedR) root.style.setProperty("--w-right",savedR+"px");
  function bind(el,which,min,max,invert){
    const prop=which==="left"?"--w-left":"--w-right";
    const storage=which==="left"?"wLeft":"wRight";
    let pointerId=null;
    el.tabIndex=0; el.setAttribute("aria-valuemin",min); el.setAttribute("aria-valuemax",max);
    function current(){return parseFloat(getComputedStyle(root).getPropertyValue(prop))||min;}
    function persist(){localStorage.setItem(storage,Math.round(current()));}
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
  const saved=localStorage.getItem("hVideo");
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
  function persist(){localStorage.setItem("hVideo",Math.round(current()));}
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
function setSettingsOpen(open,restoreFocus=true){
  const panel=$("#settings"), trigger=$("#settingsBtn");
  panel.classList.toggle("show",open);
  trigger.setAttribute("aria-expanded",String(open));
  if(open) $("#setProvider").focus();
  else if(restoreFocus) trigger.focus();
}
$("#settingsBtn").onclick=()=>setSettingsOpen(!$("#settings").classList.contains("show"));
$("#settingsClose").onclick=()=>setSettingsOpen(false);
document.addEventListener("click",e=>{
  const panel=$("#settings");
  if(panel.classList.contains("show") && !panel.contains(e.target) && !e.target.closest("#settingsBtn"))
    setSettingsOpen(false,false);
});
document.addEventListener("keydown",e=>{
  if(e.key!=="Escape")return;
  const openTip=document.querySelector(".hint-icon.tip-open, .hint-icon:hover, .hint-icon:focus");
  if(openTip){openTip.classList.remove("tip-open");openTip.classList.add("tip-dismissed");openTip.blur();return;}
  if($("#settings").classList.contains("show")) setSettingsOpen(false);
});
document.querySelectorAll(".hint-icon").forEach(button=>{
  button.addEventListener("mouseenter",()=>button.classList.remove("tip-dismissed"));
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
  return {provider:$("#setProvider").value,model:$("#setModel").value.trim(),
    api_base:$("#setBase").value.trim()};
}
function asrDraft(){
  const values={asr_backend:$("#setAsrBackend").value,
    asr_doubao_boosting_id:$("#setAsrBoosting").value.trim(),
    asr_doubao_correct_id:$("#setAsrCorrect").value.trim()};
  const key=$("#setAsrKey").value.trim(); if(key)values.asr_doubao_key=key;
  return values;
}
async function loadSettings(){
  try{
    const s=await api("/api/settings");
    $("#setProvider").value=s.provider||"deepseek";
    $("#setModel").value=s.model||""; $("#setBase").value=s.api_base||"";
    $("#setWeb").checked=!!s.web_search;
    $("#setOcr").checked=s.ocr_enabled!==false;
    $("#setDiarization").checked=!!s.diarization_enabled;
    $("#keyHint").dataset.tip = s.api_key ? ("当前密钥："+s.api_key) : "未配置密钥，总结将失败";
    // ASR 配置（step44：无云开关/回退开关，引擎选择 + Key + 进阶词表）
    $("#setAsrBackend").value=s.asr_backend||"local";
    $("#setAsrBoosting").value=s.asr_doubao_boosting_id||"";
    $("#setAsrCorrect").value=s.asr_doubao_correct_id||"";
    $("#asrKeyHint").dataset.tip = s.asr_doubao_key ? ("当前密钥："+s.asr_doubao_key) : "未配置豆包密钥，云 ASR 不可用";
    updateAsrCloudBox();
  }catch(e){}
}
// step44：选中本地引擎时折叠豆包配置为次要展示，视觉上强调「引擎二选一」
function updateAsrCloudBox(){
  const box=$("#asrCloudBox"); if(!box) return;
  box.classList.toggle("muted", $("#setAsrBackend").value!=="doubao");
}
$("#setAsrBackend").addEventListener("change", updateAsrCloudBox);
$("#setSave").onclick=async()=>{
  const values={...summaryDraft(),...asrDraft(),
    web_search:$("#setWeb").checked,ocr_enabled:$("#setOcr").checked,
    diarization_enabled:$("#setDiarization").checked};
  const k=$("#setKey").value.trim(); if(k) values.api_key=k;
  const ak=$("#setAsrKey").value.trim(); if(ak) values.asr_doubao_key=ak;
  try{ await api("/api/settings",{method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify({values})});
    $("#setMsg").textContent="✓ 已保存，影响下次新建的任务；当前任务可在任务行点「重识」应用";
    $("#setKey").value=""; $("#setAsrKey").value=""; loadSettings(); }
  catch(e){ $("#setMsg").textContent="保存失败："+e.message; }
};
$("#setAsrKeyClear").onclick=async()=>{
  try{ await api("/api/settings",{method:"PUT",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({values:{asr_doubao_key:"__CLEAR__"}})});
    $("#setAsrKey").value=""; $("#setMsg").textContent="✓ 已清除豆包密钥"; loadSettings(); }
  catch(e){ $("#setMsg").textContent="清除失败："+e.message; }
};
$("#setAsrTest").onclick=async()=>{
  $("#asrTestMsg").textContent="测试中…";
  try{ const r=await api("/api/settings/test-asr",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({values:asrDraft()})});
    $("#asrTestMsg").textContent = r.ok ? ("✓ "+r.message) : ("✗ "+r.error); }
  catch(e){ $("#asrTestMsg").textContent="✗ "+e.message; }
};
$("#setKeyClear").onclick=async()=>{
  try{ await api("/api/settings",{method:"PUT",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({values:{api_key:"__CLEAR__"}})});
    $("#setKey").value=""; $("#setMsg").textContent="✓ 已清除，改用环境变量"; loadSettings(); }
  catch(e){ $("#setMsg").textContent="清除失败："+e.message; }
};
$("#setTest").onclick=async()=>{
  $("#sumTestMsg").textContent="测试中…";
  try{ const r=await api("/api/settings/test",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({values:summaryDraft()})});
    $("#sumTestMsg").textContent = r.ok ? ("✓ 连接成功："+r.model+" → "+r.reply) : ("✗ "+r.error); }
  catch(e){ $("#sumTestMsg").textContent="✗ "+e.message; }
};

/* ---- 任务操作：暂停/继续、OCR 开关、删除 ---- */
async function jobAction(act,id){
  const job=$(`.job[data-id="${id}"]`);
  const name=job?job.querySelector('.t').textContent:id;
  try{
    if(act==='pause'){
      const paused=job&&job.dataset.status==='paused';
      await api(`/api/videos/${id}/${paused?'resume':'pause'}`,{method:'POST'});
      if(current===id){
        $("#stageText").textContent=paused?'继续处理':'已暂停 · 等待当前检查点';
        if(paused){
          resumeWaitId=id;   // 等首个新段判断原地继续/从头重跑，不得在 resume 时盲目清空
          if(!streamOn){ streamOn=true; openStream(id,lastIdx+1,lastSeq); }
        }
      }
    }else if(act==='ocr'){
      const on=job&&job.querySelector('[data-act="ocr"]').getAttribute('aria-pressed')==='true';
      await api(`/api/videos/${id}/ocr`,{method:'POST',headers:{"Content-Type":"application/json"},
        body:JSON.stringify({enabled:!on})});
    }else if(act==='reprocess'){
      const choice=prompt('重新识别该视频（旧结果会保留，失败自动恢复）：\n输入 local=本地 / doubao=豆包云 / 留空=当前全局设置','doubao');
      if(choice===null) return;
      const backend=(choice||'').trim().toLowerCase();
      if(backend && !['local','doubao'].includes(backend)){ alert('只能输入 local 或 doubao'); return; }
      const r=await api(`/api/videos/${id}/reprocess`,{method:'POST',headers:{"Content-Type":"application/json"},
        body:JSON.stringify({backend:backend||null})});
      if(current===id){
        // 重跑后 idx 从 0 开始：必须清零守卫并重连 SSE，否则新段落被 lastIdx 吞掉
        lastIdx=-1; lastSeq=0; resumeWaitId=null;
        if(data){ data.segments=[]; data.ocr=[]; data.llm_entities=[]; }
        render();   // 清空旧段落/OCR/实体，避免新段与旧行交错
        $("#sumBody").innerHTML='<div class="empty">重新识别中…</div>';
        $("#sumModel").textContent='';
        closeStream(); streamOn=false;
        openStream(id,0,0); streamOn=true;
        $("#stageText").textContent='重新识别中 · '+(r.backend||'当前设置');
        $("#sumState").textContent='重新识别中…';
      }
    }else if(act==='del'){
      if(!confirm(`确定删除任务「${name}」及其全部转写、画面文字与总结结果？此操作不可撤销。`)) return;
      const btn=job&&job.querySelector('[data-act="del"]'); if(btn) btn.disabled=true;
      const delResult = await api(`/api/videos/${id}`,{method:'DELETE'});
      // 任务已删成功；仅当磁盘产物清理失败时提示（P1：不能因磁盘失败就报整体失败）
      if(delResult && delResult.disk_error) toast('任务已删除，但磁盘文件清理失败，可手动删除 work/'+id+' 目录','warn');
      if(current===id){ closeStream(); streamOn=false; current=null; data=null;
        $("#player").removeAttribute('src'); $("#stageText").textContent='任务已删除';
        $("#pane").innerHTML='<div class="empty">任务已删除</div>';
        $("#sumBody").innerHTML='<div class="empty">任务已删除</div>';
        $("#videoTags").hidden=true; }
    }
    await loadList();
  }catch(e){ alert('操作失败：'+e.message); await loadList(); }
}

/* ---- 列表 ---- */
let taskPlatform="all", taskStatus="all", taskQuery="", taskFilterTimer=null;
function syncTaskFilters(items){
  const select=$("#platformFilter");
  const platforms=[...new Set(items.map(v=>v.platform).filter(Boolean))].sort();
  if(taskPlatform!=="all"&&!platforms.includes(taskPlatform))taskPlatform="all";
  const options=["all",...platforms];
  select.innerHTML=options.map(p=>`<option value="${esc(p)}">${p==="all"?"全部平台":esc(p)}</option>`).join("");
  select.value=taskPlatform;
}
async function loadList(){
  const seq=++listSeq;
  const d=await api("/api/videos");
  if(seq!==listSeq)return;
  syncTaskFilters(d.items);
  const total=d.items.length;
  d.items=d.items.filter(v=>(taskPlatform==="all"||v.platform===taskPlatform)&&
    (taskStatus==="all"||(taskStatus==="active"?ACTIVE.includes(v.status):v.status===taskStatus))&&
    (!taskQuery||(v.title||v.source||"").toLowerCase().includes(taskQuery)));
  const box=$("#list");
  $("#taskCount").textContent=d.items.length===total?`${total} 条`:`${d.items.length}/${total} 条`;
  if(!d.items.length){ box.innerHTML='<div class="empty">暂无任务</div>'; return; }
  const existing=[...box.querySelectorAll(".job")];
  const canPatch=existing.length===d.items.length&&d.items.every((v,i)=>{
    const el=existing[i];
    return el&&el.dataset.id===v.id&&el.dataset.status===v.status&&
      el.querySelector('[data-act="ocr"]')?.getAttribute('aria-pressed')===String(v.ocr_enabled!==0);
  });
  if(canPatch){
    d.items.forEach((v,i)=>{
      const el=existing[i];
      const chip=el.querySelector('.chip-elapsed');
      if(chip)chip.outerHTML=elapsedChip(v);
      const bar=el.querySelector('.bar i'); if(bar)bar.style.width=`${v.progress||0}%`;
    });
  }else box.innerHTML=d.items.map(v=>{
    const canPause=ACTIVE.includes(v.status), isPaused=v.status==='paused';
    const ocrOn=v.ocr_enabled!==0;   // NULL（旧任务）按全局默认视为开
    const canReprocess=['done','failed','interrupted','awaiting_confirm'].includes(v.status);
    const actions=`
      <div class="job-acts">
        ${canReprocess?`<button class="job-act reprocess" data-act="reprocess" data-id="${v.id}"
          title="重新识别（可换引擎）" aria-label="重新识别">
          <svg class="ico"><use href="#i-refresh"/></svg></button>`:''}
        <button class="job-act ${isPaused?'paused':''}" data-act="pause" data-id="${v.id}"
          title="${isPaused?'继续任务':'暂停任务'}" aria-label="${isPaused?'继续任务':'暂停任务'}"
          ${canPause||isPaused?'':'disabled'}>
          <svg class="ico"><use href="#${isPaused?'i-play':'i-pause'}"/></svg></button>
        <button class="job-act ${ocrOn?'on':''}" data-act="ocr" data-id="${v.id}"
          title="画面文字识别（OCR）：${ocrOn?'已开启，点击关闭':'已关闭，点击开启'}"
          aria-label="OCR ${ocrOn?'已开启':'已关闭'}" aria-pressed="${ocrOn}">
          <svg class="ico"><use href="#${ocrOn?'i-eye':'i-eye-off'}"/></svg></button>
        <button class="job-act danger" data-act="del" data-id="${v.id}"
          title="删除任务及结果" aria-label="删除任务">
          <svg class="ico"><use href="#i-trash"/></svg></button>
      </div>`;
    return `<div class="job ${v.id===current?'active':''}" data-id="${v.id}" data-status="${v.status}" role="button" tabindex="0"
         aria-label="打开任务 ${esc(v.title||v.source)}">
      <div class="job-cover"><img src="/api/videos/${v.id}/cover" alt="" loading="lazy"
        onerror="this.style.display='none'" /></div>
      <div class="job-main">
        <div class="t" title="${esc(v.title||v.source)}">${esc(v.title||v.source)}</div>
        <div class="m"><span class="chip ${v.status}">${STATUS[v.status]||v.status}</span>
          <span>${v.platform||''}</span><span>${v.duration?fmt(v.duration):''}</span>${elapsedChip(v)}</div>
        ${v.status==='done'?'':`<div class="bar"><i style="width:${v.progress||0}%"></i></div>`}
        ${actions}
      </div>
    </div>`;
  }).join("");
  box.querySelectorAll(".job").forEach(el=>{
    el.onclick=()=>select(el.dataset.id);
    el.onkeydown=e=>{if(e.target!==el)return;if(e.key==="Enter"||e.key===" "){e.preventDefault();select(el.dataset.id);}};
  });
  // 操作按钮：阻止冒泡，避免触发行选中
  box.querySelectorAll(".job-act").forEach(btn=>{
    btn.onclick=e=>{e.stopPropagation(); jobAction(btn.dataset.act,btn.dataset.id);};
  });
  const v=d.items.find(x=>x.id===current);
  if(v){
    const stage=(v.stage&&v.stage!==STATUS[v.status])?` · ${v.stage}`:"";
    const elText=elapsedChip(v).replace(/<[^>]+>/g,"");
    const timing=stageTimingSummary(v);
    $("#stageText").textContent=`${STATUS[v.status]||v.status}${stage}${v.backend?' · '+v.backend:''}${elText?' · '+elText:""}${timing?' · '+timing:""}${v.error?` · ${v.error}`:""}`;
    $("#stageText").title=stageTimingSummary(v,true);
    const waiting=v.status==="awaiting_confirm", broken=v.status==="interrupted";
    $("#banner").classList.toggle("show",waiting||broken);
    $("#bannerText").textContent=waiting?`该视频时长 ${(v.duration/3600).toFixed(1)} 小时，超过 2 小时提醒线。`:broken?"上次处理因服务重启中断。":"";
    $("#bannerHint").textContent=waiting?"继续处理会显著增加耗时与显存占用。":broken?"将重新处理该视频；已生成的内容会先保留，失败时自动恢复。":"";
    $("#continueBtn").textContent=waiting?"继续处理":"重试";
  }
  const busy=d.items.some(x=>ACTIVE.includes(x.status));
  if(busy&&!timer) timer=setInterval(loadList,2000);
  if(!busy&&timer){clearInterval(timer);timer=null;}
}

// step34 P3：视频/封面未就绪时的占位控制
function showPlayerPh(text){
  const ph=$("#playerPh");
  if(!ph)return;
  if(text){ $("#playerPhText").textContent=text; ph.hidden=false; }
  else ph.hidden=true;
}
async function select(id){
  const seq=++selectSeq;   // 选择代次：晚到的旧 timeline 不得覆盖当前任务
  closeStream(); streamOn=false;
  stopSummaryWatch();
  searchActive=false; $("#search").value="";   // 切换任务退出搜索模式
  current=id; summary=null; lastActiveIdx=null; followEnabled=true; followSuppressedUntil=0;
  $("#followCurrent").hidden=true;
  $("#videoTags").hidden=true;
  // 先不盲目加载视频流：任务刚建好时还没有 video_path，加载会 404 黑屏（step34 P3）
  $("#player").removeAttribute("src"); $("#player").load();
  showPlayerPh("视频准备中…");
  const d=await api(`/api/videos/${id}/timeline`);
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
}

function render(){
  if(!data)return;
  const v=data.video;
  $("#sumState").textContent = `分段 ${data.segments.length} · 实体 ${(data.llm_entities||[]).length}`;
  const box=$("#videoTags");
  const tags=v.tags||[];
  box.hidden=!tags.length;
  box.innerHTML=tags.slice(0,6).map(t=>`<span class="chip">#${esc(t)}</span>`).join("");
  renderPane();
}

function bindRows(){ $("#pane").querySelectorAll(".row").forEach(el=>el.onclick=()=>seek(+el.dataset.t)); }
function renderPane(){
  if(searchActive) return;              // 搜索结果占用 pane，不被实时事件覆盖
  const p=$("#pane");
  if(tab==="asr"){
    p.innerHTML=data.segments.length?data.segments.map((s,i)=>
      `<div class="row" data-t="${s.start}" data-i="${s.idx!=null?s.idx:i}"><div class="ts">${fmt(s.start)}</div>
       <div class="txt">${s.speaker?`<span class="spk">S${s.speaker}</span>`:''}${esc(s.text)}</div></div>`).join("")
      :'<div class="empty">无转写内容（可能仍在处理中，或为纯音乐/静音）</div>';
  }else if(tab==="ocr"){
    const os=data.video.ocr_status||(data.ocr.length?"ok":"pending");
    const reason=data.video.ocr_error||"";
    if(os==="pending"||os==="running"){
      p.innerHTML='<div class="empty">正在识别画面文字…</div>';
    }else if(os==="skipped"){
      p.innerHTML='<div class="empty">画面识别已关闭或已跳过</div>';
    }else if(os==="failed"){
      p.innerHTML=`<div class="empty">画面识别失败${reason?`：${esc(reason)}`:""}</div>`;
    }else{
      const warning=os==="partial"?`<div class="empty">画面识别部分完成${reason?`：${esc(reason)}`:""}</div>`:"";
      const rows=data.ocr.map(b=>
        `<div class="row" data-t="${b.start}"><div class="ts">${fmt(b.start)}</div><div class="txt">${esc(b.text)}</div></div>`).join("");
      p.innerHTML=warning+(rows||'<div class="empty">未识别到画面文字</div>');
    }
  }else{
    // 统一数据源：与右侧「关键实体」同源（LLM 五类实体），分类/字段/样式完全一致
    const ents=data.llm_entities||[];
    if(ents.length){
      let html='';
      for(const type of ENTITY_TYPES){
        const arr=ents.filter(e=>e.type===type); if(!arr.length)continue;
        html+=`<div style="font-size:var(--fs-aux);color:var(--text-3);margin:var(--s3) 0 var(--s1)">${label(type)} · ${arr.length}</div>`;
        html+=arr.map(e=>entityChip(e,'')).join("");
      }
      p.innerHTML=html;
    }else{
      p.innerHTML='<div class="empty">尚未生成 AI 实体，请先在右侧生成总结</div>';
    }
    // chip 点击跳转时间点
    p.querySelectorAll(".ent-chip[data-t]").forEach(el=>el.onclick=()=>seek(+el.dataset.t));
    return;   // 实体用 chip 而非 .row，不走 bindRows
  }
  bindRows();
}

/* ---- 实时转写流（SSE） ---- */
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
  const p=$("#pane");
  const empty=p.querySelector('.empty'); if(empty) p.removeChild(empty);
  const row=document.createElement('div');
  row.className='row live-in'; row.dataset.t=seg.start; row.dataset.i=idx;
  row.innerHTML=`<div class="ts">${fmt(seg.start)}</div><div class="txt">${seg.speaker?`<span class="spk">S${seg.speaker}</span>`:''}${esc(seg.text)}</div>`;
  row.onclick=()=>seek(seg.start);
  const before=[...p.querySelectorAll('.row')].find(el=>+el.dataset.i>idx);
  if(before) p.insertBefore(row,before); else p.appendChild(row);
}
function onSegment(m){
  if(m.progress!=null) updateProgress(m.progress);   // 重复段也不能阻断进度条刷新
  if(!data) return;
  // resume 后首个真正新段：idx=0 且此前已有段 → 后端让出后从头重跑，清空旧段；
  // idx>lastIdx → 原地继续；旧段/重复事件继续等待，不误判
  if(resumeWaitId===current){
    if(m.idx===0 && lastIdx>=0){
      data.segments=[]; lastIdx=-1; resumeWaitId=null; render();
    }else if(m.idx>lastIdx){
      resumeWaitId=null;
    }else{
      return;
    }
  }
  if(m.idx<=lastIdx) return;
  const seg=Object.assign({},m.segment,{idx:m.idx});
  if(!data.segments.some(s=>s.idx===m.idx)){
    const pos=data.segments.findIndex(s=>s.idx>m.idx);
    if(pos<0) data.segments.push(seg); else data.segments.splice(pos,0,seg);
  }
  lastIdx=Math.max(lastIdx,m.idx);
  $("#sumState").textContent=`分段 ${data.segments.length} · 实体 ${(data.llm_entities||[]).length}`;
  if(tab==='asr') appendSegmentRow(seg,m.idx);
}
function onReady(id){
  if(current!==id)return;
  const p=$("#player");
  // 步骤3：SSE 补发可能重放 ready；若播放器已指向本任务则不再重载，避免视频回到 0 秒
  const want=`/api/videos/${id}/stream`;
  if(p.src && p.src.indexOf(want)>=0 && p.readyState>0){ showPlayerPh(null); return; }
  p.src=want; p.load(); showPlayerPh(null);   // ready=视频文件已就绪，撤掉占位层
}
function onSpeakers(m){
  if(!data)return;
  // 契约：数组下标 = 段落 idx。只改数据 + 就地更新标签，不做全量 innerHTML 重绘
  (m.speakers||[]).forEach((sp,i)=>{
    const s=data.segments.find(x=>x.idx===i);
    if(s){ s.speaker=sp; const row=document.querySelector(`#pane .row[data-i="${i}"] .spk`);
      if(row) row.textContent=sp?`S${sp}`:''; }
  });
  $("#sumState").textContent=`分段 ${data.segments.length} · 实体 ${(data.llm_entities||[]).length}`;
}
async function onExtras(){
  const id=current; if(!id)return;
  try{
    const d=await api(`/api/videos/${id}/timeline`);
    if(current!==id||!data||data.video.id!==id)return;
    data.ocr=d.ocr; render();
  }catch(e){}
}
function onStatus(m){
  if(m.status==='failed'){ $("#stageText").textContent='失败 · '+(m.error||'未知错误');
    closeStream(); streamOn=false;   // 终态不再重连，避免无意义的重试循环
    loadList(); }
  else if(m.status==='paused'){ $("#stageText").textContent='已暂停 · 点击任务行的继续按钮恢复'; loadList(); }
  else if(m.stage==='继续处理'){ $("#stageText").textContent='继续处理中…'; loadList(); }
}
function showSummaryPending(){
  $("#stageText").textContent='生成总结中';
  $("#sumModel").textContent='生成中…';
  $("#sumBody").innerHTML='<div class="empty">视频分析完成，AI 正在生成总结…<br>（通常 10–40 秒，完成后自动显示）</div>';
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
  $("#sumModel").textContent='生成失败';
  $("#sumBody").innerHTML=`<div class="empty">${errHtml(msg)}<br>可点击右上角「重新生成」重试</div>`;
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
      if(s.status==='done'&&s.overview){ summary=s; renderSummary();
        if(data){ data.llm_entities=s.entities||[];
          if(tab==='ent'&&!searchActive) renderPane(); }
        stopSummaryWatch();closeStream();streamOn=false; }
      else if(s.status==='failed'){ showSummaryError(s.error);
        stopSummaryWatch();closeStream();streamOn=false; }
    }catch(e){}
  },3000);
}
function onSummary(m){
  if(current!==m.id)return;
  if(m.status==='running'){ showSummaryPending(); watchSummary(m.id); return; }
  stopSummaryWatch();
  if(m.status==='failed'){ showSummaryError(m.error); }
  else if(m.status==='done'){ loadSummary(); }
  else if(m.status==='skipped'){ showSummaryPending(); watchSummary(m.id); }
  closeStream(); streamOn=false;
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
  closeStream(); streamOn=false; current=null; data=null;
  stopSummaryWatch();
  $("#videoTags").hidden=true;
  $("#stageText").textContent='任务已删除'; loadList();
}
function onOcrStatus(m){
  if(current!==m.id||!data)return;
  data.video.ocr_status=m.status;
  data.video.ocr_error=m.error||"";
  if(tab==='ocr'&&!searchActive) renderPane();
}
function openStream(id, since, after){
  closeStream();
  const source=new EventSource(`/api/videos/${id}/events?since=${since}&after=${after}`);
  es=source;
  setLive("live");
  es.onmessage=evt=>{
    // 任务已切换/旧连接残留：事件仍按发生时判断归属，绝不写进当前任务
    if(es!==source || !streamOn || current!==id) return;
    let m; try{m=JSON.parse(evt.data)}catch(e){return}
    if(m.seq!=null) lastSeq=Math.max(lastSeq,m.seq);
    switch(m.type){
      case 'segment': onSegment(m); break;
      case 'ready': onReady(id); break;
      case 'stage': $("#stageText").textContent=m.stage||'处理中';
                    if(m.progress!=null) updateProgress(m.progress); break;
      case 'speakers': onSpeakers(m); break;
      case 'extras': onExtras(); break;
      case 'ocr': loadList(); break;
      case 'ocr_status':onOcrStatus(m); break;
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
async function loadSummary(pending=false){
  const id=current; if(!id)return;
  const seq=++summarySeq;   // 总结代次：晚到的旧总结不得覆盖当前任务
  if(!pending) $("#sumBody").innerHTML='<div class="empty">加载总结…</div>';
  try{
    const s=await api(`/api/videos/${id}/summary`);
    if(seq!==summarySeq||current!==id) return;
    if(s.status==="done"&&s.overview){
      summary=s; renderSummary();
      // 同步中间「实体」tab 的数据源，保证两处实体分类一致
      if(data){ data.llm_entities=s.entities||[];
        $("#sumState").textContent=`分段 ${data.segments.length} · 实体 ${data.llm_entities.length}`;
        if(tab==='ent'&&!searchActive) renderPane(); }
    }
    else if(pending) showSummaryPending();
    else if(s.status==="failed") showSummaryError(s.error||'未知错误');   // 首次生成失败：显示真实原因
    else $("#sumBody").innerHTML='<div class="empty">尚未生成总结<br>点击右上角「生成」由大模型总结</div>';
  }catch(e){
    if(seq!==summarySeq||current!==id) return;
    $("#sumBody").innerHTML='<div class="empty">总结加载失败</div>';
  }
}
function renderSummary(){
  if(!summary)return;
  const s=summary;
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
    `<div class="sum-chapter" data-t="${c.t||0}"><b><span class="t" style="color:var(--accent)">${fmt(c.t||0)}</span> ${esc(c.title||'')}</b>${scoreHtml(c.score||0)}<p>${esc(c.summary||'')}</p></div>`).join("")}</div>`;
  if(s.entities?.length){
    html+='<div class="sum-sec"><h4>关键实体</h4>';
    for(const type of ENTITY_TYPES){
      const arr=s.entities.filter(e=>e.type===type); if(!arr.length)continue;
      html+=`<div style="font-size:var(--fs-aux);color:var(--text-3);margin:var(--s2) 0 var(--s1)">${label(type)} · ${arr.length}</div>`;
      html+=arr.map(e=>entityChip(e,'')).join("");
    }
    html+='</div>';
  }
  if(s.tools?.length) html+=`<div class="sum-sec"><h4>工具清单</h4>${s.tools.map(t=>
    `<span class="ent-chip ent-tool">${esc(typeof t==='string'?t:t.name||'')}</span>`).join("")}</div>`;
  if(s.takeaways?.length) html+=`<div class="sum-sec"><h4>结论与行动项</h4>${s.takeaways.map(t=>
    `<div class="takeaway">${esc(t)}</div>`).join("")}</div>`;
  if(s.sources?.length) html+=`<div class="sum-sec"><h4>联网参考来源</h4>${s.sources.map(src=>
    `<a class="src-link" href="${esc(safeUrl(src.url))}" target="_blank" rel="noopener">↗ ${esc(src.title||src.url)}</a>`).join("")}</div>`;
  const sc=s.scoring||{};
  html+=`<div class="sum-note">重要度 0–100（实体≥${sc.min_entity||50}、要点≥${sc.min_highlight||45}）：≥85 核心 · 70–84 重点 · 50–69 提及；未通过原文验证的结果已隐藏。</div>`;
  if(Number.isFinite(sc.total_ms)) html+=`<div class="sum-note">总结耗时 ${(sc.total_ms/1000).toFixed(1)}s · 检索 ${(sc.search_ms/1000).toFixed(1)}s · 分段 ${(sc.map_ms/1000).toFixed(1)}s · 汇总 ${(sc.reduce_ms/1000).toFixed(1)}s</div>`;
  if(sc.layered) html+=`<div class="sum-note">已对全部 ${sc.segments_total||0} 段做分层总结（覆盖开头/中间/结尾）${sc.degraded?'；部分分段分析失败，已自动降级为均匀采样':'；耗时与调用次数高于短视频'}。</div>`;
  html+='</div>';
  $("#sumBody").innerHTML=html;
  $("#sumBody").querySelectorAll("[data-t]").forEach(el=>el.onclick=()=>seek(+el.dataset.t));
}
const refreshBtn=$("#sumRefresh"), refreshHTML=refreshBtn.innerHTML;
refreshBtn.onclick=async()=>{
  const id=current; if(!id)return;
  const seq=++summarySeq;   // 手动重新生成同样受代次保护
  refreshBtn.disabled=true; refreshBtn.innerHTML='生成中…';
  $("#sumBody").innerHTML='<div class="empty">大模型正在分析，请稍候…<br>（通常 10–40 秒）</div>';
  try{ const s=await api(`/api/videos/${id}/summarize?force=1`,{method:"POST"});
    if(seq!==summarySeq||current!==id) return;
    summary=s; renderSummary();
    // 手动生成成功后同步中间「实体」面板（与 loadSummary/watchSummary 同一契约）
    if(data){ data.llm_entities=s.entities||[];
      $("#sumState").textContent=`分段 ${data.segments.length} · 实体 ${data.llm_entities.length}`;
      if(tab==='ent'&&!searchActive) renderPane(); } }
  catch(e){
    if(seq!==summarySeq||current!==id) return;
    // step34 P4：409=正在生成中（正常并发保护），不当成失败吓唬用户
    if(e.status===409 || /正在生成中/.test(e.message||'')){
      $("#sumBody").innerHTML='<div class="empty">总结正在生成中，请稍候…<br>完成后会自动显示，无需重复点击</div>';
      watchSummary(id);
    }else{
      $("#sumBody").innerHTML=`<div class="empty">${errHtml(e.message)}</div>`;
    }
  }
  finally{ refreshBtn.disabled=false; refreshBtn.innerHTML=refreshHTML; }
};

function centerActiveSubtitle(){
  const pane=$("#pane"), on=pane.querySelector(".row.on");
  if(!on)return;
  const rowRect=on.getBoundingClientRect(), paneRect=pane.getBoundingClientRect();
  const top=pane.scrollTop+rowRect.top-paneRect.top+rowRect.height/2-pane.clientHeight/2;
  followScroll=true;
  pane.scrollTo({top,behavior:"auto"});
  requestAnimationFrame(()=>{followScroll=false;});
}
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
  if(followScroll)return;
  followEnabled=false; $("#followCurrent").hidden=false;
});
$("#followCurrent").onclick=()=>{
  followEnabled=true; $("#followCurrent").hidden=true; lastActiveIdx=null;
  centerActiveSubtitle();
};
function switchTab(el){
  document.querySelectorAll(".tab").forEach(t=>{t.classList.toggle("on",t===el);t.setAttribute("aria-selected",t===el);t.tabIndex=t===el?0:-1;});
  tab=el.dataset.tab; lastActiveIdx=null;
  searchActive=false;                    // 切换标签退出搜索模式
  $("#search").value="";
  renderPane();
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
/* ---- 步骤7b：转写/画面文字搜索 ---- */
let searchTimer=null, searchSeq=0;
async function doSearch(){
  const q=$("#search").value.trim();
  if(!q){ searchActive=false; renderPane(); return; }   // 清空：恢复原内容
  const seq=++searchSeq;
  try{
    // 严格按当前 tab 隔离搜索范围：转写/画面文字/实体互不混入
    const src=(tab==='asr'||tab==='ocr'||tab==='ent')?tab:'asr';
    const url=`/api/search?q=${encodeURIComponent(q)}&src=${src}`+(current?`&vid=${encodeURIComponent(current)}`:'');
    const d=await api(url);
    if(seq!==searchSeq || $("#search").value.trim()!==q) return;  // 丢弃过期结果
    searchActive=true;
    const p=$("#pane");
    const items=d.items||[];
    const hq=esc(q);  // 高亮用转义后的词，避免注入
    const srcName={asr:'转写',ocr:'画面',ent:'实体'};
    p.innerHTML=items.length?items.map(it=>{
      const sname=srcName[it.src]||'结果';
      const txt=esc(it.text||'').replace(new RegExp(hq.replace(/[.*+?^${}()|[\]\\]/g,'\\$&'),'gi'),m=>`<mark>${m}</mark>`);
      return `<div class="row search-row" data-t="${it.start}" data-v="${esc(it.video_id)}" data-src="${esc(it.src)}">
        <div class="ts">${fmt(it.start)} <span class="chip">${sname}</span></div><div class="txt">${txt}</div></div>`;
    }).join(''):`<div class="empty">在「${srcName[src]}」中未找到“${hq}”</div>`;
    p.querySelectorAll(".search-row").forEach(el=>el.onclick=()=>{
      const vid=el.dataset.v, t=+el.dataset.t;
      if(vid && vid!==current){ select(vid); setTimeout(()=>seek(t),300); }
      else seek(t);
    });
    $("#sumState").textContent=`搜索“${q.slice(0,20)}” · ${items.length} 条结果`;
  }catch(e){
    if(seq===searchSeq){ searchActive=true; $("#pane").innerHTML=`<div class="empty">搜索失败：${esc(e.message)}</div>`; }
  }
}
$("#search").addEventListener("input",()=>{
  clearTimeout(searchTimer);
  searchTimer=setTimeout(doSearch,300);   // 防抖
});

$("#go").onclick=async()=>{
  const url=$("#url").value.trim(); if(!url)return;
  $("#go").disabled=true;
  try{ const r=await api("/api/videos",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({url})});
    $("#url").value=""; await loadList(); await select(r.id);
    // step34 P5：重复提交时后端返回 message，明确告知用户是复用而非失败
    if(r.reused && r.message) toast(r.message,'ok'); }
  catch(e){ alert("创建失败："+e.message); }
  finally{ $("#go").disabled=false; }
};
$("#url").addEventListener("keydown",e=>{if(e.key==="Enter")$("#go").click();});
/* 分享文案粘贴即解析：自动改成规范链接，标题/标签写入输入框提示，导入无需二次编辑 */
let previewSeq=0;
async function previewLink(){
  const raw=$("#url").value.trim(); const seq=++previewSeq;
  if(!raw)return;
  // 本地文件路径：不做联网解析（也避免把 D:\... 误判为无效链接）
  if(/^[A-Za-z]:[\\/]/.test(raw)||raw.startsWith('/')||raw.startsWith('file:'))return;
  // step34 P7：明显不是链接/分享文案的纯文本，直接给提示，不叫后端（后端 parse 会原文回显导致误报"已识别"）
  const looksLikeLink=/https?:\/\/|\bwww\.|b23\.tv|youtu\.be|\.com\/|\.cn\//i.test(raw);
  if(!looksLikeLink){
    $("#url").placeholder='未识别为视频链接，请粘贴抖音/B站/YouTube 链接或本地文件路径';
    return;
  }
  try{
    const m=await api("/api/parse",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({url:raw})});
    if(seq!==previewSeq||$("#url").value.trim()!==raw)return;
    if(m.source&&m.source!==raw)$("#url").value=m.source;
    const tags=m.tags?.length?' · #'+m.tags.slice(0,2).join(' #'):'';
    $("#url").placeholder=m.title?`已识别：${m.title.slice(0,56)}${tags}`:'粘贴视频链接（抖音 / B站 / YouTube），或本地文件路径';
    $("#url").title=m.title?`标题：${m.title}\n标签：${(m.tags||[]).join('、')||'无'}`:'';
  }catch(e){
    // step34 P7：解析失败给温和提示，不静默。不覆盖已输入内容，用户可直接点导入由后端兜底报错。
    if(seq===previewSeq && $("#url").value.trim()===raw)
      $("#url").placeholder='未识别为视频链接，可仍点「导入」尝试，或改填本地文件路径';
  }
}
$("#url").addEventListener("paste",()=>setTimeout(previewLink,80));
$("#url").addEventListener("change",previewLink);
$("#continueBtn").onclick=async()=>{
  const id=current; if(!id)return;
  try{
    await api(`/api/videos/${id}/continue`,{method:"POST"});
  }catch(e){
    // 400/409：状态已变或已在处理中——温和提示并刷新列表，恢复按钮与任务状态
    toast('继续处理失败：'+e.message,'warn');
    await loadList();
    return;
  }
  if(current!==id) return;   // 请求期间已切走：不得改动当前任务
  // 后台从头重跑（旧结果已备份、主表清空）：游标必须清零并重连 SSE
  lastIdx=-1; lastSeq=0; resumeWaitId=null;
  if(data){ data.segments=[]; data.ocr=[]; data.llm_entities=[]; }
  render();   // 清空旧段落/OCR/实体，避免新段与旧行交错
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
$("#platformFilter").addEventListener("change",e=>{taskPlatform=e.target.value;loadList();});
$("#statusFilter").addEventListener("change",e=>{taskStatus=e.target.value;loadList();});
loadList(); loadSettings();
