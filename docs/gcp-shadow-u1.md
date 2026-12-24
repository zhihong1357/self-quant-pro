# 开通 G5 每日影子运行（谷歌云东京区 + GitHub 审批部署）

一次性设置约 8 分钟。做完以后，每天 UTC `00:05`（紧贴 `H-0009` 每周三 `00:01` 调仓时刻）会在谷歌云东京区自动跑一次影子作业：采集实时盘口价差与深度、每日检查持仓退市/低流动性风险、把两条轨道（冻结原版 `T-0006` + 退市风控可执行版）的影子记录带校验指纹写入你的私有存储桶。全程不用 Binance 账号、不碰钱、不能下单（规则 1）。

依据：[决策 0046](decisions/0046-u1-delisting-risk-control-and-g5-spread-measurement.md)、[决策 0047](decisions/0047-g4-accepted.md)、[决策 0048](decisions/0048-g5-shadow-runtime-and-objective-settlement-rule.md)。

---

## 第 1 步：在 Cloud Shell 跑一次设置脚本（约 5 分钟）

> 先确认 PR #50 与 PR #51 都已经用 **Create a merge commit** 合并进 `main`，再执行下面命令。

1. 打开 `https://shell.cloud.google.com/?show=terminal`（如果弹出授权点 **Authorize**）。
2. 复制粘贴下面这一整行并回车：

   ```bash
   curl -fsSLo sqp-shadow.sh https://raw.githubusercontent.com/zhihong1357/self-quant-pro/main/scripts/gcp/setup-shadow-u1.sh && bash sqp-shadow.sh self-quant-pro
   ```

3. 看到屏幕提示“确认无误请输入 yes 回车：”后，输入 `yes` 回车。
4. 等它打印“全部建好！”即可关闭 Cloud Shell。

这一步不会发任何密钥文件，也不会立刻启动未经审批的代码——作业会故意停在安全锁定状态，等你第 2、3 步亲自审批放行。

---

## 第 2 步：在 GitHub 建 `production` 人工审批环境（约 2 分钟，只需做一次）

这是规则 10 的硬防线：以后任何代码改动合进 `main`，都不会自动上线谷歌云，必须经过你亲手点一次批准。

1. 打开本仓库的 **Settings**（设置）→ 左侧点 **Environments**（环境）。
2. 点 **New environment**，名字严格填 `production`（全小写），点 **Configure environment**。
3. 勾选 **Required reviewers**（必需审批人），在框里输入你自己的 GitHub 用户名（`zhihong1357`）并选中。
4. 下方 **Deployment branches and tags** 选 **Selected branches and tags** → 点 **Add deployment branch or tag rule** → 填 `main` → 点 **Add rule**。
5. 点 **Save protection rules** 保存。

---

## 第 3 步：第一次审批部署并开始 30 天计时（约 2 分钟）

1. 打开本仓库的 **Actions** 页面，左侧选 **deploy-g5-shadow**。
2. 点右侧 **Run workflow** → 勾上 **部署后立刻在东京区执行一次试跑（`run_now`）**（`probe_only` 保持不勾）→ 点绿色 **Run workflow**。
3. 等约 1 分钟，`verify` 变绿后，页面上方会出现黄色提示框 **Review deployments** → 点它 → 勾上 `production` → 点 **Approve and deploy**。
4. 等 `deploy` 变绿，即表示东京区已经按你审批的精确提交号跑完第一天影子记录并正式开启 30 天连续自动运行计时！

---

## 日常怎么核对（不用写代码）

- **查看日志（不含价格/收益数值，只看状态）**：在 Cloud Shell 运行 `bash sqp-shadow.sh self-quant-pro logs`，或打开 `console.cloud.google.com/run/jobs` 点 `sqp-shadow-u1` 看每天是不是绿色对勾。
- **事后核对公开盘口深度**：在 GitHub **Actions** 里点 **shadow-depth-verify** → **Run workflow**（留空日期默认核验昨天），点一次就能用 `data.binance.vision` 的公开日频深度归档交叉核验东京实测盘口。
- **费用核对**：预计每月花费约 0 美元（在 Cloud Run 免费额度与 100 GB 免费流出额度之内，并有每月 10 美元赠金和 3 美元 Cloud Run 封顶预算兜底）。
- **30 天计时期间铁律（决策 0052）**：在 30 天连续计时完成之前，**不要**重跑 `setup-shadow-u1.sh`，也**不要**重新点 `deploy-g5-shadow` 部署东京作业。

---

## 演练与两阶段结算（不用写代码，决策 0052、0053、0054、0057）

在 GitHub **Actions** 页面左侧选 **g5-settlement** → 右侧点 **Run workflow**（全程只在 `main` 分支运行，工作流会自动检出你填的历史提交号并机检它已合入 `main`、校验窗口内每个日历日恰好 1 条记录且全部来自东京部署版本 `815d69da1dc2b44c4c46f7cd02e6dfdf9fc81c40`；正式模式还会强制要求它与只增账本 `registry/ledger/approvals.jsonl` 登记的唯一 `g5_settlement_commit` 一致）：

- **已锁定的唯一正式结算提交号（PR #62 合并提交，含 N1–N16、非 ASCII 合约修复与决策 0057 已下架合约排除规则）**：`5b096e3758682eec22621e642474e80f69dc6fd3`（已通过 2026-12-24 的 16 天真实数据演练运行 `51561620906` 验证，由 PR #63 登记为 `registry/ledger/approvals.jsonl` 的 `seq = 3`；第一、二阶段正式结算永远只填这同一个版本号）。

1. **第 16 天演练（已完成，2026-12-24，Actions 运行 `51561620906`）**：
   - 参数：`mode=rehearsal`、`start_date=2026-12-08`、`end_date=2026-12-23`、`expected_commit=5b096e3758682eec22621e642474e80f69dc6fd3`、对账日期留空。
   - 结果：全绿通过（CLI 退出码 `3`，不作正式结算；N16 机检 16 天零缺日且全部来自 `815d69d`；硬错误 `0`、缺归档 `0`、已下架跳过 `7`、三档外生流动性分组与双数据源全过、单合约不通过 `0`；报告隔离写入 `derived/shadow/u1-h0009/rehearsal/`）。
2. **演练通过后登记唯一结算提交号（已完成，2026-12-24，PR #63 合并提交 `323ceeaeaeee64a1ef50994e2da7b4abe29f6f7f`）**：
   - 已向 `registry/ledger/approvals.jsonl` 追加 `seq = 3`（`type = "g5_settlement_commit"`，`commit = "5b096e3758682eec22621e642474e80f69dc6fd3"`，`rehearsal_run_id = "51561620906"`），独立复核签字后已以 `Create a merge commit` 合并进 `main`，`mode=formal` 已解锁。
3. **第一阶段临时结算（约 2027-01-07/08，先确认 2027-01-05 的 `data-sync` 是绿勾）**：
   - `mode` 选 `formal`
   - `start_date` 填 `2026-12-08`，`end_date` 填 `2027-01-06`
   - `reconcile_start_date` 填 `2026-12-08`，`reconcile_end_date` 填 `2026-12-31`（对账 12 月的 4 个调仓日）
   - `expected_commit` 填 `5b096e3758682eec22621e642474e80f69dc6fd3`
   - **约束力与留证铁律（决策 0054）**：首次 `formal` 运行即生效，如需重跑须先立决策，并记录页面上的运行编号；同时留存两份页面截图用于最终 G5 验收决策：① 谷歌云 Cloud Run `sqp-shadow-u1` 的执行记录页（12-08 至 01-06 每天一次成功，除首次部署外均为调度器触发）；② 谷歌云账单页（12 月花费在 10 美元以内）。临时结算仅供研究判断盘口成本，**此阶段不推进 `STAGE`、不做任何不可逆动作**。
4. **第二阶段最终结算（2027 年 2 月初，1 月 Vision 月表入库后）**：
   - `mode` 选 `formal`，`start_date` 填 `2026-12-08`，`end_date` 填 `2027-01-06`
   - `reconcile_start_date` 填 `2026-12-08`，`reconcile_end_date` 填 `2027-01-07`（覆盖全部 5 个调仓日）
   - `expected_commit` 填同一个账本登记提交号 `5b096e3758682eec22621e642474e80f69dc6fd3`；全绿后在 G5 验收决策中列出全部正式运行编号与两份截图证据方可正式验收。
