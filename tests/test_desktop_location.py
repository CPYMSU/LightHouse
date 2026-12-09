from __future__ import annotations

import ctypes
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from lighthouse import desktop_location


def test_windows_uses_redirected_desktop_folder(tmp_path, monkeypatch):
    redirected = tmp_path / "OneDrive - Test" / "Desktop"
    redirected.mkdir(parents=True)
    monkeypatch.setattr(desktop_location, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(desktop_location, "_windows_desktop_path", lambda: redirected)
    monkeypatch.setattr(Path, "home", lambda: pytest.fail("guessed user's Desktop"))
    assert desktop_location.local_desktop_path() == redirected.resolve()


@pytest.mark.parametrize("folder", [None, Path("Desktop"), Path(__file__).resolve()])
def test_windows_ignores_missing_relative_or_non_directory_results(folder, monkeypatch):
    monkeypatch.setattr(desktop_location, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(desktop_location, "_windows_desktop_path", lambda: folder)
    monkeypatch.setattr(Path, "home", lambda: pytest.fail("guessed user's Desktop"))
    assert desktop_location.local_desktop_path() is None


@pytest.mark.parametrize(
    ("com_status", "folder_status", "expected_calls"),
    [
        (0, 0, ["initialize", "lookup", "free", "uninitialize"]),
        (0, -1, ["initialize", "lookup", "free", "uninitialize"]),
        (1, 0, ["initialize", "lookup", "free", "uninitialize"]),
        (-2147417850, 0, ["initialize", "lookup", "free"]),
        (-1, 0, ["initialize"]),
    ],
    ids=["success", "lookup-failure", "already-initialized", "different-apartment", "com-failure"],
)
def test_windows_known_folder_uses_current_user_and_balances_com(
    com_status, folder_status, expected_calls, monkeypatch,
):
    value = ctypes.create_unicode_buffer(r"C:\OneDrive - Test\Desktop")
    calls = []

    def initialize_com(reserved, flags):
        assert reserved is None
        assert flags == 0x2
        calls.append("initialize")
        return com_status

    def uninitialize_com():
        calls.append("uninitialize")

    def get_folder(folder_id, flags, token, output):
        calls.append("lookup")
        assert bytes(folder_id._obj) == UUID("B4BFCC3A-DB2C-424C-B029-7FE99A87C641").bytes_le
        assert flags == 0
        assert token is None
        output._obj.value = ctypes.addressof(value)
        return folder_status

    def free_folder(pointer):
        assert pointer.value == ctypes.addressof(value)
        calls.append("free")

    libraries = {
        "shell32": SimpleNamespace(SHGetKnownFolderPath=get_folder),
        "ole32": SimpleNamespace(
            CoInitializeEx=initialize_com, CoUninitialize=uninitialize_com,
            CoTaskMemFree=free_folder,
        ),
    }
    monkeypatch.setattr(ctypes, "WinDLL", libraries.__getitem__, raising=False)
    expected = Path(value.value) if folder_status == 0 and "lookup" in expected_calls else None
    assert desktop_location._windows_desktop_path() == expected
    assert calls == expected_calls


def test_macos_desktop_must_exist(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop_location, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert desktop_location.local_desktop_path() is None
    desktop = tmp_path / "Desktop"
    desktop.mkdir()
    assert desktop_location.local_desktop_path() == desktop.resolve()
