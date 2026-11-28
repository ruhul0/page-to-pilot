"""Apply reviewer notes to only the affected script segments."""

import copy
import json
import shutil
from pathlib import Path

from .adapt import call_writer, extract_json
from .validate import validate


def apply_segment_notes(root: Path, ep: Path, notes: list[dict]) -> tuple[str, dict]:
    story = json.loads((ep / "story.json").read_text())
    segments = story["segments"]
    indices = sorted({int(n["seg"]) for n in notes if n.get("seg") is not None})
    if not indices or any(i < 0 or i >= len(segments) for i in indices):
        raise ValueError("Reviewer notes need valid segment numbers")
    if any(any(word in str(n.get("fix", "")).lower() for word in ("cut seg", "remove seg", "merge seg", "insert seg")) for n in notes):
        raise ValueError("Structural edit needs the full script editor")
    context_ids = sorted({j for i in indices for j in (i - 1, i, i + 1) if 0 <= j < len(segments)})
    context = {str(i): segments[i] for i in context_ids}
    metadata = {k: v for k, v in story.items() if k != "segments"}
    source = (ep / "source.txt").read_text()[:12000] if (ep / "source.txt").exists() else ""
    direction = (root / "production/DIRECTION.md").read_text()[:10000]
    prompt = (
        "Revise only the numbered segments cited in REVIEW NOTES. Preserve every other segment exactly. "
        "Keep names, location, plot, and speaker continuity. Do not use tools. "
        "Return JSON only: {\"updates\": [{\"index\": <number>, \"segment\": <complete segment object>}]}. "
        "Return one update for each cited index.\n\n"
        "DIRECTION:\n" + direction + "\n\nSOURCE:\n" + source + "\n\nSTORY METADATA:\n"
        + json.dumps(metadata, ensure_ascii=False) + "\n\nNEIGHBORING SEGMENTS:\n"
        + json.dumps(context, ensure_ascii=False) + "\n\nREVIEW NOTES:\n"
        + json.dumps(notes, ensure_ascii=False)
    )
    writer, output = call_writer(prompt)
    data = extract_json(output)
    updates = data.get("updates")
    if not isinstance(updates, list):
        raise ValueError("Writer did not return segment updates")
    found = set()
    merged = copy.deepcopy(story)
    for row in updates:
        i = int(row["index"])
        if i not in indices or i in found or not isinstance(row.get("segment"), dict):
            raise ValueError("Writer returned an unexpected segment")
        merged["segments"][i] = row["segment"]
        found.add(i)
    if found != set(indices):
        raise ValueError("Writer skipped a reviewed segment")
    tmp = ep / ".validate-parts"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    try:
        (tmp / "story.json").write_text(json.dumps(merged, ensure_ascii=False))
        if (ep / "art").exists():
            (tmp / "art").symlink_to((ep / "art").resolve())
        errors, _ = validate(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if errors:
        raise ValueError("Segment patch failed validation: " + "; ".join(errors[:3]))
    return writer, merged
