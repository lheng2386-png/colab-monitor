"""Colab 多账号监控工具 —— 每个账号独立的「自动抢 GPU」配置模块。

提供：
- ``GPU_CHOICES`` / ``TPU_CHOICES``：可选加速器清单；
- ``AccountConfig``：单个账号的配置数据类（含类型宽容的反序列化与校验）；
- ``ConfigStore``：线程安全、原子写入（0600 权限）的 JSON 持久化存储。

配置文件格式（默认 ``~/.config/colab-monitor/config.json``）::

    {"version": 1, "accounts": {"acct1": {...}, ...}}
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
from dataclasses import dataclass, replace
from typing import Any

GPU_CHOICES = ["T4", "L4", "G4", "A100", "H100"]
TPU_CHOICES = ["V5E1", "V6E1"]

CONFIG_VERSION = 1
DEFAULT_CONFIG_PATH = "~/.config/colab-monitor/config.json"

# 数值默认值 / 合法下限
_DEFAULT_RETRY_INTERVAL = 15.0
_MIN_RETRY_INTERVAL = 1.0
_DEFAULT_MIN_BALANCE = 0.0
_MIN_MIN_BALANCE = 0.0
_DEFAULT_TIMEOUT = 120.0
_MIN_TIMEOUT = 5.0
_DEFAULT_SESSION_NAME = "grab"
_DEFAULT_ACCELERATOR = "T4"


def _to_bool(value: Any, default: bool) -> bool:
    """把任意输入宽容地转成 bool（注意不能直接用 bool("false")）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and math.isnan(value):
            return default
        return value != 0
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("1", "true", "yes", "y", "on"):
            return True
        if s in ("0", "false", "no", "n", "off", ""):
            return False
    return default


def _to_float(value: Any, default: float) -> float:
    """把任意输入宽容地转成有限 float，失败时返回 default。"""
    if isinstance(value, bool):
        return float(value)
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(result):
        return default
    return result


def _normalize_accelerator(value: Any) -> str:
    """规范化加速器名称：合法则返回标准写法，非法则回退 T4。"""
    if isinstance(value, str):
        s = value.strip().upper()
        if s in GPU_CHOICES or s in TPU_CHOICES:
            return s
    return _DEFAULT_ACCELERATOR


def _is_tpu_model(accelerator: str) -> bool:
    return accelerator in TPU_CHOICES


@dataclass
class AccountConfig:
    """单个账号的自动抢 GPU 配置。"""

    id: str  # 对应 Account.id，如 "acct1"
    enabled: bool = False  # 是否参与自动抢 GPU
    accelerator: str = "T4"  # 目标加速器：GPU_CHOICES 或 TPU_CHOICES 之一
    is_tpu: bool = False  # True 表示 accelerator 是 TPU 型号
    session_name: str = "grab"  # colab new -s 的会话名
    retry_interval: float = 15.0  # 两次尝试之间等待秒数（>=1）
    min_balance: float = 0.0  # 余额门槛（CU）：余额低于它就不抢（>=0）
    check_eligibility: bool = True  # 抢前检查该加速器是否在账号 eligible 列表里
    high_mem: bool = False  # --high-mem
    timeout: float = 120.0  # 单次尝试超时秒数（>=5）

    def __post_init__(self) -> None:
        # 只要加速器是合法型号，就强制 is_tpu 与之一致（TPU→True，GPU→False）。
        self._sync_is_tpu()

    def _sync_is_tpu(self) -> None:
        if isinstance(self.accelerator, str):
            if self.accelerator in TPU_CHOICES:
                self.is_tpu = True
            elif self.accelerator in GPU_CHOICES:
                self.is_tpu = False

    def validate(self) -> None:
        """校验配置是否合法；不合法时抛出 ValueError。"""
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("id 必须是非空字符串")
        if not isinstance(self.enabled, bool):
            raise ValueError("enabled 必须是 bool")
        if not isinstance(self.check_eligibility, bool):
            raise ValueError("check_eligibility 必须是 bool")
        if not isinstance(self.high_mem, bool):
            raise ValueError("high_mem 必须是 bool")
        if not isinstance(self.is_tpu, bool):
            raise ValueError("is_tpu 必须是 bool")
        if not isinstance(self.accelerator, str) or (
            self.accelerator not in GPU_CHOICES
            and self.accelerator not in TPU_CHOICES
        ):
            raise ValueError(
                f"accelerator 非法: {self.accelerator!r}，"
                f"可选: {GPU_CHOICES + TPU_CHOICES}"
            )
        if self.is_tpu != _is_tpu_model(self.accelerator):
            raise ValueError(
                f"is_tpu={self.is_tpu} 与 accelerator={self.accelerator!r} 不一致"
            )
        if not isinstance(self.session_name, str) or not self.session_name.strip():
            raise ValueError("session_name 必须是非空字符串")
        if (
            isinstance(self.retry_interval, bool)
            or not isinstance(self.retry_interval, (int, float))
            or not math.isfinite(self.retry_interval)
            or self.retry_interval < _MIN_RETRY_INTERVAL
        ):
            raise ValueError(
                f"retry_interval 必须是 >= {_MIN_RETRY_INTERVAL} 的有限数值"
            )
        if (
            isinstance(self.min_balance, bool)
            or not isinstance(self.min_balance, (int, float))
            or not math.isfinite(self.min_balance)
            or self.min_balance < _MIN_MIN_BALANCE
        ):
            raise ValueError(
                f"min_balance 必须是 >= {_MIN_MIN_BALANCE} 的有限数值"
            )
        if (
            isinstance(self.timeout, bool)
            or not isinstance(self.timeout, (int, float))
            or not math.isfinite(self.timeout)
            or self.timeout < _MIN_TIMEOUT
        ):
            raise ValueError(f"timeout 必须是 >= {_MIN_TIMEOUT} 的有限数值")

    def to_dict(self) -> dict:
        """序列化为可写入 JSON 的字典。"""
        return {
            "id": self.id,
            "enabled": bool(self.enabled),
            "accelerator": self.accelerator,
            "is_tpu": bool(self.is_tpu),
            "session_name": self.session_name,
            "retry_interval": float(self.retry_interval),
            "min_balance": float(self.min_balance),
            "check_eligibility": bool(self.check_eligibility),
            "high_mem": bool(self.high_mem),
            "timeout": float(self.timeout),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "AccountConfig":
        """从字典构造配置：容忍未知字段/缺失字段，做类型强转与范围修正。

        - 非法 accelerator 回退为 "T4"；
        - accelerator 属于 TPU_CHOICES 时 is_tpu 修正为 True，GPU 强制 False；
        - 数值字段越界时修正到合法下限，无法解析时取默认值。
        """
        if not isinstance(data, dict):
            data = {}

        raw_id = data.get("id", "")
        acc_id = raw_id.strip() if isinstance(raw_id, str) else (
            "" if raw_id is None else str(raw_id)
        )

        accelerator = _normalize_accelerator(data.get("accelerator"))
        is_tpu = _is_tpu_model(accelerator)

        raw_session = data.get("session_name")
        session_name = (
            raw_session.strip() if isinstance(raw_session, str) else ""
        ) or _DEFAULT_SESSION_NAME

        retry_interval = max(
            _MIN_RETRY_INTERVAL,
            _to_float(data.get("retry_interval"), _DEFAULT_RETRY_INTERVAL),
        )
        min_balance = max(
            _MIN_MIN_BALANCE,
            _to_float(data.get("min_balance"), _DEFAULT_MIN_BALANCE),
        )
        timeout = max(
            _MIN_TIMEOUT,
            _to_float(data.get("timeout"), _DEFAULT_TIMEOUT),
        )

        return cls(
            id=acc_id,
            enabled=_to_bool(data.get("enabled"), False),
            accelerator=accelerator,
            is_tpu=is_tpu,
            session_name=session_name,
            retry_interval=retry_interval,
            min_balance=min_balance,
            check_eligibility=_to_bool(data.get("check_eligibility"), True),
            high_mem=_to_bool(data.get("high_mem"), False),
            timeout=timeout,
        )


class ConfigStore:
    """线程安全的配置持久化存储（JSON 文件，原子写入，权限 0600）。"""

    def __init__(self, path: str | None = None):
        raw = path if path is not None else DEFAULT_CONFIG_PATH
        self.path: str = os.path.expanduser(str(raw))
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ 读写
    def load(self) -> dict[str, AccountConfig]:
        """读取全部账号配置；文件不存在/损坏/格式不对时返回 {}。"""
        with self._lock:
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError, TypeError):
                return {}
            if not isinstance(data, dict):
                return {}
            accounts = data.get("accounts")
            if not isinstance(accounts, dict):
                return {}
            result: dict[str, AccountConfig] = {}
            for key, value in accounts.items():
                if not isinstance(key, str) or not key:
                    continue
                if not isinstance(value, dict):
                    continue
                try:
                    cfg = AccountConfig.from_dict({**value, "id": key})
                except Exception:
                    continue
                result[key] = cfg
            return result

    def save(self, cfgs: dict[str, AccountConfig]) -> None:
        """原子写入全部账号配置（临时文件 + os.replace，权限 0600）。"""
        with self._lock:
            accounts: dict[str, dict] = {}
            for key in sorted(cfgs.keys(), key=str):
                cfg = cfgs[key]
                if not isinstance(cfg, AccountConfig):
                    raise TypeError(f"配置值必须是 AccountConfig: {cfg!r}")
                d = cfg.to_dict()
                d["id"] = str(key)
                accounts[str(key)] = d

            payload = {"version": CONFIG_VERSION, "accounts": accounts}
            text = json.dumps(payload, ensure_ascii=False, indent=2)

            abs_path = os.path.abspath(self.path)
            directory = os.path.dirname(abs_path) or "."
            if not os.path.isdir(directory):
                os.makedirs(directory, mode=0o700, exist_ok=True)
                try:
                    os.chmod(directory, 0o700)
                except OSError:
                    pass

            fd, tmp_path = tempfile.mkstemp(
                prefix=".config.", suffix=".tmp", dir=directory
            )
            try:
                try:
                    os.fchmod(fd, 0o600)
                except (AttributeError, OSError):
                    pass
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    fd = -1
                    f.write(text)
                    f.flush()
                    os.fsync(f.fileno())
                os.chmod(tmp_path, 0o600)
                os.replace(tmp_path, abs_path)
                tmp_path = ""
            finally:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                if tmp_path:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass

    # ------------------------------------------------------------ 便捷操作
    def get(self, account_id: str) -> AccountConfig:
        """获取指定账号配置；不存在时返回默认配置。"""
        with self._lock:
            cfg = self.load().get(account_id)
            if cfg is None:
                return AccountConfig(id=account_id)
            return cfg

    def update(self, cfg: AccountConfig) -> None:
        """读-改-写：更新单个账号配置，线程安全。"""
        if not isinstance(cfg, AccountConfig):
            raise TypeError(f"cfg 必须是 AccountConfig: {cfg!r}")
        with self._lock:
            cfg.validate()
            cfgs = self.load()
            cfgs[cfg.id] = replace(cfg)
            self.save(cfgs)

    def reset(self, account_id: str) -> AccountConfig:
        """删除指定账号配置并返回默认配置。"""
        with self._lock:
            cfgs = self.load()
            if account_id in cfgs:
                del cfgs[account_id]
                self.save(cfgs)
            return AccountConfig(id=account_id)


__all__ = [
    "GPU_CHOICES",
    "TPU_CHOICES",
    "CONFIG_VERSION",
    "DEFAULT_CONFIG_PATH",
    "AccountConfig",
    "ConfigStore",
]
