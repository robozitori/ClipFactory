"""Watermark cleanup followed by the normal ClipFactory montage, without captions."""
import hashlib
import json
import logging
import math
import os
import re
import subprocess
import uuid
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from app.database.store import Store
from app.services.video_service import executable
from app.workers.montage import MontageWorker, probe_media

log = logging.getLogger(__name__)


class AlternateMontageQueueWorker(QThread):
    progress = Signal(int, int, str, int, str)
    item_finished = Signal(int, str, bool)
    completed = Signal(object)

    def __init__(self, db_path: Path, jobs: list[dict], prepared_folder: Path,
                 finished_folder: Path, asmr_folder: Path, banner_path: Path,
                 settings: dict):
        super().__init__()
        self.db_path = Path(db_path)
        self.jobs = [dict(job) for job in jobs]
        self.prepared_folder = Path(prepared_folder)
        self.finished_folder = Path(finished_folder)
        self.asmr_folder = Path(asmr_folder)
        self.banner_path = Path(banner_path)
        self.settings = dict(settings)
        self.settings["subtitles"] = False
        self._cancel = False
        self._process = None
        self._renderer = None
        self.summary = None

    def cancel(self):
        self._cancel = True
        if self._process and self._process.poll() is None:
            self._process.terminate()
        if self._renderer and self._renderer.isRunning():
            self._renderer.cancel()

    def _check_cancel(self):
        if self._cancel:
            raise InterruptedError

    @staticmethod
    def _safe_name(value: str) -> str:
        value = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(value))
        value = re.sub(r"\s+", " ", value).strip(" ._")[:72].rstrip(" .")
        return value or "Нарезка"

    def _valid_prepared(self, path: Path, source_info: dict) -> bool:
        try:
            info = probe_media(path)
            return (info["has_audio"]
                    and (info["width"], info["height"]) == (source_info["width"], source_info["height"])
                    and info["video_codec"] == "h264"
                    and abs(info["video_duration"] - (source_info["video_duration"] - 2.0)) <= 0.04)
        except Exception:
            return False

    def _clean_watermark(self, clip: dict, source: Path, source_info: dict,
                         prepared: Path, index: int, total: int, title: str):
        target_duration = source_info["video_duration"] - 2.0
        if target_duration <= 1.0:
            raise RuntimeError("Слишком короткое видео после удаления двухсекундной заставки.")
        if self._valid_prepared(prepared, source_info):
            return
        self.prepared_folder.mkdir(parents=True, exist_ok=True)
        temp = prepared.with_name(f".{prepared.stem}.{uuid.uuid4().hex}.partial.mp4")
        width, height = source_info["width"], source_info["height"]
        # Coordinates are the verified TEST_overlay_delogo rectangle at 720x1280;
        # scale the same relative rectangle for other source sizes.
        x = round(82 * width / 720)
        y = round(296 * height / 1280)
        w = max(2, round(184 * width / 720))
        h = max(2, round(84 * height / 1280))
        x = max(0, min(width - w, x)); y = max(0, min(height - h, y))
        fps = max(1, round(source_info["fps"] or 60))
        command = [executable("ffmpeg"), "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
                   "-i", str(source.resolve()), "-map", "0:v:0", "-map", "0:a:0",
                   "-vf", f"delogo=x={x}:y={y}:w={w}:h={h}:show=0",
                   "-t", f"{target_duration:.6f}", "-c:v", "libx264", "-preset", "medium",
                   "-crf", "18", "-pix_fmt", "yuv420p", "-r", str(fps), "-c:a", "copy",
                   "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", str(temp)]
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self._process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         text=True, encoding="utf-8", errors="replace", creationflags=flags)
        diagnostics = []
        for line in iter(self._process.stdout.readline, ""):
            if self._cancel:
                self._process.terminate()
                break
            line = line.strip()
            if line.startswith("out_time="):
                try:
                    hms = line.split("=", 1)[1].split(":")
                    elapsed = int(hms[0]) * 3600 + int(hms[1]) * 60 + float(hms[2])
                    pct = min(94, int(8 + elapsed * 82 / target_duration))
                    self.progress.emit(index, total, title, pct, "Удаление водяного знака и финальной заставки")
                except (ValueError, IndexError):
                    pass
            elif line:
                diagnostics.append(line); diagnostics = diagnostics[-20:]
        return_code = self._process.wait(); self._process = None
        try:
            self._check_cancel()
        except InterruptedError:
            temp.unlink(missing_ok=True)
            raise
        if return_code or not temp.is_file():
            temp.unlink(missing_ok=True)
            raise RuntimeError("FFmpeg не создал очищенный файл: " + "\n".join(diagnostics[-8:]))
        try:
            info = probe_media(temp)
            if (not info["has_audio"] or (info["width"], info["height"]) != (width, height)
                    or abs(info["video_duration"] - target_duration) > 0.04):
                raise RuntimeError("Очищенный файл не прошёл проверку разрешения, аудио или длительности.")
            prepared.parent.mkdir(parents=True, exist_ok=True)
            os.replace(temp, prepared)
        except Exception:
            temp.unlink(missing_ok=True)
            raise
        Store(self.db_path).update_alternate_clip(int(clip["id"]), prepared_path=str(prepared))

    def run(self):
        store = Store(self.db_path)
        total = len(self.jobs)
        summary = {"total": total, "mounted": 0, "failed": 0, "already_mounted": 0,
                   "cancelled": False, "results": []}
        try:
            banner_stat = self.banner_path.stat()
            banner_info = probe_media(self.banner_path)
            if not banner_info["has_audio"]:
                raise RuntimeError("В видео баннера отсутствует аудиодорожка.")
            for index, job in enumerate(self.jobs):
                clip = dict(job)
                clip_id = int(clip["id"])
                title = str(clip.get("title") or Path(clip["source_path"]).name)
                source = Path(clip["source_path"]).resolve()
                if self._cancel:
                    summary["cancelled"] = True
                    break
                try:
                    if not source.is_file():
                        raise FileNotFoundError(f"Исходный файл не найден: {source}")
                    existing = Path(clip.get("finished_path") or "")
                    if existing.is_file():
                        finished_info = probe_media(existing)
                        if (finished_info["has_audio"] and (finished_info["width"], finished_info["height"]) == (1080, 1920)):
                            summary["already_mounted"] += 1
                            summary["results"].append({"id": clip_id, "title": title, "status": "already_mounted"})
                            self.item_finished.emit(clip_id, "Уже смонтировано · файл сохранён", True)
                            continue

                    self.progress.emit(index, total, title, 0, "Проверка исходного видео")
                    store.update_alternate_clip(clip_id, status="Удаление водяного знака", error="")
                    source_info = probe_media(source)
                    if not source_info["has_audio"]:
                        raise RuntimeError("В исходнике нет звуковой дорожки для монтажа.")
                    stat = source.stat()
                    if (int(clip.get("source_size") or 0) != stat.st_size
                            or int(clip.get("source_mtime_ns") or 0) != stat.st_mtime_ns):
                        store.register_alternate_clip(source, source_info["duration"])
                        clip = dict(store.alternate_clip(clip_id))
                    safe = self._safe_name(Path(title).stem)
                    prepared = Path(clip.get("prepared_path") or "")
                    if not prepared.is_file():
                        prepared = self.prepared_folder / f"{clip_id}_{safe}_{stat.st_mtime_ns}.mp4"
                    self._clean_watermark(clip, source, source_info, prepared, index, total, title)
                    self._check_cancel()
                    store.update_alternate_clip(clip_id, prepared_path=str(prepared), status="Сборка монтажа", error="")

                    prepared_stat = prepared.stat()
                    signature_data = {"version": 1, "alternate_clip_id": clip_id,
                                      "source_size": stat.st_size, "source_mtime_ns": stat.st_mtime_ns,
                                      "prepared_size": prepared_stat.st_size,
                                      "banner_size": banner_stat.st_size, "banner_mtime_ns": banner_stat.st_mtime_ns,
                                      "settings": self.settings}
                    signature = hashlib.sha256(json.dumps(signature_data, sort_keys=True).encode()).hexdigest()
                    existing_by_signature = store.finished_by_signature(signature)
                    if existing_by_signature and Path(existing_by_signature["path"]).is_file():
                        store.save_alternate_montage(clip_id, title, Path(existing_by_signature["path"]),
                                                     float(existing_by_signature["duration"]), signature, prepared)
                        summary["already_mounted"] += 1
                        summary["results"].append({"id": clip_id, "title": title, "status": "already_mounted"})
                        self.item_finished.emit(clip_id, "Уже смонтировано · результат восстановлен в библиотеке", True)
                        continue

                    stamp = __import__("datetime").datetime.now().strftime("%Y%m%d_%H%M%S")
                    output = self.finished_folder / f"{safe}_Other_{clip_id}_{stamp}_{uuid.uuid4().hex[:6]}.mp4"
                    settings = dict(self.settings); settings["subtitles"] = False
                    renderer = MontageWorker(main_path=prepared, asmr_folder=self.asmr_folder,
                                             banner_path=self.banner_path, output_path=output,
                                             segments=[], settings=settings, preview=False,
                                             word_timestamps=[])
                    self._renderer = renderer
                    renderer.progress.connect(lambda pct, message, i=index, t=title:
                                              self.progress.emit(i, total, t, int(pct), message))
                    renderer.start()
                    while renderer.isRunning():
                        renderer.wait(150)
                        if self._cancel:
                            renderer.cancel()
                    renderer.wait(); self._renderer = None
                    if renderer.cancelled_flag:
                        store.update_alternate_clip(clip_id, status="Ожидает монтажа", error="")
                        summary["cancelled"] = True
                        break
                    if not renderer.result_payload or renderer.error_message:
                        raise RuntimeError(renderer.error_message or "MontageWorker не вернул проверенный результат.")
                    result = dict(renderer.result_payload)
                    output = Path(result["path"]).resolve()
                    if not output.is_file():
                        raise RuntimeError("Готовый MP4 отсутствует после проверки.")
                    verified = probe_media(output)
                    if (not verified["has_audio"] or (verified["width"], verified["height"]) != (1080, 1920)
                            or abs(verified["duration"] - float(result["duration"])) > 0.05):
                        raise RuntimeError("Готовый MP4 не прошёл повторную проверку FFprobe.")
                    store.save_alternate_montage(clip_id, title, output, float(verified["duration"]),
                                                 signature, prepared)
                    summary["mounted"] += 1
                    summary["results"].append({"id": clip_id, "title": title, "status": "mounted",
                                               "prepared_path": str(prepared), "output_path": str(output),
                                               "duration": float(verified["duration"])})
                    self.item_finished.emit(clip_id, "Готово · очищено, смонтировано без субтитров", True)
                except InterruptedError:
                    store.update_alternate_clip(clip_id, status="Отменено", error="")
                    summary["cancelled"] = True
                    break
                except Exception as exc:
                    log.exception("Alternate clip montage failed: id=%s source=%s", clip_id, source)
                    store.update_alternate_clip(clip_id, status="Ошибка", error=str(exc))
                    summary["failed"] += 1
                    summary["results"].append({"id": clip_id, "title": title, "status": "error", "error": str(exc)})
                    self.item_finished.emit(clip_id, f"Ошибка · {exc}", False)
                finally:
                    self._process = None
                    self._renderer = None
                    self.progress.emit(index + 1, total, title, 100, "Элемент обработан")
        except Exception as exc:
            log.exception("Alternate montage queue failed during setup")
            summary["failed"] += 1
            summary["results"].append({"status": "setup_error", "error": str(exc)})
        summary["cancelled"] = bool(summary["cancelled"] or self._cancel)
        self.summary = summary
        self.completed.emit(summary)
