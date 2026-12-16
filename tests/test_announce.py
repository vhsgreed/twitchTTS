"""Tests for announce.SpeakerTracker: join announcements and speaker names."""

import unittest

from announce import SpeakerTracker, fill_template, spoken_name


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def speak(tracker: SpeakerTracker, user: str, text: str) -> str:
    """Arrive and play immediately (an empty queue)."""
    first = tracker.note_arrival(user)
    line = tracker.compose(user, text, first)
    tracker.mark_spoken(user)
    return line


class SpokenNameTests(unittest.TestCase):
    def test_underscores_and_trailing_digits(self):
        self.assertEqual(spoken_name("xx_dexter_420"), "xx dexter")
        self.assertEqual(spoken_name("godlikesac"), "godlikesac")
        self.assertEqual(spoken_name("ddexter99"), "ddexter")

    def test_digits_only_name_is_kept(self):
        self.assertEqual(spoken_name("12345"), "12345")

    def test_template_with_stray_braces_is_safe(self):
        self.assertEqual(fill_template("{user} says {x}:", "bob_1"), "bob says {x}:")


class AnnounceTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.t = SpeakerTracker(clock=self.clock)
        self.t.configure(speak_names="off")

    def test_first_message_announced_once(self):
        self.assertEqual(speak(self.t, "godlikesac", "hi"), "godlikesac joined the chat and says: hi")
        self.assertEqual(speak(self.t, "godlikesac", "again"), "again")

    def test_case_insensitive(self):
        speak(self.t, "GodLikeSac", "hi")
        self.assertEqual(speak(self.t, "godlikesac", "x"), "x")

    def test_toggle_off(self):
        self.t.configure(announce=False)
        self.assertEqual(speak(self.t, "a", "hi"), "hi")

    def test_custom_template(self):
        self.t.configure(announce_template="Welcome {user}!")
        self.assertEqual(speak(self.t, "a", "hi"), "Welcome a! hi")

    def test_empty_template_falls_back(self):
        self.t.configure(announce_template="   ")
        self.assertEqual(speak(self.t, "a", "hi"), "a joined the chat and says: hi")

    def test_reset_announces_again(self):
        speak(self.t, "a", "hi")
        self.assertEqual(self.t.reset(), 1)
        self.assertTrue(speak(self.t, "a", "hi").startswith("a joined"))


class SpeakNamesAutoTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.t = SpeakerTracker(clock=self.clock)
        self.t.configure(announce=False, speak_names="auto", multi_window=90)

    def test_single_chatter_no_names(self):
        self.assertEqual(speak(self.t, "a", "one"), "one")
        self.clock.now += 5
        self.assertEqual(speak(self.t, "a", "two"), "two")

    def test_single_to_multi_to_single(self):
        self.assertEqual(speak(self.t, "a", "solo"), "solo")
        self.clock.now += 5
        # b joins: two people active, speaker changed -> named
        self.assertEqual(speak(self.t, "b", "hey"), "b says: hey")
        self.clock.now += 5
        self.assertEqual(speak(self.t, "a", "yo"), "a says: yo")
        self.clock.now += 5
        # a again: same speaker -> no name
        self.assertEqual(speak(self.t, "a", "more"), "more")
        self.clock.now += 5
        self.assertEqual(speak(self.t, "b", "ok"), "b says: ok")
        # b goes quiet; a keeps talking past the window -> single again
        self.clock.now += 100
        self.assertEqual(speak(self.t, "a", "alone now"), "alone now")

    def test_window_boundary(self):
        speak(self.t, "a", "x")
        self.clock.now += 89
        self.assertEqual(speak(self.t, "b", "y"), "b says: y")
        self.clock.now += 91  # a last chatted 180 s ago
        self.assertEqual(speak(self.t, "b", "z"), "z")

    def test_prefix_follows_playback_order_not_arrival(self):
        # a, b, a all arrive in a burst; the queue plays them in order.
        firsts = [(u, self.t.note_arrival(u)) for u in ("a", "b", "a")]
        lines = []
        for (u, first), text in zip(firsts, ("1", "2", "3")):
            lines.append(self.t.compose(u, text, first))
            self.t.mark_spoken(u)
        self.assertEqual(lines, ["a says: 1", "b says: 2", "a says: 3"])

    def test_announce_wins_over_name(self):
        self.t.configure(announce=True)
        speak(self.t, "a", "x")
        self.clock.now += 1
        self.assertEqual(speak(self.t, "b", "hi"), "b joined the chat and says: hi")

    def test_custom_names_template(self):
        self.t.configure(speak_names_template="{user}:")
        speak(self.t, "a", "x")
        self.assertEqual(speak(self.t, "b", "hi"), "b: hi")


class SpeakNamesModeTests(unittest.TestCase):
    def test_always_and_off(self):
        t = SpeakerTracker(clock=FakeClock())
        t.configure(announce=False, speak_names="always")
        self.assertEqual(speak(t, "a", "x"), "a says: x")
        self.assertEqual(speak(t, "a", "y"), "a says: y")
        t.configure(speak_names="off")
        speak(t, "b", "z")
        self.assertEqual(speak(t, "a", "w"), "w")

    def test_bad_values_fall_back(self):
        t = SpeakerTracker(clock=FakeClock())
        t.configure(speak_names="loud", multi_window="abc")
        self.assertEqual(t.speak_names, "auto")
        self.assertEqual(t.multi_window, 90.0)


class TemplateSafetyTests(unittest.TestCase):
    """Templates come from the Options tab; they must never be evaluated."""

    def test_format_string_abuse_is_literal(self):
        templates = ("{0.__class__}", "{user.__class__.__mro__}", "{__import__('os')}",
                     "%(user)s", "${user}", "{user!r}", "{}", "{", "}", "{user.name}")
        for template in templates:
            with self.subTest(template=template):
                # Plain str.replace: the exact token {user} is substituted and
                # everything else comes back unchanged, so nothing is evaluated.
                self.assertEqual(
                    fill_template(template, "bob"), template.replace("{user}", "bob").strip()
                )

    def test_username_braces_are_not_re_expanded(self):
        out = fill_template("{user} says:", "{user}{0.__class__}")
        self.assertTrue(out.startswith("{user}{0."))
        self.assertTrue(out.endswith(" says:"))
        self.assertEqual(out.count("{user}"), 1)

    def test_very_long_template_and_name(self):
        template = "{user} " + "x" * 20000
        self.assertEqual(len(fill_template(template, "a" * 5000)), 25001)

    def test_template_with_no_placeholder_is_kept(self):
        self.assertEqual(fill_template("welcome to the stream", "bob"), "welcome to the stream")

    def test_spoken_name_handles_unicode_and_symbols(self):
        self.assertEqual(spoken_name("mökki_ü"), "mökki ü")
        self.assertEqual(spoken_name("_a_"), "a")
        self.assertEqual(spoken_name(""), "")

    def test_tracker_with_abusive_config_values(self):
        t = SpeakerTracker(clock=FakeClock())
        t.configure(announce_template="{0.__class__} {user}", speak_names="__class__",
                    multi_window=-5, announce="false")
        self.assertEqual(t.speak_names, "auto")
        self.assertEqual(t.multi_window, 1.0)
        # A JSON string "false" is truthy; flipping it off needs a real boolean.
        self.assertTrue(t.announce)
        self.assertEqual(t.prefix("bob", first=True), "{0.__class__} bob")

    def test_multi_window_lower_bound_clamp(self):
        t = SpeakerTracker(clock=FakeClock())
        t.configure(multi_window=0.2)
        self.assertEqual(t.multi_window, 1.0)


if __name__ == "__main__":
    unittest.main()
