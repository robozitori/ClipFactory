from pathlib import Path

from PySide6.QtCore import QThread, Signal

from app.services.importer import import_video
from app.services.video_service import inspect_and_thumbnail


class VideoImportWorker(QThread):
    completed = Signal(str, object, str)
    failed = Signal(str, str)

    def __init__(self, source: Path, destination: Path):
        super().__init__()
        self.source = source
        self.destination = destination

    def run(self):
        copied = None
        try:
            copied = import_video(self.source, self.destination)
            metadata, thumbnail = inspect_and_thumbnail(copied)
            self.completed.emit(str(copied), metadata, str(thumbnail))
        except Exception as exc:
            # A failed probe must not leave an unlisted partial/original copy in References.
            try:
                if copied is not None and copied.resolve() != self.source.resolve() and copied.exists():
                    copied.unlink()
            except OSError:
                pass
            self.failed.emit(self.source.name, str(exc))
