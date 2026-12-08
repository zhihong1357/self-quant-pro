# 0048 G5 东京区每日影子作业、盘口交叉核验与“交易所交割”客观证据硬规则

- 状态：已接受
- 日期：2026-12-08
- 提出：Antigravity（落实决策 0046 第 2、3、4、5 条、决策 0047 与模型 B 第 26 轮 §2–§3 全部要求；合并即批准）

## 背景

[决策 0047](0047-g4-accepted.md) 已将 `STAGE` 推进至 `G5`（前向影子运行），并规定 [决策 0046](0046-u1-delisting-risk-control-and-g5-spread-measurement.md) 的每日退市/低流动性提前清仓风控与东京区真实盘口价差/深度实测为 G5 连续 30 天影子运行计时的不可省略硬前置。同时，[决策 0027](0027-api-recording-in-tokyo.md) 第 3 条明确规定：规则 10 对谷歌云部署的例外仅放开 G2 的数据录制器，**G5 生产计算仍须严格遵守规则 10，经由 GitHub `production` 环境人工审批后部署**。

模型 B 第 26 轮复审（`review_result_b26_pr50_g4_acceptance.md`）另提出两项须在 G5 第 1 步 PR 落地的严谨性补正：
1. `docs/compliance.md` 须如实写明 EODHD 官网对其美股成交量与价格来源表述存在前后矛盾，目前无法确认其满足冻结选品规则 `unadjusted_close_times_unadjusted_sip_volume`（决策 0047 中提及的“已预检”仅指退订留存条款）；
2. 决策 0046 第 3 条“零成交额离场按交易所交割单独处理”必须绑定**客观交易所事件证据**，防止演变成“只要成交额为 0 即免检”的漏洞。

## 选项

| 选项 | 做法 | 代价 |
|---|---|---|
| A（采纳） | 在谷歌云东京区（`asia-northeast1`）独立部署 G5 每日影子作业 `sqp-shadow-u1`，入口脚本严格钉死 `SQP_DEPLOY_COMMIT` 且仅由经 GitHub `production` 环境审批的 `.github/workflows/deploy-g5-shadow.yml` 更新（谷歌云 OIDC 硬件核验 `assertion.environment == 'production'`）；同期新增 `.github/workflows/shadow-depth-verify.yml` 事后核验 `data.binance.vision` `bookDepth` 归档，并将客观交割证据硬规则写入代码与单测 | 所有者需在 Cloud Shell 跑一次 5 分钟一次性脚本，并在 GitHub 建 `production` 审批环境 |
| B | 直接把影子计算塞进 `binance-recorder` 每天拉浮动 `main` 运行 | 违背规则 10 与决策 0027 第 3 条（合并即上云，缺少 `production` 环境人工审批隔离），且把每日 00:05 调仓盘口采集拖延到 00:17 录制之后 |

## 决定

1. **授权新增两份 G5 工作流**：
   - `.github/workflows/deploy-g5-shadow.yml`：仅允许在 `main` 分支手动触发；先运行 `sqp check` 与影子/录制测试，确认 `STAGE >= G5` 后停在 GitHub `production` 环境等待所有者人工点击批准；批准后通过硬件绑定 `assertion.environment == 'production'` 且映射独立专属属性 `attribute.sqp_prod_env`（仅在 `self-quant-pro-prod` 上映射）的独立联合身份提供方与受限部署身份 `g5-shadow-deployer`（仅拥有单个 Cloud Run 作业 `sqp-shadow-u1` 的更新权限，无权碰存储桶或删除任何对象），将 `SQP_DEPLOY_COMMIT` 钉死在已通过检查的 40 位提交号上；
   - `.github/workflows/shadow-depth-verify.yml`：手动触发的事后盘口核验工作流，仅访问无地区限制的 `data.binance.vision/data/futures/um/daily/bookDepth/` 与私有存储桶，核对东京区实测盘口与公开深度归档的时间对齐（默认 ≤ 15 分钟）和距中间价 `±1%` 累计挂单额数值一致性（前 20 档任一侧未覆盖 `±1%` 时标为 `levels_insufficient`；双侧均覆盖时要求买/卖侧深度比值均落在 `[0.5, 2.0]` 区间内方标为 `ok`，越界即标为 `depth_mismatch` 并返回非零退出码），日志不打印任何价格或深度数值（规则 3）。
2. **G5 东京区每日影子作业架构（`src/sqp/shadow/u1_h0009.py`、`scripts/shadow/bootstrap.py`、`scripts/gcp/setup-shadow-u1.sh`）**：
   - Cloud Run 作业 `sqp-shadow-u1` 位于东京区（`asia-northeast1`），由 Cloud Scheduler 每天 `00:05 UTC` 触发（紧贴 `T-0006` 冻结周度调仓时刻 `00:01 UTC`），跑完即停、零常驻虚拟机、零静态外网 IP、零密钥文件；
   - 运行身份 `sqp-shadow-u1` 对私有存储桶仅拥有 `objectCreator` 与 `objectViewer` 权限（只增不改、不能删除或覆盖）；作业内联加载器与 `scripts/shadow/bootstrap.py` **均先校验 `SQP_DEPLOY_COMMIT` 为 40 位小写十六进制提交号**（缺省或非法直接失败退出），再按该精确提交号下载启动脚本与代码包并二次校验压缩包提交号，**全链路零拉取浮动 `main`**；
   - 每日影子记录以只增 JSON 附 SHA-256 哈希链写入私有存储桶 `derived/shadow/u1-h0009/days/YYYY-MM-DD.json`（不进公开仓库，规则 3），同时独立维护两条互不干扰的轨道：① `frozen_t0006`（原样冻结 `T-0006` 前向裁决口径）；② `risk_controlled`（叠加决策 0046 第 2 条每日退市与流动性枯竭提前清仓风控的可执行口径）。
3. **公开只读盘口采集范围扩展（`src/sqp/data/binance_api.py` 与 `registry/sources/binance-api.toml`）**：
   - 白名单 `PATHS` 新增两项公开只读行情端点：`/fapi/v1/ticker/bookTicker`（每日单次请求记录全市场最优买卖价与半价差）与 `/fapi/v1/depth`（在周度调仓日及任何触发提前清仓风控时，对涉及合约采集前 20 档盘口深度并实算 `$1k`/`$10k`/`$100k` 吃单滑点）；
   - 严格维持规则 1：零账号、零密钥、零下单/撤单/提币/划转路径，严禁从美国运行器访问 `fapi.binance.com` 或绕过地区限制。
4. **“交易所交割结算”客观证据硬规则（闭合模型 B 第 26 轮 §2 第 2 条）**：
   - 在 `src/sqp/shadow/u1_h0009.py` 的 `classify_exit_execution` 中代码强制规定：一笔离场**仅当同时满足** ① 滞后 30 日中位成交额与前一完整交易日成交额均为 0，且 ② 具备至少一项可验证的客观交易所事件证据（`ObjectiveExchangeEvidence`：`exchangeInfo` 合约状态离开 `TRADING`、到达 `deliveryDate`、交易所下架公告引用、或 `data.binance.vision` 公开归档终止日期）时，才可归类为 `exchange_settlement`（交易所交割结算）并单独披露；
   - 凡成交额为 0 但缺少客观交易所事件证据的离场，**一律强制归类为 `ordinary_trade`（普通成交）**，继续接受冻结规程 5% 日成交额参与率上限与 `0.0` 违规容忍度的约束。
5. **EODHD 口径澄清（闭合模型 B 第 26 轮 §2 第 1 条）**：
   - 同步更新 `docs/compliance.md` 明确记载：决策 0047 中提及 EODHD 的“已预检”仅指退订后永久留存条款；因其官网方法页与存储页对价格/成交量来源描述前后矛盾（未提 `SIP`、页脚称不使用交易所数据源、汇总自 100+ 含场外来源、退市数据按现状提供），目前无法确认其满足冻结选品规则 `unadjusted_close_times_unadjusted_sip_volume`，未来若评估采购必须另立决策书面解决差异。

## 后果

- 本 PR 合并、所有者完成一次性 Cloud Shell 设置与 GitHub `production` 审批首次部署之后，G5 的连续 30 天无人工干预影子运行计时正式开始；
- 谷歌云费用仍保持在免费额度及每月 10 美元赠金上限之内（Cloud Run 每日运行约 1–2 分钟，月耗约 3,000 vCPU 秒，不足 18 万免费额度的 2%；每日跨区读取约 50 MB，月约 1.5 GB，不足 100 GB 免费流出额度的 2%）；
- 不改动任何既有冻结文件（`config/`、`registry/universes/`、`registry/inherited/`、`STAGE` 与既有工作流均零改动），不新增任何第三方运行时依赖（仍仅 2 个）。
