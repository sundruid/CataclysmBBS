# Changelog

All notable changes to CataclysmBBS are recorded here.

## 1.0.0 — 2026-07-30

Initial private release.

### Added

- Responsive curses interface with the `CataclysmBBS` ASCII banner.
- Five seeded forums, topics, replies, unread state, and search.
- Private inbox/sent messaging and member directory.
- Six saved per-user color schemes with neon green as the default.
- Chunked image, video, and file attachments through SFTP-friendly inboxes.
- SHA-256 verification and per-user download exports.
- OS-account authentication and Unix peer-credential authorization.
- Private SQLite/attachment service with a dedicated service account.
- `bb-admin` account, role, statistics, health, and backup commands.
- Optional restricted BBS-only login shell with SFTP access.
- Structured per-user system-journal audit events with sensitive-data
  redaction.
- systemd sandboxing and resource limits.
- Raspberry Pi installer, unit tests, and operational documentation.

### Verified

- Debian 13 ARM64 on Raspberry Pi.
- Python 3.13.
- Full seven-test suite, service health check, real SSH pseudo-terminal launch,
  Unix-socket integration, and stale-session permission diagnostics.
