# 0055 接入公有领域美联储 DDP H.15（1962+）并登记 U2 探索段 1962–2015 滞胀与股债双杀压测（T-0010）

- 状态：已接受
- 日期：2026-12-11
- 提出：Antigravity

## 背景

1. **为什么此刻做这件事**：U1 的 G5 结算前置工程（N1–N16 与非 ASCII 合约 UTF-8 修复）已于 PR #58（`a7a9e84`）全部清零，东京区影子作业（`815d69d`）正在独立推进 30 天实测计时（2026-12-08 至 2027-01-06）。所有者明确了两大原则：一是暂不花钱采购商业 ETF 历史数据（继续采用 `$0` 免费预检极致方案），二是用第一性原理把核心策略的关键弱点测透。
2. **`T-0009` 留下的唯一核心盲区**：在 [决策 0047](0047-g4-accepted.md) 之前的 `T-0009`（`u2_proxy_stress`）用 Kenneth French（1926+ 美股）与美国财政部（1990+ 收益率曲线）完成了 1993–2015 股债双槽统一模型压测；但 **1993–2015 几乎全部处于利率单边下行、股债负相关的债券大牛市**。真正会击穿经典股债组合的机制是 **1962–1981 二十年利率单边上行（债券长熊）** 以及 **1968–1982 高通胀滞胀 / 1973–1974 石油危机 / 1979–1982 沃尔克暴力加息下的股债双杀**。
3. **数据源选型与零成本合规性**：
   - FRED 自 2024-06 起禁止将其内容用于软件程序/系统或机器学习开发，已在 [合规文档](../compliance.md) 中禁用；
   - **美联储理事会 DDP H.15**（`federalreserve.gov/datadownload`，公有领域 Public Domain，2026-11-29 核对并于 2026-12-11 实测复核）免费提供回溯至 **1962-01-02** 的每日恒定期限美国国债收益率（10 年期 `RIFLGFCY10_N.B` 16,219 个交易日；3 个月期 `RIFLGFCM03_N.B` 自 1981-09-01 起 11,317 个交易日），条款允许研究、持久存储与实盘使用，与本系统只增存储桶完全兼容；
   - 实测发现 `federalreserve.gov` 会对 Python 默认 `User-Agent` 返回 HTTP 403，改用显式应用标识头 `User-Agent: self-quant-pro/1.0` 后稳定返回 HTTP 200（约 1.0 MB CSV）。

## 选项

- **选项 A（采用）**：正式登记 `registry/sources/fed-h15.toml`，扩展现有 `u2_base` / `pit` / `ipc` / `inventory` / `cli` 与冻结工作流 `.github/workflows/u2-base-sync.yml` 支持 `fed-h15` 只增同步与构建，并登记零自由参数的 U2 探索段压测卡 `T-0010`（`u2_stagflation_stress`，严格 `knowable_time <= 2015-12-31T23:59:59Z`，绝不触碰确认段与金库段）。同步在 `run.py` 增加运行前快照就绪前置检查，防止定时 `trial.yml` 在 `fed-h15` 尚未同步入桶时烧毁 `T-0010`。
- **选项 B**：等待付费商业 ETF 数据源再评估 U2 股债机制。代价：即使付费购买 1993+ 商业 ETF 数据也覆盖不到 1962–1982 滞胀期（因为美国首只 ETF SPY 1993 年才上市），且花钱在先、证伪在后。

## 决定

1. **修改冻结文件**：更新 `.github/workflows/u2-base-sync.yml`，新增 `fed-h15` 手动触发选项及每周三 UTC 02:47 定时同步与构建（沿用既有只增存储桶、零静态密钥、40 位 SHA 钉死与零行情日志约束）。
2. **登记数据源与数据层规则**：
   - 新增 `registry/sources/fed-h15.toml`，登记 `h15-cmt-daily`（1 Mo 至 30 Yr 共 11 条恒定期限日频曲线，明确写明 Public Domain 条款与 T+1 营业日发布滞后）。
   - `src/sqp/data/u2_base.py` 新增 `fed_http_get`（显式 `User-Agent: self-quant-pro/1.0` 与 429/5xx/网络重试）、`parse_fed_h15_csv`（强制校验 `Time Period` 表头、`Unit: Percent:_Per_Year`、`Multiplier: 1`、`RIFLGFCY10_N.B` 存在与重复冲突拦截）、`sync_fed_h15`（入桶前先校验并按 SHA-256 去重）与 `build_fed_h15`（只增写出 `datasets/fed-h15/<dataset>/v1/snapshot_<YYYYMMDD>.rNN.{parquet,sha256.json,inputs.json}`）。
   - **保守时点滞后（`knowable_time`）**：H.15 于次一营业日约美东 16:15 发布前一日收益率。历史日期保守映射为发布日之后的下一个 UTC 零点（周一至周四 `d+2 00:00Z`、周五 `d+4 00:00Z`、周六 `d+3 00:00Z`，使 `2015-12-30` 与 `2015-12-31` 均落在 `2016-01-01+` 之外，严防探索段边界前视）；前向段（`>= 2026-12-01`）强制取 `max(规则时间, 清单 fetched_at)`，缺清单抓取时间立即失败。
   - **跨宇宙隔离与沙箱白名单**：`src/sqp/data/pit.py` 与 `src/sqp/research/ipc.py` 仅允许研究宇宙 `U2` 读取 `fed-h15/<dataset>`（支持 `@YYYYMMDD` 快照锁定），`U1` 读取立即记录拒绝并抛 `AccessRefused`。`src/sqp/data/inventory.py` 与 `src/sqp/cli.py` 同步纳入 `fed-h15`。
3. **运行前快照就绪检查防烧卡（`src/sqp/data/pit.py`、`src/sqp/research/run.py`）**：
   - 新增仅查元数据（不读 Parquet 行）的 `snapshot_datasets_ready` 并在 `run_trial` 写 `started.json` 之前对非盲复现试验卡也执行 `_preflight_readiness`（校验可选字段 `params.required_snapshot_datasets`）。若定时 `trial.yml` 在 `u2-base-sync --source fed-h15` 之前触发，将直接拒绝并保持 `T-0010` 未消耗、未写入 `started.json`。
4. **登记探索段压测卡 `T-0010`（`registry/ledger/trials.jsonl`、`src/sqp/research/studies/u2_stagflation_stress.py`）**：
   - 归属草稿假说卡 `H-0011`、`segment = "exploration"`、`end = "2015-12-31T23:59:59+00:00"`、`verdict = None`、所有输出标注 `proxy_only_not_real_etf = True`，严格不触碰 2016–2023 确认段与 2024+ 金库段。
   - **零自由参数**：逐字沿用 `T-0009` Track S 规范趋势构件（`21/63/252` 日、`20` 日 EWMA `12%` 目标波、`4%` 不交易区间、`21` 日再平衡）与 [决策 0044](0044-g4-unified-model-costs-capacity-and-admission.md) 统一模型参数（单槽上限 `50%`、杠杆上限 `1.0`、`10 bps/yr` 代理费率）。
   - **输出四项硬证据**：① 1990–2015 美联储 H.15 与美国财政部 10 Yr 重叠一致性核对；② 1962–2015 全段及 8 个客观历史体制（含 1962–1981 利率单边上行、1968–1982 滞胀、1973–1974 石油危机、1979–1982 沃尔克加息等）下统一模型、股票单槽、10 年美债单槽与 60/40/纯股/纯债买入持有对比及平均仓位；③ 无风险利率稳健性交叉核对（1962–2015 显式采用 Kenneth French 1M 国库券代理，并附 1982–2015 H.15 3M CMT 与 1993–2015 官方冻结财政部 3M CMT 交叉核对）；④ 54 年双税制（`0%` vs `30%`）× 三闲置现金口径 × 1x/2x 成本容量曲线，并列常规 `2.5%` 派息与高息滞胀 `6.0%` 派息上限压测。

## 后果

- **零额外费用与零新增依赖**：维持 2 个运行依赖（`polars`、`google-cloud-storage`），存储桶增量约 1.5 MB（远低于免费配额）。
- **严格隔离与不干扰 G5**：不触碰 `STAGE`、`config/`、已合并决策、U1 数据或东京区 `815d69d` 影子作业。
- **合并后执行顺序**：所有者在模型 B 签字并合并本 PR 后，先手动触发一次 `u2-base-sync`（`source = fed-h15`），再手动触发 `trial`（`trial = T-0010`）即可拿到 54 年滞胀压测结果；即便未及时触发 `u2-base-sync`，前置就绪检查也会保护 `T-0010` 不被烧毁。
- **边界限制**：`T-0010` 全部结论仍属合成代理探索证据（非真实可交易 ETF，也不替代未来若采购商业 ETF 数据后的 `U2` 确认段/金库段检验）。
