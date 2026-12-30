import base64
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

import httpx
from sqlalchemy.engine import Engine

from utils.http_utils import format_api_error, parse_error_detail, twitter_api_error_extra
from utils.text_utils import strip_trailing_patterns
from apis.helpers import media_content_type
from apis.types import MediaItem, OutboundPost, Post, PublishResult
from utils.posts import sort_chronologically
from config import NETWORK_TWITTER, TWITTER_APP, TWITTER_FETCH_PAGE_SIZE
from db.accounts import (
    Account,
    find_account,
    save_account,
    get_all_credentials,
    set_credentials,
)

logger = logging.getLogger(__name__)

AUTH_HELP = """\
Configure X (Twitter) account for mesh sync.

You will be asked for:
  1. OAuth 2.0 user access token for publishing, or an app-only bearer token for reading
  2. Username — your @handle without the @ (e.g. "vas3k")

Credentials are stored per account label in the local SQLite database.

Note: X API v2 is pay-per-use. Reading your own timeline is an "owned read"
(~$0.001 per post). Watch mode only polls recent posts to keep costs low.
Use --since for one-off backfills.
"""

TWEET_FIELDS = (
    "created_at,conversation_id,referenced_tweets,attachments,text,in_reply_to_user_id"
)
MEDIA_FIELDS = "url,type,variants,alt_text,preview_image_url"
EXPANSIONS = "attachments.media_keys"
MEDIA_UPLOAD_URL = "https://upload.twitter.com/1.1/media/upload.json"

_TRAILING_TCO = re.compile(r"\s+https?://t\.co/\w+\s*$", re.IGNORECASE)
_TRAILING_STATUS_URL = re.compile(
    r"\s+https?://(?:twitter\.com|x\.com)/\S+\s*$", re.IGNORECASE
)


def _parse_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _should_fetch_next_page(
    tweets: list[dict[str, Any]],
    since_utc: datetime | None,
    *,
    page_size: int = TWITTER_FETCH_PAGE_SIZE,
) -> bool:
    """Fetch another page only when this one is full and every tweet is newer than since."""
    if len(tweets) < page_size:
        return False
    if since_utc is None:
        return True
    return all(
        _parse_datetime(tweet["created_at"]) >= since_utc for tweet in tweets
    )


def _best_video_url(media: dict[str, Any]) -> str | None:
    variants = media.get("variants") or []
    mp4s = [
        v for v in variants if v.get("url") and "mp4" in v.get("content_type", "")
    ]
    if not mp4s:
        return None
    mp4s.sort(key=lambda v: v.get("bit_rate") or 0, reverse=True)
    return mp4s[0]["url"]


def _media_url(media: dict[str, Any]) -> str | None:
    media_type = media.get("type", "photo")
    if media_type == "photo":
        return media.get("url")
    if media_type in ("video", "animated_gif"):
        return _best_video_url(media) or media.get("preview_image_url")
    return media.get("url")


def _extract_media(tweet: dict[str, Any], includes: dict[str, Any]) -> list[MediaItem]:
    media_keys = (tweet.get("attachments") or {}).get("media_keys") or []
    media_lookup = {m["media_key"]: m for m in includes.get("media") or []}
    items: list[MediaItem] = []

    for key in media_keys:
        media = media_lookup.get(key)
        if not media:
            logger.warning("Tweet %s: media key %s not in includes", tweet.get("id"), key)
            continue
        media_type = media.get("type", "photo")
        url = _media_url(media)
        if not url:
            logger.warning("Tweet %s: no URL for media type %s", tweet.get("id"), media_type)
            continue
        items.append(
            MediaItem(
                url=url,
                media_type=media_type,
                alt_text=media.get("alt_text"),
            )
        )
    return items


def _strip_trailing_links(text: str, *, has_media: bool) -> str:
    patterns = [_TRAILING_STATUS_URL]
    if has_media:
        patterns.append(_TRAILING_TCO)
    return strip_trailing_patterns(text, patterns)


def _skip_reason(tweet: dict[str, Any]) -> str | None:
    if tweet.get("text", "").lstrip().startswith("@"):
        return "at_reply"
    for ref in tweet.get("referenced_tweets") or []:
        ref_type = ref.get("type")
        if ref_type == "retweeted":
            return "retweet"
        if ref_type == "quoted":
            return "quote"
    if tweet.get("text", "").startswith("RT @"):
        return "retweet"
    return None


def _tweet_to_post(tweet: dict[str, Any], includes: dict[str, Any], author_id: str) -> Post:
    in_reply_to_id = None
    for ref in tweet.get("referenced_tweets") or []:
        if ref.get("type") == "replied_to":
            in_reply_to_id = ref.get("id")
            break

    conversation_id = tweet.get("conversation_id") or tweet["id"]
    in_reply_to_user_id = tweet.get("in_reply_to_user_id")
    media = _extract_media(tweet, includes)
    text = _strip_trailing_links(tweet.get("text", ""), has_media=bool(media))

    return Post(
        id=str(tweet["id"]),
        text=text,
        created_at=_parse_datetime(tweet["created_at"]),
        conversation_id=str(conversation_id),
        author_id=str(author_id),
        media=media,
        in_reply_to_id=str(in_reply_to_id) if in_reply_to_id else None,
        in_reply_to_user_id=str(in_reply_to_user_id) if in_reply_to_user_id else None,
        is_thread_root=str(conversation_id) == str(tweet["id"]),
    )


def _require_creds(engine: Engine, account_id: int) -> dict[str, str]:
    creds = get_all_credentials(engine, account_id)
    missing = [k for k in ("bearer_token", "user_id", "username") if not creds.get(k)]
    if missing:
        raise RuntimeError(
            f"X account {account_id} not configured (missing: {', '.join(missing)}). "
            "Run: uv run python main.py --auth=twitter"
        )
    return creds


async def ensure_session(engine: Engine, account_id: int) -> dict[str, str]:
    creds = _require_creds(engine, account_id)
    if not creds.get("refresh_token"):
        return creds
    if float(creds.get("expires_at", "0")) > time.time() + 300:
        return creds
    if not creds.get("client_id"):
        raise RuntimeError("X OAuth refresh requires the client ID")

    auth = httpx.BasicAuth(creds["client_id"], creds["client_secret"]) if creds.get("client_secret") else None
    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.post(
            "https://api.x.com/2/oauth2/token", auth=auth,
            data={"grant_type": "refresh_token", "refresh_token": creds["refresh_token"],
                  "client_id": creds["client_id"]},
        )
    if not response.is_success:
        raise RuntimeError(f"X OAuth refresh failed (HTTP {response.status_code}); credentials retained")
    data = response.json()
    if not data.get("access_token") or not data.get("expires_in"):
        raise RuntimeError("X OAuth refresh returned incomplete credentials")
    renewed = {
        "bearer_token": data["access_token"],
        "refresh_token": data.get("refresh_token", creds["refresh_token"]),
        "expires_at": str(time.time() + float(data["expires_in"])),
    }
    set_credentials(engine, account_id, renewed)
    return {**creds, **renewed}


class TwitterCreditsDepleted(RuntimeError):
    pass


class TwitterPublishForbidden(RuntimeError):
    pass


def check_twitter_response(response: httpx.Response) -> None:
    if response.is_success:
        return

    message = format_api_error(
        "X", response.status_code, parse_error_detail(response), extra=twitter_api_error_extra,
    )
    if response.status_code == 402:
        raise TwitterCreditsDepleted(message)
    if response.status_code == 403 and response.request.method == "POST":
        raise TwitterPublishForbidden(f"HTTP 403 on {response.request.url.path}")
    raise RuntimeError(message)


async def _api_get(
    bearer_token: str,
    path: str,
    params: dict[str, str] | None = None,
) -> dict[str, Any]:
    url = f"{TWITTER_APP.api_base_url}{path}"
    headers = {"Authorization": f"Bearer {bearer_token}"}
    async with httpx.AsyncClient(timeout=60.0) as client:
        response = await client.get(url, headers=headers, params=params)
        check_twitter_response(response)
        return response.json()


def _twitter_media_type(item: MediaItem, raw: bytes) -> tuple[str, str]:
    if item.media_type == "photo":
        return media_content_type(item, raw), "tweet_image"
    if item.media_type == "animated_gif":
        return "video/mp4", "tweet_gif"
    return "video/mp4", "tweet_video"


async def _upload_media(
    client: httpx.AsyncClient,
    bearer_token: str,
    raw: bytes,
    item: MediaItem,
) -> str:
    content_type, category = _twitter_media_type(item, raw)
    headers = {"Authorization": f"Bearer {bearer_token}"}

    if item.media_type == "photo":
        response = await client.post(
            f"{TWITTER_APP.api_base_url}/media/upload", headers=headers,
            data={"media_category": category, "media_type": content_type},
            files={"media": ("preview.png" if content_type == "image/png" else "preview.jpg", raw, content_type)},
        )
        check_twitter_response(response)
        return str(response.json()["data"]["id"])

    init = await client.post(
        MEDIA_UPLOAD_URL,
        headers=headers,
        data={
            "command": "INIT",
            "total_bytes": len(raw),
            "media_type": content_type,
            "media_category": category,
        },
    )
    check_twitter_response(init)
    media_id = init.json()["media_id_string"]

    append = await client.post(
        MEDIA_UPLOAD_URL,
        headers=headers,
        data={
            "command": "APPEND",
            "media_id": media_id,
            "segment_index": 0,
            "media_data": base64.b64encode(raw).decode("ascii"),
        },
    )
    check_twitter_response(append)

    finalize = await client.post(
        MEDIA_UPLOAD_URL,
        headers=headers,
        data={"command": "FINALIZE", "media_id": media_id},
    )
    check_twitter_response(finalize)
    return str(media_id)


async def authenticate(engine: Engine, label: str = "default", *, project_id: int = 1, sync_role: str | None = None, credentials: dict[str, str] | None = None) -> Account:
    report = print if credentials is None else logger.info
    if credentials is None:
        print(AUTH_HELP)
    bearer_token = (credentials.get("bearer_token", "") if credentials is not None else input("Bearer Token: ")).strip()
    username = (credentials.get("username", "") if credentials is not None else input("Username (without @): ")).strip().lstrip("@")

    if not bearer_token or not username:
        raise RuntimeError("Bearer token and username are required.")

    existing = find_account(engine, NETWORK_TWITTER, label, project_id=project_id)
    if sync_role is None and existing:
        sync_role = existing.sync_role

    path = f"/users/by/username/{username}" if sync_role == "source_only" else "/users/me"
    profile = await _api_get(bearer_token, path)
    user = profile.get("data")
    if not user or user["username"].casefold() != username.casefold():
        raise ValueError("X token does not match the selected username.")
    if existing and existing.remote_id != str(user["id"]) and get_all_credentials(engine, existing.id).get("refresh_token"):
        raise ValueError("Use a separate label for another X account with its own OAuth credentials.")

    creds = {
        "bearer_token": bearer_token,
        "user_id": str(user["id"]),
        "username": user["username"],
    }

    account = save_account(engine, NETWORK_TWITTER, label, str(user["id"]), creds, project_id=project_id, sync_role=sync_role)
    report(f"Configured {account.network}/{account.label}")
    return account


async def fetch_posts(
    engine: Engine,
    account_id: int,
    since: datetime | None = None,
    include_replies: bool = True,
    max_pages: int | None = None,
) -> list[Post]:
    creds = await ensure_session(engine, account_id)
    bearer_token = creds["bearer_token"]
    user_id = creds["user_id"]

    base_params: dict[str, str] = {
        "max_results": str(TWITTER_FETCH_PAGE_SIZE),
        "tweet.fields": TWEET_FIELDS,
        "expansions": EXPANSIONS,
        "media.fields": MEDIA_FIELDS,
    }
    since_utc = since.astimezone(timezone.utc) if since else None
    if since_utc:
        base_params["start_time"] = since_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    base_params["exclude"] = "retweets"
    if not include_replies:
        base_params["exclude"] = "replies,retweets"

    all_posts: list[Post] = []
    skipped: dict[str, int] = {"retweet": 0, "quote": 0, "at_reply": 0}
    raw_count = 0
    page = 0
    pagination_token: str | None = None

    while True:
        page += 1
        params = dict(base_params)
        if pagination_token:
            params["pagination_token"] = pagination_token

        data = await _api_get(
            bearer_token,
            f"/users/{user_id}/tweets",
            params=params,
        )

        tweets = data.get("data") or []
        includes = data.get("includes") or {}
        raw_count += len(tweets)

        for tweet in tweets:
            if since_utc:
                created_at = _parse_datetime(tweet["created_at"])
                if created_at < since_utc:
                    continue
            reason = _skip_reason(tweet)
            if reason:
                skipped[reason] = skipped.get(reason, 0) + 1
                continue
            all_posts.append(_tweet_to_post(tweet, includes, user_id))

        meta = data.get("meta") or {}
        pagination_token = meta.get("next_token")
        if not _should_fetch_next_page(tweets, since_utc):
            break
        if max_pages is not None and page >= max_pages:
            break
        if not pagination_token:
            break

    return sort_chronologically(all_posts)


async def download_media(
    media: MediaItem, engine: Engine, account_id: int
) -> bytes:
    creds = await ensure_session(engine, account_id)
    bearer_token = creds["bearer_token"]
    async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
        response = await client.get(media.url)
        if response.status_code in (401, 403) and bearer_token:
            response = await client.get(
                media.url,
                headers={"Authorization": f"Bearer {bearer_token}"},
            )
        response.raise_for_status()
        return response.content


async def publish_outbound(
    engine: Engine,
    account_id: int,
    outbound: OutboundPost,
    media_bytes: list[bytes] | None = None,
    *,
    reply_to: str | None = None,
) -> PublishResult:
    creds = await ensure_session(engine, account_id)
    bearer_token = creds["bearer_token"]
    text = outbound.text or ""
    media = outbound.media
    bytes_list = media_bytes or []
    if len(media) != len(bytes_list):
        raise RuntimeError("X media upload mismatch: missing or unexpected attachment data")

    async with httpx.AsyncClient(timeout=120.0) as client:
        media_ids: list[str] = []
        for item, raw in zip(media, bytes_list):
            media_ids.append(await _upload_media(client, bearer_token, raw, item))

        payload: dict[str, Any] = {"text": text}
        if media_ids:
            payload["media"] = {"media_ids": media_ids}
        if reply_to:
            payload["reply"] = {"in_reply_to_tweet_id": reply_to}

        response = await client.post(
            f"{TWITTER_APP.api_base_url}/tweets",
            headers={"Authorization": f"Bearer {bearer_token}"},
            json=payload,
        )
        check_twitter_response(response)
        tweet_id = response.json().get("data", {}).get("id")
        if not tweet_id:
            raise RuntimeError("X post tweet: missing id in response")
        post_id = str(tweet_id)
        return PublishResult(post_id=post_id, reply_ref=post_id)
