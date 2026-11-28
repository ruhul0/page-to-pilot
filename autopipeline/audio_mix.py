import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

SFX_MAP = {
    "thunder": ("audio/rubberduck-general-100-2/sfx100v2_thunder_01.ogg", 0.36),
    "door_slam": ("audio/kenney-rpg/doorClose_1.ogg", 0.52),
    "door_open": ("audio/kenney-rpg/doorOpen_1.ogg", 0.42),
    "creak": ("audio/kenney-rpg/creak1.ogg", 0.45),
    "footsteps": ("audio/antoine-nature/Nature Sounds Pack/Footstep/FootstepGrass02.wav", 0.28),
    "footsteps_wet": ("audio/rubberduck-general-100-2/sfx100v2_footstep_wet_01.ogg", 0.34),
    "footsteps_wood": ("audio/rubberduck-general-100-2/sfx100v2_footstep_wood_01.ogg", 0.32),
    "whoosh": ("audio/rubberduck-general-100-2/sfx100v2_air_01.ogg", 0.34),
    "swish": ("audio/artisticdude-swishes/swish-7.wav", 0.30),
    "fire_flare": ("audio/antum-fire/fire-1.wav", 0.30),
    "impact": ("audio/kenney-impact/impactWood_heavy_001.ogg", 0.56),
    "punch": ("audio/kenney-impact/impactPunch_heavy_000.ogg", 0.52),
    "bell": ("audio/kenney-impact/impactBell_heavy_000.ogg", 0.34),
    "water_splash": ("audio/rubberduck-water-40/splash_01.ogg", 0.30),
    "tea": ("audio/owlish-home-202/Drink/Drink_02.wav", 0.25),
    "birds": ("audio/isaiah-birds/birds-isaiah658_0.ogg", 0.16),
}


# Ambient bed table. A bed is a place *and* a time of day, so the fallback is keyed on the scene and the mood
# together: the same farm gets birds and breeze by day, dry night air after dark, and rain only when the script
# says the weather is a storm. (The old table keyed most non-storm moods on rain, so the auto-filled beds put
# night rain under bright daytime farm scenes and under quiet bedrooms.)
NIGHT_AIR = ("audio/kresiek-amb-outside/amb_outdoor1_loop.ogg", 0.10)               # dry rural night air
ROOM_TONE = ("audio/rubberduck-general-100-2/sfx100v2_loop_ambient_01.ogg", 0.07)   # quiet indoor room
DAY_BIRDS = ("audio/antoine-nature/Nature Sounds Pack/Ambient/AmbientNatureBirdsWater01.wav", 0.09)
DAY_BREEZE = ("audio/antoine-nature/Nature Sounds Pack/Ambient/AmbientNatureOutside.wav", 0.10)
SONGBIRDS = ("audio/isaiah-birds/birds-isaiah658_0.ogg", 0.10)
FIRE_CRACKLE = ("audio/antum-fire/fire-1.wav", 0.07)
RAIN_ON_WINDOW = ("audio/ylmir-rain/1.ogg", 0.08)
STORM = [("audio/antoine-nature/Nature Sounds Pack/Ambient/AmbientNatureStormRainThunder02.wav", 0.22),
         ("audio/ylmir-rain/3.ogg", 0.12)]
DARK_MOODS = ("night",)  # after dark, and only when the script says it is dark. "eerie" is a tone, not an
                        # hour: keying it on darkness put dry night air (and rain on the parlor window) under
                        # eerie lines the story plays in broad daylight, which is the loudest thing the
                        # auto-fill got wrong.

# Scene category. A bed is a room as much as it is a mood: the hearth crackle, the rain on the window and the
# room tone only exist indoors. The fallback used to hand the oak/dawn table the same fire-1.wav the parlor
# hearth uses, so an open dawn road scene ("I rode for St. Jude's Chapel") got an indoor fireplace under it.
# Outdoor scenes may only ever receive outdoor beds from the fallback, whatever the mood.
INDOOR_SCENES = frozenset({"parlor", "bedroom"})
INDOOR_BED_FILES = frozenset({FIRE_CRACKLE[0], RAIN_ON_WINDOW[0], ROOM_TONE[0]})
CEMETERY_WATER = ("audio/rubberduck-general-100-2/sfx100v2_loop_water_02.ogg", 0.07)


def bed_fits_scene(path: str, scene: str) -> bool:
    """False for an indoor-only bed (hearth / window rain / room tone) under an outdoor scene.

    `path` may be a library-relative path from this module's tables or an absolute plan/catalogue path, so the
    test is a suffix match rather than an equality (the plan stores the abs path of the same file)."""
    if scene in INDOOR_SCENES:
        return True
    p = str(path or "").replace("\\", "/")
    return not any(p.endswith(rel) for rel in INDOOR_BED_FILES)


def scene_ambience_file(scene: str, mood: str) -> list[tuple[str, float]]:
    return [(rel, gain) for rel, gain in _scene_ambience_table(scene, mood) if bed_fits_scene(rel, scene)]


def _scene_ambience_table(scene: str, mood: str) -> list[tuple[str, float]]:
    if mood == "silence":
        return []
    if mood == "storm":  # the only weather that gets rain under the whole scene
        return list(STORM)
    if scene == "parlor":
        # the hearth always; rain on the window only after dark. A sunny warm parlor is a bright room, not a
        # rainy one, so the rain track is no longer unconditional here.
        beds = [FIRE_CRACKLE]
        if mood in DARK_MOODS:
            beds.insert(0, RAIN_ON_WINDOW)
        return beds
    if scene == "cemetery":
        # open ground, never a room: the river beside it and the air over it, no hearth or window rain
        if mood in DARK_MOODS:
            return [CEMETERY_WATER, NIGHT_AIR]
        if mood == "dawn":
            return [CEMETERY_WATER, SONGBIRDS]
        return [CEMETERY_WATER, DAY_BREEZE]
    if scene == "oak":
        # the camp's firelight is a painting and a rim colour, not an indoor hearth to carry onto the dawn road
        if mood in DARK_MOODS:
            return [NIGHT_AIR]
        if mood == "dawn":
            return [SONGBIRDS]
        return [DAY_BREEZE]
    if scene == "bedroom":
        # indoors, whatever the hour: quiet room tone, and birds only through a dawn window
        if mood == "dawn":
            return [SONGBIRDS]
        return [ROOM_TONE]
    if mood in DARK_MOODS:  # outdoors after dark: dry night air, never rain
        return [NIGHT_AIR]
    if scene == "farm":
        if mood == "dawn":
            return [SONGBIRDS]
        return [DAY_BIRDS]
    # road or fallback
    if mood == "dawn":
        return [SONGBIRDS]
    return [DAY_BREEZE]


# A dawn line can be a funeral, and the story's own cue sheet says what that sounds like: the sound director
# reaches for bgm-heartbreaking when a line is about a death. The hour is not the emotion, so a dawn line whose
# emotion is grief keeps a sombre bed instead of the cheerful morning theme (Thomas's "she's gone" was scored
# with bgm-morning by the auto-fill).
GRIEF_EMOTIONS = frozenset({"sad", "crying", "grave", "grief", "fearful", "terrified"})


def music_track_for(mood: str, scene: str, emotion: str = "") -> tuple[str, float] | None:
    if mood == "silence":
        return None
    if mood == "storm":
        return ("audio/music/bgm-classic-horror-1.mp3", 0.072)
    if mood in ("night", "eerie") or scene == "cemetery":
        return ("audio/music/bgm-darkest-child.mp3", 0.070)
    if mood == "dawn":
        if str(emotion or "").lower() in GRIEF_EMOTIONS:
            return ("audio/music/bgm-heartbreaking.mp3", 0.062)
        return ("audio/music/bgm-morning.mp3", 0.052)
    return ("audio/music/bgm-teller-of-the-tales.mp3", 0.055)


# Per-role voice colouring applied after the line's emotion fx. Thomas (old farmer) reads thin and
# robotic from TTS: add chest warmth, tame the synthetic 3 kHz edge, roll off fizz and give him a
# small room so he is not bone-dry. Emotional lines get a slight natural waver.
ROLE_TONE = {
    "thomas": "equalizer=f=160:t=q:w=0.9:g=3.5,equalizer=f=420:t=q:w=1.2:g=1.5,"
              "equalizer=f=3200:t=q:w=1.4:g=-3.5,equalizer=f=7000:t=q:w=1.0:g=-2,lowpass=f=9500,"
              "aecho=0.9:1.0:14|23:0.10|0.06",
}
ROLE_WAVER = {
    "thomas": {"crying": "vibrato=f=5.2:d=0.10,tremolo=f=5.2:d=0.14",
               "sad": "vibrato=f=4.8:d=0.05",
               "terrified": "vibrato=f=6.5:d=0.12,tremolo=f=7:d=0.18",
               "fearful": "vibrato=f=6:d=0.07"},
}
ASR_MATCH_MIN = 0.85
# Renderer appends a black hold and an end card after the content (see renderer.mjs END_HOLD / END_CARD).
# Keep the two totals in step: renderer.mjs, this module and render_chunks.py all tail the episode by 9.5 s,
# and the closing bell is moved to the start of the hold (see the cue loop below).
END_HOLD = 2.0
END_CARD = 7.5
END_TAIL = END_HOLD + END_CARD


def role_tone(seg: dict) -> str:
    """Filter chain (with trailing comma) for the speaker's voice colour; '' for roles without one."""
    role = seg.get("role", "")
    chain = [c for c in (ROLE_TONE.get(role), ROLE_WAVER.get(role, {}).get(seg.get("emotion", ""))) if c]
    return (",".join(chain) + ",") if chain else ""


def voice_match_qa(ep_dir: Path) -> list[dict]:
    """Report lines whose ASR transcript match is low (likely garbled) so they get re-rendered."""
    tl_path = ep_dir / "timeline.json"
    if not tl_path.exists():
        return []
    flags = []
    for i, seg in enumerate(json.loads(tl_path.read_text()).get("segments", [])):
        m = seg.get("asr_match")
        meta = ep_dir / Path(seg.get("clip", "x")).with_suffix(".json")
        if m is None and seg.get("clip") and meta.exists():
            m = json.loads(meta.read_text()).get("match")
        if isinstance(m, (int, float)) and m < ASR_MATCH_MIN:
            flags.append({"seg": seg.get("index", i), "role": seg.get("role"), "match": round(float(m), 3)})
    for fl in flags:
        print(f"[voice-qa] LOW MATCH: seg {fl['seg']} ({fl['role']}) match {fl['match']} < {ASR_MATCH_MIN}, "
              f"line is likely garbled; re-render it", flush=True)
    return flags


def coalesce_spans(segments: list[dict], total: float, key_fn):
    spans = []
    for i, seg in enumerate(segments):
        st = float(seg["start"])
        en = float(segments[i + 1]["start"]) if i + 1 < len(segments) else total
        val = key_fn(seg)
        if spans and spans[-1][2] == val:
            spans[-1][1] = en
        else:
            spans.append([st, en, val])
    return spans


def mix_episode_audio(root: Path, ep_dir: Path) -> Path:
    lib = root / "vendor" / "stickman-video-director" / "skills" / "directing-stickman-videos" / "assets" / "b-audio-library"
    ffmpeg = str(root / "tools" / "ffmpeg")
    tl = json.loads((ep_dir / "timeline.json").read_text())
    segs = tl["segments"]
    total = float(tl["total_duration"]) + END_TAIL

    def asset(rel: str) -> str:
        p = lib / rel
        if not p.exists():
            raise FileNotFoundError(f"Missing audio library asset: {p}")
        return str(p)

    # 1. Build clean voice stem
    voice_stem = ep_dir / "voice_stem.wav"
    cmd_v = [ffmpeg, "-nostdin", "-y", "-v", "error"]
    v_filters = []
    v_labels = []
    for i, seg in enumerate(segs):
        cmd_v += ["-i", str(ep_dir / seg["clip"])]
        ms = int(round(seg["start"] * 1000))
        v_filters.append(
            f"[{i}:a]aresample=48000,aformat=channel_layouts=stereo,"
            f"highpass=f=75,{(seg['fx'] + ',') if seg.get('fx') else ''}{role_tone(seg)}"
            f"acompressor=threshold=-20dB:ratio=2.5:attack=10:release=120,"
            f"volume=1.15,adelay={ms}|{ms}[v{i}]"
        )
        v_labels.append(f"[v{i}]")
    v_filters.append(
        f"{''.join(v_labels)}amix=inputs={len(segs)}:normalize=0:dropout_transition=0,"
        f"apad=whole_dur={total + 0.5:.3f},atrim=0:{total:.3f}[vout]"
    )
    cmd_v += ["-filter_complex", ";".join(v_filters), "-map", "[vout]", "-c:a", "pcm_s16le", str(voice_stem)]
    subprocess.run(cmd_v, check=True)

    # 2. Collect coalesced ambient beds, music spans, and spot SFX
    beds = []
    for st, en, pair in coalesce_spans(segs, total, lambda s: (s.get("scene", "parlor"), s.get("mood", "warm"))):
        for rel, gain in scene_ambience_file(pair[0], pair[1]):
            beds.append((asset(rel), st, en, gain, 0.35, 0.35, True))

    music = []
    for st, en, trk in coalesce_spans(segs, total, lambda s: music_track_for(s.get("mood", "warm"), s.get("scene", "parlor"), s.get("emotion", ""))):
        if trk is not None:
            music.append((asset(trk[0]), st, en, trk[1], 0.7, 0.4, True))

    sfx = []
    for i, seg in enumerate(segs):
        cue = seg.get("sfx", "none")
        if cue and cue != "none" and cue in SFX_MAP:
            rel, gain = SFX_MAP[cue]
            t_cue = float(seg["start"]) + (0.15 if i == 0 else 0.35)
            sfx.append((asset(rel), t_cue, gain))
        elif i == 0:
            # Opening hook subtle atmospheric thunder/air cue
            rel, gain = SFX_MAP["thunder"]
            sfx.append((asset(rel), 0.10, 0.25))

    # 3. Mix voice + beds + music + SFX -> broadcast loudnorm (-16 LUFS)
    final_audio = ep_dir / "master_audio.m4a"
    cmd = [ffmpeg, "-nostdin", "-y", "-v", "error", "-i", str(voice_stem)]
    filters = ["[0:a]aresample=48000,aformat=channel_layouts=stereo,asplit=2[voice][vkey]"]
    bg_labels = []
    idx = 1

    for path, start, end, gain, fi, fo, loop in beds + music:
        dur = max(0.25, end - start)
        if loop:
            cmd += ["-stream_loop", "-1"]
        cmd += ["-i", path]
        ms = int(round(start * 1000))
        fo_st = max(0.0, dur - fo)
        filters.append(
            f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo,"
            f"atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,"
            f"afade=t=in:st=0:d={min(fi, dur/2):.3f},"
            f"afade=t=out:st={fo_st:.3f}:d={min(fo, dur/2):.3f},"
            f"volume={gain},adelay={ms}|{ms}[b{idx}]"
        )
        bg_labels.append(f"[b{idx}]")
        idx += 1

    for path, t_s, gain in sfx:
        cmd += ["-i", path]
        ms = int(round(max(0.0, t_s) * 1000))
        filters.append(
            f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo,"
            f"volume={gain},adelay={ms}|{ms}[s{idx}]"
        )
        bg_labels.append(f"[s{idx}]")
        idx += 1

    if bg_labels:
        filters.append(
            f"{''.join(bg_labels)}amix=inputs={len(bg_labels)}:normalize=0:dropout_transition=0,"
            f"apad=whole_dur={total + 0.5:.3f},atrim=0:{total:.3f}[bgraw]"
        )
        # duck music/ambience under dialogue
        filters.append("[bgraw][vkey]sidechaincompress=threshold=0.04:ratio=5:attack=25:release=350:makeup=1[bg]")
        filters.append(
            f"[voice][bg]amix=inputs=2:normalize=0:dropout_transition=0,"
            f"alimiter=limit=0.95:attack=5:release=60,"
            f"loudnorm=I=-16:TP=-1.5:LRA=11,atrim=0:{total:.3f}[master]"
        )
    else:
        filters.append("[vkey]anullsink")
        filters.append(
            f"[voice]alimiter=limit=0.95:attack=5:release=60,"
            f"loudnorm=I=-16:TP=-1.5:LRA=11,atrim=0:{total:.3f}[master]"
        )

    cmd += [
        "-filter_complex", ";".join(filters),
        "-map", "[master]",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
        str(final_audio),
    ]
    subprocess.run(cmd, check=True)
    voice_stem.unlink(missing_ok=True)
    print(f"[{ep_dir.name}] Built master audio: {final_audio.name} ({final_audio.stat().st_size} bytes)", flush=True)
    return final_audio


# ---------------- v2: sound_script.json driven mix ----------------
def _levels_cache(root: Path) -> dict:
    f = root / "sfx-cache" / "levels.json"
    try:
        return json.loads(f.read_text())
    except Exception:
        return {}


def measure_rms(root: Path, ffmpeg: str, path: str, cache: dict) -> float:
    if path in cache:
        return cache[path]
    res = subprocess.run([ffmpeg, "-nostdin", "-v", "info", "-t", "60", "-i", path, "-af", "volumedetect", "-f", "null", "-"],
                         capture_output=True, text=True)
    import re as _re
    m = _re.search(r"mean_volume: (-?[\d.]+) dB", res.stderr)
    val = float(m.group(1)) if m else -20.0
    cache[path] = val
    return val


def anchor_time(seg: dict, anchor, offset: float = 0.0) -> float:
    words = seg.get("words") or []
    if anchor == "end":
        t = seg["end"]
    elif isinstance(anchor, int) or (isinstance(anchor, str) and anchor.isdigit()):
        k = int(anchor)
        t = words[k]["start"] if 0 <= k < len(words) else seg["start"]
    else:
        t = seg["start"]
    return max(0.0, t + float(offset or 0.0))


def script_span(segs: list[dict], total: float, item: dict) -> tuple[float, float]:
    a = max(0, min(len(segs) - 1, int(item.get("from_seg", 0))))
    b = max(a, min(len(segs) - 1, int(item.get("to_seg", len(segs) - 1))))
    st = segs[a]["start"] if a > 0 else 0.0
    en = segs[b]["end"] + float(segs[b].get("pause_after", 0.4)) if b < len(segs) - 1 else total
    return st, min(en, total)


def sound_plan_problems(ep_dir: Path) -> list[str]:
    """Reject a truncated or inconsistent sound plan: every segment needs bed or music under it,
    and every CUT must land while a bed or music cue is actually playing."""
    tl = json.loads((ep_dir / "timeline.json").read_text())
    sc = json.loads((ep_dir / "sound_script.json").read_text())
    segs = tl["segments"]
    content_total = float(tl["total_duration"])
    total = content_total + END_TAIL
    spans = []
    for it in list(sc.get("music", [])) + list(sc.get("beds", [])):
        st, en = script_span(segs, total, it)
        if en - st >= 0.5:  # same cutoff the mixer uses, so an ignored item never counts as coverage
            spans.append((st, en))

    def active(t: float) -> bool:
        return any(a <= t < b for a, b in spans)

    problems = []
    for i, seg in enumerate(segs):
        st = float(seg["start"])
        en = float(segs[i + 1]["start"]) if i + 1 < len(segs) else content_total
        if en > st and not active((st + en) / 2):
            problems.append(f"seg {i} has no bed or music")
    for c in sc.get("cuts", []):
        si = int(c.get("seg", -1))
        if not 0 <= si < len(segs):
            continue
        t = anchor_time(segs[si], c.get("anchor", "start"), c.get("offset", 0.0))
        if not active(t):
            problems.append(f"CUT at seg {si} ({t:.1f}s) points at silence: no bed or music is playing")
    return problems


def _plan_problems(ep_dir: Path) -> list[str]:
    try:
        problems = sound_plan_problems(ep_dir)
    except Exception as exc:  # an unreadable plan is a rejected plan
        return [f"sound plan unreadable: {exc}"]
    # A segment without a bed is a quality note for the reviewer, not a reason to fail the render.
    return [p for p in problems if "has no bed or music" not in p and "points at silence" not in p]


# The sound director writes a capped plan (3 music and 12 bed entries: see the slices in sound_director.py),
# so on a long episode the music stops after its third entry (seg 11 of the last two episodes) and the
# ambience after its twelfth (seg 27), while the CUT notes at segs 18, 48 and 57 name the music and beds that
# are meant to be playing there. The mixer itself caps nothing -- mix_from_script loops over every item it is
# given -- so the truncated spans are filled back in here, from the same scene/mood tables the basic mix uses
# (which is where those CUT notes come from), before the plan is mixed and the review cue sheet is written.
PLAN_GAIN_DB = {"music": -28.0, "bed": -26.0}


def _assets_by_path(root: Path) -> dict[str, dict]:
    """Library-relative path -> catalogue entry, so a table file can be written into the plan with its id,
    real path, duration and CC-BY credit line."""
    try:
        try:
            from .sfx_library import load_catalog
        except ImportError:  # run as a script (python autopipeline/audio_mix.py)
            from autopipeline.sfx_library import load_catalog
        cat = load_catalog(root)
    except Exception as exc:
        print(f"[sound-plan] asset catalogue unavailable ({exc}); plan left as the director wrote it", flush=True)
        return {}
    return {str(a["path"]): a for a in cat.values() if a.get("path")}


def _plan_spans(segs: list[dict], total: float, items: list[dict]) -> list[tuple[float, float]]:
    spans = []
    for it in items:
        st, en = script_span(segs, total, it)
        if en - st >= 0.5:  # the mixer ignores a shorter span, so it cannot count as coverage either
            spans.append((st, en))
    return spans


def _uncovered_runs(segs: list[dict], total: float, items: list[dict]) -> list[list[int]]:
    """Runs of consecutive segment indices with no music/bed span playing under them."""
    spans = _plan_spans(segs, total, items)
    runs, run = [], []
    for i, seg in enumerate(segs):
        st = float(seg["start"])
        en = float(segs[i + 1]["start"]) if i + 1 < len(segs) else total
        if en <= st or any(a <= (st + en) / 2 < b for a, b in spans):
            if run:
                runs.append(run)
                run = []
        else:
            run.append(i)
    if run:
        runs.append(run)
    return runs


def _seg_mid(segs: list[dict], total: float, idx: int) -> float:
    """The instant a segment is judged by: what plays under the middle of it (same test as _uncovered_runs)."""
    st = float(segs[idx]["start"])
    en = float(segs[idx + 1]["start"]) if idx + 1 < len(segs) else total
    return (st + en) / 2


def _covering_items(segs: list[dict], total: float, items: list[dict], idx: int) -> list[dict]:
    """The plan's own items that are playing under segment idx."""
    mid = _seg_mid(segs, total, idx)
    out = []
    for it in items:
        st, en = script_span(segs, total, it)
        if en - st >= 0.5 and st <= mid < en:
            out.append(it)
    return out


# A bed is a place *and* an hour: a night bed may never be carried under a daylight line, nor a storm's rain
# under a quiet room. Beds are only inherited from an earlier segment sharing the scene and this day/night class.
_DAY_CLASS = {"night": "dark", "storm": "storm"}


def _day_class(seg: dict) -> str:
    return _DAY_CLASS.get(str(seg.get("mood", "warm")).lower(), "day")


def _carry_source(segs: list[dict], total: float, items: list[dict], idx: int) -> int | None:
    """Most recent earlier segment still covered by `items` that shares segment idx's scene and time of day."""
    seg = segs[idx]
    for j in range(idx - 1, -1, -1):
        if segs[j].get("scene", "parlor") != seg.get("scene", "parlor"):
            continue
        if _day_class(segs[j]) != _day_class(seg):
            continue
        if _covering_items(segs, total, items, j):
            return j
    return None


def complete_sound_plan(root: Path, ep_dir: Path) -> int:
    """Fill the music and ambience spans a truncated director plan is missing, so the whole episode is scored
    and the review cue sheet can be audited end to end; a complete plan is left untouched.

    A bed gap is filled from the scene's own established sound first: the beds the plan already plays under the
    previous segment of the same scene and the same time of day are carried forward, so a night porch keeps the
    rain the story put outside it while a daylight farm line never inherits the bed of the scene before it. Only
    when the scene has no earlier covered segment of that class does the scene/mood table decide. Music is a
    mood rather than a place, so it always comes from the table, keyed on the gap's own mood and emotion.
    Returns the number of items added."""
    path, tl_path = ep_dir / "sound_script.json", ep_dir / "timeline.json"
    if not path.exists() or not tl_path.exists():
        return 0
    sc = json.loads(path.read_text())
    tl = json.loads(tl_path.read_text())
    segs = tl["segments"]
    if not segs:
        return 0
    total = float(tl["total_duration"]) + END_TAIL

    def music_files(seg):
        trk = music_track_for(seg.get("mood", "warm"), seg.get("scene", "parlor"), seg.get("emotion", ""))
        return [trk] if trk else []

    def bed_files(seg):
        return scene_ambience_file(seg.get("scene", "parlor"), seg.get("mood", "warm"))

    # Plans topped up before the scene-category guard may still carry a fallback bed that is wrong for the
    # scene it sits under (an indoor hearth added under an outdoor segment). Drop only entries this module
    # added itself; the uncovered-run pass below then refills them from the guarded table. Director-authored
    # beds are left exactly as written, even a deliberately eerie fire in an outdoor scene.
    kept_beds, pruned = [], 0
    for it in sc.get("beds", []):
        bad = False
        if str(it.get("why", "")).startswith("Added by audio_mix"):
            a = max(0, min(len(segs) - 1, int(it.get("from_seg") or 0)))
            b = max(a, min(len(segs) - 1, int(it.get("to_seg") or a)))
            bad = any(not bed_fits_scene(str(it.get("path", "")), segs[k].get("scene", "parlor"))
                      for k in range(a, b + 1))
        if bad:
            pruned += 1
        else:
            kept_beds.append(it)
    if pruned:
        sc["beds"] = kept_beds

    assets, added = None, []
    for kind, key, table in (("music", "music", music_files), ("bed", "beds", bed_files)):
        # One entry per unbroken stretch of a run that wants the same tracks. A carried entry keeps the source
        # item whole (ref, path, id, duration, gain), so the mixer and the credit sheet see exactly the track
        # that was playing a moment earlier.
        #
        # Beds are a place *and* an hour, so a gap inherits the bed set the scene already established. Music is
        # a mood, so it is re-read from the table for the gap's own mood and emotion: a suspense cue that
        # happened to still be playing must not be dragged over a scene that has changed key, and a dawn line
        # about a death is scored as grief rather than with the morning theme.
        def tracks_for(idx, carry=(kind == "bed")):
            if carry:
                src = _carry_source(segs, total, sc.get(key, []), idx)
                if src is not None:
                    # carry only beds that are legal for the destination scene: a plan bed spanning into an
                    # outdoor line may be a parlor hearth, and inheriting it would put a fireplace on the road
                    carried = [it for it in _covering_items(segs, total, sc.get(key, []), src)
                               if it.get("path")
                               and bed_fits_scene(str(it.get("path")), segs[idx].get("scene", "parlor"))]
                    if carried:
                        return [(str(it.get("asset_id") or (it.get("ref") or {}).get("id")), it)
                                for it in carried], src
            return [(rel, None) for rel, _gain in table(segs[idx])], None

        for run in _uncovered_runs(segs, total, sc.get(key, [])):
            i = 0
            while i < len(run):
                files, src = tracks_for(run[i])
                ids = [tid for tid, _it in files]
                j = i
                while j + 1 < len(run) and [tid for tid, _it in tracks_for(run[j + 1])[0]] == ids:
                    j += 1
                a, b = run[i], run[j]
                for tid, source_item in files:
                    if source_item is not None:
                        entry = {k: source_item[k] for k in ("ref", "path", "asset_id", "duration") if k in source_item}
                        entry.update({
                            "from_seg": a, "to_seg": b,
                            "gain_db": float(source_item.get("gain_db", PLAN_GAIN_DB[kind])),
                            "why": f"Added by audio_mix: carried the {kind} of seg {src} "
                                   f"({segs[src].get('scene', 'parlor')}/{segs[src].get('mood', 'warm')}) forward "
                                   f"under segs {a}-{b}, which the director's plan left uncovered",
                        })
                        sc.setdefault(key, []).append(entry)
                        added.append((a, b, kind))
                        continue
                    if assets is None:
                        assets = _assets_by_path(root)
                    asset = assets.get(tid)
                    if not asset:  # not in the catalogue: no credit line to write, so leave it out
                        continue
                    aid = str(asset["id"])
                    sc.setdefault(key, []).append({
                        "ref": {"id": aid},
                        "from_seg": a,
                        "to_seg": b,
                        "gain_db": PLAN_GAIN_DB[kind],
                        "why": f"Added by audio_mix: the director's plan had no {kind} under segs {a}-{b} "
                               f"({segs[a].get('scene', 'parlor')}/{segs[a].get('mood', 'warm')})",
                        "path": str(asset.get("abs_path") or asset.get("path")),
                        "asset_id": aid,
                        "duration": asset.get("duration"),
                    })
                    lic = asset.get("license") or {}
                    sc.setdefault("credits", {}).setdefault(aid, {
                        "title": asset.get("title") or aid,
                        "license": lic.get("id", ""),
                        "attribution": lic.get("attribution", ""),
                        "required": bool(lic.get("attribution_required", True)),
                        "kind": kind,
                        "origin": asset.get("origin", "library"),
                    })
                    added.append((a, b, kind))
                i = j + 1
    if added or pruned:
        path.write_text(json.dumps(sc, indent=1, ensure_ascii=False))
        if added:
            covered = ", ".join(f"{kind} {a}-{b}" for a, b, kind in added)
            print(f"[sound-plan] topped up the truncated plan with {len(added)} item(s): {covered}", flush=True)
        if pruned:
            print(f"[sound-plan] dropped {pruned} indoor bed item(s) an old fallback had left under outdoor "
                  f"scenes", flush=True)
    return len(added)


def _top_up_sound_plan(root: Path, ep_dir: Path) -> None:
    """A complete plan is an audit nicety: never let topping it up block the mix."""
    try:
        complete_sound_plan(root, ep_dir)
    except Exception as exc:
        print(f"[sound-plan] top-up skipped: {exc}", flush=True)


def write_sound_packet(ep_dir: Path, accepted: bool, problems: list[str]) -> None:
    """Review packet for the supervisor: the accepted sound plan (or null) and whether the basic mix was used."""
    plan = None
    path = ep_dir / "sound_script.json"
    if accepted and path.exists():
        try:
            plan = json.loads(path.read_text())
        except Exception:
            plan = None
    packet = {"accepted_plan": plan, "fallback_used": not accepted, "problems": problems[:20]}
    (ep_dir / "sound_packet.json").write_text(json.dumps(packet, indent=1, ensure_ascii=False))


def ensure_sound_plan(root: Path, ep_dir: Path) -> bool:
    """True when sound_script.json is complete. Otherwise drop it, ask the sound director for a fresh
    plan once, and re-check; False means the caller should fall back to the basic mix."""
    path = ep_dir / "sound_script.json"
    problems = ["no sound_script.json"] if not path.exists() else _plan_problems(ep_dir)
    if path.exists() and not problems:
        _top_up_sound_plan(root, ep_dir)
        write_sound_packet(ep_dir, True, [])
        return True
    if (ep_dir / "sound_director_failed").exists():
        write_sound_packet(ep_dir, False, problems + ["AI sound director already failed this build"])
        return False
    print(f"[sound-plan] rejected: {'; '.join(problems[:5])}; regenerating", flush=True)
    path.unlink(missing_ok=True)
    try:
        subprocess.run([str(root / ".venv/bin/python") if (root / ".venv/bin/python").exists() else sys.executable, "-m", "autopipeline.sound_director", "--root", str(root),
                        "--episode-dir", str(ep_dir)], cwd=str(root), check=True)
    except subprocess.CalledProcessError as exc:
        print(f"[sound-plan] regeneration failed (exit {exc.returncode})", flush=True)
    if not path.exists():
        write_sound_packet(ep_dir, False, problems + ["regeneration produced no plan"])
        return False
    problems = _plan_problems(ep_dir)
    if problems:
        print(f"[sound-plan] regenerated plan still rejected: {'; '.join(problems[:5])}; using basic mix", flush=True)
        path.unlink(missing_ok=True)
        write_sound_packet(ep_dir, False, problems)
        return False
    _top_up_sound_plan(root, ep_dir)
    write_sound_packet(ep_dir, True, [])
    return True


def mix_from_script(root: Path, ep_dir: Path) -> Path:
    ffmpeg = str(root / "tools" / "ffmpeg")
    tl = json.loads((ep_dir / "timeline.json").read_text())
    sc = json.loads((ep_dir / "sound_script.json").read_text())
    segs = tl["segments"]
    content_total = float(tl["total_duration"])  # where the black hold starts
    total = content_total + END_TAIL
    levels = _levels_cache(root)
    VOICE_REF = -20.0  # approx mean level of the compressed voice stem

    # voice stem (same treatment as v1, including per-line emotion fx)
    voice_stem = ep_dir / "voice_stem.wav"
    cmd_v = [ffmpeg, "-nostdin", "-y", "-v", "error"]
    vf, vl = [], []
    for i, seg in enumerate(segs):
        cmd_v += ["-i", str(ep_dir / seg["clip"])]
        ms = int(round(seg["start"] * 1000))
        vf.append(f"[{i}:a]aresample=48000,aformat=channel_layouts=stereo,highpass=f=75,"
                  f"{(seg['fx'] + ',') if seg.get('fx') else ''}{role_tone(seg)}"
                  f"acompressor=threshold=-20dB:ratio=2.5:attack=10:release=120,volume=1.15,adelay={ms}|{ms}[v{i}]")
        vl.append(f"[v{i}]")
    vf.append(f"{''.join(vl)}amix=inputs={len(segs)}:normalize=0:dropout_transition=0,"
              f"apad=whole_dur={total + 0.5:.3f},atrim=0:{total:.3f}[vout]")
    cmd_v += ["-filter_complex", ";".join(vf), "-map", "[vout]", "-c:a", "pcm_s16le", str(voice_stem)]
    subprocess.run(cmd_v, check=True)

    def span(item):
        return script_span(segs, total, item)

    cmd = [ffmpeg, "-nostdin", "-y", "-v", "error", "-i", str(voice_stem)]
    filters = ["[0:a]aresample=48000,aformat=channel_layouts=stereo,asplit=2[voice][vkey]"]
    bus_bg, bus_fx, bg_spans = [], [], []
    idx = 1
    for kind, items in (("music", sc.get("music", [])), ("bed", sc.get("beds", []))):
        for it in items:
            st, en = span(it)
            dur = en - st
            if dur < 0.5:
                continue
            bg_spans.append((st, en))
            rms = measure_rms(root, ffmpeg, it["path"], levels)
            gain = float(it.get("gain_db", -28 if kind == "music" else -26)) + (VOICE_REF - rms)
            fi, fo = (2.0, 3.0) if kind == "music" else (1.2, 1.5)
            cmd += ["-stream_loop", "-1", "-i", it["path"]]
            ms = int(round(st * 1000))
            filters.append(
                f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo,atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,"
                f"afade=t=in:st=0:d={min(fi, dur / 3):.2f},afade=t=out:st={max(0, dur - fo):.2f}:d={min(fo, dur / 3):.2f},"
                f"volume={gain:.1f}dB,adelay={ms}|{ms}[b{idx}]")
            bus_bg.append(f"[b{idx}]")
            idx += 1
    for it in sc.get("cues", []):
        si = int(it["seg"])
        seg = segs[si]
        t = anchor_time(seg, it.get("anchor", "start"), it.get("offset", 0.0))
        if si == len(segs) - 1 and "bell" in Path(it["path"]).name.lower():
            t = content_total  # closing bell rings as the black hold starts, before the end card
        if t >= total:
            continue
        rms = measure_rms(root, ffmpeg, it["path"], levels)
        gain = float(it.get("gain_db", -10)) + (VOICE_REF - rms)
        gain = min(gain, 12.0)
        cmd += ["-i", it["path"]]
        ms = int(round(t * 1000))
        filters.append(f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo,atrim=0:8,"
                       f"afade=t=out:st=7:d=1,volume={gain:.1f}dB,adelay={ms}|{ms}[c{idx}]")
        bus_fx.append(f"[c{idx}]")
        idx += 1
    (root / "sfx-cache").mkdir(exist_ok=True)
    (root / "sfx-cache" / "levels.json").write_text(json.dumps(levels))

    # AUDIO CUTs silence beds+music briefly before a reveal. A CUT exists to drop a bed or music track that is
    # actually playing (the plan's own note names it), so one whose target window has no bed or music under it
    # is rejected: blanking the bus there would only gate silence, and if a bed starts a heartbeat later the
    # gate would swallow its opening instead of a track the director meant to drop.
    cut_expr, dropped_cuts = [], 0
    for c in sc.get("cuts", []):
        seg = segs[int(c["seg"])]
        a = anchor_time(seg, c.get("anchor", "start"), c.get("offset", 0.0))
        b = a + float(c.get("duration", 0.8))
        if not any(st <= a < en for st, en in bg_spans):
            dropped_cuts += 1
            continue
        cut_expr.append(f"volume=0:enable='between(t,{a:.2f},{b:.2f})'")
    mix_parts = ["[voice]"]
    if bus_bg:
        filters.append(f"{''.join(bus_bg)}amix=inputs={len(bus_bg)}:normalize=0:dropout_transition=0,"
                       f"apad=whole_dur={total + 0.5:.3f},atrim=0:{total:.3f}"
                       f"{(',' + ','.join(cut_expr)) if cut_expr else ''}[bgraw]")
        filters.append("[bgraw][vkey]sidechaincompress=threshold=0.03:ratio=6:attack=30:release=400:makeup=1[bg]")
        mix_parts.append("[bg]")
    else:
        filters.append("[vkey]anullsink")
    if bus_fx:
        filters.append(f"{''.join(bus_fx)}amix=inputs={len(bus_fx)}:normalize=0:dropout_transition=0,"
                       f"apad=whole_dur={total + 0.5:.3f},atrim=0:{total:.3f}[fx]")
        mix_parts.append("[fx]")
    filters.append(f"{''.join(mix_parts)}amix=inputs={len(mix_parts)}:normalize=0:dropout_transition=0,"
                   f"alimiter=limit=0.95:attack=5:release=60,loudnorm=I=-16:TP=-1.5:LRA=11,atrim=0:{total:.3f}[master]")
    final_audio = ep_dir / "master_audio.m4a"
    cmd += ["-filter_complex", ";".join(filters), "-map", "[master]", "-c:a", "aac", "-b:a", "192k",
            "-ar", "48000", "-ac", "2", str(final_audio)]
    subprocess.run(cmd, check=True)
    voice_stem.unlink(missing_ok=True)

    # credits for the description
    lines = []
    for aid, c in sc.get("credits", {}).items():
        if c.get("required") or c.get("kind") == "music":
            txt = "\n".join(l for l in (c.get("attribution") or c.get("title") or "").splitlines()
                            if not l.startswith("Library copy"))
            lines.append(f"- {txt}")
    (ep_dir / "credits.txt").write_text(
        ("Music & sound credits (excerpted, looped, faded and mixed under narration):\n" + "\n".join(sorted(set(lines))))
        if lines else "")
    print(f"[{ep_dir.name}] Built master audio from sound script: {len(bus_bg)} beds/music, {len(bus_fx)} cues, "
          f"{len(cut_expr)} cuts"
          f"{f' ({dropped_cuts} dropped: no bed or music under them)' if dropped_cuts else ''}; "
          f"{len(lines)} credit lines", flush=True)
    return final_audio


MONOTONE_ST = 1.6       # pitch spread (semitones, std of voiced frames) below this = monotone take
MONOTONE_ROLES_ST = {"thomas": 2.2}  # owner flagged Thomas as robotic: demand more pitch movement


def _pitch_track(ffmpeg: str, path: Path, sr: int = 4000) -> list[float]:
    """Rough autocorrelation f0 track (Hz) of voiced 40 ms frames; pure python, no extra deps."""
    import array
    raw = subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(sr),
                          "-f", "s16le", "-"], capture_output=True, check=True).stdout
    x = array.array("h"); x.frombytes(raw[: len(raw) // 2 * 2])
    n, hop = int(sr * 0.04), int(sr * 0.05)
    lo, hi = sr // 400, sr // 60          # 60-400 Hz
    peak = max((abs(v) for v in x), default=0)
    out = []
    for st in range(0, len(x) - n - hi, hop):
        fr = x[st:st + n + hi]
        e0 = sum(v * v for v in fr[:n])
        if e0 < (peak * 0.08) ** 2 * n:   # silence / breath
            continue
        best, lag = 0.0, 0
        for L in range(lo, hi + 1):
            c = sum(fr[i] * fr[i + L] for i in range(n))
            if c > best:
                best, lag = c, L
        if lag and best / e0 > 0.45:          # clearly periodic = voiced
            out.append(sr / lag)
    return out


def voice_pitch_qa(root: Path, ep_dir: Path) -> list[dict]:
    """Flag monotone takes: per-line pitch spread in semitones, judged per role."""
    import math
    import statistics
    tl_path = ep_dir / "timeline.json"
    if not tl_path.exists():
        return []
    ffmpeg = str(root / "tools" / "ffmpeg")
    flags, per_role = [], {}
    for i, seg in enumerate(json.loads(tl_path.read_text()).get("segments", [])):
        clip = ep_dir / seg.get("clip", "")
        if not seg.get("clip") or not clip.exists():
            continue
        try:
            f0 = _pitch_track(ffmpeg, clip)
        except Exception:
            continue
        if len(f0) < 8:
            continue
        med = statistics.median(f0)
        st = [12 * math.log2(f / med) for f in f0]
        st = [v for v in st if abs(v) < 12]   # drop octave errors
        if len(st) < 8:
            continue
        spread = statistics.pstdev(st)
        role = seg.get("role", "eli")
        per_role.setdefault(role, []).append(spread)
        limit = MONOTONE_ROLES_ST.get(role, MONOTONE_ST)
        if spread < limit:
            flags.append({"seg": seg.get("index", i), "role": role, "pitch_spread_st": round(spread, 2), "min_st": limit})
    for role, v in sorted(per_role.items()):
        print(f"[voice-qa] {role}: mean pitch spread {sum(v) / len(v):.2f} st over {len(v)} lines", flush=True)
    for fl in flags:
        print(f"[voice-qa] MONOTONE take: seg {fl['seg']} ({fl['role']}) spread {fl['pitch_spread_st']} st "
              f"< {fl['min_st']} st, re-render with a more expressive take", flush=True)
    return flags


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--episode-dir", type=Path, required=True)
    args = parser.parse_args()
    root, ep = args.root.resolve(), args.episode_dir.resolve()
    try:
        voice_pitch_qa(root, ep)
    except Exception as exc:  # QA must never block the mix
        print(f"[voice-qa] skipped: {exc}", flush=True)
    try:
        voice_match_qa(ep)
    except Exception as exc:  # QA must never block the mix
        print(f"[voice-qa] match check skipped: {exc}", flush=True)
    if ensure_sound_plan(root, ep):
        mix_from_script(root, ep)
    else:
        print("[sound-plan] AI plan unavailable; rendering a basic mix for review (fallback_used recorded)", flush=True)
        mix_episode_audio(root, ep)


if __name__ == "__main__":
    main()
