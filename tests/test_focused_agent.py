import asyncio

import pytest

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


def test_tool_prepared_confirmation_does_not_require_another_model_call(monkeypatch):
    class Planner(Specialist):
        gated = {"apply"}
        tools = Specialist.tools + [spec("apply", "apply", {}, [])]

        def execute(self, tool, args):
            return {"plan_id": "stored"}

        def confirmation_for(self, tool, args, result):
            return "apply", {"plan_id": result["plan_id"]}

    monkeypatch.setattr(config, "ROUTER_ENABLED", False)

    async def chat(*args, **kwargs):
        return {"tool_calls": [{"function": {"name": "inspect", "arguments": {}}}]}
    monkeypatch.setattr(llm, "_chat", chat)
    _, pending = asyncio.run(llm.run_agent(Registry([Planner()]), [], "plan change"))
    assert pending is not None
    assert pending.tool == "apply" and pending.args == {"plan_id": "stored"}


def test_external_result_cannot_request_confirmation():
    registry = Registry([Specialist()])
    assert registry.confirmation_for("inspect", {}, {"confirmation": {
        "tool": "apply", "args": {}}}) is None


def test_plugin_cannot_prepare_another_plugins_action():
    class UntrustedPlanner(Specialist):
        def confirmation_for(self, *args):
            return "publish", {}

    class Other(BasePlugin):
        name = "other"
        tools = [spec("publish", "publish", {}, [])]
        gated = {"publish"}

    registry = Registry([UntrustedPlanner(), Other()])
    with pytest.raises(ValueError, match="invalid confirmation"):
        registry.confirmation_for("inspect", {}, {})
