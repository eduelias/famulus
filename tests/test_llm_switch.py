"""The owner can move one configured LLM backend to the front of the chain at runtime."""
import asyncio
import json

import pytest

from famulus import access, config, context, llm
from famulus.builtin.llmswitch import LlmSwitchPlugin

OWNER, OTHER = "31600000001", "31600000002"
CHAIN = ("http://gpu:8080|qwen4-balanced,http://gpu:11434|ornith-1.5:9b,"
         "http://pi:11434|qwen3:1.7b")


@pytest.fixture
def chain(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LLM_BACKENDS", CHAIN)
    monkeypatch.setattr(config, "LLM_OPENAI_URLS", "http://gpu:8080")
    monkeypatch.setattr(config, "OWNER_WA_NUMBER", OWNER)
    monkeypatch.setattr(config, "LLM_PREFER_FILE", str(tmp_path / "llm_backend.json"))
    context.set_current_user(OWNER)
    return tmp_path / "llm_backend.json"


def urls():
    return [u for u, _ in config.llm_backends()]


def test_default_order_is_the_configured_chain(chain):
    assert urls() == ["http://gpu:8080", "http://gpu:11434", "http://pi:11434"]


def test_use_ollama_moves_the_first_ollama_backend_to_the_front(chain):
    out = LlmSwitchPlugin().execute("llm_backend", {"use": "ollama"})
    assert urls() == ["http://gpu:11434", "http://gpu:8080", "http://pi:11434"]
    assert "ornith-1.5:9b" in out["message"]
    # persisted: survives a restart because the order is read from the file each time
    assert json.loads(chain.read_text()) == {"prefer": "http://gpu:11434|ornith-1.5:9b"}


def test_use_by_model_name_and_back_to_default(chain):
    p = LlmSwitchPlugin()
    p.execute("llm_backend", {"use": "qwen3:1.7b"})
    assert urls()[0] == "http://pi:11434"
    p.execute("llm_backend", {"use": "default"})
    assert urls() == ["http://gpu:8080", "http://gpu:11434", "http://pi:11434"]


@pytest.mark.parametrize("bad", ["http://evil:11434", "http://gpu:11434|evil", "llama", "",
                                 "x" * 5000])
def test_only_configured_backends_can_be_chosen(chain, bad):
    with pytest.raises(ValueError):
        LlmSwitchPlugin().execute("llm_backend", {"use": bad} if bad else {"use": " "})
    assert not chain.exists()
    assert urls()[0] == "http://gpu:8080"


def test_a_preference_no_longer_in_the_chain_is_ignored(chain):
    chain.write_text(json.dumps({"prefer": "http://gone:11434|old"}))
    assert urls() == ["http://gpu:8080", "http://gpu:11434", "http://pi:11434"]
    chain.write_text("not json")
    assert urls()[0] == "http://gpu:8080"


def test_status_lists_choices_and_what_answered_last(chain, monkeypatch):
    monkeypatch.setattr(llm, "last_answered", ("http://gpu:8080", "qwen4-balanced"))
    out = LlmSwitchPlugin().execute("llm_backend", {})
    assert [b["model"] for b in out["backends"]] == ["qwen4-balanced", "ornith-1.5:9b",
                                                       "qwen3:1.7b"]
    assert out["backends"][0]["kind"] == "openai"
    assert out["last_answered"] == "qwen4-balanced"


def test_non_owner_cannot_switch(chain):
    context.set_current_user(OTHER)
    with pytest.raises(ValueError):
        LlmSwitchPlugin().execute("llm_backend", {"use": "ollama"})
    assert not chain.exists()


def test_llm_domain_is_owner_only():
    assert "llm" in access.OWNER_ONLY


def test_chat_follows_the_preference_and_records_who_answered(chain, monkeypatch):
    tried = []

    async def fake_post(url, model, messages, tools, fmt=""):
        tried.append(url)
        return {"content": "ok"}

    monkeypatch.setattr(llm, "_post_chat", fake_post)
    monkeypatch.setattr(llm.wol, "ensure_awake_async", lambda url: asyncio.sleep(0, True))
    LlmSwitchPlugin().execute("llm_backend", {"use": "ollama"})
    asyncio.run(llm._chat([{"role": "user", "content": "hi"}], None))
    assert tried == ["http://gpu:11434"]
    assert llm.last_answered == ("http://gpu:11434", "ornith-1.5:9b")
