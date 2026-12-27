# 0058 解锁前向裁决（方案 A + 预锁窗口与单次锁）、冻结 G6 双时钟长度与全球性开源工具原则

- 状态：已接受
- 日期：2026-12-24
- 提出：Antigravity（基于纯合成噪声 2,000 轮校准，所有者 2026-12-24 拍板；合并即批准）

## 背景

1. **前向裁决长期封锁且历史高门槛对单次前向检验过于严苛**：[决策 0030](0030-h0009-waits-for-the-model.md) 第 5 条指出，默认 `t_hac ≥ 3.0` 主要为弥补历史回测中不可见的大量尝试；严格预先登记、从未偷看过的前向检验（`segment = "forward"`）主要应为“一共做了几次前向检验”付费。[决策 0039](0039-verdict-hardening-and-lrr-guard.md)、[决策 0043](0043-gate-e-execution-and-replay-verification.md) 与 [决策 0047](0047-g4-accepted.md) 因此保持 `segment = "forward"` 封锁，等待独立的纯噪声校准决策。
2. **纯合成噪声标定结果（2026-12-24，零第三方行情数据、零消耗试验次数）**：直接调用生产函数 `sqp.research.calibration.evaluate_return_series`、`effective_trials_from_corr` 与 `sqp.research.engine.ewc_long_run_ratio`，在 6 种纯噪声体制（`gaussian`、`fat_tail_t4`、`ar1_pos`、`fat_tail_ar1`、`lag2_ar_050`、`slow_drift_050`）下完成 Part A1（30 格 × 2,000 轮）、Part A2（13 格 × 2,000 轮）、Part A3（3 格 × 2,000 轮）、Part B（62 格 × 1,000 轮）与 Part C（16 格 × 1,000 轮）仿真（`mc_draws=1000` 与 `4000` 在复核格 `u2_2y, slow_drift_050, M=3, rho=0.5` 上 `mean_neff` 与命中数 100% 一致；全部 `0` 个 NaN/Inf）。关键数字如下：
   - **单一 `EWC(12)` + `t ≥ 2.00` 会突破 5% 红线**：在 `u2_1y (n=252)` 慢变飘移下误报率达 `5.70%`（威尔逊 95% 上界 `6.80%`），`u2_2y (n=504)` 为 `5.35%`（上界 `6.42%`），`u1_1y_daily (n=365)` 为 `4.55%`（上界 `5.55%`），周频 `u1_1y_weekly (n=52)` 在 `lag2_ar_050` 下达 `7.25%`（上界 `8.47%`）。
   - **增加低频保险丝 `EWC(ν=6)` 取 `max(Bartlett, EWC(12), EWC(6))` 后，`M=1`、`t ≥ 2.20` 全网格严守 `< 5%`**：
     - `u2_1y (n=252)` 最坏误报 `3.15%`（95% 上界 `4.01%`）；`u2_2y (n=504)` 最坏 `3.00%`（上界 `3.84%`）；
     - `u1_1y_daily (n=365)` 最坏 `3.05%`（上界 `3.90%`）；`u1_1y_weekly (n=52)` 最坏 `3.70%`（上界 `4.62%`，而单 `EWC(12)` 为 `5.40%` / 上界 `6.48%` 超标）。
   - **多前向试验自动升档严守 `< 5%`**：`M=3`（`rho=0.5`, `slow_drift_050`）在 `t=2.20` 仍贴线（`u2_1y` 上界 `5.12%`、`u2_2y` 上界 `4.95%`）；升至 `t ≥ 2.85` 后最坏误报降至 `u2_1y: 1.90%`（上界 `2.60%`）、`u2_2y: 2.40%`（上界 `3.17%`）；`M=5`（`rho=0.5`, `mean_neff=3.74`）在 `t ≥ 3.00` 下最坏误报降至 `2.60%`（上界 `3.39%`）。
   - **中途偷看显著放大误报**：在 `u2_2y` 上每季度偷看一次（`q4`）或每两月偷看一次（`bi10`），`slow_drift_050` + `EWC(6)` + `t=2.20` 的误报率从 `2.70%`（上界 `3.51%`）飙升至 `7.30%`（上界 `8.52%`）与 `9.25%`（上界 `10.60%`，膨胀 `3.4×`）；`ar1_pos` 下膨胀达 `4.6×`。
   - **检出把握对比**：在 `u2_2y`、`M=1`、`gaussian SR=1.5` 下，`EWC(6,12) @ t=2.20` 的检出把握为 `38.1%`（历史对照 `t=2.85`、10–11 次试验仅 `9.7%`，不改方差公式的 `EWC(12) @ t=2.50` 为 `29.7%`）。
3. **G6 模拟盘时长与统计职能定位**：`T=63` 个 NYSE 交易日（约 3 个月）在数学上远不足以用收益显著性证明“策略能赚钱”，它应承担**工程与对账零故障、实测成本/滑点在预算内、以及收益未显著跌穿零线（不对称下行否决）**三层把关。`u2_3m (63d)` 在 `t_hac(0) <= -1.645` 下对健康 `SR=1.0` 策略的误杀仅 `1.5%`（`gaussian`）/ `2.8%`（`fat_tail_ar1`）；滑点波动 `σ=2 bps` 时 `K=6` 次完整调仓的 95% 半宽已收窄至 `±1.600 bps`，U1 场景 `σ=5 bps` 时 `K=26` 次收窄至 `±1.922 bps`。
4. **开源工具的全球性司法辖区中立边界**：[合规](../compliance.md) 开头已明确“本系统面向国际通用，不写死任何一个国家的规则”。[决策 0046](0046-u1-delisting-risk-control-and-g5-spread-measurement.md) 第 6 条因单一国家（马来西亚）对 Binance 的零售监管状态而暂停一切面向 Binance 的 G6/G7 工程，这与本系统作为**全球通用、公开数据、零真钱开源研究与模拟工具**的定位不一致；所有者 2026-12-24 明确拍板仅取代决策 0046 第 6 条，同时维持“G7 前绝不写下单代码、实盘前按实际居住地完成合规六项核对”的硬红线不变。

## 选项

| 选项 | 做法 | 代价 |
|---|---|---|
| A（采纳） | 解锁 `forward` 并采用双下限 `max(Bartlett, EWC(12), EWC(6))` + `M=1 → 2.20`、`M=2..3 → 2.85`、`M≥4 → 3.00` 自动升档 + 事前预锁起止日与单次不可逆锁 + 冻结 G6 双时钟长度 + 仅取代决策 0046 第 6 条 | 需改动冻结文件 `config/protocol.toml` 并给 `calibration.py` 增加可选低频参数（默认空，历史分段零变化） |
| B | 沿用 `EWC(12)` 零改方差公式，`M=1` 设为 `t ≥ 2.50` | 2 年窗口检出把握比方案 A 低约 `8.4` 个百分点（`29.7%` vs `38.1%`） |
| C | 继续封锁 `segment = "forward"` 或维持 `t ≥ 3.0` | 单模型前向检验需多等约 40%–70% 的自然时间，无法合理落地决策 0030 第 5 条 |

直接将 `t_fwd` 降到 `2.00` 而不加 `EWC(6)` 或允许提前毕业的方案因误报率突破 5% 红线（最高达 `8.47%`–`14.49%`）而被排除。

## 决定

本 PR 按规则 5 明确列出修改的冻结文件：`config/protocol.toml`（仅此一份冻结文件；不改 `STAGE`、`config/governance.toml`、`registry/universes/`、`registry/ledger/`、`registry/hypotheses/`、`.github/workflows/` 或任何已合并决策正文）。

1. **解锁 `segment = "forward"` 前向裁决（方案 A + 预锁窗口 + 单次不可逆锁）**：
   - 将 `config/protocol.toml` 的 `[admission].forward_verdict_remains_closed_pending_calibration` 设为 `false`（该开关由 `verdict.load_protocol_spec` 实时读取，并在 `run.run_trial` 与 `verdict.adjudicate_protocol` 双向强制生效；改回 `true` 即刻关闭前向裁决），并新增 `[forward]` 与 `[forward.precommitted_clocks.H-0009]` 节。
   - **双低频方差下限**：前向裁决统一在 `calibration.evaluate_return_series` 中传 `extra_ewc_nus = (6,)`，使 `t_stat_hac` 与 `dsr_hac` 同时采用 `effective_lrr = max(LRR_Bartlett, LRR_EWC(12), LRR_EWC(6))`；历史 `confirmation` 与 `vault` 分段默认 `extra_ewc_nus = ()`，逐比特保持不变。
   - **分档自动升档（不可靠高相关压低）**：令 `forward_effective_trials = n_eff_mc + n_missing_eff`、`tier_trials = max(ledger_segment_trials, forward_effective_trials)`；`tier_trials <= 1` 用 `t ≥ 2.20`、`2..3` 自动升至 `t ≥ 2.85`、`≥ 4` 自动升至 `t ≥ 3.00`。同时仍保留 `DSR_HAC >= 0.95`、去掉最好 2 期累计收益为正、`≥ 3/4` 子时期为正、`2×` 成本为正、参数扰动不变号与 `PBO` 门禁。
   - **跨代历史试验透明留痕、异窗独立核算与同窗跨试验 CSCV PBO 自动实算**：
     - 前向数据严格位于历史数据与 `burned_through` 之后，前代历史试验未见过前向段；故 `count_inherited_historical_trials = false`，前向 `DSR_HAC` 仅计同宇宙 `forward` 分段试验（包含失败与缺序列试验），但 `inherited_trials` 仍如实写入 `verdict.json` 供规则 8 审计。
     - 若同宇宙存在另一条起止日期或评估频率不同的前向试验（`return_dates_sha256` 不同或期数不同），或存在尚未完成/已失败的跨卡同伴试验，保守按相互独立 100% 计入 `missing_series_trials`、`forward_tier_trials`、`effective_trials_total` 与 `DSR_HAC`，绝不按数组下标硬算相关系数；同时因缺乏同轴可比序列无法构造 CSCV 矩阵，**全部分段（含 `confirmation`、`vault` 与 `forward`）的 B2 必填 `pbo` 条件统一收口为仅在存在同轴可比同伴（`len(peer_return_series) > 0`）或本卡多臂未交齐（`intra_card_missing > 0`）时强制要求**（跨卡失败、并发未完结、异频 `different_len` 或异窗同伴均不阻断单臂 `pbo = None`，其多重检验惩罚由 `DSR_HAC` 与升档完整承担）。
     - 若同宇宙同分段存在同窗口同长 `cross_peers` 且样本长度 `n >= 16`，`run.py` 在隔离沙箱执行后自动用 `calibration.compute_pbo_cscv([returns, *cross_peers, *intra_card_peer_returns]).pbo` 计算运行器侧 PBO 下限，取 `max(自报, 运行器实算)` 写入 `returns.json` 并传入 `adjudicate_protocol`，进程外重放 `replay.py` 同步校验 `pbo >= runner_cross_pbo - 1e-12`（彻底封死同窗单臂烧锁与自报偏低 PBO 漏洞）。
   - **预锁窗口、防未来数据泄漏、静态预检兜底与反偷看硬闸**：前向假说卡 `[registration]` 必须冻结 `planned_forward_start_date` 与 `planned_forward_end_date`（所有非退役且 `segments` 含 `"forward"` 的假说卡在 `sqp check` 静态阶段即强制核验，防止合并后被规则 7 永久锁死）：
     - `planned_forward_start_date >= universe.segments.forward.start`；若该族位于 `families_burned` 或 `vault_burned`，还须严格 `> exposure.burned_through`；
     - 默认须 `registered_at <= planned_forward_start_date`（严禁事后挑起点）；仅冻结白名单 `[forward.precommitted_clocks]` 中精确匹配的预承诺时钟可填入 `precommitted_clock_decision`，且每条白名单必须同时冻结注册截止日 `max_registered_at`（当前仅 `H-0009`: `decision_id = "0030"`, `start_date = 2026-12-01`, `max_registered_at = 2027-02-28`，在 G5 第二阶段最终结算落地后即须注册，保留至少 9 个月完全未观测的未来窗口），校验时强制 `registered_at <= max_registered_at` 且 `registered_at < planned_forward_end_date`（封堵长期观望后事后挑终点的可选停止后门）；
     - 最短窗口覆盖不少于 1 年（日历检查始终强制 `≥ 252` 个 NYSE 交易日或 `≥ 365` 个加密 UTC 自然日，周频 `≥ 52` 周、月频 `≥ 52` 个自然月即约 4 年 4 个月，避免 `EWC(12)` 退化）；`[registration].planned_evaluation_frequency`（`"daily"` / `"weekly"` / `"monthly"`）**不填默认视为 `"daily"`，且裁决时研究实际评估频率必须与之精确一致**（因此周频或月频前向假说必须在注册时显式填写，在 `sqp check`、`trials` 与 `run.py` 前置阶段即按对应频率验足最短窗长，杜绝月频短窗口在写锁后才失败）；
     - 门禁 E1 按 `[planned_forward_start_date, planned_forward_end_date]` 精确逐日/逐期核对日历（零缺口、零删日、零提前截断）；
     - 运行器在写入 `started.json` 与任何不可逆单次锁（`ledger/confirmations/`、`ledger/forwards/`）之前，统一调用 `verdict.preflight_adjudication_static` 对规程、假说卡门槛、宇宙暴露、历史继承账本、前向窗口/频率与既有存储账本同伴文档做全量运行前静态预检，并强制 `today_utc > planned_forward_end_date`（禁止提前毕业，任一静态失败绝不烧锁）；随后为标准前向 `PointInTime` 强制绑定 `max_knowable_time = (planned_forward_end_date + 1d) 00:00:00 UTC`（与有界段上界及当日 23:00–24:00 UTC K 线的 `knowable_time` 精确对齐，允许正常读取历史回望窗与 `planned_forward_end_date` 当日收盘，但从次日 `00:00:01Z` 起一律拒绝并记入 `refusals.jsonl`，杜绝运行晚于终点日时读取窗口后未来数据）；
     - `trials.jsonl` 与运行器原子写入 `ledger/forwards/<universe>/<H>.json` 双重确保每个假说只做一次前向检验；
     - 仅纯前向假说卡（`registration.segments == ["forward"]` 且已提供完整起止窗口）允许把 `[thresholds].t_stat` 写在 `[2.20, 2.85)`；凡含 `confirmation` 或 `vault` 的假说卡仍维持 `3.00` / `2.85 + mechanism_exception`。

2. **冻结 G6 模拟盘双时钟最短长度与三层通关口径（`config/protocol.toml [paper_trading]`）**：
   - U2（美股 ETF）：`u2_min_trading_days = 63` 且 `u2_min_rebalance_cycles = 6`；
   - U1（加密永续）：`u1_min_calendar_days = 180` 且 `u1_min_rebalance_cycles = 26`；
   - 三层门禁：① 工程、风控与对账零未修复故障；② 实测成交滑点均值加 95% 置信上界不超出模型成本预算（`require_slippage_ci95_within_budget = true`）；③ 不对称非崩溃否决（`t_hac(0) <= -1.645` 硬失败、`-1.645 < t_hac(0) <= -1.28` 警戒延长、触发 `3.5σ` 硬回撤熔断硬失败）。

3. **仅取代决策 0046 第 6 条，确立全球性司法辖区中立开源工具原则**：
   - 自本决策合并起，[决策 0046](0046-u1-delisting-risk-control-and-g5-spread-measurement.md) 的**第 1–5 条全部继续有效**（`T-0008` 不重跑、每日退市/低量提前清仓风控、交割单独记账、冻结 `T-0006` 前向对照口径、东京区公开只读盘口实测与零绕过地区限制）；**仅第 6 条**被本条取代。
   - `self-quant-pro` 是面向全球、司法辖区中立的开源量化研究与模拟工具：基于公开行情、不涉及账户密钥与真实资金的通用 G6 模拟盘基础设施，不因任一单一国家的零售监管状态而暂停开发。
   - **硬红线 100% 维持不变**：规则 1（`STAGE` 到达 `G7` 之前严禁编写任何下单/撤单/交易签名代码；任何阶段严禁提币与资金划转代码）与 [合规](../compliance.md) 第 2 节（任何使用者在进入 G7 实盘真钱前，必须按本人当时的实际居住地与所用交易场所逐项完成全部 6 项核对并另立决策批准）继续严格执行。

## 后果

- `src/sqp/research/calendar.py` 新增共享纯函数 `parse_precommitted_clocks`（强制含 `max_registered_at`）、`parse_planned_evaluation_frequency` 与 `validate_forward_window`，供 `checks/registry.py`、`trials.py`、`run.py`、`replay.py` 与 `verdict.py` 同源校验。
- `src/sqp/research/calibration.py` 新增向后兼容参数 `extra_ewc_nus: Sequence[int] = ()` 与输出字段 `ewc_short_long_run_ratio`；历史分段裁决零变化。
- 进程外重放 `sqp.research.replay` 完整支持 `forward` 分段逐字节一致核验（含 `planned_forward_start_date` 对应的第 0 期无风险利率锚点、异窗独立计数及同窗跨试验 CSCV PBO 下限复核），且 `forward` 缺 `candidate_dates_sha256` 严格失败即停。
- 对正在进行的 G5 东京影子运行（`815d69da1dc2b44c4c46f7cd02e6dfdf9fc81c40`）与已登记的唯一结算提交号（`5b096e3758682eec22621e642474e80f69dc6fd3`）零影响；`STAGE` 维持 `G5`。
- 后续若需为其他预承诺假说添加历史起点豁免、或拟在 G6 模拟盘下调整成本预算/最短时钟，均须另立纯噪声/实证校准决策修订 `config/protocol.toml`。
