# Changelog

All notable changes to this project are documented here. The format is based
on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Two more offline engines, both English-first and free: **Kitten** (Kitten
  TTS 2 Nano, 37 voices in 8 languages, about 15 MB per language, under half
  a second per message) and **Pocket** (Pocket TTS, 19 voices, about 130 MB,
  about a second per message). They run on the Piper engine's libraries, in
  helper processes that end when you switch away, and download their voices
  when first picked.
- **Azure Speech** engine for people with their own Azure key. Paste the key
  and region in Options > Voice; they are checked with Azure and kept in
  `azure_speech.json` on this PC, never in `config.json` or the local API.
  Voices that can whisper, shout or sound excited are listed with those
  styles.
- None of the three is ever used as a fallback, so an Azure quota is only
  spent when Azure is the picked engine.

### Changed

- Require `edge-tts>=7.4.3` (latest release; older versions can be
  rejected by Microsoft's speech service).

### Fixed

- The engine and voice picked in the main window are remembered after the
  app is closed and reopened. They were only saved from Options before.
- Skipping the first-launch voice setup and then saving Options no longer
  brings the setup window back on the next launch.

## [0.6.0] - 2026-12-19

### Changed

- Refreshed app window: one theme of its own (Twitch purple accent, light
  and dark) that looks the same on Windows, KDE, GNOME, XFCE and macOS
  instead of Tk's dated per-platform look. It follows the system's
  light/dark setting; Options > General > Appearance (config `ui_theme`:
  `auto`, `light`, `dark`) overrides it, applied without a restart. The
  main window has a Now Playing card with the queue count, a horizontal
  volume slider, a red Unmute button while muted, and the status in the
  header. Sharp text on scaled Windows displays (DPI aware), and a dark
  title bar on Windows 10/11 in dark mode. Still plain Tk: nothing added
  to the exe and under 1 MB of memory.
- Smaller Windows exe: the offline engines are downloads you choose
  instead of being inside the exe (105 MB in 0.5.0, 27 MB in 0.6.0). Piper's runtime
  (piper-tts, onnxruntime, numpy, ~36 MB), its Arabic/Hebrew/Lithuanian
  data (~25 MB) and eSpeak NG (~12 MB) are published as zips next to the
  exe in each release, built reproducibly so an update re-downloads an
  engine only when it changed.

### Added

- "Choose your voices" window on first launch: tick the engines and the
  Piper voices (per language, with sizes) to download, or skip and use the
  built-in voices. **Downloads...** in the main window and Options > Voice
  > Manage downloads reopen it to add or delete engines and voices.
- Downloads are verified before they are kept: engines against the SHA-256
  in the exe's `packs.json`, Piper voices against the size and MD5 in the
  piper-voices catalog. Engine zips cannot write outside their folder.
- `GET /api/packs` and `POST /api/packs {"install": [...]}` for headless
  installs.
- `twitchTTS.spec` replaces the PyInstaller command line in `build.bat`;
  `TWITCHTTS_BUNDLE_ALL=1` builds the old all-in-one exe.
- Twitch alerts read aloud: follows, new subs, resubs (with message), gift
  subs, bits (with message), raids and channel point redeems (with text),
  each with its own on/off switch, editable wording and a Test button
  (Options > Twitch alerts). Uses Twitch EventSub over a WebSocket after a
  one-time "Sign in with Twitch" (device code, no client secret). Alert
  sounds and animations stay in the streamer's OBS alert box. Gift subs are
  read once per gift, and the chat copy of a cheer or redeem is not read a
  second time.

### Fixed

- Engine restart and other callbacks from worker threads no longer rely on
  `root.after` from another thread, which does nothing with Tcl/Tk 9.
- The engine no longer fails to import when the audio libraries are
  missing (the `AudioPlayer | None` annotation was evaluated with
  `AudioPlayer` set to `None`).

## [0.5.0] - 2026-12-18

### Added

- Piper voice picker: Options > Voice has a "Voice quality" menu (Extra low,
  Low, Medium, High, each with its number of voices) and lists that
  quality's voices with their download size and which are installed. The
  picked voice downloads when you save, even with `piper_auto_download`
  off. The list comes from the piper-voices catalog, cached for a day
  (`GET /api/piper/catalog`).

- eSpeak NG engine (`tts_mode: "espeak"`): a free, open-source, classic
  (non-neural) voice that needs a few MB of RAM only while speaking. For
  Linux, where Windows SAPI does not exist, and low-memory machines. Shown
  as "eSpeak NG (offline, light)" when `espeak-ng` is installed; settings
  `espeak_voice` (`en-us`) and `espeak_rate` (175 wpm).
- `install_linux.sh` installs `espeak-ng`, and `--light` skips Piper so the
  app speaks with eSpeak NG only.
- Windows: the exe includes eSpeak NG 1.52.0, so the light engine works
  without installing anything.

### Changed

- Piper runs in a helper process (`twitchtts-piper`) that ends when
  another engine takes over, so switching away gives back all of Piper's
  memory, not only the voice model (onnxruntime stayed at 45-70 MB). A
  crash or hang in Piper fails one message, which the fallback speaks, and
  can no longer take the app down. Quitting or restarting the engine ends
  the helper.
- Only the active engine is in memory. edge-tts is imported on first use
  instead of at startup (engine idle on eSpeak NG: 55 -> 45 MB on Linux),
  Piper is no longer preloaded as a fallback, and Piper keeps one voice
  model loaded instead of two. Switching engine unloads the old one
  (Piper model, SAPI voice, edge-tts voice list) and holds the chat queue
  until the new engine is ready, then resumes it.
- Tests run on Windows and Linux for every pull request, with a per-engine
  memory report (`tools/engine_memory.py`).
- The browser page (web interface) is off by default; turn it on in
  Options > General ("Web interface in a browser", config `web_ui`). The
  API the app window uses is unchanged. The page is still served when host
  audio is unavailable, because the browser is then the only audio output.
- Fallback order is Piper, Windows SAPI, eSpeak NG, edge-tts. A Linux
  install without Piper starts on eSpeak NG instead of the cloud voice.
- On eSpeak NG the Piper voice is not preloaded for fallback.
- Windows System voices are spoken in-process through COM instead of
  starting a PowerShell process (and the .NET runtime) for every message.
  If COM fails, the app logs it once and goes back to PowerShell.
  `/api/config` reports which one is in use as `system_backend`.
- The desktop app runs the window and the engine in one process instead of
  starting the engine as a second Python process, which saves that
  interpreter's memory (on Linux about 95 MB in two processes became about
  79 MB in one). "Save & Restart" restarts the engine in place. The engine's
  API, its ports and the headless `python app.py` service are unchanged;
  `--engine` still runs the engine alone without a window.

### Fixed

- The engine recovers by itself after Windows sleep, hibernate, Modern
  Standby or a locked session, instead of staying silent until restarted:
  - Twitch chat: a link that has gone quiet is checked with a PING after
    60 seconds and reopened when Twitch does not answer within 15 seconds
    (a half-open socket after sleep never reported an error). Connecting
    times out after 15 seconds.
  - On wake-up (a jump in the wall clock, or Windows' resume message) the
    chat connection is reopened at once; on unlock it is checked with a
    PING.
  - Audio: a clip still "playing" 3 seconds past its length means the
    audio device was lost; the mixer is reopened and the clip played
    again. The device is also reopened after every wake-up and unlock, and
    queued messages wait while no device is available.
- Linux: Piper memory no longer creeps up with every message. glibc kept the
  memory freed after each synthesis, so the engine grew from ~150 MB to
  ~700 MB over 400 chat messages; it now hands it back after each message
  and stays near 150 MB.
- Piper runs on 2 worker threads instead of one per CPU core, and idle
  threads sleep instead of spinning. Tools such as htop list every thread
  with the whole process's memory, so 16 threads looked like 16 copies of
  the app.
- Only the 2 most recently used Piper voices stay loaded (60-120 MB each),
  so `!voice` switching no longer piles up voices.
- Linux: the app is named `twitchtts` (and the headless engine
  `twitchtts-core`) in top, htop and System Monitor instead of `python3`.

## [0.4.0] - 2026-12-16

### Added

- First-time chatter announcements: a viewer's first message of the session
  is read as "{user} joined the chat and says: ...". Toggle and template in
  Options (`announce_first_chatters`, `announce_template`).
- Speaker names: `speak_names` = `off` / `auto` / `always`, template
  `speak_names_template` ("{user} says:"). `auto` reads the name only while
  two or more people chatted within `multi_chatter_window_seconds` (90) and
  only when the speaker changes, so it moves between single- and
  multi-chatter reading on its own.
- "Reset session" button (Options > Chat reading) and `reset_session`
  action on `/api/control`.
- Unit tests (`python -m unittest discover -s tests`).

### Changed

- Local engines come first. New installs start on Piper instead of
  edge-tts, and the fallback order is Piper, Windows SAPI, edge-tts.
  Existing configs keep their engine.
- The Options window is split into tabs: General, Voice, Chat reading, Audio.
- Require `edge-tts>=7.4.2` (latest release; older versions can be
  rejected by Microsoft's speech service).
- Require `piper-tts>=1.9.2`, which renamed its package to `piper_tts`.

### Fixed

- The main window's log pane no longer grows without bound: it keeps the
  newest 500 lines, and idle windows no longer reconnect every 28 seconds.
- Windows exe: build with piper-tts 1.9, whose rename left Piper out of the
  exe and crashed the engine on the first message.
- Windows: rejected POST requests get their error reply instead of an
  occasional connection reset.

### Security

- Requests with a non-loopback `Host` header are refused, so a DNS name
  rebound to 127.0.0.1 cannot reach the API or the UI.
- Cross-site requests are refused via `Sec-Fetch-Site`, which also covers
  pages that suppress `Origin` and `Referer`. The UI's own same-site requests
  (port 8080 to 8081) are still accepted when `Origin` is loopback.
- The static file server publishes only the UI files. `config.json`,
  `user_voices.json` and the sources are no longer downloadable.
- `twitch_channel` is reduced to a Twitch login before it is placed in the
  IRC JOIN line, so a value containing CRLF cannot inject IRC commands.
- Responses carry `Content-Security-Policy` (frame-ancestors none),
  `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff` and
  `Referrer-Policy: no-referrer`.
- `tools/pentest_local.py` and `tools/leaktest.py` exercise the local HTTP,
  SSE and IRC surface and the engine memory behaviour.

## [0.3.2] - 2026-11-06

### Changed

- The main window title shows the version, e.g. "Twitch TTS Engine v0.3.2".

## [0.3.1] - 2026-11-06

### Fixed

- Piper voices no longer grow the engine's memory over a stream. Voices load
  with onnxruntime's CPU memory arena off, which kept a buffer for every
  message length seen: memory went from about 140 MB to 715 MB over 40 chat
  messages and kept climbing. It now stays around 300 MB, for roughly 40 ms
  more per message.

## [0.3.0] - 2026-10-19

### Added

- Piper offline neural voices as a third engine ("Piper (offline)"), on
  Windows (bundled in the exe) and Linux. The default voice,
  `en_US-joe-medium` (CC0), downloads on first start (~60 MB).
- Automatic fallback: when edge-tts fails, the message is spoken with Piper
  (then Windows SAPI) instead of being dropped, and edge-tts is retried a
  minute later. Turn off with `tts_fallback: false` or in Options.
- Each engine keeps its own voice (`tts_voice` for edge-tts, `piper_voice`,
  `system_voice` for SAPI); switching engine switches to that engine's voice.
- Options: "Engine" then "Voice" (the list follows the chosen engine), and
  "Fall back to other engines on failure".
- A daily GitHub Actions workflow checks that neural voices still
  synthesize with the newest edge-tts and raises the `edge-tts>=` pin in
  the requirements files and README when a newer release passes.

### Changed

- The Windows exe bundles piper-tts (GPL-3.0-or-later), so the exe is
  distributed under the GPL-3.0; the source stays MIT. It grew from about
  31 MB to about 90 MB (Piper and ONNX Runtime).
- The main window shows Engine before Voice.

### Fixed

- Switching engine left the Voice menu on the old engine's voice (e.g.
  `en-US-JennyNeural` while Piper spoke `en_US-joe-medium`).
- Linux: the window opened too narrow, hiding the volume slider and
  squeezing the engine dropdown. It now sizes itself to its controls.
- Host audio: the first syllable of Piper messages was cut off ("hello" ->
  "llo"). The 80 ms start-of-playback mute assumed every clip starts with
  silence; clips that start sooner are now padded first.

## [0.2.7] - 2026-10-18

### Fixed

- Neural voices stopped working: every message failed with
  `403, message='Invalid response status'` from Microsoft's speech service,
  which changed its handshake and now rejects edge-tts older than 7.3.0.
  The requirement is now `edge-tts>=7.3.1`. Windows: download the new exe.
  Linux: re-run `install_linux.sh` (or `venv/bin/pip install -U edge-tts`)
  and restart the app.

## [0.2.6] - 2026-10-13

### Added

- Linux: right-clicking the Twitch TTS icon in the dock or app menu now
  offers the same Open, Mute / Unmute, About and Exit actions as the tray
  menu. They act on the running app; Exit with nothing running does nothing.
  Re-run `install_linux.sh` to update the launcher.

## [0.2.5] - 2026-10-13

### Added

- Linux: `install_linux.sh` now adds a "Twitch TTS" launcher with an icon to
  the app menu on desktops, so the app can be started and pinned to the dock
  without a terminal. The window groups under the launcher icon.
- Linux: `uninstall_linux.sh` removes the launcher, icon, venv and headless
  service, leaving the checkout and `config.json` in place.
- Linux: single instance. Launching again while the app runs (for example
  from the dock while the window is hidden in the tray) shows the existing
  window instead of starting a second engine that would fight over ports
  8080/8081. Windows already behaved this way.
- Window icon matches the tray icon.

### Changed

- `install_linux.sh` also treats a Wayland session as a desktop.

## [0.2.4] - 2026-10-11

### Fixed

- Linux: tray icon had no right-click menu (pystray fell back to its xorg
  backend, which has none). The shell now uses the GTK backend when
  PyGObject is available: left click opens the window, right click shows
  Open / Mute / About / Exit, same as Windows. `install_linux.sh` creates
  the venv with `--system-site-packages` and installs `python3-gi`.
- Linux: Ctrl+C, `kill` or closing the terminal killed the shell but left
  the engine running in the background (holding ports 8080/8081 and the
  audio device). SIGINT/SIGTERM/SIGHUP now take the same path as tray ->
  Exit, and the engine is tied to the shell so it also exits if the shell
  is SIGKILLed.
- Engine subprocess handles SIGTERM like Ctrl+C, releasing the audio
  device cleanly (also applies to `systemctl --user stop twitchtts`).
- Tray menu actions ran Tk calls from the tray thread; they are now
  marshalled onto the Tk main loop.

## [0.2.3] - 2026-10-11

### Fixed

- Host audio played an octave low (half speed) with a noise burst at the
  start. pygame's `Sound(buffer=...)` takes raw samples in the mixer's
  format, but it was handed a stereo WAV file while the mixer runs mono.
  MP3s are now decoded straight to the mixer's actual rate and channel
  count.
- Linux: tray shell crashed on the first status update (`UnicodeEncodeError`;
  the X11 tray backend encodes titles as Latin-1). Tray title is ASCII now.
- Linux: host audio silently fell back to browser mode because `pygame-ce`
  was missing from `requirements-linux.txt`.
- Voice selector stayed empty when the engine took longer to boot than the
  shell's single startup request. The shell now retries and also applies
  the engine's pushed voice list.
- Engine selector rendered as an empty collapsed menu on Linux, where
  edge-tts is the only engine. It now shows the engine and is read-only.
- Status showed "error - check log" while the engine was still booting.
  New amber "starting" state until the first IRC connect.
- About/license links pointed to the old repository location.

## [0.2.2] - 2026-08-21

### Added

- `require_prefix` option: disable the `!tts` prefix requirement entirely.
  New checkbox in Options (prefix field locks when disabled); default on.
- Linux package: `install_linux.sh` (headless systemd user service),
  `requirements-linux.txt`, XDG config dir for frozen builds, README
  section for servers (audio plays in the browser UI).
- Linux GUI: the full tray app runs on desktop Linux (python3-tk + X
  display); System (SAPI) mode is gated to Windows in both the engine and
  the tray's engine selector.

### Fixed

- Loud click/pop at the start of every host-audio message: pygame's mixer
  emits a ~50 ms noise burst when a channel starts playing, even for
  silent buffers. The channel is now held muted for the first 80 ms and
  faded in, so the burst never reaches the speakers (verified via WASAPI
  loopback capture: burst gone, audio intact).
- System TTS mode flashed a PowerShell console window on every synthesis
  (focus-stealing on stream). Child processes now use
  `CREATE_NO_WINDOW`.

### Changed

- `!voice` command feedback is log-only: confirmations no longer produce
  audio (previously every `!voice` reply was spoken aloud).

## [0.2.1] - 2026-08-21

### Added

- Single-instance guard: launching a second copy focuses the running window
  instead of crashing on a port conflict.
- System TTS engine mode (`tts_mode: "system"`): fully offline speech via
  Windows SAPI voices, switchable live via the Engine selector.

### Fixed

- Garbled Unicode in the tray window (Now Playing placeholder, status dots)
  caused by double-encoded characters.
- `close_to_tray` was ignored after restart on the frozen exe: the shell read
  `config.json` next to the binary instead of `%APPDATA%\TwitchTTS`, so the
  setting fell back to its default on every boot.
- Options window showed stale values after saving: the engine persisted config
  to disk but never updated its in-memory copy, so `/api/config` (which the
  Options window reads back) reported the pre-save values until restart.

### Changed

- Docs rework: README rewritten; `LICENSE` → `LICENSE.md`;
  `THIRD-PARTY-NOTICES.md` → `THIRD-PARTY-SOFTWARE.md`.

## [0.2.0] - 2026-08-20

### Fixed

- Tray app voice dropdown was always empty: it parsed the `/api/voices`
  response using the keys `ShortName`/`Name`, but the API returns
  `name`/`label`. The dropdown now lists every voice and preselects the
  engine's current voice from `/api/config`.
- Selecting a voice in the tray app now sends the voice ShortName (e.g.
  `en-US-JennyNeural`) instead of the display label, so the change
  actually applies.
- The frozen `twitchTTS.exe` crashed at startup with
  `ModuleNotFoundError: pystray`: `build.bat` used the system Python
  (which lacks pystray/PIL) and PyInstaller silently skipped the missing
  imports. `build.bat` now prefers `.venv\Scripts\python.exe`, and
  `--engine` mode no longer imports GUI dependencies at all.
- Host audio was disabled in the frozen exe (`No module named
  '_cffi_backend'`): pygame-ce needs cffi, which PyInstaller did not
  bundle. `build.bat` now passes `--hidden-import cffi` and
  `--hidden-import _cffi_backend`.
- The frozen app now resolves `config.json` and `LICENSE` next to the
  executable (previously it looked inside the onefile temp extraction
  directory).

### Changed

- About dialog now states the MIT license and offers a "View MIT License"
  button (opens the local `LICENSE` file) plus a repository link.
- New **Options...** window in the tray app: edit channel, voice, command
  prefix, cooldown, max length, special users and audio settings from the
  GUI. "Save & Restart" applies channel/prefix/port changes immediately.
- Options can now be saved from the GUI reliably; failures are shown in a
  dialog instead of failing silently.
- Mute/unmute button and tray action fixed (were sending the inverted
  action); the tray menu item is now checkable and the tray icon shows a
  red slash + "muted" title while muted.
- Volume slider moved to a vertical control beside the log.
- About window opens from the tray menu even when the main window is
  hidden, and an About button was added to the main window.
- New `close_to_tray` config option: the window close button can minimize
  to tray (default) or exit the whole app.
- Engine log lines are no longer shown twice in the tray window (the log
  was arriving over both SSE and the engine's stdout).
- The standalone exe now stores `config.json` in `%APPDATA%\TwitchTTS`
  (per-user app data, Windows convention) instead of next to the binary,
  so no JSON files appear where the exe is placed. Existing configs next
  to the exe are migrated automatically on first run.
- Added `THIRD-PARTY-NOTICES.md` (LGPL notices for edge-tts and pygame-ce
  plus MIT texts) and linked it from the About dialog; project stays MIT
  while remaining compliant with its LGPL dependencies.

### Added

- **`!voice` chat command** (host-audio mode): viewers can set their own
  TTS voice (`!voice <name>`, `!voice` to check, `!voice reset` to clear).
  Voices are matched loosely (case/hyphens ignored), confirmed aloud in the
  chosen voice, and remembered per user across restarts
  (`user_voices.json`).
- Standalone tray shell (`twitchtts_app.py`): native window + system tray
  with status color (green ok / red error / grey offline) and an
  open/mute/about/exit menu; minimize-to-tray keeps the engine running.
- Engine `/api/status` endpoint reporting connection and error state for
  the tray icon.
- PyInstaller build support (`build.bat`): the frozen executable hosts the
  engine via a `--engine` flag.

## [0.1.1] - 2026-08-19

### Fixed

- Host audio played synthesized speech as loud static noise. pygame's
  `Sound()` cannot decode MP3 from a buffer, so host audio is now decoded
  with `miniaudio` and re-wrapped as WAV before playback.
- `config.json` written with a UTF-8 BOM (Windows editors) no longer
  crashes the engine at startup.
- `start_tts.bat` now prefers the project virtual environment when present,
  so host audio is enabled on setups where the system Python lacks
  pygame-ce.

## [0.1.0] - 2026-08-19

### Added

- First public release of the Twitch TTS Engine.
- Anonymous Twitch IRC chat listener (no API keys required).
- Neural text-to-speech via [edge-tts](https://github.com/rany2/edge-tts)
  with fallback to browser-based synthesis.
- Host audio playback (pygame-ce) with a bounded server-side queue,
  skip/clear, live volume and mute.
- Browser control panel (OBS-ready) with mute, volume, skip, voice selection,
  "now playing" and engine log.
- Server-sent events (SSE) stream with automatic reconnection.
- Content sanitization: strips Twitch/BTTV/FFZ/7TV emotes, emojis, URLs and
  excess whitespace.
- Config-driven rules: command prefix, special users, per-user cooldown,
  message length limit.
- Local-only HTTP API with loopback origin protection.
- `--no-audio` / `--audio` command-line overrides.
- First-run auto-creation of `config.json` from `config.example.json`.
- MIT license, contributing guidelines, changelog.
