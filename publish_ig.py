#!/usr/bin/env python3
"""Nizamy IG Autopilot publisher using the official Meta Graph API.

Supports 4 Instagram publishing modes (post, carousel, story, reel),
automatic PNG/WebP/BMP -> JPEG (92%) conversion, public URL verification /
optional GitHub Contents API upload, Cairo-timezone scheduling with a strict
`approved: true` gate, and structured logging to `published_log.json`.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from PIL import Image, ImageOps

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
IMAGE_CONVERT_EXTS = {".png", ".webp", ".bmp"}
IMAGE_JPEG_EXTS = {".jpg", ".jpeg"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v"}
VALID_MODES = {"post", "carousel", "story", "reel"}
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

        if mode == "post":
            if len(media_items) != 1 or media_items[0][1] != "image":
                raise ValueError("Mode 'post' requires exactly 1 image file")
            payload: dict[str, Any] = {"image_url": media_items[0][0]}
            if clean_caption:
                payload["caption"] = clean_caption
            if clean_collabs:
                payload["collaborators"] = json.dumps(clean_collabs)
            creation_id = self.create_container(payload)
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
            creation_id = self.create_container(parent_payload)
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
            creation_id = self.create_container(reel_payload)
            self.wait_for_container(creation_id, timeout=300, poll_interval=5)
            media_id = self.publish_container(creation_id)

        permalink = self.get_permalink(media_id)
        return {
            "creation_id": creation_id,
            "ig_media_id": media_id,
            "permalink": permalink,
        }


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


def process_queue(
    *,
    queue_path: Path,
    log_path: Path,
    media_cfg: MediaConfig,
    publisher: InstagramPublisher | None,
    dry_run: bool,
    target_id: str | None = None,
) -> int:
    """Process due, explicitly approved (`approved: true`) pending items from queue.json."""
    queue = read_json_list(queue_path)
    if not queue:
        print("[queue] queue.json is empty.")
        return 0

    current_time = now_cairo()
    candidates: list[tuple[datetime, dict[str, Any]]] = []
    skipped_unapproved = 0
    skipped_future = 0

    for item in queue:
        item_id = item.get("id", "<unknown>")
        if target_id and item_id != target_id:
            continue
        if item.get("status") != "pending":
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
        candidates.append((publish_dt, item))

    if target_id and not candidates:
        print(f"[queue] No eligible approved pending item found for id='{target_id}'.")
        return 0

    if not candidates:
        print(
            f"[queue] Nothing due to publish "
            f"(unapproved={skipped_unapproved}, scheduled_future={skipped_future})."
        )
        return 0

    candidates.sort(key=lambda pair: pair[0])
    http_session = requests.Session()
    failures = 0

    for _, item in candidates:
        item_id = str(item.get("id"))
        mode = str(item.get("type", "")).lower().strip()
        files = item.get("files") or []
        caption = str(item.get("caption") or "")
        cover_image = item.get("cover_image")
        share_to_feed = bool(item.get("share_to_feed", True))
        thumb_offset = item.get("thumb_offset")

        print(f"[item] Processing '{item_id}' (mode={mode}, files={len(files)})")
        try:
            if not isinstance(files, list) or not files:
                raise ValueError(f"Queue item '{item_id}' must have a non-empty 'files' list")
            collaborators = normalize_collaborators(item.get("collaborators"), mode)
            resolved_media = [
                resolve_media_url(str(f), media_cfg, http_session, dry_run=dry_run)
                for f in files
            ]
            cover_url = None
            if cover_image:
                cover_url, cover_kind = resolve_media_url(
                    str(cover_image), media_cfg, http_session, dry_run=dry_run
                )
                if cover_kind != "image":
                    raise ValueError(f"cover_image for '{item_id}' must be an image")

            if dry_run:
                collab_note = f", collaborators={collaborators}" if collaborators else ""
                print(f"[dry-run] Would publish '{item_id}' ({mode}{collab_note}): {resolved_media}")
                continue

            assert publisher is not None
            result = publisher.publish_item(
                mode=mode,
                media_items=resolved_media,
                caption=caption,
                collaborators=collaborators,
                cover_url=cover_url,
                share_to_feed=share_to_feed,
                thumb_offset=int(thumb_offset) if thumb_offset is not None else None,
            )
            published_at = now_cairo().isoformat()
            item["status"] = "published"
            item["published_at"] = published_at
            item["ig_media_id"] = result["ig_media_id"]
            if result.get("permalink"):
                item["permalink"] = result["permalink"]
            item.pop("last_error", None)
            atomic_write_json(queue_path, queue)

            log_entry: dict[str, Any] = {
                "id": item_id,
                "type": mode,
                "status": "published",
                "ig_media_id": result["ig_media_id"],
                "creation_id": result["creation_id"],
                "permalink": result.get("permalink"),
                "media_urls": [u for u, _ in resolved_media],
                "published_at": published_at,
            }
            if collaborators:
                log_entry["collaborators"] = collaborators
            append_log_entry(log_path, log_entry)
            print(
                f"[ok] Published '{item_id}' -> ig_media_id={result['ig_media_id']}"
            )

        except Exception as exc:
            failures += 1
            err_msg = str(exc)
            print(f"[error] Failed '{item_id}': {err_msg}", file=sys.stderr)
            if dry_run:
                continue
            retries = int(item.get("retry_count", 0)) + 1
            item["retry_count"] = retries
            item["last_error"] = err_msg
            if retries >= MAX_RETRIES:
                item["status"] = "failed"
            atomic_write_json(queue_path, queue)

            append_log_entry(
                log_path,
                {
                    "id": item_id,
                    "type": mode,
                    "status": "error",
                    "retry_count": retries,
                    "error": err_msg,
                    "timestamp": now_cairo().isoformat(),
                },
            )

    return 1 if failures else 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Nizamy IG Autopilot publisher for @nizamy.app (Meta Graph API)"
    )
    parser.add_argument("--run-queue", action="store_true", help="Process due approved items in queue.json")
    parser.add_argument("--dry-run", action="store_true", help="Validate & convert PNGs without calling Meta POST APIs")
    parser.add_argument("--check-auth", action="store_true", help="Read-only GET /{IG_USER_ID}?fields=id,username check")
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

    if args.check_auth:
        ig_user_id, token = require_meta_credentials()
        publisher = InstagramPublisher(ig_user_id, token, api_version=api_version)
        info = publisher.check_auth()
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    media_cfg = build_media_config(args)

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
        if args.cover_image:
            cover_url, cover_kind = resolve_media_url(
                args.cover_image, media_cfg, http_session, dry_run=args.dry_run
            )
            if cover_kind != "image":
                raise ValueError("--cover-image must be an image")

        if args.dry_run:
            collab_note = f", collaborators={collaborators}" if collaborators else ""
            print(f"[dry-run] Direct {args.mode}{collab_note}: {resolved}")
            return 0

        ig_user_id, token = require_meta_credentials()
        publisher = InstagramPublisher(ig_user_id, token, api_version=api_version)
        result = publisher.publish_item(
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
            "status": "published",
            "ig_media_id": result["ig_media_id"],
            "creation_id": result["creation_id"],
            "permalink": result.get("permalink"),
            "media_urls": [u for u, _ in resolved],
            "published_at": published_at,
        }
        if collaborators:
            log_record["collaborators"] = collaborators
        append_log_entry(Path(args.log_file), log_record)
        print(json.dumps(log_record, ensure_ascii=False, indent=2))
        return 0

    publisher: InstagramPublisher | None = None
    if not args.dry_run:
        ig_user_id, token = require_meta_credentials()
        publisher = InstagramPublisher(ig_user_id, token, api_version=api_version)

    return process_queue(
        queue_path=Path(args.queue_file),
        log_path=Path(args.log_file),
        media_cfg=media_cfg,
        publisher=publisher,
        dry_run=args.dry_run,
        target_id=args.target_id,
    )


if __name__ == "__main__":
    raise SystemExit(main())
