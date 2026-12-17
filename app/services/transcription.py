"""Local Faster-Whisper model/device helpers."""
from pathlib import Path
import ctypes
import os

from app.core.paths import app_data_dir

MODEL_CHOICES = ("tiny", "base", "small", "medium", "large-v3")


def model_cache_dir() -> Path:
    path = app_data_dir() / "Models" / "faster-whisper"
    path.mkdir(parents=True, exist_ok=True)
    return path


def cuda_available() -> bool:
    try:
        # CTranslate2 may enumerate an NVIDIA device without the CUDA runtime
        # DLLs required to execute kernels being installed. Treat that machine
        # as CPU-only in the UI, and still keep the worker's final fallback.
        if os.name == "nt":
            ctypes.WinDLL("cublas64_12.dll")
        import ctranslate2
        return ctranslate2.get_cuda_device_count() > 0
    except Exception:
        return False


def choose_device(preference: str) -> tuple[str, str, str | None]:
    """Return device, compute type, and an optional user-facing fallback note."""
    if preference == "cpu":
        return "cpu", "int8", None
    try:
        if os.name == "nt":
            ctypes.WinDLL("cublas64_12.dll")
        import ctranslate2
        if ctranslate2.get_cuda_device_count() > 0:
            supported = ctranslate2.get_supported_compute_types("cuda", 0)
            compute_type = "float16" if "float16" in supported else "int8_float16"
            return "cuda", compute_type, None
    except Exception:
        pass
    return "cpu", "int8", "CUDA недоступна; распознавание будет выполнено на CPU (int8)."
