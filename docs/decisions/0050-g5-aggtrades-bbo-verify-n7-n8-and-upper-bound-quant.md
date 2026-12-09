# 0050 G5 盘口 `aggTrades` 买一/卖一核验、N7/N8 硬规则与上界检出倍数量化（补充决策 0049）

- 状态：已接受
- 日期：2026-12-08
- 提出：Antigravity（完整闭合模型 B 第 29 轮 §7 全部四项必做要求；补充 [决策 0048](0048-g5-shadow-runtime-and-objective-settlement-rule.md) 与 [决策 0049](0049-g5-depth-verify-upper-bound-and-no-empty-pass.md)，不改动任何已冻结决策或工作流；合并即批准）

## 背景

[决策 0049](0049-g5-depth-verify-upper-bound-and-no-empty-pass.md) 随 PR #52 合入 `main`（`8c339bc`），补齐了 `bookDepth` 单侧上界与全员空转退出码 `2`。模型 B 第 29 轮独立复核签字放行 PR #52 的同时，通过三组对抗探针指出了四项在 G5 结算前必须补齐的缺口（N6(c)、N7、N8 及上界量化说明）：

1. **上界实际检出倍数未量化**：单侧上界能抓出的最小放大倍数约为 `max_depth_ratio ÷ 前 20 档占 ±1% 总额的比例`（在 BTC 型盘口前 20 档仅占 `±1%` 的约 2.4% 时，门槛约为 **84 倍**；在占 20% 的冷门合约上门槛约为 **10 倍**）。它只能防大幅偏大，抓不到温和偏大或偏小，因此用公开成交 `aggTrades` 直接核对买一/卖一（N6(c)）须从可选项升级为**必做项**；
2. **部分空转与异常盘口仍亮绿灯（N7）**：若当天 3 个合约里 1 个通过、1 个缺公开归档、1 个东京盘口交叉（`levels_insufficient`），原退出码仍为 `0`（绿勾）；
3. **修订版语义与版本缺失（N8）**：历史 `.json`/`.rNN.json` 报告顶层缺少 `code_commit`，且若某次重跑命中较早的幂等快照，“修订号最大即最新运行”并不成立，必须写明结算重跑口径。

## 选项

| 选项 | 做法 | 代价 |
|---|---|---|
| A（采纳） | 在不改动已冻结工作流（`.github/workflows/shadow-depth-verify.yml`）和已冻结决策（0048/0049）的前提下，于 `src/sqp/shadow/u1_h0009.py` 与 `src/sqp/cli.py` 一次性落地：① `aggTrades` 流式 O(1) 内存买一/卖一双向核验（`±2` 秒窗口、`±20 bps` 容差，先检 `invalid_bbo`）；② N7 严格退出码（`levels_insufficient` / `invalid_bbo` / `bbo_mismatch` 等一律退出 `1`；任意合约缺公开归档或无有效数值核验一律退出 `2`）；③ N8 顶层 `code_commit`（自动取 `SQP_CODE_COMMIT` / `GITHUB_SHA` / `HEAD`）、幂等提示语区分与 G5 结算全量重跑规则；④ 量化写明 `bookDepth` 单侧上界检出门槛 | 每次运行 `shadow-depth-verify` 需额外流式扫描涉及合约的日频 `aggTrades` 归档（约 20–40 个合约，因 00:05 UTC 命中文件前 0.4% 即提前中止解压，预计总耗时仍远低于 2 分钟） |
| B | 推迟到 G5 第 30 天结算前再补 | 前几周盘口录制一旦出现买一/卖一偏移或交叉盘口无法第一时间告警，增加作废天数风险 |

## 决定

1. **量化披露 `bookDepth` 单侧上界检出能力（补充决策 0049）**：
   - 当东京前 20 档未覆盖 `±1%` 时，单侧上界 `bound_ok` 能拦截的最小数量放大倍数约为 `max_depth_ratio ÷ (东京前 20 档总额 ÷ 公开 ±1% 总额)`（即默认 `2 ÷ 前 20 档占比`）。例如前 20 档占比 2.4% 的主流大币门槛约 **84 倍**，占比 20% 的冷门合约门槛约 **10 倍**；该上界不检偏小误差，也不直接检验最核心的买一/卖一价差。
2. **N6(c) 升级为必做：`aggTrades` 买一/卖一交叉核验**：
   - `verify_bbo_against_agg_trades` 与 `verify_shadow_day_against_vision` 同步拉取 `data.binance.vision/data/futures/um/daily/aggTrades/{symbol}/{symbol}-aggTrades-{day}.zip`，采用 O(1) 内存流式解压并在越过 `E + window_ms + 60s` 后提前停止；
   - 以快照交易所时间戳 `E`（`event_time_ms`，缺失时回退 `fetched_at`）为中心取 `±2` 秒窗口（默认 `agg_window_ms = 2000`），分别取时间最近（同毫秒按 `agg_trade_id` 最小，即最先触及盘口顶部的成交）的主动买（`is_buyer_maker = false`）与主动卖（`is_buyer_maker = true`），要求主动买价与 `best_ask`、主动卖价与 `best_bid` 相对中间价偏差均在 `±20 bps` 内（同时防范价差虚高、价差压扁、价格平移与张冠李戴）；
   - 先验 `invalid_bbo`（买一/卖一缺失、非正或倒挂）再验归档是否缺失，防止异常录制藏在缺失归档背后；双向均过标 `ok`，单侧有成交且过标 `one_sided_ok`，窗口无成交标 `no_trades_in_window`，偏差超限标 `bbo_mismatch`；CLI 仍严格只打印计数与私有对象路径，零价格/价差数值泄露（规则 3）。
3. **N7 严格退出码规则（消除部分空转与异常盘口绿灯）**：
   - 非调仓且无风控触发的 0 合约日仍返回退出码 `0`；
   - 出现任意硬异常（`depth_mismatch`、`stale_timestamp`、`parse_error`、**`levels_insufficient`**、`bbo_mismatch`、`invalid_bbo`、`aggTrades parse_error`）一律优先返回退出码 **`1`**（因 PR #51 起每条正常快照均含 `±1%` 字段，生产环境出现 `levels_insufficient` 仅可能是一侧为空或盘口交叉等录制异常）；
   - 无硬异常但存在任意合约 `missing_vision_archive` 或 `missing_agg_archive`（即使仅部分缺失），或当天 `ok + bound_ok == 0` 或 `bbo_ok + bbo_one_sided_ok == 0` 时，一律返回退出码 **`2`**（核验不完整，不算通过，可稍后重跑）；
   - 仅当零硬异常、零归档缺失且深度与 BBO 均至少完成 1 个合约的有效数值核验时，返回退出码 **`0`**。
4. **N8 报告版本绑定与 G5 结算重跑规则**：
   - 核验报告顶层新增 `code_commit` 字段（CLI 依次取 `--code-commit`、`SQP_CODE_COMMIT`、`GITHUB_SHA`、`git rev-parse HEAD`），使代码版本变化自然产生新的 `.rNN.json` 修订版，而同代码同输入继续幂等；幂等命中时 CLI 明确打印“与已有报告相同，未新写”；
   - **G5 结算硬规则**：G5 30 天到期结算时，必须使用唯一冻结的结算代码提交号对全部 30 天重新跑一遍核验，并以该次全量重跑结果作为结算依据；私有存储桶中历次 `.json` / `.rNN.json` 仅作只增审计留痕，**不得按“修订号最大”直接取数**。

## 后果

- 零改动任何冻结文件（决策 0048/0049、`config/`、`registry/`、`.github/`、`STAGE` 均保持原样），零新增第三方依赖；
- 合并进 `main` 后**无需重新部署东京作业**（东京录制继续稳稳钉死在 `815d69d`，30 天计时不受影响），`shadow-depth-verify` 工作流自动使用 `main` 上最新核验代码并自动注入 `GITHUB_SHA`。
