# -*- coding: utf-8 -*-
"""FastAPI 服务：任务接口 + 媒体流 + 单页面板"""
import asyncio
import json
import os
import queue
import re
import shutil
import sqlite3
import sys
import time
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel
from starlette.datastructures import Headers
from starlette.middleware.trustedhost import TrustedHostMiddleware

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (BASE, os.path.dirname(os.path.abspath(__file__))):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import control
import db
import events
import pipeline
import worker
import llm_summary
import metadata
import websearch
import asr_config

app = FastAPI(title="视频信息提取", docs_url="/api/docs")
WEB = os.path.join(BASE, "web")

# ------------------------------------------------------------------ 安全边界
# 服务只允许本机访问：Host 只认 127.0.0.1 / localhost（TrustedHostMiddleware 忽略端口比较）。
ALLOWED_HOSTS = ("127.0.0.1", "localhost")
LOCAL_HOSTS = set(ALLOWED_HOSTS)

# 本地导入与流媒体白名单：只接受明确视频/音频扩展名（大小写不敏感）。
VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv", ".ts", ".m2ts", ".mts",
    ".wmv", ".m4v", ".3gp", ".mpg", ".mpeg", ".vob", ".rmvb", ".rm",
}
AUDIO_EXTENSIONS = {
    ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma", ".amr",
    ".mka", ".ac3", ".wv",
}
MEDIA_EXTENSIONS = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS

# 设置值长度上限（字符串键与密钥）。
MAX_SETTING_STR_LEN = 512

# 需要布尔类型的设置键；其余非密钥字符串键在 PUT 时强制为 str。
BOOL_SETTING_KEYS = {"web_search", "ocr_enabled"}

# Origin / Sec-Fetch-Site 防护只作用于会改变状态的方法，GET/SSE 不受影响。
STATE_CHANGING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _is_local_host(hostname) -> bool:
    return (hostname or "").lower() in LOCAL_HOSTS


def _is_local_origin(origin: str) -> bool:
    """Origin 只能是本机 http(s) 来源（含任意端口）。"""
    if not origin:
        return False
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and _is_local_host(parts.hostname)


def _is_media_path(path) -> bool:
    try:
        return os.path.splitext(path)[1].lower() in MEDIA_EXTENSIONS
    except (TypeError, ValueError):
        return False


def _realpath(path):
    try:
        return os.path.realpath(os.path.abspath(path))
    except (OSError, ValueError):
        return None


def _within_dir(path, root) -> bool:
    """path 是否严格位于 root 目录内部（不含 root 自身）。跨盘/异常均返回 False。"""
    pr = _realpath(path)
    rr = _realpath(root)
    if not pr or not rr:
        return False
    try:
        return os.path.commonpath([pr, rr]) == rr and pr != rr
    except ValueError:
        return False


class LocalOriginMiddleware:
    """状态变更请求（POST/PUT/PATCH/DELETE）的跨站请求防护。

    - Origin 若存在，只能是本机 http(s) 来源；
    - Sec-Fetch-Site: cross-site 直接拒绝；
    - 无 Origin 的本机 CLI 请求保持可用。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") not in STATE_CHANGING_METHODS:
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        if (headers.get("sec-fetch-site") or "").lower() == "cross-site":
            await JSONResponse({"detail": "跨站请求被拒绝"}, status_code=403)(scope, receive, send)
            return
        origin = headers.get("origin")
        if origin and not _is_local_origin(origin):
            await JSONResponse({"detail": "跨站请求被拒绝"}, status_code=403)(scope, receive, send)
            return
        await self.app(scope, receive, send)


# 最外层先做 Host 校验，再进入 Origin 防护；GET/SSE 不经过 Origin 检查。
app.add_middleware(LocalOriginMiddleware)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS)


class CreateReq(BaseModel):
    url: str
    force: bool = False
    ocr_enabled: bool | None = None


class SettingsReq(BaseModel):
    values: dict


@app.on_event("startup")
def _startup():
    db.init()
    # 重启恢复：上次进程里正在跑的任务，队列已丢失，标为中断而不是永远"处理中"
    with db.conn() as c:
        c.execute(
            "UPDATE videos SET status='interrupted', stage='服务重启，任务中断', "
            "finished_at=?, error='进程已重启，请点击重试' WHERE status IN ('downloading','processing','pending')",
            (db.now(),)
        )
    worker.start()


@app.get("/")
def index():
    return FileResponse(os.path.join(WEB, "index.html"))


# 第4批：前端拆分后的静态资源（精确路由，避免 StaticFiles 挂载 "/" 抢 API 路由）
@app.get("/app.css")
def app_css():
    return FileResponse(os.path.join(WEB, "app.css"), media_type="text/css")


@app.get("/app.js")
def app_js():
    return FileResponse(os.path.join(WEB, "app.js"), media_type="application/javascript")


@app.get("/api/videos")
def list_videos():
    rows = db.list_videos(100)
    return {"items": rows, "queue": worker.pending()}


def _meta_for(raw: str, is_local: bool) -> dict:
    if is_local:
        return {"source": os.path.abspath(raw), "platform": "local",
                "title": os.path.splitext(os.path.basename(raw))[0], "author": "",
                "tags": [], "thumbnail_url": "", "duration": 0.0}
    return metadata.parse(raw)


@app.post("/api/parse")
def parse_link(req: CreateReq):
    """导入前预览：清洗分享文案，返回规范链接、标题、标签、封面。"""
    raw = (req.url or "").strip()
    if not raw:
        raise HTTPException(400, "请输入链接或分享文案")
    if os.path.isfile(raw):
        if not _is_media_path(raw):
            raise HTTPException(400, "本地导入仅支持明确的视频/音频文件")
        return _meta_for(raw, True)
    return _meta_for(raw, False)


@app.post("/api/videos")
def create(req: CreateReq):
    raw = (req.url or "").strip()
    is_local = os.path.isfile(raw)
    if is_local and not _is_media_path(raw):
        raise HTTPException(400, "本地导入仅支持明确的视频/音频文件")
    if not is_local and not (raw.startswith("http://") or raw.startswith("https://")
                             or re.search(r"https?://", raw)):
        raise HTTPException(400, "请输入 http/https 链接、分享文案，或已存在的本地文件路径")
    meta = _meta_for(raw, is_local)
    url = meta["source"]
    if not is_local and not url.startswith(("http://", "https://")):
        raise HTTPException(400, "未从分享文案中解析出有效链接")
    platform = meta.get("platform") or ("local" if is_local else metadata.detect_platform(url))
    # T1 去重：同一 source 已存在任务时，默认复用，不重复下载/转写/总结。
    # force=true 时复用同一 vid 重建（清空旧结果重新排队），避免产生重复 source 行。
    existing = db.find_by_source(url)
    reused = False
    if existing:
        if req.force:
            # 运行中/暂停中重建会清空在跑任务的结果，直接拒绝；重建内部还有一次条件更新
            if existing["status"] in db.BUSY_STATUSES:
                raise HTTPException(409, "该视频正在处理中，无法强制重建，请稍后再试")
            vid = db.rebuild_video(existing["id"], platform,
                                   workdir=os.path.join(BASE, "work", existing["id"]))
            if vid is None:
                raise HTTPException(409, "该视频状态已变化，请刷新后重试")
            events.clear(vid)           # 重建成功后清掉上一轮 SSE 缓冲，避免旧事件混入新轮次
        else:
            vid = existing["id"]
            reused = True
    else:
        vid = db.create_video(url, platform)
    # 复用已有任务：不再下载封面/覆盖元数据/重复入队，直接把用户带回该任务。
    if reused:
        v = db.get(vid)
        return {"id": vid, "platform": v.get("platform") or platform,
                "title": v.get("title") or "", "tags": meta.get("tags") or [],
                "reused": True, "status": v.get("status"),
                "message": "该视频已在任务列表中，已为你打开（不会重复下载与识别）"}
    workdir = os.path.join(BASE, "work", vid)
    cover = metadata.download_thumbnail(meta.get("thumbnail_url", ""), workdir)
    ocr = req.ocr_enabled if req.ocr_enabled is not None else db.get_setting("ocr_enabled", True)
    db.update(
        vid, title=(meta.get("title") or os.path.basename(url))[:120],
        platform=platform, thumbnail_url=meta.get("thumbnail_url", ""), cover_path=cover,
        tags=json.dumps(meta.get("tags") or [], ensure_ascii=False), author=meta.get("author", ""),
        force=1 if req.force else 0, ocr_enabled=1 if ocr else 0, stage="排队中",
    )
    worker.submit(vid)
    return {"id": vid, "platform": platform, "title": db.get(vid)["title"],
            "tags": meta.get("tags") or []}


def _prepare_staging(vid, previous_status, rollback=False):
    """入队前的 staging 准备：先回滚残留备份再重新备份，失败则把状态退回原值，任务仍可重试。"""
    try:
        if rollback and db.has_staging(vid):
            db.rollback_staging(vid)
        if not db.has_staging(vid):
            db.backup_results(vid)
    except Exception:
        db.update(vid, _force_status=True, status=previous_status, stage="重跑准备失败")
        raise


@app.post("/api/videos/{vid}/continue")
def proceed(vid: str):
    v = db.get(vid)
    if not v:
        raise HTTPException(404, "任务不存在")
    if v["status"] in db.RUNNABLE_STATUSES:
        raise HTTPException(409, "该任务正在处理中，请刷新后重试")
    if v["status"] not in ("interrupted", "awaiting_confirm"):
        raise HTTPException(400, f"当前状态为 {v['status']}，无需确认")
    target = {"status": "processing", "error": None}
    if v["status"] == "interrupted":
        # 第1批-1（H1）：重试前备份旧结果，二次失败时 worker 自动回滚，避免净数据损失
        target["stage"] = "重试中"
    else:
        # 超长视频确认继续：同样先备份（避免覆盖可能存在的旧结果）
        target.update(force=1, stage="已确认，继续处理")
    # 检查+切换是一条条件 UPDATE：并发重复点击只有第一个能命中并入队
    if not db.transition(vid, ("interrupted", "awaiting_confirm"), **target):
        raise HTTPException(409, "该任务已在处理中，请刷新后重试")
    _prepare_staging(vid, v["status"], rollback=True)
    # 新一轮开始前清空上一轮 SSE 缓冲（events.clear 不重置 seq，重连游标仍单调）
    events.clear(vid)
    worker.submit(vid)
    return {"ok": True}


class ReprocessReq(BaseModel):
    backend: str | None = None       # local / doubao；None=用当前全局设置


@app.post("/api/videos/{vid}/reprocess")
def reprocess(vid: str, req: ReprocessReq):
    """步骤5：对已有任务重新识别（scope=all）。

    - 允许状态：done / failed / interrupted / awaiting_confirm
    - 先整包备份旧结果，重跑成功才提交；失败/异常自动回滚，绝不丢旧数据
    - backend 只覆盖本任务，不污染全局设置
    - 复用已下载视频，避免为换引擎重复下载
    """
    v = db.get(vid)
    if not v:
        raise HTTPException(404, "任务不存在")
    if v["status"] in db.RUNNABLE_STATUSES:
        raise HTTPException(409, "该任务正在处理中，请刷新后重试")
    allowed = ("done", "failed", "interrupted", "awaiting_confirm")
    if v["status"] not in allowed:
        raise HTTPException(400, f"当前状态为 {v['status']}，无法重新识别")
    backend = (req.backend or "").strip().lower()
    if backend and backend not in ("local", "doubao"):
        raise HTTPException(400, "backend 只能是 local 或 doubao")
    # 检查+切换是一条条件 UPDATE：并发重复请求只有第一个能命中并入队
    if not db.transition(
            vid, allowed, status="processing",
            stage="重新识别中" + (f" · {backend}" if backend else ""),
            progress=10, error=None, force=1,
            asr_backend_override=backend or None, skip_download=1):
        raise HTTPException(409, "该任务已在处理中，请刷新后重试")
    # 若上次重跑中途服务重启，先回滚残留备份，恢复到完整旧结果再重新备份
    # 备份旧结果（含 summaries），清空主表；worker 会在终态提交/回滚
    _prepare_staging(vid, v["status"], rollback=True)
    # 新一轮开始前清空上一轮 SSE 缓冲（events.clear 不重置 seq，重连游标仍单调）
    events.clear(vid)
    events.publish(vid, {"type": "status", "status": "processing", "stage": "重新识别中"})
    worker.submit(vid)
    return {"ok": True, "id": vid, "backend": backend or "current"}


class ControlReq(BaseModel):
    enabled: bool | None = None


@app.post("/api/videos/{vid}/pause")
def pause(vid: str):
    v = db.get(vid)
    if not v:
        raise HTTPException(404, "任务不存在")
    if not worker.pause(vid):
        raise HTTPException(400, f"当前状态为 {v['status']}，无法暂停")
    return {"ok": True, "status": "paused"}


@app.post("/api/videos/{vid}/resume")
def resume(vid: str):
    v = db.get(vid)
    if not v:
        raise HTTPException(404, "任务不存在")
    if not worker.resume(vid):
        raise HTTPException(400, f"当前状态为 {v['status']}，无需继续")
    return {"ok": True, "status": db.get(vid)["status"]}


@app.post("/api/videos/{vid}/ocr")
def set_ocr(vid: str, req: ControlReq):
    v = db.get(vid)
    if not v:
        raise HTTPException(404, "任务不存在")
    if req.enabled is None:
        raise HTTPException(400, "缺少 enabled 参数")
    db.update(vid, ocr_enabled=1 if req.enabled else 0)
    events.publish(vid, {"type": "ocr", "enabled": bool(req.enabled)})
    return {"ok": True, "ocr_enabled": bool(req.enabled)}


def _safe_remove_workdir(vid):
    """删任务时清理磁盘产物（best-effort）。返回 (removed, error)。
    双重校验防误删：vid 必须是 12 位十六进制；目录必须位于项目 work/ 下。
    任何删除失败都只记原因返回，绝不抛出——磁盘清理失败不能阻断任务删除。
    """
    if not re.fullmatch(r"[0-9a-f]{12}", vid or ""):
        return False, "非法任务ID"
    work_root = os.path.realpath(os.path.join(BASE, "work"))
    target = os.path.realpath(os.path.join(work_root, vid))
    if os.path.commonpath([work_root, target]) != work_root or target == work_root:
        return False, "路径校验未通过"
    if not os.path.isdir(target):
        return False, ""
    try:
        shutil.rmtree(target)
        return True, ""
    except Exception as e:                       # 任何失败（权限/占用/安全软件/沙箱）都不阻断主流程
        return False, f"{type(e).__name__}: {str(e)[:200]}"


@app.delete("/api/videos/{vid}")
def remove(vid: str):
    v = db.get(vid)
    if not v:
        raise HTTPException(404, "任务不存在")
    # 先删数据库记录（用户可见的主流程，必达），再 best-effort 清磁盘
    # 避免磁盘删除失败导致任务删不掉（step34 P1）
    with db.conn() as c:
        c.execute("DELETE FROM videos WHERE id=?", (vid,))
        for t in db.TASK_TABLES:
            c.execute(f"DELETE FROM {t} WHERE video_id=?", (vid,))
    disk_removed, disk_error = _safe_remove_workdir(vid)
    events.publish(vid, {"type": "deleted"})
    events.forget(vid)
    control.forget(vid)
    return {"ok": True, "disk_removed": disk_removed, "disk_error": disk_error}


@app.get("/api/videos/{vid}/timeline")
def timeline(vid: str):
    v = db.get(vid)
    if not v:
        raise HTTPException(404, "任务不存在")
    data = db.get_timeline(vid)
    try:
        v["tags"] = json.loads(v.get("tags") or "[]")
    except Exception:
        v["tags"] = []
    v["stage_timings"] = db.parse_stage_timings(v.get("stage_timings"))
    data["video"] = v
    return data


def _sse(payload: dict, event_id=None) -> str:
    """单条 SSE 帧；data 用紧凑 JSON，避免中文转义膨胀。"""
    head = f"id: {event_id}\n" if event_id is not None else ""
    return (head + "data: " + json.dumps(payload, ensure_ascii=False,
                                         separators=(",", ":")) + "\n\n")


@app.get("/api/videos/{vid}/events")
async def video_events(vid: str, request: Request, since: int = 0, after: int = 0):
    """实时转写事件流。

    since: 客户端已有的最后一段 idx（断线补发用）
    after: 客户端已收到的最后一条事件 seq
    """
    if not db.get(vid):
        raise HTTPException(404, "任务不存在")

    async def gen():
        q = events.subscribe(vid)
        try:
            # 1) 先建订阅，再补历史 —— 补发窗口内产生的新事件会留在队列里
            for seg in db.segments_since(vid, since):
                payload = {
                    "type": "segment", "idx": seg["idx"], "resume": True,
                    "segment": {"start": seg["start"], "end": seg["end"],
                                "text": seg["text"], "speaker": seg.get("speaker")},
                }
                yield _sse(payload, f"seg-{seg['idx']}")

            for ev in events.recent(vid, after):
                yield _sse(ev, f"evt-{ev['seq']}")

            # 已完成的任务：总结是独立后台线程，补发一个终态，避免前端永远等待
            cur = db.get(vid)
            last = events.recent(vid, after)
            if cur and cur.get("status") == "done" and not any(
                    e.get("type") == "summary" for e in last):
                s = db.get_summary(vid) or {}
                if s.get("status") in ("done", "failed"):
                    yield _sse({"type": "summary", "id": vid, "status": s["status"],
                                "error": s.get("error", "")})
                    return

            # 2) 实时循环：done 后继续等自动总结的终态；超时自动释放连接
            deadline = time.time() + 300
            while time.time() < deadline:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.to_thread(q.get, True, 1.0)
                except queue.Empty:
                    yield ": ping\n\n"
                    continue
                eid = (f"seg-{item['idx']}" if item.get("type") == "segment"
                       else f"evt-{item.get('seq')}")
                yield _sse(item, eid)
                if (item.get("type") == "summary"
                        and item.get("status") in ("done", "failed", "skipped")):
                    break
        finally:
            events.unsubscribe(vid, q)

    return StreamingResponse(
        gen(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "Connection": "keep-alive",
                 "X-Accel-Buffering": "no"})


def _allowed_stream_path(vid, v, video_path):
    """校验 /stream 可读文件。

    只允许两类：work/<vid> 内产物，或 local 任务 source 指向的同一个已授权
    本地媒体 realpath。返回可安全返回的 realpath；不允许返回 None。
    """
    if not re.fullmatch(r"[0-9a-f]{12}", vid or ""):
        return None
    real = _realpath(video_path)
    if not real or not os.path.isfile(real):
        return None
    workdir = _realpath(os.path.join(BASE, "work", vid))
    if workdir and _within_dir(real, workdir):
        return real
    if v.get("platform") == "local":
        src_real = _realpath(v.get("source") or "")
        if src_real == real and _is_media_path(real):
            return real
    return None


def _cover_in_workdir(vid, rel_path) -> bool:
    """封面路径必须严格位于 work/<vid> 目录内。"""
    if not re.fullmatch(r"[0-9a-f]{12}", vid or "") or not rel_path:
        return False
    workdir = _realpath(os.path.join(BASE, "work", vid))
    full = _realpath(os.path.join(BASE, rel_path))
    return bool(workdir and _within_dir(full, workdir))


@app.get("/api/videos/{vid}/stream")
def stream(vid: str):
    v = db.get(vid)
    if not v:
        raise HTTPException(404, "任务不存在")
    path = _allowed_stream_path(vid, v, v.get("video_path") or "")
    if not path:
        raise HTTPException(404, "视频文件不存在")
    return FileResponse(path, media_type="video/mp4")


@app.get("/api/videos/{vid}/cover")
def cover(vid: str):
    """任务封面：优先本地缓存，其次按需抓取，最后返回平台占位图。

    缓存封面只允许来自 work/<vid> 目录，越界/非法路径直接 404，不泄露文件内容。
    """
    v = db.get(vid)
    if not v:
        raise HTTPException(404, "任务不存在")
    path = v.get("cover_path")
    if path:
        if not _cover_in_workdir(vid, path):
            raise HTTPException(404, "封面不存在")
        full = os.path.join(BASE, path)
        if os.path.isfile(full):
            return FileResponse(full)
    if v.get("thumbnail_url"):
        workdir = os.path.join(BASE, "work", vid)
        saved = metadata.download_thumbnail(v["thumbnail_url"], workdir)
        if saved and _cover_in_workdir(vid, saved) and os.path.isfile(os.path.join(BASE, saved)):
            db.update(vid, cover_path=saved)
            return FileResponse(os.path.join(BASE, saved))
    label = (v.get("platform") or "video")[:12]
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="160" height="90" viewBox="0 0 160 90">'
           f'<rect width="160" height="90" rx="10" fill="#e9edf5"/>'
           f'<text x="80" y="52" text-anchor="middle" font-family="sans-serif" '
           f'font-size="14" fill="#7b8492">{label}</text></svg>')
    return Response(svg, media_type="image/svg+xml")


@app.get("/api/search")
def search(q: str, vid: str | None = None, src: str = "all"):
    """按内容类型严格隔离搜索。src: asr | ocr | ent | all。
    - asr：只搜转写 segments
    - ocr：只搜画面文字 ocr_blocks
    - ent：只搜 LLM 实体（与中间/右侧实体面板同源，五类词表）
    - all：兼容旧调用，ASR+OCR（不含实体）
    """
    q = (q or "").strip()
    if len(q) < 1 or src not in ("asr", "ocr", "ent", "all"):
        return {"items": []}
    needle = q.lower()

    if src == "ent":
        # 实体搜索：遍历 summaries.entities（LLM 五类），只匹配当前视频（或全部）
        items = []
        with db.conn() as c:
            if vid:
                rows = c.execute(
                    "SELECT video_id, entities FROM summaries WHERE video_id=? AND entities!=''", (vid,)).fetchall()
            else:
                rows = c.execute("SELECT video_id, entities FROM summaries WHERE entities!=''").fetchall()
        for r in rows:
            try:
                ents = json.loads(r["entities"])
            except Exception:
                continue
            for e in ents:
                if not isinstance(e, dict):
                    continue
                blob = " ".join(str(e.get(k) or "") for k in ("name", "context", "evidence", "type"))
                if needle in blob.lower():
                    items.append({"video_id": r["video_id"], "start": float(e.get("t") or 0),
                                  "text": f"[{e.get('type','')}] {e.get('name','')}",
                                  "src": "ent", "type": e.get("type", "")})
        items.sort(key=lambda x: x["start"])
        return {"items": items[:50]}

    like = f"%{q}%"
    if src == "asr":
        sql = "SELECT video_id, start, text, 'asr' AS src FROM segments WHERE text LIKE ?"
        args = (like,)
    elif src == "ocr":
        sql = "SELECT video_id, start, text, 'ocr' AS src FROM ocr_blocks WHERE text LIKE ?"
        args = (like,)
    else:  # all（兼容旧调用：ASR+OCR）
        sql = ("SELECT video_id, start, text, 'asr' AS src FROM segments WHERE text LIKE ?"
               " UNION ALL SELECT video_id, start, text, 'ocr' FROM ocr_blocks WHERE text LIKE ?")
        args = (like, like)
    with db.conn() as c:
        rows = [dict(r) for r in c.execute(sql, args)]
    if vid:
        rows = [r for r in rows if r["video_id"] == vid]
    rows.sort(key=lambda x: x["start"])
    return {"items": rows[:50]}


# ------------------------------------------------------------------ 设置
@app.get("/api/settings")
def get_settings():
    return db.get_settings()


def _validate_api_base(value: str):
    """api_base 只允许 https，或 http://127.0.0.1 / http://localhost。"""
    if not value:
        raise HTTPException(400, "api_base 不能为空")
    try:
        parts = urlsplit(value)
    except ValueError:
        raise HTTPException(400, "api_base 格式无效")
    if parts.scheme == "https":
        if not parts.hostname:
            raise HTTPException(400, "api_base 格式无效")
        return
    if parts.scheme == "http" and _is_local_host(parts.hostname):
        return
    raise HTTPException(400, "api_base 仅允许 https 或 http://127.0.0.1/localhost")


def _validate_settings(vals: dict):
    """按 DEFAULT_SETTINGS 逐键校验，非法请求直接 400，且不会落库。"""
    for key in vals:
        if key not in db.DEFAULT_SETTINGS:
            raise HTTPException(400, f"未知设置项：{key}")
    for key, value in vals.items():
        if key in BOOL_SETTING_KEYS:
            if not isinstance(value, bool):
                raise HTTPException(400, f"设置项 {key} 必须是布尔值")
        else:  # 密钥与其余字符串键都必须是 str，且有长度上限
            if not isinstance(value, str):
                raise HTTPException(400, f"设置项 {key} 必须是字符串")
            if len(value) > MAX_SETTING_STR_LEN:
                raise HTTPException(400, f"设置项 {key} 过长")
    if "api_base" in vals:
        _validate_api_base(vals["api_base"])
    if "asr_backend" in vals and vals["asr_backend"] not in ("local", "doubao"):
        raise HTTPException(400, "asr_backend 只能是 local 或 doubao")


@app.put("/api/settings")
def put_settings(req: SettingsReq):
    """保存设置。逐键校验后写入；两个密钥支持 __CLEAR__ 清除、掩码回传不覆盖、空串不覆盖。"""
    vals = dict(req.values or {})
    _validate_settings(vals)
    for key in db.SECRET_SETTINGS:
        k = vals.get(key)
        if k == "__CLEAR__":
            db.clear_setting(key)
            vals.pop(key, None)
        elif isinstance(k, str) and ("***" in k or k.strip() == ""):
            # 掩码或空串都表示"不修改"，避免覆盖真实密钥
            vals.pop(key, None)
    db.save_settings(vals)
    return db.get_settings()


@app.post("/api/settings/test")
def test_settings():
    try:
        content, model, provider = llm_summary._call_llm([
            {"role": "user", "content": "只回复两个字：可用"}
        ], timeout=30, json_mode=False)
        return {"ok": True, "model": model, "reply": content[:40]}
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}


def _asr_conf_from_settings():
    """读取当前生效的 ASR 配置（数据库设置覆盖 config.json）。"""
    cfg = pipeline.load_config()
    return asr_config.resolve(cfg)


@app.post("/api/settings/test-asr")
def test_asr():
    """测试豆包 ASR 配置是否可用：仅做鉴权与提交探测，不等待完整转写。"""
    conf = _asr_conf_from_settings()
    doubao = conf.get("doubao") or {}
    key = (doubao.get("api_key") or "").strip()
    if not key:
        return {"ok": False, "error": "未配置豆包 API Key（既无保存密钥，也无 DOUBAO_API_KEY 环境变量）"}
    # 用一段极短的静音 WAV 做提交探测：能拿到非鉴权错误即视为 Key 可用
    import tempfile, wave, struct, math
    path = os.path.join(tempfile.gettempdir(), "video_asr_probe.wav")
    try:
        with wave.open(path, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
            frames = b"".join(struct.pack("<h", int(300 * math.sin(i / 20))) for i in range(3200))
            w.writeframes(frames)
        # 只验证到 submit 成功；不轮询结果，避免占用额度与等待
        import asr_backends
        asr_backends.doubao_submit_probe(path, doubao)
        return {"ok": True, "message": "豆包 ASR 鉴权通过，已成功提交测试音频"}
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}
    finally:
        try:
            os.remove(path)
        except Exception:
            pass


# ------------------------------------------------------------------ 联网搜索
@app.get("/api/search/web")
def web_search(q: str, limit: int = 5):
    results = websearch.search(q, min(max(limit, 1), 10))
    return {"items": results, "query": q, "source": "cn.bing.com"}


# ------------------------------------------------------------------ 总结
@app.get("/api/videos/{vid}/summary")
def get_summary(vid: str):
    s = db.get_summary(vid)
    if not s:
        return {"status": "none"}
    return s


@app.post("/api/videos/{vid}/summarize")
def summarize(vid: str, force: bool = False):
    v = db.get(vid)
    if not v:
        raise HTTPException(404, "任务不存在")
    if v["status"] != "done":
        raise HTTPException(400, "任务尚未完成，无法总结")
    # 缓存命中条件：成功、有内容、无上次失败记录、段数与当前转写一致。
    # 旧 error / 段数缺失都视为不可信缓存；force=true 无条件重新生成。
    s = db.get_summary(vid)
    if not force and s and s.get("status") == "done" and s.get("overview") \
            and not s.get("error"):
        cached_n = (s.get("scoring") or {}).get("segments_total")
        cur_n = len(db.get_timeline(vid)["segments"])
        if cached_n is not None and cached_n == cur_n:
            return s
    # 并发保护：同一 vid 正在生成时不再发起第二次 LLM 调用
    lock = llm_summary.summary_lock(vid)
    if not lock.acquire(blocking=False):
        raise HTTPException(409, "该视频的总结正在生成中，请稍候刷新")
    try:
        return llm_summary.summarize(vid)
    except Exception as e:
        msg = llm_summary.friendly_error(e)
        # 手动生成失败也落库（与自动总结一致），刷新后仍能看到失败原因（step34 P2）
        db.save_summary(vid, {"status": "failed", "error": msg, "model": "", "provider": ""})
        raise HTTPException(500, msg)
    finally:
        lock.release()


@app.delete("/api/videos/{vid}/summary")
def reset_summary(vid: str):
    with db.conn() as c:
        c.execute("DELETE FROM summaries WHERE video_id=?", (vid,))
    return {"ok": True}
