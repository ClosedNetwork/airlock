"""Settings, stored in ~/.config/airlock/config.toml (never on the drives or in git)."""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "airlock"
CONFIG_FILE = CONFIG_DIR / "config.toml"


@dataclass(frozen=True)
class Drive:
    name: str
    mount: Path

    @property
    def root(self) -> Path:
        """Folder on the drive that holds everything Airlock writes."""
        return self.mount / "airlock"


def _default_trackers() -> list[str]:
    from .torrents import DEFAULT_TRACKERS
    return DEFAULT_TRACKERS


def _default_drives() -> list[Drive]:
    return [
        Drive("ARCHIVE-8TB", Path("/mnt/archive-8tb")),
        Drive("ARCHIVE-4TB", Path("/mnt/archive-4tb")),
    ]


@dataclass
class Config:
    drives: list[Drive] = field(default_factory=_default_drives)
    primary: str = "ARCHIVE-8TB"  # drive that holds the live catalog
    hf_token: str | None = None
    host: str = "127.0.0.1"
    port: int = 8420
    reserve_gb: int = 50  # always leave this much free on each drive
    torrents_enabled: bool = True
    trackers: list[str] = field(default_factory=lambda: list(_default_trackers()))

    def drive(self, name: str) -> Drive:
        for d in self.drives:
            if d.name == name:
                return d
        raise KeyError(f"Unknown drive: {name}")

    def primary_drive(self) -> Drive:
        return self.drive(self.primary)

    def token(self) -> str | None:
        if self.hf_token:
            return self.hf_token
        if os.environ.get("HF_TOKEN"):
            return os.environ["HF_TOKEN"]
        p = Path.home() / ".cache" / "huggingface" / "token"
        if p.exists():
            return p.read_text().strip() or None
        return None

    def token_source(self) -> str | None:
        if self.hf_token:
            return "Airlock settings"
        if os.environ.get("HF_TOKEN"):
            return "HF_TOKEN environment variable"
        if (Path.home() / ".cache" / "huggingface" / "token").exists():
            return "huggingface-cli login"
        return None


def load() -> Config:
    cfg = Config()
    if CONFIG_FILE.exists():
        data = tomllib.loads(CONFIG_FILE.read_text())
        if data.get("drives"):
            cfg.drives = [Drive(d["name"], Path(d["mount"])) for d in data["drives"]]
        for key in ("primary", "hf_token", "host", "port", "reserve_gb", "torrents_enabled", "trackers"):
            if key in data:
                setattr(cfg, key, data[key])
    return cfg


def save(cfg: Config) -> None:
    q = json.dumps  # a JSON string is a valid TOML basic string
    lines = [
        f"primary = {q(cfg.primary)}",
        f"host = {q(cfg.host)}",
        f"port = {int(cfg.port)}",
        f"reserve_gb = {int(cfg.reserve_gb)}",
        f"torrents_enabled = {'true' if cfg.torrents_enabled else 'false'}",
        f"trackers = {q(list(cfg.trackers))}",
    ]
    if cfg.hf_token:
        lines.append(f"hf_token = {q(cfg.hf_token)}")
    for d in cfg.drives:
        lines += ["", "[[drives]]", f"name = {q(d.name)}", f"mount = {q(str(d.mount))}"]

    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_FILE.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, CONFIG_FILE)
