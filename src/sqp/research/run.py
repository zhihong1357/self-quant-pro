"""Run one registered trial (decision 0025).

Order, so that nothing is read before it is on record:

1. the card must be merged on main, and the whole trials ledger must check out;
2. only GitHub Actions running main's code, started by a schedule or by hand;
3. every trial writes `ledger/trials/<T>.started.json`, then a confirmation trial
   also writes `ledger/confirmations/<universe>/<H>.json`. Both are append-only, so
   a second run of the same card (a GitHub re-run included), or a second
   confirmation of a hypothesis, is refused before it reads anything; a run that
   crashes after the first marker still counts and is never picked up again;
4. the study runs with a point-in-time reader limited to the card's segment:
   exploration cards get no `purpose` and no guarded segment, a confirmation card
   only confirmation, and so on (decision 0025);
5. the metrics and the standard report go to `derived/trials/<T>/`, and
   `ledger/trials/<T>.completed.json` records their fingerprints.

Only object names and fingerprints are printed: logs are public (decision 0011).
Whatever the study prints is captured into `derived/trials/<T>/console.log`.
"""

from __future__ import annotations

import builtins
import copy
import hashlib
import json
import os
import sys
import tomllib
import urllib.error
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

from sqp import config, ledger
from sqp.data.pit import (
    AccessRefused,
    IntegrityError,
    PointInTime,
    VaultReceipt,
    _git,
    _on_main,
    _on_main_bytes,
    _running_main_in_actions,
    check_vault_approval,
    consume_vault_approval,
    dataset_window_ready,
    parse_iso_utc,
    snapshot_datasets_ready,
)
from sqp.research import blind, calendar, calibration, ipc, replay, sandbox, trials
from sqp.research import verdict as verdict_mod
from sqp.research.studies import SECTIONS, VERDICTS, BlindMetrics
from sqp.storage import ObjectExists, Store

_BUILTIN_DATETIME = datetime
PACKAGE = "sqp.research.studies"
LEDGER_PREFIX = "ledger/trials/"
CONFIRMATIONS_PREFIX = "ledger/confirmations/"
FORWARDS_PREFIX = "ledger/forwards/"
DERIVED_PREFIX = "derived/trials/"
JSON = "application/json; charset=utf-8"


class TrialRefused(Exception):
    pass


class BlindTrialFailed(Exception):
    """Post-start failure of a blind replication trial; public log prints a fixed line only."""


def _is_verified_module_type(kind: type, prefixes: tuple[str, ...]) -> bool:
    mod_name = getattr(kind, "__module__", "")
    if not isinstance(mod_name, str) or not mod_name.startswith(prefixes):
        return False
    mod = sys.modules.get(mod_name)
    return mod is not None and getattr(mod, kind.__name__, None) is kind


def error_name(exc: BaseException) -> str:
    """The error's type if it is a built-in or known framework/network error.

    A type made by study code is never named in public logs or `failed.json`:
    its name could be built from data (`type("S3_14", ...)`).
    """
    kind = type(exc)
    if getattr(builtins, kind.__name__, None) is kind or kind in (
        AccessRefused,
        IntegrityError,
        TrialRefused,
        BlindTrialFailed,
        ipc.ProtocolError,
        urllib.error.URLError,
        urllib.error.HTTPError,
    ):
        return kind.__name__
    if _is_verified_module_type(kind, ("google.api_core.", "google.cloud.")):
        return kind.__name__
    return "研究代码自己定义的错误类型（名字不打印）"


def started_key(tid: str) -> str:
    return f"{LEDGER_PREFIX}{tid}.started.json"


def completed_key(tid: str) -> str:
    return f"{LEDGER_PREFIX}{tid}.completed.json"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _run_info() -> dict:
    env = os.environ
    return {k.lower(): env.get(k) for k in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_SHA")}


@dataclass
class Finished:
    trial: str
    lines: list[str] = field(default_factory=list)
    alarms: list[str] = field(default_factory=list)


def _main_trials(
    repo_root: Path, strict: set[str], *, verify_code_hashes: bool = True
) -> tuple[str, list[trials.Trial]]:
    """The trials ledger on main. Ledger-wide rules are checked for every card; the
    checks against other files only for the cards in `strict`."""
    approvals = _on_main(repo_root, trials.APPROVALS) or ""
    if broken_ap := ledger.verify(approvals):
        raise TrialRefused("main 上的批准账本损坏：" + "；".join(broken_ap))
    if bad_ap := trials.approval_problems(approvals):
        raise TrialRefused("main 上的金库批准记录有问题：" + "；".join(bad_ap))
    text = _on_main(repo_root, trials.TRIALS) or ""
    if broken := ledger.verify(text):
        raise TrialRefused("main 上的试验账本损坏：" + "；".join(broken))
    if found := trials.problems(
        text,
        lambda p: _on_main(repo_root, p),
        strict=strict,
        read_bytes=lambda p: _on_main_bytes(repo_root, p),
        verify_code_hashes=verify_code_hashes,
    ):
        raise TrialRefused("main 上的试验卡有问题：" + "；".join(found))
    return text, trials.parse(text)


def pending(repo_root: Path, store: Store) -> list[str]:
    """Cards merged on main that have not started yet and can run now, oldest first."""
    _, cards = _main_trials(repo_root, set())
    waiting = [t for t in cards if not store.exists(started_key(t.id))]
    # A repeat waits until its original has finished; if the original failed, the
    # repeat never becomes runnable, and it must not fail every scheduled run.
    return [t.id for t in waiting if not t.repeat_of or store.exists(completed_key(t.repeat_of))]


def _put_marker(store: Store, key: str, doc: dict, refusal: str) -> None:
    try:
        store.put(key, ledger.canonical(doc), content_type=JSON)
    except ObjectExists:
        raise TrialRefused(refusal) from None


def _report(trial: trials.Trial, card: dict, sections: dict, facts: dict) -> bytes:
    lines = [
        f"# {trial.id} · {trial.hypothesis} · {card.get('title', '')}",
        "",
        f"- 研究代码：`{trial.study}`；数据段：{trial.segment}；代码提交：`{facts['code_commit']}`",
        f"- 试验卡：{trial.record['note']}",
        "",
    ]
    for number, name in enumerate(SECTIONS, start=1):
        lines += [f"## {number}. {name}", "", sections[name].strip(), ""]
        if name == "数据":
            lines += [
                f"- 读过的分块：{facts['parts']} 个；输入指纹：`{facts['inputs_sha256']}`",
                "",
            ]
        if name == "结果" and facts["counted"] is not None:
            lines += [f"- 本研究宇宙累计试验次数（含继承，含本次）：{facts['counted']}", ""]
    return "\n".join(lines).encode()


def _outcome(result: object) -> tuple[dict, dict, str | None, dict | None]:
    if isinstance(result, BlindMetrics):
        raise TypeError("普通试验不能返回 BlindMetrics，必须返回 Outcome")
    metrics = getattr(result, "metrics", None)
    sections = getattr(result, "sections", None)
    verdict = getattr(result, "verdict", None)
    adjudication = getattr(result, "adjudication", None)
    if not isinstance(metrics, dict) or not isinstance(sections, dict):
        raise TypeError("研究代码必须返回 Outcome(metrics=dict, sections=dict)")
    missing = [s for s in SECTIONS if not str(sections.get(s, "")).strip()]
    if missing:
        raise ValueError(f"标准报告缺少章节：{'、'.join(missing)}（不适用就写明“不适用”和原因）")
    if verdict is not None:
        # Exactly a str, then replaced by our own copy: a str subclass could pass the
        # membership test with its own __eq__ and print anything (logs are public).
        if type(verdict) is not str or verdict not in VERDICTS:
            raise ValueError(f"判定只能是 {'、'.join(VERDICTS)} 之一")  # never echo it
        verdict = VERDICTS[VERDICTS.index(verdict)]
    if adjudication is not None and type(adjudication) is not dict:
        raise TypeError("Outcome.adjudication 必须是内置字典或 None")
    return metrics, sections, verdict, adjudication


def _preflight_readiness(store: Store, params: dict, *, required: bool = False) -> None:
    """Verify required dataset metadata exists before writing started.json or consuming approval."""
    dataset = params.get("required_dataset")
    symbols = params.get("required_symbols")
    start_month = params.get("required_start_month")
    end_month = params.get("required_end_month")
    if any(v is not None for v in (dataset, symbols, start_month, end_month)):
        if not (
            isinstance(dataset, str)
            and isinstance(symbols, list)
            and symbols
            and all(isinstance(s, str) and s for s in symbols)
            and isinstance(start_month, str)
            and isinstance(end_month, str)
        ):
            raise TrialRefused(
                "试验卡的 required_dataset / required_symbols / 月份前置检查参数格式不对"
            )
        missing = dataset_window_ready(store, dataset, symbols, start_month, end_month)
        if missing:
            preview = "、".join(missing[:6])
            more = f" 等共 {len(missing)} 项" if len(missing) > 6 else ""
            raise TrialRefused(f"数据还没到齐，本次未开始、未消耗批准：缺少 {preview}{more}")
    elif required:
        raise TrialRefused(
            "盲复现试验卡缺少必填的 required_dataset / required_symbols / 月份前置检查参数"
        )

    req_snaps = params.get("required_snapshot_datasets")
    if req_snaps is not None:
        if not (
            isinstance(req_snaps, list)
            and req_snaps
            and all(isinstance(s, str) and s for s in req_snaps)
        ):
            raise TrialRefused("试验卡的 required_snapshot_datasets 前置检查参数格式不对")
        try:
            missing_snaps = snapshot_datasets_ready(store, req_snaps)
        except ValueError as exc:
            raise TrialRefused(f"试验卡的 required_snapshot_datasets 参数不合法：{exc}") from None
        if missing_snaps:
            preview = "、".join(missing_snaps[:6])
            more = f" 等共 {len(missing_snaps)} 项" if len(missing_snaps) > 6 else ""
            raise TrialRefused(
                f"数据还没到齐，本次未开始、未消耗批准：缺少快照数据集 {preview}{more}"
            )


def run_trial(
    repo_root: Path,
    store: Store,
    tid: str,
    *,
    package: str = PACKAGE,
    cache_dir: Path | None = None,
    fetch: Callable[[str], bytes] | None = None,
    isolation: str = "strict",
    sandbox_config: sandbox.SandboxConfig | None = None,
) -> Finished:
    if not trials.TRIAL_ID.match(tid):
        raise TrialRefused(f"试验编号不对：{tid!r}")
    text, cards = _main_trials(repo_root, {tid}, verify_code_hashes=False)
    trial = next((t for t in cards if t.id == tid), None)
    if trial is None:
        raise TrialRefused(f"main 上没有试验卡 {tid}：先开 PR 登记，所有者合并之后才能跑")
    if not _running_main_in_actions(repo_root):
        raise TrialRefused("试验只能在 GitHub Actions 里、由定时或手动触发、运行 main 的代码")
    card = tomllib.loads(_on_main(repo_root, f"registry/hypotheses/{trial.hypothesis}.toml") or "")
    universe = card["universe"]
    if trial.repeat_of and not store.exists(completed_key(trial.repeat_of)):
        raise TrialRefused(f"要重跑的 {trial.repeat_of} 还没有跑完，没有可以比对的指纹")
    if store.exists(started_key(tid)):
        raise TrialRefused(f"{tid} 已经开始过（每张试验卡只跑一次；要再试，登记一张新卡）")
    commit = (_git(repo_root, "rev-parse", "HEAD") or "").strip()
    stamp = {"trial": tid, "card_hash": trial.record["hash"], "code_commit": commit}

    is_blind = trial.mode == "blind_replication"
    is_guarded_standard = trial.segment in trials.GUARDED and not is_blind
    ref: blind.InheritedRef | None = None
    ref_bytes: bytes | None = None
    limit_dt: datetime | None = None
    forward_limit_dt: datetime | None = None
    extra_sys_path: str | None = None
    # Pre-flight: every check before started.json leaves the card & one-time approval intact.
    try:
        if is_guarded_standard:
            if repo_root.resolve() != verdict_mod.official_repo_root():
                raise TrialRefused("受保护分段裁决要求运行仓库根目录与官方冻结代码仓库一致")
            ucard_pre = tomllib.loads(
                _on_main(repo_root, f"registry/universes/{universe}.toml") or ""
            )
            calendar.parse_universe_calendar(ucard_pre)
            calendar.parse_universe_risk_free(ucard_pre)
            if trial.segment == "forward":
                proto_spec = verdict_mod.load_protocol_spec(repo_root / config.PROTOCOL_PATH)
                if proto_spec.forward_verdict_closed:
                    raise TrialRefused(
                        "config/protocol.toml [admission] 已关闭前向裁决开关"
                        "（forward_verdict_remains_closed_pending_calibration = true），"
                        "本次未开始"
                    )
                try:
                    _, planned_end, _ = calendar.validate_forward_window(
                        card,
                        ucard_pre,
                        min_daily_nyse=proto_spec.forward_min_daily_periods_nyse,
                        min_daily_crypto=proto_spec.forward_min_daily_periods_crypto,
                        min_weekly=proto_spec.forward_min_weekly_periods,
                        min_monthly=proto_spec.forward_min_monthly_periods,
                        precommitted_clocks=proto_spec.precommitted_clock_map(),
                    )
                except ValueError as exc:
                    raise TrialRefused(f"前置检查失败，本次未开始：{exc}") from None
                if datetime.now(UTC).date() <= planned_end:
                    raise TrialRefused(
                        f"前向计划结束日 {planned_end.isoformat()} 尚未完整结束"
                        "（禁止提前毕业或偷看裁决，决策 0058）"
                    )
                forward_limit_dt = _BUILTIN_DATETIME.combine(
                    planned_end + timedelta(days=1), time(), tzinfo=UTC
                )
                fwd_lock = f"{FORWARDS_PREFIX}{universe}/{trial.hypothesis}.json"
                if store.exists(fwd_lock):
                    raise TrialRefused(f"{trial.hypothesis} 已经做过前向检验：每个假说只做一次")
        if is_blind:
            limit_dt = parse_iso_utc(trial.max_knowable_time)
            if limit_dt is None:
                raise TrialRefused("盲复现试验卡缺少合法的 max_knowable_time")
            if bad_params := blind.validate_params(
                trial.study, trial.params, max_knowable_time=limit_dt
            ):
                raise TrialRefused("前置检查失败，本次未开始、未消耗批准：" + "；".join(bad_params))
            _preflight_readiness(store, trial.params, required=True)
            inherited = trial.inherited or {}
            ref = blind.manifest_entry(
                _read(repo_root), inherited.get("source"), inherited.get("path")
            )
            if ref is None:
                raise TrialRefused("盲复现引用的继承基线不在 main 的 manifest.json 中")
            ref_bytes = blind.load_reference_bytes(ref, store, fetch=fetch)
            blind.validate_reference_bytes(trial.study, ref_bytes)
        else:
            _preflight_readiness(store, trial.params, required=False)
        if trial.segment == "vault":
            if trial.approval is None:
                raise TrialRefused("读金库段必须提供 approval（批准记录的 seq）")
            try:
                check_vault_approval(
                    repo_root,
                    store,
                    universe=universe,
                    hypothesis=trial.hypothesis,
                    trial=tid,
                    approval=trial.approval,
                    mode=trial.mode,
                    study=trial.study,
                    max_knowable_time=limit_dt,
                    inherited=trial.inherited,
                )
            except AccessRefused as exc:
                msg = str(exc)
                if msg == "批准锁定的代码已改动":
                    raise TrialRefused(f"前置检查失败，本次未开始、未消耗批准：{msg}") from None
                raise TrialRefused(msg) from None

        resolved_mode = sandbox.resolve_isolation_mode(isolation, store=store)
        if package != PACKAGE:
            if resolved_mode == "strict":
                raise sandbox.IsolationPolicyError(
                    "strict 隔离模式只允许运行内置研究包 sqp.research.studies，禁止自定义导入路径"
                )
            extra_sys_path = sandbox.resolve_package_root(package)
        base_cfg = sandbox_config or sandbox.SandboxConfig()
        cfg = replace(base_cfg, mode=resolved_mode, blind_mode=is_blind)
        sandbox.preflight_check_sandbox(cfg, repo_root)
    except TrialRefused:
        raise
    except (sandbox.IsolationPolicyError, sandbox.IsolationPreflightError) as exc:
        raise TrialRefused(f"前置检查失败，本次未开始、未消耗批准：{exc}") from None
    except Exception as exc:
        raise TrialRefused(f"前置检查失败，本次未开始、未消耗批准：{error_name(exc)}") from None

    _put_marker(
        store,
        started_key(tid),
        {**stamp, "at": _now(), **_run_info()},
        f"{tid} 已经开始过（每张试验卡只跑一次；要再试，登记一张新卡）",
    )
    if trial.segment == "confirmation":
        _put_marker(
            store,
            f"{CONFIRMATIONS_PREFIX}{universe}/{trial.hypothesis}.json",
            {**stamp, "at": _now(), **_run_info()},
            f"{trial.hypothesis} 已经做过确认检验：每个假说只做一次",
        )
    if trial.segment == "forward" and not is_blind:
        _put_marker(
            store,
            f"{FORWARDS_PREFIX}{universe}/{trial.hypothesis}.json",
            {**stamp, "at": _now(), **_run_info()},
            f"{trial.hypothesis} 已经做过前向检验：每个假说只做一次",
        )
    vault_receipt: VaultReceipt | None = None
    if trial.segment == "vault":
        if trial.approval is None:
            raise TrialRefused("读金库段必须提供 approval（批准记录的 seq）")
        try:
            vault_receipt = consume_vault_approval(
                repo_root,
                store,
                universe=universe,
                hypothesis=trial.hypothesis,
                trial=tid,
                approval=trial.approval,
                mode=trial.mode,
                study=trial.study,
                max_knowable_time=limit_dt,
                inherited=trial.inherited,
                stamp={**stamp, **_run_info()},
            )
        except AccessRefused as exc:
            raise TrialRefused(str(exc)) from None

    params = copy.deepcopy(trial.params)  # the study may change its copy, never the card's
    pit = None
    if trial.segment != "synthetic":
        guarded = trial.segment in trials.GUARDED
        allowed = (
            frozenset({"confirmation", "vault", "forward"})
            if is_blind
            else frozenset({trial.segment} if guarded else ())
        )
        pit = PointInTime(
            repo_root,
            store,
            universe=universe,
            purpose=trial.hypothesis if guarded else None,
            cache_dir=cache_dir,
            allowed=allowed,
            vault_receipt=vault_receipt,
            max_knowable_time=limit_dt if is_blind else forward_limit_dt,
        )
    console_text = ""
    try:
        try:
            iso = sandbox.run_study_isolated(
                package=package,
                study=trial.study,
                pit=pit,
                params=params,
                config=cfg,
                repo_root=repo_root,
                extra_sys_path=extra_sys_path,
            )
        except sandbox.SandboxStudyError as study_err:
            console_text = study_err.console
            raise study_err.cause from None
        console_text = iso.console
        raw_result = iso.value
        returns_bytes: bytes | None = None
        verdict_bytes: bytes | None = None
        protocol_verdict: verdict_mod.ProtocolVerdict | None = None
        prepared_adj: replay.PreparedAdjudication | None = None
        included_peer_ids: list[str] = []
        if is_blind:
            if type(raw_result) is not BlindMetrics:
                raise TypeError("盲复现研究必须返回内置 BlindMetrics")
            if ref is None or ref_bytes is None:
                raise RuntimeError("盲复现缺少已核对的对照基线")
            compared = blind.compare(
                trial.study,
                raw_result,
                ref_bytes,
                ref,
                trial.params,
                max_knowable_time=limit_dt,
            )
            metrics, sections, verdict, _ = _outcome(compared)
            blind.assert_no_forbidden_keys(metrics)
        elif is_guarded_standard:
            metrics, sections, study_verdict, adjudication_raw = _outcome(raw_result)
            if study_verdict is not None:
                raise ValueError(
                    "受保护分段严禁研究代码自报判定，"
                    "必须由运行器调用 adjudicate_protocol 裁决（门禁 E4）"
                )
            if adjudication_raw is None:
                raise ValueError(
                    "受保护分段必须提供完整的 Outcome.adjudication 收益序列与稳健性输入，"
                    "交由运行器裁决（门禁 E4）"
                )
            ucard = tomllib.loads(_on_main(repo_root, f"registry/universes/{universe}.toml") or "")
            prepared_adj = replay.prepare_adjudication_inputs(
                adjudication_raw,
                store=store,
                universe_card=ucard,
                segment=trial.segment,
                hypothesis_card=card,
            )
            cross_peers, missing_cross, included_peer_ids = (
                replay.load_store_peers_for_adjudication(
                    repo_root,
                    store,
                    trial_id=tid,
                    universe=universe,
                    segment=trial.segment,
                    candidate_len=len(prepared_adj.returns),
                    candidate_dates_sha256=verdict_mod.canonical_dates_sha256(
                        prepared_adj.return_dates
                    ),
                )
            )
            all_peers = [*cross_peers, *prepared_adj.intra_card_peer_returns]
            if cross_peers and len(prepared_adj.returns) >= 16:
                runner_cross_pbo = calibration.compute_pbo_cscv(
                    [prepared_adj.returns, *all_peers]
                ).pbo
                eff_pbo = (
                    runner_cross_pbo
                    if prepared_adj.pbo is None
                    else max(prepared_adj.pbo, runner_cross_pbo)
                )
                prepared_adj = replace(prepared_adj, pbo=eff_pbo)
            curr_tests = int(trial.record.get("tests", 1))
            missing_total = missing_cross + (
                curr_tests - 1 - len(prepared_adj.intra_card_peer_returns)
            )
            protocol_verdict = verdict_mod.adjudicate_protocol(
                prepared_adj.returns,
                trial_id=tid,
                store=store,
                return_dates=prepared_adj.return_dates,
                hypothesis_id=trial.hypothesis,
                segment=trial.segment,
                periods_per_year=prepared_adj.periods_per_year,
                return_basis=prepared_adj.return_basis,
                peer_return_series=all_peers,
                missing_series_trials=missing_total,
                stressed_cost_returns=prepared_adj.stressed_cost_returns,
                stressed_cost_multiplier=prepared_adj.stressed_cost_multiplier,
                param_perturbation_sign_preserved=prepared_adj.param_perturbation_sign_preserved,
                pbo=prepared_adj.pbo,
                risk_free_series_id=prepared_adj.risk_free_series_id,
                rf_inputs_sha256=prepared_adj.rf_inputs_sha256,
                net_exposures=prepared_adj.net_exposures,
                code_commit=commit,
            )
            returns_bytes = ledger.canonical(
                replay.build_returns_document(
                    trial_id=tid,
                    hypothesis_id=trial.hypothesis,
                    universe=universe,
                    segment=trial.segment,
                    prepared=prepared_adj,
                )
            )
            verdict_bytes = protocol_verdict.to_canonical_bytes()
            verdict = protocol_verdict.verdict
        else:
            metrics, sections, verdict, _ = _outcome(raw_result)
        inputs = dict(pit.inputs) if pit is not None else {}
        # allow_nan=False: NaN and Infinity are not JSON; a study must say what it means
        result = json.dumps(
            {"metrics": metrics}, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()  # no trial id: comparable across repeats
        counted = (
            None if universe == "synthetic" else trials.counted(text, _read(repo_root), universe)
        )
        facts = {
            "code_commit": commit,
            "parts": len(inputs),
            "inputs_sha256": _sha(ledger.canonical(inputs)),
            "counted": counted,
        }
        report = _report(trial, card, sections, facts)
    except Exception as exc:
        # The exception's message or dynamic type name may carry numbers, so only a
        # sanitized type name is stored; the run still counts as a trial (decision 0025).
        # Blind replications discard console output completely and raise BlindTrialFailed
        # so the public CLI log reveals neither the error class nor any stack frames.
        failed = {**stamp, "at": _now(), "error": error_name(exc), **_run_info()}
        store.put(f"{LEDGER_PREFIX}{tid}.failed.json", ledger.canonical(failed), content_type=JSON)
        if not is_blind:
            _keep_console(store, tid, console_text)
            raise
        raise BlindTrialFailed("盲复现运行失败") from exc
    if not is_blind:
        _keep_console(store, tid, console_text)
    if returns_bytes is not None:
        store.put(verdict_mod.returns_key(tid), returns_bytes, content_type=JSON)
    if verdict_bytes is not None:
        store.put(verdict_mod.verdict_key(tid), verdict_bytes, content_type=JSON)
    store.put(f"{DERIVED_PREFIX}{tid}/result.json", result, content_type=JSON)
    store.put(
        f"{DERIVED_PREFIX}{tid}/report.md", report, content_type="text/markdown; charset=utf-8"
    )
    completed: dict[str, object] = {
        **stamp,
        "mode": trial.mode,
        "universe": universe,
        "segment": trial.segment,
        "hypothesis": trial.hypothesis,
        "params_sha256": _sha(ledger.canonical(trial.params)),
        "inputs_sha256": facts["inputs_sha256"],
        "result_sha256": _sha(result),
        "report_sha256": _sha(report),
        "verdict": verdict,
        "at": _now(),
        **_run_info(),
    }
    if protocol_verdict is not None and prepared_adj is not None and verdict_bytes is not None:
        completed.update(
            {
                "adjudicated_at": (
                    datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
                ),
                "return_basis": protocol_verdict.return_basis,
                "evaluation_frequency": protocol_verdict.evaluation_frequency,
                "sample_periods": protocol_verdict.sample_periods,
                "returns_sha256": protocol_verdict.returns_sha256,
                "return_dates_sha256": protocol_verdict.return_dates_sha256,
                "stressed_cost_returns_sha256": protocol_verdict.stressed_cost_returns_sha256,
                "net_exposures_sha256": protocol_verdict.net_exposures_sha256,
                "rf_inputs_sha256": protocol_verdict.rf_inputs_sha256,
                "intra_card_peer_returns_sha256": [
                    verdict_mod.canonical_series_sha256(arm)
                    for arm in prepared_adj.intra_card_peer_returns
                ],
                "peer_returns_sha256": list(protocol_verdict.peer_returns_sha256),
                "peer_trials_included": included_peer_ids,
                "protocol_sha256": protocol_verdict.protocol_sha256,
                "adjudication_inputs_sha256": protocol_verdict.adjudication_inputs_sha256,
                "verdict_sha256": _sha(verdict_bytes),
            }
        )
    store.put(completed_key(tid), ledger.canonical(completed), content_type=JSON)

    done = Finished(tid)
    done.lines += [
        f"试验 {tid}（{trial.hypothesis}，{trial.segment}）跑完。",
        f"结果：{DERIVED_PREFIX}{tid}/result.json",
        f"报告：{DERIVED_PREFIX}{tid}/report.md",
        f"指纹：输入 {completed['inputs_sha256']}；结果 {completed['result_sha256']}；"
        f"报告 {completed['report_sha256']}",
    ]
    if protocol_verdict is not None:
        done.lines += [
            f"收益序列：{verdict_mod.returns_key(tid)}（指纹 {completed['returns_sha256']}）",
            f"裁决：{verdict_mod.verdict_key(tid)}（指纹 {completed['verdict_sha256']}）",
            f"规程指纹：{completed['protocol_sha256']}；"
            f"裁决全输入指纹：{completed['adjudication_inputs_sha256']}",
        ]
    if verdict is not None:
        done.lines.append(f"判定：{verdict}")
    if trial.repeat_of:
        original = json.loads(store.get(completed_key(trial.repeat_of)))
        same = all(original[k] == completed[k] for k in ("inputs_sha256", "result_sha256"))
        was = original["code_commit"]
        code = (
            "代码提交相同" if was == commit else f"代码提交不同（原 {was[:12]}，现 {commit[:12]}）"
        )
        if same:
            done.lines.append(f"和 {trial.repeat_of} 的输入、结果指纹一致（{code}）：重算一致。")
        else:
            done.alarms.append(f"和 {trial.repeat_of} 的指纹不一致（{code}）：结果不可重现。")
    return done


def _keep_console(store: Store, tid: str, text: str) -> None:
    """What the study printed goes to the private bucket, never to the public log."""
    if text:
        store.put(
            f"{DERIVED_PREFIX}{tid}/console.log",
            text.encode(),
            content_type="text/plain; charset=utf-8",
        )


def _read(repo_root: Path):
    return lambda path: _on_main(repo_root, path)
