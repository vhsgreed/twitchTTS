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
REM twitchTTS.spec leaves the offline engines out of the exe and writes them
REM as download packs to dist\packs (Piper; eSpeak NG when espeak-ng\ holds
REM espeak-ng.exe, which the release workflow puts there). The exe downloads
REM the ones the user picks on first launch. For the old all-in-one exe:
REM   set TWITCHTTS_BUNDLE_ALL=1
%PY% -m PyInstaller --noconfirm --clean twitchTTS.spec || exit /b 1
echo.
echo Built: dist\twitchTTS.exe
if exist dist\packs echo Packs: dist\packs
