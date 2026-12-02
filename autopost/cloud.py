"""Free cloud posting through GitHub Actions in the user's own private repository, so
posts go out with the computer off, and the phone app (docs/app) can post them.

- setup(token): with the user's GitHub token (classic, scopes: repo + workflow) it
  creates the private repository 'autopost-cloud', puts the poster and the workflow in
  it, and stores the Instagram and YouTube keys as encrypted Actions secrets.
- enqueue(...): uploads a video (Instagram's spec copy, which also suits YouTube) with its
  texts, its platforms and its time (None: it waits for the phone). The workflow runs at
  each posting minute, whenever queue.json changes (the phone saving it), and every 6
  hours. Only runs that are needed use free minutes.
- sync(): reads done.json and returns the results, which the tool then records.

queue.json: [{"id", "asset" | "blob", "at" (or null), "platforms", "caption",
              "yt": {"title", "description", "tags", "privacy"}, "title", "thumb",
              "from": "schedule" | "queue" | "phone", "added"}]
done.json:  {"<id>": {"ok", "url", "results": {platform: {"url", "id"} | {"error"}},
                      "error", "at"}}
"""
import base64
import datetime
import json
import logging
import os
import time
from pathlib import Path

import requests

from . import config

log = logging.getLogger("autopost.cloud")
API = "https://api.github.com"
REPO_NAME = "autopost-cloud"
APP_URL = "https://kibassj0-design.github.io/autopost/app/"


def _token():
    return os.environ.get("GH_TOKEN", "").strip()


def enabled(cfg):
    return bool(_token() and cfg.get("cloud", {}).get("repo"))


def _h():
    return {"Authorization": f"Bearer {_token()}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"}


def _req(method, path, **kw):
    r = requests.request(method, f"{API}{path}", headers=_h(), timeout=kw.pop("timeout", 120),
                         **kw)
    if r.status_code == 401:
        raise RuntimeError("توكن GitHub غير صالح أو انتهى. أنشئ توكنا جديدا والصقه.")
    return r


def _repo(cfg):
    return cfg["cloud"]["repo"]


def _get_file(repo, path):
    r = _req("GET", f"/repos/{repo}/contents/{path}")
    if r.status_code == 404:
        return None, None
    r.raise_for_status()
    d = r.json()
    try:
        text = base64.b64decode(d["content"]).decode("utf-8") if d.get("content") else None
    except UnicodeDecodeError:  # a picture: only its sha is needed
        text = None
    return text, d["sha"]


def _put_file(repo, path, data, message, sha=False):
    """Create or replace a small file in the repository. With `sha` given (None for a
    new file), GitHub refuses the write if the file changed meanwhile (409)."""
    if sha is False:
        _, sha = _get_file(repo, path)
    body = {"message": message, "content": base64.b64encode(
        data if isinstance(data, bytes) else data.encode("utf-8")).decode()}
    if sha:
        body["sha"] = sha
    r = _req("PUT", f"/repos/{repo}/contents/{path}", json=body)
    if r.status_code in (409, 422) and "sha" in r.text:
        raise _Changed()
    if r.status_code >= 400:
        raise RuntimeError(f"GitHub: {r.status_code} {r.text[:200]}")


def _delete_file(repo, path, message):
    _, sha = _get_file(repo, path)
    if sha:
        _req("DELETE", f"/repos/{repo}/contents/{path}", json={"message": message, "sha": sha})


class _Changed(Exception):
    """queue.json was changed by someone else (the phone) between reading and writing."""


def _edit_queue(cfg, change, message):
    """Read queue.json, apply change(queue) -> queue, write it back; again if the phone
    saved it in between. Returns the new queue."""
    repo = _repo(cfg)
    for _ in range(5):
        text, sha = _get_file(repo, "queue.json")
        queue = change(json.loads(text or "[]"))
        try:
            _put_file(repo, "queue.json", json.dumps(queue, ensure_ascii=False, indent=1),
                      message, sha=sha)
            return queue
        except _Changed:
            time.sleep(2)
    raise RuntimeError("GitHub: queue.json kept changing")


def _release(repo):
    """The release that holds the waiting videos as assets: assets are not kept in the
    repository's history, so deleting one after posting really frees the space."""
    r = _req("GET", f"/repos/{repo}/releases/tags/posts")
    if r.status_code == 200:
        return r.json()
    r = _req("POST", f"/repos/{repo}/releases", json={
        "tag_name": "posts", "name": "videos waiting to be posted", "prerelease": True,
        "body": "Managed by autopost. Each video is deleted after it is posted."})
    if r.status_code >= 400:
        raise RuntimeError(f"GitHub release: {r.status_code} {r.text[:160]}")
    return r.json()


def _upload_asset(repo, name, path):
    rel = _release(repo)
    for a in rel.get("assets", []):
        if a["name"] == name:
            _req("DELETE", f"/repos/{repo}/releases/assets/{a['id']}")
    with open(path, "rb") as f:
        r = requests.post(f"https://uploads.github.com/repos/{repo}/releases/{rel['id']}/assets",
                          params={"name": name}, data=f, timeout=1800,
                          headers={**_h(), "Content-Type": "video/mp4"})
    if r.status_code >= 400:
        raise RuntimeError(f"GitHub upload: {r.status_code} {r.text[:160]}")
    return r.json()["id"]


def _secret(repo, name, value):
    """Store an encrypted Actions secret (sealed with the repository's public key)."""
    from nacl import encoding, public
    key = _req("GET", f"/repos/{repo}/actions/secrets/public-key").json()
    box = public.SealedBox(public.PublicKey(key["key"].encode(), encoding.Base64Encoder()))
    sealed = base64.b64encode(box.encrypt(value.encode())).decode()
    r = _req("PUT", f"/repos/{repo}/actions/secrets/{name}",
             json={"encrypted_value": sealed, "key_id": key["key_id"]})
    if r.status_code >= 400:
        raise RuntimeError(f"GitHub secret {name}: {r.status_code} {r.text[:160]}")


WORKFLOW = """name: post
on:
  schedule:
{crons}
  push:
    paths: [queue.json]
  workflow_dispatch:
permissions:
  contents: write
concurrency:
  group: post
  cancel-in-progress: false
jobs:
  post:
    runs-on: ubuntu-latest
    timeout-minutes: 40
    steps:
      - uses: actions/checkout@v4
        with:
          ref: main  # the newest done.json, not the one of the moment this run was asked
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: pip install requests
      - name: Post what is due
        env:
          GITHUB_TOKEN: ${{{{ secrets.GITHUB_TOKEN }}}}
          IG_ACCESS_TOKEN: ${{{{ secrets.IG_ACCESS_TOKEN }}}}
          IG_USER_ID: ${{{{ secrets.IG_USER_ID }}}}
          IG_GRAPH_HOST: ${{{{ secrets.IG_GRAPH_HOST }}}}
          YT_CLIENT_ID: ${{{{ secrets.YT_CLIENT_ID }}}}
          YT_CLIENT_SECRET: ${{{{ secrets.YT_CLIENT_SECRET }}}}
          YT_REFRESH_TOKEN: ${{{{ secrets.YT_REFRESH_TOKEN }}}}
        run: python poster.py
      - name: Save the results
        if: always()
        run: |
          git config user.name "autopost-cloud"
          git config user.email "autopost-cloud@users.noreply.github.com"
          git add -A
          git diff --cached --quiet || git commit -m "posted"
          git pull --rebase -q || true
          git push
"""


def _workflow(times):
    """The workflow, with one run at each posting minute (UTC) and a 6-hourly catch-up."""
    lines = ["    - cron: '17 */6 * * *'"]
    for t in sorted(set(int(t) for t in times if t and t > time.time() - 3600))[:40]:
        d = datetime.datetime.fromtimestamp(t, datetime.timezone.utc)
        lines.append(f"    - cron: '{d.minute} {d.hour} {d.day} {d.month} *'")
    return WORKFLOW.format(crons="\n".join(lines))


def setup(cfg, token):
    """Create (or reuse) the private repository and put everything in place."""
    config.write_env({"GH_TOKEN": token.strip()})
    me = _req("GET", "/user")
    me.raise_for_status()
    login = me.json()["login"]
    scopes = me.headers.get("X-OAuth-Scopes", "")
    if scopes and ("repo" not in scopes or "workflow" not in scopes):
        raise RuntimeError("التوكن يحتاج صلاحيتي repo و workflow. أنشئه من جديد واختر الاثنتين.")
    repo = f"{login}/{REPO_NAME}"
    if _req("GET", f"/repos/{repo}").status_code == 404:
        r = _req("POST", "/user/repos", json={"name": REPO_NAME, "private": True,
                                             "auto_init": True,
                                             "description": "autopost: Instagram posts on time"})
        if r.status_code >= 400:
            raise RuntimeError(f"تعذّر إنشاء المستودع: {r.text[:160]}")
        time.sleep(3)
    config.save_config(cfg, {"cloud": {"repo": repo, "enabled": True}})
    poster = (Path(__file__).with_name("cloud_poster.py")).read_text(encoding="utf-8")
    _put_file(repo, "poster.py", poster, "poster")
    if _get_file(repo, "queue.json")[1] is None:
        _put_file(repo, "queue.json", "[]", "queue")
    if _get_file(repo, ".github/workflows/post.yml")[1] is None:
        _put_file(repo, ".github/workflows/post.yml", _workflow([]), "workflow")
    else:
        _set_times(cfg, queue(cfg))
    _release(repo)
    config.save_config(cfg, {"cloud": {"poster": ""}})
    upgrade(cfg)  # the poster's version, and the keys
    return repo


def upgrade(cfg):
    """After an update of the tool: put the new poster and workflow in the repository,
    and the keys it now uses. Once per new version of the poster."""
    import hashlib
    poster = Path(__file__).with_name("cloud_poster.py").read_text(encoding="utf-8")
    version = hashlib.sha1(poster.encode()).hexdigest()[:12]
    if cfg.get("cloud", {}).get("poster") == version:
        return False
    repo = _repo(cfg)
    _put_file(repo, "poster.py", poster, "poster update")
    text, sha = _get_file(repo, ".github/workflows/post.yml")
    want = _workflow([q.get("at") for q in queue(cfg)])
    if text != want:
        _put_file(repo, ".github/workflows/post.yml", want, "workflow update", sha=sha)
    push_secrets(cfg)
    config.save_config(cfg, {"cloud": {"poster": version}})
    log.info("Cloud poster updated (%s)", version)
    return True


def push_secrets(cfg):
    """Copy the Instagram and YouTube keys into the repository's encrypted secrets
    (again after a key changes, e.g. when it is renewed or an account is reconnected)."""
    repo = _repo(cfg)
    values = {}
    if config.connected("instagram"):
        values.update(IG_ACCESS_TOKEN=os.environ["IG_ACCESS_TOKEN"],
                      IG_USER_ID=os.environ["IG_USER_ID"],
                      IG_GRAPH_HOST=os.environ.get("IG_GRAPH_HOST") or "graph.facebook.com")
    if config.connected("youtube"):
        values.update(YT_CLIENT_ID=config.env("YT_CLIENT_ID"),
                      YT_CLIENT_SECRET=config.env("YT_CLIENT_SECRET"),
                      YT_REFRESH_TOKEN=config.get_tokens()["youtube"]["refresh_token"])
    if not values:
        raise RuntimeError("اربط انستغرام أو يوتيوب في الأداة أولا.")
    for name, value in values.items():
        if value:
            _secret(repo, name, value)
    config.save_config(cfg, {"cloud": {"secrets_at": time.time()}})


def refresh_secrets():
    """After a key changed: give the cloud the new one (quietly skipped when off)."""
    try:
        cfg = config.load()
        if enabled(cfg):
            push_secrets(cfg)
    except Exception as e:
        log.info("Cloud key update skipped: %s", e)


def cloud_platforms(platforms):
    """The platforms the cloud can post to (TikTok stays on the computer)."""
    return [p for p in platforms if p in ("instagram", "youtube") and config.connected(p)]


def enqueue(cfg, item_id, video_path, caption, at, platforms=("instagram",), yt=None,
            title="", thumb=None, source="schedule"):
    """Send one video to the cloud: posted at `at`, or kept for the phone when None."""
    repo = _repo(cfg)
    asset = _upload_asset(repo, f"{item_id}.mp4", Path(video_path))
    thumb_path = None
    if thumb and Path(thumb).is_file():
        thumb_path = f"thumbs/{item_id}.jpg"
        try:
            _put_file(repo, thumb_path, Path(thumb).read_bytes(), f"thumb {item_id}")
        except Exception as e:
            log.info("thumbnail not sent: %s", e)
            thumb_path = None
    entry = {"id": item_id, "asset": asset, "at": float(at) if at else None,
             "platforms": list(platforms), "caption": caption, "yt": yt,
             "title": title or (caption.splitlines() or [""])[0][:80], "thumb": thumb_path,
             "from": source, "added": time.time()}
    queue = _edit_queue(cfg, lambda q: [x for x in q if x["id"] != item_id] + [entry],
                        f"queue {item_id}")
    _set_times(cfg, queue)


def _set_times(cfg, queue):
    """Point the workflow's clock at the posting times now in the queue."""
    want = _workflow([q.get("at") for q in queue])
    text, sha = _get_file(_repo(cfg), ".github/workflows/post.yml")
    if text != want:
        _put_file(_repo(cfg), ".github/workflows/post.yml", want, "times", sha=sha)


def queue(cfg):
    text, _ = _get_file(_repo(cfg), "queue.json")
    return json.loads(text or "[]")


def remove(cfg, item_id):
    """Take a video out of the cloud (posted from the computer, or deleted there)."""
    repo, gone = _repo(cfg), []

    def change(q):
        gone[:] = [x for x in q if x["id"] == item_id]
        return [x for x in q if x["id"] != item_id]
    _edit_queue(cfg, change, f"remove {item_id}")
    for x in gone:
        if x.get("asset"):
            _req("DELETE", f"/repos/{repo}/releases/assets/{x['asset']}")
        if x.get("thumb"):
            _delete_file(repo, x["thumb"], f"remove {item_id}")
    return bool(gone)


def forget_done(cfg, ids):
    """Drop posted items from queue.json and their thumbnails, once recorded here."""
    ids, repo, gone = set(ids), _repo(cfg), []
    if not ids:
        return

    def change(q):
        gone[:] = [x for x in q if x["id"] in ids]
        return [x for x in q if x["id"] not in ids]
    _edit_queue(cfg, change, "tidy")
    for x in gone:
        if x.get("thumb"):
            _delete_file(repo, x["thumb"], "tidy")


def sync(cfg):
    """{item id: {"ok", "url" | "error", "results"}} for what the cloud has posted."""
    text, _ = _get_file(_repo(cfg), "done.json")
    return json.loads(text) if text else {}


def mobile_link(cfg):
    """The phone app's address, carrying the key in the part after '#', which the
    browser keeps on the phone and never sends to any server."""
    payload = json.dumps({"t": _token(), "r": _repo(cfg)}, separators=(",", ":"))
    key = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
    return f"{cfg.get('cloud', {}).get('app_url') or APP_URL}#k={key}"


def run_now(cfg):
    """Start the workflow right away (for a test)."""
    r = _req("POST", f"/repos/{_repo(cfg)}/actions/workflows/post.yml/dispatches",
             json={"ref": "main"})
    if r.status_code >= 400:
        raise RuntimeError(f"GitHub: {r.status_code} {r.text[:160]}")
