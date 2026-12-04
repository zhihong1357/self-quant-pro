# 0044 G4 统一模型、双端成本/税与容量曲线、信号准入规则及运行器侧 CSCV PBO 下限

- 状态：已接受
- 日期：2026-12-03
- 提出：Antigravity（所有者 2026-12-03 确认启动 G4 盈利主线第一步；合并即批准）

## 背景

至此全部前置硬门禁（决策 0038 条件 A/B/C、决策 0041 门禁 D、决策 0042 门禁 B′、决策 0043 门禁 E）均已合入 `main` 并关闭，当前阶段 `STAGE = G4`（时间盒截至 2026-12-23）。按 [决策 0009](0009-one-model-capital-range.md)、[决策 0030](0030-h0009-waits-for-the-model.md)（第 3 条）及 [路线图](../roadmap.md) G4 交付要求，必须在跑真实信号准入和容量曲线前，将以下四项核心基础设施一次冻结落码：

1. **双端真实成本、税与容量曲线模块（`src/sqp/research/costs.py`）**：同时覆盖 U1（Binance U 本位永续）与 U2（IBKR Pro Tiered/Fixed 美股 ETF、0%/30% 非美股息预扣税、0–3M 国库券闲置现金泊车），在固定本金规模网格上输出最小可行本金下限、最佳资金区间与最大容量上限，并同步计算 2 倍执行成本压力曲线。
2. **统一组合模型与规范 Track S 趋势构件（`src/sqp/research/model.py`）**：严格因果（零前视）地把 Track S（慢结构风险溢价/趋势）与 Track A（战术超额收益）合入同一个组合框架，直接复用 `gates.py` 冻结的 20 期半衰期 EWMA 波动率、4 个百分点不交易区间（清仓绕过）、第一层组合 `3.5σ` 硬回撤减半与第二层单策略 Page CUSUM 死亡开关，并落实小资金（< 3,000 美元）活跃槽位上限（≤ 5 个）。
3. **信号准入规则（`evaluate_signal_admission`）**：落实 [规程](../protocol.md) 第 7 节与决策 0030 第 3 条，明确区分两条互不混淆的准入路径——标准 `marginal_contribution`（收益型与对冲型在同日历、同成本、同本金下比边际贡献，强绑反角色洗白与对冲四要素冻结规格）与 `precommitted_pool`（决策 0030 预先承诺池，如 `H-0009` 无条件进入 G4 候选池且不偷看前向表现，以 `E1_provisional_pool` 留痕，待整体模型前向检验后再升档）。
4. **运行器侧 CSCV PBO 下限（`calibration.compute_pbo_cscv` + `replay.py`）**：响应模型 B 第 15 轮 §4.3 R4 信任边界清单，对卡内多臂试验由运行器与进程外重放独立实算组合对称交叉验证回测过拟合概率（CSCV PBO，Bailey 等 2017），强制取 `max(研究自报 PBO, 运行器实算 PBO)`，使多臂研究代码无法低报过拟合概率。

## 选项

| 选项 | 做法 | 代价 |
|---|---|---|
| A（采纳） | 将统一模型、双端成本/税、容量曲线与准入规则写成零 I/O、零新增依赖的纯数学模块并加入 `config/protocol.toml` 冻结参数；继续保持 `segment == "forward"` 裁决关闭，留待前向门槛单独纯噪声校准后再由新决策解锁 | 前向门槛放宽（决策 0030 第 5 条）延后至下一份专门决策 |
| B | 在本 PR 中一并放宽并打开 `segment == "forward"` 裁决门槛（例如降至 `t >= 2.0`） | 未经独立纯噪声 FWER 校准与计划最短前向长度锁就放松红线，违背规则 7 与决策 0039 M2 |

## 决定

1. **解锁并追加 `config/protocol.toml`**：在完全不改动既有 `[thresholds]`（门禁 D/E）、`[effective_trials]`、`[decay_floor]`、`[role_governance]`、`[ewma]`、`[parsimony]`、`[kill_switch]`、`[breadth]`、`[provisional_benchmark]`、`[rebalance]`、`[regimes]` 任何一行的前提下，于 `config/protocol.toml` 末尾追加 G4 冻结默认参数节：`[costs.u1_binance_um]`、`[costs.u2_ibkr_etf]`、`[capacity]`、`[unified_model]` 与 `[admission]`。
2. **双端成本、税与容量曲线（`src/sqp/research/costs.py`）**：
   - U1 默认按 Binance VIP0 吃单 5 bps + 2 bps 半价差 + 平方根市场冲击（`0.15 * daily_vol * sqrt(notional / adv)`）+ 5% 日成交额参与率上限 + `$10` 最小下单名义金额硬约束；
   - U2 支持 IBKR Pro Tiered（`$0.0035/股，最低 $0.35，最高 1%` + NSCC/FINRA/交易所转嫁费）与 Fixed（`$0.005/股，最低 $1.00，最高 1%`），真实 ETF 净值默认不重复扣管理费（`annual_expense_ratio = 0.0`），合成指数代理显式扣除 `0.10%/年`；支持按槽位指定股息率（默认 `1.4%`），并列报告 **0% 税（免税基准）** 与 **30% 税（非美无协定股息预扣税）**；
   - **闲置现金两口径严格分离（模型 B 第 17 轮 B1 + 第 18 轮 B3）**：
     - **统计检验固定口径（`idle_cash_model = "risk_free"`）**：闲置收益固定等于 `闲置比例 × 无风险利率`、零闲置费用/税，**与账户本金和闲置现金档位完全无关**。凡属统计检验——确认/金库裁决、前向确认、信号边际贡献准入、统一模型 `evaluation` 自评——一律使用本口径，杜绝小资金账户 0% 现金档位令零技能“现金吸收器”混过准入；
     - **账户容量三口径（仅用于容量曲线、最小可行本金与个人收益估算，严禁混入统计检验）**：将槽内与组合层闲置现金统一纳入并三口径同报——① `ibkr_cash`（前 `$10,000` 利息 `0%`，超出部分按 `(BM - 0.50%) * min(1, NAV / $100,000)`）；② `tbill_etf`（扣 9 bps TER、按所选预扣税口径扣税并计入换仓佣金与价差）；③ `tbill_direct`（`$1,000` 最小面值，0% 预扣税，每季度滚动摊销 `max($5, 0.002% * 面值)` 佣金）。本金低于 `$10,000` 时，“最小可行本金”地标强制取三口径中最保守者；
   - 容量曲线按固定候选本金规模（fixed-AUM）逐档同时算 1 倍基础成本与 2 倍压力成本，并用门禁 D（`bartlett_ewc_floor_hac`, `ewc_nu = 12`）评估指标，地标仅取包含峰值的单一连续可行段且拒绝含低于最小下单额腿的档位。
3. **统一组合模型与规范 Track S 构件（`src/sqp/research/model.py`）**：
   - `combine_sleeves` 按严格因果顺序执行：滞后 20 期半衰期 EWMA 波动率逆波动风险预算 → 小资金（< 3,000 美元）静态风险预算上限 ≤ 5 槽（**仅作用于账户口径**）→ 滞后组合 EWMA 波动率目标（默认 12%）→ 第一层 `3.5σ` 硬回撤减半（以固定 `risk_free` 口径影子净值驱动，将来 G5+ 模拟/实盘熔断须复用同一影子净值以保一致，模型 B N1）与第二层单策略 Page CUSUM 不可逆退役 → 4 个百分点不交易区间（清仓与熔断绕过）；同时产出两套严格分离的结果：
     - **固定统计口径（模型 B B3/B4/S3a）**：`skill_total_returns`、`skill_excess_returns`、`skill_stressed_excess_returns` 与 `evaluation` 一律按**不受 `< $3,000` 小资金持仓上限约束的标准组合 + `idle_cash_model = "risk_free"`** 计算，跨全部本金档位（含 `< $3,000`）与全部闲置现金模型逐位不变；多槽统一模型日后上报门禁 E 确认/金库裁决时，**必须且只能**提交 `skill_total_returns` 作为 `Outcome.adjudication["total_returns"]`（严禁提交 `net_total_returns`）；
     - **账户实际口径**：`weights_history`、`executions`、`net_total_returns`、`net_excess_returns` 与 `stressed_excess_returns` 完整保留 `< $3,000` 小资金持仓上限与所选 `idle_cash_model`，专供容量曲线、最小可行资金与个人收益估算；
   - **收益口径防重复计息（模型 B S1）**：凡未计入“已投资”的部分（`is_long_only = False` 的整条槽，或 `1 - internal_invested_weights` 的槽内闲置部分），其收益必须是自融资超额收益，严禁内置无风险利率；`SleeveSeries.__post_init__` 强制校验 `internal_invested_weights[t] == 0` 时 `returns[t]` 必须为 `0.0`，否则立即报错失败即停；提供 `risk_free_returns` 时若缺任意日期直接报错失败即停（S2）；支持 U1 `funding_returns` 显式透传（S7）；
   - `tsmom_sleeve_returns` 落地规范 `[1, 3, 12]` 个月（`21/63/252` 交易日）零自由参数多头趋势 + EWMA 波动率目标构件：输出纯风险资产收益 `gross_returns = w * r`（用于 `combine_sleeves` 与账户容量曲线，绝不内置免费无风险利率），并同步输出固定统计口径总收益 `total_returns_idle_at_rf = w * r + (1 - w) * rf`——若未显式传入 `risk_free_returns` 则置为 `None`（失败即停，S3b）；**门禁 E 受保护确认/金库研究上报 `Outcome.adjudication["total_returns"]` 时必须传入与运行器扣减的冻结 3M CMT 序列逐期一致的 `risk_free_returns` 并提交 `total_returns_idle_at_rf`**，运行器扣除无风险利率后精确还原 `w * (r - rf)`。
4. **信号准入规则（`evaluate_signal_admission`）**：
   - 先过 `gates.check_role_registration` 反角色洗白与冻结对冲四要素核对；
   - `marginal_contribution` 路径强制仅接收基线与增强后的两份 `UnifiedModelResult`（不再接受调用方手传原始序列），强制核对两份结果的 `run_settings`（模型配置、单边成本率、压力倍数、无风险利率序列指纹完全一致，S2），强制拦截新增未列入 `config/protocol.toml [admission] self_financing_families` 冻结白名单（U2 阶段为空）的 `is_long_only = False` 槽位（S1c），自动且仅读取其中与资本及小资金持仓上限均完全无关的 `skill_excess_returns` / `skill_stressed_excess_returns` 在相同日期下按门禁 D 口径对比（`return_driver` 需净夏普提升 ≥ 0.05、门禁 D `t_hac` 提升 ≥ 0.15、最大回撤恶化 ≤ 3 个百分点且 2 倍成本为正；`crisis_hedge` 须命中全部冻结危机符号预测并达冻结边际贡献门槛）；
   - `precommitted_pool` 路径落实决策 0030 第 2–3 条与模型 B 第 17 轮 **B2**：强制调用方传入从 `config/protocol.toml [admission.precommitted_pool]` 读取的冻结白名单 `hypothesis_id -> (decision_id, frozen_trial_id)`，三项全部精确匹配（目前仅 `H-0009 -> ("0030", "T-0006")`）并通过探索集三项基本体检后，**不偷看任何前向数据**纳入 G4 候选池（标记 `E1_provisional_pool`）；名单外或任一编号不匹配一律拒绝。
5. **研究边界白名单与运行器侧 CSCV PBO**：
   - 将纯数学、零 I/O 的 `sqp.research.gates`、`sqp.research.costs`、`sqp.research.model` 加入 `src/sqp/checks/research.py` 的 `SQP_NAMES`（仅允许导入模块自身定义的类与函数，禁止重导出）；
   - 在 `src/sqp/research/calibration.py` 新增纯标准库均值中心化分块 CSCV PBO 估算器 `compute_pbo_cscv`，并在 `src/sqp/research/replay.py` 的 `prepare_adjudication_inputs` 与 `_recompute_in_current_process` 中对卡内多臂试验强制执行 `pbo >= runner_cscv_pbo` 下限，并增加 S1 近似克隆臂绊线（拒收与主序列相关性 `> 1 - 1e-6` 的卡内臂）。
6. **继续保持前向裁决关闭**：`src/sqp/research/verdict.py` 对 `segment == "forward"` 继续报错拒绝，直至另立决策完成前向门槛纯噪声校准并冻结计划最短前向长度与单次裁决锁。

## 后果

- **立即可做**：零成本启动 G4 第二步真实研究（所有者已拍板选项 1）——① 跑 U2 百年零成本代理压测（Kenneth French 1926+ 股票 + 美国财政部 1990+ 利率曲线 + `tsmom_sleeve_returns` + 双税制 × 三闲置现金口径容量曲线）；② 让 `H-0009`（`T-0006`）走完冻结白名单 `precommitted_pool` 准入并产出第一条真实数据容量曲线与最佳资金区间（直接逼近 G4 验收红线）。
- **零新增外部依赖**：全套模块仅使用 Python 标准库与既有内部纯数学模块，保持运行时依赖仍仅 2 个。
- **尚未开放项**：U2 真实 ETF 日线采购/下载等待先跑完免费代理压测验证后再由所有者拍板（且任何带到期删除条款的商业 ETF 数据必须存放在独立可删除存储前缀，绝不混入永久只增原始桶）；前向门槛放宽留待专门决策。
