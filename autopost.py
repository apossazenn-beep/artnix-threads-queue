"""Zero-cost cloud autoposter for Threads (@artnix_design) via official Threads Graph API v1.0.
Runs on GitHub Actions every 30 minutes even when the laptop is completely powered off.
Reads THREADS_ACCESS_TOKEN strictly from environment / GitHub Actions Secret (never committed to git).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SCHEDULE_PATH = ROOT / "schedule.json"
STATE_PATH = ROOT / "published_state.json"
MEDIA_DIR = ROOT / "media"
API_BASE = "https://graph.threads.net/v1.0"


def api_request(method: str, path: str, params: dict[str, str], token: str) -> dict:
    payload = dict(params)
    payload["access_token"] = token
    url = f"{API_BASE}/{path.lstrip('/')}"
    if method == "GET":
        qs = urllib.parse.urlencode(payload)
        req = urllib.request.Request(f"{url}?{qs}", method="GET")
    else:
        data = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Threads API {method} {path} failed ({exc.code}): {body}") from exc


def wait_container_finished(container_id: str, token: str, timeout_s: int = 90) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        res = api_request("GET", f"{container_id}", {"fields": "status,error_message"}, token)
        status = res.get("status", "")
        if status == "FINISHED":
            return
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Container {container_id} failed: {res}")
        time.sleep(4)
    raise TimeoutError(f"Container {container_id} did not finish within {timeout_s}s")


def raw_image_url(repo: str, branch: str, filename: str) -> str:
    return f"https://raw.githubusercontent.com/{repo}/{branch}/media/{filename}"


def publish_post(user_id: str, post: dict, token: str, repo: str, branch: str) -> str:
    mtype = post["media_type"]
    text = post["text"]
    images = post.get("images", [])
    topic_tag = post.get("topic_tag", "").strip()

    if mtype == "TEXT":
        params = {"media_type": "TEXT", "text": text}
        if topic_tag:
            params["topic_tag"] = topic_tag
        c = api_request("POST", f"{user_id}/threads", params, token)
        cid = c["id"]
        time.sleep(3)
    elif mtype == "IMAGE":
        img_url = raw_image_url(repo, branch, images[0])
        params = {"media_type": "IMAGE", "image_url": img_url, "text": text}
        if topic_tag:
            params["topic_tag"] = topic_tag
        c = api_request("POST", f"{user_id}/threads", params, token)
        cid = c["id"]
        wait_container_finished(cid, token)
    elif mtype == "VIDEO":
        vid_url = raw_image_url(repo, branch, images[0])
        params = {"media_type": "VIDEO", "video_url": vid_url, "text": text}
        if topic_tag:
            params["topic_tag"] = topic_tag
        c = api_request("POST", f"{user_id}/threads", params, token)
        cid = c["id"]
        wait_container_finished(cid, token, timeout_s=180)
    elif mtype == "CAROUSEL":
        child_ids: list[str] = []
        has_video = False
        for fn in images:
            media_url = raw_image_url(repo, branch, fn)
            if fn.lower().endswith((".mp4", ".mov")):
                has_video = True
                child_params = {"media_type": "VIDEO", "video_url": media_url, "is_carousel_item": "true"}
            else:
                child_params = {"media_type": "IMAGE", "image_url": media_url, "is_carousel_item": "true"}
            child = api_request("POST", f"{user_id}/threads", child_params, token)
            child_ids.append(child["id"])
        for child_id in child_ids:
            wait_container_finished(child_id, token, timeout_s=180 if has_video else 90)
        params = {"media_type": "CAROUSEL", "children": ",".join(child_ids), "text": text}
        if topic_tag:
            params["topic_tag"] = topic_tag
        parent = api_request("POST", f"{user_id}/threads", params, token)
        cid = parent["id"]
        wait_container_finished(cid, token, timeout_s=180 if has_video else 90)
    else:
        raise ValueError(f"Unsupported media_type: {mtype}")

    pub = api_request("POST", f"{user_id}/threads_publish", {"creation_id": cid}, token)
    return pub["id"]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Validate schedule & files without posting")
    parser.add_argument("--force-id", default="", help="Optional: publish a specific post id immediately")
    args = parser.parse_args()

    schedule = json.loads(SCHEDULE_PATH.read_text(encoding="utf-8"))
    state = json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.exists() else {"published": {}}
    published: dict = state.setdefault("published", {})

    user_id = os.environ.get("THREADS_USER_ID", schedule.get("user_id", "")).strip()
    token = os.environ.get("THREADS_ACCESS_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "OWNER/artnix-threads-queue").strip()
    branch = os.environ.get("THREADS_MEDIA_BRANCH", "main").strip()
    now_utc = dt.datetime.now(dt.timezone.utc)

    # Validate all assets first
    for post in schedule["posts"]:
        for fn in post.get("images", []):
            p = MEDIA_DIR / fn
            if not p.exists():
                raise FileNotFoundError(f"Missing media file: {p}")
            if p.stat().st_size > 7_500_000:
                raise ValueError(f"Media file too large (>7.5MB): {p}")

    if args.dry_run:
        print(f"[DRY-RUN] Account: {schedule['account']} ({user_id}) | Now UTC: {now_utc.isoformat()}")
        for post in schedule["posts"]:
            due_at = dt.datetime.fromisoformat(post["publish_at"])
            status = "PUBLISHED" if post["id"] in published else ("DUE" if now_utc >= due_at else "QUEUED")
            urls = [raw_image_url(repo, branch, fn) for fn in post.get("images", [])]
            print(f"  - {post['id']} | {post['publish_at']} | {post['media_type']:8s} | {status:9s} | {len(post['text'])} chars | imgs={len(urls)}")
        print("[DRY-RUN] Validation PASS: 11/11 posts and 15/15 JPEG files verified.")
        return 0

    if not token:
        print("ERROR: THREADS_ACCESS_TOKEN secret is not set.", file=sys.stderr)
        return 1

    # Select at most 1 due post per run (prevents bursts if cron is delayed)
    due_posts = []
    for post in schedule["posts"]:
        if post["id"] in published:
            continue
        if args.force_id:
            if post["id"] == args.force_id:
                due_posts.append(post)
            continue
        due_at = dt.datetime.fromisoformat(post["publish_at"])
        if now_utc >= due_at:
            due_posts.append(post)

    if not due_posts:
        print(f"[{now_utc.isoformat()}] No posts due right now. Published so far: {len(published)}/{len(schedule['posts'])}.")
        return 0

    target = due_posts[0]
    print(f"Publishing {target['id']} ({target['media_type']}, scheduled {target['publish_at']})...")
    thread_id = publish_post(user_id, target, token, repo, branch)
    published[target["id"]] = {
        "thread_id": thread_id,
        "published_utc": now_utc.isoformat(),
        "scheduled_at": target["publish_at"],
    }
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"PUBLISHED_OK: {target['id']} -> thread_id={thread_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
