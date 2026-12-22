# RelayDesk × 官方 Flix 对照索引（competitive-matrix v2.10，已拆分为单一真源）

> 本文件原先承载完整对照表；2026-12-15 起拆到 `docs/competitive/` 下的三份单一真源。
> 这里只做索引与结论摘要，**详细表格与逐条证据不再在本文件维护**（避免双份真源互相漂移）。

## 单一真源

| 文件 | 职责 |
|---|---|
| [docs/competitive/filix-identity.md](competitive/filix-identity.md) | 官方对象是谁、版本基线（2.5.0 / 2.4.0+127）、一手证据编号 C1–C3 |
| [docs/competitive/capability-matrix.md](competitive/capability-matrix.md) | 25 项能力逐条：官方条目 + RelayDesk **符号名**证据 + 互通状态；行号集中在文末「证据快照」 |
| [docs/competitive/metrics.yaml](competitive/metrics.yaml) | 20 条指标：method/samples/statistic/unit/as_of/值/target/evidence/gate |

## 结论摘要（细节见上表文件）

- **互通证据只到 2.4.0+127**（2026-12-10，22 项 PASS）；官方当前公开版 2.5.0 发布于 2026-12-04，**未复测**。
- 官方覆盖更广：iOS/HarmonyOS、群组会议（多人视频+屏幕共享）、副屏扩展、远程文件浏览、虚拟摄像头 beta、文件预发送/断点续传。
- **MCP 不是 RelayDesk 独有**：官方组织有公开的 `flix-pro/flix-mcp`（进仓库只证明存在，README 未取）。
- 不宣称"全面超过"：没有同设备/同网络/同版本的 A/B 数据，量化结论一律 `null` 或 `unverified`。
- 历史 45.84 → 0.37 ms 只属一次合成 10 万行的本地微基准（未复验），**不得**当产品 A/B 或稳定 p50。
- 回归计数分三条、互不合并：本轮 v2.10 以 **2026-12-22 隔离全量复跑**为准 —— **1039 passed / 8 skipped / 96 warnings / 93 subtests，370.03 s，pytest_exit=0**（隔离 APPDATA/TEMP/LOCALAPPDATA、`QT_QPA_PLATFORM=offscreen`、`PYTHONPATH=src`，Lead 本机汇总；原始日志在 gitignored 的 `.audit/`、`reports/` 本地目录，**不随仓库分发**）。2026-12-15 的 1026/8/96/93、336.02 s 冻结值已被本次复跑取代，仅作历史；另有 2026-12-10（793/12/0）与 2026-12-11（800/3/12）两笔历史跑次。中间快照 1011/8/93 与更早的 1002/8/93 均**已撤下、不用于结论**，只在 `metrics.yaml` 的 `intermediate_snapshots` 留痕。

## 相关本地记录

- [docs/interop-v2.9.md](interop-v2.9.md)：互通回归逐项证据（G1–G18、22 项验收、安全边界）。

## 复核方式（不用装新依赖）

```bash
python -c "import yaml; yaml.safe_load(open('docs/competitive/metrics.yaml', encoding='utf-8'))"
```

`metrics.yaml` 用 PyYAML 6 解析通过（20 条指标，9 个必填字段齐全）；`capability-matrix.md` 每行 6 列（`|` 数 = 7）。
**正文不写行号**：能力矩阵与 metrics 的源码证据一律用符号名（`_PORT_DEADLINE_S`、`media_session_post`、
`bubble_entities_time` …），行号只出现在两份文件的「证据快照」小节并标明快照时间（2026-12-15T17:30+08:00）。
核对时先按符号名 grep，再对照快照判断漂移；行号对不上不等于证据错。
