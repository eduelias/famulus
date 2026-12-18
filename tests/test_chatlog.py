"""Conversation-log → IRC mirror: gating, formatting, fail-soft."""
import json

from famulus import chatlog, config


def test_noop_when_unconfigured(monkeypatch):
    monkeypatch.setattr(chatlog, "URL", "")
    monkeypatch.setattr(chatlog, "TOKEN", "")
    sent = []
    monkeypatch.setattr(chatlog, "_send", lambda t: sent.append(t))
    chatlog.post("in", "316", "hallo")
    assert sent == []


def test_noop_when_conversation_logging_off(monkeypatch):
    monkeypatch.setattr(chatlog, "URL", "http://x/notify")
    monkeypatch.setattr(chatlog, "TOKEN", "tok")
    monkeypatch.setattr(config, "LOG_CONVERSATIONS", False)
    sent = []
    monkeypatch.setattr(chatlog, "_send", lambda t: sent.append(t))
    chatlog.post("in", "316", "hallo")
    assert sent == []


def test_posts_in_and_out_with_tools(monkeypatch):
    monkeypatch.setattr(chatlog, "URL", "http://x/notify")
    monkeypatch.setattr(chatlog, "TOKEN", "tok")
    monkeypatch.setattr(config, "LOG_CONVERSATIONS", True)
    sent = []
    monkeypatch.setattr(chatlog, "_send", lambda t: sent.append(t))
    chatlog.post("in", "31618337245", "geef me een les")
    chatlog.post("out", "31618337245", "Hier is je les", ["tutor_lesson"])
    assert sent[0].startswith("→ <31618337245> geef me een les")
    assert sent[1].startswith("← <31618337245> [tools: tutor_lesson] Hier is je les")


def test_send_errors_are_swallowed(monkeypatch):
    monkeypatch.setattr(chatlog, "URL", "http://x/notify")
    monkeypatch.setattr(chatlog, "TOKEN", "tok")
    monkeypatch.setattr(config, "LOG_CONVERSATIONS", True)

    def boom(t):
        raise OSError("bridge down")
    monkeypatch.setattr(chatlog, "_send", boom)
    chatlog.post("out", "316", "x")  # must not raise


# ---- full-turn log (DATA_DIR/turns.jsonl) ----

def _handle_one(monkeypatch, tmp_path, run_agent, log=True):
    import asyncio

    from famulus import llm
    from famulus import main as fmain
    user = "31600000042"
    monkeypatch.setattr(config, "allowed_numbers", lambda: {user})
    monkeypatch.setattr(config, "LOG_CONVERSATIONS", log)
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(chatlog, "URL", "")  # no IRC mirror in this test
    monkeypatch.setitem(fmain.histories, user, [{"role": "system", "content": "sys"}])

    async def fake_send(to, text):
        return True

    monkeypatch.setattr(fmain.wa, "send_text", fake_send)
    monkeypatch.setattr(llm, "run_agent", run_agent)
    asyncio.run(fmain._handle({"id": f"wamid.{tmp_path.name}", "from": user, "type": "text",
                               "text": {"body": "did it finish?"}}))
    path = tmp_path / "turns.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


async def _agent_with_one_tool_round(registry, history, text):
    history.append({"role": "user", "content": text})
    history.append({"role": "assistant", "content": "", "tool_calls": [
        {"function": {"name": "arr_query", "arguments": {"search": "fisher"}}}]})
    history.append({"role": "tool", "content": '{"status": "downloading"}'})
    history.append({"role": "assistant", "content": "Still downloading."})
    return "Still downloading.", None


def test_full_turn_is_logged_with_tool_calls_and_results(monkeypatch, tmp_path):
    turns = _handle_one(monkeypatch, tmp_path, _agent_with_one_tool_round)
    assert len(turns) == 1
    turn = turns[0]
    assert (turn["user"], turn["text"], turn["reply"]) == (
        "31600000042", "did it finish?", "Still downloading.")
    assert [m["role"] for m in turn["messages"]] == ["user", "assistant", "tool", "assistant"]
    assert turn["messages"][1]["tool_calls"][0]["function"]["arguments"] == {"search": "fisher"}
    assert turn["messages"][2]["content"] == '{"status": "downloading"}'
    assert "sys" not in json.dumps(turn["messages"])  # earlier history is not repeated
    assert (tmp_path / "turns.jsonl").stat().st_mode & 0o077 == 0  # private: holds messages


def test_failed_turn_is_logged_with_its_error(monkeypatch, tmp_path):
    async def failing(registry, history, text):
        history.append({"role": "user", "content": text})
        raise RuntimeError("boom")

    turns = _handle_one(monkeypatch, tmp_path, failing)
    assert turns[0]["error"] == "RuntimeError" and turns[0]["messages"][0]["role"] == "user"


def test_no_turn_log_unless_conversation_logging_is_on(monkeypatch, tmp_path):
    assert _handle_one(monkeypatch, tmp_path, _agent_with_one_tool_round, log=False) == []
