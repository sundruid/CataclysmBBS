from __future__ import annotations

import argparse
from collections import deque
import grp
import json
import logging
import os
import pwd
import secrets
import socket
import socketserver
import sqlite3
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import __version__
from .core import BBSCore, BBSException


MAX_REQUEST_BYTES = 1024 * 1024
EVENT_KEEPALIVE_SECONDS = 15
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

UPDATE_RESOURCES: dict[str, set[str]] = {
    "new_topic": {
        "home", "forum", "search", "directory", "admin_forums"
    },
    "reply": {
        "home", "forum", "topic", "search", "directory", "admin_forums"
    },
    "send_message": {"home", "mail"},
    "delete_message": {"home", "mail"},
    "upload_finish": {"home", "topic", "files"},
    "admin_set_banner": {"home"},
    "admin_create_forum": {"home", "admin_forums"},
    "admin_edit_forum": {"home", "forum", "search", "admin_forums"},
    "admin_rename_forum": {"home", "forum", "search", "admin_forums"},
    "admin_move_forum": {"home", "admin_forums"},
    "admin_delete_forum": {
        "home", "forum", "topic", "search", "admin_forums"
    },
    "admin_rename_topic": {
        "home", "forum", "topic", "search", "admin_forums"
    },
    "admin_move_topic": {
        "home", "forum", "topic", "search", "admin_forums"
    },
    "admin_delete_topic": {
        "home", "forum", "topic", "search", "admin_forums"
    },
    "admin_edit_post": {
        "home", "forum", "topic", "search", "admin_forums"
    },
    "admin_move_post": {
        "home", "forum", "topic", "search", "admin_forums"
    },
    "admin_delete_post": {
        "home", "forum", "topic", "search", "admin_forums"
    },
    "admin_update_user": {"home", "directory", "admin_users", "irc"},
    "admin_notify_update": {
        "home", "directory", "admin_users", "irc"
    },
    "admin_delete_user": {"home", "directory", "admin_users", "mail", "irc"},
    "irc_join": {"irc"},
    "irc_send": {"irc"},
    "irc_settings": {"irc"},
}


class EventBroker:
    """Coalesce small resource-change notices for server-pushed TUI updates."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._version = 0
        self._changes: deque[tuple[int, frozenset[str]]] = deque(maxlen=256)
        self._closed = False

    @property
    def version(self) -> int:
        with self._condition:
            return self._version

    def publish(self, resources: set[str]) -> int:
        if not resources:
            return self.version
        with self._condition:
            if self._closed:
                return self._version
            self._version += 1
            self._changes.append(
                (self._version, frozenset(resources))
            )
            self._condition.notify_all()
            return self._version

    def wait(
        self, after: int, timeout: float
    ) -> dict[str, Any] | None:
        with self._condition:
            self._condition.wait_for(
                lambda: self._closed or self._version > after,
                timeout=timeout,
            )
            if self._closed:
                return {"event": "shutdown", "version": self._version}
            if self._version <= after:
                return None
            oldest = self._changes[0][0] if self._changes else self._version
            if after < oldest - 1:
                resources = {"all"}
            else:
                resources = {
                    resource
                    for version, changed in self._changes
                    if version > after
                    for resource in changed
                }
            return {
                "event": "update",
                "version": self._version,
                "resources": sorted(resources),
            }

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()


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
        self.events = EventBroker()
        super().__init__(path, handler)

    def server_close(self) -> None:
        self.events.close()
        super().server_close()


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
                if op == "events_subscribe":
                    if args is not None and not isinstance(args, dict):
                        raise BBSException("invalid request arguments")
                    self.server.core.handle(username, "ping", {})
                    audit(
                        request_id=request_id,
                        username=username,
                        operation=op,
                        outcome="ok",
                        duration_ms=int(
                            (time.monotonic() - started) * 1000
                        ),
                        args=args,
                    )
                    self.stream_events(username)
                    return
                data = self.server.core.handle(username, op, args)
                event_changed = (
                    bool(data.pop("_event_changed", False))
                    if isinstance(data, dict)
                    else False
                )
                self.reply(True, data=data)
                resources = set(UPDATE_RESOURCES.get(op, set()))
                if op == "message" and event_changed:
                    resources.update({"home", "mail"})
                if op in {"irc_state", "irc_leave"} and event_changed:
                    resources.update({"home", "irc"})
                if resources:
                    self.server.events.publish(resources)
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

    def stream_events(self, username: str) -> None:
        version = self.server.events.version
        self.reply(
            True,
            data={
                "stream": "cataclysmbbs-events",
                "version": version,
            },
        )
        try:
            while True:
                event = self.server.events.wait(
                    version,
                    EVENT_KEEPALIVE_SECONDS,
                )
                if event is None:
                    event = {
                        "event": "keepalive",
                        "version": version,
                    }
                else:
                    version = int(event["version"])
                self.write_payload(event)
                if event["event"] == "shutdown":
                    return
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            try:
                result = self.server.core.handle(
                    username, "irc_leave", {}
                )
                if result.get("_event_changed"):
                    self.server.events.publish({"home", "irc"})
            except (BBSException, OSError, sqlite3.Error):
                pass

    def write_payload(self, payload: dict[str, Any]) -> None:
        self.wfile.write(
            json.dumps(payload, separators=(",", ":")).encode() + b"\n"
        )
        self.wfile.flush()

    def reply(self, ok: bool, *, data: Any = None, error: str | None = None) -> None:
        payload = {"ok": ok}
        if ok:
            payload["data"] = data
        else:
            payload["error"] = error or "request failed"
        self.write_payload(payload)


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
