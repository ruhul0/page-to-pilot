"""Audio8 0.1B voice engine (opt-in, voice_engine="audio8"). Runs in its own venv; producer stays Chatterbox/Nano.

Limits: no emotion tags; emotion/intensity are ignored, bracket tags are stripped. CPU ~4x real time.
Model license: Audio8 Community License v1.0 (non-commercial or revenue < US$2M).
"""
import json
import os
import subprocess
from pathlib import Path

import torch
import torchaudio

HOME = Path(os.environ.get("AUDIO8_HOME", "/home/ruhul/audio8-test"))
PY = Path(os.environ.get("AUDIO8_PY", str(HOME / "venv/bin/python")))
REPO = HOME / "repo/onnx_runtime_0_1b_int8"
MODEL = HOME / "model"
VOICES = MODEL / "voices"
DRIVER = Path(__file__).with_name("audio8_driver.py")
ENV = {**os.environ, "AUDIO8_REPO": str(REPO), "AUDIO8_MODEL": str(MODEL), "AUDIO8_VOICES": str(VOICES)}


def _run(mode: str, jobs: list[dict], work: Path) -> None:
    work.mkdir(parents=True, exist_ok=True)
    jobs_path = work / f"{mode}_jobs.json"
    jobs_path.write_text(json.dumps(jobs, ensure_ascii=False))
    subprocess.run([str(PY), str(DRIVER), mode, str(jobs_path)], check=True, env=ENV, timeout=60 * 60 * 3)


def ensure_voices(refs_dir: Path, roles: set[str], profiles: dict, work: Path) -> None:
    """Register one Audio8 voice per role from the existing edge-tts reference clip and its known sample text."""
    jobs = [{"role": r, "ref_audio": str(refs_dir / f"{r}.mp3"), "ref_text": profiles[r][3]}
            for r in sorted(roles) if not (VOICES / r).exists()]
    if jobs:
        _run("register", jobs, work)


def render_segments(segments: list[dict], out_dir: Path, work: Path, seed_base: int = 4242) -> dict[int, Path]:
    """Render every segment once. Returns {segment index: wav path}."""
    jobs, paths = [], {}
    for idx, seg in enumerate(segments):
        text = seg["text"].strip()
        out = out_dir / f"seg_{idx:03d}.wav"
        paths[idx] = out
        if out.exists():
            continue
        jobs.append({"role": seg.get("role", "eli"), "text": seg.get("directed", text), "seed": seed_base + idx * 37,
                     "out": str(out)})
    if jobs:
        _run("render", jobs, work)
    return paths


def load_mono_24k(path: Path, out_sr: int = 24000) -> tuple[torch.Tensor, int]:
    wav, sr = torchaudio.load(str(path))
    wav = wav.mean(dim=0, keepdim=True)
    if sr != out_sr:
        wav = torchaudio.functional.resample(wav, sr, out_sr)
    return wav, out_sr
