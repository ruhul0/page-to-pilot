import hashlib
import json
import shutil
import sqlite3
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import Config


def fingerprint(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class Queue:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        cfg.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(cfg.state / "queue.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL,
                media TEXT NOT NULL, sha256 TEXT NOT NULL, metadata TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'new', message_id INTEGER,
                approved_by INTEGER, publish_at TEXT, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS deliveries (
                job_id TEXT NOT NULL, platform TEXT NOT NULL, state TEXT NOT NULL,
                receipt TEXT, PRIMARY KEY(job_id, platform)
            );
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)
        self.db.commit()

    def get(self, job_id: str):
        return self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()

    def enqueue(self, video: Path, metadata: dict) -> str:
        video = video.resolve(strict=True)
        ffprobe = shutil.which("ffprobe") or str(self.cfg.root / "renderer/node_modules/ffprobe-static/bin/linux/x64/ffprobe")
        probe = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration:stream=codec_type",
             "-of", "json", str(video)], capture_output=True, text=True, check=True,
        )
        info = json.loads(probe.stdout)
        if not 0 < float(info["format"]["duration"]) < 600:
            raise ValueError("Video must be shorter than ten minutes")
        if not {"video", "audio"}.issubset({s["codec_type"] for s in info["streams"]}):
            raise ValueError("Video must contain picture and audio")
        if not 0 < len(metadata.get("title", "")) <= 100:
            raise ValueError("Title must contain 1–100 characters")
        if len(metadata.get("description", "")) > 4500:
            raise ValueError("Description must be at most 4500 characters")
        job_id = uuid.uuid4().hex[:16]
        folder = self.cfg.state / "media" / job_id
        folder.mkdir(parents=True)
        destination = folder / "video.mp4"
        shutil.copyfile(video, destination)
        destination.chmod(0o400)
        with self.db:
            self.db.execute(
                "INSERT INTO jobs(id,title,description,media,sha256,metadata,created_at,state) VALUES(?,?,?,?,?,?,?,?)",
                (job_id, metadata["title"], metadata.get("description", ""), str(destination),
                 fingerprint(destination), json.dumps(metadata), datetime.now(timezone.utc).isoformat(),
                 "review" if metadata.get("posting_policy") else "new"),
            )
        return job_id

    def decide(self, job_id: str, owner: int, action: str, message_id: int) -> bool:
        if owner != self.cfg.owner_id or action not in ("approve", "reject"):
            return False
        self.db.execute("BEGIN IMMEDIATE")
        try:
            job = self.get(job_id)
            if not job or job["state"] not in ("review", "accepted") or job["message_id"] != message_id:
                self.db.rollback()
                return False
            if fingerprint(Path(job["media"])) != job["sha256"]:
                raise ValueError("Reviewed media changed; enqueue a new review")
            policy = json.loads(job["metadata"]).get("posting_policy")
            slot = self.next_slot(policy) if action == "approve" else None
            self.db.execute(
                "UPDATE jobs SET state=?, approved_by=?, publish_at=? WHERE id=?",
                ("approved" if action == "approve" else "rejected", owner, slot, job_id),
            )
            if action == "approve":
                for platform in (policy.get("platforms", []) if policy else ("youtube", "facebook")):
                    self.db.execute("INSERT INTO deliveries VALUES(?,?, 'pending',NULL)", (job_id, platform))
            self.db.commit()
            return True
        except Exception:
            self.db.rollback()
            raise

    def next_slot(self, policy=None) -> str:
        now = datetime.now(timezone.utc)
        zone = ZoneInfo(policy["timezone"] if policy else self.cfg.timezone)
        hour = int(policy["hour"]) if policy else self.cfg.publish_hour
        minute = int(policy.get("minute", 0)) if policy else 0
        days = policy.get("weekdays", list(range(7))) if policy else list(range(7))
        if not days or any(type(d) is not int or d not in range(7) for d in days):
            raise ValueError("Invalid posting weekdays")
        slot = now.astimezone(zone).replace(hour=hour, minute=minute, second=0, microsecond=0)
        used = {r[0] for r in self.db.execute("SELECT publish_at FROM jobs WHERE publish_at IS NOT NULL")}
        while slot.weekday() not in days or slot.astimezone(timezone.utc) < now + timedelta(hours=2) or slot.astimezone(timezone.utc).isoformat() in used:
            slot += timedelta(days=1)
        return slot.astimezone(timezone.utc).isoformat()

    def setting(self, key: str, default: str = "0") -> str:
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def save_setting(self, key: str, value: str) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, value))
