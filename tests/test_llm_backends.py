import asyncio

import pytest

from famulus import config, llm


def _backends(monkeypatch, value, default_model="qwen3:8b", url="http://primary:11434"):
    monkeypatch.setattr(config, "LLM_BACKENDS", value)
    monkeypatch.setattr(config, "MODEL_DEFAULT", default_model)
    monkeypatch.setattr(config, "OLLAMA_URL", url)
    return config.llm_backends()


def test_falls_back_to_single_backend(monkeypatch):
    assert _backends(monkeypatch, "") == [("http://primary:11434", "qwen3:8b")]


def test_parses_chain_and_strips_trailing_slash(monkeypatch):
    got = _backends(monkeypatch, "http://gpu:11434|big , http://pi:11434/|small")
    assert got == [("http://gpu:11434", "big"), ("http://pi:11434", "small")]


def test_backend_without_model_uses_default(monkeypatch):
    assert _backends(monkeypatch, "http://gpu:11434") == [("http://gpu:11434", "qwen3:8b")]


def test_chat_uses_second_backend_when_first_fails(monkeypatch):
    _backends(monkeypatch, "http://dead:11434|big,http://alive:11434|small")
    tried = []

    async def fake_post(url, model, messages, tools, fmt=""):
        tried.append((url, model))
        if "dead" in url:
            raise ConnectionError("boom")
        return {"content": "hello from " + model}

    monkeypatch.setattr(llm, "_post_chat", fake_post)
    msg = asyncio.run(llm._chat([{"role": "user", "content": "hi"}], None))
    assert msg["content"] == "hello from small"
    assert tried == [("http://dead:11434", "big"), ("http://alive:11434", "small")]


def test_raises_when_every_backend_fails(monkeypatch):
    _backends(monkeypatch, "http://a:11434|m1,http://b:11434|m2")

    async def fake_post(url, model, messages, tools, fmt=""):
        raise ConnectionError("nope")

    monkeypatch.setattr(llm, "_post_chat", fake_post)
    with pytest.raises(llm.NoBackendAvailable) as e:
        asyncio.run(llm._chat([], None))
    assert "http://a:11434" in str(e.value) and "http://b:11434" in str(e.value)


def test_model_override_applies_to_every_backend(monkeypatch):
    _backends(monkeypatch, "http://dead:11434|big,http://alive:11434|small")
    seen = []

    async def fake_post(url, model, messages, tools, fmt=""):
        seen.append(model)
        if "dead" in url:
            raise ConnectionError("boom")
        return {"content": "ok"}

    monkeypatch.setattr(llm, "_post_chat", fake_post)
    asyncio.run(llm._chat([], None, model_override="coder:7b"))
    assert seen == ["coder:7b", "coder:7b"]


def test_model_override_falls_back_to_backend_default(monkeypatch):
    """A persona's preferred model is tried everywhere first; a backend that
    lacks it (404) still answers on its own default rather than failing."""
    _backends(monkeypatch, "http://gpu:11434|big,http://pi:11434|small")
    seen = []

    async def fake_post(url, model, messages, tools, fmt=""):
        seen.append((url, model))
        if model == "llama3.1:8b":       # not pulled on either host here
            raise RuntimeError("404 model not found")
        return {"content": "ok from " + model}

    monkeypatch.setattr(llm, "_post_chat", fake_post)
    msg = asyncio.run(llm._chat([], None, model_override="llama3.1:8b"))
    assert msg["content"] == "ok from big"        # fell back to gpu's default
    assert seen == [("http://gpu:11434", "llama3.1:8b"),   # preferred, both hosts
                    ("http://pi:11434", "llama3.1:8b"),
                    ("http://gpu:11434", "big")]           # then defaults


def _http_error(url, status):
    import httpx
    req = httpx.Request("POST", url)
    return httpx.HTTPStatusError("boom", request=req, response=httpx.Response(status, request=req))


def test_chat_retries_same_backend_once_on_5xx(monkeypatch):
    """A crashed runner (GPU OOM → HTTP 500) is retried after a pause before failing over."""
    _backends(monkeypatch, "http://gpu:11434|big,http://pi:11434|small")
    monkeypatch.setattr(config, "LLM_RETRY_DELAY", 0)
    calls = []

    async def fake_post(url, model, messages, tools, fmt=""):
        calls.append((url, model))
        if len(calls) == 1:
            raise _http_error(url, 500)
        return {"content": "recovered on " + model}

    monkeypatch.setattr(llm, "_post_chat", fake_post)
    msg = asyncio.run(llm._chat([{"role": "user", "content": "hi"}], None))
    assert msg["content"] == "recovered on big"
    assert calls == [("http://gpu:11434", "big"), ("http://gpu:11434", "big")]


def test_chat_does_not_retry_4xx(monkeypatch):
    _backends(monkeypatch, "http://gpu:11434|big,http://pi:11434|small")
    calls = []

    async def fake_post(url, model, messages, tools, fmt=""):
        calls.append(url)
        if "gpu" in url:
            raise _http_error(url, 400)
        return {"content": "small"}

    monkeypatch.setattr(llm, "_post_chat", fake_post)
    msg = asyncio.run(llm._chat([{"role": "user", "content": "hi"}], None))
    assert msg["content"] == "small"
    assert calls == ["http://gpu:11434", "http://pi:11434"]


def test_chat_skips_backstop_for_oversized_requests(monkeypatch):
    """A research-sized context is not handed to the small backstop (it would only time out)."""
    _backends(monkeypatch, "http://gpu:11434|big,http://pi:11434|small")
    monkeypatch.setattr(config, "LLM_BACKSTOP_MAX_CHARS", 1000)
    calls = []

    async def fake_post(url, model, messages, tools, fmt=""):
        calls.append(url)
        raise ConnectionError("down")

    monkeypatch.setattr(llm, "_post_chat", fake_post)
    big = [{"role": "user", "content": "x" * 5000}]
    with pytest.raises(llm.NoBackendAvailable) as e:
        asyncio.run(llm._chat(big, None))
    assert calls == ["http://gpu:11434"]
    assert "skipped" in str(e.value) and "http://pi:11434" in str(e.value)


def test_backstop_fits_large_ha_lists_without_losing_small_results(monkeypatch):
    _backends(monkeypatch, "http://gpu:11434|big,http://pi:11434|small")
    monkeypatch.setattr(config, "LLM_BACKSTOP_MAX_CHARS", 24000)
    history = [{"role": "system", "content": "rules"}, {"role": "user", "content": "buttons?"},
               *({"role": "tool", "content": "x" * n} for n in (5188, 6686, 358, 12000)),
               {"role": "tool", "content": "offline"}]
    requests = []

    async def post(url, model, messages, tools, fmt=""):
        requests.append(messages)
        if model == "big":
            raise ConnectionError
        return {"content": "answered"}

    monkeypatch.setattr(llm, "_post_chat", post)
    asyncio.run(llm._chat(history, None))
    primary, fallback = requests
    assert len(primary[5]["content"]) == len(history[5]["content"]) == 12000
    assert sum(len(m["content"]) for m in fallback) <= 24000
    assert fallback[:2] == history[:2] and fallback[-1] == history[-1]
    assert "truncated" in fallback[5]["content"]


def test_chat_backstop_still_used_for_small_requests(monkeypatch):
    _backends(monkeypatch, "http://gpu:11434|big,http://pi:11434|small")
    monkeypatch.setattr(config, "LLM_BACKSTOP_MAX_CHARS", 1000)

    async def fake_post(url, model, messages, tools, fmt=""):
        if "gpu" in url:
            raise ConnectionError("down")
        return {"content": "small answered"}

    monkeypatch.setattr(llm, "_post_chat", fake_post)
    msg = asyncio.run(llm._chat([{"role": "user", "content": "short"}], None))
    assert msg["content"] == "small answered"


def test_run_agent_answers_from_gathered_results_when_rounds_run_out(monkeypatch):
    """Exhausting MAX_TOOL_ROUNDS asks for a best-effort answer instead of a canned refusal."""
    from famulus.plugins import Registry
    from famulus.plugins.base import BasePlugin, spec

    class Search(BasePlugin):
        name = "search"
        tools = [spec("web_search", "search", {"q": {"type": "string"}}, ["q"])]

        def execute(self, tool, args):
            return {"hits": [args["q"]]}

    reg = Registry([Search()])
    monkeypatch.setattr(config, "ROUTER_ENABLED", False)
    seen = []

    async def fake_chat(messages, tools, model_override="", fmt=""):
        seen.append(tools)
        if tools:  # keep asking for a new search every round
            n = len(seen)
            return {"role": "assistant", "content": "",
                    "tool_calls": [{"function": {"name": "web_search", "arguments": {"q": f"q{n}"}}}]}
        assert messages[-1]["role"] == "system" and "Answer the user now" in messages[-1]["content"]
        return {"role": "assistant", "content": "Here is what I found so far."}

    monkeypatch.setattr(llm, "_chat", fake_chat)
    history = []
    reply, pending = asyncio.run(llm.run_agent(reg, history, "Research crispr"))
    assert reply == "Here is what I found so far."
    assert pending is None
    assert len(seen) == llm.MAX_TOOL_ROUNDS + 1 and seen[-1] is None


def test_strip_tool_markup_removes_textual_and_truncated_calls():
    text = ("Lily isn't tagged.\n\n<tool_call>\n<function=photo_search>\n"
            "<parameter=people>\nLucia\n</par")
    assert llm._strip_tool_markup(text) == ("Lily isn't tagged.", True)
    assert llm._strip_tool_markup("plain answer") == ("plain answer", False)


def test_final_answer_uses_tool_message_when_model_tries_another_call(monkeypatch):
    """A 'final' tool result must not come back as 'let me try X instead' plus raw markup."""
    from famulus.plugins import Registry
    from famulus.plugins.base import BasePlugin, spec

    class Photos(BasePlugin):
        name = "photos"
        tools = [spec("photo_search", "find", {"people": {"type": "string"}}, [])]

        def execute(self, tool, args):
            return {"sent": 0, "final": True, "message": "Nobody named 'Rian' is tagged."}

    reg = Registry([Photos()])
    monkeypatch.setattr(config, "ROUTER_ENABLED", False)

    async def fake_chat(messages, tools, model_override="", fmt=""):
        if tools:
            return {"role": "assistant", "content": "", "tool_calls": [
                {"function": {"name": "photo_search", "arguments": {"people": "Rian"}}}]}
        return {"role": "assistant", "content": (
            "Let me try Lucia instead.\n<tool_call>\n<function=photo_search>\n<parameter=")}

    monkeypatch.setattr(llm, "_chat", fake_chat)
    reply, pending = asyncio.run(llm.run_agent(reg, [], "picture of me"))
    assert reply == "Nobody named 'Rian' is tagged." and pending is None

# ---- OpenAI-compatible backends (Strata) ----

def _openai(monkeypatch, handler, key=""):
    """Route _post_chat's HTTP through `handler`; the URL is marked OpenAI-style."""
    import httpx
    real = httpx.AsyncClient
    monkeypatch.setattr(config, "LLM_OPENAI_URLS", "http://strata:8080")
    monkeypatch.setattr(config, "LLM_OPENAI_KEY", key)
    monkeypatch.setattr(llm.httpx, "AsyncClient", lambda **kw: real(
        transport=httpx.MockTransport(handler), **kw))


def _ok(content="hi", tool_calls=None):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return {"choices": [{"message": msg}]}


def test_openai_request_shape_and_json_mode(monkeypatch):
    import httpx
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = __import__("json").loads(request.content)
        return httpx.Response(200, json=_ok('{"plugins": []}'))

    _openai(monkeypatch, handler, key="k3y")
    tools = [{"type": "function", "function": {"name": "t"}}]
    msg = asyncio.run(llm._post_chat("http://strata:8080", "qwen", [{"role": "user", "content": "x"}],
                                     tools, "json"))
    b = seen["body"]
    assert seen["url"] == "http://strata:8080/v1/chat/completions"
    assert seen["auth"] == "Bearer k3y"
    assert b["model"] == "qwen" and b["stream"] is False and b["tools"] == tools
    assert b["response_format"] == {"type": "json_object"}
    assert "think" not in b and "options" not in b and "keep_alive" not in b
    assert msg["content"] == '{"plugins": []}'


def test_openai_no_key_no_auth_header_and_no_tools_key(monkeypatch):
    import httpx
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = __import__("json").loads(request.content)
        return httpx.Response(200, json=_ok())

    _openai(monkeypatch, handler)
    asyncio.run(llm._post_chat("http://strata:8080", "m", [], None))
    assert seen["auth"] is None
    assert "tools" not in seen["body"] and "response_format" not in seen["body"]


def test_openai_tool_call_arguments_become_dict_and_history_roundtrips(monkeypatch):
    import httpx

    def handler(request):
        return httpx.Response(200, json=_ok(None, [{
            "id": "call_1", "type": "function",
            "function": {"name": "weather", "arguments": '{"city": "Utrecht"}'}}]))

    _openai(monkeypatch, handler)
    msg = asyncio.run(llm._post_chat("http://strata:8080", "m", [], [{"x": 1}]))
    call = msg["tool_calls"][0]
    assert call["function"] == {"name": "weather", "arguments": {"city": "Utrecht"}}
    assert msg["content"] == ""


def test_openai_outgoing_history_uses_json_string_arguments(monkeypatch):
    """Ollama-shaped history (dict arguments, tool results without ids) must be re-encoded."""
    import httpx
    seen = {}

    def handler(request):
        seen["body"] = __import__("json").loads(request.content)
        return httpx.Response(200, json=_ok())

    _openai(monkeypatch, handler)
    history = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "weather", "arguments": {"city": "Utrecht"}}}]},
        {"role": "tool", "content": "{}"},
    ]
    asyncio.run(llm._post_chat("http://strata:8080", "m", history, None))
    a, t = seen["body"]["messages"]
    call = a["tool_calls"][0]
    assert call["type"] == "function" and call["id"]
    assert call["function"]["arguments"] == '{"city": "Utrecht"}'
    assert t["tool_call_id"] == call["id"]
    assert history[0]["tool_calls"][0]["function"]["arguments"] == {"city": "Utrecht"}  # untouched


def test_openai_backend_failure_falls_back_to_ollama_backend(monkeypatch):
    import httpx
    _backends(monkeypatch, "http://strata:8080|qwen,http://pi:11434|small")
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if "strata" in str(request.url):
            raise httpx.ConnectError("down")
        return httpx.Response(200, json={"message": {"role": "assistant", "content": "pi"}})

    _openai(monkeypatch, handler)
    monkeypatch.setattr(llm.wol, "ensure_awake_async", lambda url: _true())
    msg = asyncio.run(llm._chat([{"role": "user", "content": "hi"}], None))
    assert msg["content"] == "pi"
    assert calls == ["http://strata:8080/v1/chat/completions", "http://pi:11434/api/chat"]


async def _true():
    return True


def test_default_is_ollama(monkeypatch):
    import httpx
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"message": {"content": "ok"}})

    _openai(monkeypatch, handler)
    monkeypatch.setattr(config, "LLM_OPENAI_URLS", "")
    asyncio.run(llm._post_chat("http://strata:8080", "m", [], None))
    assert seen["url"].endswith("/api/chat")


# ---- unfinished replies: announce-without-calling, textual calls, history ----

def _lookup_registry():
    from famulus.plugins import Registry
    from famulus.plugins.base import BasePlugin, spec

    class Lookup(BasePlugin):
        name = "lookup"  # not "arr": that domain is owner-only
        tools = [spec("arr_query", "look up", {"search": {"type": "string"}}, [])]

        def execute(self, tool, args):
            return {"items": [{"title": "Growing Up Fisher", "status": "downloading"}]}

    return Registry([Lookup()])


def _scripted(monkeypatch, replies):
    """_chat answers with `replies` in order; returns the list of histories it saw."""
    seen = []

    async def fake_chat(messages, tools, model_override="", fmt=""):
        seen.append([dict(m) for m in messages])
        return dict(replies[len(seen) - 1])

    monkeypatch.setattr(config, "ROUTER_ENABLED", False)
    monkeypatch.setattr(llm, "_chat", fake_chat)
    return seen


_CALL = {"role": "assistant", "content": "", "tool_calls": [
    {"function": {"name": "arr_query", "arguments": {"search": "fisher"}}}]}


@pytest.mark.parametrize("unfinished", [
    "Let me check the Sonarr history for Growing Up Fisher to see if it completed.",
    "Ik ga even kijken in Sonarr.",
    "Vou verificar no Sonarr.",
    "Checking.\n<tool_call>\n<function=arr_query>\n<parameter=search>\nfisher\n</par",
])
def test_reply_that_only_announces_a_lookup_is_sent_back_for_the_real_call(monkeypatch,
                                                                         unfinished):
    seen = _scripted(monkeypatch, [{"role": "assistant", "content": unfinished}, _CALL,
                                   {"role": "assistant", "content": "It is downloading."}])
    history = []
    reply, pending = asyncio.run(llm.run_agent(_lookup_registry(), history, "did it finish?"))
    assert reply == "It is downloading." and pending is None
    assert len(seen) == 3 and seen[1][-1]["role"] == "system"
    assert "<tool_call>" not in str(history)


def test_announcement_is_only_sent_back_once(monkeypatch):
    seen = _scripted(monkeypatch, [{"role": "assistant", "content": "Let me check that."}] * 2)
    reply, _ = asyncio.run(llm.run_agent(_lookup_registry(), [], "did it finish?"))
    assert reply == "Let me check that." and len(seen) == 2


def test_ordinary_answer_starting_with_let_me_is_not_sent_back(monkeypatch):
    seen = _scripted(monkeypatch, [{"role": "assistant",
                                    "content": "Let me know if you want another title."}])
    reply, _ = asyncio.run(llm.run_agent(_lookup_registry(), [], "thanks"))
    assert reply == "Let me know if you want another title." and len(seen) == 1


def test_history_keeps_the_reply_the_user_was_sent_when_rounds_run_out(monkeypatch):
    """The stored turn must not end in a dangling textual tool call the next turn resumes."""
    calls = [{"role": "assistant", "content": "", "tool_calls": [
        {"function": {"name": "arr_query", "arguments": {"search": f"q{i}"}}}]}
        for i in range(llm.MAX_TOOL_ROUNDS)]
    _scripted(monkeypatch, calls + [{"role": "assistant", "content": (
        "The search jumped ahead. Let me look.\n<tool_call>\n<function=arr_query>\n<par")}])
    history = []
    reply, _ = asyncio.run(llm.run_agent(_lookup_registry(), history, "why only one episode?"))
    assert reply == "The search jumped ahead. Let me look."
    assert history[-1] == {"role": "assistant", "content": reply}


def test_ollama_keep_alive_comes_from_config(monkeypatch):
    monkeypatch.setattr(config, "LLM_KEEP_ALIVE", "10m")
    monkeypatch.setattr(config, "LLM_OPENAI_URLS", "")
    sent = {}

    class FakeResp:
        def raise_for_status(self): pass
        def json(self): return {"message": {"role": "assistant", "content": "ok"}}

    class FakeClient:
        def __init__(self, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def post(self, url, json): sent.update(json); return FakeResp()

    monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)
    asyncio.run(llm._post_chat("http://gpu:11434", "m", [], None))
    assert sent["keep_alive"] == "10m"
