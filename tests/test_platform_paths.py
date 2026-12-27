from pathlib import Path

from obs_plugin_manager.installer import default_linux_plugin_layout, default_plugin_directory


def test_default_linux_plugin_directory_uses_xdg_data_home(monkeypatch, tmp_path: Path) -> None:
    data_home = tmp_path / "custom-data"
    monkeypatch.delenv("OBS_PLUGINS_PATH", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))

    assert default_plugin_directory("Linux") == data_home / "obs-studio/plugins"


def test_default_linux_flatpak_target_uses_obs_flatpak_data(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("OBS_PLUGINS_PATH", raising=False)

    plugin_root = default_plugin_directory("Linux", target="flatpak")
    assert plugin_root == (tmp_path / ".var/app/com.obsproject.Studio/data/obs-studio/plugins")
    assert default_linux_plugin_layout(plugin_root, "Linux") == "current"


def test_flatpak_target_respects_explicit_plugin_path(monkeypatch, tmp_path: Path) -> None:
    plugin_path = tmp_path / "custom-flatpak-plugins"
    monkeypatch.setenv("OBS_PLUGINS_PATH", str(plugin_path))

    assert default_plugin_directory("Linux", target="flatpak") == plugin_path


def test_flatpak_target_is_linux_only() -> None:
    import pytest

    from obs_plugin_manager.errors import InstallError

    with pytest.raises(InstallError, match="only available on Linux"):
        default_plugin_directory("Windows", target="flatpak")


def test_default_linux_plugin_directory_falls_back_to_xdg_data_home_when_empty(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OBS_PLUGINS_PATH", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", "")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    assert default_plugin_directory("Linux") == tmp_path / ".local/share/obs-studio/plugins"


def test_default_linux_plugin_directory_respects_obs_plugins_path(
    monkeypatch,
    tmp_path: Path,
) -> None:
    plugin_path = tmp_path / "custom-obs-plugin-root"
    monkeypatch.setenv("OBS_PLUGINS_PATH", str(plugin_path))

    assert default_plugin_directory("Linux") == plugin_path


def test_default_linux_plugin_directory_keeps_existing_manager_legacy_root(
    monkeypatch,
    tmp_path: Path,
) -> None:
    data_home = tmp_path / "data"
    config_home = tmp_path / "config"
    legacy_root = config_home / "obs-studio/plugins"
    legacy_root.mkdir(parents=True)
    (legacy_root / ".obs-plugin-manager.json").write_text("{}", encoding="utf-8")
    current_root = data_home / "obs-studio/plugins"
    current_root.mkdir(parents=True)
    (current_root / ".obs-plugin-manager.json").write_text("{}", encoding="utf-8")
    monkeypatch.delenv("OBS_PLUGINS_PATH", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))

    assert default_plugin_directory("Linux") == legacy_root


def test_default_linux_plugin_layout_uses_current_for_standard_data_root(
    monkeypatch,
    tmp_path: Path,
) -> None:
    data_home = tmp_path / "data"
    monkeypatch.delenv("OBS_PLUGINS_PATH", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))

    assert default_linux_plugin_layout(data_home / "obs-studio/plugins", "Linux") == "current"


def test_default_linux_plugin_layout_preserves_custom_root_as_current(
    monkeypatch,
    tmp_path: Path,
) -> None:
    plugin_root = tmp_path / "custom-obs-plugin-root"
    monkeypatch.setenv("OBS_PLUGINS_PATH", str(plugin_root))

    assert default_linux_plugin_layout(plugin_root, "Linux") == "current"
    assert default_linux_plugin_layout(tmp_path / "explicit-root", "Linux") == "legacy"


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
