"""Background thread that builds queued torrents one at a time."""

from __future__ import annotations

import logging
import threading

from .. import db, drives
from ..config import Config
from . import SCHEMA, maker

log = logging.getLogger("airlock.torrents")


class Cancelled(Exception):
    pass


class TorrentBuilder:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.state: dict = {}
        self._cancel: set[int] = set()
        self._wake = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._loop, name="airlock-torrents", daemon=True).start()

    def wake(self) -> None:
        self._wake.set()

    def cancel(self, tid: int) -> None:
        self._cancel.add(tid)

    def _sleep(self, s: float) -> None:
        self._wake.wait(s)
        self._wake.clear()

    def _loop(self) -> None:
        reset = False
        while True:
            if not self.cfg.torrents_enabled:
                self._sleep(10)
                continue
            try:
                with db.session(self.cfg) as c:
                    c.executescript(SCHEMA)
                    if not reset:
                        c.execute("UPDATE torrents SET status='queued' WHERE status='building'")
                        reset = True
                    row = c.execute("SELECT id FROM torrents WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
                if row is None:
                    self.state = {}
                    self._sleep(5)
                    continue
                self._build(row["id"])
            except db.CatalogOffline:
                self._sleep(30)
            except Exception:
                log.exception("Torrent builder error")
                self._sleep(10)

    def _build(self, tid: int) -> None:
        with db.session(self.cfg) as c:
            t = c.execute("SELECT * FROM torrents WHERE id=?", (tid,)).fetchone()
            v = c.execute("SELECT * FROM variants WHERE id=?", (t["variant_id"],)).fetchone()
            if v is None or v["status"] != "archived":
                c.execute("UPDATE torrents SET status='failed', error=? WHERE id=?",
                          ("The variant is no longer archived.", tid))
                return
            m = dict(c.execute("SELECT * FROM models WHERE id=?", (v["model_id"],)).fetchone())
            files = [dict(f) for f in c.execute(
                "SELECT path, size, sha256 FROM files WHERE variant_id=? ORDER BY path", (v["id"],))]
            c.execute("UPDATE torrents SET status='building', error=NULL WHERE id=?", (tid,))

        drive = self.cfg.drive(t["drive"])
        if not drives.is_online(drive, fresh=True):
            with db.session(self.cfg) as c:
                c.execute("UPDATE torrents SET status='queued' WHERE id=?", (tid,))
            self._sleep(30)
            return

        self._cancel.discard(tid)
        self.state = {"id": tid, "name": t["name"], "done": 0, "total": 0, "phase": "linking",
                      "drive": drive.name, "size": v["size_bytes"]}

        def on_piece(done: int, total: int) -> None:
            if tid in self._cancel:
                raise Cancelled
            self.state.update(done=done, total=total, phase="hashing")

        def on_wait() -> None:
            self.state.update(phase="waiting")

        try:
            # Waits for the current download file on this drive to finish, then has the drive to itself.
            with drives.gate.hold(drive.name, priority=True, on_wait=on_wait):
                self.state.update(phase="linking")
                pkg = maker.build_package(drive, m, dict(v), files)
                comment = (f"{m['repo_id']} ({v['label']}) at revision {m['revision']}. "
                           f"Source: https://huggingface.co/{m['repo_id']}. Packaged by Airlock.")
                info = maker.make_torrent(pkg, self.cfg.trackers, comment, on_piece)
            with db.session(self.cfg) as c:
                c.execute(
                    "UPDATE torrents SET status='ready', size_bytes=?, file_count=?, piece_size=?, "
                    "infohash_v1=?, infohash_v2=?, magnet=?, finished_at=? WHERE id=?",
                    (info["size_bytes"], info["file_count"], info["piece_size"], info["infohash_v1"],
                     info["infohash_v2"], info["magnet"], db.now(), tid))
                db.log(c, "info", f"Torrent ready: {t['name']} ({info['infohash_v1']})")
        except Cancelled:
            maker.remove_package(drive, t["name"])
            with db.session(self.cfg) as c:
                c.execute("DELETE FROM torrents WHERE id=?", (tid,))
        except Exception as e:
            log.exception("Torrent build failed")
            with db.session(self.cfg) as c:
                c.execute("UPDATE torrents SET status='failed', error=? WHERE id=?",
                          (f"{type(e).__name__}: {e}", tid))
                db.log(c, "error", f"Torrent failed: {t['name']}: {e}")
        finally:
            self.state = {}
