#!/usr/bin/env python3
"""Sync 3-platform analytics & comments (IG, FB, TikTok) and handle dashboard actions.

Usage:
  python sync_analytics.py --sync
  python sync_analytics.py --reply --platform ig --comment-id 12345 --message "شكراً لك 💚"
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

try:
    from tiktok_publisher import TikTokPublisher, has_tiktok_credentials
except Exception:
    TikTokPublisher = None  # type: ignore[assignment]
    has_tiktok_credentials = lambda *a, **kw: False  # type: ignore[assignment]

GRAPH_VERSION = os.getenv("GRAPH_API_VERSION", "v21.0").strip() or "v21.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_VERSION}"
DEFAULT_FB_PAGE_ID = "1491203177416349"
TIMEOUT = 25


def _load_dotenv(env_path: Path = Path(".env")) -> None:
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def _safe_int(val: Any) -> int:
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return 0


def _graph_get(path: str, token: str, params: dict[str, Any] | None = None) -> tuple[dict[str, Any] | None, str | None]:
    q = dict(params or {})
    q["access_token"] = token
    url = path if path.startswith("http") else f"{GRAPH_BASE}/{path.lstrip('/')}"
    try:
        resp = requests.get(url, params=q, timeout=TIMEOUT)
        data = resp.json() if resp.content else {}
        if resp.status_code >= 400 or "error" in data:
            err = data.get("error", {}) if isinstance(data, dict) else {}
            msg = err.get("message") or f"HTTP {resp.status_code}"
            return None, str(msg)
        return data if isinstance(data, dict) else {}, None
    except Exception as exc:
        return None, str(exc)


def _graph_post(path: str, token: str, payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    data = dict(payload)
    data["access_token"] = token
    url = f"{GRAPH_BASE}/{path.lstrip('/')}"
    try:
        resp = requests.post(url, data=data, timeout=TIMEOUT)
        body = resp.json() if resp.content else {}
        if resp.status_code >= 400 or "error" in body:
            err = body.get("error", {}) if isinstance(body, dict) else {}
            msg = err.get("message") or f"HTTP {resp.status_code}"
            return None, str(msg)
        return body if isinstance(body, dict) else {}, None
    except Exception as exc:
        return None, str(exc)


def get_fb_page_token(user_token: str, page_id: str) -> str | None:
    if not user_token or not page_id:
        return None
    next_url: str | None = "me/accounts"
    params: dict[str, Any] | None = {"fields": "id,name,access_token", "limit": 50}
    while next_url:
        data, err = _graph_get(next_url, user_token, params)
        params = None
        if err or not data:
            return None
        for page in data.get("data", []):
            if str(page.get("id") or "") == str(page_id):
                tok = str(page.get("access_token") or "").strip()
                return tok or None
        next_url = (data.get("paging") or {}).get("next")
    return None


def fetch_ig_metrics(media_id: str, token: str, item_type: str) -> dict[str, Any]:
    out: dict[str, Any] = {
        "media_id": media_id,
        "views": 0,
        "reach": 0,
        "likes": 0,
        "comments_count": 0,
        "shares": 0,
        "saved": 0,
        "comments": [],
        "error": None,
    }
    if not media_id or not token:
        return out

    base, err = _graph_get(
        media_id,
        token,
        {"fields": "like_count,comments_count,permalink,timestamp,media_type,media_product_type"},
    )
    if base:
        out["likes"] = _safe_int(base.get("like_count"))
        out["comments_count"] = _safe_int(base.get("comments_count"))
        if base.get("permalink"):
            out["permalink"] = base["permalink"]
    elif err:
        out["error"] = err

    # Insights: try rich metric sets gracefully (Meta v21+ uses `views`, older/some types use `reach,saved,shares`)
    metric_candidates = (
        ["views,reach,saved,shares,total_interactions", "reach,saved,shares", "reach,views", "reach"]
        if item_type != "story"
        else ["views,reach,replies,shares", "reach"]
    )
    for metric_str in metric_candidates:
        ins, ins_err = _graph_get(f"{media_id}/insights", token, {"metric": metric_str})
        if ins and isinstance(ins.get("data"), list):
            for entry in ins["data"]:
                name = str(entry.get("name") or "")
                vals = entry.get("values") or []
                val = _safe_int(vals[0].get("value") if vals and isinstance(vals[0], dict) else entry.get("total_value", {}).get("value"))
                if name == "views":
                    out["views"] = max(out["views"], val)
                elif name == "plays":
                    out["views"] = max(out["views"], val)
                elif name == "reach":
                    out["reach"] = max(out["reach"], val)
                elif name == "saved":
                    out["saved"] = max(out["saved"], val)
                elif name == "shares":
                    out["shares"] = max(out["shares"], val)
            break

    if out["views"] == 0 and out["reach"] > 0:
        out["views"] = out["reach"]

    # Comments (not supported on expired stories)
    if item_type != "story":
        c_data, _ = _graph_get(
            f"{media_id}/comments",
            token,
            {
                "fields": "id,username,text,timestamp,like_count,replies{id,username,text,timestamp}",
                "limit": 30,
            },
        )
        if c_data and isinstance(c_data.get("data"), list):
            comments = []
            for c in c_data["data"]:
                replies = []
                for r in (c.get("replies") or {}).get("data", []):
                    replies.append(
                        {
                            "id": str(r.get("id") or ""),
                            "author": str(r.get("username") or "nizamy.app"),
                            "text": str(r.get("text") or ""),
                            "timestamp": str(r.get("timestamp") or ""),
                        }
                    )
                comments.append(
                    {
                        "id": str(c.get("id") or ""),
                        "platform": "ig",
                        "author": str(c.get("username") or "مستخدم"),
                        "text": str(c.get("text") or ""),
                        "timestamp": str(c.get("timestamp") or ""),
                        "likes": _safe_int(c.get("like_count")),
                        "replies": replies,
                    }
                )
            out["comments"] = comments
            if out["comments_count"] == 0 and comments:
                out["comments_count"] = len(comments)
    return out


def fetch_fb_metrics(post_id: str, page_token: str, item_type: str) -> dict[str, Any]:
    out: dict[str, Any] = {
        "post_id": post_id,
        "views": 0,
        "reach": 0,
        "likes": 0,
        "comments_count": 0,
        "shares": 0,
        "comments": [],
        "error": None,
    }
    if not post_id or not page_token:
        return out

    # Video / Reel IDs vs Page_Post IDs
    fields = (
        "likes.summary(true),comments.summary(true),views,permalink_url"
        if "_" not in post_id
        else "reactions.summary(total_count),comments.summary(total_count),shares,permalink_url"
    )
    base, err = _graph_get(post_id, page_token, {"fields": fields})
    if base:
        if "reactions" in base:
            out["likes"] = _safe_int((base.get("reactions") or {}).get("summary", {}).get("total_count"))
        elif "likes" in base:
            out["likes"] = _safe_int((base.get("likes") or {}).get("summary", {}).get("total_count"))
        out["comments_count"] = _safe_int((base.get("comments") or {}).get("summary", {}).get("total_count"))
        out["shares"] = _safe_int((base.get("shares") or {}).get("count"))
        if base.get("views"):
            out["views"] = _safe_int(base.get("views"))
        if base.get("permalink_url"):
            out["permalink"] = base["permalink_url"]
    elif err:
        out["error"] = err

    # Insights (try gracefully)
    insight_candidates = (
        ["post_impressions_unique,post_impressions", "post_impressions_unique"]
        if "_" in post_id
        else ["blue_reels_play_count,post_impressions_unique", "total_video_views_unique,total_video_views", "post_impressions_unique"]
    )
    for m_str in insight_candidates:
        ins, _ = _graph_get(f"{post_id}/insights", page_token, {"metric": m_str})
        if ins and isinstance(ins.get("data"), list):
            for entry in ins["data"]:
                name = str(entry.get("name") or "")
                vals = entry.get("values") or []
                val = _safe_int(vals[0].get("value") if vals and isinstance(vals[0], dict) else 0)
                if "unique" in name:
                    out["reach"] = max(out["reach"], val)
                elif "play" in name or "view" in name or "impressions" in name:
                    out["views"] = max(out["views"], val)
            break

    if out["views"] == 0 and out["reach"] > 0:
        out["views"] = out["reach"]
    if out["reach"] == 0 and out["views"] > 0:
        out["reach"] = out["views"]

    # Comments
    c_data, _ = _graph_get(
        f"{post_id}/comments",
        page_token,
        {
            "fields": "id,from{name},message,created_time,like_count,comments{id,from{name},message,created_time}",
            "limit": 30,
            "order": "reverse_chronological",
        },
    )
    if c_data and isinstance(c_data.get("data"), list):
        comments = []
        for c in c_data["data"]:
            replies = []
            for r in (c.get("comments") or {}).get("data", []):
                replies.append(
                    {
                        "id": str(r.get("id") or ""),
                        "author": str((r.get("from") or {}).get("name") or "نظامي"),
                        "text": str(r.get("message") or ""),
                        "timestamp": str(r.get("created_time") or ""),
                    }
                )
            comments.append(
                {
                    "id": str(c.get("id") or ""),
                    "platform": "fb",
                    "author": str((c.get("from") or {}).get("name") or "متابع فيسبوك"),
                    "text": str(c.get("message") or ""),
                    "timestamp": str(c.get("created_time") or ""),
                    "likes": _safe_int(c.get("like_count")),
                    "replies": replies,
                }
            )
        out["comments"] = comments
    return out


def fetch_tiktok_videos() -> tuple[list[dict[str, Any]], str | None]:
    if TikTokPublisher is None or not has_tiktok_credentials():
        return [], "missing_credentials"
    try:
        pub = TikTokPublisher()
        token = pub.get_fresh_tiktok_access_token()
        url = "https://open.tiktokapis.com/v2/video/list/"
        params = {
            "fields": "id,title,video_description,create_time,share_url,view_count,like_count,comment_count,share_count"
        }
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        resp = requests.post(url, params=params, headers=headers, json={"max_count": 20}, timeout=TIMEOUT)
        body = resp.json() if resp.content else {}
        err_obj = body.get("error") or {}
        err_code = str(err_obj.get("code") or "")
        if resp.status_code >= 400 or (err_code and err_code != "ok"):
            return [], f"{err_code or resp.status_code}: {err_obj.get('message') or 'TikTok video.list unavailable'}"
        videos = (body.get("data") or {}).get("videos") or []
        return videos if isinstance(videos, list) else [], None
    except Exception as exc:
        return [], str(exc)


def _norm_ar(text: str) -> str:
    clean = re.sub(r"[^\w\u0600-\u06FF]+", " ", (text or "").lower())
    return " ".join(clean.split())


def match_tiktok_video(item: dict[str, Any], tt_videos: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not tt_videos:
        return None
    tt_url = str(item.get("tt_url") or item.get("tt_post_url") or "")
    m = re.search(r"/video/(\d+)", tt_url)
    if m:
        vid_id = m.group(1)
        for v in tt_videos:
            if str(v.get("id") or "") == vid_id:
                return v
    first_line = _norm_ar((item.get("caption") or "").split("\n")[0])[:40]
    if len(first_line) >= 12:
        for v in tt_videos:
            cand = _norm_ar(f"{v.get('title') or ''} {v.get('video_description') or ''}")
            if first_line[:22] in cand:
                return v
    return None


def run_sync(repo_root: Path = Path(".")) -> dict[str, Any]:
    queue_path = repo_root / "queue.json"
    out_path = repo_root / "analytics.json"
    queue = json.loads(queue_path.read_text(encoding="utf-8-sig")) if queue_path.is_file() else []

    meta_token = os.getenv("META_ACCESS_TOKEN", "").strip()
    fb_page_id = os.getenv("FB_PAGE_ID", DEFAULT_FB_PAGE_ID).strip() or DEFAULT_FB_PAGE_ID
    fb_page_token = get_fb_page_token(meta_token, fb_page_id) if meta_token else None

    tt_videos, tt_note = fetch_tiktok_videos()

    items_map: dict[str, Any] = {}
    totals = {
        "views": 0,
        "reach": 0,
        "likes": 0,
        "comments": 0,
        "shares": 0,
        "saved": 0,
        "ig_views": 0,
        "fb_views": 0,
        "tt_views": 0,
        "tracked_items": 0,
    }
    by_type: dict[str, dict[str, Any]] = {}

    for item in queue:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or "")
        if not item_id:
            continue
        ig_id = str(item.get("ig_media_id") or "").strip()
        fb_id = str(item.get("fb_post_id") or "").strip()
        if not ig_id and not fb_id and item.get("status") != "published":
            continue

        item_type = str(item.get("type") or "post")
        ig_m = fetch_ig_metrics(ig_id, meta_token, item_type) if (ig_id and meta_token) else None
        fb_m = fetch_fb_metrics(fb_id, fb_page_token, item_type) if (fb_id and fb_page_token) else None
        tt_v = match_tiktok_video(item, tt_videos)
        tt_m = (
            {
                "video_id": str(tt_v.get("id") or ""),
                "views": _safe_int(tt_v.get("view_count")),
                "likes": _safe_int(tt_v.get("like_count")),
                "comments_count": _safe_int(tt_v.get("comment_count")),
                "shares": _safe_int(tt_v.get("share_count")),
                "share_url": str(tt_v.get("share_url") or ""),
            }
            if tt_v
            else None
        )

        sum_views = (ig_m["views"] if ig_m else 0) + (fb_m["views"] if fb_m else 0) + (tt_m["views"] if tt_m else 0)
        sum_reach = (ig_m["reach"] if ig_m else 0) + (fb_m["reach"] if fb_m else 0) + (tt_m["views"] if tt_m else 0)
        sum_likes = (ig_m["likes"] if ig_m else 0) + (fb_m["likes"] if fb_m else 0) + (tt_m["likes"] if tt_m else 0)
        sum_comments = (
            (ig_m["comments_count"] if ig_m else 0)
            + (fb_m["comments_count"] if fb_m else 0)
            + (tt_m["comments_count"] if tt_m else 0)
        )
        sum_shares = (ig_m["shares"] if ig_m else 0) + (fb_m["shares"] if fb_m else 0) + (tt_m["shares"] if tt_m else 0)
        sum_saved = ig_m["saved"] if ig_m else 0
        # Weighted score: saves & comments signal strong intent (Nizamy downloads!)
        score = sum_views + (sum_likes * 8) + (sum_comments * 25) + (sum_saved * 30) + (sum_shares * 20)

        merged_comments = []
        if ig_m and ig_m.get("comments"):
            merged_comments.extend(ig_m["comments"])
        if fb_m and fb_m.get("comments"):
            merged_comments.extend(fb_m["comments"])
        merged_comments.sort(key=lambda c: str(c.get("timestamp") or ""), reverse=True)

        items_map[item_id] = {
            "id": item_id,
            "type": item_type,
            "ig": ig_m,
            "fb": fb_m,
            "tt": tt_m,
            "totals": {
                "views": sum_views,
                "reach": sum_reach,
                "likes": sum_likes,
                "comments": sum_comments,
                "shares": sum_shares,
                "saved": sum_saved,
                "score": score,
            },
            "comments": merged_comments[:50],
        }

        totals["views"] += sum_views
        totals["reach"] += sum_reach
        totals["likes"] += sum_likes
        totals["comments"] += sum_comments
        totals["shares"] += sum_shares
        totals["saved"] += sum_saved
        totals["ig_views"] += ig_m["views"] if ig_m else 0
        totals["fb_views"] += fb_m["views"] if fb_m else 0
        totals["tt_views"] += tt_m["views"] if tt_m else 0
        totals["tracked_items"] += 1

        bucket = by_type.setdefault(
            item_type, {"count": 0, "views": 0, "likes": 0, "comments": 0, "saved": 0, "shares": 0}
        )
        bucket["count"] += 1
        bucket["views"] += sum_views
        bucket["likes"] += sum_likes
        bucket["comments"] += sum_comments
        bucket["saved"] += sum_saved
        bucket["shares"] += sum_shares

    format_summary = {}
    for t, b in by_type.items():
        cnt = max(1, b["count"])
        format_summary[t] = {
            **b,
            "avg_views": round(b["views"] / cnt),
            "avg_comments": round(b["comments"] / cnt, 1),
            "avg_saved": round(b["saved"] / cnt, 1),
        }

    ranked = sorted(items_map.values(), key=lambda x: x["totals"]["score"], reverse=True)
    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "tiktok_status": "ok" if not tt_note else tt_note,
        "tiktok_unmatched_videos": len(tt_videos),
        "totals": totals,
        "format_summary": format_summary,
        "top_ids": [x["id"] for x in ranked[:15]],
        "items": items_map,
    }
    tmp = out_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(out_path)
    print(f"[ok][analytics] Synced {totals['tracked_items']} items -> analytics.json (total views={totals['views']}, comments={totals['comments']})")
    return payload


def run_reply(platform: str, comment_id: str, message: str) -> None:
    meta_token = os.getenv("META_ACCESS_TOKEN", "").strip()
    fb_page_id = os.getenv("FB_PAGE_ID", DEFAULT_FB_PAGE_ID).strip() or DEFAULT_FB_PAGE_ID
    if not meta_token:
        raise RuntimeError("Missing META_ACCESS_TOKEN")
    if not comment_id or not message.strip():
        raise RuntimeError("comment_id and message are required")

    plat = platform.strip().lower()
    if plat == "ig":
        res, err = _graph_post(f"{comment_id}/replies", meta_token, {"message": message.strip()})
        if err:
            raise RuntimeError(f"Instagram reply failed: {err}")
        print(f"[ok][reply][ig] Replied to {comment_id} -> {res}")
    elif plat == "fb":
        page_token = get_fb_page_token(meta_token, fb_page_id)
        if not page_token:
            raise RuntimeError("Could not resolve Facebook Page Access Token")
        res, err = _graph_post(f"{comment_id}/comments", page_token, {"message": message.strip()})
        if err:
            raise RuntimeError(f"Facebook reply failed: {err}")
        print(f"[ok][reply][fb] Replied to {comment_id} -> {res}")
    else:
        raise RuntimeError(f"Unsupported reply platform: {platform} (use 'ig' or 'fb')")


def main() -> int:
    _load_dotenv()
    parser = argparse.ArgumentParser(description="Nizamy 3-Platform Analytics & Comment Actions")
    parser.add_argument("--sync", action="store_true", help="Sync analytics & comments into analytics.json")
    parser.add_argument("--reply", action="store_true", help="Reply to an IG or FB comment")
    parser.add_argument("--platform", default="", help="ig or fb")
    parser.add_argument("--comment-id", default="", help="Target comment ID")
    parser.add_argument("--message", default="", help="Reply text")
    args = parser.parse_args()

    if args.reply:
        run_reply(args.platform, args.comment_id, args.message)
        run_sync()
        return 0
    if args.sync:
        run_sync()
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
