import json
import os
from dataclasses import dataclass
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    """Read a BTP_-prefixed environment variable, falling back to a default."""
    return os.environ.get(f"BTP_{name}", default) or default


# Deployment identifiers are never hardcoded: set BTP_CHANNEL_ID, BTP_PAGE_ID,
# BTP_META_APP_ID, BTP_PUBLIC_URL and BTP_BOT_USERNAME in the environment
# (or export them in the systemd unit / shell profile) when using the pipeline.
CHANNEL_ID = _env("CHANNEL_ID")
PAGE_ID = _env("PAGE_ID")
META_APP_ID = _env("META_APP_ID")
PUBLIC_URL = _env("PUBLIC_URL")
BOT_USERNAME = _env("BOT_USERNAME")


@dataclass
class Config:
    root: Path
    bot_token: str
    owner_id: int
    page_token: str = ""
    facebook_api_page_id: str = ""
    graph_version: str = "v27.0"
    timezone: str = "America/New_York"
    publish_hour: int = 16
    review_chat_id: int = 0

    @property
    def target_chat_id(self) -> int:
        return self.review_chat_id or self.owner_id

    @property
    def state(self) -> Path:
        return self.root / "state"

    @property
    def credentials(self) -> Path:
        return self.root / ".secrets" / "youtube.json"

    @classmethod
    def load(cls, root: Path) -> "Config":
        path = root / ".secrets" / "config.json"
        if path.stat().st_mode & 0o077:
            raise ValueError("Private configuration must have permissions 600")
        cfg = cls(root=root, **json.loads(path.read_text()))
        if cfg.owner_id <= 0 or not cfg.bot_token:
            raise ValueError("Configure the Telegram owner ID and bot token first")
        return cfg


def private_json(path: Path, data: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(data, stream)
    temporary.chmod(0o600)
    temporary.replace(path)
