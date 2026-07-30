from __future__ import annotations

import sqlite3
from pathlib import Path


SCHEMA = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS users (
    username TEXT PRIMARY KEY
        CHECK(length(username) BETWEEN 1 AND 32),
    display_name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'member'
        CHECK(role IN ('member', 'moderator', 'admin')),
    theme TEXT NOT NULL DEFAULT 'neon'
        CHECK(theme IN ('neon', 'amber', 'cyan', 'synthwave', 'ice', 'red')),
    image_mode TEXT NOT NULL DEFAULT 'text'
        CHECK(image_mode IN ('text', 'kitty', 'iterm2', 'sixel')),
    irc_history_length INTEGER NOT NULL DEFAULT 500
        CHECK(irc_history_length BETWEEN 25 AND 500),
    irc_timestamps INTEGER NOT NULL DEFAULT 1 CHECK(irc_timestamps IN (0, 1)),
    irc_show_members INTEGER NOT NULL DEFAULT 1 CHECK(irc_show_members IN (0, 1)),
    irc_mention_bell INTEGER NOT NULL DEFAULT 0 CHECK(irc_mention_bell IN (0, 1)),
    irc_channel TEXT NOT NULL DEFAULT 'lobby',
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0, 1)),
    joined_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS forums (
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    icon TEXT NOT NULL,
    sort_order INTEGER NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS topics (
    id INTEGER PRIMARY KEY,
    forum_id INTEGER NOT NULL REFERENCES forums(id) ON DELETE CASCADE,
    author TEXT NOT NULL REFERENCES users(username),
    title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 120),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    pinned INTEGER NOT NULL DEFAULT 0 CHECK(pinned IN (0, 1)),
    locked INTEGER NOT NULL DEFAULT 0 CHECK(locked IN (0, 1))
);

CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY,
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    author TEXT NOT NULL REFERENCES users(username),
    body TEXT NOT NULL CHECK(length(body) BETWEEN 1 AND 12000),
    parent_id INTEGER REFERENCES posts(id) ON DELETE SET NULL,
    is_opening INTEGER NOT NULL DEFAULT 0 CHECK(is_opening IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    edited_at TEXT
);

CREATE TABLE IF NOT EXISTS attachments (
    id INTEGER PRIMARY KEY,
    post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    uploader TEXT NOT NULL REFERENCES users(username),
    stored_name TEXT NOT NULL UNIQUE,
    original_name TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK(size_bytes >= 0),
    mime_type TEXT NOT NULL,
    media_kind TEXT NOT NULL CHECK(media_kind IN ('image', 'video', 'file')),
    sha256 TEXT NOT NULL CHECK(length(sha256) = 64),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS topic_reads (
    username TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    read_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(username, topic_id)
);

CREATE TABLE IF NOT EXISTS private_messages (
    id INTEGER PRIMARY KEY,
    sender TEXT NOT NULL REFERENCES users(username),
    recipient TEXT NOT NULL REFERENCES users(username),
    subject TEXT NOT NULL CHECK(length(subject) BETWEEN 1 AND 120),
    body TEXT NOT NULL CHECK(length(body) BETWEEN 1 AND 12000),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    read_at TEXT,
    sender_deleted INTEGER NOT NULL DEFAULT 0
        CHECK(sender_deleted IN (0, 1)),
    recipient_deleted INTEGER NOT NULL DEFAULT 0
        CHECK(recipient_deleted IN (0, 1))
);

CREATE TABLE IF NOT EXISTS blocked_users (
    username TEXT PRIMARY KEY,
    blocked_by TEXT NOT NULL,
    reason TEXT NOT NULL,
    blocked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS board_settings (
    key TEXT PRIMARY KEY CHECK(length(key) BETWEEN 1 AND 64),
    value TEXT NOT NULL CHECK(length(value) BETWEEN 1 AND 1000)
);

CREATE TABLE IF NOT EXISTS irc_channels (
    name TEXT PRIMARY KEY CHECK(length(name) BETWEEN 1 AND 32),
    topic TEXT NOT NULL CHECK(length(topic) BETWEEN 1 AND 160),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS irc_messages (
    id INTEGER PRIMARY KEY,
    channel TEXT NOT NULL REFERENCES irc_channels(name) ON DELETE CASCADE,
    author TEXT NOT NULL REFERENCES users(username),
    body TEXT NOT NULL CHECK(length(body) BETWEEN 1 AND 500),
    kind TEXT NOT NULL DEFAULT 'message'
        CHECK(kind IN ('message', 'action')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS irc_presence (
    username TEXT PRIMARY KEY REFERENCES users(username) ON DELETE CASCADE,
    channel TEXT NOT NULL REFERENCES irc_channels(name) ON DELETE CASCADE,
    last_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS irc_history (
    username TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
    message_id INTEGER NOT NULL REFERENCES irc_messages(id) ON DELETE CASCADE,
    seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(username, message_id)
);

CREATE INDEX IF NOT EXISTS idx_topics_forum_updated
    ON topics(forum_id, pinned DESC, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_posts_topic_created
    ON posts(topic_id, created_at);
CREATE INDEX IF NOT EXISTS idx_attachments_post
    ON attachments(post_id);
CREATE INDEX IF NOT EXISTS idx_messages_recipient_created
    ON private_messages(recipient, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_messages_sender_created
    ON private_messages(sender, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_irc_messages_channel_id
    ON irc_messages(channel, id DESC);
CREATE INDEX IF NOT EXISTS idx_irc_presence_channel_seen
    ON irc_presence(channel, last_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_irc_history_user_message
    ON irc_history(username, message_id DESC);
"""


DEFAULT_FORUMS = (
    ("general", "General Transmission", "Introductions, news, and anything worth broadcasting.", "◆", 10),
    ("tech", "Tech Lab", "Code, hardware, radio, networking, and Raspberry Pi projects.", "⌁", 20),
    ("creative", "Creative Circuit", "Art, music, photography, writing, and strange experiments.", "✦", 30),
    ("market", "Swap Meet", "Trade gear, share useful finds, and post wanted notices.", "¤", 40),
    ("offtopic", "After Dark", "Games, stories, humor, and late-night terminal chatter.", "☾", 50),
)

DEFAULT_IRC_CHANNELS = (
    ("lobby", "CataclysmBBS lobby — say hello and watch the signal."),
    ("tech", "Code, hardware, radio, networks, and terminal experiments."),
    ("after-dark", "Late-night chatter from the edge of the Cataclysm."),
)


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def initialize(path: str | Path) -> None:
    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
        if "theme" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN theme TEXT NOT NULL DEFAULT 'neon'")
        if "image_mode" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN image_mode TEXT NOT NULL DEFAULT 'text'")
        if "irc_history_length" not in columns:
            conn.execute(
                "ALTER TABLE users ADD COLUMN irc_history_length "
                "INTEGER NOT NULL DEFAULT 500"
            )
        if "irc_timestamps" not in columns:
            conn.execute(
                "ALTER TABLE users ADD COLUMN irc_timestamps "
                "INTEGER NOT NULL DEFAULT 1"
            )
        if "irc_show_members" not in columns:
            conn.execute(
                "ALTER TABLE users ADD COLUMN irc_show_members "
                "INTEGER NOT NULL DEFAULT 1"
            )
        if "irc_mention_bell" not in columns:
            conn.execute(
                "ALTER TABLE users ADD COLUMN irc_mention_bell "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "irc_channel" not in columns:
            conn.execute(
                "ALTER TABLE users ADD COLUMN irc_channel "
                "TEXT NOT NULL DEFAULT 'lobby'"
            )
        if "active" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
        message_columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(private_messages)")
        }
        if "sender_deleted" not in message_columns:
            conn.execute(
                "ALTER TABLE private_messages ADD COLUMN sender_deleted "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "recipient_deleted" not in message_columns:
            conn.execute(
                "ALTER TABLE private_messages ADD COLUMN recipient_deleted "
                "INTEGER NOT NULL DEFAULT 0"
            )
        post_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(posts)")
        }
        if "is_opening" not in post_columns:
            conn.execute(
                "ALTER TABLE posts ADD COLUMN is_opening "
                "INTEGER NOT NULL DEFAULT 0 CHECK(is_opening IN (0, 1))"
            )
        conn.execute(
            """
            UPDATE posts
               SET is_opening = 1
             WHERE id IN (
                 SELECT MIN(id) FROM posts GROUP BY topic_id
             )
               AND NOT EXISTS (
                   SELECT 1
                     FROM posts marked
                    WHERE marked.topic_id = posts.topic_id
                      AND marked.is_opening = 1
               )
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS one_opening_post_per_topic
                ON posts(topic_id) WHERE is_opening = 1
            """
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO users(
                username, display_name, role, theme, active
            ) VALUES ('deleted_user', 'Deleted User', 'member', 'neon', 0)
            """
        )
        conn.executemany(
            """
            INSERT OR IGNORE INTO forums(slug, name, description, icon, sort_order)
            VALUES (?, ?, ?, ?, ?)
            """,
            DEFAULT_FORUMS,
        )
        conn.executemany(
            """
            INSERT OR IGNORE INTO irc_channels(name, topic)
            VALUES (?, ?)
            """,
            DEFAULT_IRC_CHANNELS,
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO board_settings(key, value)
            VALUES ('banner_name', 'CataclysmBBS')
            """
        )
    finally:
        conn.close()
