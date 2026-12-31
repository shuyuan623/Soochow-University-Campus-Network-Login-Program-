import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import app_paths
from runtime_log import RuntimeLog


class AppPathsTests(unittest.TestCase):
    def test_source_paths_use_the_source_directory(self):
        self.assertEqual(app_paths.APP_DIR, Path(__file__).resolve().parents[1])
        self.assertEqual(app_paths.CONFIG_PATH, app_paths.APP_DIR / "data" / "config.json")
        self.assertEqual(app_paths.LOG_DIR, app_paths.APP_DIR / "data" / "logs")
        self.assertEqual(app_paths.tray_icon_path(), app_paths.APP_DIR / "ico" / "aniya.ico")

    def test_frozen_paths_use_the_executable_directory_and_find_bundled_icon(self):
        with TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            executable = base / "portable" / "login.exe"
            bundle = base / "bundle"
            frozen = SimpleNamespace(executable=str(executable), frozen=True, _MEIPASS=str(bundle))
            with patch.object(app_paths, "sys", frozen):
                self.assertEqual(app_paths.application_directory(), executable.parent)
                with patch.object(app_paths, "APP_DIR", executable.parent):
                    self.assertEqual(app_paths.tray_icon_path(), bundle / "ico" / "aniya.ico")
                    external_icon = executable.parent / "ico" / "aniya.ico"
                    external_icon.parent.mkdir(parents=True)
                    external_icon.touch()
                    self.assertEqual(app_paths.tray_icon_path(), external_icon)


class RuntimeLogTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()
        clock = patch("runtime_log.datetime")
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.now = datetime(2026, 12, 31, 7, 8, 9)
        self.clock.now.return_value = self.now

    def daily_file(self, days_ago=0):
        day = self.now.date() - timedelta(days=days_ago)
        return self.directory / f"{day.isoformat()}.log"

    def saved_entry(self, days_ago, message):
        path = self.daily_file(days_ago)
        path.write_text(f"{path.stem} 01:02:03 INFO {message}\n", encoding="utf-8")
        return path

    def test_default_directory_resolves_for_file_explorer(self):
        portable_logs = self.directory / "data" / "logs"
        other_location = self.directory / "outside"
        with patch("runtime_log.LOG_DIR", portable_logs), patch.dict(os.environ, {"LOCALAPPDATA": str(other_location)}):
            log = RuntimeLog()
            self.assertEqual(log.directory, portable_logs.resolve(strict=True))
            log.write("INFO", "准备就绪")
        self.assertTrue((portable_logs / self.daily_file().name).is_file())
        self.assertFalse(other_location.exists())

    def test_write_levels_debug_and_utf8_history(self):
        log = RuntimeLog(self.directory)
        self.assertFalse(log.debug)
        self.assertEqual(log.error, "")
        before = log.revision
        log.write("DEBUG", "不显示")
        self.assertEqual(log.revision, before)
        self.assertEqual(log.snapshot(), [])
        self.assertFalse(self.daily_file().exists())

        log.write("INFO", "程序启动")
        self.assertGreater(log.revision, before)
        log.write("WARN", "连接中断")
        log.write("ERROR", "连接失败")
        log.debug = True
        log.write("DEBUG", "重试次数 2")
        expected = [
            "2026-12-31 07:08:09 INFO 程序启动",
            "2026-12-31 07:08:09 WARN 连接中断",
            "2026-12-31 07:08:09 ERROR 连接失败",
            "2026-12-31 07:08:09 DEBUG 重试次数 2",
        ]
        self.assertEqual(log.snapshot(), expected)
        self.assertEqual(self.daily_file().read_bytes(), ("\n".join(expected) + "\n").encode("utf-8"))
        self.assertEqual(RuntimeLog(self.directory).snapshot(), expected)
        snapshot = log.snapshot()
        snapshot.clear()
        self.assertEqual(log.snapshot(), expected)

    def test_filters_sensitive_fields_urls_and_line_breaks(self):
        log = RuntimeLog(self.directory)
        for message in (
            'user_account="fake account" user_password="fake password"',
            '启动 配置 {"密码密文": "fake encrypted"}',
            '连接 https://example.test/?q=fake',
            '记录 https%3A%2F%2Fexample.test%2Ffake',
            '参数 user_password%3Dfake',
            '异常 Authorization: Bearer fake',
            '原始响应：fake',
        ):
            log.write("WARN", message)
        log.write("INFO", "开始\r\n重试\x00\t次数 2")
        log.write("INFO", "网关异常 ConnectionError")

        self.assertTrue(all(line.endswith("[敏感内容已省略]") for line in log.snapshot()[:-2]))
        self.assertTrue(log.snapshot()[-2].endswith("开始 重试 次数 2"))
        self.assertTrue(log.snapshot()[-1].endswith("网关异常 ConnectionError"))
        on_disk = self.daily_file().read_text(encoding="utf-8")
        self.assertNotIn("fake", on_disk)
        self.assertNotIn("example.test", on_disk)
        self.assertEqual(len(on_disk.splitlines()), 9)

    def test_retention_on_startup_and_first_poll_after_midnight(self):
        too_old = self.saved_entry(7, "过期")
        oldest_valid = self.saved_entry(6, "边界")
        current = self.saved_entry(0, "当日")
        unrelated = self.directory / "notes.log"
        unrelated.write_text("keep", encoding="utf-8")
        log = RuntimeLog(self.directory)

        self.assertFalse(too_old.exists())
        self.assertEqual(
            log.snapshot(),
            [f"{oldest_valid.stem} 01:02:03 INFO 边界", f"{current.stem} 01:02:03 INFO 当日"],
        )
        before = log.revision
        self.clock.now.return_value = self.now + timedelta(days=1)
        self.assertGreater(log.revision, before)
        self.assertFalse(oldest_valid.exists())
        self.assertTrue(unrelated.exists())
        self.assertEqual(log.snapshot(), [f"{current.stem} 01:02:03 INFO 当日"])

        log.write("INFO", "跨天")
        tomorrow = self.daily_file(-1)
        self.assertIn("INFO 跨天", tomorrow.read_text(encoding="utf-8"))

    def test_clear_deletes_only_regular_dated_files(self):
        log = RuntimeLog(self.directory)
        log.write("INFO", "待清除")
        old = self.saved_entry(30, "待清除旧文件")
        unrelated = self.directory / "backend.log"
        invalid_day = self.directory / "2026-02-31.log"
        dated_directory = self.directory / "2026-12-29.log"
        unrelated.touch()
        invalid_day.touch()
        dated_directory.mkdir()
        before = log.revision

        log.clear()
        self.assertGreater(log.revision, before)
        self.assertFalse(self.daily_file().exists())
        self.assertFalse(old.exists())
        self.assertTrue(unrelated.is_file())
        self.assertTrue(invalid_day.is_file())
        self.assertTrue(dated_directory.is_dir())
        self.assertEqual(log.snapshot(), [])
        self.assertEqual(log.error, "")
        self.assertEqual(RuntimeLog(self.directory).snapshot(), [])

    def test_clear_failure_is_safe_and_can_be_retried(self):
        log = RuntimeLog(self.directory)
        log.write("INFO", "待清除")
        with patch.object(Path, "unlink", side_effect=PermissionError("private path")):
            log.clear()
        self.assertTrue(log.error)
        self.assertNotIn("private", log.error)
        self.assertTrue(self.daily_file().exists())
        log.clear()
        self.assertEqual(log.error, "")
        self.assertFalse(self.daily_file().exists())

    def test_unavailable_directory_preserves_memory_and_recovers(self):
        blocked = self.directory / "blocked"
        blocked.touch()
        log = RuntimeLog(blocked)
        self.assertTrue(log.error)
        log.write("WARN", "连接中断")
        self.assertTrue(log.snapshot()[0].endswith("WARN 连接中断"))
        self.assertTrue(blocked.is_file())
        self.assertNotIn(str(blocked), log.error)

        blocked.unlink()
        log.write("INFO", "已连接")
        self.assertEqual(log.error, "")
        self.assertEqual(len(log.snapshot()), 2)
        recovered = RuntimeLog(blocked).snapshot()
        self.assertEqual(recovered, ["2026-12-31 07:08:09 INFO 已连接"])

    def test_snapshot_and_history_keep_only_most_recent_entries(self):
        log = RuntimeLog(self.directory)
        for number in range(530):
            log.write("INFO", f"编号 {number}")
        latest = log.snapshot()
        self.assertEqual(len(latest), 500)
        self.assertTrue(latest[0].endswith("编号 30"))
        self.assertTrue(latest[-1].endswith("编号 529"))
        self.assertEqual(RuntimeLog(self.directory).snapshot(), latest)

    def test_history_tail_is_bounded_and_sanitized(self):
        with self.daily_file().open("wb") as stream:
            stream.write(b"x" * 2_000_000 + b"\n")
            stream.write(b"2026-12-31 01:02:03 INFO user_password=fake\n")
            stream.write(b"2026-12-31 01:02:04 INFO retry 2\n")
        log = RuntimeLog(self.directory)
        self.assertEqual(log.snapshot(), [
            "2026-12-31 01:02:03 INFO [敏感内容已省略]",
            "2026-12-31 01:02:04 INFO retry 2",
        ])

    def test_concurrent_writers_produce_complete_entries(self):
        log = RuntimeLog(self.directory)
        messages = [f"重试 {number}" for number in range(100)]
        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(lambda message: log.write("INFO", message), messages))

        expected = [f"2026-12-31 07:08:09 INFO {message}" for message in messages]
        self.assertCountEqual(log.snapshot(), expected)
        self.assertEqual(self.daily_file().read_text(encoding="utf-8").splitlines(), log.snapshot())


if __name__ == "__main__":
    unittest.main()
