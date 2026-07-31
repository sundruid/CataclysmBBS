from __future__ import annotations

import argparse
import base64
import binascii
import curses
import curses.textpad
import datetime as dt
import fnmatch
import glob
import os
import queue
import re
import select
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import termios
import textwrap
import threading
import time
from functools import lru_cache, wraps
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
        "accent": curses.COLOR_MAGENTA,
        "neutral": curses.COLOR_RED,
        "primary_256": 167,
        "accent_256": 173,
        "neutral_256": 131,
        "tag": "RED",
    },
}

IMAGE_DISPLAY_MODES: dict[str, tuple[str, str]] = {
    "text": ("Text only", "Safe metadata view; download works in every terminal."),
    "kitty": ("Kitty graphics", "Inline PNG previews using the Kitty graphics protocol."),
    "iterm2": ("iTerm2 images", "Inline images using the iTerm2 OSC 1337 protocol."),
    "sixel": ("Sixel graphics", "Inline images when img2sixel is installed on the Pi."),
}
IMAGE_MODE_KEYS = {"text": "N", "kitty": "K", "iterm2": "I", "sixel": "S"}
MAX_INLINE_PREVIEW_BYTES = 8 * 1024 * 1024
MAX_TERMINAL_UPLOAD_FILES = 50
MAX_TERMINAL_UPLOAD_BYTES = 1024 * 1024 * 1024
ITERM2_UPLOAD_REQUEST = "\x1b]1337;RequestUpload=format=tgz\x07"

SSH_PUBLIC_KEY_RE = re.compile(
    r"^(?:ssh-(?:rsa|ed25519)|ecdsa-sha2-\S+|sk-(?:ssh|ecdsa)-\S+)"
    r"\s+[A-Za-z0-9+/=]+(?:\s+.*)?$"
)

FIGLET_ASSET_DIR = Path(__file__).with_name("assets")


@lru_cache(maxsize=4)
def load_figlet_font(
    font_name: str,
) -> tuple[str, int, dict[str, tuple[str, ...]]]:
    """Load the printable-ASCII portion of a bundled FIGlet font."""

    font_path = FIGLET_ASSET_DIR / f"{font_name}.flf"
    lines = font_path.read_text(encoding="utf-8").splitlines()
    if not lines or not lines[0].startswith("flf2a"):
        raise ValueError(f"invalid FIGlet font: {font_name}")
    header = lines[0].split()
    hard_blank = header[0][-1]
    height = int(header[1])
    smush_mode = int(header[4])
    comment_lines = int(header[5])
    position = 1 + comment_lines
    glyphs: dict[str, tuple[str, ...]] = {}
    for codepoint in range(32, 127):
        rows: list[str] = []
        for row_number in range(height):
            encoded = lines[position]
            position += 1
            end_mark = encoded[-1]
            decoded = encoded[:-1]
            if row_number == height - 1 and decoded.endswith(end_mark):
                decoded = decoded[:-1]
            rows.append(decoded)
        glyphs[chr(codepoint)] = tuple(rows)
    return hard_blank, smush_mode, glyphs


def smush_figlet_characters(
    left: str,
    right: str,
    hard_blank: str,
    smush_mode: int,
) -> str | None:
    """Apply the bundled fonts' classic FIGlet horizontal smushing rules."""

    if left == " ":
        return right
    if right == " ":
        return left
    if left == hard_blank or right == hard_blank:
        if left == right and smush_mode & 32:
            return left
        return None
    if smush_mode & 1 and left == right:
        return left
    hierarchy = "|/\\[]{}()<>"
    if smush_mode & 2:
        if left == "_" and right in hierarchy:
            return right
        if right == "_" and left in hierarchy:
            return left
    if smush_mode & 4 and left in hierarchy and right in hierarchy:
        classes = ("|", "/\\", "[]", "{}", "()", "<>")
        left_class = next(
            (index for index, characters in enumerate(classes) if left in characters),
            -1,
        )
        right_class = next(
            (index for index, characters in enumerate(classes) if right in characters),
            -1,
        )
        if left_class != right_class:
            return left if left_class > right_class else right
    if smush_mode & 8 and left + right in {"[]", "][", "{}", "}{", "()", ")("}:
        return "|"
    return None


def fit_figlet_glyph(
    left: tuple[str, ...],
    right: tuple[str, ...],
    hard_blank: str,
    smush_mode: int,
) -> tuple[str, ...]:
    """Kern and smush two FIGlet glyph runs using the font's own layout mode."""

    if not left:
        return right
    left_width = max(len(row) for row in left)
    right_width = max(len(row) for row in right)
    padded_left = tuple(row.ljust(left_width) for row in left)
    padded_right = tuple(row.ljust(right_width) for row in right)
    row_overlaps: list[int] = []
    for left_row, right_row in zip(padded_left, padded_right):
        trailing = len(left_row) - len(left_row.rstrip(" "))
        leading = len(right_row) - len(right_row.lstrip(" "))
        row_overlap = trailing + leading
        if trailing < left_width and leading < right_width:
            left_boundary = left_row[left_width - trailing - 1]
            right_boundary = right_row[leading]
            if (
                smush_figlet_characters(
                    left_boundary,
                    right_boundary,
                    hard_blank,
                    smush_mode,
                )
                is not None
            ):
                row_overlap += 1
        row_overlaps.append(row_overlap)
    overlap = min(
        min(left_width, right_width),
        min(row_overlaps, default=0),
    )
    fitted: list[str] = []
    for left_row, right_row in zip(padded_left, padded_right):
        combined = list(left_row + right_row[overlap:])
        for index, character in enumerate(right_row[:overlap]):
            target = left_width - overlap + index
            merged = smush_figlet_characters(
                combined[target],
                character,
                hard_blank,
                smush_mode,
            )
            if merged is not None:
                combined[target] = merged
        fitted.append("".join(combined))
    return tuple(fitted)


def render_figlet_text(name: str, font_name: str) -> tuple[str, ...]:
    hard_blank, smush_mode, glyphs = load_figlet_font(font_name)
    rows: tuple[str, ...] = ()
    fallback = glyphs["?"]
    for character in name:
        rows = fit_figlet_glyph(
            rows,
            glyphs.get(character, fallback),
            hard_blank,
            smush_mode,
        )
    cleaned = [
        row.replace(hard_blank, " ").rstrip()
        for row in rows
    ]
    while cleaned and not cleaned[0].strip():
        cleaned.pop(0)
    while cleaned and not cleaned[-1].strip():
        cleaned.pop()
    return tuple(cleaned)


def compact_board_banner(name: str, max_width: int) -> tuple[str, ...]:
    plate_width = max(18, min(max_width, max(len(name) + 8, 32)))
    label = clipped(f"[ {name} ]", plate_width - 4)
    brand_text = "CataclysmBBS // SSH"
    if len(brand_text) > plate_width - 6:
        brand_text = "CataclysmBBS"
    brand = f" {brand_text} "
    return (
        "╭─" + label + "─" * max(0, plate_width - len(label) - 3) + "╮",
        "╰─" + brand + "─" * max(0, plate_width - len(brand) - 3) + "╯",
    )


def render_board_banner(name: str, max_width: int) -> tuple[str, ...]:
    """Render polished, width-aware terminal art."""

    safe_name = name.strip() or "CataclysmBBS"
    for font_name in ("doom", "small"):
        try:
            art = render_figlet_text(safe_name, font_name)
        except (OSError, UnicodeError, ValueError, IndexError):
            continue
        if art and max(len(line) for line in art) <= max_width:
            art_width = max(len(line) for line in art)
            canvas_width = max(art_width, min(max_width, 42))
            left_padding = " " * ((canvas_width - art_width) // 2)
            centered = tuple(left_padding + line for line in art)
            return centered
    return compact_board_banner(safe_name, max_width)


def clipped(value: Any, width: int) -> str:
    text = str(value)
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width == 1:
        return "…"
    return text[: width - 1] + "…"


def forum_count_columns(forum: dict[str, Any]) -> str:
    """Return a constant-width forum summary for stable right-side columns."""

    unread = f"{forum['unread']} NEW" if forum["unread"] else "ALL READ"
    return (
        f"{int(forum['topics']):>4} TOPICS  "
        f"{int(forum['posts']):>4} POSTS  "
        f"{unread:>8}"
    )


def clock_box_lines(now: dt.datetime) -> tuple[str, str, str]:
    """Return a fixed-width clock box with perfectly aligned side walls."""

    inner_width = 24
    title = " SYSTEM CLOCK "
    timestamp = f"{now:%Y-%m-%d  %H:%M:%S}"
    return (
        "╭" + title.center(inner_width, "─") + "╮",
        "│" + timestamp.center(inner_width) + "│",
        "╰" + "─" * inner_width + "╯",
    )


def home_list_windows(
    forum_count: int,
    recent_count: int,
    selected: int,
    available_rows: int,
) -> tuple[int, int, int, int]:
    """Allocate scrollable home rows across channels and recent signals."""

    available_rows = max(0, available_rows)
    # When both sections are visible, reserve two clean spacer rows plus the
    # Latest Signals heading. These are presentation rows, never selections.
    transition_rows = 3
    if recent_count <= 0:
        forum_capacity = min(forum_count, available_rows)
        recent_capacity = 0
    elif forum_count <= 0:
        forum_capacity = 0
        recent_capacity = min(recent_count, max(0, available_rows - 1))
    elif available_rows < transition_rows + 2:
        if selected < forum_count:
            forum_capacity = min(forum_count, available_rows)
            recent_capacity = 0
        else:
            forum_capacity = 0
            recent_capacity = min(
                recent_count, max(0, available_rows - 1)
            )
    elif (
        forum_count + recent_count + transition_rows
        <= available_rows
    ):
        forum_capacity = forum_count
        recent_capacity = recent_count
    elif selected < forum_count:
        forum_capacity = min(
            forum_count,
            max(1, available_rows - transition_rows - 1),
        )
        recent_capacity = min(
            recent_count,
            max(
                1,
                available_rows - forum_capacity - transition_rows,
            ),
        )
    else:
        forum_capacity = min(forum_count, max(1, available_rows // 3))
        recent_capacity = min(
            recent_count,
            max(
                1,
                available_rows - forum_capacity - transition_rows,
            ),
        )

    forum_selected = min(max(0, selected), max(0, forum_count - 1))
    recent_selected = min(
        max(0, selected - forum_count),
        max(0, recent_count - 1),
    )
    forum_start = max(
        0,
        min(
            forum_selected - forum_capacity // 2,
            forum_count - forum_capacity,
        ),
    )
    recent_start = max(
        0,
        min(
            recent_selected - recent_capacity // 2,
            recent_count - recent_capacity,
        ),
    )
    return forum_start, forum_capacity, recent_start, recent_capacity


def terminal_upload_mode(
    environment: dict[str, str] | None = None,
) -> str | None:
    values = os.environ if environment is None else environment
    terminal_name = " ".join(
        (
            values.get("LC_TERMINAL", ""),
            values.get("TERM_PROGRAM", ""),
            values.get("TERM", ""),
        )
    ).lower()
    if "iterm" in terminal_name:
        return "iterm2"
    if "kitty" in terminal_name or values.get("KITTY_WINDOW_ID"):
        return "kitty"
    return None


def extract_terminal_upload_archive(
    archive_path: Path,
    destination: Path,
    *,
    max_files: int = MAX_TERMINAL_UPLOAD_FILES,
    max_bytes: int = MAX_TERMINAL_UPLOAD_BYTES,
) -> list[Path]:
    """Safely flatten regular files from a terminal-supplied tar archive."""

    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    created: list[Path] = []
    temporary: Path | None = None

    def cleanup_partial_upload() -> None:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        for path in created:
            path.unlink(missing_ok=True)

    try:
        with tarfile.open(archive_path, mode="r:gz") as archive:
            members: list[tarfile.TarInfo] = []
            for scanned, member in enumerate(archive, start=1):
                if scanned > max_files * 10:
                    raise ClientError(
                        "LOCAL UPLOAD ARCHIVE CONTAINS TOO MANY ENTRIES"
                    )
                if member.isfile():
                    members.append(member)
            if not members:
                raise ClientError("NO REGULAR FILES WERE SELECTED")
            if len(members) > max_files:
                raise ClientError(
                    f"LOCAL UPLOAD EXCEEDS THE {max_files}-FILE BATCH LIMIT"
                )
            total_size = sum(max(0, int(member.size)) for member in members)
            if total_size > max_bytes:
                raise ClientError(
                    f"LOCAL UPLOAD EXCEEDS {human_size(max_bytes)} UNCOMPRESSED"
                )
            for member in members:
                normalized = member.name.replace("\\", "/")
                parts = [part for part in normalized.split("/") if part not in {"", "."}]
                if (
                    normalized.startswith("/")
                    or not parts
                    or any(part == ".." for part in parts)
                ):
                    raise ClientError("LOCAL UPLOAD ARCHIVE CONTAINS AN UNSAFE PATH")
                filename = re.sub(
                    r"[^A-Za-z0-9._() +@-]",
                    "_",
                    parts[-1],
                ).strip(" .")
                if not filename:
                    filename = "upload.bin"
                candidate = destination / filename[:160]
                suffix = 2
                while candidate.exists() or candidate in created:
                    stem = Path(filename).stem[:130] or "upload"
                    extension = Path(filename).suffix[:20]
                    candidate = destination / f"{stem}-{suffix}{extension}"
                    suffix += 1
                source = archive.extractfile(member)
                if source is None:
                    raise ClientError(f"COULD NOT READ LOCAL FILE: {filename}")
                with source:
                    with tempfile.NamedTemporaryFile(
                        mode="wb",
                        prefix=".terminal-upload-",
                        dir=destination,
                        delete=False,
                    ) as output:
                        temporary = Path(output.name)
                        remaining = int(member.size)
                        while remaining:
                            chunk = source.read(min(1024 * 1024, remaining))
                            if not chunk:
                                raise ClientError(
                                    f"LOCAL FILE ENDED EARLY: {filename}"
                                )
                            output.write(chunk)
                            remaining -= len(chunk)
                os.chmod(temporary, 0o600)
                os.replace(temporary, candidate)
                temporary = None
                created.append(candidate)
    except Exception as exc:
        cleanup_partial_upload()
        if isinstance(exc, ClientError):
            raise
        if isinstance(exc, (tarfile.TarError, OSError)):
            raise ClientError(f"INVALID LOCAL UPLOAD ARCHIVE: {exc}") from exc
        raise
    return created


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{size}B"


def theme_color(theme: dict[str, Any], role: str, color_count: int) -> int:
    fallback = theme.get(role, theme["primary"])
    if color_count >= 256:
        return int(theme.get(f"{role}_256", fallback))
    return int(fallback)


def normalize_public_key(value: str) -> str:
    return " ".join(value.split())


def valid_public_key(value: str) -> bool:
    return bool(SSH_PUBLIC_KEY_RE.fullmatch(normalize_public_key(value)))


def short_time(value: str) -> str:
    if not value:
        return ""
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.strftime("%b %d %H:%M")
    except ValueError:
        return value[:16]


def chat_time(value: str) -> str:
    if not value:
        return "--:--"
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.strftime("%H:%M")
    except ValueError:
        return value[11:16] if len(value) >= 16 else value[:5]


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


def wrap_irc_line(
    message: dict[str, Any], width: int, timestamps: bool = True
) -> list[str]:
    author = str(message.get("author", "?"))
    clock = f"[{chat_time(str(message.get('created_at', '')))}] " if timestamps else ""
    if message.get("kind") == "action":
        label = f"* {clipped(author, 18)} "
    else:
        label = f"<{clipped(author, 18)}> "
    prefix = clock + label
    body = " ".join(str(message.get("body", "")).splitlines())
    return textwrap.wrap(
        body,
        width=max(12, width),
        initial_indent=prefix,
        subsequent_indent=" " * len(prefix),
        replace_whitespace=True,
        drop_whitespace=True,
        break_long_words=True,
        break_on_hyphens=False,
    ) or [prefix.rstrip()]


def modal_window(function: Any) -> Any:
    """Defer the full stdscr repaint until the outermost modal has closed."""

    @wraps(function)
    def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        self._modal_depth += 1
        try:
            return function(self, *args, **kwargs)
        finally:
            self._modal_depth = max(0, self._modal_depth - 1)
            if self._modal_depth == 0:
                self.force_full_redraw = True

    return wrapped


def build_home_snapshot(
    data: dict[str, Any],
    width: int,
    height: int,
    *,
    selected: int = 0,
    now: dt.datetime | None = None,
) -> str:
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
    put(0, 3, " CataclysmBBS // MAIN NODE ")
    board_name = data.get("board", {}).get("banner_name", "CataclysmBBS")
    if width >= 82 and height >= 25:
        logo = render_board_banner(board_name, width - 6)
        for index, line in enumerate(logo):
            put(1 + index, 3, clipped(line, width - 6))
        if max(len(line) for line in logo) <= width - 36:
            clock = clock_box_lines(now or dt.datetime.now().astimezone())
            clock_x = width - len(clock[0]) - 3
            for index, line in enumerate(clock):
                put(2 + index, clock_x, line)
        cursor = len(logo) + 1
    else:
        compact_name = (
            board_name
            if board_name.casefold() == "cataclysmbbs"
            else f"{board_name}  //  CataclysmBBS"
        )
        put(1, 3, clipped(compact_name, width - 6))
        cursor = 3
    profile = data["profile"]
    stats = data["stats"]
    put(
        cursor,
        3,
        clipped(
            f"NODE 01  USER @{profile['username']} [{profile['role'].upper()}]   "
            f"{stats['users']} USERS / {stats.get('irc_users', 0)} IRC / "
            f"{stats['topics']} TOPICS / {stats['posts']} POSTS",
            width - 6,
        ),
    )
    put(cursor + 1, 2, "├" + "─" * (width - 4) + "┤")
    forums = data.get("forums", [])
    recent = data.get("recent", [])
    total_items = len(forums) + len(recent)
    selected = min(max(0, selected), max(0, total_items - 1))
    y = cursor + 2
    available_rows = max(0, height - 3 - (y + 1))
    forum_start, forum_capacity, recent_start, recent_capacity = (
        home_list_windows(
            len(forums),
            len(recent),
            selected,
            available_rows,
        )
    )
    channel_range = (
        f"  {forum_start + 1}-{forum_start + forum_capacity}/{len(forums)}"
        if forum_capacity < len(forums)
        else ""
    )
    put(y, 3, f"CHANNEL MATRIX{channel_range}")
    y += 1
    for index, forum in enumerate(
        forums[forum_start : forum_start + forum_capacity],
        start=forum_start,
    ):
        marker = "▶" if index == selected else " "
        left = f" {forum['icon']} {forum['name']}"
        right = forum_count_columns(forum)
        gap = max(1, width - 6 - len(left) - len(right))
        put(
            y,
            2,
            clipped(f" {marker}{left}" + " " * gap + right, width - 4),
        )
        y += 1
    if recent_capacity > 0 and y < height - 3:
        if forum_capacity > 0:
            y += 2
        put(y, 2, "├" + "─" * (width - 4) + "┤")
        recent_range = (
            f"  {recent_start + 1}-{recent_start + recent_capacity}/{len(recent)}"
            if recent_capacity < len(recent)
            else ""
        )
        put(y, 4, f" LATEST SIGNALS{recent_range} ")
        y += 1
        for index, topic in enumerate(
            recent[recent_start : recent_start + recent_capacity],
            start=recent_start,
        ):
            marker = "▶" if len(forums) + index == selected else "›"
            put(
                y,
                3,
                clipped(
                    f"{marker} {topic['title']}  // @{topic['author']}  "
                    f"[{topic['forum_name']}]",
                    width - 6,
                ),
            )
            y += 1
    admin_item = " [A]dmin" if profile.get("role") == "admin" else ""
    footer_text = (
        " [O]verview [I]RC [M]ail [U]sers [X]fers [S]earch "
        f"[T]heme [H]elp{admin_item} [Q]uit "
    )
    version_label = f"v{__version__}"
    version_x = width - 2 - len(version_label)
    put(
        height - 2,
        2,
        clipped(footer_text, max(0, version_x - 3)),
    )
    put(height - 2, version_x, version_label)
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
        self._modal_depth = 0
        self.force_full_redraw = False
        self.previous_view = "home"
        self.topic_return: tuple[str, dict[str, Any], int] | None = None
        self.admin_return: tuple[str, dict[str, Any], int] | None = None
        self.transfer_return: tuple[str, dict[str, Any], int] | None = None
        self.transfer_post_id: int | None = None
        self.transfer_selected: set[int] = set()
        self.irc_return: tuple[str, dict[str, Any], int] | None = None
        self.irc_data: dict[str, Any] = {}
        self.irc_messages: list[dict[str, Any]] = []
        self.irc_input = ""
        self.irc_input_mode = False
        self.irc_scroll = 0
        self.server_events: queue.SimpleQueue[dict[str, Any]] = (
            queue.SimpleQueue()
        )
        self.event_thread: threading.Thread | None = None
        self.event_read_fd, self.event_write_fd = os.pipe()
        os.set_blocking(self.event_read_fd, False)
        os.set_blocking(self.event_write_fd, False)
        self.uploads_dir = Path.home() / "bbs-files" / "uploads"
        self.downloads_dir = Path.home() / "bbs-files" / "downloads"
        self.uploads_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.downloads_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    def start(self) -> None:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        curses.noecho()
        curses.cbreak()
        self.screen.keypad(True)
        try:
            curses.use_default_colors()
        except curses.error:
            pass
        self.refresh_home()
        self.start_event_stream()
        input_fd = sys.stdin.fileno()
        previous_wakeup_fd: int | None = None
        try:
            previous_wakeup_fd = signal.set_wakeup_fd(
                self.event_write_fd
            )
        except (OSError, ValueError):
            previous_wakeup_fd = None
        self.screen.nodelay(True)
        try:
            while self.running:
                self.process_server_events()
                self.apply_theme()
                self.draw()
                try:
                    key = self.screen.get_wch()
                except curses.error:
                    key = None
                if key is not None:
                    self.handle_key(key)
                    continue
                try:
                    readable, _, _ = select.select(
                        [input_fd, self.event_read_fd],
                        [],
                        [],
                    )
                except (InterruptedError, OSError):
                    continue
                if self.event_read_fd in readable:
                    self.drain_event_wake()
                    continue
                # stdin is readable; loop once so curses can decode the key
                # without blocking the event descriptor.
        finally:
            if previous_wakeup_fd is not None:
                try:
                    signal.set_wakeup_fd(previous_wakeup_fd)
                except (OSError, ValueError):
                    pass
            if self.irc_data:
                try:
                    self.client.call("irc_leave")
                except ClientError:
                    pass
            self.stop_event_stream()
            os.close(self.event_read_fd)
            os.close(self.event_write_fd)

    def apply_theme(self) -> None:
        theme = THEMES.get(self.theme, THEMES["neon"])
        bg = -1
        color_count = getattr(curses, "COLORS", 0)
        primary = theme_color(theme, "primary", color_count)
        accent = theme_color(theme, "accent", color_count)
        neutral = theme_color(theme, "neutral", color_count)
        try:
            curses.init_pair(1, primary, bg)
            curses.init_pair(2, accent, bg)
            curses.init_pair(3, curses.COLOR_BLACK, primary)
            curses.init_pair(4, neutral, bg)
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

    @property
    def neutral(self) -> int:
        return curses.color_pair(4)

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
        is_admin = self.home.get("profile", {}).get("role") == "admin"
        if width >= 100:
            standard = (
                "[O]verview [I]RC [M]ail [U]sers [X]fers [S]earch "
                "[T]heme [H]elp"
                + (" [A]dmin" if is_admin else "")
                + " [Q]uit"
            )
        else:
            standard = (
                "O Overview I IRC M Mail U Users X Files S Find T Theme H Help"
                + (" A Admin" if is_admin else "")
                + " Q Quit"
            )
        self.add(height - 3, 2, " " * (width - 4), context_attr)
        self.add(height - 3, 2, clipped(f" {context} ", width - 4), context_attr)
        self.add(height - 2, 2, " " * (width - 4), self.selected_attr)
        version_label = f"v{__version__}"
        version_x = max(2, width - 2 - len(version_label))
        menu_width = max(0, version_x - 3)
        self.add(
            height - 2,
            2,
            clipped(f" {standard} ", menu_width),
            self.selected_attr,
            menu_width,
        )
        self.add(
            height - 2,
            version_x,
            version_label,
            self.selected_attr,
            len(version_label),
        )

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

    def start_event_stream(self) -> None:
        if self.event_thread and self.event_thread.is_alive():
            return
        self.client.prepare_event_stream()

        def listen() -> None:
            try:
                self.client.stream_events(self.queue_server_event)
            except ClientError as exc:
                self.queue_server_event(
                    {"event": "error", "error": str(exc)}
                )

        self.event_thread = threading.Thread(
            target=listen,
            name="cataclysmbbs-events",
            daemon=True,
        )
        self.event_thread.start()

    def stop_event_stream(self) -> None:
        self.client.close_event_stream()
        if self.event_thread and self.event_thread.is_alive():
            self.event_thread.join(timeout=2)
        self.event_thread = None

    def queue_server_event(self, event: dict[str, Any]) -> None:
        self.server_events.put(event)
        try:
            os.write(self.event_write_fd, b"U")
        except (BlockingIOError, OSError):
            pass

    def drain_event_wake(self) -> None:
        while True:
            try:
                if not os.read(self.event_read_fd, 4096):
                    return
            except BlockingIOError:
                return
            except OSError:
                return

    def process_server_events(self) -> None:
        resources: set[str] = set()
        stream_error = ""
        while True:
            try:
                event = self.server_events.get_nowait()
            except queue.Empty:
                break
            if event.get("event") == "error":
                stream_error = str(
                    event.get("error", "update stream failed")
                )
            elif event.get("event") == "shutdown":
                stream_error = "CataclysmBBS service update stream stopped"
            elif event.get("event") == "ready":
                # Close the small race between the initial Home request and
                # the event-stream subscription becoming active.
                resources.add("home")
            elif event.get("event") == "update":
                resources.update(
                    str(resource)
                    for resource in event.get("resources", [])
                )
        if stream_error:
            self.set_message(stream_error, True)
        if not resources:
            return
        if "all" in resources:
            resources = {
                "home",
                "forum",
                "topic",
                "search",
                "directory",
                "mail",
                "files",
                "irc",
                "admin_forums",
                "admin_users",
            }
        self.refresh_visible_resources(resources)

    @staticmethod
    def selected_record_id(
        records: list[dict[str, Any]],
        selected: int,
        key: str = "id",
    ) -> Any:
        if not records or not 0 <= selected < len(records):
            return None
        return records[selected].get(key)

    @staticmethod
    def selection_for_id(
        records: list[dict[str, Any]],
        selected_id: Any,
        key: str = "id",
    ) -> int:
        if selected_id is None:
            return 0
        return next(
            (
                index
                for index, record in enumerate(records)
                if record.get(key) == selected_id
            ),
            0,
        )

    def refresh_visible_resources(self, resources: set[str]) -> None:
        if "home" in resources:
            self.refresh_home()
        try:
            if self.view == "home":
                return
            if self.view == "forum" and "forum" in resources:
                selected_id = self.selected_record_id(
                    self.data.get("topics", []), self.selected
                )
                forum_id = int(self.data["forum"]["id"])
                self.data = self.client.call(
                    "forum", forum_id=forum_id
                )
                self.selected = self.selection_for_id(
                    self.data.get("topics", []), selected_id
                )
            elif self.view == "topic" and "topic" in resources:
                selected_id = self.selected_record_id(
                    self.data.get("posts", []), self.selected
                )
                topic_id = int(self.data["topic"]["id"])
                self.data = self.client.call(
                    "topic", topic_id=topic_id
                )
                self.selected = self.selection_for_id(
                    self.data.get("posts", []), selected_id
                )
            elif self.view == "search" and "search" in resources:
                selected_id = self.selected_record_id(
                    self.data.get("results", []), self.selected
                )
                self.data = self.client.call(
                    "search", query=self.data.get("query", "")
                )
                self.selected = self.selection_for_id(
                    self.data.get("results", []), selected_id
                )
            elif (
                self.view == "directory"
                and "directory" in resources
            ):
                selected_id = self.selected_record_id(
                    self.data.get("users", []),
                    self.selected,
                    "username",
                )
                self.data = self.client.call("directory")
                self.selected = self.selection_for_id(
                    self.data.get("users", []),
                    selected_id,
                    "username",
                )
            elif self.view == "messages" and "mail" in resources:
                selected_id = self.selected_record_id(
                    self.data.get("messages", []), self.selected
                )
                box = self.data.get(
                    "box", getattr(self, "mailbox", "inbox")
                )
                self.data = self.client.call("messages", box=box)
                self.selected = self.selection_for_id(
                    self.data.get("messages", []), selected_id
                )
            elif self.view == "message" and "mail" in resources:
                self.data = self.client.call(
                    "message", message_id=int(self.data["id"])
                )
            elif self.view == "files" and "files" in resources:
                selected_id = self.selected_record_id(
                    self.data.get("attachments", []), self.selected
                )
                self.data = self.client.call("attachments")
                self.selected = self.selection_for_id(
                    self.data.get("attachments", []), selected_id
                )
            elif (
                self.view == "admin_forums"
                and "admin_forums" in resources
            ):
                selected_id = self.selected_record_id(
                    self.data.get("forums", []), self.selected
                )
                self.data = self.client.call("admin_forums")
                self.selected = self.selection_for_id(
                    self.data.get("forums", []), selected_id
                )
            elif (
                self.view == "admin_users"
                and "admin_users" in resources
            ):
                selected_id = self.selected_record_id(
                    self.data.get("users", []),
                    self.selected,
                    "username",
                )
                self.data = self.client.call(
                    "directory", include_inactive=True
                )
                self.selected = self.selection_for_id(
                    self.data.get("users", []),
                    selected_id,
                    "username",
                )
            elif self.view == "irc" and "irc" in resources:
                self.refresh_irc(force=True)
        except (ClientError, KeyError, TypeError, ValueError) as exc:
            self.refresh_home()
            self.view = "home"
            self.selected = 0
            self.set_message(
                f"CURRENT VIEW CHANGED OR WAS REMOVED: {exc}",
                True,
            )

    def draw(self) -> None:
        if self.force_full_redraw:
            self.screen.clear()
            self.screen.clearok(True)
            self.force_full_redraw = False
        else:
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
            "irc": self.draw_irc,
            "admin": self.draw_admin,
            "admin_forums": self.draw_admin_forums,
            "admin_topic": self.draw_admin_topic,
            "admin_post": self.draw_admin_post,
            "admin_users": self.draw_admin_users,
            "admin_status": self.draw_admin_status,
        }.get(self.view, self.draw_home)()
        self.screen.refresh()

    def draw_home(self) -> None:
        height, width = self.screen.getmaxyx()
        self.border("CataclysmBBS // MAIN NODE")
        cursor = 1
        board_name = self.home.get("board", {}).get(
            "banner_name", "CataclysmBBS"
        )
        if width >= 88 and height >= 28:
            logo = render_board_banner(board_name, width - 6)
            for index, line in enumerate(logo):
                self.add(cursor + index, 3, line, self.bright)
            if max(len(line) for line in logo) <= width - 36:
                now = dt.datetime.now().astimezone()
                clock = clock_box_lines(now)
                clock_x = width - len(clock[0]) - 3
                self.add(2, clock_x, clock[0], self.accent)
                self.add(3, clock_x, clock[1], self.primary)
                self.add(4, clock_x, clock[2], self.accent)
            cursor += len(logo)
        else:
            compact_name = (
                board_name
                if board_name.casefold() == "cataclysmbbs"
                else f"{board_name}  //  CataclysmBBS"
            )
            compact = clipped(compact_name, width - 6)
            self.add(cursor, 3, compact, self.bright | curses.A_BOLD)
            cursor += 2
        profile = self.home.get("profile", {})
        stats = self.home.get("stats", {})
        banner = (
            f" NODE 01  @{profile.get('username', '?')} [{profile.get('role', 'member').upper()}] "
            f" :: {stats.get('users', 0)} USERS  "
            f"{stats.get('irc_users', 0)} IRC  "
            f"{stats.get('topics', 0)} TOPICS  "
            f"{stats.get('posts', 0)} POSTS  {stats.get('files', 0)} FILES  "
            f"{stats.get('unread_messages', 0)} MAIL "
        )
        self.add(cursor, 1, " " * (width - 2), self.selected_attr)
        self.add(cursor, 2, clipped(banner, width - 4), self.selected_attr)
        cursor += 2
        self.add(cursor, 3, "CHANNEL MATRIX", self.accent)
        cursor += 1
        forums = self.home.get("forums", [])
        recent = self.home.get("recent", [])
        total_items = len(forums) + len(recent)
        self.selected = min(self.selected, max(0, total_items - 1))
        available_rows = max(0, height - 3 - cursor)
        forum_start, forum_capacity, recent_start, recent_capacity = (
            home_list_windows(
                len(forums),
                len(recent),
                self.selected,
                available_rows,
            )
        )
        if forum_capacity < len(forums):
            self.add(
                cursor - 1,
                18,
                f"{forum_start + 1}-{forum_start + forum_capacity}/{len(forums)}",
                self.neutral,
            )
        for index, forum in enumerate(
            forums[forum_start : forum_start + forum_capacity],
            start=forum_start,
        ):
            is_selected = index == self.selected
            attr = self.selected_attr if is_selected else self.primary
            marker = "▶" if is_selected else " "
            counts = forum_count_columns(forum)
            row_width = width - 4
            counts_start = row_width - len(counts) - 1
            if width >= 86:
                name_width = 28
                left = clipped(f"{marker} {forum['icon']}  {forum['name']}", name_width).ljust(name_width)
                prefix = f" {left} "
                desc_width = max(1, counts_start - len(prefix) - 1)
                description = clipped(
                    forum["description"],
                    desc_width,
                ).ljust(desc_width)
                row = f"{prefix}{description} {counts} "
            else:
                available = max(1, counts_start - 2)
                forum_label = f"{marker} {forum['icon']} {forum['name']}"
                row = f" {clipped(forum_label, available).ljust(available)} {counts} "
            row_y = cursor + index - forum_start
            self.add(row_y, 2, row.ljust(row_width), attr, row_width)
        cursor += forum_capacity
        if recent_capacity > 0 and cursor < height - 3:
            if forum_capacity > 0:
                cursor += 2
            self.hline(cursor, 2, width - 4, "─", self.primary)
            self.add(cursor, 4, " LATEST SIGNALS ", self.accent)
            if recent_capacity < len(recent):
                self.add(
                    cursor,
                    21,
                    f"{recent_start + 1}-{recent_start + recent_capacity}/{len(recent)}",
                    self.neutral,
                )
            cursor += 1
            for index, topic in enumerate(
                recent[recent_start : recent_start + recent_capacity],
                start=recent_start,
            ):
                is_selected = len(forums) + index == self.selected
                attr = self.selected_attr if is_selected else self.primary
                marker = "▶" if is_selected else "›"
                row = (
                    f" {marker} {topic['title']}  // @{topic['author']}  "
                    f"[{topic['forum_name']}]"
                )
                self.add(
                    cursor,
                    2,
                    clipped(row, width - 4).ljust(width - 4),
                    attr,
                    width - 4,
                )
                cursor += 1
        self.status("[↑↓] Move through channels + signals  [Enter] Open  [N]ew topic")

    def draw_forum(self) -> None:
        height, width = self.screen.getmaxyx()
        forum = self.data.get("forum", {})
        self.border(f"{forum.get('icon', '◆')} {forum.get('name', 'FORUM').upper()}")
        self.add(2, 3, clipped(forum.get("description", ""), width - 6), self.neutral)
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
                lines.append((f"   {body_line}", self.neutral))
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
        self.status(
            "[↑↓] Select post  [R]eply  [F]ile  [V]iew image  "
            "[D]ownload  [B]ack"
        )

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
        self.border("XFER CENTER // LOCAL + SFTP")
        detected_upload = terminal_upload_mode()
        if detected_upload == "iterm2":
            transfer_hint = "MAC UPLOAD: U opens iTerm2; use Cmd-Shift-G to paste a path"
        elif detected_upload == "kitty":
            transfer_hint = "LOCAL UPLOAD: U accepts a path through Kitty transfer"
        else:
            transfer_hint = "LOCAL UPLOAD: U selects iTerm2, Kitty, or SFTP staging"
        self.add(
            2,
            3,
            clipped(transfer_hint, width - 6),
            self.accent,
        )
        target = (
            f"BOARD UPLOAD TARGET: POST #{self.transfer_post_id}"
            if self.transfer_post_id is not None
            else "BOARD UPLOAD TARGET: open a topic, select your post, then press X"
        )
        self.add(3, 3, clipped(target, width - 6), self.primary)
        self.add(
            4,
            3,
            clipped(
                f"DEFAULT STAGING: {self.uploads_dir}  →  {self.downloads_dir}",
                width - 6,
            ),
            self.primary,
        )
        image_mode = self.home.get("profile", {}).get("image_mode", "text")
        mode_name = IMAGE_DISPLAY_MODES.get(
            image_mode, IMAGE_DISPLAY_MODES["text"]
        )[0]
        self.add(5, 3, f"IMAGE VIEW MODE: {mode_name}", self.accent)
        attachments = self.data.get("attachments", [])
        self.selected = min(self.selected, max(0, len(attachments) - 1))
        self.add(
            6,
            3,
            f"BOARD ATTACHMENTS ({len(attachments)})  SELECTED: {len(self.transfer_selected)}",
            self.accent,
        )
        if not attachments:
            self.add(9, 4, "NO BOARD ATTACHMENTS AVAILABLE.", self.primary)
        visible = max(1, height - 11)
        start = max(0, min(self.selected - visible // 2, len(attachments) - visible))
        for row, item in enumerate(attachments[start : start + visible]):
            index = start + row
            attr = self.selected_attr if index == self.selected else self.primary
            marker = "▶" if index == self.selected else " "
            checked = "X" if item["id"] in self.transfer_selected else " "
            right = f"{human_size(item['size_bytes']):>8}  [{item['media_kind'].upper()}]"
            left_width = max(10, width - len(right) - 10)
            left = clipped(
                f"{marker} [{checked}] {item['original_name']} // {item['topic_title']}",
                left_width,
            )
            self.add(
                8 + row,
                2,
                f" {left.ljust(left_width)} {right} ".ljust(width - 4),
                attr,
                width - 4,
            )
        self.status(
            "[Space] Select  [F]ilter  [U]pload local  [E]xisting Pi path  "
            "[D]ownload  [V]iew  [G]raphics  [R]efresh  [B]ack"
        )

    def draw_directory(self) -> None:
        height, width = self.screen.getmaxyx()
        self.border("USER DIRECTORY")
        users = self.data.get("users", [])
        self.selected = min(self.selected, max(0, len(users) - 1))
        self.add(2, 3, f"{len(users)} REGISTERED USERS", self.accent)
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
        self.status("[↑↓] Move  [Enter] Send mail  [B]ack")

    def draw_messages(self) -> None:
        height, width = self.screen.getmaxyx()
        box = self.data.get("box", "inbox")
        messages = self.data.get("messages", [])
        self.selected = min(self.selected, max(0, len(messages) - 1))
        self.border(f"MAIL // {box.upper()}")
        self.add(
            2,
            3,
            f"INBOX UNREAD: {self.data.get('unread', 0)}  //  "
            f"SHOWING {len(messages)} {box.upper()} MESSAGES",
            self.accent,
        )
        if not messages:
            self.add(6, 4, "NO MAIL IN THIS BOX.", self.primary)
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
        self.status(
            f"[↑↓] Move  [Enter] Read  [N]ew message  [D]elete  "
            f"[Tab] {other.title()}  [B]ack"
        )

    def draw_message(self) -> None:
        height, width = self.screen.getmaxyx()
        message = self.data
        self.border(f"MAIL #{message.get('id', '?')}")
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
            self.add(7 + index, 4, line, self.neutral)
        self.status("[R]eply  [N]ew message  [D]elete  [B]ack to mailbox")

    def draw_admin(self) -> None:
        height, width = self.screen.getmaxyx()
        self.border("ADMIN CONTROL // RESTRICTED")
        self.add(2, 3, "SIGNED IN AS BOARD ADMINISTRATOR", self.accent)
        if height >= 18:
            self.add(
                3,
                3,
                clipped(
                    "Destructive actions require typed confirmation and are audit logged.",
                    width - 6,
                ),
                self.primary,
            )
        y = 5
        context_view = self.admin_return[0] if self.admin_return else "home"
        context_data = self.admin_return[1] if self.admin_return else {}
        context_selected = self.admin_return[2] if self.admin_return else 0
        if context_view == "topic":
            topic = context_data.get("topic", {})
            posts = context_data.get("posts", [])
            post = posts[context_selected] if posts and context_selected < len(posts) else {}
            self.add(
                y,
                3,
                clipped(
                    f"TOPIC #{topic.get('id')} {topic.get('title', '')} // "
                    f"POST #{post.get('id')} @{post.get('author', '')}",
                    width - 6,
                ),
                self.primary,
            )
            y += 2
        elif context_view == "forum":
            topics = context_data.get("topics", [])
            topic = topics[context_selected] if topics and context_selected < len(topics) else {}
            self.add(y, 3, clipped(f"SELECTED TOPIC: #{topic.get('id')} {topic.get('title', '')}", width - 6), self.primary)
            y += 2
        else:
            self.add(y, 3, "No topic or post is selected in the current context.", self.primary)
            y += 2
        options = [
            ("[F]orum categories", "Add, edit, reorder, or delete top-level forums"),
            ("[I]dentity banner", "Change the large board name and ASCII art"),
            ("[U]ser management", "Add, modify, suspend, or delete members"),
            ("[V]iew board status", "Current users, topics, posts, files, and mail"),
        ]
        if context_view in {"forum", "topic"}:
            options.insert(
                1,
                ("[T]opic management", "Add, rename, move, or delete topics"),
            )
        if context_view == "topic":
            options.insert(
                2,
                ("[P]ost management", "Add, edit, move, or delete forum posts"),
            )
        detailed = width >= 76 and height >= 22
        for label, description in options:
            self.add(y, 5, label, self.accent)
            if detailed:
                self.add(y, 34, clipped(description, max(8, width - 38)), self.primary)
            y += 2 if detailed else 1
        footer = "[F]orums"
        if context_view in {"forum", "topic"}:
            footer += "  [T]opics"
        if context_view == "topic":
            footer += "  [P]osts"
        self.status(
            footer
            + "  [I]dentity  [U]sers  [V]iew  [O]verview  [B]ack"
        )

    def draw_admin_forums(self) -> None:
        height, width = self.screen.getmaxyx()
        self.border("ADMIN // FORUM CATEGORIES")
        forums = self.data.get("forums", [])
        self.selected = min(self.selected, max(0, len(forums) - 1))
        self.add(
            2,
            3,
            "TOP-LEVEL ORDER // DELETING A FORUM ALSO DELETES ITS TOPICS AND POSTS",
            self.accent,
        )
        selected_forum = (
            forums[self.selected]
            if forums and self.selected < len(forums)
            else None
        )
        if selected_forum:
            self.add(
                3,
                3,
                clipped(
                    f"DESCRIPTION: {selected_forum['description']}",
                    width - 6,
                ),
                self.neutral,
            )
        visible = max(1, height - 8)
        start = max(0, min(self.selected - visible // 2, len(forums) - visible))
        for row, forum in enumerate(forums[start : start + visible]):
            index = start + row
            attr = self.selected_attr if index == self.selected else self.primary
            marker = "▶" if index == self.selected else " "
            right = f"{forum['topics']:>3} TOPICS  {forum['posts']:>4} POSTS"
            left_width = max(10, width - len(right) - 8)
            left = clipped(
                f"{marker} {forum.get('icon', '◆')} {forum['name']}",
                left_width,
            )
            self.add(
                4 + row,
                2,
                f" {left.ljust(left_width)} {right} ".ljust(width - 4),
                attr,
                width - 4,
            )
        self.status(
            "[↑↓] Select  [N]ew  [E]dit  [M]ove  [D]elete  [B]ack"
        )

    def draw_admin_topic(self) -> None:
        height, width = self.screen.getmaxyx()
        self.border("ADMIN // TOPIC MANAGEMENT")
        selected = self._admin_selected_topic()
        if selected:
            topic_id, title, forum_id = selected
            self.add(
                2,
                3,
                clipped(f"SELECTED TOPIC #{topic_id}: {title}", width - 6),
                self.accent,
            )
            self.add(3, 3, f"CURRENT FORUM ID: {forum_id}", self.primary)
        else:
            self.add(2, 3, "NO TOPIC IS SELECTED", self.accent)
        options = [
            ("[A]dd topic", "Create a new topic in the current forum"),
            ("[R]ename topic", "Change the selected topic title"),
            ("[M]ove topic", "Move the selected topic to another forum"),
            ("[D]elete topic", "Delete the topic, posts, and attachments"),
        ]
        detailed = width >= 70 and height >= 18
        for row, (label, description) in enumerate(options):
            option_y = 5 + row * (2 if detailed else 1)
            self.add(option_y, 5, label, self.accent)
            if detailed:
                self.add(
                    option_y,
                    28,
                    clipped(description, max(8, width - 32)),
                    self.primary,
                )
        self.status("[A]dd  [R]ename  [M]ove  [D]elete  [B]ack")

    def draw_admin_post(self) -> None:
        height, width = self.screen.getmaxyx()
        self.border("ADMIN // POST MANAGEMENT")
        post = self._admin_selected_post()
        topic = (
            self.admin_return[1].get("topic", {}) if self.admin_return else {}
        )
        if post:
            self.add(
                2,
                3,
                clipped(
                    f"SELECTED POST #{post['id']} BY @{post['author']}",
                    width - 6,
                ),
                self.accent,
            )
            self.add(
                3,
                3,
                clipped(f"IN TOPIC #{topic.get('id')}: {topic.get('title', '')}", width - 6),
                self.primary,
            )
        else:
            self.add(2, 3, "NO POST IS SELECTED", self.accent)
        options = [
            ("[A]dd post", "Add a new post to the current topic"),
            ("[E]dit post", "Replace the selected post body"),
            ("[M]ove post", "Move a non-opening post to another topic"),
            ("[D]elete post", "Delete a non-opening post and its attachments"),
        ]
        detailed = width >= 70 and height >= 18
        for row, (label, description) in enumerate(options):
            option_y = 5 + row * (2 if detailed else 1)
            self.add(option_y, 5, label, self.accent)
            if detailed:
                self.add(
                    option_y,
                    28,
                    clipped(description, max(8, width - 32)),
                    self.primary,
                )
        self.status("[A]dd  [E]dit  [M]ove  [D]elete  [B]ack")

    def draw_admin_users(self) -> None:
        height, width = self.screen.getmaxyx()
        self.border("ADMIN // USER MANAGEMENT")
        users = self.data.get("users", [])
        self.selected = min(self.selected, max(0, len(users) - 1))
        self.add(2, 3, f"{len(users)} BBS ACCOUNTS", self.accent)
        if width >= 78:
            self.add(4, 3, "  HANDLE                DISPLAY NAME         ROLE       STATE", self.accent)
        visible = max(1, height - 9)
        start = max(0, min(self.selected - visible // 2, len(users) - visible))
        for row, user in enumerate(users[start : start + visible]):
            index = start + row
            attr = self.selected_attr if index == self.selected else self.primary
            marker = "▶" if index == self.selected else " "
            state = "ACTIVE" if user.get("active", 1) else "SUSPENDED"
            if width >= 78:
                line = (
                    f" {marker} @{clipped(user['username'], 18):18} "
                    f"{clipped(user['display_name'], 20):20} "
                    f"{user['role'].upper():10} {state}"
                )
            else:
                line = (
                    f" {marker} @{clipped(user['username'], 15):15} "
                    f"{user['role'].upper():9} {state}"
                )
            self.add(5 + row, 2, line.ljust(width - 4), attr, width - 4)
        self.status("[↑↓] Select  [N]ew user  [E]dit  [D]elete  [B]ack")

    def draw_admin_status(self) -> None:
        height, width = self.screen.getmaxyx()
        self.border("ADMIN // LIVE BOARD STATUS")
        stats = self.home.get("stats", {})
        self.add(
            2,
            3,
            "EVENT-DRIVEN COUNTERS // UPDATES ARRIVE WITHOUT POLLING",
            self.accent,
        )
        rows = [
            ("ACTIVE USERS", stats.get("users", 0)),
            ("IRC PARTICIPANTS", stats.get("irc_users", 0)),
            ("TOPICS", stats.get("topics", 0)),
            ("POSTS", stats.get("posts", 0)),
            ("ATTACHMENTS", stats.get("files", 0)),
            ("YOUR UNREAD MAIL", stats.get("unread_messages", 0)),
        ]
        row_step = 2 if height >= 20 else 1
        for index, (label, value) in enumerate(rows):
            y = 4 + index * row_step
            self.add(y, 5, f"{label:20}", self.accent)
            self.add(y, 28, str(value), self.bright)
        log_y = 4 + len(rows) * row_step + 1
        if log_y < height - 3:
            self.add(
                log_y,
                5,
                clipped(
                    "SERVICE LOG: journalctl -u cataclysmbbs.service",
                    width - 10,
                ),
                self.neutral,
            )
        self.status("[B]ack to Admin  [O]verview")

    def draw_irc(self) -> None:
        height, width = self.screen.getmaxyx()
        channel = self.irc_data.get("channel", "lobby")
        settings = self.irc_data.get("settings", {})
        members = self.irc_data.get("members", [])
        show_members = bool(settings.get("show_members", True)) and width >= 84
        member_width = min(26, max(20, width // 4)) if show_members else 0
        transcript_right = width - member_width - 2 if show_members else width - 2
        transcript_width = max(18, transcript_right - 5)
        self.border(f"IRC // #{channel}")
        self.add(
            2,
            3,
            clipped(self.irc_data.get("topic", f"#{channel}"), transcript_width),
            self.accent,
        )
        self.hline(3, 2, transcript_right - 2, "─", self.primary)
        self.add(3, 4, f" #{channel}  //  {len(members)} ONLINE ", self.accent)

        transcript: list[tuple[str, int]] = []
        timestamps = bool(settings.get("timestamps", True))
        current_user = self.home.get("profile", {}).get("username", "")
        for message in self.irc_messages:
            author = str(message.get("author", "?"))
            if message.get("kind") == "action":
                attr = self.accent
            else:
                attr = self.bright if author == current_user else self.neutral
            wrapped = wrap_irc_line(message, transcript_width, timestamps)
            transcript.extend((line, attr) for line in wrapped)

        input_y = height - 4
        content_top = 4
        content_bottom = input_y - 1 if self.irc_input_mode else input_y
        visible_rows = max(1, content_bottom - content_top + 1)
        max_scroll = max(0, len(transcript) - visible_rows)
        self.irc_scroll = min(max(0, self.irc_scroll), max_scroll)
        end = len(transcript) - self.irc_scroll
        start = max(0, end - visible_rows)
        for row, (line, attr) in enumerate(transcript[start:end]):
            self.add(content_top + row, 3, clipped(line, transcript_width), attr, transcript_width)
        if not transcript:
            self.add(content_top + 1, 4, "NO SAVED CHAT LINES YET. PRESS C TO START TALKING.", self.neutral)
        if self.irc_scroll:
            self.add(
                content_top,
                max(3, transcript_right - 19),
                f" ↑ {self.irc_scroll} OLDER LINES ",
                self.selected_attr,
            )

        if show_members:
            divider_x = transcript_right
            for y in range(1, height - 3):
                self.add(y, divider_x, "│", self.primary)
            self.add(2, divider_x + 2, "NICKS", self.accent)
            for row, member in enumerate(members[: max(0, height - 7)]):
                role = member.get("role", "member")
                marker = "@" if role == "admin" else ("+" if role == "moderator" else " ")
                nick = clipped(member.get("username", "?"), member_width - 5)
                attr = self.bright if member.get("username") == current_user else self.primary
                self.add(4 + row, divider_x + 2, f"{marker}{nick}", attr, member_width - 3)

        if self.irc_input_mode:
            self.add(input_y, 2, " " * (width - 4), self.primary)
            prompt = f"@{current_user}> "
            available = max(1, width - 5 - len(prompt))
            shown = self.irc_input[-available:]
            self.add(input_y, 3, prompt, self.accent)
            self.add(input_y, 3 + len(prompt), shown, self.primary, available)
            try:
                curses.curs_set(1)
                self.screen.move(input_y, min(width - 2, 3 + len(prompt) + len(shown)))
            except curses.error:
                pass
            self.status("[Enter] Send line  [Esc] Letter menu")
        else:
            try:
                curses.curs_set(0)
            except curses.error:
                pass
            self.status(
                "[C]hat  [L]ist  [S]ettings  [R]efresh  "
                "[↑↓] Scroll  [B]ack  [O]verview  [M]ail"
            )

    def open_irc(self) -> None:
        if self.view != "irc":
            self.irc_return = (self.view, self.data, self.selected)
        try:
            self.irc_input = ""
            self.irc_input_mode = False
            self.irc_scroll = 0
            self._load_irc_state(initial=True, audit_action="enter")
            self.view = "irc"
        except ClientError as exc:
            self.irc_return = None
            self.set_message(f"IRC UNAVAILABLE: {exc}", True)

    def _load_irc_state(
        self, *, initial: bool, audit_action: str | None = None
    ) -> None:
        after_id = 0 if initial else int(self.irc_data.get("after_id", 0))
        request: dict[str, Any] = {"after_id": after_id}
        if audit_action:
            request["audit_action"] = audit_action
        state = self.client.call("irc_state", **request)
        incoming = state.get("messages", [])
        previous_channel = self.irc_data.get("channel")
        if initial or previous_channel != state.get("channel"):
            self.irc_messages = list(incoming)
        else:
            known = {int(item.get("id", 0)) for item in self.irc_messages}
            new_messages = [
                item for item in incoming if int(item.get("id", 0)) not in known
            ]
            current_user = self.home.get("profile", {}).get("username", "")
            if state.get("settings", {}).get("mention_bell"):
                mention = f"@{current_user}".lower()
                if any(
                    item.get("author") != current_user
                    and mention in str(item.get("body", "")).lower()
                    for item in new_messages
                ):
                    try:
                        curses.beep()
                    except curses.error:
                        pass
            self.irc_messages.extend(new_messages)
        history_lines = int(state.get("settings", {}).get("history_length", 500))
        self.irc_messages = self.irc_messages[-history_lines:]
        state["after_id"] = max(
            [after_id] + [int(item.get("id", 0)) for item in incoming]
        )
        self.irc_data = state

    def refresh_irc(
        self, force: bool = False, audit_action: str | None = None
    ) -> None:
        if self.view != "irc":
            return
        try:
            self._load_irc_state(initial=False, audit_action=audit_action)
        except ClientError as exc:
            self.set_message(f"IRC REFRESH FAILED: {exc}", True)

    def return_from_irc(self) -> None:
        try:
            self.client.call("irc_leave")
        except ClientError:
            pass
        self.irc_input = ""
        self.irc_input_mode = False
        self.irc_messages = []
        self.irc_data = {}
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        if self.irc_return is not None:
            self.view, self.data, self.selected = self.irc_return
            self.irc_return = None
        else:
            self.refresh_home()
            self.view = "home"
            self.selected = 0

    def handle_irc_key(self, key: Any) -> None:
        if key == "\x03":
            self.running = False
            return
        if self.irc_input_mode:
            if key == "\x1b":
                self.irc_input_mode = False
                try:
                    curses.curs_set(0)
                except curses.error:
                    pass
            elif key in ("\n", "\r", curses.KEY_ENTER):
                self._send_irc_input()
            elif key in (curses.KEY_BACKSPACE, "\b", "\x7f"):
                self.irc_input = self.irc_input[:-1]
            elif key == "\x15":
                self.irc_input = ""
            elif isinstance(key, str) and key.isprintable() and len(self.irc_input) < 500:
                self.irc_input += key
            return
        if key in (curses.KEY_UP, curses.KEY_PPAGE, "k", "K"):
            self.irc_scroll += 8 if key == curses.KEY_PPAGE else 1
            return
        if key in (curses.KEY_DOWN, curses.KEY_NPAGE, "j", "J"):
            self.irc_scroll = max(
                0, self.irc_scroll - (8 if key == curses.KEY_NPAGE else 1)
            )
            return
        if not isinstance(key, str):
            return
        pressed = key.lower()
        if pressed == "c":
            self.irc_input_mode = True
            self.irc_scroll = 0
        elif pressed == "l":
            self.show_irc_channel_list()
        elif pressed == "s":
            self.irc_settings_menu()
        elif pressed == "r":
            self.refresh_irc(force=True, audit_action="refresh")
            self.set_message("IRC REFRESHED")
        elif pressed == "b":
            self.return_from_irc()
        elif pressed == "o":
            self.irc_return = None
            self.return_from_irc()
        elif pressed == "m":
            self.irc_return = None
            self.return_from_irc()
            self.open_messages("inbox")
        elif pressed == "q":
            try:
                self.client.call("irc_leave")
            except ClientError:
                pass
            self.running = False

    def _send_irc_input(self) -> None:
        value = self.irc_input.strip()
        if not value:
            return
        if value.startswith("/"):
            command, _, argument = value.partition(" ")
            command = command.lower()
            if command == "/join":
                self.irc_input = ""
                self.irc_input_mode = False
                if argument.strip():
                    self._join_irc_channel(argument)
                else:
                    self.show_irc_channel_list()
                return
            if command == "/settings":
                self.irc_input = ""
                self.irc_input_mode = False
                self.irc_settings_menu()
                return
            if command == "/help":
                self.irc_input = ""
                self.irc_input_mode = False
                self.show_irc_help()
                return
            if command == "/clear":
                self.irc_data["after_id"] = max(
                    [int(item.get("id", 0)) for item in self.irc_messages] or [0]
                )
                self.irc_messages = []
                self.irc_input = ""
                return
            if command == "/quit":
                self.return_from_irc()
                return
            if command == "/me":
                if not argument.strip():
                    self.set_message("USAGE: /me action", True)
                    return
                kind = "action"
                body = argument.strip()
            else:
                self.set_message(f"UNKNOWN IRC COMMAND: {command}; TRY /help", True)
                return
        else:
            kind = "message"
            body = value
        try:
            self.client.call("irc_send", body=body, kind=kind)
            self.irc_input = ""
            self.irc_scroll = 0
            self.refresh_irc(force=True)
        except ClientError as exc:
            self.set_message(f"IRC SEND FAILED: {exc}", True)

    def _join_irc_channel(self, channel: str) -> None:
        try:
            result = self.client.call("irc_join", channel=channel)
            self.irc_scroll = 0
            self._load_irc_state(initial=True)
            self.set_message(f"JOINED #{result['channel']}")
        except ClientError as exc:
            self.set_message(f"JOIN FAILED: {exc}", True)

    def show_irc_channel_list(self) -> None:
        self.refresh_irc(force=True, audit_action="list")
        channels = self.irc_data.get("channels", [])
        choices = [
            f"#{item['name']}  {item.get('members', 0):>2} online  "
            f"— {clipped(item.get('topic', ''), 70)}"
            for item in channels
        ]
        choices.append("[B]ack")
        selection = self.choose_from(
            f"IRC CHANNELS // ENTER SELECTS", choices
        )
        if selection is not None and selection < len(channels):
            self._join_irc_channel(str(channels[selection]["name"]))

    def _save_irc_settings(self, settings: dict[str, Any]) -> bool:
        try:
            saved = self.client.call(
                "irc_settings",
                history_length=int(settings["history_length"]),
                timestamps=bool(settings["timestamps"]),
                show_members=bool(settings["show_members"]),
                mention_bell=bool(settings["mention_bell"]),
            )
            self.irc_data["settings"] = saved
            return True
        except (ClientError, KeyError, TypeError, ValueError) as exc:
            self.set_message(f"IRC SETTINGS FAILED: {exc}", True)
            return False

    def irc_settings_menu(self) -> None:
        while True:
            settings = dict(self.irc_data.get("settings", {}))
            choices = [
                f"[H]istory lines: {settings.get('history_length', 500)}",
                f"[T]imestamps: {'ON' if settings.get('timestamps', True) else 'OFF'}",
                f"[M]ember list: {'ON' if settings.get('show_members', True) else 'OFF'}",
                f"[A]lert on @mention: {'ON' if settings.get('mention_bell', False) else 'OFF'}",
                "[B]ack",
            ]
            selection = self.choose_from("IRC SETTINGS", choices)
            if selection is None or selection == 4:
                return
            if selection == 0:
                value = self.prompt_line(
                    "IRC HISTORY",
                    "SAVED LINES TO AUTO-LOAD (25-500):",
                    3,
                    initial=str(settings.get("history_length", 500)),
                    accept_label="Save",
                )
                if value is None:
                    continue
                try:
                    count = int(value)
                except ValueError:
                    self.set_message("HISTORY MUST BE A NUMBER OF LINES", True)
                    continue
                if not 25 <= count <= 500:
                    self.set_message("HISTORY MUST BE 25-500 LINES", True)
                    continue
                settings["history_length"] = count
                if self._save_irc_settings(settings):
                    self._load_irc_state(initial=True)
            else:
                field = {1: "timestamps", 2: "show_members", 3: "mention_bell"}[selection]
                settings[field] = not bool(settings.get(field))
                self._save_irc_settings(settings)

    def show_irc_help(self) -> None:
        self.choose_from(
            "IRC COMMANDS",
            [
                "/join #channel     join or create a channel",
                "/me action         send an action line",
                "/clear             clear this session's display",
                "/settings          open per-user IRC settings",
                "/help              show this command list",
                "/quit              leave IRC",
                "[B]ack",
            ],
        )

    def draw_help(self) -> None:
        height, width = self.screen.getmaxyx()
        self.border("CATACLYSMBBS MANUAL")
        lines = [
            ("MOVEMENT", "↑/↓ or j/k selects; Enter opens; b returns."),
            ("POSTING", "n starts a topic; r replies to the selected post."),
            ("EDITOR", "Esc opens the letter menu: Save, Continue, or Discard."),
            (
                "UPLOAD",
                "From your post press x, then u for your computer's picker or path.",
            ),
            ("DOWNLOAD", "In Xfer use Space or f to select files, then d to export them."),
            (
                "SFTP",
                "Press e in Xfer for an existing absolute Pi path or wildcard.",
            ),
            ("MEDIA", "Press v on an image; g selects text, Kitty, iTerm2, or Sixel mode."),
            ("SEARCH", "Press / from the main, forum, or search screen."),
            (
                "IRC",
                "Press i for live chat. Use c to type, l to select a channel, "
                "and s for settings.",
            ),
            ("MAIL", "Press m for mail; n composes; r replies; d deletes."),
            ("USERS", "Press u for the member directory; Enter sends mail."),
            ("THEMES", "Press t for Neon, Amber, Cyan, Synthwave, Ice, or Red."),
            ("ADMIN", "Administrators press a for topic, post, and user controls."),
            ("SECURITY", "Your SSH/OS identity is your board identity. Never share a key."),
            ("TERMINAL", "Resize at any time; CataclysmBBS redraws to the current window."),
            ("VERSION", f"CataclysmBBS {__version__}"),
        ]
        y = 2
        for label, explanation in lines:
            self.add(y, 3, f"{label:10}", self.accent)
            wrapped = textwrap.wrap(explanation, max(15, width - 18)) or [""]
            for offset, line in enumerate(wrapped):
                self.add(y + offset, 15, line, self.neutral)
            y += max(1, len(wrapped)) + 1
            if y >= height - 3:
                break
        self.status("[B]ack")

    def handle_key(self, key: Any) -> None:
        self.clear_message()
        height, width = self.screen.getmaxyx()
        if key == curses.KEY_RESIZE:
            return
        if self.view == "irc":
            self.handle_irc_key(key)
            return
        if (isinstance(key, str) and key.lower() == "q") or key == "\x03":
            self.running = False
            return
        if width < 48 or height < 14:
            return
        if self.view == "admin":
            self.handle_admin_key(key)
            return
        if self.view == "admin_forums":
            self.handle_admin_forums_key(key)
            return
        if self.view == "admin_topic":
            self.handle_admin_topic_key(key)
            return
        if self.view == "admin_post":
            self.handle_admin_post_key(key)
            return
        if self.view == "admin_users":
            self.handle_admin_users_key(key)
            return
        if self.view == "admin_status":
            self.handle_admin_status_key(key)
            return
        if self.view == "files":
            self.handle_transfer_key(key)
            return
        if (
            isinstance(key, str)
            and key.lower() == "a"
            and self.home.get("profile", {}).get("role") == "admin"
        ):
            self.open_admin()
            return
        if isinstance(key, str) and key.lower() == "o":
            self.refresh_home()
            self.view = "home"
            self.selected = 0
            return
        if isinstance(key, str) and key.lower() == "i":
            self.open_irc()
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
            self.open_transfers()
            return
        if isinstance(key, str) and key.lower() == "u":
            self.open_directory()
            return
        if isinstance(key, str) and key.lower() == "m":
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
        elif (
            isinstance(key, str)
            and key.lower() == "d"
            and self.view in {"messages", "message"}
        ):
            self.delete_current_message()
        elif isinstance(key, str) and key.lower() == "f" and self.view == "topic":
            self.attach()
        elif isinstance(key, str) and key.lower() == "d" and self.view == "topic":
            self.download_attachment()
        elif isinstance(key, str) and key.lower() == "v" and self.view == "topic":
            self.view_post_attachment()

    def max_selection(self) -> int:
        if self.view == "home":
            return max(
                0,
                len(self.home.get("forums", []))
                + len(self.home.get("recent", []))
                - 1,
            )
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
        if self.view == "admin_users":
            return max(0, len(self.data.get("users", [])) - 1)
        if self.view == "admin_forums":
            return max(0, len(self.data.get("forums", [])) - 1)
        if self.view == "files":
            return max(0, len(self.data.get("attachments", [])) - 1)
        return 0

    def open_selected(self) -> None:
        try:
            if self.view == "home":
                forums = self.home.get("forums", [])
                recent = self.home.get("recent", [])
                if self.selected < len(forums):
                    self.open_forum(forums[self.selected]["id"])
                elif self.selected - len(forums) < len(recent):
                    self.open_topic(recent[self.selected - len(forums)]["id"])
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
                    return_view, return_data, return_selected = self.topic_return
                    self.topic_return = None
                    if return_view == "forum":
                        topic_id = int(self.data["topic"]["id"])
                        forum_id = int(self.data["topic"]["forum_id"])
                        self.data = self.client.call("forum", forum_id=forum_id)
                        self.view = "forum"
                        self.selected = next(
                            (
                                index
                                for index, topic in enumerate(
                                    self.data.get("topics", [])
                                )
                                if int(topic["id"]) == topic_id
                            ),
                            min(
                                return_selected,
                                max(0, len(self.data.get("topics", [])) - 1),
                            ),
                        )
                    else:
                        self.view = return_view
                        self.data = return_data
                        self.selected = return_selected
                else:
                    self.open_forum(self.data["topic"]["forum_id"])
            elif self.view == "forum":
                self.refresh_home()
                self.view = "home"
                self.selected = 0
            elif self.view == "message":
                self.open_messages(getattr(self, "mailbox", "inbox"))
            elif self.view in {"search", "files", "help", "directory", "messages"}:
                if self.previous_view == "files":
                    self.data = self.client.call("attachments")
                    self.view = "files"
                    self.selected = 0
                    return
                if self.previous_view == "admin_users":
                    self.data = self.client.call("directory", include_inactive=True)
                    self.view = "admin_users"
                    self.selected = 0
                    return
                if self.previous_view == "admin":
                    self.view = "admin"
                    self.data = {}
                    self.selected = 0
                    return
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

    @modal_window
    def prompt_line(
        self,
        title: str,
        prompt: str,
        max_length: int,
        initial: str = "",
        accept_label: str = "Accept",
    ) -> str | None:
        height, width = self.screen.getmaxyx()
        box_width = min(width - 6, max(48, len(prompt) + 8))
        y = max(1, height // 2 - 3)
        x = max(1, (width - box_width) // 2)
        win = curses.newwin(7, box_width, y, x)
        win.keypad(True)
        value = initial
        while True:
            win.erase()
            win.attron(self.primary)
            win.box()
            win.attroff(self.primary)
            win.addnstr(0, 3, f" {title} ", box_width - 6, self.bright)
            win.addnstr(2, 2, prompt, box_width - 4, self.accent)
            shown = value[-(box_width - 6) :]
            win.addnstr(3, 2, shown + " " * (box_width - 4 - len(shown)), box_width - 4, self.primary)
            win.addnstr(
                5,
                2,
                f"[Enter] {accept_label}   [Esc] Cancel",
                box_width - 4,
                self.primary,
            )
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

    @modal_window
    def forum_edit_dialog(
        self,
        forum: dict[str, Any],
    ) -> tuple[str, str] | None:
        height, width = self.screen.getmaxyx()
        box_width = min(width - 4, 100)
        box_height = min(height - 4, 16)
        y, x = (height - box_height) // 2, (width - box_width) // 2
        win = curses.newwin(box_height, box_width, y, x)
        win.keypad(True)
        values = [
            str(forum.get("name", "")),
            str(forum.get("description", "")),
        ]
        limits = [60, 200]
        cursors = [len(values[0]), len(values[1])]
        active = 0
        form_error = ""
        content_width = max(8, box_width - 6)
        description_rows = max(1, box_height - 10)

        def field_window(
            value: str, cursor: int, field_width: int
        ) -> tuple[str, int]:
            start = max(
                0,
                min(
                    cursor - field_width + 1,
                    max(0, len(value) - field_width),
                ),
            )
            return value[start : start + field_width], cursor - start

        curses.curs_set(1)
        try:
            while True:
                win.erase()
                win.attron(self.primary)
                win.box()
                win.attroff(self.primary)
                win.addnstr(
                    0,
                    3,
                    f" EDIT FORUM #{forum.get('id', '?')} ",
                    box_width - 6,
                    self.bright,
                )

                name_marker = "▶" if active == 0 else " "
                description_marker = "▶" if active == 1 else " "
                win.addnstr(
                    2,
                    2,
                    f"{name_marker} NAME",
                    box_width - 4,
                    self.accent if active == 0 else self.primary,
                )
                shown_name, name_cursor = field_window(
                    values[0], cursors[0], content_width
                )
                name_attr = (
                    self.selected_attr if active == 0 else self.primary
                )
                win.addnstr(
                    3,
                    3,
                    shown_name.ljust(content_width),
                    content_width,
                    name_attr,
                )

                win.addnstr(
                    5,
                    2,
                    f"{description_marker} OVERVIEW DESCRIPTION",
                    box_width - 4,
                    self.accent if active == 1 else self.primary,
                )
                description = values[1]
                lines = [
                    description[index : index + content_width]
                    for index in range(0, len(description), content_width)
                ] or [""]
                if len(description) % content_width == 0:
                    lines.append("")
                description_line = cursors[1] // content_width
                description_column = cursors[1] % content_width
                visible_start = max(
                    0, description_line - description_rows + 1
                )
                visible_lines = lines[
                    visible_start : visible_start + description_rows
                ]
                description_attr = (
                    self.selected_attr if active == 1 else self.primary
                )
                for row in range(description_rows):
                    line = (
                        visible_lines[row]
                        if row < len(visible_lines)
                        else ""
                    )
                    win.addnstr(
                        6 + row,
                        3,
                        line.ljust(content_width),
                        content_width,
                        description_attr,
                    )

                if form_error:
                    win.addnstr(
                        box_height - 3,
                        2,
                        form_error,
                        box_width - 4,
                        curses.color_pair(5) | curses.A_BOLD,
                    )
                footer = (
                    "[Tab/↑↓] Field  [←→] Cursor  "
                    "[Esc] [S]ave / [C]ontinue / [B]ack"
                    if box_width >= 76
                    else "[Tab] Field  [Esc] [S]ave/[C]ontinue/[B]ack"
                )
                win.addnstr(
                    box_height - 2,
                    2,
                    footer,
                    box_width - 4,
                    self.accent,
                )

                if active == 0:
                    cursor_y = 3
                    cursor_x = 3 + min(
                        name_cursor, content_width - 1
                    )
                else:
                    cursor_y = (
                        6 + description_line - visible_start
                    )
                    cursor_x = 3 + min(
                        description_column, content_width - 1
                    )
                try:
                    win.move(cursor_y, cursor_x)
                except curses.error:
                    pass
                win.refresh()
                key = win.get_wch()
                form_error = ""

                if key == "\x1b":
                    curses.curs_set(0)
                    action = self.choose_from(
                        "EDIT FORUM",
                        [
                            "[S]ave changes",
                            "[C]ontinue editing",
                            "[B]ack without saving",
                        ],
                    )
                    if action == 0:
                        name = values[0].strip()
                        description = values[1].strip()
                        if name and description:
                            return name, description
                        form_error = (
                            "NAME AND OVERVIEW DESCRIPTION ARE REQUIRED"
                        )
                    elif action == 2 or action is None:
                        return None
                    curses.curs_set(1)
                    continue

                if key in (
                    "\t",
                    curses.KEY_UP,
                    curses.KEY_DOWN,
                    "\n",
                    "\r",
                    curses.KEY_ENTER,
                ):
                    active = 1 - active
                    continue
                if key == curses.KEY_LEFT:
                    cursors[active] = max(
                        0, cursors[active] - 1
                    )
                    continue
                if key == curses.KEY_RIGHT:
                    cursors[active] = min(
                        len(values[active]),
                        cursors[active] + 1,
                    )
                    continue
                if key == curses.KEY_HOME:
                    cursors[active] = 0
                    continue
                if key == curses.KEY_END:
                    cursors[active] = len(values[active])
                    continue
                if key in (
                    curses.KEY_BACKSPACE,
                    "\b",
                    "\x7f",
                ):
                    cursor = cursors[active]
                    if cursor:
                        values[active] = (
                            values[active][: cursor - 1]
                            + values[active][cursor:]
                        )
                        cursors[active] -= 1
                    continue
                if key == curses.KEY_DC:
                    cursor = cursors[active]
                    values[active] = (
                        values[active][:cursor]
                        + values[active][cursor + 1 :]
                    )
                    continue
                if key == "\x15":
                    values[active] = ""
                    cursors[active] = 0
                    continue
                if (
                    isinstance(key, str)
                    and key.isprintable()
                    and len(values[active]) < limits[active]
                ):
                    cursor = cursors[active]
                    values[active] = (
                        values[active][:cursor]
                        + key
                        + values[active][cursor:]
                    )
                    cursors[active] += 1
        finally:
            curses.curs_set(0)

    @modal_window
    def paste_box(
        self,
        title: str,
        prompt: str,
        max_length: int = 8192,
    ) -> str | None:
        height, width = self.screen.getmaxyx()
        box_height = max(12, height - 4)
        box_width = max(44, width - 6)
        y, x = (height - box_height) // 2, (width - box_width) // 2
        value = ""
        win = curses.newwin(box_height, box_width, y, x)
        win.keypad(True)
        curses.curs_set(1)
        try:
            while True:
                win.erase()
                win.attron(self.primary)
                win.box()
                win.attroff(self.primary)
                win.addnstr(0, 3, f" {title} ", box_width - 6, self.bright)
                win.addnstr(2, 2, prompt, box_width - 4, self.accent)
                content_width = box_width - 6
                content_height = box_height - 7
                display_lines = textwrap.wrap(
                    value,
                    width=max(8, content_width),
                    replace_whitespace=False,
                    drop_whitespace=False,
                ) or [""]
                visible = display_lines[-content_height:]
                for row in range(content_height):
                    line = visible[row] if row < len(visible) else ""
                    win.addnstr(4 + row, 3, line.ljust(content_width), content_width, self.primary)
                footer = "[Esc] Menu: [A]ccept / [C]ontinue / [D]iscard"
                win.addnstr(box_height - 2, 2, footer, box_width - 4, self.accent)
                cursor_line = min(content_height - 1, len(visible) - 1)
                cursor_column = min(content_width - 1, len(visible[-1]))
                try:
                    win.move(4 + cursor_line, 3 + cursor_column)
                except curses.error:
                    pass
                win.refresh()
                key = win.get_wch()
                if key == "\x1b":
                    curses.curs_set(0)
                    selection = self.choose_from(
                        "SSH KEY",
                        ["[A]ccept key", "[C]ontinue editing", "[D]iscard key"],
                    )
                    if selection == 0:
                        normalized = normalize_public_key(value)
                        if normalized:
                            return normalized
                    if selection == 2:
                        return None
                    curses.curs_set(1)
                elif key in (curses.KEY_BACKSPACE, "\b", "\x7f"):
                    value = value[:-1]
                elif key in ("\n", "\r", curses.KEY_ENTER):
                    if value and not value.endswith(" ") and len(value) < max_length:
                        value += " "
                elif isinstance(key, str) and key.isprintable() and len(value) < max_length:
                    value += key
        finally:
            curses.curs_set(0)

    @modal_window
    def editor(
        self,
        title: str,
        submit_label: str = "Save",
        submit_key: str = "S",
        required_title: str = "MESSAGE BODY REQUIRED",
        initial: str = "",
    ) -> str | None:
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
        action_text = (
            f"[Esc] Menu: [{submit_key}]{submit_label[1:]} / [C]ontinue / [D]iscard"
        )
        win.addnstr(box_height - 2, 2, action_text, box_width - 4, self.accent)
        edit = win.derwin(box_height - 4, box_width - 4, 2, 2)
        edit.attrset(self.primary)
        edit.erase()
        cursor_y = 0
        cursor_x = 0
        edit_height, edit_width = edit.getmaxyx()
        normalized_initial = initial.replace("\t", "    ")
        loaded_characters = 0
        for character in normalized_initial:
            if character == "\n":
                cursor_y += 1
                cursor_x = 0
            else:
                if cursor_y >= edit_height:
                    break
                try:
                    edit.addch(cursor_y, cursor_x, character)
                except curses.error:
                    break
                cursor_x += 1
                if cursor_x >= edit_width:
                    cursor_y += 1
                    cursor_x = 0
            loaded_characters += 1
            if cursor_y >= edit_height:
                break
        if loaded_characters < len(normalized_initial):
            self.set_message(
                "EXISTING CONTENT DOES NOT FIT THE EDITOR; ENLARGE THE TERMINAL",
                True,
            )
            return None
        edit.move(
            min(cursor_y, edit_height - 1),
            min(cursor_x, edit_width - 1),
        )
        requested_action = "continue"

        def validator(key: int) -> int:
            nonlocal requested_action
            if key == 27:
                requested_action = "menu"
                return 7
            if key == 7:
                return 0
            return key

        curses.curs_set(1)
        try:
            win.noutrefresh()
            edit.noutrefresh()
            curses.doupdate()
            # Parent/derived windows share storage. Mark both clean after the
            # initial paint so the first typed character updates only its line.
            win.untouchwin()
            edit.untouchwin()
            # Textbox insert mode shifts every trailing blank cell on the
            # first printable character, causing a visible whole-box repaint.
            # Overwrite mode behaves like normal append-at-cursor composition
            # without that terminal jump.
            box = curses.textpad.Textbox(edit, insert_mode=False)
            while True:
                requested_action = "continue"
                box.edit(validator)
                value = box.gather().strip()
                if requested_action == "menu":
                    curses.curs_set(0)
                    selection = self.choose_from(
                        "FINISH EDITING",
                        [
                            f"[{submit_key}]{submit_label[1:]} & exit",
                            "[C]ontinue editing",
                            "[D]iscard message",
                        ],
                    )
                    if selection == 0:
                        if value:
                            return value
                        empty_choice = self.choose_from(
                            required_title,
                            ["[C]ontinue editing", "[D]iscard message"],
                        )
                        if empty_choice == 1:
                            return None
                    if selection == 2:
                        return None
                win.touchwin()
                win.refresh()
                edit.touchwin()
                edit.refresh()
                curses.curs_set(1)
        finally:
            curses.curs_set(0)

    def new_topic(self) -> None:
        forums = self.home.get("forums", [])
        if self.view == "home":
            if not forums:
                return
            if self.selected < len(forums):
                forum_id = forums[self.selected]["id"]
            else:
                recent_index = self.selected - len(forums)
                recent = self.home.get("recent", [])
                if not 0 <= recent_index < len(recent):
                    self.set_message("SELECT A CHANNEL OR SIGNAL FIRST", True)
                    return
                forum_id = recent[recent_index].get("forum_id")
                if forum_id is None:
                    self.set_message("SIGNAL HAS NO CHANNEL TARGET", True)
                    return
        else:
            forum_id = self.data["forum"]["id"]
        title = self.prompt_line(
            "NEW TOPIC", "SUBJECT:", 120, accept_label="Write message"
        )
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

    @modal_window
    def choose_from(self, title: str, choices: list[str]) -> int | None:
        if not choices:
            return None
        height, width = self.screen.getmaxyx()
        box_width = min(width - 6, max(52, max(len(choice) for choice in choices) + 8))
        box_height = min(height - 4, len(choices) + 4)
        y, x = (height - box_height) // 2, (width - box_width) // 2
        selected = 0
        start = 0
        win = curses.newwin(box_height, box_width, y, x)
        win.keypad(True)
        while True:
            win.erase()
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
            if key == "\x1b":
                return None
            if isinstance(key, str):
                pressed = key.lower()
                for index, choice in enumerate(choices):
                    if choice.startswith("[") and len(choice) > 2 and choice[2] == "]":
                        if choice[1].lower() == pressed:
                            return index
                if pressed == "b":
                    return None
            if key in (curses.KEY_DOWN, "j", "J"):
                selected = min(selected + 1, len(choices) - 1)
            elif key in (curses.KEY_UP, "k", "K"):
                selected = max(0, selected - 1)

    @modal_window
    def choose_multiple(
        self,
        title: str,
        choices: list[str],
        selected_by_default: bool = True,
    ) -> list[int] | None:
        if not choices:
            return []
        height, width = self.screen.getmaxyx()
        box_width = min(width - 4, max(58, max(len(choice) for choice in choices) + 10))
        box_height = min(height - 2, max(10, min(len(choices) + 5, height - 2)))
        y, x = (height - box_height) // 2, (width - box_width) // 2
        cursor = 0
        selected = set(range(len(choices))) if selected_by_default else set()
        win = curses.newwin(box_height, box_width, y, x)
        win.keypad(True)
        while True:
            win.erase()
            win.attron(self.primary)
            win.box()
            win.attroff(self.primary)
            win.addnstr(0, 3, f" {title} ", box_width - 6, self.bright)
            visible = box_height - 4
            start = max(0, min(cursor - visible // 2, len(choices) - visible))
            for row, choice in enumerate(choices[start : start + visible]):
                index = start + row
                attr = self.selected_attr if index == cursor else self.primary
                checked = "X" if index in selected else " "
                marker = "▶" if index == cursor else " "
                line = f" {marker} [{checked}] {choice}".ljust(box_width - 2)
                win.addnstr(1 + row, 1, line, box_width - 2, attr)
            footer = "[Space] Toggle  [A]ll  [N]one  [Enter] Accept  [Esc] Cancel"
            win.addnstr(box_height - 2, 2, footer, box_width - 4, self.accent)
            win.refresh()
            key = win.get_wch()
            if key in ("\n", "\r", curses.KEY_ENTER):
                return sorted(selected)
            if key == "\x1b":
                return None
            if key in (" ",):
                if cursor in selected:
                    selected.remove(cursor)
                else:
                    selected.add(cursor)
            elif key in ("a", "A"):
                selected = set(range(len(choices)))
            elif key in ("n", "N"):
                selected.clear()
            elif key in (curses.KEY_DOWN, "j", "J"):
                cursor = min(cursor + 1, len(choices) - 1)
            elif key in (curses.KEY_UP, "k", "K"):
                cursor = max(0, cursor - 1)

    def choose_theme(self) -> None:
        keys = list(THEMES)
        shortcuts = {
            "neon": "N",
            "amber": "A",
            "cyan": "C",
            "synthwave": "S",
            "ice": "I",
            "red": "R",
        }
        menu_names = {
            "neon": "Neon Terminal",
            "amber": "Amber Phosphor",
            "cyan": "Cyan — Electric Cyan",
            "synthwave": "Synthwave",
            "ice": "Ice Blue",
            "red": "Red Alert",
        }
        choices = [
            f"[{shortcuts[key]}]{menu_names[key][1:]}"
            f"{'  [ACTIVE]' if key == self.theme else ''}"
            for key in keys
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

    def choose_image_mode(self) -> None:
        keys = list(IMAGE_DISPLAY_MODES)
        active = self.home.get("profile", {}).get("image_mode", "text")
        menu_names = {
            "text": "No inline graphics",
            "kitty": "Kitty graphics",
            "iterm2": "ITerm2 images",
            "sixel": "Sixel graphics",
        }
        choices = [
            f"[{IMAGE_MODE_KEYS[key]}]{menu_names[key][1:]} — "
            f"{IMAGE_DISPLAY_MODES[key][1]}"
            f"{'  [ACTIVE]' if key == active else ''}"
            for key in keys
        ]
        selection = self.choose_from("IMAGE DISPLAY MODE", choices)
        if selection is None:
            return
        image_mode = keys[selection]
        try:
            self.client.call("set_image_mode", image_mode=image_mode)
            self.refresh_home()
            self.set_message(
                f"IMAGE VIEW MODE: {IMAGE_DISPLAY_MODES[image_mode][0].upper()}"
            )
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

    def view_post_attachment(self) -> None:
        posts = self.data.get("posts", [])
        if not posts:
            return
        attachments = posts[self.selected].get("attachments", [])
        if not attachments:
            self.set_message("SELECTED POST HAS NO ATTACHMENTS", True)
            return
        choices = [
            f"[{item['media_kind'].upper()}] {item['original_name']}  "
            f"{human_size(item['size_bytes'])}"
            for item in attachments
        ]
        selection = self.choose_from("VIEW ATTACHMENT", choices)
        if selection is not None:
            self.view_attachment(attachments[selection])

    def view_attachment(self, item: dict[str, Any]) -> None:
        image_mode = self.home.get("profile", {}).get("image_mode", "text")
        if image_mode == "text":
            self._terminal_attachment_preview(item, None, image_mode)
            return
        if item.get("media_kind") != "image":
            self.set_message(
                "INLINE PREVIEW IS FOR IMAGES; USE D TO DOWNLOAD THIS ATTACHMENT",
                True,
            )
            return
        size = int(item.get("size_bytes", 0))
        if size > MAX_INLINE_PREVIEW_BYTES:
            self.set_message(
                f"IMAGE EXCEEDS {human_size(MAX_INLINE_PREVIEW_BYTES)} PREVIEW LIMIT; "
                "USE D TO DOWNLOAD",
                True,
            )
            return
        if image_mode == "kitty" and item.get("mime_type") != "image/png":
            self.set_message(
                "KITTY MODE PREVIEWS PNG FILES; USE D TO DOWNLOAD THIS FORMAT",
                True,
            )
            return
        if image_mode == "sixel" and not Path("/usr/bin/img2sixel").is_file():
            self.set_message(
                "SIXEL PREVIEW NEEDS /usr/bin/img2sixel ON THE PI; USE D TO DOWNLOAD",
                True,
            )
            return
        try:
            with tempfile.TemporaryDirectory(prefix="cataclysmbbs-preview-") as raw_dir:
                preview_dir = Path(raw_dir)
                preview_dir.chmod(0o700)
                path = self.client.download(
                    int(item["id"]),
                    preview_dir,
                    lambda done, total: self.draw_progress("PREPARING PREVIEW", done, total),
                )
                self._terminal_attachment_preview(item, path, image_mode)
        except (ClientError, OSError, subprocess.SubprocessError) as exc:
            self.set_message(f"PREVIEW FAILED: {exc}", True)

    def _terminal_attachment_preview(
        self,
        item: dict[str, Any],
        path: Path | None,
        image_mode: str,
    ) -> None:
        height, width = self.screen.getmaxyx()
        output = sys.stdout.buffer
        curses.def_prog_mode()
        curses.endwin()
        kitty_visible = False
        try:
            output.write(b"\x1b[2J\x1b[H")
            heading = (
                f"CataclysmBBS image view\r\n"
                f"File: {item.get('original_name', 'attachment')}\r\n"
                f"Type: {item.get('mime_type', 'unknown')}  "
                f"Size: {human_size(int(item.get('size_bytes', 0)))}\r\n"
                f"Topic: {item.get('topic_title', self.data.get('topic', {}).get('title', ''))}\r\n"
                f"Mode: {IMAGE_DISPLAY_MODES.get(image_mode, IMAGE_DISPLAY_MODES['text'])[0]}\r\n\r\n"
            )
            output.write(heading.encode("utf-8", "replace"))
            if path is not None and image_mode == "kitty":
                self._write_kitty_png(output, path, width - 4, height - 9)
                kitty_visible = True
            elif path is not None and image_mode == "iterm2":
                self._write_iterm2_image(output, path, width - 4, height - 9)
            elif path is not None and image_mode == "sixel":
                result = subprocess.run(
                    [
                        "/usr/bin/img2sixel",
                        "-w",
                        str(max(320, min(1200, (width - 4) * 10))),
                        "-h",
                        str(max(200, min(800, (height - 9) * 20))),
                        str(path),
                    ],
                    check=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=30,
                )
                output.write(result.stdout)
            else:
                output.write(
                    b"Text-only mode does not send terminal graphics.\r\n"
                    b"Use D to download the attachment, or select A in Xfer to change mode.\r\n"
                )
            output.write(b"\r\n\r\nPress Enter to return to CataclysmBBS...")
            output.flush()
            sys.stdin.readline()
        finally:
            if kitty_visible:
                output.write(b"\x1b_Ga=d,d=A\x1b\\")
                output.flush()
            curses.reset_prog_mode()
            curses.curs_set(0)
            self.screen.keypad(True)
            self.screen.clear()
            self.screen.refresh()

    @staticmethod
    def _write_kitty_png(
        output: Any, path: Path, columns: int, rows: int
    ) -> None:
        first = True
        with path.open("rb") as stream:
            while True:
                chunk = stream.read(3072)
                if not chunk:
                    break
                next_chunk = stream.peek(1) if hasattr(stream, "peek") else b""
                more = 1 if next_chunk else 0
                metadata = (
                    f"a=T,f=100,c={max(1, min(columns, 100))},"
                    f"r={max(1, min(rows, 40))}," if first else ""
                )
                output.write(f"\x1b_G{metadata}m={more};".encode("ascii"))
                output.write(base64.b64encode(chunk))
                output.write(b"\x1b\\")
                first = False

    @staticmethod
    def _write_iterm2_image(
        output: Any, path: Path, columns: int, rows: int
    ) -> None:
        name = base64.b64encode(path.name.encode("utf-8", "replace")).decode("ascii")
        data = base64.b64encode(path.read_bytes())
        params = (
            f"name={name};size={path.stat().st_size};inline=1;"
            f"width={max(1, min(columns, 100))};"
            f"height={max(1, min(rows, 40))};preserveAspectRatio=1"
        )
        output.write(f"\x1b]1337;File={params}:".encode("ascii"))
        output.write(data)
        output.write(b"\x07")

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
        self.force_full_redraw = True

    def open_transfers(self) -> None:
        if self.view != "files":
            self.transfer_return = (self.view, self.data, self.selected)
            self.transfer_post_id = None
            if self.view == "topic":
                posts = self.data.get("posts", [])
                if posts and self.selected < len(posts):
                    self.transfer_post_id = int(posts[self.selected]["id"])
        try:
            self.data = self.client.call("attachments")
            self.view = "files"
            self.selected = 0
            valid_ids = {item["id"] for item in self.data.get("attachments", [])}
            self.transfer_selected.intersection_update(valid_ids)
        except ClientError as exc:
            self.set_message(str(exc), True)

    def return_from_transfers(self) -> None:
        if self.transfer_return is not None:
            return_view, return_data, return_selected = self.transfer_return
            self.transfer_return = None
            if return_view == "topic":
                try:
                    topic_id = int(return_data["topic"]["id"])
                    self.data = self.client.call("topic", topic_id=topic_id)
                    self.view = "topic"
                    self.selected = min(
                        return_selected,
                        max(0, len(self.data.get("posts", [])) - 1),
                    )
                except (ClientError, KeyError, TypeError, ValueError) as exc:
                    self.refresh_home()
                    self.view = "home"
                    self.selected = 0
                    self.set_message(f"COULD NOT REFRESH TOPIC: {exc}", True)
            else:
                self.view, self.data, self.selected = (
                    return_view,
                    return_data,
                    return_selected,
                )
        else:
            self.refresh_home()
            self.view = "home"
            self.selected = 0
        self.transfer_post_id = None
        self.transfer_selected.clear()

    def handle_transfer_key(self, key: Any) -> None:
        attachments = self.data.get("attachments", [])
        if key in (curses.KEY_DOWN, "j", "J"):
            self.selected = min(self.selected + 1, self.max_selection())
            return
        if key in (curses.KEY_UP, "k", "K"):
            self.selected = max(0, self.selected - 1)
            return
        if key == " " and attachments:
            attachment_id = attachments[self.selected]["id"]
            if attachment_id in self.transfer_selected:
                self.transfer_selected.remove(attachment_id)
            else:
                self.transfer_selected.add(attachment_id)
            return
        if not isinstance(key, str):
            return
        pressed = key.lower()
        if pressed == "b":
            self.return_from_transfers()
        elif pressed == "f":
            self.transfer_glob_select()
        elif pressed == "u":
            self.transfer_upload_from_computer()
        elif pressed == "e":
            self.transfer_upload_paths()
        elif pressed == "d":
            self.transfer_download_selected()
        elif pressed == "v" and attachments:
            self.view_attachment(attachments[self.selected])
        elif pressed == "g":
            self.choose_image_mode()
        elif pressed == "i":
            self.open_irc()
        elif pressed == "r":
            self.open_transfers()
            self.set_message("TRANSFER LIST REFRESHED")
        elif pressed == "o":
            self.refresh_home()
            self.view = "home"
            self.selected = 0
        elif pressed == "m":
            self.open_messages("inbox")
        elif pressed == "s":
            self.search()
        elif pressed == "t":
            self.choose_theme()
        elif pressed == "h":
            self.previous_view = "files"
            self.view = "help"
        elif (
            pressed == "a"
            and self.home.get("profile", {}).get("role") == "admin"
        ):
            self.open_admin()

    def transfer_upload_from_computer(self) -> None:
        if self.transfer_post_id is None:
            self.set_message(
                "OPEN A TOPIC, SELECT YOUR POST, THEN PRESS X TO SET THE UPLOAD TARGET",
                True,
            )
            return
        mode = terminal_upload_mode()
        saved_image_mode = self.home.get("profile", {}).get("image_mode")
        if mode is None and saved_image_mode in {"iterm2", "kitty"}:
            mode = saved_image_mode
        if mode is None:
            selection = self.choose_from(
                "UPLOAD FROM YOUR COMPUTER",
                [
                    "[I]Term2 Mac picker — paste a path with Cmd-Shift-G",
                    "[K]itty terminal transfer — enter a local path",
                    "[S]FTP-staged Pi path",
                    "[C]ancel",
                ],
            )
            if selection is None or selection == 3:
                return
            mode = ("iterm2", "kitty", "staged")[selection]
        if mode == "staged":
            self.transfer_upload_paths()
            return
        try:
            if mode == "iterm2":
                files = self._receive_iterm2_upload()
            else:
                files = self._receive_kitty_upload()
            if not files:
                return
            uploaded = self._upload_files_to_board(files, confirm=False)
            if mode == "iterm2":
                for path in uploaded:
                    path.unlink(missing_ok=True)
        except (ClientError, OSError) as exc:
            self.set_message(str(exc), True)

    def _restore_curses_after_terminal_transfer(self) -> None:
        curses.reset_prog_mode()
        curses.curs_set(0)
        self.screen.keypad(True)
        self.screen.clear()
        self.screen.refresh()
        self.force_full_redraw = True

    def _receive_iterm2_upload(self) -> list[Path]:
        archive_path: Path | None = None
        input_stream = getattr(sys.stdin, "buffer", sys.stdin)
        output_stream = getattr(sys.stdout, "buffer", sys.stdout)
        input_fd = sys.stdin.fileno()
        saved_terminal = termios.tcgetattr(input_fd)
        quiet_terminal = saved_terminal.copy()
        quiet_terminal[3] &= ~termios.ECHO
        curses.def_prog_mode()
        curses.endwin()

        def read_terminal_line(limit: int, timeout: float) -> bytes:
            readable, _, _ = select.select([input_fd], [], [], timeout)
            if not readable:
                raise ClientError(
                    "ITERM2 DID NOT RESPOND; USE E FOR SFTP STAGING"
                )
            return input_stream.readline(limit)

        try:
            try:
                termios.tcsetattr(input_fd, termios.TCSADRAIN, quiet_terminal)
                output_stream.write(
                    b"\r\nCataclysmBBS local upload\r\n"
                    b"Choose one or more files on your Mac. "
                    b"Press Cmd-Shift-G in the picker to paste a full path.\r\n"
                )
                output_stream.write(ITERM2_UPLOAD_REQUEST.encode("ascii"))
                output_stream.flush()
                status = read_terminal_line(64, 15).strip()
                if status == b"abort":
                    raise ClientError("LOCAL FILE SELECTION CANCELLED")
                if status != b"ok":
                    raise ClientError(
                        "ITERM2 UPLOAD WAS NOT ACCEPTED; USE E FOR SFTP STAGING"
                    )
                output_stream.write(b"Receiving selected files")
                output_stream.flush()
                encoded_limit = (
                    MAX_TERMINAL_UPLOAD_BYTES * 4 // 3
                ) + 16 * 1024
                encoded_size = 0
                decoded_size = 0
                carry = b""
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    prefix="cataclysmbbs-iterm-upload-",
                    delete=False,
                ) as archive:
                    archive_path = Path(archive.name)
                    while True:
                        line = read_terminal_line(1024 * 1024, 120)
                        if line == b"":
                            raise ClientError(
                                "ITERM2 UPLOAD ENDED BEFORE COMPLETION"
                            )
                        payload = line.strip()
                        if not payload:
                            break
                        encoded_size += len(payload)
                        if encoded_size > encoded_limit:
                            raise ClientError(
                                "LOCAL UPLOAD EXCEEDS "
                                f"{human_size(MAX_TERMINAL_UPLOAD_BYTES)}"
                            )
                        carry += payload
                        decode_length = len(carry) // 4 * 4
                        if decode_length:
                            decoded = base64.b64decode(
                                carry[:decode_length],
                                validate=True,
                            )
                            archive.write(decoded)
                            decoded_size += len(decoded)
                            carry = carry[decode_length:]
                            if decoded_size > MAX_TERMINAL_UPLOAD_BYTES:
                                raise ClientError(
                                    "LOCAL UPLOAD EXCEEDS "
                                    f"{human_size(MAX_TERMINAL_UPLOAD_BYTES)}"
                                )
                            if (
                                decoded_size
                                and decoded_size % (8 * 1024 * 1024)
                                < len(decoded)
                            ):
                                output_stream.write(b".")
                                output_stream.flush()
                    if carry:
                        decoded = base64.b64decode(carry, validate=True)
                        archive.write(decoded)
                output_stream.write(b" received.\r\n")
                output_stream.flush()
            except binascii.Error as exc:
                raise ClientError("ITERM2 RETURNED INVALID FILE DATA") from exc
            finally:
                termios.tcsetattr(input_fd, termios.TCSADRAIN, saved_terminal)
                self._restore_curses_after_terminal_transfer()
            if archive_path is None:
                return []
            return extract_terminal_upload_archive(
                archive_path,
                self.uploads_dir,
            )
        finally:
            if archive_path is not None:
                archive_path.unlink(missing_ok=True)

    def _receive_kitty_upload(self) -> list[Path]:
        kitten = shutil.which("kitten")
        if kitten is None:
            raise ClientError(
                "KITTY TRANSFER HELPER IS NOT AVAILABLE; USE ITERM2 OR E FOR SFTP"
            )
        local_path = self.prompt_line(
            "KITTY LOCAL UPLOAD",
            "PATH ON YOUR COMPUTER:",
            4096,
            accept_label="Request file",
        )
        if not local_path:
            return []
        before = {
            path: (path.stat().st_mtime_ns, path.stat().st_size)
            for path in self.uploads_dir.rglob("*")
            if path.is_file() and not path.is_symlink()
        }
        curses.def_prog_mode()
        curses.endwin()
        try:
            result = subprocess.run(
                [
                    kitten,
                    "transfer",
                    "--direction=upload",
                    "--confirm-paths",
                    local_path,
                    f"{self.uploads_dir}/",
                ],
                check=False,
                timeout=3600,
            )
        except subprocess.TimeoutExpired as exc:
            raise ClientError("KITTY LOCAL UPLOAD TIMED OUT") from exc
        finally:
            self._restore_curses_after_terminal_transfer()
        if result.returncode != 0:
            raise ClientError(f"KITTY LOCAL UPLOAD FAILED ({result.returncode})")
        files = [
            path
            for path in self.uploads_dir.rglob("*")
            if (
                path.is_file()
                and not path.is_symlink()
                and before.get(path)
                != (path.stat().st_mtime_ns, path.stat().st_size)
            )
        ]
        if not files:
            raise ClientError("KITTY DID NOT TRANSFER ANY REGULAR FILES")
        if len(files) > MAX_TERMINAL_UPLOAD_FILES:
            raise ClientError(
                f"KITTY UPLOAD EXCEEDS THE {MAX_TERMINAL_UPLOAD_FILES}-FILE LIMIT"
            )
        return sorted(files, key=lambda path: str(path).lower())

    def _home_confined_path(self, raw_path: str) -> Path:
        path = Path(raw_path)
        if not path.is_absolute():
            raise ClientError("FULL ABSOLUTE PATH REQUIRED")
        home = Path.home().resolve()
        resolved = path.resolve(strict=False)
        try:
            resolved.relative_to(home)
        except ValueError as exc:
            raise ClientError(f"PATH MUST REMAIN UNDER {home}") from exc
        return resolved

    def _upload_files_to_board(
        self,
        files: list[Path],
        *,
        confirm: bool = True,
    ) -> list[Path]:
        if self.transfer_post_id is None:
            raise ClientError("NO BOARD POST IS SELECTED FOR THIS UPLOAD")
        selected_files = files
        if confirm:
            chosen = self.choose_multiple(
                "SELECT FILES TO UPLOAD",
                [f"{item.name}  {human_size(item.stat().st_size)}" for item in files],
            )
            if chosen is None:
                return []
            selected_files = [files[index] for index in chosen]
        if not selected_files:
            raise ClientError("NO FILES SELECTED")
        total_bytes = sum(item.stat().st_size for item in selected_files)
        completed_bytes = 0
        for index, item in enumerate(selected_files, start=1):
            base = completed_bytes
            self.client.upload(
                self.transfer_post_id,
                item,
                lambda done, _total, i=index, name=item.name, base_done=base: self.draw_progress(
                    f"UPLOAD {i}/{len(selected_files)} {name}",
                    base_done + done,
                    total_bytes,
                ),
            )
            completed_bytes += item.stat().st_size
        self.open_transfers()
        self.set_message(
            f"UPLOADED {len(selected_files)} LOCAL FILES TO "
            f"POST #{self.transfer_post_id}"
        )
        return selected_files

    def transfer_upload_paths(self) -> None:
        if self.transfer_post_id is None:
            self.set_message(
                "OPEN A TOPIC, SELECT YOUR POST, THEN PRESS X TO SET THE UPLOAD TARGET",
                True,
            )
            return
        default_pattern = str(self.uploads_dir / "*")
        pattern = self.prompt_line(
            "BOARD UPLOAD",
            "FULL PATH OR WILDCARD:",
            4096,
            initial=default_pattern,
            accept_label="Find files",
        )
        if not pattern:
            return
        try:
            pattern_path = Path(pattern)
            if not pattern_path.is_absolute():
                raise ClientError("FULL ABSOLUTE PATH REQUIRED")
            home = Path.home().resolve()
            try:
                pattern_path.parent.resolve(strict=False).relative_to(home)
            except ValueError as exc:
                raise ClientError(f"PATH MUST REMAIN UNDER {home}") from exc
            matches = glob.glob(pattern)
            if not matches:
                if glob.has_magic(pattern):
                    raise ClientError(f"NO FILES MATCH: {pattern}")
                raise ClientError(f"FILE NOT FOUND: {pattern}")
            files: list[Path] = []
            seen: set[Path] = set()
            for match in matches:
                source = Path(match)
                if source.is_symlink():
                    continue
                resolved = self._home_confined_path(str(source))
                if (
                    resolved not in seen
                    and resolved.is_file()
                    and os.access(resolved, os.R_OK)
                ):
                    seen.add(resolved)
                    files.append(resolved)
            files.sort(key=lambda item: str(item).lower())
            if not files:
                raise ClientError("MATCHES CONTAIN NO READABLE REGULAR FILES")
            if len(files) > 50:
                raise ClientError("WILDCARD MATCHES MORE THAN THE 50-FILE BATCH LIMIT")
            self._upload_files_to_board(files)
        except (ClientError, OSError) as exc:
            self.set_message(str(exc), True)

    def transfer_glob_select(self) -> None:
        pattern = self.prompt_line(
            "SELECT DOWNLOADS",
            "ATTACHMENT NAME WILDCARD:",
            160,
            initial="*",
            accept_label="Select matches",
        )
        if not pattern:
            return
        matches = {
            item["id"]
            for item in self.data.get("attachments", [])
            if fnmatch.fnmatchcase(item["original_name"], pattern)
        }
        if not matches:
            self.set_message(f"NO ATTACHMENTS MATCH: {pattern}", True)
            return
        self.transfer_selected.update(matches)
        self.set_message(f"SELECTED {len(matches)} MATCHING ATTACHMENTS")

    def transfer_download_selected(self) -> None:
        items = [
            item
            for item in self.data.get("attachments", [])
            if item["id"] in self.transfer_selected
        ]
        if not items:
            self.set_message("SELECT ONE OR MORE ATTACHMENTS WITH SPACE OR GLOB", True)
            return
        raw_destination = self.prompt_line(
            "BOARD DOWNLOAD",
            "FULL DESTINATION DIRECTORY:",
            4096,
            initial=str(self.downloads_dir),
            accept_label="Export files",
        )
        if not raw_destination:
            return
        try:
            destination = self._home_confined_path(raw_destination)
            if destination.exists() and not destination.is_dir():
                raise ClientError(f"DESTINATION IS NOT A DIRECTORY: {destination}")
            destination.mkdir(parents=True, exist_ok=True, mode=0o700)
            total_bytes = sum(int(item["size_bytes"]) for item in items)
            completed_bytes = 0
            for index, item in enumerate(items, start=1):
                base = completed_bytes
                self.client.download(
                    item["id"],
                    destination,
                    lambda done, _total, i=index, name=item["original_name"], base_done=base: self.draw_progress(
                        f"DOWNLOAD {i}/{len(items)} {name}",
                        base_done + done,
                        total_bytes,
                    ),
                )
                completed_bytes += int(item["size_bytes"])
            count = len(items)
            self.transfer_selected.clear()
            self.set_message(f"DOWNLOADED {count} FILES TO {destination}")
        except (ClientError, OSError) as exc:
            self.set_message(str(exc), True)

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
            recipient = self.prompt_line("MAIL MESSAGE", "TO USER:", 32)
        if not recipient:
            return
        if subject is None:
            subject = self.prompt_line(
                "MAIL MESSAGE", "SUBJECT:", 120, accept_label="Write message"
            )
        if not subject:
            return
        body = self.editor(f"MAIL TO @{recipient}", submit_label="Send")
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
            self.set_message(f"MAIL SENT TO @{recipient}")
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

    def delete_current_message(self) -> None:
        messages = self.data.get("messages", []) if self.view == "messages" else []
        if self.view == "messages":
            if not messages:
                self.set_message("NO MAIL SELECTED", True)
                return
            message = messages[self.selected]
        else:
            message = self.data
        try:
            message_id = int(message["id"])
            subject = str(message.get("subject", ""))
        except (KeyError, TypeError, ValueError):
            self.set_message("NO MAIL SELECTED", True)
            return
        box = getattr(self, "mailbox", "inbox")
        choice = self.choose_from(
            f"DELETE MAIL #{message_id}",
            [
                f"[D]elete from {box}: {clipped(subject, 56)}",
                "[C]ancel",
            ],
        )
        if choice != 0:
            return
        previous_selection = self.selected
        try:
            self.client.call(
                "delete_message",
                message_id=message_id,
                box=box,
            )
            self.open_messages(box)
            self.selected = min(
                previous_selection,
                max(0, len(self.data.get("messages", [])) - 1),
            )
            self.set_message(f"DELETED MAIL #{message_id} FROM {box.upper()}")
        except ClientError as exc:
            self.set_message(f"MAIL DELETE FAILED: {exc}", True)

    def open_admin(self) -> None:
        if self.home.get("profile", {}).get("role") != "admin":
            self.set_message("ADMINISTRATOR ACCESS REQUIRED", True)
            return
        if self.view not in {
            "admin",
            "admin_forums",
            "admin_topic",
            "admin_post",
            "admin_users",
            "admin_status",
        }:
            self.admin_return = (self.view, self.data, self.selected)
        self.view = "admin"
        self.data = {}
        self.selected = 0

    def return_from_admin(self) -> None:
        if self.admin_return is not None:
            self.view, self.data, self.selected = self.admin_return
            self.admin_return = None
        else:
            self.refresh_home()
            self.view = "home"
            self.selected = 0

    def handle_admin_key(self, key: Any) -> None:
        if not isinstance(key, str):
            return
        pressed = key.lower()
        if pressed == "f":
            self.open_admin_forums()
        elif pressed == "i":
            self.admin_set_banner()
        elif pressed == "t":
            if self._admin_selected_topic() is None:
                self.set_message("OPEN OR SELECT A TOPIC FIRST", True)
            else:
                self.view = "admin_topic"
                self.data = {}
                self.selected = 0
        elif pressed == "p":
            if self._admin_selected_post() is None:
                self.set_message("OPEN A TOPIC AND SELECT A POST FIRST", True)
            else:
                self.view = "admin_post"
                self.data = {}
                self.selected = 0
        elif pressed == "u":
            self.open_admin_users()
        elif pressed == "v":
            self.admin_board_status()
        elif pressed == "o":
            self.refresh_home()
            self.view = "home"
            self.selected = 0
            self.admin_return = None
        elif pressed == "m":
            self.open_messages("inbox")
        elif pressed == "b":
            self.return_from_admin()

    def handle_admin_forums_key(self, key: Any) -> None:
        if key in (curses.KEY_DOWN, "j", "J"):
            self.selected = min(self.selected + 1, self.max_selection())
            return
        if key in (curses.KEY_UP, "k", "K"):
            self.selected = max(0, self.selected - 1)
            return
        if not isinstance(key, str):
            return
        pressed = key.lower()
        if pressed == "n":
            self.admin_add_forum()
        elif pressed == "e":
            self.admin_edit_forum()
        elif pressed == "m":
            self.admin_move_forum()
        elif pressed == "d":
            self.admin_delete_forum()
        elif pressed == "b":
            self.view = "admin"
            self.data = {}
            self.selected = 0

    def handle_admin_topic_key(self, key: Any) -> None:
        if not isinstance(key, str):
            return
        pressed = key.lower()
        if pressed == "a":
            self.admin_add_topic()
        elif pressed == "r":
            self.admin_rename_topic()
        elif pressed == "m":
            self.admin_move_topic()
        elif pressed == "d":
            self.admin_delete_topic()
        elif pressed == "b":
            self.view = "admin"
            self.data = {}
            self.selected = 0

    def handle_admin_post_key(self, key: Any) -> None:
        if not isinstance(key, str):
            return
        pressed = key.lower()
        if pressed == "a":
            self.admin_add_post()
        elif pressed == "e":
            self.admin_edit_post()
        elif pressed == "m":
            self.admin_move_post()
        elif pressed == "d":
            self.admin_delete_post()
        elif pressed == "b":
            self.view = "admin"
            self.data = {}
            self.selected = 0

    def handle_admin_users_key(self, key: Any) -> None:
        if key in (curses.KEY_DOWN, "j", "J"):
            self.selected = min(self.selected + 1, self.max_selection())
            return
        if key in (curses.KEY_UP, "k", "K"):
            self.selected = max(0, self.selected - 1)
            return
        if key in (curses.KEY_ENTER, "\n", "\r"):
            self.admin_edit_user()
            return
        if not isinstance(key, str):
            return
        pressed = key.lower()
        if pressed == "b":
            self.view = "admin"
            self.data = {}
            self.selected = 0
        elif pressed == "n":
            self.admin_add_user()
        elif pressed == "e":
            self.admin_edit_user()
        elif pressed == "d":
            self.admin_delete_user()
        elif pressed == "o":
            self.refresh_home()
            self.view = "home"
            self.selected = 0
        elif pressed == "m":
            self.open_messages("inbox")
        elif pressed == "x":
            self.open_transfers()
        elif pressed == "s":
            self.search()
        elif pressed == "t":
            self.choose_theme()
        elif pressed == "h":
            self.previous_view = "admin_users"
            self.view = "help"
        elif pressed == "i":
            self.open_irc()

    def handle_admin_status_key(self, key: Any) -> None:
        if not isinstance(key, str):
            return
        pressed = key.lower()
        if pressed == "b":
            self.view = "admin"
            self.data = {}
            self.selected = 0
        elif pressed == "o":
            self.refresh_home()
            self.view = "home"
            self.data = self.home
            self.selected = 0
            self.admin_return = None

    def open_admin_users(self) -> None:
        try:
            self.data = self.client.call("directory", include_inactive=True)
            self.view = "admin_users"
            self.selected = 0
        except ClientError as exc:
            self.set_message(str(exc), True)

    def open_admin_forums(self, selected_forum_id: int | None = None) -> None:
        try:
            self.data = self.client.call("admin_forums")
            self.view = "admin_forums"
            forums = self.data.get("forums", [])
            if selected_forum_id is None:
                self.selected = min(self.selected, max(0, len(forums) - 1))
            else:
                self.selected = next(
                    (
                        index
                        for index, forum in enumerate(forums)
                        if int(forum["id"]) == selected_forum_id
                    ),
                    0,
                )
        except ClientError as exc:
            self.set_message(str(exc), True)

    def admin_set_banner(self) -> None:
        current = self.home.get("board", {}).get("banner_name", "CataclysmBBS")
        banner_name = self.prompt_line(
            "BOARD IDENTITY",
            "LARGE BANNER NAME (1-24 CHARACTERS):",
            24,
            initial=current,
        )
        if not banner_name:
            return
        try:
            result = self.client.call(
                "admin_set_banner",
                banner_name=banner_name,
            )
            self.refresh_home()
            self.set_message(
                f"BOARD BANNER CHANGED TO {result['banner_name']}; "
                "CATACLYSMBBS BRANDING RETAINED"
            )
        except ClientError as exc:
            self.set_message(str(exc), True)

    def _selected_admin_forum(self) -> dict[str, Any] | None:
        forums = self.data.get("forums", [])
        if not forums or self.selected >= len(forums):
            return None
        return forums[self.selected]

    def admin_add_forum(self) -> None:
        name = self.prompt_line("NEW FORUM", "NAME:", 60)
        if not name:
            return
        description = self.prompt_line(
            "NEW FORUM",
            "DESCRIPTION:",
            200,
        )
        if not description:
            return
        icon = self.prompt_line(
            "NEW FORUM",
            "ICON (1-4 CHARACTERS):",
            4,
            initial="◆",
        )
        if not icon:
            return
        try:
            result = self.client.call(
                "admin_create_forum",
                name=name,
                description=description,
                icon=icon,
            )
            self.open_admin_forums(int(result["forum_id"]))
            self.refresh_home()
            self.set_message(f"CREATED FORUM: {result['name']}")
        except ClientError as exc:
            self.set_message(str(exc), True)

    def admin_edit_forum(self) -> None:
        forum = self._selected_admin_forum()
        if forum is None:
            self.set_message("NO FORUM SELECTED", True)
            return
        edited = self.forum_edit_dialog(forum)
        if edited is None:
            return
        name, description = edited
        try:
            result = self.client.call(
                "admin_edit_forum",
                forum_id=forum["id"],
                name=name,
                description=description,
            )
            self.open_admin_forums(int(forum["id"]))
            self.refresh_home()
            self.set_message(
                f"UPDATED FORUM #{forum['id']}: {result['name']}"
            )
        except ClientError as exc:
            self.set_message(str(exc), True)

    def admin_move_forum(self) -> None:
        forum = self._selected_admin_forum()
        if forum is None:
            self.set_message("NO FORUM SELECTED", True)
            return
        choice = self.choose_from(
            f"MOVE {forum['name']}",
            ["[U]p one position", "[D]own one position"],
        )
        if choice is None:
            return
        direction = "up" if choice == 0 else "down"
        try:
            self.client.call(
                "admin_move_forum",
                forum_id=forum["id"],
                direction=direction,
            )
            self.open_admin_forums(int(forum["id"]))
            self.refresh_home()
            self.set_message(f"MOVED {forum['name']} {direction.upper()}")
        except ClientError as exc:
            self.set_message(str(exc), True)

    def admin_delete_forum(self) -> None:
        forum = self._selected_admin_forum()
        if forum is None:
            self.set_message("NO FORUM SELECTED", True)
            return
        confirmation = self.prompt_line(
            "DELETE FORUM",
            (
                f"{forum['topics']} TOPICS / {forum['posts']} POSTS. "
                f"TYPE DELETE {forum['id']}:"
            ),
            24,
        )
        if confirmation != f"DELETE {forum['id']}":
            self.set_message("FORUM DELETION CANCELLED", True)
            return
        try:
            result = self.client.call(
                "admin_delete_forum",
                forum_id=forum["id"],
            )
            self.open_admin_forums()
            self.refresh_home()
            self.set_message(
                f"DELETED {result['name']}: "
                f"{result['topics']} TOPICS / {result['posts']} POSTS"
            )
            if result.get("orphaned_files"):
                self.set_message(
                    f"FORUM DELETED; {result['orphaned_files']} FILES "
                    "NEED MANUAL CLEANUP",
                    True,
                )
        except ClientError as exc:
            self.set_message(str(exc), True)

    def admin_board_status(self) -> None:
        self.refresh_home()
        self.view = "admin_status"
        self.data = {}
        self.selected = 0

    def _admin_context_forum_id(self) -> int | None:
        if not self.admin_return:
            return None
        context_view, context_data, _context_selected = self.admin_return
        if context_view == "topic":
            topic = context_data.get("topic", {})
            return int(topic["forum_id"]) if topic.get("forum_id") else None
        if context_view == "forum":
            forum = context_data.get("forum", {})
            return int(forum["id"]) if forum.get("id") else None
        return None

    def _admin_selected_topic(self) -> tuple[int, str, int] | None:
        if not self.admin_return:
            return None
        context_view, context_data, context_selected = self.admin_return
        if context_view == "topic":
            topic = context_data.get("topic", {})
            return int(topic["id"]), topic["title"], int(topic["forum_id"])
        if context_view == "forum":
            topics = context_data.get("topics", [])
            if topics and context_selected < len(topics):
                topic = topics[context_selected]
                return int(topic["id"]), topic["title"], int(context_data["forum"]["id"])
        return None

    def _admin_selected_post(self) -> dict[str, Any] | None:
        if not self.admin_return or self.admin_return[0] != "topic":
            return None
        _view, context_data, context_selected = self.admin_return
        posts = context_data.get("posts", [])
        if not posts or context_selected >= len(posts):
            return None
        return posts[context_selected]

    def admin_add_topic(self) -> None:
        forum_id = self._admin_context_forum_id()
        if forum_id is None:
            self.set_message("OPEN A FORUM OR TOPIC FIRST", True)
            return
        title = self.prompt_line(
            "ADMIN // NEW TOPIC",
            "SUBJECT:",
            120,
            accept_label="Write message",
        )
        if not title:
            return
        body = self.editor(f"ADMIN COMPOSE // {title}")
        if not body:
            return
        try:
            result = self.client.call(
                "new_topic",
                forum_id=forum_id,
                title=title,
                body=body,
            )
            self.admin_return = None
            self.open_topic(int(result["topic_id"]))
            self.refresh_home()
            self.set_message(f"CREATED TOPIC #{result['topic_id']}")
        except ClientError as exc:
            self.set_message(str(exc), True)

    def admin_rename_topic(self) -> None:
        selected = self._admin_selected_topic()
        if selected is None:
            self.set_message("OPEN OR SELECT A TOPIC FIRST", True)
            return
        topic_id, title, _forum_id = selected
        new_title = self.prompt_line(
            "RENAME TOPIC",
            f"NEW TITLE FOR #{topic_id}:",
            120,
            initial=title,
        )
        if not new_title:
            return
        try:
            self.client.call(
                "admin_rename_topic",
                topic_id=topic_id,
                title=new_title,
            )
            self.admin_return = None
            self.open_topic(topic_id)
            self.refresh_home()
            self.set_message(f"RENAMED TOPIC #{topic_id}")
        except ClientError as exc:
            self.set_message(str(exc), True)

    def admin_move_topic(self) -> None:
        selected = self._admin_selected_topic()
        if selected is None:
            self.set_message("OPEN OR SELECT A TOPIC FIRST", True)
            return
        topic_id, title, forum_id = selected
        try:
            forums = self.client.call("admin_forums").get("forums", [])
        except ClientError as exc:
            self.set_message(str(exc), True)
            return
        targets = [forum for forum in forums if int(forum["id"]) != forum_id]
        if not targets:
            self.set_message("CREATE ANOTHER FORUM BEFORE MOVING THIS TOPIC", True)
            return
        choice = self.choose_from(
            f"MOVE TOPIC #{topic_id}",
            [
                f"{forum.get('icon', '◆')} {forum['name']} "
                f"({forum['topics']} topics)"
                for forum in targets
            ],
        )
        if choice is None:
            return
        target = targets[choice]
        try:
            self.client.call(
                "admin_move_topic",
                topic_id=topic_id,
                target_forum_id=target["id"],
            )
            self.admin_return = None
            self.open_topic(topic_id)
            self.refresh_home()
            self.set_message(f"MOVED {clipped(title, 36)} TO {target['name']}")
        except ClientError as exc:
            self.set_message(str(exc), True)

    def admin_add_post(self) -> None:
        selected = self._admin_selected_topic()
        if selected is None:
            self.set_message("OPEN A TOPIC FIRST", True)
            return
        topic_id, title, _forum_id = selected
        body = self.editor(f"ADMIN POST // {title}")
        if not body:
            return
        try:
            result = self.client.call("reply", topic_id=topic_id, body=body)
            self.admin_return = None
            self.open_topic(topic_id)
            self.selected = next(
                (
                    index
                    for index, post in enumerate(self.data.get("posts", []))
                    if int(post["id"]) == int(result["post_id"])
                ),
                max(0, len(self.data.get("posts", [])) - 1),
            )
            self.refresh_home()
            self.set_message(f"ADDED POST #{result['post_id']}")
        except ClientError as exc:
            self.set_message(str(exc), True)

    def admin_edit_post(self) -> None:
        post = self._admin_selected_post()
        selected_topic = self._admin_selected_topic()
        if post is None or selected_topic is None:
            self.set_message("OPEN A TOPIC AND SELECT A POST FIRST", True)
            return
        topic_id, _title, _forum_id = selected_topic
        body = self.editor(
            f"EDIT POST #{post['id']} BY @{post['author']}",
            initial=post["body"],
        )
        if not body:
            return
        try:
            self.client.call(
                "admin_edit_post",
                post_id=post["id"],
                body=body,
            )
            self.admin_return = None
            self.open_topic(topic_id)
            self.selected = next(
                (
                    index
                    for index, item in enumerate(self.data.get("posts", []))
                    if int(item["id"]) == int(post["id"])
                ),
                0,
            )
            self.refresh_home()
            self.set_message(f"EDITED POST #{post['id']}")
        except ClientError as exc:
            self.set_message(str(exc), True)

    def admin_move_post(self) -> None:
        post = self._admin_selected_post()
        selected_topic = self._admin_selected_topic()
        if post is None or selected_topic is None:
            self.set_message("OPEN A TOPIC AND SELECT A POST FIRST", True)
            return
        source_topic_id, _title, _forum_id = selected_topic
        try:
            forums = self.client.call("admin_forums").get("forums", [])
        except ClientError as exc:
            self.set_message(str(exc), True)
            return
        targets: list[tuple[dict[str, Any], dict[str, Any]]] = [
            (forum, topic)
            for forum in forums
            for topic in forum.get("topic_list", [])
            if int(topic["id"]) != source_topic_id
        ]
        if not targets:
            self.set_message("CREATE ANOTHER TOPIC BEFORE MOVING THIS POST", True)
            return
        choice = self.choose_from(
            f"MOVE POST #{post['id']}",
            [
                f"{forum['name']} // #{topic['id']} {topic['title']}"
                for forum, topic in targets
            ],
        )
        if choice is None:
            return
        target_forum, target_topic = targets[choice]
        try:
            self.client.call(
                "admin_move_post",
                post_id=post["id"],
                target_topic_id=target_topic["id"],
            )
            self.admin_return = None
            self.open_topic(int(target_topic["id"]))
            self.selected = next(
                (
                    index
                    for index, item in enumerate(self.data.get("posts", []))
                    if int(item["id"]) == int(post["id"])
                ),
                0,
            )
            self.refresh_home()
            self.set_message(
                f"MOVED POST #{post['id']} TO "
                f"{target_forum['name']} / {target_topic['title']}"
            )
        except ClientError as exc:
            self.set_message(str(exc), True)

    def admin_delete_topic(self) -> None:
        selected = self._admin_selected_topic()
        if selected is None:
            self.set_message("OPEN OR SELECT A TOPIC BEFORE USING ADMIN", True)
            return
        topic_id, title, forum_id = selected
        confirmation = self.prompt_line(
            "DELETE TOPIC",
            f"TYPE DELETE TO REMOVE #{topic_id}:",
            16,
        )
        if confirmation != "DELETE":
            self.set_message("TOPIC DELETION CANCELLED", True)
            return
        try:
            result = self.client.call("admin_delete_topic", topic_id=topic_id)
            self.data = self.client.call("forum", forum_id=forum_id)
            self.view = "forum"
            self.selected = 0
            self.admin_return = None
            self.refresh_home()
            self.set_message(f"DELETED TOPIC #{topic_id}: {clipped(title, 40)}")
            if result.get("orphaned_files"):
                self.set_message(
                    f"TOPIC DELETED; {result['orphaned_files']} FILES NEED MANUAL CLEANUP",
                    True,
                )
        except ClientError as exc:
            self.set_message(str(exc), True)

    def admin_delete_post(self) -> None:
        if not self.admin_return or self.admin_return[0] != "topic":
            self.set_message("OPEN A TOPIC AND SELECT A POST FIRST", True)
            return
        _view, context_data, context_selected = self.admin_return
        posts = context_data.get("posts", [])
        if not posts or context_selected >= len(posts):
            self.set_message("NO POST SELECTED", True)
            return
        post = posts[context_selected]
        topic_id = int(context_data["topic"]["id"])
        confirmation = self.prompt_line(
            "DELETE POST",
            f"TYPE {post['id']} TO CONFIRM:",
            16,
        )
        if confirmation != str(post["id"]):
            self.set_message("POST DELETION CANCELLED", True)
            return
        try:
            result = self.client.call("admin_delete_post", post_id=post["id"])
            self.data = self.client.call("topic", topic_id=topic_id)
            self.view = "topic"
            self.selected = min(context_selected, max(0, len(self.data["posts"]) - 1))
            self.admin_return = None
            self.refresh_home()
            self.set_message(f"DELETED POST #{post['id']} BY @{post['author']}")
            if result.get("orphaned_files"):
                self.set_message(
                    f"POST DELETED; {result['orphaned_files']} FILES NEED MANUAL CLEANUP",
                    True,
                )
        except ClientError as exc:
            self.set_message(str(exc), True)

    def _run_admin_command(self, arguments: list[str]) -> str:
        command = ["/usr/bin/sudo", "-n", "/usr/local/sbin/bb-admin", *arguments]
        try:
            completed = subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ClientError(f"OS account operation failed: {exc}") from exc
        output = (completed.stdout or completed.stderr).strip()
        if completed.returncode != 0:
            raise ClientError(output or "OS account operation failed")
        return output

    def admin_add_user(self) -> None:
        username = self.prompt_line("CREATE USER", "OS USERNAME:", 32)
        if not username:
            return
        username = username.lower()
        if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", username):
            self.set_message("INVALID OS USERNAME", True)
            return
        public_key = self.paste_box(
            "CREATE USER // SSH KEY",
            "Paste the complete public SSH key below:",
        )
        if public_key is None:
            return
        if not valid_public_key(public_key):
            self.set_message("INVALID OPENSSH PUBLIC KEY", True)
            return
        shell_choice = self.choose_from(
            "ACCOUNT SHELL",
            [
                "[R]estricted: BBS and SFTP only",
                "[S]tandard Linux shell",
                "[C]ancel",
            ],
        )
        if shell_choice is None or shell_choice == 2:
            return
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                prefix="cataclysmbbs-key-",
                delete=False,
            ) as stream:
                stream.write(public_key + "\n")
                temp_path = Path(stream.name)
            os.chmod(temp_path, 0o600)
            arguments = ["user-add", username, "--key", str(temp_path)]
            if shell_choice == 0:
                arguments.append("--restricted")
            self._run_admin_command(arguments)
            self.client.call("admin_notify_update")
            self.open_admin_users()
            self.refresh_home()
            self.set_message(f"CREATED USER @{username}")
        except (ClientError, OSError) as exc:
            self.set_message(str(exc), True)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    def admin_edit_user(self) -> None:
        users = self.data.get("users", [])
        if not users:
            return
        user = users[self.selected]
        display_name = self.prompt_line(
            "MODIFY USER",
            f"DISPLAY NAME FOR @{user['username']}:",
            48,
            initial=user["display_name"],
        )
        if not display_name:
            return
        role_choice = self.choose_from(
            "USER ROLE",
            ["[M]ember", "[D]iscussion moderator", "[A]dministrator"],
        )
        if role_choice is None:
            return
        roles = ("member", "moderator", "admin")
        state_choice = self.choose_from(
            "ACCOUNT STATE",
            ["[A]ctive", "[S]uspended"],
        )
        if state_choice is None:
            return
        try:
            self.client.call(
                "admin_update_user",
                target_username=user["username"],
                display_name=display_name,
                role=roles[role_choice],
                active=state_choice == 0,
            )
            selected = self.selected
            self.open_admin_users()
            self.selected = min(selected, self.max_selection())
            self.refresh_home()
            self.set_message(f"UPDATED USER @{user['username']}")
        except ClientError as exc:
            self.set_message(str(exc), True)

    def admin_delete_user(self) -> None:
        users = self.data.get("users", [])
        if not users:
            return
        user = users[self.selected]
        confirmation = self.prompt_line(
            "DELETE USER",
            f"TYPE {user['username']} TO CONFIRM:",
            32,
        )
        if confirmation != user["username"]:
            self.set_message("USER DELETION CANCELLED", True)
            return
        scope = self.choose_from(
            "DELETE USER",
            [
                "[B]BS account and access only",
                "[O]S account plus BBS account",
                "[C]ancel",
            ],
        )
        if scope is None or scope == 2:
            return
        try:
            self.client.call(
                "admin_delete_user",
                target_username=user["username"],
            )
            os_warning = ""
            if scope == 1:
                try:
                    self._run_admin_command(
                        ["os-user-delete", user["username"]]
                    )
                except ClientError as exc:
                    os_warning = str(exc)
            self.open_admin_users()
            self.refresh_home()
            if os_warning:
                self.set_message(
                    f"BBS USER BLOCKED; OS DELETE FAILED: {os_warning}",
                    True,
                )
            else:
                self.set_message(
                    f"DELETED USER @{user['username']}; PUBLIC POSTS PRESERVED"
                )
        except ClientError as exc:
            self.set_message(str(exc), True)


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
