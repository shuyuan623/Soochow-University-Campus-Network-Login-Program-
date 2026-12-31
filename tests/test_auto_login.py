import unittest
from base64 import b64encode
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import main
from reconnect import Result


class AutoLoginTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(main, "CONFIG_PATH", Path(directory) / "data" / "config.json"))
        self.enterContext(patch.object(main, "LogWorker"))
        self.enterContext(patch.object(main.messagebox, "askyesno", return_value=False))
        self.enterContext(patch.object(main.messagebox, "showerror"))
        self.enterContext(patch.object(main.messagebox, "showinfo"))
        self.enterContext(patch.object(main.messagebox, "showwarning"))
        self.enterContext(patch.object(main, "authenticate", side_effect=AssertionError("Unexpected network call")))
        self.enterContext(patch.object(main, "logout", side_effect=AssertionError("Unexpected network call")))
        self.enterContext(patch.object(main, "internet_available", side_effect=AssertionError("Unexpected network call")))
        self.enterContext(patch.object(main.GUI, "create_systray_icon", self.stub_tray))
        self.credentials = ("test-account", "test-password", "校园网")

    @staticmethod
    def stub_tray(gui):
        gui.icon = SimpleNamespace(stop=lambda: None)

    def create_gui(self):
        gui = main.GUI()
        self.addCleanup(self.close_gui, gui)
        return gui

    @staticmethod
    def close_gui(gui):
        if not gui.closing.is_set():
            gui.quit_window()

    def test_checkbox_visible_and_disabled_until_manual_success(self):
        gui = self.create_gui()
        gui.root.update()
        self.assertEqual(gui.auto_login_button.cget("text"), "自动登录")
        self.assertTrue(gui.auto_login_button.winfo_ismapped())
        self.assertEqual(gui.auto_login_button.cget("state"), "disabled")
        gui.finish_manual_login(Result.ALREADY, self.credentials)
        self.assertEqual(gui.auto_login_button.cget("state"), "disabled")
        self.assertIsNone(gui.trusted_credentials)

        gui.finish_manual_login(Result.SUCCESS, self.credentials)
        self.assertEqual(gui.auto_login_button.cget("state"), "normal")
        self.assertTrue(gui.auto_login.get())
        gui.password.set("unverified-edit")
        gui.finish_manual_login(Result.ALREADY, ("test-account", "unverified-edit", "校园网"))
        self.assertEqual(gui.auto_login_button.cget("state"), "disabled")
        self.assertEqual(gui.trusted_credentials, self.credentials)

    def test_toggle_preserves_config_and_manual_login_preserves_disabled_preference(self):
        protected = b64encode(b"mock-blob").decode()
        saved = {
            "学号": self.credentials[0],
            "运营商": self.credentials[2],
            main.PASSWORD_BLOB_KEY: protected,
            "保留设置": 42,
        }
        main.write_config(saved)
        with patch.object(main, "dpapi", return_value=self.credentials[1].encode()):
            gui = self.create_gui()
            self.assertEqual(gui.auto_login_button.cget("state"), "normal")
            gui.finish_manual_login(Result.ALREADY, self.credentials)
            self.assertEqual(gui.auto_login_button.cget("state"), "normal")
            gui.auto_login_button.invoke()
            self.assertEqual(main.read_config(), {**saved, main.AUTO_LOGIN_KEY: False})
            gui.quit_window()

            reopened = self.create_gui()
            self.assertFalse(reopened.auto_login.get())
            self.assertEqual(reopened.auto_login_button.cget("state"), "normal")
            reopened.remember_password.set(False)
            reopened.forget_password()
            reopened.finish_manual_login(Result.SUCCESS, self.credentials)
            self.assertEqual(
                main.read_config(), {"学号": self.credentials[0], "运营商": self.credentials[2], main.AUTO_LOGIN_KEY: False},
            )
            self.assertIn("自动登录已关闭", reopened.status.get())

    def test_switch_off_without_remembering_never_persists_session_password(self):
        gui = self.create_gui()
        gui.finish_manual_login(Result.SUCCESS, self.credentials)
        gui.auto_login_button.invoke()
        self.assertEqual(
            main.read_config(), {"学号": self.credentials[0], "运营商": self.credentials[2], main.AUTO_LOGIN_KEY: False},
        )
        self.assertNotIn(self.credentials[1], main.CONFIG_PATH.read_text(encoding="utf-8"))
        gui.student_it.set(self.credentials[0])
        gui.password.set(self.credentials[1])
        with patch.object(gui, "start_network_task") as start:
            gui.login()
            start.assert_called_once_with("manual", main.authenticate, *self.credentials)

    def test_probe_started_before_toggle_is_discarded_even_after_reenabling(self):
        gui = self.create_gui()
        gui.finish_manual_login(Result.SUCCESS, self.credentials)
        spy = Mock()
        gui.start_network_task = spy
        gui.retry_policy.observe(False, 0)
        gui.active_task = "probe"
        revision = gui.form_revision
        auto_revision = gui.auto_login_revision
        gui.auto_login_button.invoke()
        gui.auto_login_button.invoke()
        gui.finish_network_task("probe", revision, auto_revision, (), False, 70, 1, None)
        spy.assert_not_called()
        gui.finish_network_task("probe", revision, gui.auto_login_revision, (), False, 71, 1, None)
        spy.assert_called_once_with("auto", main.authenticate, *self.credentials)

    def test_third_in_flight_failure_locks_switch_even_after_user_turns_it_off(self):
        gui = self.create_gui()
        gui.finish_manual_login(Result.SUCCESS, self.credentials)
        gui.retry_policy.observe(False, 0)
        for finished_at in (61, 121):
            self.assertTrue(gui.retry_policy.observe(False, finished_at))
            gui.retry_policy.record(Result.AUTH_ERROR, finished_at)
        self.assertTrue(gui.retry_policy.observe(False, 181))
        gui.active_task = "auto"
        auto_revision = gui.auto_login_revision
        gui.auto_login_button.invoke()
        gui.finish_network_task("auto", gui.form_revision, auto_revision, self.credentials, Result.AUTH_ERROR, 182, 1, None)
        self.assertTrue(gui.retry_policy.stopped)
        self.assertEqual(gui.auto_login_button.cget("state"), "disabled")
        gui.auto_login_button.invoke()
        self.assertFalse(gui.auto_login.get())
        gui.finish_manual_login(Result.ALREADY, self.credentials)
        self.assertTrue(gui.retry_policy.stopped)
        gui.finish_manual_login(Result.SUCCESS, self.credentials)
        self.assertFalse(gui.retry_policy.stopped)
        self.assertFalse(gui.auto_login.get())
        self.assertEqual(gui.auto_login_button.cget("state"), "normal")
