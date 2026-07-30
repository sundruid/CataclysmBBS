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

- `neonbbs.ui`: responsive curses screens, composers, themes, directory,
  mailbox, and transfer workflow.
- `neonbbs.client`: Unix-socket protocol, chunked upload/download, and checksum
  verification.
- `neonbbs.service`: OS peer authentication, request dispatch, structured audit
  logging, and error isolation.
- `neonbbs.core`: authorization, validation, rate limiting, forum/message
  behavior, and attachment storage.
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
own post. Private messages are visible only to their sender and recipient.

## Transfers

SFTP uploads land in `~/bbs-files/uploads`. When a member attaches a file, the
client reads and sends it in bounded chunks. The service enforces the declared
size, hashes the bytes, assigns an opaque stored name, and records media
metadata.

Downloads reverse the process into a temporary user-owned file. The client
checks SHA-256 before atomically placing it in `~/bbs-files/downloads`.

## Data model

The primary entities are users, forums, topics, posts, topic reads,
attachments, and private messages. Foreign keys and targeted indexes preserve
relationships and keep topic/mail screens responsive. SQLite uses WAL mode and
a busy timeout for concurrent terminal sessions.

## Logging

Each non-chunk request emits a JSON audit event to the system journal containing
a request ID, authenticated username, operation, safe object identifiers,
outcome, duration, and error. Unexpected failures include a traceback.
Message/post bodies, media bytes, authentication material, and upload tokens are
excluded.

## Availability controls

The systemd service restarts on failure and is limited to 128 tasks, 512 MiB
memory, and 1,024 file descriptors. Requests are capped at 1 MiB, idle
connections time out, and posting/message/upload actions are rate-limited per
user.
