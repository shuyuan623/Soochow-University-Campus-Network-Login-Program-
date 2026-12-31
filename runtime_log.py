import os
import re
import stat
from collections import deque
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Lock
from app_paths import LOG_DIR


_LEVELS = {"DEBUG", "INFO", "WARN", "ERROR"}
_LOG_NAME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.log")
_ENTRY = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}) (DEBUG|INFO|WARN|ERROR) (.*)"
)
_SPACING = re.compile(r"[\s\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]+")
_SENSITIVE = re.compile(
    r"(?:\b[a-z][a-z0-9+.-]*://|\bhttps?%3a(?:%2f|/){2}|\bwww\.)|"
    r"(?<![\w])(?:user[ _-]?(?:account|name|password|id)|student[ _-]?(?:it|id)|"
    r"account|password(?:[ _-]?(?:blob|ciphertext))?|passwd|pwd|authorization|"
    r"(?:set[ _-]?)?cookie|(?:access[ _-]?|refresh[ _-]?|auth[ _-]?)?token|"
    r"wlan[ _-]?user[ _-]?ip|request[ _-]?params|params|response|"
    r"学号|账号|用户名|密码(?:密文)?|请求参数|原始响应)[\"']?\s*(?:[:=：]|%3a|%3d)",
    re.IGNORECASE,
)
_REMOVED = "[敏感内容已省略]"
_STORAGE_ERROR = "无法访问或清理运行日志目录，请检查目录权限。"
_WRITE_ERROR = "无法保存运行日志，请检查日志目录权限。"
_CLEAR_ERROR = "无法清除运行日志。"
_MAX_LINES = 500
_MAX_MESSAGE_CHARS = 512
_MAX_HISTORY_BYTES = _MAX_LINES * (_MAX_MESSAGE_CHARS * 4 + 32)


def _safe_message(message: str) -> str:
    message = _SPACING.sub(" ", message).strip()
    if _SENSITIVE.search(message):
        return _REMOVED
    return message[:_MAX_MESSAGE_CHARS].encode("utf-8", errors="replace").decode("utf-8")


def _retained(day: date, today: date) -> bool:
    return 0 <= (today - day).days < 7


def _read_tail(path: Path, day: date) -> Iterator[str]:
    with path.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        if size > _MAX_HISTORY_BYTES:
            stream.seek(size - _MAX_HISTORY_BYTES - 1)
            stream.readline(_MAX_HISTORY_BYTES)
        else:
            stream.seek(0)
        data = stream.read(_MAX_HISTORY_BYTES)

    prefix = day.isoformat()
    for line in data.decode("utf-8", errors="replace").split("\n"):
        if not line.startswith(prefix):
            continue
        entry = _ENTRY.fullmatch(line.rstrip("\r"))
        if entry:
            stamp, level, message = entry.groups()
            yield f"{stamp} {level} {_safe_message(message)}"


class RuntimeLog:
    """运行日志。调用方只传固定消息、安全数值和异常类型名称。"""

    def __init__(self, directory=None):
        self.directory = LOG_DIR if directory is None else Path(directory).absolute()
        self.debug = False
        self._lock = Lock()
        self._lines = deque(maxlen=_MAX_LINES)
        self._day = None
        self._loaded = False
        self._revision = 0
        self._storage_error = ""
        self._write_error = ""
        self._refresh_day(datetime.now().date())

    @property
    def revision(self) -> int:
        with self._lock:
            self._refresh_day(datetime.now().date())
            return self._revision

    @property
    def error(self) -> str:
        with self._lock:
            return self._storage_error or self._write_error

    def snapshot(self) -> list[str]:
        with self._lock:
            self._refresh_day(datetime.now().date())
            return list(self._lines)

    def write(self, level: str, message: str) -> None:
        with self._lock:
            now = datetime.now()
            self._refresh_day(now.date())
            level = level.upper()
            if level not in _LEVELS or (level == "DEBUG" and not self.debug):
                return
            if not self._loaded:
                self._maintain_files(now.date())
            line = f"{now.isoformat(sep=' ', timespec='seconds')} {level} {_safe_message(message)}"
            self._lines.append(line)
            self._revision += 1

            try:
                self.directory.mkdir(parents=True, exist_ok=True)
                path = self.directory / f"{now.date().isoformat()}.log"
                try:
                    mode = path.lstat().st_mode
                except FileNotFoundError:
                    pass
                else:
                    if not stat.S_ISREG(mode):
                        raise OSError
                with path.open("a", encoding="utf-8", newline="\n") as stream:
                    stream.write(line + "\n")
            except OSError:
                self._set_errors(write=_WRITE_ERROR)
            else:
                self._set_errors(write="")

    def clear(self) -> None:
        with self._lock:
            self._refresh_day(datetime.now().date())
            failed = False
            removed = False
            try:
                for _, path in self._log_files():
                    try:
                        path.unlink(missing_ok=True)
                        removed = True
                    except OSError:
                        failed = True
            except OSError:
                failed = True

            if self._lines or removed:
                self._lines.clear()
                self._revision += 1
            self._set_errors(storage=_CLEAR_ERROR if failed else "", write="" if not failed else None)

    def _set_errors(self, *, storage=None, write=None) -> None:
        previous = self._storage_error or self._write_error
        if storage is not None:
            self._storage_error = storage
        if write is not None:
            self._write_error = write
        if previous != (self._storage_error or self._write_error):
            self._revision += 1

    def _refresh_day(self, today: date) -> None:
        if self._day == today:
            return
        self._day = today
        lines = deque(
            (line for line in self._lines if _retained(date.fromisoformat(line[:10]), today)),
            maxlen=_MAX_LINES,
        )
        if len(lines) != len(self._lines):
            self._lines = lines
            self._revision += 1
        self._maintain_files(today)

    def _log_files(self) -> Iterator[tuple[date, Path]]:
        self.directory.mkdir(parents=True, exist_ok=True)
        # Microsoft Store Python can redirect the logical LocalAppData path.
        self.directory = self.directory.resolve(strict=True)
        for path in self.directory.iterdir():
            if not _LOG_NAME.fullmatch(path.name):
                continue
            try:
                day = date.fromisoformat(path.stem)
            except ValueError:
                continue
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                continue
            if stat.S_ISREG(mode):
                yield day, path

    def _maintain_files(self, today: date) -> None:
        retained_logs = []
        failed = False
        try:
            for day, path in self._log_files():
                if _retained(day, today):
                    retained_logs.append((day, path))
                    continue
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    failed = True
        except OSError:
            self._set_errors(storage=_STORAGE_ERROR)
            return

        if not self._loaded:
            history = deque(maxlen=_MAX_LINES)
            for day, path in sorted(retained_logs):
                try:
                    history.extend(_read_tail(path, day))
                except OSError:
                    failed = True
            self._loaded = True
            if history:
                history.extend(self._lines)
                self._lines = history
                self._revision += 1
        self._set_errors(storage=_STORAGE_ERROR if failed else "")
