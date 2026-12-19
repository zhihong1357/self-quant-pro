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
- **选项 C（本决定：双重客观证据 AND 门禁 + 单独状态 `non_trading_delisted`）**：仅当“哈希链锚定的 `shadow-exchange-info` 证明已非交易/已过交割时刻”**且**“外部独立 `data.binance.vision` 确认当日无归档或采样时刻及之后全天零成交”两重证据同时成立时，才标记为 `non_trading_delisted` 并从活跃 BBO 分母中排除；活跃合约继续保持 100% 零容忍。

## 决定

### 1. 核验层新增状态 `non_trading_delisted` 与双重防篡改 AND 门禁（`src/sqp/shadow/u1_h0009.py`）

- 为 `DepthCheckStatus` 与 `BboCheckStatus` 新增 `"non_trading_delisted"` 状态。
- 任一合约仅在**同时满足**以下两项独立条件时，才允许标记为 `"non_trading_delisted"`：
  1. **SHA-256 锚定的交易所非交易证据**：读取 `days/YYYY-MM-DD.json` 中 `input_manifests` 指向的 `raw/binance-api/um/shadow-exchange-info/*.jsonl.gz`，**失败即停校验其实际 SHA-256 与 `input_manifests` 完全一致**（缺失或校验和不符一律抛异常中止，绝不降级放行），解析 `/fapi/v1/exchangeInfo` 后确认该合约属于以下之一：`exchangeInfo` 中已移除、`status != "TRADING"`（如 `SETTLING`、`CLOSE`、`DELIVERING`）、或 `0 < deliveryDate <= as_of_ms`。仅当最小合成记录的 `input_manifests` 未包含 `shadow-exchange-info` 键时，才允许回退读取 `risk_controlled.risk_triggers` 中满足 `has_objective_exchange_evidence = true` 且带 `status_non_trading` 或 `delivery_date_reached = true` 的客观证据（**严禁将仍在交易的 `delivery_within_buffer` 纳入排除**）。
  2. **外部独立 Binance Vision 确认（防东京端伪造，严守 fail-closed）**：
     - **严格区分明确 HTTP 404 与临时网络/服务故障**：仅当请求 `data.binance.vision` 明确返回 `urllib.error.HTTPError(code=404)` 时，才视为“Vision 确认无当日归档”；任意 HTTP 5xx/429、连接超时（`TimeoutError`）、连接中断（`URLError`/`HTTPException`/`OSError`）一律视为未证实，**拒绝排除**并回退到原 `missing_vision_archive` / `missing_agg_archive` / `invalid_bbo` 路径。
     - 对 `bookDepth` 深度核验：必须同时满足 `exchangeInfo` 非交易证据与 Vision 明确返回 HTTP 404；若 Vision 存在当日 `bookDepth` 归档或请求报临时错误则拒绝排除、照常核验。
     - 对 `aggTrades` BBO 核验：必须同时满足 `exchangeInfo` 非交易证据，且满足以下二者之一：① Vision 明确返回 HTTP 404；② 对 Vision 返回的当日 `aggTrades` 归档执行**不提前截断的全日扫描**（`scan_to_end = True`），流式读取直至自然文件尾（`scanned_to_eof = True`）、零坏行（`malformed_rows == 0`）、有效成交行 `valid_rows > 0`，且全文件最后一笔有效成交时间满足 `day_start_ms <= max_seen_ts_ms < as_of_ms - max_win`（证明该归档属于 `day_str` 当日 UTC 且从 `as_of_ms - max_win` 直至归档文件尾无任何成交）。若 Vision 当日存在 `>= as_of_ms - max_win` 的任意有效成交、归档跨日/损坏（`valid_rows == 0` 或 `csv.Error`）、含坏行（`malformed_rows > 0`）或未读至文件尾（`scanned_to_eof = False`），**立即驳回排除申请**，回落到既有 `invalid_bbo` / `parse_error` / BBO 核验逻辑。

### 2. 信任边界与威胁模型（Threat Model）

- **防护目标**：防止东京端录制进程故障、局部脚本失真或单一影子数据源被篡改时，将真实仍在交易的活跃合约伪装成“已下架”从而绕过 BBO 硬错误或覆盖率门禁；同时防止 Vision 网络超时/5xx 临时故障或损坏/截断归档被误当成“已证明无交易”。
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
