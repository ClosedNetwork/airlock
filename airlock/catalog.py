"""Catalog operations shared by the web app and the command line."""

from __future__ import annotations

import json
import os
import sqlite3

from . import db, drives, hf
from .config import Config
from .util import model_dir


def add_hf_model(cfg: Config, conn: sqlite3.Connection, text: str) -> tuple[int, bool]:
    """Add a Hugging Face repo to the catalog. Returns (model_id, created)."""
    repo_id = hf.parse_repo(text)
    data = hf.fetch(repo_id, cfg.token())

    row = conn.execute(
        "SELECT id FROM models WHERE source='hf' AND repo_id=? AND revision=?",
        (data["repo_id"], data["revision"]),
    ).fetchone()
    if row:
        return row["id"], False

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
    return model_id, True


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
