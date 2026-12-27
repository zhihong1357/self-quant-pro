# 科研规程

底本是第二代 finance-research 的科研规程。继承的部分保留原意，第三代新增或改动的地方标注"（第三代）"。阈值的数值在 `config/protocol.toml`，两处不一致时以那里为准。

## 1. 一项研究的生命周期

想法 → 假说卡（草稿）→ 探索集上打磨 → 功效检验 → 注册（冻结检验方案）→ 确认检验（只做一次）→ 结论 → 进入模型的准入检验 → 前向数据 → 模拟盘 → 所有者考虑实盘

## 2. 研究宇宙与分段

每个研究宇宙在第一次用于研究之前，按时间切成四段，写进 `registry/universes/`，之后永远不动：

| 段 | 用途 |
|---|---|
| 探索集 | 提出和打磨假说，随便看 |
| 确认集 | 每个已注册的假说只检验一次 |
| 金库 | 最终检验，需要所有者批准（`registry/ledger/approvals.jsonl`） |
| 前向 | 边界定下之后才产生的数据，证据效力最高 |

U1 的边界继承自第二代：探索 2019-12-01 至 2024-01-31，确认 2024-02-01 至 2025-10-31，金库 2025-11-01 至 2026-10-31，前向 2026-11-01 起。重新切分等于再掷一次骰子，所以不允许。

**数据层怎么执行（第三代）。** 研究读数据的唯一入口是时点接口（`src/sqp/data/pit.py`），它只返回指定时刻之前已经可知的行。规则如下（[决策 0020](decisions/0020-point-in-time-interface.md)）：
- 一行数据属于它变得可知的那一段。
- 读确认集和前向数据，要有本研究宇宙已经注册的假说（状态是 registered 或 confirmed），而且只能在 GitHub Actions 的 main 上运行；读金库，还要所有者的批准记录：`{"type": "vault", "universe": "U1", "hypothesis": "H-NNNN"}`。
- 分段、注册和批准都以合并进 `main` 为准。
- 硬边界是存储桶的凭据：智能体的环境里没有，所有者也不要把自己的谷歌云登录交给智能体（[决策 0022](decisions/0022-pit-hardening-after-review.md)）。
- 被拒绝的请求写进 `refusals.jsonl`。

**暴露（第三代）。** "没见过的数据"是对一族假说而言的。任何一代的任何一次试验只要在某段数据上算出过绩效，这段数据对这族假说就"用掉了"。用掉的情况写在研究宇宙文件的 `[exposure]` 里，`sqp check` 对照继承记录核对，不许漏报，可以多报。对已用掉的族，确认集和金库只能当探索集用，证据只能来自 `burned_through` 之后的前向数据。U1 目前有 5 个族的确认集和金库都已用掉（[决策 0008](decisions/0008-cross-generation-accounting.md)）。只用掉了金库的族写在 `vault_burned` 里：确认集照常可用，最终检验改用前向数据；资金费率族就是这种情况（[决策 0013](decisions/0013-u1-exposure-by-evidence.md)）。声明时可以按最坏情况多报；要撤销已声明的暴露，必须用决策记录逐项写明实际用过的数据。

**文献暴露（第三代）。** 已发表的研究如果报告过同一策略在确认集时段的表现，这个检验就不是盲的：这个假说不用确认集，改用前向数据，或者改成文献没覆盖的版本（[决策 0014](decisions/0014-published-results-count-as-exposure.md)）。

**模型暴露（第三代）。** 预训练语言模型训练时见过的文本，可能含有比被打分的数据更晚的信息。所以由这类模型生成的特征（情绪打分、结构化抽取、文本向量），在模型知识截止日之前的数据上都算已暴露：确认检验只能用截止日之后的数据，或者每个时点只用在该时点之前训练的"时序一致"模型。注册时写明模型、版本和知识截止日，原始输出按输入的指纹缓存进私有存储桶（[决策 0016](decisions/0016-model-knowledge-counts-as-exposure.md)）。

研究者对市场的一般印象（比如知道 2024 年大涨过）无法从脑子里删掉。分段防的是"对着数据调参数"，防不了常识。所以机制必须事先说清楚，不能事后编。

## 3. 假说卡与注册

假说卡放在 `registry/hypotheses/H-NNNN.toml`，格式见 [模板](templates/hypothesis.toml)。字段沿用第二代的设计：机制、谁在付钱、为什么会持续、为什么轮到我们、可证伪条件、先验。

**注册前的功效检验（第三代）。** 注册时写下事先认为合理的最小效应 `min_effect_sharpe`，再用 `uv run sqp power --days <确认集天数> --trials <累计试验次数>` 算出门槛。合理效应低于门槛时，不注册确认检验，改为：用前向数据检验、合进整体模型、扩大宇宙（增加广度），或者把想法留在探索阶段。用前向数据检验之前，同样要过这一关，`--days` 用计划的前向长度（[决策 0030](decisions/0030-h0009-waits-for-the-model.md)）。

**注册前查文献。** 注册时在 `literature_exposure` 写明查过哪些文献、有没有覆盖确认集时段（决策 0014）。没写不能注册。

**注册后冻结。** 除 `status`、`status_history` 与非数值的 `[adjudication]` 裁决指纹表（[决策 0043](decisions/0043-gate-e-runner-binding-and-replay.md)）外全部冻结；阈值只能比默认更严；t 统计量门槛只有写明机制理由（`mechanism_exception`）才能从 3 降到 2.85（[决策 0041](decisions/0041-gate-d-ewc-variance-floor.md) 门禁 D）。这些都由 `sqp check` 执行。

## 4. 证据等级

| 等级 | 条件 | 可以用来做什么 |
|---|---|---|
| E0 | 只有想法和机制 | 写假说卡 |
| E1 | 在探索集上成立。单独回测最高只能到这一级 | 继续研究 |
| E2 | 在确认集上，对整体模型的边际贡献显著，且通过多重检验折损 | 作为信号进入模型，标注"初步" |
| E3 | 在另一个研究宇宙或另一段时期复现，且机制的其他推论也成立；附容量曲线（第三代） | 作为信号进入模型 |
| E4 | 注册之后的前向数据上成立，长度不短于注册时算好的最短长度 | 可以进入模拟盘 |
| E5 | 模拟盘的表现落在预期分布之内 | 可以提交所有者考虑实盘 |

"机制的其他推论"是指：如果机制是真的，除了被检验的现象，还应当看到别的现象。例如做市商对冲真的放大波动，那么效应应当在期权到期日前后更强。检验推论比反复检验同一个现象更有说服力。

## 5. 默认阈值（G3 定稿，[决策 0037](decisions/0037-g3-protocol-freeze-and-calibration.md)）

| 检验 | 定稿值 | 说明 |
|---|---|---|
| 收益口径（[决策 0039](decisions/0039-verdict-hardening-and-lrr-guard.md)、[决策 0043](decisions/0043-gate-e-runner-binding-and-replay.md)、[决策 0045](decisions/0045-g4-mandatory-rf-for-admission-and-gate-e.md)） | **运行器实算超额收益或 ≤ 1% 净敞口自融资多空** | `excess_over_risk_free` 由运行器从宇宙卡登记的冻结美国财政部 3M 国债基础源实算并留存 `rf_inputs_sha256`，同时**强制要求**研究代码在 `Outcome.adjudication` 提交 `risk_free_sha256` 并由运行器与进程外重放逐期机器核验一致（门禁 R5）；`self_financing_long_short` 须经运行器与裁决函数核验每期 `|净敞口| ≤ 1%`，严禁研究代码预扣或自报无风险利率 |
| 统计量口径（[决策 0041](decisions/0041-gate-d-ewc-variance-floor.md)） | **Bartlett + EWC(ν=12) 下限 HAC** | 强制使用肥尾 + `max(LRR_Bartlett, LRR_EWC(12))` 有效长期方差下限 HAC（`t_hac` / `dsr_hac`），封堵 20 阶以外慢变体制漂移，禁止用未修正 `raw_t` / `dsr_raw` 或裸 Bartlett 作准入门槛 |
| t 统计量（`t_hac`） | ≥ 3.0 | 有明确机制并在注册时写明 `mechanism_exception` 可降到 **2.85**，且须同时满足 `dsr_hac ≥ 0.95`；**若评估频率收益滞后 1 阶自相关 > 0.30、Bartlett 长期方差比 `LRR(20) > 2.0` 或低频等权余弦 `LRR_EWC(12) > 2.0`，任一成立即禁止降档，必须使用默认 ≥ 3.0（决策 0039、0041）** |
| 折损夏普（`dsr_hac`） | ≥ 0.95 | 按同一研究宇宙、同一分段的全部试验（含继承试验）经有效独立试验数与有效长期方差下限折损；同族收益序列经存储账本 SHA-256 多重集硬核对（门禁 E2） |
| 回测过拟合概率 | ≤ 0.10 | 从多组参数里选优或同宇宙同分段存在其他试验时必填 |
| 成本加倍 | 仍为正 | 必检（倍率不低于规程与假说卡中的较高者） |
| 去掉收益最好的 2 期 | 仍为正 | 按评估频率去掉收益最好的 2 期后，累计收益仍须为正；若某类策略确须按笔检验须另立定义并补做校准 |
| 参数扰动 | 上下 20% 内符号不变 | 必检，结论不依赖某个精确的参数值 |
| 分段与交易日历（[决策 0043](decisions/0043-gate-e-runner-binding-and-replay.md)、[决策 0058](decisions/0058-forward-adjudication-g6-length-and-global-tooling.md)） | 4 个等长子时期至少 3 个为正；≥ 52 期且**逐日/逐期精确等于冻结交易日历** | 防单波行情暴利与删日子挑样本（门禁 E1，零缺口零首尾松弛）；前向裁决（`segment = "forward"`）已由[决策 0058](decisions/0058-forward-adjudication-g6-length-and-global-tooling.md)正式解锁：采用双低频 `max(Bartlett, EWC(12), EWC(6))`、按档自动升档（`M=1 → 2.20`、`M=2..3 → 2.85`、`M≥4 → 3.00`）、事前预锁窗口（不少于 1 年，月频不少于 52 期）、`PointInTime` 窗口上界与单次不可逆锁 |

上述阈值与运行器绑定已通过 G3 5,000 轮校准、[决策 0039](decisions/0039-verdict-hardening-and-lrr-guard.md)、[决策 0041](decisions/0041-gate-d-ewc-variance-floor.md)（门禁 D）、[决策 0043](decisions/0043-gate-e-runner-binding-and-replay.md)（门禁 E）与[决策 0058](decisions/0058-forward-adjudication-g6-length-and-global-tooling.md)全部冻结：受保护普通分段（确认/金库/前向）一律由 `run.py` 强制调用唯一生产裁决入口 `adjudicate_protocol`（严禁研究代码自报判定），留存完整 `returns.json`、`verdict.json` 及全部输入内容哈希，并支持 `sqp trial replay <T>` 在干净独立子进程中按记录提交号逐字节重放验真；公开假说卡状态升至 `confirmed` 时由 `sqp check` 强检完整非数值 `[adjudication]` 指纹记录。后续改动 `config/protocol.toml` 或宇宙卡冻结字段必须附新决策记录。

## 6. 试验记账

**什么算一次试验**：任何一次在真实数据上运行、并输出绩效或显著性指标的计算。

**什么不算**：结果指纹完全相同的重复运行；在合成数据上的运行；不输出绩效指标的数据检查。

**计数范围与合计公式（[决策 0037](decisions/0037-g3-protocol-freeze-and-calibration.md)）**：同一研究宇宙、同一分段的全部试验（包括已被否定的假说与开始后崩溃的运行）统一参与折损；100 个假说各试一次再挑最好的，和一个假说试 100 次是同一回事。总有效试验数固定按以下公式合计：

$$N_{\text{total}} = N_{\text{inherited}}(\text{domain}) + N_{\text{eff}}^{\text{MC}}(\text{同宇宙同分段有收益序列的本代试验}) + N_{\text{missing}}(\text{同宇宙同分段缺收益序列的本代试验})$$

其中：
- **继承试验** $N_{\text{inherited}}(\text{domain})$：按领域取自 `registry/inherited/trials.json` 的 `counted_by_domain`（目前加密 9 次、传统市场 10 次，`mixed` 同时计入两边），**一律按相互独立计**；
- **本代有收益序列的试验** $N_{\text{eff}}^{\text{MC}}$：将**同一研究宇宙、同一分段**内全部具备收益序列的本代试验放入同一个样本相关矩阵，按**蒙特卡洛最大值等价独立试验数**估算（`sqp.research.calibration.effective_trials_from_corr`，`mc_draws = 4000`，取 `E_hat + 2*se` 的最小等价整数 $N$，不设 $N \le M$ 封顶）；
- **本代缺收益序列的试验** $N_{\text{missing}}$（含崩溃、失败或未留存完整收益序列的试验）：**一律按相互独立计**（每次加 1）。

**怎么记（第三代）**：先登记，后运行（[决策 0025](decisions/0025-trials-registered-before-they-run.md)）。每次试验先在 `registry/ledger/trials.jsonl` 追加一张试验卡（假说编号、研究代码、数据段、参数、一句理由；动用金库时引用批准记录的 `seq`），所有者合并之后，运行框架才在 GitHub Actions 的 main 上跑它，每张卡只跑一次。卡一合并就计数，开始以后崩溃的也算；为了核对可重现而登记的重跑也计数（多报可以，漏报不行）。代码提交、数据和结果的指纹写在存储桶的 `ledger/trials/` 下，运行日志也打印这些指纹。

**数值放在哪里（第三代）**：由第三方数据算出的指标、报告、预测都放在私有的谷歌云存储桶里，按指纹和账本对应；公开账本里不出现这些数值（[决策 0011](decisions/0011-derived-results-stay-private.md)，`derived-results` 检查执行）。

**被拒绝的请求也要记**：时点接口拒绝的每一次请求写进 `refusals.jsonl`。它们没拿到数据，不算试验，但所有者应当看得到有人（或有代码）试过越界。

**为什么先登记**：靠自觉记的账，漏掉的恰恰是结果不好、被随手丢掉的尝试，而它们正是折损计算最需要的。先登记，结果出来之前账就记下了，想漏也漏不掉。

## 7. 信号准入

所有研究的产出都是信号，所有信号进入同一个模型（[决策 0009](decisions/0009-one-model-capital-range.md)、[决策 0044](decisions/0044-g4-unified-model-costs-capacity-and-admission.md)、[决策 0045](decisions/0045-g4-mandatory-rf-for-admission-and-gate-e.md)）。准入由确定性代码 `sqp.research.model.evaluate_signal_admission` 执行，先强制过反角色洗白与冻结对冲四要素校验（`gates.check_role_registration`），分两条互不混淆的路径：

- **标准边际贡献准入（`marginal_contribution`）**：在完全相同的日期、模型配置、单边成本率、压力倍数与**显式冻结无风险利率序列（禁止省略或 `"none"`，决策 0045 R4）**下（由 `UnifiedRunSettings` 强制核对设置与基线各槽内容指纹一致），分别运行基线与加入候选信号后的统一模型，**仅将两份 `UnifiedModelResult` 传入准入函数并自动读取与本金（含 `< $3,000` 小资金持仓上限）及账户闲置模型完全无关的固定统计口径 `skill_excess_returns`（标准无截断组合 + `idle_cash_model = "risk_free"`；省略 `risk_free_returns` 时全部 `skill_*` 与 `evaluation` 统一失败即停为 `None`）**，用门禁 D 口径比较边际贡献；同时仅允许 `config/protocol.toml [admission] self_financing_families` 冻结白名单内家族引入 `is_long_only = False` 槽位（U2 阶段为空）。`return_driver` 需满足净夏普提升 ≥ 0.05、`t_hac` 提升 ≥ 0.15、最大回撤恶化 ≤ 3 个百分点且 2 倍执行成本累计超额收益为正；`crisis_hedge` 须命中全部冻结危机符号预测并达冻结边际贡献门槛（`max_drawdown_reduction` / `sharpe_improvement` / `calmar_improvement`）。
- **统计检验与账户口径两分法（[决策 0044](decisions/0044-g4-unified-model-costs-capacity-and-admission.md)、[决策 0045](decisions/0045-g4-mandatory-rf-for-admission-and-gate-e.md)）**：所有统计检验——门禁 E 确认/金库裁决、前向确认、信号边际贡献准入、统一模型 `evaluation` 自评——一律使用固定口径 `idle_cash_model = "risk_free"` 且不受小资金持仓上限影响（门禁 E 确认裁决中：单槽 TSMOM 须传入与运行器冻结 3M CMT 逐期一致的无风险利率并上报 `TsmomSleeveResult.total_returns_idle_at_rf = w * r + (1 - w) * rf` 与必填 `risk_free_sha256`，多槽统一模型须上报 `UnifiedModelResult.skill_total_returns` 与必填 `run_settings.risk_free_sha256`，严禁上报 `net_total_returns`）；三种真实账户口径（`ibkr_cash`、`tbill_etf`、`tbill_direct`）及 `< $3,000` 小资金持仓上限**只用于第 8 节容量曲线、最小可行本金与个人真实收益估算**。
- **预先承诺候选池准入（`precommitted_pool`，[决策 0030](decisions/0030-h0009-waits-for-the-model.md) 第 3 条）**：针对因单策略样本长度受限而事先冻结规格、预先承诺进入 G4 候选池的假说（如 `H-0009` / `T-0006`），必须严格对照 `config/protocol.toml [admission.precommitted_pool]` 冻结白名单精确核对假说号、决策号与冻结试验号三项并通过探索集基础体检（名单外或任一项不匹配一律拒绝），**不偷看任何前向表现**直接纳入 G4 候选池（证据等级保持 `E1_provisional_pool`），仅对整体统一模型注册一次前向检验。
- **单独回测**只用于诊断信号本身是否合理，最高支撑 E1。单独亏钱的信号，仍可能因为与其他信号互补而通过准入。
- **适用范围**：每个信号登记它被验证过的研究宇宙、预测周期和市场条件。用到范围之外，等于提出新假说。
- **预测波动而不是方向的信号**进入风险模型，准入比较加入前后整体组合的风险调整后表现。
- **模型本身的修改**走同样的流程：新旧版本在同一份数据上比较，修改计入试验账本。
- **退役**：已进入模型的信号持续监控边际贡献与单侧 Page CUSUM 死亡开关，越过事先设定的界限即移出，并在结论里记录。

## 8. 成本与容量（第三代，[决策 0044](decisions/0044-g4-unified-model-costs-capacity-and-admission.md)）

E3 及以上的结论必须通过 `sqp.research.costs.build_capacity_curve`（U2 须用 `build_u2_capacity_suite` / `compare_etf_tax_regimes`）附：

1. **双端成本、税务与三口径账户闲置现金假设（仅用于容量曲线、最小可行资金与个人收益估算，绝不替代第 7 节统计检验的 `risk_free` 固定口径）**：U1 默认按 Binance VIP0 吃单（5 bps + 2 bps 半价差 + 平方根冲击 + 5% 日成交额上限 + `$10` 最小下单额 + 资金费率）；U2 按 IBKR Pro Tiered（`$0.0035/股，最低 $0.35，最高 1%` + 清算/监管转嫁费）或 Fixed（`$0.005/股，最低 $1.00，最高 1%`），并列报告 **0% 税（免税基准）** 与 **30% 税（非美无协定股息预扣税）**，且槽内与组合层闲置现金统一并列报告三口径——`ibkr_cash`（前 `$10k` 0% 息，超出部分按 `(BM - 0.5%) * min(1, NAV / $100k)`）、`tbill_etf`（扣 TER/税及换仓佣金）、`tbill_direct`（`$1k` 最小面值、0% 税、季度滚动摊销最低 `$5` 佣金）；真实 ETF 净值不重复扣管理费，合成指数代理显式扣 `0.10%/年`。
2. **固定本金容量曲线（fixed-AUM）**：在冻结资金网格（`$1k` 至 `$50M`）上逐档输出扣成本后的年化收益、门禁 D 净夏普、`t_hac`、最大回撤、年化执行成本、税/费拖累、闲置现金净息与成交量占比超限比例。
3. **最小可行本金下限**：仅取包含峰值的单一连续可行段左侧起点（本金低于 `$3,000` 时统一模型自动限制活跃槽位 ≤ 5；U2 本金低于 `$10,000` 时取三口径闲置现金中最保守者）。
4. **最佳资金区间**：峰值连续可行段中净夏普保持在峰值 90% 以上的资金范围。
5. **最大容量上限**：右侧受平方根市场冲击与 5% 日成交额上限约束，净夏普降到 E2 门槛（或峰值）一半、2 倍成本转负或参与率超限之前的最大资金规模。
6. **成本加倍**后的同一条曲线（全部执行成本含闲置现金 ETF/国债佣金乘以 2 倍，法定税率与 TER 保持 1 倍，与基础曲线逐档并列输出）。

## 9. 标准报告

每份报告包含以下章节，缺一项即视为未完成。G2 起由运行框架生成，存放在私有存储桶里，公开仓库只记报告的指纹。

1. 结论：一段话，含效应方向、大小和不确定度
2. 假说与机制：引用假说卡
3. 数据：来源、时间范围、分段、已知缺陷、暴露情况
4. 方法：与注册方案的任何偏离都要列出并说明原因
5. 结果：效应量、置信区间、累计试验次数（含继承）、折损后的显著性
6. 边际贡献：加入整体模型前后的对比
7. 成本与容量（E3 起）
8. 稳健性：成本加倍、去掉收益最好的 2 期（按评估频率）、参数扰动、分段
9. 适用范围与停止条件

## 10. 从研究到实盘

E4 进入模拟盘，E5 提交所有者考虑实盘。实盘还要满足 [决策 0005](decisions/0005-live-trading-gate.md) 的全部条件，并完成 [合规](compliance.md) 的核对。
