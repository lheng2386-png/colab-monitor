"""Colab 多账号状态查询（只读、同步）。

通过本机 keyring 里 ``google-colab-cli`` 服务的 OAuth 凭据，依次请求：
  1. Google OAuth tokeninfo：校验登录是否有效、取邮箱与 access token 剩余秒数；
  2. Colab tunnel ``/tun/m/ccu-info``：余额、每小时消耗速率、GPU/TPU 资格；
  3. Colab tunnel ``/tun/m/assignments``：当前运行中的会话列表。

汇总为 ``AccountStatus`` / ``SessionInfo`` 供 GUI 与 probe.py 使用。
接口调用方式参考了 MIT 许可的 mizorewww/colab-account-changer 与
scarletkc/colab-playground（仅借鉴接口用法，未复制其代码）。

安全约定：access token / refresh token / runtime proxy token 只在内存中用于
发请求，绝不写入返回值、日志或错误信息；异常信息只保留异常类型名或 HTTP
状态码。刷新后也不回写 keyring（保持只读）。
"""

from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

import keyring
import requests
from google.auth.transport.requests import AuthorizedSession, Request
from google.oauth2.credentials import Credentials

from accounts import Account

KEYRING_SERVICE = "google-colab-cli"
TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
CCU_INFO_URL = "https://colab.research.google.com/tun/m/ccu-info"
ASSIGNMENTS_URL = "https://colab.research.google.com/tun/m/assignments"
API_HEADERS = {"Accept": "application/json", "X-Colab-Client-Agent": "colab-cli"}
API_PARAMS = {"authuser": "0"}

TOKENINFO_TIMEOUT = 10
REFRESH_TIMEOUT = 10
API_TIMEOUT = 15

# tunnel assignments 里 variant / machineShape 是整数枚举，统一转成可读的
# "VARIANT_*" / "SHAPE_*" 字符串；若服务端直接给出字符串也兼容。
_VARIANT_BY_INT = {0: "VARIANT_DEFAULT", 1: "VARIANT_GPU", 2: "VARIANT_TPU"}
_VARIANT_BY_NAME = {
    "DEFAULT": "VARIANT_DEFAULT",
    "CPU": "VARIANT_CPU",
    "GPU": "VARIANT_GPU",
    "TPU": "VARIANT_TPU",
    "UNSPECIFIED": "VARIANT_UNSPECIFIED",
}
_SHAPE_BY_INT = {0: "SHAPE_STANDARD", 1: "SHAPE_HIGHMEM"}
_SHAPE_BY_NAME = {
    "STANDARD": "SHAPE_STANDARD",
    "HIGH_RAM": "SHAPE_HIGHMEM",
    "HIGH_MEM": "SHAPE_HIGHMEM",
    "HIGHMEM": "SHAPE_HIGHMEM",
    "UNSPECIFIED": "SHAPE_UNSPECIFIED",
}


@dataclass
class SessionInfo:
    accelerator: str      # 如 "L4" / "T4" / "NONE"
    endpoint: str
    variant: str          # 如 "VARIANT_GPU"
    machine_shape: str    # 如 "SHAPE_STANDARD"
    token_expires_in: int | None = None   # runtimeProxyInfo.tokenExpiresInSeconds（绝不保存/返回 proxy token 本身）


@dataclass
class AccountStatus:
    account_id: str
    ok: bool
    error: str = ""                     # 简短中文/英文错误原因，绝不含 token
    email: str = ""
    token_expires_in: float | None = None   # access token 剩余秒数（tokeninfo 的 expires_in，拿不到可用 creds.expiry 估算）
    balance: float | None = None
    hourly_rate: float | None = None
    hours_remaining: float | None = None   # balance/rate 若 rate>0，否则 None
    assignments_count: int | None = None
    eligible_gpus: list[str] = field(default_factory=list)
    ineligible_gpus: list[str] = field(default_factory=list)
    eligible_tpus: list[str] = field(default_factory=list)
    ineligible_tpus: list[str] = field(default_factory=list)
    sessions: list[SessionInfo] = field(default_factory=list)
    fetched_at: float = 0.0             # time.time()
    needs_login: bool = False           # True 表示失败原因是认证/凭据问题，重新登录可修复


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _type_name(exc: BaseException) -> str:
    """只返回异常类型名，避免异常文本里可能带 URL/参数（含 token）。"""
    return type(exc).__name__


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        # float(10**400) 抛 OverflowError；不能让一个畸形数值字段直接炸掉整条状态
        return None
    if not math.isfinite(result):
        return None
    return result


def _to_int(value: Any) -> int | None:
    result = _to_float(value)
    if result is None:
        return None
    try:
        return int(result)
    except (OverflowError, ValueError):
        return None


def _to_str_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    out: list[str] = []
    for item in value:
        if item is None or isinstance(item, (dict, list, tuple)):
            continue
        out.append(str(item))
    return out


def _strip_xssi(text: str) -> str:
    """去掉 Colab 响应可能带有的 XSSI 前缀 ``)]}'\\n``。"""
    if not isinstance(text, str):
        return ""
    body = text.lstrip()
    if body.startswith(")]}'"):
        rest = body[4:]
        newline = rest.find("\n")
        body = rest[newline + 1:] if newline != -1 else rest
    return body


def _parse_xssi_json(text: str) -> Any:
    return json.loads(_strip_xssi(text))


def _timeout_request(timeout: float) -> Callable[..., Any]:
    """包一层 google.auth Request，强制刷新/鉴权请求带超时。"""
    request = Request()

    def _call(*args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("timeout", timeout)
        return request(*args, **kwargs)

    return _call


def _norm_accelerator(value: Any) -> str:
    if isinstance(value, str):
        text = value.strip()
        if text:
            return text.upper()
    return "NONE"


def _norm_variant(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return "VARIANT_UNSPECIFIED"
    if isinstance(value, (int, float)):
        try:
            f = float(value)
        except OverflowError:
            return "VARIANT_UNSPECIFIED"
        if not math.isfinite(f):
            return "VARIANT_UNSPECIFIED"
        iv = int(f)
        return _VARIANT_BY_INT.get(iv, f"VARIANT_{iv}")
    if isinstance(value, str):
        text = value.strip().upper()
        if not text:
            return "VARIANT_UNSPECIFIED"
        if text.startswith("VARIANT_"):
            return text
        return _VARIANT_BY_NAME.get(text, f"VARIANT_{text}")
    return "VARIANT_UNSPECIFIED"


def _norm_shape(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return "SHAPE_UNSPECIFIED"
    if isinstance(value, (int, float)):
        try:
            f = float(value)
        except OverflowError:
            return "SHAPE_UNSPECIFIED"
        if not math.isfinite(f):
            return "SHAPE_UNSPECIFIED"
        iv = int(f)
        return _SHAPE_BY_INT.get(iv, f"SHAPE_{iv}")
    if isinstance(value, str):
        text = value.strip().upper()
        if not text:
            return "SHAPE_UNSPECIFIED"
        if text.startswith("SHAPE_"):
            return text
        return _SHAPE_BY_NAME.get(text, f"SHAPE_{text}")
    return "SHAPE_UNSPECIFIED"


def _expiry_from_creds(creds: Credentials) -> float | None:
    """用 creds.expiry（google.auth 解析出的 naive UTC datetime）估算剩余秒数。"""
    expiry = getattr(creds, "expiry", None)
    if not isinstance(expiry, datetime):
        return None
    now = datetime.now(timezone.utc)
    try:
        if expiry.tzinfo is None:
            delta = expiry - now.replace(tzinfo=None)
        else:
            delta = expiry - now
        return float(delta.total_seconds())
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 各接口查询
# ---------------------------------------------------------------------------
def _refresh(creds: Credentials) -> None:
    creds.refresh(_timeout_request(REFRESH_TIMEOUT))


def _query_tokeninfo(token: str) -> tuple[int, dict[str, Any] | None, str]:
    """返回 (HTTP 状态码, JSON dict 或 None, 异常类型名)。不向外传播异常文本。"""
    try:
        resp = requests.get(
            TOKENINFO_URL,
            params={"access_token": token},
            timeout=TOKENINFO_TIMEOUT,
        )
    except Exception as exc:
        return 0, None, _type_name(exc)
    status = int(getattr(resp, "status_code", 0) or 0)
    if status != 200:
        return status, None, ""
    try:
        data = resp.json()
    except Exception as exc:
        return status, None, _type_name(exc)
    if not isinstance(data, dict):
        return status, None, "ValueError"
    return status, data, ""


def _get_json(
    sess: AuthorizedSession,
    url: str,
    label: str,
    notes: list[str],
) -> Any:
    """GET 一个 tunnel 接口并解析 XSSI JSON；失败时只往 notes 追加简短原因。"""
    try:
        resp = sess.get(
            url,
            headers=API_HEADERS,
            params=API_PARAMS,
            timeout=API_TIMEOUT,
        )
    except Exception as exc:
        notes.append(f"{label}查询失败({_type_name(exc)})")
        return None
    status = int(getattr(resp, "status_code", 0) or 0)
    if status != 200:
        notes.append(f"{label}查询失败(HTTP {status})")
        return None
    try:
        return _parse_xssi_json(getattr(resp, "text", ""))
    except Exception as exc:
        notes.append(f"{label}数据解析失败({_type_name(exc)})")
        return None


def _parse_sessions(payload: Any) -> list[SessionInfo]:
    if not isinstance(payload, dict):
        return []
    raw_assignments = payload.get("assignments")
    if not isinstance(raw_assignments, list):
        return []
    sessions: list[SessionInfo] = []
    for item in raw_assignments:
        if not isinstance(item, dict):
            continue
        proxy = item.get("runtimeProxyInfo")
        if not isinstance(proxy, dict):
            proxy = {}
        # 只取 tokenExpiresInSeconds；proxy 里的 token / url 一律不读取、不保存
        token_expires_in = _to_int(proxy.get("tokenExpiresInSeconds"))
        sessions.append(
            SessionInfo(
                accelerator=_norm_accelerator(item.get("accelerator")),
                endpoint=str(item.get("endpoint") or ""),
                variant=_norm_variant(item.get("variant")),
                machine_shape=_norm_shape(item.get("machineShape")),
                token_expires_in=token_expires_in,
            )
        )
    return sessions


# ---------------------------------------------------------------------------
# 认证失败识别（供 GUI / grabber 判断是否需要重新登录）
# ---------------------------------------------------------------------------
# 与 fetch_status 产生的错误/备注字符串一一对应的认证失败标记：
#   - 凭据缺失 / 凭据读取失败 / 凭据格式错误 / 凭据无效（keyring 里没有或解析失败）
#   - RefreshError / invalid_grant / invalid_token / invalid_client /
#     invalid_credentials / unauthorized_client / unauthorized / unauthenticated /
#     invalid_rapt / access_denied（OAuth 刷新的认证异常名）
#   - HTTP 401 / HTTP 403（tokeninfo 或 tunnel 接口返回）：一律视为需要重新登录
#   - 登录校验失败(HTTP 400)：tokeninfo 对无效 / 过期 token 返回 400
#   - 裸 "token 刷新失败" / "登录校验失败"（无异常名或状态码）
#   - 历史 / 通用文案 "认证失败"
# 明确不算认证失败：HTTP 429、HTTP 5xx、连接超时 / ConnectionError 等瞬时错误。
_AUTH_TEXT_RE = re.compile(
    r"认证失败"
    r"|凭据缺失"
    r"|凭据读取失败"
    r"|凭据格式错误"
    r"|凭据无效"
    r"|HTTP\s*(?:401|403)(?!\d)"
    r"|登录校验失败\s*\(\s*HTTP\s*400\s*\)"
    r"|RefreshError"
    r"|invalid_grant"
    r"|invalid_token"
    r"|invalid_client"
    r"|invalid_credentials"
    r"|unauthorized_client"
    r"|unauthorized"
    r"|unauthenticated"
    r"|invalid_rapt"
    r"|access_denied"
    r"|token\s*刷新失败(?=\s*$|\s*[;；])"
    r"|登录校验失败(?=\s*$|\s*[;；])",
    re.IGNORECASE,
)


def is_auth_error(error_text: str) -> bool:
    """判断一条错误 / 备注文本是否表示认证失败（重新登录即可修复）。

    仅做字符串模式匹配，不访问网络、不解析响应体、不接触任何 token。
    空字符串 / None 返回 False；429、5xx、超时、连接错误等瞬时故障返回 False。
    """
    if not isinstance(error_text, str) or not error_text:
        return False
    return bool(_AUTH_TEXT_RE.search(error_text))


def _set_error(st: AccountStatus, text: str) -> None:
    st.error = text
    st.needs_login = is_auth_error(text)


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------
def _fill_status(account: Account, st: AccountStatus) -> None:
    # 1) 读取 keyring 凭据（只读，不写回）
    keyring_user = getattr(account, "keyring_user", "")
    if not isinstance(keyring_user, str) or not keyring_user:
        _set_error(st, "凭据缺失")
        return
    try:
        raw = keyring.get_password(KEYRING_SERVICE, keyring_user)
    except Exception as exc:
        _set_error(st, f"凭据读取失败({_type_name(exc)})")
        return
    if not raw:
        _set_error(st, "凭据缺失")
        return
    try:
        info = json.loads(raw)
    except Exception as exc:
        _set_error(st, f"凭据格式错误({_type_name(exc)})")
        return
    if not isinstance(info, dict):
        _set_error(st, "凭据格式错误")
        return
    try:
        creds = Credentials.from_authorized_user_info(info)
    except Exception as exc:
        _set_error(st, f"凭据无效({_type_name(exc)})")
        return

    # 2) 必要时先刷新 access token（只改内存对象）
    try:
        needs_refresh = (not creds.token) or bool(creds.expired)
    except Exception:
        needs_refresh = not creds.token
    if needs_refresh:
        try:
            _refresh(creds)
        except Exception as exc:
            _set_error(st, f"token 刷新失败({_type_name(exc)})")
            return
        if not creds.token:
            _set_error(st, "token 刷新失败")
            return

    # 3) tokeninfo：校验登录并取邮箱 / 剩余秒数
    status, data, exc_name = _query_tokeninfo(creds.token or "")
    if status in (400, 401):
        # token 可能已被吊销或刚过期：强制刷新一次再重试
        try:
            _refresh(creds)
        except Exception as exc:
            _set_error(st, f"token 刷新失败({_type_name(exc)})")
            return
        status, data, exc_name = _query_tokeninfo(creds.token or "")

    if status != 200 or data is None:
        if exc_name:
            _set_error(st, f"登录校验失败({exc_name})")
        elif status:
            _set_error(st, f"登录校验失败(HTTP {status})")
        else:
            _set_error(st, "登录校验失败")
        return

    st.ok = True
    st.email = str(data.get("email") or "").strip()
    expires_in = _to_float(data.get("expires_in"))
    if expires_in is None:
        expires_in = _expiry_from_creds(creds)
    st.token_expires_in = expires_in

    # 4/5) Colab tunnel 接口：配额资格 + 运行中会话
    notes: list[str] = []
    ccu_data: Any = None
    assignments_data: Any = None
    sess: AuthorizedSession | None = None
    try:
        sess = AuthorizedSession(
            creds,
            max_refresh_attempts=1,
            auth_request=_timeout_request(API_TIMEOUT),
        )
    except Exception as exc:
        notes.append(f"会话创建失败({_type_name(exc)})")
    if sess is not None:
        try:
            ccu_data = _get_json(sess, CCU_INFO_URL, "配额", notes)
            assignments_data = _get_json(sess, ASSIGNMENTS_URL, "会话", notes)
        finally:
            try:
                sess.close()
            except Exception:
                pass

    if isinstance(ccu_data, dict):
        balance = _to_float(ccu_data.get("currentBalance"))
        hourly_rate = _to_float(ccu_data.get("consumptionRateHourly"))
        st.balance = balance
        st.hourly_rate = hourly_rate
        st.assignments_count = _to_int(ccu_data.get("assignmentsCount"))
        st.eligible_gpus = _to_str_list(ccu_data.get("eligibleGpus"))
        st.ineligible_gpus = _to_str_list(ccu_data.get("ineligibleGpus"))
        st.eligible_tpus = _to_str_list(ccu_data.get("eligibleTpus"))
        st.ineligible_tpus = _to_str_list(ccu_data.get("ineligibleTpus"))
        if balance is not None and hourly_rate is not None and hourly_rate > 0:
            st.hours_remaining = balance / hourly_rate
        else:
            st.hours_remaining = None

    if assignments_data is not None:
        st.sessions = _parse_sessions(assignments_data)

    if notes:
        st.error = "; ".join(notes)
        st.needs_login = is_auth_error(st.error)


def fetch_status(account: Account) -> AccountStatus:
    """同步查询单个账号的状态；任何异常都捕获后返回 ok=False 的 AccountStatus。"""
    account_id = ""
    try:
        account_id = str(getattr(account, "id", "") or "")
    except Exception:
        account_id = ""

    st = AccountStatus(account_id=account_id, ok=False)
    try:
        _fill_status(account, st)
    except Exception as exc:
        st.ok = False
        _set_error(st, f"查询失败({_type_name(exc)})")
    st.fetched_at = time.time()
    return st


__all__ = ["SessionInfo", "AccountStatus", "fetch_status", "is_auth_error"]
