"""Engine packs: checksummed download, safe unpacking, activation, removal."""

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import packs
import piper_engine


def make_zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


class PackTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="packs-"))
        self.source = self.tmp / "source"
        self.source.mkdir()
        self.config_dir = self.tmp / "config"
        self.config_dir.mkdir()
        self.manifest_path = self.tmp / "packs.json"
        self.packs = []
        self.env = mock.patch.dict(
            os.environ,
            {
                "TWITCHTTS_CONFIG_DIR": str(self.config_dir),
                packs.SOURCE_ENV: str(self.source),
                packs.MANIFEST_ENV: str(self.manifest_path),
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.path_before = list(sys.path)
        self.addCleanup(self._restore_path)
        packs._activated.clear()
        packs._jobs.clear()

    def _restore_path(self):
        sys.path[:] = self.path_before
        for name in [m for m in sys.modules if m.startswith("fakeengine")]:
            del sys.modules[name]

    def add_pack(self, pack_id, files, **extra):
        data = make_zip(files)
        name = f"{pack_id}.zip"
        (self.source / name).write_bytes(data)
        pack = dict(
            id=pack_id, label=pack_id.title(), file=name, url=f"https://example.invalid/{name}",
            sha256=hashlib.sha256(data).hexdigest(), size=len(data), **extra,
        )
        self.packs.append(pack)
        self.write_manifest()
        return pack

    def write_manifest(self):
        self.manifest_path.write_text(json.dumps({"format": 1, "packs": self.packs}), encoding="utf-8")


class ManifestTests(PackTestCase):
    def test_no_manifest_means_disabled(self):
        self.manifest_path.unlink(missing_ok=True)
        self.assertFalse(packs.enabled())
        self.assertEqual(packs.status(), [])

    def test_source_runs_have_no_manifest(self):
        with mock.patch.dict(os.environ):
            os.environ.pop(packs.MANIFEST_ENV)
            self.assertIsNone(packs.manifest())


class InstallTests(PackTestCase):
    def test_install_checks_and_activates(self):
        self.add_pack("engine", {"fakeengine/__init__.py": b"VALUE = 42\n"}, path=True)
        self.assertEqual(packs.status()[0]["status"], "available")
        seen = []
        packs.install("engine", progress=lambda pid, done, total: seen.append((pid, done, total)))
        self.assertTrue(packs.is_installed("engine"))
        self.assertEqual(packs.status()[0]["status"], "installed")
        self.assertTrue(seen and seen[-1][1] == seen[-1][2])
        import fakeengine  # noqa: PLC0415 - on sys.path only after install

        self.assertEqual(fakeengine.VALUE, 42)
        self.assertFalse((self.config_dir / "engines" / ".downloads" / "engine.zip").exists())

    def test_checksum_mismatch_installs_nothing(self):
        pack = self.add_pack("engine", {"fakeengine/__init__.py": b"x = 1\n"})
        pack["sha256"] = "0" * 64
        self.write_manifest()
        with self.assertRaises(packs.PackError):
            packs.install("engine")
        self.assertFalse(packs.is_installed("engine"))
        self.assertFalse((self.config_dir / "engines" / "engine").exists())
        leftovers = list((self.config_dir / "engines" / ".downloads").iterdir())
        self.assertEqual(leftovers, [])
        self.assertIn("checksum", packs.status()[0]["error"])

    def test_wrong_size_installs_nothing(self):
        pack = self.add_pack("engine", {"a.txt": b"hello"})
        pack["size"] -= 1
        self.write_manifest()
        with self.assertRaises(packs.PackError):
            packs.install("engine")
        self.assertFalse(packs.is_installed("engine"))

    def test_paths_outside_the_pack_are_refused(self):
        for bad in ("../evil.txt", "/abs.txt", "C:/win.txt", "a/../../evil.txt"):
            with self.subTest(bad=bad):
                self.packs = []
                self.add_pack("engine", {"ok.txt": b"1", bad: b"2"})
                with self.assertRaises(packs.PackError):
                    packs.install("engine")
                self.assertFalse(packs.is_installed("engine"))
                self.assertFalse((self.tmp / "evil.txt").exists())
                self.assertFalse((self.config_dir / "evil.txt").exists())

    def test_requirements_install_first_and_extras_unpack_into_parent(self):
        self.add_pack("piper", {"piper_tts/__init__.py": b""}, path=True)
        self.add_pack(
            "piper-languages", {"piper_tts/hebrew/model.onnx": b"weights"},
            into="piper", requires=["piper"], path=False,
        )
        packs.install("piper-languages")
        self.assertTrue(packs.is_installed("piper"))
        self.assertTrue(packs.is_installed("piper-languages"))
        model = self.config_dir / "engines" / "piper" / "piper_tts" / "hebrew" / "model.onnx"
        self.assertEqual(model.read_bytes(), b"weights")
        packs.remove("piper-languages")
        self.assertFalse(model.exists())
        self.assertTrue(packs.is_installed("piper"))

    def test_removing_a_pack_removes_what_was_unpacked_into_it(self):
        self.add_pack("piper", {"piper_tts/__init__.py": b""}, path=True)
        self.add_pack("piper-languages", {"piper_tts/x.onnx": b"1"}, into="piper", requires=["piper"])
        packs.install("piper-languages")
        packs.remove("piper")
        self.assertFalse(packs.is_installed("piper"))
        self.assertFalse(packs.is_installed("piper-languages"))
        self.assertFalse((self.config_dir / "engines" / "piper").exists())
        self.assertNotIn(str(self.config_dir / "engines" / "piper"), sys.path)

    def test_a_new_exe_with_a_new_pack_asks_for_an_update(self):
        pack = self.add_pack("engine", {"a.txt": b"old"})
        packs.install("engine")
        pack["sha256"] = "f" * 64  # the next release built a different pack
        self.write_manifest()
        self.assertFalse(packs.is_installed("engine"))
        self.assertTrue(packs.needs_update("engine"))
        self.assertEqual(packs.wanted_updates(), ["engine"])
        self.assertEqual(packs.status()[0]["status"], "update")
        # A stale pack is not put on sys.path (it may not match this Python).
        packs._activated.clear()
        self.assertEqual(packs.activate(), [])

    def test_reinstall_replaces_the_folder(self):
        pack = self.add_pack("engine", {"old.txt": b"1"})
        packs.install("engine")
        self.packs = []
        self.add_pack("engine", {"new.txt": b"2"})
        packs.install("engine")
        folder = self.config_dir / "engines" / "engine"
        self.assertTrue((folder / "new.txt").exists())
        self.assertFalse((folder / "old.txt").exists())
        self.assertNotEqual(pack["sha256"], packs.get("engine")["sha256"])

    def test_program_dir_only_when_installed(self):
        self.add_pack("espeak", {"espeak-ng.exe": b"MZ"}, path=False)
        self.assertIsNone(packs.program_dir("espeak"))
        packs.install("espeak")
        self.assertEqual(packs.program_dir("espeak"), self.config_dir / "engines" / "espeak")
        self.assertNotIn(str(self.config_dir / "engines" / "espeak"), sys.path)


class FakeResponse(io.BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data))}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class VoiceChecksumTests(unittest.TestCase):
    NAME = "en_US-joe-medium"

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="voices-"))
        patcher = mock.patch.object(piper_engine, "voices_dir", return_value=self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.model, self.config = b"onnx-weights" * 100, b'{"audio": {}}'
        self.catalog = {
            self.NAME: {
                "files": {
                    f"en/{self.NAME}.onnx": {
                        "size_bytes": len(self.model),
                        "md5_digest": hashlib.md5(self.model).hexdigest(),
                    },
                    f"en/{self.NAME}.onnx.json": {
                        "size_bytes": len(self.config),
                        "md5_digest": hashlib.md5(self.config).hexdigest(),
                    },
                }
            }
        }
        (self.dir / "voices.json").write_text(json.dumps(self.catalog), encoding="utf-8")

    def serve(self, model):
        def urlopen(req, timeout=None):
            url = req.full_url
            if "voices.json" in url:
                return FakeResponse(json.dumps(self.catalog).encode())
            return FakeResponse(self.config if ".onnx.json" in url else model)

        return mock.patch.object(piper_engine.urllib.request, "urlopen", side_effect=urlopen)

    def test_matching_files_install(self):
        progress = []
        with self.serve(self.model):
            piper_engine.ensure_voice(self.NAME, progress=lambda d, t: progress.append((d, t)))
        self.assertIn(self.NAME, piper_engine.installed_voices())
        self.assertEqual(progress[-1], (len(self.model), len(self.model)))

    def test_corrupt_model_is_discarded(self):
        bad = b"X" + self.model[1:]
        with self.serve(bad), self.assertRaises(piper_engine.ChecksumError):
            piper_engine.ensure_voice(self.NAME)
        self.assertNotIn(self.NAME, piper_engine.installed_voices())
        self.assertFalse((self.dir / f"{self.NAME}.onnx").exists())
        self.assertFalse((self.dir / f"{self.NAME}.onnx.part").exists())

    def test_remove_voice(self):
        with self.serve(self.model):
            piper_engine.ensure_voice(self.NAME)
        piper_engine.remove_voice(self.NAME)
        self.assertEqual(piper_engine.installed_voices(), [])

    def test_language_pack_voices(self):
        self.assertTrue(piper_engine.needs_language_pack("he_IL-motek-medium"))
        self.assertTrue(piper_engine.needs_language_pack("ar_JO-kareem-low"))
        self.assertFalse(piper_engine.needs_language_pack("en_US-joe-medium"))


if __name__ == "__main__":
    unittest.main()
