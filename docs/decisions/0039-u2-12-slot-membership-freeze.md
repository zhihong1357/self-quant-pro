# 0039 冻结 U2 12 槽位机械归属表与无幸存者偏差选品规则（履行决策 0038 条件 B）

- 状态：已接受
- 日期：2026-12-02
- 提出：Antigravity（在下载任何 U2 ETF 日线价格数据之前履行决策 0034 与决策 0038 条件 B），所有者合并即冻结

## 背景

1. [决策 0034](0034-u2-etf-first-principles-design.md)（第 3.1 节）与 [`docs/research-map.md`](../research-map.md)（第 7.3 节）约定：U2 核心跨资产结构池由 **12 个正交经济槽位**构成，不得事后挑幸存龙头代码，而须按基准指数族/资产类别机械归类并按时点未复权合并成交额自动选出各槽位龙头。
2. [决策 0038](0038-g3-accepted.md)（**条件 B**）将该承诺结转至 G4 并立下硬截止红线：**在下载任何 U2 ETF 日线价格数据之前，必须机械冻结 12 槽位归属表**，并与 `config/protocol.toml` `[provisional_benchmark]` 的槽位 ID 精确绑定。
3. 截至本决策提交之日，仓库与私有存储桶**尚未下载任何 U2 可交易 ETF 日线价格数据**（仅同步了零成本的美国财政部日度利率曲线与 Kenneth French 学术因子/行业库），处于严格的“看 ETF 数据前冻结”时点。

## 决定

新增受 `config/*` 冻结与禁删规则自动保护的配置文件 `config/u2_slots.toml`，并配套确定性归类与时点龙头选品引擎 `src/sqp/data/u2_slots.py`：

1. **12 个严格互斥的经济槽位（不写死幸存者代码，只写死经济分类、底层机制、久期分段与基准指数族）**：
   - 股票类（4 槽）：`us_large_cap_equity`（美股大盘，显式排除 Nasdaq-100 等非全市场窄基）、`us_small_value_equity`（美股小盘/价值）、`developed_ex_us_equity`（发达非美股票）、`emerging_market_equity`（新兴市场股票）；
   - 固收类（5 槽）：三档严格无重叠划分的名义美债——`us_short_treasury_cash` `(0, 3]` 年、`us_intermediate_treasury` `(3, 10]` 年、`us_long_treasury` `(10, +∞)` 年，加 `us_tips`（通胀保值债）与 `us_investment_grade_credit`（纯美元投资级企业债，排除含大量国债/MBS 的综合债与垃圾债）；
   - 实物/另类类（3 槽）：`gold`（仅限实物金条信托/ETF，排除金矿股与 ETN）、`broad_commodities`（仅限覆盖 ≥ 3 个商品板块的交易所期货型 ETF/商品池，排除单一商品基金与 ETN）、`us_reits`（美国上市权益型 REITs，排除纯抵押型 mREITs）。
2. **合格产品硬边界（消除法律结构歧义）**：仅允许美国主流交易所（NYSE Arca / NASDAQ / Cboe BZX / NYSE）上市的 1 倍非杠杆、非反向、无内嵌杠杆、非总收益掉期主导、非单股票、非加密的合格产品（允许 `etf`、实物黄金 `physical_bullion_trust` 与直接持有交易所期货的 `commodity_futures_pool`；严禁 `etn`、`total_return_swap`、`closed_end_fund`、`mutual_fund`）。
3. **六项无前视时点选品铁律（全部固化在 `config/u2_slots.toml` 与 `src/sqp/data/u2_slots.py`）**：
   - 成交额口径严格为 `unadjusted_close × unadjusted_sip_volume`（未复权收盘价 × 未复权全美合并成交量）；
   - 上市满 `252` 个交易日且过去 `60` 个交易日全勤有效成交额方可入围（之前槽位严格零权重）；
   - 有合格在任龙头时，新候选须**连续 60 个交易日**领先在任龙头 **≥ 25%** 方可切换（任一日中断即计数归零）；
   - 在任龙头退市、合并、丧失资格或连续停牌 **≥ 5 个交易日**时机械强制切至当时第一名；
   - 严格 `t` 日收盘判定、`t + 1` 日执行生效；
   - 任意产品若同时命中多于 1 个槽位直接报错失败即停（保证严格互斥）。
4. **与 `config/protocol.toml` 双向绑定**：`load_u2_slot_table()` 机械核对 `config/protocol.toml` `[provisional_benchmark.weights]` 引用的 `us_large_cap_equity` 与 `us_intermediate_treasury` 均存在于 `config/u2_slots.toml`，确保零漂移。

## 后果

- 决策 0038 **条件 B** 在下载任何 U2 ETF 日线之前正式闭合；`config/u2_slots.toml` 合并后即受 `sqp check` 的 `frozen-file` 与 `no-delete` 双重保护，后续任何增删槽位或修改基准指数族必须另立新决策记录。
- 未来接入 U2 可交易 ETF 日线数据源（须另立付费/合规数据源决策）时，须直接通过 `sqp.data.u2_slots` 从含已退市品种的时点主清单中机械生成 12 槽位龙头序列。
