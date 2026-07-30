# CataclysmBBS

CataclysmBBS is an old-school, SSH-first bulletin board for Raspberry Pi and other
Linux systems. Every member authenticates as a real operating-system user, runs
`bb`, and gets a responsive neon-green terminal interface.

> Status: version 1.0.0 is deployed and tested on Raspberry Pi OS based on
> Debian 13 (ARM64), with Python 3.13.

It includes:

- five seeded forums, topics, threaded replies, search, and unread counts;
- private inbox/sent messaging with replies and per-user unread counts;
- a member directory with roles and posting activity;
- image, video, and general-file attachments up to an administrator-set limit;
- SFTP-friendly per-user upload and download inboxes;
- a responsive `curses` interface that works from compact terminals upward;
- six per-user color schemes: neon green by default, plus amber phosphor,
  electric cyan, synthwave magenta, ice blue, and red alert;
- a privileged local service and Unix socket, keeping the SQLite database away
  from untrusted shell users;
- parameterized SQL, OS-peer authentication, path/name validation, SHA-256
  checksums, rate limits, and conservative file permissions;
- a `bb-admin` tool for OS accounts, SSH keys, moderators, board statistics,
  backups, and service checks.

## User experience

```text
ssh alice@your-pi
bb
```

Inside the board:

- `↑/↓` or `j/k` selects an item.
- `Enter` opens a forum or topic.
- The persistent footer uses classic first-letter navigation:
  `[M]ain [F]orums [P]rivate [U]sers [X]fers [S]earch [T]heme [H]elp [Q]uit`.
- `n` creates a topic, `r` replies, and `a` attaches a file.
- `d` exports an attachment into `~/bbs-files/downloads`.

Upload a file from another computer:

```sh
sftp alice@your-pi
sftp> put photo.jpg bbs-files/uploads/photo.jpg
```

Then press `a` on one of your posts and choose the file. To retrieve somebody
else's attachment, press `d`; CataclysmBBS safely copies it to
`~/bbs-files/downloads`, where SFTP can fetch it.

Terminals do not have one universal image/video protocol, so CataclysmBBS shows
media type, name, size, and checksum in the TUI. The original file is preserved
for download.

## Install

On the target Pi:

```sh
sudo ./install.sh --admin-user "$USER"
```

The installer adds the current admin to the `neonbbs` access group, installs a
dedicated `neonbbs-svc` service account, initializes the database, and starts
`neonbbs.service`. Log out and back in once so the new group is applied.

Create a member with an SSH public key:

```sh
sudo bb-admin user-add alice --key /path/to/alice.pub
```

Or create the account and set a password interactively:

```sh
sudo bb-admin user-add alice
sudo passwd alice
```

Key authentication is strongly recommended. To make the account BBS-only, add
`--restricted`; interactive SSH launches CataclysmBBS directly while the OpenSSH
SFTP subsystem remains available:

```sh
sudo bb-admin user-add alice --key /path/to/alice.pub --restricted
```

Other operations:

```sh
sudo bb-admin stats
sudo bb-admin user-list
sudo bb-admin role alice moderator
sudo bb-admin backup /var/backups/neonbbs
sudo bb-admin health
```

## Diagnostics and audit logs

Every service request is logged to the system journal with a short request ID,
OS username, operation, relevant object IDs, outcome, error, and elapsed time.
This captures the use case that triggered a problem without recording post
bodies, private-message text, file data, or cryptographic keys.

```sh
sudo journalctl -u cataclysmbbs.service --since today
sudo journalctl -u cataclysmbbs.service -f
sudo journalctl -u cataclysmbbs.service | grep '"user":"alice"'
sudo bb-admin health
```

Large file-transfer chunks are omitted at normal log level; their begin and
finish events record the user, post, filename, size, media type, and result.
Unexpected exceptions include a server-side traceback in the journal.

## Files and services

| Path | Purpose |
| --- | --- |
| `/opt/cataclysmbbs` | root-owned application code |
| `/usr/local/bin/bb` | TUI launcher |
| `/usr/local/sbin/bb-admin` | administrator tool |
| `/var/lib/neonbbs` | private database and attachments |
| `/run/neonbbs/neonbbs.sock` | authenticated local API socket |
| `~/bbs-files/uploads` | a member's SFTP upload inbox |
| `~/bbs-files/downloads` | a member's exported downloads |

## Development

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

The project intentionally uses only Python's standard library at runtime.

## Documentation

- [Architecture and threat model](docs/ARCHITECTURE.md)
- [Installation, operation, backup, and recovery](docs/OPERATIONS.md)
- [Security policy](SECURITY.md)
- [Contribution guide](CONTRIBUTING.md)
- [Release history](CHANGELOG.md)

CataclysmBBS is currently private software. See [LICENSE](LICENSE).
