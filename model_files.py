"""Download voice models: every file pinned to one revision and SHA-256.

Used by the engines whose models come straight from Hugging Face
(kitten_engine, pocket_engine). A file is kept only when its size and
SHA-256 match, and lands under its final name via an atomic rename, so a
file that exists is a file that was checked.
"""

from __future__ import annotations

import hashlib
import os
import threading
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from config import get_config_dir

_lock = threading.Lock()


class DownloadError(RuntimeError):
    """A model file could not be fetched, or was not the expected one."""


@dataclass(frozen=True)
class ModelFile:
    name: str  # file name on disk
    url: str
    size: int
    sha256: str


def hugging_face(repo: str, revision: str, path: str, size: int, sha256: str,
                 name: str | None = None) -> ModelFile:
    url = f"https://huggingface.co/{repo}/resolve/{revision}/{path}"
    return ModelFile(name or path.rsplit("/", 1)[-1], url, size, sha256)


def models_dir(engine: str) -> Path:
    return Path(get_config_dir()) / "voice-models" / engine


def installed(folder: Path, files: list[ModelFile]) -> bool:
    try:
        return all((folder / f.name).stat().st_size == f.size for f in files)
    except OSError:
        return False


def _fetch(file: ModelFile, dest: Path, progress: Callable[[int], None] | None) -> None:
    tmp = dest.with_name(dest.name + ".part")
    digest = hashlib.sha256()
    done = 0
    req = urllib.request.Request(file.url, headers={"User-Agent": "twitchTTS"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, "wb") as out:
            while chunk := resp.read(1 << 20):
                out.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                if done > file.size:
                    break
                if progress:
                    progress(done)
        if done != file.size:
            raise DownloadError(f"{file.name}: got {done} bytes, expected {file.size}")
        if digest.hexdigest() != file.sha256:
            raise DownloadError(f"{file.name}: checksum mismatch, download discarded")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def ensure(folder: Path, files: list[ModelFile], label: str,
           log: Callable[[str], None] | None = None) -> None:
    """Fetch whichever of ``files`` are missing. Logs progress every 25%."""
    with _lock:
        missing = [f for f in files if not installed(folder, [f])]
        if not missing:
            return
        folder.mkdir(parents=True, exist_ok=True)
        total = sum(f.size for f in missing)
        if log:
            log(f"Downloading {label} ({total / 1e6:.0f} MB)...")
        before, step = 0, 1

        def progress(done: int) -> None:
            nonlocal step
            while step < 4 and before + done >= total * step / 4:
                if log and total > 50_000_000:
                    log(f"Downloading {label}: {step * 25}%")
                step += 1

        for file in missing:
            _fetch(file, folder / file.name, progress)
            before += file.size
        if log:
            log(f"{label} downloaded")
