#!/usr/bin/env python3
"""Tests for Repomix MCP config and Langfuse context/token tracing hooks."""
import http.server
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
AGY_PLUGIN = os.path.join(REPO, "agy-plugin")
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from tests.mocks import MockLangfuseServer  # noqa: E402


def _load_langfuse_trace():
    spec = importlib.util.spec_from_file_location(
        "langfuse_trace",
        os.path.join(REPO, "hooks", "langfuse_trace.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestContextTools(unittest.TestCase):
    def test_agy_mcp_config_registers_repomix(self):
        with open(os.path.join(AGY_PLUGIN, "mcp_config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        repomix = cfg["mcpServers"]["rmx"]
        self.assertEqual(repomix["command"], "repomix")
        self.assertIn("--mcp", repomix["args"])

    def test_langfuse_noop_without_keys(self):
        proc = subprocess.run(
            [sys.executable, "-I", os.path.join(AGY_PLUGIN, "hooks", "agy_langfuse_trace.py")],
            input=json.dumps({"conversationId": "c1", "cwd": REPO}),
            text=True,
            capture_output=True,
            env={k: v for k, v in os.environ.items() if not k.startswith("LANGFUSE_")},
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout), {})

    def test_langfuse_parses_transcript_redacts_secrets_and_posts_batch(self):
        received = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append((self.path, self.headers.get("Authorization"), body))
                self.send_response(207)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, format, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                fake_key = "sk_" + "live_" + "1234567890abcdef"
                tx = os.path.join(tmp, "transcript.jsonl")
                with open(tx, "w", encoding="utf-8") as f:
                    f.write(json.dumps({
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-medium",
                        "input_tokens": 1200,
                        "output_tokens": 300,
                        "cache_read_tokens": 800,
                        "tool_calls": [{"name": "read_file"}],
                        "content": f"Done using {fake_key} token",
                    }) + "\n")

                env = {
                    **os.environ,
                    "LANGFUSE_PUBLIC_KEY": "pk-lf-test",
                    "LANGFUSE_SECRET_KEY": "sk-lf-test",
                    "LANGFUSE_BASE_URL": f"http://127.0.0.1:{port}",
                }
                proc = subprocess.run(
                    [sys.executable, "-I", os.path.join(AGY_PLUGIN, "hooks", "agy_langfuse_trace.py")],
                    input=json.dumps({
                        "conversationId": "conv-lf-1",
                        "transcriptPath": tx,
                        "cwd": tmp,
                        "lastUserInput": "Check Bearer supersecrettoken1234567890",
                    }),
                    text=True,
                    capture_output=True,
                    env=env,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(len(received), 1)
                path, auth, payload = received[0]
                self.assertEqual(path, "/api/public/ingestion")
                self.assertTrue(auth.startswith("Basic "))
                trace = payload["batch"][0]["body"]
                gen = payload["batch"][1]["body"]
                self.assertEqual(trace["id"], "conv-lf-1")
                self.assertNotIn(fake_key, trace["output"])
                self.assertNotIn("supersecrettoken", trace["input"])
                self.assertIn("[REDACTED]", trace["output"])
                self.assertEqual(gen["usage"]["input"], 1200)
                self.assertEqual(gen["usage"]["output"], 300)
                self.assertEqual(gen["model"], "gemini-4-neon-medium")
        finally:
            server.shutdown()
            server.server_close()

    def test_langfuse_send_batch_rejects_non_http_schemes_and_posts_to_http(self):
        langfuse_trace = _load_langfuse_trace()
        batch = {"batch": [{"id": "trace-b310", "type": "trace-create"}]}

        for bad_url in ("file:///etc/passwd", "ftp://example.com", "http://"):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(ValueError):
                    langfuse_trace.send_batch(batch, "pk-lf-test", "sk-lf-test", bad_url)

        with MockLangfuseServer(status_code=207) as server:
            status = langfuse_trace.send_batch(batch, "pk-lf-test", "sk-lf-test", server.base_url)
            self.assertEqual(status, 207)
            self.assertEqual(len(server.requests), 1)
            req = server.requests[0]
            self.assertEqual(req["method"], "POST")
            self.assertEqual(req["path"], "/api/public/ingestion")
            self.assertEqual(req["json"], batch)
            self.assertTrue(req["headers"]["Authorization"].startswith("Basic "))


if __name__ == "__main__":
    unittest.main()
