"""tests.test_release — ReleaseRunner / ReleaseEvent 与界面释放逻辑单元测试。

全部用假命令（/bin/sh 脚本）或假对象，绝不运行真实 colab stop / 访问网络 / keychain。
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

import gui  # noqa: E402
import release  # noqa: E402
from accounts import Account  # noqa: E402
from config import AccountConfig  # noqa: E402
from release import ReleaseEvent, ReleaseRunner  # noqa: E402
from status import AccountStatus, SessionInfo  # noqa: E402

TERMINATED_LINE = "[colab] Session terminated."
NOT_FOUND_LINE = "[colab] Session 'https://colab.research.google.com/tun/m/abc' not found."


def make_account():
    return Account(
        id="acct1",
        keyring_user="oauth_token",
        label="账号1",
        config_path="/tmp/x.json",
        wrapper=None,
    )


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

    def finish(self, r, timeout=3.0):
        try:
            r.stop()
        except Exception:
            pass
        t = getattr(r, "_thread", None)
        if t is not None and t.is_alive():
            t.join(timeout)


class StopCommandTest(unittest.TestCase):
    def test_stop_command_argv(self):
        acct = make_account()
        argv = release._stop_command(acct, "https://colab.research.google.com/tun/m/abc", "/x/python3.12")
        self.assertEqual(argv[0], "/x/python3.12")
        self.assertEqual(argv[1], "-c")
        self.assertIn("KEYRING_USERNAME", argv[2])
        self.assertEqual(argv[3], "oauth_token")
        self.assertEqual(argv[4], "/tmp/x.json")
        self.assertEqual(argv[5:], ["stop", "-s", "https://colab.research.google.com/tun/m/abc"])
        self.assertNotIn("--all", argv)

    def test_stop_command_uses_account_config_path_and_keyring_user(self):
        acct = Account(
            id="acct2",
            keyring_user="oauth_token_acct2",
            label="账号2",
            config_path="/tmp/bondep2_sessions.json",
            wrapper=None,
        )
        argv = release._stop_command(acct, "grab")
        self.assertIn("oauth_token_acct2", argv)
        self.assertIn("/tmp/bondep2_sessions.json", argv)
        self.assertEqual(argv[-3:], ["stop", "-s", "grab"])
        self.assertTrue(os.path.isabs(release.DEFAULT_PYTHON_EXEC))

    def test_reuses_grabber_launcher(self):
        import grabber

        self.assertIs(release.LAUNCHER, grabber.LAUNCHER)
        self.assertIs(release.DEFAULT_PYTHON_EXEC, grabber.DEFAULT_PYTHON_EXEC)


class ReleaseRunnerSuccessTest(_Base):
    def test_terminated_emits_done_and_finished(self):
        rec = Recorder()
        r = ReleaseRunner(
            self.account,
            ["ep-1"],
            rec,
            command_builder=lambda a, t, p: ["/bin/sh", "-c", f"echo '{TERMINATED_LINE}'"],
        )
        r.start()
        self.assertTrue(wait_until(lambda: not r.is_running, timeout=5.0))
        done = rec.wait_for(lambda e: e.kind == "done", timeout=1.0)
        self.assertIsNotNone(done, rec.snapshot())
        self.assertIsInstance(done, ReleaseEvent)
        self.assertEqual(done.account_id, "acct1")
        self.assertEqual(done.target, "ep-1")
        self.assertIsInstance(done.time, float)
        self.assertIn("已释放", done.message)
        fin = rec.wait_for(lambda e: e.kind == "finished", timeout=1.0)
        self.assertIsNotNone(fin)
        self.assertEqual((fin.ok, fin.failed), (1, 0))
        self.assertEqual(rec.kinds().count("start"), 1)
        self.assertNotIn("fail", rec.kinds())
        self.assertIn("[colab] Session terminated.", [e.message for e in rec.snapshot() if e.kind == "log"])
        self.assertFalse(r.is_running)

    def test_run_synchronous(self):
        rec = Recorder()
        r = ReleaseRunner(
            self.account,
            ["ep-1"],
            rec,
            command_builder=lambda a, t, p: ["/bin/sh", "-c", f"echo '{TERMINATED_LINE}'"],
        )
        r.run()
        self.assertEqual([e.kind for e in rec.snapshot()], ["start", "log", "done", "finished"])

    def test_multiple_targets_run_in_order(self):
        rec = Recorder()
        seen = []
        log_path = os.path.join(self.tmp.name, "order.txt")
        script = self.write_script(
            "multi.sh",
            f'echo "$1" >> "{log_path}"\necho "{TERMINATED_LINE}"',
        )
        r = ReleaseRunner(
            self.account,
            ["ep-1", "ep-2", "ep-3"],
            rec,
            command_builder=lambda a, t, p: ["/bin/sh", script, t],
        )
        r.run()
        with open(log_path, encoding="utf-8") as f:
            self.assertEqual([ln.strip() for ln in f], ["ep-1", "ep-2", "ep-3"])
        evs = rec.snapshot()
        done = [e for e in evs if e.kind == "done"]
        self.assertEqual([e.target for e in done], ["ep-1", "ep-2", "ep-3"])
        fin = [e for e in evs if e.kind == "finished"][0]
        self.assertEqual((fin.ok, fin.failed), (3, 0))
        self.assertEqual(rec.kinds().count("start"), 3)

    def test_not_found_is_treated_as_already_gone(self):
        rec = Recorder()
        r = ReleaseRunner(
            self.account,
            ["ep-gone"],
            rec,
            command_builder=lambda a, t, p: ["/bin/sh", "-c", f"echo \"{NOT_FOUND_LINE}\" >&2; exit 1"],
        )
        r.run()
        done = rec.wait_for(lambda e: e.kind == "done", timeout=1.0)
        self.assertIsNotNone(done, rec.snapshot())
        self.assertIn("已不存在", done.message)
        fin = rec.wait_for(lambda e: e.kind == "finished", timeout=1.0)
        self.assertEqual((fin.ok, fin.failed), (1, 0))
        self.assertNotIn("fail", rec.kinds())

    def test_python_exec_passed_to_builder(self):
        got = {}
        rec = Recorder()

        def builder(a, t, p):
            got["py"] = p
            got["target"] = t
            got["account"] = a
            return ["/bin/sh", "-c", f"echo '{TERMINATED_LINE}'"]

        r = ReleaseRunner(
            self.account, ["ep-x"], rec, python_exec="/custom/python3.12", command_builder=builder
        )
        r.run()
        self.assertEqual(got, {"py": "/custom/python3.12", "target": "ep-x", "account": self.account})

    def test_subprocess_env(self):
        rec = Recorder()
        cmd = 'echo "ENV:$COLAB_CLI_ASSIGN_RETRIES|$COLAB_CLI_REQUEST_TIMEOUT|$PYTHONUNBUFFERED|$COLUMNS"; echo "$@"'
        r = ReleaseRunner(
            self.account,
            ["ep-env"],
            rec,
            timeout=7.0,
            command_builder=lambda a, t, p: ["/bin/sh", "-c", cmd, "sh", "arg1", "arg2"],
        )
        r.run()
        logs = [e.message for e in rec.snapshot() if e.kind == "log"]
        self.assertTrue(any(m == "ENV:0|7.0|1|200" for m in logs), logs)
        self.assertIn("arg1 arg2", logs)

    def test_emit_callback_exception_does_not_crash(self):
        calls = {"n": 0}

        def bad_emit(ev):
            calls["n"] += 1
            raise RuntimeError("boom")

        r = ReleaseRunner(
            self.account,
            ["ep-1"],
            bad_emit,
            command_builder=lambda a, t, p: ["/bin/sh", "-c", f"echo '{TERMINATED_LINE}'"],
        )
        r.run()  # 不应抛异常
        self.assertGreater(calls["n"], 0)
        self.assertFalse(r.is_running)

    def test_empty_targets_just_finishes(self):
        rec = Recorder()
        r = ReleaseRunner(self.account, [], rec)
        r.run()
        self.assertEqual(rec.kinds(), ["finished"])
        fin = rec.snapshot()[0]
        self.assertEqual((fin.ok, fin.failed), (0, 0))
        self.assertEqual(fin.message, "释放结束：成功 0 个，失败 0 个")


class ReleaseRunnerFailureTest(_Base):
    def test_traceback_exit_is_failure(self):
        rec = Recorder()
        script = self.write_script(
            "boom.sh",
            "echo 'Traceback (most recent call last):'\necho '  File x.py, line 1'\n"
            "echo 'RuntimeError: unassign failed'\nexit 1",
        )
        r = ReleaseRunner(
            self.account,
            ["ep-bad"],
            rec,
            command_builder=lambda a, t, p: ["/bin/sh", script],
        )
        r.run()
        fail = rec.wait_for(lambda e: e.kind == "fail", timeout=1.0)
        self.assertIsNotNone(fail, rec.snapshot())
        self.assertIn("释放会话失败", fail.message)
        self.assertIn("RuntimeError: unassign failed", fail.message)
        fin = rec.wait_for(lambda e: e.kind == "finished", timeout=1.0)
        self.assertEqual((fin.ok, fin.failed), (0, 1))
        self.assertNotIn("done", rec.kinds())

    def test_nonzero_exit_without_traceback_is_failure(self):
        rec = Recorder()
        r = ReleaseRunner(
            self.account,
            ["ep-bad"],
            rec,
            command_builder=lambda a, t, p: ["/bin/sh", "-c", "echo 'HTTP 500 from backend'; exit 2"],
        )
        r.run()
        fail = rec.wait_for(lambda e: e.kind == "fail", timeout=1.0)
        self.assertIsNotNone(fail, rec.snapshot())
        self.assertIn("HTTP 500 from backend", fail.message)
        self.assertEqual((rec.snapshot()[-1].ok, rec.snapshot()[-1].failed), (0, 1))

    def test_launch_error_is_failure(self):
        rec = Recorder()
        r = ReleaseRunner(
            self.account,
            ["ep-1"],
            rec,
            command_builder=lambda a, t, p: ["/nonexistent/binary-xyz"],
        )
        r.run()
        fail = rec.wait_for(lambda e: e.kind == "fail", timeout=1.0)
        self.assertIsNotNone(fail, rec.snapshot())
        self.assertIn("无法启动子进程", fail.message)
        self.assertIn("FileNotFoundError", fail.message)
        self.assertEqual((rec.snapshot()[-1].ok, rec.snapshot()[-1].failed), (0, 1))

    def test_builder_exception_is_failure(self):
        rec = Recorder()

        def bad_builder(a, t, p):
            raise ValueError("bad command")

        r = ReleaseRunner(self.account, ["ep-1"], rec, command_builder=bad_builder)
        r.run()
        fail = rec.wait_for(lambda e: e.kind == "fail", timeout=1.0)
        self.assertIsNotNone(fail, rec.snapshot())
        self.assertIn("构造命令失败", fail.message)
        self.assertIn("ValueError: bad command", fail.message)

    def test_timeout_aborts_target(self):
        rec = Recorder()
        r = ReleaseRunner(
            self.account,
            ["ep-slow"],
            rec,
            timeout=0.3,
            command_builder=lambda a, t, p: ["/bin/sh", "-c", "sleep 30"],
        )
        started = time.monotonic()
        r.start()
        fail = rec.wait_for(lambda e: e.kind == "fail", timeout=4.0)
        self.assertIsNotNone(fail, rec.snapshot())
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 4.0)
        self.assertIn("超时", fail.message)
        self.assertTrue(wait_until(lambda: not r.is_running, timeout=1.0))
        fin = rec.wait_for(lambda e: e.kind == "finished", timeout=1.0)
        self.assertEqual((fin.ok, fin.failed), (0, 1))
        self.assertNotIn("done", rec.kinds())

    def test_one_failure_does_not_stop_remaining_targets(self):
        rec = Recorder()
        script = self.write_script(
            "mixed.sh",
            'if [ "$1" = "ep-bad" ]; then echo "bad things"; exit 1; fi\necho "' + TERMINATED_LINE + '"',
        )
        r = ReleaseRunner(
            self.account,
            ["ep-bad", "ep-good"],
            rec,
            command_builder=lambda a, t, p: ["/bin/sh", script, t],
        )
        r.run()
        done = [e for e in rec.snapshot() if e.kind == "done"]
        self.assertEqual([e.target for e in done], ["ep-good"])
        fin = rec.snapshot()[-1]
        self.assertEqual(fin.kind, "finished")
        self.assertEqual((fin.ok, fin.failed), (1, 1))


class ReleaseRunnerStopTest(_Base):
    def test_stop_kills_sleep_within_one_second(self):
        rec = Recorder()
        marker = os.path.join(self.tmp.name, "started")
        r = ReleaseRunner(
            self.account,
            ["ep-sleep"],
            rec,
            command_builder=lambda a, t, p: [
                "/bin/sh",
                "-c",
                f'touch "{marker}"; sleep 60',
            ],
        )
        r.start()
        self.assertTrue(wait_until(lambda: os.path.exists(marker), timeout=3.0))
        t0 = time.monotonic()
        r.stop()
        self.assertTrue(wait_until(lambda: not r.is_running, timeout=1.0))
        self.assertLess(time.monotonic() - t0, 1.0)
        stopped = rec.wait_for(lambda e: e.kind == "stopped", timeout=1.0)
        self.assertIsNotNone(stopped, rec.snapshot())
        self.assertEqual(stopped.target, "ep-sleep")
        self.assertNotIn("done", rec.kinds())
        self.assertNotIn("finished", rec.kinds())
        # 可重复调用
        r.stop()
        r.stop()

    def test_stop_between_targets(self):
        rec = Recorder()
        marker = os.path.join(self.tmp.name, "second")
        script = self.write_script(
            "two.sh",
            f'if [ "$1" = "ep-1" ]; then echo "{TERMINATED_LINE}"; exit 0; fi\n'
            f'touch "{marker}"; sleep 60',
        )
        r = ReleaseRunner(
            self.account,
            ["ep-1", "ep-2"],
            rec,
            command_builder=lambda a, t, p: ["/bin/sh", script, t],
        )
        r.start()
        first = rec.wait_for(lambda e: e.kind == "done", timeout=3.0)
        self.assertIsNotNone(first, rec.snapshot())
        self.assertEqual(first.target, "ep-1")
        self.assertTrue(wait_until(lambda: os.path.exists(marker), timeout=3.0))
        r.stop()
        self.assertTrue(wait_until(lambda: not r.is_running, timeout=1.0))
        evs = rec.snapshot()
        done = [e for e in evs if e.kind == "done"]
        self.assertEqual([e.target for e in done], ["ep-1"])
        stopped = [e for e in evs if e.kind == "stopped"]
        self.assertEqual(len(stopped), 1, evs)
        self.assertEqual(stopped[0].target, "ep-2")
        self.assertNotIn("finished", rec.kinds())


class ReleaseRunnerRedactionTest(_Base):
    def test_tokens_are_redacted_in_logs_and_final_message(self):
        rec = Recorder()
        body = (
            "echo 'access_token=ya29.FAKE_ACCESS_SECRET_1234567890 ...'\n"
            "echo 'refresh 1//FAKE_REFRESH_SECRET_1234567890 done'\n"
            "echo 'Authorization: Bearer FAKE_BEARER_SECRET_1234567890'\n"
            "echo 'url?token=FAKE_QUERY_SECRET&x=1'\n"
            "echo 'token=FAKE_PLAIN_SECRET'\n"
            "echo 'access_token: FAKE_COLON_SECRET'\n"
            "exit 1"
        )
        r = ReleaseRunner(
            self.account,
            ["ep-1"],
            rec,
            command_builder=lambda a, t, p: ["/bin/sh", "-c", body],
        )
        r.run()
        for ev in rec.snapshot():
            for secret in (
                "FAKE_ACCESS_SECRET",
                "FAKE_REFRESH_SECRET",
                "FAKE_BEARER_SECRET",
                "FAKE_QUERY_SECRET",
                "FAKE_PLAIN_SECRET",
                "FAKE_COLON_SECRET",
            ):
                self.assertNotIn(secret, ev.message, (secret, ev))
        logs = [e.message for e in rec.snapshot() if e.kind == "log"]
        joined = "\n".join(logs)
        self.assertIn("***", joined)
        self.assertIn("access_token=***", joined)
        self.assertIn("Bearer ***", joined)
        self.assertIn("token=***", joined)

    def test_target_with_token_is_redacted_in_events(self):
        rec = Recorder()
        r = ReleaseRunner(
            self.account,
            ["https://x/y?token=FAKE_TARGET_SECRET"],
            rec,
            command_builder=lambda a, t, p: ["/bin/sh", "-c", f"echo '{TERMINATED_LINE}'"],
        )
        r.run()
        # target 保留原样（GUI 用它和 session endpoint 做匹配），但任何展示给用户的
        # message 都必须脱敏；target 不直接进日志或事件表格。
        for ev in rec.snapshot():
            self.assertNotIn("FAKE_TARGET_SECRET", ev.message, ev)
        start = rec.wait_for(lambda e: e.kind == "start", timeout=1.0)
        self.assertIn("token=***", start.message)
        self.assertNotIn("FAKE_TARGET_SECRET", start.message)

    def test_long_line_is_truncated(self):
        rec = Recorder()
        body = "printf 'x%.0s' $(seq 1 3000); echo; exit 1"
        r = ReleaseRunner(
            self.account,
            ["ep-1"],
            rec,
            command_builder=lambda a, t, p: ["/bin/sh", "-c", body],
        )
        r.run()
        logs = [e.message for e in rec.snapshot() if e.kind == "log"]
        self.assertTrue(logs)
        for m in logs:
            self.assertLessEqual(len(m), 2000, len(m))
        fail = [e for e in rec.snapshot() if e.kind == "fail"][0]
        self.assertLessEqual(len(fail.message), 200)


# ---------------------------------------------------------------------------
# GUI 释放逻辑（不开窗口，用假对象 / 假控件）
# ---------------------------------------------------------------------------
class FakeButton:
    def __init__(self):
        self.states = []

    def state(self, spec):
        self.states.append(list(spec))

    @property
    def disabled(self):
        if not self.states:
            return None
        last = self.states[-1]
        if "disabled" in last:
            return True
        if "!disabled" in last:
            return False
        return None


class FakeRoot:
    def __init__(self):
        self.after_calls = []

    def after(self, ms, fn):
        self.after_calls.append((ms, fn))
        return f"job-{len(self.after_calls)}"


class FakeReleaseRunner:
    instances = []

    def __init__(self, account, targets, emit, timeout=None, **kwargs):
        self.account = account
        self.targets = list(targets)
        self.emit = emit
        self.timeout = timeout
        self.started = False
        self.stop_called = 0
        self.running = False
        FakeReleaseRunner.instances.append(self)

    def start(self):
        self.started = True
        self.running = True

    def stop(self):
        self.stop_called += 1
        self.running = False

    @property
    def is_running(self):
        return self.running


class FakeRunnerView:
    def __init__(self, running=True):
        self.running = running

    def is_running(self):
        return self.running


class FakeApp:
    """借用 ColabMonitorApp 的释放相关方法，但只带极简属性与假控件。"""

    _release_targets = gui.ColabMonitorApp._release_targets
    _release_running = gui.ColabMonitorApp._release_running
    _mark_released_locally = gui.ColabMonitorApp._mark_released_locally
    _mark_grab_released = gui.ColabMonitorApp._mark_grab_released
    _handle_release_event = gui.ColabMonitorApp._handle_release_event
    _update_action_buttons = gui.ColabMonitorApp._update_action_buttons
    _on_release_clicked = gui.ColabMonitorApp._on_release_clicked

    def __init__(self):
        self._closing = False
        self._selected_id = "acct1"
        self._releasing = {}
        self.grabbers = {}
        self.grab_states = {"acct1": {"state": "ready", "kind": "", "accel": "T4"}}
        self.configs = {"acct1": AccountConfig(id="acct1", accelerator="T4", session_name="grab")}
        self.accounts = [types.SimpleNamespace(id="acct1", label="账号1")]
        self._accounts_by_id = {"acct1": self.accounts[0]}
        self.statuses = {}
        self.logs = []
        self.rows = []
        self.detail_updates = 0
        self.summary_updates = 0
        self.start_btn = FakeButton()
        self.stop_btn = FakeButton()
        self.release_btn = FakeButton()
        self.batch_start_btn = FakeButton()
        self.batch_stop_btn = FakeButton()
        self.root = FakeRoot()
        self._ready_refresh_after_ids = []
        self.after_ready_calls = 0
        self.queue = []

    def _log(self, message, level="info", ts=None):
        self.logs.append((level, message))

    def _update_row(self, aid):
        self.rows.append(aid)

    def _update_detail(self):
        self.detail_updates += 1

    def _update_summary(self):
        self.summary_updates += 1

    def _grabber_running(self, aid):
        return False

    def queue_release_event(self, ev):
        self.queue.append(ev)

    def _refresh_after_ready(self):
        self.after_ready_calls += 1


def make_status(sessions=None, **overrides):
    base = dict(
        account_id="acct1",
        ok=True,
        email="a@example.com",
        assignments_count=None,
        sessions=list(sessions or []),
    )
    base.update(overrides)
    return AccountStatus(**base)


def make_session(ep, accel="T4"):
    return SessionInfo(
        accelerator=accel,
        endpoint=ep,
        variant="VARIANT_GPU",
        machine_shape="MACHINE_SHAPE_STANDARD",
    )


class GuiReleaseLogicTest(unittest.TestCase):
    def setUp(self):
        FakeReleaseRunner.instances = []
        self.app = FakeApp()

    def test_targets_prefer_session_endpoints(self):
        self.app.statuses["acct1"] = make_status(
            [make_session("ep-1"), make_session("ep-2"), make_session("ep-1")]
        )
        self.assertEqual(self.app._release_targets("acct1"), ["ep-1", "ep-2"])

    def test_targets_fall_back_to_session_name_when_ready(self):
        self.app.statuses["acct1"] = make_status([])
        self.app.grab_states["acct1"] = {"state": "ready", "kind": "", "accel": "T4"}
        self.assertEqual(self.app._release_targets("acct1"), ["grab"])

    def test_no_targets_when_nothing_running(self):
        self.app.statuses["acct1"] = make_status([])
        self.app.grab_states["acct1"] = {"state": "idle", "kind": "", "accel": ""}
        self.assertEqual(self.app._release_targets("acct1"), [])
        self.assertEqual(self.app._release_targets("unknown"), [])

    def test_targets_fall_back_to_assignments_count(self):
        self.app.statuses["acct1"] = make_status([], assignments_count=2)
        self.app.grab_states["acct1"] = {"state": "idle", "kind": "", "accel": ""}
        self.assertEqual(self.app._release_targets("acct1"), ["grab"])

    def test_targets_empty_for_failed_status(self):
        self.app.statuses["acct1"] = make_status([make_session("ep-1")], ok=False, error="x")
        self.app.grab_states["acct1"] = {"state": "failed", "kind": "超时", "accel": "T4"}
        self.assertEqual(self.app._release_targets("acct1"), [])

    def test_click_starts_runner_and_disables_buttons(self):
        self.app.statuses["acct1"] = make_status([make_session("ep-1")])
        orig = gui.ReleaseRunner
        gui.ReleaseRunner = FakeReleaseRunner
        try:
            self.app._on_release_clicked()
        finally:
            gui.ReleaseRunner = orig
        self.assertEqual(len(FakeReleaseRunner.instances), 1)
        inst = FakeReleaseRunner.instances[0]
        self.assertTrue(inst.started)
        self.assertEqual(inst.targets, ["ep-1"])
        self.assertIs(self.app._releasing["acct1"], inst)
        self.assertEqual(self.app.logs[-1][0], "attempt")
        self.assertIn("开始释放", self.app.logs[-1][1])
        self.assertTrue(self.app.release_btn.disabled)
        self.assertTrue(self.app.start_btn.disabled)

    def test_click_twice_while_releasing_ignored(self):
        self.app.statuses["acct1"] = make_status([make_session("ep-1")])
        self.app._releasing["acct1"] = FakeRunnerView(running=True)
        orig = gui.ReleaseRunner
        gui.ReleaseRunner = FakeReleaseRunner
        try:
            self.app._on_release_clicked()
        finally:
            gui.ReleaseRunner = orig
        self.assertEqual(FakeReleaseRunner.instances, [])

    def test_click_with_no_targets_does_nothing(self):
        self.app.statuses["acct1"] = make_status([])
        self.app.grab_states["acct1"] = {"state": "idle", "kind": "", "accel": ""}
        orig = gui.ReleaseRunner
        gui.ReleaseRunner = FakeReleaseRunner
        try:
            self.app._on_release_clicked()
        finally:
            gui.ReleaseRunner = orig
        self.assertEqual(FakeReleaseRunner.instances, [])
        self.assertTrue(any("没有可释放" in m for _, m in self.app.logs))

    def test_start_grab_blocked_while_releasing(self):
        self.app._releasing["acct1"] = FakeRunnerView(running=True)
        # _start_grab 在检查 _releasing 后直接返回 False，不需要其它属性
        self.assertFalse(gui.ColabMonitorApp._start_grab(self.app, "acct1"))

    def test_done_event_removes_session_and_marks_released(self):
        st = make_status(
            [make_session("ep-1"), make_session("ep-2")], assignments_count=2
        )
        self.app.statuses["acct1"] = st
        ev = ReleaseEvent(
            time=time.time(),
            account_id="acct1",
            kind="done",
            message="已释放会话：ep-1（效果等同 colab stop）",
            target="ep-1",
        )
        self.app._handle_release_event(ev)
        st2 = self.app.statuses["acct1"]
        self.assertEqual([s.endpoint for s in st2.sessions], ["ep-2"])
        self.assertEqual(st2.assignments_count, 1)
        # done 阶段还没 finished：grab 状态保持 ready，避免中途失败后状态错乱
        self.assertEqual(self.app.grab_states["acct1"]["state"], "ready")
        self.assertEqual(self.app.logs[-1][0], "ready")
        self.assertIn("已释放会话", self.app.logs[-1][1])

    def test_done_last_session_sets_count_zero(self):
        self.app.statuses["acct1"] = make_status([make_session("ep-1")], assignments_count=1)
        self.app._mark_released_locally("acct1", "ep-1")
        st = self.app.statuses["acct1"]
        self.assertEqual(st.sessions, [])
        self.assertEqual(st.assignments_count, 0)

    def test_done_for_unknown_endpoint_keeps_sessions(self):
        self.app.statuses["acct1"] = make_status([make_session("ep-1")], assignments_count=None)
        self.app._mark_released_locally("acct1", "grab")
        st = self.app.statuses["acct1"]
        self.assertEqual([s.endpoint for s in st.sessions], ["ep-1"])
        self.assertIsNone(st.assignments_count)

    def test_finished_all_ok_marks_released_and_schedules_refresh(self):
        self.app.statuses["acct1"] = make_status([make_session("ep-1")])
        self.app._releasing["acct1"] = FakeRunnerView(running=False)
        self.app._handle_release_event(
            ReleaseEvent(
                time=time.time(),
                account_id="acct1",
                kind="finished",
                message="释放结束：成功 1 个，失败 0 个",
                ok=1,
                failed=0,
            )
        )
        self.assertNotIn("acct1", self.app._releasing)
        self.assertEqual(self.app.grab_states["acct1"]["state"], "released")
        self.assertEqual(self.app.logs[-1][0], "ready")
        self.assertEqual(len(self.app.root.after_calls), 1)
        self.assertEqual(self.app.root.after_calls[0][0], gui.READY_REFRESH_DELAY_MS)
        self.assertEqual(len(self.app._ready_refresh_after_ids), 1)

    def test_finished_with_failure_keeps_ready_and_logs_error(self):
        self.app.statuses["acct1"] = make_status([make_session("ep-1")])
        self.app._releasing["acct1"] = FakeRunnerView(running=False)
        self.app._handle_release_event(
            ReleaseEvent(
                time=time.time(),
                account_id="acct1",
                kind="finished",
                message="释放结束：成功 0 个，失败 1 个",
                ok=0,
                failed=1,
            )
        )
        self.assertNotIn("acct1", self.app._releasing)
        self.assertEqual(self.app.grab_states["acct1"]["state"], "ready")
        self.assertEqual(self.app.logs[-1][0], "error")
        self.assertEqual(self.app.root.after_calls, [])
        self.assertEqual([s.endpoint for s in self.app.statuses["acct1"].sessions], ["ep-1"])

    def test_partial_success_keeps_ready_until_all_released(self):
        self.app.statuses["acct1"] = make_status([make_session("ep-1"), make_session("ep-2")])
        self.app._handle_release_event(
            ReleaseEvent(
                time=time.time(), account_id="acct1", kind="finished",
                message="释放结束：成功 1 个，失败 1 个", ok=1, failed=1,
            )
        )
        self.assertEqual(self.app.grab_states["acct1"]["state"], "ready")
        self.assertEqual(self.app.logs[-1][0], "muted")

    def test_stopped_event_clears_releasing(self):
        self.app._releasing["acct1"] = FakeRunnerView(running=False)
        self.app._handle_release_event(
            ReleaseEvent(
                time=time.time(), account_id="acct1", kind="stopped",
                message="已停止（子进程已中止）", target="ep-1",
            )
        )
        self.assertNotIn("acct1", self.app._releasing)
        self.assertEqual(self.app.logs[-1][0], "stopped")

    def test_log_event_uses_muted_level(self):
        self.app._handle_release_event(
            ReleaseEvent(
                time=time.time(), account_id="acct1", kind="log",
                message="[colab] Stopping session 'ep-1'...", target="ep-1",
            )
        )
        self.assertEqual(self.app.logs[-1], ("muted", "账号1 · [colab] Stopping session 'ep-1'..."))
        self.assertEqual(self.app.root.after_calls, [])

    def test_event_message_with_token_is_redacted_before_log(self):
        self.app._handle_release_event(
            ReleaseEvent(
                time=time.time(), account_id="acct1", kind="log",
                message="access_token=ya29.FAKE_SECRET_VALUE_1234567890",
            )
        )
        _, msg = self.app.logs[-1]
        self.assertNotIn("FAKE_SECRET_VALUE", msg)

    def test_unknown_account_event_ignored(self):
        self.app._handle_release_event(
            ReleaseEvent(
                time=time.time(), account_id="nope", kind="done", message="x", target="ep"
            )
        )
        self.assertEqual(self.app.logs, [])

    def test_update_action_buttons_release_enabled_only_with_targets(self):
        self.app.statuses["acct1"] = make_status([make_session("ep-1")])
        self.app._update_action_buttons()
        self.assertFalse(self.app.release_btn.disabled)
        self.assertFalse(self.app.start_btn.disabled)
        self.assertTrue(self.app.stop_btn.disabled)
        # 释放中：释放与开始都禁用
        self.app._releasing["acct1"] = FakeRunnerView(running=True)
        self.app._update_action_buttons()
        self.assertTrue(self.app.release_btn.disabled)
        self.assertTrue(self.app.start_btn.disabled)

    def test_update_action_buttons_no_sessions_disables_release(self):
        self.app.statuses["acct1"] = make_status([])
        self.app.grab_states["acct1"] = {"state": "idle", "kind": "", "accel": ""}
        self.app._update_action_buttons()
        self.assertTrue(self.app.release_btn.disabled)

    def test_batch_start_skipped_for_releasing_account(self):
        self.app._releasing["acct1"] = FakeRunnerView(running=True)
        self.app.statuses["acct1"] = make_status([make_session("ep-1")])
        self.app._update_action_buttons()
        self.assertTrue(self.app.batch_start_btn.disabled)

    def test_grab_cell_for_released_state(self):
        app = types.SimpleNamespace(
            grab_states={"acct1": {"state": "released", "kind": "", "accel": "T4"}},
            configs={},
        )
        text, tag = gui.ColabMonitorApp._grab_cell(app, "acct1")
        self.assertIn("已释放", text)
        self.assertIn("T4", text)
        self.assertEqual(tag, "g_stopped")

    def test_utf8_source_has_release_btn_text(self):
        with open(gui.__file__, encoding="utf-8") as f:
            src = f.read()
        self.assertIn("🧹 释放会话", src)
        self.assertIn("self.release_btn.state(", src)


if __name__ == "__main__":
    unittest.main()
