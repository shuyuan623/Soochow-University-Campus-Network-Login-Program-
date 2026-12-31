from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch
import winreg

import main
import startup


class StartupTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory())).resolve() / "校园网 工具"
        self.script = directory / "main.py"
        self.pythonw = directory / ".venv" / "Scripts" / "pythonw.exe"
        self.pythonw.parent.mkdir(parents=True)
        self.pythonw.touch()
        self.script.touch()
        self.key = MagicMock()
        self.handle = self.key.__enter__.return_value
        self.values = {"OtherApp": ("other.exe", winreg.REG_SZ)}
        self.registry = SimpleNamespace(
            HKEY_CURRENT_USER=winreg.HKEY_CURRENT_USER,
            KEY_QUERY_VALUE=winreg.KEY_QUERY_VALUE,
            KEY_SET_VALUE=winreg.KEY_SET_VALUE,
            REG_SZ=winreg.REG_SZ,
            OpenKey=Mock(return_value=self.key),
            CreateKeyEx=Mock(return_value=self.key),
            QueryValueEx=Mock(side_effect=self.query),
            SetValueEx=Mock(side_effect=self.write),
            DeleteValue=Mock(side_effect=self.delete),
        )
        self.enterContext(patch.object(startup, "winreg", self.registry))
        self.enterContext(patch.object(startup, "sys", SimpleNamespace(frozen=False)))

    def query(self, key, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        return self.values[name]

    def write(self, key, name, reserved, value_type, value):
        self.values[name] = (value, value_type)

    def delete(self, key, name):
        del self.values[name]

    def test_source_command_and_current_user_registration(self):
        self.assertFalse(startup.is_enabled(self.script))
        self.registry.OpenKey.assert_called_once_with(
            winreg.HKEY_CURRENT_USER, startup.RUN_KEY, 0, winreg.KEY_QUERY_VALUE
        )
        self.registry.CreateKeyEx.assert_not_called()
        expected = f'"{self.pythonw}" "{self.script}" --startup'
        startup.set_enabled(True, self.script)
        self.registry.CreateKeyEx.assert_called_once_with(
            winreg.HKEY_CURRENT_USER, startup.RUN_KEY, 0, winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE
        )
        self.registry.SetValueEx.assert_called_once_with(self.handle, startup.RUN_VALUE, 0, winreg.REG_SZ, expected)
        self.assertTrue(startup.is_enabled(self.script))
        startup.set_enabled(False, self.script)
        startup.set_enabled(False, self.script)
        self.registry.DeleteValue.assert_called_once_with(self.handle, startup.RUN_VALUE)
        self.assertEqual(self.values, {"OtherApp": ("other.exe", winreg.REG_SZ)})

    def test_other_path_or_type_is_neither_enabled_nor_modified(self):
        for entry in (
            (startup.startup_command(self.script.parent / "elsewhere" / "main.py"), winreg.REG_SZ),
            (startup.startup_command(self.script), winreg.REG_EXPAND_SZ),
        ):
            with self.subTest(entry=entry):
                self.values[startup.RUN_VALUE] = entry
                self.assertFalse(startup.is_enabled(self.script))
                startup.set_enabled(False, self.script)
                with self.assertRaises(startup.StartupCommandError):
                    startup.set_enabled(True, self.script)
                self.assertEqual(self.values[startup.RUN_VALUE], entry)
        self.registry.DeleteValue.assert_not_called()
        self.registry.SetValueEx.assert_not_called()

    def test_missing_key_is_disabled_and_cancellation_does_not_create_it(self):
        self.registry.OpenKey.side_effect = FileNotFoundError
        self.assertFalse(startup.is_enabled(self.script))
        startup.set_enabled(False, self.script)
        self.registry.CreateKeyEx.assert_not_called()

    def test_frozen_command_uses_exe_and_tray_argument(self):
        executable = self.script.with_suffix(".exe")
        with patch.object(startup, "sys", SimpleNamespace(executable=str(executable), frozen=True)):
            startup.set_enabled(True, self.script)
        self.assertEqual(self.values[startup.RUN_VALUE], (f'"{executable}" --startup', winreg.REG_SZ))

    def test_missing_pythonw_and_long_commands_fail_before_registry_write(self):
        with patch.object(startup, "RUN_COMMAND_LIMIT", len(startup.startup_command(self.script))):
            self.assertEqual(startup.startup_command(self.script, validate=True), startup.startup_command(self.script))
        with patch.object(startup, "RUN_COMMAND_LIMIT", 1):
            with self.assertRaisesRegex(startup.StartupCommandError, "260"):
                startup.set_enabled(True, self.script)
        self.pythonw.unlink()
        with self.assertRaisesRegex(startup.StartupCommandError, "pythonw.exe"):
            startup.set_enabled(True, self.script)
        self.registry.CreateKeyEx.assert_not_called()

    def test_window_refreshes_registration_and_recovers_from_failed_toggle(self):
        config = self.script.parent / "data" / "config.json"
        with (
            patch.object(main, "__file__", str(self.script)),
            patch.object(main, "CONFIG_PATH", config),
            patch.object(main, "LogWorker"),
            patch.object(main.GUI, "create_systray_icon", lambda gui: setattr(gui, "icon", Mock())),
            patch.object(main.messagebox, "showerror") as showerror,
        ):
            gui = main.GUI()
            self.addCleanup(gui.quit_window)
            gui.root.update()
            self.assertTrue(gui.startup_button.winfo_ismapped())
            self.assertEqual(gui.startup_button.cget("state"), "normal")
            self.assertEqual(gui.auto_login_button.cget("state"), "disabled")
            self.assertFalse(gui.remember_password.get())
            self.assertFalse(gui.startup_on_login.get())
            self.registry.CreateKeyEx.assert_not_called()

            gui.startup_button.invoke()
            self.assertTrue(gui.startup_on_login.get())
            self.registry.DeleteValue.side_effect = PermissionError
            gui.startup_button.invoke()
            self.assertTrue(gui.startup_on_login.get())
            showerror.assert_called_once()
            gui.hide_window()
            del self.values[startup.RUN_VALUE]
            gui.show_window()
            self.assertFalse(gui.startup_on_login.get())
            self.assertFalse(config.exists())

    def test_autostart_window_stays_withdrawn_until_opened_from_tray(self):
        with (
            patch.object(main, "CONFIG_PATH", self.script.parent / "config.json"),
            patch.object(main, "LogWorker"),
            patch.object(main.GUI, "create_systray_icon", lambda gui: setattr(gui, "icon", Mock())),
        ):
            gui = main.GUI(start_in_tray=True)
            self.addCleanup(gui.quit_window)
            self.assertEqual(gui.root.state(), "withdrawn")
            self.registry.OpenKey.assert_not_called()
            gui.show_window()
            self.assertEqual(gui.root.state(), "normal")
            self.registry.OpenKey.assert_called_once()


class SingleInstanceTests(unittest.TestCase):
    def test_named_mutex_lives_for_the_context_and_duplicate_closes_its_handle(self):
        kernel32 = Mock()
        kernel32.CreateMutexW.return_value = 42
        for error, expected in ((0, True), (startup.ERROR_ALREADY_EXISTS, False)):
            with self.subTest(error=error):
                kernel32.reset_mock()
                with patch.object(startup.ctypes, "WinDLL", return_value=kernel32):
                    with patch.object(startup.ctypes, "get_last_error", return_value=error):
                        with startup.single_instance() as first_instance:
                            self.assertEqual(first_instance, expected)
                            kernel32.CreateMutexW.assert_called_once_with(None, False, startup.MUTEX_NAME)
                            kernel32.CloseHandle.assert_not_called()
                kernel32.CloseHandle.assert_called_once_with(42)

    def test_entry_point_passes_tray_argument_and_skips_duplicate_instance(self):
        for first_instance, arguments, expected in ((True, [], False), (True, ["--startup"], True), (False, [], None)):
            with self.subTest(first_instance=first_instance, arguments=arguments):
                with patch.object(startup, "single_instance") as mutex, patch.object(main, "GUI") as gui:
                    mutex.return_value.__enter__.return_value = first_instance
                    main.run(arguments)
                    if first_instance:
                        gui.assert_called_once_with(start_in_tray=expected)
                        gui.return_value.root.mainloop.assert_called_once()
                    else:
                        gui.assert_not_called()
