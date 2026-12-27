from __future__ import annotations

import io
import json
import platform
import tarfile
from email.message import Message
from io import BytesIO
from pathlib import Path

import pytest

from obs_plugin_manager.cli import (
    _choose_plugin,
    _compare_versions,
    _match_plugins,
    _print_compatibility,
    main,
)
from obs_plugin_manager.errors import AmbiguousPluginError
from obs_plugin_manager.models import Plugin, PluginDetails
from obs_plugin_manager.storage import CatalogSnapshot, CatalogStore, InstallManifestStore


class FakeForumClient:
    def __init__(self, details: PluginDetails | None = None) -> None:
        self.details = details or PluginDetails()

    def fetch_catalog(self) -> dict[str, Plugin]:
        plugin = Plugin(
            "123",
            "Example Plugin",
            "https://obsproject.com/forum/resources/example.123/",
            author="Ada",
        )
        return {plugin.plugin_id: plugin}

    def fetch_plugin_details(self, plugin: Plugin) -> PluginDetails:
        return self.details


class FakeDownloadResponse(BytesIO):
    def __init__(self, payload: bytes, url: str) -> None:
        super().__init__(payload)
        self.url = url
        self.headers = Message()
        self.headers["Content-Type"] = "application/gzip"
        self.headers["Content-Length"] = str(len(payload))

    def geturl(self) -> str:
        return self.url

    def __enter__(self) -> FakeDownloadResponse:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def _plugin_library(payload: bytes) -> bytes:
    machines = {"x86_64": 62, "amd64": 62, "aarch64": 183, "arm64": 183}
    machine = machines.get(platform.machine().casefold())
    if machine is None:
        raise AssertionError(f"Test host architecture is not supported: {platform.machine()}")
    header = bytearray(64)
    header[:7] = b"\x7fELF\x02\x01\x01"
    header[16:18] = (3).to_bytes(2, "little")
    header[18:20] = machine.to_bytes(2, "little")
    header[20:24] = (1).to_bytes(4, "little")
    header[52:54] = (64).to_bytes(2, "little")
    return bytes(header) + payload


def _plugin_package(payload: bytes) -> bytes:
    binary = _plugin_library(payload)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        entry = tarfile.TarInfo("obs-plugins/64bit/example-plugin.so")
        entry.size = len(binary)
        entry.mode = 0o644
        archive.addfile(entry, io.BytesIO(binary))
    return buffer.getvalue()


def test_refresh_and_search_commands_use_local_cache(
    tmp_path: Path,
    capsys,
) -> None:
    config_path = tmp_path / "manager.json"

    assert (
        main(
            ["--config", str(config_path), "refresh"],
            forum_client=FakeForumClient(),
        )
        == 0
    )
    assert "Cached 1 plugins." in capsys.readouterr().out

    assert main(["--config", str(config_path), "search", "example"]) == 0
    output = capsys.readouterr().out
    assert "123\tExample Plugin" in output
    assert "Author: Ada" in output


def test_no_command_prints_help(capsys) -> None:
    assert main([]) == 0
    assert "usage: obs-plugin-manager" in capsys.readouterr().out


def test_plugin_name_lookup_uses_exact_then_prefix_then_substring() -> None:
    plugins = {
        "1": Plugin("1", "Audio Tools", "https://example.org/1"),
        "2": Plugin("2", "Audio Tools Plus", "https://example.org/2"),
        "3": Plugin("3", "OBS Audio Bridge", "https://example.org/3"),
    }

    assert [plugin.plugin_id for plugin in _match_plugins(" AUDIO TOOLS ", plugins)] == ["1"]
    assert [plugin.plugin_id for plugin in _match_plugins("audio", plugins)] == ["1", "2"]
    assert [plugin.plugin_id for plugin in _match_plugins("tools plus", plugins)] == ["2"]
    assert [plugin.plugin_id for plugin in _match_plugins("bridge", plugins)] == ["3"]
    assert [plugin.plugin_id for plugin in _match_plugins("2", plugins)] == ["2"]
    assert _match_plugins("missing", plugins) == []


def test_plugin_name_lookup_prefers_prefix_matches_over_substring_matches() -> None:
    plugins = {
        "1": Plugin("1", "Audio Bridge", "https://example.org/1"),
        "2": Plugin("2", "OBS Audio Tools", "https://example.org/2"),
    }

    matches = _match_plugins("audio", plugins)

    assert [plugin.plugin_id for plugin in matches] == ["1"]


def test_multiple_plugin_matches_prompt_for_a_selection(capsys) -> None:
    plugins = [
        Plugin("1", "Audio Tools", "https://example.org/1"),
        Plugin("2", "Audio Tools Plus", "https://example.org/2"),
    ]

    selected = _choose_plugin(plugins, input_fn=lambda prompt: "2")

    assert selected == plugins[1]
    assert "Multiple plugins match:" in capsys.readouterr().out


def test_invalid_multiple_plugin_selection_returns_none(capsys) -> None:
    plugins = [
        Plugin("1", "Audio Tools", "https://example.org/1"),
        Plugin("2", "Audio Tools Plus", "https://example.org/2"),
    ]

    assert _choose_plugin(plugins, input_fn=lambda prompt: "unknown") is None
    assert "No valid plugin selection" in capsys.readouterr().err


def test_noninteractive_plugin_ambiguity_lists_ids_instead_of_prompting() -> None:
    plugins = [
        Plugin("1", "Audio Tools", "https://example.org/1"),
        Plugin("2", "Audio Tools Plus", "https://example.org/2"),
    ]

    with pytest.raises(AmbiguousPluginError, match="ID: 1"):
        _choose_plugin(plugins, input_fn=lambda prompt: "", selector="audio", interactive=False)


def test_install_dry_run_resolves_plan_without_downloading_or_creating_plugin_root(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    import obs_plugin_manager.downloads as downloads

    config_path = tmp_path / "manager.json"
    plugin_root = tmp_path / "obs-plugins"
    plugin = Plugin("123", "Example Plugin", "https://obsproject.com/forum/resources/example.123/")
    store = CatalogStore(config_path)
    store.save(CatalogSnapshot({plugin.plugin_id: plugin}, updated_at=1))
    rules_path = tmp_path / "rules.json"
    rules_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "plugins": {
                    "123": {"direct_download_urls": ["https://downloads.example/plugin.tar.gz"]}
                },
            }
        ),
        encoding="utf-8",
    )
    store.set_settings({"download_rules_url": str(rules_path)})

    def unexpected_download(*args, **kwargs):
        raise AssertionError("dry-run must not download")

    monkeypatch.setattr(downloads, "urlopen", unexpected_download)

    result = main(
        [
            "--config",
            str(config_path),
            "install",
            "Example Plugin",
            "--plugin-dir",
            str(plugin_root),
            "--dry-run",
        ],
        forum_client=FakeForumClient(),
    )

    assert result == 0
    assert not plugin_root.exists()
    output = capsys.readouterr().out
    assert "Would install Example Plugin" in output
    assert f"Plugin root: {plugin_root}" in output
    assert "Module directory: determined from the downloaded archive." in output


def test_installed_command_reads_the_separate_manifest_and_global_options_parse(
    tmp_path: Path,
    capsys,
) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    plugin_root = tmp_path / "obs-plugins"
    package = tmp_path / "example.tar.gz"
    package.write_bytes(_plugin_package(b"plugin bytes"))
    plugin = Plugin("123", "Example Plugin", "https://obsproject.com/forum/resources/example.123/")
    PluginInstaller(
        CatalogStore(tmp_path / "manager.json"),
        plugin_root,
        system="Linux",
        manifest_path=tmp_path / "state.json",
    ).install(plugin, package, version="1.2.3")

    assert (
        main(
            [
                "--plugin-dir",
                str(plugin_root),
                "--state-file",
                str(tmp_path / "state.json"),
                "installed",
            ]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert "Example Plugin 1.2.3 (ID: 123)" in output
    assert "example.tar.gz" in output


def test_local_archive_install_update_and_uninstall_are_manager_tracked(
    tmp_path: Path,
    capsys,
) -> None:
    config_path = tmp_path / "manager.json"
    plugin_root = tmp_path / "obs-plugins"
    first_archive = tmp_path / "local-plugin-1.tar.gz"
    second_archive = tmp_path / "local-plugin-2.tar.gz"
    first_archive.write_bytes(_plugin_package(b"version one"))
    second_archive.write_bytes(_plugin_package(b"version two"))

    assert (
        main(
            [
                "--config",
                str(config_path),
                "install-archive",
                str(first_archive),
                "--name",
                "Local Plugin",
                "--version",
                "1.0",
                "--plugin-dir",
                str(plugin_root),
            ]
        )
        == 0
    )
    installed_binary = plugin_root / "example-plugin/bin/64bit/example-plugin.so"
    assert installed_binary.read_bytes() == _plugin_library(b"version one")
    installed_binary.write_bytes(b"local edit")

    assert (
        main(
            [
                "--config",
                str(config_path),
                "install-archive",
                str(second_archive),
                "--name",
                "Local Plugin",
                "--version",
                "2.0",
                "--update",
                "--force",
                "--plugin-dir",
                str(plugin_root),
            ]
        )
        == 0
    )
    warning = capsys.readouterr().err
    assert "Warning: modified plugin files were retained in backup:" in warning
    backup_path = Path(warning.split("backup: ", maxsplit=1)[1].strip())
    assert (backup_path / "bin/64bit/example-plugin.so").read_bytes() == b"local edit"
    assert installed_binary.read_bytes() == _plugin_library(b"version two")

    assert (
        main(
            [
                "--config",
                str(config_path),
                "installed",
                "--plugin-dir",
                str(plugin_root),
            ]
        )
        == 0
    )
    assert "Local Plugin 2.0 (ID: local-local-plugin)" in capsys.readouterr().out

    assert (
        main(
            [
                "--config",
                str(config_path),
                "uninstall",
                "Local Plugin",
                "--plugin-dir",
                str(plugin_root),
            ]
        )
        == 0
    )
    assert not (plugin_root / "example-plugin").exists()
    assert InstallManifestStore(plugin_root / ".obs-plugin-manager.json").load() == {}


def test_flatpak_target_installs_tracks_and_uninstalls_in_flatpak_user_data(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("OBS_PLUGINS_PATH", raising=False)
    config_path = tmp_path / "manager.json"
    archive = tmp_path / "flatpak-plugin.zip"
    archive.write_bytes(_plugin_package(b"flatpak plugin"))
    plugin_root = tmp_path / ".var/app/com.obsproject.Studio/data/obs-studio/plugins"

    assert (
        main(
            [
                "--config",
                str(config_path),
                "install-archive",
                str(archive),
                "--name",
                "Flatpak Plugin",
                "--target",
                "flatpak",
            ]
        )
        == 0
    )
    assert (plugin_root / "example-plugin/example-plugin.so").read_bytes() == (
        _plugin_library(b"flatpak plugin")
    )
    assert "Location: " + str(plugin_root / "example-plugin") in capsys.readouterr().out

    assert main(["--config", str(config_path), "installed", "--target", "flatpak"]) == 0
    assert "Flatpak Plugin unknown version (ID: local-flatpak-plugin)" in capsys.readouterr().out

    assert (
        main(
            [
                "--config",
                str(config_path),
                "uninstall",
                "Flatpak Plugin",
                "--target",
                "flatpak",
            ]
        )
        == 0
    )
    assert not (plugin_root / "example-plugin").exists()


def test_local_archive_requires_a_local_plugin_id(tmp_path: Path, capsys) -> None:
    result = main(
        [
            "--config",
            str(tmp_path / "manager.json"),
            "install-archive",
            str(tmp_path / "unused.tar.gz"),
            "--name",
            "Local Plugin",
            "--plugin-id",
            "123",
            "--plugin-dir",
            str(tmp_path / "obs-plugins"),
        ]
    )

    assert result == 1
    assert "must begin with 'local-'" in capsys.readouterr().err


def test_forced_uninstall_reports_retained_backup_path(tmp_path: Path, capsys) -> None:
    from obs_plugin_manager.installer import PluginInstaller

    config_path = tmp_path / "manager.json"
    plugin_root = tmp_path / "plugins"
    archive = tmp_path / "local-plugin.tar.gz"
    archive.write_bytes(_plugin_package(b"original"))
    installer = PluginInstaller(CatalogStore(config_path), plugin_root)
    record = installer.install(
        Plugin("local-local-plugin", "Local Plugin", ""),
        archive,
        version="1.0",
    )
    modified_binary = plugin_root / record.directory / "bin/64bit/example-plugin.so"
    modified_binary.write_bytes(b"local edit")

    result = main(
        [
            "--config",
            str(config_path),
            "uninstall",
            "Local Plugin",
            "--force",
            "--plugin-dir",
            str(plugin_root),
        ]
    )

    assert result == 0
    warning = capsys.readouterr().err
    assert "Warning: modified plugin files were retained in backup:" in warning
    backup_path = Path(warning.split("backup: ", maxsplit=1)[1].strip())
    assert (backup_path / "bin/64bit/example-plugin.so").read_bytes() == b"local edit"


def test_install_github_repository_tracks_source_and_updates_from_latest_release(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    import obs_plugin_manager.downloads as downloads

    config_path = tmp_path / "manager.json"
    plugin_root = tmp_path / "obs-plugins"
    rules_path = tmp_path / "rules.json"
    rules_path.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    CatalogStore(config_path).set_settings({"download_rules_url": str(rules_path)})
    payloads = [
        _plugin_package(b"version one"),
        _plugin_package(b"version two"),
        _plugin_package(b"version three"),
    ]
    releases = [
        {
            "tag_name": f"v{index}.0",
            "assets": [
                {
                    "name": "example-linux-x64.tar.gz",
                    "browser_download_url": "https://downloads.example/example.tar.gz",
                }
            ],
        }
        for index in (1, 2, 3)
    ]

    def fetch_release(url: str, timeout: float):
        assert url.endswith("/repos/example/plugin/releases/latest")
        return releases.pop(0)

    def open_download(request, timeout: float) -> FakeDownloadResponse:
        return FakeDownloadResponse(payloads.pop(0), request.full_url)

    class NoCatalogForum:
        def fetch_catalog(self):
            raise AssertionError("repository installation must not refresh the OBS catalog")

        def fetch_plugin_details(self, plugin):
            raise AssertionError("repository installation has no OBS resource page")

    monkeypatch.setattr(downloads, "_fetch_json", fetch_release)
    monkeypatch.setattr(downloads, "urlopen", open_download)
    forum = NoCatalogForum()

    assert (
        main(
            [
                "--config",
                str(config_path),
                "install",
                "https://github.com/example/plugin.git",
                "--plugin-dir",
                str(plugin_root),
            ],
            forum_client=forum,
        )
        == 0
    )

    manifest = InstallManifestStore(plugin_root / ".obs-plugin-manager.json")
    records = manifest.load()
    plugin_id = next(iter(records))
    record = records[plugin_id]
    assert plugin_id.startswith("repo-example-plugin-")
    assert record["source_url"] == "https://github.com/example/plugin"
    assert record["version"] == "v1.0"

    assert (
        main(
            [
                "--config",
                str(config_path),
                "update",
                plugin_id,
                "--plugin-dir",
                str(plugin_root),
            ],
            forum_client=forum,
        )
        == 0
    )
    assert manifest.load()[plugin_id]["version"] == "v2.0"
    assert (
        plugin_root / records[plugin_id]["directory"] / "bin/64bit/example-plugin.so"
    ).read_bytes() == _plugin_library(b"version two")

    assert (
        main(
            [
                "--config",
                str(config_path),
                "update",
                "--plugin-dir",
                str(plugin_root),
            ],
            forum_client=forum,
        )
        == 0
    )
    assert manifest.load()[plugin_id]["version"] == "v3.0"
    assert "Compatibility status: no OBS compatibility metadata" in capsys.readouterr().err


def test_repository_install_with_flatpak_target_chooses_flatpak_release_asset(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import obs_plugin_manager.downloads as downloads

    config_path = tmp_path / "manager.json"
    plugin_root = tmp_path / "flatpak-plugins"
    rules_path = tmp_path / "rules.json"
    rules_path.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    CatalogStore(config_path).set_settings({"download_rules_url": str(rules_path)})
    release = {
        "tag_name": "v1.0",
        "assets": [
            {
                "name": "example-linux-x64.tar.gz",
                "browser_download_url": "https://downloads.example/native.tar.gz",
            },
            {
                "name": "example-flatpak-linux-x64.tar.gz",
                "browser_download_url": "https://downloads.example/flatpak.tar.gz",
            },
        ],
    }

    monkeypatch.setattr(downloads, "_fetch_json", lambda url, timeout: release)
    monkeypatch.setattr(
        downloads,
        "urlopen",
        lambda request, timeout: FakeDownloadResponse(
            _plugin_package(b"flatpak release"),
            request.full_url,
        ),
    )

    class NoCatalogForum:
        def fetch_catalog(self):
            raise AssertionError("repository installation must not refresh the OBS catalog")

        def fetch_plugin_details(self, plugin):
            raise AssertionError("repository installation has no OBS resource page")

    assert (
        main(
            [
                "--config",
                str(config_path),
                "install",
                "https://github.com/example/plugin",
                "--target",
                "flatpak",
                "--plugin-dir",
                str(plugin_root),
            ],
            forum_client=NoCatalogForum(),
        )
        == 0
    )

    records = InstallManifestStore(plugin_root / ".obs-plugin-manager.json").load()
    record = next(iter(records.values()))
    assert record["artifact_name"] == "example-flatpak-linux-x64.tar.gz"
    assert (
        plugin_root / record["directory"] / "bin/64bit/example-plugin.so"
    ).read_bytes() == _plugin_library(b"flatpak release")


def test_install_rejects_unsafe_github_repository_urls(tmp_path: Path, capsys) -> None:
    result = main(
        [
            "--config",
            str(tmp_path / "manager.json"),
            "install",
            "https://github.com/example/plugin/tree/main",
            "--plugin-dir",
            str(tmp_path / "obs-plugins"),
        ]
    )

    assert result == 1
    assert "form https://github.com/OWNER/REPO" in capsys.readouterr().err


def test_version_option_prints_package_version(capsys) -> None:
    with pytest.raises(SystemExit, match="0"):
        main(["--version"])
    assert "obs-plugin-manager 0.4.0" in capsys.readouterr().out


def test_obs_version_comparison_is_advisory_and_accepts_dotted_versions(capsys) -> None:
    assert _compare_versions("30.2.0", "30.2") == 0
    assert _compare_versions("29.1", "30.0") == -1
    assert _compare_versions("31.0", "30.2.1") == 1
    assert _compare_versions("unknown", "30.2") is None

    _print_compatibility(PluginDetails(minimum_obs_version="30.2"), "29.1")

    assert "OBS 29.1 is older" in capsys.readouterr().err


def test_compatibility_warning_checks_declared_bit_width(capsys) -> None:
    _print_compatibility(PluginDetails(bit_versions=("32-bit",)), None, "x86_64")

    assert "lists 32-bit" in capsys.readouterr().err


def test_compatibility_output_includes_targets_extension_and_maximum(capsys) -> None:
    _print_compatibility(
        PluginDetails(
            maximum_obs_version="31.0",
            architectures=("aarch64",),
            targets=("flatpak",),
            flatpak_extension_id="com.obsproject.Studio.Plugin.Example",
            flatpak_branch="test",
        ),
        "32.0",
    )

    output = capsys.readouterr().err
    assert "supported architectures aarch64" in output
    assert "targets: flatpak" in output
    assert "Plugin.Example//test" in output
    assert "OBS 32.0 is newer" in output


def test_flatpak_extensions_cli_only_reports_manual_install_commands(monkeypatch, capsys) -> None:
    import obs_plugin_manager.cli as cli
    from obs_plugin_manager.flatpak import FlatpakExtension

    calls: list[tuple[str | None, str, str]] = []

    class FakeDiscovery:
        def __init__(self, timeout: float):
            assert timeout == 20.0

        def discover(self, query=None, *, remote="flathub", scope="both"):
            calls.append((query, remote, scope))
            return [
                FlatpakExtension(
                    "com.obsproject.Studio.Plugin.Example",
                    "x86_64",
                    "stable",
                    remote,
                    "user",
                )
            ]

    monkeypatch.setattr(cli, "FlatpakExtensionDiscovery", FakeDiscovery)

    assert main(["flatpak-extensions", "example", "--remote", "flathub", "--scope", "user"]) == 0

    output = capsys.readouterr().out
    assert calls == [("example", "flathub", "user")]
    assert "discovery only" in output
    assert "flatpak install --user flathub runtime/" in output
    assert "native Linux plugin builds are not interchangeable" in output


def test_install_dry_run_reports_minimum_obs_version_without_blocking(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    import obs_plugin_manager.downloads as downloads

    config_path = tmp_path / "manager.json"
    plugin_root = tmp_path / "obs-plugins"
    plugin = Plugin("123", "Example Plugin", "https://obsproject.com/forum/resources/example.123/")
    store = CatalogStore(config_path)
    store.save(CatalogSnapshot({plugin.plugin_id: plugin}, updated_at=1))
    rules_path = tmp_path / "rules.json"
    rules_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "plugins": {
                    "123": {"direct_download_urls": ["https://downloads.example/plugin.tar.gz"]}
                },
            }
        ),
        encoding="utf-8",
    )
    store.set_settings({"download_rules_url": str(rules_path)})
    monkeypatch.setattr(
        downloads,
        "urlopen",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("dry-run must not download")),
    )

    result = main(
        [
            "--config",
            str(config_path),
            "install",
            "Example Plugin",
            "--plugin-dir",
            str(plugin_root),
            "--obs-version",
            "29.1",
            "--dry-run",
        ],
        forum_client=FakeForumClient(PluginDetails(minimum_obs_version="30.2")),
    )

    assert result == 0
    assert not plugin_root.exists()
    assert "OBS 29.1 is older" in capsys.readouterr().err


def test_install_rejects_non_installable_native_installer_asset(
    tmp_path: Path,
    capsys,
) -> None:
    config_path = tmp_path / "manager.json"
    plugin_root = tmp_path / "obs-plugins"
    plugin = Plugin("123", "Example Plugin", "https://obsproject.com/forum/resources/example.123/")
    store = CatalogStore(config_path)
    store.save(CatalogSnapshot({plugin.plugin_id: plugin}, updated_at=1))
    rules_path = tmp_path / "rules.json"
    rules_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "plugins": {
                    "123": {
                        "direct_download_urls": ["https://downloads.example/plugin-installer.exe"]
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    store.set_settings({"download_rules_url": str(rules_path)})

    result = main(
        [
            "--config",
            str(config_path),
            "install",
            "Example Plugin",
            "--plugin-dir",
            str(plugin_root),
        ],
        forum_client=FakeForumClient(),
    )

    assert result == 1
    assert not plugin_root.exists()
    error = capsys.readouterr().err
    assert "will not run native installers" in error
    assert "plugin-installer.exe" in error


def test_cli_installs_updates_and_uninstalls_by_plugin_name(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    import obs_plugin_manager.downloads as downloads

    config_path = tmp_path / "manager.json"
    plugin_root = tmp_path / "obs-plugins"
    plugin = Plugin("123", "Example Plugin", "https://obsproject.com/forum/resources/example.123/")
    store = CatalogStore(config_path)
    store.save(CatalogSnapshot({plugin.plugin_id: plugin}))
    rules_path = tmp_path / "rules.json"
    rules_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "plugins": {
                    "123": {"direct_download_urls": ["https://downloads.example/plugin.tar.gz"]}
                },
            }
        ),
        encoding="utf-8",
    )
    store.set_settings({"download_rules_url": str(rules_path)})
    payloads = [_plugin_package(b"version one"), _plugin_package(b"version two")]

    def open_download(request, timeout: float) -> FakeDownloadResponse:
        return FakeDownloadResponse(payloads.pop(0), request.full_url)

    monkeypatch.setattr(downloads, "urlopen", open_download)
    fake_forum = FakeForumClient()

    assert (
        main(
            [
                "--config",
                str(config_path),
                "install",
                "Example Plugin",
                "--plugin-dir",
                str(plugin_root),
            ],
            forum_client=fake_forum,
        )
        == 0
    )
    installed_path = plugin_root / "example-plugin/bin/64bit/example-plugin.so"
    assert installed_path.read_bytes() == _plugin_library(b"version one")

    assert (
        main(
            [
                "--config",
                str(config_path),
                "update",
                "Example Plugin",
                "--plugin-dir",
                str(plugin_root),
            ],
            forum_client=fake_forum,
        )
        == 0
    )
    assert installed_path.read_bytes() == _plugin_library(b"version two")

    assert (
        main(
            [
                "--config",
                str(config_path),
                "uninstall",
                "Example Plugin",
                "--plugin-dir",
                str(plugin_root),
            ],
            forum_client=fake_forum,
        )
        == 0
    )
    assert not (plugin_root / "example-plugin").exists()
    assert InstallManifestStore(plugin_root / ".obs-plugin-manager.json").load() == {}
    output = capsys.readouterr().out
    assert "Installed Example Plugin" in output
    assert "Updated Example Plugin" in output
    assert "Uninstalled Example Plugin" in output


def test_update_without_selector_updates_all_managed_plugins(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    import obs_plugin_manager.downloads as downloads
    from obs_plugin_manager.installer import PluginInstaller

    config_path = tmp_path / "manager.json"
    plugin_root = tmp_path / "obs-plugins"
    plugin = Plugin("123", "Example Plugin", "https://obsproject.com/forum/resources/example.123/")
    store = CatalogStore(config_path)
    store.save(CatalogSnapshot({plugin.plugin_id: plugin}))
    rules_path = tmp_path / "rules.json"
    rules_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "plugins": {
                    "123": {"direct_download_urls": ["https://downloads.example/plugin.tar.gz"]}
                },
            }
        ),
        encoding="utf-8",
    )
    store.set_settings({"download_rules_url": str(rules_path)})
    package_path = tmp_path / "initial.tar.gz"
    package_path.write_bytes(_plugin_package(b"initial"))
    PluginInstaller(store, plugin_root, system="Linux").install(
        plugin,
        package_path,
        version="1.0",
    )

    def open_download(request, timeout: float) -> FakeDownloadResponse:
        return FakeDownloadResponse(_plugin_package(b"updated"), request.full_url)

    monkeypatch.setattr(downloads, "urlopen", open_download)

    assert (
        main(
            [
                "--config",
                str(config_path),
                "update",
                "--plugin-dir",
                str(plugin_root),
            ],
            forum_client=FakeForumClient(),
        )
        == 0
    )

    assert (
        plugin_root / "example-plugin/bin/64bit/example-plugin.so"
    ).read_bytes() == _plugin_library(b"updated")
    assert "Updated Example Plugin" in capsys.readouterr().out
