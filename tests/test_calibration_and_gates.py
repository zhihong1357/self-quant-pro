"""Tests for G3 meta-research calibration (`calibration.py`) and C6 gates (`gates.py`)."""

from __future__ import annotations

import math
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import NormalDist

import polars as pl
import pytest

from sqp import cli, config, stats
from sqp.research import calibration, engine, gates

_N = NormalDist()
_G = stats.EULER_MASCHERONI


def _e_max_exact(m: int) -> float:
    """Numerical E[max of m iid N(0, 1)] (exact oracle for equicorrelated Gaussian families)."""
    h = 0.005
    return h * sum(
        (i * h) * m * _N.pdf(i * h) * (_N.cdf(i * h) ** (m - 1)) for i in range(-2400, 2401)
    )


def _e_bldp(n: int) -> float:
    if n <= 1:
        return 0.0
    return (1.0 - _G) * _N.inv_cdf(1.0 - 1.0 / n) + _G * _N.inv_cdf(1.0 - 1.0 / (n * math.e))


def test_jacobi_eigendecomposition_exact_and_nonconvergence_raises() -> None:
    # 3x3 equicorrelation matrix with rho = 0.5 has exact eigenvalues 2.0, 0.5, 0.5.
    rho = 0.5
    corr = [
        [1.0, rho, rho],
        [rho, 1.0, rho],
        [rho, rho, 1.0],
    ]
    eigs, vecs = calibration.symmetric_eigendecomposition(corr)
    assert len(eigs) == 3
    assert eigs[0] == pytest.approx(2.0, abs=1e-10)
    assert eigs[1] == pytest.approx(0.5, abs=1e-10)
    assert eigs[2] == pytest.approx(0.5, abs=1e-10)
    assert sum(eigs) == pytest.approx(3.0, abs=1e-10)

    # Verify V * diag(eigs) * V^T reconstructs corr to < 1e-10.
    for i in range(3):
        for j in range(3):
            recon = sum(vecs[i][k] * eigs[k] * vecs[j][k] for k in range(3))
            assert recon == pytest.approx(corr[i][j], abs=1e-10)

    # S3: Jacobi must raise RuntimeError if it fails to converge within max_sweeps.
    dense5 = [
        [1.0, 0.4, 0.3, 0.2, 0.5],
        [0.4, 1.0, 0.6, 0.1, 0.2],
        [0.3, 0.6, 1.0, 0.5, 0.3],
        [0.2, 0.1, 0.5, 1.0, 0.4],
        [0.5, 0.2, 0.3, 0.4, 1.0],
    ]
    with pytest.raises(RuntimeError, match="未收敛"):
        calibration.symmetric_eigendecomposition(dense5, tol=1e-12, max_sweeps=1)

    with pytest.raises(ValueError, match="不对称"):
        calibration.symmetric_eigenvalues([[1.0, 0.5], [0.0, 1.0]])
    with pytest.raises(ValueError, match="方阵"):
        calibration.symmetric_eigenvalues([[1.0, 0.0]])


@pytest.mark.parametrize(
    ("m", "rho"), [(5, 0.80), (10, 0.85), (20, 0.90), (10, 0.60), (30, 0.95), (50, 0.95)]
)
def test_b1_neff_bar_reaches_true_expected_max_equicorr_oracle(m: int, rho: float) -> None:
    """Model B B1 exact equicorrelation oracle: E_BLdP(N_eff) >= sqrt(1-rho) * E[max iid]."""
    corr = [[1.0 if i == j else rho for j in range(m)] for i in range(m)]
    res = calibration.effective_trials_from_corr(corr)
    true_e_max = math.sqrt(1.0 - rho) * _e_max_exact(m)
    assert _e_bldp(res.conservative_trials) >= true_e_max - 1e-9
    assert 1 <= res.conservative_trials <= m


def test_effective_independent_trials_bounds_and_block_clusters() -> None:
    rng = random.Random(7)
    base = [rng.gauss(0.0, 0.01) for _ in range(300)]

    # Identical copies -> exactly 1 effective trial, zero expected_max_z.
    ident = calibration.effective_independent_trials([base, base, [2.0 * x for x in base]])
    assert ident.nominal_trials == 3
    assert ident.expected_max_z == pytest.approx(0.0, abs=1e-12)
    assert ident.conservative_trials == 1

    # S1: Negatively correlated & small independent families must NOT under-count under Slepian.
    opp2 = calibration.effective_trials_from_corr([[1.0, -1.0], [-1.0, 1.0]])
    assert _e_bldp(opp2.conservative_trials) >= math.sqrt(2.0 / math.pi) - 1e-6
    neg2 = calibration.effective_trials_from_corr([[1.0, -0.5], [-0.5, 1.0]])
    assert _e_bldp(neg2.conservative_trials) >= 0.691
    eye2 = calibration.effective_trials_from_corr([[1.0, 0.0], [0.0, 1.0]])
    assert eye2.conservative_trials == 3
    assert _e_bldp(eye2.conservative_trials) >= 1.0 / math.sqrt(math.pi)

    # Exact identity correlation matrix (4 orthogonal trials) -> exactly 4.
    eye4 = [[1.0 if i == j else 0.0 for j in range(4)] for i in range(4)]
    ortho = calibration.effective_trials_from_corr(eye4)
    assert ortho.conservative_trials == 4
    assert ortho.participation_ratio == pytest.approx(4.0, abs=1e-10)

    # B1 block-cluster test: 2 independent clusters x 5 nearly identical trials (10 total).
    c1 = [rng.gauss(0.0, 0.01) for _ in range(800)]
    c2 = [rng.gauss(0.0, 0.01) for _ in range(800)]
    clustered = [[x + rng.gauss(0.0, 0.0005) for x in c1] for _ in range(5)] + [
        [x + rng.gauss(0.0, 0.0005) for x in c2] for _ in range(5)
    ]
    res = calibration.effective_independent_trials(clustered)
    assert res.nominal_trials == 10
    # True E[max of 2 clusters] ~= 1/sqrt(pi) ~= 0.564 -> requires N >= 3 under BLdP (0.52 at N=2).
    assert _e_bldp(res.conservative_trials) >= res.expected_max_z
    assert 2 <= res.conservative_trials <= 4

    bad_corr = [
        [1.0, 0.9, 0.9],
        [0.9, 1.0, -0.9],
        [0.9, -0.9, 1.0],
    ]
    with pytest.raises(ValueError, match="半正定"):
        calibration.effective_trials_from_corr(bad_corr)


def test_evaluate_return_series_matches_engine_summarize() -> None:
    """Calibration evaluator must match `engine.summarize` t-stat, HAC t-stat & quarters."""
    rng = random.Random(123)
    values = calibration.generate_null_returns(200, regime="ar1_pos", rng=rng)
    start = datetime(2024, 1, 1, tzinfo=UTC)
    periods_df = pl.DataFrame(
        {
            "time": pl.Series([start + timedelta(days=i) for i in range(len(values))]).cast(
                engine.TIME
            ),
            "net": values,
            "turnover": [0.1] * len(values),
            "cost": [0.0001] * len(values),
        }
    )
    eng = engine.summarize(periods_df, column="net", periods_per_year=365.0)
    ev = calibration.evaluate_return_series(values, periods_per_year=365.0, trials=1)

    assert ev.sharpe_annual == pytest.approx(eng["sharpe_annual"], rel=1e-7)
    assert ev.t_stat == pytest.approx(eng["t_stat"], rel=1e-7)
    assert ev.t_stat_hac == pytest.approx(eng["t_stat_hac"], rel=1e-7)
    assert ev.autocorrelation_factor == pytest.approx(eng["autocorrelation_factor"], rel=1e-7)
    assert ev.positive_quarters == eng["positive_quarters"]
    assert ev.dsr_hac == pytest.approx(_N.cdf(ev.t_stat_hac), abs=1e-12)
    assert ev.bartlett_long_run_ratio == pytest.approx(eng["autocorrelation_factor"], rel=1e-7)
    assert ev.ewc_long_run_ratio is None


def test_evaluate_return_series_ewc_floor_deflates_both_t_and_dsr() -> None:
    """Gate D (Decision 0041): `ewc_nu` enforces `max(LRR_Bartlett, LRR_EWC)` on t & DSR."""
    rng = random.Random(2026)
    n = 1000
    drift = [
        0.0008 + 0.01 * (rng.gauss(0.0, 1.0) + 0.25 * math.sin(2.0 * math.pi * 1.3 * t / n))
        for t in range(n)
    ]
    base = calibration.evaluate_return_series(drift, periods_per_year=252.0, trials=10)
    floored = calibration.evaluate_return_series(
        drift, periods_per_year=252.0, trials=10, ewc_nu=12
    )
    ewc_lrr = engine.ewc_long_run_ratio(drift, 12)
    assert ewc_lrr > base.bartlett_long_run_ratio
    assert floored.ewc_long_run_ratio == pytest.approx(ewc_lrr)
    assert floored.bartlett_long_run_ratio == pytest.approx(base.bartlett_long_run_ratio)
    assert floored.autocorrelation_factor == pytest.approx(ewc_lrr)
    assert floored.t_stat_hac == pytest.approx(floored.t_stat / math.sqrt(ewc_lrr))
    assert floored.t_stat_hac < base.t_stat_hac
    assert floored.dsr_hac < base.dsr_hac

    # Flat series with ewc_nu returns 1.0 without error; invalid ewc_nu fails closed.
    flat = calibration.evaluate_return_series(
        [0.0] * 20, periods_per_year=252.0, trials=5, ewc_nu=12
    )
    assert flat.ewc_long_run_ratio == 1.0
    assert flat.bartlett_long_run_ratio == 1.0
    for bad in (0, -2, True, 12.0):
        with pytest.raises(ValueError, match="ewc_nu"):
            calibration.evaluate_return_series(
                drift,
                periods_per_year=252.0,
                trials=5,
                ewc_nu=bad,  # type: ignore[arg-type]
            )


def test_pure_noise_calibration_deterministic_and_controlled_fpr() -> None:
    r1 = calibration.calibrate_null_thresholds(
        periods=252,
        periods_per_year=252.0,
        replications=40,
        trials_per_rep=5,
        pairwise_corr=0.4,
        regimes=("gaussian", "ar1_pos"),
        neff_draws=400,
        seed=99,
    )
    r2 = calibration.calibrate_null_thresholds(
        periods=252,
        periods_per_year=252.0,
        replications=40,
        trials_per_rep=5,
        pairwise_corr=0.4,
        regimes=("gaussian", "ar1_pos"),
        neff_draws=400,
        seed=99,
    )
    assert r1 == r2
    assert len(r1) == 2
    for item in r1:
        assert 1.0 <= item.mean_effective_trials <= 5.0
        assert item.fpr_full_protocol <= item.fpr_hac_t
        assert item.fpr_full_protocol <= 0.10


def test_real_engine_panel_noise_and_s2_lookahead_alignment_canaries() -> None:
    """S2: Random-signal calibration PLUS future-return lookahead & past-return shift canaries."""
    res = calibration.calibrate_engine_panel_noise(
        replications=10, symbols=8, periods=40, groups=2, seed=17
    )
    assert res.replications == 10
    assert res.mean_net_sharpe < res.mean_gross_sharpe
    assert res.fpr_net_t_hac <= 0.20

    # Build a synthetic multi-symbol panel with exact known returns for both canaries.
    rng = random.Random(2026)
    start = datetime(2024, 1, 1, tzinfo=UTC)
    times = engine.rebalance_times(start, start + timedelta(days=90), timedelta(days=1))
    syms = [f"SYM{i:02d}" for i in range(12)]
    k_sym, k_time, k_close = [], [], []
    for sym in syms:
        px = 100.0
        for t in times:
            k_sym.append(sym)
            k_time.append(t)
            k_close.append(px)
            px *= math.exp(rng.gauss(0.0, 0.02))
    klines = pl.DataFrame(
        {
            "symbol": k_sym,
            "close": k_close,
            "knowable_time": pl.Series(k_time).cast(engine.TIME),
        }
    )
    prices = engine.prices_at(klines, times, max_staleness=timedelta(hours=24))
    rets = engine.period_returns(prices)

    # Canary 1 (lookahead): future return labeled honestly with knowable_time = next_time
    # MUST be rejected by engine.quantile_weights.
    future_honest = rets.select(
        "symbol",
        "time",
        pl.col("next_time").alias("knowable_time"),
        pl.col("ret").alias("value"),
    )
    with pytest.raises(ValueError, match="前视"):
        engine.quantile_weights(future_honest, prices, groups=3, long="high", min_names=12)

    # If a buggy caller lies about knowable_time = time, the canary detects massive Sharpe > 20.
    future_spoofed = rets.select(
        "symbol", "time", pl.col("time").alias("knowable_time"), pl.col("ret").alias("value")
    )
    w_spoof = engine.quantile_weights(future_spoofed, prices, groups=3, long="high", min_names=12)
    s_spoof = engine.summarize(
        engine.portfolio_returns(w_spoof, rets, cost_rate=0.0),
        column="gross",
        periods_per_year=365.0,
    )
    assert s_spoof["sharpe_annual"] > 20.0

    # Canary 2 (return alignment): past return (lagged 1 period, knowable at time) must yield
    # near-zero Sharpe on correct engine, whereas shifting returns by -1 period yields > 20.
    past_sig = rets.select(
        "symbol",
        pl.col("next_time").alias("time"),
        pl.col("next_time").alias("knowable_time"),
        pl.col("ret").alias("value"),
    ).filter(pl.col("time") < times[-1])
    w_past = engine.quantile_weights(past_sig, prices, groups=3, long="high", min_names=12)
    s_past = engine.summarize(
        engine.portfolio_returns(w_past, rets, cost_rate=0.0),
        column="gross",
        periods_per_year=365.0,
    )
    assert abs(s_past["sharpe_annual"]) < 4.0

    # Misaligned returns (shifted forward by 1 day) -> past_sig immediately explodes > 20.
    shifted_rets = rets.select(
        "symbol",
        pl.col("next_time").alias("time"),
        (pl.col("next_time") + timedelta(days=1)).alias("next_time"),
        "ret",
    )
    s_shift = engine.summarize(
        engine.portfolio_returns(w_past, shifted_rets, cost_rate=0.0),
        column="gross",
        periods_per_year=365.0,
    )
    assert s_shift["sharpe_annual"] > 20.0


def test_ewma_exact_weights_causality_and_s4_degenerate_variance() -> None:
    with pytest.raises(ValueError, match="只能指定"):
        gates.ewma_alpha()
    with pytest.raises(ValueError, match="只能指定"):
        gates.ewma_alpha(half_life=20.0, span=60.0)

    a_hl = gates.ewma_alpha(half_life=60.0)
    a_sp = gates.ewma_alpha(span=60.0)
    assert a_hl == pytest.approx(1.0 - 2.0 ** (-1.0 / 60.0))
    assert a_sp == pytest.approx(2.0 / 61.0)
    assert a_hl < a_sp

    # Explicit finite-sample weight verification for both volatility and correlation (C6).
    rng = random.Random(55)
    xa = [rng.gauss(0.001, 0.02) for _ in range(40)]
    xb = [0.6 * a + rng.gauss(0.0, 0.015) for a in xa]
    hl = 10.0
    alpha = gates.ewma_alpha(half_life=hl)
    v_seq = gates.ewma_volatility(xa, half_life=hl, periods_per_year=1.0, min_periods=5)
    c_seq = gates.ewma_correlation(xa, xb, half_life=hl, min_periods=5)
    ws = [alpha * ((1.0 - alpha) ** (len(xa) - 1 - i)) for i in range(len(xa))]
    w_tot = sum(ws)
    exp_vol = math.sqrt(sum(w * a * a for w, a in zip(ws, xa, strict=True)) / w_tot)
    ma = sum(w * a for w, a in zip(ws, xa, strict=True)) / w_tot
    mb = sum(w * b for w, b in zip(ws, xb, strict=True)) / w_tot
    va = sum(w * (a - ma) ** 2 for w, a in zip(ws, xa, strict=True)) / w_tot
    vb = sum(w * (b - mb) ** 2 for w, b in zip(ws, xb, strict=True)) / w_tot
    cov = sum(w * (a - ma) * (b - mb) for w, a, b in zip(ws, xa, xb, strict=True)) / w_tot
    assert v_seq[-1] == pytest.approx(exp_vol, abs=1e-14)
    assert c_seq[-1] == pytest.approx(cov / math.sqrt(va * vb), abs=1e-14)

    # S4: Constant / flat series must return None instead of roundoff garbage (like 0.1729).
    flat_corr = gates.ewma_correlation([0.01] * 30, [0.01] * 30, half_life=10.0, min_periods=10)
    assert all(val is None for val in flat_corr)

    # Causal check + stock-bond correlation regime flip detection.
    calm = [0.005, -0.005] * 15
    shock = [*calm, 0.10, -0.10, 0.12]
    v_calm = gates.ewma_volatility(calm, half_life=5.0, periods_per_year=252.0, min_periods=5)
    v_shock = gates.ewma_volatility(shock, half_life=5.0, periods_per_year=252.0, min_periods=5)
    assert v_calm == v_shock[: len(calm)]
    assert v_shock[-1] is not None and v_calm[-1] is not None
    assert v_shock[-1] > 3.0 * v_calm[-1]

    rng2 = random.Random(11)
    stocks_neg = [rng2.gauss(0.0, 0.01) for _ in range(60)]
    bonds_neg = [-x + rng2.gauss(0.0, 0.002) for x in stocks_neg]
    stocks_pos = [rng2.gauss(0.0, 0.01) for _ in range(60)]
    bonds_pos = [x + rng2.gauss(0.0, 0.002) for x in stocks_pos]
    corr = gates.ewma_correlation(
        stocks_neg + stocks_pos, bonds_neg + bonds_pos, half_life=10.0, min_periods=10
    )
    assert corr[59] is not None and corr[59] < -0.7
    assert corr[-1] is not None and corr[-1] > 0.7


def test_cusum_s1_ar1_bootstrap_c2_lagged_std_warn_recovery_and_irreversibility() -> None:
    # S1: AR(1) calibration widens retire_h relative to iid Gaussian so autocorrelation doesn't
    # triple false retirements.
    cal_iid = gates.calibrate_cusum_thresholds(
        baseline_sharpe_annual=1.2,
        periods_per_year=252.0,
        horizon_years=3.0,
        target_false_retire_rate=0.05,
        ar1_phi=0.0,
        replications=150,
        seed=42,
    )
    cal_ar1 = gates.calibrate_cusum_thresholds(
        baseline_sharpe_annual=1.2,
        periods_per_year=252.0,
        horizon_years=3.0,
        target_false_retire_rate=0.05,
        ar1_phi=0.25,
        replications=150,
        seed=42,
    )
    assert cal_ar1.retire_h > cal_iid.retire_h
    assert cal_ar1.noise_model == "ar1(phi=0.25)"
    assert cal_ar1.healthy_false_retire_rate <= 0.12

    # Stationary block bootstrap calibration on empirical residuals.
    rng = random.Random(31)
    emp_res = calibration.generate_null_returns(200, regime="ar1_pos", rng=rng)
    cal_boot = gates.calibrate_cusum_thresholds(
        baseline_sharpe_annual=1.2,
        periods_per_year=252.0,
        horizon_years=2.0,
        residual_series=emp_res,
        replications=80,
        seed=42,
    )
    assert cal_boot.noise_model.startswith("stationary_bootstrap")
    assert 0.0 < cal_boot.warn_h < cal_boot.retire_h

    # C2: Lagged standardization returns `(offset, z_series)` using sigma_{t-1} strictly.
    shadow = [0.01, -0.01] * 12 + [0.20]
    offset, zs = gates.standardize_for_cusum(shadow, half_life=5.0, min_periods=20)
    assert offset == 20
    assert len(zs) == len(shadow) - offset
    # Final 0.20 shock divided by calm sigma_{t-1} = 0.01 gives z = 20.0 (unattenuated!).
    assert zs[-1] == pytest.approx(20.0, abs=1e-9)

    # Warn -> normal recovery when S_t returns to 0 before hitting retire_h; retired never revives.
    spec = gates.CusumSpec(
        baseline_sharpe_annual=1.5, periods_per_year=252.0, warn_h=5.0, retire_h=12.0
    )
    warn_then_recover = [-3.0, -3.0, 10.0, 1.0]
    rec = gates.run_cusum_kill_switch(warn_then_recover, spec)
    assert rec.first_warn_index == 1
    assert rec.retire_index is None
    assert rec.steps[1].state == "warn" and rec.steps[1].risk_scale == 0.5
    assert rec.final_state == "normal" and rec.final_risk_scale == 1.0

    bad_then_good = [-2.0] * 40 + [5.0] * 100
    res = gates.run_cusum_kill_switch(bad_then_good, spec)
    assert res.final_state == "retired"
    assert res.final_risk_scale == 0.0
    assert res.retire_index is not None and res.retire_index < 40
    assert all(
        step.state == "retired" and step.risk_scale == 0.0 for step in res.steps[res.retire_index :]
    )


def test_b2_b3_s5_s6_s7_c3_c4_all_gates_hardened() -> None:
    # C3: Negative min_floor rejected.
    with pytest.raises(ValueError, match="不能为负数"):
        gates.check_modern_decay_floor(long_sharpe=0.8, modern_net_sharpe=-0.2, min_floor=-1.0)
    assert gates.check_modern_decay_floor(long_sharpe=0.80, modern_net_sharpe=0.45).passed
    assert not gates.check_modern_decay_floor(long_sharpe=1.20, modern_net_sharpe=0.45).passed

    # B2: Case, whitespace, and fullwidth Unicode bypass attempts MUST be blocked.
    prior_roles = {"trend": "return_driver"}
    for bypass in ("trend", "Trend", "trend ", "ｔｒｅｎｄ"):
        v = gates.check_role_registration(
            family=bypass,
            role="crisis_hedge",
            existing_family_roles=prior_roles,
            crisis_predictions={"covid": 1},
            benchmark_portfolio="60_40",
            hedge_weight=0.2,
            contribution_metric="dd",
            contribution_threshold=0.05,
        )
        assert not v.passed
        assert "洗白" in v.reason

    # Round-9 S2: Invisible chars (ZWSP/ZWJ/BOM/soft-hyphen) & Cyrillic homoglyphs MUST raise.
    for tricky in ("trend\u200b", "tr\u200dend", "\ufefftrend", "trend\u00ad", "tr\u0435nd"):
        with pytest.raises(ValueError, match="非法标识符"):
            gates.check_role_registration(
                family=tricky,
                role="crisis_hedge",
                existing_family_roles=prior_roles,
                crisis_predictions={"covid": 1},
                benchmark_portfolio="60_40",
                hedge_weight=0.2,
                contribution_metric="dd",
                contribution_threshold=0.05,
            )
        with pytest.raises(ValueError, match="非法标识符"):
            gates.check_cross_asset_breadth(
                [gates.SlotObservation("US", 0.5, 1000), gates.SlotObservation(tricky, 0.5, 1000)],
                min_slots=2,
                min_periods_per_slot=500,
                min_positive_fraction=0.5,
            )

    # S6 + Round-9 S3: Bool rejected, missing frozen spec fails closed (None/{}), tampering blocked.
    bool_bad = gates.check_role_registration(
        family="tail",
        role="crisis_hedge",
        existing_family_roles={},
        crisis_predictions={"covid": True},  # type: ignore[dict-item]
        benchmark_portfolio="core",
        hedge_weight=0.2,
        contribution_metric="dd",
        contribution_threshold=0.05,
    )
    assert not bool_bad.passed

    for missing_specs in (None, {}):
        fail_closed = gates.check_role_registration(
            family="tail",
            role="crisis_hedge",
            existing_family_roles={"tail": "crisis_hedge"},
            existing_hedge_specs=missing_specs,
            crisis_predictions={"covid": 1, "hike_2022": 1},
            benchmark_portfolio="other_bench",
            hedge_weight=0.20,
            contribution_metric="max_drawdown_reduction",
            contribution_threshold=1e-9,
        )
        assert not fail_closed.passed
        assert "拒绝放行" in fail_closed.reason

    frozen_specs = {
        "tail": gates.HedgeSpec(
            crisis_predictions={"covid": 1, "hike_2022": 1},
            benchmark_portfolio="temp_core",
            hedge_weight=0.20,
            contribution_metric="max_drawdown_reduction",
            contribution_threshold=0.05,
        )
    }
    tampered = gates.check_role_registration(
        family="TAIL ",
        role="crisis_hedge",
        existing_family_roles={"tail": "crisis_hedge"},
        existing_hedge_specs=frozen_specs,
        crisis_predictions={"covid": 1, "hike_2022": 1},
        benchmark_portfolio="temp_core",
        hedge_weight=0.20,
        contribution_metric="max_drawdown_reduction",
        contribution_threshold=1e-9,
    )
    assert not tampered.passed
    assert "contribution_threshold" in tampered.reason
    exact_ok = gates.check_role_registration(
        family="TAIL ",
        role="crisis_hedge",
        existing_family_roles={"tail": "crisis_hedge"},
        existing_hedge_specs=frozen_specs,
        crisis_predictions={"covid": 1, "hike_2022": 1},
        benchmark_portfolio="temp_core",
        hedge_weight=0.20,
        contribution_metric="max_drawdown_reduction",
        contribution_threshold=0.05,
    )
    assert exact_ok.passed

    # B3 + Round-9 C3: In-band leg stays untouched; trimmed buy >= band executes, < band cancels.
    reb_trim_ok = gates.apply_no_trade_band(
        {"A": 0.20, "B": 0.68},
        {"A": 0.35, "B": 0.65},
        band_abs=0.04,
    )
    assert reb_trim_ok.weights["B"] == pytest.approx(0.68, abs=1e-12)  # untouched!
    assert reb_trim_ok.weights["A"] == pytest.approx(0.32, abs=1e-12)  # +12pp >= 4pp band
    assert sum(reb_trim_ok.weights.values()) <= 1.0 + 1e-12
    assert reb_trim_ok.traded_names == ("A",)

    reb_dust_cancel = gates.apply_no_trade_band(
        {"A": 0.30, "B": 0.68},
        {"A": 0.35, "B": 0.65},
        band_abs=0.04,
    )
    assert reb_dust_cancel.weights["B"] == pytest.approx(0.68, abs=1e-12)  # untouched!
    assert reb_dust_cancel.weights["A"] == pytest.approx(0.30, abs=1e-12)  # +2pp < 4pp canceled!
    assert reb_dust_cancel.traded_names == ()
    assert sum(reb_dust_cancel.weights.values()) <= 1.0 + 1e-12

    # S7: Cash -> 50% A gives traded_abs = 0.50, matching engine.portfolio_returns turnover 1:1.
    reb_cash = gates.apply_no_trade_band({}, {"A": 0.50}, band_abs=0.04)
    assert reb_cash.traded_abs == pytest.approx(0.50, abs=1e-12)
    with pytest.raises(ValueError, match="当前权重之和超过"):
        gates.apply_no_trade_band({"A": 0.60, "B": 0.50}, {"A": 0.50, "B": 0.50}, band_abs=0.04)

    # S5: Duplicate slot raises ValueError; NaN slot counts as FAILED (not silently dropped).
    with pytest.raises(ValueError, match="槽位重复"):
        gates.check_cross_asset_breadth(
            [
                gates.SlotObservation("US", 0.5, 1000),
                gates.SlotObservation("us ", 0.4, 1000),
            ],
            min_slots=2,
            min_periods_per_slot=500,
            min_positive_fraction=0.5,
        )
    nan_slots = [
        gates.SlotObservation("US", 0.5, 1000),
        gates.SlotObservation("EU", float("nan"), 1000),
        gates.SlotObservation("JP", -0.1, 1000),
    ]
    nan_verdict = gates.check_cross_asset_breadth(
        nan_slots, min_slots=3, min_periods_per_slot=500, min_positive_fraction=0.66
    )
    assert not nan_verdict.passed  # 1/3 < 66%, NOT 1/2!

    # S5 & C4: Regime coverage rejects active > total and duplicate IDs; default min_eligible = 3.
    with pytest.raises(ValueError, match="槽位计数非法"):
        gates.check_regime_coverage(
            [gates.RegimeObservation("r1", 0.5, 500, active_slots=13, total_slots=12)],
            min_periods_per_regime=250,
            min_slot_coverage=0.5,
            min_winning_fraction=0.5,
        )
    # Default min_eligible_regimes=3 fails when only 2 eligible regimes exist.
    too_few = gates.check_regime_coverage(
        [
            gates.RegimeObservation("r1", 0.5, 500, active_slots=12, total_slots=12),
            gates.RegimeObservation("r2", 0.4, 500, active_slots=12, total_slots=12),
        ],
        min_periods_per_regime=250,
        min_slot_coverage=0.75,
        min_winning_fraction=0.5,
    )
    assert not too_few.passed


def test_cli_calibrate_smoke_and_protocol_neff_default(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli._default_neff_draws() == 4000
    rc = cli.main(
        [
            "calibrate",
            "--days",
            "120",
            "--days-per-year",
            "252",
            "--replications",
            "20",
            "--trials",
            "3",
            "--neff-draws",
            "400",
            "--seed",
            "7",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "纯噪声误报率校准" in out
    assert "N_eff MC 抽样 400" in out
    assert "fat_tail_ar1" in out


def test_cusum_conservative_calibration_s6_three_branches_and_fail_closed() -> None:
    rng = random.Random(2026)
    res = calibration.generate_null_returns(400, regime="ar1_pos", rng=rng)

    # Bartlett LRR helper in gates.py must match engine.long_run_ratio identically.
    assert gates._bartlett_long_run_ratio(res, 250) == pytest.approx(
        engine.long_run_ratio(res, 250), abs=1e-14
    )

    mean_r = sum(res) / len(res)
    centered = [v - mean_r for v in res]
    denom = sum(c * c for c in centered)
    num = sum(centered[i] * centered[i - 1] for i in range(1, len(centered)))
    phi_lag1 = max(0.0, num / denom)
    lrr = engine.long_run_ratio(res, 250)
    phi_lrr = (lrr - 1.0) / (lrr + 1.0)

    cal_boot = gates.calibrate_cusum_thresholds(
        baseline_sharpe_annual=1.0,
        periods_per_year=252.0,
        horizon_years=3.0,
        residual_series=res,
        replications=80,
        seed=99,
    )
    assert cal_boot.noise_model == "stationary_bootstrap(avg_block=30)"

    cal_ar1 = gates.calibrate_cusum_thresholds(
        baseline_sharpe_annual=1.0,
        periods_per_year=252.0,
        horizon_years=3.0,
        ar1_phi=phi_lag1,
        replications=80,
        seed=100,
    )
    cal_lrr = gates.calibrate_cusum_thresholds(
        baseline_sharpe_annual=1.0,
        periods_per_year=252.0,
        horizon_years=3.0,
        ar1_phi=phi_lrr,
        replications=80,
        seed=101,
    )
    cal_cons = gates.calibrate_cusum_conservative(
        residual_series=res,
        baseline_sharpe_annual=1.0,
        periods_per_year=252.0,
        horizon_years=3.0,
        replications=80,
        seed=99,
    )
    assert cal_cons.retire_h == max(cal_boot.retire_h, cal_ar1.retire_h, cal_lrr.retire_h)
    assert 0.0 < cal_cons.warn_h < cal_cons.retire_h

    # S6 adversarial test: iid + slow AR(1) phi=0.98 mixture (small lag-1 corr, high 250-lag LRR).
    # The 3rd Bartlett LRR branch must dominate lag-1 AR(1) and widen retire_h significantly.
    rng_slow = random.Random(2027)
    slow_s = 0.0
    slow_mix: list[float] = []
    for _ in range(1200):
        slow_s = 0.98 * slow_s + math.sqrt(1.0 - 0.98 * 0.98) * rng_slow.gauss(0.0, 1.0)
        slow_mix.append(math.sqrt(0.92) * rng_slow.gauss(0.0, 1.0) + math.sqrt(0.08) * slow_s)
    cal_slow = gates.calibrate_cusum_conservative(
        residual_series=slow_mix,
        baseline_sharpe_annual=1.0,
        periods_per_year=252.0,
        horizon_years=3.0,
        replications=80,
        seed=55,
    )
    assert cal_slow.noise_model.startswith("bartlett_lrr_ar1(")

    # Negative lag-1 autocorrelation is safely clamped to phi_lag1 = 0.0 (iid Gaussian floor).
    neg_res = [(-1.0) ** i + rng.gauss(0.0, 0.2) for i in range(320)]
    cal_neg = gates.calibrate_cusum_conservative(
        residual_series=neg_res,
        baseline_sharpe_annual=1.0,
        periods_per_year=252.0,
        horizon_years=1.0,
        replications=60,
        seed=7,
    )
    assert cal_neg.ar1_phi == 0.0
    assert 0.0 < cal_neg.warn_h < cal_neg.retire_h

    # S6 fail-closed: too short (< 10 * avg_block_length = 300), non-finite, zero-var, phi > 0.90.
    with pytest.raises(ValueError, match="至少需要 300 期"):
        gates.calibrate_cusum_conservative(
            residual_series=[0.1] * 299,
            baseline_sharpe_annual=1.0,
            periods_per_year=252.0,
            replications=50,
        )
    with pytest.raises(ValueError, match="非有限数值"):
        gates.calibrate_cusum_conservative(
            residual_series=[0.1] * 299 + [float("nan")],
            baseline_sharpe_annual=1.0,
            periods_per_year=252.0,
            replications=50,
        )
    with pytest.raises(ValueError, match="方差过小"):
        gates.calibrate_cusum_conservative(
            residual_series=[0.05] * 300,
            baseline_sharpe_annual=1.0,
            periods_per_year=252.0,
            replications=50,
        )
    # Near-unit-root series (raw_phi > 0.90) MUST raise rather than silently clamp.
    rng_ur = random.Random(88)
    x = 0.0
    unit_root = []
    for _ in range(350):
        x = 0.98 * x + rng_ur.gauss(0.0, 1.0)
        unit_root.append(x)
    with pytest.raises(ValueError, match="滞后一阶自相关过高"):
        gates.calibrate_cusum_conservative(
            residual_series=unit_root,
            baseline_sharpe_annual=1.0,
            periods_per_year=252.0,
            replications=50,
        )


def test_protocol_toml_g3_freeze_complete_and_wired() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    proto = config.load_protocol((repo_root / config.PROTOCOL_PATH).read_text(encoding="utf-8"))

    # Core G3 calibrated thresholds & effective trials method (S1, S2, S3, S7, Condition C).
    th = proto["thresholds"]
    assert th["statistic_basis"] == "bartlett_ewc_floor_hac"
    assert th["t_stat"] == pytest.approx(3.0)
    assert th["t_stat_with_mechanism"] == pytest.approx(2.85)
    assert th["ewc_long_run_variance_nu"] == 12
    assert th["mechanism_exception_max_ewc_lrr"] == pytest.approx(2.0)
    assert th["mechanism_exception_max_lag1_autocorr"] == pytest.approx(0.30)
    assert th["deflated_sharpe"] == pytest.approx(0.95)
    assert "deflated_sharpe_recommended_with_mechanism" not in th
    assert th["drop_best_periods"] == 2
    assert "drop_best_trades" not in th
    assert th["min_positive_quarters"] == 3
    assert th["nominal_fwer_cap"] == pytest.approx(0.05)

    eff = proto["effective_trials"]
    assert eff["method"] == "mc_max_equivalent_bldp"
    assert eff["mc_draws"] == 4000
    assert eff["confidence_z"] == pytest.approx(2.0)
    assert eff["aggregation_scope"] == "same_universe_same_segment"
    assert eff["inherited_trials_counting"] == "independent_by_domain"
    assert eff["missing_series_counting"] == "independent"
    assert set(eff["diagnostics_only"]) >= {"participation_ratio", "spectral_entropy", "li_ji"}

    # All 10 C6 deterministic gate sections must be frozen and valid.
    for section in (
        "decay_floor",
        "role_governance",
        "ewma",
        "parsimony",
        "kill_switch",
        "breadth",
        "provisional_benchmark",
        "rebalance",
        "regimes",
    ):
        assert section in proto, f"missing frozen C6 section: {section}"

    # Wire thresholds directly into calibration.GateThresholds.
    gate_th = calibration.GateThresholds(
        t_stat=th["t_stat"],
        deflated_sharpe=th["deflated_sharpe"],
        drop_best_periods=th["drop_best_periods"],
        min_positive_quarters=th["min_positive_quarters"],
    )
    assert gate_th.t_stat == 3.0 and gate_th.drop_best_periods == 2

    # Wire C6 #1 decay_floor.
    df = proto["decay_floor"]
    assert gates.check_modern_decay_floor(
        long_sharpe=0.80,
        modern_net_sharpe=0.45,
        min_floor=df["min_floor"],
        retention_ratio=df["long_ratio"],
    ).passed

    # Wire C6 #2 & #3 role_governance.
    rg = proto["role_governance"]
    assert set(rg["valid_roles"]) == set(gates.VALID_ROLES)
    assert rg["allow_role_switch"] is False
    assert rg["require_frozen_hedge_spec"] is True
    assert rg["bind_family_to_registry"] is True

    # Wire C6 #4 ewma (strictly half_life in evaluation_periods, never span or ambiguous days).
    ew = proto["ewma"]
    assert ew["convention"] == "half_life"
    assert ew["unit"] == "evaluation_periods"
    assert 0.0 < gates.ewma_alpha(half_life=ew["volatility_half_life_periods"]) < 1.0
    assert 0.0 < gates.ewma_alpha(half_life=ew["correlation_half_life_periods"]) < 1.0
    assert 0.0 < gates.ewma_alpha(half_life=ew["spread_half_life_periods"]) < 1.0

    # Wire C6 #5 parsimony.
    ps = proto["parsimony"]
    assert ps["max_free_params"] == 2
    assert ps["per_asset_tuning_allowed"] is False
    assert ps["canonical_trend_lookbacks_months"] == [1, 3, 12]

    # Wire C6 #6 kill_switch (S4 & S6 complete spec) into calibrate_cusum_conservative.
    ks = proto["kill_switch"]
    assert ks["threshold_selection"] == "max_of_ar1_block_bootstrap_and_bartlett_lrr"
    assert ks["post_horizon_policy"] == "recalibrate_and_reset_cusum"
    assert ks["stationary_bootstrap_block_length"] == pytest.approx(30.0)
    assert ks["bartlett_lrr_lags"] == 250
    assert ks["min_calibration_periods"] == 300
    assert ks["max_lag1_autocorr_for_calibration"] == pytest.approx(0.90)
    assert ks["portfolio_hard_drawdown_cap_sigma"] == pytest.approx(3.5)
    assert ks["portfolio_drawdown_sigma_basis"] == "target_annual_vol_else_ewma_vol"
    assert ks["portfolio_drawdown_window"] == "since_inception_peak"
    assert ks["portfolio_drawdown_scope"] == "diversified_multi_strategy_portfolio"
    assert ks["revival_requires_reregistration"] is True
    rng = random.Random(17)
    synth_res = calibration.generate_null_returns(
        ks["min_calibration_periods"], regime="ar1_pos", rng=rng
    )
    cal = gates.calibrate_cusum_conservative(
        residual_series=synth_res,
        baseline_sharpe_annual=1.0,
        periods_per_year=252.0,
        horizon_years=ks["horizon_years_u2"],
        target_false_retire_rate=ks["target_false_retire_rate"],
        warn_ratio=ks["warn_ratio"],
        haircut=ks["haircut"],
        slack_fraction=ks["slack_fraction"],
        avg_block_length=ks["stationary_bootstrap_block_length"],
        lrr_lags=ks["bartlett_lrr_lags"],
        max_autocorr=ks["max_lag1_autocorr_for_calibration"],
        replications=60,
        seed=17,
    )
    assert 0.0 < cal.warn_h < cal.retire_h

    # Wire C6 #7 breadth.
    br = proto["breadth"]
    slots = [gates.SlotObservation(f"s{i}", 0.4, br["min_periods_per_slot"]) for i in range(4)]
    assert gates.check_cross_asset_breadth(
        slots,
        min_slots=br["min_slots"],
        min_periods_per_slot=br["min_periods_per_slot"],
        min_positive_fraction=br["min_positive_fraction"],
    ).passed

    # Wire C6 #8 provisional_benchmark (slot IDs + pre-ETF availability policy).
    bm = proto["provisional_benchmark"]
    assert bm["slot_membership_binding"] == "u2_12_slot_table_frozen_before_etf_download"
    assert bm["pre_etf_availability_policy"] == (
        "ineligible_before_252d_live_etf_proxy_reported_separately"
    )
    weights = bm["weights"]
    assert set(weights) == {"us_large_cap_equity", "us_intermediate_treasury"}
    assert all(w > 0.0 for w in weights.values())
    assert sum(weights.values()) == pytest.approx(1.0, abs=1e-12)

    # Wire C6 #9 rebalance.
    rb = proto["rebalance"]
    assert rb["no_trade_band_abs"] == pytest.approx(0.04)
    reb = gates.apply_no_trade_band(
        {"A": 0.50, "B": 0.50},
        {"A": 0.52, "B": 0.48},
        band_abs=rb["no_trade_band_abs"],
        full_exit_bypasses_band=rb["full_exit_bypasses_band"],
    )
    assert reb.traded_names == ()

    # Wire C6 #10 regimes.
    reg = proto["regimes"]
    reg_obs = [
        gates.RegimeObservation(f"r{i}", 0.3, reg["min_periods_per_regime"], 10, 12)
        for i in range(reg["min_eligible_regimes"])
    ]
    assert gates.check_regime_coverage(
        reg_obs,
        min_periods_per_regime=reg["min_periods_per_regime"],
        min_slot_coverage=reg["min_slot_coverage"],
        min_winning_fraction=reg["min_winning_fraction"],
        min_eligible_regimes=reg["min_eligible_regimes"],
    ).passed


def test_evaluate_return_series_extra_ewc_nus() -> None:
    # Default extra_ewc_nus=() leaves historical Gate D output completely unchanged.
    rng = random.Random(20261224)
    n = 252
    # Construct slow-drift series where EWC(6) exceeds EWC(12) and Bartlett LRR.
    vals = []
    x = 0.0
    for _ in range(n):
        x = 0.92 * x + rng.gauss(0.0, 0.01)
        vals.append(0.001 + x)

    base = calibration.evaluate_return_series(
        vals, periods_per_year=252.0, trials=1, drop_best_periods=2, ewc_nu=12
    )
    assert base.ewc_short_long_run_ratio is None

    dual = calibration.evaluate_return_series(
        vals,
        periods_per_year=252.0,
        trials=1,
        drop_best_periods=2,
        ewc_nu=12,
        extra_ewc_nus=(6,),
    )
    assert dual.ewc_short_long_run_ratio is not None
    assert dual.ewc_long_run_ratio is not None
    expected_ewc6 = engine.ewc_long_run_ratio(vals, 6)
    assert dual.ewc_short_long_run_ratio == pytest.approx(expected_ewc6)
    assert dual.autocorrelation_factor == pytest.approx(
        max(base.bartlett_long_run_ratio, dual.ewc_long_run_ratio, expected_ewc6)
    )
    assert dual.autocorrelation_factor >= base.autocorrelation_factor
    assert abs(dual.t_stat_hac) <= abs(base.t_stat_hac) + 1e-12
    assert dual.ewc_long_run_ratio == pytest.approx(base.ewc_long_run_ratio)

    # Degenerate constant series populates ewc_short_long_run_ratio = 1.0 when requested.
    flat = calibration.evaluate_return_series(
        [0.0] * 60, periods_per_year=252.0, trials=1, ewc_nu=12, extra_ewc_nus=(6,)
    )
    assert flat.ewc_short_long_run_ratio == pytest.approx(1.0)

    # Invalid extra_ewc_nus fail closed.
    for bad in ((0,), (-2,), (True,), "6"):
        with pytest.raises(ValueError, match="extra_ewc_nus"):
            calibration.evaluate_return_series(
                vals,
                periods_per_year=252.0,
                trials=1,
                ewc_nu=12,
                extra_ewc_nus=bad,  # type: ignore[arg-type]
            )
