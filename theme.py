"""theme.py -- Colab 多账号监控工具的设计系统（配色 / 字体 / ttk 样式 / 经典 tk 默认值）。

职责：
    * ``PALETTE``      -- 浅色主题色板（柔和灰蓝底 + 白色卡片 + 靛蓝主色）；
    * ``FONTS``        -- 字体元组（默认 PingFang SC，等宽 Menlo）；
    * ``TONE_COLORS``  -- 语义色调 -> (前景, 背景)，覆盖 Treeview tag 与日志 level；
    * ``STYLE_SPECS``  -- 所有 ttk 样式规格（纯数据，可在无 Tk 环境下单测）；
    * ``apply_theme(root)``       -- 应用主题（幂等、逐样式容错），返回颜色/字体字典；
    * ``configure_log_text(w)``   -- 给日志 Text 控件套用深色终端配色与日志标签；
    * ``style_tree(tv, ...)``     -- 给 Treeview 套用行/状态 tag 颜色与列宽。

只依赖标准库 + tkinter；导入本模块不会创建任何 Tk 对象。
"""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Any, Iterable, Mapping, Optional, Sequence

__all__ = [
    "PALETTE",
    "FONTS",
    "FONT_FAMILIES",
    "TONE_COLORS",
    "LOG_TAG_COLORS",
    "TREE_TAG_SPECS",
    "STYLE_SPECS",
    "REQUIRED_STYLES",
    "OPTION_DEFAULTS",
    "apply_theme",
    "configure_log_text",
    "style_tree",
]

# ---------------------------------------------------------------------------
# 色板（浅色主题）
# ---------------------------------------------------------------------------
PALETTE: dict[str, str] = {
    # 背景 / 表面
    "bg": "#F6F7FB",
    "surface": "#FFFFFF",
    "surface_alt": "#FAFBFD",
    "surface_sunken": "#F1F3F9",
    "toolbar_bg": "#FFFFFF",
    "border": "#E3E6EF",
    "border_strong": "#CBD2E0",
    # 文字
    "text": "#1F2430",
    "text_secondary": "#6B7280",
    "text_muted": "#9AA1AE",
    "disabled_fg": "#A3AAB8",
    # 主色（靛蓝）
    "accent": "#4F6BED",
    "accent_hover": "#3F59DC",
    "accent_pressed": "#344CC7",
    "accent_soft": "#EEF1FD",
    "accent_fg": "#FFFFFF",
    "accent_disabled": "#B9C3F7",
    "accent_disabled_fg": "#F1F3FE",
    # 语义色（*_soft 浅底，*_text 浅底上的可读前景）
    "success": "#16A34A",
    "success_hover": "#15803D",
    "success_soft": "#E8F7EE",
    "success_text": "#15803D",
    "success_fg": "#FFFFFF",
    "warning": "#D97706",
    "warning_soft": "#FEF3E2",
    "warning_text": "#B45309",
    "danger": "#DC2626",
    "danger_hover": "#B91C1C",
    "danger_soft": "#FDECEC",
    "danger_text": "#B91C1C",
    "danger_fg": "#FFFFFF",
    # 表格 / 输入
    "selection": "#E8EEFF",
    "selection_fg": "#1F3A8A",
    "row_alt": "#FAFBFD",
    "row_hover": "#F3F6FE",
    "heading_bg": "#F4F6FB",
    "heading_fg": "#566074",
    "input_bg": "#FFFFFF",
    "input_soft": "#F8FAFC",
    "input_disabled": "#F1F3F9",
    "scrollbar": "#CBD2E2",
    "scrollbar_hover": "#AEB7CE",
    "scrollbar_trough": "#F6F7FB",
    # 深色日志区
    "log_bg": "#111827",
    "log_fg": "#E5E7EB",
    "log_time": "#8B93A5",
    "log_muted": "#9AA3B2",
    "log_info": "#E5E7EB",
    "log_error": "#F87171",
    "log_success": "#4ADE80",
    "log_warning": "#FBBF24",
    "log_select": "#374151",
}

# 语义色调 -> (前景, 背景)。键覆盖 gui.py 的 Treeview tag（g_*）与日志 level。
TONE_COLORS: dict[str, tuple[str, str]] = {
    "success": (PALETTE["success_text"], PALETTE["success_soft"]),
    "ok": (PALETTE["success_text"], PALETTE["success_soft"]),
    "ready": (PALETTE["success_text"], PALETTE["success_soft"]),
    "warning": (PALETTE["warning_text"], PALETTE["warning_soft"]),
    "warn": (PALETTE["warning_text"], PALETTE["warning_soft"]),
    "attempt": (PALETTE["warning_text"], PALETTE["warning_soft"]),
    "busy": (PALETTE["warning_text"], PALETTE["warning_soft"]),
    "danger": (PALETTE["danger_text"], PALETTE["danger_soft"]),
    "error": (PALETTE["danger_text"], PALETTE["danger_soft"]),
    "err": (PALETTE["danger_text"], PALETTE["danger_soft"]),
    "failed": (PALETTE["danger_text"], PALETTE["danger_soft"]),
    "muted": (PALETTE["text_secondary"], PALETTE["surface_sunken"]),
    "stopped": (PALETTE["text_secondary"], PALETTE["surface_sunken"]),
    "idle": (PALETTE["text_secondary"], PALETTE["surface_sunken"]),
    "info": (PALETTE["text"], PALETTE["surface_sunken"]),
    "neutral": (PALETTE["text_secondary"], PALETTE["surface_sunken"]),
    "accent": (PALETTE["accent"], PALETTE["accent_soft"]),
}

# ---------------------------------------------------------------------------
# 字体（tkinter 字体元组，可直接传给 ttk style.configure 与 tk 控件）
# 说明：macOS 上 SF Pro Text / SF Mono 并非 Tk 可见字体族，故使用
# PingFang SC（界面）与 Menlo（等宽）。
# ---------------------------------------------------------------------------
FONT_FAMILIES: dict[str, tuple[str, ...]] = {
    "ui": ("PingFang SC", "Hiragino Sans GB", "Helvetica Neue", "Arial"),
    "mono": ("Menlo", "Monaco", "Courier New"),
}

FONTS: dict[str, tuple[Any, ...]] = {
    "title": ("PingFang SC", 15, "bold"),
    "heading": ("PingFang SC", 12, "bold"),
    "section": ("PingFang SC", 11, "bold"),
    "body": ("PingFang SC", 11),
    "body_bold": ("PingFang SC", 11, "bold"),
    "small": ("PingFang SC", 10),
    "small_bold": ("PingFang SC", 10, "bold"),
    "mono": ("Menlo", 11),
    "mono_bold": ("Menlo", 11, "bold"),
    "mono_small": ("Menlo", 10),
}


def _font_string(font: tuple[Any, ...]) -> str:
    """把字体元组转成 Tcl 字体描述串，例如 ``{PingFang SC} 11 bold``。"""
    if not font:
        return ""
    family = str(font[0])
    parts = [f"{{{family}}}"]
    parts.extend(str(p) for p in font[1:])
    return " ".join(parts)


# ---------------------------------------------------------------------------
# ttk 样式规格（纯数据）
# 结构：{样式名: {"configure": {选项: 值}, "map": {选项: [(状态, 值), ...]}}}
# ---------------------------------------------------------------------------
_SURFACE = PALETTE["surface"]
_BG = PALETTE["bg"]
_BORDER = PALETTE["border"]
_TEXT = PALETTE["text"]

_FIELD_BASE: dict[str, Any] = {
    "fieldbackground": PALETTE["input_bg"],
    "background": "#EEF1F7",
    "foreground": _TEXT,
    "bordercolor": _BORDER,
    "lightcolor": PALETTE["input_bg"],
    "darkcolor": PALETTE["input_bg"],
    "padding": (5, 3),
    "font": FONTS["body"],
}

_BUTTON_BASE: dict[str, Any] = {
    "background": "#EEF1F7",
    "foreground": _TEXT,
    "bordercolor": _BORDER,
    "lightcolor": "#EEF1F7",
    "darkcolor": "#EEF1F7",
    "padding": (12, 5),
    "font": FONTS["body"],
    "relief": "flat",
    "focuscolor": "",
}

STYLE_SPECS: dict[str, dict[str, Any]] = {
    ".": {
        "configure": {
            "background": _BG,
            "foreground": _TEXT,
            "font": FONTS["body"],
            "bordercolor": _BORDER,
            "lightcolor": _SURFACE,
            "darkcolor": _BORDER,
            "troughcolor": _BG,
            "selectbackground": PALETTE["selection"],
            "selectforeground": _TEXT,
        },
        "map": {
            "background": [("disabled", _BG), ("active", PALETTE["surface_alt"])],
            "foreground": [("disabled", PALETTE["disabled_fg"])],
        },
    },
    # ---------------- 框架 ----------------
    "TFrame": {"configure": {"background": _SURFACE}},
    "Card.TFrame": {"configure": {"background": _SURFACE}},
    "Elevated.TFrame": {"configure": {"background": _SURFACE}},
    "Bg.TFrame": {"configure": {"background": _BG}},
    "Toolbar.TFrame": {"configure": {"background": PALETTE["toolbar_bg"]}},
    # ---------------- 标签 ----------------
    "TLabel": {"configure": {"background": _SURFACE, "foreground": _TEXT, "font": FONTS["body"]}},
    "Bg.TLabel": {"configure": {"background": _BG, "foreground": _TEXT, "font": FONTS["body"]}},
    "Muted.TLabel": {
        "configure": {"background": _BG, "foreground": PALETTE["text_secondary"], "font": FONTS["small"]}
    },
    "Summary.TLabel": {
        "configure": {"background": _BG, "foreground": "#334155", "font": FONTS["body_bold"]}
    },
    "Header.TLabel": {"configure": {"background": _BG, "foreground": _TEXT, "font": FONTS["title"]}},
    "Title.TLabel": {"configure": {"background": _SURFACE, "foreground": _TEXT, "font": FONTS["title"]}},
    "Sub.TLabel": {
        "configure": {"background": _SURFACE, "foreground": PALETTE["text_secondary"], "font": FONTS["small"]}
    },
    "Section.TLabel": {
        "configure": {"background": _SURFACE, "foreground": _TEXT, "font": FONTS["section"]}
    },
    "Card.TLabel": {"configure": {"background": _SURFACE, "foreground": _TEXT, "font": FONTS["body"]}},
    "CardMuted.TLabel": {
        "configure": {"background": _SURFACE, "foreground": PALETTE["text_secondary"], "font": FONTS["small"]}
    },
    "CardError.TLabel": {
        "configure": {"background": _SURFACE, "foreground": PALETTE["danger_text"], "font": FONTS["body"]}
    },
    "CardWarn.TLabel": {
        "configure": {"background": _SURFACE, "foreground": PALETTE["warning_text"], "font": FONTS["body"]}
    },
    "Badge.TLabel": {
        "configure": {
            "background": PALETTE["accent_soft"],
            "foreground": PALETTE["accent"],
            "font": FONTS["small_bold"],
            "padding": (8, 2),
        }
    },
    "Success.TLabel": {
        "configure": {"background": PALETTE["success_soft"], "foreground": PALETTE["success_text"], "font": FONTS["small_bold"]}
    },
    "Warning.TLabel": {
        "configure": {"background": PALETTE["warning_soft"], "foreground": PALETTE["warning_text"], "font": FONTS["small_bold"]}
    },
    "Danger.TLabel": {
        "configure": {"background": PALETTE["danger_soft"], "foreground": PALETTE["danger_text"], "font": FONTS["small_bold"]}
    },
    # ---------------- 卡片 / 分组框 ----------------
    "TLabelframe": {
        "configure": {
            "background": _SURFACE,
            "bordercolor": _BORDER,
            "lightcolor": _SURFACE,
            "darkcolor": _SURFACE,
            "relief": "solid",
            "borderwidth": 1,
            "padding": (10, 6),
        }
    },
    "Card.TLabelframe": {
        "configure": {
            "background": _SURFACE,
            "bordercolor": _BORDER,
            "lightcolor": _SURFACE,
            "darkcolor": _SURFACE,
            "relief": "solid",
            "borderwidth": 1,
            "padding": (10, 6),
        }
    },
    "Card.TLabelframe.Label": {
        "configure": {
            "background": _SURFACE,
            "foreground": PALETTE["heading_fg"],
            "font": FONTS["body_bold"],
        }
    },
    # ---------------- 按钮 ----------------
    "TButton": {
        "configure": dict(_BUTTON_BASE),
        "map": {
            "background": [
                ("disabled", PALETTE["surface_sunken"]),
                ("pressed", "#DDE3EE"),
                ("active", "#E3E8F2"),
            ],
            "foreground": [("disabled", PALETTE["disabled_fg"])],
            "lightcolor": [
                ("disabled", PALETTE["surface_sunken"]),
                ("pressed", "#DDE3EE"),
                ("active", "#E3E8F2"),
            ],
            "darkcolor": [
                ("disabled", PALETTE["surface_sunken"]),
                ("pressed", "#DDE3EE"),
                ("active", "#E3E8F2"),
            ],
        },
    },
    "Accent.TButton": {
        "configure": {
            "background": PALETTE["accent"],
            "foreground": PALETTE["accent_fg"],
            "bordercolor": PALETTE["accent"],
            "lightcolor": PALETTE["accent"],
            "darkcolor": PALETTE["accent"],
            "padding": (14, 5),
            "font": FONTS["body_bold"],
            "relief": "flat",
            "focuscolor": "",
        },
        "map": {
            "background": [
                ("disabled", PALETTE["accent_disabled"]),
                ("pressed", PALETTE["accent_pressed"]),
                ("active", PALETTE["accent_hover"]),
            ],
            "foreground": [("disabled", PALETTE["accent_disabled_fg"])],
            "bordercolor": [
                ("disabled", PALETTE["accent_disabled"]),
                ("pressed", PALETTE["accent_pressed"]),
                ("active", PALETTE["accent_hover"]),
            ],
            "lightcolor": [
                ("disabled", PALETTE["accent_disabled"]),
                ("pressed", PALETTE["accent_pressed"]),
                ("active", PALETTE["accent_hover"]),
            ],
            "darkcolor": [
                ("disabled", PALETTE["accent_disabled"]),
                ("pressed", PALETTE["accent_pressed"]),
                ("active", PALETTE["accent_hover"]),
            ],
        },
    },
    "Primary.TButton": {
        "configure": {
            "background": PALETTE["accent"],
            "foreground": PALETTE["accent_fg"],
            "bordercolor": PALETTE["accent"],
            "lightcolor": PALETTE["accent"],
            "darkcolor": PALETTE["accent"],
            "padding": (14, 5),
            "font": FONTS["body_bold"],
            "relief": "flat",
            "focuscolor": "",
        },
        "map": {
            "background": [
                ("disabled", PALETTE["accent_disabled"]),
                ("pressed", PALETTE["accent_pressed"]),
                ("active", PALETTE["accent_hover"]),
            ],
            "foreground": [("disabled", PALETTE["accent_disabled_fg"])],
            "bordercolor": [
                ("disabled", PALETTE["accent_disabled"]),
                ("pressed", PALETTE["accent_pressed"]),
                ("active", PALETTE["accent_hover"]),
            ],
        },
    },
    "Danger.TButton": {
        "configure": {
            "background": PALETTE["danger_soft"],
            "foreground": PALETTE["danger_text"],
            "bordercolor": "#F3C4C4",
            "lightcolor": PALETTE["danger_soft"],
            "darkcolor": PALETTE["danger_soft"],
            "padding": (14, 5),
            "font": FONTS["body_bold"],
            "relief": "flat",
            "focuscolor": "",
        },
        "map": {
            "background": [
                ("disabled", PALETTE["surface_sunken"]),
                ("pressed", "#F7CACA"),
                ("active", "#FBDCDC"),
            ],
            "foreground": [("disabled", PALETTE["disabled_fg"])],
        },
    },
    "Ghost.TButton": {
        "configure": {
            "background": _SURFACE,
            "foreground": PALETTE["text_secondary"],
            "bordercolor": _SURFACE,
            "lightcolor": _SURFACE,
            "darkcolor": _SURFACE,
            "padding": (10, 4),
            "font": FONTS["body"],
            "relief": "flat",
            "focuscolor": "",
        },
        "map": {
            "background": [("disabled", PALETTE["surface_sunken"]), ("active", PALETTE["accent_soft"])],
            "foreground": [("disabled", PALETTE["disabled_fg"]), ("active", PALETTE["accent"])],
        },
    },
    "Subtle.TButton": {
        "configure": {
            "background": PALETTE["surface_sunken"],
            "foreground": PALETTE["text_secondary"],
            "bordercolor": PALETTE["surface_sunken"],
            "lightcolor": PALETTE["surface_sunken"],
            "darkcolor": PALETTE["surface_sunken"],
            "padding": (10, 4),
            "font": FONTS["body"],
            "relief": "flat",
            "focuscolor": "",
        },
        "map": {
            "background": [("disabled", PALETTE["surface_sunken"]), ("active", "#E7EBF4")],
            "foreground": [("disabled", PALETTE["disabled_fg"]), ("active", _TEXT)],
        },
    },
    "Secondary.TButton": {
        "configure": {
            "background": PALETTE["surface_sunken"],
            "foreground": PALETTE["text_secondary"],
            "bordercolor": PALETTE["surface_sunken"],
            "lightcolor": PALETTE["surface_sunken"],
            "darkcolor": PALETTE["surface_sunken"],
            "padding": (12, 5),
            "font": FONTS["body"],
            "relief": "flat",
            "focuscolor": "",
        },
        "map": {
            "background": [("disabled", PALETTE["surface_sunken"]), ("pressed", "#DDE3EE"), ("active", "#E7EBF4")],
            "foreground": [("disabled", PALETTE["disabled_fg"]), ("active", _TEXT)],
        },
    },
    # ---------------- 输入控件 ----------------
    "TEntry": {
        "configure": dict(_FIELD_BASE),
        "map": {
            "fieldbackground": [
                ("readonly", PALETTE["input_soft"]),
                ("disabled", PALETTE["input_disabled"]),
            ],
            "foreground": [("disabled", PALETTE["disabled_fg"])],
            "bordercolor": [("focus", PALETTE["accent"]), ("disabled", _BORDER)],
            "lightcolor": [("focus", PALETTE["input_bg"])],
            "darkcolor": [("focus", PALETTE["input_bg"])],
        },
    },
    "TSpinbox": {
        "configure": dict(_FIELD_BASE, arrowsize=12, arrowcolor=PALETTE["heading_fg"]),
        "map": {
            "fieldbackground": [
                ("readonly", PALETTE["input_soft"]),
                ("disabled", PALETTE["input_disabled"]),
            ],
            "foreground": [("disabled", PALETTE["disabled_fg"])],
            "arrowcolor": [("disabled", PALETTE["disabled_fg"])],
            "bordercolor": [("focus", PALETTE["accent"]), ("disabled", _BORDER)],
        },
    },
    "TCombobox": {
        "configure": dict(_FIELD_BASE, arrowsize=14, arrowcolor=PALETTE["heading_fg"]),
        "map": {
            "fieldbackground": [
                ("readonly", PALETTE["input_bg"]),
                ("disabled", PALETTE["input_disabled"]),
            ],
            "foreground": [
                ("readonly", _TEXT),
                ("disabled", PALETTE["disabled_fg"]),
            ],
            "background": [("disabled", PALETTE["surface_sunken"]), ("active", "#E3E8F2"), ("readonly", "#EEF1F7")],
            "bordercolor": [("focus", PALETTE["accent"]), ("disabled", _BORDER)],
            "arrowcolor": [("disabled", PALETTE["disabled_fg"])],
            "selectbackground": [("readonly", PALETTE["selection"])],
            "selectforeground": [("readonly", _TEXT)],
        },
    },
    "TCheckbutton": {
        "configure": {
            "background": _SURFACE,
            "foreground": _TEXT,
            "font": FONTS["body"],
            "indicatorbackground": PALETTE["input_bg"],
            "indicatorforeground": PALETTE["accent"],
            "upperbordercolor": _BORDER,
            "lowerbordercolor": _BORDER,
            "padding": (2, 3),
            "focuscolor": "",
        },
        "map": {
            "background": [("active", _SURFACE)],
            "indicatorbackground": [
                ("selected", PALETTE["accent_soft"]),
                ("disabled", PALETTE["input_disabled"]),
            ],
            "indicatorforeground": [("disabled", PALETTE["disabled_fg"])],
            "foreground": [("disabled", PALETTE["disabled_fg"])],
        },
    },
    # ---------------- 表格 ----------------
    "Treeview": {
        "configure": {
            "background": _SURFACE,
            "fieldbackground": _SURFACE,
            "foreground": _TEXT,
            "rowheight": 32,
            "font": FONTS["body"],
            "borderwidth": 0,
            "relief": "flat",
            "bordercolor": _BORDER,
        },
        "map": {
            "background": [("selected", PALETTE["selection"])],
            "foreground": [("selected", PALETTE["selection_fg"])],
        },
    },
    "Treeview.Heading": {
        "configure": {
            "background": PALETTE["heading_bg"],
            "foreground": PALETTE["heading_fg"],
            "relief": "flat",
            "borderwidth": 0,
            "padding": (10, 7),
            "font": FONTS["small_bold"],
        },
        "map": {"background": [("active", "#E8EDF7")], "foreground": [("active", _TEXT)]},
    },
    "Detail.Treeview": {
        "configure": {
            "background": _SURFACE,
            "fieldbackground": _SURFACE,
            "foreground": _TEXT,
            "rowheight": 26,
            "font": FONTS["small"],
            "borderwidth": 1,
            "relief": "solid",
            "bordercolor": _BORDER,
        },
        "map": {
            "background": [("selected", PALETTE["selection"])],
            "foreground": [("selected", PALETTE["selection_fg"])],
        },
    },
    "Detail.Treeview.Heading": {
        "configure": {
            "background": PALETTE["heading_bg"],
            "foreground": PALETTE["heading_fg"],
            "relief": "flat",
            "borderwidth": 0,
            "padding": (8, 4),
            "font": FONTS["small_bold"],
        },
        "map": {"background": [("active", "#E8EDF7")], "foreground": [("active", _TEXT)]},
    },
    "Modern.Treeview": {
        "configure": {
            "background": _SURFACE,
            "fieldbackground": _SURFACE,
            "foreground": _TEXT,
            "rowheight": 32,
            "font": FONTS["body"],
            "borderwidth": 0,
            "relief": "flat",
            "bordercolor": _BORDER,
        },
        "map": {
            "background": [("selected", PALETTE["selection"])],
            "foreground": [("selected", PALETTE["selection_fg"])],
        },
    },
    "Modern.Treeview.Heading": {
        "configure": {
            "background": PALETTE["heading_bg"],
            "foreground": PALETTE["heading_fg"],
            "relief": "flat",
            "borderwidth": 0,
            "padding": (8, 7),
            "font": FONTS["small_bold"],
        },
        "map": {"background": [("active", "#E8EDF7")], "foreground": [("active", _TEXT)]},
    },
    "Modern.Detail.Treeview": {
        "configure": {
            "background": _SURFACE,
            "fieldbackground": _SURFACE,
            "foreground": _TEXT,
            "rowheight": 28,
            "font": FONTS["small"],
            "borderwidth": 1,
            "relief": "solid",
            "bordercolor": _BORDER,
        },
        "map": {
            "background": [("selected", PALETTE["selection"])],
            "foreground": [("selected", PALETTE["selection_fg"])],
        },
    },
    "Modern.Detail.Treeview.Heading": {
        "configure": {
            "background": PALETTE["heading_bg"],
            "foreground": PALETTE["heading_fg"],
            "relief": "flat",
            "borderwidth": 0,
            "padding": (8, 5),
            "font": FONTS["small_bold"],
        },
        "map": {"background": [("active", "#E8EDF7")], "foreground": [("active", _TEXT)]},
    },
    # ---------------- 滚动条 ----------------
    "TScrollbar": {
        "configure": {
            "background": PALETTE["scrollbar"],
            "troughcolor": PALETTE["scrollbar_trough"],
            "bordercolor": PALETTE["scrollbar_trough"],
            "lightcolor": PALETTE["scrollbar"],
            "darkcolor": PALETTE["scrollbar"],
            "arrowcolor": PALETTE["heading_fg"],
            "arrowsize": 11,
            "width": 12,
            "relief": "flat",
        },
        "map": {"background": [("active", PALETTE["scrollbar_hover"])]},
    },
    "Vertical.TScrollbar": {
        "configure": {
            "background": PALETTE["scrollbar"],
            "troughcolor": PALETTE["scrollbar_trough"],
            "bordercolor": PALETTE["scrollbar_trough"],
            "lightcolor": PALETTE["scrollbar"],
            "darkcolor": PALETTE["scrollbar"],
            "arrowcolor": PALETTE["heading_fg"],
            "arrowsize": 11,
            "width": 12,
            "relief": "flat",
        },
        "map": {"background": [("active", PALETTE["scrollbar_hover"])]},
    },
    "Horizontal.TScrollbar": {
        "configure": {
            "background": PALETTE["scrollbar"],
            "troughcolor": PALETTE["scrollbar_trough"],
            "bordercolor": PALETTE["scrollbar_trough"],
            "lightcolor": PALETTE["scrollbar"],
            "darkcolor": PALETTE["scrollbar"],
            "arrowcolor": PALETTE["heading_fg"],
            "arrowsize": 11,
            "width": 12,
            "relief": "flat",
        },
        "map": {"background": [("active", PALETTE["scrollbar_hover"])]},
    },
    # ---------------- 分隔 / 进度条 / 标签页 ----------------
    "TPanedwindow": {"configure": {"background": _BG}},
    "Sash": {
        "configure": {
            "sashthickness": 8,
            "gripcount": 0,
            "background": _BG,
            "bordercolor": _BG,
            "lightcolor": _BG,
            "darkcolor": _BG,
        }
    },
    "TSeparator": {"configure": {"background": _BORDER}},
    "TProgressbar": {
        "configure": {
            "background": PALETTE["accent"],
            "troughcolor": PALETTE["accent_soft"],
            "bordercolor": PALETTE["accent_soft"],
            "lightcolor": PALETTE["accent"],
            "darkcolor": PALETTE["accent"],
        }
    },
    "Horizontal.TProgressbar": {
        "configure": {
            "background": PALETTE["accent"],
            "troughcolor": PALETTE["accent_soft"],
            "bordercolor": PALETTE["accent_soft"],
            "lightcolor": PALETTE["accent"],
            "darkcolor": PALETTE["accent"],
        },
        "map": {"background": [("disabled", PALETTE["disabled_fg"])]},
    },
    "Modern.Horizontal.TProgressbar": {
        "configure": {
            "background": PALETTE["accent"],
            "troughcolor": PALETTE["accent_soft"],
            "bordercolor": PALETTE["accent_soft"],
            "lightcolor": PALETTE["accent"],
            "darkcolor": PALETTE["accent"],
            "thickness": 8,
        },
        "map": {"background": [("disabled", PALETTE["disabled_fg"])]},
    },
    "Modern.Vertical.TProgressbar": {
        "configure": {
            "background": PALETTE["accent"],
            "troughcolor": PALETTE["accent_soft"],
            "bordercolor": PALETTE["accent_soft"],
            "lightcolor": PALETTE["accent"],
            "darkcolor": PALETTE["accent"],
            "thickness": 8,
        },
        "map": {"background": [("disabled", PALETTE["disabled_fg"])]},
    },
    "Modern.Vertical.TScrollbar": {
        "configure": {
            "background": PALETTE["scrollbar"],
            "troughcolor": PALETTE["scrollbar_trough"],
            "bordercolor": PALETTE["scrollbar_trough"],
            "lightcolor": PALETTE["scrollbar"],
            "darkcolor": PALETTE["scrollbar"],
            "arrowcolor": PALETTE["heading_fg"],
            "arrowsize": 11,
            "width": 12,
            "relief": "flat",
        },
        "map": {"background": [("active", PALETTE["scrollbar_hover"])]},
    },
    "Modern.Horizontal.TScrollbar": {
        "configure": {
            "background": PALETTE["scrollbar"],
            "troughcolor": PALETTE["scrollbar_trough"],
            "bordercolor": PALETTE["scrollbar_trough"],
            "lightcolor": PALETTE["scrollbar"],
            "darkcolor": PALETTE["scrollbar"],
            "arrowcolor": PALETTE["heading_fg"],
            "arrowsize": 11,
            "width": 12,
            "relief": "flat",
        },
        "map": {"background": [("active", PALETTE["scrollbar_hover"])]},
    },
    "TNotebook": {"configure": {"background": _BG, "bordercolor": _BORDER}},
    "TNotebook.Tab": {
        "configure": {
            "background": PALETTE["surface_sunken"],
            "foreground": PALETTE["text_secondary"],
            "padding": (12, 6),
            "font": FONTS["body"],
            "borderwidth": 0,
            "focuscolor": "",
        },
        "map": {
            "background": [("selected", _SURFACE), ("active", PALETTE["surface_alt"])],
            "foreground": [("selected", _TEXT), ("active", _TEXT)],
        },
    },
}

# gui.py 旧样式 + 本次新增推荐样式（单测校验全部存在）
REQUIRED_STYLES: frozenset[str] = frozenset(
    {
        # gui.py 旧 _setup_style 配置 / 引用的样式
        ".",
        "TFrame",
        "Bg.TFrame",
        "TLabel",
        "Bg.TLabel",
        "Muted.TLabel",
        "Summary.TLabel",
        "Header.TLabel",
        "Card.TLabel",
        "CardMuted.TLabel",
        "CardError.TLabel",
        "CardWarn.TLabel",
        "Card.TLabelframe",
        "Card.TLabelframe.Label",
        "TButton",
        "Accent.TButton",
        "Danger.TButton",
        "TEntry",
        "TSpinbox",
        "TCombobox",
        "TCheckbutton",
        "Treeview",
        "Treeview.Heading",
        "Detail.Treeview",
        "Detail.Treeview.Heading",
        "TScrollbar",
        "TPanedwindow",
        "Sash",
        # 新增推荐样式
        "Title.TLabel",
        "Sub.TLabel",
        "Section.TLabel",
        "Badge.TLabel",
        "Toolbar.TFrame",
        "Card.TFrame",
        "Elevated.TFrame",
        "TLabelframe",
        "TProgressbar",
        "Ghost.TButton",
        "Primary.TButton",
        "Subtle.TButton",
        "Modern.Treeview",
        "Modern.Treeview.Heading",
        "Modern.Detail.Treeview",
        "Modern.Detail.Treeview.Heading",
        "Vertical.TScrollbar",
        "Horizontal.TScrollbar",
        "Horizontal.TProgressbar",
        "TNotebook",
        "TNotebook.Tab",
        "TSeparator",
        "Success.TLabel",
        "Warning.TLabel",
        "Danger.TLabel",
        "Secondary.TButton",
        "Modern.Horizontal.TProgressbar",
        "Modern.Vertical.TProgressbar",
        "Modern.Vertical.TScrollbar",
        "Modern.Horizontal.TScrollbar",
    }
)

# 经典 tk 控件（未套 ttk 样式的 Text/Entry/Listbox/Menu 等）通过 option_add 设置默认值
OPTION_DEFAULTS: dict[str, str] = {
    "*TCombobox*Listbox.font": _font_string(FONTS["body"]),
    "*TCombobox*Listbox.background": PALETTE["surface"],
    "*TCombobox*Listbox.foreground": _TEXT,
    "*TCombobox*Listbox.selectBackground": PALETTE["selection"],
    "*TCombobox*Listbox.selectForeground": PALETTE["text"],
    "*Text.background": PALETTE["log_bg"],
    "*Text.foreground": PALETTE["log_fg"],
    "*Text.insertBackground": PALETTE["log_fg"],
    "*Text.selectBackground": PALETTE["log_select"],
    "*Text.selectForeground": "#FFFFFF",
    "*Text.font": _font_string(FONTS["mono"]),
    "*Text.relief": "flat",
    "*Text.borderWidth": "0",
    "*Text.highlightThickness": "0",
    "*Text.padX": "10",
    "*Text.padY": "8",
    "*Entry.background": PALETTE["input_bg"],
    "*Entry.foreground": _TEXT,
    "*Entry.insertBackground": _TEXT,
    "*Entry.selectBackground": PALETTE["selection"],
    "*Entry.selectForeground": _TEXT,
    "*Entry.relief": "flat",
    "*Entry.highlightThickness": "0",
    "*Listbox.background": PALETTE["surface"],
    "*Listbox.foreground": _TEXT,
    "*Listbox.selectBackground": PALETTE["selection"],
    "*Listbox.selectForeground": _TEXT,
    "*Menu.background": PALETTE["surface"],
    "*Menu.foreground": _TEXT,
    "*Scrollbar.background": PALETTE["scrollbar"],
    "*Scrollbar.troughColor": PALETTE["scrollbar_trough"],
    "*Scrollbar.activeBackground": PALETTE["scrollbar_hover"],
    "*Scrollbar.relief": "flat",
    "*Scrollbar.borderWidth": "0",
    "*Scrollbar.highlightThickness": "0",
    "*Scrollbar.width": "12",
    "*Canvas.background": _SURFACE,
    "*Canvas.highlightThickness": "0",
    "*Toplevel.background": _BG,
    "*Button.relief": "flat",
    "*Button.highlightThickness": "0",
}

# 日志 Text 的 tag 前景色（与 gui.py 日志 level 一致）
LOG_TAG_COLORS: dict[str, str] = {
    "time": PALETTE["log_time"],
    "info": PALETTE["log_info"],
    "muted": PALETTE["log_muted"],
    "stopped": PALETTE["log_muted"],
    "error": PALETTE["log_error"],
    "ready": PALETTE["log_success"],
    "attempt": PALETTE["log_warning"],
}


def _apply_option_defaults(root: tk.Misc) -> None:
    for pattern, value in OPTION_DEFAULTS.items():
        try:
            root.option_add(pattern, value)
        except tk.TclError:
            pass


def _apply_style_specs(style: ttk.Style) -> None:
    for name, spec in STYLE_SPECS.items():
        cfg = spec.get("configure") or {}
        if cfg:
            try:
                style.configure(name, **cfg)
            except tk.TclError:
                # 某个选项不被当前 Tk 支持时逐项降级，保证其余选项生效
                for opt, val in cfg.items():
                    try:
                        style.configure(name, **{opt: val})
                    except tk.TclError:
                        pass
        for opt, state_list in (spec.get("map") or {}).items():
            try:
                style.map(name, **{opt: state_list})
            except tk.TclError:
                pass


def apply_theme(root: tk.Misc) -> dict[str, Any]:
    """应用 clam 主题与全部自定义样式；幂等，可重复调用。

    返回字典：``palette`` / ``fonts`` / ``tone_colors`` / ``style`` 以及展开的
    色板键（如 ``bg``）与字体键（如 ``body``），便于调用方直接取用。
    """
    try:
        style = ttk.Style(root)
    except tk.TclError:
        style = None
    if style is not None:
        try:
            if "clam" in style.theme_names():
                style.theme_use("clam")
        except tk.TclError:
            pass
        _apply_style_specs(style)

    _apply_option_defaults(root)
    try:
        root.configure(background=PALETTE["bg"])
    except tk.TclError:
        pass

    result: dict[str, Any] = {
        "palette": PALETTE,
        "fonts": FONTS,
        "tone_colors": TONE_COLORS,
        "style": style,
    }
    result.update(PALETTE)
    result.update(FONTS)
    return result


def configure_log_text(text_widget: tk.Misc) -> tk.Misc:
    """给日志 Text / ScrolledText 套用深色终端配色、等宽字体与日志 tag 颜色。"""
    opts: dict[str, Any] = {
        "bg": PALETTE["log_bg"],
        "fg": PALETTE["log_fg"],
        "insertbackground": PALETTE["log_fg"],
        "selectbackground": PALETTE["log_select"],
        "selectforeground": "#FFFFFF",
        "font": _font_string(FONTS["mono"]),
        "relief": "flat",
        "bd": 0,
        "highlightthickness": 0,
        "padx": 10,
        "pady": 8,
        "wrap": "word",
    }
    for opt, val in opts.items():
        try:
            text_widget.configure(**{opt: val})
        except tk.TclError:
            pass
    for tag, color in LOG_TAG_COLORS.items():
        try:
            text_widget.tag_configure(tag, foreground=color)
        except tk.TclError:
            pass
    try:
        text_widget.tag_configure("time", font=_font_string(FONTS["mono"]))
    except tk.TclError:
        pass
    return text_widget


TREE_TAG_SPECS: dict[str, dict[str, str]] = {
    "row_even": {"background": PALETTE["surface"]},
    "row_odd": {"background": PALETTE["row_alt"]},
    "d_even": {"background": PALETTE["surface"]},
    "d_odd": {"background": PALETTE["row_alt"]},
    "g_busy": {"foreground": PALETTE["warning_text"]},
    "g_ready": {"foreground": PALETTE["success_text"]},
    "g_failed": {"foreground": PALETTE["danger_text"]},
    "g_stopped": {"foreground": PALETTE["text_secondary"]},
    "g_idle": {"foreground": PALETTE["text_secondary"]},
}


def style_tree(
    tree: tk.Misc,
    columns_widths: Optional[Any] = None,
    detail: Optional[bool] = None,
) -> tk.Misc:
    """给 Treeview 套用行/状态 tag 颜色，可选设置列宽。

    ``columns_widths`` 可为：
        * ``{列 id: 宽度}`` 映射；
        * ``[宽度, ...]`` 列表（顺序对应 ``tree["columns"]``）；
        * ``[(列 id, 宽度), ...]`` 序列。
    ``detail`` 为 None 时按 style 名是否包含 ``Detail`` 自动判断。
    """
    if detail is None:
        try:
            style_name = str(tree.cget("style") or "")
        except (tk.TclError, AttributeError):
            style_name = ""
        detail = "Detail" in style_name

    for tag, opts in TREE_TAG_SPECS.items():
        try:
            tree.tag_configure(tag, **opts)
        except tk.TclError:
            pass

    if columns_widths is None:
        return tree

    items: Iterable[tuple[Any, Any]]
    if isinstance(columns_widths, Mapping):
        items = list(columns_widths.items())
    else:
        seq = list(columns_widths)
        if seq and not isinstance(seq[0], (tuple, list)):
            try:
                cols = list(tree["columns"])
            except (tk.TclError, KeyError, AttributeError):
                cols = []
            items = list(zip(cols, seq))
        else:
            items = [tuple(pair) for pair in seq if isinstance(pair, (tuple, list)) and len(pair) >= 2]

    for cid, width in items:
        try:
            tree.column(str(cid), width=int(width))
        except (tk.TclError, ValueError, TypeError):
            pass
    return tree
