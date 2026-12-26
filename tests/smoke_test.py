#!/usr/bin/env python3
"""Zero-dependency smoke test for Local Share.

Starts a synthetic Strata-shaped upstream and a temporary chatsrv process on
127.0.0.1 with random free ports. Never contacts a real engine or the network.
"""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
ACCESS_CODE = "smoke-access-key-123"
CHAT_MODEL = "strata-chat-smoke"
VERSION = "0.2.44-smoke"
REQUESTS: list[dict] = []


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class MockUpstream(BaseHTTPRequestHandler):
    server_version = "StrataSmoke/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep test output quiet
        return

    def send_json(self, status: int, obj: dict, request_id: str | None = None) -> None:
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        if request_id:
            self.send_header("X-Request-Id", request_id)
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):  # noqa: N802
        path = urlsplit(self.path).path
        if path == "/health":
            self.send_json(200, {
                "status": "ok", "service": "strata", "loaded": True,
                "model": CHAT_MODEL, "max_context": 196608, "images": True,
            })
        elif path == "/props":
            self.send_json(200, {
                "default_generation_settings": {"n_ctx": 196608, "params": {"temperature": 0.6}},
                "total_slots": 1, "model_alias": CHAT_MODEL,
                "modalities": {"vision": True}, "models_autoload": True,
                "is_sleeping": False, "build_info": "Strata " + VERSION,
            })
        elif path == "/v1/models":
            self.send_json(200, {"object": "list", "data": [
                {
                    "id": CHAT_MODEL, "object": "model", "owned_by": "strata",
                    "status": {"value": "loaded"}, "max_model_len": 196608,
                    "context_length": 196608, "limit": {"context": 196608, "output": 8192},
                    "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["text"]},
                },
                {
                    "id": "strata-image-only", "object": "model", "owned_by": "strata",
                    "status": {"value": "loaded"},
                    "architecture": {"input_modalities": ["text"], "output_modalities": ["image"]},
                },
            ]})
        else:
            self.send_json(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        path = urlsplit(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            body = None
        REQUESTS.append({"path": path, "authorization": self.headers.get("Authorization"), "body": body})
        if path == "/v1/chat/completions":
            self.send_json(200, {
                "id": "chatcmpl-smoke", "object": "chat.completion", "model": CHAT_MODEL,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "smoke ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            }, request_id="smoke-req-1")
        else:
            self.send_json(404, {"error": "not found"})


def request(url: str, headers: dict | None = None, payload: dict | None = None):
    data = None
    hdrs = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()


def wait_gateway(base: str, proc: subprocess.Popen) -> None:
    deadline = time.time() + 12
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("gateway exited early: " + (proc.stdout.read() if proc.stdout else ""))
        try:
            status, _, _ = request(base + "/health")
            if status == 200:
                return
        except Exception:
            pass
        time.sleep(0.15)
    raise RuntimeError("gateway did not become ready on " + base)


def main() -> int:
    passed: list[str] = []
    upstream = ThreadingHTTPServer(("127.0.0.1", free_port()), MockUpstream)
    upstream.daemon_threads = True
    mock_port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    gw_port = free_port()
    base = f"http://127.0.0.1:{gw_port}"
    auth = {"Authorization": "Bearer " + ACCESS_CODE}
    proc = None
    try:
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "chatsrv.py"), "--host", "127.0.0.1", "--port", str(gw_port),
             "--upstream", f"http://127.0.0.1:{mock_port}", "--key", ACCESS_CODE],
            cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
        )
        wait_gateway(base, proc)

        status, _, raw = request(base + "/health")
        health = json.loads(raw)
        assert status == 200 and health["ok"] is True and health["auth"] is True
        passed.append("health is public and reports auth enabled")

        status, _, _ = request(base + "/")
        assert status == 401
        status, _, _ = request(base + "/api/model-info")
        assert status == 401
        passed.append("UI and model-info reject missing access code")

        jar = CookieJar()
        browser = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        with browser.open(base + "/?key=" + ACCESS_CODE, timeout=8) as resp:
            html = resp.read()
            assert resp.status == 200 and urlsplit(resp.geturl()).path == "/"
        assert len(html) > 100_000 and b'chat-ui' not in html and b"window.__CHAT" not in html
        passed.append("key exchange sets a cookie and redirects to the chat page")

        status, _, raw = request(base + "/api/model-info", auth)
        info = json.loads(raw)
        assert status == 200 and info["ok"] is True and info["engine"]["name"] == "Strata", info
        assert info["engine"]["version"] == VERSION, info["engine"]
        assert info["status"] == "ready" and info["active_model"] == CHAT_MODEL
        ids = [m["id"] for m in info["models"]]
        assert ids == [CHAT_MODEL], ids
        model = info["models"][0]
        assert model["context_length"] == 196608 and model["vision"] is True
        caps = info["capabilities"]
        assert caps["auto_max_tokens"] is True and caps["stream_usage"] is True
        assert caps["vision"] is True and caps["answer_now"] is False
        assert caps["reasoning_efforts"] is False
        passed.append("Strata is discovered; image-only model is filtered out")

        status, _, raw = request(base + "/v1/models", {"x-api-key": ACCESS_CODE})
        assert status == 200 and json.loads(raw)["data"][0]["id"] == CHAT_MODEL
        passed.append("authenticated /v1 GET proxy works")

        payload = {"model": CHAT_MODEL, "messages": [{"role": "user", "content": "ping"}],
                   "max_tokens": -1, "stream_options": {"include_usage": True}, "stream": False}
        status, headers, raw = request(base + "/v1/chat/completions", auth, payload)
        answer = json.loads(raw)
        assert status == 200 and answer["choices"][0]["message"]["content"] == "smoke ok"
        assert headers.get("x-request-id") == "smoke-req-1"
        assert len(REQUESTS) == 1 and REQUESTS[0]["path"] == "/v1/chat/completions"
        assert REQUESTS[0]["body"] == payload
        assert REQUESTS[0]["authorization"] is None
        passed.append("/v1 POST proxy forwards selected headers/body, not the gateway key")

        status, _, _ = request(base + "/kb/status")
        assert status == 401
        status, _, raw = request(base + "/kb/status", auth)
        kb = json.loads(raw)
        assert status == 200 and kb["docs"] >= 2 and kb["chunks"] > 0, kb
        status, _, raw = request(base + "/kb/search?q=%E8%AE%BF%E9%97%AE%E7%A0%81&k=2", {"x-api-key": ACCESS_CODE})
        hits = json.loads(raw)["hits"]
        assert status == 200 and hits and hits[0]["source"].startswith("docs/"), hits
        passed.append("knowledge base indexes bundled docs and requires auth")

        print("PASS  " + "\nPASS  ".join(passed))
        print(f"{len(passed)}/{len(passed)} smoke checks passed")
        return 0
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        upstream.shutdown()
        upstream.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
