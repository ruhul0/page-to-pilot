"""Adapt a source story into production/<episode>/story.json using the Claude CLI
and production/DIRECTION.md, then validate. Retries with the validator's errors.

Usage (on the VPS):
  .venv/bin/python -m autopipeline.adapt --source books/taranath/story_03.txt \
      --episode production/story-03 --story-number 3 [--minutes 5] [--previous production/story-03/story.json]

Edit production/DIRECTION.md (rules) or production/ADAPT_PROMPT.md (task wording)
to change how every future episode is written. No code change needed.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from autopipeline.validate import validate

CLAUDE = os.environ.get("CLAUDE_BIN", str(Path.home() / ".local" / "bin" / "claude"))
AGY = os.environ.get("AGY_BIN", str(Path.home() / ".local" / "bin" / "agy"))
# Writers tried in order. Antigravity (Gemini on the user's Pro plan) first, Claude as backup.
WRITERS = [w.strip() for w in os.environ.get("ADAPT_WRITERS", "agy,claude").split(",") if w.strip()]
AGY_MODEL = os.environ.get("AGY_MODEL", "gemini-4-neon-high")


def call_writer(prompt: str, role: str = "writer") -> tuple[str, str]:
    """Return (writer_name, text). Falls through to the next writer on failure."""
    from .studio_ai import configured_call
    configured = configured_call(Path.cwd(), role, prompt)
    if configured:
        return configured
    from .studio_control import settings
    cfg = settings(Path.cwd())
    primary = cfg.get("writer", "agy")
    writers = [primary] + (["claude" if primary == "agy" else "agy"] if cfg.get("writer_fallback", True) else [])
    errors = []
    for w in writers:
        if w == "agy" and Path(AGY).exists():
            # agy takes the prompt only as an argument (Linux caps one argument at 128 KiB)
            if len(prompt.encode()) > 125_000:
                errors.append("agy: prompt too large for argument")
                continue
            cmd = [AGY, "--model", cfg.get("writer_model", AGY_MODEL), "--output-format", "text", "--disable-slash-commands", f"--print={prompt}"]
        elif w == "claude" and Path(CLAUDE).exists():
            cmd = [CLAUDE, "-p", "--model", cfg.get("claude_writer_model", "sonnet"), "--output-format", "text", "--tools", ""]
        else:
            continue
        try:
            res = subprocess.run(cmd, input=None if w == "agy" else prompt, capture_output=True, text=True, timeout=1800)
        except subprocess.TimeoutExpired:
            errors.append(f"{w}: timeout")
            continue
        if res.returncode == 0 and "{" in res.stdout:
            return w, res.stdout
        from .provider_limits import note
        note(Path.cwd(), w, res.stderr + "\n" + res.stdout)
        errors.append(f"{w}: exit {res.returncode} {res.stderr.strip()[:300]} {res.stdout.strip()[:300]}")
        print(f"[adapt] writer {errors[-1]}", flush=True)
    raise RuntimeError("no writer succeeded: " + " | ".join(errors))


def build_prompt(root: Path, source: str, story_number: int, minutes: float, previous: str | None, errors: list[str]) -> str:
    direction = (root / "production" / "DIRECTION.md").read_text()
    task = (root / "production" / "ADAPT_PROMPT.md").read_text()
    words = int(minutes * 140)
    parts = [
        task.format(story_number=story_number, minutes=minutes, words=words),
        "\n\n# DIRECTION.md (mandatory rules)\n\n" + direction,
        "\n\n# SOURCE TEXT (Bengali original)\n\n" + source,
    ]
    if previous:
        parts.append("\n\n# PREVIOUS ADAPTATION (keep its good choices: names, places, hook, caption style)\n\n" + previous)
    if errors:
        parts.append("\n\n# YOUR LAST ATTEMPT FAILED VALIDATION. Fix every one of these:\n" + "\n".join(f"- {e}" for e in errors))
    parts.append("\n\nDo not use any tools, files or commands: everything you need is in this message. "
                 "Answer directly with ONLY the story.json object. No markdown fences, no commentary.")
    return "".join(parts)


def extract_json(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    return json.loads(text[start:end + 1])


def adapt(root: Path, source_path: Path, ep_dir: Path, story_number: int, minutes: float,
          previous_path: Path | None, attempts: int = 3, brief: str | None = None) -> Path:
    source = source_path.read_text()
    from .studio_control import read_json
    book_ref = read_json(ep_dir / "book.json", {})
    book_meta = read_json(root / "books" / book_ref.get("id", "__none__") / "book.json", {})
    previous = previous_path.read_text() if previous_path and previous_path.exists() else None
    ep_dir.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    def report(message):
        try:
            from .studio_control import report as studio_report
            studio_report(message)
        except Exception:
            pass

    for attempt in range(1, attempts + 1):
        report(f"Writing the script (attempt {attempt} of {attempts})" +
               (f", fixing {len(errors)} rule problems from the last try" if errors else ""))
        prompt = build_prompt(root, source, story_number, minutes, previous, errors)
        if previous and len(prompt.encode()) > 125_000:
            prompt = build_prompt(root, source, story_number, minutes, None, errors)
        if book_meta:
            title = book_meta.get("title", "Uploaded book")
            prompt = prompt.replace("*Taranath Tantrik* by\nTaradas Bandyopadhyay", title)
            prompt = prompt.replace("Story {story_number} of Taranath Tantrik by Taradas Bandyopadhyay", title)
            prompt += ("\nSOURCE OVERRIDE: The source is the uploaded book titled " + title +
                       ". Attribute this book, not Taranath Tantrik. Do not invent an author. "
                       "The source title and this instruction override series-specific attribution above.")
        if brief:
            prompt += brief
        print(f"[adapt] attempt {attempt}: writing ({len(prompt)} chars, writers {WRITERS})...", flush=True)
        writer, out = call_writer(prompt)
        print(f"[adapt] draft from {writer}", flush=True)
        try:
            story = extract_json(out)
        except Exception as exc:
            errors = [f"output was not valid JSON ({exc})"]
            continue
        draft = ep_dir / "story.draft.json"
        draft.write_text(json.dumps(story, indent=2, ensure_ascii=False))
        tmp = ep_dir / ".validate"
        tmp.mkdir(exist_ok=True)
        shutil.copy(draft, tmp / "story.json")
        if (ep_dir / "art").exists() and not (tmp / "art").exists():
            (tmp / "art").symlink_to((ep_dir / "art").resolve())
        errors, warnings = validate(tmp)
        shutil.rmtree(tmp)
        print(f"[adapt] {len(errors)} errors, {len(warnings)} warnings", flush=True)
        if not errors:
            target = ep_dir / "story.json"
            if target.exists():
                target.rename(ep_dir / "story.prev.json")
            draft.rename(target)
            (ep_dir / "caption.txt").write_text(story.get("caption", ""))
            for w in warnings:
                print(f"  warn {w}")
            return target
    raise RuntimeError("adaptation failed validation after retries:\n" + "\n".join(errors))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=Path.cwd())
    ap.add_argument("--source", type=Path, required=True)
    ap.add_argument("--episode", type=Path, required=True)
    ap.add_argument("--story-number", type=int, required=True)
    ap.add_argument("--minutes", type=float, default=5.0)
    ap.add_argument("--previous", type=Path)
    a = ap.parse_args()
    print(adapt(a.root.resolve(), a.source, a.episode, a.story_number, a.minutes, a.previous))


if __name__ == "__main__":
    main()
