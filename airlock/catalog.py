"""Catalog operations shared by the web app and the command line."""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, field

from . import db, drives, hf
from .config import Config
from .util import model_dir


@dataclass
class AddResult:
    model_id: int
    created: bool
    repo_id: str
    state: str          # archived | downloading | queued | listed | new
    note: str           # one line for the person: why it was or wasn't added
    same_files: list[str] = field(default_factory=list)  # other repos holding identical weights


STATE_TEXT = {
    "archived": "already archived",
    "downloading": "already downloading",
    "queued": "already in the download queue",
    "listed": "already on your want list",
}


def repo_states(conn: sqlite3.Connection) -> dict[str, str]:
    """Every catalogued repo (lower-cased) and its furthest state, for the Want buttons."""
    out: dict[str, str] = {}
    rank = {"listed": 0, "queued": 1, "downloading": 2, "archived": 3}
    for r in conn.execute(
        "SELECT m.repo_id, v.status FROM models m LEFT JOIN variants v ON v.model_id = m.id"
    ):
        st = r["status"]
        state = ("archived" if st == "archived" else
                 "downloading" if st in ("downloading", "paused") else
                 "queued" if st == "queued" else "listed")
        key = r["repo_id"].lower()
        if rank[state] >= rank.get(out.get(key, "listed"), 0):
            out[key] = state
    return out


def find_repo(conn: sqlite3.Connection, repo_id: str) -> sqlite3.Row | None:
    """The catalogued model for this repo, whatever its revision or letter case."""
    return conn.execute(
        "SELECT * FROM models WHERE source='hf' AND repo_id = ? COLLATE NOCASE "
        "ORDER BY added_at DESC LIMIT 1", (repo_id,)).fetchone()


def same_files_elsewhere(conn: sqlite3.Connection, model_id: int) -> list[str]:
    """Other repos whose weight files are byte-identical (same SHA-256) to this model's."""
    rows = conn.execute(
        "SELECT DISTINCT m2.repo_id || CASE WHEN v2.status='archived' THEN ' (archived)' ELSE '' END AS r "
        "FROM files f JOIN variants v ON v.id = f.variant_id "
        "JOIN files f2 ON f2.expected_sha256 = f.expected_sha256 AND f2.shared = 0 "
        "JOIN variants v2 ON v2.id = f2.variant_id JOIN models m2 ON m2.id = v2.model_id "
        "WHERE v.model_id = ? AND f.shared = 0 AND f.expected_sha256 IS NOT NULL "
        "AND m2.id != ? ORDER BY r", (model_id, model_id)).fetchall()
    # A repo listed once archived and once not: keep only the archived mention.
    names = [r["r"] for r in rows]
    return [n for n in names if not (n + " (archived)") in names]


def add_hf_model(cfg: Config, conn: sqlite3.Connection, text: str) -> AddResult:
    """Add a Hugging Face repo to the catalog, refusing duplicates."""
    repo_id = hf.parse_repo(text)

    existing = find_repo(conn, repo_id)
    if existing:
        state = repo_states(conn).get(existing["repo_id"].lower(), "listed")
        return AddResult(existing["id"], False, existing["repo_id"], state,
                         f"{existing['repo_id']} is {STATE_TEXT[state]}.")

    data = hf.fetch(repo_id, cfg.token())
    existing = find_repo(conn, data["repo_id"])  # HF may correct the letter case
    if existing:
        state = repo_states(conn).get(existing["repo_id"].lower(), "listed")
        return AddResult(existing["id"], False, existing["repo_id"], state,
                         f"{existing['repo_id']} is {STATE_TEXT[state]}.")

    cur = conn.execute(
        "INSERT INTO models (source, repo_id, revision, license, gated, pipeline_tag, base_model, tags, added_at) "
        "VALUES ('hf',?,?,?,?,?,?,?,?)",
        (data["repo_id"], data["revision"], data["license"],
         str(data["gated"]) if data["gated"] else None,
         data["pipeline_tag"], data["base_model"], data["tags"], db.now()),
    )
    model_id = cur.lastrowid
    meta_size = sum(f.size for f in data["meta"])
    for g in data["groups"]:
        vcur = conn.execute(
            "INSERT INTO variants (model_id, kind, label, size_bytes) VALUES (?,?,?,?)",
            (model_id, g.kind, g.label, g.size + meta_size),
        )
        rows = [(vcur.lastrowid, f.path, f.size, f.sha256, 0) for f in g.files]
        rows += [(vcur.lastrowid, f.path, f.size, f.sha256, 1) for f in data["meta"]]
        conn.executemany(
            "INSERT INTO files (variant_id, path, size, expected_sha256, shared) VALUES (?,?,?,?,?)", rows)
    db.log(conn, "info", f"Added {data['repo_id']} ({len(data['groups'])} variants)")
    same = same_files_elsewhere(conn, model_id)
    note = f"Added {data['repo_id']}."
    if same:
        note += " Some of its files are identical to " + ", ".join(same) + "."
    return AddResult(model_id, True, data["repo_id"], "new", note, same)


def load_models(conn: sqlite3.Connection, where: str = "1=1", params: tuple = ()) -> list[dict]:
    models = [dict(r) for r in conn.execute(
        f"SELECT * FROM models WHERE {where} ORDER BY added_at DESC, id DESC", params)]
    for m in models:
        m["variants"] = [dict(v) for v in conn.execute(
            "SELECT * FROM variants WHERE model_id=? ORDER BY "
            "CASE kind WHEN 'original' THEN 0 WHEN 'gguf' THEN 1 ELSE 2 END, size_bytes DESC",
            (m["id"],))]
        m["removable"] = not any(v["status"] in ("archived", "downloading") for v in m["variants"])
        m["archived_count"] = sum(v["status"] == "archived" for v in m["variants"])
        m["same_files"] = same_files_elsewhere(conn, m["id"])
    return models


def queue_wanted(cfg: Config, conn: sqlite3.Connection) -> tuple[int, list[str]]:
    """Move every checked variant into the download queue. Returns (queued, could_not_fit)."""
    wanted = conn.execute(
        "SELECT v.id, v.model_id, v.size_bytes, v.label, m.repo_id FROM variants v "
        "JOIN models m ON m.id = v.model_id WHERE v.status='wanted' ORDER BY v.model_id, v.size_bytes"
    ).fetchall()
    queued, no_room = 0, []
    for v in wanted:
        prefer = conn.execute(
            "SELECT drive FROM variants WHERE model_id=? AND drive IS NOT NULL "
            "AND status NOT IN ('available','wanted') LIMIT 1", (v["model_id"],)).fetchone()
        d = drives.pick_drive(cfg, conn, v["size_bytes"], prefer["drive"] if prefer else None)
        if d is None:
            no_room.append(f"{v['repo_id']} {v['label']}")
            continue
        conn.execute(
            "UPDATE variants SET status='queued', drive=?, queued_at=?, error=NULL WHERE id=?",
            (d.name, db.now(), v["id"]))
        queued += 1
    return queued, no_room


def write_manifest(cfg: Config, conn: sqlite3.Connection, model_id: int, drive_name: str) -> None:
    """Write airlock-manifest.json next to the files, so each folder describes itself."""
    m = conn.execute("SELECT * FROM models WHERE id=?", (model_id,)).fetchone()
    drive = cfg.drive(drive_name)
    variants = conn.execute(
        "SELECT * FROM variants WHERE model_id=? AND drive=? AND status='archived'",
        (model_id, drive_name)).fetchall()
    out = {
        "airlock_manifest": 1,
        "source": "huggingface",
        "repo_id": m["repo_id"],
        "revision": m["revision"],
        "url": f"https://huggingface.co/{m['repo_id']}/tree/{m['revision']}",
        "license": m["license"],
        "gated": m["gated"],
        "base_model": m["base_model"],
        "written_at": db.now(),
        "variants": [],
    }
    for v in variants:
        files = conn.execute(
            "SELECT path, size, sha256 FROM files WHERE variant_id=? ORDER BY path", (v["id"],)).fetchall()
        out["variants"].append({
            "label": v["label"], "kind": v["kind"], "size_bytes": v["size_bytes"],
            "archived_at": v["archived_at"], "verified_at": v["verified_at"],
            "files": [dict(f) for f in files],
        })
    target = model_dir(drive, m["repo_id"], m["revision"])
    target.mkdir(parents=True, exist_ok=True)
    tmp = target / "airlock-manifest.json.tmp"
    tmp.write_text(json.dumps(out, indent=2) + "\n")
    os.replace(tmp, target / "airlock-manifest.json")
