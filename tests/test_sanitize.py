"""Tests for sanitize.py: URLs, emoji, Twitch ranges, third-party emotes."""

import unittest

from sanitize import (
    sanitize_chat_text,
    strip_named_emotes,
    strip_twitch_emotes,
)


class TwitchEmoteRangeTests(unittest.TestCase):
    def test_ranges_are_removed(self):
        self.assertEqual(strip_twitch_emotes("Kappa hello", [(0, 4)]), " hello")

    def test_overlapping_and_out_of_bounds_ranges(self):
        self.assertEqual(strip_twitch_emotes("abc", [(0, 2), (1, 1)]), "")
        self.assertEqual(strip_twitch_emotes("abc", [(0, 99)]), "")
        self.assertEqual(strip_twitch_emotes("abc", [(-5, -1)]), "abc")

    def test_reversed_range_removes_nothing(self):
        self.assertEqual(strip_twitch_emotes("abcdef", [(4, 1)]), "abcdef")

    def test_unicode_is_indexed_by_code_point(self):
        # Twitch indices count code points, matching Python string indexing.
        self.assertEqual(strip_twitch_emotes("ä🎉b", [(1, 1)]), "äb")

    def test_no_ranges_is_a_passthrough(self):
        self.assertEqual(strip_twitch_emotes("hello", []), "hello")


class NamedEmoteTests(unittest.TestCase):
    def test_whole_words_only(self):
        self.assertEqual(strip_named_emotes("cat catcat cat", {"cat"}), "catcat")

    def test_empty_set_is_a_passthrough(self):
        self.assertEqual(strip_named_emotes("a  b", set()), "a  b")
        self.assertEqual(strip_named_emotes("a b", None), "a b")


class SanitizeChatTextTests(unittest.TestCase):
    def test_urls_are_removed(self):
        self.assertEqual(sanitize_chat_text("go https://example.com/x now"), "go now")
        self.assertEqual(sanitize_chat_text("www.example.com"), "")

    def test_emoji_are_removed_but_text_kept(self):
        self.assertEqual(sanitize_chat_text("nice 🎉🔥 job"), "nice job")

    def test_whitespace_is_collapsed(self):
        self.assertEqual(sanitize_chat_text("  a \t\n b  "), "a b")

    def test_cyrillic_and_accents_survive(self):
        self.assertEqual(sanitize_chat_text("  Привет, señor  "), "Привет, señor")

    def test_control_characters_are_not_stripped(self):
        # Known gap: CR/LF handling lives at the IRC layer, not here.
        self.assertEqual(sanitize_chat_text("a\x00b"), "a\x00b")

    def test_long_text_is_handled(self):
        text = ("word " * 5000).strip()
        self.assertEqual(sanitize_chat_text(text), text)

    def test_category_and_skin_tone_emoji(self):
        self.assertEqual(sanitize_chat_text("ok 👍🏽 ok"), "ok ok")


if __name__ == "__main__":
    unittest.main()
