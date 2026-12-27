"""tests.test_errors — classify_line / is_success / kind_label / kind_is_failure 单元测试。

样本文案取自真实 colab_cli（colab_cli/commands/session.py 与 client.py）。
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import errors  # noqa: E402

ALL_KINDS = [
    "READY",
    "NO_CAPACITY",
    "TOO_MANY",
    "NO_QUOTA",
    "RATE_LIMITED",
    "AUTH",
    "TIMEOUT",
    "ERROR",
    "INFO",
]

# 真实 CLI 文案（session.py / client.py）
READY_LINE = "[colab] Session READY."
REFUSED_LINE = (
    "[colab] Allocation refused (precondition failed). This can mean "
    "too many active sessions, or a temporary usage or capacity "
    "limit for the requested runtime. Run `colab stop` to free up a "
    "session, wait and retry, or try a different accelerator."
)
TIMEOUT_LINE = (
    "[colab] Allocation request for T4 GPU timed out. "
    "Run `colab sessions` to check if an assignment succeeded on the "
    "server, or set COLAB_CLI_REQUEST_TIMEOUT to allow a longer wait."
)
REJECTED_ACCEL_LINE = (
    "[colab] Backend rejected accelerator 'T4'. "
    "You may not have quota or entitlement for this accelerator on "
    "your account. Try a different one (e.g. --gpu T4) or omit "
    "--gpu/--tpu for a CPU runtime."
)
HTTP_503_LINE = (
    "[colab] Backend returned HTTP 503 while allocating T4 GPU. "
    "If this is a newly entitled or first-time Colab account, open "
    "https://colab.research.google.com/ once in a browser to accept the "
    "Colab Terms of Service. Otherwise, capacity for this runtime may be "
    "temporarily unavailable; wait and retry, try another accelerator, or "
    "check `colab sessions`."
)
HTTP_502_LINE = "[colab] Backend returned HTTP 502 while allocating T4 GPU."
HTTP_504_LINE = "[colab] Backend returned HTTP 504 while allocating L4 GPU."
CREATING_LINE = "[colab] Creating session 'grab'..."


class ClassifyLineTest(unittest.TestCase):
    def test_ready(self):
        self.assertEqual(errors.classify_line(READY_LINE), "READY")
        self.assertEqual(errors.classify_line("[colab] Session READY"), "READY")

    def test_ready_with_trailing_spaces(self):
        self.assertEqual(errors.classify_line("  [colab] Session READY.  \n"), "READY")

    def test_ready_is_anchored_and_not_matched_on_failure_lines(self):
        # READY 必须独立成行；含 READY 字样的失败行（例如检查 READY 失败）不能判成功
        for line in (
            "Session READY check failed: HTTP 503",
            "[colab] Session READY check failed",
            "Session READY check timed out",
            "[colab] Session READY check returned HTTP 429",
            "Session READY. failed to attach",
        ):
            kind = errors.classify_line(line)
            self.assertNotEqual(kind, "READY", f"line={line!r} kind={kind}")
            self.assertTrue(
                errors.kind_is_failure(kind),
                f"line={line!r} kind={kind}",
            )
        # 前导/尾随日志前缀等非标准行不误判
        for line in (
            "INFO Session READY.",
            "[colab] Session READY. (retrying)",
            "Session READY soon",
        ):
            self.assertNotEqual(
                errors.classify_line(line), "READY", f"line={line!r}"
            )

    def test_allocation_refused(self):
        # "precondition failed" 文案同时提到 too many sessions 和 capacity，
        # 实现归为 NO_CAPACITY 或 TOO_MANY 均可接受。
        kind = errors.classify_line(REFUSED_LINE)
        self.assertIn(kind, ("NO_CAPACITY", "TOO_MANY"), kind)

    def test_precondition_failed_short(self):
        kind = errors.classify_line(
            "[colab] Allocation refused (precondition failed)."
        )
        self.assertIn(kind, ("NO_CAPACITY", "TOO_MANY"), kind)

    def test_capacity_lines(self):
        for line in (
            "No capacity available for T4 GPU",
            "capacity for this runtime may be temporarily unavailable",
            "Resource exhausted: no capacity",
        ):
            self.assertEqual(
                errors.classify_line(line), "NO_CAPACITY", f"line={line!r}"
            )

    def test_too_many(self):
        for line in (
            "TooManyAssignmentsError: too many active sessions",
            "TooManyAssignments",
            "too many assignments for this account",
        ):
            self.assertEqual(errors.classify_line(line), "TOO_MANY", f"line={line!r}")

    def test_no_quota(self):
        self.assertEqual(errors.classify_line(REJECTED_ACCEL_LINE), "NO_QUOTA")
        for line in (
            "You may not have quota or entitlement for this accelerator",
            "quota exceeded",
        ):
            self.assertEqual(errors.classify_line(line), "NO_QUOTA", f"line={line!r}")

    def test_rate_limited(self):
        for line in (
            "Backend returned HTTP 429 while allocating T4 GPU",
            "HTTP 429 Too Many Requests",
            "rate limited",
            "Rate limit exceeded",
        ):
            self.assertEqual(
                errors.classify_line(line), "RATE_LIMITED", f"line={line!r}"
            )

    def test_auth(self):
        for line in (
            "Failed to issue request POST https://colab.research.google.com/x: "
            "Unauthorized (Run 'colab test-public-api' or 'colab whoami' to check auth access)",
            "[colab] whoami: failed to refresh credentials: invalid_grant",
            "HTTP 401 Unauthorized",
            "401 Client Error: Unauthorized",
            "403 Forbidden: Tunnel API access denied",
            "Authentication failed; please run `colab login`",
        ):
            self.assertEqual(errors.classify_line(line), "AUTH", f"line={line!r}")

    def test_timeout(self):
        self.assertEqual(errors.classify_line(TIMEOUT_LINE), "TIMEOUT")
        for line in (
            "requests.exceptions.ReadTimeout: HTTPSConnectionPool read timed out",
            "Operation 'refresh' timed out after 10.0s",
            "Read timed out.",
        ):
            self.assertEqual(errors.classify_line(line), "TIMEOUT", f"line={line!r}")

    def test_backend_5xx(self):
        for line in (HTTP_503_LINE, HTTP_502_LINE, HTTP_504_LINE):
            kind = errors.classify_line(line)
            self.assertIn(kind, ("NO_CAPACITY", "ERROR"), f"line={line!r} kind={kind}")
        # 503 文案明确说 capacity temporarily unavailable，更可能是 NO_CAPACITY
        self.assertEqual(errors.classify_line(HTTP_503_LINE), "NO_CAPACITY")

    def test_generic_error(self):
        for line in (
            "Traceback (most recent call last):",
            "RuntimeError: something went wrong",
            "Error: unexpected failure",
            "[colab] ERROR something bad",
        ):
            self.assertEqual(errors.classify_line(line), "ERROR", f"line={line!r}")

    def test_info(self):
        for line in (
            "",
            "   ",
            "\n",
            CREATING_LINE,
            "[colab] --high-mem ignored: this accelerator only offers one machine shape.",
            "Downloading runtime...",
            "INFO: waiting for kernel",
        ):
            self.assertEqual(errors.classify_line(line), "INFO", f"line={line!r}")

    def test_returns_known_kind(self):
        for line in (
            READY_LINE,
            REFUSED_LINE,
            TIMEOUT_LINE,
            REJECTED_ACCEL_LINE,
            HTTP_503_LINE,
            "",
            "random progress line",
        ):
            kind = errors.classify_line(line)
            self.assertIn(kind, ALL_KINDS)
            self.assertIsInstance(kind, str)


class KindHelpersTest(unittest.TestCase):
    def test_is_success_only_ready(self):
        for kind in ALL_KINDS:
            expected = kind == "READY"
            self.assertIs(errors.is_success(kind), expected, f"kind={kind}")

    def test_kind_label(self):
        labels = set()
        for kind in ALL_KINDS:
            label = errors.kind_label(kind)
            self.assertIsInstance(label, str)
            self.assertTrue(label.strip(), f"empty label for {kind}")
            labels.add(label)
        # 未知 kind 不崩溃
        self.assertIsInstance(errors.kind_label("UNKNOWN_KIND"), str)

    def test_kind_is_failure(self):
        for kind in ALL_KINDS:
            expected = kind not in ("READY", "INFO")
            self.assertIs(errors.kind_is_failure(kind), expected, f"kind={kind}")

    def test_ready_is_not_failure(self):
        self.assertTrue(errors.is_success("READY"))
        self.assertFalse(errors.kind_is_failure("READY"))
        self.assertFalse(errors.kind_is_failure("INFO"))


if __name__ == "__main__":
    unittest.main()
