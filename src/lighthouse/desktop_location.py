from __future__ import annotations

import ctypes
from ctypes import wintypes
from pathlib import Path
import sys
from uuid import UUID


class _GUID(ctypes.Structure):
    _fields_ = [
        ("data1", ctypes.c_uint32),
        ("data2", ctypes.c_uint16),
        ("data3", ctypes.c_uint16),
        ("data4", ctypes.c_ubyte * 8),
    ]


_DESKTOP_FOLDER_ID = _GUID.from_buffer_copy(UUID("B4BFCC3A-DB2C-424C-B029-7FE99A87C641").bytes_le)
_COINIT_APARTMENTTHREADED = 0x2
_RPC_E_CHANGED_MODE = ctypes.c_int32(0x80010106).value


def _windows_desktop_path() -> Path | None:
    get_folder = ctypes.WinDLL("shell32").SHGetKnownFolderPath
    get_folder.argtypes = (
        ctypes.POINTER(_GUID),
        wintypes.DWORD,
        wintypes.HANDLE,
        ctypes.POINTER(ctypes.c_void_p),
    )
    get_folder.restype = ctypes.c_int32
    ole32 = ctypes.WinDLL("ole32")
    initialize_com = ole32.CoInitializeEx
    initialize_com.argtypes = (ctypes.c_void_p, wintypes.DWORD)
    initialize_com.restype = ctypes.c_int32
    uninitialize_com = ole32.CoUninitialize
    uninitialize_com.argtypes = ()
    uninitialize_com.restype = None
    free_folder = ole32.CoTaskMemFree
    free_folder.argtypes = (ctypes.c_void_p,)
    free_folder.restype = None

    initialized = initialize_com(None, _COINIT_APARTMENTTHREADED)
    # RPC_E_CHANGED_MODE leaves the calling thread's existing COM apartment active.
    if initialized < 0 and initialized != _RPC_E_CHANGED_MODE:
        return None
    folder = ctypes.c_void_p()
    try:
        # Zero flags request the current location, including any redirection.
        result = get_folder(ctypes.byref(_DESKTOP_FOLDER_ID), 0, None, ctypes.byref(folder))
        if result == 0 and folder.value:
            return Path(ctypes.wstring_at(folder.value))
        return None
    finally:
        try:
            if folder.value:
                free_folder(folder)
        finally:
            if initialized >= 0:
                uninitialize_com()


def local_desktop_path() -> Path | None:
    """Return the current user's existing Desktop directory when discoverable."""
    try:
        if sys.platform == "win32":
            desktop = _windows_desktop_path()
        elif sys.platform == "darwin":
            desktop = Path.home() / "Desktop"
        else:
            return None
        if desktop is None or not desktop.is_absolute():
            return None
        resolved = desktop.resolve(strict=True)
        return resolved if resolved.is_dir() else None
    except (OSError, RuntimeError):
        return None
