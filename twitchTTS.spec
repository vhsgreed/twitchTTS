# PyInstaller build of twitchTTS.exe. Run through build.bat (Windows), or
#   python -m PyInstaller --noconfirm --clean twitchTTS.spec
#
# The offline engines are not inside the exe. This spec analyses the whole
# app, engines included, so every standard-library module they need stays
# in the exe, and then moves their files into download packs:
#
#   dist/packs/twitchTTS-piper-<platform>.zip            piper-tts, onnxruntime, numpy
#   dist/packs/twitchTTS-piper-languages-<platform>.zip  Arabic/Hebrew/Lithuanian data
#   dist/packs/twitchTTS-espeak-<platform>.zip           eSpeak NG (when espeak-ng\ exists)
#
# The exe carries packs.json with each zip's URL, size and SHA-256 (see
# packs.py). The zips are built reproducibly, so a release whose engines
# did not change publishes byte-identical packs and nobody downloads them
# again. Set TWITCHTTS_BUNDLE_ALL=1 for the old all-in-one exe.

import hashlib
import json
import os
import platform
import re
import sys
import zipfile
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

ROOT = Path(SPECPATH)
VERSION = re.search(
    r'^VERSION = "([^"]+)"', (ROOT / "twitchtts_app.py").read_text(encoding="utf-8-sig"), re.M
).group(1)
SPLIT = os.environ.get("TWITCHTTS_BUNDLE_ALL") != "1"
PLATFORM = "win64" if sys.platform == "win32" else f"{sys.platform}-{platform.machine().lower()}"
PACK_URL = os.environ.get(
    "TWITCHTTS_PACK_URL", f"https://github.com/vhsgreed/twitchTTS/releases/download/v{VERSION}/"
)
ESPEAK = ROOT / "espeak-ng"
PACK_OUT = ROOT / "dist" / "packs"

datas = [
    (str(ROOT / name), ".")
    for name in ("index.html", "styles.css", "stage.html", "config.example.json", "LICENSE.md", "THIRD-PARTY-SOFTWARE.md")
]
datas += collect_data_files("piper_tts")
binaries = collect_dynamic_libs("piper_tts") + collect_dynamic_libs("onnxruntime")
if not SPLIT and (ESPEAK / "espeak-ng.exe").is_file():
    datas.append((str(ESPEAK), "espeak-ng"))

a = Analysis(
    [str(ROOT / "twitchtts_app.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=[
        "app",
        "engine_host",
        "cffi",
        "_cffi_backend",
        "pystray._win32",
        "piper_tts.espeakbridge",
        "comtypes.client",
    ],
    excludes=[
        "piper_tts.train",
        "torch",
        # AVIF support (8 MB): the app only draws its own tray icon.
        "PIL.AvifImagePlugin",
        "PIL._avif",
    ],
    noarchive=False,
)

# ------------------------------------------------------------------ packs
PIPER_TOPS = {"piper_tts", "onnxruntime", "numpy", "numpy.libs"}
# Large data that only Arabic, Hebrew and Lithuanian voices use.
LANGUAGE_FILES = re.compile(
    r"^piper_tts/(hebrew/.*\.onnx|tashkeel/.*\.(onnx|json)|lithuanian/.*\.tsv)$"
)


def _top(dest):
    first = dest.replace("\\", "/").split("/", 1)[0]
    if first.endswith((".dist-info", ".egg-info")):
        return first.split("-", 1)[0]
    return first


def _pack_of(dest):
    norm = dest.replace("\\", "/")
    if _top(norm) not in PIPER_TOPS:
        return None
    return "piper-languages" if LANGUAGE_FILES.match(norm) else "piper"


def _module_dest(name, src):
    rel = name.replace(".", "/")
    if os.path.basename(src) == "__init__.py":
        return rel + "/__init__.py"
    return rel + os.path.splitext(src)[1]


def _write_zip(path, files):
    """Reproducible zip: sorted names, fixed times, fixed permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for dest in sorted(files):
            info = zipfile.ZipInfo(dest, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            with open(files[dest], "rb") as f:
                zf.writestr(info, f.read(), compresslevel=9)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return digest, path.stat().st_size


PACKS = {
    "piper": {
        "label": "Piper engine",
        "description": "Natural offline voices. Each voice is a separate download.",
        "path": True,
    },
    "piper-languages": {
        "label": "Piper Arabic, Hebrew and Lithuanian support",
        "description": "Extra language data, fetched with the first voice that needs it.",
        "into": "piper",
        "requires": ["piper"],
        "path": False,
    },
    "espeak": {
        "label": "eSpeak NG",
        "description": "A light robotic voice in 100+ languages.",
        "path": False,
    },
}

if SPLIT:
    files = {pid: {} for pid in PACKS}
    kept_pure = []
    for name, src, kind in a.pure:
        pid = _pack_of(name.replace(".", "/"))
        if pid is None:
            kept_pure.append((name, src, kind))
        elif src and os.path.isfile(src):
            files[pid][_module_dest(name, src)] = src
    a.pure[:] = kept_pure
    for toc in (a.binaries, a.datas):
        kept = []
        for dest, src, kind in toc:
            pid = _pack_of(dest)
            if pid is None:
                kept.append((dest, src, kind))
            else:
                files[pid][dest.replace("\\", "/")] = src
        toc[:] = kept
    if (ESPEAK / "espeak-ng.exe").is_file():
        for path in ESPEAK.rglob("*"):
            if path.is_file():
                files["espeak"][path.relative_to(ESPEAK).as_posix()] = str(path)

    manifest = {"format": 1, "version": VERSION, "platform": PLATFORM, "packs": []}
    for pid, meta in PACKS.items():
        if not files[pid]:
            continue
        name = f"twitchTTS-{pid}-{PLATFORM}.zip"
        digest, size = _write_zip(PACK_OUT / name, files[pid])
        manifest["packs"].append(
            dict(meta, id=pid, file=name, url=PACK_URL + name, sha256=digest, size=size, version=VERSION)
        )
        print(f"pack {pid}: {name} {size / 1e6:.1f} MB sha256={digest}")
    manifest_path = Path(workpath) / "packs.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    (PACK_OUT / "packs.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    a.datas.append(("packs.json", str(manifest_path), "DATA"))

pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="twitchTTS",
    debug=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,
)
