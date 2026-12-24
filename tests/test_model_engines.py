"""Tests for Kitten, Pocket and the pinned model downloads they share."""

import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app
import kitten_engine
import model_files
import pocket_engine


class ModelFileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "vöices"
        self.data = b"model" * 100
        self.file = model_files.ModelFile(
            "m.onnx", "https://example.invalid/m", len(self.data), hashlib.sha256(self.data).hexdigest())

    def fetch(self, data):
        with mock.patch("urllib.request.urlopen", side_effect=lambda *a, **k: io.BytesIO(data)) as opened:
            model_files.ensure(self.folder, [self.file], "Test voice")
        return opened

    def test_downloads_once(self):
        self.fetch(self.data)
        self.assertEqual((self.folder / "m.onnx").read_bytes(), self.data)
        self.assertTrue(model_files.installed(self.folder, [self.file]))
        self.fetch(self.data).assert_not_called()

    def test_wrong_or_short_file_is_not_kept(self):
        for bad in (b"other" * 100, self.data[:-1], self.data + b"x"):
            with self.subTest(size=len(bad)), self.assertRaises(model_files.DownloadError):
                self.fetch(bad)
            self.assertEqual(list(self.folder.iterdir()), [])


class PocketTextTests(unittest.TestCase):
    def setUp(self):
        pieces = ["<unk>"] + [f"<0x{b:02X}>" for b in range(256)]
        self.vocab = [[p, 0.0] for p in pieces] + [
            ["\u2581", -3.0], ["\u2581he", -2.0], ["l", -4.0], ["o", -4.0], ["llo", -3.0], ["\u2581hello", -4.0],
        ]
        self.tokenizer = pocket_engine.Tokenizer(self.vocab)

    def pieces(self, text):
        return [self.vocab[i][0] for i in self.tokenizer.encode(text)]

    def test_prepare_text(self):
        for text, want in (
            ("nice  shot\n", "Nice shot."), ("wait, what?", "Wait, what?"),
            ("don\u2019t", "Don't."), ("  ", ""),
        ):
            self.assertEqual(pocket_engine.prepare_text(text), want)

    def test_best_scoring_pieces_win(self):
        self.assertEqual(self.pieces("hello hello"), ["\u2581hello"] * 2)
        self.assertEqual(self.pieces("hell"), ["\u2581he", "l", "l"])

    def test_unknown_characters_become_bytes(self):
        self.assertEqual(self.pieces("\u00e5"), ["\u2581", "<0xC3>", "<0xA5>"])
        self.assertEqual(self.tokenizer.encode(""), [])

    def test_long_text_is_split_without_losing_words(self):
        text = "One two three. " * 10 + "word " * 120 + "end, " * 60
        parts = pocket_engine.split_text(text.strip(), lambda t: len(t.split()))
        self.assertEqual(" ".join(parts).split(), text.split())
        self.assertLessEqual(max(len(p.split()) for p in parts), pocket_engine.MAX_TOKENS)

    def test_short_text_stays_whole(self):
        self.assertEqual(pocket_engine.split_text("Hi. Ho.", lambda t: len(t.split())), ["Hi. Ho."])


class KittenTextTests(unittest.TestCase):
    def test_long_phonemes_are_split(self):
        parts = kitten_engine.split_phonemes("h\u0259l\u02c8o\u028a, " * 200)
        self.assertGreater(len(parts), 1)


class EngineTests(unittest.TestCase):
    """Both engines behave the same towards the app."""

    def setUp(self):
        log = mock.patch.object(app, "app_log")
        self.log = log.start()
        self.addCleanup(log.stop)
        saved = (app.TTS_MODE, app.KITTEN_VOICE, app.POCKET_VOICE)
        self.addCleanup(self.restore, saved)

    @staticmethod
    def restore(saved):
        app.TTS_MODE, app.KITTEN_VOICE, app.POCKET_VOICE = saved

    def test_voice_lists(self):
        for engine in app.MODEL_ENGINES.values():
            voices = engine.list_voices()
            self.assertIn(engine.DEFAULT_VOICE, [v["name"] for v in voices])
            self.assertEqual(len({v["label"] for v in voices}), len(voices))
            self.assertTrue(all(v["locale"] and v["gender"] for v in voices))

    def test_prepare_downloads_then_loads(self):
        for mode, engine in app.MODEL_ENGINES.items():
            calls = []
            app.TTS_MODE = mode
            with mock.patch.object(engine, "ensure_voice", side_effect=lambda v, log: calls.append(("get", v))), \
                    mock.patch.object(engine, "preload", side_effect=lambda v: calls.append(("load", v))):
                app.prepare_model(mode)
            voice = app.voice_for(mode)
            self.assertEqual(calls, [("get", voice), ("load", voice)])

    def test_nothing_is_loaded_after_switching_away(self):
        for mode, engine in app.MODEL_ENGINES.items():
            app.TTS_MODE = "espeak"
            with mock.patch.object(engine, "ensure_voice"), mock.patch.object(engine, "preload") as preload:
                app.prepare_model(mode)
            preload.assert_not_called()

    def test_unknown_saved_voice_uses_the_default(self):
        app.TTS_MODE, app.POCKET_VOICE = "pocket", "Nobody"
        with mock.patch.object(pocket_engine, "ensure_voice") as ensure, \
                mock.patch.object(pocket_engine, "preload"):
            app.prepare_model("pocket")
        self.assertEqual(ensure.call_args.args[0], pocket_engine.DEFAULT_VOICE)

    def test_release_unloads(self):
        for mode, engine in app.MODEL_ENGINES.items():
            with mock.patch.object(engine, "unload_all") as unload:
                app._release_engine(mode)
            unload.assert_called_once()

    def test_picking_a_voice_prepares_only_the_active_engine(self):
        with mock.patch.object(app, "start_preparing") as start:
            app.TTS_MODE = "kitten"
            app.set_voice_for("pocket", "Bill")
            start.assert_not_called()
            app.set_voice_for("kitten", "Edith")
            start.assert_called_once_with("kitten")
        self.assertEqual((app.KITTEN_VOICE, app.POCKET_VOICE), ("Edith", "Bill"))


if __name__ == "__main__":
    unittest.main()
