# 0036 G2 验收；STAGE 进入 G3

- 状态：已接受
- 日期：2026-12-02
- 提出：Antigravity，所有者合并即验收

## 背景

G2 从 2026-11-25 开始（决策 0023），时间盒 2 周（至 2026-12-09），今日提前 7 天完成全部交付与验收条件。

### 1. 路线图验收标准与证据

| 验收标准 | 证据 |
|---|---|
| 迁移验收 A（第一半）：从合成数据重算第二代 `finance-research` `H-0001` 结论 + 同一试验重跑指纹一致 | `T-0001` 与 `T-0002`（`repeat_of = T-0001`），2026-11-25 跑通，相关系数 95% 置信区间包含理论值 0.349，重跑指纹逐字节一致（`registry/ledger/trials.jsonl`） |
| 迁移验收 A（第二半）：在第三代从 Binance 原始数据重算第二代 `myquant` `btc-eth-001`（`T0001` / `H0001`）结论 | **`T-0007`（`H-0010`，GitHub Actions run `46889718825`，2026-12-02T13:17:32Z）** 在 Linux 内核低权用户 `sqp-study` 严格隔离沙箱（`isolation = "strict"`）与四联锁盲复现通道下一次跑通，**直接输出 `判定：一致`**（零边界性翻转、零行情数值泄露）。结果对象 `derived/trials/T-0007/result.json`（SHA-256 `160fbe956fb9c06ad4c98ffcaece4ee7f2c6b474c0739aadcf2a5708f3fcf5ce`），报告 `derived/trials/T-0007/report.md`（SHA-256 `c76058213ebf4f2e48e2e3550054c8104f3577dbc6f631a4b28fffa660ee9b95`），输入指纹 `c83b785b35afac8702cb454edaabf5b8fe52c71664da00468c83ed4a986d2980` |
| 一条命令跑试验 → 不可覆盖执行标记 → 自动记账与标准报告 | `sqp trial run` + `.github/workflows/trial.yml`（决策 0025、0031、0033），`tests/test_trials.py`、`tests/test_blind_replication.py`、`tests/test_sandbox.py` 全部验证 |
| 静态检查与分块校验值（决策 0022 移交项） | `src/sqp/checks/research.py`（`research-boundary`，由 `main` 上的 `gate / rules` 强制）；已提交分块均附 `.sha256.json` 并在本地缓存读取时核对 |
| G1 移交三项（第一代导入、数据源条款核对、每日前向数据） | ① `gen1-import` 自 2026-11-25 每日自动导入，截至 2026-12-02 连续 0 缺天（`gex-data` 43 天、`fakeout-backtest` 36 天、`lab-data` 19 天）；② 决策 0034 完成 U2 相关数据源条款核对与登记（US Treasury、Kenneth French、禁 FRED、Tiingo 红线、DDP H.15）；③ 东京 30 分钟录制器连续录满 829 小时（0 缺口，决策 0027、0029），U2 零成本基础源每日/每周定时同步已上线（决策 0035） |
| G2 起必须有真实研究在跑 | 阳性对照 `T-0003`（`H-0006`）通过；候选 A（`T-0004` / `H-0002`）、候选 B（`T-0005` / `H-0003`）及每周慢版本 `H-0009`（`T-0006`）均在探索集按逐年口径完成估计并按预设功效规则处置（决策 0027、0030），未浪费确认集 |

### 2. G2 结束时的复杂度预算（代际传承第 4 节 C）

- **代码规模**：`src/` 共 43 个 Python 文件、**14,556 行**（其中 3,236 行为已提前合入并经独立复审签字的 G3 模块：`calibration.py`、`gates.py`、`u2_base.py`、`inventory.py`；扣除提前抢跑模块后 G0–G2 核心仅 **11,320 行**）；`tests/` 共 36 个文件、**10,398 行**（560 项测试全绿）。
- **运行时依赖**：仅 **2 个**（`google-cloud-storage`、`polars`），显著低于第二代 `finance-research`（约 17,500 行、6 个以上运行时依赖）和 `myquant`（约 15,200 行 TypeScript）。

## 决定

1. G2 全部验收条件满足，`STAGE` 从 G2 进入 G3。
2. 将已完成迁移验收 A 的盲复现对照卡 `registry/hypotheses/H-0010.toml` 状态由 `registered` 更新为 `retired` 并记录 `status_history`（仅改允许变更字段，其余全部保持冻结）。
3. G3 时间盒为 1 周（自本决策合并日起算），聚焦三件事：
   - 依据已在纯合成噪声上跑完的 5,000 轮高精度校准（U1、U2、高相关压力与自动止损开关）及模型 B C6 清单十项确定性门禁，立新决策定稿并冻结 `config/protocol.toml`；
   - 将 G3 验收（纯噪声实际误报率不高于名义水平）经模型 B 独立复核签字；
   - 启动 G4 前置准备（U2 百年零成本基线机制摸底 + 统一模型与成本/容量接口设计）。

## 后果

- 路线图标记 G2 已验收、G3 为当前阶段；代际传承同步更新当前阶段。
- 本次变更不触碰 `config/protocol.toml` 或任何其他冻结文件；G3 规程阈值定稿将在进入 G3 后的下一份独立 PR 中另立决策提交并交模型 B 复审。
