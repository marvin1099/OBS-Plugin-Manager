"""HTML parsing for the OBS Project plugin resource listing."""

from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin

from obs_plugin_manager.models import Plugin, PluginDetails

_RESOURCE_ID = re.compile(r"(?:^|\s)(?:resource|js-resourceListItem)-(\d+)(?:\s|$)")
_NUMBER = re.compile(r"([\d][\d,.]*)\s*([kmb])?", re.IGNORECASE)
_STAR_VALUE = re.compile(r"\d+(?:\.\d+)?")


@dataclass(frozen=True, slots=True)
class ParsedPluginPage:
    """Plugins and pagination metadata parsed from one forum page."""

    plugins: dict[str, Plugin]
    last_page: int


class _PluginListingParser(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.plugins: dict[str, Plugin] = {}
        self.last_page = 1
        self._plugin_id: str | None = None
        self._plugin_data: dict[str, object] | None = None
        self._div_depth = 0
        self._title_active = False
        self._description_depth: int | None = None
        self._downloads_active = False
        self._title_parts: list[str] = []
        self._description_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        classes = set((attributes.get("class") or "").split())

        if tag == "input" and "js-pageJumpPage" in classes:
            max_page = attributes.get("max") or ""
            if max_page.isdecimal():
                self.last_page = max(1, int(max_page))

        if tag == "div" and self._plugin_data is None and "structItem--resource" in classes:
            match = _RESOURCE_ID.search(attributes.get("class") or "")
            if match is None:
                return
            self._start_plugin(match.group(1), attributes.get("data-author") or "")
            return

        if self._plugin_data is None:
            return

        if tag == "div":
            self._div_depth += 1
            if "structItem-resourceTagLine" in classes:
                self._description_depth = self._div_depth

        if tag == "a" and "data-tp-primary" in attributes and attributes.get("href"):
            assert self._plugin_data is not None
            self._plugin_data["url"] = urljoin(self.base_url, attributes["href"] or "")
            self._title_active = True

        if tag == "time":
            timestamp = self._parse_timestamp(attributes.get("data-time"))
            if timestamp is not None:
                assert self._plugin_data is not None
                if self._plugin_data["uploaded_at"] is None:
                    self._plugin_data["uploaded_at"] = timestamp
                self._plugin_data["updated_at"] = timestamp

        if tag == "span" and "ratingStars--larger" in classes:
            match = _STAR_VALUE.search(attributes.get("title") or "")
            if match is not None:
                assert self._plugin_data is not None
                self._plugin_data["stars"] = float(match.group())

        if tag == "dl" and "structItem-metaItem--downloads" in classes:
            self._downloads_active = True

    def handle_endtag(self, tag: str) -> None:
        if self._plugin_data is None:
            return

        if tag == "a" and self._title_active:
            self._title_active = False
        if tag == "dl":
            self._downloads_active = False
        if tag == "div":
            if self._description_depth == self._div_depth:
                self._description_depth = None
            self._div_depth -= 1
            if self._div_depth <= 0:
                self._finish_plugin()

    def handle_data(self, data: str) -> None:
        if self._plugin_data is None:
            return
        text = data.strip()
        if not text:
            return

        if self._title_active:
            self._title_parts.append(text)
        if self._description_depth is not None:
            self._description_parts.append(text)
        if self._downloads_active:
            count = self._parse_download_count(text)
            if count is not None:
                self._plugin_data["downloads"] = count

    def close(self) -> None:
        super().close()
        if self._plugin_data is not None:
            self._finish_plugin()

    def _start_plugin(self, plugin_id: str, author: str) -> None:
        self._plugin_id = plugin_id
        self._plugin_data = {
            "title": "",
            "url": "",
            "author": author,
            "description": "",
            "uploaded_at": None,
            "updated_at": None,
            "stars": None,
            "downloads": None,
        }
        self._div_depth = 1
        self._title_active = False
        self._description_depth = None
        self._downloads_active = False
        self._title_parts = []
        self._description_parts = []

    def _finish_plugin(self) -> None:
        if self._plugin_id is None or self._plugin_data is None:
            return
        self._plugin_data["title"] = " ".join(self._title_parts)
        self._plugin_data["description"] = " ".join(self._description_parts)
        self.plugins[self._plugin_id] = Plugin.from_mapping(self._plugin_id, self._plugin_data)
        self._plugin_id = None
        self._plugin_data = None
        self._div_depth = 0
        self._title_active = False
        self._description_depth = None
        self._downloads_active = False

    @staticmethod
    def _parse_timestamp(value: str | None) -> int | None:
        try:
            return int(value) if value is not None else None
        except ValueError:
            return None

    @staticmethod
    def _parse_download_count(value: str) -> int | None:
        match = _NUMBER.search(value)
        if match is None:
            return None
        try:
            number = float(match.group(1).replace(",", ""))
        except ValueError:
            return None
        multiplier = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}.get(
            (match.group(2) or "").casefold(), 1
        )
        return int(number * multiplier)


def parse_plugin_page(html: str, base_url: str) -> ParsedPluginPage:
    """Parse one OBS resource-listing page without making a network request."""
    parser = _PluginListingParser(base_url)
    parser.feed(html)
    parser.close()
    return ParsedPluginPage(plugins=parser.plugins, last_page=parser.last_page)


class _PluginDetailsParser(HTMLParser):
    def __init__(self, page_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.page_url = page_url
        self.source_url: str | None = None
        self.download_url: str | None = None
        self.minimum_obs_version: str | None = None
        self.supported_platforms: list[str] = []
        self.bit_versions: list[str] = []
        self._field: str | None = None
        self._list_capture: list[str] | None = None
        self._minimum_parts: list[str] = []
        self._inside_value = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        classes = set((attributes.get("class") or "").split())
        field = attributes.get("data-field")
        if tag == "dl" and field:
            self._field = field
        if tag == "dt" and self._field:
            self._inside_value = False
        if tag == "dd" and self._field:
            self._inside_value = True

        href = attributes.get("href")
        if tag == "a" and href:
            absolute_url = urljoin(self.page_url, href)
            if self._field == "source_code" and self.source_url is None:
                self.source_url = absolute_url
            if (
                "button--cta" in classes
                and "/download" in href.casefold()
                and self.download_url is None
            ):
                self.download_url = absolute_url

        if tag == "li" and self._field in {"supp_platforms", "supp_ver"}:
            self._list_capture = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "li" and self._list_capture is not None:
            value = " ".join(self._list_capture).strip()
            if value:
                target = (
                    self.supported_platforms
                    if self._field == "supp_platforms"
                    else self.bit_versions
                )
                target.append(value)
            self._list_capture = None
        if tag == "dl":
            if self._field == "min_studio_ver":
                value = " ".join(self._minimum_parts).strip()
                self.minimum_obs_version = value or None
                self._minimum_parts = []
            self._field = None
            self._inside_value = False
        if tag == "dd":
            self._inside_value = False

    def handle_data(self, data: str) -> None:
        text = data.strip()
        if not text:
            return
        if self._list_capture is not None:
            self._list_capture.append(text)
        elif self._field == "min_studio_ver" and self._inside_value:
            self._minimum_parts.append(text)


def parse_plugin_details(html: str, page_url: str) -> PluginDetails:
    """Extract source links, download links, and platform metadata from a resource page."""
    parser = _PluginDetailsParser(page_url)
    parser.feed(html)
    parser.close()
    return PluginDetails(
        source_url=parser.source_url,
        download_url=parser.download_url,
        supported_platforms=tuple(parser.supported_platforms),
        minimum_obs_version=parser.minimum_obs_version,
        bit_versions=tuple(parser.bit_versions),
    )
