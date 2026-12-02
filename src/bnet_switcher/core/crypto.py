import ctypes
import os
from ctypes import wintypes


class CryptoError(RuntimeError):
    pass


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _transform(data: bytes, protect: bool) -> bytes:
    if not data:
        return b""
    if os.name != "nt":
        raise CryptoError("Windows DPAPI is only available on Windows")
    raw = (ctypes.c_byte * len(data)).from_buffer_copy(data)
    source = _Blob(len(data), ctypes.cast(raw, ctypes.POINTER(ctypes.c_byte)))
    result = _Blob()
    api = ctypes.windll.crypt32
    if protect:
        ok = api.CryptProtectData(ctypes.byref(source), None, None, None, None, 0, ctypes.byref(result))
    else:
        ok = api.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 0, ctypes.byref(result))
    if not ok:
        raise CryptoError("DPAPI operation failed")
    try:
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(result.pbData)


def protect_bytes(data: bytes) -> bytes:
    return _transform(data, True)


def unprotect_bytes(data: bytes) -> bytes:
    return _transform(data, False)


def protect_str(value: str) -> bytes:
    return protect_bytes(value.encode("utf-8"))


def unprotect_str(value: bytes) -> str:
    return unprotect_bytes(value).decode("utf-8")


protect = protect_bytes
unprotect = unprotect_bytes
