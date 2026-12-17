@echo off
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if errorlevel 1 (
  echo Python 3.10 or newer is required to build ClipFactory. Install Python with the py launcher.
  exit /b 1
)

if not exist "vendor\ffmpeg\bin\ffmpeg.exe" (
  echo Missing vendor\ffmpeg\bin\ffmpeg.exe. See README.md for setup.
  exit /b 1
)
if not exist "vendor\ffmpeg\bin\ffprobe.exe" (
  echo Missing vendor\ffmpeg\bin\ffprobe.exe. See README.md for setup.
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" py -3 -m venv .venv
if errorlevel 1 exit /b 1
call ".venv\Scripts\activate.bat"
python -m pip install -r requirements.txt
if errorlevel 1 exit /b 1
python -m PyInstaller --noconfirm --clean ClipFactory.spec
if errorlevel 1 exit /b 1

echo.
echo Build complete: dist\ClipFactory\ClipFactory.exe
echo Keep the entire dist\ClipFactory folder together when moving the app.
endlocal
