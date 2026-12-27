"""tests.test_config — ConfigStore / AccountConfig 单元测试。

不触碰真实 keychain/网络；所有文件写入均在临时目录内完成。
"""

import json
import os
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import config  # noqa: E402
from config import AccountConfig, ConfigStore, GPU_CHOICES, TPU_CHOICES  # noqa: E402


class AccountConfigTest(unittest.TestCase):
    def test_defaults(self):
        cfg = AccountConfig(id="acct1")
        self.assertEqual(cfg.id, "acct1")
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.accelerator, "T4")
        self.assertFalse(cfg.is_tpu)
        self.assertEqual(cfg.session_name, "grab")
        self.assertEqual(cfg.retry_interval, 15.0)
        self.assertEqual(cfg.min_balance, 0.0)
        self.assertTrue(cfg.check_eligibility)
        self.assertFalse(cfg.high_mem)
        self.assertEqual(cfg.timeout, 120.0)

    def test_gpu_tpu_choices(self):
        self.assertIn("T4", GPU_CHOICES)
        self.assertIn("L4", GPU_CHOICES)
        self.assertTrue(TPU_CHOICES)
        self.assertTrue(set(GPU_CHOICES).isdisjoint(TPU_CHOICES))

    def test_tpu_accelerator_sets_is_tpu(self):
        for tpu in TPU_CHOICES:
            cfg = AccountConfig(id="acct1", accelerator=tpu)
            self.assertTrue(cfg.is_tpu, f"accelerator={tpu} should set is_tpu=True")
            # validate() 也必须通过（is_tpu 与 accelerator 一致）
            cfg.validate()

    def test_gpu_accelerator_forces_is_tpu_false(self):
        cfg = AccountConfig(id="acct1", accelerator="T4", is_tpu=True)
        self.assertFalse(cfg.is_tpu)
        cfg.validate()

    def test_invalid_accelerator_falls_back_to_t4_from_dict(self):
        cfg = AccountConfig.from_dict(
            {"id": "acct1", "accelerator": "H2000", "is_tpu": True}
        )
        self.assertEqual(cfg.accelerator, "T4")
        self.assertFalse(cfg.is_tpu)
        cfg.validate()

    def test_tpu_from_dict_sets_is_tpu(self):
        tpu = TPU_CHOICES[0]
        cfg = AccountConfig.from_dict(
            {"id": "acct1", "accelerator": tpu.lower(), "is_tpu": False}
        )
        self.assertEqual(cfg.accelerator, tpu)
        self.assertTrue(cfg.is_tpu)

    def test_from_dict_tolerates_bad_types(self):
        cfg = AccountConfig.from_dict(
            {
                "id": "acct1",
                "enabled": "yes",
                "retry_interval": "abc",
                "min_balance": -5,
                "timeout": 0,
                "session_name": "  ",
            }
        )
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.retry_interval, 15.0)
        self.assertEqual(cfg.min_balance, 0.0)
        # 越界值被修正到合法下限（>=5.0）；不可解析的值回退默认 120.0
        self.assertEqual(cfg.timeout, 5.0)
        self.assertEqual(cfg.session_name, "grab")

    def test_from_dict_unparseable_numbers_use_defaults(self):
        cfg = AccountConfig.from_dict(
            {"id": "acct1", "timeout": "nope", "retry_interval": None, "min_balance": "x"}
        )
        self.assertEqual(cfg.timeout, 120.0)
        self.assertEqual(cfg.retry_interval, 15.0)
        self.assertEqual(cfg.min_balance, 0.0)

    def test_validate_rejects_over_range_and_non_finite_numbers(self):
        for kwargs in (
            {"timeout": 900.001},
            {"timeout": 10000.0},
            {"timeout": float("inf")},
            {"timeout": float("nan")},
            {"timeout": 10 ** 400},
            {"retry_interval": float("inf")},
            {"retry_interval": 10 ** 400},
            {"min_balance": float("nan")},
            {"min_balance": 10 ** 400},
        ):
            with self.assertRaises(ValueError, msg=repr(kwargs)):
                AccountConfig(id="acct1", **kwargs).validate()
        # 边界值合法
        AccountConfig(id="acct1", timeout=5.0).validate()
        AccountConfig(id="acct1", timeout=900.0).validate()

    def test_huge_numbers_do_not_drop_or_crash(self):
        huge = 10 ** 400
        self.assertEqual(config._to_float(huge, 7.0), 7.0)
        self.assertEqual(config._to_float("1e10000", 7.0), 7.0)
        self.assertEqual(config._to_float(float("inf"), 7.0), 7.0)
        self.assertEqual(config._to_float(float("nan"), 7.0), 7.0)
        self.assertEqual(config._to_float("2.5", 7.0), 2.5)

        cfg = AccountConfig.from_dict(
            {
                "id": "acct1",
                "retry_interval": huge,
                "min_balance": huge,
                "timeout": huge,
            }
        )
        self.assertEqual(cfg.retry_interval, 15.0)
        self.assertEqual(cfg.min_balance, 0.0)
        self.assertEqual(cfg.timeout, 120.0)
        cfg.validate()

    def test_from_dict_clamps_timeout_to_bounds(self):
        self.assertEqual(
            AccountConfig.from_dict({"id": "a", "timeout": 10000}).timeout, 900.0
        )
        self.assertEqual(
            AccountConfig.from_dict({"id": "a", "timeout": 900}).timeout, 900.0
        )
        self.assertEqual(AccountConfig.from_dict({"id": "a", "timeout": 2}).timeout, 5.0)
        self.assertEqual(
            AccountConfig.from_dict({"id": "a", "timeout": "1e10000"}).timeout, 120.0
        )
        # 越界值被夹到范围内后 validate 仍通过
        AccountConfig.from_dict({"id": "a", "timeout": 10000}).validate()

    def test_from_dict_sanitizes_session_name(self):
        self.assertEqual(
            AccountConfig.from_dict({"id": "a", "session_name": "  ok  "}).session_name,
            "ok",
        )
        self.assertEqual(
            AccountConfig.from_dict({"id": "a", "session_name": "x" * 64}).session_name,
            "x" * 64,
        )
        for bad in (123, None, ["x"], "a\nb", "a\tb", " \n ", "x" * 65, "\x00abc", ""):
            self.assertEqual(
                AccountConfig.from_dict({"id": "a", "session_name": bad}).session_name,
                "grab",
                repr(bad),
            )

    def test_validate_rejects_bad_session_name(self):
        for bad in (123, None, "", "   ", "\n", "a\nb", "a\tb", "x" * 65, "bad\x00"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                AccountConfig(id="acct1", session_name=bad).validate()
        AccountConfig(id="acct1", session_name="ok-_1").validate()
        AccountConfig(id="acct1", session_name="x" * 64).validate()

    def test_validate_rejects_bad_values(self):
        with self.assertRaises(ValueError):
            AccountConfig(id="").validate()
        with self.assertRaises(ValueError):
            AccountConfig(id="acct1", accelerator="NOPE").validate()
        with self.assertRaises(ValueError):
            AccountConfig(id="acct1", retry_interval=0.5).validate()
        with self.assertRaises(ValueError):
            AccountConfig(id="acct1", timeout=1.0).validate()
        with self.assertRaises(ValueError):
            AccountConfig(id="acct1", min_balance=-1.0).validate()

    def test_validate_accepts_normal(self):
        cfg = AccountConfig(
            id="acct1",
            enabled=True,
            accelerator=GPU_CHOICES[0],
            session_name="grab",
            retry_interval=2.0,
            min_balance=1.5,
            check_eligibility=False,
            high_mem=True,
            timeout=30.0,
        )
        cfg.validate()


class ConfigStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmpdir.name, "sub", "config.json")

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_missing_file_loads_empty(self):
        store = ConfigStore(self.path)
        self.assertEqual(store.load(), {})

    def test_empty_file_loads_empty(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("")
        self.assertEqual(ConfigStore(self.path).load(), {})

    def test_corrupted_json_loads_empty(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{not valid json,,,")
        self.assertEqual(ConfigStore(self.path).load(), {})

    def test_wrong_shape_loads_empty(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        for content in ("[]", '"hello"', "123", '{"accounts": []}'):
            with open(self.path, "w", encoding="utf-8") as f:
                f.write(content)
            self.assertEqual(ConfigStore(self.path).load(), {}, content)

    def test_get_missing_returns_default(self):
        store = ConfigStore(self.path)
        cfg = store.get("acct9")
        self.assertEqual(cfg, AccountConfig(id="acct9"))

    def test_update_then_get_roundtrip(self):
        store = ConfigStore(self.path)
        cfg = AccountConfig(
            id="acct1",
            enabled=True,
            accelerator=GPU_CHOICES[1],
            session_name="mysess",
            retry_interval=7.5,
            min_balance=2.25,
            check_eligibility=False,
            high_mem=True,
            timeout=45.0,
        )
        store.update(cfg)
        got = store.get("acct1")
        self.assertEqual(got, cfg)
        self.assertEqual(got.id, "acct1")
        self.assertTrue(got.enabled)
        self.assertEqual(got.accelerator, GPU_CHOICES[1])
        self.assertEqual(got.session_name, "mysess")
        self.assertEqual(got.retry_interval, 7.5)
        self.assertEqual(got.min_balance, 2.25)
        self.assertFalse(got.check_eligibility)
        self.assertTrue(got.high_mem)
        self.assertEqual(got.timeout, 45.0)

    def test_update_tpu_roundtrip(self):
        store = ConfigStore(self.path)
        tpu = TPU_CHOICES[0]
        cfg = AccountConfig(id="acct2", enabled=True, accelerator=tpu)
        store.update(cfg)
        got = store.get("acct2")
        self.assertEqual(got.accelerator, tpu)
        self.assertTrue(got.is_tpu)

    def test_update_multiple_accounts_isolated(self):
        store = ConfigStore(self.path)
        store.update(AccountConfig(id="acct1", enabled=True, accelerator="T4"))
        store.update(AccountConfig(id="acct2", enabled=False, accelerator="L4"))
        cfgs = store.load()
        self.assertEqual(set(cfgs), {"acct1", "acct2"})
        self.assertEqual(cfgs["acct1"].accelerator, "T4")
        self.assertEqual(cfgs["acct2"].accelerator, "L4")
        self.assertTrue(cfgs["acct1"].enabled)
        self.assertFalse(cfgs["acct2"].enabled)

    def test_save_creates_file_with_0600_and_valid_json(self):
        store = ConfigStore(self.path)
        store.save({"acct1": AccountConfig(id="acct1", enabled=True)})
        self.assertTrue(os.path.isfile(self.path))
        mode = stat.S_IMODE(os.stat(self.path).st_mode)
        self.assertEqual(mode, 0o600, f"expected 0600, got {oct(mode)}")
        with open(self.path, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertIsInstance(data, dict)
        self.assertIn("accounts", data)
        self.assertIn("acct1", data["accounts"])

    def test_atomic_write_leaves_no_temp_files(self):
        store = ConfigStore(self.path)
        store.save({"acct1": AccountConfig(id="acct1")})
        store.save({"acct1": AccountConfig(id="acct1", enabled=True)})
        directory = os.path.dirname(self.path)
        leftovers = [n for n in os.listdir(directory) if n != "config.json"]
        self.assertEqual(leftovers, [])

    def test_atomic_write_overwrites_existing(self):
        store = ConfigStore(self.path)
        store.save({"acct1": AccountConfig(id="acct1", enabled=False)})
        store.save({"acct1": AccountConfig(id="acct1", enabled=True)})
        with open(self.path, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertTrue(data["accounts"]["acct1"]["enabled"])
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_save_rejects_non_config(self):
        store = ConfigStore(self.path)
        with self.assertRaises(TypeError):
            store.save({"acct1": {"id": "acct1"}})

    def test_update_rejects_invalid_config(self):
        store = ConfigStore(self.path)
        with self.assertRaises(ValueError):
            store.update(AccountConfig(id="acct1", accelerator="NOPE"))
        self.assertFalse(os.path.exists(self.path))

    def test_update_rejects_timeout_over_max(self):
        store = ConfigStore(self.path)
        with self.assertRaises(ValueError):
            store.update(AccountConfig(id="acct1", timeout=901.0))
        self.assertFalse(os.path.exists(self.path))

    def test_load_huge_numbers_does_not_drop_account(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        payload = (
            '{"version": 1, "accounts": {'
            '"acct1": {"timeout": 1' + "0" * 400 + ', '
            '"retry_interval": 1e400, '
            '"min_balance": 1' + "0" * 400 + "},"
            '"acct2": {"timeout": 5000}'
            "}}"
        )
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(payload)
        cfgs = ConfigStore(self.path).load()
        self.assertEqual(set(cfgs), {"acct1", "acct2"})
        self.assertEqual(cfgs["acct1"].timeout, 120.0)
        self.assertEqual(cfgs["acct1"].retry_interval, 15.0)
        self.assertEqual(cfgs["acct1"].min_balance, 0.0)
        self.assertEqual(cfgs["acct2"].timeout, 900.0)
        cfgs["acct1"].validate()
        cfgs["acct2"].validate()

    def test_reset(self):
        store = ConfigStore(self.path)
        if not hasattr(store, "reset"):
            self.skipTest("reset not implemented")
        store.update(AccountConfig(id="acct1", enabled=True))
        self.assertIn("acct1", store.load())
        cfg = store.reset("acct1")
        self.assertEqual(cfg, AccountConfig(id="acct1"))
        self.assertNotIn("acct1", store.load())

    def test_reset_missing_is_noop(self):
        store = ConfigStore(self.path)
        if not hasattr(store, "reset"):
            self.skipTest("reset not implemented")
        cfg = store.reset("nope")
        self.assertEqual(cfg, AccountConfig(id="nope"))


if __name__ == "__main__":
    unittest.main()
