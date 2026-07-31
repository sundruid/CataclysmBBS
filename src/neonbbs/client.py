from __future__ import annotations

import base64
import grp
import hashlib
import json
import mimetypes
import os
import pwd
import socket
import threading
from pathlib import Path
from typing import Any, Callable


class ClientError(Exception):
    pass


class BBSClient:
    def __init__(self, socket_path: str = "/run/neonbbs/neonbbs.sock"):
        self.socket_path = socket_path
        self._event_socket: socket.socket | None = None
        self._event_lock = threading.Lock()
        self._event_closing = False

    def call(self, op: str, **args: Any) -> Any:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(30)
                sock.connect(self.socket_path)
                request = json.dumps({"op": op, "args": args}, separators=(",", ":")).encode() + b"\n"
                sock.sendall(request)
                response = self._readline(sock)
        except (OSError, TimeoutError) as exc:
            if isinstance(exc, PermissionError):
                raise ClientError(socket_permission_message()) from exc
            raise ClientError(f"cannot reach CataclysmBBS service: {exc}") from exc
        try:
            payload = json.loads(response)
        except json.JSONDecodeError as exc:
            raise ClientError("invalid response from CataclysmBBS service") from exc
        if not payload.get("ok"):
            raise ClientError(payload.get("error", "request failed"))
        return payload.get("data")

    def stream_events(
        self,
        callback: Callable[[dict[str, Any]], None],
    ) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stream = None
        try:
            sock.settimeout(30)
            sock.connect(self.socket_path)
            request = json.dumps(
                {"op": "events_subscribe", "args": {}},
                separators=(",", ":"),
            ).encode() + b"\n"
            sock.sendall(request)
            stream = sock.makefile("rb")
            raw = stream.readline()
            if not raw:
                raise ClientError("service closed the event stream")
            try:
                response = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ClientError(
                    "invalid event-stream response from CataclysmBBS service"
                ) from exc
            if not response.get("ok"):
                raise ClientError(
                    response.get("error", "event subscription failed")
                )
            sock.settimeout(None)
            with self._event_lock:
                if self._event_closing:
                    return
                self._event_socket = sock
            callback(
                {
                    "event": "ready",
                    "version": response.get("data", {}).get("version", 0),
                }
            )
            while True:
                raw = stream.readline()
                if not raw:
                    with self._event_lock:
                        if self._event_closing:
                            return
                    raise ClientError("CataclysmBBS event stream disconnected")
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise ClientError(
                        "invalid CataclysmBBS event notification"
                    ) from exc
                if event.get("event") == "keepalive":
                    continue
                callback(event)
                if event.get("event") == "shutdown":
                    return
        except (OSError, TimeoutError) as exc:
            with self._event_lock:
                if self._event_closing:
                    return
            if isinstance(exc, PermissionError):
                raise ClientError(socket_permission_message()) from exc
            raise ClientError(
                f"cannot subscribe to CataclysmBBS updates: {exc}"
            ) from exc
        finally:
            with self._event_lock:
                if self._event_socket is sock:
                    self._event_socket = None
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
            try:
                sock.close()
            except OSError:
                pass

    def prepare_event_stream(self) -> None:
        with self._event_lock:
            self._event_closing = False

    def close_event_stream(self) -> None:
        with self._event_lock:
            sock = self._event_socket
            self._event_socket = None
            self._event_closing = True
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        sock.close()

    @staticmethod
    def _readline(sock: socket.socket) -> bytes:
        chunks = bytearray()
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                raise ClientError("service closed the connection")
            chunks.extend(chunk)
            newline = chunks.find(b"\n")
            if newline >= 0:
                return bytes(chunks[:newline])
            if len(chunks) > 2 * 1024 * 1024:
                raise ClientError("service response is too large")

    def upload(
        self,
        post_id: int,
        path: Path,
        progress: Callable[[int, int], None] | None = None,
    ) -> dict[str, Any]:
        stat = path.stat()
        mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        begin = self.call(
            "upload_begin",
            post_id=post_id,
            filename=path.name,
            size=stat.st_size,
            mime_type=mime_type,
        )
        token = begin["token"]
        chunk_size = int(begin["chunk_size"])
        offset = 0
        with path.open("rb") as stream:
            while True:
                chunk = stream.read(chunk_size)
                if not chunk:
                    break
                self.call(
                    "upload_chunk",
                    token=token,
                    offset=offset,
                    data=base64.b64encode(chunk).decode("ascii"),
                )
                offset += len(chunk)
                if progress:
                    progress(offset, stat.st_size)
        return self.call("upload_finish", token=token)

    def download(
        self,
        attachment_id: int,
        destination_dir: Path,
        progress: Callable[[int, int], None] | None = None,
    ) -> Path:
        destination_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        offset = 0
        stream = None
        temp_path: Path | None = None
        final_path: Path | None = None
        hasher = hashlib.sha256()
        expected_sha = ""
        try:
            while True:
                result = self.call(
                    "download_chunk",
                    attachment_id=attachment_id,
                    offset=offset,
                    length=384 * 1024,
                )
                if stream is None:
                    safe_name = Path(result["filename"]).name
                    final_path = unique_path(destination_dir, safe_name)
                    temp_path = final_path.with_name(f".{final_path.name}.part")
                    stream = temp_path.open("xb")
                    expected_sha = result["sha256"]
                chunk = base64.b64decode(result["data"], validate=True)
                stream.write(chunk)
                hasher.update(chunk)
                offset += len(chunk)
                if progress:
                    progress(offset, int(result["size"]))
                if result["done"]:
                    break
            assert stream is not None and temp_path is not None and final_path is not None
            stream.close()
            stream = None
            if hasher.hexdigest() != expected_sha:
                raise ClientError("download checksum verification failed")
            os.chmod(temp_path, 0o600)
            os.replace(temp_path, final_path)
            return final_path
        finally:
            if stream:
                stream.close()
            if temp_path and temp_path.exists():
                temp_path.unlink()


def unique_path(directory: Path, filename: str) -> Path:
    safe = Path(filename).name or "download.bin"
    candidate = directory / safe
    stem, suffix = candidate.stem, candidate.suffix
    number = 2
    while candidate.exists():
        candidate = directory / f"{stem}-{number}{suffix}"
        number += 1
    return candidate


def socket_permission_message() -> str:
    """Return an actionable diagnosis without weakening socket permissions."""
    try:
        username = pwd.getpwuid(os.getuid()).pw_name
        access_group = grp.getgrnam("neonbbs")
        configured_member = username in access_group.gr_mem
        active_member = access_group.gr_gid in os.getgroups() or os.getgid() == access_group.gr_gid
        if configured_member and not active_member:
            return (
                "this login predates your BBS access. Exit this SSH session, "
                "reconnect, then run bb again"
            )
        if not configured_member:
            return (
                "your OS account is not enrolled in CataclysmBBS. Ask an admin "
                f"to run: sudo bb-admin user-add {username}"
            )
    except (KeyError, OSError):
        pass
    return "permission denied opening the CataclysmBBS service socket"
