import sys
from pathlib import Path


def get_project_root() -> Path:
    """Project root directory. Works in dev and PyInstaller frozen modes."""
    if getattr(sys, 'frozen', False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(str(meipass))
    # paths.py is at backend/app/paths.py -> parent.parent.parent = project root
    return Path(__file__).resolve().parent.parent.parent
