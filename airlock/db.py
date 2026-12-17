"""Catalog database. Lives on the primary drive, mirrored to the others."""

from __future__ import annotations

import datetime as dt
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from . import drives
from .config import Config

SCHEMA = """
CREATE TABLE IF NOT EXISTS models (
    id           INTEGER PRIMARY KEY,
    source       TEXT NOT NULL DEFAULT 'hf',
    repo_id      TEXT NOT NULL,
    revision     TEXT NOT NULL,
    license      TEXT,
    gated        TEXT,
    pipeline_tag TEXT,
    base_model   TEXT,
    tags         TEXT,
    notes        TEXT NOT NULL DEFAULT '',
    added_at     TEXT NOT NULL,
    UNIQUE (source, repo_id, revision)
);
CREATE TABLE IF NOT EXISTS variants (
    id          INTEGER PRIMARY KEY,
    model_id    INTEGER NOT NULL REFERENCES models(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,              -- original | gguf | mmproj
    label       TEXT NOT NULL,
    size_bytes  INTEGER NOT NULL,
    status      TEXT NOT NULL DEFAULT 'available',
                -- available | wanted | queued | downloading | paused | failed | archived
    drive       TEXT,
    error       TEXT,
    queued_at   TEXT,
    archived_at TEXT,
    verified_at TEXT,
    verify_ok   INTEGER,
    UNIQUE (model_id, label)
);
CREATE TABLE IF NOT EXISTS files (
    id              INTEGER PRIMARY KEY,
    variant_id      INTEGER NOT NULL REFERENCES variants(id) ON DELETE CASCADE,
    path            TEXT NOT NULL,
    size            INTEGER NOT NULL,
    expected_sha256 TEXT,                   -- from Hugging Face (LFS files)
    sha256          TEXT,                   -- what we measured on disk
    shared          INTEGER NOT NULL DEFAULT 0,  -- README/config, copied with every variant
    UNIQUE (variant_id, path)
);
CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY,
    at      TEXT NOT NULL,
    level   TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_variants_status ON variants(status);
CREATE TABLE IF NOT EXISTS hf_snapshots (   -- like counts over time, for day/week rankings
    repo_id   TEXT NOT NULL,
    at        TEXT NOT NULL,
    likes     INTEGER NOT NULL,
    downloads INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_snapshots ON hf_snapshots(repo_id, at);
"""


class CatalogOffline(Exception):
    """The drive holding the catalog is not connected."""


dirty = threading.Event()  # set on writes; the mirror thread copies the catalog
_init_done: set[str] = set()


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def catalog_path(cfg: Config) -> Path:
    d = cfg.primary_drive()
    if not drives.is_online(d):
        raise CatalogOffline(d.name)
    drives.ensure_root(d)
    return d.root / "catalog.db"


def connect(cfg: Config) -> sqlite3.Connection:
    path = catalog_path(cfg)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    if str(path) not in _init_done:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        from .torrents import SCHEMA as TORRENT_SCHEMA  # module table, always present
        conn.executescript(TORRENT_SCHEMA)
        _init_done.add(str(path))
    return conn


@contextmanager
def session(cfg: Config):
    conn = connect(cfg)
    try:
        yield conn
        if conn.in_transaction:
            conn.commit()
        if conn.total_changes:
            dirty.set()
    finally:
        conn.close()


def log(conn: sqlite3.Connection, level: str, message: str) -> None:
    conn.execute("INSERT INTO events (at, level, message) VALUES (?,?,?)", (now(), level, message))


def mirror(cfg: Config) -> list[str]:
    """Copy the live catalog to every other connected drive. Returns drive names written."""
    src_path = catalog_path(cfg)
    written = []
    for d in cfg.drives:
        if d.name == cfg.primary or not drives.is_online(d):
            continue
        drives.ensure_root(d)
        tmp = d.root / "catalog.db.tmp"
        src = sqlite3.connect(src_path, timeout=15)
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        os.replace(tmp, d.root / "catalog.db")
        written.append(d.name)
    return written
