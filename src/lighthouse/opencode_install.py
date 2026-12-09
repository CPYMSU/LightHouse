from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

import httpx

from .instances import lighthouse_home


OPENCODE_VERSION = "2.5.0"
_RELEASE = f"https://github.com/anomalyco/opencode/releases/download/v{OPENCODE_VERSION}"
_ASSETS = {
    ("win32", "x64"): ("opencode-windows-x64.zip", "fd11c8b03af5d443ffea1173b4e991e91aedafcc34005d2580cc51fbe1a35ed6"),
    ("win32", "arm64"): ("opencode-windows-arm64.zip", "7345871b2d571c550822a097446b2e54d549e95156d77a9366a015e1384e194a"),
    ("darwin", "x64"): ("opencode-darwin-x64.zip", "521fc6ab35719bae8a7e2713f7ad990db857b1798b324dce88e49923890cbaf6"),
    ("darwin", "arm64"): ("opencode-darwin-arm64.zip", "992307bd3be830513e7b4825865e2b73b26f246231aec5fe13f21f09297744e8"),
    ("linux", "x64"): ("opencode-linux-x64.tar.gz", "2f98ccdfaeb230b02cefc2088cf550bd35bc4e25118d1e4def4da953acd3e128"),
    ("linux", "arm64"): ("opencode-linux-arm64.tar.gz", "23ca0076a63c187405eb16a659cb4de319200b16d022915baa84fda5f759836c"),
}
# Executable hashes extracted from the Windows archives after verifying the pinned archive hashes above.
_WINDOWS_EXECUTABLE_HASHES = {
    "fd11c8b03af5d443ffea1173b4e991e91aedafcc34005d2580cc51fbe1a35ed6":
        "931fb616e707942768234485c7acbf3d7789a087fee472d8763133f336bdab25",
    "7345871b2d571c550822a097446b2e54d549e95156d77a9366a015e1384e194a":
        "7de917f14eb575a20219d95125e2a0552f7ee1fbef4cfde84bcf3cc0e9fe0550",
}


class OpenCodeInstallError(RuntimeError):
    pass


def managed_opencode_path() -> Path:
    binary = "opencode.exe" if sys.platform == "win32" else "opencode"
    return lighthouse_home() / "engines" / "opencode" / OPENCODE_VERSION / binary


def _has_digest(path: Path, expected: str) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with path.open("rb") as binary:
            return hashlib.file_digest(binary, "sha256").hexdigest() == expected
    except FileNotFoundError:
        return False


@contextmanager
def _temporary_sibling(destination: Path) -> Iterator[Path]:
    # The new file inherits the version directory's ACL. A same-parent rename preserves it.
    fd, name = tempfile.mkstemp(prefix=".opencode-", suffix=".tmp", dir=destination.parent)
    temporary = Path(name)
    try:
        os.close(fd)
        yield temporary
    finally:
        temporary.unlink(missing_ok=True)


def _reset_windows_acl(binary: Path) -> bool:
    if os.name != "nt":
        return True
    windows = Path(os.environ.get("SystemRoot", ""))
    if not windows.is_absolute():
        return False
    try:
        result = subprocess.run(
            [str(windows / "System32" / "icacls.exe"), str(binary), "/reset", "/Q", "/L"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW, timeout=15, check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _reuse_windows_executable(destination: Path, expected: str) -> bool:
    try:
        if not _has_digest(destination, expected):
            return False
        links = destination.stat().st_nlink
    except (PermissionError, FileNotFoundError):
        # A restricted cache cannot be verified. Try installing a verified replacement.
        return False
    if links == 1 and _reset_windows_acl(destination):
        return True
    with _temporary_sibling(destination) as replacement:
        shutil.copyfile(destination, replacement)
        if not _has_digest(replacement, expected):
            raise OpenCodeInstallError("The cached OpenCode executable changed during verification")
        replacement.replace(destination)
    return True


def install_opencode() -> Path:
    machine = platform.machine().lower()
    arch = {"amd64": "x64", "x86_64": "x64", "aarch64": "arm64"}.get(machine, machine)
    asset = _ASSETS.get((sys.platform, arch))
    if asset is None:
        raise OpenCodeInstallError(f"OpenCode {OPENCODE_VERSION} is not packaged for this platform")
    archive_name, expected = asset
    destination = managed_opencode_path()
    windows = sys.platform == "win32"
    executable_digest = _WINDOWS_EXECUTABLE_HASHES.get(expected)
    try:
        if windows and destination.parent.resolve() != destination.parent:
            raise OpenCodeInstallError("The managed OpenCode directory points outside its installation path")
        if windows and executable_digest and _reuse_windows_executable(destination, executable_digest):
            return destination
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".opencode-install-") as temporary:
            staging = Path(temporary)
            archive = staging / archive_name
            digest = hashlib.sha256()
            received = 0
            with httpx.stream("GET", f"{_RELEASE}/{archive_name}", follow_redirects=True, timeout=60) as response:
                response.raise_for_status()
                with archive.open("wb") as output:
                    for chunk in response.iter_bytes():
                        received += len(chunk)
                        if received > 200_000_000:
                            raise OpenCodeInstallError("The OpenCode download exceeded the expected archive size")
                        digest.update(chunk)
                        output.write(chunk)
            if digest.hexdigest() != expected:
                raise OpenCodeInstallError("The OpenCode archive did not match the official SHA-256")
            placement = _temporary_sibling(destination) if windows else nullcontext(staging / destination.name)
            with placement as binary:
                with binary.open("wb") as output:
                    if archive_name.endswith(".zip"):
                        with zipfile.ZipFile(archive) as package, package.open(destination.name) as source:
                            shutil.copyfileobj(source, output)
                    else:
                        with tarfile.open(archive, "r:gz") as package:
                            member = package.getmember(destination.name)
                            if not member.isfile():
                                raise OpenCodeInstallError("The OpenCode archive did not contain a regular executable")
                            source = package.extractfile(member)
                            if source is None:
                                raise OpenCodeInstallError("The OpenCode executable could not be read")
                            with source:
                                shutil.copyfileobj(source, output)
                if executable_digest and not _has_digest(binary, executable_digest):
                    raise OpenCodeInstallError("The OpenCode executable did not match the pinned SHA-256")
                if not windows:
                    binary.chmod(0o755)
                binary.replace(destination)
    except httpx.HTTPStatusError as exc:
        raise OpenCodeInstallError(
            f"GitHub returned HTTP {exc.response.status_code} while downloading OpenCode {OPENCODE_VERSION}"
        ) from None
    except httpx.HTTPError:
        raise OpenCodeInstallError(f"Could not download OpenCode {OPENCODE_VERSION} from GitHub") from None
    except PermissionError:
        raise OpenCodeInstallError("Access was denied while updating the managed OpenCode executable") from None
    except (OSError, zipfile.BadZipFile, tarfile.TarError, KeyError):
        raise OpenCodeInstallError(f"Could not extract or save the OpenCode {OPENCODE_VERSION} executable") from None
    return destination


def _load_windows_config(path: Path) -> tuple[bytes, dict[str, object]]:
    try:
        content = path.read_bytes()
        config = json.loads(content.decode("utf-8-sig"))
    except (OSError, ValueError):
        raise OpenCodeInstallError("Could not read the existing LightHouse configuration") from None
    if not isinstance(config, dict):
        raise OpenCodeInstallError("The existing LightHouse configuration must be a JSON object")
    return content, config


def _preserve_selection(config: dict[str, object], managed: Path) -> str | None:
    selections = (config.get("basic_engine", "opencode"), os.environ.get("LIGHTHOUSE_BASIC_ENGINE") or "opencode")
    if any(str(engine).strip().lower() != "opencode" for engine in selections):
        return "Keeping the existing LightHouse engine selection."
    for selected in (config.get("opencode_binary"), os.environ.get("LIGHTHOUSE_OPENCODE_BINARY")):
        name = str(selected or "").strip()
        if not name or name.lower() == "opencode":
            continue
        path = Path(name)
        if (
            path.name == managed.name and path.parent.parent == managed.parent.parent
            and re.fullmatch(r"\d+\.\d+\.\d+", path.parent.name)
        ):
            continue
        return "Keeping the existing custom OpenCode executable."
    return None


def _copy_config_acl(source: Path, temporary: Path) -> None:
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes

    dacl = 0x00000004  # DACL_SECURITY_INFORMATION
    protected_dacl = 0x80000000  # PROTECTED_DACL_SECURITY_INFORMATION
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    get = security.GetFileSecurityW
    get.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    get.restype = wintypes.BOOL
    set_acl = security.SetFileSecurityW
    set_acl.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID]
    set_acl.restype = wintypes.BOOL
    size = wintypes.DWORD()
    get(str(source), dacl, None, 0, ctypes.byref(size))
    if not size.value:
        raise ctypes.WinError(ctypes.get_last_error())
    descriptor = ctypes.create_string_buffer(size.value)
    if not get(str(source), dacl, descriptor, size, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not set_acl(str(temporary), dacl | protected_dacl, descriptor):
        raise ctypes.WinError(ctypes.get_last_error())


def _save_windows_config(path: Path, previous: bytes, config: dict[str, object]) -> None:
    try:
        with tempfile.TemporaryDirectory(dir=path.parent, prefix=".opencode-config-") as directory:
            temporary = Path(directory) / path.name
            temporary.touch(mode=0o600, exist_ok=False)
            _copy_config_acl(path, temporary)
            temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            if path.read_bytes() != previous:
                raise OpenCodeInstallError("LightHouse configuration changed during setup. Run the installer again.")
            temporary.replace(path)
    except OSError:
        raise OpenCodeInstallError("Could not save the LightHouse engine selection") from None


def prepare_windows() -> str:
    if sys.platform != "win32":
        raise OpenCodeInstallError("This setup command is for the Windows installer")
    config_value = os.environ.get("LIGHTHOUSE_CONFIG")
    if not config_value or not os.environ.get("LIGHTHOUSE_HOME"):
        raise OpenCodeInstallError("The Windows installer must provide LIGHTHOUSE_HOME and LIGHTHOUSE_CONFIG")
    path = Path(config_value).expanduser().absolute()
    _, config = _load_windows_config(path)
    managed = managed_opencode_path()
    keep = _preserve_selection(config, managed)
    if keep is not None:
        return keep
    print(f"Preparing verified OpenCode {OPENCODE_VERSION} for LightHouse Basic mode.", flush=True)
    binary = install_opencode()
    before, config = _load_windows_config(path)
    keep = _preserve_selection(config, managed)
    if keep is not None:
        return keep
    selected = {"basic_engine": "opencode", "opencode_binary": str(binary)}
    if any(config.get(key) != value for key, value in selected.items()):
        _save_windows_config(path, before, {**config, **selected})
    return f"OpenCode {OPENCODE_VERSION} verified and selected for LightHouse Basic mode."


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prepare OpenCode during Windows installation")
    parser.add_argument("--prepare-windows", action="store_true", required=True)
    parser.parse_args(argv)
    try:
        print(prepare_windows())
    except OpenCodeInstallError as exc:
        print(f"OpenCode setup could not finish. {exc}.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
