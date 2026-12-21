"""Domain models used by the catalog and command-line interface."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


def _optional_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _optional_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _string(value: Any) -> str:
    return value if isinstance(value, str) else ""


@dataclass(frozen=True, slots=True)
class Plugin:
    """A single plugin listed in the OBS resource catalog."""

    plugin_id: str
    title: str
    url: str
    author: str = ""
    description: str = ""
    uploaded_at: int | None = None
    updated_at: int | None = None
    stars: float | None = None
    downloads: int | None = None

    @classmethod
    def from_mapping(cls, plugin_id: str, value: Mapping[str, Any]) -> Plugin:
        """Build a plugin from either the new cache shape or the legacy cache shape."""
        return cls(
            plugin_id=str(plugin_id),
            title=_string(value.get("title") or value.get("name")),
            url=_string(value.get("url")),
            author=_string(value.get("author")),
            description=_string(value.get("description")),
            uploaded_at=_optional_int(value.get("uploaded_at", value.get("uploaded"))),
            updated_at=_optional_int(value.get("updated_at", value.get("updated"))),
            stars=_optional_float(value.get("stars")),
            downloads=_optional_int(value.get("downloads")),
        )

    def to_mapping(self) -> dict[str, str | int | float | None]:
        """Return a JSON-compatible representation."""
        return {
            "title": self.title,
            "url": self.url,
            "author": self.author,
            "description": self.description,
            "uploaded_at": self.uploaded_at,
            "updated_at": self.updated_at,
            "stars": self.stars,
            "downloads": self.downloads,
        }

    def searchable_text(self) -> str:
        """Return the searchable fields in a normalized form."""
        return " ".join(
            (
                self.plugin_id,
                self.title,
                self.url,
                self.author,
                self.description,
            )
        ).casefold()


@dataclass(frozen=True, slots=True)
class PluginDetails:
    """Download-related metadata from a plugin's OBS forum resource page."""

    source_url: str | None = None
    download_url: str | None = None
    supported_platforms: tuple[str, ...] = ()
    minimum_obs_version: str | None = None
    bit_versions: tuple[str, ...] = ()
    maximum_obs_version: str | None = None
    architectures: tuple[str, ...] = ()
    targets: tuple[str, ...] = ()
    flatpak_extension_id: str | None = None
    flatpak_branch: str | None = None
