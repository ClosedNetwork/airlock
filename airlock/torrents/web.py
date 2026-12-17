"""Torrent module pages, registered onto the main app when the module is enabled."""

from __future__ import annotations

from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse

from .. import db
from ..config import Config
from . import SCHEMA, maker
from .builder import TorrentBuilder


def register(app: FastAPI, cfg: Config, render, redirect) -> TorrentBuilder:
    builder = TorrentBuilder(cfg)

    def ensure(c):
        c.executescript(SCHEMA)

    @app.middleware("http")
    async def torrents_switch(request: Request, call_next):
        path = request.url.path
        if not cfg.torrents_enabled and (path.startswith("/torrents") or path == "/partials/torrents"):
            return redirect("/settings", "The torrent module is turned off. Turn it on below.", "warn")
        return await call_next(request)

    @app.get("/torrents", response_class=HTMLResponse)
    def torrents_page(request: Request):
        return render(request, "torrents.html")

    @app.get("/partials/torrents", response_class=HTMLResponse)
    def torrent_rows(request: Request):
        with db.session(cfg) as c:
            ensure(c)
            rows = [dict(r) for r in c.execute(
                "SELECT t.*, v.label, m.repo_id FROM torrents t "
                "LEFT JOIN variants v ON v.id=t.variant_id LEFT JOIN models m ON m.id=v.model_id "
                "ORDER BY t.id DESC")]
        return render(request, "partials/torrent_rows.html", rows=rows, b=dict(builder.state))

    @app.post("/torrents/create")
    def create(variant_ids: list[int] = Form(default=[])):
        if not variant_ids:
            return redirect("/library", "Check at least one item to make a torrent.", "warn")
        made, skipped = 0, []
        with db.session(cfg) as c:
            ensure(c)
            for vid in variant_ids:
                v = c.execute("SELECT v.*, m.repo_id FROM variants v JOIN models m ON m.id=v.model_id "
                              "WHERE v.id=?", (vid,)).fetchone()
                if v is None or v["status"] != "archived":
                    continue
                if v["verify_ok"] == 0:
                    skipped.append(f"{v['repo_id']} {v['label']} (failed verification)")
                    continue
                if c.execute("SELECT 1 FROM torrents WHERE variant_id=? AND status!='failed'", (vid,)).fetchone():
                    skipped.append(f"{v['repo_id']} {v['label']} (already has a torrent)")
                    continue
                c.execute("DELETE FROM torrents WHERE variant_id=? AND status='failed'", (vid,))
                c.execute("INSERT INTO torrents (variant_id, name, drive, created_at) VALUES (?,?,?,?)",
                          (vid, maker.package_name(v["repo_id"], v["label"]), v["drive"], db.now()))
                made += 1
        builder.wake()
        msg = f"Queued {made} torrent(s)."
        if skipped:
            msg += " Skipped: " + ", ".join(skipped)
        return redirect("/torrents", msg, "warn" if skipped else "ok")

    @app.get("/torrents/{tid}/file")
    def download_file(tid: int):
        with db.session(cfg) as c:
            t = c.execute("SELECT * FROM torrents WHERE id=? AND status='ready'", (tid,)).fetchone()
        if t is None:
            return redirect("/torrents", "That torrent isn't ready.", "error")
        path = maker.seed_root(cfg.drive(t["drive"])) / f"{t['name']}.torrent"
        return FileResponse(path, media_type="application/x-bittorrent", filename=f"{t['name']}.torrent")

    @app.post("/torrents/{tid}/delete")
    def delete(tid: int):
        with db.session(cfg) as c:
            t = c.execute("SELECT * FROM torrents WHERE id=?", (tid,)).fetchone()
            if t is None:
                return redirect("/torrents")
            if t["status"] == "building":
                builder.cancel(tid)
                return redirect("/torrents", "Cancelling…", "ok")
            maker.remove_package(cfg.drive(t["drive"]), t["name"])
            c.execute("DELETE FROM torrents WHERE id=?", (tid,))
        return redirect("/torrents", f"Removed torrent {t['name']}. The archived model files are untouched.", "ok")

    return builder
