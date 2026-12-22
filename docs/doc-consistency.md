# 文档一致性：README / SECURITY 里的数字必须有代码出处

README 与 SECURITY 里的端口、超时、上限、重投间隔是**承诺**，不是修辞。承诺必须在代码里
有唯一出处，否则迟早变成谎言。本页定义这套标记法、谁该维护它、以及 CI 怎么接。

配套脚本是 `tools/check_docs.py`（与 `scripts/` 下那批 `check_*.py` 分开放：那批是仓库自检，
这个是**文档侧**的漂移检查，方便单独挂到文档流水线里）。它扫描 `README.md`、`SECURITY.md`
和 `docs/RELEASE-*.md`；**只校验带标记的断言**，没标记的数字它不说话。

## 为什么要有这一层

两种都真实发生过：

- README 写「地址自愈每小时最多 3 次」，而代码里根本没有这个限制——文档比代码更严，
  用户按文档去理解行为，排查时必然找错方向。**这一条的正确收尾不是改文档，是把代码补齐**：
  v2.10.0 新增的 `src/flixcli/ratelimit.py`（`HealLimiter`）就是那句话的实现，并且已经挂上
  标记由本检查器守着（见下面的覆盖表）。文档先于代码是允许的，**长期没人实现**才是问题；
- 反过来，默认值被悄悄改小（30 s → 10 s）时**没有任何东西会提醒**——
  `scripts/check_doc_paths.py` 管「引用的文件在不在」，
  `scripts/check_doc_commands.py` 管「命令跑不跑得起来」，
  `scripts/check_doc_env_vars.py` 管「环境变量名对不对」，**数字没人管**。

## 标记法

在陈述该数字的那一行末尾加一个 HTML 注释，渲染后不可见：

```
flixd                       # 常驻：设备通道 8891<!--doc: flixcli.DEVICE_PORT=8891-->
```

- 一个注释里用 `;` 分隔多条断言；一行也可以有多个注释。
- 表格行要把注释放在**单元格内**（放在行尾最后一个 `|` 之后会把整行变成普通段落）。
- 断言的正文和标记必须在**同一行**：跨行的数字标不上，宁可把那一句写短。

### 符号（必须能静态找到）

代码侧只用 `ast` 解析、**绝不 import**（模块顶层可能有副作用：开端口、读配置）：

| 写法 | 指向 |
|---|---|
| `flixcli.DEVICE_PORT` | `src/flixcli/__init__.py` 的模块级常量 |
| `flixcli.model_gateway.DEFAULT_PORT` | 该模块的模块级常量 |
| `flixcli.model_gateway.CONFIG_TEMPLATE["hide_dead_relays"]` | dict 字面量的键 |
| `flixcli.ratelimit.HealLimiter.max_per_hour` | 函数 / 类的 `__init__` 的**参数默认值** |

最后一行是 v2.10.0 补的：很多默认值只以 def 默认参数的形式存在（没有同名模块级常量），
这类数字同样会漂移。常量是算式（`256 * 1024`）或引用了同模块别的常量时，会跟着算到底。

### 值

- 数字 `= 180`；字符串 `= "224.0.0.168"`；布尔 `= 开` / `= 关` / `= true` / `= false`；
- 单位**只在常量以更小单位存放时才写**：`= 256 KB` 对 `MAX_OUTPUT_BYTES = 256 * 1024`
  成立，`= 10 分钟` 对 `ROUTE_HEALTH_TTL = 600.0` 成立，`= 1 小时` 对 `WINDOW_S = 3600.0`
  成立。反例：`max_body_mb = 32` 的 MiB 是这个常量自己的语义，写 `= 32 MiB` 会被判
  不一致（32 MiB ≠ 32），这种就写 `= 32`。

### 双向校验

每条断言要**同时**满足两条，所以「注释是对的、正文写的是另一个数」也会被抓到：

| 改坏了什么 | 脚本报什么 | 退出码 |
|---|---|---|
| 改了代码默认值（含 `__init__` 参数默认值），文档没跟 | `文档写 X，代码是 Y（符号）` | 1 |
| 改了正文数字，标记没跟 | `注释写 X，但同一行正文里没有独立的 X` | 1 |
| 标记指向的常量/参数不存在 | `没有模块级常量 X` / `没有参数 X` | 1 |
| 标记少于 3 条 | 提示低于下限、等于没在工作 | 1 |

`MIN_ASSERTIONS = 3` 是刻意设的下限：一个「一条也没查」的检查器返回 0，比没有更糟
（它给的是虚假的安全感，v2.9.0 修过的三个假绿都是这个病）。

## 已经守住的数字（节选）

| 主题 | 符号 | 断言所在文档 |
|---|---|---|
| 设备通道 / Desktop API 端口 | `flixcli.DEVICE_PORT` / `flixcli.DESKTOP_API_PORT` | README 功能矩阵 |
| 发现组播 / 启动突发 | `flixcli.MULTICAST_GROUP` / `flixcli.ANNOUNCE_BURST` | README 功能矩阵 |
| 模型网关端口与超时预算 | `flixcli.model_gateway.DEFAULT_PORT` / `DEFAULT_UPSTREAM_TIMEOUT_S` 等 | README 手机共享模型 |
| rdShell 输出与超时上限 | `flixcli.remoteshell.MAX_OUTPUT_BYTES` / `DEFAULT_TIMEOUT_S` / `MAX_TIMEOUT_S` | README 远程执行 |
| **地址自愈限频（R1 的缺口）** | `flixcli.ratelimit.WINDOW_S` / `HealLimiter.max_per_hour` / `min_interval_s` / `backoff_cap_s` | README 身份与地址漂移 **+** SECURITY 共享密钥与请求签名 |

最后一行就是「代码严于文档」那个缺口的收尾：`ratelimit` 的三个构造器默认值和小时窗口
现在两边都由标记钉住，改代码不改文档会立刻红。

**覆盖率快照**：24 条断言 / 9 份文档（2026-12-15，实测 `python tools/check_docs.py` → exit 0）。
实时数字以脚本打印的为准，别把这个快照当成断言。

## 谁该改

- **改默认值的人**：同一次提交里改 README / SECURITY 那一行。代码默认值是一切的源头，
  文档只是它的投影。
- **改文档数字的人**：把同一行的标记一起改，否则报「正文里没有独立的 X」。
- **新写带数字的段落**：值得别人照着做的数字（端口、超时、上限、包数、重投间隔）加标记；
  纯举例、纯量级描述不用加——更不要为了凑断言数给无关内容加标记。

## CI 怎么接

`.github/workflows/ci.yml` 的 `test` job 里已经写好这一步（不引入任何依赖）：

```yaml
      - name: Docs match code defaults
        run: python tools/check_docs.py
```

**生效前提（2026-12-22 更新）**：用户已在 2026-12-22 明确授权 git commit + push，`tools/check_docs.py`
与这批文档随本轮提交纳入版本库（提交/推送由 Lead 执行中）。**远端尚未观测**：推送 `audit/v2.10.0`
分支本身不触发 workflow（`.github/workflows/ci.yml` 只监听 `push` 到 `main`、`pull_request`、
`workflow_dispatch`）；只有进到这些触发路径并看到结果，这一步才算在远端生效。本机已实测
`python tools/check_docs.py` → exit 0；干净 checkout 上「已接入 CI 且已生效」的说法在 CI 结果出来前仍不成立。
`scripts/` 下那批（路径/命令/环境变量）仍未在 Linux runner 实测，所以刻意不接。

本地等价命令（退出 0 才算过）：

```
python tools/check_docs.py
```

退出码语义：`0` 全部一致；`1` 有不一致（或标记太少）；`2` 脚本自己崩了。
`2` 和 `1` 必须分开——「检查失败」和「检查器坏了」是两种完全不同的处置。

## 边界处理

### 函数 / 构造器的默认参数

上一轮标不上的典型是 `HealLimiter(max_per_hour=3, ...)` 这类默认值。现在**能标了**：

```
每滚动 1 小时窗口最多 3 次<!--doc: flixcli.ratelimit.HealLimiter.max_per_hour=3-->
```

- 写法是 `<模块>.<函数或类>.<参数名>`；类取 `__init__` 的参数。
- 只取 **def 上的默认值**。运行期才决定的值（`cfg.get("x") or DEFAULT`、环境变量、
  `os.cpu_count()`）仍然抓不到——这类请把数字提成模块级常量再标记。
- 必填参数（没有默认值）会报错「是必填关键字参数」，这是提醒你别拿它当默认值写进文档。

### 毫秒常量 ↔ 秒正文（单位方向相反）

`src/flixcli/presence.py` 的 `PRESENCE_TTL_MS` 是**毫秒**常量，正文写的是「90s」。
这种标记**不要硬凑**：本检查器的单位只作用于**文档侧**（文档值 × 单位 = 代码值），
所以「90 秒」永远对不上毫秒数，也不该为了迁就脚本把毫秒数直接写进正文（读者会当成秒）。

三条正确做法，按推荐顺序：

1. **代码里加同单位的派生常量**（首选，一行，且对读代码的人也有用）：
   `PRESENCE_TTL_S = PRESENCE_TTL_MS / 1000`，然后把标记绑到 `flixcli.presence.PRESENCE_TTL_S`，
   值写 `= 90`（单位换算在代码里一次完成，检查器只做同单位比较）。
2. **正文改成毫秒口径并明确写单位**：只有在该段本来就在讲毫秒时才这么做。
3. **兜底（不想动代码、也不想改口径）**：绑毫秒常量本身，值写毫秒数，并让正文同时给出
   等值，例如「90 s（90000 ms）<!--doc: flixcli.presence.PRESENCE_TTL_MS=90000-->」。
   可读性差一档，但两边都不会漂。

**别做的事**：把 `= 90` 绑到 `_MS` 常量上——那是唯一会让检查器「看起来绿、实际错 1000 倍」
的写法（它其实会红，但会诱使下一个人去改脚本来「修」它）。

### 其余边界

- 只比数字/字符串/布尔，不比语义。「`--no-announce` 到底关掉了哪几件事」这种
  靠的是测试（`tests/` 下的对应用例），不是这里。
- 标记是给**读源码的人**看的提示：`<!--doc: ...-->` 里写的符号就是答案所在，
  顺着它能直接跳到常量定义。
