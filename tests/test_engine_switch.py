"""Tests for loading only the active engine and switching engines mid-stream."""

import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import app
import piper_engine

ROOT = Path(__file__).resolve().parent.parent


class LazyEdgeImportTests(unittest.TestCase):
    def test_engine_import_does_not_load_edge_tts(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, TWITCHTTS_CONFIG_DIR=tmp)
            code = "import sys, app; print('edge_tts' in sys.modules, 'aiohttp' in sys.modules)"
            out = subprocess.run(
                [sys.executable, "-c", code], cwd=ROOT, env=env,
                capture_output=True, text=True, timeout=60,
            )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip().splitlines()[-1], "False False")


class SwitchEngineTests(unittest.TestCase):
    def setUp(self):
        saved = (app.TTS_MODE, app.speech_queue, app.cached_voices)
        self.addCleanup(self._restore, saved)
        self.addCleanup(app.engine_ready.set)
        log = mock.patch.object(app, "app_log")
        log.start()
        self.addCleanup(log.stop)

    @staticmethod
    def _restore(saved):
        app.TTS_MODE, app.speech_queue, app.cached_voices = saved

    def test_same_engine_is_a_noop(self):
        app.TTS_MODE = "espeak"
        with mock.patch.object(app, "_load_engine") as load:
            self.assertFalse(app.switch_engine("espeak"))
        load.assert_not_called()
        self.assertTrue(app.engine_ready.is_set())

    def test_queue_is_held_until_the_new_engine_is_loaded(self):
        app.TTS_MODE = "espeak"
        loading = threading.Event()
        release = threading.Event()

        def slow_load(mode):
            loading.set()
            release.wait(5)

        with mock.patch.object(app, "_load_engine", side_effect=slow_load), \
                mock.patch.object(app, "_release_engine"):
            self.assertTrue(app.switch_engine("piper"))
            self.assertTrue(loading.wait(5))
            self.assertEqual(app.TTS_MODE, "piper")
            self.assertFalse(app.engine_ready.is_set())  # audio worker waits here
            release.set()
            self.assertTrue(app.engine_ready.wait(5))

    def test_old_engine_is_released(self):
        app.TTS_MODE = "piper"
        done = threading.Event()
        with mock.patch.object(piper_engine, "unload_all", side_effect=lambda: done.set()), \
                mock.patch.object(app, "_load_engine"):
            app.switch_engine("espeak")
            self.assertTrue(done.wait(5))
            self.assertTrue(app.engine_ready.wait(5))

    def test_failed_load_still_resumes_the_queue(self):
        app.TTS_MODE = "espeak"
        with mock.patch.object(app, "_load_engine", side_effect=RuntimeError("boom")), \
                mock.patch.object(app, "_release_engine"):
            app.switch_engine("piper")
            self.assertTrue(app.engine_ready.wait(5))

    def test_leaving_edge_drops_its_voice_list(self):
        app.cached_voices = [{"name": "en-US-JennyNeural"}]
        app._release_engine("edge")
        self.assertIsNone(app.cached_voices)


class FallbackReleaseTests(unittest.TestCase):
    def setUp(self):
        saved = (app.TTS_MODE, app.TTS_FALLBACK, dict(app.TTS_ENGINES))
        self.addCleanup(self._restore, saved)

    @staticmethod
    def _restore(saved):
        app.TTS_MODE, app.TTS_FALLBACK, engines = saved
        app.TTS_ENGINES.clear()
        app.TTS_ENGINES.update(engines)

    def test_piper_loaded_for_a_fallback_is_released_when_the_engine_recovers(self):
        app.TTS_MODE, app.TTS_FALLBACK = "espeak", True
        app.TTS_ENGINES["espeak"] = lambda t, v: b"RIFFespeak"
        with mock.patch.object(piper_engine, "loaded_voices", return_value=["en_US-joe-medium"]), \
                mock.patch.object(piper_engine, "unload_all") as unload:
            self.assertEqual(app.generate_tts_audio_sync("hi", "en-us"), b"RIFFespeak")
        unload.assert_called_once()


if __name__ == "__main__":
    unittest.main()


class ShutdownTests(unittest.TestCase):
    def test_shutdown_frees_a_worker_held_mid_switch_and_ends_piper(self):
        import queue as queue_mod

        saved = (app.speech_queue, app.audio_player, app.http_server, app.resume_watcher)
        self.addCleanup(self._restore, saved)
        app.speech_queue = queue_mod.Queue(maxsize=4)
        app.audio_player = None
        app.http_server = app.resume_watcher = None
        app.speech_queue.put_nowait(("alice", "hi", "v", False, False))
        app.engine_ready.clear()
        with mock.patch.object(app, "generate_tts_audio_sync") as synth:
            worker = threading.Thread(target=app.audio_worker, daemon=True)
            worker.start()
            with mock.patch.object(app.tts_executor, "shutdown"), \
                    mock.patch.object(piper_engine, "unload_all") as unload:
                app.shutdown()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        synth.assert_not_called()
        unload.assert_called_once()
        self.assertTrue(app.engine_ready.is_set())

    @staticmethod
    def _restore(saved):
        app.speech_queue, app.audio_player, app.http_server, app.resume_watcher = saved
        app.engine_stopping.clear()
        app.engine_ready.set()
