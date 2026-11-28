"""Official CLI subscription authentication, proxied through a bounded private PTY."""

import fcntl
import json
import os
import pty
import re
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

from .studio_control import atomic_json, read_json, safe_child, studio_dir
from .studio_store import PROVIDERS, Store, new_id


def binary(root, provider):
    if provider == "codex":
        paths = [Path(root) / "tools/codex-runtime/node_modules/.bin/codex", Path.home() / ".local/bin/codex"]
    else:
        paths = [Path.home() / ".local/bin" / provider]
    return next((str(p) for p in paths if p.is_file()), None)


def subscription_env():
    env = dict(os.environ)
    for key in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "AGY_ADC_AUTH",
        "GOOGLE_GENAI_USE_VERTEXAI",
    ):
        env.pop(key, None)
    env.update(TERM="xterm-256color", NO_COLOR="1", BROWSER="/bin/true", SSH_CONNECTION="studio browser 0 0")
    return env


def refresh(root, provider=None):
    store = Store(root)
    for name in [provider] if provider else sorted(PROVIDERS):
        if name not in PROVIDERS:
            raise ValueError("Unsupported provider")
        cli = binary(root, name)
        item = {
            "name": {
                "claude": "Claude subscription",
                "codex": "ChatGPT subscription",
                "agy": "Antigravity subscription",
            }[name],
            "installed": bool(cli),
            "connected": False,
            "models": [],
            "checked": time.time(),
        }
        if cli:
            try:
                cmd = (
                    [cli, "auth", "status", "--json"]
                    if name == "claude"
                    else [cli, "login", "status"]
                    if name == "codex"
                    else [cli, "models"]
                )
                res = subprocess.run(
                    cmd, env=subscription_env(), capture_output=True, text=True, timeout=25, check=False
                )
                if name == "claude":
                    result = json.loads(res.stdout)
                    item.update(
                        connected=bool(result.get("loggedIn") and result.get("authMethod") == "claude.ai"),
                        email=result.get("email"),
                        expires=result.get("loginExpiresAt"),
                        plan=result.get("subscriptionType"),
                        models=[
                            {"id": "opus", "name": "Opus"},
                            {"id": "sonnet", "name": "Sonnet"},
                            {"id": "haiku", "name": "Haiku"},
                        ],
                    )
                elif name == "codex":
                    item["connected"] = res.returncode == 0 and "chatgpt" in (res.stdout + res.stderr).lower()
                    item["models"] = [{"id": "auto", "name": "Subscription default"}]
                else:
                    rows = []
                    for line in res.stdout.splitlines():
                        parts = line.split("\t", 1)
                        if len(parts) == 2 and re.fullmatch(r"[a-zA-Z0-9._-]+", parts[0]):
                            rows.append({"id": parts[0], "name": parts[1][:100]})
                    item.update(connected=res.returncode == 0 and bool(rows), models=rows)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                item["message"] = "Sign-in check unavailable. Start or refresh the connection."
        else:
            item["message"] = "CLI is not installed on this server"
        store.put("providers", name, item)
    return "Provider connections refreshed"


def start(root, provider, actor, disconnect=False):
    if provider not in PROVIDERS or not binary(root, provider):
        raise ValueError("Provider CLI is not installed")
    folder = studio_dir(root) / "auth-sessions"
    folder.mkdir(parents=True, exist_ok=True)
    for f in folder.glob("auth-*.json"):
        old = read_json(f, {})
        if (
            old.get("provider") == provider
            and old.get("status") in {"starting", "running"}
            and time.time() - old.get("created", 0) < 900
        ):
            return old["id"]
    ident = new_id("auth")
    session = {
        "id": ident,
        "provider": provider,
        "actor": actor,
        "created": time.time(),
        "status": "starting",
        "disconnect": bool(disconnect),
        "output": "Starting official provider sign-in…",
        "urls": [],
    }
    atomic_json(folder / (ident + ".json"), session)
    with (folder / (ident + ".log")).open("ab") as log:
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "autopipeline.studio_connections",
                "--root",
                str(root),
                "--session",
                ident,
            ],
            cwd=root,
            env=subscription_env(),
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
    return ident


def input_to(root, ident, data):
    folder = studio_dir(root) / "auth-sessions"
    path = safe_child(folder, ident).with_suffix(".json")
    session = read_json(path, {})
    if session.get("status") not in {"starting", "running"}:
        raise ValueError("This sign-in session has ended. Start a new one.")
    if session.get("provider") == "agy" and not data.get("cancel"):
        raise ValueError("Antigravity sign-in does not accept browser text input")
    text = data.get("text", "")
    if not isinstance(text, str) or len(text) > 4096:
        raise ValueError("Verification input is too long")
    action = "cancel" if data.get("cancel") else "input"
    atomic_json(folder / (ident + ".input.json"), {"action": action, "text": text})


def view(root, ident):
    path = safe_child(studio_dir(root) / "auth-sessions", ident).with_suffix(".json")
    data = read_json(path)
    if not data:
        raise ValueError("Sign-in session not found")
    if time.time() - data.get("created", 0) > 900:
        data.update(
            output="Sign-in output expired. Refresh connection status or start a new sign-in.", urls=[]
        )
        atomic_json(path, data)
    return data


def run_session(root, ident):
    root = Path(root)
    folder = studio_dir(root) / "auth-sessions"
    path = safe_child(folder, ident).with_suffix(".json")
    data = read_json(path, {})
    name = data.get("provider")
    cli = binary(root, name)
    with (folder / (name + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            atomic_json(
                path, data | {"status": "failed", "output": "Another sign-in for this provider is running."}
            )
            return
        if data.get("disconnect") and name in {"claude", "codex"}:
            cmd = [cli, "auth", "logout"] if name == "claude" else [cli, "logout"]
        else:
            cmd = (
                [cli, "auth", "login", "--claudeai"]
                if name == "claude"
                else [cli, "login", "--device-auth"]
                if name == "codex"
                else [cli]
            )
        master, slave = pty.openpty()
        proc = subprocess.Popen(
            cmd,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=subscription_env(),
            cwd=root / "state/studio",
            start_new_session=True,
            close_fds=True,
        )
        os.close(slave)
        output = b""
        data["status"] = "running"
        atomic_json(path, data)
        deadline = time.monotonic() + 600
        logout_sent = False
        try:
            while time.monotonic() < deadline:
                ready, _, _ = select.select([master], [], [], 0.3)
                if ready:
                    try:
                        chunk = os.read(master, 65536)
                        output = (output + chunk)[-65536:]
                    except OSError:
                        break
                    text = output.decode("utf-8", "replace")
                    text = re.sub(r"\x1b\][^\x07]*(?:\x07|\x1b\\)", "", text)
                    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text).replace("\r", "\n")
                    urls = re.findall(r"https://[^\s<>\x00-\x1f]+", text)
                    allowed = []
                    from urllib.parse import urlparse

                    for url in urls:
                        host = urlparse(url.rstrip(").,")).hostname or ""
                        if host in {
                            "auth.openai.com",
                            "chatgpt.com",
                            "claude.ai",
                            "console.anthropic.com",
                            "accounts.google.com",
                            "antigravity.google",
                            "antigravity.google.com",
                        }:
                            allowed.append(url.rstrip(").,"))
                    data.update(
                        output=text[-20000:], urls=list(dict.fromkeys(allowed))[-4:], updated=time.time()
                    )
                    atomic_json(path, data)
                inp = folder / (ident + ".input.json")
                if inp.exists():
                    command = read_json(inp, {})
                    inp.unlink(missing_ok=True)
                    if command.get("action") == "cancel":
                        data["status"] = "cancelled"
                        break
                    os.write(master, (str(command.get("text", ""))[:4096] + "\r").encode())
                if (
                    name == "agy"
                    and data.get("disconnect")
                    and not logout_sent
                    and time.monotonic() > deadline - 597
                ):
                    os.write(master, b"/logout\r")
                    logout_sent = True
                if proc.poll() is not None:
                    break
            if data["status"] != "cancelled":
                data["status"] = "complete" if proc.poll() == 0 else "ended"
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
            os.close(master)
            (folder / (ident + ".input.json")).unlink(missing_ok=True)
            data["updated"] = time.time()
            atomic_json(path, data)
            refresh(root, name)


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, required=True)
    ap.add_argument("--session", required=True)
    args = ap.parse_args()
    os.umask(0o077)
    run_session(args.root, args.session)
