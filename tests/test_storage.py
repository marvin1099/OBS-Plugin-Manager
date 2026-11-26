import json
from pathlib import Path

import pytest

from obs_plugin_manager.errors import CatalogStoreError
from obs_plugin_manager.models import Plugin
from obs_plugin_manager.storage import CatalogSnapshot, CatalogStore


def test_store_round_trip_preserves_unrelated_settings(tmp_path: Path) -> None:
    path = tmp_path / "config" / "manager.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"plugin_forum_url": "https://custom.example"}), encoding="utf-8")
    store = CatalogStore(path)
    snapshot = CatalogSnapshot(
        plugins={"7": Plugin("7", "Test", "https://example.test/7", stars=4.0)},
        updated_at=99,
    )

    store.save(snapshot)

    assert store.load() == snapshot
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["plugin_forum_url"] == "https://custom.example"
    assert document["schema_version"] == 1


def test_store_reads_legacy_cache_shape(tmp_path: Path) -> None:
    path = tmp_path / "legacy.json"
    path.write_text(
        json.dumps(
            {
                "plugin_cache_time": 123,
                "online_cached_plugins": {
                    "42": {
                        "title": "Legacy plugin",
                        "url": "https://example.test/42",
                        "uploaded": 10,
                        "updated": 20,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    snapshot = CatalogStore(path).load()

    assert snapshot.updated_at == 123
    assert snapshot.plugins["42"].uploaded_at == 10
    assert snapshot.plugins["42"].updated_at == 20


def test_store_rejects_invalid_json(tmp_path: Path) -> None:
    path = tmp_path / "broken.json"
    path.write_text("{broken", encoding="utf-8")

    with pytest.raises(CatalogStoreError, match="Could not read catalog cache"):
        CatalogStore(path).load()
