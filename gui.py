"""Colab 多账号监控工具 —— 主窗口（Tkinter / ttk）与后台线程调度。

窗口布局（默认约 1180x840，最小 1000x660，可缩放，浅色主题）：
    * 根窗口按 grid 分三行：工具栏（固定）/ 表格 + 详情（weight=1）/ 日志（固定）；
    * 表格行内部再分两行：表格 weight=1（minsize=110）吃掉多余高度，
      详情区 weight=0 始终按内容自然高度完整显示（不用垂直 Panedwindow，
      避免其请求高度被缓存后把详情区压扁）；
    * 详情区用水平 Panedwindow 左右分栏：左只读详情，右自动抢卡配置。

    ┌──────────────────────────────────────────────────────────────┐
    │ 工具栏：🔄 刷新 ｜ 自动刷新（关闭/15秒/30秒/60秒）｜ 状态 ｜ 汇总 │
    ├──────────────────────────────────────────────────────────────┤
    │ 账号表格（ttk.Treeview，带滚动条，选中行联动下方详情）           │
    ├───────────────────────────────┬──────────────────────────────┤
    │ 账号详情（只读：邮箱 / token   │ 自动抢 GPU：AccountConfigPanel │
    │ 剩余 / 资格 / 会话列表 / 错误） │ + ▶ 开始抢卡 / ■ 停止抢卡       │
    ├───────────────────────────────┴──────────────────────────────┤
    │ 运行日志（只读 ScrolledText，最多 500 行，自动滚动到底）          │
    └──────────────────────────────────────────────────────────────┘

线程模型：
    * 所有 Tk 控件只在主线程操作；
    * 账号状态刷新：每个账号一个 daemon 线程调用 ``status.fetch_status``，
      结果放入 ``queue.Queue``，主线程 ``root.after(150, poll_queue)`` 消费；
    * 抢卡：每个账号最多一个 ``grabber.Grabber``，其 ``emit`` 回调只做
      ``queue.put(("grab", event))``，同样由主线程消费并更新界面；
    * 定时刷新用 ``root.after`` 调度，不使用 ``time.sleep``。

安全约定：
    * 不读取/打印/显示任何 token 明文；日志与表格文本均经过 ``redact_text``
      脱敏（``ya29.`` 开头、refresh token、超长 token 样字符串统一替换为 ``***``）；
    * 不在此文件执行真实的 ``colab new``（只在用户点击「开始抢卡」后由 Grabber 负责）。
"""

from __future__ import annotations

import math
import queue
import re
import threading
import time
import tkinter as tk
from dataclasses import replace
from tkinter import font as tkfont
from tkinter import scrolledtext, ttk
from typing import Any, Callable, Optional

from accounts import Account, discover_accounts
from config import AccountConfig, ConfigStore
from grabber import GrabEvent, Grabber
from status import AccountStatus, SessionInfo, fetch_status

try:  # 配置面板由另一个模块提供；缺失时优雅降级为占位提示
    from gui_config import AccountConfigPanel
except ImportError:  # pragma: no cover - 模块缺失时的降级路径
    AccountConfigPanel = None  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
APP_TITLE = "Colab 多账号监控"
WINDOW_SIZE = "1180x840"
MIN_WINDOW_W = 1000
MIN_WINDOW_H = 660
TABLE_MIN_H = 60  # 主表格最小高度（窗口缩到 1000x660 时仍保留表头 + 至少一行可见）
LOG_HEIGHT = 5  # 日志区文本行数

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

# 表格列
COLUMNS: tuple[tuple[str, str, int, str], ...] = (
    # (列 id, 表头, 宽度, 对齐)
    ("account", "账号", 68, "w"),
    ("email", "邮箱", 195, "w"),
    ("login", "登录状态", 180, "w"),
    ("balance", "余额(CU)", 84, "e"),
    ("rate", "速率(CU/h)", 100, "e"),
    ("hours", "可用时长", 86, "e"),
    ("sessions", "活跃会话", 82, "center"),
    ("gpus", "可用 GPU", 232, "w"),
    ("grab", "抢卡", 110, "w"),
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
    """配置 clam 主题与浅色样式；失败时保持默认主题不影响功能。"""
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

        # ------------------------------------------------------------ 窗口
        self.root.title(APP_TITLE)
        self.root.geometry(WINDOW_SIZE)
        self.root.minsize(MIN_WINDOW_W, MIN_WINDOW_H)
        self.root.configure(bg=BG)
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
        bar = ttk.Frame(self.root, style="Bg.TFrame", padding=(12, 6, 12, 4))
        bar.grid(row=0, column=0, sticky="ew")

        ttk.Label(bar, text=APP_TITLE, style="Header.TLabel").pack(side="left")

        self.refresh_btn = ttk.Button(
            bar, text="🔄 刷新", style="Accent.TButton", command=self.refresh_async
        )
        self.refresh_btn.pack(side="left", padx=(14, 4))

        ttk.Label(bar, text="自动刷新", style="Muted.TLabel").pack(
            side="left", padx=(10, 4)
        )
        self.auto_var = tk.StringVar(master=self.root, value=AUTO_REFRESH_OPTIONS[0][0])
        self.auto_combo = ttk.Combobox(
            bar,
            state="readonly",
            width=6,
            textvariable=self.auto_var,
            values=[name for name, _ in AUTO_REFRESH_OPTIONS],
        )
        self.auto_combo.pack(side="left")
        self.auto_combo.bind("<<ComboboxSelected>>", self._on_auto_change)

        self.status_var = tk.StringVar(master=self.root, value="尚未刷新")
        ttk.Label(bar, textvariable=self.status_var, style="Muted.TLabel").pack(
            side="left", padx=(12, 0)
        )

        self.summary_var = tk.StringVar(master=self.root, value="")
        ttk.Label(bar, textvariable=self.summary_var, style="Summary.TLabel").pack(
            side="right"
        )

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

        # ---- 上：账号表格 ------------------------------------------------
        table_frame = ttk.Frame(body, style="Bg.TFrame")
        table_frame.grid(row=0, column=0, sticky="nsew")
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)

        self.tree = ttk.Treeview(
            table_frame,
            columns=[cid for cid, _, _, _ in COLUMNS],
            show="headings",
            selectmode="browse",
            height=6,
        )
        for cid, title, width, anchor in COLUMNS:
            # 不设置 command：点表头不做排序（按需求忽略）
            self.tree.heading(cid, text=title, anchor=anchor if anchor != "center" else "center")
            self.tree.column(
                cid,
                width=width,
                minwidth=max(50, width // 2),
                anchor=anchor,
                stretch=(cid in ("email", "gpus", "login")),
            )
        self.tree.tag_configure("row_even", background=ROW_EVEN)
        self.tree.tag_configure("row_odd", background=ROW_ODD)
        self.tree.tag_configure("g_busy", foreground=WARN)
        self.tree.tag_configure("g_ready", foreground=OK_GREEN)
        self.tree.tag_configure("g_failed", foreground=DANGER)
        self.tree.tag_configure("g_stopped", foreground="#6b7280")
        self.tree.tag_configure("g_idle", foreground="#6b7280")

        tree_sb = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=tree_sb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        tree_sb.grid(row=0, column=1, sticky="ns")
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
        self.detail_paned.add(left, weight=3)

        right = ttk.LabelFrame(
            self.detail_paned, text=" 自动抢 GPU ", style="Card.TLabelframe", padding=(10, 4)
        )
        self._build_detail_right(right)
        self.detail_paned.add(right, weight=2)

    def _build_detail_left(self, parent: ttk.Frame) -> None:
        body = ttk.Frame(parent, style="TFrame")
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(4, weight=1)

        self.email_var = tk.StringVar(master=self.root, value="—")
        self.token_var = tk.StringVar(master=self.root, value="—")
        self.gpu_var = tk.StringVar(master=self.root, value="—")
        self.tpu_var = tk.StringVar(master=self.root, value="—")
        self.error_var = tk.StringVar(master=self.root, value="")

        rows: list[tuple[str, tk.StringVar]] = [
            ("邮箱", self.email_var),
            ("token 剩余", self.token_var),
            ("GPU 资格", self.gpu_var),
            ("TPU 资格", self.tpu_var),
        ]
        for r, (name, var) in enumerate(rows):
            ttk.Label(
                body, text=name, style="CardMuted.TLabel", width=11, anchor="w"
            ).grid(row=r, column=0, sticky="nw", padx=(2, 8), pady=2)
            ttk.Label(
                body,
                textvariable=var,
                style="Card.TLabel",
                wraplength=420,
                justify="left",
                anchor="w",
            ).grid(row=r, column=1, sticky="ew", pady=2)

        ttk.Label(body, text="运行中会话", style="CardMuted.TLabel", width=11, anchor="nw").grid(
            row=4, column=0, sticky="nw", padx=(2, 8), pady=(6, 0)
        )

        sess_container = ttk.Frame(body, style="TFrame")
        sess_container.grid(row=4, column=1, sticky="nsew", pady=(6, 2))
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
            style="Detail.Treeview",
        )
        for cid, title, width, stretch in (
            ("accel", "加速器", 78, False),
            ("endpoint", "端点", 190, True),
            ("variant", "变体", 84, False),
            ("shape", "形态", 112, False),
        ):
            self.sess_tree.heading(cid, text=title, anchor="w")
            self.sess_tree.column(cid, width=width, minwidth=50, anchor="w", stretch=stretch)
        self.sess_tree.tag_configure("d_even", background=ROW_EVEN)
        self.sess_tree.tag_configure("d_odd", background=ROW_ODD)

        sess_sb = ttk.Scrollbar(
            self.sess_tree_frame, orient="vertical", command=self.sess_tree.yview
        )
        self.sess_tree.configure(yscrollcommand=sess_sb.set)
        self.sess_tree.pack(side="left", fill="both", expand=True)
        sess_sb.pack(side="right", fill="y")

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
        self.error_label.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.error_label.grid_remove()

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
        self.summary_var.set(f"{total} 个账号 · {ok_count} 个正常 · {sess_count} 个会话运行中")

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
            email = redact_text(st.email) or "—"
            if st.ok:
                login = "✅ 正常"
                if st.token_expires_in is not None:
                    login += f" · 剩余 {_fmt_duration(st.token_expires_in)}"
            else:
                login = "❌ " + _short(st.error or "查询失败", 22)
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
            gpus = ", ".join(str(x) for x in (st.eligible_gpus or [])) or "—"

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
        if state == "failed":
            return f"❌ {gs.get('kind') or '失败'}", "g_failed"
        if state == "ready":
            return f"✅ 已抢到 {accel}", "g_ready"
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
            self._set_error_text("")
            self._set_sessions([])
            return

        st = self.statuses.get(aid)
        if st is None:
            self.email_var.set("…")
            self.token_var.set("…")
            self.gpu_var.set("…")
            self.tpu_var.set("…")
            self._set_error_text("")
            self._set_sessions([])
            return

        self.email_var.set(redact_text(st.email) or "—")
        self.token_var.set(_fmt_duration(st.token_expires_in) if st.ok else "—")

        g_ok = ", ".join(str(x) for x in (st.eligible_gpus or [])) or "—"
        g_no = ", ".join(str(x) for x in (st.ineligible_gpus or [])) or "—"
        self.gpu_var.set(f"可用 GPU: {g_ok}；不可用: {g_no}")
        t_ok = ", ".join(str(x) for x in (st.eligible_tpus or [])) or "—"
        t_no = ", ".join(str(x) for x in (st.ineligible_tpus or [])) or "—"
        self.tpu_var.set(f"可用 TPU: {t_ok}；不可用: {t_no}")

        if not st.ok:
            self._set_error_text(f"错误原因：{redact_text(st.error or '查询失败')}", level="error")
        elif st.error:
            self._set_error_text(f"提示：{redact_text(st.error)}", level="warn")
        else:
            self._set_error_text("")

        self._set_sessions(list(getattr(st, "sessions", None) or []) if st.ok else [])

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

    def _set_sessions(self, sessions: list[SessionInfo]) -> None:
        try:
            for iid in self.sess_tree.get_children():
                self.sess_tree.delete(iid)
        except tk.TclError:
            return
        if not sessions:
            try:
                self.sess_tree_frame.grid_remove()
                self.sess_empty_label.grid()
            except tk.TclError:
                pass
            return
        try:
            self.sess_empty_label.grid_remove()
            self.sess_tree_frame.grid()
        except tk.TclError:
            pass
        for i, s in enumerate(sessions):
            values = (
                str(getattr(s, "accelerator", "") or "—"),
                _short(getattr(s, "endpoint", "") or "—", 80),
                _clean_enum(getattr(s, "variant", "")),
                _clean_enum(getattr(s, "machine_shape", "")),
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

    def _update_action_buttons(self) -> None:
        aid = self._selected_id
        has_sel = bool(aid and aid in self._accounts_by_id)
        running = self._grabber_running(aid) if has_sel else False
        try:
            self.start_btn.state(["disabled"] if (not has_sel or running) else ["!disabled"])
            self.stop_btn.state(["!disabled"] if (has_sel and running) else ["disabled"])
        except tk.TclError:
            pass

    def _on_start_clicked(self) -> None:
        aid = self._selected_id
        if not aid or aid not in self._accounts_by_id:
            return
        if self._grabber_running(aid):
            return
        acct = self._accounts_by_id[aid]

        # 读取配置面板（校验失败则提示并中止）
        if self.cfg_panel is not None:
            try:
                cfg = self.cfg_panel.read()
            except ValueError as exc:
                self._log(f"{acct.label} 配置有误，无法开始抢卡：{exc}", "error")
                return
        else:
            cfg = self.configs.get(aid) or AccountConfig(id=aid)

        cfg = replace(cfg, enabled=True)
        if self.cfg_panel is not None:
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
            self._update_action_buttons()
            return

        self._log(
            f"{acct.label} 开始抢卡：目标 {cfg.accelerator}（会话名 {cfg.session_name}，"
            f"重试间隔 {self._cfg_num(cfg.retry_interval)} 秒）",
            "attempt",
        )
        self._update_row(aid)
        self._update_action_buttons()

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
        if gs.get("state") != "ready":
            gs.update(state="stopped", kind="")
        self.grab_states[aid] = gs

        # 停止后关闭 enabled 并保存（同时保留面板上其它未保存的合法编辑）
        cfg = self.configs.get(aid) or AccountConfig(id=aid)
        if self.cfg_panel is not None and aid == self._selected_id:
            try:
                cfg = self.cfg_panel.read()
            except ValueError:
                pass
        cfg = replace(cfg, enabled=False)
        self.configs[aid] = cfg
        self._save_config(cfg)
        if self.cfg_panel is not None:
            try:
                self.cfg_panel.set_enabled(False)
            except Exception:
                pass

        self._log(f"正在停止 {acct.label} 抢卡…", "stopped")
        self._update_row(aid)
        self._update_action_buttons()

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
            gs.update(
                state="failed",
                kind=_kind_short(raw_msg),
                accel=(cfg.accelerator if cfg is not None else gs.get("accel", "")),
            )
            self._log(f"{acct.label} 抢卡失败：{raw_msg}", "error", ts=ts)

        elif kind == "stopped":
            if gs.get("state") != "ready":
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
            self._update_action_buttons()
        else:
            # 即使未选中也保持按钮状态与所选账号一致
            self._update_action_buttons()

    def _refresh_after_ready(self) -> None:
        self._ready_refresh_after_ids = []
        if self._closing:
            return
        self.refresh_async()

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

    def _on_close(self) -> None:
        """WM_DELETE_WINDOW：停止所有 Grabber 后关闭窗口。"""
        if self._closing:
            return
        self._closing = True
        self._cancel_after_jobs()
        self._stop_all_grabbers(STOP_ALL_TIMEOUT)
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
        self._stop_all_grabbers(0.8)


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
