# 0043 门禁 E：运行器边界输入绑定（E1–E5）、冻结交易日历与工作流自动进程外重放裁决

- 状态：已接受
- 日期：2026-12-03
- 提出：Antigravity（响应[决策 0039](0039-verdict-hardening-and-lrr-guard.md) 门禁 E、模型 B 第 13 轮 §4 E、第 14 轮 §4.1–§4.3 与第 15 轮 §4.2–§4.3 R1–R4），所有者合并即批准

## 背景

[决策 0039](0039-verdict-hardening-and-lrr-guard.md) 与 [决策 0041](0041-gate-d-ewc-variance-floor.md) 已将生产裁决函数本身的统计口径、高阶自相关 `LRR(20)` 与慢变依赖 `EWC(ν=12)` 方差下限全部闭合；但模型 B 第 13 轮复核指出，如果只靠裁决函数自身参数校验而不在**运行器（`src/sqp/research/run.py`）与私有存储桶账本边界**闭合全链路绑定，仍存在 4 类架构级缺口（N2–N5）：

1. **N3（日频删日子）**：临时 14 天自然日缺口与 7 天首尾松弛允许日频策略跳过局部亏损交易日仍通过检查；
2. **N2（同族副本替换）**：仅校验 `1 + len(peer_return_series) + missing == ledger_total` 而不核对每条序列与账本记录的 SHA-256 多重集，允许调用方把 4 条不同历史同族替换成 4 条候选副本把 $N_{\text{eff}}$ 压回 1；
3. **E3（无风险利率与净敞口自报）**：原 `risk_free_series_id` 接受任意非空字符串且未由运行器从冻结基础源实算超额收益；`self_financing_long_short` 未校验每期净敞口；
4. **N4（未接入 `run.py` 唯一裁决入口与进程内自报布尔标记）**：`run.py` 尚未在受保护分段强制调用 `adjudicate_protocol`，且原 `uses_official_repo_protocol` / `uses_official_repo_registry` 属于可被进程内篡改的自报布尔标记。

模型 B 第 14 轮 §4.1–§4.3 与第 15 轮 §4.2–§4.3 进一步明确了门禁 E 的精简边界与硬验收条件：
- **不扩写 E6（进程内 AST 静态规则）**，前提是 **E5 进程外重放裁决** 必须同时满足 R1–R3：
  - **R1（当前 `main` 父进程亲自比对）**：隔离导出提交子进程只负责重算并吐出裁决原文，严禁自报 `"ok": true`；由当前 `main` 上的受信父进程亲自从存储读取 `verdict.json`、`completed.json`、`returns.json`，逐字节比对并核对全部 SHA-256；
  - **R2（核对 `code_commit` 来源）**：导出前硬性执行 `git merge-base --is-ancestor <code_commit> refs/remotes/origin/main`（在试验工作流中并强制等于 `GITHUB_SHA`），拒绝非 `origin/main` 历史的提交；
  - **R3（工作流自动执行）**：在 `.github/workflows/trial.yml` 的“跑试验”之后紧接自动执行 `uv run sqp trial replay --post-run --expected-commit "$EXPECTED_COMMIT" -- "$TRIAL"`，凡受保护普通分段试验重放不一致即令任务失败；
- **明示 §4.3 & R4 完整信任边界**：逐项列出当前仍由低权沙箱内研究代码计算并上报的全部裁决输入（收益、压力成本与倍数、参数扰动、PBO、净敞口、卡内多臂序列）及后续演进路线；
- **不塞入决策 0030 前向规则**：`segment == "forward"` 在决策 0030 冻结计划最短前向长度与单次锁之前继续保持关闭。

## 选项

- **选项 1（只补裁决函数字段，不接工作流自动重放）**：无法满足模型 B 第 14/15 轮“用自动进程外重放替代 E6”的硬前提。
- **选项 2（推荐，本决策采纳）**：一次性在运行器边界、存储账本与试验工作流闭合 **E1–E5 + R1–R3 自动进程外提交重放裁决 + R4 完整信任边界**，移除临时缺口/松弛参数，保持前向裁决关闭与零新增第三方依赖。

## 决定

1. **解锁并更新 4 份冻结文件（严禁改动任何宇宙分段起止日期或暴露声明）**：
   - **`config/protocol.toml`**（更新后 SHA-256：`afc33893ac0bb580b86ccfd205a166dc1d5d3947da30aaaf133d758f6e7389cb`）：
     - **移除**决策 0039 留下的 4 个临时兜底参数：`max_calendar_gap_days_floor`、`max_calendar_gap_period_multiplier`、`max_segment_boundary_slack_days_floor`、`max_segment_boundary_slack_period_multiplier`（加载器对上述旧键显式报错拒绝）；
     - **新增**冻结参数：`require_exact_trading_calendar = true`（E1）与 `max_self_financing_abs_net_exposure = 0.01`（E3，每期绝对净敞口上限 1%）。
   - **`registry/universes/U1.toml`**（更新后 SHA-256：`4d1a5115e5a610bd17ddbf5caf321543cce8e3c302b552faa464024a85117c14`）与 **`registry/universes/U2.toml`**（更新后 SHA-256：`bb0130042ca41f98c08eb505df32b45fd77b1bfe10fa7d9f094571aec1548ec0`）：
     - 原样保留全部 `[segments.*]` 与 `[exposure]`，仅新增冻结的 `[calendar]`（`U1`: `"crypto_utc_daily"`，`U2`: `"nyse_trading_days"`）与唯一 `[risk_free]` 基准（均为 `series_id = "us_treasury_3m_cmt"`、`dataset = "datasets/us-treasury/ust-par-yield-curve/v1"`、`column = "3 Mo"`、`day_count = 365.0`、`max_staleness_days = 10`；U1 加密多空永续仍走 `self_financing_long_short`，但任何非自融资方向性 U1 策略同样必须跑赢 3M 美国国债，防止类无风险稳定币收益伪装超额）。
   - **`.github/workflows/trial.yml`**（更新后 SHA-256：`f97c224b1450be244a174a61e3ea099936e58b6408c63360038878c96ace18ca`）：
     - 为 `actions/checkout` 增加 `fetch-depth: 0`（确保 `git merge-base --is-ancestor` 具备完整 `refs/remotes/origin/main` 祖先历史）；
     - 在“跑试验”之后紧接新增必跑步骤“受保护分段进程外重放验真（门禁 E5 / R3）”：`uv run sqp trial replay --post-run --expected-commit "$EXPECTED_COMMIT" -- "$TRIAL"`（其中 `EXPECTED_COMMIT` 绑定 `${{ github.sha }}`），受保护普通分段试验重放失败即令工作流报错终止。

2. **落地 E1（逐日/逐期精确冻结交易日历，`src/sqp/research/calendar.py` & `verdict.py`）**：
   - 固化 `crypto_utc_daily`（逐自然日，年化 365）与 `nyse_trading_days`（按 NYSE Rule 7.2 法定节假日 + 1993–2025 全部 11 个非常规全天休市日；与 `exchange_calendars` 4.13.4 XNYS 逐日对照 1993–2026 共 8,539 天 0 差异，U2 确认段 2016–2023 精确 **2,012 个交易日**，年化 252）；
   - 支持 `daily`、`weekly`（各 ISO 周最后交易日）、`monthly`（各自然月最后交易日）三种标准频率并强制校验 `periods_per_year`；有界分段 `return_dates` 必须与冻结交易日历**逐元素完全相等**（零删日、零缺口、零首尾松弛）。

3. **落地 E2（存储账本候选与同族收益序列 SHA-256 多重集硬核对）**：
   - `run.py` 为每次受保护普通试验留存 `derived/trials/<T>/returns.json`，并在 `ledger/trials/<T>.completed.json` 记录 `returns_sha256`、`intra_card_peer_returns_sha256`、`peer_returns_sha256`、`peer_trials_included` 与 `adjudicated_at`；
   - `adjudicate_protocol` 必传 `trial_id` 与 `store`，直接校验 git 试验账本 `registry/ledger/trials.jsonl` 与存储账本 `ledger/trials/<T_p>.completed.json` 的卡指纹与序列哈希：所有同 `(universe, segment)` 已完成同族收益序列的现算 SHA-256 **多重集**必须与存储账本记录完全一致（不多、不少、不重复、不可替换为副本或伪造序列），不同频率同族验证存储完整性后按规程保守计为独立缺失试验；重放时同样核对候选序列自身哈希。

4. **落地 E3（运行器实算超额收益与自融资净敞口 ≤ 1% 强校验）**：
   - `excess_over_risk_free`：研究代码禁止提交预扣无风险利率后的 `returns`，只能提交 `total_returns` 与 `stressed_cost_total_returns`；运行器在沙箱外直接从 `store` 读取宇宙卡登记的冻结无风险利率 Parquet 分块（逐块校验 `.inputs.json` 与 `.sha256.json`，活跑按年度取最新已提交修订 `rNN`，重放按 `rf_part_hashes` + `rf_inputs_sha256` 锁死原始不可变分块），严格按上一期末可知利率（`obs_date <= d_{i-1}` 且 `knowable_time <= d_i 00:00:00Z`，停更上限 10 天）计提并相减得出超额收益，同时记录 `rf_inputs_sha256`；`adjudicate_protocol` 强制校验 `risk_free_series_id` 精确匹配宇宙卡唯一登记值且附合法 64 位 `rf_inputs_sha256`；
   - `self_financing_long_short`：研究代码必须提供每期 `net_exposures`，`adjudicate_protocol` 强制校验 `max(|e|) <= 0.01`（1%）并记录 `net_exposures_sha256`（且严禁携带任何 `risk_free_series_id`）。

5. **落地 E4（`run.py` 唯一受保护裁决入口与 `sqp check` 结论指纹规则）**：
   - `Outcome` 新增可选字段 `adjudication: dict | None = None`（`ipc.py` 沿用严格内置类型与字节/节点上限校验）；
   - `run.py` 对受保护普通分段（`confirmation` / `vault`，`mode == "standard"`）前置校验仓库根目录与官方冻结代码仓库一致，**继续在前置阶段直接拒绝 `segment == "forward"`（不消耗试验卡）**；运行结束后**严禁研究代码自报 `Outcome.verdict`**（非空即报错），强制通过 `verdict.adjudicate_protocol`（零 `repo_root` / `protocol_path` 覆盖参数，且硬性校验 `stressed_cost_multiplier >= max(规程下限, 假说卡下限)`）出裁决，将 `derived/trials/<T>/returns.json` 与 `derived/trials/<T>/verdict.json` 写入私有存储桶，并将全部指纹写入 `completed.json`（公开日志只打印对象名、指纹与固定判定词，绝不泄露数值）；盲复现通道（`mode == "blind_replication"`）保持原样兼容；
   - `src/sqp/checks/registry.py` 与 `src/sqp/checks/history.py` 新增规则 `hypothesis-adjudication`：允许已注册假说卡在状态变更时附非数值的 `[adjudication]` 指纹表（禁含任何 `derived_forbidden_keys`），并强制所有非合成 `status = "confirmed"` 假说卡必须附完整 `[adjudication]`（引用 `trials.jsonl` 中同假说、受保护分段、普通模式的 `trial_id`，`verdict = "通过"`，以及 `verdict_sha256`、`returns_sha256`、`protocol_sha256`、`adjudication_inputs_sha256`、`code_commit`）。

6. **落地 E5 与工作流自动进程外提交重放（R1–R3 替代 E6，`src/sqp/research/replay.py`、CLI & `.github/workflows/trial.yml`）**：
   - `ProtocolVerdict` 移除进程内自报布尔标记（`uses_official_repo_protocol` / `uses_official_repo_registry`），改为完整输出全部输入文件与序列内容哈希：`protocol_sha256`、`hypothesis_card_sha256`、`universe_card_sha256`、`inherited_trials_sha256`、`trials_ledger_sha256`、`returns_sha256`、`return_dates_sha256`、`stressed_cost_returns_sha256`、`peer_returns_sha256`、`rf_inputs_sha256`、`net_exposures_sha256`、`code_commit` 及总输入指纹 `adjudication_inputs_sha256`；
   - **R2（代码来源硬核对）**：`replay_trial` 导出前强制执行 `git merge-base --is-ancestor <code_commit> refs/remotes/origin/main`（工作流中同时强制 `code_commit == GITHUB_SHA`），任何非 `origin/main` 历史上的提交立即拒绝；
   - **R1（父进程独立验真，不信任子进程自报）**：子进程通过 `git archive <code_commit>` + `env -i ... python -I -B`（显式前置并断言 `verdict.__file__` 与 `official_repo_root()` 落于导出提交目录）启动，**不读 `verdict.json`、不输出 `"ok": true`**，仅重算并输出规范 `verdict.json` 原文字节（`verdict_bytes_b64`）；由**当前 `main` 上的父进程**亲自从 `store` 读取 `verdict.json`、`completed.json`、`returns.json`，逐字节断言重放原文与存档 `verdict.json` 完全一致，并亲自核对 `verdict_sha256`、`returns_sha256`、`return_dates_sha256`、`stressed_cost_returns_sha256`、`adjudication_inputs_sha256`、`protocol_sha256`、`rf_inputs_sha256`、`net_exposures_sha256` 与 `peer_returns_sha256`；
   - **R3（自动执行）**：`.github/workflows/trial.yml` 在每次“跑试验”后自动运行 `uv run sqp trial replay --post-run --expected-commit "$EXPECTED_COMMIT" -- "$TRIAL"`（指定单卡时若为受保护普通分段必验真、非受保护分段自动跳过；定时/留空批量运行时自动扫描本次提交完成的全部受保护普通分段试验逐一验真，且发现已开始却缺 `completed.json` 时报错）。由此完整兑现第 14/15 轮“以自动进程外重放替代 E6”的硬前提。

7. **明示当前完整信任边界（模型 B 第 14 轮 §4.3 & 第 15 轮 R4）**：
   - 在本决策及当前 G4 架构下，低权沙箱（`sqp-study`，决策 0033）确保研究代码无法触碰受信运行器、云凭证与未授权数据，而以下由研究代码按 `PointInTime` 时点数据计算后经窄通道 IPC 上报给运行器的全部裁决输入，运行器目前只校验其格式、口径、日历与下限（如 `stressed_cost_multiplier >= max(规程下限, 假说卡下限)`、`max(|net_exposures|) <= 1%`），尚不能在运行器内脱离研究代码从持仓逐笔重算验证其内部计算真实性：
     1. 策略逐期主收益序列（`total_returns` 或自融资 `returns`）；
     2. 压力成本收益序列（`stressed_cost_total_returns` / `stressed_cost_returns`）与压力成本倍数 `stressed_cost_multiplier`；
     3. 参数扰动结论符号保持标记 `param_perturbation_sign_preserved` 与回测过拟合概率 `pbo`；
     4. 自融资多空每期净敞口序列 `net_exposures`；
     5. 单张多臂试验卡内一同提交的各参数臂收益序列（`intra_card_peer_returns` / `intra_card_peer_total_returns`）——由于同卡各臂一次性由研究代码交回，运行器无法独立核实它们确实来自不同参数组合（属于卡内的 N2 同类边界，同样依赖独立代码审查）。
   - 运行器将上述全部输入连同时点输入分块指纹 `inputs_sha256`、代码提交号 `code_commit` 及全套裁决输入哈希永久绑定入不可变私有存储桶账本，确保任何独立审查者可严格追溯“同一份经独立审查并由所有者合入 `main` 的代码 + 同一份不可变时点数据 → 同一份可自动进程外重放的裁决”；在演进前，每份进入受保护分段的研究代码本身仍须经独立模型审查与所有者合并签字（规则 12）。
   - **后续演进计划**：下一步先在运行器侧直接按收到的卡内各臂序列计算 `pbo`（成本低、立即收口）；参数扰动与成本加压随 G4 统一成本模型一并迁入受信运行器；若未来进入 G5/G6 统一模型全自动流水线，再演进为由受信运行器直接从持仓表逐笔重算收益与净敞口。

## 后果

- 本决策经模型 B 第 16 轮复核签字并合入 `main` 后，[决策 0039](0039-verdict-hardening-and-lrr-guard.md) 确立的 **门禁 E** 正式关闭（此前门禁 D 已由[决策 0041](0041-gate-d-ewc-variance-floor.md)关闭、门禁 B′ 已由[决策 0042](0042-u2-slot-historical-names-and-b-prime.md)关闭）；系统此后具备出具真实数据确认/金库受保护分段裁决的完整可审计底座（前向分段仍待决策 0030 落地后再开启）。
- `docs/protocol.md` 第 3、5 节同步更新为门禁 D、E 全部闭合后的正式口径。
- 每次 `trial.yml` 执行受保护普通分段试验后会自动触发 `sqp trial replay --post-run` 由当前 `main` 父进程独立逐字节验真；任何篡改 `verdict.json`、`returns.json`、同族序列、无风险利率分块、非 `origin/main` 提交或运行期内存改阈值的行为均会被自动拦截并使工作流失败。
