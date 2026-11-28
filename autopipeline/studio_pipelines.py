"""Versioned posting policies. Automatic approval only follows an explicit admin policy."""

import hashlib
import json
import re
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .studio_store import Store, new_id


def snapshot(row):
    keys = (
        "id",
        "name",
        "platforms",
        "google_connection",
        "youtube_channel",
        "facebook_connection",
        "timezone",
        "hour",
        "minute",
        "weekdays",
        "review_required",
    )
    result = {k: row.get(k) for k in keys}
    result["policy_hash"] = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    return result


def save(root, data):
    store = Store(root)
    name = str(data.get("name", "")).strip()
    if not 2 <= len(name) <= 100:
        raise ValueError("Enter a pipeline name between 2 and 100 characters")
    try:
        zone = str(data.get("timezone", "America/New_York"))
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("Choose a valid IANA timezone, such as Asia/Dhaka") from None
    hour, minute = int(data.get("hour", 16)), int(data.get("minute", 0))
    days = data.get("weekdays", list(range(7)))
    if (
        not 0 <= hour <= 23
        or not 0 <= minute <= 59
        or not isinstance(days, list)
        or not days
        or any(type(d) is not int or d not in range(7) for d in days)
    ):
        raise ValueError("Choose a valid posting time and at least one weekday")
    platforms = data.get("platforms", ["youtube"])
    if (
        not isinstance(platforms, list)
        or not platforms
        or any(p not in {"youtube", "facebook"} for p in platforms)
    ):
        raise ValueError("Choose YouTube and/or Facebook")
    episodes = data.get("episodes", [])
    if (
        not isinstance(episodes, list)
        or len(episodes) > 1000
        or any(not isinstance(e, str) or not re.fullmatch(r"story-[0-9]+", e) for e in episodes)
    ):
        raise ValueError("Choose valid episode IDs")
    book = data.get("book_id") or None
    if book and (
        not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", str(book)) or not (Path(root) / "books" / book).is_dir()
    ):
        raise ValueError("Book not found")
    ident = data.get("id") or new_id("pipeline")
    row = {
        "name": name,
        "timezone": zone,
        "hour": hour,
        "minute": minute,
        "weekdays": sorted(set(days)),
        "platforms": list(dict.fromkeys(platforms)),
        "episodes": episodes,
        "book_id": book,
        "review_required": data.get("review_required", True),
        "enabled": data.get("enabled", False),
        "google_connection": data.get("google_connection") or None,
        "youtube_channel": data.get("youtube_channel") or None,
        "facebook_connection": data.get("facebook_connection") or None,
    }
    if type(row["review_required"]) is not bool or type(row["enabled"]) is not bool:
        raise ValueError("Choose explicit pipeline review and enabled settings")
    if row["enabled"]:
        if not episodes and not book:
            raise ValueError("Choose a source book or episodes before enabling the pipeline")
        if "youtube" in platforms:
            google = store.get("google", row["google_connection"], {})
            if not google.get("connected") or row["youtube_channel"] not in {
                x["id"] for x in google.get("channels", [])
            }:
                raise ValueError("Connect Google and select a verified YouTube channel first")
        if "facebook" in platforms and not store.get("facebook", row["facebook_connection"]):
            raise ValueError("Connect a Facebook Page first")
        for other in store.all("pipelines"):
            if (
                other["id"] != ident
                and other.get("enabled")
                and (
                    (book and other.get("book_id") == book) or set(episodes) & set(other.get("episodes", []))
                )
            ):
                raise ValueError("Another enabled pipeline already owns this book or episode")
    return store.put("pipelines", ident, row, data.get("version"))


def for_episode(root, episode):
    from .studio_control import read_json

    store = Store(root)
    book = read_json(Path(root) / "production" / episode / "book.json", {}).get("id")
    matches = [
        p
        for p in store.all("pipelines")
        if p.get("enabled") and (episode in p.get("episodes", []) or (book and p.get("book_id") == book))
    ]
    if len(matches) > 1:
        raise ValueError("More than one pipeline matches this episode; pause one before building")
    return snapshot(matches[0]) if matches else None


def current_policy(root, policy):
    row = Store(root).get("pipelines", policy.get("id", ""), {})
    return bool(row.get("enabled") and snapshot(row)["policy_hash"] == policy.get("policy_hash"))


def tick(root):
    from .config import Config
    from .queue import Queue

    cfg = Config.load(Path(root))
    q = Queue(cfg)
    try:
        rows = q.db.execute("SELECT * FROM jobs WHERE state IN ('review','accepted')").fetchall()
        for job in rows:
            meta = json.loads(job["metadata"])
            policy = meta.get("posting_policy")
            if not policy or meta.get("manual_policy_review") or policy.get("review_required", True) or not meta.get("audit_passed"):
                continue
            if not current_policy(root, policy) or float(meta.get("audit_score", 0)) < 7.0:
                continue
            if q.decide(job["id"], cfg.owner_id, "approve", job["message_id"]):
                Store(root).event(None, "pipeline_auto_approved", job["id"])
    finally:
        q.db.close()


def refresh_review(root, episode):
    """Replace an unapproved policy snapshot without rebuilding reviewed media."""
    from .studio_control import episode_jobs
    from .queue import fingerprint
    policy = for_episode(root, episode)
    if not policy:
        raise ValueError("Enable a pipeline for this episode before refreshing its review")
    # Require explicit approval for this refreshed review, even for automatic pipelines.
    q, rows = episode_jobs(Path(root), episode)
    try:
        if any(r['state'] in {'approved', 'sending', 'published'} for r in rows):
            raise ValueError("An approved or published upload cannot change destinations here")
        candidates = [r for r in rows if r['state'] in {'review', 'accepted'}]
        if not candidates:
            raise ValueError("No existing publishing review is available")
        job = max(candidates, key=lambda r: r['created_at'])
        if fingerprint(Path(job['media'])) != job['sha256']:
            raise ValueError("The reviewed video changed; create a new review")
        meta = json.loads(job['metadata'])
        meta['posting_policy'] = policy
        meta['manual_policy_review'] = True
        q.db.execute("UPDATE jobs SET metadata=?,state='review',approved_by=NULL,publish_at=NULL WHERE id=? AND state IN ('review','accepted')", (json.dumps(meta),job['id']))
        q.db.commit()
        return "Publishing review updated. Review the destinations and schedule before approving."
    finally:
        q.db.close()


def approve(root, episode):
    from .studio_control import episode_jobs

    q, rows = episode_jobs(Path(root), episode)
    try:
        candidates = [r for r in rows if r["state"] in {"review", "accepted"}]
        q.db.rollback()
        if not candidates:
            raise ValueError("No delivered review is awaiting publishing approval")
        job = max(candidates, key=lambda r: r["created_at"])
        policy = json.loads(job["metadata"]).get("posting_policy")
        if policy and not current_policy(root, policy):
            raise ValueError("The pipeline changed or was paused. Rebuild for a fresh publishing review.")
        if not q.decide(job["id"], q.cfg.owner_id, "approve", job["message_id"]):
            raise ValueError("This review was already handled")
        return "Publishing approved for " + q.get(job["id"])["publish_at"]
    finally:
        q.db.close()


def prepare_review(root, episode):
    """Create a publishing review from the current, independently audited media."""
    from .config import Config
    from .queue import Queue, fingerprint
    from .quality_parts import ranges, passing, audio_technical_scores
    from .studio_control import atomic_json, read_json, safe_child
    from .studio_series import latest_script_audit

    root = Path(root)
    ep = safe_child(root / "production", episode)
    video, story_path = ep / "episode.mp4", ep / "story.json"
    if not video.exists() or not story_path.exists():
        raise ValueError("Build the current episode before preparing publication")
    story = json.loads(story_path.read_text())
    parts = ranges(story.get("segments", []))
    script = latest_script_audit(ep)
    if not script.get("current") or float(script.get("score", 0)) < 7 or not passing(script.get("part_scores", []), parts, 7):
        raise ValueError("Audit the current script; every section must score at least 7")
    review_path = ep / "review.json"
    if not review_path.exists() or review_path.stat().st_mtime < video.stat().st_mtime:
        raise ValueError("Audit the current video before preparing publication")
    review = json.loads(review_path.read_text())
    if (review.get("reviewer") not in {"claude", "agy"} or float(review.get("score", 0)) < 7
            or not passing(review.get("part_scores", []), parts, 7)):
        raise ValueError("Claude or Antigravity must pass the current video and every section at 7 or higher")
    audio = audio_technical_scores(ep)
    if any(float(p["score"]) < 7 for p in audio):
        raise ValueError("Repair audio sections below 7 before preparing publication")
    policy = for_episode(root, episode)
    if not policy or not current_policy(root, policy):
        raise ValueError("Enable a posting pipeline for this episode")
    cfg = Config.load(root)
    q = Queue(cfg)
    try:
        rows = q.db.execute("SELECT * FROM jobs WHERE json_extract(metadata,\x27$.episode\x27)=? ORDER BY created_at DESC", (episode,)).fetchall()
        for row in rows:
            if row["state"] in {"review", "accepted", "approved", "sending", "published"}:
                if fingerprint(Path(row["media"])) == row["sha256"]:
                    return "A publishing review already exists for this episode"
        description = (ep / "caption.txt").read_text().strip() if (ep / "caption.txt").exists() else story.get("caption", "")
        if (ep / "credits.txt").exists():
            description += "\n\n" + (ep / "credits.txt").read_text().strip()
        metadata = {"title": story["title"][:100], "description": description[:4500],
                    "tags": story.get("tags", []), "episode": episode,
                    "cover": str(ep / "cover.png") if (ep / "cover.png").exists() else "",
                    "audit_passed": True, "audit_score": float(review["score"]),
                    "posting_policy": policy, "supervisor": str(review.get("summary", ""))[:300]}
        job_id = q.enqueue(video, metadata)
        atomic_json(ep / "state.json", {"status": "enqueued", "job_id": job_id})
        return "Publishing review prepared. Check the destination and schedule publication."
    finally:
        q.db.close()
