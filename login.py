"""Colab 多账号监控工具 —— 账号「重新登录」（强制走远程 OAuth 授权流程）引擎。

设计要点
--------
- colab_cli 没有 ``login`` 子命令。真正触发凭据加载的是
  ``colab_cli.auth._get_google_auth_credentials``：它先调用
  ``_get_token_from_keyring()`` 读 keyring（service ``google-colab-cli``，
  用户名 ``auth.KEYRING_USERNAME``），再检查 ``auth.LEGACY_TOKEN_PATH``；两者
  都拿不到有效凭据时调用 ``_run_remote_flow(client_config)``：打印
  ``https://accounts.google.com/...`` 授权 URL，用 ``input("Enter the
  authorization code: ")`` 等待用户粘贴授权码，换取 token 后在
  ``needs_save`` 分支调用 ``_save_token_to_keyring(creds.to_json())``，写回
  ``(KEYRING_SERVICE_NAME, auth.KEYRING_USERNAME)``。
- 为了「强制重新登录」又不破坏可能仍可用的旧条目，启动器
  ``LOGIN_LAUNCHER`` 在子进程里做三件事（全部只操作 ``colab_cli.auth`` 模块
  变量，绝不直接读写 macOS keychain）：
    1. ``A.KEYRING_USERNAME = 该账号的 keyring_user``（acct1 = ``oauth_token``，
       其余 ``oauth_token_acctN``）；
    2. ``A.LEGACY_TOKEN_PATH`` 指向该账号专属、永不存在的
       ``~/.config/colab-cli/token_<suffix>_legacy_none.json``（不与其他账号/
       旧文件冲突）；
    3. monkeypatch ``A._get_token_from_keyring`` 恒返回 ``None``，使
       ``_get_google_auth_credentials`` 跳过读 keyring、直接进入远程 OAuth 流程；
       新 token 只在授权成功后才由 colab_cli 自己的 ``_save_token_to_keyring``
       写回该账号的 keyring 条目（失败/取消不会动旧条目）。启动器同时包裹
       ``_save_token_to_keyring`` 记录是否保存成功，保存成功即视为登录成功。
- 然后启动器把 ``sys.argv`` 设为 ``["colab", "--config", 会话状态文件,
  "usage"]`` 并调用 ``colab_cli.cli.main()``（``usage`` 命令会访问
  ``state.client`` -> ``get_credentials`` -> ``_get_google_auth_credentials``，
  已验证是触发凭据加载的命令）；整个启动器由 ``python -c`` 在子进程内执行，
  ``colab_cli`` 只在子进程里延迟导入。
- ``LoginSession`` 用 ``subprocess.Popen`` 以 ``start_new_session=True`` 启动
  子进程，stdin/stdout/stderr 走管道；后台线程逐字符读取 stdout/stderr：
  - 含 ``https://accounts.google.com/`` 的行 -> 事件 kind ``"url"``（只含公开
    OAuth 参数，不含 token）；
  - 含 ``authorization code`` 的行/提示 -> 事件 kind ``"prompt"``（一次）；
  - 其余非空行 -> 事件 kind ``"log"``（脱敏 + 截断）；
  - ``submit_code(code)`` 把授权码写入子进程 stdin，发出 kind ``"info"``；
    授权码本身绝不出现在任何事件、日志或异常文本里；
  - ``cancel()`` 终止整个进程组（SIGTERM，超过 0.5s 再 SIGKILL），发出 kind
    ``"stopped"``；
  - 进程退出 -> 事件 kind ``"done"``，文本为 ``"登录成功"`` 或
    ``"登录失败 (退出码 N)"``；成功与否同时可通过 ``session.ok`` 读取。

回调 ``on_event(kind: str, text: str)`` 会在后台（非 Tk 主线程）被调用，GUI 端
必须自行把事件转投到主线程（例如放入 queue 轮询 / ``after``）。

安全约定：绝不打印、记录、返回任何 OAuth token（``ya29.*`` / ``1//...`` /
``Bearer ...`` / ``*_token=``）或用户授权码；所有对外文本统一经过 ``redact``；
测试只使用明显伪造的假值字符串。
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
from typing import Any, Callable, Optional

__all__ = [
    "DEFAULT_PYTHON_EXEC",
    "LOGIN_LAUNCHER",
    "EVENT_KINDS",
    "redact",
    "LoginSession",
]

# 默认解释器：装了 colab-cli 的 python3.12（与 grabber / cb2 包装脚本一致）
DEFAULT_PYTHON_EXEC = "/Users/Apple/colabcli/bin/python3.12"
# 可用环境变量覆盖默认解释器
PYTHON_ENV_VAR = "COLAB_MONITOR_PYTHON"

# 登录子进程启动器。用
#   python -c LOGIN_LAUNCHER <keyring_user> <config_path>
# 调用时：sys.argv == ["-c", keyring_user, config_path]。
# 它把 keyring 用户名 / 旧 token 路径改成该账号专属，并 monkeypatch
# _get_token_from_keyring 恒返回 None（不删除旧 keyring 条目），使
# _get_google_auth_credentials 必然进入 _run_remote_flow 远程 OAuth 流程；
# 授权成功后 colab_cli 自己把新 token 写回该账号的 keyring 条目。
LOGIN_LAUNCHER = '''import sys, os
import colab_cli.auth as A
A.KEYRING_USERNAME = sys.argv[1]
A.LEGACY_TOKEN_PATH = os.path.expanduser("~/.config/colab-cli/token%s_legacy_none.json" % (sys.argv[1].replace("oauth_token", "") or "_main"))
def _forced_no_token():
    return None
A._get_token_from_keyring = _forced_no_token
_saved = [False]
_real_save = A._save_token_to_keyring
def _tracked_save(token_json):
    _real_save(token_json)
    _saved[0] = True
A._save_token_to_keyring = _tracked_save
sys.argv = ["colab", "--config", sys.argv[2], "usage"]
from colab_cli.cli import main
_code = 0
try:
    main()
except SystemExit as _e:
    _code = _e.code if isinstance(_e.code, int) else (0 if _e.code is None else 1)
sys.exit(0 if _saved[0] else (_code or 1))
'''

# 对外事件 kind 一览（供 GUI 参考）
EVENT_KINDS = ("url", "prompt", "log", "info", "stopped", "done")

# 单条日志 / 事件文本的最大长度（防止异常超长行撑爆 GUI）
_MAX_LOG_LEN = 2000

# cancel() 时 SIGTERM -> SIGKILL 的宽限秒数
_CANCEL_GRACE = 0.5
# 子进程退出后读线程收尾的最长等待秒数
_READER_JOIN_GRACE = 1.5

# 授权 URL 行匹配（只取公开 OAuth 参数）
_AUTH_URL_RE = re.compile(r"https://accounts\.google\.com/\S+")
# 形如 http(s)://... 的 URL 片段（用于保护 URL 本体不被通用长串规则误伤）
_URL_SPAN_RE = re.compile(r"https?://[^\s\"'<>\x00-\x1f]+")

# token / 授权码脱敏规则（与 grabber._redact / gui.redact_text 同源，另加授权码形态）
_TOKEN_PATTERNS: list[tuple[re.Pattern[str], str]] = [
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
    # Google 授权码形态（4/0A...、1/0A... 等）及 code=<...> 表单字段
    (re.compile(r"(?<![A-Za-z0-9_])[0-9]/[0-9A-Za-z_\-]{20,}"), "***"),
    (re.compile(r"(?i)((?<![A-Za-z0-9_])code=)[A-Za-z0-9._\-%+/=]+"), r"\1***"),
]

# gui.redact_text 的通用长串规则：仅作用于 URL 之外的片段
_LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-\.=+%]{40,}")


def _default_python_exec() -> str:
    """默认解释器：环境变量 COLAB_MONITOR_PYTHON 优先，否则 DEFAULT_PYTHON_EXEC。"""
    return os.environ.get(PYTHON_ENV_VAR) or DEFAULT_PYTHON_EXEC


def redact(text: Any) -> str:
    """把文本里疑似 OAuth token / 授权码的片段替换为 ``***``。

    先在整个文本上跑 token / 授权码规则，再对 URL 之外的片段套用统一的长串
    规则（URL 本体保留，确保 ``https://accounts.google.com/...`` 授权链接
    完整可用；链接里若真的带 token 也会先被 token 规则抹掉）。
    """
    if text is None:
        return ""
    s = str(text)
    if not s:
        return ""
    for pattern, repl in _TOKEN_PATTERNS:
        s = pattern.sub(repl, s)
    if not _LONG_TOKEN_RE.search(s):
        return s
    parts: list[str] = []
    pos = 0
    for m in _URL_SPAN_RE.finditer(s):
        if m.start() > pos:
            parts.append(_LONG_TOKEN_RE.sub("***", s[pos : m.start()]))
        parts.append(m.group(0))
        pos = m.end()
    if pos < len(s):
        parts.append(_LONG_TOKEN_RE.sub("***", s[pos:]))
    return "".join(parts)


def _truncate(text: str, limit: int = _MAX_LOG_LEN) -> str:
    """把超长文本截断到 limit 字符以内（末尾加省略号）。"""
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)] + "…"


def _build_argv(account: Any, python_exec: str = DEFAULT_PYTHON_EXEC) -> list[str]:
    """构造登录子进程 argv：``[python_exec, "-c", LOGIN_LAUNCHER, keyring_user, config_path]``。"""
    return [
        str(python_exec),
        "-c",
        LOGIN_LAUNCHER,
        str(getattr(account, "keyring_user", "")),
        str(getattr(account, "config_path", "")),
    ]


def _signal_proc(proc: Any, sig: int) -> None:
    """向子进程所在的独立进程组发信号；失败时退回单进程信号。"""
    pid = getattr(proc, "pid", None)
    if pid and isinstance(pid, int) and pid > 0:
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


def _terminate_proc(proc: Any, grace: float = _CANCEL_GRACE) -> None:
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


class LoginSession:
    """单个账号的一次强制重新登录会话（远程 OAuth 授权码流程）。

    典型用法::

        s = LoginSession(account, on_event=cb)   # cb 在后台线程被调用
        s.start()                                # 返回是否成功启动
        # 收到 kind="url" -> 打开浏览器；收到 kind="prompt" -> 等用户粘贴授权码
        s.submit_code("...")                     # 写入子进程 stdin
        # 收到 kind="done" / kind="stopped" 即结束
    """

    def __init__(
        self,
        account: Any,
        python_exec: Optional[str] = None,
        on_event: Optional[Callable[[str, str], None]] = None,
    ):
        """
        account: accounts.Account（鸭子类型：id / keyring_user / config_path）
        python_exec: 解释器路径，默认 COLAB_MONITOR_PYTHON 或 DEFAULT_PYTHON_EXEC
        on_event: Callable[[kind, text], None]，kind 见 EVENT_KINDS；
            从后台线程（读线程 / 监控线程）回调，GUI 端需自行切回主线程
        """
        self._account = account
        self._python_exec = str(python_exec or _default_python_exec())
        self._on_event = on_event
        self._lock = threading.RLock()
        self._proc: Optional[Any] = None
        self._readers: list[threading.Thread] = []
        self._supervisor: Optional[threading.Thread] = None
        self._reset_state()

    def _reset_state(self) -> None:
        self._running = False
        self._cancelled = False
        self._url = ""
        self._saw_prompt = False
        self._prompt_emitted = False
        self._stopped_emitted = False
        self._done_emitted = False
        self._submitted_code = ""
        self._saw_error = False
        self._saw_traceback = False
        self._exit_code: Optional[int] = None
        self._ok: Optional[bool] = None

    # ------------------------------------------------------------ 公共接口
    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def url(self) -> str:
        with self._lock:
            return self._url

    @property
    def saw_prompt(self) -> bool:
        with self._lock:
            return self._saw_prompt

    @property
    def ok(self) -> Optional[bool]:
        """登录结果：True 成功 / False 失败 / None 尚未结束。"""
        with self._lock:
            return self._ok

    @property
    def exit_code(self) -> Optional[int]:
        """子进程退出码（结束后可读）。"""
        with self._lock:
            return self._exit_code

    def start(self) -> bool:
        """启动子进程与后台读取线程；若已在运行或启动失败返回 False。"""
        with self._lock:
            if self._running:
                return False
            self._reset_state()

        argv = _build_argv(self._account, self._python_exec)
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                start_new_session=True,
                env=env,
                encoding="utf-8",
                errors="replace",
            )
        except Exception as e:
            msg = f"无法启动登录子进程：{type(e).__name__}: {redact(str(e))}"
            self._emit("log", msg)
            self._emit_done(False, "登录失败 (无法启动子进程)")
            return False

        out_reader = threading.Thread(
            target=self._reader_main,
            args=(getattr(proc, "stdout", None),),
            name=f"login-stdout-{getattr(self._account, 'id', 'acct')}",
            daemon=True,
        )
        err_reader = threading.Thread(
            target=self._reader_main,
            args=(getattr(proc, "stderr", None),),
            name=f"login-stderr-{getattr(self._account, 'id', 'acct')}",
            daemon=True,
        )
        supervisor = threading.Thread(
            target=self._supervisor_main,
            args=(proc,),
            name=f"login-supervisor-{getattr(self._account, 'id', 'acct')}",
            daemon=True,
        )
        with self._lock:
            self._proc = proc
            self._readers = [out_reader, err_reader]
            self._supervisor = supervisor
            self._running = True
        out_reader.start()
        err_reader.start()
        supervisor.start()
        return True

    def submit_code(self, code: str) -> bool:
        """把授权码写入子进程 stdin（strip 后加换行并 flush）。

        授权码本身绝不记录、绝不放入任何事件文本；只有非空且会话仍在运行
        才写入，成功返回 True。会发出 kind ``"info"`` "已提交授权码，等待验证…"。
        """
        if code is None:
            return False
        clean = str(code).strip()
        if not clean:
            return False
        with self._lock:
            proc = self._proc
            if not self._running or self._cancelled or proc is None:
                return False
            stdin = getattr(proc, "stdin", None)
            if stdin is None:
                return False
            # 先登记授权码，保证后续任何回显都会在 _emit 里被抹掉
            self._submitted_code = clean
            try:
                stdin.write(clean + "\n")
                stdin.flush()
            except Exception:
                self._submitted_code = ""
                return False
        self._emit("info", "已提交授权码，等待验证…")
        return True

    def cancel(self) -> None:
        """终止子进程组（SIGTERM，0.5s 后 SIGKILL），发出 kind ``"stopped"``。"""
        with self._lock:
            proc = self._proc
            if proc is None:
                return
            self._cancelled = True
        _terminate_proc(proc, grace=_CANCEL_GRACE)
        with self._lock:
            self._running = False
        self._emit_stopped()

    # ------------------------------------------------------------ 内部工具
    def _emit(self, kind: str, text: Any) -> None:
        """脱敏 + 抹掉已提交授权码 + 截断后回调 on_event；吞掉回调异常。"""
        msg = redact(str(text))
        with self._lock:
            code = self._submitted_code
        if code and len(code) >= 8:
            msg = msg.replace(code, "***")
        msg = _truncate(msg)
        cb = self._on_event
        if cb is None:
            return
        try:
            cb(kind, msg)
        except Exception:
            # GUI 关闭等情况下回调可能抛异常，绝不能让后台线程崩溃
            pass

    def _emit_done(self, ok: bool, message: str) -> None:
        with self._lock:
            if self._done_emitted:
                return
            self._done_emitted = True
            self._ok = bool(ok)
        self._emit("done", message)

    def _emit_stopped(self, message: str = "已取消登录") -> None:
        with self._lock:
            if self._stopped_emitted:
                return
            self._stopped_emitted = True
        self._emit("stopped", message)

    def _mark_prompt(self, text: str) -> None:
        with self._lock:
            if self._prompt_emitted:
                return
            self._prompt_emitted = True
            self._saw_prompt = True
        self._emit("prompt", text.strip())

    def _handle_line(self, line: str) -> None:
        """处理子进程输出的一整行：归类为 url / prompt / log 事件。"""
        stripped = str(line).replace("\r", "").strip()
        if not stripped:
            return
        with self._lock:
            if "Traceback" in stripped:
                self._saw_traceback = True
            if "Error" in stripped:
                self._saw_error = True

        m = _AUTH_URL_RE.search(stripped)
        if m:
            url = m.group(0)
            with self._lock:
                if not self._url:
                    self._url = url
            self._emit("url", url)
            return
        if "authorization code" in stripped.lower():
            self._mark_prompt(stripped)
            return
        self._emit("log", stripped)

    def _reader_main(self, stream: Any) -> None:
        """后台线程：从 stdout 或 stderr 逐字符读取，按行分派并即时识别提示符。"""
        if stream is None:
            return
        needle = "authorization code"
        buf: list[str] = []
        tail = ""
        try:
            read = getattr(stream, "read", None)
            if callable(read):
                while True:
                    ch = read(1)
                    if not ch:
                        break
                    if ch in ("\n", "\r"):
                        line = "".join(buf)
                        buf = []
                        tail = ""
                        self._handle_line(line)
                    else:
                        buf.append(ch)
                        tail = (tail + ch)[-len(needle) :]
                        if needle in tail.lower():
                            self._mark_prompt("".join(buf))
            else:
                # 兜底：仅支持行迭代的流
                for line in stream:
                    self._handle_line(str(line))
                buf = []
        except Exception:
            pass
        finally:
            if buf:
                try:
                    self._handle_line("".join(buf))
                except Exception:
                    pass
            try:
                stream.close()
            except Exception:
                pass

    def _supervisor_main(self, proc: Any) -> None:
        """监控线程：等子进程退出 -> 等读线程收尾 -> 发 done 事件并清理。

        子进程在等用户粘贴授权码期间可能停留任意久，因此这里的 wait 不设上限；
        ``cancel()`` 会主动终止进程组使其退出。
        """
        try:
            rc: Optional[int] = None
            try:
                rc = proc.wait()
            except Exception:
                try:
                    rc = proc.poll()
                except Exception:
                    rc = None
            # 进程已退出：给读线程一点时间把剩余输出读完（防止孙进程占住管道卡死）
            for t in self._readers:
                t.join(timeout=_READER_JOIN_GRACE)
            if any(t.is_alive() for t in self._readers):
                for attr in ("stdout", "stderr"):
                    stream = getattr(proc, attr, None)
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass
                for t in self._readers:
                    t.join(timeout=0.5)
            if rc is None:
                try:
                    rc = proc.poll()
                except Exception:
                    rc = None
            with self._lock:
                self._exit_code = rc
                cancelled = self._cancelled
                error = self._saw_error
                tb = self._saw_traceback
                self._running = False
            if cancelled:
                return
            ok = (rc == 0) and not tb and not error
            if ok:
                self._emit_done(True, "登录成功")
            else:
                rc_text = "未知" if rc is None else str(rc)
                self._emit_done(False, f"登录失败 (退出码 {rc_text})")
        except Exception as e:
            try:
                self._emit("log", f"登录监控异常：{type(e).__name__}: {e}")
            except Exception:
                pass
            self._emit_done(False, "登录失败 (内部错误)")
        finally:
            self._cleanup_proc(proc)

    def _cleanup_proc(self, proc: Any) -> None:
        with self._lock:
            if self._proc is proc:
                self._proc = None
            self._running = False
            self._submitted_code = ""
        for attr in ("stdin", "stdout", "stderr"):
            stream = getattr(proc, attr, None)
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
