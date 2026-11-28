"""Supervisor loop: Claude reviews, agy repairs.

1. Build a review pack from the rendered episode: labeled contact sheets (a frame every
   ~2.5 s with segment / speaker / emotion / poses), the voice QA, and the sound script.
2. Claude (independent reviewer, read-only tools) returns a verdict + concrete notes.
3. If "fix": agy revises story.json (staging/emotion/sfx; text only when asked) and
   the sound script is redone with the notes; the producer re-renders once.

Usage: .venv/bin/python -m autopipeline.supervisor review --root . --episode-dir production/story-01
       .venv/bin/python -m autopipeline.supervisor revise --root . --episode-dir production/story-01
"""
import argparse
import json
import os
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from autopipeline.adapt import call_writer, extract_json
from autopipeline.validate import validate

CLAUDE = os.environ.get("CLAUDE_BIN", str(Path.home() / ".local" / "bin" / "claude"))
AGY = os.environ.get("AGY_BIN", str(Path.home() / ".local" / "bin" / "agy"))
STEP = 2.5
PER_SHEET = 12  # 4 x 3


def seg_at(tl: dict, t: float) -> dict:
    cur = tl["segments"][0]
    for s in tl["segments"]:
        if s["start"] <= t:
            cur = s
    return cur


def contact_sheets(root: Path, ep_dir: Path, tl: dict) -> list[Path]:
    ffmpeg = str(root / "tools" / "ffmpeg")
    rdir = ep_dir / "review"
    rdir.mkdir(exist_ok=True)
    for f in rdir.glob("*.jpg"):
        f.unlink()
    total = float(tl["total_duration"])
    times = [round(t * STEP + 1.0, 2) for t in range(int((total - 1.0) / STEP) + 1)]
    frames = []
    for t in times:
        out = rdir / f"f_{t:07.2f}.jpg"
        subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-y", "-ss", str(t), "-i", str(ep_dir / "episode.mp4"),
                        "-frames:v", "1", "-vf", "scale=480:-1", str(out)], check=False)
        if out.exists():
            frames.append((t, out))
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 13)
    except Exception:
        font = ImageFont.load_default()
    sheets = []
    for n in range(0, len(frames), PER_SHEET):
        chunk = frames[n:n + PER_SHEET]
        w, h = 480, 270
        sheet = Image.new("RGB", (w * 4, (h + 34) * 3), (0, 0, 0))
        for k, (t, f) in enumerate(chunk):
            im = Image.open(f).convert("RGB").resize((w, h))
            x, y = (k % 4) * w, (k // 4) * (h + 34)
            sheet.paste(im, (x, y + 34))
            s = seg_at(tl, t)
            poses = ",".join(f"{a['role']}:{a.get('pose', '?')}" for a in (s.get("stage") or {}).get("actors", []))
            d = ImageDraw.Draw(sheet)
            d.text((x + 4, y + 2), f"{t:6.1f}s seg {s['index']} {s['role']} {s.get('emotion')}@{s.get('intensity')}",
                   fill=(255, 220, 60), font=font)
            d.text((x + 4, y + 17), poses[:70], fill=(160, 220, 255), font=font)
        out = rdir / f"sheet_{n // PER_SHEET:02d}.jpg"
        sheet.save(out, quality=82)
        sheets.append(out)
    for _, f in frames:
        f.unlink()
    return sheets


def ask_reviewer(prompt: str, add_dir: Path, cwd: Path, provider: str | None = None) -> tuple[dict, str]:
    """Independent reviewer: Claude Code CLI, else Claude Opus via agy (user's Antigravity plan)."""
    from .studio_ai import configured_call
    root = cwd.parents[1] if cwd.parent.name == "production" else cwd.parent if cwd.name == "production" else Path.cwd()
    images = [p for p in add_dir.rglob("*") if p.suffix.lower() in {".jpg", ".png"} and str(p) in prompt]
    if provider:
        from .studio_ai import call
        who, output = call(root, "reviewer", prompt, {"provider": provider, "model": "auto"}, images)
        return extract_json(output), who
    configured = configured_call(root, "reviewer", prompt, images)
    if configured:
        who, output = configured
        return extract_json(output), who
    from .studio_control import settings
    cfg = settings(cwd.parents[1] if cwd.parent.name == "production" else cwd.parent if cwd.name == "production" else Path.cwd())
    failures = []
    attempts = [
        ("claude-cli", [CLAUDE, "-p", "--model", cfg.get("claude_reviewer_model", "opus"), "--output-format", "text", "--allowedTools", "Read", "--add-dir", str(add_dir)], prompt),
        ("agy-claude-opus", [AGY, "--model", cfg.get("reviewer_model", "claude-opus-5-5-high"),
                             "--output-format", "text", "--disable-slash-commands", "--add-dir", str(add_dir),
                             f"--print={prompt}"], None),
    ]
    if cfg.get("reviewer") == "agy":
        attempts.reverse()
    if not cfg.get("reviewer_fallback", True):
        attempts = attempts[:1]
    for name, cmd, stdin in attempts:
        if not Path(cmd[0]).exists():
            continue
        out = ""
        try:
            res = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=1800, cwd=str(cwd))
            out = res.stdout
            return extract_json(out), name
        except Exception as exc:
            failures.append(f"{name}: {type(exc).__name__} {out[-300:]}")
            from .provider_limits import note as _note
            _note(root, "claude" if name.startswith("claude") else "agy", failures[-1])
            print(f"[supervisor] {name} unavailable: {failures[-1]}", flush=True)
    raise RuntimeError("no reviewer available: " + " | ".join(failures))


def make_cover(root: Path, ep_dir: Path, env: dict | None = None, max_tries: int = 3) -> Path | None:
    """Cover/title card loop: render a variant, reviewer scores it, keep the best; stop at >= 8/10."""
    node = "node"
    best = None
    notes_hist = []
    for v in range(max_tries):
        out = ep_dir / f"cover_v{v}.png"
        subprocess.run([node, str(root / "autopipeline" / "renderer.mjs"), "--root", str(root), "--episode-dir",
                        str(ep_dir), "--cover", str(v)], cwd=str(root), env=env, check=True)
        if not out.exists():
            continue
        story = json.loads((ep_dir / "story.json").read_text())
        prompt = (f"You judge YouTube thumbnails for 'Beyond the Pages', an animated stickman supernatural thriller "
                  f"(1930s Ozarks). Episode: {story['title']}. Hook: {json.dumps(story.get('hook', {}))}.\n"
                  f"Look at the image file {out} with the Read tool. Score it 0-10 for: instant readability at phone "
                  f"size, emotional pull (would you click?), hook text legibility and not covering the face, "
                  f"composition. Reply with ONLY JSON: {{\"score\": <0-10>, \"notes\": \"<one sentence>\"}}")
        try:
            verdict, who = ask_reviewer(prompt, ep_dir, ep_dir)
            score = float(verdict.get("score", 0))
        except Exception as exc:
            print(f"[cover] review failed ({exc}); keeping variant {v}", flush=True)
            score, who, verdict = 5.0, "none", {"notes": "unreviewed"}
        notes_hist.append({"variant": v, "score": score, "notes": verdict.get("notes"), "reviewer": who})
        print(f"[cover] variant {v}: {score}/10 by {who}: {verdict.get('notes')}", flush=True)
        if best is None or score > best[0]:
            best = (score, out)
        if score >= 8 or who == "none":
            break
    if best is None:
        return None
    final = ep_dir / "cover.png"
    final.write_bytes(best[1].read_bytes())
    (ep_dir / "cover_review.json").write_text(json.dumps(notes_hist, indent=1))
    for f in ep_dir.glob("cover_v*.png"):
        f.unlink()
    return final


def owner_standards(root: Path, limit: int = 12) -> str:
    """The owner's past Telegram feedback, newest first: the bar every audit is held to."""
    fdir = root / "state" / "feedback"
    notes = []
    if fdir.exists():
        for f in sorted(fdir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            for n in reversed(json.loads(f.read_text())):
                notes.append(n["text"][:600])
    return "\n".join(f"- {n}" for n in notes[:limit]) or "- (none yet)"


def current_feedback_block(ep_dir: Path) -> str:
    """New group feedback for THIS rebuild: every point must be resolved (as notes, rule updates or engine fixes)."""
    f = ep_dir / "owner_notes.json"
    if not f.exists():
        return ""
    notes = json.loads(f.read_text())
    return ("\nNEW GROUP FEEDBACK ON THIS EPISODE (highest priority; translate every point into notes for the writer, "
            "rule_updates or engine_issues, and do not use verdict 'send' while any point is unresolved):\n"
            + "\n".join(f"- {n}" for n in notes))


def review(root: Path, ep_dir: Path, round_no: int = 1, provider: str | None = None) -> dict:
    tl = json.loads((ep_dir / "timeline.json").read_text())
    sheets = contact_sheets(root, ep_dir, tl)
    from .quality_parts import ranges, normalized_scores
    parts = ranges(tl["segments"])
    voice_qa = []
    for s in tl["segments"]:
        meta = ep_dir / Path(s["clip"]).with_suffix(".json")
        m = json.loads(meta.read_text()).get("match", 1.0) if meta.exists() else None
        voice_qa.append(f"seg {s['index']} {s['role']} {s.get('emotion')}@{s.get('intensity')} match={m} :: {s['text']}")
    sound = ""
    if (ep_dir / "sound_script.json").exists():
        sc = json.loads((ep_dir / "sound_script.json").read_text())
        sound = "\n".join(
            [f"MUSIC {m['asset_id']} seg {m.get('from_seg')}-{m.get('to_seg')} {m.get('gain_db')}dB" for m in sc["music"]] +
            [f"BED {b['asset_id']} seg {b.get('from_seg')}-{b.get('to_seg')} :: {b.get('why', '')[:70]}" for b in sc["beds"]] +
            [f"CUE seg {c['seg']}@{c.get('anchor')} {c['asset_id']} ({c.get('layer')}) :: {c.get('why', '')[:70]}" for c in sc["cues"]] +
            [f"CUT seg {c['seg']}@{c.get('anchor')} {c.get('duration')}s :: {c.get('why', '')[:60]}" for c in sc["cuts"]])
    prompt = f"""You are the independent supervisor for "Beyond the Pages" (animated stickman supernatural
thriller drawn in the stickman-video-director A4 Cozy Storytelling look: white filled round heads and slim white
filled torsos, dark constant-weight stick limbs, small dark rounded hands, warm full-color 2D scenes; shots change
every 2-3 s). Another agent (agy) wrote, staged and sound-designed this episode.
Review it before it goes to the owner. You cannot hear audio; judge sound from the cue sheet.

Look at every contact sheet image with the Read tool (frames every {STEP}s, labeled with segment,
speaker, emotion and authored poses):
{chr(10).join(str(p) for p in sheets)}

Rules the episode must meet: {(root / 'production' / 'DIRECTION.md').read_text()[:6000]}

Review each section separately: {json.dumps(parts)}. Give every section a video score.
Check, citing segment numbers:
1. Body language and faces match each line's meaning and each character's own feelings (listeners too).
2. Gestures read correctly (pointing at the right person, hands where they should be, no broken limbs,
   nobody floating, sitting only on chairs).
3. Staging and continuity: right characters in the scene, sensible positions, shot variety, subtitles readable.
4. Voice QA: lines with match < 0.85 may be garbled.
5. Sound plan: ambience for every place, foley only for real actions, a few earned emotional hits,
   period-appropriate (1932 rural), nothing absurd.

Voice QA:
{chr(10).join(voice_qa)}

Audio join check (clipped words / missing gaps between lines):
{(ep_dir / "audio_check.json").read_text() if (ep_dir / "audio_check.json").exists() else "not run"}

Sound plan:
{sound}

The OWNER's own feedback on earlier versions (their standard; check that none of it is still wrong):
{owner_standards(root)}
{current_feedback_block(ep_dir)}

This is audit round {round_no}. Score honestly: 10 = indistinguishable from a polished YouTube animation,
8.0 = target for each section and the whole episode; 7.0 is acceptable after three fix rounds.

Sort every problem into exactly one bucket:
- "notes": fixable in THIS episode's story.json or sound plan by the writer agent (wording, emotion, pose,
  staging, scene, mood, silhouette, sound cues).
- "rule_updates": a lesson that should change the standing writing/sound instructions so future episodes avoid it
  (one imperative sentence each, target file DIRECTION.md or SOUND_PROMPT.md).
- "engine_issues": problems the writer cannot fix because they come from the rendering/mixing code itself
  (caption layout, how bodies/faces/hands are drawn, lighting, camera, timing, mixing). Give evidence and a fix idea.

Reply with ONLY JSON:
{{"score": <0-10, one decimal>,
  "scores": {{"picture": <0-10>, "acting": <0-10>, "sound": <0-10>, "captions": <0-10>, "story": <0-10>}},
  "verdict": "send" | "fix",
  "part_scores": [{{"part": <section number>, "score": <0-10>, "note": "<specific issue or strength>"}}],
  "summary": "<2-3 plain sentences for the owner: what is good, what is still off>",
  "notes": [{{"seg": <n>, "area": "pose|emotion|stage|sound|voice|text", "problem": "...", "fix": "<exact change>"}}],
  "rule_updates": [{{"file": "DIRECTION.md" | "SOUND_PROMPT.md", "rule": "..."}}],
  "engine_issues": [{{"component": "renderer|captions|mixer", "problem": "...", "evidence": "seg/time", "fix_idea": "..."}}]}}
Use "send" when the overall score and every section reach 8.0. Below 7.0 needs repair; 7.0–7.9 may be accepted after three rounds. At most 12 notes, 3 rule_updates,
3 engine_issues, most important first."""
    verdict, reviewer = ask_reviewer(prompt, ep_dir / "review", ep_dir, provider=provider)
    verdict["part_scores"] = normalized_scores(verdict.get("part_scores"), parts)
    verdict["reviewer"] = reviewer
    verdict["round"] = round_no
    (ep_dir / "review.json").write_text(json.dumps(verdict, indent=1))
    hist = ep_dir / "audits.jsonl"
    with hist.open("a") as fh:
        fh.write(json.dumps(verdict) + "\n")
    print(f"[supervisor:{reviewer}] {verdict.get('verdict')}: {verdict.get('summary')} ({len(verdict.get('notes', []))} notes)",
          flush=True)
    return verdict


SELF_CHECK_ROUNDS = 2


def _self_check(story: dict, notes: list[dict]) -> list[dict]:
    """agy checks whether each supervisor note is applied in story.json. Returns notes still unfixed."""
    lines = "\n".join(
        f"seg {i} [{s.get('role')}|{s.get('emotion')}@{s.get('intensity')}|{(s.get('stage') or {}).get('shot')}] "
        f"{s.get('directed') or s.get('text')}"
        for i, s in enumerate(story.get("segments", []))
    )
    checklist = "\n".join(f"- seg {n.get('seg')} ({n.get('area')}): {n.get('problem')} -> required: {n.get('fix')}"
                          for n in notes[:20])
    prompt = ("Check whether each required fix is applied in this story.json. Do not rewrite anything. Do not use tools.\n"
              "Reply ONLY JSON: {\"unfixed\": [{\"seg\": <n>, \"area\": \"...\", \"problem\": \"...\", \"fix\": \"...\"}]} "
              "(empty list when every fix is applied).\n\nREQUIRED FIXES:\n" + checklist + "\n\nSTORY:\n" + lines)
    _, text = call_writer(prompt)
    return [n for n in extract_json(text).get("unfixed", []) if isinstance(n, dict)]


def _write_checked(old: dict, notes: list[dict], prompt: str) -> tuple[str, dict]:
    """agy revises story.json, self-checks its own edits, and reapplies anything unfixed before Claude re-audits."""
    writer, out = call_writer(prompt)
    new = extract_json(out)
    for _ in range(SELF_CHECK_ROUNDS - 1):
        left = _self_check(new, notes)
        if not left:
            break
        writer, out = call_writer(
            prompt + "\n\n# STILL UNFIXED after your last attempt; apply these too\n"
            + json.dumps(left, ensure_ascii=False) + "\n\n# CURRENT partly revised story.json\n"
            + json.dumps(new, ensure_ascii=False))
        new = extract_json(out)
    return writer, new


def revise(root: Path, ep_dir: Path) -> dict:
    """agy applies the supervisor's notes to story.json. Returns which stages must rerun."""
    verdict = json.loads((ep_dir / "review.json").read_text())
    notes = [n for n in verdict.get("notes", []) if n.get("area") != "sound"]
    sound_notes = [n for n in verdict.get("notes", []) if n.get("area") == "sound"]
    story_path = ep_dir / "story.json"
    old = json.loads(story_path.read_text())
    rerun = {"voices": False, "sound": bool(sound_notes)}
    if notes:
        prompt = ((root / "production" / "DIRECTION.md").read_text() +
                  "\n\n# CURRENT story.json\n" + json.dumps(old, ensure_ascii=False) +
                  "\n\n# SUPERVISOR NOTES (apply every one)\n" + json.dumps(notes, ensure_ascii=False, indent=1) +
                  "\n\nApply the notes. Change only what they require. Keep every segment's `text` and `directed` "
                  "unchanged unless a note's area is text or voice. Do not use any tools. Return ONLY the full revised "
                  "story.json object.")
        try:
            from .script_parts import apply_segment_notes
            writer, new = apply_segment_notes(root, ep_dir, notes)
        except Exception as exc:
            print(f"[supervisor] segment edit unavailable ({type(exc).__name__}); using full-script revision", flush=True)
            writer, new = _write_checked(old, notes, prompt)
        tmp = ep_dir / ".revise"
        tmp.mkdir(exist_ok=True)
        (tmp / "story.json").write_text(json.dumps(new, indent=2, ensure_ascii=False))
        errors, _ = validate(tmp)
        (tmp / "story.json").unlink()
        tmp.rmdir()
        if errors:
            print(f"[supervisor] revision by {writer} failed validation, keeping original: {errors[:3]}", flush=True)
        else:
            (ep_dir / "story.pre-review.json").write_text(json.dumps(old, indent=2, ensure_ascii=False))
            story_path.write_text(json.dumps(new, indent=2, ensure_ascii=False))
            changed_text = any(a.get("text") != b.get("text") or a.get("directed") != b.get("directed")
                               or a.get("emotion") != b.get("emotion") or a.get("intensity") != b.get("intensity") or a.get("role") != b.get("role")
                               for a, b in zip(old["segments"], new["segments"])) or len(old["segments"]) != len(new["segments"])
            rerun["voices"] = changed_text
            rerun["sound"] = rerun["sound"] or changed_text
            print(f"[supervisor] {writer} applied {len(notes)} notes (voices rerun: {changed_text})", flush=True)
    if sound_notes:
        (ep_dir / "sound_notes.json").write_text(json.dumps(sound_notes, indent=1))
    return rerun


def revise_owner(root: Path, ep_dir: Path, notes: list[str]) -> bool:
    """agy applies the owner's Telegram feedback to story.json. Sound feedback goes to the sound director."""
    story_path = ep_dir / "story.json"
    old = json.loads(story_path.read_text())
    prompt = ((root / "production" / "DIRECTION.md").read_text() +
              "\n\n# CURRENT story.json\n" + json.dumps(old, ensure_ascii=False) +
              "\n\n# OWNER FEEDBACK after watching this episode (highest priority; may be informal or in Bengali)\n" +
              "\n".join(f"- {n}" for n in notes) +
              "\n\nApply every part of the feedback that can be expressed in story.json: wording, emotion, "
              "intensity, poses, staging, shots, scenes, moods, pacing, which characters appear. Ignore parts only about "
              "sound/music (handled separately). Keep everything else unchanged. Do not use any tools. "
              "Return ONLY the full revised story.json object.")
    writer, out = call_writer(prompt)
    new = extract_json(out)
    tmp = ep_dir / ".owner"
    tmp.mkdir(exist_ok=True)
    (tmp / "story.json").write_text(json.dumps(new, indent=2, ensure_ascii=False))
    errors, _ = validate(tmp)
    if errors:
        errors = fix_validation(root, tmp, errors)
        new = json.loads((tmp / "story.json").read_text())
    (tmp / "story.json").unlink(missing_ok=True)
    for extra in tmp.glob("*"):
        extra.unlink()
    tmp.rmdir()
    (ep_dir / "sound_notes.json").write_text(json.dumps(
        [{"area": "sound", "problem": "owner feedback", "fix": n} for n in notes], indent=1, ensure_ascii=False))
    if errors:
        print(f"[owner] revision failed validation; story unchanged: {errors[:3]}", flush=True)
        return False
    (ep_dir / "story.pre-owner.json").write_text(json.dumps(old, indent=2, ensure_ascii=False))
    story_path.write_text(json.dumps(new, indent=2, ensure_ascii=False))
    print(f"[owner] {writer} applied {len(notes)} owner note(s)", flush=True)
    return True


def apply_rule_updates(root: Path, updates: list[dict]) -> list[str]:
    """Claude's standing lessons go into the instruction files every future prompt reads."""
    applied = []
    for u in updates[:3]:
        name = u.get("file") if u.get("file") in ("DIRECTION.md", "SOUND_PROMPT.md") else "DIRECTION.md"
        rule = " ".join(str(u.get("rule", "")).split())[:300]
        if len(rule) < 12:
            continue
        path = root / "production" / name
        text = path.read_text()
        if rule.lower() in text.lower():
            continue
        header = "\n\n## Lessons from audits (added automatically by the Claude supervisor)\n"
        if header.strip() not in text:
            text += header
        lessons = [line for line in text.split(header.strip())[1].splitlines() if line.startswith("- ")]
        if len(lessons) >= 30:  # keep the list short: drop the oldest lesson
            text = text.replace(lessons[0] + "\n", "", 1)
        text = text.rstrip() + f"\n- {rule}\n"
        path.write_text(text)
        applied.append(f"{name}: {rule}")
    return applied


ENGINE_FILES = ["autopipeline/renderer.mjs", "autopipeline/audio_mix.py"]


def _git(root: Path, *args) -> str:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True).stdout


def engineer(root: Path, ep_dir: Path, issues: list[dict], env: dict | None = None) -> str:
    """Claude edits the renderer/mixer for engine-level problems. Snapshot first; syntax check and a short test
    render after; any failure or out-of-scope edit is rolled back. Returns a one-line report."""
    if not issues or not Path(CLAUDE).exists():
        return ""
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", f"snapshot before engine fix ({ep_dir.name})")
    before = _git(root, "rev-parse", "HEAD").strip()
    prompt = f"""You maintain the rendering engine of the "Beyond the Pages" animation pipeline (A4 Cozy Storytelling
stickman look). An audit found problems that come from the CODE, not the story:
{json.dumps(issues, indent=1, ensure_ascii=False)}

Fix them with small, careful edits. You may ONLY edit {', '.join(ENGINE_FILES)} (relative to {root}).
Keep every existing feature working; do not change file formats, command-line flags, credentials or other files.
Prefer adjusting constants and drawing logic over rewrites. When done, reply with ONLY JSON:
{{"changed": ["<file>"], "summary": "<one sentence per fix>"}}"""
    try:
        res = subprocess.run([CLAUDE, "-p", "--output-format", "text", "--permission-mode", "acceptEdits",
                              "--allowedTools", "Read", "Edit", "Glob", "Grep", "--add-dir", str(root / "autopipeline")],
                             input=prompt, capture_output=True, text=True, timeout=2400, cwd=str(root))
        out = extract_json(res.stdout)
    except Exception as exc:
        _git(root, "checkout", "--", ".")
        return f"engine fix skipped ({type(exc).__name__})"
    changed = [line for line in _git(root, "diff", "--name-only", before).splitlines() if line]
    bad = [c for c in changed if c not in ENGINE_FILES]
    ok = not bad
    if ok and "autopipeline/renderer.mjs" in changed:
        ok = subprocess.run(["node", "--check", str(root / "autopipeline/renderer.mjs")]).returncode == 0
        if ok:
            test = subprocess.run(["node", str(root / "autopipeline/renderer.mjs"), "--root", str(root), "--episode-dir",
                                   str(ep_dir), "--seconds", "6", "--out", "engine_test.mp4"],
                                  cwd=str(root), env=env, capture_output=True, text=True, timeout=900)
            ok = test.returncode == 0
            (ep_dir / "engine_test.mp4").unlink(missing_ok=True)
    if ok and "autopipeline/audio_mix.py" in changed:
        ok = subprocess.run([str(root / ".venv/bin/python"), "-c",
                             f"import ast;ast.parse(open('{root / 'autopipeline/audio_mix.py'}').read())"]).returncode == 0
    if not ok:
        _git(root, "checkout", before, "--", ".")
        _git(root, "clean", "-fdq", "autopipeline")
        return f"engine fix rolled back (failed checks{'; touched ' + ', '.join(bad) if bad else ''})"
    if changed:
        _git(root, "add", "-A")
        _git(root, "commit", "-qm", f"Claude engine fix ({ep_dir.name}): {out.get('summary', '')[:200]}")
    return f"engine updated: {out.get('summary', 'no change')}" if changed else "engine: no change needed"


def fix_validation(root: Path, ep_dir: Path, errors: list[str]) -> list[str]:
    """agy repairs a story.json that fails the checker. Returns remaining errors."""
    story_path = ep_dir / "story.json"
    old = json.loads(story_path.read_text())
    prompt = ((root / "production" / "DIRECTION.md").read_text() +
              "\n\n# CURRENT story.json\n" + json.dumps(old, ensure_ascii=False) +
              "\n\n# CHECKER ERRORS (fix every one, change nothing else)\n" + "\n".join(f"- {e}" for e in errors) +
              "\n\nKeep all `text` and `directed` unchanged unless an error is about them. Do not use any tools. "
              "Return ONLY the full corrected story.json object.")
    writer, out = call_writer(prompt)
    new = extract_json(out)
    tmp = ep_dir / ".fix"
    tmp.mkdir(exist_ok=True)
    (tmp / "story.json").write_text(json.dumps(new, indent=2, ensure_ascii=False))
    remaining, _ = validate(tmp)
    (tmp / "story.json").unlink()
    tmp.rmdir()
    if not remaining:
        (ep_dir / "story.pre-fix.json").write_text(json.dumps(old, indent=2, ensure_ascii=False))
        story_path.write_text(json.dumps(new, indent=2, ensure_ascii=False))
        print(f"[supervisor] {writer} fixed {len(errors)} checker error(s)", flush=True)
    return remaining


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["review", "revise", "cover"])
    ap.add_argument("--root", type=Path, default=Path.cwd())
    ap.add_argument("--episode-dir", type=Path, required=True)
    a = ap.parse_args()
    root, ep = a.root.resolve(), a.episode_dir.resolve()
    if a.action == "cover":
        print(make_cover(root, ep, env=dict(os.environ)))
    else:
        print(json.dumps(review(root, ep) if a.action == "review" else revise(root, ep)))


if __name__ == "__main__":
    main()
