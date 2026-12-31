from base64 import b64decode, b64encode
import ctypes
from ctypes import wintypes
from json import JSONDecodeError, dump, load
from pathlib import Path
from queue import Empty, SimpleQueue
import sys
from tempfile import NamedTemporaryFile
from threading import Event, Thread
from time import monotonic
from tkinter import BooleanVar, Button, Checkbutton, Entry, Frame, Label, OptionMenu, StringVar, TclError, Tk, messagebox
from pystray import MenuItem,Menu,Icon
from PIL import Image
from app_paths import CONFIG_PATH, tray_icon_path
from log_window import LogWindow, LogWorker
from reconnect import ISP, LogoutResult, Result, RetryPolicy, authenticate, internet_available, logout, unbind_current_device
import startup
from version import APP_TITLE


PASSWORD_BLOB_KEY = "密码密文"
AUTO_LOGIN_KEY = "自动登录"
PASSWORD_MASK = "*"
PROBE_INTERVAL = 5
EVENT_POLL_MS = 100
ALREADY_NOTICE = "已登录，无需重复登录"
LOGOUT_TASKS = ("logout", "logout_to_verify")
UNBIND_TASKS = ("unbind", "unbind_to_verify")
DISCONNECT_TASKS = (*LOGOUT_TASKS, *UNBIND_TASKS)
MANUAL_TASKS = ("manual", "verify", *DISCONNECT_TASKS)
NETWORK_TASK_LABELS = {
    "manual": "手动登录", "verify": "重新验证凭据", "auto": "自动重连",
    "probe": "网络检测", "logout": "注销", "logout_to_verify": "验证前注销",
    "unbind": "解绑当前设备并注销", "unbind_to_verify": "验证前解绑当前设备并注销",
}
LOGOUT_LOG_MESSAGES = {
    LogoutResult.SUCCESS: ("INFO", "已确认注销"),
    LogoutResult.OFFLINE: ("INFO", "当前未登录"),
    LogoutResult.FAILED: ("WARN", "无法确认注销"),
    LogoutResult.STILL_ONLINE: ("WARN", "注销后仍在线"),
}
LOGIN_LOG_MESSAGES = {
    Result.SUCCESS: ("INFO", "成功"),
    Result.ALREADY: ("INFO", "已在线"),
    Result.AUTH_ERROR: ("ERROR", "账号或密码错误"),
    Result.GATEWAY_ERROR: ("ERROR", "无法连接校园网网关"),
    Result.OTHER: ("WARN", "暂时无法确认登录状态，请稍后重试"),
}


class DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def dpapi(data, *, protect):
    crypt32 = ctypes.WinDLL("Crypt32.dll", use_last_error=True)
    kernel32 = ctypes.WinDLL("Kernel32.dll", use_last_error=True)
    blob_pointer = ctypes.POINTER(DataBlob)
    if protect:
        operation = crypt32.CryptProtectData
        description_type = wintypes.LPCWSTR
    else:
        operation = crypt32.CryptUnprotectData
        description_type = ctypes.POINTER(wintypes.LPWSTR)
    operation.argtypes = (
        blob_pointer, description_type, blob_pointer, ctypes.c_void_p,
        ctypes.c_void_p, wintypes.DWORD, blob_pointer,
    )
    operation.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = (wintypes.HLOCAL,)
    kernel32.LocalFree.restype = wintypes.HLOCAL

    buffer = ctypes.create_string_buffer(data)
    source = DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    result = DataBlob()
    # 禁止 DPAPI 弹出交互窗口。加密使用默认的当前用户范围。
    CRYPTPROTECT_UI_FORBIDDEN = 0x01
    if not operation(
        ctypes.byref(source), None, None, None, None,
        CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(result),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        kernel32.LocalFree(result.pbData)


def read_config(log_warning=None):
    try:
        with CONFIG_PATH.open(encoding="utf-8") as file:
            data = load(file)
    except FileNotFoundError:
        return {}
    except (JSONDecodeError, UnicodeDecodeError) as error:
        if log_warning is not None:
            log_warning(f"配置格式无效（{type(error).__name__}）")
        return {}
    if not isinstance(data, dict):
        if log_warning is not None:
            log_warning("配置内容格式无效")
        return {}
    return data


def write_config(data):
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=CONFIG_PATH.parent, delete=False
        ) as file:
            temp_path = Path(file.name)
            dump(data, file, ensure_ascii=False)
        temp_path.replace(CONFIG_PATH)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


class GUI:
    def __init__(self, *, start_in_tray=False):
        self.root = Tk()
        if start_in_tray:
            self.root.withdraw()
        self.root.title(APP_TITLE)
        self.root.protocol("WM_DELETE_WINDOW", self.hide_window)
        self.events = SimpleQueue()
        self.log_worker = LogWorker(self.events)
        self.log_window = None
        self.last_network_state = None
        self.auto_attempts = 0
        self.closing = Event()
        self.active_task = None
        self.pending_action = None
        self.confirming_action = False
        self.form_revision = 0
        self.auto_login_revision = 0
        self.trusted_credentials = None
        self.reconnect_paused = False
        self.retry_policy = RetryPolicy()
        self.last_auto_result = None
        self.next_probe = monotonic()
        self.log_worker.submit(self.start_runtime_log, self.show_startup_log_error)
        try:
            self.interface()
            for field in (self.student_it, self.password, self.carrier):
                field.trace_add("write", self.form_changed)
            self.create_systray_icon()
            self.event_timer = self.root.after(EVENT_POLL_MS, self.poll_events)
            if not start_in_tray:
                self.refresh_startup_option()
        except BaseException:
            self.log_worker.write("ERROR", "应用启动失败")
            self.log_worker.close()
            raise


    def log_config_warning(self, message):
        self.log_worker.write("WARN", message)

    @staticmethod
    def start_runtime_log(log):
        log.write("INFO", "应用启动")
        return log.error

    def show_startup_log_error(self, error, failed):
        if failed or error:
            messagebox.showwarning(
                "日志存储", "无法写入程序目录下的 data/logs，请检查目录权限。", parent=self.root
            )


    def saveinfo(self, student_it, password, carrier):
        data = {"学号": student_it, "运营商": carrier, AUTO_LOGIN_KEY: self.auto_login.get()}
        if self.remember_password.get():
            try:
                encrypted = dpapi(password.encode("utf-8"), protect=True)
            except (AttributeError, OSError, UnicodeError) as error:
                self.log_worker.write("ERROR", f"密码加密失败（{type(error).__name__}）")
                messagebox.showerror("配置错误", "无法使用 Windows 加密密码，密码未保存。")
                return
            data[PASSWORD_BLOB_KEY] = b64encode(encrypted).decode("ascii")
        try:
            write_config(data)
        except OSError as error:
            self.log_worker.write("ERROR", f"保存配置失败（{type(error).__name__}）")
            messagebox.showerror("配置错误", "无法保存配置到程序目录下的 data/config.json，请检查目录权限。")


    def forget_password(self):
        if self.remember_password.get():
            return
        try:
            data = read_config(self.log_config_warning)
            if PASSWORD_BLOB_KEY in data or "密码" in data:
                data.pop(PASSWORD_BLOB_KEY, None)
                data.pop("密码", None)
                write_config(data)
        except OSError as error:
            self.log_worker.write("ERROR", f"清除已保存密码失败（{type(error).__name__}）")
            self.remember_password.set(True)
            messagebox.showerror("配置错误", "无法清除 data/config.json 中的密码，请检查文件权限后重试。")


    def form_credentials(self):
        student_it = self.student_it.get()
        password = self.password.get()
        carrier = self.carrier.get()
        if student_it and password and carrier in ISP:
            return student_it, password, carrier
        return None


    def auto_login_available(self):
        return self.trusted_credentials is not None and not self.reconnect_paused and not self.retry_policy.stopped


    def update_auto_login_button(self):
        self.auto_login_button.configure(state="normal" if self.auto_login_available() else "disabled")


    def toggle_auto_login(self):
        self.auto_login_revision += 1
        enabled = self.auto_login.get()
        if enabled:
            self.next_probe = monotonic()
        if not self.manual_action_busy():
            self.status.set("自动登录已启用" if enabled else "自动登录已关闭")
        self.log_worker.write("INFO", "用户启用自动登录" if enabled else "用户关闭自动登录")
        try:
            data = read_config(self.log_config_warning)
            data[AUTO_LOGIN_KEY] = enabled
            write_config(data)
        except OSError as error:
            self.log_worker.write("ERROR", f"保存自动登录设置失败（{type(error).__name__}）")
            messagebox.showerror(
                "配置错误", "无法保存自动登录设置，本次更改仅在当前运行期间生效。", parent=self.root
            )


    def refresh_startup_option(self):
        try:
            enabled = startup.is_enabled(__file__)
        except OSError:
            self.startup_button.configure(state="disabled")
            messagebox.showerror(
                "开机自启", "无法读取当前用户的开机自启设置，请重新打开窗口后重试。", parent=self.root
            )
        else:
            self.startup_on_login.set(enabled)
            self.startup_button.configure(state="normal")


    def toggle_startup(self):
        enabled = self.startup_on_login.get()
        try:
            startup.set_enabled(enabled, __file__)
        except (startup.StartupCommandError, OSError) as error:
            try:
                self.startup_on_login.set(startup.is_enabled(__file__))
            except OSError:
                self.startup_on_login.set(not enabled)
            if isinstance(error, startup.StartupCommandError):
                message = str(error)
            else:
                message = "无法更新当前用户的开机自启设置，请检查注册表权限后重试。"
            messagebox.showerror("开机自启", message, parent=self.root)
        else:
            self.refresh_startup_option()


    def form_changed(self, *_):
        if self.auto_login.get() and self.auto_login_available():
            self.log_worker.write("INFO", "已编辑登录表单，暂停自动重连")
        self.form_revision += 1
        self.reconnect_paused = True
        self.update_auto_login_button()
        if self.pending_action is not None and self.pending_action[0] != "logout":
            self.pending_action = None
        self.update_action_buttons()
        self.status.set("表单已修改，请手动登录验证凭据")


    def manual_action_busy(self):
        return self.confirming_action or self.pending_action is not None or self.active_task in MANUAL_TASKS


    def update_action_buttons(self):
        state = "disabled" if self.manual_action_busy() else "normal"
        self.login_button.configure(state=state)
        self.logout_button.configure(state=state)


    def login(self):
        if self.closing.is_set() or self.manual_action_busy():
            return
        credentials = self.form_credentials()
        if credentials is None:
            self.status.set("请填写学号和密码，并选择运营商")
            return
        self.pending_action = ("manual", credentials)
        self.update_action_buttons()
        self.status.set("等待当前网络请求完成…" if self.active_task else "正在登录…")
        self.dispatch_network_task()


    def confirm_disconnect(self, title, message):
        self.confirming_action = True
        self.update_action_buttons()
        try:
            return messagebox.askyesno(
                title, message, parent=self.root, icon=messagebox.WARNING, default=messagebox.NO
            )
        except TclError:
            if self.closing.is_set():
                return False
            raise
        finally:
            self.confirming_action = False
            if not self.closing.is_set():
                self.update_action_buttons()


    def queue_disconnect(self, kind, credentials=()):
        self.reconnect_paused = True
        self.auto_login_revision += 1
        self.update_auto_login_button()
        self.pending_action = (kind, credentials)
        self.update_action_buttons()
        if self.active_task:
            self.status.set("等待当前网络请求完成…")
        else:
            self.status.set(f"正在{NETWORK_TASK_LABELS[kind]}…")


    def request_logout(self):
        if self.closing.is_set() or self.manual_action_busy():
            return
        if self.confirm_disconnect(
            "确认注销", "注销会断开校园网，并暂停本次运行的自动登录，直到手动登录成功。要注销吗？"
        ) and not self.closing.is_set():
            self.queue_disconnect("logout")


    def poll_events(self):
        self.event_timer = None
        while not self.closing.is_set():
            try:
                callback, args = self.events.get_nowait()
            except Empty:
                break
            callback(*args)
        if not self.closing.is_set():
            self.dispatch_network_task()
            self.event_timer = self.root.after(EVENT_POLL_MS, self.poll_events)


    def dispatch_network_task(self):
        if self.closing.is_set() or self.active_task is not None or self.confirming_action:
            return
        if self.pending_action is not None:
            kind, args = self.pending_action
            self.pending_action = None
            self.status.set(f"正在{NETWORK_TASK_LABELS[kind]}…")
            self.log_worker.write("INFO", f"开始{NETWORK_TASK_LABELS[kind]}")
            if kind in UNBIND_TASKS:
                operation = unbind_current_device
            elif kind in LOGOUT_TASKS:
                operation = logout
            else:
                operation = authenticate
            self.start_network_task(kind, operation, *args)
        elif self.auto_login_available() and self.auto_login.get():
            now = monotonic()
            if now >= self.next_probe:
                self.next_probe = now + PROBE_INTERVAL
                self.start_network_task("probe", internet_available)


    def start_network_task(self, kind, operation, *args):
        self.active_task = kind
        revision = self.form_revision
        auto_login_revision = self.auto_login_revision

        def run():
            if self.closing.is_set():
                return
            result = None
            started_at = monotonic()
            error_type = None
            probe_is_current = kind != "probe" or auto_login_revision == self.auto_login_revision
            if (kind == "logout" or revision == self.form_revision) and probe_is_current:
                try:
                    result = operation() if kind in DISCONNECT_TASKS else operation(*args)
                except Exception as error:
                    error_type = type(error).__name__
                    if kind in DISCONNECT_TASKS:
                        result = LogoutResult.FAILED
                    elif kind != "probe":
                        result = Result.OTHER
            finished_at = monotonic()
            if not self.closing.is_set():
                duration_ms = round((finished_at - started_at) * 1000)
                self.events.put((
                    self.finish_network_task,
                    (kind, revision, auto_login_revision, args, result, finished_at, duration_ms, error_type),
                ))

        Thread(target=run, daemon=True).start()


    def finish_network_task(self, kind, revision, auto_login_revision, args, result, finished_at, duration_ms, error_type):
        if self.closing.is_set():
            return
        self.active_task = None
        self.update_action_buttons()
        task = NETWORK_TASK_LABELS[kind]
        if error_type is not None:
            self.log_worker.write("ERROR", f"{task}发生异常（{error_type}）")
        if kind == "probe" and (result is not None or error_type is not None):
            state = {True: "在线", False: "离线", None: "失败"}[result]
            self.log_worker.write("DEBUG", f"网络检测：{state}，耗时 {duration_ms} 毫秒")
        elif kind != "probe":
            messages = LOGOUT_LOG_MESSAGES if kind in DISCONNECT_TASKS else LOGIN_LOG_MESSAGES
            if result in messages:
                level, description = messages[result]
                stale = kind != "logout" and revision != self.form_revision
                suffix = "（表单已修改，结果已忽略）" if stale else ""
                self.log_worker.write(level, f"{task}：{description}{suffix}")
        if kind != "logout" and revision != self.form_revision:
            return
        auto_login_is_current = self.auto_login.get() and auto_login_revision == self.auto_login_revision
        if kind != "probe":
            self.next_probe = finished_at + PROBE_INTERVAL
        if kind in DISCONNECT_TASKS:
            self.finish_logout(kind, result, args, revision)
        elif kind in ("manual", "verify"):
            self.finish_manual_login(result, args, verifying=kind == "verify")
        elif kind == "auto":
            self.retry_policy.record(result, finished_at)
            self.last_auto_result = None if result in (Result.SUCCESS, Result.ALREADY) else result
            if self.retry_policy.stopped:
                self.update_auto_login_button()
                self.log_worker.write("WARN", "连续 3 次账号或密码错误，停止自动重连")
                self.lock_log_button.grid()
            elif result == Result.GATEWAY_ERROR:
                self.log_worker.write("WARN", "网关无法连接，等待 3 分钟后重试")
            elif result == Result.AUTH_ERROR:
                self.log_worker.write("WARN", f"连续认证失败 {self.retry_policy.failures} 次，等待重试")
            elif result == Result.OTHER:
                self.log_worker.write("WARN", "暂时无法确认自动重连状态，等待重试")
            if self.pending_action is None and (self.retry_policy.stopped or auto_login_is_current):
                self.show_auto_result(result)
        elif self.pending_action is None and not self.confirming_action and auto_login_is_current:
            self.finish_probe(result, finished_at)


    def finish_logout(self, kind, result, credentials, revision):
        verifying = kind in ("logout_to_verify", "unbind_to_verify")
        if result is LogoutResult.STILL_ONLINE:
            if kind in UNBIND_TASKS:
                self.status.set("解绑注销后仍在线，自动登录已暂停")
            else:
                self.status.set("注销后仍在线，自动登录已暂停")
                if revision == self.form_revision:
                    self.offer_device_unbind(verifying, credentials, revision)
        elif result not in (LogoutResult.SUCCESS, LogoutResult.OFFLINE):
            if kind in UNBIND_TASKS:
                self.status.set("无法确认解绑注销状态，自动登录已暂停")
            else:
                self.status.set("无法确认注销状态，自动登录已暂停")
        elif verifying:
            self.pending_action = ("verify", credentials)
            self.update_action_buttons()
            self.status.set("准备验证当前凭据…")
        elif result is LogoutResult.SUCCESS:
            self.status.set("已注销，自动登录已暂停")
        else:
            self.status.set("当前未登录，自动登录已暂停")

    def offer_device_unbind(self, verifying, credentials, revision):
        message = (
            "注销后仍在线，校园网可能已自动登录。是否解绑当前校园网设备的 MAC 并注销？"
            "这会取消该设备的免密上网，可能需重新登录。"
        )
        if verifying:
            message += "确认注销或离线后，将使用本次提交的凭据验证一次。"
        confirmed = self.confirm_disconnect("确认解绑当前设备并注销", message)
        if confirmed and not self.closing.is_set() and revision == self.form_revision:
            kind = "unbind_to_verify" if verifying else "unbind"
            self.queue_disconnect(kind, credentials)


    def finish_manual_login(self, result, credentials, *, verifying=False):
        if result is Result.ALREADY:
            if verifying:
                self.status.set("已登录，未能验证当前凭据，自动登录已暂停")
                return
            self.status.set(ALREADY_NOTICE)
            revision = self.form_revision
            confirmed = self.confirm_disconnect(
                "验证当前凭据",
                "当前已登录。要先注销，再使用本次提交的凭据登录一次以验证吗？"
                "校园网会暂时断开，验证失败时可能保持离线。",
            )
            if confirmed and not self.closing.is_set() and revision == self.form_revision:
                self.queue_disconnect("logout_to_verify", credentials)
            return
        if result is Result.SUCCESS:
            self.trusted_credentials = credentials
            self.reconnect_paused = False
            self.retry_policy = RetryPolicy()
            self.update_auto_login_button()
            self.last_auto_result = None
            self.auto_attempts = 0
            self.lock_log_button.grid_remove()
            self.log_worker.write("INFO", "已重置自动重连状态")
            self.status.set("登录成功，自动登录已启用" if self.auto_login.get() else "登录成功，自动登录已关闭")
            self.saveinfo(*credentials)
            return
        messages = {
            Result.AUTH_ERROR: "登录失败，请检查学号、密码和运营商",
            Result.GATEWAY_ERROR: "无法连接校园网网关，请检查网络",
            Result.OTHER: "暂时无法确认登录状态，请稍后重试",
        }
        message = messages.get(result, messages[Result.OTHER])
        if verifying:
            message += "。自动登录已暂停"
        elif self.retry_policy.stopped:
            message += "。请手动登录以恢复自动重连"
        self.status.set(message)


    def finish_probe(self, online, finished_at):
        if not self.auto_login.get() or not self.auto_login_available():
            return
        if online is not None and online != self.last_network_state:
            self.last_network_state = online
            if online:
                self.log_worker.write("INFO", "网络检测到已在线")
                self.auto_attempts = 0
            else:
                self.log_worker.write("WARN", "检测到断网，等待超过 1 分钟后重连")
        if online is None:
            self.status.set("网络检测失败，稍后重试")
        elif self.retry_policy.observe(online, finished_at):
            self.status.set("正在自动重连…")
            self.auto_attempts += 1
            self.log_worker.write("INFO", f"开始第 {self.auto_attempts} 次自动重连")
            self.start_network_task("auto", authenticate, *self.trusted_credentials)
        elif online:
            self.last_auto_result = None
            if self.status.get() != ALREADY_NOTICE:
                self.status.set("网络已连接")
        elif self.last_auto_result is None:
            self.status.set("检测到断网，等待自动重连")
        else:
            self.show_auto_result(self.last_auto_result)


    def show_auto_result(self, result):
        if self.retry_policy.stopped:
            self.status.set("连续 3 次账号或密码错误，请手动登录恢复自动重连")
        elif result in (Result.SUCCESS, Result.ALREADY):
            self.status.set("已恢复连接")
        elif result == Result.GATEWAY_ERROR:
            self.status.set("无法连接校园网网关，等待 3 分钟后重试")
        elif result == Result.AUTH_ERROR:
            self.status.set(f"账号或密码错误（{self.retry_policy.failures}/3），等待重试")
        else:
            self.status.set("暂时无法确认登录状态，请稍后重试")


    def interface(self):
        data = {}
        try:
            CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
            data = read_config(self.log_config_warning)
            if "密码" in data:
                data.pop("密码")
                write_config(data)
                self.log_worker.write("INFO", "已清除旧配置中的明文密码")
        except OSError as error:
            self.log_worker.write("ERROR", f"读取配置或清理旧密码失败（{type(error).__name__}）")
            messagebox.showerror("配置错误", "无法访问程序目录下的 data/config.json，请检查目录和文件权限。")

        password = ""
        encrypted = data.get(PASSWORD_BLOB_KEY)
        if isinstance(encrypted, str) and encrypted:
            try:
                password = dpapi(b64decode(encrypted, validate=True), protect=False).decode("utf-8")
            except (AttributeError, OSError, ValueError) as error:
                self.log_worker.write("ERROR", f"无法解密已保存的密码（{type(error).__name__}）")
                messagebox.showinfo("提示", "无法解密已保存的密码，请重新输入。")

        student_it = data.get("学号")
        carrier = data.get("运营商")
        self.student_it = StringVar(value=student_it if isinstance(student_it, str) else "")
        self.password = StringVar(value=password)
        self.carrier = StringVar(value=carrier if isinstance(carrier, str) and carrier in ISP else "校园网")
        self.remember_password = BooleanVar(value=bool(password))
        self.auto_login = BooleanVar(value=data.get(AUTO_LOGIN_KEY) is not False)
        self.startup_on_login = BooleanVar(value=False)
        if isinstance(carrier, str) and carrier in ISP:
            self.trusted_credentials = self.form_credentials()
        if self.trusted_credentials is not None:
            self.log_worker.write("INFO", "启动时已回填可信凭据")
        if not self.auto_login_available():
            initial_status = "手动登录成功后可设置自动登录"
        else:
            initial_status = "自动登录已启用" if self.auto_login.get() else "自动登录已关闭"
        self.status = StringVar(value=initial_status)
        self.root.columnconfigure(1, weight=1)

        Label(self.root, text="学号").grid(row=0, column=0, sticky="w", padx=8, pady=(8, 4))
        Entry(self.root, textvariable=self.student_it).grid(
            row=0, column=1, columnspan=2, sticky="ew", padx=(0, 8), pady=(8, 4)
        )

        Label(self.root, text="密码").grid(row=1, column=0, sticky="w", padx=8, pady=4)
        self.password_entry = Entry(self.root, textvariable=self.password, show=PASSWORD_MASK)
        self.password_entry.grid(row=1, column=1, sticky="ew", pady=4)
        self.password_toggle = Button(self.root, text="显示密码", width=8, command=self.toggle_password)
        self.password_toggle.grid(row=1, column=2, padx=8, pady=4)
        options = Frame(self.root)
        options.grid(row=2, column=1, columnspan=2, sticky="w")
        Checkbutton(
            options, text="记住密码", variable=self.remember_password, command=self.forget_password
        ).pack(side="left", padx=(0, 6))
        self.auto_login_button = Checkbutton(
            options, text="自动登录", variable=self.auto_login, command=self.toggle_auto_login
        )
        self.auto_login_button.pack(side="left", padx=(0, 6))
        self.update_auto_login_button()
        self.startup_button = Checkbutton(
            options, text="开机自启", variable=self.startup_on_login, command=self.toggle_startup
        )
        self.startup_button.pack(side="left")

        Label(self.root, text="运营商").grid(row=3, column=0, sticky="w", padx=8, pady=4)
        OptionMenu(self.root, self.carrier, *ISP).grid(row=3, column=1, sticky="w", pady=4)
        actions = Frame(self.root)
        actions.grid(row=4, column=1, columnspan=2, sticky="e", padx=8, pady=4)
        Button(actions, text="运行日志", command=self.show_log_window).pack(side="left", padx=(0, 8))
        self.login_button = Button(actions, text="登录", command=self.login)
        self.login_button.pack(side="left", padx=(0, 8))
        self.logout_button = Button(actions, text="注销", command=self.request_logout)
        self.logout_button.pack(side="left")
        Label(self.root, textvariable=self.status, anchor="w", justify="left", wraplength="2.5i", height=2).grid(
            row=5, column=0, columnspan=3, sticky="ew", padx=8, pady=(0, 8)
        )
        self.lock_log_button = Button(self.root, text="查看日志", command=self.show_log_window)
        self.lock_log_button.grid(row=6, column=0, columnspan=3, sticky="w", padx=8, pady=(0, 8))
        self.lock_log_button.grid_remove()

        self.root.update_idletasks()
        self.root.minsize(self.root.winfo_reqwidth(), self.root.winfo_reqheight())


    def toggle_password(self):
        self.set_password_visibility(bool(self.password_entry.cget("show")))


    def set_password_visibility(self, visible):
        self.password_entry.configure(show="" if visible else PASSWORD_MASK)
        self.password_toggle.configure(text="隐藏密码" if visible else "显示密码")

    def show_log_window(self):
        if self.log_window is None or not self.log_window.alive:
            self.log_window = LogWindow(self.root, self.log_worker)
        self.log_window.deiconify()
        self.log_window.lift()
        self.log_window.focus_set()

    def create_systray_icon(self):
        """
        使用 Pystray 创建系统托盘图标
        """
        menu = (
            MenuItem('显示', lambda: self.events.put((self.show_window, ())), default=True),
            Menu.SEPARATOR,  # 在系统托盘菜单中添加分隔线
            MenuItem('登录', lambda: self.events.put((self.tray_login, ()))),
            MenuItem('运行日志', lambda: self.events.put((self.show_log_window, ()))),
            Menu.SEPARATOR,  # 在系统托盘菜单中添加分隔线
            MenuItem('退出', lambda: self.events.put((self.quit_window, ()))))
        image = Image.open(tray_icon_path())
        self.icon = Icon("icon", image, APP_TITLE, menu)
        Thread(target=self.icon.run, daemon=True).start()

    # 关闭窗口时隐藏窗口，并将 Pystray 图标放到系统托盘中。
    def hide_window(self):
        self.set_password_visibility(False)
        self.root.withdraw()

    # 从系统托盘中恢复 Pystray 图标，并显示隐藏的窗口。
    def show_window(self):
        self.set_password_visibility(False)
        self.root.deiconify()
        self.refresh_startup_option()

    def tray_login(self):
        self.show_window()
        self.login()

    def quit_window(self):
        """
        退出程序
        """
        self.closing.set()
        self.log_worker.write("INFO", "应用退出")
        self.log_worker.close()
        self.pending_action = None
        if self.event_timer is not None:
            self.root.after_cancel(self.event_timer)
        self.icon.stop()  # 停止 Pystray 的事件循环
        self.root.quit()  # 终止 Tkinter 的事件循环
        self.root.destroy()  # 销毁应用程序的主窗口和所有活动


def run(arguments):
    with startup.single_instance() as first_instance:
        if not first_instance:
            return
        gui = GUI(start_in_tray=startup.TRAY_ARGUMENT in arguments)
        try:
            gui.root.mainloop()
        finally:
            gui.log_worker.close()


if __name__ == "__main__":
    run(sys.argv[1:])
