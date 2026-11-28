"""Validated Studio commands. Web writes an inbox; only the host worker executes it."""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

RULE_FILES = {"DIRECTION.md", "ADAPT_PROMPT.md", "SOUND_PROMPT.md"}
DEFAULTS = {
    "writer": "agy",
    "writer_model": "gemini-4-neon-high",
    "writer_fallback": True,
    "claude_writer_model": "sonnet",
    "claude_reviewer_model": "opus",
    "reviewer": "claude",
    "reviewer_model": "claude-opus-5-5-high",
    "reviewer_fallback": True,
    "voice_engine": "nano",
    "send_threshold": 7.0,
    "max_audit_rounds": 3,
    "max_pending_reviews": 1,
    "paused": False,
    "look": "a4",
    "min_available_ram_mb": 3200,
    "torch_threads": 4,
    "supervisor": True,
    "audio_library": "builtin",
    "audio_online": False,
}
ACTIONS = {
    "provider_start", "provider_refresh", "provider_disconnect", "package_install", "package_remove",
    "google_exchange", "google_disconnect", "destination_check", "drive_import", "publish_approve", "retry_blocked", "pipeline_remove", "publish_refresh", "publish_prepare",
    "improve_rules",
    "settings",
    "rules",
    "import",
    "adapt",
    "rebuild",
    "keep_fixing",
    "audit",
    "feedback",
    "accept",
    "reject",
    "archive_episode",
    "delete_episode",
    "archive_book",
    "delete_book",
    "series_plan",
    "series_script_save",
    "series_script_audit",
    "series_script_fix",
    "series_approve",
    "series_continue",
    "series_write_all",
    "build_run",
    "series_auto_plan",
    "series_translate",
    "series_translate_revise",
    "series_story_edit",
    "series_stop_fixing",
    "skill_improve",
}
ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}\Z")
# Long CPU work runs in its own worker so scripts, audits, deletes and sign-ins never wait hours behind a render.
BUILD_ACTIONS = {"build_run", "audit"}
# Claude audits and Antigravity fixes run beside script writing: separate lane, separate worker.
REVIEW_ACTIONS = {"series_script_audit", "series_script_fix"}


def lane(action):
    return "build" if action in BUILD_ACTIONS else "review" if action in REVIEW_ACTIONS else "studio"
# Created only by the server after its own checks; never accepted from the browser.
INTERNAL_ACTIONS = {"build_run"}


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def atomic_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2))
    tmp.replace(path)


def studio_dir(root):
    return Path(root) / "state" / "studio"


def settings(root):
    return DEFAULTS | read_json(Path(root) / "production/producer.json", {})


def safe_child(parent, ident):
    if not isinstance(ident, str) or not ID.fullmatch(ident):
        raise ValueError("Invalid item ID")
    parent = Path(parent).resolve()
    p = parent / ident
    if p.is_symlink() or p.resolve().parent != parent:
        raise ValueError("Invalid item path")
    return p


def validate_settings(data):
    out = {}
    enums = {
        "writer": {"agy", "claude"},
        "reviewer": {"claude", "agy"},
        "voice_engine": {"nano", "chatterbox", "hybrid", "audio8"},
        "look": {"a4", "b4"},
    }
    bounds = {
        "send_threshold": (7.0, 10),
        "max_audit_rounds": (1, 8),
        "max_pending_reviews": (1, 3),
        "torch_threads": (1, 4),
        "min_available_ram_mb": (3200, 16000),
    }
    for k, v in data.items():
        if k not in DEFAULTS:
            raise ValueError("Unknown setting: " + k)
        if k in enums:
            if v not in enums[k]:
                raise ValueError("Invalid " + k)
        elif k in bounds:
            lo, hi = bounds[k]
            if isinstance(v, bool) or not isinstance(v, (float, int)) or not lo <= v <= hi:
                raise ValueError(f"{k} must be between {lo} and {hi}")
            if k != "send_threshold" and int(v) != v:
                raise ValueError(k + " must be a whole number")
        elif k == "audio_library":
            if not isinstance(v, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", v):
                raise ValueError("Invalid audio library ID")
        elif k.endswith("_model"):
            if not isinstance(v, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,99}", v):
                raise ValueError("Invalid model name")
        elif type(v) is not bool:
            raise ValueError(k + " must be true or false")
        if k == "supervisor" and not v:
            raise ValueError("The production audit must stay enabled")
        out[k] = v
    return out


def submit(root, action, data, actor=None, internal=False):
    if action not in ACTIONS or not isinstance(data, dict) or (action in INTERNAL_ACTIONS and not internal):
        raise ValueError("Unknown action")
    if actor is not None:
        from .studio_auth import authorize
        authorize(actor, action)
    if action == "settings":
        validate_settings(data)
    if action == "skill_improve" and not 5 <= len(str(data.get("text", "")).strip()) <= 4000:
        raise ValueError("Describe the change in 5–4,000 characters")
    if action in {"rules", "improve_rules"}:
        if data.get("file") not in RULE_FILES or not 20 <= len(data.get("text", "")) <= 50000:
            raise ValueError("Choose a rule file and enter 20–50,000 characters")
    if action not in {"settings", "rules", "improve_rules", "provider_refresh", "package_install", "drive_import"}:
        safe_child(Path(root), data.get("id", ""))
    if action.startswith("delete_") and data.get("confirm") != data.get("id"):
        raise ValueError("Type the item ID to confirm permanent deletion")
    if action == "feedback" and not 3 <= len(data.get("text", "").strip()) <= 4000:
        raise ValueError("Enter feedback between 3 and 4,000 characters")
    d = studio_dir(root) / "jobs"
    d.mkdir(parents=True, exist_ok=True)
    if len([p for p in d.glob("*.json") if read_json(p, {}).get("status") in {"pending", "running"}]) >= 30:
        raise ValueError("Too many queued actions. Wait for current work to finish.")
    for p in d.glob("*.json"):
        previous = read_json(p, {})
        if (
            previous.get("status") in {"pending", "running"}
            and previous.get("action") == action
            and previous.get("data") == data
        ):
            return previous
    ident = uuid.uuid4().hex
    job = {"id": ident, "action": action, "data": data, "status": "pending", "created": time.time(), "actor": actor}
    atomic_json(d / (ident + ".json"), job)
    return job


def jobs(root):
    rows = [read_json(p, {}) for p in (studio_dir(root) / "jobs").glob("*.json")]
    return [
        {k: x.get(k) for k in ("id", "action", "status", "created", "updated", "message", "item", "progress", "progress_at", "lanes")}
        | {"target": (x.get("data") or {}).get("id"), "part": (x.get("data") or {}).get("part"), "provider": (x.get("data") or {}).get("provider")}
        for x in sorted(rows, key=lambda j: j.get("created", 0), reverse=True)[:40]
    ]


CURRENT_JOB = None


def safe_job_error(exc):
    """Expose useful worker failures without leaking command output or credentials."""
    text = str(exc).strip()
    if not text:
        return f"Action failed ({type(exc).__name__}). Check the Studio worker log."
    text = re.sub(r"https?://\S+", "[redacted URL]", text)
    text = re.sub(r"(?i)(token|secret|password|authorization|cookie)\s*[:=]\s*[^\s|]+", r"\1=[redacted]", text)
    return text[:500]


import threading as _threading

_LANE = _threading.local()
_LANES = {}
_REPORT_LOCK = _threading.Lock()


def set_lane(label):
    """Tag progress reports from this thread with a label, e.g. one episode of a parallel batch."""
    _LANE.label = label


def clear_lanes():
    with _REPORT_LOCK:
        _LANES.clear()


def report(message):
    """Show what the running job is doing right now (best effort; never fails the job)."""
    path = CURRENT_JOB
    if not path:
        return
    try:
        with _REPORT_LOCK:
            label = getattr(_LANE, "label", None)
            now = time.time()
            if label:
                old = _LANES.get(label)
                step = str(message)[:160]
                _LANES[label] = {"label": label, "step": step,
                                 "since": old["since"] if old and old["step"] == step else now}
            job = read_json(path, {})
            if job.get("status") == "running":
                lanes = [_LANES[k] for k in sorted(_LANES)]
                text = "\n".join(f"{x['label']}: {x['step']}" for x in lanes) if lanes else str(message)
                job.update(progress=text[:800], progress_at=now, lanes=lanes)
                atomic_json(path, job)
    except Exception:
        pass


def series_view(root, d):
    plan = read_json(d / "series.json", None)
    if plan and plan.get("auto") and plan.get("stage") == "stories_ready":
        from .studio_series import story_preview
        try:
            plan["previews"] = story_preview(root, plan)
        except Exception:
            plan["previews"] = []
    return plan


def books(root):
    rows = []
    for d in sorted((Path(root) / "books").iterdir()) if (Path(root) / "books").exists() else []:
        if not d.is_dir() or d.name.startswith("."):
            continue
        meta = read_json(d / "book.json", {})
        if meta.get("archived"):
            continue
        rows.append(
            {
                "id": d.name,
                "title": meta.get("title", d.name.replace("-", " ").title()),
                "pages": meta.get("pages"),
                "status": meta.get("status", "ready"),
                "characters": meta.get("characters"),
                "pdf": (d / "source.pdf").exists(),
                "chapters": len(list(d.glob("story_*.txt"))),
                "created": meta.get("created"),
                "error": meta.get("error"),
                "preview": meta.get("preview", ""),
                "channel": meta.get("channel"),
                "plan": series_view(root, d),
            }
        )
    return rows


class Busy(Exception):
    pass


class RetryLater(Busy):
    def __init__(self, message, retry_at):
        super().__init__(message)
        self.retry_at = retry_at


@contextlib.contextmanager
def production_lock(root):
    p = Path(root) / "state/producer.lock"
    p.parent.mkdir(exist_ok=True, parents=True)
    with p.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy("Waiting for the current production to finish") from None
        yield


def episode_jobs(root, episode):
    from .config import Config
    from .queue import Queue

    q = Queue(Config.load(root))
    q.db.execute("BEGIN IMMEDIATE")
    rows = [
        dict(r)
        for r in q.db.execute("SELECT * FROM jobs")
        if read_json_string(r["metadata"]).get("episode") == episode
    ]
    return q, rows


def read_json_string(text):
    try:
        return json.loads(text or "{}")
    except ValueError:
        return {}


def retire_episode(root, episode, permanent=False):
    d = safe_child(root / "production", episode)
    if not re.fullmatch(r"story-[0-9]+", episode) or not d.is_dir():
        raise ValueError("Episode not found")
    q, rows = episode_jobs(root, episode)
    try:
        if any(r["state"] in {"approved", "sending"} for r in rows):
            raise ValueError("This episode has approved uploads or an active delivery. Reconcile it first.")
        for r in rows:
            if permanent:
                media = safe_child(root / "state/media", r["id"])
                if media.exists():
                    shutil.rmtree(media)
            q.db.execute("UPDATE jobs SET state='deleted' WHERE id=?", (r["id"],))
        q.db.commit()
        if permanent:
            shutil.rmtree(d)
        else:
            st = read_json(d / "state.json", {})
            atomic_json(d / "state.json", st | {"status": "skipped", "archived": True})
    finally:
        q.db.close()


def import_book(root, data):
    from pypdf import PdfReader

    ident = data["id"]
    src = safe_child(studio_dir(root) / "uploads", ident).with_suffix(".pdf")
    if not src.exists() or src.stat().st_size > 50 * 1024 * 1024:
        raise ValueError("PDF not found or exceeds 50 MB")
    dest = safe_child(root / "books", ident)
    dest.mkdir(parents=True, exist_ok=True)
    meta = {
        "id": ident,
        "title": str(data.get("title") or "Untitled book")[:150],
        "created": time.time(),
        "status": "extracting",
    }
    atomic_json(dest / "book.json", meta)
    shutil.move(src, dest / "source.pdf")
    try:
        reader = PdfReader(dest / "source.pdf")
        if reader.is_encrypted:
            raise ValueError("Upload an unlocked PDF")
        if len(reader.pages) > 1500:
            raise ValueError("PDFs may contain at most 1,500 pages")
        pages = []
        for i, page in enumerate(reader.pages):
            pages.append({"page": i + 1, "text": page.extract_text() or ""})
            if sum(len(p["text"]) for p in pages) > 5_000_000:
                raise ValueError("PDF text exceeds the 5 million character limit")
        text = "\n\n".join(p["text"] for p in pages)
        meta.update(pages=len(pages), characters=len(text), preview=text[:1200], status="ready")
        if len(text.strip()) < 100:
            meta.update(
                status="needs_ocr", error="This PDF has no usable text layer. Upload a searchable/OCR PDF."
            )
        (dest / "source.txt").write_text(text)
        atomic_json(dest / "pages.json", pages)
        atomic_json(dest / "book.json", meta)
        return f"Imported {len(pages)} pages. " + (meta.get("error") or "Ready to create an episode.")
    except Exception as exc:
        atomic_json(dest / "book.json", meta | {"status": "failed", "error": str(exc)[:200]})
        raise


def adapt_book(root, data):
    from .adapt import adapt
    from .studio_store import Store

    d = safe_child(root / "books", data["id"])
    meta = read_json(d / "book.json", {})
    pages = read_json(d / "pages.json", [])
    chapter = data.get("chapter")
    legacy_source = None
    if chapter is not None:
        chapter = int(chapter)
        if not 1 <= chapter <= 999:
            raise ValueError("Choose a valid story number")
        source_file = d / f"story_{chapter:02d}.txt"
        if not source_file.exists():
            raise ValueError("Source story not found")
        legacy_source = source_file.read_text()
        pages = [{"page": 1, "text": legacy_source}]
        meta = meta or {"title": d.name.title(), "status": "ready"}
    if meta.get("status") != "ready" or not pages:
        raise ValueError("Import a searchable PDF before creating an episode")
    first, last = int(data.get("first", 1)), int(data.get("last", len(pages)))
    minutes = float(data.get("minutes", 5))
    profiles = Store(root).all("profiles")
    profile = Store(root).get("profiles", data.get("profile_id", ""), {}) if data.get("profile_id") else next((p for p in profiles if p.get("kind") == "channel" and p.get("enabled", True)), {})
    if profile:
        if not profile.get("enabled", True):
            raise ValueError("This profile is disabled")
        if not profile.get("min_minutes", 1) <= minutes <= profile.get("max_minutes", 8):
            raise ValueError(f"Choose a length from {profile['min_minutes']}–{profile['max_minutes']} minutes for this profile")
    if not (1 <= first <= last <= len(pages)) or not 1 <= minutes <= 60:
        raise ValueError("Choose a valid page range and a length from 1–8 minutes")
    source = "\n\n".join(p["text"] for p in pages[first - 1 : last])
    if len(source.strip()) < 100:
        raise ValueError("The selected pages have too little text")
    if len(source.encode()) > 95000:
        raise ValueError("This page range is too long for the writer. Select fewer pages.")
    used = [int(p.name[6:]) for p in (root / "production").glob("story-*") if p.name[6:].isdigit()]
    number = max(used, default=0) + 1
    ep = root / "production" / f"story-{number:02d}"
    ep.mkdir(parents=True)
    atomic_json(ep / "book.json", {"id": data["id"], "first": first, "last": last})
    # Park drafts until a deliberate Build action; cron must never render a partial script.
    atomic_json(ep / "state.json", {"status": "skipped", "draft": True})
    source_path = ep / "source.txt"
    source_path.write_text(source)
    try:
        adapt(root, source_path, ep, number, minutes, None)
    except Exception:
        atomic_json(
            ep / "state.json",
            {
                "status": "failed",
                "draft": True,
                "error": "Script writing failed. Check Activity, then create another draft or remove this one.",
            },
        )
        raise
    return "Script ready: " + ep.name + ". Open Episodes to build it."


def execute(root, action, data):
    root = Path(root)
    if action in {"provider_start", "provider_disconnect", "provider_refresh"}:
        from .studio_connections import start, refresh
        if action == "provider_refresh":
            return refresh(root, data.get("id"))
        if action == "provider_disconnect":
            from .studio_store import Store
            if any(r.get("provider") == data["id"] for r in Store(root).all("roles")):
                raise ValueError("Reassign roles using this provider before disconnecting it")
        ident = start(root, data["id"], data.get("_actor"), action == "provider_disconnect")
        return {"message": "Official sign-in session started. Open Connections to finish.", "item": ident}
    if action in {"package_install", "package_remove"}:
        from .studio_packages import install, remove
        with production_lock(root):
            return install(root, data) if action == "package_install" else remove(root, data)
    if action == "destination_check":
        from .studio_google import refresh_destinations
        return refresh_destinations(root, data["id"])
    if action == "google_exchange":
        from .studio_google import exchange
        return exchange(root, data["id"])
    if action == "google_disconnect":
        from .studio_google import disconnect
        return disconnect(root, data["id"])
    if action == "drive_import":
        from .studio_google import drive_import
        return drive_import(root, data)
    if action == "publish_prepare":
        from .studio_pipelines import prepare_review
        return prepare_review(root, data["id"])
    if action == "publish_refresh":
        from .studio_pipelines import refresh_review
        return refresh_review(root, data["id"])
    if action == "publish_approve":
        if data.get("confirm") != "PUBLISH":
            raise ValueError("Type PUBLISH to authorize public scheduling")
        from .studio_pipelines import approve
        return approve(root, data["id"])
    if action == "retry_blocked":
        q, rows = episode_jobs(root, data["id"])
        try:
            q.db.execute("""UPDATE deliveries SET state='pending' WHERE state='blocked' AND job_id=(
                SELECT id FROM jobs WHERE state='approved' AND json_extract(metadata,'$.episode')=?
                ORDER BY created_at DESC LIMIT 1)""", (data["id"],))
            q.db.commit()
        finally:
            q.db.close()
        return "Blocked preflight checks will be retried. Uncertain uploads are never retried."
    if action == "pipeline_remove":
        from .studio_store import Store
        Store(root).remove("pipelines", data["id"])
        return "Pipeline removed. Existing scheduled videos are unchanged."
    if action == "settings":
        updates = validate_settings({k: v for k, v in data.items() if k != "_actor"})
        if updates.get("audio_library", "builtin") != "builtin":
            from .studio_store import Store
            if not Store(root).get("libraries", updates["audio_library"]):
                raise ValueError("Select an installed audio library")
        atomic_json(root / "production/producer.json", settings(root) | updates)
        return "Settings saved. Changes apply to the next AI call or build."
    if action == "skill_improve":
        from .studio_store import Store
        from .supervisor import ask_reviewer

        skill = Store(root).get("skills", data["id"])
        if not skill:
            raise ValueError("Skill not found")
        report("Claude is drafting an improved version of the skill")
        prompt = (
            "You maintain an instruction skill (a Markdown SKILL.md) used by the AI writers of \"Beyond the Pages\", "
            "an animated story channel. Apply the owner's request below to the skill. Keep everything that still "
            "applies, keep its structure and voice, and do not invent unrelated rules. Do not use any tools.\n\n"
            "OWNER REQUEST:\n" + data["text"] + "\n\nSKILL NAME: " + skill.get("name", "") + "\nCURRENT SKILL:\n"
            + skill.get("text", "") + '\n\nReply ONLY JSON: {"text":"the complete updated skill","summary":"what changed, 1-3 sentences"}'
        )
        result, who = ask_reviewer(prompt, root / "production", root / "production")
        text = str(result.get("text", ""))
        if not 20 <= len(text) <= 50000:
            raise ValueError("The AI suggestion was incomplete. The skill was not changed.")
        folder = studio_dir(root) / "skill-proposals"
        folder.mkdir(parents=True, exist_ok=True)
        atomic_json(safe_child(folder, data["id"]).with_suffix(".json"),
                    {"id": data["id"], "text": text, "summary": str(result.get("summary", ""))[:600], "reviewer": who,
                     "request": data["text"], "base_version": skill.get("version"), "at": time.time()})
        return "AI suggestion ready. Open the skill to review and save it."
    if action == "improve_rules":
        from .supervisor import ask_reviewer

        path = root / "production" / data["file"]
        original = path.read_text()
        prompt = (
            "Review the following production instructions for Beyond the Pages. Keep its VPS-only, "
            "free CPU tool constraints and current schema. Identify contradictions, unclear direction, "
            "and missing acceptance criteria. Preserve its selected style and source flavor. "
            "Improve the instructions using this owner guidance: "
            + data["text"]
            + "\nCURRENT INSTRUCTIONS:\n"
            + original
            + '\nReply ONLY JSON: {"text":"the complete improved file","summary":"what changed"}.'
        )
        result, who = ask_reviewer(prompt, root / "production", root / "production")
        text = result.get("text", "")
        if not 20 <= len(text) <= 50000:
            raise ValueError("The AI suggestion was incomplete. Original rules were preserved.")
        atomic_json(
            studio_dir(root) / "proposal.json",
            {
                "file": data["file"],
                "text": text,
                "summary": result.get("summary", ""),
                "reviewer": who,
                "version": hashlib.sha256(original.encode()).hexdigest(),
            },
        )
        return "AI suggestions are ready. Open Writing & directing to review and apply them."
    if action == "rules":
        with production_lock(root):
            path = root / "production" / data["file"]
            if hashlib.sha256(path.read_bytes()).hexdigest() != data.get("version"):
                raise ValueError("This file changed since you opened it. Reload before saving.")
            backup = studio_dir(root) / "rule-history" / (str(time.time_ns()) + "-" + path.name)
            backup.parent.mkdir(exist_ok=True)
            shutil.copyfile(path, backup)
            tmp = path.with_suffix(".studio.tmp")
            tmp.write_text(data["text"])
            tmp.replace(path)
            return "Rules saved; previous version preserved."
    if action == "import":
        return import_book(root, data)
    if action == "build_run":
        return build_run(root, data["id"], data.get("_actor"))
    if action.startswith("series_"):
        from . import studio_series as series
        if action == "series_plan":
            return series.save_plan(root, data)
        if action == "series_script_save":
            return series.save_script(root, data)
        if action == "series_script_audit":
            a = (series.audit_script(root, data["id"], provider=data["provider"]) if data.get("provider")
                 else series.audit_and_fix(root, data["id"]))
            return f"Script audit: {a['score']}/10 ({a['verdict']}). {a['summary']}"
        if action == "series_script_fix":
            return series.fix_script(root, data["id"])
        if action == "series_approve":
            return series.approve(root, data, data.get("_actor"))
        if action == "series_continue":
            return series.continue_series(root, data, data.get("_actor"))
        if action == "series_write_all":
            return series.write_all(root, data, data.get("_actor"))
        if action == "series_auto_plan":
            plan = series.start_auto(root, data)
            series.chain(root, "series_translate", data["id"], 0, data.get("_actor"))
            return f"Translating the book in {plan['translation']['chunks']} parts. Progress shows on the series page."
        if action == "series_translate":
            return series.translate_step(root, data, data.get("_actor"))
        if action == "series_translate_revise":
            return series.revise_translation_part(root, data, data.get("_actor"))
        if action == "series_story_edit":
            return series.edit_stories(root, data)
        if action == "series_stop_fixing":
            return series.stop_fixing(root, data)
    ident = data["id"]
    if action in {"archive_book", "delete_book"}:
        with production_lock(root):
            d = safe_child(root / "books", ident)
            if not d.is_dir():
                raise ValueError("Book not found")
            related = [
                ep
                for ep in (root / "production").glob("story-*")
                if read_json(ep / "book.json", {}).get("id") == ident
                or (
                    ident == "taranath"
                    and "taranath" in str(read_json(ep / "story.json", {}).get("source", "")).lower()
                )
            ]
            if action == "delete_book":
                # Preflight every linked episode before removing any files.
                for ep in related:
                    q, rows = episode_jobs(root, ep.name)
                    q.db.close()
                    if any(r["state"] in {"approved", "sending"} for r in rows):
                        raise ValueError("A linked episode has an approved upload; reconcile it first")
                for ep in related:
                    retire_episode(root, ep.name, True)
                shutil.rmtree(d)
            else:
                atomic_json(d / "book.json", read_json(d / "book.json", {}) | {"archived": True})
        return (
            "Book deleted with its linked episodes and media."
            if action == "delete_book"
            else "Book archived."
        )
    with production_lock(root):
        if action == "adapt":
            return adapt_book(root, data)
        if not re.fullmatch(r"story-[0-9]+", ident):
            raise ValueError("Invalid episode ID")
        ep = safe_child(root / "production", ident)
        if action in {"archive_episode", "delete_episode"}:
            retire_episode(root, ident, action == "delete_episode")
            return (
                "Episode and generated media deleted."
                if action == "delete_episode"
                else "Episode archived; files preserved."
            )
        if not (ep / "story.json").exists():
            raise ValueError("Episode not found")
        if action == "keep_fixing":
            (ep / "keep_fixing").write_text("1")
            action = "rebuild"
        if action == "rebuild":
            from .studio_series import require_script_audit
            require_script_audit(root, ident, bool(data.get("override")))
        if action == "audit":
            if not (ep / "episode.mp4").exists():
                raise ValueError("Build the episode before requesting an audit")
            from .supervisor import review

            verdict = review(root, ep, provider=data.get("provider"))
            return f"Audit: {verdict.get('score', '?')}/10. {verdict.get('summary', '')}"
        q, rows = episode_jobs(root, ident)
        try:
            active = [r for r in rows if r["state"] in {"review", "rejected", "accepted", "review_uncertain"}]
            if action in {"accept", "reject"}:
                if not active:
                    raise ValueError("There is no pending review for this episode")
                job = max(active, key=lambda j: j["created_at"])
                q.db.execute(
                    "UPDATE jobs SET state=? WHERE id=?",
                    ("accepted" if action == "accept" else "rejected", job["id"]),
                )
                q.db.commit()
                return (
                    "Episode accepted; next story may start. Publishing still requires administrator approval in Studio or Telegram."
                    if action == "accept"
                    else "Episode needs changes."
                )
            if action == "feedback":
                atomic_json(ep / "owner_notes.json", [data["text"].strip()])
            if action in {"rebuild", "feedback"}:
                if any(r["state"] in {"approved", "sending"} for r in rows):
                    raise ValueError("Cannot replace an episode with approved uploads or an active delivery")
                for r in active:
                    q.db.execute("UPDATE jobs SET state='superseded' WHERE id=?", (r["id"],))
                q.db.commit()
                atomic_json(ep / "state.json", {"status": "queued", "requested": time.time()})
        finally:
            q.db.close()
    if action in {"rebuild", "feedback"}:
        from .studio_auth import Auth
        actor = Auth(root).user_by_id(data.get("_actor"))
        submit(root, "build_run", {"id": ident}, actor=actor, internal=True)
        return "Build queued. It runs in the build worker; other Studio work continues meanwhile."
    raise ValueError("Action not implemented")


def producer_busy(root):
    """True while the cron producer or another build holds the production lock."""
    p = Path(root) / "state/producer.lock"
    p.parent.mkdir(exist_ok=True, parents=True)
    with p.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(lock, fcntl.LOCK_UN)
    return False


def build_run(root, ident, actor_id=None):
    """Render one queued episode with the normal producer and a bounded quality audit."""
    ep = safe_child(root / "production", ident)
    state = read_json(ep / "state.json", {}) or {}
    if state.get("status") != "queued":
        return f"Nothing to build: the episode is {state.get('status', 'not queued')} (it may already have been built)."
    from .provider_limits import active
    limit = active(root).get("agy", {})
    retry_at = float(limit.get("until", 0) or 0)
    if retry_at > time.time():
        raise RetryLater("Antigravity quota reached; build resumes after its reset.", retry_at)
    if producer_busy(root):
        raise Busy("Waiting for the current production to finish")
    report("Rendering voice, art, sound and video; auditing up to three rounds")
    env = dict(os.environ, PATH=str(root / "tools") + ":" + os.environ.get("PATH", ""))
    from .studio_series import after_build, episode_plan
    plan, _ = episode_plan(root, ident)
    if plan and plan.get("auto"):
        env["BTP_AUDIT_ROUNDS"] = "3"
        (ep / "stop_fixing").unlink(missing_ok=True)
    try:
        with (root / "state/producer.log").open("a") as log:
            proc = subprocess.run(
                [str(root / ".venv/bin/python"), "-m", "autopipeline.producer", "--root", str(root), "--episode", ident],
                cwd=root, env=env, stdout=log, stderr=log, timeout=18000, check=False,
            )
    except subprocess.TimeoutExpired:
        current = read_json(ep / "state.json", {}) or {}
        if current.get("status") == "producing":
            atomic_json(ep / "state.json", {"status": "failed", "error": "Build exceeded five hours; cached parts remain for retry", "failed_at": time.time()})
        raise ValueError("Build exceeded five hours. Cached parts remain for retry.") from None
    if proc.returncode:
        raise ValueError("Build failed. See Activity for the production log.")
    result = read_json(ep / "state.json", {}) or {}
    if result.get("status") == "queued":
        # The producer skipped (lock taken by cron at the last moment, or the RAM floor). Try again later.
        raise Busy("Waiting for production capacity (lock or RAM floor)")
    after_build(root, ident, actor_id)
    if result.get("status") == "audit_hold":
        from .provider_limits import active
        limits = active(root)
        agy = limits.get("agy", {})
        retry_at = float(agy.get("until", 0) or 0)
        if retry_at > time.time() and ("unavailable" in str(result.get("summary", "")).lower() or "sound plan" in str(result.get("summary", "")).lower()):
            atomic_json(ep / "state.json", {"status": "queued", "retry_at": retry_at, "summary": "Waiting for Antigravity quota reset; cached parts will be reused."})
            raise RetryLater("Antigravity quota reached; resuming after its reset.", retry_at)
        return "Build held for quality. Read the audit and request changes."
    if result.get("status") != "enqueued":
        raise ValueError("Build did not finish: " + str(result.get("status", "waiting")))
    return "Build completed and queued for review."


def worker_once(root, role="studio"):
    d = studio_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    for path in sorted((d / "jobs").glob("*.json"), key=lambda p: p.stat().st_mtime):
        job = read_json(path, {})
        if job.get("status") != "pending" or lane(job.get("action")) != role or float(job.get("retry_at", 0)) > time.time():
            continue
        job.update(status="running", updated=time.time(), message="Working on your request")
        atomic_json(path, job)
        try:
            from .studio_auth import Auth, authorize
            actor = job.get("actor")
            if not isinstance(actor, dict) or not actor.get("id"):
                raise ValueError("Rejected actorless Studio job")
            current = Auth(root).user_by_id(actor["id"])
            authorize(current, job["action"])
            payload = dict(job["data"])
            payload["_actor"] = actor["id"]
            global CURRENT_JOB
            CURRENT_JOB = path
            try:
                result = execute(root, job["action"], payload)
            finally:
                CURRENT_JOB = None
            if isinstance(result, dict):
                job.update(status="done", **result)
            else:
                job.update(status="done", message=result)
            from .studio_store import Store
            Store(root).event(actor["id"] if actor else None, job["action"], job["data"].get("id", ""))
        except RetryLater as exc:
            job.update(status="pending", message=str(exc), retry_at=exc.retry_at)
            job["updated"] = time.time()
            atomic_json(path, job)
            return True
        except Busy as exc:
            job.update(status="pending", message=str(exc))
            job["updated"] = time.time()
            atomic_json(path, job)
            return "busy"
        except Exception as exc:
            message = safe_job_error(exc)
            print(f"Studio {job.get('action')} failed: {message}", flush=True)
            lower = message.lower()
            if any(x in lower for x in ("rate limit", "ratelimit", "quota", "429", "temporarily unavailable", "try again later", "5-hour limit", "no reviewer available", "provider unavailable")):
                attempt = int(job.get("provider_attempt", 0)) + 1
                delay = min(3600, 30 * (2 ** min(attempt - 1, 6)))
                job.update(status="pending", message=f"Provider limit reached; retrying automatically in {delay}s.", provider_attempt=attempt, retry_at=time.time() + delay)
                job["updated"] = time.time()
                atomic_json(path, job)
                return True
            job.update(status="failed", message=message)
        job["updated"] = time.time()
        atomic_json(path, job)
        return True
    return False


def main():
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=Path.cwd())
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--role", choices=["studio", "build", "review"], default="studio")
    args = ap.parse_args()
    root = args.root.resolve()
    os.umask(0o077)
    d = studio_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    mine = lambda a: lane(a) == args.role
    lock_name = {"build": "build-worker.lock", "review": "review-worker.lock"}.get(args.role, "worker.lock")
    with (d / lock_name).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        for p in (d / "jobs").glob("*.json"):
            job = read_json(p, {})
            if job.get("status") == "running" and mine(job.get("action")):
                atomic_json(
                    p,
                    job
                    | {
                        "status": "failed",
                        "message": "Worker restarted; inspect the result before retrying.",
                    },
                )
        if args.role in ("build", "review"):
            while True:
                result = worker_once(root, args.role)
                if args.once:
                    return
                time.sleep(30 if result == "busy" else 3)
        reference_dir = d / "references"
        reference_dir.mkdir(exist_ok=True)
        reference_paths = {
            "director": root / "vendor/stickman-video-director/skills/directing-stickman-videos/SKILL.md",
            "a4": root
            / "vendor/stickman-video-director/skills/directing-stickman-videos/references/cozy-storytelling.md",
            "novel": root / "vendor/novel-writing/novel-writing/SKILL.md",
        }
        for name, source in reference_paths.items():
            if source.exists():
                (reference_dir / (name + ".md")).write_text(source.read_text())
        from .studio_store import Store
        Store.prepare_key(root)
        from .studio_connections import refresh
        try:
            refresh(root)
        except Exception:
            print("Subscription status refresh unavailable", flush=True)
        import threading

        def heartbeat():
            from . import dashboard
            from .dashboard import activity, log_tail

            dashboard.ROOT = root
            while True:
                try:
                    from .studio_pipelines import tick
                    tick(root)
                    atomic_json(d / "host.json", {"at": time.time(), "worker": True})
                    atomic_json(
                        d / "host-status.json",
                        {"at": time.time(), "activity": activity(log_tail(), local=True)},
                    )
                except Exception:
                    pass
                time.sleep(5)

        threading.Thread(target=heartbeat, daemon=True).start()
        while True:
            worker_once(root, "studio")
            if args.once:
                return
            time.sleep(3)


if __name__ == "__main__":
    # Run through the importable module so job state (CURRENT_JOB) is shared with code that imports it.
    from autopipeline import studio_control as _module

    _module.main()
