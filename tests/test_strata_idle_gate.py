"""deploy/medion/strata_idle_gate.py: start Strata on demand, stop it when idle."""
import hashlib
import importlib.util
import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "strata_idle_gate", Path(__file__).parent.parent / "deploy/medion/strata_idle_gate.py")
gate_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate_mod)

KEY = "sk-test"


class FakeStrata(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        out = json.dumps({"echo": json.loads(body), "auth": self.headers["Authorization"]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


@pytest.fixture
def setup(monkeypatch):
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), FakeStrata)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    monkeypatch.setattr(gate_mod, "UPSTREAM", f"http://127.0.0.1:{upstream.server_port}")
    monkeypatch.setattr(gate_mod, "KEY_SHA256", hashlib.sha256(KEY.encode()).hexdigest())
    monkeypatch.setattr(gate_mod, "IDLE_SECONDS", 600)
    clock = [1000.0]
    state = {"up": False, "events": []}

    def start():
        state["events"].append("start")
        state["up"] = True

    def stop():
        state["events"].append("stop")
        state["up"] = False

    g = gate_mod.Gate(start=start, stop=stop, upstream_up=lambda: state["up"],
                      unload_ollama=lambda: state["events"].append("unload-ollama"),
                      now=lambda: clock[0])
    server = gate_mod.serve(g, "127.0.0.1:0")
    yield f"http://127.0.0.1:{server.server_port}", g, state, clock
    server.shutdown()
    upstream.shutdown()


def call(base, token=KEY, path="/v1/chat/completions"):
    req = urllib.request.Request(base + path, json.dumps({"q": 1}).encode(),
                                 {"Content-Type": "application/json",
                                  **({"Authorization": f"Bearer {token}"} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, None


def test_first_request_frees_ollama_then_starts_strata_and_passes_through(setup):
    base, _g, state, _clock = setup
    code, body = call(base)
    assert code == 200 and body == {"echo": {"q": 1}, "auth": f"Bearer {KEY}"}
    assert state["events"] == ["unload-ollama", "start"]
    call(base)
    assert state["events"] == ["unload-ollama", "start"]  # already up: no second start


@pytest.mark.parametrize("token", ["", "wrong"])
def test_unauthorised_requests_never_start_strata(setup, token):
    base, _g, state, _clock = setup
    assert call(base, token)[0] == 401
    assert state["events"] == []


def test_probe_answers_without_starting(setup):
    base, _g, state, _clock = setup
    with urllib.request.urlopen(base + "/", timeout=5) as r:
        assert json.loads(r.read()) == {"gate": "ok", "strata_up": False, "inflight": 0,
                                        "idle_s": 0}
    assert state["events"] == []


def test_stops_only_after_the_idle_time_and_never_mid_request(setup):
    base, g, state, clock = setup
    call(base)
    clock[0] += 599
    assert not g.idle_check()
    g.inflight = 1
    clock[0] += 10
    assert not g.idle_check()
    g.inflight = 0
    assert g.idle_check() and state["events"][-1] == "stop"
    assert not g.idle_check()  # already down: nothing to stop
    call(base)
    assert state["events"][-2:] == ["unload-ollama", "start"]


def test_oversized_body_is_refused(setup, monkeypatch):
    base, _g, state, _clock = setup
    monkeypatch.setattr(gate_mod, "MAX_BODY", 4)
    assert call(base)[0] == 413
    assert state["events"] == []
