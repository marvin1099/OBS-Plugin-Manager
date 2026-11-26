from pathlib import Path

from obs_plugin_manager.catalog import CATALOG_TTL_SECONDS, CatalogService, ForumClient
from obs_plugin_manager.errors import CatalogFetchError
from obs_plugin_manager.models import Plugin
from obs_plugin_manager.storage import CatalogSnapshot, CatalogStore

FIXTURES = Path(__file__).parent / "fixtures"


def test_forum_client_fetches_all_pages() -> None:
    pages = {
        1: (FIXTURES / "plugins-page-1.html").read_bytes(),
        2: (FIXTURES / "plugins-page-2.html").read_bytes(),
    }
    requested_urls: list[str] = []

    def fetcher(url: str, timeout: float) -> bytes:
        requested_urls.append(url)
        page_number = int(url.rsplit("=", maxsplit=1)[1])
        return pages[page_number]

    client = ForumClient(fetcher=fetcher)

    catalog = client.fetch_catalog()

    assert set(catalog) == {"123", "456"}
    assert requested_urls == [
        "https://obsproject.com/forum/plugins/?page=1",
        "https://obsproject.com/forum/plugins/?page=2",
    ]


def test_service_refresh_caches_catalog(tmp_path: Path) -> None:
    plugin = Plugin("123", "Example", "https://example.test/plugin")

    class FakeForum:
        def fetch_catalog(self) -> dict[str, Plugin]:
            return {plugin.plugin_id: plugin}

    service = CatalogService(
        CatalogStore(tmp_path / "catalog.json"),
        FakeForum(),
        clock=lambda: 1234,
    )

    snapshot = service.refresh()

    assert snapshot.updated_at == 1234
    assert service.get_catalog() == snapshot


def test_search_requires_all_terms_and_sorts_results(tmp_path: Path) -> None:
    store = CatalogStore(tmp_path / "catalog.json")
    store.save(
        CatalogSnapshot(
            plugins={
                "1": Plugin("1", "Scene Helper", "https://example.test/1", updated_at=10),
                "2": Plugin("2", "Scene Toolkit", "https://example.test/2", updated_at=20),
                "3": Plugin("3", "Audio Helper", "https://example.test/3", updated_at=30),
            },
            updated_at=40,
        )
    )
    service = CatalogService(store, ForumClient())

    matches = service.search(["scene"])
    combined_matches = service.search(["scene", "helper"])

    assert [plugin.plugin_id for plugin in matches] == ["2", "1"]
    assert [plugin.plugin_id for plugin in combined_matches] == ["1"]


def test_auto_refresh_uses_ttl_and_keeps_last_good_catalog_on_network_failure(
    tmp_path: Path,
) -> None:
    old_plugin = Plugin("1", "Old", "https://example.test/old")
    new_plugin = Plugin("2", "New", "https://example.test/new")
    store = CatalogStore(tmp_path / "catalog.json")
    store.save(
        CatalogSnapshot(
            {"1": old_plugin},
            updated_at=1_000,
        )
    )

    class WorkingForum:
        def fetch_catalog(self) -> dict[str, Plugin]:
            return {"2": new_plugin}

    service = CatalogService(
        store,
        WorkingForum(),
        clock=lambda: 1_000 + CATALOG_TTL_SECONDS + 1,
        auto_refresh=True,
    )

    assert service.get_catalog().plugins == {"2": new_plugin}

    class FailingForum:
        def fetch_catalog(self) -> dict[str, Plugin]:
            raise CatalogFetchError("offline")

    fallback = CatalogService(
        store,
        FailingForum(),
        clock=lambda: 1_000 + 2 * CATALOG_TTL_SECONDS + 1,
        auto_refresh=True,
    )

    assert fallback.get_catalog().plugins == {"2": new_plugin}
    assert "using cached results" in fallback.warning


def test_empty_refresh_does_not_replace_the_existing_catalog(tmp_path: Path) -> None:
    existing = Plugin("1", "Existing", "https://example.test/1")
    store = CatalogStore(tmp_path / "catalog.json")
    previous = CatalogSnapshot({"1": existing}, updated_at=123)
    store.save(previous)

    class EmptyForum:
        def fetch_catalog(self) -> dict[str, Plugin]:
            return {}

    service = CatalogService(store, EmptyForum())

    try:
        service.refresh()
    except CatalogFetchError:
        pass
    else:
        raise AssertionError("empty catalog response should not be cached")

    assert service.get_catalog() == previous


def test_suspiciously_small_refresh_preserves_a_larger_catalog(tmp_path: Path) -> None:
    previous = CatalogSnapshot(
        {
            str(plugin_id): Plugin(
                str(plugin_id),
                f"Plugin {plugin_id}",
                f"https://example.test/{plugin_id}",
            )
            for plugin_id in range(1, 41)
        },
        updated_at=123,
    )
    store = CatalogStore(tmp_path / "catalog.json")
    store.save(previous)

    class PartialForum:
        def fetch_catalog(self) -> dict[str, Plugin]:
            return {
                str(plugin_id): Plugin(
                    str(plugin_id),
                    f"Plugin {plugin_id}",
                    f"https://example.test/{plugin_id}",
                )
                for plugin_id in range(1, 5)
            }

    service = CatalogService(store, PartialForum())

    try:
        service.refresh()
    except CatalogFetchError as exc:
        assert "looks incomplete" in str(exc)
    else:
        raise AssertionError("a suspiciously small catalog should not be cached")

    assert store.load() == previous
