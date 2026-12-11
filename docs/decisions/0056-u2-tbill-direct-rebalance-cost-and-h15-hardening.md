# 0056 修正 `tbill_direct` 调仓成本口径、收口 H.15 三项加固并定调 `T-0010` 结论与静默期

- 状态：已接受
- 日期：2026-12-11
- 提出：Antigravity（落实模型 B 第 38 轮 §2 与第 39 轮方案 C，经所有者 2026-12-11 拍板选定方案 C）

## 背景

1. **`T-0010` 完成实跑并通过独立复核**：PR #60 合并进 `main`（`14ce9bf15a4a3ed0f8fc3e04b299a73daed32fbf`）后，GitHub Actions 依次运行 `u2-base-sync`（`fed-h15`，运行 `48817269690`）与 `trial`（`T-0010`，运行 `48817704450`；`inputs_sha256 = 0d17a27c38cba7a26fed3296405b096e14f4b86a1b43e115123d7abefe5b9d1c`，`result.json` 指纹 `b8f3bfcb82130b4718b48aefb1472e7d8e1f99c5406598f242d6d9d6f41ece52`，`report.md` 指纹 `e8ca46844a4cce20efd85504b0733de2daf840d929ec5df6f45b72bffabe83a6`）。模型 B 第 39 轮独立复核确认 `T-0010` 数据、时点边界与口径均有效无硬伤。
2. **模型 B 第 39 轮发现的真实成本模型漏洞（`tbill_direct`）**：
   - `src/sqp/research/costs.py` 的 `EtfCostModel.idle_cash_period_effect` 中，`tbill_etf` 分支对每期闲置权重变化（`delta_w`）计收佣金、价差与冲击成本；但相邻的 `tbill_direct` 分支仅按每季度滚动摊销一次费用，完全漏算了每期因闲置现金变化而加减美国国库券持仓的佣金（IBKR 官网现行费率为面值 `0.002%`、每单最低 `$5`）与二级市场半价差，且当持仓清零至 `$0` 时直接提前返回零费用。
   - 该口径不一致导致 `T-0009` 与 `T-0010` 报告中 `tbill_direct` 在小账户档位的可行性门槛明显偏乐观。
3. **模型 B 第 38 轮留存的 3 项非阻塞加固建议**：① `fed-h15` 时点滞后未内置美国联邦假日表，文档应诚实标明“近似规则”而非“严格保守”；② H.15 与美国财政部 10 年期重叠一致性应前移至 `build_fed_h15` 构建期拦截，防坏数据过前置检查烧卡；③ `FED_H15_USER_AGENT` 应附仓库地址以符合礼貌抓取惯例。

## 选项

- **方案 A**：只收口第 38 轮 3 条建议后进入静默期。缺点：遗留已确诊的 `tbill_direct` 成本模型口径缺陷。
- **方案 B**：继续用免费代理在 U2 探索段新增试验。缺点：在探索段用弱代理反复试验构成多重检验，信息增量低。
- **方案 C（所有者拍板采用）**：在同一个收敛 PR 中一次性修补 `tbill_direct` 成本模型缺陷并收口第 38 轮 3 条建议，以本决策书面界定 `T-0010` 结论边界、**不重跑 `T-0010`**、不新增试验卡，随后进入静默期等待 U1 G5 2026-12-24 演练与 2027-01-07 正式结算。

## 决定

1. **修改冻结文件**：更新 `config/protocol.toml`（`[costs.u2_ibkr_etf]` 节），新增 `tbill_direct_half_spread_bps = 0.5`，并同步注明 `tbill_direct` 同时覆盖每期持仓调整（`|Δ面值|`）与每季度滚动成本。
2. **修正 `tbill_direct` 调仓成本口径（`src/sqp/research/costs.py`）**：
   - `EtfCostModel` 新增非负参数 `tbill_direct_half_spread_bps: float = 0.5`；
   - `idle_cash_period_effect` 的 `tbill_direct` 分支同时计算当期持仓面值 `bill_usd = floor(idle_usd / $1,000) * $1,000` 与上期持仓面值 `prev_bill_usd = floor(prev_idle_usd / $1,000) * $1,000`；
   - 凡 `delta_bill_usd = |bill_usd - prev_bill_usd| > 0`（含首次建仓与清仓至 `$0`），均计收 `max($5, 0.002% * delta_bill_usd) + delta_bill_usd * 0.5 bps`（乘以 `cost_multiplier`）；当期持有正仓位时另按季度滚动摊销 `max($5, 0.002% * bill_usd) + bill_usd * 0.5 bps`（乘以 `cost_multiplier`）。
3. **书面界定 `T-0010`（及 `T-0009`）结论边界与 U2 现金管理原则（不重跑 `T-0010`）**：
   - **机制韧性与局限**：`T-0010` 结果有效且不重跑（不增加试验次数，且 `result.json` 不含逐日序列，故未见样本外区间以 1962–1981 为干净主证据）。在未见历史 1962–1981 / 1968–1982 中，策略“不崩盘”得到证实，但“滞胀期能稳定跑赢无风险利率”尚未在统计上得到证实；且低回撤中“择时贡献”与“低平均仓位 + 高现金息贡献”的拆解留待未来若有需要时用同等仓位静态对照检验。
   - **现金管理原则可定、金额门槛暂不冻结**：`T-0010` 与 `T-0009` 中 `tbill_direct` 在小账户的最小可行本金结论偏乐观，**不作为冻结门槛**，待未来 U2 接入真实 ETF 数据后再以修正后的成本模型重算。当前仅确立三项通用原则（基于 IBKR 官网现行条款，实盘上线前须重新核对）：① 净资产低于 `$100,000` 时，不将长期占约一半的闲置资金留在 IBKR 零息/打折现金档；② 闲置资金应配置短期美国国库券或短债 ETF，并采用带宽式调整减少小额反复交易；③ 具体小账户起步本金门槛以未来真实 ETF + 修正成本模型重算为准。
4. **收口模型 B 第 38 轮 3 项 H.15 加固建议（`src/sqp/data/u2_base.py`、`registry/sources/fed-h15.toml`）**：
   - **假日措辞更正**：更正 [决策 0055](0055-u2-fed-h15-1962-stagflation-stress.md) 中“保守”表述（不修改已合并的决策 0055 原文），在 `registry/sources/fed-h15.toml` 与 `_fed_h15_knowable` 明确标明为“近似 T+1 营业日规则，未内置美国联邦假日表，节假日前后可能早 1–3 天；历史段 10 年期收益率当日市场即可观测且探索段末端 2015-12-29/30/31 边界安全；前向段（`>= 2026-12-01`）以 `max(规则时间, fetched_at)` 实际抓取时间为准”。
   - **构建期跨源重叠强校验**：`build_fed_h15` 在写出 Parquet 分块前，若存储桶已有已校验的 `us-treasury/ust-par-yield-curve` 10 年期表，强制核对重叠日期的 10 Yr 偏差，要求 `median_abs_diff <= 0.5 bps` 且 `max_abs_diff <= 5.0 bps`（且日期区间重叠时共同交易日不得为 0），不满足即失败不落盘（错误信息严格零市场数值，遵循规则 3）。
   - **礼貌请求头**：将 `FED_H15_USER_AGENT` 更新为 `self-quant-pro/1.0 (+https://github.com/zhihong1357/self-quant-pro)`（已实测 `federalreserve.gov` 返回 HTTP 200）。

## 后果

- **零新增依赖、零新增试验、零干扰 G5**：维持 2 个运行依赖，不新增任何试验卡，不触碰 `STAGE`、`src/sqp/shadow/` 与东京区 `815d69d` 影子作业。
- **进入静默期**：本 PR 合并后，研究与工程进入静默期，严格遵守纪律不在 U2 探索段继续刷免费代理试验，专注等待 U1 G5 运营节点（2026-12-24 演练 → 12-31 前登记 `g5_settlement_commit` → 2027-01-05 核对 `data-sync` → 2027-01-07/08 第一阶段正式结算）。
