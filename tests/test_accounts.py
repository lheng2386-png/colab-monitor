"""tests.test_accounts — account discovery / add-account 单元测试（全部 mock keychain，不访问真实 keyring）。"""

import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import accounts  # noqa: E402
from accounts import (  # noqa: E402
    Account,
    add_account,
    discover_accounts,
    find_account,
    next_free_index,
)


def _fake_keyring(present_users, fail_users=()):
    """构造假的 keyring.get_password：present_users 返回伪造凭据，其余返回 None。"""
    calls = []

    def get_password(service, user):
        calls.append((service, user))
        if user in fail_users:
            raise RuntimeError("keychain locked")
        if user in present_users:
            return '{"token": "ya29.FAKE_SECRET_TOKEN_DO_NOT_LEAK"}'
        return None

    return get_password, calls


def _make_account(index: int) -> Account:
    return Account(
        id=f"acct{index}",
        keyring_user="oauth_token" if index == 1 else f"oauth_token_acct{index}",
        label=f"账号{index}",
        config_path=f"/tmp/bondep{index}_sessions.json",
        wrapper=None,
    )


class DiscoverAccountsTest(unittest.TestCase):
    def test_three_accounts(self):
        fake, calls = _fake_keyring(
            {"oauth_token", "oauth_token_acct2", "oauth_token_acct3"}
        )
        with patch("keyring.get_password", side_effect=fake):
            result = discover_accounts()
        self.assertEqual(len(result), 3)
        self.assertEqual([a.id for a in result], ["acct1", "acct2", "acct3"])
        self.assertEqual([a.label for a in result], ["账号1", "账号2", "账号3"])
        self.assertEqual(
            [a.keyring_user for a in result],
            ["oauth_token", "oauth_token_acct2", "oauth_token_acct3"],
        )
        home = os.path.expanduser("~")
        for acct in result:
            self.assertIsInstance(acct, Account)
            self.assertTrue(os.path.isabs(acct.config_path))
            self.assertTrue(acct.config_path.startswith(home))
            self.assertTrue(acct.config_path.endswith(".json"))
            self.assertTrue(acct.wrapper is None or isinstance(acct.wrapper, str))
        # 三个账号的 config_path 互不相同
        self.assertEqual(len({a.config_path for a in result}), 3)
        # 服务名正确
        for service, _user in calls:
            self.assertEqual(service, accounts.KEYCHAIN_SERVICE)

    def test_gap_tolerant_scan(self):
        # 1,2,4,7 存在：中间缺失的 3/5/6 被跳过，不再停止扫描
        fake, calls = _fake_keyring(
            {"oauth_token", "oauth_token_acct2", "oauth_token_acct4", "oauth_token_acct7"}
        )
        with patch("keyring.get_password", side_effect=fake):
            result = discover_accounts()
        self.assertEqual([a.id for a in result], ["acct1", "acct2", "acct4", "acct7"])
        self.assertEqual(
            [a.keyring_user for a in result],
            ["oauth_token", "oauth_token_acct2", "oauth_token_acct4", "oauth_token_acct7"],
        )
        self.assertEqual(
            [a.config_path.rsplit(os.sep, 1)[-1] for a in result],
            [
                "bondep_sessions.json",
                "bondep2_sessions.json",
                "bondep4_sessions.json",
                "bondep7_sessions.json",
            ],
        )
        # 缺失的空洞之后仍会继续探测
        probed_users = [u for _s, u in calls]
        self.assertIn("oauth_token_acct5", probed_users)
        self.assertIn("oauth_token_acct6", probed_users)
        self.assertIn("oauth_token_acct9", probed_users)
        # 每个 2..MAX 序号都恰好探测一次
        probed_acct = [u for u in probed_users if u.startswith("oauth_token_acct")]
        self.assertEqual(
            probed_acct,
            [f"oauth_token_acct{n}" for n in range(2, accounts.MAX_ACCOUNT_INDEX + 1)],
        )

    def test_gap_with_error_continues_scanning(self):
        # acct2 读取异常、acct3 缺失，后续 acct4 仍应被发现
        fake, calls = _fake_keyring(
            {"oauth_token", "oauth_token_acct2", "oauth_token_acct3", "oauth_token_acct4"},
            fail_users={"oauth_token_acct2"},
        )
        with patch("keyring.get_password", side_effect=fake):
            result = discover_accounts()
        self.assertEqual([a.id for a in result], ["acct1", "acct3", "acct4"])
        probed_users = [u for _s, u in calls]
        self.assertIn("oauth_token_acct4", probed_users)

    def test_missing_acct1_does_not_stop_later_accounts(self):
        fake, _ = _fake_keyring({"oauth_token_acct5"})
        with patch("keyring.get_password", side_effect=fake):
            result = discover_accounts()
        self.assertEqual([a.id for a in result], ["acct5"])

    def test_all_slots_present(self):
        users = {"oauth_token"} | {
            f"oauth_token_acct{n}" for n in range(2, accounts.MAX_ACCOUNT_INDEX + 1)
        }
        fake, _ = _fake_keyring(users)
        with patch("keyring.get_password", side_effect=fake):
            result = discover_accounts()
        self.assertEqual(
            [a.id for a in result],
            [f"acct{n}" for n in range(1, accounts.MAX_ACCOUNT_INDEX + 1)],
        )

    def test_only_acct1(self):
        fake, _ = _fake_keyring({"oauth_token"})
        with patch("keyring.get_password", side_effect=fake):
            result = discover_accounts()
        self.assertEqual([a.id for a in result], ["acct1"])

    def test_none_present(self):
        fake, _ = _fake_keyring(set())
        with patch("keyring.get_password", side_effect=fake):
            result = discover_accounts()
        self.assertEqual(result, [])

    def test_keyring_exception_does_not_crash(self):
        def boom(service, user):
            raise RuntimeError("keychain denied")

        with patch("keyring.get_password", side_effect=boom):
            result = discover_accounts()
        self.assertEqual(result, [])

    def test_keyring_exception_on_one_account_skips_it(self):
        fake, _ = _fake_keyring(
            {"oauth_token", "oauth_token_acct2", "oauth_token_acct3"},
            fail_users={"oauth_token_acct2"},
        )
        with patch("keyring.get_password", side_effect=fake):
            result = discover_accounts()
        # 实现容错：失败的账号被跳过，其余账号仍返回
        self.assertEqual([a.id for a in result], ["acct1", "acct3"])

    def test_token_never_in_account_fields(self):
        fake, _ = _fake_keyring({"oauth_token", "oauth_token_acct2"})
        with patch("keyring.get_password", side_effect=fake):
            result = discover_accounts()
        for acct in result:
            for value in (acct.id, acct.keyring_user, acct.label,
                          acct.config_path, acct.wrapper or ""):
                self.assertNotIn("ya29.", value)
                self.assertNotIn("FAKE_SECRET", value)


class NextFreeIndexTest(unittest.TestCase):
    def test_smallest_free_slot(self):
        fake, _ = _fake_keyring(
            {"oauth_token", "oauth_token_acct2", "oauth_token_acct3", "oauth_token_acct5"}
        )
        with patch("keyring.get_password", side_effect=fake):
            self.assertEqual(next_free_index(), 4)

    def test_first_slot_free_when_none_present(self):
        fake, _ = _fake_keyring(set())
        with patch("keyring.get_password", side_effect=fake):
            self.assertEqual(next_free_index(), 2)

    def test_skips_error_slot(self):
        # acct2 正常存在、acct3 探测报错 → 视为不安全不可用，选 acct4
        fake, _ = _fake_keyring(
            {"oauth_token_acct2"},
            fail_users={"oauth_token_acct3"},
        )
        with patch("keyring.get_password", side_effect=fake):
            self.assertEqual(next_free_index(), 4)

    def test_skips_occupied_from_existing_list_without_probing(self):
        fake, calls = _fake_keyring(set())
        existing = [_make_account(1), _make_account(2), _make_account(3)]
        with patch("keyring.get_password", side_effect=fake):
            idx = next_free_index(existing)
        self.assertEqual(idx, 4)
        # 已在列表中且无空洞之前，不应探测
        probed = [u for _s, u in calls]
        self.assertNotIn("oauth_token_acct2", probed)
        self.assertNotIn("oauth_token_acct3", probed)
        # acct4 为空 → 探测后返回，不再往后探测
        self.assertEqual(probed, ["oauth_token_acct4"])

    def test_existing_list_blocks_slot_even_if_keychain_empty(self):
        fake, calls = _fake_keyring(set())
        existing = [_make_account(2), _make_account(3)]
        with patch("keyring.get_password", side_effect=fake):
            idx = next_free_index(existing)
        self.assertEqual(idx, 4)
        probed = [u for _s, u in calls]
        self.assertNotIn("oauth_token_acct2", probed)
        self.assertNotIn("oauth_token_acct3", probed)

    def test_error_on_slot_in_existing_list_still_skipped(self):
        fake, _ = _fake_keyring(set(), fail_users={"oauth_token_acct4"})
        existing = [_make_account(2), _make_account(3)]
        with patch("keyring.get_password", side_effect=fake):
            # 2,3 在列表中跳过；4 报错跳过；5 为空
            self.assertEqual(next_free_index(existing), 5)

    def test_full_slots_returns_none(self):
        users = {f"oauth_token_acct{n}" for n in range(2, accounts.MAX_ACCOUNT_INDEX + 1)}
        fake, _ = _fake_keyring(users)
        with patch("keyring.get_password", side_effect=fake):
            self.assertIsNone(next_free_index())

    def test_booked_in_existing_list_returns_none(self):
        fake, _ = _fake_keyring(set())
        existing = [_make_account(n) for n in range(2, accounts.MAX_ACCOUNT_INDEX + 1)]
        with patch("keyring.get_password", side_effect=fake):
            self.assertIsNone(next_free_index(existing))

    def test_keyring_unavailable_returns_none(self):
        with patch.object(accounts, "keyring", None):
            self.assertIsNone(next_free_index())

    def test_next_free_index_never_reads_acct1(self):
        fake, calls = _fake_keyring(set())
        with patch("keyring.get_password", side_effect=fake):
            next_free_index()
        probed = [u for _s, u in calls]
        self.assertNotIn("oauth_token", probed)
        self.assertEqual(probed, ["oauth_token_acct2"])


class AddAccountTest(unittest.TestCase):
    def test_auto_picks_next_free_slot(self):
        fake, calls = _fake_keyring({"oauth_token_acct2", "oauth_token_acct3"})
        with patch("keyring.get_password", side_effect=fake), \
                patch("os.path.exists", return_value=False):
            acct = add_account()
        self.assertIsNotNone(acct)
        assert acct is not None
        self.assertEqual(acct.id, "acct4")
        self.assertEqual(acct.keyring_user, "oauth_token_acct4")
        self.assertEqual(acct.label, "账号4")
        home = os.path.expanduser("~")
        self.assertTrue(os.path.isabs(acct.config_path))
        self.assertTrue(acct.config_path.startswith(home))
        self.assertEqual(os.path.basename(acct.config_path), "bondep4_sessions.json")
        self.assertIsNone(acct.wrapper)
        # 只探测，不写入（测试中 get_password 之外没有任何 set_password 调用）
        self.assertTrue(all(s == accounts.KEYCHAIN_SERVICE for s, _u in calls))

    def test_auto_returns_none_when_full(self):
        users = {f"oauth_token_acct{n}" for n in range(2, accounts.MAX_ACCOUNT_INDEX + 1)}
        fake, _ = _fake_keyring(users)
        with patch("keyring.get_password", side_effect=fake):
            self.assertIsNone(add_account())

    def test_given_valid_free_index(self):
        fake, calls = _fake_keyring({"oauth_token_acct2"})
        with patch("keyring.get_password", side_effect=fake), \
                patch("os.path.exists", return_value=False):
            acct = add_account(5)
        self.assertIsNotNone(acct)
        assert acct is not None
        self.assertEqual(acct.id, "acct5")
        self.assertEqual(acct.keyring_user, "oauth_token_acct5")
        self.assertEqual(acct.label, "账号5")
        self.assertEqual(os.path.basename(acct.config_path), "bondep5_sessions.json")
        self.assertIsNone(acct.wrapper)
        # 指定序号时即便前面的槽位空着，也用指定序号
        self.assertIn(("google-colab-cli", "oauth_token_acct5"), calls)

    def test_given_lowest_boundary_index(self):
        fake, _ = _fake_keyring(set())
        with patch("keyring.get_password", side_effect=fake), \
                patch("os.path.exists", return_value=False):
            acct = add_account(2)
        self.assertIsNotNone(acct)
        assert acct is not None
        self.assertEqual(acct.id, "acct2")

    def test_given_highest_boundary_index(self):
        fake, _ = _fake_keyring(set())
        with patch("keyring.get_password", side_effect=fake), \
                patch("os.path.exists", return_value=False):
            acct = add_account(accounts.MAX_ACCOUNT_INDEX)
        self.assertIsNotNone(acct)
        assert acct is not None
        self.assertEqual(acct.id, f"acct{accounts.MAX_ACCOUNT_INDEX}")

    def test_index_out_of_range_returns_none(self):
        fake, _ = _fake_keyring(set())
        for bad in (1, 0, -1, accounts.MAX_ACCOUNT_INDEX + 1, 100):
            with self.subTest(index=bad):
                with patch("keyring.get_password", side_effect=fake):
                    self.assertIsNone(add_account(bad))

    def test_non_integer_index_returns_none(self):
        fake, _ = _fake_keyring(set())
        with patch("keyring.get_password", side_effect=fake):
            self.assertIsNone(add_account("4"))  # type: ignore[arg-type]
            self.assertIsNone(add_account(True))  # type: ignore[arg-type]

    def test_index_already_present_returns_none(self):
        fake, _ = _fake_keyring({"oauth_token_acct4"})
        with patch("keyring.get_password", side_effect=fake):
            self.assertIsNone(add_account(4))

    def test_index_probe_error_returns_none(self):
        fake, _ = _fake_keyring(set(), fail_users={"oauth_token_acct6"})
        with patch("keyring.get_password", side_effect=fake):
            self.assertIsNone(add_account(6))

    def test_wrapper_exists_is_reported(self):
        fake, _ = _fake_keyring(set())
        with patch("keyring.get_password", side_effect=fake), \
                patch("os.path.exists", return_value=True):
            acct = add_account(3)
        self.assertIsNotNone(acct)
        assert acct is not None
        self.assertIsNotNone(acct.wrapper)
        self.assertTrue(acct.wrapper.endswith(os.path.join("colab_bundle", "cb3")))

    def test_add_account_does_not_write_keychain(self):
        fake, _ = _fake_keyring({"oauth_token_acct2"})
        with patch("keyring.get_password", side_effect=fake), \
                patch("keyring.set_password") as set_pw, \
                patch("keyring.delete_password") as del_pw, \
                patch("os.path.exists", return_value=False):
            acct = add_account()
        self.assertIsNotNone(acct)
        set_pw.assert_not_called()
        del_pw.assert_not_called()

    def test_auto_picks_slot_after_gaps(self):
        # acct2..4 已存在，acct5 探测失败，acct6 空 → 应选 6
        fake, _ = _fake_keyring(
            {"oauth_token_acct2", "oauth_token_acct3", "oauth_token_acct4"},
            fail_users={"oauth_token_acct5"},
        )
        with patch("keyring.get_password", side_effect=fake), \
                patch("os.path.exists", return_value=False):
            acct = add_account()
        self.assertIsNotNone(acct)
        assert acct is not None
        self.assertEqual(acct.id, "acct6")


class FindAccountTest(unittest.TestCase):
    def test_finds_existing(self):
        accts = [_make_account(1), _make_account(4), _make_account(7)]
        self.assertEqual(find_account(accts, "acct4"), accts[1])
        self.assertEqual(find_account(accts, "acct1"), accts[0])
        self.assertEqual(find_account(accts, "acct7"), accts[2])

    def test_missing_returns_none(self):
        accts = [_make_account(1), _make_account(4)]
        self.assertIsNone(find_account(accts, "acct2"))
        self.assertIsNone(find_account(accts, "nope"))
        self.assertIsNone(find_account([], "acct1"))

    def test_empty_id_returns_none(self):
        self.assertIsNone(find_account([_make_account(1)], ""))


if __name__ == "__main__":
    unittest.main()
