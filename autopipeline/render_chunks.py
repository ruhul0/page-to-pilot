"""Render reusable video sections, join them, then attach the current audio mix."""
import argparse
import hashlib
import json
import math
import os
import subprocess
from pathlib import Path


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else "missing"


def render(root: Path, ep: Path, chunk_seconds: int = 30, preview_seconds: float = 0) -> Path:
    timeline = json.loads((ep / "timeline.json").read_text())
    fps = 24
    content = min(float(timeline["total_duration"]), preview_seconds) if preview_seconds else float(timeline["total_duration"])
    total = content if preview_seconds else content + 9.5
    frames = math.ceil(total * fps)
    per_chunk = chunk_seconds * fps
    renderer = root / "autopipeline/renderer.mjs"
    ffmpeg = root / "tools/ffmpeg"
    cache = ep / "render_parts"
    cache.mkdir(exist_ok=True)
    story = json.loads((ep / "story.json").read_text())
    shared = {"renderer": digest(renderer), "story_display": {k: story.get(k) for k in ("title", "characters", "voice_profiles")},
              "hook": timeline.get("hook"), "preview": preview_seconds,
              "art": {str(p.relative_to(root)): digest(p) for p in sorted((ep / "art").glob("*.png"))},
              "cover": digest(ep / "cover.png")}
    # Source script changes invalidate only sections containing the changed timed segments.
    files = []
    for start in range(0, frames, per_chunk):
        end = min(frames, start + per_chunk)
        lo, hi = max(0, start / fps - 1.0), end / fps
        segs = timeline["segments"]
        relevant = [s for i, s in enumerate(segs)
                    if float(s.get("start", 0)) < hi and
                    float(segs[i + 1]["start"] if i + 1 < len(segs) else timeline["total_duration"]) > lo]
        key = hashlib.sha256(json.dumps({"shared": shared, "start": start, "end": end,
                                         "segments": relevant}, sort_keys=True, default=str).encode()).hexdigest()
        part = cache / f"part-{start:08d}.mp4"
        marker = cache / f"part-{start:08d}.sha256"
        if not part.exists() or not marker.exists() or marker.read_text() != key:
            temp = cache / f"part-{start:08d}.tmp.mp4"
            cmd = ["node", str(renderer), "--root", str(root), "--episode-dir", str(ep),
                   "--start-frame", str(start), "--end-frame", str(end), "--video-only",
                   "--out", str(temp.relative_to(ep))]
            if preview_seconds:
                cmd += ["--seconds", str(preview_seconds)]
            subprocess.run(cmd, cwd=root, check=True)
            temp.replace(part)
            marker.write_text(key)
        else:
            print(f"[render-parts] reuse {part.name}", flush=True)
        files.append(part)
    list_file = cache / "concat.txt"
    list_file.write_text("".join(f"file {p}\n" for p in files))
    joined = cache / "joined.tmp.mp4"
    subprocess.run([str(ffmpeg), "-nostdin", "-y", "-v", "error", "-f", "concat", "-safe", "0",
                    "-i", str(list_file), "-c", "copy", str(joined)], check=True)
    target = ep / ("preview-parts.mp4" if preview_seconds else "episode.mp4")
    if preview_seconds:
        joined.replace(target)
    else:
        temp = ep / "episode.parts.tmp.mp4"
        subprocess.run([str(ffmpeg), "-nostdin", "-y", "-v", "error", "-i", str(joined),
                        "-i", str(ep / "master_audio.m4a"), "-map", "0:v:0", "-map", "1:a:0",
                        "-c", "copy", "-shortest", "-movflags", "+faststart", str(temp)], check=True)
        temp.replace(target)
        joined.unlink(missing_ok=True)
    print(f"[render-parts] assembled {len(files)} section(s): {target}", flush=True)
    return target


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--root", type=Path, default=Path.cwd())
    p.add_argument("--episode-dir", type=Path, required=True)
    p.add_argument("--chunk-seconds", type=int, default=30)
    p.add_argument("--preview-seconds", type=float, default=0)
    a = p.parse_args()
    if not 1 <= a.chunk_seconds <= 120:
        p.error("chunk seconds must be 1–120")
    render(a.root.resolve(), a.episode_dir.resolve(), a.chunk_seconds, a.preview_seconds)


if __name__ == "__main__":
    main()
