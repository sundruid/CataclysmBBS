from __future__ import annotations

import pwd
import tempfile
import threading
import unittest
from pathlib import Path

from neonbbs.client import BBSClient
from neonbbs.core import BBSCore
from neonbbs.service import NeonServer, RequestHandler
from neonbbs.ui import build_home_snapshot


class ServiceTests(unittest.TestCase):
    def setUp(self) -> None:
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
        snapshot = build_home_snapshot(self.client.call("home"), 100, 30)
        self.assertIn("CataclysmBBS", snapshot)
        self.assertIn("[P]rivate", snapshot)
        self.assertIn("General Transmission", snapshot)


if __name__ == "__main__":
    unittest.main()
