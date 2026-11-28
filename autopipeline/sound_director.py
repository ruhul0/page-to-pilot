"""Sound director: agy writes <episode>/sound_script.json from the aligned timeline,
choosing from the bundled library (+ local packs) or Openverse searches. Refs are
resolved and validated here; unresolvable refs are dropped with a log line.

Run: .venv/bin/python -m autopipeline.sound_director --root . --episode-dir production/story-01
"""
import argparse
import json
from pathlib import Path

from autopipeline.adapt import call_writer, extract_json
from autopipeline.sfx_library import compact_index, load_catalog, resolve


def timeline_brief(tl: dict) -> str:
    rows = []
    for s in tl["segments"]:
        words = " ".join(f"{k}:{w}" for k, w in enumerate(s["text"].split()))
        rows.append(f"seg {s['index']} [{s['start']:.1f}-{s['end']:.1f}s] {s.get('scene')}/{s.get('mood')} "
                    f"{s['role']} ({s.get('emotion')}) writer-sfx={s.get('sfx', 'none')} :: {words}")
    return "\n".join(rows)


def direct(root: Path, ep_dir: Path) -> Path:
    tl = json.loads((ep_dir / "timeline.json").read_text())
    story = json.loads((ep_dir / "story.json").read_text())
    catalog = load_catalog(root)
    prompt = "".join([
        (root / "production" / "SOUND_PROMPT.md").read_text(),
        f"\n\n# EPISODE: {story['title']} ({tl['total_duration']:.0f}s)\n\n# TIMELINE (word indices per segment)\n",
        timeline_brief(tl),
        "\n\n# LIBRARY (id | kind | category | tags | duration)\n",
        compact_index(catalog),
        "\n\nDo not use any tools. Answer with ONLY the JSON object.",
    ])
    notes_path = ep_dir / "sound_notes.json"
    if notes_path.exists() and (ep_dir / "sound_script.json").exists():
        prompt += ("\n\n# YOUR PREVIOUS SOUND SCRIPT\n" + (ep_dir / "sound_script.json").read_text()[:20000] +
                   "\n\n# SUPERVISOR NOTES ON IT (fix every one, keep what was fine)\n" + notes_path.read_text())
    script = None
    for attempt in range(2):
        from .studio_control import settings as studio_settings
        if not studio_settings(root).get("audio_online", False):
            prompt += ("\n\nOPENVERSE IS OFF: use ONLY {\"id\": ...} assets from the catalog above (server libraries). "
                       "Never use {\"search\": ...}; it will be dropped.")
        writer, out = call_writer(prompt, role="sound")
        try:
            script = extract_json(out)
            print(f"[sound] script from {writer}", flush=True)
            break
        except Exception as exc:
            print(f"[sound] attempt {attempt + 1} unparsable: {exc}", flush=True)
    if script is None:
        raise RuntimeError("sound director produced no valid JSON")

    nseg = len(tl["segments"])
    resolved = {"music": [], "beds": [], "cues": [], "cuts": [], "credits": {}}

    def keep(item, kind):
        a = resolve(root, catalog, item.get("ref") or {}, kind)
        if not a:
            print(f"[sound] dropped {kind}: {item.get('ref')} ({item.get('why', '')})", flush=True)
            return None
        item = dict(item, path=a["abs_path"], asset_id=a["id"], duration=a.get("duration"))
        lic = a.get("license", {})
        resolved["credits"][a["id"]] = {"title": a.get("title"), "license": lic.get("id"),
                                         "attribution": lic.get("attribution"),
                                         "required": bool(lic.get("attribution_required")),
                                         "kind": a.get("kind"), "origin": a.get("origin")}
        return item

    for m in script.get("music", [])[:3]:
        if (it := keep(m, "bed")):
            resolved["music"].append(it)
    for b in script.get("beds", [])[:12]:
        if (it := keep(b, "bed")):
            resolved["beds"].append(it)
    for c in script.get("cues", []):
        if not (0 <= int(c.get("seg", -1)) < nseg):
            continue
        if (it := keep(c, "cue")):
            resolved["cues"].append(it)
    for c in script.get("cuts", [])[:3]:
        if 0 <= int(c.get("seg", -1)) < nseg:
            resolved["cuts"].append(c)
    out = ep_dir / "sound_script.json"
    out.write_text(json.dumps(resolved, indent=1))
    print(f"[sound] {len(resolved['music'])} music, {len(resolved['beds'])} beds, {len(resolved['cues'])} cues, "
          f"{len(resolved['cuts'])} cuts, {len(resolved['credits'])} credited assets", flush=True)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=Path.cwd())
    ap.add_argument("--episode-dir", type=Path, required=True)
    a = ap.parse_args()
    direct(a.root.resolve(), a.episode_dir.resolve())


if __name__ == "__main__":
    main()
