"""Episode voice acting (v2).

Engines (production/producer.json -> "voice_engine"):
  hybrid (default): lines with nonverbal tags ([laugh] [chuckle] [crying] [sniff] [gasp] [sigh] ...)
                    -> Chatterbox Nano (renders those sounds); other lines -> full Chatterbox with
                    emotion exaggeration from autopipeline.emotion.
  nano            : every line through Nano with tags.
  chatterbox      : every line through full Chatterbox (tags stripped, emotion via exaggeration).

Each take is transcribed (faster-whisper) and compared to the script; garbled or truncated takes
are regenerated with new seeds (up to MAX_TAKES). The best take is kept. No flat edge-tts fallback
for performance lines.
"""
import argparse
import json
import math
import os
import re
import subprocess
import time
from pathlib import Path

import numpy as np
import torch
import torchaudio

torch.set_num_threads(int(os.environ.get("TORCH_NUM_THREADS", "4")))

from autopipeline import emotion as emo  # noqa: E402

NONVERBAL = {"[laugh]", "[chuckle]", "[crying]", "[sniff]", "[gasp]", "[sigh]", "[groan]", "[cough]", "[clear throat]"}
MAX_TAKES = 3

# Reference voice seeds (edge-tts reads these once; Chatterbox clones the timbre)
VOICE_PROFILES = {
    "eli": ("en-US-AndrewMultilingualNeural", "-4%", "-2Hz",
            "I remember that night in the Ozarks as clearly as if the lamp were still burning beside my bed. Listen carefully, and do not interrupt."),
    "jack": ("en-US-BrianMultilingualNeural", "+0%", "+0Hz",
             "Rain tapped against the parlor window while we waited for Eli Mercer to finish pouring the tea and begin his story."),
    "ben": ("en-US-EricNeural", "+4%", "+2Hz",
            "Come on now, Eli, we have known you for years, and surely you can spare us one decent afternoon story."),
    "thomas": ("en-US-ChristopherNeural", "-6%", "-4Hz",
               "This farmhouse has stood through forty winters, and no stranger is going to threaten my family under my own roof."),
    "stranger": ("en-US-RogerNeural", "-10%", "-6Hz",
                 "Keep your heart steady and remember every word I teach you tonight, because trouble has already found your trail."),
    "crowe": ("en-US-SteffanNeural", "-8%", "-5Hz",
              "People think the dark is empty, boy, until they insult the wrong man and hear something knocking at their door."),
    "deputy": ("en-US-GuyNeural", "-3%", "-3Hz",
               "I have been riding these county roads for twenty years, son, and I have never seen anything left like that."),
    "clara": ("en-US-JennyNeural", "-4%", "-1Hz",
              "Please listen to me before sunset, because once the wind turns through the hollow, nobody should walk that road alone."),
    "elder": ("en-US-RogerNeural", "-14%", "-8Hz",
              "I have lived eighty winters in these hills, boy, and I know when a house remembers what happened inside its walls."),
    "youngman": ("en-US-AndrewMultilingualNeural", "+4%", "+3Hz",
                 "I swear I heard footsteps outside the porch right after midnight, and when I opened the door the yard was empty."),
}


def trim_silence(wav: torch.Tensor, sr: int, thresh_db: float = -42.0, pad_ms: int = 60) -> torch.Tensor:
    arr = wav.squeeze(0).cpu().numpy()
    if arr.size == 0:
        return wav
    thresh = 10.0 ** (thresh_db / 20.0)
    win = max(1, int(sr * 0.015))
    n = len(arr) // win
    if n < 2:
        return wav
    rms = np.sqrt(np.mean(arr[: n * win].reshape(n, win) ** 2, axis=1))
    active = np.where(rms > thresh)[0]
    if active.size == 0:
        return wav
    pad = int(sr * pad_ms / 1000)
    return torch.from_numpy(arr[max(0, active[0] * win - pad): min(len(arr), (active[-1] + 1) * win + pad)]).unsqueeze(0)


def rms_envelope(wav_np: np.ndarray, sr: int, fps: int = 24) -> list[float]:
    hop = max(1, sr // fps)
    n = max(1, math.ceil(len(wav_np) / hop))
    return [round(min(1.0, float(np.sqrt(np.mean(wav_np[i * hop:(i + 1) * hop] ** 2))) * 5.0), 3) if wav_np[i * hop:(i + 1) * hop].size else 0.0
            for i in range(n)]


def ensure_voice_refs(root: Path, roles: set[str]) -> Path:
    refs_dir = root / "production" / "voice_refs"
    refs_dir.mkdir(parents=True, exist_ok=True)
    missing = [r for r in sorted(roles) if not (refs_dir / f"{r}.mp3").exists()]
    if missing:
        py = str(root / ".venv" / "bin" / "python")
        payload = {r: VOICE_PROFILES.get(r, VOICE_PROFILES["eli"]) for r in missing}
        script = (
            "import asyncio, json, sys, edge_tts\nfrom pathlib import Path\n"
            "d = Path(sys.argv[1]); items = json.loads(sys.argv[2])\n"
            "async def run():\n"
            "    for role, (voice, rate, pitch, sample) in items.items():\n"
            "        kw = {'rate': rate}\n"
            "        if pitch and 'Multilingual' not in voice: kw['pitch'] = pitch\n"
            "        await edge_tts.Communicate(sample, voice, **kw).save(str(d / f'{role}.mp3'))\n"
            "asyncio.run(run())\n"
        )
        subprocess.run([py, "-c", script, str(refs_dir), json.dumps(payload)], check=True)
    return refs_dir


class Engines:
    def __init__(self, root: Path, refs_dir: Path):
        self.root, self.refs_dir = root, refs_dir
        self._nano = self._full = None
        self._nano_conds, self._full_conds = {}, {}

    def nano(self, role: str):
        if self._nano is None:
            from chatterbox.tts_turbo import ChatterboxTurboTTS
            self._nano = ChatterboxTurboTTS.from_local(self.root / "models" / "chatterbox-nano", device="cpu", nano=True)
        if role not in self._nano_conds:
            self._nano.prepare_conditionals(str(self.refs_dir / f"{role}.mp3"), norm_loudness=True)
            self._nano_conds[role] = self._nano.conds
        self._nano.conds = self._nano_conds[role]
        return self._nano

    def full(self, role: str, exaggeration: float):
        if self._full is None:
            from chatterbox.tts import ChatterboxTTS
            self._full = ChatterboxTTS.from_pretrained(device="cpu")
        if role not in self._full_conds:
            self._full.prepare_conditionals(str(self.refs_dir / f"{role}.mp3"), exaggeration=exaggeration)
            self._full_conds[role] = self._full.conds
        self._full.conds = self._full_conds[role]
        return self._full


def pick_engine(mode: str, directed: str) -> str:
    if mode in ("nano", "chatterbox", "audio8"):
        return mode
    tags = set(re.findall(r"\[[^\]]+\]", directed))
    return "nano" if tags & NONVERBAL else "chatterbox"


def synth(eng: Engines, engine: str, role: str, seg: dict, ctl: dict, seed: int) -> tuple[torch.Tensor, int]:
    if engine == "audio8":
        from .audio8_engine import load_mono_24k
        return load_mono_24k(eng.prerender[eng.idx])
    text = seg["text"].strip()
    directed = seg.get("directed", text).strip()
    torch.manual_seed(seed)
    if engine == "nano":
        m = eng.nano(role)
        wav = m.generate(directed, temperature=ctl["temperature"], top_p=0.92, repetition_penalty=1.22, norm_loudness=True)
        return wav, m.sr
    m = eng.full(role, ctl["exaggeration"])
    plain = re.sub(r"\s+", " ", re.sub(r"\[[^\]]+\]", "", directed)).strip()
    wav = m.generate(plain, exaggeration=ctl["exaggeration"], cfg_weight=ctl["cfg_weight"], temperature=ctl["temperature"])
    return wav, m.sr


def build_episode_voices(root: Path, ep_dir: Path, mode: str = "hybrid") -> Path:
    from autopipeline.align import map_to_script, transcribe_words

    story = json.loads((ep_dir / "story.json").read_text())
    segments = story["segments"]
    clips_dir = ep_dir / "voice_clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    refs_dir = ensure_voice_refs(root, {s.get("role", "eli") for s in segments})
    eng = Engines(root, refs_dir)
    eng.prerender, eng.idx = {}, 0
    if mode == "audio8":
        from .audio8_engine import ensure_voices, render_segments
        work = ep_dir / "audio8_work"
        ensure_voices(refs_dir, {s.get("role", "eli") for s in segments}, VOICE_PROFILES, work)
        eng.prerender = render_segments(segments, clips_dir / "audio8", work)
    out_sr = 24000

    t_start = time.time()
    timeline, cur_t = [], 0.0
    for idx, seg in enumerate(segments):
        role = seg.get("role", "eli")
        eng.idx = idx
        ctl = emo.controls(seg.get("emotion"), seg.get("intensity"))
        text = seg["text"].strip()
        words = max(1, len(re.findall(r"\w+", text)))
        engine = pick_engine(mode, seg.get("directed", text))
        key = {"text": text, "directed": seg.get("directed", text), "emotion": ctl["emotion"],
               "intensity": ctl["intensity"], "engine": engine, "role": role}
        # clips are named by content, so inserting/reordering lines never forces re-voicing
        import hashlib as _h
        digest = _h.sha1(json.dumps(key, sort_keys=True).encode()).hexdigest()[:10]
        clip_path = clips_dir / f"{role}_{digest}.wav"
        cache_key = dict(key)
        meta_path = clip_path.with_suffix(".json")

        cached = None
        if clip_path.exists() and meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text())
                if meta.get("key") == cache_key:
                    cached = meta
            except Exception:
                pass

        if cached:
            wav, sr = torchaudio.load(str(clip_path))
            match = cached.get("match", 1.0)
            print(f"[{idx:02d}] CACHED {role} {ctl['emotion']} ({engine}) match {match:.0%}", flush=True)
        else:
            best = None
            for take in range(MAX_TAKES):
                t0 = time.time()
                w, sr = synth(eng, engine, role, seg, ctl, seed=4000 + idx * 37 + take * 101)
                w = trim_silence(w, sr)
                if sr != out_sr:
                    w = torchaudio.functional.resample(w, sr, out_sr)
                dur = w.shape[-1] / out_sr
                tmp = clip_path.with_name(clip_path.stem + ".take.wav")
                torchaudio.save(str(tmp), w, out_sr)
                heard = transcribe_words(root, tmp)
                tmp.unlink(missing_ok=True)
                _, match = map_to_script(text.split(), heard, dur)
                too_long = dur > max(5.0, words * 0.75)
                too_short = dur < words * 0.18
                score = match - (0.4 if too_long or too_short else 0)
                print(f"[{idx:02d}] {role} {ctl['emotion']}@{ctl['intensity']:.1f} ({engine}) take {take + 1}: "
                      f"{dur:.1f}s, match {match:.0%}, {time.time() - t0:.0f}s", flush=True)
                if best is None or score > best[0]:
                    best = (score, w, match)
                if match >= 0.85 and not (too_long or too_short):
                    break
                if engine == "nano" and take == 1 and mode == "hybrid":
                    engine = "chatterbox"  # tags confused Nano twice; let full model act it
                    key["engine"] = engine
            _, wav, match = best
            sr = out_sr
            torchaudio.save(str(clip_path), wav, sr)
            meta_path.write_text(json.dumps({"key": cache_key, "match": match, "engine_used": key["engine"]}))
            if match < 0.7:
                print(f"[{idx:02d}] WARNING best take match only {match:.0%}", flush=True)

        if sr != out_sr:
            wav = torchaudio.functional.resample(wav, sr, out_sr)
        dur = wav.shape[-1] / out_sr
        # emotion-aware pacing: panic runs together, grief and dread linger
        default_pause = {"terrified": 0.18, "fearful": 0.26, "angry": 0.24, "excited": 0.22,
                         "sad": 0.6, "crying": 0.55, "grave": 0.55}.get(ctl["emotion"], 0.36)
        if idx == 0:
            default_pause = 0.7
        elif idx == len(segments) - 1:
            default_pause = 1.2
        pause = float(seg.get("pause", default_pause))
        timeline.append({
            **seg, "index": idx, "role": role, "emotion": ctl["emotion"], "intensity": ctl["intensity"],
            "text": text, "clip": str(clip_path.relative_to(ep_dir)),
            "start": round(cur_t, 3), "end": round(cur_t + dur, 3), "duration": round(dur, 3),
            "pause_after": pause, "rms_24fps": rms_envelope(wav.squeeze(0).numpy(), out_sr, 24),
            "fx": emo.post_fx(ctl["emotion"], ctl["intensity"], "[whispering]" in seg.get("directed", "")),
        })
        cur_t += dur + pause

    out = {
        "title": story["title"], "setting": story.get("setting", "Missouri Ozarks, 1932"),
        "hook": story.get("hook", {}), "sample_rate": out_sr, "total_duration": round(cur_t, 3), "segments": timeline,
    }
    tl_path = ep_dir / "timeline.json"
    tl_path.write_text(json.dumps(out, indent=2))
    print(f"[{ep_dir.name}] Voices complete: {cur_t:.1f}s in {time.time() - t_start:.0f}s", flush=True)
    return tl_path


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--root", type=Path, default=Path.cwd())
    p.add_argument("--episode-dir", type=Path, required=True)
    p.add_argument("--engine", default=os.environ.get("VOICE_ENGINE", "nano"), choices=["hybrid", "nano", "chatterbox", "audio8"])
    a = p.parse_args()
    build_episode_voices(a.root.resolve(), a.episode_dir.resolve(), a.engine)


if __name__ == "__main__":
    main()
