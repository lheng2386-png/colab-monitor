"""tests.test_gui_utils — gui.py 顶部纯工具函数单元测试。

覆盖 ``redact_text`` / ``_short`` / ``_fmt_money`` / ``_fmt_hours`` /
``_fmt_duration`` / ``_clean_enum`` / ``_kind_short`` 以及脱敏正则常量。

约定：
    * 只导入 gui 模块并调用纯函数，不创建 Tk 窗口、不启动 mainloop；
    * 全部使用伪造字符串（``FAKE_*``），不读取/打印真实密钥；
    * 导入 gui.py 不应有窗口 / 网络 / keyring / 线程等副作用（用子进程验证）。
"""

import os
import re
import subprocess
import sys
import textwrap
import tkinter
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import gui  # noqa: E402

# 40+ 字符的伪造 token 值（足以触发通用长 token 脱敏规则）
FAKE_LONG_VALUE = "a1B2c3D4e5" * 4  # 40 chars
FAKE_ACCESS_TOKEN = "ya29.FAKE_ACCESS_TOKEN_abcdef0123456789"
FAKE_REFRESH_TOKEN = "1//FAKE_REFRESH_TOKEN_abcdef0123456789"
FAKE_BEARER = "FAKE-Bearer-Token_0123456789-abcdefghijklmnopqrstuvwxyz"
FAKE_HAZY_ACCESS = "ya29.FAKE-TOKEN_with.dot~tilde%pct/slash=eq+plus"
FAKE_MIXED_LONG = "FAKE.token=value+with-dash_underscore_1234567890"  # 48 chars
DASH = "—"


class ImportSideEffectsTest(unittest.TestCase):
    """导入 gui.py 本身不得创建窗口、启动线程、访问网络或 keyring。"""

    def test_import_has_no_side_effects(self):
        project_root = os.path.dirname(os.path.abspath(gui.__file__))
        code = textwrap.dedent(
            f"""
            import socket, sys, threading, tkinter, keyring

            sys.path.insert(0, {project_root!r})

            def deny(*args, **kwargs):
                raise AssertionError("forbidden side effect during import gui")

            tkinter.Tk = deny
            tkinter.Toplevel = deny
            tkinter.mainloop = deny
            socket.socket.connect = deny
            socket.create_connection = deny
            socket.getaddrinfo = deny
            keyring.get_password = deny
            keyring.set_password = deny

            threads_before = set(threading.enumerate())
            import gui
            threads_after = set(threading.enumerate())

            assert tkinter._default_root is None, "Tk root created at import time"
            assert threads_after == threads_before, (
                "threads started at import time: %r" % (threads_after - threads_before)
            )
            assert callable(gui.main), "gui.main missing"
            assert callable(gui.redact_text), "gui.redact_text missing"
            print("IMPORT_CLEAN")
            """
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-c", code],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg=f"subprocess import failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("IMPORT_CLEAN", proc.stdout)
        self.assertNotIn("Traceback", proc.stderr)

    def test_import_does_not_run_mainloop_in_this_process(self):
        # 若 import 时调用了 main()，进程会卡住或创建 _default_root；当前测试里应为 None。
        self.assertIsNone(getattr(tkinter, "_default_root", None))

    def test_pure_helpers_are_callable(self):
        for name in (
            "redact_text",
            "_short",
            "_fmt_money",
            "_fmt_hours",
            "_fmt_duration",
            "_clean_enum",
            "_kind_short",
        ):
            with self.subTest(name=name):
                self.assertTrue(callable(getattr(gui, name)), name)


class RegexConstantsTest(unittest.TestCase):
    def test_patterns_are_compiled_regexes(self):
        for name in ("_YA29_RE", "_REFRESH_TOKEN_RE", "_LONG_TOKEN_RE"):
            with self.subTest(name=name):
                pattern = getattr(gui, name)
                self.assertIsInstance(pattern, re.Pattern)

    def test_ya29_regex(self):
        m = gui._YA29_RE.search(FAKE_ACCESS_TOKEN)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(0), FAKE_ACCESS_TOKEN)
        self.assertIsNone(gui._YA29_RE.search("ya29"))
        self.assertIsNone(gui._YA29_RE.search("ya29."))

    def test_refresh_token_regex_threshold(self):
        self.assertIsNone(gui._REFRESH_TOKEN_RE.search("1//" + "A" * 11))
        self.assertIsNotNone(gui._REFRESH_TOKEN_RE.search("1//" + "A" * 12))
        self.assertIsNotNone(gui._REFRESH_TOKEN_RE.search(FAKE_REFRESH_TOKEN))

    def test_long_token_regex_threshold(self):
        self.assertIsNone(gui._LONG_TOKEN_RE.search("A" * 39))
        self.assertIsNotNone(gui._LONG_TOKEN_RE.search("A" * 40))


class RedactTextTest(unittest.TestCase):
    def test_ya29_access_token_masked(self):
        self.assertEqual(gui.redact_text(FAKE_ACCESS_TOKEN), "***")
        self.assertEqual(
            gui.redact_text(f"login ok {FAKE_ACCESS_TOKEN} retry"),
            "login ok *** retry",
        )

    def test_ya29_allowed_charset(self):
        # 正则字符集含 A-Z a-z 0-9 _ - . ~ % / = +
        self.assertEqual(gui.redact_text(FAKE_HAZY_ACCESS), "***")
        self.assertEqual(
            gui.redact_text(f"prefix {FAKE_HAZY_ACCESS} suffix"),
            "prefix *** suffix",
        )

    def test_ya29_adjacent_to_cjk_punctuation(self):
        self.assertEqual(gui.redact_text("令牌ya29.FAKE_TOKEN，完"), "令牌***，完")
        self.assertEqual(gui.redact_text("token=ya29.FAKE_TOKEN结束"), "token=***结束")

    def test_ya29_bare_prefix_not_masked(self):
        self.assertEqual(gui.redact_text("ya29."), "ya29.")
        self.assertEqual(gui.redact_text("ya29"), "ya29")

    def test_refresh_token_masked(self):
        self.assertEqual(gui.redact_text(FAKE_REFRESH_TOKEN), "***")
        self.assertEqual(
            gui.redact_text(f"refresh {FAKE_REFRESH_TOKEN} done"), "refresh *** done"
        )

    def test_refresh_token_with_slash_and_punctuation(self):
        self.assertEqual(gui.redact_text("1//0gFake-Refresh.Token~12/34"), "***")

    def test_refresh_token_threshold_boundary(self):
        # 12+ 个字符才被认为是 refresh token；11 个字符保留原样
        self.assertEqual(gui.redact_text("1//" + "A" * 12 + "!"), "***!")
        self.assertEqual(gui.redact_text("1//" + "A" * 11 + "!"), "1//" + "A" * 11 + "!")
        self.assertEqual(gui.redact_text("1/abc"), "1/abc")

    def test_bearer_long_token_masked(self):
        # 没有专门匹配 Bearer 的正则；长 Bearer 值由通用 40+ 规则脱敏
        self.assertEqual(
            gui.redact_text(f"Authorization: Bearer {FAKE_BEARER}"),
            "Authorization: Bearer ***",
        )
        self.assertEqual(gui.redact_text("Bearer " + "A" * 40), "Bearer ***")

    def test_bearer_short_token_remains(self):
        # 记录当前边界：短于 40 字符的 Bearer 值不会被通用规则命中
        # （真实 Google access token 为 ya29. 开头，远长于 40 字符）
        self.assertEqual(
            gui.redact_text("Authorization: Bearer shorttoken"),
            "Authorization: Bearer shorttoken",
        )

    def test_access_token_kv_long_value_masked(self):
        self.assertEqual(gui.redact_text("access_token=" + "A" * 40), "***")
        self.assertEqual(gui.redact_text("refresh_token=" + "A" * 40), "***")
        self.assertEqual(gui.redact_text("id_token=" + "A" * 40), "***")
        self.assertEqual(
            gui.redact_text('{"access_token": "' + "A" * 40 + '"}'),
            '{"access_token": "***"}',
        )
        self.assertEqual(
            gui.redact_text("GET /x?access_token=" + FAKE_LONG_VALUE + "&foo=bar"),
            "GET /x?***&foo=bar",
        )
        self.assertEqual(
            gui.redact_text(
                "https://oauth2.example/token?refresh_token="
                + "r1E2f3G4h5" * 4
                + "&id_token="
                + "i1D2t3O4k5" * 4
            ),
            "https://oauth2.example/token?***&***",
        )

    def test_access_token_short_value_not_masked(self):
        # 当前实现不按 key 名匹配，仅按值长度；短值不脱敏（记录现状）
        self.assertEqual(gui.redact_text("access_token=short"), "access_token=short")

    def test_generic_long_token_boundary(self):
        self.assertEqual(gui.redact_text("x" * 39), "x" * 39)
        self.assertEqual(gui.redact_text("x" * 40), "***")
        self.assertEqual(gui.redact_text(FAKE_MIXED_LONG), "***")

    def test_generic_long_token_in_context(self):
        self.assertEqual(
            gui.redact_text("机器名：" + "A" * 60 + ".internal"),
            "机器名：***",
        )
        self.assertEqual(
            gui.redact_text("https://colab.research.google.com/drive/" + "abc123" * 8),
            "https://colab.research.google.com/drive/***",
        )
        self.assertEqual(
            gui.redact_text("path/to/" + "t" * 60),
            "path/to/***",
        )

    def test_long_digits_masked_but_short_numbers_intact(self):
        self.assertEqual(gui.redact_text("1234567890"), "1234567890")
        self.assertEqual(gui.redact_text("3599"), "3599")
        self.assertEqual(gui.redact_text("1234567890" * 4), "***")

    def test_multiple_tokens_in_one_line(self):
        self.assertEqual(
            gui.redact_text(f"{FAKE_ACCESS_TOKEN} and {FAKE_REFRESH_TOKEN}"),
            "*** and ***",
        )

    def test_multiline_preserved(self):
        text = "line1 ya29.FAKEONE\nline2 1//FAKE_REFRESH_TOKEN_abcdef\nline3 ok"
        self.assertEqual(gui.redact_text(text), "line1 ***\nline2 ***\nline3 ok")

    def test_normal_text_unchanged(self):
        samples = [
            "hello world",
            "user.name+tag@example.com",
            "avery.long.email.address@subdomain.example.com",
            "2026-12-27 15:30:00 ERROR retry",
            "2026-12-27T15:30:00Z",
            "abc_def=ghi",
            "12.345",
            "1234567890",
            "https://example.com/a/b/c",
            "/Users/Apple/Library/Application Support/Google/Chrome/Default/Cookies",
            "中文日志：抢卡失败，稍后重试",
            "a" * 39 + " " + "b" * 39,
            "abcdefghij" * 3,
        ]
        for s in samples:
            with self.subTest(s=s):
                self.assertEqual(gui.redact_text(s), s)

    def test_none_and_empty(self):
        self.assertEqual(gui.redact_text(None), "")
        self.assertEqual(gui.redact_text(""), "")
        self.assertEqual(gui.redact_text("   "), "   ")  # 不 strip，只脱敏

    def test_non_str_inputs_return_str(self):
        self.assertEqual(gui.redact_text(0), "0")
        self.assertEqual(gui.redact_text(123), "123")
        self.assertEqual(gui.redact_text(3.14), "3.14")
        self.assertEqual(gui.redact_text(False), "False")
        self.assertEqual(gui.redact_text(True), "True")
        self.assertEqual(gui.redact_text(b"hi"), "b'hi'")
        self.assertEqual(gui.redact_text(b"ya29." + b"A" * 20), "b'***'")
        self.assertEqual(gui.redact_text(["ya29." + "A" * 10]), "['***']")
        self.assertEqual(gui.redact_text({"k": "ya29." + "A" * 10}), "{'k': '***'}")
        for value in (None, "", 0, 1.5, [], {}, b"x", object()):
            with self.subTest(value=value):
                self.assertIsInstance(gui.redact_text(value), str)

    def test_returns_str_for_all_inputs(self):
        for value in (None, "", "plain", FAKE_ACCESS_TOKEN, 42, 3.14, True, [], {}):
            with self.subTest(value=value):
                self.assertIsInstance(gui.redact_text(value), str)

    def test_idempotent(self):
        samples = [
            FAKE_ACCESS_TOKEN,
            FAKE_REFRESH_TOKEN,
            f"Authorization: Bearer {FAKE_BEARER}",
            "access_token=" + "A" * 40,
            FAKE_HAZY_ACCESS,
            FAKE_MIXED_LONG,
            f"mix {FAKE_ACCESS_TOKEN} and {FAKE_REFRESH_TOKEN} tail",
            "令牌ya29.FAKE_TOKEN，完",
            "line1 ya29.FAKEONE\nline2 1//FAKE_REFRESH_TOKEN_abcdef\nline3 ok",
            "hello world",
            "***",
            "Bearer ***",
            "",
            None,
        ]
        for s in samples:
            with self.subTest(s=s):
                once = gui.redact_text(s)
                twice = gui.redact_text(once)
                self.assertEqual(twice, once)
                self.assertNotIn("FAKE", once)
                self.assertNotIn("a1B2c3D4e5", once)


class ShortTest(unittest.TestCase):
    def test_short_text_unchanged(self):
        self.assertEqual(gui._short("hello world"), "hello world")
        self.assertEqual(gui._short("abc"), "abc")

    def test_exact_default_limit_unchanged(self):
        self.assertEqual(gui._short("a" * 24), "a" * 24)

    def test_over_default_limit_truncates_with_ellipsis(self):
        result = gui._short("a" * 25)
        self.assertEqual(result, "a" * 23 + "…")
        self.assertEqual(len(result), 24)
        self.assertTrue(result.endswith("…"))

    def test_custom_limit(self):
        result = gui._short("a" * 30, 10)
        self.assertEqual(result, "a" * 9 + "…")
        self.assertEqual(len(result), 10)
        self.assertEqual(gui._short("hello world", 8), "hello w…")
        self.assertEqual(gui._short("hello world", 11), "hello world")
        self.assertEqual(gui._short("abcdef", 6), "abcdef")

    def test_custom_limit_truncation(self):
        self.assertEqual(gui._short("abcdef", 5), "abcd…")

    def test_whitespace_collapsed_and_stripped(self):
        self.assertEqual(gui._short("  hello\t\tworld\n new  "), "hello world new")
        self.assertEqual(gui._short("   "), "")
        self.assertEqual(gui._short("\n\t"), "")

    def test_none_and_empty(self):
        self.assertEqual(gui._short(None), "")
        self.assertEqual(gui._short(""), "")
        self.assertEqual(gui._short(None, 5), "")

    def test_non_str_input(self):
        self.assertEqual(gui._short(12345), "12345")
        self.assertEqual(gui._short(123, 2), "1…")

    def test_redaction_applied_before_truncation(self):
        self.assertEqual(
            gui._short("xxxxxxxxxx " + "ya29." + "A" * 30), "xxxxxxxxxx ***"
        )
        self.assertEqual(gui._short("t" * 60), "***")

    def test_redaction_then_truncation_order(self):
        # "xxxxxxxxxx ya29.AAAA..." 先脱敏为 "xxxxxxxxxx ***"（14 字符），再按 limit=8 截断
        self.assertEqual(gui._short("xxxxxxxxxx " + "ya29." + "A" * 30, 8), "xxxxxxx…")

    def test_tiny_limits_always_keep_one_char_and_ellipsis(self):
        # limit <= 1 时实现用 max(1, limit - 1)，结果 "a…" 长度为 2（略大于 limit）
        for limit in (1, 0, -3):
            with self.subTest(limit=limit):
                self.assertEqual(gui._short("abcdef", limit), "a…")

    def test_length_never_exceeds_limit_for_limit_at_least_2(self):
        samples = [
            "",
            "abc",
            "a" * 100,
            "hello world this is long",
            "ya29." + "A" * 30,
            "   lots   of \n space   ",
        ]
        for limit in range(2, 30):
            for s in samples:
                with self.subTest(limit=limit, s=s):
                    result = gui._short(s, limit)
                    self.assertLessEqual(len(result), limit, result)

    def test_returns_str(self):
        for value in (None, "", "abc", 42, ["x"]):
            with self.subTest(value=value):
                self.assertIsInstance(gui._short(value), str)


class FmtMoneyTest(unittest.TestCase):
    def test_normal_values(self):
        self.assertEqual(gui._fmt_money(0), "0.00")
        self.assertEqual(gui._fmt_money(0.0), "0.00")
        self.assertEqual(gui._fmt_money(1.234), "1.23")
        self.assertEqual(gui._fmt_money(1.236), "1.24")
        self.assertEqual(gui._fmt_money(2.5), "2.50")
        self.assertEqual(gui._fmt_money(1000000), "1000000.00")

    def test_negative_values(self):
        self.assertEqual(gui._fmt_money(-1.234), "-1.23")
        self.assertEqual(gui._fmt_money(-1.5), "-1.50")
        self.assertEqual(gui._fmt_money(-12.5), "-12.50")

    def test_numeric_strings(self):
        self.assertEqual(gui._fmt_money("12.345"), "12.35")
        self.assertEqual(gui._fmt_money("12.5"), "12.50")
        self.assertEqual(gui._fmt_money(" 12 "), "12.00")
        self.assertEqual(gui._fmt_money("1e3"), "1000.00")

    def test_invalid_inputs_show_dash(self):
        for value in (None, "", "abc", "12,5", [1], {}, object(), (1,), complex(1, 2)):
            with self.subTest(value=value):
                self.assertEqual(gui._fmt_money(value), DASH)

    def test_bool_shows_dash(self):
        # bool 是 int 子类，但格式化器显式排除
        self.assertEqual(gui._fmt_money(True), DASH)
        self.assertEqual(gui._fmt_money(False), DASH)

    def test_non_finite_shows_dash(self):
        for value in (
            float("nan"),
            float("inf"),
            float("-inf"),
            "nan",
            "inf",
            float("1e309"),
        ):
            with self.subTest(value=value):
                self.assertEqual(gui._fmt_money(value), DASH)

    def test_returns_str(self):
        for value in (None, 0, 1.5, "abc", True):
            with self.subTest(value=value):
                self.assertIsInstance(gui._fmt_money(value), str)


class FmtHoursTest(unittest.TestCase):
    def test_hours_below_48(self):
        self.assertEqual(gui._fmt_hours(0), "0.0 小时")
        self.assertEqual(gui._fmt_hours(0.0), "0.0 小时")
        self.assertEqual(gui._fmt_hours(12.5), "12.5 小时")
        self.assertEqual(gui._fmt_hours(12.34), "12.3 小时")
        self.assertEqual(gui._fmt_hours(12.46), "12.5 小时")
        self.assertEqual(gui._fmt_hours(47.9), "47.9 小时")
        self.assertEqual(gui._fmt_hours(48), "48.0 小时")

    def test_days_above_48(self):
        self.assertEqual(gui._fmt_hours(48.01), "2.0 天")
        self.assertEqual(gui._fmt_hours(49), "2.0 天")
        self.assertEqual(gui._fmt_hours(72), "3.0 天")
        self.assertEqual(gui._fmt_hours(156.0), "6.5 天")
        self.assertEqual(gui._fmt_hours(168), "7.0 天")

    def test_negative_clamped_to_zero(self):
        self.assertEqual(gui._fmt_hours(-1), "0.0 小时")
        self.assertEqual(gui._fmt_hours(-100), "0.0 小时")

    def test_numeric_strings(self):
        self.assertEqual(gui._fmt_hours("12.5"), "12.5 小时")
        self.assertEqual(gui._fmt_hours("49"), "2.0 天")

    def test_invalid_shows_dash(self):
        for value in (None, "", "abc", "12,5", object(), (1,), complex(1, 2)):
            with self.subTest(value=value):
                self.assertEqual(gui._fmt_hours(value), DASH)

    def test_bool_shows_dash(self):
        self.assertEqual(gui._fmt_hours(True), DASH)
        self.assertEqual(gui._fmt_hours(False), DASH)

    def test_non_finite_shows_dash(self):
        for value in (float("nan"), float("inf"), float("-inf"), "nan", "inf"):
            with self.subTest(value=value):
                self.assertEqual(gui._fmt_hours(value), DASH)

    def test_returns_str(self):
        for value in (None, 0, 12.5, 156, "abc", True):
            with self.subTest(value=value):
                self.assertIsInstance(gui._fmt_hours(value), str)


class FmtDurationTest(unittest.TestCase):
    def test_seconds(self):
        self.assertEqual(gui._fmt_duration(0), "0 秒")
        self.assertEqual(gui._fmt_duration(0.9), "0 秒")
        self.assertEqual(gui._fmt_duration(1), "1 秒")
        self.assertEqual(gui._fmt_duration(30), "30 秒")
        self.assertEqual(gui._fmt_duration(59), "59 秒")
        self.assertEqual(gui._fmt_duration(59.9), "59 秒")
        self.assertEqual(gui._fmt_duration(59.999), "59 秒")

    def test_minutes(self):
        self.assertEqual(gui._fmt_duration(60), "1 分钟")
        self.assertEqual(gui._fmt_duration(61), "1 分钟")
        self.assertEqual(gui._fmt_duration(119), "1 分钟")
        self.assertEqual(gui._fmt_duration(120), "2 分钟")
        self.assertEqual(gui._fmt_duration(3540), "59 分钟")
        self.assertEqual(gui._fmt_duration(3599), "59 分钟")

    def test_hours(self):
        self.assertEqual(gui._fmt_duration(3600), "1 小时")
        self.assertEqual(gui._fmt_duration(3601), "1 小时")  # 秒数被舍去
        self.assertEqual(gui._fmt_duration(3660), "1 小时 1 分钟")
        self.assertEqual(gui._fmt_duration(3661), "1 小时 1 分钟")
        self.assertEqual(gui._fmt_duration(7200), "2 小时")
        self.assertEqual(gui._fmt_duration(86399), "23 小时 59 分钟")

    def test_hours_under_48_threshold(self):
        self.assertEqual(gui._fmt_duration(86400), "24 小时")
        self.assertEqual(gui._fmt_duration(172799), "47 小时 59 分钟")
        self.assertEqual(gui._fmt_duration(172800), "2 天")

    def test_days(self):
        self.assertEqual(gui._fmt_duration(176400), "2 天 1 小时")
        self.assertEqual(gui._fmt_duration(180000), "2 天 2 小时")
        self.assertEqual(gui._fmt_duration(259200), "3 天")

    def test_negative_clamped_to_zero(self):
        self.assertEqual(gui._fmt_duration(-1), "0 秒")
        self.assertEqual(gui._fmt_duration(-100), "0 秒")

    def test_numeric_strings(self):
        self.assertEqual(gui._fmt_duration("30"), "30 秒")
        self.assertEqual(gui._fmt_duration("3600"), "1 小时")
        self.assertEqual(gui._fmt_duration(" 12.5 "), "12 秒")
        self.assertEqual(gui._fmt_duration("3601"), "1 小时")

    def test_invalid_shows_dash(self):
        for value in (None, "", "abc", "12,5", object(), (1,), complex(1, 2)):
            with self.subTest(value=value):
                self.assertEqual(gui._fmt_duration(value), DASH)

    def test_bool_shows_dash(self):
        self.assertEqual(gui._fmt_duration(True), DASH)
        self.assertEqual(gui._fmt_duration(False), DASH)

    def test_non_finite_shows_dash(self):
        for value in (float("nan"), float("inf"), float("-inf"), "nan", "inf"):
            with self.subTest(value=value):
                self.assertEqual(gui._fmt_duration(value), DASH)

    def test_returns_str(self):
        for value in (None, 0, 60, 3600, "abc", True):
            with self.subTest(value=value):
                self.assertIsInstance(gui._fmt_duration(value), str)


class CleanEnumTest(unittest.TestCase):
    def test_strips_variant_prefix(self):
        self.assertEqual(gui._clean_enum("VARIANT_GPU"), "GPU")
        self.assertEqual(gui._clean_enum("VARIANT_TPU"), "TPU")
        self.assertEqual(gui._clean_enum("VARIANT_CPU"), "CPU")
        self.assertEqual(gui._clean_enum("VARIANT_DEFAULT"), "DEFAULT")

    def test_strips_shape_prefix(self):
        self.assertEqual(gui._clean_enum("SHAPE_HIGHMEM"), "HIGHMEM")
        self.assertEqual(gui._clean_enum("SHAPE_STANDARD"), "STANDARD")

    def test_unprefixed_kept(self):
        self.assertEqual(gui._clean_enum("GPU"), "GPU")
        self.assertEqual(gui._clean_enum("T4"), "T4")
        self.assertEqual(gui._clean_enum("MY_VARIANT_X"), "MY_VARIANT_X")

    def test_case_insensitive_prefix_match_but_keeps_remainder_case(self):
        self.assertEqual(gui._clean_enum("variant_gpu"), "gpu")
        self.assertEqual(gui._clean_enum("shape_lowmem"), "lowmem")
        self.assertEqual(gui._clean_enum("Shape_HighMem"), "HighMem")

    def test_whitespace_stripped(self):
        self.assertEqual(gui._clean_enum("  VARIANT_L4  "), "L4")
        self.assertEqual(gui._clean_enum("  GPU "), "GPU")

    def test_only_one_prefix_stripped(self):
        self.assertEqual(gui._clean_enum("VARIANT_VARIANT_GPU"), "VARIANT_GPU")

    def test_prefixed_unspecified_shows_dash(self):
        self.assertEqual(gui._clean_enum("VARIANT_UNSPECIFIED"), DASH)
        self.assertEqual(gui._clean_enum("SHAPE_UNSPECIFIED"), DASH)
        self.assertEqual(gui._clean_enum("VARIANT_"), DASH)
        self.assertEqual(gui._clean_enum("SHAPE_"), DASH)
        self.assertEqual(gui._clean_enum("VARIANT_  "), DASH)

    def test_unspecified_variants_show_dash(self):
        for value in ("UNSPECIFIED", "unknown", "NONE", "none", "Unspecified", "None"):
            with self.subTest(value=value):
                self.assertEqual(gui._clean_enum(value), DASH)

    def test_empty_and_none_show_dash(self):
        for value in (None, "", "   ", [], {}):
            with self.subTest(value=value):
                self.assertEqual(gui._clean_enum(value), DASH)

    def test_integers(self):
        self.assertEqual(gui._clean_enum(1), "1")
        self.assertEqual(gui._clean_enum(123), "123")
        self.assertEqual(gui._clean_enum(0), DASH)

    def test_bool_not_special_cased(self):
        # 与 _fmt_* 不同，_clean_enum 没有排除 bool：True -> "True"，False -> "—"
        self.assertEqual(gui._clean_enum(True), "True")
        self.assertEqual(gui._clean_enum(False), DASH)

    def test_qualified_enum_path_is_not_stripped(self):
        # 记录现状：仅当字符串以 VARIANT_/SHAPE_ 开头才去前缀；
        # 斜杠限定的 "machineShape/SHAPE_HIGHMEM" 原样保留。
        self.assertEqual(
            gui._clean_enum("machineShape/SHAPE_HIGHMEM"), "machineShape/SHAPE_HIGHMEM"
        )

    def test_returns_str(self):
        for value in (None, "", "VARIANT_GPU", 1, True, []):
            with self.subTest(value=value):
                self.assertIsInstance(gui._clean_enum(value), str)


class KindShortTest(unittest.TestCase):
    def test_empty_and_none_show_failure(self):
        for value in (None, "", "   ", "\n\t"):
            with self.subTest(value=value):
                self.assertEqual(gui._kind_short(value), "失败")

    def test_extracts_head_before_chinese_colon(self):
        self.assertEqual(gui._kind_short("容量不足：当前没有可用的 T4"), "容量不足")
        self.assertEqual(
            gui._kind_short("容量不足：当前没有可用的 T4 (后端返回 503)"), "容量不足"
        )

    def test_extracts_head_before_ascii_colon(self):
        self.assertEqual(gui._kind_short("容量不足:abc"), "容量不足")
        self.assertEqual(gui._kind_short("TOO_MANY: too many sessions"), "TOO_MANY")
        self.assertEqual(gui._kind_short("HTTP 503: backend busy"), "HTTP 503")

    def test_extracts_head_before_parens(self):
        self.assertEqual(gui._kind_short("容量不足（详细）"), "容量不足")
        self.assertEqual(gui._kind_short("超时(请求太慢)"), "超时")
        self.assertEqual(gui._kind_short("TOO_MANY（会话数超限）"), "TOO_MANY")
        self.assertEqual(gui._kind_short("abc(("), "abc")

    def test_only_first_separator_splits(self):
        self.assertEqual(gui._kind_short("a: b: c"), "a")
        self.assertEqual(gui._kind_short("AB：CD：EF"), "AB")

    def test_leading_separator_falls_back_to_failure(self):
        self.assertEqual(gui._kind_short("（只有括号）"), "失败")
        self.assertEqual(gui._kind_short("  （前置括号） 后缀"), "失败")
        self.assertEqual(gui._kind_short("   :  x"), "失败")

    def test_strips_surrounding_whitespace(self):
        self.assertEqual(gui._kind_short("  容量不足：xx  "), "容量不足")
        self.assertEqual(gui._kind_short("  abc  "), "abc")

    def test_does_not_split_on_spaces(self):
        self.assertEqual(gui._kind_short("abc def: ghi"), "abc def")
        self.assertEqual(gui._kind_short("a: b: c"), "a")

    def test_exact_limit_unchanged(self):
        self.assertEqual(gui._kind_short("ABCDEFGHIJ"), "ABCDEFGHIJ")

    def test_over_limit_truncated_with_ellipsis(self):
        result = gui._kind_short("ABCDEFGHIJK")
        self.assertEqual(result, "ABCDEFGHI…")
        self.assertEqual(len(result), 10)
        self.assertEqual(
            gui._kind_short("失败信息非常非常长的类别名称超过限制"),
            "失败信息非常非常长…",
        )

    def test_custom_limit(self):
        self.assertEqual(gui._kind_short("失败信息非常非常长的类别名称超过限制", 5), "失败信息…")
        self.assertEqual(gui._kind_short("容量不足：当前", 4), "容量不足")
        self.assertEqual(gui._kind_short("CapacityExceeded: detail", 8), "Capacit…")
        self.assertEqual(gui._kind_short("NO_CAPACITY", 11), "NO_CAPACITY")
        self.assertEqual(gui._kind_short("NO_CAPACITY", 10), "NO_CAPACI…")

    def test_tiny_limit_keeps_one_char_and_ellipsis(self):
        for limit in (1, 0, -3):
            with self.subTest(limit=limit):
                self.assertEqual(gui._kind_short("abcdef", limit), "a…")
                self.assertEqual(gui._kind_short("", limit), "失败")

    def test_token_in_message_is_redacted(self):
        self.assertEqual(gui._kind_short("ya29." + "A" * 30 + ": detail"), "***")
        self.assertEqual(gui._kind_short("Bearer " + "A" * 40), "Bearer ***")
        self.assertEqual(
            gui._kind_short("access_token=" + "A" * 40 + "：失败"), "***"
        )

    def test_cjk_truncation_length(self):
        result = gui._kind_short("容量不足" * 10)
        self.assertEqual(len(result), 10)
        self.assertTrue(result.endswith("…"))

    def test_length_never_exceeds_limit_for_limit_at_least_2(self):
        messages = [
            "",
            "abc",
            "容量不足：当前没有可用的 T4",
            "NOCAPACITY: " + "x" * 50,
            "容量不足" * 10,
            "Bearer " + "A" * 40,
        ]
        for limit in range(2, 16):
            for msg in messages:
                with self.subTest(limit=limit, msg=msg):
                    result = gui._kind_short(msg, limit)
                    self.assertLessEqual(len(result), limit, result)
                    self.assertTrue(result)

    def test_non_str_input(self):
        self.assertEqual(gui._kind_short(123), "123")
        self.assertEqual(gui._kind_short(["a"]), "['a']")

    def test_returns_str(self):
        for value in (None, "", "abc", 123, ["a"]):
            with self.subTest(value=value):
                self.assertIsInstance(gui._kind_short(value), str)


if __name__ == "__main__":
    unittest.main()
