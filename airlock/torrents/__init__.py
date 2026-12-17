"""Torrent module: package archived variants as hybrid v1+v2 torrents.

Self-contained: its own table, builder thread and pages. Disable it in Settings
and the Torrents tab and Library checkboxes disappear.
"""

DEFAULT_TRACKERS = [
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.demonii.com:1337/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://tracker.pirateface.co:6969/announce",
    "http://tracker.pirateface.co:6969/announce",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS torrents (
    id          INTEGER PRIMARY KEY,
    variant_id  INTEGER REFERENCES variants(id) ON DELETE SET NULL,
    name        TEXT NOT NULL,
    drive       TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'queued',   -- queued | building | ready | failed
    size_bytes  INTEGER,
    file_count  INTEGER,
    piece_size  INTEGER,
    infohash_v1 TEXT,
    infohash_v2 TEXT,
    magnet      TEXT,
    error       TEXT,
    created_at  TEXT NOT NULL,
    finished_at TEXT
);
"""
