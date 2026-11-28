"""Strangers cannot lock the owner out; trusted browsers keep working; credential changes forget devices."""

import shutil
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

import requests

from autopipeline import dashboard
from autopipeline.studio_auth import Auth

PASSWORD = "a-long-test-password"


class LockoutTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.auth = Auth(self.root)
        self.auth.manage({"id": 0, "role": "admin"}, {"action": "create", "username": "owner", "password": PASSWORD, "role": "admin"})
        self.user = self.auth.users()[0]

    def attack(self, n, username="owner", prefix="attacker"):
        for i in range(n):
            self.auth.failure(f"{prefix}-{i}", username)

    def test_username_and_global_limits_block_unknown_browsers(self):
        self.attack(10)
        self.assertGreater(self.auth.attempt("fresh-ip", "owner"), 0)
        self.assertEqual(self.auth.attempt("fresh-ip", "someone-else"), 0)
        self.attack(90, "random")
        self.assertGreater(self.auth.attempt("fresh-ip", "someone-else"), 0)

    def test_trusted_browser_ignores_stranger_failures(self):
        device = self.auth.remember_device(self.user["id"])
        self.attack(150)
        self.assertEqual(self.auth.attempt("owner-home", "owner", device), 0)
        self.assertGreater(self.auth.attempt("owner-home", "owner"), 0)  # same IP without the cookie

    def test_trusted_browser_has_its_own_limit_and_only_for_its_user(self):
        device = self.auth.remember_device(self.user["id"])
        for _ in range(10):
            self.assertEqual(self.auth.attempt("ip", "owner", device), 0)
            self.auth.failure("ip", "owner", device)
        self.assertGreater(self.auth.attempt("ip", "owner", device), 0)
        self.attack(10, "other")
        self.assertGreater(self.auth.attempt("ip2", "other", device), 0)  # cookie does not help other accounts

    def test_password_change_forgets_devices(self):
        device = self.auth.remember_device(self.user["id"])
        self.assertEqual(self.auth.trusted_user(device), self.user["id"])
        self.auth.change_password(self.user, PASSWORD, "another-long-password")
        self.assertIsNone(self.auth.trusted_user(device))

    def test_http_login_sets_device_cookie_that_survives_attack(self):
        dashboard.ROOT = self.root
        srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_port}"
        r = requests.post(base + "/login", data={"username": "owner", "password": PASSWORD}, allow_redirects=False)
        self.assertEqual(r.status_code, 303)
        cookies = r.headers.get("Set-Cookie", "")
        self.assertIn("btp_s=", cookies)
        self.assertIn("btp_d=", cookies)
        device = cookies.split("btp_d=")[1].split(";")[0]
        self.attack(150)
        blocked = requests.post(base + "/login", data={"username": "owner", "password": PASSWORD}, allow_redirects=False)
        self.assertEqual(blocked.status_code, 429)
        ok = requests.post(base + "/login", data={"username": "owner", "password": PASSWORD},
                           headers={"Cookie": "btp_d=" + device}, allow_redirects=False)
        self.assertEqual(ok.status_code, 303)
        self.assertIn("btp_s=", ok.headers.get("Set-Cookie", ""))


if __name__ == "__main__":
    unittest.main()
