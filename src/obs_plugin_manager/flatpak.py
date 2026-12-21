"""Read-only discovery of OBS Studio Flatpak plugin extensions."""

from __future__ import annotations

import re
import shlex
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

from obs_plugin_manager.errors import FlatpakError

_EXTENSION_ID = re.compile(r"^com\.obsproject\.Studio\.Plugin\.[A-Za-z0-9][A-Za-z0-9.-]*$")
_ARCHITECTURE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SUPPORTED_BRANCHES = {"stable", "test"}
Runner = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True, slots=True)
class FlatpakExtension:
    """An OBS Flatpak runtime extension visible in a configured remote."""

    extension_id: str
    architecture: str
    branch: str
    remote: str
    scope: str

    @property
    def ref(self) -> str:
        return f"runtime/{self.extension_id}/{self.architecture}/{self.branch}"

    @property
    def install_command(self) -> str:
        return shlex.join(["flatpak", "install", f"--{self.scope}", self.remote, self.ref])


def parse_extension_ref(
    ref: str,
    *,
    remote: str,
    scope: str,
) -> FlatpakExtension | None:
    """Parse only OBS plugin refs that the current OBS Flatpak extension point accepts."""
    parts = ref.strip().split("/")
    if len(parts) != 4 or parts[0] != "runtime":
        return None
    _, extension_id, architecture, branch = parts
    if (
        not _EXTENSION_ID.fullmatch(extension_id)
        or not _ARCHITECTURE.fullmatch(architecture)
        or branch not in _SUPPORTED_BRANCHES
        or scope not in {"system", "user"}
    ):
        return None
    return FlatpakExtension(extension_id, architecture, branch, remote, scope)


class FlatpakExtensionDiscovery:
    """List matching OBS plugin extension refs without installing or launching them."""

    def __init__(self, runner: Runner | None = None, timeout: float = 20.0) -> None:
        if timeout <= 0:
            raise ValueError("Flatpak discovery timeout must be greater than zero.")
        self.runner = runner or subprocess.run
        self.timeout = timeout

    def discover(
        self,
        query: str | None = None,
        *,
        remote: str = "flathub",
        scope: str = "both",
    ) -> list[FlatpakExtension]:
        if scope not in {"system", "user", "both"}:
            raise FlatpakError("Flatpak installation scope must be system, user, or both.")
        if not remote or remote.startswith("-") or any(character.isspace() for character in remote):
            raise FlatpakError("Flatpak remote must be a valid configured remote name.")

        scopes = ("system", "user") if scope == "both" else (scope,)
        extensions: dict[tuple[str, str, str, str], FlatpakExtension] = {}
        failures: list[str] = []
        successful_scopes = 0
        for selected_scope in scopes:
            arguments = [
                "flatpak",
                "remote-ls",
                "--runtime",
                "--columns=ref",
                "--arch=*",
            ]
            arguments.append("--user" if selected_scope == "user" else "--system")
            arguments.append(remote)
            try:
                result = self.runner(
                    arguments,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout,
                )
            except subprocess.TimeoutExpired as exc:
                raise FlatpakError(
                    f"Timed out while listing OBS plugin extensions from {remote!r}."
                ) from exc
            except OSError as exc:
                raise FlatpakError(
                    f"Could not run the Flatpak CLI; install Flatpak to discover OBS "
                    f"extensions: {exc}"
                ) from exc

            if result.returncode != 0:
                error = (result.stderr or "").strip() or f"exit status {result.returncode}"
                failures.append(f"{selected_scope}: {error}")
                continue
            successful_scopes += 1
            for line in (result.stdout or "").splitlines():
                extension = parse_extension_ref(line, remote=remote, scope=selected_scope)
                if extension is None:
                    continue
                if query and query.casefold() not in extension.extension_id.casefold():
                    continue
                key = (
                    extension.extension_id,
                    extension.architecture,
                    extension.branch,
                    extension.scope,
                )
                extensions[key] = extension

        if not successful_scopes:
            detail = "; ".join(failures)
            raise FlatpakError(
                f"No Flatpak OBS plugin extensions could be listed from {remote!r}. {detail}"
            )
        return sorted(
            extensions.values(),
            key=lambda extension: (
                extension.extension_id.casefold(),
                extension.architecture.casefold(),
                extension.branch,
                extension.scope,
            ),
        )
