"""Authorization, credential isolation and immutable publishing policy regressions."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from autopipeline import studio_control as control
from autopipeline import studio_google as google
from autopipeline import studio_pipelines as pipelines
from autopipeline.studio_auth import Auth, authorize
from autopipeline.studio_connections import subscription_env
from autopipeline.studio_packages import contained, github_url, remove, save_skill
from autopipeline.studio_store import Store, public_platform, role_context, save_role


class PlatformTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / ".secrets").mkdir()
        (self.root / ".secrets/studio_login.txt").write_text("password: existing-owner-password\n")
        (self.root / ".secrets/config.json").write_text(json.dumps({"owner_id": 123, "bot_token": "fake"}))
        (self.root / ".secrets/config.json").chmod(0o600)
        (self.root / "production").mkdir()
        self.auth = Auth(self.root)
        self.admin = self.auth.user_by_id(1)
        Store.prepare_key(self.root)
        self.store = Store(self.root)

    def user(self, role="editor"):
        self.auth.manage(
            self.admin,
            {"action": "create", "username": role, "role": role, "password": "editor-password-long"},
        )
        return next(x for x in self.auth.users() if x["username"] == role)

    def test_migration_preserves_password_but_requires_username(self):
        self.assertIsNone(self.auth.login("", "existing-owner-password", "ip"))
        self.assertIsNone(self.auth.login("admin", "wrong", "ip"))
        token = self.auth.login("ADMIN", "existing-owner-password", "ip")
        self.assertEqual(self.auth.user(token)["role"], "admin")
        with self.auth.db() as db:
            password = db.execute("SELECT password FROM users").fetchone()[0]
        self.assertTrue(password.startswith("scrypt$"))
        self.assertNotIn("existing-owner-password", password)

    def test_last_admin_cannot_be_disabled_deleted_or_demoted(self):
        for action in ["disable", "delete", "role"]:
            with self.assertRaises(ValueError):
                self.auth.manage(
                    self.admin, {"action": action, "id": 1, "role": "viewer", "confirm": "admin"}
                )

    def test_only_admin_creates_accounts(self):
        user = self.user()
        with self.assertRaises(PermissionError):
            self.auth.manage(user, {"action": "create", "username": "intruder"})
        self.assertEqual(len(self.auth.users()), 2)

    def test_disable_and_password_reset_revoke_sessions(self):
        user = self.user()
        token = self.auth.login("editor", "editor-password-long", "ip")
        self.auth.manage(self.admin, {"action": "disable", "id": user["id"]})
        self.assertIsNone(self.auth.user(token))
        self.auth.manage(self.admin, {"action": "enable", "id": user["id"]})
        self.assertIsNone(self.auth.user(token))
        token = self.auth.login("editor", "editor-password-long", "ip")
        self.auth.manage(
            self.admin, {"action": "password", "id": user["id"], "password": "changed-password-long"}
        )
        self.assertIsNone(self.auth.user(token))

    def test_deletion_requires_username_and_revokes_sessions(self):
        user = self.user()
        token = self.auth.login("editor", "editor-password-long", "ip")
        with self.assertRaises(ValueError):
            self.auth.manage(self.admin, {"action": "delete", "id": user["id"], "confirm": "yes"})
        self.auth.manage(self.admin, {"action": "delete", "id": user["id"], "confirm": "editor"})
        self.assertIsNone(self.auth.user(token))

    def test_editor_and_viewer_permissions(self):
        editor = self.user()
        viewer = self.user("viewer")
        authorize(editor, "rebuild")
        for action in ["provider_start", "delete_episode", "publish_approve", "package_install", "settings"]:
            with self.assertRaises(PermissionError):
                control.submit(self.root, action, {"id": "story-01"}, actor=editor)
        with self.assertRaises(PermissionError):
            control.submit(self.root, "rebuild", {"id": "story-01"}, actor=viewer)

    def test_queued_action_rechecks_revoked_account(self):
        editor = self.user()
        control.submit(self.root, "rebuild", {"id": "story-01"}, actor=editor)
        self.auth.manage(self.admin, {"action": "disable", "id": editor["id"]})
        with patch.object(control, "execute") as run:
            control.worker_once(self.root)
        run.assert_not_called()
        job = next((self.root / "state/studio/jobs").glob("*.json"))
        self.assertEqual(json.loads(job.read_text())["status"], "failed")

    def test_vault_encrypts_and_public_status_excludes_secrets(self):
        self.store.secret("test", {"refresh_token": "highly-private-value"})
        self.assertEqual(self.store.secret("test")["refresh_token"], "highly-private-value")
        with self.store.db() as db:
            value = db.execute("SELECT value FROM secrets").fetchone()[0]
        self.assertNotIn(b"highly-private-value", value)
        self.assertNotIn("highly-private-value", json.dumps(public_platform(self.root, True)))
        self.assertEqual((self.root / ".secrets/studio-vault.key").stat().st_mode & 0o777, 0o600)

    def config_google(self):
        google.configure(
            self.root,
            {
                "client": {
                    "web": {
                        "client_id": "test.apps.googleusercontent.com",
                        "client_secret": "private-client-secret",
                        "redirect_uris": [google.REDIRECT],
                    }
                }
            },
        )

    def test_google_requires_web_client_and_registered_callback(self):
        for client in [
            {"installed": {}},
            {
                "web": {
                    "client_id": "test.apps.googleusercontent.com",
                    "client_secret": "secret",
                    "redirect_uris": [],
                }
            },
        ]:
            with self.assertRaises(ValueError):
                google.configure(self.root, {"client": client})

    def test_google_pkce_state_bound_to_owner_and_single_use(self):
        self.config_google()
        query = parse_qs(urlparse(google.begin(self.root, 1)).query)
        self.assertEqual(query["code_challenge_method"], ["S256"])
        ident, owner = google.receive(self.root, query["state"][0], "secret-oauth-code")
        self.assertEqual(owner, 1)
        self.assertNotIn("secret-oauth-code", json.dumps(public_platform(self.root, True)))
        self.assertEqual(self.store.secret("google-flow-" + ident)["code"], "secret-oauth-code")
        with self.assertRaises(ValueError):
            google.receive(self.root, query["state"][0], "again")

    def test_google_state_expiry(self):
        self.config_google()
        query = parse_qs(urlparse(google.begin(self.root, 1)).query)
        with patch("autopipeline.studio_google.time.time", return_value=time.time() + 601):
            with self.assertRaises(ValueError):
                google.receive(self.root, query["state"][0], "code")

    def test_packages_reject_unsafe_urls_and_paths(self):
        for value in [
            "file:///tmp/x",
            "https://github.com/owner/repo?x=1",
            "https://evil.com/owner/repo",
            "https://user:password@github.com/owner/repo",
        ]:
            with self.assertRaises(ValueError):
                github_url(value)
        self.assertEqual(
            github_url("https://github.com/headroomlabs-ai/headroom"),
            "https://github.com/headroomlabs-ai/headroom.git",
        )
        (self.root / "link").symlink_to("/etc")
        for value in ["../secret", "link/passwd", "/etc/passwd"]:
            with self.assertRaises(ValueError):
                contained(self.root, value)

    def test_assigned_skill_cannot_be_removed_and_disabled_skill_not_in_prompt(self):
        row = save_skill(self.root, {"name": "Direction", "text": "Keep scenes grounded and coherent."})
        save_role(self.root, {"role": "writer", "provider": "codex", "model": "auto", "skills": [row["id"]]})
        self.assertIn("Keep scenes grounded", role_context(self.root, "writer")[1])
        with self.assertRaises(ValueError):
            remove(self.root, {"kind": "skills", "id": row["id"]})
        save_skill(self.root, row | {"enabled": False})
        self.assertEqual(role_context(self.root, "writer")[1], "")

    def test_optimistic_version_prevents_lost_update(self):
        row = self.store.put("roles", "writer", {"provider": "claude"})
        self.store.put("roles", "writer", {"provider": "codex"}, row["version"])
        with self.assertRaises(ValueError):
            self.store.put("roles", "writer", {"provider": "agy"}, row["version"])

    def pipeline(self, **extra):
        return pipelines.save(
            self.root,
            {
                "name": "Weekly episodes",
                "episodes": ["story-01"],
                "platforms": ["facebook"],
                "facebook_connection": "facebook-test",
                "timezone": "Asia/Dhaka",
                "hour": 19,
                "minute": 30,
                "weekdays": [0, 3],
                **extra,
            },
        )

    def test_pipeline_enabling_requires_verified_destination(self):
        self.pipeline()
        with self.assertRaises(ValueError):
            self.pipeline(enabled=True)
        self.store.put("facebook", "facebook-test", {"page_id": "123", "connected": True})
        row = self.pipeline(enabled=True)
        policy = pipelines.snapshot(row)
        self.assertTrue(pipelines.current_policy(self.root, policy))
        pipelines.save(self.root, row | {"hour": 20})
        self.assertFalse(pipelines.current_policy(self.root, policy))

    def test_pausing_pipeline_invalidates_prior_policy(self):
        self.store.put("facebook", "facebook-test", {"page_id": "123", "connected": True})
        row = self.pipeline(enabled=True)
        policy = pipelines.snapshot(row)
        pipelines.save(self.root, row | {"enabled": False})
        self.assertFalse(pipelines.current_policy(self.root, policy))

    def test_auto_scheduler_skips_legacy_failed_and_manual_reviews(self):
        from unittest.mock import MagicMock

        rows = []
        policies = [
            None,
            {"id": "p", "review_required": True},
            {"id": "p", "review_required": False},
            {"id": "p", "review_required": False},
        ]
        for i, policy in enumerate(policies):
            rows.append(
                {
                    "id": str(i),
                    "message_id": i,
                    "metadata": json.dumps(
                        {"posting_policy": policy, "audit_passed": i != 2, "audit_score": 9}
                    ),
                }
            )
        q = MagicMock()
        q.db.execute.return_value.fetchall.return_value = rows
        with (
            patch("autopipeline.queue.Queue", return_value=q),
            patch("autopipeline.studio_pipelines.current_policy", return_value=True),
        ):
            pipelines.tick(self.root)
        q.decide.assert_called_once_with("3", 123, "approve", 3)
        q.db.close.assert_called_once()

    def test_role_selection_reaches_subscription_cli_with_skills(self):
        from types import SimpleNamespace

        from autopipeline.studio_ai import configured_call

        row = save_skill(self.root, {"name": "Direction", "text": "Keep physical actions coherent."})
        save_role(
            self.root,
            {
                "role": "writer",
                "provider": "codex",
                "model": "auto",
                "skills": [row["id"]],
                "fallback": False,
            },
        )
        with (
            patch("autopipeline.studio_ai.binary", return_value="/official/codex"),
            patch(
                "autopipeline.studio_ai.subprocess.run",
                return_value=SimpleNamespace(returncode=0, stdout='{"ok":true}'),
            ) as run,
        ):
            who, _ = configured_call(self.root, "writer", "Write the draft.")
        self.assertEqual(who, "codex")
        self.assertIn("Keep physical actions coherent.", run.call_args.kwargs["input"])
        self.assertIn("--ephemeral", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["cwd"].parent, self.root / "state/studio")

    def test_http_admin_user_management_and_viewer_denials(self):
        import threading
        from http.server import ThreadingHTTPServer

        import requests

        from autopipeline import dashboard

        dashboard.ROOT = self.root
        server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = "http://127.0.0.1:" + str(server.server_port)
        login = requests.post(
            base + "/login", data={"password": "existing-owner-password"}, allow_redirects=False
        )
        self.assertNotIn("btp_s=", login.headers.get("Set-Cookie", ""))
        login = requests.post(
            base + "/login",
            data={"username": "admin", "password": "existing-owner-password"},
            allow_redirects=False,
        )
        self.assertIn("HttpOnly", login.headers["Set-Cookie"])
        self.assertIn("Secure", login.headers["Set-Cookie"])
        token = self.auth.login("admin", "existing-owner-password", "ip")
        headers = {"X-CSRF-Token": Auth.csrf(token)}
        cookies = {"btp_s": token}
        response = requests.post(
            base + "/api/users",
            cookies=cookies,
            headers=headers,
            json={
                "action": "create",
                "username": "viewer",
                "password": "viewer-password-long",
                "role": "viewer",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        viewer = self.auth.login("viewer", "viewer-password-long", "ip2")
        cookies = {"btp_s": viewer}
        headers = {"X-CSRF-Token": Auth.csrf(viewer)}
        self.assertEqual(requests.get(base + "/api/status", cookies=cookies).status_code, 200)
        self.assertEqual(requests.get(base + "/api/users", cookies=cookies).status_code, 403)
        for endpoint, payload in [
            ("/api/roles", {}),
            ("/api/google/config", {}),
            ("/api/pipelines", {}),
            ("/api/users", {}),
            ("/api/action", {"action": "rebuild", "data": {"id": "story-01"}}),
        ]:
            self.assertEqual(
                requests.post(base + endpoint, cookies=cookies, headers=headers, json=payload).status_code,
                403,
            )

    def test_pipeline_reviews_and_schedule_do_not_require_telegram(self):
        from datetime import datetime, timezone
        from types import SimpleNamespace

        from autopipeline.config import Config
        from autopipeline.queue import Queue

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 11, 24, 17, 0, tzinfo=timezone.utc)

        q = Queue(Config.load(self.root))
        self.addCleanup(q.db.close)
        video = self.root / "test.mp4"
        video.write_bytes(b"test reviewed media")
        policy = {
            "platforms": ["youtube"],
            "timezone": "Asia/Dhaka",
            "hour": 19,
            "minute": 30,
            "weekdays": [2],
        }
        probe = SimpleNamespace(
            stdout=json.dumps(
                {"format": {"duration": 30}, "streams": [{"codec_type": "video"}, {"codec_type": "audio"}]}
            )
        )
        with (
            patch("autopipeline.queue.subprocess.run", return_value=probe),
            patch("autopipeline.queue.datetime", Clock),
        ):
            ident = q.enqueue(video, {"title": "Web pipeline episode", "posting_policy": policy})
            self.assertEqual(q.get(ident)["state"], "review")
            self.assertIsNone(q.get(ident)["message_id"])
            self.assertTrue(q.decide(ident, 123, "approve", None))
        self.assertEqual(q.get(ident)["publish_at"], "2026-11-25T13:30:00+00:00")
        self.assertEqual([r[0] for r in q.db.execute("SELECT platform FROM deliveries")], ["youtube"])

    def test_library_catalog_rejects_license_shape_that_would_break_sound_director(self):
        from autopipeline.studio_packages import check_catalog

        (self.root / "sound.wav").write_bytes(b"RIFF" + b"x" * 300)
        asset = {"id": "door", "path": "sound.wav", "kind": "sfx", "license": "CC0"}
        catalog = self.root / "catalog.json"
        catalog.write_text(json.dumps({"assets": [asset]}))
        with self.assertRaises(ValueError):
            check_catalog(self.root)
        asset["license"] = {"id": "CC0-1.0", "attribution_required": False}
        catalog.write_text(json.dumps({"assets": [asset]}))
        self.assertEqual(check_catalog(self.root), 1)
        catalog.write_text(json.dumps({"assets": [asset, asset]}))
        with self.assertRaises(ValueError):
            check_catalog(self.root)

    def test_subscription_environment_removes_api_keys(self):
        with patch.dict(
            "os.environ",
            {"OPENAI_API_KEY": "secret", "ANTHROPIC_API_KEY": "secret", "GOOGLE_API_KEY": "secret"},
        ):
            env = subscription_env()
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("GOOGLE_API_KEY", env)


if __name__ == "__main__":
    unittest.main()
