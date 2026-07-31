# Changelog

All notable changes to CataclysmBBS are recorded here.

## 1.6.1 — 2026-07-30

### Fixed

- Replaced the unreliable cross-thread curses wake-up with an OS pipe and
  `select()`, so pushed BBS updates repaint immediately without a keypress or
  periodic polling.
- Suppressed the harmless database-close race during event-stream shutdown, so
  service and test shutdowns finish without a background traceback.
- Replaced the sequential forum name and description prompts with one editor
  that shows both fields together and provides `[S]ave`, `[C]ontinue`, and
  `[B]ack`.

### Added

- Added the running CataclysmBBS version at the far-right edge of every footer
  color bar.

## 1.6.0 — 2026-07-30

### Added

- Added a live IRC-participant count to the Overview status bar.
- Added a low-bandwidth, authenticated server event stream for BBS-wide
  updates. Connected clients receive small resource-scoped notices and refresh
  only the affected visible screen without periodic state polling.
- Added admin forum editing for both the category name and the Overview
  description.

### Improved

- Replaced IRC's timer-based refresh with event-driven chat, channel, member,
  and presence updates.
- Added two non-selectable spacer rows between Channel Matrix and Latest
  Signals. Arrow navigation continues directly between real items.
- Changed Admin Banner Identity to `[I]dentity` and restored `[B]ack` on the
  Admin page.
- Coalesced bursts of server changes before redrawing to stay responsive over
  low-bandwidth SSH connections.

## 1.5.0 — 2026-07-30

### Improved

- Made the home Channel Matrix and Latest Signals one continuous selectable
  list. Up/down moves through both sections, Enter opens either a forum or a
  recent topic, and compact windows scroll each section around the selection.
- Added compact range indicators when a small terminal cannot show every
  channel or recent signal at once.
- Rebuilt the System Clock as a fixed 26-column component with centered
  timestamp content and exactly aligned top, side, and bottom borders.
- Removed the redundant `CataclysmBBS // SECURE SSH NODE` line beneath large
  ASCII art. Permanent `CataclysmBBS` branding remains in the main frame.
- Avoided duplicate `CataclysmBBS // CataclysmBBS` text in compact windows.

## 1.4.1 — 2026-07-30

### Fixed

- Added bounded iTerm2 response and stream-idle timeouts so an unsupported or
  interrupted terminal upload returns to the TUI with an SFTP fallback message
  instead of waiting indefinitely.

## 1.4.0 — 2026-07-30

### Added

- Direct terminal-assisted board uploads from a member's computer. iTerm2 opens
  the Mac file picker, including multiple selection and Cmd-Shift-G path entry;
  Kitty can request a confirmed local path through its transfer helper.
- Safe iTerm2 archive intake with regular-file-only extraction, traversal
  rejection, sanitized names, partial-file cleanup, and 50-file/1-GiB intake
  limits before the normal board attachment limits are applied.
- `[D]elete` on both the mail list and open-message screens. Deletion removes
  only that member's inbox or sent copy and is audit logged.

### Changed

- Renamed the user-facing Private area to `[M]ail`. To preserve unambiguous
  first-letter navigation, the former Main shortcut is now `[O]verview`.
- Split Transfer Center upload controls into `[U]pload local` and `[E]xisting
  Pi path`; the latter retains absolute-path and wildcard SFTP staging.

### Fixed

- Removed the snapshot-only trailing cell that could truncate `ALL READ` at
  otherwise valid terminal widths.
- Preserved existing Kitty staging files after attaching them to a board post
  and cleaned temporary iTerm2 archives on all error paths.

## 1.3.2 — 2026-07-30

### Refined

- Removed the decorative rule from the small `CataclysmBBS` signature and
  moved it to a crisp left-aligned position beneath the large wordmark.
- Made the home forum matrix use constant-width Topics, Posts, and read-state
  cells so every right-side column begins at the same terminal position.

## 1.3.1 — 2026-07-30

### Improved

- Replaced the crude fixed 5×5 banner alphabet with proportional, kerned
  FIGlet letterforms suited to classic BBS title screens.
- Added a polished compact FIGlet tier and a framed identity plate for long
  names or narrow windows, so custom installation names remain readable.
- Added a centered `CataclysmBBS // SECURE SSH NODE` signature rule beneath
  full-size art and theme-aware accent coloring in the live TUI.
- Made the home layout derive its content offset from the rendered art height,
  preventing taller letters or descenders from colliding with board content.

## 1.3.0 — 2026-07-30

### Added

- Complete Admin category management: add, rename, move up/down, and delete
  top-level forums from a letter-driven screen.
- Complete Admin topic management: add, rename, move between forums, and
  delete.
- Complete Admin post management: add, edit, move between topics, and delete.
- Global board identity setting with generated large terminal art. A smaller
  `CataclysmBBS` product mark always remains directly beneath custom branding.
- Typed confirmation and content counts before category deletion; the service
  refuses to delete the final forum.
- Explicit opening-post markers and an automatic migration for existing
  databases, preserving topic identity when older replies are moved.

### Security

- Every content and identity mutation is authorized by the peer-authenticated
  service and recorded with the OS username, operation, safe target IDs,
  outcome, and request ID.
- Admin navigation and management screens are visible only to accounts whose
  BBS role is exactly `admin`.

### Fixed

- Backing out of a newly saved topic now reloads the forum listing and
  reselects that topic, so it appears immediately with current activity counts.

## 1.2.0 — 2026-07-30

### Added

- `[I]RC` persistent navigation and a responsive, built-in IRC-style chat
  screen restricted to OS-authenticated BBS users.
- Seeded `#lobby`, `#tech`, and `#after-dark` channels; named channel creation;
  online nick list; timestamps; `/me`; `/join`; `/clear`; `/help`; `/quit`;
  and `[L]ist` channel selection.
- `[S]ettings` for 25–500 auto-loaded history lines (500 by default),
  timestamps, nick-list visibility, and audible `@mention` alerts.
- Per-user, seen-only rolling chat history: no lines accumulate while a user is
  outside IRC, and the last personally seen lines auto-load on return.
- Readable word-boundary wrapping with hanging indentation beneath the original
  timestamp and nickname.
- User-attributed audit events for IRC entry, channel listing, manual refresh,
  join, send, settings, and leave without logging chat text.
- Channel selection through `[L]ist`, avoiding a redundant Join menu and its
  conflict with classic `j/k` scrolling.
- Admin-only `[A]dmin` navigation replaces the old Operator label; attachment
  and Transfer Center shortcuts were reassigned to keep first-letter commands
  unambiguous.
- Main forum rows now say `ALL READ` instead of the ambiguous `CLEAR`.

### Security

- Chat remains behind the Unix peer-authenticated local service; no Internet
  IRC listener, public gateway, guest nickname, or client-supplied identity is
  exposed.
- High-frequency presence heartbeats are excluded from normal logs and expire
  quickly after interrupted sessions.

## 1.1.1 — 2026-07-30

### Fixed

- Force a clean full-screen repaint after the outermost editor, prompt, or
  selection box closes, preventing modal fragments and truncated forum text.
- Reuse stable modal windows while typing or moving through choices instead of
  recreating them for every keypress.
- Paint the complete editor frame before accepting the first character,
  eliminating the initial screen jump.
- Avoid Python Textbox insert mode's full-buffer blank shift so a keystroke
  updates only the edited line.
- Remove white from the Red Alert palette and use muted red, rose, and amber
  roles on 256-color terminals, with a red/magenta fallback on basic terminals.

## 1.1.0 — 2026-07-30

### Added

- Letter-driven Admin menu for deleting topics or replies and for adding,
  modifying, suspending, or deleting members.
- OS-backed member creation with a dedicated multiline SSH-public-key paste
  box and restricted-shell option.
- Multi-file Transfer Center with full-path validation, wildcard matching,
  selection controls, and aggregate upload/download progress.
- Saved per-user image display modes: text-only, Kitty, iTerm2, and Sixel.
- `[V]iew` image action with an 8 MiB preview limit and universal download
  fallback.
- User suspension/blocking state and preservation of deleted users' public
  content under the reserved `Deleted User` identity.

### Fixed

- Replaced the hidden `Ctrl-G` submission flow with an `Esc` finish menu using
  `[S]ave`, `[C]ontinue`, and `[D]iscard` letter commands.
- Kept Send terminology exclusively for private messages.
- Added a clear message-body-required prompt instead of silently abandoning an
  empty topic or reply.
- Removed the redundant Forums footer item and its key binding.
- Expanded audit context for administrator actions and user display settings.

### Verified

- Debian 13 ARM64 on Raspberry Pi with Python 3.13.
- All 13 tests, including real Unix peer authentication and image-protocol
  byte validation.
- Live keyboard flow for topic Save, Admin access, and SSH-key paste.
- Pre-upgrade backup, migrated live schema, service health, socket permissions,
  and structured request journal.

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
