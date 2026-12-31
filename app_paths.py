import sys
from pathlib import Path


def application_directory():
    entry = sys.executable if getattr(sys, "frozen", False) else __file__
    return Path(entry).resolve().parent


def tray_icon_path():
    icon = Path("ico") / "aniya.ico"
    external = APP_DIR / icon
    bundle = getattr(sys, "_MEIPASS", None)
    if getattr(sys, "frozen", False) and bundle and not external.is_file():
        return Path(bundle) / icon
    return external


APP_DIR = application_directory()
DATA_DIR = APP_DIR / "data"
CONFIG_PATH = DATA_DIR / "config.json"
LOG_DIR = DATA_DIR / "logs"
