"""Load Strata on demand and stop it when idle, the way Ollama handles its models.

Runs on the GPU box in front of Strata: clients use this port (8080), Strata itself listens
on 127.0.0.1 only (8081). The first authorised request starts Strata (after unloading any
Ollama models, so the card is free), requests are passed through unchanged, and Strata is
stopped once nothing has asked for IDLE_SECONDS. The graphics card is then free for games.

Only a request whose bearer token hashes to KEY_SHA256 can start Strata; Strata checks the
token again itself. `GET /` answers without starting anything, for wake-on-LAN probes.
Standard library only, so Strata's bundled Python can run it:

    python strata_idle_gate.py            (settings from the environment, see below)
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LISTEN = os.environ.get("GATE_LISTEN", "0.0.0.0:8080")
UPSTREAM = os.environ.get("GATE_UPSTREAM", "http://127.0.0.1:8081")
START_CMD = os.environ.get("GATE_START_CMD", "")
STOP_CMD = os.environ.get("GATE_STOP_CMD", "")
OLLAMA = os.environ.get("GATE_OLLAMA", "http://127.0.0.1:11434")
IDLE_SECONDS = float(os.environ.get("GATE_IDLE_SECONDS", "600"))
START_WAIT = float(os.environ.get("GATE_START_WAIT", "300"))
KEY_SHA256 = os.environ.get("GATE_KEY_SHA256", "").strip().lower()
MAX_BODY = 16 * 1024 * 1024

log = logging.getLogger("strata-gate")


class Gate:
    """State shared by the request threads and the idle watcher."""

    def __init__(self, start=None, stop=None, upstream_up=None, unload_ollama=None,
                 now=time.monotonic):
        self.start = start or (lambda: _run(START_CMD))
        self.stop = stop or (lambda: _run(STOP_CMD))
        self.upstream_up = upstream_up or _upstream_up
        self.unload_ollama = unload_ollama or _unload_ollama
        self.now = now
        self.lock = threading.Lock()
        self.inflight = 0
        self.last = now()

    def ensure_up(self) -> bool:
        with self.lock:
            if self.upstream_up():
                return True
            log.info("Strata is down: unloading Ollama models and starting it")
            self.unload_ollama()
            self.start()
            deadline = self.now() + START_WAIT
            while self.now() < deadline:
                if self.upstream_up():
                    log.info("Strata is up")
                    return True
                time.sleep(2)
            log.error("Strata did not come up within %.0f s", START_WAIT)
            return False

    def idle_check(self) -> bool:
        """Stop Strata when nothing used it for IDLE_SECONDS. True when it stopped it."""
        with self.lock:
            if self.inflight or self.now() - self.last < IDLE_SECONDS or not self.upstream_up():
                return False
            log.info("idle for %.0f s: stopping Strata", self.now() - self.last)
            self.stop()
            return True


def _run(cmd: str) -> None:
    if cmd:
        subprocess.run(cmd, shell=True, timeout=START_WAIT, check=False)


def _upstream_up() -> bool:
    try:
        urllib.request.urlopen(UPSTREAM + "/v1/models", timeout=2)
        return True
    except urllib.error.HTTPError:
        return True  # it answered (401 without a key): it is up
    except Exception:
        return False


def _unload_ollama() -> None:
    try:
        models = json.load(urllib.request.urlopen(OLLAMA + "/api/ps", timeout=3))["models"]
        for m in models:
            req = urllib.request.Request(OLLAMA + "/api/generate", json.dumps(
                {"model": m["name"], "keep_alive": 0}).encode(), {"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=30).read()
            log.info("unloaded Ollama model %s", m["name"])
    except Exception as e:  # Ollama not running: nothing to free
        log.info("Ollama unload skipped (%s)", type(e).__name__)


def authorised(header: str) -> bool:
    token = header[7:] if header.startswith("Bearer ") else ""
    return bool(KEY_SHA256) and bool(token) and \
        hashlib.sha256(token.encode()).hexdigest() == KEY_SHA256


def make_handler(gate: Gate):
    class Handler(BaseHTTPRequestHandler):
        def _reply(self, code: int, body: bytes, ctype: str = "application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _proxy(self):
            if self.command == "GET" and self.path in ("/", "/health"):
                return self._reply(200, json.dumps({
                    "gate": "ok", "strata_up": gate.upstream_up(), "inflight": gate.inflight,
                    "idle_s": round(gate.now() - gate.last)}).encode())
            if not authorised(self.headers.get("Authorization", "")):
                return self._reply(401, b'{"error": "unauthorised"}')
            size = int(self.headers.get("Content-Length") or 0)
            if size > MAX_BODY:
                return self._reply(413, b'{"error": "request too large"}')
            body = self.rfile.read(size) if size else None
            with gate.lock:
                gate.inflight += 1
            try:
                if not gate.ensure_up():
                    return self._reply(503, b'{"error": "Strata did not start"}')
                req = urllib.request.Request(UPSTREAM + self.path, body, method=self.command, headers={
                    k: v for k, v in self.headers.items() if k.lower() in ("authorization", "content-type")})
                try:
                    with urllib.request.urlopen(req, timeout=START_WAIT * 2) as r:
                        self._reply(r.status, r.read(), r.headers.get("Content-Type", "application/json"))
                except urllib.error.HTTPError as e:
                    self._reply(e.code, e.read(), e.headers.get("Content-Type", "application/json"))
            finally:
                with gate.lock:
                    gate.inflight -= 1
                    gate.last = gate.now()

        do_GET = do_POST = _proxy

        def log_message(self, fmt, *args):
            log.debug(fmt, *args)

    return Handler


def serve(gate: Gate, listen: str = LISTEN) -> ThreadingHTTPServer:
    host, port = listen.rsplit(":", 1)
    server = ThreadingHTTPServer((host, int(port)), make_handler(gate))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    if not KEY_SHA256 or not START_CMD or not STOP_CMD:
        raise SystemExit("GATE_KEY_SHA256, GATE_START_CMD and GATE_STOP_CMD are required")
    gate = Gate()
    serve(gate)
    log.info("listening on %s for %s, idle stop after %.0f s", LISTEN, UPSTREAM, IDLE_SECONDS)
    while True:
        time.sleep(30)
        gate.idle_check()


if __name__ == "__main__":
    main()
