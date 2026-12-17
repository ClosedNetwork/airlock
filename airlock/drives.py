"""Drive detection, free space and placement."""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import sqlite3
import threading
import time

from .config import Config, Drive

_TTL = 10.0
_cache: dict[str, tuple[float, bool]] = {}
_lock = threading.Lock()


def _really_mounted(path: str) -> bool:
    # An automount point shows up as "autofs" until the drive is actually mounted.
    with open("/proc/self/mounts") as f:
        for line in f:
            parts = line.split()
            if len(parts) > 2 and parts[1] == path and parts[2] != "autofs":
                return True
    return False


def is_online(drive: Drive, fresh: bool = False) -> bool:
    key = str(drive.mount)
    with _lock:
        hit = _cache.get(key)
        if hit and not fresh and time.monotonic() - hit[0] < _TTL:
            return hit[1]

    # Touching the folder triggers the automount. With the bay off this can
    # block for the fstab device timeout, so probe in a thread with a limit.
    result = {"ok": False}

    def probe() -> None:
        try:
            os.listdir(drive.mount)
            result["ok"] = True
        except OSError:
            pass

    t = threading.Thread(target=probe, daemon=True)
    t.start()
    t.join(12)
    online = result["ok"] and _really_mounted(key)
    with _lock:
        _cache[key] = (time.monotonic(), online)
    return online


def ensure_root(drive: Drive) -> None:
    drive.root.mkdir(exist_ok=True)
    marker = drive.root / "drive.json"
    if not marker.exists():
        marker.write_text(json.dumps({
            "name": drive.name,
            "created": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "note": "Airlock: Closed Network LLM Archive",
        }, indent=2) + "\n")


def pending_bytes(conn: sqlite3.Connection) -> dict[str, int]:
    """Bytes already promised to each drive by queued or running downloads."""
    rows = conn.execute(
        "SELECT drive, SUM(size_bytes) FROM variants "
        "WHERE status IN ('queued','downloading','paused') AND drive IS NOT NULL GROUP BY drive"
    ).fetchall()
    return {r[0]: r[1] or 0 for r in rows}


def status(cfg: Config, conn: sqlite3.Connection | None = None) -> list[dict]:
    pending = pending_bytes(conn) if conn is not None else {}
    out = []
    for d in cfg.drives:
        info = {"name": d.name, "mount": str(d.mount), "online": is_online(d),
                "primary": d.name == cfg.primary, "pending": pending.get(d.name, 0)}
        if info["online"]:
            u = shutil.disk_usage(d.mount)
            reserve = cfg.reserve_gb * 10**9
            info.update(total=u.total, used=u.used, free=u.free,
                        pct=round(100 * u.used / u.total, 1) if u.total else 0,
                        available=max(0, u.free - reserve - info["pending"]))
        out.append(info)
    return out


def pick_drive(cfg: Config, conn: sqlite3.Connection, size: int, prefer: str | None = None) -> Drive | None:
    """Prefer the drive the model already lives on, else the one with the most room."""
    candidates = [s for s in status(cfg, conn) if s["online"] and s["available"] >= size]
    if not candidates:
        return None
    for s in candidates:
        if s["name"] == prefer:
            return cfg.drive(s["name"])
    best = max(candidates, key=lambda s: s["available"])
    return cfg.drive(best["name"])


class DriveGate:
    """One heavy job per drive at a time, so the disk streams at full speed.

    Downloads take the drive one file at a time. A torrent build waiting for a
    drive gets it as soon as the current file finishes, then hands it back.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        self._waiting: dict[str, int] = {}

    def _lock(self, name: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(name, threading.Lock())

    def priority_waiting(self, name: str) -> bool:
        with self._guard:
            return self._waiting.get(name, 0) > 0

    def busy(self, name: str) -> bool:
        return self._lock(name).locked()

    def hold(self, name: str, priority: bool = False, on_wait=None):
        gate = self

        class _Hold:
            def __enter__(self_inner):
                lock = gate._lock(name)
                if priority:
                    with gate._guard:
                        gate._waiting[name] = gate._waiting.get(name, 0) + 1
                    try:
                        if on_wait and lock.locked():
                            on_wait()
                        lock.acquire()
                    finally:
                        with gate._guard:
                            gate._waiting[name] -= 1
                else:
                    # Step aside while a priority job is queued for this drive.
                    while gate.priority_waiting(name) or not lock.acquire(timeout=0.5):
                        if on_wait:
                            on_wait()
                        time.sleep(0.5)
                return self_inner

            def __exit__(self_inner, *exc):
                gate._lock(name).release()
                return False

        return _Hold()


gate = DriveGate()


# ---- live throughput, from the kernel's counters ----

_io_prev: dict[str, tuple[float, int, int]] = {}
_net_prev: tuple[float, int, int] | None = None


def _device_for(mount: str) -> str | None:
    with open("/proc/self/mounts") as f:
        for line in f:
            parts = line.split()
            if len(parts) > 2 and parts[1] == mount and parts[2] != "autofs" and parts[0].startswith("/dev/"):
                return os.path.basename(os.path.realpath(parts[0]))
    return None


def io_rates(cfg: Config) -> dict[str, dict]:
    """Bytes/second read and written per drive since the last call."""
    stats = {}
    with open("/proc/diskstats") as f:
        for line in f:
            p = line.split()
            stats[p[2]] = (int(p[5]) * 512, int(p[9]) * 512)  # sectors read, written
    now = time.monotonic()
    out = {}
    for d in cfg.drives:
        dev = _device_for(str(d.mount))
        if not dev or dev not in stats:
            continue
        rd, wr = stats[dev]
        prev = _io_prev.get(d.name)
        _io_prev[d.name] = (now, rd, wr)
        if prev and now > prev[0]:
            dt = now - prev[0]
            out[d.name] = {"read": max(0, (rd - prev[1]) / dt), "write": max(0, (wr - prev[2]) / dt), "device": dev}
        else:
            out[d.name] = {"read": 0.0, "write": 0.0, "device": dev}
    return out


def net_rates() -> dict:
    """Bytes/second received and sent across all network interfaces except loopback."""
    global _net_prev
    rx = tx = 0
    with open("/proc/net/dev") as f:
        for line in f.readlines()[2:]:
            name, data = line.split(":", 1)
            if name.strip() == "lo":
                continue
            fields = data.split()
            rx += int(fields[0])
            tx += int(fields[8])
    now = time.monotonic()
    prev, _net_prev = _net_prev, (now, rx, tx)
    if prev and now > prev[0]:
        dt = now - prev[0]
        return {"down": max(0, (rx - prev[1]) / dt), "up": max(0, (tx - prev[2]) / dt)}
    return {"down": 0.0, "up": 0.0}
