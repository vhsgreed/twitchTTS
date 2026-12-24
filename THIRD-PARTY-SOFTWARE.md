# Third-Party Notices

Twitch TTS Engine (MIT License) bundles and depends on the following
open-source components. Their licenses are reproduced or linked below in
accordance with their terms.

## Runtime dependencies

| Component | License | Used for |
|---|---|---|
| [edge-tts](https://github.com/rany2/edge-tts) | **LGPL-3.0** (except `src/edge_tts/srt_composer.py`, MIT) | Neural speech synthesis |
| [pygame-ce](https://github.com/pygame-community/pygame-ce) | **LGPL-2.1** | Host-audio playback |
| [aiohttp](https://github.com/aio-libs/aiohttp) | Apache-2.0 / MIT (dual) | Async HTTP in edge-tts |
| [pystray](https://github.com/moses-palmer/pystray) | MIT | System tray icon |
| [Pillow](https://github.com/python-pillow/Pillow) | HPND (MIT-like) | Tray icon drawing |
| [miniaudio](https://github.com/irmen/miniaudio) | MIT (public domain core) | MP3 decoding for host audio |
| [piper-tts](https://github.com/OHF-Voice/piper1-gpl) | **GPL-3.0-or-later** (bundles espeak-ng data, GPL-3.0) | Offline neural speech synthesis |
| [ONNX Runtime](https://github.com/microsoft/onnxruntime) | MIT | Runs the Piper, Kitten and Pocket models |
| [NumPy](https://github.com/numpy/numpy) | BSD-3-Clause | Audio arrays in Piper, Kitten and Pocket |

[eSpeak NG](https://github.com/espeak-ng/espeak-ng) (**GPL-3.0-or-later**)
is an optional engine. The app runs the separate `espeak-ng` program,
without linking to it. On Linux the user installs it from their package
manager. On Windows it is an optional download (`twitchTTS-espeak-win64.zip`
on each release): an unmodified copy of the official eSpeak NG 1.52.0
Windows build (program, library and voice data) from
[its release](https://github.com/espeak-ng/espeak-ng/releases/tag/1.52.0);
its source code is available there under GPL-3.0-or-later.

[comtypes](https://github.com/enthought/comtypes) (MIT) speaks the Windows
SAPI voices in-process in the Windows build.

Piper voice models are downloaded at runtime, not bundled. Each has its own
dataset license (see its `MODEL_CARD` on Hugging Face); the default
`en_US-joe-medium` is CC0.

The Kitten and Pocket models are also downloaded at runtime, when picked:

- [Kitten TTS 2 Nano](https://github.com/KittenML/KittenTTS) by KittenML:
  Apache-2.0. `kitten_engine.py` maps phonemes the way
  [misaki](https://github.com/hexgrad/misaki) (Apache-2.0) does.
- [Pocket TTS](https://github.com/kyutai-labs/pocket-tts) by Kyutai: CC BY 4.0,
  in the [ONNX export](https://huggingface.co/KevinAHM/pocket-tts-onnx) by
  KevinAHM. Its voices come from
  [kyutai/tts-voices](https://huggingface.co/kyutai/tts-voices): Alba by Alba
  MacKenna (CC BY 4.0); Anna, Azelma, Charles, Eponine, Eve, Fantine, George,
  Jane, Mary, Michael, Paul and Vera from the
  [VCTK corpus](https://datashare.ed.ac.uk/handle/10283/3443) (CC BY 4.0);
  Bill, Caro, Javert, Marius, Peter and Stuart (CC0).

## GPL notice (Windows downloads)

`twitchTTS.exe` does not contain piper-tts or eSpeak NG. They are optional
downloads published next to it on each release:

- `twitchTTS-piper-win64.zip` and `twitchTTS-piper-languages-win64.zip`
  hold piper-tts (GPL-3.0-or-later, with espeak-ng data), ONNX Runtime
  (MIT) and NumPy (BSD-3-Clause), unmodified as published on PyPI. The
  Piper download is distributed under the terms of the GPL-3.0.
- `twitchTTS-espeak-win64.zip` holds eSpeak NG (GPL-3.0-or-later).

The complete corresponding source is this repository plus the unmodified
upstream packages listed above; this project's own source code remains
MIT-licensed.

- GPL-3.0: <https://www.gnu.org/licenses/gpl-3.0.txt>

## LGPL notices

**edge-tts** and **pygame-ce** are licensed under the GNU Lesser General
Public License. You can use, study, share and modify Twitch TTS Engine
under the MIT License, and the LGPL components remain licensed under the
LGPL. In particular:

- The full license texts are available at:
  - LGPL-3.0: <https://www.gnu.org/licenses/lgpl-3.0.txt>
  - LGPL-2.1: <https://www.gnu.org/licenses/old-licenses/lgpl-2.1.txt>
- Source code for the LGPL components is available from their upstream
  repositories listed above, and this project's source is public at
  <https://github.com/vhsgreed/twitchTTS>, satisfying the requirement to
  permit relinking/replacing the libraries.
- No modifications are made to the LGPL components; they are used
  unmodified via their public APIs.

## MIT license (this project)

```text
MIT License

Copyright (c) 2026 karlsune

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
