import bz2
import gzip
import io
import json
import lzma
import multiprocessing
import platform
import stat
import struct
import tarfile
import zipfile
from pathlib import Path

import pytest

from obs_plugin_manager.errors import InstallError
from obs_plugin_manager.models import Plugin
from obs_plugin_manager.storage import CatalogStore, InstallManifestStore


class SimulatedCrash(BaseException):
    """Interrupt control flow without running transaction rollback handlers."""


def _elf_fixture(
    machine: int,
    *,
    elf_class: int = 2,
    byte_order: int = 1,
    elf_type: int = 3,
    payload: bytes = b"",
) -> bytes:
    """Build a data-only ELF header fixture; this is never executable code."""
    header_size = {1: 52, 2: 64}[elf_class]
    endian = "little" if byte_order == 1 else "big"
    header = bytearray(header_size)
    header[:7] = b"\x7fELF" + bytes((elf_class, byte_order, 1))
    header[16:18] = elf_type.to_bytes(2, endian)
    header[18:20] = machine.to_bytes(2, endian)
    header[20:24] = (1).to_bytes(4, endian)
    size_field_offset = {1: 40, 2: 52}[elf_class]
    header[size_field_offset : size_field_offset + 2] = header_size.to_bytes(2, endian)
    return bytes(header) + payload


_ELF_MACHINES = {
    "x86_64": 62,
    "amd64": 62,
    "x64": 62,
    "aarch64": 183,
    "arm64": 183,
}


def _host_elf_fixture(payload: bytes = b"") -> bytes:
    architecture = platform.machine().casefold()
    machine = _ELF_MACHINES.get(architecture)
    if machine is None:
        raise AssertionError(f"Test host architecture is not supported: {architecture}")
    return _elf_fixture(machine, payload=payload)


def _make_plugin_tarball(
    path: Path,
    binary: bytes | None = None,
    module_name: str = "test-plugin",
) -> None:
    binary = _host_elf_fixture() if binary is None else binary
    with tarfile.open(path, "w:gz") as archive:
        files = {
            f"obs-plugins/64bit/{module_name}.so": binary,
            f"data/obs-plugins/{module_name}/locale/en-US.ini": b"[Plugin]\nName=Test\n",
        }
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mode = 0o755 if name.endswith(".so") else 0o644
            archive.addfile(info, io.BytesIO(content))


def _make_deb(path: Path, binary: bytes | None = None) -> None:
    binary = _host_elf_fixture() if binary is None else binary
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w:gz") as archive:
        files = {
            "usr/lib/obs/obs-plugins/64bit/svg-source.so": binary,
            "usr/share/obs/obs-plugins/svg-source/locale/en-US.ini": (b"[Plugin]\nName=SVG\n"),
            "usr/share/obs/obs-plugins/unrelated-plugin/locale/en-US.ini": (
                b"[Plugin]\nName=Other\n"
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


def _concurrent_install_worker(
    plugin_root: str,
    config_path: str,
    archive_path: str,
    plugin_id: str,
    title: str,
    barrier: multiprocessing.Barrier,
    results: multiprocessing.Queue,
) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    try:
        barrier.wait(timeout=15)
        PluginInstaller(CatalogStore(Path(config_path)), Path(plugin_root)).install(
            Plugin(plugin_id, title, ""),
            Path(archive_path),
            version="1.0",
        )
    except BaseException as exc:
        results.put(f"{type(exc).__name__}: {exc}")
    else:
        results.put("")


def _make_architecture_test_package(
    path: Path,
    package_format: str,
    binary: bytes,
) -> str:
    if package_format == "tar":
        _make_plugin_tarball(path, binary)
        return "bin/64bit/test-plugin.so"
    if package_format == "zip":
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("bin/64bit/test-plugin.so", binary)
        return "bin/64bit/test-plugin.so"
    if package_format == "deb":
        _make_deb(path, binary)
        return "bin/64bit/svg-source.so"
    if package_format == "rpm":
        _make_fake_rpm(
            path,
            "./usr/lib/obs/obs-plugins/64bit/test-plugin.so",
            binary,
            stat.S_IFREG | 0o755,
        )
        return "bin/64bit/test-plugin.so"
    raise ValueError(f"Unknown test package format: {package_format}")


def _patch_rpm_architecture(monkeypatch: pytest.MonkeyPatch, architecture: str) -> None:
    import rpmfile

    class FakeRPM:
        data_offset = 8
        headers = {
            "archive_compression": b"gzip",
            "arch": architecture.encode("ascii"),
        }

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            pass

    monkeypatch.setattr(rpmfile, "open", lambda path: FakeRPM())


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
    assert (
        plugin_root / "test-plugin/bin/64bit/test-plugin.so"
    ).read_bytes() == _host_elf_fixture()
    assert (
        plugin_root / "test-plugin/data/locale/en-US.ini"
    ).read_bytes() == b"[Plugin]\nName=Test\n"
    assert not (plugin_root / "test-plugin/data/obs-plugins").exists()
    manifest = InstallManifestStore(plugin_root / ".obs-plugin-manager.json")
    assert manifest.load()["42"]["version"] == "1.0"
    assert store.get_setting("installed_plugins") is None


def test_stale_cleanup_keeps_managed_module_with_transaction_prefix(tmp_path: Path) -> None:
    import obs_plugin_manager.installer as installer_module

    plugin_root = tmp_path / "plugins"
    archive = tmp_path / "reserved-prefix-plugin.tar.gz"
    module_name = f"{installer_module._STAGE_PREFIX}{'a' * 32}"
    _make_plugin_tarball(archive, module_name=module_name)
    installer = installer_module.PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
    )

    record = installer.install(Plugin("42", "Reserved Prefix", ""), archive)

    assert record.directory == module_name
    assert installer.list_installed()["42"] == record
    assert (plugin_root / module_name / "bin/64bit" / f"{module_name}.so").is_file()


def test_stale_cleanup_removes_only_empty_markerless_stage_directories(
    tmp_path: Path,
) -> None:
    import obs_plugin_manager.installer as installer_module

    plugin_root = tmp_path / "plugins"
    plugin_root.mkdir()
    empty_stage = plugin_root / f"{installer_module._STAGE_PREFIX}{'a' * 32}"
    nonempty_stage = plugin_root / f"{installer_module._STAGE_PREFIX}{'b' * 32}"
    empty_backup = plugin_root / f"{installer_module._BACKUP_PREFIX}{'c' * 32}"
    empty_stage.mkdir()
    nonempty_stage.mkdir()
    (nonempty_stage / "unrecognized-data").write_bytes(b"preserve")
    empty_backup.mkdir()
    installer = installer_module.PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
    )

    assert installer.list_installed() == {}

    assert not empty_stage.exists()
    assert (nonempty_stage / "unrecognized-data").read_bytes() == b"preserve"
    assert empty_backup.is_dir()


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
    ).read_bytes() == _host_elf_fixture()
    assert (
        plugin_root / record.directory / "data/locale/en-US.ini"
    ).read_bytes() == b"[Plugin]\nName=SVG\n"
    assert not (plugin_root / record.directory / "data/unrelated-plugin").exists()
    assert not (plugin_root / record.directory / "data/obs-plugins").exists()
    assert not (plugin_root / record.directory / "data/usr/share/obs").exists()


def test_install_matches_lib_prefixed_binary_to_unprefixed_data_directory(
    tmp_path: Path,
) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / "libfoo.tar.gz"
    binary = _host_elf_fixture()
    with tarfile.open(package, "w:gz") as archive:
        files = {
            "usr/lib/obs/obs-plugins/64bit/libfoo.so": binary,
            "usr/share/obs/obs-plugins/foo/locale/en-US.ini": b"[Plugin]\nName=Foo\n",
        }
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    plugin_root = tmp_path / "plugins"
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)

    record = installer.install(Plugin("42", "Foo", ""), package)

    assert (plugin_root / record.directory / "bin/64bit/libfoo.so").read_bytes() == binary
    assert (
        plugin_root / record.directory / "data/locale/en-US.ini"
    ).read_bytes() == b"[Plugin]\nName=Foo\n"
    assert not (plugin_root / record.directory / "data/foo").exists()


def test_install_prefers_exact_library_data_name_for_library_so(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / "library.tar.gz"
    binary = _host_elf_fixture()
    with tarfile.open(package, "w:gz") as archive:
        files = {
            "usr/lib/obs/obs-plugins/64bit/library.so": binary,
            "usr/share/obs/obs-plugins/library/locale/en-US.ini": b"[Plugin]\nName=Library\n",
        }
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    plugin_root = tmp_path / "plugins"
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)

    record = installer.install(Plugin("42", "Library", ""), package)

    assert (plugin_root / record.directory / "bin/64bit/library.so").read_bytes() == binary
    assert (
        plugin_root / record.directory / "data/locale/en-US.ini"
    ).read_bytes() == b"[Plugin]\nName=Library\n"


def test_install_rejects_both_exact_and_lib_stripped_data_matches(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / "libfoo-ambiguous.tar.gz"
    with tarfile.open(package, "w:gz") as archive:
        files = {
            "usr/lib/obs/obs-plugins/64bit/libfoo.so": _host_elf_fixture(),
            "usr/share/obs/obs-plugins/libfoo/locale/en-US.ini": b"exact",
            "usr/share/obs/obs-plugins/foo/locale/en-US.ini": b"stripped",
        }
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    plugin_root = tmp_path / "plugins"
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)

    with pytest.raises(InstallError, match="multiple data directories"):
        installer.install(Plugin("42", "Foo", ""), package)

    assert list(plugin_root.iterdir()) == []


def test_install_rejects_unmatched_data_in_recognized_plugin_data_root(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / "unmatched-data.tar.gz"
    with tarfile.open(package, "w:gz") as archive:
        files = {
            "usr/lib/obs/obs-plugins/64bit/foo.so": _host_elf_fixture(),
            "usr/share/obs/obs-plugins/other-plugin/locale/en-US.ini": b"unrelated",
        }
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    plugin_root = tmp_path / "plugins"
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)

    with pytest.raises(InstallError, match="no data directory matches Linux plugin 'foo'"):
        installer.install(Plugin("42", "Foo", ""), package)

    assert list(plugin_root.iterdir()) == []


def test_install_rejects_new_obs_modules_data_beside_legacy_binary(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / "mixed-layout.tar.gz"
    with tarfile.open(package, "w:gz") as archive:
        files = {
            "obs-plugins/64bit/test-plugin.so": _host_elf_fixture(),
            "obs-modules/plugins/test-plugin/data/locale/en-US.ini": b"new layout",
        }
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    plugin_root = tmp_path / "plugins"
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)

    with pytest.raises(InstallError, match="more than one Linux plugin layout"):
        installer.install(Plugin("42", "Test Plugin", ""), package)

    assert list(plugin_root.iterdir()) == []


@pytest.mark.parametrize("architecture_directory", ["x86_64", "amd64"])
def test_install_normalizes_direct_architecture_directory_to_obs_legacy_layout(
    tmp_path: Path,
    architecture_directory: str,
) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / f"{architecture_directory}.tar.gz"
    with tarfile.open(package, "w:gz") as archive:
        files = {
            f"plugin/bin/{architecture_directory}/test-plugin.so": _host_elf_fixture(),
            "plugin/data/locale/en-US.ini": b"[Plugin]\nName=Test\n",
        }
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    plugin_root = tmp_path / "plugins"
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)

    record = installer.install(Plugin("42", "Test Plugin", ""), package)

    assert (
        plugin_root / record.directory / "bin/64bit/test-plugin.so"
    ).read_bytes() == _host_elf_fixture()
    assert (
        plugin_root / record.directory / "data/locale/en-US.ini"
    ).read_bytes() == b"[Plugin]\nName=Test\n"


def test_install_rejects_multiple_matching_plugin_data_subtrees(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / "duplicate-data.tar.gz"
    with tarfile.open(package, "w:gz") as archive:
        files = {
            "obs-plugins/64bit/test-plugin.so": _host_elf_fixture(),
            "data/obs-plugins/test-plugin/locale/en-US.ini": b"archive data",
            "usr/share/obs/obs-plugins/test-plugin/locale/en-US.ini": b"distro data",
        }
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    plugin_root = tmp_path / "plugins"
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)

    with pytest.raises(InstallError, match="multiple data directories"):
        installer.install(Plugin("42", "Test Plugin", ""), package)

    assert list(plugin_root.iterdir()) == []


@pytest.fixture(
    params=[
        ("x86_64", _elf_fixture(62)),
        ("aarch64", _elf_fixture(183)),
    ],
    ids=["x86_64", "aarch64"],
)
def supported_linux_elf(request: pytest.FixtureRequest) -> tuple[str, bytes]:
    return request.param


@pytest.mark.parametrize("package_format", ["zip", "tar", "deb", "rpm"])
def test_install_accepts_native_elf_for_each_linux_package_format(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    package_format: str,
    supported_linux_elf: tuple[str, bytes],
) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    architecture, binary = supported_linux_elf
    package = tmp_path / f"plugin.{package_format}"
    relative_binary = _make_architecture_test_package(package, package_format, binary)
    if package_format == "rpm":
        _patch_rpm_architecture(monkeypatch, architecture)

    plugin_root = tmp_path / "plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Linux",
        architecture=architecture,
    )
    record = installer.install(Plugin("42", "Test Plugin", ""), package)

    assert (plugin_root / record.directory / relative_binary).read_bytes() == binary


@pytest.mark.parametrize("package_format", ["zip", "tar", "deb", "rpm"])
@pytest.mark.parametrize(
    ("architecture", "binary"),
    [
        ("x86_64", _elf_fixture(183)),
        ("aarch64", _elf_fixture(62)),
        ("x86_64", _elf_fixture(62, byte_order=2)),
        ("x86_64", _elf_fixture(3, elf_class=1)),
        ("x86_64", _elf_fixture(62, elf_type=2)),
        ("x86_64", b"\x7fELF\x02\x01"),
        ("x86_64", b"not an ELF binary"),
    ],
    ids=[
        "wrong-machine-aarch64-on-x86_64",
        "wrong-machine-x86_64-on-aarch64",
        "wrong-endianness",
        "32-bit",
        "not-a-shared-object",
        "malformed-header",
        "non-ELF",
    ],
)
def test_install_rejects_non_native_elf_for_each_linux_package_format(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    package_format: str,
    architecture: str,
    binary: bytes,
) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / f"plugin.{package_format}"
    _make_architecture_test_package(package, package_format, binary)
    if package_format == "rpm":
        _patch_rpm_architecture(monkeypatch, architecture)
    plugin_root = tmp_path / "plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Linux",
        architecture=architecture,
    )

    with pytest.raises(InstallError):
        installer.install(Plugin("42", "Test Plugin", ""), package)

    assert list(plugin_root.iterdir()) == []


def test_install_rejects_unsupported_linux_host_architecture(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / "plugin.tar.gz"
    _make_plugin_tarball(package, _elf_fixture(62))
    plugin_root = tmp_path / "plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Linux",
        architecture="riscv64",
    )

    with pytest.raises(InstallError, match="Unsupported Linux host architecture 'riscv64'"):
        installer.install(Plugin("42", "Test Plugin", ""), package)

    assert list(plugin_root.iterdir()) == []


def test_install_normalizes_new_obs_modules_plugin_layout(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / "obs-modules-plugin.tar.gz"
    with tarfile.open(package, "w:gz") as archive:
        files = {
            "usr/lib/obs/obs-modules/plugins/svg-source.so": _host_elf_fixture(),
            "usr/share/obs/obs-modules/plugins/svg-source/locale/en-US.ini": (
                b"[Plugin]\nName=SVG\n"
            ),
        }
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    plugin_root = tmp_path / "plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Linux",
        architecture="x86_64",
        linux_layout="current",
    )

    record = installer.install(Plugin("42", "SVG Source", ""), package)

    module = plugin_root / record.directory
    assert (module / "svg-source.so").is_file()
    assert not (module / "bin/64bit").exists()
    assert (module / "data/locale/en-US.ini").read_bytes() == b"[Plugin]\nName=SVG\n"


def test_install_normalizes_nested_obs_modules_plugin_layout(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / "nested-obs-modules-plugin.tar.gz"
    with tarfile.open(package, "w:gz") as archive:
        files = {
            "usr/lib/obs/obs-modules/plugins/test-plugin/test-plugin.so": _host_elf_fixture(),
            "usr/share/obs/obs-modules/plugins/test-plugin/locale/en-US.ini": b"[Plugin]\n",
        }
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    plugin_root = tmp_path / "plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Linux",
        architecture="x86_64",
        linux_layout="current",
    )

    record = installer.install(Plugin("42", "Test Plugin", ""), package)

    module = plugin_root / record.directory
    assert (module / "test-plugin.so").is_file()
    assert (module / "data/locale/en-US.ini").read_bytes() == b"[Plugin]\n"


def test_install_normalizes_legacy_linux_archive_to_current_layout(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / "legacy-plugin.tar.gz"
    _make_plugin_tarball(package, module_name="test-plugin")
    plugin_root = tmp_path / "plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Linux",
        architecture="x86_64",
        linux_layout="current",
    )

    record = installer.install(Plugin("42", "Test Plugin", ""), package)

    module = plugin_root / record.directory
    assert (module / "test-plugin.so").is_file()
    assert not (module / "bin/64bit").exists()
    assert (module / "data/locale/en-US.ini").is_file()


def test_install_normalizes_current_linux_plugin_archive(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / "current-plugin.tar.gz"
    with tarfile.open(package, "w:gz") as archive:
        files = {
            "test-plugin/test-plugin.so": _host_elf_fixture(),
            "test-plugin/data/locale/en-US.ini": b"[Plugin]\nName=Test\n",
        }
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    plugin_root = tmp_path / "plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Linux",
        architecture="x86_64",
        linux_layout="current",
    )

    record = installer.install(Plugin("42", "Test Plugin", ""), package)

    module = plugin_root / record.directory
    assert (module / "test-plugin.so").is_file()
    assert (module / "data/locale/en-US.ini").read_bytes() == b"[Plugin]\nName=Test\n"


def test_install_normalizes_current_archive_to_legacy_layout_without_nested_data(
    tmp_path: Path,
) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / "current-plugin-legacy-target.tar.gz"
    with tarfile.open(package, "w:gz") as archive:
        files = {
            "test-plugin/test-plugin.so": _host_elf_fixture(),
            "test-plugin/data/locale/en-US.ini": b"[Plugin]\nName=Test\n",
        }
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    plugin_root = tmp_path / "plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Linux",
        architecture="x86_64",
        linux_layout="legacy",
    )

    record = installer.install(Plugin("42", "Test Plugin", ""), package)

    module = plugin_root / record.directory
    assert (module / "bin/64bit/test-plugin.so").is_file()
    assert (module / "data/locale/en-US.ini").read_bytes() == b"[Plugin]\nName=Test\n"
    assert not (module / "bin/64bit/data").exists()


def test_install_validates_nested_libraries_in_legacy_layout(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / "nested-legacy-plugin.tar.gz"
    with tarfile.open(package, "w:gz") as archive:
        files = {
            "obs-plugins/64bit/test-plugin.so": _elf_fixture(62),
            "obs-plugins/64bit/lib/helper.so": _elf_fixture(183),
        }
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    plugin_root = tmp_path / "plugins"
    installer = PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        system="Linux",
        architecture="x86_64",
    )

    with pytest.raises(InstallError, match="does not match host architecture 'x86_64'"):
        installer.install(Plugin("42", "Test Plugin", ""), package)

    assert list(plugin_root.iterdir()) == []


def test_install_copies_direct_plugin_data_contents_to_legacy_data_root(
    tmp_path: Path,
) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / "plugin-layout.tar.gz"
    binary = _host_elf_fixture()
    with tarfile.open(package, "w:gz") as archive:
        files = {
            "plugin/bin/64bit/test-plugin.so": binary,
            "plugin/data/locale/en-US.ini": b"[Plugin]\nName=Test\n",
        }
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    plugin_root = tmp_path / "plugins"
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)

    record = installer.install(Plugin("42", "Test Plugin", ""), package)

    assert (
        plugin_root / record.directory / "data/locale/en-US.ini"
    ).read_bytes() == b"[Plugin]\nName=Test\n"
    assert not (plugin_root / record.directory / "data/obs-plugins").exists()


@pytest.mark.parametrize("package_format", ["zip", "tar", "rpm"])
def test_install_rejects_versioned_only_shared_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, package_format: str
) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / f"versioned-only.{package_format}"
    binary = _host_elf_fixture()
    if package_format == "zip":
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr("bin/64bit/test-plugin.so.1", binary)
    elif package_format == "tar":
        with tarfile.open(package, "w:gz") as archive:
            entry = tarfile.TarInfo("obs-plugins/64bit/test-plugin.so.1")
            entry.size = len(binary)
            archive.addfile(entry, io.BytesIO(binary))
    else:
        _make_fake_rpm(
            package,
            "./usr/lib/obs/obs-plugins/64bit/test-plugin.so.1",
            binary,
            stat.S_IFREG | 0o755,
        )
        _patch_rpm_architecture(monkeypatch, platform.machine().casefold())
    plugin_root = tmp_path / "plugins"
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)

    with pytest.raises(InstallError, match="only versioned Linux shared libraries"):
        installer.install(Plugin("42", "Test Plugin", ""), package)

    assert list(plugin_root.iterdir()) == []


def test_install_rejects_multiple_ambiguous_plugin_binaries(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / "ambiguous.tar.gz"
    with tarfile.open(package, "w:gz") as archive:
        files = {
            "obs-plugins/64bit/first-plugin.so": _host_elf_fixture(),
            "obs-plugins/64bit/second-plugin.so": _host_elf_fixture(),
        }
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    plugin_root = tmp_path / "plugins"
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)

    with pytest.raises(InstallError, match="multiple ambiguous"):
        installer.install(Plugin("42", "Test Plugin", ""), package)

    assert list(plugin_root.iterdir()) == []


def test_install_ignores_non_plugin_shared_libraries_outside_selected_layout(
    tmp_path: Path,
) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    package = tmp_path / "plugin-with-unrelated-library.tar.gz"
    with tarfile.open(package, "w:gz") as archive:
        files = {
            "obs-plugins/64bit/test-plugin.so": _host_elf_fixture(),
            "third-party/lib-unrelated.so": b"not an ELF file and not an OBS plugin",
        }
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    plugin_root = tmp_path / "plugins"
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)

    record = installer.install(Plugin("42", "Test Plugin", ""), package)

    assert (plugin_root / record.directory / "bin/64bit/test-plugin.so").is_file()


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
    payload = _host_elf_fixture()
    _make_fake_rpm(
        package,
        "./usr/lib/obs/obs-plugins/64bit/test-plugin.so",
        payload,
        stat.S_IFREG | 0o755,
        compression,
    )

    class FakeRPM:
        data_offset = 8
        headers = {
            "archive_compression": compression.encode("ascii"),
            "arch": platform.machine().casefold().encode("ascii"),
        }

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
        _elf_fixture(183),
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
        headers = {
            "archive_compression": b"gzip",
            "arch": platform.machine().casefold().encode("ascii"),
        }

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
    first_binary = _host_elf_fixture(b"version one")
    second_binary = _host_elf_fixture(b"version two")
    _make_plugin_tarball(first_package, first_binary)
    _make_plugin_tarball(second_package, second_binary)
    installer = PluginInstaller(store, plugin_root, system="Linux", clock=lambda: 200)

    initial = installer.install(plugin, first_package, version="1.0")
    updated = installer.update(plugin, second_package, version="2.0")

    binary = plugin_root / initial.directory / "bin/64bit/test-plugin.so"
    assert updated.directory == initial.directory
    assert binary.read_bytes() == second_binary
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
    known_good = _host_elf_fixture(b"known-good")
    _make_plugin_tarball(first_package, known_good)
    _make_plugin_tarball(second_package, _host_elf_fixture(b"replacement"))
    installer = PluginInstaller(store, plugin_root)
    record = installer.install(plugin, first_package, version="1.0")
    extra_file = plugin_root / record.directory / "user-notes.txt"
    extra_file.write_text("user-owned data", encoding="utf-8")

    with pytest.raises(InstallError, match="Untracked file"):
        installer.update(plugin, second_package, version="2.0")
    with pytest.raises(InstallError, match="Untracked file"):
        installer.uninstall("42")

    assert extra_file.read_text(encoding="utf-8") == "user-owned data"
    assert (plugin_root / record.directory / "bin/64bit/test-plugin.so").read_bytes() == known_good
    assert installer.list_installed()["42"].version == "1.0"


def test_update_requires_force_for_modified_owned_files(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    plugin_root = tmp_path / "obs-plugins"
    plugin = Plugin("42", "Test Plugin", "https://obsproject.com/forum/resources/test.42/")
    first_package = tmp_path / "first.tar.gz"
    second_package = tmp_path / "second.tar.gz"
    _make_plugin_tarball(first_package, _host_elf_fixture(b"original"))
    latest = _host_elf_fixture(b"latest")
    _make_plugin_tarball(second_package, latest)
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)
    record = installer.install(plugin, first_package, version="1.0")
    binary = plugin_root / record.directory / "bin/64bit/test-plugin.so"
    binary.write_bytes(b"local modification")

    with pytest.raises(InstallError, match="--force"):
        installer.update(plugin, second_package, version="2.0")

    updated = installer.update(plugin, second_package, version="2.0", force=True)

    assert updated.version == "2.0"
    assert binary.read_bytes() == latest


def test_forced_update_with_unchanged_manifest_record_completes_transaction(
    tmp_path: Path,
) -> None:
    import obs_plugin_manager.installer as installer_module

    plugin_root = tmp_path / "plugins"
    archive = tmp_path / "plugin.tar.gz"
    binary = _host_elf_fixture(b"original")
    _make_plugin_tarball(archive, binary)
    plugin = Plugin("42", "Test Plugin", "")
    installer = installer_module.PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
        clock=lambda: 123,
    )
    installed = installer.install(plugin, archive, version="1.0")
    installed_binary = plugin_root / installed.directory / "bin/64bit/test-plugin.so"
    installed_binary.write_bytes(b"local edit")

    updated = installer.update(plugin, archive, version="1.0", force=True)

    assert updated == installed
    assert installed_binary.read_bytes() == binary
    assert not (plugin_root / installer_module.TRANSACTION_JOURNAL).exists()
    assert installer.list_installed()["42"] == installed


def test_update_refuses_to_change_the_actual_module_name(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    plugin_root = tmp_path / "plugins"
    first_archive = tmp_path / "first.tar.gz"
    renamed_archive = tmp_path / "renamed.tar.gz"
    first_binary = _host_elf_fixture(b"original")
    _make_plugin_tarball(first_archive, first_binary, module_name="test-plugin")
    _make_plugin_tarball(
        renamed_archive,
        _host_elf_fixture(b"renamed"),
        module_name="new-module",
    )
    plugin = Plugin("42", "Friendly Title", "")
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)
    record = installer.install(plugin, first_archive, version="1.0")
    binary = plugin_root / record.directory / "bin/64bit/test-plugin.so"

    with pytest.raises(InstallError, match="module name changed"):
        installer.update(plugin, renamed_archive, version="2.0")

    assert binary.read_bytes() == first_binary
    assert installer.list_installed()["42"].version == "1.0"
    assert not (plugin_root / "new-module").exists()
    assert not (plugin_root / ".obs-plugin-manager-transaction.json").exists()


def test_update_migrates_legacy_title_directory_to_unchanged_module_name(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    import obs_plugin_manager.installer as installer_module

    plugin_root = tmp_path / "plugins"
    config_path = tmp_path / "config.json"
    first_archive = tmp_path / "first.tar.gz"
    second_archive = tmp_path / "second.tar.gz"
    first_binary = _host_elf_fixture(b"version one")
    second_binary = _host_elf_fixture(b"version two")
    _make_plugin_tarball(first_archive, first_binary, module_name="actual-module")
    _make_plugin_tarball(second_archive, second_binary, module_name="actual-module")
    store = CatalogStore(config_path)
    plugin = Plugin("42", "Friendly Title", "")
    installer = installer_module.PluginInstaller(store, plugin_root)
    installed = installer.install(plugin, first_archive, version="1.0")

    legacy_directory = "friendly-title"
    legacy_path = plugin_root / legacy_directory
    (plugin_root / installed.directory).rename(legacy_path)
    legacy_record = replace(installed, directory=legacy_directory)
    marker = legacy_path / installer_module.INSTALL_MARKER
    marker.unlink()
    installer_module._write_marker(legacy_path, legacy_record)
    InstallManifestStore(plugin_root / ".obs-plugin-manager.json").save(
        {"42": legacy_record.to_mapping()}
    )

    updated = installer.update(plugin, second_archive, version="2.0")

    assert updated.directory == "actual-module"
    assert (plugin_root / "actual-module/bin/64bit/actual-module.so").read_bytes() == second_binary
    assert not legacy_path.exists()
    assert not list(plugin_root.glob(f"{installer_module._BACKUP_PREFIX}*"))


@pytest.mark.parametrize("point", ["after_backup_move", "after_new_move"])
def test_legacy_directory_migration_recovers_after_rename(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    point: str,
) -> None:
    from dataclasses import replace

    import obs_plugin_manager.installer as installer_module

    plugin_root = tmp_path / "plugins"
    config_path = tmp_path / "config.json"
    first_archive = tmp_path / "first.tar.gz"
    second_archive = tmp_path / "second.tar.gz"
    first_binary = _host_elf_fixture(b"version one")
    second_binary = _host_elf_fixture(b"version two")
    _make_plugin_tarball(first_archive, first_binary, module_name="actual-module")
    _make_plugin_tarball(second_archive, second_binary, module_name="actual-module")
    store = CatalogStore(config_path)
    plugin = Plugin("42", "Friendly Title", "")
    installer = installer_module.PluginInstaller(store, plugin_root)
    installed = installer.install(plugin, first_archive, version="1.0")

    legacy_directory = "friendly-title"
    legacy_path = plugin_root / legacy_directory
    (plugin_root / installed.directory).rename(legacy_path)
    legacy_record = replace(installed, directory=legacy_directory)
    marker = legacy_path / installer_module.INSTALL_MARKER
    marker.unlink()
    installer_module._write_marker(legacy_path, legacy_record)
    InstallManifestStore(plugin_root / ".obs-plugin-manager.json").save(
        {"42": legacy_record.to_mapping()}
    )

    original_rename = installer_module._rename_noreplace

    def interrupted_rename(source: Path, destination: Path) -> None:
        original_rename(source, destination)
        backup_move = source == legacy_path and destination.name.startswith(
            installer_module._BACKUP_PREFIX
        )
        new_move = (
            source.name.startswith(installer_module._STAGE_PREFIX)
            and destination == plugin_root / "actual-module"
        )
        if (point == "after_backup_move" and backup_move) or (
            point == "after_new_move" and new_move
        ):
            raise SimulatedCrash

    monkeypatch.setattr(installer_module, "_rename_noreplace", interrupted_rename)
    with pytest.raises(SimulatedCrash):
        installer.update(plugin, second_archive, version="2.0")
    monkeypatch.setattr(installer_module, "_rename_noreplace", original_rename)

    recovered = installer_module.PluginInstaller(store, plugin_root)
    records = recovered.list_installed()
    assert records["42"].directory == "actual-module"
    assert (plugin_root / "actual-module/bin/64bit/actual-module.so").read_bytes() == second_binary
    assert not list(plugin_root.glob(f"{installer_module._BACKUP_PREFIX}*"))
    assert not (plugin_root / installer_module.TRANSACTION_JOURNAL).exists()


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

    with pytest.raises(InstallError, match="Refusing to overwrite an existing plugin directory"):
        installer.install(plugin, package, version="1.0")

    second_package = tmp_path / "second-module.tar.gz"
    _make_plugin_tarball(second_package, module_name="second-module")
    second = installer.install(plugin, second_package, version="1.0")
    second_binary = plugin_root / second.directory / "bin/64bit/second-module.so"
    second_binary.write_bytes(b"another edit")

    forced_result = installer.uninstall("42", force=True)

    assert forced_result.preserved_files == ()
    assert not (plugin_root / second.directory).exists()
    assert len(installer.retained_backups) == 1
    backup = installer.retained_backups[0]
    assert (backup / "bin/64bit/second-module.so").read_bytes() == b"another edit"
    recovered = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)
    assert recovered.list_installed() == {}
    assert recovered.retained_backups == (backup,)


def test_failed_update_keeps_the_current_install_intact(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    plugin_root = tmp_path / "obs-plugins"
    store = CatalogStore(tmp_path / "config.json")
    plugin = Plugin("42", "Test Plugin", "https://obsproject.com/forum/resources/test.42/")
    current_package = tmp_path / "current.tar.gz"
    invalid_package = tmp_path / "invalid.tar.gz"
    known_good = _host_elf_fixture(b"known-good")
    _make_plugin_tarball(current_package, known_good)
    with tarfile.open(invalid_package, "w:gz") as archive:
        content = b"not an OBS plugin"
        entry = tarfile.TarInfo("README.txt")
        entry.size = len(content)
        archive.addfile(entry, io.BytesIO(content))
    installer = PluginInstaller(store, plugin_root)
    record = installer.install(plugin, current_package, version="1.0")

    with pytest.raises(InstallError, match="shared library"):
        installer.update(plugin, invalid_package, version="2.0")

    assert (plugin_root / record.directory / "bin/64bit/test-plugin.so").read_bytes() == known_good
    assert installer.list_installed()["42"].version == "1.0"


def test_install_refuses_a_module_directory_collision_without_suffixing(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    plugin_root = tmp_path / "obs-plugins"
    unmanaged = plugin_root / "test-plugin"
    unmanaged.mkdir(parents=True)
    (unmanaged / "keep.txt").write_text("user file", encoding="utf-8")
    package = tmp_path / "test-plugin.tar.gz"
    _make_plugin_tarball(package)
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)

    with pytest.raises(InstallError, match="Refusing to overwrite an existing plugin directory"):
        installer.install(
            Plugin(
                "42", "Friendly Display Name", "https://obsproject.com/forum/resources/test.42/"
            ),
            package,
        )

    assert (unmanaged / "keep.txt").read_text(encoding="utf-8") == "user file"
    assert installer.list_installed() == {}


def test_install_uses_staged_module_name_not_the_friendly_title(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    plugin_root = tmp_path / "plugins"
    archive = tmp_path / "module.tar.gz"
    _make_plugin_tarball(archive, module_name="actual-module")
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)

    record = installer.install(Plugin("42", "Completely Different Name", ""), archive)

    assert record.directory == "actual-module"
    assert (plugin_root / "actual-module" / "bin/64bit/actual-module.so").is_file()
    assert not (plugin_root / "completely-different-name").exists()


def test_install_keeps_lib_prefix_in_the_exact_module_stem(tmp_path: Path) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    plugin_root = tmp_path / "plugins"
    archive = tmp_path / "lib-module.tar.gz"
    _make_plugin_tarball(archive, module_name="libactual-module")
    installer = PluginInstaller(CatalogStore(tmp_path / "config.json"), plugin_root)

    record = installer.install(Plugin("42", "Friendly Name", ""), archive)

    assert record.directory == "libactual-module"


@pytest.mark.parametrize(
    "module_name",
    [".obs-plugin-manager.json", ".obs-plugin-manager-transaction.json"],
)
def test_install_rejects_module_names_that_collide_with_manager_state(
    tmp_path: Path,
    module_name: str,
) -> None:
    import obs_plugin_manager.installer as installer_module

    plugin_root = tmp_path / "plugins"
    archive = tmp_path / "reserved-control-path.tar.gz"
    _make_plugin_tarball(archive, module_name=module_name)
    installer = installer_module.PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
    )

    with pytest.raises(InstallError, match="conflicts with an OBS Plugin Manager state file"):
        installer.install(Plugin("42", "Reserved Control Path", ""), archive)

    assert not (plugin_root / module_name).exists()
    assert not (plugin_root / installer_module.TRANSACTION_JOURNAL).exists()
    assert not (plugin_root / ".obs-plugin-manager.json").exists()
    assert not list(plugin_root.glob(f"{installer_module._STAGE_PREFIX}*"))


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


@pytest.mark.parametrize(
    "point",
    ["before_publish", "after_publish", "before_manifest", "after_manifest"],
)
def test_install_recovers_after_each_commit_transition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    point: str,
) -> None:
    import obs_plugin_manager.installer as installer_module

    plugin_root = tmp_path / "plugins"
    config_path = tmp_path / "config.json"
    archive = tmp_path / "plugin.tar.gz"
    binary = _host_elf_fixture(b"version one")
    _make_plugin_tarball(archive, binary)
    installer = installer_module.PluginInstaller(CatalogStore(config_path), plugin_root)
    original_rename = installer_module._rename_noreplace

    if point in {"before_publish", "after_publish"}:

        def interrupted_rename(source: Path, destination: Path) -> None:
            target = source.name.startswith(installer_module._STAGE_PREFIX)
            if target and point == "before_publish":
                raise SimulatedCrash
            original_rename(source, destination)
            if target and point == "after_publish":
                raise SimulatedCrash

        monkeypatch.setattr(installer_module, "_rename_noreplace", interrupted_rename)
    else:
        original_save = installer.manifest_store.save

        def interrupted_save(records) -> None:
            if point == "before_manifest":
                raise SimulatedCrash
            original_save(records)
            raise SimulatedCrash

        monkeypatch.setattr(installer.manifest_store, "save", interrupted_save)

    with pytest.raises(SimulatedCrash):
        installer.install(Plugin("42", "Test Plugin", ""), archive, version="1.0")
    monkeypatch.setattr(installer_module, "_rename_noreplace", original_rename)

    recovered = installer_module.PluginInstaller(CatalogStore(config_path), plugin_root)
    records = recovered.list_installed()
    assert records["42"].version == "1.0"
    assert (
        plugin_root / records["42"].directory / "bin/64bit/test-plugin.so"
    ).read_bytes() == binary
    assert not (plugin_root / installer_module.TRANSACTION_JOURNAL).exists()


@pytest.mark.parametrize(
    "point",
    [
        "before_old_move",
        "after_old_move",
        "before_new_move",
        "after_new_move",
        "before_manifest",
        "after_manifest",
    ],
)
def test_update_recovers_after_each_commit_transition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    point: str,
) -> None:
    import obs_plugin_manager.installer as installer_module

    plugin_root = tmp_path / "plugins"
    config_path = tmp_path / "config.json"
    store = CatalogStore(config_path)
    first_archive = tmp_path / "first.tar.gz"
    second_archive = tmp_path / "second.tar.gz"
    first_binary = _host_elf_fixture(b"version one")
    second_binary = _host_elf_fixture(b"version two")
    _make_plugin_tarball(first_archive, first_binary)
    _make_plugin_tarball(second_archive, second_binary)
    plugin = Plugin("42", "Test Plugin", "")
    installer = installer_module.PluginInstaller(store, plugin_root)
    original = installer.install(plugin, first_archive, version="1.0")
    destination = plugin_root / original.directory
    original_rename = installer_module._rename_noreplace

    if point.endswith("_move"):

        def interrupted_rename(source: Path, target: Path) -> None:
            old_move = source == destination and target.name.startswith(
                installer_module._BACKUP_PREFIX
            )
            new_move = source.name.startswith(installer_module._STAGE_PREFIX)
            selected = old_move if "old" in point else new_move
            if selected and point.startswith("before"):
                raise SimulatedCrash
            original_rename(source, target)
            if selected and point.startswith("after"):
                raise SimulatedCrash

        monkeypatch.setattr(installer_module, "_rename_noreplace", interrupted_rename)
    else:
        original_save = installer.manifest_store.save

        def interrupted_save(records) -> None:
            if point == "before_manifest":
                raise SimulatedCrash
            original_save(records)
            raise SimulatedCrash

        monkeypatch.setattr(installer.manifest_store, "save", interrupted_save)

    with pytest.raises(SimulatedCrash):
        installer.update(plugin, second_archive, version="2.0")
    monkeypatch.setattr(installer_module, "_rename_noreplace", original_rename)

    recovered = installer_module.PluginInstaller(store, plugin_root)
    records = recovered.list_installed()
    assert records["42"].version == "2.0"
    assert (destination / "bin/64bit/test-plugin.so").read_bytes() == second_binary
    assert not list(plugin_root.glob(f"{installer_module._BACKUP_PREFIX}*"))
    assert not (plugin_root / installer_module.TRANSACTION_JOURNAL).exists()


@pytest.mark.parametrize(
    "point",
    [
        "before_old_move",
        "after_old_move",
        "before_preserve_move",
        "after_preserve_move",
        "before_manifest",
        "after_manifest",
    ],
)
def test_uninstall_recovers_and_preserves_local_edits_after_each_transition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    point: str,
) -> None:
    import obs_plugin_manager.installer as installer_module

    plugin_root = tmp_path / "plugins"
    config_path = tmp_path / "config.json"
    store = CatalogStore(config_path)
    archive = tmp_path / "plugin.tar.gz"
    _make_plugin_tarball(archive)
    plugin = Plugin("42", "Test Plugin", "")
    installer = installer_module.PluginInstaller(store, plugin_root)
    record = installer.install(plugin, archive, version="1.0")
    destination = plugin_root / record.directory
    modified = destination / "bin/64bit/test-plugin.so"
    modified.write_bytes(b"locally modified")
    original_rename = installer_module._rename_noreplace

    if point.endswith("_move"):

        def interrupted_rename(source: Path, target: Path) -> None:
            old_move = source == destination and target.name.startswith(
                installer_module._BACKUP_PREFIX
            )
            preserve_move = (
                source.name.startswith(installer_module._STAGE_PREFIX) and target == destination
            )
            selected = old_move if "old" in point else preserve_move
            if selected and point.startswith("before"):
                raise SimulatedCrash
            original_rename(source, target)
            if selected and point.startswith("after"):
                raise SimulatedCrash

        monkeypatch.setattr(installer_module, "_rename_noreplace", interrupted_rename)
    else:
        original_save = installer.manifest_store.save

        def interrupted_save(records) -> None:
            if point == "before_manifest":
                raise SimulatedCrash
            original_save(records)
            raise SimulatedCrash

        monkeypatch.setattr(installer.manifest_store, "save", interrupted_save)

    with pytest.raises(SimulatedCrash):
        installer.uninstall("42")
    monkeypatch.setattr(installer_module, "_rename_noreplace", original_rename)

    recovered = installer_module.PluginInstaller(store, plugin_root)
    assert recovered.list_installed() == {}
    assert modified.read_bytes() == b"locally modified"
    assert not (destination / installer_module.INSTALL_MARKER).exists()
    assert not (plugin_root / installer_module.TRANSACTION_JOURNAL).exists()
    assert not list(plugin_root.glob(f"{installer_module._BACKUP_PREFIX}*"))


def test_update_recovery_resumes_interrupted_backup_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import obs_plugin_manager.installer as installer_module

    plugin_root = tmp_path / "plugins"
    store = CatalogStore(tmp_path / "config.json")
    first_archive = tmp_path / "first.tar.gz"
    second_archive = tmp_path / "second.tar.gz"
    _make_plugin_tarball(first_archive, _host_elf_fixture(b"version one"))
    _make_plugin_tarball(second_archive, _host_elf_fixture(b"version two"))
    plugin = Plugin("42", "Test Plugin", "")
    installer = installer_module.PluginInstaller(store, plugin_root)
    original_record = installer.install(plugin, first_archive, version="1.0")
    original_save = installer.manifest_store.save

    def save_then_crash(records) -> None:
        original_save(records)
        raise SimulatedCrash

    monkeypatch.setattr(installer.manifest_store, "save", save_then_crash)
    with pytest.raises(SimulatedCrash):
        installer.update(plugin, second_archive, version="2.0")

    backup = next(plugin_root.glob(f"{installer_module._BACKUP_PREFIX}*"))
    record = original_record
    first_backup_file = backup / sorted(record.owned_files, reverse=True)[0]
    original_unlink = Path.unlink

    def unlink_then_crash(path: Path, *args, **kwargs) -> None:
        original_unlink(path, *args, **kwargs)
        if path == first_backup_file:
            raise SimulatedCrash

    monkeypatch.setattr(Path, "unlink", unlink_then_crash)
    recovered = installer_module.PluginInstaller(store, plugin_root)
    with pytest.raises(SimulatedCrash):
        recovered.list_installed()

    monkeypatch.setattr(Path, "unlink", original_unlink)
    recovered = installer_module.PluginInstaller(store, plugin_root)
    assert recovered.list_installed()["42"].version == "2.0"
    assert not backup.exists()
    assert not (plugin_root / installer_module.TRANSACTION_JOURNAL).exists()


@pytest.mark.parametrize("point", ["after_backup_move", "after_manifest"])
def test_uninstall_without_edits_recovers_after_rename_and_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    point: str,
) -> None:
    import obs_plugin_manager.installer as installer_module

    plugin_root = tmp_path / "plugins"
    store = CatalogStore(tmp_path / "config.json")
    archive = tmp_path / "plugin.tar.gz"
    _make_plugin_tarball(archive)
    installer = installer_module.PluginInstaller(store, plugin_root)
    record = installer.install(Plugin("42", "Test Plugin", ""), archive)
    destination = plugin_root / record.directory
    original_rename = installer_module._rename_noreplace

    if point == "after_backup_move":

        def interrupted_rename(source: Path, target: Path) -> None:
            is_backup_move = source == destination and target.name.startswith(
                installer_module._BACKUP_PREFIX
            )
            original_rename(source, target)
            if is_backup_move:
                raise SimulatedCrash

        monkeypatch.setattr(installer_module, "_rename_noreplace", interrupted_rename)
    else:
        original_save = installer.manifest_store.save

        def save_then_crash(records) -> None:
            original_save(records)
            raise SimulatedCrash

        monkeypatch.setattr(installer.manifest_store, "save", save_then_crash)

    with pytest.raises(SimulatedCrash):
        installer.uninstall("42")
    monkeypatch.setattr(installer_module, "_rename_noreplace", original_rename)
    recovered = installer_module.PluginInstaller(store, plugin_root)

    assert recovered.list_installed() == {}
    assert not destination.exists()
    assert not list(plugin_root.glob(f"{installer_module._BACKUP_PREFIX}*"))


def test_uninstall_recovery_resumes_cleanup_after_preserving_local_edits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import obs_plugin_manager.installer as installer_module

    plugin_root = tmp_path / "plugins"
    store = CatalogStore(tmp_path / "config.json")
    archive = tmp_path / "plugin.tar.gz"
    _make_plugin_tarball(archive)
    installer = installer_module.PluginInstaller(store, plugin_root)
    record = installer.install(Plugin("42", "Test Plugin", ""), archive)
    destination = plugin_root / record.directory
    modified_relative = "bin/64bit/test-plugin.so"
    (destination / modified_relative).write_bytes(b"locally modified")
    original_save = installer.manifest_store.save

    def save_then_crash(records) -> None:
        original_save(records)
        raise SimulatedCrash

    monkeypatch.setattr(installer.manifest_store, "save", save_then_crash)
    with pytest.raises(SimulatedCrash):
        installer.uninstall("42")

    backup = next(plugin_root.glob(f"{installer_module._BACKUP_PREFIX}*"))
    backup_file = backup / modified_relative
    original_unlink = Path.unlink

    def unlink_then_crash(path: Path, *args, **kwargs) -> None:
        original_unlink(path, *args, **kwargs)
        if path == backup_file:
            raise SimulatedCrash

    monkeypatch.setattr(Path, "unlink", unlink_then_crash)
    recovered = installer_module.PluginInstaller(store, plugin_root)
    with pytest.raises(SimulatedCrash):
        recovered.list_installed()

    monkeypatch.setattr(Path, "unlink", original_unlink)
    recovered = installer_module.PluginInstaller(store, plugin_root)
    assert recovered.list_installed() == {}
    assert (destination / modified_relative).read_bytes() == b"locally modified"
    assert not backup.exists()


def test_update_recovery_retains_modified_files_in_the_old_backup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import obs_plugin_manager.installer as installer_module

    plugin_root = tmp_path / "plugins"
    store = CatalogStore(tmp_path / "config.json")
    first_archive = tmp_path / "first.tar.gz"
    second_archive = tmp_path / "second.tar.gz"
    _make_plugin_tarball(first_archive, _host_elf_fixture(b"version one"))
    _make_plugin_tarball(second_archive, _host_elf_fixture(b"version two"))
    plugin = Plugin("42", "Test Plugin", "")
    installer = installer_module.PluginInstaller(store, plugin_root)
    original_record = installer.install(plugin, first_archive, version="1.0")
    local_edit = plugin_root / original_record.directory / "bin/64bit/test-plugin.so"
    local_edit.write_bytes(b"locally changed before forced update")
    original_save = installer.manifest_store.save

    def save_then_crash(records) -> None:
        original_save(records)
        raise SimulatedCrash

    monkeypatch.setattr(installer.manifest_store, "save", save_then_crash)
    with pytest.raises(SimulatedCrash):
        installer.update(plugin, second_archive, version="2.0", force=True)

    recovered = installer_module.PluginInstaller(store, plugin_root)
    assert recovered.list_installed()["42"].version == "2.0"
    backup = next(plugin_root.glob(f"{installer_module._BACKUP_PREFIX}*"))
    assert (backup / "bin/64bit/test-plugin.so").read_bytes() == (
        b"locally changed before forced update"
    )
    assert (
        plugin_root / original_record.directory / "bin/64bit/test-plugin.so"
    ).read_bytes() == _host_elf_fixture(b"version two")
    assert not (plugin_root / installer_module.TRANSACTION_JOURNAL).exists()


def test_malformed_transaction_journal_fails_closed(tmp_path: Path) -> None:
    import obs_plugin_manager.installer as installer_module

    plugin_root = tmp_path / "plugins"
    plugin_root.mkdir()
    journal = plugin_root / installer_module.TRANSACTION_JOURNAL
    journal.write_text("{broken", encoding="utf-8")
    installer = installer_module.PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
    )

    with pytest.raises(InstallError, match="transaction journal"):
        installer.list_installed()

    assert journal.read_text(encoding="utf-8") == "{broken"


def test_transaction_journal_rejects_unexpected_stage_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import obs_plugin_manager.installer as installer_module

    plugin_root = tmp_path / "plugins"
    config_path = tmp_path / "config.json"
    archive = tmp_path / "plugin.tar.gz"
    _make_plugin_tarball(archive)
    installer = installer_module.PluginInstaller(CatalogStore(config_path), plugin_root)
    original_rename = installer_module._rename_noreplace

    def crash_before_publish(source: Path, destination: Path) -> None:
        if source.name.startswith(installer_module._STAGE_PREFIX):
            raise SimulatedCrash
        original_rename(source, destination)

    monkeypatch.setattr(installer_module, "_rename_noreplace", crash_before_publish)

    with pytest.raises(SimulatedCrash):
        installer.install(Plugin("42", "Test Plugin", ""), archive)

    journal = plugin_root / installer_module.TRANSACTION_JOURNAL
    value = json.loads(journal.read_text(encoding="utf-8"))
    value["stage"] = "../outside"
    journal.write_text(json.dumps(value), encoding="utf-8")
    recovered = installer_module.PluginInstaller(CatalogStore(config_path), plugin_root)

    with pytest.raises(InstallError, match="Unsafe stage path"):
        recovered.list_installed()


def test_transaction_recovery_validates_after_digest_before_publishing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import obs_plugin_manager.installer as installer_module

    plugin_root = tmp_path / "plugins"
    config_path = tmp_path / "config.json"
    archive = tmp_path / "plugin.tar.gz"
    _make_plugin_tarball(archive)
    installer = installer_module.PluginInstaller(CatalogStore(config_path), plugin_root)
    original_rename = installer_module._rename_noreplace

    def crash_before_publish(source: Path, destination: Path) -> None:
        if source.name.startswith(installer_module._STAGE_PREFIX):
            raise SimulatedCrash
        original_rename(source, destination)

    monkeypatch.setattr(installer_module, "_rename_noreplace", crash_before_publish)
    with pytest.raises(SimulatedCrash):
        installer.install(Plugin("42", "Test Plugin", ""), archive)
    monkeypatch.setattr(installer_module, "_rename_noreplace", original_rename)

    journal = plugin_root / installer_module.TRANSACTION_JOURNAL
    value = json.loads(journal.read_text(encoding="utf-8"))
    stage = plugin_root / value["stage"]
    destination = plugin_root / value["new_record"]["directory"]
    value["after_manifest_sha256"] = (
        "0" * 64 if value["after_manifest_sha256"] != "0" * 64 else "1" * 64
    )
    journal.write_text(json.dumps(value), encoding="utf-8")

    recovered = installer_module.PluginInstaller(CatalogStore(config_path), plugin_root)
    with pytest.raises(InstallError, match="after-manifest digest"):
        recovered.list_installed()

    assert stage.is_dir()
    assert not destination.exists()
    assert InstallManifestStore(plugin_root / ".obs-plugin-manager.json").load() is None
    assert journal.is_file()


def test_transaction_recovery_refuses_a_mismatched_backup_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import obs_plugin_manager.installer as installer_module

    plugin_root = tmp_path / "plugins"
    store = CatalogStore(tmp_path / "config.json")
    first_archive = tmp_path / "first.tar.gz"
    second_archive = tmp_path / "second.tar.gz"
    _make_plugin_tarball(first_archive, _host_elf_fixture(b"version one"))
    _make_plugin_tarball(second_archive, _host_elf_fixture(b"version two"))
    plugin = Plugin("42", "Test Plugin", "")
    installer = installer_module.PluginInstaller(store, plugin_root)
    record = installer.install(plugin, first_archive, version="1.0")
    destination = plugin_root / record.directory
    original_rename = installer_module._rename_noreplace

    def crash_after_backup(source: Path, target: Path) -> None:
        original_rename(source, target)
        if source == destination and target.name.startswith(installer_module._BACKUP_PREFIX):
            raise SimulatedCrash

    monkeypatch.setattr(installer_module, "_rename_noreplace", crash_after_backup)
    with pytest.raises(SimulatedCrash):
        installer.update(plugin, second_archive, version="2.0")
    monkeypatch.setattr(installer_module, "_rename_noreplace", original_rename)

    backup = next(plugin_root.glob(f"{installer_module._BACKUP_PREFIX}*"))
    marker = backup / installer_module.INSTALL_MARKER
    marker.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "plugin_id": "999",
                "artifact_sha256": record.artifact_sha256,
                "owned_files_sha256": "0" * 64,
                "owned_directories_sha256": "0" * 64,
                "owned_file_hashes_sha256": "0" * 64,
                "record": record.to_mapping(),
            }
        ),
        encoding="utf-8",
    )
    recovered = installer_module.PluginInstaller(store, plugin_root)

    with pytest.raises(InstallError, match="Ownership marker"):
        recovered.list_installed()

    assert backup.is_dir()
    assert not destination.exists()
    assert (
        InstallManifestStore(plugin_root / ".obs-plugin-manager.json").load()["42"]["version"]
        == "1.0"
    )


def test_transaction_recovery_refuses_an_ambiguous_manifest_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import obs_plugin_manager.installer as installer_module

    plugin_root = tmp_path / "plugins"
    store = CatalogStore(tmp_path / "config.json")
    first_archive = tmp_path / "first.tar.gz"
    second_archive = tmp_path / "second.tar.gz"
    _make_plugin_tarball(first_archive, _host_elf_fixture(b"version one"))
    _make_plugin_tarball(second_archive, _host_elf_fixture(b"version two"))
    plugin = Plugin("42", "Test Plugin", "")
    installer = installer_module.PluginInstaller(store, plugin_root)
    record = installer.install(plugin, first_archive, version="1.0")
    destination = plugin_root / record.directory
    original_rename = installer_module._rename_noreplace

    def crash_after_backup(source: Path, target: Path) -> None:
        original_rename(source, target)
        if source == destination and target.name.startswith(installer_module._BACKUP_PREFIX):
            raise SimulatedCrash

    monkeypatch.setattr(installer_module, "_rename_noreplace", crash_after_backup)
    with pytest.raises(SimulatedCrash):
        installer.update(plugin, second_archive, version="2.0")
    monkeypatch.setattr(installer_module, "_rename_noreplace", original_rename)

    changed = record.to_mapping()
    changed["version"] = "1.5"
    InstallManifestStore(plugin_root / ".obs-plugin-manager.json").save({"42": changed})
    recovered = installer_module.PluginInstaller(store, plugin_root)

    with pytest.raises(InstallError, match="either recorded transaction state"):
        recovered.list_installed()

    assert not destination.exists()
    assert list(plugin_root.glob(f"{installer_module._BACKUP_PREFIX}*"))
    assert list(plugin_root.glob(f"{installer_module._STAGE_PREFIX}*"))


def test_manifest_lock_preserves_concurrent_installs_for_different_plugins(
    tmp_path: Path,
) -> None:
    import obs_plugin_manager.installer as installer_module

    if installer_module.fcntl is None:
        pytest.skip("Interprocess flock is available on Linux only.")
    context = multiprocessing.get_context("fork")
    plugin_root = tmp_path / "plugins"
    config_path = tmp_path / "config.json"
    first_archive = tmp_path / "first.tar.gz"
    second_archive = tmp_path / "second.tar.gz"
    _make_plugin_tarball(
        first_archive,
        _host_elf_fixture(b"first"),
        module_name="first-module",
    )
    _make_plugin_tarball(
        second_archive,
        _host_elf_fixture(b"second"),
        module_name="second-module",
    )
    barrier = context.Barrier(2)
    results = context.Queue()
    processes = [
        context.Process(
            target=_concurrent_install_worker,
            args=(
                str(plugin_root),
                str(config_path),
                str(archive),
                plugin_id,
                title,
                barrier,
                results,
            ),
        )
        for archive, plugin_id, title in (
            (first_archive, "42", "First Plugin"),
            (second_archive, "43", "Second Plugin"),
        )
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=20)

    assert all(process.exitcode == 0 for process in processes)
    assert [results.get(timeout=2) for _ in processes] == ["", ""]
    installed = installer_module.PluginInstaller(CatalogStore(config_path), plugin_root)
    assert set(installed.list_installed()) == {"42", "43"}


def test_install_does_not_replace_a_raced_in_empty_destination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import obs_plugin_manager.installer as installer_module

    plugin_root = tmp_path / "plugins"
    archive = tmp_path / "plugin.tar.gz"
    _make_plugin_tarball(archive)
    installer = installer_module.PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
    )
    original_rename = installer_module._rename_noreplace

    def create_raced_destination(source: Path, destination: Path) -> None:
        if source.name.startswith(installer_module._STAGE_PREFIX):
            destination.mkdir()
        original_rename(source, destination)

    monkeypatch.setattr(installer_module, "_rename_noreplace", create_raced_destination)
    with pytest.raises(InstallError, match="recovery is pending"):
        installer.install(Plugin("42", "Test Plugin", ""), archive)
    monkeypatch.setattr(installer_module, "_rename_noreplace", original_rename)

    raced_destination = plugin_root / "test-plugin"
    assert raced_destination.is_dir()
    assert list(raced_destination.iterdir()) == []
    recovered = installer_module.PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
    )
    original_cleanup = installer_module.PluginInstaller._cleanup_owned_directory

    def crash_during_stage_cleanup(
        self,
        directory: Path,
        record,
        allow_modified,
    ) -> bool:
        if directory.name.startswith(installer_module._STAGE_PREFIX):
            raise SimulatedCrash
        return original_cleanup(self, directory, record, allow_modified)

    monkeypatch.setattr(
        installer_module.PluginInstaller,
        "_cleanup_owned_directory",
        crash_during_stage_cleanup,
    )
    with pytest.raises(SimulatedCrash):
        recovered.list_installed()
    assert not (plugin_root / installer_module.TRANSACTION_JOURNAL).exists()
    assert list(plugin_root.glob(f"{installer_module._STAGE_PREFIX}*"))

    monkeypatch.setattr(
        installer_module.PluginInstaller,
        "_cleanup_owned_directory",
        original_cleanup,
    )
    recovered = installer_module.PluginInstaller(
        CatalogStore(tmp_path / "config.json"),
        plugin_root,
    )
    assert recovered.list_installed() == {}
    assert not (plugin_root / installer_module.TRANSACTION_JOURNAL).exists()
    assert not list(plugin_root.glob(f"{installer_module._STAGE_PREFIX}*"))
    assert list(raced_destination.iterdir()) == []

    other_archive = tmp_path / "other-plugin.tar.gz"
    _make_plugin_tarball(other_archive, module_name="other-plugin")
    other = recovered.install(Plugin("43", "Other Plugin", ""), other_archive)
    assert (plugin_root / other.directory / "bin/64bit/other-plugin.so").is_file()
