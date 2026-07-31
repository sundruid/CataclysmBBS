from __future__ import annotations

import base64
import os
import pwd
import tempfile
import unittest
from pathlib import Path

from neonbbs.core import BBSCore, BBSException, irc_channel_name, safe_filename


class CoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.core = BBSCore(self.root / "bbs.db", self.root / "state", max_upload_mb=2)
        self.alice = "alice"
        self.bob = "bob"
        self.core.handle(self.alice, "ping")
        self.core.handle(self.bob, "ping")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def create_topic(self) -> dict[str, int]:
        forum_id = self.core.handle(self.alice, "home")["forums"][0]["id"]
        return self.core.handle(
            self.alice,
            "new_topic",
            {"forum_id": forum_id, "title": "First signal", "body": "Hello from Alice."},
        )

    def make_admin(self, username: str = "alice") -> None:
        conn = self.core._conn()
        try:
            conn.execute(
                "UPDATE users SET role = 'admin', active = 1 WHERE username = ?",
                (username,),
            )
        finally:
            conn.close()

    def test_forums_topic_reply_and_unread(self) -> None:
        created = self.create_topic()
        self.core.handle(
            self.bob,
            "reply",
            {"topic_id": created["topic_id"], "body": "Reply from Bob.", "parent_id": created["post_id"]},
        )
        topic = self.core.handle(self.alice, "topic", {"topic_id": created["topic_id"]})
        self.assertEqual([post["author"] for post in topic["posts"]], ["alice", "bob"])
        home = self.core.handle(self.alice, "home")
        self.assertEqual(home["stats"]["topics"], 1)
        self.assertEqual(home["stats"]["posts"], 2)
        self.assertEqual(
            home["recent"][0]["forum_id"],
            topic["topic"]["forum_id"],
        )

    def test_themes_are_per_user(self) -> None:
        self.core.handle(self.alice, "set_theme", {"theme": "synthwave"})
        self.assertEqual(self.core.handle(self.alice, "home")["profile"]["theme"], "synthwave")
        self.assertEqual(self.core.handle(self.bob, "home")["profile"]["theme"], "neon")
        with self.assertRaises(BBSException):
            self.core.handle(self.alice, "set_theme", {"theme": "invisible"})

    def test_admin_can_rename_board_but_cataclysm_branding_is_ui_owned(self) -> None:
        self.assertEqual(
            self.core.handle(self.alice, "home")["board"]["banner_name"],
            "CataclysmBBS",
        )
        with self.assertRaisesRegex(BBSException, "administrator"):
            self.core.handle(
                self.bob,
                "admin_set_banner",
                {"banner_name": "Radio Ranch"},
            )
        self.make_admin()
        result = self.core.handle(
            self.alice,
            "admin_set_banner",
            {"banner_name": "Radio Ranch"},
        )
        self.assertEqual(result["banner_name"], "Radio Ranch")
        self.assertEqual(
            self.core.handle(self.bob, "home")["board"]["banner_name"],
            "Radio Ranch",
        )
        with self.assertRaisesRegex(BBSException, "banner name"):
            self.core.handle(
                self.alice,
                "admin_set_banner",
                {"banner_name": "Bad / Board"},
            )

    def test_image_display_mode_is_per_user_and_validated(self) -> None:
        self.assertEqual(self.core.handle(self.alice, "home")["profile"]["image_mode"], "text")
        self.core.handle(self.alice, "set_image_mode", {"image_mode": "iterm2"})
        self.assertEqual(
            self.core.handle(self.alice, "home")["profile"]["image_mode"],
            "iterm2",
        )
        self.assertEqual(self.core.handle(self.bob, "home")["profile"]["image_mode"], "text")
        with self.assertRaises(BBSException):
            self.core.handle(self.alice, "set_image_mode", {"image_mode": "auto"})

    def test_private_messages_and_directory(self) -> None:
        sent = self.core.handle(
            self.alice,
            "send_message",
            {"recipient": "bob", "subject": "Secret signal", "body": "Meet in the Tech Lab."},
        )
        inbox = self.core.handle(self.bob, "messages", {"box": "inbox"})
        self.assertEqual(inbox["unread"], 1)
        self.assertEqual(inbox["messages"][0]["sender"], "alice")
        message = self.core.handle(self.bob, "message", {"message_id": sent["message_id"]})
        self.assertEqual(message["body"], "Meet in the Tech Lab.")
        self.assertEqual(self.core.handle(self.bob, "messages", {"box": "inbox"})["unread"], 0)
        deleted = self.core.handle(
            self.bob,
            "delete_message",
            {"message_id": sent["message_id"], "box": "inbox"},
        )
        self.assertEqual(deleted["box"], "inbox")
        self.assertEqual(
            self.core.handle(self.bob, "messages", {"box": "inbox"})["messages"],
            [],
        )
        self.assertEqual(
            self.core.handle(self.alice, "messages", {"box": "sent"})[
                "messages"
            ][0]["id"],
            sent["message_id"],
        )
        with self.assertRaisesRegex(BBSException, "not found"):
            self.core.handle(
                self.bob,
                "message",
                {"message_id": sent["message_id"]},
            )
        self.core.handle(
            self.alice,
            "delete_message",
            {"message_id": sent["message_id"], "box": "sent"},
        )
        self.assertEqual(
            self.core.handle(self.alice, "messages", {"box": "sent"})[
                "messages"
            ],
            [],
        )
        self.core.handle("charlie", "ping")
        with self.assertRaises(BBSException):
            self.core.handle("charlie", "message", {"message_id": sent["message_id"]})
        directory = self.core.handle(self.alice, "directory")
        self.assertEqual({user["username"] for user in directory["users"]}, {"alice", "bob", "charlie"})

    def test_irc_history_only_keeps_lines_seen_while_present(self) -> None:
        alice_state = self.core.handle(self.alice, "irc_state")
        bob_state = self.core.handle(self.bob, "irc_state")
        self.assertEqual(
            self.core.handle(self.alice, "home")["stats"]["irc_users"],
            2,
        )
        self.assertEqual(alice_state["settings"]["history_length"], 500)
        self.assertEqual(alice_state["channel"], "lobby")
        self.assertEqual(
            {item["name"] for item in bob_state["channels"]},
            {"lobby", "tech", "after-dark"},
        )

        first = self.core.handle(
            self.alice,
            "irc_send",
            {"body": "First line\nwrapped by sender", "kind": "message"},
        )
        bob_seen = self.core.handle(self.bob, "irc_state")
        self.assertEqual([item["id"] for item in bob_seen["messages"]], [first["id"]])
        self.assertEqual(bob_seen["messages"][0]["body"], "First line wrapped by sender")

        self.core.handle(self.bob, "irc_leave")
        self.assertEqual(
            self.core.handle(self.alice, "home")["stats"]["irc_users"],
            1,
        )
        self.core.handle(self.alice, "irc_state")
        missed = self.core.handle(
            self.alice,
            "irc_send",
            {"body": "Bob is not in IRC for this line", "kind": "message"},
        )
        bob_returned = self.core.handle(self.bob, "irc_state")
        returned_ids = [item["id"] for item in bob_returned["messages"]]
        self.assertIn(first["id"], returned_ids)
        self.assertNotIn(missed["id"], returned_ids)

    def test_irc_join_actions_and_per_user_settings(self) -> None:
        self.core.handle(self.alice, "irc_state")
        joined = self.core.handle(
            self.alice, "irc_join", {"channel": "#Radio_Lab"}
        )
        self.assertEqual(joined["channel"], "radio_lab")
        state = self.core.handle(self.alice, "irc_state")
        self.assertEqual(state["channel"], "radio_lab")
        action = self.core.handle(
            self.alice,
            "irc_send",
            {"body": "tunes the antenna", "kind": "action"},
        )
        self.assertEqual(action["kind"], "action")
        saved = self.core.handle(
            self.alice,
            "irc_settings",
            {
                "history_length": 250,
                "timestamps": False,
                "show_members": False,
                "mention_bell": True,
            },
        )
        self.assertEqual(
            saved,
            {
                "history_length": 250,
                "timestamps": False,
                "show_members": False,
                "mention_bell": True,
            },
        )
        self.assertEqual(
            self.core.handle(self.alice, "irc_state")["settings"], saved
        )
        with self.assertRaisesRegex(BBSException, "25-500"):
            self.core.handle(
                self.alice,
                "irc_settings",
                {
                    "history_length": 501,
                    "timestamps": True,
                    "show_members": True,
                    "mention_bell": False,
                },
            )
        with self.assertRaises(BBSException):
            irc_channel_name("#bad channel")

    def test_irc_seen_history_is_capped_at_500_lines(self) -> None:
        self.core.handle(self.alice, "irc_state")
        first_id = None
        for index in range(505):
            if index and index % 10 == 0:
                self.core.handle(self.alice, "irc_state")
            if index and index % 50 == 0:
                self.core.rates = type(self.core.rates)()
            sent = self.core.handle(
                self.alice,
                "irc_send",
                {"body": f"history line {index:03}", "kind": "message"},
            )
            if first_id is None:
                first_id = sent["id"]
        history = self.core.handle(self.alice, "irc_state")["messages"]
        self.assertEqual(len(history), 500)
        self.assertNotEqual(history[0]["id"], first_id)
        self.assertEqual(history[0]["body"], "history line 005")
        self.assertEqual(history[-1]["body"], "history line 504")

    def test_attachment_upload_and_download_chunks(self) -> None:
        created = self.create_topic()
        content = b"\x89PNG\r\n\x1a\n" + os.urandom(20_000)
        begin = self.core.handle(
            self.alice,
            "upload_begin",
            {
                "post_id": created["post_id"],
                "filename": "../../signal image.png",
                "size": len(content),
                "mime_type": "image/png",
            },
        )
        offset = 0
        for chunk in (content[:1234], content[1234:]):
            self.core.handle(
                self.alice,
                "upload_chunk",
                {
                    "token": begin["token"],
                    "offset": offset,
                    "data": base64.b64encode(chunk).decode(),
                },
            )
            offset += len(chunk)
        result = self.core.handle(self.alice, "upload_finish", {"token": begin["token"]})
        self.assertEqual(result["filename"], "signal image.png")
        self.assertEqual(result["media_kind"], "image")
        listing = self.core.handle(self.bob, "attachments")
        self.assertEqual(listing["attachments"][0]["id"], result["attachment_id"])
        self.assertEqual(listing["attachments"][0]["topic_title"], "First signal")
        download = self.core.handle(
            self.bob,
            "download_chunk",
            {"attachment_id": result["attachment_id"], "offset": 0, "length": len(content)},
        )
        self.assertEqual(base64.b64decode(download["data"]), content)
        self.assertTrue(download["done"])

    def test_cannot_attach_to_another_members_post(self) -> None:
        created = self.create_topic()
        with self.assertRaisesRegex(BBSException, "only to your own post"):
            self.core.handle(
                self.bob,
                "upload_begin",
                {
                    "post_id": created["post_id"],
                    "filename": "bad.bin",
                    "size": 3,
                    "mime_type": "application/octet-stream",
                },
            )

    def test_filename_is_confined(self) -> None:
        self.assertEqual(safe_filename("../../etc/passwd"), "passwd")
        self.assertEqual(safe_filename("a\x00b?.mp4"), "ab_.mp4")

    def test_admin_can_update_and_suspend_user_but_not_self(self) -> None:
        self.make_admin()
        result = self.core.handle(
            self.alice,
            "admin_update_user",
            {
                "target_username": self.bob,
                "display_name": "Bob Operator",
                "role": "moderator",
                "active": False,
            },
        )
        self.assertEqual(result["role"], "moderator")
        self.assertEqual(result["active"], 0)
        with self.assertRaisesRegex(BBSException, "suspended"):
            self.core.handle(self.bob, "ping")
        self.core.handle(
            self.alice,
            "admin_update_user",
            {
                "target_username": self.bob,
                "display_name": "Bob Operator",
                "role": "member",
                "active": True,
            },
        )
        self.assertEqual(self.core.handle(self.bob, "ping")["role"], "member")
        with self.assertRaisesRegex(BBSException, "cannot demote"):
            self.core.handle(
                self.alice,
                "admin_update_user",
                {
                    "target_username": self.alice,
                    "display_name": "Alice",
                    "role": "member",
                    "active": True,
                },
            )

    def test_admin_delete_post_and_topic_with_opening_post_guard(self) -> None:
        self.make_admin()
        created = self.create_topic()
        reply = self.core.handle(
            self.bob,
            "reply",
            {"topic_id": created["topic_id"], "body": "Removable reply."},
        )
        with self.assertRaisesRegex(BBSException, "opening post"):
            self.core.handle(
                self.alice,
                "admin_delete_post",
                {"post_id": created["post_id"]},
            )
        self.core.handle(
            self.alice,
            "admin_delete_post",
            {"post_id": reply["post_id"]},
        )
        topic = self.core.handle(
            self.alice, "topic", {"topic_id": created["topic_id"]}
        )
        self.assertEqual(len(topic["posts"]), 1)
        self.core.handle(
            self.alice,
            "admin_delete_topic",
            {"topic_id": created["topic_id"]},
        )
        with self.assertRaisesRegex(BBSException, "topic not found"):
            self.core.handle(
                self.alice, "topic", {"topic_id": created["topic_id"]}
            )
        with self.assertRaisesRegex(BBSException, "administrator"):
            self.core.handle(
                self.bob,
                "admin_delete_topic",
                {"topic_id": 999},
            )

    def test_admin_manages_forums_topics_and_posts(self) -> None:
        self.make_admin()
        initial = self.core.handle(self.alice, "admin_forums")["forums"]
        self.assertEqual(len(initial), 5)
        with self.assertRaisesRegex(BBSException, "administrator"):
            self.core.handle(self.bob, "admin_forums")
        with self.assertRaisesRegex(BBSException, "administrator"):
            self.core.handle(self.bob, "admin_notify_update")
        self.assertEqual(
            self.core.handle(self.alice, "admin_notify_update"),
            {"notified": True},
        )

        created_forum = self.core.handle(
            self.alice,
            "admin_create_forum",
            {
                "name": "Radio Room",
                "description": "Live RF projects and operating notes.",
                "icon": "⌁",
            },
        )
        forum_id = created_forum["forum_id"]
        self.core.handle(
            self.alice,
            "admin_rename_forum",
            {"forum_id": forum_id, "name": "Radio Shack"},
        )
        edited = self.core.handle(
            self.alice,
            "admin_edit_forum",
            {
                "forum_id": forum_id,
                "name": "Radio Wasteland",
                "description": "Convoy chatter and solar-powered signals.",
            },
        )
        self.assertEqual(edited["name"], "Radio Wasteland")
        self.assertEqual(
            edited["description"],
            "Convoy chatter and solar-powered signals.",
        )
        self.core.handle(
            self.alice,
            "admin_move_forum",
            {"forum_id": forum_id, "direction": "up"},
        )
        forums = self.core.handle(self.alice, "admin_forums")["forums"]
        self.assertEqual(forums[-2]["name"], "Radio Wasteland")
        self.assertEqual(
            forums[-2]["description"],
            "Convoy chatter and solar-powered signals.",
        )

        source_topic = self.create_topic()
        self.core.handle(
            self.alice,
            "admin_rename_topic",
            {"topic_id": source_topic["topic_id"], "title": "Renamed signal"},
        )
        self.core.handle(
            self.alice,
            "admin_move_topic",
            {
                "topic_id": source_topic["topic_id"],
                "target_forum_id": forum_id,
            },
        )
        moved_topic = self.core.handle(
            self.alice, "topic", {"topic_id": source_topic["topic_id"]}
        )
        self.assertEqual(moved_topic["topic"]["title"], "Renamed signal")
        self.assertEqual(moved_topic["topic"]["forum_id"], forum_id)

        reply = self.core.handle(
            self.bob,
            "reply",
            {"topic_id": source_topic["topic_id"], "body": "Original post text."},
        )
        self.core.handle(
            self.alice,
            "admin_edit_post",
            {"post_id": reply["post_id"], "body": "Edited by the administrator."},
        )
        second_topic = self.core.handle(
            self.alice,
            "new_topic",
            {
                "forum_id": forum_id,
                "title": "Destination topic",
                "body": "Opening destination post.",
            },
        )
        self.core.handle(
            self.alice,
            "admin_move_post",
            {
                "post_id": reply["post_id"],
                "target_topic_id": second_topic["topic_id"],
            },
        )
        destination = self.core.handle(
            self.alice, "topic", {"topic_id": second_topic["topic_id"]}
        )
        self.assertTrue(destination["posts"][0]["is_opening"])
        self.assertEqual(destination["posts"][-1]["body"], "Edited by the administrator.")
        with self.assertRaisesRegex(BBSException, "opening post"):
            self.core.handle(
                self.alice,
                "admin_move_post",
                {
                    "post_id": source_topic["post_id"],
                    "target_topic_id": second_topic["topic_id"],
                },
            )

        deleted = self.core.handle(
            self.alice,
            "admin_delete_forum",
            {"forum_id": forum_id},
        )
        self.assertEqual(deleted["name"], "Radio Wasteland")
        self.assertEqual(deleted["topics"], 2)
        with self.assertRaisesRegex(BBSException, "topic not found"):
            self.core.handle(
                self.alice, "topic", {"topic_id": second_topic["topic_id"]}
            )

    def test_admin_cannot_delete_final_forum(self) -> None:
        self.make_admin()
        conn = self.core._conn()
        try:
            keep_id = conn.execute(
                "SELECT id FROM forums ORDER BY sort_order LIMIT 1"
            ).fetchone()["id"]
            conn.execute("DELETE FROM forums WHERE id != ?", (keep_id,))
        finally:
            conn.close()
        with self.assertRaisesRegex(BBSException, "final forum"):
            self.core.handle(
                self.alice,
                "admin_delete_forum",
                {"forum_id": keep_id},
            )

    def test_admin_delete_user_blocks_login_and_preserves_public_content(self) -> None:
        self.make_admin()
        created = self.create_topic()
        self.core.handle(
            self.bob,
            "reply",
            {"topic_id": created["topic_id"], "body": "Keep this public reply."},
        )
        self.core.handle(
            self.alice,
            "send_message",
            {"recipient": self.bob, "subject": "Private", "body": "Remove this."},
        )
        deleted = self.core.handle(
            self.alice,
            "admin_delete_user",
            {"target_username": self.bob},
        )
        self.assertEqual(deleted["preserved"]["posts"], 1)
        topic = self.core.handle(
            self.alice, "topic", {"topic_id": created["topic_id"]}
        )
        self.assertEqual(topic["posts"][1]["author"], "deleted_user")
        self.assertEqual(
            self.core.handle(self.alice, "messages", {"box": "sent"})["messages"],
            [],
        )
        with self.assertRaisesRegex(BBSException, "deleted or blocked"):
            self.core.handle(self.bob, "ping")
        directory = self.core.handle(self.alice, "directory")
        self.assertNotIn(
            "deleted_user", {user["username"] for user in directory["users"]}
        )


if __name__ == "__main__":
    unittest.main()
