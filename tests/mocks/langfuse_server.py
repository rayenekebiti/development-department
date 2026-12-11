from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
from typing import Any


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class MockLangfuseServer:
    """Localhost HTTP mock server for Langfuse telemetry endpoints."""

    def __init__(self, status_code: int = 207, delay_s: float = 0.0) -> None:
        self._status_code = status_code
        self._delay_s = delay_s
        self._lock = threading.Lock()
        self._requests: list[dict[str, Any]] = []
        self._server: _QuietThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._port: int | None = None

    @property
    def base_url(self) -> str:
        if self._port is None:
            raise RuntimeError("MockLangfuseServer is not running")
        return f"http://127.0.0.1:{self._port}"

    @property
    def requests(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._requests)

    def set_behavior(self, status_code: int, delay_s: float = 0.0) -> None:
        with self._lock:
            self._status_code = status_code
            self._delay_s = delay_s

    def start(self) -> MockLangfuseServer:
        if self._server is not None:
            return self

        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _handle(self, method: str) -> None:
                raw_len = self.headers.get("Content-Length", "0")
                try:
                    content_length = max(0, int(raw_len))
                except ValueError:
                    content_length = 0

                raw_body = (
                    self.rfile.read(content_length) if content_length > 0 else b""
                )
                body_text = raw_body.decode("utf-8", errors="replace")
                parsed_json: Any = None
                if body_text:
                    try:
                        parsed_json = json.loads(body_text)
                    except json.JSONDecodeError:
                        parsed_json = None

                record = {
                    "method": method,
                    "path": self.path,
                    "headers": {k: v for k, v in self.headers.items()},
                    "body": body_text,
                    "json": parsed_json,
                }

                with parent._lock:
                    parent._requests.append(record)
                    status_code = parent._status_code
                    delay_s = parent._delay_s

                if delay_s > 0:
                    time.sleep(delay_s)

                payload = b"{}"
                try:
                    self.send_response(status_code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    return

            def do_GET(self) -> None:
                self._handle("GET")

            def do_POST(self) -> None:
                self._handle("POST")

        server = _QuietThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server = server
        self._port = int(server.server_address[1])
        self._thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        self._port = None

        if server is not None:
            server.shutdown()
            if thread is not None:
                thread.join(timeout=5.0)
            server.server_close()

    def __enter__(self) -> MockLangfuseServer:
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()
