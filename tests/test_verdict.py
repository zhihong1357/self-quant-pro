"""Tests for G4 PR #1 production protocol verdict (`verdict.py`, Decision 0038 Conditions A & C)."""

from __future__ import annotations

import json
import math
import multiprocessing
import os
import random
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pytest

from sqp import config
from sqp.research import calibration, studies, verdict


def _wilson_upper(k: int, n: int, z: float = 1.959963984540054) -> float:
    p = k / n
    denom = 1.0 + (z * z) / n
    center = (p + (z * z) / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * n)) / n)) / denom
    return min(1.0, center + half)


def _series_with_target_t_hac(
    *,
    n: int,
    periods_per_year: float,
    phi: float,
    target_t_hac: float,
    seed: int,
) -> list[float]:
    """Build a synthetic series with controlled lag-1 autocorrelation and exact target `t_hac`."""
    rng = random.Random(seed)
    innov = math.sqrt(max(1e-12, 1.0 - phi * phi))
    x = rng.gauss(0.0, 1.0)
    raw = [x]
    for _ in range(1, n):
        x = phi * x + innov * rng.gauss(0.0, 1.0)
        raw.append(x)
    # Zero-mean, unit-variance base noise.
    m = sum(raw) / n
    centered = [v - m for v in raw]
    sd = math.sqrt(sum(c * c for c in centered) / (n - 1))
    base = [c / sd for c in centered]

    # Binary search constant positive drift to hit target `t_stat_hac` precisely.
    lo, hi = 0.0, 1.0
    for _ in range(45):
        mid = 0.5 * (lo + hi)
        cand = [b + mid for b in base]
        ev = calibration.evaluate_return_series(cand, periods_per_year=periods_per_year, trials=1)
        if ev.t_stat_hac < target_t_hac:
            lo = mid
        else:
            hi = mid
    return [b + 0.5 * (lo + hi) for b in base]


def _fwer_worker_chunk(args: tuple[int, int, int]) -> tuple[int, int, int]:
    """Run a deterministic slice of U2 `ar1_pos` mechanism-tier replications via production code."""
    start_idx, count, base_seed = args
    spec = verdict.load_protocol_spec()
    periods = 2012
    ppy = 252.0
    m_trials = 5
    sqrt_rho = math.sqrt(0.50)
    sqrt_1mr = math.sqrt(0.50)

    hits = 0
    mech_applied_count = 0

    for offset in range(count):
        rep_idx = start_idx + offset
        rng = random.Random(base_seed + rep_idx * 1009)
        common = calibration.generate_null_returns(periods, regime="ar1_pos", rng=rng)
        family: list[list[float]] = []
        for _ in range(m_trials):
            idio = calibration.generate_null_returns(periods, regime="ar1_pos", rng=rng)
            family.append([sqrt_rho * c + sqrt_1mr * u for c, u in zip(common, idio, strict=True)])

        # Select highest-Sharpe trial (researcher selection bias) and judge via production code.
        best_idx = 0
        best_sr = -math.inf
        for i, series in enumerate(family):
            mean_s = sum(series) / periods
            var_s = sum((v - mean_s) ** 2 for v in series) / (periods - 1)
            sr = mean_s / math.sqrt(var_s) if var_s > 0.0 else -math.inf
            if sr > best_sr:
                best_sr = sr
                best_idx = i

        peers = [family[j] for j in range(m_trials) if j != best_idx]
        res = verdict.adjudicate_protocol(
            family[best_idx],
            periods_per_year=ppy,
            peer_return_series=peers,
            mechanism_exception="g4_condition_a_fwer_regression",
            protocol=spec,
            mc_seed=base_seed + rep_idx,
        )
        if res.mechanism_exception_applied:
            mech_applied_count += 1
        if res.passed:
            hits += 1

    return hits, mech_applied_count, count


def test_load_protocol_spec_reads_frozen_file_and_fails_closed(tmp_path: Path) -> None:
    spec = verdict.load_protocol_spec()
    assert spec.statistic_basis == "bartlett_hac"
    assert spec.t_stat == pytest.approx(3.0)
    assert spec.t_stat_with_mechanism == pytest.approx(2.5)
    assert spec.mechanism_exception_max_lag1_autocorr == pytest.approx(0.30)
    assert spec.deflated_sharpe == pytest.approx(0.95)
    assert spec.drop_best_periods == 2
    assert spec.min_positive_quarters == 3
    assert spec.nominal_fwer_cap == pytest.approx(0.05)
    assert spec.effective_trials_method == "mc_max_equivalent_bldp"
    assert spec.mc_draws == 4000
    assert spec.confidence_z == pytest.approx(2.0)
    assert len(spec.protocol_sha256) == 64

    # Non-HAC statistic_basis MUST be refused.
    repo_root = Path(__file__).resolve().parents[1]
    raw_text = (repo_root / config.PROTOCOL_PATH).read_text(encoding="utf-8")
    bad_basis = tmp_path / "bad_basis.toml"
    bad_basis.write_text(raw_text.replace('"bartlett_hac"', '"raw"'), encoding="utf-8")
    with pytest.raises(ValueError, match="bartlett_hac"):
        verdict.load_protocol_spec(bad_basis)

    # Missing required key MUST fail closed (no silent hardcoded fallback).
    missing_key = tmp_path / "missing_key.toml"
    missing_key.write_text(
        raw_text.replace("mechanism_exception_max_lag1_autocorr = 0.30", ""), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="mechanism_exception_max_lag1_autocorr"):
        verdict.load_protocol_spec(missing_key)


def test_verdict_zero_hardcoded_thresholds_follows_protocol_toml(tmp_path: Path) -> None:
    """Editing `protocol.toml` directly flips `adjudicate_protocol` — zero hardcoded constants."""
    repo_root = Path(__file__).resolve().parents[1]
    raw_text = (repo_root / config.PROTOCOL_PATH).read_text(encoding="utf-8")

    # Series with t_hac ≈ 3.20 and low lag-1 autocorrelation passes default 3.0.
    series = _series_with_target_t_hac(
        n=600, periods_per_year=252.0, phi=0.0, target_t_hac=3.20, seed=101
    )
    res_default = verdict.adjudicate_protocol(series, periods_per_year=252.0)
    assert res_default.passed
    assert res_default.verdict == "通过"
    assert res_default.verdict in studies.VERDICTS

    # Raise t_stat in custom protocol.toml to 3.5 -> same series MUST now fail!
    stricter_t = tmp_path / "stricter_t.toml"
    stricter_t.write_text(raw_text.replace("t_stat = 3.0", "t_stat = 3.5"), encoding="utf-8")
    res_strict = verdict.adjudicate_protocol(
        series,
        periods_per_year=252.0,
        protocol=verdict.load_protocol_spec(stricter_t),
    )
    assert not res_strict.passed
    assert res_strict.verdict == "不通过"
    assert res_strict.effective_t_threshold == pytest.approx(3.5)
    assert "t_stat_hac" in res_strict.failed_gates

    # Tighten mechanism_exception_max_lag1_autocorr to 0.05 on a phi=0.18 series -> denied!
    mild_ar = _series_with_target_t_hac(
        n=800, periods_per_year=252.0, phi=0.18, target_t_hac=2.75, seed=202
    )
    res_mech_ok = verdict.adjudicate_protocol(
        mild_ar, periods_per_year=252.0, mechanism_exception="valid_econ_reason"
    )
    assert res_mech_ok.passed
    assert res_mech_ok.mechanism_exception_applied

    tighter_c = tmp_path / "tighter_c.toml"
    tighter_c.write_text(
        raw_text.replace(
            "mechanism_exception_max_lag1_autocorr = 0.30",
            "mechanism_exception_max_lag1_autocorr = 0.05",
        ),
        encoding="utf-8",
    )
    res_mech_blocked = verdict.adjudicate_protocol(
        mild_ar,
        periods_per_year=252.0,
        mechanism_exception="valid_econ_reason",
        protocol=verdict.load_protocol_spec(tighter_c),
    )
    assert not res_mech_blocked.passed
    assert not res_mech_blocked.mechanism_exception_applied
    assert res_mech_blocked.effective_t_threshold == pytest.approx(3.0)
    assert res_mech_blocked.mechanism_exception_denied_reason is not None


def test_condition_c_strong_autocorrelation_denies_mechanism_exception() -> None:
    """Decision 0038 Condition C: lag-1 autocorr > 0.30 MUST block `t >= 2.5` exception."""
    # Strong positive autocorrelation (phi = 0.45 > 0.30) with t_hac ≈ 2.75.
    strong_ar = _series_with_target_t_hac(
        n=1000, periods_per_year=252.0, phi=0.45, target_t_hac=2.75, seed=303
    )
    assert verdict.sample_lag1_autocorr(strong_ar) > 0.30

    res = verdict.adjudicate_protocol(
        strong_ar,
        periods_per_year=252.0,
        mechanism_exception="carry_structural_mechanism",
        card_t_stat_threshold=2.5,
    )
    assert not res.passed
    assert not res.mechanism_exception_applied
    assert res.effective_t_threshold == pytest.approx(3.0)
    assert res.mechanism_exception_denied_reason is not None
    assert "条件 C" in res.mechanism_exception_denied_reason
    assert "t_stat_hac" in res.failed_gates

    # Same strong autocorrelation series with t_hac ≈ 3.30 still passes default 3.0 gate!
    strong_ar_pass = _series_with_target_t_hac(
        n=1000, periods_per_year=252.0, phi=0.45, target_t_hac=3.30, seed=303
    )
    res_pass = verdict.adjudicate_protocol(
        strong_ar_pass,
        periods_per_year=252.0,
        mechanism_exception="carry_structural_mechanism",
    )
    assert res_pass.passed
    assert not res_pass.mechanism_exception_applied
    assert res_pass.effective_t_threshold == pytest.approx(3.0)

    # 100-rep stress check at phi=0.50: Condition C must block >95% of mechanism exceptions.
    spec = verdict.load_protocol_spec()
    rng = random.Random(404)
    innov = math.sqrt(1.0 - 0.50 * 0.50)
    denied = 0
    for r in range(100):
        x = rng.gauss(0.0, 1.0)
        s = [x]
        for _ in range(1, 1000):
            x = 0.50 * x + innov * rng.gauss(0.0, 1.0)
            s.append(x)
        v = verdict.adjudicate_protocol(
            s,
            periods_per_year=252.0,
            mechanism_exception="stress_check",
            protocol=spec,
            mc_seed=r,
        )
        if not v.mechanism_exception_applied:
            denied += 1
    assert denied >= 95


def test_s7_trial_aggregation_and_optional_robustness_gates() -> None:
    series = _series_with_target_t_hac(
        n=600, periods_per_year=252.0, phi=0.0, target_t_hac=3.80, seed=505
    )
    rng = random.Random(506)
    peer1 = [0.8 * x + 0.6 * rng.gauss(0.0, 1.0) for x in series]
    peer2 = [rng.gauss(0.0, 1.0) for _ in range(600)]

    res = verdict.adjudicate_protocol(
        series,
        periods_per_year=252.0,
        peer_return_series=[peer1, peer2],
        inherited_trials=10,
        missing_series_trials=2,
        double_cost_returns=[x - 0.0001 for x in series],
        pbo=0.08,
        param_perturbation_sign_preserved=True,
        mc_seed=11,
    )
    assert res.inherited_trials == 10
    assert res.missing_series_trials == 2
    assert res.effective_trials_mc >= 2
    assert res.effective_trials_total == 10 + res.effective_trials_mc + 2
    assert res.mc_draws == 4000
    assert res.passed
    # JSON roundtrip for private bucket storage.
    payload = json.loads(json.dumps(res.to_dict(), ensure_ascii=False))
    assert payload["verdict"] == "通过"
    assert payload["effective_trials_total"] == res.effective_trials_total

    # Stricter card_pbo_threshold is enforced; looser raises.
    res_strict_pbo = verdict.adjudicate_protocol(
        series, periods_per_year=252.0, card_pbo_threshold=0.05, pbo=0.08
    )
    assert not res_strict_pbo.passed
    assert "pbo" in res_strict_pbo.failed_gates

    # Failing optional robustness gates (2x cost negative, PBO > 0.10, perturbation sign flip).
    res_fail = verdict.adjudicate_protocol(
        series,
        periods_per_year=252.0,
        double_cost_returns=[-0.001] * 600,
        pbo=0.15,
        param_perturbation_sign_preserved=False,
    )
    assert not res_fail.passed
    assert set(res_fail.failed_gates) >= {"cost_multiplier", "pbo", "param_perturbation"}

    # Zero-variance flat & constant non-zero IEEE-754 roundoff series MUST fail closed.
    for const_val in (0.0, 0.01, 0.007):
        flat = verdict.adjudicate_protocol([const_val] * 100, periods_per_year=252.0)
        assert not flat.passed
        assert flat.effective_trials_total == 1
        assert "t_stat_hac" in flat.failed_gates

    # Bool values rejected everywhere.
    with pytest.raises(ValueError, match="布尔值"):
        verdict.adjudicate_protocol([True, False, True, False], periods_per_year=252.0)

    # Looser card threshold than protocol MUST raise ValueError.
    with pytest.raises(ValueError, match="不能低于规程下限"):
        verdict.adjudicate_protocol(series, periods_per_year=252.0, card_t_stat_threshold=2.8)
    with pytest.raises(ValueError, match="不能低于规程下限"):
        verdict.adjudicate_protocol(
            series,
            periods_per_year=252.0,
            mechanism_exception="reason",
            card_t_stat_threshold=2.2,
        )
    with pytest.raises(ValueError, match="不能低于规程下限"):
        verdict.adjudicate_protocol(series, periods_per_year=252.0, card_dsr_threshold=0.90)
    with pytest.raises(ValueError, match="不能宽松于规程上限"):
        verdict.adjudicate_protocol(series, periods_per_year=252.0, card_pbo_threshold=0.20)
    with pytest.raises(ValueError, match="长度"):
        verdict.adjudicate_protocol(series, periods_per_year=252.0, double_cost_returns=[0.01] * 10)


def test_production_verdict_worst_case_fwer_regression_1200_reps() -> None:
    """Decision 0038 Condition A #3: >= 1,000-rep pure-noise regression on production function.

    Exercises `verdict.adjudicate_protocol` with frozen `config/protocol.toml` (`mc_draws=4000`)
    on the documented worst-case cell (U2 `ar1_pos` mechanism tier: 2,012 periods, M=5, rho=0.50)
    for 1,200 replications and asserts the 95% Wilson CI upper bound stays strictly below 5%.
    """
    spec = verdict.load_protocol_spec()
    total_reps = 1200
    workers = max(1, min(4, os.cpu_count() or 1))
    base_seed = 20261202
    base_chunk = total_reps // workers
    rem = total_reps % workers

    tasks: list[tuple[int, int, int]] = []
    cursor = 0
    for idx in range(workers):
        chunk = base_chunk + (1 if idx < rem else 0)
        if chunk > 0:
            tasks.append((cursor, chunk, base_seed))
            cursor += chunk

    if workers > 1 and len(tasks) > 1:
        mp_ctx = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(max_workers=workers, mp_context=mp_ctx) as pool:
            parts = list(pool.map(_fwer_worker_chunk, tasks))
    else:
        parts = [_fwer_worker_chunk(t) for t in tasks]

    hits = sum(p[0] for p in parts)
    mech_applied = sum(p[1] for p in parts)
    n_total = sum(p[2] for p in parts)
    assert n_total == total_reps
    # Confirm >95% of replications actually tested the t >= 2.5 mechanism tier (not downgraded).
    assert mech_applied / n_total > 0.95

    wilson_hi = _wilson_upper(hits, n_total)
    assert wilson_hi < spec.nominal_fwer_cap, (
        f"生产裁决函数在最坏格（U2 ar1_pos 机制档）纯噪声 FWER 超标："
        f"{hits}/{n_total} = {hits / n_total:.2%}，95% Wilson 上界 {wilson_hi:.2%} "
        f">= 名义上限 {spec.nominal_fwer_cap:.2%}"
    )
