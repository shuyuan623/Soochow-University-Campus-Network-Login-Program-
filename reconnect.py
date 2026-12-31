import json
import re
from enum import Enum, auto
from html.parser import HTMLParser
from ipaddress import IPv4Address
from random import random
from time import sleep

from requests import Session
from requests.exceptions import ConnectionError, RequestException, Timeout


ISP = {"校园网": "", "中国移动": "@zgyd", "中国电信": "@ctc", "中国联通": "@cucc"}

_GATEWAY_URL = "http://10.9.1.3"
_EPORTAL_URL = f"{_GATEWAY_URL}:801/eportal/"
_PROBE_URLS = (
    "https://connect.rom.miui.com/generate_204",
    "https://connectivitycheck.platform.hicloud.com/generate_204",
)
_TIMEOUT = (3, 3)
_VERIFY_DELAYS = (1, 2)
_UNBIND_VERIFY_DELAYS = (2, 4, 3)
_IP_PATTERN = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_LOGOUT_PATH = re.compile(r"""\bauthlogoutpath["']?\s*[:=]""", re.IGNORECASE)
_LOGIN_PATH = re.compile(
    r"""//[^\r\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`"""
    r"""|(?<![\w$.])authloginpath\s*[:=]\s*(?P<login>['"])/eportal/\?c=(?:Portal|ACSetting)&a=login"""
    r"""(?:&[^'"]*)?(?P=login)""",
    re.IGNORECASE,
)
_AUTH_SUCCESS = re.compile(
    r"""\bauthsuccess["']?\s*[:=]\s*(['"])Dr\.COMWebLoginID_3\.htm\1""", re.IGNORECASE
)
# Skip JavaScript comments and strings so examples do not identify the session.
_SESSION_FIELDS = re.compile(
    r"""(?://|<!--|(?m:^[ \t]*-->))[^\r\n]*|/\*[\s\S]*?\*/"""
    r"""|'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`"""
    r"""|(?<![\w$.])(?P<field>uid|v4ip)\s*=\s*(?P<quote>['"])(?P<value>[^'"\r\n]*)(?P=quote)"""
    r"""(?=\s*(?:[,;}\r\n]|$))"""
)
_JSONP_PATTERN = re.compile(
    r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*\s*\(\s*(\{.*\})\s*\)\s*;?",
    re.DOTALL,
)
_DR1003_JSONP = re.compile(r"dr1003\s*\(\s*(.*?)\s*\)\s*;?", re.DOTALL)
_DEVICE_MAC = re.compile(r"[0-9a-fA-F]{12}")
_OFFLINE_SECONDS = 60
_RETRY_SECONDS = 60
_GATEWAY_RETRY_SECONDS = 180
_MAX_AUTH_FAILURES = 3


class Result(Enum):
    SUCCESS = auto()
    ALREADY = auto()
    AUTH_ERROR = auto()
    GATEWAY_ERROR = auto()
    OTHER = auto()


class LogoutResult(Enum):
    SUCCESS = auto()
    OFFLINE = auto()
    FAILED = auto()
    STILL_ONLINE = auto()


def _direct_session() -> Session:
    session = Session()
    session.trust_env = False
    return session


def _unique_fields(fields: list[tuple]) -> dict:
    data = dict(fields)
    if len(data) != len(fields):
        raise ValueError("Duplicate JSON field")
    return data


def _code(value: object) -> str | None:
    if type(value) in (int, str):
        return str(value)
    return None


def _login_result(body: str) -> Result:
    body = body.lstrip("\ufeff").strip()
    callback = _JSONP_PATTERN.fullmatch(body)
    if callback:
        body = callback[1]

    try:
        data = json.loads(body, object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        return Result.OTHER
    if not isinstance(data, dict):
        return Result.OTHER

    ret_code = _code(data.get("ret_code"))
    if ret_code == "1":
        return Result.AUTH_ERROR
    if ret_code == "2":
        return Result.ALREADY
    if "ret_code" in data and ret_code != "0":
        return Result.OTHER
    if _code(data.get("result")) == "1" or (ret_code == "0" and "result" not in data):
        return Result.SUCCESS
    return Result.OTHER


def _parse_dr1003(body: str) -> object:
    callback = _DR1003_JSONP.fullmatch(body.lstrip("\ufeff").strip())
    if callback is None:
        return None
    try:
        return json.loads(callback[1], object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        return None


def _logout_acknowledged(body: str) -> bool:
    if body.lstrip("\ufeff").strip() == "ok":
        return True
    data = _parse_dr1003(body)
    if isinstance(data, dict):
        if "result" in data:
            return _code(data["result"]) in ("1", "ok")
        return data.get("msg") == "ok"
    return data == "ok"


class _GatewayPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.title = None
        self.has_title = False
        self.has_login_title = False
        self.has_login_path = False
        self.has_password_field = False
        self.has_logout_title = False
        self.has_logout_path = False
        self.has_auth_success = False
        self.in_script = False
        self.uids = set()
        self.session_ipv4s = set()

    @property
    def is_logout_page(self):
        return self.has_logout_title and self.has_logout_path and self.has_auth_success

    @property
    def is_login_page(self):
        return (
            self.has_login_title and not self.has_logout_title
            and (self.has_login_path or self.has_password_field)
        )

    @property
    def has_online_session(self):
        return self.has_logout_title or (
            self.has_logout_path and self.has_auth_success
            and bool(self.session_ipv4s) and any(self.uids)
        )

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.title = []
        elif tag == "script":
            self.in_script = True
        elif tag == "input":
            self.has_password_field |= any(
                key == "type" and (value or "").lower() == "password" for key, value in attrs
            )

    def handle_endtag(self, tag):
        if tag == "title" and self.title is not None:
            title = "".join(self.title).strip()
            self.has_title |= bool(title)
            self.has_login_title |= title in ("登录页", "登陆页", "上网登录页")
            self.has_logout_title |= title == "注销页"
            self.title = None
        elif tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if self.title is not None:
            self.title.append(data)
        else:
            self.has_logout_path |= bool(_LOGOUT_PATH.search(data))
            self.has_auth_success |= bool(_AUTH_SUCCESS.search(data))
            if self.in_script:
                self.has_login_path |= any(match["login"] for match in _LOGIN_PATH.finditer(data))
                for match in _SESSION_FIELDS.finditer(data):
                    if match["field"] == "uid":
                        self.uids.add(match["value"])
                    elif match["field"] == "v4ip":
                        try:
                            address = IPv4Address(match["value"])
                        except ValueError:
                            continue
                        if not address.is_unspecified:
                            self.session_ipv4s.add(str(address))


def _gateway_text(content: bytes) -> str:
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return content.decode("gbk", errors="replace")


def _parse_gateway_page(page) -> _GatewayPage | None:
    parsed = _GatewayPage()
    try:
        parsed.feed(_gateway_text(page.content))
        parsed.close()
    except (AssertionError, ValueError):
        # 解析不完整的页面无法确认在线状态。
        return None
    return parsed


def _read_gateway_page() -> _GatewayPage | None:
    try:
        with _direct_session() as session:
            response = session.get(
                _GATEWAY_URL, headers={"Cache-Control": "no-cache"},
                timeout=_TIMEOUT, allow_redirects=False,
            )
    except RequestException:
        return None
    if 200 <= response.status_code < 300:
        return _parse_gateway_page(response)
    return None


def _verify_login(student_it: str, account: str, initial_page_parsed: bool) -> Result:
    known_uids = {student_it, account} if initial_page_parsed and re.fullmatch(r"[0-9]+", student_it) else set()
    for delay in _VERIFY_DELAYS:
        sleep(delay)
        page = _read_gateway_page()
        if page is not None and page.is_logout_page:
            if len(page.uids) == 1 and page.uids <= known_uids:
                return Result.SUCCESS
            return Result.ALREADY
    return Result.OTHER


def authenticate(student_it: str, password: str, carrier: str) -> Result:
    if not isinstance(student_it, str) or not student_it:
        return Result.OTHER
    if not isinstance(password, str) or not password:
        return Result.OTHER
    if not isinstance(carrier, str) or carrier not in ISP:
        return Result.OTHER

    try:
        with _direct_session() as session:
            page = session.get(_GATEWAY_URL, timeout=_TIMEOUT, allow_redirects=False)
            if not 200 <= page.status_code < 300:
                return Result.OTHER
            initial_page = _parse_gateway_page(page)
            if initial_page is not None and initial_page.is_logout_page:
                return Result.ALREADY

            candidates = _IP_PATTERN.findall(page.text)
            if len(candidates) < 2:
                return Result.OTHER
            # 原登录流程使用网关页面中出现的第二个 IPv4 地址。
            user_ip = IPv4Address(candidates[1])

            account = student_it + ISP[carrier]
            try:
                response = session.get(
                    _EPORTAL_URL,
                    params={
                        "c": "Portal",
                        "a": "login",
                        "login_method": "1",
                        "user_account": account,
                        "user_password": password,
                        "wlan_user_ip": str(user_ip),
                    },
                    timeout=_TIMEOUT,
                    allow_redirects=False,
                )
            except RequestException:
                result = Result.OTHER
            else:
                result = _login_result(response.text) if 200 <= response.status_code < 300 else Result.OTHER
            if result is not Result.OTHER:
                return result
            return _verify_login(student_it, account, initial_page is not None)
    except (ConnectionError, Timeout):
        return Result.GATEWAY_ERROR
    except (RequestException, ValueError):
        return Result.OTHER


def logout() -> LogoutResult:
    page = _read_gateway_page()
    if page is None:
        return LogoutResult.FAILED
    if page.is_login_page:
        return LogoutResult.OFFLINE
    if not page.is_logout_page or page.has_login_title or len(page.session_ipv4s) != 1:
        return LogoutResult.FAILED

    (session_ip,) = page.session_ipv4s
    try:
        with _direct_session() as session:
            response = session.get(
                _EPORTAL_URL,
                params={
                    "c": "Portal",
                    "a": "logout",
                    "callback": "dr1003",
                    "login_method": "1",
                    "user_account": "drcom",
                    "user_password": "123",
                    "ac_logout": "1",
                    "register_mode": "1",
                    "wlan_user_ip": session_ip,
                    "wlan_user_ipv6": "::",
                    "wlan_vlan_id": "1",
                    "wlan_user_mac": "000000000000",
                    "wlan_ac_ip": "",
                    "wlan_ac_name": "",
                    "jsVersion": "3.3.3",
                    "v": random(),
                },
                timeout=_TIMEOUT,
                allow_redirects=False,
            )
    except RequestException:
        return LogoutResult.FAILED
    if not 200 <= response.status_code < 400:
        return LogoutResult.FAILED

    acknowledged = 200 <= response.status_code < 300 and _logout_acknowledged(response.text)
    online_seen = False
    for delay in _VERIFY_DELAYS:
        sleep(delay)
        page = _read_gateway_page()
        if page is None:
            continue
        if page.is_login_page:
            return LogoutResult.SUCCESS
        if page.has_online_session:
            online_seen = True
        elif acknowledged and page.has_login_path:
            return LogoutResult.SUCCESS
    # 认证中心明确确认后，允许网关返回使用其他标题的页面。
    if acknowledged and page is not None:
        if page.is_logout_page and not page.has_login_title:
            return LogoutResult.STILL_ONLINE
        if page.has_title and not online_seen:
            return LogoutResult.SUCCESS
    return LogoutResult.FAILED


def _device_session(page: _GatewayPage | None) -> tuple[str, str] | None:
    if page is None or not page.is_logout_page or page.has_login_title:
        return None
    if len(page.uids) != 1 or len(page.session_ipv4s) != 1:
        return None
    (uid,) = page.uids
    account, separator, suffix = uid.partition("@")
    if not re.fullmatch(r"[0-9]+", account) or separator + suffix not in ISP.values():
        return None
    (session_ip,) = page.session_ipv4s
    return uid, session_ip


def _request_device_action(action: str, account: str, session_ip: str, **params: str) -> str | None:
    try:
        with _direct_session() as session:
            response = session.get(
                _EPORTAL_URL,
                params={
                    "c": "Portal",
                    "a": action,
                    "callback": "dr1003",
                    "wlan_user_ip": session_ip,
                    "jsVersion": "3.3.3",
                    "v": random(),
                    "user_account": account,
                    **params,
                },
                timeout=_TIMEOUT,
                allow_redirects=False,
            )
    except RequestException:
        return None
    return response.text if 200 <= response.status_code < 300 else None


def _matching_device_mac(body: str, uid: str, account: str, session_ip: str) -> str | None:
    data = _parse_dr1003(body)
    if not isinstance(data, dict) or _code(data.get("result")) != "1":
        return None
    devices = data.get("list")
    if not isinstance(devices, list):
        return None

    matching = []
    for device in devices:
        if not isinstance(device, dict) or device.get("online_ip") != session_ip:
            continue
        if device.get("is_owner_ip") != "1" or device.get("user_account") not in (uid, account):
            continue
        mac = device.get("online_mac")
        online_session = _code(device.get("online_session"))
        if not isinstance(mac, str) or not _DEVICE_MAC.fullmatch(mac) or not (online_session or "").strip():
            continue
        matching.append(mac.upper())
    if len(matching) == 1:
        return matching[0]
    return None


def unbind_current_device() -> LogoutResult:
    """仅在用户确认解绑本机后调用。"""
    page = _read_gateway_page()
    if page is not None and page.is_login_page:
        return LogoutResult.OFFLINE
    initial = _device_session(page)
    if initial is None:
        return LogoutResult.FAILED

    uid, session_ip = initial
    account = uid.partition("@")[0]
    body = _request_device_action("find_mac", account, session_ip, login_method="1", find_mac="0")
    mac = _matching_device_mac(body, uid, account, session_ip) if body is not None else None
    if mac is None or _device_session(_read_gateway_page()) != initial:
        return LogoutResult.FAILED

    body = _request_device_action("unbind_mac", account, session_ip, wlan_user_mac=mac)
    if body is None or not _logout_acknowledged(body):
        return LogoutResult.FAILED
    for delay in _UNBIND_VERIFY_DELAYS:
        sleep(delay)
        page = _read_gateway_page()
        if page is not None and page.is_login_page:
            return LogoutResult.SUCCESS
    return LogoutResult.FAILED


def internet_available() -> bool:
    with _direct_session() as session:
        for url in _PROBE_URLS:
            try:
                response = session.get(url, timeout=_TIMEOUT, allow_redirects=False)
                if response.status_code == 204 and not response.content:
                    return True
            except RequestException:
                continue
    return False


class RetryPolicy:
    """由调用方串行传入探测结果和自动登录结果，时间使用单调时钟。"""

    def __init__(self):
        self.stopped = False
        self.failures = 0
        self._offline_since: float | None = None
        self._retry_at: float | None = None
        self._attempt_offline_since: float | None = None

    def observe(self, online: bool, now: float) -> bool:
        if online:
            self._offline_since = None
            self._retry_at = None
            return False
        if self.stopped:
            return False
        if self._offline_since is None:
            self._offline_since = now
            return False
        if self._attempt_offline_since is not None:
            return False
        if now - self._offline_since <= _OFFLINE_SECONDS:
            return False
        if self._retry_at is not None and now < self._retry_at:
            return False
        self._attempt_offline_since = self._offline_since
        return True

    def record(self, result: Result, now: float) -> None:
        if self.stopped:
            return
        same_outage = self._attempt_offline_since == self._offline_since
        self._attempt_offline_since = None
        if result is Result.AUTH_ERROR:
            self.failures += 1
            self.stopped = self.failures >= _MAX_AUTH_FAILURES
        else:
            self.failures = 0

        if same_outage:
            delay = _GATEWAY_RETRY_SECONDS if result is Result.GATEWAY_ERROR else _RETRY_SECONDS
            self._retry_at = now + delay
