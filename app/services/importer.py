import shutil
from pathlib import Path


VIDEO_TYPES = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}


def import_video(source: Path, destination: Path) -> Path:
    if source.suffix.lower() not in VIDEO_TYPES:
        raise ValueError("Выберите видеофайл поддерживаемого формата.")
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / source.name
    if source.resolve() != target.resolve():
        copy_number = 1
        while target.exists():
            target = destination / f"{source.stem}_copy{copy_number}{source.suffix}"
            copy_number += 1
        shutil.copy2(source, target)
    return target
