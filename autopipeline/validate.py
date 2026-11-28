"""Validate an episode's story.json against production/DIRECTION.md.

Usage: python -m autopipeline.validate production/story-03 [production/story-04 ...]
Exit code 1 if any episode has errors. Warnings do not fail.
"""
import json
import re
import sys
from pathlib import Path

EMOTIONS = {
    "neutral", "warm", "happy", "excited", "curious", "amused", "smirk",
    "fearful", "terrified", "angry", "sad", "crying", "surprised", "grave",
}
TAGS = {
    "[laugh]", "[chuckle]", "[gasp]", "[whispering]", "[sarcastic]", "[fear]",
    "[angry]", "[groan]", "[sigh]", "[sniff]", "[crying]", "[surprised]", "[dramatic]",
}
POSES = {
    "idle", "talk", "seated", "walk", "run", "point", "warn", "recoil", "cower",
    "crouch", "arms-crossed", "hands-on-hips", "lean-in", "laugh", "sob", "shrug", "vanish",
}
POSITIONS = {"far-left", "left", "center", "right", "far-right"}
SHOTS = {"wide", "two", "single", "closeup"}
TRANSITIONS = {"cut", "fade", "flash"}
MOODS = {"warm", "dusk", "night", "storm", "eerie", "dawn"}
BASE_SCENES = {"parlor", "oak", "farm", "cemetery", "bedroom", "road", "opening", "title"}
NARRATOR = "eli"


def validate(ep_dir: Path) -> tuple[list[str], list[str]]:
    errors, warnings = [], []
    story = json.loads((ep_dir / "story.json").read_text())
    segs = story.get("segments", [])
    scenes = BASE_SCENES | {p.stem for p in (ep_dir / "art").glob("*.png")}
    if not segs:
        return ["no segments"], warnings

    dialogue = 0
    closeups = 0
    for i, s in enumerate(segs):
        where = f"seg {i}"
        text = s.get("text", "").strip()
        directed = s.get("directed", text)
        words = len(re.findall(r"\w+", text))
        emo = s.get("emotion", "neutral")
        if emo not in EMOTIONS:
            errors.append(f"{where}: emotion '{emo}' not in {sorted(EMOTIONS)}")
        inten = s.get("intensity")
        if inten is None:
            warnings.append(f"{where}: missing intensity (default 0.5)")
        elif not 0.0 <= float(inten) <= 1.0:
            errors.append(f"{where}: intensity {inten} outside 0..1")
        tags = re.findall(r"\[[^\]]+\]", directed)
        bad = [t for t in tags if t not in TAGS]
        if bad:
            errors.append(f"{where}: invalid tags {bad}")
        if len(tags) > 2:
            errors.append(f"{where}: {len(tags)} tags (max 2)")
        if re.sub(r"\s+", " ", re.sub(r"\[[^\]]+\]", "", directed)).strip() != re.sub(r"\s+", " ", text):
            warnings.append(f"{where}: directed text differs from text (subtitles use text)")
        if words > 28:
            errors.append(f"{where}: {words} words (max 28) — split it")
        elif words < 3 and not tags:
            warnings.append(f"{where}: very short line ({words} words)")
        if s.get("role", NARRATOR) != NARRATOR:
            dialogue += 1
        if s.get("scene", "parlor") not in scenes:
            errors.append(f"{where}: scene '{s.get('scene')}' has no art")
        if s.get("mood", "warm") not in MOODS:
            errors.append(f"{where}: mood '{s.get('mood')}' invalid")
        st = s.get("stage")
        if st:
            if st.get("shot", "two") not in SHOTS:
                errors.append(f"{where}: shot '{st.get('shot')}' invalid")
            if st.get("shot") == "closeup":
                closeups += 1
            if st.get("transition", "cut") not in TRANSITIONS:
                errors.append(f"{where}: transition '{st.get('transition')}' invalid")
            actors = st.get("actors", [])
            if len(actors) > 3:
                errors.append(f"{where}: {len(actors)} actors (max 3)")
            for a in actors:
                if a.get("pose", "idle") not in POSES:
                    errors.append(f"{where}: pose '{a.get('pose')}' invalid")
                if a.get("pos", "center") not in POSITIONS:
                    errors.append(f"{where}: pos '{a.get('pos')}' invalid")
                if a.get("emotion") and a["emotion"] not in EMOTIONS:
                    errors.append(f"{where}: actor emotion '{a['emotion']}' invalid")
                if a.get("pose") == "seated" and s.get("scene", "parlor") != "parlor":
                    errors.append(f"{where}: seated outside parlor (no chairs there) - use crouch or idle")
            if actors and s.get("role") not in {a.get("role") for a in actors} and s.get("role") != NARRATOR:
                errors.append(f"{where}: speaker '{s.get('role')}' not on stage")

    share = dialogue / len(segs)
    if share < 0.40:
        warnings.append(f"dialogue share {share:.0%} (target >= 40%)")
    if closeups == 0:
        warnings.append("no closeup shots (target 1-3)")
    return errors, warnings


def main(argv: list[str]) -> int:
    failed = False
    for arg in argv or sorted(str(p) for p in Path("production").glob("*/story.json")):
        ep = Path(arg)
        ep = ep.parent if ep.name == "story.json" else ep
        errors, warnings = validate(ep)
        status = "FAIL" if errors else "ok"
        print(f"{ep.name}: {status} ({len(errors)} errors, {len(warnings)} warnings)")
        for e in errors:
            print(f"  ERROR {e}")
        for w in warnings:
            print(f"  warn  {w}")
        failed |= bool(errors)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
