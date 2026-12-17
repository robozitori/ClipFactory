# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from PyInstaller.utils.hooks import collect_all

root = Path(SPECPATH)
ffmpeg_dir = root / "vendor" / "ffmpeg" / "bin"
required = [ffmpeg_dir / "ffmpeg.exe", ffmpeg_dir / "ffprobe.exe"]
missing = [str(path) for path in required if not path.is_file()]
if missing:
    raise SystemExit("Missing bundled FFmpeg executable(s): " + ", ".join(missing))

whisper_datas = []
whisper_binaries = []
whisper_hiddenimports = []
for package in ("faster_whisper", "ctranslate2", "av", "huggingface_hub", "tokenizers", "onnxruntime", "yt_dlp", "yt_dlp_ejs", "deno"):
    package_datas, package_binaries, package_hiddenimports = collect_all(package)
    whisper_datas += package_datas
    whisper_binaries += package_binaries
    whisper_hiddenimports += package_hiddenimports
youtube_datas = []
youtube_binaries = []
youtube_hiddenimports = []
for package in ("googleapiclient", "google_auth_oauthlib", "google.auth", "google.oauth2", "httplib2", "tzdata"):
    package_datas, package_binaries, package_hiddenimports = collect_all(package)
    youtube_datas += package_datas
    youtube_binaries += package_binaries
    youtube_hiddenimports += package_hiddenimports
deno_binary = root / ".venv" / "Scripts" / "deno.exe"
if not deno_binary.is_file():
    raise SystemExit("Missing bundled Deno runtime. Install requirements.txt before building.")
whisper_binaries.append((str(deno_binary), "deno"))

a = Analysis(
    [str(root / "main.py")],
    pathex=[str(root)],
    binaries=whisper_binaries + youtube_binaries,
    datas=[(str(path), "ffmpeg") for path in required] + [(str(root / "assets" / "icons" / "clipfactory.ico"), "assets/icons")] + whisper_datas + youtube_datas,
    hiddenimports=["PySide6.QtMultimedia", "PySide6.QtMultimediaWidgets", "google_auth_httplib2"] + whisper_hiddenimports + youtube_hiddenimports,
    hookspath=[], hooksconfig={}, runtime_hooks=[str(root / "build_support" / "qt_dll_path.py")], excludes=["tkinter", "matplotlib"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="ClipFactory", debug=False,
          bootloader_ignore_signals=False, strip=False, upx=False, console=False,
          disable_windowed_traceback=False, icon=str(root / "assets" / "icons" / "clipfactory.ico"))
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="ClipFactory")
