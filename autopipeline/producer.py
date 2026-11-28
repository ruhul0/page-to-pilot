import argparse
from contextlib import ExitStack
import fcntl
import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from .config import Config
from .queue import Queue
from .telegram import Telegram


def available_memory_mb() -> int:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except OSError:
        return 8192
    return 8192


def load_producer_settings(root: Path) -> dict:
    path = root / "production" / "producer.json"
    defaults = {
        "max_pending_reviews": 2,
        "min_available_ram_mb": 3200,
        "torch_threads": 4,
        "voice_engine": "nano",
    }
    if path.exists():
        try:
            defaults.update(json.loads(path.read_text()))
        except Exception:
            pass
    return defaults


def pending_review_count(queue: Queue) -> int:
    row = queue.db.execute(
        # 'rejected' still blocks: the next story starts only after someone in the group approves
        "SELECT COUNT(*) AS n FROM jobs WHERE state IN ('new', 'sending', 'review', 'review_uncertain', 'rejected')"
    ).fetchone()
    return int(row["n"])


def next_episode_dir(root: Path) -> Path | None:
    prod = root / "production"
    if not prod.exists():
        return None
    for ep_dir in sorted(prod.iterdir()):
        if not ep_dir.is_dir() or not ep_dir.name.startswith("story-"):
            continue
        if not (ep_dir / "story.json").exists():
            continue
        state_path = ep_dir / "state.json"
        if state_path.exists():
            try:
                st = json.loads(state_path.read_text())
                if st.get("status") in ("enqueued", "done", "skipped", "blocked"):
                    continue
                if st.get("status") == "failed" and int(st.get("attempts", 1)) >= 3:
                    continue
            except Exception:
                pass
        return ep_dir
    return None


FEEDBACK_QUIET_S = 180


def _sentence(txt: str) -> str:
    t = " ".join(txt.split()).lower().strip(" .")
    t = t.replace(" i ", " I ").replace(" i'", " I'")
    return t[:1].upper() + t[1:] if t else t


def ensure_title_segment(ep_dir: Path) -> None:
    """Spoken hook title card (from rocketmandrey/stickman-director): the cover opens the episode while the
    narrator reads the hook aloud."""
    path = ep_dir / "story.json"
    story = json.loads(path.read_text())
    hook = story.get("hook") or {}
    if not hook.get("payoff") or (story["segments"] and story["segments"][0].get("scene") == "title"):
        return
    setup, payoff = _sentence(hook.get("setup", "")), _sentence(hook["payoff"])
    text = f"{setup}... {payoff[:1].lower() + payoff[1:]}?" if setup else payoff
    text = text.rstrip("?") + ("?" if hook["payoff"].strip().endswith("?") else ".")
    story["segments"].insert(0, {
        "role": "eli", "emotion": "grave", "intensity": 0.75, "scene": "title", "mood": "warm", "sfx": "none",
        "text": text, "directed": "[dramatic] " + text, "title_card": True,
        "stage": {"shot": "wide", "focus": "eli", "actors": [], "transition": "cut"},
    })
    path.write_text(json.dumps(story, indent=2, ensure_ascii=False))
    print(f"{ep_dir.name}: title card line added: {text}", flush=True)


def pending_feedback(cfg, queue):
    """(job, notes, path) for the oldest episode with unapplied owner feedback, once the owner has gone quiet."""
    fdir = cfg.state / "feedback"
    if not fdir.exists():
        return None
    for f in sorted(fdir.glob("*.json"), key=lambda p: p.stat().st_mtime):
        notes = json.loads(f.read_text())
        todo = [n for n in notes if not n.get("applied")]
        if not todo or time.time() - max(n["at"] for n in todo) < FEEDBACK_QUIET_S:
            continue
        job = queue.get(f.stem)
        if job is None or job["state"] not in ("review", "rejected"):
            continue
        return job, todo, f
    return None


def produce_one(root: Path, force: bool = False, episode: str | None = None) -> bool:
    with ExitStack() as resources:
        cfg = Config.load(root)
        cfg.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_file = resources.enter_context((cfg.state / "producer.lock").open("w"))
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Producer already running; skipping.", flush=True)
            return False

        settings = load_producer_settings(root)
        queue = Queue(cfg)
        resources.callback(queue.db.close)
        if settings.get("paused", False) and episode is None:
            print("Production paused in Studio.", flush=True)
            return False
        if episode is None:
            from .provider_limits import active
            limit = active(root).get("agy", {})
            if float(limit.get("until", 0) or 0) > time.time():
                print("Antigravity quota reached; automatic production waits for the recorded reset.", flush=True)
                return False
        if episode is None and any(
            json.loads(p.read_text()).get("status") == "audit_hold"
            for p in (root / "production").glob("story-*/state.json")
        ):
            print("An episode is held for quality; resolve it in Studio before continuing.", flush=True)
            return False

        feedback = pending_feedback(cfg, queue)
        owner_notes, old_job = None, None
        if feedback:
            old_job, todo, fb_path = feedback
            owner_notes = [n["text"] for n in todo]
            ep_name = json.loads(old_job["metadata"]).get("episode")
            print(f"=== Owner feedback for {ep_name}: {len(owner_notes)} note(s) ===", flush=True)
        elif not force and episode is None:
            pending = pending_review_count(queue)
            if pending >= int(settings["max_pending_reviews"]):
                print(f"Queue already has {pending} pending review(s); waiting for user approval/rejection.", flush=True)
                return False

        avail_mb = available_memory_mb()
        if avail_mb < int(settings["min_available_ram_mb"]):
            print(f"Available RAM ({avail_mb} MB) below safety floor ({settings['min_available_ram_mb']} MB); deferring.", flush=True)
            return False

        if episode is not None:
            from .studio_control import safe_child
            ep_dir = safe_child(root / "production", episode)
        else:
            ep_dir = (root / "production" / ep_name) if owner_notes else next_episode_dir(root)
        if ep_dir is None:
            print("No unproduced stories remaining in production/.", flush=True)
            return False

        story = json.loads((ep_dir / "story.json").read_text())
        state_path = ep_dir / "state.json"
        try:
            carried = int(json.loads(state_path.read_text()).get("attempts", 0)) if state_path.exists() else 0
        except Exception:
            carried = 0
        state_path.write_text(json.dumps({
            "status": "producing",
            "attempts": carried,
            "started_at": datetime.now(timezone.utc).isoformat(),
        }, indent=2))

        env = os.environ.copy()
        tools_dir = str(root / "tools")
        env["PATH"] = f"{tools_dir}:{env.get('PATH', '')}"
        threads = str(settings["torch_threads"])
        env["OMP_NUM_THREADS"] = threads
        env["TORCH_NUM_THREADS"] = threads
        env["BTP_LOOK"] = str(settings.get("look", "a4"))

        voice_py = str(root / ".voice-venv" / "bin" / "python")
        app_py = str(root / ".venv" / "bin" / "python")

        try:
            print(f"=== Producing {ep_dir.name}: {story['title']} ===", flush=True)
            def run(py, *mod_args, nice=True):
                cmd = (["nice", "-n", "15"] if nice else []) + [py, "-m", *mod_args]
                subprocess.run(cmd, cwd=str(root), env=env, check=True)

            R, E = ["--root", str(root)], ["--episode-dir", str(ep_dir)]
            engine = ["--engine", str(settings.get("voice_engine", "nano"))]
            from autopipeline.validate import validate as _validate
            from autopipeline.supervisor import fix_validation
            errs, _ = _validate(ep_dir)
            if errs:
                print(f"{ep_dir.name}: {len(errs)} checker error(s); asking agy to repair", flush=True)
                errs = fix_validation(root, ep_dir, errs)
            if errs:
                state_path.write_text(json.dumps({"status": "blocked", "errors": errs[:20],
                                                  "at": datetime.now(timezone.utc).isoformat()}, indent=2))
                Telegram(cfg, queue=queue).message(
                    f"Beyond the Pages: {ep_dir.name} is parked; its script still breaks {len(errs)} rule(s) after an "
                    f"automatic repair. First: {errs[0]}. It will be skipped until the script is fixed.")
                return False
            for f in ("sound_notes.json", "review.json"):
                (ep_dir / f).unlink(missing_ok=True)
            if owner_notes:
                # Claude audits the episode against this feedback first; agy then implements Claude's fixes.
                (ep_dir / "owner_notes.json").write_text(json.dumps(owner_notes, indent=1, ensure_ascii=False))
            if settings.get("title_card", False):
                ensure_title_segment(ep_dir)
            else:  # owner: no static title card; the hook overlays the opening action instead
                st_path = ep_dir / "story.json"
                st_story = json.loads(st_path.read_text())
                if st_story["segments"] and st_story["segments"][0].get("scene") == "title":
                    st_story["segments"].pop(0)
                    st_path.write_text(json.dumps(st_story, indent=2, ensure_ascii=False))
                    print(f"{ep_dir.name}: removed static title card", flush=True)

            def build(voices=True, sound=True):
                if not voices:
                    # Staging-only revisions must reach the timeline consumed by the renderer.
                    fresh = json.loads((ep_dir / "story.json").read_text())
                    tl = json.loads((ep_dir / "timeline.json").read_text())
                    if len(fresh["segments"]) != len(tl["segments"]):
                        voices = True
                    else:
                        for authored, timed in zip(fresh["segments"], tl["segments"]):
                            timed.update(authored)
                        (ep_dir / "timeline.json").write_text(json.dumps(tl, indent=2))
                if voices:
                    run(voice_py, "autopipeline.voices", *R, *E, *engine)
                    run(voice_py, "autopipeline.align", *R, *E)
                    # audio join check: re-voice clipped lines once
                    run(voice_py, "autopipeline.audio_check", *R, *E)
                    issues = json.loads((ep_dir / "audio_check.json").read_text())
                    bad = {x["seg"] for x in issues if x["kind"] in ("clipped_tail", "clipped_onset", "too_short", "low_asr")}
                    if bad:
                        tl = json.loads((ep_dir / "timeline.json").read_text())
                        for sg in tl["segments"]:
                            if sg["index"] in bad:
                                clip = ep_dir / sg["clip"]
                                clip.unlink(missing_ok=True)
                                clip.with_suffix(".json").unlink(missing_ok=True)
                        print(f"Re-voicing {len(bad)} clipped line(s): {sorted(bad)}", flush=True)
                        run(voice_py, "autopipeline.voices", *R, *E, *engine)
                        run(voice_py, "autopipeline.align", *R, *E)
                        run(voice_py, "autopipeline.audio_check", *R, *E)
                    remaining = json.loads((ep_dir / "audio_check.json").read_text())
                    low_match = [x for x in remaining if x["kind"] == "low_asr"]
                    if low_match:
                        raise ValueError(f"Voice did not match script after retry: segments {[x['seg'] for x in low_match]}")
                    # cover / title card (reviewed, best of up to 3)
                    try:
                        from autopipeline.supervisor import make_cover
                        make_cover(root, ep_dir, env=env)
                    except Exception as exc:
                        print(f"Cover step failed ({type(exc).__name__}); title card falls back to the hook text.", flush=True)
                if sound and settings.get("sound_director", True):
                    (ep_dir / "sound_director_failed").unlink(missing_ok=True)
                    try:
                        run(app_py, "autopipeline.sound_director", *R, *E)
                    except subprocess.CalledProcessError:
                        print("Sound director failed; rendering a basic mix for review.", flush=True)
                        (ep_dir / "sound_script.json").unlink(missing_ok=True)
                        (ep_dir / "sound_director_failed").write_text("AI sound plan unavailable\n")
                run(app_py, "autopipeline.audio_mix", *R, *E)
                run(app_py, "autopipeline.render_chunks", *R, *E)

            build()
            review_summary = ""
            audit_passed = False
            if settings.get("supervisor", True):
                from autopipeline.supervisor import apply_rule_updates, engineer, review as sup_review, revise as sup_revise
                tg = Telegram(cfg, queue=queue)
                threshold = float(settings.get("send_threshold", 7.0))
                max_rounds = int(settings.get("max_audit_rounds", 3))
                if os.environ.get("BTP_AUDIT_ROUNDS") is not None:
                    max_rounds = max(1, min(3, int(os.environ["BTP_AUDIT_ROUNDS"])))
                unlimited = False
                stop_flag = ep_dir / "stop_fixing"
                best = None
                from autopipeline.quality_parts import ranges, passing, audio_technical_scores
                for rnd in range(1, max_rounds + 1):
                    if stop_flag.exists():
                        stop_flag.unlink(missing_ok=True)
                        review_summary = (review_summary or "") + " Stopped by the owner; waiting in Studio."
                        print("Owner stopped the fix loop; holding for review.", flush=True)
                        break
                    try:
                        verdict = sup_review(root, ep_dir, rnd, provider="agy")
                    except Exception as exc:
                        print(f"Audit round {rnd} failed ({type(exc).__name__}); holding for review.", flush=True)
                        review_summary = "Audit unavailable for this episode."
                        break
                    score = float(verdict.get("score", 0) or 0)
                    sc = verdict.get("scores", {})
                    notes = verdict.get("notes", [])
                    rules = verdict.get("rule_updates", [])
                    eng = verdict.get("engine_issues", [])
                    parts = ranges(json.loads((ep_dir / "timeline.json").read_text())["segments"])
                    audio_parts = audio_technical_scores(ep_dir)
                    video_parts = verdict.get("part_scores", [])
                    target_ready = (score >= 8.0 and passing(video_parts, parts, 8.0)
                                    and all(p["score"] >= 8.0 for p in audio_parts)
                                    and verdict.get("verdict") == "send")
                    floor_ready = (rnd >= max_rounds and score >= threshold
                                   and passing(video_parts, parts, threshold)
                                   and all(p["score"] >= threshold for p in audio_parts))
                    passed = False
                    if target_ready or floor_ready:
                        try:
                            final = sup_review(root, ep_dir, rnd, provider="claude")
                            score = float(final.get("score", 0) or 0)
                            verdict = final
                            notes = final.get("notes", [])
                            rules = final.get("rule_updates", [])
                            eng = final.get("engine_issues", [])
                            video_parts = final.get("part_scores", [])
                            target_ready = (score >= 8.0 and passing(video_parts, parts, 8.0)
                                            and all(p["score"] >= 8.0 for p in audio_parts)
                                            and final.get("verdict") == "send")
                            floor_ready = (rnd >= max_rounds and score >= threshold
                                           and passing(video_parts, parts, threshold)
                                           and all(p["score"] >= threshold for p in audio_parts))
                            passed = target_ready or floor_ready
                        except Exception as exc:
                            print(f"Claude final audit unavailable ({type(exc).__name__}); using the current Antigravity audit.", flush=True)
                            passed = target_ready or floor_ready
                    audit_passed = passed
                    if best is None or score > best[0]:
                        best = (score, rnd)
                    actions = []
                    if not passed and rnd < max_rounds:
                        applied = apply_rule_updates(root, rules)
                        if applied:
                            actions.append(f"{len(applied)} rule update(s)")
                        eng_report = engineer(root, ep_dir, eng, env=env) if eng else ""
                        if eng_report:
                            actions.append(eng_report)
                    text = (f"Audit {rnd}{'' if unlimited else '/' + str(max_rounds)}: {story['title'].split('|')[0].strip()}\n"
                            f"Score {score:.1f}/10 (picture {sc.get('picture', '?')}, acting {sc.get('acting', '?')}, "
                            f"sound {sc.get('sound', '?')}, captions {sc.get('captions', '?')}, story {sc.get('story', '?')}) "
                            f"by {verdict.get('reviewer')}\n\n{verdict.get('summary', '')}\n")
                    if passed:
                        text += "\nQuality target met, or 7/10 floor accepted after three rounds. Ready for owner review."
                    elif rnd < max_rounds:
                        text += (f"\nFixing: {len(notes)} note(s) for agy"
                                 + (f"; {'; '.join(actions)}" if actions else "") + ". Rebuilding and re-auditing.")
                    else:
                        text += "\nDid not reach near-perfect after the last round; holding this episode for changes in Studio."
                    try:
                        tg.message(text[:3900])
                    except Exception:
                        pass
                    review_summary = f"Audit {rnd}: {score:.1f}/10. " + verdict.get("summary", "")
                    if passed or rnd == max_rounds:
                        if not passed:
                            review_summary = f"NOT near-perfect after {rnd} audits (best {best[0]:.1f}/10). " + verdict.get("summary", "")
                        break
                    # agy fixes this episode; engine changes apply on the rebuild
                    rerun = {"voices": False, "sound": False}
                    if notes:
                        try:
                            rerun = sup_revise(root, ep_dir)
                        except Exception as exc:
                            print(f"agy revision failed ({type(exc).__name__})", flush=True)
                    needs_voice = bool(rerun.get("voices"))
                    build(voices=needs_voice, sound=bool(rerun.get("sound")) or needs_voice)

            (ep_dir / "keep_fixing").unlink(missing_ok=True)
            sound_packet = json.loads((ep_dir / "sound_packet.json").read_text()) if (ep_dir / "sound_packet.json").exists() else {}
            if sound_packet.get("fallback_used"):
                audit_passed = False
                review_summary += " AI sound plan was unavailable; the basic mix needs an audio review."
            if not audit_passed:
                state_path.write_text(json.dumps({"status": "audit_hold", "summary": review_summary,
                                                  "at": datetime.now(timezone.utc).isoformat()}, indent=2))
                print("Quality gate: episode held in Studio; not enqueued or sent.", flush=True)
                return False
            story = json.loads((ep_dir / "story.json").read_text())
            video_path = ep_dir / "episode.mp4"
            caption_path = ep_dir / "caption.txt"
            description = caption_path.read_text().strip() if caption_path.exists() else story.get("caption", "")
            credits_path = ep_dir / "credits.txt"
            if credits_path.exists() and credits_path.read_text().strip():
                description += "\n\n" + credits_path.read_text().strip()
            metadata = {
                "title": story["title"][:100],
                "description": description[:4500],
                "tags": story.get("tags", ["BeyondThePages", "SupernaturalStory", "AnimatedHorror", "Folklore"]),
                "episode": ep_dir.name,
                "supervisor": review_summary[:300],
                "cover": str(ep_dir / "cover.png") if (ep_dir / "cover.png").exists() else "",
            }
            if owner_notes:
                metadata["supervisor"] = ("Rebuilt from your feedback. " + review_summary)[:300]
            from .studio_pipelines import for_episode
            policy = for_episode(root, ep_dir.name)
            metadata["audit_passed"] = True
            metadata["audit_score"] = float(verdict.get("score", 0))
            if policy:
                metadata["posting_policy"] = policy
            job_id = queue.enqueue(video_path, metadata)
            if old_job is not None:
                queue.db.execute("UPDATE jobs SET state='superseded' WHERE id=? AND state IN ('review','rejected')",
                                 (old_job["id"],))
                queue.db.commit()
                notes = json.loads(fb_path.read_text())
                for n in notes:
                    n["applied"] = True
                fb_path.write_text(json.dumps(notes, indent=1, ensure_ascii=False))
            state_path.write_text(json.dumps({
                "status": "enqueued",
                "job_id": job_id,
                "completed_at": datetime.now(timezone.utc).isoformat(),
            }, indent=2))
            print(f"Enqueued {ep_dir.name} as review job {job_id}.", flush=True)
            return True
        except Exception as exc:
            try:
                prev_attempts = int(json.loads(state_path.read_text()).get("attempts", 0))
            except Exception:
                prev_attempts = 0
            state_path.write_text(json.dumps({
                "status": "failed",
                "attempts": prev_attempts + 1,
                "error": f"{type(exc).__name__}",
                "failed_at": datetime.now(timezone.utc).isoformat(),
            }, indent=2))
            try:
                Telegram(cfg, queue=queue).message(f"Producer failed on {ep_dir.name} ({type(exc).__name__}). Check {cfg.state / 'producer.log'}.")
            except Exception:
                pass
            raise


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Autonomous Beyond the Page episode producer")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--episode", help="Build a specific Studio episode")
    args = parser.parse_args()
    produce_one(args.root.resolve(), force=args.force, episode=args.episode)


if __name__ == "__main__":
    main()
