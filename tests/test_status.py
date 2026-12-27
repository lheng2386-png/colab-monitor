"""tests.test_status — status.py 单元测试。

全部 mock：keyring.get_password、Credentials.refresh、tokeninfo HTTP（requests.get）、
AuthorizedSession.get（ccu-info / assignments）。不访问真实 keychain/网络。
"""

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import status  # noqa: E402
from status import AccountStatus, SessionInfo, fetch_status  # noqa: E402

FAKE_ACCESS_TOKEN = "ya29.FAKE_ACCESS_TOKEN_abcdefghijklmnop"
FAKE_REFRESH_TOKEN = "1//FAKE_REFRESH_TOKEN_abcdefghijklmnop"
FAKE_PROXY_TOKEN = "ya29.FAKE_RUNTIME_PROXY_TOKEN_0123456789"


def _make_account():
    return MagicMock(
        id="acct1",
        keyring_user="oauth_token",
        label="账号1",
        config_path="/tmp/x.json",
        wrapper=None,
    )


def _auth_user_info(token=FAKE_ACCESS_TOKEN, expiry="2099-01-01T00:00:00Z"):
    info = {
        "token": token,
        "refresh_token": FAKE_REFRESH_TOKEN,
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "fake-client-id.apps.googleusercontent.com",
        "client_secret": "fake-client-secret",
        "scopes": ["https://www.googleapis.com/auth/cloud-platform"],
    }
    if expiry is not None:
        info["expiry"] = expiry
    return json.dumps(info)


def _resp(status_code=200, text="", json_data=None):
    r = MagicMock()
    r.status_code = status_code
    r.text = text
    if json_data is not None:
        r.json.return_value = json_data
    else:
        r.json.side_effect = ValueError("no json")
    return r


CCU_PAYLOAD = {
    "currentBalance": 12.5,
    "consumptionRateHourly": 2.5,
    "assignmentsCount": 1,
    "eligibleGpus": ["T4", "L4"],
    "ineligibleGpus": ["A100"],
    "eligibleTpus": ["V5E1"],
    "ineligibleTpus": ["V6E1"],
}

ASSIGNMENTS_PAYLOAD = {
    "assignments": [
        {
            "accelerator": "T4",
            "endpoint": "ep-abc123",
            "variant": 1,
            "machineShape": 0,
            "runtimeProxyInfo": {
                "token": FAKE_PROXY_TOKEN,
                "tokenExpiresInSeconds": 3600,
                "url": "https://runtime.example/token?x=1",
            },
        }
    ]
}


class _StatusMockMixin:
    """统一安装 keyring / tokeninfo / AuthorizedSession.get 的 mock。"""

    def _install(
        self,
        *,
        keyring_value=None,
        keyring_side_effect=None,
        tokeninfo_resp=None,
        ccu_text=None,
        assignments_text=None,
        session_get_side_effect=None,
        refresh_side_effect=None,
    ):
        """返回 (patchers, calls dict)；调用方负责 start/stop 或使用 ExitStack。"""
        calls = {
            "keyring": [],
            "tokeninfo": [],
            "session_get": [],
            "refresh": [],
        }

        def fake_get_password(service, user):
            calls["keyring"].append((service, user))
            if keyring_side_effect is not None:
                return keyring_side_effect(service, user)
            return keyring_value

        def fake_tokeninfo_get(url, **kwargs):
            calls["tokeninfo"].append((url, kwargs))
            if isinstance(tokeninfo_resp, list):
                return tokeninfo_resp.pop(0)
            if isinstance(tokeninfo_resp, Exception):
                raise tokeninfo_resp
            return tokeninfo_resp

        def fake_session_get(self_, url, **kwargs):
            calls["session_get"].append((url, kwargs))
            if session_get_side_effect is not None:
                return session_get_side_effect(self_, url, kwargs)
            if "ccu-info" in url:
                if isinstance(ccu_text, Exception):
                    raise ccu_text
                return _resp(200, ccu_text if ccu_text is not None else "{}")
            if "assignments" in url:
                if isinstance(assignments_text, Exception):
                    raise assignments_text
                return _resp(
                    200,
                    assignments_text if assignments_text is not None else "{}",
                )
            return _resp(404, "")

        def fake_refresh(creds_self, request=None):
            calls["refresh"].append(creds_self)
            if refresh_side_effect is not None:
                return refresh_side_effect(creds_self, request)
            creds_self.token = "ya29.REFRESHED_TOKEN_zzzzzzzzzz"

        self._calls = calls
        self._patchers = [
            patch("keyring.get_password", side_effect=fake_get_password),
            patch("status.requests.get", side_effect=fake_tokeninfo_get),
            patch.object(status.AuthorizedSession, "get", new=fake_session_get),
            patch(
                "google.oauth2.credentials.Credentials.refresh",
                autospec=True,
                side_effect=fake_refresh,
            ),
        ]
        for p in self._patchers:
            p.start()
        self.addCleanup(self._stop_patchers)

    def _stop_patchers(self):
        for p in reversed(getattr(self, "_patchers", [])):
            try:
                p.stop()
            except Exception:
                pass
        self._patchers = []


class NormalPathTest(unittest.TestCase, _StatusMockMixin):
    def test_full_normal_path(self):
        xssi = ")]}'\n"
        self._install(
            keyring_value=_auth_user_info(),
            tokeninfo_resp=_resp(
                200,
                json_data={
                    "email": "alice@example.com",
                    "expires_in": "3599",
                    "scope": "https://www.googleapis.com/auth/cloud-platform",
                },
            ),
            ccu_text=xssi + json.dumps(CCU_PAYLOAD),
            assignments_text=xssi + json.dumps(ASSIGNMENTS_PAYLOAD),
        )
        st = fetch_status(_make_account())

        self.assertIsInstance(st, AccountStatus)
        self.assertTrue(st.ok, f"ok=False error={st.error!r}")
        self.assertEqual(st.account_id, "acct1")
        self.assertEqual(st.email, "alice@example.com")
        self.assertEqual(st.balance, 12.5)
        self.assertEqual(st.hourly_rate, 2.5)
        self.assertEqual(st.hours_remaining, 5.0)
        self.assertEqual(st.assignments_count, 1)
        self.assertEqual(st.eligible_gpus, ["T4", "L4"])
        self.assertEqual(st.ineligible_gpus, ["A100"])
        self.assertEqual(st.eligible_tpus, ["V5E1"])
        self.assertEqual(st.ineligible_tpus, ["V6E1"])
        self.assertEqual(st.token_expires_in, 3599.0)
        self.assertEqual(st.error, "")
        self.assertEqual(len(st.sessions), 1)
        sess = st.sessions[0]
        self.assertIsInstance(sess, SessionInfo)
        self.assertEqual(sess.accelerator, "T4")
        self.assertEqual(sess.endpoint, "ep-abc123")
        self.assertEqual(sess.variant, "VARIANT_GPU")
        self.assertEqual(sess.machine_shape, "SHAPE_STANDARD")
        self.assertEqual(sess.token_expires_in, 3600)
        self.assertGreater(st.fetched_at, 0)
        # keyring 服务名与账号对应
        self.assertEqual(
            self._calls["keyring"], [(status.KEYRING_SERVICE, "oauth_token")]
        )

    def test_xssi_prefix_stripped(self):
        if not hasattr(status, "_strip_xssi"):
            self.skipTest("_strip_xssi not present")
        payload = '{"currentBalance": 1.0}'
        self.assertEqual(status._strip_xssi(")]}'\n" + payload), payload)
        self.assertEqual(status._strip_xssi(payload), payload)
        self.assertEqual(status._strip_xssi(""), "")

    def test_xssi_stripped_end_to_end(self):
        self._install(
            keyring_value=_auth_user_info(),
            tokeninfo_resp=_resp(200, json_data={"email": "b@example.com"}),
            ccu_text=")]}'\n" + json.dumps(
                {"currentBalance": 8.0, "consumptionRateHourly": 4.0, "assignmentsCount": 0}
            ),
            assignments_text=")]}'\n" + json.dumps({"assignments": []}),
        )
        st = fetch_status(_make_account())
        self.assertTrue(st.ok, st.error)
        self.assertEqual(st.balance, 8.0)
        self.assertEqual(st.hourly_rate, 4.0)
        self.assertEqual(st.hours_remaining, 2.0)
        self.assertEqual(st.sessions, [])

    def test_token_never_leaks_in_status(self):
        self._install(
            keyring_value=_auth_user_info(),
            tokeninfo_resp=_resp(200, json_data={"email": "c@example.com"}),
            ccu_text=")]}'\n" + json.dumps(CCU_PAYLOAD),
            assignments_text=")]}'\n" + json.dumps(ASSIGNMENTS_PAYLOAD),
        )
        st = fetch_status(_make_account())
        blob = repr(st) + repr(st.__dict__)
        for sess in st.sessions:
            blob += repr(sess) + repr(sess.__dict__)
        self.assertNotIn("ya29.", blob)
        self.assertNotIn("1//", blob)
        self.assertNotIn(FAKE_ACCESS_TOKEN, blob)
        self.assertNotIn(FAKE_REFRESH_TOKEN, blob)
        self.assertNotIn(FAKE_PROXY_TOKEN, blob)

    def test_zero_rate_gives_no_hours_remaining(self):
        self._install(
            keyring_value=_auth_user_info(),
            tokeninfo_resp=_resp(200, json_data={"email": "d@example.com"}),
            ccu_text=")]}'\n" + json.dumps(
                {"currentBalance": 5.0, "consumptionRateHourly": 0.0, "assignmentsCount": 0}
            ),
            assignments_text=")]}'\n" + json.dumps({"assignments": []}),
        )
        st = fetch_status(_make_account())
        self.assertTrue(st.ok, st.error)
        self.assertEqual(st.balance, 5.0)
        self.assertIsNone(st.hours_remaining)

    def test_refresh_when_token_missing(self):
        self._install(
            keyring_value=_auth_user_info(token=None, expiry=None),
            tokeninfo_resp=_resp(200, json_data={"email": "e@example.com"}),
            ccu_text=")]}'\n" + json.dumps(CCU_PAYLOAD),
            assignments_text=")]}'\n" + json.dumps({"assignments": []}),
        )
        st = fetch_status(_make_account())
        self.assertTrue(st.ok, st.error)
        self.assertEqual(st.email, "e@example.com")
        self.assertEqual(len(self._calls["refresh"]), 1)
        # tokeninfo 用的是刷新后的 token
        _url, kwargs = self._calls["tokeninfo"][0]
        self.assertEqual(
            kwargs["params"]["access_token"], "ya29.REFRESHED_TOKEN_zzzzzzzzzz"
        )


class ErrorPathTest(unittest.TestCase, _StatusMockMixin):
    def test_missing_keychain_entry(self):
        self._install(keyring_value=None)
        st = fetch_status(_make_account())
        self.assertFalse(st.ok)
        self.assertTrue(st.error)
        self.assertEqual(st.account_id, "acct1")
        self.assertEqual(st.email, "")
        self.assertEqual(st.sessions, [])

    def test_keyring_raises(self):
        def boom(service, user):
            raise RuntimeError(f"keychain locked {FAKE_ACCESS_TOKEN}")

        self._install(keyring_side_effect=boom)
        st = fetch_status(_make_account())
        self.assertFalse(st.ok)
        self.assertTrue(st.error)
        self.assertNotIn("ya29.", st.error)
        self.assertNotIn(FAKE_ACCESS_TOKEN, st.error)

    def test_invalid_credentials_json(self):
        self._install(keyring_value="{not json")
        st = fetch_status(_make_account())
        self.assertFalse(st.ok)
        self.assertTrue(st.error)

    def test_refresh_failure_no_token_in_error(self):
        def fail_refresh(creds_self, request=None):
            raise RuntimeError(f"refresh failed for {FAKE_ACCESS_TOKEN} / {FAKE_REFRESH_TOKEN}")

        self._install(
            keyring_value=_auth_user_info(token=None, expiry=None),
            refresh_side_effect=fail_refresh,
        )
        st = fetch_status(_make_account())
        self.assertFalse(st.ok)
        self.assertTrue(st.error)
        self.assertNotIn("ya29.", st.error)
        self.assertNotIn("1//", st.error)
        self.assertNotIn(FAKE_ACCESS_TOKEN, st.error)
        self.assertNotIn(FAKE_REFRESH_TOKEN, st.error)

    def test_tokeninfo_exception_no_token_in_error(self):
        exc = RuntimeError(f"connection failed: https://oauth2.googleapis.com/tokeninfo?access_token={FAKE_ACCESS_TOKEN}")
        self._install(
            keyring_value=_auth_user_info(),
            tokeninfo_resp=exc,
        )
        st = fetch_status(_make_account())
        self.assertFalse(st.ok)
        self.assertTrue(st.error)
        self.assertNotIn("ya29.", st.error)
        self.assertNotIn(FAKE_ACCESS_TOKEN, st.error)

    def test_tokeninfo_http_400_refreshes_once_then_succeeds(self):
        self._install(
            keyring_value=_auth_user_info(),
            tokeninfo_resp=[
                _resp(400, json_data={"error": "invalid_token"}),
                _resp(200, json_data={"email": "f@example.com", "expires_in": "100"}),
            ],
            ccu_text=")]}'\n" + json.dumps(CCU_PAYLOAD),
            assignments_text=")]}'\n" + json.dumps({"assignments": []}),
        )
        st = fetch_status(_make_account())
        self.assertTrue(st.ok, st.error)
        self.assertEqual(st.email, "f@example.com")
        self.assertEqual(len(self._calls["refresh"]), 1)
        self.assertEqual(len(self._calls["tokeninfo"]), 2)

    def test_tokeninfo_http_500_fails(self):
        self._install(
            keyring_value=_auth_user_info(),
            tokeninfo_resp=_resp(500, ""),
        )
        st = fetch_status(_make_account())
        self.assertFalse(st.ok)
        self.assertIn("500", st.error)

    def test_tunnel_failure_still_ok_with_notes(self):
        self._install(
            keyring_value=_auth_user_info(),
            tokeninfo_resp=_resp(200, json_data={"email": "g@example.com"}),
            session_get_side_effect=lambda _s, url, _kw: _resp(503, ""),
        )
        st = fetch_status(_make_account())
        # tokeninfo 成功则整体 ok=True，但 error 记录 tunnel 接口失败原因
        self.assertTrue(st.ok)
        self.assertEqual(st.email, "g@example.com")
        self.assertIn("503", st.error)
        self.assertEqual(st.sessions, [])
        self.assertIsNone(st.balance)

    def test_tunnel_exception_no_token_leak(self):
        self._install(
            keyring_value=_auth_user_info(),
            tokeninfo_resp=_resp(200, json_data={"email": "h@example.com"}),
            session_get_side_effect=lambda _s, url, _kw: (_ for _ in ()).throw(
                RuntimeError(f"boom {FAKE_ACCESS_TOKEN}")
            ),
        )
        st = fetch_status(_make_account())
        self.assertTrue(st.ok)
        self.assertNotIn("ya29.", st.error)
        self.assertNotIn(FAKE_ACCESS_TOKEN, st.error)

    def test_fetch_status_never_raises(self):
        # account 为怪对象也不能抛异常
        with patch("keyring.get_password", side_effect=RuntimeError("x")):
            st = fetch_status(object())
        self.assertIsInstance(st, AccountStatus)
        self.assertFalse(st.ok)


class NeedsLoginPathTest(unittest.TestCase, _StatusMockMixin):
    """needs_login 语义：认证/凭据失败 -> True；瞬时网络/配额错误 -> False。"""

    def test_normal_ok_needs_login_false(self):
        self._install(
            keyring_value=_auth_user_info(),
            tokeninfo_resp=_resp(200, json_data={"email": "ok@example.com"}),
            ccu_text=")]}'\n" + json.dumps(CCU_PAYLOAD),
            assignments_text=")]}'\n" + json.dumps({"assignments": []}),
        )
        st = fetch_status(_make_account())
        self.assertTrue(st.ok, st.error)
        self.assertFalse(st.needs_login)

    def test_tokeninfo_401_needs_login_true(self):
        self._install(
            keyring_value=_auth_user_info(),
            tokeninfo_resp=[_resp(401, ""), _resp(401, "")],
        )
        st = fetch_status(_make_account())
        self.assertFalse(st.ok)
        self.assertIn("401", st.error)
        self.assertTrue(st.needs_login)

    def test_tokeninfo_403_needs_login_true(self):
        self._install(
            keyring_value=_auth_user_info(),
            tokeninfo_resp=_resp(403, ""),
        )
        st = fetch_status(_make_account())
        self.assertFalse(st.ok)
        self.assertIn("403", st.error)
        self.assertTrue(st.needs_login)

    def test_tokeninfo_400_after_refresh_needs_login_true(self):
        self._install(
            keyring_value=_auth_user_info(),
            tokeninfo_resp=[_resp(400, ""), _resp(400, "")],
        )
        st = fetch_status(_make_account())
        self.assertFalse(st.ok)
        self.assertIn("400", st.error)
        self.assertTrue(st.needs_login)

    def test_keyring_missing_entry_needs_login_true(self):
        self._install(keyring_value=None)
        st = fetch_status(_make_account())
        self.assertFalse(st.ok)
        self.assertEqual(st.error, "凭据缺失")
        self.assertTrue(st.needs_login)

    def test_empty_keyring_user_needs_login_true(self):
        self._install(keyring_value=_auth_user_info())
        acct = _make_account()
        acct.keyring_user = ""
        st = fetch_status(acct)
        self.assertFalse(st.ok)
        self.assertEqual(st.error, "凭据缺失")
        self.assertTrue(st.needs_login)

    def test_keyring_raises_needs_login_true(self):
        def boom(service, user):
            raise RuntimeError(f"keychain locked {FAKE_ACCESS_TOKEN}")

        self._install(keyring_side_effect=boom)
        st = fetch_status(_make_account())
        self.assertFalse(st.ok)
        self.assertTrue(st.needs_login)
        self.assertNotIn(FAKE_ACCESS_TOKEN, st.error)

    def test_invalid_credentials_json_needs_login_true(self):
        self._install(keyring_value="{not json")
        st = fetch_status(_make_account())
        self.assertFalse(st.ok)
        self.assertEqual(st.error, "凭据格式错误(JSONDecodeError)")
        self.assertTrue(st.needs_login)

    def test_invalid_credential_fields_needs_login_true(self):
        # 缺少 refresh_token / 必填字段时 from_authorized_user_info 抛 ValueError
        self._install(keyring_value=json.dumps({"token": FAKE_ACCESS_TOKEN}))
        st = fetch_status(_make_account())
        self.assertFalse(st.ok)
        self.assertTrue(st.error.startswith("凭据无效"))
        self.assertTrue(st.needs_login)
        self.assertNotIn(FAKE_ACCESS_TOKEN, st.error)

    def test_refresh_error_needs_login_true(self):
        class RefreshError(Exception):
            pass

        def fail_refresh(creds_self, request=None):
            raise RefreshError(f"invalid_grant {FAKE_REFRESH_TOKEN}")

        self._install(
            keyring_value=_auth_user_info(token=None, expiry=None),
            refresh_side_effect=fail_refresh,
        )
        st = fetch_status(_make_account())
        self.assertFalse(st.ok)
        self.assertIn("RefreshError", st.error)
        self.assertTrue(st.needs_login)
        self.assertNotIn(FAKE_REFRESH_TOKEN, st.error)

    def test_refresh_generic_error_needs_login_false(self):
        def fail_refresh(creds_self, request=None):
            raise RuntimeError("temporary failure")

        self._install(
            keyring_value=_auth_user_info(token=None, expiry=None),
            refresh_side_effect=fail_refresh,
        )
        st = fetch_status(_make_account())
        self.assertFalse(st.ok)
        self.assertFalse(st.needs_login)

    def test_tokeninfo_429_needs_login_false(self):
        self._install(
            keyring_value=_auth_user_info(),
            tokeninfo_resp=_resp(429, ""),
        )
        st = fetch_status(_make_account())
        self.assertFalse(st.ok)
        self.assertIn("429", st.error)
        self.assertFalse(st.needs_login)

    def test_tokeninfo_500_needs_login_false(self):
        self._install(
            keyring_value=_auth_user_info(),
            tokeninfo_resp=_resp(500, ""),
        )
        st = fetch_status(_make_account())
        self.assertFalse(st.ok)
        self.assertIn("500", st.error)
        self.assertFalse(st.needs_login)

    def test_tokeninfo_timeout_needs_login_false(self):
        self._install(
            keyring_value=_auth_user_info(),
            tokeninfo_resp=TimeoutError("timed out"),
        )
        st = fetch_status(_make_account())
        self.assertFalse(st.ok)
        self.assertIn("TimeoutError", st.error)
        self.assertFalse(st.needs_login)

    def test_tunnel_401_sets_needs_login(self):
        # tokeninfo 成功但 tunnel 接口 401/403：token 权限/凭据有问题，需重新登录
        self._install(
            keyring_value=_auth_user_info(),
            tokeninfo_resp=_resp(200, json_data={"email": "t@example.com"}),
            session_get_side_effect=lambda _s, url, _kw: _resp(401, ""),
        )
        st = fetch_status(_make_account())
        self.assertTrue(st.ok)
        self.assertIn("401", st.error)
        self.assertTrue(st.needs_login)

    def test_tunnel_403_sets_needs_login(self):
        self._install(
            keyring_value=_auth_user_info(),
            tokeninfo_resp=_resp(200, json_data={"email": "t@example.com"}),
            session_get_side_effect=lambda _s, url, _kw: _resp(403, ""),
        )
        st = fetch_status(_make_account())
        self.assertTrue(st.ok)
        self.assertIn("403", st.error)
        self.assertTrue(st.needs_login)

    def test_tunnel_429_500_needs_login_false(self):
        self._install(
            keyring_value=_auth_user_info(),
            tokeninfo_resp=_resp(200, json_data={"email": "t@example.com"}),
            session_get_side_effect=lambda _s, url, _kw: _resp(429, ""),
        )
        st = fetch_status(_make_account())
        self.assertTrue(st.ok)
        self.assertIn("429", st.error)
        self.assertFalse(st.needs_login)


class IsAuthErrorTest(unittest.TestCase):
    CASES_TRUE = [
        "认证失败",
        "登录校验失败(HTTP 401)",
        "登录校验失败(HTTP 403)",
        "配额查询失败(HTTP 401)",
        "配额查询失败(HTTP 403)",
        "登录校验失败(HTTP 400)",
        "登录校验失败(RefreshError)",
        "token 刷新失败(RefreshError)",
        "token 刷新失败(invalid_grant)",
        "token 刷新失败",
        "登录校验失败",
        "凭据缺失",
        "凭据读取失败(RuntimeError)",
        "凭据格式错误(JSONDecodeError)",
        "凭据无效(ValueError)",
        "配额查询失败(HTTP 401); 会话查询失败(HTTP 401)",
    ]
    CASES_FALSE = [
        "",
        "查询失败",
        "登录校验失败(HTTP 429)",
        "登录校验失败(HTTP 500)",
        "登录校验失败(HTTP 503)",
        "登录校验失败(Timeout)",
        "登录校验失败(ConnectionError)",
        "token 刷新失败(TimeoutError)",
        "token 刷新失败(TransportError)",
        "配额查询失败(HTTP 429)",
        "配额查询失败(HTTP 500)",
        "配额查询失败(ConnectionError)",
        "配额查询失败(HTTP 4010)",
        "token 刷新失败(RuntimeError); 配额查询失败(HTTP 500)",
    ]

    def test_true_cases(self):
        for text in self.CASES_TRUE:
            with self.subTest(text=text):
                self.assertTrue(status.is_auth_error(text), text)

    def test_false_cases(self):
        for text in self.CASES_FALSE:
            with self.subTest(text=text):
                self.assertFalse(status.is_auth_error(text), text)

    def test_non_str_returns_false(self):
        self.assertFalse(status.is_auth_error(None))
        self.assertFalse(status.is_auth_error(123))


class NumericHelpersTest(unittest.TestCase, _StatusMockMixin):
    def test_to_float_catches_overflow(self):
        self.assertIsNone(status._to_float(10 ** 400))
        self.assertIsNone(status._to_float("1e10000"))
        self.assertIsNone(status._to_float(float("inf")))
        self.assertIsNone(status._to_float(float("nan")))
        self.assertEqual(status._to_float("1.5"), 1.5)
        self.assertEqual(status._to_float(True), None)  # bool 不是数值

    def test_to_int_catches_overflow(self):
        self.assertIsNone(status._to_int(10 ** 400))
        self.assertIsNone(status._to_int("1e10000"))
        self.assertEqual(status._to_int("7"), 7)
        self.assertEqual(status._to_int(3.9), 3)

    def test_norm_variant_and_shape_catch_overflow(self):
        self.assertEqual(status._norm_variant(10 ** 400), "VARIANT_UNSPECIFIED")
        self.assertEqual(status._norm_shape(10 ** 400), "SHAPE_UNSPECIFIED")
        self.assertEqual(status._norm_variant(float("inf")), "VARIANT_UNSPECIFIED")
        self.assertEqual(status._norm_shape(float("nan")), "SHAPE_UNSPECIFIED")

    def test_huge_numeric_fields_do_not_break_fetch(self):
        self._install(
            keyring_value=_auth_user_info(),
            tokeninfo_resp=_resp(
                200, json_data={"email": "huge@example.com", "expires_in": 10 ** 400}
            ),
            ccu_text=")]}'\n"
            + json.dumps(
                {
                    "currentBalance": 10 ** 400,
                    "consumptionRateHourly": 10 ** 400,
                    "assignmentsCount": 10 ** 400,
                    "eligibleGpus": ["T4"],
                }
            ),
            assignments_text=")]}'\n"
            + json.dumps(
                {
                    "assignments": [
                        {
                            "accelerator": "T4",
                            "endpoint": "ep-huge",
                            "variant": 10 ** 400,
                            "machineShape": 10 ** 400,
                            "runtimeProxyInfo": {"tokenExpiresInSeconds": 10 ** 400},
                        }
                    ]
                }
            ),
        )
        st = fetch_status(_make_account())
        self.assertTrue(st.ok, st.error)
        self.assertEqual(st.email, "huge@example.com")
        self.assertIsNone(st.balance)
        self.assertIsNone(st.hourly_rate)
        self.assertIsNone(st.hours_remaining)
        self.assertIsNone(st.assignments_count)
        self.assertEqual(len(st.sessions), 1)
        self.assertEqual(st.sessions[0].variant, "VARIANT_UNSPECIFIED")
        self.assertEqual(st.sessions[0].machine_shape, "SHAPE_UNSPECIFIED")
        self.assertIsNone(st.sessions[0].token_expires_in)


class DataclassTest(unittest.TestCase):
    def test_session_info_fields(self):
        s = SessionInfo("T4", "ep1", "VARIANT_GPU", "SHAPE_STANDARD")
        self.assertEqual(s.accelerator, "T4")
        self.assertEqual(s.endpoint, "ep1")
        self.assertEqual(s.variant, "VARIANT_GPU")
        self.assertEqual(s.machine_shape, "SHAPE_STANDARD")
        self.assertIsNone(s.token_expires_in)
        s2 = SessionInfo("T4", "ep1", "VARIANT_GPU", "SHAPE_STANDARD", 120)
        self.assertEqual(s2.token_expires_in, 120)

    def test_account_status_defaults(self):
        st = AccountStatus(account_id="acct1", ok=False)
        self.assertEqual(st.account_id, "acct1")
        self.assertFalse(st.ok)
        self.assertEqual(st.error, "")
        self.assertEqual(st.email, "")
        self.assertIsNone(st.balance)
        self.assertIsNone(st.hourly_rate)
        self.assertIsNone(st.hours_remaining)
        self.assertIsNone(st.assignments_count)
        self.assertEqual(st.eligible_gpus, [])
        self.assertEqual(st.sessions, [])
        self.assertFalse(st.needs_login)
        # 两个实例的 list 默认值互不共享
        st2 = AccountStatus(account_id="acct2", ok=True)
        st.eligible_gpus.append("T4")
        self.assertEqual(st2.eligible_gpus, [])


if __name__ == "__main__":
    unittest.main()
