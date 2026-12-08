#!/usr/bin/env python3
"""Post queued videos and Reels to the EmmiGVS Facebook Page with the Graph API.

Each job is a JSON file in fb-queue/:
  {
    "file": "2026-12-07/animals_crow_genius.mp4",   # path in this repo
    "type": "video" | "reel",
    "title": "Why Are Crows So Smart?",
    "description": "..."
  }
After a try, the job moves to fb-done/<same name>.json with the result added
("status": "posted" + "post_id"/"video_id"/"url", or "status": "failed" + "error").
A job whose fb-done file already says "posted" is never posted again.

Needs the secret FB_PAGE_TOKEN (a long-lived Page access token).
Every run first checks the token and writes fb-done/token_check.json.
Push an empty file fb-queue/CHECK to run only the token check.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import requests

API = "v25.0"
GRAPH = f"https://graph.facebook.com/{API}"
GRAPH_VIDEO = f"https://graph-video.facebook.com/{API}"
RUPLOAD = f"https://rupload.facebook.com/video-upload/{API}"
QUEUE = Path("fb-queue")
DONE = Path("fb-done")
BANNED_WORDS = ("kid", "child")  # project rule: all-ages wording only

TOKEN = os.environ.get("FB_PAGE_TOKEN", "").strip()


class FBError(Exception):
    pass


def check(resp):
    try:
        data = resp.json()
    except ValueError:
        raise FBError(f"HTTP {resp.status_code}: {resp.text[:300]}")
    if resp.status_code >= 400 or (isinstance(data, dict) and "error" in data):
        err = data.get("error", data) if isinstance(data, dict) else data
        raise FBError(json.dumps(err)[:600])
    return data


def page_info():
    r = requests.get(f"{GRAPH}/me", params={"fields": "id,name", "access_token": TOKEN}, timeout=60)
    return check(r)


def probe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height:format=duration", "-of", "json", str(path)],
        capture_output=True, text=True, check=True).stdout
    j = json.loads(out)
    s = j["streams"][0]
    return int(s["width"]), int(s["height"]), float(j["format"]["duration"])


def post_video(page_id, path, title, description):
    with open(path, "rb") as fh:
        r = requests.post(
            f"{GRAPH_VIDEO}/{page_id}/videos",
            data={"access_token": TOKEN, "title": title, "description": description,
                  "published": "true"},
            files={"source": (path.name, fh, "video/mp4")},
            timeout=1800)
    video_id = check(r)["id"]
    return video_id


def post_reel(page_id, path, title, description):
    w, h, dur = probe(path)
    if not (3 <= dur <= 90) or h <= w:
        raise FBError(f"Not a valid Reel: {w}x{h}, {dur:.1f}s (needs vertical 9:16, 3-90 s)")
    start = check(requests.post(f"{GRAPH}/{page_id}/video_reels",
                                data={"upload_phase": "start", "access_token": TOKEN}, timeout=60))
    video_id = start["video_id"]
    size = path.stat().st_size
    with open(path, "rb") as fh:
        up = requests.post(f"{RUPLOAD}/{video_id}",
                           headers={"Authorization": f"OAuth {TOKEN}", "offset": "0",
                                    "file_size": str(size)},
                           data=fh, timeout=1800)
    if not check(up).get("success"):
        raise FBError(f"Reel upload did not succeed: {up.text[:300]}")
    check(requests.post(f"{GRAPH}/{page_id}/video_reels",
                        data={"upload_phase": "finish", "video_id": video_id,
                              "video_state": "PUBLISHED", "title": title,
                              "description": description, "access_token": TOKEN},
                        timeout=120))
    return video_id


def wait_ready(video_id, minutes=15):
    """Poll until Facebook finishes processing. Returns the last status dict."""
    status = {}
    for _ in range(minutes * 4):
        d = check(requests.get(f"{GRAPH}/{video_id}",
                               params={"fields": "status", "access_token": TOKEN}, timeout=60))
        status = d.get("status", {})
        vs = status.get("video_status")
        if vs in ("ready", "published"):
            return status
        if vs in ("error", "upload_failed", "expired"):
            raise FBError(f"Facebook processing failed: {json.dumps(status)[:500]}")
        time.sleep(15)
    return status


def links(video_id):
    try:
        d = check(requests.get(f"{GRAPH}/{video_id}",
                               params={"fields": "permalink_url,post_id", "access_token": TOKEN},
                               timeout=60))
    except FBError:
        return {}
    out = {}
    if d.get("permalink_url"):
        url = d["permalink_url"]
        out["url"] = url if url.startswith("http") else "https://www.facebook.com" + url
    if d.get("post_id"):
        out["post_id"] = d["post_id"]
    return out


def process(job_path, page_id):
    job = json.loads(job_path.read_text())
    done_path = DONE / job_path.name
    if done_path.exists() and json.loads(done_path.read_text()).get("status") == "posted":
        print(f"{job_path.name}: already posted, skipping")
        job_path.unlink()
        return True
    result = dict(job)
    result["tried_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        kind = job.get("type", "video")
        path = Path(job["file"])
        if not path.is_file():
            raise FBError(f"File not found in repo: {path}")
        title = job.get("title", "").strip()
        desc = job.get("description", "").strip()
        text = (title + " " + desc).lower()
        bad = [w for w in BANNED_WORDS if w in text]
        if bad:
            raise FBError(f"Title/description uses banned wording {bad}; fix the text first")
        print(f"{job_path.name}: posting {kind} {path} ...")
        if kind == "reel":
            vid = post_reel(page_id, path, title, desc)
        elif kind == "video":
            vid = post_video(page_id, path, title, desc)
        else:
            raise FBError(f"Unknown type {kind!r}")
        result["video_id"] = vid
        result["fb_status"] = wait_ready(vid)
        result.update(links(vid))
        result["status"] = "posted"
        print(f"{job_path.name}: posted, video_id={vid} url={result.get('url', '')}")
        ok = True
    except Exception as e:  # record any failure so the daily run can see it
        result["status"] = "failed"
        result["error"] = str(e)
        print(f"{job_path.name}: FAILED: {e}")
        ok = False
    DONE.mkdir(exist_ok=True)
    done_path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    job_path.unlink()
    return ok


def main():
    if not TOKEN:
        sys.exit("FB_PAGE_TOKEN secret is missing")
    DONE.mkdir(exist_ok=True)
    note = {"checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        info = page_info()
        note.update(ok=True, page_name=info.get("name"), page_id=info.get("id"))
    except Exception as e:
        note.update(ok=False, error=str(e))
    (DONE / "token_check.json").write_text(json.dumps(note, indent=2) + "\n")
    for marker in QUEUE.glob("CHECK*"):
        marker.unlink()
    if not note["ok"]:
        sys.exit(f"Token check failed: {note['error']}")
    print(f"Token OK for Page: {info.get('name')} (id {info.get('id')})")
    jobs = sorted(QUEUE.glob("*.json"))
    if not jobs:
        print("No jobs in fb-queue/")
        return
    results = [process(j, info["id"]) for j in jobs]
    if not all(results):
        sys.exit(1)


if __name__ == "__main__":
    main()
