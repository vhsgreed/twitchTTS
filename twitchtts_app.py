"""Standalone tray shell for the Twitch TTS Engine (Windows primary).

Runs the engine (``app.py``) on a thread of this same process and provides:

* a system tray icon whose color reflects engine state
  (green = ok, red = error, grey = offline) with an
  Open / Mute / About / Exit menu;
* a simple native window (mute, skip, voice, volume, now playing, log);
* minimize-to-tray: closing the window keeps the engine running.

One process holds the window, the tray icon and the engine, so there is
one Python interpreter in memory instead of two. ``--engine`` runs only the
engine, with no window (headless use and the release smoke test).
"""

from __future__ import annotations

import importlib.util
import json
import os
import queue
import signal
import sys
import tempfile
import threading
import time
import tkinter as tk
import traceback
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from tkinter import messagebox, ttk

import azure_engine
import espeak_engine
import kitten_engine
import packs
import piper_engine
import pocket_engine
import twitch_events
import ui_theme
from config import get_config_path, load_config, save_config
from downloads_window import DownloadsWindow
from engine_host import EngineHost

VERSION = "0.6.0"
# Main window title. The Windows single-instance guard finds the running
# window by this exact string, so keep both uses on this constant.
WINDOW_TITLE = f"Twitch TTS Engine v{VERSION}"

# The log pane is a tk.Text: it keeps every line forever. Every spoken message
# logs a line, so an untrimmed pane grows without bound over a long stream.
LOG_LINES_KEPT = 500

def _piper_installed() -> bool:
    try:
        return importlib.util.find_spec("piper_tts") is not None
    except (ImportError, ValueError):
        return False


# Local engines first, as in the engine's TTS_MODES. Filled by
# refresh_mode_labels(), again whenever an engine has been downloaded.
MODE_LABELS: dict[str, str] = {}
MODE_KEYS: dict[str, str] = {}


def refresh_mode_labels() -> None:
    labels = {}
    if _piper_installed():
        labels["Piper (offline)"] = "piper"
    if os.name == "nt":
        # Windows SAPI voices exist only on Windows; hide on other OSes.
        labels["System (offline)"] = "system"
    if espeak_engine.available():
        labels["eSpeak NG (offline, light)"] = "espeak"
    if kitten_engine.available():
        labels["Kitten (offline)"] = "kitten"
    if pocket_engine.available():
        labels["Pocket (offline, larger)"] = "pocket"
    labels["Neural (edge-tts)"] = "edge"
    labels["Azure Speech (your key)"] = "azure"
    MODE_LABELS.clear()
    MODE_LABELS.update(labels)
    MODE_KEYS.clear()
    MODE_KEYS.update({key: label for label, key in labels.items()})


refresh_mode_labels()
# Next to the executable when frozen (PyInstaller), next to this file otherwise.
BASE_DIR = os.path.dirname(
    os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__)
)

COLORS = {
    "ok": (46, 160, 67),
    "starting": (210, 160, 30),
    "error": (200, 50, 50),
    "offline": (140, 140, 140),
}


def _read_config() -> dict:
    # Resolve via config.py: repo dir for source runs, %APPDATA%\TwitchTTS
    # for the frozen exe. Reading next to the exe silently ignored the
    # persisted settings on frozen builds (config lives in app data).
    try:
        with open(get_config_path(), encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


class TwitchTTSShell:
    def __init__(self) -> None:
        self.engine = EngineHost(log=self._engine_output)
        self.state = "offline"
        self.muted = False
        self.close_to_tray = True
        self.log_queue: queue.Queue[str] = queue.Queue()
        self._tk_calls: queue.Queue = queue.Queue()
        self.port = 8080
        self.stream_port = 8081
        self._stop = threading.Event()
        self._voice_by_label: dict[str, str] = {}
        self._setup_checked = False
        self._downloads: DownloadsWindow | None = None

        self._build_window()
        self._show_thread_crashes()
        self._build_tray()
        self._start_engine()
        threading.Thread(target=self._poll_status, daemon=True).start()
        threading.Thread(target=self._sse_reader, daemon=True).start()
        self.root.after(100, self._drain_log_queue)

    # ------------------------------------------------------------------ tray
    def _build_tray(self) -> None:
        if sys.platform.startswith("linux"):
            # pystray's xorg fallback cannot show menus. AppIndicator (GNOME,
            # KDE) and GTK StatusIcon can; StatusIcon needs GTK on X11, so
            # pin GDK to XWayland before pystray imports Gtk.
            os.environ.setdefault("GDK_BACKEND", "x11")
            if "PYSTRAY_BACKEND" not in os.environ:
                # GTK StatusIcon matches Windows: left click opens the window,
                # right click shows the menu. AppIndicator only has a menu.
                for backend in ("gtk", "appindicator"):
                    if _pystray_backend_ok(backend):
                        os.environ["PYSTRAY_BACKEND"] = backend
                        break
        import pystray  # GUI dep; only needed in shell mode (not --engine)

        def on_tk(fn):
            # pystray calls back on its own thread; Tk is single-threaded.
            return lambda icon=None, item=None: self.root.after(0, fn)

        menu = pystray.Menu(
            pystray.MenuItem("Open", on_tk(self.open_window), default=True),
            pystray.MenuItem("Mute", on_tk(self.toggle_mute), checked=lambda item: self.muted),
            pystray.MenuItem("About", on_tk(self.about)),
            pystray.MenuItem("Exit", on_tk(self.exit_app)),
        )
        self.tray = pystray.Icon(
            "twitchtts", self._tray_image("offline"), "Twitch TTS Engine", menu
        )
        threading.Thread(target=self.tray.run, daemon=True).start()

    def _tray_image(self, state: str, muted: bool = False) -> Image.Image:
        from PIL import Image, ImageDraw

        color = COLORS.get(state, COLORS["offline"])
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse((4, 4, 60, 60), fill=color, outline=(30, 30, 30), width=3)
        d.polygon([(24, 25), (34, 25), (46, 15), (46, 49), (34, 39), (24, 39)], fill=(255, 255, 255))
        if muted:
            d.line((12, 12, 52, 52), fill=(220, 40, 40), width=7)
        return img

    def _refresh_tray(self) -> None:
        suffix = " - muted" if self.muted else ""
        self.tray.icon = self._tray_image(self.state, self.muted)
        self.tray.title = f"Twitch TTS Engine - {self.state}{suffix}"
        self.tray.update_menu()

    def _set_state(self, state: str) -> None:
        if state != self.state:
            self.state = state
            self._refresh_tray()

    # ---------------------------------------------------------------- window
    def _build_window(self) -> None:
        # className sets the X11 WM_CLASS (Tk normalises it to "Twitchtts");
        # the Linux .desktop launcher's StartupWMClass must match it so the
        # dock groups the window under the launcher icon.
        ui_theme.enable_hidpi()
        self.root = tk.Tk(className="twitchtts")
        self.root.title(WINDOW_TITLE)
        self.fonts = ui_theme.apply(self.root, _read_config().get("ui_theme", "auto"))
        ui_theme.style_toplevel(self.root)
        try:
            from PIL import ImageTk

            self._window_icon = ImageTk.PhotoImage(self._tray_image("ok"))
            self.root.iconphoto(True, self._window_icon)
        except Exception:
            pass  # cosmetic only
        # Final size is set after the widgets exist (see _fit_window).
        self.root.protocol("WM_DELETE_WINDOW", self.hide_window)

        s = ui_theme.scale(self.root)
        gap = round(12 * s)
        small = round(6 * s)
        frame = ttk.Frame(self.root, padding=(gap, gap, gap, small))
        frame.pack(fill="both", expand=True)

        # Header: app name left, engine status right.
        header = ttk.Frame(frame)
        header.pack(fill="x")
        ttk.Label(header, text="Twitch TTS", style="Title.TLabel").pack(side="left")
        self.status_label = ttk.Label(header, text="● offline", style="Status.TLabel")
        self.status_label.pack(side="right")

        # Now playing card.
        card = ttk.Frame(frame, style="Card.TFrame", padding=(gap, round(10 * s)))
        card.pack(fill="x", pady=(gap, 0))
        top = ttk.Frame(card, style="CardInner.TFrame")
        top.pack(fill="x")
        ttk.Label(top, text="NOW PLAYING", style="Caption.TLabel").pack(side="left")
        self.queue_label = ttk.Label(top, text="", style="CardMuted.TLabel")
        self.queue_label.pack(side="right")
        self.now_label = ttk.Label(
            card, text="Waiting for chat…", style="NowPlaying.TLabel",
            wraplength=round(460 * s), justify="left",
        )
        self.now_label.pack(anchor="w", fill="x", pady=(round(4 * s), 0))
        card.bind("<Configure>", lambda e: self.now_label.config(wraplength=max(200, e.width - 2 * gap)))

        # Playback: mute and skip, then volume.
        playback = ttk.Frame(frame)
        playback.pack(fill="x", pady=(gap, 0))
        self.mute_btn = ttk.Button(playback, text="Mute", command=self.toggle_mute,
                                   style="Accent.TButton", width=8)
        self.mute_btn.pack(side="left")
        ttk.Button(playback, text="Skip", command=self.skip, width=8).pack(side="left", padx=(small, 0))
        self.volume_label = ttk.Label(playback, text="80%", width=4, anchor="e")
        self.volume_label.pack(side="right")
        self.volume_var = tk.DoubleVar(value=80)
        self.volume_scale = ttk.Scale(
            playback,
            from_=0,
            to=100,
            orient="horizontal",
            variable=self.volume_var,
            command=self._volume_drag,
        )
        self.volume_scale.pack(side="right", fill="x", expand=True, padx=(gap, small))
        ttk.Label(playback, text="Volume", style="Muted.TLabel").pack(side="right", padx=(gap * 2, 0))

        # Engine and voice. Voice comes after Engine: its list depends on it.
        picker = ttk.Frame(frame)
        picker.pack(fill="x", pady=(gap, 0))
        picker.columnconfigure(1, weight=1)
        ttk.Label(picker, text="Engine", style="Muted.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(picker, text="Voice", style="Muted.TLabel").grid(
            row=0, column=1, sticky="w", padx=(gap, 0))
        self.mode_var = tk.StringVar()
        self.mode_box = ttk.Combobox(
            picker,
            textvariable=self.mode_var,
            state="readonly",
            width=22,
            values=list(MODE_LABELS.keys()),
        )
        self.mode_box.grid(row=1, column=0, sticky="w", pady=(2, 0))
        self.mode_var.set(next(iter(MODE_LABELS)))
        if len(MODE_LABELS) < 2:
            # Only one engine on this OS: a one-item dropdown renders as an
            # empty collapsed popdown on Linux Tk, so show it read-only.
            self.mode_box.config(state="disabled")
        self.mode_box.bind("<<ComboboxSelected>>", self._mode_selected)

        self.voice_var = tk.StringVar()
        self.voice_box = ttk.Combobox(
            picker, textvariable=self.voice_var, state="readonly", width=28
        )
        self.voice_box.grid(row=1, column=1, sticky="ew", padx=(gap, 0), pady=(2, 0))
        self.voice_box.bind("<<ComboboxSelected>>", self._voice_selected)

        # Activity log card.
        ttk.Label(frame, text="Activity", style="Muted.TLabel").pack(anchor="w", pady=(gap, 2))
        log_frame = ttk.Frame(frame, style="Card.TFrame", padding=1)
        log_frame.pack(fill="both", expand=True)
        self.log_text = tk.Text(log_frame, height=8, state="disabled", wrap="word")
        ui_theme.style_text(self.log_text, self.fonts)
        self.log_text.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(log_frame, command=self.log_text.yview)
        scroll.pack(side="right", fill="y")
        self.log_text.config(yscrollcommand=scroll.set)

        bottom = ttk.Frame(frame)
        bottom.pack(fill="x", pady=(small, 0))
        ttk.Button(bottom, text="About", command=self.about, style="Link.TButton").pack(side="left")
        ttk.Button(bottom, text="Options…", command=self._open_options).pack(side="right")
        ttk.Button(bottom, text="Downloads…", command=self._open_downloads).pack(
            side="right", padx=(0, small)
        )
        self._fit_window()

    def _fit_window(self) -> None:
        """Size the window to its widgets instead of a fixed size.

        Linux Tk fonts are wider than Segoe UI on Windows, so a fixed width
        clipped the volume slider and the engine dropdown there.
        """
        self.root.update_idletasks()
        s = ui_theme.scale(self.root)
        width = max(round(600 * s), self.root.winfo_reqwidth() + 24)  # a little slack
        height = max(round(520 * s), self.root.winfo_reqheight())
        self.root.geometry(f"{width}x{height}")
        self.root.minsize(width, round(420 * s))

    def hide_window(self) -> None:
        self.root.withdraw()

    def open_window(self, icon=None, item=None) -> None:
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _log(self, line: str) -> None:
        self.log_text.config(state="normal")
        self.log_text.insert("end", line + "\n")
        # Trim from the top so the widget holds a bounded amount of text.
        lines = int(self.log_text.index("end-1c").split(".")[0]) - 1
        if lines > LOG_LINES_KEPT:
            self.log_text.delete("1.0", f"{lines - LOG_LINES_KEPT + 1}.0")
        self.log_text.see("end")
        self.log_text.config(state="disabled")

    def _drain_log_queue(self) -> None:
        while True:
            try:
                self._log(self.log_queue.get_nowait())
            except queue.Empty:
                break
        while True:
            try:
                fn, args = self._tk_calls.get_nowait()
            except queue.Empty:
                break
            fn(*args)
        self.root.after(100, self._drain_log_queue)

    def _on_tk(self, fn, *args) -> None:
        """Run ``fn`` on the Tk thread soon; safe from any thread.

        ``root.after`` from another thread silently does nothing with Tcl/Tk
        9 (Python 3.14's Windows build ships it).
        """
        self._tk_calls.put((fn, args))

    # ---------------------------------------------------------------- engine
    def _start_engine(self) -> None:
        self._log("Starting engine...")
        try:
            load_config()  # first run: create config.json from the example
        except (OSError, ValueError):
            pass
        cfg = _read_config()
        if not self._setup_checked:
            self._setup_checked = True
            self._check_setup(cfg)
        self._refresh_engine_list()
        self.engine.start()
        self.port = int(cfg.get("http_port", 8080))
        self.stream_port = int(cfg.get("stream_port", 8081))
        self.close_to_tray = bool(cfg.get("close_to_tray", True))
        self._apply_close_behavior()
        threading.Thread(target=self._load_voices, kwargs={"retries": 45}, daemon=True).start()

    # ------------------------------------------------------------- downloads
    def _check_setup(self, cfg: dict) -> None:
        """First launch: ask which voices to download. Later: refresh packs."""
        if not cfg.get("setup_done"):
            # The engine leaves the default Piper voice to the user's choice.
            os.environ[packs.SETUP_PENDING_ENV] = "1"
            self.root.after(300, lambda: self._open_downloads(first_run=True))
            return
        wanted = packs.wanted_updates()
        if wanted:
            self._log("Downloading this version's engines (" + ", ".join(wanted) + ")...")
            packs.install_in_background(
                wanted, log=self.log_queue.put,
                done=lambda failed: self._on_tk(self._packs_updated, failed),
            )

    def _refresh_engine_list(self) -> None:
        """Engines can appear (downloaded) or go (deleted) while running."""
        refresh_mode_labels()
        self.mode_box.config(
            values=list(MODE_LABELS), state="readonly" if len(MODE_LABELS) > 1 else "disabled"
        )

    def _packs_updated(self, failed: list[str]) -> None:
        if failed:
            self._log("Some engines could not be updated; open Downloads... to retry.")
        self._restart_engine()

    def _open_downloads(self, first_run: bool = False, parent: tk.Misc | None = None) -> None:
        if self._downloads is not None and self._downloads.exists():
            self._downloads.win.lift()
            return
        self.root.deiconify()  # dialogs need a viewable parent (tray-only case)
        cfg = _read_config()
        self._downloads = DownloadsWindow(
            self.root,
            parent=parent,
            first_run=first_run,
            piper_voice=str(cfg.get("piper_voice") or piper_engine.DEFAULT_VOICE),
            log=self.log_queue.put,
            on_finished=lambda result: self._downloads_finished(result, first_run),
        )

    def _downloads_finished(self, result: dict, first_run: bool) -> None:
        if result.get("closed"):
            self._log("Voice setup closed; it opens again next launch.")
            return
        os.environ.pop(packs.SETUP_PENDING_ENV, None)
        try:
            cfg = load_config()
        except (OSError, ValueError):
            cfg = {}
        cfg["setup_done"] = True
        voice = result.get("voice")
        if voice and piper_engine.available():
            cfg["piper_voice"] = voice
            if first_run and not result.get("skipped"):
                cfg["tts_mode"] = "piper"
        try:
            save_config(cfg)
        except OSError as exc:
            self._log(f"Could not save config: {exc}")
        self._refresh_engine_list()
        if result.get("changed") or (first_run and not result.get("skipped")):
            self._restart_engine()

    def _apply_close_behavior(self) -> None:
        """Close button minimizes to tray or exits the whole app, per config."""
        if self.close_to_tray:
            self.root.protocol("WM_DELETE_WINDOW", self.hide_window)
        else:
            self.root.protocol("WM_DELETE_WINDOW", self.exit_app)

    def _engine_output(self, line: str) -> None:
        """Engine messages that do not arrive over SSE (crash tracebacks)."""
        self.log_queue.put(line)

    def _show_thread_crashes(self) -> None:
        """Show uncaught errors from engine threads in the log pane.

        The engine used to be a child process whose stderr fed this pane;
        in one process its threads' tracebacks would only reach a terminal
        (and nowhere at all in the windowed exe).
        """
        previous = threading.excepthook

        def hook(args) -> None:
            if args.exc_type is not SystemExit:
                name = args.thread.name if args.thread is not None else "?"
                self.log_queue.put(f"[error in thread {name}]")
                for line in traceback.format_exception(
                    args.exc_type, args.exc_value, args.exc_traceback
                ):
                    for part in line.rstrip().splitlines():
                        self.log_queue.put(part)
            previous(args)

        threading.excepthook = hook

    def _api(self, path: str, timeout: float = 4.0) -> dict | None:
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}{path}", timeout=timeout
            ) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (OSError, urllib.error.URLError, json.JSONDecodeError):
            return None

    def _post(self, path: str, payload: dict) -> None:
        data = json.dumps(payload).encode("utf-8")
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{self.port}{path}", data=data,
                headers={"Content-Type": "application/json"}, method="POST",
            )
            urllib.request.urlopen(req, timeout=4.0).read()
        except (OSError, urllib.error.URLError):
            pass

    def _post_json(self, path: str, payload: dict, timeout: float = 25.0) -> dict | None:
        data = json.dumps(payload).encode("utf-8")
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{self.port}{path}", data=data,
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (OSError, urllib.error.URLError, json.JSONDecodeError):
            return None

    # ------------------------------------------------------------- statusing
    def _poll_status(self) -> None:
        while not self._stop.is_set():
            if not self.engine.running:
                state = "offline"
            else:
                status = self._api("/api/status")
                # No answer while the engine thread is alive: still booting.
                state = "starting" if status is None else status.get("status", "error")
            self._set_state(state)
            self._on_tk(self._show_status, state)
            self._stop.wait(2.0)

    def _show_status(self, state: str) -> None:
        text = {
            "ok": "● engine running",
            "starting": "● starting…",
            "error": "● error, see activity",
        }.get(state, "● offline")
        color = {"ok": "ok", "starting": "warn", "error": "error"}.get(state, "offline")
        self.status_label.config(text=text, foreground=ui_theme.colors()[color])

    def _show_muted(self) -> None:
        self.mute_btn.config(
            text="Unmute" if self.muted else "Mute",
            style="Danger.TButton" if self.muted else "Accent.TButton",
        )

    def _sse_reader(self) -> None:
        url = f"http://127.0.0.1:{self.stream_port}/"
        while not self._stop.is_set():
            try:
                req = urllib.request.Request(url)
                with urllib.request.urlopen(req, timeout=15.0) as resp:
                    for raw in resp:
                        line = raw.decode("utf-8", "replace").strip()
                        if not line.startswith("data:"):
                            continue
                        try:
                            evt = json.loads(line[5:].strip())
                        except json.JSONDecodeError:
                            continue
                        self._handle_event(evt)
            except (OSError, urllib.error.URLError):
                self._stop.wait(3.0)

    def _handle_event(self, evt: dict) -> None:
        etype = evt.get("type")
        if etype == "log":
            self.log_queue.put(f"[{evt.get('time', '')}] {evt.get('message', '')}")
        elif etype == "voice":
            voice = evt.get("voice")
            mode = evt.get("mode")
            if mode:
                self.root.after(0, lambda m=mode: self._set_mode_var(m))
                # Reload the list for this engine; it preselects the voice.
                threading.Thread(target=self._load_voices, daemon=True).start()
            elif voice:
                self.root.after(0, lambda v=voice: self._select_voice(v))
        elif etype == "voices":
            voices = evt.get("voices") or []
            if voices:
                threading.Thread(target=self._apply_voices, args=(voices,), daemon=True).start()
        elif etype == "now_playing":
            self.root.after(0, lambda: self.now_label.config(text=f"{evt.get('user', '')}: {evt.get('text', '')}"))
        elif etype == "control":
            self.root.after(0, self._apply_control_event, evt)

    def _apply_control_event(self, evt: dict) -> None:
        if "queue" in evt:
            n = int(evt["queue"] or 0)
            self.queue_label.config(text=f"{n} in queue" if n else "")
        if "volume" in evt:
            self.volume_var.set(int(float(evt["volume"]) * 100))
            self.volume_label.config(text=f"{int(float(evt['volume']) * 100)}%")
        if "muted" in evt:
            self.muted = bool(evt["muted"])
            self._show_muted()
            self._refresh_tray()

    # -------------------------------------------------------------- controls
    def toggle_mute(self, icon=None, item=None) -> None:
        # Ask the engine to flip state; update locally optimistically and let
        # the SSE control events re-sync if the request failed.
        self._post("/api/control", {"action": "toggle_mute"})
        self.muted = not self.muted
        self._show_muted()
        self._refresh_tray()

    def skip(self) -> None:
        self._post("/api/control", {"action": "skip"})

    def _voice_selected(self, _event=None) -> None:
        # The combobox shows labels like "en-US-JennyNeural (Female, en-US)";
        # the engine expects the ShortName.
        label = self.voice_var.get()
        voice = self._voice_by_label.get(label, label)
        self._post("/api/voice", {"voice": voice})

    def _set_mode_var(self, key: str) -> None:
        self.mode_var.set(MODE_KEYS.get(key, "Neural (edge-tts)"))

    def _mode_selected(self, _event=None) -> None:
        key = MODE_LABELS.get(self.mode_var.get(), "edge")
        if key == "azure" and not azure_engine.configured():
            messagebox.showinfo(
                "Azure Speech",
                "Azure Speech needs the key of your own Speech resource.\n\n"
                "Open Options > Voice, pick Azure Speech there, and paste the key and region.",
                parent=self.root,
            )
            threading.Thread(target=self._load_voices, daemon=True).start()  # shows the old engine again
            return
        self._post("/api/voice", {"mode": key})
        # The engine's "voice" event reloads the matching voice list; this
        # covers an engine too old to send one.
        threading.Thread(target=self._load_voices, daemon=True).start()

    def _volume_drag(self, _value=None) -> None:
        self.volume_label.config(text=f"{int(self.volume_var.get())}%")

    def _volume_released(self, _event=None) -> None:
        self._post("/api/control", {"action": "volume", "value": self.volume_var.get() / 100.0})

    def _load_voices(self, retries: int = 0) -> None:
        data = self._api("/api/voices")
        # The engine takes a while to come up (emote + voice lists load
        # first); the startup call retries until the API answers.
        while not data and retries > 0 and not self._stop.is_set():
            retries -= 1
            self._stop.wait(2.0)
            data = self._api("/api/voices")
        if not data:
            return
        self._apply_voices(data)

    def _apply_voices(self, data: list) -> None:
        options = []
        by_label: dict[str, str] = {}
        for v in data:
            if not isinstance(v, dict):
                continue
            # /api/voices returns {name, gender, locale, label}.
            name = v.get("name") or v.get("ShortName") or v.get("Name")
            if not name:
                continue
            label = v.get("label") or name
            by_label[label] = name
            options.append(label)
        self._voice_by_label = by_label
        self.root.after(0, lambda: self.voice_box.config(values=options))
        # Show the voice the active engine really uses (each engine keeps
        # its own voice, so this is never another engine's voice name).
        cfg = self._api("/api/config")
        if cfg:
            current = cfg.get("active_voice", cfg.get("tts_voice", ""))
            self.root.after(0, lambda c=current: self._select_voice(c))
            self.root.after(0, lambda m=cfg.get("tts_mode", "edge"): self._set_mode_var(m))

    def _select_voice(self, name: str) -> None:
        if not name:
            self.voice_var.set("(system default)")
            return
        for label, voice in self._voice_by_label.items():
            if voice == name:
                self.voice_var.set(label)
                return
        self.voice_var.set(name)

    def _restart_engine(self) -> None:
        """Stop the engine and start it again in place (picks up config)."""
        self._log("Restarting engine...")

        def work() -> None:
            if self.engine.stop():
                self._on_tk(self._start_engine)
            else:
                self.log_queue.put("[engine did not stop in time; restart skipped]")

        # Stopping waits for the engine to release its ports and audio
        # device; keep the window responsive meanwhile.
        threading.Thread(target=work, name="engine-restart", daemon=True).start()

    def _open_options(self) -> None:
        """Options window: edit config.json from the GUI instead of by hand."""
        self.root.deiconify()  # dialogs need a viewable parent (tray-only case)
        cfg = self._api("/api/config") or {}
        voices = self._api("/api/voices") or []

        win = tk.Toplevel(self.root)
        ui_theme.style_toplevel(win)
        win.title("Twitch TTS Options")
        win.resizable(False, False)
        win.transient(self.root)
        win.grab_set()

        outer = ttk.Frame(win, padding=12)
        outer.pack(fill="both", expand=True)
        notebook = ttk.Notebook(outer)
        notebook.pack(fill="both", expand=True)

        tab_rows: dict[tk.Widget, list] = {}

        def make_tab(title: str) -> ttk.Frame:
            tab = ttk.Frame(notebook, padding=10)
            notebook.add(tab, text=title)
            tab_rows[tab] = []
            return tab

        general_tab = make_tab("General")
        voice_tab = make_tab("Voice")
        chat_tab = make_tab("Chat reading")
        audio_tab = make_tab("Audio")
        alerts_tab = make_tab("Twitch alerts")

        def add_row(tab: tk.Widget, label: str, widget: tk.Widget, hint: tk.Widget | None = None) -> None:
            tab_rows[tab].append((label, widget, hint))

        def hint_label(parent: tk.Widget, text: str = "") -> ttk.Label:
            return ttk.Label(parent, text=text, style="Muted.TLabel")

        # ---- General
        channel_var = tk.StringVar(value=cfg.get("twitch_channel", ""))
        add_row(general_tab, "Twitch channel", ttk.Entry(general_tab, textvariable=channel_var, width=28))

        prefix_var = tk.StringVar(value=cfg.get("command_prefix", "!tts"))
        prefix_entry = ttk.Entry(general_tab, textvariable=prefix_var, width=28)
        require_prefix_var = tk.BooleanVar(value=bool(cfg.get("require_prefix", True)))

        def _toggle_prefix_entry() -> None:
            prefix_entry.config(state="normal" if require_prefix_var.get() else "disabled")

        require_prefix_var.trace_add("write", lambda *_: _toggle_prefix_entry())
        _toggle_prefix_entry()
        add_row(
            general_tab,
            "Require command prefix",
            ttk.Checkbutton(general_tab, variable=require_prefix_var, command=_toggle_prefix_entry),
        )
        add_row(general_tab, "Command prefix", prefix_entry)

        cooldown_var = tk.StringVar(value=str(cfg.get("cooldown_seconds", 3)))
        add_row(general_tab, "Cooldown (seconds)",
                ttk.Spinbox(general_tab, from_=0, to=120, textvariable=cooldown_var, width=8))

        maxchars_var = tk.StringVar(value=str(cfg.get("max_chars", 200)))
        add_row(general_tab, "Max message length",
                ttk.Spinbox(general_tab, from_=10, to=500, textvariable=maxchars_var, width=8))

        special_var = tk.StringVar(value=", ".join(cfg.get("special_users", [])))
        add_row(general_tab, "Special users (comma separated)",
                ttk.Entry(general_tab, textvariable=special_var, width=28))

        close_to_tray_var = tk.BooleanVar(value=bool(cfg.get("close_to_tray", True)))
        add_row(general_tab, "Close button minimizes to tray",
                ttk.Checkbutton(general_tab, variable=close_to_tray_var))

        theme_labels = {"Match system": "auto", "Light": "light", "Dark": "dark"}
        theme_keys = {v: k for k, v in theme_labels.items()}
        theme_var = tk.StringVar(value=theme_keys.get(str(cfg.get("ui_theme", "auto")), "Match system"))
        add_row(general_tab, "Appearance",
                ttk.Combobox(general_tab, textvariable=theme_var, state="readonly", width=16,
                             values=list(theme_labels)))

        web_ui_var = tk.BooleanVar(value=bool(cfg.get("web_ui", False)))
        add_row(
            general_tab,
            "Web interface in a browser",
            ttk.Checkbutton(general_tab, variable=web_ui_var),
            hint_label(general_tab, f"Off by default. When on: http://localhost:{self.port}/"),
        )

        # ---- Voice: engine first, then a voice from that engine's list.
        # Each engine keeps its own voice
        # (tts_voice / piper_voice / system_voice / espeak_voice / ...).
        voice_keys = {
            "edge": "tts_voice", "piper": "piper_voice",
            "system": "system_voice", "espeak": "espeak_voice",
            "kitten": "kitten_voice", "pocket": "pocket_voice", "azure": "azure_voice",
        }
        chosen = {mode: str(cfg.get(key) or "") for mode, key in voice_keys.items()}
        if not chosen["piper"]:
            chosen["piper"] = "en_US-joe-medium"
        if not chosen["espeak"]:
            chosen["espeak"] = espeak_engine.DEFAULT_VOICE
        for mode, engine in (("kitten", kitten_engine), ("pocket", pocket_engine), ("azure", azure_engine)):
            chosen[mode] = chosen[mode] or engine.DEFAULT_VOICE
        start_mode = cfg.get("tts_mode", "edge")
        engine_var = tk.StringVar(value=MODE_KEYS.get(start_mode, next(iter(MODE_LABELS))))
        engine_box = ttk.Combobox(
            voice_tab, textvariable=engine_var, state="readonly", width=28,
            values=list(MODE_LABELS.keys()),
        )
        add_row(voice_tab, "Engine", engine_box)

        # Azure only: the key and region of the user's own Speech resource.
        # They go straight to the engine, which checks them with Azure and
        # keeps the key in its own file; the key is never shown again.
        azure_state = dict(cfg.get("azure") or {})
        azure_key_var = tk.StringVar()
        azure_region_var = tk.StringVar(value=azure_state.get("region", ""))
        azure_key_entry = ttk.Entry(voice_tab, textvariable=azure_key_var, show="\u2022", width=36)
        azure_region_entry = ttk.Entry(voice_tab, textvariable=azure_region_var, width=28)
        azure_buttons = ttk.Frame(voice_tab)
        azure_status = hint_label(voice_tab)
        azure_status.config(wraplength=340, justify="left")
        add_row(voice_tab, "Azure key (KEY 1)", azure_key_entry)
        add_row(voice_tab, "Azure region", azure_region_entry,
                hint_label(voice_tab, "As on the resource's Keys page, for example swedencentral."))
        add_row(voice_tab, "", azure_buttons, azure_status)

        def show_azure_status(text: str = "") -> None:
            if not text:
                text = "Key saved on this PC." if azure_state.get("key_set") else "No key saved yet."
            azure_status.config(text=text)
            azure_remove.config(state="normal" if azure_state.get("key_set") else "disabled")

        def azure_request(payload: dict, waiting: str) -> None:
            azure_save.config(state="disabled")
            show_azure_status(waiting)

            def finish(reply: dict | None) -> None:
                if not win.winfo_exists():
                    return
                azure_save.config(state="normal")
                if reply is None:
                    show_azure_status("The engine did not answer. Try again when it is running.")
                    return
                azure_state.clear()
                azure_state.update(reply)
                if reply.get("error"):
                    show_azure_status(reply["error"])
                    return
                azure_key_var.set("")
                azure_region_var.set(reply.get("region", ""))
                voice_cache.pop("azure", None)
                if current_mode["key"] == "azure":
                    show_engine()
                show_azure_status(
                    f"The key works: {reply['voices']} voices. Pick one below and save."
                    if "voices" in reply else ""
                )

            def work() -> None:
                reply = self._post_json("/api/azure", payload, timeout=30.0)
                self._on_tk(lambda: finish(reply))

            threading.Thread(target=work, name="azure-key", daemon=True).start()

        azure_save = ttk.Button(
            azure_buttons, text="Check and save key",
            command=lambda: azure_request(
                {"action": "save", "key": azure_key_var.get().strip(), "region": azure_region_var.get().strip()},
                "Checking with Azure...",
            ),
        )
        azure_save.pack(side="left")
        azure_remove = ttk.Button(
            azure_buttons, text="Remove key",
            command=lambda: azure_request({"action": "remove"}, "Removing..."),
        )
        azure_remove.pack(side="left", padx=(8, 0))
        show_azure_status()

        # Piper only: pick a model size first, then a voice of that size.
        quality_var = tk.StringVar()
        quality_box = ttk.Combobox(voice_tab, textvariable=quality_var, state="readonly", width=28)
        add_row(voice_tab, "Voice quality", quality_box)
        quality_by_label: dict[str, str] = {}
        piper_catalog: list[dict] = []

        voice_var = tk.StringVar()
        voice_box = ttk.Combobox(voice_tab, textvariable=voice_var, state="readonly", width=36)
        by_label: dict[str, str] = {}
        voice_cache: dict[str, list] = {start_mode: voices}
        current_mode = {"key": None}
        voice_hint = hint_label(voice_tab)
        voice_hint.config(wraplength=340, justify="left")
        add_row(voice_tab, "Voice", voice_box, voice_hint)
        quality_names = {
            "x_low": "Extra low (smallest)", "low": "Low", "medium": "Medium", "high": "High (largest)",
        }

        def remember_voice() -> None:
            mode = current_mode["key"]
            if mode:
                text = voice_var.get().strip()
                chosen[mode] = by_label.get(text, "" if text == "(system default)" else text)

        def piper_hint() -> None:
            name = by_label.get(voice_var.get().strip(), voice_var.get().strip())
            entry = next((v for v in piper_catalog if v["name"] == name), None)
            if entry is None:
                text = "Type any Piper voice name to download it (e.g. en_GB-alba-medium)."
            elif entry.get("installed"):
                text = "Installed."
            else:
                size = f" ({entry['size_mb']} MB)" if entry.get("size_mb") else ""
                text = f"Downloads when you save{size}."
            voice_hint.config(text=text)

        def show_quality(_event=None) -> None:
            """Fill the voice list with the Piper voices of the chosen size."""
            quality = quality_by_label.get(quality_var.get(), "medium")
            by_label.clear()
            options = []
            for v in piper_catalog:
                if v["quality"] == quality:
                    by_label[v["label"]] = v["name"]
                    options.append(v["label"])
            voice_box.config(values=options, state="normal")
            want = chosen.get("piper", "")
            label = next((lb for lb, n in by_label.items() if n == want), None)
            if label is None and _event is not None and options:
                # Switched size: the same voice in that size, else one in the
                # same language, else the first.
                base = want.rsplit("-", 1)[0]
                lang = want.split("-", 1)[0]
                label = (
                    next((lb for lb, n in by_label.items() if n == f"{base}-{quality}"), None)
                    or next((lb for lb, n in by_label.items() if n.startswith(lang + "-")), None)
                    or options[0]
                )
            voice_var.set(label or want)
            piper_hint()

        def show_piper() -> None:
            if not piper_catalog:
                piper_catalog.extend(self._api("/api/piper/catalog", timeout=30.0) or [])
            counts = {q: 0 for q in quality_names}
            for v in piper_catalog:
                counts[v["quality"]] = counts.get(v["quality"], 0) + 1
            quality_by_label.clear()
            for q, title in quality_names.items():
                quality_by_label[f"{title} - {counts.get(q, 0)} voices"] = q
            quality_box.config(values=list(quality_by_label))
            want = chosen.get("piper", "")
            current = next((v["quality"] for v in piper_catalog if v["name"] == want), None)
            if current is None:
                current = next((q for q in quality_names if want.endswith("-" + q)), "medium")
            quality_var.set(next(lb for lb, q in quality_by_label.items() if q == current))
            show_quality()

        quality_box.bind("<<ComboboxSelected>>", show_quality)
        voice_box.bind(
            "<<ComboboxSelected>>",
            lambda _e: piper_hint() if current_mode["key"] == "piper" else None,
        )

        def show_engine(_event=None) -> None:
            remember_voice()
            mode = MODE_LABELS.get(engine_var.get(), "edge")
            current_mode["key"] = mode
            for only_for, widget in engine_rows:
                if mode == only_for:
                    widget.grid()
                else:
                    widget.grid_remove()
            if mode == "piper":
                show_piper()
                return
            if mode not in voice_cache and not (mode == "azure" and not azure_state.get("key_set")):
                voice_cache[mode] = self._api(f"/api/voices?mode={mode}", timeout=25.0) or []
            by_label.clear()
            options = []
            for v in voice_cache.get(mode, []):
                if not isinstance(v, dict) or not v.get("name"):
                    continue
                label = v.get("label") or v["name"]
                by_label[label] = v["name"]
                options.append(label)
            if mode == "system":
                options.insert(0, "(system default)")
            # Piper: type a name to download it. eSpeak: type a variant
            # such as en-us+f3 (female 3).
            editable = mode in ("piper", "espeak")
            voice_box.config(values=options, state="normal" if editable else "readonly")
            want = chosen.get(mode, "")
            label = next((lb for lb, n in by_label.items() if n == want), None)
            if label is None and mode == "edge" and options:
                label = next((lb for lb in options if lb.startswith("en-US-JennyNeural")), options[0])
            voice_var.set(label or want or ("(system default)" if mode == "system" else ""))
            hints = {
                "kitten": "Small and quick. A new language downloads about 15 MB when you save.",
                "pocket": "The most natural offline voices, about a second per message. "
                          "The first voice downloads about 130 MB when you save.",
                "azure": "Uses your own Azure quota. Voices with a style, such as whispering, are listed too."
                if azure_state.get("key_set") else "Paste your key above first; the voices then appear here.",
                "espeak": "Lightest engine. Add +f1..+f5 or +m1..+m7 for other voices (e.g. en-us+f3).",
            }
            voice_hint.config(text=hints.get(mode, ""))

        engine_box.bind("<<ComboboxSelected>>", show_engine)

        add_row(
            voice_tab,
            "Offline engines and voices",
            ttk.Button(voice_tab, text="Manage downloads...",
                       command=lambda: self._open_downloads(parent=win)),
        )

        fallback_var = tk.BooleanVar(value=bool(cfg.get("tts_fallback", True)))
        add_row(voice_tab, "Fall back to other engines on failure",
                ttk.Checkbutton(voice_tab, variable=fallback_var))

        # ---- Chat reading: join announcements and speaker names.
        announce_var = tk.BooleanVar(value=bool(cfg.get("announce_first_chatters", True)))
        announce_tpl_var = tk.StringVar(
            value=cfg.get("announce_template") or "{user} joined the chat and says:"
        )
        announce_entry = ttk.Entry(chat_tab, textvariable=announce_tpl_var, width=36)

        speak_names_labels = {
            "Off": "off",
            "When several people chat": "auto",
            "Always": "always",
        }
        speak_names_keys = {v: k for k, v in speak_names_labels.items()}
        speak_names_var = tk.StringVar(
            value=speak_names_keys.get(str(cfg.get("speak_names", "auto")), "When several people chat")
        )
        speak_names_box = ttk.Combobox(
            chat_tab, textvariable=speak_names_var, state="readonly", width=34,
            values=list(speak_names_labels.keys()),
        )
        names_tpl_var = tk.StringVar(value=cfg.get("speak_names_template") or "{user} says:")
        names_entry = ttk.Entry(chat_tab, textvariable=names_tpl_var, width=36)
        window_var = tk.StringVar(value=str(cfg.get("multi_chatter_window_seconds", 90)))
        window_spin = ttk.Spinbox(chat_tab, from_=10, to=600, increment=10, textvariable=window_var, width=8)
        names_hint = hint_label(chat_tab)
        names_hints = {
            "off": "Names are never read (join announcements still are).",
            "auto": "Read when 2+ people chatted within the window, on speaker change.",
            "always": "Every message starts with the name.",
        }

        def _toggle_chat_reading(*_args) -> None:
            announce_entry.config(state="normal" if announce_var.get() else "disabled")
            mode = speak_names_labels.get(speak_names_var.get(), "auto")
            names_entry.config(state="disabled" if mode == "off" else "normal")
            window_spin.config(state="normal" if mode == "auto" else "disabled")
            names_hint.config(text=names_hints[mode])

        announce_var.trace_add("write", _toggle_chat_reading)
        speak_names_box.bind("<<ComboboxSelected>>", _toggle_chat_reading)
        _toggle_chat_reading()

        add_row(chat_tab, "Announce first-time chatters", ttk.Checkbutton(chat_tab, variable=announce_var))
        add_row(chat_tab, "Announce template", announce_entry)
        add_row(chat_tab, "Read names", speak_names_box, names_hint)
        add_row(chat_tab, "Names template", names_entry)
        add_row(chat_tab, "Multi-chatter window (seconds)", window_spin)

        session_var = tk.StringVar(
            value=f"{int(cfg.get('session_chatters', 0))} chatters heard this session"
        )

        def reset_session() -> None:
            self._post("/api/control", {"action": "reset_session"})
            session_var.set("Session reset: everyone is announced again")

        session_row = ttk.Frame(chat_tab)
        ttk.Button(session_row, text="Reset session", command=reset_session).pack(side="left")
        ttk.Label(session_row, textvariable=session_var, style="Muted.TLabel").pack(side="left", padx=(8, 0))
        add_row(chat_tab, "New stream, same app", session_row)

        # ---- Audio
        audio = cfg.get("audio") if isinstance(cfg.get("audio"), dict) else {}
        volume_var = tk.DoubleVar(value=float(audio.get("volume", 0.8)) * 100)
        add_row(audio_tab, "Audio volume", ttk.Scale(audio_tab, from_=0, to=100, variable=volume_var, length=200))

        muted_var = tk.BooleanVar(value=bool(audio.get("muted", False)))
        add_row(audio_tab, "Muted by default", ttk.Checkbutton(audio_tab, variable=muted_var))

        queue_var = tk.StringVar(value=str(audio.get("queue_size", 50)))
        add_row(audio_tab, "Audio queue size",
                ttk.Spinbox(audio_tab, from_=1, to=500, textvariable=queue_var, width=8))

        # ---- Twitch alerts: follows, subs, bits, raids, redeems (EventSub).
        alerts_cfg = twitch_events.normalize_settings(cfg.get("twitch_events"))
        alerts_on_var = tk.BooleanVar(value=alerts_cfg["enabled"])
        add_row(alerts_tab, "Read Twitch alerts aloud", ttk.Checkbutton(alerts_tab, variable=alerts_on_var))

        client_id_var = tk.StringVar(value=str(cfg.get("twitch_client_id") or ""))
        account_var = tk.StringVar(value="Checking...")
        account_row = ttk.Frame(alerts_tab)
        sign_in_btn = ttk.Button(account_row, text="Sign in with Twitch")
        sign_out_btn = ttk.Button(account_row, text="Sign out")
        sign_in_btn.pack(side="left")
        sign_out_btn.pack(side="left", padx=(6, 0))
        account_hint = ttk.Label(alerts_tab, textvariable=account_var, style="Muted.TLabel",
                                 wraplength=360, justify="left")
        add_row(alerts_tab, "Twitch account", account_row, account_hint)
        opened_code = {"code": None}

        def show_account(status: dict | None) -> None:
            if status is None:
                account_var.set("Engine not running.")
                return
            pending = status.get("pending")
            if pending:
                account_var.set(
                    f"Enter code {pending['user_code']} at {pending['verification_uri']} "
                    "(opened in your browser). Waiting..."
                )
                if opened_code["code"] != pending["user_code"]:
                    opened_code["code"] = pending["user_code"]
                    webbrowser.open(pending["verification_uri"])
            elif status.get("signed_in"):
                states = {
                    "connected": "receiving alerts",
                    "connecting": "connecting...",
                    "off": "alerts are off",
                    "error": "connection problem, retrying",
                }
                text = f"Signed in as {status.get('login')}: {states.get(status.get('state'), status.get('state'))}."
                if status.get("last_error") and status.get("state") != "connected":
                    text += f" {status['last_error']}"
                account_var.set(text)
            else:
                text = "Not signed in. Sign in once so Twitch sends this app your alerts."
                if status.get("last_error"):
                    text = f"{status['last_error']}. {text}"
                account_var.set(text)
            sign_out_btn.config(state="normal" if status.get("signed_in") else "disabled")

        def show_account_if_open(status: dict | None) -> None:
            try:
                if win.winfo_exists():
                    show_account(status)
            except tk.TclError:
                pass

        def poll_account() -> None:
            try:
                if not win.winfo_exists():
                    return
            except tk.TclError:
                return

            def work() -> None:
                status = self._api("/api/twitch/status")
                self._on_tk(show_account_if_open, status)

            threading.Thread(target=work, daemon=True).start()
            try:
                win.after(2000, poll_account)
            except tk.TclError:
                pass

        def sign_in() -> None:
            def work() -> None:
                wanted = client_id_var.get().strip()
                if wanted != str(cfg.get("twitch_client_id") or ""):
                    self._post("/api/config", {"twitch_client_id": wanted})
                    cfg["twitch_client_id"] = wanted
                result = self._post_json("/api/twitch/login", {})
                if result and result.get("error"):
                    self._on_tk(account_var.set, f"Could not start sign-in: {result['error']}")

            account_var.set("Asking Twitch for a sign-in code...")
            threading.Thread(target=work, daemon=True).start()

        def sign_out() -> None:
            threading.Thread(
                target=lambda: self._post("/api/twitch/logout", {}), daemon=True
            ).start()

        sign_in_btn.config(command=sign_in)
        sign_out_btn.config(command=sign_out)

        event_vars: dict[str, tk.BooleanVar] = {}
        template_vars: dict[str, tk.StringVar] = {}
        for key, spec in twitch_events.EVENT_TYPES.items():
            row = ttk.Frame(alerts_tab)
            event_vars[key] = tk.BooleanVar(value=alerts_cfg["events"][key])
            template_vars[key] = tk.StringVar(value=twitch_events.template_for(alerts_cfg, key))
            ttk.Checkbutton(row, variable=event_vars[key]).pack(side="left")
            ttk.Entry(row, textvariable=template_vars[key], width=34).pack(side="left", padx=(2, 4))
            ttk.Button(
                row, text="Test", width=5,
                command=lambda k=key: threading.Thread(
                    target=self._post,
                    args=("/api/twitch/test", {"kind": k, "template": template_vars[k].get()}),
                    daemon=True,
                ).start(),
            ).pack(side="left")
            add_row(alerts_tab, spec.label, row)

        read_messages_var = tk.BooleanVar(value=alerts_cfg["read_messages"])
        add_row(
            alerts_tab, "Read viewer messages",
            ttk.Checkbutton(alerts_tab, variable=read_messages_var),
            hint_label(alerts_tab, "Resub, cheer and redeem text. Turn off if your alert box already reads it."),
        )
        min_bits_var = tk.StringVar(value=str(alerts_cfg["min_bits"]))
        add_row(alerts_tab, "Minimum bits to read",
                ttk.Spinbox(alerts_tab, from_=1, to=100000, textvariable=min_bits_var, width=8))
        add_row(
            alerts_tab, "Twitch client ID",
            ttk.Entry(alerts_tab, textvariable=client_id_var, width=34),
            hint_label(alerts_tab, "Leave empty to use the app's own."),
        )

        # Rows that only one engine uses: (engine, widget).
        engine_rows: list[tuple[str, tk.Widget]] = []
        only_for = {
            quality_box: "piper", azure_key_entry: "azure",
            azure_region_entry: "azure", azure_buttons: "azure",
        }
        for tab, rows in tab_rows.items():
            grid_row = 0
            for label, widget, hint in rows:
                label_widget = ttk.Label(tab, text=label)
                label_widget.grid(row=grid_row, column=0, sticky="w", padx=(0, 8), pady=3)
                widget.grid(row=grid_row, column=1, sticky="w", pady=3)
                if widget in only_for:
                    engine_rows.extend(
                        (only_for[widget], w) for w in (label_widget, widget, hint) if w is not None
                    )
                grid_row += 1
                if hint is not None:
                    hint.grid(row=grid_row, column=1, sticky="w")
                    grid_row += 1
        hint_label(chat_tab, "{user} is replaced by the chatter's name.").grid(
            row=len(tab_rows[chat_tab]) + 2, column=0, columnspan=2, sticky="w", pady=(6, 0)
        )
        hint_label(
            alerts_tab,
            "Alert sounds and animations stay in your OBS alert box; this only adds the voice.\n"
            "Fields: {user}, {months}, {subs}, {count}, {bits}, {viewers}, {reward}.",
        ).grid(row=999, column=0, columnspan=2, sticky="w", pady=(6, 0))
        show_engine()
        poll_account()

        ttk.Label(
            outer,
            text=(
                "Most settings apply immediately; channel, ports and audio "
                "device need a restart (Save & Restart applies everything now)."
            ),
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(8, 0))
        ttk.Label(
            outer,
            text=f"Config file: {get_config_path()}",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(0, 6))

        def collect() -> dict:
            special = [u.strip() for u in special_var.get().split(",") if u.strip()]
            remember_voice()
            return {
                "twitch_channel": channel_var.get().strip(),
                "tts_mode": current_mode["key"] or "edge",
                "tts_voice": chosen["edge"] or cfg.get("tts_voice", "en-US-JennyNeural"),
                "system_voice": chosen["system"],
                "espeak_voice": chosen["espeak"].strip() or espeak_engine.DEFAULT_VOICE,
                "piper_voice": chosen["piper"].strip() or "en_US-joe-medium",
                "kitten_voice": chosen["kitten"],
                "pocket_voice": chosen["pocket"],
                "azure_voice": chosen["azure"],
                "command_prefix": prefix_var.get().strip() or "!tts",
                "require_prefix": require_prefix_var.get(),
                "cooldown_seconds": int(float(cooldown_var.get() or 0)),
                "max_chars": int(float(maxchars_var.get() or 200)),
                "special_users": special,
                "close_to_tray": close_to_tray_var.get(),
                "ui_theme": theme_labels.get(theme_var.get(), "auto"),
                "web_ui": web_ui_var.get(),
                "tts_fallback": fallback_var.get(),
                "announce_first_chatters": announce_var.get(),
                "announce_template": announce_tpl_var.get().strip() or "{user} joined the chat and says:",
                "speak_names": speak_names_labels.get(speak_names_var.get(), "auto"),
                "speak_names_template": names_tpl_var.get().strip() or "{user} says:",
                "multi_chatter_window_seconds": int(float(window_var.get() or 90)),
                "twitch_client_id": client_id_var.get().strip(),
                "twitch_events": {
                    "enabled": alerts_on_var.get(),
                    "events": {k: v.get() for k, v in event_vars.items()},
                    "read_messages": read_messages_var.get(),
                    "min_bits": int(float(min_bits_var.get() or 1)),
                    # Store only changed templates, so default wording can improve.
                    "templates": {
                        k: v.get().strip() for k, v in template_vars.items()
                        if v.get().strip() and v.get().strip() != twitch_events.EVENT_TYPES[k].template
                    },
                },
                "audio": {
                    "volume": max(0.0, min(1.0, volume_var.get() / 100.0)),
                    "muted": muted_var.get(),
                    "queue_size": int(float(queue_var.get() or 50)),
                },
            }

        def save() -> bool:
            if current_mode["key"] == "azure" and not azure_state.get("key_set"):
                messagebox.showinfo(
                    "Twitch TTS Options",
                    "Azure Speech needs a key first: paste it with its region and press "
                    '"Check and save key", or pick another engine.',
                    parent=win,
                )
                return False
            try:
                payload = collect()
                data = json.dumps(payload).encode("utf-8")
                req = urllib.request.Request(
                    f"http://127.0.0.1:{self.port}/api/config",
                    data=data,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=6.0) as resp:
                    resp.read()
            except Exception as exc:  # noqa: BLE001 - surface any failure to the user
                self._log(f"Could not save options: {exc}")
                messagebox.showerror(
                    "Twitch TTS Options",
                    f"Could not save options:\n{exc}",
                    parent=win,
                )
                return False
            self._log("Options saved.")
            # Engine or voice may have changed: resync the main window.
            threading.Thread(target=self._load_voices, daemon=True).start()
            return True

        def after_save() -> None:
            self.close_to_tray = close_to_tray_var.get()
            self._apply_close_behavior()
            self._apply_theme(theme_labels.get(theme_var.get(), "auto"))
            win.destroy()

        def on_save() -> None:
            if save():
                after_save()

        def on_save_restart() -> None:
            if save():
                after_save()
                self._restart_engine()

        btns = ttk.Frame(outer)
        btns.pack(fill="x", pady=(4, 0))
        ttk.Button(btns, text="Save", command=on_save, style="Accent.TButton").pack(side="right")
        ttk.Button(btns, text="Save & Restart", command=on_save_restart).pack(side="right", padx=6)
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right")

    def _apply_theme(self, choice: str) -> None:
        """Switch light/dark without a restart (ttk widgets follow the style)."""
        if ui_theme.resolve_mode(choice) == ui_theme.mode():
            return
        self.fonts = ui_theme.apply(self.root, choice)
        ui_theme.style_toplevel(self.root)
        ui_theme.style_text(self.log_text, self.fonts)
        self._show_status(self.state)

    def _open_license(self) -> None:
        license_path = os.path.join(BASE_DIR, "LICENSE.md")
        opener = getattr(os, "startfile", None)
        if opener is not None and os.path.isfile(license_path):
            try:
                opener(license_path)
                return
            except OSError:
                pass
        webbrowser.open("https://github.com/vhsgreed/twitchTTS/blob/master/LICENSE.md")

    def _open_notices(self) -> None:
        notices_path = os.path.join(BASE_DIR, "THIRD-PARTY-SOFTWARE.md")
        opener = getattr(os, "startfile", None)
        if opener is not None and os.path.isfile(notices_path):
            try:
                opener(notices_path)
                return
            except OSError:
                pass
        webbrowser.open("https://github.com/vhsgreed/twitchTTS/blob/master/THIRD-PARTY-SOFTWARE.md")

    def _open_repo(self) -> None:
        webbrowser.open("https://github.com/vhsgreed/twitchTTS")

    def about(self, icon=None, item=None) -> None:
        self.root.deiconify()  # dialogs need a viewable parent (tray-only case)
        win = tk.Toplevel(self.root)
        ui_theme.style_toplevel(win)
        win.title("About Twitch TTS Engine")
        win.resizable(False, False)
        win.transient(self.root)
        win.grab_set()

        frame = ttk.Frame(win, padding=16)
        frame.pack(fill="both", expand=True)

        ttk.Label(frame, text="Twitch TTS Engine", style="Title.TLabel").pack()
        ttk.Label(
            frame,
            text=(
                f"Version {VERSION}\n\n"
                "Real-time text-to-speech for Twitch chat.\n\n"
                "Licensed under the MIT License.\n"
                f"Config: {get_config_path()}"
            ),
            justify="center",
        ).pack(pady=(4, 10))

        btns = ttk.Frame(frame)
        btns.pack()
        ttk.Button(btns, text="View MIT License", command=self._open_license).pack(side="left", padx=4)
        ttk.Button(btns, text="Third-Party Notices", command=self._open_notices).pack(side="left", padx=4)
        ttk.Button(btns, text="Repository", command=self._open_repo).pack(side="left", padx=4)
        ttk.Button(btns, text="Close", command=win.destroy).pack(side="left", padx=4)

    def exit_app(self, icon=None, item=None) -> None:
        if self._stop.is_set():
            return  # already shutting down (menu + signal, double click)
        self._stop.set()
        # Release the audio device and ports; daemon threads end with us.
        self.engine.stop(timeout=3)
        try:
            self.tray.stop()
        except Exception:
            pass
        self.root.quit()
        self.root.destroy()

    def _install_signal_handlers(self) -> None:
        """Ctrl+C, kill and closing the terminal quit like tray -> Exit."""
        def handler(signum, _frame):
            self.root.after(0, self.exit_app)

        for name in ("SIGINT", "SIGTERM", "SIGHUP"):
            sig = getattr(signal, name, None)
            if sig is not None:
                signal.signal(sig, handler)

        if hasattr(signal, "SIGUSR1"):
            # A second launch (e.g. clicking the dock icon while the window
            # sits in the tray) signals us to show the window and exits.
            # The dock's right-click actions (--mute, --about, --exit) write
            # their command to a file next to the lock before signalling.
            signal.signal(signal.SIGUSR1, lambda *_: self.root.after(0, self._remote_command))

        # Python only runs signal handlers between bytecodes; Tk's mainloop
        # sits in C, so wake the interpreter regularly.
        def tick():
            if not self._stop.is_set():
                self.root.after(250, tick)
        tick()

    def _remote_command(self) -> None:
        action = _read_remote_action()
        handler = {
            "mute": self.toggle_mute,
            "about": self.about,
            "exit": self.exit_app,
        }.get(action, self.open_window)
        handler()

    def run(self) -> None:
        self.volume_scale.bind("<ButtonRelease-1>", self._volume_released)
        self._install_signal_handlers()
        self.root.mainloop()


def _pystray_backend_ok(name: str) -> bool:
    try:
        import gi

        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk  # noqa: F401

        if name == "appindicator":
            try:
                gi.require_version("AyatanaAppIndicator3", "0.1")
            except ValueError:
                gi.require_version("AppIndicator3", "0.1")
        return True
    except (ImportError, ValueError):
        return False


_SINGLE_INSTANCE_MUTEX = None
_SINGLE_INSTANCE_LOCK = None

# Command-line actions, matching the tray menu. The Linux .desktop file
# exposes them as right-click actions on the dock icon.
REMOTE_ACTIONS = ("open", "mute", "about", "exit")


def _requested_action() -> str:
    for action in REMOTE_ACTIONS:
        if f"--{action}" in sys.argv:
            return action
    return "open"


def _remote_command_path() -> str:
    run_dir = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    return os.path.join(run_dir, f"twitchtts-{os.getuid()}.cmd")


def _read_remote_action() -> str:
    """Read and consume the action a second launch left for us."""
    try:
        path = _remote_command_path()
        with open(path, encoding="utf-8") as fh:
            action = fh.read().strip()
        os.remove(path)
    except (OSError, AttributeError):
        return "open"
    return action if action in REMOTE_ACTIONS else "open"


def _claim_single_instance_posix(action: str = "open") -> bool:
    """Linux/macOS: flock a lock file holding our pid.

    A second instance finds the lock taken, sends SIGUSR1 to the pid in the
    file (the running shell then shows its window) and exits.
    """
    global _SINGLE_INSTANCE_LOCK
    try:
        import fcntl

        run_dir = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
        path = os.path.join(run_dir, f"twitchtts-{os.getuid()}.lock")
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            try:
                pid = int(os.read(fd, 32).decode().strip() or 0)
                if pid > 0:
                    cmd = _remote_command_path()
                    with open(os.open(cmd, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
                        fh.write(action)
                    os.kill(pid, signal.SIGUSR1)
            except (ValueError, OSError):
                pass
            os.close(fd)
            return False
        # SIGUSR1 terminates by default; ignore it until the shell installs
        # its handler, so a fast double launch cannot kill this instance.
        signal.signal(signal.SIGUSR1, signal.SIG_IGN)
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        _SINGLE_INSTANCE_LOCK = fd  # held (and locked) for the process lifetime
        return True
    except Exception:
        return True  # never block startup on a guard failure


def _claim_single_instance(action: str = "open") -> bool:
    """Claim a process-wide mutex; focus the existing window if one is open.

    Returns True when this process may keep running, False when another
    instance is already active (its window was brought to the front and
    this process should exit). Windows uses a named mutex, other systems a
    lock file. The guard must not affect ``--engine`` subprocesses, so it
    is only called from the window path in ``main()``.
    """
    global _SINGLE_INSTANCE_MUTEX
    if os.name != "nt":
        return _claim_single_instance_posix(action)
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = [
            wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR,
        ]
        kernel32.GetLastError.restype = wintypes.DWORD
        user32.FindWindowW.restype = wintypes.HWND
        user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]

        handle = kernel32.CreateMutexW(None, False, "Local\\TwitchTTS.SingleInstance")
        if not handle:
            return True
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            # Bring the running instance's window to the front.
            hwnd = user32.FindWindowW(None, WINDOW_TITLE)
            if hwnd:
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE (also un-hides)
                user32.SetForegroundWindow(hwnd)
            return False
        # Keep the handle for the process lifetime; closing it would
        # release the mutex and allow a second instance.
        _SINGLE_INSTANCE_MUTEX = handle
        return True
    except Exception:
        # Never block startup on a guard failure.
        return True


def _run_engine_only() -> None:
    """``--engine``: the engine alone, no window or tray (headless, CI)."""
    sys.argv = [arg for arg in sys.argv if arg != "--engine"]
    from memtrim import set_process_name

    # Before importing app, so the engine's worker threads inherit it.
    set_process_name("twitchtts-core")
    import app

    if hasattr(signal, "SIGTERM"):
        # Treat terminate() like Ctrl+C so cleanup runs.
        signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        import asyncio

        asyncio.run(app.main())
    except KeyboardInterrupt:
        pass
    finally:
        app.shutdown()


def main() -> None:
    # Downloaded engines (Windows exe) go on sys.path before anything
    # imports or looks for them, in the app and in Piper's helper alike.
    import packs

    packs.activate()
    refresh_mode_labels()
    if "--piper-worker" in sys.argv:
        # Piper's helper process (see piper_engine): frozen builds re-run
        # this executable for it, as for the engine.
        import piper_engine

        piper_engine.worker_main()
        return
    if "--kitten-worker" in sys.argv:
        kitten_engine.worker_main()
        return
    if "--pocket-worker" in sys.argv:
        pocket_engine.worker_main()
        return
    if "--engine" in sys.argv:
        _run_engine_only()
        return
    action = _requested_action()
    if not _claim_single_instance(action):
        sys.exit(0)
    if action == "exit":
        sys.exit(0)  # nothing running, nothing to quit
    from memtrim import set_process_name

    # One process now: name it before anything starts threads, so the
    # engine's workers (onnxruntime's included) inherit the name.
    set_process_name("twitchtts")
    TwitchTTSShell().run()


if __name__ == "__main__":
    main()
