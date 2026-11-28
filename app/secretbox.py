# -*- coding: utf-8 -*-
"""API 密钥本地加密存储。

Windows 下使用 DPAPI（CryptProtectData / CryptUnprotectData），密文与当前
用户账户绑定，拷走数据库文件也无法直接解密。非 Windows 或 DPAPI 不可用时
降级为明文存储（功能优先），但会在返回值上不加前缀，便于识别。

存储格式：dpapi:v1:<base64(DPAPI blob)>
"""
import base64
import ctypes
import logging
import sys
from ctypes import wintypes

logger = logging.getLogger("secretbox")

_PREFIX = "dpapi:v1:"

_dll = None
_k32 = None

if sys.platform == "win32":
    try:
        class _DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD),
                        ("pbData", ctypes.POINTER(ctypes.c_byte))]

        _dll = ctypes.WinDLL("crypt32", use_last_error=True)
        _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        _dll.CryptProtectData.argtypes = [
            ctypes.POINTER(_DATA_BLOB), wintypes.LPCWSTR,
            ctypes.POINTER(_DATA_BLOB), wintypes.LPVOID, wintypes.LPVOID,
            wintypes.DWORD, ctypes.POINTER(_DATA_BLOB)]
        _dll.CryptProtectData.restype = wintypes.BOOL

        _dll.CryptUnprotectData.argtypes = [
            ctypes.POINTER(_DATA_BLOB), ctypes.POINTER(wintypes.LPWSTR),
            ctypes.POINTER(_DATA_BLOB), wintypes.LPVOID, wintypes.LPVOID,
            wintypes.DWORD, ctypes.POINTER(_DATA_BLOB)]
        _dll.CryptUnprotectData.restype = wintypes.BOOL

        _k32.LocalFree.argtypes = [wintypes.HLOCAL]
        _k32.LocalFree.restype = wintypes.HLOCAL
    except Exception:
        _dll = None
        _k32 = None


def available():
    """当前平台是否具备 DPAPI 加密能力。"""
    return _dll is not None


def seal(plain: str) -> str:
    """加密明文；DPAPI 不可用或加密失败时拒绝保存，绝不退回明文。"""
    if not plain:
        return plain
    if not available():
        raise RuntimeError("Windows DPAPI 不可用，已拒绝保存明文密钥")
    raw = plain.encode("utf-8")
    buf = ctypes.create_string_buffer(raw)  # 保活到系统调用结束
    src = _DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    dst = _DATA_BLOB()
    ok = _dll.CryptProtectData(
        ctypes.byref(src), "video-asr api key", None, None, None, 0,
        ctypes.byref(dst))
    if not ok:
        raise RuntimeError("Windows DPAPI 加密失败，已拒绝保存明文密钥")
    try:
        out = ctypes.string_at(dst.pbData, dst.cbData)
    finally:
        _k32.LocalFree(dst.pbData)
    return _PREFIX + base64.b64encode(out).decode("ascii")


def unseal(stored: str) -> str:
    """解密存储值；非本模块的密文原样返回，损坏的密文返回空串。

    历史脏数据可能把密钥存成非字符串，这里兜底忽略并记 warning，避免
    get_settings 永久 500；warning 不含任何密文内容。
    """
    if not isinstance(stored, str):
        logger.warning("unseal 收到非字符串密文，已忽略")
        return ""
    if not stored:
        return stored
    if not stored.startswith(_PREFIX):
        return stored
    if not available():
        logger.warning("DPAPI 不可用，密文密钥已忽略")
        return ""
    try:
        raw = base64.b64decode(stored[len(_PREFIX):])
        buf = ctypes.create_string_buffer(raw)
        src = _DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
        dst = _DATA_BLOB()
        ok = _dll.CryptUnprotectData(
            ctypes.byref(src), None, None, None, None, 0, ctypes.byref(dst))
        if not ok:
            return ""
        try:
            return ctypes.string_at(dst.pbData, dst.cbData).decode("utf-8")
        finally:
            _k32.LocalFree(dst.pbData)
    except Exception:
        return ""
