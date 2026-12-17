import os
import math
import re
import shutil
import subprocess
import logging
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from app.services.video_service import executable, probe_video

log = logging.getLogger(__name__)


class ClipBatchWorker(QThread):
    progress = Signal(int, int, str)
    item_status = Signal(int, str, str)
    completed = Signal(object)
    cancelled = Signal(object)

    def __init__(self, db_path, candidates, clips_folder):
        super().__init__()
        self.db_path = Path(db_path)
        self.candidates = [dict(c) for c in candidates]
        self.clips_folder = Path(clips_folder)
        self._cancel = False
        self._process = None

    def cancel(self):
        self._cancel = True
        if self._process is not None and self._process.poll() is None:
            try: self._process.terminate()
            except OSError: pass

    @staticmethod
    def _safe_name(value):
        import re
        return re.sub(r"[^A-Za-z0-9А-Яа-я_-]+", "_", value)[:48].strip("_.") or "clip"

    def run(self):
        from app.database.store import Store
        store = Store(self.db_path)
        made = skipped = failed = 0
        total = len(self.candidates)
        self.clips_folder.mkdir(parents=True, exist_ok=True)
        for index, candidate in enumerate(self.candidates):
            cid = int(candidate["id"])
            if self._cancel: break
            try:
                start, end = float(candidate["start_time"]), float(candidate["end_time"])
                duration = end - start
                if not math.isfinite(start) or not math.isfinite(end) or not 20 <= duration <= 60:
                    raise ValueError("Некорректные границы или длительность: требуется 20–60 секунд.")
                if int(candidate["score"]) < 4:
                    store.set_candidate_clip_status(cid, "found")
                    skipped += 1
                    self.item_status.emit(cid, "found", "Отклонён повторной оценкой")
                    continue
                existing = store.physical_clip_for_candidate(cid)
                if existing and Path(existing["path"]).is_file():
                    try:
                        info = probe_video(Path(existing["path"]))
                        if 20 <= float(info["duration"]) <= 60:
                            store.set_candidate_clip_status(cid, "ready")
                            skipped += 1
                            self.item_status.emit(cid, "ready", "Клип уже существует")
                            continue
                    except Exception: pass
                duplicate = store.physical_duplicate_for_candidate(candidate)
                if duplicate:
                    store.set_candidate_clip_status(cid, "duplicate")
                    skipped += 1
                    self.item_status.emit(cid, "duplicate", f"Дубликат клипа #{duplicate['id']}")
                    continue
                source = Path(candidate["source_path"])
                if not source.is_file(): raise FileNotFoundError("Исходное видео недоступно.")
                source_info = probe_video(source)
                if start < 0 or end > float(source_info["duration"]) + .05:
                    raise ValueError("Границы кандидата выходят за длительность исходника.")
                safe = self._safe_name(str(candidate.get("hook") or "clip"))
                name = f"{source.stem[:40]}_{start:.2f}-{end:.2f}_{safe}_c{cid}.mp4"
                output = self.clips_folder / name
                if output.exists():
                    info = probe_video(output)
                    if 20 <= float(info["duration"]) <= 60:
                        store.save_physical_clip(candidate, output, float(info["duration"]))
                        store.set_candidate_clip_status(cid, "ready")
                        skipped += 1
                        self.item_status.emit(cid, "ready", "Клип уже существует")
                        continue
                    output = self.clips_folder / f"{output.stem}_{os.urandom(3).hex()}.mp4"
                store.set_candidate_clip_status(cid, "rendering")
                self.item_status.emit(cid, "rendering", "Создаётся клип")
                self.progress.emit(index, total, f"Создание клипов · кандидат {index + 1}/{total}")
                temp = output.with_name(output.stem + ".partial.mp4")
                cmd = [executable("ffmpeg"), "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-i", str(source.resolve()), "-ss", f"{start:.3f}", "-t", f"{duration:.3f}", "-map", "0:v:0", "-map", "0:a?", "-sn", "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(temp)]
                self._process = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
                _, stderr = self._process.communicate()
                if self._cancel: raise InterruptedError
                if self._process.returncode or not temp.is_file():
                    raise RuntimeError((stderr or b"FFmpeg failed").decode("utf-8", "replace")[-1200:])
                self.progress.emit(index, total, f"Проверка готовых файлов · кандидат {index + 1}/{total}")
                info = probe_video(temp)
                actual = float(info["duration"])
                if not 20 <= actual <= 60: raise RuntimeError(f"FFprobe подтвердил неверную длительность: {actual:.2f} сек.")
                os.replace(temp, output)
                store.save_physical_clip(candidate, output, actual)
                store.set_candidate_clip_status(cid, "ready")
                made += 1
                self.item_status.emit(cid, "ready", "Готово")
            except InterruptedError:
                try: temp.unlink(missing_ok=True)
                except Exception: pass
                break
            except Exception as exc:
                failed += 1
                store.set_candidate_clip_status(cid, "error", str(exc))
                self.item_status.emit(cid, "error", str(exc))
            finally:
                self._process = None
                self.progress.emit(index + 1, total, f"Обработка кандидата {index+1}/{total}")
        summary = {"total": total, "created": made, "skipped": skipped, "failed": failed, "cancelled": self._cancel}
        log.info("Clip rendering finished: candidates=%s created=%s skipped_or_duplicate=%s failed=%s cancelled=%s",
                 total, made, skipped, failed, self._cancel)
        (self.cancelled if self._cancel else self.completed).emit(summary)



class ClipRenderWorker(QThread):
    progress = Signal(int, str)
    completed = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, source: Path, output: Path, start: float, end: float):
        super().__init__()
        self.source = source
        self.output = output
        self.start_time = float(start)
        self.end_time = float(end)
        self._cancel = False
        self._process = None

    def cancel(self):
        self._cancel = True
        process = self._process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass

    @staticmethod
    def _progress_seconds(line: str) -> float | None:
        if line.startswith("out_time_ms="):
            try:
                # FFmpeg's progress protocol labels this value _ms but reports microseconds.
                return int(line.split("=", 1)[1]) / 1_000_000
            except ValueError:
                return None
        if line.startswith("out_time="):
            try:
                hours, minutes, seconds = line.split("=", 1)[1].split(":")
                return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
            except (ValueError, TypeError):
                return None
        return None

    def run(self):
        temp = self.output.with_name(self.output.stem + ".partial" + self.output.suffix)
        process = None
        try:
            if not self.source.is_file():
                raise RuntimeError("Исходное видео перемещено или удалено.")
            if not (20.0 <= self.end_time - self.start_time <= 60.0):
                raise RuntimeError("Длительность клипа должна быть от 20 до 60 секунд.")
            if self.output.exists() or temp.exists():
                raise RuntimeError("Файл с таким именем уже существует; исходный файл не перезаписан.")

            source_info = probe_video(self.source)
            if self.end_time > source_info["duration"] + 0.05:
                raise RuntimeError("Конец выбранного фрагмента выходит за длительность исходного видео.")
            required = max(32 * 1024 * 1024,
                           int(self.source.stat().st_size * (self.end_time-self.start_time) /
                               max(source_info["duration"], 1) * 2.5))
            if shutil.disk_usage(self.output.parent).free < required:
                raise RuntimeError("Недостаточно свободного места для создания MP4-клипа.")

            duration = self.end_time - self.start_time
            command = [
                executable("ffmpeg"), "-hide_banner", "-nostdin", "-y", "-loglevel", "warning",
                "-i", str(self.source.resolve()), "-ss", f"{self.start_time:.3f}",
                "-t", f"{duration:.3f}", "-map", "0:v:0", "-map", "0:a?", "-sn",
                "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
                "-progress", "pipe:1", "-nostats", str(temp),
            ]
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            self.progress.emit(1, "Подготовка FFmpeg и проверка свободного места")
            process = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                creationflags=flags,
            )
            self._process = process
            diagnostics = []
            last_percent = -1
            for line in iter(process.stdout.readline, ""):
                if self._cancel:
                    if process.poll() is None:
                        process.terminate()
                    break
                stripped = line.strip()
                if stripped and not stripped.startswith(("frame=", "fps=", "bitrate=", "speed=")):
                    diagnostics.append(stripped)
                    diagnostics = diagnostics[-30:]
                seconds = self._progress_seconds(stripped)
                if seconds is not None:
                    percent = max(1, min(99, int(seconds * 100 / duration)))
                    if percent != last_percent:
                        last_percent = percent
                        self.progress.emit(percent, f"Кодирование MP4 · {percent}%")
            process.wait()
            if self._cancel:
                raise InterruptedError
            if process.returncode != 0:
                message = "\n".join(diagnostics[-8:])
                if "No space left" in message or "disk full" in message.casefold():
                    raise RuntimeError("На диске закончилось место во время кодирования.")
                raise RuntimeError(f"FFmpeg завершился с кодом {process.returncode}.\n{message[-1200:]}")
            if not temp.is_file() or temp.stat().st_size == 0:
                raise RuntimeError("FFmpeg не создал готовый MP4-файл.")

            output_info = probe_video(temp)
            actual_duration = float(output_info["duration"])
            if abs(actual_duration - duration) > 1.0:
                raise RuntimeError(
                    f"Длительность выходного MP4 отличается от выбранной: {actual_duration:.2f} сек."
                )
            if self.output.exists():
                raise RuntimeError("Выходной путь уже занят; файл не перезаписан.")
            os.replace(temp, self.output)
            self.progress.emit(100, "Клип создан и проверен через FFprobe")
            self.completed.emit({"path": str(self.output), "duration": actual_duration,
                                 "width": output_info["width"], "height": output_info["height"],
                                 "codec": output_info["codec"]})
        except InterruptedError:
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(str(exc) or exc.__class__.__name__)
        finally:
            self._process = None
            if process is not None:
                try:
                    if process.stdout:
                        process.stdout.close()
                except OSError:
                    pass
            try:
                if temp.exists():
                    temp.unlink()
            except OSError:
                pass
