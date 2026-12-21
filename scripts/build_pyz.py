"""Build a reproducible, self-contained Python zipapp."""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.metadata
import io
import os
import stat
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

_ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
_MAIN_MODULE = "from obs_plugin_manager.cli import main\n\nraise SystemExit(main())\n"


def _read_version(source_root: Path) -> str:
    init_file = source_root / "src" / "obs_plugin_manager" / "__init__.py"
    module = ast.parse(init_file.read_text(encoding="utf-8"), filename=str(init_file))
    for statement in module.body:
        if not isinstance(statement, ast.Assign):
            continue
        if any(
            isinstance(target, ast.Name) and target.id == "__version__"
            for target in statement.targets
        ):
            version = ast.literal_eval(statement.value)
            if isinstance(version, str):
                return version
    raise ValueError(f"Could not find a string __version__ in {init_file}.")


def _rpmfile_sources() -> tuple[dict[str, bytes], str, str]:
    distribution = importlib.metadata.distribution("rpmfile")
    sources: dict[str, bytes] = {}
    license_text: str | None = None

    for entry in distribution.files or ():
        relative = PurePosixPath(str(entry))
        parts = relative.parts
        if parts and parts[0] == "rpmfile" and relative.suffix == ".py":
            path = Path(distribution.locate_file(entry))
            sources[relative.as_posix()] = path.read_bytes()
        if (
            len(parts) >= 3
            and parts[-2].casefold() == "licenses"
            and parts[-1].casefold() in {"license", "license.txt", "license.md"}
        ):
            license_text = Path(distribution.locate_file(entry)).read_text(encoding="utf-8")

    if not sources:
        raise RuntimeError("The installed rpmfile distribution contains no Python modules.")
    if license_text is None:
        raise RuntimeError("Could not find the license file for the bundled rpmfile package.")
    return sources, license_text, distribution.version


def _source_files(source_root: Path) -> dict[str, bytes]:
    package_root = source_root / "src" / "obs_plugin_manager"
    files = {
        f"obs_plugin_manager/{path.relative_to(package_root).as_posix()}": path.read_bytes()
        for path in package_root.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"
    }
    if not files:
        raise RuntimeError(f"No package source files found in {package_root}.")

    rpmfile_sources, rpmfile_license, rpmfile_version = _rpmfile_sources()
    files.update(rpmfile_sources)
    files["__main__.py"] = _MAIN_MODULE.encode("utf-8")
    files["LICENSE"] = (source_root / "LICENSE").read_bytes()
    files["THIRD_PARTY_NOTICES.txt"] = (
        f"This archive bundles rpmfile {rpmfile_version}, licensed under the MIT License.\n"
        "Project: https://github.com/srossross/rpmfile\n\n"
        f"{rpmfile_license}"
    ).encode()
    files["PYZ-README.txt"] = (
        f"OBS Plugin Manager {_read_version(source_root)}\n\n"
        "Requires Python 3.10 or newer. Run: python3 obs_plugin_manager.pyz --help\n"
        "Install, update, and uninstall support native Linux, Windows, and macOS OBS plugin "
        "layouts. Linux uses the current OBS per-user layout and preserves manager-tracked legacy "
        "roots.\n"
        "Flatpak plugin extension discovery is read-only and never installs extensions.\n"
        "Zstandard-compressed RPMs additionally require the zstandard package in the active "
        "Python environment.\n"
    ).encode()
    return files


def build_pyz(source_root: Path, destination: Path) -> Path:
    """Write a deterministic zipapp containing the project and pure-Python dependencies."""
    source_root = source_root.resolve()
    destination = destination.resolve()
    files = _source_files(source_root)
    archive_buffer = io.BytesIO()

    with zipfile.ZipFile(
        archive_buffer,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=9,
    ) as archive:
        for name, content in sorted(files.items()):
            info = zipfile.ZipInfo(name, date_time=_ZIP_TIMESTAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(info, content, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)

    destination.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.",
        suffix=".tmp",
        dir=destination.parent,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(file_descriptor, "wb") as output:
            output.write(b"#!/usr/bin/env python3\n")
            output.write(archive_buffer.getvalue())
        temporary_path.chmod(
            temporary_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        )
        os.replace(temporary_path, destination)
    finally:
        temporary_path.unlink(missing_ok=True)
    digest = hashlib.sha256(destination.read_bytes()).hexdigest()
    checksum_path = destination.with_suffix(destination.suffix + ".sha256")
    checksum_path.write_text(f"{digest}  {destination.name}\n", encoding="ascii")
    return destination


def main() -> int:
    source_root = Path(__file__).resolve().parents[1]
    version = _read_version(source_root)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=source_root / "dist" / f"obs_plugin_manager-{version}.pyz",
        help="destination path (default: dist/obs_plugin_manager-VERSION.pyz)",
    )
    args = parser.parse_args()
    output = build_pyz(source_root, args.output)
    print(f"Built {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
