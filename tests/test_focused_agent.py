import asyncio

from famulus import access, config, context, llm
from famulus.plugins import BasePlugin, Registry, spec


class Specialist(BasePlugin):
    name = "specialist"
    persona = "Diagnose using evidence; verify the result."
    tools = [spec("inspect", "inspect", {}, [])]

    def context(self, user, history=None):
        return "Existing context"


def test_single_allowed_domain_gets_persona_without_router(monkeypatch):
    monkeypatch.setattr(access, "allowed_plugins", lambda *a: {"specialist"})
    monkeypatch.setattr(config, "ROUTER_MIN_TOOLS", 18)
    seen = []

    async def chat(messages, tools=None, model_override="", fmt=""):
        assert not fmt
        seen.append(messages[0]["content"])
        return {"content": "ok"}
    monkeypatch.setattr(llm, "_chat", chat)
    asyncio.run(llm.run_agent(Registry([Specialist()]), [], "inspect"))
    assert "Diagnose using evidence" in seen[0]
    assert "Existing context" in seen[0]


def test_explicit_smalltalk_omits_tools_even_after_specialist(monkeypatch):
    monkeypatch.setattr(access, "allowed_plugins", lambda *a: {"specialist"})
    monkeypatch.setattr(config, "ROUTER_MIN_TOOLS", 0)
    monkeypatch.setattr(config, "ROUTER_ENABLED", True)
    monkeypatch.setattr(context, "current_user", lambda: "smalltalk-test")
    llm._last_primary["smalltalk-test"] = "specialist"

    async def chat(messages, tools=None, model_override="", fmt=""):
        if fmt:
            return {"content": '{"plugins": []}'}
        assert not tools
        assert "Diagnose using evidence" not in messages[0]["content"]
        return {"content": "hello"}
    monkeypatch.setattr(llm, "_chat", chat)
    reply, pending = asyncio.run(llm.run_agent(Registry([Specialist()]), [], "hello"))
    assert reply == "hello" and pending is None
