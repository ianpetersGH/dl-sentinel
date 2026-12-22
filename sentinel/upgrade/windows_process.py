"""Read a process image without starting PowerShell or a WMI provider."""

import ctypes
from ctypes import wintypes

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
MAX_IMAGE_CHARS = 32768


def _kernel32():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    return kernel


def image_path(pid):
    """Win32 image path, or None if the process cannot be identified.

    QueryFullProcessImageNameW supports limited-query access and returns a
    Unicode Win32 path with flags=0. A fixed maximum buffer fails closed if
    insufficient. This read grants neither termination nor inherited access.
    """
    pid = int(pid)
    if not 0 < pid <= 0xFFFFFFFF:
        return None
    kernel = _kernel32()
    handle = kernel.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        buffer = ctypes.create_unicode_buffer(MAX_IMAGE_CHARS)
        size = wintypes.DWORD(len(buffer))
        if not kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return None
        if not 0 < size.value < len(buffer):
            return None
        return buffer[:size.value]
    finally:
        kernel.CloseHandle(handle)
