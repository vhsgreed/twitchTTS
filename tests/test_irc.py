"""Tests for app.parse_irc_line and app.parse_emote_ranges."""

import unittest

import app


class ParseIrcLineTests(unittest.TestCase):
    def test_plain_privmsg(self):
        parsed = app.parse_irc_line(":bob!bob@bob.tmi.twitch.tv PRIVMSG #chan :hello there")
        self.assertEqual(parsed["prefix"], "bob!bob@bob.tmi.twitch.tv")
        self.assertEqual(parsed["command"], "PRIVMSG")
        self.assertEqual(parsed["params"], "#chan")
        self.assertEqual(parsed["trailing"], "hello there")
        self.assertEqual(parsed["tags"], {})

    def test_tags_are_split(self):
        line = (
            "@badge-info=;display-name=Foo_Bar;emotes=25:0-4;id=abc;mod=0"
            " :foo_bar!foo_bar@foo_bar.tmi.twitch.tv PRIVMSG #chan :Kappa hi"
        )
        parsed = app.parse_irc_line(line)
        self.assertEqual(parsed["tags"]["display-name"], "Foo_Bar")
        self.assertEqual(parsed["tags"]["emotes"], "25:0-4")
        self.assertEqual(parsed["tags"]["badge-info"], "")
        self.assertEqual(parsed["params"], "#chan")
        self.assertEqual(parsed["trailing"], "Kappa hi")

    def test_unicode_trailing_and_name(self):
        parsed = app.parse_irc_line(":пользователь!u@u PRIVMSG #кан :привет мир 🎉")
        self.assertEqual(parsed["prefix"], "пользователь!u@u")
        self.assertEqual(parsed["trailing"], "привет мир 🎉")

    def test_trailing_contains_colon_and_spaces(self):
        parsed = app.parse_irc_line(":a!a@a PRIVMSG #c :look: http://x/y :z")
        self.assertEqual(parsed["params"], "#c")
        self.assertEqual(parsed["trailing"], "look: http://x/y :z")

    def test_no_trailing(self):
        parsed = app.parse_irc_line(":a!a@a JOIN #chan")
        self.assertEqual(parsed["command"], "JOIN")
        self.assertEqual(parsed["params"], "#chan")
        self.assertEqual(parsed["trailing"], "")

    def test_server_message_without_prefix(self):
        parsed = app.parse_irc_line("PING :tmi.twitch.tv")
        self.assertEqual(parsed["command"], "PING")
        self.assertEqual(parsed["prefix"], "")
        self.assertEqual(parsed["trailing"], "tmi.twitch.tv")

    def test_malformed_lines_do_not_raise(self):
        for line in ("", " ", "@", "@ ", "@;", ":", "::", "@a=b", "PRIVMSG", "!@#$%"):
            with self.subTest(line=line):
                parsed = app.parse_irc_line(line)
                self.assertIsInstance(parsed, dict)
                self.assertIsInstance(parsed["tags"], dict)

    def test_tag_without_value_and_duplicate_key(self):
        parsed = app.parse_irc_line("@a=1;a=2;b :u!u@u PRIVMSG #c :x")
        self.assertEqual(parsed["tags"]["a"], "2")
        self.assertEqual(parsed["tags"]["b"], "")

    def test_very_long_line(self):
        text = "x" * 40000
        parsed = app.parse_irc_line(f"@display-name=long :long!l@l PRIVMSG #c :{text}")
        self.assertEqual(parsed["trailing"], text)
        self.assertEqual(parsed["tags"]["display-name"], "long")

    def test_huge_tag_block(self):
        tags = ";".join(f"k{i}=v{i}" for i in range(3000))
        parsed = app.parse_irc_line(f"@{tags} :a!a@a PRIVMSG #c :hi")
        self.assertEqual(len(parsed["tags"]), 3000)
        self.assertEqual(parsed["trailing"], "hi")

    def test_command_case_is_preserved(self):
        # The listener compares with == "PRIVMSG", so a lowercase verb is ignored.
        self.assertEqual(app.parse_irc_line(":a!a@a privmsg #c :x")["command"], "privmsg")


class ParseEmoteRangesTests(unittest.TestCase):
    def test_multiple_ids_and_positions(self):
        self.assertEqual(
            app.parse_emote_ranges("25:0-4,6-10/1902:12-16"),
            [(0, 4), (6, 10), (12, 16)],
        )

    def test_empty_and_garbage(self):
        for value in ("", ":", "/", "/:", "25:", "25:x-y", "25:1-", "25:-3", "25:1-2-3"):
            with self.subTest(value=value):
                ranges = app.parse_emote_ranges(value)
                self.assertIsInstance(ranges, list)
                for start, end in ranges:
                    self.assertIsInstance(start, int)
                    self.assertIsInstance(end, int)

    def test_single_position_without_id(self):
        self.assertEqual(app.parse_emote_ranges(":3-5"), [(3, 5)])

    def test_reversed_range_is_preserved_for_the_caller(self):
        self.assertEqual(app.parse_emote_ranges("25:9-4"), [(9, 4)])


class ChannelNameTests(unittest.TestCase):
    """twitch_channel ends up in a JOIN line: it must not carry CRLF."""

    def test_plain_name_is_kept(self):
        self.assertEqual(app.safe_channel("Some_Channel"), "some_channel")

    def test_hash_prefix_and_spaces_are_removed(self):
        self.assertEqual(app.safe_channel("# Some_Channel "), "some_channel")
        self.assertEqual(app.safe_channel("# channel"), "channel")

    def test_crlf_and_irc_commands_are_stripped(self):
        for name in ("foo\r\nQUIT :bye", "foo\nPRIVMSG #x :hi", "foo\rJOIN #x",
                     "foo\x00bar", "foo bar", "foo#bar"):
            with self.subTest(name=name):
                cleaned = app.safe_channel(name)
                self.assertEqual(cleaned, "foo")
                self.assertNotIn("\r", cleaned)
                self.assertNotIn("\n", cleaned)
                self.assertNotIn(" ", cleaned)
                self.assertNotIn("#", cleaned)
                self.assertNotIn("\x00", cleaned)

    def test_unicode_is_dropped(self):
        self.assertEqual(app.safe_channel("канал"), "")

    def test_length_is_capped_at_twitch_login_length(self):
        self.assertEqual(len(app.safe_channel("a" * 100)), 25)

    def test_join_message_has_a_single_line(self):
        message = app.join_message("foo\r\nQUIT :pwned")
        self.assertEqual(message, b"JOIN #foo\r\n")
        self.assertEqual(message.count(b"\r\n"), 1)

    def test_empty_channel_produces_no_join(self):
        self.assertEqual(app.join_message(""), b"")


if __name__ == "__main__":
    unittest.main()
