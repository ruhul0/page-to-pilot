"""Stable review sections for an episode's script, voice, and video."""

import json
from pathlib import Path


def ranges(segments: list[dict], size: int = 8) -> list[dict]:
    return [
        {"part": n + 1, "first_seg": start, "last_seg": min(len(segments) - 1, start + size - 1)}
        for n, start in enumerate(range(0, len(segments), size))
    ]


def normalized_scores(raw, parts: list[dict]) -> list[dict]:
    if not isinstance(raw, list):
        return []
    scores = {}
    for row in raw:
        if not isinstance(row, dict):
            continue
        try:
            part, score = int(row["part"]), float(row["score"])
        except (KeyError, ValueError, TypeError):
            continue
        if 0 <= score <= 10 and part not in scores:
            scores[part] = {"part": part, "score": round(score, 1),
                            "note": str(row.get("note", ""))[:400]}
    return [scores[p["part"]] for p in parts if p["part"] in scores]


def passing(scores: list[dict], parts: list[dict], threshold: float) -> bool:
    return len(scores) == len(parts) and all(float(row["score"]) >= threshold for row in scores)


def audio_technical_scores(ep: Path, size: int = 8) -> list[dict]:
    timeline = json.loads((ep / "timeline.json").read_text())
    segments = timeline["segments"]
    issues = json.loads((ep / "audio_check.json").read_text()) if (ep / "audio_check.json").exists() else []
    rows = []
    for part in ranges(segments, size):
        subset = segments[part["first_seg"]:part["last_seg"] + 1]
        matches = [float(s["asr_match"]) for s in subset if s.get("asr_match") is not None]
        low = min(matches, default=1.0)
        own_issues = [i for i in issues if part["first_seg"] <= int(i.get("seg", -1)) <= part["last_seg"]]
        score = max(0.0, min(10.0, 10 * low - 1.0 * len(own_issues)))
        rows.append({**part, "score": round(score, 1), "kind": "technical_audio",
                     "lowest_speech_match": round(low, 2), "issues": own_issues})
    (ep / "audio_parts.json").write_text(json.dumps(rows, indent=2))
    return rows
