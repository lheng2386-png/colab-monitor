"""tests.test_grabber — Grabber / GrabEvent 单元测试。

全部用假命令（/bin/sh 脚本），绝不运行真实 colab new / GPU 分配，也不访问网络/keychain。
"""

import os
import stat
import sys
import tempfile
import threading
import time
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import grabber  # noqa: E402
from accounts import Account  # noqa: E402
from config import AccountConfig  # noqa: E402
from grabber import GrabEvent, Grabber  # noqa: E402
from status import AccountStatus, SessionInfo  # noqa: E402

READY_LINE = "[colab] Session READY."
REFUSED_LINE = (
    "[colab] Allocation refused (precondition failed). This can mean "
    "too many active sessions, or a temporary usage or capacity limit "
    "for the requested runtime."
)
HTTP_503_LINE = (
    "[colab] Backend returned HTTP 503 while allocating T4 GPU. "
    "capacity for this runtime may be temporarily unavailable; wait and retry."
)


def make_account():
    return Account(
        id="acct1",
        keyring_user="oauth_token",
        label="账号1",
        config_path="/tmp/x.json",
        wrapper=None,
    )


def make_cfg(**overrides):
    base = dict(
        id="acct1",
        enabled=True,
        accelerator="T4",
        session_name="grab",
        retry_interval=0.1,
        timeout=5.0,
    )
    base.update(overrides)
    return AccountConfig(**base)


class Recorder:
    """线程安全的事件收集器。"""

    def __init__(self):
        self._cond = threading.Condition()
        self.events = []

    def __call__(self, ev):
        with self._cond:
            self.events.append(ev)
            self._cond.notify_all()

    def wait_for(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                for ev in self.events:
                    if predicate(ev):
                        return ev
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(remaining)

    def kinds(self):
        with self._cond:
            return [e.kind for e in self.events]

    def snapshot(self):
        with self._cond:
            return list(self.events)


def wait_until(predicate, timeout=5.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.account = make_account()

    def write_script(self, name, body):
        path = os.path.join(self.tmp.name, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        return path

    def finish(self, g, timeout=3.0):
        """确保后台线程结束（兜底 stop）。"""
        try:
            g.stop()
        except Exception:
            pass
        t = getattr(g, "_thread", None)
        if t is not None and t.is_alive():
            t.join(timeout)


class DefaultCommandTest(unittest.TestCase):
    def test_default_command_uses_python_exec_dash_c(self):
        acct = make_account()
        cfg = AccountConfig(id="acct1", accelerator="T4", session_name="grab")
        argv = grabber._default_command(acct, cfg, "/custom/python3.12")
        self.assertEqual(argv[0], "/custom/python3.12")
        self.assertEqual(argv[1], "-c")
        self.assertIn("KEYRING_USERNAME", argv[2])
        self.assertIn("colab_cli", argv[2])
        self.assertIn("oauth_token", argv)
        self.assertIn("/tmp/x.json", argv)
        self.assertIn("new", argv)
        self.assertIn("-s", argv)
        self.assertIn("grab", argv)
        self.assertIn("--gpu", argv)
        self.assertIn("T4", argv)
        self.assertNotIn("--tpu", argv)
        self.assertNotIn("--high-mem", argv)

    def test_default_command_tpu_and_high_mem(self):
        acct = make_account()
        cfg = AccountConfig(id="acct1", accelerator="V5E1", high_mem=True)
        argv = grabber._default_command(acct, cfg, "/custom/python3.12")
        self.assertIn("--tpu", argv)
        self.assertIn("V5E1", argv)
        self.assertNotIn("--gpu", argv)
        self.assertIn("--high-mem", argv)

    def test_default_python_exec_constant(self):
        self.assertTrue(os.path.isabs(grabber.DEFAULT_PYTHON_EXEC))

    def test_launcher_legacy_token_path_matches_wrapper_naming(self):
        # 与 cb2/cb3/cb4 包装脚本 / login.py 的 token{%s}_legacy_none.json 命名一致：
        # 不能出现 token__acct2_legacy_none.json 这类双下划线。
        self.assertIn("token%s_legacy_none.json", grabber.LAUNCHER)
        self.assertNotIn("token_%s_legacy_none.json", grabber.LAUNCHER)
        # 直接执行 LAUNCHER 里的真实表达式（只做字符串拼接 + expanduser，不读文件/不联网）
        legacy_lines = [
            ln for ln in grabber.LAUNCHER.splitlines() if "LEGACY_TOKEN_PATH" in ln
        ]
        self.assertEqual(len(legacy_lines), 1, legacy_lines)
        for keyring_user, expected in (
            ("oauth_token", "token_main_legacy_none.json"),
            ("oauth_token_acct2", "token_acct2_legacy_none.json"),
            ("oauth_token_acct3", "token_acct3_legacy_none.json"),
        ):
            A = types.SimpleNamespace()
            fake_sys = types.SimpleNamespace(
                argv=["-c", keyring_user, "/tmp/x.json"]
            )
            exec(legacy_lines[0], {"A": A, "os": os, "sys": fake_sys})
            base = os.path.basename(A.LEGACY_TOKEN_PATH)
            self.assertEqual(base, expected, keyring_user)
            self.assertNotIn("token__", base)
        # 默认命令里实际使用的 argv[1] 是账号的 keyring_user
        acct = make_account()
        cfg = AccountConfig(id="acct1", accelerator="T4", session_name="grab")
        argv = grabber._default_command(acct, cfg, "/custom/python3.12")
        self.assertEqual(argv[3], "oauth_token")

    def test_grabber_redact_query_params(self):
        cases = (
            ("https://x/y?token=abc123&x=1", "https://x/y?token=***&x=1"),
            ("https://x/y?auth=xyz&bar=2", "https://x/y?auth=***&bar=2"),
            ("token=abc", "token=***"),
            ("access_token=SECRET123&z=1", "access_token=***&z=1"),
            ("plain text", "plain text"),
        )
        for raw, expected in cases:
            self.assertEqual(grabber._redact(raw), expected, raw)
        self.assertIn("python", os.path.basename(grabber.DEFAULT_PYTHON_EXEC))


class GrabberSuccessTest(_Base):
    def test_ready_once_emits_ready_and_stops(self):
        rec = Recorder()
        cfg = make_cfg(retry_interval=5.0)
        g = Grabber(
            self.account,
            cfg,
            lambda _a: None,
            rec,
            command_builder=lambda a, c, p: ["/bin/sh", "-c", f"echo '{READY_LINE}'"],
        )
        g.start()
        self.assertTrue(wait_until(lambda: not g.is_running, timeout=5.0))
        ready = rec.wait_for(lambda e: e.kind == "ready", timeout=1.0)
        self.assertIsNotNone(ready, f"events={rec.snapshot()}")
        self.assertIsInstance(ready, GrabEvent)
        self.assertEqual(ready.account_id, "acct1")
        self.assertIsInstance(ready.time, float)
        self.assertIsInstance(ready.message, str)
        # 成功即停，不再重试
        self.assertEqual(rec.kinds().count("attempt"), 1)
        self.assertFalse(g.is_running)

    def test_run_synchronous(self):
        rec = Recorder()
        cfg = make_cfg(retry_interval=5.0)
        g = Grabber(
            self.account,
            cfg,
            lambda _a: None,
            rec,
            command_builder=lambda a, c, p: ["/bin/sh", "-c", f"echo '{READY_LINE}'"],
        )
        g.run()
        self.assertTrue(any(e.kind == "ready" for e in rec.snapshot()))
        self.assertFalse(g.is_running)

    def test_python_exec_passed_to_command_builder(self):
        rec = Recorder()
        cfg = make_cfg(retry_interval=5.0)
        g = Grabber(
            self.account,
            cfg,
            lambda _a: None,
            rec,
            python_exec="/custom/python3.12",
            command_builder=lambda a, c, p: [
                "/bin/sh",
                "-c",
                f"echo 'py={p}'; echo '{READY_LINE}'",
            ],
        )
        g.run()
        logs = [e.message for e in rec.snapshot() if e.kind == "log"]
        self.assertTrue(any("py=/custom/python3.12" in m for m in logs), logs)

    def test_subprocess_env(self):
        rec = Recorder()
        cfg = make_cfg(retry_interval=5.0, timeout=7.0)
        g = Grabber(
            self.account,
            cfg,
            lambda _a: None,
            rec,
            command_builder=lambda a, c, p: [
                "/bin/sh",
                "-c",
                "echo \"ENV:$COLAB_CLI_ASSIGN_RETRIES|$COLAB_CLI_REQUEST_TIMEOUT|"
                "$PYTHONUNBUFFERED|$COLUMNS\"; echo '" + READY_LINE + "'",
            ],
        )
        g.run()
        logs = [e.message for e in rec.snapshot() if e.kind == "log"]
        env_line = [m for m in logs if m.startswith("ENV:")]
        self.assertTrue(env_line, logs)
        self.assertEqual(env_line[0], "ENV:0|7.0|1|200")

    def test_emit_callback_exception_does_not_crash(self):
        def bad_emit(_ev):
            raise RuntimeError("gui closed")

        cfg = make_cfg(retry_interval=5.0)
        g = Grabber(
            self.account,
            cfg,
            lambda _a: None,
            bad_emit,
            command_builder=lambda a, c, p: ["/bin/sh", "-c", f"echo '{READY_LINE}'"],
        )
        g.run()  # 不应抛异常
        self.assertFalse(g.is_running)


class GrabberRetryTest(_Base):
    def test_fail_then_retry_success(self):
        state_file = os.path.join(self.tmp.name, "state")
        script = self.write_script(
            "flaky.sh",
            f"""
if [ ! -f "{state_file}" ]; then
  echo 1 > "{state_file}"
  echo '{HTTP_503_LINE}'
  exit 1
fi
echo '{READY_LINE}'
exit 0
""",
        )
        rec = Recorder()
        cfg = make_cfg(retry_interval=0.1)
        calls = []

        def builder(a, c, p):
            calls.append((a.id, c.accelerator))
            return ["/bin/sh", script]

        g = Grabber(self.account, cfg, lambda _a: None, rec, command_builder=builder)
        g.start()
        try:
            ready = rec.wait_for(lambda e: e.kind == "ready", timeout=8.0)
            self.assertIsNotNone(ready, f"events={rec.snapshot()}")
            self.assertTrue(wait_until(lambda: not g.is_running, timeout=3.0))
        finally:
            self.finish(g)

        kinds = rec.kinds()
        self.assertEqual(kinds.count("attempt"), 2, kinds)
        self.assertGreaterEqual(kinds.count("fail"), 1, kinds)
        self.assertEqual(kinds[-1] if kinds[-1] == "stopped" else "ready", "ready")
        self.assertIn("ready", kinds)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], ("acct1", "T4"))

    def test_refused_line_is_classified_as_failure(self):
        rec = Recorder()
        cfg = make_cfg(retry_interval=5.0)
        g = Grabber(
            self.account,
            cfg,
            lambda _a: None,
            rec,
            command_builder=lambda a, c, p: [
                "/bin/sh",
                "-c",
                f"echo '{REFUSED_LINE}'; exit 1",
            ],
        )
        g.start()
        try:
            fail = rec.wait_for(lambda e: e.kind == "fail", timeout=5.0)
            self.assertIsNotNone(fail, f"events={rec.snapshot()}")
        finally:
            self.finish(g)
        kinds = rec.kinds()
        self.assertNotIn("ready", kinds)
        self.assertGreaterEqual(kinds.count("fail"), 1)
        # 失败后等待重试间隔（5s），期间不应出现第二次 attempt
        self.assertEqual(kinds.count("attempt"), 1)

    def test_timeout_aborts_attempt(self):
        rec = Recorder()
        cfg = make_cfg(retry_interval=5.0, timeout=0.3)
        g = Grabber(
            self.account,
            cfg,
            lambda _a: None,
            rec,
            command_builder=lambda a, c, p: ["/bin/sh", "-c", "echo starting; sleep 30"],
        )
        start = time.monotonic()
        g.start()
        try:
            fail = rec.wait_for(
                lambda e: e.kind == "fail" and e.message.startswith("超时"),
                timeout=5.0,
            )
            if fail is None:
                fail = rec.wait_for(lambda e: e.kind == "fail", timeout=1.0)
            self.assertIsNotNone(fail, f"events={rec.snapshot()}")
        finally:
            self.finish(g)
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 4.0, "timeout 后应及时中止子进程")
        self.assertNotIn("ready", rec.kinds())


class GrabberStopTest(_Base):
    def test_stop_kills_sleep_within_one_second(self):
        marker = os.path.join(self.tmp.name, "started")
        script = self.write_script(
            "sleeper.sh",
            f"""
touch "{marker}"
echo starting
sleep 60
""",
        )
        rec = Recorder()
        cfg = make_cfg(retry_interval=5.0, timeout=120.0)
        g = Grabber(
            self.account,
            cfg,
            lambda _a: None,
            rec,
            command_builder=lambda a, c, p: ["/bin/sh", script],
        )
        g.start()
        try:
            self.assertTrue(
                wait_until(lambda: os.path.exists(marker), timeout=5.0),
                "假命令未启动",
            )
            self.assertTrue(g.is_running)
            t0 = time.monotonic()
            g.stop()
            stopped = wait_until(lambda: not g.is_running, timeout=3.0, interval=0.01)
            elapsed = time.monotonic() - t0
            self.assertTrue(stopped, "stop() 后 Grabber 未在 3s 内结束")
            self.assertLess(elapsed, 1.0, f"stop() 用了 {elapsed:.2f}s，应 < 1s")
        finally:
            self.finish(g)
        kinds = rec.kinds()
        self.assertNotIn("ready", kinds)
        self.assertIn("stopped", kinds)

    def test_stop_before_start_is_safe(self):
        rec = Recorder()
        cfg = make_cfg()
        g = Grabber(self.account, cfg, lambda _a: None, rec, command_builder=lambda a, c, p: ["/bin/sh", "-c", "true"])
        g.stop()  # 不应抛异常
        g.stop()
        self.assertFalse(g.is_running)

    def test_start_twice_is_idempotent(self):
        rec = Recorder()
        marker = os.path.join(self.tmp.name, "started2")
        cfg = make_cfg(retry_interval=5.0, timeout=120.0)
        g = Grabber(
            self.account,
            cfg,
            lambda _a: None,
            rec,
            command_builder=lambda a, c, p: ["/bin/sh", "-c", f"touch '{marker}'; sleep 60"],
        )
        g.start()
        try:
            self.assertTrue(wait_until(lambda: os.path.exists(marker), timeout=5.0))
            g.start()  # 第二次应被忽略
            self.assertTrue(g.is_running)
        finally:
            self.finish(g)
        self.assertEqual(rec.kinds().count("attempt"), 1)


class GrabberStatusProviderTest(_Base):
    def test_low_balance_skips_subprocess(self):
        rec = Recorder()
        calls = []
        cfg = make_cfg(retry_interval=0.1, min_balance=5.0)

        def status_provider(_acct):
            return AccountStatus(
                account_id="acct1",
                ok=True,
                balance=0.5,
                eligible_gpus=["T4"],
            )

        def builder(a, c, p):
            calls.append(1)
            return ["/bin/sh", "-c", f"echo '{READY_LINE}'"]

        g = Grabber(self.account, cfg, status_provider, rec, command_builder=builder)
        g.start()
        try:
            fail = rec.wait_for(lambda e: e.kind == "fail", timeout=3.0)
            self.assertIsNotNone(fail, f"events={rec.snapshot()}")
            time.sleep(0.35)  # 多等几轮，确认一直不启动子进程
            self.assertEqual(calls, [], "余额不足时不应启动子进程")
            self.assertNotIn("attempt", rec.kinds())
            self.assertNotIn("ready", rec.kinds())
        finally:
            self.finish(g)

    def test_balance_above_threshold_proceeds(self):
        rec = Recorder()
        cfg = make_cfg(retry_interval=0.1, min_balance=5.0)
        g = Grabber(
            self.account,
            cfg,
            lambda _a: AccountStatus(
                account_id="acct1", ok=True, balance=9.0, eligible_gpus=["T4"]
            ),
            rec,
            command_builder=lambda a, c, p: ["/bin/sh", "-c", f"echo '{READY_LINE}'"],
        )
        g.run()
        self.assertIn("ready", rec.kinds())

    def test_existing_target_session_ready_without_subprocess(self):
        rec = Recorder()
        calls = []
        cfg = make_cfg(retry_interval=0.1, min_balance=0.0)

        def status_provider(_acct):
            return AccountStatus(
                account_id="acct1",
                ok=True,
                balance=10.0,
                eligible_gpus=["T4"],
                sessions=[
                    SessionInfo(
                        accelerator="T4",
                        endpoint="ep-existing",
                        variant="VARIANT_GPU",
                        machine_shape="SHAPE_STANDARD",
                        token_expires_in=1800,
                    )
                ],
            )

        def builder(a, c, p):
            calls.append(1)
            return ["/bin/sh", "-c", f"echo '{READY_LINE}'"]

        g = Grabber(self.account, cfg, status_provider, rec, command_builder=builder)
        g.start()
        try:
            ready = rec.wait_for(lambda e: e.kind == "ready", timeout=3.0)
            self.assertIsNotNone(ready, f"events={rec.snapshot()}")
            self.assertTrue(wait_until(lambda: not g.is_running, timeout=2.0))
        finally:
            self.finish(g)
        self.assertEqual(calls, [], "已有目标加速器会话时不应启动子进程")
        self.assertNotIn("attempt", rec.kinds())

    def test_existing_other_accelerator_session_still_grabs(self):
        rec = Recorder()
        cfg = make_cfg(retry_interval=0.1)
        st = AccountStatus(
            account_id="acct1",
            ok=True,
            balance=10.0,
            eligible_gpus=["T4", "L4"],
            sessions=[
                SessionInfo("L4", "ep-l4", "VARIANT_GPU", "SHAPE_STANDARD", None)
            ],
        )
        g = Grabber(
            self.account,
            cfg,
            lambda _a: st,
            rec,
            command_builder=lambda a, c, p: ["/bin/sh", "-c", f"echo '{READY_LINE}'"],
        )
        g.run()
        self.assertIn("attempt", rec.kinds())
        self.assertIn("ready", rec.kinds())

    def test_not_eligible_skips_subprocess(self):
        rec = Recorder()
        calls = []
        cfg = make_cfg(retry_interval=0.1, check_eligibility=True)
        st = AccountStatus(
            account_id="acct1", ok=True, balance=10.0, eligible_gpus=["L4"]
        )
        g = Grabber(
            self.account,
            cfg,
            lambda _a: st,
            rec,
            command_builder=lambda a, c, p: (calls.append(1), ["/bin/sh", "-c", f"echo '{READY_LINE}'"])[1],
        )
        g.start()
        try:
            fail = rec.wait_for(lambda e: e.kind == "fail", timeout=3.0)
            self.assertIsNotNone(fail, f"events={rec.snapshot()}")
            time.sleep(0.3)
            self.assertEqual(calls, [], "无资格时不应启动子进程")
            self.assertNotIn("attempt", rec.kinds())
        finally:
            self.finish(g)

    def test_eligibility_check_disabled_proceeds(self):
        rec = Recorder()
        cfg = make_cfg(retry_interval=0.1, check_eligibility=False)
        st = AccountStatus(
            account_id="acct1", ok=True, balance=10.0, eligible_gpus=["L4"]
        )
        g = Grabber(
            self.account,
            cfg,
            lambda _a: st,
            rec,
            command_builder=lambda a, c, p: ["/bin/sh", "-c", f"echo '{READY_LINE}'"],
        )
        g.run()
        self.assertIn("ready", rec.kinds())

    def test_status_not_ok_or_none_still_grabs(self):
        for status_value in (None, AccountStatus(account_id="acct1", ok=False, error="x")):
            rec = Recorder()
            cfg = make_cfg(retry_interval=0.1)
            g = Grabber(
                self.account,
                cfg,
                lambda _a, v=status_value: v,
                rec,
                command_builder=lambda a, c, p: ["/bin/sh", "-c", f"echo '{READY_LINE}'"],
            )
            g.run()
            self.assertIn("ready", rec.kinds(), f"status={status_value}")

    def test_status_provider_exception_is_tolerated(self):
        rec = Recorder()
        cfg = make_cfg(retry_interval=0.1)

        def boom(_acct):
            raise RuntimeError("status exploded")

        g = Grabber(
            self.account,
            cfg,
            boom,
            rec,
            command_builder=lambda a, c, p: ["/bin/sh", "-c", f"echo '{READY_LINE}'"],
        )
        g.run()
        self.assertIn("ready", rec.kinds())


class GrabberRedactionTest(_Base):
    def test_tokens_are_redacted_in_events(self):
        script = self.write_script(
            "leak.sh",
            """
echo '[colab] Using access token ya29.AAAAbbbbCCCC1234567890 for request'
echo 'Authorization: Bearer ya29.SECRET_BEARER_TOKEN_xyz'
echo 'refresh_token=1//0gFakeRefreshTokenXYZ'
echo '[colab] Session READY.'
""",
        )
        rec = Recorder()
        cfg = make_cfg(retry_interval=5.0)
        g = Grabber(
            self.account,
            cfg,
            lambda _a: None,
            rec,
            command_builder=lambda a, c, p: ["/bin/sh", script],
        )
        g.run()
        events = rec.snapshot()
        self.assertTrue(events, "应产生事件")
        self.assertIn("ready", rec.kinds())
        for ev in events:
            self.assertNotIn("ya29.", ev.message, f"token 明文泄露: {ev}")
            self.assertNotIn("AAAAbbbbCCCC1234567890", ev.message, f"token 明文泄露: {ev}")
            self.assertNotIn("SECRET_BEARER_TOKEN", ev.message, f"token 明文泄露: {ev}")
            self.assertNotIn("1//", ev.message, f"refresh token 明文泄露: {ev}")
            self.assertNotIn("0gFakeRefreshTokenXYZ", ev.message, f"refresh token 明文泄露: {ev}")
        logs = [e.message for e in events if e.kind == "log"]
        self.assertTrue(any("***" in m for m in logs), logs)

    def test_handle_line_sets_saw_failure_for_failure_kinds(self):
        cfg = make_cfg(retry_interval=5.0)
        rec = Recorder()
        g = Grabber(
            self.account,
            cfg,
            lambda _a: None,
            rec,
            command_builder=lambda a, c, p: ["/bin/sh", "-c", "true"],
        )
        res = grabber._AttemptResult()
        g._handle_line(READY_LINE, res)
        self.assertTrue(res.ready)
        self.assertFalse(res.saw_failure)
        g._handle_line(HTTP_503_LINE, res)
        self.assertTrue(res.saw_failure)
        self.assertEqual(res.best_kind, "NO_CAPACITY")
        res2 = grabber._AttemptResult()
        g._handle_line("INFO: just some progress", res2)
        g._handle_line("hello world", res2)
        self.assertFalse(res2.saw_failure)
        self.assertFalse(res2.ready)

    def test_ready_line_then_failure_line_does_not_emit_ready(self):
        # 子进程恰好退出码 0 且输出过 READY，但同轮也打印了失败行：不能判成功
        script = self.write_script(
            "fake_ok_with_fail.sh",
            f"""
echo '[colab] Backend returned HTTP 503 while allocating T4 GPU.'
echo '{READY_LINE}'
exit 0
""",
        )
        rec = Recorder()
        cfg = make_cfg(retry_interval=5.0)
        g = Grabber(
            self.account,
            cfg,
            lambda _a: None,
            rec,
            command_builder=lambda a, c, p: ["/bin/sh", script],
        )
        g.start()
        try:
            fail = rec.wait_for(lambda e: e.kind == "fail", timeout=5.0)
            self.assertIsNotNone(fail, f"events={rec.snapshot()}")
            self.assertFalse(wait_until(lambda: not g.is_running, timeout=0.3))
        finally:
            self.finish(g)
        kinds = rec.kinds()
        self.assertNotIn("ready", kinds, kinds)
        self.assertIn("fail", kinds, kinds)
        self.assertEqual(kinds.count("attempt"), 1)
        self.assertIn("stopped", kinds)

    def test_token_in_failure_line_redacted(self):
        script = self.write_script(
            "leak_fail.sh",
            """
echo "[colab] Backend returned HTTP 503 while allocating T4 GPU token=ya29.LEAKME_123456789"
exit 1
""",
        )
        rec = Recorder()
        cfg = make_cfg(retry_interval=5.0)
        g = Grabber(
            self.account,
            cfg,
            lambda _a: None,
            rec,
            command_builder=lambda a, c, p: ["/bin/sh", script],
        )
        g.start()
        try:
            fail = rec.wait_for(lambda e: e.kind == "fail", timeout=5.0)
            self.assertIsNotNone(fail, f"events={rec.snapshot()}")
        finally:
            self.finish(g)
        for ev in rec.snapshot():
            self.assertNotIn("ya29.", ev.message, f"token 明文泄露: {ev}")
            self.assertNotIn("LEAKME_123456789", ev.message, f"token 明文泄露: {ev}")


if __name__ == "__main__":
    unittest.main()
