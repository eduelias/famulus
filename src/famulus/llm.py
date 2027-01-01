"""Agent loop: Ollama chat with tool calling, over one or more backends.

Backends are tried in order, so a small always-on model (e.g. on the machine
running famulus) can answer when the fast GPU box is asleep or unreachable. A GPU
box listed in WOL_HOSTS is woken first (famulus.wol) and only skipped when it
does not come up in time.
Gated tools interrupt the loop and return a PendingAction; the caller asks the
owner for confirmation and executes later.
"""
import asyncio
import json
import logging
import re
from dataclasses import dataclass

import httpx

from . import access, config, context, wol
from .plugins import Registry

MAX_TOOL_ROUNDS = 6
log = logging.getLogger("famulus")

# last routed primary domain per user, so a conversation stays with its active
# specialist across short follow-ups (reset on process restart — harmless).
_last_primary: dict[str, str] = {}
# (url, model) of the backend that gave the last successful reply, for the owner's status check
last_answered: tuple[str, str] | None = None


# Qwen-family models sometimes write a tool call as plain text (often cut off) when
# no tools are offered or Ollama's parser misses it; that markup must never reach WhatsApp
_TOOL_MARKUP = re.compile(r"<tool_call>.*?(?:</tool_call>|\Z)|<function=.*?(?:</function>|\Z)",
                          re.DOTALL)


def _strip_tool_markup(text: str) -> tuple[str, bool]:
    """(text without textual tool calls, whether any were found)."""
    cleaned = _TOOL_MARKUP.sub("", text or "").strip()
    found = cleaned != (text or "").strip()
    if found:
        log.warning("stripped a textual tool call from the model's reply")
    return cleaned, found


# "Let me check…" with no tool call: the user gets a promise and nothing after it.
# shortcut: a short en/nl/pt opening-phrase match; replace with a classifier call if it misfires
_ANNOUNCES = re.compile(
    r"\W*(let me|i['’]?ll|i will|i['’]?m going to|ik ga|ik zal|laat me|even|vou|deixa eu|"
    r"deixe-me)\b.{0,60}?\b(check|look|search|find out|verify|inspect|kijk|zoek|nakijk|"
    r"control|verific|olhar|buscar|procur|checar|conferir)", re.IGNORECASE | re.DOTALL)


class NoBackendAvailable(RuntimeError):
    """Every configured LLM backend failed to respond."""


@dataclass
class PendingAction:
    tool: str
    args: dict
    description: str


_THINK = re.compile(r"<think>.*?(?:</think>|\Z)", re.DOTALL)


def _to_openai_messages(messages: list[dict]) -> list[dict]:
    """Ollama-shaped history -> OpenAI: JSON-string arguments, call ids, tool_call_id."""
    out, pending = [], []
    for n, m in enumerate(messages):
        m = dict(m)
        if m.get("tool_calls"):
            calls = []
            for i, c in enumerate(m["tool_calls"]):
                fn = dict(c["function"])
                if not isinstance(fn.get("arguments"), str):
                    fn["arguments"] = json.dumps(fn.get("arguments") or {})
                cid = c.get("id") or f"call_{n}_{i}"
                calls.append({"id": cid, "type": "function", "function": fn})
                pending.append(cid)
            m["tool_calls"] = calls
            m["content"] = m.get("content") or ""
        elif m.get("role") == "tool" and pending and "tool_call_id" not in m:
            m["tool_call_id"] = pending.pop(0)
        out.append(m)
    return out


async def _post_openai(url: str, model: str, messages: list[dict],
                       tools: list[dict] | None, fmt: str, limits: httpx.Timeout) -> dict:
    # num_ctx and keep_alive have no equivalent here: the server fixes them at start-up
    body = {"model": model, "messages": _to_openai_messages(messages), "stream": False,
            "chat_template_kwargs": {"enable_thinking": False},
            **({"tools": tools} if tools else {}),
            **({"response_format": {"type": "json_object"}} if fmt == "json" else {})}
    headers = {"Authorization": f"Bearer {config.LLM_OPENAI_KEY}"} if config.LLM_OPENAI_KEY else {}
    async with httpx.AsyncClient(timeout=limits) as client:
        r = await client.post(f"{url}/v1/chat/completions", json=body, headers=headers)
        r.raise_for_status()
        msg = r.json()["choices"][0]["message"]
    out = {"role": "assistant", "content": _THINK.sub("", msg.get("content") or "").strip()}
    if msg.get("tool_calls"):
        out["tool_calls"] = [
            {"id": c.get("id"), "function": {"name": c["function"]["name"],
             "arguments": json.loads(c["function"].get("arguments") or "{}")
             if isinstance(c["function"].get("arguments"), str)
             else c["function"].get("arguments") or {}}}
            for c in msg["tool_calls"]]
    return out


async def _post_chat(url: str, model: str, messages: list[dict],
                     tools: list[dict] | None, fmt: str = "") -> dict:
    # short connect timeout so failover is fast when a host is asleep and
    # silently drops packets (a refused port fails instantly; a dropped one
    # would otherwise hang for the full read timeout)
    limits = httpx.Timeout(config.LLM_TIMEOUT, connect=config.LLM_CONNECT_TIMEOUT)
    if config.is_openai_backend(url):
        return await _post_openai(url, model, messages, tools, fmt, limits)
    async with httpx.AsyncClient(timeout=limits) as client:
        r = await client.post(
            f"{url}/api/chat",
            json={"model": model, "messages": messages, "stream": False,
                  "think": False, "keep_alive": config.LLM_KEEP_ALIVE,
                  "options": {"num_ctx": config.LLM_NUM_CTX},
                  **({"tools": tools} if tools else {}),
                  **({"format": fmt} if fmt else {})},
        )
        r.raise_for_status()
        return r.json()["message"]


def _fit_backstop(messages, size, limit):
    """Share the remaining budget between tool results, preserving small ones first."""
    if not limit or size <= limit:
        return messages
    results = sorted((len(m['content']), i) for i, m in enumerate(messages)
                     if m.get('role') == 'tool' and isinstance(m.get('content'), str))
    budget = limit - size + sum(n for n, _ in results)
    marker = '… [tool result truncated]'
    fitted = messages.copy()
    for j, (n, i) in enumerate(results):
        cap = budget // (len(results) - j)
        if n > cap:
            if cap <= len(marker):
                return None
            fitted[i] = dict(messages[i], content=messages[i]['content'][:cap-len(marker)] + marker)
        budget -= min(n, cap)
    return fitted if budget >= 0 else None


async def _chat(messages: list[dict], tools: list[dict] | None,
                model_override: str = "", fmt: str = "") -> dict:
    """Try each backend in order; return the first successful reply.

    With a ``model_override`` (a persona's preferred model) it's tried on every
    backend first, then we fall back to each backend's own default model — so the
    preferred model is used where it exists but a host that lacks it (e.g. the
    small always-on backstop) still answers instead of failing the whole turn."""
    errors = []
    global last_answered
    backends = config.llm_backends()
    size = sum(len(str(m.get("content") or "")) for m in messages)
    # first pass: the preferred model everywhere; second pass: backend defaults
    passes = [model_override, ""] if model_override else [""]
    tried: set[tuple[str, str]] = set()
    for pref in passes:
        for i, (url, model) in enumerate(backends):
            m = pref or model
            if (url, m) in tried:
                continue
            tried.add((url, m))
            request = _fit_backstop(messages, size, config.LLM_BACKSTOP_MAX_CHARS) if i else messages
            if request is None:
                # don't hand a research-sized context to the small backstop: it would only
                # burn LLM_TIMEOUT and fail anyway, delaying the error the owner sees
                errors.append(f"{url} ({m}): skipped, {size} chars is too large for a backstop")
                log.warning("LLM backend %s model %s skipped — request too large (%d chars)",
                            url, m, size)
                continue
            if not await wol.ensure_awake_async(url):
                # the host sleeps and WOL_HOSTS knows it: the magic packet went out, but
                # the service did not come up in time — fall back as if it were down
                errors.append(f"{url} ({m}): asleep, did not wake")
                log.warning("LLM backend %s is asleep and did not wake — trying next", url)
                continue
            try:
                msg = await _post_chat(url, m, request, tools, fmt)
                last_answered = (url, m)
                return msg
            except httpx.HTTPStatusError as e:
                if e.response.status_code >= 500:
                    # server-side crash (runner died, GPU OOM): Ollama reloads the model by
                    # itself, so one short pause and a retry usually gets the answer
                    log.warning("LLM backend %s model %s returned HTTP %d — retrying once",
                                url, m, e.response.status_code)
                    await asyncio.sleep(config.LLM_RETRY_DELAY)
                    try:
                        msg = await _post_chat(url, m, request, tools, fmt)
                        last_answered = (url, m)
                        return msg
                    except Exception as e2:
                        e = e2
                errors.append(f"{url} ({m}): {type(e).__name__}")
                log.warning("LLM backend %s model %s failed (%s) — trying next",
                            url, m, type(e).__name__)
            except Exception as e:  # connect error, timeout, 404 model missing, ...
                errors.append(f"{url} ({m}): {type(e).__name__}")
                log.warning("LLM backend %s model %s failed (%s) — trying next",
                            url, m, type(e).__name__)
    raise NoBackendAvailable("; ".join(errors))


_ROUTER_SYS = (
    "You are a router for an ongoing conversation. Given capability categories (each "
    "with its tool names), the recent conversation, and a new message, decide which "
    "categories the NEW message needs. Return JSON exactly as "
    '{"plugins": ["name", ...]} where each name is a CATEGORY name — the identifier '
    'before the colon (e.g. "tutor", "torrent"), NOT an individual tool name.\n'
    "CONTINUITY MATTERS: if a 'current specialist' is given and the new message is a "
    "short reply or a follow-up that continues that ongoing topic (e.g. 'ja', 'waarom?', "
    "a question about the current lesson), KEEP the current specialist first. Switch to a "
    "different category only when the new message clearly changes topic to it. Use an "
    "empty list only for pure small talk that needs no tools.")


def recent_context(history: list[dict], turns: int = 4) -> str:
    """The last few user/assistant lines (text only), oldest→newest, for the router."""
    lines = []
    for m in history:
        if m.get("role") in ("user", "assistant"):
            txt = m.get("content")
            if isinstance(txt, str) and txt.strip():
                lines.append(f"{m['role']}: {' '.join(txt.split())[:200]}")
    return "\n".join(lines[-turns:])


async def _route(registry: Registry, user_text: str, allowed: set[str] | None = None,
                 recent: str = "", current_primary: str = "") -> list[str] | None:
    """Ordered relevant plugins (first = primary), or None to use all tools.

    `allowed` restricts routing to the plugins the current user may use; `recent`
    and `current_primary` give the router conversation context so short follow-ups
    stay with the active specialist instead of mis-routing."""
    catalog = registry.plugin_catalog()
    if allowed is not None:
        catalog = {k: v for k, v in catalog.items() if k in allowed}
    if not catalog:
        return None
    menu = "\n".join(
        f"- {name}"
        + (f" ({registry.hint_of(name)})" if registry.hint_of(name) else "")
        + f": {', '.join(tools[:10])}"
        for name, tools in catalog.items())
    ctx = ""
    if recent:
        ctx += f"Recent conversation (oldest→newest):\n{recent}\n"
    if current_primary:
        ctx += f"Current active specialist: {current_primary}\n"
    user = (f"Categories (name: its tools):\n{menu}\n\n{ctx}\n"
            f"New message: {user_text!r}\n\nReturn the JSON now.")
    try:
        msg = await _chat([{"role": "system", "content": _ROUTER_SYS},
                           {"role": "user", "content": user}], tools=None, fmt="json")
        data = json.loads(msg.get("content") or "{}")
    except Exception as e:
        log.warning("router failed (%s) — using all tools", type(e).__name__)
        return None
    names = data.get("plugins") if isinstance(data, dict) else data
    if not isinstance(names, list):
        return None
    if not names:
        return []  # an explicit no-tools decision is not a router failure
    if not all(isinstance(n, str) for n in names):
        return None
    # small models often return tool names instead of the category — resolve
    # either form back to the owning plugin. Preserve order: the first is the
    # primary domain (drives the persona), the rest add their tools.
    tool_to_plugin = {t: name for name, tools in catalog.items() for t in tools}
    chosen: list[str] = []
    for n in names:
        plug = n if n in catalog else tool_to_plugin.get(n)
        if plug and plug not in chosen:
            chosen.append(plug)
    return chosen or None


def _wants_coder(text: str) -> bool:
    return bool(config.MODEL_CODER) and text.lower().startswith(("code:", "/code"))


async def _final_answer(history: list[dict], model_override: str, result: dict) -> str:
    """Let the model phrase a final tool result in the user's language, with no
    tools offered so the turn cannot continue; fall back to the tool's message."""
    history.append({"role": "system", "content": (
        "That tool result is final for this request. Tell the user what it says, "
        "in their language, briefly. Do not offer to do things you cannot do.")})
    msg = await _chat(history, tools=None, model_override=model_override)
    history.append(msg)
    text, tried_tool = _strip_tool_markup(msg.get("content") or "")
    # a model still trying to call a tool here wraps the result in "let me try X
    # instead…" that will never happen — the tool's own message is the honest answer
    if tried_tool or not text:
        text = str(result.get("message", ""))
    msg["content"] = text  # history holds what the user was sent
    return text


async def run_agent(registry: Registry, history: list[dict],
                    user_text: str) -> tuple[str, PendingAction | None]:
    """Returns (reply_text, pending_action_or_None). history is mutated in place."""
    if _wants_coder(user_text):
        history.append({"role": "user", "content": user_text})
        msg = await _chat(history, tools=None, model_override=config.MODEL_CODER)
        history.append(msg)
        return msg.get("content", ""), None

    # Access control: restrict to the domains this user may use, so a restricted
    # user's model never even sees tools outside their grants.
    user = context.current_user()
    allowed = access.allowed_plugins(user, registry.plugins.keys())
    tools = registry.tools_for(allowed)

    # Persona routing: the pre-read picks the domains this message needs (ordered,
    # first = primary), narrows the tools, AND sets the responding persona +
    # injects that persona's memory. It's given the recent conversation + the
    # active specialist so a short follow-up ('ja', 'waarom?') stays in the same
    # persona instead of mis-routing. Falls back to the plain assistant + the
    # user's full allowed toolset when routing is off/small/unsure.
    primary = ""
    if config.ROUTER_ENABLED and len(tools) > config.ROUTER_MIN_TOOLS:
        was = _last_primary.get(user, "")
        chosen = await _route(registry, user_text, allowed,
                              recent=recent_context(history),
                              current_primary=was if was in allowed else "")
        sel = [p for p in (chosen or []) if p in allowed]
        if chosen is None and was in allowed:
            sel = [was]  # sticky: keep the active specialist on an ambiguous turn
        if sel:
            primary = sel[0]
            narrowed = registry.tools_for(set(sel))
            if narrowed:
                tools = narrowed
            _last_primary[user] = primary
            log.info("router: primary=%s (was %s) tools=%d/%d", primary, was or "-",
                     len(tools), len(registry.tools_for(allowed)))
        elif chosen == []:
            tools = []
            _last_primary.pop(user, None)
    elif len(allowed) == 1:
        primary = next(iter(allowed))

    # compose this turn's system prompt: safety base + primary persona + its memory,
    # and answer on the persona's preferred model if it declares one.
    import datetime as _dt
    sys = config.SYSTEM_PROMPT + _dt.datetime.now().astimezone().strftime(
        "\n\nToday is %A, %Y-%m-%d.")
    model_override = ""
    if primary:
        persona = registry.persona_of(primary)
        ctx = registry.context_of(primary, user, history)  # history: start vs continue
        model_override = registry.model_of(primary)
        if persona:
            sys += "\n\n# Active specialist\n" + persona
        if ctx:
            sys += "\n\n# Context for this conversation\n" + ctx
        if model_override:
            log.info("router: primary=%s using model %s", primary, model_override)
    if history and history[0].get("role") == "system":
        history[0]["content"] = sys
    else:
        history.insert(0, {"role": "system", "content": sys})

    history.append({"role": "user", "content": user_text})
    seen_calls: set[str] = set()
    sent_back = False
    for _ in range(MAX_TOOL_ROUNDS):
        msg = await _chat(history, tools=tools, model_override=model_override)
        history.append(msg)
        calls = msg.get("tool_calls") or []
        if not calls:
            text, tried_tool = _strip_tool_markup(msg.get("content", ""))
            msg["content"] = text  # history holds what the user was sent, never raw markup
            unfinished = tried_tool or (len(text) < 300 and _ANNOUNCES.match(text))
            if tools and unfinished and not sent_back:
                sent_back = True  # once: a model that cannot call the tool must not loop
                history.append({"role": "system", "content": (
                    "You announced a lookup but made no tool call, so nothing was checked. "
                    "Make the tool call now, or answer with what you already know.")})
                continue
            return text, None
        for call in calls:
            name = call["function"]["name"]
            args = call["function"]["arguments"]
            if isinstance(args, str):
                args = json.loads(args or "{}")
            # anti-loop: a model retrying the exact same call won't get new data —
            # tell it to answer with what it already has instead of burning rounds.
            sig = name + json.dumps(args, sort_keys=True, default=str)
            if sig in seen_calls:
                history.append({"role": "tool", "content": json.dumps({
                    "error": "You already made this exact call and have its result. "
                             "Do not call it again — answer the user now using the "
                             "previous result."})})
                continue
            seen_calls.add(sig)
            if registry.is_gated(name, args):
                return "", PendingAction(name, args, registry.describe(name, args))
            try:
                result = registry.execute(name, args)
            except Exception as e:  # surface tool errors to the model
                result = {"error": str(e)}
            history.append({"role": "tool",
                            "content": json.dumps(result, default=str)[:12000]})
            confirmation = registry.confirmation_for(name, args, result)
            if confirmation:
                target, values = confirmation
                return "", PendingAction(target, values, registry.describe(target, values))
            if isinstance(result, dict) and result.get("final"):
                # the tool says this request is settled (e.g. "nobody by that name"):
                # small models ignore "don't call again" in the payload and improvise
                # a second, wrong search — so end the turn here, tools withheld.
                return await _final_answer(history, model_override, result), None
    # Out of tool rounds. A canned refusal throws away everything the tools already
    # fetched (the owner reads it as "never answered"), so ask for a best-effort answer
    # from the gathered results instead — with tools withheld so the loop must end.
    history.append({"role": "system", "content": (
        "You have used all tool calls available for this message. Answer the user now, "
        "as completely as you can, from the results you already have. Briefly say what "
        "you could not verify.")})
    msg = await _chat(history, tools=None, model_override=model_override)
    history.append(msg)
    msg["content"] = (_strip_tool_markup(msg.get("content") or "")[0] or
                      "I hit my tool-call limit for one message — try narrowing the request.")
    return msg["content"], None
