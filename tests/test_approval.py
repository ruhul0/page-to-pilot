import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from autopipeline.config import Config
from autopipeline.publish import publish_pending
from autopipeline.queue import Queue
from autopipeline.telegram import Telegram


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg = Config(self.root, "test-token", 123)
        self.queue = Queue(self.cfg)
        self.addCleanup(self.queue.db.close)
        self.video = self.root / "test.mp4"
        self.video.write_bytes(b"test video")

    def new_job(self, message_id=42):
        probe = {"format": {"duration": "240"},
                 "streams": [{"codec_type": "video"}, {"codec_type": "audio"}]}
        with patch("autopipeline.queue.subprocess.run") as run:
            run.return_value.stdout = json.dumps(probe)
            job_id = self.queue.enqueue(self.video, {"title": "Test", "description": "Story"})
        with self.queue.db:
            self.queue.db.execute("UPDATE jobs SET state='review',message_id=? WHERE id=?", (message_id, job_id))
        return job_id

    def test_unauthorized_owner_cannot_approve(self):
        job_id = self.new_job()
        self.assertFalse(self.queue.decide(job_id, 999, "approve", 42))
        self.assertEqual(self.queue.get(job_id)["state"], "review")
        self.assertEqual(self.queue.db.execute("SELECT count(*) FROM deliveries").fetchone()[0], 0)

    def test_duplicate_approval_creates_one_pair_of_deliveries(self):
        job_id = self.new_job()
        self.assertTrue(self.queue.decide(job_id, 123, "approve", 42))
        first_slot = self.queue.get(job_id)["publish_at"]
        self.assertFalse(self.queue.decide(job_id, 123, "approve", 42))
        self.assertEqual(self.queue.get(job_id)["publish_at"], first_slot)
        self.assertEqual(self.queue.db.execute("SELECT count(*) FROM deliveries").fetchone()[0], 2)

    def test_rejection_never_creates_deliveries(self):
        job_id = self.new_job()
        self.assertTrue(self.queue.decide(job_id, 123, "reject", 42))
        publish_pending(self.queue, self.cfg)
        self.assertEqual(self.queue.db.execute("SELECT count(*) FROM deliveries").fetchone()[0], 0)

    def test_wrong_review_message_cannot_approve(self):
        job_id = self.new_job()
        self.assertFalse(self.queue.decide(job_id, 123, "approve", 100))

    def test_changed_media_invalidates_approval(self):
        job_id = self.new_job()
        path = Path(self.queue.get(job_id)["media"])
        path.chmod(0o600)
        path.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            self.queue.decide(job_id, 123, "approve", 42)
        self.assertEqual(self.queue.get(job_id)["state"], "review")

    def test_slots_are_distinct_and_in_the_future(self):
        a, b = self.new_job(1), self.new_job(2)
        self.queue.decide(a, 123, "approve", 1)
        self.queue.decide(b, 123, "approve", 2)
        first, second = [datetime.fromisoformat(self.queue.get(i)["publish_at"]) for i in (a, b)]
        self.assertGreater(first, datetime.now(timezone.utc))
        self.assertGreater(second, first)

    def test_unapproved_media_is_never_uploaded(self):
        self.new_job()
        with patch("autopipeline.publish.youtube") as upload:
            publish_pending(self.queue, self.cfg)
            upload.assert_not_called()

    def test_uncertain_upload_is_not_retried(self):
        job_id = self.new_job()
        self.queue.decide(job_id, 123, "approve", 42)
        with (patch("autopipeline.publish.youtube_client"), patch("autopipeline.publish.check_page"),
              patch("autopipeline.publish.youtube", side_effect=TimeoutError) as yt,
              patch("autopipeline.publish.facebook", return_value={"id": "fb123"}) as fb):
            publish_pending(self.queue, self.cfg)
            publish_pending(self.queue, self.cfg)
            self.assertEqual(yt.call_count, 1)
            self.assertEqual(fb.call_count, 1)
        states = dict(self.queue.db.execute("SELECT platform,state FROM deliveries"))
        self.assertEqual(states, {"youtube": "uncertain", "facebook": "scheduled"})

    def test_group_callback_is_not_authorized(self):
        job_id = self.new_job()
        bot = Telegram(self.cfg)
        with patch.object(bot, "call"):
            bot.handle(self.queue, {"callback_query": {
                "id": "callback", "from": {"id": 123}, "data": f"approve:{job_id}",
                "message": {"message_id": 42, "chat": {"id": 123, "type": "group"}},
            }})
        self.assertEqual(self.queue.get(job_id)["state"], "review")

    def test_ten_minute_video_is_rejected(self):
        with patch("autopipeline.queue.subprocess.run") as run:
            run.return_value.stdout = json.dumps({"format": {"duration": "600"}})
            with self.assertRaises(ValueError):
                self.queue.enqueue(self.video, {"title": "Too long"})


if __name__ == "__main__":
    unittest.main()
