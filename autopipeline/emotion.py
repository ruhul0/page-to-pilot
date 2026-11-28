"""Single source of truth: emotion -> voice-engine controls.

Each engine reads what it understands:
  nano      : inline [tags] already in `directed` + temperature
  chatterbox: exaggeration / cfg_weight (emotion intensity knob)
  qwen      : natural-language `instruct`
Post-FX (applied in audio_mix) adds the last bit of physicality.
"""

LEGACY = {
    "urgent": "fearful", "uneasy": "fearful", "troubled": "fearful", "afraid": "fearful",
    "ominous": "grave", "thoughtful": "neutral", "reflective": "neutral", "quiet": "sad",
    "firm": "angry", "bitter": "angry", "threatening": "angry", "inviting": "warm",
    "proud": "warm", "relieved": "happy",
}

# base exaggeration at intensity 0 and 1 (linear in between); cfg lower = more freedom
PROFILE = {
    #             ex_lo ex_hi  cfg  temp  qwen instruct
    "neutral":   (0.40, 0.50, 0.50, 0.70, "Calm, natural storytelling voice, unhurried."),
    "warm":      (0.45, 0.65, 0.50, 0.72, "Warm and fond, gentle smile in the voice, nostalgic."),
    "happy":     (0.60, 0.95, 0.40, 0.80, "Happy and delighted, bright, a laugh bubbling under the words."),
    "excited":   (0.70, 1.10, 0.35, 0.85, "Excited and breathless, fast, voice rising with thrill."),
    "curious":   (0.50, 0.75, 0.45, 0.75, "Curious and intrigued, leaning in, hushed, rising questioning tone."),
    "amused":    (0.55, 0.90, 0.40, 0.80, "Amused and teasing, chuckling through the words."),
    "smirk":     (0.50, 0.80, 0.45, 0.75, "Smug and sarcastic, slow mocking drawl, a smirk in the voice."),
    "fearful":   (0.65, 1.00, 0.30, 0.82, "Frightened and nervous, voice trembling, quick shallow breaths."),
    "terrified": (0.85, 1.30, 0.25, 0.88, "Terrified, panicked, breathless, voice shaking and cracking, near screaming."),
    "angry":     (0.80, 1.25, 0.30, 0.85, "Furious, loud and harsh, spitting the words, shouting."),
    "sad":       (0.50, 0.80, 0.45, 0.72, "Sad and heavy, slow, sighing, quiet regret."),
    "crying":    (0.80, 1.20, 0.30, 0.85, "Sobbing, voice breaking and cracking with grief, sniffling between words."),
    "surprised": (0.65, 1.00, 0.35, 0.82, "Shocked and surprised, sharp intake of breath, disbelieving."),
    "grave":     (0.55, 0.80, 0.40, 0.75, "Low, ominous and dramatic, slow, a storyteller building dread."),
}


def normalize(emotion: str | None) -> str:
    e = (emotion or "neutral").lower()
    e = LEGACY.get(e, e)
    return e if e in PROFILE else "neutral"


def controls(emotion: str | None, intensity: float | None = None) -> dict:
    e = normalize(emotion)
    i = 0.6 if intensity is None else max(0.0, min(1.0, float(intensity)))
    lo, hi, cfg, temp, instr = PROFILE[e]
    return {
        "emotion": e,
        "intensity": i,
        "exaggeration": round(lo + (hi - lo) * i, 3),
        "cfg_weight": cfg,
        "temperature": temp,
        "instruct": instr if i >= 0.5 else instr.split(",")[0] + ", restrained.",
    }


# Post-FX per emotion, as ffmpeg audio filter strings (applied per clip in audio_mix)
def post_fx(emotion: str | None, intensity: float | None = None, whisper: bool = False) -> str:
    e = normalize(emotion)
    i = 0.6 if intensity is None else float(intensity)
    fx = []
    if whisper:
        fx += ["highpass=f=180", "volume=-4dB"]
    if e in ("terrified", "fearful") and i >= 0.6:
        fx.append(f"tremolo=f=7:d={0.10 + 0.12 * (i - 0.6):.2f}")
    if e == "crying" and i >= 0.5:
        fx.append(f"vibrato=f=5.5:d={0.08 + 0.10 * i:.2f}")
    if e == "angry" and i >= 0.7:
        fx += ["volume=2dB", "acompressor=threshold=-18dB:ratio=3:attack=5:release=60"]
    if e == "sad":
        fx.append("lowpass=f=7000")
    return ",".join(fx)
