"""Command-line interface for OBS Plugin Manager."""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import platform
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from urllib.parse import unquote, urlsplit

from obs_plugin_manager import __version__
from obs_plugin_manager.catalog import SORT_FIELDS, CatalogService, ForumClient, ForumGateway
from obs_plugin_manager.downloads import (
    ArtifactDownloader,
    DownloadCandidate,
    DownloadResolver,
    PluginDownloadService,
    installable_candidates,
)
from obs_plugin_manager.errors import AmbiguousPluginError, InstallError, OBSPluginManagerError
from obs_plugin_manager.flatpak import FlatpakExtensionDiscovery
from obs_plugin_manager.installer import (
    PluginInstaller,
    UninstallResult,
    default_linux_plugin_layout,
    default_plugin_directory,
)
from obs_plugin_manager.models import Plugin, PluginDetails
from obs_plugin_manager.rules import DEFAULT_RULES_URL, DownloadRulesRepository
from obs_plugin_manager.storage import CatalogStore, default_config_path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="obs-plugin-manager",
        description="Search, install, update, and uninstall OBS Studio plugins.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--config",
        type=Path,
        help=f"catalog cache and settings file (default: {default_config_path()})",
    )
    parser.add_argument(
        "--plugin-dir",
        type=Path,
        help="OBS user plugin directory (default: detected platform user directory)",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        help="install manifest path (default: .obs-plugin-manager.json in the plugin directory)",
    )
    parser.add_argument(
        "--plugin-layout",
        choices=("auto", "current", "legacy"),
        default="auto",
        help="Linux OBS layout (default: detect the OBS root and preserve managed legacy roots)",
    )
    parser.add_argument(
        "--timeout",
        type=_positive_float,
        default=20.0,
        metavar="SECONDS",
        help="network timeout in seconds (default: 20)",
    )
    parser.add_argument(
        "--obs-version",
        metavar="VERSION",
        help="OBS version to compare with a plugin's stated version bounds (advisory only)",
    )
    commands = parser.add_subparsers(dest="command")

    commands.add_parser("refresh", help="download and cache the full plugin catalog")

    search_parser = commands.add_parser("search", help="search catalog plugins")
    search_parser.add_argument("terms", nargs="+", help="words that must match a plugin")
    _add_sort_options(search_parser)
    search_parser.add_argument("--refresh", action="store_true", help="refresh the catalog first")

    list_parser = commands.add_parser("list", help="list catalog plugins")
    _add_sort_options(list_parser)
    list_parser.add_argument("--refresh", action="store_true", help="refresh the catalog first")

    show_parser = commands.add_parser("show", help="show a cached plugin by forum ID")
    show_parser.add_argument("plugin_id")
    show_parser.add_argument("--refresh", action="store_true", help="refresh the catalog first")

    download_parser = commands.add_parser(
        "download",
        help="resolve and download a compatible release artifact (does not install it)",
    )
    download_parser.add_argument(
        "plugin",
        metavar="PLUGIN_ID_OR_NAME",
        help="OBS forum resource ID or plugin name",
    )
    _add_target_option(download_parser)
    download_parser.add_argument(
        "--asset",
        help="select an exact asset name or filename glob if resolution finds several",
    )
    download_parser.add_argument(
        "--output-dir",
        type=Path,
        help="base directory for downloads (a subdirectory for the plugin ID is created)",
    )
    download_parser.add_argument(
        "--refresh-rules",
        action="store_true",
        help="bypass the cached upstream rules document",
    )
    download_parser.add_argument("--refresh", action="store_true", help="refresh the catalog first")

    install_parser = commands.add_parser(
        "install",
        help="install a catalog plugin or a public GitHub repository release",
    )
    install_parser.add_argument(
        "plugin",
        metavar="PLUGIN_ID_NAME_OR_REPOSITORY",
        help="OBS forum resource ID/name or HTTPS public GitHub repository URL",
    )
    _add_target_option(install_parser)
    install_parser.add_argument(
        "--name",
        help="display name when installing directly from a repository URL",
    )
    install_parser.add_argument(
        "--asset",
        help="select an exact artifact name or filename glob when several match",
    )
    install_parser.add_argument(
        "--plugin-dir",
        type=Path,
        default=argparse.SUPPRESS,
        help="override the global OBS user plugin directory",
    )
    install_parser.add_argument(
        "--state-file",
        type=Path,
        default=argparse.SUPPRESS,
        help="override the install manifest path",
    )
    _add_plugin_layout_option(install_parser)
    install_parser.add_argument(
        "--refresh-rules",
        action="store_true",
        help="bypass the cached upstream rules document",
    )
    install_parser.add_argument("--refresh", action="store_true", help="refresh the catalog first")
    install_parser.add_argument(
        "--obs-version",
        default=argparse.SUPPRESS,
        metavar="VERSION",
        help="override the global OBS version for compatibility checks",
    )
    install_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="resolve and show the install plan without downloading or changing files",
    )

    install_archive_parser = commands.add_parser(
        "install-archive",
        help="install a local plugin archive and track it with a local manager ID",
    )
    install_archive_parser.add_argument(
        "archive", type=Path, help="path to a supported plugin archive"
    )
    _add_target_option(install_archive_parser)
    install_archive_parser.add_argument("--name", required=True, help="plugin name to track")
    install_archive_parser.add_argument(
        "--plugin-id",
        help="stable local ID (default: local- plus a slug derived from --name)",
    )
    install_archive_parser.add_argument("--version", help="version label to record")
    install_archive_parser.add_argument(
        "--update",
        action="store_true",
        help="update an already tracked local plugin from this archive",
    )
    install_archive_parser.add_argument(
        "--force",
        action="store_true",
        help="replace locally modified managed files (only with --update)",
    )
    install_archive_parser.add_argument(
        "--plugin-dir",
        type=Path,
        default=argparse.SUPPRESS,
        help="override the OBS user plugin directory",
    )
    install_archive_parser.add_argument(
        "--state-file",
        type=Path,
        default=argparse.SUPPRESS,
        help="override the install manifest path",
    )
    _add_plugin_layout_option(install_archive_parser)

    update_parser = commands.add_parser(
        "update",
        help="update one manager-installed plugin, or all when no plugin is specified",
    )
    update_parser.add_argument(
        "plugin",
        nargs="?",
        metavar="PLUGIN_ID_OR_NAME",
        help="OBS forum ID/name or installed repository ID (default: update all)",
    )
    _add_target_option(update_parser)
    update_parser.add_argument(
        "--asset",
        help="select an exact artifact name or filename glob when several match",
    )
    update_parser.add_argument(
        "--plugin-dir",
        type=Path,
        default=argparse.SUPPRESS,
        help="override the global OBS user plugin directory",
    )
    update_parser.add_argument(
        "--state-file",
        type=Path,
        default=argparse.SUPPRESS,
        help="override the install manifest path",
    )
    _add_plugin_layout_option(update_parser)
    update_parser.add_argument("--refresh", action="store_true", help="refresh the catalog first")
    update_parser.add_argument(
        "--refresh-rules",
        action="store_true",
        help="bypass the cached upstream rules document",
    )
    update_parser.add_argument(
        "--obs-version",
        default=argparse.SUPPRESS,
        metavar="VERSION",
        help="override the global OBS version for compatibility checks",
    )
    update_parser.add_argument(
        "--force",
        action="store_true",
        help="replace locally modified files belonging to this plugin",
    )
    update_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="resolve and show update plans without downloading or changing files",
    )

    installed_parser = commands.add_parser(
        "installed",
        help="list plugins tracked by OBS Plugin Manager",
    )
    _add_target_option(installed_parser)
    installed_parser.add_argument(
        "--plugin-dir",
        type=Path,
        default=argparse.SUPPRESS,
        help="override the global OBS user plugin directory",
    )
    installed_parser.add_argument(
        "--state-file",
        type=Path,
        default=argparse.SUPPRESS,
        help="override the install manifest path",
    )
    _add_plugin_layout_option(installed_parser)

    uninstall_parser = commands.add_parser(
        "uninstall",
        help="remove a plugin installed and tracked by OBS Plugin Manager",
    )
    uninstall_parser.add_argument(
        "plugin",
        metavar="PLUGIN_ID_OR_NAME",
        help="OBS forum resource ID or installed plugin name",
    )
    _add_target_option(uninstall_parser)
    uninstall_parser.add_argument(
        "--plugin-dir",
        type=Path,
        default=argparse.SUPPRESS,
        help="override the global OBS user plugin directory",
    )
    uninstall_parser.add_argument(
        "--state-file",
        type=Path,
        default=argparse.SUPPRESS,
        help="override the install manifest path",
    )
    _add_plugin_layout_option(uninstall_parser)
    uninstall_parser.add_argument(
        "--force",
        action="store_true",
        help="also remove locally modified plugin files",
    )
    uninstall_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show what would be removed without changing files",
    )

    flatpak_parser = commands.add_parser(
        "flatpak-extensions",
        help="discover OBS plugin extensions in configured Flatpak remotes",
    )
    flatpak_parser.add_argument(
        "query",
        nargs="?",
        help="optional text to match against an OBS Flatpak extension ID",
    )
    flatpak_parser.add_argument(
        "--remote",
        default="flathub",
        help="Flatpak remote to inspect (default: flathub)",
    )
    flatpak_parser.add_argument(
        "--scope",
        choices=("system", "user", "both"),
        default="both",
        help="Flatpak installation to inspect (default: both)",
    )

    rules_parser = commands.add_parser(
        "rules-url",
        help="show or set the local path / URL used for download rules",
    )
    rules_parser.add_argument("source", nargs="?", help="local JSON path or HTTP(S) URL")
    rules_parser.add_argument(
        "--reset",
        action="store_true",
        help="restore the default upstream rules URL",
    )

    return parser


def _add_sort_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--sort",
        choices=tuple(SORT_FIELDS),
        default="updated",
        help="sort field (default: updated)",
    )
    parser.add_argument("--ascending", action="store_true", help="sort in ascending order")


def _add_plugin_layout_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--plugin-layout",
        choices=("auto", "current", "legacy"),
        default=argparse.SUPPRESS,
        help="Linux OBS plugin tree layout (default: detect the OBS root)",
    )


def _add_target_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--target",
        choices=("native", "flatpak"),
        default="native",
        help="OBS installation target (default: native; flatpak uses the Flatpak user config)",
    )


def _print_plugins(plugins: Sequence[Plugin]) -> None:
    if not plugins:
        print("No plugins found in the local catalog.")
        return
    for plugin in plugins:
        print(f"{plugin.plugin_id}\t{plugin.title or '(untitled)'}")
        if plugin.author:
            print(f"  Author: {plugin.author}")
        if plugin.stars is not None:
            print(f"  Rating: {plugin.stars:g}")
        if plugin.url:
            print(f"  URL: {plugin.url}")


def _print_plugin(plugin: Plugin) -> None:
    print(f"{plugin.title or '(untitled)'} (ID {plugin.plugin_id})")
    print(f"URL: {plugin.url or '(not listed)'}")
    print(f"Author: {plugin.author or '(unknown)'}")
    if plugin.description:
        print(f"Description: {plugin.description}")
    if plugin.stars is not None:
        print(f"Rating: {plugin.stars:g}")
    if plugin.downloads is not None:
        print(f"Downloads: {plugin.downloads}")


def main(
    argv: Sequence[str] | None = None,
    *,
    forum_client: ForumGateway | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0

    store = CatalogStore(args.config or default_config_path())
    forum = forum_client or ForumClient(timeout=args.timeout)
    service = CatalogService(store, forum, auto_refresh=True)
    try:
        if args.command == "refresh":
            snapshot = service.refresh()
            print(f"Cached {len(snapshot.plugins)} plugins.")
        elif args.command == "search":
            _print_plugins(
                service.search(
                    args.terms,
                    args.sort,
                    not args.ascending,
                    force_refresh=args.refresh,
                )
            )
            _print_catalog_warning(service)
        elif args.command == "list":
            _print_plugins(
                service.list_plugins(
                    args.sort,
                    not args.ascending,
                    force_refresh=args.refresh,
                )
            )
            _print_catalog_warning(service)
        elif args.command == "show":
            plugin = service.get_catalog(force_refresh=args.refresh).plugins.get(args.plugin_id)
            _print_catalog_warning(service)
            if plugin is None:
                print(f"No cached plugin found with ID {args.plugin_id}.", file=sys.stderr)
                return 1
            _print_plugin(plugin)
        elif args.command == "rules-url":
            rules_repository = DownloadRulesRepository(store, timeout=args.timeout)
            if args.reset and args.source:
                parser.error("rules-url accepts either SOURCE or --reset, not both")
            if args.reset:
                rules_repository.set_source(DEFAULT_RULES_URL)
            elif args.source:
                rules_repository.set_source(args.source)
            print(rules_repository.source)
        elif args.command == "flatpak-extensions":
            extensions = FlatpakExtensionDiscovery(timeout=args.timeout).discover(
                args.query,
                remote=args.remote,
                scope=args.scope,
            )
            if not extensions:
                print("No matching OBS plugin extensions were found in the selected remote.")
                return 0
            print(
                "Available OBS Flatpak plugin extensions "
                "(discovery only; Flatpak is not asked to install them):"
            )
            for extension in extensions:
                print(
                    f"{extension.extension_id}\t{extension.architecture}\t"
                    f"{extension.branch}\t{extension.scope}"
                )
                print(f"  To install manually: {extension.install_command}")
            print(
                "Choose a ref matching the installed OBS Flatpak's architecture and branch; "
                "native Linux plugin builds are not interchangeable."
            )
        elif args.command == "download":
            selected_plugin = _select_catalog_plugin(args.plugin, service, args.refresh)
            if selected_plugin is None:
                return 1
            rules_repository, download_service = _make_download_service(
                store,
                forum,
                args.timeout,
                target=args.target,
            )
            plugin, candidates = download_service.resolve(
                selected_plugin.plugin_id,
                force_refresh_rules=args.refresh_rules,
            )
            if rules_repository.warning:
                print(f"Warning: {rules_repository.warning}", file=sys.stderr)
            selected = _select_candidate(candidates, args.asset)
            if selected is None:
                return _report_candidate_selection(candidates, args.asset)
            output_base = args.output_dir or store.path.parent / "downloads"
            artifact = download_service.download(
                selected,
                output_base / plugin.plugin_id,
            )
            print(f"Downloaded {selected.name} to {artifact.path}")
            print(f"Size: {artifact.size} bytes")
            _print_artifact_checksum(selected, artifact.sha256)
        elif args.command == "install":
            if "://" in args.plugin:
                repository_plugin, source_url = _repository_plugin(args.plugin, args.name)
                installer = _make_installer(store, args)
                if repository_plugin.plugin_id in installer.list_installed():
                    raise InstallError(
                        f"{repository_plugin.title} is already managed as installed; use update "
                        f"{repository_plugin.plugin_id}."
                    )
                return _install_from_repository(
                    repository_plugin,
                    source_url,
                    "install",
                    installer,
                    store,
                    forum,
                    args,
                )
            selected_plugin = _select_catalog_plugin(args.plugin, service, args.refresh)
            if selected_plugin is None:
                return 1
            installer = _make_installer(store, args)
            if selected_plugin.plugin_id in installer.list_installed():
                raise OBSPluginManagerError(
                    f"{selected_plugin.title} is already managed as installed; use update."
                )
            return _install_or_update(
                selected_plugin,
                "install",
                installer,
                store,
                forum,
                args,
            )
        elif args.command == "install-archive":
            if args.force and not args.update:
                raise InstallError("--force is only valid with --update.")
            plugin_id = args.plugin_id or _local_plugin_id(args.name)
            if not plugin_id.startswith("local-"):
                raise InstallError("Local archive IDs must begin with 'local-'.")
            plugin = Plugin(plugin_id, args.name, "")
            installer = _make_installer(store, args)
            already_installed = plugin_id in installer.list_installed()
            if already_installed and not args.update:
                raise InstallError(
                    f"{args.name} is already managed as installed; pass --update to replace it."
                )
            if not already_installed and args.update:
                raise InstallError(f"{args.name} is not managed as installed; omit --update.")
            if args.update:
                record = installer.update(
                    plugin,
                    args.archive,
                    version=args.version,
                    force=args.force,
                )
                verb = "Updated"
            else:
                record = installer.install(plugin, args.archive, version=args.version)
                verb = "Installed"
            print(
                f"{verb} {record.title} {record.version or '(version unknown)'} from local archive."
            )
            print(f"  ID: {record.plugin_id}")
            print(f"  Artifact: {record.artifact_name}")
            print(f"  Location: {Path(record.plugin_root) / record.directory}")
            print(f"  SHA-256: {record.artifact_sha256}")
            _print_retained_backups(installer)
        elif args.command == "update":
            installer = _make_installer(store, args)
            records = installer.list_installed()
            if not records:
                print("No manager-installed plugins were found.", file=sys.stderr)
                return 1
            if args.plugin:
                tracked_record = records.get(args.plugin)
                if tracked_record is not None and tracked_record.source_url:
                    plugin = Plugin(
                        tracked_record.plugin_id,
                        tracked_record.title,
                        tracked_record.source_url,
                    )
                    return _install_from_repository(
                        plugin,
                        tracked_record.source_url,
                        "update",
                        installer,
                        store,
                        forum,
                        args,
                    )
                selected_plugin = _select_catalog_plugin(args.plugin, service, args.refresh)
                if selected_plugin is None:
                    return 1
                if selected_plugin.plugin_id not in records:
                    raise OBSPluginManagerError(
                        f"{selected_plugin.title} is not managed as installed; use install."
                    )
                return _install_or_update(
                    selected_plugin,
                    "update",
                    installer,
                    store,
                    forum,
                    args,
                )

            catalog_records = {
                plugin_id: record
                for plugin_id, record in records.items()
                if not plugin_id.startswith("local-") and not record.source_url
            }
            catalog_plugins = {}
            if catalog_records:
                catalog = service.get_catalog(force_refresh=args.refresh)
                _print_catalog_warning(service)
                catalog_plugins = catalog.plugins
            failures = 0
            for plugin_id, record in sorted(
                records.items(), key=lambda pair: (pair[1].title.casefold(), pair[0])
            ):
                if record.source_url:
                    plugin = Plugin(plugin_id, record.title, record.source_url)
                    try:
                        result = _install_from_repository(
                            plugin,
                            record.source_url,
                            "update",
                            installer,
                            store,
                            forum,
                            args,
                        )
                    except OBSPluginManagerError as exc:
                        print(f"Could not update {record.title}: {exc}", file=sys.stderr)
                        failures += 1
                    else:
                        failures += result != 0
                    continue
                if plugin_id.startswith("local-"):
                    print(
                        f"Skipping {record.title}: locally imported archives have no catalog "
                        "release source; use install-archive --update with a new archive."
                    )
                    continue
                plugin = catalog_plugins.get(plugin_id)
                if plugin is None:
                    failures += 1
                    print(
                        f"Could not update {record.title}: not found in the cached catalog.",
                        file=sys.stderr,
                    )
                    continue
                try:
                    result = _install_or_update(
                        plugin,
                        "update",
                        installer,
                        store,
                        forum,
                        args,
                    )
                except OBSPluginManagerError as exc:
                    print(f"Could not update {record.title}: {exc}", file=sys.stderr)
                    failures += 1
                else:
                    failures += result != 0
            return 1 if failures else 0
        elif args.command == "installed":
            installer = _make_installer(store, args)
            records = installer.list_installed()
            _print_retained_backups(installer)
            if not records:
                print("No manager-installed plugins.")
            for plugin_id, record in sorted(
                records.items(), key=lambda pair: (pair[1].title.casefold(), pair[0])
            ):
                version = record.version or "unknown version"
                path = Path(record.plugin_root) / record.directory
                print(f"{record.title} {version} (ID: {plugin_id})")
                print(f"  Artifact: {record.artifact_name}")
                print(f"  Location: {path}")
                if record.source_url:
                    print(f"  Update source: {record.source_url}")
        elif args.command == "uninstall":
            installer = _make_installer(store, args)
            records = installer.list_installed()
            plugins = {
                plugin_id: Plugin(plugin_id, record.title, "")
                for plugin_id, record in records.items()
            }
            matches = _match_plugins(args.plugin, plugins)
            if not matches:
                print(
                    f"No manager-installed plugin matches {args.plugin!r}.",
                    file=sys.stderr,
                )
                return 1
            selected_plugin = _choose_plugin(
                matches,
                input_fn=input,
                selector=args.plugin,
            )
            if selected_plugin is None:
                return 2
            record = records[selected_plugin.plugin_id]
            if args.dry_run:
                modified = installer.modified_files(selected_plugin.plugin_id)
                action = "remove all files" if args.force else "preserve locally modified files"
                print(
                    f"Would uninstall {record.title} from "
                    f"{Path(record.plugin_root) / record.directory}; {action}."
                )
                if modified and not args.force:
                    print(f"Would preserve: {', '.join(modified)}")
                return 0
            result = installer.uninstall(selected_plugin.plugin_id, force=args.force)
            _print_uninstall_result(result)
            _print_retained_backups(installer)
        return 0
    except AmbiguousPluginError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except (OBSPluginManagerError, OSError, ValueError, EOFError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


def _select_candidate(
    candidates: Sequence[DownloadCandidate],
    selector: str | None,
) -> DownloadCandidate | None:
    if selector is None:
        return candidates[0] if len(candidates) == 1 else None
    matches = [
        candidate
        for candidate in candidates
        if candidate.name.casefold() == selector.casefold()
        or fnmatch.fnmatchcase(candidate.name.casefold(), selector.casefold())
    ]
    return matches[0] if len(matches) == 1 else None


def _report_candidate_selection(
    candidates: Sequence[DownloadCandidate],
    selector: str | None,
) -> int:
    if not candidates:
        print("No compatible downloadable artifacts were found.", file=sys.stderr)
        return 1
    if selector:
        print(
            f"Artifact selector {selector!r} did not uniquely match a candidate.",
            file=sys.stderr,
        )
    else:
        print(
            f"Found {len(candidates)} compatible artifacts. Choose one with --asset:",
            file=sys.stderr,
        )
    for candidate in candidates:
        print(f"  {candidate.name}", file=sys.stderr)
    return 2


def _select_catalog_plugin(
    selector: str,
    service: CatalogService,
    force_refresh: bool = False,
) -> Plugin | None:
    snapshot = service.get_catalog(force_refresh=force_refresh)
    _print_catalog_warning(service)
    matches = _match_plugins(selector, snapshot.plugins)
    if not matches:
        print(
            f"No plugin matches {selector!r} in the catalog.",
            file=sys.stderr,
        )
        return None
    return _choose_plugin(matches, input_fn=input, selector=selector)


def _positive_float(value: str) -> float:
    try:
        result = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number of seconds") from exc
    if result <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return result


def _local_plugin_id(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")[:64].strip("-")
    return f"local-{slug or 'plugin'}"


def _repository_plugin(repository_url: str, name: str | None = None) -> tuple[Plugin, str]:
    try:
        parsed = urlsplit(repository_url.strip())
        port = parsed.port
    except ValueError as exc:
        raise InstallError(f"Invalid GitHub repository URL: {repository_url}") from exc
    if (
        parsed.scheme != "https"
        or parsed.hostname is None
        or parsed.hostname.casefold() != "github.com"
        or parsed.username is not None
        or parsed.password is not None
        or port is not None
        or parsed.query
        or parsed.fragment
    ):
        raise InstallError("Repository installs require a plain HTTPS GitHub repository URL.")

    parts = [unquote(part) for part in parsed.path.split("/") if part]
    if len(parts) != 2:
        raise InstallError("Use a repository URL in the form https://github.com/OWNER/REPO.")
    owner, repository = parts
    if repository.casefold().endswith(".git"):
        repository = repository[:-4]
    safe_component = re.compile(r"^[A-Za-z0-9_.-]+$")
    if (
        not safe_component.fullmatch(owner)
        or not safe_component.fullmatch(repository)
        or owner in {".", ".."}
        or repository in {".", ".."}
    ):
        raise InstallError("GitHub repository owner and name must be simple path components.")

    canonical_url = f"https://github.com/{owner}/{repository}"
    identity = f"{owner.casefold()}/{repository.casefold()}"
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:10]
    owner_slug = re.sub(r"[^a-z0-9]+", "-", owner.casefold()).strip("-") or "owner"
    repository_slug = re.sub(r"[^a-z0-9]+", "-", repository.casefold()).strip("-") or "repository"
    plugin_id = f"repo-{owner_slug}-{repository_slug}-{digest}"
    title = name.strip() if name and name.strip() else repository.replace("-", " ").title()
    return Plugin(plugin_id, title, canonical_url), canonical_url


def _make_installer(store: CatalogStore, args: argparse.Namespace) -> PluginInstaller:
    target = getattr(args, "target", "native")
    plugin_root = args.plugin_dir or default_plugin_directory(target=target)
    linux_layout = getattr(args, "plugin_layout", "auto")
    if linux_layout == "auto":
        linux_layout = default_linux_plugin_layout(plugin_root)
    return PluginInstaller(
        store,
        plugin_root,
        manifest_path=args.state_file,
        linux_layout=linux_layout,
    )


def _print_catalog_warning(service: CatalogService) -> None:
    if service.warning:
        print(f"Warning: {service.warning}", file=sys.stderr)


def _make_download_service(
    store: CatalogStore,
    forum: ForumGateway,
    timeout: float,
    *,
    installable_only: bool = False,
    target: str = "native",
) -> tuple[DownloadRulesRepository, PluginDownloadService]:
    rules_repository = DownloadRulesRepository(store, timeout=timeout)
    download_service = PluginDownloadService(
        store,
        forum,
        rules_repository,
        resolver=DownloadResolver(
            timeout=timeout,
            target=target,
            installable_only=installable_only,
        ),
        downloader=ArtifactDownloader(timeout=timeout),
    )
    return rules_repository, download_service


def _install_or_update(
    plugin: Plugin,
    operation: str,
    installer: PluginInstaller,
    store: CatalogStore,
    forum: ForumGateway,
    args: argparse.Namespace,
) -> int:
    modified_files: tuple[str, ...] = ()
    existing_directory: str | None = None
    if operation == "update":
        modified_files = installer.modified_files(plugin.plugin_id)
        existing_directory = installer.list_installed()[plugin.plugin_id].directory
        if modified_files and not args.force:
            raise InstallError(
                "Locally modified plugin files would be replaced: "
                f"{', '.join(modified_files)}. Re-run with --force to replace them."
            )

    rules_repository, download_service = _make_download_service(
        store,
        forum,
        args.timeout,
        installable_only=True,
        target=args.target,
    )
    resolved_plugin, details, candidates = download_service.resolve_with_details(
        plugin.plugin_id,
        force_refresh_rules=args.refresh_rules,
    )
    if rules_repository.warning:
        print(f"Warning: {rules_repository.warning}", file=sys.stderr)
    all_candidates = candidates
    candidates = installable_candidates(candidates)
    if not candidates:
        _report_no_installable_artifacts(all_candidates)
        return 1
    candidate = _select_candidate(candidates, args.asset)
    if candidate is None:
        return _report_candidate_selection(candidates, args.asset)

    _print_compatibility(details, args.obs_version)
    if args.dry_run:
        version = candidate.version or "unknown version"
        print(f"Would {operation} {resolved_plugin.title} {version} from {candidate.name}.")
        print(f"  Plugin root: {installer.plugin_root}")
        print("  Module directory: determined from the downloaded archive.")
        if existing_directory is not None:
            print(f"  Current managed directory: {existing_directory}")
            print("  Update validates the module name against the installed .so.")
        if modified_files and args.force:
            print(f"  --force would replace local edits: {', '.join(modified_files)}")
        return 0

    artifact_dir = store.path.parent / "downloads" / resolved_plugin.plugin_id
    artifact = download_service.download(candidate, artifact_dir)
    if operation == "install":
        record = installer.install(
            resolved_plugin,
            artifact.path,
            version=candidate.version,
        )
        verb = "Installed"
    else:
        record = installer.update(
            resolved_plugin,
            artifact.path,
            version=candidate.version,
            force=args.force,
        )
        verb = "Updated"
    print(f"{verb} {record.title} {record.version or '(version unknown)'} from {candidate.name}.")
    print(f"  Location: {Path(record.plugin_root) / record.directory}")
    print(f"  Size: {artifact.size} bytes")
    _print_artifact_checksum(candidate, artifact.sha256, indent="  ")
    if modified_files and args.force:
        print(f"  Replaced local edits: {', '.join(modified_files)}")
    _print_retained_backups(installer)
    return 0


def _install_from_repository(
    plugin: Plugin,
    source_url: str,
    operation: str,
    installer: PluginInstaller,
    store: CatalogStore,
    forum: ForumGateway,
    args: argparse.Namespace,
) -> int:
    tracked_plugin, canonical_url = _repository_plugin(source_url, plugin.title)
    if tracked_plugin.plugin_id != plugin.plugin_id:
        raise InstallError(
            f"Tracked repository source does not match plugin ID {plugin.plugin_id}."
        )
    plugin = Plugin(plugin.plugin_id, plugin.title or tracked_plugin.title, canonical_url)
    force = bool(getattr(args, "force", False))
    modified_files: tuple[str, ...] = ()
    existing_directory: str | None = None
    if operation == "update":
        modified_files = installer.modified_files(plugin.plugin_id)
        existing_directory = installer.list_installed()[plugin.plugin_id].directory
        if modified_files and not force:
            raise InstallError(
                "Locally modified plugin files would be replaced: "
                f"{', '.join(modified_files)}. Re-run with --force to replace them."
            )

    rules_repository, download_service = _make_download_service(
        store,
        forum,
        args.timeout,
        installable_only=True,
        target=args.target,
    )
    candidates = download_service.resolve_source(
        plugin,
        PluginDetails(source_url=canonical_url),
        force_refresh_rules=args.refresh_rules,
    )
    if rules_repository.warning:
        print(f"Warning: {rules_repository.warning}", file=sys.stderr)
    _print_compatibility(PluginDetails(), getattr(args, "obs_version", None))
    all_candidates = candidates
    candidates = installable_candidates(candidates)
    if not candidates:
        _report_no_installable_artifacts(all_candidates)
        return 1
    candidate = _select_candidate(candidates, args.asset)
    if candidate is None:
        return _report_candidate_selection(candidates, args.asset)

    if args.dry_run:
        version = candidate.version or "unknown version"
        print(f"Would {operation} {plugin.title} {version} from {candidate.name}.")
        print(f"  Repository: {canonical_url}")
        print(f"  Plugin root: {installer.plugin_root}")
        print("  Module directory: determined from the downloaded archive.")
        if existing_directory is not None:
            print(f"  Current managed directory: {existing_directory}")
            print("  Update validates the module name against the installed .so.")
        if modified_files and force:
            print(f"  --force would replace local edits: {', '.join(modified_files)}")
        return 0

    artifact_dir = store.path.parent / "downloads" / plugin.plugin_id
    artifact = download_service.download(candidate, artifact_dir)
    if operation == "install":
        record = installer.install(
            plugin,
            artifact.path,
            version=candidate.version,
            source_url=canonical_url,
        )
        verb = "Installed"
    else:
        record = installer.update(
            plugin,
            artifact.path,
            version=candidate.version,
            force=force,
            source_url=canonical_url,
        )
        verb = "Updated"
    print(f"{verb} {record.title} {record.version or '(version unknown)'} from {candidate.name}.")
    print(f"  ID: {record.plugin_id}")
    print(f"  Update source: {canonical_url}")
    print(f"  Location: {Path(record.plugin_root) / record.directory}")
    print(f"  Size: {artifact.size} bytes")
    _print_artifact_checksum(candidate, artifact.sha256, indent="  ")
    if modified_files and force:
        print(f"  Replaced local edits: {', '.join(modified_files)}")
    _print_retained_backups(installer)
    return 0


def _print_retained_backups(installer: PluginInstaller) -> None:
    for path in installer.retained_backups:
        print(f"Warning: modified plugin files were retained in backup: {path}", file=sys.stderr)


def _print_uninstall_result(result: UninstallResult) -> None:
    record = result.record
    print(f"Uninstalled {record.title} from {Path(record.plugin_root) / record.directory}")
    if result.preserved_files:
        print("Preserved locally modified files: " + ", ".join(result.preserved_files))


def _version_components(value: str) -> tuple[int, ...] | None:
    match = re.search(r"\d+(?:\.\d+)*", value)
    if match is None:
        return None
    try:
        return tuple(int(component) for component in match.group().split("."))
    except ValueError:
        return None


def _compare_versions(current: str, minimum: str) -> int | None:
    current_parts = _version_components(current)
    minimum_parts = _version_components(minimum)
    if current_parts is None or minimum_parts is None:
        return None
    length = max(len(current_parts), len(minimum_parts))
    current_normalized = current_parts + (0,) * (length - len(current_parts))
    minimum_normalized = minimum_parts + (0,) * (length - len(minimum_parts))
    return (current_normalized > minimum_normalized) - (current_normalized < minimum_normalized)


def _bit_width(value: str) -> int | None:
    normalized = value.casefold().replace("_", "-").replace(" ", "-")
    if re.search(r"\b64\s*-\s*bit\b", normalized) or normalized in {
        "x64",
        "amd64",
        "x86-64",
        "arm64",
        "aarch64",
    }:
        return 64
    if re.search(r"\b32\s*-\s*bit\b", normalized) or normalized in {
        "x86",
        "i386",
        "i486",
        "i586",
        "i686",
    }:
        return 32
    return None


def _print_compatibility(
    details: PluginDetails,
    obs_version: str | None,
    host_architecture: str | None = None,
) -> None:
    has_metadata = bool(
        details.supported_platforms
        or details.bit_versions
        or details.minimum_obs_version
        or details.maximum_obs_version
        or details.architectures
        or details.targets
        or details.flatpak_extension_id
    )
    if not has_metadata:
        print(
            "Compatibility status: no OBS compatibility metadata was available; "
            "consult the publisher's release notes.",
            file=sys.stderr,
        )
    if details.supported_platforms:
        print(
            "Plugin compatibility metadata: supported platforms "
            + ", ".join(details.supported_platforms)
            + ".",
            file=sys.stderr,
        )
    if details.bit_versions:
        print(
            "Plugin compatibility metadata: architectures " + ", ".join(details.bit_versions) + ".",
            file=sys.stderr,
        )
        declared_widths = {
            width for value in details.bit_versions if (width := _bit_width(value)) is not None
        }
        machine = (host_architecture or platform.machine()).casefold()
        host_width = _bit_width(machine)
        if declared_widths and host_width is not None and host_width not in declared_widths:
            print(
                f"Compatibility warning: the plugin lists {', '.join(details.bit_versions)} "
                f"but this machine reports {machine} ({host_width}-bit).",
                file=sys.stderr,
            )
    if details.architectures:
        print(
            "Plugin compatibility metadata: supported architectures "
            + ", ".join(details.architectures)
            + ".",
            file=sys.stderr,
        )
    if details.targets:
        print(
            "Plugin installation targets: " + ", ".join(details.targets) + ".",
            file=sys.stderr,
        )
    if details.flatpak_extension_id:
        print(
            "Flatpak extension: "
            f"{details.flatpak_extension_id}//{details.flatpak_branch or 'stable'}.",
            file=sys.stderr,
        )
    minimum = details.minimum_obs_version
    maximum = details.maximum_obs_version
    if not minimum and not maximum:
        return
    if not obs_version:
        if minimum and maximum:
            bounds = f"OBS {minimum} through {maximum}"
        elif minimum:
            bounds = f"OBS {minimum} or newer"
        else:
            bounds = f"OBS {maximum} or older"
        print(
            f"Compatibility warning: the plugin lists {bounds}; "
            "set --obs-version to check your OBS installation.",
            file=sys.stderr,
        )
        return
    if minimum:
        comparison = _compare_versions(obs_version, minimum)
        if comparison is None:
            print(
                f"Compatibility warning: could not compare OBS version {obs_version!r} "
                f"with the plugin's stated minimum {minimum!r}.",
                file=sys.stderr,
            )
        elif comparison < 0:
            print(
                f"Compatibility warning: OBS {obs_version} is older than the plugin's "
                f"stated minimum {minimum}.",
                file=sys.stderr,
            )
        else:
            print(
                f"Compatibility check: OBS {obs_version} meets the plugin's stated minimum "
                f"of {minimum}.",
                file=sys.stderr,
            )
    if maximum:
        comparison = _compare_versions(obs_version, maximum)
        if comparison is None:
            print(
                f"Compatibility warning: could not compare OBS version {obs_version!r} "
                f"with the plugin's stated maximum {maximum!r}.",
                file=sys.stderr,
            )
        elif comparison > 0:
            print(
                f"Compatibility warning: OBS {obs_version} is newer than the plugin's "
                f"stated maximum {maximum}.",
                file=sys.stderr,
            )
        else:
            print(
                f"Compatibility check: OBS {obs_version} is within the plugin's stated "
                f"maximum of {maximum}.",
                file=sys.stderr,
            )


def _report_no_installable_artifacts(candidates: Sequence[DownloadCandidate]) -> None:
    print(
        "No artifact in a format OBS Plugin Manager can install was found. The manager will not "
        "run native installers or mount disk images.",
        file=sys.stderr,
    )
    if candidates:
        print(
            "Non-installable assets can still be saved with `download --asset`:",
            file=sys.stderr,
        )
        for candidate in candidates:
            print(f"  {candidate.name}", file=sys.stderr)


def _print_artifact_checksum(
    candidate: DownloadCandidate,
    actual_sha256: str,
    *,
    indent: str = "",
) -> None:
    if candidate.sha256:
        status = "verified against the published checksum"
    else:
        status = "calculated locally; no published checksum was provided"
    print(f"{indent}SHA-256: {actual_sha256} ({status})")


def _match_plugins(selector: str, plugins: Mapping[str, Plugin]) -> list[Plugin]:
    """Match an ID or plugin name by exact title, prefix, then substring."""
    selector = selector.strip()
    if not selector:
        return []
    plugin_by_id = plugins.get(selector)
    if plugin_by_id is not None:
        return [plugin_by_id]

    query = " ".join(selector.casefold().split())

    def sort(matches: Sequence[Plugin]) -> list[Plugin]:
        return sorted(
            matches,
            key=lambda plugin: (plugin.title.casefold(), plugin.plugin_id),
        )

    named_plugins = [plugin for plugin in plugins.values() if plugin.title]
    exact = [
        plugin for plugin in named_plugins if " ".join(plugin.title.casefold().split()) == query
    ]
    if exact:
        return sort(exact)

    starts_with = [
        plugin
        for plugin in named_plugins
        if " ".join(plugin.title.casefold().split()).startswith(query)
    ]
    if starts_with:
        return sort(starts_with)

    contains = [
        plugin for plugin in named_plugins if query in " ".join(plugin.title.casefold().split())
    ]
    return sort(contains)


def _choose_plugin(
    matches: Sequence[Plugin],
    input_fn: Callable[[str], str],
    selector: str = "",
    interactive: bool | None = None,
) -> Plugin | None:
    """Return a sole match or prompt once when several names match."""
    if len(matches) == 1:
        return matches[0]
    if not matches:
        return None
    if interactive is None:
        interactive = sys.stdin.isatty() if input_fn is input else True
    if not interactive:
        raise AmbiguousPluginError(selector or "(unspecified)", list(matches))

    print("Multiple plugins match:")
    for index, plugin in enumerate(matches, start=1):
        print(f"  {index}. {plugin.title or '(untitled)'} (ID {plugin.plugin_id})")
    try:
        answer = input_fn("Select a plugin by number: ").strip()
    except EOFError:
        answer = ""
    if answer.isdecimal():
        selection = int(answer)
        if 1 <= selection <= len(matches):
            return matches[selection - 1]
    print("No valid plugin selection was made.", file=sys.stderr)
    return None
