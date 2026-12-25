"""Guarded-trial adjudication preparation and out-of-process replay verification (Gate E).

Implements two tightly coupled Gate E components (Decision 0043, Model B Round-14 §4.2 & Round-15):
1. Shared deterministic helpers used by BOTH `run.py` and `replay.py` to:
   - parse and validate a study's guarded-segment `Outcome.adjudication` payload;
   - compute excess returns strictly on the runner side from checksum-verified frozen
     risk-free Parquet datasets (E3);
   - load all prior same-`(universe, segment)` peer return series from `store` and verify
     every series SHA-256 against `ledger/trials/<T>.completed.json` (E2).
2. Out-of-process replay verification (`replay_trial` + `sqp trial replay`):
   - verifies `code_commit` provenance on `refs/remotes/origin/main` (R2) and optional
     `expected_commit` before exporting;
   - exports the exact recorded `code_commit` via `git archive` into a clean temporary
     directory and spawns an isolated child (`env -i ... python -I -B`) that ONLY recomputes
     canonical `verdict.json` bytes with ZERO overrides;
   - the parent process (on current `main`) personally reads `verdict.json`, `completed.json`,
     and `returns.json` from `store` and asserts bit-for-bit equality and all SHA-256 matches (R1).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from sqp import ledger, storage
from sqp.data.pit import MAIN as ORIGIN_MAIN_REF
from sqp.data.pit import _on_main
from sqp.research import calendar, calibration, model, trials, verdict
from sqp.storage import LocalStore, Store

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_PASSTHROUGH_CLOUD_ENV = (
    "GOOGLE_APPLICATION_CREDENTIALS",
    "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
    "GOOGLE_GHA_CREDS_PATH",
    "GOOGLE_CLOUD_PROJECT",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    "ACTIONS_ID_TOKEN_REQUEST_URL",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
)


class ReplayMismatchError(RuntimeError):
    """Raised when out-of-process replay detects tampering, corruption, or non-determinism."""


@dataclass(frozen=True)
class PreparedAdjudication:
    """Runner-validated & RF-adjusted adjudication inputs ready for `adjudicate_protocol`."""

    return_basis: str
    evaluation_frequency: str
    periods_per_year: float
    return_dates: tuple[date, ...]
    returns: tuple[float, ...]
    stressed_cost_returns: tuple[float, ...]
    stressed_cost_multiplier: float
    param_perturbation_sign_preserved: bool
    pbo: float | None
    risk_free_series_id: str | None
    rf_inputs_sha256: str | None
    rf_part_hashes: dict[str, str] | None
    raw_total_returns: tuple[float, ...] | None
    stressed_cost_total_returns: tuple[float, ...] | None
    risk_free_returns: tuple[float, ...] | None
    net_exposures: tuple[float, ...] | None
    intra_card_peer_returns: tuple[tuple[float, ...], ...]
    intra_card_peer_raw_total_returns: tuple[tuple[float, ...], ...] | None
    study_risk_free_sha256: str | None = None


@dataclass(frozen=True)
class ReplayResult:
    """Non-numerical audit receipt returned by out-of-process replay verification."""

    trial_id: str
    code_commit: str
    verdict: str
    verdict_sha256: str
    protocol_sha256: str
    returns_sha256: str
    adjudication_inputs_sha256: str


def _parse_iso_dates(raw: object) -> list[date]:
    if type(raw) is not list or not raw:
        raise ValueError("adjudication.return_dates 必须是非空 ISO 日期字符串列表")
    out: list[date] = []
    for idx, item in enumerate(raw):
        if type(item) is not str or len(item) != 10:
            raise ValueError(f"adjudication.return_dates[{idx}] 必须是 YYYY-MM-DD 字符串")
        try:
            out.append(date.fromisoformat(item))
        except ValueError as exc:
            raise ValueError(f"adjudication.return_dates[{idx}] 不是合法日期：{item!r}") from exc
    return out


def _parse_float_list(raw: object, label: str, expected_len: int | None = None) -> list[float]:
    if type(raw) is not list or not raw:
        raise ValueError(f"{label} 必须是非空数值列表")
    if expected_len is not None and len(raw) != expected_len:
        raise ValueError(f"{label} 长度 ({len(raw)}) 与 return_dates ({expected_len}) 不一致")
    out: list[float] = []
    for idx, v in enumerate(raw):
        if type(v) not in (int, float) or not math.isfinite(float(v)):
            raise ValueError(f"{label}[{idx}] 必须是有限数字")
        out.append(float(v))
    return out


def _reject_near_clone_intra_peers(
    primary: Sequence[float],
    intra_peers: Sequence[Sequence[float]],
    *,
    max_corr: float = 1.0 - 1e-6,
    exc_cls: type[Exception] = ValueError,
) -> None:
    """Short-term tripwire (Model B Round-17 S1): reject forged near-clone intra-card peers.

    Blocks attacks such as `arm = primary - 1e-9` that would collapse CSCV PBO to 0 and
    deflate `N_eff` toward 1.
    """
    n = len(primary)
    if n < 3 or not intra_peers:
        return
    p_mean = sum(primary) / n
    p_c = [v - p_mean for v in primary]
    p_ss = sum(x * x for x in p_c)
    if p_ss <= 1e-24 * n * max(1.0, p_mean * p_mean):
        return
    p_norm = math.sqrt(p_ss)
    for idx, arm in enumerate(intra_peers):
        a_mean = sum(arm) / n
        a_c = [v - a_mean for v in arm]
        a_ss = sum(x * x for x in a_c)
        if a_ss <= 1e-24 * n * max(1.0, a_mean * a_mean):
            continue
        corr = math.sumprod(p_c, a_c) / (p_norm * math.sqrt(a_ss))
        if corr > max_corr:
            raise exc_cls(
                f"第 {idx} 条卡内同族臂与主序列相关系数过高（{corr:.8f} > {max_corr:.6f}），"
                "拒绝疑似伪造的近似克隆同族臂（模型 B S1 绊线）"
            )


def prepare_adjudication_inputs(
    adjudication_raw: dict,
    *,
    store: Store,
    universe_card: dict,
    segment: str,
    hypothesis_card: dict | None = None,
) -> PreparedAdjudication:
    """Validate study `Outcome.adjudication` and compute runner-side excess returns (Gate E3)."""
    if type(adjudication_raw) is not dict:
        raise ValueError("受保护分段必须提供字典类型的 Outcome.adjudication")

    allowed_keys = {
        "return_basis",
        "evaluation_frequency",
        "return_dates",
        "returns",
        "total_returns",
        "stressed_cost_returns",
        "stressed_cost_total_returns",
        "stressed_cost_multiplier",
        "param_perturbation_sign_preserved",
        "pbo",
        "net_exposures",
        "intra_card_peer_returns",
        "intra_card_peer_total_returns",
        "risk_free_sha256",
    }
    extra = sorted(set(adjudication_raw) - allowed_keys)
    if extra:
        raise ValueError(f"Outcome.adjudication 包含不认识的字段：{', '.join(extra)}")

    basis = adjudication_raw.get("return_basis")
    if type(basis) is not str or basis not in (
        "excess_over_risk_free",
        "self_financing_long_short",
    ):
        raise ValueError(
            "Outcome.adjudication.return_basis 必须是 'excess_over_risk_free' "
            "或 'self_financing_long_short'"
        )
    freq = adjudication_raw.get("evaluation_frequency")
    if type(freq) is not str or freq not in calendar.ALLOWED_FREQUENCIES:
        raise ValueError("Outcome.adjudication.evaluation_frequency 必须是 daily/weekly/monthly")

    cal_id = calendar.parse_universe_calendar(universe_card)
    ppy = calendar.canonical_periods_per_year(cal_id, freq)
    if segment == "forward":
        if not isinstance(hypothesis_card, dict):
            raise ValueError("前向分段准备裁决输入必须提供假说卡 hypothesis_card（决策 0058）")
        seg_start = (hypothesis_card.get("registration") or {}).get("planned_forward_start_date")
        if type(seg_start) is not date:
            raise ValueError(
                "前向假说卡缺少合法的 registration.planned_forward_start_date（决策 0058）"
            )
    else:
        segments = universe_card.get("segments") or {}
        seg_def = segments.get(segment) or {}
        seg_start = seg_def.get("start")
        if type(seg_start) is not date:
            raise ValueError(f"研究宇宙缺少合法分段起点 segments.{segment}.start")

    dates = _parse_iso_dates(adjudication_raw.get("return_dates"))
    n = len(dates)

    cost_mult = adjudication_raw.get("stressed_cost_multiplier")
    if type(cost_mult) not in (int, float) or not math.isfinite(float(cost_mult)):
        raise ValueError("Outcome.adjudication.stressed_cost_multiplier 必须是有限数字")
    param_ok = adjudication_raw.get("param_perturbation_sign_preserved")
    if type(param_ok) is not bool:
        raise ValueError("Outcome.adjudication.param_perturbation_sign_preserved 必须是布尔值")

    pbo_raw = adjudication_raw.get("pbo")
    if pbo_raw is None:
        pbo_val: float | None = None
    elif (
        type(pbo_raw) in (int, float)
        and math.isfinite(float(pbo_raw))
        and 0.0 <= float(pbo_raw) <= 1.0
    ):
        pbo_val = float(pbo_raw)
    else:
        raise ValueError("Outcome.adjudication.pbo 必须是 [0, 1] 之间的有限数字或 None")

    if basis == "excess_over_risk_free":
        if "returns" in adjudication_raw or "stressed_cost_returns" in adjudication_raw:
            raise ValueError(
                "excess_over_risk_free 口径禁止研究代码直接提交预扣无风险利率后的 returns，"
                "必须提交 total_returns 与 stressed_cost_total_returns 由运行器实算（门禁 E3）"
            )
        if "net_exposures" in adjudication_raw and adjudication_raw["net_exposures"] is not None:
            raise ValueError("excess_over_risk_free 口径不应携带 net_exposures")
        raw_total = _parse_float_list(
            adjudication_raw.get("total_returns"), "adjudication.total_returns", n
        )
        raw_stressed_total = _parse_float_list(
            adjudication_raw.get("stressed_cost_total_returns"),
            "adjudication.stressed_cost_total_returns",
            n,
        )
        rf_cfg = calendar.parse_universe_risk_free(universe_card)
        rf = calendar.compute_risk_free_returns(
            store,
            rf_cfg,
            calendar_id=cal_id,
            frequency=freq,
            segment_start=seg_start,
            return_dates=dates,
        )
        # R2 #2 + R5 (Decision 0045): `risk_free_sha256` is MANDATORY for `excess_over_risk_free`.
        # Machine-verify date-for-date equality between study RF (from UnifiedRunSettings or
        # TsmomSleeveResult) and the runner's checksum-verified frozen 3M CMT series.
        study_rf_sha = adjudication_raw.get("risk_free_sha256")
        if study_rf_sha is None:
            raise ValueError(
                "excess_over_risk_free 口径必须提供 Outcome.adjudication.risk_free_sha256"
                "（由研究代码所用冻结无风险利率序列算出的 64 位 SHA-256，门禁 R5 / 决策 0045）"
            )
        if type(study_rf_sha) is not str or not _SHA256_RE.match(study_rf_sha):
            raise ValueError(
                "Outcome.adjudication.risk_free_sha256 必须是 64 位小写十六进制 "
                "SHA-256（门禁 R2/R5）"
            )
        runner_rf_sha = model.hash_risk_free_series(dates, rf.returns)
        if study_rf_sha != runner_rf_sha:
            raise ValueError(
                f"研究代码使用的无风险利率指纹 ({study_rf_sha[:12]}) 与运行器冻结 3M CMT 序列 "
                f"({runner_rf_sha[:12]}) 不一致（门禁 R2/R5）"
            )
        eff_returns = tuple(r - rf_i for r, rf_i in zip(raw_total, rf.returns, strict=True))
        eff_stressed = tuple(
            sr - rf_i for sr, rf_i in zip(raw_stressed_total, rf.returns, strict=True)
        )

        raw_intra = adjudication_raw.get("intra_card_peer_total_returns")
        if (
            "intra_card_peer_returns" in adjudication_raw
            and adjudication_raw["intra_card_peer_returns"] is not None
        ):
            raise ValueError(
                "excess_over_risk_free 口径的卡内同族臂须使用 intra_card_peer_total_returns"
            )
        intra_raw_list: list[tuple[float, ...]] = []
        intra_eff_list: list[tuple[float, ...]] = []
        if raw_intra is not None:
            if type(raw_intra) is not list:
                raise ValueError("intra_card_peer_total_returns 必须是二维列表")
            for idx, arm in enumerate(raw_intra):
                arm_vals = _parse_float_list(arm, f"intra_card_peer_total_returns[{idx}]", n)
                intra_raw_list.append(tuple(arm_vals))
                intra_eff_list.append(
                    tuple(v - rf_i for v, rf_i in zip(arm_vals, rf.returns, strict=True))
                )

        eff_pbo = pbo_val
        if intra_eff_list:
            _reject_near_clone_intra_peers(eff_returns, intra_eff_list)
            if n >= 16:
                runner_pbo = calibration.compute_pbo_cscv([eff_returns, *intra_eff_list]).pbo
                eff_pbo = runner_pbo if eff_pbo is None else max(eff_pbo, runner_pbo)

        return PreparedAdjudication(
            return_basis=basis,
            evaluation_frequency=freq,
            periods_per_year=ppy,
            return_dates=tuple(dates),
            returns=eff_returns,
            stressed_cost_returns=eff_stressed,
            stressed_cost_multiplier=float(cost_mult),
            param_perturbation_sign_preserved=param_ok,
            pbo=eff_pbo,
            risk_free_series_id=rf.series_id,
            rf_inputs_sha256=rf.rf_inputs_sha256,
            rf_part_hashes=dict(rf.part_hashes),
            raw_total_returns=tuple(raw_total),
            stressed_cost_total_returns=tuple(raw_stressed_total),
            risk_free_returns=rf.returns,
            net_exposures=None,
            intra_card_peer_returns=tuple(intra_eff_list),
            intra_card_peer_raw_total_returns=tuple(intra_raw_list) if intra_raw_list else None,
            study_risk_free_sha256=study_rf_sha,
        )

    # self_financing_long_short
    if "total_returns" in adjudication_raw or "stressed_cost_total_returns" in adjudication_raw:
        raise ValueError("self_financing_long_short 口径须使用 returns 与 stressed_cost_returns")
    if "risk_free_sha256" in adjudication_raw and adjudication_raw["risk_free_sha256"] is not None:
        raise ValueError("self_financing_long_short 口径不应携带 risk_free_sha256")
    eff_returns_list = _parse_float_list(adjudication_raw.get("returns"), "adjudication.returns", n)
    eff_stressed_list = _parse_float_list(
        adjudication_raw.get("stressed_cost_returns"), "adjudication.stressed_cost_returns", n
    )
    net_exp_list = _parse_float_list(
        adjudication_raw.get("net_exposures"), "adjudication.net_exposures", n
    )
    raw_intra_sf = adjudication_raw.get("intra_card_peer_returns")
    intra_sf_list: list[tuple[float, ...]] = []
    if raw_intra_sf is not None:
        if type(raw_intra_sf) is not list:
            raise ValueError("intra_card_peer_returns 必须是二维列表")
        for idx, arm in enumerate(raw_intra_sf):
            intra_sf_list.append(
                tuple(_parse_float_list(arm, f"intra_card_peer_returns[{idx}]", n))
            )

    eff_pbo_sf = pbo_val
    if intra_sf_list:
        _reject_near_clone_intra_peers(eff_returns_list, intra_sf_list)
        if n >= 16:
            runner_pbo_sf = calibration.compute_pbo_cscv([eff_returns_list, *intra_sf_list]).pbo
            eff_pbo_sf = runner_pbo_sf if eff_pbo_sf is None else max(eff_pbo_sf, runner_pbo_sf)

    return PreparedAdjudication(
        return_basis=basis,
        evaluation_frequency=freq,
        periods_per_year=ppy,
        return_dates=tuple(dates),
        returns=tuple(eff_returns_list),
        stressed_cost_returns=tuple(eff_stressed_list),
        stressed_cost_multiplier=float(cost_mult),
        param_perturbation_sign_preserved=param_ok,
        pbo=eff_pbo_sf,
        risk_free_series_id=None,
        rf_inputs_sha256=None,
        rf_part_hashes=None,
        raw_total_returns=None,
        stressed_cost_total_returns=None,
        risk_free_returns=None,
        net_exposures=tuple(net_exp_list),
        intra_card_peer_returns=tuple(intra_sf_list),
        intra_card_peer_raw_total_returns=None,
    )


def build_returns_document(
    *,
    trial_id: str,
    hypothesis_id: str,
    universe: str,
    segment: str,
    prepared: PreparedAdjudication,
) -> dict[str, object]:
    """Build the canonical `derived/trials/<T>/returns.json` archive object."""
    doc: dict[str, object] = {
        "trial_id": trial_id,
        "hypothesis_id": hypothesis_id,
        "universe": universe,
        "segment": segment,
        "return_basis": prepared.return_basis,
        "evaluation_frequency": prepared.evaluation_frequency,
        "periods_per_year": prepared.periods_per_year,
        "return_dates": [d.isoformat() for d in prepared.return_dates],
        "returns": list(prepared.returns),
        "stressed_cost_returns": list(prepared.stressed_cost_returns),
        "stressed_cost_multiplier": prepared.stressed_cost_multiplier,
        "param_perturbation_sign_preserved": prepared.param_perturbation_sign_preserved,
        "pbo": prepared.pbo,
        "risk_free_series_id": prepared.risk_free_series_id,
        "rf_inputs_sha256": prepared.rf_inputs_sha256,
        "rf_part_hashes": (
            None if prepared.rf_part_hashes is None else dict(prepared.rf_part_hashes)
        ),
        "raw_total_returns": (
            None if prepared.raw_total_returns is None else list(prepared.raw_total_returns)
        ),
        "stressed_cost_total_returns": (
            None
            if prepared.stressed_cost_total_returns is None
            else list(prepared.stressed_cost_total_returns)
        ),
        "risk_free_returns": (
            None if prepared.risk_free_returns is None else list(prepared.risk_free_returns)
        ),
        "net_exposures": None if prepared.net_exposures is None else list(prepared.net_exposures),
        "intra_card_peer_returns": [list(arm) for arm in prepared.intra_card_peer_returns],
        "intra_card_peer_raw_total_returns": (
            None
            if prepared.intra_card_peer_raw_total_returns is None
            else [list(arm) for arm in prepared.intra_card_peer_raw_total_returns]
        ),
        "returns_sha256": verdict.canonical_series_sha256(prepared.returns),
        "return_dates_sha256": verdict.canonical_dates_sha256(prepared.return_dates),
        "stressed_cost_returns_sha256": verdict.canonical_series_sha256(
            prepared.stressed_cost_returns
        ),
        "net_exposures_sha256": (
            None
            if prepared.net_exposures is None
            else verdict.canonical_series_sha256(prepared.net_exposures)
        ),
        "intra_card_peer_returns_sha256": [
            verdict.canonical_series_sha256(arm) for arm in prepared.intra_card_peer_returns
        ],
    }
    if prepared.return_basis == "excess_over_risk_free":
        if type(prepared.study_risk_free_sha256) is not str or not _SHA256_RE.match(
            prepared.study_risk_free_sha256
        ):
            raise ValueError(
                "excess_over_risk_free 口径缺少合法的 study_risk_free_sha256（门禁 R5 / 决策 0045）"
            )
        doc["study_risk_free_sha256"] = prepared.study_risk_free_sha256
    elif prepared.study_risk_free_sha256 is not None:
        doc["study_risk_free_sha256"] = prepared.study_risk_free_sha256
    return doc


def load_store_peers_for_adjudication(
    repo_root: Path,
    store: Store,
    *,
    trial_id: str,
    universe: str,
    segment: str,
    candidate_len: int,
    candidate_dates_sha256: str | None = None,
    replay_adjudicated_at: str | None = None,
    replay_included_peers: set[str] | None = None,
) -> tuple[list[list[float]], int, list[str]]:
    """Load and SHA-256-verify all prior same-(universe, segment) peer series from `store` (E2)."""
    if segment == "forward" and candidate_dates_sha256 is None:
        raise ValueError(
            "前向分段加载同族序列必须提供 candidate_dates_sha256（门禁 E2，决策 0058）"
        )
    ledger_text = (repo_root / trials.TRIALS).read_text(encoding="utf-8")
    if broken := ledger.verify(ledger_text):
        raise ValueError("试验账本哈希链损坏：" + "；".join(broken))
    all_trials = trials.parse(ledger_text)

    hyp_universe: dict[str, str] = {}
    peers: list[list[float]] = []
    missing_count = 0
    included_ids: list[str] = []

    for item in all_trials:
        if item.segment != segment or item.id == trial_id:
            continue
        hyp = item.hypothesis
        if hyp not in hyp_universe:
            hcard = tomllib.loads(
                (repo_root / f"registry/hypotheses/{hyp}.toml").read_text(encoding="utf-8")
            )
            hyp_universe[hyp] = str(hcard["universe"]).strip()
        if hyp_universe[hyp] != universe:
            continue

        tests_p = int(item.record.get("tests", 1))
        ckey = verdict.completed_key(item.id)
        if not store.exists(ckey):
            missing_count += tests_p
            continue
        comp = json.loads(store.get(ckey).decode("utf-8"))
        if comp.get("trial") != item.id or comp.get("card_hash") != item.record["hash"]:
            raise ValueError(f"同族试验 {item.id} 存储账本卡指纹与 git 账本不一致（门禁 E2）")

        if replay_adjudicated_at is not None and replay_included_peers is not None:
            curr_dt = verdict.parse_utc_timestamp(replay_adjudicated_at)
            peer_dt = verdict.parse_utc_timestamp(comp.get("adjudicated_at") or comp.get("at"))
            if (
                item.id not in replay_included_peers
                and curr_dt is not None
                and peer_dt is not None
                and peer_dt > curr_dt
            ):
                missing_count += tests_p
                continue

        rec_primary = comp.get("returns_sha256")
        rec_intra = comp.get("intra_card_peer_returns_sha256") or []
        recorded_hashes: list[str] = []
        if rec_primary is not None:
            recorded_hashes.append(str(rec_primary))
        recorded_hashes.extend(str(h) for h in rec_intra)
        missing_count += tests_p - len(recorded_hashes)
        if not recorded_hashes:
            continue

        rkey = verdict.returns_key(item.id)
        if not store.exists(rkey):
            raise ValueError(f"存储缺少同族试验 {item.id} 的收益序列文件 {rkey}（门禁 E2）")
        rdoc = json.loads(store.get(rkey).decode("utf-8"))
        p_vals = _parse_float_list(rdoc.get("returns"), f"{item.id}.returns")
        p_hash = verdict.canonical_series_sha256(p_vals)
        if p_hash != rec_primary:
            raise ValueError(
                f"同族试验 {item.id} 收益序列哈希 ({p_hash[:12]}) "
                f"与存储账本 ({str(rec_primary)[:12]}) 不一致（门禁 E2）"
            )
        p_intra_raw = rdoc.get("intra_card_peer_returns") or []
        if len(p_intra_raw) != len(rec_intra):
            raise ValueError(f"同族试验 {item.id} 卡内同族臂数量与账本记录不一致（门禁 E2）")
        p_intra_vals: list[list[float]] = []
        for idx, (arm_raw, exp_h) in enumerate(zip(p_intra_raw, rec_intra, strict=True)):
            arm_vals = _parse_float_list(arm_raw, f"{item.id}.intra[{idx}]", len(p_vals))
            if verdict.canonical_series_sha256(arm_vals) != exp_h:
                raise ValueError(f"同族试验 {item.id} 第 {idx} 臂哈希与账本记录不一致（门禁 E2）")
            p_intra_vals.append(arm_vals)

        included_ids.append(item.id)
        same_window = (
            segment != "forward" or comp.get("return_dates_sha256") == candidate_dates_sha256
        )
        if len(p_vals) == candidate_len and same_window:
            peers.append(p_vals)
            peers.extend(p_intra_vals)
        else:
            missing_count += len(recorded_hashes)

    return peers, missing_count, sorted(included_ids)


def _recompute_in_current_process(store: Store, tid: str) -> bytes:
    """Recompute canonical `verdict.json` bytes inside an isolated child at `code_commit` (R1).

    The child NEVER reads stored `verdict.json` and NEVER issues a self-reported pass verdict:
    it only reloads inputs from `store`, runs `adjudicate_protocol` with zero overrides, and
    emits the exact recomputed canonical verdict bytes for the trusted parent process to verify.
    """
    if not trials.TRIAL_ID.match(tid):
        raise ReplayMismatchError(f"试验编号格式不对：{tid!r}")
    root = verdict.official_repo_root()
    ckey = verdict.completed_key(tid)
    rkey = verdict.returns_key(tid)

    for key, label in ((ckey, "completed.json"), (rkey, "returns.json")):
        if not store.exists(key):
            raise ReplayMismatchError(f"存储缺少受保护试验 {tid} 的 {label}（{key}）")

    comp = json.loads(store.get(ckey).decode("utf-8"))
    code_commit = comp.get("code_commit")
    if not isinstance(code_commit, str) or not _COMMIT_RE.match(code_commit):
        raise ReplayMismatchError(f"completed.json 缺少合法 40 位 code_commit：{code_commit!r}")
    if comp.get("trial") != tid:
        raise ReplayMismatchError(
            f"completed.json 的 trial ({comp.get('trial')!r}) 与请求 {tid!r} 不一致"
        )

    ledger_text = (root / trials.TRIALS).read_text(encoding="utf-8")
    if broken := ledger.verify(ledger_text):
        raise ReplayMismatchError("重放代码提交上的试验账本哈希链损坏：" + "；".join(broken))
    curr_card = next((t for t in trials.parse(ledger_text) if t.id == tid), None)
    if curr_card is None:
        raise ReplayMismatchError(f"代码提交 {code_commit[:12]} 的账本中不存在试验卡 {tid}")
    if comp.get("card_hash") != curr_card.record["hash"]:
        raise ReplayMismatchError("completed.json 的 card_hash 与 git 试验账本不一致")
    if curr_card.mode != "standard" or curr_card.segment not in trials.GUARDED:
        raise ReplayMismatchError(
            f"试验卡 {tid} (mode={curr_card.mode!r}, segment={curr_card.segment!r}) "
            "不属于普通受保护裁决试验"
        )

    rdoc = json.loads(store.get(rkey).decode("utf-8"))
    if rdoc.get("trial_id") != tid:
        raise ReplayMismatchError("returns.json 的 trial_id 与请求不一致")
    hypothesis_id = str(rdoc["hypothesis_id"])
    universe = str(rdoc["universe"])
    segment = str(rdoc["segment"])
    hcard = tomllib.loads(
        (root / f"registry/hypotheses/{curr_card.hypothesis}.toml").read_text(encoding="utf-8")
    )
    expected_universe = str(hcard["universe"]).strip()
    if hypothesis_id != curr_card.hypothesis or comp.get("hypothesis") != curr_card.hypothesis:
        raise ReplayMismatchError("returns.json / completed.json 的 hypothesis 与试验卡不一致")
    if segment != curr_card.segment or comp.get("segment") != curr_card.segment:
        raise ReplayMismatchError("returns.json / completed.json 的 segment 与试验卡不一致")
    if universe != expected_universe or comp.get("universe") != expected_universe:
        raise ReplayMismatchError("returns.json / completed.json 的 universe 与假说卡不一致")

    basis = str(rdoc["return_basis"])
    freq = str(rdoc["evaluation_frequency"])
    ppy = float(rdoc["periods_per_year"])
    dates = _parse_iso_dates(rdoc["return_dates"])
    n = len(dates)
    vals = _parse_float_list(rdoc["returns"], f"{tid}.returns", n)
    stressed_vals = _parse_float_list(
        rdoc["stressed_cost_returns"], f"{tid}.stressed_cost_returns", n
    )
    cost_mult = float(rdoc["stressed_cost_multiplier"])
    param_ok = rdoc["param_perturbation_sign_preserved"]
    if type(param_ok) is not bool:
        raise ReplayMismatchError("returns.json 的 param_perturbation_sign_preserved 必须是布尔值")
    pbo_val = None if rdoc.get("pbo") is None else float(rdoc["pbo"])

    actual_ret_sha = verdict.canonical_series_sha256(vals)
    actual_dates_sha = verdict.canonical_dates_sha256(dates)
    actual_stressed_sha = verdict.canonical_series_sha256(stressed_vals)
    if actual_ret_sha != comp.get("returns_sha256"):
        rec_sha = str(comp.get("returns_sha256"))[:12]
        raise ReplayMismatchError(
            f"returns.json 收益哈希 ({actual_ret_sha[:12]}) 与账本记录 ({rec_sha}) 不一致"
        )
    if actual_dates_sha != comp.get("return_dates_sha256"):
        raise ReplayMismatchError("returns.json 日期哈希与账本记录不一致")
    if actual_stressed_sha != comp.get("stressed_cost_returns_sha256"):
        raise ReplayMismatchError("returns.json 压力成本收益哈希与账本记录不一致")

    # E3 independent RF replay for `excess_over_risk_free`: reload frozen RF Parquet & recompute!
    ucard = tomllib.loads(
        (root / f"registry/universes/{universe}.toml").read_text(encoding="utf-8")
    )
    rf_id: str | None = None
    rf_hash: str | None = None
    net_exps: list[float] | None = None
    if basis == "excess_over_risk_free":
        raw_total = _parse_float_list(rdoc.get("raw_total_returns"), f"{tid}.raw_total_returns", n)
        raw_stressed_total = _parse_float_list(
            rdoc.get("stressed_cost_total_returns"), f"{tid}.stressed_cost_total_returns", n
        )
        cal_id = calendar.parse_universe_calendar(ucard)
        rf_cfg = calendar.parse_universe_risk_free(ucard)
        if segment == "forward":
            seg_start = (hcard.get("registration") or {}).get("planned_forward_start_date")
            if type(seg_start) is not date:
                raise ReplayMismatchError(
                    "前向假说卡缺少合法的 registration.planned_forward_start_date（决策 0058）"
                )
        else:
            seg_start = ucard["segments"][segment]["start"]
        rec_rf_parts = rdoc.get("rf_part_hashes")
        pinned_keys: list[str] | None = None
        if rec_rf_parts is not None:
            if not isinstance(rec_rf_parts, dict) or not rec_rf_parts:
                raise ReplayMismatchError("returns.json 的 rf_part_hashes 必须是非空映射")
            pinned_keys = sorted(str(k) for k in rec_rf_parts)
        rf = calendar.compute_risk_free_returns(
            store,
            rf_cfg,
            calendar_id=cal_id,
            frequency=freq,
            segment_start=seg_start,
            return_dates=dates,
            pinned_part_keys=pinned_keys,
        )
        if rec_rf_parts is not None and rf.part_hashes != rec_rf_parts:
            raise ReplayMismatchError("重算无风险利率分块哈希映射与 returns.json 不一致")
        if rf.rf_inputs_sha256 != comp.get("rf_inputs_sha256"):
            raise ReplayMismatchError(
                f"重算无风险利率快照哈希 ({rf.rf_inputs_sha256[:12]}) "
                f"与账本记录 ({str(comp.get('rf_inputs_sha256'))[:12]}) 不一致"
            )
        recomp_excess = [r - rf_i for r, rf_i in zip(raw_total, rf.returns, strict=True)]
        recomp_stressed = [
            sr - rf_i for sr, rf_i in zip(raw_stressed_total, rf.returns, strict=True)
        ]
        if verdict.canonical_series_sha256(recomp_excess) != actual_ret_sha:
            raise ReplayMismatchError("按冻结无风险利率重算的超额收益与 returns.json 不一致")
        if verdict.canonical_series_sha256(recomp_stressed) != actual_stressed_sha:
            raise ReplayMismatchError(
                "按冻结无风险利率重算的压力成本超额收益与 returns.json 不一致"
            )
        # R5 (Decision 0045): new commits enforce mandatory `study_risk_free_sha256` on replay
        # (historical pre-0045 verdicts still replay cleanly at their original `code_commit`).
        rec_study_rf_sha = rdoc.get("study_risk_free_sha256")
        if type(rec_study_rf_sha) is not str or not _SHA256_RE.match(rec_study_rf_sha):
            raise ReplayMismatchError(
                "returns.json 缺少合法的 study_risk_free_sha256（门禁 R5 / 决策 0045）"
            )
        runner_rf_sha = model.hash_risk_free_series(dates, rf.returns)
        if rec_study_rf_sha != runner_rf_sha:
            raise ReplayMismatchError(
                "returns.json 记录的 study_risk_free_sha256 与重算冻结无风险利率"
                "不一致（门禁 R2/R5）"
            )
        rf_id = rf.series_id
        rf_hash = rf.rf_inputs_sha256
    else:
        net_exps = _parse_float_list(rdoc.get("net_exposures"), f"{tid}.net_exposures", n)
        if verdict.canonical_series_sha256(net_exps) != comp.get("net_exposures_sha256"):
            raise ReplayMismatchError("returns.json 净敞口序列哈希与账本记录不一致")

    # E2: Load and verify all same-(universe, segment) peers from store + intra-card peers.
    replay_adj_at = str(comp.get("adjudicated_at") or comp.get("at") or "")
    replay_inc = (
        {str(x) for x in comp["peer_trials_included"]}
        if isinstance(comp.get("peer_trials_included"), list)
        else None
    )
    cross_peers, missing_cross, _ = load_store_peers_for_adjudication(
        root,
        store,
        trial_id=tid,
        universe=universe,
        segment=segment,
        candidate_len=n,
        candidate_dates_sha256=actual_dates_sha,
        replay_adjudicated_at=replay_adj_at,
        replay_included_peers=replay_inc,
    )
    intra_raw = rdoc.get("intra_card_peer_returns") or []
    intra_peers = [
        _parse_float_list(arm, f"{tid}.intra[{i}]", n) for i, arm in enumerate(intra_raw)
    ]
    if basis == "excess_over_risk_free" and intra_peers:
        intra_raw_tot = rdoc.get("intra_card_peer_raw_total_returns")
        if not isinstance(intra_raw_tot, list) or len(intra_raw_tot) != len(intra_peers):
            raise ReplayMismatchError(
                "excess_over_risk_free 多臂试验缺少 intra_card_peer_raw_total_returns"
            )
        for idx, (arm_tot, arm_eff) in enumerate(zip(intra_raw_tot, intra_peers, strict=True)):
            recomp_arm = [
                v - rf_i
                for v, rf_i in zip(
                    _parse_float_list(arm_tot, f"{tid}.intra_raw[{idx}]", n),
                    rf.returns,
                    strict=True,
                )
            ]
            if verdict.canonical_series_sha256(recomp_arm) != verdict.canonical_series_sha256(
                arm_eff
            ):
                raise ReplayMismatchError(f"第 {idx} 臂重算超额收益与 returns.json 不一致")

    # Verify runner-side CSCV PBO floor & S1 clone tripwire for multi-arm / cross-peer cards
    # (Decision 0044, Decision 0058).
    if intra_peers:
        _reject_near_clone_intra_peers(vals, intra_peers, exc_cls=ReplayMismatchError)
        if n >= 16:
            runner_pbo = calibration.compute_pbo_cscv([vals, *intra_peers]).pbo
            if pbo_val is None or pbo_val < runner_pbo - 1e-12:
                raise ReplayMismatchError(
                    f"多臂试验记录的 PBO ({pbo_val!r}) 低于运行器 CSCV 实算下限 ({runner_pbo:.4f})"
                )
    if cross_peers and n >= 16:
        runner_cross_pbo = calibration.compute_pbo_cscv([vals, *cross_peers, *intra_peers]).pbo
        if pbo_val is None or pbo_val < runner_cross_pbo - 1e-12:
            raise ReplayMismatchError(
                f"同窗多试验记录的 PBO ({pbo_val!r}) "
                f"低于运行器 CSCV 实算下限 ({runner_cross_pbo:.4f})"
            )

    # Determine missing intra-card trials if current card has tests > 1.
    curr_tests = int(curr_card.record.get("tests", 1))
    missing_total = missing_cross + (curr_tests - 1 - len(intra_peers))

    # Re-invoke production `adjudicate_protocol` with ZERO protocol_path / repo_root overrides!
    replayed = verdict.adjudicate_protocol(
        vals,
        trial_id=tid,
        store=store,
        return_dates=dates,
        hypothesis_id=hypothesis_id,
        segment=segment,
        periods_per_year=ppy,
        return_basis=basis,
        peer_return_series=[*cross_peers, *intra_peers],
        missing_series_trials=missing_total,
        stressed_cost_returns=stressed_vals,
        stressed_cost_multiplier=cost_mult,
        param_perturbation_sign_preserved=param_ok,
        pbo=pbo_val,
        risk_free_series_id=rf_id,
        rf_inputs_sha256=rf_hash,
        net_exposures=net_exps,
        code_commit=code_commit,
    )
    return replayed.to_canonical_bytes()


def _verify_commit_on_main(
    repo_root: Path,
    code_commit: str,
    *,
    expected_commit: str | None = None,
) -> None:
    """Gate E5 / R2: ensure `code_commit` is an ancestor of `refs/remotes/origin/main`."""
    if expected_commit is not None:
        exp = expected_commit.strip().lower()
        if not _COMMIT_RE.match(exp):
            raise ReplayMismatchError(f"expected_commit 格式非法：{expected_commit!r}")
        if code_commit != exp:
            raise ReplayMismatchError(
                f"试验记录的 code_commit ({code_commit[:12]}) "
                f"与要求核验的提交 ({exp[:12]}) 不一致（门禁 E5 / R2）"
            )
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo_root),
                "merge-base",
                "--is-ancestor",
                code_commit,
                ORIGIN_MAIN_REF,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ReplayMismatchError("缺少 git 命令，无法核验 code_commit 来源") from exc
    if proc.returncode != 0:
        raise ReplayMismatchError(
            f"提交 {code_commit[:12]} 不是 origin/main 的祖先提交，拒绝导出与重放（门禁 E5 / R2）"
        )


def _export_commit_tree(repo_root: Path, commit: str, dest: Path) -> None:
    """Export exact git tree of `commit` into `dest` via `git archive` (no working-tree leak)."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "archive", "--format=tar", commit],
            capture_output=True,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        raise ReplayMismatchError(f"无法从 git 仓库导出提交 {commit}：{exc}") from exc
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tf:
        tf.extractall(dest, filter="data")


def _spawn_recompute_child(
    work_dir: Path,
    store: Store,
    tid: str,
    *,
    timeout_seconds: float,
) -> bytes:
    """Spawn isolated `env -i python -I -B` child and return its raw recomputed verdict bytes."""
    src_dir = work_dir / "src"
    if not (src_dir / "sqp/research/replay.py").is_file():
        raise ReplayMismatchError("导出提交中缺少 src/sqp/research/replay.py，无法进程外重放")

    child_env: dict[str, str] = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": str(work_dir),
        "TMPDIR": str(work_dir),
    }
    # `-I` ignores PYTHONPATH and cwd, so prepend the archived commit's `src/` explicitly
    # before importing any `sqp` module and verify `verdict.__file__` resolves inside it.
    bootstrap = (
        "import sys; from pathlib import Path; "
        "src = Path(sys.argv[1]).resolve(); "
        "sys.path.insert(0, str(src)); "
        "from sqp.research import replay, verdict; "
        "assert Path(verdict.__file__).resolve().is_relative_to(src), 'wrong sqp import'; "
        "raise SystemExit(replay._main(sys.argv[2:]))"
    )
    cmd = [
        sys.executable,
        "-I",
        "-B",
        "-c",
        bootstrap,
        str(src_dir),
        "--trial",
        tid,
        "--expected-root",
        str(work_dir.resolve()),
    ]
    if isinstance(store, LocalStore):
        cmd.extend(["--local", str(store.root.resolve())])
    else:
        for key in _PASSTHROUGH_CLOUD_ENV:
            if val := os.environ.get(key):
                child_env[key] = val

    proc = subprocess.run(
        cmd,
        cwd=str(work_dir),
        env=child_env,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise ReplayMismatchError(f"进程外重放失败（退出码 {proc.returncode}）：{err}")
    try:
        payload = json.loads(proc.stdout.strip())
    except json.JSONDecodeError as exc:
        raise ReplayMismatchError("进程外重放输出不是合法 JSON") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("verdict_bytes_b64"), str):
        raise ReplayMismatchError("进程外重放子进程未返回 verdict_bytes_b64 原文（门禁 E5 / R1）")
    try:
        return base64.b64decode(payload["verdict_bytes_b64"].encode("ascii"), validate=True)
    except Exception as exc:
        raise ReplayMismatchError("进程外重放返回的 verdict_bytes_b64 编码非法") from exc


def replay_trial(
    repo_root: Path,
    store: Store,
    tid: str,
    *,
    expected_commit: str | None = None,
    timeout_seconds: float = 120.0,
) -> ReplayResult:
    """Verify a guarded trial out-of-process: child recomputes, current-main parent verifies."""
    if not trials.TRIAL_ID.match(tid):
        raise ReplayMismatchError(f"试验编号格式不对：{tid!r}")
    ckey = verdict.completed_key(tid)
    rkey = verdict.returns_key(tid)
    vkey = verdict.verdict_key(tid)
    for key, label in ((ckey, "completed.json"), (rkey, "returns.json"), (vkey, "verdict.json")):
        if not store.exists(key):
            raise ReplayMismatchError(f"存储缺少受保护试验 {tid} 的 {label}（{key}）")

    # Parent (trusted current main) reads stored ledger/verdict/returns directly from store (R1).
    comp = json.loads(store.get(ckey).decode("utf-8"))
    if not isinstance(comp, dict) or comp.get("trial") != tid:
        raise ReplayMismatchError(f"存储账本 {ckey} 格式非法或 trial 与 {tid} 不一致")
    code_commit = comp.get("code_commit")
    if not isinstance(code_commit, str) or not _COMMIT_RE.match(code_commit):
        raise ReplayMismatchError(f"存储账本 {ckey} 缺少合法 40 位 code_commit")

    # R2: verify `code_commit` is an ancestor of `origin/main` (and matches expected_commit).
    _verify_commit_on_main(repo_root, code_commit, expected_commit=expected_commit)

    stored_verdict_bytes = store.get(vkey)
    stored_verdict_sha = hashlib.sha256(stored_verdict_bytes).hexdigest()
    if comp.get("verdict_sha256") != stored_verdict_sha:
        raise ReplayMismatchError(
            f"verdict.json 字节哈希 ({stored_verdict_sha[:12]}) "
            f"与 completed.json 记录 ({str(comp.get('verdict_sha256'))[:12]}) 不一致"
        )

    rdoc = json.loads(store.get(rkey).decode("utf-8"))
    dates = _parse_iso_dates(rdoc.get("return_dates"))
    vals = _parse_float_list(rdoc.get("returns"), f"{tid}.returns", len(dates))
    stressed_vals = _parse_float_list(
        rdoc.get("stressed_cost_returns"), f"{tid}.stressed_cost_returns", len(dates)
    )
    actual_ret_sha = verdict.canonical_series_sha256(vals)
    actual_dates_sha = verdict.canonical_dates_sha256(dates)
    actual_stressed_sha = verdict.canonical_series_sha256(stressed_vals)
    if actual_ret_sha != comp.get("returns_sha256"):
        rec_sha = str(comp.get("returns_sha256"))[:12]
        raise ReplayMismatchError(
            f"returns.json 收益哈希 ({actual_ret_sha[:12]}) 与账本记录 ({rec_sha}) 不一致"
        )
    if actual_dates_sha != comp.get("return_dates_sha256"):
        raise ReplayMismatchError("returns.json 日期哈希与账本记录不一致")
    if actual_stressed_sha != comp.get("stressed_cost_returns_sha256"):
        raise ReplayMismatchError("returns.json 压力成本收益哈希与账本记录不一致")

    work_dir = Path(tempfile.mkdtemp(prefix="sqp-replay-"))
    try:
        _export_commit_tree(repo_root, code_commit, work_dir)
        replayed_bytes = _spawn_recompute_child(
            work_dir, store, tid, timeout_seconds=timeout_seconds
        )
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    # R1: parent itself checks exact byte equality and every SHA-256 against `completed.json`.
    replayed_sha = hashlib.sha256(replayed_bytes).hexdigest()
    if replayed_bytes != stored_verdict_bytes:
        raise ReplayMismatchError(
            f"进程外重放 verdict.json 逐字节不一致："
            f"重放 {replayed_sha[:12]} != 存档 {stored_verdict_sha[:12]}"
        )
    try:
        replayed_doc = json.loads(replayed_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReplayMismatchError("进程外重放裁决原文不是合法 UTF-8 JSON") from exc
    if not isinstance(replayed_doc, dict):
        raise ReplayMismatchError("进程外重放裁决原文顶层必须是 JSON 对象")

    if replayed_sha != comp.get("verdict_sha256"):
        raise ReplayMismatchError("重放 verdict_sha256 与 completed.json 不一致")
    if replayed_doc.get("trial_id") != tid or replayed_doc.get("code_commit") != code_commit:
        raise ReplayMismatchError("重放裁决的 trial_id 或 code_commit 与账本不一致")
    if replayed_doc.get("verdict") != comp.get("verdict"):
        raise ReplayMismatchError("重放 verdict 与 completed.json 不一致")
    for field in (
        "protocol_sha256",
        "returns_sha256",
        "return_dates_sha256",
        "stressed_cost_returns_sha256",
        "adjudication_inputs_sha256",
        "rf_inputs_sha256",
        "net_exposures_sha256",
        "peer_returns_sha256",
    ):
        if replayed_doc.get(field) != comp.get(field):
            raise ReplayMismatchError(f"重放 {field} 与 completed.json 不一致（门禁 E5 / R1）")
    if replayed_doc.get("returns_sha256") != actual_ret_sha:
        raise ReplayMismatchError("重放 returns_sha256 与 returns.json 实算哈希不一致")

    return ReplayResult(
        trial_id=tid,
        code_commit=code_commit,
        verdict=str(replayed_doc["verdict"]),
        verdict_sha256=replayed_sha,
        protocol_sha256=str(replayed_doc["protocol_sha256"]),
        returns_sha256=str(replayed_doc["returns_sha256"]),
        adjudication_inputs_sha256=str(replayed_doc["adjudication_inputs_sha256"]),
    )


def replay_post_run(
    repo_root: Path,
    store: Store,
    *,
    trial_id: str = "",
    expected_commit: str | None = None,
    timeout_seconds: float = 120.0,
) -> list[ReplayResult]:
    """Workflow post-run hook (Gate E5 / R3): auto-replay guarded standard trials on `main`."""
    ledger_text = _on_main(repo_root, trials.TRIALS)
    if ledger_text is None:
        raise ReplayMismatchError("无法从 origin/main 读取试验账本 registry/ledger/trials.jsonl")
    if broken := ledger.verify(ledger_text):
        raise ReplayMismatchError("origin/main 试验账本哈希链损坏：" + "；".join(broken))
    cards = trials.parse(ledger_text)
    exp_norm = expected_commit.strip().lower() if expected_commit else None
    if exp_norm is not None and not _COMMIT_RE.match(exp_norm):
        raise ReplayMismatchError(f"expected_commit 格式非法：{expected_commit!r}")

    if trial_id:
        card = next((c for c in cards if c.id == trial_id), None)
        if card is None:
            raise ReplayMismatchError(f"origin/main 试验账本中不存在试验卡 {trial_id}")
        if card.mode != "standard" or card.segment not in trials.GUARDED:
            return []
        return [
            replay_trial(
                repo_root,
                store,
                trial_id,
                expected_commit=exp_norm,
                timeout_seconds=timeout_seconds,
            )
        ]

    targets: list[str] = []
    for card in cards:
        if card.mode != "standard" or card.segment not in trials.GUARDED:
            continue
        ckey = verdict.completed_key(card.id)
        if store.exists(ckey):
            comp = json.loads(store.get(ckey).decode("utf-8"))
            if exp_norm is None or comp.get("code_commit") == exp_norm:
                targets.append(card.id)
        elif exp_norm is not None:
            skey = f"ledger/trials/{card.id}.started.json"
            fkey = f"ledger/trials/{card.id}.failed.json"
            if store.exists(skey) and not store.exists(fkey):
                st = json.loads(store.get(skey).decode("utf-8"))
                if st.get("code_commit") == exp_norm:
                    raise ReplayMismatchError(
                        f"受保护试验 {card.id} 在本次提交 {exp_norm[:12]} 已开始但缺少 "
                        "completed.json，拒绝放行（门禁 E5 / R3）"
                    )
    return [
        replay_trial(
            repo_root,
            store,
            tid,
            expected_commit=exp_norm,
            timeout_seconds=timeout_seconds,
        )
        for tid in targets
    ]


def _main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Out-of-process guarded verdict replay worker.")
    parser.add_argument("--trial", required=True)
    parser.add_argument("--local", default="")
    parser.add_argument("--expected-root", default="")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.expected_root:
        expected = Path(args.expected_root).resolve()
        if verdict.official_repo_root() != expected:
            print(
                f"ReplayMismatchError: 重放加载的代码根目录 ({verdict.official_repo_root()}) "
                f"与导出提交目录 ({expected}) 不一致",
                file=sys.stderr,
            )
            return 1

    if args.local:
        store: Store = LocalStore(Path(args.local))
    else:
        cfg = storage.load_config(verdict.official_repo_root())
        store = storage.GcsStore(cfg["bucket"], cfg["project_id"])

    try:
        replayed_bytes = _recompute_in_current_process(store, args.trial)
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    out = {"verdict_bytes_b64": base64.b64encode(replayed_bytes).decode("ascii")}
    print(json.dumps(out, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(_main())
