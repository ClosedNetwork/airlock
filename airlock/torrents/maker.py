"""Build a torrent package for one archived variant.

The package is a folder of hardlinks to the archived files, so it costs no extra
disk space and can be seeded directly. Layout on the drive:

    airlock/seed/<name>/...            hardlinks to the variant's files + AIRLOCK.json
    airlock/seed/<name>.torrent        the torrent file
"""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Callable
from pathlib import Path

import libtorrent as lt

from .. import __version__
from ..config import Drive
from ..util import model_dir, safe_join

MiB = 1024 * 1024


def seed_root(drive: Drive) -> Path:
    return drive.root / "seed"


def package_name(repo_id: str, label: str) -> str:
    model = repo_id.split("/", 1)[1]
    tag = {"Original (safetensors)": "safetensors", "Original (other formats)": "other-formats"}.get(label, label)
    name = f"{model}-{tag}"
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.")


def piece_size_for(total: int) -> int:
    """Power of two aiming for ~4000 pieces, between 256 KiB and 16 MiB."""
    size = 256 * 1024
    while size < 16 * MiB and total / size > 4000:
        size *= 2
    return size


def build_package(drive: Drive, model: dict, variant: dict, files: list[dict]) -> Path:
    """Create the hardlink folder. Returns its path."""
    src_dir = model_dir(drive, model["repo_id"], model["revision"])
    pkg = seed_root(drive) / package_name(model["repo_id"], variant["label"])
    if pkg.exists():
        shutil.rmtree(pkg)  # only hardlinks and our manifest live here
    pkg.mkdir(parents=True)
    for f in files:
        src = safe_join(src_dir, f["path"])
        dst = safe_join(pkg, f["path"])
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.link(src, dst)

    manifest = {
        "packaged_by": f"Airlock {__version__} (Closed Network LLM Archive)",
        "source": f"https://huggingface.co/{model['repo_id']}",
        "repo_id": model["repo_id"],
        "revision": model["revision"],
        "variant": variant["label"],
        "license": model["license"],
        "files": [{"path": f["path"], "size": f["size"], "sha256": f["sha256"]} for f in files],
    }
    (pkg / "AIRLOCK.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return pkg


def make_torrent(pkg: Path, trackers: list[str], comment: str,
                 on_piece: Callable[[int, int], None]) -> dict:
    """Hash the package and write <pkg>.torrent. on_piece(done, total) may raise to cancel."""
    entries = lt.list_files(str(pkg))
    total = sum(e.size for e in entries)
    t = lt.create_torrent(entries, piece_size_for(total))  # hybrid v1+v2 by default
    for tier, url in enumerate(trackers):
        t.add_tracker(url, tier)
    t.set_creator(f"Airlock {__version__}")
    t.set_comment(comment)

    n = t.num_pieces()
    lt.set_piece_hashes(t, str(pkg.parent), lambda p: on_piece(p + 1, n))

    data = lt.bencode(t.generate())
    out = pkg.with_name(pkg.name + ".torrent")
    tmp = out.with_suffix(".torrent.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, out)

    ti = lt.torrent_info(data)
    ih = ti.info_hashes()
    return {
        "size_bytes": total,
        "file_count": len(entries),
        "piece_size": t.piece_length(),
        "infohash_v1": str(ih.v1) if ih.has_v1() else None,
        "infohash_v2": str(ih.v2) if ih.has_v2() else None,
        "magnet": lt.make_magnet_uri(ti),
    }


def remove_package(drive: Drive, name: str) -> None:
    root = seed_root(drive)
    pkg = root / name
    if pkg.is_dir() and pkg.parent == root:
        shutil.rmtree(pkg)
    (root / f"{name}.torrent").unlink(missing_ok=True)
