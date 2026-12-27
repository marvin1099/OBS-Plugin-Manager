# OBS Plugin Manager

Find OBS Studio plugins, download compatible release files, and manage installations from the
command line.

## Platform support

Installing, updating, and uninstalling support native Linux, Windows, and macOS OBS plugin layouts.
Windows and macOS layouts target the documented OBS 33.0.3 plugin paths. Portable Windows OBS roots
are not auto-detected. Flatpak extension discovery is read-only and separate from native plugin
installation.

The manager does not launch OBS or execute plugin binaries. PE and Mach-O checks only inspect binary
headers for architecture; they do not prove OBS API compatibility, code-signing trust, or runtime
behavior.

## Quick start

Requires Python 3.10 or newer and [uv](https://docs.astral.sh/uv/). From a source checkout:

```bash
uv sync
uv run obs-plugin-manager --help
uv run obs-plugin-manager search audio --sort stars
uv run obs-plugin-manager install "Audio Plugin" --dry-run
```

The dry run shows the proposed install without downloading files or changing your plugin
directory. Review the plan before running `install` without `--dry-run`.

The v0.4.0 release includes a standalone Python zipapp. Download the
[`.pyz` file](https://codeberg.org/marvin1099/OBS-Plugin-Manager/releases/download/v0.4.0/obs_plugin_manager-0.4.0.pyz)
and its [SHA-256 checksum](https://codeberg.org/marvin1099/OBS-Plugin-Manager/releases/download/v0.4.0/obs_plugin_manager-0.4.0.pyz.sha256).
Run it with Python 3.10 or newer:

```bash
python3 obs_plugin_manager-0.4.0.pyz --help
```

The archive includes the manager and its pure-Python RPM parser. Zstandard-compressed RPMs also
require the `zstandard` package in the active Python environment.

## Development

Run the test and style checks with:

```bash
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

Build the standalone zipapp and its SHA-256 sidecar with `uv run python scripts/build_pyz.py`. The
build is deterministic and is also checked in CI.

GitHub Actions runs these checks and builds the package on pushes to the mirrored `main` branch.
Codeberg remains the canonical repository, so mirror CI reports after synchronization rather than
gating a Codeberg merge.

The catalog cache and download-rule settings are stored in the platform's standard user
configuration directory under `obs-plugin-manager/obs-plugin-manager.json`. Catalog commands
refresh stale results automatically (one-hour cache); `--refresh` forces a refresh. If refresh
fails during automatic refresh, the last good catalog is used with a warning. An explicit
`--refresh` reports refresh failures. Pass `--config PATH` before the subcommand to use a different
config file. A refresh that returns an empty or suspiciously small catalog is rejected so a partial
parse does not replace a larger cached catalog.

Common options include `--plugin-dir PATH`, `--state-file PATH`, and `--timeout SECONDS`. Global
options go before the command; lifecycle commands also accept `--plugin-dir` and `--state-file`
after the command.

The cache reader can import the catalog from the previous single-file application's
`online_cached_plugins` entry. Existing unrelated configuration keys are preserved when the new
catalog is saved.

## Downloading

`download` reads the plugin's OBS resource page, detects its source repository, and resolves a
compatible asset. Pass either its forum ID or a quoted plugin name. Name lookup tries an exact
title, then a title prefix, then a substring; if several plugins match at the selected stage, the
CLI asks you to choose one. GitHub repositories use the latest release assets first. If a plugin
only has direct download links, a plugin-specific rule can provide them. When a repository has
several equally suitable artifacts, the command lists them; select one with `--asset FILENAME` (or
a filename glob). The default output is:

```text
<user config directory>/obs-plugin-manager/downloads/<plugin ID>/
```

Use `--output-dir PATH` to choose a different base directory. Downloads require HTTPS, are
streamed to a temporary file, and are renamed into place only after completion. GitHub asset
SHA-256 digests are checked when GitHub publishes one. Direct-download rules can optionally provide
a SHA-256 digest as well. Missing published digests are reported but do not block downloads; a
provided digest that does not match rejects the artifact. Web pages are rejected as downloads.

The `download` command only saves the archive. Use `install` to validate and stage a supported
package in the user plugin directory.

## Installing, updating, and uninstalling

The manager installs packages without running package scripts or plugin binaries. Symlinks, hard
links, and special files in supported archives are rejected rather than materialized.

- **Linux:** defaults to
  `${XDG_DATA_HOME:-~/.local/share}/obs-studio/plugins/<plugin>/<plugin>.so`, the current
  per-user layout in OBS 33.0.3 source. The older
  `${XDG_CONFIG_HOME:-~/.config}/obs-studio/plugins` tree remains supported; if it contains the
  manager's ownership manifest, the manager keeps using that legacy root so existing tracked
  installs remain manageable. Set `OBS_PLUGINS_PATH` or `--plugin-dir` to choose another root and
  `--plugin-layout current|legacy` to override the selected tree layout. ELF headers and RPM
  architecture metadata are checked without executing the binary. Flatpak extensions are not
  installed into this native plugin tree.
- **Flatpak OBS on Linux:** pass `--target flatpak` to install and manage an archive build in
  `~/.var/app/com.obsproject.Studio/data/obs-studio/plugins`, OBS 33's current Flatpak plugin
  directory. The target has its own ownership manifest, so use `--target flatpak` for `installed`,
  `update`, and `uninstall` too. A release
  asset with `flatpak` in its filename is preferred; use `--asset` when a publisher uses another
  naming scheme. This supports regular plugin ZIP/TAR archives built for Flatpak OBS, not
  `.flatpak` or `.flatpakref` installers.
- **Windows:** installs the OBS 33 layout
  `%PROGRAMDATA%\obs-studio\plugins\<name>\<name>.dll` with its `data` directory. Set
  `OBS_PLUGINS_PATH` to use another plugin root. The default is shared and may require write
  permission; the manager does not request elevation. Portable OBS plugin roots are not detected.
- **macOS:** installs a `.plugin` bundle under
  `~/Library/Application Support/obs-studio/plugins`. `OBS_PLUGINS_PATH` can override that root.
  Ownership metadata is kept outside the bundle so the installer does not add files to signed
  bundles. Bundles containing symlinks are rejected.

Windows and macOS layouts are based on OBS 33.0.3 documentation and source; compatibility with
later OBS layouts is not established. PE and Mach-O headers, including packaged nested code
binaries, are checked against the architecture reported by the running Python process. If OBS runs
under Rosetta or another emulation mode, run the manager with a Python interpreter matching the
OBS process architecture; the manager does not inspect or launch OBS. A matching architecture does
not guarantee plugin ABI compatibility, valid signatures, available dependencies, or successful
loading.
Supported Linux archives may contain legacy `bin/64bit` or `obs-plugins` files, current
`obs-modules/plugins` files, or a plugin-named directory. They are normalized to the chosen OBS
layout. Unsupported or mixed layouts fail without replacing an existing install. Debian and RPM
package scripts are never run, and AppImages are not treated as OBS plugin packages. `install`
filters native installers and disk images (including `.exe`, `.msi`, `.pkg`, `.dmg`, `.AppImage`, and
Flatpak packages) rather than executing or mounting them; `download` can still save those assets.

For a plugin not listed in the OBS resource catalog, install from a GitHub repository's latest
release:

```bash
uv run obs-plugin-manager install https://github.com/owner/obs-plugin --dry-run
uv run obs-plugin-manager install https://github.com/owner/obs-plugin
uv run obs-plugin-manager update repo-owner-obs-plugin-a1b2c3d4e5
```

Passing a GitHub repository URL to `install` uses a compatible release asset; it does not clone the
repository, build source, or run repository code. The manager records the repository URL and release
version, and `update` checks that repository's latest release. The generated ID is printed by
`install` and listed by `installed`. Repository installs do not have OBS forum compatibility
metadata, so review the publisher's release notes.

`install-archive` remains a manual import path for a local archive that has no supported release
source. It records the archive under a `local-...` ID:

```bash
uv run obs-plugin-manager install-archive ./plugin.tar.gz --name "Local Plugin" --version 1.2
uv run obs-plugin-manager install-archive ./plugin-update.tar.gz --name "Local Plugin" \
  --version 1.3 --update
```

The command does not download or execute the archive. Local imports are listed and can be
uninstalled normally; they are not automatically updated. Update one manually by importing a new
archive with the same ID and `--update`.

```bash
uv run obs-plugin-manager install "Scale To Sound"
uv run obs-plugin-manager installed
uv run obs-plugin-manager update "Scale To Sound"
uv run obs-plugin-manager update
uv run obs-plugin-manager update "Scale To Sound" --force
uv run obs-plugin-manager uninstall "Scale To Sound"
uv run obs-plugin-manager uninstall "Scale To Sound" --force
```

Names are matched by exact title, then title prefix, then substring; when multiple plugins match,
the command prompts for a choice on a terminal. Non-interactive ambiguity is reported with
candidate IDs instead of prompting. `installed` lists manager-tracked versions, artifacts, update
sources, and paths. `update` updates every catalog- or repository-backed plugin; local archive
imports are skipped. Pass an ID or name to update just one. `--dry-run` resolves and displays an
install/update plan without downloading or changing files.

The installer reports available platform and architecture metadata and warns when a declared bit
width differs from the host. Rules can also declare CPU architectures, native/Flatpak targets, an
OBS minimum and maximum version, or a Flatpak extension ID. Use `--obs-version VERSION` to compare
against declared OBS version bounds. These checks are advisory; missing metadata does not imply
compatibility, and no check guarantees that third-party plugin code will work at runtime.

OBS plugins distributed as Flatpak runtime extensions are a separate install type. The manager can
list OBS extension refs available in a configured remote, but never installs them:

```bash
uv run obs-plugin-manager flatpak-extensions
uv run obs-plugin-manager flatpak-extensions Move --remote flathub --scope user
```

Discovery only runs `flatpak remote-ls` for the selected remote and system/user scope. Choose the
listed ref matching the OBS Flatpak's architecture and branch, then install it manually with
Flatpak. This is separate from `--target flatpak`, which manages ordinary plugin archives copied to
the Flatpak OBS user configuration. A native Linux `.so` is not assumed to be compatible with the
Flatpak runtime.

For archive-distributed Flatpak builds, preview and install the Flatpak-target asset:

```bash
obs-plugin-manager install "Example Plugin" --target flatpak --dry-run
obs-plugin-manager install "Example Plugin" --target flatpak
obs-plugin-manager installed --target flatpak
obs-plugin-manager update "Example Plugin" --target flatpak
obs-plugin-manager uninstall "Example Plugin" --target flatpak
```

The target root can be overridden with `--plugin-dir`. If a GitHub release has both native and
Flatpak assets, the manager prefers the asset whose filename contains `flatpak` for this target and
excludes it from native installs. `--asset` selects an exact asset when names are ambiguous. OBS
loads third-party plugin code from this directory; the manager validates and installs archives but
does not execute plugin code.

OBS 33 also supports the older Flatpak config-folder location. To target that legacy location, pass
`--plugin-dir ~/.var/app/com.obsproject.Studio/config/obs-studio/plugins --plugin-layout legacy`.
Archive installs do not change Flatpak sandbox permissions; plugins that need additional permissions
may still require a Flatpak extension or an explicit Flatpak override.

Install ownership is stored separately from the catalog in
`<plugin directory>/.obs-plugin-manager.json` (override with `--state-file`). Older ownership
records in the config file are migrated automatically. Each managed plugin directory also has an
ownership marker; do not manually remove it if you want the manager to update or uninstall that
plugin. On macOS, the marker is stored in a separate hidden manager-owned sidecar directory to
avoid changing signed bundle contents.

Updates detect locally modified managed files and refuse to overwrite them unless `--force` is
passed. Updates match the platform module name (`.so`, `.dll`, or `.plugin` bundle). Uninstall
preserves modified files and reports them. On Linux and Windows, individual modified files can be
retained; macOS bundles are retained whole to avoid leaving an incomplete bundle.
`uninstall --force` removes the plugin from its active directory, but modified data that cannot be
safely deleted remains in a backup directory whose path is reported. The same applies to modified
data replaced by a forced update. Untracked files or symlinks added inside a managed plugin
directory cause update and uninstall to stop rather than delete them. Existing untracked plugin
directories are never overwritten.

## Download rules

Rules handle platform-specific asset names and plugin exceptions. By default, the app reads the
upstream JSON file at
`https://codeberg.org/marvin1099/OBS-Plugin-Manager/raw/branch/main/data/obs-plugin-platforms.json`.
Remote rules are cached for 24 hours. Change the source to either a local JSON file or an HTTPS URL:

```bash
uv run obs-plugin-manager rules-url
uv run obs-plugin-manager rules-url ./data/obs-plugin-platforms.json
uv run obs-plugin-manager rules-url https://example.org/my-plugin-rules.json
uv run obs-plugin-manager rules-url --reset
uv run obs-plugin-manager download 123 --refresh-rules
```

The current version-1 rule schema supports defaults, host rules, and per-resource-ID exceptions.
Plugin rules override host rules, which override defaults:

```json
{
  "schema_version": 1,
  "defaults": {
    "asset_patterns": {
      "linux": ["*linux*{arch}*.zip", "*linux*.deb", "*linux*.rpm", "*.zip"]
    },
    "exclude_patterns": ["*source*.zip", "*source*.tar.*", "*debug*", "*.pdb"],
    "allow_repository_files": false
  },
  "hosts": {
    "github.com": { "provider": "github" }
  },
  "plugins": {
    "123": {
      "source_url": "https://github.com/example/obs-plugin",
      "asset_patterns": {
        "linux": ["*ubuntu-22.04*.deb"]
      },
      "compatibility": {
        "minimum_obs_version": "30.0",
        "maximum_obs_version": "33.0.3",
        "architectures": ["x86_64", "aarch64"],
        "targets": ["native"]
      }
    },
    "456": {
      "provider": "direct",
      "direct_download_urls": [
        {
          "url": "https://downloads.example.org/obs-plugin-{plugin_id}.zip",
          "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        }
      ]
    },
    "789": {
      "compatibility": {
        "targets": ["flatpak"],
        "flatpak_extension_id": "com.obsproject.Studio.Plugin.Example",
        "flatpak_branch": "stable"
      }
    }
  }
}
```

`{plugin_id}`, `{owner}`, `{repo}`, `{os}`, `{arch}`, and `{arch_raw}` can be used in direct URL
templates. Set `allow_repository_files` and `repository_file_patterns` only for plugins that
intentionally publish usable binaries in their Git repository; it is disabled by default to avoid
mistaking source files for installable builds. The previous upstream `url-match` / `pages` JSON
format is still accepted during migration. Replace the example checksum with the actual published
SHA-256 value; omit the `sha256` field when no checksum is available.

## Future work

Additional repository providers may be added when there is a concrete release-source use case.

Plugin packages are third-party code. Installation only places package files; it does not execute
or verify their behavior.
