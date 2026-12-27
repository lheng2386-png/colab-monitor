"""tests.test_login — LoginSession 单元测试。

全部用 mock 的 subprocess.Popen / 假进程 + 假流，绝不运行真实 colab 命令，
绝不访问网络 / keychain，也绝不使用真实 token / 授权码（只用明显伪造的短串）。
"""

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import login  # noqa: E402
from accounts import Account  # noqa: E402
from login import LoginSession  # noqa: E402

FAKE_URL = (
    "https://accounts.google.com/o/oauth2/auth?response_type=code"
    "&client_id=FAKE_CLIENT_ID.apps.googleusercontent.com"
    "&redirect_uri=https%3A%2F%2Fsdk.cloud.google.com%2Fapplicationdefaultauthcode.html"
    "&scope=openid&state=FAKE_STATE_123&prompt=consent&token_usage=remote"
)
FAKE_TOKEN = "ya29.FAKE_TOKEN_FOR_TEST"
FAKE_CODE = "FAKE-CODE-123"


def make_account():
    return Account(
        id="acct1",
        keyring_user="oauth_token",
        label="账号1",
        config_path="/tmp/fake_bondep_sessions.json",
        wrapper=None,
    )


class FakeStream:
    """线程安全的假 stdout/stderr：支持 read(1) 逐字符读取与按需 EOF。"""

    def __init__(self):
        self._cond = threading.Condition()
        self._buf = []
        self._eof = False
        self.closed = False
        self.written = []
        self.flushed = 0

    def write(self, text: str) -> int:
        with self._cond:
            self.written.append(text)
        return len(text)

    def flush(self) -> None:
        with self._cond:
            self.flushed += 1

    def feed(self, text: str) -> None:
        with self._cond:
            self._buf.extend(list(text))
            self._cond.notify_all()

    def eof(self) -> None:
        with self._cond:
            self._eof = True
            self._cond.notify_all()

    def read(self, size: int = 1) -> str:
        with self._cond:
            while not self._buf and not self._eof and not self.closed:
                self._cond.wait(0.5)
            if self.closed or (not self._buf and self._eof):
                return ""
            take = size if size > 0 else len(self._buf)
            out = "".join(self._buf[:take])
            del self._buf[:take]
            return out

    def close(self) -> None:
        with self._cond:
            self.closed = True
            self._cond.notify_all()

    def __iter__(self):
        return iter(())


class FakeProc:
    """假子进程：记录 stdin 写入，支持 poll/wait/terminate/kill 与 EOF 模拟。"""

    def __init__(self):
        self.stdin = FakeStream()
        self.stdout = FakeStream()
        self.stderr = FakeStream()
        self.pid = 424242
        self.returncode = None
        self.terminated = threading.Event()
        self.killed = threading.Event()
        self._finished = threading.Event()
        self._lock = threading.Lock()

    @property
    def stdin_writes(self):
        return list(self.stdin.written)

    def finish(self, returncode: int = 0) -> None:
        with self._lock:
            self.returncode = returncode
        self.stdout.eof()
        self.stderr.eof()
        self._finished.set()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if not self._finished.wait(timeout):
            raise subprocess.TimeoutExpired("fake", timeout or 0)
        return self.returncode

    def terminate(self):
        self.terminated.set()
        self._kill(-15)

    def kill(self):
        self.killed.set()
        self._kill(-9)

    def _kill(self, rc):
        with self._lock:
            if self.returncode is None:
                self.returncode = rc
        self.stdout.eof()
        self.stderr.eof()
        self._finished.set()


class Recorder:
    """线程安全的事件收集器：on_event(kind, text)。"""

    def __init__(self):
        self._cond = threading.Condition()
        self.events = []

    def __call__(self, kind, text):
        with self._cond:
            self.events.append((kind, text))
            self._cond.notify_all()

    def wait_for(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                for k, t in self.events:
                    if predicate(k, t):
                        return (k, t)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(remaining)

    def kinds(self):
        with self._cond:
            return [k for k, _ in self.events]

    def texts(self):
        with self._cond:
            return [t for _, t in self.events]

    def snapshot(self):
        with self._cond:
            return list(self.events)


def fake_killpg(proc, calls):
    """替代 os.killpg：记录信号，并按需把假进程结束掉（模拟进程组被信号终止）。"""

    def _killpg(pid, sig):
        calls.append((pid, sig))
        if proc is None:
            return
        if sig == 15:
            proc.terminated.set()
            proc._kill(-15)
        else:
            proc.killed.set()
            proc._kill(-9)

    return _killpg


class LauncherConstantsTest(unittest.TestCase):
    def test_default_python_exec_constant(self):
        self.assertTrue(login.DEFAULT_PYTHON_EXEC.endswith("python3.12"))
        self.assertTrue(os.path.isabs(login.DEFAULT_PYTHON_EXEC))

    def test_env_override_python_exec(self):
        with mock.patch.dict(
            os.environ, {"COLAB_MONITOR_PYTHON": "/custom/python3.12"}
        ):
            self.assertEqual(login._default_python_exec(), "/custom/python3.12")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                login._default_python_exec(), login.DEFAULT_PYTHON_EXEC
            )

    def test_build_argv(self):
        acct = make_account()
        argv = login._build_argv(acct, "/custom/python")
        self.assertEqual(argv[0], "/custom/python")
        self.assertEqual(argv[1], "-c")
        self.assertEqual(argv[2], login.LOGIN_LAUNCHER)
        self.assertEqual(argv[3], "oauth_token")
        self.assertEqual(argv[4], acct.config_path)

    def test_launcher_source_contains_required_steps(self):
        src = login.LOGIN_LAUNCHER
        compile(src, "<LOGIN_LAUNCHER>", "exec")  # 语法有效
        for needle in (
            "colab_cli.auth",
            "A.KEYRING_USERNAME",
            "A.LEGACY_TOKEN_PATH",
            "_get_token_from_keyring",
            "_save_token_to_keyring",
            'sys.argv = ["colab", "--config"',
            '"usage"',
            "colab_cli.cli import main",
        ):
            self.assertIn(needle, src)

    def test_event_kinds_tuple(self):
        for k in ("url", "prompt", "log", "info", "stopped", "done"):
            self.assertIn(k, login.EVENT_KINDS)


class RedactTest(unittest.TestCase):
    def test_redact_masks_tokens(self):
        self.assertNotIn(FAKE_TOKEN, login.redact(f"got {FAKE_TOKEN} ok"))
        out = login.redact("Authorization: Bearer FAKE_BEARER_VALUE_123")
        self.assertNotIn("FAKE_BEARER_VALUE_123", out)
        out = login.redact("refresh_token=1//FAKE_REFRESH_TOKEN_VALUE")
        self.assertNotIn("FAKE_REFRESH_TOKEN_VALUE", out)
        out = login.redact("access_token: FAKE_ACCESS_VALUE")
        self.assertNotIn("FAKE_ACCESS_VALUE", out)

    def test_redact_masks_authorization_code_shapes(self):
        out = login.redact("code=4/0FAKEfakeFAKEfakeFAKEfake123&x=1")
        self.assertNotIn("4/0FAKEfakeFAKEfakeFAKEfake123", out)
        out = login.redact("paste: 4/0FAKEfakeFAKEfakeFAKEfake123")
        self.assertNotIn("4/0FAKEfakeFAKEfakeFAKEfake123", out)

    def test_redact_preserves_oauth_url(self):
        self.assertEqual(login.redact(FAKE_URL), FAKE_URL)

    def test_redact_empty(self):
        self.assertEqual(login.redact(""), "")
        self.assertEqual(login.redact(None), "")


class LoginSessionBase(unittest.TestCase):
    def setUp(self):
        self.account = make_account()
        self.proc = FakeProc()
        self.rec = Recorder()
        self.killpg_calls = []
        self.popen_calls = []

        def _popen(argv, **kwargs):
            self.popen_calls.append((argv, kwargs))
            return self.proc

        p1 = mock.patch("login.subprocess.Popen", side_effect=_popen)
        p2 = mock.patch(
            "login.os.killpg", side_effect=fake_killpg(self.proc, self.killpg_calls)
        )
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)
        p1.start()
        p2.start()

    def make_session(self, account=None):
        return LoginSession(account or self.account, on_event=self.rec)

    def finish_all(self, s, timeout=3.0):
        try:
            if s is not None and s.is_running:
                s.cancel()
        except Exception:
            pass


class LoginSessionBasicsTest(LoginSessionBase):
    def test_popen_invocation_params(self):
        s = self.make_session()
        self.assertTrue(s.start())
        self.assertEqual(len(self.popen_calls), 1)
        argv, kwargs = self.popen_calls[0]
        self.assertEqual(argv[0], login.DEFAULT_PYTHON_EXEC)
        self.assertEqual(argv[1], "-c")
        self.assertEqual(argv[2], login.LOGIN_LAUNCHER)
        self.assertEqual(argv[3], "oauth_token")
        self.assertEqual(argv[4], self.account.config_path)
        self.assertTrue(kwargs["start_new_session"])
        self.assertEqual(kwargs["bufsize"], 1)
        self.assertTrue(kwargs["text"])
        self.assertEqual(kwargs["env"]["PYTHONUNBUFFERED"], "1")
        self.assertIs(kwargs["stdin"], subprocess.PIPE)
        self.assertIs(kwargs["stdout"], subprocess.PIPE)
        self.assertIs(kwargs["stderr"], subprocess.PIPE)
        self.assertTrue(s.is_running)
        self.proc.finish(0)
        self.assertIsNotNone(self.rec.wait_for(lambda k, t: k == "done"))

    def test_python_exec_override(self):
        s = LoginSession(
            self.account, python_exec="/custom/py", on_event=self.rec
        )
        s.start()
        self.assertEqual(self.popen_calls[0][0][0], "/custom/py")
        self.proc.finish(0)

    def test_start_failure_emits_done_not_ok(self):
        with mock.patch(
            "login.subprocess.Popen", side_effect=OSError("no such file")
        ):
            s = self.make_session()
            self.assertFalse(s.start())
        ev = self.rec.wait_for(lambda k, t: k == "done")
        self.assertIsNotNone(ev)
        self.assertFalse(s.ok)
        self.assertFalse(s.is_running)

    def test_event_callback_exception_is_swallowed(self):
        def bad(kind, text):
            raise RuntimeError("gui closed")

        s = LoginSession(self.account, on_event=bad)
        self.assertTrue(s.start())
        self.proc.stdout.feed("hello\n")
        self.proc.stderr.feed("Traceback (most recent call last):\n")
        self.proc.finish(1)
        deadline = time.monotonic() + 3.0
        while s.is_running and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(s.is_running)
        self.assertFalse(s.ok)


class LoginSessionFlowTest(LoginSessionBase):
    def test_url_event_and_property(self):
        s = self.make_session()
        s.start()
        self.proc.stderr.feed(
            "\nTo authorize colab-cli, visit this URL in any browser:\n\n"
        )
        self.proc.stderr.feed("  " + FAKE_URL + "\n")
        ev = self.rec.wait_for(lambda k, t: k == "url")
        self.assertIsNotNone(ev)
        self.assertEqual(ev[1], FAKE_URL)
        self.assertEqual(s.url, FAKE_URL)
        self.proc.finish(1)
        self.rec.wait_for(lambda k, t: k == "done")

    def test_prompt_event_and_saw_prompt(self):
        s = self.make_session()
        s.start()
        self.proc.stderr.feed(
            "After approving, Google will display an authorization code.\n"
        )
        ev = self.rec.wait_for(lambda k, t: k == "prompt")
        self.assertIsNotNone(ev)
        self.assertTrue(s.saw_prompt)
        # 同一个 prompt 只发一次
        self.proc.stderr.feed("authorization code again\n")
        self.proc.finish(1)
        self.rec.wait_for(lambda k, t: k == "done")
        self.assertEqual(self.rec.kinds().count("prompt"), 1)

    def test_prompt_without_newline_is_detected(self):
        s = self.make_session()
        s.start()
        self.proc.stderr.feed("Enter the authorization code: ")
        ev = self.rec.wait_for(lambda k, t: k == "prompt")
        self.assertIsNotNone(ev)
        self.assertTrue(s.saw_prompt)
        self.finish_all(s)
        self.rec.wait_for(lambda k, t: k == "stopped")

    def test_submit_code_writes_stdin_and_never_leaks_code(self):
        s = self.make_session()
        s.start()
        self.proc.stderr.feed("Enter the authorization code: ")
        self.rec.wait_for(lambda k, t: k == "prompt")
        self.assertTrue(s.submit_code(f"  {FAKE_CODE}  \n"))
        # 写入恰好是 strip 后的授权码 + 换行
        self.assertEqual(self.proc.stdin_writes, [FAKE_CODE + "\n"])
        info = self.rec.wait_for(lambda k, t: k == "info")
        self.assertIsNotNone(info)
        self.assertIn("已提交授权码", info[1])
        # 子进程若回显授权码，也必须被抹掉
        self.proc.stderr.feed(f"Echo: {FAKE_CODE}\n")
        self.proc.stdout.feed(f"code={FAKE_CODE}\n")
        self.proc.finish(0)
        self.rec.wait_for(lambda k, t: k == "done")
        for _, text in self.rec.snapshot():
            self.assertNotIn(FAKE_CODE, text)

    def test_submit_code_rejects_empty_and_when_not_running(self):
        s = self.make_session()
        self.assertFalse(s.submit_code(FAKE_CODE))
        s.start()
        self.assertFalse(s.submit_code(""))
        self.assertFalse(s.submit_code("   \n"))
        self.assertEqual(self.proc.stdin_writes, [])
        self.proc.finish(0)
        self.rec.wait_for(lambda k, t: k == "done")
        self.assertFalse(s.submit_code(FAKE_CODE))

    def test_log_line_redacts_token(self):
        s = self.make_session()
        s.start()
        self.proc.stderr.feed(f"debug: leaked {FAKE_TOKEN} in output\n")
        ev = self.rec.wait_for(lambda k, t: k == "log")
        self.assertIsNotNone(ev)
        self.assertNotIn(FAKE_TOKEN, ev[1])
        self.assertIn("***", ev[1])
        self.proc.finish(0)
        self.rec.wait_for(lambda k, t: k == "done")

    def test_long_log_line_truncated(self):
        s = self.make_session()
        s.start()
        self.proc.stdout.feed("x" * 5000 + "\n")
        ev = self.rec.wait_for(lambda k, t: k == "log")
        self.assertIsNotNone(ev)
        self.assertLessEqual(len(ev[1]), login._MAX_LOG_LEN)
        self.proc.finish(0)
        self.rec.wait_for(lambda k, t: k == "done")

    def test_success_exit_emits_done_ok(self):
        s = self.make_session()
        s.start()
        self.proc.stdout.feed("Current balance: 100.00 compute units\n")
        self.rec.wait_for(lambda k, t: k == "log")
        self.proc.finish(0)
        ev = self.rec.wait_for(lambda k, t: k == "done")
        self.assertIsNotNone(ev)
        self.assertEqual(ev[1], "登录成功")
        self.assertTrue(s.ok)
        self.assertEqual(s.exit_code, 0)
        self.assertFalse(s.is_running)

    def test_failure_exit_emits_done_not_ok(self):
        s = self.make_session()
        s.start()
        self.proc.stderr.feed("[colab] Warning: failed to fetch compute-unit info\n")
        self.proc.finish(7)
        ev = self.rec.wait_for(lambda k, t: k == "done")
        self.assertIsNotNone(ev)
        self.assertIn("登录失败", ev[1])
        self.assertIn("7", ev[1])
        self.assertFalse(s.ok)
        self.assertEqual(s.exit_code, 7)

    def test_traceback_or_error_with_exit_zero_is_failure(self):
        s = self.make_session()
        s.start()
        self.proc.stderr.feed("Traceback (most recent call last):\n")
        self.proc.finish(0)
        ev = self.rec.wait_for(lambda k, t: k == "done")
        self.assertIsNotNone(ev)
        self.assertFalse(s.ok)
        self.assertNotEqual(ev[1], "登录成功")


class LoginSessionCancelTest(LoginSessionBase):
    def test_cancel_terminates_group_and_emits_stopped(self):
        s = self.make_session()
        s.start()
        self.proc.stderr.feed("Enter the authorization code: ")
        self.rec.wait_for(lambda k, t: k == "prompt")
        s.cancel()
        self.assertTrue(self.proc.terminated.is_set())
        ev = self.rec.wait_for(lambda k, t: k == "stopped")
        self.assertIsNotNone(ev)
        self.assertTrue(self.killpg_calls)
        self.assertEqual(self.killpg_calls[0][0], self.proc.pid)
        self.assertEqual(self.killpg_calls[0][1], 15)
        self.assertFalse(s.is_running)
        # cancelled 后不再发 done 或 prompt
        time.sleep(0.05)
        self.assertNotIn("done", self.rec.kinds())

    def test_cancel_escalates_to_sigkill(self):
        # 假 killpg：SIGTERM 时只记录不结束进程（模拟忽略 SIGTERM），SIGKILL 才结束
        def _stubborn_killpg(pid, sig):
            self.killpg_calls.append((pid, sig))
            if sig == 9:
                self.proc.killed.set()
                self.proc._kill(-9)

        p = mock.patch("login._CANCEL_GRACE", 0.05)
        self.addCleanup(p.start)
        self.addCleanup(p.stop)
        with mock.patch("login.os.killpg", side_effect=_stubborn_killpg):
            s = self.make_session()
            s.start()
            s.cancel()
        self.assertEqual([sig for _, sig in self.killpg_calls], [15, 9])
        self.assertTrue(self.proc.killed.is_set())
        self.rec.wait_for(lambda k, t: k == "stopped")

    def test_cancel_when_not_running_is_noop(self):
        s = self.make_session()
        s.cancel()  # 不应抛异常
        self.assertFalse(s.is_running)
        self.assertEqual(self.rec.kinds(), [])


class LauncherAgainstAuthTest(unittest.TestCase):
    """验证启动器的「强制走远程 OAuth」思路对真实 colab_cli.auth 成立。

    只导入模块、monkeypatch 函数，不启动子进程、不访问 keychain / 网络。
    """

    @unittest.skipUnless(
        os.path.isdir("/Users/Apple/colabcli/lib/python3.12/site-packages/colab_cli"),
        "colab_cli 未安装",
    )
    def test_missing_keyring_and_legacy_token_forces_remote_flow(self):
        site = "/Users/Apple/colabcli/lib/python3.12/site-packages"
        added = site not in sys.path
        if added:
            sys.path.append(site)
        try:
            import colab_cli.auth as A
        except Exception as e:  # pragma: no cover
            self.skipTest(f"无法导入 colab_cli.auth: {type(e).__name__}")
        finally:
            if added and site in sys.path:
                sys.path.remove(site)

        self.assertTrue(hasattr(A, "_get_token_from_keyring"))
        self.assertTrue(hasattr(A, "_save_token_to_keyring"))
        self.assertTrue(hasattr(A, "_run_remote_flow"))
        self.assertTrue(hasattr(A, "KEYRING_USERNAME"))
        self.assertTrue(hasattr(A, "LEGACY_TOKEN_PATH"))

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "oauth_config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"installed": {"client_id": "fake"}}, f)
            legacy = os.path.join(tmp, "token_acct2_legacy_none.json")
            flow_called = queue.Queue()
            saved = queue.Queue()

            class _FakeCreds:
                def to_json(self):
                    return "{}"

            def _fake_flow(_client_config):
                flow_called.put(True)
                return _FakeCreds()

            with mock.patch.object(A, "_get_token_from_keyring", return_value=None), \
                 mock.patch.object(A, "_run_remote_flow", side_effect=_fake_flow), \
                 mock.patch.object(A, "_save_token_to_keyring", side_effect=saved.put), \
                 mock.patch.object(A, "LEGACY_TOKEN_PATH", legacy), \
                 mock.patch.object(A, "KEYRING_USERNAME", "oauth_token_acct2"):
                A._get_google_auth_credentials(cfg_path)

            self.assertTrue(flow_called.get_nowait())
            self.assertTrue(saved.get_nowait())

    @unittest.skipUnless(
        os.path.isdir("/Users/Apple/colabcli/lib/python3.12/site-packages/colab_cli"),
        "colab_cli 未安装",
    )
    def test_valid_keyring_skips_remote_flow(self):
        """反证：读函数不是 None 时不走远程流程（证明 monkeypatch 是必要的）。"""
        site = "/Users/Apple/colabcli/lib/python3.12/site-packages"
        added = site not in sys.path
        if added:
            sys.path.append(site)
        try:
            import colab_cli.auth as A
        except Exception as e:  # pragma: no cover
            self.skipTest(f"无法导入 colab_cli.auth: {type(e).__name__}")
        finally:
            if added and site in sys.path:
                sys.path.remove(site)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "oauth_config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"installed": {"client_id": "fake"}}, f)
            legacy = os.path.join(tmp, "token_acct2_legacy_none.json")
            # 有效且未过期的假凭据（明显伪造，仅测试用）
            token_json = json.dumps(
                {
                    "token": FAKE_TOKEN,
                    "refresh_token": "1//FAKE_REFRESH",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "client_id": "fake-id",
                    "client_secret": "fake-secret",
                    "scopes": ["openid"],
                    "expiry": "2099-01-01T00:00:00Z",
                }
            )
            flow_called = []
            with mock.patch.object(A, "_get_token_from_keyring", return_value=token_json), \
                 mock.patch.object(A, "_run_remote_flow", side_effect=lambda c: flow_called.append(1)), \
                 mock.patch.object(A, "_remove_legacy_token", return_value=False), \
                 mock.patch.object(A, "LEGACY_TOKEN_PATH", legacy):
                creds = A._get_google_auth_credentials(cfg_path)
            self.assertEqual(flow_called, [])
            self.assertTrue(creds.valid)


class LauncherExecTest(unittest.TestCase):
    """用桩模块在临时 PYTHONPATH 里真实执行 LOGIN_LAUNCHER（不接触真实 colab_cli、
    不访问网络 / keychain，只用假字符串）。"""

    STUB_AUTH = '''
KEYRING_USERNAME = "oauth_token"
KEYRING_SERVICE_NAME = "google-colab-cli"
LEGACY_TOKEN_PATH = "/nonexistent/default_token.json"

def _get_token_from_keyring():
    return "FAKE-EXISTING-TOKEN"   # 模拟旧凭据仍存在

def _save_token_to_keyring(token_json):
    pass

def _run_remote_flow():
    _save_token_to_keyring("{}")
    return "new"

def _get_google_auth_credentials(config_path=None):
    tok = _get_token_from_keyring()
    if tok:
        return "existing"
    return _run_remote_flow()
'''

    STUB_CLI = '''
import os, sys
from colab_cli import auth as A

def main():
    assert sys.argv == ["colab", "--config", FAKE_CONFIG, "usage"], sys.argv
    assert A.KEYRING_USERNAME == "oauth_token_acct2", A.KEYRING_USERNAME
    assert A.LEGACY_TOKEN_PATH.endswith(
        "/.config/colab-cli/token_acct2_legacy_none.json"
    ), A.LEGACY_TOKEN_PATH
    if os.environ.get("STUB_FAIL"):
        raise RuntimeError("stub failure")
    creds = A._get_google_auth_credentials()
    assert creds == "new", creds
    print("STUB-OK")
'''
    FAKE_CONFIG = "/tmp/fake_bondep2_sessions.json"

    def _make_stub_package(self, tmp):
        pkg = os.path.join(tmp, "colab_cli")
        os.makedirs(pkg)
        with open(os.path.join(pkg, "__init__.py"), "w", encoding="utf-8") as f:
            f.write("")
        with open(os.path.join(pkg, "auth.py"), "w", encoding="utf-8") as f:
            f.write(self.STUB_AUTH)
        with open(os.path.join(pkg, "cli.py"), "w", encoding="utf-8") as f:
            f.write(
                f"FAKE_CONFIG = {self.FAKE_CONFIG!r}\n" + self.STUB_CLI
            )
        return tmp

    def _run_launcher(self, tmp, extra_env=None):
        env = dict(os.environ)
        env["PYTHONPATH"] = tmp + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONUNBUFFERED"] = "1"
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [
                sys.executable,
                "-c",
                login.LOGIN_LAUNCHER,
                "oauth_token_acct2",
                self.FAKE_CONFIG,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def test_launcher_forces_remote_flow_when_old_token_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make_stub_package(tmp)
            res = self._run_launcher(tmp)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("STUB-OK", res.stdout)

    def test_launcher_exit_nonzero_when_flow_does_not_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make_stub_package(tmp)
            res = self._run_launcher(tmp, extra_env={"STUB_FAIL": "1"})
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn("STUB-OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
