from __future__ import annotations

import base64
import hashlib
import mimetypes
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from .db import connect, initialize


USERNAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
IRC_CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
BANNER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,23}$")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
THEMES = {"neon", "amber", "cyan", "synthwave", "ice", "red"}
IMAGE_MODES = {"text", "kitty", "iterm2", "sixel"}


class BBSException(Exception):
    pass


def clean_text(value: Any, *, name: str, minimum: int, maximum: int) -> str:
    if not isinstance(value, str):
        raise BBSException(f"{name} must be text")
    value = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    value = CONTROL_RE.sub("", value)
    if not minimum <= len(value) <= maximum:
        raise BBSException(f"{name} must be {minimum}-{maximum} characters")
    return value


def safe_filename(value: Any) -> str:
    if not isinstance(value, str):
        raise BBSException("invalid filename")
    name = Path(value).name.replace("\x00", "")
    name = re.sub(r"[^A-Za-z0-9._() +@-]", "_", name).strip(" .")
    if not name or name in {".", ".."}:
        name = "attachment.bin"
    return name[:160]


def media_kind(mime_type: str) -> str:
    if mime_type.startswith("image/"):
        return "image"
    if mime_type.startswith("video/"):
        return "video"
    return "file"


def irc_channel_name(value: Any) -> str:
    if not isinstance(value, str):
        raise BBSException("channel must be text")
    channel = value.strip().lower().lstrip("#")
    if not IRC_CHANNEL_RE.fullmatch(channel):
        raise BBSException("channel must use 1-32 lowercase letters, numbers, _ or -")
    return channel


class RateLimiter:
    def __init__(self) -> None:
        self._events: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, username: str, action: str, limit: int, period: int) -> None:
        now = time.monotonic()
        key = (username, action)
        with self._lock:
            events = self._events[key]
            while events and events[0] < now - period:
                events.popleft()
            if len(events) >= limit:
                raise BBSException(f"slow down: {action} rate limit reached")
            events.append(now)


class BBSCore:
    def __init__(self, db_path: str | Path, storage_dir: str | Path, max_upload_mb: int = 250):
        self.db_path = Path(db_path)
        self.storage_dir = Path(storage_dir)
        self.attachments_dir = self.storage_dir / "attachments"
        self.incoming_dir = self.storage_dir / "incoming"
        self.max_upload_bytes = max_upload_mb * 1024 * 1024
        self.uploads: dict[str, dict[str, Any]] = {}
        self.upload_lock = threading.Lock()
        self.rates = RateLimiter()
        initialize(self.db_path)
        # IRC presence belongs to live TUI sessions. A service restart has no
        # surviving event streams, so any rows left by the previous process
        # are stale.
        conn = self._conn()
        try:
            conn.execute("DELETE FROM irc_presence")
        finally:
            conn.close()
        self.attachments_dir.mkdir(parents=True, exist_ok=True)
        self.incoming_dir.mkdir(parents=True, exist_ok=True)

    def _conn(self) -> sqlite3.Connection:
        return connect(self.db_path)

    def register_user(self, conn: sqlite3.Connection, username: str) -> None:
        if not USERNAME_RE.fullmatch(username):
            raise BBSException("unsupported OS username")
        if username == "deleted_user":
            raise BBSException("reserved OS username")
        if conn.execute(
            "SELECT 1 FROM blocked_users WHERE username = ?", (username,)
        ).fetchone():
            raise BBSException("this BBS account has been deleted or blocked")
        user = conn.execute(
            "SELECT active FROM users WHERE username = ?", (username,)
        ).fetchone()
        if user is None:
            conn.execute(
                "INSERT INTO users(username, display_name) VALUES (?, ?)",
                (username, username),
            )
        elif not user["active"]:
            raise BBSException("this BBS account is suspended")
        conn.execute(
            "UPDATE users SET last_seen_at = CURRENT_TIMESTAMP WHERE username = ?",
            (username,),
        )

    def handle(self, username: str, op: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if not isinstance(args, dict):
            raise BBSException("invalid request arguments")
        conn = self._conn()
        try:
            self.register_user(conn, username)
            handlers = {
                "ping": self._ping,
                "home": self._home,
                "forum": self._forum,
                "topic": self._topic,
                "new_topic": self._new_topic,
                "reply": self._reply,
                "search": self._search,
                "attachments": self._attachments,
                "set_theme": self._set_theme,
                "set_image_mode": self._set_image_mode,
                "irc_state": self._irc_state,
                "irc_join": self._irc_join,
                "irc_send": self._irc_send,
                "irc_settings": self._irc_settings,
                "irc_leave": self._irc_leave,
                "directory": self._directory,
                "messages": self._messages,
                "message": self._message,
                "send_message": self._send_message,
                "delete_message": self._delete_message,
                "admin_set_banner": self._admin_set_banner,
                "admin_forums": self._admin_forums,
                "admin_create_forum": self._admin_create_forum,
                "admin_edit_forum": self._admin_edit_forum,
                "admin_rename_forum": self._admin_rename_forum,
                "admin_move_forum": self._admin_move_forum,
                "admin_delete_forum": self._admin_delete_forum,
                "admin_rename_topic": self._admin_rename_topic,
                "admin_move_topic": self._admin_move_topic,
                "admin_edit_post": self._admin_edit_post,
                "admin_move_post": self._admin_move_post,
                "admin_update_user": self._admin_update_user,
                "admin_notify_update": self._admin_notify_update,
                "admin_delete_user": self._admin_delete_user,
                "admin_delete_topic": self._admin_delete_topic,
                "admin_delete_post": self._admin_delete_post,
                "upload_begin": self._upload_begin,
                "upload_chunk": self._upload_chunk,
                "upload_finish": self._upload_finish,
                "download_chunk": self._download_chunk,
            }
            handler = handlers.get(op)
            if handler is None:
                raise BBSException("unknown operation")
            return handler(conn, username, args)
        finally:
            conn.close()

    def _ping(self, conn: sqlite3.Connection, username: str, args: dict[str, Any]) -> dict[str, Any]:
        row = conn.execute("SELECT role FROM users WHERE username = ?", (username,)).fetchone()
        return {"service": "cataclysmbbs", "username": username, "role": row["role"]}

    def _home(self, conn: sqlite3.Connection, username: str, args: dict[str, Any]) -> dict[str, Any]:
        forums = [
            dict(row)
            for row in conn.execute(
                """
                SELECT f.id, f.slug, f.name, f.description, f.icon,
                       (SELECT COUNT(*) FROM topics t
                         WHERE t.forum_id = f.id) AS topics,
                       (SELECT COUNT(*) FROM posts p
                           JOIN topics t ON t.id = p.topic_id
                          WHERE t.forum_id = f.id) AS posts,
                       (SELECT COUNT(*) FROM topics t
                      LEFT JOIN topic_reads r
                             ON r.topic_id = t.id AND r.username = ?
                          WHERE t.forum_id = f.id
                            AND (r.read_at IS NULL OR r.read_at < t.updated_at)) AS unread
                  FROM forums f
              ORDER BY f.sort_order
                """,
                (username,),
            )
        ]
        recent = [
            dict(row)
            for row in conn.execute(
                """
                SELECT t.id, t.forum_id, t.title, t.author, t.updated_at,
                       f.name AS forum_name,
                       COUNT(p.id) - 1 AS replies
                  FROM topics t
                  JOIN forums f ON f.id = t.forum_id
                  JOIN posts p ON p.topic_id = t.id
              GROUP BY t.id
              ORDER BY t.pinned DESC, t.updated_at DESC
                 LIMIT 8
                """
            )
        ]
        stats = dict(
            conn.execute(
                """
                SELECT (SELECT COUNT(*) FROM users
                         WHERE active = 1 AND username != 'deleted_user') AS users,
                       (SELECT COUNT(*) FROM topics) AS topics,
                       (SELECT COUNT(*) FROM posts) AS posts,
                       (SELECT COUNT(*) FROM attachments) AS files,
                       (SELECT COUNT(*)
                          FROM irc_presence p
                          JOIN users u ON u.username = p.username
                         WHERE u.active = 1) AS irc_users,
                       (SELECT COUNT(*) FROM private_messages
                         WHERE recipient = ? AND read_at IS NULL
                           AND recipient_deleted = 0) AS unread_messages
                """
                ,
                (username,),
            ).fetchone()
        )
        profile = dict(
            conn.execute(
                """
                SELECT username, display_name, role, theme, image_mode,
                       irc_history_length, irc_timestamps, irc_show_members,
                       irc_mention_bell, irc_channel, active, joined_at
                  FROM users WHERE username = ?
                """,
                (username,),
            ).fetchone()
        )
        banner_row = conn.execute(
            "SELECT value FROM board_settings WHERE key = 'banner_name'"
        ).fetchone()
        return {
            "forums": forums,
            "recent": recent,
            "stats": stats,
            "profile": profile,
            "board": {
                "banner_name": (
                    banner_row["value"] if banner_row else "CataclysmBBS"
                )
            },
        }

    def _forum(self, conn: sqlite3.Connection, username: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            forum_id = int(args.get("forum_id"))
        except (TypeError, ValueError):
            raise BBSException("invalid forum")
        forum = conn.execute(
            "SELECT id, slug, name, description, icon FROM forums WHERE id = ?",
            (forum_id,),
        ).fetchone()
        if not forum:
            raise BBSException("forum not found")
        topics = [
            dict(row)
            for row in conn.execute(
                """
                SELECT t.id, t.title, t.author, t.created_at, t.updated_at,
                       t.pinned, t.locked, COUNT(p.id) - 1 AS replies,
                       CASE WHEN r.read_at IS NULL OR r.read_at < t.updated_at
                            THEN 1 ELSE 0 END AS unread
                  FROM topics t
                  JOIN posts p ON p.topic_id = t.id
             LEFT JOIN topic_reads r
                    ON r.topic_id = t.id AND r.username = ?
                 WHERE t.forum_id = ?
              GROUP BY t.id
              ORDER BY t.pinned DESC, t.updated_at DESC
                 LIMIT 200
                """,
                (username, forum_id),
            )
        ]
        return {"forum": dict(forum), "topics": topics}

    def _topic(self, conn: sqlite3.Connection, username: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            topic_id = int(args.get("topic_id"))
        except (TypeError, ValueError):
            raise BBSException("invalid topic")
        topic = conn.execute(
            """
            SELECT t.*, f.name AS forum_name, f.icon AS forum_icon
              FROM topics t JOIN forums f ON f.id = t.forum_id
             WHERE t.id = ?
            """,
            (topic_id,),
        ).fetchone()
        if not topic:
            raise BBSException("topic not found")
        posts = []
        for row in conn.execute(
            """
            SELECT * FROM posts
             WHERE topic_id = ?
             ORDER BY is_opening DESC, created_at, id
            """,
            (topic_id,),
        ):
            post = dict(row)
            post["attachments"] = [
                dict(attachment)
                for attachment in conn.execute(
                    """
                    SELECT id, original_name, size_bytes, mime_type, media_kind, sha256, created_at
                      FROM attachments WHERE post_id = ? ORDER BY id
                    """,
                    (row["id"],),
                )
            ]
            posts.append(post)
        conn.execute(
            """
            INSERT INTO topic_reads(username, topic_id, read_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(username, topic_id) DO UPDATE SET read_at = CURRENT_TIMESTAMP
            """,
            (username, topic_id),
        )
        return {"topic": dict(topic), "posts": posts}

    def _new_topic(self, conn: sqlite3.Connection, username: str, args: dict[str, Any]) -> dict[str, int]:
        self.rates.check(username, "new topic", 8, 3600)
        try:
            forum_id = int(args.get("forum_id"))
        except (TypeError, ValueError):
            raise BBSException("invalid forum")
        if not conn.execute("SELECT 1 FROM forums WHERE id = ?", (forum_id,)).fetchone():
            raise BBSException("forum not found")
        title = clean_text(args.get("title"), name="title", minimum=3, maximum=120)
        body = clean_text(args.get("body"), name="message", minimum=1, maximum=12000)
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "INSERT INTO topics(forum_id, author, title) VALUES (?, ?, ?)",
                (forum_id, username, title),
            )
            topic_id = int(cur.lastrowid)
            cur = conn.execute(
                """
                INSERT INTO posts(topic_id, author, body, is_opening)
                VALUES (?, ?, ?, 1)
                """,
                (topic_id, username, body),
            )
            post_id = int(cur.lastrowid)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return {"topic_id": topic_id, "post_id": post_id}

    def _reply(self, conn: sqlite3.Connection, username: str, args: dict[str, Any]) -> dict[str, int]:
        self.rates.check(username, "reply", 30, 3600)
        try:
            topic_id = int(args.get("topic_id"))
        except (TypeError, ValueError):
            raise BBSException("invalid topic")
        topic = conn.execute("SELECT locked FROM topics WHERE id = ?", (topic_id,)).fetchone()
        if not topic:
            raise BBSException("topic not found")
        if topic["locked"]:
            raise BBSException("topic is locked")
        body = clean_text(args.get("body"), name="message", minimum=1, maximum=12000)
        parent_id = args.get("parent_id")
        if parent_id is not None:
            try:
                parent_id = int(parent_id)
            except (TypeError, ValueError):
                raise BBSException("invalid parent post")
            found = conn.execute(
                "SELECT 1 FROM posts WHERE id = ? AND topic_id = ?",
                (parent_id, topic_id),
            ).fetchone()
            if not found:
                raise BBSException("parent post not found")
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "INSERT INTO posts(topic_id, author, body, parent_id) VALUES (?, ?, ?, ?)",
                (topic_id, username, body, parent_id),
            )
            post_id = int(cur.lastrowid)
            conn.execute(
                "UPDATE topics SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (topic_id,),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return {"post_id": post_id}

    def _search(self, conn: sqlite3.Connection, username: str, args: dict[str, Any]) -> dict[str, Any]:
        query = clean_text(args.get("query"), name="search", minimum=2, maximum=80)
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        rows = [
            dict(row)
            for row in conn.execute(
                """
                SELECT DISTINCT t.id, t.title, t.author, t.updated_at, f.name AS forum_name
                  FROM topics t
                  JOIN forums f ON f.id = t.forum_id
                  JOIN posts p ON p.topic_id = t.id
                 WHERE t.title LIKE ? ESCAPE '\\' COLLATE NOCASE
                    OR p.body LIKE ? ESCAPE '\\' COLLATE NOCASE
              ORDER BY t.updated_at DESC
                 LIMIT 100
                """,
                (pattern, pattern),
            )
        ]
        return {"query": query, "results": rows}

    def _set_theme(self, conn: sqlite3.Connection, username: str, args: dict[str, Any]) -> dict[str, str]:
        theme = args.get("theme")
        if theme not in THEMES:
            raise BBSException("unknown color theme")
        conn.execute("UPDATE users SET theme = ? WHERE username = ?", (theme, username))
        return {"theme": theme}

    def _set_image_mode(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, str]:
        image_mode = args.get("image_mode")
        if image_mode not in IMAGE_MODES:
            raise BBSException("unknown image display mode")
        conn.execute(
            "UPDATE users SET image_mode = ? WHERE username = ?",
            (image_mode, username),
        )
        return {"image_mode": image_mode}

    def _irc_state(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        settings = conn.execute(
            """
            SELECT irc_channel, irc_history_length, irc_timestamps,
                   irc_show_members, irc_mention_bell
              FROM users WHERE username = ?
            """,
            (username,),
        ).fetchone()
        channel = irc_channel_name(settings["irc_channel"])
        try:
            after_id = int(args.get("after_id", 0))
        except (TypeError, ValueError):
            raise BBSException("invalid IRC message cursor")
        if after_id < 0:
            raise BBSException("invalid IRC message cursor")
        existing_presence = conn.execute(
            "SELECT channel FROM irc_presence WHERE username = ?",
            (username,),
        ).fetchone()
        presence_changed = (
            existing_presence is None
            or existing_presence["channel"] != channel
        )
        conn.execute(
            """
            INSERT INTO irc_presence(username, channel, last_seen_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(username) DO UPDATE SET
                channel = excluded.channel,
                last_seen_at = CURRENT_TIMESTAMP
            """,
            (username, channel),
        )
        history_length = int(settings["irc_history_length"])
        if after_id:
            messages = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT m.id, m.channel, m.author, m.body, m.kind, m.created_at
                      FROM irc_history h
                      JOIN irc_messages m ON m.id = h.message_id
                     WHERE h.username = ? AND m.channel = ? AND m.id > ?
                  ORDER BY m.id
                     LIMIT ?
                    """,
                    (username, channel, after_id, history_length),
                )
            ]
        else:
            messages = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT * FROM (
                        SELECT m.id, m.channel, m.author, m.body, m.kind,
                               m.created_at
                          FROM irc_history h
                          JOIN irc_messages m ON m.id = h.message_id
                         WHERE h.username = ? AND m.channel = ?
                      ORDER BY m.id DESC
                         LIMIT ?
                    ) recent
                    ORDER BY id
                    """,
                    (username, channel, history_length),
                )
            ]
        members = [
            dict(row)
            for row in conn.execute(
                """
                SELECT u.username, u.display_name, u.role
                 FROM irc_presence p
                  JOIN users u ON u.username = p.username
                 WHERE p.channel = ? AND u.active = 1
              ORDER BY CASE u.role
                           WHEN 'admin' THEN 0
                           WHEN 'moderator' THEN 1
                           ELSE 2
                       END,
                       u.username COLLATE NOCASE
                """,
                (channel,),
            )
        ]
        channels = [
            dict(row)
            for row in conn.execute(
                """
                SELECT c.name, c.topic,
                       (SELECT COUNT(*) FROM irc_presence p
                         JOIN users u ON u.username = p.username
                        WHERE p.channel = c.name AND u.active = 1
                       ) AS members
                  FROM irc_channels c
              ORDER BY CASE c.name
                           WHEN 'lobby' THEN 0
                           WHEN 'tech' THEN 1
                           WHEN 'after-dark' THEN 2
                           ELSE 3
                       END,
                       c.name COLLATE NOCASE
                 LIMIT 100
                """
            )
        ]
        topic_row = conn.execute(
            "SELECT topic FROM irc_channels WHERE name = ?", (channel,)
        ).fetchone()
        return {
            "channel": channel,
            "topic": topic_row["topic"] if topic_row else f"#{channel}",
            "messages": messages,
            "members": members,
            "channels": channels,
            "settings": {
                "history_length": history_length,
                "timestamps": bool(settings["irc_timestamps"]),
                "show_members": bool(settings["irc_show_members"]),
                "mention_bell": bool(settings["irc_mention_bell"]),
            },
            "_event_changed": presence_changed,
        }

    def _irc_join(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        channel = irc_channel_name(args.get("channel"))
        conn.execute(
            """
            INSERT OR IGNORE INTO irc_channels(name, topic)
            VALUES (?, ?)
            """,
            (channel, f"#{channel} — channel created by @{username}"),
        )
        conn.execute(
            "UPDATE users SET irc_channel = ? WHERE username = ?",
            (channel, username),
        )
        conn.execute(
            """
            INSERT INTO irc_presence(username, channel, last_seen_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(username) DO UPDATE SET
                channel = excluded.channel,
                last_seen_at = CURRENT_TIMESTAMP
            """,
            (username, channel),
        )
        return {"channel": channel}

    def _irc_send(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        self.rates.check(username, "IRC message", 60, 60)
        body = clean_text(args.get("body"), name="IRC message", minimum=1, maximum=500)
        body = " ".join(body.splitlines())
        kind = args.get("kind", "message")
        if kind not in {"message", "action"}:
            raise BBSException("invalid IRC message type")
        row = conn.execute(
            "SELECT irc_channel FROM users WHERE username = ?", (username,)
        ).fetchone()
        channel = irc_channel_name(row["irc_channel"])
        present = conn.execute(
            """
            SELECT 1 FROM irc_presence
             WHERE username = ? AND channel = ?
            """,
            (username, channel),
        ).fetchone()
        if not present:
            raise BBSException("open IRC before sending a chat line")
        cur = conn.execute(
            """
            INSERT INTO irc_messages(channel, author, body, kind)
            VALUES (?, ?, ?, ?)
            """,
            (channel, username, body, kind),
        )
        message_id = int(cur.lastrowid)
        conn.execute(
            """
            INSERT OR IGNORE INTO irc_history(username, message_id)
            SELECT p.username, ?
             FROM irc_presence p
              JOIN users u ON u.username = p.username
             WHERE p.channel = ? AND u.active = 1
            """,
            (message_id, channel),
        )
        conn.execute(
            """
            DELETE FROM irc_history
             WHERE username IN (
                   SELECT username FROM irc_history
                    WHERE message_id = ?
             )
               AND message_id NOT IN (
                   SELECT message_id
                     FROM irc_history recent
                    WHERE recent.username = irc_history.username
                 ORDER BY message_id DESC
                    LIMIT 500
             )
            """,
            (message_id,),
        )
        conn.execute(
            """
            DELETE FROM irc_messages
             WHERE channel = ?
               AND id < COALESCE(
                   (SELECT id FROM irc_messages
                     WHERE channel = ?
                  ORDER BY id DESC
                     LIMIT 1 OFFSET 4999),
                   0
               )
            """,
            (channel, channel),
        )
        return {
            "id": message_id,
            "channel": channel,
            "author": username,
            "body": body,
            "kind": kind,
        }

    def _irc_settings(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        try:
            history_length = int(args.get("history_length"))
        except (TypeError, ValueError):
            raise BBSException("IRC history length must be a number")
        if not 25 <= history_length <= 500:
            raise BBSException("IRC history length must be 25-500 lines")

        def flag(name: str) -> int:
            value = args.get(name)
            if value not in {True, False, 0, 1}:
                raise BBSException(f"invalid IRC setting: {name}")
            return int(bool(value))

        timestamps = flag("timestamps")
        show_members = flag("show_members")
        mention_bell = flag("mention_bell")
        conn.execute(
            """
            UPDATE users
               SET irc_history_length = ?, irc_timestamps = ?,
                   irc_show_members = ?, irc_mention_bell = ?
             WHERE username = ?
            """,
            (
                history_length,
                timestamps,
                show_members,
                mention_bell,
                username,
            ),
        )
        return {
            "history_length": history_length,
            "timestamps": bool(timestamps),
            "show_members": bool(show_members),
            "mention_bell": bool(mention_bell),
        }

    def _irc_leave(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, bool]:
        changed = bool(
            conn.execute(
                "DELETE FROM irc_presence WHERE username = ?", (username,)
            ).rowcount
        )
        return {"left": True, "_event_changed": changed}

    def _attachments(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        rows = [
            dict(row)
            for row in conn.execute(
                """
                SELECT a.id, a.original_name, a.size_bytes, a.mime_type,
                       a.media_kind, a.sha256, a.created_at,
                       p.id AS post_id, p.author AS post_author,
                       t.id AS topic_id, t.title AS topic_title,
                       f.name AS forum_name
                  FROM attachments a
                  JOIN posts p ON p.id = a.post_id
                  JOIN topics t ON t.id = p.topic_id
                  JOIN forums f ON f.id = t.forum_id
              ORDER BY a.created_at DESC, a.id DESC
                 LIMIT 500
                """
            )
        ]
        return {"attachments": rows}

    def _directory(self, conn: sqlite3.Connection, username: str, args: dict[str, Any]) -> dict[str, Any]:
        include_inactive = bool(args.get("include_inactive", False))
        if include_inactive:
            self._require_admin(conn, username)
        active_filter = "" if include_inactive else "AND u.active = 1"
        users = [
            dict(row)
            for row in conn.execute(
                f"""
                SELECT u.username, u.display_name, u.role, u.active,
                       u.joined_at, u.last_seen_at,
                       COUNT(DISTINCT p.id) AS posts,
                       COUNT(DISTINCT t.id) AS topics
                  FROM users u
             LEFT JOIN posts p ON p.author = u.username
             LEFT JOIN topics t ON t.author = u.username
                 WHERE u.username != 'deleted_user' {active_filter}
              GROUP BY u.username
              ORDER BY CASE u.role WHEN 'admin' THEN 0 WHEN 'moderator' THEN 1 ELSE 2 END,
                       u.username COLLATE NOCASE
                 LIMIT 500
                """
            )
        ]
        return {"users": users}

    def _messages(self, conn: sqlite3.Connection, username: str, args: dict[str, Any]) -> dict[str, Any]:
        box = args.get("box", "inbox")
        if box not in {"inbox", "sent"}:
            raise BBSException("invalid mailbox")
        if box == "inbox":
            rows = conn.execute(
                """
                SELECT id, sender, recipient, subject, created_at,
                       CASE WHEN read_at IS NULL THEN 1 ELSE 0 END AS unread
                 FROM private_messages
                 WHERE recipient = ? AND recipient_deleted = 0
              ORDER BY created_at DESC, id DESC
                 LIMIT 300
                """,
                (username,),
            )
        else:
            rows = conn.execute(
                """
                SELECT id, sender, recipient, subject, created_at, 0 AS unread
                 FROM private_messages
                 WHERE sender = ? AND sender_deleted = 0
              ORDER BY created_at DESC, id DESC
                 LIMIT 300
                """,
                (username,),
            )
        unread = conn.execute(
            """
            SELECT COUNT(*) FROM private_messages
             WHERE recipient = ? AND read_at IS NULL
               AND recipient_deleted = 0
            """,
            (username,),
        ).fetchone()[0]
        return {"box": box, "unread": unread, "messages": [dict(row) for row in rows]}

    def _message(self, conn: sqlite3.Connection, username: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            message_id = int(args.get("message_id"))
        except (TypeError, ValueError):
            raise BBSException("invalid message")
        row = conn.execute(
            """
            SELECT id, sender, recipient, subject, body, created_at, read_at
              FROM private_messages
             WHERE id = ?
               AND (
                    (sender = ? AND sender_deleted = 0)
                    OR
                    (recipient = ? AND recipient_deleted = 0)
               )
            """,
            (message_id, username, username),
        ).fetchone()
        if not row:
            raise BBSException("message not found")
        if row["recipient"] == username and row["read_at"] is None:
            conn.execute(
                "UPDATE private_messages SET read_at = CURRENT_TIMESTAMP WHERE id = ?",
                (message_id,),
            )
        result = dict(row)
        result["_event_changed"] = (
            row["recipient"] == username and row["read_at"] is None
        )
        return result

    def _send_message(self, conn: sqlite3.Connection, username: str, args: dict[str, Any]) -> dict[str, int]:
        self.rates.check(username, "private message", 40, 3600)
        recipient = clean_text(
            args.get("recipient"), name="recipient", minimum=1, maximum=32
        ).lower()
        if not USERNAME_RE.fullmatch(recipient):
            raise BBSException("invalid recipient")
        if not conn.execute(
            "SELECT 1 FROM users WHERE username = ? AND active = 1",
            (recipient,),
        ).fetchone():
            raise BBSException("recipient not found")
        subject = clean_text(args.get("subject"), name="subject", minimum=1, maximum=120)
        body = clean_text(args.get("body"), name="message", minimum=1, maximum=12000)
        cur = conn.execute(
            """
            INSERT INTO private_messages(sender, recipient, subject, body)
            VALUES (?, ?, ?, ?)
            """,
            (username, recipient, subject, body),
        )
        return {"message_id": int(cur.lastrowid)}

    def _delete_message(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, int | str]:
        try:
            message_id = int(args.get("message_id"))
        except (TypeError, ValueError):
            raise BBSException("invalid message")
        box = args.get("box", "inbox")
        if box not in {"inbox", "sent"}:
            raise BBSException("invalid mailbox")
        owner_column = "recipient" if box == "inbox" else "sender"
        deleted_column = (
            "recipient_deleted" if box == "inbox" else "sender_deleted"
        )
        row = conn.execute(
            f"""
            SELECT id FROM private_messages
             WHERE id = ? AND {owner_column} = ? AND {deleted_column} = 0
            """,
            (message_id, username),
        ).fetchone()
        if not row:
            raise BBSException("message not found in this mailbox")
        conn.execute(
            f"UPDATE private_messages SET {deleted_column} = 1 WHERE id = ?",
            (message_id,),
        )
        conn.execute(
            """
            DELETE FROM private_messages
             WHERE id = ? AND sender_deleted = 1 AND recipient_deleted = 1
            """,
            (message_id,),
        )
        return {"message_id": message_id, "box": box}

    def _require_admin(self, conn: sqlite3.Connection, username: str) -> None:
        row = conn.execute(
            "SELECT role, active FROM users WHERE username = ?", (username,)
        ).fetchone()
        if not row or not row["active"] or row["role"] != "admin":
            raise BBSException("administrator access required")

    def _admin_notify_update(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, bool]:
        """Publish changes completed by the privileged OS-account helper."""

        self._require_admin(conn, username)
        return {"notified": True}

    def _admin_set_banner(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, str]:
        self._require_admin(conn, username)
        banner_name = clean_text(
            args.get("banner_name"),
            name="banner name",
            minimum=1,
            maximum=24,
        )
        if not BANNER_NAME_RE.fullmatch(banner_name):
            raise BBSException(
                "banner name may use letters, numbers, spaces, ., _ or -"
            )
        conn.execute(
            """
            INSERT INTO board_settings(key, value)
            VALUES ('banner_name', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (banner_name,),
        )
        return {"banner_name": banner_name}

    def _admin_forums(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        self._require_admin(conn, username)
        forums = [
            dict(row)
            for row in conn.execute(
                """
                SELECT f.id, f.slug, f.name, f.description, f.icon, f.sort_order,
                       COUNT(DISTINCT t.id) AS topics,
                       COUNT(DISTINCT p.id) AS posts
                  FROM forums f
             LEFT JOIN topics t ON t.forum_id = f.id
             LEFT JOIN posts p ON p.topic_id = t.id
              GROUP BY f.id
              ORDER BY f.sort_order, f.id
                """
            )
        ]
        topics_by_forum: dict[int, list[dict[str, Any]]] = {
            int(forum["id"]): [] for forum in forums
        }
        for row in conn.execute(
            """
            SELECT t.id, t.forum_id, t.title, t.author, t.updated_at,
                   COUNT(p.id) AS posts
              FROM topics t
         LEFT JOIN posts p ON p.topic_id = t.id
          GROUP BY t.id
          ORDER BY t.updated_at DESC, t.id DESC
            """
        ):
            topics_by_forum[int(row["forum_id"])].append(dict(row))
        for forum in forums:
            forum["topic_list"] = topics_by_forum[int(forum["id"])]
        return {"forums": forums}

    def _admin_create_forum(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        self._require_admin(conn, username)
        name = clean_text(
            args.get("name"), name="forum name", minimum=1, maximum=60
        )
        description = clean_text(
            args.get("description"),
            name="forum description",
            minimum=1,
            maximum=200,
        )
        icon = clean_text(
            args.get("icon") or "◆",
            name="forum icon",
            minimum=1,
            maximum=4,
        )
        base_slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48]
        if not base_slug:
            base_slug = "forum"
        slug = base_slug
        suffix = 2
        while conn.execute(
            "SELECT 1 FROM forums WHERE slug = ?", (slug,)
        ).fetchone():
            suffix_text = f"-{suffix}"
            slug = base_slug[: 48 - len(suffix_text)] + suffix_text
            suffix += 1
            if suffix > 999:
                raise BBSException("could not create a unique forum name")
        sort_order = int(
            conn.execute(
                "SELECT COALESCE(MAX(sort_order), 0) + 10 FROM forums"
            ).fetchone()[0]
        )
        cur = conn.execute(
            """
            INSERT INTO forums(slug, name, description, icon, sort_order)
            VALUES (?, ?, ?, ?, ?)
            """,
            (slug, name, description, icon, sort_order),
        )
        return {
            "forum_id": int(cur.lastrowid),
            "slug": slug,
            "name": name,
            "sort_order": sort_order,
        }

    def _admin_rename_forum(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        self._require_admin(conn, username)
        try:
            forum_id = int(args.get("forum_id"))
        except (TypeError, ValueError):
            raise BBSException("invalid forum")
        name = clean_text(
            args.get("name"), name="forum name", minimum=1, maximum=60
        )
        cur = conn.execute(
            "UPDATE forums SET name = ? WHERE id = ?", (name, forum_id)
        )
        if not cur.rowcount:
            raise BBSException("forum not found")
        return {"forum_id": forum_id, "name": name}

    def _admin_edit_forum(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        self._require_admin(conn, username)
        try:
            forum_id = int(args.get("forum_id"))
        except (TypeError, ValueError):
            raise BBSException("invalid forum")
        name = clean_text(
            args.get("name"), name="forum name", minimum=1, maximum=60
        )
        description = clean_text(
            args.get("description"),
            name="forum description",
            minimum=1,
            maximum=200,
        )
        cur = conn.execute(
            """
            UPDATE forums
               SET name = ?, description = ?
             WHERE id = ?
            """,
            (name, description, forum_id),
        )
        if not cur.rowcount:
            raise BBSException("forum not found")
        return {
            "forum_id": forum_id,
            "name": name,
            "description": description,
        }

    def _admin_move_forum(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        self._require_admin(conn, username)
        try:
            forum_id = int(args.get("forum_id"))
        except (TypeError, ValueError):
            raise BBSException("invalid forum")
        direction = args.get("direction")
        if direction not in {"up", "down"}:
            raise BBSException("forum direction must be up or down")
        rows = list(
            conn.execute(
                "SELECT id, sort_order FROM forums ORDER BY sort_order, id"
            )
        )
        current_index = next(
            (index for index, row in enumerate(rows) if row["id"] == forum_id),
            None,
        )
        if current_index is None:
            raise BBSException("forum not found")
        target_index = current_index + (-1 if direction == "up" else 1)
        if not 0 <= target_index < len(rows):
            raise BBSException(f"forum is already at the {direction} edge")
        current = rows[current_index]
        target = rows[target_index]
        temporary = min(int(row["sort_order"]) for row in rows) - 1000
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE forums SET sort_order = ? WHERE id = ?",
                (temporary, current["id"]),
            )
            conn.execute(
                "UPDATE forums SET sort_order = ? WHERE id = ?",
                (current["sort_order"], target["id"]),
            )
            conn.execute(
                "UPDATE forums SET sort_order = ? WHERE id = ?",
                (target["sort_order"], current["id"]),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return {
            "forum_id": forum_id,
            "direction": direction,
            "sort_order": int(target["sort_order"]),
        }

    def _admin_delete_forum(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        self._require_admin(conn, username)
        try:
            forum_id = int(args.get("forum_id"))
        except (TypeError, ValueError):
            raise BBSException("invalid forum")
        conn.execute("BEGIN IMMEDIATE")
        try:
            if (
                int(conn.execute("SELECT COUNT(*) FROM forums").fetchone()[0])
                <= 1
            ):
                raise BBSException("the final forum cannot be deleted")
            row = conn.execute(
                """
                SELECT f.name, COUNT(DISTINCT t.id) AS topics,
                       COUNT(DISTINCT p.id) AS posts
                  FROM forums f
             LEFT JOIN topics t ON t.forum_id = f.id
             LEFT JOIN posts p ON p.topic_id = t.id
                 WHERE f.id = ?
              GROUP BY f.id
                """,
                (forum_id,),
            ).fetchone()
            if not row:
                raise BBSException("forum not found")
            stored_names = [
                item["stored_name"]
                for item in conn.execute(
                    """
                    SELECT a.stored_name
                      FROM attachments a
                      JOIN posts p ON p.id = a.post_id
                      JOIN topics t ON t.id = p.topic_id
                     WHERE t.forum_id = ?
                    """,
                    (forum_id,),
                )
            ]
            conn.execute("DELETE FROM forums WHERE id = ?", (forum_id,))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        orphaned = self._remove_attachment_files(stored_names)
        return {
            "forum_id": forum_id,
            "name": row["name"],
            "topics": int(row["topics"]),
            "posts": int(row["posts"]),
            "orphaned_files": orphaned,
        }

    def _admin_rename_topic(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        self._require_admin(conn, username)
        try:
            topic_id = int(args.get("topic_id"))
        except (TypeError, ValueError):
            raise BBSException("invalid topic")
        title = clean_text(
            args.get("title"), name="topic title", minimum=1, maximum=120
        )
        cur = conn.execute(
            """
            UPDATE topics SET title = ?, updated_at = CURRENT_TIMESTAMP
             WHERE id = ?
            """,
            (title, topic_id),
        )
        if not cur.rowcount:
            raise BBSException("topic not found")
        return {"topic_id": topic_id, "title": title}

    def _admin_move_topic(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        self._require_admin(conn, username)
        try:
            topic_id = int(args.get("topic_id"))
            target_forum_id = int(args.get("target_forum_id"))
        except (TypeError, ValueError):
            raise BBSException("invalid topic or target forum")
        if not conn.execute(
            "SELECT 1 FROM forums WHERE id = ?", (target_forum_id,)
        ).fetchone():
            raise BBSException("target forum not found")
        row = conn.execute(
            "SELECT forum_id, title FROM topics WHERE id = ?", (topic_id,)
        ).fetchone()
        if not row:
            raise BBSException("topic not found")
        if int(row["forum_id"]) == target_forum_id:
            raise BBSException("topic is already in that forum")
        conn.execute(
            """
            UPDATE topics SET forum_id = ?, updated_at = CURRENT_TIMESTAMP
             WHERE id = ?
            """,
            (target_forum_id, topic_id),
        )
        return {
            "topic_id": topic_id,
            "title": row["title"],
            "forum_id": target_forum_id,
        }

    def _admin_edit_post(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        self._require_admin(conn, username)
        try:
            post_id = int(args.get("post_id"))
        except (TypeError, ValueError):
            raise BBSException("invalid post")
        body = clean_text(
            args.get("body"), name="post body", minimum=1, maximum=12000
        )
        row = conn.execute(
            "SELECT topic_id FROM posts WHERE id = ?", (post_id,)
        ).fetchone()
        if not row:
            raise BBSException("post not found")
        conn.execute(
            "UPDATE posts SET body = ?, edited_at = CURRENT_TIMESTAMP WHERE id = ?",
            (body, post_id),
        )
        conn.execute(
            "UPDATE topics SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (row["topic_id"],),
        )
        return {"post_id": post_id, "topic_id": int(row["topic_id"])}

    def _admin_move_post(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        self._require_admin(conn, username)
        try:
            post_id = int(args.get("post_id"))
            target_topic_id = int(args.get("target_topic_id"))
        except (TypeError, ValueError):
            raise BBSException("invalid post or target topic")
        row = conn.execute(
            """
            SELECT p.topic_id, p.author, p.is_opening
              FROM posts p WHERE p.id = ?
            """,
            (post_id,),
        ).fetchone()
        if not row:
            raise BBSException("post not found")
        if bool(row["is_opening"]):
            raise BBSException("move the topic instead of its opening post")
        if int(row["topic_id"]) == target_topic_id:
            raise BBSException("post is already in that topic")
        if not conn.execute(
            "SELECT 1 FROM topics WHERE id = ?", (target_topic_id,)
        ).fetchone():
            raise BBSException("target topic not found")
        old_topic_id = int(row["topic_id"])
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE posts SET parent_id = NULL WHERE parent_id = ?",
                (post_id,),
            )
            conn.execute(
                """
                UPDATE posts SET topic_id = ?, parent_id = NULL WHERE id = ?
                """,
                (target_topic_id, post_id),
            )
            conn.execute(
                """
                UPDATE topics SET updated_at = CURRENT_TIMESTAMP
                 WHERE id IN (?, ?)
                """,
                (old_topic_id, target_topic_id),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return {
            "post_id": post_id,
            "old_topic_id": old_topic_id,
            "topic_id": target_topic_id,
            "author": row["author"],
        }

    def _admin_update_user(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        self._require_admin(conn, username)
        target = clean_text(
            args.get("target_username"),
            name="username",
            minimum=1,
            maximum=32,
        ).lower()
        if target == "deleted_user":
            raise BBSException("reserved account cannot be modified")
        if not conn.execute(
            "SELECT 1 FROM users WHERE username = ?", (target,)
        ).fetchone():
            raise BBSException("user not found")
        display_name = clean_text(
            args.get("display_name"),
            name="display name",
            minimum=1,
            maximum=48,
        )
        role = args.get("role")
        if role not in {"member", "moderator", "admin"}:
            raise BBSException("invalid role")
        active_value = args.get("active")
        if active_value not in {True, False, 0, 1}:
            raise BBSException("invalid active status")
        active = int(bool(active_value))
        if target == username and (role != "admin" or not active):
            raise BBSException("you cannot demote or suspend your own admin account")
        conn.execute(
            """
            UPDATE users
               SET display_name = ?, role = ?, active = ?
             WHERE username = ?
            """,
            (display_name, role, active, target),
        )
        return {
            "username": target,
            "display_name": display_name,
            "role": role,
            "active": active,
        }

    def _admin_delete_user(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        self._require_admin(conn, username)
        target = clean_text(
            args.get("target_username"),
            name="username",
            minimum=1,
            maximum=32,
        ).lower()
        if target in {username, "deleted_user"}:
            raise BBSException("you cannot delete this account")
        if not conn.execute(
            "SELECT 1 FROM users WHERE username = ?", (target,)
        ).fetchone():
            raise BBSException("user not found")
        counts = dict(
            conn.execute(
                """
                SELECT (SELECT COUNT(*) FROM topics WHERE author = ?) AS topics,
                       (SELECT COUNT(*) FROM posts WHERE author = ?) AS posts,
                       (SELECT COUNT(*) FROM private_messages
                         WHERE sender = ? OR recipient = ?) AS messages
                """,
                (target, target, target, target),
            ).fetchone()
        )
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                INSERT INTO blocked_users(username, blocked_by, reason)
                VALUES (?, ?, 'deleted by administrator')
                ON CONFLICT(username) DO UPDATE SET
                    blocked_by = excluded.blocked_by,
                    reason = excluded.reason,
                    blocked_at = CURRENT_TIMESTAMP
                """,
                (target, username),
            )
            conn.execute(
                "DELETE FROM private_messages WHERE sender = ? OR recipient = ?",
                (target, target),
            )
            conn.execute(
                "UPDATE topics SET author = 'deleted_user' WHERE author = ?",
                (target,),
            )
            conn.execute(
                "UPDATE posts SET author = 'deleted_user' WHERE author = ?",
                (target,),
            )
            conn.execute(
                "UPDATE attachments SET uploader = 'deleted_user' WHERE uploader = ?",
                (target,),
            )
            conn.execute(
                "UPDATE irc_messages SET author = 'deleted_user' WHERE author = ?",
                (target,),
            )
            conn.execute("DELETE FROM users WHERE username = ?", (target,))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return {"username": target, "preserved": counts}

    def _admin_delete_topic(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        self._require_admin(conn, username)
        try:
            topic_id = int(args.get("topic_id"))
        except (TypeError, ValueError):
            raise BBSException("invalid topic")
        row = conn.execute(
            "SELECT title FROM topics WHERE id = ?", (topic_id,)
        ).fetchone()
        if not row:
            raise BBSException("topic not found")
        stored_names = [
            item["stored_name"]
            for item in conn.execute(
                """
                SELECT a.stored_name
                  FROM attachments a JOIN posts p ON p.id = a.post_id
                 WHERE p.topic_id = ?
                """,
                (topic_id,),
            )
        ]
        conn.execute("DELETE FROM topics WHERE id = ?", (topic_id,))
        orphaned = self._remove_attachment_files(stored_names)
        return {
            "topic_id": topic_id,
            "title": row["title"],
            "orphaned_files": orphaned,
        }

    def _admin_delete_post(
        self, conn: sqlite3.Connection, username: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        self._require_admin(conn, username)
        try:
            post_id = int(args.get("post_id"))
        except (TypeError, ValueError):
            raise BBSException("invalid post")
        row = conn.execute(
            """
            SELECT p.topic_id, p.author, p.is_opening
              FROM posts p WHERE p.id = ?
            """,
            (post_id,),
        ).fetchone()
        if not row:
            raise BBSException("post not found")
        if bool(row["is_opening"]):
            raise BBSException("delete the topic to remove its opening post")
        stored_names = [
            item["stored_name"]
            for item in conn.execute(
                "SELECT stored_name FROM attachments WHERE post_id = ?",
                (post_id,),
            )
        ]
        conn.execute("DELETE FROM posts WHERE id = ?", (post_id,))
        conn.execute(
            """
            UPDATE topics
               SET updated_at = COALESCE(
                   (SELECT MAX(created_at) FROM posts WHERE topic_id = ?),
                   updated_at
               )
             WHERE id = ?
            """,
            (row["topic_id"], row["topic_id"]),
        )
        orphaned = self._remove_attachment_files(stored_names)
        return {
            "post_id": post_id,
            "topic_id": row["topic_id"],
            "author": row["author"],
            "orphaned_files": orphaned,
        }

    def _remove_attachment_files(self, stored_names: list[str]) -> int:
        failures = 0
        for stored_name in stored_names:
            if Path(stored_name).name != stored_name:
                failures += 1
                continue
            try:
                (self.attachments_dir / stored_name).unlink(missing_ok=True)
            except OSError:
                failures += 1
        return failures

    def _can_attach(self, conn: sqlite3.Connection, username: str, post_id: int) -> None:
        row = conn.execute(
            """
            SELECT p.author, u.role
              FROM posts p JOIN users u ON u.username = ?
             WHERE p.id = ?
            """,
            (username, post_id),
        ).fetchone()
        if not row:
            raise BBSException("post not found")
        if row["author"] != username and row["role"] not in {"moderator", "admin"}:
            raise BBSException("you can attach only to your own post")

    def _upload_begin(self, conn: sqlite3.Connection, username: str, args: dict[str, Any]) -> dict[str, Any]:
        self.rates.check(username, "attachment", 20, 3600)
        try:
            post_id = int(args.get("post_id"))
            size = int(args.get("size"))
        except (TypeError, ValueError):
            raise BBSException("invalid upload metadata")
        self._can_attach(conn, username, post_id)
        if size < 0 or size > self.max_upload_bytes:
            raise BBSException(f"file exceeds {self.max_upload_bytes // 1024 // 1024} MB limit")
        original_name = safe_filename(args.get("filename"))
        mime_type = clean_text(
            args.get("mime_type") or "application/octet-stream",
            name="media type",
            minimum=1,
            maximum=120,
        )
        token = secrets.token_urlsafe(24)
        temp_path = self.incoming_dir / f"{token}.part"
        fd = os.open(temp_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        with self.upload_lock:
            self.uploads[token] = {
                "username": username,
                "post_id": post_id,
                "size": size,
                "received": 0,
                "filename": original_name,
                "mime_type": mime_type,
                "path": temp_path,
                "hasher": hashlib.sha256(),
                "created": time.monotonic(),
            }
        return {"token": token, "chunk_size": 384 * 1024}

    def _upload_state(self, username: str, token: Any) -> dict[str, Any]:
        if not isinstance(token, str):
            raise BBSException("invalid upload token")
        with self.upload_lock:
            state = self.uploads.get(token)
        if not state or state["username"] != username:
            raise BBSException("upload session expired")
        return state

    def _upload_chunk(self, conn: sqlite3.Connection, username: str, args: dict[str, Any]) -> dict[str, int]:
        token = args.get("token")
        state = self._upload_state(username, token)
        try:
            offset = int(args.get("offset"))
            chunk = base64.b64decode(args.get("data"), validate=True)
        except (TypeError, ValueError):
            raise BBSException("invalid upload chunk")
        with self.upload_lock:
            if offset != state["received"]:
                raise BBSException("upload offset mismatch")
            if state["received"] + len(chunk) > state["size"]:
                raise BBSException("upload exceeds declared size")
            with open(state["path"], "ab", buffering=0) as stream:
                stream.write(chunk)
            state["hasher"].update(chunk)
            state["received"] += len(chunk)
            received = state["received"]
        return {"received": received}

    def _upload_finish(self, conn: sqlite3.Connection, username: str, args: dict[str, Any]) -> dict[str, Any]:
        token = args.get("token")
        state = self._upload_state(username, token)
        with self.upload_lock:
            if state["received"] != state["size"]:
                raise BBSException("upload is incomplete")
            digest = state["hasher"].hexdigest()
            ext = Path(state["filename"]).suffix.lower()[:12]
            stored_name = f"{digest[:16]}-{secrets.token_hex(8)}{ext}"
            final_path = self.attachments_dir / stored_name
            os.replace(state["path"], final_path)
            os.chmod(final_path, 0o600)
            del self.uploads[token]
        kind = media_kind(state["mime_type"])
        try:
            cur = conn.execute(
                """
                INSERT INTO attachments(
                    post_id, uploader, stored_name, original_name, size_bytes,
                    mime_type, media_kind, sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    state["post_id"],
                    username,
                    stored_name,
                    state["filename"],
                    state["size"],
                    state["mime_type"],
                    kind,
                    digest,
                ),
            )
        except Exception:
            final_path.unlink(missing_ok=True)
            raise
        return {
            "attachment_id": int(cur.lastrowid),
            "filename": state["filename"],
            "sha256": digest,
            "media_kind": kind,
        }

    def _download_chunk(self, conn: sqlite3.Connection, username: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            attachment_id = int(args.get("attachment_id"))
            offset = int(args.get("offset", 0))
            length = min(int(args.get("length", 384 * 1024)), 384 * 1024)
        except (TypeError, ValueError):
            raise BBSException("invalid download request")
        if offset < 0 or length < 1:
            raise BBSException("invalid download range")
        row = conn.execute(
            """
            SELECT original_name, stored_name, size_bytes, sha256
              FROM attachments WHERE id = ?
            """,
            (attachment_id,),
        ).fetchone()
        if not row:
            raise BBSException("attachment not found")
        path = self.attachments_dir / row["stored_name"]
        if not path.is_file():
            raise BBSException("attachment data is missing")
        with open(path, "rb") as stream:
            stream.seek(offset)
            chunk = stream.read(length)
        return {
            "filename": row["original_name"],
            "size": row["size_bytes"],
            "sha256": row["sha256"],
            "offset": offset,
            "data": base64.b64encode(chunk).decode("ascii"),
            "done": offset + len(chunk) >= row["size_bytes"],
        }
