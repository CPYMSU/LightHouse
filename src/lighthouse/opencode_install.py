from __future__ import annotations

import hashlib
from pathlib import Path
import platform
import shutil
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


class OpenCodeInstallError(RuntimeError):
    pass


def managed_opencode_path() -> Path:
    binary = "opencode.exe" if sys.platform == "win32" else "opencode"
    return lighthouse_home() / "engines" / "opencode" / OPENCODE_VERSION / binary


def install_opencode() -> Path:
    machine = platform.machine().lower()
    arch = {"amd64": "x64", "x86_64": "x64", "aarch64": "arm64"}.get(machine, machine)
    asset = _ASSETS.get((sys.platform, arch))
    if asset is None:
        raise OpenCodeInstallError(f"OpenCode {OPENCODE_VERSION} is not packaged for this platform")
    archive_name, expected = asset
    destination = managed_opencode_path()
    try:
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
            binary = staging / destination.name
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
            binary.chmod(0o755)
            binary.replace(destination)
    except (OSError, httpx.HTTPError, zipfile.BadZipFile, tarfile.TarError, KeyError) as exc:
        raise OpenCodeInstallError(f"Could not install OpenCode {OPENCODE_VERSION}: {type(exc).__name__}") from None
    return destination
