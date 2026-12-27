# Release notes

## Unreleased

- Add a managed Flatpak OBS target for archive-distributed plugins, with a separate ownership
  manifest and install root under the OBS Flatpak user's data directory.
- Let release resolution prefer assets marked `flatpak` for the Flatpak target and keep those
  assets out of native installs.

## v0.4.0

- Use OBS's current Linux per-user plugin root by default while keeping manager-tracked legacy roots
  selectable and supporting both layouts in synthetic archive tests.
- Normalize supported legacy and current Linux plugin archive layouts without running package
  scripts or plugin code.
- Prefer manager-installable archives during install/update resolution; native installers, disk
  images, and Flatpak packages remain available only through `download`.
- Add advisory compatibility metadata for OBS version bounds, CPU architectures, native/Flatpak
  targets, and Flatpak extension refs.
- Add read-only discovery of OBS Flatpak plugin extensions from configured remotes. Extensions are
  never installed by OBS Plugin Manager.

## v0.3.0

This release adds native OBS 33.0.3 plugin installation support for Windows and macOS alongside
the existing Linux support.

- Install the current Windows `<name>/<name>.dll` layout under `%PROGRAMDATA%\obs-studio\plugins`,
  or use `OBS_PLUGINS_PATH` to select another OBS plugin root. Shared-directory permission errors
  are reported; the manager never elevates itself.
- Install macOS `.plugin` bundles into the user's OBS plugin directory and keep ownership metadata
  outside the bundle so signed bundle contents are not modified.
- Inspect PE and Mach-O architecture headers without executing plugin code; reject incompatible
  binaries and unsafe archive links.
- Retain locally modified macOS bundles whole during update or uninstall instead of leaving partial
  bundles in OBS's plugin directory.
- Add Windows/macOS transaction, recovery, path, and binary-fixture coverage and native CI jobs.

Platform layout support is based on OBS 33.0.3 documentation and source. Static architecture checks
use the architecture reported by the running Python process and do not establish OBS API
compatibility, signing/trust, dependency availability, or runtime behavior. Portable Windows
installations are not auto-detected. Linux continues to use the documented native per-user legacy
layout; OBS 34+ compatibility remains unestablished, and Flatpak is not supported.

## v0.2.0

This Linux-focused release hardens native per-user OBS plugin installation and recovery.

- Validate archive layout, ELF class, byte order, and host architecture before installation.
- Use OBS legacy plugin module paths derived from the actual `.so` name; reject unestablished
  `obs-modules/plugins` layouts and do not detect Flatpak paths.
- Make install, update, and uninstall recoverable across interruptions, with interprocess locking and
  durable ownership records.
- Preserve locally modified files during uninstall and report retained backups after forced changes.
- Keep Linux support limited to native per-user plugin directories. OBS 33.0.3 is confirmed to load
  the documented legacy layout; compatibility with OBS 34 and later has not been established.

## v0.1.0 (pre-release)

This first pre-release introduces a command-line workflow for discovering OBS Studio plugins,
resolving release artifacts, and managing supported Linux installations.

- Search the OBS plugin catalog and inspect plugin details.
- Resolve and download compatible assets from GitHub releases, direct links, and repository rules.
- Install from catalog or GitHub repository sources, with local archive import available as a
  fallback.
- Track installed plugins and update or uninstall manager-owned files while detecting local edits.
- Safely inspect supported ZIP, TAR, Debian, and RPM packages without running package scripts or
  plugin binaries.
- Provide a standalone Python zipapp and a SHA-256 checksum for direct use.

### Limitations

- Installing, updating, and uninstalling currently support Linux per-user OBS plugin directories.
  Windows and macOS installation support are planned.
- Plugin compatibility checks are advisory; the manager cannot guarantee that a third-party plugin
  will work with a particular OBS version or system.
- This is a pre-release. Back up important plugin files and review the proposed changes before
  confirming an installation or update.
