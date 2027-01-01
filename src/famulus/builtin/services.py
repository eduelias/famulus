"""Read a local watchdog snapshot without shell or Docker access."""
import json
import re
import time
from pathlib import Path

from .. import config, context
from ..plugins import BasePlugin, spec

STATUS_REQUEST = re.compile(
    r"(?:please )?(?:(?:give me|show me|show|check|what's|what is) (?:the )?)?"
    r"(?:/services|(?:status|health) of du7(?: and (?:its|it['’]s|the) services)?|"
    r"du7(?: services?)? (?:status|health)|(?:my |du7 )?services(?: status)?|service status)"
    r"[?.!]?", re.IGNORECASE)


class ServicesPlugin(BasePlugin):
    name = "services"
    router_hint = "du7 server health, watchdog, service status dashboard"
    tools = [spec("service_status", "Read the latest du7 watchdog checks by service.", {}, [])]

    def execute(self, tool: str, args: dict) -> str:
        if not config.is_owner(context.current_user()) or args != {}:
            raise ValueError("service_status requires the owner and no arguments")
        try:
            with (Path(config.DATA_DIR) / "services.json").open("rb") as f:
                raw = f.read(16385)
            if len(raw) > 16384:
                raise ValueError
            data = json.loads(raw)
            age = time.time() - data["checked"]
            groups = data["groups"]
            if not groups or not 0 <= age:
                raise ValueError
            if age >= 900:
                return f"⚠️ *du7 · stale report*\nLast check {int(age // 60)} min ago. Check watchdog-cron."
            icons = {"FAIL": "🔴", "WAIT": "🟡", "OK": "🟢"}
            sections = []
            total = healthy = 0
            for group, checks in groups.items():
                if not checks or not re.fullmatch(r"[A-Za-z0-9 &-]+", group):
                    raise ValueError
                buckets = {state: [] for state in icons}
                for name, state in checks.items():
                    if not re.fullmatch(r"[a-zA-Z0-9_.-]+", name):
                        raise ValueError
                    buckets[state].append(name)
                rows = [icons[s] + " " + " · ".join(names) for s, names in buckets.items() if names]
                ok = len(buckets["OK"])
                total += len(checks)
                healthy += ok
                rank = 0 if buckets["FAIL"] else 1 if buckets["WAIT"] else 2
                sections.append((rank, f"*{group} · {ok}/{len(checks)}*\n" + "\n".join(rows)))
            title = f"*du7 · {healthy}/{total} checks OK*\nChecked {int(age // 60)} min ago"
            if healthy < total:
                title += "\n🔴 Failed · 🟡 Awaiting recheck"
            report = "\n\n".join([title, *(text for _, text in sorted(sections))])
            if len(report) > 4000:
                raise ValueError
            return report
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
            return "⚠️ du7 status unavailable. Check the watchdog snapshot."
