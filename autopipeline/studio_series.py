"""Pilot-first series workflow with translation and localization.

A book becomes a planned series. Only the pilot script is written first; the owner can edit it,
Claude audits it before any rendering, the pilot is built and audited as video, and only after
the owner approves the pilot are the remaining episodes written (one per worker job) and queued
for the normal producer, reusing the pilot's names, places and style.
"""

import hashlib
import json
import re
import shutil
import threading
import time
from pathlib import Path

from .studio_control import atomic_json, read_json, safe_child

STAGES = ["pilot_script", "pilot_audited", "pilot_review", "approved", "building_rest", "complete"]
NAME_POLICIES = {"localize", "keep"}
MAX_EPISODES = 100
SOURCE_LIMIT = 105000  # source bytes per episode; with ~16 KB of instructions this stays under the 125 KB agy prompt cap


def plan_file(root, book_id):
    return safe_child(Path(root) / "books", book_id) / "series.json"


def load_plan(root, book_id):
    try:
        return read_json(plan_file(root, book_id), {}) or {}
    except ValueError:
        return {}


def script_hash(ep_dir):
    path = Path(ep_dir) / "story.json"
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


def source_units(root, book_id):
    """Return ('pages', n) for an uploaded PDF or ('chapters', n) for pre-split stories."""
    d = safe_child(Path(root) / "books", book_id)
    if not d.is_dir():
        raise ValueError("Series not found")
    meta = read_json(d / "book.json", {}) or {}
    pages = read_json(d / "pages.json", None)
    if pages:
        if meta.get("status", "ready") != "ready":
            raise ValueError("Wait until the PDF text is extracted (needs a searchable PDF)")
        return "pages", len(pages)
    chapters = len(list(d.glob("story_*.txt")))
    if chapters:
        return "chapters", chapters
    raise ValueError("This series has no extracted source text yet")


def split_ranges(total, count):
    """Split 1..total into `count` contiguous, nearly equal ranges."""
    if not 1 <= count <= total:
        raise ValueError(f"Choose 1–{total} episodes for this source")
    out, start = [], 1
    for i in range(count):
        size = (total - start + 1) // (count - i)
        out.append((start, start + size - 1))
        start += size
    return out


def parse_ranges(text, total, count):
    parts = [p.strip() for p in re.split(r"[,\n;]+", str(text or "")) if p.strip()]
    if len(parts) != count:
        raise ValueError(f"Give exactly {count} ranges, one per episode (for example 1-12, 13-25)")
    out = []
    for p in parts:
        m = re.fullmatch(r"(\d+)\s*(?:-|–|to)\s*(\d+)|(\d+)", p)
        if not m:
            raise ValueError(f"Range '{p[:20]}' is not like 3-9")
        first, last = (int(m[1]), int(m[2])) if m[1] else (int(m[3]), int(m[3]))
        if not 1 <= first <= last <= total:
            raise ValueError(f"Range {first}-{last} is outside 1–{total}")
        out.append((first, last))
    return out


def channel_profile(root, channel_id):
    from .studio_store import Store

    profiles = [p for p in Store(root).all("profiles") if p.get("kind") == "channel" and p.get("enabled", True)]
    if channel_id:
        match = next((p for p in profiles if p["id"] == channel_id), None)
        if not match:
            raise ValueError("Channel profile not found")
        return match
    profiles.sort(key=lambda p: (p.get("created") or 0, p["id"]))
    return profiles[0] if profiles else {}


def clean(value, limit):
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def save_plan(root, data):
    """Create (or redo, before approval) a series plan, then write only the pilot script."""
    root = Path(root)
    book_id = data["id"]
    old = load_plan(root, book_id)
    if old.get("stage") in {"approved", "building_rest", "complete"}:
        raise ValueError("This series is already approved. Edit individual episodes instead.")
    kind, total = source_units(root, book_id)
    count = int(data.get("episodes", 0))
    if not 1 <= count <= min(total, MAX_EPISODES):
        raise ValueError(f"Choose between 1 and {min(total, MAX_EPISODES)} episodes")
    profile = channel_profile(root, data.get("channel"))
    lo, hi = int(profile.get("min_minutes", 1)), int(profile.get("max_minutes", 60))
    minimum, maximum = int(data.get("min_minutes", lo)), int(data.get("max_minutes", hi))
    if not lo <= minimum <= maximum <= hi:
        raise ValueError(f"This channel allows episodes of {lo}–{hi} minutes")
    target = float(data.get("target_minutes") or (minimum + maximum) / 2)
    if not minimum <= target <= maximum:
        raise ValueError("The target length must sit between the minimum and maximum")
    ranges = parse_ranges(data["ranges"], total, count) if str(data.get("ranges", "")).strip() else split_ranges(total, count)
    names = data.get("names", "localize")
    if names not in NAME_POLICIES:
        raise ValueError("Choose whether to localize or keep character names")
    if old.get("pilot"):
        prev = safe_child(root / "production", old["pilot"])
        if prev.is_dir() and not (prev / "episode.mp4").exists():
            atomic_json(prev / "state.json", (read_json(prev / "state.json", {}) or {}) | {"status": "skipped", "archived": True})
    plan = {
        "book": book_id,
        "channel": profile.get("id"),
        "unit": kind,
        "count": count,
        "min_minutes": minimum,
        "max_minutes": maximum,
        "target_minutes": round(target, 1),
        "localization": {
            "source_language": clean(data.get("source_language") or "Bengali", 40),
            "target_language": "English",
            "names": names,
            "setting": clean(data.get("setting"), 240),
            "notes": clean(data.get("notes"), 1200),
        },
        "episodes": [{"n": i + 1, "first": a, "last": b, "episode": None} for i, (a, b) in enumerate(ranges)],
        "stage": "pilot_script",
        "pilot": None,
        "bible": {},
        "created": time.time(),
    }
    for row in plan["episodes"]:
        source_text(root, plan, row)  # reject empty or oversized ranges now, not when the episode is written
    atomic_json(plan_file(root, book_id), plan)
    ep = write_episode(root, plan, 0)
    plan["episodes"][0]["episode"] = ep
    plan["pilot"] = ep
    atomic_json(plan_file(root, book_id), plan)
    return f"Series planned: {count} episodes. Pilot script {ep} is ready to read, edit and audit."


def source_text(root, plan, row):
    d = safe_child(Path(root) / "books", plan["book"])
    if plan["unit"] == "translation":
        text = "\n\n".join(ref_paragraphs(root, plan["book"], row["refs"]))
        if len(text.encode()) > SOURCE_LIMIT:
            raise ValueError(f"Story {row['n']} is too long for the writer. Split it on the series page.")
        if len(text.strip()) < 100:
            raise ValueError(f"Story {row['n']} has too little text")
        return text
    if plan["unit"] == "pages":
        pages = read_json(d / "pages.json", [])
        text = "\n\n".join(p.get("text", "") for p in pages[row["first"] - 1 : row["last"]])
    else:
        text = "\n\n".join(
            (d / f"story_{n:02d}.txt").read_text() for n in range(row["first"], row["last"] + 1)
            if (d / f"story_{n:02d}.txt").exists()
        )
    if len(text.strip()) < 100:
        raise ValueError(f"Episode {row['n']} has too little source text in {plan['unit']} {row['first']}–{row['last']}")
    if len(text.encode()) > SOURCE_LIMIT:
        raise ValueError(
            f"Episode {row['n']} ({plan['unit']} {row['first']}–{row['last']}) is too long for the writer. "
            "Plan more episodes or shorter ranges."
        )
    return text


def brief(root, plan, row, extra_notes=None):
    """Translation/localization instructions appended to the writer prompt."""
    loc = plan.get("localization", {})
    meta = read_json(safe_child(Path(root) / "books", plan["book"]) / "book.json", {}) or {}
    title = meta.get("title") or plan["book"].replace("-", " ").title()
    lang = loc.get("source_language") or "Bengali"
    if plan.get("unit") == "translation":
        first = (f"- The source text is a faithful English translation of the {lang} original, made in an earlier step. "
                 "Rewrite it as natural, idiomatic spoken English for the screen; keep its meaning.")
    else:
        first = (f"- The source text is written in {lang}. Translate it into natural, idiomatic spoken English. "
                 f"No untranslated {lang} words except names you deliberately keep.")
    lines = [
        "\n\n# TRANSLATION & LOCALIZATION BRIEF (mandatory; overrides conflicting defaults above)",
        first,
        "- Keep the original theme, emotional arc, conflict, suspense and every plot turn. Do not soften, "
        "moralize or add plot. Dialogue must sound like real people in the new setting.",
    ]
    if loc.get("names") == "keep":
        lines.append("- Names: keep the original character names, transliterated so English narrators pronounce them easily.")
    else:
        lines.append("- Names: give every person a new name natural for the new setting, matching age, class and role. "
                     "Never mix original and new names.")
    if loc.get("setting"):
        lines.append(f"- Setting: move the story to {loc['setting']}. Replace every place, custom, food, job, "
                     "festival and object with its local equivalent while keeping its meaning in the story.")
    else:
        lines.append("- Setting: use the channel's standing setting and frame story from the instructions above; "
                     "replace places, customs and objects with local equivalents that keep their meaning.")
    if loc.get("notes"):
        lines.append("- Owner notes: " + loc["notes"])
    if row.get("title"):
        lines.append(f"- This episode tells the story \"{row['title']}\".")
    lines.append(f"- This is episode {row['n']} of {plan['count']} in a series adapted from \"{title}\". "
                 f"Runtime must land between {plan['min_minutes']} and {plan['max_minutes']} minutes "
                 f"(aim for {plan['target_minutes']}).")
    lines.append('- Add a "localization" object to the JSON: {"source_language": "' + lang + '", '
                 '"names": {"<original name>": "<name used>"}, "places": {"<original place>": "<place used>"}}.')
    bible = plan.get("bible") or {}
    if bible.get("names") or bible.get("places"):
        lines.append("- SERIES BIBLE from the owner-approved pilot. Reuse these exactly for any recurring person or "
                     "place: names " + json.dumps(bible.get("names", {}), ensure_ascii=False) +
                     "; places " + json.dumps(bible.get("places", {}), ensure_ascii=False) +
                     ". Keep the pilot's frame story, narrator voice, tone and pacing.")
    if extra_notes:
        lines.append("\n# SCRIPT AUDIT NOTES TO FIX (from the independent reviewer; fix every one)")
        lines.extend(f"- seg {n.get('seg')}: {n.get('problem')} -> {n.get('fix')}" for n in extra_notes[:20])
    lines.append("Reply with ONLY the story.json object.")
    return "\n".join(lines)


def next_episode_number(root):
    used = [int(p.name[6:]) for p in (Path(root) / "production").glob("story-*") if p.name[6:].isdigit()]
    return max(used, default=0) + 1


def write_episode(root, plan, index, previous=None, notes=None):
    """Write one planned episode's script as a parked draft. Returns its episode ID."""
    from .adapt import adapt

    root = Path(root)
    row = plan["episodes"][index]
    source = source_text(root, plan, row)
    if previous:
        ep = safe_child(root / "production", previous)
    else:
        ep = root / "production" / f"story-{next_episode_number(root):02d}"
        ep.mkdir(parents=True)
        atomic_json(ep / "book.json", {"id": plan["book"], "first": row.get("first"), "last": row.get("last"),
                                       "series_index": row["n"], "unit": plan["unit"], "title": row.get("title")})
        # Parked until the owner deliberately builds it; the producer cron skips drafts.
        atomic_json(ep / "state.json", {"status": "skipped", "draft": True})
        (ep / "source.txt").write_text(source)
    try:
        adapt(root, ep / "source.txt", ep, row["n"], plan["target_minutes"],
              ep / "story.json" if previous else None, brief=brief(root, plan, row, notes))
    except Exception:
        if not previous:
            atomic_json(ep / "state.json", {"status": "failed", "draft": True,
                                            "error": "Script writing failed. Check Activity, then retry."})
        raise
    return ep.name


def episode_plan(root, ep_id):
    ref = read_json(safe_child(Path(root) / "production", ep_id) / "book.json", {}) or {}
    if not ref.get("series_index") or not ref.get("id"):
        return None, None
    plan = load_plan(root, ref["id"])
    if not plan:
        return None, None
    idx = next((i for i, r in enumerate(plan["episodes"]) if r.get("episode") == ep_id), None)
    return plan, idx


def audit_script(root, ep_id, provider=None):
    """An available reviewer checks the script against its source before rendering."""
    from .supervisor import ask_reviewer

    root = Path(root)
    ep = safe_child(root / "production", ep_id)
    if not (ep / "story.json").exists():
        raise ValueError("This episode has no script yet")
    story = json.loads((ep / "story.json").read_text())
    from .quality_parts import ranges, normalized_scores
    parts = ranges(story.get("segments", []))
    source = (ep / "source.txt").read_text()[:40000] if (ep / "source.txt").exists() else "(source not stored)"
    plan, idx = episode_plan(root, ep_id)
    loc = brief(root, plan, plan["episodes"][idx]) if plan else "(single episode; no series brief)"
    direction = (root / "production" / "DIRECTION.md").read_text()[:6000]
    lines = "\n".join(
        f"seg {i} [{s.get('role')}|{s.get('emotion')}@{s.get('intensity')}|{(s.get('stage') or {}).get('shot')}] "
        f"{s.get('directed') or s.get('text')}"
        for i, s in enumerate(story.get("segments", []))
    )
    prompt = f"""You are the independent script editor for "Beyond the Pages". Before any voice or animation work,
audit this written episode script against its source text and the series brief. Do not use any tools.

SERIES BRIEF THE WRITER HAD TO FOLLOW:
{loc}

STANDING DIRECTION RULES (excerpt):
{direction}

SOURCE TEXT (the original, or its faithful English translation for translated series):
{source}

SCRIPT: title {story.get('title')!r}, setting {story.get('setting')!r}
localization map: {json.dumps(story.get('localization', {}), ensure_ascii=False)}
{lines}

Review each section separately: {json.dumps(parts)}. Score every section and include a numbered fix note for every section below 8.0.

Check, citing segment numbers:
1. Translation: natural spoken English, nothing untranslated, no mistranslated meaning.
2. Faithfulness: every plot turn, the theme and the emotional arc of the source survive; nothing important invented.
3. Localization: names and places follow the brief consistently; customs and objects have sensible local equivalents.
4. Drama: strong hook, scenes acted out in dialogue, one clear emotional peak, an ending that makes viewers comment.
5. Staging and performance: speakers visible, emotions and tags fit the lines, length fits the brief.

Score honestly (8.0 is the target for each section; 7.0 is acceptable after three fix rounds). Reply with ONLY JSON:
{{"score": <0-10, one decimal>,
  "scores": {{"translation": <0-10>, "faithfulness": <0-10>, "localization": <0-10>, "drama": <0-10>, "staging": <0-10>}},
  "verdict": "pass" | "fix",
  "part_scores": [{{"part": <section number>, "score": <0-10>, "note": "<specific issue or strength>"}}],
  "summary": "<2-3 plain sentences for the owner>",
  "notes": [{{"seg": <n>, "area": "translation|faithfulness|localization|drama|staging", "problem": "...", "fix": "<exact change>"}}]}}
Use "pass" when the overall script and every section reach 8.0. At most 12 notes, most important first."""
    from .studio_control import report
    report(f"Reviewing the {ep_id} script against the source")
    verdict, reviewer = ask_reviewer(prompt, ep, ep, provider=provider)
    if not isinstance(verdict, dict) or "score" not in verdict:
        raise ValueError("The reviewer returned an unusable script audit. Retry.")
    part_scores = normalized_scores(verdict.get("part_scores"), parts)
    from .quality_parts import passing
    record = {
        "score": verdict.get("score"),
        "scores": verdict.get("scores", {}),
        "part_scores": part_scores,
        "part_scoring_required": True,
        "verdict": "pass" if float(verdict.get("score", 0)) >= 7.0 and passing(part_scores, parts, 7.0) else "fix",
        "summary": str(verdict.get("summary", ""))[:1500],
        "notes": [n for n in verdict.get("notes", []) if isinstance(n, dict)][:12],
        "reviewer": reviewer,
        "script_hash": script_hash(ep),
        "at": time.time(),
    }
    with (ep / "script_audits.jsonl").open("a") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    atomic_json(ep / "script_audit.json", record)
    if plan and plan.get("pilot") == ep_id and plan.get("stage") == "pilot_script":
        plan["stage"] = "pilot_audited"
        atomic_json(plan_file(root, plan["book"]), plan)
    return record


def latest_script_audit(ep_dir):
    audit = read_json(Path(ep_dir) / "script_audit.json", {}) or {}
    audit["current"] = bool(audit) and audit.get("script_hash") == script_hash(ep_dir)
    return audit


def fix_script(root, ep_id):
    """Rewrite the script with the latest Claude script-audit notes, keeping its good choices."""
    root = Path(root)
    ep = safe_child(root / "production", ep_id)
    audit = latest_script_audit(ep)
    if not audit.get("current") or not audit.get("notes"):
        raise ValueError("Run a script audit on the current script first")
    plan, idx = episode_plan(root, ep_id)
    if not plan:
        raise ValueError("Audit fixes are available for series episodes")
    writer_fix_until_checked(root, plan["book"], idx, ep_id, audit["notes"])
    return "Script rewritten with Claude's notes and self-checked. Audit it again before building."


AGY_SELF_ROUNDS = 2


def agy_self_check(root, ep_id, notes):
    """Writer checks whether each Claude note is applied in the script. Returns notes still unfixed."""
    from .adapt import call_writer, extract_json

    ep = safe_child(Path(root) / "production", ep_id)
    story = json.loads((ep / "story.json").read_text())
    lines = "\n".join(f"seg {i}: {s.get('directed') or s.get('text')}" for i, s in enumerate(story.get("segments", [])))
    checklist = "\n".join(f"- seg {n.get('seg')}: {n.get('problem')} -> required: {n.get('fix')}" for n in notes[:12])
    prompt = (
        "Check whether each required fix is applied in this script. Do not rewrite anything. Use no tools.\n"
        "Reply ONLY JSON: {\"unfixed\": [{\"seg\": <n>, \"problem\": \"...\", \"fix\": \"...\"}]} "
        "(empty list when every fix is applied).\n\nREQUIRED FIXES:\n" + checklist + "\n\nSCRIPT:\n" + lines
    )
    _, text = call_writer(prompt, role="writer")
    data = extract_json(text)
    return [n for n in data.get("unfixed", []) if isinstance(n, dict)]


def writer_fix_until_checked(root, book_id, idx, ep_id, notes):
    """Writer applies Claude's notes, checks its own work, and reapplies anything unfixed before Claude re-audits."""
    from .studio_control import report

    from .script_parts import apply_segment_notes
    pending = notes
    ep = safe_child(Path(root) / "production", ep_id)
    for round_no in range(1, AGY_SELF_ROUNDS + 1):
        try:
            writer, revised = apply_segment_notes(Path(root), ep, pending)
            old_path = ep / "story.json"
            (ep / "story.prev.json").write_bytes(old_path.read_bytes())
            atomic_json(old_path, revised)
            report(f"{writer} revised {len(pending)} script segment(s) in {ep_id}")
        except Exception as exc:
            report(f"Segment revision unavailable ({type(exc).__name__}); writing the complete script")
            write_episode(root, load_plan(root, book_id), idx, previous=ep_id, notes=pending)
        left = agy_self_check(root, ep_id, notes)
        if not left:
            return
        pending = left
        if round_no < AGY_SELF_ROUNDS:
            report(f"Antigravity self-check on {ep_id}: {len(left)} note(s) still unfixed; reapplying")
    report(f"Antigravity self-check on {ep_id}: sending to Claude with notes still open")


def agy_audit(root, ep_id):
    """Antigravity scores its own script against the same checklist Claude uses. Returns score and notes."""
    from .adapt import call_writer, extract_json

    ep = safe_child(Path(root) / "production", ep_id)
    story = json.loads((ep / "story.json").read_text())
    source = (ep / "source.txt").read_text()[:20000] if (ep / "source.txt").exists() else "(source not stored)"
    lines = "\n".join(f"seg {i} [{s.get('role')}|{s.get('emotion')}] {s.get('directed') or s.get('text')}"
                      for i, s in enumerate(story.get("segments", [])))
    prompt = (
        "Audit this episode script against its source. Do not rewrite it. Do not use tools.\n"
        "Check: translation quality, faithfulness to the source, localization consistency, drama (hook, dialogue, peak, "
        "ending), staging and emotion fit. Score honestly; 7.0 means ready for independent review.\n"
        "Reply ONLY JSON: {\"score\": <0-10>, \"summary\": \"...\", \"notes\": [{\"seg\": <n>, "
        "\"problem\": \"...\", \"fix\": \"exact change\"}]} (at most 12 notes).\n\n"
        "SOURCE:\n" + source + "\n\nSCRIPT:\n" + lines
    )
    _, text = call_writer(prompt, role="writer")
    data = extract_json(text)
    notes = [n for n in data.get("notes", []) if isinstance(n, dict)][:12]
    return {"score": float(data.get("score", 0) or 0), "summary": str(data.get("summary", ""))[:500], "notes": notes}


AGY_PASS = 8.0


def audit_and_fix(root, ep_id):
    """Audit each script section up to three times with one available reviewer."""
    from .studio_control import report
    from .quality_parts import ranges, passing

    root = Path(root)
    plan, idx = episode_plan(root, ep_id)
    ep = safe_child(root / "production", ep_id)
    audit = None
    for round_no in range(1, 4):
        try:
            audit = audit_script(root, ep_id, provider="agy")
        except RuntimeError:
            try:
                audit = audit_script(root, ep_id, provider="claude")
            except RuntimeError:
                from .provider_limits import active
                from .studio_control import RetryLater
                until = float(active(root).get("agy", {}).get("until", 0) or 0)
                if until > time.time():
                    raise RetryLater("Script audit waits for Antigravity quota reset.", until) from None
                raise
        report(f"{audit.get('reviewer', 'Reviewer')} script check {round_no}/3: {audit['score']}/10")
        parts = ranges(json.loads((ep / "story.json").read_text())["segments"])
        if float(audit.get("score", 0)) >= 8.0 and passing(audit.get("part_scores", []), parts, 8.0):
            return audit
        if round_no == 3 or not audit.get("notes") or not plan:
            return audit
        report(f"Revising affected segments in {ep_id} ({round_no}/3)")
        writer_fix_until_checked(root, plan["book"], idx, ep_id, audit["notes"])
    return audit


def save_script(root, data):
    """Owner edits spoken lines (with optional performance tags); the script must still validate."""
    from .validate import EMOTIONS, validate

    root = Path(root)
    ep = safe_child(root / "production", data["id"])
    path = ep / "story.json"
    if not path.exists():
        raise ValueError("This episode has no script yet")
    if (read_json(ep / "state.json", {}) or {}).get("status") == "producing":
        raise ValueError("This episode is being built. Edit it after the build finishes.")
    if script_hash(ep) != data.get("version"):
        raise ValueError("The script changed since you opened it. Reload before saving.")
    story = json.loads(path.read_text())
    if data.get("segments") is not None:
        story["segments"] = restructure(story.get("segments", []), data["segments"])
        edits = data["segments"]
    else:
        segs = story.get("segments", [])
        edits = data.get("lines")
        if not isinstance(edits, list) or not edits or len(edits) > len(segs):
            raise ValueError("No script changes to save")
        for edit in edits:
            i = int(edit.get("i", -1))
            directed = str(edit.get("directed", "")).strip()
            if not 0 <= i < len(segs) or not 1 <= len(directed) <= 600:
                raise ValueError("Each edited line needs 1–600 characters")
            emotion = edit.get("emotion")
            if emotion is not None:
                if emotion not in EMOTIONS:
                    raise ValueError(f"Line {i + 1}: unknown emotion")
                segs[i]["emotion"] = emotion
            segs[i]["directed"] = directed
            segs[i]["text"] = re.sub(r"\s+", " ", re.sub(r"\[[^\]]+\]", "", directed)).strip()
    tmp = ep / ".validate-edit"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    try:
        (tmp / "story.json").write_text(json.dumps(story, indent=2, ensure_ascii=False))
        if (ep / "art").exists():
            (tmp / "art").symlink_to((ep / "art").resolve())
        errors, _ = validate(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if errors:
        raise ValueError("Script not saved: " + "; ".join(errors[:3]))
    shutil.copyfile(path, ep / "story.prev.json")
    atomic_json(path, story)
    return f"Saved the script ({len(story['segments'])} lines). Run a script audit before building."

# Characters with a voice profile in voices.VOICE_PROFILES (kept here to avoid importing the voice engine).
ROLES = {"eli", "jack", "ben", "thomas", "stranger", "crowe", "deputy", "clara", "elder", "youngman"}
SFX = {"none", "thunder", "door_slam", "door_open", "creak", "footsteps", "footsteps_wet", "footsteps_wood", "whoosh",
       "swish", "fire_flare", "impact", "punch", "bell", "water_splash", "tea", "birds"}


def restructure(original, items):
    """Rebuild the segment list from the editor: kept lines (src), new lines, new order, expression edits."""
    import copy

    from .validate import EMOTIONS, NARRATOR, POSES, POSITIONS, SHOTS

    if not isinstance(items, list) or not 1 <= len(items) <= 200:
        raise ValueError("A script needs 1–200 lines")
    used, out = set(), []
    for k, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise ValueError(f"Line {k} is malformed")
        src = item.get("src")
        if src is not None:
            src = int(src)
            if not 0 <= src < len(original) or src in used:
                raise ValueError(f"Line {k} refers to an unknown original line")
            used.add(src)
            seg = copy.deepcopy(original[src])
        else:
            if not original and not out:
                raise ValueError("Nothing to base a new line on")
            seg = copy.deepcopy(out[-1] if out else original[0])
            seg["sfx"] = "none"
        role = item.get("role", seg.get("role", NARRATOR))
        if role not in ROLES:
            raise ValueError(f"Line {k}: unknown character '{str(role)[:20]}'")
        emotion = item.get("emotion", seg.get("emotion", "neutral"))
        if emotion not in EMOTIONS:
            raise ValueError(f"Line {k}: unknown emotion")
        try:
            intensity = round(float(item.get("intensity", seg.get("intensity", 0.5))), 2)
        except (TypeError, ValueError):
            raise ValueError(f"Line {k}: intensity must be a number") from None
        if not 0 <= intensity <= 1:
            raise ValueError(f"Line {k}: intensity must be 0–1")
        directed = re.sub(r"\s+", " ", str(item.get("directed", seg.get("directed") or seg.get("text", "")))).strip()
        if not 1 <= len(directed) <= 600:
            raise ValueError(f"Line {k} needs 1–600 characters")
        sfx = item.get("sfx", seg.get("sfx", "none")) or "none"
        if sfx not in SFX:
            raise ValueError(f"Line {k}: unknown sound effect")
        seg.update(role=role, emotion=emotion, intensity=intensity, directed=directed, sfx=sfx,
                   text=re.sub(r"\s+", " ", re.sub(r"\[[^\]]+\]", "", directed)).strip())
        stage = seg.setdefault("stage", {})
        shot = item.get("shot", stage.get("shot", "two"))
        if shot not in SHOTS:
            raise ValueError(f"Line {k}: unknown shot")
        stage["shot"] = shot
        stage["focus"] = role
        actors = stage.setdefault("actors", [])
        speaker = next((a for a in actors if a.get("role") == role), None)
        if speaker is None and role != NARRATOR:
            taken = {a.get("pos") for a in actors}
            free = next((p for p in ("center", "left", "right", "far-left", "far-right") if p not in taken), "center")
            speaker = {"role": role, "pos": free, "pose": "talk", "facing": "left" if free in {"right", "far-right"} else "right"}
            actors.append(speaker)
            while len(actors) > 3:
                actors.pop(next(i for i, a in enumerate(actors) if a is not speaker))
        if speaker is not None:
            pose = item.get("pose", speaker.get("pose", "talk"))
            if pose not in POSES:
                raise ValueError(f"Line {k}: unknown pose")
            facing = item.get("facing", speaker.get("facing", "right"))
            if facing not in {"left", "right"}:
                raise ValueError(f"Line {k}: facing must be left or right")
            speaker.update(pose=pose, facing=facing)
            if speaker.get("pos") not in POSITIONS:
                speaker["pos"] = "center"
        out.append(seg)
    return out


def require_script_audit(root, ep_id, override=False):
    """Series episodes may only be built from a script Claude has audited in its current form."""
    ep = safe_child(Path(root) / "production", ep_id)
    plan, _ = episode_plan(root, ep_id)
    if not plan:
        return
    audit = latest_script_audit(ep)
    if not audit.get("current"):
        raise ValueError("Audit the current script with Claude or Antigravity before building this episode")
    from .quality_parts import ranges, passing
    parts = ranges(json.loads((ep / "story.json").read_text())["segments"])
    if (float(audit.get("score", 0)) < 7.0 or
        (audit.get("part_scoring_required") and not passing(audit.get("part_scores", []), parts, 7.0))) and not override:
        raise ValueError(f"The reviewer scored this script {audit.get('score')}/10. Apply the fixes, or choose Build anyway.")
    if plan.get("pilot") == ep_id and plan.get("stage") in {"pilot_script", "pilot_audited"}:
        plan["stage"] = "pilot_review"
        atomic_json(plan_file(root, plan["book"]), plan)


def approve(root, data, actor_id):
    root = Path(root)
    plan = load_plan(root, data["id"])
    if not plan:
        raise ValueError("Plan this series first")
    if plan.get("stage") in {"approved", "building_rest", "complete", "producing"}:
        return "The pilot is already approved."
    if plan.get("auto") and plan.get("stage") != "pilot_review":
        raise ValueError("The pilot video is not ready for approval yet")
    pilot = plan.get("pilot")
    ep = safe_child(root / "production", pilot or "missing")
    if not (ep / "episode.mp4").exists():
        raise ValueError("Build the pilot video and review it before approving")
    story = read_json(ep / "story.json", {}) or {}
    loc = story.get("localization") if isinstance(story.get("localization"), dict) else {}
    plan["bible"] = {
        "names": {str(k)[:80]: str(v)[:80] for k, v in (loc.get("names") or {}).items()},
        "places": {str(k)[:80]: str(v)[:80] for k, v in (loc.get("places") or {}).items()},
        "setting": story.get("setting"),
    }
    if plan.get("auto"):
        plan.update(stage="producing", approved_at=time.time(), approved_by=actor_id)
        atomic_json(plan_file(root, plan["book"]), plan)
        nxt = queue_next_video(root, plan["book"], actor_id)
        return f"Pilot approved. Making the other videos one after another{' starting with ' + nxt if nxt else ''}."
    plan.update(stage="approved", approved_at=time.time(), approved_by=actor_id)
    atomic_json(plan_file(root, plan["book"]), plan)
    return "Pilot approved. Its names, places and style are now the series bible."


def is_draft(root, ep_id):
    st = read_json(safe_child(Path(root) / "production", ep_id) / "state.json", {}) or {}
    return st.get("status") == "skipped" and st.get("draft") and not st.get("archived")


import threading
_PLAN_LOCK = threading.Lock()


def prepare_episode(root, book_id, idx):
    """Make sure planned row idx has a script Claude has audited; write it if missing. Returns (ep_id, audit)."""
    plan = load_plan(root, book_id)
    ep_id = plan["episodes"][idx].get("episode")
    if not ep_id:
        ep_id = write_episode(root, plan, idx)
        with _PLAN_LOCK:
            plan = load_plan(root, book_id)
            plan["episodes"][idx]["episode"] = ep_id
            atomic_json(plan_file(root, book_id), plan)
    ep = safe_child(Path(root) / "production", ep_id)
    audit = latest_script_audit(ep)
    if not audit.get("current"):
        from .studio_control import report
        audit = audit_script(root, ep_id)
        rounds = 0
        from .quality_parts import ranges, passing
        parts = ranges(json.loads((ep / "story.json").read_text())["segments"])
        while (float(audit.get("score", 0)) < 8.0 or not passing(audit.get("part_scores", []), parts, 8.0)) and audit.get("notes") and rounds < SCRIPT_FIX_ROUNDS:
            rounds += 1
            report(f"Claude scored {ep_id} {audit.get('score')}/10; Antigravity applies the notes (fix {rounds} of {SCRIPT_FIX_ROUNDS})")
            writer_fix_until_checked(root, book_id, idx, ep_id, audit["notes"])
            audit = audit_script(root, ep_id)
    if idx == 0:
        with _PLAN_LOCK:
            plan = load_plan(root, book_id)
            if plan.get("auto"):
                story = read_json(ep / "story.json", {}) or {}
                loc = story.get("localization") if isinstance(story.get("localization"), dict) else {}
                plan["pilot"] = ep_id
                plan["bible"] = {"names": {str(k)[:80]: str(v)[:80] for k, v in (loc.get("names") or {}).items()},
                                 "places": {str(k)[:80]: str(v)[:80] for k, v in (loc.get("places") or {}).items()},
                                 "setting": story.get("setting")}
                atomic_json(plan_file(root, book_id), plan)
    return ep_id, audit


def start_pilot_video(root, book_id, actor_id):
    plan = load_plan(root, book_id)
    if not plan.get("pilot"):
        raise ValueError("The pilot script has not passed its audit yet. Run Write all scripts again.")
    plan["stage"] = "pilot_video"
    atomic_json(plan_file(root, book_id), plan)
    queue_episode_build(root, plan["pilot"], actor_id)
    return f"All scripts are ready. Making the pilot video ({plan['pilot']})."


def chain(root, action, book_id, step, actor_id):
    from .studio_auth import Auth
    from .studio_control import submit

    submit(root, action, {"id": book_id, "step": step}, actor=Auth(root).user_by_id(actor_id))


def write_all(root, data, actor_id):
    """Write and script-audit unwritten planned episodes, up to SCRIPT_BATCH at a time, leaving them as drafts."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from .studio_control import report, set_lane, clear_lanes

    SCRIPT_BATCH = 3
    root = Path(root)
    plan = load_plan(root, data["id"])
    if not plan:
        raise ValueError("Plan this series first")
    if plan.get("auto"):
        if plan.get("stage") not in {"stories_ready", "scripting"}:
            raise ValueError("Scripts are written after the stories are ready")
        if plan["stage"] == "stories_ready":
            plan["stage"] = "scripting"
            atomic_json(plan_file(root, plan["book"]), plan)
    pending = [i for i, r in enumerate(plan["episodes"]) if not r.get("episode")
               or not latest_script_audit(safe_child(root / "production", r["episode"])).get("current")
               or (i == 0 and plan.get("auto") and not plan.get("pilot"))]
    if not pending:
        return start_pilot_video(root, plan["book"], actor_id) if plan.get("auto") else "Every planned episode already has a script."
    # The pilot defines the series bible later episodes follow, so it is written alone.
    batch = [0] if 0 in pending and plan.get("auto") else pending[:SCRIPT_BATCH]
    results = []
    clear_lanes()

    def lane(idx):
        r = plan["episodes"][idx]
        title = (r.get("title") or "").strip()
        return f"Episode {r['n']}" + (f" ({title[:40]})" if title else "") + (" · pilot" if idx == 0 and plan.get("auto") else "")

    if len(batch) == 1:
        set_lane(lane(batch[0]))
        try:
            ep_id, audit = prepare_episode(root, plan["book"], batch[0])
        finally:
            set_lane(None)
        results.append((batch[0], ep_id, audit))
    else:
        def do_ep(idx):
            set_lane(lane(idx))
            try:
                return idx, *prepare_episode(root, plan["book"], idx)
            except Exception as exc:
                report(f"failed: {str(exc)[:120]}")
                raise
        with ThreadPoolExecutor(max_workers=SCRIPT_BATCH) as pool:
            futures = {pool.submit(do_ep, idx): idx for idx in batch}
            for fut in as_completed(futures):
                try:
                    results.append(fut.result())
                except Exception as exc:
                    report(f"Episode {plan['episodes'][futures[fut]]['n']} failed: {exc}")
    if not results:
        raise ValueError("No script in this batch could be written. Check the Activity log, then retry.")
    remaining_after = len(pending) - len(results)
    pilot_ready = plan.get("auto") and any(idx == 0 for idx, _, _ in results)
    if pilot_ready:
        plan = load_plan(root, plan["book"])
        plan["stage"] = "pilot_review"
        plan["pilot"] = results[0][1]
        atomic_json(plan_file(root, plan["book"]), plan)
    elif remaining_after > 0:
        chain(root, "series_write_all", plan["book"], plan["episodes"][batch[-1]]["n"] + 1, actor_id)
    elif plan.get("auto") and results:
        start_pilot_video(root, plan["book"], actor_id)
    summaries = []
    for idx, ep_id, audit in results:
        n = plan["episodes"][idx]["n"]
        summaries.append(f"Episode {n} ({ep_id}) {audit.get('score')}/10")
    return f"Scripts done: {'; '.join(summaries)}. {remaining_after} still to write."


def continue_series(root, data, actor_id):
    """Write (if needed), audit and queue the next episode after the pilot, then requeue itself."""
    root = Path(root)
    plan = load_plan(root, data["id"])
    if plan.get("stage") not in {"approved", "building_rest"}:
        raise ValueError("Approve the pilot before building the rest of the series")
    pending = [i for i, r in enumerate(plan["episodes"])
               if r.get("episode") != plan.get("pilot") and (not r.get("episode") or is_draft(root, r["episode"]))]
    if not pending:
        plan["stage"] = "complete"
        atomic_json(plan_file(root, plan["book"]), plan)
        return "Every planned episode has a script and is queued."
    idx = pending[0]
    plan["stage"] = "building_rest"
    atomic_json(plan_file(root, plan["book"]), plan)
    ep_id, audit = prepare_episode(root, plan["book"], idx)
    # Hand the episode to the normal producer queue (voice, art, sound, render, Claude video audit).
    atomic_json(safe_child(root / "production", ep_id) / "state.json", {"status": "queued", "requested": time.time()})
    remaining = len(pending) - 1
    if remaining:
        chain(root, "series_continue", plan["book"], plan["episodes"][idx]["n"] + 1, actor_id)
    else:
        plan = load_plan(root, data["id"])
        plan["stage"] = "complete"
        atomic_json(plan_file(root, plan["book"]), plan)
    return (f"Episode {plan['episodes'][idx]['n']} ({ep_id}) script audited {audit.get('score')}/10 and queued for "
            f"production. {remaining} still to queue.")


# ---------------------------------------------------------------------------------------------
# Automatic book pipeline: translate the whole book -> AI finds stories -> owner adjusts ->
# Antigravity writes every script (Claude audit, Antigravity fixes, Claude re-audit) ->
# pilot video (render, Claude video audit, Antigravity fixes, until it passes) -> owner approves
# the pilot -> every remaining video is made the same way, one after another.
# ---------------------------------------------------------------------------------------------

CHUNK_BYTES = 30000  # source bytes per translation call (~10k Bengali characters)
PART_WORDS = 6000  # longer stories become several episodes
MIN_STORY_WORDS = 150  # shorter "stories" are headings or fragments; merged into the previous one
SCRIPT_FIX_ROUNDS = 3
AUTO_STAGES = {"translating", "stories_ready", "scripting", "pilot_video", "pilot_review", "producing", "complete"}


def translation_dir(root, book_id):
    return safe_child(Path(root) / "books", book_id) / "translation"


def source_paragraphs(root, book_id):
    """Original-language paragraphs with a flag where a chapter or story file begins."""
    d = safe_child(Path(root) / "books", book_id)
    pages = read_json(d / "pages.json", None)
    if pages:
        blocks = [("\n".join(p.get("text", "") for p in pages), True)]
    else:
        files = sorted(d.glob("story_*.txt"))
        if not files:
            raise ValueError("This book has no extracted text yet")
        blocks = [(f.read_text(), True) for f in files]
    out = []
    for text, chapter in blocks:
        paras = [re.sub(r"[ \t]+", " ", p).strip() for p in re.split(r"\n\s*\n|\n(?=\s{2,})", text)]
        paras = [p for p in paras if p]
        for i, p in enumerate(paras):
            out.append({"text": p, "chapter_start": chapter and i == 0})
    return out


def make_chunks(paragraphs, limit=CHUNK_BYTES):
    """Group paragraphs into translation calls; a chapter always starts a new call."""
    flat = []
    for p in paragraphs:
        if len(p["text"].encode()) <= limit:
            flat.append(p)
            continue
        piece, first = "", True
        for sentence in re.split(r"(?<=[।.!?])\s+", p["text"]):
            if piece and len((piece + " " + sentence).encode()) > limit:
                flat.append({"text": piece, "chapter_start": p["chapter_start"] and first})
                first, piece = False, ""
            piece = (piece + " " + sentence).strip()
        if piece:
            flat.append({"text": piece, "chapter_start": p["chapter_start"] and first})
    chunks, cur, size = [], [], 0
    for p in flat:
        b = len(p["text"].encode())
        if cur and (size + b > limit or p["chapter_start"]):
            chunks.append(cur)
            cur, size = [], 0
        cur.append(p)
        size += b
    if cur:
        chunks.append(cur)
    return chunks


def sync_translation_sources(tdir, chunks):
    """Preserve translated parts when their source paragraphs did not change."""
    # Keep completed translations whose source chunk is unchanged. Archive only revised or removed
    # parts so a PDF correction does not translate the entire book again.
    tdir.mkdir(parents=True, exist_ok=True)
    archive = tdir / "archive" / str(time.time_ns())
    for i, chunk in enumerate(chunks):
        source_file = tdir / f"src-{i:03d}.json"
        prior = read_json(source_file, [])
        if [p.get("text") for p in prior] == [p["text"] for p in chunk]:
            continue
        archive.mkdir(parents=True, exist_ok=True)
        for prefix in ("src", "en", "hist"):
            old_file = tdir / f"{prefix}-{i:03d}.json"
            if old_file.exists():
                shutil.move(str(old_file), str(archive / old_file.name))
        atomic_json(source_file, chunk)
    for source_file in tdir.glob("src-*.json"):
        i = int(source_file.stem.split("-")[-1])
        if i < len(chunks):
            continue
        archive.mkdir(parents=True, exist_ok=True)
        for prefix in ("src", "en", "hist"):
            old_file = tdir / f"{prefix}-{i:03d}.json"
            if old_file.exists():
                shutil.move(str(old_file), str(archive / old_file.name))

def start_auto(root, data):
    """Plan a book for the automatic pipeline and start translating it."""
    root = Path(root)
    book_id = data["id"]
    old = load_plan(root, book_id)
    if old.get("stage") in {"approved", "building_rest", "complete", "pilot_review", "producing", "pilot_video"}:
        raise ValueError("Video production has started for this series. Edit individual episodes instead.")
    profile = channel_profile(root, data.get("channel"))
    lo, hi = int(profile.get("min_minutes", 1)), int(profile.get("max_minutes", 60))
    minimum, maximum = int(data.get("min_minutes", lo)), int(data.get("max_minutes", hi))
    if not lo <= minimum <= maximum <= hi:
        raise ValueError(f"This channel allows episodes of {lo}–{hi} minutes")
    target = float(data.get("target_minutes") or (minimum + maximum) / 2)
    if not minimum <= target <= maximum:
        raise ValueError("The target length must sit between the minimum and maximum")
    names = data.get("names", "localize")
    if names not in NAME_POLICIES:
        raise ValueError("Choose whether to localize or keep character names")
    chunks = make_chunks(source_paragraphs(root, book_id))
    tdir = translation_dir(root, book_id)
    source_lang = clean(data.get("source_language") or "Bengali", 40).lower()
    if source_lang == "english":
        tdir.mkdir(parents=True, exist_ok=True)
        for i, chunk in enumerate(chunks):
            paras = [p["text"] for p in chunk]
            starts = []
            if chunk and chunk[0].get("chapter_start"):
                starts.append({"paragraph": 0, "title": f"Part {i + 1}"})
            atomic_json(tdir / f"en-{i:03d}.json", {"paragraphs": paras, "story_starts": starts})
            atomic_json(tdir / f"src-{i:03d}.json", chunk)
        for row in old.get("episodes", []):
            if row.get("episode"):
                prev = safe_child(root / "production", row["episode"])
                if prev.is_dir() and not (prev / "episode.mp4").exists():
                    atomic_json(prev / "state.json", (read_json(prev / "state.json", {}) or {}) | {"status": "skipped", "archived": True})
        plan = {
            "book": book_id, "channel": profile.get("id"), "unit": "translation", "auto": True,
            "count": 0, "min_minutes": minimum, "max_minutes": maximum, "target_minutes": round(target, 1),
            "localization": {"source_language": "English", "target_language": "English",
                             "names": names, "setting": clean(data.get("setting"), 240), "notes": clean(data.get("notes"), 1200)},
            "translation": {"chunks": len(chunks), "done": len(chunks)},
            "episodes": [], "stage": "translating", "pilot": None, "bible": {}, "created": time.time(),
        }
        atomic_json(plan_file(root, book_id), plan)
        return plan
    existing_ok = tdir.exists() and all((tdir / f"en-{i:03d}.json").exists() for i in range(len(chunks)))
    if existing_ok:
        reuse = True
        for i, chunk in enumerate(chunks):
            existing_src = read_json(tdir / f"src-{i:03d}.json", [])
            if [p["text"] for p in existing_src] != [p["text"] for p in chunk]:
                reuse = False
                break
        if reuse:
            done = sum(1 for i in range(len(chunks)) if (tdir / f"en-{i:03d}.json").exists())
            for row in old.get("episodes", []):
                if row.get("episode"):
                    prev = safe_child(root / "production", row["episode"])
                    if prev.is_dir() and not (prev / "episode.mp4").exists():
                        atomic_json(prev / "state.json", (read_json(prev / "state.json", {}) or {}) | {"status": "skipped", "archived": True})
            plan = {
                "book": book_id, "channel": profile.get("id"), "unit": "translation", "auto": True,
                "count": 0, "min_minutes": minimum, "max_minutes": maximum, "target_minutes": round(target, 1),
                "localization": {"source_language": clean(data.get("source_language") or "Bengali", 40),
                                 "target_language": "English", "names": names,
                                 "setting": clean(data.get("setting"), 240), "notes": clean(data.get("notes"), 1200)},
                "translation": {"chunks": len(chunks), "done": done},
                "episodes": [], "stage": "translating", "pilot": None, "bible": {}, "created": time.time(),
            }
            atomic_json(plan_file(root, book_id), plan)
            return plan
    sync_translation_sources(tdir, chunks)
    # Old drafts from an earlier plan are archived (built videos are kept).
    for row in old.get("episodes", []):
        if row.get("episode"):
            prev = safe_child(root / "production", row["episode"])
            if prev.is_dir() and not (prev / "episode.mp4").exists():
                atomic_json(prev / "state.json", (read_json(prev / "state.json", {}) or {}) | {"status": "skipped", "archived": True})
    plan = {
        "book": book_id, "channel": profile.get("id"), "unit": "translation", "auto": True,
        "count": 0, "min_minutes": minimum, "max_minutes": maximum, "target_minutes": round(target, 1),
        "localization": {"source_language": clean(data.get("source_language") or "Bengali", 40), "target_language": "English",
                         "names": names, "setting": clean(data.get("setting"), 240), "notes": clean(data.get("notes"), 1200)},
        "translation": {"chunks": len(chunks), "done": sum(1 for i in range(len(chunks)) if (tdir / f"en-{i:03d}.json").exists())},
        "episodes": [], "stage": "translating", "pilot": None, "bible": {}, "created": time.time(),
    }
    atomic_json(plan_file(root, book_id), plan)
    return plan


def translate_prompt(lang, title, chunk, index, total, previous_title, localization=None):
    numbered = "\n\n".join(f"[{i}] {p['text']}" for i, p in enumerate(chunk))
    chapter = " This part begins a new chapter or story file of the book." if chunk and chunk[0]["chapter_start"] else ""
    loc = localization or {}
    notes = str(loc.get("notes") or "").strip()
    localization_rules = ""
    if loc.get("names") == "localize":
        localization_rules += "\nCharacter and place names must follow the localization brief below; do not preserve the original names when a replacement is specified."
    if notes:
        localization_rules += f"\nLOCALIZATION BRIEF (apply during translation):\n{notes}"
    return f"""You are a literary translator. Translate part {index + 1} of {total} of the {lang} book "{title}" into
faithful, natural English prose. Translate everything: do not summarize, shorten, adapt, censor or add anything.
Keep paragraph breaks.{localization_rules}{chapter}

Also mark where a NEW self-contained story begins inside this part (a chapter/story heading, or a clear switch to a
different tale with its own beginning, middle and end). Do not mark scene changes within one story.
The story running before this part: {previous_title or "(none yet; this is the start of the book)"}.

SOURCE PARAGRAPHS (numbered):
{numbered}

Reply with ONLY JSON, no markdown:
{{"paragraphs": ["<English paragraph>", "..."],
  "story_starts": [{{"paragraph": <index in YOUR paragraphs list>, "title": "<short English story title>"}}]}}"""


def _translate_one(root, book_id, plan, tdir, i, total, meta):
    """Translate a single chunk. Thread-safe: only reads shared state, writes to its own file."""
    from .adapt import call_writer, extract_json
    from .studio_control import report

    from .studio_control import set_lane
    set_lane(f"Part {i + 1:02d} of {total}")
    chunk = read_json(tdir / f"src-{i:03d}.json", [])
    prev = read_json(tdir / f"en-{i - 1:03d}.json", {}) if i else {}
    prev_title = (prev.get("story_starts") or [{}])[-1].get("title") if prev else None
    src_chars = sum(len(p["text"]) for p in chunk)
    result = None
    started = time.time()
    attempts = []
    writer = None
    for attempt in range(1, 3):
        report(f"translating (attempt {attempt} of 2)")
        a_start = time.time()
        writer, out = call_writer(translate_prompt(plan["localization"]["source_language"], meta.get("title") or book_id,
                                                   chunk, i, total, prev_title, plan.get("localization")))
        try:
            got = extract_json(out)
            paras = [str(p).strip() for p in got.get("paragraphs", []) if str(p).strip()]
        except Exception:
            attempts.append({"n": attempt, "writer": writer, "seconds": round(time.time() - a_start, 1),
                             "outcome": "rejected", "reason": "Reply was not valid JSON"})
            continue
        if not (paras and sum(len(p) for p in paras) >= 0.3 * src_chars):
            attempts.append({"n": attempt, "writer": writer, "seconds": round(time.time() - a_start, 1),
                             "outcome": "rejected",
                             "reason": f"Too short: {sum(len(p) for p in paras):,} of {src_chars:,} source characters (looks like a summary)"})
        else:
            attempts.append({"n": attempt, "writer": writer, "seconds": round(time.time() - a_start, 1), "outcome": "accepted"})
            starts = []
            for s in got.get("story_starts", []):
                try:
                    k = int(s.get("paragraph"))
                except (TypeError, ValueError):
                    continue
                if 0 <= k < len(paras):
                    starts.append({"paragraph": k, "title": clean(s.get("title"), 120)})
            if chunk and chunk[0]["chapter_start"] and not any(s["paragraph"] == 0 for s in starts):
                starts.insert(0, {"paragraph": 0, "title": ""})
            result = {"paragraphs": paras, "story_starts": starts}
            break
    if result is None:
        add_translation_version(tdir, i, {"kind": "failed", "started": started, "finished": time.time(),
                                          "attempts": attempts, "writer": writer})
        raise ValueError(f"Part {i + 1} could not be translated completely.")
    atomic_json(tdir / f"en-{i:03d}.json", result)
    add_translation_version(tdir, i, {"kind": "first", "started": started, "finished": time.time(),
                                      "attempts": attempts, "writer": writer, **result})
    return i


TRANSLATE_BATCH = 3


def translate_step(root, data, actor_id):
    """Translate up to TRANSLATE_BATCH chunks in parallel, then chain to self for the next batch."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from .studio_control import report

    root = Path(root)
    book_id = data["id"]
    plan = load_plan(root, book_id)
    if plan.get("stage") != "translating":
        return "Translation is not running for this series."
    tdir = translation_dir(root, book_id)
    total = plan["translation"]["chunks"]
    pending = [x for x in range(total) if not (tdir / f"en-{x:03d}.json").exists()]
    if not pending:
        return split_stories(root, book_id)
    meta = read_json(safe_child(root / "books", book_id) / "book.json", {}) or {}
    batch = pending[:TRANSLATE_BATCH]
    done_in_batch = []
    from .studio_control import clear_lanes
    clear_lanes()
    if len(batch) == 1:
        _translate_one(root, book_id, plan, tdir, batch[0], total, meta)
        done_in_batch.append(batch[0])
    else:
        report(f"Translating {len(batch)} parts in parallel: {', '.join(str(x+1) for x in batch)}")
        with ThreadPoolExecutor(max_workers=TRANSLATE_BATCH) as pool:
            futures = {pool.submit(_translate_one, root, book_id, plan, tdir, i, total, meta): i for i in batch}
            for fut in as_completed(futures):
                try:
                    done_in_batch.append(fut.result())
                except Exception as exc:
                    report(f"Part {futures[fut] + 1} failed: {exc}")
    plan = load_plan(root, book_id)
    plan["translation"]["done"] = sum(1 for x in range(total) if (tdir / f"en-{x:03d}.json").exists())
    atomic_json(plan_file(root, book_id), plan)
    still_pending = [x for x in range(total) if not (tdir / f"en-{x:03d}.json").exists()]
    if still_pending:
        chain(root, "series_translate", book_id, still_pending[0], actor_id)
        return f"Translated {len(done_in_batch)} parts ({plan['translation']['done']}/{total} done). {len(still_pending)} remaining."
    return f"Translated {len(done_in_batch)} parts ({total}/{total} done). " + split_stories(root, book_id)


TR_LOCK = threading.Lock()


def translation_history(tdir, i):
    """Every version of a translated part. Parts translated before history existed get one synthetic version."""
    hist = read_json(tdir / f"hist-{i:03d}.json", None)
    if hist is None:
        hist = []
        en = tdir / f"en-{i:03d}.json"
        cur = read_json(en, None)
        if cur:
            hist.append({"v": 1, "kind": "first", "started": None, "finished": en.stat().st_mtime,
                         "attempts": [], "writer": None, "legacy": True, **cur})
    return hist


def add_translation_version(tdir, i, entry):
    with TR_LOCK:
        hist = translation_history(tdir, i)
        entry["v"] = len([h for h in hist if h.get("kind") != "failed"]) + (0 if entry["kind"] == "failed" else 1)
        if entry.get("started") and entry.get("finished"):
            entry["seconds"] = round(entry["finished"] - entry["started"], 1)
        hist.append(entry)
        atomic_json(tdir / f"hist-{i:03d}.json", hist)
        return entry["v"]


def translation_comments(root, book_id):
    return read_json(safe_child(Path(root) / "books", book_id) / "translation_comments.json", []) or []


def translation_summary(root, book_id):
    root = Path(root)
    plan = load_plan(root, book_id) or {}
    tdir = translation_dir(root, book_id)
    total = (plan.get("translation") or {}).get("chunks", 0)
    comments = translation_comments(root, book_id)
    parts, prev_finish = [], None
    finishes = sorted((tdir / f"en-{x:03d}.json").stat().st_mtime for x in range(total) if (tdir / f"en-{x:03d}.json").exists())
    for x in range(total):
        hist = translation_history(tdir, x)
        good = [h for h in hist if h.get("kind") != "failed"]
        first = good[0] if good else None
        seconds, approx = (first or {}).get("seconds"), False
        if first and seconds is None and first.get("finished"):
            earlier = [f for f in finishes if f < first["finished"] - 1]
            gap = first["finished"] - earlier[-1] if earlier else None
            # Only trust gaps that look like one translation call; reused or copied files have meaningless times.
            if gap is not None and 10 <= gap <= 1800:
                seconds, approx = round(gap, 1), True
        src = read_json(tdir / f"src-{x:03d}.json", []) or []
        parts.append({
            "i": x, "done": bool(good), "versions": len(good), "failed": len(hist) - len(good),
            "seconds": seconds, "approx": approx,
            "revise_seconds": round(sum(h.get("seconds") or 0 for h in good[1:]), 1),
            "finished": good[-1]["finished"] if good else None,
            "paragraphs": len(src), "chars": sum(len(s.get("text", "")) for s in src),
            "open_comments": sum(1 for c in comments if c.get("part") == x and not c.get("resolved")),
            "comments": sum(1 for c in comments if c.get("part") == x),
        })
    meta = read_json(safe_child(root / "books", book_id) / "book.json", {}) or {}
    return {"book": book_id, "title": meta.get("title") or book_id, "chunks": total,
            "done": sum(1 for x in parts if x["done"]), "stage": plan.get("stage"),
            "language": (plan.get("localization") or {}).get("source_language"),
            "localization": plan.get("localization") or {}, "parts": parts}


def translation_part(root, book_id, i):
    root = Path(root)
    tdir = translation_dir(root, book_id)
    i = int(i)
    src = read_json(tdir / f"src-{i:03d}.json", None)
    if src is None:
        raise ValueError("That part does not exist")
    return {"book": book_id, "i": i, "source": [s.get("text", "") for s in src],
            "history": translation_history(tdir, i),
            "comments": [c for c in translation_comments(root, book_id) if c.get("part") == i]}


def revise_prompt(lang, title, source, current, comments, localization):
    numbered_src = "\n\n".join(f"[{k}] {s}" for k, s in enumerate(source))
    numbered_en = "\n\n".join(f"[{k}] {s}" for k, s in enumerate(current["paragraphs"]))
    notes = "\n".join(
        (f"- On English paragraph [{c['paragraph']}]: " if isinstance(c.get("paragraph"), int) else "- On the whole part: ")
        + c["text"] for c in comments)
    loc = (localization or {}).get("notes") or ""
    return f"""You are revising an existing English translation of part of the {lang} book "{title}".
Apply the reviewer's notes below. Change only what the notes ask for (and anything the same fix obviously requires
elsewhere in this part, such as a renamed character). Keep every other paragraph exactly as it is. Do not summarize,
shorten or add anything. Keep the paragraph breaks.{(chr(10) + "LOCALIZATION BRIEF: " + loc) if loc else ""}

REVIEWER NOTES:
{notes}

SOURCE PARAGRAPHS ({lang}, numbered):
{numbered_src}

CURRENT ENGLISH PARAGRAPHS (numbered):
{numbered_en}

Reply with ONLY JSON, no markdown:
{{"paragraphs": ["<English paragraph>", "..."],
  "story_starts": [{{"paragraph": <index in YOUR paragraphs list>, "title": "<short English story title>"}}],
  "changes": ["<one short line per change you made, naming the paragraph>"]}}"""


def revise_translation_part(root, data, actor_id):
    """Re-translate one part applying its open comments; the result becomes the part's next version."""
    from .adapt import call_writer, extract_json
    from .studio_control import report, set_lane

    root = Path(root)
    book_id, i = data["id"], int(data["part"])
    plan = load_plan(root, book_id)
    if not plan:
        raise ValueError("Plan this series first")
    tdir = translation_dir(root, book_id)
    cfile = safe_child(root / "books", book_id) / "translation_comments.json"
    open_comments = [c for c in (read_json(cfile, []) or []) if c.get("part") == i and not c.get("resolved")]
    if not open_comments:
        raise ValueError(f"Part {i + 1} has no open comments to apply")
    hist = translation_history(tdir, i)
    current = read_json(tdir / f"en-{i:03d}.json", None)
    if not current:
        raise ValueError(f"Part {i + 1} is not translated yet")
    if not (tdir / f"hist-{i:03d}.json").exists():
        atomic_json(tdir / f"hist-{i:03d}.json", hist)
    source = [s.get("text", "") for s in read_json(tdir / f"src-{i:03d}.json", [])]
    meta = read_json(safe_child(root / "books", book_id) / "book.json", {}) or {}
    set_lane(f"Part {i + 1:02d}")
    started, attempts, result, writer = time.time(), [], None, None
    for attempt in range(1, 3):
        report(f"applying {len(open_comments)} comment{'s' if len(open_comments) != 1 else ''} (attempt {attempt} of 2)")
        a_start = time.time()
        writer, out = call_writer(revise_prompt(plan["localization"]["source_language"], meta.get("title") or book_id,
                                                source, current, open_comments, plan.get("localization")))
        try:
            got = extract_json(out)
            paras = [str(x).strip() for x in got.get("paragraphs", []) if str(x).strip()]
        except Exception:
            attempts.append({"n": attempt, "writer": writer, "seconds": round(time.time() - a_start, 1),
                             "outcome": "rejected", "reason": "Reply was not valid JSON"})
            continue
        before = sum(len(x) for x in current["paragraphs"])
        if not paras or sum(len(x) for x in paras) < 0.6 * before:
            attempts.append({"n": attempt, "writer": writer, "seconds": round(time.time() - a_start, 1),
                             "outcome": "rejected",
                             "reason": f"Too short: {sum(len(x) for x in paras):,} of {before:,} characters"})
            continue
        attempts.append({"n": attempt, "writer": writer, "seconds": round(time.time() - a_start, 1), "outcome": "accepted"})
        starts = []
        for s in got.get("story_starts", []) or []:
            try:
                k = int(s.get("paragraph"))
            except (TypeError, ValueError):
                continue
            if 0 <= k < len(paras):
                starts.append({"paragraph": k, "title": clean(s.get("title"), 120)})
        result = {"paragraphs": paras, "story_starts": starts or current.get("story_starts", [])}
        changes = [clean(x, 200) for x in (got.get("changes") or []) if str(x).strip()][:30]
        break
    if result is None:
        add_translation_version(tdir, i, {"kind": "failed", "started": started, "finished": time.time(),
                                          "attempts": attempts, "writer": writer,
                                          "feedback": [c["id"] for c in open_comments]})
        raise ValueError(f"Part {i + 1} could not be revised. The comments stay open; try again.")
    atomic_json(tdir / f"en-{i:03d}.json", result)
    v = add_translation_version(tdir, i, {"kind": "feedback", "started": started, "finished": time.time(),
                                          "attempts": attempts, "writer": writer, "changes": changes,
                                          "feedback": [c["id"] for c in open_comments], **result})
    with TR_LOCK:
        rows = read_json(cfile, []) or []
        ids = {c["id"] for c in open_comments}
        for c in rows:
            if c.get("id") in ids:
                c.update(resolved=True, resolved_in=v, resolved_at=time.time())
        atomic_json(cfile, rows)
    note = ""
    if plan.get("stage") not in {"translating", None}:
        note = " Stories and scripts already made from the old text are not changed."
    return f"Part {i + 1} revised to version {v} using {len(open_comments)} comment{'s' if len(open_comments) != 1 else ''}.{note}"


def word_count(text):
    return len(re.findall(r"\w+", text))


def split_stories(root, book_id):
    """Group translated paragraphs into stories at the marked breaks; split long ones into parts."""
    root = Path(root)
    plan = load_plan(root, book_id)
    tdir = translation_dir(root, book_id)
    stories, current = [], None
    for i in range(plan["translation"]["chunks"]):
        part = read_json(tdir / f"en-{i:03d}.json", {})
        starts = {s["paragraph"]: s.get("title", "") for s in part.get("story_starts", [])}
        for k, text in enumerate(part.get("paragraphs", [])):
            if current is None or k in starts:
                current = {"title": starts.get(k, "") or "", "refs": [], "words": 0}
                stories.append(current)
            ref = current["refs"]
            if ref and ref[-1][0] == i and ref[-1][2] == k - 1:
                ref[-1][2] = k
            else:
                ref.append([i, k, k])
            current["words"] += word_count(text)
    merged = []
    for s in stories:
        if merged and s["words"] < MIN_STORY_WORDS:
            merged[-1]["refs"] += s["refs"]
            merged[-1]["words"] += s["words"]
        else:
            merged.append(s)
    rows = []
    for s in merged:
        rows.extend(split_parts(root, book_id, s))
    for n, r in enumerate(rows, 1):
        r.update(n=n, episode=None, title=r["title"] or f"Story {n}")
    plan["episodes"], plan["count"], plan["stage"] = rows, len(rows), "stories_ready"
    atomic_json(plan_file(root, book_id), plan)
    return f"Found {len(rows)} stories. Review them, then write all scripts."


def ref_paragraphs(root, book_id, refs):
    tdir = translation_dir(root, book_id)
    cache, out = {}, []
    for c, a, b in refs:
        if c not in cache:
            cache[c] = read_json(tdir / f"en-{c:03d}.json", {}).get("paragraphs", [])
        out.extend(cache[c][a : b + 1])
    return out


def flat_refs(refs):
    return [(c, k) for c, a, b in refs for k in range(a, b + 1)]


def pack_refs(pairs):
    out = []
    for c, k in pairs:
        if out and out[-1][0] == c and out[-1][2] == k - 1:
            out[-1][2] = k
        else:
            out.append([c, k, k])
    return out


def split_parts(root, book_id, story):
    words = story["words"]
    parts = max(1, -(-words // PART_WORDS))
    if parts == 1:
        return [story | {"part": None}]
    pairs = flat_refs(story["refs"])
    texts = ref_paragraphs(root, book_id, story["refs"])
    goal, out, cur, acc = words / parts, [], [], 0
    for pair, text in zip(pairs, texts):
        cur.append(pair)
        acc += word_count(text)
        if acc >= goal and len(out) < parts - 1:
            out.append(cur)
            cur, acc = [], 0
    if cur:
        out.append(cur)
    return [{"title": f"{story['title'] or 'Story'} (Part {i + 1})", "refs": pack_refs(p), "part": i + 1,
             "words": sum(word_count(t) for t in ref_paragraphs(root, book_id, pack_refs(p)))} for i, p in enumerate(out)]


def edit_stories(root, data):
    """Owner adjusts the story list before scripts are written: rename, merge with next, split in two."""
    root = Path(root)
    plan = load_plan(root, data["id"])
    if plan.get("stage") != "stories_ready":
        raise ValueError("Stories can only be changed before scripts are written")
    rows = plan["episodes"]
    i = int(data.get("n", 0)) - 1
    if not 0 <= i < len(rows):
        raise ValueError("Story not found")
    op = data.get("op")
    if op == "rename":
        title = clean(data.get("title"), 120)
        if len(title) < 2:
            raise ValueError("Enter a title")
        rows[i]["title"] = title
    elif op == "merge":
        if i + 1 >= len(rows):
            raise ValueError("The last story has nothing after it to merge")
        rows[i]["refs"] = pack_refs(flat_refs(rows[i]["refs"]) + flat_refs(rows[i + 1]["refs"]))
        rows[i]["words"] += rows[i + 1]["words"]
        del rows[i + 1]
    elif op == "split":
        pairs = flat_refs(rows[i]["refs"])
        if len(pairs) < 2:
            raise ValueError("This story is a single paragraph")
        texts = ref_paragraphs(root, data["id"], rows[i]["refs"])
        half, acc, cut = rows[i]["words"] / 2, 0, 1
        for k, t in enumerate(texts):
            acc += word_count(t)
            if acc >= half:
                cut = max(1, min(len(pairs) - 1, k + 1))
                break
        a, b = pack_refs(pairs[:cut]), pack_refs(pairs[cut:])
        base = rows[i]["title"]
        rows[i:i + 1] = [{"title": base + " (Part 1)", "refs": a, "words": sum(word_count(t) for t in texts[:cut])},
                         {"title": base + " (Part 2)", "refs": b, "words": sum(word_count(t) for t in texts[cut:])}]
    else:
        raise ValueError("Unknown story change")
    for n, r in enumerate(rows, 1):
        r.update(n=n, episode=None)
    plan["count"] = len(rows)
    atomic_json(plan_file(root, data["id"]), plan)
    return "Stories updated."


def story_preview(root, plan):
    """Short preview for the stories table (first words of each story)."""
    out = []
    for r in plan.get("episodes", []):
        paras = ref_paragraphs(root, plan["book"], r["refs"][:1])
        out.append(" ".join(paras[:1])[:220])
    return out


def after_build(root, ep_id, actor_id):
    """Advance an automatic series after one of its videos finished building."""
    plan, idx = episode_plan(root, ep_id)
    if not plan or not plan.get("auto"):
        return
    ep = safe_child(Path(root) / "production", ep_id)
    status = (read_json(ep / "state.json", {}) or {}).get("status")
    if plan.get("stage") == "pilot_video" and plan.get("pilot") == ep_id and status in {"enqueued", "audit_hold"}:
        plan["stage"] = "pilot_review"
        atomic_json(plan_file(root, plan["book"]), plan)
    elif plan.get("stage") == "producing":
        queue_next_video(root, plan["book"], actor_id)


def queue_episode_build(root, ep_id, actor_id):
    from .studio_auth import Auth
    from .studio_control import submit

    ep = safe_child(Path(root) / "production", ep_id)
    atomic_json(ep / "state.json", {"status": "queued", "requested": time.time()})
    submit(root, "build_run", {"id": ep_id}, actor=Auth(root).user_by_id(actor_id), internal=True)


def queue_next_video(root, book_id, actor_id):
    plan = load_plan(root, book_id)
    for r in plan["episodes"]:
        ep_id = r.get("episode")
        if not ep_id or ep_id == plan.get("pilot"):
            continue
        ep = safe_child(Path(root) / "production", ep_id)
        if not (ep / "episode.mp4").exists() and is_draft(root, ep_id):
            queue_episode_build(root, ep_id, actor_id)
            return ep_id
    plan["stage"] = "complete"
    atomic_json(plan_file(root, book_id), plan)
    return None


def stop_fixing(root, data):
    ep = safe_child(Path(root) / "production", data["id"])
    (ep / "stop_fixing").write_text(str(time.time()))
    return "This video will stop after the current audit round and wait for you in Studio."
