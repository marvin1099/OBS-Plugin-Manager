import multiprocessing
import platform
import plistlib
import threading
import zipfile
from pathlib import Path

import pytest

import obs_plugin_manager.installer as installer_module
from obs_plugin_manager.errors import InstallError
from obs_plugin_manager.installer import (
    PluginInstaller,
    _rename_noreplace,
    _safe_windows_component,
    _validate_macos_plugin_binary,
    _validate_windows_plugin_binary,
)
from obs_plugin_manager.models import Plugin
from obs_plugin_manager.storage import CatalogStore

_PE_MACHINES = {"x86_64": 0x8664, "amd64": 0x8664, "arm64": 0xAA64, "aarch64": 0xAA64}
_MACHO_CPUS = {
    "x86_64": 0x01000007,
    "amd64": 0x01000007,
    "arm64": 0x0100000C,
    "aarch64": 0x0100000C,
}


def _hold_root_lock(plugin_root: str, ready, release) -> None:
    root = Path(plugin_root)
    installer = PluginInstaller(CatalogStore(root.parent / "worker-config.json"), root)
    with installer._exclusive_root_lock():
        ready.set()
        release.wait(10)


def _pe_dll(machine: int) -> bytes:
    pe_offset = 0x80
    optional_size = 0xF0
    data = bytearray(pe_offset + 24 + optional_size)
    data[:2] = b"MZ"
    data[0x3C:0x40] = pe_offset.to_bytes(4, "little")
    data[pe_offset : pe_offset + 4] = b"PE\0\0"
    data[pe_offset + 4 : pe_offset + 6] = machine.to_bytes(2, "little")
    data[pe_offset + 20 : pe_offset + 22] = optional_size.to_bytes(2, "little")
    data[pe_offset + 22 : pe_offset + 24] = (0x2000).to_bytes(2, "little")
    data[pe_offset + 24 : pe_offset + 26] = (0x20B).to_bytes(2, "little")
    return bytes(data)


def _thin_macho(cpu_type: int, *, file_type: int = 8) -> bytes:
    header = bytearray(32)
    header[:4] = b"\xcf\xfa\xed\xfe"
    header[4:8] = cpu_type.to_bytes(4, "little")
    header[8:12] = (0).to_bytes(4, "little")
    header[12:16] = file_type.to_bytes(4, "little")
    return bytes(header)


def _fat_macho(*cpu_types: int) -> bytes:
    slices = [_thin_macho(cpu_type) for cpu_type in cpu_types]
    table_end = 8 + 20 * len(slices)
    offsets: list[int] = []
    current = table_end
    for slice_data in slices:
        offsets.append(current)
        current += len(slice_data)

    data = bytearray(current)
    data[:4] = b"\xca\xfe\xba\xbe"
    data[4:8] = len(slices).to_bytes(4, "big")
    for index, (cpu_type, offset, slice_data) in enumerate(
        zip(cpu_types, offsets, slices, strict=True)
    ):
        entry = 8 + index * 20
        data[entry : entry + 4] = cpu_type.to_bytes(4, "big")
        data[entry + 4 : entry + 8] = (0).to_bytes(4, "big")
        data[entry + 8 : entry + 12] = offset.to_bytes(4, "big")
        data[entry + 12 : entry + 16] = len(slice_data).to_bytes(4, "big")
        data[entry + 16 : entry + 20] = (0).to_bytes(4, "big")
        data[offset : offset + len(slice_data)] = slice_data
    return bytes(data)


def _make_windows_archive(path: Path, binary: bytes, module_name: str = "windows-plugin") -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(f"{module_name}/{module_name}.dll", binary)
        archive.writestr(
            f"{module_name}/data/locale/en-US.ini",
            b"[Plugin]\nName=Windows Test\n",
        )


def _make_macos_archive(path: Path, binary: bytes, module_name: str = "mac-plugin") -> None:
    info = plistlib.dumps(
        {
            "CFBundleExecutable": module_name,
            "CFBundleIdentifier": f"org.example.{module_name}",
            "CFBundlePackageType": "BNDL",
        }
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(f"{module_name}.plugin/Contents/Info.plist", info)
        archive.writestr(f"{module_name}.plugin/Contents/MacOS/{module_name}", binary)
        archive.writestr(
            f"{module_name}.plugin/Contents/Resources/locale/en-US.ini",
            b"[Plugin]\nName=macOS Test\n",
        )


@pytest.mark.parametrize(
    ("architecture", "machine"),
    [("x86_64", 0x8664), ("arm64", 0xAA64)],
)
def test_windows_pe_validation_accepts_supported_architectures(
    tmp_path: Path,
    architecture: str,
    machine: int,
) -> None:
    binary = tmp_path / "plugin.dll"
    binary.write_bytes(_pe_dll(machine))

    _validate_windows_plugin_binary(binary, architecture)


def test_windows_pe_validation_rejects_wrong_architecture_and_non_dll(
    tmp_path: Path,
) -> None:
    binary = tmp_path / "plugin.dll"
    binary.write_bytes(_pe_dll(0xAA64))
    with pytest.raises(InstallError, match="does not match host architecture"):
        _validate_windows_plugin_binary(binary, "x86_64")

    data = bytearray(_pe_dll(0x8664))
    data[0x80 + 22 : 0x80 + 24] = (0).to_bytes(2, "little")
    binary.write_bytes(data)
    with pytest.raises(InstallError, match="not a Windows DLL"):
        _validate_windows_plugin_binary(binary, "x86_64")


def test_windows_rejects_wrong_architecture_in_nested_dependency(tmp_path: Path) -> None:
    archive = tmp_path / "windows-plugin.zip"
    _make_windows_archive(archive, _pe_dll(_PE_MACHINES["x86_64"]))
    with zipfile.ZipFile(archive, "a") as package:
        package.writestr(
            "windows-plugin/dependencies/helper.dll",
            _pe_dll(_PE_MACHINES["arm64"]),
        )
    plugin_root = tmp_path / "obs-plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Windows",
        architecture="x86_64",
    )

    with pytest.raises(InstallError, match="does not match host architecture"):
        installer.install(Plugin("51", "Windows Plugin", ""), archive)

    assert not (plugin_root / "windows-plugin").exists()


@pytest.mark.parametrize("name", ["CON", "con.dll", "COM1", "name.", "file:stream"])
def test_windows_component_validation_rejects_device_and_invalid_names(name: str) -> None:
    assert not _safe_windows_component(name)


@pytest.mark.parametrize(
    ("architecture", "cpu_type"),
    [("x86_64", 0x01000007), ("arm64", 0x0100000C)],
)
def test_macos_macho_validation_accepts_thin_and_universal_binaries(
    tmp_path: Path,
    architecture: str,
    cpu_type: int,
) -> None:
    binary = tmp_path / "plugin"
    binary.write_bytes(_thin_macho(cpu_type))
    _validate_macos_plugin_binary(binary, architecture)

    binary.write_bytes(_fat_macho(0x01000007, 0x0100000C))
    _validate_macos_plugin_binary(binary, architecture)


def test_macos_macho_validation_rejects_wrong_architecture_and_bad_file_type(
    tmp_path: Path,
) -> None:
    binary = tmp_path / "plugin"
    binary.write_bytes(_thin_macho(0x01000007))
    with pytest.raises(InstallError, match="does not contain host architecture"):
        _validate_macos_plugin_binary(binary, "arm64")

    binary.write_bytes(_thin_macho(0x0100000C, file_type=2))
    with pytest.raises(InstallError, match="not a loadable Mach-O bundle"):
        _validate_macos_plugin_binary(binary, "arm64")


def test_macos_rejects_wrong_architecture_in_nested_code(tmp_path: Path) -> None:
    archive = tmp_path / "mac-plugin.zip"
    _make_macos_archive(archive, _thin_macho(_MACHO_CPUS["arm64"]))
    with zipfile.ZipFile(archive, "a") as package:
        package.writestr(
            "mac-plugin.plugin/Contents/Frameworks/helper.dylib",
            _thin_macho(_MACHO_CPUS["x86_64"]),
        )
    plugin_root = tmp_path / "obs-plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Darwin",
        architecture="arm64",
    )

    with pytest.raises(InstallError, match="does not contain host architecture"):
        installer.install(Plugin("52", "macOS Plugin", ""), archive)

    assert not (plugin_root / "mac-plugin.plugin").exists()


def test_macos_accepts_architecture_matched_nested_helper_executable(tmp_path: Path) -> None:
    archive = tmp_path / "mac-plugin.zip"
    helper = _thin_macho(_MACHO_CPUS["arm64"], file_type=2)
    _make_macos_archive(archive, _thin_macho(_MACHO_CPUS["arm64"]))
    with zipfile.ZipFile(archive, "a") as package:
        package.writestr("mac-plugin.plugin/Contents/Helpers/helper", helper)
    plugin_root = tmp_path / "obs-plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Darwin",
        architecture="arm64",
    )

    installed = installer.install(Plugin("local-macos-helper", "macOS Plugin", ""), archive)

    assert (plugin_root / installed.directory / "Contents/Helpers/helper").read_bytes() == helper


def test_macos_rejects_case_variant_reserved_marker_path(tmp_path: Path) -> None:
    archive = tmp_path / "mac-plugin.zip"
    _make_macos_archive(archive, _thin_macho(_MACHO_CPUS["arm64"]))
    with zipfile.ZipFile(archive, "a") as package:
        package.writestr(
            "mac-plugin.plugin/.OBS-PLUGIN-MANAGER-INSTALL.JSON",
            b"not an ownership marker",
        )
    plugin_root = tmp_path / "obs-plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Darwin",
        architecture="arm64",
    )

    with pytest.raises(InstallError, match="reserved OBS Plugin Manager ownership marker"):
        installer.install(Plugin("local-macos-marker", "macOS Plugin", ""), archive)

    assert not (plugin_root / "mac-plugin.plugin").exists()
    assert not installer.transaction_journal.exists()


def test_windows_installs_obs_33_plugin_layout_and_runs_lifecycle(tmp_path: Path) -> None:
    architecture = "x86_64"
    archive = tmp_path / "windows-plugin.zip"
    binary = _pe_dll(_PE_MACHINES[architecture])
    _make_windows_archive(archive, binary)
    plugin_root = tmp_path / "ProgramData/obs-studio/plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Windows",
        architecture=architecture,
    )
    plugin = Plugin("42", "Windows Plugin", "")

    installed = installer.install(plugin, archive, version="1.0")
    module = plugin_root / installed.directory

    assert installed.directory == "windows-plugin"
    assert (module / "windows-plugin.dll").read_bytes() == binary
    assert (module / "data/locale/en-US.ini").is_file()
    assert not (module / "bin/64bit").exists()

    updated = installer.update(plugin, archive, version="2.0")
    assert updated.version == "2.0"
    assert installer.uninstall("42").record == updated
    assert not module.exists()


def test_macos_installs_signed_bundle_layout_without_modifying_bundle_root(
    tmp_path: Path,
) -> None:
    architecture = "arm64"
    archive = tmp_path / "mac-plugin.zip"
    binary = _thin_macho(_MACHO_CPUS[architecture])
    _make_macos_archive(archive, binary)
    plugin_root = tmp_path / "Library/Application Support/obs-studio/plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Darwin",
        architecture=architecture,
    )
    plugin = Plugin("43", "macOS Plugin", "")

    installed = installer.install(plugin, archive, version="1.0")
    bundle = plugin_root / installed.directory

    assert installed.directory == "mac-plugin.plugin"
    assert (bundle / "Contents/MacOS/mac-plugin").read_bytes() == binary
    assert (bundle / "Contents/Resources/locale/en-US.ini").is_file()
    assert not (bundle / ".obs-plugin-manager-install.json").exists()
    assert len(list(installer.marker_root.glob("records/*.json"))) == 1
    assert not list(installer.marker_root.glob("objects/*.json"))

    updated = installer.update(plugin, archive, version="2.0")
    assert updated.version == "2.0"
    assert not list(plugin_root.glob(".obs-plugin-manager-backup-*"))
    assert installer.uninstall("43").record == updated
    assert not bundle.exists()
    assert not list(installer.marker_root.glob("records/*.json"))
    assert not list(installer.marker_root.glob("objects/*.json"))


def test_macos_recovery_uses_external_reference_after_interrupted_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "mac-plugin.zip"
    _make_macos_archive(archive, _thin_macho(_MACHO_CPUS["arm64"]))
    plugin_root = tmp_path / "obs-plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Darwin",
        architecture="arm64",
    )
    plugin = Plugin("44", "macOS Recovery Plugin", "")
    original_rename = installer_module._rename_noreplace

    def interrupt_publish(source: Path, destination: Path) -> None:
        if source.name.startswith(".obs-plugin-manager-stage-"):
            raise OSError("injected crash before publishing bundle")
        original_rename(source, destination)

    monkeypatch.setattr(installer_module, "_rename_noreplace", interrupt_publish)
    with pytest.raises(InstallError, match="recovery is pending"):
        installer.install(plugin, archive, version="1.0")

    stage_refs = list(installer.marker_root.glob("objects/.obs-plugin-manager-stage-*.json"))
    assert len(stage_refs) == 1
    monkeypatch.setattr(installer_module, "_rename_noreplace", original_rename)

    installed = installer.list_installed()[plugin.plugin_id]
    bundle = plugin_root / installed.directory
    assert (bundle / "Contents/MacOS/mac-plugin").is_file()
    assert not list(installer.marker_root.glob("objects/*.json"))
    assert not (bundle / ".obs-plugin-manager-install.json").exists()


def test_macos_update_recovers_after_new_bundle_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "mac-plugin.zip"
    _make_macos_archive(archive, _thin_macho(_MACHO_CPUS["arm64"]))
    plugin_root = tmp_path / "obs-plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Darwin",
        architecture="arm64",
    )
    plugin = Plugin("49", "macOS Update Recovery Plugin", "")
    installer.install(plugin, archive, version="1.0")
    original_rename = installer_module._rename_noreplace

    def interrupt_after_publish(source: Path, destination: Path) -> None:
        original_rename(source, destination)
        if source.name.startswith(".obs-plugin-manager-stage-"):
            raise OSError("injected crash after bundle publish")

    monkeypatch.setattr(installer_module, "_rename_noreplace", interrupt_after_publish)
    with pytest.raises(InstallError, match="recovery is pending"):
        installer.update(plugin, archive, version="2.0")
    monkeypatch.setattr(installer_module, "_rename_noreplace", original_rename)

    recovered = installer.list_installed()[plugin.plugin_id]
    assert recovered.version == "2.0"
    assert (plugin_root / recovered.directory / "Contents/MacOS/mac-plugin").is_file()
    assert not list(plugin_root.glob(".obs-plugin-manager-backup-*"))
    assert not list(installer.marker_root.glob("objects/*.json"))


@pytest.mark.parametrize("damage", ["changed", "missing"])
def test_update_recovery_keeps_old_backup_when_new_tree_is_incomplete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damage: str,
) -> None:
    archive = tmp_path / "windows-plugin.zip"
    _make_windows_archive(archive, _pe_dll(_PE_MACHINES["x86_64"]))
    plugin_root = tmp_path / "obs-plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Windows",
        architecture="x86_64",
    )
    plugin = Plugin("53", "Windows Recovery Plugin", "")
    first = installer.install(plugin, archive, version="1.0")
    original_resource = b"[Plugin]\nName=Windows Test\n"
    original_rename = installer_module._rename_noreplace

    def interrupt_after_new_publish(source: Path, destination: Path) -> None:
        original_rename(source, destination)
        if source.name.startswith(".obs-plugin-manager-stage-"):
            raise OSError("injected crash after publishing new plugin")

    monkeypatch.setattr(installer_module, "_rename_noreplace", interrupt_after_new_publish)
    with pytest.raises(InstallError, match="recovery is pending"):
        installer.update(plugin, archive, version="2.0")
    monkeypatch.setattr(installer_module, "_rename_noreplace", original_rename)

    destination = plugin_root / first.directory
    resource = destination / "data/locale/en-US.ini"
    if damage == "changed":
        resource.write_bytes(b"[Plugin]\nName=changed during recovery\n")
    else:
        resource.unlink()

    with pytest.raises(InstallError, match="transaction recovery"):
        installer.list_installed()

    backups = list(plugin_root.glob(".obs-plugin-manager-backup-*"))
    assert len(backups) == 1
    assert (backups[0] / "data/locale/en-US.ini").read_bytes() == original_resource
    assert installer._load_records()[plugin.plugin_id].version == "1.0"
    assert installer.transaction_journal.exists()

    resource.parent.mkdir(parents=True, exist_ok=True)
    resource.write_bytes(original_resource)
    recovered = installer.list_installed()[plugin.plugin_id]

    assert recovered.version == "2.0"
    assert not backups[0].exists()
    assert not installer.transaction_journal.exists()


def test_committed_update_recovery_keeps_backup_until_new_tree_is_verified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "windows-plugin.zip"
    _make_windows_archive(archive, _pe_dll(_PE_MACHINES["x86_64"]))
    plugin_root = tmp_path / "obs-plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Windows",
        architecture="x86_64",
    )
    plugin = Plugin("54", "Committed Windows Recovery Plugin", "")
    first = installer.install(plugin, archive, version="1.0")
    original_resource = b"[Plugin]\nName=Windows Test\n"
    original_finish = installer._finish_transaction

    def interrupt_finish(transaction) -> None:
        raise OSError("injected crash after manifest commit")

    monkeypatch.setattr(installer, "_finish_transaction", interrupt_finish)
    with pytest.raises(InstallError, match="recovery is pending"):
        installer.update(plugin, archive, version="2.0")
    monkeypatch.setattr(installer, "_finish_transaction", original_finish)

    destination = plugin_root / first.directory
    resource = destination / "data/locale/en-US.ini"
    resource.write_bytes(b"[Plugin]\nName=changed after commit\n")

    with pytest.raises(InstallError, match="transaction recovery"):
        installer.list_installed()

    backups = list(plugin_root.glob(".obs-plugin-manager-backup-*"))
    assert len(backups) == 1
    assert (backups[0] / "data/locale/en-US.ini").read_bytes() == original_resource
    assert installer._load_records()[plugin.plugin_id].version == "2.0"
    assert installer.transaction_journal.exists()

    resource.write_bytes(original_resource)
    assert installer.list_installed()[plugin.plugin_id].version == "2.0"
    assert not backups[0].exists()
    assert not installer.transaction_journal.exists()


def test_macos_uninstall_recovers_after_bundle_moves_to_backup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "mac-plugin.zip"
    _make_macos_archive(archive, _thin_macho(_MACHO_CPUS["arm64"]))
    plugin_root = tmp_path / "obs-plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Darwin",
        architecture="arm64",
    )
    plugin = Plugin("50", "macOS Uninstall Recovery Plugin", "")
    installed = installer.install(plugin, archive, version="1.0")
    original_rename = installer_module._rename_noreplace

    def interrupt_after_backup(source: Path, destination: Path) -> None:
        original_rename(source, destination)
        if source.name == installed.directory and destination.name.startswith(
            ".obs-plugin-manager-backup-"
        ):
            raise OSError("injected crash after backup rename")

    monkeypatch.setattr(installer_module, "_rename_noreplace", interrupt_after_backup)
    with pytest.raises(InstallError, match="recovery is pending"):
        installer.uninstall(plugin.plugin_id)
    monkeypatch.setattr(installer_module, "_rename_noreplace", original_rename)

    assert installer.list_installed() == {}
    assert not (plugin_root / installed.directory).exists()
    assert not list(plugin_root.glob(".obs-plugin-manager-backup-*"))
    assert not list(installer.marker_root.glob("records/*.json"))
    assert not list(installer.marker_root.glob("objects/*.json"))


def test_macos_sidecar_initialization_repairs_missing_empty_subdirectory(tmp_path: Path) -> None:
    archive = tmp_path / "mac-plugin.zip"
    _make_macos_archive(archive, _thin_macho(_MACHO_CPUS["arm64"]))
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        tmp_path / "obs-plugins",
        system="Darwin",
        architecture="arm64",
    )
    plugin = Plugin("48", "Sidecar Recovery Plugin", "")
    installed = installer.install(plugin, archive, version="1.0")
    objects_root = installer.marker_root / "objects"
    objects_root.rmdir()

    assert installer.list_installed()[plugin.plugin_id] == installed
    assert objects_root.is_dir()


def test_macos_uninstall_retains_modified_bundle_as_a_whole(tmp_path: Path) -> None:
    archive = tmp_path / "mac-plugin.zip"
    _make_macos_archive(archive, _thin_macho(_MACHO_CPUS["arm64"]))
    plugin_root = tmp_path / "obs-plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Darwin",
        architecture="arm64",
    )
    plugin = Plugin("45", "Modified macOS Plugin", "")
    installed = installer.install(plugin, archive, version="1.0")
    bundle = plugin_root / installed.directory
    changed_resource = bundle / "Contents/Resources/locale/en-US.ini"
    changed_resource.write_bytes(b"[Plugin]\nName=locally changed\n")

    result = installer.uninstall(plugin.plugin_id)

    assert result.preserved_files == ("Contents/Resources/locale/en-US.ini",)
    assert not bundle.exists()
    assert len(installer.retained_backups) == 1
    retained_bundle = installer.retained_backups[0]
    assert (retained_bundle / "Contents/Info.plist").is_file()
    assert (retained_bundle / "Contents/MacOS/mac-plugin").is_file()
    assert changed_resource.relative_to(bundle).as_posix() in result.preserved_files
    assert not (retained_bundle / ".obs-plugin-manager-install.json").exists()
    assert len(list(installer.marker_root.glob("objects/*.json"))) == 1


def test_macos_missing_bundle_file_counts_as_a_local_modification(tmp_path: Path) -> None:
    archive = tmp_path / "mac-plugin.zip"
    _make_macos_archive(archive, _thin_macho(_MACHO_CPUS["arm64"]))
    plugin_root = tmp_path / "obs-plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Darwin",
        architecture="arm64",
    )
    plugin = Plugin("47", "Incomplete macOS Plugin", "")
    installed = installer.install(plugin, archive, version="1.0")
    bundle = plugin_root / installed.directory
    missing_binary = bundle / "Contents/MacOS/mac-plugin"
    missing_binary.unlink()

    with pytest.raises(InstallError, match="Locally modified plugin files"):
        installer.update(plugin, archive, version="2.0")

    result = installer.uninstall(plugin.plugin_id)
    assert result.preserved_files == ("Contents/MacOS/mac-plugin",)
    assert not bundle.exists()
    assert len(installer.retained_backups) == 1
    assert (installer.retained_backups[0] / "Contents/Info.plist").is_file()
    assert not (installer.retained_backups[0] / "Contents/MacOS/mac-plugin").exists()


def test_macos_corrupt_external_marker_blocks_uninstall(tmp_path: Path) -> None:
    archive = tmp_path / "mac-plugin.zip"
    _make_macos_archive(archive, _thin_macho(_MACHO_CPUS["arm64"]))
    plugin_root = tmp_path / "obs-plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Darwin",
        architecture="arm64",
    )
    plugin = Plugin("46", "Marker Protected Plugin", "")
    installed = installer.install(plugin, archive, version="1.0")
    marker = next(installer.marker_root.glob("records/*.json"))
    marker.write_text("{ invalid JSON", encoding="utf-8")

    with pytest.raises(InstallError, match="external ownership marker"):
        installer.uninstall(plugin.plugin_id)

    assert (plugin_root / installed.directory / "Contents/Info.plist").is_file()


@pytest.mark.parametrize("system", ["Windows", "Darwin"])
def test_native_platform_transaction_smoke(
    tmp_path: Path,
    system: str,
) -> None:
    architecture = platform.machine().casefold()
    archive = tmp_path / "platform-plugin.zip"
    if system == "Windows":
        machine = _PE_MACHINES.get(architecture)
        if machine is None:
            pytest.skip(f"Unsupported test Windows architecture {architecture!r}")
        _make_windows_archive(archive, _pe_dll(machine), "platform-plugin")
    else:
        cpu_type = _MACHO_CPUS.get(architecture)
        if cpu_type is None:
            pytest.skip(f"Unsupported test macOS architecture {architecture!r}")
        _make_macos_archive(archive, _thin_macho(cpu_type), "platform-plugin")

    plugin_root = tmp_path / "obs-plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system=system,
        architecture=architecture,
    )
    plugin = Plugin("local-platform-plugin", "Platform Plugin", "")
    record = installer.install(plugin, archive, version="1.0")
    assert installer.list_installed()[plugin.plugin_id] == record
    assert installer.uninstall(plugin.plugin_id).record == record


def test_native_directory_rename_never_replaces_existing_data(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    (source / "source.txt").write_text("source", encoding="utf-8")
    (destination / "destination.txt").write_text("existing", encoding="utf-8")

    with pytest.raises(FileExistsError):
        _rename_noreplace(source, destination)

    assert (source / "source.txt").read_text(encoding="utf-8") == "source"
    assert (destination / "destination.txt").read_text(encoding="utf-8") == "existing"


def test_native_root_lock_serializes_separate_processes(tmp_path: Path) -> None:
    context = multiprocessing.get_context("spawn")
    plugin_root = tmp_path / "obs-plugins"
    ready = context.Event()
    release = context.Event()
    worker = context.Process(
        target=_hold_root_lock,
        args=(str(plugin_root), ready, release),
    )
    worker.start()
    acquired = threading.Event()
    installer = PluginInstaller(
        CatalogStore(tmp_path / "main-config.json"),
        plugin_root,
    )

    def acquire_in_thread() -> None:
        with installer._exclusive_root_lock():
            acquired.set()

    thread = threading.Thread(target=acquire_in_thread)
    try:
        assert ready.wait(10)
        thread.start()
        assert not acquired.wait(0.2)
        release.set()
        assert acquired.wait(10)
        thread.join(timeout=10)
        worker.join(timeout=10)
        assert not thread.is_alive()
        assert worker.exitcode == 0
    finally:
        release.set()
        if thread.is_alive():
            thread.join(timeout=10)
        if worker.is_alive():
            worker.join(timeout=10)
