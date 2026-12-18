"""Tests for the Piper voice catalog and the quality picker's data."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import app
import piper_engine


def entry(key, quality, size):
    family_region, name = key.split("-")[0], key.split("-")[1]
    return {
        "key": key,
        "name": name,
        "quality": quality,
        "language": {"code": family_region},
        "files": {
            f"x/{key}.onnx": {"size_bytes": size},
            f"x/{key}.onnx.json": {"size_bytes": 5000},
            "x/MODEL_CARD": {"size_bytes": 300},
        },
    }


CATALOG = {
    "en_US-joe-medium": entry("en_US-joe-medium", "medium", 63_201_294),
    "en_US-amy-low": entry("en_US-amy-low", "low", 63_000_000),
    "en_US-danny-low": entry("en_US-danny-low", "low", 63_100_000),
    "de_DE-eva_k-x_low": entry("de_DE-eva_k-x_low", "x_low", 20_600_000),
    "en_GB-cori-high": entry("en_GB-cori-high", "high", 114_000_000),
    "bad name": entry("en_US-x-medium", "medium", 1),
}


class ParseCatalogTests(unittest.TestCase):
    def test_sorted_smallest_quality_first_with_sizes(self):
        voices = piper_engine.parse_catalog(CATALOG, installed={"en_US-joe-medium"})
        self.assertEqual(
            [v["name"] for v in voices],
            ["de_DE-eva_k-x_low", "en_US-amy-low", "en_US-danny-low",
             "en_US-joe-medium", "en_GB-cori-high"],
        )
        joe = next(v for v in voices if v["name"] == "en_US-joe-medium")
        self.assertEqual(joe["size_mb"], 63)
        self.assertTrue(joe["installed"])
        self.assertEqual(joe["label"], "en_US-joe-medium, 63 MB (installed)")
        self.assertEqual(joe["locale"], "en-US")

    def test_names_that_cannot_be_downloaded_are_skipped(self):
        names = {v["name"] for v in piper_engine.parse_catalog(CATALOG)}
        self.assertNotIn("bad name", names)


class CatalogCacheTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        patcher = mock.patch.object(piper_engine, "voices_dir", return_value=self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _fake_urlopen(self, body: bytes):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = body
        return mock.patch.object(piper_engine.urllib.request, "urlopen", return_value=response)

    def test_fetches_and_caches(self):
        with self._fake_urlopen(json.dumps(CATALOG).encode()) as urlopen:
            first = piper_engine.catalog()
            second = piper_engine.catalog()
        self.assertEqual(urlopen.call_count, 1)  # second call used the cache
        self.assertEqual(len(first), 5)
        self.assertEqual(first, second)

    def test_stale_cache_is_kept_when_offline(self):
        path = self.dir / "voices.json"
        path.write_text(json.dumps(CATALOG), encoding="utf-8")
        old = time.time() - piper_engine.CATALOG_MAX_AGE - 10
        os.utime(path, (old, old))
        with mock.patch.object(piper_engine.urllib.request, "urlopen", side_effect=OSError("offline")):
            voices = piper_engine.catalog()
        self.assertEqual(len(voices), 5)

    def test_installed_voices_show_without_a_list(self):
        (self.dir / "en_US-lessac-low.onnx").write_bytes(b"x")
        (self.dir / "en_US-lessac-low.onnx.json").write_text("{}", encoding="utf-8")
        with mock.patch.object(piper_engine.urllib.request, "urlopen", side_effect=OSError("offline")):
            voices = piper_engine.catalog()
        self.assertEqual([(v["name"], v["quality"], v["installed"]) for v in voices],
                         [("en_US-lessac-low", "low", True)])

    def test_garbage_is_not_cached(self):
        with self._fake_urlopen(b"<html>rate limited</html>"):
            self.assertEqual(piper_engine.catalog(), [])
        self.assertFalse((self.dir / "voices.json").exists())


class PickedVoiceDownloadTests(unittest.TestCase):
    def test_picked_voice_downloads_even_with_auto_download_off(self):
        with mock.patch.object(app, "PIPER_AUTO_DOWNLOAD", False), \
             mock.patch.object(app, "PIPER_VOICE", "en_US-amy-low"), \
             mock.patch.object(app.piper_engine, "available", return_value=True), \
             mock.patch.object(app.piper_engine, "resolve", return_value=None), \
             mock.patch.object(app.piper_engine, "ensure_voice") as ensure, \
             mock.patch.object(app.piper_engine, "preload"), \
             mock.patch.object(app, "app_log"):
            app.prepare_piper()
            ensure.assert_not_called()
            app.prepare_piper(download=True)
            ensure.assert_called_once()


if __name__ == "__main__":
    unittest.main()
