import os
import tempfile
import unittest
from unittest import mock

import ui_theme


class ResolveModeTest(unittest.TestCase):
    def test_explicit_choice_wins(self):
        with mock.patch.object(ui_theme, "system_prefers_dark", return_value=True):
            self.assertEqual(ui_theme.resolve_mode("light"), "light")
            self.assertEqual(ui_theme.resolve_mode("DARK"), "dark")

    def test_auto_follows_system(self):
        for dark, want in ((True, "dark"), (False, "light")):
            with mock.patch.object(ui_theme, "system_prefers_dark", return_value=dark):
                self.assertEqual(ui_theme.resolve_mode("auto"), want)
                self.assertEqual(ui_theme.resolve_mode(None), want)
                self.assertEqual(ui_theme.resolve_mode("bogus"), want)

    def test_palettes_have_the_same_keys(self):
        self.assertEqual(set(ui_theme.PALETTES["light"]), set(ui_theme.PALETTES["dark"]))


class KdeDarkTest(unittest.TestCase):
    def _kde(self, text):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "kdeglobals"), "w", encoding="utf-8") as f:
                f.write(text)
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": d}):
                return ui_theme._kde_dark()

    def test_window_background_decides(self):
        self.assertTrue(self._kde("[Colors:Window]\nBackgroundNormal=32,35,38\n"))
        self.assertFalse(self._kde("[Colors:Window]\nBackgroundNormal=239,240,241\n"))

    def test_scheme_name_fallback(self):
        self.assertTrue(self._kde("[General]\nColorScheme=BreezeDark\n"))
        self.assertFalse(self._kde("[General]\nColorScheme=BreezeLight\n"))

    def test_missing_file(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": d}):
            self.assertIsNone(ui_theme._kde_dark())


class LinuxDarkTest(unittest.TestCase):
    def test_gtk_theme_env(self):
        with mock.patch.dict(os.environ, {"GTK_THEME": "Adwaita:dark"}):
            self.assertTrue(ui_theme._linux_dark())

    def test_gnome_color_scheme(self):
        env = {"GTK_THEME": "", "XDG_CURRENT_DESKTOP": "GNOME"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(ui_theme, "_run", return_value="'prefer-dark'"):
            self.assertTrue(ui_theme._linux_dark())


if __name__ == "__main__":
    unittest.main()
