import ctypes
from ctypes import wintypes
from contextlib import contextmanager
from pathlib import Path
from subprocess import list2cmdline
import sys
import winreg


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "SoochowUniversityCampusNetworkLogin"
TRAY_ARGUMENT = "--startup"
RUN_COMMAND_LIMIT = 260
MUTEX_NAME = r"Local\SoochowUniversityCampusNetworkLogin"
ERROR_ALREADY_EXISTS = 183


class StartupCommandError(ValueError):
    pass


def startup_command(script_path, *, validate=False):
    if getattr(sys, "frozen", False):
        arguments = [str(Path(sys.executable).resolve())]
    else:
        script = Path(script_path).resolve()
        pythonw = script.parent / ".venv" / "Scripts" / "pythonw.exe"
        if validate and not pythonw.is_file():
            raise StartupCommandError("找不到项目的 .venv\\Scripts\\pythonw.exe，请检查虚拟环境。")
        arguments = [str(pythonw), str(script)]
    command = list2cmdline([*arguments, TRAY_ARGUMENT])
    if validate and len(command.encode("utf-16-le")) // 2 > RUN_COMMAND_LIMIT:
        raise StartupCommandError("自启命令超过 Windows 的 260 字符限制，请将程序放到路径更短的目录后重试。")
    return command


def _read_registration(key):
    try:
        return winreg.QueryValueEx(key, RUN_VALUE)
    except FileNotFoundError:
        return None


def is_enabled(script_path):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_QUERY_VALUE) as key:
            return _read_registration(key) == (startup_command(script_path), winreg.REG_SZ)
    except FileNotFoundError:
        return False


def set_enabled(enabled, script_path):
    command = startup_command(script_path, validate=enabled)
    registration = (command, winreg.REG_SZ)
    access = winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE
    if enabled:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, access) as key:
            existing = _read_registration(key)
            if existing is None:
                winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, command)
            elif existing != registration:
                raise StartupCommandError("同名自启项与当前程序的启动命令不匹配，请先从原位置关闭开机自启。")
    else:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, access) as key:
                if _read_registration(key) == registration:
                    winreg.DeleteValue(key, RUN_VALUE)
        except FileNotFoundError:
            pass


@contextmanager
def single_instance():
    kernel32 = ctypes.WinDLL("Kernel32.dll", use_last_error=True)
    kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(error)
    try:
        yield error != ERROR_ALREADY_EXISTS
    finally:
        kernel32.CloseHandle(handle)
