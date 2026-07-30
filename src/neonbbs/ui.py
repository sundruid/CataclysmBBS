from __future__ import annotations

import argparse
import curses
import curses.textpad
import datetime as dt
import os
import sys
import textwrap
from pathlib import Path
from typing import Any

from . import __version__
from .client import BBSClient, ClientError


THEMES: dict[str, dict[str, Any]] = {
    "neon": {
        "name": "Neon Terminal",
        "primary": curses.COLOR_GREEN,
        "accent": curses.COLOR_CYAN,
        "tag": "GREEN",
    },
    "amber": {
        "name": "Amber Phosphor",
        "primary": curses.COLOR_YELLOW,
        "accent": curses.COLOR_RED,
        "tag": "AMBER",
    },
    "cyan": {
        "name": "Electric Cyan",
        "primary": curses.COLOR_CYAN,
        "accent": curses.COLOR_BLUE,
        "tag": "CYAN",
    },
    "synthwave": {
        "name": "Synthwave",
        "primary": curses.COLOR_MAGENTA,
        "accent": curses.COLOR_CYAN,
        "tag": "MAGENTA",
    },
    "ice": {
        "name": "Ice Blue",
        "primary": curses.COLOR_WHITE,
        "accent": curses.COLOR_CYAN,
        "tag": "ICE",
    },
    "red": {
        "name": "Red Alert",
        "primary": curses.COLOR_RED,
        "accent": curses.COLOR_YELLOW,
        "tag": "RED",
    },
}

BIG_LOGO = (
    "  ____      _             _                      ____  ____  ____  ",
    " / ___|__ _| |_ __ _  ___| |_   _ ___ _ __ ___ | __ )| __ )/ ___| ",
    "| |   / _` | __/ _` |/ __| | | | / __| '_ ` _ \\|  _ \\|  _ \\___ \\ ",
    "| |__| (_| | || (_| | (__| | |_| \\__ \\ | | | | | |_) | |_) |__) |",
    " \\____\\__,_|\\__\\__,_|\\___|_|\\__, |___/_| |_| |_|____/|____/|____/ ",
    "                            |___/       CataclysmBBS                ",
)


def clipped(value: Any, width: int) -> str:
    text = str(value)
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width == 1:
        return "…"
    return text[: width - 1] + "…"


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{size}B"


def short_time(value: str) -> str:
    if not value:
        return ""
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.strftime("%b %d %H:%M")
    except ValueError:
        return value[:16]


def wrap_body(value: str, width: int) -> list[str]:
    lines: list[str] = []
    for paragraph in value.splitlines() or [""]:
        lines.extend(
            textwrap.wrap(
                paragraph,
                width=max(8, width),
                replace_whitespace=False,
                drop_whitespace=True,
            )
            or [""]
        )
    return lines


def build_home_snapshot(data: dict[str, Any], width: int, height: int) -> str:
    width = max(48, width)
    height = max(16, height)
    canvas = [[" " for _ in range(width)] for _ in range(height)]

    def put(y: int, x: int, text: str) -> None:
        if y < 0 or y >= height or x >= width:
            return
        for index, char in enumerate(text):
            target = x + index
            if 0 <= target < width:
                canvas[y][target] = char

    put(0, 0, "┌" + "─" * (width - 2) + "┐")
    for y in range(1, height - 1):
        put(y, 0, "│")
        put(y, width - 1, "│")
    put(height - 1, 0, "└" + "─" * (width - 2) + "┘")
    if width >= 82 and height >= 25:
        for index, line in enumerate(BIG_LOGO):
            put(1 + index, 3, clipped(line, width - 6))
        cursor = 7
    else:
        put(1, 3, "CataclysmBBS  ::  THE SIGNAL IS LIVE")
        cursor = 3
    profile = data["profile"]
    stats = data["stats"]
    put(
        cursor,
        3,
        clipped(
            f"NODE 01  USER @{profile['username']} [{profile['role'].upper()}]   "
            f"{stats['users']} USERS / {stats['topics']} TOPICS / {stats['posts']} POSTS",
            width - 6,
        ),
    )
    put(cursor + 1, 2, "├" + "─" * (width - 4) + "┤")
    put(cursor + 2, 3, "CHANNELS")
    y = cursor + 3
    for forum in data["forums"]:
        unread = f"{forum['unread']} NEW" if forum["unread"] else "CLEAR"
        left = f" {forum['icon']} {forum['name']}"
        right = f"{forum['topics']}T {forum['posts']}P  {unread} "
        gap = max(1, width - 4 - len(left) - len(right))
        put(y, 2, clipped(left + " " * gap + right, width - 4))
        y += 1
        if y >= height - 5:
            break
    if y < height - 3:
        put(y, 2, "├" + "─" * (width - 4) + "┤")
        put(y + 1, 3, "LATEST SIGNALS")
        y += 2
        for topic in data["recent"][: max(0, height - y - 2)]:
            put(
                y,
                3,
                clipped(
                    f"› {topic['title']}  // @{topic['author']}  [{topic['forum_name']}]",
                    width - 6,
                ),
            )
            y += 1
    put(height - 2, 2, clipped(" [M]ain [F]orums [P]rivate [U]sers [X]fers [S]earch [T]heme [H]elp [Q]uit ", width - 4))
    return "\n".join("".join(row).rstrip() for row in canvas)


class App:
    def __init__(self, screen: curses.window, client: BBSClient):
        self.screen = screen
        self.client = client
        self.theme = "neon"
        self.view = "home"
        self.data: dict[str, Any] = {}
        self.home: dict[str, Any] = {}
        self.selected = 0
        self.message = ""
        self.message_error = False
        self.running = True
        self.previous_view = "home"
        self.topic_return: tuple[str, dict[str, Any], int] | None = None
        self.uploads_dir = Path.home() / "bbs-files" / "uploads"
        self.downloads_dir = Path.home() / "bbs-files" / "downloads"
        self.uploads_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.downloads_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    def start(self) -> None:
        curses.curs_set(0)
        curses.noecho()
        curses.cbreak()
        self.screen.keypad(True)
        self.screen.timeout(-1)
        try:
            curses.use_default_colors()
        except curses.error:
            pass
        self.refresh_home()
        while self.running:
            self.apply_theme()
            self.draw()
            key = self.screen.get_wch()
            self.handle_key(key)

    def apply_theme(self) -> None:
        theme = THEMES.get(self.theme, THEMES["neon"])
        bg = -1
        try:
            curses.init_pair(1, theme["primary"], bg)
            curses.init_pair(2, theme["accent"], bg)
            curses.init_pair(3, curses.COLOR_BLACK, theme["primary"])
            curses.init_pair(4, curses.COLOR_WHITE, bg)
            curses.init_pair(5, curses.COLOR_RED, bg)
        except curses.error:
            pass

    @property
    def primary(self) -> int:
        return curses.color_pair(1)

    @property
    def bright(self) -> int:
        return curses.color_pair(1) | curses.A_BOLD

    @property
    def accent(self) -> int:
        return curses.color_pair(2) | curses.A_BOLD

    @property
    def selected_attr(self) -> int:
        return curses.color_pair(3) | curses.A_BOLD

    def add(self, y: int, x: int, text: Any, attr: int = 0, width: int | None = None) -> None:
        height, screen_width = self.screen.getmaxyx()
        if y < 0 or y >= height or x < 0 or x >= screen_width:
            return
        available = screen_width - x - 1
        if width is not None:
            available = min(available, width)
        if available <= 0:
            return
        try:
            self.screen.addnstr(y, x, str(text), available, attr)
        except curses.error:
            pass

    def hline(self, y: int, x: int, width: int, char: str = "─", attr: int = 0) -> None:
        self.add(y, x, char * max(0, width), attr, width)

    def border(self, title: str = "") -> None:
        height, width = self.screen.getmaxyx()
        if height < 2 or width < 2:
            return
        self.add(0, 0, "┌" + "─" * (width - 2) + "┐", self.primary)
        for y in range(1, height - 1):
            self.add(y, 0, "│", self.primary)
            self.add(y, width - 1, "│", self.primary)
        self.add(height - 1, 0, "└" + "─" * (width - 2) + "┘", self.primary)
        if title:
            self.add(0, 3, f" {title} ", self.bright)

    def status(self, keys: str) -> None:
        height, width = self.screen.getmaxyx()
        context = self.message or keys
        context_attr = curses.color_pair(5) | curses.A_BOLD if self.message_error else self.primary
        standard = "[M]ain [F]orums [P]rivate [U]sers [X]fers [S]earch [T]heme [H]elp [Q]uit"
        self.add(height - 3, 2, " " * (width - 4), context_attr)
        self.add(height - 3, 2, clipped(f" {context} ", width - 4), context_attr)
        self.add(height - 2, 2, " " * (width - 4), self.selected_attr)
        self.add(height - 2, 2, clipped(f" {standard} ", width - 4), self.selected_attr)

    def set_message(self, message: str, error: bool = False) -> None:
        self.message = message
        self.message_error = error

    def clear_message(self) -> None:
        self.message = ""
        self.message_error = False

    def refresh_home(self) -> None:
        try:
            self.home = self.client.call("home")
            self.theme = self.home["profile"].get("theme", "neon")
            if self.view == "home":
                self.data = self.home
        except ClientError as exc:
            self.set_message(str(exc), True)

    def draw(self) -> None:
        self.screen.erase()
        height, width = self.screen.getmaxyx()
        if height < 14 or width < 48:
            self.border("CataclysmBBS")
            self.add(3, 3, "TERMINAL WINDOW TOO SMALL", self.accent)
            self.add(5, 3, f"Current: {width}x{height}", self.primary)
            self.add(6, 3, "Minimum: 48x14", self.primary)
            self.status("Q EXIT")
            self.screen.refresh()
            return
        {
            "home": self.draw_home,
            "forum": self.draw_forum,
            "topic": self.draw_topic,
            "search": self.draw_search,
            "files": self.draw_files,
            "help": self.draw_help,
            "directory": self.draw_directory,
            "messages": self.draw_messages,
            "message": self.draw_message,
        }.get(self.view, self.draw_home)()
        self.screen.refresh()

    def draw_home(self) -> None:
        height, width = self.screen.getmaxyx()
        self.border("CataclysmBBS // MAIN NODE")
        cursor = 1
        if width >= 88 and height >= 28:
            for index, line in enumerate(BIG_LOGO):
                self.add(cursor + index, 3, line, self.bright)
            now = dt.datetime.now().astimezone()
            self.add(2, width - 29, "╭─ SYSTEM CLOCK ─────────╮", self.accent)
            self.add(3, width - 29, f"│ {now:%Y-%m-%d  %H:%M:%S} │", self.primary)
            self.add(4, width - 29, "╰────────────────────────╯", self.accent)
            cursor += 6
        else:
            self.add(cursor, 3, "CataclysmBBS", self.bright | curses.A_BOLD)
            self.add(cursor, 15, "THE SIGNAL IS LIVE", self.accent)
            cursor += 2
        profile = self.home.get("profile", {})
        stats = self.home.get("stats", {})
        banner = (
            f" NODE 01  @{profile.get('username', '?')} [{profile.get('role', 'member').upper()}] "
            f" :: {stats.get('users', 0)} USERS  {stats.get('topics', 0)} TOPICS  "
            f"{stats.get('posts', 0)} POSTS  {stats.get('files', 0)} FILES  "
            f"{stats.get('unread_messages', 0)} MAIL "
        )
        self.add(cursor, 1, " " * (width - 2), self.selected_attr)
        self.add(cursor, 2, clipped(banner, width - 4), self.selected_attr)
        cursor += 2
        self.add(cursor, 3, "CHANNEL MATRIX", self.accent)
        cursor += 1
        forums = self.home.get("forums", [])
        max_forums = max(1, min(len(forums), height - cursor - 7))
        self.selected = min(self.selected, max(0, len(forums) - 1))
        for index, forum in enumerate(forums[:max_forums]):
            is_selected = index == self.selected
            attr = self.selected_attr if is_selected else self.primary
            marker = "▶" if is_selected else " "
            unread = f"{forum['unread']} NEW" if forum["unread"] else "CLEAR"
            counts = f"{forum['topics']:>3} TOPICS  {forum['posts']:>4} POSTS  {unread:>7}"
            if width >= 86:
                name_width = 28
                left = clipped(f"{marker} {forum['icon']}  {forum['name']}", name_width).ljust(name_width)
                desc_width = width - name_width - len(counts) - 9
                row = f" {left} {clipped(forum['description'], desc_width).ljust(desc_width)} {counts} "
            else:
                available = width - len(counts) - 7
                forum_label = f"{marker} {forum['icon']} {forum['name']}"
                row = f" {clipped(forum_label, available).ljust(available)} {counts} "
            self.add(cursor + index, 2, row.ljust(width - 4), attr, width - 4)
        cursor += max_forums + 1
        if cursor < height - 4:
            self.hline(cursor, 2, width - 4, "─", self.primary)
            self.add(cursor, 4, " LATEST SIGNALS ", self.accent)
            cursor += 1
            for topic in self.home.get("recent", [])[: max(0, height - cursor - 3)]:
                row = f" › {topic['title']}  // @{topic['author']}  [{topic['forum_name']}]"
                self.add(cursor, 3, clipped(row, width - 6), self.primary)
                cursor += 1
        self.status("[↑↓] Move  [Enter] Open forum  [N]ew topic")

    def draw_forum(self) -> None:
        height, width = self.screen.getmaxyx()
        forum = self.data.get("forum", {})
        self.border(f"{forum.get('icon', '◆')} {forum.get('name', 'FORUM').upper()}")
        self.add(2, 3, clipped(forum.get("description", ""), width - 6), self.primary)
        self.hline(4, 2, width - 4, "─", self.primary)
        self.add(4, 4, " TOPIC FEED ", self.accent)
        topics = self.data.get("topics", [])
        self.selected = min(self.selected, max(0, len(topics) - 1))
        if not topics:
            self.add(7, 4, "NO SIGNALS YET. PRESS N TO START THE FIRST TOPIC.", self.accent)
        visible = max(1, height - 9)
        start = max(0, min(self.selected - visible // 2, len(topics) - visible))
        for line, topic in enumerate(topics[start : start + visible]):
            index = start + line
            attr = self.selected_attr if index == self.selected else self.primary
            marker = "▶" if index == self.selected else " "
            flags = ("◆" if topic["pinned"] else " ") + ("L" if topic["locked"] else " ")
            unread = "NEW" if topic["unread"] else "   "
            right = f"{topic['replies']:>3}R  {unread}  {short_time(topic['updated_at'])}"
            left_width = max(8, width - len(right) - 9)
            left = clipped(f"{marker}{flags} {topic['title']} // @{topic['author']}", left_width)
            self.add(6 + line, 2, f" {left.ljust(left_width)} {right} ".ljust(width - 4), attr, width - 4)
        self.status("[↑↓] Move  [Enter] Read  [N]ew topic  [B]ack")

    def draw_topic(self) -> None:
        height, width = self.screen.getmaxyx()
        topic = self.data.get("topic", {})
        posts = self.data.get("posts", [])
        self.border(f"{topic.get('forum_icon', '◆')} {topic.get('title', 'TOPIC')}")
        self.add(
            2,
            3,
            clipped(
                f"{topic.get('forum_name', '')}  // STARTED BY @{topic.get('author', '')}  "
                f"// {len(posts)} POSTS",
                width - 6,
            ),
            self.accent,
        )
        self.selected = min(self.selected, max(0, len(posts) - 1))
        cards: list[tuple[int, list[tuple[str, int]]]] = []
        card_width = width - 8
        for index, post in enumerate(posts):
            lines: list[tuple[str, int]] = []
            selected = index == self.selected
            head_attr = self.selected_attr if selected else self.accent
            header = (
                f" {'▶' if selected else ' '} POST #{post['id']}  @{post['author']}  "
                f"{short_time(post['created_at'])}"
            )
            lines.append((header.ljust(card_width), head_attr))
            for body_line in wrap_body(post["body"], card_width - 4):
                lines.append((f"   {body_line}", self.primary))
            for attachment in post.get("attachments", []):
                tag = {"image": "IMG", "video": "VID", "file": "FILE"}[attachment["media_kind"]]
                lines.append(
                    (
                        f"   [{tag}] {attachment['original_name']}  "
                        f"{human_size(attachment['size_bytes'])}  #{attachment['id']}",
                        self.accent,
                    )
                )
            lines.append(("─" * card_width, self.primary))
            cards.append((index, lines))
        available = height - 7
        before = sum(len(lines) for _, lines in cards[: self.selected])
        selected_height = len(cards[self.selected][1]) if cards else 0
        offset = max(0, before - max(0, (available - selected_height) // 2))
        all_lines = [item for _, card in cards for item in card]
        for line_number, (text, attr) in enumerate(all_lines[offset : offset + available]):
            self.add(4 + line_number, 4, clipped(text, card_width), attr, card_width)
        self.status("[↑↓] Select post  [R]eply  [A]ttach  [D]ownload  [B]ack")

    def draw_search(self) -> None:
        height, width = self.screen.getmaxyx()
        query = self.data.get("query", "")
        self.border(f"SEARCH // {query}")
        results = self.data.get("results", [])
        self.selected = min(self.selected, max(0, len(results) - 1))
        self.add(2, 3, f"{len(results)} MATCHING SIGNALS", self.accent)
        if not results:
            self.add(5, 4, "NO MATCHES FOUND.", self.primary)
        for index, topic in enumerate(results[: height - 7]):
            attr = self.selected_attr if index == self.selected else self.primary
            left_width = max(10, width - 31)
            left = clipped(f"{'▶' if index == self.selected else ' '} {topic['title']}", left_width)
            right = f"@{topic['author']} [{topic['forum_name']}]"
            self.add(4 + index, 2, f" {left.ljust(left_width)} {clipped(right, 24)} ".ljust(width - 4), attr, width - 4)
        self.status("[↑↓] Move  [Enter] Read  [B]ack")

    def local_files(self, directory: Path) -> list[Path]:
        try:
            return sorted(
                (item for item in directory.iterdir() if item.is_file() and not item.is_symlink()),
                key=lambda item: item.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            return []

    def draw_files(self) -> None:
        height, width = self.screen.getmaxyx()
        self.border("FILE TRANSFER CENTER")
        self.add(2, 3, "UPLOAD WITH SFTP, THEN ATTACH FROM A POST USING [A].", self.accent)
        self.add(3, 3, clipped(f"INBOX: {self.uploads_dir}", width - 6), self.primary)
        self.add(4, 3, clipped(f"EXPORTS: {self.downloads_dir}", width - 6), self.primary)
        uploads = self.local_files(self.uploads_dir)
        downloads = self.local_files(self.downloads_dir)
        y = 6
        self.add(y, 3, f"UPLOAD INBOX ({len(uploads)})", self.accent)
        y += 1
        limit = max(1, (height - y - 5) // 2)
        for item in uploads[:limit]:
            self.add(y, 4, clipped(f"↑ {item.name}  {human_size(item.stat().st_size)}", width - 8), self.primary)
            y += 1
        y += 1
        self.add(y, 3, f"DOWNLOAD EXPORTS ({len(downloads)})", self.accent)
        y += 1
        for item in downloads[: max(1, height - y - 3)]:
            self.add(y, 4, clipped(f"↓ {item.name}  {human_size(item.stat().st_size)}", width - 8), self.primary)
            y += 1
        self.status("[B]ack  // Upload/download these folders with SFTP")

    def draw_directory(self) -> None:
        height, width = self.screen.getmaxyx()
        self.border("USER DIRECTORY")
        users = self.data.get("users", [])
        self.selected = min(self.selected, max(0, len(users) - 1))
        self.add(2, 3, f"{len(users)} REGISTERED OPERATORS", self.accent)
        if width >= 78:
            self.add(4, 3, "  HANDLE                    ROLE        TOPICS  POSTS   LAST SIGNAL", self.accent)
        visible = max(1, height - 8)
        start = max(0, min(self.selected - visible // 2, len(users) - visible))
        for row, user in enumerate(users[start : start + visible]):
            index = start + row
            attr = self.selected_attr if index == self.selected else self.primary
            marker = "▶" if index == self.selected else " "
            if width >= 78:
                line = (
                    f" {marker} @{clipped(user['username'], 22):22} "
                    f"{user['role'].upper():10} {user['topics']:>6}  {user['posts']:>5}   "
                    f"{short_time(user['last_seen_at'])}"
                )
            else:
                line = (
                    f" {marker} @{clipped(user['username'], 20):20} "
                    f"{user['role'].upper():9} {user['posts']:>4}P"
                )
            self.add(5 + row, 2, line.ljust(width - 4), attr, width - 4)
        self.status("[↑↓] Move  [Enter] Send private message  [B]ack")

    def draw_messages(self) -> None:
        height, width = self.screen.getmaxyx()
        box = self.data.get("box", "inbox")
        messages = self.data.get("messages", [])
        self.selected = min(self.selected, max(0, len(messages) - 1))
        self.border(f"PRIVATE MAIL // {box.upper()}")
        self.add(
            2,
            3,
            f"INBOX UNREAD: {self.data.get('unread', 0)}  //  "
            f"SHOWING {len(messages)} {box.upper()} MESSAGES",
            self.accent,
        )
        if not messages:
            self.add(6, 4, "NO PRIVATE TRANSMISSIONS IN THIS BOX.", self.primary)
        visible = max(1, height - 8)
        start = max(0, min(self.selected - visible // 2, len(messages) - visible))
        for row, message in enumerate(messages[start : start + visible]):
            index = start + row
            attr = self.selected_attr if index == self.selected else self.primary
            marker = "▶" if index == self.selected else " "
            unread = "NEW" if message["unread"] else "   "
            peer = message["sender"] if box == "inbox" else message["recipient"]
            direction = "FROM" if box == "inbox" else "TO"
            right = f"{direction} @{peer}  {short_time(message['created_at'])}"
            left_width = max(10, width - len(right) - 12)
            left = clipped(f"{marker} {unread}  {message['subject']}", left_width)
            self.add(5 + row, 2, f" {left.ljust(left_width)} {right} ".ljust(width - 4), attr, width - 4)
        other = "SENT" if box == "inbox" else "INBOX"
        self.status(f"[↑↓] Move  [Enter] Read  [N]ew message  [Tab] {other.title()}  [B]ack")

    def draw_message(self) -> None:
        height, width = self.screen.getmaxyx()
        message = self.data
        self.border(f"PRIVATE MAIL #{message.get('id', '?')}")
        self.add(2, 3, clipped(f"SUBJECT: {message.get('subject', '')}", width - 6), self.accent)
        self.add(
            3,
            3,
            clipped(
                f"FROM @{message.get('sender', '')}  TO @{message.get('recipient', '')}  "
                f"// {short_time(message.get('created_at', ''))}",
                width - 6,
            ),
            self.primary,
        )
        self.hline(5, 2, width - 4, "─", self.primary)
        lines = wrap_body(message.get("body", ""), width - 8)
        for index, line in enumerate(lines[: max(1, height - 9)]):
            self.add(7 + index, 4, line, self.primary)
        self.status("[R]eply  [N]ew message  [B]ack to mailbox")

    def draw_help(self) -> None:
        height, width = self.screen.getmaxyx()
        self.border("OPERATOR MANUAL")
        lines = [
            ("MOVEMENT", "↑/↓ or j/k selects; Enter opens; b returns."),
            ("POSTING", "n starts a topic; r replies to the selected post."),
            ("UPLOAD", "SFTP files into ~/bbs-files/uploads, then press a on your post."),
            ("DOWNLOAD", "Press x on a post; files export to ~/bbs-files/downloads."),
            ("MEDIA", "Images and video retain type, name, size, and SHA-256 checksum."),
            ("SEARCH", "Press / from the main, forum, or search screen."),
            ("PRIVATE", "Press p for private mail; n composes; r replies."),
            ("USERS", "Press u for the member directory; Enter sends private mail."),
            ("THEMES", "Press t for Neon, Amber, Cyan, Synthwave, Ice, or Red."),
            ("SECURITY", "Your SSH/OS identity is your board identity. Never share a key."),
            ("TERMINAL", "Resize at any time; CataclysmBBS redraws to the current window."),
            ("VERSION", f"CataclysmBBS {__version__}"),
        ]
        y = 2
        for label, explanation in lines:
            self.add(y, 3, f"{label:10}", self.accent)
            wrapped = textwrap.wrap(explanation, max(15, width - 18)) or [""]
            for offset, line in enumerate(wrapped):
                self.add(y + offset, 15, line, self.primary)
            y += max(1, len(wrapped)) + 1
            if y >= height - 3:
                break
        self.status("[B]ack")

    def handle_key(self, key: Any) -> None:
        self.clear_message()
        height, width = self.screen.getmaxyx()
        if key == curses.KEY_RESIZE:
            return
        if (isinstance(key, str) and key.lower() == "q") or key == "\x03":
            self.running = False
            return
        if width < 48 or height < 14:
            return
        if isinstance(key, str) and key.lower() == "m":
            self.refresh_home()
            self.view = "home"
            self.selected = 0
            return
        if isinstance(key, str) and key.lower() == "f":
            self.refresh_home()
            self.view = "home"
            self.selected = 0
            return
        if isinstance(key, str) and key.lower() == "t":
            self.choose_theme()
            return
        if isinstance(key, str) and key.lower() == "h":
            if self.view != "help":
                self.previous_view = self.view
                self.view = "help"
            return
        if isinstance(key, str) and key.lower() == "x":
            self.previous_view = self.view
            self.view = "files"
            return
        if isinstance(key, str) and key.lower() == "u":
            self.open_directory()
            return
        if isinstance(key, str) and key.lower() == "p":
            self.open_messages("inbox")
            return
        if isinstance(key, str) and key.lower() in {"/", "s"}:
            self.search()
            return
        if isinstance(key, str) and key.lower() == "b":
            self.go_back()
            return
        down = key in (curses.KEY_DOWN, "j", "J")
        up = key in (curses.KEY_UP, "k", "K")
        if down:
            self.selected = min(self.selected + 1, self.max_selection())
            return
        if up:
            self.selected = max(0, self.selected - 1)
            return
        enter = key in (curses.KEY_ENTER, "\n", "\r")
        if enter:
            self.open_selected()
            return
        if key == "\t" and self.view == "messages":
            self.open_messages("sent" if self.data.get("box") == "inbox" else "inbox")
            return
        if isinstance(key, str) and key.lower() == "n" and self.view in {"home", "forum"}:
            self.new_topic()
        elif isinstance(key, str) and key.lower() == "n" and self.view in {"messages", "message"}:
            self.compose_message()
        elif isinstance(key, str) and key.lower() == "r" and self.view == "topic":
            self.reply()
        elif isinstance(key, str) and key.lower() == "r" and self.view == "message":
            self.reply_message()
        elif isinstance(key, str) and key.lower() == "a" and self.view == "topic":
            self.attach()
        elif isinstance(key, str) and key.lower() == "d" and self.view == "topic":
            self.download_attachment()

    def max_selection(self) -> int:
        if self.view == "home":
            return max(0, len(self.home.get("forums", [])) - 1)
        if self.view == "forum":
            return max(0, len(self.data.get("topics", [])) - 1)
        if self.view == "topic":
            return max(0, len(self.data.get("posts", [])) - 1)
        if self.view == "search":
            return max(0, len(self.data.get("results", [])) - 1)
        if self.view == "directory":
            return max(0, len(self.data.get("users", [])) - 1)
        if self.view == "messages":
            return max(0, len(self.data.get("messages", [])) - 1)
        return 0

    def open_selected(self) -> None:
        try:
            if self.view == "home":
                forums = self.home.get("forums", [])
                if forums:
                    self.open_forum(forums[self.selected]["id"])
            elif self.view == "forum":
                topics = self.data.get("topics", [])
                if topics:
                    self.open_topic(topics[self.selected]["id"])
            elif self.view == "search":
                results = self.data.get("results", [])
                if results:
                    self.open_topic(results[self.selected]["id"])
            elif self.view == "directory":
                users = self.data.get("users", [])
                if users:
                    self.compose_message(users[self.selected]["username"])
            elif self.view == "messages":
                messages = self.data.get("messages", [])
                if messages:
                    self.data = self.client.call("message", message_id=messages[self.selected]["id"])
                    self.view = "message"
                    self.selected = 0
        except ClientError as exc:
            self.set_message(str(exc), True)

    def open_forum(self, forum_id: int) -> None:
        self.data = self.client.call("forum", forum_id=forum_id)
        self.view = "forum"
        self.selected = 0

    def open_topic(self, topic_id: int) -> None:
        if self.view in {"forum", "search"}:
            self.topic_return = (self.view, self.data, self.selected)
        self.data = self.client.call("topic", topic_id=topic_id)
        self.view = "topic"
        self.selected = 0

    def go_back(self) -> None:
        try:
            if self.view == "topic":
                if self.topic_return is not None:
                    self.view, self.data, self.selected = self.topic_return
                    self.topic_return = None
                else:
                    self.open_forum(self.data["topic"]["forum_id"])
            elif self.view == "forum":
                self.refresh_home()
                self.view = "home"
                self.selected = 0
            elif self.view == "message":
                self.open_messages(getattr(self, "mailbox", "inbox"))
            elif self.view in {"search", "files", "help", "directory", "messages"}:
                self.refresh_home()
                self.view = (
                    "home"
                    if self.previous_view in {"search", "files", "help", "directory", "messages", "message"}
                    else self.previous_view
                )
                self.selected = 0
            else:
                self.view = "home"
        except ClientError as exc:
            self.set_message(str(exc), True)

    def prompt_line(self, title: str, prompt: str, max_length: int) -> str | None:
        height, width = self.screen.getmaxyx()
        box_width = min(width - 6, max(48, len(prompt) + 8))
        y = max(1, height // 2 - 3)
        x = max(1, (width - box_width) // 2)
        win = curses.newwin(7, box_width, y, x)
        win.keypad(True)
        value = ""
        while True:
            win.erase()
            win.attron(self.primary)
            win.box()
            win.attroff(self.primary)
            win.addnstr(0, 3, f" {title} ", box_width - 6, self.bright)
            win.addnstr(2, 2, prompt, box_width - 4, self.accent)
            shown = value[-(box_width - 6) :]
            win.addnstr(3, 2, shown + " " * (box_width - 4 - len(shown)), box_width - 4, self.primary)
            win.addnstr(5, 2, "ENTER ACCEPT  ESC CANCEL", box_width - 4, self.primary)
            win.refresh()
            key = win.get_wch()
            if key in ("\n", "\r", curses.KEY_ENTER):
                return value.strip()
            if key == "\x1b":
                return None
            if key in (curses.KEY_BACKSPACE, "\b", "\x7f"):
                value = value[:-1]
            elif isinstance(key, str) and key.isprintable() and len(value) < max_length:
                value += key

    def editor(self, title: str) -> str | None:
        height, width = self.screen.getmaxyx()
        box_height = max(10, height - 6)
        box_width = max(44, width - 8)
        y, x = (height - box_height) // 2, (width - box_width) // 2
        win = curses.newwin(box_height, box_width, y, x)
        win.keypad(True)
        win.attron(self.primary)
        win.box()
        win.attroff(self.primary)
        win.addnstr(0, 3, f" {title} ", box_width - 6, self.bright)
        win.addnstr(
            box_height - 2,
            2,
            "CTRL-G OR F2 SEND  ESC CANCEL",
            box_width - 4,
            self.accent,
        )
        edit = win.derwin(box_height - 4, box_width - 4, 2, 2)
        edit.attrset(self.primary)
        edit.erase()
        cancelled = False

        def validator(key: int) -> int:
            nonlocal cancelled
            if key == curses.KEY_F2:
                return 7
            if key == 27:
                cancelled = True
                return 7
            return key

        curses.curs_set(1)
        try:
            box = curses.textpad.Textbox(edit, insert_mode=True)
            value = box.edit(validator).strip()
        finally:
            curses.curs_set(0)
        if cancelled:
            return None
        return value

    def new_topic(self) -> None:
        forums = self.home.get("forums", [])
        if self.view == "home":
            if not forums:
                return
            forum_id = forums[self.selected]["id"]
        else:
            forum_id = self.data["forum"]["id"]
        title = self.prompt_line("NEW TOPIC", "SUBJECT:", 120)
        if not title:
            return
        body = self.editor(f"COMPOSE // {title}")
        if not body:
            return
        try:
            result = self.client.call("new_topic", forum_id=forum_id, title=title, body=body)
            self.open_topic(result["topic_id"])
            self.set_message("TOPIC TRANSMITTED")
        except ClientError as exc:
            self.set_message(str(exc), True)

    def reply(self) -> None:
        posts = self.data.get("posts", [])
        if not posts:
            return
        body = self.editor(f"REPLY TO @{posts[self.selected]['author']}")
        if not body:
            return
        topic_id = self.data["topic"]["id"]
        try:
            self.client.call(
                "reply",
                topic_id=topic_id,
                body=body,
                parent_id=posts[self.selected]["id"],
            )
            self.open_topic(topic_id)
            self.selected = len(self.data.get("posts", [])) - 1
            self.set_message("REPLY TRANSMITTED")
        except ClientError as exc:
            self.set_message(str(exc), True)

    def choose_from(self, title: str, choices: list[str]) -> int | None:
        if not choices:
            return None
        height, width = self.screen.getmaxyx()
        box_width = min(width - 6, max(52, max(len(choice) for choice in choices) + 8))
        box_height = min(height - 4, len(choices) + 4)
        y, x = (height - box_height) // 2, (width - box_width) // 2
        selected = 0
        start = 0
        while True:
            win = curses.newwin(box_height, box_width, y, x)
            win.keypad(True)
            win.attron(self.primary)
            win.box()
            win.attroff(self.primary)
            win.addnstr(0, 3, f" {title} ", box_width - 6, self.bright)
            visible = box_height - 2
            start = max(0, min(selected - visible // 2, len(choices) - visible))
            for row, choice in enumerate(choices[start : start + visible]):
                index = start + row
                attr = self.selected_attr if index == selected else self.primary
                win.addnstr(1 + row, 1, f" {'▶' if index == selected else ' '} {choice}".ljust(box_width - 2), box_width - 2, attr)
            win.refresh()
            key = win.get_wch()
            if key in ("\n", "\r", curses.KEY_ENTER):
                return selected
            if key in ("\x1b", "b", "B"):
                return None
            if key in (curses.KEY_DOWN, "j", "J"):
                selected = min(selected + 1, len(choices) - 1)
            elif key in (curses.KEY_UP, "k", "K"):
                selected = max(0, selected - 1)

    def choose_theme(self) -> None:
        keys = list(THEMES)
        choices = [
            f"{index + 1}. {THEMES[key]['name']}{'  [ACTIVE]' if key == self.theme else ''}"
            for index, key in enumerate(keys)
        ]
        selection = self.choose_from("COLOR SCHEME", choices)
        if selection is None:
            return
        theme = keys[selection]
        try:
            self.client.call("set_theme", theme=theme)
            self.theme = theme
            self.apply_theme()
            self.set_message(f"COLOR SCHEME: {THEMES[theme]['name'].upper()}")
        except ClientError as exc:
            self.set_message(str(exc), True)

    def attach(self) -> None:
        posts = self.data.get("posts", [])
        if not posts:
            return
        files = self.local_files(self.uploads_dir)
        if not files:
            self.set_message(f"UPLOAD INBOX IS EMPTY: {self.uploads_dir}", True)
            return
        choices = [f"{item.name}  {human_size(item.stat().st_size)}" for item in files]
        selection = self.choose_from("ATTACH FROM UPLOAD INBOX", choices)
        if selection is None:
            return
        path = files[selection]
        post_id = posts[self.selected]["id"]
        try:
            self.draw_progress(f"UPLOADING {path.name}", 0, path.stat().st_size)
            result = self.client.upload(post_id, path, lambda done, total: self.draw_progress("UPLOADING", done, total))
            topic_id = self.data["topic"]["id"]
            selected = self.selected
            self.open_topic(topic_id)
            self.selected = selected
            self.set_message(f"ATTACHED {result['filename']} [{result['media_kind'].upper()}]")
        except (ClientError, OSError) as exc:
            self.set_message(str(exc), True)

    def download_attachment(self) -> None:
        posts = self.data.get("posts", [])
        if not posts:
            return
        attachments = posts[self.selected].get("attachments", [])
        if not attachments:
            self.set_message("SELECTED POST HAS NO ATTACHMENTS", True)
            return
        choices = [
            f"[{item['media_kind'].upper()}] {item['original_name']}  {human_size(item['size_bytes'])}"
            for item in attachments
        ]
        selection = self.choose_from("EXPORT ATTACHMENT", choices)
        if selection is None:
            return
        item = attachments[selection]
        try:
            path = self.client.download(
                item["id"],
                self.downloads_dir,
                lambda done, total: self.draw_progress("DOWNLOADING", done, total),
            )
            self.set_message(f"EXPORTED TO {path}")
        except (ClientError, OSError) as exc:
            self.set_message(str(exc), True)

    def draw_progress(self, label: str, done: int, total: int) -> None:
        height, width = self.screen.getmaxyx()
        box_width = min(width - 6, 64)
        y, x = height // 2 - 2, (width - box_width) // 2
        win = curses.newwin(5, box_width, y, x)
        win.attron(self.primary)
        win.box()
        win.attroff(self.primary)
        percent = 100 if total == 0 else min(100, int(done * 100 / total))
        bar_width = box_width - 8
        filled = int(bar_width * percent / 100)
        win.addnstr(1, 3, clipped(label, box_width - 6), box_width - 6, self.accent)
        win.addnstr(2, 3, "█" * filled + "░" * (bar_width - filled), bar_width, self.primary)
        win.addnstr(3, 3, f"{percent:>3}%  {human_size(done)} / {human_size(total)}", box_width - 6, self.primary)
        win.refresh()

    def search(self) -> None:
        query = self.prompt_line("SEARCH", "QUERY:", 80)
        if not query:
            return
        try:
            self.data = self.client.call("search", query=query)
            self.previous_view = self.view
            self.view = "search"
            self.selected = 0
        except ClientError as exc:
            self.set_message(str(exc), True)

    def open_directory(self) -> None:
        try:
            self.previous_view = self.view
            self.data = self.client.call("directory")
            self.view = "directory"
            self.selected = 0
        except ClientError as exc:
            self.set_message(str(exc), True)

    def open_messages(self, box: str = "inbox") -> None:
        try:
            if self.view not in {"messages", "message"}:
                self.previous_view = self.view
            self.mailbox = box
            self.data = self.client.call("messages", box=box)
            self.view = "messages"
            self.selected = 0
        except ClientError as exc:
            self.set_message(str(exc), True)

    def compose_message(self, recipient: str | None = None, subject: str | None = None) -> None:
        if recipient is None:
            recipient = self.prompt_line("PRIVATE MESSAGE", "TO USER:", 32)
        if not recipient:
            return
        if subject is None:
            subject = self.prompt_line("PRIVATE MESSAGE", "SUBJECT:", 120)
        if not subject:
            return
        body = self.editor(f"PRIVATE MESSAGE TO @{recipient}")
        if not body:
            return
        try:
            self.client.call(
                "send_message",
                recipient=recipient,
                subject=subject,
                body=body,
            )
            self.open_messages("sent")
            self.set_message(f"PRIVATE MESSAGE SENT TO @{recipient}")
        except ClientError as exc:
            self.set_message(str(exc), True)

    def reply_message(self) -> None:
        message = self.data
        current_user = self.home.get("profile", {}).get("username")
        recipient = message["sender"] if message["sender"] != current_user else message["recipient"]
        subject = message["subject"]
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"
        self.compose_message(recipient, subject)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="CataclysmBBS terminal client")
    parser.add_argument("--socket", default=os.environ.get("NEONBBS_SOCKET", "/run/neonbbs/neonbbs.sock"))
    parser.add_argument("--smoke-test", action="store_true")
    parser.add_argument("--snapshot", action="store_true")
    parser.add_argument("--width", type=int, default=100)
    parser.add_argument("--height", type=int, default=30)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    client = BBSClient(args.socket)
    try:
        if args.smoke_test:
            result = client.call("ping")
            print(f"OK service={result['service']} user={result['username']} role={result['role']}")
            return 0
        if args.snapshot:
            data = client.call("home")
            print(build_home_snapshot(data, args.width, args.height))
            return 0
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            print("CataclysmBBS needs an interactive terminal. Try: ssh -t user@host bb", file=sys.stderr)
            return 2
        curses.wrapper(lambda screen: App(screen, client).start())
        return 0
    except ClientError as exc:
        print(f"CataclysmBBS: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
