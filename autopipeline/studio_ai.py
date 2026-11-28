"""Subscription CLI execution for assigned production roles; no paid API-key route."""

import subprocess
import tempfile
from pathlib import Path

from .studio_connections import binary, subscription_env
from .studio_store import role_context


def tokenharbor_env() -> dict:
    """Claude gateway settings from the local Token Harbor install, reviewer role only. Values never logged."""
    path = Path.home() / ".tokenharbor" / "env.sh"
    if not path.exists():
        return {}
    out = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line.startswith("export ") and "=" in line:
            key, value = line[len("export "):].split("=", 1)
            if key in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"):
                out[key] = value.strip().strip(chr(34) + chr(39))
    return out if len(out) == 2 else {}


def call(root, role, prompt, assignment, images=None):
    provider = assignment["provider"]
    cli = binary(root, provider)
    if not cli:
        raise RuntimeError("The selected subscription CLI is not installed")
    model = assignment.get("model", "auto")
    env = subscription_env()
    if role == "reviewer" and provider == "claude":
        env.update(tokenharbor_env())
    with tempfile.TemporaryDirectory(prefix="studio-ai-", dir=Path(root) / "state/studio") as work:
        work = Path(work)
        if provider == "codex":
            out = work / "result.txt"
            cmd = [
                cli,
                "exec",
                "--skip-git-repo-check",
                "--ephemeral",
                "--sandbox",
                "read-only",
                "--disable",
                "shell_tool",
                "--disable",
                "unified_exec",
                "--disable",
                "apps",
                "--disable",
                "browser_use",
                "--disable",
                "image_generation",
                "--disable",
                "multi_agent",
                "--disable",
                "multi_agent_v2",
                "--output-last-message",
                str(out),
                "--cd",
                str(work),
            ]
            if model != "auto":
                cmd.extend(["--model", model])
            for image in (images or [])[:20]:
                cmd.extend(["--image", str(image)])
            cmd.append("-")
            response = subprocess.run(
                cmd,
                input=prompt,
                capture_output=True,
                text=True,
                env=env,
                cwd=work,
                timeout=1800,
                check=False,
            )
            text = out.read_text() if out.exists() else response.stdout
        elif provider == "claude":
            cmd = [cli, "-p", "--output-format", "text", "--model", "opus" if model == "auto" else model]
            if images:
                cmd.extend(["--allowedTools", "Read", "--add-dir", str(Path(images[0]).parent)])
                prompt += "\nRead only these review images: " + "\n".join(str(p) for p in images)
            else:
                cmd.extend(["--tools", ""])
            response = subprocess.run(
                cmd,
                input=prompt,
                capture_output=True,
                text=True,
                env=env,
                cwd=work,
                timeout=1800,
                check=False,
            )
            text = response.stdout
        else:
            if len(prompt.encode()) > 125000:
                raise ValueError(
                    "This prompt is too large for Antigravity. Choose fewer source pages or skills."
                )
            cmd = [
                cli,
                "--model",
                "gemini-4-neon-high" if model == "auto" else model,
                "--output-format",
                "text",
                "--disable-slash-commands",
            ]
            if images:
                cmd.extend(["--add-dir", str(Path(images[0]).parent)])
            cmd.append("--print=" + prompt)
            response = subprocess.run(
                cmd, capture_output=True, text=True, env=env, cwd=work, timeout=1800, check=False
            )
            text = response.stdout
        if response.returncode or "{" not in text:
            from .provider_limits import note
            diagnostic = (response.stderr + "\n" + response.stdout)[:1000]
            if note(root, provider, diagnostic):
                raise RuntimeError(f"{provider} quota or rate limit reached. Retry after the provider resets.")
            raise RuntimeError(
                "The selected subscription provider did not return a valid draft. Check its connection and model."
            )
        return provider, text


def configured_call(root, role, prompt, images=None):
    assignment, context = role_context(root, role)
    if not assignment:
        return None
    try:
        return call(root, role, prompt + context, assignment, images)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        from .provider_limits import note as _note
        _note(root, assignment.get("provider"), str(exc))
        if not assignment.get("fallback", True):
            raise
        fallback = {"provider": "claude" if assignment["provider"] != "claude" else "agy", "model": "auto"}
        return call(root, role, prompt + context, fallback, images)
