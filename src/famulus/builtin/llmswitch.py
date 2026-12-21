"""Owner-only: see which LLM backend answers, and put another configured one first.

The choice is limited to the backends in LLM_BACKENDS: the model can pick one of them by
model name or kind ("ollama", "openai"), never supply a URL. The rest of the chain stays
behind it as failover. The choice persists in DATA_DIR (config.LLM_PREFER_FILE).
"""
from .. import config, context
from ..plugins import BasePlugin, spec


def _kind(url: str) -> str:
    return "openai" if config.is_openai_backend(url) else "ollama"


class LlmSwitchPlugin(BasePlugin):
    name = "llm"
    router_hint = ("which AI model or server answers (Strata, Ollama, Ornith, Qwen): show it, "
                   "or switch to another one")
    tools = [
        spec("llm_backend",
             "Show which AI backends (model servers) this assistant can use and which one "
             "answered last; with `use`, make that backend answer from now on (the others stay "
             "as fallback). Call it without `use` first if unsure of the names. Supported "
             "feature for the owner: call it, don't refuse.",
             {"use": {"type": "string", "description":
                      "a model name from the list, 'ollama' or 'openai' (an OpenAI-compatible "
                      "server such as Strata) for the first backend of that kind, or "
                      "'default' for the configured order"}},
             []),
    ]

    def execute(self, tool: str, args: dict) -> object:
        if not config.is_owner(context.current_user()):
            raise ValueError("only the owner can change the AI backend")
        from .. import llm
        backends = config.configured_backends()
        use = str(args.get("use") or "").strip().lower()
        if "use" in args:
            if use == "default":
                config.set_preferred_backend(None)
            else:
                hit = next((b for b in backends if b[1].lower() == use), None) or next(
                    (b for b in backends if _kind(b[0]) == use), None)
                if not hit:
                    raise ValueError("no such backend; choose one of: " + ", ".join(
                        [m for _, m in backends] + ["ollama", "openai", "default"]))
                config.set_preferred_backend(hit)
        order = config.llm_backends()
        last = llm.last_answered[1] if llm.last_answered else ""
        return {"backends": [{"model": m, "kind": _kind(u), "host": u.split("//")[-1],
                              "first": i == 0} for i, (u, m) in enumerate(order)],
                "last_answered": last,
                "message": f"{order[0][1]} ({_kind(order[0][0])}) answers first now"
                           + ("." if "use" in args else f"; the last reply came from {last or '?'}.")}
