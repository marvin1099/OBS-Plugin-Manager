"""Application-specific exceptions."""


class OBSPluginManagerError(Exception):
    """Base class for expected application errors."""


class CatalogFetchError(OBSPluginManagerError):
    """Raised when the OBS plugin catalog cannot be fetched."""


class CatalogStoreError(OBSPluginManagerError):
    """Raised when the local catalog cache cannot be read or written."""


class InstallManifestError(OBSPluginManagerError):
    """Raised when the installed-plugin manifest cannot be read or written."""


class AmbiguousPluginError(OBSPluginManagerError):
    """Raised when a non-interactive plugin selector matches several plugins."""

    def __init__(self, selector: str, candidates: list[object]) -> None:
        self.selector = selector
        self.candidates = tuple(candidates)
        choices = ", ".join(
            f"{getattr(plugin, 'title', '')} (ID: {getattr(plugin, 'plugin_id', '')})"
            for plugin in candidates
        )
        super().__init__(
            f"{selector!r} matches multiple plugins; use a plugin ID to select one: {choices}"
        )


class DownloadError(OBSPluginManagerError):
    """Base class for download and rule configuration errors."""


class DownloadRulesError(DownloadError):
    """Raised when download rules cannot be loaded or validated."""


class DownloadResolutionError(DownloadError):
    """Raised when no suitable plugin artifact can be resolved."""


class FlatpakError(DownloadError):
    """Raised when Flatpak extension discovery cannot be completed."""


class ArtifactDownloadError(DownloadError):
    """Raised when a resolved artifact cannot be safely downloaded."""


class InstallError(DownloadError):
    """Raised when a plugin package cannot be safely installed or managed."""
