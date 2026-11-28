"""Publishing adapters using only the immutable job's pinned destinations."""

import dataclasses
import json

import requests

from .studio_store import Store, new_id


def connect_facebook(root, data):
    page = str(data.get("page_id", ""))
    token = data.get("token", "")
    if not page.isdigit() or not isinstance(token, str) or len(token) < 20:
        raise ValueError("Enter the Page ID and a valid Facebook Page access token")
    response = requests.get(
        "https://graph.facebook.com/v27.0/me",
        params={"fields": "id,name"},
        headers={"Authorization": "Bearer " + token},
        timeout=25,
    )
    result = response.json()
    if not response.ok or result.get("id") != page:
        raise ValueError("The token does not authorize the selected Facebook Page")
    ident = new_id("facebook")
    store = Store(root)
    store.secret(ident, {"token": token})
    return store.put(
        "facebook", ident, {"name": result.get("name", page), "page_id": page, "connected": True}
    )


def youtube_client(root, policy):
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    from .studio_google import access

    data = access(root, policy["google_connection"])
    creds = Credentials(
        token=data["access_token"],
        refresh_token=data["refresh_token"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=data["client_id"],
        client_secret=data["client_secret"],
    )
    client = build("youtube", "v3", credentials=creds, cache_discovery=False)
    channels = client.channels().list(part="id", mine=True).execute().get("items", [])
    if [x["id"] for x in channels] != [policy["youtube_channel"]]:
        raise ValueError(
            "The Google login does not select the reviewed YouTube channel. Reconnect it as the channel owner."
        )
    return client


def facebook_config(cfg, policy):
    store = Store(cfg.root)
    meta = store.get("facebook", policy["facebook_connection"])
    secret = store.secret(policy["facebook_connection"])
    if not meta or not secret:
        raise ValueError("Facebook Page connection was removed")
    return dataclasses.replace(cfg, page_token=secret["token"], facebook_api_page_id=meta["page_id"])


def preflight(cfg, job, platform):
    from .publish import check_page

    policy = json.loads(job["metadata"])["posting_policy"]
    from .studio_pipelines import current_policy

    if not current_policy(cfg.root, policy):
        raise ValueError("The posting pipeline changed or was paused")
    if platform not in policy["platforms"]:
        raise ValueError("Destination was not included in the approved policy")
    if platform == "youtube":
        youtube_client(cfg.root, policy)
    else:
        check_page(facebook_config(cfg, policy))


def send(cfg, job, platform):
    from googleapiclient.http import MediaFileUpload

    from .publish import facebook

    policy = json.loads(job["metadata"])["posting_policy"]
    if platform == "facebook":
        return facebook(facebook_config(cfg, policy), job)
    client = youtube_client(cfg.root, policy)
    result = (
        client.videos()
        .insert(
            part="snippet,status",
            body={
                "snippet": {
                    "title": job["title"],
                    "description": job["description"],
                    "categoryId": "24",
                    "defaultLanguage": "en-US",
                },
                "status": {
                    "privacyStatus": "private",
                    "publishAt": job["publish_at"],
                    "selfDeclaredMadeForKids": False,
                    "containsSyntheticMedia": True,
                },
            },
            media_body=MediaFileUpload(job["media"], mimetype="video/mp4", resumable=True),
        )
        .execute(num_retries=0)
    )
    if not result.get("id"):
        raise ValueError("YouTube did not return a video ID")
    return {
        "id": result["id"],
        "url": "https://youtube.com/watch?v=" + result["id"],
        "publish_at": job["publish_at"],
    }
