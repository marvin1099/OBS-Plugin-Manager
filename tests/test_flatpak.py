from __future__ import annotations

import subprocess

import pytest

from obs_plugin_manager.errors import FlatpakError
from obs_plugin_manager.flatpak import FlatpakExtensionDiscovery, parse_extension_ref


def test_parse_flatpak_obs_extension_ref() -> None:
    extension = parse_extension_ref(
        "runtime/com.obsproject.Studio.Plugin.MoveTransition/x86_64/stable",
        remote="flathub",
        scope="user",
    )

    assert extension is not None
    assert extension.extension_id == "com.obsproject.Studio.Plugin.MoveTransition"
    assert extension.architecture == "x86_64"
    assert extension.branch == "stable"
    assert extension.scope == "user"
    assert extension.install_command == (
        "flatpak install --user flathub "
        "runtime/com.obsproject.Studio.Plugin.MoveTransition/x86_64/stable"
    )


@pytest.mark.parametrize(
    "ref",
    [
        "app/com.obsproject.Studio.Plugin.MoveTransition/x86_64/stable",
        "runtime/org.example.Plugin.MoveTransition/x86_64/stable",
        "runtime/com.obsproject.Studio.Plugin.MoveTransition/x86_64/beta",
        "runtime/com.obsproject.Studio.Plugin.MoveTransition/x86_64",
    ],
)
def test_parse_flatpak_ref_rejects_non_obs_or_unsupported_refs(ref: str) -> None:
    assert parse_extension_ref(ref, remote="flathub", scope="system") is None


def test_discovery_lists_extensions_from_both_installation_scopes() -> None:
    calls: list[list[str]] = []

    def runner(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if "--user" in args:
            output = (
                "runtime/com.obsproject.Studio.Plugin.MoveTransition/x86_64/stable\n"
                "runtime/com.obsproject.Studio.Plugin.TestExtension/x86_64/test\n"
            )
        else:
            output = (
                "runtime/com.obsproject.Studio.Plugin.MoveTransition/aarch64/stable\n"
                "runtime/org.example.Plugin.NotOBS/x86_64/stable\n"
            )
        return subprocess.CompletedProcess(args, 0, stdout=output, stderr="")

    extensions = FlatpakExtensionDiscovery(runner=runner).discover(
        query="move", remote="flathub", scope="both"
    )

    assert [(item.architecture, item.scope) for item in extensions] == [
        ("aarch64", "system"),
        ("x86_64", "user"),
    ]
    assert len(calls) == 2
    assert all("--runtime" in call and "--arch=*" in call for call in calls)


def test_discovery_reports_missing_remote_or_flatpak_binary() -> None:
    def runner(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="No such remote")

    with pytest.raises(FlatpakError, match="No Flatpak OBS plugin extensions"):
        FlatpakExtensionDiscovery(runner=runner).discover(scope="system")

    def missing_binary(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("flatpak")

    with pytest.raises(FlatpakError, match="Flatpak CLI"):
        FlatpakExtensionDiscovery(runner=missing_binary).discover(scope="system")


def test_discovery_bounds_remote_listing_and_rejects_option_like_remote() -> None:
    def timeout(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert kwargs["timeout"] == 2.5
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    with pytest.raises(FlatpakError, match="Timed out"):
        FlatpakExtensionDiscovery(runner=timeout, timeout=2.5).discover(scope="system")

    with pytest.raises(FlatpakError, match="valid configured remote"):
        FlatpakExtensionDiscovery().discover(remote="--help", scope="system")
