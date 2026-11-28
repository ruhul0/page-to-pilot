"""Pilot-first series: planning, translation brief, script edit/audit gates, approval, continuation."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from autopipeline import studio_series as series
from autopipeline.studio_auth import Auth
from autopipeline.studio_store import Store, save_profile

FIXTURE = Path(__file__).parent / "fixtures" / "series_story.json"


class SeriesTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / "production").mkdir()
        (self.root / "production/DIRECTION.md").write_text("Direction rules.")
        book = self.root / "books/tale"
        book.mkdir(parents=True)
        for n in range(1, 7):
            (book / f"story_{n:02d}.txt").write_text(f"গল্প {n} " + "অন্ধকার রাত। " * 60)
        (book / "book.json").write_text(json.dumps({"title": "Bangla Tales"}))
        Store.prepare_key(self.root)
        self.channel = save_profile(self.root, {"kind": "channel", "name": "Beyond The Pages", "min_minutes": 2, "max_minutes": 8})
        Auth(self.root).manage({"id": 0, "role": "admin"}, {"action": "create", "username": "owner", "password": "a-long-test-password", "role": "admin"})
        self.admin = Auth(self.root).users()[0]
        self.prompts = []

        def fake_adapt(root, source_path, ep_dir, number, minutes, previous_path, attempts=3, brief=None):
            self.prompts.append(brief)
            story = json.loads(FIXTURE.read_text())
            story["localization"] = {"source_language": "Bengali", "names": {"তারানাথ": "Eli"}, "places": {"কলকাতা": "St. Louis"}}
            (Path(ep_dir) / "story.json").write_text(json.dumps(story))
            return Path(ep_dir) / "story.json"

        self.adapt = mock.patch("autopipeline.adapt.adapt", fake_adapt)
        self.adapt.start()
        self.addCleanup(self.adapt.stop)
        self.addCleanup(shutil.rmtree, self.root, True)

    def plan(self, **extra):
        data = {"id": "tale", "episodes": 3, "min_minutes": 3, "max_minutes": 6, "target_minutes": 5,
                "source_language": "Bengali", "names": "localize", "setting": "Ozarks, 1932"} | extra
        return series.save_plan(self.root, data)

    def reviewer(self, verdict="pass", score=9.0):
        return mock.patch("autopipeline.supervisor.ask_reviewer",
                          return_value=({"score": score, "verdict": verdict, "summary": "ok",
                                         "notes": [{"seg": 2, "area": "translation", "problem": "p", "fix": "f"}]}, "claude-cli"))

    def test_ranges(self):
        self.assertEqual(series.split_ranges(10, 3), [(1, 3), (4, 6), (7, 10)])
        self.assertEqual(series.parse_ranges("1-2, 3 ,4-6", 6, 3), [(1, 2), (3, 3), (4, 6)])
        with self.assertRaises(ValueError):
            series.parse_ranges("1-2, 3-9", 6, 2)
        with self.assertRaises(ValueError):
            series.parse_ranges("1-2", 6, 2)

    def test_plan_writes_only_the_pilot_with_translation_brief(self):
        self.plan()
        plan = series.load_plan(self.root, "tale")
        self.assertEqual([r["episode"] for r in plan["episodes"]], ["story-01", None, None])
        self.assertEqual(len(list((self.root / "production").glob("story-*"))), 1)
        state = json.loads((self.root / "production/story-01/state.json").read_text())
        self.assertEqual(state, {"status": "skipped", "draft": True})
        brief = self.prompts[0]
        self.assertIn("written in Bengali", brief)
        self.assertIn("natural, idiomatic spoken English", brief)
        self.assertIn("Ozarks, 1932", brief)
        self.assertIn("episode 1 of 3", brief)

    def test_plan_rejects_oversized_range_up_front(self):
        (self.root / "books/tale/story_03.txt").write_text("ক" * 40000)
        with self.assertRaises(ValueError):
            self.plan()
        self.assertFalse((self.root / "books/tale/series.json").exists())
        self.assertEqual(list((self.root / "production").glob("story-*")), [])

    def test_plan_respects_channel_bounds(self):
        with self.assertRaises(ValueError):
            self.plan(max_minutes=9)
        with self.assertRaises(ValueError):
            self.plan(target_minutes=7)

    def test_build_requires_current_passing_script_audit(self):
        self.plan()
        with self.assertRaises(ValueError):
            series.require_script_audit(self.root, "story-01")
        with self.reviewer("fix", 6.5):
            series.audit_script(self.root, "story-01")
        with self.assertRaises(ValueError):
            series.require_script_audit(self.root, "story-01")
        series.require_script_audit(self.root, "story-01", override=True)
        self.assertEqual(series.load_plan(self.root, "tale")["stage"], "pilot_review")

    def test_script_edit_validates_and_invalidates_audit(self):
        self.plan()
        ep = self.root / "production/story-01"
        with self.reviewer():
            series.audit_script(self.root, "story-01")
        self.assertTrue(series.latest_script_audit(ep)["current"])
        version = series.script_hash(ep)
        with self.assertRaises(ValueError):
            series.save_script(self.root, {"id": "story-01", "version": version, "lines": [{"i": 1, "directed": "[bogus] hi"}]})
        series.save_script(self.root, {"id": "story-01", "version": version, "lines": [{"i": 1, "directed": "Well now [sigh] listen close."}]})
        seg = json.loads((ep / "story.json").read_text())["segments"][1]
        self.assertEqual(seg["text"], "Well now listen close.")
        with self.assertRaises(ValueError):
            series.save_script(self.root, {"id": "story-01", "version": series.script_hash(ep), "lines": [{"i": 2, "directed": "Hm.", "emotion": "bored"}]})
        series.save_script(self.root, {"id": "story-01", "version": series.script_hash(ep), "lines": [{"i": 1, "directed": "Well now [sigh] listen close.", "emotion": "grave"}]})
        self.assertEqual(json.loads((ep / "story.json").read_text())["segments"][1]["emotion"], "grave")
        self.assertFalse(series.latest_script_audit(ep)["current"])
        with self.assertRaises(ValueError):
            series.save_script(self.root, {"id": "story-01", "version": version, "lines": [{"i": 1, "directed": "again"}]})

    def test_rest_waits_for_approval_then_chains_with_bible(self):
        self.plan()
        with self.assertRaises(ValueError):
            series.continue_series(self.root, {"id": "tale"}, self.admin["id"])
        with self.assertRaises(ValueError):
            series.approve(self.root, {"id": "tale"}, self.admin["id"])
        (self.root / "production/story-01/episode.mp4").write_bytes(b"0")
        series.approve(self.root, {"id": "tale"}, self.admin["id"])
        self.assertEqual(series.load_plan(self.root, "tale")["bible"]["names"], {"তারানাথ": "Eli"})
        with self.reviewer():
            msg = series.continue_series(self.root, {"id": "tale"}, self.admin["id"])
        self.assertIn("1 still to queue", msg)
        self.assertIn("SERIES BIBLE", self.prompts[-1])
        state = json.loads((self.root / "production/story-02/state.json").read_text())
        self.assertEqual(state["status"], "queued")
        jobs = [json.loads(p.read_text()) for p in (self.root / "state/studio/jobs").glob("*.json")]
        self.assertEqual([(j["action"], j["data"]["step"]) for j in jobs], [("series_continue", 3)])
        with self.reviewer():
            series.continue_series(self.root, {"id": "tale"}, self.admin["id"])
        self.assertEqual(series.load_plan(self.root, "tale")["stage"], "complete")

    def test_write_all_drafts_then_build_rest_queues_them(self):
        self.plan()
        with self.reviewer():
            msg = series.write_all(self.root, {"id": "tale"}, self.admin["id"])
        self.assertIn("1 still to write", msg)
        self.assertEqual(json.loads((self.root / "production/story-02/state.json").read_text()), {"status": "skipped", "draft": True})
        self.assertTrue(series.latest_script_audit(self.root / "production/story-02")["current"])
        jobs = [json.loads(p.read_text()) for p in (self.root / "state/studio/jobs").glob("*.json")]
        self.assertEqual([(j["action"], j["data"]["step"]) for j in jobs], [("series_write_all", 3)])
        with self.reviewer():
            series.write_all(self.root, {"id": "tale"}, self.admin["id"])
        self.assertEqual(len(list((self.root / "production").glob("story-*"))), 3)
        (self.root / "production/story-01/episode.mp4").write_bytes(b"0")
        series.approve(self.root, {"id": "tale"}, self.admin["id"])
        written = len(self.prompts)
        with mock.patch("autopipeline.supervisor.ask_reviewer", side_effect=AssertionError("re-audited")):
            series.continue_series(self.root, {"id": "tale"}, self.admin["id"])
            series.continue_series(self.root, {"id": "tale"}, self.admin["id"])
        self.assertEqual(len(self.prompts), written)  # drafts reused, not rewritten
        for ep in ("story-02", "story-03"):
            self.assertEqual(json.loads((self.root / f"production/{ep}/state.json").read_text())["status"], "queued")
        self.assertEqual(json.loads((self.root / "production/story-01/state.json").read_text())["status"], "skipped")
        self.assertEqual(series.load_plan(self.root, "tale")["stage"], "complete")

    def test_structured_edit_adds_moves_deletes_and_directs(self):
        self.plan()
        ep = self.root / "production/story-01"
        old = json.loads((ep / "story.json").read_text())["segments"]
        items = [{"src": 1}, {"src": 0, "pose": "recoil", "intensity": 0.9, "shot": "closeup", "sfx": "thunder"},
                 {"src": None, "role": "clara", "emotion": "fearful", "directed": "[gasp] Who is at the door?"}]
        items += [{"src": i} for i in range(3, len(old))]  # line 2 deleted
        series.save_script(self.root, {"id": "story-01", "version": series.script_hash(ep), "segments": items})
        new = json.loads((ep / "story.json").read_text())["segments"]
        self.assertEqual(len(new), len(old))
        self.assertEqual(new[0]["text"], old[1]["text"])
        self.assertEqual((new[1]["intensity"], new[1]["sfx"], new[1]["stage"]["shot"]), (0.9, "thunder", "closeup"))
        speaker = next(a for a in new[1]["stage"]["actors"] if a["role"] == new[1]["role"])
        self.assertEqual(speaker["pose"], "recoil")
        self.assertEqual((new[2]["role"], new[2]["text"]), ("clara", "Who is at the door?"))
        self.assertIn("clara", [a["role"] for a in new[2]["stage"]["actors"]])
        self.assertLessEqual(len(new[2]["stage"]["actors"]), 3)
        for bad in ([{"src": 0}, {"src": 0}], [{"src": None, "role": "dragon", "directed": "Roar now."}],
                    [{"src": 0, "pose": "fly"}], [{"src": 0, "intensity": 2}]):
            with self.assertRaises(ValueError):
                series.save_script(self.root, {"id": "story-01", "version": series.script_hash(ep), "segments": bad})

    def test_editor_roles_match_voice_profiles(self):
        try:
            from autopipeline.voices import VOICE_PROFILES
        except ImportError:
            self.skipTest("voice engine dependencies not installed")
        self.assertEqual(series.ROLES, set(VOICE_PROFILES))

    def test_replan_archives_unbuilt_pilot_and_is_blocked_after_approval(self):
        self.plan()
        self.plan(episodes=2)
        old = json.loads((self.root / "production/story-01/state.json").read_text())
        self.assertTrue(old["archived"])
        self.assertEqual(series.load_plan(self.root, "tale")["pilot"], "story-02")
        (self.root / "production/story-02/episode.mp4").write_bytes(b"0")
        series.approve(self.root, {"id": "tale"}, self.admin["id"])
        with self.assertRaises(ValueError):
            self.plan()


if __name__ == "__main__":
    unittest.main()
