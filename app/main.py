# -*- coding: utf-8 -*-
"""FastAPI 服务：任务接口 + 媒体流 + 单页面板"""
import asyncio
import html
import json
import os
import re
import secrets
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request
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
import entity_merge
import events
import http_redirect
import pipeline
import worker
import llm_summary
import metadata
import asr_config
import providers
import vision_understanding

app = FastAPI(title="视频信息提取台", docs_url="/api/docs")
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
# 流媒体按真实扩展名返回 Content-Type：容器/编码不同，统一 video/mp4 会让
# 浏览器用错解码器（例如 mkv/flac）。
MEDIA_MIME_TYPES = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mkv": "video/x-matroska",
    ".mov": "video/quicktime", ".avi": "video/x-msvideo", ".webm": "video/webm",
    ".flv": "video/x-flv", ".ts": "video/mp2t", ".m2ts": "video/mp2t",
    ".mts": "video/mp2t", ".wmv": "video/x-ms-wmv", ".3gp": "video/3gpp",
    ".mpg": "video/mpeg", ".mpeg": "video/mpeg", ".vob": "video/dvd",
    ".rmvb": "application/vnd.rn-realmedia-vbr",
    ".rm": "application/vnd.rn-realmedia",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
    ".aac": "audio/aac", ".flac": "audio/flac", ".ogg": "audio/ogg",
    ".opus": "audio/opus", ".wma": "audio/x-ms-wma", ".amr": "audio/amr",
    ".mka": "audio/x-matroska", ".ac3": "audio/ac3", ".wv": "audio/x-wavpack",
}

# 设置值长度上限（字符串键与密钥）。
MAX_SETTING_STR_LEN = 512

# OpenAI 兼容 /models 发现：固定上限，避免慢接口或超大响应拖垮本机服务。
MODELS_TIMEOUT = 20
MODELS_MAX_BYTES = 2 * 1024 * 1024
MODELS_MAX_COUNT = 500

# 服务重启恢复：辅助模块不会再产出结果，落 cancelled 时给出的可读原因。
_OCR_RESTART_REASON = "服务重启，任务中断，画面文字转写已取消"
_VISION_RESTART_REASON = "服务重启，任务中断，画面语义转写已取消"

# 需要布尔类型的设置键；其余非密钥字符串键在 PUT 时强制为 str。
BOOL_SETTING_KEYS = {"web_search", "asr_enabled", "ocr_enabled", "vision_enabled", "diarization_enabled"}

# 插件配对相关设置只能由专用端点维护：通用 PUT 直接改写等于绕过配对与一次性配对码。
EXTENSION_CONTROL_SETTINGS = {"extension_token", "extension_origin", "extension_pair_code"}

# 全局四项开关与 task_preset 的“读→合并→校验→写”必须串行，否则并发部分保存会
# 让预设与开关互相错位，或让密钥清除与其它字段写入混搭成半个请求。
_SETTINGS_LOCK = threading.RLock()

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


def _media_type(path) -> str:
    try:
        ext = os.path.splitext(path)[1].lower()
    except (TypeError, ValueError):
        return "application/octet-stream"
    return MEDIA_MIME_TYPES.get(ext, "application/octet-stream")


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


def _is_extension_origin(origin):
    return bool(re.fullmatch(r"chrome-extension://[a-p]{32}", origin or ""))


def _paired_extension(origin, headers):
    if not _is_extension_origin(origin) or origin != db.get_setting("extension_origin", ""):
        return False
    expected = db.get_setting("extension_token", "")
    supplied = headers.get("authorization", "").removeprefix("Bearer ")
    return bool(expected) and db.secret_equal(expected, supplied)


def _cors_headers(origin):
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Headers": "Authorization, Content-Type",
        "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
        "Vary": "Origin",
    }


def _cors_response(payload, status_code, origin):
    """插件 Origin 的 JSON 响应（含 403）。

    未配对的 403 也必须带回精确 Origin：否则浏览器把响应挡在 CORS 之外，
    插件只能看到网络错误，读不到“插件未配对”这个可执行提示。
    """
    return JSONResponse(payload, status_code=status_code, headers=_cors_headers(origin))


class LocalOriginMiddleware:
    """本机网页与已配对插件共享的写请求边界。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        origin = headers.get("origin", "")
        is_extension = _is_extension_origin(origin)
        pair_path = scope.get("path") == "/api/extension/pair"
        paired = _paired_extension(origin, headers) if is_extension else False
        if scope.get("method") == "OPTIONS" and is_extension:
            if pair_path or paired:
                await JSONResponse({"ok": True}, headers=_cors_headers(origin))(scope, receive, send)
            else:
                await _cors_response({"detail": "插件未配对"}, 403, origin)(scope, receive, send)
            return
        if scope.get("method") in STATE_CHANGING_METHODS:
            if is_extension:
                if not pair_path and not paired:
                    await _cors_response({"detail": "插件未配对"}, 403, origin)(scope, receive, send)
                    return
            else:
                if (headers.get("sec-fetch-site") or "").lower() == "cross-site":
                    await JSONResponse({"detail": "跨站请求被拒绝"}, status_code=403)(scope, receive, send)
                    return
                if origin and not _is_local_origin(origin):
                    await JSONResponse({"detail": "跨站请求被拒绝"}, status_code=403)(scope, receive, send)
                    return

        async def cors_send(message):
            if message["type"] == "http.response.start" and is_extension and (paired or pair_path):
                message = dict(message)
                message["headers"] = list(message.get("headers", [])) + [
                    (key.lower().encode(), value.encode()) for key, value in _cors_headers(origin).items()]
            await send(message)

        await self.app(scope, receive, cors_send)


class SecurityHeadersMiddleware:
    """统一安全响应头：禁止被第三方页面 iframe 套壳，禁止 MIME 嗅探。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                message = dict(message)
                headers = list(message.get("headers", []))
                headers.extend([
                    (b"x-frame-options", b"DENY"),
                    (b"content-security-policy", b"frame-ancestors 'none'"),
                    (b"x-content-type-options", b"nosniff"),
                ])
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_wrapper)


# 最外层先做 Host 校验，再进入 Origin 防护；GET/SSE 不经过 Origin 检查。
app.add_middleware(LocalOriginMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS)


class CreateReq(BaseModel):
    url: str
    force: bool = False
    asr_enabled: bool | None = None
    ocr_enabled: bool | None = None
    vision_enabled: bool | None = None
    diarization_enabled: bool | None = None


def _global_options():
    """当前全局四项开关；未保存过时回退 DEFAULT_SETTINGS。"""
    return {key: bool(db.get_setting(key)) for key in db.OPTION_KEYS}


def _task_effective_options(video):
    """任务执行时的有效四项：只有 options_customized=1 才读任务局部值。"""
    if not video:
        return _global_options()
    if not video.get("options_customized"):
        return _global_options()
    return {key: bool(video.get(key)) if video.get(key) is not None
            else bool(db.get_setting(key))
            for key in db.OPTION_KEYS}


def _validate_option_combination(values):
    """四项开关的业务约束：至少开一个字幕/画面通道，且说话人分离依赖字幕转写。"""
    if not any(values.get(key) for key in ("asr_enabled", "ocr_enabled", "vision_enabled")):
        raise HTTPException(400, "字幕转写、画面文字转写和画面语义转写不能同时关闭")
    if values.get("diarization_enabled") and not values.get("asr_enabled"):
        raise HTTPException(400, "关闭字幕转写时不能启用说话人分离")


def _option_values(req, base=None):
    """解析并校验四项开关；base 为未显式传字段时的回退值。"""
    base = _global_options() if base is None else base
    values = {}
    for key in db.OPTION_KEYS:
        value = getattr(req, key, None)
        if value is None:
            value = base.get(key)
        if value is None:
            value = db.get_setting(key)
        values[key] = bool(value)
    _validate_option_combination(values)
    return values


def _save_global_options(values):
    """保存全局四项开关，并把 task_preset 同步为匹配的固定预设或 custom。"""
    payload = {key: bool(values[key]) for key in db.OPTION_KEYS}
    with _SETTINGS_LOCK:
        _validate_option_combination(payload)
        payload["task_preset"] = db.preset_for_options(payload)
        db.save_settings(payload)


class SettingsReq(BaseModel):
    values: dict


@app.on_event("startup")
def _startup():
    db.init()
    # 重启恢复：遗留 running 总结不是本轮在跑，转成可重试终态，避免前端永久计时
    db.recover_running_summaries()
    # 重启恢复：上次进程里正在跑的任务，队列已丢失，标为中断而不是永远"处理中"。
    # 辅助模块不会再有结果落库，仍停在 pending/running 会让前端一直显示“转写中”；
    # 旧库补列留下的 NULL 同样处理（前端会把它回退显示成等待中）。
    # 统一落 cancelled 并写明原因；已完成/失败的历史行不受影响。
    with db.conn() as c:
        c.execute(
            "UPDATE videos SET status='interrupted', stage='服务重启，任务中断', "
            "finished_at=?, error='进程已重启，请点击重试', "
            "ocr_status=CASE WHEN COALESCE(ocr_status,'') IN ('','pending','running') "
            "THEN 'cancelled' ELSE ocr_status END, "
            "ocr_error=CASE WHEN COALESCE(ocr_status,'') IN ('','pending','running') "
            "THEN ? ELSE ocr_error END, "
            "vision_status=CASE WHEN COALESCE(vision_status,'') IN ('','pending','running') "
            "THEN 'cancelled' ELSE vision_status END, "
            "vision_error=CASE WHEN COALESCE(vision_status,'') IN ('','pending','running') "
            "THEN ? ELSE vision_error END "
            "WHERE status IN ('downloading','processing','pending')",
            (db.now(), _OCR_RESTART_REASON, _VISION_RESTART_REASON)
        )
    worker.start()


SERVICE_ID = "video-asr"


@app.get("/healthz")
def healthz():
    """固定服务标识：启动脚本据此区分本服务与占用 8000 端口的其他程序。"""
    return {"service": SERVICE_ID, "status": "ok"}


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


@app.get("/presets.js")
def presets_js():
    return FileResponse(os.path.join(BASE, "extension", "presets.js"), media_type="text/javascript")


@app.get("/brand.svg")
def brand_svg():
    """品牌标识：网页 favicon 与标题共用同一 SVG，插件 PNG 由它派生。"""
    return FileResponse(os.path.join(WEB, "brand.svg"), media_type="image/svg+xml")


@app.get("/api/videos")
def list_videos():
    rows = db.list_videos(100)
    pending_ids = worker.pending_ids()
    positions = {vid: index + 1 for index, vid in enumerate(pending_ids)}
    for row in rows:
        row["queue_position"] = positions.get(row["id"])
        if row.get("title"):
            row["title"] = metadata.clean_title(row["title"]) or row["title"]
    return {"items": rows, "queue": len(pending_ids)}


def _meta_for(raw: str, is_local: bool) -> dict:
    if is_local:
        return {"source": os.path.abspath(raw), "platform": "local",
                "title": os.path.splitext(os.path.basename(raw))[0], "author": "",
                "tags": [], "thumbnail_url": "", "duration": 0.0}
    return metadata.parse(raw)


def _normalize_input(raw: str, is_local: bool):
    """零网络规范化：(规范 source, 分享文案话题)。

    本地文件取绝对路径；网络链接只做分享文案清洗 + 去追踪参数，不调用
    metadata.parse（那一步会起 yt-dlp 子进程）。这一步必须先于查重执行，
    才能用同一把键命中已有任务而不产生任何网络请求。
    """
    if is_local:
        return os.path.abspath(raw), []
    try:
        share = metadata.clean_share_text(raw)
        link = share.get("url") or (raw or "").strip()
        return metadata.normalize_url(link), list(share.get("tags") or [])
    except (TypeError, ValueError):
        return (raw or "").strip(), []


def _validate_source_url(source: str):
    """落库前校验链接：畸形 URL（如 http://[::1:bad）直接 400，不建 pending 行。"""
    try:
        host = urlsplit(source).hostname
    except ValueError:
        raise HTTPException(400, "链接格式无效，请检查后重新粘贴")
    if not host:
        raise HTTPException(400, "链接格式无效，请检查后重新粘贴")


def _abort_create(vid, created, error):
    """新建/重建任务在解析、写库或入队阶段失败时的收尾。

    新建行删除（含子表），不留永久 pending 孤儿，同 source 可再次尝试；
    force 重建的是用户已有任务，只落 failed 并保留该行，绝不删除。
    """
    message = f"创建任务失败：{type(error).__name__}: {str(error)[:200]}"
    if created:
        try:
            with db.conn() as c:
                cur = c.execute("DELETE FROM videos WHERE id=? AND status='pending'", (vid,))
                if cur.rowcount == 1:
                    for table in db.TASK_TABLES:
                        c.execute(f"DELETE FROM {table} WHERE video_id=?", (vid,))
                    return
        except Exception:
            pass
    try:
        db.update(vid, _force_status=True, status="failed",
                  stage="创建任务失败", error=message[:400])
    except Exception:
        pass


def _reused_payload(vid, platform, tags):
    v = db.get(vid) or {}
    return {"id": vid, "platform": v.get("platform") or platform,
            "title": v.get("title") or "", "tags": list(tags or []),
            "reused": True, "status": v.get("status"),
            "message": "该视频已在任务列表中，已为你打开（不会重复下载与字幕转写）"}


def _rebuild_existing(existing, platform):
    """force 重建：运行中/暂停中直接 409；条件更新未命中同样 409。"""
    if existing["status"] in db.BUSY_STATUSES:
        raise HTTPException(409, "该视频正在处理中，无法强制重建，请稍后再试")
    vid = db.rebuild_video(existing["id"], platform,
                           workdir=os.path.join(BASE, "work", existing["id"]))
    if vid is None:
        raise HTTPException(409, "该视频状态已变化，请刷新后重试")
    events.clear(vid)           # 重建成功后清掉上一轮 SSE 缓冲，避免旧事件混入新轮次
    return vid


def _find_legacy_bilibili_source(source):
    """旧版规范化落库的 B 站 source 仍可复用。

    旧版会把 bvid/avid/id/v/list 等参数一并写进 source；新版只保留 p/t。
    这里只在 platform='bilibili' 的行内解析并比较精确身份 (BV/av 号, 分P)，
    不做 LIKE 全表模糊匹配，source 唯一索引与已有行都保持不变。
    """
    if metadata.detect_platform(source) != "bilibili":
        return None
    identity = metadata.bilibili_identity(source)
    if not identity:
        return None
    with db.conn() as c:
        rows = c.execute(
            "SELECT * FROM videos WHERE platform='bilibili' ORDER BY created_at DESC"
        ).fetchall()
    for row in rows:
        item = dict(row)
        if metadata.bilibili_identity(item.get("source") or "") == identity:
            return item
    return None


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
    try:
        return _meta_for(raw, False)
    except ValueError:
        raise HTTPException(400, "链接格式无效，请检查后重新粘贴")


@app.post("/api/videos")
def create(req: CreateReq):
    raw = (req.url or "").strip()
    is_local = os.path.isfile(raw)
    if is_local and not _is_media_path(raw):
        raise HTTPException(400, "本地导入仅支持明确的视频/音频文件")
    if not is_local and not (raw.startswith("http://") or raw.startswith("https://")
                             or re.search(r"https?://", raw)):
        raise HTTPException(400, "请输入 http/https 链接、分享文案，或已存在的本地文件路径")
    # T1 去重第一步：先做零网络规范化拿到规范 source，再用它查重。
    # 命中就立即复用，绝不为一条已有任务跑 yt-dlp 或抓封面。
    source, share_tags = _normalize_input(raw, is_local)
    if not is_local:
        if not source.startswith(("http://", "https://")):
            raise HTTPException(400, "未从分享文案中解析出有效链接")
        _validate_source_url(source)
    platform = "local" if is_local else metadata.detect_platform(source)
    # 旧 API 仍携带四项字段：只做合法性校验，不写任务局部覆盖，也不改全局设置。
    # 新任务执行时读取最新全局设置；只有重新处理会把当前选择固化到任务。
    _option_values(req)
    # force=true 时复用同一 vid 重建（清空旧结果重新排队），避免产生重复 source 行。
    existing = db.find_by_source(source) or _find_legacy_bilibili_source(source)
    if existing and not req.force:
        return _reused_payload(existing["id"], platform, share_tags)
    created = False
    if existing:
        vid = _rebuild_existing(existing, platform)
    else:
        # 并发窗口（两个请求都没查到）由 source 唯一索引兜底：撞约束就重新查重复用
        vid, created = db.create_video_unique(source, platform)
        if not created:
            if not req.force:
                return _reused_payload(vid, platform, share_tags)
            winner = db.get(vid)
            if not winner:
                raise HTTPException(409, "该视频状态已变化，请刷新后重试")
            vid = _rebuild_existing(winner, platform)
    # 只有确实要新建/重建的路径才解析元数据（可能调用 yt-dlp）；封面不在这里抓。
    # 这一步之后任何失败都不能留下永久 pending 孤儿：新建行删除、重建行落 failed。
    try:
        meta = _meta_for(raw, is_local) if is_local else metadata.parse(raw)
        url = meta.get("source") or source
        platform = meta.get("platform") or platform
        # 封面不在创建路径同步抓取（会吃掉插件的 40 秒预算）：只保存 thumbnail_url，
        # cover_path 留空，由 GET /cover 按需下载，处理阶段也可从成片抽帧。
        db.update(
            vid, title=(meta.get("title") or os.path.basename(url))[:120],
            platform=platform, thumbnail_url=meta.get("thumbnail_url", ""), cover_path="",
            tags=json.dumps(meta.get("tags") or [], ensure_ascii=False), author=meta.get("author", ""),
            force=1 if req.force else 0, stage="排队中", options_customized=0,
        )
        worker.submit(vid)
        payload = {"id": vid, "platform": platform, "title": db.get(vid)["title"],
                   "tags": meta.get("tags") or []}
    except Exception as exc:
        _abort_create(vid, created, exc)
        raise
    return payload


def _prepare_staging(vid, previous_status, rollback=False, restore_fields=None):
    """入队前的 staging 准备：先收口残留备份再重新备份，失败则把状态退回原值，任务仍可重试。

    rollback_staging 自行判断残留备份的归属：已完整轮次的备份（done 后提交备份
    失败留下的）直接丢弃，未完成轮次才回滚；随后把当前结果备份为新一轮快照。
    失败时除 status/stage 外，还要恢复 transition 已写入的 force/options_customized/
    skip_download/asr_backend_override 等字段，否则一次失败的重处理会把任务永久
    标成“已自定义”。
    """
    try:
        if rollback and db.has_staging(vid):
            db.rollback_staging(vid)
        if not db.has_staging(vid):
            db.backup_results(vid)
    except Exception:
        fields = dict(restore_fields or {})
        fields.update(status=previous_status, stage="重新处理准备失败")
        db.update(vid, _force_status=True, **fields)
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
    restore = {key: v.get(key) for key in ("force", "progress", "error")}
    _prepare_staging(vid, v["status"], rollback=True, restore_fields=restore)
    # 新一轮开始前清空上一轮 SSE 缓冲（events.clear 不重置 seq，重连游标仍单调）
    events.clear(vid)
    worker.submit(vid)
    return {"ok": True}


class ReprocessReq(BaseModel):
    backend: str | None = None       # local / doubao；None=保留本任务已有引擎
    asr_enabled: bool | None = None
    ocr_enabled: bool | None = None
    vision_enabled: bool | None = None
    diarization_enabled: bool | None = None


def _task_backend(v):
    """本任务当前使用的字幕转写引擎：任务级覆盖优先，其次上一轮实际 backend。"""
    for key in ("asr_backend_override", "backend"):
        value = (v.get(key) or "").strip().lower()
        if value in ("local", "doubao"):
            return value
    return None


@app.post("/api/videos/{vid}/reprocess")
def reprocess(vid: str, req: ReprocessReq):
    """步骤5：对已有任务重新处理（scope=all）。

    - 允许状态：done / failed / interrupted / awaiting_confirm
    - 先整包备份旧结果，重新处理成功才提交；失败/异常自动回滚，绝不丢旧数据
    - backend 只覆盖本任务，不污染全局设置；未提供时保留本任务已有引擎
    - 复用已下载视频，避免为更换字幕转写引擎重复下载
    """
    v = db.get(vid)
    if not v:
        raise HTTPException(404, "任务不存在")
    if v["status"] in db.RUNNABLE_STATUSES:
        raise HTTPException(409, "该任务正在处理中，请刷新后重试")
    allowed = ("done", "failed", "interrupted", "awaiting_confirm")
    if v["status"] not in allowed:
        raise HTTPException(400, f"当前状态为 {v['status']}，无法重新处理")
    backend = (req.backend or "").strip().lower()
    if backend and backend not in ("local", "doubao"):
        raise HTTPException(400, "backend 只能是 local 或 doubao")
    # 显式 backend 覆盖本任务；未提供时沿用本任务已有引擎（覆盖优先，其次实际 backend），
    # 不清空成 NULL 后再回退到可能已被改动的全局设置。
    override = backend or _task_backend(v)
    # 重新处理把当前选择（显式字段优先，否则任务局部值/最新全局值）固化为局部覆盖。
    options = _option_values(req, _task_effective_options(v))
    # 检查+切换是一条条件 UPDATE：并发重复请求只有第一个能命中并入队
    if not db.transition(
            vid, allowed, status="processing",
            stage="重新处理中" + (f" · {backend}" if backend else ""),
            progress=10, error=None, force=1,
            asr_backend_override=override, skip_download=1, options_customized=1,
            **{key: int(value) for key, value in options.items()}):
        raise HTTPException(409, "该任务已在处理中，请刷新后重试")
    # 若上次重新处理中途服务重启，先回滚残留备份，恢复到完整旧结果再重新备份
    # 备份旧结果（含 summaries），清空主表；worker 会在终态提交/回滚
    restore = {key: v.get(key) for key in (
        "force", "progress", "error", "asr_backend_override", "skip_download",
        "options_customized", *db.OPTION_KEYS)}
    _prepare_staging(vid, v["status"], rollback=True, restore_fields=restore)
    # 新一轮开始前清空上一轮 SSE 缓冲（events.clear 不重置 seq，重连游标仍单调）
    events.clear(vid)
    events.publish(vid, {"type": "status", "status": "processing", "stage": "重新处理中"})
    worker.submit(vid)
    return {"ok": True, "id": vid, "backend": backend or "current"}


class SpeakerNameReq(BaseModel):
    name: str


@app.put("/api/videos/{vid}/speakers/{speaker}")
def rename_speaker(vid: str, speaker: str, req: SpeakerNameReq):
    v = db.get(vid)
    if not v:
        raise HTTPException(404, "任务不存在")
    name = req.name.strip()
    if not name or len(name) > 30:
        raise HTTPException(400, "说话人名称应为 1–30 个字符")
    segments = db.get_timeline(vid)["segments"]
    selected = [s for s in segments if s.get("speaker") == speaker]
    if not selected:
        raise HTTPException(404, "说话人不存在")
    db.save_speaker_alias(vid, speaker, name, selected[0].get("idx"), "manual",
                          db.speaker_signature(segments, speaker), True)
    events.publish(vid, {"type": "speakers", "speaker_defs": db.get_speakers(vid),
                         "speakers": [s.get("speaker") for s in segments]})
    return {"ok": True, "speaker": speaker, "name": name}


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
    if v.get("options_customized"):
        raise HTTPException(
            409, "该任务已保存自定义处理项，任务行开关不会改全局；请用「重新处理」调整本任务")
    # 任务行开关只更新全局设置，不再为单个任务悄悄写入局部覆盖。
    with _SETTINGS_LOCK:
        values = _global_options()
        values["ocr_enabled"] = bool(req.enabled)
        _save_global_options(values)
    events.publish(vid, {"type": "ocr", "enabled": bool(req.enabled)})
    return {"ok": True, "ocr_enabled": bool(req.enabled), "scope": "global"}


def _safe_remove_workdir(vid):
    """删任务时清理磁盘产物（best-effort）。返回 (removed, error)。
    双重校验防误删：vid 必须是 12 位十六进制；目录必须位于项目 work/ 下。
    任何删除失败都只记原因返回，绝不抛出——磁盘清理失败不能阻断任务删除。
    """
    if not re.fullmatch(r"[0-9a-f]{12}", vid or ""):
        return False, "非法任务ID"
    work_root = os.path.realpath(os.path.join(BASE, "work"))
    target = os.path.realpath(os.path.join(work_root, vid))
    try:
        inside = os.path.commonpath([work_root, target]) == work_root
    except (ValueError, OSError):                # 跨盘符 junction/符号链接：commonpath 会抛错
        return False, "路径校验未通过"
    if not inside or target == work_root:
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
    forget_lock = getattr(llm_summary, "forget_lock", None)
    if callable(forget_lock):
        forget_lock(vid)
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
    if v.get("title"):
        v["title"] = metadata.clean_title(v["title"]) or v["title"]
    data["video"] = v
    return data


def _sse(payload: dict, event_id=None) -> str:
    """单条 SSE 帧；data 用紧凑 JSON，避免中文转义膨胀。"""
    head = f"id: {event_id}\n" if event_id is not None else ""
    return (head + "data: " + json.dumps(payload, ensure_ascii=False,
                                         separators=(",", ":")) + "\n\n")


def _event_snapshot(vid, video=None):
    current = video or db.get(vid) or {}
    saved = db.get_summary(vid) or {}
    return {
        "type": "snapshot", "id": vid,
        "stream_id": events.STREAM_ID,
        "status": current.get("status"), "stage": current.get("stage") or "",
        "progress": current.get("progress") or 0, "error": current.get("error") or "",
        "summary": {"status": saved.get("status") or "none",
                    "started_at": saved.get("started_at") or "",
                    "error": saved.get("error") or ""},
    }


@app.get("/api/videos/{vid}/events")
async def video_events(vid: str, request: Request, since: int = 0, after: int = 0,
                       stream_id: str = ""):
    """任务实时事件流（含字幕转写增量）。

    since: 客户端已有的最后一段 idx（断线补发用）
    after: 客户端已收到的最后一条事件 seq；若游标来自旧进程（大于本进程 current_seq）
           或显式 stream_id 不匹配，则按 0 重放本进程事件，避免丢失 ready/extras。
    stream_id: 可选，客户端上次收到的进程级事件流标识；不传时保持旧客户端兼容。
    """
    if not db.get(vid):
        raise HTTPException(404, "任务不存在")

    async def gen():
        q = events.subscribe_async(vid)
        try:
            # 先订阅再取序号/快照，期间的新事件留在队列；快照不占 seq，不改变断线游标。
            seq = events.current_seq(vid)
            cur = db.get(vid)
            snapshot = _event_snapshot(vid, cur)
            snapshot["seq"] = seq
            yield _sse(snapshot)

            # 旧进程的 after 会大于本进程 current_seq；跨 stream_id 的游标同样不可信。
            # 两种情况都从 0 重放，否则 ready/extras 这类一次性事件会永久丢失。
            replay_after = after
            if replay_after < 0 or replay_after > seq \
                    or (stream_id and stream_id != events.STREAM_ID):
                replay_after = 0

            # 1) 先建订阅，再补历史 —— 补发窗口内产生的新事件会留在队列里
            for seg in db.segments_since(vid, since):
                payload = {
                    "type": "segment", "idx": seg["idx"], "resume": True,
                    "segment": {"start": seg["start"], "end": seg["end"],
                                "text": seg["text"], "speaker": seg.get("speaker")},
                }
                yield _sse(payload, f"seg-{seg['idx']}")

            for ev in events.recent(vid, replay_after):
                yield _sse(ev, f"evt-{ev['seq']}")

            # 已完成的任务：总结是独立后台线程，补发一个终态，避免前端永远等待
            last = events.recent(vid, replay_after)
            if cur and cur.get("status") == "done" \
                    and snapshot["summary"]["status"] not in ("done", "failed") and not any(
                    e.get("type") == "summary" for e in last):
                s = db.get_summary(vid) or {}
                if s.get("status") in ("done", "failed"):
                    yield _sse({"type": "summary", "id": vid, "status": s["status"],
                                "error": s.get("error", "")})
                    return

            # 2) 实时循环：done 后继续等自动总结的终态；超时自动释放连接
            # 事件由 publish 经 call_soon_threadsafe 投递到 asyncio.Queue，
            # 这里只做异步等待，不再占用线程轮询阻塞队列。
            deadline = time.monotonic() + 300
            while time.monotonic() < deadline:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(q.get(), 1.0)
                except asyncio.TimeoutError:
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
    return FileResponse(path, media_type=_media_type(path))


COVER_RETRY_SECONDS = 24 * 3600


def _cover_failed_recently(v) -> bool:
    """封面下载是否处于 24h 负缓存期内：失败后短期不再外呼，避免列表反复请求。"""
    raw = v.get("cover_failed_at")
    if not raw:
        return False
    try:
        failed_at = time.mktime(time.strptime(str(raw), "%Y-%m-%d %H:%M:%S"))
    except (TypeError, ValueError, OverflowError):
        return False
    return (time.time() - failed_at) < COVER_RETRY_SECONDS


@app.get("/api/videos/{vid}/cover")
def cover(vid: str):
    """任务封面：优先本地缓存，其次按需抓取，最后返回平台占位图。

    缓存封面只允许来自 work/<vid> 目录，越界/非法路径直接 404，不泄露文件内容。
    抓取失败记 cover_failed_at 做 24h 负缓存；成功落库时清空该标记。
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
    if v.get("thumbnail_url") and not _cover_failed_recently(v):
        workdir = os.path.join(BASE, "work", vid)
        saved = metadata.download_thumbnail(v["thumbnail_url"], workdir)
        if saved and _cover_in_workdir(vid, saved) and os.path.isfile(os.path.join(BASE, saved)):
            db.update(vid, cover_path=saved, cover_failed_at=None)
            return FileResponse(os.path.join(BASE, saved))
        db.update(vid, cover_failed_at=db.now())
    label = html.escape((v.get("platform") or "video")[:12])
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="160" height="90" viewBox="0 0 160 90">'
           f'<rect width="160" height="90" rx="10" fill="#e9edf5"/>'
           f'<text x="80" y="52" text-anchor="middle" font-family="sans-serif" '
           f'font-size="14" fill="#7b8492">{label}</text></svg>')
    return Response(svg, media_type="image/svg+xml")


@app.get("/api/search")
def search(q: str, vid: str | None = None, src: str = "all"):
    """按内容类型严格隔离搜索。src: asr | ocr | visual | ent | all。
    - asr：只搜字幕转写 segments
    - ocr：画面范围——同时搜画面文字 ocr_blocks 与画面语义 visual_blocks，
      用 src 区分来源（ocr / visual），每条带 video_id 与 start 供跳转
    - visual：只搜画面语义 visual_blocks
    - ent：只搜 LLM 实体（与中间/右侧实体面板同源，固定类别词表）
    - all：兼容旧调用，字幕转写+画面文字+画面语义（不含实体）
    """
    q = (q or "").strip()
    if len(q) < 1 or src not in ("asr", "ocr", "visual", "ent", "all"):
        return {"items": []}
    needle = q.lower()

    if src == "ent":
        # 实体搜索：遍历 summaries.entities（LLM 固定类别），旧数据同时合并 tools，
        # 只匹配当前视频（或全部）。
        items = []
        with db.conn() as c:
            if vid:
                rows = c.execute(
                    "SELECT video_id, entities, tools FROM summaries "
                    "WHERE video_id=? AND (entities!='' OR tools!='')", (vid,)).fetchall()
            else:
                rows = c.execute(
                    "SELECT video_id, entities, tools FROM summaries "
                    "WHERE entities!='' OR tools!=''").fetchall()
        for r in rows:
            try:
                ents = json.loads(r["entities"]) if r["entities"] else []
            except Exception:
                ents = []
            try:
                tools = json.loads(r["tools"]) if r["tools"] else []
            except Exception:
                tools = []
            ents = entity_merge.merge_entities(
                [e for e in ents if isinstance(e, dict)],
                [t for t in tools if isinstance(t, str)], legacy_tools=True)
            for e in ents:
                blob = " ".join(str(e.get(k) or "") for k in ("name", "context", "evidence", "type"))
                if needle in blob.lower():
                    items.append({"video_id": r["video_id"], "start": float(e.get("t") or 0),
                                  "text": f"[{e.get('type','')}] {e.get('name','')}",
                                  "src": "ent", "type": e.get("type", "")})
        items.sort(key=lambda x: x["start"])
        return {"items": items[:50]}

    # LIKE 按字面值匹配：用户输入里的 % / _ / 反斜杠都是普通字符，
    # 先转义再配 ESCAPE '\'，否则 q='%' 会命中全部行。
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    like = f"%{escaped}%"

    def visual_rows(c):
        # 画面语义按描述与画面原文（verbatim）双字段匹配；只在命中原文、描述里
        # 看不到查询词时把原文附上，结果行才看得到命中词（前端高亮依赖 text）。
        out = []
        for r in c.execute("SELECT video_id, start, text, verbatim FROM visual_blocks "
                           "WHERE text LIKE ? ESCAPE '\\' OR verbatim LIKE ? ESCAPE '\\'",
                           (like, like)):
            text = r["text"] or ""
            verbatim = r["verbatim"] or ""
            if verbatim and needle not in text.lower():
                text = f"{text}（画面原文：{verbatim}）" if text else verbatim
            out.append({"video_id": r["video_id"], "start": r["start"],
                        "text": text, "src": "visual"})
        return out

    with db.conn() as c:
        if src == "asr":
            rows = [dict(r) for r in c.execute(
                "SELECT video_id, start, text, 'asr' AS src FROM segments "
                "WHERE text LIKE ? ESCAPE '\\'",
                (like,))]
        elif src == "visual":
            rows = visual_rows(c)
        elif src == "ocr":
            rows = [dict(r) for r in c.execute(
                "SELECT video_id, start, text, 'ocr' AS src FROM ocr_blocks "
                "WHERE text LIKE ? ESCAPE '\\'",
                (like,))] + visual_rows(c)
        else:  # all（兼容旧调用：字幕转写+画面文字+画面语义）
            rows = [dict(r) for r in c.execute(
                "SELECT video_id, start, text, 'asr' AS src FROM segments "
                "WHERE text LIKE ? ESCAPE '\\'"
                " UNION ALL SELECT video_id, start, text, 'ocr' FROM ocr_blocks "
                "WHERE text LIKE ? ESCAPE '\\'",
                (like, like))] + visual_rows(c)
    if vid:
        rows = [r for r in rows if r["video_id"] == vid]
    rows.sort(key=lambda x: x["start"])
    return {"items": rows[:50]}


# ------------------------------------------------------------------ 设置
class ExtensionPairReq(BaseModel):
    token: str


@app.post("/api/settings/extension-token")
def generate_extension_token():
    """生成一次性配对码，并在本响应里只返回这一次。

    新码同时作废旧配对（清 Origin）并轮换 Bearer token：旧插件的 token 与
    Origin 都失效，必须用新码重新配对。配对码与 Bearer token 取同一值，
    是为了让现有插件把用户粘贴的码直接当 Bearer 用（插件侧无需改动）。
    """
    token = secrets.token_urlsafe(32)
    db.save_settings({"extension_pair_code": token, "extension_token": token,
                      "extension_origin": ""})
    return {"token": token}


@app.post("/api/extension/pair")
def pair_extension(req: ExtensionPairReq, request: Request):
    origin = request.headers.get("origin", "")
    if not _is_extension_origin(origin):
        raise HTTPException(403, "插件来源无效")
    # 先校验来源再消费配对码：错误来源不得烧掉用户手里的码。
    # take_pair_code 读+比对+删除，同一个码只有一次成功，成功后码即清除。
    if not db.take_pair_code(req.token):
        raise HTTPException(403, "配对码无效或已被使用")
    db.save_settings({"extension_origin": origin})
    return {"ok": True, "origin": origin}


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


@app.get("/api/providers")
def list_providers():
    """固定服务商预设：只有公开路由信息，不含任何密钥或环境变量。"""
    return {"providers": providers.get_presets()}


def _models_url(api_base: str) -> str:
    base = (api_base or "").strip().rstrip("/")
    suffix = "/chat/completions"
    if base.endswith(suffix):
        base = base[:-len(suffix)]
    return base + "/models"


def _models_config(values: dict):
    """草稿优先，空值/掩码才回退已保存设置或环境变量。"""
    api_base = values.get("api_base", "")
    if not isinstance(api_base, str):
        raise HTTPException(400, "api_base 格式无效")
    api_base = api_base.strip()
    if not api_base:
        api_base = db.get_setting("api_base", "") or db.DEFAULT_SETTINGS["api_base"]
    if not isinstance(api_base, str):
        raise HTTPException(400, "api_base 格式无效")
    _validate_api_base(api_base)

    api_key = values.get("api_key", "")
    if not isinstance(api_key, str):
        raise HTTPException(400, "api_key 格式无效")
    api_key = api_key.strip()
    if api_key == "__CLEAR__":
        # 与 /settings/test* 的三态一致：已清除时不得回退已保存密钥，只允许环境变量兜底。
        api_key = os.environ.get("DEEPSEEK_API_KEY", "")
    elif not api_key or "***" in api_key:
        api_key = db.get_setting("api_key", "") or os.environ.get("DEEPSEEK_API_KEY", "")
    return api_base, api_key


def _models_timeout_error():
    return f"获取模型列表超时（{MODELS_TIMEOUT} 秒），请检查网络或 API 地址"


def _models_http_error(status: int):
    if status in (401, 403):
        return "API Key 无效或无权限，请在设置中检查后重试"
    if status == 404:
        return "该 API 地址不支持模型列表（404），请检查地址是否以 /v1 结尾"
    if status == 429:
        return "请求过于频繁（429），请稍后再试"
    if status >= 500:
        return f"服务商暂时不可用（{status}），请稍后重试"
    return f"获取模型列表失败（HTTP {status}），请检查 API 地址与密钥"


def _models_network_error(error):
    reason = getattr(error, "reason", error)
    text = str(reason).lower()
    if isinstance(reason, TimeoutError) or "timed out" in text or "timeout" in text:
        return _models_timeout_error()
    return "无法连接 API 地址，请检查网络与地址是否正确"


# 同源重定向实现统一收敛到 http_redirect；保留旧内部名称兼容既有调用与测试。
API_MAX_REDIRECTS = http_redirect.DEFAULT_MAX_REDIRECTS
_REDIRECT_CODES = http_redirect.REDIRECT_CODES
_RedirectRefused = http_redirect.RedirectRefused
_TooManyRedirects = http_redirect.TooManyRedirects
_url_origin = http_redirect.url_origin
_next_redirect_request = http_redirect.next_redirect_request
_open_same_origin = http_redirect.open_same_origin


def _read_models_payload(response):
    """最多读取 2MB；读取上限本身就是响应大小限制。"""
    try:
        body = response.read(MODELS_MAX_BYTES + 1)
    except TypeError:  # 兼容只接受无参 read() 的测试/第三方响应对象
        body = response.read()
    if not isinstance(body, (bytes, bytearray)):
        body = str(body).encode("utf-8")
    body = bytes(body)
    limit_mb = MODELS_MAX_BYTES // (1024 * 1024)
    if len(body) > MODELS_MAX_BYTES:
        raise ValueError(f"模型列表响应过大（超过 {limit_mb}MB），请更换 API 地址")
    return body


@app.post("/api/settings/models")
def list_models(req: SettingsReq | None = None):
    """用当前草稿请求 OpenAI 兼容的 /models；只返回列表，不写设置。"""
    values = dict(req.values or {}) if req else {}
    try:
        api_base, api_key = _models_config(values)
    except HTTPException as exc:
        return {"ok": False, "error": str(exc.detail)}
    if not api_key:
        return {"ok": False, "error": "未配置 API Key：请在设置中填写，或设置环境变量 DEEPSEEK_API_KEY"}

    request = urllib.request.Request(
        _models_url(api_base),
        headers={"Accept": "application/json"},
        method="GET",
    )
    # Authorization 只随第一跳发送：即使重定向处理出现异常，urllib 也不会把它
    # 复制到新请求；正常同源跳转由 http_redirect.open_same_origin 逐跳显式补回。
    request.add_unredirected_header("Authorization", f"Bearer {api_key}")
    try:
        response = http_redirect.open_same_origin(request, MODELS_TIMEOUT)
        try:
            body = _read_models_payload(response)
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
    except http_redirect.RedirectRefused:
        return {"ok": False, "error": "API 地址要求重定向到其他主机或降级协议，"
                                      "已拒绝发送 API Key；请直接填写最终 API 地址"}
    except http_redirect.TooManyRedirects:
        return {"ok": False, "error": f"API 地址重定向次数过多（超过 {API_MAX_REDIRECTS} 次），"
                                      "请直接填写最终 API 地址"}
    except urllib.error.HTTPError as exc:
        try:
            exc.read()
        except Exception:
            pass
        return {"ok": False, "error": _models_http_error(exc.code)}
    except TimeoutError:
        return {"ok": False, "error": _models_timeout_error()}
    except urllib.error.URLError as exc:
        return {"ok": False, "error": _models_network_error(exc)}
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception:
        return {"ok": False, "error": "获取模型列表失败，请检查 API 配置或稍后重试"}

    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {"ok": False, "error": "模型列表返回格式异常：不是有效 JSON"}
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return {"ok": False, "error": "模型列表返回格式异常：缺少 data 数组"}

    models = set()
    for item in data:
        model_id = item.get("id") if isinstance(item, dict) else item
        if not isinstance(model_id, str):
            continue
        model_id = model_id.strip()
        if model_id:
            models.add(model_id)
    ordered = sorted(models)[:MODELS_MAX_COUNT]
    return {"ok": True, "models": ordered, "count": len(ordered)}


def _validate_settings(vals: dict):
    """按 DEFAULT_SETTINGS 逐键校验，非法请求直接 400，且不会落库。"""
    for key in vals:
        if key in EXTENSION_CONTROL_SETTINGS:
            raise HTTPException(
                400, f"设置项 {key} 由插件配对流程管理，请在设置面板生成配对码后用插件配对")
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
    if vals.get("vision_api_base"):
        _validate_api_base(vals["vision_api_base"])
    if "asr_backend" in vals and vals["asr_backend"] not in ("local", "doubao"):
        raise HTTPException(400, "asr_backend 只能是 local 或 doubao")
    if "task_preset" in vals and vals["task_preset"] not in db.TASK_PRESET_KEYS:
        raise HTTPException(400, "task_preset 只能是固定预设或 custom")


def _draft_secret_values(values, keys):
    """按保存/模型列表的语义清理测试请求里的凭据草稿。

    空串与掩码表示“沿用已保存的凭据”，从草稿中移除后由解析层回退数据库；
    __CLEAR__ 表示“已清除”，单独返回，调用方不得再回退到已保存值。
    """
    cleaned = dict(values)
    cleared = set()
    for key in keys:
        if key not in cleaned or not isinstance(cleaned[key], str):
            continue
        value = cleaned[key]
        if value == "__CLEAR__":
            cleaned.pop(key)
            cleared.add(key)
        elif value.strip() == "" or "***" in value:
            cleaned.pop(key)
    return cleaned, cleared


def _merged_global_options(vals):
    """把请求里的四项字段合并到当前全局设置，得到最终会生效的组合。"""
    merged = _global_options()
    merged.update({key: bool(vals[key]) for key in db.OPTION_KEYS if key in vals})
    return merged


def _normalize_task_preset(vals):
    """保持 task_preset 与四项全局开关一致：预设展开为开关，开关反推预设。"""
    merged = _merged_global_options(vals)
    if any(key in vals for key in db.OPTION_KEYS):
        vals["task_preset"] = db.preset_for_options(merged)
    elif vals.get("task_preset") and vals["task_preset"] != "custom":
        vals.update(db.options_for_preset(vals["task_preset"]))


@app.put("/api/settings")
def put_settings(req: SettingsReq):
    """保存设置。逐键校验后写入；两个密钥支持 __CLEAR__ 清除、掩码回传不覆盖、空串不覆盖。"""
    vals = dict(req.values or {})
    _validate_settings(vals)
    touches_options = any(key in vals for key in db.OPTION_KEYS) or "task_preset" in vals
    # 只有本次请求真的触及四项开关/预设时才做组合校验：历史库里的非法组合
    # 仍应允许用户清除密钥或修改模型，而不是被永久锁死。
    with _SETTINGS_LOCK:
        if touches_options:
            _normalize_task_preset(vals)
            # 合并后的最终四项先校验再落库，非法组合不得产生任何部分写入。
            _validate_option_combination(_merged_global_options(vals))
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
def test_settings(req: SettingsReq | None = None):
    try:
        values = req.values if req else None
        if values is not None:
            _validate_settings(values)
            values, cleared = _draft_secret_values(values, ("api_key",))
            for key in cleared:
                values[key] = ""
        content, model, provider = llm_summary._call_llm([
            {"role": "user", "content": "只回复两个字：可用"}
        ], timeout=30, json_mode=False, config=values)
        return {"ok": True, "model": model, "reply": content[:40]}
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}


def _asr_conf_from_settings(overrides=None):
    """读取当前生效的 ASR 配置；测试时可使用未保存的草稿。

    环境变量 DOUBAO_API_KEY 的注入与真实执行共用 asr_backends 的同一实现，
    保证「测试通过」与「实际能跑」使用的是同一份凭据。
    """
    cfg = pipeline.load_config()
    conf = asr_config.resolve(cfg, overrides=overrides)
    import asr_backends
    return asr_backends._inject_cloud_key(conf)


@app.post("/api/settings/test-asr")
def test_asr(req: SettingsReq | None = None):
    """测试云端字幕转写配置是否可用：仅做鉴权与提交探测，不等待完整字幕转写。"""
    values = req.values if req else None
    if values is not None:
        _validate_settings(values)
        values, cleared = _draft_secret_values(values, ("asr_doubao_key",))
        for key in cleared:
            values[key] = ""
    conf = _asr_conf_from_settings(values)
    doubao = conf.get("doubao") or {}
    key = (doubao.get("api_key") or "").strip()
    if not key:
        return {"ok": False, "error": "未配置云端字幕转写 API Key（既无保存密钥，也无 DOUBAO_API_KEY 环境变量）"}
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
        return {"ok": True, "message": "云端字幕转写鉴权通过，已成功提交测试音频"}
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}
    finally:
        try:
            os.remove(path)
        except Exception:
            pass


@app.post("/api/settings/test-vision")
def test_vision(req: SettingsReq):
    values = req.values or {}
    _validate_settings(values)
    values, cleared = _draft_secret_values(values, ("vision_api_key",))
    key = values.get("vision_api_key") or ""
    if "vision_api_key" in cleared:
        key = ""                       # 已清除：不得回退已保存密钥，交给环境变量兜底
    elif not key:
        key = db.get_setting("vision_api_key", "")
    conf = {
        "api_base": values.get("vision_api_base") or db.get_setting("vision_api_base", ""),
        "model": values.get("vision_model") or db.get_setting("vision_model", "qwen3.8-omni-flash"),
        "api_key": key,
    }
    if not conf["api_base"]:
        return {"ok": False, "error": "请填写画面语义模型 API 地址"}
    _validate_api_base(conf["api_base"])
    try:
        reply, model = vision_understanding.test_connection(conf)
        return {"ok": True, "model": model, "reply": str(reply)[:80]}
    except Exception as e:
        return {"ok": False, "error": llm_summary.friendly_error(e)}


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
        raise HTTPException(400, "任务尚未完成，无法生成总结")
    # 缓存命中条件：成功、有内容、无上次失败记录，且字幕转写/画面文字/画面语义三通道的
    # 条目数与内容指纹都和当前结果一致（只比字幕转写段数会漏掉画面被重新处理
    # 改写的情况）。旧缓存缺指纹一律视为不可信；force=true 无条件重新生成。
    s = db.get_summary(vid)
    if not force and s and s.get("status") == "done" and s.get("overview") \
            and not s.get("error"):
        scoring = s.get("scoring") if isinstance(s.get("scoring"), dict) else {}
        tl = db.get_timeline(vid)
        cached_counts = (scoring.get("segments_total"), scoring.get("ocr_total"),
                         scoring.get("visual_total"))
        current_counts = (len(tl["segments"]), len(tl["ocr"]), len(tl.get("visual") or []))
        if scoring.get("input_digest") and cached_counts == current_counts \
                and scoring["input_digest"] == llm_summary.input_digest(tl):
            return s
    # 并发保护：同一 vid 正在生成时不再发起第二次 LLM 调用
    lock = llm_summary.summary_lock(vid)
    if not lock.acquire(blocking=False):
        raise HTTPException(409, "该视频的总结正在生成中，请稍候刷新")
    epoch = None
    try:
        if db.start_summary(vid, expected_epoch=int(v.get("result_epoch") or 0)) is None:
            # 检查状态后轮次已被推进（任务刚开始重处理/重建）：本次总结作废
            raise HTTPException(409, "该视频已开始新一轮处理，本次总结结果已作废，请刷新后重试")
        epoch = db.summary_attempt_epoch(vid)
        result = llm_summary.summarize(vid)
        # 总结期间任务被重处理/重建/删除：本次结果属于已作废的旧轮次，
        # 不能再当作当前结果返回（写入已被 save_summary 的轮次校验拒绝）
        _ensure_summary_round(vid, epoch)
        return result
    except HTTPException:
        raise
    except Exception as e:
        msg = llm_summary.friendly_error(e)
        # 手动生成失败也落库（与自动总结一致），刷新后仍能看到失败原因（step34 P2）
        db.save_summary(vid, {"status": "failed", "error": msg, "model": "", "provider": "",
                              "epoch": epoch})
        _ensure_summary_round(vid, epoch)
        raise HTTPException(500, msg)
    finally:
        lock.release()


def _ensure_summary_round(vid, epoch):
    """总结开始后结果轮次是否仍是本次尝试的那一轮；不是则以 409 明确作废。"""
    if epoch is None or db.result_epoch(vid) == epoch:
        return
    raise HTTPException(409, "该视频已开始新一轮处理，本次总结结果已作废，请刷新后重试")
