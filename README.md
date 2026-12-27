# Colab 多账号监控工具（colab-monitor）

一个跑在你自己 Mac 上的小窗口工具，用来同时盯着本机多个 Google Colab Pro 账号，并且在需要时替你在后台反复尝试「抢」一块 GPU / TPU。

看不懂技术细节也没关系：下面尽量用大白话说明它是什么、怎么开、怎么用、要注意什么。

---

## 1. 它能做什么

- **一眼看全所有账号的状态**
  - 每个账号的 Google 邮箱、登录是否正常；
  - 登录 token 还剩多久过期（快过期了就说明需要重新登录一次）；
  - 计算单元（CU，Colab 的「电费」）余额、每小时消耗速率、按当前速率大约还能用多久；
  - 当前有没有正在运行的会话；
  - 这个账号当前**有资格**使用哪些 GPU / TPU 型号（注意：有资格 ≠ 一定能抢到，还要看当时有没有空闲机器）。
- **每个账号独立的「自动抢 GPU」**
  - 可以只给某一个账号开启，也可以多个账号各自抢不同的型号；
  - 开启后，程序在后台按你设定的间隔不断尝试 `colab new` 创建带目标加速器的会话；
  - 一旦成功就**自动停止**，不会继续重复创建；
  - 任何时候都能一键停止。
- **只读诊断脚本 `probe.py`**
  - 不想开窗口、或者想贴一段文字给别人看时，用命令行就能打印同样的状态表。
- **注意**：本工具只「监控 + 抢卡」，不会帮你跑代码。抢到的 Colab 会话就是一个普通的 Colab 运行环境，你照常用 `colab exec` / Colab 网页 / `cb` 脚本去用它。

---

## 2. 如何启动

### 方式零：先拿到代码

```bash
git clone https://github.com/lheng2386-png/colab-monitor.git
cd colab-monitor
```

> 本项目是针对作者本机环境写的（macOS + `colab_cli`，Python 3.12 + Tk 9.0）。如果你机器上的解释器/账号路径不一样，需要按自己的环境改一下（见下面「解释器路径」和第 9 节）。

### 方式一：双击（推荐）

在访达里打开 `colab-monitor` 文件夹，双击 **`colab-monitor.command`**。

- 仓库里**不包含**编译好的 `Colab 监控.app`（二进制、跟本机路径绑定），需要的话可以自己生成：先用 `assets/AppIcon.icns` + 系统「脚本编辑器」新建一个 AppleScript applet，内容包括
  ```applescript
  set appPath to POSIX path of (path to me)
  set baseDir to do shell script "dirname " & quoted form of appPath
  do shell script quoted form of (baseDir & "/colab-monitor.command")
  ```
  存成 `Colab 监控.app` 放到项目根目录，再把 `assets/AppIcon.icns` 拖到「访达 → 显示简介」的图标上即可。
- 用 `.command` 启动时，macOS 会新开一个「终端」窗口；**那个终端窗口不要关**——关掉它程序也就退出了。

> 如果系统提示「无法打开，因为来自身份不明的开发者」：在 `colab-monitor.command` 上点右键 → 打开 → 再点「打开」即可（只需要做一次）。

### 桌面图标

图标文件在 `assets/` 里：

| 文件 | 用途 |
| --- | --- |
| `AppIcon.icns` | macOS 图标（可以给 .app 用，或用来替换 `colab-monitor.command` 的图标） |
| `icon_1024.png` 等 512/256/128/64 | 位图版本，可用来做快捷方式、文档配图 |
| `icon.svg` | 矢量源文件 |
| `make_icon.py` | 生成脚本（改配色/形状后重跑 `/usr/bin/python3 assets/make_icon.py` 即可重新生成全部文件） |

图标含义：蓝色圆角卡片 = 桌面小窗口；四行状态点 = 4 个 Colab 账号（3 个绿色正常、1 个琥珀色受限）；右下角绿色闪电圆章 = 自动抢 GPU。

### 方式二：终端里运行

```bash
./colab-monitor.command
```

### 为什么必须用装好 `colab_cli` 的那个 Python 3.12，不能用系统自带的 `python3`

- 系统自带的 `/usr/bin/python3` 是 3.9，绑定的界面库 Tk 是 **8.5** 版，在 macOS 上画这种新式窗口会直接崩溃，而且装不了 `keyring` 等依赖。
- 需要用一个装有 `colab_cli`（或至少装好 `keyring` / `requests`）且自带 **Tk 9.0** 的 Python 3.12。作者本机是 `colab_cli` 自带的解释器（路径形如 `<你的 python3.12 路径>`，例如 `~/colabcli/bin/python3.12`；本文档示例统一写作 `python3.12`）。如果你的路径不同，请修改 `colab-monitor.command` 和 `grabber.py` 里的 `DEFAULT_PYTHON_EXEC`（也可通过环境变量和 GUI 设置覆盖）。
- 同理，想用 Python 直接跑某个模块时，也是：
  ```bash
  python3.12 -m <模块名>
  ```

---

## 3. 账号是从哪来的

本工具**不会**让你重新登录，也不会保存密码。它直接复用你机器上已有的 colab 命令行登录状态：

| 账号 | macOS 钥匙串（keychain）条目 | colab 命令行会话文件 | 已有包装脚本（如果存在） |
| --- | --- | --- | --- |
| 账号1（acct1） | 服务 `google-colab-cli`，账户 `oauth_token` | `~/.config/colab-cli/bondep_sessions.json` | `cb` |
| 账号2（acct2） | 服务 `google-colab-cli`，账户 `oauth_token_acct2` | `~/.config/colab-cli/bondep2_sessions.json` | `cb2` |
| 账号3（acct3） | 服务 `google-colab-cli`，账户 `oauth_token_acct3` | `~/.config/colab-cli/bondep3_sessions.json` | `cb3` |
| 账号4（acct4） | 服务 `google-colab-cli`，账户 `oauth_token_acct4` | `~/.config/colab-cli/bondep4_sessions.json` | `cb4` |

- 程序启动时会自动探测钥匙串里有哪些 `oauth_token` / `oauth_token_acctN` 条目，有几个就显示几个（从 2 开始遇到第一个不存在的编号就停止）。
- 每个账号用**各自的**会话文件和包装脚本，互不干扰——这和现有的 `cb` / `cb2` / `cb3` / `cb4` 包装脚本以及第五个账号的 `colab5` 用的是同一套隔离方式，所以你在命令行里用 `cb2 sessions` 看到的会话，本工具里账号2 也能看到、也能停。
- **注意**：上面表格中的 `bondep_sessions.json` / `~/bondep/dev3_iter/colab_bundle/cbN` 是作者本机环境的命名（见 `accounts.py` 的 `_build_account`）。如果你机器上的会话文件名或包装脚本路径不同，请改 `accounts.py` 中这两个名字即可。
- 想给某个账号重新登录，还是用原来的办法（比如 `cb2 logout` 后再跑一次 `cb2 sessions` 走浏览器授权）。本工具不会改动钥匙串里已有的登录信息。

---

## 4. 配置存在哪里

所有「自动抢 GPU」的设置保存在：

```
~/.config/colab-monitor/config.json
```

- 文件只有你自己能读（权限 600），里面**不包含任何 token 或密码**。
- **每个账号一份独立配置**（在窗口里每个账号有自己的设置区，改完即时生效并写入这个文件）：

| 设置项 | 含义 | 说明 |
| --- | --- | --- |
| 启用开关（启用自动抢卡） | 这个账号要不要参与自动抢卡 | 默认关闭 |
| 目标加速器 | 想抢的型号：`T4` / `L4` / `G4` / `A100` / `H100`（GPU）或 `V5E1` / `V6E1`（TPU） | 默认 `T4`；程序会自动识别是 GPU 还是 TPU |
| 会话名 | 抢到后这个会话叫什么名字 | 默认 `grab`；只允许字母、数字、`-`、`_`，最长 32 个字符 |
| 重试间隔（秒） | 两次尝试之间等多久 | 默认 15 秒，最小 1 秒 |
| 余额门槛（CU） | 余额低于这个数就不尝试抢卡 | 默认 0（不限制）；单位是计算单元 |
| 抢前检查 GPU/TPU 资格 | 抢之前先看这个账号有没有该型号的使用资格 | 默认开启 |
| 申请高内存（`--high-mem`） | 给 `colab new` 加上 `--high-mem` | 默认关闭；只对 T4 / A100 等部分型号有意义，L4 和 TPU 只有一种规格，会自动忽略 |
| 单次超时（秒） | 一次抢卡尝试最多等多久 | 默认 120 秒，最小 5 秒，最大 900 秒 |

> 小提示：会话名建议每个账号用不同的名字（比如 `grab1`、`grab2`），这样以后在命令行里 `cb stop -s grab2` 不容易停错。

---

## 5. 「自动抢 GPU」是怎么工作的

1. **按账号分别启用**：只有勾了「启用自动抢卡」的账号才会去抢，没勾的账号什么都不做。
2. **抢之前的检查（用缓存的账号状态）**：
   - 如果填了余额门槛（大于 0），而最近一次查到的余额低于门槛，就先跳过这一轮，等余额够了再试；
   - 如果勾了「抢前检查 GPU/TPU 资格」，而最近一次查到的可选型号列表里没有目标型号，也会先跳过。
   - 这些判断用的是界面上缓存的最近一次状态，不会每次都重新联网查询一遍。
3. **每次尝试（`colab new`）**：程序在后台启动这个账号对应的 colab 命令行，带上 `-s <会话名>` 以及 `--gpu <型号>` 或 `--tpu <型号>`（需要时再加 `--high-mem`）。
   - 每次尝试最多等「单次超时」秒，超时就会被中止并算作一次失败，然后等「重试间隔」再试下一次。
   - 程序内部会给子进程设置两个环境变量，避免 colab 命令行自己反复重试、把一次尝试拖得很长：
     - `COLAB_CLI_ASSIGN_RETRIES=0`：不做内置重试；
     - `COLAB_CLI_REQUEST_TIMEOUT`：网络请求超时，和「单次超时」配合使用。
4. **成功即停**：一旦看到 `Session READY`，这个账号的自动抢卡自动关闭，不会再创建第二个会话。
5. **失败会分类显示**，方便你判断是该继续等还是改设置：
   - **容量不足（没空闲机器）**：Google 那边暂时没资源，继续等通常有用；
   - **会话数上限**：这个账号已有太多运行中的会话，需要先停掉旧的；
   - **无配额 / 无资格**：这个账号的套餐不支持该型号，换一个型号或换账号；
   - **登录失效**：token 过期或权限被拒，需要重新登录一次这个账号；
   - **被限流**：请求太频繁，把重试间隔调大一些；
   - **超时**：这次没等到结果，可以适当调大「单次超时」；
   - 其他错误也会原样显示在日志区。

### 重要：会产生费用！

- `colab new` 成功创建会话后就开始**按 Colab 的规则消耗计算单元（CU）**。只要会话还在运行，就会一直计费，不管你有没有在跑代码。
- 抢到之后**不会自动停止**——程序只负责「抢到」这一步。不用的时候请手动释放：
  - 在 Colab 网页里停止/删除该会话，或者
  - 在终端里用对应账号停止，例如：
    - 账号1：`cb stop -s <会话名>`
    - 账号2：`cb2 stop -s <会话名>`
    - 账号3：`cb3 stop -s <会话名>`
    - 账号4：`cb4 stop -s <会话名>`
  - 如果该账号是你自己的包装脚本，同理换成对应的命令。
- 建议在设置里填一个「余额门槛」，避免余额很低时还去抢；抢之前也可以先看看界面上的「可用时长」。

> 另外：`colab new` 本身即使失败一般不会计费，但频繁请求可能触发限流；请合理设置重试间隔，不要设得太激进。

---

## 6. 命令行只读诊断：`probe.py`

不想开窗口时，可以用诊断脚本查看所有账号（或指定账号）的状态。它**不会**启动窗口、**不会**创建任何会话，也**不会**打印 token：

```bash
python3.12 probe.py
```

查看指定账号（用账号 id，如 `acct1`、`acct2`；也可以写 `1`、`2`）：

```bash
python3.12 probe.py acct1 acct3
```

机器可读的 JSON 输出（方便自己接脚本处理；token 类字段会被替换成 `<redacted>`）：

```bash
python3.12 probe.py --json
```

输出内容包括：账号 id、邮箱、登录是否正常、token 剩余时间、余额、每小时速率、可用时长、活跃会话数、有资格的 GPU / TPU 型号，以及每个会话的加速器、endpoint、variant、machine shape、token 剩余有效时间。

---

## 7. 运行测试

项目自带单元测试（不会联网，也不会动真实钥匙串）：

```bash
python3.12 -m unittest discover -s tests -v
```

看到最后一行 `OK` 就说明全部通过。

---

## 8. 开源参考与许可说明

本工具是自写的一个 Tkinter 小窗口程序（本机 Tk 9.0 可用，没有 Rust / pywebview 环境，所以没有采用网页界面方案）。功能设计上参考了下面这些开源项目，仅借鉴思路，没有复制它们的代码：

- [google-colab-cli](https://github.com/googlecolab/google-colab-cli)（Google 官方，Apache-2.0）：`colab new` / `colab sessions` / `colab stop` 等命令、会话状态文件结构、抢卡失败文案；
- [scarletkc/colab-playground](https://github.com/scarletkc/colab-playground)（MIT，约 749 星）：账号状态与 usage 接口的思路；
- [mizorewww/colab-account-changer](https://github.com/mizorewww/colab-account-changer)（MIT）：读取 token（仅看有效期）和 usage 数据的思路；
- [qiyue9400/colab-monitor-dashboard](https://github.com/qiyue9400/colab-monitor-dashboard)（MIT）：多账号监控面板的布局与信息组织思路。

各参考项目版权归其作者所有，遵循各自仓库中的许可证。

---

## 9. 安全说明

- 本工具对 macOS 钥匙串（keychain）里 `google-colab-cli` 下的登录 token **只读不写**。
- token 只在内存中用来向 Google 的接口发请求，**不会打印到界面、日志或终端，也不会写入任何文件**。
- 诊断脚本 `probe.py` 在输出前会主动把任何类似 `token` / `secret` / `password` 的字段替换成 `<redacted>`，只保留「剩余多久过期」这类时间信息。
- 配置文件 `~/.config/colab-monitor/config.json` 只保存你的抢卡设置，不含任何凭据。
- 本工具与 Google / Colab 官方无关，使用产生的费用和账号行为请自行遵守 Colab 的服务条款。

---

## 10. 常见问题

**双击没反应？**
看是不是被 macOS 拦截了（右键 → 打开），或者到「系统设置 → 隐私与安全性」里允许。也可以直接在终端运行 `./colab-monitor.command` 看报错（注意要先把 `colab-monitor.command` 里的解释器路径改成你机器上的 Python 3.12 路径）。

**某个账号显示登录失效 / token 快过期？**
用原来的 `cb` / `cb2` / `cb3` / `cb4` 重新登录一次那个账号，然后回到窗口点刷新即可。

**提示「无配额 / 无资格」？**
说明这个账号的 Colab 套餐不支持所选型号。换一个型号（比如 T4）或换一个账号再试。

**抢到会话后还要做什么？**
直接去用就行；**用完记得停掉**（见第 5 节末尾），否则会一直扣计算单元。

**为什么不用系统 python3？**
见第 2 节：系统自带的 Tk 8.5 会崩，必须用装有 `colab_cli` 的 Python 3.12（自带 Tk 9.0）。

---

## 11. 开源说明 / 免责声明

- **许可证**：[MIT](LICENSE)。
- **与 Google 无关**：本项目是第三方社区工具，与 Google、Google Colab 官方没有任何关联；使用 `colab_cli` 及其接口请遵守 [google-colab-cli](https://github.com/googlecolab/google-colab-cli) 和 Google Colab 的服务条款。自动抢卡、频繁请求可能导致限流或账号被限制，风险自负。
- **按现状提供**：软件不作任何明示或暗示的保证；使用本工具产生的一切后果（包括但不限于计算单元消耗、账号状态异常、数据丢失）由使用者自行承担。
- **不保存凭据**：本工具自身不保存任何 token / 密码；登录状态仅复用你本机 `colab_cli` 已写入的 macOS keychain（只读），`~/.config/colab-monitor/config.json` 只保存抢卡设置。
- **需要自行调整的地方**：本项目最初针对作者本机环境编写，以下内容可能需要按你的环境修改（仓库中已尽量通用化）：
  - Python 解释器路径：`colab-monitor.command` 和 `grabber.py` 的 `DEFAULT_PYTHON_EXEC`（默认写的是作者本机的路径，可用 GUI 设置 / 环境变量覆盖）；
  - 账号会话文件名与包装脚本路径：`accounts.py` 的 `_build_account`（`bondep_sessions.json`、`~/bondep/dev3_iter/colab_bundle/cbN`）；
  - 编译好的 `Colab 监控.app` 未包含在仓库中（`.gitignore` 已忽略 `*.app/`），请按第 2 节自行生成。
- **隐私**：仓库中不包含任何真实的邮箱、token、会话文件、个人配置或日志；示例中的邮箱均为 `example.com` 占位地址。
