from __future__ import annotations

import base64
import os
import pwd
import tempfile
import unittest
from pathlib import Path

from neonbbs.core import BBSCore, BBSException, safe_filename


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

    def test_themes_are_per_user(self) -> None:
        self.core.handle(self.alice, "set_theme", {"theme": "synthwave"})
        self.assertEqual(self.core.handle(self.alice, "home")["profile"]["theme"], "synthwave")
        self.assertEqual(self.core.handle(self.bob, "home")["profile"]["theme"], "neon")
        with self.assertRaises(BBSException):
            self.core.handle(self.alice, "set_theme", {"theme": "invisible"})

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
        self.core.handle("charlie", "ping")
        with self.assertRaises(BBSException):
            self.core.handle("charlie", "message", {"message_id": sent["message_id"]})
        directory = self.core.handle(self.alice, "directory")
        self.assertEqual({user["username"] for user in directory["users"]}, {"alice", "bob", "charlie"})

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
