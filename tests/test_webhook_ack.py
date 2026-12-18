"""Meta must get its 200 at once; a slow model answer may not hold the webhook open."""
import asyncio
import json

from famulus import main as fmain


class _Request:
    headers = {}

    def __init__(self, *texts):
        self._raw = json.dumps({"entry": [{"changes": [{"value": {"messages": [
            {"id": f"wamid.ack-{t}", "from": "31600000042", "type": "text",
             "text": {"body": t}} for t in texts]}}]}]}).encode()

    async def body(self):
        return self._raw


def test_webhook_is_acknowledged_before_the_turn_finishes(monkeypatch):
    events, release = [], asyncio.Event()

    async def slow_handle(msg, name=""):
        events.append("start " + msg["text"]["body"])
        await release.wait()
        events.append("done " + msg["text"]["body"])

    monkeypatch.setattr(fmain, "_signature_ok", lambda raw, sig: True)
    monkeypatch.setattr(fmain, "_handle", slow_handle)

    async def scenario():
        assert await fmain.receive(_Request("one", "two")) == {"status": "ok"}
        await asyncio.sleep(0)
        answered_early = "done one" not in events
        release.set()
        await asyncio.gather(*fmain._turns)
        return answered_early

    assert asyncio.run(scenario())
    # one sender's messages are answered one after the other, in the order they came
    assert events == ["start one", "done one", "start two", "done two"]
