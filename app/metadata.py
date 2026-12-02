# -*- coding: utf-8 -*-
"""分享链接清洗与元数据解析。

目标：把「一段分享文案」变成可直接入库的规范链接、标题、标签、封面地址。
本地完成，不把用户链接发给第三方解析站；yt-dlp 不可用时自动降级为文案解析。
"""
import io
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import urllib.parse
import urllib.request
import urllib.error

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable

URL_RE = re.compile(
    r"https?://[^\s\u2e80-\u2eff\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf"
    r"\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef，。；、）)\]}\"']+",
    re.I,
)
HASHTAG_RE = re.compile(r"#([^\s#，。；、）)\]}\"']{1,32})")
TRACK_PREFIXES = ("utm_", "spm_", "share_", "ref_", "from_", "hs_")
DROP_KEYS = {
    "vd_source", "spm_id_from", "share_source", "share_mid", "share_plat",
    "share_session_id", "share_tag", "share_times", "unique_k", "u_code",
    "buvid", "buvid_v2", "buvid_v3", "buvid_fp", "timestamp", "ts", "seid",
    "from_source", "source", "scene", "goto", "click_id", "log_id", "msToken",
    "X-Bogus", "verifyFp", "s_v_web_id", "a_bogus", "webid", "wid",
}
KEEP_KEYS = {"v", "t", "list", "bvid", "avid", "modal_id", "video_id", "id"}
# B站视频路径已含 BV/av 时，查询串里的身份参数会制造同一视频的第二个 source。
BILIBILI_PLAY_KEYS = ("p", "t")
BILIBILI_VIDEO_PATH_RE = re.compile(r"^/video/(BV[0-9A-Za-z]{10}|av\d+)(?:/|$)", re.I)
BILIBILI_BV_RE = re.compile(r"^BV[0-9A-Za-z]{10}$", re.I)
PLATFORM_RULES = (
    ("douyin", ("douyin.com", "iesdouyin.com")),
    ("bilibili", ("bilibili.com", "b23.tv", "bili2233.cn")),
    ("youtube", ("youtube.com", "youtu.be", "youtube-nocookie.com")),
)
NOISE_TITLE = re.compile(
    r"[\s\-—_|｜:：]*("
    r"抖音|哔哩哔哩|bilibili|b站|YouTube|快手|小红书|微博|西瓜视频"
    r"|超清|高清|完整版|原视频"
    r")[\s\-—_|｜:：]*", re.I)
# 分享模板噪声只在分享文案里清理，且要求是独立片段，避免误删
# 「手机如何复制链接到剪贴板」这类正常标题中的「复制链接/复制此链接」。
SHARE_NOISE_RE = re.compile(
    r"(?<![^\s\-—_|｜:：，,。；、])("
    r"复制此链接"
    r"|复制链接[，,、\s]*打开[^\s，。；、]{0,8}"
    r"|复制打开[^\s，。；、]{0,8}"
    r"|打开抖音[^\s，。；、]{0,6}"
    r"|打开APP"
    r"|长按复制"
    r"|已分享"
    r")[\s\-—_|｜:：，,。；、]*", re.I)
GENERIC_TAGS = {"热点", "热门", "推荐", "视频", "分享", "日常", "搞笑", "精选", "原创"}
DOUYIN_METRIC_PREFIX = re.compile(
    r"^(?:\d+(?:\.\d+)?\s+[A-Za-z]\s+)?"
    r"\d{1,2}/\d{1,2}\s*[·•:]?\s*\d{1,2}(?:am|pm)\s+[A-Za-z]+:/\s*", re.I)


def _hostname(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        host = urllib.parse.urlsplit(raw if "://" in raw else "//" + raw).hostname or ""
    except ValueError:
        return ""
    return host.rstrip(".").lower()


def _host_matches(host: str, suffixes) -> bool:
    return any(host == suffix or host.endswith("." + suffix) for suffix in suffixes)


def detect_platform(url: str) -> str:
    if os.path.isfile(url or ""):
        return "local"
    host = _hostname(url)
    for name, keys in PLATFORM_RULES:
        if _host_matches(host, keys):
            return name
    return "generic"


def _clean_hashtag(tag: str) -> str:
    tag = re.sub(r"\s+", "", tag or "").strip("# .,;:!?，。；：！？")
    if not tag or tag.lower() in GENERIC_TAGS or len(tag) > 30:
        return ""
    return tag


def clean_title(title: str) -> str:
    """去掉标题里的平台尾巴、重复空白与冗余符号。"""
    s = re.sub(r"\s+", " ", (title or "")).strip()
    s = DOUYIN_METRIC_PREFIX.sub("", s)
    s = HASHTAG_RE.sub(" ", s)
    s = NOISE_TITLE.sub(" ", s)
    s = re.sub(r"\s*[-—_|｜]{2,}\s*", " ", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" -—_|｜:：,，.。;；、")
    return s[:120]


SHARE_CONTEXT_MARKERS = (
    "复制此链接", "复制这段内容",
    "来自哔哩哔哩", "来自bilibili", "来自B站", "打开哔哩哔哩", "打开B站",
    "来自YouTube", "打开YouTube", "Watch on YouTube",
    "来自抖音", "打开抖音", "打开Dou音",
)
_SHARE_CONTEXT_BEFORE = re.compile(
    r"(?:" + "|".join(re.escape(marker) for marker in SHARE_CONTEXT_MARKERS) +
    r")[\s:：，,。；;、\-—_|｜]*$", re.I)
_SHARE_CONTEXT_AFTER = re.compile(
    r"^[\s:：，,。；;、\-—_|｜]*(?:" +
    "|".join(re.escape(marker) for marker in SHARE_CONTEXT_MARKERS) + r")", re.I)


def _share_context_url(text, urls):
    """按固定分享提示与链接的紧邻关系选择视频链接，不按平台优先级猜测。"""
    for match in URL_RE.finditer(text):
        before = text[max(0, match.start() - 48):match.start()]
        after = text[match.end():match.end() + 48]
        if _SHARE_CONTEXT_BEFORE.search(before) or _SHARE_CONTEXT_AFTER.match(after):
            return match.group(0)
    return ""


def clean_share_text(raw: str) -> dict:
    """从整段分享文案里拆出链接、可读标题和 #标签。"""
    text = raw or ""
    urls = URL_RE.findall(text)
    url = _share_context_url(text, urls) or (urls[0] if urls else "")
    url = url.rstrip(".,;:!?，。；：！？）)]}】") if url else ""
    tags = []
    for t in HASHTAG_RE.findall(text):
        t = _clean_hashtag(t)
        if t and t not in tags:
            tags.append(t)
        if len(tags) >= 12:
            break
    # 去掉 URL、@账号、话题后，剩余部分通常就是分享文案里的标题
    body = URL_RE.sub(" ", text)
    body = re.sub(r"@[^\s，。；、]{1,30}", " ", body)
    body = HASHTAG_RE.sub(" ", body)
    body = re.sub(r"https?://\S+", " ", body)
    body = SHARE_NOISE_RE.sub(" ", body)
    body = clean_title(body)
    if len(body) < 2:
        body = ""
    return {"url": url, "title": body, "tags": tags}


def _filtered_query(url: str, extra_keep=()) -> list:
    q = urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query, keep_blank_values=False)
    out = []
    for k, v in q:
        low = k.lower()
        if low in DROP_KEYS or low.startswith(TRACK_PREFIXES):
            continue
        if low.startswith("share") or low.endswith("_source") or low.startswith("from"):
            continue
        if k in KEEP_KEYS or k in extra_keep:
            out.append((k, v))
    return out


def _bilibili_search_page(parts, host: str) -> bool:
    """B站搜索页不是视频，Python 侧与插件一致返回空。"""
    path = parts.path or ""
    return host.startswith("search.") or path == "/search" or path.startswith("/search/")


def _bilibili_video_id(parts, host: str) -> str:
    """只从视频路径或结构化 bvid/aid 参数取身份，避免搜索页里的 BV 字样被当成视频。"""
    path = parts.path or ""
    if _bilibili_search_page(parts, host):
        return ""
    match = BILIBILI_VIDEO_PATH_RE.match(path)
    if match:
        raw = match.group(1)
        return ("BV" if raw[:2].lower() == "bv" else "av") + raw[2:]
    query = urllib.parse.parse_qs(parts.query, keep_blank_values=False)
    bvid = (query.get("bvid") or [""])[0].strip()
    if BILIBILI_BV_RE.match(bvid):
        return "BV" + bvid[2:]
    for key in ("avid", "aid"):
        value = (query.get(key) or [""])[0].strip()
        if value.isdigit():
            return "av" + value
    return ""


def _bilibili_play_query(url: str) -> str:
    query = urllib.parse.parse_qsl(
        urllib.parse.urlsplit(url).query, keep_blank_values=False)
    return urllib.parse.urlencode(
        [(key, value) for key, value in query if key in BILIBILI_PLAY_KEYS])


def bilibili_identity(url: str):
    """B 站视频的精确身份 (BV/av 号, 分P)；非 B 站或无法识别时返回 None。

    只认视频路径或 bvid/avid/aid 参数，旧版 source 里的 id/v/list/avid 等
    附属参数不会改变身份，也不会把搜索页里的 BV 字样当成视频。
    """
    try:
        parts = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        return None
    if detect_platform(url) != "bilibili":
        return None
    video_id = _bilibili_video_id(parts, _hostname(url))
    if not video_id:
        return None
    query = urllib.parse.parse_qs(parts.query, keep_blank_values=False)
    part = (query.get("p") or [""])[0].strip()
    if not part.isdigit() or int(part) < 1:
        part = "1"
    else:
        part = str(int(part))       # p=01 与 p=1 是同一分P
    return video_id, part


def normalize_url(raw: str) -> str:
    """去掉追踪参数，按平台重建规范链接；不改动能定位视频的核心参数。"""
    url = (raw or "").strip()
    if not url.startswith(("http://", "https://")):
        return url
    parts = urllib.parse.urlsplit(url)
    netloc = parts.netloc.lower()
    host = _hostname(url)
    path = parts.path.rstrip("/")

    if _host_matches(host, ("youtu.be",)):
        vid = path.strip("/").split("/")[0]
        return f"https://www.youtube.com/watch?v={vid}" if vid else url
    if _host_matches(host, ("youtube.com", "youtube-nocookie.com")):
        q = dict(_filtered_query(url))
        if not q.get("v"):
            m = re.search(r"/(?:embed|shorts|live)/([A-Za-z0-9_\-]{6,})", path)
            if m:
                q["v"] = m.group(1)
        if q.get("v"):
            return "https://www.youtube.com/watch?v=" + q["v"]
        return urllib.parse.urlunsplit(("https", "www.youtube.com", path, urllib.parse.urlencode(q), ""))

    if _host_matches(host, ("b23.tv", "bili2233.cn")):
        # 短链交给 yt-dlp / 浏览器按重定向处理，这里先剥掉追踪参数
        return urllib.parse.urlunsplit(("https", host, path, "", ""))
    if _host_matches(host, ("bilibili.com",)):
        if _bilibili_search_page(parts, host):
            return ""
        vid = _bilibili_video_id(parts, host)
        if vid:
            q = _bilibili_play_query(url)
            return "https://www.bilibili.com/video/" + vid + ("?" + q if q else "")
        q = urllib.parse.urlencode(_filtered_query(url, extra_keep=("p",)))
        return urllib.parse.urlunsplit(("https", host, path, q, ""))

    if _host_matches(host, ("douyin.com", "iesdouyin.com")):
        q = dict(urllib.parse.parse_qsl(parts.query))
        vid = q.get("modal_id") or q.get("video_id") or q.get("aweme_id")
        if vid:
            return "https://www.douyin.com/video/" + str(vid).strip("/")
        m = re.search(r"/video/(\d+)", path)
        if m:
            return "https://www.douyin.com/video/" + m.group(1)
        if host == "v.douyin.com":
            q2 = urllib.parse.urlencode(_filtered_query(url))
            return urllib.parse.urlunsplit(("https", host, path, q2, ""))
        q2 = urllib.parse.urlencode(_filtered_query(url))
        return urllib.parse.urlunsplit(("https", "www.douyin.com", path, q2, ""))

    q = urllib.parse.urlencode(_filtered_query(url))
    return urllib.parse.urlunsplit((parts.scheme or "https", netloc, path, q, ""))


def yt_dlp_exe():
    """yt-dlp 可执行文件：优先项目自带，其次系统 PATH。第2批-2：pipeline 也复用此实现。"""
    exe = os.path.join(os.path.dirname(PY), "yt-dlp.exe")
    if os.path.isfile(exe):
        return exe
    return shutil.which("yt-dlp")


def _parse_info(info: dict, share: dict, canonical: str) -> dict:
    """把 yt-dlp info 与分享文案合并，文案优先保留人类可读的标题/标签。"""
    title = clean_title(info.get("title") or "") or share["title"] or os.path.basename(canonical)
    tags = []
    for t in list(share["tags"]) + [str(x) for x in (info.get("tags") or []) if x]:
        t = _clean_hashtag(t)
        if t and t not in tags:
            tags.append(t)
        if len(tags) >= 12:
            break
    thumb = info.get("thumbnail") or ""
    if not thumb:
        thumbs = [x for x in (info.get("thumbnails") or []) if isinstance(x, dict) and x.get("url")]
        if thumbs:
            thumb = thumbs[-1]["url"]
    duration = info.get("duration") or 0
    try:
        duration = float(duration)
    except Exception:
        duration = 0.0
    return {
        "source": canonical,
        "platform": detect_platform(canonical),
        "title": title[:120],
        "author": str(info.get("uploader") or info.get("channel") or "").strip()[:80],
        "tags": tags,
        "thumbnail_url": thumb,
        "duration": duration,
    }


def parse(raw: str, timeout: int = 25) -> dict:
    """解析分享文案/链接；任何异常都降级为「文案 + 规范链接」，不阻断导入。"""
    share = clean_share_text(raw)
    canonical = normalize_url(share["url"] or raw.strip())
    result = {
        "source": canonical,
        "platform": detect_platform(canonical),
        "title": (share["title"] or os.path.basename(canonical))[:120],
        "author": "",
        "tags": share["tags"],
        "thumbnail_url": "",
        "duration": 0.0,
    }
    if not canonical.startswith(("http://", "https://")):
        return result
    exe = yt_dlp_exe()
    if not exe:
        return result
    try:
        p = subprocess.run(
            [exe, "-J", "--no-playlist", "--skip-download", "--no-warnings", canonical],
            capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=timeout,
        )
        if p.returncode == 0 and p.stdout.strip().startswith("{"):
            info = json.loads(p.stdout)
            merged = _parse_info(info, share, canonical)
            # 文案里没有标题时采用平台标题；有标题时保留用户分享文案的可读标题
            if not share["title"]:
                result.update(merged)
            else:
                result.update(merged)
                result["title"] = share["title"][:120]
            result["source"] = canonical
    except Exception:
        pass
    return result


THUMBNAIL_MAX_BYTES = 5 * 1024 * 1024
THUMBNAIL_TIMEOUT = 12
THUMBNAIL_MAX_REDIRECTS = 3


def _ip_is_public(ip):
    return not (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified)


def _host_is_public(host):
    """拒绝回环、私网、链路本地、保留与组播地址；解析失败一律拒绝。"""
    if not host or host.lower() in ("localhost", "localhost.localdomain"):
        return False
    try:
        return _ip_is_public(ipaddress.ip_address(host))
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError, OSError):
        return False
    if not infos:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if not _ip_is_public(ip):
            return False
    return True


def _thumbnail_url_allowed(url):
    """封面 URL 只允许 http(s)、默认/80/443 端口、公网主机，且不得带用户信息。"""
    try:
        parts = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    if parts.username or parts.password:
        return False
    try:
        port = parts.port
    except ValueError:
        return False
    if port not in (None, 80, 443):
        return False
    return _host_is_public(parts.hostname or "")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """手动跟随重定向，每一跳都重新校验目标，避免被 302 带去内网。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_thumbnail(url):
    """只抓取公网图片；最多 3 跳，每跳先校验再请求。"""
    current = url
    opener = urllib.request.build_opener(_NoRedirect)
    for _ in range(THUMBNAIL_MAX_REDIRECTS + 1):
        if not _thumbnail_url_allowed(current):
            raise ValueError("封面地址不在允许范围")
        req = urllib.request.Request(current, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36",
            "Referer": "https://www.bilibili.com/",
        })
        try:
            response = opener.open(req, timeout=THUMBNAIL_TIMEOUT)
        except urllib.error.HTTPError as exc:
            location = (exc.headers or {}).get("Location")
            if exc.code in (301, 302, 303, 307, 308) and location:
                current = urllib.parse.urljoin(current, location)
                continue
            raise
        final_url = response.geturl()
        if not _thumbnail_url_allowed(final_url):
            response.close()
            raise ValueError("封面重定向到不允许的地址")
        return response
    raise ValueError("封面重定向次数过多")


def download_thumbnail(url: str, workdir: str) -> str:
    """把封面落到本地，返回相对项目根目录的路径；失败返回空串。

    安全边界：只抓公网 http(s) 图片、限制 5MB、校验 Content-Type 并用
    Pillow 重新编码为 JPEG，绝不把远端返回的任意字节直接写进工作目录。
    """
    if not url or not str(url).startswith(("http://", "https://")):
        return ""
    try:
        os.makedirs(workdir, exist_ok=True)
        response = _open_thumbnail(str(url).strip())
        try:
            content_type = (response.headers.get("Content-Type") or "").lower()
            if not content_type.startswith("image/"):
                return ""
            data = response.read(THUMBNAIL_MAX_BYTES + 1)
            if not data or len(data) > THUMBNAIL_MAX_BYTES:
                return ""
        finally:
            response.close()
        from PIL import Image
        with Image.open(io.BytesIO(data)) as image:
            image.verify()
        with Image.open(io.BytesIO(data)) as image:
            image = image.convert("RGB")
            image.thumbnail((640, 640))
            path = os.path.join(workdir, "cover.jpg")
            image.save(path, "JPEG", quality=85)
        return os.path.relpath(path, BASE).replace("\\", "/")
    except Exception:
        return ""


def cover_from_video(video_path: str, workdir: str, duration: float = 0) -> str:
    """没有网络封面时，从成片抽一帧做封面。"""
    try:
        os.makedirs(workdir, exist_ok=True)
        out = os.path.join(workdir, "cover.jpg")
        at = min(10.0, max(0.5, (duration or 0) / 10))
        p = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", str(at),
             "-i", video_path, "-frames:v", "1", "-vf", "scale=320:-2", out],
            capture_output=True, timeout=60,
        )
        if p.returncode == 0 and os.path.isfile(out) and os.path.getsize(out) > 1024:
            return os.path.relpath(out, BASE).replace("\\", "/")
    except Exception:
        pass
    return ""
