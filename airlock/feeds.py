"""Home tab data: trending models, abliterated models, torrents, releases and news.

Everything is fetched in the background about once an hour and kept in memory, so
page loads never wait on outside sites. Like counts are snapshotted into the catalog
so Airlock can rank by 24-hour and 7-day gains (Hugging Face's API has no such split).
"""

from __future__ import annotations

import datetime as dt
import logging
import threading
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

import httpx

from . import __version__, db
from .config import Config

log = logging.getLogger("airlock.feeds")

HF_API = "https://huggingface.co/api/models"
PIRATEFACE = "https://pirateface.co"
DRFORBIN_INDEX = "https://drforbin.ai/api/v1/index.json"
NEWS_FEEDS = [("Closed Network", "https://closednetwork.io/rss/")]

# Organizations whose new uploads show up under "Fresh releases".
WATCH_ORGS = [
    "Qwen", "deepseek-ai", "google", "meta-llama", "mistralai", "zai-org", "moonshotai",
    "openai", "nvidia", "microsoft", "ibm-granite",
    "unsloth", "bartowski", "lmstudio-community", "mradermacher", "ggml-org",
    "huihui-ai", "mlabonne",
]

# Hugging Face task tags that mean "a model you chat with".
LLM_TASKS = {
    None, "text-generation", "image-text-to-text", "any-to-any", "text2text-generation",
    "audio-text-to-text", "video-text-to-text",
}

REFRESH_SECONDS = 3600
HF_FIELDS = ["likes", "downloads", "trendingScore", "createdAt", "lastModified", "pipeline_tag", "tags"]


def _client(token: str | None = None) -> httpx.Client:
    headers = {"User-Agent": f"airlock/{__version__}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return httpx.Client(headers=headers, timeout=20, follow_redirects=True)


def hf_list(client: httpx.Client, **params) -> list[dict]:
    q = list(params.items()) + [("expand[]", f) for f in HF_FIELDS]
    r = client.get(HF_API, params=q)
    r.raise_for_status()
    out = []
    for m in r.json():
        tags = m.get("tags") or []
        out.append({
            "id": m["id"],
            "likes": m.get("likes", 0),
            "downloads": m.get("downloads", 0),
            "trending": m.get("trendingScore") or 0,
            "created": (m.get("createdAt") or "")[:10],
            "modified": (m.get("lastModified") or "")[:10],
            "task": m.get("pipeline_tag"),
            "gguf": "gguf" in tags,
        })
    return out


def is_uncensored(repo_id: str) -> bool:
    low = repo_id.lower()
    return any(w in low for w in ("abliterat", "uncensor", "heretic", "derestrict"))


def search(cfg: Config, query: str, kind: str = "all", limit: int = 40) -> list[dict]:
    with _client(cfg.token()) as c:
        params = {"search": query, "sort": "downloads", "limit": 100 if kind == "uncensored" else limit}
        if kind == "gguf":
            params["filter"] = "gguf"
        results = hf_list(c, **params)
    if kind == "uncensored":
        results = [m for m in results if is_uncensored(m["id"])][:limit]
    return results


class Feeds:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.data: dict = {}
        self.errors: dict[str, str] = {}
        self.updated: str | None = None
        self.refreshing = False
        self._lock = threading.Lock()
        self._wake = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._loop, name="airlock-feeds", daemon=True).start()

    def refresh_now(self) -> None:
        self._wake.set()

    def snapshot(self) -> dict:
        with self._lock:
            return {"data": self.data, "errors": dict(self.errors), "updated": self.updated,
                    "refreshing": self.refreshing}

    def _loop(self) -> None:
        while True:
            self._refresh()
            self._wake.wait(REFRESH_SECONDS)
            self._wake.clear()

    def _refresh(self) -> None:
        self.refreshing = True
        errors: dict[str, str] = {}
        data: dict = {}

        def attempt(name, fn):
            try:
                data[name] = fn()
            except Exception as e:
                log.warning("Feed %s failed: %s", name, e)
                errors[name] = f"{type(e).__name__}: {e}"
                data[name] = self.data.get(name, [])  # keep the last good copy

        with _client(self.cfg.token()) as c:
            attempt("trending", lambda: [m for m in hf_list(c, sort="trendingScore", limit=60)
                                         if m["task"] in LLM_TASKS][:40])
            attempt("uncensored", lambda: self._uncensored(c))
            attempt("releases", lambda: self._releases(c))
        attempt("torrents", lambda: self._torrents(data.get("trending", []), data.get("uncensored", [])))
        attempt("drforbin", self._drforbin)
        attempt("news", self._news)

        try:
            self._record_and_rank(data)
        except db.CatalogOffline:
            data.setdefault("history_hours", 0)
        except Exception as e:
            log.warning("Snapshot failed: %s", e)
            errors["history"] = str(e)

        with self._lock:
            self.data, self.errors = data, errors
            self.updated = db.now()
        self.refreshing = False

    def _uncensored(self, c: httpx.Client) -> list[dict]:
        seen: dict[str, dict] = {}
        for term in ("abliterated", "uncensored", "heretic"):
            for m in hf_list(c, search=term, sort="trendingScore", limit=40):
                if m["task"] in LLM_TASKS:
                    seen.setdefault(m["id"], m)
        return sorted(seen.values(), key=lambda m: m["trending"], reverse=True)[:25]

    def _releases(self, c: httpx.Client) -> list[dict]:
        def one(org):
            try:
                return [m | {"org": org} for m in hf_list(c, author=org, sort="createdAt", limit=4)
                        if m["task"] in LLM_TASKS]
            except httpx.HTTPError:
                return []
        with ThreadPoolExecutor(4) as pool:
            rows = [m for batch in pool.map(one, WATCH_ORGS) for m in batch]
        # Quantizers upload dozens of repos a day; cap each org so lab releases stay visible.
        out, per_org = [], {}
        for m in sorted(rows, key=lambda m: m["created"], reverse=True):
            if per_org.get(m["org"], 0) < 2:
                per_org[m["org"]] = per_org.get(m["org"], 0) + 1
                out.append(m)
        return out[:30]

    def _torrents(self, trending: list[dict], uncensored: list[dict]) -> dict:
        """Seeder counts from Pirate Face for popular models, most-seeded first."""
        with _client() as c:
            home = c.get(f"{PIRATEFACE}/api/home").json()
            candidates: list[str] = []
            for m in (home.get("creator") or {}).get("models", []):
                candidates.append(m["repoId"])
            for s in home.get("spotlights", []):
                candidates.append(s["repoId"])
            for m in home.get("makers", []):
                candidates.append(m["id"])
            candidates += [m["id"] for m in trending[:25]] + [m["id"] for m in uncensored[:10]]
            candidates = list(dict.fromkeys(candidates))  # dedupe, keep order

            def lookup(repo):
                try:
                    r = c.get(f"{PIRATEFACE}/api/torrents", params={"repo": repo})
                    if r.status_code != 200:
                        return None
                    d = r.json()
                    if not d.get("infohash"):
                        return None
                    return {"id": repo, "seeders": d.get("seeders") or 0, "leechers": d.get("leechers") or 0,
                            "magnet": d.get("magnet"), "rescued": d.get("hf") is False}
                except (httpx.HTTPError, ValueError):
                    return None

            with ThreadPoolExecutor(4) as pool:
                found = [x for x in pool.map(lookup, candidates) if x]
        found.sort(key=lambda x: x["seeders"], reverse=True)
        needs = [{"id": n["repoId"], "count": n.get("count", 0)} for n in home.get("needsSeeders", [])]
        return {"top": found[:20], "needs": needs[:10]}

    def _drforbin(self) -> list[dict]:
        with _client() as c:
            d = c.get(DRFORBIN_INDEX).json()
        out = []
        for t in d.get("torrents", [])[:12]:
            out.append({
                "title": t.get("title"), "variant": t.get("variant"), "size": t.get("size_bytes") or 0,
                "license": t.get("license"), "params": t.get("params"), "url": t.get("url"),
                "hf_url": t.get("hf_url"), "magnet": t.get("magnet"),
                "date": (t.get("approved_at") or "")[:10],
            })
        return out

    def _news(self) -> list[dict]:
        items = []
        with _client() as c:
            for source, url in NEWS_FEEDS:
                root = ET.fromstring(c.get(url).content)
                for it in root.iter("item"):
                    pub = it.findtext("pubDate") or ""
                    try:
                        date = dt.datetime.strptime(pub[:16], "%a, %d %b %Y").date().isoformat()
                    except ValueError:
                        date = pub[:16]
                    items.append({"source": source, "title": it.findtext("title"),
                                  "url": it.findtext("link"), "date": date})
        return sorted(items, key=lambda x: x["date"], reverse=True)[:10]

    def _record_and_rank(self, data: dict) -> None:
        models = {m["id"]: m for key in ("trending", "uncensored", "releases") for m in data.get(key, [])}
        now = dt.datetime.now(dt.timezone.utc)
        iso = lambda t: t.isoformat(timespec="seconds")
        with db.session(self.cfg) as c:
            c.execute("DELETE FROM hf_snapshots WHERE at < ?", (iso(now - dt.timedelta(days=30)),))
            last = c.execute("SELECT MAX(at) FROM hf_snapshots").fetchone()[0]
            if not last or last < iso(now - dt.timedelta(minutes=50)):
                c.executemany("INSERT INTO hf_snapshots (repo_id, at, likes, downloads) VALUES (?,?,?,?)",
                              [(m["id"], iso(now), m["likes"], m["downloads"]) for m in models.values()])
            first = c.execute("SELECT MIN(at) FROM hf_snapshots").fetchone()[0]
            hours = (now - dt.datetime.fromisoformat(first)).total_seconds() / 3600 if first else 0

            def gain(repo, likes, age):
                row = c.execute("SELECT likes FROM hf_snapshots WHERE repo_id=? AND at <= ? "
                                "ORDER BY at DESC LIMIT 1", (repo, iso(now - age))).fetchone()
                return likes - row["likes"] if row else None

            for m in models.values():
                m["gain_day"] = gain(m["id"], m["likes"], dt.timedelta(hours=22))
                m["gain_week"] = gain(m["id"], m["likes"], dt.timedelta(days=6, hours=20))

        def ranked(field):
            rows = [m for m in models.values() if m.get(field) is not None]
            return sorted(rows, key=lambda m: m[field], reverse=True)[:15] if rows else []

        data["history_hours"] = round(hours, 1)
        data["top_day"] = ranked("gain_day")
        data["top_week"] = ranked("gain_week")
