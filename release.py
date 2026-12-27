"""Colab 多账号监控工具 —— 「释放会话」引擎（release）。

抢到卡之后如果不需要，可以一键把这个账号运行中的 Colab 会话停掉，
效果等同在终端里用该账号运行 ``colab stop -s <会话名或 endpoint>``：

- ``ReleaseRunner`` 在后台 daemon 线程里**依次**为每个目标启动一个
  ``colab_cli`` 子进程（``python_exec -c LAUNCHER ... stop -s <target>``），
  和目标账号自己的 keyring 条目 / 会话状态文件对应，账号之间互不干扰；
- 每个目标一个子进程：``start_new_session=True``（独立进程组），``stop()`` 或超时
  时先 SIGTERM 再 SIGKILL，保证 1 秒内可停；
- 子进程输出逐行经 ``grabber._redact`` 脱敏并截断后，以 ``log`` 事件发出；
  最终结果分为 ``done``（已释放 / 会话已不存在）、``fail``、``stopped``，
  全部目标结束后再发一个 ``finished``（带成功 / 失败个数）；
- 本模块绝不读取 keychain / 会话状态文件内容，也不会把 token 或授权 URL
  写入任何事件或日志。
"""

from __future__ import annotations

import os
import queue
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from accounts import Account
from grabber import (
    DEFAULT_PYTHON_EXEC,
    LAUNCHER,
    _MAX_LOG_LEN,
    _fmt_cu,
    _redact,
    _short,
    _terminate_proc,
)

__all__ = [
    "ReleaseEvent",
    "ReleaseRunner",
    "DEFAULT_RELEASE_TIMEOUT",
    "_stop_command",
]

# 单个目标（一次 colab stop 子进程）的默认超时（秒）
DEFAULT_RELEASE_TIMEOUT = 60.0

# 认为「会话已不存在」的 CLI 输出片段（colab stop -s 找不到目标时退出码 1）
_NOT_FOUND_MARKERS = ("not found", "no active sessions")


@dataclass
class ReleaseEvent:
    """ReleaseRunner 发出的一个事件（从后台线程回调 emit）。"""

    time: float  # time.time()
    account_id: str
    kind: str  # "start" | "log" | "done" | "fail" | "stopped" | "finished"
    message: str
    target: str = ""  # 本事件对应的目标（endpoint 或会话名）
    ok: int = 0  # 仅 finished：成功释放的个数
    failed: int = 0  # 仅 finished：失败的个数


def _stop_command(
    account: Account, target: str, python_exec: str = DEFAULT_PYTHON_EXEC
) -> list[str]:
    """构造默认的 ``colab stop -s <target>`` 子进程 argv。

    ``[python_exec, "-c", LAUNCHER, keyring_user, config_path, "stop", "-s", target]``
    """
    return [
        str(python_exec),
        "-c",
        LAUNCHER,
        str(account.keyring_user),
        str(account.config_path),
        "stop",
        "-s",
        str(target),
    ]


@dataclass
class _ReleaseResult:
    """单个目标（一个子进程）的结果汇总。"""

    returncode: Optional[int] = None
    timed_out: bool = False
    stopped: bool = False
    launch_error: str = ""
    saw_traceback: bool = False
    not_found: bool = False
    last_line: str = ""


class ReleaseRunner:
    """单个账号的「释放会话」引擎：依次停止给定目标（endpoint 或会话名）。

    典型用法::

        r = ReleaseRunner(account, targets, emit, timeout=60.0)
        r.start()          # 后台 daemon 线程跑 run()
        ...
        r.stop()           # 设置 stop_event 并终止子进程，可重复调用
    """

    def __init__(
        self,
        account: Account,
        targets: list[str],
        emit: Callable[[ReleaseEvent], None],
        timeout: float = DEFAULT_RELEASE_TIMEOUT,
        python_exec: Optional[str] = None,
        command_builder: Optional[Callable[[Account, str, str], list[str]]] = None,
    ):
        """
        account: accounts.Account
        targets: 要停止的目标列表（SessionInfo.endpoint 优先；没有时可用会话名）
        emit: Callable[[ReleaseEvent], None]，从后台线程回调
        timeout: 单个目标的超时（秒）；<=0 表示不超时
        python_exec: 默认与抢卡相同的解释器
        command_builder: 可选 Callable[[Account, str, str], list[str]]，测试用它注入假命令
        """
        self._account = account
        self._targets: list[str] = [str(t) for t in (targets or []) if str(t or "").strip()]
        self._emit_cb = emit
        try:
            self._timeout = float(timeout)
        except (TypeError, ValueError):
            self._timeout = DEFAULT_RELEASE_TIMEOUT
        self._python_exec = python_exec or DEFAULT_PYTHON_EXEC
        self._command_builder = command_builder or _stop_command

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._proc: Optional[subprocess.Popen] = None
        self._running = False

    # ------------------------------------------------------------ 公共接口
    def start(self) -> None:
        """启动后台 daemon 线程（若已在运行则忽略）。"""
        with self._lock:
            if self._running or (self._thread is not None and self._thread.is_alive()):
                return
            self._stop_event = threading.Event()
            self._running = True
            t = threading.Thread(
                target=self._thread_main,
                name=f"release-{getattr(self._account, 'id', 'acct')}",
                daemon=True,
            )
            self._thread = t
            t.start()

    def stop(self) -> None:
        """设置 stop_event；若子进程在跑就 terminate()（不行再 kill()）。可重复调用。"""
        try:
            self._stop_event.set()
        except Exception:
            pass
        with self._lock:
            proc = self._proc
        if proc is not None:
            _terminate_proc(proc, grace=0.5)

    @property
    def is_running(self) -> bool:
        with self._lock:
            if self._running:
                return True
            t = self._thread
        return bool(t is not None and t.is_alive())

    # ------------------------------------------------------------ 内部工具
    def _thread_main(self) -> None:
        try:
            self.run()
        finally:
            with self._lock:
                self._running = False

    def _emit(
        self, kind: str, message: str, target: str = "", ok: int = 0, failed: int = 0
    ) -> None:
        """构造 ReleaseEvent 并回调 emit；脱敏 + 吞掉回调异常。"""
        ev = ReleaseEvent(
            time=time.time(),
            account_id=str(getattr(self._account, "id", "")),
            kind=kind,
            message=_redact(str(message)),
            target=str(target or ""),
            ok=int(ok),
            failed=int(failed),
        )
        try:
            self._emit_cb(ev)
        except Exception:
            # GUI 正在关闭等情况下回调可能抛异常，绝不能让它逃出后台线程
            pass

    def _build_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["COLUMNS"] = "200"
        env["COLAB_CLI_ASSIGN_RETRIES"] = "0"
        env["COLAB_CLI_REQUEST_TIMEOUT"] = str(self._timeout)
        env["PYTHONUNBUFFERED"] = "1"
        return env

    def _build_argv(self, target: str) -> list[str]:
        argv = self._command_builder(self._account, target, self._python_exec)
        if isinstance(argv, (str, bytes)):
            argv = shlex.split(
                argv.decode("utf-8", "replace") if isinstance(argv, bytes) else argv
            )
        if not argv:
            raise ValueError("command_builder 返回了空命令")
        return [str(x) for x in argv]

    # ------------------------------------------------------------ 单个目标
    def _execute_target(
        self, stop_event: threading.Event, target: str, argv: list[str]
    ) -> _ReleaseResult:
        """启动一个释放子进程并读日志直到结束 / 超时 / 被 stop。"""
        res = _ReleaseResult()
        timeout = self._timeout
        deadline = time.monotonic() + timeout if timeout > 0 else None

        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                start_new_session=True,
                env=self._build_env(),
                encoding="utf-8",
                errors="replace",
            )
        except Exception as e:
            res.launch_error = f"无法启动子进程：{type(e).__name__}: {e}"
            res.returncode = -1
            return res

        with self._lock:
            self._proc = proc

        line_q: "queue.Queue[Optional[str]]" = queue.Queue()

        def _pump() -> None:
            try:
                stdout = proc.stdout
                if stdout is not None:
                    for line in stdout:
                        line_q.put(line)
            except Exception:
                pass
            finally:
                line_q.put(None)

        reader = threading.Thread(
            target=_pump,
            name=f"release-reader-{getattr(self._account, 'id', 'acct')}",
            daemon=True,
        )
        reader.start()

        eof = False
        try:
            while True:
                if stop_event.is_set():
                    res.stopped = True
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    res.timed_out = True
                    break
                try:
                    line = line_q.get(timeout=0.05)
                except queue.Empty:
                    continue
                if line is None:
                    eof = True
                    break
                self._handle_line(line, res, target)

            if res.stopped or res.timed_out:
                _terminate_proc(proc, grace=0.5)
            if eof:
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    _terminate_proc(proc, grace=0.5)
            elif proc.poll() is None:
                _terminate_proc(proc, grace=0.5)

            try:
                res.returncode = proc.poll()
            except Exception:
                res.returncode = None
            if res.returncode is None:
                res.returncode = -1
        finally:
            with self._lock:
                if self._proc is proc:
                    self._proc = None
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except Exception:
                pass
            reader.join(timeout=1.0)

        # 进程结束后队列里可能还有未读完的行（例如退出瞬间刷出的错误行），尽量读完
        try:
            while True:
                line = line_q.get_nowait()
                if line is None:
                    break
                self._handle_line(line, res, target)
        except queue.Empty:
            pass

        return res

    def _handle_line(self, line: str, res: _ReleaseResult, target: str) -> None:
        raw = str(line).rstrip("\r\n")
        stripped = raw.strip()
        if not stripped:
            return
        log_msg = _redact(stripped)
        if len(log_msg) > _MAX_LOG_LEN:
            log_msg = log_msg[: _MAX_LOG_LEN - 1] + "…"
        self._emit("log", log_msg, target=target)

        res.last_line = stripped
        low = stripped.lower()
        if low.startswith("traceback (most recent call last)"):
            res.saw_traceback = True
        if any(marker in low for marker in _NOT_FOUND_MARKERS):
            res.not_found = True

    # ------------------------------------------------------------ 主循环
    def _run_target(
        self, stop_event: threading.Event, target: str
    ) -> tuple[str, str]:
        """释放一个目标；返回 (结果类别, 说明文案)。类别：ok|gone|fail|timeout|stopped。"""
        self._emit("start", f"正在释放会话：{target}", target=target)
        try:
            argv = self._build_argv(target)
        except Exception as e:
            return ("fail", f"构造命令失败：{type(e).__name__}: {_redact(str(e))}")

        res = self._execute_target(stop_event, target, argv)

        if res.stopped or stop_event.is_set():
            return ("stopped", "已停止（子进程已中止）")
        if res.timed_out:
            return (
                "timeout",
                f"释放超时（等待 {_fmt_cu(self._timeout)} 秒仍未完成，已中止）",
            )
        if res.launch_error:
            return ("fail", _short(_redact(res.launch_error)))
        if res.returncode == 0 and not res.saw_traceback:
            return ("ok", f"已释放会话：{target}（效果等同 colab stop）")
        if res.not_found:
            return ("gone", f"会话已不存在（可能已被释放）：{target}")
        detail = res.last_line
        if not detail or detail.lower().startswith("traceback (most recent call last)"):
            detail = f"退出码 {res.returncode}"
        return ("fail", f"释放会话失败：{_short(_redact(detail))}")

    def run(self) -> None:
        """依次释放所有目标（线程目标；也可直接调用）。"""
        stop_event = self._stop_event
        ok = 0
        failed = 0
        try:
            for target in self._targets:
                if stop_event.is_set():
                    self._emit("stopped", "已停止（子进程已中止）", target=target)
                    return
                outcome, message = self._run_target(stop_event, target)
                if outcome == "stopped":
                    self._emit("stopped", message, target=target)
                    return
                if outcome in ("ok", "gone"):
                    ok += 1
                    self._emit("done", message, target=target)
                else:
                    failed += 1
                    self._emit("fail", message, target=target)
            self._emit(
                "finished",
                f"释放结束：成功 {ok} 个，失败 {failed} 个",
                ok=ok,
                failed=failed,
            )
        except Exception as e:  # 兜底：任何异常都不能逃出后台线程
            self._emit(
                "fail", f"释放线程异常：{type(e).__name__}: {_redact(str(e))}"
            )
            failed += 1
            try:
                self._emit(
                    "finished",
                    f"释放结束：成功 {ok} 个，失败 {failed} 个",
                    ok=ok,
                    failed=failed,
                )
            except Exception:
                pass
        finally:
            with self._lock:
                proc = self._proc
                self._proc = None
                self._running = False
            if proc is not None:
                _terminate_proc(proc, grace=0.3)
