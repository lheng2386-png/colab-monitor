"""tests.test_theme -- theme.py 设计系统单元测试。

覆盖：
    * PALETTE 键完整、颜色格式合法；
    * TONE_COLORS / LOG_TAG_COLORS 覆盖 gui.py 的日志 level 与 Treeview tag；
    * FONTS 关键键存在、字体元组合法；
    * STYLE_SPECS 包含 gui.py 实际引用的所有 style 名；
    * apply_theme / configure_log_text / style_tree 可调用；
    * 可选（有 Tk 环境时）创建隐藏窗口实际应用主题并验证样式查询。
"""

import os
import re
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import theme  # noqa: E402

HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")

# gui.py 日志 level / Treeview 状态 tag 必须被覆盖
REQUIRED_TONES = (
    "success", "ok", "ready",
    "warning", "warn", "attempt", "busy",
    "danger", "error", "err", "failed",
    "muted", "stopped", "idle",
    "info", "neutral", "accent",
)
REQUIRED_LOG_TAGS = ("time", "info", "muted", "stopped", "error", "ready", "attempt")
REQUIRED_TREE_TAGS = (
    "row_even", "row_odd", "g_busy", "g_ready", "g_failed", "g_stopped", "g_idle",
    "d_even", "d_odd",
)


class PaletteTest(unittest.TestCase):
    def test_required_keys(self):
        required = {
            "bg", "surface", "border", "text", "text_secondary", "text_muted",
            "accent", "accent_hover", "accent_soft", "success", "success_soft",
            "warning", "warning_soft", "danger", "danger_soft", "selection",
            "row_alt", "log_bg", "log_fg", "heading_bg", "heading_fg",
            "input_bg", "input_disabled", "scrollbar", "scrollbar_trough",
        }
        self.assertTrue(required.issubset(theme.PALETTE.keys()))
        for key in required:
            self.assertRegex(theme.PALETTE[key], HEX_COLOR_RE, key)

    def test_all_palette_values_are_hex(self):
        for key, value in theme.PALETTE.items():
            self.assertRegex(value, HEX_COLOR_RE, key)

    def test_palette_values_have_no_leading_trailing_space(self):
        for key, value in theme.PALETTE.items():
            self.assertEqual(value, value.strip(), key)

    def test_key_palette_values(self):
        p = theme.PALETTE
        self.assertEqual(p["bg"].upper(), "#F6F7FB")
        self.assertEqual(p["surface"].upper(), "#FFFFFF")
        self.assertEqual(p["border"].upper(), "#E3E6EF")
        self.assertEqual(p["text"].upper(), "#1F2430")
        self.assertEqual(p["text_secondary"].upper(), "#6B7280")
        self.assertEqual(p["accent"].upper(), "#4F6BED")
        self.assertEqual(p["accent_soft"].upper(), "#EEF1FD")
        self.assertEqual(p["success"].upper(), "#16A34A")
        self.assertEqual(p["success_soft"].upper(), "#E8F7EE")
        self.assertEqual(p["warning"].upper(), "#D97706")
        self.assertEqual(p["warning_soft"].upper(), "#FEF3E2")
        self.assertEqual(p["danger"].upper(), "#DC2626")
        self.assertEqual(p["danger_soft"].upper(), "#FDECEC")
        self.assertEqual(p["selection"].upper(), "#E8EEFF")
        self.assertEqual(p["log_bg"].upper(), "#111827")
        self.assertEqual(p["log_fg"].upper(), "#E5E7EB")


class ToneColorsTest(unittest.TestCase):
    def test_required_tones_present(self):
        for tone in REQUIRED_TONES:
            self.assertIn(tone, theme.TONE_COLORS)

    def test_tone_values_are_fg_bg_hex_pairs(self):
        for tone, value in theme.TONE_COLORS.items():
            self.assertIsInstance(value, tuple, tone)
            self.assertEqual(len(value), 2, tone)
            fg, bg = value
            self.assertRegex(fg, HEX_COLOR_RE, tone)
            self.assertRegex(bg, HEX_COLOR_RE, tone)

    def test_log_tag_colors_cover_gui_levels(self):
        for tag in REQUIRED_LOG_TAGS:
            self.assertRegex(theme.LOG_TAG_COLORS[tag], HEX_COLOR_RE, tag)

    def test_tree_tags_cover_gui_tags(self):
        for tag in REQUIRED_TREE_TAGS:
            self.assertIn(tag, theme.TREE_TAG_SPECS)
            for value in theme.TREE_TAG_SPECS[tag].values():
                self.assertRegex(value, HEX_COLOR_RE, tag)


class FontsTest(unittest.TestCase):
    def test_required_font_keys(self):
        for key in ("title", "heading", "section", "body", "body_bold",
                    "small", "small_bold", "mono", "mono_bold", "mono_small"):
            self.assertIn(key, theme.FONTS)

    def test_font_tuples_well_formed(self):
        for key, font in theme.FONTS.items():
            self.assertIsInstance(font, tuple, key)
            self.assertGreaterEqual(len(font), 2, key)
            self.assertIsInstance(font[0], str, key)
            self.assertTrue(font[0].strip(), key)
            self.assertIsInstance(font[1], int, key)
            self.assertGreater(font[1], 0, key)
            if len(font) > 2:
                self.assertIn(font[2], ("bold", "normal", "italic", "roman"), key)

    def test_title_and_heading_bold(self):
        self.assertIn("bold", theme.FONTS["title"])
        self.assertIn("bold", theme.FONTS["heading"])
        self.assertIn("bold", theme.FONTS["body_bold"])

    def test_font_sizes(self):
        self.assertEqual(theme.FONTS["title"][1], 15)
        self.assertEqual(theme.FONTS["body"][1], 11)
        self.assertEqual(theme.FONTS["small"][1], 10)
        self.assertEqual(theme.FONTS["mono"][1], 11)

    def test_font_string_helper(self):
        s = theme._font_string(("PingFang SC", 11, "bold"))
        self.assertEqual(s, "{PingFang SC} 11 bold")
        self.assertEqual(theme._font_string(("Menlo", 11)), "{Menlo} 11")


class StyleSpecsTest(unittest.TestCase):
    def test_style_specs_and_required_styles_agree(self):
        self.assertEqual(set(theme.REQUIRED_STYLES), set(theme.STYLE_SPECS))

    def test_gui_style_references_are_covered(self):
        gui_path = os.path.join(os.path.dirname(__file__), "..", "gui.py")
        with open(gui_path, encoding="utf-8") as fh:
            src = fh.read()
        used = set(re.findall(r'style="([^"]+)"', src))
        self.assertTrue(used, "expected style literals in gui.py")
        missing = sorted(s for s in used if s not in theme.REQUIRED_STYLES)
        self.assertEqual(missing, [], f"gui.py uses unthemed styles: {missing}")

    def test_gui_config_style_references_are_covered(self):
        path = os.path.join(os.path.dirname(__file__), "..", "gui_config.py")
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        used = set(re.findall(r'style="([^"]+)"', src))
        missing = sorted(s for s in used if s not in theme.REQUIRED_STYLES)
        self.assertEqual(missing, [])

    def test_required_styles_include_legacy_gui_setup_names(self):
        legacy = {
            ".", "TFrame", "Bg.TFrame", "TLabel", "Bg.TLabel", "Muted.TLabel",
            "Summary.TLabel", "Header.TLabel", "Card.TLabel", "CardMuted.TLabel",
            "CardError.TLabel", "CardWarn.TLabel", "Card.TLabelframe",
            "Card.TLabelframe.Label", "TButton", "Accent.TButton", "Danger.TButton",
            "TEntry", "TSpinbox", "TCombobox", "TCheckbutton", "Treeview",
            "Treeview.Heading", "Detail.Treeview", "Detail.Treeview.Heading",
            "TScrollbar", "TPanedwindow", "Sash",
        }
        self.assertTrue(legacy.issubset(theme.REQUIRED_STYLES))

    def test_specs_colors_are_valid(self):
        for name, spec in theme.STYLE_SPECS.items():
            self.assertIn("configure", spec, name)
            for opt, val in spec["configure"].items():
                if isinstance(val, str) and val.startswith("#"):
                    self.assertRegex(val, HEX_COLOR_RE, f"{name}.{opt}")
            for opt, state_list in (spec.get("map") or {}).items():
                self.assertIsInstance(state_list, (list, tuple), f"{name}.{opt}")
                for item in state_list:
                    self.assertEqual(len(item), 2, f"{name}.{opt}")
                    value = item[1]
                    if isinstance(value, str) and value.startswith("#"):
                        self.assertRegex(value, HEX_COLOR_RE, f"{name}.{opt}")

    def test_font_options_in_specs_are_tuples(self):
        seen = 0
        for name, spec in theme.STYLE_SPECS.items():
            font = spec["configure"].get("font")
            if font is not None:
                seen += 1
                self.assertIsInstance(font, tuple, name)
        self.assertGreater(seen, 10)

    def test_option_defaults_valid(self):
        self.assertIn("*TCombobox*Listbox.font", theme.OPTION_DEFAULTS)
        self.assertIn("*Text.font", theme.OPTION_DEFAULTS)
        self.assertIn("*Text.background", theme.OPTION_DEFAULTS)
        self.assertIn("*Listbox.background", theme.OPTION_DEFAULTS)
        for val in theme.OPTION_DEFAULTS.values():
            self.assertIsInstance(val, str)


class ApiTest(unittest.TestCase):
    def test_public_api_callables(self):
        self.assertTrue(callable(theme.apply_theme))
        self.assertTrue(callable(theme.configure_log_text))
        self.assertTrue(callable(theme.style_tree))

    def test_apply_theme_without_error_when_root_stub_fails(self):
        class Boom:
            def option_add(self, *a, **k):
                raise RuntimeError("no tk")
            def configure(self, *a, **k):
                raise RuntimeError("no tk")

        # 无 Tk 时 ttk.Style(Boom) 会报错；apply_theme 应尽量不崩溃或以 TclError 形态传播
        try:
            res = theme.apply_theme(Boom())
        except Exception as exc:  # noqa: BLE001
            self.assertTrue(str(exc))
        else:
            self.assertIsInstance(res, dict)
            self.assertIs(res["palette"], theme.PALETTE)


class TkIntegrationTest(unittest.TestCase):
    """有可用显示环境时，真实创建隐藏窗口验证 apply_theme 幂等与样式生效。"""

    def _make_root(self):
        try:
            import tkinter as tk
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"tkinter unavailable: {exc}")
        try:
            root = tk.Tk()
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"no display for Tk: {exc}")
        root.withdraw()
        self.addCleanup(root.destroy)
        return tk, root

    def test_apply_theme_idempotent_and_returns_dict(self):
        tk, root = self._make_root()
        from tkinter import ttk
        res1 = theme.apply_theme(root)
        res2 = theme.apply_theme(root)
        self.assertIsInstance(res1, dict)
        self.assertIsInstance(res2, dict)
        self.assertIs(res1["palette"], theme.PALETTE)
        self.assertIs(res1["fonts"], theme.FONTS)
        self.assertEqual(res1["bg"], theme.PALETTE["bg"])
        self.assertEqual(res1["body"], theme.FONTS["body"])

        style = ttk.Style(root)
        self.assertEqual(style.theme_use(), "clam")
        self.assertEqual(str(style.lookup("Bg.TFrame", "background")).upper(),
                         theme.PALETTE["bg"].upper())
        rh = int(float(style.lookup("Modern.Treeview", "rowheight")))
        self.assertGreaterEqual(rh, 28)
        self.assertEqual(str(style.lookup("Treeview", "rowheight")).strip(), "32")

    def test_apply_theme_widgets_constructible(self):
        tk, root = self._make_root()
        from tkinter import ttk
        theme.apply_theme(root)
        widgets = [
            ttk.Frame(root, style="Bg.TFrame"),
            ttk.Label(root, style="Header.TLabel", text="t"),
            ttk.Label(root, style="Title.TLabel", text="t"),
            ttk.Label(root, style="Sub.TLabel", text="t"),
            ttk.Label(root, style="Section.TLabel", text="t"),
            ttk.Label(root, style="Badge.TLabel", text="t"),
            ttk.Label(root, style="CardMuted.TLabel", text="t"),
            ttk.Label(root, style="CardError.TLabel", text="t"),
            ttk.Label(root, style="CardWarn.TLabel", text="t"),
            ttk.Button(root, style="Accent.TButton", text="b"),
            ttk.Button(root, style="Primary.TButton", text="b"),
            ttk.Button(root, style="Danger.TButton", text="b"),
            ttk.Button(root, style="Ghost.TButton", text="b"),
            ttk.Button(root, style="Subtle.TButton", text="b"),
            ttk.Entry(root, style="TEntry"),
            ttk.Spinbox(root, style="TSpinbox"),
            ttk.Combobox(root, style="TCombobox"),
            ttk.Checkbutton(root, style="TCheckbutton", text="c"),
            ttk.Treeview(root, columns=("a",), show="headings", style="Modern.Treeview"),
            ttk.Treeview(root, columns=("a",), show="headings", style="Modern.Detail.Treeview"),
            ttk.Treeview(root, columns=("a",), show="headings", style="Detail.Treeview"),
            ttk.Scrollbar(root, orient="vertical", style="Vertical.TScrollbar"),
            ttk.Scrollbar(root, orient="horizontal", style="Horizontal.TScrollbar"),
            ttk.Progressbar(root, mode="determinate", style="Horizontal.TProgressbar"),
            ttk.LabelFrame(root, style="Card.TLabelframe", text="x"),
            ttk.Panedwindow(root, orient="horizontal"),
            ttk.Separator(root, orient="horizontal", style="TSeparator"),
        ]
        for w in widgets:
            w.destroy()

    def test_new_alias_styles_constructible(self):
        tk, root = self._make_root()
        from tkinter import ttk
        theme.apply_theme(root)
        widgets = [
            ttk.Label(root, style="Success.TLabel", text="s"),
            ttk.Label(root, style="Warning.TLabel", text="w"),
            ttk.Label(root, style="Danger.TLabel", text="d"),
            ttk.Button(root, style="Secondary.TButton", text="b"),
            ttk.Progressbar(root, style="Modern.Horizontal.TProgressbar", value=30),
            ttk.Progressbar(root, orient="vertical", style="Modern.Vertical.TProgressbar", value=30),
            ttk.Scrollbar(root, orient="vertical", style="Modern.Vertical.TScrollbar"),
            ttk.Scrollbar(root, orient="horizontal", style="Modern.Horizontal.TScrollbar"),
        ]
        for w in widgets:
            w.destroy()

    def test_all_spec_options_accepted_by_tk(self):
        tk, root = self._make_root()
        from tkinter import ttk
        theme.apply_theme(root)
        style = ttk.Style(root)
        for name, spec in theme.STYLE_SPECS.items():
            for opt, val in (spec.get("configure") or {}).items():
                try:
                    style.configure(name, **{opt: val})
                except tk.TclError as exc:  # pragma: no cover - failure path
                    self.fail(f"{name}.{opt} rejected: {exc}")
            for opt, states in (spec.get("map") or {}).items():
                try:
                    style.map(name, **{opt: states})
                except tk.TclError as exc:  # pragma: no cover - failure path
                    self.fail(f"{name} map {opt} rejected: {exc}")

    def test_classic_widget_option_defaults_applied(self):
        tk, root = self._make_root()
        theme.apply_theme(root)
        log = tk.Text(root)
        self.assertEqual(str(log.cget("bg")).upper(), theme.PALETTE["log_bg"].upper())
        self.assertEqual(str(log.cget("fg")).upper(), theme.PALETTE["log_fg"].upper())
        sb = tk.Scrollbar(root)
        self.assertEqual(str(sb.cget("background")).upper(), theme.PALETTE["scrollbar"].upper())
        entry = tk.Entry(root)
        self.assertEqual(str(entry.cget("background")).upper(), theme.PALETTE["input_bg"].upper())
        lb = tk.Listbox(root)
        self.assertEqual(str(lb.cget("selectbackground")).upper(), theme.PALETTE["selection"].upper())
        for w in (log, sb, entry, lb):
            w.destroy()

    def test_configure_log_text_and_style_tree(self):
        tk, root = self._make_root()
        from tkinter import scrolledtext, ttk
        theme.apply_theme(root)
        log = scrolledtext.ScrolledText(root, height=3)
        theme.configure_log_text(log)
        self.assertEqual(str(log.cget("bg")).upper(), theme.PALETTE["log_bg"].upper())
        self.assertEqual(str(log.cget("fg")).upper(), theme.PALETTE["log_fg"].upper())
        for tag in REQUIRED_LOG_TAGS:
            self.assertTrue(log.tag_cget(tag, "foreground") or tag == "info")

        tv = ttk.Treeview(root, columns=("a", "b"), show="headings", style="Modern.Treeview")
        theme.style_tree(tv, {"a": 120, "b": 90})
        self.assertEqual(int(tv.column("a", "width")), 120)
        self.assertEqual(int(tv.column("b", "width")), 90)
        self.assertTrue(tv.tag_configure("g_ready", "foreground"))
        self.assertTrue(tv.tag_configure("row_odd", "background"))

        tv2 = ttk.Treeview(root, columns=("a", "b"), show="headings", style="Detail.Treeview")
        theme.style_tree(tv2, [100, 80])
        self.assertEqual(int(tv2.column("a", "width")), 100)
        self.assertEqual(int(tv2.column("b", "width")), 80)
        for w in (log, tv, tv2):
            w.destroy()


if __name__ == "__main__":
    unittest.main()
