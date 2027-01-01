import asyncio
import contextvars
import json
import time

import pytest

from famulus import config, context, main

OWNER = '31600000042'


@pytest.fixture
def snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(config, 'OWNER_WA_NUMBER', OWNER)
    monkeypatch.setattr(config, 'allowed_numbers', lambda: {OWNER, '123'})
    path = tmp_path / 'services.json'
    path.write_text(json.dumps({'checked': time.time(), 'groups': {
        'MEDIA': {'plex': 'OK', 'sonarr': 'WAIT'}, 'HOST': {'disk-root': 'FAIL'}}}))
    return path


@pytest.mark.parametrize('text', ["Give me status of du7 and it's services", '/services',
                                  'du7 status', 'Show my services'])
def test_owner_status_without_model(snapshot, monkeypatch, text):
    sent = []

    async def send(to, reply):
        sent.append(reply)

    monkeypatch.setattr(main.wa, 'send_text', send)
    monkeypatch.setattr(main.llm, 'run_agent', lambda *a: pytest.fail('model called'))
    asyncio.run(main._handle({'from': OWNER, 'id': text, 'type': 'text', 'text': {'body': text}}))
    reply, = sent
    assert '1/3' in reply and '🔴' in reply and '🟡' in reply
    assert reply.index('disk-root') < reply.index('sonarr') < reply.index('plex')


def run_tool(user=OWNER, **args):
    def run():
        context.set_current_user(user)
        return main.registry.execute('service_status', args)
    return contextvars.Context().run(run)


def test_owner_only_and_no_input(snapshot):
    with pytest.raises(ValueError):
        run_tool('123')
    with pytest.raises(ValueError):
        run_tool(path='../other')


def test_non_owner_cannot_trigger_dashboard(snapshot, monkeypatch):
    async def agent(*args):
        return 'ordinary reply', None

    sent = []

    async def send(to, text):
        sent.append(text)

    monkeypatch.setattr(main.llm, 'run_agent', agent)
    monkeypatch.setattr(config, 'LOG_CONVERSATIONS', False)
    monkeypatch.setattr(main.wa, 'send_text', send)
    monkeypatch.setattr(main, 'histories', {})
    asyncio.run(main._handle({'from': '123', 'id': 'guest-services', 'type': 'text',
                              'text': {'body': '/services'}}))
    assert sent == ['ordinary reply']


def test_health_and_staleness(snapshot):
    data = {'checked': time.time(), 'groups': {'MEDIA': {'plex': 'OK'}}}
    snapshot.write_text(json.dumps(data))
    assert '1/1 checks OK' in run_tool()
    data['checked'] -= 901
    snapshot.write_text(json.dumps(data))
    assert 'stale' in run_tool() and 'plex' not in run_tool()
    snapshot.unlink()
    assert 'unavailable' in run_tool()


@pytest.mark.parametrize('raw', [b'\xff', b' ' * 16385, b'{}', b'{',
                                 b'{"checked":1e30,"groups":{}}'])
def test_corrupt_snapshot(snapshot, raw):
    snapshot.write_bytes(raw)
    assert 'unavailable' in run_tool()


def test_invalid_state_cannot_become_a_healthy_report(snapshot):
    snapshot.write_text(json.dumps({'checked': time.time(), 'groups': {'MEDIA': {'plex': {}}}}))
    assert 'unavailable' in run_tool()
