# 决策记录

每份决策一个文件，编号连续，格式见 [模板](../templates/decision.md)。合并进 `main` 即视为所有者批准；之后只能改"状态"一行。

| 编号 | 决定 |
|---|---|
| [0001](0001-generational-rebuild.md) | 新仓库建第三代，只继承三样不可再生的东西 |
| [0002](0002-public-repo-no-license.md) | 仓库暂时公开，不附开源许可 |
| [0003](0003-environments-and-cloud-cap.md) | 环境分工，谷歌云每月 10 美元封顶 |
| [0004](0004-research-scope-and-u1.md) | 研究范围多领域开放，U1 沿用第二代的边界 |
| [0005](0005-live-trading-gate.md) | 实盘闸门 |
| [0006](0006-python-uv.md) | 技术栈：Python 3.12 和 uv |
| [0007](0007-agents-and-review.md) | 智能体分工与审查 |
| [0008](0008-cross-generation-accounting.md) | 跨代记账与数据暴露 |
| [0009](0009-one-model-capital-range.md) | 一个统一模型，输出最佳资金区间 |
| [0010](0010-owner-decisions-2026-11-24.md) | 所有者的四项决定：数据放谷歌云存储、仓库继续公开、风险上限由使用者设定、起步资金暂定 1,000 美元 |
| [0011](0011-derived-results-stay-private.md) | 由第三方数据算出的数值不进公开仓库；Binance Vision 数据不能直接用于实盘 |
| [0012](0012-no-self-collection-on-critical-path.md) | 研究的关键路径不依赖自己采集的数据；目前不做实盘 |
| [0013](0013-u1-exposure-by-evidence.md) | U1 的暴露声明按实际看过的数据修正：资金费率族的确认集可用 |
| [0014](0014-published-results-count-as-exposure.md) | 已发表的结果也算暴露：大币期现 carry 不花确认集 |
| [0015](0015-g1-starts-now.md) | G1 现在开始，不等 finance-research；谷歌云只开存储，身份只能新建和读取 |
| [0016](0016-model-knowledge-counts-as-exposure.md) | 预训练语言模型见过的数据也算暴露：语言模型特征在 U1 上只能前向检验 |
| [0017](0017-storage-config-and-env-check.md) | 存储配置写进仓库；新增手动触发的环境自检工作流 |
| [0018](0018-mirror-binance-vision.md) | Binance 公开归档原样存进存储桶，逐个校验；每周的数据同步工作流 |
| [0019](0019-monthly-research-tables.md) | 把原始归档整理成研究用的月度表，每行带"何时可知"；只增不改的分块 |
| [0020](0020-point-in-time-interface.md) | 时点接口：只能读到当时已经知道的数据；确认集要注册，金库要批准，都以合并为准 |
| [0021](0021-exploration-profile.md) | 探索集画像：只描述、只读探索集、一条命令能重算，结果只放私有存储桶 |
| [0022](0022-pit-hardening-after-review.md) | Gemini 独立审查后加固时点接口；写明信任边界：硬边界是存储桶的凭据 |
| [0023](0023-g1-accepted.md) | G1 验收，STAGE 进入 G2；三项未完成的交付移到 G2 |
| [0024](0024-import-gen1-recordings.md) | 每天导入第一代的录制数据；只读令牌放在只许 main 使用的环境里 |
| [0025](0025-trials-registered-before-they-run.md) | 试验先在仓库登记、所有者合并后才能跑；每张试验卡只跑一次 |
| [0026](0026-controls-first-stricter-selection.md) | 选第一个确认检验之前先做阳性对照；选择规则收紧；成本按吃单；尽早开始前向计时 |
| [0027](0027-api-recording-in-tokyo.md) | Binance 交易接口的数据在谷歌云东京区录；研究的前向数据先用公开归档；实盘之前用自己录的数据重新估计和验证 |
| [0028](0028-prepare-second-universe.md) | 开始准备第二个研究宇宙（首选美国上市的 ETF）；研究范围不预先排除任何频率，先做挂单可行性研究 |
| [0029](0029-recorder-30-minute-rows.md) | 录制任务的 K 线和持仓量改成每 30 分钟一条；换粒度就开新的数据集名字 |
| [0030](0030-h0009-waits-for-the-model.md) | H-0009 不单独做前向检验：规格现在冻结、预先承诺进入 G4 的候选池；只靠前向数据的检验，注册前也要过功效检验 |
| [0031](0031-one-time-vault-approval-and-blind-replication.md) | 一次性金库批准绑定单张试验卡；已用掉的假说族经“四联锁”通道做盲复现 |
| [0032](0032-btc-eth-001-study-n5-and-isolation-order.md) | 合入 `btc_eth_001` 盲复现研究与合成彩排，补齐 N5 与三文件必锁，并将方案 B 硬期限前移至消耗金库批准之前 |
| [0033](0033-study-subprocess-isolation.md) | 研究代码 Linux 内核子进程隔离沙箱（方案 B）、九文件全链路 L4 锁与 PR #30 遗留项 P1–P6 |
| [0034](0034-u2-etf-first-principles-design.md) | U2（美国上市跨资产 ETF）第一性原理设计：双轨非平稳架构、五项前置方案、数据源条款避坑与存储余量核查 |
| [0035](0035-u2-base-sync-and-inventory-workflows.md) | 新增 U2 零成本基础源定时同步（财政部每日/Kenneth French 每周）与手动只读存储桶覆盖度盘点工作流 |
| [0036](0036-g2-accepted.md) | G2 验收，STAGE 进入 G3：`T-0007` 严格沙箱盲复现判定“一致”，迁移验收 A 全部完成 |
| [0037](0037-g3-protocol-freeze-and-calibration.md) | G3 规程阈值定稿与 C6 十项确定性门禁参数冻结（基于 5,000 轮纯噪声校准，更新 `config/protocol.toml`） |
| [0038](0038-g3-accepted.md) | G3 验收，STAGE 进入 G4：附带模型 B 第 10 轮签字三条件（生产裁决接线与回归、下载 U2 ETF 前冻结槽位表、强自相关禁降档） |
| [0039](0039-verdict-hardening-and-lrr-guard.md) | 加固生产裁决函数并更新 `config/protocol.toml`：补齐高阶自相关 LRR(20) 拦截、注册表与账本硬绑定、零手工注入、确定性种子、暂闭前向裁决，并立真实受保护裁决新硬门禁 D、E |
| [0040](0040-u2-12-slot-membership-freeze.md) | 冻结 U2 12 槽位机械归属表与无幸存者偏差选品规则（履行决策 0038 条件 B，新增 `config/u2_slots.toml`，并立下载日线前新硬门禁 B′） |
| [0041](0041-gate-d-ewc-variance-floor.md) | 门禁 D：强制 EWC(ν=12) 低频长期方差下限、`LRR_EWC(12) > 2.0` 禁降档与机制降档线微调至 2.85（所有者选定方案 A，更新 `config/protocol.toml`） |
| [0042](0042-u2-slot-historical-names-and-b-prime.md) | 关闭 U2 下载日线前硬门禁 B′：为 64 族补齐 1993+ 官方历史指数名称（更新 `config/u2_slots.toml`），并落实商标剥离、生产强制指数全名、上市日口径与元数据连续覆盖校验 |
| [0043](0043-gate-e-runner-binding-and-replay.md) | 门禁 E：运行器边界输入绑定（E1 冻结交易日历、E2 存储账本序列哈希核对、E3 实算超额收益与 ≤1% 净敞口、E4 `run.py` 唯一裁决入口与 `sqp check` 指纹、E5 父进程独立验真 + `origin/main` 祖先核验 + `trial.yml` 自动进程外重放替代 E6，明示完整信任边界） |
| [0044](0044-g4-unified-model-costs-capacity-and-admission.md) | G4 统一模型、双端成本/税与容量曲线、信号准入规则及运行器侧 CSCV PBO 下限（更新 `config/protocol.toml`，前向裁决仍暂闭待另立校准决策） |
| [0045](0045-g4-mandatory-rf-for-admission-and-gate-e.md) | 信号准入与门禁 E 超额收益口径强制绑定冻结无风险利率（闭合 R4 缺 rf 准入/自评失败即停与 R5 门禁 E 必填 `risk_free_sha256`，零改冻结文件） |
| [0046](0046-u1-delisting-risk-control-and-g5-spread-measurement.md) | U1 退市与低流动性提前清仓风控、零成交额交易所交割单独口径、前向裁决保冻结 `T-0006`、G5 东京区合规盘口价差实测，以及渠道合规前暂停 Binance 实盘 G6/G7 工程 |
| [0047](0047-g4-accepted.md) | G4 验收，STAGE 进入 G5（改良版路径 2：如实记明机制全闭、U1 冻结零容忍地标为“无”及 U2 当前仅免费代理三项现状，附 G5 硬前置） |
| [0048](0048-g5-shadow-runtime-and-objective-settlement-rule.md) | G5 东京区每日影子作业（`sqp-shadow-u1` + 规则 10 `production` 审批部署）、盘口采集与 Vision `bookDepth` 交叉核验、“交易所交割”客观证据硬规则及 EODHD 口径澄清 |
| [0049](0049-g5-depth-verify-upper-bound-and-no-empty-pass.md) | G5 盘口深度核验单侧上界（`bound_ok`）、空转禁绿灯（退出码 `2`）与只增修订版重跑落盘（闭合模型 B 第 28 轮 N6，明示仅防偏大局限） |
| [0050](0050-g5-aggtrades-bbo-verify-n7-n8-and-upper-bound-quant.md) | G5 盘口 `aggTrades` 买一/卖一核验（N6(c)）、N7 严格退出码、N8 `code_commit` 与结算全量重跑规则，以及单侧上界检出门槛量化（补充决策 0049） |
| [0051](0051-g5-step2b-bbo-strength-coverage-n2-n5-settlement.md) | G5 结算前置全闭：外生动态 BBO 容差与 30 天聚合偏差/三分位覆盖审计（N9/N10，更正决策 0050 第 2 条）、每日 `live_quotes` 覆盖与渐进扩窗、`no_trades_in_window` 退出 `2`、§3.3 三项工程小修及 N2–N5（数据质量分离、T+1 Vision 对账、镜像/依赖哈希钉死、GCS 写前缀收紧） |
| [0052](0052-g5-step2c-per-symbol-bbo-n11-and-settlement-timing-n12.md) | G5 结算前收口：单合约 BBO 偏差检验与外生 Vision 30 日成交额三分位分组（N11）、两阶段结算时间规则（方案 A）与更正决策 0051 N4/N5 生效时机（N12，计时期间禁重跑 setup 与重部署），以及 N5 先加后删与末尾策略断言 |
| [0053](0053-g5-settlement-workflow-and-rehearsal-n14.md) | G5 结算执行通道与演练模式（N14）：新增主分支手动触发的 `.github/workflows/g5-settlement.yml`（开头机检 `expected_commit == GITHUB_SHA`、240 分钟超时、并发锁）与 `--rehearsal` 演练模式（允许 `<28` 天、写入隔离 `rehearsal/` 前缀、绝不返回 0），并封堵 `reconcile-vision` 零调仓日空过 |
| [0054](0054-g5-n15-pinned-settlement-commit-and-ledger-registration.md) | G5 历史冻结提交号检出、先演练后登记与 30 天连续性机检（N15、N16）：改 `.github/workflows/g5-settlement.yml` 直接检出历史 `expected_commit`、机检 `origin/main` 祖先与账本 `g5_deployed_commit`（锁定 `815d69d`），在 `settle-audit` 前强制校验窗口无缺日且部署提交号一致；确立先演练（12-24 用 `a55be1d`）再登记 `g5_settlement_commit`、首次正式运行有约束力及验收留存两份截图规则 |
| [0055](0055-u2-fed-h15-1962-stagflation-stress.md) | 接入公有领域美联储 DDP H.15（1962+）并登记 U2 探索段 1962–2015 滞胀与股债双杀压测（`T-0010`）：登记 `registry/sources/fed-h15.toml`、更新 `.github/workflows/u2-base-sync.yml`、新增 `run.py` 快照就绪防烧卡前置检查，并零自由参数检验 1962–1981 利率单边上行与 1968–1982 滞胀下 Track S 股债趋势本金保护与双税制容量曲线 |
| [0056](0056-u2-tbill-direct-rebalance-cost-and-h15-hardening.md) | 修正 `tbill_direct` 调仓成本口径（更新 `config/protocol.toml` 与 `costs.py`，补齐每期面值变动佣金与 0.5 bps 半价差）、收口美联储 H.15 三项加固（近似假日说明、`build_fed_h15` 构建期 10Y 重叠强校验、礼貌 `User-Agent`），书面界定 `T-0010` 结论边界与现金管理原则（不重跑 `T-0010`）并进入 G5 静默期 |
| [0057](0057-g5-non-trading-delisted-verify-exclusion.md) | G5 盘口核验与结算审计对已下架非交易合约的严格排除规则（全链路日报哈希链前置校验 + 唯一 SHA-256 锚定 `shadow-exchange-info` 严格终止状态白名单 `DELIVERING`/`DELIVERED`/`SETTLING`/`CLOSE` 或经 `onboardDate < deliveryDate <= as_of_ms` 且与非终止状态无冲突的合法过期交割日 + 独立 Binance Vision 明确 HTTP 404 双端点互证，零无凭证回退、拒绝缺席/未知状态/冲突日期推定与有归档排除，新增 `non_trading_delisted` 状态，活跃合约保持 100% 零容忍；更新 12-24 演练候选提交号，零改动冻结文件与东京作业） |
| [0058](0058-forward-adjudication-g6-length-and-global-tooling.md) | 解锁 `forward` 前向裁决（双低频 `max(Bartlett, EWC(12), EWC(6))`、按档自动升档 `2.20 / 2.85 / 3.00`、预锁起止日与单次不可逆锁、白名单 `max_registered_at` 防事后挑终点、`PointInTime` 窗口上界 `max_knowable_time` 防未来数据泄漏、异窗独立核算与同窗跨试验 CSCV PBO 自动实算）、冻结 G6 双时钟长度（`U2: 63d+6 cycles` / `U1: 180d+26 cycles`），并仅取代决策 0046 第 6 条确立全球性司法辖区中立开源工具原则（更新 `config/protocol.toml`，不改 `STAGE` 与东京作业） |
| [0059](0059-u2-zero-cost-audit-and-g6-paper-engine.md) | 完成第 47 轮 P3-2 原文条款审计（附官方 PDF 链接与 SHA-256 指纹排除 Alpaca，排除 Sharadar 免费 `tickers` 表并补记年付留存条文，记明 SEC `Form N-CEN` 公开再使用边界并按规则 13 暂缓建管），并落地 G6 公开数据零真钱核心引擎（开盘挂单量与收盘整根量严格因果分离的保守成交模拟、双模式对账、必选 CUSUM、窗口末不变的完整调仓日程全覆盖与统一周期结果口径、确定性 E5 评估器与只增哈希链存储，`src/sqp/paper/`、`sqp paper evaluate`，零改动冻结文件与东京作业） |
| [0060](0060-stage0-engine-fixes-portfolio-construction-and-storage.md) | 阶段 0：修复 `model.py` 波动率反馈环与跨日历周末强平两项缺陷、接线 `ewma_correlation` 与阶梯前置回撤熔断，扩展 `costs.py` 爱尔兰 UCITS/生息抵押/异构混合路由，在 `engine.py` 新增滞后逆波缓冲带/BTC 贝塔中性/逐小时强平压测纯函数，并将 `config/storage.toml` 存储上限从 4.5 GB 放宽至 20 GB（零改 `STAGE`/`protocol.toml`/东京作业） |
