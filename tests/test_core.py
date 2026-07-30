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


if __name__ == "__main__":
    unittest.main()
