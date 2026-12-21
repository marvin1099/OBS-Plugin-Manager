"""Safe, reversible installation of OBS plugins into the Linux user plugin directory."""

from __future__ import annotations

import bz2
import gzip
import hashlib
import json
import lzma
import os
import platform
import re
import shutil
import stat
import struct
import tarfile
import tempfile
import time
import zipfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO
from uuid import uuid4

from obs_plugin_manager.errors import InstallError
from obs_plugin_manager.models import Plugin
from obs_plugin_manager.storage import CatalogStore, InstallManifestStore

INSTALLED_PLUGINS_SETTING = "installed_plugins"
INSTALL_MARKER = ".obs-plugin-manager-install.json"
MAX_ARCHIVE_ENTRIES = 20_000
MAX_ZIP_CENTRAL_DIRECTORY_BYTES = 64 * 1024 * 1024
MAX_UNPACKED_BYTES = 1_000_000_000
MAX_COMPRESSED_BYTES = 2_000_000_000
MAX_RPM_FILENAME_BYTES = 65_536
_RPM_ARCH_ALIASES = {
    "amd64": "x86_64",
    "x64": "x86_64",
    "arm64": "aarch64",
}
_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9._-]+$")
_LOCAL_PLUGIN_ID = re.compile(r"^local-[a-z0-9]+(?:-[a-z0-9]+)*$")
_REPOSITORY_PLUGIN_ID = re.compile(r"^repo-[a-z0-9]+(?:-[a-z0-9]+)*-[a-f0-9]{10}$")


def default_plugin_directory(system: str | None = None) -> Path:
    """Return OBS's per-user plugin directory for the host platform."""
    host = system or platform.system()
    if host == "Linux":
        return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / (
            "obs-studio/plugins"
        )
    if host == "Windows":
        appdata = Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming"))
        return appdata / "obs-studio/plugins"
    if host == "Darwin":
        return Path.home() / "Library/Application Support/obs-studio/plugins"
    raise InstallError(f"OBS user plugin directory is unknown for platform {host!r}.")


@dataclass(frozen=True, slots=True)
class InstallRecord:
    """Manager-owned plugin installation metadata."""

    plugin_id: str
    title: str
    version: str | None
    directory: str
    plugin_root: str
    artifact_name: str
    artifact_sha256: str
    installed_at: int
    owned_files: tuple[str, ...]
    owned_directories: tuple[str, ...]
    owned_file_hashes: tuple[tuple[str, str], ...]
    source_url: str | None = None

    @classmethod
    def from_mapping(cls, plugin_id: str, value: Mapping[str, Any]) -> InstallRecord:
        try:
            owned_files = _recorded_paths(value.get("owned_files", []), "owned_files")
            owned_directories = _recorded_paths(
                value.get("owned_directories", []), "owned_directories"
            )
            owned_file_hashes = _recorded_hashes(value.get("owned_file_hashes", {}))
            source_url = value.get("source_url")
            if source_url is not None and not isinstance(source_url, str):
                raise InstallError("Invalid source URL in installed plugin manifest.")
            if not {path for path, _ in owned_file_hashes}.issubset(owned_files):
                raise InstallError("Owned file hashes do not match the manifest's file list.")
            return cls(
                plugin_id=plugin_id,
                title=str(value["title"]),
                version=str(value["version"]) if value.get("version") is not None else None,
                directory=str(value["directory"]),
                plugin_root=str(value["plugin_root"]),
                artifact_name=str(value["artifact_name"]),
                artifact_sha256=str(value["artifact_sha256"]),
                installed_at=int(value["installed_at"]),
                owned_files=owned_files,
                owned_directories=owned_directories,
                owned_file_hashes=owned_file_hashes,
                source_url=source_url,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise InstallError(f"Invalid install record for plugin {plugin_id}.") from exc

    def to_mapping(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "version": self.version,
            "directory": self.directory,
            "plugin_root": self.plugin_root,
            "artifact_name": self.artifact_name,
            "artifact_sha256": self.artifact_sha256,
            "installed_at": self.installed_at,
            "owned_files": list(self.owned_files),
            "owned_directories": list(self.owned_directories),
            "owned_file_hashes": dict(self.owned_file_hashes),
            "source_url": self.source_url,
        }


@dataclass(frozen=True, slots=True)
class UninstallResult:
    """Files removed and local edits deliberately preserved by uninstall."""

    record: InstallRecord
    preserved_files: tuple[str, ...] = ()


class PluginInstaller:
    """Install, update, and uninstall only files recorded and marked as manager-owned."""

    def __init__(
        self,
        store: CatalogStore,
        plugin_root: Path,
        system: str | None = None,
        clock: Callable[[], float] = time.time,
        manifest_path: Path | None = None,
        architecture: str | None = None,
    ) -> None:
        self.store = store
        self.plugin_root = Path(plugin_root).expanduser()
        self.manifest_store = InstallManifestStore(
            manifest_path or (self.plugin_root / ".obs-plugin-manager.json")
        )
        self.system = system or platform.system()
        self.architecture = architecture or platform.machine()
        self.clock = clock
        if self.system.casefold() != "linux":
            raise InstallError(
                "Safe plugin installation currently supports Linux user plugin directories only."
            )

    def list_installed(self) -> dict[str, InstallRecord]:
        raw = self.manifest_store.load()
        if raw is None:
            legacy = self.store.get_setting(INSTALLED_PLUGINS_SETTING, {})
            if legacy is None:
                legacy = {}
            if not isinstance(legacy, Mapping):
                raise InstallError("The legacy installed plugin setting must be a JSON object.")
            raw = legacy
            if raw:
                records = self._parse_records(raw)
                self.manifest_store.save(
                    {key: record.to_mapping() for key, record in records.items()}
                )
                self.store.remove_setting(INSTALLED_PLUGINS_SETTING)
                return records
        return self._parse_records(raw or {})

    @staticmethod
    def _parse_records(raw: Mapping[str, Any]) -> dict[str, InstallRecord]:
        if not isinstance(raw, Mapping):
            raise InstallError("The installed plugin records must be a JSON object.")
        records: dict[str, InstallRecord] = {}
        for plugin_id, value in raw.items():
            if not isinstance(value, Mapping):
                raise InstallError(f"Invalid install record for plugin {plugin_id}.")
            key = str(plugin_id)
            records[key] = InstallRecord.from_mapping(key, value)
        return records

    def install(
        self,
        plugin: Plugin,
        archive: Path,
        version: str | None = None,
        source_url: str | None = None,
    ) -> InstallRecord:
        self._validate_plugin_id(plugin.plugin_id)
        if plugin.plugin_id in self.list_installed():
            raise InstallError(f"{plugin.title} is already managed as installed.")
        self._prepare_root()
        package_hash = _sha256_file(archive)
        directory = self.planned_directory(plugin)
        destination = self.plugin_root / directory

        with self._prepared_plugin(archive) as staged:
            record = self._record(
                plugin,
                directory,
                archive,
                package_hash,
                version,
                staged,
                source_url,
            )
            _write_marker(staged, record)
            try:
                os.replace(staged, destination)
            except OSError as exc:
                raise InstallError(f"Could not place plugin in {destination}: {exc}") from exc
            try:
                self._save_record(record)
            except Exception as exc:
                try:
                    shutil.rmtree(destination)
                except OSError as cleanup_error:
                    raise InstallError(
                        f"Could not save install metadata or clean up {destination}: "
                        f"{cleanup_error}"
                    ) from exc
                raise
        return record

    def planned_directory(self, plugin: Plugin) -> str:
        """Choose a safe destination name without creating or changing anything."""
        directory = _safe_slug(plugin.title, plugin.plugin_id)
        destination = self.plugin_root / directory
        if destination.exists() or destination.is_symlink():
            directory = f"{directory}-{plugin.plugin_id}"
            destination = self.plugin_root / directory
        if destination.exists() or destination.is_symlink():
            raise InstallError(
                f"Refusing to overwrite an existing plugin directory: {destination}."
            )
        return directory

    def update(
        self,
        plugin: Plugin,
        archive: Path,
        version: str | None = None,
        force: bool = False,
        source_url: str | None = None,
    ) -> InstallRecord:
        self._validate_plugin_id(plugin.plugin_id)
        records = self.list_installed()
        current = records.get(plugin.plugin_id)
        if current is None:
            raise InstallError(f"{plugin.title} is not managed as installed; use install first.")
        destination = self._owned_directory(current)
        package_hash = _sha256_file(archive)
        modified_files = self._modified_files(destination, current)
        if (
            package_hash == current.artifact_sha256
            and version == current.version
            and not modified_files
        ):
            return current
        if modified_files and not force:
            raise InstallError(
                "Locally modified plugin files would be replaced: "
                f"{', '.join(modified_files)}. Re-run with --force to replace them."
            )

        with self._prepared_plugin(archive) as staged:
            record = self._record(
                plugin,
                current.directory,
                archive,
                package_hash,
                version,
                staged,
                source_url if source_url is not None else current.source_url,
            )
            _write_marker(staged, record)
            backup = self._temporary_sibling(destination, "update-backup")
            old_moved = False
            new_moved = False
            try:
                os.replace(destination, backup)
                old_moved = True
                os.replace(staged, destination)
                new_moved = True
                self._save_record(record)
            except Exception as exc:
                try:
                    if new_moved and destination.exists():
                        shutil.rmtree(destination)
                    if old_moved and backup.exists():
                        os.replace(backup, destination)
                except OSError as rollback_error:
                    raise InstallError(
                        f"Plugin update failed and rollback is incomplete; backup remains at "
                        f"{backup}: {rollback_error}"
                    ) from exc
                if isinstance(exc, OSError):
                    raise InstallError(f"Could not update {plugin.title}: {exc}") from exc
                raise
            try:
                shutil.rmtree(backup)
            except OSError as exc:
                raise InstallError(
                    f"Plugin updated, but old files remain in backup directory {backup}: {exc}"
                ) from exc
        return record

    def uninstall(self, plugin_id: str, force: bool = False) -> UninstallResult:
        self._validate_plugin_id(plugin_id)
        records = self.list_installed()
        record = records.get(plugin_id)
        if record is None:
            raise InstallError(f"Plugin {plugin_id} is not managed as installed.")
        destination = self._owned_directory(record)
        preserved_files = (
            () if force else self._modified_files(destination, record, unknown_is_modified=True)
        )
        backup = self._temporary_sibling(destination, "uninstall")
        try:
            os.replace(destination, backup)
            if preserved_files:
                shutil.copytree(backup, destination)
                preserve = set(preserved_files)
                for relative in record.owned_files:
                    if relative not in preserve:
                        (destination / relative).unlink(missing_ok=True)
                (destination / INSTALL_MARKER).unlink(missing_ok=True)
                _remove_empty_directories(destination, record.owned_directories)
            remaining = {key: value for key, value in records.items() if key != plugin_id}
            self.manifest_store.save({key: value.to_mapping() for key, value in remaining.items()})
        except Exception as exc:
            try:
                if destination.exists():
                    shutil.rmtree(destination)
                if backup.exists():
                    os.replace(backup, destination)
            except OSError as rollback_error:
                raise InstallError(
                    f"Uninstall failed and plugin files remain in backup directory {backup}: "
                    f"{rollback_error}"
                ) from exc
            if isinstance(exc, OSError):
                raise InstallError(f"Could not uninstall plugin {plugin_id}: {exc}") from exc
            raise
        try:
            shutil.rmtree(backup)
        except OSError as exc:
            raise InstallError(
                f"Plugin was removed from the manifest, but backup files remain at {backup}: {exc}"
            ) from exc
        return UninstallResult(record, preserved_files)

    def modified_files(self, plugin_id: str) -> tuple[str, ...]:
        """List locally modified managed files without changing them."""
        record = self.list_installed().get(plugin_id)
        if record is None:
            raise InstallError(f"Plugin {plugin_id} is not managed as installed.")
        destination = self._owned_directory(record)
        return self._modified_files(destination, record)

    def _modified_files(
        self,
        directory: Path,
        record: InstallRecord,
        *,
        unknown_is_modified: bool = True,
    ) -> tuple[str, ...]:
        expected = dict(record.owned_file_hashes)
        modified: list[str] = []
        for relative in record.owned_files:
            path = directory / relative
            if not path.exists():
                continue
            digest = expected.get(relative)
            if digest is None:
                if unknown_is_modified:
                    modified.append(relative)
                continue
            try:
                actual = _sha256_file(path)
            except InstallError:
                modified.append(relative)
                continue
            if actual != digest:
                modified.append(relative)
        return tuple(modified)

    def _prepare_root(self) -> None:
        if self.plugin_root.is_symlink():
            raise InstallError(f"Plugin directory cannot be a symlink: {self.plugin_root}.")
        try:
            self.plugin_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise InstallError(
                f"Could not create plugin directory {self.plugin_root}: {exc}"
            ) from exc
        if not self.plugin_root.is_dir():
            raise InstallError(f"Plugin path is not a directory: {self.plugin_root}.")

    @contextmanager
    def _prepared_plugin(self, archive: Path) -> Iterator[Path]:
        self._prepare_root()
        try:
            with tempfile.TemporaryDirectory(
                prefix=f".{self.plugin_root.name}.install-", dir=self.plugin_root.parent
            ) as temporary:
                work = Path(temporary)
                extracted = work / "archive"
                staged = work / "plugin"
                extracted.mkdir()
                try:
                    _extract_package(Path(archive), extracted, self.architecture)
                    _reject_external_install_hooks(extracted)
                    _build_plugin_layout(extracted, staged, self.system)
                except InstallError:
                    raise
                except (OSError, tarfile.TarError, zipfile.BadZipFile, ValueError) as exc:
                    raise InstallError(
                        f"Could not prepare plugin archive {archive}: {exc}"
                    ) from exc
                yield staged
        except OSError as exc:
            raise InstallError(f"Could not create or clean the staging directory: {exc}") from exc

    def _record(
        self,
        plugin: Plugin,
        directory: str,
        archive: Path,
        package_hash: str,
        version: str | None,
        staged: Path,
        source_url: str | None = None,
    ) -> InstallRecord:
        owned_files, owned_directories, owned_file_hashes = _tree_ownership(staged)
        return InstallRecord(
            plugin_id=plugin.plugin_id,
            title=plugin.title,
            version=version,
            directory=directory,
            plugin_root=str(self.plugin_root.resolve()),
            artifact_name=Path(archive).name,
            artifact_sha256=package_hash,
            installed_at=int(self.clock()),
            owned_files=owned_files,
            owned_directories=owned_directories,
            owned_file_hashes=owned_file_hashes,
            source_url=source_url,
        )

    @staticmethod
    def _validate_plugin_id(plugin_id: str) -> None:
        if (
            not plugin_id.isdecimal()
            and not _LOCAL_PLUGIN_ID.fullmatch(plugin_id)
            and not _REPOSITORY_PLUGIN_ID.fullmatch(plugin_id)
        ):
            raise InstallError(
                "Plugin IDs must be numeric OBS forum resource IDs or safe local IDs "
                "beginning with 'local-', or stable GitHub repository IDs."
            )

    def _save_record(self, record: InstallRecord) -> None:
        records = self.list_installed()
        records[record.plugin_id] = record
        self.manifest_store.save({key: value.to_mapping() for key, value in records.items()})

    def _owned_directory(self, record: InstallRecord) -> Path:
        self._prepare_root()
        root = self.plugin_root.resolve()
        if Path(record.plugin_root).resolve() != root:
            raise InstallError(
                f"{record.title} is recorded in a different plugin directory: {record.plugin_root}."
            )
        if (
            not record.directory
            or record.directory in {".", ".."}
            or not _SAFE_COMPONENT.fullmatch(record.directory)
        ):
            raise InstallError(f"Unsafe install directory recorded for {record.title}.")
        destination = self.plugin_root / record.directory
        if destination.is_symlink() or not destination.is_dir():
            raise InstallError(f"Managed plugin directory is missing or unsafe: {destination}.")
        marker = destination / INSTALL_MARKER
        if marker.is_symlink() or not marker.is_file():
            raise InstallError(
                f"Ownership marker is missing for {record.title}; refusing to remove it."
            )
        try:
            marker_data = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise InstallError(f"Could not verify ownership of {destination}.") from exc
        if (
            not isinstance(marker_data, Mapping)
            or marker_data.get("plugin_id") != record.plugin_id
            or marker_data.get("artifact_sha256") != record.artifact_sha256
            or marker_data.get("owned_files_sha256") != _ownership_digest(record.owned_files)
            or marker_data.get("owned_directories_sha256")
            != _ownership_digest(record.owned_directories)
            or (
                record.owned_file_hashes
                and marker_data.get("owned_file_hashes_sha256")
                != _ownership_hash_digest(record.owned_file_hashes)
            )
        ):
            raise InstallError(
                f"Ownership marker does not match {record.title}; refusing to change it."
            )
        expected_files = {*record.owned_files, INSTALL_MARKER}
        expected_directories = set(record.owned_directories)
        for child in destination.rglob("*"):
            relative = child.relative_to(destination).as_posix()
            if child.is_symlink():
                raise InstallError(
                    f"Untracked symlink found in {record.title}; refusing to change it: {relative}"
                )
            if child.is_dir():
                if relative not in expected_directories:
                    raise InstallError(
                        f"Untracked directory found in {record.title}; refusing to change it: "
                        f"{relative}"
                    )
            elif child.is_file():
                if relative not in expected_files:
                    raise InstallError(
                        f"Untracked file found in {record.title}; refusing to change it: {relative}"
                    )
            else:
                raise InstallError(
                    f"Untracked special file found in {record.title}; refusing to change it: "
                    f"{relative}"
                )
        return destination

    @staticmethod
    def _temporary_sibling(path: Path, purpose: str) -> Path:
        return path.parent.parent / f".{path.parent.name}.{path.name}.{purpose}-{uuid4().hex}"


def _safe_slug(title: str, plugin_id: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.casefold()).strip("-")[:64].strip("-")
    return slug or f"obs-plugin-{plugin_id}"


def _recorded_paths(value: Any, field: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(path, str) for path in value):
        raise InstallError(f"Invalid {field} in installed plugin manifest.")
    paths = tuple(value)
    for path in paths:
        relative = PurePosixPath(path)
        if (
            not path
            or "\\" in path
            or relative.is_absolute()
            or any(part in {"", ".", ".."} for part in relative.parts)
            or relative.as_posix() != path
        ):
            raise InstallError(f"Unsafe path in installed plugin manifest: {path!r}.")
    if len(paths) != len(set(paths)):
        raise InstallError(f"Duplicate path in installed plugin manifest: {field}.")
    return paths


def _tree_ownership(
    directory: Path,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[tuple[str, str], ...]]:
    files: list[str] = []
    directories: list[str] = []
    hashes: list[tuple[str, str]] = []
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory).as_posix()
        if path.is_symlink():
            raise InstallError(f"Refusing to own a symbolic link in a prepared plugin: {relative}")
        if path.is_dir():
            directories.append(relative)
        elif path.is_file():
            files.append(relative)
            hashes.append((relative, _sha256_file(path)))
        else:
            raise InstallError(f"Refusing to own a special file in a prepared plugin: {relative}")
    return tuple(files), tuple(directories), tuple(hashes)


def _ownership_digest(paths: tuple[str, ...]) -> str:
    return hashlib.sha256("\n".join(sorted(paths)).encode("utf-8")).hexdigest()


def _ownership_hash_digest(hashes: tuple[tuple[str, str], ...]) -> str:
    encoded = "\n".join(f"{path}\0{digest}" for path, digest in sorted(hashes))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _recorded_hashes(value: Any) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, Mapping):
        raise InstallError("Invalid owned_file_hashes in installed plugin manifest.")
    hashes: list[tuple[str, str]] = []
    for path, digest in value.items():
        if not isinstance(path, str) or not isinstance(digest, str):
            raise InstallError("Invalid owned_file_hashes in installed plugin manifest.")
        _recorded_paths([path], "owned_file_hashes")
        if not re.fullmatch(r"[a-fA-F0-9]{64}", digest):
            raise InstallError(f"Invalid file SHA-256 in installed plugin manifest: {path!r}.")
        hashes.append((path, digest.casefold()))
    return tuple(sorted(hashes))


def _remove_empty_directories(root: Path, directories: tuple[str, ...]) -> None:
    for relative in sorted(directories, key=lambda item: item.count("/"), reverse=True):
        path = root / relative
        try:
            path.rmdir()
        except OSError:
            continue


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with Path(path).open("rb") as artifact:
            while chunk := artifact.read(1024 * 1024):
                digest.update(chunk)
    except OSError as exc:
        raise InstallError(f"Could not read plugin package {path}: {exc}") from exc
    return digest.hexdigest()


def _write_marker(directory: Path, record: InstallRecord) -> None:
    marker = directory / INSTALL_MARKER
    try:
        with marker.open("x", encoding="utf-8") as marker_file:
            json.dump(
                {
                    "schema_version": 1,
                    "plugin_id": record.plugin_id,
                    "artifact_sha256": record.artifact_sha256,
                    "owned_files_sha256": _ownership_digest(record.owned_files),
                    "owned_directories_sha256": _ownership_digest(record.owned_directories),
                    "owned_file_hashes_sha256": _ownership_hash_digest(record.owned_file_hashes),
                },
                marker_file,
                sort_keys=True,
            )
            marker_file.write("\n")
    except OSError as exc:
        raise InstallError(f"Could not write plugin ownership marker: {exc}") from exc


def _archive_path(destination: Path, member_name: str, root: Path) -> Path:
    if "\x00" in member_name:
        raise InstallError("Archive contains a path with a NUL character.")
    normalized = member_name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[a-zA-Z]:", normalized):
        raise InstallError(f"Archive contains an absolute path: {member_name!r}.")
    relative = PurePosixPath(normalized)
    if not relative.parts or any(part in {"..", "."} for part in relative.parts):
        raise InstallError(f"Archive contains an unsafe path: {member_name!r}.")
    if relative.name == INSTALL_MARKER:
        raise InstallError("Archive uses a reserved OBS Plugin Manager ownership marker name.")
    target = destination.joinpath(*relative.parts)
    try:
        target.resolve(strict=False).relative_to(root.resolve())
    except ValueError as exc:
        raise InstallError(f"Archive path escapes extraction root: {member_name!r}.") from exc
    return target


def _copy_limited(source: BinaryIO, target: Path, budget: list[int], declared_size: int) -> None:
    if declared_size < 0 or budget[0] + declared_size > MAX_UNPACKED_BYTES:
        raise InstallError("Plugin archive exceeds the unpacked-size limit.")
    written = 0
    with target.open("wb") as output:
        while chunk := source.read(1024 * 1024):
            written += len(chunk)
            budget[0] += len(chunk)
            if budget[0] > MAX_UNPACKED_BYTES or written > declared_size:
                raise InstallError("Plugin archive exceeds the unpacked-size limit.")
            output.write(chunk)
    if written != declared_size:
        raise InstallError("Plugin archive contains a truncated file.")


def _extract_tar(archive: tarfile.TarFile, destination: Path) -> None:
    budget = [0]
    seen_files: set[str] = set()
    for entry_count, member in enumerate(archive, start=1):
        if entry_count > MAX_ARCHIVE_ENTRIES:
            raise InstallError("Plugin archive contains too many entries.")
        target = _archive_path(destination, member.name, destination)
        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        if not member.isfile():
            raise InstallError(
                f"Plugin archive contains an unsupported link or special file: {member.name}"
            )
        key = member.name.replace("\\", "/").casefold()
        if key in seen_files:
            raise InstallError(f"Plugin archive contains duplicate path {member.name!r}.")
        seen_files.add(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        source = archive.extractfile(member)
        if source is None:
            raise InstallError(f"Could not read archive entry {member.name}.")
        with source:
            _copy_limited(source, target, budget, member.size)
        target.chmod(0o755 if member.mode & 0o111 else 0o644)


def _validate_zip_directory(path: Path) -> None:
    """Bound ZIP central-directory parsing before ZipFile materializes ZipInfo objects.

    The stdlib exposes no public central-directory preflight API. Its end-record reader handles
    comments and ZIP64 offsets without materializing per-entry objects; then this function scans
    only fixed-size headers and seeks over variable fields.
    """
    try:
        with path.open("rb") as package:
            end_record = zipfile._EndRecData(package)
            if end_record is None:
                return

            declared_entries = end_record[zipfile._ECD_ENTRIES_TOTAL]
            directory_size = end_record[zipfile._ECD_SIZE]
            directory_end = end_record[zipfile._ECD_LOCATION]
            if declared_entries > MAX_ARCHIVE_ENTRIES:
                raise InstallError("Plugin archive contains too many entries.")
            if directory_size > MAX_ZIP_CENTRAL_DIRECTORY_BYTES:
                raise InstallError("Plugin archive metadata exceeds the central-directory limit.")
            directory_start = directory_end - directory_size
            if directory_size < 0 or directory_start < 0:
                raise InstallError("Plugin archive contains an invalid ZIP central directory.")

            package.seek(directory_start)
            consumed = 0
            actual_entries = 0
            while consumed < directory_size:
                header = package.read(46)
                if len(header) != 46 or header[:4] != b"PK\x01\x02":
                    raise InstallError("Plugin archive contains an invalid ZIP central directory.")
                filename_size, extra_size, comment_size = struct.unpack_from("<HHH", header, 28)
                entry_size = 46 + filename_size + extra_size + comment_size
                if consumed + entry_size > directory_size:
                    raise InstallError("Plugin archive contains a truncated ZIP central directory.")
                package.seek(filename_size + extra_size + comment_size, os.SEEK_CUR)
                consumed += entry_size
                actual_entries += 1
                if actual_entries > MAX_ARCHIVE_ENTRIES:
                    raise InstallError("Plugin archive contains too many entries.")
    except InstallError:
        raise
    except (OSError, zipfile.BadZipFile, IndexError, struct.error) as exc:
        raise InstallError(f"Invalid ZIP plugin archive: {exc}") from exc


def _extract_zip(path: Path, destination: Path) -> None:
    _validate_zip_directory(path)
    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise InstallError(f"Invalid ZIP plugin archive: {exc}") from exc
    with archive:
        entries = archive.infolist()
        if len(entries) > MAX_ARCHIVE_ENTRIES:
            raise InstallError("Plugin archive contains too many entries.")
        budget = [0]
        seen: set[str] = set()
        for entry in entries:
            key = entry.filename.replace("\\", "/").casefold()
            if key in seen:
                raise InstallError(f"Plugin archive contains duplicate path {entry.filename!r}.")
            seen.add(key)
            target = _archive_path(destination, entry.filename, destination)
            mode = entry.external_attr >> 16
            file_type = stat.S_IFMT(mode)
            if file_type not in {0, stat.S_IFREG, stat.S_IFDIR}:
                raise InstallError(
                    f"Plugin archive contains an unsupported link or file: {entry.filename}"
                )
            if entry.is_dir() or stat.S_ISDIR(mode):
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry) as source:
                _copy_limited(source, target, budget, entry.file_size)
            target.chmod(0o755 if mode & 0o111 else 0o644)


def _extract_deb(path: Path, destination: Path) -> None:
    """Extract a Debian data.tar payload without running package scripts."""
    with path.open("rb") as package:
        if package.read(8) != b"!<arch>\n":
            raise InstallError("Invalid Debian package header.")
        while header := package.read(60):
            if len(header) != 60 or header[58:60] != b"`\n":
                raise InstallError("Invalid Debian ar member header.")
            name = header[:16].decode("ascii", errors="replace").strip().rstrip("/")
            try:
                size = int(header[48:58].decode("ascii").strip())
            except ValueError as exc:
                raise InstallError("Invalid Debian package member size.") from exc
            if size < 0 or size > MAX_COMPRESSED_BYTES:
                raise InstallError("Debian package member exceeds the compressed-size limit.")
            if name.startswith("data.tar"):
                member_path = destination.parent / f".{destination.name}.data.tar"
                try:
                    with member_path.open("wb") as data_file:
                        remaining = size
                        while remaining:
                            chunk = package.read(min(1024 * 1024, remaining))
                            if not chunk:
                                raise InstallError("Debian package data member is truncated.")
                            data_file.write(chunk)
                            remaining -= len(chunk)
                    try:
                        with tarfile.open(member_path, mode="r:*") as data_archive:
                            _extract_tar(data_archive, destination)
                    except tarfile.TarError as exc:
                        raise InstallError(
                            f"Unsupported Debian data archive format {name!r}: {exc}"
                        ) from exc
                    return
                finally:
                    member_path.unlink(missing_ok=True)
            package.seek(size, os.SEEK_CUR)
            if size % 2:
                package.seek(1, os.SEEK_CUR)
    raise InstallError("Debian package does not contain a supported data.tar archive.")


class _CountingReader:
    """Track decompressed CPIO offsets while exposing exact reads and skips."""

    def __init__(self, source: BinaryIO) -> None:
        self.source = source
        self.position = 0

    def read(self, size: int) -> bytes:
        value = self.source.read(size)
        self.position += len(value)
        return value

    def read_exact(self, size: int) -> bytes:
        chunks = bytearray()
        while len(chunks) < size:
            chunk = self.read(size - len(chunks))
            if not chunk:
                raise InstallError("RPM contains a truncated CPIO payload.")
            chunks.extend(chunk)
        return bytes(chunks)

    def skip(self, size: int) -> None:
        remaining = size
        while remaining:
            chunk = self.read(min(remaining, 1024 * 1024))
            if not chunk:
                raise InstallError("RPM contains a truncated CPIO payload.")
            remaining -= len(chunk)


class _LimitedReader:
    """Expose only one CPIO member's payload to the bounded file copier."""

    def __init__(self, source: _CountingReader, size: int) -> None:
        self.source = source
        self.remaining = size

    def read(self, size: int = -1) -> bytes:
        if self.remaining <= 0:
            return b""
        chunk = self.source.read(self.remaining if size < 0 else min(size, self.remaining))
        self.remaining -= len(chunk)
        return chunk


@contextmanager
def _rpm_payload_stream(path: Path, offset: int, compression: bytes | str) -> Iterator[BinaryIO]:
    with path.open("rb") as package:
        package.seek(offset)
        codec = (
            compression.decode("ascii", errors="strict")
            if isinstance(compression, bytes)
            else compression
        )
        if codec in {"", "gzip"}:
            with gzip.GzipFile(fileobj=package, mode="rb") as payload:
                yield payload
        elif codec in {"none", "uncompressed", "ufdio"}:
            yield package
        elif codec == "bzip2":
            with bz2.BZ2File(package, mode="rb") as payload:
                yield payload
        elif codec in {"xz", "lzma"}:
            with lzma.LZMAFile(package, mode="rb") as payload:
                yield payload
        elif codec == "zstd":
            try:
                import zstandard
            except ImportError as exc:
                raise InstallError(
                    "Zstandard-compressed RPMs require the zstandard package."
                ) from exc
            with zstandard.ZstdDecompressor().stream_reader(package, closefd=False) as payload:
                yield payload
        else:
            raise InstallError(f"Unsupported RPM payload compression: {codec!r}.")


def _extract_newc_cpio(payload: BinaryIO, destination: Path) -> None:
    reader = _CountingReader(payload)
    budget = [0]
    seen: dict[str, int] = {}
    entries = 0
    while True:
        header = reader.read(110)
        if not header:
            raise InstallError("RPM CPIO payload has no trailer entry.")
        if len(header) != 110 or header[:6] != b"070701":
            raise InstallError("RPM contains an unsupported or invalid CPIO payload.")
        try:
            fields = [int(header[index : index + 8], 16) for index in range(6, 110, 8)]
            mode = fields[1]
            link_count = fields[4]
            file_size = fields[6]
            name_size = fields[11]
        except ValueError as exc:
            raise InstallError("RPM CPIO header contains invalid numeric fields.") from exc
        if not 1 <= name_size <= MAX_RPM_FILENAME_BYTES:
            raise InstallError("RPM CPIO entry has an invalid filename length.")

        raw_name = reader.read_exact(name_size)
        if not raw_name.endswith(b"\x00") or b"\x00" in raw_name[:-1]:
            raise InstallError("RPM CPIO entry contains an invalid filename.")
        try:
            name = raw_name[:-1].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InstallError("RPM CPIO entry filename is not valid UTF-8.") from exc
        reader.skip((-reader.position) % 4)

        if name == "TRAILER!!!":
            if file_size:
                raise InstallError("RPM CPIO trailer unexpectedly contains file data.")
            return

        entries += 1
        if entries > MAX_ARCHIVE_ENTRIES:
            raise InstallError("Plugin RPM contains too many entries.")
        while name.startswith("./"):
            name = name[2:]
        if name in {"", "."}:
            if file_size:
                raise InstallError("RPM CPIO root entry unexpectedly contains file data.")
            continue

        file_type = stat.S_IFMT(mode)
        if file_type == stat.S_IFLNK:
            raise InstallError(f"Plugin RPM contains an unsupported symbolic link: {name}")
        if file_type not in {stat.S_IFDIR, stat.S_IFREG}:
            raise InstallError(f"Plugin RPM contains an unsupported special file: {name}")
        if file_type == stat.S_IFREG and link_count > 1:
            raise InstallError(f"Plugin RPM contains an unsupported hard link: {name}")

        target = _archive_path(destination, name, destination)
        key = name.replace("\\", "/").casefold()
        previous_type = seen.get(key)
        if previous_type is not None and not (previous_type == file_type == stat.S_IFDIR):
            raise InstallError(f"Plugin RPM contains duplicate path {name!r}.")
        seen[key] = file_type

        if file_type == stat.S_IFDIR:
            if file_size:
                raise InstallError(f"RPM directory entry unexpectedly contains data: {name}")
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            source = _LimitedReader(reader, file_size)
            _copy_limited(source, target, budget, file_size)
            target.chmod(0o755 if mode & 0o111 else 0o644)
        reader.skip((-reader.position) % 4)


def _normalize_rpm_architecture(value: bytes | str) -> str:
    try:
        architecture = (
            (value.decode("ascii", errors="strict") if isinstance(value, bytes) else value)
            .strip()
            .casefold()
        )
    except UnicodeDecodeError as exc:
        raise InstallError("RPM package has an invalid architecture tag.") from exc
    if not architecture:
        raise InstallError("RPM package does not declare an architecture.")
    return _RPM_ARCH_ALIASES.get(architecture, architecture)


def _validate_rpm_architecture(package_arch: Any, host_architecture: str) -> None:
    if not isinstance(package_arch, (bytes, str)):
        raise InstallError("RPM package does not declare an architecture.")
    normalized_package_arch = _normalize_rpm_architecture(package_arch)
    if normalized_package_arch == "noarch":
        return
    normalized_host_arch = _normalize_rpm_architecture(host_architecture)
    if normalized_package_arch != normalized_host_arch:
        raise InstallError(
            f"RPM package architecture {normalized_package_arch!r} does not match "
            f"host architecture {normalized_host_arch!r}."
        )


def _extract_rpm(
    path: Path,
    destination: Path,
    host_architecture: str | None = None,
) -> None:
    """Extract a bounded RPM CPIO payload without installing the package or running scripts."""
    try:
        import rpmfile
    except ImportError as exc:
        raise InstallError("RPM support requires the rpmfile package.") from exc

    try:
        with rpmfile.open(path) as archive:
            offset = archive.data_offset
            compression = archive.headers.get("archive_compression", b"")
            _validate_rpm_architecture(
                archive.headers.get("arch"),
                host_architecture or platform.machine(),
            )
        with _rpm_payload_stream(path, offset, compression) as payload:
            _extract_newc_cpio(payload, destination)
    except InstallError:
        raise
    except Exception as exc:
        raise InstallError(f"Invalid or unsupported RPM package {path}: {exc}") from exc


def _extract_package(
    archive: Path,
    destination: Path,
    host_architecture: str | None = None,
) -> None:
    try:
        size = archive.stat().st_size
    except OSError as exc:
        raise InstallError(f"Could not read plugin package {archive}: {exc}") from exc
    if size > MAX_COMPRESSED_BYTES:
        raise InstallError("Plugin archive exceeds the compressed-size limit.")
    with archive.open("rb") as package:
        signature = package.read(8)
    if signature == b"!<arch>\n":
        _extract_deb(archive, destination)
    elif signature.startswith(b"\xed\xab\xee\xdb"):
        _extract_rpm(archive, destination, host_architecture)
    elif zipfile.is_zipfile(archive):
        _extract_zip(archive, destination)
    else:
        try:
            with tarfile.open(archive, mode="r:*") as tar_archive:
                _extract_tar(tar_archive, destination)
        except tarfile.TarError as exc:
            raise InstallError(
                "Unsupported plugin package; use a ZIP, TAR, TAR.GZ, TAR.XZ, Debian, or RPM "
                "package."
            ) from exc


def _reject_external_install_hooks(extracted: Path) -> None:
    """Avoid claiming success when a package requires an external install script."""
    hook_names = {"install", "install.sh", "setup", "setup.sh", "postinstall.sh", "post-install.sh"}
    hooks = sorted(
        path.relative_to(extracted).as_posix()
        for path in extracted.rglob("*")
        if path.is_file() and path.name.casefold() in hook_names
    )
    if hooks:
        raise InstallError(
            "Package contains external installation script(s): "
            f"{', '.join(hooks)}. OBS Plugin Manager never executes package scripts; "
            "additional system or desktop setup may be required, so this package was not installed."
        )


def _is_linux_plugin_binary(path: Path) -> bool:
    name = path.name.casefold()
    return name.endswith(".so") or re.search(r"\.so\.\d", name) is not None


def _copy_tree(source: Path, destination: Path) -> None:
    if source.is_dir():
        shutil.copytree(source, destination, dirs_exist_ok=True, symlinks=False)


def _build_plugin_layout(extracted: Path, destination: Path, system: str) -> None:
    if system.casefold() != "linux":
        raise InstallError("Only Linux plugin archives can be installed by this version.")
    binaries = [
        path for path in extracted.rglob("*") if path.is_file() and _is_linux_plugin_binary(path)
    ]
    if not binaries:
        raise InstallError("Archive does not contain a Linux OBS plugin shared library (.so).")

    direct_bins: set[Path] = set()
    obs_bins: set[Path] = set()
    module_roots: set[Path] = set()
    for binary in binaries:
        parts = binary.relative_to(extracted).parts
        folded_parts = [part.casefold() for part in parts]
        for index in range(len(folded_parts) - 1):
            if folded_parts[index : index + 2] == ["obs-modules", "plugins"]:
                module_roots.add(extracted.joinpath(*parts[: index + 2]))
                break
        for index, part in enumerate(parts[:-2]):
            if part.casefold() == "bin" and parts[index + 1].casefold() in {
                "64bit",
                "x86_64",
                "amd64",
            }:
                direct_bins.add(binary.parents[len(parts) - index - 2])
                break
        else:
            if binary.parent.name.casefold() in {
                "64bit",
                "x86_64",
                "amd64",
                "obs-plugins",
            }:
                obs_bins.add(binary.parent)

    if sum(bool(layout) for layout in (direct_bins, obs_bins, module_roots)) > 1:
        raise InstallError("Archive contains more than one Linux plugin layout.")
    destination.mkdir(parents=True, exist_ok=True)
    if direct_bins:
        if len(direct_bins) != 1:
            raise InstallError("Archive contains multiple Linux plugin layouts.")
        bin_root = next(iter(direct_bins))
        if not (bin_root / "64bit").exists() and not (bin_root / "x86_64").exists():
            raise InstallError("Archive does not contain a supported 64-bit Linux plugin layout.")
        _copy_tree(bin_root, destination / "bin")
        data_roots = [bin_root.parent / "data"]
    elif obs_bins:
        if len(obs_bins) != 1:
            raise InstallError("Archive contains multiple Linux plugin binary directories.")
        binary_dir = next(iter(obs_bins))
        data_roots = [parent / "data" for parent in (binary_dir, *binary_dir.parents)]
        _copy_tree(binary_dir, destination / "bin" / "64bit")
    elif module_roots:
        if len(module_roots) != 1:
            raise InstallError("Archive contains multiple OBS module plugin directories.")
        module_root = next(iter(module_roots))
        module_binaries = [
            binary for binary in binaries if binary == module_root or module_root in binary.parents
        ]
        for binary in module_binaries:
            relative = binary.relative_to(module_root)
            target = destination / "bin" / "64bit" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(binary, target)
        module_data_roots = [
            extracted / "usr/share/obs/obs-modules/plugins",
            extracted / "usr/share/obs-studio/obs-modules/plugins",
        ]
        module_data_root = next((path for path in module_data_roots if path.is_dir()), None)
        if module_data_root is not None:
            _copy_tree(module_data_root, destination / "data" / "obs-modules" / "plugins")
        data_roots = []
    else:
        raise InstallError(
            "Could not identify an OBS plugin layout; expected bin/64bit, obs-plugins, "
            "or obs-modules/plugins."
        )

    data_roots.extend(
        candidate
        for candidate in (
            extracted / "usr/share/obs/obs-plugins",
            extracted / "usr/share/obs-studio/obs-plugins",
        )
    )
    data_root = next((candidate for candidate in data_roots if candidate.is_dir()), None)
    if data_root is not None:
        if data_root.name == "obs-plugins":
            _copy_tree(data_root, destination / "data" / "obs-plugins")
        else:
            _copy_tree(data_root, destination / "data")
    if not any(
        path.is_file() and _is_linux_plugin_binary(path)
        for path in (destination / "bin").rglob("*")
    ):
        raise InstallError("Prepared plugin directory does not contain a Linux shared library.")
