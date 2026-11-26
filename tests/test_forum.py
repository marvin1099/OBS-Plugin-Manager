from pathlib import Path

from obs_plugin_manager.forum import parse_plugin_details, parse_plugin_page

FIXTURES = Path(__file__).parent / "fixtures"


def test_parse_plugin_page_extracts_listing_fields() -> None:
    html = (FIXTURES / "plugins-page-1.html").read_text(encoding="utf-8")

    page = parse_plugin_page(html, "https://obsproject.com")

    assert page.last_page == 2
    assert list(page.plugins) == ["123"]
    plugin = page.plugins["123"]
    assert plugin.title == "Example Plugin"
    assert plugin.url == "https://obsproject.com/forum/resources/example-plugin.123/"
    assert plugin.author == "Ada"
    assert plugin.description == "Capture helpers for OBS."
    assert plugin.uploaded_at == 100
    assert plugin.updated_at == 200
    assert plugin.stars == 4.5
    assert plugin.downloads == 1234


def test_parse_current_obs_resource_card_class() -> None:
    html = """
    <div class="structItem structItem--resource js-inlineModContainer
                js-resourceListItem-2479" data-author="Ada">
      <div class="structItem-title">
        <a href="/forum/resources/current-plugin.2479/" data-tp-primary>
          Current Plugin
        </a>
      </div>
      <div class="structItem-resourceTagLine">A current resource card.</div>
    </div>
    """

    parsed = parse_plugin_page(html, "https://obsproject.com")

    assert parsed.plugins["2479"].title == "Current Plugin"
    assert parsed.plugins["2479"].author == "Ada"
    assert parsed.plugins["2479"].url == (
        "https://obsproject.com/forum/resources/current-plugin.2479/"
    )


def test_parse_plugin_page_handles_missing_optional_fields() -> None:
    html = (FIXTURES / "plugins-page-2.html").read_text(encoding="utf-8")

    page = parse_plugin_page(html, "https://obsproject.com")

    plugin = page.plugins["456"]
    assert plugin.title == "Scene Helper"
    assert plugin.author == "Lin"
    assert plugin.uploaded_at == 300
    assert plugin.updated_at == 300
    assert plugin.stars is None
    assert plugin.downloads is None


def test_parse_plugin_details_extracts_source_download_and_platforms() -> None:
    html = (FIXTURES / "plugin-details.html").read_text(encoding="utf-8")

    details = parse_plugin_details(
        html,
        "https://obsproject.com/forum/resources/example.123/",
    )

    assert details.source_url == "https://github.com/example/plugin"
    assert details.download_url == "https://obsproject.com/forum/resources/example.123/download"
    assert details.minimum_obs_version == "31.1.1"
    assert details.supported_platforms == ("Windows", "macOS", "Linux")
    assert details.bit_versions == ("64-bit",)
