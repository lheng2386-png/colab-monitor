"""Colab 加速器单位消耗额度（CU/h）参考估算表。

背景：``colab_cli`` 与 ccu-info 接口都没有提供官方的「每小时消耗多少额度」表，
本模块提供一份**自建的、估算性质的**参考值，用于界面展示与粗略比较：

- 每个加速器每小时消耗的 compute units（CU）以 ``DEFAULT_RATES`` 给出；
- 这些数值是社区常见说法 / 经验估算（Colab Pro 口径），**不是官方数值**，
  实际消耗取决于 Colab 套餐、地区、时段与账号状态；
- 权威数值始终是账号真实使用速率（应用内实时显示的实际消耗）；
- 用户可在 ``~/.config/colab-monitor/rates.json`` 中覆盖，例如::

      {"T4": 1.2, "A100": 8.0, "TPU V5E1": 2.5}

  文件不存在 / 非法 JSON / 非正数 / 非有限数一律忽略，本模块任何函数都不抛异常。

本模块只依赖标准库，不导入 Tk，便于单元测试与复用。
"""

from __future__ import annotations

import json
import math
import os
from typing import Any, Iterable

# 默认估算值：加速器 -> 每小时约消耗的 compute units（CU/h）。
# 键名仅作展示；查找时会先做规范化（大小写不敏感、"TPU " 前缀可省略）。
DEFAULT_RATES: dict[str, float] = {
    "CPU": 0.3,
    "T4": 1.5,
    "L4": 3.5,
    "G4": 3.5,
    "A100": 9.5,
    "H100": 19.0,
    "TPU V5E1": 3.0,
    "TPU V6E1": 5.0,
}

# 用户覆盖文件路径（JSON 对象：{"T4": 1.5, ...}）。
RATES_OVERRIDES_PATH = "~/.config/colab-monitor/rates.json"

# 界面展示用说明文案：明确告知用户这些是估算值、可覆盖、以实际为准。
RATE_NOTE = (
    "≈ CU/h 为估算参考值（非官方数据），实际消耗随 Colab 套餐、地区、时段而异；"
    "以账号实际使用速率为准，可在 ~/.config/colab-monitor/rates.json 中覆盖。"
)

# 未知加速器时的占位符。
_UNKNOWN_MARK = "—"


def _normalize_accelerator(accelerator: Any) -> str:
    """把加速器名称规范化为查找键。

    - 去除首尾空白，大小写不敏感；
    - ``-`` / ``_`` 视作空格，多个空格合并；
    - 去掉 ``TPU`` 前缀（因此 ``V5E1``、``tpu v5e1``、``TPU V5E1`` 等价）。
    """
    if not isinstance(accelerator, str):
        return ""
    text = accelerator.strip().upper().replace("-", " ").replace("_", " ")
    tokens = [t for t in text.split() if t]
    if len(tokens) > 1 and tokens[0] == "TPU":
        tokens = tokens[1:]
    return " ".join(tokens)


def _valid_rate(value: Any) -> float | None:
    """校验速率值：必须是有限的、严格大于 0 的数值（排除 bool）。"""
    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    try:
        rate = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(rate) or rate <= 0:
        return None
    return rate


def _format_number(value: float) -> str:
    """数字格式化：去掉多余的 0（1.5 -> "1.5"，19.0 -> "19"）。"""
    return f"{value:g}"


# 规范化后的默认表（仅内部使用；展示名另存）。
_DEFAULT_NORMALIZED: dict[str, float] = {}
# 规范化键 -> 展示名（保留 DEFAULT_RATES 中原始写法，如 "TPU V5E1"）。
_DISPLAY_NAMES: dict[str, str] = {}
for _key, _rate in DEFAULT_RATES.items():
    _norm = _normalize_accelerator(_key)
    if _norm:
        _DEFAULT_NORMALIZED[_norm] = _valid_rate(_rate) or 0.0
        _DISPLAY_NAMES[_norm] = _key.strip()


def default_rates() -> dict[str, float]:
    """返回默认估算表的副本（修改返回值不会影响模块内数据）。"""
    return dict(DEFAULT_RATES)


def _normalize_overrides(overrides: dict | None) -> dict[str, float]:
    """把覆盖表规范化并过滤非法项；任何异常都吞掉并返回已收集的有效项。"""
    result: dict[str, float] = {}
    if not isinstance(overrides, dict):
        return result
    try:
        items = list(overrides.items())
    except Exception:
        return result
    for key, value in items:
        norm = _normalize_accelerator(key)
        if not norm:
            continue
        rate = _valid_rate(value)
        if rate is None:
            continue
        result[norm] = rate
    return result


def rate_for(accelerator: str, overrides: dict | None = None) -> float | None:
    """查询某加速器每小时约消耗的 CU。

    - 规范化后先查 ``overrides``（有效正数优先），再查默认估算表；
    - ``overrides`` 中非法值会被忽略并回退到默认值；
    - 未知加速器或非法输入返回 ``None``（不抛异常）。
    """
    norm = _normalize_accelerator(accelerator)
    if not norm:
        return None
    if overrides:
        override_map = _normalize_overrides(overrides)
        if norm in override_map:
            return override_map[norm]
    return _DEFAULT_NORMALIZED.get(norm)


def format_rate(accelerator: str, overrides: dict | None = None) -> str:
    """格式化单个加速器的速率，如 ``"≈1.5 CU/h"``；未知时返回 ``"—"``。"""
    rate = rate_for(accelerator, overrides)
    if rate is None:
        return _UNKNOWN_MARK
    return f"≈{_format_number(rate)} CU/h"


def _display_name(accelerator: str) -> str:
    """展示用名称：优先使用 DEFAULT_RATES 的原始写法，TPU 保持 "TPU V5E1"。"""
    norm = _normalize_accelerator(accelerator)
    if norm in _DISPLAY_NAMES:
        return _DISPLAY_NAMES[norm]
    text = accelerator.strip() if isinstance(accelerator, str) else ""
    return text.upper() if text else norm


def rates_summary(
    accelerators: Iterable[str], overrides: dict | None = None
) -> str:
    """把多个加速器汇总为一行，如 ``"T4 ≈1.5 · A100 ≈9.5 CU/h"``。

    - 未知加速器会被跳过；重复项只保留一次（保持首次出现的顺序）；
    - 没有任何已知项（或输入非法）时返回 ``"—"``。
    """
    if accelerators is None or isinstance(accelerators, (str, bytes)):
        # 避免把单个字符串按字符拆开
        if isinstance(accelerators, str):
            accelerators = [accelerators]
        else:
            return _UNKNOWN_MARK
    parts: list[str] = []
    seen: set[str] = set()
    try:
        iterator = iter(accelerators)
    except TypeError:
        return _UNKNOWN_MARK
    for accelerator in iterator:
        norm = _normalize_accelerator(accelerator)
        if not norm or norm in seen:
            continue
        rate = rate_for(accelerator, overrides)
        if rate is None:
            continue
        seen.add(norm)
        parts.append(f"{_display_name(accelerator)} ≈{_format_number(rate)}")
    if not parts:
        return _UNKNOWN_MARK
    return " · ".join(parts) + " CU/h"


def load_overrides(path: str | None = None) -> dict[str, float]:
    """读取用户覆盖的速率表（只读）。

    默认路径为 ``~/.config/colab-monitor/rates.json``，内容形如::

        {"T4": 1.5, "A100": 8.0, "TPU V5E1": 2.5}

    - 文件不存在、不可读、非法 JSON、顶层不是对象 -> 返回 ``{}``；
    - 只接受有限的正数，其余条目（字符串、布尔、0、负数、NaN/Inf）忽略；
    - 键名会规范化为查找键（与 ``rate_for`` 一致）；
    - 任何情况下都不抛异常。
    """
    target = RATES_OVERRIDES_PATH if path is None else path
    if not target or not isinstance(target, (str, os.PathLike)):
        return {}
    try:
        expanded = os.path.expanduser(os.fspath(target))
        with open(expanded, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, TypeError):
        return {}
    except Exception:
        # 兜底：任何意外异常都不影响主流程
        return {}
    if not isinstance(data, dict):
        return {}
    return _normalize_overrides(data)


__all__ = [
    "DEFAULT_RATES",
    "RATES_OVERRIDES_PATH",
    "RATE_NOTE",
    "default_rates",
    "rate_for",
    "format_rate",
    "rates_summary",
    "load_overrides",
]
