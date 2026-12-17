"""Sequential montage queue that consumes only verified physical clips."""
import logging
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from app.database.store import Store
from app.workers.montage import MontageWorker, probe_media

log = logging.getLogger(__name__)


class MontageQueueWorker(QThread):
    progress = Signal(int, int, str, int, str)
    item_finished = Signal(int, str, bool)
    completed = Signal(object)

    def __init__(self, db_path: Path, clips_folder: Path, jobs: list[dict]):
        super().__init__()
        self.db_path = Path(db_path)
        self.clips_folder = Path(clips_folder).resolve()
        self.jobs = [dict(job) for job in jobs]
        self._cancel = False
        self._active_renderer = None
        self.summary = None

    def cancel(self):
        self._cancel = True
        renderer = self._active_renderer
        if renderer and renderer.isRunning():
            renderer.cancel()

    def _remove_consumed_clip(self, clip: dict) -> None:
        """Delete only a registered MP4 physically inside the configured Clips folder."""
        path = Path(clip["path"]).resolve()
        try:
            path.relative_to(self.clips_folder)
        except ValueError as exc:
            raise RuntimeError("Защита удаления: файл не находится внутри папки Clips.") from exc
        if path.suffix.lower() != ".mp4":
            raise RuntimeError("Защита удаления: запись не является MP4-клипом.")
        if path.is_file():
            path.unlink()

    def run(self):
        store = Store(self.db_path)
        total = len(self.jobs)
        summary = {"total": total, "mounted": 0, "failed": 0, "cancelled": False,
                   "removed_files": 0, "cleanup_errors": 0, "results": []}
        for index, job in enumerate(self.jobs):
            clip = dict(job["clip"])
            clip_id = int(clip["id"])
            title = str(clip.get("title") or Path(clip["path"]).name)
            if self._cancel:
                break
            self.progress.emit(index, total, title, 0, "Подготовка исходника")
            try:
                if job.get("preflight_error"):
                    raise RuntimeError(str(job["preflight_error"]))
                clip_path = Path(clip["path"]).resolve()
                try:
                    clip_path.relative_to(self.clips_folder)
                except ValueError as exc:
                    raise RuntimeError("Защита обработки: файл клипа вне папки Clips.") from exc
                if not clip_path.is_file():
                    raise FileNotFoundError("Файл нарезанного клипа не найден; запись сохранена.")

                output = Path(job["output_path"])
                if output.exists():
                    raise FileExistsError(f"Целевой файл уже существует: {output}")
                renderer = MontageWorker(
                    main_path=clip_path,
                    asmr_folder=Path(job["asmr_folder"]),
                    banner_path=Path(job["banner_path"]),
                    output_path=output,
                    segments=job["segments"],
                    settings=job["settings"],
                    preview=False,
                    word_timestamps=job["word_timestamps"],
                )
                self._active_renderer = renderer
                renderer.progress.connect(
                    lambda pct, text, i=index, t=title:
                    self.progress.emit(i, total, t, int(pct), text)
                )
                renderer.start()
                while renderer.isRunning():
                    renderer.wait(150)
                    if self._cancel:
                        renderer.cancel()
                renderer.wait()
                self._active_renderer = None
                if renderer.cancelled_flag:
                    summary["cancelled"] = True
                    break
                if not renderer.result_payload or renderer.error_message:
                    raise RuntimeError(renderer.error_message or "Монтаж не вернул проверенный результат.")

                result = dict(renderer.result_payload)
                output = Path(result["path"]).resolve()
                if not output.is_file():
                    raise RuntimeError("Монтаж завершился без итогового MP4; исходная нарезка сохранена.")
                verified = probe_media(output)
                expected_duration = float(result["duration"])
                if (not verified["has_audio"] or (verified["width"], verified["height"]) != (1080, 1920)
                        or abs(float(verified["duration"]) - expected_duration) > .05):
                    raise RuntimeError("Повторная проверка FFprobe не подтвердила готовый MP4; исходная нарезка сохранена.")

                # Persist the final asset first. The source clip is only consumed
                # after both the file and its Finished library record are verified.
                store.save_finished_montage(
                    title, output, float(verified["duration"]), clip_id, str(job["signature"]),
                    consume_source_clip=True,
                )
                task_id=store.processing_task_for_clip(clip_id)
                if task_id:store.update_processing_task(task_id,status="Завершена")
                self._remove_consumed_clip(clip)
                store.delete_physical_clip(clip_id)
                summary["mounted"] += 1
                summary["removed_files"] += 1
                summary["results"].append({"clip_id": clip_id, "title": title,
                                           "status": "mounted", "path": str(output)})
                log.info("Queue montage complete: clip_id=%s output=%s source_clip_removed=true", clip_id, output)
                self.item_finished.emit(clip_id, "Готово · MP4 проверен и клип удалён из Clips", True)
            except Exception as exc:
                self._active_renderer = None
                summary["failed"] += 1
                summary["results"].append({"clip_id": clip_id, "title": title,
                                           "status": "error", "error": str(exc)})
                log.exception("Queue montage failed; source clip retained: clip_id=%s", clip_id)
                self.item_finished.emit(clip_id, str(exc), False)
            finally:
                self._active_renderer = None
                self.progress.emit(index + 1, total, title, 100, "Клип обработан")

        summary["cancelled"] = bool(summary["cancelled"] or self._cancel)
        log.info("Queue montage finished: total=%s mounted=%s failed=%s cancelled=%s removed_files=%s",
                 summary["total"], summary["mounted"], summary["failed"],
                 summary["cancelled"], summary["removed_files"])
        self.summary = summary
        self.completed.emit(summary)
