import argparse
import fcntl
import getpass
import json
import os
import time
from pathlib import Path

from .config import META_APP_ID, PAGE_ID, Config, private_json
from .errors import SetupError
from .publish import SCOPES, check_page, graph, publish_pending, youtube_client
from .queue import Queue, fingerprint
from .telegram import Telegram


def configure(root: Path) -> None:
    path = root / ".secrets/config.json"
    previous = json.loads(path.read_text()) if path.exists() else {}
    token = getpass.getpass("Telegram bot token (hidden; blank keeps existing): ")
    owner = input("Your numeric Telegram user ID: ").strip()
    page = getpass.getpass("Facebook PAGE token (hidden; optional for now): ")
    data = {**previous, "bot_token": token or previous.get("bot_token", ""),
            "owner_id": int(owner or previous.get("owner_id", 0)),
            "page_token": page or previous.get("page_token", "")}
    if data["owner_id"] <= 0 or not data["bot_token"]:
        raise ValueError("A bot token and your numeric user ID are required")
    private_json(path, data)
    print("Private configuration saved. No publishing performed.")


def auth(cfg: Config, client_file: Path) -> None:
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(str(client_file), SCOPES)
    print("Choose the channel OWNER's Google account, then Beyond The Pages if a channel picker appears.")
    try:
        creds = flow.run_local_server(
            port=0, prompt="select_account consent", access_type="offline", timeout_seconds=300,
        )
    except Exception as exc:
        raise SetupError(
            f"Google browser sign-in/token exchange failed ({type(exc).__name__}). "
            "Close old sign-in tabs, rerun this command, and complete only the newly opened sign-in. "
            "If Google shows an error page, report its error code, not the callback URL or tokens."
        ) from None
    print("Google sign-in completed; checking YouTube channel identity...")
    try:
        youtube_client(cfg, creds)
    except SetupError:
        raise
    except Exception as exc:
        status = getattr(getattr(exc, "resp", None), "status", None)
        status = str(status) if isinstance(status, int) else "unavailable"
        raise SetupError(
            f"Google sign-in succeeded but the YouTube API check failed "
            f"({type(exc).__name__}, HTTP {status}). Check that YouTube Data API v3 is enabled "
            "in your Google Cloud project and both requested permissions were allowed. "
            "The login was not saved; no video was uploaded."
        ) from None
    if not creds.refresh_token:
        raise SetupError("Google did not issue an offline refresh token. Rerun and allow offline access.")
    private_json(cfg.credentials, json.loads(creds.to_json()))
    print("Target YouTube channel verified and login saved.")


def facebook_auth(root: Path) -> None:
    import requests

    app_id = META_APP_ID or input("Meta app ID from your Facebook developer app (blank keeps prior): ").strip()
    user_token = getpass.getpass("Facebook user access token from the new app (hidden): ")
    app_secret = getpass.getpass("Your Facebook app secret (hidden): ")
    exchange = requests.get("https://graph.facebook.com/v27.0/oauth/access_token", params={
        "grant_type": "fb_exchange_token", "client_id": app_id,
        "client_secret": app_secret, "fb_exchange_token": user_token,
    }, timeout=30).json()
    if not exchange.get("access_token"):
        code = exchange.get("error", {}).get("code")
        code = str(code) if isinstance(code, int) else "unknown"
        raise SetupError(
            f"Facebook token exchange failed (API code {code}). Use the user token and app secret "
            f"from your Facebook app (ID {app_id}); do not use the Telegram bot token."
        )
    cfg = Config(root, "", 0, page_token=exchange["access_token"])
    page_id = PAGE_ID or input("Numeric target Facebook Page ID (blank keeps prior): ").strip()
    target = graph(cfg, "GET", page_id, params={"fields": "id,name"})
    pages = graph(cfg, "GET", "me/accounts", params={"fields": "id,name,access_token", "limit": 100})
    page = next((p for p in pages.get("data", []) if p["id"] == target.get("id")), None)
    if not page:
        raise SetupError("The supplied Facebook login does not grant access to the target Page")
    cfg.page_token = page["access_token"]
    cfg.facebook_api_page_id = page["id"]
    check_page(cfg)
    path = root / ".secrets/config.json"
    data = json.loads(path.read_text()) if path.exists() else {"bot_token": "", "owner_id": 0}
    data.update(page_token=cfg.page_token, facebook_api_page_id=cfg.facebook_api_page_id)
    private_json(path, data)
    print(f"Facebook Page verified: {page['name']} ({page['id']}). Token stored privately.")


def worker(cfg: Config) -> None:
    queue = Queue(cfg)
    lock = (cfg.state / "worker.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise ValueError("A worker is already running") from None
    bot = Telegram(cfg, queue=queue)
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} Worker started (pid {os.getpid()})", flush=True)
    with queue.db:
        queue.db.execute("UPDATE deliveries SET state='uncertain' WHERE state='sending'")
        queue.db.execute("UPDATE jobs SET state='review_uncertain' WHERE state='sending'")
    while True:
        try:
            # Web-approved publishing continues even if Telegram is unavailable.
            publish_pending(queue, cfg)
            for job in queue.db.execute("SELECT * FROM jobs WHERE state='new'").fetchall():
                with queue.db:
                    queue.db.execute("UPDATE jobs SET state='sending' WHERE id=?", (job["id"],))
                try:
                    if fingerprint(Path(job["media"])) != job["sha256"]:
                        raise ValueError("Media changed before review")
                    bot.message(f"Review metadata — {job['id']}\n{job['title']}\n\n{job['description']}")
                    message_id = bot.preview(job)
                    with queue.db:
                        queue.db.execute("UPDATE jobs SET state='review',message_id=? WHERE id=?",
                                         (message_id, job["id"]))
                except Exception as exc:
                    with queue.db:
                        queue.db.execute("UPDATE jobs SET state='review_uncertain' WHERE id=?", (job["id"],))
                    try:
                        bot.message(f"Beyond the Page worker failed to send preview for {job['title']} ({type(exc).__name__}).")
                    except Exception:
                        pass
            for update in bot.updates(int(queue.setting("telegram_offset"))):
                bot.handle(queue, update)
                queue.save_setting("telegram_offset", str(update["update_id"] + 1))
            for job in queue.db.execute("SELECT * FROM jobs WHERE state='approved'").fetchall():
                deliveries = [dict(r) for r in queue.db.execute(
                    "SELECT platform,state,receipt FROM deliveries WHERE job_id=? ORDER BY platform", (job["id"],))]
                status = json.dumps(deliveries, sort_keys=True)
                key = f"notified:{job['id']}"
                if queue.setting(key, "") != status:
                    lines = [f"{job['title']} — {job['publish_at']}"]
                    for delivery in deliveries:
                        receipt = json.loads(delivery["receipt"] or "{}")
                        lines.append(f"{delivery['platform']}: {delivery['state']} {receipt.get('url', '')}")
                    lines.append("Blocked/uncertain uploads require inspection; they are not retried automatically.")
                    bot.message("\n".join(lines))
                    queue.save_setting(key, status)
        except Exception as exc:
            # Network exception strings can contain bot URLs or access tokens.
            # Only our own Telegram RuntimeError text is known to be secret-free.
            detail = str(exc) if isinstance(exc, RuntimeError) and str(exc).startswith("Telegram ") else ""
            print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} Worker operation failed ({type(exc).__name__})"
                  f"{': ' + detail if detail else ''}; no response or credentials logged.", flush=True)
            time.sleep(15)


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Beyond the Page — approve before scheduling")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("configure")
    commands.add_parser("worker")
    commands.add_parser("status")
    commands.add_parser("doctor")
    commands.add_parser("facebook-auth")
    login = commands.add_parser("youtube-auth")
    login.add_argument("client_file", type=Path)
    enqueue = commands.add_parser("enqueue")
    enqueue.add_argument("video", type=Path)
    enqueue.add_argument("metadata", type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    try:
        if args.command == "configure":
            configure(root)
            return
        if args.command == "youtube-auth":
            auth(Config(root, "", 0), args.client_file)
            return
        if args.command == "facebook-auth":
            facebook_auth(root)
            return
        cfg = Config.load(root)
        if args.command == "worker":
            worker(cfg)
        elif args.command == "enqueue":
            print(Queue(cfg).enqueue(args.video, json.loads(args.metadata.read_text())))
        elif args.command == "status":
            queue = Queue(cfg)
            jobs = queue.db.execute("SELECT id,title,state,publish_at FROM jobs ORDER BY created_at").fetchall()
            deliveries = queue.db.execute("SELECT job_id,platform,state,receipt FROM deliveries").fetchall()
            print(json.dumps({"jobs": [dict(r) for r in jobs], "deliveries": [dict(r) for r in deliveries]}, indent=2))
        elif args.command == "doctor":
            bot = Telegram(cfg)
            identity = bot.call("getMe", {})
            print(f"Telegram: @{identity['username']}")
            for name, check in (("YouTube", youtube_client), ("Facebook", check_page)):
                try:
                    check(cfg)
                    print(f"{name}: destination verified")
                except Exception:
                    print(f"{name}: NOT READY (credentials or destination mismatch)")
    except SetupError as exc:
        print(f"Setup failed: {exc}")
        raise SystemExit(1) from None
    except Exception as exc:
        print(f"Command failed ({type(exc).__name__}); secret-bearing diagnostics omitted.")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
