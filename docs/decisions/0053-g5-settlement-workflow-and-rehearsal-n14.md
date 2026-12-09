# 0053 G5 结算与演练工作流及演练模式（N14）

- 状态：已接受
- 日期：2026-12-09
- 提出：Antigravity（闭合模型 B 第 33 轮复核新开的最后一项 G5 结算前置工程 N14；新增冻结目录下的工作流文件 `.github/workflows/g5-settlement.yml`，零改动任何已合并决策、其他工作流、`config/`、`registry/` 或 `STAGE`；合并即批准）

## 背景

PR #56（提交 `74013d1`，合入 `main` 为 `c51c805`）已获模型 B 第 33 轮独立复核签字并合入，闭合了 N13 短窗口零达标合约空过、28 天下限、单侧 10 样本下限与 N5 精确条件断言。但模型 B 第 33 轮 §3 同时指出了 G5 结算前最后一块执行路径缺口（**N14**）：

1. **结算命令缺少受控的一键执行通道**：`.github/workflows/` 下尚无调用 `sqp shadow settle-audit` 与 `sqp shadow reconcile-vision` 的工作流；现有 `shadow-depth-verify.yml` 仅支持单日核验且超时仅 30 分钟，无法胜任“以唯一冻结提交号一次重跑 30 天并做月度 Vision 对账”的任务。所有者不写代码，若在 2027 年 1 月初于 Cloud Shell 手敲多条命令，出错风险高。
2. **28 天下限使正式结算前无法提前演练**：PR #56 强制正式 `settle-audit` 窗口须 `≥ 28` 天，导致在第 28 天之前无法用真实数据完整跑通一次结算通道；若等到 1 月初首次真跑才暴露权限、超时、归档路径或系统性盘口偏差，既会耽误临时结算，也会白白浪费半个月影子运行数据。
3. **事先登记结算提交号需要机检固化**：决策 0050（N8）与模型 B 第 32 轮要求结算前事先登记唯一 40 位提交号，但此前缺少工作流开头的硬断言将其变成可机检规则。
4. **顺手封堵 `reconcile-vision` 零调仓日空过**：`reconcile_frozen_track_with_vision` 原先仅要求 `mismatch_count == 0 and missing_vision_count == 0`，若误填不含周三调仓日的区间（`rebalance_days_checked == 0`）会误判通过。

## 决定

### 1. 新增手动触发的 G5 结算与演练工作流（`.github/workflows/g5-settlement.yml`）

按规则 5（冻结保护），本决策正式批准新增工作流文件 `.github/workflows/g5-settlement.yml`，核心约束如下：

- **仅限主分支手动触发**：只声明 `workflow_dispatch`（无定时任务、无推送触发），且开头强制断言 `GITHUB_REF == refs/heads/main`。
- **提交号机检锁死**：必填输入 `expected_commit`（40 位小写十六进制），工作流在检出代码与云认证之前即强制校验 `expected_commit =~ ^[0-9a-f]{40}$` 且 `expected_commit == GITHUB_SHA`，检出后再次核对 `git rev-parse HEAD == expected_commit`，任一不符立即失败退出。
- **输入与模式**：
  - `mode`：`rehearsal`（默认，演练模式）或 `formal`（正式结算模式）；
  - `start_date`、`end_date`（必填 `YYYY-MM-DD`，用于 `settle-audit`）；
  - `reconcile_start_date`、`reconcile_end_date`（可选 `YYYY-MM-DD`，用于 `reconcile-vision`：`formal` 模式下必跑对账，留空默认同 `start_date`/`end_date`，第一阶段临时结算填入 `reconcile_end_date=2026-12-31` 对账 12 月 4 个调仓日；`rehearsal` 模式下两者均留空则因月度归档尚未发布而跳过对账，填入则以 `--rehearsal` 运行对账）。
- **超时与并发保护**：作业超时设为 **`240` 分钟**（满足 `≥ 180` 分钟要求），设置 `concurrency: { group: g5-settlement, cancel-in-progress: false }` 防止多个结算同时运行；全部第三方 GitHub Actions 钉死 40 位提交号，无静态密钥（沿用 `config/storage.toml` 联合身份），全部用户输入经环境变量传递并做正则校验防注入。
- **严守规则 3**：工作流日志与 `$GITHUB_STEP_SUMMARY` 只输出运行模式、日期区间、锁定提交号、报告前缀与通过/失败计数，**绝不打印任何合约名称、价格或基点数值**。

### 2. 演练模式 `--rehearsal` 与报告物理隔离（`src/sqp/shadow/u1_h0009.py`、`src/sqp/shadow/u1_settlement.py`、`src/sqp/cli.py`）

- 为 `sqp shadow settle-audit` 与 `sqp shadow reconcile-vision` 新增 `--rehearsal` 开关：
  - 允许 `settle-audit` 窗口少于 28 天（正式模式不带 `--rehearsal` 仍严格拒收 `< 28` 天并返回退出码 `2`）。
  - **绝不返回退出码 `0`**：无任何失败时返回 **`3`**（明确语义：“演练完成，不作正式结算”）；存在任何失败（偏差超限、覆盖不足、硬错误、缺归档、0 达标合约、参数非法或异常）一律返回 **`1`**。
  - **工作流二次兜底**：`.github/workflows/g5-settlement.yml` 在 `mode=rehearsal` 下若观察到 CLI 返回 `0` 视作致命缺陷立刻以退出码 `1` 失败；仅当 CLI 精确返回 `3` 时确认演练通过并在运行摘要醒目标注“仅演练，不作正式结算”。
  - **存储前缀完全隔离**：演练模式写入的所有文件——包括逐日核验报告（`rehearsal/depth-checks/`）、聚合审计报告（`rehearsal/settlement-audits/`）与 Vision 对账报告（`rehearsal/vision-reconcile/`）——全部落在 `derived/shadow/u1-h0009/rehearsal/` 下，**绝不写入正式 `depth-checks/`、`settlement-audits/` 或 `vision-reconcile/` 前缀**；且报告 JSON 显式写入 `"mode": "rehearsal"`、`"rehearsal": true`、`"settlement_valid": false`。
- **封堵 `reconcile-vision` 零调仓日空过**：`reconcile_frozen_track_with_vision` 要求 `rebalance_days_checked > 0` 方可判定 `passed = true`（正式模式 0 调仓日返回退出码 `2`，演练模式返回 `1`）。

### 3. 演练与正式结算运营节奏（衔接决策 0052 方案 A）

1. **登记冻结提交号**：自本 PR 合入 `main` 起不再改动 `src/sqp/shadow/` 与结算相关逻辑（若 30 天期间合并了与 U2 相关的独立研究 PR，结算代码树保持不变）；在触发演练、第一阶段正式结算与第二阶段正式结算前，均先书面记下当时 `main` 分支的 40 位提交号并作为 `expected_commit` 填入工作流表单，由工作流开头强制机检 `expected_commit == GITHUB_SHA`。
2. **第 15 天真实数据演练（建议 2026-12-22 至 2026-12-24，次日 UTC 06:00 后）**：在 GitHub Actions 手动触发 `g5-settlement`（`mode=rehearsal`，例如 `2026-12-08` 至 `2026-12-21` 或 `2026-12-23`，`expected_commit` 填当时 `main` 最新 40 位提交号，对账日期留空），一次验通执行通道、权限、耗时，并在各持仓合约已累积约 15–18 个样本时提前筛查系统性偏差。
3. **数据准备确认**：2027-01-05（周二 `03:17 UTC`）`data-sync.yml` 自动同步并构建 12 月 Vision 月度表；第一阶段正式结算前确认该次运行为绿勾（若币安略晚发布则在发布后手动触发一次 `data-sync`）。
4. **第一阶段正式临时结算（约 2027-01-07/08）**：手动触发 `g5-settlement`（`mode=formal`、`start_date=2026-12-08`、`end_date=2027-01-06`、`reconcile_start_date=2026-12-08`、`reconcile_end_date=2026-12-31`、`expected_commit=<事先登记的 main 40 位提交号>`）；严禁推进 `STAGE` 或执行不可逆动作（决策 0052）。
5. **第二阶段最终结算（2027 年 2 月初，1 月 Vision 月表入库后）**：以事先登记的 `main` 40 位提交号再次触发 `g5-settlement`（`mode=formal`、`reconcile_start_date=2026-12-08`、`reconcile_end_date=2027-01-07`），全部 5 个调仓日无偏差后方可形成 G5 正式验收决策。

## 后果

- 仅新增一个冻结目录工作流 `.github/workflows/g5-settlement.yml`，零改动任何已合并决策、既有工作流、`config/`、`registry/` 或 `STAGE`，零新增第三方运行依赖（仍为 2 个）；
- 严守决策 0052 第 3 条：本 PR 合并后**不得重跑 `scripts/gcp/setup-shadow-u1.sh`，也不得重新部署东京区 Cloud Run 作业**（继续钉死在 `815d69d` 原样运行 30 天计时）；
- 本 PR 合入并在约 12-22 至 12-24 完成首次真实数据演练后，G5 结算前的全部工程项彻底清零，仅剩登记提交号与确认 2027-01-05 `data-sync` 绿勾两项运营动作。
