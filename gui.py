"""Colab 多账号监控工具 —— 主窗口（Tkinter / ttk）与后台线程调度。

窗口布局（默认约 1180x840，最小 1000x660，可缩放，浅色主题由 theme.py 提供）：
    * 根窗口按 grid 分三行：工具栏（两行：标题+汇总 / 操作按钮）/ 表格 + 详情 / 日志；
    * 表格行内部再分两行：表格 weight=1（minsize=TABLE_MIN_H）吃掉多余高度，
      详情区 weight=0 始终按内容自然高度完整显示（不用垂直 Panedwindow，
      避免其请求高度被缓存后把详情区压扁）；
    * 详情区用水平 Panedwindow 左右分栏：左只读详情（含「重新登录此账号」按钮），
      右自动抢卡配置（AccountConfigPanel + 开始/停止按钮）。

    功能：
    * 多账号状态刷新（只读）、自动刷新、参考消耗估算（rates.py，仅估算）；
    * 单账号抢卡 / 「一键抢卡（全部）」批量抢卡 / 「全部停止」；
    * 「添加账号」「重新登录此账号」：经由 login.LoginSession 启动 colab_cli 的
      OAuth 子进程，在主线程弹出的 _LoginDialog 中展示授权链接与授权码输入框；
    * 登录失效（AUTH）时自动暂停该账号的抢卡并提示重新登录；
    * 抢卡成功时发送 macOS 桌面通知 + 提示音（仅 macOS，失败忽略）。

线程模型：
    * 所有 Tk 控件只在主线程操作；
    * 账号状态刷新：每个账号一个 daemon 线程调用 ``status.fetch_status``，
      结果放入 ``queue.Queue``，主线程 ``root.after(150, poll_queue)`` 消费；
    * 抢卡：每个账号最多一个 ``grabber.Grabber``，其 ``emit`` 回调只做
      ``queue.put(("grab", event))``，同样由主线程消费并更新界面；
    * 登录：``login.LoginSession`` 的 on_event 回调只做
      ``queue.put(("login", seq, mode, aid, kind, text))``，主线程消费后更新弹窗；
    * 定时刷新用 ``root.after`` 调度，不使用 ``time.sleep``。

安全约定：
    * 不读取/打印/显示任何 token 明文；日志与错误文本均经过 ``redact_text``
      脱敏（邮箱按用户要求直接显示，不脱敏）；
    * 授权链接只显示在登录弹窗中（可复制/用浏览器打开），不写入主窗口日志；
    * 登录子进程输出只显示脱敏摘要；授权码输入框掩码显示、提交后立即清空，
      绝不回显或写入日志/事件；
    * 不在此文件执行真实的 ``colab new``（只在用户点击「开始抢卡」后由 Grabber 负责）。
"""

from __future__ import annotations

import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from dataclasses import replace
from tkinter import font as tkfont
from tkinter import scrolledtext, ttk
from typing import Any, Callable, Optional

import rates
from accounts import Account, add_account, discover_accounts, next_free_index
from config import AccountConfig, ConfigStore
from grabber import GrabEvent, Grabber
from release import DEFAULT_RELEASE_TIMEOUT, ReleaseEvent, ReleaseRunner
from status import AccountStatus, SessionInfo, fetch_status, is_auth_error

try:  # 配置面板由另一个模块提供；缺失时优雅降级为占位提示
    from gui_config import AccountConfigPanel
except ImportError:  # pragma: no cover - 模块缺失时的降级路径
    AccountConfigPanel = None  # type: ignore[assignment]

try:  # 登录会话引擎（仅做定义，导入无副作用）
    from login import LoginSession
except Exception:  # pragma: no cover - 模块缺失/导入失败时优雅降级
    LoginSession = None  # type: ignore[assignment]

try:  # 设计系统（仅做定义，导入无副作用；apply_theme 在 _setup_style 中调用）
    import theme as theme_mod
except Exception:  # pragma: no cover - 模块缺失时走内置旧样式
    theme_mod = None  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
APP_TITLE = "Colab 多账号监控"
WINDOW_SIZE = "1180x840"
MIN_WINDOW_W = 1000
MIN_WINDOW_H = 660
TABLE_MIN_H = 60  # 主表格最小高度（窗口缩到 1000x660 时仍保留表头 + 至少一行可见）
LOG_HEIGHT = 5  # 日志区文本行数
_SESS_TREE_MAX_ROWS = 4  # 左栏「运行中会话」表最多显示行数（随会话数量自动收缩）
_DETAIL_LEFT_MIN_W = 470  # 左栏（账号详情）期望最小宽度：窄窗口下值列仍保持 ~320px，参考消耗不被挤成多行
_DETAIL_LEFT_FLOOR_W = 320  # 窗口小于最小尺寸时左栏的保底宽度
_DETAIL_SASH_W = 8  # 左右分栏 sash 预留宽度

POLL_MS = 150  # 主线程消费队列的间隔
MAX_LOG_LINES = 500  # 日志区最多保留行数
MAX_POLL_BATCH = 200  # 每次轮询最多消费的队列条目数
READY_REFRESH_DELAY_MS = 500  # 抢卡成功后延迟刷新，等待服务端会话可见
STOP_ALL_TIMEOUT = 1.0  # 关闭时等待所有 Grabber 停止的最长秒数

AUTO_REFRESH_OPTIONS: list[tuple[str, int]] = [
    ("关闭", 0),
    ("15秒", 15),
    ("30秒", 30),
    ("60秒", 60),
]

# 表格列（宽度按 macOS PingFang SC 实测像素宽 + 单元格/表头 padding 估算，
# 总宽 960 ≤ 最小窗口 1000 下的表格视口 969，1000x660 下不出现横向滚动条；
# email / gpus 为 stretch 列，窗口更宽时由它们吸收多余宽度）
COLUMNS: tuple[tuple[str, str, int, str], ...] = (
    # (列 id, 表头, 宽度, 对齐)
    ("account", "账号", 58, "w"),
    ("email", "邮箱", 200, "w"),
    ("login", "登录状态", 152, "w"),
    ("balance", "余额(CU)", 78, "e"),
    ("rate", "速率(CU/h)", 90, "e"),
    ("hours", "可用时长", 76, "e"),
    ("sessions", "活跃会话", 72, "center"),
    ("gpus", "可用 GPU", 120, "w"),
    ("grab", "抢卡", 114, "w"),
)

# 配色（浅色模式）
BG = "#f3f5f8"
CARD = "#ffffff"
BORDER = "#d5dce5"
TEXT = "#1f2328"
MUTED = "#667085"
ACCENT = "#2563eb"
ACCENT_ACTIVE = "#1d4ed8"
ACCENT_DISABLED = "#c7d2fe"
DANGER = "#b91c1c"
WARN = "#c2410c"
OK_GREEN = "#15803d"
ROW_EVEN = "#ffffff"
ROW_ODD = "#f7f9fc"

# 脱敏正则
_YA29_RE = re.compile(r"ya29\.[A-Za-z0-9_\-\.~%/=+]+")
_REFRESH_TOKEN_RE = re.compile(r"1//[A-Za-z0-9_\-\.~%/=+]{12,}")
_LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-\.=+]{40,}")


# ---------------------------------------------------------------------------
# 纯函数工具
# ---------------------------------------------------------------------------
def redact_text(text: Any) -> str:
    """把文本中疑似 token 的片段替换为 ``***``（用于日志与所有界面文本）。"""
    if text is None:
        return ""
    s = str(text)
    if not s:
        return ""
    s = _YA29_RE.sub("***", s)
    s = _REFRESH_TOKEN_RE.sub("***", s)
    s = _LONG_TOKEN_RE.sub("***", s)
    return s


def _short(text: Any, limit: int = 24) -> str:
    """脱敏、压缩空白并截断为不超过 limit 个字符的短文本。"""
    s = redact_text(text)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > limit:
        s = s[: max(1, limit - 1)] + "…"
    return s


def _fmt_money(value: Any) -> str:
    """余额 / 速率：2 位小数；None / 非法值显示 ``—``。"""
    if value is None or isinstance(value, bool):
        return "—"
    try:
        f = float(value)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(f):
        return "—"
    return f"{f:.2f}"


def _fmt_hours(value: Any) -> str:
    """可用时长：<=48 小时显示 ``12.5 小时``，>48 小时显示 ``6.5 天``。"""
    if value is None or isinstance(value, bool):
        return "—"
    try:
        f = float(value)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(f):
        return "—"
    if f < 0:
        f = 0.0
    if f > 48:
        return f"{f / 24:.1f} 天"
    return f"{f:.1f} 小时"


def _fmt_duration(seconds: Any) -> str:
    """剩余秒数 → 中文时长（秒 / 分钟 / 小时 / 天）；None 显示 ``—``。"""
    if seconds is None or isinstance(seconds, bool):
        return "—"
    try:
        s = float(seconds)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(s):
        return "—"
    if s < 0:
        s = 0.0
    if s < 60:
        return f"{int(s)} 秒"
    m = int(s // 60)
    if m < 60:
        return f"{m} 分钟"
    h, m = divmod(m, 60)
    if h < 48:
        return f"{h} 小时 {m} 分钟" if m else f"{h} 小时"
    d, h = divmod(h, 24)
    return f"{d} 天 {h} 小时" if h else f"{d} 天"


def _fmt_duration_short(seconds: Any) -> str:
    """紧凑时长（主表「登录状态」列，省宽度）：``59秒`` / ``22分`` / ``23时59分`` / ``1天3时``。"""
    if seconds is None or isinstance(seconds, bool):
        return "—"
    try:
        s = float(seconds)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(s):
        return "—"
    if s < 0:
        s = 0.0
    if s < 60:
        return f"{int(s)}秒"
    m = int(s // 60)
    if m < 60:
        return f"{m}分"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}时{m}分" if m else f"{h}时"
    d, h = divmod(h, 24)
    return f"{d}天{h}时" if h else f"{d}天"


# 「登录状态」列错误摘要：前缀 + 异常类型名压缩成短文（如 ``配额失败(超时)``）
_LOGIN_ERR_PREFIX: tuple[tuple[str, str], ...] = (
    ("配额查询失败", "配额失败"),
    ("会话查询失败", "会话失败"),
    ("登录校验失败", "登录失败"),
    ("token 刷新失败", "刷新失败"),
    ("数据解析失败", "解析失败"),
    ("凭据读取失败", "凭据失败"),
    ("凭据格式错误", "凭据格式"),
)
_LOGIN_ERR_CAUSE: tuple[tuple[str, str, str], ...] = (
    # (括号内的异常类型名, 完整替换文本, 备选原因)
    ("TimeoutError", "超时", "超时"),
    ("ReadTimeout", "超时", "超时"),
    ("ConnectTimeout", "超时", "超时"),
    ("ConnectionError", "断连", "断连"),
    ("ConnectionResetError", "断连", "断连"),
    ("RemoteDisconnected", "断连", "断连"),
    ("JSONDecodeError", "解析", "解析"),
    ("KeyringLocked", "钥匙串", "钥匙串"),
    ("NoKeyringError", "钥匙串", "钥匙串"),
    ("KeyringError", "钥匙串", "钥匙串"),
)


def _login_error_cell(error: Any, limit: int = 14) -> str:
    """主表「登录状态」列的失败摘要：只取第一条原因并压缩宽度。"""
    first = re.split(r"[;；]", redact_text(error or "").strip(), maxsplit=1)[0].strip()
    if not first:
        return "查询失败"
    for old, new in _LOGIN_ERR_PREFIX:
        if old in first:
            first = first.replace(old, new)
            break
    first = re.sub(r"\(HTTP\s*(\d+)\)", r"(\1)", first)
    for full, repl, cause in _LOGIN_ERR_CAUSE:
        if f"({full})" in first:
            first = first.replace(f"({full})", f"({repl})")
            break
        if full in first:
            first = first.replace(full, cause)
            break
    # 未识别的长异常类型名仅保留前几个字符（如 ``Cont…``）
    first = re.sub(
        r"\(([A-Za-z_]{1,12})[A-Za-z_]*\)",
        lambda m: f"({m.group(1)}…)" if m.end(0) - m.start(0) > 13 else m.group(0),
        first,
    )
    return _short(first, limit)


_GPU_CELL_MAX_CHARS = 14

# 主表「抢卡」列失败类别缩写（Grabber/errors.py 的 kind 往往过长）
_GRAB_KIND_SHORT: dict[str, str] = {
    "会话数已达上限": "已达上限",
    "无权限或无配额": "无配额",
    "抢卡线程异常": "线程异常",
    "构造命令失败": "命令失败",
}


def _gpus_cell(values: Any, limit: int = _GPU_CELL_MAX_CHARS) -> str:
    """主表「可用 GPU」列：逗号无空格拼接；放不下时保留前几项并追加 ``+N``。"""
    items = [str(x).strip() for x in (values or []) if str(x).strip()]
    if not items:
        return "—"
    full = ",".join(items)
    if len(full) <= limit:
        return full
    kept: list[str] = []
    for idx, it in enumerate(items):
        cand = ",".join(kept + [it])
        remaining = len(items) - idx - 1
        need = len(cand) + (len(f"+{remaining}") if remaining else 0)
        if kept and need > limit:
            break
        kept.append(it)
    k = len(items) - len(kept)
    return ",".join(kept) + (f"+{k}" if k else "")


def _grab_kind_short(kind: Any) -> str:
    """「抢卡」列失败类别显示名：常见长类别映射成 4 字以内，并做 token 脱敏。"""
    s = redact_text(kind).strip() or "失败"
    return _GRAB_KIND_SHORT.get(s, s)


def _clean_enum(value: Any) -> str:
    """去掉 ``VARIANT_`` / ``SHAPE_`` 前缀；空或 UNSPECIFIED 显示 ``—``。"""
    s = str(value or "").strip()
    for prefix in ("VARIANT_", "SHAPE_"):
        if s.upper().startswith(prefix):
            s = s[len(prefix):]
            break
    if not s or s.upper() in ("UNSPECIFIED", "UNKNOWN", "NONE"):
        return "—"
    return s


_SHAPE_LABELS = {"STANDARD": "标准", "HIGHMEM": "高内存"}


def _shape_short(value: Any) -> str:
    """会话表「形态」列：``SHAPE_STANDARD`` / ``MACHINE_SHAPE_HIGHMEM`` → 标准 / 高内存。"""
    s = _clean_enum(value).upper()
    for prefix in ("MACHINE_SHAPE_", "SHAPE_"):
        if s.startswith(prefix):
            s = s[len(prefix):]
            break
    if not s:
        return "—"
    return _SHAPE_LABELS.get(s, s)


_ENDPOINT_HOST_RE = re.compile(r"^https?://colab\.research\.google\.com(?=/|$)", re.IGNORECASE)


def _short_endpoint(value: Any, limit: int = 48) -> str:
    """会话表「端点」列：去掉 colab 域名前缀，只保留路径尾部，窄列下不截断关键信息。"""
    s = redact_text(value or "").strip()
    if not s:
        return "—"
    s = _ENDPOINT_HOST_RE.sub("…", s)
    s = re.sub(r"^https?://", "", s)
    if len(s) > limit:
        s = "…" + s[-(limit - 1):]
    return s


def _kind_short(message: Any, limit: int = 10) -> str:
    """从 Grabber 的 fail 文案里取出简短类别，如 ``容量不足：...`` → ``容量不足``。"""
    s = redact_text(message).strip()
    if not s:
        return "失败"
    head = re.split(r"[：:（(]", s, maxsplit=1)[0].strip()
    if not head:
        head = "失败"
    if len(head) > limit:
        head = head[: max(1, limit - 1)] + "…"
    return head


# ---------------------------------------------------------------------------
# ttk 样式
# ---------------------------------------------------------------------------
def _setup_style(root: tk.Tk) -> ttk.Style:
    """配置 clam 主题与浅色样式；失败时保持默认主题不影响功能。

    优先使用 ``theme.apply_theme``（统一设计系统）；主题模块缺失或出错时
    回退到下面内置的旧样式实现。
    """
    if theme_mod is not None:
        try:
            res = theme_mod.apply_theme(root)
            return res["style"]
        except Exception:
            pass
    style = ttk.Style(root)
    try:
        if "clam" in style.theme_names():
            style.theme_use("clam")
    except tk.TclError:
        pass

    base = ("PingFang SC", 11)
    base_bold = ("PingFang SC", 11, "bold")
    small = ("PingFang SC", 10)
    title = ("PingFang SC", 15, "bold")

    try:
        style.configure(
            ".",
            background=CARD,
            foreground=TEXT,
            font=base,
            bordercolor=BORDER,
            lightcolor=CARD,
            darkcolor=CARD,
            troughcolor=CARD,
        )
        # 默认 TFrame/TLabel 用白色底，便于 AccountConfigPanel 直接嵌入白色卡片
        style.configure("TFrame", background=CARD)
        style.configure("Bg.TFrame", background=BG)
        style.configure("TLabel", background=CARD, foreground=TEXT)
        style.configure("Bg.TLabel", background=BG, foreground=TEXT)
        style.configure("Muted.TLabel", background=BG, foreground=MUTED, font=small)
        style.configure("Summary.TLabel", background=BG, foreground="#334155", font=base_bold)
        style.configure("Header.TLabel", background=BG, foreground=TEXT, font=title)
        style.configure("Card.TLabel", background=CARD, foreground=TEXT)
        style.configure("CardMuted.TLabel", background=CARD, foreground=MUTED, font=small)
        style.configure("CardError.TLabel", background=CARD, foreground=DANGER, font=base)
        style.configure("CardWarn.TLabel", background=CARD, foreground=WARN, font=base)

        # 卡片 / 日志区
        style.configure(
            "Card.TLabelframe",
            background=CARD,
            bordercolor=BORDER,
            relief="solid",
            borderwidth=1,
            padding=(8, 4),
        )
        style.configure(
            "Card.TLabelframe.Label",
            background=CARD,
            foreground="#334155",
            font=base_bold,
        )

        # 按钮
        style.configure(
            "TButton",
            background="#e8edf3",
            foreground=TEXT,
            bordercolor=BORDER,
            lightcolor="#e8edf3",
            darkcolor="#e8edf3",
            padding=(10, 3),
            font=base,
            focuscolor="",
        )
        style.map(
            "TButton",
            background=[("disabled", "#f1f3f6"), ("active", "#dde4ec")],
            foreground=[("disabled", "#9aa4b2")],
        )
        style.configure(
            "Accent.TButton",
            background=ACCENT,
            foreground="#ffffff",
            bordercolor=ACCENT,
            lightcolor=ACCENT,
            darkcolor=ACCENT,
            padding=(12, 3),
            font=base_bold,
            focuscolor="",
        )
        style.map(
            "Accent.TButton",
            background=[
                ("disabled", ACCENT_DISABLED),
                ("pressed", ACCENT_ACTIVE),
                ("active", ACCENT_ACTIVE),
            ],
            foreground=[("disabled", "#eef2ff")],
            bordercolor=[("disabled", ACCENT_DISABLED)],
            lightcolor=[("disabled", ACCENT_DISABLED)],
            darkcolor=[("disabled", ACCENT_DISABLED)],
        )
        style.configure(
            "Danger.TButton",
            background="#fdecec",
            foreground=DANGER,
            bordercolor="#f3c4c4",
            lightcolor="#fdecec",
            darkcolor="#fdecec",
            padding=(12, 3),
            font=base_bold,
            focuscolor="",
        )
        style.map(
            "Danger.TButton",
            background=[("disabled", "#f5f6f8"), ("active", "#fbdcdc"), ("pressed", "#f7caca")],
            foreground=[("disabled", "#a8b0bb")],
        )

        # 输入控件（Combobox / Entry / Spinbox 的只读态默认白字，必须覆盖）
        field_opts = dict(
            fieldbackground="#ffffff",
            background="#e8edf3",
            foreground=TEXT,
            bordercolor=BORDER,
            lightcolor="#ffffff",
            darkcolor="#ffffff",
            padding=(3, 1),
            font=base,
        )
        style.configure("TEntry", **field_opts)
        style.map(
            "TEntry",
            fieldbackground=[("readonly", "#f8fafc"), ("disabled", "#f1f3f6")],
            foreground=[("disabled", "#9aa4b2")],
            bordercolor=[("focus", ACCENT)],
        )
        style.configure("TSpinbox", **field_opts, arrowcolor="#475569")
        style.map(
            "TSpinbox",
            fieldbackground=[("readonly", "#f8fafc"), ("disabled", "#f1f3f6")],
            foreground=[("disabled", "#9aa4b2")],
            bordercolor=[("focus", ACCENT)],
        )
        style.configure("TCombobox", **field_opts, arrowsize=14, arrowcolor="#475569")
        style.map(
            "TCombobox",
            fieldbackground=[
                ("readonly", "#ffffff"),
                ("disabled", "#f1f3f6"),
            ],
            foreground=[
                ("readonly", TEXT),
                ("disabled", "#9aa4b2"),
            ],
            background=[("active", "#dde4ec"), ("readonly", "#e8edf3")],
            bordercolor=[("focus", ACCENT)],
            selectbackground=[("readonly", "#dbeafe")],
            selectforeground=[("readonly", TEXT)],
        )

        # 勾选框
        style.configure(
            "TCheckbutton",
            background=CARD,
            foreground=TEXT,
            font=base,
            indicatorbackground="#ffffff",
            indicatorforeground=ACCENT,
            upperbordercolor=BORDER,
            lowerbordercolor=BORDER,
        )
        style.map(
            "TCheckbutton",
            background=[("active", CARD)],
            indicatorbackground=[("selected", "#ffffff"), ("disabled", "#f1f3f6")],
            foreground=[("disabled", "#9aa4b2")],
        )

        # 主表格
        style.configure(
            "Treeview",
            background=CARD,
            fieldbackground=CARD,
            foreground=TEXT,
            rowheight=28,
            font=base,
            borderwidth=0,
            relief="flat",
        )
        style.map(
            "Treeview",
            background=[("selected", "#dbeafe")],
            foreground=[("selected", "#0f2f6b")],
        )
        style.configure(
            "Treeview.Heading",
            background="#eef1f6",
            foreground="#334155",
            relief="flat",
            borderwidth=0,
            padding=(8, 4),
            font=base_bold,
        )
        style.map("Treeview.Heading", background=[("active", "#e2e8f0")])

        # 会话明细小表格
        style.configure(
            "Detail.Treeview",
            background=CARD,
            fieldbackground=CARD,
            foreground=TEXT,
            rowheight=24,
            font=small,
            borderwidth=1,
            relief="solid",
            bordercolor=BORDER,
        )
        style.map(
            "Detail.Treeview",
            background=[("selected", "#dbeafe")],
            foreground=[("selected", "#0f2f6b")],
        )
        style.configure(
            "Detail.Treeview.Heading",
            background="#f1f5f9",
            foreground="#475569",
            relief="flat",
            borderwidth=0,
            padding=(6, 3),
            font=("PingFang SC", 10, "bold"),
        )
        style.map("Detail.Treeview.Heading", background=[("active", "#e2e8f0")])

        # 滚动条
        style.configure(
            "TScrollbar",
            background="#d0d7de",
            troughcolor=CARD,
            bordercolor=CARD,
            arrowcolor="#475569",
            arrowsize=12,
            relief="flat",
        )
        style.map("TScrollbar", background=[("active", "#b6c0cc")])

        # 分隔条
        style.configure("TPanedwindow", background=BG)
        style.configure(
            "Sash",
            sashthickness=8,
            gripcount=0,
            background=BG,
            bordercolor=BG,
            lightcolor=BG,
            darkcolor=BG,
        )
    except tk.TclError:
        # 个别平台缺少某个样式选项时忽略，保留可用的部分
        pass

    # 下拉列表（Combobox 弹出层）字体与颜色
    try:
        root.option_add("*TCombobox*Listbox.font", base)
        root.option_add("*TCombobox*Listbox.background", CARD)
        root.option_add("*TCombobox*Listbox.foreground", TEXT)
        root.option_add("*TCombobox*Listbox.selectBackground", "#dbeafe")
        root.option_add("*TCombobox*Listbox.selectForeground", TEXT)
    except tk.TclError:
        pass
    return style


# ---------------------------------------------------------------------------
# 主窗口
# ---------------------------------------------------------------------------
class ColabMonitorApp:
    """Colab 多账号监控主窗口：表格 + 详情 + 自动抢卡配置 + 运行日志。"""

    def __init__(self, root: tk.Tk) -> None:
        self.root: tk.Tk = root
        self._closing: bool = False

        # 后台 → 主线程的消息队列
        self.queue: queue.Queue[tuple[Any, ...]] = queue.Queue()

        # 数据模型
        self.accounts: list[Account] = []
        self._accounts_by_id: dict[str, Account] = {}
        self._row_bg: dict[str, str] = {}
        self.statuses: dict[str, AccountStatus] = {}
        self.configs: dict[str, AccountConfig] = {}
        self.grabbers: dict[str, Grabber] = {}
        self._releasing: dict[str, ReleaseRunner] = {}
        self.grab_states: dict[str, dict[str, str]] = {}
        self._last_error_logged: dict[str, str] = {}

        # 配置持久化
        try:
            self.store: Optional[ConfigStore] = ConfigStore()
        except Exception:
            self.store = None

        # 刷新 / 调度状态
        self._refresh_gen: int = 0
        self._refresh_pending: dict[int, int] = {}
        self._refreshing: bool = False
        self.last_refresh: float = 0.0
        self._poll_after_id: Optional[str] = None
        self._auto_after_id: Optional[str] = None
        self._auto_interval_sec: int = 0
        self._ready_refresh_after_ids: list[str] = []

        # 选中状态
        self._selected_id: Optional[str] = None
        self.cfg_panel: Any = None  # Optional[AccountConfigPanel]

        # 登录 / 新增账号流程（同一时间只允许一个登录会话）
        self._login_session: Any = None  # Optional[LoginSession]
        self._login_dialog: Any = None  # Optional[_LoginDialog]
        self._login_mode: Optional[str] = None  # "relogin" | "add"
        self._login_account_id: Optional[str] = None
        self._login_label: str = ""
        self._login_seq: int = 0

        # 费率覆盖（只读，失败忽略）与桌面通知开关
        self._rates_overrides: dict[str, float] = {}
        try:
            self._rates_overrides = dict(rates.load_overrides())
        except Exception:
            self._rates_overrides = {}
        self._notify_on_ready: bool = True

        # ------------------------------------------------------------ 窗口
        self.root.title(APP_TITLE)
        self.root.geometry(WINDOW_SIZE)
        self.root.minsize(MIN_WINDOW_W, MIN_WINDOW_H)
        self.root.configure(bg=theme_mod.PALETTE["bg"] if theme_mod is not None else BG)
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=0)  # 工具栏
        self.root.rowconfigure(1, weight=1, minsize=TABLE_MIN_H)  # 表格 + 详情
        self.root.rowconfigure(2, weight=0)  # 运行日志
        try:
            self.root.protocol("WM_DELETE_WINDOW", self._on_close)
            self.root.bind("<Destroy>", self._on_destroy, add="+")
        except tk.TclError:
            pass
        _setup_style(self.root)

        # ------------------------------------------------------------ 界面
        self._build_toolbar()
        self._build_body()
        self._build_log_area()

        # ------------------------------------------------------------ 数据
        self._load_accounts()
        self._render_initial_rows()
        self._update_summary()
        self._update_action_buttons()

        # ------------------------------------------------------------ 调度
        self._poll_after_id = self.root.after(POLL_MS, self._poll_queue)
        self.root.after(50, self.refresh_async)

    # ================================================================== 界面
    def _build_toolbar(self) -> None:
        """两行白色工具栏：顶行 标题+副标题+汇总；次行 刷新/批量操作按钮。"""
        bar = ttk.Frame(self.root, style="Toolbar.TFrame", padding=(12, 8, 12, 6))
        bar.grid(row=0, column=0, sticky="ew")
        bar.columnconfigure(0, weight=1)

        top_row = ttk.Frame(bar, style="Toolbar.TFrame")
        top_row.grid(row=0, column=0, sticky="ew")
        ttk.Label(top_row, text=APP_TITLE, style="Title.TLabel").pack(side="left")
        ttk.Label(
            top_row, text="多账号状态 · 自动抢 GPU · 批量管理", style="Sub.TLabel"
        ).pack(side="left", padx=(10, 0))

        self.summary_var = tk.StringVar(master=self.root, value="")
        ttk.Label(top_row, textvariable=self.summary_var, style="Badge.TLabel").pack(
            side="right"
        )

        ctl_row = ttk.Frame(bar, style="Toolbar.TFrame")
        ctl_row.grid(row=1, column=0, sticky="ew", pady=(6, 0))

        self.refresh_btn = ttk.Button(
            ctl_row, text="🔄 刷新", style="Accent.TButton", command=self.refresh_async
        )
        self.refresh_btn.pack(side="left")

        ttk.Label(ctl_row, text="自动刷新", style="Sub.TLabel").pack(
            side="left", padx=(12, 4)
        )
        self.auto_var = tk.StringVar(master=self.root, value=AUTO_REFRESH_OPTIONS[0][0])
        self.auto_combo = ttk.Combobox(
            ctl_row,
            state="readonly",
            width=6,
            textvariable=self.auto_var,
            values=[name for name, _ in AUTO_REFRESH_OPTIONS],
        )
        self.auto_combo.pack(side="left")
        self.auto_combo.bind("<<ComboboxSelected>>", self._on_auto_change)

        self.status_var = tk.StringVar(master=self.root, value="尚未刷新")
        ttk.Label(ctl_row, textvariable=self.status_var, style="Sub.TLabel").pack(
            side="left", padx=(12, 0)
        )

        # 右侧批量操作： ➕ 添加账号 | ⚡ 一键抢卡（全部） | ⏹ 全部停止
        self.batch_stop_btn = ttk.Button(
            ctl_row,
            text="⏹ 全部停止",
            style="Danger.TButton",
            command=self._on_batch_stop_clicked,
        )
        self.batch_stop_btn.pack(side="right")
        self.batch_stop_btn.state(["disabled"])
        self.batch_start_btn = ttk.Button(
            ctl_row,
            text="⚡ 一键抢卡（全部）",
            style="Primary.TButton",
            command=self._on_batch_start_clicked,
        )
        self.batch_start_btn.pack(side="right", padx=(0, 8))
        self.batch_start_btn.state(["disabled"])
        self.add_account_btn = ttk.Button(
            ctl_row,
            text="➕ 添加账号",
            style="Ghost.TButton",
            command=self._on_add_account_clicked,
        )
        self.add_account_btn.pack(side="right", padx=(0, 8))

    def _build_body(self) -> None:
        """表格 + 详情区。

        不在垂直方向使用 ``ttk.Panedwindow``：它的 ``winfo_reqheight`` 会被缓存，
        首轮布局时按比例把详情区压到很矮（内容被裁切）。改为 grid 行权重：
        表格行 ``weight=1, minsize=TABLE_MIN_H`` 吃掉多余高度，
        详情行 ``weight=0`` 始终按内容自然高度完整显示。
        """
        self.paned: Any = None  # 兼容诊断/外部探测属性；垂直布局改用 grid 行

        body = ttk.Frame(self.root, style="Bg.TFrame")
        body.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 4))
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1, minsize=TABLE_MIN_H)
        body.rowconfigure(1, weight=0)
        self._body = body
        self._sess_last: list[SessionInfo] = []
        self._sess_reserved_h = 0
        self._sess_body_h = -1
        self._sess_applied_rows = -2
        body.bind("<Configure>", self._on_body_configure, add="+")

        # ---- 上：账号表格 ------------------------------------------------
        table_frame = ttk.Frame(body, style="Bg.TFrame")
        table_frame.grid(row=0, column=0, sticky="nsew")
        table_frame.rowconfigure(0, weight=1)
        table_frame.rowconfigure(1, weight=0)
        table_frame.columnconfigure(0, weight=1)

        self.tree = ttk.Treeview(
            table_frame,
            columns=[cid for cid, _, _, _ in COLUMNS],
            show="headings",
            selectmode="browse",
            height=6,
            style="Modern.Treeview",
        )
        for cid, title, width, anchor in COLUMNS:
            # 不设置 command：点表头不做排序（按需求忽略）
            self.tree.heading(cid, text=title, anchor=anchor if anchor != "center" else "center")
            self.tree.column(
                cid,
                width=width,
                minwidth=max(50, width // 2),
                anchor=anchor,
                stretch=(cid in ("email", "gpus")),
            )
        if theme_mod is not None:
            try:
                theme_mod.style_tree(self.tree, detail=False)
                # 登录失效：用警告色前景（theme.TREE_TAG_SPECS 未含 g_auth）
                self.tree.tag_configure(
                    "g_auth", foreground=theme_mod.PALETTE["warning_text"]
                )
            except Exception:
                pass
        else:  # 主题模块缺失时的旧配色降级
            self.tree.tag_configure("row_even", background=ROW_EVEN)
            self.tree.tag_configure("row_odd", background=ROW_ODD)
            self.tree.tag_configure("g_busy", foreground=WARN)
            self.tree.tag_configure("g_ready", foreground=OK_GREEN)
            self.tree.tag_configure("g_failed", foreground=DANGER)
            self.tree.tag_configure("g_stopped", foreground="#6b7280")
            self.tree.tag_configure("g_idle", foreground="#6b7280")
            self.tree.tag_configure("g_auth", foreground=WARN)

        tree_sb = ttk.Scrollbar(
            table_frame, orient="vertical", command=self.tree.yview,
            style="Vertical.TScrollbar",
        )
        self.tree_xsb = ttk.Scrollbar(
            table_frame, orient="horizontal", command=self.tree.xview,
            style="Horizontal.TScrollbar",
        )
        self.tree.configure(
            yscrollcommand=tree_sb.set, xscrollcommand=self.tree_xsb.set
        )
        self.tree.grid(row=0, column=0, sticky="nsew")
        tree_sb.grid(row=0, column=1, sticky="ns")
        self.tree_xsb.grid(row=1, column=0, sticky="ew")
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)

        # ---- 下：详情区（左只读详情 / 右自动抢卡配置） --------------------
        detail_frame = ttk.Frame(body, style="Bg.TFrame")
        detail_frame.grid(row=1, column=0, sticky="ew", pady=(4, 0))
        detail_frame.rowconfigure(0, weight=1)
        detail_frame.columnconfigure(0, weight=1)
        self.detail_paned = ttk.Panedwindow(detail_frame, orient="horizontal")
        self.detail_paned.grid(row=0, column=0, sticky="nsew")

        left = ttk.LabelFrame(
            self.detail_paned, text=" 账号详情 ", style="Card.TLabelframe", padding=(10, 4)
        )
        self._build_detail_left(left)
        self._detail_left_frame = left
        self.detail_paned.add(left, weight=3)

        right = ttk.LabelFrame(
            self.detail_paned, text=" 自动抢 GPU ", style="Card.TLabelframe", padding=(10, 4)
        )
        self._build_detail_right(right)
        self._detail_right_frame = right
        self.detail_paned.add(right, weight=2)
        self._detail_sash_ready = False
        self._detail_sash_last_w = -1
        self._detail_sash_last_target = -1
        self._detail_user_sash = None
        self._detail_sash_resizing = False
        self.detail_paned.bind("<Configure>", self._on_detail_paned_configure, add="+")
        # 用户手动拖动 sash 后，在当前窗口宽度下不再强制复位
        self.detail_paned.bind("<ButtonRelease-1>", self._on_detail_sash_release, add="+")

    def _build_detail_left(self, parent: ttk.Frame) -> None:
        body = ttk.Frame(parent, style="TFrame")
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(5, weight=1)

        self.email_var = tk.StringVar(master=self.root, value="—")
        self.token_var = tk.StringVar(master=self.root, value="—")
        self.gpu_var = tk.StringVar(master=self.root, value="—")
        self.tpu_var = tk.StringVar(master=self.root, value="—")
        self.rate_var = tk.StringVar(master=self.root, value="—")
        self.error_var = tk.StringVar(master=self.root, value="")

        rows: list[tuple[str, tk.StringVar]] = [
            ("邮箱", self.email_var),
            ("token 剩余", self.token_var),
            ("GPU 资格", self.gpu_var),
            ("TPU 资格", self.tpu_var),
            ("参考消耗", self.rate_var),
        ]
        self._detail_body = body
        self._detail_value_labels: list[ttk.Label] = []
        for r, (name, var) in enumerate(rows):
            ttk.Label(
                body, text=name, style="CardMuted.TLabel", anchor="w"
            ).grid(row=r, column=0, sticky="nw", padx=(2, 6), pady=1)
            lbl = ttk.Label(
                body,
                textvariable=var,
                style="Card.TLabel",
                wraplength=420,
                justify="left",
                anchor="w",
            )
            lbl.grid(row=r, column=1, sticky="ew", pady=1)
            lbl.bind("<Configure>", self._on_detail_value_configure)
            self._detail_value_labels.append(lbl)

        ttk.Label(body, text="运行中会话", style="CardMuted.TLabel", anchor="nw").grid(
            row=5, column=0, sticky="nw", padx=(2, 6), pady=(4, 0)
        )

        sess_container = ttk.Frame(body, style="TFrame")
        self._sess_container = sess_container
        sess_container.grid(row=5, column=1, sticky="nsew", pady=(4, 2))
        sess_container.rowconfigure(0, weight=1)
        sess_container.columnconfigure(0, weight=1)

        self.sess_tree_frame = ttk.Frame(sess_container, style="TFrame")
        self.sess_tree_frame.grid(row=0, column=0, sticky="nsew")
        self.sess_tree = ttk.Treeview(
            self.sess_tree_frame,
            columns=("accel", "endpoint", "variant", "shape"),
            show="headings",
            selectmode="browse",
            height=4,
            style="Modern.Detail.Treeview",
        )
        for cid, title, width, stretch in (
            ("accel", "加速器", 78, False),
            ("endpoint", "端点", 190, True),
            ("variant", "变体", 84, False),
            ("shape", "形态", 112, False),
        ):
            self.sess_tree.heading(cid, text=title, anchor="w")
            self.sess_tree.column(cid, width=width, minwidth=50, anchor="w", stretch=stretch)
        if theme_mod is not None:
            try:
                theme_mod.style_tree(self.sess_tree)
            except Exception:
                pass
        else:  # 主题模块缺失时的旧配色降级
            self.sess_tree.tag_configure("d_even", background=ROW_EVEN)
            self.sess_tree.tag_configure("d_odd", background=ROW_ODD)

        sess_sb = ttk.Scrollbar(
            self.sess_tree_frame, orient="vertical", command=self.sess_tree.yview,
            style="Vertical.TScrollbar",
        )
        self.sess_tree.configure(yscrollcommand=sess_sb.set)
        self.sess_tree.pack(side="left", fill="both", expand=True)
        sess_sb.pack(side="right", fill="y")
        # 会话表列宽自适应左栏可用宽度
        self.sess_tree_frame.bind("<Configure>", self._on_sess_frame_configure)

        self.sess_empty_label = ttk.Label(
            sess_container, text="无运行中的会话", style="CardMuted.TLabel"
        )
        self.sess_empty_label.grid(row=0, column=0, sticky="nw", pady=8)
        self.sess_empty_label.grid_remove()

        self.error_label = ttk.Label(
            body,
            textvariable=self.error_var,
            style="CardError.TLabel",
            wraplength=520,
            justify="left",
            anchor="w",
        )
        self.error_label.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.error_label.grid_remove()
        self.error_label.bind("<Configure>", self._on_detail_error_configure)

        # 登录失效（needs_login）时显示：重新登录此账号
        self.relogin_btn = ttk.Button(
            body,
            text="🔑 重新登录此账号",
            style="Ghost.TButton",
            command=self._on_relogin_clicked,
        )
        self.relogin_btn.grid(row=7, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.relogin_btn.grid_remove()

    def _on_detail_value_configure(self, event: Any) -> None:
        """左栏值标签宽度变化时同步 wraplength，窄窗口下文字自动换行不裁切。"""
        wrap = max(120, int(event.width) - 6)
        for lbl in getattr(self, "_detail_value_labels", ()):
            try:
                if int(float(lbl.cget("wraplength"))) != wrap:
                    lbl.configure(wraplength=wrap)
            except (tk.TclError, ValueError, TypeError):
                pass

    def _on_detail_error_configure(self, event: Any) -> None:
        """错误提示标签宽度变化时同步 wraplength。"""
        wrap = max(160, int(event.width) - 6)
        try:
            if int(float(self.error_label.cget("wraplength"))) != wrap:
                self.error_label.configure(wraplength=wrap)
        except (tk.TclError, ValueError, TypeError):
            pass

    def _on_sess_frame_configure(self, event: Any) -> None:
        """会话表随左栏宽度自适应列宽，避免窄窗口下右侧列被裁切。"""
        tree = getattr(self, "sess_tree", None)
        if tree is None:
            return
        avail = int(event.width) - 18  # 预留竖向滚动条
        if avail < 120:
            return
        # 按内容最短可读宽度分配：加速器 / 形态放缩写，端点只留端点尾部，变体最短
        base = (58, 190, 56, 72)
        total = sum(base)
        if avail >= total:
            widths = list(base)
        else:
            # 先按比例缩放固定列，端点列吃掉剩余宽度（至少 60px）
            other = base[0] + base[2] + base[3]
            fixed_budget = max(120, int(avail * other / total))
            scale = fixed_budget / other
            w0 = max(56, int(base[0] * scale))
            w2 = max(42, int(base[2] * scale))
            w3 = max(44, int(base[3] * scale))
            w1 = max(60, avail - w0 - w2 - w3)
            widths = [w0, w1, w2, w3]
        cols = ("accel", "endpoint", "variant", "shape")
        try:
            for cid, w in zip(cols, widths):
                if int(float(tree.column(cid, "width"))) != w:
                    tree.column(cid, width=w)
        except (tk.TclError, ValueError, TypeError):
            pass

    def _detail_sash_target(self, avail: int) -> int:
        """计算左栏（账号详情）的 sash 位置：右栏保底自身请求宽度，剩余给左栏。"""
        try:
            right_req = int(self._detail_right_frame.winfo_reqwidth())
        except (AttributeError, tk.TclError):
            right_req = 0
        cap = avail - right_req - _DETAIL_SASH_W
        if cap <= 0:
            return max(1, avail // 2)
        preferred = max(_DETAIL_LEFT_MIN_W, int(avail * 0.55))
        target = min(preferred, cap)
        floor = min(_DETAIL_LEFT_FLOOR_W, cap)
        return max(target, floor)

    def _on_detail_paned_configure(self, event: Any) -> None:
        """窗口缩到最小尺寸时，ttk.Panedwindow 会先满足右栏请求宽度而压扁左栏；
        这里按可用宽度重设 sash，保证左栏文字列有足够换行宽度。"""
        if getattr(self, "_detail_sash_resizing", False):
            return
        try:
            avail = int(event.width)
        except (AttributeError, TypeError, ValueError):
            return
        if avail < 200:
            return
        target = self._detail_sash_target(avail)
        user_sash = getattr(self, "_detail_user_sash", None)
        if user_sash is not None and user_sash[0] == avail:
            return
        if getattr(self, "_detail_sash_last_w", -1) == avail and getattr(
            self, "_detail_sash_last_target", -1
        ) == target:
            return
        try:
            cur = int(self.detail_paned.sashpos(0))
        except (tk.TclError, ValueError, TypeError):
            cur = -1
        self._detail_sash_last_w = avail
        self._detail_sash_last_target = target
        if cur == target:
            self._detail_sash_ready = True
            return
        self._detail_sash_resizing = True
        try:
            self.detail_paned.sashpos(0, target)
            self._detail_sash_ready = True
        except (tk.TclError, ValueError, TypeError):
            pass
        finally:
            self._detail_sash_resizing = False

    def _on_detail_sash_release(self, event: Any) -> None:
        """记录用户手动拖动后的 sash 位置（仅当前窗口宽度生效）。"""
        try:
            w = int(self.detail_paned.winfo_width())
            pos = int(self.detail_paned.sashpos(0))
        except (tk.TclError, ValueError, TypeError):
            return
        if pos != getattr(self, "_detail_sash_last_target", -1):
            self._detail_user_sash = (w, pos)
        else:
            # 只是普通点击，sash 没被拖动：不锁死自动布局
            self._detail_user_sash = None

    def _build_detail_right(self, parent: ttk.Frame) -> None:
        self.cfg_host = ttk.Frame(parent, style="TFrame")
        self.cfg_host.pack(fill="x", expand=False)

        btn_row = ttk.Frame(parent, style="TFrame")
        btn_row.pack(fill="x", pady=(8, 2))
        self.start_btn = ttk.Button(
            btn_row, text="▶ 开始抢卡", style="Accent.TButton", command=self._on_start_clicked
        )
        self.start_btn.pack(side="left")
        self.start_btn.state(["disabled"])
        self.stop_btn = ttk.Button(
            btn_row, text="■ 停止抢卡", style="Danger.TButton", command=self._on_stop_clicked
        )
        self.stop_btn.pack(side="left", padx=(8, 0))
        self.stop_btn.state(["disabled"])
        self.release_btn = ttk.Button(
            btn_row,
            text="🧹 释放会话",
            style="Secondary.TButton",
            command=self._on_release_clicked,
        )
        self.release_btn.pack(side="left", padx=(8, 0))
        self.release_btn.state(["disabled"])

        ttk.Label(
            parent, text="配置改动会自动保存", style="CardMuted.TLabel"
        ).pack(anchor="w", pady=(4, 0))

        self._show_cfg_placeholder("请在表格中选择一个账号")

    def _build_log_area(self) -> None:
        frame = ttk.LabelFrame(
            self.root, text=" 运行日志 ", style="Card.TLabelframe", padding=(8, 3)
        )
        frame.grid(row=2, column=0, sticky="ew", padx=10, pady=(0, 8))

        self.log_text = scrolledtext.ScrolledText(
            frame,
            height=LOG_HEIGHT,
            wrap="word",
            font=("Menlo", 11),
            bg="#fbfcfe",
            fg=TEXT,
            relief="flat",
            bd=0,
            highlightthickness=0,
            padx=6,
            pady=4,
        )
        self.log_text.pack(fill="both", expand=True)
        self.log_text.tag_configure("time", foreground="#8a94a6")
        self.log_text.tag_configure("error", foreground=DANGER)
        self.log_text.tag_configure("ready", foreground=OK_GREEN)
        self.log_text.tag_configure("attempt", foreground=WARN)
        self.log_text.tag_configure("stopped", foreground="#6b7280")
        self.log_text.tag_configure("muted", foreground="#6b7280")
        self.log_text.tag_configure("info", foreground=TEXT)
        self.log_text.configure(state="disabled", cursor="arrow")
        # 只读但允许选中复制
        self.log_text.bind("<Key>", self._on_log_key)
        if theme_mod is not None:
            try:
                theme_mod.configure_log_text(self.log_text)
            except Exception:
                pass
            try:
                self.log_text.configure(cursor="arrow", state="disabled")
            except tk.TclError:
                pass

    def _on_log_key(self, event: tk.Event) -> Optional[str]:
        """允许 Ctrl/Cmd+A、Ctrl/Cmd+C 等复制快捷键，其余按键吞掉保持只读。"""
        try:
            if event.state & 0x0004:  # Control
                if event.keysym.lower() in ("c", "a", "insert"):
                    return None
            if event.state & 0x0008:  # Mod1（macOS Command 映射为 Mod1 的情况）
                if event.keysym.lower() in ("c", "a"):
                    return None
            if event.keysym in ("Left", "Right", "Up", "Down", "Home", "End", "Prior", "Next"):
                return None
        except Exception:
            pass
        return "break"

    # ================================================================== 加载
    def _load_accounts(self) -> None:
        """发现账号并加载每个账号的配置。"""
        try:
            accounts = discover_accounts()
        except Exception as exc:
            accounts = []
            self._log(f"发现账号失败：{type(exc).__name__}: {exc}", "error")
        self.accounts = list(accounts)
        self._accounts_by_id = {}
        self._row_bg = {}
        for idx, acct in enumerate(self.accounts):
            self._accounts_by_id[acct.id] = acct
            self._row_bg[acct.id] = "row_even" if idx % 2 == 0 else "row_odd"
            try:
                cfg = self.store.get(acct.id) if self.store is not None else AccountConfig(id=acct.id)
            except Exception:
                cfg = AccountConfig(id=acct.id)
            self.configs[acct.id] = cfg
            if acct.id not in self.grab_states:
                self.grab_states[acct.id] = {"state": "idle", "kind": "", "accel": ""}

        if self.accounts:
            labels = "、".join(a.label for a in self.accounts)
            self._log(f"发现 {len(self.accounts)} 个账号：{labels}", "info")
        else:
            self._log("未发现任何已配置账号（请先完成 colab CLI 登录）", "muted")

    def _render_initial_rows(self) -> None:
        """先渲染空表（待刷新），再自动触发刷新。"""
        for acct in self.accounts:
            self.tree.insert("", "end", iid=acct.id, values=self._row_values(acct.id), tags=[])
            self._update_row(acct.id)

        if self.accounts:
            first = self.accounts[0].id
            try:
                self.tree.selection_set((first,))
                self.tree.focus(first)
            except tk.TclError:
                pass
            # 程序化选中可能已触发 <<TreeviewSelect>>；这里显式同步一次状态
            self._select_account(first)
        else:
            self._update_detail()
            self._update_action_buttons()

    # ================================================================== 刷新
    def refresh_async(self) -> None:
        """异步刷新全部账号状态：每账号一个后台线程，结果经队列回主线程。"""
        if self._closing:
            return
        gen = self._refresh_gen + 1
        self._refresh_gen = gen

        if not self.accounts:
            self._refresh_pending = {}
            self._refreshing = False
            self.last_refresh = time.time()
            self.status_var.set(self._last_refresh_text())
            self._update_summary()
            self._log("刷新完成（未发现账号）", "muted")
            return

        self._refreshing = True
        self._refresh_pending = {gen: len(self.accounts)}
        self.status_var.set("刷新中…")

        for acct in self.accounts:
            t = threading.Thread(
                target=self._fetch_worker,
                args=(gen, acct),
                name=f"refresh-{acct.id}",
                daemon=True,
            )
            t.start()

    def _fetch_worker(self, gen: int, account: Account) -> None:
        """后台线程：调用 fetch_status（只读）并把结果放入队列。"""
        try:
            st = fetch_status(account)
        except Exception as exc:
            st = AccountStatus(
                account_id=account.id,
                ok=False,
                error=f"查询异常({type(exc).__name__})",
                fetched_at=time.time(),
            )
        if not isinstance(st, AccountStatus):
            st = AccountStatus(
                account_id=account.id,
                ok=False,
                error="查询结果格式异常",
                fetched_at=time.time(),
            )
        try:
            self.queue.put(("status", gen, account.id, st))
        except Exception:
            pass

    def _last_refresh_text(self) -> str:
        if not self.last_refresh:
            return "尚未刷新"
        return f"上次刷新 {time.strftime('%H:%M:%S', time.localtime(self.last_refresh))}"

    def _poll_queue(self) -> None:
        """主线程：周期消费后台队列（状态结果 / 抢卡事件）。"""
        self._poll_after_id = None
        if self._closing:
            return
        processed = 0
        while processed < MAX_POLL_BATCH:
            try:
                item = self.queue.get_nowait()
            except queue.Empty:
                break
            processed += 1
            try:
                kind = item[0]
                if kind == "status":
                    self._handle_status(item[1], item[2], item[3])
                elif kind == "grab":
                    self._handle_grab_event(item[1])
                elif kind == "release":
                    self._handle_release_event(item[1])
                elif kind == "login":
                    self._handle_login_event(item[1], item[2], item[3], item[4], item[5])
            except Exception as exc:  # 单条事件失败不影响后续轮询
                self._log(f"处理事件出错：{type(exc).__name__}: {exc}", "error")
        if not self._closing:
            try:
                self._poll_after_id = self.root.after(POLL_MS, self._poll_queue)
            except tk.TclError:
                self._poll_after_id = None

    def _handle_status(self, gen: int, account_id: str, st: AccountStatus) -> None:
        if gen != self._refresh_gen:
            return  # 已被更新的刷新取代
        aid = account_id if account_id in self._accounts_by_id else getattr(st, "account_id", "")
        if aid not in self._accounts_by_id:
            return
        self.statuses[aid] = st
        acct = self._accounts_by_id[aid]

        self._update_row(aid)
        if aid == self._selected_id:
            self._update_detail()
        self._update_summary()

        # 失败原因变化时写日志（避免每次刷新重复刷屏）
        if not st.ok:
            err = redact_text(st.error or "查询失败")
            if self._last_error_logged.get(aid) != err:
                self._last_error_logged[aid] = err
                self._log(f"{acct.label} 状态异常：{err}", "error")
        elif aid in self._last_error_logged:
            self._last_error_logged.pop(aid, None)
            self._log(f"{acct.label} 状态恢复正常", "ready")

        pend = self._refresh_pending.get(gen)
        if pend is not None:
            pend -= 1
            self._refresh_pending[gen] = pend
            if pend <= 0 and gen == self._refresh_gen:
                self._refresh_pending.pop(gen, None)
                self._finish_refresh()

    def _finish_refresh(self) -> None:
        self._refreshing = False
        self.last_refresh = time.time()
        self.status_var.set(self._last_refresh_text())
        self._update_summary()
        self._log("刷新完成", "muted")

    def _update_summary(self) -> None:
        total = len(self.accounts)
        ok_count = sum(1 for st in self.statuses.values() if getattr(st, "ok", False))
        sess_count = sum(
            len(getattr(st, "sessions", None) or [])
            for st in self.statuses.values()
            if getattr(st, "ok", False)
        )
        grabbing = 0
        auth_count = 0
        for aid in self._accounts_by_id:
            if (self.grab_states.get(aid) or {}).get("state") == "grabbing":
                grabbing += 1
            st = self.statuses.get(aid)
            if (self.grab_states.get(aid) or {}).get("state") == "auth" or (
                st is not None and not getattr(st, "ok", False) and bool(getattr(st, "needs_login", False))
            ):
                auth_count += 1
        parts = [f"{total} 个账号", f"{ok_count} 个正常", f"{sess_count} 个会话运行中"]
        if grabbing:
            parts.append(f"抢卡中 {grabbing}")
        if self._releasing:
            parts.append(f"释放中 {len(self._releasing)}")
        if auth_count:
            parts.append(f"需重新登录 {auth_count}")
        self.summary_var.set(" · ".join(parts))

    # ---------------------------------------------------------------- 自动刷新
    def _on_auto_change(self, _event: Any = None) -> None:
        self._cancel_auto_refresh()
        name = self.auto_var.get()
        interval = 0
        for opt_name, opt_sec in AUTO_REFRESH_OPTIONS:
            if opt_name == name:
                interval = opt_sec
                break
        self._auto_interval_sec = interval
        if interval > 0 and not self._closing:
            try:
                self._auto_after_id = self.root.after(int(interval * 1000), self._auto_refresh_tick)
            except tk.TclError:
                self._auto_after_id = None

    def _auto_refresh_tick(self) -> None:
        self._auto_after_id = None
        if self._closing or self._auto_interval_sec <= 0:
            return
        if not self._refreshing:
            self.refresh_async()
        try:
            self._auto_after_id = self.root.after(
                int(self._auto_interval_sec * 1000), self._auto_refresh_tick
            )
        except tk.TclError:
            self._auto_after_id = None

    def _cancel_auto_refresh(self) -> None:
        if self._auto_after_id is not None:
            try:
                self.root.after_cancel(self._auto_after_id)
            except Exception:
                pass
            self._auto_after_id = None

    # ================================================================== 表格
    def _row_values(self, aid: str) -> tuple[str, ...]:
        acct = self._accounts_by_id.get(aid)
        label = acct.label if acct is not None else aid
        st = self.statuses.get(aid)

        if st is None:
            email = "—"
            login = "…"
            balance = rate = hours = sessions = gpus = "—"
        else:
            # 邮箱按用户要求直接显示（不脱敏、不截断）
            email = (str(st.email).strip() if st.email else "") or "—"
            if st.ok:
                login = "✅ 正常"
                if st.token_expires_in is not None:
                    login += f" · {_fmt_duration_short(st.token_expires_in)}"
            elif getattr(st, "needs_login", False):
                login = "🔑 需重新登录"
            else:
                login = "❌ " + _login_error_cell(st.error or "查询失败")
            balance = _fmt_money(st.balance)
            rate = _fmt_money(st.hourly_rate)
            hours = _fmt_hours(st.hours_remaining)
            n_sessions = len(getattr(st, "sessions", None) or [])
            if n_sessions == 0 and st.assignments_count:
                try:
                    n_sessions = max(0, int(st.assignments_count))
                except (TypeError, ValueError):
                    n_sessions = 0
            sessions = f"● {n_sessions}" if n_sessions > 0 else "0"
            gpus = _gpus_cell(st.eligible_gpus)

        grab_text, _grab_tag = self._grab_cell(aid)
        return (label, email, login, balance, rate, hours, sessions, gpus, grab_text)

    def _update_row(self, aid: str) -> None:
        if aid not in self._accounts_by_id:
            return
        try:
            _grab_text, grab_tag = self._grab_cell(aid)
            bg_tag = self._row_bg.get(aid, "row_even")
            self.tree.item(aid, values=self._row_values(aid), tags=(bg_tag, grab_tag))
        except tk.TclError:
            pass

    def _grab_cell(self, aid: str) -> tuple[str, str]:
        """返回表格「抢卡」列的 (文本, 颜色 tag)。"""
        gs = self.grab_states.get(aid) or {}
        cfg = self.configs.get(aid)
        accel = gs.get("accel") or (cfg.accelerator if cfg is not None else "GPU")
        state = gs.get("state", "idle")
        if state == "grabbing":
            return f"⏳ 抢 {accel} 中", "g_busy"
        if state == "auth":
            return "🔑 需重新登录", "g_auth"
        if state == "failed":
            return f"❌ {_grab_kind_short(gs.get('kind'))}", "g_failed"
        if state == "ready":
            return f"✅ 抢到 {accel}", "g_ready"
        if state == "released":
            return f"已释放 {accel}", "g_stopped"
        if state == "stopped":
            return "已停止", "g_stopped"
        if cfg is not None and cfg.enabled:
            return "待开始", "g_idle"
        return "关闭", "g_idle"

    def _refresh_all_rows(self) -> None:
        for acct in self.accounts:
            self._update_row(acct.id)

    def _on_tree_select(self, _event: Any = None) -> None:
        if self._closing:
            return
        try:
            sel = self.tree.selection()
        except tk.TclError:
            return
        if not sel:
            return
        self._select_account(sel[0])

    # ================================================================== 详情
    def _select_account(self, aid: str) -> None:
        if aid not in self._accounts_by_id:
            return
        if aid == self._selected_id:
            self._update_detail()
            self._update_action_buttons()
            return
        self._selected_id = aid
        self._load_config_panel(aid)
        self._update_detail()
        self._update_action_buttons()

    def _update_detail(self) -> None:
        aid = self._selected_id
        if not aid or aid not in self._accounts_by_id:
            self.email_var.set("—")
            self.token_var.set("—")
            self.gpu_var.set("—")
            self.tpu_var.set("—")
            self.rate_var.set("—")
            self._set_error_text("")
            self._set_relogin_visible(False)
            self._set_sessions([], reserved_h=0)
            return

        st = self.statuses.get(aid)
        if st is None:
            self.email_var.set("…")
            self.token_var.set("…")
            self.gpu_var.set("…")
            self.tpu_var.set("…")
            self.rate_var.set("…")
            self._set_error_text("")
            self._set_relogin_visible(False)
            self._set_sessions([], reserved_h=0)
            return

        # 邮箱按用户要求直接显示（不脱敏、不截断）
        self.email_var.set((str(st.email).strip() if st.email else "") or "—")
        self.token_var.set(_fmt_duration(st.token_expires_in) if st.ok else "—")

        g_ok = ", ".join(str(x) for x in (st.eligible_gpus or [])) or "—"
        g_no = ", ".join(str(x) for x in (st.ineligible_gpus or [])) or "—"
        self.gpu_var.set(f"可用: {g_ok} · 不可用: {g_no}")
        t_ok = ", ".join(str(x) for x in (st.eligible_tpus or [])) or "—"
        t_no = ", ".join(str(x) for x in (st.ineligible_tpus or [])) or "—"
        self.tpu_var.set(f"可用: {t_ok} · 不可用: {t_no}")

        # 参考消耗：各可用加速器的估算单价（rates.py），并按选中目标估算当前余额可跑时长
        accels = list(st.eligible_gpus or []) + list(st.eligible_tpus or [])
        summary = rates.rates_summary(accels, self._rates_overrides)
        lines: list[str] = []
        if summary and summary != "—":
            lines.append(f"{summary}（估算）")
        cfg = self.configs.get(aid)
        if cfg is not None:
            r = rates.rate_for(cfg.accelerator, self._rates_overrides)
            bal = self._finite_positive(st.balance)
            if r is not None and r > 0 and bal is not None:
                lines.append(
                    f"余额 {_fmt_money(bal)} CU 约可跑 {_fmt_hours(bal / r)}"
                    f"（{cfg.accelerator} ≈{r:g} CU/h）"
                )
        if lines:
            self.rate_var.set("\n".join(lines))
        else:
            self.rate_var.set("—")

        grab_auth = (self.grab_states.get(aid) or {}).get("state") == "auth"
        error_text = ""
        error_level = "error"
        if not st.ok:
            if getattr(st, "needs_login", False):
                error_text = "登录已失效，请点击下方「重新登录此账号」"
            else:
                error_text = f"错误原因：{redact_text(st.error or '查询失败')}"
        elif grab_auth:
            # 状态查询仍正常，但抢卡过程中遇到登录失效：同样提示重新登录
            error_text = "登录已失效，请点击下方「重新登录此账号」"
        elif st.error:
            error_text = f"提示：{redact_text(st.error)}"
            error_level = "warn"
        self._set_error_text(error_text, level=error_level)
        show_relogin = (not st.ok and bool(getattr(st, "needs_login", False))) or grab_auth
        # 先确定错误提示/重新登录按钮是否占用高度，再按剩余预算渲染会话表
        self._set_relogin_visible(show_relogin)
        # 错误提示与重新登录按钮同屏时（登录失效文案固定 1 行）合计约 70 高，单错误提示约 56
        if show_relogin:
            reserved_h = self._RELOGIN_EXTRA_H
        elif error_text:
            reserved_h = self._ERROR_EXTRA_H
        else:
            reserved_h = 0
        self._set_sessions(
            list(getattr(st, "sessions", None) or []) if st.ok else [],
            reserved_h=reserved_h,
        )

    @staticmethod
    def _finite_positive(value: Any) -> Optional[float]:
        if value is None or isinstance(value, bool):
            return None
        try:
            f = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(f) or f <= 0:
            return None
        return f

    def _set_relogin_visible(self, visible: bool) -> None:
        try:
            if visible:
                self.relogin_btn.grid()
            else:
                self.relogin_btn.grid_remove()
        except tk.TclError:
            pass

    def _set_error_text(self, text: str, level: str = "error") -> None:
        if not text:
            self.error_var.set("")
            try:
                self.error_label.grid_remove()
            except tk.TclError:
                pass
            return
        self.error_var.set(text)
        try:
            self.error_label.configure(
                style="CardError.TLabel" if level == "error" else "CardWarn.TLabel"
            )
            self.error_label.grid()
        except tk.TclError:
            pass

    # 左栏「账号详情」高度预算（1000x660 实测校准）：
    # 详情区固定部分 = 左栏自然高度 − 会话容器高度（与当前显示几行会话无关）；
    # 会话表显示 n 行需要：固定部分 + 表头/外边距 38 + 28n；
    # 主表至少保留表头 + 1 行 + 横向滚动条 + 间距 ≈ 86（_TREE_RESERVE_H）。
    _ERROR_EXTRA_H = 56
    _RELOGIN_EXTRA_H = 70
    _TREE_RESERVE_H = 86
    _SESS_HEADER_H = 38
    _SESS_ROW_H = 28

    def _sess_fixed_h(self) -> int:
        """详情区里与会话表行数无关的固定高度（标签、错误提示、重新登录按钮等）。"""
        try:
            left_h = int(self._detail_left_frame.winfo_reqheight())
            cont_h = int(self._sess_container.winfo_reqheight())
        except (tk.TclError, AttributeError):
            return 0
        return max(0, left_h - cont_h)

    def _session_max_rows(self) -> int:
        """按当前窗口高度与详情内容，算「运行中会话」表最多可显示几行（保证上方主表不被压扁）。"""
        try:
            body_h = int(self._body.winfo_height())
        except (tk.TclError, AttributeError):
            body_h = 0
        if body_h <= self._TREE_RESERVE_H:
            # 首次布局尚未完成：先按最大行数显示，空闲时会按真实高度重算
            return _SESS_TREE_MAX_ROWS
        avail = body_h - self._TREE_RESERVE_H
        try:
            right_h = int(self._detail_right_frame.winfo_reqheight())
        except (tk.TclError, AttributeError):
            right_h = 0
        if right_h > avail:
            # 右栏配置面板本身已超过可用高度：不再显示会话表
            return 0
        base = self._sess_fixed_h() + self._SESS_HEADER_H
        return max(0, min(_SESS_TREE_MAX_ROWS, (avail - base) // self._SESS_ROW_H))

    def _on_body_configure(self, event: Any) -> None:
        """窗口高度变化后按新预算重算会话表可见行数（预算只依赖已完成的布局，收敛稳定）。"""
        h = int(getattr(event, "height", 0) or 0)
        if h == self._sess_body_h:
            return
        self._sess_body_h = h
        if self._closing or getattr(self, "sess_tree", None) is None:
            return
        try:
            self.root.after_idle(self._reapply_sessions)
        except tk.TclError:
            pass

    def _reapply_sessions(self) -> None:
        if self._closing or getattr(self, "sess_tree", None) is None:
            return
        try:
            # 详情内容变化（错误提示/重新登录/参考消耗换行）后布局高度可能变化：
            # 重新核对可见行数，不变则不重绘（避免无意义的销毁重建与闪动）
            if self._session_render_rows() != self._sess_applied_rows:
                self._render_sessions()
        except tk.TclError:
            pass

    def _set_sessions(self, sessions: list[SessionInfo], reserved_h: int = 0) -> None:
        self._sess_last = list(sessions)
        self._sess_reserved_h = max(0, int(reserved_h))
        self._render_sessions()
        # 文本/错误标签变化会改变详情区固定高度：布局完成后再核对一次行数
        try:
            self.root.after_idle(self._reapply_sessions)
        except tk.TclError:
            pass

    def _session_render_rows(self) -> int:
        """当前状态下会话表需要渲染的行数：0=空态，-1=收起只显示数量，>0=显示行数。"""
        n = len(self._sess_last)
        if not n:
            return 0
        max_rows = self._session_max_rows()
        if max_rows <= 0:
            return -1
        return min(max_rows, n)

    def _render_sessions(self) -> None:
        sessions = self._sess_last
        try:
            for iid in self.sess_tree.get_children():
                self.sess_tree.delete(iid)
        except tk.TclError:
            return
        rows = self._session_render_rows()
        self._sess_applied_rows = rows
        if rows == 0:
            try:
                # 恢复默认行高，避免空态时占位高度被保留
                self.sess_tree.configure(height=_SESS_TREE_MAX_ROWS)
                self.sess_tree_frame.grid_remove()
                self.sess_empty_label.configure(text="无运行中的会话")
                self.sess_empty_label.grid()
            except tk.TclError:
                pass
            return
        if rows < 0:
            # 窗口太矮（最小尺寸下详情内容占满下方空间）：收起会话表，只显示数量提示
            try:
                self.sess_tree.configure(height=_SESS_TREE_MAX_ROWS)
                self.sess_tree_frame.grid_remove()
                self.sess_empty_label.configure(
                    text=f"共 {len(sessions)} 个会话（窗口放大后显示）"
                )
                self.sess_empty_label.grid()
            except tk.TclError:
                pass
            return
        try:
            # 可见行数按窗口高度预算收缩（1~4 行），超出部分用会话表右侧竖向滚动条查看
            self.sess_tree.configure(height=rows)
            self.sess_empty_label.grid_remove()
            self.sess_tree_frame.grid()
        except tk.TclError:
            pass
        for i, s in enumerate(sessions):
            values = (
                str(getattr(s, "accelerator", "") or "—"),
                _short_endpoint(getattr(s, "endpoint", "") or "—"),
                _clean_enum(getattr(s, "variant", "")),
                _shape_short(getattr(s, "machine_shape", "")),
            )
            tag = "d_even" if i % 2 == 0 else "d_odd"
            try:
                self.sess_tree.insert("", "end", values=values, tags=(tag,))
            except tk.TclError:
                pass

    # ================================================================== 配置面板
    def _clear_cfg_host(self) -> None:
        """销毁 cfg_host 里的旧控件（配置面板 / 占位标签），不留下空占位。"""
        try:
            for w in self.cfg_host.winfo_children():
                w.destroy()
        except tk.TclError:
            pass
        self.cfg_panel = None

    def _show_cfg_placeholder(self, text: str) -> None:
        self._clear_cfg_host()
        if not text:
            return
        try:
            lbl = ttk.Label(self.cfg_host, text=text, style="CardMuted.TLabel", padding=(4, 10))
            lbl.pack(anchor="w")
        except tk.TclError:
            pass

    def _load_config_panel(self, aid: str) -> None:
        if aid not in self._accounts_by_id:
            self._show_cfg_placeholder("请在表格中选择一个账号")
            return
        if AccountConfigPanel is None:
            self._show_cfg_placeholder("配置面板模块缺失")
            return
        # 直接清空旧面板/占位（不要调用带空文本的占位创建，避免残留空标签）
        self._clear_cfg_host()
        try:
            panel = AccountConfigPanel(self.cfg_host, aid, on_change=self._on_config_change)
            cfg = self.configs.get(aid) or AccountConfig(id=aid)
            panel.load(cfg)
            panel.pack(fill="x", expand=False)
            self.cfg_panel = panel
        except Exception as exc:
            self._show_cfg_placeholder(f"配置面板加载失败：{type(exc).__name__}")
            self._log(f"{self._tone(aid)} 配置面板加载失败：{type(exc).__name__}", "error")

    def _on_config_change(self, cfg: AccountConfig) -> None:
        """AccountConfigPanel 的 on_change 回调：保存配置并刷新对应行。"""
        if self._closing:
            return
        aid = cfg.id
        if aid not in self._accounts_by_id:
            return
        self.configs[aid] = cfg
        self._save_config(cfg)
        self._update_row(aid)
        self._update_action_buttons()
        if aid == self._selected_id:
            self._update_detail()

    def _save_config(self, cfg: AccountConfig) -> None:
        if self.store is None:
            return
        try:
            self.store.update(cfg)
        except Exception as exc:
            self._log(
                f"保存配置失败（{cfg.id}）：{type(exc).__name__}: {redact_text(str(exc))}",
                "error",
            )

    # ================================================================== 抢卡
    def _status_provider(self, account: Account) -> Optional[AccountStatus]:
        """Grabber 抢前检查用的缓存状态（跨线程只读）。"""
        try:
            return self.statuses.get(getattr(account, "id", ""))
        except Exception:
            return None

    def queue_grab_event(self, event: GrabEvent) -> None:
        """Grabber 的 emit 回调（后台线程调用）：只入队，不碰 Tk。"""
        try:
            self.queue.put(("grab", event))
        except Exception:
            pass

    def _grabber_running(self, aid: Optional[str]) -> bool:
        if not aid:
            return False
        g = self.grabbers.get(aid)
        if g is None:
            return False
        try:
            running = bool(g.is_running)
        except Exception:
            running = False
        if not running and self.grabbers.get(aid) is g:
            # 线程已结束但未收到 stopped 事件（例如异常路径）：清理引用
            self.grabbers.pop(aid, None)
        return running

    def _release_targets(self, aid: Optional[str]) -> list[str]:
        """该账号当前可释放的目标：优先用状态里各会话的 endpoint，其次退回会话名。"""
        if not aid:
            return []
        st = self.statuses.get(aid)
        targets: list[str] = []
        if st is not None and getattr(st, "ok", False):
            for s in getattr(st, "sessions", None) or []:
                ep = str(getattr(s, "endpoint", "") or "").strip()
                if ep and ep not in targets:
                    targets.append(ep)
        if targets:
            return targets
        gs = self.grab_states.get(aid) or {}
        try:
            count = int(getattr(st, "assignments_count", None) or 0)
        except (TypeError, ValueError):
            count = 0
        if gs.get("state") == "ready" or count > 0:
            cfg = self.configs.get(aid)
            name = str(getattr(cfg, "session_name", "") or "").strip() if cfg is not None else ""
            if name:
                return [name]
        return []

    def _release_running(self, aid: Optional[str]) -> bool:
        if not aid:
            return False
        r = self._releasing.get(aid)
        if r is None:
            return False
        try:
            running = bool(r.is_running)
        except Exception:
            running = False
        if not running and self._releasing.get(aid) is r:
            # 线程已结束但 finished 事件尚未处理：清理引用，避免按钮永久禁用
            self._releasing.pop(aid, None)
        return running

    def _update_action_buttons(self) -> None:
        aid = self._selected_id
        has_sel = bool(aid and aid in self._accounts_by_id)
        running = self._grabber_running(aid) if has_sel else False
        releasing = self._release_running(aid) if has_sel else False
        can_release = bool(
            has_sel and not running and not releasing and self._release_targets(aid)
        )
        try:
            self.start_btn.state(
                ["disabled"] if (not has_sel or running or releasing) else ["!disabled"]
            )
            self.stop_btn.state(["!disabled"] if (has_sel and running) else ["disabled"])
            self.release_btn.state(["!disabled"] if can_release else ["disabled"])
        except (tk.TclError, AttributeError):
            pass

        # 批量按钮：没有可参与账号时禁用「一键抢卡（全部）」，没有运行中抢卡时禁用「全部停止」
        batch_avail = False
        any_running = False
        for acct in self.accounts:
            a = acct.id
            if self._grabber_running(a):
                any_running = True
                continue
            if a in self._releasing:
                continue  # 正在释放会话的账号暂不参与批量抢卡
            cfg = self.configs.get(a)
            if cfg is None or bool(getattr(cfg, "batch", True)):
                batch_avail = True
        if self.grabbers:
            any_running = True
        for attr, enabled in (
            ("batch_start_btn", batch_avail),
            ("batch_stop_btn", any_running),
        ):
            btn = getattr(self, attr, None)
            if btn is None:
                continue
            try:
                btn.state(["!disabled"] if enabled else ["disabled"])
            except tk.TclError:
                pass

    def _safe_stop_grabber(self, g: Grabber) -> None:
        """后台线程里安全停止单个 Grabber（吞掉所有异常）。"""
        try:
            g.stop()
        except Exception:
            pass

    def _stop_grabber_list(self, grabbers: list[Grabber]) -> None:
        """后台线程里安全停止一批 Grabber。"""
        for g in grabbers:
            self._safe_stop_grabber(g)

    def _read_cfg_for(self, aid: str) -> Optional[AccountConfig]:
        """读取某账号当前生效配置：选中账号优先用配置面板当前值（含校验）。"""
        if aid == self._selected_id and self.cfg_panel is not None:
            try:
                return self.cfg_panel.read()
            except ValueError as exc:
                self._log(f"{self._tone(aid)} 配置有误，无法开始抢卡：{exc}", "error")
                return None
        return self.configs.get(aid) or AccountConfig(id=aid)

    def _start_grab(
        self,
        aid: str,
        from_batch: bool = False,
        cfg: Optional[AccountConfig] = None,
    ) -> bool:
        """为单个账号启动 Grabber；成功返回 True。批量启动时跳过未勾选 batch 的账号。"""
        if aid not in self._accounts_by_id:
            return False
        if self._grabber_running(aid):
            return False
        if self._release_running(aid) or aid in self._releasing:
            return False
        acct = self._accounts_by_id[aid]
        if cfg is None:
            cfg = self._read_cfg_for(aid)
        if cfg is None:
            return False
        if from_batch and not bool(getattr(cfg, "batch", True)):
            return False

        cfg = replace(cfg, enabled=True, id=aid)
        if aid == self._selected_id and self.cfg_panel is not None:
            try:
                self.cfg_panel.set_enabled(True)
            except Exception:
                pass
        self.configs[aid] = cfg
        self._save_config(cfg)

        grabber = Grabber(
            account=acct,
            cfg=cfg,
            status_provider=self._status_provider,
            emit=self.queue_grab_event,
        )
        self.grabbers[aid] = grabber
        self.grab_states[aid] = {"state": "grabbing", "kind": "", "accel": cfg.accelerator}
        try:
            grabber.start()
        except Exception as exc:
            self.grabbers.pop(aid, None)
            self.grab_states[aid] = {"state": "failed", "kind": "启动失败", "accel": cfg.accelerator}
            self._log(f"{acct.label} 启动抢卡失败：{type(exc).__name__}: {exc}", "error")
            self._update_row(aid)
            return False

        self._log(
            f"{acct.label} 开始抢卡：目标 {cfg.accelerator}（会话名 {cfg.session_name}，"
            f"重试间隔 {self._cfg_num(cfg.retry_interval)} 秒）",
            "attempt",
        )
        self._update_row(aid)
        return True

    def _on_start_clicked(self) -> None:
        aid = self._selected_id
        if not aid or aid not in self._accounts_by_id:
            return
        self._start_grab(aid)
        self._update_action_buttons()
        self._update_summary()
        if aid == self._selected_id:
            self._update_detail()

    def _on_batch_start_clicked(self) -> None:
        """一键抢卡（全部）：对所有勾选了「参与批量抢卡」且未在运行的账号同时开始抢卡。"""
        if self._closing:
            return
        if not self.accounts:
            self._log("一键抢卡：没有可抢卡的账号", "muted")
            return
        started = 0
        skipped = 0
        for acct in self.accounts:
            aid = acct.id
            if self._grabber_running(aid) or aid in self._releasing:
                skipped += 1
                continue
            cfg = self._read_cfg_for(aid)
            if cfg is None:
                skipped += 1
                continue
            if not bool(getattr(cfg, "batch", True)):
                skipped += 1
                continue
            if self._start_grab(aid, from_batch=True, cfg=cfg):
                started += 1
            else:
                skipped += 1
        self._log(f"一键抢卡：已启动 {started} 个账号（跳过 {skipped} 个）", "attempt")
        if started == 0 and skipped > 0:
            self._log(
                "一键抢卡：没有可启动的账号（请确认勾选了「参与「一键抢卡（全部）」批量抢卡」"
                "且未在运行中）",
                "muted",
            )
        self._refresh_all_rows()
        self._update_action_buttons()
        self._update_summary()
        if self._selected_id:
            self._update_detail()

    def _on_batch_stop_clicked(self) -> None:
        """全部停止：停止所有正在运行的抢卡。"""
        if self._closing:
            return
        aids = [acct.id for acct in self.accounts if self._grabber_running(acct.id)]
        if not aids:
            self._log("当前没有正在进行的抢卡", "muted")
            return

        grabbers = list(self.grabbers.values())
        self.grabbers.clear()
        for aid in aids:
            gs = self.grab_states.get(aid) or {"state": "idle", "kind": "", "accel": ""}
            if gs.get("state") not in ("ready", "auth"):
                gs.update(state="stopped", kind="")
            self.grab_states[aid] = gs
            cfg = self.configs.get(aid) or AccountConfig(id=aid)
            if aid == self._selected_id and self.cfg_panel is not None:
                try:
                    cfg = self.cfg_panel.read()
                except ValueError:
                    pass
            cfg = replace(cfg, enabled=False, id=aid)
            self.configs[aid] = cfg
            self._save_config(cfg)
            if aid == self._selected_id and self.cfg_panel is not None:
                try:
                    self.cfg_panel.set_enabled(False)
                except Exception:
                    pass
            self._update_row(aid)

        threading.Thread(
            target=self._stop_grabber_list,
            args=(grabbers,),
            daemon=True,
            name="grabber-stop-all",
        ).start()
        self._log(f"正在停止全部抢卡（{len(aids)} 个）…", "stopped")
        if self._selected_id:
            self._update_detail()
        self._update_action_buttons()
        self._update_summary()

    def _on_stop_clicked(self) -> None:
        aid = self._selected_id
        if not aid or aid not in self._accounts_by_id:
            return
        acct = self._accounts_by_id[aid]
        g = self.grabbers.get(aid)
        if g is None:
            return
        try:
            g.stop()
        except Exception:
            pass

        gs = self.grab_states.get(aid) or {"state": "idle", "kind": "", "accel": ""}
        if gs.get("state") not in ("ready", "auth"):
            gs.update(state="stopped", kind="")
        self.grab_states[aid] = gs

        # 停止后关闭 enabled 并保存（同时保留面板上其它未保存的合法编辑）
        cfg = self.configs.get(aid) or AccountConfig(id=aid)
        if self.cfg_panel is not None and aid == self._selected_id:
            try:
                cfg = self.cfg_panel.read()
            except ValueError:
                pass
        cfg = replace(cfg, enabled=False, id=aid)
        self.configs[aid] = cfg
        self._save_config(cfg)
        if self.cfg_panel is not None:
            try:
                self.cfg_panel.set_enabled(False)
            except Exception:
                pass

        self._log(f"正在停止 {acct.label} 抢卡…", "stopped")
        self._update_row(aid)
        if aid == self._selected_id:
            self._update_detail()
        self._update_action_buttons()
        self._update_summary()

    def _handle_grab_event(self, ev: GrabEvent) -> None:
        if self._closing:
            return
        aid = str(getattr(ev, "account_id", "") or "")
        if aid not in self._accounts_by_id:
            return
        acct = self._accounts_by_id[aid]
        cfg = self.configs.get(aid)
        gs = self.grab_states.get(aid) or {"state": "idle", "kind": "", "accel": ""}
        kind = str(getattr(ev, "kind", "") or "")
        raw_msg = redact_text(getattr(ev, "message", "") or "")
        ts = getattr(ev, "time", None)

        if kind == "attempt":
            gs.update(
                state="grabbing",
                kind="",
                accel=(cfg.accelerator if cfg is not None else gs.get("accel", "")),
            )
            self._log(f"{acct.label} {raw_msg}", "attempt", ts=ts)

        elif kind == "ready":
            accel = cfg.accelerator if cfg is not None else gs.get("accel", "")
            gs.update(state="ready", kind="", accel=accel)
            self.grabbers.pop(aid, None)
            self._log(f"{acct.label} {raw_msg}", "ready", ts=ts)
            self._notify_ready(acct, accel)
            # 抢到后自动关闭该账号的 enabled（与 Grabber 成功即停一致）
            if cfg is not None and cfg.enabled:
                cfg = replace(cfg, enabled=False)
                self.configs[aid] = cfg
                self._save_config(cfg)
                if aid == self._selected_id and self.cfg_panel is not None:
                    try:
                        self.cfg_panel.set_enabled(False)
                    except Exception:
                        pass
            # 延迟一次刷新以显示新会话
            try:
                job = self.root.after(READY_REFRESH_DELAY_MS, self._refresh_after_ready)
                self._ready_refresh_after_ids.append(job)
            except tk.TclError:
                pass

        elif kind == "fail":
            kshort = _kind_short(raw_msg)
            accel_now = cfg.accelerator if cfg is not None else gs.get("accel", "")
            is_auth = kshort == "登录失效" or raw_msg.startswith("登录失效") or is_auth_error(raw_msg) or "需重新登录" in raw_msg
            if is_auth:
                # 认证失败：停止该账号 Grabber（后台线程，避免阻塞主线程），标记为需重新登录
                gs.update(state="auth", kind="需重新登录", accel=accel_now)
                g = self.grabbers.pop(aid, None)
                if g is not None:
                    threading.Thread(
                        target=self._safe_stop_grabber,
                        args=(g,),
                        daemon=True,
                        name="grabber-stop-auth",
                    ).start()
                self._log(
                    f"{acct.label} 登录失效，已暂停抢卡，请点击「重新登录此账号」",
                    "error",
                    ts=ts,
                )
            else:
                gs.update(state="failed", kind=kshort, accel=accel_now)
                self._log(f"{acct.label} 抢卡失败：{raw_msg}", "error", ts=ts)

        elif kind == "stopped":
            if gs.get("state") not in ("ready", "auth"):
                gs.update(state="stopped", kind="")
            self.grabbers.pop(aid, None)
            self._log(f"{acct.label} {raw_msg}", "stopped", ts=ts)

        elif kind == "log":
            self._log(f"{acct.label} · {raw_msg}", "muted", ts=ts)

        else:  # "info" 及未知类型
            self._log(f"{acct.label} {raw_msg}", "muted", ts=ts)

        self.grab_states[aid] = gs
        self._update_row(aid)
        if aid == self._selected_id:
            self._update_detail()
        self._update_action_buttons()
        self._update_summary()

    # ================================================================== 释放会话
    def queue_release_event(self, event: ReleaseEvent) -> None:
        """ReleaseRunner 的 emit 回调（后台线程调用）：只入队，不碰 Tk。"""
        try:
            self.queue.put(("release", event))
        except Exception:
            pass

    def _on_release_clicked(self) -> None:
        """🧹 释放会话：停止选中账号的运行中会话（效果等同 colab stop）。"""
        if self._closing:
            return
        aid = self._selected_id
        if not aid or aid not in self._accounts_by_id:
            return
        acct = self._accounts_by_id[aid]
        if self._grabber_running(aid):
            return
        if self._release_running(aid) or aid in self._releasing:
            return
        targets = self._release_targets(aid)
        if not targets:
            self._log(f"{acct.label} 没有可释放的会话", "muted")
            self._update_action_buttons()
            return

        runner = ReleaseRunner(
            account=acct,
            targets=targets,
            emit=self.queue_release_event,
            timeout=DEFAULT_RELEASE_TIMEOUT,
        )
        self._releasing[aid] = runner
        try:
            runner.start()
        except Exception as exc:
            self._releasing.pop(aid, None)
            self._log(
                f"{acct.label} 启动释放失败：{type(exc).__name__}: {redact_text(str(exc))}",
                "error",
            )
            self._update_action_buttons()
            return

        self._log(
            f"{acct.label} 开始释放 {len(targets)} 个会话（效果等同 colab stop）…",
            "attempt",
        )
        self._update_row(aid)
        if aid == self._selected_id:
            self._update_detail()
        self._update_action_buttons()
        self._update_summary()

    def _mark_released_locally(self, aid: str, target: str) -> None:
        """本地立即反映：从缓存状态的会话列表里移除该 endpoint，更新抢卡状态。"""
        st = self.statuses.get(aid)
        if st is not None:
            sessions = list(getattr(st, "sessions", None) or [])
            kept = [
                s
                for s in sessions
                if str(getattr(s, "endpoint", "") or "").strip() != target
            ]
            if len(kept) != len(sessions):
                count = getattr(st, "assignments_count", None)
                try:
                    count_n = int(count) if count is not None else None
                except (TypeError, ValueError):
                    count_n = None
                if count_n is not None and count_n > 0:
                    count_n = max(len(kept), count_n - 1) if kept else 0
                self.statuses[aid] = replace(
                    st, sessions=kept, assignments_count=count_n
                )
    def _mark_grab_released(self, aid: str) -> None:
        gs = self.grab_states.get(aid) or {"state": "idle", "kind": "", "accel": ""}
        if gs.get("state") == "ready":
            gs.update(state="released", kind="")
            self.grab_states[aid] = gs

    def _handle_release_event(self, ev: ReleaseEvent) -> None:
        if self._closing:
            return
        aid = str(getattr(ev, "account_id", "") or "")
        if aid not in self._accounts_by_id:
            return
        acct = self._accounts_by_id[aid]
        kind = str(getattr(ev, "kind", "") or "")
        raw_msg = redact_text(getattr(ev, "message", "") or "")
        target = str(getattr(ev, "target", "") or "")
        ts = getattr(ev, "time", None)

        if kind == "start":
            self._log(f"{acct.label} {raw_msg}", "attempt", ts=ts)
        elif kind == "done":
            self._mark_released_locally(aid, target)
            self._log(f"{acct.label} {raw_msg}", "ready", ts=ts)
        elif kind == "fail":
            self._log(f"{acct.label} {raw_msg}", "error", ts=ts)
        elif kind == "stopped":
            self._releasing.pop(aid, None)
            self._log(f"{acct.label} {raw_msg}", "stopped", ts=ts)
        elif kind == "finished":
            self._releasing.pop(aid, None)
            ok = int(getattr(ev, "ok", 0) or 0)
            failed = int(getattr(ev, "failed", 0) or 0)
            level = "ready" if (ok and not failed) else ("error" if failed and not ok else "muted")
            self._log(f"{acct.label} {raw_msg}", level, ts=ts)
            if ok > 0 and failed == 0:
                self._mark_grab_released(aid)
            if ok > 0:
                # 延迟一次刷新，以服务端为准核对剩余会话
                try:
                    job = self.root.after(READY_REFRESH_DELAY_MS, self._refresh_after_ready)
                    self._ready_refresh_after_ids.append(job)
                except tk.TclError:
                    pass
        elif kind == "log":
            self._log(f"{acct.label} · {raw_msg}", "muted", ts=ts)
        else:
            self._log(f"{acct.label} {raw_msg}", "muted", ts=ts)

        self._update_row(aid)
        if aid == self._selected_id:
            self._update_detail()
        self._update_action_buttons()
        self._update_summary()

    def _refresh_after_ready(self) -> None:
        self._ready_refresh_after_ids = []
        if self._closing:
            return
        self.refresh_async()

    # ================================================================== 登录 / 新增账号
    def _enqueue_login_event(
        self, seq: int, mode: str, aid: str, kind: str, text: str
    ) -> None:
        """LoginSession 的 on_event 回调（后台线程）：只入队，不碰 Tk。"""
        try:
            self.queue.put(("login", seq, mode, aid, kind, text))
        except Exception:
            pass

    def _login_busy(self) -> bool:
        """是否已有进行中的登录/添加账号流程。"""
        session = self._login_session
        if session is not None:
            try:
                if session.is_running:
                    return True
            except Exception:
                pass
        return self._login_dialog is not None

    def _handle_login_event(
        self, seq: int, mode: str, aid: str, kind: str, text: str
    ) -> None:
        """主线程处理登录子进程事件：更新登录弹窗与主日志（授权链接不写入主日志）。"""
        if self._closing:
            return
        if seq != self._login_seq:
            return  # 过期事件（已取消/被新会话取代）
        session = self._login_session
        dialog = self._login_dialog
        label = self._login_label or self._tone(aid)

        if kind == "url":
            # 授权 URL 只显示在登录弹窗里（原始文本，不套 gui.redact_text，避免长串正则破坏 URL）
            if dialog is not None:
                try:
                    dialog.set_url(str(text))
                except Exception:
                    pass
            return

        if kind == "prompt":
            if dialog is not None:
                try:
                    dialog.set_prompt()
                except Exception:
                    pass
            return

        if kind in ("info", "log"):
            if dialog is not None:
                try:
                    if kind == "info":
                        dialog.set_info(str(text))
                    else:
                        dialog.set_status(_short(text, 140), "muted")
                except Exception:
                    pass
            return

        if kind == "stopped":
            if dialog is not None:
                try:
                    dialog.set_status("已取消登录", "muted")
                    dialog.disable_inputs()
                except Exception:
                    pass
            self._log(f"{label} 已取消登录", "muted")
            self._login_session = None
            self._update_action_buttons()
            self._update_summary()
            return

        if kind == "done":
            ok = text == "登录成功" or getattr(session, "ok", None) is True
            if dialog is not None:
                try:
                    if ok:
                        dialog.set_status("✅ 登录成功，正在刷新账号…", "success")
                        dialog.close_after(400)
                    else:
                        dialog.set_status(f"❌ {text or '登录失败'}", "error")
                    dialog.disable_inputs()
                except Exception:
                    pass
            if ok:
                self._log(
                    f"{label} 重新登录成功" if mode == "relogin" else f"{label} 添加成功",
                    "ready",
                )
            else:
                self._log(
                    f"{label} {'重新登录' if mode == 'relogin' else '添加账号'}失败：{text or '登录失败'}",
                    "error",
                )

            if mode == "relogin":
                gs = self.grab_states.get(aid)
                if gs is not None and gs.get("state") == "auth":
                    gs.update(state="stopped", kind="")
                    self.grab_states[aid] = gs
                self._last_error_logged.pop(aid, None)
                if ok:
                    self.statuses.pop(aid, None)
                if aid in self._accounts_by_id:
                    self._update_row(aid)
                    if aid == self._selected_id:
                        self._update_detail()
                if ok:
                    self.refresh_async()
            elif mode == "add" and ok:
                self._reload_accounts_after_add(aid)
                self.refresh_async()

            self._login_session = None
            self._update_action_buttons()
            self._update_summary()
            return

    def _on_relogin_clicked(self) -> None:
        """账号详情里的「重新登录此账号」：启动一次强制 OAuth 登录流程。"""
        aid = self._selected_id
        if not aid or aid not in self._accounts_by_id:
            return
        if LoginSession is None:
            self._log("登录模块不可用，无法重新登录", "error")
            return
        if self._login_busy():
            self._log("已有登录流程进行中，请先完成或取消", "muted")
            dialog = self._login_dialog
            if dialog is not None:
                try:
                    dialog.lift()
                    dialog.focus_force()
                except Exception:
                    pass
            return

        acct = self._accounts_by_id[aid]
        # 若该账号正在抢卡，先停掉（认证失败状态下不再自动重试）
        g = self.grabbers.pop(aid, None)
        if g is not None:
            threading.Thread(
                target=self._safe_stop_grabber, args=(g,), daemon=True, name="grabber-stop-relogin"
            ).start()
        gs = self.grab_states.get(aid)
        if gs is not None and gs.get("state") not in ("ready",):
            gs.update(state="stopped", kind="")
            self.grab_states[aid] = gs

        seq = self._login_seq + 1
        self._login_seq = seq
        session = LoginSession(
            account=acct,
            on_event=lambda kind, text: self._enqueue_login_event(
                seq, "relogin", acct.id, kind, str(text)
            ),
        )
        self._login_session = session
        self._login_mode = "relogin"
        self._login_account_id = acct.id
        self._login_label = acct.label

        dialog = _LoginDialog(
            self,
            title=f"重新登录 {acct.label}",
            subtitle=f"账号 {acct.label} 的登录已失效或需要更新凭据。",
        )
        self._login_dialog = dialog
        try:
            started = bool(session.start())
        except Exception as exc:
            started = False
            self._log(f"{acct.label} 重新登录启动失败：{type(exc).__name__}", "error")
        if not started:
            try:
                dialog.set_status("登录进程启动失败（请检查 colab CLI 解释器路径）", "error")
                dialog.disable_inputs()
            except Exception:
                pass
            self._log(f"{acct.label} 重新登录启动失败", "error")
            self._login_session = None
        else:
            self._log(f"{acct.label} 开始重新登录，请在弹出窗口中完成 Google 授权", "info")
        self._update_row(aid)
        if aid == self._selected_id:
            self._update_detail()
        self._update_action_buttons()
        self._update_summary()

    def _on_add_account_clicked(self) -> None:
        """工具栏「添加账号」：占用 2..9 中最小空槽位并走 colab_cli OAuth 登录流程。"""
        if LoginSession is None:
            self._log("登录模块不可用，无法添加账号", "error")
            return
        if self._login_busy():
            self._log("已有登录流程进行中，请先完成或取消", "muted")
            dialog = self._login_dialog
            if dialog is not None:
                try:
                    dialog.lift()
                    dialog.focus_force()
                except Exception:
                    pass
            return

        try:
            idx = next_free_index(self.accounts)
        except Exception as exc:
            self._log(f"添加账号失败（探测空槽位）：{type(exc).__name__}", "error")
            return
        if idx is None:
            self._log("没有可用空位（最多 9 个账号，或槽位探测失败）", "muted")
            return
        try:
            acct = add_account(idx)
        except Exception as exc:
            self._log(f"添加账号失败：{type(exc).__name__}", "error")
            return
        if acct is None:
            self._log(
                f"无法确认账号 {idx} 可用（槽位已有凭据或探测失败）", "warn"
            )
            return

        seq = self._login_seq + 1
        self._login_seq = seq
        session = LoginSession(
            account=acct,
            on_event=lambda kind, text: self._enqueue_login_event(
                seq, "add", acct.id, kind, str(text)
            ),
        )
        self._login_session = session
        self._login_mode = "add"
        self._login_account_id = acct.id
        self._login_label = acct.label

        dialog = _LoginDialog(
            self,
            title=f"添加账号 {acct.label}（{acct.id}）",
            subtitle="在新的浏览器会话中登录另一个 Google 账号以添加新槽位。",
        )
        self._login_dialog = dialog
        try:
            started = bool(session.start())
        except Exception as exc:
            started = False
            self._log(f"添加 {acct.label} 启动失败：{type(exc).__name__}", "error")
        if not started:
            try:
                dialog.set_status("登录进程启动失败（请检查 colab CLI 解释器路径）", "error")
                dialog.disable_inputs()
            except Exception:
                pass
            self._log(f"添加 {acct.label} 启动失败", "error")
            self._login_session = None
        else:
            self._log(f"开始添加 {acct.label}（{acct.id}），请在弹出窗口中完成 Google 授权", "info")
            if idx == 5:
                self._log(
                    "提示：账号5 的会话文件名可能为 e32acct5_sessions.json"
                    "（与默认预测 bondep5_sessions.json 不一致）",
                    "muted",
                )
        self._update_action_buttons()
        self._update_summary()

    def _reload_accounts_after_add(self, new_aid: str) -> None:
        """添加账号成功后重新发现账号并重建表格行（保留已有状态与配置）。"""
        if self._closing:
            return
        try:
            accounts = discover_accounts()
        except Exception as exc:
            self._log(f"重新发现账号失败：{type(exc).__name__}", "error")
            return
        self.accounts = list(accounts)
        self._accounts_by_id = {}
        self._row_bg = {}
        for idx, acct in enumerate(self.accounts):
            self._accounts_by_id[acct.id] = acct
            self._row_bg[acct.id] = "row_even" if idx % 2 == 0 else "row_odd"
            if acct.id not in self.configs:
                try:
                    cfg = self.store.get(acct.id) if self.store is not None else AccountConfig(id=acct.id)
                except Exception:
                    cfg = AccountConfig(id=acct.id)
                self.configs[acct.id] = cfg
                if self.store is not None:
                    try:
                        self.store.update(cfg)
                    except Exception:
                        pass
            if acct.id not in self.grab_states:
                self.grab_states[acct.id] = {"state": "idle", "kind": "", "accel": ""}

        try:
            for iid in self.tree.get_children():
                self.tree.delete(iid)
        except tk.TclError:
            pass
        for acct in self.accounts:
            try:
                self.tree.insert("", "end", iid=acct.id, values=self._row_values(acct.id), tags=[])
                self._update_row(acct.id)
            except tk.TclError:
                pass

        target = new_aid if new_aid in self._accounts_by_id else self._selected_id
        if target and target in self._accounts_by_id:
            try:
                self.tree.selection_set((target,))
                self.tree.focus(target)
            except tk.TclError:
                pass
            if target == self._selected_id:
                self._update_detail()
                self._update_action_buttons()
            else:
                self._select_account(target)
        else:
            self._update_detail()
            self._update_action_buttons()
        self._update_summary()

    def _cancel_login(self) -> None:
        """关闭窗口时取消进行中的登录（后台线程调用 cancel，避免阻塞主线程）。"""
        session = self._login_session
        self._login_session = None
        if session is not None:
            try:
                if session.is_running:
                    threading.Thread(
                        target=self._safe_cancel_login_session,
                        args=(session,),
                        daemon=True,
                        name="login-cancel",
                    ).start()
            except Exception:
                pass
        dialog = self._login_dialog
        self._login_dialog = None
        if dialog is not None:
            try:
                dialog.destroy()
            except Exception:
                pass

    @staticmethod
    def _safe_cancel_login_session(session: Any) -> None:
        try:
            session.cancel()
        except Exception:
            pass

    def _notify_ready(self, acct: Account, accel: str) -> None:
        """抢卡成功时的 macOS 桌面通知 + 提示音（非 macOS 或失败时静默忽略）。"""
        if not self._notify_on_ready:
            return
        if sys.platform != "darwin":
            return
        title = "Colab 抢卡成功"
        msg = f"{acct.label} 已抢到 {accel}"
        safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
        safe_msg = msg.replace("\\", "\\\\").replace('"', '\\"')
        script = f'display notification "{safe_msg}" with title "{safe_title}"'
        try:
            subprocess.Popen(
                ["osascript", "-e", script],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass
        try:
            subprocess.Popen(
                ["afplay", "/System/Library/Sounds/Glass.aiff"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass

    # ================================================================== 日志
    def _log(self, message: str, level: str = "info", ts: Optional[float] = None) -> None:
        """向底部日志区追加一行（自动脱敏、限制行数、滚动到底）。"""
        if self._closing:
            return
        text = redact_text(message)
        when = time.time() if ts is None else ts
        try:
            stamp = time.strftime("[%H:%M:%S] ", time.localtime(float(when)))
        except (TypeError, ValueError, OSError):
            stamp = time.strftime("[%H:%M:%S] ")
        try:
            self.log_text.configure(state="normal")
            self.log_text.insert("end", stamp, ("time",))
            self.log_text.insert("end", text + "\n", (level,))
            line_count = int(self.log_text.index("end-1c").split(".")[0])
            if line_count > MAX_LOG_LINES:
                excess = line_count - MAX_LOG_LINES
                self.log_text.delete("1.0", f"{excess + 1}.0")
            self.log_text.configure(state="disabled")
            self.log_text.see("end")
        except tk.TclError:
            pass

    # ================================================================== 工具
    @staticmethod
    def _cfg_num(value: Any) -> str:
        try:
            f = float(value)
        except (TypeError, ValueError):
            return str(value)
        if math.isfinite(f) and f.is_integer():
            return str(int(f))
        return f"{f:g}"

    def _tone(self, aid: str) -> str:
        acct = self._accounts_by_id.get(aid)
        return acct.label if acct is not None else aid

    # ================================================================== 关闭
    def _cancel_after_jobs(self) -> None:
        for attr in ("_poll_after_id", "_auto_after_id"):
            job = getattr(self, attr, None)
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
                setattr(self, attr, None)
        jobs = list(getattr(self, "_ready_refresh_after_ids", []) or [])
        self._ready_refresh_after_ids = []
        for job in jobs:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass

    def _stop_all_grabbers(self, timeout: float = STOP_ALL_TIMEOUT) -> None:
        """并行停止所有 Grabber，最多等待 timeout 秒。"""
        grabbers = list(self.grabbers.values())
        self.grabbers.clear()
        if not grabbers:
            return

        def _safe_stop(g: Grabber) -> None:
            try:
                g.stop()
            except Exception:
                pass

        threads: list[threading.Thread] = []
        for g in grabbers:
            t = threading.Thread(target=_safe_stop, args=(g,), daemon=True, name="grabber-stop")
            t.start()
            threads.append(t)
        deadline = time.monotonic() + max(0.0, timeout)
        for t in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            t.join(remaining)

    def _stop_all_releases(self, timeout: float = STOP_ALL_TIMEOUT) -> None:
        """并行停止所有 ReleaseRunner，最多等待 timeout 秒。"""
        runners = list(self._releasing.values())
        self._releasing.clear()
        if not runners:
            return

        def _safe_stop(r: ReleaseRunner) -> None:
            try:
                r.stop()
            except Exception:
                pass

        threads: list[threading.Thread] = []
        for r in runners:
            t = threading.Thread(target=_safe_stop, args=(r,), daemon=True, name="release-stop")
            t.start()
            threads.append(t)
        deadline = time.monotonic() + max(0.0, timeout)
        for t in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            t.join(remaining)

    def _on_close(self) -> None:
        """WM_DELETE_WINDOW：停止所有 Grabber / 释放任务与进行中的登录后关闭窗口。"""
        if self._closing:
            return
        self._closing = True
        self._cancel_after_jobs()
        self._cancel_login()
        self._stop_all_grabbers(STOP_ALL_TIMEOUT)
        self._stop_all_releases(STOP_ALL_TIMEOUT)
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def _on_destroy(self, event: Any = None) -> None:
        """兜底：根窗口被直接 destroy（非 WM_DELETE_WINDOW）时也清理后台任务。"""
        try:
            if event is not None and getattr(event, "widget", None) is not self.root:
                return
        except Exception:
            pass
        if self._closing:
            return
        self._closing = True
        self._cancel_after_jobs()
        self._cancel_login()
        self._stop_all_grabbers(0.8)
        self._stop_all_releases(0.8)


# ---------------------------------------------------------------------------
# 登录 / 添加账号弹窗
# ---------------------------------------------------------------------------
class _LoginDialog(tk.Toplevel):
    """展示 Google 授权链接 + 粘贴授权码的模态子窗口。

    安全约定：
        * 授权 URL 只在本窗口的只读文本框里显示（可复制 / 用浏览器打开），
          不写入主窗口日志，也不自动打开浏览器；
        * 授权码输入框掩码显示（•），提交后立即清空，绝不回显到状态栏或日志；
        * 子进程日志只显示脱敏摘要（由 login.LoginSession 先行脱敏）。
    """

    def __init__(self, app: ColabMonitorApp, title: str, subtitle: str = "") -> None:
        super().__init__(app.root)
        self.app = app
        self._closed = False
        self._url = ""
        self.title(title)
        try:
            self.transient(app.root)
            self.geometry("780x480")
            self.minsize(620, 420)
            self.protocol("WM_DELETE_WINDOW", self._on_close)
        except tk.TclError:
            pass
        bg = theme_mod.PALETTE["bg"] if theme_mod is not None else BG
        try:
            self.configure(bg=bg)
        except tk.TclError:
            pass

        mono_font = ("Menlo", 10)
        if theme_mod is not None:
            try:
                mono_font = tuple(theme_mod.FONTS["mono_small"])
            except Exception:
                pass

        outer = ttk.Frame(self, style="Bg.TFrame", padding=(16, 12))
        outer.pack(fill="both", expand=True)

        ttk.Label(outer, text=title, style="Header.TLabel").pack(anchor="w")
        if subtitle:
            ttk.Label(
                outer, text=subtitle, style="Muted.TLabel", wraplength=720, justify="left"
            ).pack(anchor="w", pady=(2, 0))
        ttk.Label(
            outer,
            text="在浏览器打开下面的 Google 授权链接并登录，然后把 Google 返回的授权码粘贴到下方。",
            style="Muted.TLabel",
            wraplength=720,
            justify="left",
        ).pack(anchor="w", pady=(2, 8))

        card = ttk.Frame(outer, style="Card.TFrame", padding=(14, 10))
        card.pack(fill="both", expand=True)

        ttk.Label(card, text="① 打开授权链接", style="Section.TLabel").pack(anchor="w")
        self.url_text = tk.Text(
            card,
            height=4,
            wrap="char",
            font=mono_font,
            bg="#FFFFFF",
            fg="#1F2430",
            relief="solid",
            bd=1,
            highlightthickness=0,
            padx=8,
            pady=6,
            selectbackground="#E8EEFF",
            selectforeground="#1F3A8A",
            cursor="arrow",
        )
        self.url_text.pack(fill="x", pady=(4, 6))
        self._write_url_text("（正在获取授权链接…）")
        self.url_text.configure(state="disabled")

        btn_row = ttk.Frame(card, style="Card.TFrame")
        btn_row.pack(fill="x", pady=(0, 10))
        self.copy_btn = ttk.Button(
            btn_row, text="📋 复制链接", style="Subtle.TButton", command=self._on_copy
        )
        self.copy_btn.pack(side="left")
        self.open_btn = ttk.Button(
            btn_row, text="🌐 打开浏览器", style="Accent.TButton", command=self._on_open
        )
        self.open_btn.pack(side="left", padx=(8, 0))
        self.copy_btn.state(["disabled"])
        self.open_btn.state(["disabled"])

        ttk.Label(card, text="② 粘贴授权码", style="Section.TLabel").pack(anchor="w")
        code_row = ttk.Frame(card, style="Card.TFrame")
        code_row.pack(fill="x", pady=(4, 6))
        ttk.Label(code_row, text="授权码", style="CardMuted.TLabel").pack(
            side="left", padx=(0, 8)
        )
        self.code_var = tk.StringVar(master=self, value="")
        self.code_entry = ttk.Entry(
            code_row, textvariable=self.code_var, show="•", width=56
        )
        self.code_entry.pack(side="left", fill="x", expand=True)
        self.submit_btn = ttk.Button(
            code_row, text="提交授权码", style="Accent.TButton", command=self._on_submit
        )
        self.submit_btn.pack(side="left", padx=(8, 0))
        self.code_entry.state(["disabled"])
        self.submit_btn.state(["disabled"])
        self.code_entry.bind("<Return>", lambda _e: self._on_submit())

        self.status_var = tk.StringVar(master=self, value="正在启动登录进程…")
        self.status_label = ttk.Label(
            card,
            textvariable=self.status_var,
            style="CardMuted.TLabel",
            wraplength=720,
            justify="left",
        )
        self.status_label.pack(anchor="w", pady=(4, 0))

        footer = ttk.Frame(outer, style="Bg.TFrame")
        footer.pack(fill="x", pady=(10, 0))
        self.cancel_btn = ttk.Button(
            footer, text="取消登录", style="Danger.TButton", command=self._on_cancel
        )
        self.cancel_btn.pack(side="right")

    # ------------------------------------------------------------ 供主窗口调用
    def _write_url_text(self, text: str) -> None:
        try:
            self.url_text.configure(state="normal")
            self.url_text.delete("1.0", "end")
            self.url_text.insert("1.0", text)
            self.url_text.configure(state="disabled")
        except tk.TclError:
            pass

    def set_url(self, url: str) -> None:
        self._url = str(url or "")
        self._write_url_text(self._url)
        try:
            self.url_text.configure(state="disabled")
        except tk.TclError:
            pass
        for btn in (self.copy_btn, self.open_btn):
            try:
                btn.state(["!disabled"])
            except tk.TclError:
                pass
        self.set_status("请打开链接并登录 Google 账号，然后把授权码粘贴到下方", "info")

    def set_prompt(self) -> None:
        for widget in (self.code_entry, self.submit_btn):
            try:
                widget.state(["!disabled"])
            except tk.TclError:
                pass
        try:
            self.code_entry.focus_set()
        except tk.TclError:
            pass

    def set_info(self, text: str) -> None:
        self.set_status(str(text), "info")

    def disable_inputs(self) -> None:
        for widget in (self.code_entry, self.submit_btn, self.copy_btn, self.open_btn):
            try:
                widget.state(["disabled"])
            except tk.TclError:
                pass

    def set_status(self, text: str, level: str = "info") -> None:
        style = "CardMuted.TLabel"
        if level == "error":
            style = "CardError.TLabel"
        elif level == "warn":
            style = "CardWarn.TLabel"
        elif level == "success":
            style = "Success.TLabel"
        try:
            self.status_var.set(str(text))
            self.status_label.configure(style=style)
        except tk.TclError:
            pass

    def close_after(self, ms: int) -> None:
        try:
            self.after(int(ms), self.destroy)
        except tk.TclError:
            pass

    # ------------------------------------------------------------ 按钮回调
    def _on_copy(self) -> None:
        if not self._url:
            self.set_status("还没有授权链接", "warn")
            return
        try:
            self.clipboard_clear()
            self.clipboard_append(self._url)
            self.update_idletasks()
        except Exception:
            self.set_status("复制失败，请手动选中链接复制", "warn")
            return
        self.set_status("已复制授权链接", "info")

    def _on_open(self) -> None:
        if not self._url.startswith("https://"):
            self.set_status("只有 https 链接才会用浏览器打开", "warn")
            return
        try:
            webbrowser.open(self._url)
        except Exception:
            self.set_status("无法打开浏览器，请手动复制链接到浏览器", "warn")
            return
        self.set_status("已在浏览器中打开授权链接", "info")

    def _on_submit(self) -> None:
        code = self.code_var.get().strip()
        if not code:
            self.set_status("请先粘贴授权码", "warn")
            return
        session = getattr(self.app, "_login_session", None)
        if session is None:
            self.code_var.set("")
            self.set_status("登录会话已结束", "warn")
            return
        try:
            running = bool(session.is_running)
        except Exception:
            running = False
        if not running:
            self.code_var.set("")
            self.set_status("登录会话已结束", "warn")
            return
        try:
            ok = bool(session.submit_code(code))
        except Exception:
            ok = False
        # 授权码绝不保留在界面/内存变量里：提交后（无论成败）立即清空
        self.code_var.set("")
        if ok:
            self.set_status("已提交授权码，等待验证…", "info")
            self.disable_inputs()
        else:
            self.set_status("提交失败，请重试或重新获取链接", "error")

    def _cancel_session_async(self) -> None:
        session = getattr(self.app, "_login_session", None)
        if session is None:
            return
        try:
            running = bool(session.is_running)
        except Exception:
            running = False
        if running:
            threading.Thread(
                target=ColabMonitorApp._safe_cancel_login_session,
                args=(session,),
                daemon=True,
                name="login-cancel",
            ).start()

    def _on_cancel(self) -> None:
        self._cancel_session_async()
        self.set_status("已取消登录", "muted")
        self.disable_inputs()
        self.destroy()

    def _on_close(self) -> None:
        self._cancel_session_async()
        self.destroy()

    def destroy(self) -> None:
        if getattr(self, "_closed", False):
            return
        self._closed = True
        app = getattr(self, "app", None)
        if app is not None:
            if getattr(app, "_login_dialog", None) is self:
                app._login_dialog = None
            session = getattr(app, "_login_session", None)
            if session is not None:
                try:
                    still_running = bool(session.is_running)
                except Exception:
                    still_running = False
                if not still_running:
                    app._login_session = None
        try:
            super().destroy()
        except tk.TclError:
            pass


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def main() -> None:
    """创建 Tk 根窗口、构造主界面并进入 mainloop。"""
    root = tk.Tk()
    ColabMonitorApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
