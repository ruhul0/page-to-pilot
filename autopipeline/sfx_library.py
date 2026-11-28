"""Sound sources for the sound director.

1. Bundled stickman-video-director library (890 cleared recordings, catalog.json).
2. Openverse (Freesound / Wikimedia / ccMixter ...) for sounds the library lacks.
   Only licenses that allow commercial use *and* modification without share-alike:
   CC0, Public Domain Mark, CC BY (attribution recorded and credited).
3. Local packs dropped into the project root's `sfx-packs/<pack>/` with a LICENSE file
   (e.g. Earshot SFX or Real SFX) are indexed as kind "pack". Pack names are
   deliberately generic: the pack must be downloaded by an administrator and
   its license/readme must remain beside the audio files.

Every resolved asset carries path, license and attribution so audio_mix can write credits.
"""
import hashlib
import json
import re
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path

LIB_REL = "vendor/stickman-video-director/skills/directing-stickman-videos/assets/b-audio-library"
OV_API = "https://api.openverse.org/v1/audio/"
EARSHOT_LICENSE = "MIT (Leon Linx earshot; generated locally)"
UA = "page-to-pilot/1.0 (+https://github.com/ruhul0/page-to-pilot)"
OK_LICENSES = {"cc0": "CC0-1.0", "pdm": "PDM", "by": "CC-BY"}
AUDIO_EXT = {".wav", ".ogg", ".mp3", ".flac"}


def library_root(root: Path) -> Path:
    from .studio_control import settings
    from .studio_store import Store
    selected = settings(root).get("audio_library", "builtin")
    if selected != "builtin":
        entry = Store(root).get("libraries", selected)
        if not entry:
            raise ValueError("The selected audio library was removed")
        base = (root / entry["base_rel"]).resolve()
        if not base.is_relative_to((root / "state/studio/packages").resolve()):
            raise ValueError("Invalid audio library path")
        return base
    return root / LIB_REL


def load_catalog(root: Path) -> dict[str, dict]:
    cat = json.loads((library_root(root) / "catalog.json").read_text())
    out = {}
    for a in cat["assets"]:
        a = dict(a)
        asset_path = (library_root(root) / a["path"]).resolve()
        if not asset_path.is_relative_to(library_root(root).resolve()):
            raise ValueError("Audio catalog path escapes its library")
        a["abs_path"] = str(asset_path)
        a["origin"] = "library"
        out[a["id"]] = a
    for a in load_packs(root):
        out[a["id"]] = a
    return out


def load_packs(root: Path) -> list[dict]:
    packs = root / "sfx-packs"
    items = []
    if not packs.exists():
        return items
    for pack in sorted(p for p in packs.iterdir() if p.is_dir()):
        lic = next((f for f in pack.iterdir() if f.name.lower().startswith(("license", "readme"))), None)
        if lic is None:
            continue  # no license file, not usable
        for f in sorted(pack.rglob("*")):
            if f.suffix.lower() in AUDIO_EXT:
                words = re.sub(r"[_\-.]+", " ", f.stem).lower()
                items.append({
                    "id": f"pack-{pack.name}-{hashlib.md5(str(f.relative_to(pack)).encode()).hexdigest()[:8]}",
                    "title": f.stem, "kind": "sfx", "category": f.parent.name.lower(),
                    "tags": words.split(), "abs_path": str(f), "origin": "pack", "duration": None,
                    "license": {"id": f"pack:{pack.name}", "attribution": f"{pack.name} ({lic.name})",
                                "attribution_required": True},
                })
    return items


def compact_index(catalog: dict[str, dict]) -> str:
    """One line per usable asset for the director prompt."""
    lines = []
    for a in catalog.values():
        if a.get("kind") not in ("sfx", "transition", "stinger", "music"):
            continue
        if a.get("category") in ("ui-feedback", "digital-game", "8bit", "ui-transition", "slime-squish",
                                 "comedy", "comedy-boing", "comedy-squeak", "comedy-percussion", "bubble-pop"):
            continue  # not period/horror appropriate
        dur = a.get("duration")
        tags = ",".join(t for t in a.get("tags", []) if t.isascii())[:60]
        lines.append(f"{a['id']} | {a['kind']} | {a.get('category', '')} | {tags} | "
                     f"{dur:.1f}s" if dur else f"{a['id']} | {a['kind']} | {a.get('category', '')} | {tags} | ?")
    return "\n".join(sorted(lines))


def _cache(root: Path) -> Path:
    d = root / "sfx-cache" / "openverse"
    d.mkdir(parents=True, exist_ok=True)
    return d


def openverse_fetch(root: Path, query: str, min_dur: float = 0.0, max_dur: float = 600.0) -> dict | None:
    """Search Openverse and download the best usable match. Cached by query."""
    cache = _cache(root)
    key = hashlib.md5(f"{query}|{min_dur}|{max_dur}".encode()).hexdigest()[:12]
    meta_path = cache / f"q-{key}.json"
    if meta_path.exists():
        meta = json.loads(meta_path.read_text())
        return meta if meta and Path(meta["abs_path"]).exists() else None
    params = urllib.parse.urlencode({"q": query, "license_type": "commercial,modification", "page_size": 20})
    req = urllib.request.Request(f"{OV_API}?{params}", headers={"User-Agent": UA})
    try:
        data = json.loads(urllib.request.urlopen(req, timeout=30).read())
    except Exception as exc:
        print(f"[openverse] search failed for {query!r}: {exc}", flush=True)
        return None
    best = None
    for r in data.get("results", []):
        lic = (r.get("license") or "").lower()
        dur = (r.get("duration") or 0) / 1000.0
        if lic not in OK_LICENSES or r.get("category") == "music" and min_dur < 20:
            continue
        if not (min_dur <= dur <= max_dur) or not r.get("url"):
            continue
        best = r
        break
    if best is None:
        meta_path.write_text("null")
        return None
    ext = ".mp3" if "mp3" in (best.get("filetype") or "mp3") else "." + best.get("filetype", "mp3")
    f = cache / f"{best['id']}{ext}"
    if not f.exists():
        req = urllib.request.Request(best["url"], headers={"User-Agent": UA})
        try:
            f.write_bytes(urllib.request.urlopen(req, timeout=60).read())
        except Exception as exc:
            print(f"[openverse] download failed {best['url']}: {exc}", flush=True)
            return None
        time.sleep(0.5)
    lic = OK_LICENSES[best["license"].lower()]
    ver = best.get("license_version") or ""
    meta = {
        "id": f"ov-{best['id']}", "title": best.get("title", "")[:120], "kind": "sfx", "origin": "openverse",
        "query": query, "abs_path": str(f), "duration": (best.get("duration") or 0) / 1000.0,
        "source_url": best.get("foreign_landing_url"), "creator": best.get("creator"),
        "sha256": hashlib.sha256(f.read_bytes()).hexdigest(),
        "license": {"id": f"{lic} {ver}".strip(), "url": best.get("license_url"),
                    "attribution_required": lic == "CC-BY",
                    "attribution": f"\"{best.get('title', '')[:80]}\" by {best.get('creator') or 'unknown'} "
                                   f"({lic} {ver}, via {best.get('source')}) {best.get('foreign_landing_url') or ''}".strip()},
        "checked_at": time.strftime("%Y-%m-%d"),
    }
    meta_path.write_text(json.dumps(meta, indent=1))
    return meta


def resolve(root: Path, catalog: dict[str, dict], ref: dict, kind: str) -> dict | None:
    """ref has either {"id": ...} (library/pack) or {"search": "..."} (Openverse)."""
    if ref.get("id") and ref["id"] in catalog:
        return catalog[ref["id"]]
    if ref.get("id", "").startswith("ov-"):
        for m in _cache(root).glob("q-*.json"):
            meta = json.loads(m.read_text())
            if meta and meta["id"] == ref["id"]:
                return meta
    q = ref.get("search")
    if q:
        from .studio_control import settings
        if not settings(root).get("audio_online", False):
            return None  # owner rule: only libraries installed on the server
        lo, hi = (20.0, 900.0) if kind == "bed" else (0.2, 40.0)
        return openverse_fetch(root, q, lo, hi)
    q = ref.get("earshot")
    if q and shutil.which("earshot"):
        cache = root / "sfx-cache" / "earshot"
        cache.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(q.strip().lower().encode()).hexdigest()[:16]
        out = cache / f"{key}.wav"
        if not out.exists():
            try:
                subprocess.run([shutil.which("earshot"), "make", q, "-o", str(out)],
                               check=True, timeout=120, stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE)
            except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
                return None
        return {"id": f"earshot-{key}", "title": q[:120], "kind": "sfx", "origin": "earshot",
                "query": q, "abs_path": str(out), "duration": None,
                "license": {"id": EARSHOT_LICENSE, "attribution_required": True,
                            "attribution": f"Generated with earshot: {q} (Leon Linx, MIT)"}}
    return None
