"""Local, atomic persistence for the plugin catalog cache."""

from __future__ import annotations

import ctypes
import json
import os
import platform
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from obs_plugin_manager.errors import CatalogStoreError, InstallManifestError
from obs_plugin_manager.models import Plugin

SCHEMA_VERSION = 1


def _fsync_directory(path: Path) -> None:
    """Make an atomic replacement durable where directory fsync is supported."""
    linux = platform.system() == "Linux"
    if os.name == "nt":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError:
        if linux:
            raise
        return
    try:
        os.fsync(descriptor)
    except OSError:
        if linux:
            raise
    finally:
        os.close(descriptor)


@dataclass(frozen=True, slots=True)
class CatalogSnapshot:
    """A cached plugin catalog and the time it was last refreshed."""

    plugins: dict[str, Plugin]
    updated_at: int = 0


def default_config_path() -> Path:
    """Return the platform-appropriate application configuration file."""
    system = platform.system()
    if system == "Windows":
        root = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif system == "Darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return root / "obs-plugin-manager" / "obs-plugin-manager.json"


class CatalogStore:
    """Read and write catalog data while preserving unrelated legacy settings."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def load(self) -> CatalogSnapshot:
        document = self._read_document()
        raw_plugins = document.get("catalog", document.get("online_cached_plugins", {}))
        if not isinstance(raw_plugins, Mapping):
            raise CatalogStoreError(f"Catalog data in {self.path} must be a JSON object.")

        plugins: dict[str, Plugin] = {}
        for plugin_id, value in raw_plugins.items():
            if not isinstance(value, Mapping):
                continue
            key = str(plugin_id)
            plugins[key] = Plugin.from_mapping(key, value)

        updated_at = document.get(
            "catalog_updated_at",
            document.get("plugin_cache_time", document.get("plugin_soft_cache_time", 0)),
        )
        try:
            cache_time = int(updated_at)
        except (TypeError, ValueError):
            cache_time = 0
        return CatalogSnapshot(plugins=plugins, updated_at=cache_time)

    def get_setting(self, key: str, default: Any = None) -> Any:
        """Read a setting from the shared application JSON file."""
        return self._read_document().get(key, default)

    def set_settings(self, settings: Mapping[str, Any]) -> None:
        """Persist settings without discarding catalog or legacy configuration."""
        document = self._read_document()
        document.update(settings)
        self._write_document(document)

    def remove_setting(self, key: str) -> None:
        """Remove one setting while preserving catalog and unrelated settings."""
        document = self._read_document()
        if key in document:
            document.pop(key)
            self._write_document(document)

    def save(self, snapshot: CatalogSnapshot) -> None:
        document = self._read_document()
        document["schema_version"] = SCHEMA_VERSION
        document["catalog_updated_at"] = snapshot.updated_at
        document["catalog"] = {
            plugin_id: plugin.to_mapping() for plugin_id, plugin in sorted(snapshot.plugins.items())
        }
        document.pop("online_cached_plugins", None)
        document.pop("plugin_cache_time", None)
        document.pop("plugin_soft_cache_time", None)

        self._write_document(document)

    def _write_document(self, document: dict[str, Any]) -> None:
        temporary_path: Path | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary_file:
                json.dump(document, temporary_file, indent=2, sort_keys=True)
                temporary_file.write("\n")
                temporary_file.flush()
                os.fsync(temporary_file.fileno())
                temporary_path = Path(temporary_file.name)
            os.replace(temporary_path, self.path)
            _fsync_directory(self.path.parent)
        except (OSError, TypeError, ValueError) as exc:
            raise CatalogStoreError(f"Could not save catalog cache {self.path}: {exc}") from exc
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def _read_document(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            with self.path.open(encoding="utf-8") as cache_file:
                document = json.load(cache_file)
        except (OSError, json.JSONDecodeError) as exc:
            raise CatalogStoreError(f"Could not read catalog cache {self.path}: {exc}") from exc
        if not isinstance(document, dict):
            raise CatalogStoreError(f"Catalog cache {self.path} must contain a JSON object.")
        return document


class InstallManifestStore:
    """Persist plugin ownership separately from the searchable catalog and settings."""

    SCHEMA_VERSION = 1

    def __init__(self, path: Path) -> None:
        self.path = Path(path).expanduser()

    def load(self) -> dict[str, Any] | None:
        if self.path.is_symlink():
            raise InstallManifestError(f"Install manifest cannot be a symlink: {self.path}.")
        if not self.path.exists():
            return None
        if not self.path.is_file():
            raise InstallManifestError(f"Install manifest is not a regular file: {self.path}.")
        try:
            with self.path.open(encoding="utf-8") as manifest_file:
                document = json.load(manifest_file)
        except (OSError, json.JSONDecodeError) as exc:
            raise InstallManifestError(
                f"Could not read install manifest {self.path}: {exc}"
            ) from exc
        if not isinstance(document, dict):
            raise InstallManifestError(f"Install manifest {self.path} must contain a JSON object.")
        version = document.get("schema_version")
        if (
            not isinstance(version, int)
            or isinstance(version, bool)
            or version != self.SCHEMA_VERSION
        ):
            raise InstallManifestError(f"Unsupported install manifest version: {version!r}.")
        records = document.get("installed_plugins", {})
        if not isinstance(records, dict):
            raise InstallManifestError(
                f"Installed plugin records in {self.path} must be a JSON object."
            )
        return records

    def save(self, records: Mapping[str, Mapping[str, Any]]) -> None:
        document = {
            "schema_version": self.SCHEMA_VERSION,
            "installed_plugins": {key: dict(value) for key, value in sorted(records.items())},
        }
        temporary_path: Path | None = None
        try:
            if self.path.is_symlink() or (self.path.exists() and not self.path.is_file()):
                raise InstallManifestError(
                    f"Refusing to overwrite an unsafe install manifest path: {self.path}."
                )
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary_file:
                json.dump(document, temporary_file, indent=2, sort_keys=True)
                temporary_file.write("\n")
                temporary_file.flush()
                os.fsync(temporary_file.fileno())
                temporary_path = Path(temporary_file.name)
            _replace_file_durably(temporary_path, self.path)
            _fsync_directory(self.path.parent)
        except (OSError, TypeError, ValueError) as exc:
            raise InstallManifestError(
                f"Could not save install manifest {self.path}: {exc}"
            ) from exc
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)


def _replace_file_durably(source: Path, destination: Path) -> None:
    """Atomically replace a file and request write-through durability on Windows."""
    if os.name != "nt":
        os.replace(source, destination)
        return
    try:
        move_file = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
    except AttributeError as exc:
        raise OSError("Windows does not provide a durable manifest replacement API.") from exc
    move_file.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
    move_file.restype = ctypes.c_int
    flags = 0x00000001 | 0x00000008  # MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH
    if not move_file(str(source), str(destination), flags):
        error = ctypes.get_last_error()
        raise OSError(error, ctypes.FormatError(error), str(destination))
