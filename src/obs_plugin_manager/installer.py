"""Safe, reversible installation of OBS plugins into the Linux user plugin directory."""

from __future__ import annotations

import bz2
import ctypes
import errno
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
import threading
import time
import zipfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from functools import wraps
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO
from uuid import uuid4

from obs_plugin_manager.errors import InstallError
from obs_plugin_manager.models import Plugin
from obs_plugin_manager.storage import CatalogStore, InstallManifestStore

try:
    import fcntl
except ImportError:  # pragma: no cover - import/use on Windows and macOS remains supported
    fcntl = None

INSTALLED_PLUGINS_SETTING = "installed_plugins"
INSTALL_MARKER = ".obs-plugin-manager-install.json"
TRANSACTION_JOURNAL = ".obs-plugin-manager-transaction.json"
_TRANSACTION_SCHEMA_VERSION = 1
_STAGE_PREFIX = ".obs-plugin-manager-stage-"
_BACKUP_PREFIX = ".obs-plugin-manager-backup-"
_TRANSACTION_ID = re.compile(r"^[a-f0-9]{32}$")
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
_LINUX_ELF_ARCHITECTURES = {
    "x86_64": (2, 1, 62),
    "aarch64": (2, 1, 183),
}
_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9._-]+$")
_LOCAL_PLUGIN_ID = re.compile(r"^local-[a-z0-9]+(?:-[a-z0-9]+)*$")
_REPOSITORY_PLUGIN_ID = re.compile(r"^repo-[a-z0-9]+(?:-[a-z0-9]+)*-[a-f0-9]{10}$")


def _root_locked(method: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(method)
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        with self._exclusive_root_lock():
            return method(self, *args, **kwargs)

    return wrapper


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def default_plugin_directory(system: str | None = None) -> Path:
    """Return OBS's per-user plugin directory for the host platform."""
    host = system or platform.system()
    if host == "Linux":
        config_home = os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
        return Path(config_home) / "obs-studio/plugins"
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
        self.plugin_root = Path(os.path.abspath(Path(plugin_root).expanduser()))
        self.manifest_store = InstallManifestStore(
            manifest_path or (self.plugin_root / ".obs-plugin-manager.json")
        )
        self.system = system or platform.system()
        self.architecture = architecture or platform.machine()
        self.clock = clock
        self.transaction_journal = self.plugin_root / TRANSACTION_JOURNAL
        self._thread_lock = threading.RLock()
        self._lock_depth = 0
        self._retained_backups: set[Path] = set()
        if self.system.casefold() != "linux":
            raise InstallError(
                "Safe plugin installation currently supports Linux user plugin directories only."
            )

    @property
    def retained_backups(self) -> tuple[Path, ...]:
        """Return verified backups retained because they contain modified files."""
        return tuple(sorted(self._retained_backups, key=str))

    @_root_locked
    def list_installed(self) -> dict[str, InstallRecord]:
        self._recover_pending_transaction()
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

    @_root_locked
    def install(
        self,
        plugin: Plugin,
        archive: Path,
        version: str | None = None,
        source_url: str | None = None,
    ) -> InstallRecord:
        self._validate_plugin_id(plugin.plugin_id)
        records = self.list_installed()
        if plugin.plugin_id in records:
            raise InstallError(f"{plugin.title} is already managed as installed.")
        self._prepare_root()
        package_hash = _sha256_file(archive)

        with self._prepared_plugin(archive) as staged:
            directory = _staged_module_directory(staged)
            self._validate_module_directory(directory)
            destination = self.plugin_root / directory
            if destination.exists() or destination.is_symlink():
                raise InstallError(
                    f"Refusing to overwrite an existing plugin directory: {destination}."
                )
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
            _fsync_tree(staged)
            after = dict(records)
            after[record.plugin_id] = record
            transaction = self._make_transaction(
                "install",
                record.plugin_id,
                old_record=None,
                new_record=record,
                before=records,
                after=after,
                stage=staged.name,
                backup=None,
            )
            self._write_transaction(transaction)
            transaction = self._read_transaction()
            try:
                _rename_noreplace(staged, destination)
                self._commit_manifest(transaction, after)
                self._finish_transaction(transaction)
            except Exception as exc:
                raise InstallError(
                    f"Could not complete install of {plugin.title}; recovery is pending: {exc}"
                ) from exc
        return record

    @_root_locked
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
            and _staged_module_directory(destination) == current.directory
        ):
            return current
        if modified_files and not force:
            raise InstallError(
                "Locally modified plugin files would be replaced: "
                f"{', '.join(modified_files)}. Re-run with --force to replace them."
            )

        with self._prepared_plugin(archive) as staged:
            module_directory = _staged_module_directory(staged)
            installed_module_directory = _staged_module_directory(destination)
            self._validate_module_directory(module_directory)
            if module_directory != installed_module_directory:
                raise InstallError(
                    f"Plugin module name changed from {installed_module_directory!r} to "
                    f"{module_directory!r}; refusing an update that would change the managed "
                    "plugin directory."
                )
            new_destination = self.plugin_root / module_directory
            if new_destination != destination and (
                new_destination.exists() or new_destination.is_symlink()
            ):
                raise InstallError(
                    f"Refusing to migrate plugin into an existing directory: {new_destination}."
                )
            record = self._record(
                plugin,
                module_directory,
                archive,
                package_hash,
                version,
                staged,
                source_url if source_url is not None else current.source_url,
            )
            _write_marker(staged, record)
            _fsync_tree(destination)
            _fsync_tree(staged)
            backup = self._transaction_path(_BACKUP_PREFIX)
            after = dict(records)
            after[record.plugin_id] = record
            transaction = self._make_transaction(
                "update",
                record.plugin_id,
                old_record=current,
                new_record=record,
                before=records,
                after=after,
                stage=staged.name,
                backup=backup.name,
            )
            self._write_transaction(transaction)
            transaction = self._read_transaction()
            try:
                _rename_noreplace(destination, backup)
                _rename_noreplace(staged, new_destination)
                self._commit_manifest(transaction, after)
                self._finish_transaction(transaction)
            except Exception as exc:
                raise InstallError(
                    f"Could not complete update of {plugin.title}; recovery is pending: {exc}"
                ) from exc
        return record

    @_root_locked
    def uninstall(self, plugin_id: str, force: bool = False) -> UninstallResult:
        self._validate_plugin_id(plugin_id)
        records = self.list_installed()
        record = records.get(plugin_id)
        if record is None:
            raise InstallError(f"Plugin {plugin_id} is not managed as installed.")
        destination = self._owned_directory(record)
        _fsync_tree(destination)
        preserved_files = (
            () if force else self._modified_files(destination, record, unknown_is_modified=True)
        )
        backup = self._transaction_path(_BACKUP_PREFIX)
        preserved_hashes = {
            relative: _sha256_file(destination / relative) for relative in preserved_files
        }
        preserve_stage: Path | None = None
        if preserved_files:
            preserve_stage = self._transaction_path(_STAGE_PREFIX)
            self._prepare_preserved_files(destination, preserve_stage, preserved_hashes)
        remaining = {key: value for key, value in records.items() if key != plugin_id}
        transaction = self._make_transaction(
            "uninstall",
            plugin_id,
            old_record=record,
            new_record=None,
            before=records,
            after=remaining,
            stage=preserve_stage.name if preserve_stage is not None else None,
            backup=backup.name,
            preserved_hashes=preserved_hashes,
        )
        self._write_transaction(transaction)
        transaction = self._read_transaction()
        try:
            _rename_noreplace(destination, backup)
            if preserve_stage is not None:
                _rename_noreplace(preserve_stage, destination)
            self._commit_manifest(transaction, remaining)
            self._finish_transaction(transaction)
        except Exception as exc:
            raise InstallError(
                f"Could not complete uninstall of {plugin_id}; recovery is pending: {exc}"
            ) from exc
        return UninstallResult(record, preserved_files)

    @_root_locked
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
    def _exclusive_root_lock(self) -> Iterator[None]:
        """Serialize reads and writes for this plugin root across manager processes."""
        with self._thread_lock:
            if self._lock_depth:
                self._lock_depth += 1
                try:
                    yield
                finally:
                    self._lock_depth -= 1
                return

            lock_parent = self.plugin_root.parent.resolve()
            lock_path = lock_parent / f".{self.plugin_root.name}.obs-plugin-manager.lock"
            try:
                lock_path.parent.mkdir(parents=True, exist_ok=True)
                if fcntl is not None:
                    flags = (
                        os.O_CREAT
                        | os.O_RDWR
                        | getattr(os, "O_CLOEXEC", 0)
                        | getattr(os, "O_NOFOLLOW", 0)
                    )
                    descriptor = os.open(lock_path, flags, 0o600)
                    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                        os.close(descriptor)
                        raise InstallError(f"Plugin lock is not a regular file: {lock_path}.")
                    lock_file = os.fdopen(descriptor, "a+b")
                else:
                    lock_file = lock_path.open("a+b")
            except OSError as exc:
                raise InstallError(
                    f"Could not lock plugin directory {self.plugin_root}: {exc}"
                ) from exc
            with lock_file:
                try:
                    if fcntl is not None:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                except OSError as exc:
                    raise InstallError(
                        f"Could not lock plugin directory {self.plugin_root}: {exc}"
                    ) from exc
                self._lock_depth = 1
                try:
                    yield
                finally:
                    self._lock_depth = 0
                    if fcntl is not None:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _make_transaction(
        self,
        operation: str,
        plugin_id: str,
        *,
        old_record: InstallRecord | None,
        new_record: InstallRecord | None,
        before: Mapping[str, InstallRecord],
        after: Mapping[str, InstallRecord],
        stage: str | None,
        backup: str | None,
        preserved_hashes: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        return {
            "schema_version": _TRANSACTION_SCHEMA_VERSION,
            "transaction_id": uuid4().hex,
            "operation": operation,
            "plugin_id": plugin_id,
            "stage": stage,
            "backup": backup,
            "before_manifest_sha256": self._records_digest(before),
            "after_manifest_sha256": self._records_digest(after),
            "old_record": old_record.to_mapping() if old_record is not None else None,
            "new_record": new_record.to_mapping() if new_record is not None else None,
            "preserved_file_hashes": dict(sorted((preserved_hashes or {}).items())),
        }

    @staticmethod
    def _records_digest(records: Mapping[str, InstallRecord]) -> str:
        serialized = {key: value.to_mapping() for key, value in sorted(records.items())}
        document = json.dumps(serialized, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(document.encode("utf-8")).hexdigest()

    def _load_records(self) -> dict[str, InstallRecord]:
        return self._parse_records(self.manifest_store.load() or {})

    def _commit_manifest(
        self,
        transaction: Mapping[str, Any],
        records: Mapping[str, InstallRecord],
    ) -> None:
        current = self._load_records()
        if self._records_digest(current) != transaction["before_manifest_sha256"]:
            raise InstallError(
                "Install manifest changed while a transaction was pending; "
                "refusing to overwrite it."
            )
        self._save_records(records)

    def _write_transaction(self, transaction: Mapping[str, Any]) -> None:
        self._prepare_root()
        if self.transaction_journal.exists() or self.transaction_journal.is_symlink():
            raise InstallError(
                f"Pending transaction journal already exists: {self.transaction_journal}."
            )
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.plugin_root,
                prefix=f".{TRANSACTION_JOURNAL}.",
                suffix=".tmp",
                delete=False,
            ) as temporary_file:
                json.dump(transaction, temporary_file, indent=2, sort_keys=True)
                temporary_file.write("\n")
                temporary_file.flush()
                os.fsync(temporary_file.fileno())
                temporary_path = Path(temporary_file.name)
            _rename_noreplace(temporary_path, self.transaction_journal)
        except (OSError, TypeError, ValueError) as exc:
            raise InstallError(f"Could not write transaction journal: {exc}") from exc
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def _read_transaction(self) -> dict[str, Any]:
        path = self.transaction_journal
        if path.is_symlink() or not path.is_file():
            raise InstallError(f"Transaction journal is not a regular file: {path}.")
        try:
            value = json.loads(
                path.read_text(encoding="utf-8"),
                object_pairs_hook=_unique_json_object,
            )
        except (OSError, UnicodeError, ValueError) as exc:
            raise InstallError(f"Could not read transaction journal {path}: {exc}") from exc
        expected_keys = {
            "schema_version",
            "transaction_id",
            "operation",
            "plugin_id",
            "stage",
            "backup",
            "before_manifest_sha256",
            "after_manifest_sha256",
            "old_record",
            "new_record",
            "preserved_file_hashes",
        }
        if not isinstance(value, dict) or set(value) != expected_keys:
            raise InstallError(f"Malformed transaction journal {path}.")
        if (
            value.get("schema_version") != _TRANSACTION_SCHEMA_VERSION
            or isinstance(value.get("schema_version"), bool)
            or not isinstance(value.get("transaction_id"), str)
            or not _TRANSACTION_ID.fullmatch(value["transaction_id"])
            or not isinstance(value.get("operation"), str)
            or value.get("operation") not in {"install", "update", "uninstall"}
            or not isinstance(value.get("plugin_id"), str)
            or not re.fullmatch(r"[a-z0-9-]+", value["plugin_id"])
        ):
            raise InstallError(f"Unsupported or malformed transaction journal {path}.")

        before_digest = value.get("before_manifest_sha256")
        after_digest = value.get("after_manifest_sha256")
        if (
            not isinstance(before_digest, str)
            or not re.fullmatch(r"[a-f0-9]{64}", before_digest)
            or not isinstance(after_digest, str)
            or not re.fullmatch(r"[a-f0-9]{64}", after_digest)
        ):
            raise InstallError(f"Malformed manifest state in transaction journal {path}.")

        operation = value["operation"]
        plugin_id = value["plugin_id"]
        try:
            self._validate_plugin_id(plugin_id)
        except InstallError as exc:
            raise InstallError(f"Invalid plugin ID in transaction journal {path}.") from exc
        old_record = self._journal_record(value["old_record"], plugin_id, "old_record")
        new_record = self._journal_record(value["new_record"], plugin_id, "new_record")
        if (
            (operation == "install" and (old_record is not None or new_record is None))
            or (operation == "update" and (old_record is None or new_record is None))
            or (operation == "uninstall" and (old_record is None or new_record is not None))
        ):
            raise InstallError(f"Malformed records in transaction journal {path}.")
        if (
            operation != "update"
            and old_record is not None
            and new_record is not None
            and old_record.directory != new_record.directory
        ):
            raise InstallError(
                f"Transaction journal changes the managed directory for {plugin_id}."
            )

        stage = value.get("stage")
        backup = value.get("backup")
        if stage is not None and not self._valid_transaction_component(stage, _STAGE_PREFIX):
            raise InstallError(f"Unsafe stage path in transaction journal {path}.")
        if backup is not None and not self._valid_transaction_component(backup, _BACKUP_PREFIX):
            raise InstallError(f"Unsafe backup path in transaction journal {path}.")
        if (
            (operation in {"install", "update"} and stage is None)
            or (operation == "install" and backup is not None)
            or (operation in {"update", "uninstall"} and backup is None)
        ):
            raise InstallError(f"Malformed transaction paths in journal {path}.")

        preserved_hashes = value.get("preserved_file_hashes")
        if not isinstance(preserved_hashes, dict):
            raise InstallError(f"Malformed preserved-file state in transaction journal {path}.")
        normalized_hashes: dict[str, str] = {}
        for relative, digest in preserved_hashes.items():
            if not isinstance(relative, str) or not isinstance(digest, str):
                raise InstallError(f"Malformed preserved-file state in transaction journal {path}.")
            _recorded_paths([relative], "preserved_file_hashes")
            if not re.fullmatch(r"[a-f0-9]{64}", digest):
                raise InstallError(f"Malformed preserved-file hash in transaction journal {path}.")
            normalized_hashes[relative] = digest
        if operation != "uninstall" and normalized_hashes:
            raise InstallError(f"Unexpected preserved files in transaction journal {path}.")
        if operation == "uninstall":
            if set(normalized_hashes) - set(old_record.owned_files):
                raise InstallError(f"Unexpected preserved paths in transaction journal {path}.")
            if bool(normalized_hashes) != (stage is not None):
                raise InstallError(f"Malformed preservation stage in transaction journal {path}.")

        value["old_record_object"] = old_record
        value["new_record_object"] = new_record
        value["preserved_file_hashes"] = normalized_hashes
        return value

    def _journal_record(
        self,
        raw: Any,
        plugin_id: str,
        field: str,
    ) -> InstallRecord | None:
        if raw is None:
            return None
        if not isinstance(raw, Mapping):
            raise InstallError(f"Malformed {field} in transaction journal.")
        record = InstallRecord.from_mapping(plugin_id, raw)
        if (
            record.plugin_root != str(self.plugin_root.resolve())
            or not record.directory
            or record.directory in {".", ".."}
            or not _SAFE_COMPONENT.fullmatch(record.directory)
        ):
            raise InstallError(f"Unsafe {field} in transaction journal.")
        self._validate_module_directory(record.directory)
        return record

    def _validate_module_directory(self, directory: str) -> None:
        destination = Path(os.path.abspath(self.plugin_root / directory))
        control_paths = {
            Path(os.path.abspath(self.transaction_journal)),
            Path(os.path.abspath(self.manifest_store.path)),
        }
        if destination in control_paths:
            raise InstallError(
                f"Plugin module name {directory!r} conflicts with an OBS Plugin Manager state file."
            )

    @staticmethod
    def _valid_transaction_component(value: Any, prefix: str) -> bool:
        return isinstance(value, str) and bool(
            re.fullmatch(re.escape(prefix) + r"[a-f0-9]{32}", value)
        )

    def _recover_pending_transaction(self) -> None:
        if self.plugin_root.is_symlink():
            if self.transaction_journal.exists() or self.transaction_journal.is_symlink():
                raise InstallError(f"Plugin directory cannot be a symlink: {self.plugin_root}.")
            return
        if self.transaction_journal.is_symlink():
            raise InstallError(
                f"Transaction journal cannot be a symlink: {self.transaction_journal}."
            )
        if not self.transaction_journal.exists():
            if self.plugin_root.is_dir():
                self._clean_stale_transaction_directories(self._managed_directories())
            return

        transaction = self._read_transaction()
        current = self._load_records()
        manifest_state = self._records_digest(current)
        if manifest_state == transaction["before_manifest_sha256"]:
            after = self._expected_after_records(transaction, current)
            if self._records_digest(after) != transaction["after_manifest_sha256"]:
                raise InstallError(
                    "Transaction journal's after-manifest digest does not match its records; "
                    "refusing recovery."
                )
            if transaction["operation"] == "install":
                stage = self.plugin_root / transaction["stage"]
                destination = self.plugin_root / transaction["new_record_object"].directory
                if (destination.exists() or destination.is_symlink()) and (
                    stage.exists() or stage.is_symlink()
                ):
                    self._abort_conflicted_install(transaction, stage, destination)
                    return
            self._roll_forward_transaction(transaction, current)
            current = self._load_records()
            if self._records_digest(current) != transaction["after_manifest_sha256"]:
                raise InstallError(
                    "Transaction recovery did not reach its expected manifest state."
                )
        elif manifest_state != transaction["after_manifest_sha256"]:
            raise InstallError(
                "Install manifest does not match either recorded transaction state; "
                "refusing recovery."
            )
        self._finish_transaction(transaction)

    def _expected_after_records(
        self,
        transaction: Mapping[str, Any],
        current: Mapping[str, InstallRecord],
    ) -> dict[str, InstallRecord]:
        operation = transaction["operation"]
        plugin_id = transaction["plugin_id"]
        old_record = transaction["old_record_object"]
        new_record = transaction["new_record_object"]
        after = dict(current)
        if operation == "install":
            if plugin_id in current:
                raise InstallError(
                    "Install transaction conflicts with an existing manifest record."
                )
            after[plugin_id] = new_record
        elif operation == "update":
            if current.get(plugin_id) != old_record:
                raise InstallError(
                    "Update transaction does not match the previous manifest record."
                )
            after[plugin_id] = new_record
        else:
            if current.get(plugin_id) != old_record:
                raise InstallError(
                    "Uninstall transaction does not match the previous manifest record."
                )
            after.pop(plugin_id, None)
        return after

    def _abort_conflicted_install(
        self,
        transaction: Mapping[str, Any],
        stage: Path,
        destination: Path,
    ) -> None:
        record = transaction["new_record_object"]
        if self._is_owned_tree(destination, record):
            raise InstallError(
                "Install transaction has both a published destination and a staged directory."
            )
        self._verify_owned_tree(stage, record)
        if self._modified_files(stage, record):
            raise InstallError(
                f"Refusing to discard modified staged plugin data at {stage}; recovery is pending."
            )
        self.transaction_journal.unlink()
        _fsync_directory_strict(self.plugin_root)
        if not self._cleanup_owned_directory(stage, record, {}):
            raise InstallError(
                f"Install was aborted, but modified staged plugin data remains at {stage}."
            )

    def _roll_forward_transaction(
        self,
        transaction: Mapping[str, Any],
        current: Mapping[str, InstallRecord],
    ) -> None:
        operation = transaction["operation"]
        plugin_id = transaction["plugin_id"]
        old_record = transaction["old_record_object"]
        new_record = transaction["new_record_object"]
        stage_name = transaction["stage"]
        backup_name = transaction["backup"]
        stage = self.plugin_root / stage_name if stage_name is not None else None
        backup = self.plugin_root / backup_name if backup_name is not None else None
        destination_record = new_record if operation != "uninstall" else old_record
        destination = self.plugin_root / destination_record.directory

        after = dict(current)
        if operation == "install":
            if plugin_id in current:
                raise InstallError(
                    "Install transaction conflicts with an existing manifest record."
                )
            if destination.exists() or destination.is_symlink():
                if stage is None or stage.exists():
                    raise InstallError("Install transaction has ambiguous stage/destination paths.")
                self._verify_owned_tree(destination, new_record)
            else:
                if stage is None or not stage.exists():
                    raise InstallError("Install transaction lost its staged plugin directory.")
                self._verify_owned_tree(stage, new_record)
                _rename_noreplace(stage, destination)
            after[plugin_id] = new_record

        elif operation == "update":
            if current.get(plugin_id) != old_record:
                raise InstallError(
                    "Update transaction does not match the previous manifest record."
                )
            if stage is None or backup is None:
                raise InstallError("Update transaction is missing a stage or backup path.")
            old_destination = self.plugin_root / old_record.directory
            if backup.exists() or backup.is_symlink():
                self._verify_owned_tree(backup, old_record)
                if destination.exists() or destination.is_symlink():
                    if stage.exists() or not self._is_owned_tree(destination, new_record):
                        raise InstallError("Update transaction has ambiguous destination paths.")
                else:
                    if not stage.exists():
                        raise InstallError("Update transaction lost its staged plugin directory.")
                    self._verify_owned_tree(stage, new_record)
                    _rename_noreplace(stage, destination)
            else:
                if (
                    old_destination.is_symlink()
                    or not old_destination.is_dir()
                    or not stage.exists()
                ):
                    raise InstallError("Update transaction has ambiguous original plugin paths.")
                if destination != old_destination and (
                    destination.exists() or destination.is_symlink()
                ):
                    raise InstallError("Update transaction destination is already occupied.")
                self._verify_owned_tree(old_destination, old_record)
                self._verify_owned_tree(stage, new_record)
                _rename_noreplace(old_destination, backup)
                _rename_noreplace(stage, destination)
            after[plugin_id] = new_record

        else:
            if current.get(plugin_id) != old_record:
                raise InstallError(
                    "Uninstall transaction does not match the previous manifest record."
                )
            if backup is None:
                raise InstallError("Uninstall transaction is missing its backup path.")
            hashes = transaction["preserved_file_hashes"]
            if backup.exists() or backup.is_symlink():
                self._verify_owned_tree(backup, old_record)
            else:
                if destination.is_symlink() or not destination.is_dir():
                    raise InstallError("Uninstall transaction lost its original plugin directory.")
                self._verify_owned_tree(destination, old_record)
                _rename_noreplace(destination, backup)
            if hashes:
                if stage is None:
                    raise InstallError("Uninstall transaction is missing its preservation stage.")
                if destination.exists() or destination.is_symlink():
                    if stage.exists():
                        raise InstallError("Uninstall transaction has duplicate preservation data.")
                    self._validate_preserved_tree(destination, hashes)
                else:
                    if not stage.exists():
                        raise InstallError("Uninstall transaction lost locally modified files.")
                    self._validate_preserved_tree(stage, hashes)
                    self._validate_backup_preserved_files(backup, hashes)
                    _rename_noreplace(stage, destination)
            elif (
                destination.exists()
                or destination.is_symlink()
                or (stage is not None and stage.exists())
            ):
                raise InstallError("Uninstall transaction has unexpected destination data.")
            after.pop(plugin_id, None)

        self._commit_manifest(transaction, after)

    def _is_owned_tree(self, directory: Path, record: InstallRecord) -> bool:
        try:
            self._verify_owned_tree(directory, record)
        except InstallError:
            return False
        return True

    def _finish_transaction(self, transaction: Mapping[str, Any]) -> None:
        current = self._load_records()
        if self._records_digest(current) != transaction["after_manifest_sha256"]:
            raise InstallError("Refusing to finish a transaction with an unexpected manifest.")
        operation = transaction["operation"]
        plugin_id = transaction["plugin_id"]
        new_record = transaction["new_record_object"]
        old_record = transaction["old_record_object"]
        stage_name = transaction["stage"]
        backup_name = transaction["backup"]
        stage = self.plugin_root / stage_name if stage_name is not None else None
        backup = self.plugin_root / backup_name if backup_name is not None else None

        if operation in {"install", "update"}:
            if current.get(plugin_id) != new_record:
                raise InstallError("Committed install record does not match the transaction.")
            destination = self.plugin_root / new_record.directory
            self._verify_owned_tree(destination, new_record)
            if stage is not None and (stage.exists() or stage.is_symlink()):
                raise InstallError("Committed transaction still has a stage directory.")
        else:
            if plugin_id in current:
                raise InstallError("Committed uninstall still has a manifest record.")
            if transaction["preserved_file_hashes"]:
                if stage is None or stage.exists() or stage.is_symlink():
                    raise InstallError("Committed uninstall has an unexpected preservation stage.")
                self._validate_preserved_tree(
                    self.plugin_root / old_record.directory,
                    transaction["preserved_file_hashes"],
                )
            elif (self.plugin_root / old_record.directory).exists() or (
                self.plugin_root / old_record.directory
            ).is_symlink():
                raise InstallError("Committed uninstall has an unexpected plugin directory.")

        if backup is not None and (backup.exists() or backup.is_symlink()):
            allow_modified = (
                transaction["preserved_file_hashes"] if operation == "uninstall" else {}
            )
            if not self._cleanup_owned_directory(backup, old_record, allow_modified):
                self._retained_backups.add(backup)
        self.transaction_journal.unlink(missing_ok=True)
        _fsync_directory_strict(self.plugin_root)

    def _cleanup_owned_directory(
        self,
        directory: Path,
        record: InstallRecord,
        allow_modified: Mapping[str, str],
    ) -> bool:
        if directory.is_symlink() or not directory.is_dir():
            raise InstallError(f"Refusing to clean an unsafe transaction directory: {directory}.")
        marker = directory / INSTALL_MARKER
        if marker.exists() or marker.is_symlink():
            self._verify_owned_tree(directory, record)
        else:
            self._validate_cleanup_residual(directory, record)

        changed = self._modified_files(directory, record, unknown_is_modified=True)
        for relative in changed:
            allowed_hash = allow_modified.get(relative)
            path = directory / relative
            if allowed_hash is None or _sha256_file(path) != allowed_hash:
                return False

        for relative in sorted(record.owned_files, reverse=True):
            path = directory / relative
            if not path.exists():
                continue
            if path.is_symlink() or not path.is_file():
                raise InstallError(f"Refusing to clean unexpected plugin data: {path}.")
            current_hash = _sha256_file(path)
            allowed_hash = allow_modified.get(relative)
            expected_hash = dict(record.owned_file_hashes).get(relative)
            if (
                expected_hash is None or current_hash != expected_hash
            ) and current_hash != allowed_hash:
                return False
            path.unlink()
        _remove_empty_directories(directory, record.owned_directories)
        if marker.exists():
            if marker.is_symlink() or not marker.is_file():
                raise InstallError(f"Refusing to clean an unsafe ownership marker: {marker}.")
            marker.unlink()
        directory.rmdir()
        _fsync_directory_strict(self.plugin_root)
        return True

    def _validate_cleanup_residual(self, directory: Path, record: InstallRecord) -> None:
        expected_files = set(record.owned_files)
        expected_directories = set(record.owned_directories)
        for child in directory.rglob("*"):
            relative = child.relative_to(directory).as_posix()
            if child.is_symlink():
                raise InstallError(f"Untracked symlink in transaction cleanup: {relative}.")
            if child.is_dir():
                if relative not in expected_directories:
                    raise InstallError(f"Untracked directory in transaction cleanup: {relative}.")
            elif child.is_file():
                if relative not in expected_files:
                    raise InstallError(f"Untracked file in transaction cleanup: {relative}.")
            else:
                raise InstallError(f"Untracked special file in transaction cleanup: {relative}.")

    def _prepare_preserved_files(
        self,
        source: Path,
        stage: Path,
        hashes: Mapping[str, str],
    ) -> None:
        stage.mkdir()
        try:
            for relative, expected_hash in sorted(hashes.items()):
                source_file = source / relative
                if source_file.is_symlink() or not source_file.is_file():
                    raise InstallError(f"Locally modified file is missing or unsafe: {relative}.")
                target = stage / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source_file, target)
                if _sha256_file(target) != expected_hash:
                    raise InstallError(f"Locally modified file changed while staging: {relative}.")
            self._validate_preserved_tree(stage, hashes)
            _fsync_tree(stage)
        except BaseException:
            if stage.exists():
                shutil.rmtree(stage, ignore_errors=True)
            raise

    def _validate_preserved_tree(self, directory: Path, hashes: Mapping[str, str]) -> None:
        if directory.is_symlink() or not directory.is_dir():
            raise InstallError(f"Preserved plugin data is missing or unsafe: {directory}.")
        expected_files = set(hashes)
        expected_directories = {
            parent.as_posix()
            for relative in expected_files
            for parent in PurePosixPath(relative).parents
            if parent.as_posix() != "."
        }
        found_files: set[str] = set()
        for child in directory.rglob("*"):
            relative = child.relative_to(directory).as_posix()
            if child.is_symlink():
                raise InstallError(f"Preserved plugin data contains a symlink: {relative}.")
            if child.is_dir():
                if relative not in expected_directories:
                    raise InstallError(f"Unexpected preserved directory: {relative}.")
            elif child.is_file():
                if relative not in expected_files:
                    raise InstallError(f"Unexpected preserved file: {relative}.")
                if _sha256_file(child) != hashes[relative]:
                    raise InstallError(
                        f"Preserved plugin file changed during recovery: {relative}."
                    )
                found_files.add(relative)
            else:
                raise InstallError(f"Unexpected special file in preserved data: {relative}.")
        if found_files != expected_files:
            raise InstallError("Preserved plugin files are incomplete.")

    def _validate_backup_preserved_files(
        self,
        backup: Path,
        hashes: Mapping[str, str],
    ) -> None:
        for relative, expected_hash in hashes.items():
            path = backup / relative
            if path.is_symlink() or not path.is_file() or _sha256_file(path) != expected_hash:
                raise InstallError(
                    f"Locally modified plugin file changed before preservation: {relative}."
                )

    def _managed_directories(self) -> set[str]:
        raw = self.manifest_store.load()
        if raw is None:
            raw = self.store.get_setting(INSTALLED_PLUGINS_SETTING, {})
        if raw is None:
            raw = {}
        if not isinstance(raw, Mapping):
            raise InstallError("The installed plugin records must be a JSON object.")
        return {record.directory for record in self._parse_records(raw).values()}

    def _clean_stale_transaction_directories(self, managed_directories: set[str]) -> None:
        try:
            children = tuple(self.plugin_root.iterdir())
        except OSError as exc:
            raise InstallError(
                f"Could not inspect plugin directory {self.plugin_root}: {exc}"
            ) from exc
        for directory in children:
            if directory.is_symlink() or not directory.is_dir():
                continue
            if not (
                self._valid_transaction_component(directory.name, _STAGE_PREFIX)
                or self._valid_transaction_component(directory.name, _BACKUP_PREFIX)
            ):
                continue
            if directory.name in managed_directories:
                continue
            marker = directory / INSTALL_MARKER
            if marker.is_symlink():
                continue
            if not marker.exists():
                if self._valid_transaction_component(directory.name, _STAGE_PREFIX):
                    try:
                        directory.rmdir()
                        _fsync_directory_strict(self.plugin_root)
                    except OSError:
                        # rmdir is the atomic emptiness check; non-empty or inaccessible
                        # markerless stages are not safe to remove.
                        pass
                continue
            if not marker.is_file():
                continue
            try:
                marker_data = json.loads(
                    marker.read_text(encoding="utf-8"),
                    object_pairs_hook=_unique_json_object,
                )
                raw_record = marker_data.get("record") if isinstance(marker_data, Mapping) else None
                if not isinstance(raw_record, Mapping):
                    continue
                plugin_id = marker_data.get("plugin_id")
                if not isinstance(plugin_id, str):
                    continue
                record = InstallRecord.from_mapping(plugin_id, raw_record)
                if record.plugin_root != str(self.plugin_root.resolve()):
                    continue
                self._verify_owned_tree(directory, record)
                if self._modified_files(directory, record):
                    if self._valid_transaction_component(directory.name, _BACKUP_PREFIX):
                        self._retained_backups.add(directory)
                    continue
                self._cleanup_owned_directory(directory, record, {})
            except (InstallError, OSError, ValueError):
                # Unknown or changed data is not stale data that we can safely remove.
                continue

    @contextmanager
    def _prepared_plugin(self, archive: Path) -> Iterator[Path]:
        self._prepare_root()
        staged = self._transaction_path(_STAGE_PREFIX)
        try:
            with tempfile.TemporaryDirectory(
                prefix=f".{self.plugin_root.name}.install-", dir=self.plugin_root.parent
            ) as temporary:
                work = Path(temporary)
                extracted = work / "archive"
                extracted.mkdir()
                try:
                    _extract_package(Path(archive), extracted, self.architecture)
                    _reject_external_install_hooks(extracted)
                    _build_plugin_layout(extracted, staged, self.system, self.architecture)
                except InstallError:
                    raise
                except (OSError, tarfile.TarError, zipfile.BadZipFile, ValueError) as exc:
                    raise InstallError(
                        f"Could not prepare plugin archive {archive}: {exc}"
                    ) from exc
            yield staged
        except OSError as exc:
            raise InstallError(f"Could not create or clean the staging directory: {exc}") from exc
        finally:
            if staged.exists() and not self.transaction_journal.exists():
                try:
                    shutil.rmtree(staged)
                except OSError as exc:
                    raise InstallError(
                        f"Could not clean staging directory {staged}: {exc}"
                    ) from exc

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

    @_root_locked
    def _save_record(self, record: InstallRecord) -> None:
        records = self.list_installed()
        records[record.plugin_id] = record
        self._save_records(records)

    def _save_records(self, records: Mapping[str, InstallRecord]) -> None:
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
        self._verify_owned_tree(destination, record)
        return destination

    def _verify_owned_tree(self, directory: Path, record: InstallRecord) -> None:
        if directory.is_symlink() or not directory.is_dir():
            raise InstallError(f"Managed plugin directory is missing or unsafe: {directory}.")
        marker = directory / INSTALL_MARKER
        if marker.is_symlink() or not marker.is_file():
            raise InstallError(
                f"Ownership marker is missing for {record.title}; refusing to change it."
            )
        try:
            marker_data = json.loads(
                marker.read_text(encoding="utf-8"),
                object_pairs_hook=_unique_json_object,
            )
        except (OSError, UnicodeError, ValueError) as exc:
            raise InstallError(f"Could not verify ownership of {directory}.") from exc
        if (
            not isinstance(marker_data, Mapping)
            or not isinstance(marker_data.get("schema_version"), int)
            or isinstance(marker_data.get("schema_version"), bool)
            or marker_data.get("schema_version") not in (1, 2)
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
            or (
                marker_data.get("schema_version") == 2
                and marker_data.get("record") != record.to_mapping()
            )
            or ("record" in marker_data and marker_data.get("record") != record.to_mapping())
        ):
            raise InstallError(
                f"Ownership marker does not match {record.title}; refusing to change it."
            )
        expected_files = {*record.owned_files, INSTALL_MARKER}
        expected_directories = set(record.owned_directories)
        for child in directory.rglob("*"):
            relative = child.relative_to(directory).as_posix()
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

    def _transaction_path(self, prefix: str) -> Path:
        return self.plugin_root / f"{prefix}{uuid4().hex}"


def _staged_module_directory(staged: Path) -> str:
    """Derive OBS's plugin directory from its unversioned staged module filename."""
    module_directory = staged / "bin" / "64bit"
    if module_directory.is_symlink() or not module_directory.is_dir():
        raise InstallError("Prepared plugin has no safe Linux module directory.")

    names: set[str] = set()
    for binary in module_directory.iterdir():
        if binary.is_symlink():
            if binary.name.casefold().endswith(".so"):
                raise InstallError(f"Prepared plugin module is a symbolic link: {binary.name}.")
            continue
        if not binary.is_file() or not binary.name.endswith(".so"):
            continue
        name = binary.name[:-3]
        if not name or name in {".", ".."} or not _SAFE_COMPONENT.fullmatch(name):
            raise InstallError(f"Prepared plugin has an unsafe module filename: {binary.name}.")
        names.add(name)

    if not names:
        raise InstallError("Prepared plugin has no unversioned Linux OBS module (.so).")
    if len(names) != 1:
        raise InstallError(
            "Prepared plugin has multiple unversioned module names; refusing an ambiguous "
            "plugin directory."
        )
    return next(iter(names))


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
                    "schema_version": 2,
                    "plugin_id": record.plugin_id,
                    "artifact_sha256": record.artifact_sha256,
                    "owned_files_sha256": _ownership_digest(record.owned_files),
                    "owned_directories_sha256": _ownership_digest(record.owned_directories),
                    "owned_file_hashes_sha256": _ownership_hash_digest(record.owned_file_hashes),
                    "record": record.to_mapping(),
                },
                marker_file,
                sort_keys=True,
            )
            marker_file.write("\n")
    except OSError as exc:
        raise InstallError(f"Could not write plugin ownership marker: {exc}") from exc


def _fsync_directory_strict(path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_tree(root: Path) -> None:
    """Flush staged/current plugin data and directory entries before a transaction rename."""
    if root.is_symlink() or not root.is_dir():
        raise InstallError(f"Cannot durably stage an unsafe plugin directory: {root}.")
    directories = [root]
    for path in root.rglob("*"):
        if path.is_symlink():
            raise InstallError(f"Cannot durably stage a symbolic link: {path}.")
        if path.is_dir():
            directories.append(path)
        elif path.is_file():
            with path.open("rb") as file:
                os.fsync(file.fileno())
        else:
            raise InstallError(f"Cannot durably stage a special file: {path}.")
    for directory in sorted(directories, key=lambda item: len(item.parts), reverse=True):
        _fsync_directory_strict(directory)


def _rename_noreplace(source: Path, destination: Path) -> None:
    """Atomically rename a directory without replacing a raced-in destination."""
    try:
        renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise InstallError("This Linux system cannot safely publish plugin directories.") from exc
    renameat2.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    renameat2.restype = ctypes.c_int
    result = renameat2(
        -100,
        os.fsencode(source),
        -100,
        os.fsencode(destination),
        1,  # RENAME_NOREPLACE
    )
    if result != 0:
        error = ctypes.get_errno()
        if error == errno.EEXIST:
            raise FileExistsError(error, os.strerror(error), str(destination))
        raise OSError(error, os.strerror(error), str(destination))
    _fsync_directory_strict(source.parent)
    if destination.parent != source.parent:
        _fsync_directory_strict(destination.parent)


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


def _validate_linux_plugin_binary(path: Path, host_architecture: str) -> None:
    normalized_host = _normalize_rpm_architecture(host_architecture)
    expected = _LINUX_ELF_ARCHITECTURES.get(normalized_host)
    if expected is None:
        supported = ", ".join(sorted(_LINUX_ELF_ARCHITECTURES))
        raise InstallError(
            f"Unsupported Linux host architecture {normalized_host!r}; "
            f"supported architectures are {supported}."
        )

    try:
        with path.open("rb") as binary:
            header = binary.read(64)
    except OSError as exc:
        raise InstallError(f"Could not read plugin shared library {path}: {exc}") from exc

    if not header.startswith(b"\x7fELF"):
        raise InstallError(f"Plugin shared library {path.name!r} is not an ELF binary.")
    if len(header) < 16 or header[4] not in {1, 2} or header[5] not in {1, 2}:
        raise InstallError(f"Plugin shared library {path.name!r} has a malformed ELF header.")

    elf_class, byte_order, machine = expected
    header_size = {1: 52, 2: 64}[header[4]]
    size_field_offset = {1: 40, 2: 52}[header[4]]
    if (
        len(header) < header_size
        or header[6] != 1
        or header[20:24] != (1).to_bytes(4, "little" if header[5] == 1 else "big")
        or int.from_bytes(
            header[size_field_offset : size_field_offset + 2],
            "little" if header[5] == 1 else "big",
        )
        != header_size
    ):
        raise InstallError(f"Plugin shared library {path.name!r} has a malformed ELF header.")

    byte_order_name = "little" if header[5] == 1 else "big"
    elf_type = int.from_bytes(header[16:18], byte_order_name)
    if elf_type != 3:
        raise InstallError(
            f"Plugin shared library {path.name!r} is not an ELF shared object (ET_DYN)."
        )

    actual_machine = int.from_bytes(header[18:20], "little" if header[5] == 1 else "big")
    if (header[4], header[5], actual_machine) != (elf_class, byte_order, machine):
        class_name = {1: "ELF32", 2: "ELF64"}[header[4]]
        byte_order_name = {1: "little-endian", 2: "big-endian"}[header[5]]
        raise InstallError(
            f"Plugin shared library {path.name!r} does not match host architecture "
            f"{normalized_host!r} (found {class_name}, {byte_order_name}, "
            f"machine {actual_machine})."
        )


def _validate_linux_plugin_binaries(binaries: list[Path], host_architecture: str) -> None:
    for binary in binaries:
        _validate_linux_plugin_binary(binary, host_architecture)


def _copy_tree(source: Path, destination: Path) -> None:
    if source.is_dir():
        shutil.copytree(source, destination, dirs_exist_ok=True, symlinks=False)


def _directories_named(parent: Path, name: str) -> list[Path]:
    if not parent.is_dir():
        return []
    return [
        child
        for child in parent.iterdir()
        if child.is_dir() and child.name.casefold() == name.casefold()
    ]


def _primary_linux_plugin_binary(binaries: list[Path], primary_directories: set[Path]) -> Path:
    primary = [
        binary
        for binary in binaries
        if binary.name.casefold().endswith(".so") and binary.parent in primary_directories
    ]
    if not primary:
        raise InstallError(
            "Archive contains only versioned Linux shared libraries; "
            "an unversioned OBS plugin .so is required."
        )
    if len(primary) > 1:
        raise InstallError("Archive contains multiple ambiguous Linux OBS plugin shared libraries.")
    return primary[0]


def _copy_legacy_plugin_data(
    extracted: Path,
    destination: Path,
    primary_binary: Path,
    binary_root: Path,
    direct_data_root: Path | None = None,
) -> None:
    plugin_name = primary_binary.name[:-3]
    plugin_names = {plugin_name}
    if plugin_name.casefold().startswith("lib") and len(plugin_name) > 3:
        plugin_names.add(plugin_name[3:])
    binary_ancestors = [
        parent
        for parent in (binary_root, *binary_root.parents)
        if parent == extracted or extracted in parent.parents
    ]
    data_roots = {parent / "data" for parent in binary_ancestors}
    data_roots.update(
        {
            extracted / "usr/share/obs/obs-plugins",
            extracted / "usr/share/obs-studio/obs-plugins",
        }
    )

    recognized_data_roots: set[Path] = set()
    matches: set[Path] = set()
    for data_root in data_roots:
        if data_root.name.casefold() == "data":
            plugin_parents = [parent for parent in _directories_named(data_root, "obs-plugins")]
        elif data_root.name.casefold() == "obs-plugins":
            plugin_parents = [data_root] if data_root.is_dir() else []
        else:
            continue
        recognized_data_roots.update(plugin_parents)
        for plugin_parent in plugin_parents:
            for candidate_name in plugin_names:
                matches.update(_directories_named(plugin_parent, candidate_name))

    sources = set(matches)
    if (
        direct_data_root is not None
        and direct_data_root.is_dir()
        and not _directories_named(direct_data_root, "obs-plugins")
    ):
        sources.add(direct_data_root)

    if len(sources) > 1:
        raise InstallError(
            f"Archive contains multiple data directories matching Linux plugin {plugin_name!r}."
        )
    if not sources and recognized_data_roots:
        raise InstallError(
            f"Archive contains plugin data roots but no data directory matches Linux plugin "
            f"{plugin_name!r}."
        )
    if sources:
        _copy_tree(next(iter(sources)), destination / "data")


def _build_plugin_layout(
    extracted: Path,
    destination: Path,
    system: str,
    host_architecture: str | None = None,
) -> None:
    if system.casefold() != "linux":
        raise InstallError("Only Linux plugin archives can be installed by this version.")
    binaries = [
        path for path in extracted.rglob("*") if path.is_file() and _is_linux_plugin_binary(path)
    ]
    if not binaries:
        raise InstallError("Archive does not contain a Linux OBS plugin shared library (.so).")

    for path in extracted.rglob("*"):
        parts = [part.casefold() for part in path.relative_to(extracted).parts]
        if any(
            parts[index : index + 2] == ["obs-modules", "plugins"]
            for index in range(len(parts) - 1)
        ):
            raise InstallError(
                "The obs-modules/plugins layout is not supported by this Linux installer version."
            )

    direct_bins: set[Path] = set()
    obs_bins: set[Path] = set()
    for binary in binaries:
        parts = binary.relative_to(extracted).parts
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

    if sum(bool(layout) for layout in (direct_bins, obs_bins)) > 1:
        raise InstallError("Archive contains more than one Linux plugin layout.")

    if direct_bins:
        if len(direct_bins) != 1:
            raise InstallError("Archive contains multiple Linux plugin layouts.")
        bin_root = next(iter(direct_bins))
        if not any((bin_root / name).is_dir() for name in ("64bit", "x86_64", "amd64")):
            raise InstallError("Archive does not contain a supported 64-bit Linux plugin layout.")
        selected_binaries = [
            binary for binary in binaries if binary == bin_root or bin_root in binary.parents
        ]
        primary_directories = {
            binary.parent
            for binary in selected_binaries
            if binary.parent.parent == bin_root
            and binary.parent.name.casefold() in {"64bit", "x86_64", "amd64"}
        }
        primary_binary = _primary_linux_plugin_binary(selected_binaries, primary_directories)
        _validate_linux_plugin_binaries(selected_binaries, host_architecture or platform.machine())
        destination.mkdir(parents=True, exist_ok=True)
        # OBS 33's legacy loader uses bin/64bit. Normalize package aliases such
        # as bin/x86_64 and bin/amd64 instead of copying an undiscoverable path.
        _copy_tree(primary_binary.parent, destination / "bin" / "64bit")
        binary_root = bin_root
        direct_data_root = bin_root.parent / "data"
    elif obs_bins:
        if len(obs_bins) != 1:
            raise InstallError("Archive contains multiple Linux plugin binary directories.")
        binary_dir = next(iter(obs_bins))
        selected_binaries = [
            binary for binary in binaries if binary == binary_dir or binary_dir in binary.parents
        ]
        primary_binary = _primary_linux_plugin_binary(selected_binaries, {binary_dir})
        _validate_linux_plugin_binaries(selected_binaries, host_architecture or platform.machine())
        destination.mkdir(parents=True, exist_ok=True)
        _copy_tree(binary_dir, destination / "bin" / "64bit")
        binary_root = binary_dir
        direct_data_root = None
    else:
        raise InstallError(
            "Could not identify a supported legacy OBS plugin layout; "
            "expected bin/64bit or obs-plugins."
        )

    _copy_legacy_plugin_data(
        extracted,
        destination,
        primary_binary,
        binary_root,
        direct_data_root,
    )
    if not any(
        path.is_file() and _is_linux_plugin_binary(path)
        for path in (destination / "bin").rglob("*")
    ):
        raise InstallError("Prepared plugin directory does not contain a Linux shared library.")
