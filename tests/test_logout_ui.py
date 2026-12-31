import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import call, patch

import main
from reconnect import LogoutResult, Result


class LogoutTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(main, "CONFIG_PATH", Path(temporary) / "data" / "config.json"))
        self.enterContext(patch.object(main, "EVENT_POLL_MS", 10))
        self.enterContext(patch.object(main, "LogWorker"))
        self.enterContext(patch.object(main.GUI, "create_systray_icon", self.stub_tray))
        for dialog in ("showerror", "showinfo", "showwarning"):
            self.enterContext(patch.object(main.messagebox, dialog))
        self.confirm = self.enterContext(patch.object(main.messagebox, "askyesno"))
        self.authenticate = self.enterContext(patch.object(main, "authenticate"))
        self.logout = self.enterContext(patch.object(main, "logout"))
        self.unbind = self.enterContext(patch.object(main, "unbind_current_device"))
        self.probe = self.enterContext(patch.object(main, "internet_available", return_value=True))
        self.gui = main.GUI()
        self.addCleanup(self.close_gui)
        self.credentials = ("123", "temporary-secret", "校园网")
        self.gui.student_it.set(self.credentials[0])
        self.gui.password.set(self.credentials[1])

    @staticmethod
    def stub_tray(gui):
        gui.icon = SimpleNamespace(stop=lambda: None)

    def close_gui(self):
        if not self.gui.closing.is_set():
            self.gui.quit_window()

    def wait_for(self, condition):
        deadline = time.monotonic() + 3
        while not condition():
            self.assertLess(time.monotonic(), deadline, self.gui.status.get())
            self.gui.root.update()
            time.sleep(0.01)

    def idle(self):
        return self.gui.active_task is None and self.gui.pending_action is None

    def test_tray_login_decline_preserves_connection_and_trust(self):
        self.gui.finish_manual_login(Result.SUCCESS, self.credentials)
        saved = main.read_config()
        self.authenticate.return_value = Result.ALREADY
        self.confirm.return_value = False
        self.gui.hide_window()
        self.gui.tray_login()
        self.wait_for(lambda: self.confirm.called and self.idle())
        self.confirm.assert_called_once()
        self.assertEqual(self.confirm.call_args.kwargs["default"], "no")
        self.assertIn("保持离线", self.confirm.call_args.args[1])
        self.logout.assert_not_called()
        self.authenticate.assert_called_once_with(*self.credentials)
        self.assertEqual(self.gui.status.get(), main.ALREADY_NOTICE)
        self.assertEqual(self.gui.trusted_credentials, self.credentials)
        self.assertFalse(self.gui.reconnect_paused)
        self.assertEqual(main.read_config(), saved)

    def test_confirmed_logout_verifies_snapshot_once_and_saves_after_success(self):
        self.confirm.return_value = True
        self.logout.return_value = LogoutResult.SUCCESS
        self.authenticate.side_effect = [Result.ALREADY, Result.SUCCESS]
        with patch.object(main, "dpapi", return_value=b"ciphertext"):
            self.gui.remember_password.set(True)
            self.gui.login()
            self.wait_for(lambda: self.gui.trusted_credentials == self.credentials)
        self.confirm.assert_called_once()
        self.logout.assert_called_once_with()
        self.assertEqual(self.authenticate.call_args_list, [call(*self.credentials)] * 2)
        self.assertIn(main.PASSWORD_BLOB_KEY, main.read_config())
        self.assertFalse(self.gui.reconnect_paused)

    def test_offline_then_already_does_not_prompt_again_and_keeps_automatic_login_paused(self):
        self.confirm.return_value = True
        self.logout.return_value = LogoutResult.OFFLINE
        self.authenticate.side_effect = [Result.ALREADY, Result.ALREADY]
        self.gui.login()
        self.wait_for(lambda: self.authenticate.call_count == 2 and self.idle())
        self.confirm.assert_called_once()
        self.logout.assert_called_once_with()
        self.assertTrue(self.gui.reconnect_paused)
        self.assertIsNone(self.gui.trusted_credentials)
        self.assertFalse(main.CONFIG_PATH.exists())
        self.assertIn("未能验证", self.gui.status.get())

    def test_unconfirmed_logout_does_not_authenticate_again(self):
        self.confirm.return_value = True
        self.logout.return_value = LogoutResult.FAILED
        self.authenticate.return_value = Result.ALREADY
        self.gui.login()
        self.wait_for(lambda: self.logout.called and self.idle())
        self.authenticate.assert_called_once_with(*self.credentials)
        self.assertTrue(self.gui.reconnect_paused)
        self.assertIn("无法确认注销", self.gui.status.get())

    def test_rejected_verification_keeps_config_and_leaves_automatic_login_paused(self):
        self.gui.finish_manual_login(Result.SUCCESS, self.credentials)
        saved = main.read_config()
        self.gui.password.set("unverified-password")
        self.authenticate.side_effect = [Result.ALREADY, Result.AUTH_ERROR]
        self.confirm.return_value = True
        self.logout.return_value = LogoutResult.SUCCESS
        self.gui.login()
        self.wait_for(lambda: self.authenticate.call_count == 2 and self.idle())
        self.confirm.assert_called_once()
        self.assertIn("自动登录已暂停", self.gui.status.get())
        self.assertTrue(self.gui.reconnect_paused)
        self.assertEqual(main.read_config(), saved)

    def test_standalone_logout_keeps_remembered_password_and_preference(self):
        self.confirm.return_value = True
        self.logout.return_value = LogoutResult.SUCCESS
        self.gui.remember_password.set(True)
        self.gui.auto_login.set(False)
        with patch.object(main, "dpapi", return_value=b"ciphertext"):
            self.gui.finish_manual_login(Result.SUCCESS, self.credentials)
        saved = main.read_config()
        self.gui.logout_button.invoke()
        self.wait_for(lambda: self.logout.called and self.idle())
        self.authenticate.assert_not_called()
        self.assertEqual(main.read_config(), saved)
        self.assertFalse(self.gui.auto_login.get())
        self.assertTrue(self.gui.reconnect_paused)
        self.assertEqual(self.gui.auto_login_button.cget("state"), "disabled")

    def test_edit_during_logout_drops_verification_and_blocks_duplicate_actions(self):
        self.confirm.return_value = True
        self.authenticate.return_value = Result.ALREADY
        release_logout = Event()
        self.addCleanup(release_logout.set)

        def delayed_logout():
            release_logout.wait(3)
            return LogoutResult.SUCCESS

        self.logout.side_effect = delayed_logout
        self.gui.login()
        self.wait_for(lambda: self.logout.called)
        self.gui.login()
        self.gui.request_logout()
        self.gui.password.set("new-form-value")
        release_logout.set()
        self.wait_for(self.idle)
        self.confirm.assert_called_once()
        self.authenticate.assert_called_once_with(*self.credentials)
        self.logout.assert_called_once_with()
        self.assertTrue(self.gui.reconnect_paused)
        self.assertIn("表单已修改", self.gui.status.get())

    def test_automatic_already_does_not_prompt_or_logout(self):
        gui = self.gui
        gui.finish_manual_login(Result.SUCCESS, self.credentials)
        gui.active_task = "auto"
        gui.finish_network_task(
            "auto", gui.form_revision, gui.auto_login_revision, self.credentials, Result.ALREADY, 0, 0, None
        )
        self.confirm.assert_not_called()
        self.logout.assert_not_called()
        self.assertFalse(gui.reconnect_paused)

    def test_exit_during_confirmation_cancels_logout(self):
        self.authenticate.return_value = Result.ALREADY

        def exit_during_dialog(*args, **kwargs):
            self.gui.quit_window()
            raise main.TclError("dialog closed during exit")

        self.confirm.side_effect = exit_during_dialog
        self.gui.login()
        self.wait_for(self.gui.closing.is_set)
        self.logout.assert_not_called()
        self.authenticate.assert_called_once_with(*self.credentials)

    def test_standalone_logout_decline_leaves_device_bound(self):
        self.confirm.side_effect = [True, False]
        self.logout.return_value = LogoutResult.STILL_ONLINE
        self.gui.request_logout()
        self.wait_for(lambda: self.confirm.call_count == 2 and self.idle())
        self.assertEqual(self.confirm.call_args.kwargs["default"], "no")
        self.assertIn("这会取消该设备的免密上网，可能需重新登录", self.confirm.call_args.args[1])
        self.unbind.assert_not_called()
        self.authenticate.assert_not_called()
        self.assertTrue(self.gui.reconnect_paused)
        self.assertIn("仍在线", self.gui.status.get())

    def test_standalone_logout_confirm_unbind_once_without_authentication(self):
        self.confirm.side_effect = [True, True]
        self.logout.return_value = LogoutResult.STILL_ONLINE
        self.unbind.return_value = LogoutResult.SUCCESS
        self.gui.auto_login.set(False)
        main.write_config({main.AUTO_LOGIN_KEY: False, main.PASSWORD_BLOB_KEY: "protected-example"})
        saved = main.read_config()
        self.gui.request_logout()
        self.wait_for(lambda: self.unbind.called and self.idle())
        self.logout.assert_called_once_with()
        self.unbind.assert_called_once_with()
        self.authenticate.assert_not_called()
        self.assertEqual(self.confirm.call_count, 2)
        self.assertEqual(main.read_config(), saved)
        self.assertFalse(self.gui.auto_login.get())
        self.assertTrue(self.gui.reconnect_paused)

    def test_confirmed_unbind_then_offline_verifies_original_snapshot_once(self):
        self.confirm.side_effect = [True, True]
        self.logout.return_value = LogoutResult.STILL_ONLINE
        self.unbind.return_value = LogoutResult.OFFLINE
        self.authenticate.side_effect = [Result.ALREADY, Result.SUCCESS]
        self.gui.login()
        self.wait_for(lambda: self.gui.trusted_credentials == self.credentials)
        self.assertEqual(self.confirm.call_count, 2)
        self.assertIn("本次提交的凭据验证一次", self.confirm.call_args.args[1])
        self.logout.assert_called_once_with()
        self.unbind.assert_called_once_with()
        self.assertEqual(self.authenticate.call_args_list, [call(*self.credentials)] * 2)
        self.assertFalse(self.gui.reconnect_paused)

    def test_still_online_after_unbind_does_not_prompt_or_verify_again(self):
        self.confirm.side_effect = [True, True]
        self.logout.return_value = LogoutResult.STILL_ONLINE
        self.unbind.return_value = LogoutResult.STILL_ONLINE
        self.authenticate.return_value = Result.ALREADY
        self.gui.login()
        self.wait_for(lambda: self.unbind.called and self.idle())
        self.assertEqual(self.confirm.call_count, 2)
        self.unbind.assert_called_once_with()
        self.authenticate.assert_called_once_with(*self.credentials)
        self.assertIn("解绑注销后仍在线", self.gui.status.get())
        self.assertTrue(self.gui.reconnect_paused)

    def test_failed_unbind_does_not_verify_credentials(self):
        self.confirm.side_effect = [True, True]
        self.logout.return_value = LogoutResult.STILL_ONLINE
        self.unbind.return_value = LogoutResult.FAILED
        self.authenticate.return_value = Result.ALREADY
        self.gui.login()
        self.wait_for(lambda: self.unbind.called and self.idle())
        self.assertEqual(self.confirm.call_count, 2)
        self.authenticate.assert_called_once_with(*self.credentials)
        self.assertIn("无法确认解绑注销状态", self.gui.status.get())

    def test_edit_while_unbind_is_running_discards_followup_verification(self):
        self.confirm.side_effect = [True, True]
        self.logout.return_value = LogoutResult.STILL_ONLINE
        self.authenticate.return_value = Result.ALREADY
        release_unbind = Event()
        self.addCleanup(release_unbind.set)

        def delayed_unbind():
            release_unbind.wait(3)
            return LogoutResult.SUCCESS

        self.unbind.side_effect = delayed_unbind
        self.gui.login()
        self.wait_for(lambda: self.unbind.called)
        self.gui.password.set("edited-during-unbind")
        release_unbind.set()
        self.wait_for(self.idle)
        self.authenticate.assert_called_once_with(*self.credentials)
        self.assertTrue(self.gui.reconnect_paused)
        self.assertIn("表单已修改", self.gui.status.get())

    def test_edit_during_second_confirmation_cancels_unbind(self):
        self.logout.return_value = LogoutResult.STILL_ONLINE
        self.authenticate.return_value = Result.ALREADY

        def update_form_on_unbind_confirmation(*args, **kwargs):
            if self.confirm.call_count == 2:
                self.gui.password.set("edited-value")
                self.gui.login()
                self.gui.request_logout()
            return True

        self.confirm.side_effect = update_form_on_unbind_confirmation
        self.gui.login()
        self.wait_for(lambda: self.confirm.call_count == 2 and self.idle())
        self.unbind.assert_not_called()
        self.authenticate.assert_called_once_with(*self.credentials)
        self.assertIn("表单已修改", self.gui.status.get())

    def test_exit_during_second_confirmation_cancels_unbind(self):
        self.logout.return_value = LogoutResult.STILL_ONLINE

        def exit_on_unbind_confirmation(*args, **kwargs):
            if self.confirm.call_count == 2:
                self.gui.quit_window()
                raise main.TclError("dialog closed during exit")
            return True

        self.confirm.side_effect = exit_on_unbind_confirmation
        self.gui.request_logout()
        self.wait_for(self.gui.closing.is_set)
        self.unbind.assert_not_called()
        self.authenticate.assert_not_called()
