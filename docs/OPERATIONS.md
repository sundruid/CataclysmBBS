# Operations Guide

## Install

Copy or clone the repository onto the target Pi, then run:

```sh
sudo ./install.sh --admin-user ken
```

The installer is safe to rerun for upgrades. It preserves board state, applies
schema migrations, refreshes root-owned application files, restarts the service,
and waits for the service socket.

The enrolled administrator should start a fresh SSH session after the first
install so the `neonbbs` group is present:

```sh
ssh pi
bb
```

## Member accounts

Create a key-authenticated account:

```sh
sudo bb-admin user-add alice --key /secure/path/alice.pub
```

Create a BBS-only account that launches the board directly but retains SFTP:

```sh
sudo bb-admin user-add alice --key /secure/path/alice.pub --restricted
```

Without `--key`, set an OS password separately:

```sh
sudo passwd alice
```

Public keys are preferred. Remove or lock abandoned OS accounts promptly.

## Roles

```sh
sudo bb-admin role alice moderator
sudo bb-admin role alice admin
sudo bb-admin role alice member
sudo bb-admin user-list
```

## Health and logs

```sh
sudo bb-admin health
sudo bb-admin stats
sudo systemctl status cataclysmbbs.service
sudo journalctl -u cataclysmbbs.service --since today
sudo journalctl -u cataclysmbbs.service -f
```

Trace a member or request:

```sh
sudo journalctl -u cataclysmbbs.service | grep '"user":"alice"'
sudo journalctl -u cataclysmbbs.service | grep '"request_id":"abc123"'
```

If a member sees a socket permission error immediately after enrollment, they
must exit the old SSH session and reconnect. The client diagnoses this stale
group-session case explicitly.

## Backup

Create a consistent SQLite snapshot plus attachment archive:

```sh
sudo install -d -m 0700 /var/backups/cataclysmbbs
sudo bb-admin backup /var/backups/cataclysmbbs
```

Copy the resulting archive off the Pi. Periodically test restoration on a
separate system.

## Restore

1. Stop the service.
2. Preserve the current `/var/lib/neonbbs` directory.
3. Extract `neonbbs.db` and `attachments/` from the chosen backup.
4. Set ownership to `neonbbs-svc:neonbbs-data`.
5. Set the state directory and attachment directory to `0700`, and the database
   to `0600`.
6. Start the service and run `sudo bb-admin health`.

Example:

```sh
sudo systemctl stop cataclysmbbs.service
sudo chown -R neonbbs-svc:neonbbs-data /var/lib/neonbbs
sudo chmod 0700 /var/lib/neonbbs /var/lib/neonbbs/attachments
sudo chmod 0600 /var/lib/neonbbs/neonbbs.db
sudo systemctl start cataclysmbbs.service
sudo bb-admin health
```

## Upgrade

Before upgrading:

```sh
sudo bb-admin backup /var/backups/cataclysmbbs
PYTHONPATH=src python3 -m unittest discover -s tests -v
sudo ./install.sh --admin-user ken
sudo bb-admin health
```

Review `CHANGELOG.md` for schema, configuration, or user-facing changes.
