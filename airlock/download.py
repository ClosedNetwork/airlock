"""Resumable file download that hashes as it writes, so 100 GB files are read once."""

from __future__ import annotations

import hashlib
import os
import time
from collections.abc import Callable
from pathlib import Path

import httpx
from huggingface_hub import hf_hub_url

from . import __version__

CHUNK = 8 * 1024 * 1024


class Stopped(Exception):
    """Paused or cancelled by the user."""


class AuthError(Exception):
    pass


class IntegrityError(Exception):
    pass


def hash_file(path: Path, progress: Callable[[int], None] | None = None,
              should_stop: Callable[[], bool] | None = None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            if should_stop and should_stop():
                raise Stopped
            h.update(chunk)
            if progress:
                progress(len(chunk))
    return h.hexdigest()


def fetch_hf_file(repo_id: str, revision: str, filename: str, dest: Path, size: int,
                  expected_sha: str | None, token: str | None,
                  progress: Callable[[int], None], should_stop: Callable[[], bool],
                  retries: int = 8, on_resume: Callable[[int], None] | None = None) -> str:
    """Download one file to dest. Returns its SHA-256. Resumes from dest.part."""
    url = hf_hub_url(repo_id, filename, revision=revision)
    part = dest.with_name(dest.name + ".part")
    h = hashlib.sha256()
    pos = 0

    if part.exists():
        if size and part.stat().st_size > size:
            part.unlink()
        else:
            with open(part, "rb") as f:
                while chunk := f.read(CHUNK):
                    if should_stop():
                        raise Stopped
                    h.update(chunk)
                    pos += len(chunk)
                    # Bytes already on disk: count toward progress, not toward download speed.
                    (on_resume or progress)(len(chunk))

    headers = {"User-Agent": f"airlock/{__version__}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    attempt = 0
    timeout = httpx.Timeout(60.0, connect=30.0)
    with httpx.Client(follow_redirects=True, timeout=timeout, headers=headers) as client:
        while not (size and pos >= size):
            extra = {"Range": f"bytes={pos}-"} if pos else {}
            try:
                with client.stream("GET", url, headers=extra) as r:
                    if r.status_code in (401, 403):
                        raise AuthError(
                            "Hugging Face refused access. This model is gated: accept its terms "
                            "on huggingface.co and add your token in Settings.")
                    if r.status_code == 416 and size and pos >= size:
                        break
                    r.raise_for_status()
                    if pos and r.status_code == 200:
                        # Server ignored the range request: start over.
                        progress(-pos)
                        h, pos = hashlib.sha256(), 0
                    with open(part, "ab" if pos else "wb") as f:
                        for chunk in r.iter_bytes(CHUNK):
                            if should_stop():
                                raise Stopped
                            f.write(chunk)
                            h.update(chunk)
                            pos += len(chunk)
                            progress(len(chunk))
                        f.flush()
                        os.fsync(f.fileno())
                if not size:
                    break
                if pos < size:
                    raise httpx.ReadError("Connection closed before the file finished")
            except (httpx.TransportError, httpx.HTTPStatusError) as e:
                code = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else None
                if code and 400 <= code < 500 and code not in (408, 429):
                    raise
                attempt += 1
                if attempt > retries:
                    raise
                time.sleep(min(60, 2 ** attempt))

    if size and pos != size:
        raise IntegrityError(f"{filename}: expected {size} bytes, got {pos}")
    digest = h.hexdigest()
    if expected_sha and digest != expected_sha.lower():
        part.unlink(missing_ok=True)
        raise IntegrityError(f"{filename}: checksum does not match Hugging Face's record")
    os.replace(part, dest)
    return digest
