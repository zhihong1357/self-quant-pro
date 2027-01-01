# 交接记录

每次会话结束时更新这一页：最新的写在最上面，旧的往下推。只写下一个会话需要知道的事。

## 2027-01-02（PR #66，决策 0060，基于 `main@254e03d`：阶段 0 组合引擎修复 + 闭合第 52–55 轮全部独立复审 P66-01..P66-09 + 存储上限放宽至 20 GB）· Antigravity · 零触碰 `STAGE`/`config/protocol.toml`/东京区 `815d69d`/G5 结算提交 `5b096e3`

**进展**
- **PR #65（决策 0059）已获独立复审通过并由所有者以 merge commit 合并进 `main`（`254e03d6ab84dd87de40161feb3c74844dc41399`）**；本 PR #66 分支 `antigravity/pr66-stage0-engine-fixes-and-storage` 已无冲突 merge 同步 `origin/main`（`f64d756`），基分支已指向 `main`（唯一修改的冻结文件仍仅为 `config/storage.toml`，零新增第三方依赖，零改动 `STAGE`/`config/protocol.toml`/`.github/workflows/`/`registry/`/`src/sqp/shadow/`/已合并决策 `0001..0059`）。
- **本 PR 落地阶段 0 全部工程交付，并依次闭合第 52 轮（`P66-01`–`P66-03`）、第 53 轮（`P66-04`–`P66-06`）、第 54 轮（`P66-07`–`P66-08`）与第 55 轮（`P66-09`）全部独立复审项**：
  1. **私有存储桶容量上限放宽（`config/storage.toml`）**：`[limits].max_bucket_bytes` 由 `4_500_000_000`（`4.5 GB`）上调至 `20_000_000_000`（`20 GB`，超 5 GB 免费线部分满载月费约 `$0.30`，完全覆盖于现有每月 `$10` 谷歌云赠金，自掏腰包 `$0`）。
  2. **零 I/O 共享冻结交易日历核（`src/sqp/research/_calendars.py`、`src/sqp/research/calendar.py`）**：将纯标准库交易日历判定函数（含 NYSE 节假日与历史特殊休市表）抽至零 I/O 模块 `_calendars.py` 并由 `calendar.py` 原样对外导出，供纯数学模块 `model.py` 单一权威复用，零引入 `polars`/`Store`。
  3. **修复 `src/sqp/research/model.py` 两项现场复现缺陷并接线高阶风控（100% 保持严格因果与 B3/B4 资本不变性）**：
     - **修 Bug #1（波动率反馈环）**：`combine_sleeves` 改用缩放前的 `unit_weights` 贡献 `unit_contrib` 更新组合实现波动率跟踪器 `p_var_num`，并按各槽位日历正确年化单槽波动率；
     - **修 Bug #2（跨日历周末强平）**：`SleeveSeries` 与 `TsmomSleeveResult.to_sleeve_series` 新增可选 `calendar_id`（纳入 `_hash_sleeve_series`）与 `cost_model_key`（透传至 `TradeLeg`）。确定性市场休市日严格因果地冻结既有漂移权重，正常交易日缺席仍强制退市清仓；
     - **接线 `gates.ewma_correlation` 与前置阶梯回撤熔断**：`UnifiedModelConfig` 新增 `risk_budgeting_method`、`ewma_corr_half_life`、`min_corr_periods` 与 `drawdown_tiers`（全部纳入 `UnifiedRunSettings.skill_basis_key()`）。
  4. **扩展 `src/sqp/research/costs.py` 成本模型（闭合第 53/54/55 轮 P66-06 / P66-07 / P66-09，全部旧模型向后兼容）**：
     - `EtfCostModel.ibkr_lse_ireland_ucits(...)` 按 2027-01-02 实时复核的 IBKR UK 官方费率页（`commissions-stocks.php` + `LSEstkfees.php`）完整建模：UK Tiered 首档 `5 bps` 券商佣金（仅覆盖首档费率，不含月度累计降档）及币种专属原生每单上下限（`USD` `1.70` / `39.00`、`GBP` `1.00` / `None` 无上限、`EUR` `1.25` / `29.00`，`max_commission_pct=None` 不再套用美股 `1%` 上限）再折算 USD，严格隔离叠加 ETF 交易所费用 `max(trade_value_gbp × 0.000045, GBP 0.10) × gbp_to_usd_rate` 与固定清算费 `GBP 0.06 × gbp_to_usd_rate`；**所有成本接口返回严格统一为 USD**，全面移除硬编码汇率常数，缺失或非法 FX 与非法上下限一律 fail-closed，美股 `15%` 股息税、爱尔兰短债 ETF `0%` 闲置税；
     - `CryptoCostModel` 新增可选生息抵押品口径；`TradeLeg` 新增 `cost_model_key`（文档明示按条计费属模型粒度）并新增 `MixedCostModel` 异构路由（零重复扣费）；三类成本模型均提供含 `output_currency="USD"`、币种上下限与 FX 元数据的确定性 `config_sha256()` 并写入 `CapacityCurve.cost_model_sha256`。
  5. **扩展 `src/sqp/research/engine.py` 现代横截面组合与风控纯函数（闭合第 52/53/54 轮 P66-01..P66-05 / P66-08）**：
     - `_clean_close_bars` / `ewma_volatility_table` / `rank_buffer_weights`：严格拒收缺失/无时区/非正/非有限/重复冲突 close；`prices_at` 新增可选 `strict=True` fail-closed 入口（默认 `False` 兼容旧调用）；
     - `beta_neutralize_weights`（闭合 P66-02 / P66-03 / P66-05）：前置逐日强检多空美元中性；close-to-close 收益携带精确 `(start_knowable_time, end_knowable_time)` 区间键，仅允许起止完全一致的同区间配对（缺 bar 跨期收益绝不与单期 BTC 错配），有效配对少于 `min_bars` 或方差为零默认抛 `[insufficient_beta_samples]`；所有分支统一执行保号、精确多空总敞口、`max_single_weight` 与 `|net_beta| <= beta_tol` 后置校验；
     - `hourly_liquidation_stress`（闭合 P66-01 / P66-04 / P66-08）：调用 `prices_at(..., strict=True)` 之前先由 `_validate_and_dedup_ohlc_bars` 统一验证活跃持仓标的的入场 `t_start`、入场前回退参考 bar、持仓期 `(t_start, t_end]` 与出场 `t_end` 全部 OHLC（含可选 `open`），任意字段冲突报 `[conflicting_duplicate_bar]`（含标的、时间戳与冲突字段），完全相同重复行与行顺序无关地确定性去重；强制每个活跃持仓区间 `(t_k, t_{k+1}]` 严格对齐 `bar_interval` UTC 网格边界（非整点首/尾残段抛 `[unaligned_interval]`，`max_staleness` 绝不豁免 OHLC 缺口或冲突）。
  6. **全套测试回归（`tests/test_unified_model.py`、`tests/test_costs_capacity.py`、`tests/test_engine.py`、`tests/test_research_boundary.py`）**：新增 21 组专项单测与对抗回归（完整覆盖 P66-01 至 P66-09 全部边界，全仓 `705 passed`，零回退）。

**下一步**
- 交独立审查模型按规则 12 对 PR #66 最新提交做第 56 轮复验；签字后由所有者以 **`Create a merge commit`** 合并 PR #66（继续零触碰东京区 `815d69d` 与 G5 结算提交 `5b096e3`）；
- **立即启动阶段 1（抢在 `2027-02-28` 硬死线前）**：
  1. 落地决策 0028 第 8 条挂单成交率与逆向选择实证研究（不消耗试验次数，用抽样 Vision `aggTrades`/`bookDepth` 与东京 BBO 验证挂单降本 ≥ 50%）；
  2. 在 U1 探索集批量验证 3 条现成免费数据信号（S1 `H-0009` 逆波+贝塔中性+缓冲带+小资金浓缩升级版、S2 `um-klines-1h` 主动买盘占比/现货-永续基差/标记价偏离、S3 挂单版 `H-0003` 流动性反转）与 `sqp data inventory --inspect-gen1` 盘点东京 30m OI 和 Deribit 期权链；
  3. **G5 运营日程不变**：2027-01-05 核对月度 `data-sync` 绿勾；2027-01-07/08 跑第一阶段正式结算 `g5-settlement`（`expected_commit=5b096e3758682eec22621e642474e80f69dc6fd3`）；2027-02 初完成 G5 最终结算；**2027-02-20 前拍板 `H-0009` 单测 vs 多策略合包 `M=1` 注册（硬死线 `2027-02-28`）**。

## 2026-12-30（PR #65，决策 0059：闭合第 52 轮独立复审 P65-01/P65-02/P65-03 + 第 47/50/51 轮全部收口 + G6 模拟盘核心引擎）· Antigravity · 零改冻结文件、零触碰东京区 `815d69d` 与 G5 结算提交 `5b096e3`

**进展**
- **PR #64（决策 0058）已获独立复审签字并由所有者以 merge commit 合并进 `main`（`add01ac`）**。
- **本 PR #65（分支 `antigravity/pr65-u2-audit-and-g6-paper-engine`，基于 `main@add01ac`，新增 [决策 0059](decisions/0059-u2-zero-cost-audit-and-g6-paper-engine.md)，零修改任何冻结文件、`STAGE`、`config/`、`.github/workflows/`、`registry/`、`src/sqp/shadow/` 或已合并决策 `0001..0058`，零新增第三方依赖）已完成全部交付并闭合第 50/51/52 轮全部独立复审项**：
  1. **闭合第 52 轮独立复审 P65-01 / P65-02 / P65-03**：
     - **P65-01（`src/sqp/paper/portfolio.py`）**：将期初持仓上一期盯市价（禁止回退到 `avg_entry_prices`）与本期全部必选标的盯市价预检前移至任何状态变更之前，全部成交、现金流与恒等式校验均在临时副本上执行；一旦缺价或触发仓位/对账约束违例即 fail-closed 抛 `ValueError`，保证全部 12 项账户状态 100% 原子不变，补齐行情后可从原 `last_as_of_utc` 无损继续且精确对账（覆盖 `cash_and_holdings` 与 `perp_margin`）；
     - **P65-02（`src/sqp/paper/stops.py`、`src/sqp/paper/store.py`）**：`StopMonitor` 新增 `last_as_of_utc`，在任何内部状态修改前（含已停机后调用）强制 `as_of_utc > last_as_of_utc` 且全量校验标量参数，内部计数与 `_excess_returns` 采用临时副本并在全部检查完成后原子提交；停机后仅接受严格更晚时间戳并返回锁存停机态（零新增样本）；同步在 `store.py` 强制 `as_of_utc` 与交易日 `day` 双层严格递增，避免两层矛盾；
     - **P65-03（`docs/compliance.md`）**：删除由东京服务器位置推导使用资格的表述，将 **Binance Vision 历史归档**、**公开免鉴权只读行情 API（`fapi.binance.com`）** 与 **账户/鉴权交易 API 实盘服务** 明确拆分为三层，显式注明服务器所在地区绝不证明使用者居住地资格或监管许可，列明 2026-12-30 复核的一手官方链接与多实体结构，并将未核清的服务法律实体、独立开发者条款全文与属地边界诚实标为“尚未确认 / 不得据此认定已获授权”。
  2. **闭合第 47 轮 P3-2 合规前置审计 & 第 50 轮 P3（`docs/compliance.md`、`docs/decisions/0059-*.md`）**：
     - **Alpaca Market Data（排除出永久只增桶）**：附完整可复核官方 PDF 链接、版本日期、SHA-256 指纹与页码条文（`Alpaca+-+Market+Data+-+Master+Services+Agreement.pdf` 2026-10-19 版第 20(d)/20(c)/1/2(b)/7(b)/9(i) 条、`TermsAndConditions.pdf` 第 2–3 页及 2016 起点缺口）；仓库不登记不拉取，所有者可清理未使用的 `APCA_API_KEY_ID` / `APCA_API_SECRET_KEY` 仓库密钥；
     - **Sharadar（免费 `tickers` 排除出永久只增桶；补记年付留存条文）**：逐字核读 `sharadar.com/terms` 第 10 条（终止后 30 天内全系统及备份强制删除，仅满年付/12 月付费且未违约享有 `Retained Copy`）与第 4 条（AI 仅限摘录）；
     - **SEC EDGAR `Form N-CEN`（收窄法律表述并按规则 13 暂缓建管）**：按第 50 轮 P3 更正为“SEC 公开数据可免费访问与再使用，具体字段及第三方内容权利须在接入前另核对（申报文件不自动构成 `17 U.S.C. § 105` 政府作品）”；因始于 `2018 Q3`、缺基准指数全称、不含 1933 年法案商品信托且暂无合法 0 美元 ETF 价量源配对，暂不提前写闲置管道。
  3. **提前落地 G6 公开数据零真钱模拟盘核心引擎与 E5 确定性评估器（`src/sqp/paper/`、`src/sqp/cli.py`、`tests/test_paper_engine.py`、`docs/roadmap.md`）**：
     - **`simulator.py`（闭合第 50 轮 P1）**：严格区分开盘即时成交（`fill_time = bar.bar_start`，仅当同时提供开盘 BBO 价与开盘挂单量 `bid_size_base`/`ask_size_base` 时触发，100% 独立于未来 `bar.volume_base` 与收盘价）与整根 K 线区间成交（`fill_time = bar.bar_end`，强制要求整根区间完全落在有效期内 `bar.bar_end <= valid_until`，市价取区间保守价、限价强制严格穿透 `< / >` 且不假定跳空价格改善）；
     - **`portfolio.py`（闭合第 52 轮 P65-01）**：支持 U2 `cash_and_holdings` 与 U1 `perp_margin` 双模式，每期预检期初/期末盯市价、成交时间因果非降序与精确权益守恒恒等式，任何缺价或约束违例原子拒收不污染状态，爆仓后不可逆停机；
     - **`stops.py`（闭合第 50 轮 P2-1/P2-2、第 51 轮 P2-B 与第 52 轮 P65-02）**：事前冻结 `StopConditionsSpec` 与规范 `spec_sha256()`，**强制必选**单侧 Page CUSUM，`StopMonitor` 强检 `as_of_utc` 严格递增并原子提交；`scheduled_rebalance_dates` 按完整自然 ISO 周 / 完整自然月计算周期末交易日，保证滚动窗口严格前缀稳定；
     - **`e5.py`（闭合第 50 轮 P2-1/P2-2 与第 51 轮 P2-A）**：直接读冻结 `config/protocol.toml`（写入 `protocol_sha256`），强制核对每个预定调仓日有且仅有 1 条显式 `scheduled` 记录（`executed` / `no_trade_hold` / `unfilled`），漏记即判 Layer 1 失败；双时钟与 Layer 2 预定滑点共用唯一“已完成 `executed` 预定周期”口径；
     - **`store.py` & `cli.py`**：`Store.put` 只增写入 `derived/paper/<strategy_id>/` 全链 SHA-256 校验（含交易日与 `as_of_utc` 双层严格递增、防 `True==1`、单日不重登记 `scheduled`、硬停机后禁续写）；`sqp paper evaluate` 严守规则 3 仅打印非数值治理摘要与指纹；
     - **`tests/test_paper_engine.py`**：19 组全覆盖及对抗回归测试（含第 52 轮 P65-01 双模式原子性/多资产/期初缺价/恢复、P65-02 重复/倒序/停机后时间戳与 store 对齐、P65-03 合规分层边界机检，以及第 50/51 轮全部回归）。

**下一步**
- 交独立审查模型复验 PR #65（P65-01/P65-02/P65-03 全部闭合）与下游 PR #66；
- 签字后所有者以 **`Create a merge commit`** 先合并 PR #65、再合并 PR #66（继续零触碰东京区 `815d69d`），并可顺手删除仓库 Secrets 里未使用的 `APCA_API_KEY_ID` / `APCA_API_SECRET_KEY`；
- **G5 关键运营日程与硬死线不变**：
  1. **2027-01-05**：确认每月 `data-sync` 绿勾；
  2. **2027-01-07/08**：手动跑 `g5-settlement` 第一阶段正式结算（`mode=formal`、`expected_commit=5b096e3758682eec22621e642474e80f69dc6fd3`），留存 2 份截图（Cloud Run 执行页 + GCP 12 月账单页）；
  3. **2027 年 2 月初**：跑 G5 第二阶段最终结算 → 推进 `STAGE` 至 `G6` 并启动 U1 G6 模拟盘；
  4. **⚠️ `2027-02-28` 硬截止日**：完成 `H-0009` 前向假说卡注册（填 `precommitted_clock_decision = "0030"` 与显式 `planned_evaluation_frequency`），否则预承诺时钟作废。

## 2026-12-24（PR #64，决策 0058：解锁 `forward` 前向裁决 + 双 `EWC(6,12)` + 冻结 G6 双时钟 + 全球性开源工具原则 + 第 47/48 轮全部 P1/P2/P3 收口）· Antigravity · 东京区 `815d69d` 与 G5 结算提交 `5b096e3` 零改动

**进展**
- **PR #63 已合并进 `main`（`323ceeaeaeee64a1ef50994e2da7b4abe29f6f7f`）**，`mode=formal` 结算已解锁，东京区 Cloud Run 作业 `815d69d` 全程零触碰。
- **本 PR #64（分支 `antigravity/pr64-decision-0058-forward-g6-and-global-tool`，基于 `main@323ceea`，新增 [决策 0058](decisions/0058-forward-adjudication-g6-length-and-global-tooling.md)，按规则 5 写明唯一改动冻结文件 `config/protocol.toml`，零新增依赖、零改动 `STAGE`/`src/sqp/shadow/`/`.github/workflows/`/`registry/`/已合并决策 `0001..0057`）落地 5 项交付，并在第 48 轮一次性闭合独立复审第 47 轮指出的全部 3 个 P1 + 4 个 P2 + 1 个 P3**：
  1. **解锁 `segment = "forward"` 前向裁决（方案 A + 预锁窗口 + 单次不可逆锁 + 全部 P1/P2 防护收口）**：
     - `src/sqp/research/calibration.py` 新增向后兼容参数 `extra_ewc_nus: Sequence[int] = ()` 与输出字段 `ewc_short_long_run_ratio`（历史 `confirmation`/`vault` 逐比特不变）；
     - `src/sqp/research/calendar.py` 新增共享纯函数 `parse_precommitted_clocks`（含必填 `max_registered_at`）、`parse_planned_evaluation_frequency`、`validate_forward_window`，供 `checks/registry.py`、`trials.py`、`run.py`、`replay.py`、`verdict.py` 同源校验；
     - `config/protocol.toml` 新增 `[forward]`、`[forward.precommitted_clocks.H-0009]`（含冻结 `max_registered_at = 2027-02-28`）：双下限 `max(Bartlett, EWC(12), EWC(6))`、自动升档（`1 → 2.20`、`2..3 → 2.85`、`≥4 → 3.00`，按 `max(ledger_segment_trials, forward_effective_trials)` 防高相关压档）、前向 `DSR_HAC` 独立核算但保留 `inherited_trials` 留痕（规则 8）、异窗同长独立计数、预锁 `>= 1` 年日历窗口（E1 逐期匹配，月频 `>= 52` 期并支持 `planned_evaluation_frequency` 静态/前置与裁决同频锁定）、运行器禁止提前毕业（`today_utc > planned_end`）及 `ledger/forwards/<universe>/<H>.json` 单次不可逆锁；
     - **第 48 轮全部 P1/P2/P3 闭合**：
       - **P1-1**：`run.py` 为标准 `forward` 试验向 `PointInTime` 强制传入 `max_knowable_time = (planned_end + 1d) 00:00:00Z`，允许历史回望与 `planned_end` 当日收盘，严格拒绝次日 `00:00:01Z` 起的一切未来数据并记入 `refusals.jsonl`；
       - **P1-2**：`[forward.precommitted_clocks.H-0009]` 冻结 `max_registered_at = 2027-02-28`，`validate_forward_window` 强制 `registered_at <= max_registered_at` 且 `< planned_end`，堵死长期观望事后挑终点后门；
       - **P1-3（第 48 轮 + 第 49 轮方案 A 全闭）**：`verdict.py` 将全部分段（含 `confirmation`/`vault`/`forward`）的 B2 必填 `pbo` 条件收口为 `len(peer_return_series) > 0 or intra_card_missing > 0`（仅对同轴可比同伴或本卡多臂未交齐强检 `pbo`；跨卡失败、并发未完结、异频 `different_len` 或异窗同伴无法入 CSCV，放行单臂 `pbo = None` 同时仍 100% 计入 `missing_series_trials`/`forward_tier_trials`/`effective_trials_total`/`DSR_HAC`）；同窗 `cross_peers` 非空且 `n >= 16` 时由 `run.py` 自动实算 CSCV PBO 下限写入 `returns.json`、由 `replay.py` 同步校验下限；并新增 `verdict.preflight_adjudication_static` 在 `run.py` 写 `started.json` 与单次锁前做全量运行前静态预检兜底；
       - **P2-1**：`checks/registry.py` 对所有非退役且 `segments` 含 `"forward"` 的假说卡强制核验前向窗口，且缺 `[forward]` 时报 `config` 违规失败即停；
       - **P2-2 & P3-a**：`[registration].planned_evaluation_frequency` 不填默认视为 `"daily"` 且裁决时必须精确一致，周频/月频必须显式填报并在 `sqp check` / `trials` / `run.py` 前置阶段验足最短窗长（月频 ≥ 52 个月）；
       - **P2-3**：`verdict.load_protocol_spec` 实时读取 `[admission].forward_verdict_remains_closed_pending_calibration`，并在 `verdict.adjudicate_protocol` 与 `run.run_trial` 双向强制生效；
       - **P2-4**：`replay.load_store_peers_for_adjudication` 与 `verdict._reconcile_ledger_and_store_peers` 对 `segment == "forward"` 缺 `candidate_dates_sha256` 严格失败即停；
       - **P3-1 & P3-b**：补齐 `docs/decisions/README.md` 0058 索引、`docs/roadmap.md` 与 `docs/protocol.md` 交叉附注，并在决策 0058 正文写明 B2 必填范围覆盖全部分段异频/缺失同伴。
  2. **冻结 G6 模拟盘双时钟最短长度与三层门禁（`config/protocol.toml [paper_trading]`）**：U2 `>= 63` 交易日且 `>= 6` 调仓周期；U1 `>= 180` 自然日且 `>= 26` 调仓周期；硬失败线 `t_hac(0) <= -1.645`、警戒 `-1.28`、`3.5σ` 硬回撤熔断及滑点 95% 置信上界不超预算。
  3. **仅取代决策 0046 第 6 条，确立全球性司法辖区中立开源工具原则**：保留决策 0046 第 1–5 条全部有效；通用公开数据零真钱 G6 模拟盘基础设施不因单一国家监管状态暂停，同时规则 1 与 `docs/compliance.md` 第 2 节（G7 真钱前 6 项核对）维持 100% 严格执行。
  4. **零美元 U2 ETF 组合合规留痕（`docs/compliance.md`）**：补记 2026-12-24 实测与原文核读结果（Sharadar Free `tickers` `table=funds` 10,251 行、SEC EDGAR `Form N-CEN` 33 季度 ZIP、Alpaca Free Basic `feed=sip` 2016 至今含退市及条款边界，暂未接入、留待 PR #65 登记与探针核验）。
  5. **收口 PR #63 两项 P3 小修**：`docs/gcp-shadow-u1.md` 更新 PR #63 已合并（`323ceea`）与 `mode=formal` 已解锁状态；`tests/test_g5_shadow.py` 中性化注释。

**下一步**
- 交独立复审模型签字 **第 49 轮增量复审包（`review_package_b49_pr64_p1_3_residual.md`，仅含相对 `b38f695` 的极小收口增量）**；
- 签字后所有者以 **`Create a merge commit`** 合并 PR #64（继续不触碰东京区 `815d69d`）；
- **⚠️ 硬时间节点提醒（P3-c）**：`H-0009` 必须在 **`2027-02-28` 或之前**完成假说卡注册（自 `2026-12-25` 起仅剩约 2 个月，建议在 2027 年 2 月初 G5 第二阶段最终结算落地后第一时间完成注册），否则 `[forward.precommitted_clocks.H-0009]` 预承诺时钟作废；
- 启动 **PR #65**：所有者已配好 GitHub Secrets（`APCA_API_KEY_ID`、`APCA_API_SECRET_KEY`）；先严格按第 47 轮 P3-2 提醒逐条核清 Alpaca 对所有者属地与历史 SIP 数据留存/删除条款（不满足即绝不登记为正式源），同步构建 0 美元 U2 元数据骨架（Sharadar Free `tickers` + SEC `Form N-CEN`）；
- G5 运营日程不变：2027-01-05 确认 `data-sync` 绿勾，2027-01-07/08 跑第一阶段 `formal` 结算（`expected_commit=5b096e3758682eec22621e642474e80f69dc6fd3`），2027 年 2 月初跑第二阶段最终结算。

## 2026-12-24（PR #63，12-24 真实 16 天结算演练全绿通过后正式登记锁死 G5 唯一结算提交号 `5b096e3`）· Antigravity · 按决策 0054/0057“先演练、后登记”向只增账本追加 `g5_settlement_commit`，东京区 `815d69d` 零改动

**进展**
- **首次 16 天真实数据演练全绿通过（2026-12-24，GitHub Actions `g5-settlement` 运行 `51561620906`，`10:03:58Z`–`10:43:03Z`）**：
  - 参数：`mode=rehearsal`、`start_date=2026-12-08`、`end_date=2026-12-23`、`expected_commit=5b096e3758682eec22621e642474e80f69dc6fd3`（PR #62 合并提交）、对账日期留空；
  - 核验通过明细（严守规则 3，仅记计数与通过状态，零行情/价差/收益数值）：
    - 祖先与东京部署账本检查通过（`g5_deployed_commit = 815d69da1dc2b44c4c46f7cd02e6dfdf9fc81c40`，`seq = 2`）；
    - N16 连续性机检通过：窗口 16 天，缺日 `0` 天，多余文件 `0` 项，全部记录部署提交号一致（`815d69da1dc2`）；
    - `sqp shadow settle-audit --rehearsal` 返回退出码 `3`（不作正式结算，报告隔离写入 `derived/shadow/u1-h0009/rehearsal/`）：审计天数 `16`，快照总数 `2230`，硬错误 `0`，缺归档 `0`，已下架跳过 `7`（`2026-12-16` 的 2 个 + `2026-12-23` 新增的 5 个均被决策 0057 精准跳过），分组依据为外生 Vision 30 日成交额；
    - 全部 3 个外生流动性分组（`tercile_tight` / `tercile_medium` / `tercile_wide`）与双来源分组（`source_orderbook_depth` / `source_live_quote`）的覆盖门禁与偏差门禁全部通过；
    - 单合约偏差检验：达标样本合约 `72` 个，不通过 `0` 个（单合约门禁过）。
- **本 PR #63（分支 `antigravity/pr63-register-g5-settlement-commit`，基于 `main@5b096e3`，零改动 `src/sqp/`、任何冻结文件、`config/`、`.github/workflows/`、`STAGE`、已合并决策或东京区作业 `815d69d`）落地 4 项小改动**：
  1. **只增账本 `registry/ledger/approvals.jsonl` 追加 `seq = 3`**：登记唯一 `g5_settlement_commit`（`universe = "U1"`，`hypothesis = "H-0009"`，`commit = "5b096e3758682eec22621e642474e80f69dc6fd3"`，`rehearsal_run_id = "51561620906"`，`decision = "0054,0057"`），前 2 条记录逐字节不变；
  2. **测试断言同步（`tests/test_g5_shadow.py`）**：将 `test_n14_n15_n16_settlement_workflow_yaml_ancestor_ledger_and_continuity` 第 4 段中“演练前应为 0 条 `g5_settlement_commit`”更新为断言唯一 `seq = 3` 记录字段完整匹配；
  3. **操作指南更新（`docs/gcp-shadow-u1.md`）**：回填演练结果与后续第一、二阶段正式结算固定使用的 40 位 `expected_commit`（`5b096e3758682eec22621e642474e80f69dc6fd3`）；
  4. **本交接记录更新（`docs/agent-handoff.md`）**。

**下一步**
- 将 **第 46 轮极小复审包（`review_package_b46_pr63_register_g5_settlement_commit.md`）** 交独立复审模型快速签字；
- 签字后所有者以 **`Create a merge commit`** 合并 PR #63（继续**不要**触碰东京区 `815d69d` 影子作业）；
- 合并后仅剩时间节点运营动作：
  1. **2027-01-05**：确认每月 `data-sync` 绿勾；
  2. **2027-01-07/08**：触发第一阶段正式结算 `g5-settlement`（`mode=formal`、`start_date=2026-12-08`、`end_date=2027-01-06`、`reconcile_start_date=2026-12-08`、`reconcile_end_date=2026-12-31`、`expected_commit=5b096e3758682eec22621e642474e80f69dc6fd3`），并留存两份页面截图（Cloud Run 执行记录页 + GCP 12 月账单页）；
  3. **2027 年 2 月初**：1 月 Vision 月表入库后触发第二阶段最终结算（同一 `expected_commit`，`reconcile_end_date=2027-01-07`）。

## 2026-12-18（PR #62，决策 0057，例行体检提前揪出已下架合约 `SETTLING` 空挂单簿假红叉并补齐双重防篡改排除规则）· Antigravity · 在 12-24 演练与锁死 `g5_settlement_commit` 之前闭合已下架合约核验缺口，东京区 `815d69d` 零改动

**进展**
- **例行周度盘口体检立功（2026-12-18，`shadow-depth-verify` 运行 `50320851536` 核验 `2026-12-16` 调仓日）**：
  - 全部活跃交易合约的 `live_quotes` 核验保持 `BBO无效 0`、`缺成交归档 0`、`解析失败 0`、`窗口无成交 0`；
  - 但提前揪出 `orderbook_depths` 多出 2 个已于 `2026-12-14` 下架进入 `SETTLING` 状态且已过交割时刻的合约（`risk_controlled` 轨已提前 72h 清仓并同步拦截了后续 3 个 72h 内即将下架合约；`frozen_t0006` 对照轨不含退市过滤，故调仓日仍对旧持仓探测了 `/fapi/v1/depth`），被旧核验器标为 `BBO无效 2` 与 `缺公开归档 2`。若不修补，将直接触发 `u1_settlement.py` 零容忍 `hard_errors > 0`，导致 12-24 演练与 01-07 正式结算假失败。
  - 同时验证了 `data.binance.vision` 对下架合约的日频 `1h klines` 仍产出平盘零量 K 线（与冻结轨实况一致，不破坏 N3 `reconcile-vision`），而 `bookDepth`/`aggTrades` 在下架次日起不再产出（HTTP 404）。
- **本 PR #62（分支 `antigravity/pr62-g5-non-trading-delisted-verify`，基于 `main@d36480c`，新增 [决策 0057](decisions/0057-g5-non-trading-delisted-verify-exclusion.md)，零改动任何冻结文件、工作流、`config/`、`registry/`、`STAGE`、已合并决策或运行依赖）落地 4 项交付**：
  1. **核验层严格防篡改排除门禁（`src/sqp/shadow/u1_h0009.py`，闭合第 42 轮 1 P1 + 2 P2、第 43 轮 1 P1 与第 44 轮 1 P2）**：
     - `DepthCheckStatus` 与 `BboCheckStatus` 新增 `"non_trading_delisted"`；集中定义终止白名单 `NON_TRADING_DELISTED_STATUSES = frozenset({"DELIVERING", "DELIVERED", "SETTLING", "CLOSE"})`、非终止冲突集 `NON_TERMINAL_CONTRACT_STATUSES`、合法毫秒下界 `MIN_DELIVERY_EPOCH_MS` 及共享校验函数 `has_valid_expired_delivery`；
     - **闭合第 42 轮 P2-2（单日核验哈希链前置校验）**：`verify_shadow_day_against_vision` 读取任何 `input_manifests` 前先调用 `load_shadow_history(store)` 验证全量日报 SHA-256 哈希链及文件名与记录体 `day` 一致；
     - **闭合第 42/43 轮 P1 + 第 44 轮 P2（唯一原始凭证、严格白名单、日期与状态一致性、移除无凭证回退）**：`parse_exchange_info` 对 `deliveryDate`/`onboardDate` 先做严格非布尔整数校验并拒绝重复合约；`_resolve_non_trading_exchange_reasons` 仅认 SHA-256 锚定的唯一单行 HTTP 200 `/fapi/v1/exchangeInfo`（无 `shadow-exchange-info` 清单键时直接返回空集，彻底移除对未复验 `risk_triggers` 布尔值的回退），且仅接受 `status in NON_TRADING_DELISTED_STATUSES` 或经 `has_valid_expired_delivery` 校验通过（`MIN_DELIVERY_EPOCH_MS <= onboardDate < deliveryDate <= as_of_ms` 且 `status not in NON_TERMINAL_CONTRACT_STATUSES`）；
     - **闭合第 42 轮 P1 + P2-1（严格明确 HTTP 404 双端点互证，有归档即不排除）**：彻底移除“存在 `aggTrades` 归档时凭无近期成交/EOF 排除”的分支；无论调仓日还是非调仓日，均须同时确认 `bookDepth` 与 `aggTrades` 双端点明确返回 `HTTP 404`（`_is_vision_confirmed_404`）才允许标记 `non_trading_delisted`，任何存在归档（无论短时静默、混日、截断或损坏）或 5xx/429/超时/断网临时故障均 fail-closed 回落活跃核验；决策 0057 明示双 Binance 源信任边界与威胁模型。
  2. **结算审计与 CLI 展示（`src/sqp/shadow/u1_settlement.py`、`src/sqp/cli.py`）**：
     - `audit_g5_bbo_settlement` 将 `non_trading_delisted` 剥离出活跃 `hard_errors` / `missing_archives` / 分组与单合约分母，活跃合约继续维持 100% 零容忍与 `zero_bbo_snapshots` 拦截；私有报告 JSON 显式留存 `excluded_non_trading_count` 与 `excluded_non_trading_snapshots`；
     - `verify-depth` 与 `settle-audit` CLI 仅打印整数计数 `已下架跳过 N`（严守规则 3 零行情数值），且全下架无活跃通过样本的 `verify-depth` 仍返回退出码 `2`。
  3. **操作文档更新（`docs/gcp-shadow-u1.md`）**：按“先演练、后登记”将 12-24 演练候选 `expected_commit` 更新为本 PR 合并进 `main` 后的合并提交号；`g5_settlement_commit` 仍暂不登记。
  4. **回归与对抗测试（`tests/test_g5_shadow.py`）**：将既有单日核验测试全部升级为真实 SHA-256 哈希链日报，并覆盖 `SETTLING`/`DELIVERING`/`DELIVERED`/`CLOSE` 白名单与合法 `onboardDate < deliveryDate <= as_of_ms`（双 404 跳过）、`deliveryDate < onboardDate` / 缺失或无效 `onboardDate` / 秒级与布尔及浮点日期 / 全部非终止状态与过期日期冲突 / 无 `shadow-exchange-info` 清单键时即便 `risk_triggers` 声明下架亦必拒排除、`status` 缺失/`null`/空字符串/空白/`UNKNOWN`/未识别枚举必拒排除、不完整 `exchangeInfo` 缺席合约必拒排除、仍存在 `aggTrades`（短时静默或混日归档）或 `bookDepth` 归档必拒排除、`delivery_within_buffer` 必拒排除、HTTP 503/429/`TimeoutError`/`IncompleteRead`/通用 `OSError` 必拒排除、单日 `verify-depth` 篡改日报+清单（保留旧哈希或断裂前序链）必中止、`shadow-exchange-info` 缺文件与 SHA-256 篡改失败即停、`audit_g5_bbo_settlement` 活跃硬错误仍拦截与全下架 `zero_bbo_snapshots` 拦截，以及 CLI 退出码与零行情输出。

**下一步**
- 将 **第 45 轮复审回复包（`review_package_b45_pr62_date_consistency.md`，含第 44 轮 P2 闭合说明、Binance 12-09 官方文档核验与最新全量 Diff）** 交独立复审模型确认终审签字；
- 签字后所有者以 **`Create a merge commit`** 合并 PR #62（继续**不要**触碰东京区 `815d69d` 影子作业）；
- 合并后可选对 `2026-12-16` 重跑一次 `shadow-depth-verify` 实证 `BBO无效 0`、`缺公开归档 0`、`已下架跳过 2`；
- 按既定运营日程推进：
  1. **2026-12-24（马来西亚 14:00 后）**：手动跑 `g5-settlement`（`mode=rehearsal`、`start_date=2026-12-08`、`end_date=2026-12-23`、`expected_commit=<PR #62 合并提交号>`）；
  2. **2026-12-31 前**：演练绿勾后开 1 行 PR 往 `registry/ledger/approvals.jsonl` 登记 `g5_settlement_commit`；
  3. **2027-01-05**：确认每月 `data-sync` 绿勾；
  4. **2027-01-07/08**：第一阶段正式结算并留存两份页面截图（Cloud Run 执行记录页 + GCP 12 月账单页）。

## 2026-12-11（PR #61，决策 0056，落实模型 B 第 39 轮方案 C：修正 `tbill_direct` 调仓成本 + 收口 H.15 三项加固）· Antigravity · 修复小账户直买国库券调仓漏费漏洞并收口全部工程尾巴，随后进入 G5 静默期

**进展**
- **PR #60（决策 0055）已合并进 `main`（`14ce9bf15a4a3ed0f8fc3e04b299a73daed32fbf`）并完成实跑与模型 B 第 39 轮真实结果复核**：
  - `u2-base-sync`（`fed-h15`，运行 `48817269690`）与 `trial`（`T-0010`，运行 `48817704450`，`inputs_sha256 = 0d17a27c...`、`result.json` 指纹 `b8f3bfcb...`、`report.md` 指纹 `e8ca4684...`）均全绿且公开日志零行情数值；
  - 模型 B 第 39 轮确认 `T-0010` 数据、时点与口径有效，同时抓出 `costs.py` 的 `tbill_direct` 分支漏算每期国库券持仓调整佣金与半价差的真实缺陷；所有者拍板采用**方案 C**（修补模型缺陷 + 收口第 38 轮 3 项 H.15 建议，不重跑 `T-0010`，随后进入静默期）。
- **本 PR #61（分支 `antigravity/pr61-tbill-direct-cost-and-h15-hardening`，基于 `main@14ce9bf`，新增 [决策 0056](decisions/0056-u2-tbill-direct-rebalance-cost-and-h15-hardening.md) 并按规则 5 写明冻结文件 `config/protocol.toml`，零新增试验、零新增依赖、零改动已合并决策/`STAGE`/`src/sqp/shadow/`）落地 4 项交付**：
  1. **修正 `tbill_direct` 调仓成本口径（`config/protocol.toml`、`src/sqp/research/costs.py`）**：
     - `config/protocol.toml [costs.u2_ibkr_etf]` 与 `EtfCostModel` 同步新增 `tbill_direct_half_spread_bps = 0.5`；
     - `idle_cash_period_effect` 的 `tbill_direct` 分支改为追踪整数 `$1,000` 面值手数变化 `delta_bill_usd = |bill_usd - prev_bill_usd|`（含首次建仓与清仓至 `$0`），每期变动按 `max($5, 0.002% * delta_bill_usd) + delta_bill_usd * 0.5 bps`（× `cost_multiplier`）计费，持有正仓位时另计季度滚动佣金与单边半价差，与 `tbill_etf` 口径拉齐。
  2. **收口模型 B 第 38 轮 3 项 H.15 建议（`src/sqp/data/u2_base.py`、`registry/sources/fed-h15.toml`）**：
     - 假日措辞更正为“近似 T+1 营业日规则，未内置联邦假日表，节假日前后可能早 1–3 天；历史段无经济前视且探索段末端安全；前向段以 `fetched_at` 为准”；
     - `build_fed_h15` 新增 `_load_treasury_10y_reference` 与 `_check_fed_vs_treasury_10y_overlap`，若桶内已有已校验的财政部 `ust-par-yield-curve`，构建落盘前强制校验重叠 10 Yr 满足 `median <= 0.5 bps` 且 `max <= 5.0 bps`（且日期区间重叠时共同交易日不得为 0），不满足即失败不写 Parquet 且错误信息严格零市场数值；
     - `FED_H15_USER_AGENT` 更新为 `self-quant-pro/1.0 (+https://github.com/zhihong1357/self-quant-pro)`（已实测 `federalreserve.gov` 返回 HTTP 200）。
  3. **决策 0056 书面定调 `T-0010` 结论边界与现金管理原则**：明确 `T-0010` / `T-0009` 中 `tbill_direct` 小账户金额门槛偏乐观、暂不冻结，待未来 U2 接入真实 ETF 数据后重算；确立 `<$100k` 不留零息现金 + 带宽式短债管理原则；不重跑 `T-0010`。
  4. **回归单测（`tests/test_costs_capacity.py`、`tests/test_u2_base.py`、`tests/test_g4_step2_studies.py`）**：
     - 覆盖 `tbill_direct` 首次建仓、增仓、减仓、清仓至 `$0`、子 `$1,000` 漂移零交易、大账户 `0.002%` 比例缩放、2× 压力放大与 `config/protocol.toml` 字段对齐；
     - 覆盖 `build_fed_h15` 重叠校验（通过、中位 > 0.5 bps 拒落盘、单点 > 5.0 bps 拒落盘、日期错位 0 共同日拒落盘、错误信息零数值）与礼貌 `User-Agent`。

**下一步**
- 将 **第 40 轮极小复审包（`review_package_b40_pr61_option_c.md`）** 交模型 B 核验签字；
- 签字后所有者以 **`Create a merge commit`** 合并 PR #61（继续**不要**动谷歌云东京区 `815d69d` 影子作业）；
- **PR #61 合并后正式进入静默期**，不再在 U2 探索段刷免费代理试验，静候 G5 运营时间节点：
  1. **2026-12-24（马来西亚 14:00 后）**：手动跑 `g5-settlement`（`mode=rehearsal`、`start_date=2026-12-08`、`end_date=2026-12-23`、`expected_commit=a55be1dbd1eaf1565bb4534a60d40a864f7ce6e9`）；
  2. **2026-12-31 前**：演练绿勾后开 1 行 PR 往 `registry/ledger/approvals.jsonl` 登记 `g5_settlement_commit`；
  3. **2027-01-05**：确认每月 `data-sync` 绿勾；
  4. **2027-01-07/08**：第一阶段正式结算并留存两份页面截图（Cloud Run 执行记录页 + GCP 12 月账单页）。

## 2026-12-11（PR #60，决策 0055，0 美元 U2 美联储 DDP H.15 1962+ 接入与 1962–2015 滞胀股债双杀压测 `T-0010`）· Antigravity · 将 U2 股债压测前推 31 年至 1962 年，直面 20 年债熊与 1970s 高通胀股债双杀

**进展**
- **PR #58（决策 0054，N15 + N16 + 先演练后登记）已获模型 B 第 37 轮签字并由所有者合并进 `main`（`a7a9e84d190b854d12a8313c7259a650cefc0ccc`）**；G5 结算前置工程全部清零，东京区 `815d69d` 影子作业继续零干预推进 30 天计时（2026-12-08 至 2027-01-06）。
- **本 PR #60（分支 `antigravity/u2-fed-h15-stagflation-stress`，新增 [决策 0055](decisions/0055-u2-fed-h15-1962-stagflation-stress.md) 并按规则 5 写明冻结文件 `.github/workflows/u2-base-sync.yml`，零改动任何已合并决策、`config/`、`STAGE`、`src/sqp/shadow/` 或运行依赖）落地 4 项交付**：
  1. **公有领域美联储 DDP H.15 数据源接入（`registry/sources/fed-h15.toml`、`src/sqp/data/u2_base.py`、`src/sqp/data/inventory.py`、`src/sqp/cli.py`、`.github/workflows/u2-base-sync.yml`、`docs/compliance.md`）**：
     - 实测发现 `federalreserve.gov` 拦截 Python 默认 `User-Agent`（HTTP 403），`fed_http_get` 改用 `User-Agent: self-quant-pro/1.0` 并附 429/5xx/网络重试，实测完整拉取并解析 147,806 行（10 Yr 回溯至 `1962-01-02` 共 16,219 天，3 Mo 回溯至 `1981-09-01` 共 11,317 天）；
     - `parse_fed_h15_csv` 强制校验 `Time Period` 表头、`Unit: Percent:_Per_Year`、`Multiplier: 1`、`RIFLGFCY10_N.B` 存在与重复冲突拦截；`knowable_time` 按 T+1 营业日发布滞后保守取发布日后下一个 UTC 零点（确保 `2015-12-30/31` 不进入探索段），前向段（`>= 2026-12-01`）强制 `max(规则时间, fetched_at)` 且缺清单时间失败即停；
     - `sync-u2-base`、`build-u2-base`、`data inventory` 与 `.github/workflows/u2-base-sync.yml`（新增手动选项与每周三 UTC 02:47 定时同步）全部接入 `fed-h15`。
  2. **时点边界、沙箱白名单与防烧卡就绪检查（`src/sqp/data/pit.py`、`src/sqp/research/ipc.py`、`src/sqp/research/run.py`）**：
     - `pit.py` 与 `ipc.py` 仅允许研究宇宙 `U2` 读取 `fed-h15/<dataset>`（支持 `@YYYYMMDD` 快照钉死），`U1` 跨宇宙读取记拒绝账本并抛 `AccessRefused`；
     - `pit.snapshot_datasets_ready` 仅查元数据（不读 Parquet 行）校验快照数据集 `.parquet` / `.sha256.json` / `.inputs.json` 完整落盘；`run._preflight_readiness` 在写 `started.json` 之前对非盲复现试验卡也校验可选 `params.required_snapshot_datasets`，确保定时 `trial.yml` 若在 `u2-base-sync --source fed-h15` 之前触发绝不烧毁 `T-0010`。
  3. **零自由参数 1962–2015 滞胀与股债双杀压测研究及试验卡 `T-0010`（`src/sqp/research/studies/u2_stagflation_stress.py`、`registry/ledger/trials.jsonl`）**：
     - 严格仅读 U2 探索段（`knowable_time <= 2015-12-31T23:59:59Z`，绝不触碰 2016–2023 确认段与 2024+ 金库段），`verdict = None`，全量指标标注 `proxy_only_not_real_etf = True`；
     - 逐字沿用 `T-0009` Track S 参数与决策 0044 统一模型，输出：① 1990–2015 H.15 与财政部 10 Yr 重叠一致性核对；② 1962–2015 全段与 8 个客观历史体制（1962–1981 利率单边上行、1968–1982 滞胀、1973–1974 石油危机、1979–1982 沃尔克加息、1982–1999 去通胀牛市、2000–2009 科网与金融危机、2010–2015 量化宽松）下统一模型/股票单槽/10 年美债单槽 vs 60/40/纯股/纯债及平均仓位；③ 1962–2015 KF RF、1982–2015 H.15 3M CMT 与 1993–2015 官方冻结财政部 3M CMT 三口径无风险利率稳健性核对；④ 54 年 0%/30% 税 × 三闲置现金 × 1x/2x 成本容量曲线（并列常规 2.5% 派息与滞胀高息 6.0% 派息上限压测）。
  4. **回归单测（`tests/test_u2_base.py`、`tests/test_inventory.py`、`tests/test_g4_step2_studies.py`）**：
     - 覆盖 `fed-h15` 解析/单位与乘数拦截/节假日与前向 `knowable_time`/去重同步/只增构建/`User-Agent` 请求头/CLI/存储盘点、PIT `U2` 放行与 `U1` 跨宇宙拒绝、`run.py` `required_snapshot_datasets` 缺档未烧卡保护，以及 `u2_stagflation_stress` 在真实子进程 `strict` 隔离沙箱下的端到端 1962–2016 防窥视压测回归。

**踩到的坑**
- `federalreserve.gov` 会对 Python 默认 `urllib` `User-Agent` 返回 HTTP 403；显式设置 `User-Agent: self-quant-pro/1.0` 即可稳定返回 200。

**下一步**
- 将 **第 38 轮极小复审包（`review_package_b38_pr60_u2_fed_h15.md`）** 交模型 B 核验签字；
- 签字后所有者用 **`Create a merge commit`** 合并 PR #60（继续**不要**触碰东京区 `815d69d` 影子作业）；
- 合并后所有者在 GitHub Actions 依次手动触发：① `u2-base-sync`（`source = fed-h15`）→ ② `trial`（`trial = T-0010`），并将私有桶生成的 `derived/trials/T-0010/{report.md,result.json}` 发回来分析；
- G5 运营日程不变：① **2026-12-24（马来西亚 14:00 后）** 跑 `g5-settlement`（`mode=rehearsal`、`start_date=2026-12-08`、`end_date=2026-12-23`、`expected_commit=a55be1dbd1eaf1565bb4534a60d40a864f7ce6e9`）→ ② 12-31 前单行 PR 登记 `g5_settlement_commit` → ③ 2027-01-05 确认 `data-sync` 绿勾 → ④ 2027-01-07/08 第一阶段正式结算并留存两份截图。

## 2026-12-10（PR #58 更新至 `main@a55be1d`，决策 0054，整合 N15 + N16 + 先演练后登记）· Antigravity · 工作流按历史版本检出、机检 30 天连续性与唯一部署版本 `815d69d`，彻底清零 G5 结算前全部工程项

**进展**
- **PR #59（非 ASCII 永续合约 UTF-8 编码与月度同步补齐）已获模型 B 第 36 轮签字并由所有者合并进 `main`（`a55be1dbd1eaf1565bb4534a60d40a864f7ce6e9`）**，随后实盘实测全部通过：
  - `shadow-depth-verify` 运行 `48594369923`（`a55be1d`）核验 `2026-12-09` 全部 117 个合约：**缺公开归档 `0`、缺成交归档 `0`**、0 无效盘口、0 档位缺失、0 解析错、0 零成交窗口（耗时 3 分 20 秒）；
  - `data-sync` 运行 `48596333479`（`a55be1d`）全绿成功：下载校验 `106/106` 个月度归档（0 失败）并完成全部 4 套月度表增量构建。
- **本 PR #58（分支 `antigravity/g5-n15-pinned-settlement-commit`，基于新 `main@a55be1d`，新增 [决策 0054](decisions/0054-g5-n15-pinned-settlement-commit-and-ledger-registration.md) 并按规则 5 写明 `.github/workflows/g5-settlement.yml`，零改动任何已合并决策、`config/`、`STAGE`、`src/sqp/shadow/` 代码或运行依赖）一次性落地 N15 + 模型 B 第 35 轮 N16 + 模型 B 第 36 轮 §4“先演练、后登记”**：
  1. **只增账本先记已发生事实（`registry/ledger/approvals.jsonl`、`src/sqp/research/trials.py`）**：
     - 经 `sqp ledger append` 追加 `seq = 2`：`type = "g5_deployed_commit"`、`universe = "U1"`、`hypothesis = "H-0009"`、`commit = "815d69da1dc2b44c4c46f7cd02e6dfdf9fc81c40"`（PR #51 东京部署提交，2026-12-08 Actions 运行 `48093311599`）；
     - 遵模型 B 第 36 轮 §4 **本 PR 暂不写入 `g5_settlement_commit`**（待 12-24 真实数据演练用 `a55be1d` 跑通后再于 12-31 前单行登记，未登记前工作流自动拒绝 `mode=formal`）；
     - `trials.approval_problems` 同步静态校验 `g5_settlement_commit` 与 `g5_deployed_commit` 的 40 位小写十六进制与同宇宙唯一性。
  2. **N15（历史提交号检出 + `origin/main` 祖先断言 + 首次正式运行约束力）**：
     - `.github/workflows/g5-settlement.yml` 移除 `expected_commit == GITHUB_SHA`，改为 `actions/checkout` 检出 `ref: ${{ inputs.expected_commit }}` 与 `fetch-depth: 0`；
     - Step 3（`id: ledger`，在 `uv sync` 与云认证之前）核对 `HEAD == expected_commit` 与 `git merge-base --is-ancestor "$EXPECTED_COMMIT" origin/main`，校验 `origin/main:registry/ledger/approvals.jsonl` 完整 SHA-256 哈希链：双模式均要求唯一 `g5_deployed_commit` 并输出 `deployed_commit`；`formal` 模式额外要求唯一 `g5_settlement_commit == expected_commit`；Step 11 摘要留存 `GITHUB_RUN_ID`、`GITHUB_SHA`、`EXPECTED_COMMIT` 与 `EXPECTED_DEPLOYED_COMMIT`（规则 3 零行情数值）。
  3. **N16（30 天连续无缺日 + 唯一部署提交号 `815d69d` 机检，双模式运行，位于 `settle-audit` 之前）**：
     - 工作流新增步骤列出 `derived/shadow/u1-h0009/days/`，校验窗口 `[start_date, end_date]` 内每个日历日恰好有 1 条规范记录（缺日、多日、多余非规范文件、`day` 字段不符、哈希链断裂或任一日 `code_commit != 815d69d...` 均以退出码 `1` 拦截并打印“缺日 k 天”，窗口外合法日记录如演练当天的 `12-24.json` 不误报）；日志严格零行情数值。
  4. **操作指南与回归单测（`docs/gcp-shadow-u1.md`、`tests/test_g5_shadow.py`）**：
     - 补全 12-24 演练参数（`a55be1dbd1eaf1565bb4534a60d40a864f7ce6e9`、`end_date=2026-12-23`）、演练后单行登记步骤与第一阶段两份截图留证清单（模型 B 第 35 轮 §2.3）；
     - 在真实临时 git 仓库与真实 `LocalStore` 子进程中完整回归 Step 3（N15 + 未登记 `formal` 拒跑 + `g5_deployed_commit` 校验）与 Step 8（N16 30 天全齐通过、缺 1 天失败打印“缺日 1 天”、多余文件失败、混入异版本 `code_commit` 失败、16 天演练窗口含窗外次日记录通过与缺日失败，且零行情输出）。

**下一步**
- 将 **第 37 轮极小复审包（`review_package_b37_pr58_n15_n16.md`，覆盖更新后的 PR #58 头提交，全部 40 位提交号由 `git rev-parse` 原样复制）** 交模型 B 核验签字；
- 签字后所有者以 **`Create a merge commit`** 合并 PR #58（仍**不要**重跑 `setup-shadow-u1.sh` 或重部署东京作业）；至此 G5 结算前全部工程项（N1–N16 + UTF-8 修复）100% 清零；
- 立即启动 **PR #60（0 美元 U2 美联储 DDP H.15 1962+ 接入与 1962–2015 高通胀股债双杀压测）**；运营节点仅剩：① 12-24 演练（`a55be1d`、`end_date=2026-12-23`）→ ② 12-31 前单行 PR 登记 `g5_settlement_commit` → ③ 2027-01-05 确认 `data-sync` 绿勾 → ④ 2027-01-07/08 第一阶段结算并留存两份截图。

## 2026-12-10（PR #59，实测体检抓出并修复 Binance Vision 非 ASCII 永续合约 URL 编码与月度同步漏录）· Antigravity · 修复中文名等非 ASCII USDT 永续合约的日频核验与月度同步，避免第 30 天结算与 N3 对账假失败

**进展**
- **实测体检立功（2026-12-10 `shadow-depth-verify` 运行 `48575420826` 核验首个真实周度调仓日 `2026-12-09`）**：
  - 东京区 `815d69d` 首次真实周度调仓运行健康（全部 117 个合约无无效盘口、无档位缺失、无时间差超限、无解析报错、无零成交窗口；全量核验耗时仅 3 分 47 秒）；
  - 但在锁死 `approvals.jsonl`（PR #58 暂缓合并）前，体检抓出两处由 Binance 线上非 ASCII（中文名）USDT 永续合约触发的耦合缺陷：① `src/sqp/shadow/u1_h0009.py` 拼接日频 `bookDepth` / `aggTrades` / `1m klines` 网址时未做 UTF-8 百分号转义，导致 `urllib` 抛出 `UnicodeEncodeError` 并被过宽 `except Exception` 误报为缺档（若锁死 `c216ead` 到第 30 天必定因 `missing_agg_archives > 0` 失败）；② `registry/sources/binance-vision.toml` 的 ASCII 正则与 `src/sqp/data/vision.py` 未转义下载/校验网址导致月度 `data-sync` 漏录全部 5 个中文名 USDT 永续合约（第 30 天 N3 `reconcile-vision` 对账必失配）。
- **本 PR #59（分支 `antigravity/g5-vision-utf8-symbols`，基于 `main@c216ead`，零改动任何冻结文件、工作流、账本或 `STAGE`，零新增依赖）一次性修补上述两处缺陷**：
  1. **日频核验 URL 百分号转义 + 收窄异常捕获（`src/sqp/shadow/u1_h0009.py`）**：新增 `_vision_url` 对 `symbol` 做 `urllib.parse.quote(..., safe="")` 覆盖 `bookDepth`、`1m klines`、`aggTrades` 全部三处构造；将三处 `except Exception:` 收窄为 `(OSError, http.client.HTTPException)`（并在 `vision.http_get` 同步重试 `http.client.HTTPException`），确保编码/代码异常绝不再静默伪装为“缺公开归档”。
  2. **月度同步与校验 URL 转义 + 非 ASCII 永续正则（`src/sqp/data/vision.py`、`registry/sources/binance-vision.toml`）**：新增 `_object_url` 在下载与 `.CHECKSUM` 校验时对 `remote.key` 做 `urllib.parse.quote(key, safe="/")`；将 `um-usdt-perp` 与 `spot-of-perp` 正则放宽至 `^(?:[0-9A-Z]|[^\W_a-z])+USDT(SETTLED)*$`（实测在 Binance Vision 全部 1,094 个目录中精准新增 5 个中文名永续合约、零误删、继续排除下划线交割合约与历史下划线归档；全部 5 个合约最早上市月份均在探索段之后，不触碰探索段且月表仍严格只增修订）。
  3. **回归单测（`tests/test_vision.py`、`tests/test_g5_shadow.py`）**：新增强制纯 ASCII URL 校验（复现真实 `urllib` 的 `UnicodeEncodeError`）的合成非 ASCII 合约端到端测试，覆盖日频 `bookDepth` / `aggTrades` / `1m klines` 核验、非 `OSError` 编码异常不被吞掉，以及月度正则匹配、单分片/多分片 `.CHECKSUM` 镜像与 `build.build` Parquet 落盘。

**下一步**
- 保持 **PR #58 暂缓合并**（尚未将 `c216ead` 锁入 `main` 账本）；
- 将 **第 36 轮极小复审包（`review_package_b36_pr59_vision_utf8.md`）** 交模型 B 快速复核签字；
- 模型 B 签字后所有者以 **`Create a merge commit`** 合并 PR #59（**仍不要**重跑 `setup-shadow-u1.sh` 或重部署东京作业——东京 `815d69d` 本身已完整采集所有非 ASCII 永续合约）；
- PR #59 合入后，所有者可顺手再跑一次 `shadow-depth-verify`（日期 `2026-12-09`）实证缺档归零，并触发一次 `data-sync` 补齐月度归档；我同步将 **PR #58** 更新到 PR #59 的新合并提交号，并一并合入模型 B 第 35 轮提出的 **N16**（工作流 30 天日历齐全 + 唯一东京部署版本 `815d69d` 机检），合完即刻推进 U2 1962 美联储 H.15 滞胀压测。

## 2026-12-09（PR #57，决策 0053，G5 N14 结算工作流与演练模式）· Antigravity · 新增主分支手动结算/演练通道与隔离演练模式，彻底清零 G5 结算前全部工程项

**进展**
- **PR #56（N13 结算封板）已获模型 B 第 33 轮签字并由所有者合并进 `main`（`c51c805`）**；东京影子作业继续钉死在 `815d69d` 原样零干预推进 30 天计时。
- **本 PR #57（分支 `antigravity/g5-n14-settlement-workflow-rehearsal`，新增 [决策 0053](decisions/0053-g5-settlement-workflow-and-rehearsal-n14.md) 并按规则 5 写明新增冻结路径 `.github/workflows/g5-settlement.yml`，零改动任何已合并决策、其他工作流、`config/`、`registry/` 或 `STAGE`）一次性闭合模型 B 第 33 轮新开的最后一项 G5 结算前置工程 N14**：
  1. **新增 G5 结算与演练工作流（`.github/workflows/g5-settlement.yml`）**：
     - 仅限 `main` 分支手动触发（`workflow_dispatch`），超时 `240` 分钟（`≥ 180`），并发锁 `g5-settlement`（`cancel-in-progress: false`），全部第三方 Actions 钉死 40 位 SHA，无静态密钥，零 `${{ inputs.* }}` 直接注入 shell；
     - 开头即强制断言 `GITHUB_REF == refs/heads/main`、`expected_commit =~ ^[0-9a-f]{40}$` 且 `expected_commit == GITHUB_SHA`，检出后再核对 `git rev-parse HEAD == expected_commit`，将“事先登记结算提交号”变成可机检规则；
     - 支持 `mode=rehearsal`（默认）与 `mode=formal`，依次运行 `sqp shadow settle-audit` 与 `sqp shadow reconcile-vision`（正式模式必跑对账且支持 `reconcile_end_date=2026-12-31` 用于第一阶段 12 月 4 次调仓对账；演练模式留空对账日期则自动跳过尚未发布的月度表），日志与 `$GITHUB_STEP_SUMMARY` 严格只写非数值元数据（规则 3）。
  2. **演练模式 `--rehearsal` 与全量前缀隔离（`src/sqp/shadow/u1_h0009.py`、`src/sqp/shadow/u1_settlement.py`、`src/sqp/cli.py`）**：
     - `sqp shadow settle-audit --rehearsal` 允许窗口 `< 28` 天（正式模式仍拒收 `< 28` 天返回 `2`）；`settle-audit --rehearsal` 与 `reconcile-vision --rehearsal` **绝不返回 `0`**：无任何失败返回 **`3`**（“演练完成，不作正式结算”），有任何失败或异常一律返回 **`1`**；工作流侧若检测到演练 CLI 返回 `0` 视作致命错误立即失败；
     - 演练产生的全部对象——含逐日核验（`rehearsal/depth-checks/`）、聚合审计（`rehearsal/settlement-audits/`）与 Vision 对账（`rehearsal/vision-reconcile/`）——严格写入 `derived/shadow/u1-h0009/rehearsal/`，绝不污染正式前缀，且报告 JSON 显式标明 `"mode": "rehearsal"`、`"rehearsal": true`、`"settlement_valid": false`。
  3. **顺手封堵 `reconcile-vision` 零调仓日空过**：`reconcile_frozen_track_with_vision` 新增 `len(days_out) > 0` 门禁（正式模式 0 调仓日返回 `2`，演练模式返回 `1`）。
  4. **回归测试与操作指南（`tests/test_g5_shadow.py`、`docs/gcp-shadow-u1.md`）**：新增 `test_n14_rehearsal_mode_never_returns_zero_and_isolates_storage_prefix`（覆盖 15 天/30 天演练退出 `3`、全部失败路径退出 `1`、零写正式前缀、规则 3 零行情输出与 `reconcile-vision` 演练/零调仓日拦截）及 `test_n14_settlement_workflow_yaml_and_commit_mismatch_enforcement`（解析工作流 YAML 并在真实 `bash` 子进程运行提取出的提交号断言、主分支拦截与 `0/1/2/3` 退出码处理逻辑）；同步在 [docs/gcp-shadow-u1.md](gcp-shadow-u1.md) 补齐所有者演练与两阶段结算操作步骤。

**下一步**
- 将 **第 34 轮复审包（`review_package_b34_pr57_n14_settlement_workflow.md`，全部 40 位提交号由 `git rev-parse` 原样复制）** 交模型 B 核验签字；
- 签字后所有者用 **`Create a merge commit`** 合并 PR #57（仍**不要**重跑 `setup-shadow-u1.sh` 或重部署东京作业），自此冻结 `src/sqp/shadow/` 结算审计代码；
- 建议在 **2026-12-22 至 2026-12-24（次日 UTC 06:00 后）** 于 GitHub Actions 触发一次 `g5-settlement`（`mode=rehearsal`，`start_date=2026-12-08`，`end_date=2026-12-21` 或 `2026-12-23`，`expected_commit` 填当时已登记的 `main` 最新 40 位提交号）完成首次真实数据演练；2027-01-05 确认 `data-sync` 绿勾；
- PR #57 合并后立即开 **PR #58（0 美元 U2 美联储 DDP H.15 1962+ 接入与 1962–2015 高通胀股债双杀压测）**。

## 2026-12-09（PR #56，G5 N13 最终结算封板 + 第 32 轮 §2.3/§3.2 小修）· Antigravity · 封堵短窗口零达标合约空过、收紧单侧样本下限与 N5 多余条件检查

**进展**
- **PR #55（决策 0052）已获模型 B 第 32 轮签字并由所有者合并进 `main`（`ba37ceb`）**；东京影子作业继续钉死在 `815d69d` 原样零干预运行 30 天计时。
- **本 PR #56（分支 `antigravity/g5-n13-settlement-freeze`，零改动任何冻结文件或工作流）一次性闭合模型 B 第 32 轮全部剩余项（N13 + §2.3 + §3.2），令 G5 结算代码 100% 封板**：
  1. **N13（封堵短窗口零达标合约空过，`src/sqp/shadow/u1_settlement.py`、`src/sqp/cli.py`）**：
     - `audit_g5_bbo_settlement` 将 `eligible_sym_n == 0` 改为 `symbol_gate_passed = False`（记入 `fail_reasons`：`"symbol_bias_no_eligible_symbols"`），彻底杜绝窗口过短、单合约层面零检验却总判通过的空过漏洞；
     - CLI `sqp shadow settle-audit` 强制校验含首尾窗口天数 `>= 28` 天（`DEFAULT_MIN_SETTLEMENT_DAYS = 28`），不足 28 天直接拒绝运行并返回退出码 **`2`**。
  2. **第 32 轮 §3.2（单侧样本下限 `>= 10`）**：
     - `_evaluate_symbol` 新增 `symbol_min_side_samples = 10`（`DEFAULT_SYMBOL_MIN_SIDE_SAMPLES = 10`），买/卖任一侧匹配样本不足 10 笔时该合约标为证据不足（`eligible = False`、`passed = None`、`cost_conclusion_allowed = False`），避免 1–2 笔极小样本自助法标准误失真导致误报。
  3. **第 32 轮 §2.3（N5 策略断言杜绝残留较宽条件，`scripts/gcp/setup-shadow-u1.sh`）**：
     - `N5_VERIFY_CODE` 简化并强化为 `bool(exprs) and all(e == want for e in exprs)`，强制运行身份的全部 `roles/storage.objectCreator` 绑定都必须逐字等于 `${CREATOR_COND}`（同时拦截无条件绑定与早先残留的较宽条件绑定）。
  4. **回归单测（`tests/test_g5_shadow.py`）**：新增 `test_n13_short_window_zero_eligible_symbols_and_one_sided_min_samples`（复现模型 B 10 天 × 30 合约、6 个压扁合约探针：旧组中位数全过而 N13 判不通过；验证 CLI 10 天/27 天退出 `2`、28 天放行；验证 20 笔成交但单侧仅 2 笔的合约标证据不足）及 N5 残留较宽条件子进程拒绝测试。
- **同步实测下一阶段免费数据（2026-12-09 UTC）**：已一手核实美联储官方 DDP H.15 每日恒定期限美债收益率 CSV（`www.federalreserve.gov/datadownload/Output.aspx?rel=H15&...`，100% 公共领域、0 美元、零密钥）可一次拉通 **`1962-01-02` 至 `2026-12-07`**（64 年、`1Y/3Y/5Y/10Y/20Y` 自 1962 起完整），随时可开下一个 PR（PR #57）推进 U2 1962–2015 高通胀股债双杀免费压测。

**下一步**
- 将 **第 33 轮极小复审包（`review_package_b33_pr56_n13_freeze.md`，全部 40 位提交号由 `git rev-parse` 原样复制）** 交模型 B 核验签字；
- 签字后所有者用 **`Create a merge commit`** 合并 PR #56（仍**不要**重跑 `setup-shadow-u1.sh` 或重部署东京作业），并记下 PR #56 的合并提交号作为 2027 年 1 月第一阶段 G5 结算的**事先登记唯一冻结提交号**（模型 B 第 32 轮 §4）；
- 周四（2026-12-10）可手动跑一次 `shadow-depth-verify`（日期 `2026-12-09`）检验周三首个真实调仓日盘口；同时立即推进 **PR #57（0 美元 U2 美联储 DDP H.15 1962+ 接入与 1962–2015 高通胀股债双杀压测）**。

## 2026-12-09（PR #55，决策 0052，G5 第 2C 步，闭合第 31 轮 N11/N12 与 N5 小修）· Antigravity · 落地单合约 BBO 偏差检验与外生流动性分组、两阶段结算时间规则及 N5 零空窗策略断言

**进展**
- **PR #54（决策 0051）已获模型 B 第 31 轮签字并由所有者合并进 `main`（`784089d`）**；所有者同日拍板 N12 选定**方案 A（第 30 天临时结算 + 2 月初补对 1 月 6 日最终验收）**；东京影子作业保持 `815d69d` 原样零干预推进 30 天计时。
- **本 PR #55（分支 `antigravity/g5-step2c-n11-n12-n5-polish`，零改动任何冻结文件或工作流，新增 [决策 0052](decisions/0052-g5-step2c-per-symbol-bbo-n11-and-settlement-timing-n12.md)）一次性闭合模型 B 第 31 轮全部剩余项**：
  1. **N11（单合约偏差检验 + 外生流动性分组，`src/sqp/shadow/u1_settlement.py`、`src/sqp/cli.py`）**：
     - 对匹配成交样本 `≥ 15` 的每个合约独立计算有符号中位数残差与确定性自助法标准误，要求 `|median(d_ask)|` 与 `|median(d_bid)|` 均 `≤ max(0.5 bps, 0.25 × 合约实测半价差中位数, 3 × bootstrap_se)`；
     - 任一合约不通过即标 `cost_conclusion_allowed = false`（禁采该合约成本结论）；不通过合约占比 `> 10%` 直接判整体结算不通过（CLI 仅打印计数，零合约名/基点数值输出，规则 3）；
     - 三分位分组优先改用外生流动性（调用方传入或自动读取私有存储已提交 Binance Vision 前向段 `um-klines-1h` 窗口前 30 日中位日成交额，严守规则 9 不触碰 `< 2026-11-01` 金库），仅缺外生数据时回退实测半价差并在 `tercile_grouping_basis` 明确标出。
  2. **N12（两阶段结算规则 + 更正决策 0051 N4/N5 生效时机）**：
     - 决策 0052 写入方案 A（1 月初临时结算 + 禁不可逆动作 + 2 月初补对 `2027-01-06` 终审，实测验证 Binance Vision 日频 `fundingRate` 为 404）；
     - 正式更正决策 0051 末尾表述（遵守规则 5 不改旧决策原文）：30 天计时期间**禁止重跑 `setup-shadow-u1.sh` 与重新部署**，N4/N5 留待 G5 结算后的首次正式重新部署统一生效。
  3. **N5 脚本两条小修（`scripts/gcp/setup-shadow-u1.sh`）**：
     - 改为**先加条件绑定、再删旧无条件绑定**（消除短暂权限空窗）；
     - 末尾执行 `gcloud storage buckets get-iam-policy --format=json` + 内联 Python 断言：不存在任何无条件 `roles/storage.objectCreator` 绑定且条件表达式逐字匹配 `${CREATOR_COND}`，否则失败退出（防止 `|| true` 静默吞错）。
  4. **回归单测（`tests/test_g5_shadow.py`）**：完整复现模型 B 第 31 轮 30 合约 × 30 天（6/30 合约压扁 1 bps）对抗探针（确认旧三分位/接口分组全过而单合约检验精确抓出全部 6 合约并判结算不通过，且仅 1/30 压扁时整体过但该合约 `cost_conclusion_allowed = False`），补齐外生 Vision 30 日成交额三分位分组、CLI 零合约名/数值输出，以及 `setup-shadow-u1.sh` 先加后删顺序与 `N5_VERIFY_CODE` 真实子进程正/反测试。

**下一步**
- 将 **第 32 轮极小复审包（`review_package_b32_pr55_n11_n12_n5.md`）** 交模型 B 核验签字；
- 签字后所有者用 **`Create a merge commit`** 合并 PR #55（仍**不要**重跑 `setup-shadow-u1.sh` 或重部署东京作业）；
- G5 30 天结算前工程全面清零，随后可按所有者安排推进 0 美元 U2 美联储 DDP H.15（1962 年高通胀股债双杀）历史压测。

## 2026-12-09（PR #54，决策 0051，G5 第 2B 步，全部 G5 结算前置一次性闭合）· Antigravity · 落地 N9 外生容差与 30 天聚合偏差审计、N10 每日 `live_quotes` 与渐进扩窗、§3.3 三项小修及 N2–N5

**进展**
- **PR #53（决策 0050）已获模型 B 第 30 轮签字并由所有者合并进 `main`（`063d625`）**；东京影子作业仍稳稳钉死在 `815d69d` 持续推进 30 天计时（零中断）。
- **本 PR #54（分支 `antigravity/g5-step2b-n2-n5-n9-n10`，零改动任何冻结文件或工作流，新增 [决策 0051](decisions/0051-g5-step2b-bbo-strength-coverage-n2-n5-settlement.md)）一次性闭合全部 G5 结算前置（N9、N10、§3.3 三项小修、N2–N5）**：
  1. **N9（更正决策 0050 第 2 条 + 外生单笔动态容差 + 30 天聚合偏差审计）**：
     - 决策 0051 公开更正决策 0050 第 2 条表述（遵守规则 5，不改已冻结决策 0050 原文），明确固定 `±20 bps` 不能单独防范中小幅度价差压扁/虚高；
     - `src/sqp/shadow/u1_h0009.py` 默认启用严格外生单笔容差 `max(2 * tick_bps, 4 * max(sigma_1s, 0.2) * sqrt(max(|Δt|, 0.05)))`，`tick_bps` 来自公开 `aggTrades`，`sigma_1s` 严格因果取前 60 分钟公开 `klines/1m`（回退 `aggTrades` / `0.5 bps`），绝不读取东京待检快照数值——完整拦截模型 B 第 30 轮探针 P1（12 倍压扁、6 倍虚高、19 bps 平移），BTC 容差收紧至约 `0.8 bps`；
     - 新增 `src/sqp/shadow/u1_settlement.py` 与 `sqp shadow settle-audit`，计算有符号残差 `d_ask = buy_vs_ask_bps`、`d_bid = -sell_vs_bid_bps`，按流动性三分位（`tight`/`medium`/`wide`）**并独立按接口来源（`orderbook_depth` / `live_quote`）**双重校验 `|median| <= max(0.5 bps, 0.25 * 实测半价差中位数)`、确定性 bootstrap 95% 置信区间及实测 vs `agg_implied` 半价差对照。
  2. **N10（每日 `live_quotes` 覆盖 + 渐进扩窗 + 无成交退出码 `2` + `< 90%` 覆盖门禁）**：
     - `verify_shadow_day_against_vision` 与 `sqp shadow verify-depth` 同时核验调仓深度 `orderbook_depths` 与每日持仓 `live_quotes`（`quote_time_ms` 为锚，回退 `fetched_at`），默认按 `±2s → ±10s → ±60s` 渐进扩窗（每侧按自身 `sqrt(|Δt|)` 调整外生容差，完整覆盖模型 B 探针 P2）；
     - 扩至 `±60s` 后仍有 `no_trades_in_window > 0` 一律返回退出码 **`2`**（不再放行 `0`）；结算审计任一流动性组有效覆盖率 `< 90%` 直接判定不通过。
  3. **第 30 轮 §3.3 三项小修**：① 捕获 `zlib.error` / `EOFError` 使损坏/截断归档仅记单合约 `parse_error`、不中断同批其余合约；② `verify_shadow_day_against_vision` 改为逐合约拉取→核验→立即释放（峰值内存 O(1)）；③ `code_commit` 强制 40 位小写十六进制校验（CLI 拒收 `--code-commit main`，结算与对账强制非空 `HEX40`）。
  4. **N2–N5 全部闭合**：
     - **N2**：`evaluate_daily_delisting_risk` 区分成交额“缺数据”与“真实低量”触发原因；`combine_30m_to_1h_klines_with_stats` 与 `_mark_and_drift` 统计不完整小时与缺估价计数写入 `day_record["data_quality"]`；
     - **N3**：`reconcile_frozen_track_with_vision` 与 `sqp shadow reconcile-vision` 读取通过 SHA-256 校验的 Vision 前向月度表（**硬拒任何 `< 2026-11-01` 触及金库的历史回看，规则 9**）逐调仓日对账冻结轨权重；
     - **N4**：`scripts/gcp/setup-shadow-u1.sh` 将 `python:3.12-slim` 钉死到不可变 SHA-256 摘要，`scripts/shadow/bootstrap.py` 为 `uv==0.11.32` 四个官方 Linux 轮子内置 SHA-256 并强制 `--only-binary=:all: --require-hashes`；
     - **N5**：`setup-shadow-u1.sh` 为 `sqp-shadow-u1` 的 `roles/storage.objectCreator` 增加仅含 `resource.name.startsWith(...)` 的 GCS IAM Condition，限定只写 3 个影子前缀（并记录 `objectViewer` 因 `storage.objects.list` 保留桶级的原因）。
  5. **测试（`tests/test_g5_shadow.py`）**：新增 7 组端到端与对抗回归单测（探针 P1/P2、30 天三分位偏差/覆盖/接口隔离审计、截断 `zlib` 容错与 `main` 拒收、N2 缺数据分离、N3 前向 Vision 对账与金库门禁、N4/N5 供应链与前缀条件）。

**下一步**
- 将 **第 31 轮复审包（`review_package_b31_pr54_g5_step2b.md`）** 交模型 B 核验签字；
- 签字后所有者用 **`Create a merge commit`** 合并 PR #54（**不需中断**当前东京 `815d69d` 30 天影子运行；周四 `2026-12-10` 首次 `shadow-depth-verify` 会自动用上 N9 外生容差与 N10 每日 `live_quotes` 核验；N4/N5 加固择机在 Cloud Shell 重跑一次 `setup-shadow-u1.sh` 即可）；
- 至此 G5 全部结算前置工程清零，30 天静默期唯一并行可做的研究为 **0 美元 U2 美联储 DDP H.15（1962 年高通胀股债双杀）免费压测**。

## 2026-12-08（PR #53，决策 0050，G5 第 2A 步，闭合第 29 轮全部四项必做）· Antigravity · 落地 `aggTrades` 买一/卖一核验（N6(c)）、N7 严格退出码、N8 `code_commit` 与上界检出门槛量化

**进展**
- **PR #52（决策 0049）已获模型 B 第 29 轮签字并由所有者合并进 `main`（`8c339bc`）**；东京影子作业仍钉死在 `815d69d` 持续运行（30 天计时零打扰）。
- **本 PR #53（分支 `antigravity/g5-step2a-aggtrades-bbo-n7-n8`，零改动任何冻结文件，新增 [决策 0050](decisions/0050-g5-aggtrades-bbo-verify-n7-n8-and-upper-bound-quant.md)）一次性闭合模型 B 第 29 轮 §7 全部四项必做要求 + 可选小事**：
  1. **N6(c)（必做：`aggTrades` 买一/卖一核验）**：`src/sqp/shadow/u1_h0009.py` 新增 `VISION_AGG_TRADES_URL`、O(1) 内存流式解压且越过 `E + window + 60s` 提前中止的 `extract_agg_trades_in_window`、`verify_bbo_against_agg_trades`（`±2` 秒窗口、`±20 bps` 容差，先检 `invalid_bbo` 再检归档缺失，同毫秒按 `agg_trade_id` 最小取盘口顶部首笔成交），并接入 `verify_shadow_day_against_vision` 与 `sqp shadow verify-depth`（严格零价格/价差输出，规则 3）。
  2. **N7（必做：消除部分空转与异常盘口绿灯）**：`src/sqp/cli.py` 将 `levels_insufficient > 0`（PR #51 起仅代表空侧或交叉盘口）以及 `bbo_mismatch` / `invalid_bbo` / `aggTrades parse_error` 均归为硬失败返回退出码 `1`；任意部分或全部 `missing_vision_archive` / `missing_agg_archive` 或 0 条有效数值核验一律返回退出码 `2`；0 合约非调仓日仍返回 `0`。
  3. **N8（必做：版本绑定与结算重跑规则）**：核验报告顶层新增 `code_commit`（自动取 `--code-commit` / `SQP_CODE_COMMIT` / `GITHUB_SHA` / `HEAD`，不改冻结工作流即自动携带 `GITHUB_SHA`）；`ShadowVerifyOutcome.written` 区分新写与幂等命中（幂等时 CLI 改打印“与已有报告相同，未新写”）；决策 0050 明确规定 G5 结算时必须用冻结结算提交号重跑全部 30 天核验，不得按“最大修订号”取数。
  4. **上界检出门槛量化文档（必做）**：在决策 0050 与 `verify_depth_against_vision` docstring 明确量化 `bound_ok` 最小检出倍数约为 `max_depth_ratio ÷ 前 20 档占比`（BTC 约 84 倍，20% 占比冷门币约 10 倍）。
  5. **测试补齐（`tests/test_g5_shadow.py`）**：补齐 `aggTrades` 双向通过、价差虚高/压扁拦截、交叉盘口即使缺归档也优先 `invalid_bbo` 退出 `1`、流式提前停止与微秒时间戳兼容、N7 部分缺失退出 `2` / 交叉盘口退出 `1`、N8 `code_commit` 换版本生成 `.r01.json` 及幂等提示语回归测试。

**下一步**
- 将 **第 30 轮复审包（`review_package_b30_pr53_aggtrades_n7_n8.md`）** 交模型 B 核验签字；
- 模型 B 签字后所有者用 **`Create a merge commit`** 合并 PR #53（同样无需重部署东京作业），周四（2026-12-10）即可用完整版 `bookDepth` + `aggTrades` 核验周三首轮周度调仓实测盘口；
- 剩余 30 天静默期平滑推进：① G5 第 2B 步（N2 区分数据缺失与真低成交额 + N3 次月 Vision 月归档对账冻结轨 + N4/N5 供应链/前缀加固）；② 0 美元 U2 美联储 DDP H.15（1962 年高通胀股债双杀）免费压测。

## 2026-12-08（PR #52，决策 0049，闭合模型 B 第 28 轮 N6）· Antigravity · G5 东京区已正式开机启动 30 天计时，补齐盘口深度单侧上界核验与空转退出码 2

**进展**
- **PR #51 已获模型 B 第 28 轮签字并由所有者合并进 `main`（`815d69d`）**；所有者已在 Cloud Shell 建好东京区 `sqp-shadow-u1` 与 GitHub `production` 人工审批环境，并批准跑通首次 **`deploy-g5-shadow`（Actions run `48093311599`，Cloud Run 执行 `sqp-shadow-u1-x7xlm`，钉死提交 `815d69d`）**——**G5 连续 30 天自动影子运行计时已于 2026-12-08 正式开始**（明天周三 UTC `00:05` 将自动触发首个真实周度调仓日与首批前 20 档盘口深度实测）。
- **本 PR #52（分支 `antigravity/g5-n6-depth-upper-bound`，零改动冻结文件，新增 [决策 0049](decisions/0049-g5-depth-verify-upper-bound-and-no-empty-pass.md)）一次性闭合模型 B 第 28 轮 N6**：
  1. **单侧上界核验（`bound_ok` / `depth_mismatch`）**：在 `src/sqp/shadow/u1_h0009.py` 的 `verify_depth_against_vision` 中，任一侧前 20 档未覆盖 `±1%` 时，按物理上界强制检验 `东京前 20 档总额 ≤ 公开归档 ±1% 总额 × 2.0`（覆盖侧仍保持 `[0.5, 2.0]` 双边检查），越界判 `depth_mismatch`（退出码 `1`），满足判 `bound_ok`；在 docstring 与决策 0049 明确记载其单侧局限（仅防偏大，不防偏小，偏小缺口由 G5 第 2 步 `aggTrades` 买一/卖一核验补齐）。
  2. **空转禁绿灯（退出码 `2`）**：`src/sqp/cli.py` 在 `len(checks) > 0` 且 `ok + bound_ok == 0`（无报错前提下）返回退出码 `2` 并打印提示“今天没有做任何数值比对，不算通过（公开归档通常次日发布，可稍后重跑）”；0 合约日仍返回 `0`。
  3. **只增修订版重跑落盘**：`verify_shadow_day_against_vision` 在已有 `YYYY-MM-DD.json` 且重跑结果不同时自动追加 `YYYY-MM-DD.r01.json`（内容一致则幂等跳过），确保公开归档次日发布后重跑的新核验结果不丢失。
  4. **回归单测（`tests/test_g5_shadow.py`）**：将模型 B 第 28 轮 BTC 20 档连续盘口对抗探针（正常 → `bound_ok` 退出 `0`；数量放大 1000 倍 → `depth_mismatch` 退出 `1`）、全员 `missing_vision_archive` / `levels_insufficient` 退出 `2`、0 合约日退出 `0`、重跑 `.r01.json` 落盘及乱序档位自动排序全部写为回归测试。
  5. **核对第 28 轮 §6 nit**：`parse_orderbook_depth` 第 415–416 行原本已显式 `bids.sort(reverse=True)`、`asks.sort()`，并已补乱序输入单测锁定。

**下一步**
- 将 **第 29 轮极小复审包（`review_package_b29_pr52_n6.md`）** 交模型 B 快速复核签字；
- 签字后所有者用 **`Create a merge commit`** 合并 PR #52（不需重新部署东京作业，因为 `shadow-depth-verify.yml` 直接跑 `main` 分支代码）；周四（2026-12-10）手动跑一次 `shadow-depth-verify`（日期填 `2026-12-09`）即可用加固后的 N6 规则核验首个周度调仓日盘口；
- 30 天静默运行期间平滑推进：① G5 第 2 步加固（N2–N5 + N6(c) `aggTrades` 买一/卖一核验）；② 0 美元 U2 美联储 DDP H.15（1962 年高通胀股债双杀）免费压测。

## 2026-12-08（PR #51，决策 0048，G5 第 1 步，已闭合第 27 轮 B1/B2/N1）· Antigravity · 落地 G5 东京区每日影子作业、退市与低量提前清仓风控、盘口实测与公开归档数值核验

**进展**
- **PR #50（决策 0046 + 0047）已由所有者合并进 `main`（`b751442`）**，`STAGE` 正式进入 `G5`，GitHub 已自动将 PR #51 的合并基准改指 `main`。
- **模型 B 第 27 轮复审（`review_result_b27_pr51_g5_step1.md`）**：治理、联合身份与最小权限、币安白名单、影子引擎正确性与第 26 轮客观交割分类规则全部通过；提出 2 个小阻塞项 **B1、B2** 与 5 项非阻塞改进 **N1–N5**。已一次性闭合 **B1、B2（方案 B：真实数值比对）与 N1**：
  1. **闭合 B1（全链路零拉取浮动 `main`）**：`scripts/gcp/setup-shadow-u1.sh` 的 Cloud Run 内联加载器改为先校验 `SQP_DEPLOY_COMMIT` 为 40 位小写十六进制（缺省或非法直接失败退出），再从 `raw.githubusercontent.com/.../<SQP_DEPLOY_COMMIT>/scripts/shadow/bootstrap.py` 拉取启动脚本，并通过 `--args="^|^-c|${CODE}"` 传参，彻底消除任何 `/main/` 浮动入口；`tests/test_g5_shadow.py` 新增真实子进程执行与静态解析回归测试。
  2. **闭合 B2（方案 B：真实 `±1%` 深度数值比对）**：`parse_orderbook_depth` 实算距中间价 `±1%` 累计挂单额与前 20 档覆盖标志（`bid_depth_1pct_usd`、`ask_depth_1pct_usd`、`covers_bid_1pct`、`covers_ask_1pct`）；`verify_depth_against_vision` 在时间对齐后真正核对买/卖侧 `±1%` 深度比值——任一侧前 20 档未触及 `±1%` 标为 `levels_insufficient`，双侧均覆盖但比值超出 `[0.5, 2.0]` 标为 `depth_mismatch`（CLI 返回退出码 `1`），均落入 `[0.5, 2.0]` 才标为 `ok`；`docs/decisions/0048` 同步逐字对齐。
  3. **顺手闭合 N1（专属属性防池内跨提供方碰撞）**：`setup-shadow-u1.sh` 改用仅在 `self-quant-pro-prod` 上映射的专属属性 `attribute.sqp_prod_env=assertion.environment`，部署身份仅绑定 `attribute.sqp_prod_env/production`。
  4. **N2–N5 留待 G5 第 2 步（30 天静默运行期间平滑迭代）**：N2（区隔“数据缺失”与“真实低成交额”触发原因并统计丢弃小时数）、N3（T+1 Binance Vision 月归档出来后与影子冻结轨定期对账）、N4（固定 `python:3.12-slim@sha256:...` 与 `uv --require-hashes`）、N5（为运行身份加存储桶前缀 IAM 条件）。

**下一步**
- 将 **第 28 轮极小复审包（`review_package_b28_pr51_b1_b2.md`，仅看 `1c61943..HEAD` 的 B1/B2/N1 增量）** 交模型 B 核验签字；
- 模型 B 签字后，所有者用 **`Create a merge commit`** 合并 PR #51，并按 [docs/gcp-shadow-u1.md](gcp-shadow-u1.md) 花约 8 分钟完成 Cloud Shell 设置 + GitHub `production` 审批环境 + 首次点击审批部署，正式启动 G5 30 天连续自动影子运行计时；
- 30 天自动运行期间并行从容推进：① G5 第 2 步小加固（N2–N4）；② 0 美元 U2 美联储 DDP H.15（1962 年高通胀股债双杀）免费压测。

## 2026-12-07（PR #50，决策 0046 + 决策 0047，G4 验收与进入 G5）· Antigravity · 立 U1 退市风控与 G5 盘口实测决策，按改良版路径 2 验收 G4 并将 `STAGE` 推进至 `G5`

**进展**
- **PR #49 已合入 `main`（`f4a324d`）并完成真实数据单次实跑**：
  - `T-0008`（`H-0009`，U1 探索集，Actions run `47926472156`，输入指纹 `2ff9c05b...`）与 `T-0009`（`H-0011`，U2 探索段 `$0` 免费代理，Actions run `47926549425`，输入指纹 `df2f2b69...`，3M CMT 指纹 `c7f27a7b...`）均在云端 `strict` 沙箱一次跑通，全部第三方派生指标严格仅存于私有存储桶（规则 3）。
  - **模型 B 第 25 轮独立复审（`review_result_b25_real_results_t0008_t0009.md`）**核对全部数字自洽性通过，确认两项真实异常成因（历史退市/停牌合约离场零成交额引发参与率越线；1h Abdi-Ranaldo 半价差失真），补充 Binance 在马来西亚当前无牌照监管状态，并建议 Q1 立规不重跑、Q2 做 `$0` 数据条款预检、Q3 走“改良版路径 2”进入 G5。所有者 2026-12-07 拍板批准改良版路径 2 与 `$0` 优先预检。
- **PR #50（分支 `antigravity/g4-acceptance-and-u1-delisting-control`，零改动 `config/`、`registry/`、`.github/` 等其他冻结文件）**：
  1. **[决策 0046](decisions/0046-u1-delisting-risk-control-and-g5-spread-measurement.md)**：`T-0008` 保持原样不重跑且普通成交违规容忍度维持 `0.0`；确立 G5 每日 U1 持仓退市/流动性枯竭（滞后 30 日中位 `< $1M` 或连续 3 日 `< $500k` 或下架/状态离 `TRADING`/距交割 `< 72h`）提前清仓风控；今后回测零成交额下架按“交易所交割结算”单独计数披露；前向裁决仍严格按冻结 `T-0006` 口径，风控版并列列示；G5 盘口价差/深度强制由谷歌云东京区（`asia-northeast1`，决策 0027）公开只读采集 `bookTicker`/`depth` 并辅以 `data.binance.vision` `bookDepth` 归档核验（严禁美区访问或绕过地区限制）；在交易渠道合规解决前暂停一切面向 Binance 实盘的 G6/G7 工程。
  2. **[决策 0047](decisions/0047-g4-accepted.md) + `STAGE`（`G4` → `G5`）**：按改良版路径 2 正式验收 G4 并推进至 G5，如实写明三项现状（机制全闭；U1 真实曲线冻结零容忍地标为“无”；U2 当前仅免费代理结果），记明 G4 复杂度预算（`src/` 51 文件 / 24,074 行、`tests/` 42 文件 / 17,319 行，运行时依赖仍仅 2 个）与 G5 启动硬前置。
  3. **完成 `$0` U2 数据源条款预检与 `openmarket.xyz` 核查，同步更新 [合规](compliance.md)**（全部 2026-12-07 一手核实）：确认无任何 `$0` 免费源满足冻结 12 槽位含退市选品规则；Norgate Platinum 与 Tiingo Power 退订后均禁留存（与只增桶冲突）；Sharadar SFP 公开页面未见退订留存条文（按规则从严）；IBKR API 明确无退市证券历史且滤除大宗量；**EODHD 全市场日线（`$19.99/月`，可随时退订）官方 FAQ 明确允许订阅 1 个月下载后永久留存供个人非商业研究**（须按拆股复权价 × 拆股复权量算成交额，并用 SEC EDGAR 补指数全名），备作未来若愿花 `$20` 一次性归档时的唯一首选；OpenMarket（`openmarket.xyz`）免费仅限网页看盘、Data API `$99–$599/月` 且无 30 年退市 ETF 归档，不接入流水线。
  4. **顺手闭合模型 B 第 24 轮 §3 三项非阻塞清理**：`tests/test_g4_step2_studies.py` 换手常数改为精确值 `0.08653454`（`abs_tol=1e-7`）；`h0009_capacity_admission.py` 局部变量 `execs_clean` 改名 `execs_band`；`simulate_band_executions` 新增 `max_portfolio_gross_exposure_drift` 与 `max_portfolio_net_exposure_drift` 诊断披露并补齐单/多合约回归单测。
  5. 同步更新 `docs/decisions/README.md`、`docs/roadmap.md` 与 `docs/lineage.md`。

**下一步**
- 将 **第 26 轮复审包（`review_package_b26_pr50_g4_acceptance.md`）** 交模型 B 独立复核 PR #50（决策 0046/0047、`STAGE -> G5`、合规表核验、零派生数值合规及第 24 轮 §3 清理）；
- 模型 B 签字放行后，所有者在 GitHub 用 **`Create a merge commit`** 合并 PR #50，正式进入 **G5（前向影子运行）**；
- 进入 G5 后的第一个工程 PR（G5 Step 1）：在现有东京录制器与新影子模块中落地 **决策 0046 第 2 条（每日 U1 持仓退市/低量提前清仓风控）+ 第 5 条（东京区 Cloud Run 公开只读 `bookTicker`/`depth` 盘口采集 + `data.binance.vision` `bookDepth` 核验）+ 冻结 `T-0006` / 风控可执行版双栏影子预测与只增前向账本**，经 GitHub Actions `production` 环境审批部署上谷歌云东京区并启动 30 天连续无人工干预运行计时；同时在 `$0` 预算下维持 U2 免费基础源每日/每周同步，并按所有者意愿决定是否继续做免费代理深化（如美联储 DDP H.15 长历史利率）或未来择机立项 EODHD `$19.99` 一次性归档。

## 2026-12-07（PR #49，G4 第 2 步真实研究：`T-0008` + `T-0009` + 模型 B 第 22 轮 §3 脚手架）· Antigravity · 落地 `H-0009` 预承诺准入与真实容量曲线、`$0` 成本 U2 百年代理压测、多源 PIT 与同源无风险利率 IPC

**进展**
- **前置全部合入 `main`**：PR #47（`254a765`）与 PR #48（`8818a25`，决策 0045，模型 B 第 22 轮无条件签字）均已合并提交进入 `main`；本分支 `antigravity/g4-step2-real-admission-capacity-and-u2-proxy` 基于 `main@8818a25` 开发，**零改动任何冻结文件**（`config/protocol.toml` SHA-256 保持 `0688fe86...`，`STAGE = G4`，零新增第三方依赖）。
- **1. 闭合模型 B 第 22 轮 §3 三项脚手架**（`pit.py`、`ipc.py`、`worker.py`、`sandbox.py`、`model.py`）：
  - **多源 PIT 读取与跨宇宙隔离**：`PointInTime.table()` 新增 U2 基础源白名单 `us-treasury/<dataset>`（每年只取最新已提交修订 `rNN`，拒绝 `@YYYYMMDD`）与 `kenneth-french/<dataset>[@YYYYMMDD]`（只取最新单快照或指定快照，绝不拼接多份快照），全部经 `_authorize` 与 SHA-256 校验并写入 `pit.inputs`；**并主动封死跨宇宙泄密漏洞**（`us-treasury/*` 与 `kenneth-french/*` 严限 `U2`，币安数据集严限 `U1`，越界一律记录拒收账本并抛 `AccessRefused`）。
  - **同源无风险利率 IPC**：新增 `PointInTime.risk_free_returns(return_dates, frequency=..., segment_start=...)` 及沙箱帧 `MSG_REQ_RF` / `MSG_RESP_RF`，经同一 `_authorize` 后直接调用运行器 `calendar.compute_risk_free_returns`，保证研究代码拿到的 3M CMT 与运行器逐位一致。
  - **准入指纹强绑定**：`evaluate_signal_admission` 新增可选 `expected_risk_free_sha256`、`AdmissionResult` 新增 `risk_free_sha256` 字段，直接封死“传全零 RF 绕过非零检查”的理论残余（模型 B 第 22 轮 §3）。
- **2. 任务 A（直冲 G4 验收）：`T-0008`（`src/sqp/research/studies/h0009_capacity_admission.py`）**：
  - 严格只读 U1 探索集（`read_until = 2024-01-31T23:59:59`，零偷看确认集/金库/前向），逐字复现决策 0030 冻结的 `T-0006` 周度资金费率组合，并走冻结白名单 `evaluate_signal_admission(mode="precommitted_pool")` 检验 `H-0009 -> ("0030", "T-0006")`（严格仅基于冻结 `T-0006` 原版，探索试验 `verdict = None`）。
  - **已按模型 B 第 23 轮 B1 方案 A 重写 `simulate_band_executions` / `build_executions`**：逐合约状态机真实模拟 1% 不交易区间（建仓/清仓/反手必成交；同向偏离 `< 1%` 时保留实际漂移持仓并跨期累积漂移，毛收益、资金费与成交腿均来自同一真实持仓路径，`band = 0` 逐期与冻结 `T-0006` 对齐至 `1e-12`，`band > 0` 逐期与实际持仓传入 `engine.portfolio_returns` 对齐至 `1e-12`，完整复现模型 B 单合约 12 周场景：4 笔成交、换手 `0.0865`、毛收益 `0.05172`）。
  - 并列输出 4 条 `$1k–$50M` 固定本金容量曲线，并明确区分冻结原版与预登记变体：① `frozen_t0006_protocol_taker`（冻结 `T-0006` 原版 `band=0`）；② `variant_band_1pct_protocol_taker`（预登记 1% 不交易区间变体，非冻结 `T-0006`）；③ `variant_band_1pct_empirical_spread_taker`（同变体 + 探索集全样本实测 Abdi-Ranaldo 中位半价差压力，已注明 N1 全样本估计）；④ `variant_band_1pct_maker_reference`（同变体 + 2 bps 挂单参考，已注明 N5 假设 100% 成交且无逆向选择）。
- **3. 任务 B（`$0` 协助拍板商业 ETF 数据采购）：`T-0009`（`src/sqp/research/studies/u2_proxy_stress.py` + 草稿假说卡 `registry/hypotheses/H-0011.toml`）**：
  - 严格只读 U2 探索段（`knowable_time <= 2015-12-31T23:59:59Z`，零触碰 2016–2023 确认段与 2024–2026-11 金库段），全程显式标注 `proxy_only_not_real_etf = True`。
  - 三轨输出：① 1926–2015 Kenneth French 百年美股 TSMOM 代理 vs 买入持有（含大萧条/1970s 滞胀/互联网泡沫/2008 危机/2010–2015 QE 五大体制）；② 1993–2015 U2 美股 + 严格滞后久期/凸性合成 10 年美债统一模型，全部经 `pit.risk_free_returns` 取同源 3M CMT，并列输出 `0% vs 30%` 非美股息预扣税（注 N4：美债 ETF 合格利息收入 QII 在美国税法下可能免扣，30% 为保守上限）× 三种闲置现金（`ibkr_cash`/`tbill_etf`/`tbill_direct`）× 1 倍/2 倍成本 × 10 bps 合成管理费容量套件；③ 49 行业广度 TSMOM 探索段边际贡献预演（强传 `expected_risk_free_sha256`；注 N3：探索预演传 `existing_family_roles={}`，将来正式准入必传真实家族角色表）。
- **运营备忘（模型 B 第 23 轮 N2）**：未来启动确认段/金库段 U2 正式试验时，试验卡中须通过 `@YYYYMMDD` 显式钉住 Kenneth French 快照日期以确保长期可复现。
- **踩到的坑（均已通过测试与模型 B 第 23 轮拦截并修复）**：① 探索试验 `Outcome.verdict` 必须为 `None`；② `engine.summarize` 不含 `total_return`，已补 `_summarize_with_total`；③ 主动封堵 U1 探索段跨宇宙读取 `kenneth-french/*` 泄露 U2 确认段的漏洞；④ 按模型 B 第 23 轮 B1 将“只滤成交腿不改持仓”升级为真实状态机不交易区间执行模拟。

**下一步**
- 将 **第 24 轮极小复审包（`review_package_b24_pr49_b1.md`，仅 3 文件增量 `93db340..HEAD`）** 交模型 B 复核 B1；
- 模型 B 签字放行后，所有者在 GitHub 上用 **`Create a merge commit`** 合并 PR #49；
- 合并进 `main` 后，所有者在 GitHub Actions 手动触发 `.github/workflows/trial.yml`（或等待 UTC `01:23` 定时）依次跑 **`T-0008`** 与 **`T-0009`**，由云端 `strict` 沙箱在真实私有桶数据上生成 `derived/trials/T-0008/` 与 `derived/trials/T-0009/` 完整报告；随后按真实容量曲线与代理税后结果拍板：**① 是否采纳 `H-0009` 正式验收 G4 真实容量门槛；② 是否采购商业美股 ETF 数据源（Sharadar SFP / Norgate Platinum）进入 U2 真实 ETF 统一模型**。

## 2026-12-07（PR #48，决策 0045，叠在已签字 PR #47 之上）· Antigravity · 闭合模型 B 第 21 轮硬性前置 R4（准入/自评强制无风险利率）与 R5（门禁 E 必填 `risk_free_sha256`）

**进展**
- **PR #46（决策 0044）已合入 `main`（`061fb94`）**；**模型 B 第 21 轮复核（`review_result_b21_pr47_r1_r2.md`）正式签字同意合并 PR #47（`589fc3d`）**（R1、R2 #1、R3 全部闭合），并提出启动 G4 第 2 步真实研究前的两项硬性前置 **R4、R5** 及两项文档说明 **N2、N3**。
- 严格遵守铁律“已签字 PR 绝不追加新提交”，保持 PR #47（`589fc3d`）一字未动，在其上新建分支 `antigravity/g4-r4-r5-mandatory-rf`（PR #48，零改动任何冻结文件），立 **[决策 0045](decisions/0045-g4-mandatory-rf-for-admission-and-gate-e.md)** 并一次性闭合全部 R4、R5、N2、N3：
  1. **R4（准入与统一模型统计口径强制无风险利率，`src/sqp/research/model.py`）**：`evaluate_signal_admission(mode="marginal_contribution")` 强制校验 `run_settings.risk_free_sha256` 为合法 64 位 SHA-256（为 `"none"` 或非法值立即 `ValueError`）；`combine_sleeves(..., risk_free_returns=None)` 时全部四项统计输出（`skill_total_returns`、`skill_excess_returns`、`skill_stressed_excess_returns`、`evaluation`）统一失败即停为 `None`（跨全部本金档位）。
  2. **R5（门禁 E `excess_over_risk_free` 强制 `risk_free_sha256`，`src/sqp/research/replay.py`）**：`prepare_adjudication_inputs` 在 `excess_over_risk_free` 下将 `risk_free_sha256` 升级为必填字段（省略、`None`、`""`、`"none"` 或与运行器冻结 3M CMT 不一致一律 `ValueError`）；`build_returns_document` 与新提交进程外重放 `_recompute_in_current_process` 同步强制校验合法且一致的 `study_risk_free_sha256`（历史旧提交裁决仍按原 `code_commit` 重放，完全兼容）。
  3. **N2 & N3 文档与规程同步**：在 `SleeveSeries` docstring 写明 R3 的单期涨跌 `≤ 100%` 适用前提（N2），在 `_hash_sleeve_series` docstring 写明 R1 覆盖全部 14+6 字段以锁定数据快照（N3），同步更新 `docs/protocol.md` §5/§7 与 `docs/decisions/README.md`。
  4. **测试补齐**：`tests/test_unified_model.py` 复现模型 B `r4.py` 零技能国库券现金吸收器攻击（缺 rf 报错且 `evaluation is None`，传 rf 跨 `$2k/$3k/$1M` 一致拒收）；`tests/test_gate_e.py` 更新 `T-0002` 并补充 25% 虚高 rf 省略指纹拒收、端到端 `run_trial` 拒收及 `returns.json` 删改 `study_risk_free_sha256` 重放拦停测试。

**下一步**
- 所有者先在 GitHub 上确认 PR #47 显示 `into main` 且 CI 双绿后，用 **`Create a merge commit`** 合并已签字的 **PR #47（`589fc3d`）**；
- 将 **第 22 轮极小复审包（`review_package_b22_pr48_r4_r5.md`）** 交模型 B 复核 PR #48；签字合并后立即全面展开 **G4 第 2 步（`$0` 成本）**：① `H-0009`（`T-0006`）冻结白名单 `precommitted_pool` 准入 + 第一条真实数据容量曲线与最佳资金区间（直冲 G4 验收）；② U2 百年零成本代理双税制 × 三闲置现金口径压测。

## 2026-12-07（PR #47，叠在已签字 PR #46 之上）· Antigravity · 闭合模型 B 第 20 轮全部后续项 R1、R2（含运行器机器校验）与 R3

**进展**
- **模型 B 第 20 轮复核（`review_result_b20_pr46_b4.md`）正式签字同意合并 PR #46（`ca7f4c1`）**，B4 及 S1/S2/S3/N1 全部闭合；同时给出 3 项非阻塞加固项 **R1、R2、R3**，建议将 R1/R2 作为 G4 第 2 步的第一个小 PR 在真实信号准入前合并。
- 按 AGENTS.md §4“别让项目空等”，保持已签字的 PR #46（`ca7f4c1`）一字未动，在其上新建分支 `antigravity/g4-r1-r2-admission-and-rf-binding`（PR #47，零改动任何冻结文件），一次性完成 **R1、R2（两条全做）与 R3**：
  1. **R1（基线槽位内容指纹全锁，封死 P7 偷改原有槽参数/数据漂移）**：`model.py` 新增 `_hash_sleeve_series` 对 `SleeveSeries` 全部字段（浮点按 `.17g`）取 SHA-256，写入 `UnifiedRunSettings.sleeve_fingerprints`；`evaluate_signal_admission(mode="marginal_contribution")` 强校验基线每个槽在增强组合中均存在且指纹逐位一致（修改 `risk_budget`、修订收益或删槽一律 `ValueError`）。
  2. **R2（双保险消除无风险利率缺省与错配）**：① `combine_sleeves(..., risk_free_returns=None)` 时 `UnifiedModelResult.skill_total_returns` 置为 `None`（与 S3b 对齐，失败即停）；② `model.py` 导出共享函数 `hash_risk_free_series` 并为 `TsmomSleeveResult` 补 `risk_free_sha256`；`replay.py` 在 `prepare_adjudication_inputs` 与进程外重放 `_recompute_in_current_process` 中，对 `excess_over_risk_free` 上报的 `risk_free_sha256` 机器核验与运行器冻结 3M CMT 序列逐期一致（错配或 `"none"` 一律拒收）。
  3. **R3（廉价边界防线）**：`SleeveSeries.__post_init__` 对含 `internal_invested_weights` 的槽位追加 `|returns[t]| <= internal_invested_weights[t] + 1e-12` 校验，拦截 `1e-9`/`1e-6` 微小权重现金吸收器绕过。
  4. 补齐 `tests/test_unified_model.py`（R1 P7 改 `risk_budget`/改收益/删槽、R2 #1/#2、R3 `1e-9`/`1e-6`）与 `tests/test_gate_e.py`（R2 #2 运行器核验通过与错配/`"none"` 拒收）。

**下一步**
- 所有者先用 **`Create a merge commit`** 合并已签字的 **PR #46（`ca7f4c1`）**；
- 将 **第 21 轮极小复审包（`review_package_b21_pr47_r1_r2.md`）** 交模型 B 核对 PR #47（仅看 R1/R2/R3），签字后合并 PR #47，随即全面展开 **G4 第 2 步（`$0` 成本 U2 百年免费代理压测 + `H-0009` 真实容量曲线与准入）**。

## 2026-12-04（PR #46 终稿，决策 0044，G4 盈利主线第 1 步）· Antigravity · 闭合模型 B 第 19 轮唯一阻塞项 B4 及全部建议项（S1/S2/S3/N1）

**进展**
- **模型 B 第 19 轮复核（`review_result_b19_pr46_b3.md`）确认**：第 18 轮阻塞项 **B3** 本身已闭合（现金吸收器在 `$3k/$10k/$1M` 三档全被拒且增量完全相同，TSMOM 恒等式误差 `3.5e-18`）；指出最后 1 个小阻塞项 **B4**（`< $3,000` 小资金持仓上限会截断活跃槽位，令 `skill_*` 与 `evaluation` 在 `< $3,000` 时仍随本金和槽位字母序变化）与 3 项加固建议（**S1、S2、S3**）及 1 条备忘（**N1**）。
- 已在 PR #46（`antigravity/g4-unified-model-costs-capacity-admission`）一次性闭合 **B4** 与 **S1、S2、S3、N1**：
  1. **B4（统计口径不受小资金持仓上限影响）**：`combine_sleeves` 当 `cap < config.small_capital_threshold_usd` 时，以标准组合（`capital_usd = config.small_capital_threshold_usd`, `idle_cash_model = "risk_free"`）计算 `skill_total_returns`、`skill_excess_returns`、`skill_stressed_excess_returns` 与 `evaluation`，同时账户层 `weights_history`、`executions` 与 `net_*` 继续完整保留 `< $3,000` 最多 5 槽上限。
  2. **S1（杜绝收益口径声明不一致导致无风险利率双计）**：`SleeveSeries.__post_init__` 强校验 `internal_invested_weights[t] == 0` 时 `returns[t]` 必须为 `0.0`（S1b）；`config/protocol.toml [admission]` 新增冻结白名单 `self_financing_families = []`（U2 阶段为空），`evaluate_signal_admission` 拒收新增的未列白名单 `is_long_only = False` 槽位（S1c）；在 docstring 与决策 0044 写明未计入已投资部分不得含无风险利率（S1a）。
  3. **S2（准入强核对运行设置一致）**：新增 `UnifiedRunSettings` 记录模型配置、单边成本率、压力倍数、无风险利率 SHA-256 指纹与 `non_long_only_sleeves`，`evaluate_signal_admission` 遇基线与增强结果设置不一致直接报错失败即停。
  4. **S3（门禁 E 总收益口径全覆盖）**：`UnifiedModelResult` 新增 `skill_total_returns` 供多槽组合上报门禁 E（严禁用 `net_total_returns`，S3a）；`TsmomSleeveResult.total_returns_idle_at_rf` 在 `risk_free_returns = None` 时返回 `None` 失败即停，并写明须与运行器冻结 3M CMT 逐期一致（S3b）。
  5. **N1 与测试**：决策 0044 记录第一层回撤熔断使用 `risk_free` 影子净值，将来 G5+ 模拟/实盘须复用同一影子净值；补齐 7 槽 25 次不变性、P3 现金吸收器 `$2,999/$3k/$10k` 及改名不变、`$2,999` 账户持仓 `≤ 5` 槽，以及 S1b/S1c/S2/S3a/S3b 全套回归单测。

**下一步**
- 交付 **第 20 轮小复审包（`review_package_b20_pr46_b4.md`）** 交模型 B 核对 B4 及 S1–S3，签字放行后所有者用 `Create a merge commit` 合并 PR #46。
- 按所有者已拍板的 **选项 1**，紧接启动 **G4 盈利主线第 2 步（`$0` 成本）**：
  1. 跑 U2 百年零成本代理压测（Kenneth French 1926+ 股票 + 美国财政部 1990+ 利率曲线 + `tsmom_sleeve_returns` + 双税制 × 三闲置现金口径容量曲线，严格标注代理口径、不与真实 ETF 混算）；
  2. 完成 `H-0009`（`T-0006`）的冻结白名单 `precommitted_pool` 准入并产出第一条真实数据容量曲线与最佳资金区间，直冲 G4 验收。

## 2026-12-03（PR #45 终稿，决策 0043，G4 门禁 E）· Antigravity · 合入最新 `main`（PR #44/0041 + PR #43/0042），补齐模型 B 第 15 轮 R1–R4 与顺延改号 0043

**进展**
- **前置已全闭**：**PR #44（决策 0041，门禁 D）** 与 **PR #43（决策 0042，门禁 B′）** 均已按合并提交合入 `main`（`3ae02f5`），门禁 D 与门禁 B′ 正式关闭。模型 B 第 15 轮确认 PR #45 的 **E1（与 `exchange_calendars` 4.13.4 逐日核对 8,539 天 0 差异）、E2、E3、E4 全部一次闭合**，仅要求合并前补齐 E5 的 **R1–R3**、补写 **R4** 完整信任边界并改号为 `0043`。
- 已将 PR #45 基准切换为 `main` 并通过纯合并提交 `git merge origin/main` 合入最新主分支，一次性完成全部 R1–R4、修复 GCS 重放配置读取并顺延改号为 **[决策 0043](decisions/0043-gate-e-runner-binding-and-replay.md)**：
  1. **R1（当前 `main` 父进程亲自比对，不信任子进程自报）**：`src/sqp/research/replay.py` 隔离导出提交子进程改为只重算并输出规范 `verdict.json` 原文字节（`verdict_bytes_b64`，不再读取存档 `verdict.json`、不再输出 `"ok": true`）；由当前 `main` 上的父进程亲自读取存储 `verdict.json`、`completed.json`、`returns.json`，逐字节断言一致并亲自核对全部 SHA-256（`verdict_sha256`、`returns_sha256`、`adjudication_inputs_sha256`、`protocol_sha256` 等）。同时修复子进程 GCS 模式误调 `config.load_storage` 的隐患，改为 `storage.load_config(...)` + `GcsStore(bucket, project_id)`。
  2. **R2（核验 `code_commit` 属于 `origin/main` 历史）**：导出提交树前强制执行 `git merge-base --is-ancestor <code_commit> refs/remotes/origin/main`，并新增 `--expected-commit` 供工作流绑定 `GITHUB_SHA`；非 `origin/main` 祖先提交立即拒绝。
  3. **R3（工作流自动执行重放验真）**：解锁并更新 `.github/workflows/trial.yml`（SHA-256：`f97c224b1450be244a174a61e3ea099936e58b6408c63360038878c96ace18ca`），为 checkout 加 `fetch-depth: 0`，并在“跑试验”后紧接新增自动步骤 `uv run sqp trial replay --post-run --expected-commit "$EXPECTED_COMMIT" -- "$TRIAL"`（受保护普通分段单卡/定时批量均自动重放，不一致即令工作流失败；非受保护分段自动跳过）。
  4. **R4（完整信任边界 + `stressed_cost_multiplier` 核对）**：在决策 0043 第 7 条逐项补齐研究代码当前自报的全部裁决输入（主收益、压力成本与倍数、参数扰动、PBO、净敞口、卡内多臂序列）及后续演进计划；确认 `verdict.py` 已硬校验 `stressed_cost_multiplier >= max(规程下限, 假说卡下限)` 并在 `test_gate_e.py` 补充端到端拒收测试。
  5. **4 份解锁冻结文件最终 SHA-256**：`config/protocol.toml`（`afc33893...`）、`registry/universes/U1.toml`（`4d1a5115...`）、`registry/universes/U2.toml`（`bb013004...`）、`.github/workflows/trial.yml`（`f97c224b...`），零改动任何宇宙分段或暴露声明，对门禁 D（`0041`）与门禁 B′（`0042`）零改动。

**下一步**
- 提交 **第 16 轮小复审包** 交模型 B 复核 R1–R4 与改号 `0043`；签字放行后所有者以 `Create a merge commit` 合并 PR #45，正式关闭 **门禁 E**，此后全面展开 G4 真实盈利主线（U2 ETF 数据源采购下载 + 统一模型 + 双端成本与小资金容量曲线）。

## 2026-12-03（PR #43，决策 0042，G4 门禁 B′）· Antigravity · 关闭 U2 下载日线前硬门禁 B′-1 至 B′-5（零下载 ETF 价格前提下补齐 64 族官方历史指数全名与 4 项代码加固）

**进展**
- **PR #41（决策 0039）与 PR #42（决策 0040）均已合入 `main`（`664346f`）**，决策 0038 条件 A、B、C 全部正式关闭；GitHub Actions `gate / rules`（`pull_request_target`）策略已永久修复并通过。
- 在**仍未下载任何 U2 ETF 日线价格数据**的前提下，逐项闭合模型 B 第 14 轮 §3.2 确立的全部五项门禁 B′：
  1. **B′-1（`config/u2_slots.toml` v2，新 SHA-256：`5eb612f4c4adb5c7c868f56122b164442f54631c7dfd6a3ab6a64091d6f80e78`）**：按 [决策 0042](decisions/0042-u2-slot-historical-names-and-b-prime.md) 解锁更新，为既有 64 族补齐 1993 年以来经 SEC 文件与指数商公告证实的官方历史名称（Lehman / Barclays Capital / Barclays / Bloomberg Barclays / Merrill Lynch / BofA Merrill Lynch / ICE BofAML / Salomon / Citigroup / GS $ InvesTop / iBoxx $ / London P.M. Fix / DJ-AIG / GSCI / Deutsche Bank Liquid Commodity Index / CRB / Dow Jones Wilshire / S&P-BARRA / S&P-Citigroup / NAREIT / VNQ 2018 过渡指数等），**零新增族（仍精确 64 族）、零挪槽位（仍精确 12 槽）**；
  2. **B′-2（`src/sqp/data/u2_slots.py`）**：`normalize_benchmark_index_name()` 在 NFKC **之前**剔除 `®`、`™`、`℠`（防止 `™`/`℠` 展开成字面 `tm`/`sm`）；
  3. **B′-3**：生产默认 `allow_direct_family_id=False`，缺省 `benchmark_index_name` 一律报错失败即停，彻底封死仅填 `benchmark_family` 绕过 S5 精确名称表的路径；
  4. **B′-4**：`config/u2_slots.toml` 新增并强校验 `inception_date_basis = "first_us_exchange_trading_day"`（如 SPY `1993-01-29`）；`select_slot_leaders()` 的起点早于上市日校验收窄至 `ever_slot_syms`，1990 年封闭式基金等不合格品种不再误中断选品；
  5. **B′-5**：新增 `_validate_interval_continuity()`，强制每只产品在有效交易日历内连续覆盖无缺口（支持跨周末/法定假日相邻交易日首尾相接），任何 1 天缺口、起点缺口或提前终止均直接报错失败即停。
- `tests/test_u2_slots.py` 新增 B′-1 至 B′-5 全覆盖回归测试（含模型 B 第 14 轮全部 18+ 历史名称、商标符号、绕过攻击、1990 封闭式基金与 SPY 1 天缺口攻击）。

**下一步**
- 与同轮 **PR #44（门禁 D：所有者已拍板的选项 A `EWC ν = 12` + `t_mech = 2.85`）** 及 **PR #45（门禁 E：E1–E5 + E5 进程外重放裁决）** 合并打包交模型 B 第 15 轮独立复核。
- 本 PR 合并前继续严格遵守红线：**不下载任何 U2 ETF 日线价格数据**。

## 2026-12-03（PR #44，决策 0041，G4 门禁 D）· Antigravity · 落地所有者选定方案 A：`EWC ν=12` 低频长期方差下限 + `t_stat_with_mechanism = 2.85` + 慢变 0.50% 2,000 轮 CI 回归

**进展**
- **前置已闭**：PR #41（决策 0039）与 PR #42（决策 0040）已合入 `main@664346f`，关闭决策 0038 条件 A、B、C；已先向所有者提交完整门禁 D 全网格校准对比表（2,000 轮全网格 + 4,000 轮双独立种子复核），所有者明确拍板选定 **方案 A**（`EWC ν=12` + `t_stat_with_mechanism = 2.85` + `mechanism_exception_max_ewc_lrr = 2.0`，不引入 8 分块 IM）。
- **核心改动（零新增第三方依赖）**：
  1. `config/protocol.toml`（由 [决策 0041](decisions/0041-gate-d-ewc-variance-floor.md) 显式解锁，**新 SHA-256：`16396eb750ec3a0486831f9f5b84db8e899f250d108038359bd3408f9ab9aa03`**）：`statistic_basis = "bartlett_ewc_floor_hac"`、`t_stat_with_mechanism = 2.85`、`ewc_long_run_variance_nu = 12`、`mechanism_exception_max_ewc_lrr = 2.0`。
  2. `src/sqp/research/engine.py`：新增 `ewc_long_run_ratio(values, nu)`（LLSW 2018 等权余弦长期方差比，缓存余弦基，强制下限 1.0）。
  3. `src/sqp/research/calibration.py`：`evaluate_return_series(..., ewc_nu=...)` 用 `max(lrr_bartlett, lrr_ewc)` **同时**折算 `t_stat_hac` 与 `dsr_hac`，并在 `SeriesEvaluation` 中分别保留 `bartlett_long_run_ratio` 与 `ewc_long_run_ratio`。
  4. `src/sqp/research/verdict.py`：`load_protocol_spec` 强制校验 4 项新配置并拒绝旧 `"bartlett_hac"`；`adjudicate_protocol` 透传 `ewc_nu` 并在机制降档中追加 `LRR_EWC(12) > 2.0` 拦截条件，`ProtocolVerdict` / `to_dict()` 完整留痕。
  5. 测试与文档：`tests/test_engine.py`、`tests/test_calibration_and_gates.py`、`tests/test_registry.py`、`tests/test_verdict.py` 补齐 EWC 公式核对、慢变正弦波对抗拦截与 `test_production_verdict_slow_drift_fwer_regression_2000_reps`（2,000 轮实跑生产函数，断言 95% Wilson 上界 `< 5%`）；同步更新 `docs/protocol.md` 与 `docs/decisions/README.md`。

**下一步**
- 本 PR 与 **PR #43（门禁 B′）**、叠在本分支之上的 **PR #45（门禁 E，E1–E5 + E5 进程外重放裁决）** 打包送 **模型 B 第 15 轮统一独立复核**。
- 待模型 B 签字放行后，若 PR #43 先合入占用 `0041`，则按合并提交规则把 `origin/main` 合入本分支与门禁 E 分支并将决策编号顺延（`0041 → 0042`、`0042 → 0043`）后再合并；在门禁 B′、D、E 全部合并前，继续严守**零下载 U2 ETF 日线价格**与**不出真实受保护分段裁决**两条红线。

## 2026-12-03（PR #42 终稿，决策 0040，G4 第 2 个 PR）· Antigravity · 修复模型 B 第 12 轮 B1–B2/S1–S5，按第 14 轮 §3.3 合并主分支并顺延改号为 0040（关闭条件 B，立新门禁 B′）

**进展**
- **PR #41（`228dafb`，决策 0039）已合入 `main`（`c8a589e`）**；**模型 B 第 14 轮复核（`review_result_b14_final_pr41_pr42.md`）签字放行**：确认 PR #42（`ae6a1f1`）已闭合第 12 轮全部阻塞项 B1、B2a、B2b 与建议项 S1–S4，按 §3.3 合并 `origin/main` 并改号 0040（含补齐 B′ 文字）后即可直接合并，无需再整轮复审。
- 已严格按 §3.3 完成合并与 4 文件精准改号（未触碰 PR #41 的任何 `0039` 内容）：
  1. 先以纯粹合并提交 `git merge origin/main` 合入最新 `main`（保留两边交接记录与决策索引条目，绝不用 rebase）；
  2. 独立改号提交仅改动 §3.3 规定的 4 个路径：`config/u2_slots.toml`（仅改第 10 行为 `0040`，**新 SHA-256：`62573604ee4b105c989bf7b7b25c65c0eab789059ff15944773b5e63a348a43a`**）、`docs/decisions/0040-u2-12-slot-membership-freeze.md`（由 `0039` 改名改标题并在“后果”下补入 **B′-1 至 B′-5** 硬门禁）、`docs/decisions/README.md`（仅改槽位决策那一行）、`docs/agent-handoff.md`（仅更新 PR #42 本条目）。
- 完整修复回顾（`ae6a1f1`）：
  - **B1 + S1–S3（`src/sqp/data/u2_slots.py`）**：从 `U2.toml` 宇宙起点 `1993-01-29` 起跑并按交易日历计满 252 日（支持 `output_from` 100% 路径无关）、支持动态分段元数据与丧失资格强切、在任龙头 1–4 日停牌不暗降 1.25× 门槛、`protocol.toml` 绑定失败即停；
  - **B2a + B2b + S4 + S5（`config/u2_slots.toml`）**：冻结美债久期中点口径（20+ 年取 25.0，缺失/矛盾报错）、补齐 `NYSE_AMERICAN` 与 `AMEX` 等别名、收窄 3 个固收槽位确保久期同质（0–3M 国库券/闲置现金放在 12 槽之外）、固化 64 个基准族精确官方名称表。

**下一步**
- 所有者核对本次改号提交的 `Files changed` 正好为上述 4 个文件且云端 CI（`tests` + `rules`）双绿后，以 **`Create a merge commit`** 合并 PR #42，正式关闭决策 0038 **条件 B**。
- 合并后立即并行推进：
  1. **门禁 B′ PR（下载任何 U2 ETF 日线价格数据之前必须完成提审）**：新决策为 64 族补齐有公开公告/SEC 证据的 1993+ 历史指数名称（B′-1），并补齐 4 处代码修正（B′-2 去 `®/™/℠`、B′-3 生产元数据必填指数全名、B′-4 明确 `inception_date` 为首个交易日且仅查入槽成员、B′-5 拒元数据日期区间缺口）；
  2. **门禁 D 先交对比表由所有者拍板**：跑出 `ν ∈ {8, 12, 16}` 各自加/不加 IM 2.5% 的误报率与真信号（SR 1.0/1.5）通过率对比表，所有者选定后再写门禁 D 与门禁 E（E1–E5 + E5 进程外重放裁决，不扩写 E6）两个 PR 同包提审；
  3. **G4 赚钱主线照常并行**：统一模型 + 真实小资金双端成本与最佳资金区间曲线（含 0%/30% 股息税与闲置现金 0–3M 国库券停泊规则）+ 财政部/Kenneth French 零成本百年压测 + U2 ETF 数据源立项（下载价格等 B′ 关闭）。

## 2026-12-03（PR #41 终稿，决策 0039，G4 第 1 个 PR）· Antigravity · 修复模型 B 第 11 轮 B1–B3 及第 13 轮 M1–M2、C-1、C-3，正式立新硬门禁 D、E

**进展**
- **模型 B 第 13 轮复核（`review_result_b13_pr41_round2_pr42.md`）确认**：PR #41（`ed2631e`）已使第 11 轮 B1–B3 的原始攻击全部失效，2,000 轮纯噪声回归换 6 个独立种子 6/6 全过（合计 12,000 轮 **3.12%**），判定**改完 M1、M2 两处小改动后即可合并**，合并后决策 0038 **条件 A 与条件 C 按其硬要求正式关闭**；同时针对新发现的 5 类更深缺口（N1–N5：20 阶以外慢变依赖、同族副本替换、日频删日子、进程内伪造与前向反复偷看）确立新硬门禁 **D、E**。
- 已在 PR #41 内完成全部 **M1、M2、C-1、C-3**：
  1. **M1（准确修正表述并立新门禁 D、E）**：更新 [决策 0039](decisions/0039-verdict-hardening-and-lrr-guard.md) 与 `docs/protocol.md` 第 5 节，去掉“全部实测漏洞一次闭合”和“防挑子窗口”等夸大表述，明确写入：**门禁 D（EWC 慢变依赖方差下限校准）与门禁 E（运行器边界的日历对齐 E1、账本结果哈希核对 E2、实算超额收益/净敞口核验 E3、`run.py` 唯一裁决入口 E4 与全输入内容哈希 E5）全部关闭前，不得出具任何真实数据的确认/金库/前向裁决**。
  2. **M2（暂闭前向裁决）**：`adjudicate_protocol` 对 `segment == "forward"` 直接报错拒绝（待决策 0030 冻结计划最短前向长度与单次锁后再启用），并在 `tests/test_verdict.py` 补充单元测试。
  3. **C-1 & C-3**：蒙特卡洛种子改为仅由 `protocol_sha256` 单一派生（单测验证 1-ULP 收益微扰不改变种子与 $N_{\text{eff}}$）；`config/protocol.toml` 补齐 `min_evaluation_periods = 52` 仅作基础兜底的准确注释。

**下一步**
- 将 **PR #41（M1/M2 已修）** 与 **PR #42（`ae6a1f1`，第 12 轮 B1–B2 与 S1–S5 已全修、云端 `ci / tests` 1m42s 绿灯通过）** 合并打包交 **模型 B 一次性签字**。
- 合并顺序（严格遵守 `AGENTS.md` 第 3 节，只用合并提交 `git merge`，绝不 rebase）：所有者**先合并 PR #41（正式占用决策 `0039`）** → 我立即在 PR #42 分支 `git merge origin/main`，按模型 B 清单将 PR #42 全部 6 个文件 8 处 `0039` 顺延改号为 **`0040`** 并解开两行冲突 → 所有者合并 PR #42（关闭条件 B）。
- 条件 A、B、C 全闭后，立即双线推进 G4 核心赚钱底座：① **统一模型 + 真实双端成本/小资金容量曲线（含 0%/30% 股息税与闲置现金 0–3M 国库券单独泊车规则）+ U2 百年零成本代理压测 + U2 ETF 数据源立项**；② 在出具首次真实受保护分段裁决前落地精简后的 **门禁 D（EWC 方差下限）+ 门禁 E（直接放在受信运行器 `run.py` 与存储桶锁上）**。

## 2026-12-02（PR #40，决策 0038）· Antigravity · G3 验收通过，`STAGE` 正式进入 G4（附带三项硬条件）

**进展**
- **PR #39（`1c2862f`，决策 0037，含模型 B 第 10 轮全部 S1–S7 修订）已由所有者合并进 `main`**，`config/protocol.toml`、`docs/g3-calibration.md`、`scripts/g3_calibration.py` 与三分支保守止损标定全部生效。
- 提交 **PR #40（`antigravity/g3-accepted-enter-g4`）** 正式验收 G3 并将 `STAGE` 推进至 **G4（统一模型、成本、容量）**：
  1. `STAGE`：`G3` → `G4`；
  2. 新增 **[决策 0038](decisions/0038-g3-accepted.md)**，原样写入模型 B 第 10 轮报告第 5 节的 **3 项硬条件**：
     - **条件 A（G4 第一个 PR）**：新建唯一生产裁决函数，全部门槛从 `config/protocol.toml` 读取（代码零写死），复用 `evaluate_return_series` + `effective_trials_from_corr`（`mc_draws` 取自配置），并配 CI/每晚定时对生产函数跑最坏格（U2 AR(1) 机制档）≥ 1,000 轮纯噪声回归测试，断言 95% Wilson 上界 < 5%；
     - **条件 B（下载任何 U2 ETF 日线前）**：结转决策 0034 承诺，按基准指数族/资产类别机械冻结 U2 12 槽位归属表；
     - **条件 C（强自相关边界）**：评估频率收益滞后 1 阶自相关 > 0.30（约长期方差比 > 2）的策略禁止使用 `t ≥ 2.5` 降档，只能使用默认 `t ≥ 3.0`。
  3. 同步更新 `docs/decisions/README.md`、`docs/roadmap.md`（标注 G3 已验收、G4 为当前阶段并列出三项条件）与 `docs/lineage.md`，记录 G3 复杂度预算（`src/` 43 文件 / 14,704 行，运行时依赖仍仅 2 个）。

**下一步**
- 所有者以 **`Create a merge commit`** 合并 PR #40，正式进入 **G4**（时间盒 3 周：2026-12-02 至 2026-12-23）。
- **G4 第 1 个 PR（条件 A + 条件 C 生产落地）**：实现唯一生产裁决函数（`config/protocol.toml` 驱动、含强自相关 `> 0.30` 禁用降档与试验合计公式）+ 纯噪声回归测试（最坏格 ≥ 1,000 轮，断言 Wilson 上界 < 5%）并接入 CI/定时任务。
- **G4 第 2 个 PR（条件 B + G4 准入/成本/容量骨架）**：在下载任何 U2 ETF 日线前按基准指数族机械冻结 U2 12 槽位归属表，并同步落地统一模型、双端成本/容量曲线与 `H-0009` 准入/前向门槛（决策 0030）。

## 2026-12-02（PR #39，决策 0037，含模型 B 第 10 轮 S1–S7 全量修订）· Antigravity · G3 规程阈值定稿、5,000 轮纯噪声校准留痕与 C6 十项确定性门禁冻结

**进展**
- **PR #38（决策 0036）已由所有者合并进 `main`（`e8b246a`）**，`STAGE` 正式进入 **G3（元研究校准）**。
- **模型 B 第 10 轮独立复核签字**（`review_result_b10_pr39_g3_acceptance.md`）：零阻塞项，独立 numpy 复测确认规则层满足 G3 验收（默认最坏 ≤ 1.6%、机制最坏 3.2%–3.8%，全低于 5%），并提出 S1–S7 及决策 0038 的 3 项附带条件。已在 PR #39 合并前**一次性把全部 S1–S7 与条件 C 硬参数全部落地并重跑校准**（**暂不改 `STAGE`**）：
  1. **S1（`mc_draws = 4000` 全链统一与重跑）**：`calibration.calibrate_null_thresholds` 默认 `neff_draws = 4000`、`sqp calibrate` 新增 `--neff-draws`（默认读取 `config/protocol.toml`），并按 `mc_draws = 4000` 重跑全部 12 格 5,000/2,000 轮严格 FWER（默认最坏 **1.52%**、机制最坏 **3.26%** `[2.80%, 3.79%]`，与模型 B 独立 numpy 复测 3.2%–3.8% 精准吻合）。
  2. **S2 & 条件 C（删虚线、立硬边界）**：从 `config/protocol.toml` 删除无约束力的 `deflated_sharpe_recommended_with_mechanism = 0.97`，直接冻结硬规则 `mechanism_exception_max_lag1_autocorr = 0.30`（滞后 1 阶自相关 > 0.30 禁降档，必须用 `t_hac ≥ 3.0`）。
  3. **S3（统一按评估频率计期）**：`config/protocol.toml`、`calibration.py`、`cli.py` 与 `docs/protocol.md`（§5/§9）统一改为 `drop_best_periods = 2`（去掉收益最好的 2 期）。
  4. **S4（补齐 4 处冻结口径）**：`[ewma]` 单位由 `*_days` 改为 `*_periods`（`evaluation_periods`）；`[kill_switch]` 明确 `post_horizon_policy = "recalibrate_and_reset_cusum"` 与组合 `3.5σ` 硬回撤熔断的 $\sigma$ 定义、窗口、期限、低自相关组合适用范围与触发动作；`[provisional_benchmark]` 绑定 12 槽位 ID（`us_large_cap_equity` / `us_intermediate_treasury`）与 2003-07 真实中债 ETF 满 252 日前不混算政策。
  5. **S5（100% 一键可复现脚本入库）**：提交 `scripts/g3_calibration.py`，读取冻结 `config/protocol.toml` 逐字复现 `docs/g3-calibration.md` 全部四张表（§1 + §2）。
  6. **S6（三分支保守止损标定 + 失败即停）**：`gates.calibrate_cusum_conservative` 升级为三分支取严（块长 30 平稳块自助法 + lag-1 AR(1) + 250 期 Bartlett LRR 等效 AR(1)），最短样本抬至 `>= 10 * avg_block_length`（300 期），`phi > 0.90` 直接报错拒绝静默截断。
  7. **S7（试验合计公式写死）**：`config/protocol.toml` 与 `docs/protocol.md` §6 明确写死 `N = 继承（按领域独立）+ 同宇宙同分段有收益序列本代试验 MC 等价数 + 缺收益序列本代试验数（独立）`。

**下一步**
- 所有者以 **`Create a merge commit`** 合并 PR #39。
- PR #39 合并后，立即立 **决策 0038**，原样写入模型 B 报告第 5 节的 **3 个条件**（A：G4 首 PR 生产裁决唯一函数接线 + ≥1,000 轮最坏格纯噪声回归测试；B：结转并在下载任何 U2 ETF 日线前冻结 12 槽位归属表；C：滞后 1 阶自相关 > 0.30 策略禁用 `t ≥ 2.5` 降档），正式验收 G3 并将 `STAGE` 推进至 **G4**。

## 2026-12-02（PR #38，决策 0036）· Antigravity · G2 提前 7 天验收通过，`STAGE` 正式进入 G3

**进展**
- **2026-12-02 币安 `2026-11` 永续月表全线就绪**：`data-sync`（run `46881826333`）拉下并建成 `um-klines-1h`（641,911 行）、`um-mark-1h`（644,873 行）与 `um-funding`（均覆盖 `2020-01` 至 `2026-11`，共 83 月、0 缺月）。
- **PR #32（`H-0010` / `T-0007`）合并进 `main`（`1acd3ee`）并完成严格沙箱盲复现验收**：
  - 合并前逐字节核实全部 9 个锁定核心文件指纹与 `main` 一致；
  - 云端 `trial` 工作流（run `46889718825`，2026-12-02T13:17:32Z）在 Linux 内核低权用户 `sqp-study` 严格隔离沙箱（`isolation = "strict"`）下 49 秒一次跑通，直接输出 **`判定：一致`**（零边界性翻转、零行情数值泄露）。
  - 私有存储桶留痕指纹：输入 `c83b785b...`、结果 `160fbe95...`、报告 `c7605821...`。
- **提交 G2 验收与进入 G3 PR（决策 0036）**：
  - `STAGE`：`G2` → `G3`；
  - 新增 [决策 0036](decisions/0036-g2-accepted.md) 并更新 `docs/decisions/README.md`、`docs/roadmap.md`、`docs/lineage.md`（附 G2 复杂度预算：`src/` 14,556 行 / 2 运行时依赖，扣除提前建好的 G3 模块后 G0–G2 核心仅 11,320 行）；
  - 将 `registry/hypotheses/H-0010.toml` 状态更新为 `retired` 并记录 `status_history`。
- **G3 前置工作已就绪**：基于 `main@483907f` 已在纯合成噪声上跑完 5,000 轮高精度校准（U1、U2、高相关压力 $\rho=0.85$、5,000 路径自动止损开关），结果已就位，本 PR 合并后立刻开 G3 第一份 PR 定稿并冻结 `config/protocol.toml`。

**下一步**
- 所有者合并本 PR（`Create a merge commit`），正式迈入 **G3**。
- 进入 G3 后的第一份 PR：立决策 0037 定稿 `config/protocol.toml`（写入 5,000 轮纯噪声校准验证的 HAC 口径、`t_stat`/`deflated_sharpe`/季度与 C6 十项确定性门禁冻结参数）并交模型 B 独立复核签字验收 G3 → 随后直冲 G4（U2 百年零成本基线 + 统一模型与成本/容量曲线）。

## 2026-11-30（PR #37，决策 0035）· Antigravity · 上线 U2 零成本基础源定时同步与私有存储桶一键盘点工作流

**进展**
- **PR #34（`cca1899`）、PR #35（`2730d94`）、PR #36（`08bdd77`）已由所有者全部合并进 `main`**，`main` 云端 CI（run `46429424290`）全绿。
- 核实草稿 **PR #32**（`H-0010` / `T-0007`）对最新 `main@08bdd77` 仍保持 `MERGEABLE`（零冲突），`uv run sqp trial code-hashes btc_eth_001 --from-main` 9 个锁定核心文件指纹仍与批准 `#1` 逐字节一致。
- 紧扣 2026-12-01 U2 前向时钟启动与模型 B 第 9 轮 C2 建议，开出零冲突小 PR（**PR #37**，`antigravity/u2-base-sync-and-inventory-workflows`，**零改动任何 Python 代码、零触碰 9 个锁定文件、零触碰 `STAGE`/`config/`/`registry/`**）：
  1. **[决策 0035](decisions/0035-u2-base-sync-and-inventory-workflows.md)** 与 `docs/decisions/README.md`：按冻结规则明确列名授权新增两份工作流。
  2. **`.github/workflows/u2-base-sync.yml`**：每日 `01:23 UTC` 同步并建表美国财政部利率曲线（`us-treasury`），每周三 `02:37 UTC` 同步并建表 Kenneth French（`kenneth-french`），支持 `workflow_dispatch` 手动触发与 `--dry-run`；无密钥谷歌云联合身份认证，动作全钉提交哈希，参数全经环境变量与正则校验。
  3. **`.github/workflows/bucket-inventory.yml`**：仅手动触发的只读元数据盘点入口，默认检查 `2026-11` 月度表就绪状态与 `--inspect-gen1-dates`（Deribit/GEX 提交日期覆盖），将零行情数值摘要同步输出到 Actions 运行摘要卡（`GITHUB_STEP_SUMMARY`）。

**下一步**
- 所有者合并 PR #37（`Create a merge commit`）后，建议立刻在 GitHub Actions 页面手动点一次：
  1. `u2-base-sync`（`source=all`，把 1926/1990 零成本历史基线一次性入桶建表，从此明天 12-01 起自动按日更新）；
  2. `bucket-inventory`（一键查看 4.5 GB 余量、`2026-11` 就绪状态、东京 30 分钟缺口/停摆小时数与第一代 Deribit/GEX 日期覆盖）。
- **PR #32 继续保持草稿**，待 12 月初通过 `bucket-inventory` 看到 `2026-11：已就绪` 且复核 9 文件指纹无误后，解除草稿并合并开跑 `T-0007` 验收进 G3。

## 2026-11-29/30（PR #36，叠在 PR #35 上，模型 B 第 9 轮全部签字可合并）· Antigravity · 工具 B：只读私有存储桶覆盖度盘点（`sqp data inventory`，零交易数值）

**进展**
- 模型 B 第 9 轮复核（`review_result_b9_pr34_pr35_pr36_round2.md`）已对 **PR #34、PR #35、PR #36 全部签字“可合并”**（PR #36 零新问题；PR #34 3 条 S 项与 PR #35 2 条 S 项已顺手修完并入本栈，已合并最新 PR #35 `1a724af` 与 PR #34 `a51779f`），保持**零触碰 9 个锁定核心文件与任何冻结文件、零新增依赖、与草稿 PR #32 零冲突**：
  1. **`src/sqp/data/inventory.py` + `sqp data inventory` 命令**：
     - 严格遵守决策 0011，**不读取、不打印任何价格/收益/持仓量/资金费率/GEX 等市场数值**，仅统计元数据（空间余量、Vision 月表与 `--check-month`、东京 30 分钟窗口覆盖与精确缺口、第一代归档 Deribit/GEX 日期覆盖、U2 基础源覆盖）。
     - **C1（防 git 选项注入已修）**：`_inspect_bundle_commit_dates` 强制校验清单 `tip` 匹配 `^[0-9a-f]{40}$`（不匹配即拒绝），并在传入 `tip` 时使用 `--end-of-options`。
     - **C2（异常窗口显式上报已修）**：`TokyoDatasetCoverage` 新增 `anomalous_windows` 字段统计反向或零长度窗口（`t1 <= t0`），文本/JSON 报告均清晰标注。
     - **C3（录制器停摆提示已修）**：`TokyoDatasetCoverage` 新增 `stale_hours`（`now - latest_utc`，单位小时），一眼可发现东京录制器停摆。
  2. **`tests/test_inventory.py`**：补齐 C1（恶意 `--output=...` `tip` 拦截）、C2（反向/零长度窗口计数）与 C3（`stale_hours` 精确校验）回归测试。

**下一步**
- 按模型 B 签字建议，确认三条 PR 云端 CI 双绿后，所有者直接按顺序以 **Create a merge commit** 合并：**PR #34 → PR #35 → PR #36**（无需再走一轮完整复审）。
- 合并完成后立刻另开一个小 PR（附新增工作流决策记录）添加 **U2 零成本基础源定时同步工作流**（财政部每日、Kenneth French 每周），避免 `2026-12-01` 起前向观测的首见时间白白延迟。
- **PR #32 继续保持草稿**，待 12 月初币安 `2026-11` 月度归档入桶并复核一次 9 文件指纹后，解除草稿并 merge commit 合并开跑 `T-0007` 验收进 G3。

## 2026-11-29/30（PR #35，叠在 PR #34 上，含模型 B 第 8/9 轮复审修订）· Antigravity · 工具 A：U2 零成本基础源（美国财政部 + Kenneth French）只增同步与建表

**进展**
- 已合并最新 PR #34（`a51779f`），并按模型 B 第 8 轮独立审查与第 9 轮复核（`review_result_b9_pr34_pr35_pr36_round2.md`）完成 PR #35 全部阻塞与建议修订，保持**零触碰 9 个锁定核心文件与任何冻结文件、零新增依赖、与草稿 PR #32 零冲突**：
  1. **`src/sqp/data/u2_base.py`**：
     - **B1（跨年终版排序已修）**：新增 `_treasury_order` 将全年终版 `{year}.csv` 严格排在所有 `{year}_asof_{YYYYMMDD}.csv` 快照之后，杜绝 `.`（0x2E）小于 `_`（0x5F）导致跨年后终版永不建表。
     - **B2（落盘前校验 + 建表逐项隔离已修）**：`sync_us_treasury` 与 `sync_kenneth_french` 在写入只增存储前先完成完整解析校验（财政部要求 `Date` 表头且 ≥ 1 行，French 要求有效 ZIP 且 ≥ 1 行），彻底阻断 HTTP 200 错误网页变成永久毒丸；`BuildReport` 增加 `failed` 列表，建表循环逐项 `try/except` 隔离坏对象不连累其他年份/快照。
     - **S1 + 第 9 轮 S1/S2（冬令时缓冲 + 防修订前视首见时间 + 缺失清单失败即停已修）**：`_treasury_knowable` 统一改保守次日 `00:00Z`（19:00 EST / 20:00 EDT）；对 `2026-12-01` 起的 U2 前向观测，`_treasury_first_seen` 按 `(date, series, value)` 连续一致段追溯**当前值首次出现**的 `fetched_at`（若次日修订了前一日数值，新值自动采用修订后首次抓到的时间，彻底阻断修订前视）；`_manifest_fetched_at` 遇到坏行/缺字段不再静默跳过而是上报 `report.failed`，且任何前向日期（≥ 2026-12-01）拿不到清单 `fetched_at` 时**失败即停（拒绝退回规则时间）**。注（C1）：Kenneth French 历史回测（< 2026-12-01）使用的是所选快照的重构后历史版本，研究时须按快照 ID 固定版本并记入账本。
     - **C2（冲突重复行报错已修）**：新增 `_dedup_or_raise`，同日同序列同值去重，同日同序列不同值直接抛 `ValueError`，不再静默 `keep="last"`。
  2. **`src/sqp/cli.py`**：`sqp data sync-u2-base` 与 `sqp data build-u2-base` 在存在失败项或触顶时均打印明细并返回非零退出码 `1`。
  3. **`tests/test_u2_base.py`**：补齐跨年 3 步复现、修订值首见时间推进、前向缺失清单与坏清单行失败即停、HTTP 200 HTML 毒丸与坏对象隔离、冲突值报错全部回归测试。

**下一步**
- PR #34 → PR #35 → PR #36 合并后，立刻另开一个小 PR（伴随一份新增工作流决策记录）新增 U2 定时抓取工作流（财政部每日、Kenneth French 每周），避免 `2026-12-01` 起前向观测的 `fetched_at` 白白延迟。

## 2026-11-29/30（PR #34，含模型 B 第 8/9 轮复审修订）· Antigravity · G3 零冲突抢跑：纯噪声误报率校准引擎、有效独立试验数与 C6 确定性门禁构件

**进展**
- **PR #33（决策 0034 + 冻结 `U2.toml`）已合并进 `main`（`853e386`）**，`main` 云端 CI（run `46282904912`）全绿，U2 `2026-12-01` 前向时钟已在 12 月 1 日前干净锁盘。
- 核实待命草稿 **PR #32**（`H-0010` / `T-0007`）对最新 `main@853e386` 保持 `MERGEABLE`（零冲突），`uv run sqp trial code-hashes btc_eth_001 --from-main` 算出的 9 文件指纹仍与批准 `#1` 逐字节一致。
- 按模型 B 第 8 轮独立审查（`review_result_b8_pr34_pr35_pr36.md`）及第 9 轮复审（`review_result_b9_pr34_pr35_pr36_round2.md`）意见完成全部阻塞与建议修订（保持**零触碰 9 个锁定核心文件、零触碰任何冻结文件（含 `config/protocol.toml` 与 `STAGE`）、零新增外部依赖**）：
  1. **`src/sqp/research/calibration.py` + `sqp calibrate` 命令（G3 核心验收工具，纯合成数据，不计试验次数）**：
     - **B1 + S3 + 第 9 轮 S1 已修**：Jacobi 升级为特征值+特征向量完整分解（`symmetric_eigendecomposition`）且不收敛显式抛 `RuntimeError`；`conservative_trials` 改为**无上限封顶的蒙特卡洛最大值等价独立试验数**（独立分支改用精确数值积分 `_expected_max_z_iid`，取消 `N <= M` 封顶以覆盖 Slepian 负相关小族如“信号+反向”及 `M=2` 独立情形），已通过模型 B 35 例等相关、3 种区块簇与 `M=2` 负相关/独立全部校验；PR / 谱熵有效秩 / Li-Ji 仅作诊断字段。
     - **纯噪声误报率/族错误率校准器（`calibrate_null_thresholds`）**：覆盖 4 种零优势体制（`gaussian`、`fat_tail_t4`、`ar1_pos`、`fat_tail_ar1`+GARCH），复用 `engine.summarize` 同口径肥尾标准误与 Bartlett HAC，并采用精确连续 Lo(2002) HAC 修正的 `dsr_hac`（提示：G3 冻结 `config/protocol.toml` 前须跑 ≥ 2,000–5,000 轮）。
     - **S2 已修**：为 `engine.py` 端到端核验补齐前视金丝雀与收益错位金丝雀。
  2. **`src/sqp/research/gates.py`（模型 B C6 清单确定性门禁构件，已修第 8/9 轮全部 B/S 项）**：
     - **S4**：`ewma_correlation` 遇到退化/常数方差返回 `None`；显式权重对照误差 `≤ 1e-14`。
     - **S1 + C2**：`calibrate_cusum_thresholds` 新增 `ar1_phi` 与平稳块自助法（G3 冻结前可接入 Politis–White 自动块长并与 AR(1) 交叉取严）；`standardize_for_cusum` 返回 `(offset, z_series)` 且去除 `assert`。
     - **B2 + S6 + 第 9 轮 S2/S3**：`_canon_id` 增补严格 ASCII 白名单 `^[a-z0-9][a-z0-9._-]{0,63}$`（同时阻断零宽空格/ZWJ/BOM/软连字符/西里尔同形字）；严禁 `bool` 混入危机符号；`prior_role == "crisis_hedge"` 时若未传冻结规格或缺失该族一律**失败即停（fail closed）**。
     - **B3 + S7 + 第 9 轮 C3**：`apply_no_trade_band` 校验 `Σcurrent ≤ 1`，超 1 时仅从买入交易腿按比例扣减（区间内持仓分毫不动），削减后落到区间以下的碎额买入直接取消回到原仓位；换手字段统一为 `traded_abs = Σ|Δw|`。
     - **S5 + C3 + C4**：`check_modern_decay_floor` 禁负 `min_floor`；`check_cross_asset_breadth` 与 `check_regime_coverage` 校验 ID 唯一、非有限统计量记失败、`0 ≤ active ≤ total`，默认 `min_eligible_regimes = 3`。
  3. **`tests/test_calibration_and_gates.py`**：补齐全部第 8/9 轮回归与对抗测试。

**下一步**
- 交付复审包供模型 B 快速复核 PR #34（B1–B3、S1–S7）、PR #35（B1–B2、S1、C2）与 PR #36（C1–C3）；签字后依次以 `Create a merge commit` 合并 PR #34 → PR #35 → PR #36。
- **PR #32 仍保持草稿**，待 2026-12 月初币安 `2026-11` 月度归档入桶并复核一次 9 文件指纹后，解除草稿并合并跑 `T-0007` 验收进 G3。

**踩到的坑**
- 模型 B 第 8 轮复审抓出 3 个极有价值的真虫：① 谱熵有效秩（erank）在高相关族（ρ=0.85–0.95）会少算试验数导致 DSR 误报率翻倍，必须直接用蒙特卡洛最大值等价 N；② `apply_no_trade_band` 整体 `1/total` 缩放会破坏不交易区间约定，应只扣减买入交易腿；③ `ewma_correlation` 常数序列会产生浮点噪声相关系数，以及 CUSUM 在正自相关下高斯标定误杀率翻 3 倍。本轮已一次性根治。

## 2026-11-29（PR #32 草稿 + PR #33 含模型 B 复审修订）· Antigravity · G2 收尾待命、U2 第一性原理设计（决策 0034）与小团队降维边界

**进展**
- PR #31（`caabd8e`）已由所有者合并进 `main`，`main` 上的全量测试与治理检查（run `46176088397`，531/531 全绿）确认通过。
- 模型 B 完成对 PR #33（`772f1a9`）与 PR #32（`5fc7fda`）的独立审查（`review_result_b7_pr33_u2_pr32_h0010.md`）：确认 20 格 IBKR 费率逐格吻合、2016–2023 实际交易日数、PR #32 全部 9 文件指纹逐字节吻合、U2 四段边界保留为最优方案；同时对 PR #33 提出 1 条阻塞项（**B1**）、3 条冻结文件建议项（**S1–S3**）与 6 条文档/G3 待办项（**C1–C6**），对 PR #32 提出 2 条措辞完善项（**R1–R2**）。所有者同步拍板采纳**选项 1（三块小团队金矿 + 三大伪装坑）+ 主动提案（G3 第一步盘点桶内 Deribit GEX 与东京 30 分钟 OI/资金费率覆盖度）**，本轮已全部落地至两份零冲突、零触碰 9 个锁定核心文件的 PR：
  1. **PR #33（已全部按模型 B 审查与所有者拍板修完，可合并，`antigravity/u2-first-principles-design`）**：
     - **B1（阻塞已修）**：`registry/universes/U2.toml`、[决策 0034](decisions/0034-u2-etf-first-principles-design.md) §3.1 与 `docs/research-map.md` §7.3 删除有歧义的“物理复制/实物”字眼，改为可机械判定的定义——**非杠杆、非反向、无内嵌杠杆的美国上市 ETF；商品类允许直接持有期货；严禁 ETN、以总收益掉期为主要敞口的产品、杠杆/反向、单股票与加密 ETF**。
     - **S1–S3（冻结文件已修）**：确认段修正为实际 **2,012 个 NYSE 交易日（7.98 年）**（`sqp power` 重算 `t≥3.0` 仍 1.36、`t≥2.5` 仍 1.18）；股债相关性截止改为 `2022-08 至 2026-08` 并补齐 DataScience+（2026-10-09）与美国财政部/Bloomberg Law/InsiderFinance 出处；在 `U2.toml`、决策 0034 与研究地图均写入**金库知识污染声明**（U2 金库仅为数据访问封存、非知识封存，对 Track A 不算盲检，对 Track S 仅作“不出大事”体检，一切终检以 `2026-12-01` 前向为准）。
     - **C1（合规表已修）**：`docs/compliance.md`、`registry/sources/kenneth-french.toml` 与决策 0034 正式按 2024 条款**禁用 FRED**、增列**美联储理事会 DDP H.15** 公有领域长历史利率源、把 Kenneth French 标明为“**推定允许**研究（仅有版权声明无书面条款，仅限股票类压测）”并删去 `2026` 年份、补全 Tiingo 2026-11-05 第 **1.6(a)/1.6(b)/1.6(c)/1.7** 全部红线条款，并注明 IBKR Lite 仅限美国居民。
     - **C2–C5（成本/税/选品/起止日/第一关已修）**：`docs/research-map.md` §7.3 标明五列隐含双边年换手（100%/150%/200%/300%/1,000%）、“无交易缓冲带”改名为“**3%–5% 不交易区间**（绝对百分点，G3 固定唯一值）”、补入**非美无协定 30% 股息预扣税（~0.42%/年，本金超 3,000 美元即大于佣金 1–8 倍）与 6 万美元美国遗产税门槛**（并排入 G6/G7 前对比美股 ETF vs 爱尔兰 UCITS ETF）；补齐 6 项防前视选品口径（**未复权收盘价 × 未复权全美合并成交量**、退市/停牌强制切换、含退市主清单、G3 冻结槽位分类表、t 日收盘判定/t+1 日生效，并诚实承认选 12 槽位含一般市场常识）；补入 **12 槽位最早合格日估算表**（全部 12 槽位至 ~`2007-02` 齐备，`2000–2002` 无真实债/金/商品 ETF）；§7.5 严格分清 1926 Kenneth French（仅股票）与 1990 财政部/1960s H.15（债券代理），规定代理结果与真实 ETF 严格分表不混算。
     - **所有者选项 1 + 主动提案落地**：`docs/research-map.md` 新增 §7.6、`docs/architecture.md` §8 增补 3 行反面警示——写明 3 块真金矿（① U1 强平流/资金费率挤兑 + Deribit GEX，G3 第一步先零成本盘点私有桶覆盖度；② U2 待接含退市源后的行业/主题广度动量 + 机械趋势离场；③ 拥挤度仅作减仓阀与强平出清后触发器、禁盲目摸顶做空）与 3 个伪装坑（近 3–5 年 70/30 挑参、禁爬/无历史 AI 另类数据爬虫、毫秒/分钟二阶剥头皮与一级市场直投）。
  2. **PR #32（草稿待命，已修 R1/R2，暂不合并，`antigravity/h0010-blind-replication-staged`）**：
     - `registry/hypotheses/H-0010.toml` 按模型 B **R1/R2** 修订：把预设解读规则第 2 款从“由所有者拍板”改为**事前写死的机械判定**（`failure_reasons` 非空且所有项均属于两条近零准则的 `FAIL_CRITERION_MISMATCH` 时直接视为通过并在 G2 验收决策附注边界性不一致；同步记录 `panel_quality.daily_dropped_lag_pairs`，若 `> 0` 标注为“跨交易所或缺口处理导致的边界性不一致”）；同步放宽 `falsification` 字段使其与第 3 款逐项完全一致（含成本闸自助法与另外两条主准则）。
     - 保持不改 `docs/agent-handoff.md`、不碰 9 个锁定核心文件，确保先合 PR #33 后 PR #32 仍保持零冲突。

**G3 落码前必须逐项写死的 10 个确定性规程待办（模型 B C6 清单）**
进入 G3 修订 `config/protocol.toml` 与研究框架前，下列 10 处模糊点必须逐一冻结为确定性参数/规则（一项不漏）：
1. **替代“显著衰减”的确定性下限**：8 年确认段与长轨道夏普之差的标准误约 0.45，显著性检验几乎永远检不出；改为硬下限（如 `modern_net_sharpe >= max(0.2, 0.5 * long_sharpe)`）。
2. **反角色洗白**：同一假说族禁止在收益型与对冲型之间切换角色；对冲型必须事前写死可证伪的危机期收益符号预测（如 2020-03 与 2022）；重新注册计入该族试验次数。
3. **对冲边际贡献四要素冻结**：注册对冲组件时必须冻结参照组合、对冲腿权重、评价指标与通过阈值，禁止事后挑参照组合。
4. **EWMA 唯一值与定义**：取消“20–60 交易日”区间，按变量类型（波动率、相关性、价差）各写死**唯一常数**，并写明是半衰期（half-life）还是跨度（span）。
5. **极简参数硬上限**：写死自由参数个数上限（如 `<= 2`）、仅允许取事先公布的规范网格（如趋势回看 1/3/12 个月），严禁按资产分别挑参。
6. **自动死亡开关唯一统计量**：二选一收口为唯一统计量（CUSUM），冻结 `k`、`h`、经折价的正常状态均值、目标平均误报年数，以及“清仓后只能通过重新注册复活”规则。
7. **跨资产广度“方向一致”机械定义**：写死最少同向槽位/地区数、具体统计量名称与单槽位最短样本长度（注意商品槽 ~2007-02 才有合格 ETF）。
8. **G3 期间临时参照组合**：因 G4 统一模型尚未建成，在 G3 冻结一个临时参照组合用于检验对冲/边际贡献。
9. **不交易区间固定唯一值**：把“3%–5% 不交易区间”收口为唯一常数，并明确按组合总市值绝对百分点还是相对目标权重计算。
10. **7 个体制矩阵的计数规则**：各体制长度差异大（21 个月 vs 72 个月）且 2000–2002 缺债/金/商品 ETF；仅汇报没问题，但若任何门槛按“赢了几个体制”计数，必须写死单体制最短长度与最低槽位覆盖数。

**下一步**
- 所有者审阅并合并 PR #33（用 **Create a merge commit**，建议 12 月 1 日前合并，干净锁住 U2 `2026-12-01` 前向时钟）；**PR #32 保持草稿暂不合并**。
- 2026-12 月初（12 月 1 日或 12 月 8 日周二 `data-sync` 自动跑，也可在币安放出 `2026-11` 后手动触发）确认 `2026-11` 入桶整理完成，并在合并当天复核一次 `uv run sqp trial code-hashes btc_eth_001 --from-main` 后，解除 PR #32 草稿状态并以 merge commit 合并，触发 `trial` 工作流在 `strict` 沙箱下执行 `T-0007`，验收 G2 并进入 G3。
- G3 启动后并行推进四件事：① 逐项落盘上述 **C6 十条确定性规程待办**并更新 `config/protocol.toml` + 纯噪声误报率校准；② **零成本第一步盘点私有桶内已积累的 Deribit 期权链/IV（算 GEX）与东京 30 分钟 OI/资金费率覆盖度**；③ 接入零成本 US Treasury、Kenneth French（及按需接入联储 DDP H.15）建立代理压测基线；④ 为 G4 实盘前做好 U2 可交易 ETF 源及 G6/G7 美股 ETF vs 爱尔兰 UCITS ETF 税务评估准备。

**踩到的坑**
- 模型 B 独立审查抓出 3 个高价值盲区：① `U2.toml` 原写“物理复制/实物 ETF”会让商品期货型综合大宗商品槽位定义自相矛盾；② 忽略了非美无税收协定居民的 **30% 股息预扣税（~0.42%/年）** 在本金超 3,000 美元后实际大于 IBKR 佣金 1–8 倍，且 6 万美元触发美国遗产税门槛；③ FRED 2024 条款其实禁止用于任何软件开发（改用联储理事会 DDP H.15 公有领域），Tiingo 2026-11-05 第 1.6(a)-(c)/1.7 亦比初读更严，且 U2 金库受设计期知识污染不能算 Track A 盲检。本轮已一次性全部修正。
- `U2.toml` 的 `confirmation.start = 2016-01-01` 覆盖了第二代 `myquant` 用过的 4 个 `tradfi`/`mixed` 假说族（含 `tradfi.vol-repricing` 末日 `2020-05-15`），必须全部列入 `exposure.families_burned` 且 `burned_through ≥ 2026-11-19` 才能通过 `sqp check` 的 `universe-exposure` 核对。

## 2026-11-28（PR #31）· Antigravity · G2：落地研究代码子进程隔离沙箱（方案 B）、9 文件全链路 L4 锁与 PR #30 遗留项 P1–P6（决策 0033）

**进展**
- PR #29（`883546b`）与 PR #30（`4ec9373`）均已合并进 `main`。模型 B 对 PR #30 一次签字“可合并”，同时提出 1 条批准前必修项 **P1** 及 5 条低优先级/信息项 **P2–P6**；PR #31 首次提交后获模型 B 真实 Linux 内核独立复测并一次签字“可合并”（无必改项），仅提 1 条非阻塞建议 **M1**（明确 `pit.py`/`storage.py` 锁定取舍）。所有者拍板选 **M1 选项 B**，同步升级为 **9 文件全链路 L4 锁**（配套自动算哈希命令）并补齐 `proc_count <= 4` 注释（M3(ii)）：
  - **提交 1（PR #30 收尾：P1 + P3）**：
    - `src/sqp/research/blind.py`：`ComparatorSpec` 新增 `min_max_knowable_time`（`btc_eth_001` 锁定 `2026-11-18T00:00Z`），在静态门禁与运行前预检拦截早于 `CUTOFF` 的同月时间上限，先在基线 `4ec9373` 原样复现模型 B 附录 A（2/2 复现），修复后翻转为 3 条回归测试留在 `tests/test_redteam_pr30.py`。
    - `src/sqp/checks/research.py`：`OTHER_NAMES` 新增 `delete_iceberg` 与 `remote`；`tests/test_research_boundary.py` 逃逸语料扩至 19 条并新增参数化断言 `pyiceberg`/`polars_nanook`/`deltalake` 未安装。
  - **提交 2–4（方案 B：Linux 原生子进程隔离沙箱 + 9 文件 L4 锁 + 决策 0033）**：
    - 新增 `src/sqp/research/ipc.py`（5 字节二进制分帧、单向 LZ4 Arrow IPC 仅父→子传表、子→父有界严格 JSON 禁 `NaN`/`Inf`/重复键/嵌套 >10/节点 >50,000/内置子类、严格内置与已知框架异常类白名单封死 F4/F9 异常名泄露）。
    - 新增 `src/sqp/research/worker.py`（`python -I -B -m sqp.research.worker`，清除 `SQP_*` 环境变量、`chdir` 至私密临时目录、施加 `RLIMIT_CORE/FSIZE/NOFILE/AS` 及 `strict` 专用 `RLIMIT_NPROC=64`，仅提供无凭据 `ProxyPointInTime.table(...)`）。
    - 新增 `src/sqp/research/sandbox.py`（`strict` 与 `subprocess` 共享同一 `AF_UNIX` 窄通道；`strict` 模式执行 `sudo -n unshare --net --pid --fork --mount-proc --kill-child=SIGKILL` + `setpriv --reuid=sqp-study --regid=sqp-study --clear-groups --no-new-privs` + `env -i` 白名单 + `2750 setgid` IPC 目录 + `SO_PEERCRED` 验权 + accept 后即删 socket；墙钟 300s 超时与整树 `VmRSS <= 2 GiB` 巡检并原子杀子 PID 命名空间；非 `LocalStore`/`GITHUB_WORKFLOW=trial`/含云凭证环境变量硬拒降级；前置隔离自检探针 `preflight_check_sandbox()` 在写 `started.json` 与 `consume_vault_approval` 之前执行，失败不烧批准）。
    - 接入 `src/sqp/research/run.py`（完全移除进程内研究调用，默认 `isolation="strict"`，顺带解决 P6 多卡同进程问题）；`src/sqp/data/pit.py` 升级 L4 为 **9 文件全链路必锁**（研究代码 + `blind.py` + `stats.py` + `run.py` + `sandbox.py` + `worker.py` + `ipc.py` + `pit.py` + `storage.py`）；`src/sqp/cli.py` 新增 `sqp trial code-hashes <study> [--from-main]` 且 `sqp trial run` 无任何降级开关。
    - 按规则 5 在 `docs/decisions/0033-study-subprocess-isolation.md` 正文显式写明冻结文件 `.github/workflows/trial.yml` 并加固工作流（建低权用户 `sqp-study`、锁死云凭证 `0600` 与 `$RUNNER_TEMP`/`~/.config/gcloud` `0700`、对 `.git` 与 `registry` 设 `go-rwx`、`$GITHUB_WORKSPACE` 仅遍历不可列目录、仅对 `.venv`/`src`/`uv` Python 根设最小遍历 `o+x` 与只读 `o+rX`）。
    - 记录 **P2 / P4 / P5**：`btc_eth_001` 剔除跨缺口滞后对是对第二代字面代码的有意方法学修正（OKX 参考零缺口差异为 0，币安有缺口时在盲报告披露 `*_dropped_lag_pairs`）；第二代 `T0001` 的 `code_revision 5aae4ad` 从未推送至 GitHub，`e992b10` 是首发合并提交且三个指纹吻合；起草 `H-0010` 假说卡时须预先写明两条近零准则受跨交易所噪声发生布尔翻转时的预设解读规则（P5）。
    - 新增 `tests/test_sandbox_ipc.py` 与 `tests/test_sandbox_redteam_matrix.py`（故意绕过静态 `research-boundary`，在真实 `subprocess` 与真实 `strict` 内核沙箱中全面实测 R1–R4 全部攻击族、网络/元数据断连、凭证/继承目录/procfs 阻断、慢速帧/死循环超时强杀与既有 4 个研究逐字节回归）。

**下一步**
- PR #31 的 GitHub CI 全绿后，由所有者以 **Create a merge commit** 合并进 `main`。
- 待 PR #31 合并且 2026-12 月初 2026-11 币安月度归档同步整理入桶后，开小 PR 登记 `H-0010`（记得写入 P5 预设解读规则）、运行 `uv run sqp trial code-hashes btc_eth_001 --from-main` 生成 9 文件 `code_sha256` 一次性金库批准与试验卡，在完整 `strict` 沙箱下完成首次真实盲复现验收进 G3。

**踩到的坑**
- 非 root 父进程直接对 `sudo` 子进程调用 `proc.kill()` 只会杀死 `sudo` 而不触发 `unshare --kill-child`，导致孙进程存活并挂死管道；改为先对 `SO_PEERCRED` 拿到的子 PID 命名空间 1 号进程（宿主机 PID）执行 `sudo -n kill -9`（内核原子 SIGKILL 整棵子命名空间进程树），再扫 `/proc` 子树兜底，15ms 内干净退出无孤儿。
- `python -I` 忽略 `PYTHONDONTWRITEBYTECODE=1` 环境变量，必须显式传 `-B`（`python -I -B`）才能阻止向只读 `src/` 写 `__pycache__`。
- `subprocess.Popen(cwd=work_dir)` 在 `exec("sudo")` 前以父进程 UID 执行 `chdir`，不能指向 `0700 sqp-study` 目录；改为 `Popen(cwd="/")` 后由已降权的 `worker.py` 执行 `os.chdir(HOME)`。
- 实测 `btc_eth_001`（102,600 行）在 `POLARS_MAX_THREADS=2` 下峰值虚拟内存 `VmPeak ≈ 388 MB`、峰值物理内存 `VmHWM ≈ 117 MB`、线程数 `12`；因此默认设 `RLIMIT_AS=6 GiB`、`max_rss_bytes=2 GiB`、`RLIMIT_NPROC=64`（且 `RLIMIT_NPROC` 仅用于 `strict` 独立 UID，绝不用于共享宿主 UID 的 `subprocess` 模式）。

## 2026-11-28（PR #30）· Antigravity · G2：合入 `btc_eth_001` 研究代码与合成彩排、补齐 N5 与三文件必锁（决策 0032）

**进展**
- 模型 B 对 PR #29（`3a62bbb`）第四轮终审给出 **“可合并”**，并附带应修纵深缺口 N5（Polars 凭证/目录类名）、L4 建议必锁 `stats.py` 以及第 4 节方案 B 排序提醒。所有者拍板采用“组合做法 + 选项 1”：PR #29 原样合入，本 PR（#30）落地 `btc_eth_001.py`、合成彩排、N5、三文件必锁与决策 0032。
- **N5 防御纵深**（`src/sqp/checks/research.py`）：`OTHER_NAMES` 加入 `Catalog`、`CredentialProvider`、`CredentialProviderGCP`、`CredentialProviderAWS`、`CredentialProviderAzure`、`CredentialProviderFunction`、`DeltaLake`；第四轮 PoC 翻转为回归测试留在 `tests/test_redteam_pr29_round4.py`，已知逃逸语料扩至 17 条（`tests/test_research_boundary.py`）。
- **L4 升级为三文件必锁**（`src/sqp/data/pit.py`）：盲复现金库批准 `code_sha256` 现在必填恰好 3 个文件——`src/sqp/research/studies/<study>.py`、`src/sqp/research/blind.py`、`src/sqp/stats.py`（gate 阶段缺 `stats.py` 报错，运行时改动任一文件在 `started.json`/`used.json` 前拒跑）。
- **`btc_eth_001` 研究代码与合成彩排**（`src/sqp/research/studies/btc_eth_001.py`、`tests/test_btc_eth_001_rehearsal.py`）：
  - 严格对齐 `myquant@e992b10`（`run_trial.py`）与 `H0001/v1.json` 口径，全部方法参数硬编码在研究中、仅使用允许的 9 个模块与内置类型、零属性赋值，通过 `research-boundary`（0 违规）。
  - 合成数据端到端彩排跑通真实 `run.run_trial`（默认生产包 `sqp.research.studies`）：覆盖空信号判 `一致`（1,415 日线 `2023-01-02T16:00Z..2026-11-16T16:00Z`、2,159 小时线 `2026-08-20T01:00Z..2026-11-17T23:00Z`）、植入强信号判 `不一致`、截止日后 10 倍跳空零前视、缺口/重复/非法收盘价清洗、逐字节确定性及成本闸精算核对。
- **方案 B 期限前移（决策 0032）**：新增 `docs/decisions/0032-btc-eth-001-study-n5-and-isolation-order.md`，把**方案 B（无凭证、断网、窄 JSON/Parquet 管道子进程隔离运行）**的硬期限前移至 **首次在烧毁数据上消耗金库批准运行 `btc_eth_001`（`H-0010`）之前**（借等 2026-11 币安月度归档的空窗期立即动工）。

**下一步**
- PR #29 合并进 `main` 后，把 `origin/main` 合并进本分支、推送并开 PR #30 交付模型 B 审查。
- PR #30 合并后**立即启动方案 B（研究代码隔离运行子进程）**：先出提示词让模型 A 写方案 B 设计审查包 A，或直接起草决策 0033（若改 `.github/workflows/trial.yml` 在同份决策正文写明完整路径）与实现。
- 待方案 B 合入且 2026-12 月初 2026-11 月度归档同步入桶后，再开小 PR 登记 `H-0010`、锁定三文件 `code_sha256` 的一次性金库批准与试验卡正式运行验收进 G3。

## 2026-11-28（第四轮）· Antigravity · G2：按模型 B 第三轮复审与所有者方案（A + L4 + B）加固 PR #29

**进展**
- 模型 B 对 PR #29（`6b5e76d`）完成第三轮复审：确认前两轮 17 个原版攻击全部被拒、R1–R5 及作者主动封堵项均成立；新发现 2 条致命（N1：`enum.global_enum` 改写任意模块与内置全局变量；N2：普通属性赋值猴子补丁 `PointInTime.touched` 与 `pl.DataFrame.filter`）与 2 条提示（N3：`LazyFrame.show_graph`；N4：明确静态边界定位），并将 L4（批准绑定代码 SHA-256）提升为本 PR 必做。
- 所有者拍板采用 **A + L4 + B**（本 PR 完成 A 与 L4；B 作为下一里程碑不在本 PR 实现，先记入决策 0031 与本交接记录）。在 `6b5e76d` 上原样复现附录 C 全部 4 个 PoC（N1、N2a、N2b、L4）后，全部修复并追加提交：
  - **A（结构性收紧静态边界，堵 N1/N2/N3）**：
    - `src/sqp/checks/research.py`：从 `ALLOWED_MODULES` 删除 `enum`、`functools`、`typing`、`collections`、`collections.abc`（缩至现有研究实际用到的 9 个模块），`OTHER_NAMES` 保留原有纵深拦截项并补充 `global_enum` 与 `show_graph`；`_scan()` 全面禁止给任何属性赋值或删除属性（`ast.Attribute` 且 `ctx` 为 `ast.Store | ast.Del`，含 `=`、`+=`、`del`）。现有 `studies/` 全部 4 个文件 0 误伤。
  - **L4（一次性批准锁定审过的代码，本 PR 落地）**：
    - `src/sqp/data/pit.py`：新增 `_git_bytes` / `_on_main_bytes`、`approval_code_sha256_problems`、`verify_approval_code_hashes`，在 `check_vault_approval` 中按 `origin/main` 原始字节核对 `code_sha256`（必填 `src/sqp/research/studies/<study>.py` 与 `src/sqp/research/blind.py`，可选 `src/sqp/stats.py`），不符时在写 `started.json` 与消费批准前报错。
    - `src/sqp/research/trials.py` & `src/sqp/checks/trials.py`：`approval_problems` 校验 `code_sha256` 格式与键白名单；`_runnable` 按当前 PR 原始字节比对哈希，不符在 gate 阶段拦截。
    - `src/sqp/research/run.py`：`run_trial` 在前置阶段将 L4 哈希不符转为精确的 `TrialRefused("前置检查失败，本次未开始、未消耗批准：批准锁定的代码已改动")`，保住批准与试验卡。
  - **N4 与方案 B 登记**：更新 `docs/decisions/0031-one-time-vault-approval-and-blind-replication.md` 第 2.3、3 条，明确静态研究边界仅为尽力而为的允许列表，不能证明不存在未发现的逃逸，并正式登记下一里程碑 **方案 B（研究代码隔离运行）**。
  - **回归测试**：附录 C 的 4 个用例翻转成永久回归测试留在 `tests/test_redteam_pr29_round3.py`；`tests/test_research_boundary.py` 更新 `GOOD` 样例（去掉 `typing`）并在 `KNOWN_ESCAPE_CORPUS` 新增 `enum.global_enum`、框架类属性赋值、Polars 类属性赋值与 `show_graph` 等逃逸用例（共 15 条）。

**已排期的下一里程碑：方案 B（研究代码子进程隔离运行，不在 PR #29 实现）**
- **启动时间与硬期限**：PR #30（`studies/btc_eth_001.py` + 合成彩排）合并后**马上启动**，先新增一份决策记录（若改动 `.github/workflows/trial.yml` 须在同份决策正文写明完整路径以遵守规则 5）；**必须在任何新的研究代码合并进 `main` 之前完成**（期间新研究可继续在合成数据上本地开发，项目不停摆）。
- **设计要点**（来自模型 B 第三轮第 0.3 节，写决策记录时逐项实测确认）：
  1. **无凭证子进程**：启动前清空 `GOOGLE_APPLICATION_CREDENTIALS`、`ACTIONS_ID_TOKEN_REQUEST_TOKEN`、`ACTIONS_ID_TOKEN_REQUEST_URL`、`GITHUB_TOKEN` 等环境变量；确保子进程读不到工作目录凭证文件（用无读权限用户运行，或父进程载入凭证后删掉文件；GitHub 托管 Linux 运行器默认具备免密 `sudo`）。
  2. **断网运行**：通过 `sudo unshare --net` 或 `docker run --network none` 彻底断网。
  3. **窄管道数据代理**：子进程只拿到代理 `pit`，每次 `pit.table(...)` 仅把 `(dataset, start_iso, end_iso, columns)` 写成 JSON 发给父进程，由父进程用真正的 `PointInTime` 校验并读数后回传 Parquet 字节，从根上消除子类和猴子补丁。
  4. **有界 JSON 输出与资源限制**：父进程照现有规则做严格内置类型与上下限校验；子进程 stdout/stderr 一律丢弃，并加时间与内存上限。
  5. **验收标准**：四轮全部红队攻击用例放进子进程运行均无法触及存储桶、对照文件、网络和公开日志；现有研究结果逐字节不变。

**下一步**
- 交付第四轮复审包（《审查包 B-4》）供模型 B 做最终放行核对；确认“可合并”且 GitHub CI 全绿后，由所有者以 merge commit 合并 PR #29。
- PR #29 合并后立即开 PR #30（`src/sqp/research/studies/btc_eth_001.py` + 合成彩排，遵守模型 B 第 4 节约束：不用已删的 5 个模块、不给任何属性赋值、把 N1/N2 纳入合成彩排）；PR #30 合并后代码冻结、签发带 `code_sha256` 的 `H-0010` 批准，并随即启动方案 B 决策与实现。

## 2026-11-28（第三轮）· Antigravity · G2：按模型 B 第二轮复审意见修复 PR #29（R1–R5）

**进展**
- 模型 B 对 PR #29（`056b354`）完成第二轮复审：确认上一轮 13 个原版红队攻击全部被拒、统计核偏差仍为 `8.9e-14`、L4 延后合理；同时新发现 1 条致命（R1）与 4 条低危/提示（R2–R5）并提供 4 个可运行 PoC。
- 在 `056b354` 上原样复现全部 4 个 PoC 确认存在后，全部修复并追加新提交：
  - **R1（致命，必改）**：`src/sqp/checks/research.py` 的 `_scan` 遇到 `ast.Match`（`match` 语句）一律报违规，阻断结构化模式匹配绕过属性检查读取 `_store` / `__globals__` / 栈帧。
  - **R2（低）+ 主动标准库审计加固**：`OTHER_NAMES` 加入 `make_dataclass` 与 `help`，同时在逐一审计 14 个白名单模块时主动发现并封堵了两个同等级逃逸入口——`enum.pickle_by_enum_name`（直接返回内置 `getattr`）和 `functools.update_wrapper` / `wraps`（可通过 `assigned=("_store",)` + property setter 读取 `pit._store`）；`_bad_object()` 主动禁用所有元类（`isinstance(obj, type) and issubclass(obj, type)`，覆盖 `typing.ABCMeta`、`enum.EnumType` 等动态建类通道）与 `types.FunctionType`；`_FRAME_NAME` 放宽至匹配含下划线的栈帧属性。
  - **R3（提示，采纳兼顾安全与易用方案）**：`pit._utc()` 额外放行精确的 `zoneinfo.ZoneInfo("UTC")`（兼容 Polars 返回的 UTC 时间，防止 PR #30 或后续研究误踩 `TypeError` 烧掉一次性批准），仍严格拒绝 `ZoneInfo` 子类、非 UTC 时区和自定义 `tzinfo`。
  - **R4（低）**：`PointInTime.table()` 在调用 `_authorize()` 之前先校验 `dataset` 名称合法（`^[a-z0-9][a-z0-9-]{0,63}$`）；盲复现模式下的拒绝记录仅写 `dataset` 的 `sha256:<12位>` 前缀、起止时间截断到小时，且拒绝原因不回显子小时时间戳。
  - **R5（提示）**：修正 `run.py` 的 `_invoke_study` 注释与决策 0031 第 3 条表述，删去“独立栈帧兜底”，坦诚写明进程内隔离只靠静态 `research-boundary`、真正运行时隔离需要子进程。
- **回归测试**：4 个第二轮 PoC 全部翻转为回归测试留在 `tests/test_redteam_pr29_round2.py`；在 `tests/test_research_boundary.py` 新增 11 条参数化“已知逃逸语料”回归测试 `test_known_escape_corpus_is_refused`（覆盖 `.format`、`.format_map`、`match` 类模式、`make_dataclass(namespace=...)`、`type(...)`、双下划线定义、`ABCMeta`、`FunctionType`、`enum.pickle_by_enum_name`、`functools.update_wrapper`、`functools.wraps`）。

**下一步**
- 交付第三轮复审包（《审查包 B-3》）供模型 B 快速核对 R1–R5；确认“可合并”且 GitHub CI 全绿后，由所有者以 merge commit 合并 PR #29，随即推进 PR #30（`studies/btc_eth_001.py` + 合成彩排，并在真实批准 H-0010 前按模型 B 建议重新评估一次 L4）。

## 2026-11-28 · Antigravity · G2：按模型 B 终审红队意见全面加固 PR #29（F1–F10、L1–L3/L5–L6、T1–T4）

**进展**
- 模型 B 对 PR #29（`d07b14e`）做了独立红队终审，给出 20 条发现与 13 个可运行攻击测试（`test_redteam_pr29.py`）：
  - **阻塞级 2 条（已全部修复）**：
    - **F10（致命）**：`pit._utc()` 强制校验 `type(t) is datetime` 且 `type(t.tzinfo) is timezone`，拒绝任何改写比较运算的 `datetime` 子类或自定义 `tzinfo`；`research-boundary` 静态禁止研究代码定义双下划线名字（豁免 `studies/__init__.py` 的 `BlindMetrics.__repr__/__str__`）。
    - **F5（高）**：`research-boundary` 静态禁用 `.format` / `.format_map` 与 `type`；`run.py` 增加独立调用帧 `_invoke_study()`，隔离 `ref_bytes` 与研究代码栈帧，形成双层防护。
  - **中危 4 条（已全部修复）**：
    - **F1 / F1b（中）**：`blind.py` 全链路收紧为精确内置类型（`int`/`str`/`bool`/`float`/`dict`），拒绝子类；时间经 `datetime.fromisoformat` 解析为合法 UTC 并校验落在 `[窗口起点, max_knowable_time]` 后重新规范化输出；面板质量计数按窗口天数/小时数/原始 K 线数设物理上限；去掉原始 `observations_binance`，`observations_diff` 截断至允许范围，`delta_se` 封顶至 `9.99`。
    - **F2（中）**：新增 `ComparatorSpec`、`blind.validate_params()` 和 `blind.validate_reference_bytes()`，在 `trials._runnable`（静态 gate）与 `run.py` 写 `started.json` 之前双重校验参数白名单、门槛只严不松与对照文件结构，防止错误参数烧毁一次性批准。
    - **F3（中）**：`required_dataset` / `required_symbols` / `required_start_month` / `required_end_month` 在盲复现模式下改为必填，由比对器声明最低覆盖要求（`btc_eth_001` 为 `um-klines-1h`、BTC/ETH/SOL、`2023-01` 至 `2026-11`），并在 `dataset_window_ready` 文档中写明其针对月度归档数据集。
    - **F6（中，既有）**：`PointInTime._check_burned_exposure()` 在普通模式下强制拦截 `families_burned ∪ vault_burned` 读取 `burned_through`（含当日）之前的前向数据，要求 `start ≥ midnight(burned_through + 1 day)`，自动覆盖 `H-0009`（`crypto.funding`）。
  - **低危与提示项（顺手一并修复）**：
    - **F4 / F7 / F9**：共享 `run.error_name()` 供 `failed.json` 和 `cli` 使用（彻底屏蔽动态异常类名，并允许 `URLError`/`HTTPError`/`google.api_core.*` 报真名）；前置检查整体包入 `TrialRefused("前置检查失败，本次未开始、未消耗批准：...")`；盲复现运行出错在公开日志只印一行固定文字（不印错误类与栈帧），普通试验不印 `studies/` 栈帧；`dataset_window_ready` 忽略非对象 `.inputs.json`。
    - **F8**：`PointInTime` 全生命周期追踪 `_guarded_seen`，即使 `allowed=None` 在非盲复现下也最多允许访问一个受保护段。
    - **L1 / L2 / L3 / L5 / L6**：写 `started.json` 前增加只读 `check_vault_approval()`，非 `ObjectExists` 写失败提示核对消费标记；`load_reference_bytes()` 缓存损坏时报警并回退至上游 GitHub 拉取；`raw_github_url()` 对路径做百分号编码；同一对照基线第二次盲复现须附 `redo_decision` 指向决策记录；静态强制 `tests >= min_tests`（`btc_eth_001` 为 3）且假说卡 `registration.segments` 须包含全部三个受保护段。
    - **T1 / T2 / T3 / T4**：`stats._qr_solve` 改用相对容差（`1e-12 * max_col_norm`）与条件数保护（`> 1e12`）；`newey_west_hac` 一次性物化生成器；`circular_block_bootstrap_mean_test` 要求 `seed` 等为精确 `int`；去重 `parse_iso_utc`/`find_vault_approval`/`burned_cutoff`；清除运行时 `assert`；盲复现执行期间重定向底层 fd `1`/`2` 到 `/dev/null`；同步修正决策 0031 表述（去掉“零泄露”夸大说法，修正 `e992b10` 为最早公开提交并注明 `5aae4adb` 不在公开历史中）。
- **未采纳/延后项（已写明原因）**：
  - **L4（金库批准绑定研究代码与 `blind.py` 的 SHA-256）**：延后。当前每份金库批准都由所有者在 PR 中和试验卡一并审查合并进 `main`，再由 `main` 上的工作流执行；此时往 `approvals.jsonl` 强制加两项代码哈希会增加维护复杂度（违反规则 13 简单优先）。若未来出现多智能体并发合并导致批准与代码错位，再按需追加。
- **验证**：先在 `d07b14e` 上跑通模型 B 全部 13 个攻击用例确认漏洞存在；修复后把 13 个用例全部翻转为拒绝回归测试保留在 `tests/test_redteam_pr29.py`，另新增 L1–L3/L5–L6/T1–T2 回归测试；`ruff`、`sqp check --base origin/main`、模拟 `gate / rules`（`main@09ed6c6`）与全套 `pytest` 全绿。

**下一步**
- 交付《审查包 B-2》供所有者转模型 B 做第二轮快速核对，确认无误后合并 PR #29；
- PR #29 合并后立即推进 PR #30（`src/sqp/research/studies/btc_eth_001.py` + 合成彩排，按模型 B 第 4 节逐项核对 `label_end = decision_time + 2d`、`holdout_window.start`、`lag_steps=1` 与 16:00 UTC 日线口径）；
- 等 2026-12 月初 Binance 发布 2026-11 月度归档并同步进存储桶后，开小 PR 提交 `H-0010`、一次性批准与试验卡正式运行，完成迁移验收 A。

**踩到的坑**
- 在 `run_trial` 把只读 `check_vault_approval` 提前到前置检查时，若不先查 `store.exists(started_key(tid))`，重跑已跑完的试验卡会先报“批准已使用过”而不是“试验卡已经开始过”，且会无谓地触发前置就绪检查与上游拉取。把 `started_key` 存在性检查放在前置最顶部后彻底理顺。

## 2026-11-27 · Antigravity · G2：东京录制跑通；一次性金库批准与四联锁盲复现框架（决策 0031）

**进展**
- 所有者发回谷歌云东京区最新录制日志（代码 `09ed6c6d`）：五个数据集（`exchange-info`、`premium-index`、`funding`、`klines-30m`、`open-interest-30m`）全部写入成功，退出码 0，无 403；本次写入约 2.3 MB，存储桶合计约 3,492.7 MB / 4,500 MB。录制任务正式跑通。
- 所有者引入“四方流水线”：总控出提示词 → 模型 A 起草《审查包 A》 → 总控对照源码一审挑刺、补充并落地 PR 与《审查包 B》 → 模型 B 独立终审 → 总控修完后合并。
- 一审模型 A 的《审查包 A》时，对照 `self-quant-pro@09ed6c6` 和 `myquant` 历史提交 `e992b10`/`feb6a07` 源码抓出 7 处关键偏差并全部修正：
  1. 本仓库 `registry/inherited/myquant/research/btc-eth-001/trials.jsonl` 按决策 0011 剥离了数值结果（只有 6 个元数据键），不能直接读；但 `registry/inherited/manifest.json` 已锁定上游完整文件的提交号（`feb6a07`）、字节数（7,918）与 SHA-256。改为框架层按 `manifest.json` 验哈希加载（优先读私有存储缓存 `raw/gen2/...`，离线测试零联网）。
  2. 核对 `myquant` 含 `run_trial.py` 的最早公开提交 `e992b10`（`run_trial.py`、`okx.py`、`panel.py`、`lead_lag.py`、`hac.py`、`walk_forward.py`、`bootstrap.py`），修正了 5 处统计口径：OKX 日线是 16:00 UTC **开盘锚定**；因子天然滞后；`BTC→SOL` 控制滞后 `ETH`；Newey–West HAC 用固定滞后（5/12）、不乘小样本自由度因子、双侧正态 p 值；自助法用于成本闸净日收益均值检验，总裁决由 4 条准则共同决定。
  3. 因 `gate / rules` 用 `main` 的 `research-boundary` 查 PR，必须先合入框架与 `sqp.stats` 纯 Python 统计原语（本次 PR），下一个 PR 再合入 `studies/btc_eth_001.py` 和合成数据彩排。
  4. 堵住现行 `run.py` 的 `console.log` 侧信道：盲复现模式丢弃控制台输出，绝不落盘 `console.log`；`BlindMetrics.quality` 实施严格字段与类型白名单；禁止通过 `params` 放宽门槛（严格守住 `docs/lineage.md` 的 1.0 标准误与 5% 样本差上限）。
  5. 融合现有仓库机制：复用 `approvals.jsonl` 的 `seq`、`Store.put()` 的原子防覆写、`derived/trials/<T>/` 路径，新增单卡绑定 `trial` 字段和存储桶一次性消费标记 `ledger/approvals/<seq>.used.json`（含随机 `nonce`），并在消耗批准前仅靠 `.inputs.json` 检查数据月度分块就绪（不读行情、未就绪不烧批准）。
- 本次 PR（分支 `antigravity/g2-blind-replication-framework`）：决策 0031、`src/sqp/data/pit.py`、`src/sqp/research/trials.py`、`src/sqp/research/run.py`、`src/sqp/research/blind.py`、`src/sqp/stats.py`、`src/sqp/research/studies/__init__.py`、`src/sqp/checks/research.py`、`src/sqp/checks/trials.py`，以及新增安全/统计/盲复现测试。零冻结文件修改、零新增依赖。

**下一步**
- 等模型 B 审查本次 PR 并按有效意见修完合并后：
  1. 紧接开第二个 PR：新增 `src/sqp/research/studies/btc_eth_001.py`（16:00 UTC 日线聚合 + 完整 6 步复现计算）与 `scripts/rehearsal/` 端到端合成数据彩排；
  2. 等 2026-12-02～04 Binance 发布 2026-11 月度归档并同步整理进存储桶后，开小 PR 追加假说卡 `H-0010`、一次性批准与试验卡正式运行，完成迁移验收 A 并写 G2 验收决策进 G3；
  3. 同步推进录制断更与存储桶空间预警，以及决策 0028 的 U2 美股 ETF 规划。

**踩到的坑**
- `myquant@feb6a07` 前端 TypeScript 的 `leadLag.ts` 和历史提交 `e992b10` 的 Python 统计核口径不同（HAC 带宽、小样本缩放、p 值分布、自助法对象都不同）。复现前代研究时必须追到实际产出统计口径的公开 Python 实现。
- `gate / rules` 永远拿 `main` 上的 `research-boundary` 查 PR，新增共享函数和研究代码不能塞进同一个 PR。

## 2026-11-26（深夜）· Claude（Opus 5.5）· G2：录制任务遇到 Binance 防火墙（403）

**进展**
- #27 合并，所有者重新运行了设置脚本（任务内存 2 GiB）。第一次在新代码上的运行：659 个 USDT 永续合约、2,108 次请求；写入合约列表、标记价格快照和持仓量（持仓量完整，没有"被拒绝"）；K 线"没有新数据"（同一个时间窗已由更早的一次运行写好。推测是 #27 合并前所有者点了 Execute、用旧代码跑的那次，写完 K 线后在持仓量那一步内存不够停掉；没有核实）；资金费率在第 128 个请求收到 403，没写。存储桶约 3,490 MB / 4,500 MB。
- 403 是 Binance 的防火墙（WAF）：多半是 5 分钟内请求太多，按地址封，通常 5 分钟（Binance API 常见问题页）。Cloud Run 出去的地址是和别人共用的，别人的请求也算在同一个地址上。
- 发现并修了一个漏洞：原来 403 和 400 一样被当成"这个合约的最终答案"。如果 403 出现在逐个合约录的时候，那部分数据会悄悄缺掉，清单却写着整个时间窗都录了；持仓量过了 30 天就补不回来。现在只有 400（例如已下架的合约）算最终答案；403 先停 6 分钟再问，每次运行最多停 2 回，之后这个数据集整个留给下一次运行，不写半份。
- 请求放慢到公布上限的一半以下：资金费率每 2 秒一次（上限每 5 分钟 500 次），持仓量每 0.6 秒一次（上限每 5 分钟 1,000 次）。资金费率改成一次问 4 小时（原来 1 小时），第一次运行从 696 次降到 174 次，每天从 24 次降到 6 次。模拟 659 个合约的第一次运行：等待时间约 34 分钟，内存峰值 84 MB。

**下一步**
- 合并后不用重新设置。下一次定时运行（UTC 00:17）会补资金费率（29 天）和新的 K 线、持仓量。请所有者第二天发一次日志：五个数据集都写入，或者"没有新数据"，才算录制真正跑通。
- 如果资金费率还是 403：资金费率的历史接口全部保留，不会丢，可以慢慢想办法（固定出口地址要谷歌云的 Cloud NAT，每月几美元）。
- 不要在一次运行还没结束时再点 Execute：两次运行同时跑，请求会加倍。

**踩到的坑**
- 只按 Binance 公布的上限算节奏不够：Cloud Run 的出口地址是共用的。和交易所打交道的定时任务，节奏放到公布上限的一半以下，并且分清"最终答案"（400）和"被拦下"（403、429、418）。

## 2026-11-26（夜里）· Claude（Opus 5.5）· G2：录制任务内存不够；H-0009 留给整体模型（决策 0030）

**进展**
- #26 合并，所有者照 `docs/gcp-recorder.md` 开通了录制任务。试连状态码 200：东京区能录。
- 第一次正式运行（补 29 天）被谷歌云以内存不够停掉（任务上限 1 GiB，日志 "Out-of-memory event"、exit 137）。原因：每个数据集的全部回应先以文字留在内存里，再一次性压缩。本机模拟 650 个合约：程序峰值 638 MB；谷歌云还把装好的程序放在内存里（本机量约 200 MB），加起来超过 1 GiB。改成边收边压缩（`binance_api.Lines`）：同样的模拟峰值 78 MB，写进存储桶的内容一样。补写清单时数行数也改成分块读。新测试用 tracemalloc 量峰值：旧写法约是原文的 4 倍，新写法约 0.2 倍，门槛 0.5。
- T-0006 跑完（运行 45810044647，所有者手动触发）。所有者看过报告后选 A：H-0009 不单独做前向检验，留作 G4 整体模型的候选信号；以后只靠前向数据的检验，注册前也要过功效检验（决策 0030）。数字只在存储桶。
- Gemini 审查 #27（https://share.gemini.google/YeiGnZYC3lE0 ）。采纳：H-0009 的规格现在冻结、预先承诺进入 G4 的候选池，前向时钟从 2026-12-01 开始走（不然等到 G4 再固定规格，这几个月的数据就不干净了）；写明合进模型提高的是整体模型的把握，不是它边际贡献的把握，G4 要先定准入规则；写明前向门槛 t ≥ 3 是刻意的选择；`Lines.finish()` 第二次调用直接报错；任务内存调到 2 GiB（只在重新运行设置脚本后生效）；两处文字。没采纳：关掉 uv 的缓存。缓存和装好的程序在同一个内存文件系统里，uv 在 Linux 上默认用硬链接，同一份文件不占两份内存（置信度中）。

**下一步**
- 这个 PR 合并后，请所有者再运行一次 `docs/gcp-recorder.md` 第 1 步那行命令：把任务内存更新成 2 GiB，并马上开始一次录制。约 30 分钟后看日志，五个数据集都写入了才算成功。不重新运行也能录：任务每次都从 main 取代码，下一次是 UTC 00:17，只是内存还是 1 GiB。被停掉的那次可能已经写了快照或资金费率；没关系，下一次接着录。
- G4 开始时先写决策：信号准入规则、前向检验的门槛（决策 0030 第 3、5 条）。H-0009 无条件进候选池，前向期从 2026-12-01 起；G4 之前谁都不算它的前向表现。
- G2 验收（约 12-09）：决策 0026 第 5 条已由 0027（录制）和 0030（不注册单独的前向检验）收尾。剩下 btc-eth 复现（等 11 月归档）和验收决策本身。
- 其余照下面"晚上"那一节：存储桶上限、持仓量 5 分钟、录制失败没有通知。

**踩到的坑**
- Cloud Run 的文件系统在内存里：装好的程序也占任务的内存上限。估内存要把它算进去。
- 测试里的假交易所只有 2 个合约，看不出内存问题。凡是"一个月、全部合约"一起处理的代码，先用接近真实规模的模拟量一次内存。

## 2026-11-26（晚上）· Claude（Opus 5.5）· G2：录制任务改成每 30 分钟一条（决策 0029）

**进展**
- 所有者要求 K 线改成 30 分钟；智能体建议持仓量一起改，两样都改了（决策 0029，在 #26 里）。数据集改名 `klines-30m`、`open-interest-30m`；以后换粒度就开新名字，同一个名字下不混两种粒度。每天的请求次数不变；第一次运行多约 6 分钟；存储每年约 1 GB（用模拟数据量的，置信度中）。
- Gemini 复查 #26 时提的两个小问题也改了：补写的清单也带时间窗口；清单写成功了才计入存储桶用量。录制日志多一行"存储桶已用约……，上限……"。新测试：数据源登记里的数据集名字必须和录制代码一致。
- 改的时候发现一个隐患，也修了：持仓量接口的文档没写，时间段比一页长的时候它给最早的还是最新的那一页。原来的翻页假设给最早的；万一给最新的，第一次运行会悄悄少掉前 18 天左右，清单却写着 29 天全有。现在把时间段切成每段都装不满一页（约 10 天一段），哪种给法结果都一样，请求次数不变。测试在两种给法下都检查一条不少、一条不重。

**下一步**
- #26 请 Gemini 复查这次的改动 → 所有者合并 → 照 `docs/gcp-recorder.md` 做三步。第 3 步的日志里，五个数据集是 exchange-info、premium-index、funding、klines-30m、open-interest-30m。
- 存储桶上限：预计 2027 年中到年底碰到 4.5 GB（决策 0029 后果第 2 条）。看录制日志时留意"存储桶已用"那一行，到 4,000 MB 左右就写决策提高 `config/storage.toml` 的上限。
- 持仓量要不要录到 5 分钟（决策 0029 第 3 条）：上限提高以后再问所有者。
- 录制任务失败不会通知任何人。可以加一个 GitHub 上的每日检查：读存储桶里最新的录制清单，超过 2 天没有新的就让运行失败。不急：接口留 29 天，短的中断下一次运行会自己补上。

**踩到的坑**
- 智能体对所有者说过"持仓量过了 30 天就再也拿不到"，不完全对：交易接口确实只留 30 天，但下载站的 metrics 文件也有持仓量（2023 年初一天一条，现在多细没核实，而且只许研究用）。说"拿不到"之前先查下载站。
- 接口文档没写清楚的行为（例如一段时间比一页长时给哪一端），不要靠"满一页就接着翻"去猜：把请求切到装不满一页，结果就不依赖那个行为。资金费率那边早就是这么做的（满一页就对半切）。
- 会话中途用英文给所有者发了进度消息，他说"中文，我不会英文"。给他的所有文字都用中文，进度消息也一样。

## 2026-11-26（下午）· Claude（Opus 5.5）· G2：A、B 的结果；条款核对和决策 0027；A 的慢版本 H-0009

**进展**
- #22 合并后，所有者手动跑了 trial（运行 45765535965）：T-0004（A）判"不通过"，T-0005（B）判"不通过"。按决策 0026，两个都不花确认集，改等前向数据。数字只在私有存储桶的 `derived/trials/T-0004/`、`derived/trials/T-0005/` 里。
- 条款核对做完：Binance 用户条款（生效日 2026-10-27）、禁止国家名单（2026-01-05 版）、Vision 数据条款（1.0）。结论写进决策 0027 和合规表：GitHub 的服务器在美国，录不了；所有者 2026-11-26 选定在谷歌云东京区录（录制任务另开 PR：代码、一键设置脚本、中文步骤）；研究的前向数据先用月度归档；实盘之前用自己录的数据重新估计和验证模型。所有者居住地的核对结果已经直接告诉所有者，不写进仓库（个人信息）。
- 读条款的方法：binance.com 的条款页面只是个外壳，正文是内嵌的 PDF。用网页抓取工具读 PDF 本身的地址，也就是页面里 `viewer.html?file=` 后面的那一段。用浏览器扩展打开 binance.com 会卡住，不要再用。
- 所有者下载了 A、B 的报告发过来（数字只留在对话里，不进仓库，决策 0011）。定性结论：两个机制成本前都赚钱，B 的"流动性差的反转更强"方向也对；但都是每天换仓，换手太高，吃单成本吃掉大半（B 的成本比收益还多）；而且最近一年成本前的优势也明显变弱。B 只有挂单才可能赚钱，要等 G6 的成交模型，先放着。
- 所有者 2026-11-26 说"有更好的做法就用更好的"。据此：只靠前向数据检验的假说卡从 2 到 3 张减到 1 张，就是 A 的慢版本 H-0009（每周调仓、按 7 天平均费率排序）；其他候选要么换手更高、要么证据更弱，多登记只会多算试验次数。主线转向第二个研究宇宙（见下一步）。
- 这个会话的第二个 PR：H-0009（草稿）和试验卡 T-0006（探索集上估计一次，看换手和成本是否降下来）。顺手修了一处报告文字：研究代码把假说编号 H-0002、H-0003 写死在报告里，两张卡跑同一个候选 A 时会标错；现在编号只由运行框架写在报告标题里。彩排（合成数据）6 张卡 11 秒跑完，T-0006 正常出报告。测试共 381 个。

**下一步**
- T-0006 跑完后：用它的报告决定 H-0009 怎么登记成只靠前向数据检验的假说（预计判"不通过"，因为最近 365 天偏弱）。登记时写死：前向段从 2026-12-01 起（资金费率族要在 2026-11-19 之后，见 U1 的 `[exposure]`）、只检验一次、检验日期、t 门槛和成本倍数；注册前跑 `sqp power`。
- 所有者 2026-11-26 下午说明：系统按国际通用设计，他也可能换地方住，不要按他现在住的地方来限制；本金的量级已在对话里说明（个人信息，不写进仓库）。决策 0028 已按此改写。
- 所有者问能不能把录数据的任务放到谷歌云的亚洲区：可行。Google AI Pro 每月带 10 美元的谷歌云额度，要先在 Google 开发者计划里激活一次。已请他在"A：现在就在东京区录"和"B：等 G5 再录"之间选，推荐 A。选 A 的话：#23 的决策 0027 改成"在谷歌云东京区录"，同时写明规则 10 的谷歌云计算为这一个任务提前；录制范围先放接口补不回来的（持仓量、多空比、合约上下架的快照），再加资金费率和 K 线；部署走持续集成，所有者照步骤在控制台开通服务、给部署身份加权限。
- 第二个研究宇宙：决策 0028（第三个 PR，叠在 #24 上）。下一步按它第 3 条的顺序：先定品种规则和分段边界（看数据之前写死）、写明暴露和证据标准，再核对 Tiingo 的完整条款（打开 tiingo.com 的条款页面要所有者批准；批准没回音就请他把页面内容贴过来）。本金大小会决定调仓频率和持仓个数，到时问所有者一个数量级就够。注意规则 11：不能带进任何 BRAIN 的内容。
- 挂单可行性研究（决策 0028 第 8 条）：先查公开归档里 U 本位合约逐笔成交（trades、aggTrades）和最优买卖价（bookTicker）的文件有多大，按流动性分组抽几个合约、几天；在 GitHub 的运行器上边下载边算，只把汇总写进存储桶，原始文件不进存储桶（记下地址和校验和，可重新下载）。
- 录制任务（决策 0027）：第四个 PR（叠在 #25 上）。代码 `src/sqp/data/binance_api.py`，命令 `sqp record binance-um`；谷歌云上的入口 `scripts/recorder/bootstrap.py`；所有者运行的设置脚本 `scripts/gcp/setup-recorder.sh`；步骤 `docs/gcp-recorder.md`。合并后请所有者照 gcp-recorder.md 做三步，第 3 步把日志发回来；五个数据集都写入了才算成功。试连如果是 451，就换区域（台湾 asia-east1、香港 asia-east2 都可以试）。
- Gemini 审查（https://share.gemini.google/nDFcXyS2wGqa，#24 和 #26 一起审）：#24 没有问题。#26 的三个中危都改了：任务不重试（`--max-retries=0`，418 必须立即停）；写对象或清单失败只记下、不中断后面的数据集，清单改成和原始对象同名，下次运行自动补写缺的清单；入口脚本从代码包的 zip 注释读提交号（2026-11-26 在 GitHub 的真实代码包上核对过），不再匿名调用 GitHub 接口，下载失败会间隔重试。低危的 K 线翻页边界也改了。没采纳的一条：把镜像换成 mirror.gcr.io。谷歌的文档说它只能通过配置 Docker 守护进程来用、直接拉取会在没缓存时失败；而 Cloud Run 在部署时就把镜像导入，每天运行不会再去 Docker Hub 拉。
- 录下的数据还没有接进时点接口：研究要用它时，先写解析和月度表（像决策 0019 那样），何时可知按 `registry/sources/binance-api.toml`。
- btc-eth 复现（迁移验收 A 的另一半）：Binance 一般在月初几天发布上个月的月度归档。每周同步在周二 03:17 UTC 跑，12-01 那次可能还拿不到；必要时请所有者在 12-02 之后手动跑一次 data-sync。
- G2 的时间盒到 2026-12-09 左右，之前要写 G2 验收的决策记录（STAGE 进入 G3）。
- 小 PR：用 arch 在测试里交叉核对 `long_run_ratio`（只加开发依赖，按规则 13 写理由）。
- 继续观察每天 01:23 UTC 的定时运行有没有触发。

**踩到的坑**
- 决策 0026 "从交易接口每天录数据"的计划漏了一件事：GitHub 的服务器在美国，而 Binance 主接口拒绝来自美国的访问（代际传承第 6 节早就写了）。以后计划任何要连交易所的定时任务，先查清楚它在哪里运行。
- 决策 0023 的"后果"里写了几个由探索集画像算出的年度数字。它已合并、只能改状态行，所以没有改。以后连这种汇总数字也不写进仓库，只写定性结论（决策 0011）。

## 2026-11-26 · Claude（Opus 5.5）· G2：按 Gemini 审查修 #19、#20；候选 A、B 的研究代码

**进展**
- 四个 PR 叠在一起：#19（引擎）← #20（阳性对照）← #21（候选 A、B 的代码）← #22（登记 A、B 的试验卡，草稿）。合并顺序就是这个。main 要求检查全绿、而且分支跟 main 同步，所以每合并一个，下一个要先点"Update branch"、等检查变绿再合并。
- Gemini 审了三轮（第一轮 https://share.gemini.google/PV88WySC6yMf ，第二轮 https://share.gemini.google/IfUQ5njoXHmc ，第三轮 https://share.gemini.google/M1YNbjTyrvUt ）。第三轮结论：#19、#20、#21 都可以合并，没有必须修的。每轮的发现和处理写在各 PR 的描述里。
- 2026-11-26：#19、#20、#21 已合并。阳性对照 T-0003 在真实数据上判定**通过**（运行 45762812922；结果指纹 dfb944a6…），引擎可以用来估计 A、B。
- 每天 01:23 UTC 的定时运行在 2026-11-26 没有触发（GitHub 繁忙时会推迟或丢掉定时任务）；当时没有待跑的试验，没有损失。以后每天录前向数据要靠它，要继续观察，必要时补一个备用触发。
- 第三轮的两个小建议放进了 #22（这样 #21 按审过的样子合并）：被检验的组合期数不够时报错，而不是安静地判"不通过"（否则"没估计出来"会被误读成"候选没过"）；报告里写出遇到了多少脏数据。#22 合并就会开跑 A、B，所以它要等阳性对照通过、再请 Gemini 看一眼这两处小改动。

**这个会话里自己发现的问题（都在看到任何结果之前）**
- 阳性对照：20 个合约里只要有一个中途下架（真实数据里 2022 年 5 月的 LUNA 就是），"引擎一致性"就会误判"不通过"。是在故意做坏的合成数据上彩排时撞到的，Gemini 也独立发现了。
- 研究代码能把数字藏进错误类型名（`type("S3.14", …)`），或者用 polars 的调试输出绕过控制台捕获，泄露到公开日志。都已堵上。
- 自相关不只让 t 值虚高，也让年化夏普虚高。功效检验因此改用修正后的夏普，写进了决策 0026（只往下修，回看至少一周）。
- 候选 A 原设计每 8 小时按最近一次费率重排，彩排显示一年换手约 700 倍，吃单成本下必然失败，失败的原因是成本，不是资金费溢价不存在。改为每天调仓、按前一天的平均费率排序。**这是默认，登记试验卡之前所有者都还能改**（参数 `rebalance_hours`）。
- 候选 B：前一日收益改用最后一小时的成交均价计算，避开买卖价差来回跳动造成的假反转（有专门的测试）。

**彩排怎么做**（以后改引擎或研究代码时照做）
- 步骤见 `scripts/rehearsal/README.md`。`make_lake.py` 造 90 个合约的合成归档，含暴跌后下架、全交易所维护、零星缺 K 线。
- 把仓库克隆到临时目录，在那里追加要试的试验卡，然后 `git update-ref refs/remotes/origin/main HEAD`，只改临时副本。
- `GITHUB_ACTIONS=true GITHUB_REF=refs/heads/main GITHUB_EVENT_NAME=workflow_dispatch uv run sqp trial run --repo <副本> --local <存储>`。
- 最近一次：五张卡 7 秒跑完，内存 673 MB；对照"通过"；没有植入优势的 A、B 都"不通过"。

**下一步**
- 等所有者转回复查结果；有问题就修，没有就请所有者按顺序合并。
- #20 合并后，所有者手动跑 trial，或者等 01:23 UTC 的定时运行；看日志里 T-0003 的"判定"。
- 对照"通过"后：开一个只追加两行账本的小 PR，登记 T-0004（A）和 T-0005（B），参数就是 `tests/test_first_candidates.py` 里的 `PLANNED_A`、`PLANNED_B`。
- 不空等，接着做：Binance 接口条款核对和每日前向录制（决策 0026 第 5 条）；btc-eth 复现通道（等 11 月归档）。
- 条款核对已开始（2026-11-26）：Vision 数据条款 1.0（2026-08-26 更新）第 2.1 条覆盖"data.binance.vision 及相关端点"，第 4.2 条禁止"实盘自营交易执行"。Binance 文档让公开行情走 `data-api.binance.vision`，它可能算"相关端点"，所以前向录制不用它，改走 U 本位合约的 `fapi.binance.com`（受 Binance 用户条款管）。还没读：Binance 用户条款（binance.com/en/about-legal/terms）里关于接口、自动访问和行情数据的条文；打开这个网页需要所有者批准，下次先做。

## 2026-11-25 · Claude（Opus 5.5）· G2：横截面引擎和"判定词"（决策 0026）

**进展**
- PR #18 合并后，所有者手动跑了 trial（运行 45612435658）：T-0001、T-0002 跑完，结果指纹都是 `a0fa84ee…`，"重算一致"；智能体在本机用同一份代码重算，也是 `a0fa84ee…`。迁移验收 A 完成一半，"同一试验重跑，指纹一致"完成。
- 所有者 2026-11-25 的决定：先估计候选 A、B（btc-eth 复现放后面）；btc-eth 用到 10-31 的数据（后来改进为：等 11 月归档到了再跑，窗口完全一样）；同意为复现批准读金库（改进为：批准只对一张卡有效）；先做阳性对照；选择规则收紧；成本按吃单；A/B 选完马上开始前向计时。都写进了决策 0026。
- 所有者的目标和两条新规矩写进了 `AGENTS.md`：持续、稳定的高盈利；每次主动提出更好的做法；别让项目空等（能延后的问题先按默认做，等审查时接着写下一步）。

**要如实记下的一件事**
- 为了做 btc-eth 的计划，智能体打开了第二代 myquant 公开仓库里 `research/btc-eth-001/trials.jsonl` 的结果，看到了它在 2023 至 2026 年 OKX 数据上算出的数字（BTC、ETH、SOL 的日收益相关、各检验的系数和判定）。这些数字本来就公开，属于已用掉的族 crypto.cross-asset-transmission；以后只用代码比对，不再人工去看。

**做了什么（这个 PR）**
- `src/sqp/research/engine.py`：横截面组合的引擎，纯计算。时点规则：在 t 时刻只用 t 时刻可知的信息，持有 (t, 下一个调仓时刻]；入场价要新鲜，出场价用最后可知的价格（下架的合约按最后一个价格出场，不会从样本里消失）；美元中性、总敞口 1；按换手扣成本。结果取 10 位有效数字，避免求和顺序改变指纹。
- `src/sqp/stats.py`：`detection_power`（把握）、`sharpe_standard_error`（考虑偏度和肥尾）、`deflated_sharpe`（按试验次数折损）。
- `research-boundary` 允许研究代码调用引擎里定义的函数。
- 研究可以返回一个判定词（`VERDICTS`：通过、不通过、一致、不一致），运行日志打印；H-0001 也开始给出"一致"。
- 试验卡可以写 `tests`（一次运行里有几组检验），就计几次。
- 测试共 317 个。

**下一步（叠在这个 PR 上写，不空等）**
- PR：阳性对照 H-0006 的研究代码和试验卡（四组，tests = 4）。
- PR：A、B 的研究代码、试验卡和选择代码。阳性对照通过之后才合并，因为合并就会被每天的定时运行跑掉。
- 同时准备：Binance 接口条款核对和每日前向录制；btc-eth 的复现通道（批准只用一次）。

## 2026-11-25 · Claude（Opus 5.5）· G2 第 3 个 PR：H-0001 跑通整条链（迁移验收 A 的一半）

**进展**
- PR #16、#17 已由所有者合并（Gemini 审了三轮，最后一轮结论：#16 一条误拦已修，#17 没有阻塞问题）。
- 合并后跑了 data-sync（运行 45606127831）：没有新文件；给以前的分块补写校验值 357 个（82 + 82 + 82 + 111），和分块数一致。

**做了什么**
- 研究代码 `src/sqp/research/studies/thin_slice.py`：按第二代 finance-research 的方法、同一个种子生成合成世界，时点规则和 `sqp.data.pit` 相同（可知时刻不晚于决策时刻的最新版本）。本地算出的 141 对、相关系数 0.363055830755、置信区间和第二代逐位一致（差 0 个标准误）。
- 假说卡 `registry/hypotheses/H-0001.toml`（合成数据，草稿即可）。
- 试验账本的前两张卡：T-0001 跑一次；T-0002 是 T-0001 的重跑，用来验收"同一试验重跑，指纹一致"。合成数据，都不计次数。
- 测试 `tests/test_thin_slice.py`：登记的参数能重算出第二代的结果；结果确定；决策时刻只看得到首发值。

**Gemini 审查（https://share.gemini.google/PUTzG4yYZXzi）：没有必须修的；6 条改进全部采纳**
- 它独立核对过：随机数顺序、取整（`round` 和第二代先格式化再转回的结果逐位一致）、日期边界、公式都和第二代一致。
- "一个标准误"对同种子的合成数据太宽：故意泄漏一半修订值，差距也只有 0.35 个标准误。现在结论按"配对数相同、绝对差小于 1e-9"判定一致，标准误只作参考（改用和费希尔区间一致的 n-3）。
- 假说卡和报告写明验证范围：运行框架和重现链路，不覆盖 `sqp.data.pit` 本身。
- 补测试：第二代的全部 10 个指标；两张卡参数相同；报告文字也确定；可知时刻正好等于决策时刻、最新版本胜出、时钟上限的边界。
- 原试验失败时，重跑卡不再每天报错，而是安静地等着（`pending` 跳过原试验还没跑完的重跑卡）。
- 研究代码拒绝收到时点接口；第二代的对照值改为可选；配对太少、置信水平不合理时说清原因。

**合并后**
- 每天 01:23 UTC 的定时运行会依次跑 T-0001、T-0002；也可以手动触发 trial。日志里应当有两份一样的输入、结果指纹和"重算一致"。

**下一步**
- 迁移验收 A 的另一半：btc-eth-001 用 Binance 数据盲复现（所有者 2026-11-25 的决定）。它的数据时段跨过 U1 的确认集、金库和前向，要先设计"复现已用掉的族"的读取通道（独立审查）。
- 在探索集上估计候选 A 和 B（研究地图第 1 节）。

## 2026-11-25 · Claude（Opus 5.5）· G2 第 2 个 PR：运行框架（决策 0025）

**做了什么**（叠在 PR #16 上，#16 先合并）
- 决策 0025：试验先登记后跑（方案 D）。规程第 6 节"怎么记"改写。
- `src/sqp/research/trials.py`：试验卡的格式、检查和计数。编号来自账本的 `seq`（seq 7 就是 T-0007）；登记即计数；合成数据和指纹一致的重跑不计。
- `src/sqp/checks/trials.py`：新规则 `trial-card`。
- `src/sqp/research/run.py` 和命令 `sqp trial run [编号]`（不写编号就跑所有没开始的卡）：
  - 卡必须在 main 上，而且整本试验账本都合规；只在 Actions 的 main 上跑；
  - 确认检验先写 `ledger/confirmations/<宇宙>/<假说>.json`，每次试验都先写 `ledger/trials/<编号>.started.json`，然后才读数据；
  - 探索集的卡不带假说编号，时点接口因此拒绝探索集以外的数据；
  - 结果和报告写进 `derived/trials/<编号>/`，指纹写进 `ledger/trials/<编号>.completed.json`，日志只打印对象名和指纹；
  - 出错时只记错误类型和代码位置（`.failed.json`），不记错误信息。
- `src/sqp/research/studies/__init__.py`：研究代码的约定（`run(pit, params) -> Outcome`）和标准报告的 9 个章节。
- 工作流 `trial.yml`：手动（可写编号）或每天 01:23 UTC。
- 测试新增 29 个。

**Gemini 审查 PR #17：7 条，逐条核实，全部属实，已修**
1. 高：前向或金库的卡带着假说编号，时点接口因此也放行确认集，可以登记多张前向卡反复读确认集。修法：时点接口新增 `allowed`，运行框架按卡上的段传入，只放行探索集和那一段（顺带解决了"确认检验的卡读得到前向数据"）。
2. 高：检查只拒草稿，运行时只认 registered/confirmed，二者不一致；批准记录不验链；而且每次运行都对整本账本做严格检查，以后假说改了状态或研究代码改了名，所有后面的试验都会被卡住。修法：严格检查（研究代码、假说状态、批准）只对 PR 新加的卡和要跑的那张卡做；状态要求和时点接口一致；批准记录验链。
3. 中：研究代码里的 `print` 会把数字打进公开日志。修法：运行时把研究代码的输出收进存储桶的 `console.log`。
4. 中：重跑指纹对不上时"下一个 PR 追加更正"没有实现。修法：重跑一律计数（多报可以），报警时写明代码提交是否相同。
5. 中：先写确认标记、后写开始标记，中间崩溃会让这张卡每天被定时运行捡起、每天失败。修法：先写开始标记。
6. 低：参数只做了浅拷贝；结果序列化在 try 外面；NaN 会写出不标准的 JSON。都已修。
7. 低：工作流的 checkout 加上 `persist-credentials: false`；补了测试。

**Gemini 合并复查（#16 第三轮、#17 第二轮，https://share.gemini.google/244dvcbzIO2m）**
- 之前的发现：#16 全部修好；#17 有 2 条部分修好，这次补完。
- #16 新发现 1（高，必须修）：`from sqp.research.studies import SECTIONS` 被误拦（常量没有 `__module__`）。已修：明确列出名字的模块只核对名单，只有 `sqp.stats` 这种不列名字的才要求"自己定义"。
- #17 新发现 2（中）：重跑的提示文字还写着"不计次数""追加更正"（上次的替换被格式化工具挡掉了，没生效）。已改，并写明代码提交是否相同。
- #17 新发现 3（中）：本地不带 `--base` 跑 `sqp check` 时会严格检查所有旧卡。已改为只查账本级规则。
- #17 新发现 4（低）：一个测试名不副实。已改成真的去读前向数据。
- 踩到的坑：用脚本替换文字之前，ruff 可能已经改了换行；替换后要用 `assert` 确认真的换掉了。

**已知的限制**
- 研究代码返回的报告正文原样存进存储桶，里面有数字是正常的；日志里没有。

**下一步**
- PR 3：H-0001（合成数据的细线）的研究代码和第一张试验卡，跑通整条链。

## 2026-11-25 · Claude（Opus 5.5）· G2 第 1 个 PR：研究代码的边界和分块校验值

**所有者的决定**
- 试验记账用方案 D，并且加上补救：每次试验跑之前，先把试验卡登记进仓库（智能体开 PR，所有者合并）；GitHub 只跑登记过的试验；结果只进存储桶；运行日志打印结果的指纹（只能用来核对，看不出数字）。PR 2 要附一份决策记录，修改规程第 6 节"由运行框架自动写入 `trials.jsonl`"的说法。

**做了什么**
- 新的治理检查 `research-boundary`（`src/sqp/checks/research.py`）：
  - `src/sqp/research/studies/` 里的代码，导入用白名单；
  - 从 `sqp.data.pit` 只能取 `PointInTime`、`AccessRefused`、`IntegrityError`、`Segment`；
  - 不能用下划线开头的名字、读写文件的函数（`read_*`、`scan_*`、`write_*`、`sink_*`、`load*`、`save*`、`(de)serialize`），也不能用 `open`、`eval`、`getattr` 等内置函数；
  - 自查时另外堵了三条路：polars 的 SQL（文字里能写 `read_parquet`）、`get_type_hints`（会把注解文字当代码执行）、生成器和异常的栈帧属性（`gi_frame.f_globals` 不带下划线也能拿到全局变量）；
  - 运行框架本身（PR 2）放在 `src/sqp/research/` 下、`studies/` 以外，不受限制。
- 分块校验值：
  - 每个有数据的分块，构建时依次写 `.parquet`、`.sha256.json`、`.inputs.json`；
  - `sqp data build` 会给以前建的分块补写校验值；
  - 时点接口读每个分块都核对校验值（存储和本机缓存都核对；校验值只从存储读）；没有校验值就拒绝。
- 测试：新增 43 个，共 194 个（审查后 225 个）。

**Gemini 审查（第一轮，2026-11-25）：5 条，逐条核实**
- 第 1 条（高）属实，而且比报告的更宽：白名单上的模块会带着别的模块（`dataclasses.sys`、`dataclasses.inspect`、`typing.operator`、`enum.bltns`，polars 更是直接带着 `os`、`io`、`contextlib`），`operator.attrgetter("_store")(pit)` 能原样通过检查；`getattr`、`open` 写成属性形式（`x.open`）也拦不住。改法：检查器在审查时真的解析每个导入的名字和每条 `名字.属性` 链，解析出来是名单以外的模块、或者是危险的内置函数，就拦下；名单上的模块里找不到的名字一律拦下；`sqp` 的模块只接受在它自己里面定义的名字（PR 加一个转手导出也没用）；模块只能按确切的名字导入，不再默认放行子模块；另外把 `sys`、`os`、`operator` 这类模块名在任何位置都拦下。
- 第 2 条（高）属实：文件名以 `__init__.py` 结尾（如 `h0001__init__.py`）时，相对导入多算了一层，`from .. import run` 能通过。已改为按文件名判断；超出顶层包的相对导入直接拦下。
- 第 3 条（低）属实已修：两次构建同时补写校验值时不再报错；判断存储上限时算上校验值文件。
- 第 4 条（低）属实已修：校验值文件损坏时一律报 `IntegrityError`；每个分块只算一次哈希。
- 第 5 条（测试缺口）已补：Gemini 给的每个绕法都成了回归测试，另加相对导入、没有行的分块、损坏的校验值文件、并发补写。测试共 225 个。

**Gemini 复查（第二轮）：上一轮 5 条里 4 条已修好，第 1 条部分修好；新发现 2 条（中），属实已修**
- 误拦正常代码：单下划线的局部名字（`_`、`_helper`）、`load_window` 这类本地名字、polars 的 `.list.eval`、`.arr.eval`。现在裸名字只拦双下划线、危险内置函数和保留的模块名。
- 赋值能绕过属性链追踪：`t = typing; t.warnings.formatwarning(...)` 能读本机任意文本文件。现在模块只能写成 `模块.名字`，不能赋给变量、当参数、放进列表；同一个名字不能导入两次；研究代码之间不互相导入（共用的计算放 `sqp.stats`，先审查合并）；`warnings`、`linecache` 等也加进保留名字。

**合并后必须做**
- 手动触发一次 data-sync（不勾选"只列计划"），给已有的约 357 个分块补写校验值。补写之前，画像和研究都读不了数据。预计几分钟，下载约 1.6 GB，存储桶的流出费用约 0.2 美元（估计，置信度中）。

**下一步**
- PR 2：运行框架和试验卡（方案 D），附决策记录。

**踩到的坑**
- 测试数据里，23:30 之前可知的 K 线只有 1 根（收盘时间加 1 毫秒才可知）。

## 2026-11-25 · Claude（Opus 5.5）· G2 运行框架：计划和所有者的决定

**所有者的决定（2026-11-25）**
- 开始读数据之后崩溃的运行，也算一次试验（多报可以，漏报不行）。
- 迁移验收 A 的 btc-eth-001 用 Binance 数据重做，而且是**盲复现**：运行只输出"和第二代是否一致、差几个标准误"，不输出确认集、金库、前向时段的任何其他数字。
- 运行框架分 3 个 PR，每个 PR 合并前单独请 Gemini 审查：①静态检查和分块校验值；②运行框架；③用 H-0001 跑通。
- 和所有者说话的规矩写进了 `AGENTS.md` 第 4 节：用大白话；每个决定先说清楚影响，选项只写"要做什么、花多少时间、最坏会怎样"。

**还没定**
- 试验记录怎么进仓库：智能体推荐方案 D（先在仓库登记试验卡，GitHub 只跑登记过的，结果只进存储桶），等所有者确认。选 D 要在 PR 2 里加一份决策记录，修改规程第 6 节"由运行框架自动写入"的说法。

**查到的事实**
- btc-eth-001 用的是 OKX 的日线（每天 16:00 UTC 开盘），时段 2023-01 至 2026-11，横跨 U1 的确认集、金库和前向。
- GitHub 文档（2026-11-25 查）：用 Actions 自带令牌开的 PR，触发的 `pull_request` 运行要有人点批准；`pull_request_target`（`gate` 用的）是否也这样，没查到。

## 2026-11-25 · Claude（Opus 5.5）· G2 开头：导入第一代的录制数据（决策 0024）

**做了什么**
- PR #12 合并后连跑两次画像（运行 45575324377、45575452297）：第二次报告"重算一致"。新的键是 `code-388f0e772673-inputs-8ebbcb406a70`，指纹 `0fe213a4…`。和 G1 时不同是预期的：输入指纹改成按内容算，摘要多了一列。
- 所有者选定"只读令牌，定期导入"（决策 0024）：
  - `sqp data gen1` 把第一代三个分支的 git 历史存成 bundle：第一次存完整历史，以后只存新增的提交；
  - 最新的清单列出每个分支导到了哪个提交；
  - 断更、历史被改写、超出存储上限都会报警，运行失败；
  - 工作流 `gen1-import.yml` 每天跑一次，令牌在只许 main 使用的环境 `gen1` 里；
  - 测试 13 个。
- Gemini 审查 3 条：第 1 条（环境会改变身份令牌的 `sub`）核实后不成立，谷歌云的条件不看 `sub`；第 2、3 条属实已修（重试时复用已存的 bundle；一个分支出错不影响其余分支）。
- 量过第一代的数据：fakeout-backtest 的 `data/gex/` 约 0.9 MB，orderflow 的 `gex-data` 不到 0.1 MB、`lab-data` 约 3.5 MB；两个仓库连同全部历史约 12.9 MB、4.7 MB。

**结果**
- 所有者建好了令牌和环境 `gen1`，Gemini 审查后合并了 PR #13。
- 第一次手动导入（运行 45585021863）成功，没有报警。清单是 `manifests/gen1/20261125T092430Z-4817a3.jsonl`：
  - `fakeout-backtest/main`：43 个提交，约 13.0 MB；
  - `orderflow/gex-data`：127 个提交，约 56 KB；
  - `orderflow/lab-data`：36 个提交，约 3.6 MB。

**下一步（G2）**
- 核对第一次定时导入（每天 21:41 UTC）：应该只存新增的提交，或者报告没有新提交。
- 运行框架：一条命令跑一次试验，自动写 `trials.jsonl`；静态检查（研究代码只能通过 `sqp.data.pit` 读数据）；确认检验先写存储桶标记、再读数据；分块校验值。
- 在探索集上估计 A 和 B（给出逐年结果），按研究地图的规则选第一个假说并注册。

**踩到的坑**
- 恢复 bundle 要用裸仓库（`git init --bare`）：普通仓库不让往当前分支里取。
- 环境名在工作流里引用了、却还没建时，GitHub 会自动建一个没有任何保护的同名环境。
- 第一代的定时任务常被 GitHub 推迟好几个小时，有时跳过：`gex.yml` 定在 08:17 UTC，实际提交在 16:00–20:30 UTC。断更阈值因此定为 2～3 天。

## 2026-11-25 · Claude（Opus 5.5）· 独立审查后加固（0022）；G1 验收（0023）

**做了什么**
- 探索集画像跑了两次（运行 45557925573、45558079002）：第二次报告"重算一致"，指纹 `f8f908fa…`。所有者下载了摘要，智能体做了解读。
- 所有者请 Gemini 对时点接口做红队审查，共 8 条发现。逐条核实后全部属实并修复（决策 0022），要点：
  - 分段只认 main；
  - 确认集、前向和金库只能在 GitHub Actions 的 main 上读（看 `GITHUB_ACTIONS` 和 `GITHUB_REF`）；
  - 状态白名单是 registered 和 confirmed，研究宇宙必须一致；
  - 时间一律换算成 UTC；`start` 晚于 `end` 就报错；
  - 拒绝记录同时写进存储桶的 `ledger/refusals/`；
  - 缓存原子写入；`pit.inputs` 记录每个分块的 SHA-256；
  - 分块编号可以超过 99；
  - 测试从 8 个增加到 22 个。
- 第二轮复查（Gemini）：第一轮的 8 条确认已修好或部分修好；新发现 7 条，全部属实并修复，测试增加到 31 个：
  - 拒绝记录写失败时报出来，不再吞掉；
  - 触发方式必须是 `schedule` 或 `workflow_dispatch`，而且 `HEAD` 必须等于 main；
  - 本地账本和存储桶分别写入；
  - 研究宇宙、用途、`inputs` 改为只读；同一个分块两次读到不同内容就报 `IntegrityError`；
  - `authorize()` 改为私有的 `_authorize()`，在里面换算 UTC；
  - 临时文件出错时清理；检查空段。
- 第三轮复查（Gemini）：第二轮的修复全部确认，没有必须修的问题。唯一的新发现（排队期间 main 前进会误拦）核实后在现有工作流里不成立，理由写进了决策 0022。
- 画像文件标明 UTF-8（`Store.put` 新增 `content_type` 参数）；输入指纹按内容算；摘要里的中位数改为"不含默认费率"。
- 决策 0023：G1 验收，`STAGE` 进入 G2。三项没做完的交付移到 G2：第一代数据导入、其他数据源、每日前向数据。

**下一步（G2）**
- 合并后连跑两次画像，确认新代码"重算一致"。
- 第一代数据导入：两周之内完成。
- 运行框架：一条命令跑一次试验，自动写 `trials.jsonl`，并做静态检查（研究代码只能通过 `sqp.data.pit` 读数据）。
- 在探索集上估计 A 和 B（给出逐年结果），按研究地图的规则选第一个假说并注册。
- 分块校验值；确认检验先写存储桶标记、再读数据（路线图 G2 一节）。

**踩到的坑**
- 写文件之前，如果文件在别的分支上被改过，要先读一次，否则写入工具会拒绝。
- 智能体的会话没有谷歌云凭据，这是有意的：它就是决策 0022 的硬边界。
- 修复本身也会带来问题：第二轮的 7 条新发现大多出在第一轮新加的代码上。改完守卫代码，要对着这一轮的改动再复查一次。
- GitHub 重跑旧的运行时，用的是当时的提交，之前通过的部署审批也会自动通过（GitHub 文档）。G2 的"只做一次"和 G5 的生产部署都要考虑这一点。
- 判断 GitHub Actions 里会发生什么，用真实运行的日志核对，别只靠推理：`actions/checkout` 的取数命令是 `fetch … origin +<触发运行的提交>:refs/remotes/origin/main`。

## 2026-11-25 · Claude（Opus 5.5）· 第一次全量数据和探索集画像（决策 0021）

**做了什么**
- 第一次全量同步（运行 45529064043）：90,207 个文件、1,763.6 MB，全部校验通过，0 失败，用时约 40 分钟。
- 第一次整理（运行 45536660518）：存储桶合计约 3.4 GB，没有重复，没有超出上限，用时约 17 分钟。

  | 数据集 | 分块 | 行数 | 大小 |
  |---|---|---|---|
  | 资金费率 | 82 | 2,847,133 | 13.2 MB |
  | 1 小时 K 线 | 82 | 16,547,592 | 597.5 MB |
  | 1 小时标记价格 | 82 | 16,724,718 | 406.0 MB |
  | 现货 1 小时 K 线 | 111 | 15,997,216 | 594.0 MB |

- `src/sqp/data/profile.py` 和命令 `sqp data profile`：
  - 只通过时点接口读探索集；
  - 只描述：分布、持续性、流动性三等分、2022 年；
  - 结果写进 `derived/profiles/`；同样的代码和输入会得到同样的指纹。
- 工作流 `.github/workflows/profile.yml`，只能手动触发。
- 时点接口新增 `columns` 参数（只读需要的列），以及 `read_keys`（读过哪些分块，用来算输入指纹）。
- 所有者简报第 6 节：怎么从控制台下载画像。

**下一步**
- 合并后连续触发两次 profile：第一次写入，第二次应当报告"重算一致"。
- 请所有者下载 `.md` 发回来；然后提议 G1 验收（`STAGE` 进 G2 要另开决策）。

**踩到的坑**
- 合成测试数据里，不同合约用了同一个压缩包成员名，结果被当成重复去掉了。真实的 Binance 压缩包里，成员名带合约名，和修改时间一起写进压缩包，所以不同合约不会是相同的字节。按压缩包字节去重是安全的，只会去掉真正的副本。
- 智能体这边没有谷歌云凭据，看不到画像里的数字，只能由所有者下载后发过来。

## 2026-11-25 · Claude（Opus 5.5）· 时点接口和金库守卫（决策 0020）

**做了什么**
- `src/sqp/data/pit.py`：`PointInTime(repo_root, store, purpose=..., cache_dir=...).table(dataset, end=..., start=...)`。
  - 只返回 `knowable_time` 在 `[start, end]` 内的行。
  - 一行数据按它的 `knowable_time` 归入某一段。
  - 探索集随便读；确认集和前向数据要有已注册的假说；金库还要批准。注册和批准只认 `origin/main` 上的文件（`git show`）。
  - 被拒绝的请求追加到 `registry/ledger/refusals.jsonl`。
  - 读的时候只读有 `.inputs.json` 的分块；本机缓存按对象名存。
- `tests/test_pit.py`：G1 验收标准的前两条（前视写不出来、金库要批准并留下记录），外加三项：注册必须已合并、给别的假说的批准不算、时间不带时区就报错。

**没做完**
- 探索集画像，也就是 G1 验收标准的第三条。

**踩到的坑**
- 时段的两端都包含：在 `[23:00, 02:00]` 里，可知时刻为 23:00、00:00、01:00、02:00 的四根 K 线都算进去。

## 2026-11-25 · Claude（Opus 5.5）· 月度研究表（决策 0019）

**做了什么**
- 第一次同步：
  - 先只同步 BTCUSDT 试跑（运行 45528982985）：357 个文件，成功。
  - 全量同步（运行 45529064043）在这个 PR 写的时候还在跑，结果见下一条交接记录。
- `src/sqp/data/parse.py`：
  - K 线（含标记价格、现货）和资金费率各有解析规则；
  - 自动识别有没有表头；现货的微秒时间戳换回毫秒；
  - 每行带 `knowable_time`：K 线是收盘时间加 1 毫秒，资金费率是 `calc_time`。
- `src/sqp/data/build.py` 和命令 `sqp data build`：
  - 每个数据集每个月一个分块：`.rNN.parquet` 加 `.rNN.inputs.json`，后者是提交标记；
  - 晚到的原始文件进下一个分块；内容相同的原始文件只留一份；有存储上限。
- data-sync 工作流在同步之后自动整理；只列计划的手动运行不整理。
- 所有者简报第 2 节写明了合并前看哪三处，以及永远不要勾选 bypass。
- 新依赖 polars 2.2.0。
- 本机实测 BTCUSDT（只看了格式和行数，没有看数值）：
  - 四个数据集共 357 个月度分块，2 秒；
  - 再跑一次，新建 0 个；
  - 整理后的表和原文件差不多大。

**下一步**
- 时点接口：
  - 按 `knowable_time` 读月度表，读的时候 `knowable_time` 不能超过时钟上限；
  - 探索集随便读；确认集和前向数据要有已注册的假说；金库要有 `approvals.jsonl` 里的批准；
  - 被拒绝的请求写进 `registry/ledger/refusals.jsonl`。
- 读月度表时只读有 `.inputs.json`、并且 `rows > 0` 的分块。

**踩到的坑**
- polars 2.x 的 `from_epoch` 加上时区以后，时间单位显示为 us。这不影响什么，各数据集之间是一致的。

## 2026-11-25 · Claude（Opus 5.5）· Binance 公开归档同步（决策 0018）

**做了什么**
- 环境自检（运行 45524749174）全部通过：
  - 存储桶的六项检查都过了，包括覆盖和删除被权限拒绝；
  - GitHub 运行器访问 Binance 公开数据站，返回 HTTP 200。
- 决策 0018：Binance 公开归档原样存进存储桶，取代路线图里"只记地址和校验和"的写法。
- 数据源登记 `registry/sources/binance-vision.toml`：四个数据集，合约按文件夹名的规则选取，带 SETTLED 的文件夹也算。
- `src/sqp/data/vision.py` 和命令 `sqp data sync`：
  - 列表跟随分页；
  - 每个文件核对大小和 MD5（ETag）；ETag 不是普通 MD5 时，改用官方的 `.CHECKSUM`；
  - 清单每 2,000 条写一个文件；
  - 上游替换只报告；
  - 有存储上限 `[limits] max_bucket_bytes`。
- `.github/workflows/data-sync.yml`：每周二 03:17（UTC）自动跑，也可以手动触发，可以只同步指定的合约，或者只列计划。
- 本机实测：
  - 全量只列计划：935 个永续合约、479 个现货交易对、90,564 个文件、1.77 GB，用时 48 秒。
  - 只同步 BTCUSDT：357 个文件全部校验通过；再跑一次，没有要下载的。

**下一步**
- 合并后手动触发 data-sync 做第一次全量同步。预计约 1 小时；写入操作的一次性费用约 0.5 美元。
- 时点接口、金库守卫和 `refusals.jsonl`；精简数据集；探索集画像。
- 解析时注意：
  - 现货 K 线从 2025 年起时间戳是微秒；
  - 资金费率的列是 `calc_time, funding_interval_hours, last_funding_rate`；
  - K 线文件有表头。

**踩到的坑**
- 测试里检查"有没有下载 CHECKSUM"，不能只看网址的结尾：列表请求的 marker 参数也可能以 `.CHECKSUM` 结尾。
- `.gitignore` 里的 `data/` 会忽略任何名为 data 的目录，第一次推送时漏掉了 `src/sqp/data/`：本机测试全过，持续集成里的 ruff 却报错。已经加了例外 `!src/sqp/data/`。ruff 也遵守 `.gitignore`，被忽略的文件它不检查也不格式化，所以本机的 ruff 全过不代表新文件被检查过。新建目录后，先用 `git status` 确认文件真的被加进去了。

## 2026-11-25 · Claude（Opus 5.5）· 谷歌云开通完成；存储层和环境自检

**做了什么**
- 所有者跑完开通脚本：项目 `self-quant-pro`，存储桶 `self-quant-pro-sqp-data`。
- 决策 0017：
  - 三项值写进 `config/storage.toml`。原因：代理不允许调用 Actions 变量的接口，而且这三项都不是密钥。
  - 新增 `.github/workflows/env-check.yml`，只能手动触发，检查两件事：存储桶只增不改；运行器能访问 Binance 的公开数据（只打印状态码）。
- `src/sqp/storage.py`：只增不改的存储层，有两种后端。
  - 本机目录：先写临时文件，再用硬链接放到正式名字下。
  - 谷歌云存储桶：写入时带 `if_generation_match=0`；如果权限层先拒绝，再查一次名字是否已经存在。
- 新命令 `sqp storage check`：`--local` 检查本机目录；`--expect-append-only` 同时确认权限层拒绝覆盖和删除。
- 新依赖 `google-cloud-storage`。

**下一步**
- 合并后用 `workflow_dispatch` 触发 env-check，看结果。
  - 失败在"连上谷歌云"：检查身份提供方的条件，和 `config/storage.toml` 里的值。
  - 失败在 Binance：改用 Colab 或 Mac mini 下载数据。
- 然后写数据源登记和下载器（按 `.CHECKSUM` 校验；上传前检查存储桶总量）。

**踩到的坑**
- 本会话的 GitHub 代理不允许调用 Actions 变量的接口（`/actions/variables` 返回 403）。

## 2026-11-24 · Claude（Opus 5.5）· 评估 Google AI 模式的建议；决策 0016

**做了什么**
- 所有者转来一段 Google AI 模式的对话，内容包括：GPU 榨干、Colab 每月 200 计算单元、网盘当数据湖、大模型另类数据、深度学习、ONNX 部署。逐条核对后分三类处理。
- 有用，已采纳：
  - Colab 用完就释放运行时，写进成本护栏第 9 条。
  - AI Studio 要求预付 5 美元，只和 Gemini API 有关，写进开通说明第 1 步。
  - Colab 每月 200 计算单元（2026-11 核对），写进架构第 3 节。
- 它漏掉、我们补上的：语言模型特征的前视偏差，定为决策 0016。同步更新了规程第 2 节、架构第 7 节、假说卡模板和研究地图。
- 不采纳，并写明原因：GPU 暴力搜参数、先上深度学习、网盘当数据湖、几周做到实盘。写在架构第 3.1 节和第 8 节"常见的诱惑"；`AGENTS.md` 第 0 节加了一行指向它。
- 关键数字：在确认集上做一万组试验，纯噪声里最好的夏普期望是 2.92，和门槛 2.90 一样高（`sqp.stats.expected_max_sharpe`）。

**踩到的坑**
- `expected_max_sharpe` 的第二个参数是年数，不是天数：639 天要换成 1.75 年。
- 用 WebFetch 读 Google AI 模式的分享链接被限流了，改用 Claude in Chrome 读到了全文。

## 2026-11-24 · Claude（Opus 5.5）· G1 开始

**做了什么**
- 决策 0015（所有者）：G1 现在开始，不等 finance-research 的决定；`STAGE` 改为 G1。数据层从头写，只参考第二代的设计。
- 核对了谷歌云的两处事实（2026-11-24）：
  - AI Pro 的每月 10 美元赠金可以在 AI Studio 里领取。
  - 封顶预算已正式发布，但不暂停存储。
  - 成本护栏、宪章、架构，以及 0003、0010 的状态行都已更正。
- 新增 `docs/gcp-setup.md` 和 `scripts/gcp/setup-storage.sh`。所有者在 Cloud Shell 里跑一行命令，脚本建这几样东西：
  - 私有存储桶，放在 us-central1。
  - 直接的 Workload Identity Federation：按仓库和所有者的数字编号认，只放行 `main` 上定时或手动触发的工作流。
  - 存储桶权限只有 `objectCreator` 和 `objectViewer`。
  - 预算提醒。
- 脚本用假的 gcloud 跑过五种情况：全新、已存在、预算失败、ID 写错、取消。shellcheck 没有告警。

**没做完 / 等所有者**
- 所有者按 `docs/gcp-setup.md` 开通谷歌云，把最后三行（`GCP_PROJECT_ID`、`GCP_WIF_PROVIDER`、`SQP_BUCKET`）发回来。
- 收到后，用 `gh variable set` 写进仓库的 Actions 变量。这三项不是密钥，但不写进代码，日志里也不打印存储桶名。

**下一步：G1 的代码，按顺序，每步一个 PR**
1. 数据源登记：Binance Vision 的 U 本位永续资金费率、1 小时 K 线、1 小时标记价格，以及现货 1 小时 K 线。每个数据源写明条款核对的结论。
2. 下载器：
   - 按 `.CHECKSUM` 校验。
   - 原始层只增不改，有两种存储后端：本机和谷歌云存储。
   - 上传带 `if_generation_match=0`，上传前先检查存储桶的总量。
3. 时点接口：可知时间、时钟上限、金库守卫、`refusals.jsonl`。
4. 探索集画像：一条命令能重算；结果只写进私有存储桶，日志只打印计数和指纹。

新依赖都要在 PR 里写理由，候选是 `google-cloud-storage`，以及 `pyarrow` 或 `polars`。

**踩到的坑**
- 这个会话的 `gh api` 只能访问本仓库。读别的公开仓库用 `git clone --depth 1`，只读，不运行。
- 开了 `set -o pipefail` 时，`命令 | grep -q` 可能因为 grep 提前退出而误判。先把输出存进变量，再用 grep。
- 还没核实 GitHub 的美国运行器能不能访问 data.binance.vision（估计能，置信度中）。第一次运行数据工作流时会验证；不行就改用 Colab 或所有者的 Mac mini。
- 2026-11-25 所有者在 PR 合并前就运行了开通命令：当时 `main` 上还没有脚本，`bash <(curl -fsSL ...)` 遇到 404 时什么也不做，悄悄回到提示符；所有者接着输入 `yes`，运行的是 Unix 的 `yes` 命令，屏幕上不停地打印 y。已经改成先下载、下载成功再运行，说明里也写了"看到确认提示才输入 yes"。给所有者的一行命令，失败时必须看得见。

## 2026-11-24 · Claude（Opus 5.5）· 研究可行性地图第二版

**做了什么**
- 用所有者的 Chrome 打开了 Gemini 深度研究报告（共享页面要用浏览器渲染，WebFetch 只能拿到空壳），并核对了会改变结论的来源。
- 关键发现：资金费率 carry 2024 年起明显衰退（arXiv:2510.14435：全样本夏普 6.45，2024 年起 4.06，2025 年转负；He 等：散户成本下比特币 1.8），正好覆盖 U1 的确认集。
- 决策 0014：已发表的结果也算暴露；注册必须写 `literature_exposure`，`sqp check` 执行。
- 地图第二版：第一个确认检验改为在"中小合约横截面资金费率"（A）和"流动性越差、反转越强"（B）之间按写死的规则二选一。

**下一步**
- 所有者合并之后，G1 等所有者对 finance-research 的决定（约 2026-12-08）。
- G3 结束时，所有者决定要不要加一个历史更长的研究宇宙。

**踩到的坑**
- Gemini 报告会把论文里的数字读错（例如把 He 等的散户成本说成"极低费率"），关键数字一定要回到原文核对。

## 2026-11-24 · Claude（Opus 5.5）· G0 之后：研究可行性地图

**做了什么**
- 决策 0012（所有者）：研究的关键路径不依赖自己采集的数据；目前不做实盘。
- 决策 0013：核对 myquant 的 microstructure-4a/4b 和 funding-history 实际看过的数据，修正 U1 的暴露：资金费率族只用掉金库（`vault_burned`），微观结构族没有暴露。
- `docs/research-map.md` 第一版：功效与成本约束、候选假说族排序、G1 的最小数据切片。结论：确认集只能确认扣成本后年化夏普约 2.9 以上的效应，第一个检验选资金费率 carry。
- 所有者简报：只允许合并提交时，合并按钮没有下拉选项，这是正常的。

**没做完 / 等所有者**
- 所有者的 Gemini 深度研究报告没打开：共享链接会跳转到 gemini.google.com，这一步要所有者批准，当时没有人批准。下次请所有者在批准提示出现时点同意；或者把报告导出成 Google 文档（用 Google Drive 连接器读），或者直接粘贴全文。
- 核对之后更新地图的第 3、6 节。

**下一步**
- 核对 Gemini 报告：每个关键数字找到原表，至少两个独立来源。
- G1 开始时新增数据源登记：Binance 现货 K 线、U 本位 1 小时 K 线。
- 查公开归档里有没有强平的历史数据。

**踩到的坑**
- 第二代 finance-research 的假说卡 H-0002 至 H-0008 已经做过详细的功效计算和文献核实，先读它们，别重算。

## 2026-11-24 · Claude（Opus 5.5）· G0 收尾

**做了什么**
- G0 验收完成：推送保护和密钥扫描已打开；只允许合并提交；分支规则要求 `tests` 和 `rules` 两个检查，来源都是 GitHub Actions。都用 GitHub 接口核实过。
- 第一代的录制任务都还在正常跑：fakeout-backtest（私有，GEX 每日记录，最近一次 2026-11-23）、orderflow（私有，`gex-data` 和 `lab-data` 分支，最近一次 2026-11-24）。两个私有仓库过去 30 天约用 210 分钟 Actions，远低于免费额度。
- 决策 0011：由第三方数据算出的数值不进公开仓库；继承记录重新生成，只保留标识、日期、状态和指纹；新增 `derived-results` 检查；记下 Binance Vision 条款的核对结论（可以研究，不能用于实盘）。

**下一步（12 月 8 日之前，不依赖 finance-research 的决定）**
1. 研究可行性地图：候选假说族 × 功效门槛 × 广度 × 数据成本 × 条款，决定 G1 的最小数据切片。
2. 文献综述交给 Gemini Deep Research（所有者执行，提示词由 Claude 给出），结果存进仓库前先抽查来源。
3. 核对 Binance 接口、Bybit、OKX、Hyperliquid 的数据条款，重点是实盘用途。

**踩到的坑**
- 这个会话里 `gh pr create` 走的 GraphQL 被拦，开 PR 要用 `gh api repos/<owner>/<repo>/pulls`。

## 2026-11-24 · Claude（Opus 5.5）· G0（合并之后）

**做了什么**
- G0 的 PR #1 已由所有者用合并提交合并，`main` 上的检查通过。
- 记下所有者提前做的四项决定（决策 0010）：原始数据放谷歌云存储（us-central1）；仓库继续公开；风险上限做成使用者设定的参数；G7 起步资金暂定 1,000 美元。
- 相应更新了所有者简报、路线图、架构、成本护栏；0002、0003 的状态行标注了被 0010 修改的地方。
- 这个 PR 是 G0 合并后的第一个 PR，`gate` 会在它身上第一次运行。

**没做完 / 等所有者**
- 所有者在 main 的分支规则里加入 `rules` 检查（`gate` 跑过一次之后才搜得到）。

**下一步**
- G1 开头：写出开通谷歌云（只用于存储）的逐步说明，见 [成本护栏](cost-guardrails.md) 第 3 节。
- 核对约 20 个数据源的条款（不写代码）。

**踩到的坑**
- 只读克隆的空仓库没有设置 `remote.origin.fetch`，`git fetch origin main` 不会生成 `origin/main`；补上 `+refs/heads/*:refs/remotes/origin/*` 即可。

## 2026-11-24 · Claude（Opus 5.5）· G0

**做了什么**
- 建立第三代仓库的骨架：规则（AGENTS.md）、治理检查 `sqp check`（20 条规则）、三本账、继承记录、文档、决策 0001–0009、持续集成（`ci`、`gate`、`inheritance`）。
- 从 finance-research（`a768391`）和 myquant（`feb6a07`）生成继承记录：198 个文件的指纹、21 条试验记录的分类（计入：加密 9 次、传统市场 10 次）。
- 发现 myquant 用到了截至 2026-11 的加密数据，覆盖 U1 的确认集和金库；已写进 U1 的 `[exposure]` 和决策 0008。

**没做完 / 等所有者**
- 所有者合并 G0 的 PR，并按 [所有者简报](owner-brief.md) 第 3 节完成仓库设置。
- 设置完成后，用一个小 PR 确认 `gate` 工作流会运行，并且是必需检查。

**下一步（G1 之前就可以做，不写代码）**
- 逐个核对 finance-research `registry/sources/` 里约 20 个数据源的条款：研究、发表结果、实盘分别是否允许。写成 G1 的数据源登记草稿。

**未决问题**
- finance-research 的去留：所有者约 2026-12-08 决定。
- 所有者是否能用 Codex：没有答复。AGENTS.md 是通用格式，不依赖它。
- 原始数据放哪里：G1 开头决定。

**踩到的坑**
- 这个会话里 `gh` 命令行的令牌无效，PR 可能要通过网页链接手动创建。
- 测试里的"可疑字符串"必须在运行时拼接，否则仓库自己的扫描会拦下它们。
- myquant 的研究结果里出现的日期包括"记录时间"等元数据，所以 `trials.json` 的日期范围是偏保守的上界。
- `inheritance` 工作流每周从 GitHub 取前两代仓库的固定提交。如果所有者把它们转为私有，这个工作流会失败；届时用一份决策记录停掉定时运行。
- 本会话不能下载和运行第三方二进制文件（例如 gitleaks），所以密钥扫描用的是 `sqp` 自带的规则加 GitHub 推送保护。
