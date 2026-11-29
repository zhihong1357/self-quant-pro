"""Tests for G3 meta-research calibration (`calibration.py`) and C6 gates (`gates.py`)."""

from __future__ import annotations

import math
import random
from datetime import UTC, datetime, timedelta

import polars as pl
import pytest

from sqp import cli
from sqp.research import calibration, engine, gates


def test_jacobi_eigenvalues_exact_properties() -> None:
    # 3x3 equicorrelation matrix with rho = 0.5 has exact eigenvalues 2.0, 0.5, 0.5.
    rho = 0.5
    corr = [
        [1.0, rho, rho],
        [rho, 1.0, rho],
        [rho, rho, 1.0],
    ]
    eigs = calibration.symmetric_eigenvalues(corr)
    assert len(eigs) == 3
    assert eigs[0] == pytest.approx(2.0, abs=1e-10)
    assert eigs[1] == pytest.approx(0.5, abs=1e-10)
    assert eigs[2] == pytest.approx(0.5, abs=1e-10)
    assert sum(eigs) == pytest.approx(3.0, abs=1e-10)

    # Reject non-symmetric or non-square inputs.
    with pytest.raises(ValueError, match="不对称"):
        calibration.symmetric_eigenvalues([[1.0, 0.5], [0.0, 1.0]])
    with pytest.raises(ValueError, match="方阵"):
        calibration.symmetric_eigenvalues([[1.0, 0.0]])


def test_effective_independent_trials_bounds_and_clusters() -> None:
    rng = random.Random(7)
    base = [rng.gauss(0.0, 0.01) for _ in range(300)]

    # Identical copies -> exactly 1 effective trial.
    ident = calibration.effective_independent_trials([base, base, [2.0 * x for x in base]])
    assert ident.nominal_trials == 3
    assert ident.participation_ratio == pytest.approx(1.0, abs=1e-8)
    assert ident.spectral_entropy == pytest.approx(1.0, abs=1e-8)
    assert ident.li_ji == pytest.approx(1.0, abs=1e-8)
    assert ident.conservative_trials == 1

    # Exact identity correlation matrix (4 orthogonal trials) -> exactly 4.
    eye4 = [[1.0 if i == j else 0.0 for j in range(4)] for i in range(4)]
    ortho = calibration.effective_trials_from_corr(eye4)
    assert ortho.participation_ratio == pytest.approx(4.0, abs=1e-10)
    assert ortho.spectral_entropy == pytest.approx(4.0, abs=1e-10)
    assert ortho.li_ji == pytest.approx(4.0, abs=1e-10)
    assert ortho.conservative_trials == 4

    # 2 independent clusters of 3 nearly identical trials each (6 total) -> ~2 effective trials.
    c1 = [rng.gauss(0.0, 0.01) for _ in range(600)]
    c2 = [rng.gauss(0.0, 0.01) for _ in range(600)]
    clustered = [[x + rng.gauss(0.0, 0.0005) for x in c1] for _ in range(3)] + [
        [x + rng.gauss(0.0, 0.0005) for x in c2] for _ in range(3)
    ]
    res = calibration.effective_independent_trials(clustered)
    assert res.nominal_trials == 6
    assert 1.8 <= res.participation_ratio <= 2.3
    assert 1.8 <= res.spectral_entropy <= 2.4
    assert 2 <= res.conservative_trials <= 3

    # Reject non-PSD correlation matrix.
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
    # For single trial (trials=1), HAC DSR equals Phi(t_stat_hac) exactly.
    from statistics import NormalDist

    assert ev.dsr_hac == pytest.approx(NormalDist().cdf(ev.t_stat_hac), abs=1e-12)


def test_pure_noise_calibration_deterministic_and_controlled_fpr() -> None:
    r1 = calibration.calibrate_null_thresholds(
        periods=252,
        periods_per_year=252.0,
        replications=80,
        trials_per_rep=5,
        pairwise_corr=0.4,
        regimes=("gaussian", "ar1_pos"),
        seed=99,
    )
    r2 = calibration.calibrate_null_thresholds(
        periods=252,
        periods_per_year=252.0,
        replications=80,
        trials_per_rep=5,
        pairwise_corr=0.4,
        regimes=("gaussian", "ar1_pos"),
        seed=99,
    )
    assert r1 == r2
    assert len(r1) == 2
    for item in r1:
        assert 1.0 <= item.mean_effective_trials <= 5.0
        # Full protocol gate must never exceed raw HAC t false-positive rate.
        assert item.fpr_full_protocol <= item.fpr_hac_t
        # Under nominal t >= 3.0 + DSR >= 0.95 + robustness, FWER must stay tiny.
        assert item.fpr_full_protocol <= 0.05


def test_real_engine_panel_noise_calibration() -> None:
    res = calibration.calibrate_engine_panel_noise(
        replications=10, symbols=8, periods=40, groups=2, seed=17
    )
    assert res.replications == 10
    assert res.mean_net_sharpe < res.mean_gross_sharpe
    assert res.fpr_net_t_hac <= 0.20


def test_ewma_volatility_and_correlation_causal_and_fast() -> None:
    # Half-life vs span exclusivity and exact conversion.
    with pytest.raises(ValueError, match="只能指定"):
        gates.ewma_alpha()
    with pytest.raises(ValueError, match="只能指定"):
        gates.ewma_alpha(half_life=20.0, span=60.0)

    a_hl = gates.ewma_alpha(half_life=60.0)
    a_sp = gates.ewma_alpha(span=60.0)
    assert a_hl == pytest.approx(1.0 - 2.0 ** (-1.0 / 60.0))
    assert a_sp == pytest.approx(2.0 / 61.0)
    # Half-life 60 decays much slower than span 60 (half-life 60 ~= span 173).
    assert a_hl < a_sp

    # Causal check: changing future return does not alter past volatility.
    calm = [0.005, -0.005] * 15
    shock = [*calm, 0.10, -0.10, 0.12]
    v_calm = gates.ewma_volatility(calm, half_life=5.0, periods_per_year=252.0, min_periods=5)
    v_shock = gates.ewma_volatility(shock, half_life=5.0, periods_per_year=252.0, min_periods=5)
    assert v_calm[:4] == [None, None, None, None]
    assert v_calm == v_shock[: len(calm)]
    assert v_shock[-1] is not None and v_calm[-1] is not None
    assert v_shock[-1] > 3.0 * v_calm[-1]

    # Stock-bond correlation regime flip detection: negative then positive.
    rng = random.Random(11)
    stocks_neg = [rng.gauss(0.0, 0.01) for _ in range(60)]
    bonds_neg = [-x + rng.gauss(0.0, 0.002) for x in stocks_neg]
    stocks_pos = [rng.gauss(0.0, 0.01) for _ in range(60)]
    bonds_pos = [x + rng.gauss(0.0, 0.002) for x in stocks_pos]
    corr = gates.ewma_correlation(
        stocks_neg + stocks_pos, bonds_neg + bonds_pos, half_life=10.0, min_periods=10
    )
    assert corr[59] is not None and corr[59] < -0.7
    assert corr[-1] is not None and corr[-1] > 0.7


def test_cusum_kill_switch_irreversibility_and_calibration() -> None:
    cal = gates.calibrate_cusum_thresholds(
        baseline_sharpe_annual=1.5,
        periods_per_year=252.0,
        horizon_years=3.0,
        target_false_retire_rate=0.05,
        replications=120,
        seed=42,
    )
    assert 0.0 < cal.warn_h < cal.retire_h
    assert cal.healthy_false_retire_rate <= 0.15
    assert cal.dead_detection_rate > cal.healthy_false_retire_rate

    spec = gates.CusumSpec(
        baseline_sharpe_annual=1.5,
        periods_per_year=252.0,
        warn_h=cal.warn_h,
        retire_h=cal.retire_h,
    )
    # Sharp negative drawdown triggers retirement; subsequent huge gains MUST NOT revive it.
    bad_then_good = [-2.0] * 40 + [5.0] * 100
    res = gates.run_cusum_kill_switch(bad_then_good, spec)
    assert res.final_state == "retired"
    assert res.final_risk_scale == 0.0
    assert res.retire_index is not None and res.retire_index < 40
    assert all(
        step.state == "retired" and step.risk_scale == 0.0 for step in res.steps[res.retire_index :]
    )


def test_c6_modern_decay_role_band_breadth_and_regime_gates() -> None:
    # C6 #1: Modern decay floor.
    ok = gates.check_modern_decay_floor(long_sharpe=0.80, modern_net_sharpe=0.45)
    assert ok.passed
    bad = gates.check_modern_decay_floor(long_sharpe=1.20, modern_net_sharpe=0.45)
    assert not bad.passed
    assert bad.details["hurdle"] == pytest.approx(0.60)

    # C6 #2 & #3: Anti-role-laundering & frozen hedge registration.
    prior = {"tradfi.ts-trend": "return_driver"}
    launder = gates.check_role_registration(
        family="tradfi.ts-trend",
        role="crisis_hedge",
        existing_family_roles=prior,
        crisis_predictions={"covid_shock_stimulus": 1, "inflation_hike_corr_flip": 1},
        benchmark_portfolio="60/40",
        hedge_weight=0.20,
        contribution_metric="max_drawdown_reduction",
        contribution_threshold=0.05,
    )
    assert not launder.passed
    assert "洗白" in launder.reason

    incomplete_hedge = gates.check_role_registration(
        family="tradfi.tail-hedge",
        role="crisis_hedge",
        existing_family_roles=prior,
    )
    assert not incomplete_hedge.passed

    valid_hedge = gates.check_role_registration(
        family="tradfi.tail-hedge",
        role="crisis_hedge",
        existing_family_roles=prior,
        crisis_predictions={"covid_shock_stimulus": 1, "inflation_hike_corr_flip": 1},
        benchmark_portfolio="temp_equal_vol_core",
        hedge_weight=0.20,
        contribution_metric="max_drawdown_reduction",
        contribution_threshold=0.05,
    )
    assert valid_hedge.passed

    # C6 #9: Absolute NAV no-trade band (4 percentage points) + mechanical full exit bypass.
    reb = gates.apply_no_trade_band(
        {"SPY": 0.30, "TLT": 0.30, "GLD": 0.03},
        {"SPY": 0.32, "TLT": 0.22, "GLD": 0.0},
        band_abs=0.04,
    )
    # SPY diff 2pp < 4pp -> untouched; TLT diff 8pp >= 4pp -> traded; GLD full exit -> executed!
    assert reb.weights["SPY"] == pytest.approx(0.30)
    assert reb.weights["TLT"] == pytest.approx(0.22)
    assert "GLD" not in reb.weights
    assert reb.traded_names == ("GLD", "TLT")
    assert reb.turnover_saved > 0.0

    # C6 #7: Cross-asset breadth.
    slots = [
        gates.SlotObservation("US_EQ", 0.5, 2000),
        gates.SlotObservation("DEV_EQ", 0.4, 2000),
        gates.SlotObservation("GOLD", 0.3, 2000),
        gates.SlotObservation("BOND", -0.1, 2000),
        gates.SlotObservation("SHORT_HIST", -0.9, 100),  # excluded by min_periods
    ]
    breadth = gates.check_cross_asset_breadth(
        slots, min_slots=4, min_periods_per_slot=500, min_positive_fraction=0.75
    )
    assert breadth.passed

    # C6 #10: Regime coverage excludes dotcom bust when slot coverage is too low.
    regimes = [
        gates.RegimeObservation("dotcom_bust", -0.5, 750, active_slots=2, total_slots=12),
        gates.RegimeObservation("gfc", 0.4, 440, active_slots=12, total_slots=12),
        gates.RegimeObservation("covid", 0.6, 504, active_slots=12, total_slots=12),
        gates.RegimeObservation("hike_2022", 0.3, 501, active_slots=12, total_slots=12),
    ]
    cov = gates.check_regime_coverage(
        regimes,
        min_periods_per_regime=250,
        min_slot_coverage=0.75,
        min_winning_fraction=0.75,
        min_eligible_regimes=3,
    )
    assert cov.passed
    assert cov.details["excluded_regimes"] == ["dotcom_bust"]


def test_cli_calibrate_smoke(capsys: pytest.CaptureFixture[str]) -> None:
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
            "--seed",
            "7",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "纯噪声误报率校准" in out
    assert "fat_tail_ar1" in out
    assert math.isfinite(1.0)
