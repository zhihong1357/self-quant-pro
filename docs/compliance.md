# 合规

本系统面向国际通用：不写死任何一个国家的规则。每次涉及实盘或资金，都按**所有者当时的居住地**和**所用的交易场所**重新核对。这里列的是必须核对的事项，不是法律意见。

## 1. 任何阶段都适用

- **公开仓库里不放**：账户标识、个人信息、密钥、第三方原始数据、WorldQuant BRAIN 的任何内容。
- **BRAIN 隔离**：BRAIN 顾问协议有保密要求。alpha 表达式、数据字段、模拟结果只留在 BRAIN 平台上，不进本仓库，也不拿来当本系统的研究输入。
- **数据条款**：每个数据源登记时写明它的条款允许什么（研究、发表结果、实盘）。不确定就当作不允许。
- **派生结果**：由第三方数据算出的数值（试验指标、数据画像、报告、预测）不进公开仓库，放在私有存储桶；仓库只记指纹（[决策 0011](decisions/0011-derived-results-stay-private.md)）。

已核对的条款：

| 数据源 | 研究 | 公开派生结果 | 实盘 | 核对 |
|---|---|---|---|---|
| Binance Vision 公开历史归档（`data.binance.vision`，登记在 `registry/sources/binance-vision.toml`） | **允许（纯历史回测）**：仅限纯个人、非生产用途的历史回测（与实时 API 权限、账户/交易资格属于不同层次，不得互相推导） | 只能以 CC BY-NC-SA 4.0 发布并注明来源；本仓库不放 | **不允许**：不得用于实盘自营交易；由它得出的模型受同样约束 | 2026-11-24 原文核对 Vision Dataset Terms 1.0（2026-08-26 更新）；2026-12-30 复核官方条款页 `https://data.binance.vision/terms-of-use.html`（内嵌 `Binance_Vision-Terms_of_Use.pdf`） |
| Binance 公开免鉴权只读行情 API（如 `fapi.binance.com` 公开行情端点，登记在 `registry/sources/binance-api.toml`） | **尚未确认 / 不得据此认定已获授权（历史只读录制暂沿用既有决策留痕）**：[决策 0027](decisions/0027-api-recording-in-tokyo.md) 与 [决策 0046](decisions/0046-u1-delisting-risk-control-and-g5-spread-measurement.md) 曾按主站条款第 27 条（非商业个人/内部使用）在谷歌云东京区运行 G5 只读录制与盘口实测。**证据边界更正（2026-12-30）**：① **云服务器所在地区（如东京区）仅决定网络请求出口 IP 不来自美国，绝不构成使用者居住地资格、当地监管许可或服务商授权的证明**——服务器位置、使用者居住地、服务提供法律实体与 API 访问权限是不同层次，不能互相替代；② 官方技术文档（`https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data` 与 Spot 行情说明 `https://developers.binance.com/en/docs/products/spot/faqs/market_data_only`，后者仅覆盖 Spot 专属域名 `data-api.binance.vision`，不涵盖期货 `fapi.binance.com`）未载明免鉴权期货公开行情端点的独立服务法律实体；③ 2026-12-30 尝试访问 `developers.binance.com/en/docs/products/spot/PROD-TERMS-OF-USE` 被站点拒绝，未能逐字核验独立开发者/数据条款全文。因此，对 `fapi.binance.com` 公开只读端点的**实际服务法律实体、最终生效适用条款版本，以及非美/马来西亚居住使用者经境外云节点读取公开行情的合同属地边界**，均标记为**尚未确认 / 不得据此认定已获授权** | 条款没有写明，按不允许（不进仓库） | **不允许据此推导实盘资格**：公开行情只读端点访问不等同于实盘数据或交易授权；进入 G7 实盘前须单独完成第 2 节全部 6 项核对 | 2026-11-26 初查；2026-12-30 核验 `developers.binance.com` 官方行情文档与 `binance.com/en/terms` 后更正证据边界 |
| Binance 账户、鉴权交易 API 与实盘服务（`binance.com` 主站与交易接口） | **不适用于免鉴权历史研究**；涉及账户/鉴权 API 的研究与测试须与实盘账户资格同等核验，未核清前不得接入账户密钥 | 条款没有写明，按不允许（不进仓库） | **尚未确认 / 不得据此认定已获授权**：① **多实体与版本边界**：2026-12-30 复核 `https://www.binance.com/en/terms` 页面页脚可见，Binance 按业务与司法辖区由不同独立法律实体运营（例如 ADGM 监管下的 `Nest Exchange Limited`、`Nest Clearing and Custody Limited`、`Nest Trading Limited`，以及巴林、哈萨克斯坦、日本等地区持牌实体）；历史核读的 2026-10-27 版条款（第 2.1/27/33.7 条）与 2026-01-05 版禁止名单存在实体分拆与版本演进风险，**实际签约法律实体及最终生效条款版本（非 Draft）尚未确认**；② **使用者居住地监管现状**：服务器位于东京或其他地区**不能**替代或解决使用者居住地限制；公开报道显示 Binance 在马来西亚未获牌照、网站与 App 仍受封锁并于 2026 年 10 月重新列入马来西亚证监会投资者警示名单（来源：Malay Mail 2026-07-17 `malaymail.com/news/malaysia/2026/07/17/finance-ministry-says-binance-not-licensed-in-malaysia-website-and-app-access-still-blocked/227919`、The Paypers `thepaypers.com/crypto-web3-and-cbdc/news/binance-engages-malaysian-regulators-on-licensed-market-re-entry`、Lowyat 2026 `lowyat.net/2026/408898/binance-malaysian-regulators-talks/`）；③ **治理边界不变（[决策 0058](decisions/0058-forward-adjudication-g6-length-and-global-tooling.md) 第 3 条）**：本系统代码本身为全球性、司法辖区中立的开源研究与零真钱模拟工具，通用 G6 模拟盘基础设施不因单一国家零售监管状态暂停，但**规则 1（G7 前不写任何下单、撤单、签名或资金代码）**与**本文件第 2 节（进入 G7 实盘前按使用者当时居住地、对应签约法律实体与所用场所完成全部 6 项核对）**维持 100% 严格执行 | 2026-11-26 初查（历史版本 2026-10-27 / 禁止名单 2026-01-05）；2026-12-07 监管现状补记；2026-12-24 决策 0058 更新；2026-12-30 复核 `https://www.binance.com/en/terms` 多实体结构并收窄证据边界 |
| Deribit | 个人使用 | 未经许可不得发布 | 待核对 | 第二代 2026-11-13 读过，未重新核对 |
| Cboe 网站 | 个人非商业使用 | 需要事先书面同意 | 待核对 | 同上 |
| 美国财政部每日利率（`home.treasury.gov`，登记在 `registry/sources/us-treasury.toml`） | 允许：美国联邦政府雇员职务作品属公有领域（Public Domain），无存储/删除限制 | 不在本仓库发布（统一放私有存储桶） | 允许：可用于个人实盘无风险利率与宏观状态监控 | 2026-11-29，美国财政部官网数据中心及联邦版权声明 |
| 美联储理事会 DDP H.15（`federalreserve.gov/datadownload`，登记在 `registry/sources/fed-h15.toml`） | 允许：官网声明除另有说明外属公有领域，可不经许可复制分发；日频 10 年期国债收益率可追至 1962-01-02（决策 0055） | 不在本仓库发布（统一放私有存储桶） | 允许：公有领域数据，较 FRED 条款干净 | 2026-11-29 核对，2026-12-11 实测复核（`federalreserve.gov/disclaimer.htm`） |
| Kenneth R. French 数据库（`mba.tuck.dartmouth.edu`，登记在 `registry/sources/kenneth-french.toml`） | **推定允许**（页面仅有 `Copyright Eugene F. Fama and Kenneth R. French` 版权声明、无书面使用条款）；原始文件与派生数值仅放私有存储桶 | 不允许再分发，不在本仓库发布 | 不允许/不适用：因子不可直接交易且无实盘许可，仅作股票类百年压力测试与机制证伪 | 2026-11-29，达特茅斯塔克商学院官网 |
| FRED（`fred.stlouisfed.org`） | **本系统视为不可用**：2024 年更新的条款禁止将 FRED 服务或内容用于“任何软件程序或系统、或机器学习的开发或训练”；按合规第 1 节“条款不确定一律按不允许”禁用，长历史利率改用美国财政部与美联储理事会 DDP H.15 | 不适用（已禁用） | 不适用（已禁用） | 2026-11-29，FRED Terms of Use（2024-06 更新） |
| Tiingo（`tiingo.com`，暂未登记入只增桶） | **第 1.6(a) 条**：免费 Starter 完全禁止持久化存储；**第 1.6(b) 条**：Power（30 美元/月）仅有效付费期间可持久化存储，退订/过期/降级必须从全部系统、归档与备份永久删除（无 Starter/Power 例外）；**第 1.6(c) 条**：禁止用来校验其他日线数据集，且被校验过的其他数据集在需要删除时须一并删除；**第 1.7 条**：限制 AI/ML 用途（经语言模型查询须走获批准推理服务商） | 仅允许不可逆向还原的汇总回测指标与信号（第 1.6(c) 条）；本仓库不放 | Power 限个人内部使用（需持续有效付费）；**与本系统永久只增桶冲突**，若未来采用须另设可删除前缀与决策（决策 0034） | 2026-11-29，Tiingo Terms of Use（2026-11-05 更新）与定价页 |
| EODHD（`eodhd.com`，暂未采购） | **退订后允许永久留存，但美股成交量/价格来源口径未确认**：官方存储 FAQ 明确允许订阅 1 个月（19.99 美元全市场日线，随时可退订，100,000 次/日额度）下载历史数据并在取消订阅后永久保留用于个人非商业研究，条款无删除期限，与本系统只增存储桶兼容；含 `delisted=1` 退市列表与 30+ 年美股日线。**口径与技术风险（2026-12-08 复核，模型 B 第 26 轮 §2）**：① 方法说明页称美股日线“在美国各交易所间合并”却从未使用 `SIP` 一词，页脚又声明“不使用交易所数据源”；② 存储页页脚称价格来自“100 多个来源”（含场外交易）按成交量加权汇总；③ 退市数据按“现状”提供，可能有缺口且可能在最后交易日之前中断；④ `volume` 为拆股复权量，名义成交额须按拆股复权价 × 成交量计算。**结论：目前无法确认 EODHD 满足冻结选品规则 `unadjusted_close_times_unadjusted_sip_volume`（决策 0047 中提及的“已预检”仅指退订留存条款）；未来若考虑采购，必须另立决策书面解决口径差异并通过 B′-5 连续性校验** | 本仓库一律不放 | **不直接用于实盘**：官网免责声明指出行情来自多源（含场外/做市商/CFD）而非单一交易所官方合并带，实盘仍须改由持牌券商（IBKR）重估执行 | 2026-12-07 核查，2026-12-08 复核补充（`eodhd.com/help/storage`、`help/methodology`、`pricing`） |
| Norgate Data Platinum（`norgatedata.com`，已排除用于只增桶） | **禁止退订后留存**：6 个月 346.50 美元 / 12 个月 630 美元，仅限 Windows 客户端；EULA 要求订阅终止后彻底删除全部导出数据、原始文件、时点快照、云端副本、备份乃至上传给 AI 的内容，**与本系统只增存储桶直接冲突** | 本仓库一律不放 | 仅限持续有效付费期间个人使用 | 2026-12-07，`norgatedata.com/subscribe/eula.php` 与 `faq.php` |
| Sharadar（`sharadar.com`，免费 `tickers` 已排除入只增桶；付费 `SHARADAR/SFP` 暂未采购） | **2026-12-27 原文核读 `sharadar.com/terms`（Personal Use License Terms）**：① **第 10 条（终止删除义务）**：订阅/使用终止后 **30 天内**须从全部系统、下载、批量文件、缓存、提取物和备份中彻底删除全部 `Services Data` 并可被要求出具宣誓删除证明；**仅完整付费满年付或 12 个月且未违约的个人用户**享有已下载数据的 `Retained Copy` 留存权（违约仍须 30 天删除）；② **免费 `tickers` 表（`api_key=test-api-key`）**无付费 12 个月留存豁免且 Sharadar 可随时无通知终止，故**与本系统永久只增桶冲突，不接入**（[决策 0059](decisions/0059-u2-zero-cost-audit-and-g6-paper-engine.md)）；③ **第 4 条**：托管 AI 工具仅可接触有限摘录，严禁整表、整只证券完整历史或批量文件；个人自控机器允许本地/云端处理。 | 本仓库一律不放（仅允许不可逆向还原的 `Derived Works`） | 仅限自然人非商业个人使用（第 2–3 条）；付费年付 `SHARADAR/SFP` 若未来另立预算采购须再专门审查实盘与口径 | 2026-12-07 初查；2026-12-27 逐字核读 `sharadar.com/terms` 更正 |
| Alpaca Market Data（`alpaca.markets`，**已排除用于永久只增桶**） | **2026-12-27 逐字核读 4 份官方 PDF 后排除（[决策 0059](decisions/0059-u2-zero-cost-audit-and-g6-paper-engine.md)）**：① **`Alpaca Master Market Data Services User Agreement`（2026-10-19 更新，官方链接 `files.alpaca.markets/disclosures/library/Alpaca+-+Market+Data+-+Master+Services+Agreement.pdf`，核读副本 SHA-256 `c3f321b93900...`）第 20(d) 条（第 13 页）强制终止后 5 个工作日内删除全部受影响行情数据（含存储与历史副本）**并按要求出具删除证明（第 20(c)(i) 条允许提前 30 天无理由终止、第 20(c)(iv) 条允许应第三方提供商要求立即终止），与本系统永久只增存储桶直接冲突（同 Tiingo Power / Norgate 排除标准）；② 同协议第 1 条（第 2 页）与第 7(b) 条（第 6 页）将 Non-Display Use（自动化分析/算法处理）的 CTA/UTP 交易所直签许可责任全部归于客户；第 9(i) 条（第 8 页）禁止将数据输入留存/训练的 AI 或 MCP 工具；③ **`TermsAndConditions.pdf`（官方链接 `files.alpaca.markets/disclosures/library/TermsAndConditions.pdf`，核读副本 SHA-256 `2dc774d4aeea...`）第 2 页写明 `United States residents only`**（与非美居住地存在条款矛盾），且官方文档对 Paper-Only 账号 `IEX` 限权与 Basic 历史 15 分钟延迟 `feed=sip` 表述冲突；④ 技术上历史日线仅始于 `2016-01-01`，无法覆盖冻结 U2 探索段 `1993-01-29` 起点及预热期。本仓库不登记、不拉取 Alpaca 数据。 | 本仓库一律不放 | 不适用（已排除，且存在属地与交易所 Non-Display 许可障碍） | 2026-12-27 逐字核读官方 PDF（`Alpaca+-+Market+Data+-+Master+Services+Agreement.pdf` 2026-10-19 版、`TermsAndConditions.pdf`、`NYSE_Display.pdf`、`NASDAQ_Subscriber.pdf`） |
| SEC EDGAR `Form N-CEN` 季度数据集（`sec.gov/data-research/sec-markets-data/form-n-cen-data-sets`，暂缓接入） | **SEC 公开数据可免费访问与再使用，具体字段及第三方内容权利须在接入前另核对**（来源：`sec.gov/about/webmaster-frequently-asked-questions`、`sec.gov/files/ncen_readme.pdf`；基金自行提交的申报文件内容并不因提交 SEC 而自动构成 `17 U.S.C. § 105` 下的美国联邦政府作品）。免密钥、无订阅终止删除义务，仅需遵守 SEC Fair Access 规范（`User-Agent` 标明应用名与联系邮箱，速率 `< 10 次/秒`）。2026-12-27 实测 `2018q3_ncen.zip` 与 `2026q3_ncen.zip` 均返回 HTTP 200 并验证表结构；但客观边界为：① 仅覆盖 `2018 Q3` 起；② `FUND_REPORTED_INFO.tsv` 与 `ETF.tsv` 不含基准指数全称；③ 仅涵盖 1940 年法案注册基金、不含 1933 年法案商品信托（如实物黄金 ETF），且官方注明暂不含 EDGAR 25.2 schema 3.1 申报。按规则 13（简单优先）暂不提前建同步管道，待未来 U2 合法价格源落定后按需接入并复核字段权利（[决策 0059](decisions/0059-u2-zero-cost-audit-and-g6-paper-engine.md)）。 | 本仓库一律不放（若未来接入统一存私有桶） | 仅元数据（不含交易价量）；接入前按具体字段另核对 | 2026-12-27 实测下载解包验证并复核 SEC 说明 |
| IBKR API（`interactivebrokers.com`，仅留待 G6/G7 执行与前向） | **不可用于无幸存者偏差 U2 历史回测**：官方文档明确将“不再交易的证券数据（已退市）”列为不可用历史数据，且历史成交量经过滤不含大宗/组合单 | 本仓库一律不放 | 持牌券商（阶梯佣金最低 0.35 美元/单封顶 1%，IBKR Lite 仅限美国居民）；留待未来 G6/G7 实盘重估、每日录制与执行 | 2026-12-07，`interactivebrokers.com/docs/tws-api/doc/md/market-data-limitations` |
| OpenMarket（`openmarket.xyz` / `mcp.openmarket.xyz`，原 Kiyotaka，不接入研究流水线） | **不适用于本系统历史回测**：网页端图表与订单流看盘工具，免费档仅限网页界面看盘（3 指标、1 会话），编程 Data API 单独付费（Lite 99 / Basic 199 / Advanced 599 美元/月，CME 数据另算），无 30 年含退市美股 ETF 批量历史归档；且交互式图表 MCP 不可作为确定性回测数据源或研究闸门（规则 12） | 不适用 | 不适用（仅可供所有者个人网页端手工看盘参考） | 2026-12-07，`openmarket.xyz` 及公开第三方评测对比（2026-10 至 2026-11） |
| 其他 U2 备选源（Alpha Vantage / Massive / Stooq / Yahoo Finance，均未接入） | Alpha Vantage（免费仅 100 天且复权日线需 49.99 美元/月）；Massive（原 Polygon，免费 2 年 / Starter 29 美元仅 5 年）；Stooq（2026-04 起加 API Key、无明确许可且缺退市）；Yahoo Finance（缺退市、非官方抓取无研究归档许可） | 本仓库一律不放 | 不允许/不适用 | 2026-11-29 与 2026-12-07 复核 |

## 2. 实盘之前必须核对的六件事（G7 进入条件的一部分）

| # | 事项 | 怎么核对 | 结果写在哪 |
|---|---|---|---|
| 1 | 交易场所对账户持有人当时的居住地开放，并且在当地合法 | 交易场所自己的限制地区名单；当地金融监管机构公开的警示名单 | 决策记录 |
| 2 | 只用所有者本人的账户和本人的钱 | — | 决策记录 |
| 3 | 产生实盘信号的每个数据源，条款允许实盘用途 | 逐个读条款（Binance 公开数据站目前不允许） | 数据源登记 |
| 4 | 产品适当性：当地对零售客户的杠杆上限、衍生品限制 | 交易场所在该地区的规则页面 | 决策记录 |
| 5 | 税务记录：每一笔成交、手续费、资金费都留在账本里 | G7 的对账流程 | 账本 |
| 6 | 交易所密钥只开交易权限、关闭提币、绑定 IP 白名单，存放在 Secret Manager | 交易所的密钥设置页面 | 决策记录 |

居住地变了（例如搬到另一个国家），第 1、4、5 项全部重做，然后才能继续实盘。

## 3. 别人的钱（G8）

替别人管理资金，几乎在所有地方都是受监管的业务。在取得所在地的法律意见和必要的牌照之前：

- 不接受任何外部资金，不代别人操作账户，不做收益分成。
- 可以做的：公开、带时间戳、不收费的前向记录，用来证明结论是事先写下的，而不是事后挑出来的。

## 4. 密钥泄露时

1. 立刻到服务商那里作废这把密钥，生成新的。
2. 检查这把密钥在泄露期间有没有被使用过。
3. 从仓库里删掉它只是第三步：推送过的内容已经公开，删除不能撤回。
4. 写一份决策记录：怎么泄露的、怎么防止再发生。
