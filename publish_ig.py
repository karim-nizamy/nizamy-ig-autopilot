#!/usr/bin/env python3
"""Nizamy Autopilot publisher for Instagram & Facebook Page using Meta Graph API.

Supports simultaneous publishing to Instagram (`@nizamy.app`) and Facebook Page
(`نظامي - Nizamy`) across 4 modes (post, carousel, story, reel), automatic
PNG/WebP/BMP -> JPEG (92%) conversion, public URL verification / optional GitHub
Contents API upload, Cairo-timezone scheduling with a strict `approved: true`
gate, independent `ig_published`/`fb_published` tracking, Facebook duplicate
detection via recent posts, and structured logging to `published_log.json`.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from PIL import Image, ImageOps

from tiktok_publisher import TikTokPublisher, has_tiktok_credentials

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional fallback
    load_dotenv = None

try:
    from zoneinfo import ZoneInfo

    CAIRO_TZ = ZoneInfo("Africa/Cairo")
except Exception:  # pragma: no cover - fallback when tzdata is absent
    CAIRO_TZ = timezone(timedelta(hours=2), name="Africa/Cairo")

DEFAULT_MEDIA_BASE_URL = "https://karim-nizamy.github.io/nizamy-ig-autopilot/ig_queue/"
DEFAULT_GRAPH_VERSION = "v21.0"
DEFAULT_FB_PAGE_ID = "1491203177416349"
IMAGE_CONVERT_EXTS = {".png", ".webp", ".bmp"}
IMAGE_JPEG_EXTS = {".jpg", ".jpeg"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v"}
VALID_MODES = {"post", "carousel", "story", "reel"}
TT_DONE_STATUSES = {"draft_sent", "skipped_unsupported", "skipped_video_carousel"}
MAX_RETRIES = 3


class MetaAPIError(RuntimeError):
    """Raised when the Meta Graph API returns an error response or failed container."""


def load_env_with_fallback(env_path: Path) -> None:
    """Load `.env` without overriding existing environment variables."""
    if not env_path.is_file():
        return
    if load_dotenv is not None:
        load_dotenv(dotenv_path=env_path, override=False)
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


def now_cairo() -> datetime:
    """Return the current datetime in Africa/Cairo timezone."""
    return datetime.now(CAIRO_TZ)


def parse_cairo_dt(value: str) -> datetime:
    """Parse an ISO-8601 timestamp and normalize it to Africa/Cairo timezone."""
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=CAIRO_TZ)
    return dt.astimezone(CAIRO_TZ)


def atomic_write_json(path: Path, data: Any) -> None:
    """Write UTF-8 JSON atomically using a temporary file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp_path.write_text(payload, encoding="utf-8")
    tmp_path.replace(path)


def read_json_list(path: Path) -> list[dict[str, Any]]:
    """Load a JSON array file; return an empty list if missing."""
    if not path.is_file():
        return []
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ValueError(f"Expected a JSON array in {path}")
    return data


def append_log_entry(log_path: Path, entry: dict[str, Any]) -> None:
    """Append a publish/error record to `published_log.json`."""
    records = read_json_list(log_path)
    records.append(entry)
    atomic_write_json(log_path, records)


def sync_dashboard_html(
    queue: list[dict[str, Any]],
    *,
    log_records: list[dict[str, Any]] | None = None,
    repo_root: Path = Path("."),
) -> None:
    """Sync FALLBACK_QUEUE (and optional FALLBACK_LOG) in code_artifact.html and schedule.html."""
    try:
        code_path = repo_root / "code_artifact.html"
        sched_path = repo_root / "schedule.html"
        source_path = code_path if code_path.is_file() else sched_path
        if not source_path.is_file():
            return

        html = source_path.read_text(encoding="utf-8-sig")
        compact_queue = json.dumps(queue, ensure_ascii=False, separators=(",", ":"))
        queue_pattern = re.compile(r"^([ \t]*const FALLBACK_QUEUE\s*=\s*)\[.*\];(\r?)$", re.MULTILINE)
        updated, count = queue_pattern.subn(
            lambda m: f"{m.group(1)}{compact_queue};{m.group(2)}", html, count=1
        )
        if count != 1:
            return

        if log_records is not None:
            compact_log = json.dumps(log_records, ensure_ascii=False, separators=(",", ":"))
            log_pattern = re.compile(r"^([ \t]*const FALLBACK_LOG\s*=\s*)\[.*\];(\r?)$", re.MULTILINE)
            updated, _ = log_pattern.subn(
                lambda m: f"{m.group(1)}{compact_log};{m.group(2)}", updated, count=1
            )

        for target in (code_path, sched_path):
            tmp = target.with_suffix(target.suffix + ".tmp")
            tmp.write_text(updated, encoding="utf-8")
            tmp.replace(target)
    except Exception as exc:
        print(f"[warn][dashboard] Failed to sync HTML snapshots: {exc}", file=sys.stderr)


def convert_to_jpeg(path: Path, quality: int = 92) -> Path:
    """Convert PNG/WebP/BMP images to RGB JPEG (quality=92). Keep existing JPEGs as-is."""
    suffix = path.suffix.lower()
    if suffix in IMAGE_JPEG_EXTS:
        return path
    if suffix not in IMAGE_CONVERT_EXTS:
        raise ValueError(f"Unsupported image format for conversion: {path.name}")

    jpg_path = path.with_suffix(".jpg")
    with Image.open(path) as raw_img:
        img = ImageOps.exif_transpose(raw_img)
        has_alpha = img.mode in ("RGBA", "LA") or (
            img.mode == "P" and "transparency" in img.info
        )
        if has_alpha:
            rgba = img.convert("RGBA")
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.split()[3])
            rgb = background
        elif img.mode != "RGB":
            rgb = img.convert("RGB")
        else:
            rgb = img
        rgb.save(
            jpg_path,
            format="JPEG",
            quality=quality,
            optimize=True,
            progressive=False,
        )
    print(f"[image] Converted {path.name} -> {jpg_path.name} (JPEG {quality}%)")
    return jpg_path


def normalize_collaborators(raw: Any, mode: str) -> list[str]:
    """Validate and normalize optional Instagram collaborator usernames."""
    if raw is None or raw == [] or raw == "":
        return []
    if not isinstance(raw, list):
        raise ValueError("Field 'collaborators' must be a list of Instagram usernames")
    cleaned: list[str] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, str):
            raise ValueError("Each collaborator username must be a string")
        username = entry.strip().lstrip("@")
        if username and username not in seen:
            seen.add(username)
            cleaned.append(username)
    if cleaned and mode == "story":
        raise ValueError(
            "Field 'collaborators' is supported only for post, carousel, and reel (not story)"
        )
    if len(cleaned) > 3:
        raise ValueError("Meta Graph API supports at most 3 collaborators per post")
    return cleaned


def normalize_caption_prefix(text: str, length: int = 40) -> str:
    """Normalize whitespace and return leading prefix for FB duplicate detection."""
    return " ".join(text.split())[:length]


def detect_media_kind(ref: str) -> str:
    """Return 'video' or 'image' based on the path/URL extension."""
    parsed = urllib.parse.urlparse(ref)
    ext = Path(parsed.path if parsed.scheme else ref).suffix.lower()
    if ext in VIDEO_EXTS:
        return "video"
    if ext in IMAGE_JPEG_EXTS or ext in IMAGE_CONVERT_EXTS:
        return "image"
    raise ValueError(f"Unsupported media extension '{ext or '<none>'}' for '{ref}'")


def is_url_live(session: requests.Session, url: str, timeout: int = 15) -> bool:
    """Check whether a public media URL returns HTTP 200."""
    try:
        resp = session.head(url, allow_redirects=True, timeout=timeout)
        if resp.status_code == 200:
            return True
        if resp.status_code == 405:
            with session.get(url, stream=True, allow_redirects=True, timeout=timeout) as get_resp:
                return get_resp.status_code == 200
        return False
    except requests.RequestException:
        return False


def upload_file_to_github(
    session: requests.Session,
    local_path: Path,
    repo: str,
    branch: str,
    repo_rel_path: str,
    token: str,
) -> None:
    """Upload or update a media file in GitHub via the Contents API."""
    api_url = f"https://api.github.com/repos/{repo}/contents/{urllib.parse.quote(repo_rel_path, safe='/')}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    existing_sha: str | None = None
    get_resp = session.get(api_url, params={"ref": branch}, headers=headers, timeout=20)
    if get_resp.status_code == 200:
        existing_sha = get_resp.json().get("sha")
    elif get_resp.status_code != 404:
        raise RuntimeError(
            f"GitHub Contents lookup failed ({get_resp.status_code}): {get_resp.text[:300]}"
        )

    encoded = base64.b64encode(local_path.read_bytes()).decode("ascii")
    body: dict[str, Any] = {
        "message": f"chore(ig-autopilot): upload media {repo_rel_path}",
        "content": encoded,
        "branch": branch,
    }
    if existing_sha:
        body["sha"] = existing_sha

    put_resp = session.put(api_url, json=body, headers=headers, timeout=60)
    if put_resp.status_code not in (200, 201):
        raise RuntimeError(
            f"GitHub Contents upload failed ({put_resp.status_code}): {put_resp.text[:300]}"
        )
    print(f"[github] Uploaded {local_path.name} -> {repo}:{repo_rel_path} ({branch})")


@dataclass
class MediaConfig:
    base_url: str
    media_dir: Path
    github_token: str | None
    github_repo: str | None
    github_branch: str
    github_media_dir: str


def resolve_media_url(
    file_ref: str,
    cfg: MediaConfig,
    http_session: requests.Session,
    dry_run: bool = False,
) -> tuple[str, str]:
    """Resolve a local filename/path or HTTPS URL to a verified public (url, kind) tuple."""
    if file_ref.startswith(("http://", "https://")):
        parsed = urllib.parse.urlparse(file_ref)
        ext = Path(parsed.path).suffix.lower()
        if ext in IMAGE_CONVERT_EXTS:
            raise ValueError(
                f"Remote image URL must already be JPEG (Meta rejects {ext}): {file_ref}"
            )
        kind = detect_media_kind(file_ref)
        if not dry_run and not is_url_live(http_session, file_ref):
            raise RuntimeError(f"Public media URL is not reachable (HTTP 200 required): {file_ref}")
        return file_ref, kind

    candidate = Path(file_ref)
    if not candidate.is_file():
        candidate = cfg.media_dir / file_ref
    if not candidate.is_file():
        raise FileNotFoundError(
            f"Media file not found: '{file_ref}' (checked working path and '{cfg.media_dir}')"
        )

    kind = detect_media_kind(str(candidate))
    if kind == "image" and candidate.suffix.lower() in IMAGE_CONVERT_EXTS:
        candidate = convert_to_jpeg(candidate, quality=92)

    try:
        rel_posix = candidate.resolve().relative_to(cfg.media_dir.resolve()).as_posix()
    except ValueError:
        rel_posix = candidate.name

    public_url = f"{cfg.base_url.rstrip('/')}/{urllib.parse.quote(rel_posix, safe='/')}"
    if dry_run:
        return public_url, kind

    if is_url_live(http_session, public_url):
        return public_url, kind

    if cfg.github_token and cfg.github_repo:
        repo_dir = cfg.github_media_dir.strip("/")
        repo_rel_path = f"{repo_dir}/{rel_posix}" if repo_dir else rel_posix
        upload_file_to_github(
            session=http_session,
            local_path=candidate,
            repo=cfg.github_repo,
            branch=cfg.github_branch,
            repo_rel_path=repo_rel_path,
            token=cfg.github_token,
        )
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if is_url_live(http_session, public_url):
                return public_url, kind
            time.sleep(5)

    raise RuntimeError(
        "Media URL is not publicly reachable with HTTP 200 yet: "
        f"{public_url} (push the JPEG/video to GitHub Pages or configure GITHUB_TOKEN + GITHUB_MEDIA_REPO)"
    )


class InstagramPublisher:
    """Official Meta Graph API client for Instagram Business publishing."""

    def __init__(
        self,
        ig_user_id: str,
        access_token: str,
        api_version: str = DEFAULT_GRAPH_VERSION,
    ) -> None:
        self.ig_user_id = ig_user_id
        self.base_url = f"https://graph.facebook.com/{api_version}"
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {access_token}"})

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        timeout: int = 30,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/{path.lstrip('/')}"
        resp = self.session.request(method, url, params=params, data=data, timeout=timeout)
        try:
            payload = resp.json()
        except ValueError:
            payload = {"raw": resp.text}

        if not resp.ok or "error" in payload:
            err = payload.get("error", payload)
            if isinstance(err, dict):
                msg = err.get("message") or str(err)
                code = err.get("code")
                subcode = err.get("error_subcode")
                raise MetaAPIError(
                    f"Meta Graph API error ({resp.status_code}, code={code}, subcode={subcode}): {msg}"
                )
            raise MetaAPIError(f"Meta Graph API error ({resp.status_code}): {err}")
        return payload

    def check_auth(self) -> dict[str, Any]:
        """Read-only check: GET /{IG_USER_ID}?fields=id,username."""
        return self._request("GET", self.ig_user_id, params={"fields": "id,username"})

    def create_container(self, payload: dict[str, Any]) -> str:
        """Call POST /{IG_USER_ID}/media and return the creation_id."""
        res = self._request("POST", f"{self.ig_user_id}/media", data=payload)
        creation_id = res.get("id")
        if not creation_id:
            raise MetaAPIError(f"Missing container id in /media response: {res}")
        return str(creation_id)

    def create_container_with_collab_fallback(
        self, payload: dict[str, Any]
    ) -> tuple[str, str | None]:
        """Create container, retrying without 'collaborators' if Meta API rejects it."""
        try:
            return self.create_container(payload), None
        except MetaAPIError as exc:
            if "collaborators" not in payload:
                raise
            warning = (
                "Meta API rejected 'collaborators'; fell back to publishing without "
                f"collaborators ({exc})"
            )
            print(f"[warn][ig] {warning}", file=sys.stderr)
            fallback_payload = {k: v for k, v in payload.items() if k != "collaborators"}
            return self.create_container(fallback_payload), warning

    def wait_for_container(
        self,
        creation_id: str,
        timeout: int = 120,
        poll_interval: int = 4,
    ) -> str:
        """Poll GET /{creation_id}?fields=status_code,status until FINISHED."""
        deadline = time.monotonic() + timeout
        last_status = "UNKNOWN"
        while time.monotonic() < deadline:
            res = self._request(
                "GET",
                creation_id,
                params={"fields": "status_code,status"},
            )
            status_code = str(res.get("status_code") or "").upper()
            last_status = status_code or "UNKNOWN"
            if status_code == "FINISHED":
                return status_code
            if status_code in ("ERROR", "EXPIRED"):
                raise MetaAPIError(
                    f"Container {creation_id} failed with status_code={status_code}: {res.get('status')}"
                )
            time.sleep(poll_interval)
        raise TimeoutError(
            f"Timed out after {timeout}s waiting for container {creation_id} (last status={last_status})"
        )

    def publish_container(self, creation_id: str) -> str:
        """Call POST /{IG_USER_ID}/media_publish and return the published media id."""
        res = self._request(
            "POST",
            f"{self.ig_user_id}/media_publish",
            data={"creation_id": creation_id},
        )
        media_id = res.get("id")
        if not media_id:
            raise MetaAPIError(f"Missing media id in /media_publish response: {res}")
        return str(media_id)

    def get_permalink(self, media_id: str) -> str | None:
        """Best-effort fetch of the published post permalink."""
        try:
            res = self._request("GET", media_id, params={"fields": "id,permalink"})
            return res.get("permalink")
        except Exception:
            return None

    def publish_item(
        self,
        *,
        mode: str,
        media_items: list[tuple[str, str]],
        caption: str = "",
        collaborators: list[str] | None = None,
        cover_url: str | None = None,
        share_to_feed: bool = True,
        thumb_offset: int | None = None,
    ) -> dict[str, Any]:
        """Execute container creation, FINISHED wait, and publish for all 4 modes."""
        if mode not in VALID_MODES:
            raise ValueError(f"Unsupported mode '{mode}'. Expected one of {sorted(VALID_MODES)}")
        if not media_items:
            raise ValueError("At least one media file is required")

        clean_caption = caption.strip()
        clean_collabs = normalize_collaborators(collaborators, mode)
        collab_warning: str | None = None

        if mode == "post":
            if len(media_items) != 1 or media_items[0][1] != "image":
                raise ValueError("Mode 'post' requires exactly 1 image file")
            payload: dict[str, Any] = {"image_url": media_items[0][0]}
            if clean_caption:
                payload["caption"] = clean_caption
            if clean_collabs:
                payload["collaborators"] = json.dumps(clean_collabs)
            creation_id, collab_warning = self.create_container_with_collab_fallback(payload)
            self.wait_for_container(creation_id, timeout=120, poll_interval=3)
            media_id = self.publish_container(creation_id)

        elif mode == "carousel":
            if not (2 <= len(media_items) <= 10):
                raise ValueError("Mode 'carousel' requires between 2 and 10 media files")
            child_ids: list[str] = []
            for url, kind in media_items:
                child_payload: dict[str, Any] = {"is_carousel_item": "true"}
                if kind == "video":
                    child_payload["media_type"] = "VIDEO"
                    child_payload["video_url"] = url
                    wait_secs = 240
                else:
                    child_payload["image_url"] = url
                    wait_secs = 120
                child_id = self.create_container(child_payload)
                self.wait_for_container(child_id, timeout=wait_secs, poll_interval=4)
                child_ids.append(child_id)

            parent_payload: dict[str, Any] = {
                "media_type": "CAROUSEL",
                "children": ",".join(child_ids),
            }
            if clean_caption:
                parent_payload["caption"] = clean_caption
            if clean_collabs:
                parent_payload["collaborators"] = json.dumps(clean_collabs)
            creation_id, collab_warning = self.create_container_with_collab_fallback(
                parent_payload
            )
            self.wait_for_container(creation_id, timeout=180, poll_interval=4)
            media_id = self.publish_container(creation_id)

        elif mode == "story":
            if len(media_items) != 1:
                raise ValueError("Mode 'story' requires exactly 1 image or video file")
            url, kind = media_items[0]
            story_payload: dict[str, Any] = {"media_type": "STORIES"}
            if kind == "video":
                story_payload["video_url"] = url
                wait_secs = 240
            else:
                story_payload["image_url"] = url
                wait_secs = 120
            creation_id = self.create_container(story_payload)
            self.wait_for_container(creation_id, timeout=wait_secs, poll_interval=4)
            media_id = self.publish_container(creation_id)

        else:  # reel
            if len(media_items) != 1 or media_items[0][1] != "video":
                raise ValueError("Mode 'reel' requires exactly 1 video file (.mp4/.mov)")
            reel_payload: dict[str, Any] = {
                "media_type": "REELS",
                "video_url": media_items[0][0],
                "share_to_feed": "true" if share_to_feed else "false",
            }
            if clean_caption:
                reel_payload["caption"] = clean_caption
            if clean_collabs:
                reel_payload["collaborators"] = json.dumps(clean_collabs)
            if cover_url:
                reel_payload["cover_url"] = cover_url
            if thumb_offset is not None:
                reel_payload["thumb_offset"] = str(thumb_offset)
            creation_id, collab_warning = self.create_container_with_collab_fallback(
                reel_payload
            )
            self.wait_for_container(creation_id, timeout=300, poll_interval=5)
            media_id = self.publish_container(creation_id)

        permalink = self.get_permalink(media_id)
        return {
            "creation_id": creation_id,
            "ig_media_id": media_id,
            "permalink": permalink,
            "collaborators_applied": bool(clean_collabs and not collab_warning),
            "collaborators_warning": collab_warning,
        }


def resolve_local_image_path(file_ref: str, media_dir: Path) -> Path | None:
    """Resolve a local image path (preferring converted .jpg if applicable)."""
    if file_ref.startswith(("http://", "https://")):
        return None
    candidate = Path(file_ref)
    if not candidate.is_file():
        candidate = media_dir / file_ref
    if candidate.suffix.lower() in IMAGE_CONVERT_EXTS:
        jpg_candidate = candidate.with_suffix(".jpg")
        if jpg_candidate.is_file():
            return jpg_candidate
    return candidate if candidate.is_file() else None


class FacebookPublisher:
    """Official Meta Graph API client for Facebook Page publishing."""

    def __init__(
        self,
        page_id: str,
        user_access_token: str,
        api_version: str = DEFAULT_GRAPH_VERSION,
    ) -> None:
        self.page_id = str(page_id).strip()
        self.base_url = f"https://graph.facebook.com/{api_version}"
        self.user_session = requests.Session()
        self.user_session.headers.update({"Authorization": f"Bearer {user_access_token}"})
        self._page_session: requests.Session | None = None
        self._page_name: str | None = None
        self._recent_posts_cache: list[dict[str, Any]] | None = None

    def _request(
        self,
        session: requests.Session,
        method: str,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        timeout: int = 30,
    ) -> dict[str, Any]:
        url = (
            path_or_url
            if path_or_url.startswith(("http://", "https://"))
            else f"{self.base_url}/{path_or_url.lstrip('/')}"
        )
        resp = session.request(
            method, url, params=params, data=data, files=files, timeout=timeout
        )
        try:
            payload = resp.json()
        except ValueError:
            payload = {"raw": resp.text}

        if not resp.ok or "error" in payload:
            err = payload.get("error", payload)
            if isinstance(err, dict):
                msg = err.get("message") or str(err)
                code = err.get("code")
                subcode = err.get("error_subcode")
                raise MetaAPIError(
                    f"Facebook Graph API error ({resp.status_code}, code={code}, subcode={subcode}): {msg}"
                )
            raise MetaAPIError(f"Facebook Graph API error ({resp.status_code}): {err}")
        return payload

    def resolve_page_token(self) -> str:
        """Fetch Page Access Token from GET /{api_version}/me/accounts."""
        if self._page_session is not None:
            return self._page_name or self.page_id

        next_target: str | None = "me/accounts"
        next_params: dict[str, Any] | None = {"fields": "id,name,access_token", "limit": 50}
        while next_target:
            res = self._request(
                self.user_session, "GET", next_target, params=next_params
            )
            for page in res.get("data") or []:
                if str(page.get("id")) == self.page_id:
                    page_token = str(page.get("access_token") or "").strip()
                    if not page_token:
                        raise MetaAPIError(
                            f"Facebook Page {self.page_id} found in me/accounts but access_token is missing"
                        )
                    self._page_name = str(page.get("name") or "")
                    self._page_session = requests.Session()
                    self._page_session.headers.update(
                        {"Authorization": f"Bearer {page_token}"}
                    )
                    return self._page_name or self.page_id
            next_target = (res.get("paging") or {}).get("next")
            next_params = None

        raise MetaAPIError(
            f"Facebook Page {self.page_id} was not found in GET /me/accounts"
        )

    def _ensure_page_session(self) -> requests.Session:
        if self._page_session is None:
            self.resolve_page_token()
        assert self._page_session is not None
        return self._page_session

    def get_recent_posts(self, limit: int = 10) -> list[dict[str, Any]]:
        """Read recent posts from GET /{page_id}/posts (cached per run)."""
        if self._recent_posts_cache is not None:
            return self._recent_posts_cache
        session = self._ensure_page_session()
        res = self._request(
            session,
            "GET",
            f"{self.page_id}/posts",
            params={"fields": "id,message,created_time", "limit": limit},
        )
        posts = list(res.get("data") or [])
        self._recent_posts_cache = posts
        return posts

    def find_existing_post_by_caption(self, caption: str) -> dict[str, Any] | None:
        """Check last 10 FB posts for a matching caption prefix to avoid duplicates."""
        clean_caption = caption.strip()
        if not clean_caption:
            return None
        target_prefix = normalize_caption_prefix(clean_caption, 40)
        if not target_prefix:
            return None
        for post in self.get_recent_posts(limit=10):
            existing_msg = str(post.get("message") or "")
            if existing_msg and normalize_caption_prefix(existing_msg, 40) == target_prefix:
                return post
        return None

    def upload_unpublished_photo(self, image_url: str) -> str:
        """Upload a photo with published=false for carousel attached_media or photo_stories."""
        session = self._ensure_page_session()
        res = self._request(
            session,
            "POST",
            f"{self.page_id}/photos",
            data={"url": image_url, "published": "false"},
            timeout=60,
        )
        photo_id = res.get("id")
        if not photo_id:
            raise MetaAPIError(f"Missing photo id in /{self.page_id}/photos response: {res}")
        return str(photo_id)

    def upload_video_thumbnail(
        self,
        video_id: str,
        *,
        cover_path: Path | None = None,
        cover_url: str | None = None,
    ) -> tuple[bool, str | None]:
        """Best-effort upload of preferred custom cover thumbnail to POST /{video_id}/thumbnails."""
        session = self._ensure_page_session()
        img_bytes: bytes | None = None
        filename = "cover.jpg"
        try:
            if cover_path is not None and cover_path.is_file():
                img_bytes = cover_path.read_bytes()
                filename = cover_path.name
            elif cover_url:
                dl = requests.get(cover_url, timeout=30)
                dl.raise_for_status()
                img_bytes = dl.content
                parsed_name = Path(urllib.parse.urlparse(cover_url).path).name
                if parsed_name:
                    filename = parsed_name
        except Exception as exc:
            warning = f"Could not load Facebook Reel cover image: {exc}"
            print(f"[warn][fb] {warning}", file=sys.stderr)
            return False, warning

        if not img_bytes:
            return False, "Empty cover image bytes"

        last_err: Exception | None = None
        for attempt in range(2):
            time.sleep(3 if attempt == 0 else 5)
            try:
                self._request(
                    session,
                    "POST",
                    f"{video_id}/thumbnails",
                    data={"is_preferred": "true"},
                    files={"source": (filename, img_bytes, "image/jpeg")},
                    timeout=60,
                )
                return True, None
            except Exception as exc:
                last_err = exc
        warning = f"Thumbnail upload failed for video {video_id}: {last_err}"
        print(f"[warn][fb] {warning}", file=sys.stderr)
        return False, warning

    def publish_item(
        self,
        *,
        mode: str,
        media_items: list[tuple[str, str]],
        caption: str = "",
        cover_url: str | None = None,
        cover_path: Path | None = None,
    ) -> dict[str, Any]:
        """Publish post, carousel, story, or reel to the Facebook Page."""
        if mode not in VALID_MODES:
            raise ValueError(f"Unsupported mode '{mode}'. Expected one of {sorted(VALID_MODES)}")
        if not media_items:
            raise ValueError("At least one media file is required")

        session = self._ensure_page_session()
        clean_caption = caption.strip()

        if mode != "story" and clean_caption:
            existing = self.find_existing_post_by_caption(clean_caption)
            if existing is not None:
                return {
                    "already_exists": True,
                    "fb_post_id": str(existing.get("id") or ""),
                    "created_time": existing.get("created_time"),
                }

        if mode == "post":
            if len(media_items) != 1 or media_items[0][1] != "image":
                raise ValueError("Facebook 'post' mode requires exactly 1 image file")
            payload: dict[str, Any] = {
                "url": media_items[0][0],
                "published": "true",
            }
            if clean_caption:
                payload["message"] = clean_caption
            res = self._request(session, "POST", f"{self.page_id}/photos", data=payload, timeout=60)
            fb_post_id = str(res.get("post_id") or res.get("id") or "")
            if not fb_post_id:
                raise MetaAPIError(f"Missing post id in /{self.page_id}/photos response: {res}")
            if self._recent_posts_cache is not None and clean_caption:
                self._recent_posts_cache.insert(0, {"id": fb_post_id, "message": clean_caption})
            return {
                "already_exists": False,
                "fb_post_id": fb_post_id,
                "fb_photo_id": str(res.get("id") or ""),
            }

        if mode == "carousel":
            if not (2 <= len(media_items) <= 10):
                raise ValueError("Facebook 'carousel' mode requires between 2 and 10 media items")
            image_items = [(u, k) for u, k in media_items if k == "image"]
            video_items = [(u, k) for u, k in media_items if k == "video"]
            if video_items and (not image_items or len(image_items) < 2):
                video_payload: dict[str, Any] = {"file_url": video_items[0][0]}
                if clean_caption:
                    video_payload["description"] = clean_caption
                res = self._request(
                    session, "POST", f"{self.page_id}/videos", data=video_payload, timeout=120
                )
                fb_post_id = str(res.get("id") or "")
                if not fb_post_id:
                    raise MetaAPIError(
                        f"Missing video id in /{self.page_id}/videos response: {res}"
                    )
                if self._recent_posts_cache is not None and clean_caption:
                    self._recent_posts_cache.insert(
                        0, {"id": fb_post_id, "message": clean_caption}
                    )
                return {
                    "already_exists": False,
                    "fb_post_id": fb_post_id,
                    "fb_video_carousel_fallback": True,
                }

            photo_ids = [self.upload_unpublished_photo(url) for url, _ in image_items]
            feed_payload: dict[str, Any] = {
                f"attached_media[{idx}]": json.dumps({"media_fbid": pid})
                for idx, pid in enumerate(photo_ids)
            }
            if clean_caption:
                feed_payload["message"] = clean_caption
            res = self._request(session, "POST", f"{self.page_id}/feed", data=feed_payload, timeout=60)
            fb_post_id = str(res.get("id") or "")
            if not fb_post_id:
                raise MetaAPIError(f"Missing post id in /{self.page_id}/feed response: {res}")
            if self._recent_posts_cache is not None and clean_caption:
                self._recent_posts_cache.insert(0, {"id": fb_post_id, "message": clean_caption})
            return {
                "already_exists": False,
                "fb_post_id": fb_post_id,
                "fb_photo_ids": photo_ids,
            }

        if mode == "story":
            if len(media_items) != 1 or media_items[0][1] != "image":
                raise ValueError("Facebook 'story' mode via photo_stories requires 1 image file")
            photo_id = self.upload_unpublished_photo(media_items[0][0])
            time.sleep(2)
            res = self._request(
                session,
                "POST",
                f"{self.page_id}/photo_stories",
                data={"photo_id": photo_id},
                timeout=60,
            )
            fb_post_id = str(res.get("post_id") or res.get("id") or photo_id)
            return {
                "already_exists": False,
                "fb_post_id": fb_post_id,
                "fb_photo_id": photo_id,
                "success": bool(res.get("success", True)),
            }

        # reel / video fallback
        if len(media_items) != 1 or media_items[0][1] != "video":
            raise ValueError("Facebook 'reel' mode requires 1 video file")
        video_payload: dict[str, Any] = {"file_url": media_items[0][0]}
        if clean_caption:
            video_payload["description"] = clean_caption
        res = self._request(
            session, "POST", f"{self.page_id}/videos", data=video_payload, timeout=120
        )
        fb_post_id = str(res.get("id") or "")
        if not fb_post_id:
            raise MetaAPIError(f"Missing video id in /{self.page_id}/videos response: {res}")
        if self._recent_posts_cache is not None and clean_caption:
            self._recent_posts_cache.insert(0, {"id": fb_post_id, "message": clean_caption})

        result: dict[str, Any] = {"already_exists": False, "fb_post_id": fb_post_id}
        if cover_path is not None or cover_url:
            applied, warning = self.upload_video_thumbnail(
                fb_post_id, cover_path=cover_path, cover_url=cover_url
            )
            result["fb_cover_applied"] = applied
            if warning:
                result["fb_cover_warning"] = warning
        return result


def build_media_config(args: argparse.Namespace) -> MediaConfig:
    """Create MediaConfig from environment variables and CLI args."""
    base_url = os.getenv("GITHUB_MEDIA_BASE_URL", DEFAULT_MEDIA_BASE_URL).strip()
    if not base_url:
        base_url = DEFAULT_MEDIA_BASE_URL
    github_repo = (
        os.getenv("GITHUB_MEDIA_REPO") or os.getenv("GITHUB_REPOSITORY") or ""
    ).strip() or None
    return MediaConfig(
        base_url=base_url,
        media_dir=Path(args.media_dir),
        github_token=os.getenv("GITHUB_TOKEN", "").strip() or None,
        github_repo=github_repo,
        github_branch=os.getenv("GITHUB_MEDIA_BRANCH", "main").strip() or "main",
        github_media_dir=os.getenv("GITHUB_MEDIA_DIR", "ig_queue").strip() or "ig_queue",
    )


def require_meta_credentials() -> tuple[str, str]:
    """Read META_ACCESS_TOKEN and IG_USER_ID from environment or fail clearly."""
    token = os.getenv("META_ACCESS_TOKEN", "").strip()
    ig_user_id = os.getenv("IG_USER_ID", "").strip()
    if not token or not ig_user_id:
        raise RuntimeError(
            "Missing META_ACCESS_TOKEN or IG_USER_ID in environment / .env"
        )
    return ig_user_id, token


def resolve_fb_page_id() -> str | None:
    """Return configured Facebook Page ID, defaulting safely to Nizamy Page."""
    raw = os.getenv("FB_PAGE_ID")
    if raw is None:
        return DEFAULT_FB_PAGE_ID
    cleaned = raw.strip()
    return cleaned or None


def _is_ig_done(item: dict[str, Any]) -> bool:
    if item.get("ig_published") is True:
        return True
    if "ig_published" not in item and item.get("status") == "published":
        return True
    return False


def _is_fb_done(item: dict[str, Any]) -> bool:
    return item.get("fb_published") is True


def _is_ig_exhausted(item: dict[str, Any], ig_done: bool) -> bool:
    if item.get("ig_status") == "failed":
        return True
    if "ig_status" not in item and item.get("status") == "failed" and not ig_done:
        return True
    return False


def _is_fb_exhausted(item: dict[str, Any]) -> bool:
    return item.get("fb_status") == "failed"


def _sync_item_status(item: dict[str, Any], fb_enabled: bool) -> None:
    ig_done = _is_ig_done(item)
    fb_done = _is_fb_done(item)
    ig_failed = _is_ig_exhausted(item, ig_done)
    fb_failed = _is_fb_exhausted(item)
    if ig_done:
        item["status"] = "published"
    elif ig_failed and (not fb_enabled or fb_failed or fb_done):
        item["status"] = "failed"
    else:
        item["status"] = "pending"


def _platform_allowed(item: dict[str, Any], platform: str) -> bool:
    """Respect optional item['platforms'] list (e.g. ['instagram']) — defaults to all platforms."""
    plats = item.get("platforms")
    if not isinstance(plats, list) or not plats:
        return True
    allowed = {str(p).strip().lower() for p in plats}
    return platform.strip().lower() in allowed


def _is_tt_eligible(item: dict[str, Any]) -> bool:
    """Return True if an item has not yet been sent or permanently skipped on TikTok."""
    if not _platform_allowed(item, "tiktok"):
        return False
    if item.get("tt_published") is True:
        return False
    return item.get("tt_status") not in TT_DONE_STATUSES


def _apply_tiktok_result(
    item: dict[str, Any],
    result: dict[str, Any],
    *,
    queue: list[dict[str, Any]],
    queue_path: Path,
    log_path: Path,
    sync_html: bool = False,
) -> str:
    """Persist TikTok draft/skip/error metadata on queue.json, published_log.json, and HTML."""
    tt_status = str(result.get("tt_status") or "failed")
    item_id = str(item.get("id") or "<unknown>")
    mode = str(item.get("type") or "").lower().strip()

    item["tt_published"] = tt_status == "draft_sent"
    item["tt_status"] = tt_status

    if tt_status == "draft_sent":
        sent_at = now_cairo().isoformat()
        item["tt_publish_id"] = str(result.get("tt_publish_id") or "")
        item["tt_sent_at"] = sent_at
        item.pop("tt_error", None)
        append_log_entry(
            log_path,
            {
                "id": item_id,
                "type": mode,
                "platform": "tiktok",
                "status": "draft_sent",
                "tt_publish_id": item["tt_publish_id"],
                "published_at": sent_at,
            },
        )
    elif tt_status in ("skipped_unsupported", "skipped_video_carousel"):
        item.pop("tt_error", None)
    else:
        err_msg = str(result.get("tt_error") or "TikTok draft upload failed")[:240]
        item["tt_error"] = err_msg
        append_log_entry(
            log_path,
            {
                "id": item_id,
                "type": mode,
                "platform": "tiktok",
                "status": tt_status,
                "error": err_msg,
                "timestamp": now_cairo().isoformat(),
            },
        )

    atomic_write_json(queue_path, queue)
    if sync_html:
        sync_dashboard_html(
            queue,
            log_records=read_json_list(log_path),
            repo_root=queue_path.resolve().parent,
        )
    return tt_status


def run_tiktok_backfill(
    *,
    queue_path: Path,
    log_path: Path,
    tiktok_publisher: TikTokPublisher | None,
    limit: int = 4,
    dry_run: bool = False,
) -> int:
    """Send previously published items (oldest first) to TikTok Inbox/Draft mode."""
    queue = read_json_list(queue_path)
    if not queue:
        print("[tiktok-backfill] queue.json is empty.")
        return 0

    candidates: list[tuple[datetime, dict[str, Any]]] = []
    for item in queue:
        is_published = item.get("status") == "published" or item.get("ig_published") is True
        if not is_published:
            continue
        if not _is_tt_eligible(item):
            continue
        publish_at_raw = item.get("publish_at")
        publish_dt = parse_cairo_dt(str(publish_at_raw)) if publish_at_raw else now_cairo()
        candidates.append((publish_dt, item))

    candidates.sort(key=lambda entry: entry[0])
    if not candidates:
        print("[tiktok-backfill] No remaining published items need TikTok draft upload.")
        return 0

    sent_count = 0
    skipped_count = 0
    failures = 0

    for _, item in candidates:
        item_id = str(item.get("id") or "<unknown>")
        mode = str(item.get("type") or "").lower().strip()
        tt_files = [str(f) for f in (item.get("tiktok_files") or item.get("files") or [])]

        if dry_run:
            if mode == "story":
                print(f"[dry-run][tiktok-backfill] Would mark '{item_id}' -> skipped_unsupported (not counted)")
                continue
            if mode == "carousel" and any(Path(f).suffix.lower() in VIDEO_EXTS for f in tt_files):
                print(f"[dry-run][tiktok-backfill] Would mark '{item_id}' -> skipped_video_carousel (not counted)")
                continue
            if sent_count >= limit:
                break
            sent_count += 1
            print(f"[dry-run][tiktok-backfill] Would send '{item_id}' ({mode}) [{sent_count}/{limit}]")
            continue

        if sent_count >= limit and mode != "story" and not (
            mode == "carousel" and any(Path(f).suffix.lower() in VIDEO_EXTS for f in tt_files)
        ):
            break

        assert tiktok_publisher is not None
        tt_result = tiktok_publisher.publish_item(item)
        tt_status = _apply_tiktok_result(
            item,
            tt_result,
            queue=queue,
            queue_path=queue_path,
            log_path=log_path,
            sync_html=True,
        )

        if tt_status in ("skipped_unsupported", "skipped_video_carousel"):
            skipped_count += 1
            print(f"[skip][tiktok-backfill] '{item_id}' -> {tt_status} (not counted toward limit)")
            continue

        if tt_status == "rate_limited":
            print(
                f"[stop][tiktok-backfill] Rate-limited on '{item_id}': {item.get('tt_error')}",
                file=sys.stderr,
            )
            break

        if tt_status == "draft_sent":
            sent_count += 1
            print(
                f"[ok][tiktok-backfill] Sent '{item_id}' ({mode}) -> "
                f"tt_publish_id={item.get('tt_publish_id')} [{sent_count}/{limit}]"
            )
            if sent_count >= limit:
                break
            time.sleep(3)
        else:
            failures += 1
            print(
                f"[error][tiktok-backfill] Failed '{item_id}': {item.get('tt_error')}",
                file=sys.stderr,
            )
            time.sleep(3)

    print(
        f"[tiktok-backfill] Done: sent={sent_count}, skipped={skipped_count}, failures={failures}"
    )
    return 1 if failures and sent_count == 0 else 0


def process_queue(
    *,
    queue_path: Path,
    log_path: Path,
    media_cfg: MediaConfig,
    ig_publisher: InstagramPublisher | None,
    fb_publisher: FacebookPublisher | None = None,
    fb_enabled: bool = False,
    tiktok_publisher: TikTokPublisher | None = None,
    tt_enabled: bool = False,
    dry_run: bool,
    target_id: str | None = None,
) -> int:
    """Process due, approved items from queue.json across Instagram and Facebook."""
    queue = read_json_list(queue_path)
    if not queue:
        print("[queue] queue.json is empty.")
        return 0

    current_time = now_cairo()
    candidates: list[tuple[datetime, dict[str, Any], bool, bool]] = []
    skipped_unapproved = 0
    skipped_future = 0

    for item in queue:
        item_id = item.get("id", "<unknown>")
        if target_id and item_id != target_id:
            continue

        ig_done = _is_ig_done(item)
        fb_done = _is_fb_done(item)
        ig_pending = _platform_allowed(item, "instagram") and (not ig_done) and (not _is_ig_exhausted(item, ig_done))
        fb_pending = fb_enabled and _platform_allowed(item, "facebook") and (not fb_done) and (not _is_fb_exhausted(item))

        if not ig_pending and not fb_pending:
            continue

        if item.get("approved") is not True:
            skipped_unapproved += 1
            print(f"[skip] {item_id}: approved is not true")
            continue

        publish_at_raw = item.get("publish_at")
        if not publish_at_raw:
            raise ValueError(f"Queue item '{item_id}' is missing 'publish_at'")
        publish_dt = parse_cairo_dt(str(publish_at_raw))
        if not target_id and publish_dt > current_time:
            skipped_future += 1
            print(f"[wait] {item_id}: scheduled for {publish_dt.isoformat()} (Cairo)")
            continue
        candidates.append((publish_dt, item, ig_pending, fb_pending))

    if target_id and not candidates:
        print(f"[queue] No eligible approved item needing IG/FB publish for id='{target_id}'.")
        return 0

    if not candidates:
        print(
            f"[queue] Nothing due to publish "
            f"(unapproved={skipped_unapproved}, scheduled_future={skipped_future})."
        )
        return 0

    candidates.sort(key=lambda entry: entry[0])
    http_session = requests.Session()
    failures = 0

    for _, item, ig_pending, fb_pending in candidates:
        item_id = str(item.get("id"))
        mode = str(item.get("type", "")).lower().strip()
        files = item.get("files") or []
        caption = str(item.get("caption") or "")
        cover_image = item.get("cover_image")
        share_to_feed = bool(item.get("share_to_feed", True))
        thumb_offset = item.get("thumb_offset")

        print(
            f"[item] Processing '{item_id}' "
            f"(mode={mode}, files={len(files)}, ig_pending={ig_pending}, fb_pending={fb_pending})"
        )
        try:
            if not isinstance(files, list) or not files:
                raise ValueError(f"Queue item '{item_id}' must have a non-empty 'files' list")
            collaborators = normalize_collaborators(item.get("collaborators"), mode)
            resolved_media = [
                resolve_media_url(str(f), media_cfg, http_session, dry_run=dry_run)
                for f in files
            ]
            cover_url = None
            cover_local_path: Path | None = None
            if cover_image:
                cover_url, cover_kind = resolve_media_url(
                    str(cover_image), media_cfg, http_session, dry_run=dry_run
                )
                if cover_kind != "image":
                    raise ValueError(f"cover_image for '{item_id}' must be an image")
                cover_local_path = resolve_local_image_path(
                    str(cover_image), media_cfg.media_dir
                )
        except Exception as exc:
            failures += 1
            err_msg = str(exc)
            print(f"[error] Preparation failed for '{item_id}': {err_msg}", file=sys.stderr)
            if dry_run:
                continue
            if ig_pending:
                retries = int(item.get("retry_count", 0)) + 1
                item["retry_count"] = retries
                item["last_error"] = err_msg
                item["ig_last_error"] = err_msg
                if retries >= MAX_RETRIES:
                    item["ig_status"] = "failed"
            if fb_pending:
                fb_retries = int(item.get("fb_retry_count", 0)) + 1
                item["fb_retry_count"] = fb_retries
                item["fb_last_error"] = err_msg
                if fb_retries >= MAX_RETRIES:
                    item["fb_status"] = "failed"
            _sync_item_status(item, fb_enabled)
            atomic_write_json(queue_path, queue)
            append_log_entry(
                log_path,
                {
                    "id": item_id,
                    "type": mode,
                    "platform": "all",
                    "status": "error",
                    "error": err_msg,
                    "timestamp": now_cairo().isoformat(),
                },
            )
            continue

        if dry_run:
            collab_note = f", collaborators={collaborators}" if collaborators else ""
            cover_note = f", cover={cover_url}" if cover_url else ""
            if ig_pending:
                print(f"[dry-run] Would publish to IG '{item_id}' ({mode}{collab_note}{cover_note}): {resolved_media}")
            if fb_pending:
                print(f"[dry-run] Would publish to FB '{item_id}' ({mode}{cover_note}): {resolved_media}")
            if tt_enabled and _is_tt_eligible(item):
                print(f"[dry-run] Would send to TikTok draft '{item_id}' ({mode}): {files}")
            continue

        if ig_pending:
            try:
                assert ig_publisher is not None
                result = ig_publisher.publish_item(
                    mode=mode,
                    media_items=resolved_media,
                    caption=caption,
                    collaborators=collaborators,
                    cover_url=cover_url,
                    share_to_feed=share_to_feed,
                    thumb_offset=int(thumb_offset) if thumb_offset is not None else None,
                )
                published_at = now_cairo().isoformat()
                item["ig_published"] = True
                item["ig_status"] = "published"
                item["published_at"] = published_at
                item["ig_media_id"] = result["ig_media_id"]
                if result.get("permalink"):
                    item["permalink"] = result["permalink"]
                item.pop("last_error", None)
                item.pop("ig_last_error", None)
                _sync_item_status(item, fb_enabled)
                atomic_write_json(queue_path, queue)

                log_entry: dict[str, Any] = {
                    "id": item_id,
                    "type": mode,
                    "platform": "instagram",
                    "status": "published",
                    "ig_media_id": result["ig_media_id"],
                    "creation_id": result["creation_id"],
                    "permalink": result.get("permalink"),
                    "media_urls": [u for u, _ in resolved_media],
                    "published_at": published_at,
                }
                if collaborators:
                    log_entry["collaborators"] = collaborators
                    log_entry["collaborators_applied"] = bool(
                        result.get("collaborators_applied")
                    )
                if result.get("collaborators_warning"):
                    log_entry["collaborators_warning"] = result["collaborators_warning"]
                append_log_entry(log_path, log_entry)
                print(
                    f"[ok][ig] Published '{item_id}' -> ig_media_id={result['ig_media_id']}"
                )
            except Exception as exc:
                failures += 1
                err_msg = str(exc)
                print(f"[error][ig] Failed '{item_id}': {err_msg}", file=sys.stderr)
                retries = int(item.get("retry_count", 0)) + 1
                item["retry_count"] = retries
                item["last_error"] = err_msg
                item["ig_last_error"] = err_msg
                if retries >= MAX_RETRIES:
                    item["ig_status"] = "failed"
                _sync_item_status(item, fb_enabled)
                atomic_write_json(queue_path, queue)
                append_log_entry(
                    log_path,
                    {
                        "id": item_id,
                        "type": mode,
                        "platform": "instagram",
                        "status": "error",
                        "retry_count": retries,
                        "error": err_msg,
                        "timestamp": now_cairo().isoformat(),
                    },
                )

        if fb_pending and fb_publisher is not None:
            try:
                fb_result = fb_publisher.publish_item(
                    mode=mode,
                    media_items=resolved_media,
                    caption=caption,
                    cover_url=cover_url,
                    cover_path=cover_local_path,
                )
                fb_ts = now_cairo().isoformat()
                item["fb_published"] = True
                if fb_result.get("already_exists"):
                    item["fb_status"] = "already_exists"
                    item["fb_published_at"] = fb_result.get("created_time") or fb_ts
                else:
                    item["fb_status"] = "published"
                    item["fb_published_at"] = fb_ts
                if fb_result.get("fb_post_id"):
                    item["fb_post_id"] = fb_result["fb_post_id"]
                item.pop("fb_last_error", None)
                _sync_item_status(item, fb_enabled)
                atomic_write_json(queue_path, queue)

                fb_log_entry: dict[str, Any] = {
                    "id": item_id,
                    "type": mode,
                    "platform": "facebook",
                    "status": item["fb_status"],
                    "fb_post_id": fb_result.get("fb_post_id"),
                    "media_urls": [u for u, _ in resolved_media],
                    "published_at": item["fb_published_at"],
                }
                if "fb_cover_applied" in fb_result:
                    fb_log_entry["fb_cover_applied"] = fb_result["fb_cover_applied"]
                if fb_result.get("fb_cover_warning"):
                    fb_log_entry["fb_cover_warning"] = fb_result["fb_cover_warning"]
                append_log_entry(log_path, fb_log_entry)
                if fb_result.get("already_exists"):
                    print(
                        f"[ok][fb] Already on Facebook '{item_id}' -> fb_post_id={fb_result.get('fb_post_id')}"
                    )
                else:
                    print(
                        f"[ok][fb] Published '{item_id}' -> fb_post_id={fb_result.get('fb_post_id')}"
                    )
            except Exception as exc:
                err_msg = str(exc)
                fb_retries = int(item.get("fb_retry_count", 0)) + 1
                item["fb_retry_count"] = fb_retries
                item["fb_last_error"] = err_msg
                if fb_retries >= MAX_RETRIES:
                    item["fb_status"] = "failed"
                _sync_item_status(item, fb_enabled)
                atomic_write_json(queue_path, queue)

                append_log_entry(
                    log_path,
                    {
                        "id": item_id,
                        "type": mode,
                        "platform": "facebook",
                        "status": "error",
                        "retry_count": fb_retries,
                        "error": err_msg,
                        "timestamp": now_cairo().isoformat(),
                    },
                )
                if mode == "story":
                    print(
                        f"[warn][fb] Story publish failed for '{item_id}' (continuing without blocking other posts): {err_msg}",
                        file=sys.stderr,
                    )
                else:
                    failures += 1
                    print(f"[error][fb] Failed '{item_id}': {err_msg}", file=sys.stderr)

        if tt_enabled and tiktok_publisher is not None and _is_tt_eligible(item):
            try:
                tt_result = tiktok_publisher.publish_item(item)
                tt_status = _apply_tiktok_result(
                    item,
                    tt_result,
                    queue=queue,
                    queue_path=queue_path,
                    log_path=log_path,
                    sync_html=False,
                )
                if tt_status == "draft_sent":
                    print(
                        f"[ok][tiktok] Draft sent '{item_id}' -> tt_publish_id={item.get('tt_publish_id')}"
                    )
                elif tt_status.startswith("skipped_"):
                    print(f"[skip][tiktok] '{item_id}' -> {tt_status}")
                else:
                    print(
                        f"[warn][tiktok] '{item_id}' -> {tt_status}: {item.get('tt_error')}",
                        file=sys.stderr,
                    )
            except Exception as exc:
                print(
                    f"[warn][tiktok] Isolated TikTok error for '{item_id}' (IG/FB unaffected): {exc}",
                    file=sys.stderr,
                )

    if not dry_run:
        sync_dashboard_html(
            queue,
            log_records=read_json_list(log_path),
            repo_root=queue_path.resolve().parent,
        )

    return 1 if failures else 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Nizamy Autopilot publisher for @nizamy.app & Facebook Page (Meta Graph API)"
    )
    parser.add_argument("--run-queue", action="store_true", help="Process due approved items in queue.json")
    parser.add_argument("--tiktok-backfill", action="store_true", help="Send previously published items to TikTok drafts (oldest first)")
    parser.add_argument("--limit", type=int, default=4, help="Max items to send in --tiktok-backfill mode (default: 4)")
    parser.add_argument("--dry-run", action="store_true", help="Validate & convert PNGs without calling Meta/TikTok APIs")
    parser.add_argument("--check-auth", action="store_true", help="Read-only IG & Facebook Page auth check")
    parser.add_argument("--id", dest="target_id", help="Publish a specific approved item ID from queue.json")
    parser.add_argument("--mode", choices=sorted(VALID_MODES), help="Direct publish mode (requires --confirm-publish)")
    parser.add_argument("--files", nargs="+", help="Media files or URLs for direct --mode publish")
    parser.add_argument("--caption", default="", help="Caption for direct --mode publish")
    parser.add_argument("--collaborators", nargs="+", help="Optional IG collaborator usernames (post/carousel/reel only, max 3)")
    parser.add_argument("--cover-image", help="Optional cover image for reel mode")
    parser.add_argument("--confirm-publish", action="store_true", help="Required safety flag for direct --mode publish")
    parser.add_argument("--queue-file", default="queue.json", help="Path to queue JSON file")
    parser.add_argument("--log-file", default="published_log.json", help="Path to published log JSON file")
    parser.add_argument("--media-dir", default="ig_queue", help="Local folder holding queue media files")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    load_env_with_fallback(Path(".env"))
    api_version = os.getenv("GRAPH_API_VERSION", DEFAULT_GRAPH_VERSION).strip() or DEFAULT_GRAPH_VERSION
    fb_page_id = resolve_fb_page_id()

    if args.check_auth:
        ig_user_id, token = require_meta_credentials()
        ig_pub = InstagramPublisher(ig_user_id, token, api_version=api_version)
        output: dict[str, Any] = {"instagram": ig_pub.check_auth()}
        if fb_page_id:
            fb_pub = FacebookPublisher(fb_page_id, token, api_version=api_version)
            page_name = fb_pub.resolve_page_token()
            recent_posts = fb_pub.get_recent_posts(limit=3)
            output["facebook"] = {
                "page_id": fb_page_id,
                "page_name": page_name,
                "recent_posts_count": len(recent_posts),
            }
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    media_cfg = build_media_config(args)

    if args.tiktok_backfill:
        tt_enabled = has_tiktok_credentials(Path(".env"))
        if not args.dry_run and not tt_enabled:
            raise RuntimeError(
                "Missing TIKTOK_CLIENT_KEY, TIKTOK_CLIENT_SECRET, or TIKTOK_REFRESH_TOKEN for --tiktok-backfill"
            )
        tt_pub = (
            TikTokPublisher(
                media_dir=media_cfg.media_dir,
                media_base_url=media_cfg.base_url,
                env_path=Path(".env"),
            )
            if not args.dry_run
            else None
        )
        return run_tiktok_backfill(
            queue_path=Path(args.queue_file),
            log_path=Path(args.log_file),
            tiktok_publisher=tt_pub,
            limit=max(1, int(args.limit)),
            dry_run=args.dry_run,
        )

    if args.mode:
        if not args.files:
            raise ValueError("--files is required when using --mode")
        if not args.dry_run and not args.confirm_publish:
            raise RuntimeError(
                "Refusing direct publish without --confirm-publish (use --dry-run to preview safely)"
            )
        http_session = requests.Session()
        collaborators = normalize_collaborators(args.collaborators, args.mode)
        resolved = [
            resolve_media_url(f, media_cfg, http_session, dry_run=args.dry_run)
            for f in args.files
        ]
        cover_url = None
        cover_local_path: Path | None = None
        if args.cover_image:
            cover_url, cover_kind = resolve_media_url(
                args.cover_image, media_cfg, http_session, dry_run=args.dry_run
            )
            if cover_kind != "image":
                raise ValueError("--cover-image must be an image")
            cover_local_path = resolve_local_image_path(
                args.cover_image, media_cfg.media_dir
            )

        if args.dry_run:
            collab_note = f", collaborators={collaborators}" if collaborators else ""
            print(f"[dry-run] Direct {args.mode}{collab_note}: {resolved}")
            return 0

        ig_user_id, token = require_meta_credentials()
        ig_pub = InstagramPublisher(ig_user_id, token, api_version=api_version)
        result = ig_pub.publish_item(
            mode=args.mode,
            media_items=resolved,
            caption=args.caption,
            collaborators=collaborators,
            cover_url=cover_url,
        )
        published_at = now_cairo().isoformat()
        log_record: dict[str, Any] = {
            "id": f"direct-{int(time.time())}",
            "type": args.mode,
            "platform": "instagram",
            "status": "published",
            "ig_media_id": result["ig_media_id"],
            "creation_id": result["creation_id"],
            "permalink": result.get("permalink"),
            "media_urls": [u for u, _ in resolved],
            "published_at": published_at,
        }
        if collaborators:
            log_record["collaborators"] = collaborators
            log_record["collaborators_applied"] = bool(
                result.get("collaborators_applied")
            )
        if result.get("collaborators_warning"):
            log_record["collaborators_warning"] = result["collaborators_warning"]
        append_log_entry(Path(args.log_file), log_record)

        if fb_page_id:
            fb_pub = FacebookPublisher(fb_page_id, token, api_version=api_version)
            try:
                fb_res = fb_pub.publish_item(
                    mode=args.mode,
                    media_items=resolved,
                    caption=args.caption,
                    cover_url=cover_url,
                    cover_path=cover_local_path,
                )
                log_record["fb_post_id"] = fb_res.get("fb_post_id")
                append_log_entry(
                    Path(args.log_file),
                    {
                        "id": log_record["id"],
                        "type": args.mode,
                        "platform": "facebook",
                        "status": "already_exists" if fb_res.get("already_exists") else "published",
                        "fb_post_id": fb_res.get("fb_post_id"),
                        "media_urls": [u for u, _ in resolved],
                        "published_at": now_cairo().isoformat(),
                    },
                )
            except Exception as exc:
                if args.mode == "story":
                    print(f"[warn][fb] Direct story failed: {exc}", file=sys.stderr)
                else:
                    raise

        print(json.dumps(log_record, ensure_ascii=False, indent=2))
        return 0

    ig_pub: InstagramPublisher | None = None
    fb_pub: FacebookPublisher | None = None
    tt_pub: TikTokPublisher | None = None
    fb_enabled = bool(fb_page_id)
    tt_enabled = has_tiktok_credentials(Path(".env"))
    if not args.dry_run:
        ig_user_id, token = require_meta_credentials()
        ig_pub = InstagramPublisher(ig_user_id, token, api_version=api_version)
        if fb_page_id:
            fb_pub = FacebookPublisher(fb_page_id, token, api_version=api_version)
        if tt_enabled:
            tt_pub = TikTokPublisher(
                media_dir=media_cfg.media_dir,
                media_base_url=media_cfg.base_url,
                env_path=Path(".env"),
            )

    return process_queue(
        queue_path=Path(args.queue_file),
        log_path=Path(args.log_file),
        media_cfg=media_cfg,
        ig_publisher=ig_pub,
        fb_publisher=fb_pub,
        fb_enabled=fb_enabled,
        tiktok_publisher=tt_pub,
        tt_enabled=tt_enabled,
        dry_run=args.dry_run,
        target_id=args.target_id,
    )


if __name__ == "__main__":
    raise SystemExit(main())
