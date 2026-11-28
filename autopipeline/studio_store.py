"""Versioned workspace configuration and an encrypted application credential vault."""

import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from cryptography.fernet import Fernet

from .config import PUBLIC_URL
PROVIDERS = {"claude", "codex", "agy"}
ROLE_NAMES = {"writer", "reviewer", "sound"}


class Store:
    def __init__(self, root):
        self.root = Path(root)
        folder = self.root / "state/studio"
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / "platform.sqlite3"
        with self.db() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS records(kind TEXT,id TEXT,body TEXT,version INTEGER,
                    updated REAL,PRIMARY KEY(kind,id));
                CREATE TABLE IF NOT EXISTS secrets(id TEXT PRIMARY KEY,value BLOB);
                CREATE TABLE IF NOT EXISTS oauth(state TEXT PRIMARY KEY,user_id INTEGER,created REAL,used INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,at REAL,actor INTEGER,action TEXT,target TEXT);
            """)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def prepare_key(root):
        path = Path(root) / ".secrets/studio-vault.key"
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return
        with os.fdopen(fd, "wb") as stream:
            stream.write(Fernet.generate_key())

    def cipher(self):
        return Fernet((self.root / ".secrets/studio-vault.key").read_bytes())

    def secret(self, ident, value=None, delete=False):
        with self.db() as db:
            if delete:
                db.execute("DELETE FROM secrets WHERE id=?", (ident,))
                return None
            if value is not None:
                encrypted = self.cipher().encrypt(json.dumps(value).encode())
                db.execute("INSERT OR REPLACE INTO secrets VALUES(?,?)", (ident, encrypted))
                return None
            row = db.execute("SELECT value FROM secrets WHERE id=?", (ident,)).fetchone()
        return json.loads(self.cipher().decrypt(row[0])) if row else None

    def get(self, kind, ident, default=None):
        with self.db() as db:
            row = db.execute(
                "SELECT body,version,updated FROM records WHERE kind=? AND id=?", (kind, ident)
            ).fetchone()
        return json.loads(row[0]) | {"id": ident, "version": row[1], "updated": row[2]} if row else default

    def all(self, kind):
        with self.db() as db:
            rows = db.execute(
                "SELECT id,body,version,updated FROM records WHERE kind=? ORDER BY updated DESC", (kind,)
            ).fetchall()
        return [json.loads(r[1]) | {"id": r[0], "version": r[2], "updated": r[3]} for r in rows]

    def put(self, kind, ident, body, expected=None):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", ident):
            raise ValueError("Invalid record ID")
        data = {k: v for k, v in body.items() if k not in {"id", "version", "updated"}}
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT version FROM records WHERE kind=? AND id=?", (kind, ident)).fetchone()
            version = row[0] if row else 0
            if expected is not None and version != expected:
                raise ValueError("This item changed. Reload before saving.")
            db.execute(
                "INSERT OR REPLACE INTO records VALUES(?,?,?,?,?)",
                (kind, ident, json.dumps(data), version + 1, time.time()),
            )
        return self.get(kind, ident)

    def remove(self, kind, ident):
        with self.db() as db:
            db.execute("DELETE FROM records WHERE kind=? AND id=?", (kind, ident))

    def event(self, actor, action, target):
        with self.db() as db:
            db.execute(
                "INSERT INTO events(at,actor,action,target) VALUES(?,?,?,?)",
                (time.time(), actor, action, str(target)[:160]),
            )

    def events(self):
        with self.db() as db:
            return [
                dict(r)
                for r in db.execute("SELECT at,actor,action,target FROM events ORDER BY id DESC LIMIT 50")
            ]


def new_id(prefix):
    return prefix + "-" + uuid.uuid4().hex[:12]


def sync_builtin_catalog(root):
    """Expose the shipped skills and audio catalog in Studio's registry.

    These assets predate the web package installer, so they exist on disk but did
    not previously appear in the Packages screen or role skill selectors.
    """
    root = Path(root)
    store = Store(root)
    skill_paths = {
        "skill-director": root / "vendor/stickman-video-director/skills/directing-stickman-videos/SKILL.md",
        "skill-novel": root / "vendor/novel-writing/novel-writing/SKILL.md",
    }
    for ident, path in skill_paths.items():
        if path.exists() and not store.get("skills", ident):
            store.put("skills", ident, {"name": path.parent.name.replace("-", " ").title(),
                                        "text": path.read_text()[:50000], "origin": "Built into Studio",
                                        "base_rel": str(path.parent.relative_to(root)), "enabled": True})
    library = root / "vendor/stickman-video-director/skills/directing-stickman-videos/assets/b-audio-library"
    if (library / "catalog.json").exists() and not store.get("libraries", "builtin"):
        catalog = json.loads((library / "catalog.json").read_text())
        store.put("libraries", "builtin", {"name": "Stickman Director audio library",
                                            "origin": "Built into Studio", "base_rel": str(library.relative_to(root)),
                                            "assets": len(catalog.get("assets", [])), "enabled": True})


def public_platform(root, admin=False):
    sync_builtin_catalog(root)
    store = Store(root)
    data = {
        "roles": store.all("roles"),
        "skills": store.all("skills"),
        "libraries": store.all("libraries"),
        "pipelines": store.all("pipelines"),
        "profiles": store.all("profiles"),
        "google": store.all("google"),
        "providers": store.all("providers"),
    }
    if admin:
        data["events"] = store.events()
        data["google_client"] = bool(store.get("config", "google-client"))
        data["google_redirect"] = PUBLIC_URL + "/oauth/google/callback"
    data["facebook"] = store.all("facebook")
    return data


def save_profile(root, data):
    """Save a channel or reusable genre profile with bounded episode lengths."""
    store = Store(root)
    kind = data.get("kind")
    if kind not in {"channel", "genre"}:
        raise ValueError("Choose channel or genre profile")
    name = str(data.get("name", "")).strip()
    if not 2 <= len(name) <= 100:
        raise ValueError("Enter a profile name between 2 and 100 characters")
    try:
        minimum, maximum = int(data.get("min_minutes", 1)), int(data.get("max_minutes", 8))
    except (TypeError, ValueError):
        raise ValueError("Episode limits must be whole minutes") from None
    if not 1 <= minimum <= maximum <= 60:
        raise ValueError("Episode limits must be between 1 and 60 minutes")
    row = {"kind": kind, "name": name, "channel_id": str(data.get("channel_id", "")).strip(),
           "parent_id": data.get("parent_id") or None, "genre": str(data.get("genre", "")).strip(),
           "audience": str(data.get("audience", "")).strip(), "language": str(data.get("language", "English")).strip(),
           "visual_style": str(data.get("visual_style", "")).strip(), "narration": str(data.get("narration", "")).strip(),
           "audio_preference": str(data.get("audio_preference", "")).strip(),
           "min_minutes": minimum, "max_minutes": maximum, "enabled": bool(data.get("enabled", True))}
    if kind == "genre" and row["parent_id"] and not store.get("profiles", row["parent_id"]):
        raise ValueError("Parent channel profile not found")
    ident = data.get("id") or new_id("profile")
    # The oldest channel is the default home for content created before channels existed.
    old = store.get("profiles", ident, {}) if data.get("id") else {}
    row["created"] = old.get("created", 0 if old else time.time())
    return store.put("profiles", ident, row, data.get("version"))


def save_role(root, data):
    role = data.get("role")
    if role not in ROLE_NAMES or data.get("provider") not in PROVIDERS:
        raise ValueError("Choose a supported production role and subscription provider")
    model = str(data.get("model", "auto")).strip() or "auto"
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,99}", model):
        raise ValueError("Invalid model ID")
    store = Store(root)
    skills = data.get("skills", [])
    if not isinstance(skills, list) or len(skills) > 12:
        raise ValueError("Choose up to 12 skills per role")
    for ident in skills:
        if not isinstance(ident, str) or not store.get("skills", ident):
            raise ValueError("Selected skill is no longer installed")
    return store.put(
        "roles",
        role,
        {
            "provider": data["provider"],
            "model": model,
            "skills": skills,
            "fallback": bool(data.get("fallback", True)),
        },
        data.get("version"),
    )


def role_context(root, role):
    store = Store(root)
    assignment = store.get("roles", role, {})
    pieces = []
    for ident in assignment.get("skills", []):
        skill = store.get("skills", ident)
        if not skill or not skill.get("enabled", True):
            continue
        text = skill.get("text", "")
        if text:
            pieces.append("\n# ADDITIONAL SKILL: " + skill["name"] + "\n" + text[:24000])
    return assignment, "\n".join(pieces)[:75000]
