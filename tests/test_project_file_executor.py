from __future__ import annotations

import hashlib
import os
import subprocess

import pytest

from lighthouse.executors.project_file import ProjectFileExecutor
from lighthouse.extra_capabilities import DIRECTORY_CREATE_CAPABILITY, PROJECT_FILE_WRITE_CAPABILITY
from lighthouse.models import Target, TargetKind


def system_target(root, *allowed_roots):
    return Target(
        id="system-1",
        name="system",
        kind=TargetKind.SYSTEM,
        config={
            "transport": "local",
            "default_cwd": str(root),
            "allowed_roots": [str(path) for path in allowed_roots] if allowed_roots else [str(root)],
        },
    )


def test_atomic_writer_creates_html_and_returns_hash(tmp_path):
    html = "<!doctype html><title>LightHouse</title>"
    result = ProjectFileExecutor().execute(
        PROJECT_FILE_WRITE_CAPABILITY,
        system_target(tmp_path),
        {"path": "dashboard.html", "content": html},
    )

    assert result.ok is True
    assert (tmp_path / "dashboard.html").read_text(encoding="utf-8") == html
    assert result.result["created"] is True
    assert result.result["sha256"] == hashlib.sha256(html.encode()).hexdigest()


def test_atomic_writer_requires_explicit_overwrite(tmp_path):
    path = tmp_path / "dashboard.html"
    path.write_text("old", encoding="utf-8")
    executor = ProjectFileExecutor()

    with pytest.raises(FileExistsError):
        executor.execute(
            PROJECT_FILE_WRITE_CAPABILITY,
            system_target(tmp_path),
            {"path": "dashboard.html", "content": "new"},
        )

    result = executor.execute(
        PROJECT_FILE_WRITE_CAPABILITY,
        system_target(tmp_path),
        {"path": "dashboard.html", "content": "new", "overwrite": True},
    )
    assert result.result["replaced"] is True
    assert path.read_text(encoding="utf-8") == "new"


def test_atomic_writer_rejects_parent_escape(tmp_path):
    with pytest.raises(ValueError):
        ProjectFileExecutor().execute(
            PROJECT_FILE_WRITE_CAPABILITY,
            system_target(tmp_path),
            {"path": "../outside.html", "content": "no"},
        )


@pytest.mark.parametrize("path_form", ["native", "forward_slashes"])
def test_absolute_path_preserves_the_drive_and_unicode_folder(tmp_path, path_form):
    workspace = tmp_path.resolve() / "workspace"
    folder = workspace / "測試 桌面"
    folder.mkdir(parents=True)
    destination = folder / "一首小詩.txt"
    contents = "窗外雨初歇\n"
    path = destination.as_posix() if path_form == "forward_slashes" else str(destination)

    receipt = ProjectFileExecutor().execute(
        PROJECT_FILE_WRITE_CAPABILITY, system_target(workspace), {"path": path, "content": contents},
    )

    assert destination.read_bytes() == contents.encode("utf-8")
    assert receipt.result == {
        "path": str(destination),
        "relative_path": "測試 桌面/一首小詩.txt",
        "bytes": len(contents.encode("utf-8")),
        "sha256": hashlib.sha256(contents.encode("utf-8")).hexdigest(),
        "created": True,
        "replaced": False,
    }


def test_absolute_path_uses_other_allowed_root_without_claiming_a_relative_path(tmp_path):
    workspace = tmp_path.resolve() / "project"
    workspace.mkdir()
    desktop = tmp_path.resolve() / "另一個 資料夾"
    desktop.mkdir()
    destination = desktop / "notes"
    executor = ProjectFileExecutor()

    with pytest.raises(PermissionError, match="allowed roots"):
        executor.execute(DIRECTORY_CREATE_CAPABILITY, system_target(workspace), {"path": str(destination)})
    target = system_target(workspace, workspace, desktop)
    directory = executor.execute(DIRECTORY_CREATE_CAPABILITY, target, {"path": str(destination)})
    assert directory.result["path"] == str(destination)
    assert directory.result["relative_path"] is None
    file = executor.execute(
        PROJECT_FILE_WRITE_CAPABILITY, target, {"path": str(destination / "draft.txt"), "content": "draft"},
    )
    assert file.result["relative_path"] is None
    assert (destination / "draft.txt").read_text(encoding="utf-8") == "draft"
    with pytest.raises(PermissionError, match="allowed roots"):
        executor.execute(
            PROJECT_FILE_WRITE_CAPABILITY, system_target(workspace),
            {"path": str(destination / "blocked.txt"), "content": "must not be written"},
        )
    assert not (destination / "blocked.txt").exists()


def test_directory_does_not_create_parents_outside_allowed_roots(tmp_path):
    workspace = tmp_path.resolve()
    missing_parent = workspace / "unapproved-parent"
    allowed = missing_parent / "user-root"

    with pytest.raises(PermissionError, match="allowed roots"):
        ProjectFileExecutor().execute(
            DIRECTORY_CREATE_CAPABILITY, system_target(workspace, allowed),
            {"path": str(allowed / "notes")},
        )
    assert not missing_parent.exists()


def test_write_without_overwrite_survives_a_concurrent_create(tmp_path, monkeypatch):
    destination = tmp_path / "draft.txt"
    publish = "rename" if os.name == "nt" else "link"
    original = getattr(os, publish)

    def create_first(source, path):
        destination.write_text("another writer", encoding="utf-8")
        return original(source, path)

    monkeypatch.setattr(os, publish, create_first)
    with pytest.raises(FileExistsError):
        ProjectFileExecutor().execute(
            PROJECT_FILE_WRITE_CAPABILITY, system_target(tmp_path),
            {"path": "draft.txt", "content": "replacement"},
        )
    assert destination.read_text(encoding="utf-8") == "another writer"
    assert not list(tmp_path.glob(".lighthouse-write-*"))


def test_write_rejects_dangling_symlink(tmp_path):
    destination = tmp_path / "draft.txt"
    missing = tmp_path / "not-created.txt"
    try:
        destination.symlink_to(missing)
    except OSError as exc:
        pytest.skip(f"cannot create a symbolic link: {exc}")
    with pytest.raises(PermissionError, match="symbolic link"):
        ProjectFileExecutor().execute(
            PROJECT_FILE_WRITE_CAPABILITY, system_target(tmp_path),
            {"path": "draft.txt", "content": "replacement", "overwrite": True},
        )
    assert destination.is_symlink()
    assert not missing.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows path syntax")
@pytest.mark.parametrize("path", [
    "C:relative.txt",
    r"\partial.txt",
    r"\\?\C:\fallback.txt",
    r"\\.\C:\fallback.txt",
    "note.txt:stream",
    "NUL.txt",
    "alias. /draft.txt",
    "draft.txt ",
])
def test_windows_rejects_ambiguous_or_reserved_paths(tmp_path, path):
    with pytest.raises(ValueError):
        ProjectFileExecutor().execute(
            PROJECT_FILE_WRITE_CAPABILITY, system_target(tmp_path), {"path": path, "content": "draft"},
        )


@pytest.mark.skipif(os.name != "nt", reason="Windows junction")
def test_windows_rejects_existing_junction_in_an_allowed_root(tmp_path):
    workspace = tmp_path.resolve() / "workspace"
    workspace.mkdir()
    outside = tmp_path.resolve() / "elsewhere"
    outside.mkdir()
    junction = workspace / "junction"
    subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(outside)],
        check=True, capture_output=True,
    )
    executor = ProjectFileExecutor()
    for capability, arguments in [
        (PROJECT_FILE_WRITE_CAPABILITY, {"path": str(junction / "draft.txt"), "content": "draft"}),
        (DIRECTORY_CREATE_CAPABILITY, {"path": str(junction / "created")}),
    ]:
        with pytest.raises(PermissionError, match="junction"):
            executor.execute(capability, system_target(workspace), arguments)
    assert not list(outside.iterdir())
