from __future__ import annotations

import hashlib
import os
from pathlib import Path, PureWindowsPath
import stat
import tempfile
from typing import Any

from ..models import Capability, ExecutionResult, Target


_MAX_CONTENT_BYTES = 2_000_000
_REPARSE_NAME_SURROGATE = 0x20000000


class ProjectFileExecutor:
    """Typed local project filesystem writer used by the System Kernel."""

    def execute(
        self,
        capability: Capability,
        target: Target,
        arguments: dict[str, Any],
    ) -> ExecutionResult:
        if str(target.config.get("transport") or "local").lower() != "local":
            raise RuntimeError("typed project filesystem operations require a local System Target")
        if capability.operation == "file_write":
            return self._file_write(target, arguments)
        if capability.operation == "directory_create":
            return self._directory_create(target, arguments)
        raise ValueError(f"unsupported project file operation: {capability.operation}")

    def _file_write(self, target: Target, arguments: dict[str, Any]) -> ExecutionResult:
        content = str(arguments.get("content") if arguments.get("content") is not None else "")
        encoded = content.encode("utf-8")
        if len(encoded) > _MAX_CONTENT_BYTES:
            raise ValueError("file content exceeds the 2 MB limit")

        cwd, destination, roots = self._resolve_destination(target, arguments.get("path"))
        parent = destination.parent
        self._require_allowed(parent, roots)
        self._reject_redirects(destination)
        self._require_allowed(destination.resolve().parent, roots)
        if not parent.is_dir():
            raise FileNotFoundError("destination parent directory must be an existing regular directory")
        existed = destination.exists()
        overwrite = bool(arguments.get("overwrite", False))
        if existed and not overwrite:
            raise FileExistsError("destination already exists; set overwrite=true for this frozen operation")

        descriptor, temporary_name = tempfile.mkstemp(prefix=".lighthouse-write-", dir=parent)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                descriptor = -1
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary_name, 0o644)
            self._reject_redirects(destination)
            self._require_allowed(destination.resolve().parent, roots)
            if overwrite:
                os.replace(temporary_name, destination)
            elif os.name == "nt":
                os.rename(temporary_name, destination)
            else:
                # POSIX rename replaces an existing file. Link publishes the completed file without replacing it.
                os.link(temporary_name, destination)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass

        result = {
            "path": str(destination),
            "relative_path": _workspace_relative(cwd, destination),
            "bytes": len(encoded),
            "sha256": hashlib.sha256(encoded).hexdigest(),
            "created": not existed,
            "replaced": existed,
        }
        return ExecutionResult(ok=True, result=result, exit_code=0)

    def _directory_create(self, target: Target, arguments: dict[str, Any]) -> ExecutionResult:
        cwd, destination, roots = self._resolve_destination(target, arguments.get("path"))
        self._require_allowed(destination, roots)
        self._reject_redirects(destination)
        self._require_allowed(destination.resolve(), roots)
        if destination.exists() and not destination.is_dir():
            raise FileExistsError("destination exists and is not a directory")
        existed = destination.exists()
        parents = bool(arguments.get("parents", True))
        if parents:
            ancestor = destination.parent
            while not ancestor.exists():
                self._require_allowed(ancestor, roots)
                ancestor = ancestor.parent
        destination.mkdir(parents=parents, exist_ok=True)
        return ExecutionResult(
            ok=True,
            result={
                "path": str(destination),
                "relative_path": _workspace_relative(cwd, destination),
                "created": not existed,
                "already_existed": existed,
            },
            exit_code=0,
        )

    @staticmethod
    def _resolve_destination(target: Target, value: Any) -> tuple[Path, Path, list[Path]]:
        path_text = str(value or "").replace("\\", "/")
        text = path_text.strip()
        if not text or "\x00" in path_text:
            raise ValueError("path must be a non-empty filesystem path")
        if ".." in text.split("/"):
            raise ValueError("path may not contain parent segments")
        path = Path(text)
        if os.name == "nt":
            if path_text.endswith(" ") or any(ord(char) < 32 for char in path_text):
                raise ValueError("path contains a reserved Windows filename or stream")
            if text.startswith(("//?/", "//./")) or (path.anchor and not path.is_absolute()):
                raise ValueError("path must be workspace-relative or fully qualified on Windows")
            parts = path.parts[1:] if path.anchor else path.parts
            if any(
                part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
                or any(char in '<>:"|?*' for char in part)
                for part in parts
            ):
                raise ValueError("path contains a reserved Windows filename or stream")
        elif len(text) >= 2 and text[0].isascii() and text[0].isalpha() and text[1] == ":":
            raise ValueError("Windows drive paths require a Windows System target")

        cwd = Path(str(target.config.get("default_cwd") or "/")).expanduser().resolve()
        destination = path if path.is_absolute() else cwd / path
        roots = [Path(str(item)).expanduser().resolve() for item in target.config.get("allowed_roots") or [cwd]]
        return cwd, destination, roots

    @staticmethod
    def _require_allowed(path: Path, roots: list[Path]) -> None:
        if not any(path.is_relative_to(root) for root in roots):
            raise PermissionError("path is outside the target's allowed roots")

    @staticmethod
    def _reject_redirects(path: Path) -> None:
        current = Path(path.anchor)
        for part in path.parts[1:]:
            current /= part
            try:
                info = current.lstat()
            except FileNotFoundError:
                return
            # Name-surrogate reparse points redirect lookup. Cloud placeholders do not.
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) & _REPARSE_NAME_SURROGATE:
                raise PermissionError("path may not traverse a symbolic link or junction")


def _workspace_relative(cwd: Path, path: Path) -> str | None:
    return path.relative_to(cwd).as_posix() if path.is_relative_to(cwd) else None
