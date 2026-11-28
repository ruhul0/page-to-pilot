"""Browser OAuth for Google, bounded Drive imports and verified YouTube credentials."""

import base64
import hashlib
import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlencode

import requests

from .studio_store import PUBLIC_URL, Store, new_id

YOUTUBE_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
]
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REDIRECT = PUBLIC_URL + "/oauth/google/callback"


def configure(root, data):
    raw = data.get("client")
    if not isinstance(raw, dict) or "web" not in raw:
        raise ValueError(
            "Upload an OAuth client JSON for a Web application, with the Studio callback URL registered"
        )
    client = raw["web"]
    if not str(client.get("client_id", "")).endswith(".apps.googleusercontent.com") or not client.get(
        "client_secret"
    ):
        raise ValueError("Google client ID or secret is missing")
    if REDIRECT not in client.get("redirect_uris", []):
        raise ValueError("Add this Authorized redirect URI in Google Cloud Console: " + REDIRECT)
    scopes = ["openid", "email"]
    if data.get("youtube", True):
        scopes.extend(YOUTUBE_SCOPES)
    if data.get("drive", True):
        scopes.append(DRIVE_SCOPE)
    store = Store(root)
    store.secret(
        "google-client", {"client_id": client["client_id"], "client_secret": client["client_secret"]}
    )
    return store.put("config", "google-client", {"client_id": client["client_id"], "scopes": scopes})


def begin(root, user_id):
    store = Store(root)
    config = store.get("config", "google-client")
    if not config:
        raise ValueError("Configure your Google OAuth Web client first")
    state = secrets.token_urlsafe(32)
    ident = hashlib.sha256(state.encode()).hexdigest()
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    store.secret("google-flow-" + ident, {"verifier": verifier})
    with store.db() as db:
        db.execute("INSERT INTO oauth(state,user_id,created) VALUES(?,?,?)", (ident, user_id, time.time()))
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(
        {
            "client_id": config["client_id"],
            "redirect_uri": REDIRECT,
            "response_type": "code",
            "scope": " ".join(config["scopes"]),
            "state": state,
            "access_type": "offline",
            "prompt": "consent select_account",
            "include_granted_scopes": "true",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )


def receive(root, state, code):
    if not isinstance(state, str) or len(state) > 200 or not code or len(code) > 4096:
        raise ValueError("Invalid Google authorization response")
    ident = hashlib.sha256(state.encode()).hexdigest()
    store = Store(root)
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM oauth WHERE state=? AND used=0", (ident,)).fetchone()
        if not row or time.time() - row["created"] > 600:
            raise ValueError("This sign-in link expired or was already used. Start a new connection.")
        db.execute("UPDATE oauth SET used=1 WHERE state=?", (ident,))
    secret = store.secret("google-flow-" + ident)
    if not secret:
        raise ValueError("Authorization session not found")
    store.secret("google-flow-" + ident, secret | {"code": code})
    return ident, row["user_id"]


def exchange(root, ident):
    store = Store(root)
    flow = store.secret("google-flow-" + ident)
    client = store.secret("google-client")
    if not flow or not client:
        raise ValueError("Google authorization session expired")
    try:
        response = requests.post(
            TOKEN_URL,
            data={
                "code": flow["code"],
                "code_verifier": flow["verifier"],
                "client_id": client["client_id"],
                "client_secret": client["client_secret"],
                "redirect_uri": REDIRECT,
                "grant_type": "authorization_code",
            },
            timeout=30,
        )
        token = response.json()
        if not response.ok or not token.get("access_token") or not token.get("refresh_token"):
            raise ValueError(
                "Google did not issue an offline login. Start again and grant the requested access."
            )
        who = requests.get(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": "Bearer " + token["access_token"]},
            timeout=20,
        )
        if not who.ok:
            raise ValueError("Google account identity could not be verified")
        identity = who.json()
        connection = new_id("google")
        store.secret(
            connection, token | client | {"expires_at": time.time() + int(token.get("expires_in", 3600))}
        )
        row = store.put(
            "google",
            connection,
            {
                "name": identity.get("email", "Google account"),
                "email": identity.get("email"),
                "connected": True,
                "scopes": token.get("scope", "").split(),
                "channels": [],
            },
        )
        try:
            refresh_destinations(root, connection)
        except ValueError:
            pass
        return "Connected " + row["name"] + ". Select its channel when creating a posting pipeline."
    finally:
        store.secret("google-flow-" + ident, delete=True)


def access(root, ident):
    store = Store(root)
    meta = store.get("google", ident)
    token = store.secret(ident)
    if not meta or not meta.get("connected") or not token:
        raise ValueError("Google account is not connected")
    if token.get("expires_at", 0) < time.time() + 120:
        response = requests.post(
            TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": token["refresh_token"],
                "client_id": token["client_id"],
                "client_secret": token["client_secret"],
            },
            timeout=25,
        )
        fresh = response.json()
        if not response.ok or not fresh.get("access_token"):
            store.put("google", ident, meta | {"connected": False})
            raise ValueError("Google login expired or was revoked. Reconnect this account.")
        token.update(fresh)
        token["expires_at"] = time.time() + int(fresh.get("expires_in", 3600))
        store.secret(ident, token)
    return token


def force_refresh(root, ident):
    """Force a token refresh even when the access token hasn't expired by timestamp."""
    store = Store(root)
    meta = store.get("google", ident)
    token = store.secret(ident)
    if not meta or not token:
        raise ValueError("Google account is not connected")
    response = requests.post(
        TOKEN_URL,
        data={
            "grant_type": "refresh_token",
            "refresh_token": token["refresh_token"],
            "client_id": token["client_id"],
            "client_secret": token["client_secret"],
        },
        timeout=25,
    )
    fresh = response.json()
    if not response.ok or not fresh.get("access_token"):
        store.put("google", ident, meta | {"connected": False})
        raise ValueError("Google login expired or was revoked. Reconnect this account.")
    token.update(fresh)
    token["expires_at"] = time.time() + int(fresh.get("expires_in", 3600))
    store.secret(ident, token)
    return token


def refresh_destinations(root, ident):
    store = Store(root)
    token = access(root, ident)
    response = requests.get(
        "https://www.googleapis.com/youtube/v3/channels",
        params={"part": "id,snippet", "mine": "true"},
        headers={"Authorization": "Bearer " + token["access_token"]},
        timeout=25,
    )
    if response.status_code == 401:
        token = force_refresh(root, ident)
        response = requests.get(
            "https://www.googleapis.com/youtube/v3/channels",
            params={"part": "id,snippet", "mine": "true"},
            headers={"Authorization": "Bearer " + token["access_token"]},
            timeout=25,
        )
    if not response.ok:
        body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
        detail = body.get("error", {}).get("message", "")
        raise ValueError(
            "YouTube channel lookup failed"
            + (": " + detail if detail else "")
            + ". Check the OAuth permissions and YouTube Data API access."
        )
    channels = [{"id": x["id"], "name": x["snippet"]["title"]} for x in response.json().get("items", [])]
    meta = store.get("google", ident)
    store.put("google", ident, meta | {"channels": channels})
    return "Found " + str(len(channels)) + " YouTube channel(s) for this login."


def drive_files(root, ident):
    token = access(root, ident)
    response = requests.get(
        "https://www.googleapis.com/drive/v3/files",
        params={
            "q": "mimeType='application/pdf' and trashed=false",
            "pageSize": 100,
            "fields": "files(id,name,size,modifiedTime)",
            "orderBy": "modifiedTime desc",
        },
        headers={"Authorization": "Bearer " + token["access_token"]},
        timeout=25,
    )
    if response.status_code == 401:
        token = force_refresh(root, ident)
        response = requests.get(
            "https://www.googleapis.com/drive/v3/files",
            params={
                "q": "mimeType='application/pdf' and trashed=false",
                "pageSize": 100,
                "fields": "files(id,name,size,modifiedTime)",
                "orderBy": "modifiedTime desc",
            },
            headers={"Authorization": "Bearer " + token["access_token"]},
            timeout=25,
        )
    if not response.ok:
        raise ValueError("Drive lookup failed. Reconnect with Google Drive read access.")
    return response.json().get("files", [])


def drive_import(root, data):
    from .studio_control import import_book, studio_dir

    file_id = data.get("file_id", "")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{5,200}", file_id):
        raise ValueError("Invalid Drive file ID")
    token = access(root, data["connection"])
    ident = new_id("book")
    folder = studio_dir(root) / "uploads"
    folder.mkdir(exist_ok=True, parents=True)
    path = folder / (ident + ".pdf")
    with requests.get(
        "https://www.googleapis.com/drive/v3/files/" + file_id,
        params={"alt": "media"},
        headers={"Authorization": "Bearer " + token["access_token"]},
        timeout=60,
        stream=True,
    ) as response:
        if not response.ok:
            raise ValueError("Google Drive could not download this PDF")
        count = 0
        try:
            with path.open("wb") as stream:
                for chunk in response.iter_content(65536):
                    count += len(chunk)
                    if count > 50 * 1024 * 1024:
                        raise ValueError("Drive PDF exceeds 50 MB")
                    stream.write(chunk)
            with path.open("rb") as stream:
                if stream.read(5) != b"%PDF-":
                    raise ValueError("The Drive file is not a PDF")
            return import_book(Path(root), {"id": ident, "title": str(data.get("title", "Drive book"))[:150]})
        finally:
            path.unlink(missing_ok=True)


def disconnect(root, ident):
    store = Store(root)
    if any(p.get("google_connection") == ident and p.get("enabled") for p in store.all("pipelines")):
        raise ValueError("Pause pipelines using this Google account before disconnecting it")
    token = store.secret(ident)
    if token:
        try:
            requests.post(
                "https://oauth2.googleapis.com/revoke",
                params={"token": token.get("refresh_token") or token.get("access_token")},
                timeout=20,
            )
        except requests.RequestException:
            pass
    store.secret(ident, delete=True)
    store.remove("google", ident)
    return "Google account disconnected from Studio"
