from __future__ import annotations

from pathlib import Path

from .config import Drive


def human_size(n: int | float | None) -> str:
    """Decimal units, matching how drives are sold (8 TB = 8e12 bytes)."""
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


def model_dir(drive: Drive, repo_id: str, revision: str) -> Path:
    org, name = repo_id.split("/", 1)
    return drive.root / "hf" / org / name / revision[:12]


def safe_join(base: Path, rel: str) -> Path:
    """Join a repo-relative path under base, refusing anything that escapes it."""
    target = (base / rel).resolve()
    if not target.is_relative_to(base.resolve()):
        raise ValueError(f"Unsafe file path in repository: {rel}")
    return target
