import json
from pathlib import Path

import pytest

from obs_plugin_manager.errors import DownloadRulesError
from obs_plugin_manager.rules import (
    DEFAULT_RULES_URL,
    DownloadRules,
    DownloadRulesRepository,
)
from obs_plugin_manager.storage import CatalogStore


def test_versioned_rules_merge_defaults_host_and_plugin_override() -> None:
    rules = DownloadRules.from_mapping(
        {
            "schema_version": 1,
            "defaults": {"asset_patterns": {"windows": ["*.zip"]}},
            "hosts": {"github.com": {"provider": "github"}},
            "plugins": {"2099": {"asset_patterns": {"windows": ["*custom*.zip"]}}},
        }
    )

    effective = rules.for_plugin("2099", "https://github.com/example/plugin")

    assert effective["provider"] == "github"
    assert effective["asset_patterns"]["windows"] == ["*custom*.zip"]
    assert effective["asset_patterns"]["linux"]


def test_compatibility_metadata_merges_and_validates_flatpak_fields() -> None:
    rules = DownloadRules.from_mapping(
        {
            "schema_version": 1,
            "defaults": {
                "compatibility": {
                    "targets": ["native", "flatpak"],
                    "minimum_obs_version": "33.0",
                }
            },
            "plugins": {
                "42": {
                    "compatibility": {
                        "architectures": ["x86_64"],
                        "maximum_obs_version": "33.0.3",
                        "flatpak_extension_id": "com.obsproject.Studio.Plugin.Example",
                        "flatpak_branch": "stable",
                    }
                }
            },
        }
    )

    compatibility = rules.for_plugin("42", "https://github.com/example/plugin")["compatibility"]

    assert compatibility == {
        "targets": ["native", "flatpak"],
        "minimum_obs_version": "33.0",
        "architectures": ["x86_64"],
        "maximum_obs_version": "33.0.3",
        "flatpak_extension_id": "com.obsproject.Studio.Plugin.Example",
        "flatpak_branch": "stable",
    }


def test_legacy_upstream_rules_are_still_supported() -> None:
    rules = DownloadRules.from_mapping(
        {
            "url-match": {
                "1": {"has": "**linux*.zip", "os": "linux", "return": True},
                "2": {"has": "**.zip", "os": "windows", "return": True},
            },
            "pages": {"github.com": {"url-match": {}}},
        }
    )

    effective = rules.for_plugin("42", "https://github.com/example/plugin")

    assert effective["legacy_schema"] is True
    assert effective["provider"] == "github"
    assert "**linux*.zip" in effective["asset_patterns"]["linux"]
    assert "*linux*.deb" in effective["asset_patterns"]["linux"]
    assert "**.zip" in effective["asset_patterns"]["windows"]
    assert "*windows*{arch}*.zip" in effective["asset_patterns"]["windows"]


def test_legacy_host_rules_override_global_patterns_without_losing_fallbacks() -> None:
    rules = DownloadRules.from_mapping(
        {
            "url-match": {"linux_zip": {"has": "**linux*.zip", "os": "linux", "return": True}},
            "pages": {
                "github.com": {
                    "url-match": {
                        "linux_deb": {
                            "has": "**ubuntu*.deb",
                            "os": "linux",
                            "return": True,
                        }
                    }
                }
            },
        }
    )

    patterns = rules.for_plugin("42", "https://github.com/example/plugin")["asset_patterns"][
        "linux"
    ]

    assert "**linux*.zip" in patterns
    assert "**ubuntu*.deb" in patterns
    assert "*linux*.deb" in patterns


def test_local_rules_source_can_be_configured_and_loaded(tmp_path: Path) -> None:
    rules_path = tmp_path / "rules.json"
    rules_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "hosts": {"downloads.example": {"provider": "direct"}},
            }
        ),
        encoding="utf-8",
    )
    repository = DownloadRulesRepository(CatalogStore(tmp_path / "config.json"))
    repository.set_source(str(rules_path))

    effective = repository.load().for_plugin(
        "42",
        "https://downloads.example/plugin.zip",
    )

    assert repository.source == str(rules_path)
    assert effective["provider"] == "direct"


def test_remote_rules_are_cached_and_force_refresh_bypasses_cache(tmp_path: Path) -> None:
    raw_rules = json.dumps({"schema_version": 1}).encode()
    calls: list[str] = []

    def fetcher(url: str, timeout: float) -> bytes:
        calls.append(url)
        return raw_rules

    repository = DownloadRulesRepository(
        CatalogStore(tmp_path / "config.json"),
        fetcher=fetcher,
        clock=lambda: 100,
    )
    repository.set_source("https://rules.example/rules.json")

    repository.load()
    repository.load()
    repository.load(force_refresh=True)

    assert calls == ["https://rules.example/rules.json"] * 2


def test_default_rules_source_is_upstream(tmp_path: Path) -> None:
    repository = DownloadRulesRepository(CatalogStore(tmp_path / "config.json"))

    assert repository.source == DEFAULT_RULES_URL
    assert DEFAULT_RULES_URL.endswith("/raw/branch/main/data/obs-plugin-platforms.json")


def test_local_json_rule_file_is_valid() -> None:
    document = json.loads(
        (Path(__file__).parents[1] / "data" / "obs-plugin-platforms.json").read_text(
            encoding="utf-8"
        )
    )

    rules = DownloadRules.from_mapping(document)

    assert rules.for_plugin("42", "https://github.com/example/plugin")["provider"] == "github"
    linux_patterns = rules.for_plugin("42", "https://github.com/example/plugin")["asset_patterns"][
        "linux"
    ]
    assert "*.rpm" in linux_patterns
    assert not any("appimage" in pattern.casefold() for pattern in linux_patterns)


def test_insecure_remote_rules_source_is_rejected(tmp_path: Path) -> None:
    repository = DownloadRulesRepository(CatalogStore(tmp_path / "config.json"))

    with pytest.raises(DownloadRulesError, match="HTTPS"):
        repository.set_source("http://example.org/rules.json")


def test_invalid_rule_types_and_urls_are_rejected() -> None:
    with pytest.raises(DownloadRulesError, match="provider"):
        DownloadRules.from_mapping({"schema_version": 1, "defaults": {"provider": ["github"]}})

    with pytest.raises(DownloadRulesError, match="HTTPS URLs"):
        DownloadRules.from_mapping(
            {
                "schema_version": 1,
                "plugins": {"42": {"direct_download_urls": ["http://example.org/plugin.zip"]}},
            }
        )

    with pytest.raises(DownloadRulesError, match="SHA-256"):
        DownloadRules.from_mapping(
            {
                "schema_version": 1,
                "plugins": {
                    "42": {
                        "direct_download_urls": [
                            {
                                "url": "https://downloads.example/plugin.zip",
                                "sha256": "not-a-digest",
                            }
                        ]
                    }
                },
            }
        )

    with pytest.raises(DownloadRulesError, match="compatibility.targets"):
        DownloadRules.from_mapping(
            {
                "schema_version": 1,
                "plugins": {"42": {"compatibility": {"targets": ["flatpack"]}}},
            }
        )

    with pytest.raises(DownloadRulesError, match="Flatpak extension ID"):
        DownloadRules.from_mapping(
            {
                "schema_version": 1,
                "plugins": {
                    "42": {
                        "compatibility": {
                            "flatpak_extension_id": "org.example.NotAnOBSPlugin",
                        }
                    }
                },
            }
        )
