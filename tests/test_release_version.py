from pathlib import Path
import tomllib

from lighthouse import __version__


def test_release_version_is_consistent():
    with Path("pyproject.toml").open("rb") as config:
        project = tomllib.load(config)["project"]
    release_notes = Path(f"RELEASE_NOTES_{__version__}.md").read_text(encoding="utf-8")

    assert project["version"] == __version__
    assert release_notes.splitlines()[0] == f"# LightHouse OS {__version__}"


def test_memory_resolution_release_notes_are_preserved():
    release_notes = Path("RELEASE_NOTES_1.8.0.md").read_text(encoding="utf-8")

    assert "Memory Resolution" in release_notes
    assert "memory_expand" in release_notes


def test_public_macos_install_instructions():
    readme = Path("README.md").read_text(encoding="utf-8")

    assert "api.github.com/repos/CPYMSU/LightHouse/contents/install-macos.sh" in readme
    assert "Memory Fabric 0.7" not in readme
