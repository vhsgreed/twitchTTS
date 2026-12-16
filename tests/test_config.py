"""Tests for config.py: first-run creation, load/save round-trip, migration."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import config


class ConfigDirTest(unittest.TestCase):
    """Point config.get_config_dir() at a temporary directory for each test."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        patcher = mock.patch.object(config, "get_config_dir", return_value=str(self.dir))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.path = self.dir / "config.json"

    def test_first_run_creates_config_from_example(self):
        self.assertFalse(self.path.exists())
        cfg = config.load_config()
        self.assertTrue(self.path.exists())
        self.assertEqual(cfg["http_port"], 8080)
        self.assertEqual(cfg["stream_port"], 8081)
        self.assertIn("twitch_channel", cfg)

    def test_round_trip_keeps_values_and_unicode(self):
        original = {
            "twitch_channel": "ström_kanal",
            "announce_template": "{user} tervetuloa, älä huoli",
            "nested": {"volume": 0.35, "muted": True},
            "special_users": ["Mökki", "bob"],
            "unicode_key_✓": "ok",
        }
        config.save_config(original)
        self.assertEqual(config.load_config(), original)
        raw = self.path.read_bytes()
        self.assertIn("ström_kanal".encode("utf-8"), raw)
        self.assertNotIn(b"\\u00e4", raw, "ensure_ascii=False should keep real UTF-8")

    def test_save_creates_missing_directory(self):
        nested = self.dir / "a" / "b"
        with mock.patch.object(config, "get_config_dir", return_value=str(nested)):
            config.save_config({"twitch_channel": "x"})
        self.assertTrue((nested / "config.json").is_file())

    def test_utf8_bom_is_accepted(self):
        self.path.write_bytes(b"\xef\xbb\xbf" + b'{"twitch_channel": "bom"}')
        self.assertEqual(config.load_config()["twitch_channel"], "bom")

    def test_invalid_json_raises(self):
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(json.JSONDecodeError):
            config.load_config()

    def test_non_object_json_is_not_a_config(self):
        # The loader does not validate the shape; callers must cope with it.
        self.path.write_text("[1, 2, 3]", encoding="utf-8")
        self.assertEqual(config.load_config(), [1, 2, 3])

    def test_frozen_migrates_config_next_to_executable(self):
        exe_dir = self.dir / "app"
        exe_dir.mkdir()
        (exe_dir / "config.json").write_text('{"twitch_channel": "legacy"}', encoding="utf-8")
        with mock.patch.object(config, "is_frozen", return_value=True), mock.patch.object(
            sys, "executable", str(exe_dir / "TwitchTTS.exe")
        ):
            cfg = config.load_config()
        self.assertEqual(cfg["twitch_channel"], "legacy")
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["twitch_channel"], "legacy")

    def test_frozen_does_not_overwrite_existing_user_config(self):
        self.path.write_text('{"twitch_channel": "mine"}', encoding="utf-8")
        exe_dir = self.dir / "app"
        exe_dir.mkdir()
        (exe_dir / "config.json").write_text('{"twitch_channel": "legacy"}', encoding="utf-8")
        with mock.patch.object(config, "is_frozen", return_value=True), mock.patch.object(
            sys, "executable", str(exe_dir / "TwitchTTS.exe")
        ):
            cfg = config.load_config()
        self.assertEqual(cfg["twitch_channel"], "mine")


class ConfigDirOverrideTests(unittest.TestCase):
    def test_environment_override_wins(self):
        target = os.path.join(os.path.expanduser("~"), "tts-test", "..", "tts-test")
        with mock.patch.dict(os.environ, {"TWITCHTTS_CONFIG_DIR": target}):
            self.assertEqual(config.get_config_dir(), os.path.abspath(target))

    def test_override_expands_user(self):
        with mock.patch.dict(os.environ, {"TWITCHTTS_CONFIG_DIR": "~/tts-x"}):
            self.assertEqual(
                config.get_config_dir(), os.path.abspath(os.path.expanduser("~/tts-x"))
            )

    def test_development_build_uses_the_source_directory(self):
        env = {k: v for k, v in os.environ.items() if k != "TWITCHTTS_CONFIG_DIR"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(config, "is_frozen", return_value=False):
            self.assertEqual(
                config.get_config_dir(), os.path.dirname(os.path.abspath(config.__file__))
            )


if __name__ == "__main__":
    unittest.main()
