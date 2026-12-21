from __future__ import annotations

import hashlib
import subprocess
import sys
import zipfile
from pathlib import Path


def test_pyz_build_is_reproducible_and_runs_without_site_packages(tmp_path: Path) -> None:
    source_root = Path(__file__).resolve().parents[1]
    builder = source_root / "scripts" / "build_pyz.py"
    first = tmp_path / "first.pyz"
    second = tmp_path / "second.pyz"
    for output in (first, second):
        subprocess.run(
            [sys.executable, str(builder), "--output", str(output)],
            check=True,
            capture_output=True,
            text=True,
        )

    assert first.read_bytes() == second.read_bytes()
    assert first.stat().st_mode & 0o111
    assert first.with_suffix(".pyz.sha256").read_text(encoding="ascii") == (
        f"{hashlib.sha256(first.read_bytes()).hexdigest()}  {first.name}\n"
    )

    with zipfile.ZipFile(first) as archive:
        names = set(archive.namelist())
    assert "__main__.py" in names
    assert "obs_plugin_manager/cli.py" in names
    assert "rpmfile/__init__.py" in names
    assert "THIRD_PARTY_NOTICES.txt" in names

    result = subprocess.run(
        [sys.executable, "-S", str(first), "--version"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.strip() == "obs-plugin-manager 0.1.0"

    rpmfile_import = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import rpmfile; print(rpmfile.__file__)",
            str(first),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "rpmfile/__init__.py" in rpmfile_import.stdout

    failed_install = subprocess.run(
        [
            sys.executable,
            "-S",
            str(first),
            "--config",
            str(tmp_path / "config.json"),
            "install-archive",
            str(tmp_path / "missing-plugin.tar.gz"),
            "--name",
            "Missing Plugin",
            "--plugin-dir",
            str(tmp_path / "plugins"),
            "--state-file",
            str(tmp_path / "manifest.json"),
        ],
        capture_output=True,
        text=True,
    )
    assert failed_install.returncode == 1
