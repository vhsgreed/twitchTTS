# Twitch TTS: free text-to-speech for Twitch chat

**Twitch TTS reads your Twitch chat out loud.** It is a free, open-source
desktop app for Windows and Linux: type your channel name, and every chat
message (or only `!tts` messages) is spoken through your speakers, so OBS or
Streamlabs picks it up with your desktop audio. It needs no Twitch login, no
API key and no account, and its default voices run offline on your own PC.

![License: MIT](https://img.shields.io/badge/license-MIT-blue)
![Version](https://img.shields.io/badge/version-0.6.0-green)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux-important)

**[Download twitchTTS.exe for Windows](https://github.com/vhsgreed/twitchTTS/releases/latest/download/twitchTTS.exe)**
· [All releases](https://github.com/vhsgreed/twitchTTS/releases)
· [Linux install](#linux)

## How to add text-to-speech to your Twitch stream

1. **Download** [`twitchTTS.exe`](https://github.com/vhsgreed/twitchTTS/releases/latest/download/twitchTTS.exe)
   (Windows) and run it. Nothing to install. On Linux, run
   [`./install_linux.sh`](#linux).
2. **Set your channel.** Open **Options...**, type your Twitch channel name
   under General, and click **Save & Restart**. The app joins your chat
   anonymously, so you never log in or create a Twitch developer app.
3. **Pick who gets read.** By default, viewers trigger speech with
   `!tts hello stream`. To read every chat message, untick **Require
   command prefix** under Options... > General.
4. **Pick a voice.** Choose an engine and voice in the main window: natural
   offline voices (Piper), Windows' built-in voices, a light robotic voice
   (eSpeak NG), or Microsoft's cloud voices. The app remembers your choice.
   Viewers can choose their own with `!voice <name>`.
5. **Put it on stream.** The speech plays through your default speakers, so
   it is in your stream as soon as OBS Studio or Streamlabs
   captures desktop audio. To control its volume separately, use OBS's
   *Application Audio Capture* source on `twitchTTS.exe`.

The app minimizes to the tray and keeps reading chat. Mute or skip a
message from the window or the tray icon.

## Features

- **Anonymous Twitch IRC** — no Twitch developer account or tokens needed
- **Local engines first** — offline neural voices via
  [Piper](https://github.com/OHF-Voice/piper1-gpl) (default, Windows and
  Linux), the built-in Windows SAPI voices, and
  [eSpeak NG](https://github.com/espeak-ng/espeak-ng), a classic
  lightweight voice for Linux and low-memory machines. Cloud neural voices via
  [edge-tts](https://github.com/rany2/edge-tts) are optional; switch live
  in the app
- **Automatic fallback** — when an engine fails, the message is spoken with
  the next one (Piper, then Windows SAPI, then eSpeak NG, then edge-tts)
  instead of dropped
- **Desktop app (Windows, Linux)** — one light/dark look on Windows, KDE,
  GNOME and XFCE that follows your system setting; control panel with mute/skip, voice + engine selector,
  volume, now-playing, live log, and an Options page for configuration
- **Minimizable** to tray!
- **Viewer voice command** — `!voice <name>` lets viewers pick their own
  voice, remembered per user across restarts
- **Chat reading** — announces each viewer's first message of the session
  ("godlikesac joined the chat and says: ...") and reads names when several
  people are chatting, only when the speaker changes; templates editable
- **Host audio playback** — bounded queue, skip, live volume/mute
- **Content sanitization** — strips Twitch/BTTV/FFZ/7TV emotes, emojis, and
  URLs before synthesis
- **Config-driven rules** — command prefix, special users, per-user cooldown,
  message length limit
- **Local-only API** — all endpoints reject non-loopback origins

## Quick start

### Standalone exe (recommended)

Download `twitchTTS.exe` from the [latest release](https://github.com/vhsgreed/twitchTTS/releases)
and run it. First launch creates `config.json` in `%APPDATA%\TwitchTTS`
and asks which offline voices to download (see
[Downloads](#downloads-engines-and-voices)); until they arrive, messages are
spoken with the built-in Windows voice. Then use **Options...** to set your
channel.

### Downloads: engines and voices

The exe holds only the app, the Windows voices and the Microsoft online
voices. The offline engines are separate downloads, so you fetch only what
you use:

| Download | Size | What for |
|---|---|---|
| Piper engine | ~36 MB | Natural offline voices (needs at least one voice) |
| Each Piper voice | 20-120 MB | One voice in one language and quality |
| Piper Arabic, Hebrew and Lithuanian support | ~25 MB | Fetched with the first voice in those languages |
| eSpeak NG | ~12 MB | Light robotic voice in 100+ languages |

On first launch the **Choose your voices** window ticks the Piper engine and
the default voice; pick a language to tick other voices, or **Skip** to use
the built-in voices only. Change it any time with **Downloads...** in the
main window or **Options... > Voice > Manage downloads**: tick to download,
untick to delete. Each download is checked before it is kept: engines
against the SHA-256 built into the exe, voices against the size and MD5 in
the piper-voices catalog. Engines live in `%APPDATA%\TwitchTTS\engines`,
voices in `%APPDATA%\TwitchTTS\piper-voices`. When you update the exe, the
engines you had are fetched again only if they changed.

### Linux

Clone the repository, run `./install_linux.sh`, then open **Twitch TTS** from the app menu. On a
machine with little memory, run `./install_linux.sh --light` to skip Piper
and speak with eSpeak NG only. See
[Linux / headless server](#linux--headless-server).

### From source

```bash
pip install -r requirements.txt
python twitchtts_app.py
```

The edge-tts voices need `edge-tts>=7.4.2`: Microsoft's speech service rejects
older edge-tts releases with `403 Invalid response status`. A daily
workflow raises this pin when a newer edge-tts passes a synthesis test;
upgrade with `pip install -U edge-tts`.

Or double-click `start_tts.bat` (prefers the project venv). At minimum set
your channel in `config.json` (auto-created from `config.example.json`):

```json
{ "twitch_channel": "your_channel_name" }
```

> **One instance only.** Launching a second copy focuses the already-running
> window instead of starting a second engine. Closing the window minimizes to
> tray by default — use **Exit** from the tray menu to quit.

## The app window

| Control | Function |
|---|---|
| **Mute / Skip** | Mute host audio / skip the current message |
| **Voice** | Select the active voice (neural or system) |
| **Engine** | Switch between Piper (offline), System (SAPI, offline, Windows), eSpeak NG (offline, light), Kitten and Pocket (offline), Neural (edge-tts, cloud) and Azure Speech (cloud, your key) |
| **Volume** | Vertical slider; adjusts host playback volume |
| **Now Playing** | Current message + queue depth |
| **Engine Log** | Real-time status |
| **About** | Version, license, third-party software |
| **Options...** | Edit config from the GUI, in tabs: General, Voice, Chat reading, Audio ("Save & Restart" applies immediately) |

## Tray Icon

 - **Left click** maximizes program
 - **Right click** small curtain menu
 - Tray icon changes color to represent different states of operation.

| Icon | Meaning |
|-----|----------|
| 🟢 | Engine is OK (normal operation) |
| 🟡 | Engine starting (API not up or chat not connected yet) |
| 🔴 | Engine error |
| ⚪ | Engine is offline |
| 🔇 |	Muted active |

## Configuration

`config.json` lives next to the sources when running from a checkout, or in
`%APPDATA%\TwitchTTS\config.json` for the exe. Edit it via **Options...**
instead of by hand.

| Key | Default | Description |
|---|---|---|
| `twitch_channel` | `your_channel_name` | Target Twitch channel |
| `http_port` / `stream_port` | `8080` / `8081` | API / SSE stream ports |
| `web_ui` | `false` | Serve the browser page at `http://localhost:8080/`. Off by default: the app window does not need it. It is served anyway when host audio is unavailable, since the browser then plays the audio |
| `tts_voice` | `en-US-JennyNeural` | edge-tts voice |
| `tts_mode` | `piper` | `piper` (offline neural), `system` (offline SAPI, Windows), `espeak` (offline eSpeak NG, light), `kitten` or `pocket` (offline neural), `edge` (cloud) or `azure` (cloud, your key) |
| `tts_fallback` | `true` | When the active engine fails, try the others (Piper -> SAPI -> eSpeak NG -> edge) |
| `piper_voice` | `en_US-joe-medium` | Piper voice; any name from the [voice list](https://huggingface.co/rhasspy/piper-voices) |
| `system_voice` | `""` | Windows SAPI voice; empty = Windows default |
| `espeak_voice` | `en-us` | eSpeak NG voice: a language code (`en-gb`, `de`, ...), optionally with a variant (`en-us+f3`) |
| `espeak_rate` | `175` | eSpeak NG speed in words per minute (80-450) |
| `kitten_voice` | `Danny` | Kitten voice name, as shown in Options |
| `pocket_voice` | `Alba` | Pocket voice name, as shown in Options |
| `azure_voice` | `en-US-JennyNeural` | Azure voice, optionally with a style (`en-US-JennyNeural#whispering`) |
| `piper_auto_download` | `true` | Download the Piper voice (~60 MB) on first run |
| `command_prefix` | `!tts` | Prefix for speech-eligible messages |
| `require_prefix` | `true` | `false` reads every chat message, prefix or not |
| `special_users` | `[]` | Users who speak without prefix and bypass cooldown |
| `cooldown_seconds` | `3` | Per-user cooldown between messages |
| `max_chars` | `200` | Max accepted message length |
| `close_to_tray` | `true` | Close button minimizes to tray |
| `ui_theme` | `"auto"` | Window look: `auto` follows the system light/dark setting, or `light` / `dark` |
| `announce_first_chatters` | `true` | Prefix a viewer's first message of the session with `announce_template` |
| `announce_template` | `{user} joined the chat and says:` | `{user}` is the chatter's name |
| `speak_names` | `auto` | `off`, `auto` (name read on speaker change while 2+ people chat) or `always` |
| `speak_names_template` | `{user} says:` | Name prefix for `speak_names` |
| `multi_chatter_window_seconds` | `90` | `auto` treats chat as multi-chatter while 2+ users chatted within this window |
| `twitch_events.enabled` | `false` | Read Twitch alerts aloud (needs **Sign in with Twitch**) |
| `twitch_events.events` | all `true` | Per alert: `follow`, `sub`, `resub`, `gift`, `cheer`, `raid`, `redeem` |
| `twitch_events.read_messages` | `true` | Read the viewer's resub, cheer and redeem text after the alert |
| `twitch_events.min_bits` | `1` | Cheers below this are not read |
| `twitch_events.templates` | `{}` | Custom wording per alert, e.g. `{"raid": "Raid from {user}!"}` |
| `twitch_client_id` | `""` | Twitch app client ID for sign-in; empty uses the app's own |
| `audio.*` | `enabled: true, volume: 0.8, muted: false, queue_size: 50` | Host playback |

## Choosing an engine

| Engine | Runs | Good for |
|---|---|---|
| **Piper** (default) | On your PC, offline | Natural-sounding voices without a cloud service |
| **System** (Windows SAPI) | On your PC, offline | Low-memory PCs: no voice model to load |
| **eSpeak NG** | On your PC, offline | Linux and low-memory PCs: a classic, robotic-sounding voice that needs a few MB of RAM only while speaking |
| **Kitten** | On your PC, offline | Lively voices from a very small model: 8 languages, about 110 MB of memory |
| **Pocket** | On your PC, offline | Natural English voices, about a second per message and 260-500 MB of memory |
| **Neural** (edge-tts) | Microsoft's cloud | The widest choice of voices and languages |
| **Azure Speech** | Microsoft's cloud, your own key | The official service, with speaking styles such as whispering and shouting |

edge-tts relies on an unofficial Microsoft endpoint that can change without
notice, which is why the local engines come first. It sends the message
text to Microsoft. With `tts_fallback` on, that also happens when every
local engine fails; turn it off to stay fully offline.

On a low-memory PC, pick **System** (Windows) or **eSpeak NG** (Linux or
Windows). Only the engine you picked is in memory, and on Piper only one
voice model. Fallback engines load only when the active engine actually
fails, and a Piper model loaded that way is unloaded again once the active
engine works. Switching engines unloads the old one and holds the chat
queue until the new one is ready; no messages are dropped. Piper runs in
its own helper process (`twitchtts-piper`), which ends when you switch
away, so all of Piper's memory goes back. If that helper ever crashes or
hangs, that message is spoken by the fallback engine and the next one
starts a fresh helper. edge-tts, once used, stays loaded until the app
restarts (Python cannot unload it).

## Kitten and Pocket

Both need the Piper engine installed (they run on its libraries), nothing
else. Pick one under Engine and it downloads its default voice; pick another
voice in **Options... > Voice** and that one downloads when you save. The
files go into `voice-models/` next to `config.json`, each checked against a
SHA-256 built into the app.

- [Kitten TTS 2 Nano](https://github.com/KittenML/KittenTTS): Apache-2.0.
- [Pocket TTS](https://github.com/kyutai-labs/pocket-tts): model CC BY 4.0,
  voices CC BY 4.0 or CC0.

## Azure Speech

The official Microsoft service, with your own key. The free tier (F0) covers
500,000 characters a month.

1. In the [Azure portal](https://portal.azure.com), create a **Speech**
   resource and pick the **Free F0** tier.
2. Open its **Keys and Endpoint** page and copy **KEY 1** and the region.
3. In the app, open **Options... > Voice**, set Engine to **Azure Speech**,
   paste both and press **Check and save key**.
4. Pick a voice and press **Save**.

The key is stored in `azure_speech.json` next to `config.json` and is sent
only to Azure. Do not share that file. The voice list comes from your
region, so it shows what that region offers; HD voices, which are billed
separately, are left out. When Azure fails or the month's characters are
used up, the usual fallback engines speak instead.

## Lightweight voice (eSpeak NG)

[eSpeak NG](https://github.com/espeak-ng/espeak-ng) is a free, open-source
(GPL-3.0) formant synthesizer: it computes speech from rules instead of
running a neural model, so there is nothing to download or keep in memory.
Each message starts a short-lived `espeak-ng` process of a few MB that
exits when the audio is ready. It speaks over 100 languages; voices sound
robotic, but are clear at chat speed.

- **Linux**: `install_linux.sh` installs it (`apt`, `dnf` or `pacman`), or
  run `sudo apt install espeak-ng` yourself.
- **Windows**: tick eSpeak NG in **Downloads...** (~12 MB, the official
  1.52.0 Windows build) and it appears under Engine. From source, install the `.msi`
  from the [eSpeak NG releases](https://github.com/espeak-ng/espeak-ng/releases);
  the app finds it in `Program Files`.

Set a different program path with the `TWITCHTTS_ESPEAK` environment
variable. Pick a voice in **Options... > Voice**, or type a language code
with a variant, such as `en-us+f3` (a female variant), into the Voice box.

Updating keeps the engine already set in your `config.json`.

## Offline voices (Piper)

Piper runs on the CPU (about 0.15 s for a 100-character message on a
laptop-class CPU) and needs no internet once its voice is downloaded. Voices
go into `piper-voices/` next to `config.json`: the Windows exe asks which
on first launch, and a source or Linux install downloads `piper_voice`
(~60 MB) on first start. To change voice, open **Options... > Voice**, set Engine to
Piper, pick a **Voice quality** (Extra low, Low, Medium, High; each shows
how many voices it has), then a voice: the list shows each model's size and
which ones are installed. The voice downloads when you save. Smaller
qualities sound rougher but load faster and use less memory. You can still
type any name from the
[voice list](https://huggingface.co/rhasspy/piper-voices).

Voices carry their own dataset licenses. The default, `en_US-joe-medium`, is
CC0. Some voices (for example `ryan`, `hfc_*`) are CC BY-NC-SA, i.e. not for
monetized streams; check the voice's `MODEL_CARD` before using it.

## Chat reading

A "session" runs from engine start (an IRC reconnect does not reset it).
**Options... > Chat reading > Reset session** starts a new one without
restarting, e.g. for a new stream.

- **First-time chatters:** the first message from each viewer is read as
  "godlikesac joined the chat and says: hello". Twitch's own join events are
  batched, delayed and include lurkers, so the announcement rides on the
  first message instead.
- **Names (`auto`):** while only one person is chatting, messages are read
  plainly. Once two or more users have chatted within the window, the name
  is read whenever the speaker changes ("godlikesac says: ...", "ddexter
  says: ..."); repeated messages from the same person are not re-named. When
  the others go quiet past the window, names stop again. The decision is
  made at playback time, so it follows what the audience hears.
- A join announcement replaces the name prefix, never both.
- Names are read the easy way: underscores become spaces and trailing
  digits are dropped (`xx_dexter_420` -> "xx dexter").

## Twitch alerts (follows, subs, bits, raids, redeems)

Twitch TTS can also read your alerts aloud: "test raider is raiding with 42
viewers!", "Fan cheered 100 bits! great run". Your alert sounds and
animations stay in your existing alert box in OBS (Streamlabs,
StreamElements or Twitch's own); this only adds the voice.

1. Open **Options... > Twitch alerts** and tick **Read Twitch alerts aloud**.
2. Click **Sign in with Twitch**. Your browser opens twitch.tv/activate with a
   short code; approve it. You sign in once; the app refreshes the token on
   its own. Chat reading still needs no login.
3. Pick the alerts to read and edit their wording. **Test** speaks a sample.

| Alert | Default wording | Fields |
|---|---|---|
| Follows | `{user} just followed!` | `{user}` |
| New subs | `{user} just subscribed!` | `{user}` |
| Resubs | `{user} resubscribed for {months} months!` + their message | `{user}`, `{months}` |
| Gift subs | `{user} gifted {subs}!` ("a sub", "5 subs") | `{user}`, `{subs}`, `{count}` |
| Bits | `{user} cheered {bits} bits!` + their message | `{user}`, `{bits}` |
| Raids | `{user} is raiding with {viewers} viewers!` | `{user}`, `{viewers}` |
| Channel point redeems | `{user} redeemed {reward}!` + their text | `{user}`, `{reward}` |

**Nothing is read twice.** A gift of five subs is read once, not once per
recipient. While bits or redeem alerts are on, the chat copy of a cheer or
a redeem is not read again by chat reading. If your alert box already reads
messages with its own TTS, untick **Read viewer messages** (or that alert).

It uses Twitch [EventSub](https://dev.twitch.tv/docs/eventsub/) over a
WebSocket, which is free: alerts for your own channel cost nothing against
Twitch's limits, and no server or open port is needed. The token is kept in
`twitch_auth.json` next to `config.json` (never in `config.json`), and
**Sign out** revokes it.

## Chat commands

| Command | Who | Effect |
|---|---|---|
| `!tts <text>` | everyone | Speaks `<text>` (prefix configurable) |
| `!voice <name>` | everyone | Sets your personal voice |
| `!voice` | everyone | Reports your current voice |
| `!voice reset` | everyone | Clears your personal voice |

Voice names match loosely (`en-us-aria-neural` == `en-US-AriaNeural`).
Per-user voices are stored in `user_voices.json` next to `config.json` and
apply to host-audio playback only.

## Building the exe

Run `build.bat` → produces `dist/twitchTTS.exe`. The window and the engine
run in one process; `twitchTTS.exe --engine` runs the engine alone, without
a window.

## Linux / headless server

The app runs on Linux: the full tray app on desktop (needs an X display or
XWayland, python3-tk, and python3-gi for the tray right-click menu; left click
opens the window, right click shows Open/Mute/About/Exit as on Windows), or a headless engine service on servers.
Windows-only bits: SAPI system voices (the engine uses Piper or eSpeak NG
instead and the mode selector hides "System (offline)") and host-audio playback on
headless machines (audio plays in the browser UI instead).

```bash
# installs everything into a venv. On a desktop it adds a "Twitch TTS"
# launcher to the app menu (pin it to the dock); on a headless box it sets
# up a systemd user service instead (Ubuntu/Debian-ish):
./install_linux.sh
# low-memory machine: eSpeak NG only, no Piper/onnxruntime
./install_linux.sh --light

# desktop: open "Twitch TTS" from the app menu, or from a terminal:
~/.local/share/twitchtts/venv/bin/python twitchtts_app.py

# remove launcher, icon, venv and service (keeps the checkout + config):
./uninstall_linux.sh

# headless logs:
journalctl --user -u twitchtts -f
```

Config is `config.json` next to the sources (auto-created on first run).
The engine binds to `127.0.0.1` — from another machine, set `"web_ui": true`
(unless the server has no audio device, where the page is on anyway), use an
SSH tunnel and open `http://localhost:8080/index.html`:

```bash
ssh -L 8080:localhost:8080 -L 8081:localhost:8081 user@server
```

## FAQ

**How do I make Twitch chat talk / read messages out loud?**
Run Twitch TTS, set your channel name in Options, and chat messages that
start with `!tts` are spoken through your speakers (or every message, with
**Require command prefix** off). See
[How to add text-to-speech to your Twitch stream](#how-to-add-text-to-speech-to-your-twitch-stream).

**Is it free? Do I need a Twitch API key or to log in?**
It is free and open source (MIT). It connects to Twitch chat anonymously
as a read-only guest, so there is no login, OAuth token, API key or bot
account.

**Does it work with OBS Studio and Streamlabs?**
Yes. The voice plays on your PC's speakers, which OBS and Streamlabs
capture with desktop audio. No browser source or plugin is needed.

**Does it work offline? Is chat sent to a cloud service?**
The default Piper voices, Kitten, Pocket, Windows voices and eSpeak NG run
entirely on your PC. Only the optional Neural (edge-tts) and Azure Speech
engines send text to Microsoft. Azure is used only when you pick it; turn
`tts_fallback` off to make sure edge-tts is never used either.

**Can viewers pick their own voice?**
Yes: `!voice <name>` sets a personal voice that is remembered across
streams, `!voice reset` clears it.

**Does it read emotes, emoji and links?**
No. Twitch, BTTV, FFZ and 7TV emotes, emoji and URLs are removed before
speaking, and messages are capped in length, with a per-user cooldown.

**Does it work on Linux or a server?**
Yes: a tray app on Linux desktops, or a headless service with a browser UI.
See [Linux](#linux).

**Can I use it for a Twitch channel I do not own?**
Yes, it reads any public channel's chat, for example to listen to chat
while away from the screen.

## Architecture

- `app.py` — asyncio service: anonymous Twitch IRC, HTTP API (`http_port`),
  SSE event stream (`stream_port`)
- `audio.py` — `AudioPlayer` queue thread (pygame-ce) with skip/clear, live
  volume/mute, and 5 ms fade in/out
- `emotes.py` / `sanitize.py` — BTTV/FFZ/7TV emote loading and text cleaning
- `piper_engine.py` — optional Piper engine: voice download, loading, WAV synthesis
- `kitten_engine.py` / `pocket_engine.py` — optional Kitten and Pocket engines
- `helper_process.py` / `model_files.py` — what the neural engines share: the
  helper process, and pinned model downloads
- `azure_engine.py` — Azure Speech over REST: key storage, voice list, synthesis
- `espeak_engine.py` — optional eSpeak NG engine: calls the `espeak-ng` program for WAV
- `twitch_events.py` — Twitch alerts: device-code sign-in, EventSub
  WebSocket, alert wording
- `announce.py` — `SpeakerTracker`: first-chatter announcements and speaker names
- `config.py` — config path resolution (repo dir for source, `%APPDATA%` for exe)
- `twitchtts_app.py` — tray shell / control window; single-instance guard
- `engine_host.py` — runs `app.py` on a thread of the window's process;
  starts, stops and restarts it in place

SSE events: `log`, `voices`, `voice`, `chat`, `now_playing`, `control`.
API routes (loopback-only): `/api/voices`, `/api/tts`, `/api/config` (GET/POST),
`/api/status`, `/api/control`, `/api/voice`, `/api/piper/catalog`,
`/api/packs` (GET: downloadable engines and their state; POST
`{"install": ["piper", "espeak"]}` downloads them in the background),
`/api/twitch/status` (GET), `/api/twitch/login`, `/api/twitch/logout`,
`/api/twitch/test` (POST), `/api/azure` (POST: save or remove the key; it is
never returned).

## License

Source code: MIT — see [LICENSE.md](LICENSE.md). The Windows exe no longer
contains piper-tts; the Piper engine download (GPL-3.0-or-later) and the
eSpeak NG download (GPL-3.0-or-later) are distributed under the GPL-3.0.
Bundled dependencies and their licenses are listed in
[THIRD-PARTY-SOFTWARE.md](THIRD-PARTY-SOFTWARE.md).

## Links

Part of the [vhsgreed](https://vhsgreed.win) toolset: data, code, and methods in the open.
