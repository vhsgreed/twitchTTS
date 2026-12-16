"""Tests for the engine chain and fallback ordering (piper -> system -> edge)."""

import json
import time
import unittest
from pathlib import Path
from unittest import mock

import app


class EngineChainTests(unittest.TestCase):
    def setUp(self):
        self.saved = (app.TTS_MODE, app.TTS_FALLBACK, app.edge_down_until, dict(app.TTS_ENGINES))
        self.addCleanup(self._restore)

    def _restore(self):
        app.TTS_MODE, app.TTS_FALLBACK, app.edge_down_until, engines = self.saved
        app.TTS_ENGINES.clear()
        app.TTS_ENGINES.update(engines)

    def test_all_supported_modes_in_documented_order(self):
        app.TTS_MODE, app.TTS_FALLBACK = "edge", True
        with mock.patch.object(app, "mode_unsupported", return_value=None):
            self.assertEqual(app.engine_chain(), ["edge", "piper", "system"])

    def test_active_engine_first(self):
        app.TTS_MODE, app.TTS_FALLBACK = "piper", True
        with mock.patch.object(app, "mode_unsupported", return_value=None):
            self.assertEqual(app.engine_chain(), ["piper", "system", "edge"])

    def test_new_installs_start_on_a_local_engine(self):
        example = Path(app.__file__).with_name("config.example.json")
        self.assertEqual(json.loads(example.read_text(encoding="utf-8"))["tts_mode"], "piper")

    def test_fallback_off_leaves_only_the_active_engine(self):
        app.TTS_MODE, app.TTS_FALLBACK = "system", False
        with mock.patch.object(app, "mode_unsupported", return_value=None):
            self.assertEqual(app.engine_chain(), ["system"])

    def test_unsupported_engines_are_skipped(self):
        app.TTS_MODE, app.TTS_FALLBACK = "edge", True

        def unsupported(mode):
            return "no" if mode == "system" else None

        with mock.patch.object(app, "mode_unsupported", side_effect=unsupported):
            self.assertEqual(app.engine_chain(), ["edge", "piper"])


class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.saved = (app.TTS_MODE, app.TTS_FALLBACK, app.edge_down_until, dict(app.TTS_ENGINES))
        self.addCleanup(self._restore)
        app.TTS_MODE, app.TTS_FALLBACK = "edge", True
        app.edge_down_until = 0.0

    def _restore(self):
        app.TTS_MODE, app.TTS_FALLBACK, app.edge_down_until, engines = self.saved
        app.TTS_ENGINES.clear()
        app.TTS_ENGINES.update(engines)

    def _engines(self, edge=None, piper=None, system=None):
        app.TTS_ENGINES.update({"edge": edge, "piper": piper, "system": system})

    def test_edge_failure_falls_back_to_piper(self):
        calls = []

        def edge(text, voice):
            calls.append("edge")
            raise RuntimeError("edge is down")

        def piper(text, voice):
            calls.append("piper")
            return b"RIFFpiper"

        self._engines(edge=edge, piper=piper)
        with mock.patch.object(app, "mode_unsupported", return_value=None), \
                mock.patch.object(app, "app_log"):
            self.assertEqual(app.generate_tts_audio_sync("hi", "en-US-JennyNeural"), b"RIFFpiper")
        self.assertEqual(calls, ["edge", "piper"])

    def test_piper_failure_falls_back_to_system(self):
        self._engines(
            edge=lambda t, v: (_ for _ in ()).throw(RuntimeError("edge down")),
            piper=lambda t, v: (_ for _ in ()).throw(RuntimeError("no piper voice")),
            system=lambda t, v: b"RIFFsapi",
        )
        with mock.patch.object(app, "mode_unsupported", return_value=None), \
                mock.patch.object(app, "app_log"):
            self.assertEqual(app.generate_tts_audio_sync("hi", "x"), b"RIFFsapi")

    def test_all_engines_failing_reports_every_name(self):
        def boom(text, voice):
            raise RuntimeError("nope")

        self._engines(edge=boom, piper=boom, system=boom)
        with mock.patch.object(app, "mode_unsupported", return_value=None), \
                mock.patch.object(app, "app_log"):
            with self.assertRaises(RuntimeError) as ctx:
                app.generate_tts_audio_sync("hi", "x")
        message = str(ctx.exception)
        for name in ("edge-tts", "Piper", "Windows SAPI"):
            self.assertIn(name, message)

    def test_failing_edge_is_skipped_for_a_while(self):
        calls = []

        def edge(text, voice):
            calls.append("edge")
            raise RuntimeError("down")

        self._engines(edge=edge, piper=lambda t, v: b"RIFF", system=lambda t, v: b"RIFF")
        with mock.patch.object(app, "mode_unsupported", return_value=None), \
                mock.patch.object(app, "app_log"):
            app.generate_tts_audio_sync("one", "x")
            app.generate_tts_audio_sync("two", "x")
        self.assertEqual(calls, ["edge"], "edge should be cooled down after one failure")
        self.assertGreater(app.edge_down_until, 0)

    def test_edge_recovery_clears_the_cooldown(self):
        app.TTS_FALLBACK = False
        app.edge_down_until = time.time() + 30
        self._engines(edge=lambda t, v: b"ID3")
        with mock.patch.object(app, "mode_unsupported", return_value=None), \
                mock.patch.object(app, "app_log"):
            app.generate_tts_audio_sync("hi", "x")
        self.assertEqual(app.edge_down_until, 0.0)

    def test_no_fallback_raises_after_one_attempt(self):
        app.TTS_FALLBACK = False
        self._engines(edge=lambda t, v: (_ for _ in ()).throw(RuntimeError("down")))
        with mock.patch.object(app, "mode_unsupported", return_value=None), \
                mock.patch.object(app, "app_log"):
            with self.assertRaises(RuntimeError):
                app.generate_tts_audio_sync("hi", "x")


class ShortErrorTests(unittest.TestCase):
    def test_long_errors_are_trimmed(self):
        self.assertLessEqual(len(app._short_error(RuntimeError("x" * 500))), 160)

    def test_url_tail_is_dropped(self):
        self.assertEqual(app._short_error(RuntimeError("bad, url=https://x/y")), "bad")


if __name__ == "__main__":
    unittest.main()
