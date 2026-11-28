"""Word-level timing for subtitles + voice QA.

Reads <episode>/timeline.json (written by voices.py), transcribes each clip with
faster-whisper (CPU, int8), maps recognized word times onto the *script* words
(so subtitle spelling always matches the script), and writes them back as
segment["words"] = [{"w": "Lord", "start": 12.31, "end": 12.55}, ...] in episode
time. Also records segment["asr_match"] (0..1): how much of the script the
recognizer heard. Low values mean a garbled take; voices.py can regenerate it.

Run: .voice-venv/bin/python -m autopipeline.align --root . --episode-dir production/x
"""
import argparse
import difflib
import json
import re
from pathlib import Path

import torchaudio

_MODEL = None


def model(root: Path):
    global _MODEL
    if _MODEL is None:
        from faster_whisper import WhisperModel
        _MODEL = WhisperModel("base.en", device="cpu", compute_type="int8", cpu_threads=2,
                              download_root=str(root / "models" / "whisper"))
    return _MODEL


def norm(w: str) -> str:
    return re.sub(r"[^a-z0-9']", "", w.lower())


def transcribe_words(root: Path, wav_path: Path) -> list[tuple[str, float, float]]:
    wav, sr = torchaudio.load(str(wav_path))
    audio = torchaudio.functional.resample(wav.mean(0), sr, 16000).numpy()
    segs, _ = model(root).transcribe(audio, word_timestamps=True, beam_size=1, vad_filter=False,
                                     condition_on_previous_text=False)
    out = []
    for s in segs:
        for w in s.words or []:
            out.append((w.word.strip(), float(w.start), float(w.end)))
    return out


def map_to_script(script_words: list[str], heard: list[tuple[str, float, float]], dur: float):
    """Give every script word a (start, end) using recognized words where they match,
    interpolating across gaps. Returns (timed_words, match_ratio)."""
    a = [norm(w) for w in script_words]
    b = [norm(h[0]) for h in heard]
    times: list[tuple[float, float] | None] = [None] * len(script_words)
    sm = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    matched = 0
    for blk in sm.get_matching_blocks():
        for k in range(blk.size):
            times[blk.a + k] = (heard[blk.b + k][1], heard[blk.b + k][2])
            matched += 1
    # interpolate unmatched runs between known anchors, proportional to word length
    i = 0
    n = len(script_words)
    while i < n:
        if times[i] is not None:
            i += 1
            continue
        j = i
        while j < n and times[j] is None:
            j += 1
        left = times[i - 1][1] if i > 0 else 0.0
        right = times[j][0] if j < n else dur
        span = max(0.05, right - left)
        weights = [max(2, len(script_words[k])) for k in range(i, j)]
        tot = sum(weights)
        cur = left
        for k, wgt in zip(range(i, j), weights):
            d = span * wgt / tot
            times[k] = (cur, cur + d)
            cur += d
        i = j
    ratio = matched / max(1, n)
    return [(script_words[k], times[k][0], times[k][1]) for k in range(n)], ratio


def align_episode(root: Path, ep_dir: Path) -> None:
    tl_path = ep_dir / "timeline.json"
    tl = json.loads(tl_path.read_text())
    for seg in tl["segments"]:
        script_words = seg["text"].split()
        heard = transcribe_words(root, ep_dir / seg["clip"])
        timed, ratio = map_to_script(script_words, heard, seg["duration"])
        seg["words"] = [{"w": w, "start": round(seg["start"] + s, 3), "end": round(seg["start"] + e, 3)}
                        for w, s, e in timed]
        seg["asr_match"] = round(ratio, 2)
        flag = "  <-- check take" if ratio < 0.7 else ""
        print(f"[align] seg {seg['index']:02d} match {ratio:.0%}{flag}", flush=True)
    tl_path.write_text(json.dumps(tl, indent=2))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=Path.cwd())
    ap.add_argument("--episode-dir", type=Path, required=True)
    a = ap.parse_args()
    align_episode(a.root.resolve(), a.episode_dir.resolve())


if __name__ == "__main__":
    main()
