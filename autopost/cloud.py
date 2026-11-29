"""Free cloud posting for Instagram through GitHub Actions in the user's own private
repository, so scheduled Reels go out with the computer off.

- setup(token): with the user's GitHub token (classic, scopes: repo + workflow) it
  creates the private repository 'autopost-cloud', puts the poster and the workflow in
  it, and stores the Instagram keys as encrypted Actions secrets.
- enqueue(...): uploads a scheduled Reel (Instagram's spec copy) with its caption and
  time, and sets the workflow to run at that minute (GitHub runs it within minutes;
  a 6-hourly run catches any missed one). Only runs that are needed use free minutes.
- sync(): reads done.json and returns the results, which the schedule then shows.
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
    return base64.b64decode(d["content"]).decode("utf-8") if d.get("content") is not None \
        else None, d["sha"]


def _put_file(repo, path, data, message):
    """Create or replace a small file (text) in the repository."""
    _, sha = _get_file(repo, path)
    body = {"message": message, "content": base64.b64encode(
        data if isinstance(data, bytes) else data.encode("utf-8")).decode()}
    if sha:
        body["sha"] = sha
    r = _req("PUT", f"/repos/{repo}/contents/{path}", json=body)
    if r.status_code >= 400:
        raise RuntimeError(f"GitHub: {r.status_code} {r.text[:200]}")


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
        run: python poster.py
      - name: Save the results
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
    for t in sorted(set(int(t) for t in times if t > time.time() - 3600))[:40]:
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
    _put_file(repo, ".github/workflows/post.yml", _workflow([]), "workflow")
    _release(repo)
    push_secrets(cfg)
    return repo


def push_secrets(cfg):
    """Copy the Instagram keys into the repository's encrypted secrets (again after the
    key changes, e.g. when it is renewed)."""
    repo = _repo(cfg)
    for name in ("IG_ACCESS_TOKEN", "IG_USER_ID", "IG_GRAPH_HOST"):
        value = os.environ.get(name) or ("graph.facebook.com" if name == "IG_GRAPH_HOST" else "")
        if not value:
            raise RuntimeError("اربط انستغرام في الأداة أولا.")
        _secret(repo, name, value)
    config.save_config(cfg, {"cloud": {"secrets_at": time.time()}})


def enqueue(cfg, item_id, video_path, caption, at):
    """Send one Reel to the cloud for its time."""
    repo = _repo(cfg)
    asset = _upload_asset(repo, f"{item_id}.mp4", Path(video_path))
    text, sha = _get_file(repo, "queue.json")
    queue = json.loads(text or "[]")
    queue = [q for q in queue if q["id"] != item_id]
    queue.append({"id": item_id, "asset": asset, "at": float(at), "caption": caption})
    _put_file(repo, "queue.json", json.dumps(queue, ensure_ascii=False, indent=1),
              f"queue {item_id}")
    _put_file(repo, ".github/workflows/post.yml", _workflow([q["at"] for q in queue]),
              "times")


def sync(cfg):
    """{item id: {"ok", "url" | "error"}} for what the cloud has posted."""
    text, _ = _get_file(_repo(cfg), "done.json")
    return json.loads(text) if text else {}


def run_now(cfg):
    """Start the workflow right away (for a test)."""
    r = _req("POST", f"/repos/{_repo(cfg)}/actions/workflows/post.yml/dispatches",
             json={"ref": "main"})
    if r.status_code >= 400:
        raise RuntimeError(f"GitHub: {r.status_code} {r.text[:160]}")
