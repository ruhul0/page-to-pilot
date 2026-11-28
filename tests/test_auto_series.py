"""Automatic book pipeline: translate -> stories -> scripts (audit/fix loop) -> pilot -> approval -> all videos."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from autopipeline import studio_control as control
from autopipeline import studio_series as series
from autopipeline.studio_auth import Auth
from autopipeline.studio_store import Store, save_profile

FIXTURE = Path(__file__).parent / "fixtures" / "series_story.json"


class AutoSeriesTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / "production").mkdir()
        (self.root / "production/DIRECTION.md").write_text("Direction rules.")
        book = self.root / "books/tale"
        book.mkdir(parents=True)
        (book / "book.json").write_text(json.dumps({"title": "Bangla Tales"}))
        # two chapter files; the second holds two tales
        (book / "story_01.txt").write_text("\n\n".join(["প্রথম গল্প। " * 120] * 3))
        (book / "story_02.txt").write_text("\n\n".join(["দ্বিতীয় গল্প। " * 120] * 2 + ["তৃতীয় গল্প। " * 120] * 2))
        Store.prepare_key(self.root)
        save_profile(self.root, {"kind": "channel", "name": "Beyond The Pages", "min_minutes": 2, "max_minutes": 8})
        Auth(self.root).manage({"id": 0, "role": "admin"}, {"action": "create", "username": "owner", "password": "a-long-test-password", "role": "admin"})
        self.admin = Auth(self.root).users()[0]
        self.writes, self.prompts = [], []

        def fake_writer(prompt, role="writer"):
            self.prompts.append(prompt)
            n = prompt.count("\n[")  # numbered source paragraphs
            starts = [{"paragraph": 0, "title": "Opening Tale"}] if "begins a new chapter" in prompt else []
            if "তৃতীয়" in prompt:
                starts.append({"paragraph": n - 2, "title": "Third Tale"})
            paras = [("An English paragraph of the story that goes on for a while. " * 25).strip()] * n
            return "agy", json.dumps({"paragraphs": paras, "story_starts": starts})

        def fake_adapt(root, source_path, ep_dir, number, minutes, previous_path, attempts=3, brief=None):
            self.writes.append((Path(ep_dir).name, brief))
            story = json.loads(FIXTURE.read_text())
            story["localization"] = {"names": {"Kishori": "Jack"}, "places": {"Calcutta": "St. Louis"}}
            (Path(ep_dir) / "story.json").write_text(json.dumps(story) + " " * len(self.writes))  # new hash each write
            return Path(ep_dir) / "story.json"

        for target, fake in (("autopipeline.adapt.call_writer", fake_writer), ("autopipeline.adapt.adapt", fake_adapt)):
            patcher = mock.patch(target, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.verdicts = []

        def fake_review(prompt, add_dir, cwd):
            v = self.verdicts.pop(0) if self.verdicts else "pass"
            return {"score": 9.0 if v == "pass" else 7.0, "verdict": v, "summary": "s",
                    "notes": [] if v == "pass" else [{"seg": 1, "area": "drama", "problem": "p", "fix": "f"}]}, "claude-cli"

        patcher = mock.patch("autopipeline.supervisor.ask_reviewer", fake_review)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_jobs(self, role="studio", limit=50):
        for _ in range(limit):
            if not control.worker_once(self.root, role):
                return
        self.fail("jobs did not settle")

    def plan(self):
        return series.load_plan(self.root, "tale")

    def submit(self, action, data):
        u = self.admin
        return control.submit(self.root, action, data, actor={k: u[k] for k in ("id", "username", "role")})

    def fake_build(self, passed=True):
        def run(cmd, **kw):
            ep = self.root / "production" / cmd[cmd.index("--episode") + 1]
            (ep / "episode.mp4").write_bytes(b"0")
            (ep / "state.json").write_text(json.dumps({"status": "enqueued" if passed else "audit_hold"}))
            self.env = kw["env"]
            return mock.Mock(returncode=0)
        return mock.patch("autopipeline.studio_control.subprocess.run", side_effect=run)

    def test_full_pipeline(self):
        self.submit("series_auto_plan", {"id": "tale", "min_minutes": 3, "max_minutes": 6, "target_minutes": 5,
                                         "source_language": "Bengali", "names": "localize"})
        self.run_jobs()
        plan = self.plan()
        self.assertEqual(plan["stage"], "stories_ready")
        self.assertEqual(plan["translation"], {"chunks": 2, "done": 2})
        self.assertEqual([r["title"] for r in plan["episodes"]], ["Opening Tale", "Opening Tale", "Third Tale"])
        self.assertIn("Literary translator".lower(), self.prompts[0].lower())
        self.assertTrue(all(r["episode"] is None for r in plan["episodes"]))
        self.assertEqual(list((self.root / "production").glob("story-*")), [])  # no scripts before the owner says so

        self.submit("series_story_edit", {"id": "tale", "op": "rename", "n": 2, "title": "Second Tale"})
        self.run_jobs()
        self.assertEqual(self.plan()["episodes"][1]["title"], "Second Tale")

        self.verdicts = ["fix", "fix", "pass"]  # pilot script: audit, fix, audit, fix, audit
        self.submit("series_write_all", {"id": "tale", "step": 1})
        with self.fake_build():
            self.run_jobs()
            plan = self.plan()
            self.assertEqual([r["episode"] for r in plan["episodes"]], ["story-01", "story-02", "story-03"])
            self.assertEqual(len([w for w in self.writes if w[0] == "story-01"]), 3)  # write + 2 fixes
            self.assertIn("faithful English translation", self.writes[0][1])
            self.assertIn("SERIES BIBLE", self.writes[-1][1])  # later scripts reuse the pilot's names
            self.assertEqual(plan["stage"], "pilot_video")
            self.run_jobs("build")
        self.assertEqual(self.env.get("BTP_AUDIT_ROUNDS"), "0")
        self.assertEqual(self.plan()["stage"], "pilot_review")
        self.assertFalse((self.root / "production/story-02/episode.mp4").exists())  # waits for approval

        self.submit("series_approve", {"id": "tale"})
        with self.fake_build():
            self.run_jobs()
            self.assertEqual(self.plan()["stage"], "producing")
            self.run_jobs("build")
        self.assertTrue((self.root / "production/story-03/episode.mp4").exists())
        self.assertEqual(self.plan()["stage"], "complete")

    def test_story_merge_and_split(self):
        self.submit("series_auto_plan", {"id": "tale", "min_minutes": 3, "max_minutes": 6, "target_minutes": 5})
        self.run_jobs()
        series.edit_stories(self.root, {"id": "tale", "op": "merge", "n": 1})
        self.assertEqual(len(self.plan()["episodes"]), 2)
        series.edit_stories(self.root, {"id": "tale", "op": "split", "n": 1})
        rows = self.plan()["episodes"]
        self.assertEqual(len(rows), 3)
        self.assertTrue(rows[0]["title"].endswith("(Part 1)"))
        self.assertGreater(rows[0]["words"], 0)

    def test_server_audio_only(self):
        from autopipeline.sfx_library import resolve
        with mock.patch("autopipeline.sfx_library.openverse_fetch") as fetch:
            self.assertIsNone(resolve(self.root, {}, {"search": "owl hoot"}, "sfx"))
            fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
