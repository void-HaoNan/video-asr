# -*- coding: utf-8 -*-
"""同源 HTTP 请求：手动跟随重定向，拒绝跨 scheme/host/port 与协议降级。

urllib 默认处理器会把 Authorization 等凭据复制到任意重定向目标。这里先把
redirect_dict 灌满，让库内任何 3xx 直接抛 HTTPError，再由本模块逐跳校验
原点后显式构造下一跳请求，凭据因此只会留在同源请求上。
"""
import urllib.error
import urllib.parse
import urllib.request

REDIRECT_CODES = {301, 302, 303, 307, 308}
DEFAULT_MAX_REDIRECTS = 3


class RedirectRefused(Exception):
    """重定向目标跨主机或降级协议：拒绝把凭据带过去。"""

    def __init__(self, target):
        super().__init__(target)
        self.target = target


class TooManyRedirects(Exception):
    """同源重定向超过固定上限。"""


def url_origin(url):
    """(scheme, host, port) 统一原点；畸形 URL 返回 None。"""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host, port


def _close_quietly(response):
    close = getattr(response, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _block_auto_redirect(request):
    """禁止 urllib 自动跟随重定向；逐跳同源校验由 open_same_origin 完成。"""
    request.redirect_dict = {f"blocked-redirect-{i}": 1 for i in range(10)}
    return request


def next_redirect_request(request, target, code):
    """按 3xx 语义重建下一跳请求；只有显式校验过的同源目标才会走到这里。"""
    method = request.get_method()
    data = request.data
    if code == 303 or (code in (301, 302) and method == "POST"):
        method, data = "GET", None
    # Host 由 urllib 按新目标重新生成；改成 GET 后旧 body 的头部（包括 urllib
    # 塞进 unredirected_hdrs 的 Content-Length）必须一并丢掉，否则对端会等一个
    # 永远不会发送的 body。
    drop = {"host"}
    if data is None:
        drop.update(("content-type", "content-length", "transfer-encoding"))
    headers = {
        key: value for key, value in request.headers.items()
        if key.lower() not in drop
    }
    follow = urllib.request.Request(target, data=data, headers=headers, method=method)
    for key, value in request.unredirected_hdrs.items():
        if key.lower() not in drop:
            follow.add_unredirected_header(key, value)
    return follow


def open_same_origin(request, timeout, max_redirects=DEFAULT_MAX_REDIRECTS):
    """手动跟随同源重定向，跨主机/端口/协议降级立即拒绝。

    正常返回 urlopen 的 response（调用方负责关闭）；非重定向的 HTTPError
    原样上抛，继续由调用方按既有错误类型处理。
    """
    origin = url_origin(request.full_url)
    current = request
    for _ in range(max_redirects + 1):
        try:
            return urllib.request.urlopen(
                _block_auto_redirect(current), timeout=timeout)
        except urllib.error.HTTPError as exc:
            try:
                location = (exc.headers or {}).get("Location") or ""
            except Exception:
                location = ""
            if exc.code not in REDIRECT_CODES or not location:
                raise
            target = urllib.parse.urljoin(current.full_url, location)
            if origin is None or url_origin(target) != origin:
                _close_quietly(exc)
                raise RedirectRefused(target)
            _close_quietly(exc)
            current = next_redirect_request(current, target, exc.code)
    raise TooManyRedirects()
