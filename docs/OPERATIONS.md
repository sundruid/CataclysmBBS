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

The enrolled administrator can perform the same account workflow inside the
TUI: press `a`, then `u`, then `n`. The public key is pasted into a dedicated
multiline box and is used only to populate the user's OpenSSH
`authorized_keys`; it is not stored in the BBS database or service journal.

The installer creates `/etc/sudoers.d/cataclysmbbs` so the enrolled
administrator can run only the `bb-admin user-add` and `bb-admin
os-user-delete` command forms without an interactive sudo prompt. Re-run the
installer with the desired administrator if that OS account changes.

## Roles

```sh
sudo bb-admin role alice moderator
sudo bb-admin role alice admin
sudo bb-admin role alice member
sudo bb-admin user-list
```

From the TUI, press `a`, then `u`. `Enter`/`e` modifies the selected member,
`n` creates a member, and `d` deletes one. Suspending a user keeps the account
and public content but refuses BBS login. BBS deletion blocks silent
re-registration, deletes that user's private-message participation, and
reassigns their public topics/posts to `Deleted User`. The optional OS deletion
uses `userdel` without `--remove`, preserving the home directory.

## Board and content administration

Only accounts with the exact `admin` role see `[A]dmin` in the persistent
footer. Press `a` to open the control screen:

- `f` manages top-level forum categories: `n` adds, `r` renames, `m` moves,
  and `d` deletes;
- `t` manages the topic selected before entering Admin: `a` adds, `r` renames,
  `m` moves to another forum, and `d` deletes;
- `p` manages the post selected before entering Admin: `a` adds, `e` edits,
  `m` moves to another topic, and `d` deletes;
- `b` changes the installation's large banner name; the small
  `CataclysmBBS` branding line is permanent;
- `u` manages users and `v` shows board status.

Topic/post controls appear only when Admin was opened from a suitable forum or
topic context. Category deletion displays topic/post counts and requires
typing `DELETE <forum-id>`. The service will not delete the last forum. An
opening post cannot be moved or deleted separately; use the corresponding topic
operation. All operations appear in the service journal under the authenticated
OS user.

## Transfers and image viewing

Ordinary SSH does not expose the computer running the terminal as a remote
filesystem. CataclysmBBS uses opt-in terminal transfer protocols to bridge that
boundary. In iTerm2, select a post, press `x`, then `u`; the Mac file picker
opens. Cmd-Shift-G accepts a pasted absolute Mac path, and normal multiple
selection is supported. Kitty can instead request a local path through its
confirmed transfer helper.

If the terminal does not support either protocol, move local files to the Pi
with SFTP in a second session:

```sh
sftp pi
```

In the TUI, select a post and press `x` to make it the upload target. Press `e`
and enter a full server-side path or wildcard under the current user's home.
Choose multiple matching files with `Space`; the TUI reports aggregate byte and
file progress. For downloads, use `Space` or `f` to select attachments, press
`d`, and enter a full destination directory under the current user's home.

iTerm2 selections arrive as a tar.gz stream. The TUI accepts only regular
files, rejects absolute/traversal paths, flattens and sanitizes names, removes
partial results on failure, and caps terminal intake at 50 files and 1 GiB
before the service applies its configured per-attachment size limit.

Press `g` in the Transfer Center to save an image display mode, then `v` on an
image. Text-only is the default. Kitty mode accepts PNG. iTerm2 mode sends the
documented OSC 1337 inline-image sequence. Sixel mode is available when
`/usr/bin/img2sixel` is installed. Other formats, videos, and oversized images
remain downloadable.

## IRC-style chat

Press `i` from the BBS to enter chat. The built-in service is private to
OS-authenticated BBS users and exposes no public IRC port. Seeded channels are
`#lobby`, `#tech`, and `#after-dark`; valid joined names can be created on
demand.

Use `c` to type and `l` to open the channel picker; select a channel and press
`Enter` to switch. `/join #name` remains available for
creating or jumping directly to a named channel. `/settings` (or `s` from the
letter menu) configures history lines, timestamps, the nick list, and mention
alerts. The default auto-load is 500 logical lines. Long terminal rows wrap
visually without changing that logical line count.

History contains only lines the user was present to see. `irc_leave` removes
presence on a normal exit. The BBS-wide event stream sends a low-frequency
server keepalive that detects a closed SSH session and removes its presence
without client polling. No offline IRC inbox or unread counter is maintained.

The Overview and live Admin Board Status show the current IRC participant
count. Forum, topic, post, mail, file, user, banner, and IRC changes publish
small resource-scoped notifications. Connected clients automatically reload
only an affected visible screen and coalesce bursts for low-bandwidth links.
The event stream wakes the TUI through an OS pipe, so changes appear without a
keypress. The footer's far-right version label identifies the running client
when reporting a display or refresh problem.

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

Event subscription is logged once. Server-sent stream keepalives create no
request-log entries. Explicit enter/list/refresh actions and
join/send/settings/leave operations are logged with user and safe context;
message bodies are excluded.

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
