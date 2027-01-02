# 0060 阶段 0：修复组合引擎两项真实缺陷、补齐现代横截面组合风控与成本模块，并将存储上限放宽至 20 GB

- 状态：已接受
- 日期：2026-12-30
- 提出：Antigravity（落实所有者于 2026-12-30 批准的第一性原理重塑蓝图阶段 0；合并即批准）

## 背景

2026-12-30 完成的全仓源码与实跑审计在现行组合研究引擎、成本模型与存储配置中确认了四项直接压抑系统盈利能力、风控精度与多策略扩展性的结构性瓶颈，且均可在不新增现金支出、不引入任何新第三方依赖、不干扰运行中 G5 东京区影子作业（`815d69da1dc2b44c4c46f7cd02e6dfdf9fc81c40`）的前提下立即修复：

1. **组合波动率目标自激反馈缺陷（`src/sqp/research/model.py`）**：`combine_sleeves` 在更新组合实现波动率跟踪器 `p_var_num` 时，错误使用了已经乘过 `vol_scale` 的 `unscaled_target`，而非缩放前的单位风险预算权重 `unit_weights`。当目标波动为 `12%`、槽位波动为 `24%` 时，组合实现波动收敛至错误不动点 $\sqrt{0.12 \times 0.24} \approx 16.97\%$（超冲 `+41.4%`），会在高波动行情中突破回撤红线。
2. **跨日历混合周末强平缺陷与闲置风控模块（`src/sqp/research/model.py`、`src/sqp/research/costs.py`）**：
   - `combine_sleeves` 按各槽位日期并集构建时间轴，但凡某槽位在当日缺席即直接抹零清仓。将 365 天加密槽位（U1）与 252 天美股/ETF 槽位（U2）合仓时，每逢周末与美股休市日都会把 U2 仓位强平为 `0`、下一交易日重新买回，凭空产生约 `48.5×` 年化幽灵换手。
   - 已实现的相关性函数 `gates.ewma_correlation` 在组合层处于 0 调用状态（`combine_sleeves` 仅做对角逆波动配权，无法抑制高度相关策略抱团）；同时第一层组合回撤熔断仅支持单一滞后阈值（默认 `3.5 × target_annual_vol = 42%`），缺少更早介入的前置阶梯降风险能力。
   - `costs.py` 尚缺爱尔兰注册累积型 UCITS ETF 的 LSE 阶梯百分比佣金与股息/短债分税率口径、加密生息抵押品可选口径，以及同时为异构槽位（如 U1 永续 + U2 UCITS）定价的混合成本路由。
3. **横截面研究引擎缺少现代小资金组合构造与强平压力检验纯函数（`src/sqp/research/engine.py`）**：现有 `quantile_weights` 仅支持截断等权五分组，缺乏滞后排名缓冲带（减少无谓换手）、逆 EWMA 波动配权、严格因果滚动 BTC 贝塔中性化与逐小时高/低价维持保证金强平压力检查，制约了小资金（`$1,000–$10,000`）向多策略、低摩擦、可控杠杆演进。
4. **私有存储桶容量护栏偏紧（`config/storage.toml`）**：现行 `max_bucket_bytes = 4_500_000_000`（`4.5 GB`，决策 0018）仅预留永久免费额度上限；当前已占用约 `3.4 GB`，仅余约 `1.1 GB`，难以容纳后续多所公开行情录制、抽样盘口/逐笔挂单实证以及跨宇宙基础数据集。按 2026-11 核实的 `us-central1` 标准存储单价 `$0.020/GB/月`（[成本护栏](../cost-guardrails.md)），即使占满 `20 GB`，超出 5 GB 免费线部分费用仅约 `15 × $0.020 = $0.30/月`，完全覆盖在既有的每月 `$10` 谷歌云赠金内（零自掏腰包）。

## 选项

| 选项 | 做法 | 代价 |
|---|---|---|
| A（采纳） | 作为叠加在 PR #65 之上的独立阶段 0 PR，将 `config/storage.toml` 存储上限放宽至 `20 GB`；同步修复 `model.py` 两项实锤缺陷并向后兼容地接入 `ewma_correlation`、前置阶梯回撤熔断与纯标准库零 I/O 冻结日历判定；在 `costs.py` 补齐爱尔兰 UCITS、加密生息抵押品与异构混合成本路由；在 `engine.py` 新增四项纯确定性横截面组合与逐小时强平压测函数；全程不改动 `STAGE`、`config/protocol.toml`、`src/sqp/shadow/` 与任何工作流 | 变更集中在研究底层库与一项冻结上限；所有新增配置均保持严格向后兼容默认值（仅修复波动率反馈 Bug 属于数学纠偏） |
| B | 等 2027-02 G5 全部结算后再动研究引擎与存储上限 | 白白浪费 G5 静默窗口，且无法在 `2027-02-28` 前完成阶段 1 挂单实证与多策略合包评估 |
| C | 本 PR 同时改动 `config/protocol.toml` 放开杠杆上限并修改 `src/sqp/shadow/u1_h0009.py` | 违反“多策略实证达标后再升杠杆”的纪律，且不必要地触碰 G5 影子模块 |

## 决定

本 PR 唯一改动的冻结文件为 `config/storage.toml`（不修改 `STAGE`、`config/protocol.toml`、`config/governance.toml`、`config/u2_slots.toml`、`registry/*`、`.github/workflows/*`、`src/sqp/shadow/*` 或已合并决策 `0001..0059`；不新增任何第三方依赖）：

1. **放宽存储桶字节上限（`config/storage.toml`）**：
   - 将 `[limits].max_bucket_bytes` 从 `4_500_000_000`（`4.5 GB`）上调至 `20_000_000_000`（`20 GB`）。
   - 维持原有硬停止下载机制与 [成本护栏](../cost-guardrails.md) 月度 `$10` 赠金封顶（20 GB 满载存储月费上限约 `$0.30`，仍零自掏腰包）。
2. **共享零 I/O 冻结交易日历核（`src/sqp/research/_calendars.py`、`src/sqp/research/calendar.py`）**：
   - 将纯标准库的交易日历判定函数（`ALLOWED_CALENDAR_IDS`、`NYSE_EXTRAORDINARY_CLOSURES`、`nyse_holidays`、`is_trading_day`、`canonical_periods_per_year`、`infer_frequency`、`expected_segment_dates`、`previous_period_end_date`）抽至纯标准库无 I/O 模块 `src/sqp/research/_calendars.py`，由 `calendar.py` 原样对外导出（零破坏性变更），使纯数学模块 `model.py` 无需引入 `polars`/`Store` 即可共享单一权威日历定义。
3. **修复 `src/sqp/research/model.py` 两项实锤缺陷并升级组合层（全部保持严格因果与 B3/B4 资本不变性）**：
   - **修复 Bug #1（波动率反馈环）**：组合实现波动率跟踪器 `p_var_num` 改由缩放前的 `unit_weights` 贡献 `unit_contrib` 驱动，彻底消除目标波动超冲，并按各槽位自身日历修正跨日历单槽年化波动率缩放（避免 252 日槽位在 365 日时间轴下被 $\sqrt{365/252}$ 虚增波动）。
   - **修复 Bug #2（跨日历休市持仓）**：`SleeveSeries`（及 `TsmomSleeveResult.to_sleeve_series`）新增可选字段 `calendar_id: str | None = None`（纳入 `_hash_sleeve_series` 指纹）与 `cost_model_key: str | None = None`（透传至 `TradeLeg`）。当 `calendar_id` 非空且某日为确定性市场休市日（`not is_trading_day(calendar_id, dt)` 且该槽位已开跑）时，**严格因果地冻结既有漂移权重不动（0 交易腿、0 收益、延续上次已知槽内投资比例与股息率、不诱发其他开市槽位周末来回换手）**；若在正常交易日缺席仍强制清仓。`calendar_id=None` 保持完全兼容旧行为。
   - **接入 `gates.ewma_correlation`**：`UnifiedModelConfig` 新增 `risk_budgeting_method`（默认 `"inverse_ewma_vol"`，可选 `"corr_penalized_inverse_vol"`）、`ewma_corr_half_life = 40.0`、`min_corr_periods = 20`，均纳入 `UnifiedRunSettings.skill_basis_key()`。在 `"corr_penalized_inverse_vol"` 模式下，基于共同交易日严格滞后至 `t-1` 的 `gates.ewma_correlation` 按克隆不变因子 $1 + \sum_{j \neq i} \max(0, \rho_{ij})$ 对高相关抱团槽位降权，并用因果协方差估计预热期 `ex_ante_vol`。
   - **前置阶梯回撤熔断**：`UnifiedModelConfig` 新增可选 `drawdown_tiers: tuple[tuple[float, float], ...] = ()`（严格递增回撤门槛配严格递减风险缩放系数，例如 `((0.15, 0.70), (0.22, 0.40))`，纳入 `skill_basis_key()`），严格基于 `t-1` 统计口径权益触发、单向升档并在升档当日绕过不交易带立即减仓、回到历史新高后复位；空元组保持原有 `hard_drawdown_cap_sigma` 逻辑不变。
4. **扩展 `src/sqp/research/costs.py` 支持爱尔兰 UCITS、生息抵押、异构成本路由与配置指纹（闭合第 53/54/55 轮 P66-06 / P66-07 / P66-09）**：
   - `EtfCostModel` 新增可选 `commission_bps = 0.0`、`idle_cash_tax_rate: float | None = None`、`min_commission_native: float | None = None`、`max_commission_native: float | None = None`、`pass_through_min_fee_native = 0.0`、`clearing_fee_per_trade_native = 0.0`、`settlement_currency = "USD"`、`settlement_to_usd_rate: float | None = None`、`external_fee_currency = "USD"`、`external_fee_to_usd_rate: float | None = None`、`external_fee_schedule_as_of = ""` 与 `fx_as_of = ""`（`max_commission_pct` 维持美股默认 `0.01`，零改动现有美国 ETF 行为），并新增工厂方法 `EtfCostModel.ibkr_lse_ireland_ucits(...)`：按 2027-01-02 实时复核的 IBKR UK 官方费率页（`commissions-stocks.php` 与 `LSEstkfees.php`）精确建模 UK Tiered 首档（Tier I `5 bps`，不含月度累计成交额降档折扣）券商佣金的币种专属原生每单上下限（`USD`: 最低 `1.70` / 最高 `39.00`；`GBP`: 最低 `1.00` / 最高 `None` 无上限；`EUR`: 最低 `1.25` / 最高 `29.00`；`max_commission_pct=None`，不再套用美股 `1%` 上限）再折算 USD，并严格隔离叠加 ETF 交易所费用 `max(trade_value_gbp × 0.000045, GBP 0.10) × gbp_to_usd_rate` 与每条模型 `TradeLeg` 固定清算费 `GBP 0.06 × gbp_to_usd_rate`；**所有内部成本输出严格统一为 USD**，严禁硬编码汇率常数或静默 `1.0`，缺失或非法 FX 与非法上下限一律 fail-closed，美股默认 `15%` 美爱协定股息税、爱尔兰短债 ETF 默认 `0%` 闲置现金税。
   - `CryptoCostModel` 新增可选生息抵押字段 `collateral_yield_fraction = 0.0`、`collateral_yield_spread_annual = 0.0050`（默认 `0.0` 与旧行为逐比特一致）。
   - `TradeLeg` 新增可选 `cost_model_key: str | None = None`（文档明示按条计费属模型粒度，不等同券商拆单逐笔账单），新增 `MixedCostModel` 按腿路由异构成本模型（零重复扣费），并为三类成本模型增加含 `output_currency="USD"`、币种上下限与 FX 元数据的确定性 `config_sha256()` 及写入 `CapacityCurve.cost_model_sha256`。
5. **在 `src/sqp/research/engine.py` 新增四项纯确定性横截面组合与风控函数（天然受研究边界白名单覆盖，并闭合第 52/53/54 轮 P66-01..P66-05 / P66-08）**：
   - `ewma_volatility_table`：严格因果滞后单合约 EWMA 年化波动率表（底层 `_clean_close_bars` 严格拒收非法/无时区/非正/重复冲突 close）；
   - `rank_buffer_weights`：支持滞后进/出排名缓冲带（`enter_frac <= exit_frac`）、小资金单侧最大持仓数上限（`max_names_per_side`）、逆波动率配权与单腿权重上限的严格因果美元中性权重构造；
   - `beta_neutralize_weights`（闭合 P66-02 / P66-03 / P66-05）：前置逐日强检多空美元中性与合法输入；收益携带精确 `(start_knowable_time, end_knowable_time)` 区间键且仅允许起止完全一致的同区间配对（缺 bar 产生的跨期收益绝不与单期基准收益错配），重复冲突 close 显式拒收，有效配对少于 `min_bars` 或方差为零默认 `[insufficient_beta_samples]` fail-closed（绝不静默回退 `beta=1.0`）；所有分支统一校验保号、精确多空总敞口、`max_single_weight` 与 `|net_beta| <= beta_tol`，不可行/超限/触及边界一律带诊断标签拒收；
   - `hourly_liquidation_stress`（输出 `LiquidationStressResult`，闭合 P66-01 / P66-04 / P66-08）：调用 `prices_at(..., strict=True)` 前先经统一验证函数 `_validate_and_dedup_ohlc_bars` 校验所有活跃持仓标的的入场 `t_start`、入场前回退参考 bar、持仓期 `(t_start, t_end]` 与出场 `t_end` 的全部 OHLC（含可选 `open`）合法性与重复冲突（完全相同重复行按顺序无关确定性去重，任意字段冲突即抛 `[conflicting_duplicate_bar]` 标明标的、时间与冲突字段）；要求每个活跃持仓区间 `(t_k, t_{k+1}]` 严格对齐 `bar_interval`（默认 1h）UTC 网格边界（非整点首/尾未覆盖残段抛 `[unaligned_interval]`，`max_staleness` 绝不豁免 OHLC 缺口或冲突），在完整覆盖数据上执行最坏同向插针与可选闪崩跳空维持保证金安全垫检验。

## 后果

- 东京区 G5 影子作业（`815d69da1dc2b44c4c46f7cd02e6dfdf9fc81c40`）、已登记 G5 结算提交号（`5b096e3758682eec22621e642474e80f69dc6fd3`）、`STAGE = G5` 与 `config/protocol.toml` 全部保持 100% 零改动。
- 阶段 1 紧接着即可在不新增任何研究边界例外的前提下，直接调用 `engine.py` 新纯函数与 `model.py`/`costs.py` 升级能力开展挂单逆向选择实证与 3 条现成免费数据新信号的探索集验证。
- 未来若在阶段 2 实证达标后需要调整 `config/protocol.toml` 中的组合杠杆上限或并行化 G5/G6 时钟，仍须另立独立决策记录审批。
