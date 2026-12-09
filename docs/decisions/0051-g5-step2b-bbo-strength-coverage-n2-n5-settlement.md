# 0051 G5 结算前置全闭：外生 BBO 容差与聚合偏差审计（N9）、每日覆盖与扩窗（N10）及 N2–N5 加固（更正决策 0050 第 2 条）

- 状态：已接受
- 日期：2026-12-09
- 提出：Antigravity（一次性闭合模型 B 第 30 轮 §4–§6 全部结算前置要求 N9、N10、§3.3 三项小修及第 27 轮遗留 N2–N5；补充并更正 [决策 0050](0050-g5-aggtrades-bbo-verify-n7-n8-and-upper-bound-quant.md) 第 2 条表述，零改动任何已冻结文件或工作流；合并即批准）

## 背景

[决策 0050](0050-g5-aggtrades-bbo-verify-n7-n8-and-upper-bound-quant.md) 随 PR #53 合入 `main`（`063d625`），落地了 `aggTrades` 流式 BBO 核验、N7 退出码与 N8 `code_commit`。模型 B 第 30 轮独立复核签字放行 PR #53 的同时，用两组对抗探针（P1 正常 6 bps 价差被压扁 12 倍或放大 6 倍、P2 冷门币 30s/45s 成交与零成交）揭示了两项必须在 G5 30 天结算前闭合的新要求（N9、N10）、三项工程小修，以及此前排入 Step 2B 的 N2–N5：

1. **N9（更正决策 0050 第 2 条过度表述，补齐外生单笔容差与 30 天聚合偏差审计）**：固定 `±20 bps` 单笔容差只能抓出“大幅价格错乱/平移 > 20 bps”，对真实半价差 1–5 bps 合约被压扁成 0.25 bps（单侧仅偏 2.75 bps）或放大 6 倍（单侧偏 15 bps）**完全漏检**；决策 0050 第 2 条中“同时防范价差虚高、价差压扁、价格平移与张冠李戴”的说法高估了固定 20 bps 阈值的检出能力，须通过新决策公开更正（遵守规则 5，不修改已冻结的决策 0050 原文），同时在代码层落定严格外生的单笔动态容差与 30 天聚合有符号偏差审计。
2. **N10（补齐全样本每日 BBO 覆盖、渐进扩窗与无成交退出码 `2`）**：原先只检调仓日 `orderbook_depths` 且固定 `±2s` 窗口，漏掉日常持仓日 `live_quotes`（`/bookTicker`），且冷门币在 `±2s` 无成交时 `no_trades_in_window` 在 CLI 层仍放行退出码 `0`。
3. **第 30 轮 §3.3 三项工程小修**：① 压缩流中途截断触发 `zlib.error` / `EOFError` 时单合约落为 `parse_error` 而不中断同批其余合约；② `verify_shadow_day_against_vision` 改为逐合约拉取、核验并立即释放字节（峰值内存 O(1)）；③ `code_commit` 严格校验 40 位小写十六进制（拒绝 `"main"` 等占位字符串，结算审计强制非空）。
4. **N2–N5（第 27 轮遗留结算前置）**：N2 区分成交额“缺数据”与“真实低量”风控触发并记录不完整小时/缺估价计数；N3 用 Binance Vision 前向月度表事后 T+1 对账东京冻结轨权重（严禁触碰金库段，规则 9）；N4 镜像按不可变 SHA-256 摘要固定且 `uv` 按官方 PyPI 轮子哈希校验安装；N5 用 GCS IAM Condition 将东京作业的 `roles/storage.objectCreator` 收紧到影子专用前缀。

## 选项

| 选项 | 做法 | 代价 |
|---|---|---|
| A（采纳） | 在 PR #54（G5 Step 2B）中一次性闭合 N9、N10、§3.3 三项小修与 N2–N5，零改动冻结文件与已冻结工作流，且**不打断**当前已于 `2026-12-08` 在东京区稳定运行的 30 天影子计时（`815d69d`）；所有核验/审计/对账能力直接作用于现存及后续东京只增记录 | `verify-depth` 每次核验会按逐合约顺带拉取前一日与当日的公开 1m klines 计算外生波动率，单次核验新增约数十 KB/合约只读流量（总耗时仍远低于工作流 30 分钟上限） |
| B | 拆分多个 PR 或等待 30 天后再补 N9/N10/N3 | 拖长收尾周期，且无法在第一个周四（`2026-12-10`）首次真实盘口核验中立即检验外生容差与每日 `live_quotes` 覆盖 |

## 决定

### 1. 更正决策 0050 第 2 条表述（N9 文案更正）

- 正式更正 [决策 0050](0050-g5-aggtrades-bbo-verify-n7-n8-and-upper-bound-quant.md) 第 2 条：固定 `±20 bps` 的单笔 `aggTrades` 校验仅能拦截幅度超过 `20 bps` 的单次大幅价差错误或价格平移，**不能**单独防范中小幅度的价差压扁、价差虚高或系统性偏移；完整防范由本决策第 2 条（外生单笔容差）与第 3 条（30 天聚合有符号偏差审计）共同完成。

### 2. N9(2) 严格外生的单笔 BBO 动态容差（`src/sqp/shadow/u1_h0009.py`）

- `verify_bbo_against_agg_trades` 与 `sqp shadow verify-depth` 默认启用外生容差（`bbo_tolerance_bps=None`），对每一侧独立计算：
  $$\text{tol}(\Delta t) = \max\Big(2 \cdot \text{tick\_bps},\; 4 \cdot \max(\sigma_{1\text{s}},\; 0.2\text{ bps}) \cdot \sqrt{\max(|\Delta t|,\; 0.05\text{ s})}\Big)$$
- **严格外生约束**：`tick_bps` 仅从公开 `aggTrades` 成交价格精度/步长与公开参考价推断；$\sigma_{1\text{s}}$ 严格按因果窗口 `[E - 3600s, E]` 优先取公开 Binance Vision `klines/1m` 连续 1 分钟对数收益标准差除以 $\sqrt{60}$，缺失时回退公开 `aggTrades` 因果 1 秒归一化收益标准差，再缺失时回退常数 `0.5 bps`；**绝不使用东京待检快照自身的 `mid` 或 `half_spread_bps`**。
- 实测检出能力举例（对比旧 `±20 bps`）：
  - 主流币（如 BTC `90,000`、tick `0.1 = 0.011 bps`、$\sigma_{1\text{s}} = 0.9\text{ bps}$、`|\Delta t| \le 0.05\text{s}`）：单笔容差收紧至约 **`0.80 bps`**（收紧 25 倍）；
  - 中等币探针 P1（`bid=99.97, ask=100.03`，`tick=0.01 = 1 bps`，`|\Delta t| \le 0.05\text{s}`）：单笔容差为 **`2.0 bps`**，正常价差通过，12 倍压扁（`±2.75 bps`）、6 倍虚高（`±15 bps`）、19 bps 平移全部在单笔层面立即判 `bbo_mismatch`；
  - 较静冷门币（`|\Delta t| = 30\text{s}`、$\sigma_{1\text{s}} = 1.0\text{ bps}$）：容差随 $\sqrt{|\Delta t|}$ 自然放宽至约 `21.9 bps`，既不误杀正常扩散，也保留异常拦截力。

### 3. N9(1) + N10(4) 30 天聚合有符号偏差与覆盖度结算审计（`src/sqp/shadow/u1_settlement.py` / `sqp shadow settle-audit`）

- 强制校验 40 位小写 `code_commit`（与所有被审计日报告的 `code_commit` 一致，遵守 N8 同一冻结提交号原则）。
- 计算有符号单侧残差（使价差压扁在买卖两侧同时呈正值、价差虚高同时呈负值）：
  - $d_{\text{ask}} = 10^4 \cdot (\text{nearest\_buy} - \text{tokyo\_best\_ask}) / \text{mid}$（即 `buy_vs_ask_bps`）
  - $d_{\text{bid}} = 10^4 \cdot (\text{tokyo\_best\_bid} - \text{nearest\_sell}) / \text{mid}$（即 `-sell_vs_bid_bps`）
- 按实测半价差 `tokyo_top_half_spread_bps` 将全部快照分为流动性三分位（`tercile_tight` / `tercile_medium` / `tercile_wide`），**并额外对每个非空接口来源（`source_orderbook_depth` 与 `source_live_quote`）独立跑同一门禁**（防止 `/depth?limit=20` 的系统性偏差藏在 `/bookTicker` 更大样本量背后）。
- 每个分组必须同时满足：
  1. **覆盖门禁（N10 #4）**：有效核验通过率（`ok + one_sided_ok` 占比）`≥ 90%`（默认 `min_coverage_rate = 0.90`）；任意分组低于 90% 即判该组及整体审计不通过，**禁止对该流动性组下成本结论**；
  2. **有符号偏差门禁（N9 #1）**：$|\text{median}(d_{\text{ask}})| \le L$ 且 $|\text{median}(d_{\text{bid}})| \le L$，其中 $L = \max(0.5\text{ bps},\; 0.25 \times \text{该组实测半价差中位数})$；同时输出确定性种子 bootstrap 95% 置信区间，以及实测半价差中位数与 `agg_implied_half_spread_bps` 中位数对照；
  3. **零结构性硬错误与零归档缺失**：`hard_error_count == 0` 且 `missing_archive_count == 0`。
- 完整数值报告只增写入私有存储 `derived/shadow/u1-h0009/settlement-audits/{start}_{end}.json`（内容变化自动写 `.rNN.json`），CLI 严格零行情数值输出（规则 3）。

### 4. N10(1)–(3) 每日 `live_quotes` 覆盖、渐进扩窗与退出码 `2`

- `verify_shadow_day_against_vision` 同时核验调仓/风控 `orderbook_depths`（以 `event_time_ms` 为锚）与每日持仓 `live_quotes`（以 `quote_time_ms` 为锚，缺失时回退 `fetched_at`），两类结果分别落盘 `bbo_checks` 与 `quote_bbo_checks`。
- 默认启用渐进窗口扩展 **`±2s → ±10s → ±60s`**（`AGG_WINDOWS_MS = (2000, 10000, 60000)`）：窄窗已找到双侧成交立即停止；若缺任意一侧则扩至下一档窗口，每侧仍按自身最近成交的 $|\Delta t|$ 代入外生容差公式；仅当最大 `±60s` 窗口内仍无任何成交时才记 `no_trades_in_window`。
- CLI `sqp shadow verify-depth` 退出码收紧：任一类（深度或实时盘口）出现 `no_trades_in_window > 0`（即使已扩至 `±60s`）或任一归档缺失或有效比对为 0，一律返回退出码 **`2`**（核验不完整，不算通过）；任一硬异常返回 **`1`**；仅当全部非空类别零硬异常、零缺档、零无成交时返回 **`0`**。

### 5. 第 30 轮 §3.3 三项小修与 N2–N5 闭合

- **§3.3(1) 截断压缩包容错**：`scan_agg_trades_exogenous`、`parse_vision_1m_klines_sigma_1s_bps` 与 `verify_shadow_day_against_vision` 均显式捕获 `(zipfile.BadZipFile, zlib.error, EOFError, OSError, ValueError)`，单合约归档损坏仅落为该合约 `parse_error`，绝不中断其余合约。
- **§3.3(2) O(1) 峰值内存**：`verify_shadow_day_against_vision` 改为逐合约拉取→核验→`del` 立即释放，同时同合约 `depth` 与 `live_quote` 复用单次 `aggTrades` 流式扫描。
- **§3.3(3) 40 位小写提交号强校验**：`_resolve_verify_code_commit` 显式传入非法 `--code-commit` 时直接拒绝（退出码 `2`），环境变量与 `verify_shadow_day_against_vision` 均按 `HEX40_RE` 规范化，结算审计与 Vision 对账强制非空 `HEX40`。
- **N2 数据质量与风控触发分离**：`evaluate_daily_delisting_risk` 将成交额“缺数据”触发（`median_30d_volume_missing_data`、`consecutive_3d_volume_missing_data`、`consecutive_3d_low_or_missing_volume`）与“真实低量”触发（`median_30d_volume_below_min`、`consecutive_3d_low_volume`）清晰拆分；`combine_30m_to_1h_klines_with_stats` 与 `_mark_and_drift` 统计被丢弃的不完整小时数与缺失估价数，写入每日记录 `data_quality` 与运行摘要。
- **N3 冻结轨 T+1 Vision 对账（`reconcile_frozen_track_with_vision` / `sqp shadow reconcile-vision`）**：读取私有存储中已提交且通过 SHA-256 校验的 Binance Vision 月度 `um-klines-1h` 与 `um-funding` 表，**硬限定只读 U1 前向段（`>= 2026-11-01T00:00:00Z`），绝不触碰金库段（规则 9）**，对每个周度调仓日重算 `frozen_t0006` 权重并与东京记录逐品种比对 L1 偏差，结果只增写 `derived/shadow/u1-h0009/vision-reconcile/{start}_{end}.json`。
- **N4 容器与依赖供应链钉死**：`scripts/gcp/setup-shadow-u1.sh` 将基础镜像钉死到不可变多架构摘要 `docker.io/library/python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016`（2026-12-09 UTC 核实）；`scripts/shadow/bootstrap.py` 为 `uv==0.11.32` 四个官方 Linux 轮子内置 PyPI 官方 SHA-256 摘要并强制 `pip install --only-binary=:all: --require-hashes`。
- **N5 GCS 最小写权限收紧**：`scripts/gcp/setup-shadow-u1.sh` 为东京运行服务账号 `sqp-shadow-u1` 的 `roles/storage.objectCreator` 增加仅使用 `resource.name.startsWith(...)` 的 GCS IAM Condition，严格限定只能写入 `raw/binance-api/um/shadow-`、`manifests/binance-api/um/shadow-`、`derived/shadow/u1-h0009/` 三类影子前缀（先移除旧无条件绑定以保证幂等）；`roles/storage.objectViewer` 按 Google Cloud Storage 官方文档约束保留桶级绑定，因每日 4.5 GB 空间上限检查所需的 `storage.objects.list` 权限不支持对象前缀条件，且避免使用会永久停用托管文件夹的 `resource.type` 条件。

## 后果

- 零改动任何已冻结文件（决策 0001–0050、`config/`、`registry/`、`.github/`、`STAGE`），零新增第三方运行依赖（仍为 2 个）；
- 本 PR 合并进 `main` 后，**不中断** 2026-12-08 已启动的东京 30 天影子作业（继续稳稳钉死在 `815d69d`）；周四首次 `shadow-depth-verify` 工作流会自动启用 N9 外生容差、N10 每日 `live_quotes` 核验与渐进扩窗；N4/N5 加固待所有者方便时择机重跑一次 `setup-shadow-u1.sh` 即可无缝生效（不影响历史数据与 30 天计时）。
