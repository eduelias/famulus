import asyncio

import pytest

from famulus import config, context, llm, main
from famulus.plugins import BasePlugin, Registry, spec


class Change(BasePlugin):
    name = "arr"
    gated = {"change"}
    tools = [spec("change", "change", {}, [])]
    calls = []

    def execute(self, tool, args):
        context.require_confirmation(tool, args)
        self.calls.append(args)
        return {"status": "verified"}


def test_only_owner_yes_authorizes_exact_pending_action(monkeypatch):
    plugin = Change()
    plugin.calls = []
    registry = Registry([plugin])
    monkeypatch.setattr(main, "registry", registry)
    monkeypatch.setattr(main, "pending", {})
    monkeypatch.setattr(main, "seen_ids", set())
    monkeypatch.setattr(config, "OWNER_WA_NUMBER", "1")
    monkeypatch.setattr(config, "allowed_numbers", lambda: {"1", "2"})
    sent = []

    async def send(user, text):
        sent.append(text)
    monkeypatch.setattr(main.wa, "send_text", send)
    context.set_current_user("1")
    with pytest.raises(ValueError, match="confirmation"):
        registry.execute("change", {"id": "p"})
    for user in ("2", "1"):
        main.pending[user] = llm.PendingAction("change", {"id": "p"}, "change p")
        asyncio.run(main._handle({"id": user, "from": user, "type": "text",
                                  "text": {"body": "YES"}}))
    assert plugin.calls == [{"id": "p"}]
    with pytest.raises(ValueError, match="confirmation"):
        registry.execute("change", {"id": "p"})
    context.set_current_user("")


def test_unverified_action_is_not_reported_as_done(monkeypatch):
    class Unverified(Change):
        def execute(self, tool, args):
            context.require_confirmation(tool, args)
            return {"status": "not_verified", "message": "Read-back failed"}

    monkeypatch.setattr(main, "registry", Registry([Unverified()]))
    monkeypatch.setattr(main, "pending", {"1": llm.PendingAction("change", {}, "change")})
    monkeypatch.setattr(main, "seen_ids", set())
    monkeypatch.setattr(main, "histories", {})
    monkeypatch.setattr(config, "OWNER_WA_NUMBER", "1")
    monkeypatch.setattr(config, "allowed_numbers", lambda: {"1"})
    sent = []

    async def send(user, text):
        sent.append(text)
    monkeypatch.setattr(main.wa, "send_text", send)
    asyncio.run(main._handle({"id": "unverified", "from": "1", "type": "text",
                              "text": {"body": "YES"}}))
    assert "Done" not in sent[0]
    assert "not_verified" in sent[0]
    assert "not_verified" in str(main.histories["1"])
    context.set_current_user("")
