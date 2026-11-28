"""Record AI provider usage/rate limits so Studio can show them."""
import json
import re
import time
from pathlib import Path

LIMIT = re.compile(r"usage limit|rate limit|ratelimit|quota|5-hour limit|too many requests|429|limit reached", re.I)
PROVIDERS = {"claude": "Claude", "agy": "Antigravity", "codex": "ChatGPT / Codex"}


def _path(root) -> Path:
    return Path(root) / "state/studio/provider_limits.json"


def note(root, provider: str, text: str) -> bool:
    """Record a limit if the text names one. Returns True when recorded."""
    if not provider or not LIMIT.search(text or ""):
        return False
    p = _path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(p.read_text()) if p.exists() else {}
    match = re.search(r"Resets in\s+(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", text or "", re.I)
    delay = sum(int(value or 0) * scale for value, scale in zip(match.groups(), (3600, 60, 1))) if match else 0
    data[provider] = {"at": time.time(), "message": (text or "")[:240], "until": time.time() + delay if delay else 0}
    p.write_text(json.dumps(data))
    return True


def active(root, max_age: int = 6 * 3600) -> dict:
    """Limits recorded in the last max_age seconds, with display names."""
    p = _path(root)
    if not p.exists():
        return {}
    now = time.time()
    data = json.loads(p.read_text())
    return {k: {**v, "name": PROVIDERS.get(k, k)} for k, v in data.items() if now - v.get("at", 0) < max_age or v.get("until", 0) > now}
