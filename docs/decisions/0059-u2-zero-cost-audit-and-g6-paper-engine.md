# 0059 完成 U2 零美元候选数据源条款原文审计（排除 Alpaca 与 Sharadar 免费表入只增桶）并落地 G6 公开数据零真钱模拟盘核心引擎

- 状态：已接受
- 日期：2026-12-27
- 提出：Antigravity（按 PR #64 第 47 轮 P3-2 审计要求及决策 0058 推进，并依次闭合第 50/51/52 轮独立复审全部 P1/P2/P3 与主动安全加固；合并即批准）

## 背景

1. **PR #64 第 47 轮独立复审 P3-2 合规前置审计**：在为 U2（美国上市跨资产 ETF）登记任何零美元外部数据源前，必须逐字核对官方条款 PDF 原文，验证：① 是否与本系统永久只增私有存储桶冲突（是否存在终止后强制删除历史副本条款）；② 是否与所有者属地（马来西亚）存在条款冲突；③ 是否满足冻结选品规则 `unadjusted_close_times_unadjusted_sip_volume` 与 `1993-01-29` 起点连续性要求。
2. **2026-12-27 逐字原文审计结果（全部以[合规](../compliance.md)第 1 节“不确定就当作不允许”为准）**：
   - **Alpaca Market Data（不接入永久只增桶）**：逐字核读 4 份官方 PDF——`Alpaca Master Market Data Services User Agreement`（官方链接 `https://files.alpaca.markets/disclosures/library/Alpaca+-+Market+Data+-+Master+Services+Agreement.pdf`，**Last Updated: October 19, 2026**，15 页，核读副本 SHA-256 `c3f321b9390078f1210ee9ce693177e568ad71390f08c4d9a90ff471a67f1d7c`）、`TermsAndConditions.pdf`（官方链接 `https://files.alpaca.markets/disclosures/library/TermsAndConditions.pdf`，4 页，SHA-256 `2dc774d4aeeafbe4c7f0565e7842d932bc8bc10488af805fce43b8734e7b9859`）、`NYSE Market Data Display Services Agreement` 与 `NASDAQ OMX Global Subscriber Agreement`，发现三项硬阻塞：
     1. **终止后 5 个工作日强制删除全部历史副本**：`Alpaca Master Market Data Services User Agreement`（2026-10-19 版）**第 20(d) 条（第 13 页）**明确要求终止后 5 个工作日内删除占有或控制下的全部受影响行情数据（含已存储和历史副本），并须按要求出具删除证明，且**第 20(c)(i) 条（第 13 页）**允许 Alpaca 提前 30 天无理由终止、**第 20(c)(iv) 条（第 13 页）**允许应第三方提供商要求立即终止——与本系统永久只增存储桶直接冲突（与已排除的 Tiingo Power 第 1.6(b) 条及 Norgate Data Platinum 同一红线）；此外**第 1 条（第 2 页）与第 7(b) 条（第 6 页）**将 Non-Display Use（含自动化分析与算法处理）的 CTA/UTP 交易所直签许可责任完全归于客户，**第 9(i) 条（第 8 页）**禁止将行情数据输入留存/训练的 AI 或 MCP 工具。
     2. **属地与纸面权限双重矛盾**：`TermsAndConditions.pdf` **第 2 页**声明 `United States residents only`（与非美居住地矛盾）；`docs.alpaca.markets/us/docs/paper-trading` 称 Paper-Only 账号仅享 `IEX` 权限，而 FAQ 称 Basic 历史 15 分钟延迟查询支持 `feed=sip`。
     3. **历史起点硬缺口**：Alpaca 历史日线仅始于 `2016-01-01`，无法满足冻结选品规则对 `U2.toml` 探索段起点 `1993-01-29` 及前序 252 日上市静默期 / 60 日成交额预热的要求（`src/sqp/data/u2_slots.py` 强制拒收冷启动缺口）。
   - **Sharadar（`https://sharadar.com/terms`，2026-12-27 逐字核读；免费 `tickers` 表不接入永久只增桶）**：
     1. `Personal Use License Terms` **第 10 条（`TERMINATION`）**规定：终止后 30 天内必须从全部系统、下载、批量文件、缓存、提取物和备份中删除全部 `Services Data` 并可被要求签署宣誓删除声明；**仅完整付费满年付或 12 个月且未违约者**方享有 `Retained Copy` 留存权（且违约仍须 30 天删除）；**第 4 条**同时限制托管 AI 工具仅可接触有限摘录、严禁整表或整只证券完整历史。
     2. 因此免费免账号的 `tickers` 表（`api_key=test-api-key`）不具备永久留存豁免，不接入本系统永久只增存储桶；同时如实更正此前对付费年付 `SHARADAR/SFP` “未查到留存豁免”的旧记录，备忘未来如评估付费年付时再另立决策审查。
   - **SEC EDGAR `Form N-CEN` 季度数据集（`https://www.sec.gov/data-research/sec-markets-data/form-n-cen-data-sets`，2026-12-27 实测验证）**：
     1. SEC 公开数据与 EDGAR 申报数据集可免费访问和再使用（来源：`https://www.sec.gov/about/webmaster-frequently-asked-questions`、`https://www.sec.gov/files/ncen_readme.pdf`），免密钥、无订阅终止删除义务；但基金自行提交的申报文件内容并不因提交至 SEC 而自动构成 `17 U.S.C. § 105` 下的美国联邦政府作品，具体字段及第三方内容的权利须在未来实际接入前另行核对。使用符合 SEC Fair Access 规范的 `User-Agent` 实测 `2026q3_ncen.zip` 与 `2018q3_ncen.zip` 均返回 HTTP 200 并成功解包。
     2. 实测表结构发现三项客观覆盖边界：① 仅始于 `2018 Q3`（无 1993–2018 历史）；② `FUND_REPORTED_INFO.tsv`（108 列）与 `ETF.tsv`（33 列）不含基准指数全称字段；③ 仅涵盖 1940 年投资公司法注册基金，不含 1933 年法案商品信托（如实物黄金/大宗商品 ETF）。在当前尚无合法合规的 0 美元 U2 历史价量源可与之配对前，遵照规则 13（简单优先、不写用不到的抽象）暂不提前构建仅存未用元数据的同步流水线，待未来 U2 价格源落定时再按需接入并复核字段权利。
3. **转向关键路径上的高价值 0 美元工程（G6 模拟盘基础设施）**：[决策 0058](0058-forward-adjudication-g6-length-and-global-tooling.md) 已冻结 `config/protocol.toml [paper_trading]` 双时钟长度与三层门禁，并确立公开数据、零真钱、司法辖区中立的 G6 模拟盘开发原则。当前 G5 东京区 `815d69d` 已连续运行 20/30 天，2027 年 2 月初完成 G5 最终结算后即将进入 G6（U1 需 180 天 + 26 周期）。趁 G5 静默等待期提前落地经过独立审查的 G6 核心引擎（不改 `STAGE`、零下单代码、零触碰东京区与 G5 结算提交），可让项目在 G5 通过当日零延迟切换至 G6。

## 选项

| 选项 | 做法 | 代价 |
|---|---|---|
| A（采纳） | 如实记录 Alpaca 与 Sharadar 免费表的条款硬阻塞并将其排除出永久只增桶；暂缓未配对价量源的 SEC `N-CEN` 流水线（规则 13）；本 PR 落地公开数据零真钱 G6 保守成交模拟、双模式对账、事前止损与调仓日程规格、确定性 E5 评估与只增哈希链存储（`src/sqp/paper/` + `sqp paper evaluate`） | U2 真实 ETF 历史价量在 0 美元预算下继续保持诚实空缺，不靠放宽条款凑数 |
| B | 无视删除条款强行把 Alpaca / Sharadar 免费表写入永久只增桶 | 直接违反[合规](../compliance.md)第 1 节与既有 Tiingo/Norgate 一致红线，制造不可删合规债务 |
| C | 仅构建 SEC `Form N-CEN` 元数据同步管道而不做 G6 引擎 | 在无合法 0 美元 ETF 价量源配对前属于闲置代码（违反规则 13），且延后 G6 关键路径 |

## 决定

本 PR **不修改任何冻结文件**（不改 `STAGE`、`config/*`、`registry/*`、`.github/workflows/*`、`src/sqp/shadow/*` 或任何已合并决策 `0001..0058`；零新增第三方依赖）。

1. **关闭第 47 轮 P3-2 合规审计并更新 [合规](../compliance.md)**：
   - 明确将 **Alpaca Market Data** 标记为“已排除用于永久只增桶”（附可核验官方 PDF 链接、版本日期、SHA-256 指纹与具体页码条款：2026-10-19 版 `Alpaca+-+Market+Data+-+Master+Services+Agreement.pdf` 第 20(d)/20(c)/1/7(b)/9(i) 条、`TermsAndConditions.pdf` 第 2 页及 2016 起点缺口）；仓库不登记不拉取 Alpaca 数据，所有者先前配置的 `APCA_API_KEY_ID`/`APCA_API_SECRET_KEY` 未被系统使用，可直接移除。
   - 明确将 **Sharadar 免费 `tickers` 表** 标记为“已排除用于永久只增桶”（援引 `sharadar.com/terms` 第 10 条 30 天删除义务与第 4 条 AI 限制），同时补记付费满 12 个月 / 年付的 `Retained Copy` 留存条文供未来评估参考。
   - 记录 **SEC EDGAR `Form N-CEN`** 属 SEC 公开可访问与再使用数据（具体字段及第三方内容权利须在接入前另核对，不整体推定为 `17 U.S.C. § 105` 联邦政府作品），受限于 `2018 Q3` 起点、缺基准指数名与不含 1933 年法案商品信托，按规则 13 暂缓构建流水线，待 U2 价格源落定后再按需接入。
   - **收紧 Binance 合规证据边界（闭合第 52 轮 P65-03）**：在 [合规](../compliance.md) 中删除“东京服务器不在名单”推导表述，将 **Binance Vision 历史归档**、**公开免鉴权只读行情 API（`fapi.binance.com`）**与**账户/鉴权交易 API 实盘服务**明确拆分为三层，显式注明云服务器位置绝不构成使用者居住地资格或监管许可证明，逐项记录可核验官方一手材料 URL 与核验日期，并将服务法律实体及未读条款边界标为“尚未确认 / 不得据此认定已获授权”。
2. **落地 G6 公开数据、零真钱模拟盘核心引擎与 E5 确定性评估器（`src/sqp/paper/` 与 `sqp paper evaluate`）**：
   - **严格遵守规则 1**：全部代码仅做离线/公开行情保守成交模拟、账务对账与统计评估，零交易所下单/撤单/签名/账户密钥/资金划转逻辑，由 `sqp check` 强制扫描验证。
   - **严格因果分离的保守成交模拟（`src/sqp/paper/simulator.py`，闭合第 50 轮 P1）**：
     - 严格区分**开盘已知流动性（`bar_start`）**与**收盘才可知的整根 K 线成交量（`bar_end`）**，绝不把未来整根量当作开盘可用量；
     - **阶段 1（开盘即时成交，`fill_time = bar.bar_start`）**：仅当 K 线显式提供开盘买一/卖一报价（`bid_price`/`ask_price`）**且**同时提供开盘买一/卖一挂单量（`bid_size_base`/`ask_size_base`）、且 `bar.bar_start <= valid_until` 时触发；成交上限仅受当时可知的开盘挂单量约束，**完全独立于未来 `bar.volume_base` 与收盘价**（限价须开盘即严格穿透 `ask < limit` 或 `bid > limit`，仍按 `limit_price` 保守成交）；
     - **阶段 2（K 线区间成交，`fill_time = bar.bar_end`）**：凡使用整根 `bar.volume_base` 决定可成交量（包括无开盘挂单量时的市价单与开盘跳空限价单），**强制要求整根可观察区间完全位于有效期内（`bar.bar_start >= decision_time` 且 `bar.bar_end <= valid_until`）**，成交时刻记为 `bar.bar_end`；市价采用区间保守价（买取 `max(open/ask, close)`、卖取 `min(open/bid, close)`，无 BBO 时叠加 `half_spread_bps`，再叠加不利方向 `adverse_impact_bps`），限价强制严格穿透（买 `low < limit`、卖 `high > limit`，绝不触碰成交、不假定跳空价格改善），总成交量受 `max_participation_rate * volume_base`（扣除同根阶段 1 已成交量）与 `min_trade_notional` 约束；
     - 按参考名义金额加权计算不利为正的实测滑点（bps）及单周期 `aggregate_cycle_slippage`。
   - **双模式原子账务与精确恒等式对账（`src/sqp/paper/portfolio.py`，闭合第 52 轮 P65-01）**：同时支持 U2 `cash_and_holdings`（默认禁空、禁负现金）与 U1 `perp_margin`（多空加权开仓价、减仓/反手结转已实现盈亏、资金费率现金流），在任何状态变更之前预检期初持仓上一期盯市价及本期全部必选标的盯市价（绝不用开仓价或旧价回退），全部成交与恒等式校验在临时副本上执行并在任何缺价或对账/约束失败时原子拒收且不污染任何账户字段，爆仓后不可逆停机。
   - **事前冻结停止条件、必选 CUSUM、严格时间单调性与窗口末不变的调仓日程规则（`src/sqp/paper/stops.py`，闭合第 50 轮 P2-1/P2-2、第 51 轮 P2-B 与第 52 轮 P65-02）**：
     - 每策略开跑前冻结 `StopConditionsSpec` 并计算规范 `spec_sha256()`，严格校验阈值只能等于或严于冻结 `config/protocol.toml`（`[paper_trading]`、`[kill_switch]` 与 `[parsimony]`）；
     - **严格 UTC 时间单调性与原子更新（闭合第 52 轮 P65-02）**：`StopMonitor` 维护 `last_as_of_utc`，在任何内部状态改变前强制 `ts > last_as_of_utc`（含停机后调用），重复与倒序时间戳一律 fail-closed 拒收，彻底防止重复样本污染 CUSUM 与 t-HAC，且仅在校验全部完成后原子提交状态与 `last_as_of_utc`；停机后更晚时间戳仅返回锁存结果且不计入新样本；
     - **单侧 Page CUSUM 强制必选（不可省略）**：`cusum_spec` 为必填字段（缺配置直接拒收），强检 `periods_per_year` 匹配宇宙日频、`haircut >= 0.50`、`slack_fraction == 0.50` 与 `warn_h <= 0.70 * retire_h`；G6 日频标准化与 `3.5σ` 回撤统一使用事前承诺的 `expected_annual_vol`（开跑首日即生效且防崩盘波动率飙升掩盖回撤/衰减）；
     - **事前冻结调仓日程与滚动窗口前缀稳定性（闭合第 51 轮 P2-B）**：强制写入 `rebalance_cadence`（`daily`/`weekly`/`monthly`，对齐 `[parsimony].canonical_rebalance_cadences`）、可选周频 `rebalance_weekday`、`min_cycle_fill_ratio`（默认 `1.0`）与 `max_incomplete_cycles`（默认 `0`）；`scheduled_rebalance_dates` 先按**完整自然 ISO 周 / 完整自然月**与冻结交易日历计算实际周期末交易日（自动处理周末与 NYSE 节假日，且不改共用 `calendar.expected_segment_dates` 语义），再筛选落入 `[start, end]` 的日期，确保随评估窗口逐日延长，已确定的预定调仓日绝不漂移，未到达周期末的残余周/月绝不提前产出；
     - 触发任一硬止损（爆仓、对账错、运行错、数据缺口、单日亏损、回撤超限、CUSUM 退役、持续常负收益或 `t_hac(0) <= -1.645`）后不可逆锁停；对 `pending` 期内的防御性零超额空仓不误杀。
   - **确定性 E5 评估器（`src/sqp/paper/e5.py`，闭合第 51 轮 P2-A）**：直接读取冻结 `config/protocol.toml`（写入 `protocol_sha256`），核验：① **预定调仓日全覆盖与统一周期结果口径**：评估窗口内每个预定调仓日必须有且仅有 1 条显式 `scheduled` 记录，声明 `outcome` 为 `executed`（有成交，须含正名义额、实测/预算滑点与成交比）、`no_trade_hold`（经审计的零换手空转日，名义额为 `0` 且滑点/成交比为 `None`，**不计入已完成周期数也不进入滑点样本**，防空仓刷周期或造假 0 bps 稀释滑点）或 `unfilled`（尝试调仓但零成交，计入 `incomplete_rebalance_cycles`）；**任何遗漏记录的预定调仓日**均输出至 `missing_scheduled_cycles` / `missing_scheduled_dates` 并直接判 Layer 1 失败（`missing_scheduled_rebalance_records`，彻底封堵挑好日子漏报）；`scheduled` 且 `executed` 且 `fill_ratio >= min_cycle_fill_ratio` 是双时钟与 Layer 2 预定滑点样本共用的唯一“完整周期”定义（U2 `63` 交易日 + `6` 周期；U1 `180` 自然日 + `26` 周期）；`emergency_risk` 绝不虚增周期数，若 `unfilled` 直接判 Layer 1 失败（`unfilled_emergency_risk_cycle`）；② 冻结交易日历零缺日、净值/收益一致与 `excess_over_risk_free` / `self_financing_long_short`（`|净敞口| <= 1%`）口径；③ 滑点超额均值加**精确小样本 Student-t 95% 置信上界**（`t_{0.975, K-1}`，纯标准库闭式实现）严格在 `outcome == "executed"` 周期上取 `max(全部已执行周期上界, 已完成预定周期上界) <= 0`；④ 必选 CUSUM 与 `Bartlett + EWC(12)` 非崩溃检验（`<= -1.645` 或 `cusum_retired` 判失败、`(-1.645, -1.28]` 或 `cusum_warn` 判 `warn_extend`，满窗零方差必拒）。
   - **只增哈希链私有存储与规则 3 洁净 CLI（`src/sqp/paper/store.py`、`src/sqp/cli.py`）**：规格与逐日记录通过 `Store.put` 只增写入 `derived/paper/<strategy_id>/`，全链校验 `SHA-256`、`prev_sha256`、连续序号（严防 `True == 1`）、交易日与 `as_of_utc` 双层严格递增、`stop_spec_sha256` 一致性、`strategy_id` 白名单正则、`cycle_kind` 与 `outcome` 合法性、单日不重登记 `scheduled` 周期及“硬停机后禁续写”；`sqp paper evaluate` 透传 `--repo` 冻结规程路径并严守规则 3 仅打印非数值治理摘要与指纹（含缺预定调仓记录整数计数，退出码 `0/3/2/1`），完整数值报告只增写入私有存储。

## 后果

- G5 东京区作业（`815d69da1dc2b44c4c46f7cd02e6dfdf9fc81c40`）、已登记结算提交号（`5b096e3758682eec22621e642474e80f69dc6fd3`）与当前 `STAGE = G5` 保持 100% 零改动。
- G6 模拟盘核心计算与 E5 验收裁判提前就绪；待 2027 年 2 月初 G5 最终结算通过并另立决策将 `STAGE` 推进至 `G6` 后，仅需薄层定时编排即可立即启动 U1（及未来 U2）模拟盘。
- 若未来所有者决定为 U2 另设预算采购年付 `SHARADAR/SFP`（享有第 10 条 12 个月后 `Retained Copy`）或其他确认满足 `SIP` 成交量与留存条款的数据源，须另立决策记录再行接入。
