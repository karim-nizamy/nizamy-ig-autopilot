#!/usr/bin/env python3
"""TikTok Content Posting API v2 publisher (Inbox / Draft Mode) for @nizamy.app.

Supports:
- OAuth v2 refresh_token exchange with automatic token rotation persistence:
  * Local `.env` update (UTF-8 without BOM, preserving all other lines)
  * GitHub Actions repo secret update via `gh secret set TIKTOK_REFRESH_TOKEN`
- Reels / single `.mp4` videos via `POST /v2/post/publish/inbox/video/init/`
  using official `FILE_UPLOAD` chunking rules (<= 64MB single chunk, > 64MB in 10MB
  chunks merging remainder into last chunk so every chunk is >= 5MB) and sequential
  PUT uploads checking 206 (intermediate) and 201 (final).
- Single photos and photo carousels via `POST /v2/post/publish/content/init/`
  in `MEDIA_UPLOAD` draft mode using `PULL_FROM_URL` exclusively from verified
  GitHub Pages URLs (`https://karim-nizamy.github.io/nizamy-ig-autopilot/`).
- Immediate clean skips for `story` (`skipped_unsupported`) and `.mp4` carousels
  (`skipped_video_carousel`), plus rate-limit detection (`rate_limited`).
"""

from __future__ import annotations

import os
import subprocess
import urllib.parse
from pathlib import Path
from typing import Any

import requests

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional fallback
    load_dotenv = None

TIKTOK_OAUTH_TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
TIKTOK_INBOX_VIDEO_INIT_URL = "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/"
TIKTOK_CONTENT_INIT_URL = "https://open.tiktokapis.com/v2/post/publish/content/init/"

VERIFIED_URL_PREFIX = "https://karim-nizamy.github.io/nizamy-ig-autopilot/"
DEFAULT_MEDIA_BASE_URL = "https://karim-nizamy.github.io/nizamy-ig-autopilot/ig_queue/"

TIKTOK_PHOTO_EXTS = {".jpg", ".jpeg", ".webp"}
TIKTOK_VIDEO_EXTS = {".mp4"}

MAX_SINGLE_CHUNK_BYTES = 64 * 1024 * 1024
MULTI_CHUNK_BYTES = 10 * 1024 * 1024
MIN_CHUNK_BYTES = 5 * 1024 * 1024

RATE_LIMIT_ERROR_CODES = {
    "spam_risk_too_many_pending_share",
    "spam_risk_too_many_posts",
}


class TikTokAPIError(RuntimeError):
    """Raised when TikTok API returns an error or unexpected HTTP status."""

    def __init__(self, message: str, *, code: str = "", log_id: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.log_id = log_id


def _load_env_if_needed(env_path: Path) -> None:
    """Load `.env` without overriding existing process environment variables."""
    if not env_path.is_file():
        return
    if load_dotenv is not None:
        load_dotenv(dotenv_path=env_path, override=False)
        return
    text = env_path.read_text(encoding="utf-8-sig")
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, val)


def has_tiktok_credentials(env_path: Path = Path(".env")) -> bool:
    """Return True if all required TikTok OAuth credentials exist in env or `.env`."""
    _load_env_if_needed(env_path)
    return all(
        bool(os.getenv(k, "").strip())
        for k in ("TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET", "TIKTOK_REFRESH_TOKEN")
    )


def _upsert_env_key(env_path: Path, key: str, value: str) -> None:
    """Update or append a key inside `.env` (UTF-8 without BOM), preserving other lines."""
    existing_text = ""
    if env_path.is_file():
        existing_text = env_path.read_text(encoding="utf-8-sig")

    lines = existing_text.splitlines()
    replaced = False
    out_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in line:
            cur_key = line.split("=", 1)[0].strip()
            if cur_key == key:
                out_lines.append(f"{key}={value}")
                replaced = True
                continue
        out_lines.append(line)

    if not replaced:
        out_lines.append(f"{key}={value}")

    tmp_path = env_path.with_suffix(env_path.suffix + ".tmp")
    tmp_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    tmp_path.replace(env_path)


def _update_github_secret(secret_name: str, secret_value: str) -> bool:
    """Update a repository GitHub Actions secret via `gh secret set` using stdin."""
    pat = os.getenv("GH_SECRETS_PAT", "").strip()
    if os.getenv("GITHUB_ACTIONS", "").lower() != "true" or not pat:
        return False

    child_env = os.environ.copy()
    child_env["GH_TOKEN"] = pat
    proc = subprocess.run(
        ["gh", "secret", "set", secret_name],
        input=secret_value,
        text=True,
        capture_output=True,
        env=child_env,
        check=False,
    )
    if proc.returncode != 0:
        err_snippet = (proc.stderr or proc.stdout or "").strip()[:200]
        print(f"[warn][tiktok] Failed to update GitHub secret {secret_name}: {err_snippet}")
        return False
    print(f"[tiktok] Rotated GitHub Actions secret {secret_name} successfully.")
    return True


def compute_video_chunks(video_size: int) -> tuple[int, int, list[tuple[int, int]]]:
    """Compute TikTok FILE_UPLOAD chunk_size, total_chunk_count, and inclusive byte ranges."""
    if video_size <= 0:
        raise ValueError(f"Video file is empty (size={video_size})")

    if video_size <= MAX_SINGLE_CHUNK_BYTES:
        return video_size, 1, [(0, video_size - 1)]

    chunk_size = MULTI_CHUNK_BYTES
    total_chunk_count = video_size // chunk_size
    ranges: list[tuple[int, int]] = []
    for idx in range(total_chunk_count):
        start = idx * chunk_size
        end = (video_size - 1) if idx == total_chunk_count - 1 else (start + chunk_size - 1)
        chunk_len = end - start + 1
        if chunk_len < MIN_CHUNK_BYTES:
            raise ValueError(f"Computed chunk {idx} smaller than 5MB ({chunk_len} bytes)")
        ranges.append((start, end))
    return chunk_size, total_chunk_count, ranges


def _truncate_title(caption: str, max_len: int = 85) -> str:
    """Build a clean single-line photo post title within TikTok's 85-char limit."""
    clean = " ".join(caption.strip().splitlines()).strip()
    if not clean:
        return "نظامي - Nizamy"
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip() + "…"


def _truncate_description(caption: str, max_len: int = 4000) -> str:
    """Preserve caption text within TikTok's 4000-char description limit."""
    clean = caption.strip()
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip() + "…"


class TikTokPublisher:
    """TikTok Content Posting API v2 client targeting Draft / Inbox mode."""

    def __init__(
        self,
        *,
        media_dir: Path = Path("ig_queue"),
        media_base_url: str = DEFAULT_MEDIA_BASE_URL,
        env_path: Path = Path(".env"),
    ) -> None:
        self.media_dir = Path(media_dir)
        self.media_base_url = (media_base_url or DEFAULT_MEDIA_BASE_URL).strip()
        if not self.media_base_url.endswith("/"):
            self.media_base_url += "/"
        self.env_path = Path(env_path)
        self.session = requests.Session()
        self._cached_access_token: str | None = None
        self.refresh_token_rotated = False

        _load_env_if_needed(self.env_path)
        self.client_key = os.getenv("TIKTOK_CLIENT_KEY", "").strip()
        self.client_secret = os.getenv("TIKTOK_CLIENT_SECRET", "").strip()
        self.refresh_token = os.getenv("TIKTOK_REFRESH_TOKEN", "").strip()

    def _persist_rotated_refresh_token(self, new_refresh_token: str) -> None:
        self.refresh_token = new_refresh_token
        self.refresh_token_rotated = True
        os.environ["TIKTOK_REFRESH_TOKEN"] = new_refresh_token

        if os.getenv("GITHUB_ACTIONS", "").lower() == "true" and os.getenv("GH_SECRETS_PAT", "").strip():
            _update_github_secret("TIKTOK_REFRESH_TOKEN", new_refresh_token)
        elif self.env_path.is_file():
            _upsert_env_key(self.env_path, "TIKTOK_REFRESH_TOKEN", new_refresh_token)
            print("[tiktok] Updated rotated TIKTOK_REFRESH_TOKEN in local .env.")

    def get_fresh_tiktok_access_token(self, force_refresh: bool = False) -> str:
        """Refresh and cache a TikTok OAuth access_token, handling token rotation safely."""
        if self._cached_access_token and not force_refresh:
            return self._cached_access_token

        if not self.client_key or not self.client_secret or not self.refresh_token:
            raise TikTokAPIError(
                "Missing TIKTOK_CLIENT_KEY, TIKTOK_CLIENT_SECRET, or TIKTOK_REFRESH_TOKEN",
                code="missing_credentials",
            )

        resp = self.session.post(
            TIKTOK_OAUTH_TOKEN_URL,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Cache-Control": "no-cache",
            },
            data={
                "client_key": self.client_key,
                "client_secret": self.client_secret,
                "grant_type": "refresh_token",
                "refresh_token": self.refresh_token,
            },
            timeout=30,
        )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise TikTokAPIError(
                f"Invalid JSON from TikTok OAuth token endpoint (HTTP {resp.status_code})"
            ) from exc

        err_code = str(payload.get("error") or "").strip()
        if not resp.ok or err_code or not payload.get("access_token"):
            err_desc = str(
                payload.get("error_description") or payload.get("message") or "Token refresh failed"
            )
            log_id = str(payload.get("log_id") or "")
            raise TikTokAPIError(
                f"TikTok OAuth refresh failed ({err_code or resp.status_code}): {err_desc}",
                code=err_code or f"http_{resp.status_code}",
                log_id=log_id,
            )

        returned_refresh = str(payload.get("refresh_token") or "").strip()
        if returned_refresh and returned_refresh != self.refresh_token:
            self._persist_rotated_refresh_token(returned_refresh)

        self._cached_access_token = str(payload["access_token"]).strip()
        return self._cached_access_token

    def _build_verified_photo_url(self, file_ref: str) -> str:
        """Build a verified GitHub Pages URL for a JPG/JPEG/WebP image."""
        raw = str(file_ref).strip()
        if raw.startswith(("http://", "https://")):
            encoded = urllib.parse.quote(raw, safe=":/?#[]@!$&'()*+,;=-._~")
        else:
            local = Path(raw)
            if not local.is_file():
                local = self.media_dir / raw
            if not local.is_file():
                raise FileNotFoundError(
                    f"Photo file not found for TikTok URL build: '{raw}' (checked {self.media_dir})"
                )
            try:
                rel_posix = local.resolve().relative_to(self.media_dir.resolve()).as_posix()
            except ValueError:
                rel_posix = local.name
            encoded = f"{self.media_base_url.rstrip('/')}/{urllib.parse.quote(rel_posix, safe='/')}"

        if not encoded.startswith(VERIFIED_URL_PREFIX) or "raw.githubusercontent.com" in encoded:
            raise ValueError(
                f"TikTok photo URL must use verified GitHub Pages prefix '{VERIFIED_URL_PREFIX}': {encoded}"
            )

        ext = Path(urllib.parse.urlparse(encoded).path).suffix.lower()
        if ext not in TIKTOK_PHOTO_EXTS:
            raise ValueError(f"TikTok Photo API requires .jpg/.jpeg/.webp (got '{ext}'): {encoded}")

        return encoded

    def _resolve_local_video(self, file_ref: str) -> Path:
        """Locate a local `.mp4` file inside working dir or `media_dir`."""
        raw = str(file_ref).strip()
        candidate = Path(raw)
        if not candidate.is_file():
            candidate = self.media_dir / raw
        if not candidate.is_file():
            raise FileNotFoundError(
                f"Local video file not found for TikTok FILE_UPLOAD: '{raw}' (checked {self.media_dir})"
            )
        if candidate.suffix.lower() not in TIKTOK_VIDEO_EXTS:
            raise ValueError(f"TikTok video upload expects .mp4 (got {candidate.name})")
        return candidate

    def _parse_api_response(self, resp: requests.Response, label: str) -> dict[str, Any]:
        try:
            payload = resp.json()
        except ValueError as exc:
            raise TikTokAPIError(
                f"Invalid JSON from TikTok {label} (HTTP {resp.status_code}): {resp.text[:200]}"
            ) from exc

        err_obj = payload.get("error") if isinstance(payload, dict) else None
        err_code = ""
        err_msg = ""
        log_id = ""
        if isinstance(err_obj, dict):
            err_code = str(err_obj.get("code") or "").strip()
            err_msg = str(err_obj.get("message") or "").strip()
            log_id = str(err_obj.get("log_id") or "").strip()
        elif isinstance(err_obj, str) and err_obj:
            err_code = err_obj
            err_msg = str(payload.get("error_description") or payload.get("message") or "")

        if not resp.ok or (err_code and err_code != "ok"):
            raise TikTokAPIError(
                f"TikTok {label} failed ({err_code or resp.status_code}): {err_msg or resp.text[:200]}",
                code=err_code or f"http_{resp.status_code}",
                log_id=log_id,
            )
        return payload

    def _upload_video_draft(self, video_path: Path) -> dict[str, Any]:
        access_token = self.get_fresh_tiktok_access_token()
        video_size = video_path.stat().st_size
        chunk_size, total_chunk_count, ranges = compute_video_chunks(video_size)

        init_body = {
            "source_info": {
                "source": "FILE_UPLOAD",
                "video_size": video_size,
                "chunk_size": chunk_size,
                "total_chunk_count": total_chunk_count,
            }
        }
        init_resp = self.session.post(
            TIKTOK_INBOX_VIDEO_INIT_URL,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json; charset=UTF-8",
            },
            json=init_body,
            timeout=30,
        )
        init_payload = self._parse_api_response(init_resp, "inbox/video/init")
        data = init_payload.get("data") or {}
        publish_id = str(data.get("publish_id") or "").strip()
        upload_url = str(data.get("upload_url") or "").strip()
        if not publish_id or not upload_url:
            raise TikTokAPIError(
                f"Missing publish_id or upload_url in TikTok video init response: {init_payload}"
            )

        with video_path.open("rb") as fh:
            for idx, (start, end) in enumerate(ranges):
                chunk_len = end - start + 1
                fh.seek(start)
                chunk_bytes = fh.read(chunk_len)
                if len(chunk_bytes) != chunk_len:
                    raise IOError(
                        f"Short read on {video_path.name}: expected {chunk_len} bytes, got {len(chunk_bytes)}"
                    )
                expected_status = 201 if idx == len(ranges) - 1 else 206
                put_resp = self.session.put(
                    upload_url,
                    headers={
                        "Content-Type": "video/mp4",
                        "Content-Length": str(chunk_len),
                        "Content-Range": f"bytes {start}-{end}/{video_size}",
                    },
                    data=chunk_bytes,
                    timeout=300,
                )
                if put_resp.status_code != expected_status:
                    raise TikTokAPIError(
                        f"TikTok video chunk {idx + 1}/{len(ranges)} PUT returned HTTP {put_resp.status_code} "
                        f"(expected {expected_status}): {put_resp.text[:200]}",
                        code=f"upload_http_{put_resp.status_code}",
                    )

        return {
            "tt_published": True,
            "tt_status": "draft_sent",
            "tt_publish_id": publish_id,
            "tiktok_code": str((init_payload.get("error") or {}).get("code") or "ok"),
        }

    def _upload_photo_draft(self, photo_urls: list[str], caption: str) -> dict[str, Any]:
        access_token = self.get_fresh_tiktok_access_token()
        body = {
            "post_info": {
                "title": _truncate_title(caption, 85),
                "description": _truncate_description(caption, 4000),
            },
            "source_info": {
                "source": "PULL_FROM_URL",
                "photo_cover_index": 0,
                "photo_images": photo_urls,
            },
            "post_mode": "MEDIA_UPLOAD",
            "media_type": "PHOTO",
        }
        resp = self.session.post(
            TIKTOK_CONTENT_INIT_URL,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json; charset=UTF-8",
            },
            json=body,
            timeout=30,
        )
        payload = self._parse_api_response(resp, "content/init")
        data = payload.get("data") or {}
        publish_id = str(data.get("publish_id") or "").strip()
        if not publish_id:
            raise TikTokAPIError(
                f"Missing publish_id in TikTok photo content/init response: {payload}"
            )
        return {
            "tt_published": True,
            "tt_status": "draft_sent",
            "tt_publish_id": publish_id,
            "tiktok_code": str((payload.get("error") or {}).get("code") or "ok"),
        }

    def publish_item(self, item: dict[str, Any]) -> dict[str, Any]:
        """Send a queue item to TikTok Inbox/Draft mode and return a structured result dict."""
        mode = str(item.get("type") or "").lower().strip()
        files = [str(f) for f in (item.get("tiktok_files") or item.get("files") or [])]
        caption = str(item.get("caption") or "")

        if mode == "story":
            return {
                "tt_published": False,
                "tt_status": "skipped_unsupported",
                "reason": "TikTok Content Posting API does not support Stories",
            }

        if not files:
            return {
                "tt_published": False,
                "tt_status": "failed",
                "tt_error": "Queue item has no media files",
            }

        try:
            is_single_mp4 = len(files) == 1 and Path(files[0]).suffix.lower() in TIKTOK_VIDEO_EXTS
            if mode == "reel" or is_single_mp4:
                video_path = self._resolve_local_video(files[0])
                return self._upload_video_draft(video_path)

            if any(Path(f).suffix.lower() in TIKTOK_VIDEO_EXTS for f in files):
                return {
                    "tt_published": False,
                    "tt_status": "skipped_video_carousel",
                    "reason": "TikTok Photo API accepts JPG/WebP only",
                }

            photo_urls = [self._build_verified_photo_url(f) for f in files]
            return self._upload_photo_draft(photo_urls, caption)

        except TikTokAPIError as exc:
            if exc.code in RATE_LIMIT_ERROR_CODES:
                return {
                    "tt_published": False,
                    "tt_status": "rate_limited",
                    "tiktok_code": exc.code,
                    "tt_error": str(exc)[:240],
                }
            return {
                "tt_published": False,
                "tt_status": "failed",
                "tiktok_code": exc.code,
                "tt_error": str(exc)[:240],
            }
        except Exception as exc:
            return {
                "tt_published": False,
                "tt_status": "failed",
                "tt_error": str(exc)[:240],
            }


def get_fresh_tiktok_access_token(
    env_path: Path = Path(".env"), force_refresh: bool = False
) -> str:
    """Convenience wrapper returning a fresh TikTok access_token."""
    return TikTokPublisher(env_path=env_path).get_fresh_tiktok_access_token(
        force_refresh=force_refresh
    )
