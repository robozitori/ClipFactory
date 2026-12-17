"""Local URL-to-Shorts download and direct-to-montage workers."""
import hashlib
import json
import logging
import math
import os
import shutil
import sys
import threading
import time
import uuid
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from app.database.store import Store
from app.services.video_service import inspect_and_thumbnail
from app.workers.montage import MontageWorker, probe_media

log = logging.getLogger(__name__)


def _human_bytes(value):
    value = max(0, float(value or 0))
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if value < 1024 or unit == "ТБ":
            return f"{value:.1f} {unit}"
        value /= 1024


def _human_time(value):
    if value is None or value < 0:
        return "—"
    value = int(value)
    return f"{value // 3600:02}:{value // 60 % 60:02}:{value % 60:02}"


class _QuietLogger:
    def debug(self, _msg): pass
    def warning(self, _msg): pass
    def error(self, msg): log.warning("yt-dlp: %s", msg)


def _deno_executable():
    roots=[]
    if getattr(sys,"frozen",False):
        roots.append(Path(getattr(sys,"_MEIPASS",Path(sys.executable).parent))/"deno"/"deno.exe")
    else:
        roots.append(Path(sys.executable).resolve().parent/"deno.exe")
    roots.extend([Path(p) for p in (shutil.which("deno"),) if p])
    for path in roots:
        if path.is_file():return str(path.resolve())
    try:
        from deno import find_deno_bin
        path=Path(find_deno_bin())
        if path.is_file():return str(path.resolve())
    except Exception:
        pass
    raise RuntimeError("Не найден локальный runtime Deno для yt-dlp. Пересоберите приложение через build.bat или восстановите установку.")


class UrlVideoDownloadWorker(QThread):
    progress = Signal(object)
    completed = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, url: str, download_root: Path, database_path: Path, run_id: str):
        super().__init__()
        self.url = url.strip()
        self.download_root = Path(download_root)
        self.database_path = Path(database_path)
        self.run_id = run_id
        self.folder = self.download_root / run_id
        self._cancel = threading.Event()

    def cancel(self):
        self._cancel.set()

    def run(self):
        try:
            from yt_dlp import YoutubeDL
            from yt_dlp.utils import DownloadCancelled
            from app.workers.montage import SUPPORTED_VIDEO
            from app.services.video_service import executable

            self.folder.mkdir(parents=True, exist_ok=True)
            def hook(data):
                if self._cancel.is_set():
                    raise DownloadCancelled("Загрузка отменена пользователем")
                status = data.get("status", "downloading")
                total = data.get("total_bytes") or data.get("total_bytes_estimate")
                done = data.get("downloaded_bytes", 0)
                speed = data.get("speed")
                eta = data.get("eta")
                percent = min(100, max(0, int(100 * done / total))) if total else -1
                self.progress.emit({
                    "percent": percent, "status": status,
                    "title": Path(data.get("filename") or "Видео по ссылке").name,
                    "downloaded": _human_bytes(done),
                    "total": _human_bytes(total) if total else "размер уточняется",
                    "speed": f"{_human_bytes(speed)}/с" if speed else "—",
                    "eta": _human_time(eta),
                })

            options = {
                "format": "bv*+ba/b", "merge_output_format": "mp4",
                "outtmpl": str(self.folder / "%(title).160B-%(id)s.%(ext)s"),
                "noplaylist": True, "progress_hooks": [hook], "logger": _QuietLogger(),
                "quiet": True, "no_warnings": True, "continuedl": True,
                "ffmpeg_location": executable("ffmpeg"),
                "js_runtimes": {"deno": {"path": _deno_executable()}},
                "remote_components": ["ejs:npm"],
                "retries": 3, "fragment_retries": 3,
                "overwrites": False,
            }
            with YoutubeDL(options) as ydl:
                info = ydl.extract_info(self.url, download=False)
                if not info or info.get("_type") in {"playlist", "multi_video"}:
                    raise RuntimeError("Вставьте ссылку на отдельное видео, не на плейлист.")
                title = str(info.get("title") or "Видео по ссылке")
                self.progress.emit({"percent": 0, "status": "starting", "title": title,
                                    "downloaded": "0 Б", "total": "размер уточняется", "speed": "—", "eta": "—"})
                result = ydl.extract_info(self.url, download=True)
            if self._cancel.is_set():
                raise InterruptedError
            downloaded = None
            if result:
                try:
                    candidate = Path(ydl.prepare_filename(result))
                    if candidate.is_file(): downloaded = candidate
                    for entry in result.get("requested_downloads", []) or []:
                        candidate = Path(entry.get("filepath") or "")
                        if candidate.is_file(): downloaded = candidate
                    filepath = result.get("filepath")
                    if filepath and Path(filepath).is_file(): downloaded = Path(filepath)
                except Exception:
                    pass
            if downloaded is None:
                files = [p for p in self.folder.rglob("*") if p.is_file()
                         and p.suffix.lower() in SUPPORTED_VIDEO and not p.name.endswith(".part")]
                if not files:
                    raise RuntimeError("Загрузка завершилась, но yt-dlp не оставил доступный видеофайл.")
                downloaded = max(files, key=lambda p: p.stat().st_mtime_ns)
            metadata, thumbnail = inspect_and_thumbnail(downloaded)
            store = Store(self.database_path)
            store.add_source(downloaded, metadata, thumbnail)
            source = store.source_by_path(downloaded)
            if source is None:
                raise RuntimeError("Видео загружено, но не удалось добавить его в библиотеку исходников.")
            self.progress.emit({"percent": 100, "status": "finished", "title": source["title"],
                                "downloaded": _human_bytes(downloaded.stat().st_size),
                                "total": _human_bytes(downloaded.stat().st_size), "speed": "—", "eta": "00:00"})
            self.completed.emit(dict(source))
        except InterruptedError:
            self._cleanup_parts()
            self.cancelled.emit()
        except Exception as exc:
            if self._cancel.is_set():
                self._cleanup_parts(); self.cancelled.emit()
            else:
                log.exception("URL video download failed")
                self.failed.emit(str(exc) or exc.__class__.__name__)

    def _cleanup_parts(self):
        if self.folder.is_dir():
            for path in self.folder.rglob("*"):
                if path.is_file() and (path.name.endswith(".part") or path.suffix == ".ytdl"):
                    try: path.unlink()
                    except OSError: log.warning("Could not remove partial download %s", path)


class DirectShortsMontageWorker(QThread):
    progress = Signal(int, int, str, int, str)
    completed = Signal(object)

    def __init__(self, database_path: Path, source: dict, transcript_id: int,
                 candidates: list[dict], segments: list[dict], words: list[dict],
                 finished_folder: Path, asmr_folder: Path, banner_path: Path,
                 settings: dict, pipeline_id: str, caption_settings: dict,
                 channel_id: str = ""):
        super().__init__()
        self.database_path = Path(database_path)
        self.source = dict(source)
        self.transcript_id = int(transcript_id)
        self.candidates = [dict(row) for row in candidates]
        self.segments = [dict(row) for row in segments]
        self.words = [dict(row) for row in words]
        self.finished_folder = Path(finished_folder)
        self.asmr_folder = Path(asmr_folder)
        self.banner_path = Path(banner_path)
        self.settings = dict(settings)
        self.pipeline_id = pipeline_id
        self.caption_settings = dict(caption_settings)
        self.channel_id = str(channel_id)
        self._cancel = False
        self._renderer = None

    def cancel(self):
        self._cancel = True
        if self._renderer and self._renderer.isRunning():
            self._renderer.cancel()

    @staticmethod
    def _safe_name(value):
        import re
        value = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(value))
        return re.sub(r"\s+", " ", value).strip(" ._")[:72] or "Short"

    def run(self):
        store = Store(self.database_path)
        summary = {"total": len(self.candidates), "created": 0, "failed": 0,
                   "cancelled": False, "results": []}
        try:
            banner_stat = self.banner_path.stat()
            for index, candidate in enumerate(self.candidates):
                if self._cancel:
                    summary["cancelled"] = True; break
                title = str(candidate.get("hook") or candidate.get("description") or self.source["title"])
                start, end = float(candidate["start_time"]), float(candidate["end_time"])
                if not (20 <= end - start <= 60):
                    summary["failed"] += 1
                    summary["results"].append({"candidate_id": candidate["id"], "status": "error", "error": "Длительность вне диапазона 20–60 секунд."})
                    continue
                result_path = None
                persisted = False
                try:
                    source_path = Path(self.source["path"]).resolve()
                    source_info = probe_media(source_path)
                    if start < 0 or end > source_info["duration"] + .05:
                        raise RuntimeError("Таймкоды кандидата выходят за границы видео.")
                    local_words = []
                    for word in self.words:
                        ws, we = float(word["start"]), float(word["end"])
                        if we > start and ws < end:
                            local_words.append({"start": max(0.0, ws-start), "end": min(end-start, we-start), "text": word["text"]})
                    local_segments = []
                    for segment in self.segments:
                        ss, se = float(segment["start"]), float(segment["end"])
                        if se > start and ss < end:
                            local_segments.append({"start": max(0.0, ss-start), "end": min(end-start, se-start), "text": segment["text"]})
                    if not local_words:
                        raise RuntimeError("Для фрагмента отсутствуют точные таймкоды слов.")
                    safe = self._safe_name(Path(self.source["title"]).stem)
                    output = self.finished_folder / f"{safe}_Shorts_{self.pipeline_id[:8]}_C{int(candidate['id'])}.mp4"
                    if output.exists():
                        output = self.finished_folder / f"{output.stem}_{uuid.uuid4().hex[:6]}.mp4"
                    signature_data = {"pipeline": self.pipeline_id, "candidate": int(candidate["id"]),
                                      "transcript": self.transcript_id, "start": start, "end": end,
                                      "source_size": source_path.stat().st_size,
                                      "source_mtime": source_path.stat().st_mtime_ns,
                                      "banner_size": banner_stat.st_size, "settings": self.settings,
                                      "captions": self.caption_settings}
                    signature = hashlib.sha256(json.dumps(signature_data, sort_keys=True).encode()).hexdigest()
                    self.progress.emit(index, len(self.candidates), title, 0, "Передача исходника и таймкодов в монтаж")
                    settings = dict(self.settings); settings["subtitles"] = True
                    renderer = MontageWorker(main_path=source_path, asmr_folder=self.asmr_folder,
                        banner_path=self.banner_path, output_path=output, segments=local_segments,
                        settings=settings, preview=False, word_timestamps=local_words,
                        source_interval=(start, end), karaoke_subtitles=True,
                        caption_settings=self.caption_settings)
                    self._renderer = renderer
                    renderer.progress.connect(lambda pct, message, i=index, t=title:
                        self.progress.emit(i, len(self.candidates), t, int(pct), message))
                    renderer.start()
                    while renderer.isRunning():
                        renderer.wait(150)
                        if self._cancel: renderer.cancel()
                    renderer.wait(); self._renderer = None
                    if renderer.cancelled_flag:
                        summary["cancelled"] = True; break
                    if not renderer.result_payload or renderer.error_message:
                        raise RuntimeError(renderer.error_message or "Рендер не вернул проверенный MP4.")
                    result_path = Path(renderer.result_payload["path"]).resolve()
                    checked = probe_media(result_path)
                    if (not checked["has_audio"] or (checked["width"], checked["height"]) != (1080, 1920)
                            or not 20 <= checked["duration"] - max(1, math.ceil((end-start)/60))*probe_media(self.banner_path)["duration"] <= 60):
                        raise RuntimeError("FFprobe не подтвердил готовый ролик.")
                    store.save_pipeline_montage(self.pipeline_id, int(candidate["id"]), title,
                                                result_path, checked["duration"], signature,self.channel_id)
                    persisted = True
                    summary["created"] += 1
                    summary["results"].append({"candidate_id": candidate["id"], "status": "ready", "path": str(result_path)})
                except Exception as exc:
                    # The output is not part of the library unless both media validation
                    # and the SQLite write succeeded. Remove only this worker's new file.
                    if result_path and not persisted:
                        try:
                            result_path.unlink(missing_ok=True)
                        except OSError:
                            log.exception("Could not clean unregistered Shorts output %s", result_path)
                    summary["failed"] += 1
                    summary["results"].append({"candidate_id": candidate["id"], "status": "error", "error": str(exc)})
                    log.exception("Direct Shorts montage failed for candidate %s", candidate.get("id"))
                self.progress.emit(index+1, len(self.candidates), title, 100, "Фрагмент обработан")
        except Exception as exc:
            summary["failed"] += 1
            summary["results"].append({"status": "fatal", "error": str(exc)})
            log.exception("Direct Shorts pipeline render initialization failed")
        summary["cancelled"] = bool(summary["cancelled"] or self._cancel)
        self.completed.emit(summary)
