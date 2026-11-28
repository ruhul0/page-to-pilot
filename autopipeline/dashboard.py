"""Owner-only Studio: isolated web UI, host command worker, persistent authentication."""

import argparse
import hashlib
import hmac
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import subprocess
import time
import uuid
import tempfile
import zipfile
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import studio_control as control
from .studio_auth import DEVICE_LIFE, SESSION_LIFE, Auth, authorize

ROOT = Path.home() / "page-to-pilot"

STAGES = [  # process pattern -> human stage
    ("autopipeline.adapt", "Writing script (agy)"),
    ("autopipeline.voices", "Voicing lines"),
    ("autopipeline.align", "Timing subtitles"),
    ("autopipeline.audio_check", "Audio join check"),
    ("--cover", "Making cover"),
    ("autopipeline.sound_director", "Sound plan (agy)"),
    ("autopipeline.audio_mix", "Mixing audio"),
    ("renderer.mjs", "Rendering video"),
    ("supervisor review", "Claude audit"),
    ("supervisor revise", "agy fixing audit notes"),
    ("claude -p", "Claude working"),
    ("agy --model", "Antigravity working"),
]
NOISE = re.compile(
    r"it/s\]|s/it\]|FutureWarning|deprecate\(|NNPACK|PerthNet|S3 Token|pad_token_id|mel length|"
    r"LoRACompatible|^\s*$|Fetching \d+ files|Warning: flash-attn|SoX|sox\.sourceforge|\*{8}"
)


def sh(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False).stdout
    except Exception:
        return ""


def read_json(p: Path, default=None):
    try:
        return json.loads(p.read_text())
    except Exception:
        return default


def system() -> dict:
    mem = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, v = line.split(":", 1)
            mem[k] = int(v.split()[0]) // 1024
    except Exception:
        pass
    du = shutil.disk_usage(str(ROOT))
    return {
        "load": os.getloadavg(),
        "cpus": os.cpu_count(),
        "mem_total_mb": mem.get("MemTotal"),
        "mem_avail_mb": mem.get("MemAvailable"),
        "disk_free_gb": round(du.free / 1e9, 1),
        "disk_total_gb": round(du.total / 1e9, 1),
    }


def proc_table() -> str:
    """pid etimes args, read straight from /proc (no ps binary in the slim container)."""
    try:
        hz = os.sysconf("SC_CLK_TCK")
        boot = float(Path("/proc/uptime").read_text().split()[0])
    except Exception:
        hz, boot = 100, 0.0
    rows = ["PID ELAPSED ARGS"]
    if not Path("/proc").exists():
        return "\n".join(rows)
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            args = (d / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace").strip()
            if not args:
                continue
            start = int((d / "stat").read_text().rsplit(")", 1)[1].split()[19]) / hz
            rows.append(f"{d.name} {int(boot - start)} {args}")
        except Exception:
            continue
    return "\n".join(rows)


def activity(log_tail: list[str], local=False) -> dict:
    host = read_json(ROOT / "state/studio/host-status.json", {})
    if not local and host and time.time() - host.get("at", 0) < 90:
        return host["activity"]
    ps = proc_table()
    running = []
    for line in ps.splitlines()[1:]:
        if str(ROOT) not in line and "claude -p" not in line and "agy --model" not in line:
            continue
        for pat, label in STAGES:
            if pat in line and "dashboard" not in line and "grep" not in line:
                parts = line.split(None, 2)
                ep = re.search(r"production/(story-\d+|sample-\d+)", line)
                running.append(
                    {
                        "stage": label,
                        "pid": parts[0],
                        "seconds": int(parts[1]),
                        "episode": ep.group(1) if ep else None,
                    }
                )
                break
    producing = next((line for line in reversed(log_tail) if line.startswith("=== ")), "")
    pct = None
    for line in reversed(log_tail[-200:]):
        m = re.search(r"\] (\d+)/(\d+) \((\d+)%", line)
        if m:
            pct = int(m.group(3))
            break
    worker_alive = "autopipeline.cli" in ps and " worker" in ps
    return {
        "running": running,
        "current": producing.strip("= ").strip(),
        "render_pct": pct,
        "worker_alive": worker_alive,
        "idle": not running,
    }


def video_audit_current(ep: Path):
    video, review = ep / "episode.mp4", ep / "review.json"
    return bool(video.exists() and review.exists() and review.stat().st_mtime >= video.stat().st_mtime)


def fresh_audio_parts(ep: Path):
    path = ep / "audio_parts.json"
    story = ep / "story.json"
    if not path.exists() or (story.exists() and path.stat().st_mtime < story.stat().st_mtime):
        return []
    return read_json(path, []) or []


def episodes() -> list[dict]:
    out = []
    for d in sorted((ROOT / "production").glob("story-*")):
        story = read_json(d / "story.json", {}) or {}
        st = read_json(d / "state.json", {}) or {}
        tl = read_json(d / "timeline.json", {}) or {}
        if st.get("archived"):
            continue
        audits = []
        if (d / "audits.jsonl").exists():
            for line in (d / "audits.jsonl").read_text().splitlines()[-6:]:
                try:
                    a = json.loads(line)
                    audits.append(
                        {"round": a.get("round"), "score": a.get("score"), "verdict": a.get("verdict"), "part_scores": a.get("part_scores", [])}
                    )
                except Exception:
                    pass
        out.append(
            {
                "id": d.name,
                "title": (story.get("title") or d.name).split("|")[0].strip(),
                "status": st.get("status", "waiting"),
                "attempts": st.get("attempts"),
                "segments": len(story.get("segments", [])),
                "duration": tl.get("total_duration"),
                "audits": audits,
                "video_audit_current": video_audit_current(d),
                "cover": (d / "cover.png").exists(),
                "video": (d / "episode.mp4").exists(),
                "series_index": read_json(d / "book.json", {}).get("series_index"),
                "script_audit": script_audit_summary(d),
                "audio_parts": fresh_audio_parts(d),
                "book": read_json(d / "book.json", {}).get("id") or ("taranath" if "taranath" in str(story.get("source", "")).lower() else None),
                "draft": st.get("draft", False),
                "error": st.get("error"),
                "summary": st.get("summary", ""),
            }
        )
    return out


def script_audit_summary(d: Path):
    from .studio_series import latest_script_audit

    a = latest_script_audit(d)
    return {k: a.get(k) for k in ("score", "verdict", "summary", "current", "part_scores")} if a.get("score") is not None else None


def translation(book):
    """Translated parts saved so far, with story breaks, for the reader and download."""
    d = control.safe_child(ROOT / "books", book)
    plan = read_json(d / "series.json", {}) or {}
    tdir = d / "translation"
    total = (plan.get("translation") or {}).get("chunks", 0)
    parts = []
    for i in range(total):
        part = read_json(tdir / f"en-{i:03d}.json", None)
        if part:
            source = read_json(tdir / f"src-{i:03d}.json", []) or []
            parts.append({"i": i, "paragraphs": part.get("paragraphs", []),
                          "source": [x.get("text", "") for x in source],
                          "story_starts": part.get("story_starts", [])})
    meta = read_json(d / "book.json", {}) or {}
    return {"book": book, "title": meta.get("title") or book, "chunks": total, "done": len(parts),
            "stage": plan.get("stage"), "language": (plan.get("localization") or {}).get("source_language"), "parts": parts}


def translation_text(data):
    lines = [data["title"] + " (English translation)", ""]
    for part in data["parts"]:
        starts = {s["paragraph"]: s.get("title") or "New story" for s in part["story_starts"]}
        for k, text in enumerate(part["paragraphs"]):
            if k in starts:
                lines += ["", "=" * 8 + " " + starts[k] + " " + "=" * 8, ""]
            lines += [text, ""]
    return "\n".join(lines)


def feedback_history():
    """Every owner note: Telegram replies (per review job) and notes sent from Studio."""
    import tempfile

    jobs = {}
    db = ROOT / "state/queue.sqlite3"
    if db.exists():
        with tempfile.TemporaryDirectory() as tmp:
            for suffix in ("", "-wal"):
                if Path(str(db) + suffix).exists():
                    shutil.copyfile(Path(str(db) + suffix), Path(tmp) / ("q.sqlite3" + suffix))
            con = sqlite3.connect(Path(tmp) / "q.sqlite3")
            try:
                for jid, state, meta, created in con.execute("SELECT id,state,metadata,created_at FROM jobs"):
                    jobs[jid] = {"state": state, "episode": read_json_str(meta).get("episode"), "created": created}
            finally:
                con.close()
    items = []
    for f in (ROOT / "state/feedback").glob("*.json") if (ROOT / "state/feedback").exists() else []:
        job = jobs.get(f.stem, {})
        for n in read_json(f, []) or []:
            items.append({"source": "Telegram", "by": n.get("by", "owner"), "text": n.get("text", "")[:4000],
                          "at": n.get("at", 0), "applied": bool(n.get("applied")), "episode": job.get("episode"),
                          "version": (job.get("created") or "")[:16].replace("T", " "),
                          "removed": job.get("state") in {"deleted", "superseded"}})
    for f in (ROOT / "production").glob("story-*/owner_notes.json"):
        for text in read_json(f, []) or []:
            items.append({"source": "Studio", "by": "owner", "text": str(text)[:4000], "at": f.stat().st_mtime,
                          "applied": True, "episode": f.parent.name, "version": "", "removed": False})
    return sorted(items, key=lambda n: n["at"], reverse=True)


def queue() -> list[dict]:
    db = ROOT / "state" / "queue.sqlite3"
    if not db.exists():
        return []
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    for suffix in ("", "-wal"):  # copy db + WAL so the read-only mount still shows the latest rows
        src = Path(str(db) + suffix)
        if src.exists():
            shutil.copy(src, tmp / ("q.sqlite3" + suffix))
    con = sqlite3.connect(str(tmp / "q.sqlite3"))
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "SELECT id,title,state,created_at,metadata,publish_at FROM jobs ORDER BY created_at DESC LIMIT 50"
    ).fetchall()
    con.close()
    shutil.rmtree(tmp, ignore_errors=True)
    res = []
    for r in rows:
        meta = read_json_str(r["metadata"])
        res.append(
            {
                "id": r["id"],
                "title": r["title"].split("|")[0].strip(),
                "state": r["state"],
                "created": r["created_at"][:16].replace("T", " "),
                "episode": meta.get("episode"),
                "publish_at": r["publish_at"],
                "platforms": (meta.get("posting_policy") or {}).get("platforms", ["youtube", "facebook"]),
                "note": (meta.get("supervisor") or "")[:220],
            }
        )
    return res


def read_json_str(s):
    try:
        return json.loads(s or "{}")
    except Exception:
        return {}


def audits() -> list[dict]:
    items = []
    for f in (ROOT / "production").glob("story-*/audits.jsonl"):
        for line in f.read_text().splitlines():
            try:
                a = json.loads(line)
            except Exception:
                continue
            items.append(
                {
                    "episode": f.parent.name,
                    "round": a.get("round"),
                    "score": a.get("score"),
                    "scores": a.get("scores", {}),
                    "verdict": a.get("verdict"),
                    "reviewer": a.get("reviewer"),
                    "summary": a.get("summary", ""),
                    "notes": len(a.get("notes", [])),
                    "rules": len(a.get("rule_updates", [])),
                    "engine": len(a.get("engine_issues", [])),
                    "mtime": f.stat().st_mtime,
                }
            )
    return items[-12:][::-1]


def feedback() -> list[dict]:
    fdir = ROOT / "state" / "feedback"
    notes = []
    if fdir.exists():
        for f in fdir.glob("*.json"):
            for n in read_json(f, []) or []:
                notes.append(
                    {
                        "by": n.get("by", "owner"),
                        "text": n.get("text", "")[:400],
                        "at": n.get("at", 0),
                        "applied": n.get("applied", False),
                    }
                )
    return sorted(notes, key=lambda n: n["at"], reverse=True)[:10]


def log_tail(n: int = 400) -> list[str]:
    p = ROOT / "state" / "producer.log"
    if not p.exists():
        return []
    with p.open("rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        fh.seek(max(0, size - 200_000))
        text = fh.read().decode("utf-8", "replace")
    lines = [line.split("\r")[-1] for line in text.splitlines()]
    return [line for line in lines if not NOISE.search(line)][-n:]


def status() -> dict:
    tail = log_tail()
    gl = ROOT / "state" / "gitlog.txt"  # written by deploy/git-sync.sh on the host
    git = (
        gl.read_text().splitlines()
        if gl.exists()
        else sh(["git", "-C", str(ROOT), "log", "-10", "--format=%h|%cr|%s"]).splitlines()
    )
    return {
        "now": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
        "system": system(),
        "activity": activity(tail),
        "provider_limits": __import__("autopipeline.provider_limits", fromlist=["active"]).active(ROOT),
        "episodes": episodes(),
        "queue": queue(),
        "audits": audits(),
        "feedback": feedback(),
        "log": tail[-80:],
        "git": [dict(zip(["hash", "when", "msg"], g.split("|", 2))) for g in git],
        "settings": control.settings(ROOT),
        "books": control.books(ROOT),
        "jobs": control.jobs(ROOT),
        "worker": read_json(ROOT / "state/studio/host.json", {}),
    }


def publishing_review(episode):
    import tempfile
    from .config import CHANNEL_ID, PAGE_ID
    db = ROOT / "state/queue.sqlite3"
    if not db.exists():
        return None
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "q.sqlite3"
        for suffix in ("", "-wal"):
            source = Path(str(db) + suffix)
            if source.exists():
                shutil.copyfile(source, Path(str(copy) + suffix))
        con = sqlite3.connect(copy)
        con.row_factory = sqlite3.Row
        try:
            row = con.execute("SELECT * FROM jobs WHERE json_extract(metadata,'$.episode')=? AND state NOT IN ('superseded','deleted') ORDER BY created_at DESC LIMIT 1", (episode,)).fetchone()
            if not row:
                return None
            metadata = json.loads(row["metadata"])
            policy = metadata.get("posting_policy")
            if policy:
                summary = ("Destinations: " + ", ".join(policy["platforms"]) + ". Channel: " + str(policy.get("youtube_channel") or "n/a") +
                           f". Next {policy['hour']:02d}:{policy.get('minute',0):02d} {policy['timezone']} slot, at least two hours ahead.")
            else:
                summary = f"Legacy destinations: YouTube {CHANNEL_ID or 'not configured'} and Facebook {PAGE_ID or 'not configured'}. Next 16:00 America/New_York slot, at least two hours ahead."
            deliveries = []
            for d in con.execute("SELECT platform,state,receipt FROM deliveries WHERE job_id=?", (row["id"],)):
                receipt = json.loads(d["receipt"] or "{}")
                deliveries.append({"platform": d["platform"], "state": d["state"], "url": receipt.get("url", "")})
            return {"id": row["id"], "state": row["state"], "summary": summary,
                    "policy": policy, "publish_at": row["publish_at"], "deliveries": deliveries}
        finally:
            con.close()


PAGE = Path(__file__).with_name("dashboard.html")
PAGE_ROUTE = re.compile(r"/(?:[A-Za-z0-9._~%-]+(?:/[A-Za-z0-9._~%-]+)*)?/?")
NON_PAGE_PREFIXES = ("/api/", "/media/", "/cover/", "/oauth/")


def is_page_route(path):
    """Client-side routes (dashboard, channels, series, episodes, shared tools) all load the app shell."""
    return bool(PAGE_ROUTE.fullmatch(path)) and not path.startswith(NON_PAGE_PREFIXES) and len(path) <= 300
MAX_UPLOAD = 50 * 1024 * 1024


def password():
    for line in (ROOT / ".secrets/studio_login.txt").read_text().splitlines():
        if line.startswith("password:"):
            return line.split(":", 1)[1].strip()
    raise RuntimeError("Studio password is not configured")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Studio"
    sys_version = ""

    def log_message(self, *args):
        pass

    def cookie(self, name):
        try:
            return SimpleCookie(self.headers.get("Cookie", "")).get(name).value
        except (AttributeError, KeyError, ValueError):
            return ""

    def token(self):
        return self.cookie("btp_s")

    def user(self):
        return Auth(ROOT).user(self.token())

    def authed(self):
        return bool(self.user())

    def require_admin(self):
        user = self.user()
        if not user or user["role"] != "admin":
            raise PermissionError("Administrator access required")
        return user

    def json_body(self):
        data = json.loads(self.read_body(120000))
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object")
        return data

    def ip(self):
        # Traefik overwrites X-Real-IP. Never trust caller-supplied Cloudflare headers.
        return self.headers.get("X-Real-IP") or self.client_address[0]

    def send(self, code, body=b"", ctype="application/json", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        for k, v in {
            "Content-Type": ctype,
            "Content-Length": str(len(body)),
            "Cache-Control": "no-store",
            "X-Frame-Options": "DENY",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Strict-Transport-Security": "max-age=31536000",
            "Permissions-Policy": "camera=(), microphone=()",
            "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; media-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
            **(headers or {}),
        }.items():
            for value in v if isinstance(v, list) else [v]:
                self.send_header(k, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def redirect(self, where, headers=None):
        self.send(303, b"", "text/plain", {"Location": where, **(headers or {})})

    def read_body(self, limit):
        if self.headers.get("Transfer-Encoding"):
            raise ValueError("Chunked uploads are not supported")
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ValueError("Invalid request length") from None
        if size <= 0 or size > limit:
            raise ValueError("Request is empty or too large")
        self.connection.settimeout(60)
        body = self.rfile.read(size)
        if len(body) != size:
            raise ValueError("Incomplete upload; please retry")
        return body

    def do_POST(self):
        try:
            path = urlparse(self.path).path
            if path == "/login":
                form = parse_qs(self.read_body(4096).decode())
                username = (form.get("username") or [""])[0]
                given = (form.get("password") or [""])[0]
                device = self.cookie("btp_d")
                delay = Auth(ROOT).attempt(self.ip(), username, device)
                if delay:
                    self.close_connection = True
                    page = Path(__file__).with_name("studio_login.html").read_text()
                    page = page.replace('role="alert" hidden', 'role="alert"').replace(
                        "The username or password didn’t match. Please try again.",
                        "Too many attempts. Try again in 15 minutes.",
                    )
                    return self.send(429, page, "text/html; charset=utf-8", {"Retry-After": str(delay)})
                auth = Auth(ROOT)
                tok = auth.login(username, given, self.ip())
                if not tok:
                    auth.failure(self.ip(), username, device)
                    return self.redirect("/login?error=1")
                user = auth.user(tok)
                cookies = [f"btp_s={tok}; Max-Age={SESSION_LIFE}; Path=/; HttpOnly; Secure; SameSite=Lax"]
                if auth.trusted_user(device) != user["id"]:
                    remembered = auth.remember_device(user["id"])
                    cookies.append(f"btp_d={remembered}; Max-Age={DEVICE_LIFE}; Path=/login; HttpOnly; Secure; SameSite=Lax")
                return self.redirect("/dashboard", {"Set-Cookie": cookies})
            if not self.authed():
                self.close_connection = True
                return self.send(401, {"error": "Sign in to continue"})
            origin = self.headers.get("Origin")
            # Next.js rewrites set Host to studio-api:8787; the public host is in X-Forwarded-Host.
            expected = "https://" + (self.headers.get("X-Forwarded-Host") or self.headers.get("Host", ""))
            if origin and origin != expected:
                self.close_connection = True
                return self.send(403, {"error": "Invalid request origin"})
            if not hmac.compare_digest(self.headers.get("X-CSRF-Token", ""), Auth.csrf(self.token())):
                self.close_connection = True
                return self.send(403, {"error": "Session changed. Reload and retry."})
            if path == "/api/logout":
                Auth(ROOT).revoke(self.token())
                return self.send(
                    200,
                    {"ok": True},
                    headers={"Set-Cookie": "btp_s=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Lax"},
                )
            if path == "/api/users":
                actor = self.require_admin()
                message = Auth(ROOT).manage(actor, self.json_body())
                return self.send(200, {"message": message})
            if path == "/api/password":
                data = self.json_body()
                Auth(ROOT).change_password(self.user(), data.get("current", ""), data.get("password", ""))
                return self.send(200, {"message": "Password changed. Sign in again.", "reauthenticate": True})
            if path == "/api/translation/comment":
                user = self.user()
                data = self.json_body()
                book_id = data.get("book", "")
                if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", book_id):
                    raise ValueError("Invalid book ID")
                text = str(data.get("text", ""))[:2000].strip()
                if not text:
                    raise ValueError("Comment cannot be empty")
                part = int(data.get("part", -1))
                paragraph = data.get("paragraph")
                d = control.safe_child(ROOT / "books", book_id)
                comments = read_json(d / "translation_comments.json", [])
                comments.append({
                    "id": uuid.uuid4().hex[:12],
                    "part": part,
                    "paragraph": paragraph,
                    "text": text,
                    "by": user.get("username", "unknown"),
                    "at": time.time(),
                    "resolved": False,
                })
                control.atomic_json(d / "translation_comments.json", comments)
                return self.send(200, {"message": "Comment saved"})
            if path == "/api/book/title":
                self.require_admin()
                data = self.json_body()
                book_id = data.get("id", "")
                if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", book_id):
                    raise ValueError("Invalid book ID")
                title = str(data.get("title", ""))[:150].strip()
                if not title:
                    raise ValueError("Title cannot be empty")
                d = control.safe_child(ROOT / "books", book_id)
                meta = read_json(d / "book.json", {})
                if not meta:
                    raise ValueError("Book not found")
                meta["title"] = title
                control.atomic_json(d / "book.json", meta)
                return self.send(200, {"message": "Title updated"})
            if path == "/api/roles":
                actor = self.require_admin()
                from .studio_store import save_role, Store
                data = self.json_body()
                result = save_role(ROOT, data)
                Store(ROOT).event(actor["id"], "role_assigned", data["role"])
                return self.send(200, {"message": "Role assignment saved", "item": result})
            if path == "/api/profiles":
                actor = self.require_admin()
                from .studio_store import save_profile, Store
                row = save_profile(ROOT, self.json_body())
                Store(ROOT).event(actor["id"], "profile_saved", row["id"])
                return self.send(200, {"message": "Profile saved", "item": row})
            if path == "/api/skills/save":
                actor = self.require_admin()
                from .studio_packages import save_skill
                from .studio_store import Store
                result = save_skill(ROOT, self.json_body())
                Store(ROOT).event(actor["id"], "skill_saved", result["id"])
                return self.send(200, {"message": "Skill saved", "item": result})
            if path == "/api/providers/input":
                self.require_admin()
                from .studio_connections import input_to
                data = self.json_body()
                input_to(ROOT, data.get("id", ""), data)
                return self.send(200, {"message": "Input sent to the official sign-in process"})
            if path == "/api/google/config":
                self.require_admin()
                from .studio_google import configure
                configure(ROOT, self.json_body())
                return self.send(200, {"message": "Google OAuth client saved securely"})
            if path == "/api/google/start":
                actor = self.require_admin()
                from .studio_google import begin
                return self.send(200, {"url": begin(ROOT, actor["id"])})
            if path == "/api/facebook/connect":
                self.require_admin()
                from .studio_publish import connect_facebook
                row = connect_facebook(ROOT, self.json_body())
                return self.send(200, {"message": "Facebook Page verified and connected", "item": row})
            if path == "/api/pipelines":
                actor = self.require_admin()
                from .studio_pipelines import save
                from .studio_store import Store
                row = save(ROOT, self.json_body())
                Store(ROOT).event(actor["id"], "pipeline_saved", row["id"])
                return self.send(200, {"message": "Posting pipeline saved", "item": row})
            if path == "/api/upload":
                authorize(self.user(), "import")
                body = self.read_body(MAX_UPLOAD)
                if not body.startswith(b"%PDF-"):
                    raise ValueError("Choose a PDF file")
                ident = "book-" + uuid.uuid4().hex[:12]
                folder = control.studio_dir(ROOT) / "uploads"
                folder.mkdir(parents=True, exist_ok=True)
                file = folder / (ident + ".pdf")
                file.write_bytes(body)
                title = unquote(self.headers.get("X-Book-Title", "Untitled book"))[:150]
                try:
                    job = control.submit(ROOT, "import", {"id": ident, "title": title}, actor=self.user())
                except Exception:
                    file.unlink(missing_ok=True)
                    raise
                return self.send(
                    202,
                    {"job": job["id"], "book": ident, "message": "PDF uploaded. Extracting text on the studio server."},
                )
            if path == "/api/action":
                data = self.json_body()
                job = control.submit(ROOT, data.get("action"), data.get("data", {}), actor=self.user())
                return self.send(202, {"job": job["id"], "message": "Request queued"})
            self.send(404, {"error": "Not found"})
        except PermissionError as exc:
            self.close_connection = True
            self.send(403, {"error": str(exc)})
        except (ValueError, TypeError, KeyError) as exc:
            self.close_connection = True
            self.send(400, {"error": str(exc)[:250]})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self.close_connection = True
            self.send(500, {"error": "The request failed. Check Studio worker status and retry."})

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            assets = {"/studio.css": "studio.css", "/studio.js": "studio.js", "/platform.js": "platform.js"}
            if path == "/oauth/google/callback":
                from .studio_google import receive, exchange
                query = parse_qs(parsed.query)
                if query.get("error"):
                    return self.redirect("/connections")
                ident, user_id = receive(ROOT, query.get("state", [""])[0], query.get("code", [""])[0])
                actor = Auth(ROOT).user_by_id(user_id)
                authorize(actor, "google_exchange")
                exchange(ROOT, ident)
                return self.redirect("/connections?google=connected")
            if path in assets:
                file = Path(__file__).with_name(assets[path])
                data = file.read_bytes()
                ctype = mimetypes.guess_type(str(file))[0] or "text/plain"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-cache, must-revalidate")
                self.end_headers()
                self.wfile.write(data)
                return
            if path == "/login":
                return self.send(
                    200,
                    Path(__file__).with_name("studio_login.html").read_bytes(),
                    "text/html; charset=utf-8",
                )
            if not self.authed():
                if path.startswith("/api/"):
                    return self.send(401, {"error": "Sign in to continue"})
                return self.redirect("/login")
            if is_page_route(path):
                here = Path(__file__).parent
                ver = str(int(max((here / n).stat().st_mtime for n in ("studio.js", "platform.js", "studio.css"))))
                html = PAGE.read_text().replace('.js"', '.js?v=' + ver + '"').replace('.css"', '.css?v=' + ver + '"')
                return self.send(200, html.encode(), "text/html; charset=utf-8")
            if path == "/api/me":
                return self.send(200, {"csrf": Auth.csrf(self.token()), "user": self.user()})
            if path == "/api/status":
                from .studio_store import public_platform
                user = self.user()
                return self.send(200, status() | {"me": user, "platform": public_platform(ROOT, user["role"] == "admin")})
            if path == "/api/users":
                self.require_admin()
                return self.send(200, {"users": Auth(ROOT).users()})
            if path == "/api/providers/session":
                self.require_admin()
                from .studio_connections import view
                return self.send(200, view(ROOT, parse_qs(parsed.query).get("id", [""])[0]))
            if path == "/api/google/files":
                self.require_admin()
                from .studio_google import drive_files
                return self.send(200, {"files": drive_files(ROOT, parse_qs(parsed.query).get("connection", [""])[0])})
            if path == "/api/book":
                book_id = parse_qs(parsed.query).get("id", [""])[0]
                if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", book_id):
                    return self.send(400, {"error": "Invalid book ID"})
                d = control.safe_child(ROOT / "books", book_id)
                meta = read_json(d / "book.json", {})
                if not meta:
                    return self.send(404, {"error": "Book not found"})
                pages = read_json(d / "pages.json", [])
                page_num = int(parse_qs(parsed.query).get("page", ["0"])[0])
                per_page = 10
                total_pages = len(pages)
                start = page_num * per_page
                page_slice = pages[start:start + per_page] if pages else []
                return self.send(200, {
                    "id": book_id,
                    "title": meta.get("title", book_id),
                    "status": meta.get("status", "unknown"),
                    "pages": total_pages,
                    "characters": meta.get("characters", 0),
                    "preview": meta.get("preview", ""),
                    "error": meta.get("error"),
                    "pdf": (d / "source.pdf").exists(),
                    "has_text": (d / "source.txt").exists(),
                    "page_data": page_slice,
                    "page_num": page_num,
                    "per_page": per_page,
                    "created": meta.get("created"),
                })
            if path == "/api/reference":
                name = parse_qs(parsed.query).get("skill", [""])[0]
                if name not in {"director", "novel", "a4"}:
                    raise ValueError("Unknown skill")
                file = ROOT / "state/studio/references" / (name + ".md")
                return self.send(200, {"name": name, "text": file.read_text()})
            if path == "/api/translation":
                query = parse_qs(parsed.query)
                data = translation(query.get("book", [""])[0])
                if query.get("format", [""])[0] == "txt":
                    name = re.sub(r"[^A-Za-z0-9_-]+", "-", data["book"])[:60] + "-english.txt"
                    return self.send(200, translation_text(data), "text/plain; charset=utf-8",
                                     {"Content-Disposition": f'attachment; filename="{name}"'})
                return self.send(200, data)
            if path in {"/api/translation/summary", "/api/translation/part"}:
                q = parse_qs(parsed.query)
                book_id = q.get("book", [""])[0]
                if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", book_id):
                    return self.send(400, {"error": "Invalid book ID"})
                from . import studio_series as series
                if path.endswith("summary"):
                    return self.send(200, series.translation_summary(ROOT, book_id))
                return self.send(200, series.translation_part(ROOT, book_id, int(q.get("part", ["0"])[0])))
            if path == "/api/translation/comments":
                book_id = parse_qs(parsed.query).get("book", [""])[0]
                if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", book_id):
                    return self.send(400, {"error": "Invalid book ID"})
                d = control.safe_child(ROOT / "books", book_id)
                comments = read_json(d / "translation_comments.json", [])
                return self.send(200, {"comments": comments})
            if path == "/api/feedback":
                return self.send(200, {"items": feedback_history()})
            if path == "/api/skill-proposal":
                self.require_admin()
                ident = parse_qs(parsed.query).get("id", [""])[0]
                file = control.safe_child(ROOT / "state/studio/skill-proposals", ident).with_suffix(".json")
                return self.send(200, read_json(file, {}) or {})
            if path == "/api/proposal":
                return self.send(200, control.read_json(ROOT / "state/studio/proposal.json", {}))
            if path == "/api/rules":
                name = parse_qs(parsed.query).get("file", ["DIRECTION.md"])[0]
                if name not in control.RULE_FILES:
                    raise ValueError("Unknown rule file")
                body = (ROOT / "production" / name).read_bytes()
                return self.send(
                    200, {"file": name, "text": body.decode(), "version": hashlib.sha256(body).hexdigest()}
                )
            if path == "/api/episode/resources":
                ident = parse_qs(parsed.query).get("id", [""])[0]
                ep = control.safe_child(ROOT / "production", ident)
                story = read_json(ep / "story.json", {})
                if not story:
                    raise FileNotFoundError("Episode not found")
                def stamp(seconds):
                    millis = max(0, round(float(seconds) * 1000))
                    return f"{millis//3600000:02}:{millis//60000%60:02}:{millis//1000%60:02},{millis%1000:03}"
                timeline = read_json(ep / "timeline.json", {})
                subtitles = []
                for segment in timeline.get("segments", []):
                    if segment.get("text") and "start" in segment and "end" in segment:
                        subtitles.append(f"{len(subtitles)+1}\n{stamp(segment['start'])} --> {stamp(segment['end'])}\n{segment['text']}\n")
                caption = (ep / "caption.txt").read_text() if (ep / "caption.txt").exists() else story.get("summary", "")
                missing = []
                with tempfile.TemporaryFile() as archive:
                    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as bundle:
                        for source, target in [("episode.mp4", "video.mp4"), ("cover.png", "thumbnail.png"), ("credits.txt", "credits.txt")]:
                            if (ep / source).is_file():
                                bundle.write(ep / source, target)
                            else:
                                missing.append(target)
                        bundle.writestr("title.txt", story.get("title", ident))
                        bundle.writestr("caption.txt", caption)
                        bundle.writestr("description.txt", story.get("description") or caption)
                        if subtitles:
                            bundle.writestr("subtitles.srt", "\n".join(subtitles))
                        else:
                            missing.append("subtitles.srt")
                        bundle.writestr("README.txt", "Manual upload resources. Downloading does not approve or publish this episode.\n" + ("Not available yet: " + ", ".join(missing) if missing else "All resources included.") + "\nSubtitles use the episode timeline; review before publishing.")
                    size = archive.tell()
                    archive.seek(0)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Length", str(size))
                    self.send_header("Content-Disposition", f'attachment; filename="{ident}-resources.zip"')
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    shutil.copyfileobj(archive, self.wfile)
                return
            if path == "/api/episode":
                from .studio_series import latest_script_audit, script_hash
                ident = parse_qs(parsed.query).get("id", [""])[0]
                ep = control.safe_child(ROOT / "production", ident)
                audits = []
                hist = ep / "audits.jsonl"
                if hist.exists():
                    for line in hist.read_text().splitlines()[-20:]:
                        try:
                            audits.append(json.loads(line))
                        except ValueError:
                            pass
                return self.send(
                    200,
                    {
                        "story": read_json(ep / "story.json", {}),
                        "script_version": script_hash(ep),
                        "source": (ep / "source.txt").read_text(errors="replace")[:60000] if (ep / "source.txt").exists() else "",
                        "script_audit": latest_script_audit(ep),
                        "audio_parts": fresh_audio_parts(ep),
                        "render_parts": len(list((ep / "render_parts").glob("part-*.mp4"))),
                        "publishing": publishing_review(ident),
                        "audits": audits,
                        "video_audit_current": video_audit_current(ep),
                        "state": read_json(ep / "state.json", {}),
                    },
                )
            match = re.fullmatch(r"/cover/(story-[0-9]+)\.png", path)
            if match:
                ep = control.safe_child(ROOT / "production", match[1])
                if (ep / "cover.png").exists():
                    return self.send(200, (ep / "cover.png").read_bytes(), "image/png")
            match = re.fullmatch(r"/media/(story-[0-9]+)/episode\.mp4", path)
            if match:
                ep = control.safe_child(ROOT / "production", match[1])
                return self.video(ep / "episode.mp4")
            self.send(404, {"error": "Not found"})
        except PermissionError as exc:
            self.send(403, {"error": str(exc)})
        except (ValueError, FileNotFoundError) as exc:
            self.send(404, {"error": str(exc)[:150]})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self.send(500, {"error": "Studio data could not be loaded. Retry in a moment."})

    def video(self, file):
        size = file.stat().st_size
        start, end, code = 0, size - 1, 200
        range_header = self.headers.get("Range")
        if range_header:
            m = re.fullmatch(r"bytes=(\d+)-(\d*)", range_header)
            if not m:
                return self.send(416, b"", headers={"Content-Range": f"bytes */{size}"})
            start = int(m[1])
            end = min(int(m[2]) if m[2] else size - 1, size - 1)
            if not 0 <= start <= end < size:
                return self.send(416, b"", headers={"Content-Range": f"bytes */{size}"})
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "private, no-store")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        with file.open("rb") as stream:
            stream.seek(start)
            left = end - start + 1
            while left:
                data = stream.read(min(left, 256 * 1024))
                if not data:
                    break
                self.wfile.write(data)
                left -= len(data)


def main():
    global ROOT
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=ROOT)
    ap.add_argument("--port", type=int, default=8787)
    a = ap.parse_args()
    ROOT = a.root.expanduser().resolve()
    os.umask(0o077)
    Auth(ROOT)
    ThreadingHTTPServer((os.environ.get("BIND", "127.0.0.1"), a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
