"""Who is the bot talking to *right now*.

famulus handles one WhatsApp sender at a time, but plugins receive only their
tool arguments — not the sender. This exposes the current sender to plugins
(and to per-user state) without threading it through every ``execute`` call, via
a context variable set for the duration of handling one message.

asyncio copies the context per task, and ``asyncio.to_thread`` copies it into
the worker thread, so a value set in ``_handle`` is visible to synchronous tool
execution and document handlers for that message — and isolated from other
concurrently-handled messages.
"""
from __future__ import annotations

import contextvars
import json
from contextlib import contextmanager

_current_user: contextvars.ContextVar[str] = contextvars.ContextVar(
    "famulus_current_user", default="")


def set_current_user(number: str) -> None:
    _current_user.set(number or "")


def current_user() -> str:
    """The E.164 (no '+') number of the sender being handled, or '' outside a
    request (e.g. cron/CLI)."""
    return _current_user.get()


_confirmation = contextvars.ContextVar("famulus_confirmation", default=None)


@contextmanager
def confirmed_action(tool: str, args: dict):
    """Called only by the authenticated owner's YES handler, never from model output."""
    from . import config
    if not current_user() or not config.is_owner(current_user()):
        raise ValueError("owner confirmation required")
    token = _confirmation.set((current_user(), tool, json.dumps(args, sort_keys=True)))
    try:
        yield
    finally:
        _confirmation.reset(token)


def require_confirmation(tool: str, args: dict) -> None:
    from . import config
    expected = (current_user(), tool, json.dumps(args, sort_keys=True))
    if not config.is_owner(current_user()) or _confirmation.get() != expected:
        raise ValueError("fresh owner confirmation required for this exact action")
