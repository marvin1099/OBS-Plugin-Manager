import bz2
import gzip
import io
import lzma
import stat
import struct
import tarfile
import zipfile
from pathlib import Path

import pytest

from obs_plugin_manager.errors import InstallError
from obs_plugin_manager.models import Plugin
from obs_plugin_manager.storage import CatalogStore, InstallManifestStore


def _make_plugin_tarball(path: Path, binary: bytes = b"version one") -> None:
    with tarfile.open(path, "w:gz") as archive:
        files = {
            "obs-plugins/64bit/test-plugin.so": binary,
            "data/obs-plugins/test-plugin/locale/en-US.ini": b"[Plugin]\nName=Test\n",
        }
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mode = 0o755 if name.endswith(".so") else 0o644
            archive.addfile(info, io.BytesIO(content))


def _make_deb(path: Path) -> None:
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w:gz") as archive:
        files = {
            "usr/lib/x86_64-linux-gnu/obs-modules/plugins/svg-source.so": b"fake shared library",
            "usr/share/obs/obs-modules/plugins/svg-source/locale/en-US.ini": (
                b"[Plugin]\nName=SVG\n"
            ),
        }
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))

    members = [("debian-binary", b"2.0\n"), ("data.tar.gz", payload.getvalue())]
    with path.open("wb") as package:
        package.write(b"!<arch>\n")
        for name, content in members:
            header = (
                f"{name + '/':<16}{0:<12}{0:<6}{0:<6}{0o100644:<8o}{len(content):<10}`\n"
            ).encode("ascii")
            package.write(header)
            package.write(content)
            if len(content) % 2:
                package.write(b"\n")


def _cpio_entry(name: str, content: bytes, mode: int, link_count: int = 1) -> bytes:
    encoded_name = name.encode("utf-8") + b"\x00"
    fields = (
        1,
        mode,
        0,
        0,
        link_count,
        0,
        len(content),
        0,
        0,
        0,
        0,
        len(encoded_name),
        0,
    )
    record = b"070701" + b"".join(f"{field:08x}".encode("ascii") for field in fields)
    record += encoded_name
    record += b"\x00" * (-len(record) % 4)
    record += content
    record += b"\x00" * (-len(record) % 4)
    return record


def _make_fake_rpm(
    path: Path,
    name: str,
    content: bytes,
    mode: int,
    compression: str = "gzip",
    link_count: int = 1,
) -> None:
    cpio = _cpio_entry(name, content, mode, link_count)
    cpio += _cpio_entry("TRAILER!!!", b"", 0)
    if compression == "gzip":
        payload = gzip.compress(cpio)
    elif compression == "bzip2":
        payload = bz2.compress(cpio)
    elif compression == "xz":
        payload = lzma.compress(cpio)
    elif compression == "lzma":
        payload = lzma.compress(cpio, format=lzma.FORMAT_ALONE)
    elif compression == "zstd":
        import zstandard

        payload = zstandard.ZstdCompressor().compress(cpio)
    elif compression in {"none", "uncompressed", "ufdio"}:
        payload = cpio
    else:
        raise ValueError(f"Unsupported test RPM compression: {compression}")
    path.write_bytes(b"\xed\xab\xee\xdb" + b"head" + payload)


def test_install_registers_plugin_and_places_files_in_obs_user_layout(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    plugin_root = tmp_path / "obs-plugins"
    store = CatalogStore(tmp_path / "config.json")
    package = tmp_path / "test-plugin.tar.gz"
    _make_plugin_tarball(package)

    record = PluginInstaller(store, plugin_root, system="Linux", clock=lambda: 123).install(
        Plugin("42", "Test Plugin", "https://obsproject.com/forum/resources/test.42/"),
        package,
        version="1.0",
    )

    assert record.directory == "test-plugin"
    assert (plugin_root / "test-plugin/bin/64bit/test-plugin.so").read_bytes() == b"version one"
    assert (
        plugin_root / "test-plugin/data/obs-plugins/test-plugin/locale/en-US.ini"
    ).read_bytes() == b"[Plugin]\nName=Test\n"
    manifest = InstallManifestStore(plugin_root / ".obs-plugin-manager.json")
    assert manifest.load()["42"]["version"] == "1.0"
    assert store.get_setting("installed_plugins") is None


def test_install_accepts_safe_local_plugin_ids(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    plugin_root = tmp_path / "obs-plugins"
    package = tmp_path / "local-plugin.tar.gz"
    _make_plugin_tarball(package)
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)

    record = installer.install(Plugin("local-test-plugin", "Test Plugin", ""), package)

    assert installer.list_installed()["local-test-plugin"] == record
    assert (plugin_root / record.directory / "bin/64bit/test-plugin.so").is_file()


def test_install_rejects_unsafe_local_plugin_ids(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / "local-plugin.tar.gz"
    _make_plugin_tarball(package)
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), tmp_path / "plugins")

    with pytest.raises(InstallError, match="safe local IDs"):
        installer.install(Plugin("local-../plugin", "Test Plugin", ""), package)


def test_install_extracts_deb_data_without_running_package_scripts(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    plugin_root = tmp_path / "obs-plugins"
    store = CatalogStore(tmp_path / "config.json")
    package = tmp_path / "svg-source.deb"
    _make_deb(package)

    record = PluginInstaller(store, plugin_root, system="Linux").install(
        Plugin("2174", "SVG Source", "https://obsproject.com/forum/resources/svg-source.2174/"),
        package,
        version="1.1.0",
    )

    assert (
        plugin_root / record.directory / "bin/64bit/svg-source.so"
    ).read_bytes() == b"fake shared library"
    assert (
        plugin_root / record.directory / "data/obs-modules/plugins/svg-source/locale/en-US.ini"
    ).read_bytes() == b"[Plugin]\nName=SVG\n"


@pytest.mark.parametrize(
    "compression",
    ["gzip", "bzip2", "xz", "lzma", "zstd", "none", "uncompressed", "ufdio"],
)
def test_install_extracts_rpm_payload_without_running_package_scripts(
    tmp_path: Path,
    monkeypatch,
    compression: str,
) -> None:
    import rpmfile

    from obs_plugin_manager.installer import PluginInstaller

    plugin_root = tmp_path / "obs-plugins"
    package = tmp_path / "plugin.rpm"
    payload = b"fake shared library"
    _make_fake_rpm(
        package,
        "./usr/lib/obs/obs-plugins/64bit/test-plugin.so",
        payload,
        stat.S_IFREG | 0o755,
        compression,
    )

    class FakeRPM:
        data_offset = 8
        headers = {"archive_compression": compression.encode("ascii"), "arch": b"x86_64"}

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            pass

    monkeypatch.setattr(rpmfile, "open", lambda path: FakeRPM())
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)

    record = installer.install(
        Plugin("42", "Test Plugin", "https://obsproject.com/resource/42"),
        package,
    )

    assert (plugin_root / record.directory / "bin/64bit/test-plugin.so").read_bytes() == payload


def test_install_rejects_rpm_for_a_different_host_architecture(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import rpmfile

    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / "arm-plugin.rpm"
    _make_fake_rpm(
        package,
        "./usr/lib/obs/obs-plugins/64bit/test-plugin.so",
        b"fake shared library",
        stat.S_IFREG | 0o755,
    )

    class FakeRPM:
        data_offset = 8
        headers = {"archive_compression": b"gzip", "arch": b"aarch64"}

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            pass

    monkeypatch.setattr(rpmfile, "open", lambda path: FakeRPM())
    plugin_root = tmp_path / "obs-plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        architecture="x86_64",
    )

    with pytest.raises(InstallError, match="does not match host architecture 'x86_64'"):
        installer.install(Plugin("42", "Test Plugin", ""), package)

    assert list(plugin_root.iterdir()) == []


@pytest.mark.parametrize(
    ("mode", "link_count", "content", "error"),
    [
        (stat.S_IFLNK | 0o777, 1, b"target.so", "symbolic link"),
        (stat.S_IFCHR | 0o644, 1, b"", "special file"),
        (stat.S_IFIFO | 0o644, 1, b"", "special file"),
        (stat.S_IFREG | 0o644, 2, b"", "hard link"),
    ],
)
def test_install_rejects_unsupported_rpm_entries(
    tmp_path: Path,
    monkeypatch,
    mode: int,
    link_count: int,
    content: bytes,
    error: str,
) -> None:
    import rpmfile

    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / "unsafe.rpm"
    _make_fake_rpm(
        package,
        "./usr/lib/obs/obs-plugins/64bit/plugin.so",
        content,
        mode,
        link_count=link_count,
    )

    class FakeRPM:
        data_offset = 8
        headers = {"archive_compression": b"gzip", "arch": b"x86_64"}

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            pass

    monkeypatch.setattr(rpmfile, "open", lambda path: FakeRPM())
    plugin_root = tmp_path / "obs-plugins"
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)

    with pytest.raises(InstallError, match=error):
        installer.install(Plugin("42", "Test Plugin", ""), package)

    assert list(plugin_root.iterdir()) == []


def test_install_refuses_archives_that_require_external_install_hooks(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    plugin_root = tmp_path / "obs-plugins"
    package = tmp_path / "plugin-with-install-hook.tar.gz"
    with tarfile.open(package, "w:gz") as archive:
        binary = tarfile.TarInfo("obs-plugins/64bit/test-plugin.so")
        binary.size = len(b"fake plugin binary")
        archive.addfile(binary, io.BytesIO(b"fake plugin binary"))
        hook_content = b"#!/bin/sh\n# extra system setup\n"
        hook = tarfile.TarInfo("plugin/install.sh")
        hook.size = len(hook_content)
        hook.mode = 0o755
        archive.addfile(hook, io.BytesIO(hook_content))

    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)

    with pytest.raises(InstallError, match="never executes package scripts"):
        installer.install(
            Plugin("42", "Test Plugin", "https://obsproject.com/forum/resources/test.42/"),
            package,
        )

    assert list(plugin_root.iterdir()) == []


def test_update_replaces_manager_owned_files_and_uninstall_removes_them(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    plugin_root = tmp_path / "obs-plugins"
    store = CatalogStore(tmp_path / "config.json")
    plugin = Plugin("42", "Test Plugin", "https://obsproject.com/forum/resources/test.42/")
    first_package = tmp_path / "test-plugin-1.tar.gz"
    second_package = tmp_path / "test-plugin-2.tar.gz"
    _make_plugin_tarball(first_package, b"version one")
    _make_plugin_tarball(second_package, b"version two")
    installer = PluginInstaller(store, plugin_root, system="Linux", clock=lambda: 200)

    initial = installer.install(plugin, first_package, version="1.0")
    updated = installer.update(plugin, second_package, version="2.0")

    binary = plugin_root / initial.directory / "bin/64bit/test-plugin.so"
    assert updated.directory == initial.directory
    assert binary.read_bytes() == b"version two"
    assert installer.list_installed()["42"].version == "2.0"

    removed = installer.uninstall("42")

    assert removed.record == updated
    assert removed.preserved_files == ()
    assert not (plugin_root / initial.directory).exists()
    assert installer.list_installed() == {}


def test_install_rejects_zip_path_traversal_without_writing_outside_staging(
    tmp_path: Path,
) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    plugin_root = tmp_path / "obs-plugins"
    package = tmp_path / "malicious.zip"
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("obs-plugins/64bit/test-plugin.so", b"fake binary")
        archive.writestr("../outside.so", b"must not escape")
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)

    with pytest.raises(InstallError, match="unsafe path"):
        installer.install(
            Plugin("42", "Test Plugin", "https://obsproject.com/forum/resources/test.42/"),
            package,
        )

    assert not (tmp_path / "outside.so").exists()
    assert list(plugin_root.iterdir()) == []


def test_zip_entry_limit_is_checked_before_zipfile_is_opened(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from obs_plugin_manager.installer import MAX_ARCHIVE_ENTRIES, _extract_zip

    package = tmp_path / "too-many-entries.zip"
    package.write_bytes(
        struct.pack(
            "<4s4H2LH",
            b"PK\x05\x06",
            0,
            0,
            MAX_ARCHIVE_ENTRIES + 1,
            MAX_ARCHIVE_ENTRIES + 1,
            0,
            0,
            0,
        )
    )
    monkeypatch.setattr(
        zipfile,
        "ZipFile",
        lambda *args, **kwargs: pytest.fail("ZipFile should not load over-limit metadata"),
    )

    with pytest.raises(InstallError, match="too many entries"):
        _extract_zip(package, tmp_path / "extracted")


def test_zip_entry_limit_counts_central_directory_records_not_only_eocd_claim(
    tmp_path: Path,
) -> None:
    from obs_plugin_manager.installer import MAX_ARCHIVE_ENTRIES, _extract_zip

    package = tmp_path / "misreported-entry-count.zip"
    central_entry = bytearray(46)
    central_entry[:4] = b"PK\x01\x02"
    central_directory = bytes(central_entry) * (MAX_ARCHIVE_ENTRIES + 1)
    end_record = struct.pack(
        "<4s4H2LH",
        b"PK\x05\x06",
        0,
        0,
        0,
        0,
        len(central_directory),
        0,
        0,
    )
    package.write_bytes(central_directory + end_record)

    with pytest.raises(InstallError, match="too many entries"):
        _extract_zip(package, tmp_path / "extracted")


def test_tar_entry_limit_is_checked_while_iterating_members(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import MAX_ARCHIVE_ENTRIES, _extract_tar

    class DirectoryEntry:
        name = "one-directory"
        mode = 0o755
        size = 0

        @staticmethod
        def isdir() -> bool:
            return True

        @staticmethod
        def isfile() -> bool:
            return False

    class OverLimitTar:
        @staticmethod
        def getmembers() -> None:
            pytest.fail("getmembers() would materialize the full archive metadata")

        @staticmethod
        def __iter__():
            member = DirectoryEntry()
            for _ in range(MAX_ARCHIVE_ENTRIES + 1):
                yield member

    with pytest.raises(InstallError, match="too many entries"):
        _extract_tar(OverLimitTar(), tmp_path / "extracted")  # type: ignore[arg-type]


def test_uninstall_refuses_to_remove_a_modified_ownership_marker(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import INSTALL_MARKER, PluginInstaller

    plugin_root = tmp_path / "obs-plugins"
    store = CatalogStore(tmp_path / "config.json")
    package = tmp_path / "test-plugin.tar.gz"
    _make_plugin_tarball(package)
    installer = PluginInstaller(store, plugin_root)
    record = installer.install(
        Plugin("42", "Test Plugin", "https://obsproject.com/forum/resources/test.42/"),
        package,
    )
    marker = plugin_root / record.directory / INSTALL_MARKER
    marker.write_text('{"plugin_id":"999","artifact_sha256":"changed"}', encoding="utf-8")

    with pytest.raises(InstallError, match="Ownership marker"):
        installer.uninstall("42")

    assert (plugin_root / record.directory / "bin/64bit/test-plugin.so").is_file()


def test_update_and_uninstall_refuse_untracked_files_in_managed_directory(
    tmp_path: Path,
) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    plugin_root = tmp_path / "obs-plugins"
    store = CatalogStore(tmp_path / "config.json")
    plugin = Plugin("42", "Test Plugin", "https://obsproject.com/forum/resources/test.42/")
    first_package = tmp_path / "test-plugin-1.tar.gz"
    second_package = tmp_path / "test-plugin-2.tar.gz"
    _make_plugin_tarball(first_package, b"known-good")
    _make_plugin_tarball(second_package, b"replacement")
    installer = PluginInstaller(store, plugin_root)
    record = installer.install(plugin, first_package, version="1.0")
    extra_file = plugin_root / record.directory / "user-notes.txt"
    extra_file.write_text("user-owned data", encoding="utf-8")

    with pytest.raises(InstallError, match="Untracked file"):
        installer.update(plugin, second_package, version="2.0")
    with pytest.raises(InstallError, match="Untracked file"):
        installer.uninstall("42")

    assert extra_file.read_text(encoding="utf-8") == "user-owned data"
    assert (
        plugin_root / record.directory / "bin/64bit/test-plugin.so"
    ).read_bytes() == b"known-good"
    assert installer.list_installed()["42"].version == "1.0"


def test_update_requires_force_for_modified_owned_files(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    plugin_root = tmp_path / "obs-plugins"
    plugin = Plugin("42", "Test Plugin", "https://obsproject.com/forum/resources/test.42/")
    first_package = tmp_path / "first.tar.gz"
    second_package = tmp_path / "second.tar.gz"
    _make_plugin_tarball(first_package, b"original")
    _make_plugin_tarball(second_package, b"latest")
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)
    record = installer.install(plugin, first_package, version="1.0")
    binary = plugin_root / record.directory / "bin/64bit/test-plugin.so"
    binary.write_bytes(b"local modification")

    with pytest.raises(InstallError, match="--force"):
        installer.update(plugin, second_package, version="2.0")

    updated = installer.update(plugin, second_package, version="2.0", force=True)

    assert updated.version == "2.0"
    assert binary.read_bytes() == b"latest"


def test_uninstall_preserves_modified_owned_files_unless_forced(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    plugin_root = tmp_path / "obs-plugins"
    plugin = Plugin("42", "Test Plugin", "https://obsproject.com/forum/resources/test.42/")
    package = tmp_path / "test-plugin.tar.gz"
    _make_plugin_tarball(package)
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)
    record = installer.install(plugin, package, version="1.0")
    binary = plugin_root / record.directory / "bin/64bit/test-plugin.so"
    binary.write_bytes(b"user-edited binary")

    result = installer.uninstall("42")

    assert result.preserved_files == ("bin/64bit/test-plugin.so",)
    assert binary.read_bytes() == b"user-edited binary"
    assert not (plugin_root / record.directory / "data").exists()
    assert not (plugin_root / record.directory / ".obs-plugin-manager-install.json").exists()
    assert installer.list_installed() == {}

    second = installer.install(plugin, package, version="1.0")
    second_binary = plugin_root / second.directory / "bin/64bit/test-plugin.so"
    second_binary.write_bytes(b"another edit")

    forced_result = installer.uninstall("42", force=True)

    assert forced_result.preserved_files == ()
    assert not (plugin_root / second.directory).exists()


def test_failed_update_keeps_the_current_install_intact(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    plugin_root = tmp_path / "obs-plugins"
    store = CatalogStore(tmp_path / "config.json")
    plugin = Plugin("42", "Test Plugin", "https://obsproject.com/forum/resources/test.42/")
    current_package = tmp_path / "current.tar.gz"
    invalid_package = tmp_path / "invalid.tar.gz"
    _make_plugin_tarball(current_package, b"known-good")
    with tarfile.open(invalid_package, "w:gz") as archive:
        content = b"not an OBS plugin"
        entry = tarfile.TarInfo("README.txt")
        entry.size = len(content)
        archive.addfile(entry, io.BytesIO(content))
    installer = PluginInstaller(store, plugin_root)
    record = installer.install(plugin, current_package, version="1.0")

    with pytest.raises(InstallError, match="shared library"):
        installer.update(plugin, invalid_package, version="2.0")

    assert (
        plugin_root / record.directory / "bin/64bit/test-plugin.so"
    ).read_bytes() == b"known-good"
    assert installer.list_installed()["42"].version == "1.0"


def test_install_does_not_overwrite_an_unmanaged_plugin_directory(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    plugin_root = tmp_path / "obs-plugins"
    unmanaged = plugin_root / "test-plugin"
    unmanaged.mkdir(parents=True)
    (unmanaged / "keep.txt").write_text("user file", encoding="utf-8")
    package = tmp_path / "test-plugin.tar.gz"
    _make_plugin_tarball(package)
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)

    record = installer.install(
        Plugin("42", "Test Plugin", "https://obsproject.com/forum/resources/test.42/"),
        package,
    )

    assert record.directory == "test-plugin-42"
    assert (unmanaged / "keep.txt").read_text(encoding="utf-8") == "user file"


def test_legacy_config_manifest_is_migrated_to_the_plugin_directory(
    tmp_path: Path,
) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    plugin_root = tmp_path / "obs-plugins"
    config_path = tmp_path / "config.json"
    store = CatalogStore(config_path)
    package = tmp_path / "test-plugin.tar.gz"
    _make_plugin_tarball(package)
    installer = PluginInstaller(store, plugin_root)
    record = installer.install(
        Plugin("42", "Test Plugin", "https://obsproject.com/forum/resources/test.42/"),
        package,
    )
    manifest_path = plugin_root / ".obs-plugin-manager.json"
    legacy_records = InstallManifestStore(manifest_path).load()
    manifest_path.unlink()
    store.set_settings({"installed_plugins": legacy_records})

    migrated = PluginInstaller(store, plugin_root).list_installed()

    assert migrated["42"] == record
    assert InstallManifestStore(manifest_path).load()["42"]["title"] == "Test Plugin"
    assert store.get_setting("installed_plugins") is None
