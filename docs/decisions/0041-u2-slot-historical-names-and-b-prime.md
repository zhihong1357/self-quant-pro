# 0041 关闭 U2 下载日线前硬门禁 B′：补齐 64 族官方历史指数全名与 4 项选品器加固

- 状态：已接受
- 日期：2026-12-03
- 提出：Antigravity（在下载任何 U2 ETF 日线价格数据之前，逐项落实模型 B 第 14 轮独立复核 §3.2 确立的硬门禁 B′-1 至 B′-5），所有者合并即生效

## 背景

1. [决策 0040](0040-u2-12-slot-membership-freeze.md) 冻结了 `config/u2_slots.toml`（12 槽位、64 基准族），正式关闭决策 0038 条件 B，并按模型 B 第 14 轮复核（`review_result_b14_final_pr41_pr42.md` §3.2）立下**下载第一份 U2 ETF 日线价格前的新硬门禁 B′（B′-1 至 B′-5）**。
2. 截至本决策提交之日，仓库与私有存储桶**仍未下载任何 U2 ETF 日线价格数据**（`frozen_before_etf_download = true`），所有补齐工作仍严格处于“看价格数据之前”。
3. 若不关闭 B′：2016 年 4 月前跟踪 Lehman / Barclays Capital / Barclays / iBoxx 旧名指数的美债、TIPS 与投资级信用债 ETF（SHY、IEI、IEF、TLH、TLT、TIP、LQD）及商品旧名指数（DJ-AIG、GSCI、Deutsche Bank Liquid Commodity Index 等）将在整个探索段（1993–2015）选不出龙头；带 `®`/`™`/`℠` 商标符号的招股书指数名无法匹配；仅填 `benchmark_family` 却不填 `benchmark_index_name` 可绕过精确名称检查；元数据中混入 1990 年封闭式基金会导致整次运行中止；元数据分段漏掉 1 个工作日会导致在任龙头被静默强制切换。

## 决定

依据本决策正式解锁并更新冻结配置文件 `config/u2_slots.toml`（升级至 `version = 2`，新 SHA-256：`5eb612f4c4adb5c7c868f56122b164442f54631c7dfd6a3ab6a64091d6f80e78`），配套加固 `src/sqp/data/u2_slots.py` 与 `tests/test_u2_slots.py`，**严格做到不新增基准族（仍精确 64 族）、不调整任何槽位归属（仍精确 12 槽）**：

### 1. B′-1：为现有 64 个基准族补齐 1993 年以来经 SEC 文件或指数商公告证实的官方历史名称

修改文件：`config/u2_slots.toml`（`[benchmark_index_names]`）。全部新增名称均对应同一经济基准族的品牌更迭或 SEC 招股书官方全称，具体证据如下：

| 覆盖基准族 | 历史更名脉络（1993–2026） | 公开权威证据（SEC 文件 / 指数商官方公告） |
|---|---|---|
| `bloomberg_us_treasury_1_3y` / `3_7y` / `3_10y` / `7_10y` / `long`（含 2016 前 TLH 10–20y 长债）/ `20_plus_y` / `bloomberg_us_tips` / `bloomberg_us_corporate_ig` | **Lehman Brothers**（1993–2008-11）→ **Barclays Capital**（2008-11–2012-03）→ **Barclays**（2012-03–2016-08）→ **Bloomberg Barclays**（2016-08-24–2021-08-23）→ **Bloomberg**（2021-08-24 起），含 iShares 招股书 `U.S. X-Y Year Treasury Bond Index`、`(Series-L)` 与 `U.S. Treasury Inflation Notes Index` 等官方全称 | iShares Trust SEC Form 497（2005，`000119312505206890/d497.htm`）、Form 485APOS（2006，`000119312506148997/d485apos.htm`）、ProShares Form 485APOS（2007，`000119312507136450/d485apos.htm`）、iShares Form N-CSRS（2017，`000119312517338652/d451005dncsrs.htm`，载明 2016-04-01 SHY/IEI/IEF/TLH/TLT 由 Barclays 切往 ICE 及 TIPS Series-L 名称）、Bloomberg 官方公告（2020-11-09 / 2021-08-24） |
| `ice_us_treasury_1_3y` / `3_7y` / `7_10y` / `10_20y` / `20_plus_y` / `ice_us_inflation_linked_treasury` / `ice_bofa_us_corporate_ig` | **Merrill Lynch** → **BofA Merrill Lynch** / **The BofA Merrill Lynch** / **Bank of America Merrill Lynch**（2009–2017-10）→ **ICE BofAML**（2017-10-20–2019-12-31）→ **ICE BofA**（2020-01-01 起） | PIMCO ETF Trust SEC Form N-CSR（2012，`000119312512377618/d370810dncsr.htm`）、PowerShares SEC Form 497（2017，`000119312517347759/d482784d497.htm`，载明 ICE 于 2017-10-20 完成收购并更名为 `ICE BofAML`）、SEC Form N-CSR（2019，`000168386319001997/f1666d1.htm`）及多家基金 2020-01-01 更名披露 |
| `ftse_us_treasury_1_3y` / `3_10y` / `long` / `ftse_us_tips` | **Salomon Brothers**（1998 前）→ **Salomon Smith Barney**（1998–2003）→ **Citigroup**（2003–2018）→ **FTSE**（LSEG 2017 收购、2018 更名） | LSEG / FTSE Russell 官方历史文献（2024-08-05，《Eight things you probably didn't know about the FTSE World Government Bond Index》）及 SEC Form N-CSRS（2013，`000119312513201842/d520540dncsrs.htm`） |
| `markit_iboxx_usd_liquid_ig` | **GS $ InvesTop Index** / **Goldman Sachs InvesTop Index**（LQD 2002–2007）→ **iBoxx $ Liquid Investment Grade Index**（2007 起）→ **Markit iBoxx $ / USD Liquid Investment Grade Index**（Markit 2007-11 收购 iBoxx 后） | iShares Trust SEC Exhibit 99.d2（2011，`000119312511185983/dex99d2.htm`，载明 `iShares iBoxx $ Investment Grade Corporate Bond Fund (formerly known as iShares GS $ InvesTop Corporate Bond Fund)`）与 ProShares Form 485APOS（2007，`000119312507136450/d485apos.htm`） |
| `london_gold_pm_fix` / `lbma_gold_price` | **London P.M. Fix** / **London Gold Fix**（GLD/IAU 2004–2015-03-19）→ **LBMA Gold Price PM**（2015-03-20 起由 ICE Benchmark Administration 接管） | SPDR Gold Trust SEC Exhibit 4.1.5（2015-03-20，`000119312515099427/d893578dex415.htm`）、Form 10-K（2015，`000119312515387033/d62404d10k.htm`）及联邦公报（Vol. 80, No. 57, 2015-03-25） |
| `dbiq_optimum_yield_diversified_commodity` | **Deutsche Bank Liquid Commodity Index - Optimum Yield (Diversified) Excess Return**（DBC 2006–2010-12-31）→ **DBIQ Optimum Yield Diversified Commodity Index Excess Return / Total Return**（2011-01-01 仅改名、公式不变） | Invesco DB Commodity Index Tracking Fund SEC FWP（2020，`000119312520124799/d890988dfwp.htm`，载明 2011-01-01 改名且底层公式与历史完全一致）与 Form 424B3（2019，`000119312519230881/d797044d424b3.htm`） |
| `bloomberg_commodity_index` | **Dow Jones-AIG Commodity Index**（1998–2009-05-07）→ **Dow Jones-UBS Commodity Index**（2009-05-07–2014-07-01）→ **Bloomberg Commodity Index**（2014-07-01 起） | UBS / Bloomberg 指数更名公告及 PIMCO/基金 SEC 披露 |
| `sp_gsci` | **Goldman Sachs Commodity Index** / **GSCI**（1991–2007-02）→ **S&P GSCI**（2007-02-06 S&P 收购后） | Goldman Sachs & Standard & Poor's 2007-02-06 收购公告 |
| `thomson_reuters_crb` | **Commodity Research Bureau Index** / **Reuters/CRB** → **Reuters/Jefferies CRB**（2005）→ **Thomson Reuters/Jefferies CRB**（2008）→ **Thomson Reuters/CoreCommodity CRB**（2013）→ **Refinitiv/CoreCommodity CRB**（2019）→ **FTSE/CoreCommodity CRB**（LSEG 更名） | SEC Form S-1（2010，`000095012310010362/v54952orsv1.htm`）与 LSEG 官方更名清单（`benchmark-and-indices-rebrand-list.pdf`） |
| `sp_500` / `sp_1500` / `sp_600` / `sp_600_value` / `sp_developed_ex_us_bmi` / `sp_emerging_bmi` | **Standard & Poor's 500 Composite Stock Price Index**、**S&P SuperComposite 1500**、**S&P SmallCap 600/BARRA Value**（2000–2005）→ **S&P/Citigroup SmallCap 600 Value**（2005–2008）→ **S&P SmallCap 600 Value**；**S&P/Citigroup World ex-U.S. BMI** / **S&P/Citigroup Emerging Markets BMI** → **S&P BMI** | iShares Trust SEC Form 8-A（2005，`000119312505233391/d8a12ba.htm`）与 Target Portfolio Trust SEC Form N-CSRS（2009，`000119312509141771/dncsrs.htm`） |
| `dow_jones_us_large_cap` / `dow_jones_us_small_cap` / `dow_jones_us_select_reit` / `wilshire_us_reit` | **Dow Jones Wilshire** 合作期（2004-04–2009-03-31：`Dow Jones Wilshire Large-Cap / Small-Cap / REIT Index`）于 2009-04-01 分拆为 **Dow Jones U.S. ...** 与 **Wilshire US ...**；Wilshire 2021-06–2026-03 曾冠名 **FT Wilshire** | PIMCO 官方基金披露（载明 2009-04-01 前 `Dow Jones U.S. Select REIT` 原名 `Dow Jones Wilshire REIT`）与 SPDR/Wilshire 公开历史 |
| `msci_us_investable_market_real_estate` / `ftse_nareit_all_equity_reits` / `msci_*` / `crsp_*` / `ftse_*` | VNQ 2018-02 至 2018-07 官方过渡指数 `MSCI US Investable Market Real Estate 25/50 Transition Index`；2006-03 前 `NAREIT Equity REIT Index` → `FTSE Nareit All Equity REITs Index`；2007 IPO 前 `Morgan Stanley Capital International ...` 全称；`U.S.`/`US` 标准拼写变体 | Vanguard VNQ SEC Form N-CSR（2026-05-28，`000073438326000136/f45323d1.htm`）与 FTSE Russell / Nareit 官方合作文件（2006-03-06，`ftseQandA.pdf`） |

*注：2016 年 4 月前 iShares TLH 跟踪的 Lehman/Barclays 10–20 年长久期美债指数（`maturity_years = 15.0`）归入同槽（`us_long_treasury`）既有族 `bloomberg_us_treasury_long`，严格不新增第 65 个基准族，也不改变槽位边界 `(10.0, +inf)`。*

### 2. B′-2：规范化阶段剥离商标与服务标记符号

- `src/sqp/data/u2_slots.py` `normalize_benchmark_index_name()` 在执行 `unicodedata.normalize("NFKC", ...)` **之前**先剔除 `®`（`\u00ae`）、`™`（`\u2122`）、`℠`（`\u2120`），防止 NFKC 将 `™`/`℠` 展开为字面字符 `"tm"`/`"sm"`，同时继续拒绝不可见控制字符且绝不剥离任何风格/因子修饰词（如 `Growth`、`Momentum`、`Value`）。

### 3. B′-3：生产元数据强制经冻结名称表推导基准族，禁用族 ID 绕过

- `classify_etf_slot()` 与 `select_slot_leaders()` 默认设置 `allow_direct_family_id: bool = False`：生产元数据**必须提供 `benchmark_index_name`**，基准族一律经冻结 `[benchmark_index_names]` 推出；仅提供 `benchmark_family` 却缺省 `benchmark_index_name` 一律抛出 `ValueError` 失败即停。`allow_direct_family_id=True` 仅保留作单元测试显式开关。

### 4. B′-4：机器固化 `inception_date` 口径并收窄起点校验对象

- 在 `config/u2_slots.toml` `[eligibility]` 新增并由 `load_u2_slot_table()` 强校验 `inception_date_basis = "first_us_exchange_trading_day"`，明确 `inception_date` 为**在美国交易所的首个交易日**（例如 SPY 为 `1993-01-29`，而非信托成立日 `1993-01-22`）。
- `select_slot_leaders()` 的 `dates[0] > inception_date` 校验收窄至 `ever_slot_syms`（至少在一个区间进入目标槽位的成员），避免主清单中早于 1993 年的不合格产品（如 1990 年封闭式基金）或其他槽位品种误中断选品。

### 5. B′-5：强制同一代码元数据区间连续无缺口覆盖

- `select_slot_leaders()` 在运行前通过 `_validate_interval_continuity()` 强制校验：
  1. 凡曾进入目标槽位的品种，其首段 `valid_from` 必须等于 `inception_date`（严禁起点缺口）；
  2. 同一代码在有效生命周期 `[max(dates[0], inception_date), delist_date)`（未退市则至运行终点 `dates[-1]`）内的**每一个交易日**均须被某条元数据区间连续覆盖（相邻交易日间的周末/法定假日不误报）；
  3. 任一交易日出现覆盖缺口或提前终止，一律抛出 `ValueError` 失败即停，杜绝因漏填 1 天元数据而静默触发 `forced_disqualification` 切换。若某基金真实丧失资格，须显式记录一段新的不匹配分类元数据。

## 后果

- 本决策经独立审查并合并入 `main` 后，决策 0040 所立的下载 U2 ETF 日线前硬门禁 **B′（B′-1 至 B′-5）正式闭合**；`config/u2_slots.toml` 继续保持 `frozen_before_etf_download = true` 并受 `frozen-file` 与 `no-delete` 保护。
- 未来接入 U2 ETF 付费/合规日线数据源时，1993–2026 年间美债、TIPS、投资级信用债、黄金、商品、美股与 REITs 的跨代历史指数改名均可在不修改代码或冻结表的情况下无断档机械归类；60/40 临时参照组合的 40% 中久期美债腿自 2003-07 真实 ETF 满 252 日起即连续有效。
- U2 任何确认集/金库/前向裁决仍受决策 0039 门禁 D 与门禁 E 约束，不受本决策放宽。
