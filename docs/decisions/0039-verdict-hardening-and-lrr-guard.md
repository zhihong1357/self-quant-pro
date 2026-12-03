# 0039 加固生产裁决函数并补齐高阶自相关 LRR(20)、样本窗口与超额收益口径门禁

- 状态：已接受
- 日期：2026-12-03
- 提出：Antigravity（响应模型 B 第 11 轮独立复核报告 `review_result_b11_pr41_g4_verdict.md` 阻塞项 B1–B3 及建议项 S1–S5、C1），所有者合并即批准

## 背景

在 G4 第一个 PR（PR #41，落实[决策 0038](0038-g3-accepted.md) 条件 A 与条件 C）的模型 B 第 11 轮对抗复核中，模型 B 直接针对生产裁决函数 `sqp.research.verdict.adjudicate_protocol` 发现了 3 项阻塞性漏洞（B1–B3）与 5 项高价值改进点（S1–S5）：

1. **B1（高阶正自相关绕过条件 C）**：原实现仅检验滞后 1 阶自相关 `> 0.30`。但规程的 Bartlett HAC 只用约 7 阶滞后；对于滞后 1 阶接近 0 但高阶正自相关强的纯噪声，条件 C 会误放行 `t ≥ 2.5` 降档。模型 B 实测（每格 2,700 轮）显示：
   - 隔日自相关（`x_t = 0.5 * x_{t-2} + e`，滞后 1 阶 0.00、真实 LRR = 3.13）下生产函数误报率高达 **7.2%**（95% 区间 `[6.2%, 8.2%]`），明显突破 5% 红线；
   - AR(2)（`0.05 / 0.30`，LRR = 2.23）与 MA(5)（各项 `0.12`，LRR = 2.48）也分别升至 **4.9%** 与 **4.6%**。
   - 模型 B 验证：叠加 `engine.long_run_ratio(vals, 20) > 2.0` 拦截后，隔日 AR 误报率降至 **3.00%**（98% 被拒降档）、AR(2) 降至 **3.25%**、MA(5) 降至 **2.50%**，同时对正常 AR(1) 0.25 对照组的误拒仅约 **2%**（显著优于 50 阶窗口的 11% 误拒）。
2. **B2（关键输入默认宽松、脱离注册表与账本）**：原接口允许调用方缺省传入 `inherited_trials = 0`、空同族序列、评估时临时拼接 `mechanism_exception` 字符串，以及跳过双倍成本、参数扰动和 PBO 必检项。模型 B 实测在 20 试验族中省略同族序列可使误报率从 **2.75%** 飙升至 **9.0%**。
3. **B3（允许手工注入 `ProtocolSpec` 对象并伪造审计哈希）**：原接口允许传入手工构造的 `ProtocolSpec`（如 `dataclasses.replace`），可把 `t_hac = 1.10` 的序列判为“通过”同时保留冻结规程的 SHA-256 哈希。
4. **S1–S5 与 C1（种子挑选、样本窗口、收益口径、退化同族与审计指纹）**：
   - `mc_seed` 作为自由参数在 23%（14/60）的 U2 家族上可改变 $N_{\text{eff}}$ 整数值，存在挑种子空间（S1）；
   - 原回归测试 1,200 轮余量偏紧（种子 1 的 95% Wilson 上界为 4.98%），增至 2,000 轮并补隔日 AR ≥ 1,200 轮对抗格可将随机误失败率压至约 0.1%（S2 + B1）；
   - 原函数允许 4 期样本且不核对时间戳覆盖分段起止边界与缺口（S3）；
   - 原函数未强制超额收益或自融资多空口径，一条年化约 4%、极低波动的类国库券裸收益序列会被判“通过”（S4）；
   - 同族中含零方差退化序列时原相关矩阵直接抛错而非按规程计为独立缺失试验（S5）；
   - 裁决记录补充输入收益序列 SHA-256 指纹以闭合审计链（C1）。

## 选项

- **选项 1（仅修 B1，把 S3/S4 留待未来再立新决策解锁 `config/protocol.toml`）**：短期改动略小，但需要在第一次真实数据裁决前第二次解锁冻结规程文件，且给调用方留下窗口和裸收益口径缺口。
- **选项 2（推荐，本决策采纳）**：借本次为 B1 解锁 `config/protocol.toml` 的机会，一次性把高阶自相关 LRR(20)、最短样本窗口与分段缺口规则、以及超额收益/自融资多空口径白名单全部写入冻结规程，并在同一份 PR #41 内将 B1–B3、S1–S5 与 C1 全部落地。

## 决定

1. **解锁并更新冻结文件 `config/protocol.toml`**，在 `[thresholds]` 小节新增以下 8 项确定性门禁参数（与现有阈值同等受冻结保护，后续修改须另立新决策）：
   - `mechanism_exception_max_long_run_ratio = 2.0`：评估频率收益的 Bartlett 长期方差比 `LRR(lags) > 2.0` 时，同样机械禁止使用 `t ≥ 2.5` 机制降档，强制适用默认 `t ≥ 3.0`；
   - `mechanism_exception_lrr_bartlett_lags = 20`：条件 C 长期方差比检验的 Bartlett 滞后窗口；
   - `min_evaluation_periods = 52`：确认裁决的最短评估期数（至少 1 年周频或约 2.5 个月日频）；
   - `max_calendar_gap_days_floor = 14` 与 `max_calendar_gap_period_multiplier = 1.5`：分段内相邻评估日期最大允许自然日缺口为 `max(14, 1.5 * 365.25 / periods_per_year)`（日频/周频 14 天，月频约 45.7 天）；
   - `max_segment_boundary_slack_days_floor = 7` 与 `max_segment_boundary_slack_period_multiplier = 1.2`：有界分段（探索/确认/金库）首尾收益日期与注册分段起止边界的最大允许自然日偏移为 `max(7, 1.2 * 365.25 / periods_per_year)`（且严禁任何日期越出分段边界）；
   - `allowed_return_bases = ["excess_over_risk_free", "self_financing_long_short"]`：生产裁决仅接受扣除冻结无风险利率的超额收益（`excess_over_risk_free`，须注明冻结无风险利率序列标识，如 U2 美国财政部短期国债基础源）或自融资美元中性多空收益（`self_financing_long_short`），严禁未扣无风险利率的裸总收益进入裁决。

2. **强制加固唯一生产裁决入口 `sqp.research.verdict.adjudicate_protocol`**：
   - **消除手工注入（B3）**：删除 `protocol: ProtocolSpec` 参数，一律从磁盘读取 `config/protocol.toml` 原字节现算 SHA-256 并按 `(规范路径, SHA-256)` 缓存解析结果；在 GitHub Actions 生产运行事件（`schedule` / `workflow_dispatch`）下运行期禁止传入非默认 `protocol_path` 或 `repo_root`，同时在 `src/sqp/checks/code.py` 增加静态规则 `verdict-override`，拦截 `src/` 与 `scripts/` 中任何向 `adjudicate_protocol` 传入 `protocol_path`、`repo_root` 或 `**kwargs` 的调用。
   - **消除宽松默认值并强制绑定注册表与账本（B2）**：
     - 取消所有宽松默认值，改为直接传入 `hypothesis_id`、`segment`、`return_dates`、`return_basis`、`peer_return_series`、`missing_series_trials`、`stressed_cost_returns`、`stressed_cost_multiplier`、`param_perturbation_sign_preserved`；
     - 继承试验次数只从 `registry/inherited/trials.json` 按研究宇宙所属领域机械读取，机制理由与更严门槛只从已合并/登记的假说卡 `registry/hypotheses/H-NNNN.toml` 读取（受保护分段须为 `registered`/`confirmed` 且计划包含该分段，严禁对已烧毁假说族出确认/金库裁决）；
     - 强制校验 `registry/ledger/trials.jsonl` 哈希链完整性，确认该 `(hypothesis_id, segment)` 已登记试验卡，并硬性核对 `1 + len(peer_return_series) + missing_series_trials == 账本中同宇宙同分段累计试验数`；
     - 压力成本收益（倍率不低于规程与假说卡较高者）与参数扰动符号保持改为必检，缺少即报错、不通过即判“不通过”；当存在同宇宙同分段其他试验（`len(peer_return_series) > 0` 或 `missing_series_trials > 0`）时，PBO 改为必填。
   - **确定性种子、退化同族处理与审计指纹（S1、S5、C1）**：删除 `mc_seed` 参数，改为由 `protocol_sha256` 与候选序列规范 IEEE-754 字节的 `returns_sha256` 确定性派生，同时按哈希排序有效同族序列以消除顺序敏感；零方差退化同族序列自动转计为独立缺失试验（+1）不再抛错；裁决记录写入 `returns_sha256` 与 `long_run_ratio_check`。
   - **升级 CI 纯噪声回归测试（S2 + B1）**：生产函数回归测试升级为 U2 `ar1_pos` 机制档 **2,000 轮**（实测 **58/2,000 = 2.90%**，95% Wilson 上界 **3.73% < 5%**，机制档生效 97.35%）+ 隔日自相关（`x_t = 0.5 * x_{t-2} + e`）对抗格 **2,000 轮**（实测 **71/2,000 = 3.55%**，95% Wilson 上界 **4.45% < 5%**，LRR(20) 拒绝降档 98.35%；独立种子 `20261204` 复验 54/2,000 = 2.70%，合计 4,000 轮 3.13%），双格机械断言 95% Wilson 置信区间上界严格 **< 5%**。

## 后果

- `config/protocol.toml` 的文件指纹（SHA-256）将随本次新增门禁参数更新，后续所有生产裁决自动记录新指纹；`docs/protocol.md` 第 5 节同步更新说明。
- 决策 0038 条件 A 与条件 C 的全部实测漏洞（高阶自相关、输入绕过、对象注入、种子挑选、样本窗口与裸收益口径）在合并本 PR 后一次闭合。
- 若未来引入新的合法收益口径（例如带明确融资基准的期货保证金超额收益）或调整最短窗口期数，须通过新决策解锁 `config/protocol.toml` 并补做纯噪声回归验证。
