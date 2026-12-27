#!/usr/bin/env python3
"""Colab 多账号只读诊断脚本（命令行，不启动 GUI）。

用法::

    /Users/Apple/colabcli/bin/python3.12 ~/Desktop/colab-monitor/probe.py [--json] [acct1 acct2 ...]

不指定账号 id 时检查全部已发现账号。脚本只读取状态并打印表格/JSON，
绝不打印 keychain 中的 token 明文（输出前会递归脱敏任何 token/secret 字段）。
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import sys
from typing import Any

# 允许从任意目录运行：把脚本自身目录加入 sys.path
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from accounts import discover_accounts  # noqa: E402

try:
    from status import fetch_status  # noqa: E402
except Exception as _exc:  # pragma: no cover - status.py 尚未就绪时给出友好提示
    fetch_status = None  # type: ignore[assignment]
    _STATUS_IMPORT_ERROR: Exception | None = _exc
else:
    _STATUS_IMPORT_ERROR = None


# ---------------------------------------------------------------------------
# 脱敏：任何看起来像 token/secret 的字段都不输出
# ---------------------------------------------------------------------------
_SAFE_TOKEN_SUBSTRINGS = (
    "remaining",
    "expire",
    "left",
    "ttl",
    "valid",
    "seconds",
    "minutes",
    "hours",
)
_SECRET_SUBSTRINGS = ("token", "secret", "password", "cookie", "authorization", "credential")

# 自由文本值里的 token 形态（异常信息、备注、endpoint 等），一律替换为 ***：
#   - ya29.* / 1//*（Google OAuth access / refresh token）
#   - "Bearer <token>"
#   - token= / auth= / access_token= 等查询参数
#   - 任意长度 >= 32 的连续 token 形态字符串（base64url / JWT 等不透明长串）
_TOKEN_TEXT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"ya29\.[A-Za-z0-9._\-]+"), "***"),
    (re.compile(r"1//[A-Za-z0-9._\-]+"), "***"),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._\-]+"), r"\1***"),
    (
        re.compile(
            r"(?i)(?<![A-Za-z0-9_])"
            r"(access_token|refresh_token|id_token|token|auth)=[^&\s'\"]+"
        ),
        r"\1=***",
    ),
    (
        re.compile(
            r"(?<![A-Za-z0-9._\-])[A-Za-z0-9._\-]{32,}(?![A-Za-z0-9._\-])"
        ),
        "***",
    ),
]


def _scrub_text(text: str) -> str:
    """把自由文本里形似 token 的片段替换为 ***。"""
    out = text
    for pattern, repl in _TOKEN_TEXT_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def _is_secret_key(key: Any) -> bool:
    if not isinstance(key, str):
        return False
    kl = key.lower()
    if "token" in kl:
        # 只保留「剩余/过期时间/是否有效」这类非敏感数字或布尔字段
        # 注意：不能用 "ok" 做白名单子串判断（"ok" 是 "token" 的子串）
        if any(s in kl for s in _SAFE_TOKEN_SUBSTRINGS):
            return False
        return True
    return any(s in kl for s in _SECRET_SUBSTRINGS)


def _redact(value: Any, depth: int = 0) -> Any:
    """递归转换为可 JSON 序列化的纯 Python 对象，并剔除敏感字段。"""
    if depth > 12:
        return "<...>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _scrub_text(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        try:
            value = dataclasses.asdict(value)
        except Exception:
            value = {f.name: getattr(value, f.name, None) for f in dataclasses.fields(value)}
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if _is_secret_key(ks):
                out[ks] = "<redacted>"
            else:
                out[ks] = _redact(v, depth + 1)
        return out
    if isinstance(value, (list, tuple, set)):
        return [_redact(v, depth + 1) for v in value]
    if dataclasses.is_dataclass(value):
        return _redact(
            {f.name: getattr(value, f.name, None) for f in dataclasses.fields(value)},
            depth + 1,
        )
    # 其他对象：尝试 __dict__，再退化为 str
    if hasattr(value, "__dict__"):
        return _redact(vars(value), depth + 1)
    return _scrub_text(str(value))


# ---------------------------------------------------------------------------
# 字段读取（兼容 dataclass / dict / 不同命名）
# ---------------------------------------------------------------------------
def _to_plain(status: Any) -> dict[str, Any]:
    """把 fetch_status 返回值统一成 dict（含脱敏前的原始结构）。"""
    if status is None:
        return {}
    if isinstance(status, dict):
        return status
    if dataclasses.is_dataclass(status) and not isinstance(status, type):
        try:
            return dataclasses.asdict(status)
        except Exception:
            return {f.name: getattr(status, f.name, None) for f in dataclasses.fields(status)}
    if hasattr(status, "__dict__"):
        return dict(vars(status))
    return {"value": status}


def _find(obj: dict[str, Any], names: tuple[str, ...], *, nested: bool = True) -> Any:
    """按候选字段名在顶层（以及下一层 dict）里查找，返回第一个非 None 的值。"""
    for n in names:
        if n in obj and obj[n] is not None:
            return obj[n]
    if nested:
        for v in obj.values():
            if isinstance(v, dict):
                for n in names:
                    if n in v and v[n] is not None:
                        return v[n]
    return None


def _fmt_duration(seconds: Any) -> str:
    """把秒数格式化为「X小时Y分Z秒」，无法解析时原样返回。"""
    if seconds is None:
        return "-"
    if isinstance(seconds, bool):
        return str(seconds)
    if isinstance(seconds, str):
        return seconds
    try:
        total = int(float(seconds))
    except (TypeError, ValueError, OverflowError):
        return str(seconds)
    if total < 0:
        return f"已过期 ({total}s)"
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} 小时 {m} 分 {s} 秒"
    if m:
        return f"{m} 分 {s} 秒"
    return f"{s} 秒"


def _fmt_hours(hours: Any) -> str:
    if hours is None:
        return "-"
    if isinstance(hours, (int, float)) and not isinstance(hours, bool):
        try:
            return f"{float(hours):.2f} 小时"
        except (OverflowError, ValueError):
            return str(hours)
    return str(hours)


def _fmt_num(value: Any, unit: str = "") -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        try:
            return f"{float(value):g}{unit}"
        except (OverflowError, ValueError):
            return str(value)
    return str(value)


def _fmt_list(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, (list, tuple, set)):
        items = [str(x) for x in value]
        return ", ".join(items) if items else "(无)"
    if isinstance(value, str):
        return value or "(无)"
    return str(value)


# 字段别名表：覆盖 status.py 可能采用的命名
_ACCOUNT_ID_NAMES = ("account_id", "id", "acct", "account")
_TOKEN_REMAIN_NAMES = (
    "token_remaining",
    "token_remaining_seconds",
    "token_left",
    "token_ttl",
    "token_expires_in",
    "token_expires_in_seconds",
    "token_valid_for",
)
_EMAIL_NAMES = ("email", "account_email", "user_email")
_LOGIN_OK_NAMES = ("login_ok", "logged_in", "is_logged_in", "login", "auth_ok", "ok")
_BALANCE_NAMES = ("balance", "compute_units", "cu_balance", "credits", "credit_balance")
_RATE_NAMES = ("rate", "consumption_rate", "consumption_rate_hourly", "hourly_rate", "rate_per_hour")
_AVAILABLE_HOURS_NAMES = (
    "available_hours",
    "available_time_hours",
    "available_time",
    "hours_left",
    "hours_remaining",
    "remaining_hours",
    "usable_hours",
)
_ACTIVE_SESSIONS_NAMES = (
    "active_sessions",
    "active_session_count",
    "sessions_count",
    "active_count",
    "assignments_count",
)
_ELIGIBLE_GPU_NAMES = ("eligible_gpu", "eligible_gpus", "gpu_eligible", "gpus", "gpu")
_ELIGIBLE_TPU_NAMES = ("eligible_tpu", "eligible_tpus", "tpu_eligible", "tpus", "tpu")
_SESSION_LIST_NAMES = ("sessions", "active_session_list", "session_list", "assignments")


def _print_session(idx: int, sess: Any) -> None:
    if dataclasses.is_dataclass(sess) and not isinstance(sess, type):
        sess = {f.name: getattr(sess, f.name, None) for f in dataclasses.fields(sess)}
    if not isinstance(sess, dict):
        print(f"    [{idx}] {sess}")
        return
    accelerator = _find(sess, ("accelerator", "gpu", "tpu"), nested=False)
    endpoint = _find(sess, ("endpoint", "runtime_endpoint", "id", "name"), nested=False)
    variant = _find(sess, ("variant", "kind", "type"), nested=False)
    machine_shape = _find(sess, ("machine_shape", "machineShape", "shape"), nested=False)
    token_expires_in = _find(
        sess,
        ("token_expires_in", "token_expires_in_seconds", "tokenExpiresInSeconds", "expires_in"),
        nested=True,
    )
    name = _find(sess, ("session_name", "session", "label"), nested=False)
    parts = []
    if name is not None:
        parts.append(f"name={name}")
    parts.append(f"accelerator={accelerator if accelerator is not None else '-'}")
    parts.append(f"endpoint={endpoint if endpoint is not None else '-'}")
    parts.append(f"variant={variant if variant is not None else '-'}")
    parts.append(f"machine_shape={machine_shape if machine_shape is not None else '-'}")
    if token_expires_in is None:
        parts.append("token_expires_in=-")
    else:
        parts.append(f"token_expires_in={token_expires_in} ({_fmt_duration(token_expires_in)})")
    print(f"    [{idx}] " + "  ".join(parts))


def _safe_error_text(type_name: str, exc: BaseException | None = None) -> str:
    """组合「异常类型名 + 脱敏后的短文本」，供失败说明使用。

    - 默认只返回类型名（绝不输出 str(exc) 原文）。
    - 若异常文本脱敏后仍含任何疑似 token 形态片段，则彻底丢弃文本，只留类型名。
    """
    label = str(type_name or "Exception")
    if exc is None:
        return label
    try:
        raw = str(exc)
    except Exception:
        return label
    if not raw:
        return label
    scrubbed = _scrub_text(" ".join(raw.split()))
    if not scrubbed:
        return label
    if "***" in scrubbed or "<redacted>" in scrubbed:
        # 文本里出现过 token 形态（已被替换）：整段丢弃，只留类型名
        return label
    if len(scrubbed) > 160:
        scrubbed = scrubbed[:159] + "…"
    return f"{label}: {scrubbed}"


def print_text_report(acct: Any, status: Any, error: str | None) -> None:
    print("=" * 78)
    acct_id = getattr(acct, "id", "?")
    label = getattr(acct, "label", "")
    keyring_user = getattr(acct, "keyring_user", "")
    config_path = getattr(acct, "config_path", "")
    header = f"账号 {acct_id}"
    if label:
        header += f" ({label})"
    if keyring_user:
        header += f"  keyring={keyring_user}"
    print(header)
    if config_path:
        print(f"  会话文件 : {config_path}")
    if error:
        print(f"  查询失败 : {_scrub_text(str(error))}")
        return

    data = _redact(_to_plain(status))
    email = _find(data, _EMAIL_NAMES)
    login_ok = _find(data, _LOGIN_OK_NAMES)
    token_remaining = _find(data, _TOKEN_REMAIN_NAMES)
    balance = _find(data, _BALANCE_NAMES)
    rate = _find(data, _RATE_NAMES)
    available_hours = _find(data, _AVAILABLE_HOURS_NAMES)
    active_sessions = _find(data, _ACTIVE_SESSIONS_NAMES)
    eligible_gpu = _find(data, _ELIGIBLE_GPU_NAMES)
    eligible_tpu = _find(data, _ELIGIBLE_TPU_NAMES)
    sessions = _find(data, _SESSION_LIST_NAMES, nested=False)

    print(f"  邮箱      : {email if email is not None else '-'}")
    if login_ok is None:
        print("  登录状态  : -")
    elif isinstance(login_ok, bool):
        print(f"  登录状态  : {'OK' if login_ok else '失败'}")
    else:
        print(f"  登录状态  : {login_ok}")
    print(f"  token剩余 : {_fmt_duration(token_remaining)}")
    print(f"  余额      : {_fmt_num(balance, ' CU')}")
    print(f"  速率      : {_fmt_num(rate, ' CU/小时')}")
    print(f"  可用时长  : {_fmt_hours(available_hours)}")
    if active_sessions is None and isinstance(sessions, (list, tuple, set)):
        active_sessions = len(sessions)
    print(f"  活跃会话  : {_fmt_num(active_sessions)}")
    print(f"  可用GPU   : {_fmt_list(eligible_gpu)}")
    print(f"  可用TPU   : {_fmt_list(eligible_tpu)}")

    if not sessions:
        print("  会话      : (无)")
    elif isinstance(sessions, (list, tuple)):
        print(f"  会话      : {len(sessions)} 个")
        for i, sess in enumerate(sessions, 1):
            _print_session(i, sess)
    elif isinstance(sessions, dict):
        items = list(sessions.items())
        print(f"  会话      : {len(items)} 个")
        for i, (k, sess) in enumerate(items, 1):
            if isinstance(sess, dict) and "name" not in sess and "session_name" not in sess:
                sess = {"name": k, **sess}
            _print_session(i, sess)
    else:
        print(f"  会话      : {sessions}")

    # 其他未映射的顶层字段（脱敏后显示，便于排查字段命名变化）
    known = set(
        _EMAIL_NAMES
        + _LOGIN_OK_NAMES
        + _TOKEN_REMAIN_NAMES
        + _BALANCE_NAMES
        + _RATE_NAMES
        + _AVAILABLE_HOURS_NAMES
        + _ACTIVE_SESSIONS_NAMES
        + _ELIGIBLE_GPU_NAMES
        + _ELIGIBLE_TPU_NAMES
        + _SESSION_LIST_NAMES
        + _ACCOUNT_ID_NAMES
    )
    extras = {
        k: _redact(v)
        for k, v in data.items()
        if k not in known and v is not None and not isinstance(v, (dict, list))
        and not _is_secret_key(k)
    }
    if extras:
        for k, v in extras.items():
            print(f"  其他.{k}: {v}")


def _match_account(acct: Any, selector: str) -> bool:
    s = selector.strip()
    if not s:
        return False
    candidates = {
        str(getattr(acct, "id", "")),
        str(getattr(acct, "keyring_user", "")),
        str(getattr(acct, "label", "")),
    }
    if s in candidates:
        return True
    # 允许 "1" -> "acct1" / "2" -> "acct2"
    if s.isdigit():
        if f"acct{s}" in candidates:
            return True
    return False


def _call_fetch_status(acct: Any) -> Any:
    assert fetch_status is not None
    try:
        return fetch_status(acct)
    except TypeError as first_err:
        # 兼容 fetch_status(account=...) 之类的签名
        for kw in ("account", "acct", "acc"):
            try:
                return fetch_status(**{kw: acct})  # type: ignore[call-arg]
            except TypeError:
                continue
        raise first_err


def _status_ok(status: Any) -> bool:
    """判断 fetch_status 返回值是否成功（ok=True）；缺失 ok 字段视为失败。"""
    if status is None:
        return False
    if isinstance(status, dict):
        return bool(status.get("ok", False))
    return bool(getattr(status, "ok", False))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="probe.py",
        description="Colab 多账号只读诊断（不启动 GUI，不打印 token）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="以 JSON 输出（dataclasses.asdict，token 字段已脱敏）",
    )
    parser.add_argument(
        "accounts",
        nargs="*",
        metavar="账号id",
        help="要查看的账号 id（如 acct1 acct2）；不指定则查看全部",
    )
    args = parser.parse_args(argv)

    if _STATUS_IMPORT_ERROR is not None:
        # 只输出异常类型名：异常文本可能带 URL/参数（含 token）
        print(
            "错误：无法导入 status.py（"
            f"{type(_STATUS_IMPORT_ERROR).__name__}）。"
            "请确认 status.py 已就绪。",
            file=sys.stderr,
        )
        return 3

    try:
        all_accounts = discover_accounts()
    except Exception as exc:
        print(f"错误：发现账号失败（{type(exc).__name__}）", file=sys.stderr)
        return 2

    if not all_accounts:
        if args.json:
            print("[]")
        else:
            print("未发现任何已配置账号（keychain 中没有 google-colab-cli / oauth_token* 条目）。")
        return 1

    selected = all_accounts
    if args.accounts:
        selected = [a for a in all_accounts if any(_match_account(a, s) for s in args.accounts)]
        missing = [
            s
            for s in args.accounts
            if not any(_match_account(a, s) for a in all_accounts)
        ]
        if missing:
            avail = ", ".join(str(getattr(a, "id", "?")) for a in all_accounts)
            print(
                f"错误：未找到账号 {', '.join(missing)}；已发现: {avail}",
                file=sys.stderr,
            )
            return 2
        if not selected:
            return 2

    results: list[dict[str, Any]] = []
    had_error = False
    for acct in selected:
        status: Any = None
        error: str | None = None
        try:
            status = _call_fetch_status(acct)
        except Exception as exc:  # 单个账号失败不影响其他账号
            # 默认只输出异常类型名；若流程可提供脱敏后的短文本，见 _safe_error_text
            error = _safe_error_text(type(exc).__name__)
            had_error = True
        else:
            if not _status_ok(status):
                had_error = True

        if args.json:
            if error is not None:
                payload: dict[str, Any] = {
                    "id": getattr(acct, "id", None),
                    "keyring_user": getattr(acct, "keyring_user", None),
                    "label": getattr(acct, "label", None),
                    "config_path": getattr(acct, "config_path", None),
                    "error": error,
                }
            else:
                plain = _to_plain(status)
                payload = _redact(plain)
                if isinstance(payload, dict):
                    payload.setdefault("id", getattr(acct, "id", None))
                    payload.setdefault("keyring_user", getattr(acct, "keyring_user", None))
                    payload.setdefault("label", getattr(acct, "label", None))
                    payload.setdefault("config_path", getattr(acct, "config_path", None))
            results.append(payload)
        else:
            print_text_report(acct, status, error)

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2, default=str))
    return 1 if had_error else 0


if __name__ == "__main__":
    sys.exit(main())
