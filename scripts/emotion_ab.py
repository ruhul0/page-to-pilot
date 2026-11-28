"""A/B test: Chatterbox Nano (current) vs original Chatterbox with exaggeration.

Generates the same emotional lines with both engines, concatenates each set into
one comparison file, and prints CPU timing so we know production cost.
Run on the VPS: .voice-venv/bin/python scripts/emotion_ab.py --root ~/page-to-pilot
"""
import argparse
import os
import time
from pathlib import Path

import torch
import torchaudio

torch.set_num_threads(int(os.environ.get("TORCH_NUM_THREADS", "4")))

LINES = [
    # (role, emotion, nano_text_with_tags, plain_text, exaggeration, cfg_weight)
    ("jack", "fear", "[fear] Eli... Eli, something is scratching at the door. [gasp] It knows we're in here.",
     "Eli... Eli, something is scratching at the door! It knows we're in here.", 1.0, 0.3),
    ("thomas", "anger", "[angry] Get off my land! You hear me? Get off my land before I fetch the shotgun!",
     "Get off my land! You hear me? Get off my land before I fetch the shotgun!", 1.1, 0.3),
    ("ben", "happiness", "[happy] Well, I'll be! Eli Mercer, you old fox, you actually came back!",
     "Well, I'll be! Eli Mercer, you old fox, you actually came back!", 0.9, 0.4),
    ("youngman", "excitement", "[surprised] It worked! It actually worked! Did you see that, Ben? Did you see it?",
     "It worked! It actually worked! Did you see that, Ben? Did you see it?", 1.0, 0.35),
    ("ben", "curiosity", "Hold on now... what was buried under that oak? [whispering] Tell us, Eli.",
     "Hold on now... what was buried under that oak? Tell us, Eli. What was it?", 0.65, 0.5),
    ("eli", "laugh", "[laugh] Ghosts? [chuckle] Ben, you've been reading too many dime novels.",
     "Ha! Ghosts? Ha ha. Ben, you've been reading too many dime novels.", 0.85, 0.4),
    ("clara", "cry", "[crying] He's gone. [sniff] My boy is gone, and nobody would listen to me.",
     "He's gone. My boy is gone, and nobody would listen to me.", 1.0, 0.3),
    ("crowe", "smirk", "[sarcastic] Oh, a brave man. How very brave. Let's see how brave you are at midnight.",
     "Oh, a brave man. How very brave. Let's see how brave you are at midnight.", 0.7, 0.4),
]


def gap(sr, s=0.7):
    return torch.zeros(1, int(sr * s))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, required=True)
    ap.add_argument("--only", choices=["nano", "full", "both"], default="both")
    args = ap.parse_args()
    root = args.root.expanduser().resolve()
    refs = root / "production" / "voice_refs"
    out = root / "state" / "emotion_ab"
    out.mkdir(parents=True, exist_ok=True)

    if args.only in ("nano", "both"):
        from chatterbox.tts_turbo import ChatterboxTurboTTS
        m = ChatterboxTurboTTS.from_local(root / "models" / "chatterbox-nano", device="cpu", nano=True)
        pieces, t_all, audio_s = [], time.time(), 0.0
        for i, (role, emo, tagged, _plain, _ex, _cfg) in enumerate(LINES):
            m.prepare_conditionals(str(refs / f"{role}.mp3"), norm_loudness=True)
            torch.manual_seed(100 + i)
            w = m.generate(tagged, temperature=0.8, top_p=0.92, repetition_penalty=1.22)
            torchaudio.save(str(out / f"A_nano_{i}_{emo}.wav"), w, m.sr)
            audio_s += w.shape[-1] / m.sr
            pieces += [w, gap(m.sr)]
            print(f"A nano {emo}: {w.shape[-1]/m.sr:.1f}s", flush=True)
        torchaudio.save(str(out / "A_nano_all.wav"), torch.cat(pieces, -1), m.sr)
        print(f"A nano total: {audio_s:.1f}s audio in {time.time()-t_all:.0f}s CPU", flush=True)
        del m

    if args.only in ("full", "both"):
        from chatterbox.tts import ChatterboxTTS
        m = ChatterboxTTS.from_pretrained(device="cpu")
        pieces, t_all, audio_s = [], time.time(), 0.0
        for i, (role, emo, _tagged, plain, ex, cfg) in enumerate(LINES):
            torch.manual_seed(100 + i)
            w = m.generate(plain, audio_prompt_path=str(refs / f"{role}.mp3"),
                           exaggeration=ex, cfg_weight=cfg, temperature=0.8)
            torchaudio.save(str(out / f"B_full_{i}_{emo}.wav"), w, m.sr)
            audio_s += w.shape[-1] / m.sr
            pieces += [w, gap(m.sr)]
            print(f"B full {emo}: {w.shape[-1]/m.sr:.1f}s", flush=True)
        torchaudio.save(str(out / "B_full_all.wav"), torch.cat(pieces, -1), m.sr)
        print(f"B full total: {audio_s:.1f}s audio in {time.time()-t_all:.0f}s CPU", flush=True)


if __name__ == "__main__":
    main()
