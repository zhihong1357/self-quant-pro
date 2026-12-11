# 0054 G5 历史冻结提交号检出、先演练后登记与 30 天连续性机检（N15、N16）

- 状态：已接受
- 日期：2026-12-10
- 提出：Antigravity（闭合模型 B 第 34 轮 **N15**、第 35 轮 **N16** 及第 36 轮 §4“先演练、后登记”建议；修改冻结工作流 `.github/workflows/g5-settlement.yml` 并在只增账本 `registry/ledger/approvals.jsonl` 追加 `g5_deployed_commit` 登记记录；补充并更新 [决策 0053](0053-g5-settlement-workflow-and-rehearsal-n14.md) 的提交号锁定机制，零改动任何已合并决策、其他工作流、`config/`、`STAGE` 或 `src/sqp/shadow/` 代码；合并即批准）

## 背景

1. **历史版本检出与账本防挑结果（N15，模型 B 第 34 轮 §2）**：原第 33 轮规格要求的 `expected_commit == GITHUB_SHA` 会把结算代码绑死在“触发那一刻 `main` 的最新提交”。但 2026 年 12 月至 2027 年 2 月期间我们还会继续向 `main` 合入 U2 研究 PR，会导致两阶段结算跑在不同提交号上，也无法通过只增账本防止选择性重试。
2. **先演练、后登记（模型 B 第 36 轮 §4）**：2026-12-10 首次真实周度调仓体检（运行 `48575420826`）在旧提交 `c216ead` 上暴露出 Binance 线上非 ASCII（中文名）永续合约 URL 编码缺陷，并已由 PR #59（合并提交 `a55be1dbd1eaf1565bb4534a60d40a864f7ce6e9`）彻底修补且在真实数据上复验通过（运行 `48594369923` 缺档归零、`data-sync` 运行 `48596333479` 补齐 106/106 归档）。该教训证明：不可撤销的 `g5_settlement_commit` 登记**必须等 12-24 真实数据演练全绿后再写入**（未登记前工作流自动拒绝 `mode=formal`）；而已经发生的东京部署事实 `g5_deployed_commit` 应立即写入账本。
3. **头号验收标准缺少机检（N16，模型 B 第 35 轮 §2）**：[决策 0047](0047-g4-accepted.md) 规定的 G5 头号验收标准是“连续 30 天无人工干预运行”，但既有 `settle-audit` 仅遍历窗口内实际存在的日记录、`verify_shadow_chain` 只检查严格递增与相邻哈希，缺一天不会报错；且未检查 30 条日记录的 `code_commit` 是否全部等于唯一东京部署提交号 `815d69da1dc2b44c4c46f7cd02e6dfdf9fc81c40`。
4. **演练窗口防边界假红叉（模型 B 第 34 轮 §1）**：14 天窗口每日报价最多 14 笔（低于 N11 15 笔门槛），定稿为 16 天窗口（`2026-12-08` 至 `2026-12-23`，12-24 马来西亚时间 14:00 后运行）。

## 决定

### 1. 修改 `.github/workflows/g5-settlement.yml`：按历史冻结提交号检出、双账本校验与 N16 连续性门禁

按规则 5（冻结保护），本决策正式批准修改 `.github/workflows/g5-settlement.yml`：

- **直接检出历史冻结提交号（N15 #1）**：移除 Step 1 中 `expected_commit == GITHUB_SHA` 的限制（保留 `GITHUB_REF == refs/heads/main`、`expected_commit =~ ^[0-9a-f]{40}$`、模式与日期校验），将 `actions/checkout` 改为 `ref: ${{ inputs.expected_commit }}` 与 `fetch-depth: 0`（保持 `persist-credentials: false`）。工作流定义本身仍取自 `main`，实际执行的结算代码与 `uv.lock` 均严格来自 `expected_commit`。
- **祖先断言与只增账本双核验（N15 #2 + N16 + 第 36 轮 §4）**：Step 3（`id: ledger`，在 `uv sync` 与云认证之前执行）核对 `git rev-parse HEAD == expected_commit` 与 `git merge-base --is-ancestor "$EXPECTED_COMMIT" origin/main`（同时校验 `GITHUB_SHA` 祖先关系），随后从 `origin/main` 读取 `registry/ledger/approvals.jsonl` 并用标准库 Python 完整验证整条 SHA-256 哈希链：
  - **`rehearsal` 与 `formal` 双模式均强检**：账本中必须有且仅有一条 `type == "g5_deployed_commit"`（`universe == "U1"`、40 位小写十六进制 `commit`），并输出 `deployed_commit` 供后续 N16 步骤使用；
  - **`formal` 模式额外强检**：账本中必须有且仅有一条 `type == "g5_settlement_commit"`（`universe == "U1"`、40 位小写十六进制）且其 `commit` 逐字等于 `expected_commit`，否则立即拒跑（因此在 12-24 演练完成并正式登记之前，`mode=formal` 自动受阻）。
- **静态治理双保险（`src/sqp/research/trials.py`）**：`approval_problems` 同步校验 `g5_settlement_commit` 与 `g5_deployed_commit` 两类记录的 40 位小写十六进制 `commit`、非空 `universe` 与同宇宙唯一性。
- **N16 窗口连续性与唯一东京部署提交号机检（`rehearsal` 与 `formal` 双模式、位于 `settle-audit` 之前）**：使用检出代码中的 `sqp.storage.GcsStore` 与 `sqp.shadow.u1_h0009` 列出 `derived/shadow/u1-h0009/days/`，强制断言：
  1. `[start_date, end_date]` 内每个日历日**恰好有一条**规范日记录（`days/YYYY-MM-DD.json`），少一天、多一天或 `days/` 存在非法多余文件一律退出码 `1` 并打印“缺日 k 天”；
  2. 全量日记录通过 `load_shadow_history` SHA-256 哈希链校验且每条记录体内 `day` 字段与文件名一致；
  3. 窗口内全部日记录的 `code_commit` 逐字等于账本锁定的唯一东京部署提交号 `815d69da1dc2b44c4c46f7cd02e6dfdf9fc81c40`（证明 30 天计时期间零重新部署）；
  4. 严守规则 3，日志与 `$GITHUB_STEP_SUMMARY` 仅打印计数、短提交号与运行编号，零行情数值。

### 2. 账本分两步登记（先事实、后演练验证版本）

- **本 PR 立即登记已发生的东京部署事实（`seq = 2`）**：通过 `sqp ledger append` 向 `registry/ledger/approvals.jsonl` 追加 `type = "g5_deployed_commit"`、`universe = "U1"`、`hypothesis = "H-0009"`、`commit = "815d69da1dc2b44c4c46f7cd02e6dfdf9fc81c40"`（PR #51 合并提交，2026-12-08 Actions 运行 `48093311599` 部署版本）。
- **本 PR 暂不登记 `g5_settlement_commit`（第 36 轮 §4）**：当前候选结算版本为 PR #59 合并提交 `a55be1dbd1eaf1565bb4534a60d40a864f7ce6e9`（含 N1–N14 及非 ASCII 合约修复）。须在 **2026-12-24** 用该版本跑完 16 天真实数据演练（`mode=rehearsal`，`start_date=2026-12-08`，`end_date=2026-12-23`）全绿后，再于 **2026-12-31 之前**通过一个仅追加 `approvals.jsonl` 一行记录的小 PR 正式锁定 `g5_settlement_commit`。

### 3. 首次正式运行有约束力规则与人工留证（N15 #3 + N16 §2.3，必守）

- **每阶段首次正式运行即结算结果**：第一阶段（临时结算）与第二阶段（最终结算）在 `mode=formal` 下的**第一次正式运行结果即具有约束力**，不得事后忽略或静默重跑覆盖。
- **重跑须先立决策**：若因客观外部故障（网络中断、币安归档尚未发布致退出码 `2` 或云端临时错误）确需再次运行 `mode=formal`，**必须先合并一份新的决策记录说明原因**，方可发起下一次正式运行。
- **验收决策全量公示运行编号与两份截图证据**：最终 G5 验收决策必须逐条列出本轮全部 `mode=formal` 的 GitHub Actions 运行编号（`GITHUB_RUN_ID`）及结果，并由所有者在第一阶段结算时额外留存两份页面截图记入验收决策：① Cloud Run 作业 `sqp-shadow-u1` 的执行记录页（12-08 至 01-06 每天一次成功执行，除首次部署外均为调度器自动触发）；② GCP 账单页（12 月花费在 10 美元以内，对应 [决策 0047](0047-g4-accepted.md) 第三条标准）。

## 后果

- 仅修改一个冻结工作流 `.github/workflows/g5-settlement.yml` 并在只增账本 `registry/ledger/approvals.jsonl` 末尾追加 1 条 `g5_deployed_commit` 记录，零改动任何已合并决策、`config/`、`STAGE`、`src/sqp/shadow/` 代码或第三方运行依赖（仍为 2 个）；
- 严守 [决策 0052](0052-g5-step2c-per-symbol-bbo-n11-and-settlement-timing-n12.md) 第 3 条：本 PR 合并后**仍不得重跑 `scripts/gcp/setup-shadow-u1.sh`，也不得重新部署东京区 Cloud Run 作业**；
- 本 PR 合入后，G5 结算前全部工程项（N1–N16 + 非 ASCII 合约修复）**100% 清零**；此后任意 U2 研究 PR 合入 `main` 均不影响 G5 结算版本，剩余仅时间节点运营动作（12-24 演练 → 演练通过后 1 行 PR 登记 `g5_settlement_commit` → 2027-01-05 确认 `data-sync` 绿勾 → 结算并留存两份截图）。

