from pathlib import Path
from PySide6.QtCore import QStandardPaths


def app_data_dir() -> Path:
    base = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation))
    root = base / "ClipFactory"
    root.mkdir(parents=True, exist_ok=True)
    return root


def default_folders(root: Path | None = None) -> dict[str, Path]:
    root = root or (Path.home() / "Videos" / "ClipFactory")
    return {name: root / name for name in ("References", "Backgrounds", "Clips", "Finished", "AlternateClips")}


def ensure_folders(folders: dict[str, Path]) -> None:
    for path in folders.values():
        path.mkdir(parents=True, exist_ok=True)
