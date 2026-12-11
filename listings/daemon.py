"""`python -m listings watch`: the long-running trade loop.

Events arrive on a loopback-only HTTP endpoint (POST /ingest) and in a drop directory. Only the loop
thread touches the ledger and the exchange connections. The HTTP thread validates JSON and queues it,
and a queued event wakes the loop at once. Otherwise the loop sleeps until the earliest of: the next
1 s poll, an entry minute, the pre-entry clock sync, or a scheduled exit check.
"""

from __future__ import annotations

import hmac
import json
import queue
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

from . import latency
from .engine import Engine, ingest_records, records

INGEST_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
SECRET_HEADER = "X-Listings-Secret"
MAX_BODY = 1 << 20
DROP_SCAN_S = 1.0

Inbox = "queue.Queue[tuple[list[dict], tuple[float, int]]]"


def ingest_server(inbox: Inbox, port: int, secret: str | None) -> ThreadingHTTPServer:
    """Bound to 127.0.0.1 only. With a secret, requests must carry it in X-Listings-Secret."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def _reply(self, status: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            received = latency.now()
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if 0 < length <= MAX_BODY else b""
            if self.path != "/ingest":
                return self._reply(404, {"error": "POST /ingest"})
            if secret and not hmac.compare_digest(self.headers.get(SECRET_HEADER, "").encode(), secret.encode()):
                return self._reply(401, {"error": "bad or missing secret"})
            if length > MAX_BODY:
                return self._reply(413, {"error": "body too large"})
            try:
                recs = records(json.loads(body))
            except ValueError:
                return self._reply(400, {"error": "invalid JSON"})
            inbox.put((recs, received))
            self._reply(202, {"queued": len(recs)})

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer((INGEST_HOST, port), Handler)
    server.daemon_threads = True
    return server


def log_line(msg: str) -> None:
    print(f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')} {msg}", flush=True)


class Watcher:
    def __init__(self, engine: Engine, inbox: Inbox, drop_dir: Path | None = None,
                 kill: Callable[[], bool] = lambda: False, poll_s: float = 1.0, log: Callable[[str], None] = log_line):
        self.engine, self.inbox, self.drop_dir = engine, inbox, drop_dir
        self.kill, self.poll_s, self.log = kill, poll_s, log
        self.next_scan = 0.0

    def ingest(self, recs: list[dict], received: tuple[float, int], source: str) -> None:
        res = ingest_records(self.engine.ctx.store, recs, received)
        self.log(f"ingest {source}: new={res['new']} duplicate={res['duplicate']} invalid={res['invalid']}")

    def scan_drop_dir(self) -> None:
        """Ingest each *.json file, then move it to done/ (or bad/ if it does not parse). Writers
        should write a temporary name and rename it to *.json when complete."""
        for f in sorted(self.drop_dir.glob("*.json")):
            received = latency.now()
            try:
                recs = records(json.loads(f.read_text()))
            except (ValueError, OSError) as exc:
                self.log(f"drop {f.name}: {type(exc).__name__}, moved to bad/")
                (self.drop_dir / "bad").mkdir(exist_ok=True)
                f.replace(self.drop_dir / "bad" / f.name)
                continue
            self.ingest(recs, received, f"drop {f.name}")
            (self.drop_dir / "done").mkdir(exist_ok=True)
            f.replace(self.drop_dir / "done" / f.name)

    def drain(self) -> None:
        while True:
            try:
                recs, received = self.inbox.get_nowait()
            except queue.Empty:
                break
            self.ingest(recs, received, "http")
        clock = self.engine.now() / 1000
        if self.drop_dir is not None and clock >= self.next_scan:
            self.next_scan = clock + DROP_SCAN_S
            self.scan_drop_dir()

    def pass_once(self) -> None:
        self.engine.ctx.kill = self.kill()
        self.drain()
        self.engine.run_once()
        for n in self.engine.ctx.notes:
            self.log(n)
        self.engine.ctx.notes.clear()

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self.pass_once()
            now = self.engine.now()
            wake = min(self.engine.next_wake_ms(), now + int(self.poll_s * 1000))
            try:
                recs, received = self.inbox.get(timeout=max(0.0, (wake - now) / 1000))
            except queue.Empty:
                continue
            self.ingest(recs, received, "http")
