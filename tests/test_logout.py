import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from requests import Response, Session
from requests.exceptions import ConnectionError, ReadTimeout

from reconnect import LogoutResult, logout, unbind_current_device


GATEWAY = "http://10.9.1.3/"
LOGOUT = "http://10.9.1.3:801/eportal/"
SESSION_IP = "10.8.42.17"
ONLINE = """
<title>注销页</title><script>
var authsuccess='Dr.COMWebLoginID_3.htm';
var authlogoutIP='';
var authlogoutport=80;
var authlogoutpath='/eportal/?c=ACSetting&a=Logout&ver=1.0';
var authlogoutparam='';
var authlogoutpost='';
var uid='123456@zgyd';pwd='';v46m=0;v4ip='10.8.42.17';v6ip='::';// v4ip='192.0.2.41';
/* v4ip='192.0.2.42'; */
var example = "v4ip='192.0.2.43';";
var template = `v4ip='192.0.2.44';`;
</script>
"""
OFFLINE = """
<title>登录页</title>
<script>var authloginpath='/eportal/?c=Portal&a=login';</script>
"""
ACTUAL_OFFLINE = """
<title>上网登录页</title>
<script>var authloginpath='/eportal/?c=ACSetting&a=Login';</script>
"""
DEVICE = {
    "online_ip": SESSION_IP,
    "is_owner_ip": "1",
    "user_account": "123456@zgyd",
    "online_mac": "a1b2c3d4e5f6",
    "online_session": "online-fixture",
}


def response(status, html="", *, encoding="utf-8"):
    reply = Response()
    reply.status_code = status
    reply._content = html.encode(encoding)
    reply.headers["Set-Cookie"] = "fixture=ignored"
    if status == 302:
        reply.headers["Location"] = "https://example.invalid/unexpected"
    return reply


def device_list(*devices):
    return response(200, f"dr1003({json.dumps({'result': 1, 'list': devices})});")


class LogoutTests(unittest.TestCase):
    def setUp(self):
        send = patch.object(Session, "send", autospec=True)
        delay = patch("reconnect.sleep")
        nonce = patch("reconnect.random", return_value=0.314159)
        self.send = send.start()
        self.delay = delay.start()
        self.addCleanup(send.stop)
        self.addCleanup(delay.stop)
        nonce.start()
        self.addCleanup(nonce.stop)

    def assert_requests(self, urls):
        self.assertEqual(self.send.call_count, len(urls))
        for call, expected_url in zip(self.send.call_args_list, urls):
            session, request = call.args
            if expected_url == LOGOUT:
                url = urlsplit(request.url)
                self.assertEqual(url._replace(query="").geturl(), LOGOUT)
                self.assertEqual(
                    parse_qs(url.query, keep_blank_values=True),
                    {
                        "c": ["Portal"], "a": ["logout"], "callback": ["dr1003"],
                        "login_method": ["1"], "user_account": ["drcom"], "user_password": ["123"],
                        "ac_logout": ["1"], "register_mode": ["1"], "wlan_user_ip": [SESSION_IP],
                        "wlan_user_ipv6": ["::"], "wlan_vlan_id": ["1"], "wlan_user_mac": ["000000000000"],
                        "wlan_ac_ip": [""], "wlan_ac_name": [""], "jsVersion": ["3.3.3"], "v": ["0.314159"],
                    },
                )
                self.assertNotIn("123456", request.url)
            elif expected_url in ("find_mac", "unbind_mac"):
                url = urlsplit(request.url)
                self.assertEqual(url._replace(query="").geturl(), LOGOUT)
                expected = {
                    "c": ["Portal"], "a": [expected_url], "callback": ["dr1003"],
                    "wlan_user_ip": [SESSION_IP], "jsVersion": ["3.3.3"],
                    "v": ["0.314159"], "user_account": ["123456"],
                }
                if expected_url == "find_mac":
                    expected.update(login_method=["1"], find_mac=["0"])
                else:
                    expected["wlan_user_mac"] = ["A1B2C3D4E5F6"]
                self.assertEqual(parse_qs(url.query, keep_blank_values=True), expected)
            else:
                self.assertEqual(request.url, expected_url)
                self.assertEqual(request.headers["Cache-Control"], "no-cache")
            self.assertEqual(request.method, "GET")
            self.assertIsNone(request.body)
            self.assertNotIn("Authorization", request.headers)
            self.assertNotIn("Cookie", request.headers)
            self.assertFalse(session.trust_env)
            self.assertFalse(call.kwargs["proxies"])
            self.assertFalse(call.kwargs["allow_redirects"])
            self.assertTrue(all(seconds > 0 for seconds in call.kwargs["timeout"]))

    def test_fixed_logout_url_and_explicit_login_page_confirm_success(self):
        self.send.side_effect = [
            response(200, ONLINE, encoding="gbk"),
            response(200, 'dr1003({"result":1});'),
            response(200, OFFLINE),
        ]
        self.assertIs(logout(), LogoutResult.SUCCESS)
        self.assert_requests([GATEWAY, LOGOUT, GATEWAY])
        self.delay.assert_called_once_with(1)

    def test_recognizes_offline_page_without_sending_logout(self):
        for page in (
            OFFLINE,
            ACTUAL_OFFLINE,
            '<title>登录页</title><form><input name="upass" type="PASSWORD"></form>',
        ):
            with self.subTest(page=page):
                self.send.reset_mock()
                self.send.side_effect = [response(200, page, encoding="gbk")]
                self.assertIs(logout(), LogoutResult.OFFLINE)
                self.assert_requests([GATEWAY])
        self.delay.assert_not_called()

    def test_unknown_or_unreachable_initial_page_does_not_send_logout(self):
        for initial in (
            response(200, "unexpected"),
            response(200, "<title>注销页</title>"),
            response(200, "<title>登录页</title>"),
            response(200, ONLINE + OFFLINE),
            response(200, "<title>登录页</title><script>// authloginpath='/eportal/?c=Portal&a=login'\n</script>"),
            response(302, ONLINE),
            response(503, OFFLINE),
            ConnectionError(),
        ):
            with self.subTest(initial=initial):
                self.send.reset_mock()
                self.send.side_effect = [initial]
                self.assertIs(logout(), LogoutResult.FAILED)
                self.assert_requests([GATEWAY])
        self.delay.assert_not_called()

    def test_second_check_can_confirm_delayed_logout(self):
        self.send.side_effect = [
            response(200, ONLINE), response(200), response(200, ONLINE), response(200, OFFLINE)
        ]
        self.assertIs(logout(), LogoutResult.SUCCESS)
        self.assert_requests([GATEWAY, LOGOUT, GATEWAY, GATEWAY])
        self.assertEqual([call.args for call in self.delay.call_args_list], [(1,), (2,)])

    def test_refuses_missing_invalid_or_conflicting_session_ipv4s(self):
        for assignment in (
            "",
            "v4ip='invalid';",
            "v4ip='::1';",
            "v4ip='0.0.0.0';",
            "v4ip='10.8.42.17'; v4ip='10.8.42.18';",
            "var fake = \"v4ip='10.8.42.17';\";",
            "<!-- v4ip='10.8.42.17'; -->",
        ):
            with self.subTest(assignment=assignment):
                self.send.reset_mock()
                online = ONLINE.replace(f"v4ip='{SESSION_IP}';", assignment)
                self.send.side_effect = [response(200, online)]
                self.assertIs(logout(), LogoutResult.FAILED)
                self.assert_requests([GATEWAY])
        self.delay.assert_not_called()

    def test_official_acknowledgment_supports_nonstandard_gateway_title(self):
        for body in ('dr1003({"result":1});', 'dr1003({"result":"ok"});', 'dr1003("ok");', "ok"):
            with self.subTest(body=body):
                self.send.reset_mock()
                other_title = response(200, "<title>校园网自助服务</title>")
                self.send.side_effect = [response(200, ONLINE), response(200, body), other_title, other_title]
                self.assertIs(logout(), LogoutResult.SUCCESS)
                self.assert_requests([GATEWAY, LOGOUT, GATEWAY, GATEWAY])

    def test_acknowledgment_never_overrides_an_online_page(self):
        nonstandard_online = ONLINE.replace("注销页", "使用中")
        for first_page, last_page, expected in (
            (ONLINE, ONLINE, LogoutResult.STILL_ONLINE),
            ("<title>其他</title>", nonstandard_online, LogoutResult.FAILED),
            (ONLINE, "<title>其他</title>", LogoutResult.FAILED),
        ):
            with self.subTest(first_page=first_page, last_page=last_page):
                self.send.reset_mock()
                self.send.side_effect = [
                    response(200, ONLINE), response(200, 'dr1003({"result":1});'),
                    response(200, first_page), response(200, last_page),
                ]
                self.assertIs(logout(), expected)
                self.assert_requests([GATEWAY, LOGOUT, GATEWAY, GATEWAY])

    def test_inconclusive_response_cannot_confirm_nonstandard_page(self):
        for reply in (
            response(200, 'dr1003({"result":0,"msg":"ok"});'),
            response(200, 'dr1003({"msg":"1"});'),
            response(200, 'dr1003({"result":1});unexpected()'),
            response(200, '<html>ok</html>'),
            response(302, 'dr1003({"result":1});'),
        ):
            with self.subTest(reply=reply):
                self.send.reset_mock()
                other_title = response(200, "<title>校园网自助服务</title>")
                self.send.side_effect = [response(200, ONLINE), reply, other_title, other_title]
                self.assertIs(logout(), LogoutResult.FAILED)
                self.assert_requests([GATEWAY, LOGOUT, GATEWAY, GATEWAY])

    def test_online_unknown_or_unreachable_checks_do_not_confirm_logout(self):
        checks = (
            response(200, ONLINE),
            response(200, "unexpected"),
            response(302, OFFLINE),
            ReadTimeout(),
        )
        for check in checks:
            with self.subTest(check=check):
                self.send.reset_mock()
                self.send.side_effect = [response(200, ONLINE), response(204), check, check]
                self.assertIs(logout(), LogoutResult.FAILED)
                self.assert_requests([GATEWAY, LOGOUT, GATEWAY, GATEWAY])

    def test_logout_request_errors_never_retry_the_action(self):
        for result in (ReadTimeout(), response(503)):
            with self.subTest(result=result):
                self.send.reset_mock()
                self.send.side_effect = [response(200, ONLINE), result]
                self.assertIs(logout(), LogoutResult.FAILED)
                self.assert_requests([GATEWAY, LOGOUT])
        self.delay.assert_not_called()

    def test_unbinds_only_matching_local_device_and_waits_for_actual_portal(self):
        for uid, device_account in (("123456@zgyd", "123456@zgyd"), ("123456@zgyd", "123456"), ("123456", "123456")):
            with self.subTest(uid=uid, account=device_account):
                self.send.reset_mock()
                self.delay.reset_mock()
                online = response(200, ONLINE.replace("123456@zgyd", uid))
                listing = device_list(
                    dict(DEVICE, online_ip="192.0.2.20"),
                    dict(DEVICE, is_owner_ip="0"),
                    dict(DEVICE, user_account=device_account),
                )
                self.send.side_effect = [
                    online, listing, online, response(200, 'dr1003({"result":1});'),
                    online, response(200, "<title>处理中</title>"), response(200, ACTUAL_OFFLINE, encoding="gbk"),
                ]

                self.assertIs(unbind_current_device(), LogoutResult.SUCCESS)
                self.assert_requests([GATEWAY, "find_mac", GATEWAY, "unbind_mac", GATEWAY, GATEWAY, GATEWAY])
                self.assertEqual([call.args for call in self.delay.call_args_list], [(2,), (4,), (3,)])

    def test_refuses_to_unbind_when_initial_session_is_unavailable_or_ambiguous(self):
        for initial, expected in (
            (response(200, ACTUAL_OFFLINE, encoding="gbk"), LogoutResult.OFFLINE),
            (ReadTimeout(), LogoutResult.FAILED),
            (response(200, ONLINE.replace("uid='123456@zgyd';", "")), LogoutResult.FAILED),
            (response(200, ONLINE.replace("123456@zgyd", "123456@unknown")), LogoutResult.FAILED),
            (response(200, ONLINE.replace("123456@zgyd", "account@zgyd")), LogoutResult.FAILED),
            (response(200, ONLINE.replace("pwd='';", "uid='654321';")), LogoutResult.FAILED),
            (response(200, ONLINE.replace("v46m=0;", "v4ip='192.0.2.11';")), LogoutResult.FAILED),
        ):
            with self.subTest(initial=initial):
                self.send.reset_mock()
                self.send.side_effect = [initial]
                self.assertIs(unbind_current_device(), expected)
                self.assert_requests([GATEWAY])

    def test_unbind_refuses_ambiguous_or_incomplete_device_list(self):
        for listing in (
            response(302),
            response(200, 'dr1003({"result":0,"list":[]});'),
            response(200, 'dr1003({"result":1,"list":{}});'),
            device_list(),
            device_list(dict(DEVICE, online_ip="192.0.2.11")),
            device_list(dict(DEVICE, is_owner_ip="0")),
            device_list(dict(DEVICE, user_account="123456@cucc")),
            device_list(dict(DEVICE, user_account="123457")),
            device_list(dict(DEVICE, online_mac="not_a_valid_mac")),
            device_list(dict(DEVICE, online_session="")),
            device_list({key: value for key, value in DEVICE.items() if key != "online_session"}),
            device_list(DEVICE, dict(DEVICE, online_mac="001122334455")),
        ):
            with self.subTest(listing=listing):
                self.send.reset_mock()
                self.send.side_effect = [response(200, ONLINE), listing]
                self.assertIs(unbind_current_device(), LogoutResult.FAILED)
                self.assert_requests([GATEWAY, "find_mac"])

    def test_unbind_rechecks_exact_session_before_sending_action(self):
        for changed in (
            response(200, ONLINE.replace("123456@zgyd", "123456@ctc")),
            response(200, ONLINE.replace(SESSION_IP, "192.0.2.21")),
            response(200, ACTUAL_OFFLINE, encoding="gbk"),
            ReadTimeout(),
        ):
            with self.subTest(changed=changed):
                self.send.reset_mock()
                self.send.side_effect = [response(200, ONLINE), device_list(DEVICE), changed]
                self.assertIs(unbind_current_device(), LogoutResult.FAILED)
                self.assert_requests([GATEWAY, "find_mac", GATEWAY])

    def test_unbind_rejected_or_lost_action_is_never_retried(self):
        online = response(200, ONLINE)
        for action in (response(200, 'dr1003({"result":0});'), response(302), ReadTimeout()):
            with self.subTest(action=action):
                self.send.reset_mock()
                self.send.side_effect = [online, device_list(DEVICE), online, action]
                self.assertIs(unbind_current_device(), LogoutResult.FAILED)
                self.assert_requests([GATEWAY, "find_mac", GATEWAY, "unbind_mac"])
        self.delay.assert_not_called()

    def test_unbind_requires_explicit_offline_page(self):
        online = response(200, ONLINE)
        self.send.side_effect = [
            online, device_list(DEVICE), online, response(200, 'dr1003({"result":1});'),
            ReadTimeout(), online, response(200, "<title>校园网自助服务</title>"),
        ]
        self.assertIs(unbind_current_device(), LogoutResult.FAILED)
        self.assert_requests([GATEWAY, "find_mac", GATEWAY, "unbind_mac", GATEWAY, GATEWAY, GATEWAY])
