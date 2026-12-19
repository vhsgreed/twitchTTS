"""One look for the desktop window on every OS and desktop.

The app draws its own ttk theme (built on Tk's portable "clam" theme)
instead of borrowing the platform's: KDE, GNOME, XFCE, Windows and macOS
then show the same window, with no per-desktop front end to maintain and
nothing added to the exe or to memory. Light and dark palettes follow the
system setting unless config ``ui_theme`` says "light" or "dark".
"""

from __future__ import annotations

import base64
import io
import os
import re
import subprocess
import sys
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk

THEME_NAME = "twitchtts"
THEME_CHOICES = ("auto", "light", "dark")

# Twitch purple as the accent; neutral greys tuned for AA contrast.
PALETTES = {
    "light": {
        "bg": "#f4f4f7",
        "surface": "#ffffff",
        "field": "#ffffff",
        "border": "#d9d9e0",
        "hover": "#ececf1",
        "pressed": "#e1e1e8",
        "text": "#18181b",
        "muted": "#5f5f6b",
        "disabled": "#a1a1aa",
        "accent": "#772ce8",
        "accent_hover": "#6a1fdb",
        "accent_pressed": "#5c16c5",
        "accent_text": "#ffffff",
        "select": "#e5d9fb",
        "ok": "#1f883d",
        "warn": "#9a6700",
        "error": "#cf222e",
        "offline": "#6e7781",
    },
    "dark": {
        "bg": "#18181b",
        "surface": "#1f1f23",
        "field": "#26262c",
        "border": "#35353d",
        "hover": "#2e2e35",
        "pressed": "#38383f",
        "text": "#efeff1",
        "muted": "#adadb8",
        "disabled": "#5c5c66",
        "accent": "#9147ff",
        "accent_hover": "#a26bff",
        "accent_pressed": "#7a2ff0",
        "accent_text": "#ffffff",
        "select": "#3b2a5c",
        "ok": "#3fb950",
        "warn": "#d29922",
        "error": "#f85149",
        "offline": "#8b949e",
    },
}

# First installed family wins. Each OS's UI font, then common Linux ones.
_FONT_FAMILIES = (
    "Segoe UI Variable Text", "Segoe UI", "SF Pro Text", ".AppleSystemUIFont",
    "Inter", "Cantarell", "Noto Sans", "Ubuntu", "Open Sans", "DejaVu Sans",
)

_palette: dict[str, str] = dict(PALETTES["light"])
_mode = "light"


def colors() -> dict[str, str]:
    """The active palette (updated in place by ``apply``)."""
    return _palette


def mode() -> str:
    return _mode


# ------------------------------------------------------------ dark detection
def _run(cmd: list[str]) -> str:
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=1.5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _windows_dark() -> bool | None:
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except (ImportError, OSError):
        return None


def _mac_dark() -> bool | None:
    return _run(["defaults", "read", "-g", "AppleInterfaceStyle"]).lower() == "dark"


def _kde_dark() -> bool | None:
    path = os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "kdeglobals"
    )
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return None
    # The window background of the active color scheme decides.
    section = re.search(r"^\[Colors:Window\]([^\[]*)", text, re.M)
    if section:
        m = re.search(r"^BackgroundNormal=(\d+),(\d+),(\d+)", section.group(1), re.M)
        if m:
            r, g, b = (int(v) for v in m.groups())
            return (0.299 * r + 0.587 * g + 0.114 * b) < 128
    m = re.search(r"^ColorScheme=(.*)$", text, re.M)
    return ("dark" in m.group(1).lower()) if m else None


def _linux_dark() -> bool | None:
    gtk_env = os.environ.get("GTK_THEME", "")
    if gtk_env:
        return "dark" in gtk_env.lower()
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
    if "kde" in desktop:
        found = _kde_dark()
        if found is not None:
            return found
    if "xfce" in desktop:
        name = _run(["xfconf-query", "-c", "xsettings", "-p", "/Net/ThemeName"])
        if name:
            return "dark" in name.lower()
    # GNOME 42+ (and Cinnamon, Budgie, others reading the same key).
    scheme = _run(["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"])
    if "dark" in scheme:
        return True
    theme = _run(["gsettings", "get", "org.gnome.desktop.interface", "gtk-theme"])
    if theme:
        return "dark" in theme.lower()
    return _kde_dark()


def system_prefers_dark() -> bool:
    if os.name == "nt":
        found = _windows_dark()
    elif sys.platform == "darwin":
        found = _mac_dark()
    else:
        found = _linux_dark()
    return bool(found)


def resolve_mode(choice: str | None) -> str:
    choice = (choice or "auto").lower()
    if choice in ("light", "dark"):
        return choice
    return "dark" if system_prefers_dark() else "light"


# ------------------------------------------------------------------- setup
def enable_hidpi() -> None:
    """Sharp text on scaled Windows displays. Call before creating Tk."""
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # system DPI aware
    except (AttributeError, OSError):
        pass


def scale(root: tk.Misc) -> float:
    """Pixels per 96-dpi pixel, for paddings and fixed sizes."""
    try:
        return max(1.0, root.winfo_fpixels("1i") / 96.0)
    except tk.TclError:
        return 1.0


def _family(root: tk.Misc) -> str:
    installed = set(tkfont.families(root))
    for name in _FONT_FAMILIES:
        if name in installed:
            return name
    return tkfont.nametofont("TkDefaultFont", root).actual("family")


def _setup_fonts(root: tk.Misc) -> dict[str, tkfont.Font]:
    family = _family(root)
    for name, size in (
        ("TkDefaultFont", 10), ("TkTextFont", 10), ("TkMenuFont", 10),
        ("TkHeadingFont", 10), ("TkCaptionFont", 10), ("TkSmallCaptionFont", 9),
        ("TkTooltipFont", 9),
    ):
        try:
            tkfont.nametofont(name, root).configure(family=family, size=size)
        except tk.TclError:
            pass
    mono = tkfont.nametofont("TkFixedFont", root).actual("family")
    for candidate in ("Cascadia Mono", "Consolas", "SF Mono", "Menlo", "JetBrains Mono",
                      "Ubuntu Mono", "DejaVu Sans Mono"):
        if candidate in tkfont.families(root):
            mono = candidate
            break

    def named(key: str, **opts) -> tkfont.Font:
        try:
            f = tkfont.nametofont(key, root)
            f.configure(**opts)
            return f
        except tk.TclError:
            return tkfont.Font(root, name=key, **opts)

    return {
        "body": tkfont.nametofont("TkDefaultFont", root),
        "small": named("TwitchTTSSmall", family=family, size=9),
        "caption": named("TwitchTTSCaption", family=family, size=8, weight="bold"),
        "title": named("TwitchTTSTitle", family=family, size=14, weight="bold"),
        "large": named("TwitchTTSLarge", family=family, size=13),
        "bold": named("TwitchTTSBold", family=family, size=10, weight="bold"),
        "mono": named("TwitchTTSMono", family=mono, size=9),
    }


def apply(root: tk.Tk, choice: str | None = "auto") -> dict[str, tkfont.Font]:
    """Create or refresh the theme on ``root``; returns the app's fonts."""
    global _mode
    _mode = resolve_mode(choice)
    _palette.clear()
    _palette.update(PALETTES[_mode])
    c = _palette
    fonts = _setup_fonts(root)
    s = scale(root)
    pad_x, pad_y = round(12 * s), round(6 * s)

    style = ttk.Style(root)
    if THEME_NAME not in style.theme_names():
        style.theme_create(THEME_NAME, parent="clam")
    style.theme_use(THEME_NAME)

    root.configure(background=c["bg"])
    style.configure(
        ".",
        background=c["bg"], foreground=c["text"], fieldbackground=c["field"],
        bordercolor=c["border"], darkcolor=c["bg"], lightcolor=c["bg"],
        troughcolor=c["border"], selectbackground=c["select"],
        selectforeground=c["text"], insertcolor=c["text"],
        focuscolor=c["accent"], font=fonts["body"], relief="flat",
    )
    style.map(".", foreground=[("disabled", c["disabled"])])

    # Frames and labels: the page, and raised "cards" on it.
    style.configure("TFrame", background=c["bg"])
    style.configure("Card.TFrame", background=c["surface"], bordercolor=c["border"],
                    relief="solid", borderwidth=1)
    style.configure("CardInner.TFrame", background=c["surface"])
    style.configure("TLabel", background=c["bg"], foreground=c["text"])
    style.configure("Muted.TLabel", foreground=c["muted"], font=fonts["small"])
    style.configure("Title.TLabel", font=fonts["title"])
    style.configure("Status.TLabel", font=fonts["small"], foreground=c["muted"])
    style.configure("Card.TLabel", background=c["surface"])
    style.configure("CardMuted.TLabel", background=c["surface"], foreground=c["muted"],
                    font=fonts["small"])
    style.configure("Caption.TLabel", background=c["surface"], foreground=c["muted"],
                    font=fonts["caption"])
    style.configure("NowPlaying.TLabel", background=c["surface"], font=fonts["large"])

    # Buttons: neutral by default, Accent for the main action.
    style.configure("TButton", background=c["field"], foreground=c["text"],
                    bordercolor=c["border"], darkcolor=c["field"], lightcolor=c["field"],
                    padding=(pad_x, pad_y), anchor="center", borderwidth=1, focusthickness=0)
    style.map(
        "TButton",
        background=[("disabled", c["bg"]), ("pressed", c["pressed"]), ("active", c["hover"])],
        darkcolor=[("pressed", c["pressed"]), ("active", c["hover"])],
        lightcolor=[("pressed", c["pressed"]), ("active", c["hover"])],
        bordercolor=[("focus", c["accent"])],
    )
    style.configure("Accent.TButton", background=c["accent"], foreground=c["accent_text"],
                    bordercolor=c["accent"], darkcolor=c["accent"], lightcolor=c["accent"])
    style.map(
        "Accent.TButton",
        background=[("pressed", c["accent_pressed"]), ("active", c["accent_hover"])],
        darkcolor=[("pressed", c["accent_pressed"]), ("active", c["accent_hover"])],
        lightcolor=[("pressed", c["accent_pressed"]), ("active", c["accent_hover"])],
        bordercolor=[("focus", c["accent_text"])],
        foreground=[("disabled", c["disabled"])],
    )
    # Muted state of the mute toggle: red, so it reads at a glance.
    style.configure("Danger.TButton", background=c["error"], foreground="#ffffff",
                    bordercolor=c["error"], darkcolor=c["error"], lightcolor=c["error"])
    style.map("Danger.TButton", background=[("active", c["error"])])
    style.configure("Link.TButton", background=c["bg"], foreground=c["muted"],
                    bordercolor=c["bg"], darkcolor=c["bg"], lightcolor=c["bg"],
                    padding=(round(6 * s), pad_y))
    style.map("Link.TButton", foreground=[("active", c["accent"])],
              background=[("active", c["bg"])], bordercolor=[("focus", c["bg"])])

    # Text fields and drop-downs.
    field = dict(fieldbackground=c["field"], foreground=c["text"], bordercolor=c["border"],
                 lightcolor=c["field"], darkcolor=c["field"], insertcolor=c["text"],
                 padding=(round(6 * s), round(4 * s)))
    for name in ("TEntry", "TSpinbox", "TCombobox"):
        style.configure(name, **field)
        style.map(
            name,
            bordercolor=[("focus", c["accent"]), ("hover", c["muted"])],
            lightcolor=[("focus", c["field"])],
            fieldbackground=[("disabled", c["bg"]), ("readonly", c["field"])],
            foreground=[("disabled", c["disabled"])],
            selectbackground=[("readonly", c["field"])],
            selectforeground=[("readonly", c["text"])],
        )
    style.configure("TCombobox", arrowcolor=c["muted"], background=c["field"],
                    arrowsize=round(12 * s))
    style.map("TCombobox", background=[("active", c["hover"])],
              arrowcolor=[("active", c["text"]), ("disabled", c["disabled"])])
    style.configure("TSpinbox", arrowcolor=c["muted"], background=c["field"],
                    arrowsize=round(10 * s))
    # The drop-down list is a plain Tk listbox: color it through the option db.
    root.option_add("*TCombobox*Listbox.background", c["field"])
    root.option_add("*TCombobox*Listbox.foreground", c["text"])
    root.option_add("*TCombobox*Listbox.selectBackground", c["accent"])
    root.option_add("*TCombobox*Listbox.selectForeground", c["accent_text"])
    root.option_add("*TCombobox*Listbox.borderWidth", 0)
    root.option_add("*TCombobox*Listbox.font", fonts["body"])
    root.option_add("*Menu.background", c["surface"])
    root.option_add("*Menu.foreground", c["text"])
    root.option_add("*Menu.activeBackground", c["accent"])
    root.option_add("*Menu.activeForeground", c["accent_text"])

    # Check boxes.
    style.configure("TCheckbutton", background=c["bg"], foreground=c["text"],
                    indicatorbackground=c["field"], indicatorforeground=c["accent_text"],
                    indicatormargin=(0, 0, round(6 * s), 0), indicatorsize=round(14 * s),
                    upperbordercolor=c["border"], lowerbordercolor=c["border"],
                    focuscolor=c["bg"])
    style.map(
        "TCheckbutton",
        background=[("active", c["bg"])],
        indicatorbackground=[("disabled", c["bg"]), ("selected", c["accent"]),
                             ("active", c["hover"])],
        upperbordercolor=[("selected", c["accent"])],
        lowerbordercolor=[("selected", c["accent"])],
    )

    # Sliders: a thin rounded track with a round knob, drawn as images
    # (clam's own slider is a square box).
    style.configure("Horizontal.TScale", background=c["accent"], troughcolor=c["border"],
                    bordercolor=c["border"], lightcolor=c["accent"], darkcolor=c["accent"],
                    gripcount=0)
    if _slider_elements(root, style, s):
        style.configure("Horizontal.TScale", background=c["bg"])
    # Scroll bars without arrow buttons: a thumb in a trough.
    for orient, sticky in (("Vertical", "ns"), ("Horizontal", "ew")):
        name = f"{orient}.TScrollbar"
        style.layout(name, [(f"{orient}.Scrollbar.trough", {
            "sticky": sticky,
            "children": [(f"{orient}.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})],
        })])
        style.configure(name, background=c["border"], troughcolor=c["surface"],
                        bordercolor=c["surface"], lightcolor=c["border"],
                        darkcolor=c["border"], gripcount=0, arrowsize=round(10 * s))
        style.map(name, background=[("active", c["muted"])],
                  lightcolor=[("active", c["muted"])], darkcolor=[("active", c["muted"])])

    # Tabs (Options window).
    style.configure("TNotebook", background=c["bg"], bordercolor=c["border"],
                    tabmargins=(0, 0, 0, 0), lightcolor=c["bg"], darkcolor=c["bg"])
    style.configure("TNotebook.Tab", background=c["bg"], foreground=c["muted"],
                    bordercolor=c["bg"], lightcolor=c["bg"], darkcolor=c["bg"],
                    padding=(round(14 * s), round(7 * s)))
    style.map(
        "TNotebook.Tab",
        background=[("selected", c["surface"]), ("active", c["hover"])],
        foreground=[("selected", c["text"]), ("active", c["text"])],
        bordercolor=[("selected", c["border"])],
        lightcolor=[("selected", c["accent"])],
    )
    style.configure("Card.TNotebook", background=c["bg"])

    style.configure("TSeparator", background=c["border"])

    # Group boxes, tables and progress bars (Downloads window).
    style.configure("TLabelframe", background=c["bg"], bordercolor=c["border"],
                    lightcolor=c["bg"], darkcolor=c["bg"], relief="solid", borderwidth=1)
    style.configure("TLabelframe.Label", background=c["bg"], foreground=c["muted"],
                    font=fonts["bold"])
    style.configure("Treeview", background=c["surface"], fieldbackground=c["surface"],
                    foreground=c["text"], bordercolor=c["border"], lightcolor=c["surface"],
                    darkcolor=c["surface"], rowheight=round(24 * s))
    style.map("Treeview", background=[("selected", c["accent"])],
              foreground=[("selected", c["accent_text"]), ("disabled", c["disabled"])])
    style.configure("Treeview.Heading", background=c["bg"], foreground=c["muted"],
                    bordercolor=c["border"], lightcolor=c["bg"], darkcolor=c["bg"],
                    relief="flat", font=fonts["small"], padding=(round(6 * s), round(4 * s)))
    style.map("Treeview.Heading", background=[("active", c["hover"])])
    style.configure("Horizontal.TProgressbar", background=c["accent"], troughcolor=c["border"],
                    bordercolor=c["border"], lightcolor=c["accent"], darkcolor=c["accent"],
                    thickness=round(6 * s))
    return fonts


_images: dict[str, object] = {}  # Tk drops images that Python stops referencing


def _slider_elements(root: tk.Misc, style: ttk.Style, s: float) -> bool:
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return False  # keep clam's square slider
    c = _palette
    ss = 4  # draw large, shrink: smooth edges
    knob = round(16 * s)
    track_h = round(4 * s)

    def rounded(w: int, h: int, fill: str) -> Image.Image:
        img = Image.new("RGBA", (w * ss, h * ss), (0, 0, 0, 0))
        ImageDraw.Draw(img).rounded_rectangle(
            (0, 0, w * ss - 1, h * ss - 1), radius=h * ss // 2, fill=fill)
        return img.resize((w, h), Image.LANCZOS)

    def circle(fill: str, ring: str) -> Image.Image:
        img = Image.new("RGBA", (knob * ss, knob * ss), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse((0, 0, knob * ss - 1, knob * ss - 1), fill=ring)
        inset = round(2 * s) * ss
        d.ellipse((inset, inset, knob * ss - 1 - inset, knob * ss - 1 - inset), fill=fill)
        return img.resize((knob, knob), Image.LANCZOS)

    # A track image as tall as the knob, with the bar centred in it.
    track = Image.new("RGBA", (knob * 2, knob), (0, 0, 0, 0))
    track.alpha_composite(rounded(knob * 2, track_h, c["border"]), (0, (knob - track_h) // 2))
    tag = _mode
    imgs = {
        "track": track,
        "knob": circle(c["accent"], c["accent"]),
        "knob_active": circle(c["accent_hover"], c["accent_hover"]),
        "knob_pressed": circle(c["surface"], c["accent_pressed"]),
    }
    box = round(16 * s)

    def checkbox(fill: str, edge: str, tick: bool) -> Image.Image:
        size = box * ss
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((0, 0, size - 1, size - 1), radius=size // 5, fill=edge)
        w = max(ss, round(1.5 * s * ss))
        if not tick:
            d.rounded_rectangle((w, w, size - 1 - w, size - 1 - w), radius=size // 6, fill=fill)
        else:
            d.line([(size * 0.24, size * 0.52), (size * 0.42, size * 0.70), (size * 0.76, size * 0.32)],
                   fill=c["accent_text"], width=round(size * 0.13), joint="curve")
        return img.resize((box, box), Image.LANCZOS)

    imgs.update({
        "check_off": checkbox(c["field"], c["muted"], False),
        "check_hover": checkbox(c["hover"], c["accent"], False),
        "check_on": checkbox(c["accent"], c["accent"], True),
        "check_disabled": checkbox(c["bg"], c["disabled"], False),
        "check_on_disabled": checkbox(c["disabled"], c["disabled"], True),
    })
    for key, img in imgs.items():
        # Tk reads PNG itself, so this needs no PIL.ImageTk (some Linux
        # distributions package that separately).
        buf = io.BytesIO()
        img.save(buf, "PNG")
        _images[f"{tag}-{key}"] = tk.PhotoImage(
            master=root, data=base64.b64encode(buf.getvalue()).decode("ascii"))
    check_el = f"{THEME_NAME}-{tag}.Checkbutton.indicator"
    trough_el = f"{THEME_NAME}-{tag}.Horizontal.Scale.trough"
    slider_el = f"{THEME_NAME}-{tag}.Horizontal.Scale.slider"
    if trough_el not in style.element_names():
        style.element_create(trough_el, "image", _images[f"{tag}-track"],
                             border=(knob // 2, 0), sticky="ew")
        style.element_create(
            slider_el, "image", _images[f"{tag}-knob"],
            ("pressed", _images[f"{tag}-knob_pressed"]),
            ("active", _images[f"{tag}-knob_active"]),
        )
    if check_el not in style.element_names():
        style.element_create(
            check_el, "image", _images[f"{tag}-check_off"],
            ("disabled", "selected", _images[f"{tag}-check_on_disabled"]),
            ("disabled", _images[f"{tag}-check_disabled"]),
            ("selected", _images[f"{tag}-check_on"]),
            ("active", _images[f"{tag}-check_hover"]),
        )
    style.layout("TCheckbutton", [("Checkbutton.padding", {"sticky": "nswe", "children": [
        (check_el, {"side": "left", "sticky": ""}),
        ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [
            ("Checkbutton.label", {"sticky": "nswe"})]}),
    ]})])
    style.configure("TCheckbutton", padding=(0, 2, round(6 * s), 2))
    style.layout("Horizontal.TScale", [(trough_el, {
        "sticky": "ew",
        "children": [(slider_el, {"side": "left", "sticky": ""})],
    })])
    return True


def style_text(widget: tk.Text, fonts: dict[str, tkfont.Font]) -> None:
    """Colors for a classic tk.Text (the log), which ttk themes do not reach."""
    c = _palette
    widget.configure(
        background=c["surface"], foreground=c["text"], insertbackground=c["text"],
        selectbackground=c["select"], selectforeground=c["text"],
        highlightthickness=0, borderwidth=0, relief="flat",
        font=fonts["mono"], padx=8, pady=6,
    )


def style_toplevel(win: tk.Misc) -> None:
    """Page color for a window, and a dark title bar on Windows 10/11."""
    win.configure(background=_palette["bg"])
    if os.name != "nt":
        return
    try:
        import ctypes

        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        value = ctypes.c_int(1 if _mode == "dark" else 0)
        # DWMWA_USE_IMMERSIVE_DARK_MODE: 20 on Windows 11 / 10 20H1+, 19 before.
        for attr in (20, 19):
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)
            ) == 0:
                break
    except (AttributeError, OSError, tk.TclError):
        pass
