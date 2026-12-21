"""Download-source rules and loading of local or upstream rule documents."""

from __future__ import annotations

import json
import platform
import re
from collections.abc import Callable, Mapping
from copy import deepcopy
from pathlib import Path
from time import time
from typing import Any
from urllib.error import URLError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, url2pathname, urlopen

from obs_plugin_manager.errors import DownloadRulesError
from obs_plugin_manager.storage import CatalogStore

DEFAULT_RULES_URL = "https://codeberg.org/marvin1099/OBS-Plugin-Manager/raw/branch/main/data/obs-plugin-platforms.json"
RULE_CACHE_TTL = 24 * 60 * 60
MAX_RULES_BYTES = 1_000_000
_FLATPAK_EXTENSION_ID = re.compile(r"^com\.obsproject\.Studio\.Plugin\.[A-Za-z0-9][A-Za-z0-9.-]*$")
_COMPATIBILITY_ARCHITECTURES = {
    "x86_64",
    "amd64",
    "x64",
    "aarch64",
    "arm64",
    "i386",
    "i686",
    "x86",
}

BUILTIN_DEFAULTS: dict[str, Any] = {
    "provider": "auto",
    "asset_patterns": {
        "windows": [
            "*windows*{arch}*.zip",
            "*windows*{arch_raw}*.zip",
            "*win*{arch}*.zip",
            "*win*{arch_raw}*.zip",
            "*windows*.zip",
            "*win64*.zip",
            "*.msi",
            "*.exe",
            "*.zip",
        ],
        "macos": [
            "*macos*universal*.pkg",
            "*macos*{arch}*.zip",
            "*macos*{arch_raw}*.zip",
            "*macos*.pkg",
            "*macos*.zip",
            "*darwin*.zip",
            "*.dmg",
            "*.pkg",
            "*.zip",
        ],
        "linux": [
            "*linux*{arch}*.zip",
            "*{arch_raw}*linux*.zip",
            "*linux*{arch_raw}*.zip",
            "*linux*{arch}*.tar.gz",
            "*linux*.tar.gz",
            "*linux*.tar.xz",
            "*linux*.deb",
            "*linux*{arch}*.rpm",
            "*linux*{arch_raw}*.rpm",
            "*{arch_raw}*.rpm",
            "*{arch}*.rpm",
            "*linux*.rpm",
            "*.rpm",
            "*.zip",
            "*.tar.gz",
            "*.tar.xz",
            "*.appimage",
            "*.flatpak",
            "*.flatpakref",
        ],
    },
    "exclude_patterns": [
        "*source*.zip",
        "*source*.tar",
        "*source*.tar.*",
        "*-src.*",
        "*.src.rpm",
        "*.nosrc.rpm",
        "*-src.rpm",
        "*.source.rpm",
        "*-source.rpm",
        "*debug*",
        "*dbgsym*",
        "*.pdb",
        "*.ddeb",
        "*.sig",
        "*.asc",
        "*.sha256",
        "*.sha512",
    ],
    "repository_file_patterns": {
        "windows": ["*.dll"],
        "macos": ["*.dylib"],
        "linux": ["*.so"],
    },
    "allow_repository_files": False,
}

BytesFetcher = Callable[[str, float], bytes]


def _deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    result = deepcopy(dict(base))
    for key, value in override.items():
        existing = result.get(key)
        if isinstance(existing, Mapping) and isinstance(value, Mapping):
            result[key] = _deep_merge(existing, value)
        else:
            result[key] = deepcopy(value)
    return result


def _mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise DownloadRulesError(f"'{label}' must be a JSON object.")
    return dict(value)


def _validate_https_url(value: str, label: str) -> None:
    try:
        parsed = urlsplit(value)
    except ValueError as exc:
        raise DownloadRulesError(f"'{label}' is not a valid URL.") from exc
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise DownloadRulesError(f"'{label}' entries must be HTTPS URLs.")


def _validate_sha256(value: Any, label: str) -> None:
    if not isinstance(value, str) or len(value) != 64:
        raise DownloadRulesError(f"'{label}' must be a 64-character SHA-256 hex digest.")
    if any(character not in "0123456789abcdefABCDEF" for character in value):
        raise DownloadRulesError(f"'{label}' must be a 64-character SHA-256 hex digest.")


def _validate_direct_url_entry(value: Any, label: str) -> None:
    if isinstance(value, str):
        _validate_https_url(value, label)
        return
    if not isinstance(value, Mapping) or not isinstance(value.get("url"), str):
        raise DownloadRulesError(
            f"'{label}' entries must be HTTPS URL strings or objects with a 'url' field."
        )
    if set(value) - {"url", "sha256"}:
        raise DownloadRulesError(f"'{label}' entries may only contain 'url' and 'sha256'.")
    _validate_https_url(value["url"], label)
    if "sha256" in value:
        _validate_sha256(value["sha256"], f"{label}.sha256")


def _validate_rule_set(rules: Mapping[str, Any], label: str) -> None:
    provider = rules.get("provider")
    if provider is not None and (
        not isinstance(provider, str)
        or provider not in {"auto", "github", "direct", "direct-download"}
    ):
        raise DownloadRulesError(
            f"'{label}.provider' must be auto, github, direct, or direct-download."
        )

    for key in ("source_url", "download_url", "api_base", "raw_base"):
        value = rules.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            raise DownloadRulesError(f"'{label}.{key}' must be a string.")
        _validate_https_url(value, f"{label}.{key}")

    if "download_sha256" in rules:
        _validate_sha256(rules["download_sha256"], f"{label}.download_sha256")

    for key in ("asset_patterns", "repository_file_patterns"):
        value = rules.get(key)
        if value is None:
            continue
        if isinstance(value, Mapping):
            valid = all(
                isinstance(patterns, list) and all(isinstance(pattern, str) for pattern in patterns)
                for patterns in value.values()
            )
        else:
            valid = isinstance(value, list) and all(isinstance(pattern, str) for pattern in value)
        if not valid:
            raise DownloadRulesError(
                f"'{label}.{key}' must be a list of strings or an object of string lists."
            )

    excludes = rules.get("exclude_patterns")
    if excludes is not None and (
        not isinstance(excludes, list) or not all(isinstance(value, str) for value in excludes)
    ):
        raise DownloadRulesError(f"'{label}.exclude_patterns' must be a list of strings.")

    direct_urls = rules.get("direct_download_urls")
    if direct_urls is not None:
        if isinstance(direct_urls, str):
            valid = True
        elif isinstance(direct_urls, Mapping):
            valid = all(
                isinstance(urls, str)
                or (
                    isinstance(urls, list)
                    and all(
                        isinstance(url, str)
                        or (
                            isinstance(url, Mapping)
                            and isinstance(url.get("url"), str)
                            and set(url) <= {"url", "sha256"}
                        )
                        for url in urls
                    )
                )
                for urls in direct_urls.values()
            )
        else:
            valid = isinstance(direct_urls, list) and all(
                isinstance(url, str)
                or (
                    isinstance(url, Mapping)
                    and isinstance(url.get("url"), str)
                    and set(url) <= {"url", "sha256"}
                )
                for url in direct_urls
            )
        if not valid:
            raise DownloadRulesError(
                f"'{label}.direct_download_urls' must contain URL strings or objects with "
                "'url' and optional 'sha256' fields."
            )
        values = (
            [direct_urls]
            if isinstance(direct_urls, str)
            else [
                url
                for urls in direct_urls.values()
                for url in ([urls] if isinstance(urls, str) else urls)
            ]
            if isinstance(direct_urls, Mapping)
            else direct_urls
        )
        for value in values:
            _validate_direct_url_entry(value, f"{label}.direct_download_urls")

    for key in ("allow_repository_files", "ignore_supported_platforms"):
        value = rules.get(key)
        if value is not None and not isinstance(value, bool):
            raise DownloadRulesError(f"'{label}.{key}' must be a boolean.")

    compatibility = rules.get("compatibility")
    if compatibility is not None:
        _validate_compatibility(compatibility, f"{label}.compatibility")


def _validate_compatibility(value: Any, label: str) -> None:
    if not isinstance(value, Mapping):
        raise DownloadRulesError(f"'{label}' must be a JSON object.")
    allowed = {
        "minimum_obs_version",
        "maximum_obs_version",
        "architectures",
        "targets",
        "flatpak_extension_id",
        "flatpak_branch",
    }
    unknown = set(value) - allowed
    if unknown:
        raise DownloadRulesError(
            f"'{label}' contains unsupported field(s): {', '.join(sorted(map(str, unknown)))}."
        )

    for key in ("minimum_obs_version", "maximum_obs_version"):
        version = value.get(key)
        if version is not None and (not isinstance(version, str) or not version.strip()):
            raise DownloadRulesError(f"'{label}.{key}' must be a non-empty version string.")

    architectures = value.get("architectures")
    if architectures is not None and (
        not isinstance(architectures, list)
        or not architectures
        or not all(
            isinstance(architecture, str)
            and architecture.casefold() in _COMPATIBILITY_ARCHITECTURES
            for architecture in architectures
        )
    ):
        raise DownloadRulesError(
            f"'{label}.architectures' must be a non-empty list of supported architecture names."
        )

    targets = value.get("targets")
    if targets is not None and (
        not isinstance(targets, list)
        or not targets
        or not all(
            isinstance(target, str) and target in {"native", "flatpak"} for target in targets
        )
    ):
        raise DownloadRulesError(
            f"'{label}.targets' must be a non-empty list containing only native and/or flatpak."
        )

    extension_id = value.get("flatpak_extension_id")
    if extension_id is not None and (
        not isinstance(extension_id, str) or not _FLATPAK_EXTENSION_ID.fullmatch(extension_id)
    ):
        raise DownloadRulesError(
            f"'{label}.flatpak_extension_id' must be a valid OBS Flatpak extension ID."
        )

    branch = value.get("flatpak_branch")
    if branch is not None and branch not in {"stable", "test"}:
        raise DownloadRulesError(
            f"'{label}.flatpak_branch' must be stable or test, as supported by OBS Flatpak."
        )
    if branch is not None and extension_id is None:
        raise DownloadRulesError(
            f"'{label}.flatpak_branch' requires a flatpak_extension_id in the same object."
        )


def current_platform_name(system: str | None = None) -> str:
    """Normalize the host OS to a stable key used by platform rules."""
    name = (system or platform.system()).casefold()
    if name.startswith("win"):
        return "windows"
    if name in {"darwin", "mac", "macos"}:
        return "macos"
    if name == "linux":
        return "linux"
    raise DownloadRulesError(f"Automatic downloads are not configured for OS '{system or name}'.")


class DownloadRules:
    """Validated rules with defaults, host overrides, and per-plugin exceptions."""

    def __init__(
        self,
        defaults: Mapping[str, Any] | None = None,
        hosts: Mapping[str, Mapping[str, Any]] | None = None,
        plugins: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self.defaults = _deep_merge(BUILTIN_DEFAULTS, defaults or {})
        self.hosts = {str(key).casefold(): dict(value) for key, value in (hosts or {}).items()}
        self.plugins = {str(key): dict(value) for key, value in (plugins or {}).items()}

    @classmethod
    def from_mapping(cls, document: Mapping[str, Any]) -> DownloadRules:
        """Parse the versioned schema or the existing upstream legacy schema."""
        if "schema_version" not in document and "url-match" in document:
            return cls._from_legacy(document)

        version = document.get("schema_version")
        if not isinstance(version, int) or isinstance(version, bool) or version != 1:
            raise DownloadRulesError(f"Unsupported download rules schema version: {version!r}.")
        defaults = _mapping(document.get("defaults", {}), "defaults")
        raw_hosts = _mapping(document.get("hosts", {}), "hosts")
        raw_plugins = _mapping(document.get("plugins", {}), "plugins")
        hosts = {str(host): _mapping(value, f"hosts.{host}") for host, value in raw_hosts.items()}
        plugins = {
            str(plugin_id): _mapping(value, f"plugins.{plugin_id}")
            for plugin_id, value in raw_plugins.items()
        }
        for host in hosts:
            normalized_host = host[2:] if host.startswith("*.") else host
            if (
                "*" in normalized_host
                or not normalized_host
                or not all(
                    label
                    and len(label) <= 63
                    and label[0].isalnum()
                    and label[-1].isalnum()
                    and all(character.isalnum() or character == "-" for character in label)
                    for label in normalized_host.split(".")
                )
            ):
                raise DownloadRulesError(f"Invalid host rule pattern: {host!r}.")
        _validate_rule_set(defaults, "defaults")
        for host, host_rules in hosts.items():
            _validate_rule_set(host_rules, f"hosts.{host}")
        for plugin_id, plugin_rules in plugins.items():
            _validate_rule_set(plugin_rules, f"plugins.{plugin_id}")
        return cls(defaults=defaults, hosts=hosts, plugins=plugins)

    @classmethod
    def _from_legacy(cls, document: Mapping[str, Any]) -> DownloadRules:
        raw_rules = document.get("url-match")
        if not isinstance(raw_rules, Mapping):
            raise DownloadRulesError("Legacy 'url-match' must be a JSON object.")

        asset_patterns = _legacy_asset_patterns(raw_rules)
        hosts: dict[str, dict[str, Any]] = {}
        pages = document.get("pages", {})
        if isinstance(pages, Mapping):
            for host, page_rules in pages.items():
                provider = "github" if "github" in str(host).casefold() else "auto"
                host_config: dict[str, Any] = {"provider": provider}
                if isinstance(page_rules, Mapping):
                    host_url_rules = page_rules.get("url-match")
                    if isinstance(host_url_rules, Mapping):
                        combined_rules = dict(raw_rules)
                        combined_rules.update(host_url_rules)
                        host_patterns = _legacy_asset_patterns(combined_rules)
                        if host_patterns:
                            host_config["asset_patterns"] = _legacy_fallback_patterns(host_patterns)
                hosts[str(host)] = host_config

        defaults: dict[str, Any] = {
            "asset_patterns": _legacy_fallback_patterns(asset_patterns),
            "legacy_schema": True,
        }
        return cls(defaults=defaults, hosts=hosts)

    def for_plugin(self, plugin_id: str, source_url: str | None) -> dict[str, Any]:
        """Merge defaults, matching host rules, and the plugin-specific override."""
        host = (urlsplit(source_url or "").hostname or "").casefold()
        effective = deepcopy(self.defaults)

        matching_hosts = sorted(
            (
                (pattern, rules)
                for pattern, rules in self.hosts.items()
                if _host_matches(host, pattern)
            ),
            key=lambda entry: len(entry[0]),
        )
        for _, host_rules in matching_hosts:
            effective = _deep_merge(effective, host_rules)

        plugin_rules = self.plugins.get(str(plugin_id))
        if plugin_rules is not None:
            effective = _deep_merge(effective, plugin_rules)

        if effective.get("provider", "auto") == "auto":
            effective["provider"] = "github" if host == "github.com" else "direct"
        return effective

    @staticmethod
    def builtin() -> DownloadRules:
        return DownloadRules()


def _host_matches(host: str, pattern: str) -> bool:
    pattern = pattern.casefold()
    if pattern.startswith("*."):
        suffix = pattern[1:]
        return host.endswith(suffix)
    return host == pattern


def _legacy_asset_patterns(raw_rules: Mapping[str, Any]) -> dict[str, list[str]]:
    asset_patterns: dict[str, list[str]] = {}
    for rule in raw_rules.values():
        if not isinstance(rule, Mapping) or rule.get("return") is not True:
            continue
        pattern = rule.get("has")
        target = str(rule.get("os", "")).casefold()
        if not isinstance(pattern, str):
            continue
        platforms: list[str] = []
        if "windows" in target or target == "win":
            platforms.append("windows")
        if "macos" in target or "darwin" in target:
            platforms.append("macos")
        if "linux" in target:
            platforms.append("linux")
        for platform_name in platforms:
            asset_patterns.setdefault(platform_name, []).append(pattern)
    return asset_patterns


def _legacy_fallback_patterns(
    asset_patterns: Mapping[str, list[str]],
) -> dict[str, list[str]]:
    merged: dict[str, list[str]] = {}
    for platform_name, patterns in asset_patterns.items():
        current_defaults = list(BUILTIN_DEFAULTS["asset_patterns"][platform_name])
        generic_start = {"windows": -2, "macos": -3, "linux": -3}[platform_name]
        merged[platform_name] = (
            current_defaults[:generic_start] + list(patterns) + current_defaults[generic_start:]
        )
    return merged


def _fetch_remote(url: str, timeout: float) -> bytes:
    request = Request(url, headers={"User-Agent": "obs-plugin-manager/0.1"})
    with urlopen(request, timeout=timeout) as response:
        final_url = urlsplit(response.geturl())
        if final_url.scheme != "https" or not final_url.hostname:
            raise DownloadRulesError("The rules source redirected to a non-HTTPS URL.")
        content = response.read(MAX_RULES_BYTES + 1)
    if len(content) > MAX_RULES_BYTES:
        raise DownloadRulesError(f"Rules document exceeds {MAX_RULES_BYTES} bytes.")
    return content


class DownloadRulesRepository:
    """Load rule JSON from a local path or URL and cache remote rules for offline use."""

    def __init__(
        self,
        config: CatalogStore,
        fetcher: BytesFetcher | None = None,
        clock: Callable[[], float] = time,
        timeout: float = 15.0,
    ) -> None:
        self.config = config
        self.fetcher = fetcher or _fetch_remote
        self.clock = clock
        self.timeout = timeout
        self.warning: str | None = None

    @property
    def source(self) -> str:
        return str(self.config.get_setting("download_rules_url", DEFAULT_RULES_URL))

    def set_source(self, source: str) -> None:
        source = source.strip()
        if not source:
            raise DownloadRulesError("Rules source cannot be empty.")
        _validate_source(source)
        self.config.set_settings({"download_rules_url": source})

    def load(self, force_refresh: bool = False) -> DownloadRules:
        self.warning = None
        source = self.source
        if not _is_remote_source(source):
            return self._parse(self._read_local(source), source)

        cached = self.config.get_setting("download_rules_cache")
        cached_source = self.config.get_setting("download_rules_cached_url")
        cached_at = self.config.get_setting("download_rules_cached_at", 0)
        has_matching_cache = cached_source == source and isinstance(cached, Mapping)
        if has_matching_cache and not force_refresh:
            try:
                age = int(self.clock()) - int(cached_at)
            except (TypeError, ValueError):
                age = RULE_CACHE_TTL + 1
            if 0 <= age < RULE_CACHE_TTL:
                return self._parse(cached, source)

        try:
            raw = self.fetcher(source, self.timeout)
            if len(raw) > MAX_RULES_BYTES:
                raise DownloadRulesError(f"Rules document exceeds {MAX_RULES_BYTES} bytes.")
            document = self._decode(raw, source)
            parsed = DownloadRules.from_mapping(document)
        except (OSError, URLError, TimeoutError, ValueError, DownloadRulesError) as exc:
            if has_matching_cache:
                self.warning = f"Could not refresh rules; using cached rules: {exc}"
                return self._parse(cached, source)
            if source == DEFAULT_RULES_URL:
                self.warning = f"Could not load upstream rules; using built-in defaults: {exc}"
                return DownloadRules.builtin()
            raise DownloadRulesError(f"Could not load rules from {source}: {exc}") from exc

        self.config.set_settings(
            {
                "download_rules_cache": document,
                "download_rules_cached_url": source,
                "download_rules_cached_at": int(self.clock()),
            }
        )
        return parsed

    def _read_local(self, source: str) -> Mapping[str, Any]:
        _validate_source(source)
        parsed = urlsplit(source)
        if parsed.scheme == "file":
            if parsed.netloc not in {"", "localhost"}:
                raise DownloadRulesError("file:// rules sources must refer to a local file.")
            local_path = Path(url2pathname(unquote(parsed.path)))
        else:
            local_path = Path(source).expanduser()
        try:
            raw = local_path.read_bytes()
        except OSError as exc:
            raise DownloadRulesError(
                f"Could not read local rules file {local_path}: {exc}"
            ) from exc
        if len(raw) > MAX_RULES_BYTES:
            raise DownloadRulesError(f"Rules document exceeds {MAX_RULES_BYTES} bytes.")
        return self._decode(raw, str(local_path))

    @staticmethod
    def _decode(raw: bytes, source: str) -> Mapping[str, Any]:
        try:
            document = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DownloadRulesError(f"Invalid JSON in rules source {source}: {exc}") from exc
        if not isinstance(document, Mapping):
            raise DownloadRulesError(f"Rules source {source} must contain a JSON object.")
        return document

    @staticmethod
    def _parse(document: Mapping[str, Any], source: str) -> DownloadRules:
        try:
            return DownloadRules.from_mapping(document)
        except DownloadRulesError as exc:
            raise DownloadRulesError(f"Invalid rules from {source}: {exc}") from exc


def _validate_source(source: str) -> None:
    if any(ord(character) < 32 or ord(character) == 127 for character in source):
        raise DownloadRulesError("Rules source cannot contain control characters.")
    try:
        parsed = urlsplit(source)
    except ValueError as exc:
        raise DownloadRulesError(f"Invalid rules source: {source}") from exc
    if parsed.scheme == "https":
        if not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise DownloadRulesError(f"Invalid rules URL: {source}")
        return
    if parsed.scheme == "http":
        raise DownloadRulesError("Remote rules must be loaded over HTTPS.")
    if parsed.scheme == "file":
        if not parsed.path:
            raise DownloadRulesError("A file:// rules source must include a path.")
        return
    if "://" in source:
        raise DownloadRulesError(f"Unsupported rules source scheme: {parsed.scheme}")


def _is_remote_source(source: str) -> bool:
    try:
        return urlsplit(source).scheme == "https"
    except ValueError:
        return False
