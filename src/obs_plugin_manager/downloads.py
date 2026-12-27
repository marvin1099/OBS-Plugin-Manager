"""Resolve and safely download plugin release artifacts."""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import json
import os
import platform
import re
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import Request, urlopen

from obs_plugin_manager.errors import ArtifactDownloadError, DownloadResolutionError
from obs_plugin_manager.models import Plugin, PluginDetails
from obs_plugin_manager.rules import (
    DownloadRules,
    DownloadRulesRepository,
    current_platform_name,
)
from obs_plugin_manager.storage import CatalogStore

JsonFetcher = Callable[[str], Any]
Opener = Callable[..., Any]
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True, slots=True)
class DownloadCandidate:
    """A selectable binary or package artifact."""

    name: str
    url: str
    source: str
    size: int | None = None
    sha256: str | None = None
    version: str | None = None


@dataclass(frozen=True, slots=True)
class DownloadedArtifact:
    """A successfully downloaded artifact and its verified local metadata."""

    path: Path
    size: int
    sha256: str
    source_url: str


_NON_ARCHIVE_INSTALLER_SUFFIXES = {
    ".appimage",
    ".dmg",
    ".exe",
    ".flatpak",
    ".flatpakref",
    ".msi",
    ".pkg",
}


def is_installable_candidate(candidate: DownloadCandidate) -> bool:
    """Return false for platform installers that this manager must not execute."""
    return Path(candidate.name).suffix.casefold() not in _NON_ARCHIVE_INSTALLER_SUFFIXES


def installable_candidates(
    candidates: Sequence[DownloadCandidate],
) -> list[DownloadCandidate]:
    """Keep package archives while leaving executable and desktop installers downloadable."""
    return [candidate for candidate in candidates if is_installable_candidate(candidate)]


class PluginDetailsSource(Protocol):
    """Interface for fetching resource-page metadata."""

    def fetch_plugin_details(self, plugin: Plugin) -> PluginDetails: ...


def _fetch_json(url: str, timeout: float = 20.0) -> Any:
    headers = {
        "Accept": "application/vnd.github+json, application/json",
        "User-Agent": "obs-plugin-manager/0.1",
    }
    parsed_url = urlsplit(url)
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token and parsed_url.hostname == "api.github.com":
        headers["Authorization"] = f"Bearer {token}"
    request = Request(url, headers=headers)
    try:
        with urlopen(request, timeout=timeout) as response:
            final_url = urlsplit(response.geturl())
            if (
                final_url.scheme != "https"
                or not final_url.hostname
                or final_url.username is not None
                or final_url.password is not None
            ):
                raise DownloadResolutionError(
                    "The release metadata request redirected to an unsafe URL."
                )
            return json.loads(response.read())
    except HTTPError as exc:
        if exc.code == 404:
            return None
        raise DownloadResolutionError(f"GitHub API returned HTTP {exc.code} for {url}.") from exc
    except (OSError, URLError, TimeoutError, ValueError) as exc:
        raise DownloadResolutionError(f"Could not query release metadata at {url}: {exc}") from exc


def _github_repository(source_url: str) -> tuple[str, str]:
    parsed = urlsplit(source_url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise DownloadResolutionError(f"Invalid source repository URL: {source_url}")
    parts = [unquote(part) for part in parsed.path.split("/") if part]
    if len(parts) < 2:
        raise DownloadResolutionError(f"Could not find owner/repository in {source_url}.")
    owner, repository = parts[0], parts[1]
    if repository.endswith(".git"):
        repository = repository[:-4]
    if (
        not re.fullmatch(r"[A-Za-z0-9_.-]+", owner)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+", repository)
        or owner in {".", ".."}
        or repository in {".", ".."}
    ):
        raise DownloadResolutionError(f"Invalid GitHub owner/repository in {source_url}.")
    return owner, repository


def _patterns_for(
    rules: Mapping[str, Any],
    key: str,
    platform_name: str,
    architecture: str,
    architecture_raw: str,
) -> list[str]:
    raw = rules.get(key, {})
    patterns = raw.get(platform_name, raw.get("all", [])) if isinstance(raw, Mapping) else raw
    if not isinstance(patterns, Sequence) or isinstance(patterns, str):
        return []
    try:
        return [
            pattern.format(arch=architecture, arch_raw=architecture_raw)
            for pattern in patterns
            if isinstance(pattern, str)
        ]
    except (KeyError, ValueError) as exc:
        raise DownloadResolutionError(f"Invalid {key} platform pattern: {exc}") from exc


def _is_excluded(name: str, patterns: Sequence[str]) -> bool:
    folded_name = name.casefold()
    return any(fnmatch.fnmatchcase(folded_name, pattern.casefold()) for pattern in patterns)


def _select_best_match(
    candidates: Sequence[DownloadCandidate],
    patterns: Sequence[str],
    exclude_patterns: Sequence[str],
) -> list[DownloadCandidate]:
    eligible = [
        candidate for candidate in candidates if not _is_excluded(candidate.name, exclude_patterns)
    ]
    for pattern in patterns:
        matches = [
            candidate
            for candidate in eligible
            if fnmatch.fnmatchcase(candidate.name.casefold(), pattern.casefold())
        ]
        if matches:
            return matches
    return []


class DownloadResolver:
    """Find platform-compatible release assets for direct links and GitHub repositories."""

    def __init__(
        self,
        system: str | None = None,
        architecture: str | None = None,
        json_fetcher: JsonFetcher | None = None,
        timeout: float = 20.0,
        target: str = "native",
        installable_only: bool = False,
    ) -> None:
        if target not in {"native", "flatpak"}:
            raise ValueError(f"Unsupported plugin installation target: {target!r}.")
        self.platform_name = current_platform_name(system)
        machine = (architecture or platform.machine()).casefold()
        self.architecture_raw = machine
        self.architecture = {
            "x86_64": "x64",
            "amd64": "x64",
            "x64": "x64",
            "aarch64": "arm64",
            "arm64": "arm64",
            "i386": "x86",
            "i686": "x86",
            "x86": "x86",
        }.get(machine, machine)
        self.json_fetcher = json_fetcher or (lambda url: _fetch_json(url, timeout))
        self.target = target
        self.installable_only = installable_only

    @staticmethod
    def _is_flatpak_candidate(candidate: DownloadCandidate) -> bool:
        return bool(re.search(r"(?:^|[._-])flatpak(?:$|[._-])", candidate.name.casefold()))

    def _for_target(self, candidates: Sequence[DownloadCandidate]) -> list[DownloadCandidate]:
        flatpak_candidates = [
            candidate for candidate in candidates if self._is_flatpak_candidate(candidate)
        ]
        if self.target == "flatpak":
            return flatpak_candidates or list(candidates)
        if flatpak_candidates:
            return [
                candidate for candidate in candidates if not self._is_flatpak_candidate(candidate)
            ]
        return list(candidates)

    def resolve(
        self,
        plugin: Plugin,
        details: PluginDetails,
        rules: DownloadRules,
    ) -> list[DownloadCandidate]:
        plugin_override = rules.plugins.get(plugin.plugin_id, {})
        initial_source = (
            plugin_override.get("source_url")
            or details.source_url
            or details.download_url
            or plugin.url
        )
        effective = rules.for_plugin(plugin.plugin_id, str(initial_source or ""))
        compatibility = effective.get("compatibility", {})
        targets = compatibility.get("targets", [])
        if targets and self.target not in targets:
            supported = " and ".join(str(item).capitalize() for item in targets)
            raise DownloadResolutionError(
                f"{plugin.title or plugin.plugin_id} only targets {supported}; "
                f"{self.target} installation cannot use that release."
            )
        architectures = compatibility.get("architectures", [])
        if architectures:
            machine = {
                "x64": "x86_64",
                "arm64": "aarch64",
                "x86": "i686",
            }.get(self.architecture, self.architecture)
            supported_architectures = {
                {
                    "amd64": "x86_64",
                    "x64": "x86_64",
                    "arm64": "aarch64",
                    "i386": "i686",
                }.get(architecture.casefold(), architecture.casefold())
                for architecture in architectures
            }
            if machine not in supported_architectures:
                raise DownloadResolutionError(
                    f"{plugin.title or plugin.plugin_id} does not provide a "
                    f"{machine} build (declared: {', '.join(architectures)})."
                )
        source_url = str(effective.get("source_url") or details.source_url or "")
        download_url = str(effective.get("download_url") or details.download_url or "")
        direct_urls = effective.get("direct_download_urls", [])

        if details.supported_platforms and effective.get("ignore_supported_platforms") is not True:
            supported = " ".join(details.supported_platforms).casefold()
            platform_terms = {
                "windows": r"\bwindows?\b|\bwin(?:32|64)?\b",
                "macos": r"\bmac(?:os|intosh)?\b|\bmac\s+os\b|\bos\s+x\b|\bdarwin\b",
                "linux": r"\blinux\b",
            }[self.platform_name]
            if not re.search(r"\b(?:all|any|universal)\b", supported) and not re.search(
                platform_terms, supported
            ):
                raise DownloadResolutionError(
                    f"{plugin.title or plugin.plugin_id} does not list support for "
                    f"{self.platform_name}."
                )

        if isinstance(direct_urls, Mapping):
            direct_urls = direct_urls.get(self.platform_name, direct_urls.get("all", []))
        if isinstance(direct_urls, str):
            direct_urls = [direct_urls]
        if isinstance(direct_urls, Sequence):
            resolved_candidates: list[DownloadCandidate] = []
            for entry in direct_urls:
                if isinstance(entry, str):
                    url = entry
                    sha256 = None
                elif isinstance(entry, Mapping):
                    url = entry.get("url")
                    sha256 = entry.get("sha256")
                else:
                    continue
                if not isinstance(url, str):
                    continue
                resolved_url = self._expand_url(url, plugin, source_url)
                resolved_candidates.append(
                    DownloadCandidate(
                        name=_filename_from_url(resolved_url)
                        or f"plugin-{plugin.plugin_id}.download",
                        url=resolved_url,
                        source="plugin-specific rule",
                        sha256=sha256 if isinstance(sha256, str) else None,
                    )
                )
            if resolved_candidates:
                target_candidates = self._for_target(resolved_candidates)
                if self.installable_only:
                    installable = installable_candidates(target_candidates)
                    return installable or target_candidates
                return target_candidates

        if effective.get("download_url"):
            direct_url = self._expand_url(download_url, plugin, source_url)
            return self._for_target(
                [
                    DownloadCandidate(
                        name=_filename_from_url(direct_url)
                        or f"plugin-{plugin.plugin_id}.download",
                        url=direct_url,
                        source="plugin-specific rule",
                        sha256=effective.get("download_sha256"),
                    )
                ]
            )

        provider = str(effective.get("provider", "auto")).casefold()
        if provider == "auto":
            host = (urlsplit(source_url or download_url).hostname or "").casefold()
            provider = "github" if host == "github.com" else "direct"

        if provider == "github":
            repository_url = source_url or download_url
            candidates = self._resolve_github(repository_url, effective)
            if candidates:
                return candidates
            raise DownloadResolutionError(
                "No compatible GitHub release assets were found for "
                f"{plugin.title or plugin.plugin_id}. "
                "Add a plugin-specific rule if this repository uses a custom release layout."
            )

        if provider in {"direct", "direct-download"}:
            direct_url = download_url
            if direct_url:
                return self._for_target(
                    [
                        DownloadCandidate(
                            name=_filename_from_url(direct_url)
                            or f"plugin-{plugin.plugin_id}.download",
                            url=direct_url,
                            source="OBS resource download link",
                            sha256=effective.get("download_sha256"),
                        )
                    ]
                )

        raise DownloadResolutionError(
            f"No download source was found for {plugin.title or plugin.plugin_id}. "
            "Provide a direct_download_urls or source_url rule."
        )

    def _resolve_github(
        self,
        source_url: str,
        rules: Mapping[str, Any],
    ) -> list[DownloadCandidate]:
        owner, repository = _github_repository(source_url)
        api_base = str(rules.get("api_base", "https://api.github.com")).rstrip("/")
        api_parts = urlsplit(api_base)
        if api_parts.scheme != "https" or not api_parts.hostname:
            raise DownloadResolutionError("GitHub API endpoints must use HTTPS.")
        repository_api = f"{api_base}/repos/{quote(owner, safe='')}/{quote(repository, safe='')}"
        release = self.json_fetcher(f"{repository_api}/releases/latest")
        if isinstance(release, Mapping):
            candidates = self._release_candidates(release)
            selected = self._select_for_host(candidates, rules)
            if selected:
                return selected

        if rules.get("allow_repository_files") is True:
            return self._repository_file_candidates(repository_api, owner, repository, rules)
        return []

    def _release_candidates(self, release: Mapping[str, Any]) -> list[DownloadCandidate]:
        assets = release.get("assets", [])
        if not isinstance(assets, Sequence) or isinstance(assets, str):
            return []
        version_value = release.get("tag_name") or release.get("name")
        version = str(version_value) if version_value is not None else None
        candidates: list[DownloadCandidate] = []
        for asset in assets:
            if not isinstance(asset, Mapping):
                continue
            name = asset.get("name")
            url = asset.get("browser_download_url")
            if not isinstance(name, str) or not isinstance(url, str):
                continue
            asset_url = urlsplit(url)
            if (
                asset_url.scheme != "https"
                or not asset_url.hostname
                or asset_url.username is not None
                or asset_url.password is not None
            ):
                continue
            raw_size = asset.get("size")
            try:
                size = int(raw_size) if raw_size is not None else None
            except (TypeError, ValueError):
                size = None
            digest = asset.get("digest")
            sha256 = None
            if isinstance(digest, str) and digest.casefold().startswith("sha256:"):
                sha256 = digest.split(":", maxsplit=1)[1].casefold()
            candidates.append(
                DownloadCandidate(
                    name=name,
                    url=url,
                    source="GitHub release",
                    size=size,
                    sha256=sha256,
                    version=version,
                )
            )
        return candidates

    def _select_for_host(
        self,
        candidates: Sequence[DownloadCandidate],
        rules: Mapping[str, Any],
    ) -> list[DownloadCandidate]:
        candidates = self._for_target(candidates)
        patterns = _patterns_for(
            rules,
            "asset_patterns",
            self.platform_name,
            self.architecture,
            self.architecture_raw,
        )
        excludes = rules.get("exclude_patterns", [])
        if not isinstance(excludes, Sequence) or isinstance(excludes, str):
            excludes = []
        if self.installable_only:
            installable = _select_best_match(
                installable_candidates(candidates),
                patterns,
                excludes,
            )
            if installable:
                return installable
        return _select_best_match(candidates, patterns, excludes)

    def _repository_file_candidates(
        self,
        repository_api: str,
        owner: str,
        repository: str,
        rules: Mapping[str, Any],
    ) -> list[DownloadCandidate]:
        repository_info = self.json_fetcher(repository_api)
        if not isinstance(repository_info, Mapping):
            return []
        branch = repository_info.get("default_branch")
        if not isinstance(branch, str) or not branch:
            branch = "main"
        tree_url = f"{repository_api}/git/trees/{quote(branch, safe='/')}?recursive=1"
        tree = self.json_fetcher(tree_url)
        if not isinstance(tree, Mapping):
            return []
        if tree.get("truncated") is True:
            raise DownloadResolutionError(
                f"GitHub repository tree for {owner}/{repository} was truncated; "
                "refusing to resolve files from incomplete results."
            )
        entries = tree.get("tree", [])
        if not isinstance(entries, Sequence) or isinstance(entries, str):
            return []

        candidates: list[DownloadCandidate] = []
        raw_base = str(rules.get("raw_base", "https://raw.githubusercontent.com")).rstrip("/")
        raw_parts = urlsplit(raw_base)
        if raw_parts.scheme != "https" or not raw_parts.hostname:
            raise DownloadResolutionError("GitHub raw file endpoints must use HTTPS.")
        for entry in entries:
            if not isinstance(entry, Mapping) or entry.get("type") != "blob":
                continue
            path = entry.get("path")
            if not isinstance(path, str):
                continue
            escaped_path = quote(path, safe="/")
            escaped_branch = quote(branch, safe="/")
            candidates.append(
                DownloadCandidate(
                    name=path,
                    url=(
                        f"{raw_base}/{quote(owner)}/{quote(repository)}/"
                        f"{escaped_branch}/{escaped_path}"
                    ),
                    source="GitHub repository file",
                )
            )

        candidates = self._for_target(candidates)
        patterns = _patterns_for(
            rules,
            "repository_file_patterns",
            self.platform_name,
            self.architecture,
            self.architecture_raw,
        )
        excludes = rules.get("exclude_patterns", [])
        if not isinstance(excludes, Sequence) or isinstance(excludes, str):
            excludes = []
        if self.installable_only:
            installable = _select_best_match(
                installable_candidates(candidates),
                patterns,
                excludes,
            )
            if installable:
                return installable
        return _select_best_match(candidates, patterns, excludes)

    def _expand_url(self, url: str, plugin: Plugin, source_url: str) -> str:
        try:
            owner, repository = _github_repository(source_url)
        except DownloadResolutionError:
            owner, repository = "", ""
        try:
            return url.format(
                plugin_id=plugin.plugin_id,
                owner=owner,
                repo=repository,
                os=self.platform_name,
                arch=self.architecture,
                arch_raw=self.architecture_raw,
            )
        except (IndexError, KeyError, ValueError) as exc:
            raise DownloadResolutionError(
                f"Invalid direct download URL template {url!r}: {exc}"
            ) from exc


class ArtifactDownloader:
    """Stream artifacts to disk, reject HTML and unsafe redirects, and verify checksums."""

    def __init__(
        self,
        timeout: float = 60.0,
        max_bytes: int = 2_000_000_000,
        opener: Opener | None = None,
    ) -> None:
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.opener = opener or urlopen

    def download(self, candidate: DownloadCandidate, destination: Path) -> DownloadedArtifact:
        parsed_url = urlsplit(candidate.url)
        if (
            parsed_url.scheme != "https"
            or not parsed_url.hostname
            or parsed_url.username is not None
            or parsed_url.password is not None
        ):
            raise ArtifactDownloadError("Downloads must use an HTTPS URL.")

        output_dir = Path(destination)
        temporary_path: Path | None = None
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
            request = Request(candidate.url, headers={"User-Agent": "obs-plugin-manager/0.1"})
            with self.opener(request, timeout=self.timeout) as response:
                final_url = response.geturl()
                final_parts = urlsplit(final_url)
                if (
                    final_parts.scheme != "https"
                    or not final_parts.hostname
                    or final_parts.username is not None
                    or final_parts.password is not None
                ):
                    raise ArtifactDownloadError("The download redirected to a non-HTTPS URL.")

                content_type = response.headers.get_content_type().casefold()
                if content_type in {"text/html", "application/xhtml+xml"}:
                    raise ArtifactDownloadError(
                        f"{candidate.url} returned a web page, not a downloadable artifact."
                    )

                content_length = response.headers.get("Content-Length")
                declared_size: int | None = None
                if content_length:
                    try:
                        declared_size = int(content_length)
                        if declared_size < 0:
                            raise ArtifactDownloadError("Artifact has an invalid Content-Length.")
                        if declared_size > self.max_bytes:
                            raise ArtifactDownloadError(
                                f"Artifact exceeds the {self.max_bytes}-byte download limit."
                            )
                    except ValueError:
                        pass

                response_name = response.headers.get_filename()
                name = candidate.name
                if response_name and (
                    not Path(name).suffix or Path(name).name.casefold() in {"download", "file"}
                ):
                    name = response_name
                filename = _safe_filename(name)
                output_path = _unique_path(output_dir / filename)

                digest = hashlib.sha256()
                size = 0
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=output_dir,
                    prefix=f".{filename}.",
                    suffix=".part",
                    delete=False,
                ) as temporary_file:
                    temporary_path = Path(temporary_file.name)
                    while chunk := response.read(1024 * 1024):
                        size += len(chunk)
                        if size > self.max_bytes:
                            raise ArtifactDownloadError(
                                f"Artifact exceeds the {self.max_bytes}-byte download limit."
                            )
                        digest.update(chunk)
                        temporary_file.write(chunk)

                actual_sha256 = digest.hexdigest()
                expected_size = candidate.size if candidate.size is not None else declared_size
                if expected_size is not None and size != expected_size:
                    raise ArtifactDownloadError(
                        f"Size mismatch for {candidate.name}: expected {expected_size} bytes, "
                        f"received {size}."
                    )
                if candidate.sha256 and not hmac.compare_digest(
                    actual_sha256, candidate.sha256.casefold()
                ):
                    raise ArtifactDownloadError(
                        f"SHA-256 mismatch for {candidate.name}: expected "
                        f"{candidate.sha256}, got {actual_sha256}."
                    )
                os.replace(temporary_path, output_path)
                temporary_path = None
                return DownloadedArtifact(
                    path=output_path,
                    size=size,
                    sha256=actual_sha256,
                    source_url=final_url,
                )
        except ArtifactDownloadError:
            raise
        except (OSError, URLError, TimeoutError, ValueError) as exc:
            raise ArtifactDownloadError(f"Could not download {candidate.url}: {exc}") from exc
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)


class PluginDownloadService:
    """Join the catalog, forum metadata, rules, resolver, and artifact writer."""

    def __init__(
        self,
        catalog: CatalogStore,
        forum: PluginDetailsSource,
        rules: DownloadRulesRepository,
        resolver: DownloadResolver | None = None,
        downloader: ArtifactDownloader | None = None,
    ) -> None:
        self.catalog = catalog
        self.forum = forum
        self.rules = rules
        self.resolver = resolver or DownloadResolver()
        self.downloader = downloader or ArtifactDownloader()

    def resolve(
        self,
        plugin_id: str,
        force_refresh_rules: bool = False,
    ) -> tuple[Plugin, list[DownloadCandidate]]:
        plugin, _, candidates = self.resolve_with_details(plugin_id, force_refresh_rules)
        return plugin, candidates

    def resolve_source(
        self,
        plugin: Plugin,
        details: PluginDetails,
        force_refresh_rules: bool = False,
    ) -> list[DownloadCandidate]:
        """Resolve an explicitly supplied source without requiring a catalog resource ID."""
        download_rules = self.rules.load(force_refresh=force_refresh_rules)
        effective = download_rules.for_plugin(plugin.plugin_id, details.source_url or plugin.url)
        enriched_details = _apply_rule_compatibility(details, effective.get("compatibility", {}))
        return self.resolver.resolve(plugin, enriched_details, download_rules)

    def resolve_with_details(
        self,
        plugin_id: str,
        force_refresh_rules: bool = False,
    ) -> tuple[Plugin, PluginDetails, list[DownloadCandidate]]:
        """Resolve artifacts and retain forum compatibility metadata for preflight checks."""
        if not plugin_id.isdecimal():
            raise DownloadResolutionError("Plugin IDs must be numeric OBS forum resource IDs.")
        plugin = self.catalog.load().plugins.get(plugin_id)
        if plugin is None:
            raise DownloadResolutionError(
                f"Plugin {plugin_id} is not in the local catalog. Refresh the catalog first."
            )
        details = self.forum.fetch_plugin_details(plugin)
        download_rules = self.rules.load(force_refresh=force_refresh_rules)
        effective = download_rules.for_plugin(plugin_id, details.source_url or plugin.url)
        details = _apply_rule_compatibility(details, effective.get("compatibility", {}))
        candidates = self.resolver.resolve(plugin, details, download_rules)
        return plugin, details, candidates

    def download(
        self,
        candidate: DownloadCandidate,
        destination: Path,
    ) -> DownloadedArtifact:
        return self.downloader.download(candidate, destination)


def _filename_from_url(url: str) -> str:
    path = unquote(urlsplit(url).path)
    return path.rsplit("/", maxsplit=1)[-1]


def _apply_rule_compatibility(
    details: PluginDetails,
    compatibility: Mapping[str, Any],
) -> PluginDetails:
    """Add explicit release-rule compatibility declarations to forum metadata."""
    architectures = compatibility.get("architectures")
    targets = compatibility.get("targets")
    return replace(
        details,
        minimum_obs_version=compatibility.get("minimum_obs_version", details.minimum_obs_version),
        maximum_obs_version=compatibility.get(
            "maximum_obs_version",
            details.maximum_obs_version,
        ),
        architectures=details.architectures if architectures is None else tuple(architectures),
        targets=details.targets if targets is None else tuple(targets),
        flatpak_extension_id=compatibility.get(
            "flatpak_extension_id",
            details.flatpak_extension_id,
        ),
        flatpak_branch=compatibility.get("flatpak_branch", details.flatpak_branch),
    )


def _safe_filename(name: str) -> str:
    basename = name.replace("\\", "/").rsplit("/", maxsplit=1)[-1]
    basename = _CONTROL_CHARACTERS.sub("", basename)
    basename = re.sub(r'[<>:"|?*]', "_", basename).strip(" .")
    if basename in {"", ".", ".."}:
        return "plugin-download.bin"
    reserved_names = {"CON", "PRN", "AUX", "NUL"}
    reserved_names.update(f"COM{index}" for index in range(1, 10))
    reserved_names.update(f"LPT{index}" for index in range(1, 10))
    if basename.split(".", maxsplit=1)[0].upper() in reserved_names:
        basename = f"_{basename}"
    return basename


def _unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    for index in range(2, 10_000):
        candidate = path.with_name(f"{path.stem}-{index}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise ArtifactDownloadError(f"Too many downloads already exist for {path.name}.")
