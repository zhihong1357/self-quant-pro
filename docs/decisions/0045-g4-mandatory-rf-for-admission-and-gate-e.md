# 0045 信号准入与门禁 E 超额收益口径强制绑定冻结无风险利率（R4、R5）

- 状态：已接受
- 日期：2026-12-07
- 提出：Antigravity（落实模型 B 第 21 轮 PR #47 复审硬性前置条件 R4、R5 及说明项 N2、N3；合并即批准）

## 背景

[决策 0044](0044-g4-unified-model-costs-capacity-and-admission.md)（PR #46）与 PR #47（`589fc3d`）落地了统一组合模型、基线槽位指纹锁（R1）、无风险利率缺省/指纹比对（R2）与廉价权重边界（R3）。模型 B 第 21 轮独立对抗复审签字同意合并 PR #47，同时在真实运行代码上挖出两处必须先闭合、再启动 G4 第 2 步真实研究的硬性缺口：

1. **R4（准入与统一模型自评在省略无风险利率时静默按 0 计息）**：`combine_sleeves` 的 `risk_free_returns` 默认为 `None`。省略该参数时，统计口径闲置现金按 `0%` 计息，令 B3 漏洞原样复发——实测一个只赚国库券利息加 `0.05%` 日噪声的零技能“现金吸收器”槽位，在省略 `risk_free_returns` 时会被 `evaluate_signal_admission` 误判为**准入**（合成测试中夏普 `+0.415`、`t +1.27`），且统一模型自评 `evaluation` 也会被虚高；而显式传入冻结无风险利率时该零技能槽被正确拒绝。
2. **R5（门禁 E `excess_over_risk_free` 上报格式允许省略 `risk_free_sha256`）**：PR #47 已实现 `risk_free_sha256` 逐期机器核验，但该字段仍为可选。研究代码若在内部使用偏高 25% 的假无风险利率构造 `total_returns` 同时省略 `risk_free_sha256`，运行器仍会放行（合成测试高估年化超额收益 `0.20%`–`0.80%`）。将 `risk_free_sha256` 升级为 `excess_over_risk_free` 口径的必填字段属于门禁 E 上报格式变更，按治理流程另立本决策记录。

## 选项

| 选项 | 做法 | 代价 |
|---|---|---|
| A（采纳） | 在 `model.py` 与 `replay.py` 强制 R4/R5 失败即停：准入与 `combine_sleeves` 统计输出在缺无风险利率时全部失败即停；门禁 E `excess_over_risk_free` 在活跑与新提交重放中均强制要求并核对 `risk_free_sha256`；零改动任何冻结文件 | 若将来 U1 确需“无 rf”的边际贡献准入，须像 `self_financing_families` 一样另立决策加入冻结豁免名单 |
| B | 维持 `risk_free_sha256` 可选、仅在文档提醒调用方记得传 | 漏传一个参数或恶意省略字段即可静默复发 B3 / 抬高超额收益，违背“机器拦截不靠自觉”原则 |

## 决定

1. **R4（准入与统一模型统计口径强制无风险利率）**：
   - `src/sqp/research/model.py` 的 `evaluate_signal_admission(mode="marginal_contribution")` 在核对 `run_settings.skill_basis_key()` 一致后，强制校验 `run_settings.risk_free_sha256` 必须是合法的 64 位小写十六进制 SHA-256（不得为 `"none"` 或非法值），否则立即抛 `ValueError` 拒绝比较；同时拒绝任何 `skill_excess_returns` / `skill_stressed_excess_returns` 为 `None` 的结果。
   - `combine_sleeves(..., risk_free_returns=None)` 时，全部四项统计口径输出（`skill_total_returns`、`skill_excess_returns`、`skill_stressed_excess_returns` 与 `evaluation`）在所有本金档位下统一失败即停为 `None`（账户层的 `weights_history`、`executions` 与 `net_*` 保持原样以支持纯机制与容量测试）。
   - 将来若 U1 确需在 `marginal_contribution` 下允许无无风险利率口径，须另立决策并在 `config/protocol.toml` 新增冻结豁免白名单，绝不放宽默认门禁。
2. **R5（门禁 E `excess_over_risk_free` 上报格式强制 `risk_free_sha256`）**：
   - 自本决策合并后的提交起，`Outcome.adjudication` 在 `return_basis == "excess_over_risk_free"` 下**必须提供** `risk_free_sha256`（64 位小写十六进制 SHA-256，由研究代码使用的无风险利率序列经 `sqp.research.model.hash_risk_free_series` 算出）；缺失、`None`、`"none"`、格式错误或与运行器冻结 3M CMT 序列不一致一律由 `prepare_adjudication_inputs` 抛 `ValueError` 拒收。
   - `build_returns_document` 对 `excess_over_risk_free` 强制要求合法 `study_risk_free_sha256` 并写入 `returns.json`；新提交下的进程外重放 `_recompute_in_current_process` 强制校验 `returns.json` 必须包含合法且逐期一致的 `study_risk_free_sha256`（缺失或篡改即抛 `ReplayMismatchError`）。
   - **历史裁决重放兼容性**：由于进程外重放子进程按记录的 `code_commit` 导出对应历史代码运行，本决策合并之前的旧裁决仍按旧提交代码完整重放，不受影响；本决策合并之后的新裁决则全链路强制核验。
3. **两项边界说明入文档（模型 B 第 21 轮 N2、N3）**：
   - **N2**：在 `SleeveSeries` docstring 中明确写明 R3（`|returns[t]| <= internal_invested_weights[t] + 1e-12`）隐含“单期资产涨跌幅不超过 100%”的前提，适用于 U2 日频宽基 ETF；未来引入杠杆/波动率产品、更低频数据或对加密槽位启用 `internal_invested_weights` 之前须重新评估该上限。
   - **N3**：在 `_hash_sleeve_series` docstring 中明确写明 R1 指纹覆盖 `SleeveSeries` 全部 14 个字段（含 `adv_usd`、`share_price_usd`、`dividend_yield_annual` 等账户元数据）及 `CusumSpec` 全部 6 个字段，刻意保证基线与增强两次准入运行使用完全一致的数据快照。
4. **不触碰任何冻结文件**：本决策不修改 `config/protocol.toml`、`STAGE`、任何宇宙文件、已合并决策或工作流。

## 后果

- 合并本决策（PR #48）后，模型 B 第 21 轮全部前置条件（R4、R5、N2、N3）永久闭合，即可立即全面展开 G4 第 2 步真实研究（`H-0009` / `T-0006` 走冻结白名单 `precommitted_pool` 准入 + 第一条真实数据容量曲线，以及 U2 `$0` 百年代理双税制 × 三闲置现金口径压测）。
- 今后所有 `excess_over_risk_free` 受保护分段研究代码在返回 `Outcome.adjudication` 时必须同时附带 `risk_free_sha256`（直接取自 `UnifiedRunSettings.risk_free_sha256` 或 `TsmomSleeveResult.risk_free_sha256`）。
