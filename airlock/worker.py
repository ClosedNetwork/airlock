"""Background worker: runs downloads and verification one at a time.

Spinning disks slow down badly with several streams writing at once, so there is
exactly one worker thread. A second thread mirrors the catalog to the other drives.
"""

from __future__ import annotations

import collections
import errno
import logging
import threading
import time

from . import catalog, db, drives
from .config import Config
from .download import AuthError, IntegrityError, Stopped, fetch_hf_file, hash_file
from .util import model_dir, safe_join

log = logging.getLogger("airlock.worker")


class Worker:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._lock = threading.Lock()
        self._state: dict = {"mode": "idle"}
        self._stop_req: dict[int, str] = {}   # variant id -> status to leave it in
        self._verify: collections.deque[int] = collections.deque()
        self._shutdown = threading.Event()
        self._wake = threading.Event()

    # ---- public API (called from web requests) ----

    def start(self) -> None:
        threading.Thread(target=self._loop, name="airlock-worker", daemon=True).start()
        threading.Thread(target=self._mirror_loop, name="airlock-mirror", daemon=True).start()

    def stop(self) -> None:
        self._shutdown.set()
        self._wake.set()
        try:
            if db.dirty.is_set():
                db.mirror(self.cfg)
        except Exception:
            log.exception("Final catalog mirror failed")

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._state)

    def wake(self) -> None:
        self._wake.set()

    def pause(self, vid: int) -> None:
        with db.session(self.cfg) as c:
            c.execute("UPDATE variants SET status='paused' WHERE id=? AND status='queued'", (vid,))
        if self.snapshot().get("variant_id") == vid:
            self._stop_req[vid] = "paused"

    def cancel(self, vid: int) -> None:
        """Take a variant out of the queue and back to unchecked. Partial files stay for resume."""
        with db.session(self.cfg) as c:
            c.execute("UPDATE variants SET status='available', drive=NULL, error=NULL "
                      "WHERE id=? AND status IN ('queued','paused','failed','wanted')", (vid,))
        if self.snapshot().get("variant_id") == vid:
            self._stop_req[vid] = "available"

    def request_verify(self, vids: list[int]) -> None:
        for v in vids:
            if v not in self._verify:
                self._verify.append(v)
        self._wake.set()

    # ---- internals ----

    def _set(self, **state) -> None:
        with self._lock:
            self._state = state

    def _update(self, **kw) -> None:
        with self._lock:
            self._state.update(kw)

    def _sleep(self, seconds: float) -> None:
        self._wake.wait(seconds)
        self._wake.clear()

    def _loop(self) -> None:
        recovered = False
        while not self._shutdown.is_set():
            try:
                if not recovered:
                    with db.session(self.cfg) as c:
                        c.execute("UPDATE variants SET status='queued' WHERE status='downloading'")
                    recovered = True
                if self._verify:
                    self._verify_variant(self._verify.popleft())
                    continue
                with db.session(self.cfg) as c:
                    row = c.execute("SELECT id FROM variants WHERE status='queued' "
                                    "ORDER BY queued_at, id LIMIT 1").fetchone()
                if row is None:
                    self._set(mode="idle")
                    self._sleep(3)
                    continue
                self._download_variant(row["id"])
            except db.CatalogOffline:
                self._set(mode="offline")
                self._sleep(30)
            except Exception as e:
                log.exception("Worker error")
                self._set(mode="error", message=str(e))
                self._sleep(10)

    def _mirror_loop(self) -> None:
        while not self._shutdown.wait(30):
            if not db.dirty.is_set():
                continue
            db.dirty.clear()
            try:
                db.mirror(self.cfg)
            except db.CatalogOffline:
                db.dirty.set()
            except Exception:
                log.exception("Catalog mirror failed")
                db.dirty.set()

    def _progress_tracker(self, total: int, start_done: int = 0):
        stats = {"done": start_done, "t": time.monotonic(), "last_done": start_done, "speed": 0.0}

        def progress(n: int) -> None:
            stats["done"] += n
            t = time.monotonic()
            if t - stats["t"] >= 1.0:
                inst = (stats["done"] - stats["last_done"]) / (t - stats["t"])
                stats["speed"] = inst if not stats["speed"] else 0.7 * stats["speed"] + 0.3 * inst
                stats["t"], stats["last_done"] = t, stats["done"]
                self._update(done=stats["done"], speed=max(0.0, stats["speed"]))

        def already_done(n: int) -> None:
            """Progress that isn't new download (files kept from before a restart)."""
            stats["done"] += n
            stats["last_done"] += n
            self._update(done=stats["done"])

        progress.already_done = already_done
        return progress, stats

    def _download_variant(self, vid: int) -> None:
        with db.session(self.cfg) as c:
            v = c.execute("SELECT * FROM variants WHERE id=?", (vid,)).fetchone()
            m = c.execute("SELECT * FROM models WHERE id=?", (v["model_id"],)).fetchone()
            files = [dict(f) for f in c.execute(
                "SELECT * FROM files WHERE variant_id=? ORDER BY shared DESC, path", (vid,))]

        drive = self.cfg.drive(v["drive"])
        name = f"{m['repo_id']} · {v['label']}"
        if not drives.is_online(drive, fresh=True):
            self._set(mode="waiting", message=f"{drive.name} is offline", variant_id=vid, name=name)
            self._sleep(30)
            return

        with db.session(self.cfg) as c:
            c.execute("UPDATE variants SET status='downloading', error=NULL WHERE id=?", (vid,))

        target = model_dir(drive, m["repo_id"], m["revision"])
        total = sum(f["size"] for f in files)
        progress, stats = self._progress_tracker(total)
        self._stop_req.pop(vid, None)
        self._set(mode="downloading", variant_id=vid, name=name, total=total, done=0,
                  speed=0.0, file="", drive=drive.name, started=time.time())
        should_stop = lambda: vid in self._stop_req or self._shutdown.is_set()

        try:
            for f in files:
                dest = safe_join(target, f["path"])
                self._update(file=f["path"])
                if self._already_have(m["id"], drive.name, f, dest):
                    progress.already_done(f["size"])
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                # Take the drive one file at a time; a waiting torrent build goes in between files.
                with drives.gate.hold(drive.name, on_wait=lambda: self._update(
                        waiting="Paused between files while a torrent is built on this drive")):
                    self._update(waiting=None)
                    sha = fetch_hf_file(m["repo_id"], m["revision"], f["path"], dest, f["size"],
                                        f["expected_sha256"], self.cfg.token(), progress, should_stop,
                                        on_resume=progress.already_done)
                with db.session(self.cfg) as c:
                    c.execute("UPDATE files SET sha256=? WHERE id=?", (sha, f["id"]))
                    # The same shared file may belong to sibling variants on this drive.
                    c.execute(
                        "UPDATE files SET sha256=? WHERE path=? AND sha256 IS NULL AND variant_id IN "
                        "(SELECT id FROM variants WHERE model_id=? AND drive=?)",
                        (sha, f["path"], m["id"], drive.name))

            with db.session(self.cfg) as c:
                ts = db.now()
                c.execute("UPDATE variants SET status='archived', archived_at=?, verified_at=?, "
                          "verify_ok=1, error=NULL WHERE id=?", (ts, ts, vid))
                catalog.write_manifest(self.cfg, c, m["id"], drive.name)
                db.log(c, "info", f"Archived {name} to {drive.name}")
        except Stopped:
            if self._shutdown.is_set():
                return  # left as 'downloading'; reset to 'queued' on next start
            new_status = self._stop_req.pop(vid, "paused")
            with db.session(self.cfg) as c:
                if new_status == "available":
                    c.execute("UPDATE variants SET status='available', drive=NULL WHERE id=?", (vid,))
                else:
                    c.execute("UPDATE variants SET status='paused' WHERE id=?", (vid,))
        except AuthError as e:
            self._fail(vid, name, str(e))
        except IntegrityError as e:
            self._fail(vid, name, f"Integrity check failed: {e}")
        except OSError as e:
            msg = f"{drive.name} is full" if e.errno == errno.ENOSPC else str(e)
            self._fail(vid, name, msg)
        except Exception as e:
            self._fail(vid, name, f"{type(e).__name__}: {e}")
        finally:
            self._set(mode="idle")

    def _already_have(self, model_id: int, drive_name: str, f: dict, dest) -> bool:
        if not dest.exists() or dest.stat().st_size != f["size"]:
            return False
        if f["sha256"]:
            return True
        with db.session(self.cfg) as c:
            other = c.execute(
                "SELECT fl.sha256 FROM files fl JOIN variants v ON v.id = fl.variant_id "
                "WHERE v.model_id=? AND v.drive=? AND fl.path=? AND fl.sha256 IS NOT NULL LIMIT 1",
                (model_id, drive_name, f["path"])).fetchone()
            if other:
                c.execute("UPDATE files SET sha256=? WHERE id=?", (other["sha256"], f["id"]))
                return True
        return False

    def _fail(self, vid: int, name: str, message: str) -> None:
        log.warning("Download failed: %s: %s", name, message)
        try:
            with db.session(self.cfg) as c:
                c.execute("UPDATE variants SET status='failed', error=? WHERE id=?", (message, vid))
                db.log(c, "error", f"{name}: {message}")
        except db.CatalogOffline:
            pass

    def _verify_variant(self, vid: int) -> None:
        with db.session(self.cfg) as c:
            v = c.execute("SELECT * FROM variants WHERE id=?", (vid,)).fetchone()
            if v is None or v["status"] != "archived":
                return
            m = c.execute("SELECT * FROM models WHERE id=?", (v["model_id"],)).fetchone()
            files = [dict(f) for f in c.execute("SELECT * FROM files WHERE variant_id=?", (vid,))]

        drive = self.cfg.drive(v["drive"])
        name = f"{m['repo_id']} · {v['label']}"
        if not drives.is_online(drive, fresh=True):
            return
        target = model_dir(drive, m["repo_id"], m["revision"])
        total = sum(f["size"] for f in files)
        progress, _ = self._progress_tracker(total)
        self._set(mode="verifying", variant_id=vid, name=name, total=total, done=0, speed=0.0, file="",
                  drive=drive.name, started=time.time())

        problems = []
        try:
            for f in files:
                self._update(file=f["path"])
                dest = safe_join(target, f["path"])
                if not dest.exists():
                    problems.append(f"missing {f['path']}")
                    continue
                with drives.gate.hold(drive.name):
                    digest = hash_file(dest, progress, self._shutdown.is_set)
                want = f["sha256"] or f["expected_sha256"]
                if want and digest != want:
                    problems.append(f"checksum mismatch {f['path']}")
        except Stopped:
            return
        finally:
            self._set(mode="idle")

        with db.session(self.cfg) as c:
            ok = not problems
            c.execute("UPDATE variants SET verified_at=?, verify_ok=?, error=? WHERE id=?",
                      (db.now(), int(ok), "; ".join(problems) or None, vid))
            if ok:
                db.log(c, "info", f"Verified {name}")
            else:
                db.log(c, "error", f"Verification FAILED for {name}: {'; '.join(problems)}")
            catalog.write_manifest(self.cfg, c, m["id"], drive.name)
