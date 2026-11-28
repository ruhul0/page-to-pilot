import io
import json
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import requests
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from autopipeline import dashboard
from autopipeline import studio_control as control
from autopipeline.config import Config, private_json
from autopipeline.queue import Queue
from autopipeline.studio_auth import Auth


class StudioTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "production").mkdir()
        private_json(self.root / ".secrets/config.json", {"bot_token": "fake", "owner_id": 123})
        (self.root / ".secrets/studio_login.txt").write_text("password: correct-password\n")

    def episode(self):
        ep = self.root / "production/story-01"
        ep.mkdir(exist_ok=True)
        control.atomic_json(ep / "story.json", {"title": "Test episode", "segments": []})
        return ep

    def review_job(self):
        ep = self.episode()
        video = ep / "episode.mp4"
        video.write_bytes(b"abcdefghij")
        q = Queue(Config.load(self.root))
        with patch("autopipeline.queue.subprocess.run") as run:
            run.return_value.stdout = json.dumps(
                {"format": {"duration": 20}, "streams": [{"codec_type": "video"}, {"codec_type": "audio"}]}
            )
            ident = q.enqueue(video, {"title": "Test episode", "episode": "story-01"})
        q.db.execute("UPDATE jobs SET state='review',message_id=42 WHERE id=?", (ident,))
        q.db.commit()
        return q, ident

    def test_throttle_is_persistent(self):
        a = Auth(self.root)
        for _ in range(5):
            self.assertEqual(a.attempt("ip-one"), 0)
            a.failure("ip-one")
        self.assertGreater(Auth(self.root).attempt("ip-one"), 0)
        self.assertEqual(a.attempt("ip-two"), 0)
        with patch("autopipeline.studio_auth.time.time", return_value=time.time() + 901):
            self.assertEqual(a.attempt("ip-one"), 0)

    def test_sessions_survive_restart_expire_and_revoke(self):
        a = Auth(self.root)
        token = a.create("ip")
        self.assertTrue(Auth(self.root).valid(token))
        self.assertNotIn(token.encode(), a.path.read_bytes())
        with patch("autopipeline.studio_auth.time.time", return_value=time.time() + 86401):
            self.assertFalse(a.valid(token))
        a.revoke(token)
        self.assertFalse(a.valid(token))

    def test_settings_reject_shell_and_quality_bypass(self):
        for data in [
            {"writer_model": "x; curl evil"},
            {"send_threshold": 6},
            {"supervisor": False},
            {"paused": "false"},
        ]:
            with self.assertRaises(ValueError):
                control.submit(self.root, "settings", data)

    def test_paths_and_symlinks_cannot_escape(self):
        with self.assertRaises(ValueError):
            control.submit(self.root, "rebuild", {"id": "../../etc"})
        (self.root / "production/story-01").symlink_to("/tmp")
        with self.assertRaises(ValueError):
            control.safe_child(self.root / "production", "story-01")

    def test_permanent_delete_requires_exact_confirmation(self):
        with self.assertRaises(ValueError):
            control.submit(self.root, "delete_episode", {"id": "story-01", "confirm": "yes"})

    def test_archive_keeps_media_and_revokes_review(self):
        q, ident = self.review_job()
        media = Path(q.get(ident)["media"])
        q.db.close()
        control.execute(self.root, "archive_episode", {"id": "story-01"})
        self.assertTrue(media.exists())
        self.assertTrue((self.root / "production/story-01/episode.mp4").exists())
        q = Queue(Config.load(self.root))
        self.assertEqual(q.get(ident)["state"], "deleted")
        q.db.close()

    def test_permanent_delete_removes_original_and_frozen_media(self):
        q, ident = self.review_job()
        media = Path(q.get(ident)["media"])
        q.db.close()
        control.execute(self.root, "delete_episode", {"id": "story-01"})
        self.assertFalse(media.exists())
        self.assertFalse((self.root / "production/story-01").exists())

    def test_approved_delivery_cannot_be_deleted(self):
        q, ident = self.review_job()
        self.assertTrue(q.decide(ident, 123, "approve", 42))
        q.db.close()
        with self.assertRaises(ValueError):
            control.execute(self.root, "delete_episode", {"id": "story-01"})
        self.assertTrue((self.root / "production/story-01/episode.mp4").exists())

    def test_accept_advances_without_publishing_and_can_still_be_approved(self):
        q, ident = self.review_job()
        q.db.close()
        control.execute(self.root, "accept", {"id": "story-01"})
        q = Queue(Config.load(self.root))
        self.assertEqual(q.get(ident)["state"], "accepted")
        self.assertEqual(q.db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0], 0)
        self.assertTrue(q.decide(ident, 123, "approve", 42))
        q.db.close()

    def test_rule_edits_detect_concurrent_changes(self):
        path = self.root / "production/DIRECTION.md"
        path.write_text("Current direction rules")
        with self.assertRaises(ValueError):
            control.execute(
                self.root, "rules", {"file": "DIRECTION.md", "text": "new rules", "version": "stale"}
            )
        self.assertEqual(path.read_text(), "Current direction rules")

    def pdf(self):
        writer = PdfWriter()
        page = writer.add_blank_page(width=612, height=792)
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
        )
        stream = DecodedStreamObject()
        stream.set_data(
            b"BT /F1 12 Tf 40 700 Td ("
            + b"This is a complete searchable story about a storyteller and his friends. " * 8
            + b") Tj ET"
        )
        page[NameObject("/Contents")] = writer._add_object(stream)
        buf = io.BytesIO()
        writer.write(buf)
        return buf.getvalue()

    def test_real_pdf_import_preserves_source_and_extracts_pages(self):
        folder = control.studio_dir(self.root) / "uploads"
        folder.mkdir(parents=True)
        (folder / "book-test.pdf").write_bytes(self.pdf())
        control.execute(self.root, "import", {"id": "book-test", "title": "Test Book"})
        book = control.books(self.root)[0]
        self.assertEqual(book["pages"], 1)
        self.assertEqual(book["status"], "ready")
        self.assertIn("storyteller", book["preview"])
        self.assertTrue((self.root / "books/book-test/source.pdf").exists())

    def test_worker_records_failure_without_executing_again(self):
        control.submit(self.root, "audit", {"id": "story-99"})
        self.assertFalse(control.worker_once(self.root))  # video audits belong to the build worker
        control.worker_once(self.root, "build")
        self.assertEqual(control.jobs(self.root)[0]["status"], "failed")
        self.assertFalse(control.worker_once(self.root, "build"))

    def start_http(self):
        dashboard.ROOT = self.root
        srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        srv.daemon_threads = True
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_port}"

    def test_http_auth_csrf_origin_and_logout(self):
        base = self.start_http()
        self.assertEqual(requests.get(base + "/api/status").status_code, 401)
        token = Auth(self.root).create("ip")
        cookies = {"btp_s": token}
        payload = {"action": "settings", "data": {"paused": True}}
        self.assertEqual(requests.post(base + "/api/action", json=payload, cookies=cookies).status_code, 403)
        headers = {"X-CSRF-Token": Auth.csrf(token), "Origin": "https://evil.example"}
        self.assertEqual(
            requests.post(base + "/api/action", json=payload, cookies=cookies, headers=headers).status_code,
            403,
        )
        headers.pop("Origin")
        self.assertEqual(
            requests.post(base + "/api/action", json=payload, cookies=cookies, headers=headers).status_code,
            202,
        )
        self.assertEqual(
            requests.post(base + "/api/logout", cookies=cookies, headers=headers).status_code, 200
        )
        self.assertEqual(requests.get(base + "/api/me", cookies=cookies).status_code, 401)

    def test_video_range_support_and_invalid_range(self):
        self.review_job()[0].db.close()
        base = self.start_http()
        cookies = {"btp_s": Auth(self.root).create("ip")}
        r = requests.get(
            base + "/media/story-01/episode.mp4", cookies=cookies, headers={"Range": "bytes=2-5"}
        )
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.content, b"cdef")
        self.assertEqual(r.headers["Content-Range"], "bytes 2-5/10")
        self.assertEqual(
            requests.get(
                base + "/media/story-01/episode.mp4", cookies=cookies, headers={"Range": "bytes=99-100"}
            ).status_code,
            416,
        )

    def test_upload_type_and_size_checks(self):
        base = self.start_http()
        token = Auth(self.root).create("ip")
        headers = {"X-CSRF-Token": Auth.csrf(token)}
        cookies = {"btp_s": token}
        self.assertEqual(
            requests.post(
                base + "/api/upload", data=b"not pdf", headers=headers, cookies=cookies
            ).status_code,
            400,
        )
        r = requests.post(base + "/api/upload", data=self.pdf(), headers=headers, cookies=cookies)
        self.assertEqual(r.status_code, 202)
        self.assertEqual(control.jobs(self.root)[0]["action"], "import")


class QualityGateTests(unittest.TestCase):
    setUp = StudioTests.setUp
    episode = StudioTests.episode

    def test_failed_or_unavailable_audit_never_enqueues(self):
        from autopipeline.producer import produce_one

        ep = self.episode()
        control.atomic_json(
            self.root / "production/producer.json", {"max_audit_rounds": 1, "sound_director": False}
        )
        control.atomic_json(ep / "audio_check.json", [])
        control.atomic_json(ep / "timeline.json", {"segments": [], "total_duration": 10})
        for result in [
            {"score": 6, "verdict": "fix", "scores": {}, "summary": "Needs work"},
            RuntimeError("unavailable"),
        ]:
            with (
                patch("autopipeline.producer.subprocess.run"),
                patch("autopipeline.validate.validate", return_value=([], [])),
                patch("autopipeline.supervisor.make_cover"),
                patch("autopipeline.supervisor.review") as review,
                patch("autopipeline.producer.Telegram.message"),
                patch("autopipeline.queue.Queue.enqueue") as enqueue,
            ):
                if isinstance(result, Exception):
                    review.side_effect = result
                else:
                    review.return_value = result
                self.assertFalse(produce_one(self.root, episode="story-01"))
                enqueue.assert_not_called()
                self.assertEqual(control.read_json(ep / "state.json")["status"], "audit_hold")


if __name__ == "__main__":
    unittest.main()


class ModelSelectionTests(unittest.TestCase):
    setUp = StudioTests.setUp

    def test_selected_writer_and_model_reach_cli(self):
        from autopipeline.adapt import call_writer

        cli = self.root / "claude"
        cli.touch()
        control.atomic_json(
            self.root / "production/producer.json",
            {"writer": "claude", "writer_fallback": False, "claude_writer_model": "opus"},
        )
        with (
            patch("autopipeline.adapt.CLAUDE", str(cli)),
            patch("autopipeline.adapt.Path.cwd", return_value=self.root),
            patch("autopipeline.adapt.subprocess.run") as run,
        ):
            run.return_value.returncode = 0
            run.return_value.stdout = '{"result":"ok"}'
            who, _ = call_writer("Write a story")
            self.assertEqual(who, "claude")
            self.assertIn("opus", run.call_args.args[0])
            self.assertIn("--tools", run.call_args.args[0])

    def test_selected_reviewer_reaches_cli(self):
        from autopipeline.supervisor import ask_reviewer

        cli = self.root / "agy"
        cli.touch()
        control.atomic_json(
            self.root / "production/producer.json",
            {"reviewer": "agy", "reviewer_fallback": False, "reviewer_model": "custom-review-model"},
        )
        with (
            patch("autopipeline.supervisor.AGY", str(cli)),
            patch("autopipeline.supervisor.subprocess.run") as run,
        ):
            run.return_value.stdout = '{"score":9,"verdict":"send"}'
            result, who = ask_reviewer("Review", self.root / "production", self.root / "production")
            self.assertEqual(result["score"], 9)
            self.assertEqual(who, "agy-claude-opus")
            self.assertIn("custom-review-model", run.call_args.args[0])


class LoginLimitHTTPTests(unittest.TestCase):
    setUp = StudioTests.setUp
    start_http = StudioTests.start_http

    def test_sixth_login_is_throttled_with_a_readable_error(self):
        base = self.start_http()
        for _ in range(5):
            r = requests.post(base + "/login", data={"password": "wrong"}, allow_redirects=False)
            self.assertEqual(r.status_code, 303)
        r = requests.post(base + "/login", data={"password": "correct-password"}, allow_redirects=False)
        self.assertEqual(r.status_code, 429)
        self.assertIn("text/html", r.headers["Content-Type"])
        self.assertIn("Too many attempts", r.text)
        self.assertGreater(int(r.headers["Retry-After"]), 0)


class DraftDeletionTests(unittest.TestCase):
    setUp = StudioTests.setUp

    def test_incomplete_draft_can_be_deleted_but_shared_art_cannot(self):
        draft = self.root / "production/story-02"
        draft.mkdir()
        (draft / "source.txt").write_text("Failed draft source")
        control.execute(self.root, "delete_episode", {"id": "story-02"})
        self.assertFalse(draft.exists())
        art = self.root / "production/art"
        art.mkdir()
        with self.assertRaises(ValueError):
            control.execute(self.root, "delete_episode", {"id": "art"})
        self.assertTrue(art.exists())
