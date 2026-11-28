# 0033 研究代码子进程沙箱隔离运行（方案 B）、九文件全链路 L4 锁与 PR #30 后续加固

- 状态：已接受
- 日期：2026-11-28
- 提出：Antigravity（综合模型 A 方案 B 设计包、源码审计修正、模型 B PR #30 终审意见 P1–P6 及 PR #31 终审建议 M1，经所有者拍板采用“9 文件全链路 L4 锁 + 并入本 PR 交付”）

## 背景

1. **进程内静态检查的根本局限**：PR #29（决策 0031）与 PR #30（决策 0032）先后通过模型 B 五轮独立红队审查，将静态研究边界（`research-boundary`）收紧至 9 个白名单模块、禁止全部属性赋值/删除、阻断 Polars 云凭证/目录/远端入口，并建立四联锁盲复现与 L4 代码指纹锁。然而前四轮共 23 个攻击实例证明，同进程内的静态 AST 允许列表永远无法替代操作系统进程级边界；依据决策 0032，必须在首次于真实烧毁数据上消耗金库批准运行 `btc_eth_001`（`H-0010`）之前建成**方案 B（子进程隔离运行）**。
2. **PR #30 终审遗留的 P1–P6**：模型 B 对 PR #30 签字可合并的同时，提出 1 条批准前必修项 **P1**（`blind.validate_params` 原仅按月份检查 `max_knowable_time`，若填早于 `CUTOFF = 2026-11-18T00:00Z` 的同月日期会在开始后拒跑并白烧批准）以及 5 条低优先级/信息项：**P2**（跨缺口滞后对剔除为有意方法学偏离）、**P3**（阻断 `delete_iceberg`/`remote` 并断言 `pyiceberg`/`polars_nanook`/`deltalake` 未安装）、**P4**（记录 `code_revision 5aae4ad` 未推送至 GitHub、`e992b10` 为首发合并提交且三个指纹吻合）、**P5**（登记 `H-0010` 时预先写明两条近零准则受跨交易所噪声翻转的解读规则）、**P6**（定时任务同进程顺序跑多张试验卡的风险——方案 B 每次试验独立起子进程即彻底消除）。
3. **涉及冻结文件（遵守 `AGENTS.md` 规则 5）**：为在 GitHub Actions 生产运行器上落地下述 Linux 内核级隔离，本 PR 必须修改冻结文件 `.github/workflows/trial.yml`，仅用于新增“加固隔离环境”步骤：创建无登录、无家目录、无 sudo 权限的低权用户 `sqp-study`、收紧 WIF 云凭证文件与 `$RUNNER_TEMP`/`~/.config/gcloud` 权限至 `0600`/`0700`、隐藏 `.git` 与 `registry`（含 `registry/inherited` 与 `registry/ledger`）对低权用户的访问权，以及仅对 `.venv`、`src` 与 `uv` 托管 Python 根目录授予最小只读/遍历权限。本改动不放宽任何既有工作流门控，且 `sqp trial run` 不暴露任何降级命令行参数。

## 选项

1. **隔离技术路线**：
   - **(a) Linux 原生内核沙箱（采用）**：`sudo -n unshare --net --pid --fork --mount-proc --kill-child=SIGKILL` + `setpriv --reuid=sqp-study --regid=sqp-study --clear-groups --no-new-privs` + `env -i` 白名单 + `python -I -B` + 文件系统 `AF_UNIX` 窄通道（`setgid` `2750` 目录、`0660` 套接字、`accept()` 后立刻 `SO_PEERCRED` 验明对端 UID/GID 并关闭监听套接字、删除套接字路径）。零新第三方依赖、启动 <50 ms、完全穿透 `sudo` 的 `closefrom`、彻底隔离网络与 `/proc` 视图，并在父进程超时或超内存时通过杀子 PID 命名空间 1 号进程原子回收整棵进程树。
   - (b) Docker 容器隔离：需维护镜像构建与冷启动拉取，增加供应链面与故障点，不符合规则 13 简单优先。
2. **L4 `code_sha256` 锁定范围（按模型 B 终审 M1 经所有者拍板采用 9 文件全链路必锁）**：
   - **(a) 9 文件全链路必锁 + 自动算哈希命令（采用）**：盲复现金库批准的 `code_sha256` 必填恰好 9 个文件——研究代码 `src/sqp/research/studies/<study>.py`、比对与统计核（`src/sqp/research/blind.py`、`src/sqp/stats.py`）、调度与隔离三件套（`src/sqp/research/run.py`、`src/sqp/research/sandbox.py`、`src/sqp/research/worker.py`、`src/sqp/research/ipc.py`）以及数据权限门与存储读写层（`src/sqp/data/pit.py`、`src/sqp/storage.py`），整条“取数授权 → 隔离执行 → 统计计算 → 盲比对落盘”链路全部钉死；配合 `sqp trial code-hashes <study>` 一键输出规范 JSON，日常维护零手工出错风险。
   - (b) 仅锁 3 文件或 7 文件（不含 `pit.py`/`storage.py`）：虽仍有决策 0022 的合并闸门保护，但未把最要害的数据授权器 `pit.py`（`_authorize`/`_refuse`/`table`）与字节来源 `storage.py` 纳入同一份批准指纹，逻辑一致性不如 9 文件全链路必锁。

## 决定

1. **合入 PR #30 终审收尾项（P1、P3 及 P2/P4/P5 备忘）**：
   - **P1**：在 `src/sqp/research/blind.py` 的 `ComparatorSpec` 新增 `min_max_knowable_time`（`btc_eth_001` 锁定 `2026-11-18T00:00:00Z`，与 `btc_eth_001.CUTOFF` 一致），由 `validate_params` 在静态门禁与运行前预检双重拦阻早于研究写死截止时刻的试验卡，杜绝白烧一次性批准。
   - **P3**：在 `src/sqp/checks/research.py` 的 `OTHER_NAMES` 加入 `delete_iceberg` 与 `remote`；在 `tests/test_research_boundary.py` 扩充逃逸语料并断言锁定环境未安装 `pyiceberg`、`polars_nanook`、`deltalake`。
   - **P2（有意方法学偏离记录）**：`btc_eth_001.py` 剔除跨缺失间隔的非相邻滞后对，是对第二代字面代码（按行号 `shift(1)`）的有意修正，既忠实于预注册 `lag=1` 又避免清洗滚动 `label_end = decision_time + 2d` 对跨缺口对子产生轻微前视；在第二代零缺口 OKX 面板上差异严格为 0，在币安面板上若出现缺口会在盲报告中披露 `daily_dropped_lag_pairs` / `hourly_dropped_lag_pairs`。
   - **P4（出处记录）**：第二代 `T0001` 元数据中记录的 `code_revision`（`5aae4ad`）从未推送至 GitHub；公开仓库 `myquant` 的合并首发提交 `e992b10` 同时包含完整研究代码与 `trials.jsonl`，经模型 B 独立重算配置、数据清单与假说规格三个指纹均严格吻合。
   - **P5（后续登记提醒）**：起草 `H-0010` 假说卡时，须提前写明参考基线中两条接近零值的准则受跨交易所（OKX vs Binance）噪声影响可能发生布尔翻转时的预设解读规则。
2. **落地进程级子进程隔离沙箱（方案 B）**：
   - 新增 `src/sqp/research/ipc.py`（5 字节大端头二进制分帧、单向 LZ4 Arrow IPC 流仅允许父→子传表、子→父仅允许有界 UTF-8 JSON 且禁止 `NaN`/`Infinity`/重复键/嵌套深度 >10/节点数 >50,000/内置类型子类、严格内置与已知框架异常类白名单，彻底封死 F4/F9 异常名侧信道）。
   - 新增 `src/sqp/research/worker.py`（`python -I -B -m sqp.research.worker`，启动立即清除 `SQP_*` 环境变量、切换工作目录至独立临时目录、施加 `RLIMIT_CORE=0` / `RLIMIT_FSIZE=16 MiB` / `RLIMIT_NOFILE=128` / `RLIMIT_AS=6 GiB` 与 `strict` 专用 `RLIMIT_NPROC=64`，仅向研究代码暴露无凭据、无 `Store` 的 `ProxyPointInTime.table(...)`）。
   - 新增 `src/sqp/research/sandbox.py`（`strict` 与 `subprocess` 统一通信架构；`strict` 模式强制 `sudo -n unshare --net --pid --fork --mount-proc --kill-child=SIGKILL` + `setpriv --reuid=sqp-study --regid=sqp-study --clear-groups --no-new-privs` + `env -i` 白名单 + `2750 setgid` 套接字目录 + `SO_PEERCRED` 校验；墙钟超时 300s、整棵子进程树 `VmRSS` 巡检上限 2 GiB、盲复现 stdout/stderr 直连 `DEVNULL`、普通试验控制台输出有界 256 KiB 异步吸干防管道死锁）。
   - **防降级硬锁**：`run.run_trial` 默认 `isolation="strict"`，`cli.py` 始终按默认 `strict` 运行且不提供任何 CLI 降级参数；`resolve_isolation_mode()` 在非 `LocalStore`（含真实 `GcsStore`）、`GITHUB_WORKFLOW == "trial"` 或存在任何 GCP/OIDC 凭证环境变量时，请求非 `strict` 直接抛 `IsolationPolicyError` 硬拒绝。`strict` 模式下亦禁止非内置 `package` 与 `extra_sys_path`。
   - **前置隔离探针不烧批准**：`run.run_trial` 在写 `started.json` 与调用 `consume_vault_approval` 之前执行 `preflight_check_sandbox()`，真实起探针子进程实测 UID/GID 降权、`NoNewPrivs=1`、独立 PID/`/proc` 命名空间、外网（`1.1.1.1:443`）与云元数据（`169.254.169.254:80`）断连、敏感凭证与 `.git`/`registry` 路径返回拒绝以及白名单外环境变量为空；任一项失败即抛 `TrialRefused` 硬退出且不消耗一次性金库批准。
3. **升级 L4 为 9 文件全链路必锁并加固工作流**：
   - 在 `src/sqp/data/pit.py` 中新增 `BLIND_LOCKED_FRAMEWORK_FILES`（共 8 个框架核心文件，加研究文件合计 9 个）、`blind_locked_files()` 与 `blind_code_hashes()`，并在 `src/sqp/cli.py` 新增 `sqp trial code-hashes <study> [--from-main]`。
   - 按背景第 3 点加固 `.github/workflows/trial.yml`。
   - 保持现有全部静态 `research-boundary` 规则零削弱，形成“静态允许列表 + Linux 内核进程隔离”双层防线。

## 后果

- 现有全部研究（`thin_slice`、`planted_signal`、`first_candidates`、`btc_eth_001`）的函数签名 `run(pit, params)` 与输出结果保持逐字节向后兼容；同时每张试验卡在独立子进程内运行，顺带消除 P6 多卡同进程串扰风险。
- 本 PR 修改了 1 个冻结文件 `.github/workflows/trial.yml`（已于本决策正文显式写明完整路径），未新增任何第三方依赖，未入库任何第三方派生数值。
- 生产环境 `trial.yml` 依赖 GitHub `ubuntu-latest` 运行器的免密 `sudo`、`unshare` 与 `setpriv`；若未来运行器环境变化导致隔离失效，前置探针会硬失败并保住一次性金库批准，绝不静默降级。
- 未来修改 9 个被锁文件中的任意一个后，签发 `H-0010` 或其他盲复现批准前只需运行 `uv run sqp trial code-hashes <study>` 重新生成 `code_sha256` 即可。
