"""FFmpeg and FFprobe access with paths that work in Python and PyInstaller builds."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from app.core.paths import app_data_dir


class VideoError(RuntimeError):
    pass


def bundled_file(relative: str) -> Path:
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
    candidate = root / relative
    if candidate.exists():
        return candidate
    if relative.startswith("ffmpeg/"):
        development_copy = root / "vendor" / "ffmpeg" / "bin" / Path(relative).name
        if development_copy.exists():
            return development_copy
    return candidate


def executable(name: str) -> str:
    suffix = ".exe" if os.name == "nt" else ""
    bundled = bundled_file(f"ffmpeg/{name}{suffix}")
    if bundled.exists():
        return str(bundled)
    found = shutil.which(name)
    if found:
        return found
    raise VideoError(f"Не найден {name}{suffix}. Положите FFmpeg в папку сборки или установите его в PATH.")


def _run(args: list[str]) -> subprocess.CompletedProcess:
    try:
        # A GUI EXE must not attach FFmpeg/FFprobe to its parent console. On Windows
        # the inherited console control event can interrupt FFmpeg during thumbnail
        # decoding (STATUS_CONTROL_C_EXIT), leaving a misleading "moov atom not found".
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        result = subprocess.run(args, capture_output=True, timeout=90, creationflags=flags)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VideoError(f"Не удалось обработать видео: {exc}") from exc
    if result.returncode:
        def decode_output(output: bytes) -> str:
            if not output:
                return ""
            for encoding in ("utf-8", "mbcs"):
                try:
                    return output.decode(encoding).strip()
                except (UnicodeDecodeError, LookupError):
                    pass
            return output.decode("utf-8", errors="replace").strip()

        diagnostic = decode_output(result.stderr) or decode_output(result.stdout)
        command = Path(args[0]).name
        if diagnostic:
            diagnostic = diagnostic[-1000:]
            raise VideoError(f"{command} завершился с кодом {result.returncode}: {diagnostic}")
        raise VideoError(f"{command} завершился с кодом {result.returncode} без сообщения об ошибке.")
    result.stdout = result.stdout.decode("utf-8", errors="replace")
    result.stderr = result.stderr.decode("utf-8", errors="replace")
    return result


def probe_video(path: Path) -> dict:
    path = path.resolve()
    if not path.is_file():
        raise VideoError("Видео не найдено.")
    result = _run([executable("ffprobe"), "-v", "error", "-show_entries",
                   "format=duration,format_name:stream=codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate",
                   "-of", "json", str(path)])
    try:
        data = json.loads(result.stdout)
        stream = next(s for s in data.get("streams", []) if s.get("codec_type") == "video")
        dur = float(data.get("format", {}).get("duration") or 0)
        rate = stream.get("avg_frame_rate", "0/1").split("/")
        fps = float(rate[0]) / float(rate[1]) if len(rate) == 2 and float(rate[1]) else 0.0
        if dur <= 0 or not stream.get("width"):
            raise ValueError("У файла нет видеопотока или продолжительности.")
        return {"duration": dur, "width": int(stream["width"]), "height": int(stream["height"]),
                "fps": fps, "format": data.get("format", {}).get("format_name", ""),
                "codec": stream.get("codec_name", "unknown")}
    except (ValueError, TypeError, KeyError, StopIteration) as exc:
        raise VideoError("Файл не содержит пригодного видеопотока или повреждён.") from exc


def thumbnail_path(video: Path) -> Path:
    stat = video.stat()
    key = hashlib.sha256(f"{video.resolve()}|{stat.st_size}|{stat.st_mtime_ns}".encode()).hexdigest()
    return app_data_dir() / "Thumbnails" / f"{key}.jpg"


def make_thumbnail(video: Path, duration: float) -> Path:
    target = thumbnail_path(video)
    if target.is_file() and target.stat().st_size:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    result = _run([executable("ffmpeg"), "-hide_banner", "-loglevel", "error", "-ss", str(max(0, duration / 2)),
                   "-i", str(video.resolve()), "-frames:v", "1", "-vf", "scale=320:180:force_original_aspect_ratio=decrease,pad=320:180:(ow-iw)/2:(oh-ih)/2",
                   "-q:v", "4", "-y", str(target)])
    del result
    if not target.is_file() or not target.stat().st_size:
        raise VideoError("Не получилось создать миниатюру для видео.")
    return target


def inspect_and_thumbnail(video: Path) -> tuple[dict, Path]:
    metadata = probe_video(video)
    return metadata, make_thumbnail(video, metadata["duration"])
