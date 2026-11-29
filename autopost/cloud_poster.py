"""Runs on GitHub Actions in the user's private 'autopost-cloud' repository: posts the
Instagram Reels whose time has come, so they go out with the computer off.

queue.json: [{"id", "asset": <release asset id>, "at": unix time, "caption"}]
The videos wait as assets of the release 'posts' and are deleted once posted.
done.json:  {"<id>": {"ok": bool, "url" or "error", "at": time posted}}
Secrets (as environment variables): IG_ACCESS_TOKEN, IG_USER_ID, IG_GRAPH_HOST.
Only the standard library and `requests` are used.
"""
import json
import os
import sys
import time

import requests

VERSION = "v23.0"
LATE = 6 * 3600  # a post found this late is still posted (GitHub's schedule can lag)


def base():
    return f"https://{os.environ.get('IG_GRAPH_HOST') or 'graph.facebook.com'}/{VERSION}"


def check(r, what):
    if r.status_code >= 400:
        raise RuntimeError(f"{what}: HTTP {r.status_code} {r.text[:300]}")
    return r


def post_reel(path, caption):
    token, user = os.environ["IG_ACCESS_TOKEN"], os.environ["IG_USER_ID"]
    c = check(requests.post(f"{base()}/{user}/media", timeout=60, data={
        "media_type": "REELS", "caption": caption, "share_to_feed": "true",
        "thumb_offset": "300", "upload_type": "resumable", "access_token": token}),
        "container").json()
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        check(requests.post(c["uri"], data=f, timeout=1800, headers={
            "Authorization": f"OAuth {token}", "offset": "0", "file_size": str(size)}),
            "upload")
    waited, pause = 0, 10
    while True:
        time.sleep(pause)
        waited += pause
        st = check(requests.get(f"{base()}/{c['id']}", timeout=30, params={
            "fields": "status_code,status", "access_token": token}), "status").json()
        if st.get("status_code") == "FINISHED":
            break
        if st.get("status_code") in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram rejected the video: {st.get('status')}")
        if waited > 15 * 60:
            raise RuntimeError("Instagram was still processing the video after 15 minutes")
        pause = min(pause + 5, 45)
    for attempt in range(4):
        r = requests.post(f"{base()}/{user}/media_publish", timeout=60, data={
            "creation_id": c["id"], "access_token": token})
        if r.status_code < 400 or attempt == 3:
            media = check(r, "publish").json()
            break
        time.sleep(15)
    link = requests.get(f"{base()}/{media['id']}", timeout=30, params={
        "fields": "permalink", "access_token": token})
    return link.json().get("permalink") if link.ok else f"instagram:{media['id']}"


def gh(method, path, **kw):
    headers = {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
               "Accept": "application/vnd.github+json", **kw.pop("headers", {})}
    return requests.request(method, f"https://api.github.com/repos/"
                            f"{os.environ['GITHUB_REPOSITORY']}{path}", headers=headers,
                            timeout=kw.pop("timeout", 120), **kw)


def fetch(asset):
    path = f"video-{asset}.mp4"
    r = gh("GET", f"/releases/assets/{asset}", headers={"Accept": "application/octet-stream"},
           stream=True, timeout=1800)
    check(r, "download")
    with open(path, "wb") as f:
        for chunk in r.iter_content(1 << 20):
            f.write(chunk)
    return path


def main():
    queue = json.load(open("queue.json", encoding="utf-8")) if os.path.exists("queue.json") else []
    done = json.load(open("done.json", encoding="utf-8")) if os.path.exists("done.json") else {}
    now, changed = time.time(), False
    for item in sorted(queue, key=lambda x: x["at"]):
        if item["id"] in done or item["at"] > now + 60:
            continue
        if now - item["at"] > LATE and not os.environ.get("POST_LATE"):
            done[item["id"]] = {"ok": False, "error": "too late (GitHub did not run in time)",
                                "at": now}
        else:
            try:
                url = post_reel(fetch(item["asset"]), item["caption"])
                done[item["id"]] = {"ok": True, "url": url, "at": time.time()}
                print("posted", item["id"], url)
            except Exception as e:
                done[item["id"]] = {"ok": False, "error": str(e)[:500], "at": time.time()}
                print("failed", item["id"], e, file=sys.stderr)
        changed = True
        gh("DELETE", f"/releases/assets/{item['asset']}")  # the video is not kept
        for f in os.listdir("."):
            if f.startswith("video-"):
                os.remove(f)
    if changed:
        json.dump(done, open("done.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
