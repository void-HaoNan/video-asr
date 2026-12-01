# -*- coding: utf-8 -*-
"""测试包入口：进程级离线守卫。

项目测试必须完全离线。本模块在收集测试模块前安装守卫：指向非本机地址的
套接字连接与 DNS 解析会在真正联网前失败，错误信息统一包含“离线测试禁止外网”。
漏 mock 的真实外呼因此会立即暴露，而不是悄悄访问外网。
"""
import atexit
import socket
import sys

OFFLINE_ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
OFFLINE_ERROR = "离线测试禁止外网"
OFFLINE_GUARD_INSTALLED = False

_MAX_ATTEMPTS = 200
_blocked = []
_originals = {}


def is_allowed_host(host):
    if host is None:
        return False
    return str(host).strip().strip("[]").lower() in OFFLINE_ALLOWED_HOSTS


def blocked_attempts():
    return tuple(_blocked)


def reset_blocked_attempts():
    _blocked.clear()


def _target(address):
    if isinstance(address, tuple) and len(address) >= 2:
        return f"{address[0]}:{address[1]}"
    return str(address)


def _host_of(address):
    if isinstance(address, tuple) and address:
        return address[0]
    return None


def _note(kind, target):
    if len(_blocked) < _MAX_ATTEMPTS:
        _blocked.append((kind, target))


def _offline_error(action, address):
    return OSError(f"{OFFLINE_ERROR}：拒绝{action} {_target(address)}")


def _dns_error(host):
    return socket.gaierror(socket.EAI_NONAME, f"{OFFLINE_ERROR}：拒绝解析 {host}")


def _is_inet(sock):
    return sock.family in (socket.AF_INET, socket.AF_INET6)


def _guarded_create_connection(address, *args, **kwargs):
    if not is_allowed_host(_host_of(address)):
        _note("create_connection", _target(address))
        raise _offline_error("连接", address)
    return _originals["create_connection"](address, *args, **kwargs)


def _guarded_connect(self, address):
    if _is_inet(self) and not is_allowed_host(_host_of(address)):
        _note("connect", _target(address))
        raise _offline_error("连接", address)
    return _originals["connect"](self, address)


def _guarded_connect_ex(self, address):
    if _is_inet(self) and not is_allowed_host(_host_of(address)):
        _note("connect_ex", _target(address))
        raise _offline_error("连接", address)
    return _originals["connect_ex"](self, address)


def _guarded_getaddrinfo(host, port, *args, **kwargs):
    if host is not None and not is_allowed_host(host):
        _note("getaddrinfo", f"{host}:{port}")
        raise _dns_error(host)
    return _originals["getaddrinfo"](host, port, *args, **kwargs)


def _guarded_gethostbyname(host):
    if not is_allowed_host(host):
        _note("gethostbyname", str(host))
        raise _dns_error(host)
    return _originals["gethostbyname"](host)


def _guarded_gethostbyname_ex(host):
    if not is_allowed_host(host):
        _note("gethostbyname_ex", str(host))
        raise _dns_error(host)
    return _originals["gethostbyname_ex"](host)


def _report():
    if not _blocked:
        return
    print(f"[offline-guard] 拦截 {len(_blocked)} 次测试外网尝试：", file=sys.stderr)
    for kind, target in _blocked:
        print(f"[offline-guard]   {kind} {target}", file=sys.stderr)


def install():
    global OFFLINE_GUARD_INSTALLED
    if OFFLINE_GUARD_INSTALLED:
        return
    _originals.update({
        "create_connection": socket.create_connection,
        "connect": socket.socket.connect,
        "connect_ex": socket.socket.connect_ex,
        "getaddrinfo": socket.getaddrinfo,
        "gethostbyname": socket.gethostbyname,
        "gethostbyname_ex": socket.gethostbyname_ex,
    })
    socket.create_connection = _guarded_create_connection
    socket.socket.connect = _guarded_connect
    socket.socket.connect_ex = _guarded_connect_ex
    socket.getaddrinfo = _guarded_getaddrinfo
    socket.gethostbyname = _guarded_gethostbyname
    socket.gethostbyname_ex = _guarded_gethostbyname_ex
    OFFLINE_GUARD_INSTALLED = True
    atexit.register(_report)


install()
