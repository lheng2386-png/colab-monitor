"""发现与管理本机多个 Colab Pro 账号：探测 macOS keychain 中的 google-colab-cli 凭据，
并推断各账号的 colab CLI 会话状态文件路径与 shell 包装脚本路径。

- ``discover_accounts``：扫描 1..MAX 全部槽位，只返回 keychain 中存在凭据的账号
  （中间缺失的序号会被跳过，不再遇到第一个缺口就停止）。
- ``next_free_index``：找出 2..MAX 中最小的空槽位（用于新增账号）。
- ``add_account``：为新账号生成 Account 元数据（不写 keychain，由调用方随后跑
  colab_cli login 流程把凭据写入 keyring）。
- ``find_account``：按账号 id（如 "acct3"）查找已发现账号。

注意：绝不打印、记录或返回 keychain 中的任何 token / 凭据值。
"""

from __future__ import annotations

import os
from dataclasses import dataclass

try:  # keyring 可能缺失或不可用，整个发现过程需容错
    import keyring
except Exception:  # pragma: no cover - 环境缺少 keyring 时优雅降级
    keyring = None  # type: ignore[assignment]

KEYCHAIN_SERVICE = "google-colab-cli"
MAX_ACCOUNT_INDEX = 9


@dataclass
class Account:
    id: str  # "acct1", "acct2", ...
    keyring_user: str  # "oauth_token", "oauth_token_acct2", ...
    label: str  # "账号1", "账号2", ...
    config_path: str  # 该账号 colab CLI 会话状态文件（绝对路径，已 expanduser）
    wrapper: str | None  # 现有 shell 包装脚本路径（存在才给，否则 None）


def _keychain_probe(user: str) -> str:
    """探测 keychain 条目，返回 "present" / "missing" / "error"。

    - "missing"：明确读不到（None 或空字符串）。
    - "error"：读取抛异常（如 keychain 拒绝访问、超时、keyring 不可用）。
    任何情况下都不读取/记录/返回条目值的明文内容。
    """
    if keyring is None:
        return "error"
    try:
        value = keyring.get_password(KEYCHAIN_SERVICE, user)
    except Exception:
        return "error"
    return "present" if value else "missing"


def _build_account(index: int) -> Account:
    """根据序号 1..9 组装 Account 元数据（不读取 keychain）。"""
    home = os.path.expanduser("~")
    if index == 1:
        keyring_user = "oauth_token"
        config_name = "bondep_sessions.json"
        wrapper_name = "cb"
    else:
        keyring_user = f"oauth_token_acct{index}"
        config_name = f"bondep{index}_sessions.json"
        wrapper_name = f"cb{index}"

    config_path = os.path.abspath(os.path.join(home, ".config", "colab-cli", config_name))
    wrapper_candidate = os.path.abspath(
        os.path.join(home, "bondep", "dev3_iter", "colab_bundle", wrapper_name)
    )
    wrapper = wrapper_candidate if os.path.exists(wrapper_candidate) else None

    return Account(
        id=f"acct{index}",
        keyring_user=keyring_user,
        label=f"账号{index}",
        config_path=config_path,
        wrapper=wrapper,
    )


def discover_accounts() -> list[Account]:
    """探测所有已配置账号，返回按序号排列的 Account 列表。

    规则：
    - 第 1 个号对应 keyring user ``oauth_token``（acct1 / 账号1）。
    - 第 N 个号（N=2..9）对应 ``oauth_token_acct{N}``；逐个扫描全部序号，
      缺少凭据的空洞跳过而不停止，因此非连续序号（如 1,2,4,7）也能被完整发现。
    - keychain 读取失败（"error"）只跳过该账号，不影响其他账号。
    """
    accounts: list[Account] = []
    try:
        # acct1：独立探测，缺失/失败跳过，不影响后续账号
        if _keychain_probe("oauth_token") == "present":
            accounts.append(_build_account(1))

        for n in range(2, MAX_ACCOUNT_INDEX + 1):
            user = f"oauth_token_acct{n}"
            status = _keychain_probe(user)
            if status == "present":
                accounts.append(_build_account(n))
            # "missing"：该槽位未配置，跳过并继续扫描后续序号
            # "error"：该账号读取失败，不追加也不中断，继续探测后续账号
    except Exception:
        # 兜底：任何意外异常都不应让调用方崩溃，返回已发现的部分结果
        return accounts
    return accounts


def _index_of_account(account: Account) -> int | None:
    """从 Account.id（"acctN"）解析出序号 N；解析失败返回 None。"""
    aid = getattr(account, "id", "") or ""
    if aid.startswith("acct"):
        try:
            return int(aid[4:])
        except ValueError:
            return None
    return None


def next_free_index(existing: list[Account] | None = None) -> int | None:
    """返回 2..MAX_ACCOUNT_INDEX 中最小的可用空槽位序号；没有空位返回 None。

    - 仅使用 ``_keychain_probe`` 判断是否为空（"missing" 才算空）。
    - 探测返回 "error" 的槽位视为不可用/不安全，跳过。
    - 传入 ``existing`` 时，其中已占用的序号同样跳过（不再探测）。
    绝不读取/返回 keychain 中的凭据值。
    """
    occupied: set[int] = set()
    if existing:
        for acct in existing:
            idx = _index_of_account(acct)
            if idx is not None:
                occupied.add(idx)

    for n in range(2, MAX_ACCOUNT_INDEX + 1):
        if n in occupied:
            continue
        status = _keychain_probe(f"oauth_token_acct{n}")
        if status == "missing":
            return n
    return None


def add_account(index: int | None = None) -> Account | None:
    """为一个尚未配置的新账号生成 Account 元数据（不写 keychain）。

    - ``index`` 为 None 时自动取 ``next_free_index()``。
    - ``index`` 超出 2..MAX_ACCOUNT_INDEX、不是整数、对应槽位已有凭据（"present"）
      或探测失败（"error"，无法确认槽位安全可用）时返回 None。
    - 返回后由 GUI 根据该元数据运行 colab_cli login 流程，把凭据写入 keyring，
      再刷新账号列表。
    """
    if index is None:
        index = next_free_index()
        if index is None:
            return None
    else:
        if isinstance(index, bool) or not isinstance(index, int):
            return None
        if not (2 <= index <= MAX_ACCOUNT_INDEX):
            return None
        if _keychain_probe(f"oauth_token_acct{index}") != "missing":
            # "present"：该账号已存在；"error"：无法确认槽位安全可用
            return None
    return _build_account(index)


def find_account(accounts: list[Account], aid: str) -> Account | None:
    """在已发现账号列表中按 id（如 "acct3"）查找账号，找不到返回 None。"""
    for acct in accounts:
        if acct.id == aid:
            return acct
    return None


if __name__ == "__main__":
    for acct in discover_accounts():
        print(acct)
