import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from autopipeline.cli import auth, facebook_auth
from autopipeline.config import Config, private_json
from autopipeline.errors import SetupError
from autopipeline.publish import youtube_client


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg = Config(self.root, "test-token", 123)

    def test_wrong_channel_does_not_overwrite_existing_login(self):
        private_json(self.cfg.credentials, {"existing": True})
        with (patch("google_auth_oauthlib.flow.InstalledAppFlow.from_client_secrets_file"),
              patch("autopipeline.cli.youtube_client", side_effect=ValueError)):
            with self.assertRaises(ValueError):
                auth(self.cfg, self.root / "client.json")
        self.assertEqual(json.loads(self.cfg.credentials.read_text()), {"existing": True})

    def test_wrong_channel_reports_ids_without_saving_login(self):
        credentials = Mock(expired=False)
        with patch("googleapiclient.discovery.build") as build:
            build.return_value.channels.return_value.list.return_value.execute.return_value = {
                "items": [{"id": "UCaaaaaaaaaaaaaaaaaaaaaa"}]}
            with self.assertRaises(SetupError) as error:
                youtube_client(self.cfg, credentials)
        self.assertIn("UCaaaaaaaaaaaaaaaaaaaaaa", str(error.exception))
        self.assertIn("Studio invitation", str(error.exception))
        self.assertFalse(self.cfg.credentials.exists())

    def test_oauth_error_does_not_expose_callback_or_token(self):
        with patch("google_auth_oauthlib.flow.InstalledAppFlow.from_client_secrets_file") as flow:
            flow.return_value.run_local_server.side_effect = ValueError("secret-token-in-callback")
            with self.assertRaises(SetupError) as error:
                auth(self.cfg, self.root / "client.json")
        self.assertIn("token exchange failed", str(error.exception))
        self.assertNotIn("secret-token-in-callback", str(error.exception))
        self.assertFalse(self.cfg.credentials.exists())

    def test_facebook_binds_only_page_resolved_from_public_target(self):
        private_json(self.root / ".secrets/config.json", {"bot_token": "test-token", "owner_id": 123})
        with (patch("autopipeline.cli.getpass.getpass", side_effect=["user-token", "app-secret"]),
              patch("builtins.input", side_effect=["app-id", "canonical-target"]),
              patch("requests.get", return_value=Mock(json=lambda: {"access_token": "long-lived"})),
              patch("autopipeline.cli.graph", side_effect=[
                  {"id": "canonical-target", "name": "Beyond the Pages"},
                  {"data": [{"id": "other-page", "access_token": "wrong"},
                            {"id": "canonical-target", "name": "Beyond the Pages", "access_token": "right"}]}]),
              patch("autopipeline.cli.check_page")):
            facebook_auth(self.root)
        config = json.loads((self.root / ".secrets/config.json").read_text())
        self.assertEqual(config["page_token"], "right")
        self.assertEqual(config["facebook_api_page_id"], "canonical-target")
        self.assertNotIn("app_secret", config)

    def test_unavailable_facebook_page_does_not_save_a_token(self):
        with (patch("autopipeline.cli.getpass.getpass", side_effect=["user-token", "app-secret"]),
              patch("builtins.input", side_effect=["app-id", "target"]),
              patch("requests.get", return_value=Mock(json=lambda: {"access_token": "long-lived"})),
              patch("autopipeline.cli.graph", side_effect=[{"id": "target"}, {"data": []}])):
            with self.assertRaises(ValueError):
                facebook_auth(self.root)
        self.assertFalse((self.root / ".secrets/config.json").exists())
