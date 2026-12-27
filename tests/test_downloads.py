from __future__ import annotations

import hashlib
from email.message import Message
from io import BytesIO
from pathlib import Path

import pytest

from obs_plugin_manager.downloads import (
    ArtifactDownloader,
    DownloadCandidate,
    DownloadResolver,
    installable_candidates,
)
from obs_plugin_manager.errors import ArtifactDownloadError, DownloadResolutionError
from obs_plugin_manager.models import Plugin, PluginDetails
from obs_plugin_manager.rules import DownloadRules


def _rules(plugin_rules: dict | None = None) -> DownloadRules:
    return DownloadRules.from_mapping(
        {
            "schema_version": 1,
            "hosts": {"github.com": {"provider": "github"}},
            "plugins": plugin_rules or {},
        }
    )


def test_resolver_selects_platform_asset_and_excludes_debug_files() -> None:
    release = {
        "assets": [
            {
                "name": "plugin-source.zip",
                "browser_download_url": "https://downloads.example/source.zip",
            },
            {
                "name": "plugin-windows-arm64.zip",
                "browser_download_url": "https://downloads.example/arm64.zip",
            },
            {
                "name": "plugin-windows-x64.zip",
                "browser_download_url": "https://downloads.example/x64.zip",
                "digest": "sha256:" + "a" * 64,
            },
            {
                "name": "plugin-windows-x64.pdb",
                "browser_download_url": "https://downloads.example/debug.pdb",
            },
        ]
    }
    resolver = DownloadResolver(
        system="Windows",
        architecture="AMD64",
        json_fetcher=lambda url: release,
    )
    plugin = Plugin("42", "Example", "https://obsproject.com/forum/resources/example.42/")

    candidates = resolver.resolve(
        plugin,
        PluginDetails(source_url="https://github.com/example/plugin"),
        _rules(),
    )

    assert len(candidates) == 1
    assert candidates[0].name == "plugin-windows-x64.zip"
    assert candidates[0].sha256 == "a" * 64


def test_exclude_patterns_do_not_drop_plugins_with_source_in_their_name() -> None:
    release = {
        "assets": [
            {
                "name": "svg-source-1.1.0-x86_64-linux-gnu.deb",
                "browser_download_url": "https://downloads.example/svg-source.deb",
            },
            {
                "name": "svg-source-1.1.0-source.tar.xz",
                "browser_download_url": "https://downloads.example/source.tar.xz",
            },
        ]
    }
    resolver = DownloadResolver(
        system="Linux",
        architecture="x86_64",
        json_fetcher=lambda url: release,
    )

    candidates = resolver.resolve(
        Plugin("2174", "SVG Source", "https://obsproject.com/forum/resources/svg-source.2174/"),
        PluginDetails(source_url="https://github.com/example/svg-source"),
        DownloadRules.builtin(),
    )

    assert [candidate.name for candidate in candidates] == ["svg-source-1.1.0-x86_64-linux-gnu.deb"]


def test_linux_default_rules_prioritize_rpm_and_keep_appimage_downloadable() -> None:
    release = {
        "assets": [
            {
                "name": "plugin-linux-x64.rpm",
                "browser_download_url": "https://downloads.example/plugin.rpm",
            },
            {
                "name": "plugin-linux-x64.AppImage",
                "browser_download_url": "https://downloads.example/plugin.AppImage",
            },
        ]
    }
    resolver = DownloadResolver(
        system="Linux",
        architecture="x86_64",
        json_fetcher=lambda url: release,
    )

    candidates = resolver.resolve(
        Plugin("42", "Example Plugin", "https://obsproject.com/resource/42"),
        PluginDetails(source_url="https://github.com/example/plugin"),
        DownloadRules.builtin(),
    )

    assert [candidate.name for candidate in candidates] == ["plugin-linux-x64.rpm"]

    appimage_only = DownloadResolver(
        system="Linux",
        architecture="x86_64",
        json_fetcher=lambda url: {
            "assets": [
                {
                    "name": "plugin-linux-x64.AppImage",
                    "browser_download_url": "https://downloads.example/plugin.AppImage",
                }
            ]
        },
    ).resolve(
        Plugin("42", "Example", "https://obsproject.com/resource/42"),
        PluginDetails(source_url="https://github.com/example/plugin"),
        DownloadRules.builtin(),
    )
    assert [candidate.name for candidate in appimage_only] == ["plugin-linux-x64.AppImage"]


def test_installable_candidates_skip_native_installer_formats_only() -> None:
    candidates = [
        DownloadCandidate("plugin-windows-x64.zip", "https://example.test/a.zip", "release"),
        DownloadCandidate("plugin-installer.exe", "https://example.test/a.exe", "release"),
        DownloadCandidate("plugin-macos.dmg", "https://example.test/a.dmg", "release"),
        DownloadCandidate("plugin-macos.pkg", "https://example.test/a.pkg", "release"),
        DownloadCandidate("plugin-custom.bin", "https://example.test/a.bin", "release"),
    ]

    assert [candidate.name for candidate in installable_candidates(candidates)] == [
        "plugin-windows-x64.zip",
        "plugin-custom.bin",
    ]


def test_installable_resolution_prefers_archive_over_native_installer() -> None:
    release = {
        "assets": [
            {
                "name": "plugin-windows-setup.exe",
                "browser_download_url": "https://downloads.example/plugin.exe",
            },
            {
                "name": "plugin-windows-portable.zip",
                "browser_download_url": "https://downloads.example/plugin.zip",
            },
        ]
    }
    resolver = DownloadResolver(
        system="Windows",
        architecture="x86_64",
        json_fetcher=lambda url: release,
        installable_only=True,
    )

    candidates = resolver.resolve(
        Plugin("42", "Example", "https://obsproject.com/resource/42"),
        PluginDetails(source_url="https://github.com/example/plugin"),
        DownloadRules.builtin(),
    )

    assert [candidate.name for candidate in candidates] == ["plugin-windows-portable.zip"]


def test_resolver_rejects_incompatible_target_and_architecture_metadata() -> None:
    plugin = Plugin("42", "Flatpak Only Plugin", "https://obsproject.com/resource/42")
    rules = _rules(
        {
            "42": {
                "compatibility": {
                    "architectures": ["aarch64"],
                    "targets": ["flatpak"],
                }
            }
        }
    )
    resolver = DownloadResolver(
        system="Linux",
        architecture="x86_64",
        json_fetcher=lambda url: {
            "assets": [
                {
                    "name": "plugin-linux-x86_64.zip",
                    "browser_download_url": "https://downloads.example/plugin.zip",
                }
            ]
        },
    )

    with pytest.raises(DownloadResolutionError, match="only targets Flatpak"):
        resolver.resolve(plugin, PluginDetails(), rules)


def test_resolver_selects_flatpak_release_asset_only_for_flatpak_target() -> None:
    release = {
        "assets": [
            {
                "name": "example-linux-x86_64.zip",
                "browser_download_url": "https://downloads.example/native.zip",
            },
            {
                "name": "example-linux-flatpak-x86_64.zip",
                "browser_download_url": "https://downloads.example/flatpak.zip",
            },
        ]
    }
    rules = _rules(
        {
            "42": {
                "asset_patterns": {"linux": ["*.zip"]},
                "compatibility": {"targets": ["native", "flatpak"]},
            }
        }
    )
    plugin = Plugin("42", "Example", "https://obsproject.com/resource/42")
    details = PluginDetails(source_url="https://github.com/example/plugin")

    native_candidates = DownloadResolver(
        system="Linux",
        architecture="x86_64",
        json_fetcher=lambda url: release,
        installable_only=True,
    ).resolve(plugin, details, rules)
    flatpak_candidates = DownloadResolver(
        system="Linux",
        architecture="x86_64",
        json_fetcher=lambda url: release,
        target="flatpak",
        installable_only=True,
    ).resolve(plugin, details, rules)

    assert [candidate.name for candidate in native_candidates] == ["example-linux-x86_64.zip"]
    assert [candidate.name for candidate in flatpak_candidates] == [
        "example-linux-flatpak-x86_64.zip"
    ]


def test_legacy_upstream_rules_keep_new_linux_package_fallbacks() -> None:
    resolver = DownloadResolver(system="Linux", architecture="x86_64")
    rules = DownloadRules.from_mapping(
        {
            "url-match": {"linux_zip": {"has": "**linux*.zip", "os": "linux", "return": True}},
            "pages": {"github.com": {"url-match": {}}},
        }
    )
    release = {
        "assets": [
            {
                "name": "plugin-x86_64-linux-gnu-dbgsym.ddeb",
                "browser_download_url": "https://downloads.example/debug.ddeb",
            },
            {
                "name": "plugin-x86_64-linux-gnu.deb",
                "browser_download_url": "https://downloads.example/plugin.deb",
            },
        ]
    }
    resolver.json_fetcher = lambda url: release

    candidates = resolver.resolve(
        Plugin("42", "Linux Plugin", "https://obsproject.com/resource/42"),
        PluginDetails(source_url="https://github.com/example/plugin"),
        rules,
    )

    assert [candidate.name for candidate in candidates] == ["plugin-x86_64-linux-gnu.deb"]


def test_plugin_override_can_select_a_custom_release_artifact() -> None:
    release = {
        "assets": [
            {
                "name": "obs-plugin-custom-installer.bin",
                "browser_download_url": "https://downloads.example/custom.bin",
            }
        ]
    }
    resolver = DownloadResolver(
        system="Linux",
        architecture="x86_64",
        json_fetcher=lambda url: release,
    )
    rules = _rules(
        {
            "42": {
                "asset_patterns": {"linux": ["*custom-installer.bin"]},
            }
        }
    )

    candidates = resolver.resolve(
        Plugin("42", "Custom Plugin", "https://obsproject.com/resource/42"),
        PluginDetails(source_url="https://github.com/example/custom"),
        rules,
    )

    assert [candidate.name for candidate in candidates] == ["obs-plugin-custom-installer.bin"]


def test_plugin_override_can_supply_direct_download_urls() -> None:
    resolver = DownloadResolver(system="Linux", architecture="x86_64")
    rules = _rules(
        {
            "42": {
                "direct_download_urls": [
                    "https://downloads.example/plugins/{plugin_id}/plugin-linux.zip"
                ]
            }
        }
    )

    candidates = resolver.resolve(
        Plugin("42", "Direct Plugin", "https://obsproject.com/resource/42"),
        PluginDetails(),
        rules,
    )

    assert candidates[0].url == "https://downloads.example/plugins/42/plugin-linux.zip"
    assert candidates[0].source == "plugin-specific rule"


def test_direct_download_rule_can_include_an_optional_checksum() -> None:
    checksum = "a" * 64
    resolver = DownloadResolver(system="Linux", architecture="x86_64")
    rules = _rules(
        {
            "42": {
                "direct_download_urls": [
                    {
                        "url": "https://downloads.example/plugins/{plugin_id}/plugin.zip",
                        "sha256": checksum,
                    },
                    "https://downloads.example/plugins/{plugin_id}/fallback.zip",
                ]
            }
        }
    )

    candidates = resolver.resolve(
        Plugin("42", "Direct Plugin", "https://obsproject.com/resource/42"),
        PluginDetails(),
        rules,
    )

    assert candidates[0].url == "https://downloads.example/plugins/42/plugin.zip"
    assert candidates[0].sha256 == checksum
    assert candidates[1].sha256 is None


def test_resolver_respects_platforms_listed_on_forum_page() -> None:
    resolver = DownloadResolver(system="Linux", architecture="x86_64")

    with pytest.raises(DownloadResolutionError, match="does not list support for linux"):
        resolver.resolve(
            Plugin("42", "Windows Plugin", "https://obsproject.com/resource/42"),
            PluginDetails(supported_platforms=("Windows",)),
            _rules(),
        )

    assert DownloadResolver(system="Linux", architecture="x86_64").resolve(
        Plugin("43", "Universal Plugin", "https://obsproject.com/resource/43"),
        PluginDetails(supported_platforms=("All platforms",)),
        _rules({"43": {"direct_download_urls": ["https://downloads.example/universal.zip"]}}),
    )


def test_resolver_uses_repository_binary_files_only_when_rule_allows_it() -> None:
    def json_fetcher(url: str) -> dict | None:
        if url.endswith("/releases/latest"):
            return None
        if url.endswith("/repos/example/plugin"):
            return {"default_branch": "main"}
        if "/git/trees/" in url:
            return {
                "tree": [
                    {"type": "blob", "path": "build/plugin.so"},
                    {"type": "blob", "path": "src/plugin.cpp"},
                ]
            }
        raise AssertionError(f"Unexpected API URL: {url}")

    resolver = DownloadResolver(
        system="Linux",
        architecture="x86_64",
        json_fetcher=json_fetcher,
    )
    rules = DownloadRules.from_mapping(
        {
            "schema_version": 1,
            "defaults": {
                "allow_repository_files": True,
                "repository_file_patterns": {"linux": ["*.so"]},
            },
        }
    )

    candidates = resolver.resolve(
        Plugin("42", "Plugin", "https://obsproject.com/resource/42"),
        PluginDetails(source_url="https://github.com/example/plugin"),
        rules,
    )

    assert [candidate.name for candidate in candidates] == ["build/plugin.so"]
    assert candidates[0].url.endswith("/main/build/plugin.so")


def test_resolver_rejects_truncated_github_repository_tree() -> None:
    def json_fetcher(url: str) -> dict | None:
        if url.endswith("/releases/latest"):
            return None
        if url.endswith("/repos/example/plugin"):
            return {"default_branch": "main"}
        if "/git/trees/" in url:
            return {
                "truncated": True,
                "tree": [{"type": "blob", "path": "release/plugin.so"}],
            }
        raise AssertionError(f"Unexpected API URL: {url}")

    resolver = DownloadResolver(
        system="Linux",
        architecture="x86_64",
        json_fetcher=json_fetcher,
    )
    rules = DownloadRules.from_mapping(
        {
            "schema_version": 1,
            "defaults": {
                "allow_repository_files": True,
                "repository_file_patterns": {"linux": ["*.so"]},
            },
        }
    )

    with pytest.raises(DownloadResolutionError, match="tree.*truncated"):
        resolver.resolve(
            Plugin("42", "Plugin", "https://obsproject.com/resource/42"),
            PluginDetails(source_url="https://github.com/example/plugin"),
            rules,
        )


class FakeResponse(BytesIO):
    def __init__(self, payload: bytes, content_type: str, url: str, filename: str | None = None):
        super().__init__(payload)
        self.headers = Message()
        self.headers["Content-Type"] = content_type
        self.headers["Content-Length"] = str(len(payload))
        if filename:
            self.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        self.url = url

    def geturl(self) -> str:
        return self.url

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def test_download_streams_to_safe_filename_and_returns_hash(tmp_path: Path) -> None:
    payload = b"plugin archive bytes"
    response = FakeResponse(
        payload,
        "application/zip",
        "https://cdn.example/plugin.zip",
        "../../escape.zip",
    )
    downloader = ArtifactDownloader(opener=lambda request, timeout: response)

    result = downloader.download(
        DownloadCandidate(
            name="download",
            url="https://downloads.example/resource/download",
            source="test",
            sha256=hashlib.sha256(payload).hexdigest(),
        ),
        tmp_path,
    )

    assert result.path == tmp_path / "escape.zip"
    assert result.path.read_bytes() == payload
    assert result.sha256 == hashlib.sha256(payload).hexdigest()


def test_download_without_published_checksum_is_allowed(tmp_path: Path) -> None:
    payload = b"plugin archive without a published checksum"
    response = FakeResponse(
        payload,
        "application/zip",
        "https://cdn.example/plugin.zip",
    )
    downloader = ArtifactDownloader(opener=lambda request, timeout: response)

    result = downloader.download(
        DownloadCandidate(
            name="plugin.zip",
            url="https://downloads.example/plugin.zip",
            source="test",
        ),
        tmp_path,
    )

    assert result.path.read_bytes() == payload
    assert result.sha256 == hashlib.sha256(payload).hexdigest()


def test_download_rejects_html_response_and_cleans_partial_files(tmp_path: Path) -> None:
    response = FakeResponse(b"<html>not a plugin</html>", "text/html", "https://cdn.example/page")
    downloader = ArtifactDownloader(opener=lambda request, timeout: response)

    with pytest.raises(ArtifactDownloadError, match="not a downloadable artifact"):
        downloader.download(
            DownloadCandidate("plugin.zip", "https://downloads.example/page", "test"),
            tmp_path,
        )

    assert list(tmp_path.iterdir()) == []


def test_download_rejects_checksum_mismatch(tmp_path: Path) -> None:
    response = FakeResponse(b"wrong bytes", "application/octet-stream", "https://cdn.example/file")
    downloader = ArtifactDownloader(opener=lambda request, timeout: response)

    with pytest.raises(ArtifactDownloadError, match="SHA-256 mismatch"):
        downloader.download(
            DownloadCandidate(
                "plugin.zip",
                "https://downloads.example/plugin.zip",
                "test",
                sha256="0" * 64,
            ),
            tmp_path,
        )

    assert list(tmp_path.iterdir()) == []


def test_download_rejects_size_mismatch(tmp_path: Path) -> None:
    response = FakeResponse(b"short", "application/octet-stream", "https://cdn.example/file")
    downloader = ArtifactDownloader(opener=lambda request, timeout: response)

    with pytest.raises(ArtifactDownloadError, match="Size mismatch"):
        downloader.download(
            DownloadCandidate(
                "plugin.zip",
                "https://downloads.example/plugin.zip",
                "test",
                size=100,
            ),
            tmp_path,
        )

    assert list(tmp_path.iterdir()) == []
