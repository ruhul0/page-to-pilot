"""Runs inside the isolated Audio8 0.1B venv. Never imported by the producer.

usage: python audio8_driver.py register <jobs.json>
       python audio8_driver.py render <jobs.json>
Env: AUDIO8_REPO (repo root with arktts_runtime), AUDIO8_MODEL, AUDIO8_VOICES.
"""
import json
import os
import re
import sys
from pathlib import Path

# script dir holds autopipeline/queue.py, which shadows stdlib queue; drop it before imports
sys.path[0] = os.environ["AUDIO8_REPO"]

import numpy as np  # noqa: E402
import soundfile as sf  # noqa: E402
from arktts_runtime.registration import VoiceRegistration  # noqa: E402
from arktts_runtime.runtime import ArkTtsRuntime  # noqa: E402

MODEL = Path(os.environ["AUDIO8_MODEL"])
VOICES = Path(os.environ["AUDIO8_VOICES"])
TAG = re.compile(r"\[[^\]]+\]")


def register(jobs):
    reg = VoiceRegistration(MODEL / "registration", VOICES, "audio8-tts-preview-0.1b-int8-v1")
    for job in jobs:
        if (VOICES / job["role"]).exists():
            continue
        data = Path(job["ref_audio"]).read_bytes()
        reg.register(data, Path(job["ref_audio"]).name, job["ref_text"], job["role"], overwrite=False)
        print(f"registered {job['role']}", flush=True)


def render(jobs):
    rt = ArkTtsRuntime(MODEL, VOICES, "int8", "fp16", int(os.environ.get("AUDIO8_THREADS", "4")))
    rate = int(rt.manifest["sample_rate"])
    for job in jobs:
        text = TAG.sub("", job["text"]).strip()
        text = re.sub(r"\s+", " ", text)
        audio, _ = rt.synthesize(text=text, voice=job["role"], max_new_tokens=900, temperature=0.8,
                                 top_p=0.9, top_k=50, seed=int(job["seed"]))
        out = Path(job["out"])
        out.parent.mkdir(parents=True, exist_ok=True)
        sf.write(str(out), np.asarray(audio, dtype=np.float32), rate)
        print(f"rendered {out.name}", flush=True)


if __name__ == "__main__":
    mode, jobs_path = sys.argv[1], sys.argv[2]
    jobs = json.loads(Path(jobs_path).read_text())
    {"register": register, "render": render}[mode](jobs)
