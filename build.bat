@echo off
REM Build a standalone twitchTTS.exe (run from the repo root).
REM Prefer the project virtual environment: the system Python may lack
REM pystray/PIL, and PyInstaller silently skips missing imports.
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    set "PY=.venv\Scripts\python.exe"
) else (
    set "PY=python"
)
%PY% -m pip install --upgrade pyinstaller
REM eSpeak NG ships inside the exe when espeak-ng\espeak-ng.exe (with its
REM espeak-ng-data folder) is present; the release workflow puts it there.
set "ESPEAK_DATA="
if exist "espeak-ng\espeak-ng.exe" set "ESPEAK_DATA=--add-data espeak-ng;espeak-ng"
%PY% -m PyInstaller --noconfirm --clean --onefile --windowed --name twitchTTS ^
  --add-data "index.html;." ^
  --add-data "styles.css;." ^
  --add-data "config.example.json;." ^
  --add-data "LICENSE.md;." ^
  --add-data "THIRD-PARTY-SOFTWARE.md;." ^
  --hidden-import app ^
  --hidden-import engine_host ^
  --hidden-import cffi ^
  --hidden-import _cffi_backend ^
  --hidden-import pystray._win32 ^
  --hidden-import piper_tts.espeakbridge ^
  --hidden-import comtypes.client ^
  %ESPEAK_DATA% ^
  --collect-data piper_tts ^
  --collect-binaries piper_tts ^
  --collect-binaries onnxruntime ^
  --exclude-module piper_tts.train ^
  --exclude-module torch ^
  twitchtts_app.py
echo.
echo Built: dist\twitchTTS.exe
