"""The Downloads window: which offline engines and Piper voices to keep.

Opens by itself on first launch ("Choose your voices"), and later from
Options > Voice > Manage downloads... or the main window's Downloads button.
Engines come from ``packs`` (Windows exe only; a source checkout has its
engines as Python packages), voices from Piper's online catalog. Every
download is checked against a checksum before it is kept (see
``packs.install`` and ``piper_engine.ensure_voice``).
"""

from __future__ import annotations

import os
import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Callable

import espeak_engine
import packs
import piper_engine
import ui_theme

CHECKED, UNCHECKED = "\u2611", "\u2610"


def _mb(size_bytes: int | float | None) -> str:
    if not size_bytes:
        return "?"
    return f"{size_bytes / 1e6:.0f} MB"


class DownloadsWindow:
    """A Toplevel over ``root``. ``on_finished(result)`` runs on the Tk thread.

    ``result``: ``changed`` (anything installed or removed), ``voices``
    (installed Piper voices afterwards), ``voice`` (the Piper voice to use,
    or None) and ``skipped`` (first launch closed with Skip).
    """

    def __init__(
        self,
        root: tk.Tk,
        *,
        parent: tk.Misc | None = None,
        first_run: bool,
        piper_voice: str,
        log: Callable[[str], None],
        on_finished: Callable[[dict], None],
    ) -> None:
        self.root = root
        self.first_run = first_run
        self.log = log
        self.on_finished = on_finished
        self.piper_voice = piper_voice or piper_engine.DEFAULT_VOICE
        self.busy = False
        # Worker threads hand results to the Tk thread through this queue.
        self._calls: queue.Queue[Callable[[], None]] = queue.Queue()
        self.catalog: list[dict] = []
        self.by_name: dict[str, dict] = {}
        installed = set(piper_engine.installed_voices())
        self.installed_voices = installed
        # First launch suggests the configured voice; later, what is on disk.
        self.selected: set[str] = set(installed)
        if first_run and not installed:
            self.selected.add(self.piper_voice)

        self.parent = parent or root
        self.win = tk.Toplevel(self.parent)
        ui_theme.style_toplevel(self.win)
        self.win.title("Twitch TTS - Choose your voices" if first_run else "Twitch TTS - Downloads")
        self.win.transient(self.parent)
        self.win.protocol("WM_DELETE_WINDOW", self._close)
        # Over the Options window, which holds the input grab: take it.
        self.win.bind("<Destroy>", self._destroyed, add="+")
        if parent is not None:
            self.win.grab_set()
        outer = ttk.Frame(self.win, padding=12)
        outer.pack(fill="both", expand=True)

        intro = (
            "Twitch TTS keeps its download small: pick the offline voices you "
            "want and only those are downloaded. You can change this later in "
            "Options > Voice > Manage downloads."
            if first_run
            else "Tick what to keep. Unticked engines and voices are deleted when you apply."
        )
        ttk.Label(outer, text=intro, wraplength=520, justify="left").pack(anchor="w", pady=(0, 8))

        self._build_engines(outer)
        self._build_voices(outer)

        self.summary = ttk.Label(outer, text="", style="Muted.TLabel")
        self.summary.pack(anchor="w", pady=(8, 2))
        self.progress = ttk.Progressbar(outer, mode="determinate", maximum=1000, length=520)
        self.progress.pack(fill="x")
        self.status = ttk.Label(outer, text="", style="Muted.TLabel", wraplength=520, justify="left")
        self.status.pack(anchor="w", pady=(2, 6))

        buttons = ttk.Frame(outer)
        buttons.pack(anchor="e")
        apply_text = "Download and start" if first_run else "Apply"
        self.apply_btn = ttk.Button(buttons, text=apply_text, command=self._apply, style="Accent.TButton")
        self.apply_btn.pack(side="left", padx=(0, 6))
        self.skip_btn = ttk.Button(
            buttons,
            text="Skip (built-in voices only)" if first_run else "Close",
            command=self._skip if first_run else self._close,
        )
        self.skip_btn.pack(side="left")

        self._engines_changed()
        self.win.after(50, self._pump)
        threading.Thread(target=self._load_catalog, name="piper-catalog", daemon=True).start()
        self.win.lift()
        self.win.focus_force()

    def _soon(self, fn: Callable[[], None]) -> None:
        """Run ``fn`` on the Tk thread (callable from any thread)."""
        self._calls.put(fn)

    def _pump(self) -> None:
        while True:
            try:
                fn = self._calls.get_nowait()
            except queue.Empty:
                break
            fn()
        if self.exists():
            self.win.after(50, self._pump)

    def exists(self) -> bool:
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def _destroyed(self, event) -> None:
        if event.widget is not self.win or self.parent is self.root:
            return
        try:
            if self.parent.winfo_exists():
                self.parent.grab_set()  # back to the Options window
        except tk.TclError:
            pass

    # ------------------------------------------------------------- engines
    def _build_engines(self, parent: tk.Widget) -> None:
        box = ttk.LabelFrame(parent, text="Engines", padding=8)
        box.pack(fill="x")
        builtin = "Microsoft online voices (edge-tts, needs internet)"
        if os.name == "nt":
            builtin = "Windows voices (SAPI) and " + builtin
        ttk.Label(box, text=f"Built in, no download: {builtin}.", style="Muted.TLabel").pack(anchor="w")

        self.pack_vars: dict[str, tk.BooleanVar] = {}
        if not packs.enabled():
            # Source checkout or Linux install: engines are installed by pip/apt.
            piper = "installed" if piper_engine.available() else "not installed (pip install piper-tts)"
            espeak = "installed" if espeak_engine.available() else "not installed (sudo apt install espeak-ng)"
            ttk.Label(box, text=f"Piper (natural offline voices): {piper}").pack(anchor="w", pady=(4, 0))
            ttk.Label(box, text=f"eSpeak NG (light robotic voice): {espeak}").pack(anchor="w")
            return
        for pack in packs.status():
            if pack["into"]:
                continue  # fetched with the first voice that needs it
            installed = pack["status"] == "installed"
            update = pack["status"] == "update"
            default = installed or update or (pack["id"] == "piper" and self.first_run)
            var = tk.BooleanVar(value=default)
            self.pack_vars[pack["id"]] = var
            note = " - installed" if installed else (" - update for this version" if update else "")
            text = f"{pack['label']} ({_mb(pack['size'])}){note}\n{pack['description']}"
            ttk.Checkbutton(box, text=text, variable=var, command=self._engines_changed).pack(
                anchor="w", pady=(4, 0)
            )

    def _piper_wanted(self) -> bool:
        var = self.pack_vars.get("piper")
        if var is not None:
            return bool(var.get())
        return piper_engine.available()

    def _engines_changed(self) -> None:
        state = "normal" if self._piper_wanted() else "disabled"
        self.lang_box.config(state="readonly" if state == "normal" else "disabled")
        self.tree.state(["!disabled"] if state == "normal" else ["disabled"])
        self._update_summary()

    # -------------------------------------------------------------- voices
    def _build_voices(self, parent: tk.Widget) -> None:
        box = ttk.LabelFrame(parent, text="Piper voices", padding=8)
        box.pack(fill="both", expand=True, pady=(8, 0))
        row = ttk.Frame(box)
        row.pack(fill="x")
        ttk.Label(row, text="Language:").pack(side="left")
        self.lang_var = tk.StringVar()
        self.lang_box = ttk.Combobox(row, textvariable=self.lang_var, state="readonly", width=34)
        self.lang_box.pack(side="left", padx=6)
        self.lang_box.bind("<<ComboboxSelected>>", lambda _e: self._fill_tree())
        self.picked_label = ttk.Label(row, text="", style="Muted.TLabel")
        self.picked_label.pack(side="left", padx=(6, 0))

        frame = ttk.Frame(box)
        frame.pack(fill="both", expand=True, pady=(6, 0))
        self.tree = ttk.Treeview(
            frame, columns=("pick", "voice", "quality", "size"), show="headings", height=9,
            selectmode="browse",
        )
        for col, title, width, anchor in (
            ("pick", "", 34, "center"),
            ("voice", "Voice", 250, "w"),
            ("quality", "Quality", 90, "w"),
            ("size", "Size", 80, "e"),
        ):
            self.tree.heading(col, text=title)
            self.tree.column(col, width=width, anchor=anchor, stretch=col == "voice")
        self.tree.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(frame, command=self.tree.yview)
        scroll.pack(side="right", fill="y")
        self.tree.config(yscrollcommand=scroll.set)
        self.tree.tag_configure("picked", background=ui_theme.colors()["select"])
        self.tree.bind("<Button-1>", self._tree_click)
        self.tree.bind("<space>", self._tree_key)
        self.tree.insert("", "end", iid="__loading", values=("", "Loading the voice list...", "", ""))
        ttk.Label(
            box,
            text="Click a voice to tick it. Medium quality is a good start; low is smaller and faster.",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(4, 0))

    def _load_catalog(self) -> None:
        try:
            voices = piper_engine.catalog(log=self.log)
        except Exception as exc:  # noqa: BLE001 - offline: show what is installed
            self.log(f"Could not load the Piper voice list: {exc}")
            voices = []
        self._soon(lambda: self._catalog_loaded(voices))

    def _catalog_loaded(self, voices: list[dict]) -> None:
        if not self.exists():
            return
        self.catalog = voices
        self.by_name = {v["name"]: v for v in voices}
        languages = sorted({v.get("language") or v["locale"] for v in voices})
        self.lang_box.config(values=languages)
        current = self.by_name.get(self.piper_voice) or next(iter(voices), None)
        if current:
            self.lang_var.set(current.get("language") or current["locale"])
        self._fill_tree()
        self._update_summary()

    def _fill_tree(self) -> None:
        self.tree.delete(*self.tree.get_children())
        lang = self.lang_var.get()
        if not self.catalog:
            self.tree.insert("", "end", iid="__none", values=("", "No voice list (offline?)", "", ""))
            return
        for v in self.catalog:
            if (v.get("language") or v["locale"]) != lang:
                continue
            name = v["name"]
            label = name.split("-", 1)[1].rsplit("-", 1)[0] if "-" in name else name
            if name in self.installed_voices:
                label += "  (installed)"
            size = f"{v['size_mb']} MB" if v.get("size_mb") else ""
            mark = CHECKED if name in self.selected else UNCHECKED
            self.tree.insert(
                "", "end", iid=name, values=(mark, label, v["quality"].replace("_", " "), size),
                tags=("picked",) if name in self.selected else (),
            )

    def _toggle(self, name: str) -> None:
        if self.busy or not self._piper_wanted() or name.startswith("__"):
            return
        if name in self.selected:
            self.selected.discard(name)
        else:
            self.selected.add(name)
        picked = name in self.selected
        if self.tree.exists(name):
            self.tree.set(name, "pick", CHECKED if picked else UNCHECKED)
            self.tree.item(name, tags=("picked",) if picked else ())
        self._update_summary()

    def _tree_click(self, event) -> str | None:
        row = self.tree.identify_row(event.y)
        if row and self.tree.identify_region(event.x, event.y) == "cell":
            self._toggle(row)
        return None

    def _tree_key(self, _event) -> str:
        row = self.tree.focus()
        if row:
            self._toggle(row)
        return "break"

    # ---------------------------------------------------------------- plan
    def _plan(self) -> dict:
        """What Apply would do."""
        install, remove = [], []
        for pid, var in self.pack_vars.items():
            state = packs.is_installed(pid)
            if var.get() and not state:
                install.append(pid)
            elif not var.get() and (state or packs.needs_update(pid)) and not self.first_run:
                remove.append(pid)
        piper_on = self._piper_wanted()
        voices = sorted(self.selected) if piper_on else []
        get_voices = [v for v in voices if v not in self.installed_voices]
        if self.first_run:
            drop_voices = []
        elif piper_on:
            drop_voices = sorted(self.installed_voices - set(voices))
        elif "piper" in remove:
            drop_voices = sorted(self.installed_voices)  # useless without the engine
        else:
            drop_voices = []
        lang_pack = piper_engine.LANGUAGE_PACK
        if (
            piper_on
            and packs.get(lang_pack)
            and not packs.is_installed(lang_pack)
            and any(piper_engine.needs_language_pack(v) for v in voices)
        ):
            install.append(lang_pack)
        size = sum(int((packs.get(p) or {}).get("size") or 0) for p in install)
        size += sum(int((self.by_name.get(v) or {}).get("size_mb") or 0) * 1_000_000 for v in get_voices)
        return {
            "install": install, "remove": remove, "get_voices": get_voices,
            "drop_voices": drop_voices, "voices": voices, "size": size,
        }

    def _update_summary(self) -> None:
        plan = self._plan()
        picked = len(plan["voices"])
        self.picked_label.config(text=f"{picked} voice{'s' if picked != 1 else ''} ticked")
        parts = []
        if plan["install"] or plan["get_voices"]:
            parts.append(f"Download: {_mb(plan['size'])}")
        if plan["remove"] or plan["drop_voices"]:
            parts.append(f"Delete: {len(plan['remove'])} engine(s), {len(plan['drop_voices'])} voice(s)")
        self.summary.config(text="  ·  ".join(parts) or "Nothing to download.")

    # --------------------------------------------------------------- apply
    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        for button in (self.apply_btn, self.skip_btn):
            button.state(["disabled"] if busy else ["!disabled"])

    def _apply(self) -> None:
        plan = self._plan()
        if plan["remove"] or plan["drop_voices"]:
            names = [(packs.get(p) or {}).get("label", p) for p in plan["remove"]] + plan["drop_voices"]
            if not messagebox.askyesno(
                "Delete downloads", "Delete these from this PC?\n\n" + "\n".join(names), parent=self.win
            ):
                return
        self._set_busy(True)
        threading.Thread(target=self._work, args=(plan,), name="downloads", daemon=True).start()

    def _report(self, text: str, fraction: float | None = None) -> None:
        def show() -> None:
            if not self.exists():
                return
            self.status.config(text=text)
            if fraction is not None:
                self.progress.config(value=int(max(0.0, min(1.0, fraction)) * 1000))

        self._soon(show)

    def _work(self, plan: dict) -> None:
        errors: list[str] = []
        total = max(1, plan["size"])
        finished = 0

        def progress(label: str):
            def hook(*args) -> None:
                done, size = args[-2], args[-1]
                self._report(f"Downloading {label}: {_mb(done)} of {_mb(size)}", (finished + done) / total)
            return hook

        touches_piper = any(p.startswith("piper") for p in plan["install"] + plan["remove"])
        if touches_piper or plan["drop_voices"]:
            piper_engine.unload_all()  # its helper holds the engine's files open
        for pid in plan["remove"]:
            try:
                packs.remove(pid)
                self.log(f"Deleted {(packs.get(pid) or {}).get('label', pid)}.")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{pid}: {exc}")
        for pid in plan["install"]:
            pack = packs.get(pid) or {}
            try:
                packs.install(pid, progress=progress(pack.get("label", pid)), log=self.log)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{pack.get('label', pid)}: {exc}")
            finished += int(pack.get("size") or 0)
        for name in plan["drop_voices"]:
            try:
                piper_engine.remove_voice(name)
                self.log(f"Deleted Piper voice {name}.")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{name}: {exc}")
        for name in plan["get_voices"]:
            try:
                piper_engine.ensure_voice(name, log=self.log, progress=progress(name))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{name}: {exc}")
            finished += int((self.by_name.get(name) or {}).get("size_mb") or 0) * 1_000_000
        self._soon(lambda: self._done(plan, errors))

    def _done(self, plan: dict, errors: list[str]) -> None:
        installed = piper_engine.installed_voices()
        changed = bool(plan["install"] or plan["remove"] or plan["get_voices"] or plan["drop_voices"])
        voice = self.piper_voice if self.piper_voice in installed else next(
            (v for v in plan["voices"] if v in installed), installed[0] if installed else None
        )
        result = {"changed": changed, "voices": installed, "voice": voice, "skipped": False}
        if errors:
            self._set_busy(False)
            self.progress.config(value=0)
            self.status.config(text="Some downloads failed:\n" + "\n".join(errors))
            for line in errors:
                self.log(f"Download failed: {line}")
            self.installed_voices = set(installed)
            self._fill_tree()
            self._update_summary()
            # What did install is kept and used; the window stays open to retry.
            self.on_finished(result)
            return
        self.progress.config(value=1000)
        self.win.destroy()
        self.on_finished(result)

    def _skip(self) -> None:
        if self.busy:
            return
        self.win.destroy()
        self.on_finished({"changed": False, "voices": sorted(self.installed_voices), "voice": None, "skipped": True})

    def _close(self) -> None:
        if self.busy:
            return  # downloads finish first; their files are half written
        self.win.destroy()
        if not self.first_run:
            return
        # Closed without choosing: ask again next launch.
        self.on_finished({"changed": False, "voices": sorted(self.installed_voices), "voice": None,
                          "skipped": False, "closed": True})
