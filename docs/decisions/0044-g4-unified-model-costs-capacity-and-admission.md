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
   - U1 默认按 Binance VIP0 吃单 5 bps + 2 bps 半价差 + 平方根市场冲击（`0.15 * daily_vol * sqrt(notional / adv)`）+ 5% 日成交额参与率上限；
   - U2 支持 IBKR Pro Tiered（`$0.0035/股，最低 $0.35，最高 1%`）与 Fixed（`$0.005/股，最低 $1.00，最高 1%`），真实 ETF 净值默认不重复扣管理费（`annual_expense_ratio = 0.0`），合成指数代理显式扣除 `0.10%/年`；所有 U2 容量曲线必须并列报告 **0% 税（免税基准）** 与 **30% 税（非美无协定股息预扣税）**，闲置现金泊入 0–3M 美国国库券（IRC §871(h) 非美免预扣税）；
   - 容量曲线按固定候选本金规模（fixed-AUM）逐档同时算 1 倍基础成本与 2 倍压力成本，并用门禁 D（`bartlett_ewc_floor_hac`, `ewc_nu = 12`）评估指标，确定性输出最小可行本金下限、最佳资金区间（峰值净夏普 90% 以上）与最大容量上限（跌破 E2/峰值净夏普 50%、2 倍成本转负或任一期参与率超 5%）。
3. **统一组合模型与规范 Track S 构件（`src/sqp/research/model.py`）**：
   - `combine_sleeves` 按严格因果顺序执行：滞后 20 期半衰期 EWMA 波动率逆波动风险预算 → 小资金（< 3,000 美元）静态风险预算上限 ≤ 5 槽 → 滞后组合 EWMA 波动率目标（默认 12%）→ 第一层 `3.5σ` 硬回撤减半与第二层单策略 Page CUSUM 不可逆退役 → 4 个百分点不交易区间（清仓与熔断绕过）→ 闲置现金国库券泊车，并直接输出 `PeriodExecution` 供容量曲线无缝消费；
   - `tsmom_sleeve_returns` 落地规范 `[1, 3, 12]` 个月（`21/63/252` 交易日）零自由参数多头趋势 + EWMA 波动率目标构件，供零成本百年代理压测与后续真实 ETF 复用。
4. **信号准入规则（`evaluate_signal_admission`）**：
   - 先过 `gates.check_role_registration` 反角色洗白与冻结对冲四要素核对；
   - `marginal_contribution` 路径要求基线与加入候选后的组合在完全一致的日期、成本与本金口径下对比（`return_driver` 需净夏普提升 ≥ 0.05、门禁 D `t_hac` 提升 ≥ 0.15、最大回撤恶化 ≤ 3 个百分点且 2 倍成本为正；`crisis_hedge` 须命中全部冻结危机符号预测并达冻结边际贡献门槛）；
   - `precommitted_pool` 路径落实决策 0030 第 2–3 条：验证预先承诺决策编号、探索集冻结试验编号与探索集三项基本体检后，**不偷看任何前向数据**直接纳入 G4 候选池（标记 `E1_provisional_pool`），仅对整体模型注册前向检验。
5. **研究边界白名单与运行器侧 CSCV PBO**：
   - 将纯数学、零 I/O 的 `sqp.research.gates`、`sqp.research.costs`、`sqp.research.model` 加入 `src/sqp/checks/research.py` 的 `SQP_NAMES`（仅允许导入模块自身定义的类与函数，禁止重导出）；
   - 在 `src/sqp/research/calibration.py` 新增纯标准库均值中心化分块 CSCV PBO 估算器 `compute_pbo_cscv`，并在 `src/sqp/research/replay.py` 的 `prepare_adjudication_inputs` 与 `_recompute_in_current_process` 中对卡内多臂试验强制执行 `pbo >= runner_cscv_pbo` 下限。
6. **继续保持前向裁决关闭**：`src/sqp/research/verdict.py` 对 `segment == "forward"` 继续报错拒绝，直至另立决策完成前向门槛纯噪声校准并冻结计划最短前向长度与单次裁决锁。

## 后果

- **立即可做**：零成本启动 G4 第二步真实研究——① 跑 U2 百年零成本代理压测（Kenneth French 1926+ 股票 + 美国财政部 1990+ 利率曲线 + `tsmom_sleeve_returns` + 双税制容量曲线）；② 让 `H-0009`（`T-0006`）走完 `precommitted_pool` 准入并产出第一条真实数据容量曲线与最佳资金区间（直接逼近 G4 验收红线）。
- **零新增外部依赖**：全套模块仅使用 Python 标准库与既有内部纯数学模块，保持运行时依赖仍仅 2 个。
- **尚未开放项**：U2 真实 ETF 日线采购/下载需等待所有者在数据源对比表中拍板合规方案（且任何带到期删除条款的商业 ETF 数据必须存放在独立可删除存储前缀，绝不混入永久只增原始桶）；前向门槛放宽留待专门决策。
