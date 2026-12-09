"""Command line: `sqp check`, `sqp power`, `sqp calibrate`, `sqp ledger append`,
`sqp inherit scan|verify`, `sqp storage check`, `sqp data sync|build|profile`, `sqp trial run`."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import tomllib
import traceback
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from sqp import config, inherit, ledger, stats, storage
from sqp.checks import run_all
from sqp.data import binance_api, build, gen1, inventory, profile, u2_base, vision
from sqp.data.pit import PointInTime
from sqp.repo import GitError, Repo
from sqp.research import calibration, replay, run
from sqp.shadow import u1_h0009 as shadow_u1


def _check(args: argparse.Namespace) -> int:
    try:
        repo = Repo.open(args.repo, args.base)
    except GitError as exc:
        print(f"无法打开仓库：{exc}")
        return 2
    violations = run_all(repo)
    for violation in violations:
        print(violation)
    if violations:
        print(f"\n共 {len(violations)} 处违规。规则说明见 docs/architecture.md 第 5 节。")
        return 1
    base = repo.base[:8] if repo.base else "无（跳过与基准比对的检查）"
    print(f"全部通过：{len(repo.files())} 个文件，比对基准 {base}。")
    return 0


def _power(args: argparse.Namespace) -> int:
    years = args.days / args.days_per_year
    hurdle = stats.min_detectable_sharpe(years, args.t, args.power)
    print(
        f"样本 {args.days:g} 天（{years:.2f} 年）：要有 {args.power:.0%} 的把握得到 "
        f"t ≥ {args.t:g}，年化夏普至少约 {hurdle:.2f}。"
    )
    if args.trials > 1:
        noise = stats.expected_max_sharpe(args.trials, years)
        print(f"累计试了 {args.trials} 次：纯噪声里最好的那个，年化夏普预期约 {noise:.2f}。")
    print("（正态近似，是下限；肥尾和自相关会让真实门槛更高。）")
    return 0


def _ledger_append(args: argparse.Namespace) -> int:
    payload = json.loads(args.payload)
    if not isinstance(payload, dict):
        print("记录必须是 JSON 对象")
        return 2
    record = ledger.append(Path(args.file), payload)
    print(f"已追加第 {record['seq']} 条：{record['hash'][:12]}")
    return 0


def _inherit_scan(args: argparse.Namespace) -> int:
    root = Path(args.repo).resolve()
    config = tomllib.loads((root / "config" / "inheritance.toml").read_text("utf-8"))
    sources = {}
    for item in args.source:
        name, _, path = item.partition("=")
        sources[name] = Path(path).resolve()
    inherit.scan(config, sources, root / "registry" / inherit.OUT_DIR)
    print("已生成 registry/inherited/")
    return 0


def _inherit_verify(args: argparse.Namespace) -> int:
    problems = inherit.verify(Path(args.repo).resolve())
    for problem in problems:
        print(problem)
    if problems:
        return 1
    print("继承记录与固定提交逐字节一致。")
    return 0


def _storage_check(args: argparse.Namespace) -> int:
    if args.local:
        store: storage.Store = storage.LocalStore(Path(args.local))
        where = "本机目录"
    else:
        try:
            cfg = storage.load_config(Path(args.repo))
            store = storage.GcsStore(cfg["bucket"], cfg["project_id"])
        except Exception as exc:
            print(f"连不上谷歌云存储：{type(exc).__name__}: {exc}"[:300])
            return 2
        where = "谷歌云存储桶"
    steps = storage.self_check(store, expect_append_only=args.expect_append_only)
    for step in steps:
        line = f"{'通过' if step.ok else '失败'}  {step.name}"
        if not step.ok and step.detail:
            line += f"：{step.detail}"
        print(line)
    failed = sum(not step.ok for step in steps)
    if failed:
        print(f"\n{where}自检失败：{failed} 项。")
        return 1
    print(f"\n{where}自检全部通过。")
    return 0


def _mb(n: int) -> str:
    return f"{n / 1e6:,.1f} MB"


def _store_factory(args: argparse.Namespace) -> tuple[Callable[[], storage.Store], int]:
    """A store maker for this command, and the size the store may grow to."""
    if args.local:
        local = storage.LocalStore(Path(args.local))
        return (lambda: local), 10**15  # this machine's disk is not billed
    cfg = storage.load_config(Path(args.repo))
    limit = storage.max_bucket_bytes(Path(args.repo))
    return (lambda: storage.GcsStore(cfg["bucket"], cfg["project_id"])), limit


def _record_binance(args: argparse.Namespace) -> int:
    api = binance_api
    client = api.Client(api.http_get)
    try:
        if args.probe:
            status = api.probe(client)
            print(f"Binance 合约接口的状态码：{status}（200 表示这里能录）")
            return 0 if status == 200 else 1
        factory, limit = _store_factory(args)
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        commit = os.environ.get("SQP_CODE_COMMIT", "")  # set by scripts/recorder/bootstrap.py
        report = api.record(client, factory(), now_ms=now_ms, limit_bytes=limit, code_commit=commit)
    except api.Unreachable as exc:
        print(f"Binance 合约接口没有放行，状态码 {exc}（451 表示这个地区被拒绝）。什么都没写。")
        return 1
    except api.Banned:
        print("Binance 暂时封了这个地址（418），已经停下。等下一次定时运行再试。")
        return 2
    except api.NotFinal as exc:
        print(f"合约列表或快照没取到，这次没有录历史数据：{exc}"[:300])
        return 1
    print(f"USDT 永续合约：{report.symbols} 个；请求 {client.requests} 次")
    print(f"写入：{'、'.join(report.written) or '无'}")
    if report.nothing_new:
        print(f"没有新数据：{'、'.join(report.nothing_new)}")
    if report.healed:
        print(f"补写了上次没写成的清单：{'、'.join(report.healed)}")
    if report.refused:
        print(f"接口明确拒绝、不会再试的请求：{report.refused} 个（例如合约已下架）")
    print(f"本次写入约 {_mb(report.stored_bytes)}")
    used = f"已用约 {_mb(report.bucket_bytes)}"
    print(f"本机目录{used}" if args.local else f"存储桶{used}，上限 {_mb(limit)}")
    if report.failed:
        print(f"没写成、下次重试：{len(report.failed)} 项")
        for line in report.failed:
            print(f"  {line}")
    return 1 if report.failed else 0


def _shadow_run_u1(args: argparse.Namespace) -> int:
    api = binance_api
    client = api.Client(api.http_get)
    try:
        if args.probe:
            status = api.probe(client)
            print(f"G5 影子探针：Binance 公开接口状态码 {status}（200 表示可采集）")
            return 0 if status == 200 else 1
        factory, limit = _store_factory(args)
        if args.date:
            target = datetime.fromisoformat(f"{args.date}T00:05:00+00:00")
            now_ms = int(target.timestamp() * 1000)
        else:
            now_ms = int(datetime.now(UTC).timestamp() * 1000)
        commit = os.environ.get("SQP_CODE_COMMIT", "")
        notices = {
            s.strip().upper() for s in (args.delisting_notices or "").split(",") if s.strip()
        }
        summary = shadow_u1.run_daily_shadow(
            client,
            factory(),
            now_ms=now_ms,
            limit_bytes=limit,
            code_commit=commit,
            external_delisting_notices=notices,
        )
    except api.Unreachable as exc:
        print(f"Binance 公开接口拒绝访问，状态码 {exc}（451 表示地区受限）。未写入影子记录。")
        return 1
    except api.Banned:
        print("Binance 暂时限流封禁（418），影子作业已安全停止。")
        return 2
    except api.NotFinal as exc:
        print(f"上游公开数据暂不完整，本次未写入影子记录：{exc}"[:300])
        return 1
    except Exception as exc:
        print(f"G5 影子运行失败：{type(exc).__name__}: {exc}"[:300])
        return 1
    if summary.already_existed:
        print(
            f"G5 影子记录已存在（跳过重复写）：日期 {summary.day}，"
            f"记录 {summary.record_key}，哈希 {summary.record_hash[:12]}"
        )
        return 0
    mode_txt = "周度调仓日" if summary.is_rebalance_day else "日常风控检查日"
    print(f"G5 影子运行完成：{summary.day}（{mode_txt}），提交 {summary.code_commit or '未设'}")
    print(
        f"持仓计数：冻结 T-0006={summary.frozen_holdings}，"
        f"退市风控版={summary.risk_controlled_holdings}，"
        f"风控触发={summary.risk_alert_count}"
    )
    print(
        f"盘口实测：记录深度合约 {summary.depth_symbols_recorded} 个"
        f"（400 已下架拒绝 {summary.depth_refused} 个）"
    )
    print(
        f"私有存储记录：{summary.record_key}（哈希 {summary.record_hash[:12]}，"
        f"前序 {summary.prev_hash[:12]}）"
    )
    if summary.warnings:
        print(f"告警：{len(summary.warnings)} 项")
        for line in summary.warnings:
            print(f"  {line}")
    return 1 if summary.warnings else 0


def _resolve_verify_code_commit(args: argparse.Namespace) -> str:
    explicit = (getattr(args, "code_commit", "") or "").strip()
    if explicit:
        return explicit
    for env_key in ("SQP_CODE_COMMIT", "GITHUB_SHA"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val
    try:
        out = subprocess.check_output(
            ["git", "-C", str(Path(args.repo).resolve()), "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        if len(out) == 40:
            return out
    except Exception:
        pass
    return ""


def _shadow_verify_depth(args: argparse.Namespace) -> int:
    from datetime import timedelta

    factory, _ = _store_factory(args)
    day_str = args.date if args.date else (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    code_commit = _resolve_verify_code_commit(args)
    agg_window_ms = round(args.agg_window_seconds * 1000)
    try:
        outcome = shadow_u1.verify_shadow_day_against_vision(
            factory(),
            day_str,
            max_time_gap_minutes=args.max_gap_minutes,
            agg_window_ms=agg_window_ms,
            bbo_tolerance_bps=args.bbo_tolerance_bps,
            code_commit=code_commit,
        )
    except FileNotFoundError as exc:
        print(str(exc))
        return 1
    except Exception as exc:
        print(f"盘口深度交叉核验失败：{type(exc).__name__}: {exc}"[:300])
        return 1

    checks = outcome.depth_checks
    bbo_checks = outcome.bbo_checks
    write_msg = (
        f"详细核验结果已写入私有存储：{outcome.out_key}"
        if outcome.written
        else f"与已有报告相同，未新写：{outcome.out_key}"
    )
    if not checks:
        print(f"{day_str} 无调仓或风控触发的盘口深度记录（0 个合约）；{write_msg}")
        return 0

    ok_n = sum(1 for c in checks if c.status == "ok")
    bound_ok_n = sum(1 for c in checks if c.status == "bound_ok")
    insuff_n = sum(1 for c in checks if c.status == "levels_insufficient")
    mismatch_n = sum(1 for c in checks if c.status == "depth_mismatch")
    missing_n = sum(1 for c in checks if c.status == "missing_vision_archive")
    stale_n = sum(1 for c in checks if c.status == "stale_timestamp")
    err_n = sum(1 for c in checks if c.status == "parse_error")

    bbo_ok_n = sum(1 for c in bbo_checks if c.status == "ok")
    bbo_one_n = sum(1 for c in bbo_checks if c.status == "one_sided_ok")
    bbo_notrade_n = sum(1 for c in bbo_checks if c.status == "no_trades_in_window")
    bbo_mis_n = sum(1 for c in bbo_checks if c.status == "bbo_mismatch")
    bbo_inv_n = sum(1 for c in bbo_checks if c.status == "invalid_bbo")
    bbo_miss_n = sum(1 for c in bbo_checks if c.status == "missing_agg_archive")
    bbo_err_n = sum(1 for c in bbo_checks if c.status == "parse_error")

    commit_label = outcome.code_commit[:12] if outcome.code_commit else "未设"
    print(
        f"Binance Vision bookDepth 核验完成（{day_str}，代码 {commit_label}）："
        f"共 {len(checks)} 个合约，双边通过 {ok_n}、单侧上界通过 {bound_ok_n}、"
        f"档位缺失 {insuff_n}、深度偏差超限 {mismatch_n}、缺公开归档 {missing_n}、"
        f"时间差超限 {stale_n}、解析失败 {err_n}"
    )
    print(
        f"Binance Vision aggTrades 买一/卖一核验（{day_str}）："
        f"共 {len(bbo_checks)} 个合约，双向通过 {bbo_ok_n}、单侧通过 {bbo_one_n}、"
        f"窗口无成交 {bbo_notrade_n}、BBO偏差超限 {bbo_mis_n}、BBO无效 {bbo_inv_n}、"
        f"缺成交归档 {bbo_miss_n}、解析失败 {bbo_err_n}"
    )
    print(write_msg)

    if (
        mismatch_n > 0
        or stale_n > 0
        or err_n > 0
        or insuff_n > 0
        or bbo_mis_n > 0
        or bbo_inv_n > 0
        or bbo_err_n > 0
    ):
        return 1
    if missing_n > 0 or bbo_miss_n > 0 or (ok_n + bound_ok_n == 0) or (bbo_ok_n + bbo_one_n == 0):
        print("今天核验不完整或未完成有效数值比对，不算通过（公开归档通常次日发布，可稍后重跑）")
        return 2
    return 0


def _data_sync(args: argparse.Namespace) -> int:
    root = Path(args.repo)
    source = vision.load_source(root)
    only = {s.strip() for s in args.symbols.split(",") if s.strip()} if args.symbols else None
    factory, limit = _store_factory(args)
    store = factory()
    sizes = store.sizes()
    total = sum(sizes.values())
    symbols = vision.resolve_symbols(vision.http_get, source, only)
    remotes = vision.list_upstream(vision.http_get, source, symbols, args.workers)
    stored = {k: v for k, v in sizes.items() if k.startswith(vision.RAW_PREFIX)}
    plan = vision.make_plan(remotes, stored, vision.recorded_etags(store), limit - total)
    sets = "，".join(f"{name} {len(names)} 个" for name, names in symbols.items())
    print(f"合约：{sets}")
    print(f"上游归档：{plan.upstream} 个文件，共 {_mb(plan.upstream_bytes)}")
    print(f"已存：{plan.present} 个；本次要下载：{len(plan.fetch)} 个")
    if plan.changed:
        print(f"上游替换过的已存文件：{len(plan.changed)} 个（不覆盖，记进清单）")
    if plan.capped:
        print(f"超出存储上限、这次不下载：{plan.capped} 个（上限 {_mb(limit)}）")
    if args.dry_run:
        print("只列计划，没有下载。")
        return 0
    run_id = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"
    step = max(1, len(plan.fetch) // 10)

    def progress(done: int) -> None:
        if done % step == 0 or done == len(plan.fetch):
            print(f"进度：{done}/{len(plan.fetch)}", flush=True)

    outcome = vision.mirror(
        plan,
        fetch=vision.http_get,
        site=source.site,
        store_factory=factory,
        run_id=run_id,
        workers=args.workers,
        progress=progress,
    )
    print(f"已下载并校验：{outcome.stored} 个，共 {_mb(outcome.stored_bytes)}")
    if outcome.already:
        print(f"下载期间已被写入、跳过：{outcome.already} 个")
    print(f"存储桶合计：约 {_mb(total + outcome.stored_bytes)}")
    if outcome.failed:
        print(f"失败：{len(outcome.failed)} 个。前几个：")
        for line in outcome.failed[:5]:
            print(f"  {line}")
    return 1 if outcome.failed or plan.capped else 0


def _data_gen1(args: argparse.Namespace) -> int:
    root = Path(args.repo)
    branches = gen1.load_branches(root)
    factory, limit = _store_factory(args)
    store = factory()
    room = limit - sum(store.sizes().values())
    now = datetime.now(UTC)
    run_id = f"{now:%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"
    report = gen1.import_branches(
        branches, Path(args.clones), store, run_id=run_id, room=room, now=now
    )
    for line in report.lines:
        print(line)
    print(f"清单：{report.manifest}" if report.manifest else "没有新提交，不写清单。")
    for alarm in report.alarms:
        print(f"报警：{alarm}")
    return 1 if report.alarms else 0


def _data_build(args: argparse.Namespace) -> int:
    source = vision.load_source(Path(args.repo))
    factory, limit = _store_factory(args)
    total = sum(factory().sizes().values())
    outcomes = build.build(source, factory, room=limit - total, workers=args.workers)
    for dataset, outcome in outcomes.items():
        line = f"{dataset}：新建 {outcome.parts} 个分块，{outcome.rows:,} 行，{_mb(outcome.bytes)}"
        if outcome.duplicates:
            line += f"；内容重复、只留一份的归档 {outcome.duplicates} 个"
        print(line)
        if outcome.checksums:
            print(f"  给以前建的分块补写校验值：{outcome.checksums} 个")
        if outcome.capped:
            print(f"  超出存储上限、这次没写：{len(outcome.capped)} 个月份")
    return 1 if any(o.capped for o in outcomes.values()) else 0


def _trial_run(args: argparse.Namespace) -> int:
    root = Path(args.repo)
    factory, _ = _store_factory(args)
    store = factory()
    failed, attempted = 0, set()
    while True:
        # Without a number, run every card that can run; a repeat becomes runnable once
        # its original has finished, so look again until nothing new is runnable.
        try:
            wanted = [args.trial] if args.trial else run.pending(root, store)
        except run.TrialRefused as exc:
            print(f"拒绝：{exc}")
            return 1
        wanted = [tid for tid in wanted if tid not in attempted]
        if not wanted:
            break
        for tid in wanted:
            attempted.add(tid)
            failed += _run_one(root, store, tid)
    if not attempted:
        print("没有等着跑的试验卡。")
    return 1 if failed else 0


def _trial_code_hashes(args: argparse.Namespace) -> int:
    from sqp.data.pit import blind_code_hashes

    root = Path(args.repo).resolve()
    try:
        hashes = blind_code_hashes(root, args.study, from_main=args.from_main)
    except (ValueError, FileNotFoundError) as exc:
        print(f"无法计算 9 文件哈希：{exc}")
        return 2
    print(json.dumps(hashes, indent=2, sort_keys=True))
    return 0


def _trial_replay(args: argparse.Namespace) -> int:
    root = Path(args.repo).resolve()
    factory, _ = _store_factory(args)
    store = factory()
    expected_commit = args.expected_commit.strip() or None
    trial_id = (args.trial or "").strip()
    try:
        if args.post_run:
            results = replay.replay_post_run(
                root, store, trial_id=trial_id, expected_commit=expected_commit
            )
            if not results:
                print("本次运行没有需要进程外重放验真的受保护普通分段试验。")
                return 0
        else:
            if not trial_id:
                print("缺少试验编号（手动重放必须指定试验编号，例如 T-0008）")
                return 2
            results = [replay.replay_trial(root, store, trial_id, expected_commit=expected_commit)]
    except replay.ReplayMismatchError as exc:
        print(f"重放失败：{exc}")
        return 1
    for res in results:
        print(
            f"进程外重放一致：{res.trial_id}（提交 {res.code_commit[:12]}，判定：{res.verdict}）\n"
            f"  verdict_sha256: {res.verdict_sha256}\n"
            f"  protocol_sha256: {res.protocol_sha256}\n"
            f"  returns_sha256: {res.returns_sha256}\n"
            f"  adjudication_inputs_sha256: {res.adjudication_inputs_sha256}"
        )
    return 0


_error_name = run.error_name


def _run_one(root: Path, store: storage.Store, tid: str) -> int:
    """Run one card and print only names and fingerprints; 1 if it did not finish cleanly."""
    try:
        done = run.run_trial(root, store, tid)
    except run.TrialRefused as exc:
        print(f"{tid} 拒绝：{exc}")
        return 1
    except run.BlindTrialFailed:
        print(
            f"{tid} 盲复现出错（详情不打印到公开日志，请查看存储桶中的 "
            f"ledger/trials/{tid}.failed.json）。这次已开始，计入试验次数（决策 0025）"
        )
        return 1
    except Exception as exc:  # only the type: a message may carry numbers (decision 0011)
        print(f"{tid} 出错：{_error_name(exc)}。这次已开始，计入试验次数（决策 0025）")
        for frame in traceback.extract_tb(exc.__traceback__):  # where, never the values
            if "studies" not in Path(frame.filename).parts:
                print(f"  {frame.filename}:{frame.lineno} {frame.name}")
        return 1
    for line in done.lines:
        print(line)
    for alarm in done.alarms:
        print(f"报警：{alarm}")
    return 1 if done.alarms else 0


def _data_profile(args: argparse.Namespace) -> int:
    root = Path(args.repo)
    factory, _ = _store_factory(args)
    store = factory()
    pit = PointInTime(root, store, cache_dir=Path(args.cache) if args.cache else None)
    try:
        key, fingerprint, existed = profile.write_profile(pit, store, root)
    except RuntimeError as exc:
        print(exc)
        return 1
    print(f"画像：{key}")
    print(f"指纹：{fingerprint}")
    print(f"输入：{len(pit.inputs)} 个分块")
    print("和已存的画像一模一样：重算一致。" if existed else "已写入；同名的 .md 是给人看的摘要。")
    return 0


def _data_sync_u2_base(args: argparse.Namespace) -> int:
    root = Path(args.repo)
    factory, limit = _store_factory(args)
    store = factory()
    used = sum(store.sizes().values())
    room = max(0, limit - used)
    sources = ("us-treasury", "kenneth-french") if args.source == "all" else (args.source,)
    failed = 0
    capped = 0
    for src in sources:
        if src == "us-treasury":
            rep = u2_base.sync_us_treasury(
                root,
                store,
                start_year=args.start_year,
                end_year=args.end_year,
                room=room,
                dry_run=args.dry_run,
            )
        else:
            rep = u2_base.sync_kenneth_french(root, store, room=room, dry_run=args.dry_run)
        room = max(0, room - rep.bytes_written)
        action = "计划同步" if args.dry_run else "已写入"
        print(
            f"[{rep.source}] {action} {len(rep.written)} 个对象（{_mb(rep.bytes_written)}），"
            f"跳过已存在 {rep.skipped_existing}、未变化 {rep.skipped_unchanged}"
        )
        if rep.manifest:
            print(f"[{rep.source}] 清单：{rep.manifest}")
        if rep.capped:
            capped += len(rep.capped)
            print(f"[{rep.source}] 触及存储上限未写：{len(rep.capped)} 个")
        if rep.failed:
            failed += len(rep.failed)
            print(f"[{rep.source}] 失败 {len(rep.failed)} 项：")
            for line in rep.failed:
                print(f"  {line}")
    return 1 if (failed or capped) else 0


def _data_build_u2_base(args: argparse.Namespace) -> int:
    factory, limit = _store_factory(args)
    store = factory()
    used = sum(store.sizes().values())
    room = max(0, limit - used)
    sources = ("us-treasury", "kenneth-french") if args.source == "all" else (args.source,)
    capped = 0
    failed = 0
    for src in sources:
        rep = (
            u2_base.build_us_treasury(store, room=room)
            if src == "us-treasury"
            else u2_base.build_kenneth_french(store, room=room)
        )
        room = max(0, room - rep.bytes_written)
        capped += len(rep.capped)
        failed += len(rep.failed)
        print(
            f"[{rep.source}] 新建分块 {rep.parts} 个、{rep.rows:,} 行（{_mb(rep.bytes_written)}）"
        )
        if rep.capped:
            print(f"[{rep.source}] 触及存储上限未写：{len(rep.capped)} 个")
        if rep.failed:
            print(f"[{rep.source}] 失败 {len(rep.failed)} 项：")
            for line in rep.failed:
                print(f"  {line}")
    return 1 if (capped or failed) else 0


def _data_inventory(args: argparse.Namespace) -> int:
    root = Path(args.repo)
    factory, limit = _store_factory(args)
    store = factory()
    inv = inventory.inspect_bucket(
        root,
        store,
        limit_bytes=limit,
        check_month=args.check_month or None,
        inspect_gen1_dates=args.inspect_gen1_dates,
    )
    if args.json:
        print(json.dumps(inv.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(inventory.format_inventory(inv))
    return 0


def _default_neff_draws() -> int:
    proto_path = Path(config.PROTOCOL_PATH)
    if proto_path.is_file():
        proto = config.load_protocol(proto_path.read_text(encoding="utf-8"))
        eff = proto.get("effective_trials")
        if isinstance(eff, dict) and isinstance(eff.get("mc_draws"), int):
            return int(eff["mc_draws"])
    return 4000


def _calibrate(args: argparse.Namespace) -> int:
    neff_draws = args.neff_draws if args.neff_draws is not None else _default_neff_draws()
    thresholds = calibration.GateThresholds(
        t_stat=args.t,
        deflated_sharpe=args.dsr,
        drop_best_periods=args.drop_best,
        min_positive_quarters=args.min_quarters,
    )
    results = calibration.calibrate_null_thresholds(
        periods=args.days,
        periods_per_year=args.days_per_year,
        replications=args.replications,
        trials_per_rep=args.trials,
        pairwise_corr=args.corr,
        thresholds=thresholds,
        neff_draws=neff_draws,
        seed=args.seed,
    )
    print(
        f"纯噪声误报率校准（样本 {args.days} 期 / 年化 {args.days_per_year:g}，"
        f"每轮 {args.trials} 次试验、相关系数 {args.corr:.2f}，"
        f"重复 {args.replications} 轮，N_eff MC 抽样 {neff_draws}，种子 {args.seed}）"
    )
    print(
        f"门槛：t ≥ {args.t:g}，DSR ≥ {args.dsr:g}，"
        f"去最好 {args.drop_best} 期仍正，正收益季度 ≥ {args.min_quarters}/4"
    )
    print(
        "| 噪声体制 | 有效试验 N_eff | 原始 t 误报率 | HAC t 误报率 | HAC+原DSR "
        "| 全套门禁误报率 | 均值最大夏普 | 95%分位最大夏普 |"
    )
    print("|---|---|---|---|---|---|---|---|")
    for r in results:
        print(
            f"| {r.regime} | {r.mean_effective_trials:.2f} | "
            f"{r.fpr_raw_t:.2%} | {r.fpr_hac_t:.2%} | "
            f"{r.fpr_hac_and_dsr_raw:.2%} | {r.fpr_full_protocol:.2%} | "
            f"{r.mean_max_sharpe:.2f} | {r.p95_max_sharpe:.2f} |"
        )
    if args.engine_panel:
        eng = calibration.calibrate_engine_panel_noise(
            replications=args.panel_replications,
            periods_per_year=args.days_per_year,
            t_threshold=args.t,
            seed=args.seed,
        )
        print(
            f"\n真实横截面引擎纯噪声核验（{eng.replications} 轮 × {eng.symbols} 品种 "
            f"× {eng.periods} 期，单边成本 {eng.cost_rate:.4%}）："
            f"毛夏普均值 {eng.mean_gross_sharpe:+.2f}（HAC 误报率 {eng.fpr_gross_t_hac:.2%}），"
            f"净夏普均值 {eng.mean_net_sharpe:+.2f}（HAC 误报率 {eng.fpr_net_t_hac:.2%}）。"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sqp", description="self-quant-pro：治理检查与研究工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("check", help="运行全部治理检查")
    p.add_argument("--repo", default=".", help="要检查的仓库，默认当前目录")
    p.add_argument("--base", help="比对基准：PR 的目标提交，或推送之前的提交")
    p.set_defaults(func=_check)

    p = sub.add_parser("power", help="注册前的功效与多重检验门槛")
    p.add_argument("--days", type=float, required=True, help="样本长度（天）")
    p.add_argument("--days-per-year", type=float, default=365.0, help="加密 365，股票 252")
    p.add_argument("--t", type=float, default=3.0, help="t 统计量门槛")
    p.add_argument("--power", type=float, default=0.8, help="想要的把握")
    p.add_argument("--trials", type=int, default=0, help="累计试验次数（含继承的）")
    p.set_defaults(func=_power)

    p = sub.add_parser("calibrate", help="G3 纯噪声误报率校准（全合成数据，不计试验次数）")
    p.add_argument("--days", type=int, default=639, help="样本长度（期数），默认 U1 确认集 639")
    p.add_argument("--days-per-year", type=float, default=365.0, help="加密 365，股票 252")
    p.add_argument("--replications", type=int, default=400, help="蒙特卡洛重复轮数")
    p.add_argument(
        "--trials",
        type=int,
        default=10,
        help="每轮挑最优的试验次数（1=单次，>1=族内多重检验）",
    )
    p.add_argument("--corr", type=float, default=0.0, help="族内试验成对相关系数（0 到 <1）")
    p.add_argument("--t", type=float, default=3.0, help="t 统计量门槛")
    p.add_argument("--dsr", type=float, default=0.95, help="折损夏普（DSR）门槛")
    p.add_argument("--drop-best", type=int, default=2, help="去掉最好的期数后收益仍须为正")
    p.add_argument("--min-quarters", type=int, default=3, help="4 等分期内正收益期数下限")
    p.add_argument(
        "--neff-draws",
        type=int,
        default=None,
        help="有效独立试验数蒙特卡洛抽样次数（默认读取 config/protocol.toml 的 mc_draws）",
    )
    p.add_argument("--seed", type=int, default=42, help="固定随机种子")
    p.add_argument(
        "--engine-panel",
        action="store_true",
        help="同时跑真实横截面引擎端到端纯噪声核验",
    )
    p.add_argument("--panel-replications", type=int, default=25, help="横截面引擎核验轮数")
    p.set_defaults(func=_calibrate)

    p = sub.add_parser("ledger", help="账本工具")
    ledger_sub = p.add_subparsers(dest="ledger_command", required=True)
    a = ledger_sub.add_parser("append", help="在账本末尾追加一条记录")
    a.add_argument("file", help="账本文件，例如 registry/ledger/approvals.jsonl")
    a.add_argument("payload", help="一条 JSON 对象")
    a.set_defaults(func=_ledger_append)

    p = sub.add_parser("inherit", help="继承记录")
    inherit_sub = p.add_subparsers(dest="inherit_command", required=True)
    s = inherit_sub.add_parser("scan", help="从前代仓库的干净副本生成 registry/inherited/")
    s.add_argument("--source", action="append", required=True, metavar="名字=路径")
    s.add_argument("--repo", default=".")
    s.set_defaults(func=_inherit_scan)
    v = inherit_sub.add_parser("verify", help="按固定提交重新生成并逐字节比对（需要联网）")
    v.add_argument("--repo", default=".")
    v.set_defaults(func=_inherit_verify)

    p = sub.add_parser("storage", help="存储工具")
    storage_sub = p.add_subparsers(dest="storage_command", required=True)
    c = storage_sub.add_parser("check", help="自检：写一个小标记文件，确认只增不改")
    c.add_argument("--repo", default=".", help="读哪个仓库的 config/storage.toml")
    c.add_argument("--local", help="检查这个本机目录，而不是谷歌云存储桶")
    c.add_argument(
        "--expect-append-only",
        action="store_true",
        help="同时确认权限层拒绝覆盖和删除；只在 GitHub 的数据工作流里用",
    )
    c.set_defaults(func=_storage_check)

    p = sub.add_parser("data", help="数据层")
    data_sub = p.add_subparsers(dest="data_command", required=True)
    d = data_sub.add_parser("sync", help="把 Binance 公开数据站的月度归档原样存进存储（只增不改）")
    d.add_argument("--repo", default=".", help="读哪个仓库的数据源登记和存储配置")
    d.add_argument("--local", help="存进这个本机目录，而不是谷歌云存储桶")
    d.add_argument("--symbols", help="只同步这些永续合约（逗号分隔）及其现货，默认全部")
    d.add_argument("--dry-run", action="store_true", help="只列出计划，不下载")
    d.add_argument("--workers", type=int, default=16, help="并发数")
    d.set_defaults(func=_data_sync)
    g = data_sub.add_parser("gen1", help="把第一代录下的数据连同 git 历史归档进存储（只增不改）")
    g.add_argument("--repo", default=".", help="读哪个仓库的数据源登记和存储配置")
    g.add_argument("--local", help="存进这个本机目录，而不是谷歌云存储桶")
    g.add_argument("--clones", default=".gen1", help="第一代仓库的克隆放在哪里，每个仓库一个子目录")
    g.set_defaults(func=_data_gen1)
    b = data_sub.add_parser("build", help="把存好的归档整理成研究用的月度表（只增不改）")
    b.add_argument("--repo", default=".", help="读哪个仓库的数据源登记和存储配置")
    b.add_argument("--local", help="用这个本机目录，而不是谷歌云存储桶")
    b.add_argument("--workers", type=int, default=16, help="并发数")
    b.set_defaults(func=_data_build)
    f = data_sub.add_parser(
        "profile", help="重算 U1 探索集的数据画像，结果只写进存储（不打印数字）"
    )
    f.add_argument("--repo", default=".", help="读哪个仓库的研究宇宙和存储配置")
    f.add_argument("--local", help="用这个本机目录，而不是谷歌云存储桶")
    f.add_argument("--cache", help="把读过的月度表缓存在这个本机目录")
    f.set_defaults(func=_data_profile)
    su = data_sub.add_parser(
        "sync-u2-base",
        help="同步 U2 零成本基础源（美国财政部利率曲线与 Kenneth French 因子库，只增不改）",
    )
    su.add_argument("--repo", default=".", help="读哪个仓库的数据源登记和存储配置")
    su.add_argument("--local", help="存进这个本机目录，而不是谷歌云存储桶")
    su.add_argument(
        "--source",
        choices=("all", "us-treasury", "kenneth-french"),
        default="all",
        help="同步哪个数据源，默认全部",
    )
    su.add_argument("--start-year", type=int, help="财政部起始年份（可选）")
    su.add_argument("--end-year", type=int, help="财政部截止年份（可选）")
    su.add_argument("--dry-run", action="store_true", help="只列出计划，不下载")
    su.set_defaults(func=_data_sync_u2_base)
    bu = data_sub.add_parser(
        "build-u2-base",
        help="把存好的 U2 零成本基础源整理成带校验和的 Parquet 研究表（只增不改）",
    )
    bu.add_argument("--repo", default=".", help="读哪个仓库的存储配置")
    bu.add_argument("--local", help="用这个本机目录，而不是谷歌云存储桶")
    bu.add_argument(
        "--source",
        choices=("all", "us-treasury", "kenneth-french"),
        default="all",
        help="整理哪个数据源，默认全部",
    )
    bu.set_defaults(func=_data_build_u2_base)
    iv = data_sub.add_parser(
        "inventory",
        help="只读盘点存储桶覆盖度与缺口（Vision/东京录制/第一代 Deribit GEX/U2，零交易数值）",
    )
    iv.add_argument("--repo", default=".", help="读哪个仓库的数据源登记和存储配置")
    iv.add_argument("--local", help="盘点这个本机目录，而不是谷歌云存储桶")
    iv.add_argument(
        "--check-month",
        default="",
        help="核对 Binance Vision 目标月是否已就绪（例如 2026-11）",
    )
    iv.add_argument(
        "--inspect-gen1-dates",
        action="store_true",
        help="还原第一代 git bundle 仅统计提交日期与缺失天数（不输出任何行情数值）",
    )
    iv.add_argument("--json", action="store_true", help="以 JSON 格式输出元数据")
    iv.set_defaults(func=_data_inventory)

    p = sub.add_parser("record", help="录制（决策 0027）")
    record_sub = p.add_subparsers(dest="record_command", required=True)
    rb = record_sub.add_parser(
        "binance-um", help="从 Binance U 本位合约的公开行情接口录数据，原样存进存储（只增不改）"
    )
    rb.add_argument("--repo", default=".", help="读哪个仓库的存储配置")
    rb.add_argument("--local", help="存进这个本机目录，而不是谷歌云存储桶")
    rb.add_argument("--probe", action="store_true", help="只测这里能不能连上，打印状态码")
    rb.set_defaults(func=_record_binance)

    p = sub.add_parser("shadow", help="G5 前向影子运行与盘口实测核验（决策 0046、0048）")
    shadow_sub = p.add_subparsers(dest="shadow_command", required=True)
    sr = shadow_sub.add_parser(
        "run-u1",
        help=(
            "执行一次 U1（H-0009）每日双轨影子计算、退市风控与盘口实测"
            "（只增写私有存储，零行情输出）"
        ),
    )
    sr.add_argument("--repo", default=".", help="读哪个仓库的存储配置")
    sr.add_argument("--local", help="存进这个本机目录，而不是谷歌云存储桶")
    sr.add_argument("--date", default="", help="指定 UTC 日期（YYYY-MM-DD，默认当前 UTC）")
    sr.add_argument(
        "--delisting-notices",
        default="",
        help="可选：逗号分隔的交易所下架公告合约列表（例如 ABCUSDT,XYZUSDT）",
    )
    sr.add_argument("--probe", action="store_true", help="只测这里能否连上 Binance 公开接口")
    sr.set_defaults(func=_shadow_run_u1)
    sv = shadow_sub.add_parser(
        "verify-depth",
        help="用 Binance Vision 公开 bookDepth 与 aggTrades 交叉核验东京盘口深度与买一/卖一",
    )
    sv.add_argument("--repo", default=".", help="读哪个仓库的存储配置")
    sv.add_argument("--local", help="读取和写入这个本机目录，而不是谷歌云存储桶")
    sv.add_argument("--date", default="", help="要核验的 UTC 日期（YYYY-MM-DD，默认昨天）")
    sv.add_argument(
        "--max-gap-minutes",
        type=float,
        default=15.0,
        help="东京实测与公开深度归档快照允许的最大时间差（分钟，默认 15）",
    )
    sv.add_argument(
        "--agg-window-seconds",
        type=float,
        default=2.0,
        help="aggTrades 买一/卖一核验的时间窗口半径（秒，默认 ±2）",
    )
    sv.add_argument(
        "--bbo-tolerance-bps",
        type=float,
        default=shadow_u1.DEFAULT_BBO_TOLERANCE_BPS,
        help="东京买一/卖一与公开成交价允许的最大偏差（bps，默认 20）",
    )
    sv.add_argument(
        "--code-commit",
        default="",
        help="可选：显式写入核验报告的代码提交号（默认取 SQP_CODE_COMMIT / GITHUB_SHA / HEAD）",
    )
    sv.set_defaults(func=_shadow_verify_depth)

    p = sub.add_parser("trial", help="试验（决策 0025）：先在 main 上登记，再跑")
    trial_sub = p.add_subparsers(dest="trial_command", required=True)
    r = trial_sub.add_parser("run", help="跑一张已登记的试验卡；不写编号就跑所有还没跑过的")
    r.add_argument("trial", nargs="?", default="", help="试验编号，例如 T-0001")
    r.add_argument("--repo", default=".", help="读哪个仓库的试验账本和存储配置")
    r.add_argument("--local", help="用这个本机目录，而不是谷歌云存储桶")
    r.set_defaults(func=_trial_run)
    h = trial_sub.add_parser(
        "code-hashes",
        help="生成盲复现金库批准所需的 9 文件 code_sha256 JSON（决策 0033）",
    )
    h.add_argument("study", help="研究名称，例如 btc_eth_001")
    h.add_argument("--repo", default=".", help="仓库目录，默认当前目录")
    h.add_argument(
        "--from-main",
        action="store_true",
        help="从 refs/remotes/origin/main 读取 9 个文件字节而不是工作区",
    )
    h.set_defaults(func=_trial_code_hashes)
    rp = trial_sub.add_parser(
        "replay",
        help=(
            "在干净子进程中按记录提交号重放受保护分段裁决，"
            "由父进程逐字节核对 verdict.json（门禁 E5）"
        ),
    )
    rp.add_argument(
        "trial",
        nargs="?",
        default="",
        help="试验编号，例如 T-0008（搭配 --post-run 时可留空）",
    )
    rp.add_argument("--repo", default=".", help="仓库目录，默认当前目录")
    rp.add_argument("--local", help="用这个本机目录，而不是谷歌云存储桶")
    rp.add_argument(
        "--expected-commit",
        default="",
        help="要求试验记录的 code_commit 等于该 40 位提交号（如 GITHUB_SHA）",
    )
    rp.add_argument(
        "--post-run",
        action="store_true",
        help="试验工作流后置验真：非受保护分段自动跳过，留空编号时验真本次提交完成的全部受保护试验",
    )
    rp.set_defaults(func=_trial_replay)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
