"""Engine packs: offline engines downloaded on first launch instead of
shipped inside the Windows exe.

Piper's runtime (piper-tts, onnxruntime, numpy) and eSpeak NG made up about
three quarters of the 105 MB exe. The release build now leaves them out and
publishes each one as a zip next to the exe (see ``twitchTTS.spec``). The
exe carries ``packs.json``, a manifest with each zip's URL, size and SHA-256,
written by the same build, so a pack always matches the exe's Python.

A pack is installed into ``engines/<id>`` next to ``config.json``:

* the zip is downloaded to ``engines/.downloads`` and its size and SHA-256
  are checked before anything is unpacked;
* it is unpacked into a staging folder (no path may leave it) and renamed
  into place, so a broken download never leaves half a pack;
* ``engines/<id>.json`` is written last; a pack counts as installed only
  when that marker names the SHA-256 in this exe's manifest.

``activate()`` puts installed packs on ``sys.path``; the desktop app and
the Piper helper process call it before importing an engine.

Source checkouts and the Linux install have no manifest: the engines there
are ordinary Python packages and system programs, and this module reports
``enabled() == False``.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import threading
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable

from config import get_config_dir

MANIFEST_NAME = "packs.json"
# CI and offline installs: read pack zips from this folder instead of the
# release URLs. They are still checked against the manifest's SHA-256.
SOURCE_ENV = "TWITCHTTS_PACK_SOURCE"
# Set by the desktop app while its first-launch window asks which voices
# to download; the engine then leaves the default voice to that choice.
SETUP_PENDING_ENV = "TWITCHTTS_SETUP_PENDING"
# Tests: read the manifest from this file instead of the bundled one.
MANIFEST_ENV = "TWITCHTTS_PACK_MANIFEST"

Progress = Callable[[str, int, int], None]

_lock = threading.RLock()
_jobs: dict[str, dict] = {}  # pack id -> {"done", "total", "error", "running"}
_activated: set[str] = set()


class PackError(RuntimeError):
    """A pack could not be downloaded, checked or unpacked."""


# ------------------------------------------------------------------ manifest
def _manifest_path() -> Path | None:
    override = os.environ.get(MANIFEST_ENV)
    if override:
        return Path(override)
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        return Path(bundle) / MANIFEST_NAME
    return None


def manifest() -> dict | None:
    """The manifest bundled in this build, or None (source runs)."""
    path = _manifest_path()
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("packs"), list):
        return None
    return data


def enabled() -> bool:
    """True when this build downloads its engines as packs."""
    return manifest() is not None


def all_packs() -> list[dict]:
    data = manifest()
    return [p for p in (data or {}).get("packs", []) if isinstance(p, dict) and p.get("id")]


def get(pack_id: str) -> dict | None:
    return next((p for p in all_packs() if p["id"] == pack_id), None)


# ------------------------------------------------------------------ on disk
def engines_dir() -> Path:
    return Path(get_config_dir()) / "engines"


def pack_dir(pack: dict) -> Path:
    """Where a pack's files go: its own folder, or its parent pack's."""
    return engines_dir() / str(pack.get("into") or pack["id"])


def _marker(pack_id: str) -> Path:
    return engines_dir() / f"{pack_id}.json"


def _read_marker(pack_id: str) -> dict | None:
    try:
        data = json.loads(_marker(pack_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def is_installed(pack_id: str) -> bool:
    """Installed, and built for this exe (same SHA-256 as the manifest)."""
    pack = get(pack_id)
    marker = _read_marker(pack_id)
    if not pack or not marker or marker.get("sha256") != pack.get("sha256"):
        return False
    parent = pack.get("into")
    if parent and not is_installed(parent):
        return False
    return pack_dir(pack).is_dir()


def needs_update(pack_id: str) -> bool:
    """Installed for an older exe: the user wants it, but it must be fetched again."""
    pack = get(pack_id)
    marker = _read_marker(pack_id)
    return bool(pack and marker and marker.get("sha256") != pack.get("sha256"))


def status() -> list[dict]:
    """Every pack with its state, for the setup window and /api/packs."""
    result = []
    for pack in all_packs():
        pid = pack["id"]
        with _lock:
            job = dict(_jobs.get(pid) or {})
        if job.get("running"):
            state = "installing"
        elif is_installed(pid):
            state = "installed"
        elif needs_update(pid):
            state = "update"
        else:
            state = "available"
        result.append(
            {
                "id": pid,
                "label": pack.get("label", pid),
                "description": pack.get("description", ""),
                "size": int(pack.get("size") or 0),
                "requires": list(pack.get("requires") or []),
                "into": pack.get("into"),
                "status": state,
                "done": int(job.get("done") or 0),
                "total": int(job.get("total") or pack.get("size") or 0),
                "error": job.get("error"),
            }
        )
    return result


# ------------------------------------------------------------------ activate
def activate() -> list[str]:
    """Put every installed pack on ``sys.path``. Returns the pack ids added."""
    added = []
    for pack in all_packs():
        pid = pack["id"]
        if pid in _activated or pack.get("into") or not pack.get("path", True):
            continue
        if not is_installed(pid):
            continue
        folder = str(pack_dir(pack))
        if folder not in sys.path:
            sys.path.append(folder)
        _activated.add(pid)
        added.append(pid)
    if added:
        import importlib

        importlib.invalidate_caches()
    return added


def program_dir(pack_id: str) -> Path | None:
    """The folder of an installed program pack (eSpeak NG), or None."""
    pack = get(pack_id)
    if pack and is_installed(pack_id):
        return pack_dir(pack)
    return None


# ------------------------------------------------------------------ install
def _open_source(pack: dict):
    local = os.environ.get(SOURCE_ENV)
    if local:
        path = Path(local) / str(pack["file"])
        if not path.is_file():
            raise PackError(f"{path} not found ({SOURCE_ENV})")
        return open(path, "rb"), path.stat().st_size
    req = urllib.request.Request(str(pack["url"]), headers={"User-Agent": "twitchTTS"})
    resp = urllib.request.urlopen(req, timeout=60)
    length = resp.headers.get("Content-Length")
    return resp, int(length) if length and length.isdigit() else 0


def _download(pack: dict, dest: Path, progress: Progress | None) -> None:
    """Fetch a pack's zip to ``dest`` and check its size and SHA-256."""
    pid, expected_size = pack["id"], int(pack.get("size") or 0)
    tmp = dest.with_name(dest.name + ".part")
    digest = hashlib.sha256()
    done = 0
    source, length = _open_source(pack)
    total = expected_size or length
    try:
        with source, open(tmp, "wb") as out:
            while chunk := source.read(1 << 20):
                out.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                if expected_size and done > expected_size:
                    raise PackError(f"{pid}: download is larger than the expected {expected_size} bytes")
                if progress:
                    progress(pid, done, total)
        if expected_size and done != expected_size:
            raise PackError(f"{pid}: got {done} bytes, expected {expected_size}")
        if digest.hexdigest().lower() != str(pack.get("sha256", "")).lower():
            raise PackError(f"{pid}: checksum mismatch, download discarded")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def _safe_members(archive: zipfile.ZipFile, root: Path) -> list[zipfile.ZipInfo]:
    """Every entry, after checking none of them would land outside ``root``."""
    root = root.resolve()
    members = []
    for info in archive.infolist():
        name = info.filename
        if name.startswith(("/", "\\")) or ":" in name or ".." in Path(name).parts:
            raise PackError(f"unsafe path in pack: {name!r}")
        target = (root / name).resolve()
        if target != root and root not in target.parents:
            raise PackError(f"unsafe path in pack: {name!r}")
        members.append(info)
    return members


def _remove_tree(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)


def _files_of(archive: zipfile.ZipFile) -> list[str]:
    return [i.filename for i in archive.infolist() if not i.is_dir()]


def install(pack_id: str, progress: Progress | None = None, log=None) -> None:
    """Download, check and unpack one pack (and the packs it requires)."""
    pack = get(pack_id)
    if pack is None:
        raise PackError(f"unknown pack {pack_id!r}")
    for needed in pack.get("requires") or []:
        if not is_installed(needed):
            install(needed, progress, log)
    with _lock:
        if is_installed(pack_id):
            return
        _jobs[pack_id] = {"done": 0, "total": int(pack.get("size") or 0), "error": None, "running": True}

    def track(pid: str, done: int, total: int) -> None:
        with _lock:
            _jobs[pid].update(done=done, total=total)
        if progress:
            progress(pid, done, total)

    root = engines_dir()
    downloads = root / ".downloads"
    try:
        downloads.mkdir(parents=True, exist_ok=True)
        if log:
            log(f"Downloading {pack.get('label', pack_id)} ({int(pack.get('size') or 0) / 1e6:.0f} MB)...")
        archive_path = downloads / f"{pack_id}.zip"
        _download(pack, archive_path, track)
        try:
            with zipfile.ZipFile(archive_path) as archive:
                files = _files_of(archive)
                if pack.get("into"):
                    # Extra files for another pack (Piper's language data).
                    target = pack_dir(pack)
                    staging = root / f".staging-{pack_id}"
                    _remove_tree(staging)
                    archive.extractall(staging, members=_safe_members(archive, staging))
                    for name in files:
                        dest = target / name
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(staging / name, dest)
                    _remove_tree(staging)
                else:
                    staging = root / f".staging-{pack_id}"
                    _remove_tree(staging)
                    archive.extractall(staging, members=_safe_members(archive, staging))
                    target = pack_dir(pack)
                    old = root / f".old-{pack_id}"
                    _remove_tree(old)
                    if target.exists():
                        os.replace(target, old)
                    os.replace(staging, target)
                    shutil.rmtree(old, ignore_errors=True)
                    # Packs unpacked into this one went with the old folder.
                    for child in all_packs():
                        if child.get("into") == pack_id:
                            _marker(child["id"]).unlink(missing_ok=True)
        except zipfile.BadZipFile as exc:
            raise PackError(f"{pack_id}: not a valid zip ({exc})") from None
        finally:
            archive_path.unlink(missing_ok=True)
        marker = {"sha256": pack.get("sha256"), "version": pack.get("version"), "files": files}
        tmp = _marker(pack_id).with_suffix(".json.part")
        tmp.write_text(json.dumps(marker), encoding="utf-8")
        os.replace(tmp, _marker(pack_id))
        if log:
            log(f"{pack.get('label', pack_id)} installed.")
    except BaseException as exc:
        with _lock:
            _jobs[pack_id].update(error=str(exc) or type(exc).__name__, running=False)
        raise
    with _lock:
        _jobs[pack_id].update(running=False, error=None)
    activate()


def install_in_background(pack_ids: list[str], log=None, done: Callable[[list[str]], None] | None = None) -> threading.Thread:
    """``install`` each pack on a thread. ``done`` gets the ids that failed."""

    def run() -> None:
        failed = []
        for pid in pack_ids:
            try:
                install(pid, log=log)
            except Exception as exc:  # noqa: BLE001 - report, try the next one
                failed.append(pid)
                if log:
                    log(f"Could not install {pid}: {exc}")
        if done:
            done(failed)

    thread = threading.Thread(target=run, name="pack-install", daemon=True)
    thread.start()
    return thread


def remove(pack_id: str) -> None:
    """Delete an installed pack. Stop whatever runs from it first."""
    pack = get(pack_id)
    if pack is None:
        raise PackError(f"unknown pack {pack_id!r}")
    for child in all_packs():
        if child.get("into") == pack_id or pack_id in (child.get("requires") or []):
            if _marker(child["id"]).exists():
                remove(child["id"])
    marker = _read_marker(pack_id) or {}
    _marker(pack_id).unlink(missing_ok=True)
    if pack.get("into"):
        target = pack_dir(pack)
        for name in marker.get("files") or []:
            path = (target / name).resolve()
            if target.resolve() in path.parents:
                path.unlink(missing_ok=True)
    else:
        folder = str(pack_dir(pack))
        if folder in sys.path:
            sys.path.remove(folder)
        _activated.discard(pack_id)
        shutil.rmtree(pack_dir(pack), ignore_errors=True)
    with _lock:
        _jobs.pop(pack_id, None)


def wanted_updates() -> list[str]:
    """Packs the user installed for an older exe, to fetch again for this one."""
    return [p["id"] for p in all_packs() if needs_update(p["id"])]
