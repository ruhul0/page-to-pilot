"""Named accounts, scrypt passwords, authorization and persistent throttles."""

import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

SESSION_LIFE = 7 * 86400
IDLE_LIFE = 86400
WINDOW = 900
DEVICE_LIFE = 90 * 86400
LIMIT_IP, LIMIT_USER, LIMIT_GLOBAL, LIMIT_DEVICE = 5, 10, 100, 10
ROLES = {"admin", "editor", "viewer"}
ADMIN_ACTIONS = {
    "settings",
    "rules",
    "improve_rules",
    "delete_episode",
    "delete_book",
    "publish_approve",
    "publish_refresh",
    "publish_prepare",
    "provider_start",
    "provider_disconnect",
    "provider_refresh",
    "package_install",
    "package_save",
    "package_remove",
    "roles_save",
    "pipeline_save",
    "pipeline_remove",
    "pipeline_toggle",
    "google_exchange",
    "google_disconnect",
    "destination_check",
    "retry_blocked",
    "drive_import",
    "series_approve",
    "series_continue",
    "series_write_all",
    "skill_improve",
}


def hash_password(password):
    if not isinstance(password, str) or not 12 <= len(password) <= 256:
        raise ValueError("Use a password between 12 and 256 characters")
    salt = secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()
    return f"scrypt$16384$8$1${salt}${digest}"


def verify_password(password, encoded):
    try:
        algorithm, n, r, p, salt, digest = encoded.split("$")
        if algorithm != "scrypt" or (int(n), int(r), int(p)) != (16384, 8, 1):
            return False
        actual = hashlib.scrypt(str(password).encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()
        return hmac.compare_digest(actual, digest)
    except (ValueError, TypeError):
        return False


DUMMY = hash_password("unusable-unknown-user-password")


class Auth:
    def __init__(self, root):
        self.root = Path(root)
        folder = self.root / "state/studio"
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / "auth.sqlite3"
        with self.db() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE,
                    password TEXT NOT NULL, role TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
                    created REAL NOT NULL, last_login REAL
                );
                CREATE TABLE IF NOT EXISTS login_attempts(ip TEXT, subject TEXT, at REAL);
                CREATE INDEX IF NOT EXISTS login_attempt_time ON login_attempts(at);
                CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, created REAL, seen REAL, user_id INTEGER);
                CREATE TABLE IF NOT EXISTS account_audit(id INTEGER PRIMARY KEY, at REAL, actor INTEGER, action TEXT, target TEXT);
                CREATE TABLE IF NOT EXISTS trusted_devices(id TEXT PRIMARY KEY, user_id INTEGER, created REAL, used REAL);
            """)
            if "device" not in {x[1] for x in db.execute("PRAGMA table_info(login_attempts)")}:
                db.execute("ALTER TABLE login_attempts ADD COLUMN device TEXT DEFAULT ''")
            columns = {x[1] for x in db.execute("PRAGMA table_info(sessions)")}
            if "user_id" not in columns:
                db.execute("ALTER TABLE sessions ADD COLUMN user_id INTEGER")
                db.execute("DELETE FROM sessions")
        self.bootstrap()

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def bootstrap(self):
        with self.db() as db:
            if db.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
                return
        path = self.root / ".secrets/studio_login.txt"
        if not path.exists():
            return
        password = next(
            (x.split(":", 1)[1].strip() for x in path.read_text().splitlines() if x.startswith("password:")),
            "",
        )
        if not password:
            return
        # Preserve the existing private owner password during the account migration.
        encoded = hash_password(password) if len(password) >= 12 else DUMMY
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
                db.execute(
                    "INSERT INTO users(username,password,role,created) VALUES(?,?,?,?)",
                    ("admin", encoded, "admin", time.time()),
                )

    @staticmethod
    def username(value):
        value = str(value).strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{2,31}", value):
            raise ValueError("Usernames need 3–32 letters, numbers, dots, underscores or hyphens")
        return value

    @staticmethod
    def _keys(ip, username, device=""):
        h = lambda v: hashlib.sha256(str(v).encode()).hexdigest()
        return h(ip), h(str(username).strip().lower()), h("device:" + device) if device else ""

    def trusted_user(self, device):
        """User ID remembered for this browser, or None."""
        if not device or len(device) > 100:
            return None
        with self.db() as db:
            row = db.execute(
                """SELECT d.user_id FROM trusted_devices d JOIN users u ON u.id=d.user_id
                WHERE d.id=? AND d.created>? AND u.active=1""",
                (self.digest(device), time.time() - DEVICE_LIFE),
            ).fetchone()
        return row[0] if row else None

    def attempt(self, ip, username="", device=""):
        """Seconds to wait before another password check is allowed (0 = allowed).

        A browser that has signed in to this account before (trusted device) is limited only by its own
        failures, so strangers guessing from elsewhere cannot lock the owner out. Unknown browsers are
        limited per IP, per username and globally. Only failures count.
        """
        now = time.time()
        ip_key, user_key, device_key = self._keys(ip, username, device)
        trusted = self.trusted_user(device)
        with self.db() as db:
            db.execute("DELETE FROM login_attempts WHERE at<?", (now - WINDOW,))
            if trusted is not None:
                row = db.execute("SELECT username FROM users WHERE id=?", (trusted,)).fetchone()
                if row and row[0] == str(username).strip().lower():
                    n, first = db.execute("SELECT COUNT(*),MIN(at) FROM login_attempts WHERE device=?", (device_key,)).fetchone()
                    return max(1, int(first + WINDOW - now)) if n >= LIMIT_DEVICE else 0
            checks = [
                ("ip=? AND device=''", (ip_key,), LIMIT_IP),
                ("subject=? AND device=''", (user_key,), LIMIT_USER),
                ("device=''", (), LIMIT_GLOBAL),
            ]
            for where, args, limit in checks:
                n, first = db.execute(f"SELECT COUNT(*),MIN(at) FROM login_attempts WHERE {where}", args).fetchone()
                if n >= limit:
                    return max(1, int(first + WINDOW - now))
        return 0

    def failure(self, ip, username="", device=""):
        ip_key, user_key, device_key = self._keys(ip, username, device)
        trusted = self.trusted_user(device)
        with self.db() as db:
            row = db.execute("SELECT username FROM users WHERE id=?", (trusted,)).fetchone() if trusted else None
            own = bool(row) and row[0] == str(username).strip().lower()
            db.execute("INSERT INTO login_attempts(ip,subject,at,device) VALUES(?,?,?,?)",
                       (ip_key, user_key, time.time(), device_key if own else ""))

    def remember_device(self, user_id):
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self.db() as db:
            db.execute("DELETE FROM trusted_devices WHERE created<?", (now - DEVICE_LIFE,))
            db.execute("INSERT INTO trusted_devices VALUES(?,?,?,?)", (self.digest(token), user_id, now, now))
        return token

    def forget_devices(self, db, user_id):
        db.execute("DELETE FROM trusted_devices WHERE user_id=?", (user_id,))

    def login(self, username, password, ip):
        name = str(username).strip().lower()
        with self.db() as db:
            row = db.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone()
        valid = verify_password(password, row["password"] if row else DUMMY)
        if not valid or not row or not row["active"]:
            return None
        return self.create(ip, row["id"])

    def create(self, ip, user_id=None):
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self.db() as db:
            if user_id is None:
                row = db.execute(
                    "SELECT id FROM users WHERE role='admin' AND active=1 ORDER BY id LIMIT 1"
                ).fetchone()
                if not row:
                    raise ValueError("No active administrator")
                user_id = row[0]
            user = db.execute("SELECT * FROM users WHERE id=? AND active=1", (user_id,)).fetchone()
            if not user:
                raise ValueError("Account is disabled")
            db.execute("DELETE FROM login_attempts WHERE ip=?", (hashlib.sha256(ip.encode()).hexdigest(),))
            db.execute(
                "DELETE FROM login_attempts WHERE subject=? AND ip=?",
                (hashlib.sha256(user["username"].encode()).hexdigest(), hashlib.sha256(ip.encode()).hexdigest()),
            )
            db.execute(
                "DELETE FROM sessions WHERE created<? OR seen<?", (now - SESSION_LIFE, now - IDLE_LIFE)
            )
            db.execute(
                "INSERT INTO sessions(id,created,seen,user_id) VALUES(?,?,?,?)",
                (self.digest(token), now, now, user_id),
            )
            db.execute("UPDATE users SET last_login=? WHERE id=?", (now, user_id))
        return token

    @staticmethod
    def digest(token):
        return hashlib.sha256(token.encode()).hexdigest()

    @staticmethod
    def csrf(token):
        return hashlib.sha256((token + ":csrf").encode()).hexdigest()

    def user(self, token):
        if not token or len(token) > 100:
            return None
        now = time.time()
        with self.db() as db:
            row = db.execute(
                """SELECT u.id,u.username,u.role,s.created,s.seen FROM sessions s
                JOIN users u ON u.id=s.user_id WHERE s.id=? AND u.active=1""",
                (self.digest(token),),
            ).fetchone()
            if not row or row["created"] < now - SESSION_LIFE or row["seen"] < now - IDLE_LIFE:
                return None
            db.execute("UPDATE sessions SET seen=? WHERE id=?", (now, self.digest(token)))
        return {k: row[k] for k in ("id", "username", "role")}

    def valid(self, token):
        return bool(self.user(token))

    def user_by_id(self, ident):
        with self.db() as db:
            row = db.execute(
                "SELECT id,username,role FROM users WHERE id=? AND active=1", (ident,)
            ).fetchone()
        return dict(row) if row else None

    def revoke(self, token):
        with self.db() as db:
            db.execute("DELETE FROM sessions WHERE id=?", (self.digest(token),))

    def users(self):
        with self.db() as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT id,username,role,active,created,last_login FROM users ORDER BY id"
                )
            ]

    def manage(self, actor, data):
        if not actor or actor["role"] != "admin":
            raise PermissionError("Administrator access required")
        action = data.get("action")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if action == "create":
                name = self.username(data.get("username", ""))
                role = data.get("role", "viewer")
                if role not in ROLES:
                    raise ValueError("Invalid account role")
                try:
                    db.execute(
                        "INSERT INTO users(username,password,role,created) VALUES(?,?,?,?)",
                        (name, hash_password(data.get("password")), role, time.time()),
                    )
                except sqlite3.IntegrityError:
                    raise ValueError("That username already exists") from None
                target = name
            else:
                ident = int(data.get("id", 0))
                row = db.execute("SELECT * FROM users WHERE id=?", (ident,)).fetchone()
                if not row:
                    raise ValueError("Account not found")
                target = row["username"]
                if action == "delete" and data.get("confirm") != target:
                    raise ValueError("Type the username to confirm account deletion")
                if action in {"delete", "disable", "role"}:
                    remaining = db.execute(
                        "SELECT COUNT(*) FROM users WHERE role='admin' AND active=1 AND id!=?", (ident,)
                    ).fetchone()[0]
                    removes_admin = action in {"delete", "disable"} or data.get("role") != "admin"
                    if row["role"] == "admin" and row["active"] and removes_admin and not remaining:
                        raise ValueError("Keep at least one active administrator")
                    if ident == actor["id"] and action in {"delete", "disable"}:
                        raise ValueError("You cannot delete or disable your current account")
                if action == "delete":
                    db.execute("DELETE FROM users WHERE id=?", (ident,))
                elif action in {"disable", "enable"}:
                    db.execute("UPDATE users SET active=? WHERE id=?", (int(action == "enable"), ident))
                elif action == "role":
                    if data.get("role") not in ROLES:
                        raise ValueError("Invalid account role")
                    db.execute("UPDATE users SET role=? WHERE id=?", (data["role"], ident))
                elif action == "password":
                    db.execute(
                        "UPDATE users SET password=? WHERE id=?", (hash_password(data.get("password")), ident)
                    )
                else:
                    raise ValueError("Unknown account action")
                db.execute("DELETE FROM sessions WHERE user_id=?", (ident,))
                if action in {"delete", "disable", "password"}:
                    self.forget_devices(db, ident)
            db.execute(
                "INSERT INTO account_audit(at,actor,action,target) VALUES(?,?,?,?)",
                (time.time(), actor["id"], action, target),
            )
        return "Account updated"

    def change_password(self, actor, old, new):
        with self.db() as db:
            row = db.execute("SELECT password FROM users WHERE id=? AND active=1", (actor["id"],)).fetchone()
            if not row or not verify_password(old, row[0]):
                raise ValueError("Current password did not match")
            db.execute("UPDATE users SET password=? WHERE id=?", (hash_password(new), actor["id"]))
            db.execute("DELETE FROM sessions WHERE user_id=?", (actor["id"],))
            self.forget_devices(db, actor["id"])


def authorize(user, action):
    if not user:
        raise PermissionError("Sign in to continue")
    if user["role"] == "viewer" or (action in ADMIN_ACTIONS and user["role"] != "admin"):
        raise PermissionError(
            "This action requires an administrator"
            if action in ADMIN_ACTIONS
            else "This account is read-only"
        )
