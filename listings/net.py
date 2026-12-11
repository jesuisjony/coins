"""Keep-alive HTTP: one http.client connection per origin, reused across calls.

Only the loop thread makes client calls, so a connection is never shared between threads.
"""

from __future__ import annotations

import http.client
import urllib.parse

TIMEOUT_S = 10.0
# A GET on a reused connection that the server already closed is resent once on a fresh one.
# POST and DELETE are never resent here: the executor looks the order up by client id first.
_STALE = (http.client.RemoteDisconnected, http.client.BadStatusLine, BrokenPipeError, ConnectionResetError)


class Session:
    def __init__(self, scheme: str, netloc: str, timeout: float = TIMEOUT_S):
        self.scheme, self.netloc, self.timeout = scheme, netloc, timeout
        self.conn: http.client.HTTPConnection | None = None
        self.opened = 0  # connections made, for tests and the bench

    def _connect(self) -> http.client.HTTPConnection:
        cls = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
        self.opened += 1
        return cls(self.netloc, timeout=self.timeout)

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def request(self, method: str, target: str, headers: dict) -> tuple[int, dict, bytes]:
        for attempt in (0, 1):
            reused = self.conn is not None
            if not reused:
                self.conn = self._connect()
            try:
                self.conn.request(method, target, headers=headers)
                resp = self.conn.getresponse()
                body = resp.read()
            except _STALE:
                self.close()
                if reused and method == "GET" and attempt == 0:
                    continue
                raise
            except BaseException:
                self.close()
                raise
            if resp.will_close:
                self.close()
            return resp.status, dict(resp.getheaders()), body
        raise AssertionError("unreachable")


_POOL: dict[tuple[str, str], Session] = {}


def session(url: str) -> tuple[Session, str]:
    """The pooled session for url's origin, and the request target (path and query)."""
    u = urllib.parse.urlsplit(url)
    key = (u.scheme, u.netloc)
    if key not in _POOL:
        _POOL[key] = Session(u.scheme, u.netloc)
    return _POOL[key], (u.path or "/") + (f"?{u.query}" if u.query else "")


def transport(method: str, url: str, headers: dict) -> tuple[int, dict, bytes]:
    s, target = session(url)
    return s.request(method, target, headers)


def close_all() -> None:
    for s in _POOL.values():
        s.close()
    _POOL.clear()
