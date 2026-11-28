"""Audio join check (from rocketmandrey/stickman-director's check_audio idea).

Every line must start and end cleanly and leave a real gap before the next line:
- clipped tail: the last 40 ms is still loud (word cut off by trimming/generation)
- clipped onset: the first 15 ms is already loud (first sound cut)
- no gap: next line starts < 0.15 s after this one ends
Writes <episode>/audio_check.json; returns the list of issues.
"""
import argparse
import json
from pathlib import Path

import numpy as np
import soundfile as sf


def check(ep_dir: Path) -> list[dict]:
    tl = json.loads((ep_dir / "timeline.json").read_text())
    segs = tl["segments"]
    issues = []
    for i, s in enumerate(segs):
        if s.get("asr_match") is not None and float(s["asr_match"]) < 0.5:
            issues.append({"seg": s["index"], "kind": "low_asr", "detail": f"speech match {float(s['asr_match']):.0%}"})
        try:
            wav, sr = sf.read(str(ep_dir / s["clip"]), always_2d=True)
        except Exception as exc:
            issues.append({"seg": s["index"], "kind": "unreadable", "detail": str(exc)[:120]})
            continue
        x = wav.mean(axis=1)
        if x.size < sr * 0.2:
            issues.append({"seg": s["index"], "kind": "too_short", "detail": f"{x.size / sr:.2f}s"})
            continue
        peak = float(np.max(np.abs(x))) or 1e-9
        rms = lambda a: float(np.sqrt(np.mean(a ** 2))) if a.size else 0.0
        tail = 20 * np.log10(max(rms(x[-int(sr * 0.04):]), 1e-9) / peak)
        head = 20 * np.log10(max(rms(x[:int(sr * 0.015)]), 1e-9) / peak)
        if tail > -22:
            issues.append({"seg": s["index"], "kind": "clipped_tail", "detail": f"last 40ms at {tail:.0f} dB"})
        if head > -20:
            issues.append({"seg": s["index"], "kind": "clipped_onset", "detail": f"first 15ms at {head:.0f} dB"})
        if i + 1 < len(segs):
            gap = segs[i + 1]["start"] - s["end"]
            if gap < 0.15:
                issues.append({"seg": s["index"], "kind": "no_gap", "detail": f"{gap:.2f}s before next line"})
    (ep_dir / "audio_check.json").write_text(json.dumps(issues, indent=1))
    print(f"[audio-check] {len(issues)} issue(s)" + "".join(f"\n  seg {x['seg']}: {x['kind']} ({x['detail']})" for x in issues), flush=True)
    return issues


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=Path.cwd())
    ap.add_argument("--episode-dir", type=Path, required=True)
    a = ap.parse_args()
    check(a.episode_dir.resolve())


if __name__ == "__main__":
    main()
