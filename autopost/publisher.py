"""The publishing loop: posts what is queued in inbox/, spaced out, and tracks momentum."""
import hashlib
import json
import logging
import shutil
import threading
import time
from pathlib import Path

from . import config, momentum, notify, pipeline, store, studio, timing, video
from .platforms import instagram

log = logging.getLogger("autopost")
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}


class Publisher:
    def __init__(self, cfg):
        self.cfg = cfg
        self.inbox, self.done, self.failed = (config.ROOT / d
                                              for d in ("inbox", "done", "failed"))
        for d in (self.inbox, self.done, self.failed):
            d.mkdir(exist_ok=True)
        self.paused = False
        self.pause_reason = ""
        self.failures = 0
        self.cancel_flag = threading.Event()
        self.release = False      # publish the next one now, ignoring the gap
        self.first = None         # file name to publish ahead of the others
        self.current = None       # file name being published right now
        self.last_post = 0.0
        self.last_check = 0.0
        self.last_renew = 0.0
        self._sizes = {}
        self._logged = None
        self._db = None
        self.lock = threading.Lock()
        self.retries = []         # failed posts to send again, one platform each
        self.hold = False         # an update is waiting: start no new post
        self.scores = {}          # clip name -> virality score (filled by the predictor)

    def retry(self, post_id):
        """Send a failed post again to its platform, at the next pass (no waiting gap:
        the user asked for it)."""
        if post_id not in self.retries:
            self.retries.append(post_id)

    def _retry(self, post_id):
        self.current = f"retry-{post_id}"
        self.cancel_flag.clear()
        try:
            result = pipeline.retry(self._db, post_id, self.cfg, stop=self.cancel_flag.is_set)
            log.info("Retry of post %d: %s", post_id, result)
            row = self._db.execute("SELECT p.platform, v.title FROM posts p JOIN videos v ON "
                                   "v.id=p.video_id WHERE p.id=?", (post_id,)).fetchone()
            if row:
                self._tell(row["title"], {row["platform"]: result})
            vid = self._db.execute("SELECT video_id FROM posts WHERE id=?", (post_id,)).fetchone()
            if str(result).startswith("FAILED") and vid:
                self._plan_retries(vid["video_id"])
            else:
                self._db.execute("DELETE FROM retries WHERE post_id=?", (post_id,))
                self._db.commit()
        except Exception as e:
            log.error("Retry of post %d: %s", post_id, e)
            store.update_post(self._db, post_id, error=str(e))
        finally:
            if post_id in self.retries:
                self.retries.remove(post_id)
            self.current = None

    def queued(self):
        """Videos waiting in inbox/, in publishing order."""
        files = sorted(p for p in self.inbox.iterdir() if p.suffix.lower() in VIDEO_EXT
                       and not p.name.endswith(".alt.mp4"))
        v = self.cfg.get("virality", {})
        if v.get("enabled", True) and v.get("best_first", True):
            # the best chance first; clips not scored yet keep their place after them
            files.sort(key=lambda p: -self.scores.get(p.name, -1))
        if self.first:
            files.sort(key=lambda p: p.name != self.first)
        return files

    def next_post_at(self):
        return self.last_post + self.cfg["min_minutes_between_posts"] * 60

    def publish_now(self, name=None):
        self.first = Path(name).name if name else None
        self.release = True

    def delete(self, name):
        path = self.inbox / Path(name).name  # the name only: never leave inbox/
        if path.name == self.current:
            raise RuntimeError("This clip is being published right now")
        for extra in ("", ".txt", ".alt.mp4", ".jpg"):
            (path.with_suffix(extra) if extra else path).unlink(missing_ok=True)

    def _scored(self, path):
        """With the predictor on, a clip waits (up to 10 minutes) for its score, so the
        best one goes first; one under the minimum score waits for the user."""
        v = self.cfg.get("virality", {})
        if not v.get("enabled", True) or path.name == self.first:
            return True
        score = self.scores.get(path.name)
        if score is None:
            return time.time() - path.stat().st_mtime > 600
        return score >= v.get("min_score", 0)

    def _stable(self, path):
        """True once a file's size stopped changing between two scans (copy finished)."""
        size = path.stat().st_size
        done = size > 0 and self._sizes.get(path) == size
        self._sizes[path] = size
        return done

    RETRY_AFTER = (15 * 60, 45 * 60, 2 * 3600)  # automatic retries of a failed platform

    def _plan_retries(self, video_id):
        """A platform that refused a clip gets it again by itself, a few times, spaced out:
        most failures (a busy server, a slow video processing, a limit) pass."""
        from .platforms import tiktok
        for row in self._db.execute("SELECT id, platform FROM posts WHERE video_id=? AND error "
                                    "IS NOT NULL", (video_id,)).fetchall():
            have = self._db.execute("SELECT attempts FROM retries WHERE post_id=?",
                                    (row["id"],)).fetchone()
            attempts = have["attempts"] if have else 0
            if attempts >= len(self.RETRY_AFTER):
                self._db.execute("DELETE FROM retries WHERE post_id=?", (row["id"],))
                continue
            delay = self.RETRY_AFTER[attempts]
            if row["platform"] == "tiktok":
                delay = max(delay, tiktok.inbox_wait())  # a full TikTok inbox: after it empties
            if row["platform"] == "instagram":
                from .platforms import instagram
                delay = max(delay, instagram.cooling_down() + 120)  # after Meta's limit lifts
            self._db.execute("INSERT OR REPLACE INTO retries VALUES(?,?,?)",
                             (row["id"], attempts, time.time() + delay))
            log.info("Post %d failed; trying it again in %d min", row["id"], delay // 60)
        self._db.commit()

    def _due_retry(self):
        row = self._db.execute("SELECT post_id, attempts FROM retries WHERE next_at<=? "
                               "ORDER BY next_at LIMIT 1", (time.time(),)).fetchone()
        if row is None:
            return None
        self._db.execute("UPDATE retries SET attempts=attempts+1, next_at=? WHERE post_id=?",
                         (time.time() + 10 ** 9, row["post_id"]))  # not again until planned
        self._db.commit()
        return row["post_id"]

    def _tell(self, title, results):
        """Notify the phone about one post: the links, or what failed."""
        names = {"youtube": "يوتيوب", "instagram": "انستغرام", "tiktok": "تيك توك"}
        ok = {p: r for p, r in results.items() if not str(r).startswith("FAILED")}
        bad = {p: r for p, r in results.items() if str(r).startswith("FAILED")}
        title = (title or "مقطع").splitlines()[0][:80]
        if ok:
            lines = []
            for p, r in ok.items():
                r = str(r)
                lines.append(names.get(p, p) + ": " + ("في صندوق تيك توك، انشره من التطبيق"
                                                       if r == "tiktok:inbox" else
                                                       "خاص" if r == "tiktok:private" else r))
            link = next((str(r) for r in ok.values() if str(r).startswith("http")), None)
            notify.send(self.cfg, "posted", f"نُشر: {title}", "\n".join(lines), link)
        if bad:
            notify.send(self.cfg, "failed", f"فشل النشر: {title}", "\n".join(
                f"{names.get(p, p)}: {str(r).replace('FAILED: ', '')[:160]}"
                for p, r in bad.items()))

    # ---- the phone (cloud): clips waiting here are also sent to the user's GitHub, where
    # the phone app can post them with this computer off.

    MIRROR_MAX = 8  # clips kept in the cloud ahead of time

    def _mirror(self):
        try:
            return json.loads((config.DATA / "cloud_mirror.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_mirror(self, state):
        config.atomic_write(config.DATA / "cloud_mirror.json",
                            json.dumps(state, ensure_ascii=False, indent=1))

    def _cloud_mirror(self):
        """Send one waiting clip per pass to the cloud (for the phone), and take back
        those that left the queue here (deleted). One upload per pass."""
        from . import caption, cloud
        if not cloud.enabled(self.cfg) or not self.cfg.get("cloud", {}).get("mirror", True):
            return
        platforms = cloud.cloud_platforms(self.cfg["platforms"])
        if not platforms:
            return
        state, queued = self._mirror(), self.queued()
        names = {p.name for p in queued}
        for name in [n for n in state if n not in names and n != self.current]:
            if state[name].get("id"):
                cloud.remove(self.cfg, state[name]["id"])  # deleted here: not on the phone
            state.pop(name)
            self._save_mirror(state)
        for path in queued[:self.MIRROR_MAX]:
            old = state.get(path.name)
            if old and (old.get("id") or time.time() - old.get("sent", 0) < 3600):
                continue  # sent already (a failed send is tried again after an hour)
            if path.name == self.current or \
                    time.time() - path.stat().st_mtime < 120:
                continue
            note_file = path.with_suffix(".txt")
            note = note_file.read_text(encoding="utf-8").strip() if note_file.exists() else ""
            self.current = path.name
            try:
                ready = pipeline.prepare(path, self.cfg)
                text, _ = caption.generate(ready, self.cfg, note, name=path.name)
                file = pipeline._instagram_file(ready, self.cfg)
                yt = pipeline._youtube_text(file, text["youtube"])
                meta = video.probe(file)
                yt = {**yt, "privacy": self.cfg.get("youtube_privacy", "public"),
                      "vertical": meta["height"] > meta["width"]}
                thumb = config.DATA / "edited" / f"{path.stem}-phone.jpg"
                try:
                    video._run(["ffmpeg", "-y", "-v", "error", "-ss", "0.6", "-i", str(file),
                                "-frames:v", "1", "-vf", "scale=360:-2", "-q:v", "5",
                                str(thumb)], timeout=60)
                except Exception:
                    thumb = None
                item = "q" + hashlib.sha1(path.name.encode()).hexdigest()[:10]
                cloud.enqueue(self.cfg, item, file, text["instagram"]["caption"], None,
                              platforms, yt, yt.get("title") or path.stem, thumb, "queue")
                state[path.name] = {"id": item, "sent": time.time()}
                self._save_mirror(state)
                log.info("Sent to the phone app: %s", path.name)
            except Exception as e:
                log.warning("Could not send %s to the phone app: %s", path.name, e)
                state[path.name] = {"id": "", "error": str(e)[:200], "sent": time.time()}
                self._save_mirror(state)
            finally:
                self.current = None
            return

    def _claim(self, path):
        """Before this computer posts a clip that is also on the phone: take it out of the
        cloud. False when the phone has posted it, or asked for it, already."""
        from . import cloud
        entry = self._mirror().get(path.name)
        if not entry or not entry.get("id") or not cloud.enabled(self.cfg):
            return True
        try:
            done = cloud.sync(self.cfg)
            if entry["id"] in done:
                self._cloud_sync()
                return False
            item = next((q for q in cloud.queue(self.cfg) if q["id"] == entry["id"]), None)
            if item and item.get("at"):
                return False  # the phone asked for it: the cloud is posting it
            cloud.remove(self.cfg, entry["id"])
        except Exception as e:
            log.info("cloud: %s (posting from here)", e)
        state = self._mirror()
        state.pop(path.name, None)
        self._save_mirror(state)
        return True

    def _phone_posted(self, name, entry, got):
        """A clip of the queue here was posted from the phone: record it, file it under
        done/, and send it to TikTok from here (the cloud does not post to TikTok)."""
        path = self.inbox / name
        kept = None
        if path.exists():
            kept = Path(shutil.move(path, self.done / f"{int(time.time())}-{name}"))
            for extra in (".txt", ".alt.mp4"):
                if path.with_suffix(extra).exists():
                    shutil.move(path.with_suffix(extra), kept.with_suffix(extra))
            path.with_suffix(".jpg").unlink(missing_ok=True)
        title = name
        vid = store.add_video(self._db, str(kept or path), title)
        results = {}
        for platform, r in (got.get("results") or {}).items():
            if platform in ("instagram", "youtube"):
                store.add_post(self._db, vid, platform, r.get("id"), r.get("url"),
                               r.get("error"))
                results[platform] = r.get("url") or f"FAILED: {r.get('error', '')}"
        self._db.execute("UPDATE posts SET published_at=? WHERE video_id=?",
                         (got.get("at") or time.time(), vid))
        self._db.commit()
        if kept and "tiktok" in self.cfg["platforms"] and config.connected("tiktok"):
            try:
                _, more, _ = pipeline.publish(kept, self.cfg, platforms=["tiktok"], db=self._db)
                results.update(more)
            except Exception as e:
                log.warning("TikTok after the phone post: %s", e)
        self._tell(title, results)
        self.last_post = time.time()

    def _publish(self, path):
        if not self._claim(path):
            return
        # An optional "<name>.txt" beside the video is the creator's note.
        note_file = path.with_suffix(".txt")
        note = note_file.read_text(encoding="utf-8").strip() if note_file.exists() else ""
        self.current = path.name
        # Move first: the database must point at where the file will live.
        kept = Path(shutil.move(path, self.done / f"{int(time.time())}-{path.name}"))
        alt = path.with_suffix(".alt.mp4")
        if alt.exists():  # the other-orientation copy for YouTube stays beside it
            shutil.move(alt, kept.with_suffix(".alt.mp4"))
        target = self.done
        try:
            self.cancel_flag.clear()
            video_id, results, text = pipeline.publish(kept, self.cfg, note=note, db=self._db,
                                                       stop=self.cancel_flag.is_set)
            self._tell(text.get("youtube", {}).get("title") or path.stem, results)
            if any(not str(r).startswith("FAILED") for r in results.values()):
                self._plan_retries(video_id)  # the others went up: retry just the failed ones
            if all(str(r).startswith("FAILED") for r in results.values()):
                target = self.failed
        except pipeline.PublishCancelled:
            # Back to the queue as it was, and no new post right after it.
            shutil.move(kept, path)
            if kept.with_suffix(".alt.mp4").exists():
                shutil.move(kept.with_suffix(".alt.mp4"), alt)
            self.paused = True
            self.last_post = time.time()
            self._sizes.pop(path, None)
            self.current = None
            log.info("Publishing of %s cancelled; it is back in the queue (paused)", path.name)
            return
        except Exception as e:
            log.error("%s: %s", path.name, e)
            notify.send(self.cfg, "failed", "فشل النشر", f"{path.name}: {str(e)[:200]}")
            target = self.failed
        self.last_post = time.time()  # the gap applies after a failure too
        if target is self.failed:
            # Every platform refused it, which is almost always an account problem, not
            # the clip. Put it back in the queue rather than burn through every clip,
            # and pause after a few in a row until the accounts are fixed.
            shutil.move(kept, path)
            if kept.with_suffix(".alt.mp4").exists():
                shutil.move(kept.with_suffix(".alt.mp4"), alt)
            self.failures += 1
            if self.failures >= 3:
                self.paused = True
                self.pause_reason = "failing"
                log.error("Publishing paused: the last %d clips failed on every platform. "
                          "Check the accounts (Settings -> check), then resume.", self.failures)
                notify.send(self.cfg, "paused", "توقف النشر",
                            "آخر 3 مقاطع فشلت على كل المنصات، فأوقفت الأداة النشر. افحص "
                            "الحسابات من الإعدادات ← فحص الإعداد، ثم اضغط «تشغيل النشر».")
            target = self.inbox
        else:
            self.failures = 0
        if note_file.exists() and target is not self.inbox:
            shutil.move(note_file, target / note_file.name)
        cover = path.with_suffix(".jpg")
        if cover.exists() and target is not self.inbox:
            cover.unlink(missing_ok=True)  # the cover is inside the video; the preview goes
        self._sizes.pop(path, None)
        self.current = None

    def _publish_scheduled(self, row):
        path = Path(row["path"])
        self.current = path.name
        self._db.execute("UPDATE schedule SET status='publishing' WHERE id=?", (row["id"],))
        self._db.commit()
        status, result = "done", {}
        try:
            if not path.exists():
                raise RuntimeError("the video file is gone")
            ahead = json.loads(row["result"]) if row["result"] else {}
            ahead = {k: v for k, v in ahead.items()
                     if str(v).startswith(("http", "cloud:"))}  # done ahead, or by the cloud
            platforms = [p for p in json.loads(row["platforms"] or "[]")
                         if config.connected(p) and p not in ahead]
            self.cancel_flag.clear()
            if not platforms:  # everything was scheduled on the platforms themselves
                video_id, result, text = None, {}, {}
            else:
                video_id, result, text = pipeline.publish(
                    path, self.cfg, note=row["note"] or "", platforms=platforms, db=self._db,
                    own_caption=row["caption"], stop=self.cancel_flag.is_set)
            result = {**ahead, **result}
            self._tell(row["title"] or text.get("youtube", {}).get("title") or path.stem,
                       result)
            if video_id and any(not str(r).startswith("FAILED") for r in result.values()):
                self._plan_retries(video_id)
            if result and all(str(r).startswith("FAILED") for r in result.values()):
                status = "failed"
        except pipeline.PublishCancelled:
            status, result = "cancelled", {}
        except Exception as e:
            log.error("Scheduled post %s: %s", path.name, e)
            status, result = "failed", {"error": str(e)[:300]}
        self._db.execute("UPDATE schedule SET status=?, result=? WHERE id=?",
                         (status, json.dumps(result, ensure_ascii=False), row["id"]))
        self._db.commit()
        self.current = None

    def _cloud_ahead(self):
        """With free cloud posting on, a scheduled Instagram Reel is sent to the user's
        GitHub repository ahead of time and posted from there at its time, even with this
        computer off. One video per pass."""
        from . import caption, cloud
        if not cloud.enabled(self.cfg) or not config.connected("instagram"):
            return
        rows = self._db.execute(
            "SELECT * FROM schedule WHERE status='pending' AND at>? ORDER BY at LIMIT 20",
            (time.time() + 25 * 60,)).fetchall()
        for row in rows:
            done = json.loads(row["result"]) if row["result"] else {}
            if "instagram" not in json.loads(row["platforms"] or "[]") or "instagram" in done \
                    or "instagram_cloud_error" in done or not Path(row["path"]).exists():
                continue
            self.current = Path(row["path"]).name
            try:
                ready = pipeline.prepare(Path(row["path"]), self.cfg)
                if row["caption"] and row["caption"].strip():
                    text = caption.fixed(row["caption"], ready)
                else:
                    text, _ = caption.generate(ready, self.cfg, row["note"] or "",
                                               name=Path(row["path"]).name)
                item = f"s{row['id']}"
                cloud.enqueue(self.cfg, item, pipeline._instagram_file(ready, self.cfg),
                              text["instagram"]["caption"], row["at"])
                done["instagram"] = "cloud:" + item
                log.info("Instagram post sent to the cloud for %s",
                         time.strftime("%Y-%m-%d %H:%M", time.localtime(row["at"])))
            except Exception as e:
                log.warning("Cloud upload failed (posted from here instead): %s", e)
                done["instagram_cloud_error"] = str(e)[:200]
            finally:
                self.current = None
            self._db.execute("UPDATE schedule SET result=? WHERE id=?",
                             (json.dumps(done, ensure_ascii=False), row["id"]))
            self._db.commit()
            return

    def _cloud_sync(self):
        """Bring the cloud's results here: the schedule's (a failed one is posted from
        here), the queue's clips posted from the phone, and the phone's own uploads."""
        from . import cloud
        if not cloud.enabled(self.cfg):
            return
        results = cloud.sync(self.cfg)
        state, seen, recorded = self._mirror(), self._seen_cloud(), []
        if state:  # clips deleted on the phone are deleted here too
            gone = {q["id"] for q in cloud.queue(self.cfg) if q.get("deleted")}
            for name, entry in list(state.items()):
                if entry.get("id") in gone and name != self.current:
                    log.info("Deleted from the phone app: %s", name)
                    self.delete(name)
                    cloud.remove(self.cfg, entry["id"])
                    state.pop(name)
                    self._save_mirror(state)
        for name, entry in list(state.items()):
            got = results.get(entry.get("id"))
            if got and entry["id"] not in seen:
                self._phone_posted(name, entry, got)
                seen.append(entry["id"])
                recorded.append(entry["id"])
                state.pop(name)
                self._save_mirror(state)
        for item, got in results.items():
            if item.startswith("m") and item not in seen:  # uploaded from the phone
                vid = store.add_video(self._db, f"cloud:{item}", got.get("title") or item)
                for platform, r in (got.get("results") or {}).items():
                    store.add_post(self._db, vid, platform, r.get("id"), r.get("url"),
                                   r.get("error"))
                self._db.execute("UPDATE posts SET published_at=? WHERE video_id=?",
                                 (got.get("at") or time.time(), vid))
                self._db.commit()
                seen.append(item)
                recorded.append(item)
        if recorded:
            self._save_seen(seen)
            try:
                cloud.forget_done(self.cfg, recorded)
            except Exception as e:
                log.info("cloud tidy: %s", e)
        rows = [r for r in self._db.execute("SELECT * FROM schedule WHERE result LIKE "
                                            "'%cloud:s%'").fetchall()]
        if not rows:
            return
        finished, waiting = [], None
        for row in rows:
            done = json.loads(row["result"])
            item = str(done.get("instagram", "")).removeprefix("cloud:")
            got = results.get(item)
            if not got:
                if waiting is None:
                    waiting = {q["id"] for q in cloud.queue(self.cfg)}
                if item not in waiting and row["status"] == "pending":
                    # deleted in the phone app: not posted to Instagram at all
                    log.info("Instagram post of schedule %s deleted from the phone", row["id"])
                    done.pop("instagram", None)
                    platforms = [p for p in json.loads(row["platforms"] or "[]")
                                 if p != "instagram"]
                    self._db.execute("UPDATE schedule SET result=?, platforms=?, status=? "
                                     "WHERE id=?", (json.dumps(done, ensure_ascii=False),
                                                    json.dumps(platforms),
                                                    "pending" if platforms else "cancelled",
                                                    row["id"]))
                continue
            finished.append(item)
            if got.get("ok"):
                done["instagram"] = got.get("url") or "published"
                vid = store.add_video(self._db, row["path"], row["title"] or "")
                ig = (got.get("results") or {}).get("instagram") or {}
                store.add_post(self._db, vid, "instagram", ig.get("id") or str(got.get("url", "")),
                               got.get("url"))
                self._db.execute("UPDATE posts SET published_at=? WHERE video_id=?",
                                 (got.get("at") or row["at"], vid))
            else:
                done.pop("instagram", None)
                done["instagram_cloud_error"] = got.get("error", "")[:200]
                if row["status"] in ("done", "failed"):
                    # the rest went out already: post Instagram from here now
                    self._db.execute("UPDATE schedule SET status='pending', platforms=? "
                                     "WHERE id=?", (json.dumps(["instagram"]), row["id"]))
            self._db.execute("UPDATE schedule SET result=? WHERE id=?",
                             (json.dumps(done, ensure_ascii=False), row["id"]))
        self._db.commit()
        try:
            cloud.forget_done(self.cfg, finished)
        except Exception as e:
            log.info("cloud tidy: %s", e)

    def _seen_cloud(self):
        try:
            return json.loads((config.DATA / "cloud_seen.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []

    def _save_seen(self, seen):
        config.atomic_write(config.DATA / "cloud_seen.json", json.dumps(seen[-500:]))

    def _schedule_ahead(self):
        """A scheduled post more than 20 minutes away goes up to YouTube now, set to be
        published by YouTube itself at its time (so it goes out even with the computer
        off). Instagram and TikTok offer no scheduling to apps: those are posted at the
        time. One video per pass."""
        if not config.connected("youtube"):
            return
        rows = self._db.execute(
            "SELECT * FROM schedule WHERE status='pending' AND at>? ORDER BY at LIMIT 20",
            (time.time() + 20 * 60,)).fetchall()
        for row in rows:
            if "youtube" not in json.loads(row["platforms"] or "[]"):
                continue
            done = json.loads(row["result"]) if row["result"] else {}
            if "youtube" in done or "youtube_ahead" in done or not Path(row["path"]).exists():
                continue
            self.current = Path(row["path"]).name
            try:
                video_id, result, text = pipeline.publish(
                    Path(row["path"]), self.cfg, note=row["note"] or "", platforms=["youtube"],
                    db=self._db, own_caption=row["caption"], publish_at=row["at"])
                url = str(result.get("youtube", ""))
                if url.startswith("http"):
                    self._db.execute("UPDATE posts SET published_at=? WHERE video_id=?",
                                     (row["at"], video_id))
                    log.info("Scheduled on YouTube for %s: %s",
                             time.strftime("%Y-%m-%d %H:%M", time.localtime(row["at"])), url)
                else:
                    url = "FAILED_AHEAD"  # not again ahead; it goes out at the time instead
                done["youtube"] = url
                if url == "FAILED_AHEAD":
                    done.pop("youtube")
                    done["youtube_ahead"] = str(result.get("youtube", ""))[:200]
                self._db.execute("UPDATE schedule SET result=? WHERE id=?",
                                 (json.dumps(done, ensure_ascii=False), row["id"]))
                self._db.commit()
            except Exception as e:
                log.warning("Scheduling on YouTube ahead failed: %s", e)
                done["youtube_ahead"] = str(e)[:200]
                self._db.execute("UPDATE schedule SET result=? WHERE id=?",
                                 (json.dumps(done, ensure_ascii=False), row["id"]))
                self._db.commit()
            finally:
                self.current = None
            return  # one upload per pass

    def step(self):
        if self._db is None:  # SQLite connections belong to the thread that made them
            self._db = store.connect()
            # A post cut off by closing the app stays "publishing" for ever: mark it so
            # it can be retried (not re-sent blindly, it may have reached some platforms).
            self._db.execute("UPDATE schedule SET status='failed', result=? WHERE status="
                             "'publishing'", (json.dumps({"error": "interrupted: the app was "
                                                          "closed while publishing"}),))
            self._db.commit()
            row = self._db.execute(
                "SELECT MAX(p.published_at) t FROM posts p JOIN videos v ON v.id = p.video_id"
                " WHERE p.error IS NULL AND v.parent_id IS NULL").fetchone()
            self.last_post = row["t"] or 0.0
        if self.hold:
            return  # the tool is about to restart for an update
        cfg, m = self.cfg, self.cfg["momentum"]
        accounts = any(config.connected(p) for p in cfg["platforms"])

        ready = [p for p in self.queued() if self._stable(p) and self._scored(p)]
        wait = self.next_post_at() - time.time()
        st = cfg.get("smart_timing", {})
        if ready and not self.release and st.get("enabled", True) and not (
                self.paused or not accounts):
            peak, why = timing.peak_now(cfg, self._db)
            since = time.time() - self.last_post
            if peak and wait > 0 and since >= st.get("peak_gap_minutes", 45) * 60:
                log.info("Busy hour (%s): publishing the next clip now instead of waiting "
                         "%.0f more min", "your best hours" if why.startswith("own")
                         else "platform peak", wait / 60)
                self.release = True
            elif not peak and st.get("peaks_only"):
                if self._logged != ("hold", len(ready)):
                    log.info("%d clip(s) held for the next busy hour", len(ready))
                    self._logged = ("hold", len(ready))
                ready = []
        if ready and (self.paused or not accounts):
            ready = []
        elif ready and wait > 0 and not self.release:
            if self._logged != len(ready):
                log.info("%d video(s) queued; next post in %.0f min", len(ready), wait / 60)
                self._logged = len(ready)
            ready = []
        # One per pass: posts are spaced out, not dumped all at once.
        for path in ready[:1]:
            self.release, self.first, self._logged = False, None, None
            self._publish(path)

        if not self.retries and accounts:
            due = self._due_retry()
            if due is not None:
                self.retries.append(due)
        if self.retries:
            self._retry(self.retries[0])

        if accounts and not self.retries:
            self._schedule_ahead()
            if not self.current:
                self._cloud_ahead()
            if not self.current:
                try:
                    self._cloud_mirror()
                except Exception as e:
                    log.info("phone app: %s", e)
        # Every 2 minutes with clips on the phone (it may post one any moment), else 10.
        every = 120 if self._mirror() else 600
        if accounts and time.time() - getattr(self, "_cloud_at", 0) > every:
            self._cloud_at = time.time()
            try:
                from . import cloud
                if cloud.enabled(cfg) and cloud.upgrade(cfg):
                    pass  # new poster/keys after an update of the tool
                self._cloud_sync()
            except Exception as e:
                log.info("cloud sync: %s", e)

        # Scheduled posts go out at their time, whatever the gap between queue posts
        # and even while the queue is paused: the user picked that time.
        if accounts:
            due = self._db.execute(
                "SELECT * FROM schedule WHERE status='pending' AND at<=? ORDER BY at LIMIT 1",
                (time.time(),)).fetchone()
            if due:
                self._publish_scheduled(due)

        if time.time() - self.last_renew > 3600:
            self.last_renew = time.time()
            try:
                instagram.refresh_if_due(log)
            except Exception as e:
                log.warning("Instagram token renewal: %s", type(e).__name__)

        if accounts and time.time() - getattr(self, "_studio_at", 0) > 1800:
            self._studio_at = time.time()
            try:
                studio.tick(cfg, self._db)  # followers, and the weekly plan revision
            except Exception as e:
                log.info("studio: %s", e)

        # The numbers of recent posts are read always (engagement, best hours);
        # momentum acts on them only when it is switched on.
        if accounts and time.time() - self.last_check >= m["check_every_minutes"] * 60:
            self.last_check = time.time()
            try:
                queued = bool(self.queued())
                if momentum.check(cfg, self._db, cut=not queued, boost=m["enabled"]) \
                        and queued:
                    self.release = True
            except Exception as e:
                log.error("momentum check: %s", e)

    def run_forever(self):
        while True:
            try:
                self.step()
            except Exception as e:  # the loop must survive a bad file or a network blip
                log.error("publisher: %s", e)
            time.sleep(min(self.cfg["watch_interval_seconds"], 30))
