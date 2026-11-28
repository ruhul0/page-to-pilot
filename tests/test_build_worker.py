"""Builds run in their own worker; the Studio worker only validates and queues them."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from autopipeline import studio_control as control
from autopipeline.studio_auth import Auth

FIXTURE = Path(__file__).parent / "fixtures" / "series_story.json"


class BuildWorkerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        ep = self.root / "production/story-01"
        ep.mkdir(parents=True)
        shutil.copy(FIXTURE, ep / "story.json")
        (ep / "state.json").write_text(json.dumps({"status": "skipped", "draft": True}))
        (self.root / "state").mkdir()
        Auth(self.root).manage({"id": 0, "role": "admin"}, {"action": "create", "username": "owner", "password": "a-long-test-password", "role": "admin"})
        u = Auth(self.root).users()[0]
        self.actor = {k: u[k] for k in ("id", "username", "role")}
        queue = mock.MagicMock()
        queue.db.execute.return_value = []
        self.jobs = mock.patch.object(control, "episode_jobs", return_value=(queue, []))
        self.jobs.start()
        self.addCleanup(self.jobs.stop)

    def job(self, action):
        return [j for j in control.jobs(self.root) if j["action"] == action]

    def test_running_job_reports_progress_and_target(self):
        seen = {}

        def fake_execute(root, action, data):
            control.report("Writing the script (attempt 1 of 3)")
            seen["job"] = [j for j in control.jobs(root) if j["action"] == "series_script_fix"][0]
            return "ok"

        control.submit(self.root, "series_script_fix", {"id": "story-01"}, actor=self.actor)
        with mock.patch.object(control, "execute", fake_execute):
            control.worker_once(self.root, "review")
        self.assertEqual(seen["job"]["status"], "running")
        self.assertEqual(seen["job"]["progress"], "Writing the script (attempt 1 of 3)")
        self.assertEqual(seen["job"]["target"], "story-01")
        control.report("ignored after the job")  # no current job: harmless
        self.assertEqual(self.job("series_script_fix")[0]["status"], "done")

    def test_browser_cannot_submit_internal_build(self):
        with self.assertRaises(ValueError):
            control.submit(self.root, "build_run", {"id": "story-01"}, actor=self.actor)

    def test_rebuild_queues_build_for_build_worker_only(self):
        control.submit(self.root, "rebuild", {"id": "story-01"}, actor=self.actor)
        with mock.patch("subprocess.run") as run:
            control.worker_once(self.root, "studio")
            self.assertTrue(self.job("rebuild")[0]["status"] == "done")
            self.assertFalse(control.worker_once(self.root, "studio"))  # build_run is not studio work
            run.assert_not_called()
        state = json.loads((self.root / "production/story-01/state.json").read_text())
        self.assertEqual(state["status"], "queued")
        self.assertEqual(self.job("build_run")[0]["status"], "pending")

        def produce(*args, **kwargs):
            (self.root / "production/story-01/state.json").write_text(json.dumps({"status": "enqueued"}))
            return mock.Mock(returncode=0)

        with mock.patch("autopipeline.studio_control.subprocess.run", side_effect=produce):
            control.worker_once(self.root, "build")
        self.assertEqual(self.job("build_run")[0]["status"], "done")

    def test_build_waits_while_producer_holds_lock(self):
        (self.root / "production/story-01/state.json").write_text(json.dumps({"status": "queued"}))
        control.submit(self.root, "build_run", {"id": "story-01"}, actor=self.actor, internal=True)
        with mock.patch.object(control, "producer_busy", return_value=True):
            self.assertEqual(control.worker_once(self.root, "build"), "busy")
        self.assertEqual(self.job("build_run")[0]["status"], "pending")

    def test_refused_series_build_leaves_episode_untouched(self):
        ep = self.root / "production/story-01"
        (ep / "book.json").write_text(json.dumps({"id": "tale", "series_index": 1}))
        book = self.root / "books/tale"
        book.mkdir(parents=True)
        (book / "series.json").write_text(json.dumps({"book": "tale", "pilot": "story-01", "stage": "pilot_script",
                                                      "episodes": [{"n": 1, "episode": "story-01"}]}))
        control.submit(self.root, "rebuild", {"id": "story-01"}, actor=self.actor)
        control.worker_once(self.root, "studio")
        self.assertEqual(self.job("rebuild")[0]["status"], "failed")
        self.assertEqual(json.loads((ep / "state.json").read_text())["status"], "skipped")
        self.assertEqual(self.job("build_run"), [])


if __name__ == "__main__":
    unittest.main()


class ModuleIdentityTests(unittest.TestCase):
    def test_worker_entry_point_uses_importable_module(self):
        import runpy
        with mock.patch("autopipeline.studio_control.main") as real_main:
            runpy.run_module("autopipeline.studio_control", run_name="__main__")
        real_main.assert_called_once()  # progress reports from imported code reach the running worker
