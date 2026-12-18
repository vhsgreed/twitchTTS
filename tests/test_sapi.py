"""Tests for in-process Windows SAPI and its PowerShell fallback."""

import unittest
from unittest import mock

import app
import sapi_engine


class CultureTests(unittest.TestCase):
    def test_lcid_to_culture(self):
        self.assertEqual(sapi_engine._culture("409"), "en-US")
        self.assertEqual(sapi_engine._culture("409;9"), "en-US")
        self.assertEqual(sapi_engine._culture("zzz"), "")

    def test_unavailable_off_windows(self):
        with mock.patch.object(sapi_engine.os, "name", "posix"):
            self.assertFalse(sapi_engine.available())


class SystemFallbackTests(unittest.TestCase):
    def setUp(self):
        self.saved = (app.sapi_direct_failed, app.system_voices_cache)
        app.sapi_direct_failed = False
        app.system_voices_cache = None
        self.addCleanup(self._restore)

    def _restore(self):
        app.sapi_direct_failed, app.system_voices_cache = self.saved

    def test_uses_com_when_available(self):
        with mock.patch.object(sapi_engine, "available", return_value=True), \
             mock.patch.object(sapi_engine, "synthesize", return_value=b"RIFFcom") as com, \
             mock.patch.object(app, "_generate_system_tts_powershell") as ps:
            self.assertEqual(app.generate_system_tts("hi", "Voice"), b"RIFFcom")
        com.assert_called_once_with("hi", "Voice")
        ps.assert_not_called()

    def test_com_failure_falls_back_and_sticks(self):
        with mock.patch.object(sapi_engine, "available", return_value=True), \
             mock.patch.object(sapi_engine, "synthesize", side_effect=OSError("COM error")) as com, \
             mock.patch.object(app, "_generate_system_tts_powershell", return_value=b"RIFFps") as ps, \
             mock.patch.object(app, "app_log"):
            self.assertEqual(app.generate_system_tts("hi", ""), b"RIFFps")
            self.assertEqual(app.generate_system_tts("again", ""), b"RIFFps")
        com.assert_called_once()  # not retried after the first failure
        self.assertEqual(ps.call_count, 2)

    def test_missing_voice_is_not_a_com_failure(self):
        err = RuntimeError("Windows voice not installed: Nope")
        with mock.patch.object(sapi_engine, "available", return_value=True), \
             mock.patch.object(sapi_engine, "synthesize", side_effect=err), \
             mock.patch.object(app, "_generate_system_tts_powershell") as ps:
            with self.assertRaises(RuntimeError):
                app.generate_system_tts("hi", "Nope")
        ps.assert_not_called()
        self.assertFalse(app.sapi_direct_failed)

    def test_voice_list_from_com(self):
        voices = [{"name": "Microsoft Zira Desktop", "gender": "Female", "locale": "en-US",
                   "label": "Microsoft Zira Desktop (Female, en-US)"}]
        with mock.patch.object(sapi_engine, "available", return_value=True), \
             mock.patch.object(sapi_engine, "list_voices", return_value=voices), \
             mock.patch.object(app.subprocess, "run") as run:
            self.assertEqual(app.list_system_voices(), voices)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
