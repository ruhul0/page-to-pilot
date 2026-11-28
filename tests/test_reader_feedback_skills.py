"""Translation reader/download, feedback history and AI-assisted skill drafts."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from autopipeline import dashboard
from autopipeline import studio_control as control
from autopipeline.studio_auth import Auth
from autopipeline.studio_store import Store


class ReaderFeedbackSkillTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        dashboard.ROOT = self.root
        book = self.root / "books/tale"
        (book / "translation").mkdir(parents=True)
        (book / "book.json").write_text(json.dumps({"title": "Bangla Tales"}))
        (book / "series.json").write_text(json.dumps({"stage": "translating", "translation": {"chunks": 3, "done": 2},
                                                      "localization": {"source_language": "Bengali"}}))
        (book / "translation/en-000.json").write_text(json.dumps({"paragraphs": ["It rained.", "Eli spoke."],
                                                                  "story_starts": [{"paragraph": 0, "title": "The Kapalik"}]}))
        (book / "translation/en-001.json").write_text(json.dumps({"paragraphs": ["Night fell."], "story_starts": []}))
        (self.root / "production/story-01").mkdir(parents=True)
        (self.root / "state/feedback").mkdir(parents=True)
        Store.prepare_key(self.root)
        Auth(self.root).manage({"id": 0, "role": "admin"}, {"action": "create", "username": "owner", "password": "a-long-test-password", "role": "admin"})
        u = Auth(self.root).users()[0]
        self.actor = {k: u[k] for k in ("id", "username", "role")}

    def test_translation_reader_and_download(self):
        data = dashboard.translation("tale")
        self.assertEqual((data["chunks"], data["done"], data["title"]), (3, 2, "Bangla Tales"))
        text = dashboard.translation_text(data)
        self.assertIn("The Kapalik", text)
        self.assertLess(text.index("The Kapalik"), text.index("It rained."))
        self.assertIn("Night fell.", text)
        with self.assertRaises(ValueError):
            dashboard.translation("../etc")

    def test_feedback_history_includes_telegram_and_studio_notes(self):
        (self.root / "state/feedback/job1.json").write_text(json.dumps([{"text": "Darker road", "at": 5, "applied": False, "by": "Ruhul"}]))
        (self.root / "production/story-01/owner_notes.json").write_text(json.dumps(["Longer pause at the end"]))
        items = dashboard.feedback_history()
        self.assertEqual({i["source"] for i in items}, {"Telegram", "Studio"})
        tg = next(i for i in items if i["source"] == "Telegram")
        self.assertEqual((tg["text"], tg["applied"]), ("Darker road", False))

    def test_skill_improve_drafts_without_changing_skill(self):
        Store(self.root).put("skills", "skill-1", {"name": "Comedy", "text": "Keep jokes short and land them.", "enabled": True})
        with self.assertRaises(ValueError):
            control.submit(self.root, "skill_improve", {"id": "skill-1", "text": "hi"}, actor=self.actor)
        control.submit(self.root, "skill_improve", {"id": "skill-1", "text": "Add pause timing before punchlines."}, actor=self.actor)
        reply = ({"text": "Keep jokes short. Pause one beat before every punchline.", "summary": "Added pause timing."}, "claude-cli")
        with mock.patch("autopipeline.supervisor.ask_reviewer", return_value=reply):
            control.worker_once(self.root, "studio")
        job = control.jobs(self.root)[0]
        self.assertEqual(job["status"], "done", job["message"])
        proposal = json.loads((self.root / "state/studio/skill-proposals/skill-1.json").read_text())
        self.assertIn("Pause one beat", proposal["text"])
        self.assertEqual(Store(self.root).get("skills", "skill-1")["text"], "Keep jokes short and land them.")


if __name__ == "__main__":
    unittest.main()
