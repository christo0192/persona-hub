"""The `/healthz` endpoint (design 7.12), on the standard library's HTTP server.

200 `{"status": "ok"}` when every loop's heartbeat is younger than `max_age_s` (2 minutes by
default); 503 `{"status": "stale", "stale_loops": [...]}` naming the stale loops otherwise, and
503 `{"status": "no_loops", ...}` when there is no loop at all. The answer holds loop names only,
never lead data. Any other path is 404. Requests are not logged.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

HEALTH_PATH = "/healthz"


def evaluate(heartbeats: Mapping[str, float], now: float, max_age_s: float) -> tuple[int, dict[str, Any]]:
    if not heartbeats:
        return 503, {"status": "no_loops", "stale_loops": []}
    stale = sorted(name for name, beat in heartbeats.items() if now - beat >= max_age_s)
    if stale:
        return 503, {"status": "stale", "stale_loops": stale}
    return 200, {"status": "ok"}


class HealthServer:
    def __init__(
        self,
        host: str,
        port: int,
        heartbeats: Callable[[], Mapping[str, float]],
        *,
        clock: Callable[[], float] = time.time,
        max_age_s: float = 120.0,
    ) -> None:
        self.host = host
        self.port = port
        self._heartbeats = heartbeats
        self._clock = clock
        self.max_age_s = max_age_s
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "hub-worker"
            sys_version = ""

            def _answer(self, with_body: bool) -> None:
                if self.path.split("?", 1)[0] != HEALTH_PATH:
                    code, body = 404, {"status": "not_found"}
                else:
                    code, body = evaluate(outer._heartbeats(), outer._clock(), outer.max_age_s)
                data = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if with_body:
                    self.wfile.write(data)

            def do_GET(self) -> None:
                self._answer(True)

            def do_HEAD(self) -> None:
                self._answer(False)

            def log_message(self, format: str, *args: Any) -> None:
                return  # requests are not logged

        return Handler

    def start(self) -> None:
        """Bind and serve in a background thread. Raises OSError when the address cannot be bound."""
        self._server = ThreadingHTTPServer((self.host, self.port), self._handler())
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, name="healthz", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
