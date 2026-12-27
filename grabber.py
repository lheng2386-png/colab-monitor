"""Colab 多账号监控工具 —— 按账号「自动抢 GPU」引擎（grabber）。

设计要点
--------
- ``Grabber`` 在一个后台 daemon 线程里循环调用 ``colab new``，直到抢到卡（看到
  ``[colab] Session READY.``）、发现该账号已有目标加速器的运行中会话、或者被
  ``stop()`` 停止。
- 子进程方式参考了本机已有的多账号包装脚本
  ``~/bondep/dev3_iter/colab_bundle/cb2`` / ``cb3`` / ``cb4``：它们都是
  ``python3.12 -c <小启动器>``，启动器在导入 ``colab_cli.cli.main`` 之前把
  ``colab_cli.auth.KEYRING_USERNAME`` 与 ``LEGACY_TOKEN_PATH`` 改成该账号专属的
  值，并重写 ``sys.argv`` 注入 ``--config <该账号会话状态文件>``。这里把同一段
  启动器作为 ``LAUNCHER`` 常量内嵌，通过 ``python_exec -c LAUNCHER ...`` 启动，
  不同账号之间互不覆盖 keyring 条目与会话状态文件。
- 子进程环境变量：继承 ``os.environ``，再设置 ``COLUMNS=200``、
  ``COLAB_CLI_ASSIGN_RETRIES=0``（不让 CLI 自己做内部重试，一次尝试就是一次）、
  ``COLAB_CLI_REQUEST_TIMEOUT=<cfg.timeout>``、``PYTHONUNBUFFERED=1``。
- 子进程用 ``start_new_session=True`` 启动，处于独立进程组；``stop()`` 时先对
  进程组发 SIGTERM，宽限期后仍在则 SIGKILL，保证 1 秒内可停。
- 所有对外事件都是 ``GrabEvent``；消息统一经过 ``_redact`` 脱敏，绝不把形如
  ``ya29.`` / ``1//`` 的 OAuth token 长串原样发出去。
- 本模块绝不读取 keychain / token 文件内容，也不修改其它模块。
"""

from __future__ import annotations

import os
import queue
import re
import shlex
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, TYPE_CHECKING

from accounts import Account
from config import AccountConfig
from errors import classify_line, is_success, kind_is_failure, kind_label

if TYPE_CHECKING:  # pragma: no cover - 仅用于类型标注，运行时不需要 status.py
    from status import AccountStatus

__all__ = [
    "GrabEvent",
    "Grabber",
    "DEFAULT_PYTHON_EXEC",
    "LAUNCHER",
    "_default_command",
]

# 默认解释器：装了 colab-cli 的 python3.12（与 cb2/cb3/cb4 包装脚本一致）
DEFAULT_PYTHON_EXEC = "/Users/Apple/colabcli/bin/python3.12"

# 照抄 ~/bondep/dev3_iter/colab_bundle/cb2 的启动器写法。
# 用 `python -c LAUNCHER <keyring_user> <config_path> new ...` 调用时：
#   sys.argv == ["-c", keyring_user, config_path, "new", ...]
# 启动器把 keyring 用户名 / 旧 token 路径改成该账号专属，并把 --config 注入到
# colab CLI 的参数里。
LAUNCHER = '''import sys, os
import colab_cli.auth as A
A.KEYRING_USERNAME = sys.argv[1]
# 与 cb2/cb3/cb4 包装脚本的命名保持一致：oauth_token_acct2 -> token_acct2_legacy_none.json；
# 主账号 oauth_token -> token_main_legacy_none.json（与 login.py 的 token%s_... 模板一致，
# 不在 token 与后缀之间多加下划线）。
A.LEGACY_TOKEN_PATH = os.path.expanduser("~/.config/colab-cli/token%s_legacy_none.json" % (sys.argv[1].replace("oauth_token", "") or "_main"))
sys.argv = ["colab", "--config", sys.argv[2]] + sys.argv[3:]
from colab_cli.cli import main
sys.exit(main())
'''

# 失败 kind 的“具体程度”优先级：数字越大越优先。
# NO_QUOTA/AUTH > TOO_MANY > RATE_LIMITED > NO_CAPACITY > TIMEOUT > ERROR > INFO
_FAIL_PRIORITY: dict[str, int] = {
    "NO_QUOTA": 7,
    "AUTH": 7,
    "TOO_MANY": 6,
    "RATE_LIMITED": 5,
    "NO_CAPACITY": 4,
    "TIMEOUT": 3,
    "ERROR": 2,
    "INFO": 1,
}

# 逐行读日志时，哪些分类算“明确的错误类型”，需要额外 emit 一条 kind="fail" 事件。
# 通用 ERROR（例如 Traceback 行）与 INFO 不逐行 emit fail，避免刷屏；它们仍会参与
# 本轮结束时的“最具体失败 kind”汇总。
_EXPLICIT_FAIL_KINDS = frozenset(
    {"NO_QUOTA", "AUTH", "TOO_MANY", "RATE_LIMITED", "NO_CAPACITY", "TIMEOUT"}
)

# 日志行里单条消息的最大长度（防止异常超长行撑爆 GUI）
_MAX_LOG_LEN = 2000
# 本轮失败说明里引用的“简短说明”最大长度
_MAX_DETAIL_LEN = 160

# token 脱敏：ya29. / 1// 开头的 OAuth 串、Bearer 头、*_token= 字段
_REDACT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"ya29\.[A-Za-z0-9._\-]+"), "***"),
    (re.compile(r"1//[A-Za-z0-9._\-]+"), "***"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]+"), r"\1***"),
    (
        re.compile(
            r"(?i)((?:access_token|refresh_token|id_token)[\"'\s:=]+)"
            r"[A-Za-z0-9._\-]+"
        ),
        r"\1***",
    ),
    # URL 查询参数里的 token= / auth=（也覆盖裸 token=xxx）
    (
        re.compile(
            r"(?i)(?<![A-Za-z0-9_])((?:access_token|refresh_token|id_token|token|auth)=)"
            r"[^&\s'\"]+"
        ),
        r"\1***",
    ),
]


def _redact(text: str) -> str:
    """把消息里疑似 OAuth token 的长串替换为 ***。"""
    if not text:
        return ""
    out = str(text)
    for pattern, repl in _REDACT_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def _short(text: str, limit: int = _MAX_DETAIL_LEN) -> str:
    """把一行日志压成适合放进事件 message 的短说明。"""
    s = " ".join(str(text).split())
    if len(s) > limit:
        s = s[: limit - 1] + "…"
    return s


def _fmt_cu(value: Any) -> str:
    """格式化余额/门槛数值。"""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{f:g}"


@dataclass
class GrabEvent:
    """Grabber 发出的一个事件（从后台线程回调 emit）。"""

    time: float  # time.time()
    account_id: str
    kind: str  # "attempt" | "ready" | "fail" | "info" | "stopped" | "log"
    message: str


def _default_command(
    account: Account, cfg: AccountConfig, python_exec: str = DEFAULT_PYTHON_EXEC
) -> list[str]:
    """构造默认的 ``colab new`` 子进程 argv。

    ``[python_exec, "-c", LAUNCHER, keyring_user, config_path, "new", "-s",
    session_name, "--tpu"|"--gpu", accelerator, ...]``，``cfg.high_mem`` 为真时
    追加 ``--high-mem``。
    """
    argv: list[str] = [
        str(python_exec),
        "-c",
        LAUNCHER,
        str(account.keyring_user),
        str(account.config_path),
        "new",
        "-s",
        str(cfg.session_name),
        "--tpu" if cfg.is_tpu else "--gpu",
        str(cfg.accelerator),
    ]
    if cfg.high_mem:
        argv.append("--high-mem")
    return argv


@dataclass
class _AttemptResult:
    """单次尝试（一个子进程）的结果汇总。"""

    ready: bool = False  # 是否看到 READY 行
    saw_failure: bool = False  # 是否看到任何失败类日志行（READY 需等无失败才可信）
    best_kind: Optional[str] = None  # 本轮最具体的失败 kind
    best_detail: str = ""  # 与 best_kind 对应的简短说明
    timed_out: bool = False  # 是否因超过 cfg.timeout 被中止
    returncode: Optional[int] = None
    stopped: bool = False  # 是否因 stop_event 被中止
    launch_error: str = ""  # Popen 自身失败时的说明


def _signal_proc(proc: subprocess.Popen, sig: int) -> None:
    """向子进程所在的独立进程组发信号；失败时退回单进程信号。"""
    pid = getattr(proc, "pid", None)
    if pid:
        try:
            os.killpg(pid, sig)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        if sig == signal.SIGTERM:
            proc.terminate()
        else:
            proc.kill()
    except Exception:
        pass


def _terminate_proc(proc: Optional[subprocess.Popen], grace: float = 0.5) -> None:
    """先 SIGTERM（最多等 grace 秒），不行再 SIGKILL。可重复调用。"""
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception:
        return
    _signal_proc(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=grace)
        return
    except Exception:
        pass
    _signal_proc(proc, signal.SIGKILL)
    try:
        proc.wait(timeout=0.3)
    except Exception:
        pass


def _session_matches(session: Any, cfg: AccountConfig) -> bool:
    """判断缓存状态里的一个会话是否就是目标加速器（或 is_tpu 匹配）。

    ``status.SessionInfo.accelerator`` 形如 ``"T4"`` / ``"V5E1"`` / ``"NONE"``；
    ``variant`` 形如 ``"VARIANT_GPU"`` / ``"VARIANT_TPU"``（也兼容 ``"GPU"`` /
    ``"TPU"``）。具体型号明确时按型号比较；型号缺失（空 / NONE）时，TPU 目标
    允许用 variant 兜底匹配。
    """
    target = str(cfg.accelerator or "").strip().upper()
    if isinstance(session, dict):
        acc_raw = session.get("accelerator", "")
        variant_raw = session.get("variant", "")
    else:
        acc_raw = getattr(session, "accelerator", "")
        variant_raw = getattr(session, "variant", "")
    acc = str(acc_raw or "").strip().upper()
    variant = str(variant_raw or "").strip().upper()
    if variant.startswith("VARIANT_"):
        variant = variant[len("VARIANT_") :]

    if acc and acc not in ("NONE", "UNSPECIFIED", "UNKNOWN"):
        return acc == target
    # 型号缺失：只有 TPU 目标可以用 variant 兜底
    if cfg.is_tpu and variant == "TPU":
        return True
    return False


class Grabber:
    """单个账号的「自动抢 GPU」引擎。

    典型用法::

        g = Grabber(account, cfg, status_provider, emit)
        g.start()          # 后台 daemon 线程跑 run()
        ...
        g.stop()           # 设置 stop_event 并终止子进程，可重复调用
    """

    def __init__(
        self,
        account: Account,
        cfg: AccountConfig,
        status_provider: Optional[Callable[[Account], Optional["AccountStatus"]]],
        emit: Callable[[GrabEvent], None],
        python_exec: Optional[str] = None,
        command_builder: Optional[
            Callable[[Account, AccountConfig, str], list[str]]
        ] = None,
    ):
        """
        account: accounts.Account
        cfg: config.AccountConfig（调用方需保证 enabled；Grabber 不检查 enabled）
        status_provider: Callable[[Account], AccountStatus | None]，可为 None；
            返回缓存的账号状态（可能为 None 或 ok=False）
        emit: Callable[[GrabEvent], None]，从后台线程回调，GUI 端自己保证线程安全
        python_exec: 默认 "/Users/Apple/colabcli/bin/python3.12"
        command_builder: 可选 Callable[[Account, AccountConfig, str], list[str]]，
            默认用 _default_command；测试用它注入假命令
        """
        self._account = account
        self._cfg = cfg
        self._status_provider = status_provider
        self._emit_cb = emit
        self._python_exec = python_exec or DEFAULT_PYTHON_EXEC
        self._command_builder = command_builder or _default_command

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._proc: Optional[subprocess.Popen] = None
        self._running = False

    # ------------------------------------------------------------ 公共接口
    def start(self) -> None:
        """启动后台 daemon 线程（若已在运行则忽略）。"""
        with self._lock:
            if self._running or (
                self._thread is not None and self._thread.is_alive()
            ):
                return
            self._stop_event = threading.Event()
            self._running = True
            t = threading.Thread(
                target=self._thread_main,
                name=f"grabber-{getattr(self._account, 'id', 'acct')}",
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

    def _emit(self, kind: str, message: str) -> None:
        """构造 GrabEvent 并回调 emit；脱敏 + 吞掉回调异常。"""
        ev = GrabEvent(
            time=time.time(),
            account_id=str(getattr(self._account, "id", "")),
            kind=kind,
            message=_redact(str(message)),
        )
        try:
            self._emit_cb(ev)
        except Exception:
            # GUI 正在关闭等情况下回调可能抛异常，绝不能让后台线程崩溃
            pass

    def _build_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["COLUMNS"] = "200"
        env["COLAB_CLI_ASSIGN_RETRIES"] = "0"
        env["COLAB_CLI_REQUEST_TIMEOUT"] = str(self._cfg.timeout)
        env["PYTHONUNBUFFERED"] = "1"
        return env

    def _cached_status(self) -> Optional["AccountStatus"]:
        provider = self._status_provider
        if provider is None:
            return None
        try:
            return provider(self._account)
        except Exception:
            return None

    def _status_decision(self, status: Any) -> tuple[str, str]:
        """根据缓存状态决定本轮动作：("ready"|"wait"|"go", message)。"""
        if status is None or not getattr(status, "ok", False):
            return ("go", "")
        cfg = self._cfg

        # 1) 已有目标加速器的运行中会话 → 无需抢卡
        sessions = getattr(status, "sessions", None) or []
        try:
            for s in sessions:
                if _session_matches(s, cfg):
                    return (
                        "ready",
                        f"已有运行中的 {cfg.accelerator} 会话，无需抢卡",
                    )
        except Exception:
            pass

        # 2) 余额门槛
        balance = getattr(status, "balance", None)
        if balance is not None:
            try:
                bal_f = float(balance)
                min_f = float(cfg.min_balance)
            except (TypeError, ValueError):
                bal_f = min_f = None
            if bal_f is not None and min_f is not None and bal_f < min_f:
                return (
                    "wait",
                    f"余额不足（余额 {_fmt_cu(balance)} CU < 门槛 "
                    f"{_fmt_cu(cfg.min_balance)} CU），跳过本轮",
                )

        # 3) 资格检查
        if cfg.check_eligibility:
            gpus = getattr(status, "eligible_gpus", None) or []
            tpus = getattr(status, "eligible_tpus", None) or []
            if gpus or tpus:
                pool = tpus if cfg.is_tpu else gpus
                names = {str(x).strip().upper() for x in pool}
                target = str(cfg.accelerator or "").strip().upper()
                if target not in names:
                    avail = ", ".join(str(x) for x in pool) or "无"
                    return (
                        "wait",
                        f"无资格：该账号当前没有 {cfg.accelerator} 的可用资格"
                        f"（可选：{avail}），跳过本轮",
                    )

        return ("go", "")

    def _build_argv(self) -> list[str]:
        argv = self._command_builder(self._account, self._cfg, self._python_exec)
        if isinstance(argv, (str, bytes)):
            argv = shlex.split(
                argv.decode("utf-8", "replace") if isinstance(argv, bytes) else argv
            )
        if not argv:
            raise ValueError("command_builder 返回了空命令")
        return [str(x) for x in argv]

    # ------------------------------------------------------------ 单次尝试
    def _execute_attempt(
        self, stop_event: threading.Event, argv: list[str]
    ) -> _AttemptResult:
        """启动一次子进程并读日志直到结束 / 超时 / 被 stop。"""
        cfg = self._cfg
        res = _AttemptResult()

        try:
            timeout = float(cfg.timeout)
        except (TypeError, ValueError):
            timeout = 0.0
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
            # 启动失败（命令不存在、权限不足等）算本轮失败
            res.launch_error = f"无法启动子进程：{type(e).__name__}: {e}"
            res.best_kind = "ERROR"
            res.best_detail = _short(res.launch_error)
            res.returncode = -1
            return res

        with self._lock:
            self._proc = proc

        # 独立线程逐行读 stdout，run 线程只做带超时的队列轮询，
        # 这样 stop_event / timeout 都能被及时检查到。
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
            name=f"grabber-reader-{getattr(self._account, 'id', 'acct')}",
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
                self._handle_line(line, res)

            if res.stopped or res.timed_out:
                _terminate_proc(proc, grace=0.5)
            if eof:
                # stdout 已关闭，等进程收尾；若它不退出则终止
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

        return res

    def _handle_line(self, line: str, res: _AttemptResult) -> None:
        """处理子进程输出的一行：emit log，必要时 emit fail，并更新本轮汇总。"""
        raw = str(line).rstrip("\r\n")
        stripped = raw.strip()
        if not stripped:
            return

        # 原始日志行（脱敏在 _emit 内统一完成）
        log_msg = _redact(stripped)
        if len(log_msg) > _MAX_LOG_LEN:
            log_msg = log_msg[: _MAX_LOG_LEN - 1] + "…"
        self._emit("log", log_msg)

        try:
            kind = classify_line(stripped)
        except Exception:
            kind = "INFO"
        kind = str(kind or "INFO")

        if is_success(kind):
            res.ready = True
            return

        try:
            failure = kind_is_failure(kind)
        except Exception:
            failure = False
        if not failure:
            return

        res.saw_failure = True

        # 记录本轮最具体的失败 kind（优先级高者胜；同级保留先出现的）
        if kind in _FAIL_PRIORITY:
            if res.best_kind is None or _FAIL_PRIORITY[kind] > _FAIL_PRIORITY.get(
                res.best_kind, 0
            ):
                res.best_kind = kind
                res.best_detail = _short(_redact(stripped))

        # 明确的错误类型逐行 emit 一条 fail 事件，消息用 kind_label
        if kind in _EXPLICIT_FAIL_KINDS:
            self._emit("fail", kind_label(kind))

    # ------------------------------------------------------------ 主循环
    def run(self) -> None:
        """同步执行抢卡循环（线程目标；也可直接调用）。"""
        cfg = self._cfg
        stop_event = self._stop_event
        try:
            interval = float(cfg.retry_interval)
        except (TypeError, ValueError):
            interval = 15.0
        if interval < 0:
            interval = 0.0

        stopped_sent = False

        def _emit_stopped(msg: str = "自动抢卡已停止") -> None:
            nonlocal stopped_sent
            if not stopped_sent:
                stopped_sent = True
                self._emit("stopped", msg)

        attempt_no = 0
        try:
            while not stop_event.is_set():
                # ---- 1) 用缓存状态做抢前检查 --------------------------------
                status = self._cached_status()
                action, why = self._status_decision(status)
                if action == "ready":
                    self._emit("ready", why)
                    return
                if action == "wait":
                    self._emit("fail", why)
                    if stop_event.wait(interval):
                        break
                    continue

                if stop_event.is_set():
                    break

                # ---- 2) 发起一次尝试 ---------------------------------------
                attempt_no += 1
                self._emit(
                    "attempt",
                    f"第 {attempt_no} 次尝试：{cfg.accelerator}"
                    f"（会话名 {cfg.session_name}）",
                )

                try:
                    argv = self._build_argv()
                except Exception as e:
                    self._emit(
                        "fail",
                        f"构造命令失败：{type(e).__name__}: {_redact(str(e))}",
                    )
                    if stop_event.wait(interval):
                        break
                    continue

                if stop_event.is_set():
                    break

                res = self._execute_attempt(stop_event, argv)

                # ---- 3) 判定本轮结果 ---------------------------------------
                if res.stopped or stop_event.is_set():
                    _emit_stopped("已停止（子进程已中止）")
                    return

                if (res.ready or res.returncode == 0) and not res.saw_failure:
                    self._emit("ready", f"抢卡成功：{cfg.accelerator}")
                    return

                kind = res.best_kind
                if res.timed_out and _FAIL_PRIORITY["TIMEOUT"] > _FAIL_PRIORITY.get(
                    kind or "INFO", 0
                ):
                    kind = "TIMEOUT"
                    res.best_detail = (
                        f"等待 {_fmt_cu(cfg.timeout)} 秒仍未完成，已中止本次尝试"
                    )
                if kind is None or kind not in _FAIL_PRIORITY:
                    kind = "ERROR"

                label = kind_label(kind)
                detail = res.best_detail
                if not detail:
                    if res.launch_error:
                        detail = _short(_redact(res.launch_error))
                    elif res.returncode not in (None, -1):
                        detail = f"第 {attempt_no} 次尝试失败（退出码 {res.returncode}）"
                    else:
                        detail = f"第 {attempt_no} 次尝试失败"
                self._emit("fail", f"{label}：{detail}")

                # ---- 4) 可中断等待，然后下一轮 ------------------------------
                if stop_event.wait(interval):
                    break

            _emit_stopped()
        except Exception as e:  # 兜底：任何异常都不能逃出后台线程
            self._emit(
                "fail", f"抢卡线程异常：{type(e).__name__}: {_redact(str(e))}"
            )
            _emit_stopped("异常退出")
        finally:
            # 确保没有残留子进程（正常路径下 _execute_attempt 已清理）
            with self._lock:
                proc = self._proc
                self._proc = None
                self._running = False
            if proc is not None:
                _terminate_proc(proc, grace=0.3)
