# 0057 G5 盘口核验与结算审计对已下架非交易合约的双重客观排除规则

- 状态：已接受
- 日期：2026-12-18
- 提出：Antigravity（由 2026-12-18 例行周度盘口体检运行 `50320851536` 提前发现并立项；补充 [决策 0051](0051-g5-step2b-bbo-strength-coverage-n2-n5-settlement.md)、[决策 0052](0052-g5-step2c-per-symbol-bbo-n11-and-settlement-timing-n12.md) 与 [决策 0054](0054-g5-n15-pinned-settlement-commit-and-ledger-registration.md)；零改动任何冻结文件、工作流、`config/`、`registry/`、`STAGE`、已合并决策或东京区部署代码；合并即批准）

## 背景

1. **例行周度体检提前揪出结算假红叉（2026-12-18，Actions 运行 `50320851536`）**：
   - 对 2026-12-16 调仓日执行 `shadow-depth-verify` 时，全部正常交易合约的 `live_quotes` 核验保持 `BBO无效 0`、`缺成交归档 0`、`解析失败 0`、`窗口无成交 0`；
   - 但 `orderbook_depths` 比 `live_quotes` 多出 2 个合约，且在 `bookDepth` 报 `缺公开归档 2`、在 `aggTrades` 深度盘口核验报 `BBO无效 2`。
2. **根因确认（交易所正常下架，非东京录制故障）**：
   - 核查东京冻结版本 `815d69da1dc2b44c4c46f7cd02e6dfdf9fc81c40` 记录的 `2026-12-16` 影子日报与 `exchangeInfo` 证据：这 2 个合约已于 `2026-12-14` 进入交易所 `SETTLING` 状态且已过官方交割/下架时间（`delivery_date_reached = true`），挂单簿已清空/单侧残留过期档位，币安实时 `bookTicker` 与 `data.binance.vision` 当日 `bookDepth`/`aggTrades` 均不再产出。
   - **为什么冻结轨仍探测了它们**：按 [决策 0046](0046-u1-delisting-risk-control-and-g5-spread-measurement.md)，`risk_controlled` 轨已提前 72 小时清仓退出这些下架合约（且对后续 72 小时内即将下架合约也提前清仓），但作为对照基准的 `frozen_t0006` 轨不带 `exchangeInfo` 退市过滤，其持仓/调仓目标集合 `depth_targets` 在调仓日仍会向 `/fapi/v1/depth` 请求这些已进入 `SETTLING` 状态的旧持仓合约。后续 12 月 23 日、30 日及 1 月 6 日调仓日均会稳定复现同一现象。
3. **不修补的后果**：
   - 现有 `u1_settlement.py` 对 `invalid_bbo`（硬错误）与 `missing_agg_archive`（缺归档）实行严格零容忍（`> 0` 即整份 30 天审计判未通过）。若不在 `g5_settlement_commit` 登记前修补核验与结算分类逻辑，2026-12-24 演练与 2027-01-07 正式结算必定被这些已下架空挂单簿触发假失败。
   - 得益于 [决策 0054](0054-g5-n15-pinned-settlement-commit-and-ledger-registration.md) 的“先演练、后登记”规则，`g5_settlement_commit` 尚未写入 `registry/ledger/approvals.jsonl`，当前正是演练前修补离线核验与审计代码、且**完全不触碰东京区 `815d69d` 跑表任务**的合法窗口。

## 选项

- **选项 A（不改代码）**：12-24 演练与 01-07 正式结算必因已下架合约的 `invalid_bbo` 假失败，无法完成有效成本核验。
- **选项 B（直接忽略全部 `invalid_bbo` 或放宽硬错误容忍）**：**拒绝**——会打开严重造假与漏报漏洞，真实活跃合约的录制异常或接口故障会被静默放过。
- **选项 C（本决定：三重防篡改门禁 + 单独状态 `non_trading_delisted`）**：仅当“全链日报哈希链完整”、“SHA-256 锚定的 `shadow-exchange-info` 存在明确正向非交易/已过交割时刻记录”**且**“外部独立 `data.binance.vision` 的 `bookDepth` 与 `aggTrades` 双端点均明确返回 HTTP 404”同时成立时，才标记为 `non_trading_delisted` 并从活跃 BBO 分母中排除；活跃合约继续保持 100% 零容忍。

## 决定

### 1. 核验层新增状态 `non_trading_delisted` 与三重严格防篡改门禁（`src/sqp/shadow/u1_h0009.py`）

- 为 `DepthCheckStatus` 与 `BboCheckStatus` 新增 `"non_trading_delisted"` 状态。
- 任一合约仅在**同时满足**以下三项严格条件时，才允许标记为 `"non_trading_delisted"`：
  1. **全链路日报哈希链前置校验（单日核验与结算审计一视同仁）**：`verify_shadow_day_against_vision` 在信任任何 `input_manifests`、`orderbook_depths`、`live_quotes` 或 `risk_triggers` 之前，**强制先调用 `load_shadow_history(store)` 校验完整影子历史 SHA-256 哈希链**（逐日校验 `prev_hash`、`hash` 及文件名与记录体 `day` 一致）；任一日报或前序链被篡改（即便同时伪造了匹配 SHA-256 的原始文件）一律立即抛异常中止。
  2. **SHA-256 锚定的明确正向交易所非交易记录（唯一数据源、严格白名单与日期一致性，拒绝无原始凭证回退）**：
     - 必须读取 `days/YYYY-MM-DD.json` 中 `input_manifests` 指向的唯一 `raw/binance-api/um/shadow-exchange-info/*.jsonl.gz`，**失败即停校验实际 SHA-256 与清单完全一致**（多键、缺失、校验和不符、非单行、路径非 `/fapi/v1/exchangeInfo`、非 200、重复合约或空响应体一律抛异常中止）。若记录不含 `shadow-exchange-info` 清单键（例如未挂原始凭证的合成记录），**绝不回退信任未经原始时间戳复验的 `risk_triggers` 布尔值**，直接返回空排除集（fail-closed）。
     - 解析 `/fapi/v1/exchangeInfo` 时对 `deliveryDate` 与 `onboardDate` 先做严格原生整数校验（拒绝布尔值、浮点数、字符串与 `null`），再要求该合约**明确存在于响应中**且满足以下二选一正向证据：
       ① `status` 严格命中终止状态白名单 `NON_TRADING_DELISTED_STATUSES = {"DELIVERING", "DELIVERED", "SETTLING", "CLOSE"}`；
       ② 通过共享日期一致性校验 `has_valid_expired_delivery`：`onboardDate` 与 `deliveryDate` 均为严格整数毫秒且满足 `1_500_000_000_000 <= onboardDate < deliveryDate <= as_of_ms`，**且** `status` 不属于已知非终止冲突状态集合 `NON_TERMINAL_CONTRACT_STATUSES = {"PENDING_TRADING", "TRADING", "PRE_DELIVERING", "PRE_SETTLE", "TRADING_HALT", "TRADING_CANCEL_ONLY"}`（依据 Binance USDS-M 公开接口定义文档 `Last modified on December 9, 2026`，2026-12-19 实测核验）。
     - 列表缺席、`status` 缺失/`null`/空白/`UNKNOWN`/未识别枚举（无合法过期日期时）、`onboardDate` 缺失或 `deliveryDate <= onboardDate`、以及任意非终止状态与过期日期冲突均严格拒绝（fail-closed 视作活跃合约）。
  3. **外部独立 Binance Vision 明确 HTTP 404 门禁（有归档即绝不排除，临时故障一律 fail-closed）**：
     - **严格区分明确 HTTP 404 与临时网络/服务故障**：仅当请求 `data.binance.vision` 明确返回 `urllib.error.HTTPError(code=404)` 时，才认定该端点当日无公开归档；任意 HTTP 5xx/429、连接超时（`TimeoutError`）、连接中断（`IncompleteRead`/`URLError`/`HTTPException`/`OSError`）一律拒绝排除并回落原失败路径。
     - **双端点互证，有归档即不排除**：无论调仓日还是非调仓日，必须**同时**确认 `bookDepth` 返回明确 HTTP 404 **且** `aggTrades` 返回明确 HTTP 404（非调仓日仅在候选非交易合约的 `aggTrades` 返回 404 时才追加探测 `bookDepth`，对全部活跃合约零额外请求）。只要任一公开归档存在（HTTP 200——无论当日成交稀疏、短时静默、半截、混日或损坏），**一律拒绝标记 `non_trading_delisted`**，强制按活跃合约走完整 `invalid_bbo` / `parse_error` / BBO 核验门禁；同时 `scan_agg_trades_exogenous` 保留 `csv.Error` 等异常的 fail-closed 拦截。

### 2. 信任边界与威胁模型（Threat Model）

- **防护目标**：防止单日核验或结算审计信任被篡改的日报/清单；防止不完整 `exchangeInfo` 列表或低流动性短时无成交的活跃合约被误排除；防止东京端录制故障或单源伪造退市绕过 BBO 硬错误门禁；防止 Vision 网络超时/5xx 临时故障或损坏/混日归档被误当成“已证明无交易”。
- **明确不承诺的边界**：`exchangeInfo`（币安实时接口）与 Binance Vision（币安公开历史归档站）虽是不同基础设施与发布通道，但均隶属 Binance 生态，并非两个相互独立的运营主体。本规则不承诺防范 Binance 两个数据系统同时发生整体异常、共同错误或协调性失真；若未来发生跨通道共同失真，应通过人工审计私有结算报告中的 `excluded_non_trading_snapshots` 清单与外部交易所公告复核。

### 3. 结算审计与 CLI 展示（`src/sqp/shadow/u1_settlement.py`、`src/sqp/cli.py`）

- `audit_g5_bbo_settlement` 将 `status == "non_trading_delisted"` 的快照单独剥离：
  - 不计入活跃合约的 `hard_errors`、`missing_archives`、三分位/端点分组覆盖率与偏差分母及单合约检验；
  - 全部活跃合约继续维持既定严格门禁（`hard_errors == 0`、`missing_archives == 0`、三分位及分端点覆盖率与偏差门禁、单合约门禁、以及活跃样本归零即触发 `zero_bbo_snapshots` 失败）；
  - 私有结算报告 JSON 显式留痕 `excluded_non_trading_count` 与 `excluded_non_trading_snapshots`（含 `day`、`symbol`、`source`、`detail`）；
  - 公开 CLI 与 GitHub Actions 日志严格遵守规则 3，仅输出整数计数 `已下架跳过 N`，零行情数值。
- `sqp shadow verify-depth` 同步打印各段 `已下架跳过 N`，并仅对活跃合约应用零通过不完整检查（若当日全部合约均为已下架、零活跃通过样本仍返回退出码 `2`，防止空过）。

### 4. 更新 G5 候选结算提交号（继续遵循“先演练、后登记”）

- 本 PR 合并进 `main` 后的合并提交号取代原 PR #59 的 `a55be1d...`，成为 2026-12-24 演练的候选结算提交号（`expected_commit`）。
- 严格维持 [决策 0054](0054-g5-n15-pinned-settlement-commit-and-ledger-registration.md) 纪律：本 PR **不向 `registry/ledger/approvals.jsonl` 写入 `g5_settlement_commit`**，仍须待 2026-12-24 真实 16 天演练（`2026-12-08` 至 `2026-12-23`）全绿后，再开 1 行小 PR 正式登记。

## 后果

- 零改动任何冻结文件、`config/`、`.github/workflows/`、`registry/`、`STAGE`、已合并决策或第三方运行依赖（仍为 2 个）；
- 严守 [决策 0052](0052-g5-step2c-per-symbol-bbo-n11-and-settlement-timing-n12.md) 第 3 条：**绝不重跑 `setup-shadow-u1.sh`，也绝不重新部署东京区 Cloud Run 作业**，东京影子作业全程锁定在 `815d69da1dc2b44c4c46f7cd02e6dfdf9fc81c40` 推进 30 天连续计时；
- 本 PR 合并后可先对 `2026-12-16` 重跑一次 `shadow-depth-verify` 实证 `BBO无效` 与 `缺公开归档` 均归零（转为 `已下架跳过 2`），随后按计划于 2026-12-24 使用本 PR 合并提交号执行首次完整演练。
