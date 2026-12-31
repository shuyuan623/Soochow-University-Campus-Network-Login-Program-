from itertools import count
import os
from pathlib import Path
from queue import SimpleQueue
from threading import Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from app_paths import DATA_DIR
from runtime_log import RuntimeLog


LEVEL_COLORS = {
    "DEBUG": "#555555",
    "INFO": "#1755a6",
    "WARN": "#a54a00",
    "ERROR": "#b0222b",
}


class LogWorker:
    """将日志文件读写串行放在后台，回调交给 Tk 的事件队列。"""

    def __init__(self, events):
        self.events = events
        self.jobs = SimpleQueue()
        self.callbacks = {}
        self.job_ids = count()
        self.closed = False
        Thread(target=self.run).start()

    def submit(self, operation, callback=None):
        if not self.closed:
            job_id = None
            if callback is not None:
                job_id = next(self.job_ids)
                self.callbacks[job_id] = callback
            self.jobs.put((operation, job_id))

    def write(self, level, message):
        self.submit(lambda log: log.write(level, message))

    def close(self):
        if not self.closed:
            self.closed = True
            self.callbacks.clear()
            self.jobs.put(None)

    def complete(self, job_id, result, failed):
        callback = self.callbacks.pop(job_id, None)
        if callback is not None:
            callback(result, failed)

    def run(self):
        try:
            log = RuntimeLog()
        except Exception:
            log = None
        while (job := self.jobs.get()) is not None:
            operation, job_id = job
            result = None
            failed = log is None
            if log is not None:
                try:
                    result = operation(log)
                except Exception:
                    failed = True
            if job_id is not None:
                self.events.put((self.complete, (job_id, result, failed)))


class LogWindow(tk.Toplevel):
    def __init__(self, parent, worker):
        super().__init__(parent)
        self.worker = worker
        self.title("运行日志")
        self.geometry("800x460")
        self.minsize(660, 340)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        self.protocol("WM_DELETE_WINDOW", self.destroy)

        self.revision = None
        self.debug_pending = False
        self.entries = []
        self.filtered = []
        self.alive = True
        self.refresh_timer = None
        self.level = tk.StringVar(self, value="全部")
        self.query = tk.StringVar(self)
        self.autoscroll = tk.BooleanVar(self, value=True)
        self.debug = tk.BooleanVar(self, value=False)
        self.feedback = tk.StringVar(self)
        self.storage_error = ""
        self.action_message = ""

        filters = ttk.Frame(self, padding=(12, 10))
        filters.grid(row=0, column=0, sticky="ew")
        ttk.Label(filters, text="级别").pack(side="left", padx=(0, 4))
        ttk.Combobox(
            filters, state="readonly", textvariable=self.level, values=("全部", *LEVEL_COLORS), width=7
        ).pack(side="left", padx=(0, 12))
        ttk.Label(filters, text="搜索").pack(side="left", padx=(0, 4))
        ttk.Entry(filters, textvariable=self.query, width=16).pack(side="left", fill="x", expand=True)
        ttk.Checkbutton(
            filters, text="自动滚动", variable=self.autoscroll, command=self.scroll_to_end
        ).pack(side="left", padx=(12, 8))
        self.debug_toggle = ttk.Checkbutton(filters, text="调试模式", variable=self.debug, command=self.set_debug)
        self.debug_toggle.pack(side="left")

        viewer = ttk.Frame(self, padding=(12, 0))
        viewer.grid(row=1, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(viewer, orient="vertical")
        scroll.pack(side="right", fill="y")
        self.text = tk.Text(viewer, state="disabled", wrap="word", yscrollcommand=scroll.set, padx=8, pady=6)
        self.text.pack(side="left", fill="both", expand=True)
        scroll.configure(command=self.text.yview)
        for level, color in LEVEL_COLORS.items():
            self.text.tag_configure(level, foreground=color)

        actions = ttk.Frame(self, padding=(12, 10, 12, 6))
        actions.grid(row=2, column=0, sticky="ew")
        for label, command in (
            ("复制筛选结果", self.copy_filtered),
            ("导出筛选结果", self.export_filtered),
            ("打开日志目录", self.open_directory),
            ("清空日志", self.clear_logs),
        ):
            ttk.Button(actions, text=label, command=command).pack(side="left", padx=(0, 8))
        ttk.Label(self, textvariable=self.feedback, padding=(12, 0, 12, 10)).grid(row=3, column=0, sticky="ew")

        self.query.trace_add("write", self.filter_changed)
        self.level.trace_add("write", self.filter_changed)
        self.render()
        self.refresh()

    def refresh(self):
        self.refresh_timer = None
        revision = self.revision

        def read(log):
            entries = log.snapshot() if log.revision != revision else None
            return log.revision, entries, log.debug, log.error

        self.worker.submit(read, self.apply_snapshot)

    def apply_snapshot(self, result, failed):
        if not self.alive:
            return
        if failed:
            self.storage_error = "无法读取运行日志"
            self.set_feedback()
        else:
            revision, entries, debug, error = result
            error_changed = error != self.storage_error
            self.storage_error = error
            if not self.debug_pending:
                self.debug.set(debug)
            if entries is not None:
                self.revision = revision
                self.entries = entries
                self.render()
            elif error_changed:
                self.set_feedback()
        self.refresh_timer = self.after(400, self.refresh)

    def filter_changed(self, *_):
        self.action_message = ""
        self.text.yview_moveto(0)
        self.render()

    def render(self):
        selected = self.level.get()
        query = self.query.get().casefold()
        self.filtered = []
        top_line = self.text.index("@0,0")
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        for line in self.entries:
            parts = line.split(" ", 3)
            level = parts[2] if len(parts) == 4 else ""
            if (selected == "全部" or level == selected) and query in line.casefold():
                self.filtered.append(line)
                self.text.insert("end", line + "\n", level if level in LEVEL_COLORS else ())
        self.text.configure(state="disabled")
        if self.autoscroll.get():
            self.scroll_to_end()
        else:
            self.text.yview(top_line)
        self.set_feedback()

    def set_feedback(self, message=""):
        if message:
            self.action_message = message
        self.feedback.set(self.storage_error or self.action_message or (
            f"显示 {len(self.filtered)} 条日志" if self.filtered else "没有符合条件的日志"
        ))

    def scroll_to_end(self):
        if self.autoscroll.get():
            self.text.see("end")

    def set_debug(self):
        enabled = self.debug.get()
        self.debug_pending = True
        self.debug_toggle.state(["disabled"])

        def change(log):
            log.debug = enabled
            log.write("INFO", "调试日志已启用" if enabled else "调试日志已关闭")
            return log.error

        def changed(result, failed):
            if self.alive:
                self.debug_pending = False
                self.debug_toggle.state(["!disabled"])
                if failed:
                    self.debug.set(not enabled)
                self.action_feedback(
                    result, failed, "已启用调试日志" if enabled else "已关闭调试日志", "无法切换调试模式"
                )

        self.worker.submit(change, changed)

    def copy_filtered(self):
        if not self.filtered:
            self.set_feedback()
            return
        try:
            self.clipboard_clear()
            self.clipboard_append("\n".join(self.filtered))
        except tk.TclError:
            self.set_feedback("无法复制日志")
        else:
            self.set_feedback(f"已复制 {len(self.filtered)} 条日志")

    def export_filtered(self):
        if not self.filtered:
            self.set_feedback()
            return
        try:
            data_available = DATA_DIR.is_dir()
        except OSError:
            data_available = False
        if not data_available:
            self.set_feedback("无法打开程序目录下的 data，请检查目录权限")
            return
        content = "\n".join(self.filtered) + "\n"
        count = len(self.filtered)
        path = filedialog.asksaveasfilename(
            parent=self, title="导出筛选结果", initialdir=str(DATA_DIR), defaultextension=".txt",
            filetypes=(("文本文件", "*.txt"), ("所有文件", "*.*")),
        )
        if path:
            self.worker.submit(
                lambda _: Path(path).write_text(content, encoding="utf-8"),
                lambda _, failed: self.action_feedback("", failed, f"已导出 {count} 条日志", "无法导出日志"),
            )

    def open_directory(self):
        self.worker.submit(
            lambda log: os.startfile(log.directory),
            lambda _, failed: self.action_feedback("", failed, "已打开日志目录", "无法打开日志目录"),
        )

    def clear_logs(self):
        if not messagebox.askyesno("清空日志", "确定清空全部运行日志？", parent=self):
            return

        def clear(log):
            log.clear()
            return log.error

        self.worker.submit(
            clear, lambda result, failed: self.action_feedback(result, failed, "已清空运行日志", "无法清空日志"),
        )

    def action_feedback(self, error, failed, success_message, failure_message):
        if self.alive:
            self.set_feedback(failure_message if failed else error or success_message)

    def destroy(self):
        self.alive = False
        if self.refresh_timer is not None:
            self.after_cancel(self.refresh_timer)
            self.refresh_timer = None
        super().destroy()
