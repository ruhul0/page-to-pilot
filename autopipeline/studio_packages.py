"""Install instruction/resource packages without executing repository code."""

import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlparse

from .studio_store import Store, new_id


def github_url(value):
    p = urlparse(str(value))
    if p.scheme != "https" or p.hostname != "github.com" or p.username or p.password or p.query or p.fragment:
        raise ValueError("Use an HTTPS github.com repository URL")
    match = re.fullmatch(r"/([a-zA-Z0-9_.-]+)/([a-zA-Z0-9_.-]+?)(?:\.git)?/?", p.path)
    if not match or match[1] in {".", ".."} or match[2] in {".", ".."}:
        raise ValueError("Use https://github.com/owner/repository")
    return f"https://github.com/{match[1]}/{match[2]}.git"


def contained(base, relative):
    path = (base / relative).resolve()
    if not path.is_relative_to(base.resolve()) or path.is_symlink():
        raise ValueError("Package files must stay inside their repository")
    return path


def save_skill(root, data):
    name = str(data.get("name", "")).strip()
    text = data.get("text", "")
    if not 2 <= len(name) <= 100 or not isinstance(text, str) or not 20 <= len(text) <= 50000:
        raise ValueError("Provide a skill name and 20–50,000 characters of instructions")
    store = Store(root)
    ident = data.get("id") or new_id("skill")
    old = store.get("skills", ident, {})
    return store.put(
        "skills",
        ident,
        old
        | {
            "name": name,
            "text": text,
            "enabled": bool(data.get("enabled", True)),
            "origin": old.get("origin", "Studio"),
        },
        data.get("version"),
    )


def check_catalog(base):
    import json

    catalog = json.loads((base / "catalog.json").read_text())
    assets = catalog.get("assets")
    if not isinstance(assets, list) or not assets or len(assets) > 20000:
        raise ValueError("Library needs a catalog.json containing 1–20,000 assets")
    seen = set()
    for asset in assets:
        if not isinstance(asset, dict):
            raise ValueError("Every catalog asset must be an object")
        ident = asset.get("id")
        if not isinstance(ident, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", ident) or ident in seen:
            raise ValueError("Audio asset IDs must be unique letters, numbers, hyphens or underscores")
        seen.add(ident)
        if asset.get("kind") not in {"sfx", "music", "transition", "stinger"}:
            raise ValueError("Every audio asset needs a supported kind: sfx, music, transition or stinger")
        tags = asset.get("tags", [])
        if not isinstance(tags, list) or len(tags) > 100 or any(not isinstance(t, str) for t in tags):
            raise ValueError("Asset tags must be a list of strings")
        duration = asset.get("duration")
        if duration is not None and (
            isinstance(duration, bool) or not isinstance(duration, (int, float)) or not 0 < duration <= 36000
        ):
            raise ValueError("Asset duration must be a positive number of seconds")
        rel = asset.get("path")
        if not isinstance(rel, str) or Path(rel).is_absolute():
            raise ValueError("Every asset needs an ID and relative path")
        file = contained(base, rel)
        if not file.is_file() or file.suffix.lower() not in {".wav", ".ogg", ".mp3", ".flac", ".m4a"}:
            raise ValueError("An audio asset is missing or unsupported: " + rel[:100])
        license_info = asset.get("license")
        if not isinstance(license_info, dict) or not isinstance(license_info.get("id"), str):
            raise ValueError("Every audio asset needs a license object containing its ID")
        if license_info.get("attribution_required") and not license_info.get("attribution"):
            raise ValueError("This audio license requires an attribution credit")
        with file.open("rb") as stream:
            is_lfs = stream.read(44).startswith(b"version https://git-lfs")
        if file.stat().st_size < 200 or is_lfs:
            raise ValueError("Library contains an empty or unavailable LFS asset")
    return len(assets)


def install(root, data):
    import os

    root = Path(root)
    kind = data.get("kind", "skills")
    if kind not in {"skills", "libraries"}:
        raise ValueError("Choose skills or an audio library")
    if data.get("license_confirmed") is not True:
        raise ValueError("Confirm the package license before installing")
    url = github_url(data.get("url"))
    ident = new_id("package")
    dest = root / "state/studio/packages" / ident
    source = dest / "source"
    dest.mkdir(parents=True)
    store = Store(root)
    created = []
    env = dict(os.environ, GIT_LFS_SKIP_SMUDGE="1", GIT_TERMINAL_PROMPT="0")
    try:
        result = subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "protocol.file.allow=never",
                "clone",
                "--depth",
                "1",
                "--",
                url,
                str(source),
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=240,
            check=False,
        )
        if result.returncode:
            raise ValueError("Repository could not be cloned. Check its URL and public access.")
        size = sum(p.stat().st_size for p in source.rglob("*") if p.is_file() and not p.is_symlink())
        if size > 1024 * 1024 * 1024:
            raise ValueError("Package exceeds the 1 GB limit")
        commit = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
        if kind == "skills":
            chosen = data.get("path", "").strip()
            paths = [contained(source, chosen)] if chosen else sorted(source.rglob("SKILL.md"))[:40]
            if not paths:
                raise ValueError("No SKILL.md found. Specify the path to a Markdown instruction file.")
            for file in paths:
                file = contained(source, str(file.relative_to(source)))
                if file.suffix.lower() != ".md" or not file.is_file() or file.stat().st_size > 100000:
                    raise ValueError("Skills must be Markdown files under 100 KB")
                text = file.read_text()
                name = file.parent.name if file.name == "SKILL.md" else file.stem
                skill_id = new_id("skill")
                created.append(skill_id)
                store.put(
                    "skills",
                    skill_id,
                    {
                        "name": name,
                        "text": text[:50000],
                        "origin": url,
                        "commit": commit,
                        "package": ident,
                        "enabled": True,
                        "base_rel": str(file.parent.relative_to(root)),
                    },
                )
            return f"Installed {len(paths)} instruction skill(s). Assign them to a production role."
        chosen = data.get("path", "").strip()
        if chosen:
            base = contained(source, chosen)
        else:
            catalogs = sorted(source.rglob("catalog.json"))
            if len(catalogs) != 1:
                raise ValueError("Specify the folder containing the audio library's catalog.json")
            base = catalogs[0].parent
        count = check_catalog(base)
        store.put(
            "libraries",
            ident,
            {
                "name": str(data.get("name") or url.rsplit("/", 1)[-1].removesuffix(".git"))[:100],
                "origin": url,
                "commit": commit,
                "assets": count,
                "base_rel": str(base.relative_to(root)),
                "enabled": True,
            },
        )
        return f"Installed and validated {count} audio assets. Select this library in AI & direction."
    except Exception:
        for skill_id in created:
            store.remove("skills", skill_id)
        shutil.rmtree(dest, ignore_errors=True)
        raise


def remove(root, data):
    store = Store(root)
    kind, ident = data.get("kind"), data.get("id")
    if kind not in {"skills", "libraries"} or not isinstance(ident, str):
        raise ValueError("Choose an installed skill or library")
    row = store.get(kind, ident)
    if not row:
        raise ValueError("Package not found")
    for role in store.all("roles"):
        if ident in role.get("skills", []):
            raise ValueError("Remove this skill from its assigned roles first")
    from .studio_control import settings

    if kind == "libraries" and settings(root).get("audio_library") == ident:
        raise ValueError("Select another audio library before removing this one")
    store.remove(kind, ident)
    # Remove a repository checkout only after its last skill/library is unregistered.
    package = row.get("package", ident)
    used = any(x.get("package", x["id"]) == package for k in ("skills", "libraries") for x in store.all(k))
    if not used and re.fullmatch(r"package-[a-f0-9]{12}", package):
        shutil.rmtree(Path(root) / "state/studio/packages" / package, ignore_errors=True)
    return "Package removed"
