"""tests.test_probe — probe.py 单元测试。

全部 mock：不访问真实网络/keychain，不运行任何外部命令。
验证：
  - 异常文本中的 token（如 ya29.*）绝不进入文本/JSON 输出（只输出异常类型名）；
  - _redact / _scrub_text 清洗自由文本里的 token 形态；
  - 字段别名表覆盖 hours_remaining / assignments_count；
  - fetch_status 返回 ok=False 时退出码非零，ok=True 时为 0。
"""

import contextlib
import io
import json
import os
import sys
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import probe  # noqa: E402
from accounts import Account  # noqa: E402
from status import AccountStatus, SessionInfo  # noqa: E402

FAKE_ACCESS = "ya29.FAKE_PROBE_ACCESS_TOKEN_abcdefghijklmnop"
FAKE_REFRESH = "1//FAKE_PROBE_REFRESH_TOKEN_abcdefghijklmnop"
FAKE_LONG = "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcd"  # 40 字符连续长串


def _make_account(acct_id="acct1", keyring_user="oauth_token"):
    return Account(
        id=acct_id,
        keyring_user=keyring_user,
        label=f"账号{acct_id}",
        config_path=f"/tmp/{acct_id}.json",
        wrapper=None,
    )


def _run_main(argv, *, accounts=None, fetch=None, discover_exc=None):
    """在 mock 下运行 probe.main，返回 (rc, stdout, stderr)。"""
    out = io.StringIO()
    err = io.StringIO()

    def fake_discover():
        if discover_exc is not None:
            raise discover_exc
        return list(accounts if accounts is not None else [_make_account()])

    def fake_fetch(acct):
        return fetch(acct)

    with patch.object(probe, "discover_accounts", side_effect=fake_discover), patch.object(
        probe, "_call_fetch_status", side_effect=fake_fetch
    ):
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = probe.main(argv)
    return rc, out.getvalue(), err.getvalue()


class ProbeRedactionTest(unittest.TestCase):
    def test_scrub_text_removes_token_shapes(self):
        raw = (
            f"GET https://runtime.example/x?token=abc123&x=1 failed: "
            f"access_token={FAKE_ACCESS} refresh_token={FAKE_REFRESH} "
            f"Authorization: Bearer {FAKE_LONG} "
            f"long opaque {FAKE_LONG}"
        )
        scrubbed = probe._scrub_text(raw)
        for secret in (FAKE_ACCESS, FAKE_REFRESH, FAKE_LONG, "abc123", "ya29.", "1//"):
            self.assertNotIn(secret, scrubbed, scrubbed)
        self.assertIn("token=***", scrubbed)
        self.assertIn("&x=1", scrubbed)

    def test_redact_strings_numbers_and_nested_dataclasses(self):
        status = AccountStatus(
            account_id="acct1",
            ok=True,
            email="user@example.com",
            error=f"refresh failed for {FAKE_ACCESS}",
            balance=1.5,
            sessions=[
                SessionInfo(
                    accelerator="T4",
                    endpoint="https://runtime.example/x?token=abc123&y=2",
                    variant="VARIANT_GPU",
                    machine_shape="SHAPE_STANDARD",
                    token_expires_in=100,
                )
            ],
        )
        red = probe._redact(status)
        self.assertIsInstance(red, dict)
        self.assertEqual(red["balance"], 1.5)
        dumped = json.dumps(red, ensure_ascii=False, default=str)
        for secret in (FAKE_ACCESS, "token=abc123"):
            self.assertNotIn(secret, dumped, dumped)
        self.assertNotIn("ya29.", dumped)
        self.assertEqual(red["email"], "user@example.com")
        # token 类字段名被剔除（但 *_token_expires_in 这类时间字段保留）
        self.assertEqual(red["sessions"][0]["token_expires_in"], 100)

    def test_redact_swallows_secret_keys_and_falls_back_to_scrub(self):
        red = probe._redact(
            {
                "access_token": "anything",
                "refresh_token": "x",
                "password": "p",
                "secret": "s",
                "authorization": "a",
                "token_expires_in": 42,
                "token_remaining_seconds": 7,
                "weird_obj": types.SimpleNamespace(detail=f"Bearer {FAKE_LONG}", n=1),
                "raw_text": "see ya29.LEAKME_987654321",
            }
        )
        self.assertEqual(red["access_token"], "<redacted>")
        self.assertEqual(red["refresh_token"], "<redacted>")
        self.assertEqual(red["password"], "<redacted>")
        self.assertEqual(red["secret"], "<redacted>")
        self.assertEqual(red["authorization"], "<redacted>")
        self.assertEqual(red["token_expires_in"], 42)
        self.assertEqual(red["token_remaining_seconds"], 7)
        dumped = json.dumps(red, ensure_ascii=False, default=str)
        self.assertNotIn("ya29.", dumped)
        self.assertNotIn(FAKE_LONG, dumped)
        self.assertEqual(red["weird_obj"]["n"], 1)

    def test_exception_with_token_never_appears_in_text_output(self):
        leaked = RuntimeError(
            f"HTTP 401 for https://oauth2.googleapis.com/token?access_token={FAKE_ACCESS} "
            f"Bearer {FAKE_LONG}"
        )

        def boom(_acct):
            raise leaked

        rc, out, err = _run_main([], fetch=boom)
        self.assertNotEqual(rc, 0)
        combined = out + err
        for secret in (FAKE_ACCESS, FAKE_LONG, "ya29.", "Bearer"):
            self.assertNotIn(secret, combined, combined)
        self.assertIn("RuntimeError", out)
        self.assertNotIn("HTTP 401", out)

    def test_exception_with_token_never_appears_in_json_output(self):
        leaked = RuntimeError(f"token leak {FAKE_ACCESS} and {FAKE_REFRESH}")

        def boom(_acct):
            raise leaked

        rc, out, err = _run_main(["--json"], fetch=boom)
        self.assertNotEqual(rc, 0)
        for secret in (FAKE_ACCESS, FAKE_REFRESH, "ya29.", "1//"):
            self.assertNotIn(secret, out + err, out + err)
        payload = json.loads(out)
        self.assertEqual(payload[0]["error"], "RuntimeError")

    def test_safe_error_text_strips_or_drops(self):
        self.assertEqual(probe._safe_error_text("ValueError"), "ValueError")
        self.assertEqual(
            probe._safe_error_text("ValueError", ValueError("short harmless message")),
            "ValueError: short harmless message",
        )
        # 含 token 形态的文本整段丢弃，只留类型名
        self.assertEqual(
            probe._safe_error_text("ValueError", ValueError(f"see {FAKE_ACCESS}")),
            "ValueError",
        )
        # 超长无害文本被截断（单词带空格，不触发 32+ 连续 token 形态清洗）
        long_msg = probe._safe_error_text("ValueError", ValueError("word " * 100))
        self.assertTrue(long_msg.startswith("ValueError: "))
        self.assertLessEqual(len(long_msg), len("ValueError: ") + 160)

    def test_discover_accounts_exception_prints_only_type_name(self):
        rc, out, err = _run_main([], discover_exc=RuntimeError(f"boom {FAKE_ACCESS}"))
        self.assertEqual(rc, 2)
        self.assertNotIn(FAKE_ACCESS, out + err)
        self.assertIn("RuntimeError", err)

    def test_status_import_error_prints_only_type_name(self):
        import importlib

        out = io.StringIO()
        err = io.StringIO()
        try:
            # 模拟 _STATUS_IMPORT_ERROR 已被设置（不重载模块，避免副作用）
            original = probe._STATUS_IMPORT_ERROR
            probe._STATUS_IMPORT_ERROR = ImportError(f"bad {FAKE_ACCESS}")
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = probe.main([])
            finally:
                probe._STATUS_IMPORT_ERROR = original
        finally:
            importlib.invalidate_caches()
        self.assertEqual(rc, 3)
        self.assertNotIn(FAKE_ACCESS, out.getvalue() + err.getvalue())
        self.assertIn("ImportError", err.getvalue())


class ProbeFieldAliasesTest(unittest.TestCase):
    def _sample_status(self):
        return AccountStatus(
            account_id="acct1",
            ok=True,
            email="user@example.com",
            token_expires_in=3600,
            balance=12.5,
            hourly_rate=2.5,
            hours_remaining=5.0,
            assignments_count=2,
            eligible_gpus=["T4"],
            eligible_tpus=[],
            sessions=[],
        )

    def test_alias_tables_include_status_field_names(self):
        self.assertIn("hours_remaining", probe._AVAILABLE_HOURS_NAMES)
        self.assertIn("assignments_count", probe._ACTIVE_SESSIONS_NAMES)
        self.assertIn("hourly_rate", probe._RATE_NAMES)
        self.assertIn("hours_remaining", probe._AVAILABLE_HOURS_NAMES)
        self.assertIn("assignments_count", probe._ACTIVE_SESSIONS_NAMES)

    def test_text_report_shows_hours_remaining_and_assignments_count(self):
        status = self._sample_status()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            probe.print_text_report(_make_account(), status, None)
        text = out.getvalue()
        self.assertIn("5.00 小时", text)
        self.assertIn("活跃会话  : 2", text)
        self.assertIn("12.5 CU", text)
        self.assertIn("2.5 CU/小时", text)
        self.assertIn("user@example.com", text)

    def test_find_aliases_locally(self):
        self.assertEqual(
            probe._find({"hours_remaining": 5.0}, probe._AVAILABLE_HOURS_NAMES), 5.0
        )
        self.assertEqual(
            probe._find({"assignments_count": 2}, probe._ACTIVE_SESSIONS_NAMES), 2
        )


class ProbeExitCodeTest(unittest.TestCase):
    def test_ok_true_returns_zero(self):
        status = AccountStatus(
            account_id="acct1", ok=True, email="user@example.com", balance=1.0
        )
        rc, out, err = _run_main(["--json"], fetch=lambda _a: status)
        self.assertEqual(rc, 0, out + err)
        payload = json.loads(out)
        self.assertEqual(payload[0]["email"], "user@example.com")

    def test_ok_false_returns_nonzero(self):
        status = AccountStatus(account_id="acct1", ok=False, error="HTTP 503")
        rc, out, err = _run_main(["--json"], fetch=lambda _a: status)
        self.assertNotEqual(rc, 0, out + err)
        self.assertEqual(json.loads(out)[0]["ok"], False)

        rc2, out2, err2 = _run_main([], fetch=lambda _a: status)
        self.assertNotEqual(rc2, 0, out2 + err2)

    def test_none_status_returns_nonzero(self):
        rc, out, err = _run_main([], fetch=lambda _a: None)
        self.assertNotEqual(rc, 0, out + err)

    def test_dict_status_ok_flags(self):
        rc_ok, _, _ = _run_main(["--json"], fetch=lambda _a: {"ok": True, "email": "a@b.c"})
        self.assertEqual(rc_ok, 0)
        rc_bad, _, _ = _run_main(["--json"], fetch=lambda _a: {"ok": False})
        self.assertNotEqual(rc_bad, 0)
        rc_missing, _, _ = _run_main(["--json"], fetch=lambda _a: {"email": "a@b.c"})
        self.assertNotEqual(rc_missing, 0)

    def test_one_failing_account_does_not_abort_others(self):
        accounts = [_make_account("acct1"), _make_account("acct2", "oauth_token_acct2")]

        def fetch(acct):
            if acct.id == "acct1":
                raise RuntimeError(f"bad {FAKE_ACCESS}")
            return AccountStatus(account_id=acct.id, ok=True, email="ok@example.com")

        rc, out, err = _run_main(
            ["--json"], accounts=accounts, fetch=fetch
        )
        self.assertNotEqual(rc, 0)
        self.assertNotIn(FAKE_ACCESS, out + err)
        payload = json.loads(out)
        self.assertEqual(len(payload), 2)
        self.assertEqual(payload[0]["error"], "RuntimeError")
        self.assertEqual(payload[1]["email"], "ok@example.com")

    def test_no_accounts_returns_nonzero(self):
        rc, out, err = _run_main(["--json"], accounts=[])
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out), [])

    def test_unknown_account_selector_returns_error(self):
        rc, out, err = _run_main(["acct9"], accounts=[_make_account("acct1")])
        self.assertEqual(rc, 2)
        self.assertIn("acct9", err)


class ProbeFormattingTest(unittest.TestCase):
    def test_formatting_helpers_survive_huge_numbers(self):
        self.assertEqual(probe._fmt_duration(10 ** 400), str(10 ** 400))
        self.assertEqual(probe._fmt_hours(10 ** 400), str(10 ** 400))
        self.assertEqual(probe._fmt_num(10 ** 400), str(10 ** 400))
        self.assertEqual(probe._fmt_duration(None), "-")
        self.assertEqual(probe._fmt_hours(None), "-")
        self.assertEqual(probe._fmt_num(None), "-")
        self.assertEqual(probe._fmt_duration(3661), "1 小时 1 分 1 秒")
        self.assertEqual(probe._fmt_duration(61), "1 分 1 秒")
        self.assertEqual(probe._fmt_duration(9), "9 秒")

    def test_text_report_handles_huge_numbers_without_crash(self):
        status = AccountStatus(
            account_id="acct1",
            ok=True,
            token_expires_in=10 ** 400,
            balance=10 ** 400,
            hourly_rate=10 ** 400,
            hours_remaining=10 ** 400,
            assignments_count=10 ** 400,
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            probe.print_text_report(_make_account(), status, None)
        self.assertIn("账号 acct1", out.getvalue())

    def test_text_report_scrubs_error_text(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            probe.print_text_report(
                _make_account(), None, f"ValueError: bad {FAKE_ACCESS}"
            )
        self.assertNotIn(FAKE_ACCESS, out.getvalue())
        self.assertNotIn("ya29.", out.getvalue())
        self.assertIn("查询失败", out.getvalue())


if __name__ == "__main__":
    unittest.main()
