"""Make Qt wheel DLLs discoverable when PyInstaller stores them under PySide6/."""
import os
import sys

_dll_directory_handles = []
if sys.platform == "win32":
    _qt_directory = os.path.join(sys._MEIPASS, "PySide6")
    if os.path.isdir(_qt_directory):
        _dll_directory_handles.append(os.add_dll_directory(_qt_directory))
        sys._clipfactory_dll_directory_handles = _dll_directory_handles
        os.environ["PATH"] = _qt_directory + os.pathsep + os.environ.get("PATH", "")
