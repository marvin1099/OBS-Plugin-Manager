# Release notes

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
