"""Colab 多账号监控工具 —— 「自动抢 GPU」每账号配置面板（ttk.Frame）。

只依赖标准库 tkinter/ttk 与同目录 ``config.py``，不负责磁盘持久化；
持久化由调用方（gui.py）通过 ``on_change`` 回调或主动调用 ``read()`` 完成。

用法::

    panel = AccountConfigPanel(parent, "acct1", on_change=handler)
    panel.load(cfg)          # 填入控件（不触发 on_change）
    cfg2 = panel.read()      # 读出并校验（非法抛 ValueError）
    panel.set_enabled(True)  # 程序化勾选，不触发 on_change
"""

from __future__ import annotations

import math
import re
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk
from typing import Callable, Optional

from config import AccountConfig, GPU_CHOICES, TPU_CHOICES
from rates import format_rate

ACCEL_CHOICES = GPU_CHOICES + TPU_CHOICES  # 下拉框显示选项

# 校验范围（下限与 config.AccountConfig.validate 保持一致）
RETRY_MIN = 1.0
RETRY_MAX = 3600.0
BALANCE_MIN = 0.0
BALANCE_MAX = 100000.0
TIMEOUT_MIN = 5.0
TIMEOUT_MAX = 900.0
SESSION_NAME_MAX_LEN = 32
_SESSION_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,%d}" % SESSION_NAME_MAX_LEN)

# Entry/Spinbox 输入防抖毫秒数
DEBOUNCE_MS = 300

FOOTER_TEXT = "每个账号独立配置；抢卡在后台进行，可随时停止。"
# 目标加速器右侧的估算消耗提示（非官方数值，实际以账号实时速率为准）
RATE_HINT_PREFIX = "参考消耗：≈"
BALANCE_HINT_TEXT = "余额低于此值不抢"


def _fmt_num(value: float) -> str:
    """把数值格式化成适合放进 Entry/Spinbox 的文本（整数不显示 .0）。"""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return str(value)
    if math.isfinite(f) and f.is_integer():
        return str(int(f))
    return repr(f) if math.isfinite(f) else str(f)


class AccountConfigPanel(ttk.Frame):
    """单个账号的「自动抢 GPU」配置面板。"""

    def __init__(
        self,
        parent,
        account_id: str,
        on_change: Optional[Callable[[AccountConfig], None]] = None,
    ):
        super().__init__(parent)
        self.account_id: str = str(account_id)
        self.on_change: Optional[Callable[[AccountConfig], None]] = on_change

        self._loading: bool = False
        self._after_id: Optional[str] = None

        # ---------------------------------------------------------- 变量
        self.enabled_var = tk.BooleanVar(master=self, value=False)
        self.batch_var = tk.BooleanVar(master=self, value=True)
        self.accel_var = tk.StringVar(master=self, value="T4")
        self.session_var = tk.StringVar(master=self, value="grab")
        self.retry_var = tk.StringVar(master=self, value="15")
        self.balance_var = tk.StringVar(master=self, value="0")
        self.timeout_var = tk.StringVar(master=self, value="120")
        self.check_elig_var = tk.BooleanVar(master=self, value=True)
        self.high_mem_var = tk.BooleanVar(master=self, value=False)

        # ---------------------------------------------------------- 字体
        try:
            base_font = tkfont.nametofont("TkDefaultFont")
            small_font = base_font.copy()
            base_size = int(base_font.cget("size"))
            if base_size > 0:
                small_font.configure(size=max(9, base_size - 2))
            elif base_size < 0:
                small_font.configure(size=min(-9, base_size + 2))
        except Exception:
            small_font = None

        # ---------------------------------------------------------- 控件
        self.enabled_check = ttk.Checkbutton(
            self,
            text="启用自动抢卡",
            variable=self.enabled_var,
            command=self._on_toggle,
        )

        self.accel_label = ttk.Label(self, text="目标加速器")
        self.accel_combo = ttk.Combobox(
            self,
            textvariable=self.accel_var,
            values=list(ACCEL_CHOICES),
            state="readonly",
            width=10,
        )
        self.accel_combo.bind(
            "<<ComboboxSelected>>", self._on_immediate, add="+"
        )
        # 估算消耗提示：跟随所选加速器即时更新
        self.rate_hint = ttk.Label(
            self,
            text=self._rate_hint_text("T4"),
            foreground="gray",
            font=small_font,
        )

        self.session_label = ttk.Label(self, text="会话名")
        self.session_entry = ttk.Entry(
            self, textvariable=self.session_var, width=18
        )

        self.retry_label = ttk.Label(self, text="重试间隔(秒)")
        self.retry_spin = ttk.Spinbox(
            self,
            from_=RETRY_MIN,
            to=RETRY_MAX,
            increment=1,
            textvariable=self.retry_var,
            width=10,
        )

        self.balance_label = ttk.Label(self, text="余额门槛(CU)")
        self.balance_spin = ttk.Spinbox(
            self,
            from_=BALANCE_MIN,
            to=BALANCE_MAX,
            increment=1,
            textvariable=self.balance_var,
            width=10,
        )
        self.balance_hint = ttk.Label(
            self,
            text=BALANCE_HINT_TEXT,
            foreground="gray",
            font=small_font,
        )

        self.timeout_label = ttk.Label(self, text="单次超时(秒)")
        self.timeout_spin = ttk.Spinbox(
            self,
            from_=TIMEOUT_MIN,
            to=TIMEOUT_MAX,
            increment=5,
            textvariable=self.timeout_var,
            width=10,
        )

        self.batch_check = ttk.Checkbutton(
            self,
            text="参与「一键抢卡（全部）」批量抢卡",
            variable=self.batch_var,
            command=self._on_toggle,
        )
        self.check_elig_check = ttk.Checkbutton(
            self,
            text="抢前检查 GPU/TPU 资格",
            variable=self.check_elig_var,
            command=self._on_toggle,
        )
        self.high_mem_check = ttk.Checkbutton(
            self,
            text="申请高内存 (--high-mem)",
            variable=self.high_mem_var,
            command=self._on_toggle,
        )

        self.footer_label = ttk.Label(
            self,
            text=FOOTER_TEXT,
            foreground="gray",
            font=small_font,
        )

        # ---------------------------------------------------------- 布局
        # 4 列：0=标签1, 1=控件1, 2=标签2/提示, 3=控件2（吸收剩余宽度）
        # 7 行紧凑排布（数值项两两同行），保证最小窗口 1000x660 下
        # 右侧配置面板不挤占上方表格的高度。
        self.columnconfigure(0, weight=0)
        self.columnconfigure(1, weight=0)
        self.columnconfigure(2, weight=0)
        self.columnconfigure(3, weight=1)
        pad = {"padx": 4, "pady": 1}

        # 第 0 行：启用自动抢卡 + 参与批量抢卡并排
        self.enabled_check.grid(
            row=0, column=0, columnspan=2, sticky="w", padx=4, pady=(3, 1)
        )
        self.batch_check.grid(
            row=0, column=2, columnspan=2, sticky="w", padx=(8, 4), pady=(3, 1)
        )

        # 第 1 行：目标加速器 + 估算消耗提示（同行右侧）
        self.accel_label.grid(row=1, column=0, sticky="w", **pad)
        self.accel_combo.grid(row=1, column=1, sticky="w", **pad)
        self.rate_hint.grid(
            row=1, column=2, columnspan=2, sticky="w", padx=(8, 4), pady=1
        )

        # 第 2 行：会话名（跨到最右）
        self.session_label.grid(row=2, column=0, sticky="w", **pad)
        self.session_entry.grid(
            row=2, column=1, columnspan=3, sticky="ew", **pad
        )

        # 第 3 行：重试间隔 + 余额门槛
        self.retry_label.grid(row=3, column=0, sticky="w", **pad)
        self.retry_spin.grid(row=3, column=1, sticky="w", **pad)
        self.balance_label.grid(row=3, column=2, sticky="w", **pad)
        self.balance_spin.grid(row=3, column=3, sticky="w", **pad)

        # 第 4 行：单次超时 + 余额门槛提示
        self.timeout_label.grid(row=4, column=0, sticky="w", **pad)
        self.timeout_spin.grid(row=4, column=1, sticky="w", **pad)
        self.balance_hint.grid(
            row=4, column=2, columnspan=2, sticky="w", padx=(8, 4), pady=1
        )

        # 第 5 行：两个选项勾选并排
        self.check_elig_check.grid(
            row=5, column=0, columnspan=2, sticky="w", padx=4, pady=(4, 1)
        )
        self.high_mem_check.grid(
            row=5, column=2, columnspan=2, sticky="w", padx=(8, 4), pady=(4, 1)
        )

        self.footer_label.grid(
            row=6, column=0, columnspan=4, sticky="w", padx=4, pady=(3, 1)
        )

        # ---------------------------------------------------------- 绑定
        for w in (self.session_entry, self.retry_spin, self.balance_spin, self.timeout_spin):
            w.bind("<KeyRelease>", self._schedule_notify, add="+")
            w.bind("<FocusOut>", self._on_focus_out, add="+")
            w.bind("<Return>", self._on_focus_out, add="+")

        self.session_var.trace_add("write", self._schedule_notify)
        self.retry_var.trace_add("write", self._schedule_notify)
        self.balance_var.trace_add("write", self._schedule_notify)
        self.timeout_var.trace_add("write", self._schedule_notify)

        # 初始展示默认值（与 AccountConfig 默认一致）
        self.load(AccountConfig(id=self.account_id))

    # ================================================================ 公共接口
    def load(self, cfg: AccountConfig) -> None:
        """把 cfg 填入控件；加载期间不触发 on_change。"""
        if not isinstance(cfg, AccountConfig):
            raise TypeError(f"cfg 必须是 AccountConfig: {cfg!r}")
        self._cancel_pending()
        prev_loading = self._loading
        self._loading = True
        try:
            accel = cfg.accelerator if cfg.accelerator in ACCEL_CHOICES else "T4"
            self.accel_var.set(accel)
            self.enabled_var.set(bool(cfg.enabled))
            self.batch_var.set(bool(getattr(cfg, "batch", True)))
            self.session_var.set(str(cfg.session_name))
            self.retry_var.set(_fmt_num(cfg.retry_interval))
            self.balance_var.set(_fmt_num(cfg.min_balance))
            self.timeout_var.set(_fmt_num(cfg.timeout))
            self.check_elig_var.set(bool(cfg.check_eligibility))
            self.high_mem_var.set(bool(cfg.high_mem))
            self._update_rate_hint(accel)
        finally:
            self._loading = prev_loading

    def read(self) -> AccountConfig:
        """从控件读出并校验；非法时抛 ValueError（中文说明）。"""
        raw_accel = self.accel_var.get()
        accel = raw_accel.strip()
        if accel not in ACCEL_CHOICES:
            raise ValueError(
                f"未知的加速器: {raw_accel!r}，可选: {', '.join(ACCEL_CHOICES)}"
            )
        is_tpu = accel in TPU_CHOICES

        raw_session = self.session_var.get()
        if not raw_session or not raw_session.strip():
            raise ValueError("会话名不能为空")
        if not _SESSION_NAME_RE.fullmatch(raw_session):
            raise ValueError(
                f"会话名只能包含字母、数字、- 和 _，长度 1~{SESSION_NAME_MAX_LEN}"
                f"（当前: {raw_session!r}）"
            )

        retry = self._parse_number(self.retry_var.get(), "重试间隔")
        if retry < RETRY_MIN:
            raise ValueError(f"重试间隔不能小于 {_fmt_num(RETRY_MIN)} 秒")

        balance = self._parse_number(self.balance_var.get(), "余额门槛")
        if balance < BALANCE_MIN:
            raise ValueError(f"余额门槛不能小于 {_fmt_num(BALANCE_MIN)}")

        timeout = self._parse_number(self.timeout_var.get(), "单次超时")
        if timeout < TIMEOUT_MIN:
            raise ValueError(f"单次超时不能小于 {_fmt_num(TIMEOUT_MIN)} 秒")

        return AccountConfig(
            id=self.account_id,
            enabled=bool(self.enabled_var.get()),
            batch=bool(self.batch_var.get()),
            accelerator=accel,
            is_tpu=is_tpu,
            session_name=raw_session,
            retry_interval=retry,
            min_balance=balance,
            check_eligibility=bool(self.check_elig_var.get()),
            high_mem=bool(self.high_mem_var.get()),
            timeout=timeout,
        )

    def set_enabled(self, enabled: bool) -> None:
        """程序化修改 enabled 勾选状态，不改其它字段，不触发 on_change。"""
        prev_loading = self._loading
        self._loading = True
        try:
            self.enabled_var.set(bool(enabled))
        finally:
            self._loading = prev_loading

    def set_batch(self, batch: bool) -> None:
        """程序化修改「参与批量抢卡」勾选状态，不触发 on_change。"""
        prev_loading = self._loading
        self._loading = True
        try:
            self.batch_var.set(bool(batch))
        finally:
            self._loading = prev_loading

    # ================================================================ 费率提示
    @staticmethod
    def _rate_hint_text(accelerator: str) -> str:
        rate = format_rate(accelerator)
        if rate == "—":
            return f"{RATE_HINT_PREFIX}—（估算）"
        return f"{RATE_HINT_PREFIX}{rate[1:]}（估算）"

    def _update_rate_hint(self, accelerator: str | None = None) -> None:
        accel = accelerator if accelerator is not None else self.accel_var.get()
        text = self._rate_hint_text(accel)
        try:
            self.rate_hint.configure(text=text)
        except Exception:
            pass

    # ================================================================ 事件处理
    def _on_toggle(self) -> None:
        """Checkbutton command 回调。"""
        self._notify_now()

    def _on_immediate(self, _event=None) -> None:
        """Combobox 选中 / 回车等需要立即回调的事件。"""
        self._update_rate_hint()
        self._notify_now()

    def _on_focus_out(self, _event=None) -> None:
        """失焦/回车：若有挂起的防抖回调则立刻执行。"""
        if self._after_id is not None:
            self._notify_now()

    def _schedule_notify(self, *_args) -> None:
        """变量变化：取消前一次定时器，DEBOUNCE_MS 后回调。"""
        if self._loading:
            return
        self._cancel_pending()
        try:
            self._after_id = self.after(DEBOUNCE_MS, self._fire_pending)
        except tk.TclError:
            self._after_id = None

    def _fire_pending(self) -> None:
        self._after_id = None
        self._notify_now()

    def _cancel_pending(self) -> None:
        if self._after_id is not None:
            try:
                self.after_cancel(self._after_id)
            except tk.TclError:
                pass
            self._after_id = None

    def _notify_now(self) -> None:
        """校验通过后调用 on_change；校验失败则不回调。"""
        self._cancel_pending()
        if self._loading:
            return
        cb = self.on_change
        if cb is None:
            return
        try:
            cfg = self.read()
        except ValueError:
            return
        cb(cfg)

    # ================================================================ 工具
    @staticmethod
    def _parse_number(raw: str, label: str) -> float:
        text = (raw or "").strip()
        if not text:
            raise ValueError(f"{label}不能为空")
        try:
            value = float(text)
        except (TypeError, ValueError):
            raise ValueError(f"{label}必须是数字（当前: {raw!r}）") from None
        if not math.isfinite(value):
            raise ValueError(f"{label}必须是有限数字（当前: {raw!r}）")
        return value

    def destroy(self) -> None:
        self._cancel_pending()
        super().destroy()


__all__ = [
    "ACCEL_CHOICES",
    "AccountConfigPanel",
    "DEBOUNCE_MS",
    "FOOTER_TEXT",
    "RATE_HINT_PREFIX",
]
