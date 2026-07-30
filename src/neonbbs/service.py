from __future__ import annotations

import argparse
import grp
import json
import logging
import os
import pwd
import secrets
import socket
import socketserver
import struct
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__
from .core import BBSCore, BBSException


MAX_REQUEST_BYTES = 1024 * 1024
LOG = logging.getLogger("cataclysmbbs")
SAFE_CONTEXT_KEYS = {
    "forum_id",
    "topic_id",
    "post_id",
    "parent_id",
    "attachment_id",
    "message_id",
    "recipient",
    "target_username",
    "target_forum_id",
    "target_topic_id",
    "direction",
    "banner_name",
    "role",
    "active",
    "box",
    "theme",
    "image_mode",
    "channel",
    "kind",
    "history_length",
    "timestamps",
    "show_members",
    "mention_bell",
    "audit_action",
    "filename",
    "size",
    "mime_type",
    "offset",
    "length",
}


def audit(
    *,
    request_id: str,
    username: str,
    operation: str,
    outcome: str,
    duration_ms: int,
    args: Any,
    error: str | None = None,
    exception: bool = False,
) -> None:
    context = {}
    if isinstance(args, dict):
        context = {
            key: str(value)[:180]
            for key, value in args.items()
            if key in SAFE_CONTEXT_KEYS
        }
    event = {
        "event": "bbs_request",
        "request_id": request_id,
        "user": username,
        "operation": operation,
        "outcome": outcome,
        "duration_ms": duration_ms,
        "context": context,
    }
    if error:
        event["error"] = error[:500]
    level = logging.INFO if outcome == "ok" else logging.WARNING
    LOG.log(level, json.dumps(event, separators=(",", ":"), ensure_ascii=True), exc_info=exception)


class NeonServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, path: str, handler: type[socketserver.StreamRequestHandler], core: BBSCore):
        self.core = core
        super().__init__(path, handler)


class RequestHandler(socketserver.StreamRequestHandler):
    server: NeonServer

    def peer_username(self) -> str:
        credentials = self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", credentials)
        return pwd.getpwuid(uid).pw_name

    def handle(self) -> None:
        self.request.settimeout(120)
        try:
            username = self.peer_username()
        except (KeyError, OSError):
            return
        while True:
            try:
                raw = self.rfile.readline(MAX_REQUEST_BYTES + 1)
            except (TimeoutError, OSError):
                return
            if not raw:
                return
            if len(raw) > MAX_REQUEST_BYTES or not raw.endswith(b"\n"):
                self.reply(False, error="request too large")
                return
            request_id = secrets.token_hex(6)
            started = time.monotonic()
            op = "<invalid>"
            args: Any = {}
            try:
                request = json.loads(raw)
                if not isinstance(request, dict):
                    raise BBSException("request must be an object")
                op = request.get("op")
                if not isinstance(op, str):
                    raise BBSException("missing operation")
                args = request.get("args")
                data = self.server.core.handle(username, op, args)
                self.reply(True, data=data)
                # Chunk requests are intentionally debug-only to avoid flooding
                # the journal during large media transfers. Begin/finish events
                # retain the user, file, post, duration, and result.
                if op not in {"upload_chunk", "download_chunk"} and (
                    op != "irc_state"
                    or (
                        isinstance(args, dict)
                        and args.get("audit_action") in {"enter", "list", "refresh"}
                    )
                ):
                    audit(
                        request_id=request_id,
                        username=username,
                        operation=op,
                        outcome="ok",
                        duration_ms=int((time.monotonic() - started) * 1000),
                        args=args,
                    )
            except (BBSException, json.JSONDecodeError) as exc:
                self.reply(False, error=str(exc))
                audit(
                    request_id=request_id,
                    username=username,
                    operation=op,
                    outcome="rejected",
                    duration_ms=int((time.monotonic() - started) * 1000),
                    args=args,
                    error=str(exc),
                )
            except Exception as exc:
                self.reply(False, error="internal service error")
                audit(
                    request_id=request_id,
                    username=username,
                    operation=op,
                    outcome="error",
                    duration_ms=int((time.monotonic() - started) * 1000),
                    args=args,
                    error=f"{type(exc).__name__}: {exc}",
                    exception=True,
                )

    def reply(self, ok: bool, *, data: Any = None, error: str | None = None) -> None:
        payload = {"ok": ok}
        if ok:
            payload["data"] = data
        else:
            payload["error"] = error or "request failed"
        self.wfile.write(json.dumps(payload, separators=(",", ":")).encode() + b"\n")
        self.wfile.flush()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="CataclysmBBS local service")
    parser.add_argument("--socket", default="/run/neonbbs/neonbbs.sock")
    parser.add_argument("--database", default="/var/lib/neonbbs/neonbbs.db")
    parser.add_argument("--storage", default="/var/lib/neonbbs")
    parser.add_argument("--socket-group", default="neonbbs")
    parser.add_argument("--max-upload-mb", type=int, default=250)
    parser.add_argument("--log-level", choices=("DEBUG", "INFO", "WARNING"), default="INFO")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    socket_path = Path(args.socket)
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    socket_path.unlink(missing_ok=True)
    os.umask(0o077)
    core = BBSCore(args.database, args.storage, args.max_upload_mb)
    server = NeonServer(str(socket_path), RequestHandler, core)
    LOG.info(
        json.dumps(
            {
                "event": "service_start",
                "version": __version__,
                "socket": str(socket_path),
                "database": str(args.database),
                "max_upload_mb": args.max_upload_mb,
            },
            separators=(",", ":"),
        )
    )
    try:
        group_id = grp.getgrnam(args.socket_group).gr_gid
        os.chown(socket_path, -1, group_id)
        os.chmod(socket_path, 0o660)
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        socket_path.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
