"""Tests for the eSpeak NG engine (the lightweight offline voice)."""

import io
import subprocess
import unittest
import wave
from unittest import mock

import espeak_engine

LISTING = """Pty Language       Age/Gender VoiceName          File                 Other Languages
 2  en-gb           --/M      English_(Great_Britain) gmw/en               (en 2)
 3  en-uk           --/M      english-mb-en1     mb/mb-en1            (en-gb 3)(en 2)
 2  en-us           --/M      English_(America)  gmw/en-US            (en 3)
 5  en-us           --/F      us-mbrola-1        mb/mb-us1            (en 8)
 5  variant         --/M      Storm              !v/Storm             (en-us 5)
 5  de              --/M      German             gmw/de
"""


class ParseVoicesTests(unittest.TestCase):
    def test_keeps_one_entry_per_language_and_skips_mbrola_and_variants(self):
        voices = espeak_engine.parse_voices(LISTING)
        self.assertEqual([v["name"] for v in voices], ["en-us", "en-gb", "de"])

    def test_labels_are_readable(self):
        voices = {v["name"]: v for v in espeak_engine.parse_voices(LISTING)}
        self.assertEqual(voices["en-us"]["label"], "English (America) (en-us)")
        self.assertEqual(voices["en-us"]["gender"], "Male")


class ResolveTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(
            espeak_engine, "list_voices",
            return_value=espeak_engine.parse_voices(LISTING),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_known_voice_and_variant_pass(self):
        self.assertEqual(espeak_engine.resolve("en-gb"), "en-gb")
        self.assertEqual(espeak_engine.resolve("en-us+f3"), "en-us+f3")

    def test_other_engines_voices_fall_back_to_preferred(self):
        self.assertEqual(espeak_engine.resolve("en-US-JennyNeural", "de"), "de")
        self.assertEqual(espeak_engine.resolve("en_US-joe-medium", "de"), "de")

    def test_option_like_names_are_rejected(self):
        self.assertFalse(espeak_engine.valid_voice("--stdout"))
        self.assertFalse(espeak_engine.valid_voice("-w/tmp/x"))
        self.assertEqual(espeak_engine.resolve("-x", "nope"), espeak_engine.DEFAULT_VOICE)


class SynthesizeTests(unittest.TestCase):
    def test_text_goes_on_stdin_never_argv(self):
        wav = b"RIFF\xff\xff\xff\x7fWAVEfmt " + b"\0" * 16 + b"data\xff\xff\xff\x7f" + b"\0" * 10
        done = subprocess.CompletedProcess([], 0, stdout=wav, stderr=b"")
        with mock.patch.object(espeak_engine, "executable", return_value="/usr/bin/espeak-ng"), \
                mock.patch.object(espeak_engine.subprocess, "run", return_value=done) as run:
            espeak_engine.synthesize("--stdout -w /tmp/evil", "en-us")
        argv = run.call_args.args[0]
        self.assertNotIn("--stdout -w /tmp/evil", argv)
        self.assertEqual(run.call_args.kwargs["input"], "--stdout -w /tmp/evil".encode())

    def test_streamed_header_sizes_are_fixed(self):
        body = b"\1\2" * 50
        wav = (b"RIFF\xff\xff\xff\x7fWAVEfmt \x10\0\0\0\x01\0\x01\0\x22\x56\0\0"
               b"\x44\xac\0\0\x02\0\x10\0data\xff\xff\xff\x7f" + body)
        fixed = espeak_engine.fix_wav_sizes(wav)
        self.assertEqual(int.from_bytes(fixed[4:8], "little"), len(fixed) - 8)
        with wave.open(io.BytesIO(fixed)) as w:
            self.assertEqual(w.getnframes(), len(body) // 2)

    def test_missing_program_raises(self):
        with mock.patch.object(espeak_engine, "executable", return_value=None):
            with self.assertRaises(RuntimeError):
                espeak_engine.synthesize("hi")


@unittest.skipUnless(espeak_engine.available(), "espeak-ng not installed")
class RealEspeakTests(unittest.TestCase):
    def test_speaks_a_valid_wav(self):
        audio = espeak_engine.synthesize("Hello chat", "en-us")
        with wave.open(io.BytesIO(audio)) as w:
            self.assertGreater(w.getnframes(), 1000)
            self.assertEqual(int.from_bytes(audio[4:8], "little"), len(audio) - 8)

    def test_lists_english(self):
        names = {v["name"] for v in espeak_engine.list_voices()}
        self.assertIn("en-us", names)


if __name__ == "__main__":
    unittest.main()


class BundledCopyTests(unittest.TestCase):
    def test_bundled_copy_gets_its_data_path(self):
        import os
        import tempfile

        root = tempfile.mkdtemp()
        folder = os.path.join(root, "espeak-ng")
        os.makedirs(os.path.join(folder, "espeak-ng-data"))
        exe = os.path.join(folder, "espeak-ng.exe")
        open(exe, "wb").close()
        with mock.patch.object(espeak_engine, "_bundled_dir", return_value=folder):
            self.assertEqual(espeak_engine._command(exe), [exe, f"--path={folder}"])
        with mock.patch.object(espeak_engine, "_bundled_dir", return_value=None):
            self.assertEqual(espeak_engine._command(exe), [exe])

    def test_no_bundled_copy_off_windows(self):
        with mock.patch.object(espeak_engine.os, "name", "posix"):
            self.assertIsNone(espeak_engine._bundled_dir())
