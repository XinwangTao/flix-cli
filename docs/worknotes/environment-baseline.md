# 环境基线：离线 editable 安装 + 残留元数据收口 + CLI 启动基准

本机一次性证据。目的：**下一个人能在不联网、不重装、不碰生产的前提下，把
`flix --version` 为什么报某个版本、以及启动有多快，重新做一遍。**

- 仓库：`C:/Users/Administrator/Documents/deepseek-harness/default-workspace/relaydesk/flix-cli`
- venv：`.venv`（Python 3.13.12，`sys.prefix` = 该 `.venv`）
- 包：`flixcli`，`pyproject.toml` 版本 `2.10.0`，源码在 `src/flixcli/`
- 记录时间：2026-12-15T09:10Z（UTC）

## 1. 问题是什么

venv 里同时存在两份 `flixcli` 的**安装元数据**：

| 条目 | 版本 | 说明 |
| --- | --- | --- |
| `.venv/Lib/site-packages/flixcli-2.10.0.dist-info` | 2.10.0 | 当前，`direct_url.json` 指向本仓库（editable=true） |
| `.venv/Lib/site-packages/flixcli-2.8.1.dist-info` | 2.8.1 | **残留**，同样指向本仓库（editable=true），是旧版本安装留下的 |
| `.venv/Lib/site-packages/__editable__.flixcli-2.8.1.pth` | — | 残留，内容为 `<repo>\src`，与 2.10.0 的 `.pth` 完全重复 |

为什么必须处理：`importlib.metadata.version("flixcli")` 返回**目录顺序里第一条**。
只要它恰好是 2.10.0，`tests/test_version.py` 就全绿，但 pip 的
`pip list` / 依赖解析 / 打包工具（PyInstaller 的 `copy_metadata`）会读到 2.8.1，
症状是「测试过、构建出来的 exe 版本号却不对」，而且换台机器/换个顺序才复现。

不是版本号写错：`src/flixcli/__init__.py` 的 `__version__` 与 `pyproject.toml`
本来就一致（都是 2.10.0），所以**不要改源码版本**。

## 2. 离线重建（不能联网时）

`--no-build-isolation` + 本机 setuptools，`PIP_NO_INDEX=1` 保证不触网：

```powershell
$repo = 'C:\Users\Administrator\Documents\deepseek-harness\default-workspace\relaydesk\flix-cli'
$env:PIP_NO_INDEX = '1'
# 借用全局 miniforge 的 setuptools（只读引用，不修改 C:\ProgramData\miniforge3）
$env:PYTHONPATH = 'C:\ProgramData\miniforge3\Lib\site-packages'
& "$repo\.venv\Scripts\python.exe" -m pip install -e $repo --no-deps --no-build-isolation
```

`--no-deps` 是刻意的：aiohttp / cryptography / segno / PySide6 都已在
`.venv/Lib/site-packages` 里，联网只会再多一次 502。

**装完必须把 `PYTHONPATH` 拿掉**（同一个 shell 里最容易漏，2026-12-15 实测踩到）。
这一行只影响**当前 shell**，不改系统/用户环境变量；但必须在跑
`tools/verify_editable.py`、`pytest`、`scripts/bench/*` 之前执行：

```powershell
Remove-Item Env:PYTHONPATH
```

原因：全局 miniforge 里本来就有一份 editable 的 `flixcli-2.10.0`
（`C:\ProgramData\miniforge3\Lib\site-packages\flixcli-2.10.0.dist-info`）。
`PYTHONPATH` 还挂着时，venv 解释器的 `sys.path` 会同时看到**两份**同名 dist，
`tools/verify_editable.py` 报 `dist count: 2 / exit 1`——那不是环境坏了，是
这个变量没摘。判断依据：两条 dist 的父目录不同（一条在 miniforge 下）。

## 3. 残留元数据的备份与恢复

**已移动到**（不是删除）：

```
.audit/metadata-backup/20261215T090500Z/
  MANIFEST.txt                              # 每个文件一行 sha256 + 原始绝对路径
  flixcli-2.8.1.dist-info/                  # 整个目录
  __editable__.flixcli-2.8.1.pth
```

移动前的归属校验（三条都过才动手，脚本见 MANIFEST.txt 里的 `not_moved` 说明）：

1. 两处 `direct_url.json` 的 `url` 都是 `file:///C:/Users/Administrator/Documents/deepseek-harness/default-workspace/relaydesk/flix-cli`，`dir_info.editable=true` → 属本仓库；
2. `METADATA` 里 `Name: flixcli` / `Version: 2.8.1`；
3. 绝对路径都在 `.venv/Lib/site-packages` 下，**不含** `miniforge` / `ProgramData` → 没碰全局安装。

`.venv/Scripts/flix.exe`、`flixd.exe` **没有动**：两份 `RECORD` 里它们的
sha256 不同，说明已被 2.10.0 覆盖写入，归属新版本。

恢复（只有在需要复现脏环境时才做，复现完请再移回去）：

```powershell
$bak = 'C:\Users\Administrator\Documents\deepseek-harness\default-workspace\relaydesk\flix-cli\.audit\metadata-backup\20261215T090500Z'
$sp  = 'C:\Users\Administrator\Documents\deepseek-harness\default-workspace\relaydesk\flix-cli\.venv\Lib\site-packages'
Copy-Item -Recurse -Force "$bak\flixcli-2.8.1.dist-info" "$sp\"
Copy-Item -Force "$bak\__editable__.flixcli-2.8.1.pth" "$sp\"
& 'C:\Users\Administrator\Documents\deepseek-harness\default-workspace\relaydesk\flix-cli\.venv\Scripts\python.exe' tools/verify_editable.py   # 应恢复为 exit 1
```

## 4. 校验：`tools/verify_editable.py`（只读）

```powershell
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue   # 离线装包那步的残留，见 §2
& '<repo>\.venv\Scripts\python.exe' tools/verify_editable.py            # 仓库根或任意 cwd 均可
& '<repo>\.venv\Scripts\python.exe' tools/verify_editable.py --root <repo>
```

五条检查（任一不过即 exit 1）：`pyproject` 版本可读 → 同名 dist **只有一条**
（多余即红，第一条版本对也算红）→ 所有同名 dist 版本都等于期望值 →
`import flixcli` 落在本仓库 `src/flixcli/` → 包 `__version__` 与 `pyproject`
一致。它只 `import flixcli`（顶包），**不 import `flixcli.daemon`**，不起服务。

**范围与已知局限（重要）**：它只枚举**已注册的 distribution**（`*.dist-info`），
**不扫描**孤立的 `__editable__.*.pth`。`.pth` 不是 distribution，
`importlib.metadata` 看不见它，所以「只删了 dist-info、旧 `.pth` 还留在
site-packages」这种半截清理它会判 **PASS 而看不出来**——仍然只信它一个绿灯
是不够的。这种情况请人工核对：

```powershell
Get-ChildItem '<repo>\.venv\Lib\site-packages' | Where-Object { $_.Name -match 'flixcli' }
# 期望正好两条：flixcli-<ver>.dist-info 和 __editable__.flixcli-<ver>.pth，ver 相同
```

再对照 §3 的备份清单。脚本输出里的 `scope` 行也会打印这条限制。

收口后实测（exit 0）：

```
dist count  : 1
  dist      : 2.10.0  ...\.venv\Lib\site-packages\flixcli-2.10.0.dist-info
scope       : 只枚举已注册的 distribution（dist-info）；不扫描孤立的 __editable__.*.pth
import      : ...\relaydesk\flix-cli\src\flixcli\__init__.py
结果: PASS
```

## 5. 版本测试

```powershell
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue   # 同上
& '<repo>\.venv\Scripts\python.exe' -m pytest tests/test_version.py -q
# 3 passed (exit 0)
```

只跑这一个文件。**没有**跑全量测试：全量会起 socket / 扫网段 / 碰 daemon，
与本切片无关。

## 6. 启动基准（`scripts/bench/`）

两个脚本都是「每个样本一个独立解释器进程」，入口是 `python -m flixcli.cli`。
注意 `python -m flixcli` **不可用**——包里没有 `__main__.py`，会
`No module named flixcli.__main__`（exit 1）；`flixcli.cli:main` 才是
`[project.scripts]` 里 `flix` 的真实入口。

```powershell
& '<repo>\.venv\Scripts\python.exe' scripts/bench/bench_startup.py     # 默认 15 样本
& '<repo>\.venv\Scripts\python.exe' scripts/bench/bench_startup.py --samples 30 --output reports/bench/startup-rerun.json
& '<repo>\.venv\Scripts\python.exe' scripts/bench/bench_exit_codes.py  # 默认每例 3 次
```

隔离：每次运行在 `reports/bench/.tmp/<uuid>/` 下建独立
`APPDATA` / `LOCALAPPDATA` / `TEMP` / `TMP` / `HOME` / `USERPROFILE`，
摘掉 `PYTHONPATH` / `PYTHONSTARTUP` / `PYTHONHOME`，结束后只删自己这一层
（`rmtree` + 空 `.tmp` 回收）。单进程 timeout 默认 60s。三条命令都不联网、
不读 SQLite、不起 daemon。

完整样本（本机，AMD64 / 32 核 / Windows-11-10.0.26300-SP0 / CPython 3.13.12）：

| 命令 | n | min | p50 | p95 | max | exit |
| --- | --- | --- | --- | --- | --- | --- |
| `python -m flixcli.cli --version` | 15 | 0.352 s | **0.363 s** | **0.398 s** | 0.408 s | 0 |
| `python -m flixcli.cli --help` | 15 | 0.346 s | **0.358 s** | **0.383 s** | 0.410 s | 0 |

退出码契约（`bench_exit_codes.py`，每例 3 次，exit 0）：

| 命令 | 期望 | 实测 |
| --- | --- | --- |
| `--help` | 0 | 0, 0, 0 |
| `--version` | 0 | 0, 0, 0（stdout `flix 2.10.0`） |
| `definitely-not-a-command` | 非 0 | 2, 2, 2（stderr `usage: flix [-h] [--version]`） |

原始 JSON（含每个样本的秒数，`reports/` 已被 `.gitignore` 忽略）：

- `reports/bench/startup-20261215T094609Z.json`
- `reports/bench/exit-codes-20261215T094620Z.json`

## 7. 没测 / 不能当结论的东西

- **内存**：没有量峰值 RSS，JSON 里 `peak_memory_bytes` 是 `null`，不是 0。
- **官方客户端 / 旧版本的对照值**：没有，别拿上表跟官方 Flix 比快慢。
- **`flix --help` 之外的真实子命令**：一个都没跑（会碰网络/DB/daemon）。
- **全量测试、打包构建、生产机、8891 端口**：均未触碰。
- 没有 `git commit` / `push`：工作区里的改动留给 Lead 汇总。

## 8. 独立验收后的文案更正（2026-12-15，冻结期不扩功能）

`review-baseline-tools-final` 只读复跑后提了三条非阻断问题。Lead 裁定**只做文案
更正、不扩功能**（最终全量冻结进行中），因此三条都按「改说明 + 记录局限」处理，
`scripts/bench/` 与 `src/`、`tests/` 未改动一行：

1. `verify_editable.normalize()` 的 docstring 举例错了：原写
   `FlixCLI`/`flix_cli`/`flixcli` 视为同一个，实际 PEP 503 只折叠分隔符。
   已改成正确的分组：`Flix.CLI` / `flix_cli` / `flix-cli` → `flix-cli`；
   `FlixCLI` / `flixcli` → `flixcli`；并点明 `flixcli` ≠ `flix_cli`。
   **代码本来就对**（本仓库 dist 名是 `flixcli`），只是注释误导。
2. 脚本**只枚举 distribution（dist-info），不扫孤立 `__editable__.*.pth`**。
   验收确认：只删 dist-info、把旧 `.pth` 留在原地时它会误报 PASS。本次**按
   Lead 决定不加该检查**（属扩功能），改为在模块 docstring、`--help` 描述、
   运行时的 `scope:` 输出、以及 §4 明写这条局限 + 人工核对命令，避免对外宣称
   「已完全排除 pth 污染」。旧 `.pth` 的实际兜底是 §3 的备份清单
   （`.audit/metadata-backup/20261215T090500Z/`，含逐文件 sha256），
   接手人可据此判断是否有残留。
3. §2 教人临时设 `PYTHONPATH` 借 miniforge 的 setuptools，但 §4 没提醒摘掉。
   已在 §2 明写装完必须 `Remove-Item Env:PYTHONPATH`（**只影响当前 shell**，
   不影响系统环境），并在 §4/§5 跑 verify、pytest 之前重复一次。实测未摘时
   `dist count: 2`、exit 1（miniforge 里确有一份 `flixcli-2.10.0`）。脚本也会
   打印 `PYTHONPATH` 行，并在两条 dist 父目录不同时提示是变量没摘而非残留。
