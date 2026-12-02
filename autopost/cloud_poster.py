"""Runs on GitHub Actions in the user's private 'autopost-cloud' repository: posts the
videos whose time has come to Instagram and YouTube, so they go out with the computer
off. The phone app sets an item's time to now to post it at once.

queue.json: [{"id", "asset": <release asset id> | "blob": <git blob sha>, "at": unix time
              or null (waiting for the phone), "platforms", "caption", "yt": {...}}]
done.json:  {"<id>": {"ok", "url", "results": {platform: {"url", "id"} | {"error"}},
                      "error", "at"}}
Secrets (as environment variables): IG_ACCESS_TOKEN, IG_USER_ID, IG_GRAPH_HOST,
YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN. Only `requests` is needed.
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
    """Returns (permalink, media id)."""
    token, user = os.environ.get("IG_ACCESS_TOKEN"), os.environ.get("IG_USER_ID")
    if not token or not user:
        raise RuntimeError("Instagram is not connected in the cloud (open the tool once)")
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
    url = link.json().get("permalink") if link.ok else None
    return url or f"instagram:{media['id']}", media["id"]


def post_youtube(path, yt):
    """Returns (link, video id). A vertical video up to 3 minutes is listed as a Short."""
    need = ("YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN")
    if not all(os.environ.get(k) for k in need):
        raise RuntimeError("YouTube is not connected in the cloud (open the tool once)")
    tok = check(requests.post("https://oauth2.googleapis.com/token", timeout=30, data={
        "client_id": os.environ["YT_CLIENT_ID"], "client_secret": os.environ["YT_CLIENT_SECRET"],
        "refresh_token": os.environ["YT_REFRESH_TOKEN"], "grant_type": "refresh_token"}),
        "YouTube token").json()["access_token"]
    headers = {"Authorization": f"Bearer {tok}"}
    size = os.path.getsize(path)
    meta = {"snippet": {"title": (yt.get("title") or "Short")[:100],
                        "description": yt.get("description") or "",
                        "tags": yt.get("tags") or [], "categoryId": "22"},
            "status": {"privacyStatus": yt.get("privacy") or "public",
                       "selfDeclaredMadeForKids": False}}
    init = check(requests.post(
        "https://www.googleapis.com/upload/youtube/v3/videos",
        params={"uploadType": "resumable", "part": "snippet,status"},
        headers={**headers, "X-Upload-Content-Type": "video/mp4",
                 "X-Upload-Content-Length": str(size)}, json=meta, timeout=60), "YouTube init")
    with open(path, "rb") as f:
        r = check(requests.put(init.headers["Location"], data=f, timeout=1800, headers={
            **headers, "Content-Type": "video/mp4"}), "YouTube upload")
    vid = r.json()["id"]
    short = yt.get("vertical", True)
    return (f"https://www.youtube.com/shorts/{vid}" if short else f"https://youtu.be/{vid}"), vid


def gh(method, path, **kw):
    headers = {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
               "Accept": "application/vnd.github+json", **kw.pop("headers", {})}
    return requests.request(method, f"https://api.github.com/repos/"
                            f"{os.environ['GITHUB_REPOSITORY']}{path}", headers=headers,
                            timeout=kw.pop("timeout", 120), **kw)


def fetch(item):
    """The video: a release asset (sent by the computer) or a git blob (sent by the phone)."""
    if item.get("asset"):
        path = f"video-{item['asset']}.mp4"
        r = gh("GET", f"/releases/assets/{item['asset']}",
               headers={"Accept": "application/octet-stream"}, stream=True, timeout=1800)
    else:
        path = f"video-{item['blob'][:12]}.mp4"
        r = gh("GET", f"/git/blobs/{item['blob']}",
               headers={"Accept": "application/vnd.github.raw"}, stream=True, timeout=1800)
    check(r, "download")
    with open(path, "wb") as f:
        for chunk in r.iter_content(1 << 20):
            f.write(chunk)
    return path


def caption_of(item):
    if item.get("caption"):
        return item["caption"]
    yt = item.get("yt") or {}
    return "\n\n".join(x for x in (yt.get("title"), yt.get("description")) if x)


def post_item(item):
    results = {}
    path = fetch(item)
    for platform in item.get("platforms") or ["instagram"]:
        try:
            if platform == "instagram":
                url, rid = post_reel(path, caption_of(item))
            elif platform == "youtube":
                yt = dict(item.get("yt") or {})
                if not yt.get("title"):
                    first = (item.get("caption") or "").strip().splitlines() or ["Short"]
                    yt = {"title": first[0][:100], "description": item.get("caption") or "",
                          **yt}
                url, rid = post_youtube(path, yt)
            else:
                continue  # TikTok is posted by the computer
            results[platform] = {"url": url, "id": rid}
            print("posted", item["id"], platform, url)
        except Exception as e:
            results[platform] = {"error": str(e)[:400]}
            print("failed", item["id"], platform, e, file=sys.stderr)
    return results


def main():
    queue = json.load(open("queue.json", encoding="utf-8")) if os.path.exists("queue.json") else []
    done = json.load(open("done.json", encoding="utf-8")) if os.path.exists("done.json") else {}
    now, changed = time.time(), False
    for item in sorted((q for q in queue if q.get("at")), key=lambda x: x["at"]):
        if item["id"] in done or item["at"] > now + 60:
            continue
        if now - item["at"] > LATE and not os.environ.get("POST_LATE"):
            done[item["id"]] = {"ok": False, "error": "too late (GitHub did not run in time)",
                                "results": {}, "at": now}
        else:
            try:
                results = post_item(item)
            except Exception as e:
                results = {"_": {"error": str(e)[:400]}}
            urls = [r["url"] for r in results.values() if "url" in r]
            errors = [f"{p}: {r['error']}" for p, r in results.items() if "error" in r]
            ig = results.get("instagram", {})
            done[item["id"]] = {"ok": bool(urls), "url": ig.get("url") or (urls[0] if urls else ""),
                                "results": results, "error": "; ".join(errors)[:600],
                                "title": item.get("title", ""),
                                "at": time.time()}
        changed = True
        if item.get("asset"):
            gh("DELETE", f"/releases/assets/{item['asset']}")  # the video is not kept
        for f in os.listdir("."):
            if f.startswith("video-"):
                os.remove(f)
        # Saved after each post, so a later failure or timeout cannot repost it.
        json.dump(done, open("done.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    if not changed:
        print("nothing due")


if __name__ == "__main__":
    main()
