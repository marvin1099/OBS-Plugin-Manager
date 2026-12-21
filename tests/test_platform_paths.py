from pathlib import Path

from obs_plugin_manager.installer import default_plugin_directory


def test_default_linux_plugin_directory_uses_xdg_config_home(monkeypatch, tmp_path: Path) -> None:
    config_home = tmp_path / "custom-config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))

    assert default_plugin_directory("Linux") == config_home / "obs-studio/plugins"


def test_default_linux_plugin_directory_falls_back_when_xdg_config_home_is_empty(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", "")

    assert default_plugin_directory("Linux") == tmp_path / ".config/obs-studio/plugins"
