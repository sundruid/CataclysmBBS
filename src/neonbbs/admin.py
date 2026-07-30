from __future__ import annotations

import argparse
import datetime as dt
import grp
import os
import pwd
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from .core import USERNAME_RE
from .db import connect, initialize


DEFAULT_DB = Path("/var/lib/neonbbs/neonbbs.db")
DEFAULT_STORAGE = Path("/var/lib/neonbbs")
ACCESS_GROUP = "neonbbs"
RESTRICTED_SHELL = "/usr/local/lib/cataclysmbbs/bb-shell"


class AdminError(Exception):
    pass


def run(command: list[str]) -> None:
    subprocess.run(command, check=True)


def require_root() -> None:
    if os.geteuid() != 0:
        raise AdminError("this operation must be run with sudo")


def drop_to_service_user() -> None:
    """Permanently become the database owner before a direct database write."""
    if os.geteuid() != 0:
        return
    account = pwd.getpwnam("neonbbs-svc")
    os.initgroups(account.pw_name, account.pw_gid)
    os.setgid(account.pw_gid)
    os.setuid(account.pw_uid)


def validate_username(username: str) -> str:
    username = username.lower()
    if not USERNAME_RE.fullmatch(username):
        raise AdminError("username must match [a-z_][a-z0-9_-]{0,31}")
    return username


def seed_welcome(conn: sqlite3.Connection, admin_user: str) -> None:
    existing = conn.execute("SELECT 1 FROM topics LIMIT 1").fetchone()
    if existing:
        return
    forum_id = conn.execute("SELECT id FROM forums WHERE slug = 'general'").fetchone()[0]
    cur = conn.execute(
        """
        INSERT INTO topics(forum_id, author, title, pinned)
        VALUES (?, ?, ?, 1)
        """,
        (forum_id, admin_user, "Welcome to CataclysmBBS"),
    )
    conn.execute(
        """
        INSERT INTO posts(topic_id, author, body, is_opening)
        VALUES (?, ?, ?, 1)
        """,
        (
            cur.lastrowid,
            admin_user,
            "The node is online.\n\n"
            "Introduce yourself, explore the five forums, and press H for the "
            "help manual. Use P for private mail, U for the user directory, "
            "and X for the SFTP transfer center.\n\n"
            "Keep the signal useful. Be excellent to each other.",
        ),
    )


def cmd_init(args: argparse.Namespace) -> None:
    username = validate_username(args.admin_user)
    initialize(args.database)
    conn = connect(args.database)
    try:
        conn.execute(
            """
            INSERT INTO users(username, display_name, role, active)
            VALUES (?, ?, 'admin', 1)
            ON CONFLICT(username) DO UPDATE SET role = 'admin', active = 1
            """,
            (username, username),
        )
        conn.execute("DELETE FROM blocked_users WHERE username = ?", (username,))
        seed_welcome(conn, username)
    finally:
        conn.close()
    print(f"initialized CataclysmBBS; @{username} is administrator")


def prepare_home(username: str) -> Path:
    account = pwd.getpwnam(username)
    home = Path(account.pw_dir)
    uploads = home / "bbs-files" / "uploads"
    downloads = home / "bbs-files" / "downloads"
    for directory in (home / "bbs-files", uploads, downloads):
        directory.mkdir(parents=True, exist_ok=True)
        os.chown(directory, account.pw_uid, account.pw_gid)
        os.chmod(directory, 0o700)
    return home


def install_key(username: str, key_path: Path) -> None:
    try:
        key = key_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise AdminError(f"cannot read public key: {exc}") from exc
    if not re.match(
        r"^(?:ssh-(?:rsa|ed25519)|ecdsa-sha2-\S+|sk-(?:ssh|ecdsa)-\S+)"
        r"\s+[A-Za-z0-9+/=]+(?:\s+.*)?$",
        " ".join(key.split()),
    ):
        raise AdminError("file does not look like an OpenSSH public key")
    key = " ".join(key.split())
    account = pwd.getpwnam(username)
    ssh_dir = Path(account.pw_dir) / ".ssh"
    ssh_dir.mkdir(mode=0o700, exist_ok=True)
    authorized = ssh_dir / "authorized_keys"
    existing = authorized.read_text(encoding="utf-8").splitlines() if authorized.exists() else []
    if key not in existing:
        with authorized.open("a", encoding="utf-8") as stream:
            stream.write(key + "\n")
    for path, mode in ((ssh_dir, 0o700), (authorized, 0o600)):
        os.chown(path, account.pw_uid, account.pw_gid)
        os.chmod(path, mode)


def cmd_user_add(args: argparse.Namespace) -> None:
    require_root()
    username = validate_username(args.username)
    try:
        account = pwd.getpwnam(username)
        print(f"OS account {username} already exists; updating BBS access")
    except KeyError:
        shell = RESTRICTED_SHELL if args.restricted else "/bin/bash"
        run(["useradd", "--create-home", "--shell", shell, username])
        account = pwd.getpwnam(username)
    run(["usermod", "--append", "--groups", ACCESS_GROUP, username])
    if args.restricted and account.pw_shell != RESTRICTED_SHELL:
        run(["usermod", "--shell", RESTRICTED_SHELL, username])
    home = prepare_home(username)
    if args.key:
        install_key(username, Path(args.key))
    drop_to_service_user()
    conn = connect(args.database)
    try:
        conn.execute("DELETE FROM blocked_users WHERE username = ?", (username,))
        conn.execute(
            """
            INSERT INTO users(username, display_name, active)
            VALUES (?, ?, 1)
            ON CONFLICT(username) DO UPDATE SET active = 1
            """,
            (username, username),
        )
    finally:
        conn.close()
    print(f"member @{username} ready; home={home}; restricted={args.restricted}")
    if not args.key:
        print(f"no SSH key installed; run: sudo passwd {username}")


def cmd_user_list(args: argparse.Namespace) -> None:
    conn = connect(args.database)
    try:
        rows = conn.execute(
            """
            SELECT username, role, theme, active, joined_at, last_seen_at
              FROM users
             WHERE username != 'deleted_user'
             ORDER BY username
            """
        )
        print(f"{'USER':20} {'ROLE':10} {'STATE':9} {'THEME':12} {'JOINED':19} LAST SEEN")
        for row in rows:
            print(
                f"{row['username']:20} {row['role']:10} "
                f"{'active' if row['active'] else 'suspended':9} {row['theme']:12} "
                f"{row['joined_at'][:19]:19} {row['last_seen_at'][:19]}"
            )
    finally:
        conn.close()


def cmd_role(args: argparse.Namespace) -> None:
    require_root()
    username = validate_username(args.username)
    drop_to_service_user()
    conn = connect(args.database)
    try:
        cur = conn.execute(
            "UPDATE users SET role = ? WHERE username = ?",
            (args.role, username),
        )
        if cur.rowcount != 1:
            raise AdminError("BBS user not found")
    finally:
        conn.close()
    print(f"@{username} role set to {args.role}")


def cmd_stats(args: argparse.Namespace) -> None:
    conn = connect(args.database)
    try:
        row = conn.execute(
            """
            SELECT (SELECT COUNT(*) FROM users
                     WHERE active = 1 AND username != 'deleted_user') AS users,
                   (SELECT COUNT(*) FROM topics) AS topics,
                   (SELECT COUNT(*) FROM posts) AS posts,
                   (SELECT COUNT(*) FROM attachments) AS attachments,
                   (SELECT COALESCE(SUM(size_bytes), 0) FROM attachments) AS bytes,
                   (SELECT COUNT(*) FROM private_messages) AS private_messages
            """
        ).fetchone()
        check = conn.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        conn.close()
    print(
        f"users={row['users']} topics={row['topics']} posts={row['posts']} "
        f"attachments={row['attachments']} attachment_bytes={row['bytes']} "
        f"private_messages={row['private_messages']} database={check}"
    )


def cmd_os_user_delete(args: argparse.Namespace) -> None:
    require_root()
    username = validate_username(args.username)
    sudo_user = os.environ.get("SUDO_USER", "")
    if username in {"root", "neonbbs-svc", sudo_user}:
        raise AdminError("refusing to delete the current or service OS account")
    try:
        account = pwd.getpwnam(username)
    except KeyError as exc:
        raise AdminError("OS account not found") from exc
    conn = connect(args.database)
    try:
        blocked = conn.execute(
            "SELECT 1 FROM blocked_users WHERE username = ?", (username,)
        ).fetchone()
    finally:
        conn.close()
    if not blocked:
        raise AdminError(
            "block the BBS user through the admin menu before deleting the OS account"
        )
    run(["userdel", username])
    print(f"deleted OS account {username}; preserved home directory {account.pw_dir}")


def cmd_health(args: argparse.Namespace) -> None:
    conn = connect(args.database)
    try:
        check = conn.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        conn.close()
    active = subprocess.run(
        ["systemctl", "is-active", "--quiet", "cataclysmbbs.service"],
        check=False,
    ).returncode == 0
    socket_ok = Path(args.socket).is_socket()
    print(
        f"service={'active' if active else 'inactive'} "
        f"socket={'ok' if socket_ok else 'missing'} database={check}"
    )
    if not (active and socket_ok and check == "ok"):
        raise AdminError("health check failed")


def cmd_backup(args: argparse.Namespace) -> None:
    require_root()
    destination = Path(args.destination).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    timestamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    archive = destination / f"cataclysmbbs-{timestamp}.tar.gz"
    with tempfile.TemporaryDirectory(prefix="cataclysmbbs-backup-") as temp:
        temp_path = Path(temp)
        snapshot = temp_path / "neonbbs.db"
        source = sqlite3.connect(str(args.database))
        target = sqlite3.connect(str(snapshot))
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(snapshot, arcname="neonbbs.db")
            attachments = Path(args.storage) / "attachments"
            if attachments.is_dir():
                tar.add(attachments, arcname="attachments")
    os.chmod(archive, 0o600)
    print(archive)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="CataclysmBBS administrator")
    parser.add_argument("--database", type=Path, default=DEFAULT_DB)
    parser.add_argument("--storage", type=Path, default=DEFAULT_STORAGE)
    parser.add_argument("--socket", default="/run/neonbbs/neonbbs.sock")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="initialize database and welcome topic")
    init.add_argument("--admin-user", required=True)
    init.set_defaults(func=cmd_init)

    user_add = sub.add_parser("user-add", help="create or enroll an OS user")
    user_add.add_argument("username")
    user_add.add_argument("--key", help="OpenSSH public key file")
    user_add.add_argument("--restricted", action="store_true", help="launch BBS instead of a shell")
    user_add.set_defaults(func=cmd_user_add)

    user_list = sub.add_parser("user-list", help="list board members")
    user_list.set_defaults(func=cmd_user_list)

    os_delete = sub.add_parser(
        "os-user-delete",
        help="delete an already-blocked OS account while preserving its home",
    )
    os_delete.add_argument("username")
    os_delete.set_defaults(func=cmd_os_user_delete)

    role = sub.add_parser("role", help="set member role")
    role.add_argument("username")
    role.add_argument("role", choices=("member", "moderator", "admin"))
    role.set_defaults(func=cmd_role)

    stats = sub.add_parser("stats", help="show board statistics")
    stats.set_defaults(func=cmd_stats)

    health = sub.add_parser("health", help="check service, socket, and database")
    health.set_defaults(func=cmd_health)

    backup = sub.add_parser("backup", help="make database and attachment archive")
    backup.add_argument("destination")
    backup.set_defaults(func=cmd_backup)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(argv)
        args.func(args)
        return 0
    except (AdminError, OSError, sqlite3.Error, subprocess.CalledProcessError) as exc:
        print(f"bb-admin: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
