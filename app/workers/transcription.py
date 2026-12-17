import logging
import threading
import time
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from app.services.transcription import choose_device, model_cache_dir

log = logging.getLogger(__name__)


class TranscriptionCancelled(Exception):
    pass


class TranscriptionWorker(QThread):
    progress = Signal(int, str)
    completed = Signal(object, float, str, str)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, video: Path, model: str, device_preference: str,
                 word_timestamps: bool = True):
        super().__init__()
        self.video = video
        self.model_name = model
        self.device_preference = device_preference
        self.word_timestamps = bool(word_timestamps)
        self._cancel = threading.Event()

    def cancel(self):
        self._cancel.set()

    def run(self):
        started = time.monotonic()
        try:
            if not self.video.is_file():
                raise FileNotFoundError("Исходное видео не найдено.")
            self.progress.emit(2, "Проверка видео")
            # FFprobe validates the container before model initialization and gives
            # the progress denominator without decoding the whole video.
            from app.services.video_service import probe_video
            metadata = probe_video(self.video)
            if self._cancel.is_set():
                raise TranscriptionCancelled

            device, compute_type, note = choose_device(self.device_preference)
            if note:
                self.progress.emit(4, note)
            self.progress.emit(6, f"Загрузка модели {self.model_name} (при первом запуске файлы будут скачаны)")
            from faster_whisper import WhisperModel

            try:
                segments, info = self._recognize(WhisperModel, device, compute_type, metadata)
            except Exception:
                # CTranslate2 can report a visible CUDA device even when its
                # runtime DLLs (for example cublas64_12.dll) are missing. GPU
                # failures may be lazy and surface only while consuming the
                # transcribe() generator, so retry the entire uncommitted job.
                if device != "cuda":
                    raise
                log.exception("CUDA transcription failed; retrying the full job on CPU")
                device, compute_type = "cpu", "int8"
                self.progress.emit(6, "CUDA не запустилась; повторное распознавание на CPU (int8)")
                if self._cancel.is_set():
                    raise TranscriptionCancelled
                segments, info = self._recognize(WhisperModel, device, compute_type, metadata)
            if self._cancel.is_set():
                raise TranscriptionCancelled
            if not segments:
                raise RuntimeError("Речь не обнаружена. Проверьте аудиодорожку или выберите другой файл.")
            self.progress.emit(100, "Сохранение транскрипции")
            self.completed.emit(segments, time.monotonic() - started, info.language or "ru", f"{device} · {compute_type}")
        except TranscriptionCancelled:
            self.cancelled.emit()
        except Exception as exc:
            log.exception("Transcription failed for %s", self.video)
            self.failed.emit(self._friendly_error(exc))

    def _recognize(self, model_class, device, compute_type, metadata):
        model = model_class(
            self.model_name, device=device, compute_type=compute_type,
            download_root=str(model_cache_dir()), cpu_threads=0,
        )
        self.progress.emit(12, f"Распознавание на {device.upper()} · {compute_type}")
        segments_iter, info = model.transcribe(
            str(self.video), language="ru", beam_size=5, vad_filter=True,
            condition_on_previous_text=True, word_timestamps=self.word_timestamps,
        )
        segments = []
        duration = max(float(metadata["duration"]), 0.01)
        for segment in segments_iter:
            if self._cancel.is_set():
                raise TranscriptionCancelled
            text = segment.text.strip()
            if text:
                words = []
                if self.word_timestamps:
                    for word in getattr(segment, "words", None) or []:
                        word_text = str(getattr(word, "word", "")).strip()
                        start, end = getattr(word, "start", None), getattr(word, "end", None)
                        if word_text and start is not None and end is not None and float(end) > float(start):
                            words.append({"start": float(start), "end": float(end), "text": word_text})
                segments.append({"start": float(segment.start), "end": float(segment.end),
                                 "text": text, "words": words})
            pct = min(98, 12 + int(86 * min(float(segment.end), duration) / duration))
            self.progress.emit(pct, f"Распознавание · {self._time(segment.end)} / {self._time(duration)}")
        return segments, info

    @staticmethod
    def _time(seconds):
        seconds = int(seconds)
        return f"{seconds // 3600:02}:{(seconds // 60) % 60:02}:{seconds % 60:02}" if seconds >= 3600 else f"{seconds // 60:02}:{seconds % 60:02}"

    @staticmethod
    def _friendly_error(exc):
        message = str(exc).strip()
        if "huggingface" in message.lower() or "download" in message.lower() or "connection" in message.lower():
            return "Не удалось загрузить модель. Проверьте подключение к интернету и повторите попытку.\n\n" + message[:700]
        if "unsupported" in message.lower() or "decoder" in message.lower() or "av.error" in message.lower():
            return "Не удалось прочитать аудиодорожку видео. Формат или аудиокодек не поддерживается.\n\n" + message[:700]
        return message or exc.__class__.__name__
