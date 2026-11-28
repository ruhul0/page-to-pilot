import json
import time
import subprocess
from pathlib import Path

import requests

from .config import BOT_USERNAME, CHANNEL_ID, PAGE_ID, PUBLIC_URL, Config


class Telegram:
    def __init__(self, cfg: Config, queue=None):
        self.cfg = cfg
        self.queue = queue

    @property
    def chat_id(self) -> int:
        if self.queue is not None:
            saved = int(self.queue.setting("review_chat_id", "0") or "0")
            if saved != 0:
                return saved
        return self.cfg.target_chat_id

    def call(self, method: str, data: dict, files=None) -> dict | list:
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{self.cfg.bot_token}/{method}",
                data=data, files=files, timeout=180 if files else 50,
            )
            body = response.json()
            if not response.ok or not body.get("ok"):
                raise ValueError("Telegram rejected request")
            return body["result"]
        except (requests.RequestException, ValueError):
            raise RuntimeError(f"Telegram {method} failed; credentials and response omitted") from None

    def message(self, text: str, chat_id: int | None = None) -> None:
        dest = chat_id if chat_id is not None else self.chat_id
        for start in range(0, len(text), 3900):
            self.call("sendMessage", {"chat_id": dest, "text": text[start:start + 3900]})

    def preview(self, job) -> int:
        video = Path(job["media"])
        preview = video.with_name("preview.mp4")
        # Adapt video bitrate cleanly for 4-10 min videos so preview always fits under 48 MB
        dur_s = 300.0
        try:
            pr = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(video)],
                capture_output=True, text=True, check=True,
            )
            dur_s = max(30.0, float(pr.stdout.strip()))
        except Exception:
            pass
        # Target <= 42 MB total (leaving headroom below Telegram's 50 MB Bot API cap)
        audio_kbps = 112
        target_v_kbps = max(420, min(1100, int((42 * 8 * 1024) / dur_s) - audio_kbps))
        subprocess.run(
            ["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(video), "-vf",
             "scale=960:540:force_original_aspect_ratio=decrease:force_divisible_by=2",
             "-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{target_v_kbps}k",
             "-maxrate", f"{int(target_v_kbps * 1.18)}k",
             "-bufsize", f"{target_v_kbps * 2}k", "-threads", "2", "-pix_fmt", "yuv420p", "-c:a", "aac",
             "-b:a", f"{audio_kbps}k", "-movflags", "+faststart", str(preview)], check=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if preview.stat().st_size >= 49_000_000:
            raise ValueError("Telegram preview is too large")
        try:
            sup = json.loads(job["metadata"] or "{}").get("supervisor", "")
        except Exception:
            sup = ""
        policy = json.loads(job["metadata"] or "{}").get("posting_policy")
        destinations = (" & ".join(policy["platforms"]) if policy else "BOTH YouTube & Facebook")
        hour = policy["hour"] if policy else self.cfg.publish_hour
        minute = policy.get("minute", 0) if policy else 0
        zone = policy["timezone"] if policy else self.cfg.timezone
        target_youtube = policy.get("youtube_channel") if policy else CHANNEL_ID
        caption = (
            f"{job['title']}\n\n{job['description'][:180]}…\n\n"
            + (f"Review: {sup[:220]}\n\n" if sup else "") +
            f"YouTube: {target_youtube or 'not selected'}\n" + (f"Facebook: {PAGE_ID or 'not configured'}\n" if not policy else "") +
            f"Approve = schedule publicly on {destinations} at the next free {hour:02d}:{minute:02d} "
            f"{zone} slot, at least 2 hours ahead.\n"
            "No approval = no upload. Preview is compressed; publishing uses the original.\n"
            + (f"Studio video and review: {PUBLIC_URL}/#episode/{json.loads(job['metadata'] or '{}').get('episode', '')}\n" if PUBLIC_URL else "")
            + f"Review {job['id']} · {job['sha256'][:12]}"
        )
        caption = caption[:1020]  # Telegram caption hard limit is 1024
        keyboard = {"inline_keyboard": [[
            {"text": "Approve & schedule", "callback_data": f"approve:{job['id']}"},
            {"text": "Reject", "callback_data": f"reject:{job['id']}"},
        ]]}
        try:
            cover = json.loads(job["metadata"] or "{}").get("cover", "")
            if cover and Path(cover).exists():
                with open(cover, "rb") as ph:
                    self.call("sendPhoto", {"chat_id": self.chat_id, "caption": f"Thumbnail / title card: {job['title'][:80]}"},
                              files={"photo": ("cover.png", ph, "image/png")})
        except Exception:
            pass
        with preview.open("rb") as stream:
            result = self.call("sendVideo", {
                "chat_id": self.chat_id, "caption": caption,
                "supports_streaming": "true", "reply_markup": json.dumps(keyboard),
            }, files={"video": ("preview.mp4", stream, "video/mp4")})
        return result["message_id"]

    def updates(self, offset: int) -> list:
        return self.call("getUpdates", {
            "offset": offset, "timeout": 25,
            "allowed_updates": json.dumps(["message", "callback_query", "my_chat_member"]),
        })

    APPROVAL_WORDS = {"perfect", "ok", "okay", "approve", "approved", "approve it", "perfect okay", "okay perfect",
                      "looks good", "good to go", "lgtm", "accepted", "accept", "great", "go ahead",
                      "ঠিক আছে", "👍", "✅", "👌"}

    @staticmethod
    def _norm(text: str) -> str:
        import re as _re
        return _re.sub(r"[.!,\s]+", " ", text.strip().lower()).strip()

    def _feedback(self, queue, message: dict) -> bool:
        """Any group member's text in the review chat: an approval word accepts the episode (the next story then
        starts); anything else is feedback for it (the replied-to video, else the latest one)."""
        text = (message.get("text") or message.get("caption") or "").strip()
        chat_id = message.get("chat", {}).get("id")
        if not text or text.startswith("/") or chat_id != self.chat_id:
            return False
        who = (message.get("from", {}) or {}).get("first_name") or "someone"
        reply_id = (message.get("reply_to_message") or {}).get("message_id")
        job = None
        if reply_id:
            job = queue.db.execute("SELECT * FROM jobs WHERE message_id=?", (reply_id,)).fetchone()
        if job is None:
            job = queue.db.execute(
                "SELECT * FROM jobs WHERE state IN ('review','review_uncertain','rejected') "
                "ORDER BY created_at DESC LIMIT 1").fetchone()
        if job is None:
            return False
        if self._norm(text) in self.APPROVAL_WORDS:
            if job["state"] in ("review", "review_uncertain", "rejected"):
                queue.db.execute("UPDATE jobs SET state='accepted' WHERE id=?", (job["id"],))
                queue.db.commit()
                self.call("sendMessage", {
                    "chat_id": chat_id, "reply_to_message_id": message.get("message_id"),
                    "text": f"Accepted by {who}: \"{job['title'][:60]}\". Starting the next story. "
                            "(Publishing to YouTube/Facebook still needs the owner's Approve button.)",
                })
            return True
        fdir = self.cfg.state / "feedback"
        fdir.mkdir(parents=True, exist_ok=True)
        f = fdir / f"{job['id']}.json"
        notes = json.loads(f.read_text()) if f.exists() else []
        notes.append({"text": text[:2000], "at": time.time(), "applied": False, "by": who})
        f.write_text(json.dumps(notes, indent=1, ensure_ascii=False))
        self.call("sendMessage", {
            "chat_id": chat_id, "reply_to_message_id": message.get("message_id"),
            "text": f"Noted for \"{job['title'][:60]}\". Send more notes if you like; I'll start rebuilding "
                    f"3 minutes after your last one and post the new version here.",
        })
        return True

    def handle(self, queue, update: dict) -> None:
        self.queue = queue
        member = update.get("my_chat_member")
        if member:
            chat = member.get("chat", {})
            status = member.get("new_chat_member", {}).get("status")
            if (member.get("from", {}).get("id") == self.cfg.owner_id
                    and chat.get("type") in ("group", "supergroup")
                    and status in ("member", "administrator")):
                queue.save_setting("review_chat_id", str(chat["id"]))
                self.message(
                    "Beyond the Pages bot linked to this group! Future videos and captions will be posted here. "
                    "Only the owner can approve scheduling.",
                    chat_id=chat["id"],
                )
            return
        query = update.get("callback_query")
        if query:
            message = query.get("message", {})
            chat_id = message.get("chat", {}).get("id")
            expected_chat = self.chat_id
            allowed = (query.get("from", {}).get("id") == self.cfg.owner_id
                       and chat_id == expected_chat
                       and (message.get("chat", {}).get("type") == "private" or expected_chat != self.cfg.owner_id))
            changed = False
            if allowed:
                action, _, job_id = query.get("data", "").partition(":")
                try:
                    changed = queue.decide(job_id, self.cfg.owner_id, action, message.get("message_id"))
                except ValueError:
                    self.call("answerCallbackQuery", {
                        "callback_query_id": query["id"], "text": "Media changed; a new review is required",
                    })
                    return
            self.call("answerCallbackQuery", {
                "callback_query_id": query["id"],
                "text": "Decision recorded" if changed else "Not authorized or already handled",
            })
            if changed:
                job = queue.get(job_id)
                self.message(f"{job['title']}: {job['state']}. Schedule: {job['publish_at'] or 'none'}")
            return
        message = update.get("message", {})
        if not message.get("from", {}).get("is_bot") and self._feedback(queue, message):
            return
        if message.get("from", {}).get("id") == self.cfg.owner_id:
            chat = message.get("chat", {})
            cid = chat.get("id")
            text = (message.get("text") or "").strip().lower()
            if cid and (text.startswith("/usehere") or text.startswith("/bind")
                        or (BOT_USERNAME and f"@{BOT_USERNAME.lower()}" in text)):
                queue.save_setting("review_chat_id", str(cid))
                label = "this group" if chat.get("type") in ("group", "supergroup") else "this private chat"
                self.message(
                    f"Beyond the Pages linked to {label}! All upcoming videos and captions will be sent here.",
                    chat_id=cid,
                )
            elif cid == self.cfg.owner_id:
                self.message("Beyond the Page review bot. Send /usehere in any group to route videos there.")
