"""tests.test_rates — rates 模块（加速器 CU/h 估算参考表）单元测试。"""

import json
import math
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import config  # noqa: E402
import rates  # noqa: E402


class TestDefaultRates(unittest.TestCase):
    def test_every_config_choice_has_default_rate(self):
        for accel in list(config.GPU_CHOICES) + list(config.TPU_CHOICES):
            with self.subTest(accel=accel):
                rate = rates.rate_for(accel)
                self.assertIsNotNone(rate, f"{accel} 缺少默认速率")
                self.assertIsInstance(rate, float)
                self.assertTrue(math.isfinite(rate))
                self.assertGreater(rate, 0)

    def test_cpu_baseline_exists(self):
        self.assertIsNotNone(rates.rate_for("CPU"))
        self.assertGreater(rates.rate_for("CPU"), 0)

    def test_all_default_rates_positive_finite(self):
        table = rates.default_rates()
        self.assertTrue(table)
        for key, value in table.items():
            with self.subTest(key=key):
                self.assertIsInstance(value, (int, float))
                self.assertTrue(math.isfinite(value))
                self.assertGreater(value, 0)

    def test_default_rates_returns_copy(self):
        table = rates.default_rates()
        table["T4"] = 999.0
        table["NEW"] = 1.0
        self.assertNotEqual(rates.rate_for("T4"), 999.0)
        self.assertIsNone(rates.rate_for("NEW"))
        # 原始 DEFAULT_RATES 不应被污染
        self.assertEqual(rates.DEFAULT_RATES["T4"], rates.rate_for("T4"))

    def test_rate_note_mentions_estimate_and_override(self):
        self.assertIn("估算", rates.RATE_NOTE)
        self.assertIn("覆盖", rates.RATE_NOTE)

    def test_no_tkinter_import(self):
        with open(rates.__file__, encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("import tkinter", src)
        self.assertNotIn("from tkinter", src)


class TestLookupNormalization(unittest.TestCase):
    def test_case_insensitive_gpu(self):
        for accel in config.GPU_CHOICES:
            for variant in (accel, accel.lower(), accel.upper(), f"  {accel.lower()}  "):
                with self.subTest(variant=variant):
                    self.assertEqual(rates.rate_for(variant), rates.rate_for(accel))

    def test_tpu_with_and_without_prefix(self):
        for accel in config.TPU_CHOICES:
            expected = rates.rate_for(accel)
            for variant in (
                accel.lower(),
                f"TPU {accel}",
                f"tpu {accel.lower()}",
                f"TPU-{accel}",
                f"TPU_{accel.lower()}",
            ):
                with self.subTest(variant=variant):
                    self.assertIsNotNone(expected)
                    self.assertEqual(rates.rate_for(variant), expected)

    def test_tpu_display_name_has_tpu_prefix(self):
        self.assertEqual(rates.format_rate("V5E1"), rates.format_rate("TPU V5E1"))

    def test_unknown_and_invalid_inputs(self):
        for bad in ("A200", "K80", "unknown", "", "   ", None, 123, [], {}):
            with self.subTest(bad=bad):
                self.assertIsNone(rates.rate_for(bad))
                self.assertEqual(rates.format_rate(bad), "—")


class TestOverrides(unittest.TestCase):
    def test_override_precedence(self):
        ov = {"T4": 2.0, "A100": 7.5}
        self.assertEqual(rates.rate_for("T4", ov), 2.0)
        self.assertEqual(rates.rate_for("t4", ov), 2.0)
        self.assertEqual(rates.rate_for("A100", ov), 7.5)
        # 未覆盖的仍走默认
        self.assertEqual(rates.rate_for("H100", ov), rates.rate_for("H100"))

    def test_override_tpu_name_variants(self):
        self.assertEqual(rates.rate_for("V5E1", {"TPU V5E1": 4.0}), 4.0)
        self.assertEqual(rates.rate_for("TPU V5E1", {"v5e1": 4.0}), 4.0)
        self.assertEqual(rates.rate_for("tpu-v6e1", {"TPU_V6E1": 6.5}), 6.5)

    def test_override_can_add_new_accelerator(self):
        auto = {"A200": 12.0}
        self.assertEqual(rates.rate_for("A200"), None)
        self.assertEqual(rates.rate_for("a200", auto), 12.0)
        self.assertEqual(rates.format_rate("A200", auto), "≈12 CU/h")

    def test_override_invalid_values_ignored_and_fallback(self):
        base = rates.rate_for("T4")
        ov = {
            "T4": "fast",
            "A100": 0,
            "H100": -5,
            "L4": float("nan"),
            "G4": float("inf"),
            "CPU": True,
        }
        self.assertEqual(rates.rate_for("T4", ov), base)
        for accel in ("A100", "H100", "L4", "G4", "CPU"):
            with self.subTest(accel=accel):
                self.assertEqual(rates.rate_for(accel, ov), rates.rate_for(accel))

    def test_override_none_or_non_dict(self):
        self.assertEqual(rates.rate_for("T4", None), rates.rate_for("T4"))
        self.assertEqual(rates.rate_for("T4", "T4=9"), rates.rate_for("T4"))
        self.assertEqual(rates.rate_for("T4", ["T4"]), rates.rate_for("T4"))

    def test_override_does_not_mutate_input_or_default(self):
        ov = {"t4": 4.0}
        rates.rate_for("T4", ov)
        self.assertEqual(ov, {"t4": 4.0})
        self.assertNotEqual(rates.rate_for("T4"), 4.0)


class TestFormatAndSummary(unittest.TestCase):
    def test_format_rate(self):
        self.assertEqual(rates.format_rate("T4"), "≈1.5 CU/h")
        self.assertEqual(rates.format_rate("H100"), "≈19 CU/h")
        self.assertEqual(rates.format_rate("A100"), "≈9.5 CU/h")
        self.assertEqual(rates.format_rate("T4", {"T4": 1.25}), "≈1.25 CU/h")
        self.assertEqual(rates.format_rate("NOPE"), "—")

    def test_rates_summary(self):
        summary = rates.rates_summary(list(config.GPU_CHOICES))
        self.assertEqual(
            summary,
            "T4 ≈1.5 · L4 ≈3.5 · G4 ≈3.5 · A100 ≈9.5 · H100 ≈19 CU/h",
        )
        self.assertEqual(rates.rates_summary(["T4", "A100"]), "T4 ≈1.5 · A100 ≈9.5 CU/h")
        self.assertIn("TPU V5E1 ≈3", rates.rates_summary(config.TPU_CHOICES))
        self.assertIn("TPU V6E1 ≈5", rates.rates_summary(config.TPU_CHOICES))

    def test_rates_summary_overrides(self):
        out = rates.rates_summary(["t4", "A100"], {"T4": 2.0, "A100": 8})
        self.assertEqual(out, "T4 ≈2 · A100 ≈8 CU/h")

    def test_rates_summary_dedup_and_unknown(self):
        self.assertEqual(rates.rates_summary(["T4", "t4", "A100", "FOO"]), "T4 ≈1.5 · A100 ≈9.5 CU/h")
        self.assertEqual(rates.rates_summary([]), "—")
        self.assertEqual(rates.rates_summary(["FOO", "BAR"]), "—")
        self.assertEqual(rates.rates_summary(None), "—")

    def test_rates_summary_accepts_generator(self):
        gen = (a for a in ("T4", "A100"))
        self.assertEqual(rates.rates_summary(gen), "T4 ≈1.5 · A100 ≈9.5 CU/h")

    def test_rates_summary_single_string_not_split(self):
        self.assertEqual(rates.rates_summary("A100"), "A100 ≈9.5 CU/h")


class TestLoadOverrides(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, content, name="rates.json"):
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        return path

    def test_missing_file_returns_empty(self):
        self.assertEqual(rates.load_overrides(os.path.join(self.dir, "nope.json")), {})

    def test_default_path_nonexistent_does_not_raise(self):
        # 默认路径可能不存在；只要求不抛异常且返回 dict
        self.assertIsInstance(rates.load_overrides(), dict)

    def test_valid_file(self):
        path = self._write(json.dumps({"T4": 1.2, "A100": 8, "TPU V5E1": 2.5}))
        loaded = rates.load_overrides(path)
        self.assertEqual(loaded, {"T4": 1.2, "A100": 8.0, "V5E1": 2.5})
        self.assertEqual(rates.rate_for("T4", loaded), 1.2)
        self.assertEqual(rates.rate_for("v5e1", loaded), 2.5)

    def test_invalid_json_returns_empty(self):
        self.assertEqual(rates.load_overrides(self._write("{not json")), {})

    def test_non_dict_top_level_returns_empty(self):
        for content in ("[1, 2]", '"T4"', "123", "null", "true"):
            with self.subTest(content=content):
                self.assertEqual(rates.load_overrides(self._write(content)), {})

    def test_filters_bad_entries(self):
        content = json.dumps(
            {
                "T4": 1.5,
                "a100": "9",
                "H100": 0,
                "L4": -1,
                "G4": True,
                "CPU": None,
                "X": [1],
                "": 5,
            }
        )
        self.assertEqual(rates.load_overrides(self._write(content)), {"T4": 1.5})

    def test_non_utf8_and_directory_do_not_raise(self):
        path = os.path.join(self.dir, "bin.json")
        with open(path, "wb") as fh:
            fh.write(b"\xff\xfe\x00\x01")
        self.assertEqual(rates.load_overrides(path), {})
        self.assertEqual(rates.load_overrides(self.dir), {})
        self.assertEqual(rates.load_overrides(""), {})

    def test_non_finite_values_filtered(self):
        # JSON 标准不支持 NaN/Infinity，但 Python json 默认接受；必须被过滤
        content = '{"T4": 1.5, "A100": NaN, "H100": Infinity, "L4": -Infinity}'
        self.assertEqual(rates.load_overrides(self._write(content)), {"T4": 1.5})

    def test_loaded_empty_override_keeps_defaults(self):
        loaded = rates.load_overrides(self._write("{}"))
        self.assertEqual(loaded, {})
        self.assertEqual(rates.rate_for("T4", loaded), rates.rate_for("T4"))


if __name__ == "__main__":
    unittest.main()
