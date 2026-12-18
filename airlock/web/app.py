"""Airlock web app. Runs only on this computer (127.0.0.1)."""

from __future__ import annotations

import contextlib
import html
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import __version__, catalog, config as config_mod, db, drives, feeds as feeds_mod, hf
from ..config import Config
from ..util import human_size
from ..torrents import web as torrents_web
from ..worker import Worker

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.filters["size"] = human_size
templates.env.globals["version"] = __version__

ACTIVE = ("queued", "downloading", "paused", "failed")


def create_app(cfg: Config | None = None, background: bool = True) -> FastAPI:
    """background=False starts no downloader, feeds or torrent builder (for test copies)."""
    cfg = cfg or config_mod.load()
    templates.env.globals["cfg"] = cfg
    worker = Worker(cfg)
    feeds = feeds_mod.Feeds(cfg)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        if background:
            worker.start()
            feeds.start()
            builder.start()
        yield
        if background:
            worker.stop()

    app = FastAPI(title="Airlock", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    def render(request: Request, name: str, status_code: int = 200, **ctx):
        ctx.setdefault("flash", request.query_params.get("msg"))
        ctx.setdefault("flash_kind", request.query_params.get("kind", "info"))
        return templates.TemplateResponse(request, name, ctx, status_code=status_code)

    def redirect(url: str, msg: str | None = None, kind: str = "info") -> RedirectResponse:
        if msg:
            url += ("&" if "?" in url else "?") + urlencode({"msg": msg, "kind": kind})
        return RedirectResponse(url, status_code=303)

    def back(request: Request, default: str) -> str:
        ref = request.headers.get("referer", "")
        path = ref.split("://", 1)[-1].split("/", 1)
        return "/" + path[1].split("?")[0] if len(path) == 2 else default

    @app.exception_handler(db.CatalogOffline)
    async def catalog_offline(request: Request, exc: db.CatalogOffline):
        if request.headers.get("HX-Request"):
            return HTMLResponse('<span class="pill warn">Archive offline</span>')
        return render(request, "offline.html", status_code=503,
                      drive_status=drives.status(cfg), primary=cfg.primary)

    # ---------------- pages ----------------

    @app.get("/")
    def root():
        return RedirectResponse("/home", status_code=303)

    def listed_repos() -> dict[str, str]:
        try:
            with db.session(cfg) as c:
                return catalog.repo_states(c)
        except db.CatalogOffline:
            return {}

    @app.get("/home", response_class=HTMLResponse)
    def home(request: Request):
        return render(request, "home.html")

    @app.get("/partials/home-feeds", response_class=HTMLResponse)
    def home_feeds(request: Request):
        return render(request, "partials/home_feeds.html", f=feeds.snapshot(), listed=listed_repos())

    @app.post("/home/refresh", response_class=HTMLResponse)
    def home_refresh(request: Request):
        feeds.refresh_now()
        return HTMLResponse('<span class="pill live">Refreshing…</span>')

    @app.get("/partials/search", response_class=HTMLResponse)
    def search(request: Request, q: str = "", kind: str = "all"):
        q = q.strip()
        if not q:
            return HTMLResponse("")
        try:
            results = feeds_mod.search(cfg, q, kind)
            error = None
        except Exception as e:
            results, error = [], f"Search failed: {e}"
        return render(request, "partials/search_results.html", results=results, error=error,
                      listed=listed_repos(), q=q)

    @app.post("/home/want", response_class=HTMLResponse)
    def home_want(repo: str = Form(...)):
        try:
            with db.session(cfg) as c:
                r = catalog.add_hf_model(cfg, c, repo)
        except db.CatalogOffline:
            return HTMLResponse('<span class="pill warn">Archive offline</span>')
        except Exception as e:
            return HTMLResponse(f'<span class="pill bad" title="{html.escape(str(e))}">Failed</span>')
        if r.created:
            title = f' title="{html.escape(r.note)}"' if r.same_files else ""
            extra = " · same files as another repo" if r.same_files else ""
            return HTMLResponse(f'<a class="pill ok" href="/wanted"{title}>Added to want list ✓{extra}</a>')
        pill = templates.get_template("partials/macros.html").module.state_pill(r.state, True)
        return HTMLResponse(str(pill))

    @app.get("/wanted", response_class=HTMLResponse)
    def wanted(request: Request):
        with db.session(cfg) as c:
            models = catalog.load_models(c)
        return render(request, "wanted.html", models=models)

    @app.post("/models/add")
    def add_model(repo: str = Form(...)):
        added, dupes, errors, seen = [], [], [], set()
        for line in [l.strip() for l in repo.replace(",", "\n").splitlines() if l.strip()]:
            try:
                key = hf.parse_repo(line).lower()
            except ValueError as e:
                errors.append(str(e))
                continue
            if key in seen:
                continue  # the same repo pasted twice
            seen.add(key)
            try:
                with db.session(cfg) as c:
                    r = catalog.add_hf_model(cfg, c, line)
                (added if r.created else dupes).append(r)
            except db.CatalogOffline:
                raise
            except Exception as e:
                errors.append(f"{line}: {e}")
        parts = []
        if added:
            parts.append(f"Added {', '.join(r.repo_id for r in added)}.")
            parts += [r.note.split(". ", 1)[1] for r in added if r.same_files]
        if dupes:
            parts.append("Not added, to avoid duplicates: " + " ".join(r.note for r in dupes))
        if errors:
            parts.append("Problems: " + " | ".join(errors))
        kind = "error" if errors else "warn" if dupes else "ok"
        resp = redirect("/wanted", " ".join(parts) or "Nothing to add.", kind)
        if dupes and not added:  # jump to the model that's already there
            resp.headers["location"] += f"#model-{dupes[0].model_id}"
        return resp

    @app.post("/models/{mid}/delete")
    def delete_model(mid: int):
        with db.session(cfg) as c:
            m = catalog.load_models(c, "id=?", (mid,))
            if not m:
                return redirect("/wanted", "Model not found.", "error")
            if not m[0]["removable"]:
                return redirect("/wanted", "That model has archived files, so it can't be removed here.", "error")
            c.execute("DELETE FROM models WHERE id=?", (mid,))
            db.log(c, "info", f"Removed {m[0]['repo_id']} from the list")
        return redirect("/wanted", f"Removed {m[0]['repo_id']}.", "ok")

    @app.post("/variants/{vid}/toggle", response_class=HTMLResponse)
    def toggle(request: Request, vid: int):
        with db.session(cfg) as c:
            c.execute("UPDATE variants SET status = CASE status WHEN 'available' THEN 'wanted' "
                      "WHEN 'wanted' THEN 'available' ELSE status END WHERE id=?", (vid,))
            mid = c.execute("SELECT model_id FROM variants WHERE id=?", (vid,)).fetchone()["model_id"]
            m = catalog.load_models(c, "id=?", (mid,))[0]
        resp = render(request, "partials/model_card.html", m=m)
        resp.headers["HX-Trigger"] = "selection-changed"
        return resp

    @app.get("/partials/selection", response_class=HTMLResponse)
    def selection(request: Request):
        with db.session(cfg) as c:
            rows = c.execute("SELECT size_bytes FROM variants WHERE status='wanted'").fetchall()
            ds = drives.status(cfg, c)
        room = sum(d.get("available", 0) for d in ds if d["online"])
        return render(request, "partials/selection.html", count=len(rows),
                      total=sum(r["size_bytes"] for r in rows), room=room)

    @app.post("/archive")
    def archive():
        with db.session(cfg) as c:
            queued, no_room = catalog.queue_wanted(cfg, c)
        worker.wake()
        if not queued and not no_room:
            return redirect("/wanted", "Nothing is checked.", "warn")
        msg = f"Queued {queued} item(s)."
        if no_room:
            msg += " Not enough space for: " + ", ".join(no_room)
        return redirect("/queue", msg, "warn" if no_room else "ok")

    @app.get("/queue", response_class=HTMLResponse)
    def queue(request: Request):
        return render(request, "queue.html")

    @app.get("/partials/queue", response_class=HTMLResponse)
    def queue_rows(request: Request):
        with db.session(cfg) as c:
            rows = [dict(r) for r in c.execute(
                "SELECT v.*, m.repo_id FROM variants v JOIN models m ON m.id=v.model_id "
                "WHERE v.status IN ('queued','downloading','paused','failed') "
                "ORDER BY CASE v.status WHEN 'downloading' THEN 0 WHEN 'queued' THEN 1 "
                "WHEN 'paused' THEN 2 ELSE 3 END, v.queued_at, v.id")]
        return render(request, "partials/queue_rows.html", rows=rows, w=worker.snapshot())

    @app.post("/variants/{vid}/{action}")
    def variant_action(request: Request, vid: int, action: str):
        if action == "pause":
            worker.pause(vid)
        elif action in ("resume", "retry"):
            with db.session(cfg) as c:
                c.execute("UPDATE variants SET status='queued', error=NULL "
                          "WHERE id=? AND status IN ('paused','failed')", (vid,))
            worker.wake()
        elif action == "cancel":
            worker.cancel(vid)
        elif action == "verify":
            worker.request_verify([vid])
            return redirect(back(request, "/library"), "Verification queued.", "ok")
        return redirect(back(request, "/queue"))

    @app.get("/library", response_class=HTMLResponse)
    def library(request: Request, q: str = ""):
        sql = ("SELECT v.*, m.repo_id, m.license, m.revision, "
               "(SELECT t.status FROM torrents t WHERE t.variant_id=v.id ORDER BY t.id DESC LIMIT 1) AS torrent "
               "FROM variants v JOIN models m ON m.id=v.model_id WHERE v.status='archived'")
        params: tuple = ()
        if q:
            sql += " AND (m.repo_id LIKE ? OR v.label LIKE ? OR m.tags LIKE ?)"
            like = f"%{q}%"
            params = (like, like, like)
        sql += " ORDER BY m.repo_id, v.kind, v.size_bytes DESC"
        with db.session(cfg) as c:
            rows = [dict(r) for r in c.execute(sql, params)]
        return render(request, "library.html", rows=rows, q=q,
                      total=sum(r["size_bytes"] for r in rows))

    @app.get("/models/{mid}", response_class=HTMLResponse)
    def model_detail(request: Request, mid: int):
        with db.session(cfg) as c:
            models = catalog.load_models(c, "id=?", (mid,))
            if not models:
                return redirect("/wanted", "Model not found.", "error")
            m = models[0]
            for v in m["variants"]:
                v["files"] = [dict(f) for f in c.execute(
                    "SELECT * FROM files WHERE variant_id=? ORDER BY shared, path", (v["id"],))]
        return render(request, "model.html", m=m)

    @app.get("/drives", response_class=HTMLResponse)
    def drives_page(request: Request):
        with db.session(cfg) as c:
            ds = drives.status(cfg, c)
            counts = {r["drive"]: dict(r) for r in c.execute(
                "SELECT drive, COUNT(*) AS n, SUM(size_bytes) AS bytes, "
                "SUM(CASE WHEN verify_ok=0 THEN 1 ELSE 0 END) AS bad, MIN(verified_at) AS oldest "
                "FROM variants WHERE status='archived' GROUP BY drive")}
            events = [dict(r) for r in c.execute("SELECT * FROM events ORDER BY id DESC LIMIT 25")]
        return render(request, "drives.html", drive_status=ds, counts=counts, events=events)

    @app.post("/verify-all")
    def verify_all():
        with db.session(cfg) as c:
            ids = [r["id"] for r in c.execute(
                "SELECT id FROM variants WHERE status='archived' ORDER BY verified_at")]
        worker.request_verify(ids)
        return redirect("/drives", f"Verification queued for {len(ids)} item(s).", "ok")

    @app.get("/settings", response_class=HTMLResponse)
    def settings(request: Request):
        return render(request, "settings.html", cfg=cfg, token_source=cfg.token_source(),
                      config_file=str(config_mod.CONFIG_FILE))

    @app.post("/settings/token")
    def save_token(token: str = Form(""), clear: str = Form("")):
        if clear:
            cfg.hf_token = None
            msg = "Token removed from Airlock settings."
        else:
            token = token.strip()
            if not token.startswith("hf_"):
                return redirect("/settings", "That doesn't look like a Hugging Face token (they start with hf_).", "error")
            cfg.hf_token = token
            msg = "Token saved."
        config_mod.save(cfg)
        return redirect("/settings", msg, "ok")

    @app.post("/settings/torrents")
    def save_torrent_settings(enabled: str = Form(""), trackers: str = Form("")):
        cfg.torrents_enabled = bool(enabled)
        urls = [t.strip() for t in trackers.splitlines() if t.strip()]
        bad = [u for u in urls if not u.startswith(("udp://", "http://", "https://", "wss://"))]
        if bad:
            return redirect("/settings", "Not a tracker address: " + ", ".join(bad), "error")
        cfg.trackers = urls
        config_mod.save(cfg)
        return redirect("/settings", "Torrent settings saved.", "ok")

    builder = torrents_web.register(app, cfg, render, redirect)

    @app.get("/activity", response_class=HTMLResponse)
    def activity(request: Request):
        return render(request, "activity.html")

    @app.get("/partials/activity", response_class=HTMLResponse)
    def activity_live(request: Request):
        w, b, f = worker.snapshot(), dict(builder.state), feeds.snapshot()
        io = drives.io_rates(cfg)
        net = drives.net_rates()
        try:
            with db.session(cfg) as c:
                ds = drives.status(cfg, c)
                upnext = [dict(r) for r in c.execute(
                    "SELECT v.label, v.size_bytes, v.drive, v.status, m.repo_id FROM variants v "
                    "JOIN models m ON m.id=v.model_id WHERE v.status IN ('queued','paused') "
                    "ORDER BY v.status='paused', v.queued_at, v.id LIMIT 5")]
                totals = c.execute(
                    "SELECT COUNT(*) n, COALESCE(SUM(size_bytes),0) b FROM variants "
                    "WHERE status IN ('queued','downloading','paused')").fetchone()
                tq = c.execute("SELECT COUNT(*) FROM torrents WHERE status='queued'").fetchone()[0]
                events = [dict(r) for r in c.execute("SELECT * FROM events ORDER BY id DESC LIMIT 30")]
            offline = False
        except db.CatalogOffline:
            ds, upnext, totals, tq, events, offline = drives.status(cfg), [], {"n": 0, "b": 0}, 0, [], True
        # Who is using each drive right now.
        users: dict[str, list[str]] = {}
        if w.get("mode") in ("downloading", "verifying") and w.get("drive"):
            users.setdefault(w["drive"], []).append("download" if w["mode"] == "downloading" else "verification")
        if b.get("drive") and b.get("phase") in ("linking", "hashing"):
            users.setdefault(b["drive"], []).append("torrent build")
        return render(request, "partials/activity_live.html", w=w, b=b, f=f, io=io, net=net,
                      drive_status=ds, users=users, upnext=upnext, totals=totals, torrent_queue=tq,
                      events=events, offline=offline)

    @app.get("/partials/worker", response_class=HTMLResponse)
    def worker_pill(request: Request):
        return render(request, "partials/worker.html", w=worker.snapshot())

    return app
