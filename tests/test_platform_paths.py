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
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    assert default_plugin_directory("Linux") == tmp_path / ".config/obs-studio/plugins"


def test_default_windows_plugin_directory_uses_programdata(monkeypatch, tmp_path: Path) -> None:
    program_data = tmp_path / "ProgramData"
    monkeypatch.delenv("OBS_PLUGINS_PATH", raising=False)
    monkeypatch.setenv("PROGRAMDATA", str(program_data))

    assert default_plugin_directory("Windows") == program_data / "obs-studio/plugins"


def test_default_windows_plugin_directory_respects_obs_plugins_path(
    monkeypatch,
    tmp_path: Path,
) -> None:
    plugin_path = tmp_path / "user-obs-plugins"
    monkeypatch.setenv("OBS_PLUGINS_PATH", str(plugin_path))
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path / "ProgramData"))

    assert default_plugin_directory("Windows") == plugin_path


def test_default_macos_plugin_directory_uses_user_application_support(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("OBS_PLUGINS_PATH", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    assert default_plugin_directory("Darwin") == (
        tmp_path / "Library/Application Support/obs-studio/plugins"
    )


def test_default_macos_plugin_directory_respects_obs_plugins_path(
    monkeypatch,
    tmp_path: Path,
) -> None:
    plugin_path = tmp_path / "custom-obs-plugin-root"
    monkeypatch.setenv("OBS_PLUGINS_PATH", str(plugin_path))

    assert default_plugin_directory("Darwin") == plugin_path
