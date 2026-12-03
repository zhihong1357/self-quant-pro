"""Tests for G4 unified portfolio model, Track S TSMOM sleeve, signal admission, and CSCV PBO."""

from __future__ import annotations

import math
import random
from datetime import date, timedelta

import pytest

from sqp.research import calibration, costs, gates, model


def _biz_dates(n: int, start: date = date(2020, 1, 2)) -> tuple[date, ...]:
    out: list[date] = []
    cur = start
    while len(out) < n:
        if cur.weekday() < 5:
            out.append(cur)
        cur += timedelta(days=1)
    return tuple(out)


def test_combine_sleeves_strict_causality_zero_lookahead():
    """Mutating future returns at t >= cut MUST NOT alter weights at <= cut or returns at < cut."""
    rng = random.Random(42)
    n = 160
    dates = _biz_dates(n)
    r_a = [0.0004 + rng.gauss(0.0, 0.008) for _ in range(n)]
    r_b = [0.0005 + rng.gauss(0.0, 0.015) for _ in range(n)]

    cusum = gates.CusumSpec(
        baseline_sharpe_annual=1.0,
        periods_per_year=252.0,
        warn_h=1.5,
        retire_h=3.0,
    )
    sleeves_orig = [
        model.SleeveSeries("s_a", "track_s", "return_driver", dates, tuple(r_a), cusum_spec=cusum),
        model.SleeveSeries("s_b", "track_a", "return_driver", dates, tuple(r_b), cusum_spec=cusum),
    ]
    cfg = model.UnifiedModelConfig(
        min_vol_periods=20,
        rebalance_every_n_periods=5,
        max_single_sleeve_weight=0.60,
    )
    res_orig = model.combine_sleeves(sleeves_orig, config=cfg, capital_usd=50_000.0)

    # Mutate future returns drastically from index `cut` onward.
    cut = 90
    r_a_mut = list(r_a)
    r_b_mut = list(r_b)
    for t in range(cut, n):
        r_a_mut[t] = -0.25 if t % 2 == 0 else 0.50
        r_b_mut[t] = 0.80 if t % 2 == 0 else -0.35

    sleeves_mut = [
        model.SleeveSeries(
            "s_a", "track_s", "return_driver", dates, tuple(r_a_mut), cusum_spec=cusum
        ),
        model.SleeveSeries(
            "s_b", "track_a", "return_driver", dates, tuple(r_b_mut), cusum_spec=cusum
        ),
    ]
    res_mut = model.combine_sleeves(sleeves_mut, config=cfg, capital_usd=50_000.0)

    # Every weight up to AND INCLUDING index `cut` must be bit-for-bit identical!
    for t in range(cut + 1):
        assert res_orig.weights_history[t] == res_mut.weights_history[t], f"lookahead at t={t}"
        assert res_orig.drawdown_cap_active[t] == res_mut.drawdown_cap_active[t]
    # Every realized return strictly before `cut` must be bit-for-bit identical!
    for t in range(cut):
        assert res_orig.gross_returns[t] == res_mut.gross_returns[t]
        assert res_orig.net_excess_returns[t] == res_mut.net_excess_returns[t]
        assert res_orig.turnovers[t] == res_mut.turnovers[t]


def test_combine_sleeves_inverse_ewma_vol_and_small_capital_position_cap():
    rng = random.Random(101)
    n = 120
    dates = _biz_dates(n)

    # Create 8 sleeves: s0..s7 with differing volatilities and budgets.
    sleeves: list[model.SleeveSeries] = []
    for i in range(8):
        vol = 0.004 if i == 0 else (0.025 if i == 1 else 0.010)
        rets = tuple(0.0003 + rng.gauss(0.0, vol) for _ in range(n))
        sleeves.append(
            model.SleeveSeries(
                sleeve_id=f"s{i}",
                track="track_s",
                role="return_driver",
                dates=dates,
                returns=rets,
                risk_budget=1.5 if i < 2 else 1.0,
            )
        )

    cfg = model.UnifiedModelConfig(
        min_vol_periods=20,
        small_capital_threshold_usd=3_000.0,
        small_capital_max_positions=5,
        max_single_sleeve_weight=0.50,
    )

    # Small capital ($1,500 < $3,000) MUST hold at most 5 active sleeves at any time.
    res_small = model.combine_sleeves(sleeves, config=cfg, capital_usd=1_500.0)
    assert max(len(w) for w in res_small.weights_history) <= 5
    assert max(len(w) for w in res_small.weights_history[25:]) == 5

    # Larger capital ($50,000) holds all 8 sleeves, and low-vol s0 outweighs high-vol s1.
    res_large = model.combine_sleeves(sleeves, config=cfg, capital_usd=50_000.0)
    last_w = res_large.weights_history[-1]
    assert len(last_w) == 8
    assert last_w["s0"] > last_w["s1"]
    assert all(w <= cfg.max_single_sleeve_weight + 1e-12 for w in last_w.values())


def test_layer1_drawdown_halving_and_layer2_cusum_retirement():
    n = 140
    dates = _biz_dates(n)
    # Healthy sleeve A, crashing/dead sleeve B.
    r_a = [0.0010 if i % 2 == 0 else -0.0002 for i in range(n)]
    r_b = [0.0010 if i < 25 else -0.015 for i in range(n)]

    strict_cusum = gates.CusumSpec(
        baseline_sharpe_annual=1.5,
        periods_per_year=252.0,
        warn_h=1.0,
        retire_h=2.5,
    )
    sleeves = [
        model.SleeveSeries("healthy", "track_s", "return_driver", dates, tuple(r_a)),
        model.SleeveSeries(
            "dying", "track_a", "return_driver", dates, tuple(r_b), cusum_spec=strict_cusum
        ),
    ]
    cfg = model.UnifiedModelConfig(
        min_vol_periods=20,
        target_annual_vol=0.12,
        max_single_sleeve_weight=0.80,
        hard_drawdown_cap_sigma=1.0,  # 12% DD cap to verify Layer 1 trigger cleanly
        hard_drawdown_risk_scale=0.50,
    )
    res = model.combine_sleeves(sleeves, config=cfg, capital_usd=100_000.0)

    # Layer 2: dying sleeve MUST be permanently retired and zeroed out!
    assert res.sleeve_cusum_final_states["dying"] == "retired"
    assert res.weights_history[-1].get("dying", 0.0) == 0.0
    assert res.weights_history[-1].get("healthy", 0.0) > 0.0

    # Test Layer 1 portfolio hard drawdown cap explicitly on a single crashing sleeve.
    crash_rets = [0.001 if i < 30 else (-0.03 if i < 45 else 0.005) for i in range(100)]
    res_dd = model.combine_sleeves(
        [
            model.SleeveSeries(
                "crash", "track_s", "return_driver", _biz_dates(100), tuple(crash_rets)
            )
        ],
        config=model.UnifiedModelConfig(
            min_vol_periods=20,
            target_annual_vol=0.10,
            max_single_sleeve_weight=1.0,
            hard_drawdown_cap_sigma=1.0,  # 10% hard drawdown cap
            hard_drawdown_risk_scale=0.50,
            no_trade_band_abs=0.0,
        ),
    )
    assert any(res_dd.drawdown_cap_active), "Layer 1 portfolio hard drawdown cap did not trigger"
    first_dd_idx = res_dd.drawdown_cap_active.index(True)
    # Trigger MUST occur strictly after the crash begins (causal, never before t=31).
    assert first_dd_idx > 31


def test_tsmom_sleeve_causality_trend_capture_and_capacity_handoff():
    n = 360
    dates = _biz_dates(n)
    rf = [0.03 / 252.0] * n
    # Bull trend first 200 days, sustained bear trend next 160 days.
    rng = random.Random(9)
    rets = [(0.0015 if i < 200 else -0.0020) + rng.gauss(0.0, 0.006) for i in range(n)]

    ts = model.tsmom_sleeve_returns(
        dates,
        rets,
        risk_free_returns=rf,
        lookbacks_periods=(10, 20, 40),
        min_vol_periods=15,
        rebalance_every_n_periods=5,
    )
    # Warmup (first 40 days) holds 0 weight and earns RF.
    assert all(w == 0.0 for w in ts.weights[:40])
    # During bull regime (around day 150), weight is positive.
    assert ts.weights[150] > 0.2
    # Deep into bear regime (around day 340), trend exits cleanly to cash (weight == 0.0).
    assert ts.weights[340] == 0.0
    assert math.isclose(ts.gross_returns[340], rf[340], abs_tol=1e-12)

    # Causality check on TSMOM: mutate day 150 onward -> weights <= 150 identical!
    rets_mut = list(rets)
    for t in range(150, n):
        rets_mut[t] = -0.30
    ts_mut = model.tsmom_sleeve_returns(
        dates,
        rets_mut,
        risk_free_returns=rf,
        lookbacks_periods=(10, 20, 40),
        min_vol_periods=15,
        rebalance_every_n_periods=5,
    )
    assert ts.weights[:151] == ts_mut.weights[:151]
    assert ts.gross_returns[:150] == ts_mut.gross_returns[:150]

    # End-to-end handoff: TSMOM -> SleeveSeries -> combine_sleeves -> build_capacity_curve.
    sleeve = ts.to_sleeve_series(sleeve_id="us_equity_tsmom")
    assert sleeve.internal_turnovers == ts.turnovers
    assert sleeve.internal_invested_weights == ts.weights
    comb = model.combine_sleeves(
        [sleeve],
        config=model.UnifiedModelConfig(min_vol_periods=20, max_single_sleeve_weight=1.0),
        risk_free_returns=dict(zip(dates, rf, strict=True)),
    )
    curve = costs.build_capacity_curve(
        comb.executions,
        costs.EtfCostModel.ibkr_pro_tiered(),
        periods_per_year=252.0,
        capital_grid_usd=(1_000.0, 10_000.0, 100_000.0),
    )
    assert len(curve.points) == 3
    # Internal TSMOM turnover must propagate so $1k faces higher annual exec cost than $100k.
    assert curve.points[0].avg_annual_turnover > 0.5
    assert curve.points[0].avg_annual_exec_cost_drag > curve.points[2].avg_annual_exec_cost_drag


def test_signal_admission_marginal_contribution_hedge_and_precommitted_pool():
    rng = random.Random(55)
    n = 252
    dates = _biz_dates(n)
    base = [0.0002 + rng.gauss(0.0, 0.008) for _ in range(n)]
    # Strong orthogonal return driver improves Sharpe and t_hac cleanly without worsening MDD.
    better = [b + 0.0010 for b in base]
    better_stressed = [r - 0.0001 for r in better]

    rd_spec = model.AdmissionSpec(
        hypothesis_id="H-0020",
        family="u2.trend-breadth",
        role="return_driver",
        mode="marginal_contribution",
        periods_per_year=252.0,
    )
    res_pass = model.evaluate_signal_admission(
        rd_spec,
        existing_family_roles={},
        dates=dates,
        baseline_excess_returns=base,
        augmented_excess_returns=better,
        augmented_stressed_excess_returns=better_stressed,
    )
    assert res_pass.admitted is True
    assert res_pass.status == "admitted_e2"
    assert res_pass.delta_sharpe_annual is not None and res_pass.delta_sharpe_annual > 0.05

    # Anti-role-laundering: switching an existing return_driver family to crisis_hedge fails!
    hedge_spec = gates.HedgeSpec(
        crisis_predictions={"covid_2020": 1, "inflation_2022": 1},
        benchmark_portfolio="u2_provisional_60_40_eq_ust",
        hedge_weight=0.20,
        contribution_metric="max_drawdown_reduction",
        contribution_threshold=0.02,
    )
    launder_spec = model.AdmissionSpec(
        hypothesis_id="H-0021",
        family="u2.trend-breadth",
        role="crisis_hedge",
        mode="marginal_contribution",
        hedge_spec=hedge_spec,
    )
    res_launder = model.evaluate_signal_admission(
        launder_spec,
        existing_family_roles={"u2.trend-breadth": "return_driver"},
        dates=dates,
        baseline_excess_returns=base,
        augmented_excess_returns=better,
        augmented_stressed_excess_returns=better_stressed,
        crisis_window_returns={"covid_2020": 0.08, "inflation_2022": 0.12},
    )
    assert res_launder.admitted is False
    assert "role_governance" in res_launder.failed_checks

    # Legitimate crisis_hedge: reduces MDD by >= 2pp and gets all crisis signs right.
    base_with_crash = list(base)
    aug_hedged = list(base)
    for t in range(100, 120):
        base_with_crash[t] = -0.015
        aug_hedged[t] = -0.005
    hedge_ok_spec = model.AdmissionSpec(
        hypothesis_id="H-0022",
        family="u2.crisis-trend",
        role="crisis_hedge",
        mode="marginal_contribution",
        hedge_spec=hedge_spec,
    )
    res_hedge = model.evaluate_signal_admission(
        hedge_ok_spec,
        existing_family_roles={},
        dates=dates,
        baseline_excess_returns=base_with_crash,
        augmented_excess_returns=aug_hedged,
        augmented_stressed_excess_returns=[r + 0.0005 for r in aug_hedged],
        crisis_window_returns={"covid_2020": 0.08, "inflation_2022": 0.12},
    )
    assert res_hedge.admitted is True

    # Crisis hedge with wrong crisis sign MUST fail.
    res_hedge_wrong = model.evaluate_signal_admission(
        hedge_ok_spec,
        existing_family_roles={},
        dates=dates,
        baseline_excess_returns=base_with_crash,
        augmented_excess_returns=aug_hedged,
        augmented_stressed_excess_returns=[r + 0.0005 for r in aug_hedged],
        crisis_window_returns={"covid_2020": -0.04, "inflation_2022": 0.12},
    )
    assert res_hedge_wrong.admitted is False
    assert "crisis_predictions" in res_hedge_wrong.failed_checks

    # Decision 0030 precommitted_pool admission for H-0009 (no forward data inspected!).
    h0009_spec = model.AdmissionSpec(
        hypothesis_id="H-0009",
        family="crypto.funding-carry",
        role="return_driver",
        mode="precommitted_pool",
        precommitted_decision_id="0030",
        frozen_trial_id="T-0006",
    )
    res_pool = model.evaluate_signal_admission(
        h0009_spec,
        existing_family_roles={},
        exploration_net_positive=True,
        exploration_stressed_cost_positive=True,
        exploration_mechanism_consistent=True,
    )
    assert res_pool.admitted is True
    assert res_pool.status == "admitted_provisional_pool"
    assert res_pool.evidence_level == "E1_provisional_pool"
    assert res_pool.forward_data_inspected is False

    # Missing exploration stress pass fails precommitted_pool admission.
    res_pool_bad = model.evaluate_signal_admission(
        h0009_spec,
        existing_family_roles={},
        exploration_net_positive=True,
        exploration_stressed_cost_positive=False,
        exploration_mechanism_consistent=True,
    )
    assert res_pool_bad.admitted is False
    assert "exploration_stressed_cost_positive" in res_pool_bad.failed_checks


def test_compute_pbo_cscv_noise_vs_true_edge_and_duplicate_attack():
    rng = random.Random(2026)
    n = 160

    # 1. Pure random zero-edge arms -> high overfitting probability (~0.4 to 0.7).
    noise_arms = [[rng.gauss(0.0, 0.01) for _ in range(n)] for _ in range(8)]
    pbo_noise = calibration.compute_pbo_cscv(noise_arms, max_blocks=12)
    assert pbo_noise.num_blocks == 12
    assert pbo_noise.num_splits == math.comb(12, 6)
    assert pbo_noise.pbo > 0.30

    # 2. One strong persistent alpha arm + 7 noise arms -> very low PBO (< 0.05).
    strong_arm = [0.005 + rng.gauss(0.0, 0.008) for _ in range(n)]
    pbo_strong = calibration.compute_pbo_cscv([strong_arm, *noise_arms[:7]], max_blocks=12)
    assert pbo_strong.pbo < 0.05
    assert pbo_strong.median_oos_sharpe_of_is_winner > 0.2

    # 3. Duplicate identical arms cannot game PBO (conservative midrank = 0.5 -> PBO = 1.0).
    dup = [strong_arm, list(strong_arm), list(strong_arm)]
    pbo_dup = calibration.compute_pbo_cscv(dup, max_blocks=8)
    assert math.isclose(pbo_dup.pbo, 1.0, abs_tol=1e-12)

    # 4. Input validation checks.
    with pytest.raises(ValueError, match="至少需要 2 条"):
        calibration.compute_pbo_cscv([strong_arm])
    with pytest.raises(ValueError, match="偶数"):
        calibration.compute_pbo_cscv(noise_arms[:2], max_blocks=9)
