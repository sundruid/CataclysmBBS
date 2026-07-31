# Architecture

## Overview

CataclysmBBS separates the interactive terminal client from privileged board
state.

```text
SSH / SFTP
    |
    v
OS account ── bb (curses client)
                 |
                 | newline-delimited JSON over AF_UNIX
                 | identity from SO_PEERCRED
                 v
        cataclysmbbs.service
             |          |
             v          v
          SQLite     attachments
```

The client runs as the logged-in member. The service runs as
`neonbbs-svc:neonbbs-data`. Members join only the `neonbbs` socket-access group;
they never join the data-owner group.

## Components

- `neonbbs.ui`: responsive curses screens, letter-driven composers, themes,
  directory, mailbox, IRC-style chat, admin console, batch transfers, and
  optional terminal image protocols.
- `neonbbs.client`: Unix-socket protocol, chunked upload/download, and checksum
  verification.
- `neonbbs.service`: OS peer authentication, request dispatch, structured audit
  logging, and error isolation.
- `neonbbs.core`: authorization, validation, rate limiting, forum/message
  behavior, chat presence/history, and attachment storage.
- `neonbbs.db`: SQLite schema, migrations, indexes, and default forums.
- `neonbbs.admin`: installation bootstrap, OS-user enrollment, roles, health,
  statistics, and backups.

## Authentication and authorization

OpenSSH authenticates each member as a real OS account. The service reads the
connecting process UID with `SO_PEERCRED` and resolves it through the system
account database. Requests cannot supply or override a username.

The service socket is `0660`, owned by `neonbbs-svc:neonbbs`. Database and
attachment directories are `0700`, owned by
`neonbbs-svc:neonbbs-data`.

Roles are `member`, `moderator`, and `admin`. A member can attach only to their
own post. Mail is visible only to its sender and recipient. Each side has an
independent deleted flag, so inbox and sent deletion remove only that member's
copy; the row is removed after both copies are deleted.
Suspended or blocked accounts are refused before request dispatch.

IRC-style chat is internal to authenticated BBS accounts. There is no public
IRC listener, network gateway, guest nickname, or user-supplied identity.

## Transfers

iTerm2 local upload uses its user-approved RequestUpload sequence to transfer a
multiple-selection tar.gz stream from the terminal computer. The TUI extracts
only regular files, rejects unsafe paths, sanitizes and flattens names, cleans
partial files, and caps intake at 50 files/1 GiB. Kitty local upload delegates
the selected path to its user-confirmed transfer helper.

SFTP uploads normally land in `~/bbs-files/uploads`. The TUI's `[E]xisting Pi
path` route accepts an absolute server-side path or wildcard, confines resolved
paths to the current OS user's home, filters symlinks/non-files, and caps a
batch at 50 files. When a member attaches a file, the client reads and sends it
in bounded chunks. The service enforces the declared size, hashes the bytes,
assigns an opaque stored name, and records media metadata.

Downloads reverse the process into a temporary user-owned file. The client
checks SHA-256 before atomically placing it in a home-confined destination.
Aggregate progress is calculated across each selected batch.

Inline viewing is a client-side presentation feature. Text-only is the safe
default; users explicitly choose Kitty, iTerm2, or Sixel. Preview content is
downloaded through the same authenticated, checksum-verifying client into a
mode-`0700` temporary directory. The TUI sends terminal-specific graphics
sequences only for image attachments within the 8 MiB preview limit, then
removes the temporary file.

## Data model

The primary entities are users, blocked users, board settings, forums, topics,
posts, topic reads, attachments, private messages, IRC
channels/messages/presence, and per-user IRC history. The global board setting
stores the customizable large banner name; the UI always adds the immutable
`CataclysmBBS` brand to the main frame. Per-user theme, image display mode, current chat
channel, and chat presentation settings are stored on the user row.

Posts explicitly mark the one opening post for each topic. A migration marks
the oldest post in every existing topic, and a partial unique index prevents
multiple opening posts. This lets administrators move older replies between
topics without changing which post defines either topic. Foreign keys and
targeted indexes preserve relationships and keep topic/mail/chat screens
responsive. SQLite uses WAL mode and a busy timeout for concurrent terminal
sessions.

An IRC line is written once to its channel, then linked only into the rolling
histories of users present in that channel. Each personal history is capped at
500 logical lines. Leaving removes presence immediately. Every TUI holds one
authenticated event stream; server-sent keepalives detect interrupted sessions
and remove their IRC presence, while a service restart clears presence before
accepting new streams. Re-entry loads only that user's previously seen lines,
so chat sent while the user was absent is not presented as offline history.

## Live update stream

Each connected TUI opens one peer-authenticated, newline-delimited event stream
over the existing Unix socket. Mutations publish a version plus affected
resource names—not full page content. The broker coalesces rapid changes; the
client reloads only an affected resource when that resource is visible and
preserves the selected record by stable ID. Overview, forums, topics, search,
directory, mail, transfers, IRC, Admin Forums, Admin Users, and live Board
Status use the same mechanism. Idle clients make no periodic state requests.
The event reader writes one byte to a nonblocking OS pipe. The main curses loop
uses `select()` on terminal input and that pipe, so a server event wakes and
repaints the TUI immediately without cross-thread curses calls or timer polling.

## Logging

Each non-chunk request emits a JSON audit event to the system journal containing
a request ID, authenticated username, operation, safe object identifiers,
outcome, duration, and error. Unexpected failures include a traceback.
Message/post/chat bodies, media bytes, authentication material, and upload
tokens are excluded. Event subscription is audited once; server-sent
keepalives create no request-log noise. Explicit enter/list/refresh plus
join/send/settings/leave operations remain auditable.

## Availability controls

The systemd service restarts on failure and is limited to 128 tasks, 512 MiB
memory, and 1,024 file descriptors. Requests are capped at 1 MiB, idle
connections time out, and posting/message/upload actions are rate-limited per
user.
