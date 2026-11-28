import json
from datetime import datetime, timezone
from pathlib import Path

import requests

from .config import CHANNEL_ID, Config, private_json
from .errors import SetupError

SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.readonly"]


def youtube_client(cfg: Config, credentials=None):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = credentials or Credentials.from_authorized_user_file(str(cfg.credentials), SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        if credentials is None:
            private_json(cfg.credentials, json.loads(creds.to_json()))
    client = build("youtube", "v3", credentials=creds, cache_discovery=False)
    channels = client.channels().list(part="id", mine=True).execute().get("items", [])
    if [c["id"] for c in channels] != [CHANNEL_ID]:
        import re

        ids = [c["id"] for c in channels if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", c.get("id", ""))]
        expected = (f"Expected {CHANNEL_ID}. " if CHANNEL_ID else
                    f"BTP_CHANNEL_ID is not configured; expected {ids[0] if len(ids) == 1 else 'your channel'} was not verified. ")
        raise SetupError(
            f"YouTube login returned channel IDs: {', '.join(ids) or 'none'}. {expected}"
            "Sign in as the channel owner and select your channel. "
            "Access through a YouTube Studio invitation does not grant YouTube API access. "
            "No login was replaced and no video was uploaded."
        )
    return client


def youtube(cfg: Config, job) -> dict:
    from googleapiclient.http import MediaFileUpload

    client = youtube_client(cfg)
    metadata = json.loads(job["metadata"])
    result = client.videos().insert(part="snippet,status", body={
        "snippet": {"title": job["title"], "description": job["description"],
                    "categoryId": "24", "defaultLanguage": "en-US"},
        "status": {"privacyStatus": "private", "publishAt": job["publish_at"],
                   "selfDeclaredMadeForKids": False,
                   "containsSyntheticMedia": bool(metadata.get("contains_synthetic_media", True))},
    }, media_body=MediaFileUpload(job["media"], mimetype="video/mp4", resumable=True)).execute(num_retries=0)
    if not result.get("id"):
        raise ValueError("YouTube response has no video ID")
    return {"id": result["id"], "url": f"https://youtube.com/watch?v={result['id']}",
            "publish_at": job["publish_at"], "status": result.get("status", {})}


def graph(cfg: Config, method: str, endpoint: str, **kwargs) -> dict:
    response = requests.request(method, f"https://graph.facebook.com/{cfg.graph_version}/{endpoint}",
                                headers={"Authorization": f"Bearer {cfg.page_token}"},
                                timeout=900, **kwargs)
    body = response.json()
    if not response.ok or "error" in body:
        raise ValueError("Facebook API request failed")
    return body


def check_page(cfg: Config) -> dict:
    if not cfg.page_token:
        raise ValueError("Facebook Page access token is not configured")
    page = graph(cfg, "GET", "me", params={"fields": "id,name"})
    if page.get("id") != cfg.facebook_api_page_id:
        raise ValueError("Facebook token does not match the configured Page ID; verify app-scoped ID")
    return page


def facebook(cfg: Config, job) -> dict:
    check_page(cfg)
    timestamp = int(datetime.fromisoformat(job["publish_at"]).timestamp())
    # Full-length Page video, rather than a Reels endpoint with shorter duration limits.
    with Path(job["media"]).open("rb") as stream:
        result = graph(cfg, "POST", f"{cfg.facebook_api_page_id}/videos", data={
            "title": job["title"], "description": job["description"], "published": "false",
            "scheduled_publish_time": str(timestamp),
        }, files={"source": ("video.mp4", stream, "video/mp4")})
    if not result.get("id"):
        raise ValueError("Facebook response has no video ID")
    return {"id": result["id"], "url": f"https://www.facebook.com/{result['id']}",
            "publish_at": job["publish_at"]}


def publish_pending(queue, cfg: Config) -> None:
    from .queue import fingerprint

    rows = queue.db.execute("""SELECT d.job_id,d.platform FROM deliveries d JOIN jobs j ON j.id=d.job_id
        WHERE d.state='pending' AND j.state='approved'""").fetchall()
    for row in rows:
        job = queue.get(row["job_id"])
        platform = row["platform"]
        try:
            if job["approved_by"] != cfg.owner_id or fingerprint(Path(job["media"])) != job["sha256"]:
                raise ValueError("Media or owner changed")
            if datetime.fromisoformat(job["publish_at"]) <= datetime.now(timezone.utc):
                raise ValueError("Approved slot expired; needs reconciliation")
            # Credential checks run before recording any potentially ambiguous mutation.
            if json.loads(job["metadata"]).get("posting_policy"):
                from .studio_publish import preflight
                preflight(cfg, job, platform)
            else:
                youtube_client(cfg) if platform == "youtube" else check_page(cfg)
        except Exception:
            with queue.db:
                queue.db.execute("UPDATE deliveries SET state='blocked' WHERE job_id=? AND platform=?",
                                 (job["id"], platform))
            continue
        with queue.db:
            queue.db.execute("UPDATE deliveries SET state='sending' WHERE job_id=? AND platform=?",
                             (job["id"], platform))
        try:
            if json.loads(job["metadata"]).get("posting_policy"):
                from .studio_publish import send
                receipt = send(cfg, job, platform)
            else:
                receipt = (youtube if platform == "youtube" else facebook)(cfg, job)
        except Exception:
            # Never retry an uncertain upload automatically: that can create public duplicates.
            with queue.db:
                queue.db.execute("UPDATE deliveries SET state='uncertain' WHERE job_id=? AND platform=?",
                                 (job["id"], platform))
            continue
        with queue.db:
            queue.db.execute("UPDATE deliveries SET state='scheduled',receipt=? WHERE job_id=? AND platform=?",
                             (json.dumps(receipt), job["id"], platform))
