from __future__ import annotations

import io
import os
import pwd
import queue
import select
import socket
import sqlite3
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from neonbbs.client import BBSClient, ClientError
from neonbbs.core import BBSCore
from neonbbs.service import EventBroker, NeonServer, RequestHandler
from neonbbs.ui import (
    App,
    build_home_snapshot,
    clock_box_lines,
    extract_terminal_upload_archive,
    forum_count_columns,
    home_list_windows,
    modal_window,
    normalize_public_key,
    render_board_banner,
    theme_color,
    terminal_upload_mode,
    valid_public_key,
    wrap_irc_line,
)


class ServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        if not hasattr(socket, "SO_PEERCRED"):
            self.skipTest("SO_PEERCRED integration requires Linux")
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.socket = self.root / "bbs.sock"
        self.core = BBSCore(self.root / "bbs.db", self.root / "state", max_upload_mb=2)
        try:
            self.server = NeonServer(str(self.socket), RequestHandler, self.core)
        except PermissionError:
            self.temp.cleanup()
            self.skipTest("execution sandbox does not permit Unix-domain socket bind")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.client = BBSClient(str(self.socket))

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temp.cleanup()

    def test_peer_authenticated_protocol_and_banner(self) -> None:
        expected_user = pwd.getpwuid(0 if False else __import__("os").getuid()).pw_name
        ping = self.client.call("ping")
        self.assertEqual(ping["service"], "cataclysmbbs")
        self.assertEqual(ping["username"], expected_user)
        home = self.client.call("home")
        snapshot = build_home_snapshot(home, 100, 30)
        self.assertIn("CataclysmBBS", snapshot)
        self.assertIn("[M]ail", snapshot)
        self.assertIn("[O]verview", snapshot)
        self.assertIn("[I]RC", snapshot)
        self.assertIn("ALL READ", snapshot)
        self.assertNotIn("[A]dmin", snapshot)
        self.assertIn("General Transmission", snapshot)
        home["profile"]["role"] = "admin"
        admin_snapshot = build_home_snapshot(home, 100, 30)
        self.assertIn("[A]dmin", admin_snapshot)
        self.assertNotIn("[O]perator", admin_snapshot)

    def test_event_stream_pushes_resource_scoped_updates(self) -> None:
        ready = threading.Event()
        updated = threading.Event()
        events: list[dict[str, object]] = []
        errors: list[Exception] = []

        def callback(event: dict[str, object]) -> None:
            events.append(event)
            if event.get("event") == "ready":
                ready.set()
            if event.get("event") == "update":
                updated.set()

        def listen() -> None:
            try:
                self.client.stream_events(callback)
            except Exception as exc:  # pragma: no cover - diagnostic capture
                errors.append(exc)

        listener = threading.Thread(target=listen, daemon=True)
        listener.start()
        self.assertTrue(ready.wait(2), "event stream did not become ready")
        forum_id = self.client.call("home")["forums"][0]["id"]
        self.client.call(
            "new_topic",
            forum_id=forum_id,
            title="Event-driven signal",
            body="No polling required.",
        )
        self.assertTrue(updated.wait(2), "update event was not pushed")
        update = next(
            event for event in events if event.get("event") == "update"
        )
        self.assertIn("home", update["resources"])
        self.assertIn("forum", update["resources"])
        self.client.close_event_stream()
        listener.join(timeout=2)
        self.assertFalse(errors)

class UtilityTests(unittest.TestCase):
    def test_event_stream_ignores_database_shutdown_cleanup_race(
        self,
    ) -> None:
        class Events:
            version = 4

            @staticmethod
            def wait(_version: int, _timeout: float) -> dict[str, object]:
                return {"event": "shutdown", "version": 4}

            @staticmethod
            def publish(_resources: set[str]) -> None:
                raise AssertionError("shutdown cleanup must not publish")

        class Core:
            @staticmethod
            def handle(
                _username: str,
                _operation: str,
                _args: dict[str, object],
            ) -> dict[str, object]:
                raise sqlite3.OperationalError("database is closing")

        handler = RequestHandler.__new__(RequestHandler)
        handler.server = type(
            "Server",
            (),
            {"events": Events(), "core": Core()},
        )()
        payloads: list[dict[str, object]] = []
        handler.reply = lambda _ok, data=None, error=None: payloads.append(
            data
        )
        handler.write_payload = lambda payload: payloads.append(payload)

        handler.stream_events("ken")

        self.assertEqual(payloads[-1]["event"], "shutdown")

    def test_event_broker_coalesces_low_bandwidth_notices(self) -> None:
        broker = EventBroker()
        broker.publish({"home", "forum"})
        broker.publish({"home", "irc"})
        event = broker.wait(0, 0)
        self.assertIsNotNone(event)
        self.assertEqual(event["version"], 2)
        self.assertEqual(
            set(event["resources"]),
            {"home", "forum", "irc"},
        )
        broker.close()
        self.assertEqual(broker.wait(2, 0)["event"], "shutdown")

    def test_terminal_upload_mode_detection(self) -> None:
        self.assertEqual(
            terminal_upload_mode({"LC_TERMINAL": "iTerm2"}),
            "iterm2",
        )
        self.assertEqual(
            terminal_upload_mode({"TERM": "xterm-kitty"}),
            "kitty",
        )
        self.assertEqual(
            terminal_upload_mode({"KITTY_WINDOW_ID": "9"}),
            "kitty",
        )
        self.assertIsNone(terminal_upload_mode({"TERM": "xterm-256color"}))

    def test_terminal_upload_archive_is_flattened_and_sanitized(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            root = Path(raw_dir)
            archive_path = root / "selection.tgz"
            destination = root / "uploads"
            with tarfile.open(archive_path, "w:gz") as archive:
                for name, contents in (
                    ("selection/Photos/cat photo.jpg", b"cat"),
                    ("selection/Notes/hello?.txt", b"hello"),
                ):
                    member = tarfile.TarInfo(name)
                    member.size = len(contents)
                    archive.addfile(member, io.BytesIO(contents))

            extracted = extract_terminal_upload_archive(
                archive_path,
                destination,
            )
            self.assertEqual(
                [path.name for path in extracted],
                ["cat photo.jpg", "hello_.txt"],
            )
            self.assertEqual(extracted[0].read_bytes(), b"cat")
            self.assertEqual(extracted[1].read_bytes(), b"hello")

    def test_terminal_upload_archive_rejects_traversal_without_partial_files(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            root = Path(raw_dir)
            archive_path = root / "unsafe.tgz"
            destination = root / "uploads"
            with tarfile.open(archive_path, "w:gz") as archive:
                safe = tarfile.TarInfo("safe.txt")
                safe.size = 4
                archive.addfile(safe, io.BytesIO(b"safe"))
                unsafe = tarfile.TarInfo("../escape.txt")
                unsafe.size = 6
                archive.addfile(unsafe, io.BytesIO(b"escape"))

            with self.assertRaisesRegex(ClientError, "UNSAFE PATH"):
                extract_terminal_upload_archive(archive_path, destination)
            self.assertFalse((root / "escape.txt").exists())
            self.assertEqual(
                list(destination.glob("*")) if destination.exists() else [],
                [],
            )

    def test_forum_count_columns_have_fixed_alignment(self) -> None:
        rows = [
            forum_count_columns({"topics": 3, "posts": 3, "unread": 0}),
            forum_count_columns({"topics": 12, "posts": 104, "unread": 7}),
            forum_count_columns({"topics": 0, "posts": 0, "unread": 0}),
        ]
        self.assertEqual({len(row) for row in rows}, {33})
        for label in ("TOPICS", "POSTS"):
            self.assertEqual(len({row.index(label) for row in rows}), 1)
        self.assertEqual(rows[0].index("ALL READ"), rows[2].index("ALL READ"))
        self.assertEqual(rows[1].index("7 NEW"), rows[0].index("ALL READ") + 3)

        snapshot = build_home_snapshot(
            {
                "board": {"banner_name": "CataclysmBBS"},
                "profile": {"username": "ken", "role": "admin"},
                "stats": {"users": 2, "topics": 3, "posts": 3},
                "forums": [
                    {
                        "icon": "◆",
                        "name": "General Transmission",
                        "topics": 3,
                        "posts": 3,
                        "unread": 0,
                    }
                ],
                "recent": [],
            },
            100,
            30,
        )
        self.assertIn("ALL READ", snapshot)
        self.assertNotIn("ALL REA…", snapshot)

    def test_clock_box_and_home_scroll_windows_stay_aligned(self) -> None:
        clock = clock_box_lines(
            __import__("datetime").datetime(2026, 7, 30, 17, 33, 11)
        )
        self.assertEqual({len(line) for line in clock}, {26})
        self.assertTrue(all(line[0] in "╭│╰" for line in clock))
        self.assertTrue(all(line[-1] in "╮│╯" for line in clock))
        self.assertIn("2026-07-30  17:33:11", clock[1])

        forum_start, forum_count, recent_start, recent_count = (
            home_list_windows(5, 7, selected=8, available_rows=9)
        )
        self.assertLessEqual(forum_start, 4)
        self.assertLess(4, forum_start + forum_count)
        self.assertLessEqual(recent_start, 3)
        self.assertLess(3, recent_start + recent_count)
        self.assertLessEqual(forum_count + recent_count + 3, 9)

    def test_home_has_two_nonselectable_rows_before_latest_signals(
        self,
    ) -> None:
        snapshot = build_home_snapshot(
            {
                "board": {"banner_name": "CataclysmBBS"},
                "profile": {"username": "ken", "role": "admin"},
                "stats": {
                    "users": 2,
                    "topics": 3,
                    "posts": 4,
                    "irc_users": 2,
                },
                "forums": [
                    {
                        "icon": "◆",
                        "name": "General Transmission",
                        "topics": 2,
                        "posts": 3,
                        "unread": 0,
                    },
                    {
                        "icon": "⌁",
                        "name": "Tech Lab",
                        "topics": 1,
                        "posts": 1,
                        "unread": 0,
                    },
                ],
                "recent": [
                    {
                        "id": 77,
                        "title": "Fresh signal",
                        "author": "ken",
                        "forum_name": "Tech Lab",
                    }
                ],
            },
            110,
            35,
            selected=1,
        )
        lines = snapshot.splitlines()
        latest_index = next(
            index
            for index, line in enumerate(lines)
            if "LATEST SIGNALS" in line
        )
        tech_index = next(
            index
            for index, line in enumerate(lines)
            if "Tech Lab" in line and "TOPICS" in line
        )
        self.assertEqual(latest_index - tech_index, 3)
        for blank_line in lines[tech_index + 1 : tech_index + 3]:
            self.assertTrue(blank_line.startswith("│"))
            self.assertTrue(blank_line.endswith("│"))
            self.assertEqual(blank_line.strip(" │"), "")
        self.assertIn("2 IRC", snapshot)
        self.assertTrue(
            snapshot.splitlines()[-2].endswith("v1.6.1 │")
        )

        class Screen:
            @staticmethod
            def getmaxyx() -> tuple[int, int]:
                return 35, 110

        app = App.__new__(App)
        app.screen = Screen()
        app.view = "home"
        app.home = {
            "profile": {"role": "admin"},
            "forums": [{"id": 1}, {"id": 2}],
            "recent": [{"id": 77}],
        }
        app.data = app.home
        app.selected = 1
        app.message = ""
        app.message_error = False
        app.running = True
        App.handle_key(app, __import__("curses").KEY_DOWN)
        self.assertEqual(app.selected, 2)
        App.handle_key(app, __import__("curses").KEY_UP)
        self.assertEqual(app.selected, 1)

    def test_admin_banner_uses_i_and_b_goes_back(self) -> None:
        app = App.__new__(App)
        actions: list[str] = []
        app.admin_set_banner = lambda: actions.append("identity")
        app.return_from_admin = lambda: actions.append("back")
        App.handle_admin_key(app, "i")
        App.handle_admin_key(app, "b")
        self.assertEqual(actions, ["identity", "back"])

    def test_admin_status_is_a_live_page_with_back_navigation(self) -> None:
        app = App.__new__(App)
        app.home = {"stats": {"irc_users": 3}}
        app.refresh_home = lambda: None
        App.admin_board_status(app)
        self.assertEqual(app.view, "admin_status")
        App.handle_admin_status_key(app, "b")
        self.assertEqual(app.view, "admin")

    def test_forum_edit_submits_name_and_description_together(
        self,
    ) -> None:
        calls: list[tuple[str, dict[str, object]]] = []

        class Client:
            @staticmethod
            def call(operation: str, **args: object) -> dict[str, object]:
                calls.append((operation, args))
                return {
                    "name": args["name"],
                    "description": args["description"],
                }

        app = App.__new__(App)
        app.client = Client()
        app.data = {
            "forums": [
                {
                    "id": 7,
                    "name": "Old Name",
                    "description": "Old description",
                }
            ]
        }
        app.selected = 0
        app.forum_edit_dialog = lambda _forum: (
            "New Name",
            "New Overview description",
        )
        opened: list[int] = []
        app.open_admin_forums = lambda forum_id: opened.append(forum_id)
        app.refresh_home = lambda: None
        messages: list[str] = []
        app.set_message = lambda message, error=False: messages.append(message)

        App.admin_edit_forum(app)

        self.assertEqual(
            calls,
            [
                (
                    "admin_edit_forum",
                    {
                        "forum_id": 7,
                        "name": "New Name",
                        "description": "New Overview description",
                    },
                )
            ],
        )
        self.assertEqual(opened, [7])
        self.assertIn("UPDATED FORUM #7", messages[0])

    def test_forum_edit_dialog_shows_and_edits_both_fields(
        self,
    ) -> None:
        curses = __import__("curses")

        class Screen:
            @staticmethod
            def getmaxyx() -> tuple[int, int]:
                return 30, 110

        class Window:
            def __init__(self) -> None:
                self.rows = [[" "] * 100 for _ in range(16)]
                self.keys = iter(
                    ["\t", "\x15", *"Edited overview", "\x1b"]
                )

            def keypad(self, _enabled: bool) -> None:
                pass

            def erase(self) -> None:
                self.rows = [[" "] * 100 for _ in range(16)]

            def attron(self, _attr: int) -> None:
                pass

            def attroff(self, _attr: int) -> None:
                pass

            def box(self) -> None:
                pass

            def addnstr(
                self,
                y: int,
                x: int,
                value: str,
                length: int,
                _attr: int,
            ) -> None:
                for index, character in enumerate(value[:length]):
                    if 0 <= y < 16 and 0 <= x + index < 100:
                        self.rows[y][x + index] = character

            def move(self, _y: int, _x: int) -> None:
                pass

            def refresh(self) -> None:
                pass

            def get_wch(self) -> str:
                return next(self.keys)

        window = Window()
        app = App.__new__(App)
        app.screen = Screen()
        app._modal_depth = 0
        app.force_full_redraw = False
        app.choose_from = lambda _title, _choices: 0
        with (
            mock.patch("neonbbs.ui.curses.newwin", return_value=window),
            mock.patch("neonbbs.ui.curses.curs_set"),
            mock.patch(
                "neonbbs.ui.curses.color_pair", return_value=0
            ),
        ):
            result = App.forum_edit_dialog(
                app,
                {
                    "id": 7,
                    "name": "Wrench & Wire",
                    "description": "Old overview",
                },
            )

        rendered = "\n".join("".join(row) for row in window.rows)
        self.assertEqual(
            result, ("Wrench & Wire", "Edited overview")
        )
        self.assertIn("NAME", rendered)
        self.assertIn("OVERVIEW DESCRIPTION", rendered)
        self.assertIn("Edited overview", rendered)
        self.assertIn("[S]ave", rendered)
        self.assertIn("[B]ack", rendered)

    def test_server_event_pipe_wakes_blocked_ui_without_polling(
        self,
    ) -> None:
        app = App.__new__(App)
        app.server_events = queue.SimpleQueue()
        app.event_read_fd, app.event_write_fd = os.pipe()
        os.set_blocking(app.event_read_fd, False)
        os.set_blocking(app.event_write_fd, False)
        try:
            App.queue_server_event(
                app,
                {
                    "event": "update",
                    "version": 9,
                    "resources": ["home"],
                },
            )
            readable, _, _ = select.select(
                [app.event_read_fd], [], [], 0.5
            )
            self.assertEqual(readable, [app.event_read_fd])
            App.drain_event_wake(app)
            readable, _, _ = select.select(
                [app.event_read_fd], [], [], 0
            )
            self.assertEqual(readable, [])
            self.assertEqual(
                app.server_events.get_nowait()["version"], 9
            )
        finally:
            os.close(app.event_read_fd)
            os.close(app.event_write_fd)

    def test_blocked_main_loop_repaints_on_server_event_without_keypress(
        self,
    ) -> None:
        curses = __import__("curses")

        class Screen:
            def __init__(self) -> None:
                self.next_key: str | None = None

            def keypad(self, _enabled: bool) -> None:
                pass

            def nodelay(self, _enabled: bool) -> None:
                pass

            def get_wch(self) -> str:
                if self.next_key is None:
                    raise curses.error
                key, self.next_key = self.next_key, None
                return key

        screen = Screen()
        app = App.__new__(App)
        app.screen = screen
        app.running = True
        app.server_events = queue.SimpleQueue()
        app.event_read_fd, app.event_write_fd = os.pipe()
        os.set_blocking(app.event_read_fd, False)
        os.set_blocking(app.event_write_fd, False)
        app.irc_data = {}
        app.apply_theme = lambda: None
        app.refresh_home = lambda: None
        app.refresh_visible_resources = lambda resources: setattr(
            app, "refreshed_resources", resources
        )
        app.refreshed_resources = set()
        app.draw_count = 0

        def draw() -> None:
            app.draw_count += 1
            if app.refreshed_resources:
                screen.next_key = "q"

        app.draw = draw
        app.handle_key = lambda key: setattr(app, "running", key != "q")

        def start_event_stream() -> None:
            def publish() -> None:
                time.sleep(0.05)
                App.queue_server_event(
                    app,
                    {
                        "event": "update",
                        "version": 10,
                        "resources": ["home"],
                    },
                )

            app.event_thread = threading.Thread(target=publish)
            app.event_thread.start()

        app.start_event_stream = start_event_stream
        app.stop_event_stream = lambda: app.event_thread.join(timeout=1)
        input_read_fd, input_write_fd = os.pipe()

        class Input:
            @staticmethod
            def fileno() -> int:
                return input_read_fd

        started = time.monotonic()
        try:
            with (
                mock.patch("neonbbs.ui.sys.stdin", Input()),
                mock.patch("neonbbs.ui.curses.curs_set"),
                mock.patch("neonbbs.ui.curses.noecho"),
                mock.patch("neonbbs.ui.curses.cbreak"),
                mock.patch("neonbbs.ui.curses.use_default_colors"),
            ):
                App.start(app)
        finally:
            os.close(input_read_fd)
            os.close(input_write_fd)

        self.assertLess(time.monotonic() - started, 0.5)
        self.assertGreaterEqual(app.draw_count, 2)
        self.assertEqual(app.refreshed_resources, {"home"})

    def test_home_selection_continues_from_channels_into_recent_signals(
        self,
    ) -> None:
        class Client:
            def call(self, operation: str, **args: int) -> dict[str, object]:
                if operation != "topic" or args != {"topic_id": 77}:
                    raise AssertionError((operation, args))
                return {
                    "topic": {"id": 77, "forum_id": 2},
                    "posts": [],
                }

        app = App.__new__(App)
        app.client = Client()
        app.view = "home"
        app.data = {}
        app.selected = 2
        app.topic_return = None
        app.home = {
            "forums": [{"id": 1}, {"id": 2}],
            "recent": [{"id": 77, "forum_id": 2}],
        }
        self.assertEqual(App.max_selection(app), 2)
        App.open_selected(app)
        self.assertEqual(app.view, "topic")
        self.assertEqual(app.data["topic"]["id"], 77)

    def test_back_from_topic_refreshes_forum_and_reselects_topic(self) -> None:
        class Client:
            def call(self, operation: str, **args: int) -> dict[str, object]:
                if operation != "forum" or args != {"forum_id": 7}:
                    raise AssertionError((operation, args))
                return {
                    "forum": {"id": 7},
                    "topics": [
                        {"id": 99, "title": "Freshly saved"},
                        {"id": 12, "title": "Older"},
                    ],
                }

        app = App.__new__(App)
        app.client = Client()
        app.view = "topic"
        app.data = {"topic": {"id": 99, "forum_id": 7}}
        app.selected = 0
        app.topic_return = (
            "forum",
            {"forum": {"id": 7}, "topics": [{"id": 12, "title": "Stale"}]},
            0,
        )
        App.go_back(app)
        self.assertEqual(app.view, "forum")
        self.assertEqual(app.data["topics"][0]["title"], "Freshly saved")
        self.assertEqual(app.selected, 0)
        self.assertIsNone(app.topic_return)

    def test_custom_banner_uses_frame_branding_without_redundant_sublogo(
        self,
    ) -> None:
        banner = render_board_banner("Radio Ranch", 100)
        self.assertGreaterEqual(len(banner), 6)
        self.assertTrue(any("______" in line for line in banner))
        self.assertNotIn("CataclysmBBS", "\n".join(banner))
        self.assertNotIn("SECURE SSH NODE", "\n".join(banner))
        self.assertLessEqual(max(len(line) for line in banner), 100)
        narrow = render_board_banner("Radio Ranch", 28)
        self.assertIn("Radio Ranch", "\n".join(narrow))
        self.assertIn("CataclysmBBS", narrow[-1])
        self.assertNotIn("…", "\n".join(narrow))
        self.assertLessEqual(max(len(line) for line in narrow), 28)

    def test_default_and_long_banners_are_width_aware(self) -> None:
        default = render_board_banner("CataclysmBBS", 94)
        self.assertEqual(len(default), 8)
        self.assertEqual(max(len(line) for line in default), 68)
        self.assertTrue(default[0].startswith(" _____"))
        self.assertIn(r"\____/", "\n".join(default))
        self.assertNotIn("SECURE SSH NODE", "\n".join(default))
        self.assertLessEqual(max(len(line) for line in default), 94)

        long_name = "A_Very-Long.BBS-Node-24"
        long_banner = render_board_banner(long_name, 94)
        self.assertIn(long_name, "\n".join(long_banner))
        self.assertIn("CataclysmBBS", "\n".join(long_banner))
        self.assertNotIn("SECURE SSH NODE", "\n".join(long_banner))
        self.assertLessEqual(max(len(line) for line in long_banner), 94)

    def test_public_key_paste_normalization_and_validation(self) -> None:
        pasted = "ssh-ed25519   AAAAC3NzaC1lZDI1NTE5AAAAIGExampleKey==\n alice@laptop"
        normalized = normalize_public_key(pasted)
        self.assertEqual(
            normalized,
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGExampleKey== alice@laptop",
        )
        self.assertTrue(valid_public_key(normalized))
        self.assertFalse(valid_public_key("not-a-public-key"))

    def test_inline_image_protocol_writers(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            image = Path(raw_dir) / "tiny.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\npreview")

            kitty = io.BytesIO()
            App._write_kitty_png(kitty, image, 60, 20)
            self.assertIn(b"\x1b_Ga=T,f=100,c=60,r=20,m=0;", kitty.getvalue())
            self.assertTrue(kitty.getvalue().endswith(b"\x1b\\"))

            iterm = io.BytesIO()
            App._write_iterm2_image(iterm, image, 60, 20)
            self.assertIn(b"\x1b]1337;File=", iterm.getvalue())
            self.assertIn(b";inline=1;width=60;height=20;", iterm.getvalue())
            self.assertTrue(iterm.getvalue().endswith(b"\x07"))

    def test_nested_modals_schedule_one_full_redraw_at_outer_close(self) -> None:
        class ModalHarness:
            def __init__(self) -> None:
                self._modal_depth = 0
                self.force_full_redraw = False

            @modal_window
            def inner(self) -> None:
                self.assert_state(2, False)

            @modal_window
            def outer(self) -> None:
                self.assert_state(1, False)
                self.inner()
                self.assert_state(1, False)

            def assert_state(self, depth: int, redraw: bool) -> None:
                self.state = (self._modal_depth, self.force_full_redraw)
                if self.state != (depth, redraw):
                    raise AssertionError(self.state)

        harness = ModalHarness()
        harness.outer()
        self.assertEqual(harness._modal_depth, 0)
        self.assertTrue(harness.force_full_redraw)

    def test_red_theme_uses_no_white_and_has_subdued_256_color_roles(self) -> None:
        from neonbbs.ui import THEMES

        red = THEMES["red"]
        self.assertNotEqual(theme_color(red, "primary", 8), __import__("curses").COLOR_WHITE)
        self.assertNotEqual(theme_color(red, "accent", 8), __import__("curses").COLOR_WHITE)
        self.assertNotEqual(theme_color(red, "neutral", 8), __import__("curses").COLOR_WHITE)
        self.assertEqual(theme_color(red, "primary", 256), 167)
        self.assertEqual(theme_color(red, "accent", 256), 173)
        self.assertEqual(theme_color(red, "neutral", 256), 131)

    def test_irc_lines_wrap_with_readable_hanging_indent(self) -> None:
        lines = wrap_irc_line(
            {
                "author": "alice",
                "body": (
                    "This is a deliberately long IRC line that should wrap "
                    "cleanly without repeating the nickname."
                ),
                "kind": "message",
                "created_at": "2026-07-30 14:30:00",
            },
            42,
            True,
        )
        self.assertGreater(len(lines), 1)
        self.assertTrue(lines[0].startswith("[14:30] <alice> "))
        indent = " " * len("[14:30] <alice> ")
        self.assertTrue(all(line.startswith(indent) for line in lines[1:]))
        self.assertTrue(all(len(line) <= 42 for line in lines))


if __name__ == "__main__":
    unittest.main()
