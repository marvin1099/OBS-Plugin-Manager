"""Catalog fetching, caching, and search operations."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from time import time
from typing import Protocol
from urllib.error import URLError
from urllib.request import Request, urlopen

from obs_plugin_manager.errors import CatalogFetchError
from obs_plugin_manager.forum import parse_plugin_details, parse_plugin_page
from obs_plugin_manager.models import Plugin, PluginDetails
from obs_plugin_manager.storage import CatalogSnapshot, CatalogStore

DEFAULT_FORUM_URL = "https://obsproject.com"
DEFAULT_PLUGIN_LIST_PATH = "/forum/plugins/?page="
CATALOG_TTL_SECONDS = 60 * 60
MIN_CATALOG_BASELINE = 20
MIN_CATALOG_RETAINED_FRACTION = 0.5
SORT_FIELDS = {
    "id": "plugin_id",
    "title": "title",
    "author": "author",
    "updated": "updated_at",
    "uploaded": "uploaded_at",
    "stars": "stars",
    "downloads": "downloads",
}
Fetcher = Callable[[str, float], bytes]


class CatalogSource(Protocol):
    """Interface for an object that can fetch a complete plugin catalog."""

    def fetch_catalog(self) -> dict[str, Plugin]: ...


class ForumGateway(CatalogSource, Protocol):
    """Forum operations needed by catalog and download commands."""

    def fetch_plugin_details(self, plugin: Plugin) -> PluginDetails: ...


def _fetch_url(url: str, timeout: float) -> bytes:
    request = Request(url, headers={"User-Agent": "obs-plugin-manager/0.1"})
    with urlopen(request, timeout=timeout) as response:
        return response.read()


class ForumClient:
    """Fetch plugin pages from the OBS Project resource forum."""

    def __init__(
        self,
        base_url: str = DEFAULT_FORUM_URL,
        page_path: str = DEFAULT_PLUGIN_LIST_PATH,
        timeout: float = 20.0,
        max_pages: int = 100,
        fetcher: Fetcher | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.page_path = page_path if page_path.startswith("/") else f"/{page_path}"
        self.timeout = timeout
        self.max_pages = max_pages
        self.fetcher = fetcher or _fetch_url

    def fetch_catalog(self) -> dict[str, Plugin]:
        """Fetch all currently indexed plugin pages."""
        plugins: dict[str, Plugin] = {}
        last_page = 1
        page_number = 1

        while page_number <= last_page:
            if page_number > self.max_pages:
                raise CatalogFetchError(
                    f"Forum reported more than the configured {self.max_pages} pages."
                )
            url = f"{self.base_url}{self.page_path}{page_number}"
            try:
                html = self.fetcher(url, self.timeout).decode("utf-8", errors="replace")
            except (OSError, URLError, TimeoutError, ValueError) as exc:
                raise CatalogFetchError(f"Could not fetch forum page {url}: {exc}") from exc

            parsed = parse_plugin_page(html, self.base_url)
            plugins.update(parsed.plugins)
            last_page = max(last_page, parsed.last_page)
            page_number += 1

        return plugins

    def fetch_plugin_details(self, plugin: Plugin) -> PluginDetails:
        """Fetch download metadata from one plugin's forum resource page."""
        if not plugin.url:
            raise CatalogFetchError(f"Plugin {plugin.plugin_id} has no OBS forum URL.")
        try:
            html = self.fetcher(plugin.url, self.timeout).decode("utf-8", errors="replace")
        except (OSError, URLError, TimeoutError, ValueError) as exc:
            raise CatalogFetchError(
                f"Could not fetch plugin details from {plugin.url}: {exc}"
            ) from exc
        return parse_plugin_details(html, plugin.url)


class CatalogService:
    """Coordinate catalog refreshes and local search."""

    def __init__(
        self,
        store: CatalogStore,
        forum: CatalogSource,
        clock: Callable[[], float] = time,
        auto_refresh: bool = False,
        ttl_seconds: int = CATALOG_TTL_SECONDS,
    ) -> None:
        self.store = store
        self.forum = forum
        self.clock = clock
        self.auto_refresh = auto_refresh
        self.ttl_seconds = ttl_seconds
        self.warning: str | None = None

    def get_catalog(self, force_refresh: bool = False) -> CatalogSnapshot:
        snapshot = self.store.load()
        self.warning = None
        age = int(self.clock()) - snapshot.updated_at
        stale = (
            not snapshot.plugins or snapshot.updated_at <= 0 or age < 0 or age >= self.ttl_seconds
        )
        if not force_refresh and (not self.auto_refresh or not stale):
            return snapshot
        try:
            return self.refresh()
        except CatalogFetchError as exc:
            if snapshot.plugins and not force_refresh:
                self.warning = f"Could not refresh the catalog; using cached results: {exc}"
                return snapshot
            raise

    def refresh(self) -> CatalogSnapshot:
        previous = self.store.load()
        plugins = self.forum.fetch_catalog()
        if not plugins:
            raise CatalogFetchError(
                "The OBS plugin catalog returned no plugins; the previous cache was preserved."
            )
        previous_count = len(previous.plugins)
        if (
            previous_count >= MIN_CATALOG_BASELINE
            and len(plugins) < previous_count * MIN_CATALOG_RETAINED_FRACTION
        ):
            raise CatalogFetchError(
                f"The catalog refresh returned only {len(plugins)} plugins, down from "
                f"{previous_count}; the result looks incomplete, so the previous cache was "
                "preserved."
            )
        snapshot = CatalogSnapshot(plugins=plugins, updated_at=int(self.clock()))
        self.store.save(snapshot)
        return snapshot

    def list_plugins(
        self,
        sort_by: str = "updated",
        descending: bool = True,
        force_refresh: bool = False,
    ) -> list[Plugin]:
        snapshot = self.get_catalog(force_refresh=force_refresh)
        return self._sort(snapshot.plugins.values(), sort_by, descending)

    def search(
        self,
        terms: Sequence[str],
        sort_by: str = "updated",
        descending: bool = True,
        force_refresh: bool = False,
    ) -> list[Plugin]:
        normalized_terms = [term.casefold() for term in terms if term.strip()]
        snapshot = self.get_catalog(force_refresh=force_refresh)
        matches = (
            plugin
            for plugin in snapshot.plugins.values()
            if all(term in plugin.searchable_text() for term in normalized_terms)
        )
        return self._sort(matches, sort_by, descending)

    @staticmethod
    def _sort(
        plugins: Iterable[Plugin],
        sort_by: str,
        descending: bool,
    ) -> list[Plugin]:
        field = SORT_FIELDS.get(sort_by)
        if field is None:
            raise ValueError(f"Unsupported sort field: {sort_by}")

        def sort_key(plugin: Plugin) -> tuple[bool, object]:
            value = getattr(plugin, field)
            return value is not None, value if value is not None else ""

        return sorted(plugins, key=sort_key, reverse=descending)
