"""Colab CLI 子进程日志行分类器（供抢卡引擎 / GUI 使用）。

本模块把 ``colab new ... --gpu X`` 子进程的标准输出 / 标准错误逐行分类为
若干事件类型（``KIND_*`` 常量），只依赖标准库 ``re``，无第三方依赖。

日志来源与真实文案参考（colab_cli 源码）：

* ``commands/session.py: assign_runtime``
    - ``[colab] Allocation refused (precondition failed). This can mean too many
      active sessions, or a temporary usage or capacity limit for the requested
      runtime. Run `colab stop` to free up a session, wait and retry, or try a
      different accelerator.``（HTTP 412 -> TooManyAssignmentsError）
    - ``[colab] Allocation request for <HW> timed out. Run `colab sessions` to
      check if an assignment succeeded on the server, or set
      COLAB_CLI_REQUEST_TIMEOUT to allow a longer wait.``（ReadTimeout）
    - ``[colab] Backend rejected accelerator '<ACC>'. You may not have quota or
      entitlement for this accelerator on your account. Try a different one
      (e.g. --gpu T4) or omit --gpu/--tpu for a CPU runtime.``（HTTP 400）
    - ``[colab] Backend returned HTTP {502,503,504} while allocating <HW>. ...
      capacity for this runtime may be temporarily unavailable; wait and retry,
      try another accelerator, or check `colab sessions`.``
    - ``[colab] Creating session '<name>'...``（普通进度）
    - ``[colab] Session READY.``（成功）
* ``client.py: assign``
    - HTTP 412 -> ``TooManyAssignmentsError``
    - HTTP 502/503/504 或 ``requests.exceptions.ReadTimeout`` -> 重试（默认 3 次，
      ``COLAB_CLI_ASSIGN_RETRIES``），重试日志：
      ``Assignment request failed; retrying in 10s``（logging.WARNING）
    - ``_issue_request`` 失败抛 ``ColabRequestError``：
      ``Failed to issue request POST <url>: <reason>``，reason 为 requests 的
      HTTP reason phrase（400 Bad Request / 401 Unauthorized / 403 Forbidden /
      412 Precondition Failed / 429 Too Many Requests / 500 Internal Server
      Error / 502 Bad Gateway / 503 Service Unavailable / 504 Gateway Timeout）。
      401/403 时可能追加 hint：
      ``(Run 'colab test-public-api' or 'colab whoami' to check auth access)``
      ``(Public API access denied; pass --no-public-api ...)``
      ``(Tunnel API access denied; pass --public-api ...)``
* ``common.py: setup_logging``：``--logtostderr`` 时 logging 输出到 stderr，
  格式为 ``%(asctime)s - %(name)s - %(levelname)s - %(message)s``，如
  ``2026-12-12 23:57:26,412 - colab_cli.client - WARNING - ...``。
* ``auth.py``：
    - 令牌刷新失败：``Failed to refresh token: <RefreshError / invalid_grant ...>``
    - 需要重新授权：``To authorize colab-cli, visit this URL in any browser:``
      / ``Enter the authorization code: ``
    - ADC：``No valid default credentials found. To authenticate, run:``
    - 其它：``RefreshError``、``invalid_grant``、``reauth``、``token ... expired``

分类优先级（从高到低）：
    1. READY（成功，最高优先级）
    2. 无害警告（``Warning: ...`` / ``[colab] Notice: ...`` / 自动更新检查失败）-> INFO
    3. 客户端重试日志（``... retrying in 10s``、``Kernel startup timeout,
       retrying ...``）-> INFO（仍在重试，不是最终失败）
    4. 具体失败类：NO_CAPACITY / TOO_MANY / NO_QUOTA / RATE_LIMITED / AUTH / TIMEOUT
    5. 其它进度提示（``Creating session``、``--high-mem ignored``）-> INFO
    6. 通用 ERROR（含 traceback / exception / error / failed / fatal 等关键词，
       或 logging 级别为 ERROR/CRITICAL/FATAL 的行）
    7. 其余一律 INFO（空行、普通进度、提示、未知行）
"""

from __future__ import annotations

import re

# ---------------------------------------------------------------------------
# 事件类型常量（classify_line 只会返回这些值之一）
# ---------------------------------------------------------------------------
KIND_READY = "READY"  # "[colab] Session READY." 或包含 Session READY
KIND_NO_CAPACITY = "NO_CAPACITY"  # HTTP 502/503/504、Allocation refused、容量不足等
KIND_TOO_MANY = "TOO_MANY"  # TooManyAssignments / HTTP 412 / 会话数上限
KIND_NO_QUOTA = "NO_QUOTA"  # Backend rejected accelerator / 无配额/entitlement（HTTP 400）
KIND_RATE_LIMITED = "RATE_LIMITED"  # HTTP 429 / 请求过频
KIND_AUTH = "AUTH"  # 401/403、认证失败、登录过期、RefreshError、invalid_grant
KIND_TIMEOUT = "TIMEOUT"  # ReadTimeout / timed out / 超时
KIND_ERROR = "ERROR"  # 其它明显错误/异常/Traceback
KIND_INFO = "INFO"  # 普通进度日志 / 提示 / 空行 / 未知行

ALL_KINDS = (
    KIND_READY,
    KIND_NO_CAPACITY,
    KIND_TOO_MANY,
    KIND_NO_QUOTA,
    KIND_RATE_LIMITED,
    KIND_AUTH,
    KIND_TIMEOUT,
    KIND_ERROR,
    KIND_INFO,
)

# 需要重试 / 提示用户的失败类
FAILURE_KINDS = (
    KIND_NO_CAPACITY,
    KIND_TOO_MANY,
    KIND_NO_QUOTA,
    KIND_RATE_LIMITED,
    KIND_AUTH,
    KIND_TIMEOUT,
    KIND_ERROR,
)

_LABELS = {
    KIND_READY: "就绪",
    KIND_NO_CAPACITY: "容量不足",
    KIND_TOO_MANY: "会话数已达上限",
    KIND_NO_QUOTA: "无权限或无配额",
    KIND_RATE_LIMITED: "请求过频",
    KIND_AUTH: "登录失效",
    KIND_TIMEOUT: "超时",
    KIND_ERROR: "错误",
    KIND_INFO: "信息",
}

# 所有模式都在原文本（去 ANSI 后）上匹配，不区分大小写。
_FLAGS = re.IGNORECASE

# ---------------------------------------------------------------------------
# 预处理：去除 ANSI 转义序列（typer / rich / 终端颜色可能带）
# ---------------------------------------------------------------------------
_ANSI_RE = re.compile(
    r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))"
)

# ---------------------------------------------------------------------------
# 0. 无害警告：CLI 启动时的自动更新检查失败 / keyring 读写失败等，不表示创建失败
# ---------------------------------------------------------------------------
_BENIGN_WARNING_RE = re.compile(
    r"""
    ^\s*(?:\[colab\]\s*)?warning:\s            # auth.py: "Warning: Could not read the OAuth token ..."
    |^\s*\[colab\]\s*notice:\s                 # auto_update.py: "[colab] Notice: ..."（远程公告，非本次创建结果）
    |^\s*userwarning:                          # Python warnings
    |-\s*warning\s*-\s*failed\s+to\s+fetch\s+update\b   # auto_update.py: "Failed to fetch update info/notices"
    |-\s*warning\s*-\s*failed\s+to\s+(?:save|load|remove)\s+(?:legacy\s+)?token\b  # auth.py keyring 读写失败
    """,
    _FLAGS | re.VERBOSE,
)

# ---------------------------------------------------------------------------
# 1. READY
# ---------------------------------------------------------------------------
# 必须是「独立成行」的 READY 提示（可选 [colab] 前缀 / 首尾空白 / 末尾句号），
# 避免 "Session READY check failed: HTTP 503" 之类包含 READY 字样的失败行被误判。
# classify_line 在匹配前已做 strip()，这里的 \s* 只是额外兜底。
_READY_RE = re.compile(r"^\s*(?:\[colab\]\s*)?session\s+ready\.?\s*$", _FLAGS)

# ---------------------------------------------------------------------------
# 2. 具体失败类
# ---------------------------------------------------------------------------
# 2a. NO_CAPACITY：HTTP 502/503/504、Allocation refused (precondition failed)、容量不足/稍后再试
_NO_CAPACITY_RE = re.compile(
    r"""
    backend\s+returned\s+http\s*50[234]\b          # session.py: Backend returned HTTP 503 while allocating
    |\ballocation\s+refused\b                      # session.py: Allocation refused (precondition failed).
    |\bhttp\s*(?:status|code)?\s*[:=]?\s*50[234]\b # 通用 HTTP 502/503/504
    |http/1\.\d"?\s+50[234]\b                      # urllib3: "... HTTP/1.1\" 503 1459"
    |\b(?:502|503|504)\s+(?:bad\s+gateway|service\s+unavailable|gateway\s+time-?out)\b
    |\b(?:bad\s+gateway|service\s+unavailable|gateway\s+time-?out)\b
    |\bcould\s+not\s+allocate\b|\bunable\s+to\s+allocate\b
    |\bno\s+capacity\b|\binsufficient\s+capacity\b
    |\bcapacity\s+(?:is\s+)?(?:temporarily\s+)?(?:unavailable|exhausted|shortage)\b
    |\bresource\s+exhausted\b
    |\btemporarily\s+unavailable\b|\btry\s+again\s+later\b|\bwait\s+and\s+retry\b|\bplease\s+retry\b
    |容量不足|没有容量|暂无容量|资源不足|稍后再试|稍后重试|暂时不可用
    """,
    _FLAGS | re.VERBOSE,
)

# 2b. TOO_MANY：TooManyAssignmentsError / HTTP 412 / 会话数·并发已达上限
_TOO_MANY_RE = re.compile(
    r"""
    \btoo\s*many\s*assignments                      # TooManyAssignmentsError / TooManyAssignments
    |\btoomanyassignments                      # 无词尾边界：也匹配 TooManyAssignmentsError
    |\b412\s+precondition\s+failed\b              # requests reason phrase for HTTP 412
    |\bhttp\s*(?:status|code)?\s*[:=]?\s*412\b
    |http/1\.\d"?\s+412\b                          # urllib3: "... HTTP/1.1\" 412 1459"
    |\bprecondition\s+failed\b                    # 裸 412 reason phrase
    |\btoo\s+many\s+(?:active\s+|concurrent\s+)?sessions?\b
    |\btoo\s+many\s+(?:active\s+|concurrent\s+)?(?:assignments?|runtimes?|vms?)\b
    |\b(?:session|assignment|concurrent|runtime|vm)\s+limit\s+(?:reached|exceeded)\b
    |\b(?:maximum|max)\s+(?:number\s+of\s+)?(?:active\s+|concurrent\s+)?(?:sessions?|assignments?|runtimes?)\b
    |\b(?:session|assignment|concurrent|runtime|vm)\s+(?:count\s+)?limit\b
    |\bconcurrent\b[^.\n]{0,30}\b(?:limit|exceeded|maximum)\b
    |会话数.*(?:上限|已达|限制|超)|并发.*(?:上限|已达|限制|超)|已达上限|会话数量已达|超出.*限制
    """,
    _FLAGS | re.VERBOSE,
)

# 2c. NO_QUOTA：Backend rejected accelerator / 无配额 / 无 entitlement / 不支持的加速器（HTTP 400）
_NO_QUOTA_RE = re.compile(
    r"""
    \bbackend\s+rejected\s+accelerator\b          # session.py: Backend rejected accelerator 'A100'.
    |\brejected\s+accelerator\b
    |\baccelerator\b[^.\n]{0,80}\b(?:rejected|unsupported|not\s+(?:supported|entitled)|no\s+quota)\b
    |\bunsupported\s+accelerator\b
    |\bhttp\s*(?:status|code)?\s*[:=]?\s*400\b    # HTTP 400（CLI 约定：400 => 加速器无配额）
    |http/1\.\d"?\s+400\b                          # urllib3: "... HTTP/1.1\" 400 1459"
    |\bbad\s+request\b                            # requests reason phrase for HTTP 400
    |\bno\s+(?:gpu\s+|tpu\s+|compute\s+)?quota\b
    |\bquota\s+exceeded\b|\binsufficient\s+(?:gpu\s+|tpu\s+)?quota\b
    |\b(?:quota|entitlement)\b[^.\n]{0,40}\b(?:exceeded|exhausted|not\s+available|missing|lacking)\b
    |\byou\s+may\s+not\s+have\s+quota\s+or\s+entitlement\b
    |\bno\s+entitlement\b|\bnot\s+entitled\b
    |\brequires?\s+(?:a\s+)?(?:colab\s+)?(?:pro|pro\+)\s+(?:or\s+pro\+\s+)?entitlement\b
    |\b(?:gpu|tpu|accelerator)\b[^.\n]{0,40}\bnot\s+(?:supported|entitled)\b
    |无配额|没有配额|无权限|没有权限|无\s*entitlement|无 entitlement|不支持的加速器|加速器.*不支持|配额不足
    """,
    _FLAGS | re.VERBOSE,
)

# 2d. RATE_LIMITED：HTTP 429 / 请求过频
_RATE_LIMITED_RE = re.compile(
    r"""
    \bhttp\s*(?:status|code)?\s*[:=]?\s*429\b
    |\b(?:status|code|error|returned|got|response)\s*[:=]?\s*429\b
    |http/1\.\d"?\s+429\b
    |\b429\s+too\s+many\s+requests\b
    |\btoo\s+many\s+requests\b
    |\brate[-_\s]?limit(?:ed|ing|s)?\b
    |\brequest(?:s|ed)?\s+too\s+(?:frequently|fast|many\s+times)\b
    |\bthrottl(?:ed|ing)\b
    |请求过频|请求过于频繁|频率限制|限流|请求太频繁
    """,
    _FLAGS | re.VERBOSE,
)

# 2e. AUTH：401/403、认证失败、登录过期、RefreshError、invalid_grant
_AUTH_RE = re.compile(
    r"""
    \bhttp\s*(?:status|code)?\s*[:=]?\s*(?:401|403)\b
    |\b(?:status|code|error|returned|got|response)\s*[:=]?\s*(?:401|403)\b
    |http/1\.\d"?\s+40[13]\b
    |\(\s*(?:http\s+)?\d{3}\s*/\s*(?:401|403)\b  # "(404/401)" / "(HTTP 404/401)"
    |\b404\s*/\s*401\b
    |\b(?:401|403)\s+(?:unauthorized|forbidden)\b
    |\bunauthorized\b|\bforbidden\b
    |\bauthentication\s+(?:failed|failure|required|error)\b
    |\bauth(?:entication|orization)?\s+(?:failed|failure|denied|expired|required|access)\b
    |\baccess\s+denied\b|\bpermission\s+denied\b|\baccess_denied\b
    |\binvalid_grant\b|\binvalid_token\b|\binvalid_client\b
    |\brefresh\s*error\b|\brefresherror\b
    |\bfailed\s+to\s+refresh\s+(?:the\s+)?(?:oauth\s+)?(?:token|credentials?)\b
    |\btoken\b[^.\n]{0,40}\b(?:expired|revoked|invalid|missing)\b
    |\b(?:login|log\s?in|sign\s?in|session)\s+(?:expired|required|failed)\b
    |\bre-?authenticate\b|\bre-?login\b|\bnot\s+(?:logged\s+in|authenticated)\b
    |\b(?:please|must|need\s+to|needs\s+to|required\s+to|have\s+to)\s+(?:log\s?in|sign\s?in|re-?authenticate|re-?login)\b
    |\bto\s+authorize\s+colab-cli\b            # auth.py: 需要用户重新授权
    |\bauthorization\s+code\b                  # auth.py: "After approving, Google will display an authorization code."
    |\bno\s+valid\s+default\s+credentials\b
    |\bgcloud\s+auth\s+application-default\s+login\b
    |\bcredentials?\s+(?:not\s+found|expired|invalid|missing|have\s+been\s+revoked)\b
    |登录失效|登录过期|登录已过期|请重新登录|重新登录|认证失败|鉴权失败|未授权|授权过期|令牌过期
    """,
    _FLAGS | re.VERBOSE,
)

# 2f. TIMEOUT：请求超时 / ReadTimeout / timed out
_TIMEOUT_RE = re.compile(
    r"""
    \btimed\s*out\b                              # session.py: Allocation request ... timed out. / Read timed out
    |\btimeout\s*error\b|\btimeouterror\b
    |\breadtimeout\b|\bconnecttimeout\b|\brequesttimeout\b
    |\b\w*timeout(?:error|exception|expired)\b   # ReadTimeoutError / TimeoutError / TimeoutExpired
    |\bsocket\.timeout\b
    |\bread\s+timed\s+out\b
    |\brequest\s+(?:timed\s+out|timeout)\b
    |\bdeadline\s+exceeded\b
    |\btimeout\s+(?:exceeded|occurred|while|after)\b
    |\b(?:kernel\s+startup|assignment|request|connection|connect|read)\s+timeout\b
    |请求超时|读取超时|连接超时|超时
    """,
    _FLAGS | re.VERBOSE,
)

# ---------------------------------------------------------------------------
# 3. 重试 / 进度 / 明确提示（INFO，即便包含 failed/timeout 等关键词也不升级为 ERROR）
# ---------------------------------------------------------------------------
# 3a. 客户端重试中的日志（client.py: "Assignment request failed; retrying in 10s"、
#     "Kernel startup timeout, retrying in 2s... (1/3)"）：表示仍在重试，不是最终失败。
_RETRY_PROGRESS_RE = re.compile(
    r"""
    \bretrying\b|\bwill\s+retry\b|\bretry\s+attempt\b|重试中|正在重试
    """,
    _FLAGS | re.VERBOSE,
)

# 3b. 其它普通进度 / 提示
_INFO_PROGRESS_RE = re.compile(
    r"""
    \bcreating\s+session\b                           # session.py: Creating session 'xxx'...
    |(?:^|\s)--high-mem\s+ignored\b                   # session.py: --high-mem ignored: ...
    """,
    _FLAGS | re.VERBOSE,
)

# ---------------------------------------------------------------------------
# 4. 通用 ERROR
# ---------------------------------------------------------------------------
_ERROR_RE = re.compile(
    r"""
    \btraceback\b
    |^\s*file\s+"[^"]+",\s+line\s+\d+             # Python traceback 栈帧行
    |\bduring\s+handling\s+of\s+the\s+above\s+exception\b
    |\bunhandled\s+exception\b
    |\b\w*exception\b|\bexception\b
    |\b\w*error\b|\berror\b
    |\bfailed\b|\bfailure\b|\bfailing\b
    |\bmax\s+retries\s+exceeded\b                  # requests/urllib3: Max retries exceeded with url
    |\bconnection\s+(?:was\s+)?(?:lost|refused|reset|aborted|closed)\b
    |\bfatal\b|\bpanic\b|\babort(?:ed)?\b
    |\binvalid\s+value\b|\bunsupported\s+value\b|\bbad\s+parameter\b|\bbadparameter\b
    |\bnot\s+found\b|\bno\s+such\b
    |\bcould\s+not\b|\bunable\s+to\b|\bcannot\b
    |失败|错误|异常|不存在|无效
    """,
    _FLAGS | re.VERBOSE,
)

# 日志级别为 ERROR / CRITICAL / FATAL 的前缀（如 "2026-... - colab_cli.client - ERROR - xxx"）
_LOG_ERROR_LEVEL_RE = re.compile(r"\s-\s(?:ERROR|CRITICAL|FATAL)\s-\s", _FLAGS)


def classify_line(line: str) -> str:
    """把 ``colab new`` 子进程输出的一行日志分类为 ``KIND_*`` 常量之一。

    参数 ``line`` 可以是带时间戳 / logger 名 / 日志级别 / ``[colab]`` 前缀的完整
    原始行，也可以是去掉前缀后的消息文本；空行、None（转为空串）返回
    ``KIND_INFO``。

    分类优先级：READY > 无害警告 INFO（``Warning:`` / ``[colab] Notice:`` / 更新检查失败）
    > 客户端重试日志 INFO（``retrying``）> 具体失败类（NO_CAPACITY / TOO_MANY /
    NO_QUOTA / RATE_LIMITED / AUTH / TIMEOUT）> 其它进度 INFO > 通用 ERROR > INFO。
    """
    if not line:
        return KIND_INFO
    text = _ANSI_RE.sub("", str(line)).strip()
    if not text:
        return KIND_INFO

    # 1. 成功（最高优先级）
    if _READY_RE.search(text):
        return KIND_READY

    # 2. 无害警告（如自动更新检查失败、keyring 读写警告、远程 Notice）不视为失败
    if _BENIGN_WARNING_RE.search(text):
        return KIND_INFO

    # 3. 客户端重试中的日志（"retrying in 10s"）不是最终失败
    if _RETRY_PROGRESS_RE.search(text):
        return KIND_INFO

    # 4. 具体失败类（顺序：容量 -> 会话上限 -> 配额 -> 限流 -> 认证 -> 超时）
    #    注意 "Allocation refused (precondition failed). This can mean too many
    #    active sessions..." 同时含 "precondition failed" 和 "too many active
    #    sessions"，按约定归为 NO_CAPACITY，因此 NO_CAPACITY 必须先于 TOO_MANY。
    if _NO_CAPACITY_RE.search(text):
        return KIND_NO_CAPACITY
    if _TOO_MANY_RE.search(text):
        return KIND_TOO_MANY
    if _NO_QUOTA_RE.search(text):
        return KIND_NO_QUOTA
    if _RATE_LIMITED_RE.search(text):
        return KIND_RATE_LIMITED
    if _AUTH_RE.search(text):
        return KIND_AUTH
    if _TIMEOUT_RE.search(text):
        return KIND_TIMEOUT

    # 5. 其它进度提示（Creating session / --high-mem ignored 等）
    if _INFO_PROGRESS_RE.search(text):
        return KIND_INFO

    # 6. 通用 ERROR：日志级别 ERROR 或含 error/exception/traceback/failed 等
    if _LOG_ERROR_LEVEL_RE.search(text) or _ERROR_RE.search(text):
        return KIND_ERROR

    # 7. 其余（普通进度、提示、空行、未知行）
    return KIND_INFO


def is_success(kind: str) -> bool:
    """仅 ``KIND_READY`` 返回 True。"""
    return kind == KIND_READY


def kind_is_failure(kind: str) -> bool:
    """是否属于需要重试 / 提示用户的失败类（READY 与 INFO 返回 False）。"""
    return kind in FAILURE_KINDS


def kind_label(kind: str) -> str:
    """返回中文简短标签：就绪 / 容量不足 / 会话数已达上限 / 无权限或无配额 /
    请求过频 / 登录失效 / 超时 / 错误 / 信息。未知 kind 返回 ``"未知"``。"""
    return _LABELS.get(kind, "未知")
