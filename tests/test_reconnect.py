import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from requests import Response, Session
from requests.exceptions import ConnectionError, InvalidURL, SSLError, Timeout

from reconnect import ISP, Result, RetryPolicy, authenticate, internet_available


def response(status, body="", *, encoding="utf-8", declaration="utf-8"):
    reply = Response()
    reply.status_code = status
    reply.encoding = declaration
    reply._content = body.encode(encoding)
    return reply


class RequestTests(unittest.TestCase):
    def setUp(self):
        send_patch = patch.object(Session, "send", autospec=True)
        self.send = send_patch.start()
        self.addCleanup(send_patch.stop)
        self.portal = response(200, "Gateway 10.9.1.3, client 10.8.0.17, DNS 10.8.0.1")
        delay_patch = patch("reconnect.sleep")
        self.delay = delay_patch.start()
        self.addCleanup(delay_patch.stop)

    def test_login_preserves_the_original_request(self):
        self.send.side_effect = [self.portal, response(200, 'dr1003({"result":1,"ret_code":0});')]

        self.assertIs(authenticate("123456", "test&+?密码", "中国移动"), Result.SUCCESS)
        self.assertEqual(ISP, {"校园网": "", "中国移动": "@zgyd", "中国电信": "@ctc", "中国联通": "@cucc"})
        portal_call, login_call = self.send.call_args_list
        self.assertEqual(portal_call.args[1].url, "http://10.9.1.3/")
        login_url = urlsplit(login_call.args[1].url)
        self.assertEqual((login_url.scheme, login_url.netloc, login_url.path), ("http", "10.9.1.3:801", "/eportal/"))
        self.assertEqual(
            parse_qs(login_url.query),
            {
                "c": ["Portal"], "a": ["login"], "login_method": ["1"],
                "user_account": ["123456@zgyd"], "user_password": ["test&+?密码"],
                "wlan_user_ip": ["10.8.0.17"],
            },
        )
        self.assert_direct_requests()

    def assert_direct_requests(self):
        for call in self.send.call_args_list:
            session, request = call.args
            self.assertFalse(session.trust_env)
            self.assertFalse(call.kwargs["allow_redirects"])
            self.assertFalse(call.kwargs["proxies"])
            self.assertTrue(call.kwargs["verify"])
            self.assertTrue(all(seconds > 0 for seconds in call.kwargs["timeout"]))
            self.assertNotIn("Authorization", request.headers)

    def test_requires_login_input_before_sending(self):
        for student_it, password, carrier in (
            ("", "dummy", "校园网"),
            ("123", "", "校园网"),
            ("123", "dummy", "unknown"),
            ("123", "dummy", []),
        ):
            with self.subTest(student_it=student_it, carrier=carrier):
                self.assertIs(authenticate(student_it, password, carrier), Result.OTHER)
        self.send.assert_not_called()

    def test_logout_page_does_not_send_credentials(self):
        body = """<html><head><title>注销页</title><script>
            var authlogoutpath = "/logout";
            var authsuccess='Dr.COMWebLoginID_3.htm';
            </script></head></html>"""
        for encoding, declaration in (("utf-8", "utf-8"), ("gbk", "GBK"), ("gbk", None), ("gbk", "ISO-8859-1")):
            with self.subTest(encoding=encoding, declaration=declaration):
                self.send.reset_mock()
                self.send.side_effect = [response(200, body, encoding=encoding, declaration=declaration)]
                self.assertIs(authenticate("123", "dummy", "校园网"), Result.ALREADY)
                self.send.assert_called_once()
                request = self.send.call_args.args[1]
                self.assertEqual(request.url, "http://10.9.1.3/")
                self.assertIsNone(request.body)
                self.assert_direct_requests()

    def test_partial_logout_markers_still_follow_the_login_flow(self):
        paths = """<script>var authlogoutpath="/logout";
            var authsuccess='Dr.COMWebLoginID_3.htm';</script>"""
        for markup in (
            "<title>登录页</title>" + paths,
            "<title>注销页帮助</title>" + paths,
            "<title>注销页</title>",
            "<title>注销页</title><script>var authsuccess='Dr.COMWebLoginID_3.htm';</script>",
            "<!-- <title>注销页</title> -->" + paths,
            """<script>var template = "<title>注销页</title>";</script>""" + paths,
        ):
            with self.subTest(markup=markup):
                self.send.reset_mock()
                self.send.side_effect = [
                    response(200, markup + "10.9.1.3 10.8.0.17"),
                    response(200, '{"ret_code": 1}'),
                ]
                self.assertIs(authenticate("123", "dummy", "校园网"), Result.AUTH_ERROR)
                self.assertEqual(self.send.call_count, 2)

    def test_invalid_gateway_page_does_not_send_credentials(self):
        for reply in (response(302), response(503), response(200, "10.9.1.3"), response(200, "10.9.1.3 999.1.1.1")):
            with self.subTest(status=reply.status_code, body=reply.text):
                self.send.reset_mock()
                self.send.return_value = reply
                self.assertIs(authenticate("123", "dummy", "校园网"), Result.OTHER)
                self.send.assert_called_once()

    def test_gateway_transport_errors(self):
        for calls in ([ConnectionError()], [Timeout()]):
            with self.subTest(calls=calls):
                self.send.side_effect = calls
                self.assertIs(authenticate("123", "dummy", "校园网"), Result.GATEWAY_ERROR)
        self.send.side_effect = InvalidURL()
        self.assertIs(authenticate("123", "dummy", "校园网"), Result.OTHER)
        self.delay.assert_not_called()

    def test_login_response_classification(self):
        cases = (
            (200, '{"ret_code": 1}', Result.AUTH_ERROR),
            (200, 'dr1003( {"result": 0, "ret_code": "2"} );', Result.ALREADY),
            (200, '{"ret_code": 0}', Result.SUCCESS),
            (200, '\ufeff{"result": 1}', Result.SUCCESS),
            (200, '{"ret_code": 10}', Result.OTHER),
            (200, '{"ret_code": false, "result": 1}', Result.OTHER),
            (200, '{"ret_code": 0, "result": 0}', Result.OTHER),
            (200, '{"ret_code": 7, "result": 1}', Result.OTHER),
            (200, '{"ret_code": 1, "ret_code": 0}', Result.OTHER),
            (200, '{"msg": "已登录"}', Result.OTHER),
            (200, '<html>{"ret_code":0}</html>', Result.OTHER),
            (200, 'dr1003({"ret_code":0}); unexpected()', Result.OTHER),
            (200, '[{"ret_code":0}]', Result.OTHER),
            (200, '{"ret_code":0', Result.OTHER),
            (200, '', Result.OTHER),
            (302, '{"ret_code":0}', Result.OTHER),
            (503, '{"ret_code":0}', Result.OTHER),
        )
        for status, body, expected in cases:
            with self.subTest(status=status, body=body):
                self.send.reset_mock()
                self.delay.reset_mock()
                replies = [self.portal, response(status, body)]
                if expected is Result.OTHER:
                    replies.extend((self.portal, self.portal))
                self.send.side_effect = replies
                self.assertIs(authenticate("123", "dummy", "校园网"), expected)
                self.assertEqual(self.send.call_count, len(replies))
                self.assertEqual(self.delay.call_count, len(replies) - 2)

    def online_page(self, script=""):
        return response(
            200,
            "<title>注销页</title><script>var authlogoutpath='/logout';"
            f"var authsuccess='Dr.COMWebLoginID_3.htm';{script}</script>",
            encoding="gbk",
            declaration=None,
        )

    def assert_verification_requests(self, count):
        calls = self.send.call_args_list
        self.assertEqual(len(calls), count + 2)
        self.assertEqual(urlsplit(calls[1].args[1].url).path, "/eportal/")
        for call in calls[2:]:
            request = call.args[1]
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url, "http://10.9.1.3/")
            self.assertIsNone(request.body)
            self.assertNotIn("Cookie", request.headers)
        self.assert_direct_requests()

    def test_matching_logout_identity_confirms_unknown_outcomes(self):
        outcomes = (response(302), response(200, "<html>Unexpected</html>"), Timeout(), ConnectionError())
        for outcome in outcomes:
            for uid in ("123", "123@zgyd"):
                with self.subTest(outcome=outcome, uid=uid):
                    self.send.reset_mock()
                    self.delay.reset_mock()
                    self.send.side_effect = [self.portal, outcome, self.online_page(f"var uid='{uid}';")]
                    self.assertIs(authenticate("123", "dummy", "中国移动"), Result.SUCCESS)
                    self.assert_verification_requests(1)
                    self.delay.assert_called_once_with(1)

    def test_second_verification_can_confirm_when_gateway_is_still_changing(self):
        self.send.side_effect = [self.portal, Timeout(), self.portal, self.online_page("uid='123';")]
        self.assertIs(authenticate("123", "dummy", "校园网"), Result.SUCCESS)
        self.assert_verification_requests(2)
        self.assertEqual([call.args for call in self.delay.call_args_list], [(1,), (2,)])

    def test_logout_without_matching_identity_never_trusts_submitted_credentials(self):
        for script in (
            "",
            "uid='1234';",
            "uid='123@cucc';",
            "uid='123'; uid='456';",
            "// uid='123';\n",
            """var template = "uid='123';";""",
        ):
            with self.subTest(script=script):
                self.send.reset_mock()
                self.send.side_effect = [self.portal, response(302), self.online_page(script)]
                self.assertIs(authenticate("123", "dummy", "中国移动"), Result.ALREADY)
                self.assert_verification_requests(1)

    def test_unconfirmed_outcome_never_resends_authentication(self):
        redirect = self.online_page("uid='123';")
        redirect.status_code = 302
        self.send.side_effect = [self.portal, Timeout(), redirect, Timeout()]
        self.assertIs(authenticate("123", "dummy", "校园网"), Result.OTHER)
        self.assert_verification_requests(2)
        self.assertEqual(self.delay.call_count, 2)

    def test_probe_falls_back_and_sends_no_credentials(self):
        self.send.side_effect = [SSLError(), response(204)]
        self.assertTrue(internet_available())
        urls = [urlsplit(call.args[1].url) for call in self.send.call_args_list]
        self.assertEqual(len({url.hostname for url in urls}), 2)
        for url in urls:
            self.assertEqual(url.scheme, "https")
            self.assertFalse(url.query)
            self.assertIsNone(url.username)
        self.assert_direct_requests()

    def test_probe_stops_after_verified_response(self):
        self.send.side_effect = [response(204)]
        self.assertTrue(internet_available())
        self.send.assert_called_once()

    def test_probe_rejects_portal_pages_redirects_and_nonempty_bodies(self):
        for first_reply in (response(200, "<html>portal</html>"), response(302), Timeout()):
            self.send.side_effect = [first_reply, response(204, "unexpected")]
            self.assertFalse(internet_available())


class RetryPolicyTests(unittest.TestCase):
    def test_first_attempt_requires_more_than_a_minute_continuously_offline(self):
        policy = RetryPolicy()
        self.assertFalse(policy.observe(False, 0))
        self.assertFalse(policy.observe(False, 60))
        self.assertFalse(policy.observe(True, 61))
        self.assertFalse(policy.observe(False, 62))
        self.assertFalse(policy.observe(False, 122))
        self.assertTrue(policy.observe(False, 122.01))
        self.assertFalse(policy.observe(False, 123))

    def test_waits_from_completion_time_before_retrying(self):
        for result in Result:
            with self.subTest(result=result):
                policy = RetryPolicy()
                policy.observe(False, 0)
                self.assertTrue(policy.observe(False, 61))
                policy.record(result, 70)
                delay = 180 if result is Result.GATEWAY_ERROR else 60
                self.assertFalse(policy.observe(False, 70 + delay - 0.01))
                self.assertTrue(policy.observe(False, 70 + delay))

    def test_recovery_clears_gateway_retry_timer(self):
        policy = RetryPolicy()
        policy.observe(False, 0)
        self.assertTrue(policy.observe(False, 61))
        policy.record(Result.GATEWAY_ERROR, 62)
        self.assertFalse(policy.observe(True, 70))
        self.assertFalse(policy.observe(False, 75))
        self.assertFalse(policy.observe(False, 135))
        self.assertTrue(policy.observe(False, 136))

    def test_late_gateway_error_does_not_delay_new_outage(self):
        policy = RetryPolicy()
        policy.observe(False, 0)
        self.assertTrue(policy.observe(False, 61))
        self.assertFalse(policy.observe(True, 62))
        self.assertFalse(policy.observe(False, 63))
        policy.record(Result.GATEWAY_ERROR, 65)
        self.assertFalse(policy.observe(False, 123))
        self.assertTrue(policy.observe(False, 124))

    def test_locks_after_three_consecutive_errors_until_policy_is_replaced(self):
        policy = RetryPolicy()
        policy.observe(False, 0)
        for failure, now in enumerate((61, 121, 181), start=1):
            self.assertTrue(policy.observe(False, now))
            policy.record(Result.AUTH_ERROR, now)
            self.assertEqual(policy.failures, failure)
        self.assertTrue(policy.stopped)
        self.assertFalse(policy.observe(False, 241))
        self.assertFalse(policy.observe(True, 500))
        self.assertFalse(policy.observe(False, 501))
        self.assertFalse(policy.observe(False, 600))
        self.assertEqual(policy.failures, 3)
        self.assertFalse(RetryPolicy().stopped)

    def test_other_login_results_interrupt_authentication_error_streak(self):
        for result in (Result.SUCCESS, Result.ALREADY, Result.GATEWAY_ERROR, Result.OTHER):
            with self.subTest(result=result):
                policy = RetryPolicy()
                policy.observe(False, 0)
                for now, attempt_result in ((61, Result.AUTH_ERROR), (121, Result.AUTH_ERROR), (181, result)):
                    self.assertTrue(policy.observe(False, now))
                    policy.record(attempt_result, now)
                self.assertEqual(policy.failures, 0)
                self.assertFalse(policy.stopped)
                self.assertTrue(policy.observe(False, 362))
                policy.record(Result.AUTH_ERROR, 362)
                self.assertEqual(policy.failures, 1)
                self.assertFalse(policy.stopped)


if __name__ == "__main__":
    unittest.main()
