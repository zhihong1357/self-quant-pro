"""Tests for G4 unified portfolio model, TSMOM sleeve, signal admission (B2), and CSCV PBO."""

from __future__ import annotations

import math
import random
import tomllib
from datetime import date, timedelta
from pathlib import Path

import pytest

from sqp.research import calibration, costs, gates, model

ROOT = Path(__file__).resolve().parents[1]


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

    for t in range(cut + 1):
        assert res_orig.weights_history[t] == res_mut.weights_history[t], f"lookahead at t={t}"
        assert res_orig.drawdown_cap_active[t] == res_mut.drawdown_cap_active[t]
    for t in range(cut):
        assert res_orig.gross_returns[t] == res_mut.gross_returns[t]
        assert res_orig.net_excess_returns[t] == res_mut.net_excess_returns[t]
        assert res_orig.turnovers[t] == res_mut.turnovers[t]


def test_combine_sleeves_s2_missing_rf_date_fails_closed_and_s7_funding_propagates():
    dates = _biz_dates(40)
    rets = tuple(0.001 for _ in range(40))
    funding = tuple(0.0002 for _ in range(40))
    sleeve = model.SleeveSeries(
        "u1_perp",
        "track_a",
        "return_driver",
        dates,
        rets,
        is_long_only=False,
        funding_returns=funding,
    )
    # S2: missing RF date MUST raise ValueError (never silently default to 0.0).
    incomplete_rf = {d: 0.0001 for d in dates[:-1]}
    with pytest.raises(ValueError, match="无风险利率序列缺少"):
        model.combine_sleeves([sleeve], risk_free_returns=incomplete_rf)

    # S7: funding_returns propagates cleanly into PeriodExecution.funding_return.
    res = model.combine_sleeves(
        [sleeve],
        config=model.UnifiedModelConfig(min_vol_periods=10, max_single_sleeve_weight=1.0),
    )
    assert any(ex.funding_return > 0.0 for ex in res.executions[12:])


def test_combine_sleeves_inverse_ewma_vol_and_small_capital_position_cap():
    rng = random.Random(101)
    n = 120
    dates = _biz_dates(n)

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

    res_small = model.combine_sleeves(sleeves, config=cfg, capital_usd=1_500.0)
    assert max(len(w) for w in res_small.weights_history) <= 5
    assert max(len(w) for w in res_small.weights_history[25:]) == 5

    res_large = model.combine_sleeves(sleeves, config=cfg, capital_usd=50_000.0)
    last_w = res_large.weights_history[-1]
    assert len(last_w) == 8
    assert last_w["s0"] > last_w["s1"]
    assert all(w <= cfg.max_single_sleeve_weight + 1e-12 for w in last_w.values())


def test_layer1_drawdown_halving_and_layer2_cusum_retirement():
    n = 140
    dates = _biz_dates(n)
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
        hard_drawdown_cap_sigma=1.0,
        hard_drawdown_risk_scale=0.50,
    )
    res = model.combine_sleeves(sleeves, config=cfg, capital_usd=100_000.0)

    assert res.sleeve_cusum_final_states["dying"] == "retired"
    assert res.weights_history[-1].get("dying", 0.0) == 0.0
    assert res.weights_history[-1].get("healthy", 0.0) > 0.0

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
            hard_drawdown_cap_sigma=1.0,
            hard_drawdown_risk_scale=0.50,
            no_trade_band_abs=0.0,
        ),
    )
    assert any(res_dd.drawdown_cap_active), "Layer 1 portfolio hard drawdown cap did not trigger"
    assert res_dd.drawdown_cap_active.index(True) > 31


def test_tsmom_b1_no_baked_rf_causality_and_capacity_handoff():
    """Model B B1 #2: TSMOM emits pure risky returns (0% baked RF); idle cash priced uniformly."""
    n = 360
    dates = _biz_dates(n)
    rf = [0.04 / 252.0] * n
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
    assert all(w == 0.0 for w in ts.weights[:40])
    assert ts.weights[150] > 0.2
    # Deep into bear regime (day 340), TSMOM exits to cash -> pure risky return is EXACTLY 0.0!
    assert ts.weights[340] == 0.0
    assert ts.idle_cash_weights[340] == 1.0
    assert ts.gross_returns[340] == 0.0

    # Causality check: mutate day 150 onward -> weights <= 150 & returns < 150 identical!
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

    # Small account ($3,000) under ibkr_cash earns ZERO interest on day 340's 100% idle cash!
    sleeve = ts.to_sleeve_series(sleeve_id="us_equity_tsmom")
    assert sleeve.internal_turnovers == ts.turnovers
    assert sleeve.internal_invested_weights == ts.weights
    rf_map = dict(zip(dates, rf, strict=True))
    comb_3k = model.combine_sleeves(
        [sleeve],
        config=model.UnifiedModelConfig(
            min_vol_periods=20, max_single_sleeve_weight=1.0, idle_cash_model="ibkr_cash"
        ),
        capital_usd=3_000.0,
        risk_free_returns=rf_map,
    )
    assert comb_3k.idle_cash_weights[340] == 1.0
    assert math.isclose(comb_3k.gross_returns[340], 0.0, abs_tol=1e-12)

    # Large account ($100,000) under ibkr_cash earns 0.90 * (4% - 0.5%) / 252 on day 340!
    comb_100k = model.combine_sleeves(
        [sleeve],
        config=model.UnifiedModelConfig(
            min_vol_periods=20, max_single_sleeve_weight=1.0, idle_cash_model="ibkr_cash"
        ),
        capital_usd=100_000.0,
        risk_free_returns=rf_map,
    )
    assert math.isclose(comb_100k.gross_returns[340], 0.90 * 0.035 / 252.0, rel_tol=1e-12)

    # End-to-end U2 suite: internal TSMOM turnover propagates cleanly to $1k vs $100k drag.
    suite = costs.build_u2_capacity_suite(
        comb_3k.executions,
        costs.EtfCostModel.ibkr_pro_tiered(),
        periods_per_year=252.0,
        capital_grid_usd=(1_000.0, 10_000.0, 100_000.0),
    )
    c_cash = suite.curves["ibkr_cash"]
    assert c_cash.points[0].avg_annual_turnover > 0.5
    assert c_cash.points[0].avg_annual_exec_cost_drag > c_cash.points[2].avg_annual_exec_cost_drag


def _make_stub_unified_result(
    dates: tuple[date, ...],
    skill_excess: list[float] | None,
    skill_stressed: list[float] | None,
    *,
    risk_free_sha256: str | None = None,
) -> model.UnifiedModelResult:
    n = len(dates)
    zeros = (0.0,) * n
    rf_sha = (
        model.hash_risk_free_series(dates, [0.04 / 252.0] * n)
        if risk_free_sha256 is None
        else risk_free_sha256
    )
    return model.UnifiedModelResult(
        dates=tuple(dates),
        gross_returns=zeros,
        net_total_returns=zeros,
        net_excess_returns=zeros,
        stressed_excess_returns=zeros,
        skill_total_returns=None if skill_excess is None else tuple(skill_excess),
        skill_excess_returns=None if skill_excess is None else tuple(skill_excess),
        skill_stressed_excess_returns=None if skill_stressed is None else tuple(skill_stressed),
        turnovers=zeros,
        idle_cash_weights=zeros,
        weights_history=tuple({} for _ in range(n)),
        drawdown_cap_active=(False,) * n,
        sleeve_cusum_final_states={},
        executions=(),
        evaluation=None,
        cagr=0.0,
        max_drawdown=0.0,
        annual_vol=0.0,
        run_settings=model.UnifiedRunSettings(
            config=model.UnifiedModelConfig(),
            one_way_cost_rate=0.0005,
            stressed_cost_multiplier=2.0,
            risk_free_sha256=rf_sha,
        ),
    )


def test_signal_admission_b2_frozen_allowlist_and_marginal_contribution():
    rng = random.Random(55)
    n = 252
    dates = _biz_dates(n)
    base = [0.0002 + rng.gauss(0.0, 0.008) for _ in range(n)]
    better = [b + 0.0010 for b in base]
    better_stressed = [r - 0.0001 for r in better]

    base_res = _make_stub_unified_result(dates, base, base)
    better_res = _make_stub_unified_result(dates, better, better_stressed)

    rd_spec = model.AdmissionSpec(
        hypothesis_id="H-0020",
        family="u2.trend-breadth",
        role="return_driver",
        mode="marginal_contribution",
        periods_per_year=252.0,
    )
    # B3: omitting UnifiedModelResult or passing non-UnifiedModelResult fails closed.
    with pytest.raises(ValueError, match="UnifiedModelResult"):
        model.evaluate_signal_admission(rd_spec, existing_family_roles={})
    with pytest.raises(ValueError, match="UnifiedModelResult"):
        model.evaluate_signal_admission(
            rd_spec,
            existing_family_roles={},
            baseline_result=base,  # type: ignore[arg-type]
            augmented_result=better_res,
        )

    res_pass = model.evaluate_signal_admission(
        rd_spec,
        existing_family_roles={},
        baseline_result=base_res,
        augmented_result=better_res,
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
        baseline_result=base_res,
        augmented_result=better_res,
        crisis_window_returns={"covid_2020": 0.08, "inflation_2022": 0.12},
    )
    assert res_launder.admitted is False
    assert "role_governance" in res_launder.failed_checks

    # Legitimate crisis_hedge passes; wrong crisis sign fails.
    base_with_crash = list(base)
    aug_hedged = list(base)
    for t in range(100, 120):
        base_with_crash[t] = -0.015
        aug_hedged[t] = -0.005
    crash_res = _make_stub_unified_result(dates, base_with_crash, base_with_crash)
    hedged_res = _make_stub_unified_result(dates, aug_hedged, [r + 0.0005 for r in aug_hedged])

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
        baseline_result=crash_res,
        augmented_result=hedged_res,
        crisis_window_returns={"covid_2020": 0.08, "inflation_2022": 0.12},
    )
    assert res_hedge.admitted is True

    res_hedge_wrong = model.evaluate_signal_admission(
        hedge_ok_spec,
        existing_family_roles={},
        baseline_result=crash_res,
        augmented_result=hedged_res,
        crisis_window_returns={"covid_2020": -0.04, "inflation_2022": 0.12},
    )
    assert res_hedge_wrong.admitted is False
    assert "crisis_predictions" in res_hedge_wrong.failed_checks

    # Model B Round-17 B2: precommitted_pool MUST bind to frozen config/protocol.toml allowlist!
    proto = tomllib.loads((ROOT / "config/protocol.toml").read_text(encoding="utf-8"))
    allowlist = model.parse_precommitted_allowlist(proto)
    assert allowlist == {"H-0009": ("0030", "T-0006")}

    h0009_spec = model.AdmissionSpec(
        hypothesis_id="H-0009",
        family="crypto.funding-carry",
        role="return_driver",
        mode="precommitted_pool",
        precommitted_decision_id="0030",
        frozen_trial_id="T-0006",
    )
    # Omitting allowlist MUST fail closed with ValueError.
    with pytest.raises(ValueError, match="precommitted_allowlist"):
        model.evaluate_signal_admission(
            h0009_spec,
            existing_family_roles={},
            exploration_net_positive=True,
            exploration_stressed_cost_positive=True,
            exploration_mechanism_consistent=True,
        )

    # Exact match (H-0009 + 0030 + T-0006) -> admitted_provisional_pool.
    res_pool = model.evaluate_signal_admission(
        h0009_spec,
        existing_family_roles={},
        precommitted_allowlist=allowlist,
        exploration_net_positive=True,
        exploration_stressed_cost_positive=True,
        exploration_mechanism_consistent=True,
    )
    assert res_pool.admitted is True
    assert res_pool.status == "admitted_provisional_pool"
    assert res_pool.evidence_level == "E1_provisional_pool"
    assert res_pool.forward_data_inspected is False

    # Wrong hypothesis ID, wrong decision ID, or wrong trial ID -> ALL rejected!
    for bad_spec in (
        model.AdmissionSpec(
            hypothesis_id="H-9999",
            family="crypto.funding-carry",
            role="return_driver",
            mode="precommitted_pool",
            precommitted_decision_id="0030",
            frozen_trial_id="T-0006",
        ),
        model.AdmissionSpec(
            hypothesis_id="H-0009",
            family="crypto.funding-carry",
            role="return_driver",
            mode="precommitted_pool",
            precommitted_decision_id="xyz",
            frozen_trial_id="T-0006",
        ),
        model.AdmissionSpec(
            hypothesis_id="H-0009",
            family="crypto.funding-carry",
            role="return_driver",
            mode="precommitted_pool",
            precommitted_decision_id="0030",
            frozen_trial_id="T-9999",
        ),
    ):
        res_bad = model.evaluate_signal_admission(
            bad_spec,
            existing_family_roles={},
            precommitted_allowlist=allowlist,
            exploration_net_positive=True,
            exploration_stressed_cost_positive=True,
            exploration_mechanism_consistent=True,
        )
        assert res_bad.admitted is False
        assert "precommitted_allowlist" in res_bad.failed_checks

    # Missing exploration stress pass still fails even when allowlist matches.
    res_pool_bad = model.evaluate_signal_admission(
        h0009_spec,
        existing_family_roles={},
        precommitted_allowlist=allowlist,
        exploration_net_positive=True,
        exploration_stressed_cost_positive=False,
        exploration_mechanism_consistent=True,
    )
    assert res_pool_bad.admitted is False
    assert "exploration_stressed_cost_positive" in res_pool_bad.failed_checks


def test_b3_cash_absorber_rejected_and_evaluation_invariant_and_tsmom_rf_identity():
    """Model B Round-18 B3: statistical testing is strictly separated from account idle cash."""
    rng = random.Random(20261204)
    n = 600
    dates = _biz_dates(n)
    rf_daily = 0.045 / 252.0
    rf = [rf_daily] * n
    rf_map = dict(zip(dates, rf, strict=True))

    # Profitable trending risky asset with bear segments -> TSMOM holds ~70%+ idle cash on average.
    asset_rets = [
        (0.0014 if (i % 240) < 100 else -0.0010) + rng.gauss(0.0, 0.011) for i in range(n)
    ]
    ts = model.tsmom_sleeve_returns(
        dates,
        asset_rets,
        risk_free_returns=rf,
        lookbacks_periods=(10, 20, 40),
        min_vol_periods=15,
        rebalance_every_n_periods=5,
    )

    # B3 #3 & #5c: TSMOM total_returns_idle_at_rf - rf == w * (r - rf) == risky_excess_returns!
    for t in range(n):
        expected_excess = ts.weights[t] * (asset_rets[t] - rf[t])
        assert math.isclose(ts.total_returns_idle_at_rf[t] - rf[t], expected_excess, abs_tol=1e-12)
        assert math.isclose(ts.risky_excess_returns[t], expected_excess, abs_tol=1e-12)

    base_sleeve = ts.to_sleeve_series(sleeve_id="tsmom_base", risk_budget=1.0)
    # Zero-skill "cash absorber": 100% invested, return = rf + zero-mean noise (zero excess edge).
    noise_raw = [rng.gauss(0.0, 0.004) for _ in range(n)]
    noise_mean = sum(noise_raw) / n
    absorber_rets = [rf_daily + (x - noise_mean) for x in noise_raw]
    absorber_sleeve = model.SleeveSeries(
        sleeve_id="zero_skill_cash_absorber",
        track="track_a",
        role="return_driver",
        dates=tuple(dates),
        returns=tuple(absorber_rets),
        risk_budget=1.0,
        is_long_only=True,
    )

    adm_spec = model.AdmissionSpec(
        hypothesis_id="H-0099",
        family="u2.cash-absorber",
        role="return_driver",
        mode="marginal_contribution",
        periods_per_year=252.0,
    )

    # B3 #5a: Cash absorber MUST be REJECTED identically at $3k, $10k, and $1M!
    admissions: dict[float, model.AdmissionResult] = {}
    base_results: dict[float, model.UnifiedModelResult] = {}
    for cap in (3_000.0, 10_000.0, 1_000_000.0):
        cfg = model.UnifiedModelConfig(
            min_vol_periods=20,
            max_single_sleeve_weight=0.50,
            idle_cash_model="ibkr_cash",
        )
        res_base = model.combine_sleeves(
            [base_sleeve], config=cfg, capital_usd=cap, risk_free_returns=rf_map
        )
        res_aug = model.combine_sleeves(
            [base_sleeve, absorber_sleeve], config=cfg, capital_usd=cap, risk_free_returns=rf_map
        )
        base_results[cap] = res_base
        admissions[cap] = model.evaluate_signal_admission(
            adm_spec,
            existing_family_roles={},
            baseline_result=res_base,
            augmented_result=res_aug,
        )
        assert admissions[cap].admitted is False

    # Confirm baseline actually had heavy idle cash (>60%) and account returns differed $3k vs $1M.
    avg_idle = sum(base_results[3_000.0].idle_cash_weights) / n
    assert avg_idle > 0.60
    assert sum(base_results[1_000_000.0].net_excess_returns) > sum(
        base_results[3_000.0].net_excess_returns
    )

    # Delta metrics are bit-for-bit identical across $3k, $10k, and $1M!
    for cap in (10_000.0, 1_000_000.0):
        assert admissions[cap].delta_sharpe_annual == admissions[3_000.0].delta_sharpe_annual
        assert admissions[cap].delta_t_stat_hac == admissions[3_000.0].delta_t_stat_hac
        assert admissions[cap].delta_max_drawdown == admissions[3_000.0].delta_max_drawdown

    # B3 #5b: UnifiedModelResult.evaluation & skill_excess_returns are bit-for-bit invariant
    # across ALL capitals ($3k..$1M) and ALL 5 idle_cash_model values!
    ref = base_results[3_000.0]
    assert ref.evaluation is not None
    for idle_mode in ("none", "risk_free", "ibkr_cash", "tbill_etf", "tbill_direct"):
        for cap in (3_000.0, 10_000.0, 100_000.0, 1_000_000.0):
            res = model.combine_sleeves(
                [base_sleeve],
                config=model.UnifiedModelConfig(
                    min_vol_periods=20,
                    max_single_sleeve_weight=0.50,
                    idle_cash_model=idle_mode,
                ),
                capital_usd=cap,
                risk_free_returns=rf_map,
            )
            assert res.skill_total_returns == ref.skill_total_returns
            assert res.skill_excess_returns == ref.skill_excess_returns
            assert res.skill_stressed_excess_returns == ref.skill_stressed_excess_returns
            assert res.evaluation == ref.evaluation


def test_b4_small_cap_invariance_p3_cash_absorber_and_s1_s2_s3_guards():
    """Model B Round-19 B4 (#1-#4) + S1a/b/c + S2 + S3a/b complete regression suite."""
    rng = random.Random(7)
    n = 600
    dates = _biz_dates(n)
    rf_daily = 0.04 / 252.0
    rf_list = [rf_daily] * n
    rf_map = dict(zip(dates, rf_list, strict=True))

    # --- B4 #1: 7 sleeves (> small_capital_max_positions=5) across 5 capitals x 5 idle models ---
    seven_sleeves = [
        model.SleeveSeries(
            sleeve_id=f"slot_{i}",
            track="track_s",
            role="return_driver",
            dates=dates,
            returns=tuple(0.08 / 252.0 + rng.gauss(0.0, 0.16 / math.sqrt(252.0)) for _ in range(n)),
            risk_budget=1.0,
        )
        for i in range(7)
    ]
    ref_7 = model.combine_sleeves(
        seven_sleeves,
        config=model.UnifiedModelConfig(min_vol_periods=20, idle_cash_model="risk_free"),
        capital_usd=10_000.0,
        risk_free_returns=rf_map,
    )
    assert ref_7.evaluation is not None
    # S3a: skill_total_returns - rf == skill_excess_returns at every single period.
    for t in range(n):
        assert math.isclose(
            ref_7.skill_total_returns[t] - rf_daily,
            ref_7.skill_excess_returns[t],
            abs_tol=1e-15,
        )

    for idle_mode in ("none", "risk_free", "ibkr_cash", "tbill_etf", "tbill_direct"):
        for cap in (1_000.0, 2_999.0, 3_000.0, 10_000.0, 1_000_000.0):
            res = model.combine_sleeves(
                seven_sleeves,
                config=model.UnifiedModelConfig(min_vol_periods=20, idle_cash_model=idle_mode),
                capital_usd=cap,
                risk_free_returns=rf_map,
            )
            assert res.skill_total_returns == ref_7.skill_total_returns
            assert res.skill_excess_returns == ref_7.skill_excess_returns
            assert res.skill_stressed_excess_returns == ref_7.skill_stressed_excess_returns
            assert res.evaluation == ref_7.evaluation
            # B4 #4: account-level weights_history at < $3,000 STILL enforces <= 5 active sleeves!
            if cap < 3_000.0:
                assert max(len(w) for w in res.weights_history) <= 5
                assert max(len(w) for w in res.weights_history[30:]) == 5

    # --- B4 #2 & #3: P3 adversarial test (4 good + zzz_weak + zero-skill aaa_/zzzz_ candidate) ---
    base_5 = [
        model.SleeveSeries(
            sleeve_id=f"good{i}",
            track="track_s",
            role="return_driver",
            dates=dates,
            returns=tuple(0.10 / 252.0 + rng.gauss(0.0, 0.16 / math.sqrt(252.0)) for _ in range(n)),
        )
        for i in range(4)
    ] + [
        model.SleeveSeries(
            sleeve_id="zzz_weak",
            track="track_s",
            role="return_driver",
            dates=dates,
            returns=tuple(
                -0.10 / 252.0 + rng.gauss(0.0, 0.16 / math.sqrt(252.0)) for _ in range(n)
            ),
        )
    ]
    noise_raw = [rng.gauss(0.0, 0.004) for _ in range(n)]
    noise_mean = sum(noise_raw) / n
    absorber_rets = tuple(rf_daily + (x - noise_mean) for x in noise_raw)

    cand_aaa = model.SleeveSeries(
        sleeve_id="aaa_cash_absorber",
        track="track_a",
        role="return_driver",
        dates=dates,
        returns=absorber_rets,
    )
    cand_zzzz = model.SleeveSeries(
        sleeve_id="zzzz_cash_absorber",
        track="track_a",
        role="return_driver",
        dates=dates,
        returns=absorber_rets,
    )
    adm_spec = model.AdmissionSpec(
        hypothesis_id="H-0098",
        family="u2.cash-absorber-p3",
        role="return_driver",
        mode="marginal_contribution",
        periods_per_year=252.0,
    )

    p3_results: dict[tuple[str, float], model.AdmissionResult] = {}
    for label, cand in (("aaa", cand_aaa), ("zzzz", cand_zzzz)):
        for cap in (2_999.0, 3_000.0, 10_000.0):
            cfg = model.UnifiedModelConfig(min_vol_periods=20, idle_cash_model="ibkr_cash")
            rb = model.combine_sleeves(
                base_5, config=cfg, capital_usd=cap, risk_free_returns=rf_map
            )
            ra = model.combine_sleeves(
                [*base_5, cand], config=cfg, capital_usd=cap, risk_free_returns=rf_map
            )
            if cap < 3_000.0:
                assert max(len(w) for w in ra.weights_history) <= 5
            adm = model.evaluate_signal_admission(
                adm_spec,
                existing_family_roles={},
                baseline_result=rb,
                augmented_result=ra,
            )
            assert adm.admitted is False
            p3_results[(label, cap)] = adm

    ref_p3 = p3_results[("aaa", 3_000.0)]
    for key, adm in p3_results.items():
        assert adm.delta_sharpe_annual == ref_p3.delta_sharpe_annual, f"mismatch on {key}"
        assert adm.delta_t_stat_hac == ref_p3.delta_t_stat_hac, f"mismatch on {key}"

    # --- S1b: internal_invested_weights[t] == 0 with returns[t] != 0 MUST raise ValueError ---
    with pytest.raises(ValueError, match="已投资权重为 0"):
        model.SleeveSeries(
            sleeve_id="bad_zero_inv",
            track="track_a",
            role="return_driver",
            dates=dates,
            returns=absorber_rets,
            internal_invested_weights=(0.0,) * n,
        )

    # Hand-building TSMOM sleeve with total_returns_idle_at_rf (warmup w=0 has r=rf!=0) -> fails!
    ts_s1 = model.tsmom_sleeve_returns(
        dates,
        [0.001 + rng.gauss(0.0, 0.01) for _ in range(n)],
        risk_free_returns=rf_list,
        lookbacks_periods=(10, 20, 40),
        min_vol_periods=15,
    )
    assert ts_s1.total_returns_idle_at_rf is not None
    with pytest.raises(ValueError, match="已投资权重为 0"):
        model.SleeveSeries(
            sleeve_id="bad_tsmom_double_rf",
            track="track_s",
            role="return_driver",
            dates=dates,
            returns=ts_s1.total_returns_idle_at_rf,
            internal_invested_weights=ts_s1.weights,
        )

    # --- S1c: P4 is_long_only=False cash absorber MUST be rejected unless allowlisted ---
    proto = tomllib.loads((ROOT / "config/protocol.toml").read_text(encoding="utf-8"))
    sf_allowlist = model.parse_self_financing_families(proto)
    assert sf_allowlist == frozenset()

    cand_non_long = model.SleeveSeries(
        sleeve_id="sneaky_non_long_absorber",
        track="track_a",
        role="return_driver",
        dates=dates,
        returns=absorber_rets,
        is_long_only=False,
    )
    ts_base = ts_s1.to_sleeve_series(sleeve_id="tsmom_only")
    cfg_10k = model.UnifiedModelConfig(min_vol_periods=20, idle_cash_model="ibkr_cash")
    rb_ts = model.combine_sleeves(
        [ts_base], config=cfg_10k, capital_usd=10_000.0, risk_free_returns=rf_map
    )
    ra_ts = model.combine_sleeves(
        [ts_base, cand_non_long], config=cfg_10k, capital_usd=10_000.0, risk_free_returns=rf_map
    )
    adm_p4 = model.evaluate_signal_admission(
        adm_spec,
        existing_family_roles={},
        self_financing_allowlist=sf_allowlist,
        baseline_result=rb_ts,
        augmented_result=ra_ts,
    )
    assert adm_p4.admitted is False
    assert "self_financing_allowlist" in adm_p4.failed_checks

    # --- S2: P6 mismatched cost rate or RF series between baseline and augmented -> ValueError ---
    rb_20bps = model.combine_sleeves(
        [ts_base],
        config=cfg_10k,
        capital_usd=10_000.0,
        risk_free_returns=rf_map,
        one_way_cost_rate=0.0020,
    )
    ra_0bps = model.combine_sleeves(
        [ts_base, cand_aaa],
        config=cfg_10k,
        capital_usd=10_000.0,
        risk_free_returns=rf_map,
        one_way_cost_rate=0.0,
    )
    with pytest.raises(ValueError, match="不一致"):
        model.evaluate_signal_admission(
            adm_spec,
            existing_family_roles={},
            baseline_result=rb_20bps,
            augmented_result=ra_0bps,
        )

    # --- S3b: tsmom_sleeve_returns without risk_free_returns sets total_returns_idle_at_rf=None ---
    ts_no_rf = model.tsmom_sleeve_returns(
        dates,
        [0.001 + rng.gauss(0.0, 0.01) for _ in range(n)],
        risk_free_returns=None,
        lookbacks_periods=(10, 20, 40),
        min_vol_periods=15,
    )
    assert ts_no_rf.total_returns_idle_at_rf is None
    assert ts_no_rf.risk_free_sha256 == "none"


def test_r1_r2_r3_baseline_fingerprint_rf_fail_closed_and_weight_bound():
    """Model B Round-20 R1 (P7), R2 (#1 & #2), and R3 cheap weight bound regression suite."""
    rng = random.Random(20261205)
    n = 300
    dates = _biz_dates(n)
    rf_daily = 0.04 / 252.0
    rf_list = [rf_daily] * n
    rf_map = dict(zip(dates, rf_list, strict=True))

    base_5 = [
        model.SleeveSeries(
            sleeve_id=f"good{i}",
            track="track_s",
            role="return_driver",
            dates=dates,
            returns=tuple(0.10 / 252.0 + rng.gauss(0.0, 0.16 / math.sqrt(252.0)) for _ in range(n)),
        )
        for i in range(4)
    ] + [
        model.SleeveSeries(
            sleeve_id="zzz_weak",
            track="track_s",
            role="return_driver",
            dates=dates,
            returns=tuple(
                -0.10 / 252.0 + rng.gauss(0.0, 0.16 / math.sqrt(252.0)) for _ in range(n)
            ),
            risk_budget=1.0,
        )
    ]
    cand = model.SleeveSeries(
        sleeve_id="aaa_cash_absorber",
        track="track_a",
        role="return_driver",
        dates=dates,
        returns=tuple(rf_daily + rng.gauss(0.0, 0.004) for _ in range(n)),
    )
    cfg = model.UnifiedModelConfig(min_vol_periods=20, idle_cash_model="ibkr_cash")
    spec = model.AdmissionSpec(
        hypothesis_id="H-0097",
        family="u2.r1-test",
        role="return_driver",
        mode="marginal_contribution",
        periods_per_year=252.0,
    )

    rb = model.combine_sleeves(base_5, config=cfg, capital_usd=10_000.0, risk_free_returns=rf_map)

    # R1 P7a: altering baseline `zzz_weak` risk_budget from 1.0 -> 1e-6 MUST raise ValueError!
    weak_tampered = model.SleeveSeries(
        sleeve_id="zzz_weak",
        track="track_s",
        role="return_driver",
        dates=dates,
        returns=base_5[-1].returns,
        risk_budget=1e-6,
    )
    ra_tampered_budget = model.combine_sleeves(
        [*base_5[:-1], weak_tampered, cand],
        config=cfg,
        capital_usd=10_000.0,
        risk_free_returns=rf_map,
    )
    with pytest.raises(ValueError, match="内容或参数已变更"):
        model.evaluate_signal_admission(
            spec,
            existing_family_roles={},
            baseline_result=rb,
            augmented_result=ra_tampered_budget,
        )

    # R1 P7b: revising a single baseline return by 1e-9 (e.g. data snapshot drift) -> ValueError!
    rev_rets = list(base_5[0].returns)
    rev_rets[10] += 1e-9
    good0_revised = model.SleeveSeries(
        sleeve_id="good0",
        track="track_s",
        role="return_driver",
        dates=dates,
        returns=tuple(rev_rets),
    )
    ra_revised = model.combine_sleeves(
        [good0_revised, *base_5[1:], cand],
        config=cfg,
        capital_usd=10_000.0,
        risk_free_returns=rf_map,
    )
    with pytest.raises(ValueError, match="内容或参数已变更"):
        model.evaluate_signal_admission(
            spec,
            existing_family_roles={},
            baseline_result=rb,
            augmented_result=ra_revised,
        )

    # R1 P7c: dropping a baseline sleeve (`zzz_weak`) in augmented -> ValueError!
    ra_dropped = model.combine_sleeves(
        [*base_5[:-1], cand],
        config=cfg,
        capital_usd=10_000.0,
        risk_free_returns=rf_map,
    )
    with pytest.raises(ValueError, match="缺少基线原有槽位"):
        model.evaluate_signal_admission(
            spec,
            existing_family_roles={},
            baseline_result=rb,
            augmented_result=ra_dropped,
        )

    # R1 normal case: exact same baseline sleeves + new candidate -> runs cleanly!
    ra_honest = model.combine_sleeves(
        [*base_5, cand],
        config=cfg,
        capital_usd=10_000.0,
        risk_free_returns=rf_map,
    )
    adm_honest = model.evaluate_signal_admission(
        spec,
        existing_family_roles={},
        baseline_result=rb,
        augmented_result=ra_honest,
    )
    assert adm_honest.admitted is False

    # R2 #1 + R4: omitting risk_free_returns fails closed for ALL skill_* & evaluation.
    for cap in (2_000.0, 10_000.0):
        res_no_rf = model.combine_sleeves(
            base_5, config=cfg, capital_usd=cap, risk_free_returns=None
        )
        assert res_no_rf.skill_total_returns is None
        assert res_no_rf.skill_excess_returns is None
        assert res_no_rf.skill_stressed_excess_returns is None
        assert res_no_rf.evaluation is None
        assert res_no_rf.run_settings is not None
        assert res_no_rf.run_settings.risk_free_sha256 == "none"

    # R2 #2: TSMOM and UnifiedModel produce identical canonical risk_free_sha256 for the same RF.
    ts = model.tsmom_sleeve_returns(
        dates,
        list(base_5[0].returns),
        risk_free_returns=rf_list,
        lookbacks_periods=(10, 20, 40),
        min_vol_periods=15,
    )
    expected_rf_sha = model.hash_risk_free_series(dates, rf_list)
    assert ts.risk_free_sha256 == expected_rf_sha
    assert rb.run_settings is not None
    assert rb.run_settings.risk_free_sha256 == expected_rf_sha

    # R3: tiny fake internal_invested_weights (1e-9 or 1e-6) with cash-absorber returns -> blocked!
    for eps_w in (1e-9, 1e-6):
        with pytest.raises(ValueError, match="超过已投资权重"):
            model.SleeveSeries(
                sleeve_id="tiny_weight_bypass",
                track="track_a",
                role="return_driver",
                dates=dates,
                returns=cand.returns,
                internal_invested_weights=(eps_w,) * n,
            )


def test_r4_admission_and_evaluation_require_risk_free_series():
    """Model B Round-21 R4 (Decision 0045): omitting RF MUST fail closed for admission & evaluation.

    Reproduces Model B's `/tmp/r21/r4.py` probe: profitable TSMOM baseline + zero-skill T-bill-like
    cash absorber (`rf + 0.05%` daily noise). Previously omitting `risk_free_returns` defaulted RF
    to 0% and ADMITTED the cash absorber; under R4 it raises ValueError and `evaluation is None`.
    """
    rng = random.Random(20261207)
    n = 600
    dates = _biz_dates(n)
    rf_daily = 0.045 / 252.0
    rf_list = [rf_daily] * n
    rf_map = dict(zip(dates, rf_list, strict=True))

    asset_rets = [
        (0.0014 if (i % 240) < 100 else -0.0010) + rng.gauss(0.0, 0.011) for i in range(n)
    ]
    ts = model.tsmom_sleeve_returns(
        dates,
        asset_rets,
        risk_free_returns=rf_list,
        lookbacks_periods=(10, 20, 40),
        min_vol_periods=15,
        rebalance_every_n_periods=5,
    )
    base_sleeve = ts.to_sleeve_series(sleeve_id="tsmom_base", risk_budget=1.0)
    noise_raw = [rng.gauss(0.0, 0.0005) for _ in range(n)]
    noise_mean = sum(noise_raw) / n
    absorber_sleeve = model.SleeveSeries(
        sleeve_id="tbill_cash_absorber",
        track="track_a",
        role="return_driver",
        dates=dates,
        returns=tuple(rf_daily + (x - noise_mean) for x in noise_raw),
        risk_budget=1.0,
        is_long_only=True,
    )
    spec = model.AdmissionSpec(
        hypothesis_id="H-0096",
        family="u2.r4-probe",
        role="return_driver",
        mode="marginal_contribution",
        periods_per_year=252.0,
    )
    cfg = model.UnifiedModelConfig(
        min_vol_periods=20,
        max_single_sleeve_weight=0.50,
        idle_cash_model="ibkr_cash",
    )

    # 1) Omitting RF (`risk_free_returns=None`) -> evaluation & skill_* None, admission raises!
    for cap in (2_000.0, 3_000.0, 1_000_000.0):
        rb_no_rf = model.combine_sleeves([base_sleeve], config=cfg, capital_usd=cap)
        ra_no_rf = model.combine_sleeves(
            [base_sleeve, absorber_sleeve], config=cfg, capital_usd=cap
        )
        assert rb_no_rf.evaluation is None
        assert rb_no_rf.skill_total_returns is None
        assert rb_no_rf.skill_excess_returns is None
        assert rb_no_rf.skill_stressed_excess_returns is None
        assert ra_no_rf.evaluation is None
        with pytest.raises(ValueError, match="无风险利率"):
            model.evaluate_signal_admission(
                spec,
                existing_family_roles={},
                baseline_result=rb_no_rf,
                augmented_result=ra_no_rf,
            )

    # 2) Passing frozen RF -> evaluation populated & absorber rejected identically across caps!
    deltas: list[tuple[float | None, float | None]] = []
    for cap in (2_000.0, 3_000.0, 1_000_000.0):
        rb_rf = model.combine_sleeves(
            [base_sleeve], config=cfg, capital_usd=cap, risk_free_returns=rf_map
        )
        ra_rf = model.combine_sleeves(
            [base_sleeve, absorber_sleeve], config=cfg, capital_usd=cap, risk_free_returns=rf_map
        )
        assert rb_rf.evaluation is not None
        assert rb_rf.skill_total_returns is not None
        assert rb_rf.skill_excess_returns is not None
        adm = model.evaluate_signal_admission(
            spec,
            existing_family_roles={},
            baseline_result=rb_rf,
            augmented_result=ra_rf,
        )
        assert adm.admitted is False
        deltas.append((adm.delta_sharpe_annual, adm.delta_t_stat_hac))
    assert deltas[0] == deltas[1] == deltas[2]

    # 3) Forged stubs with risk_free_sha256="none" / bad hex OR skill_excess_returns=None -> fail!
    dummy = [0.001] * n
    for bad_sha in ("none", "", "not-a-sha256"):
        stub_b = _make_stub_unified_result(dates, dummy, dummy, risk_free_sha256=bad_sha)
        stub_a = _make_stub_unified_result(dates, dummy, dummy, risk_free_sha256=bad_sha)
        with pytest.raises(ValueError, match="无风险利率"):
            model.evaluate_signal_admission(
                spec, existing_family_roles={}, baseline_result=stub_b, augmented_result=stub_a
            )
    stub_none_b = _make_stub_unified_result(dates, None, None)
    stub_none_a = _make_stub_unified_result(dates, None, None)
    with pytest.raises(ValueError, match="缺少统计口径"):
        model.evaluate_signal_admission(
            spec,
            existing_family_roles={},
            baseline_result=stub_none_b,
            augmented_result=stub_none_a,
        )


def test_compute_pbo_cscv_noise_vs_true_edge_and_duplicate_attack():
    rng = random.Random(2026)
    n = 160

    noise_arms = [[rng.gauss(0.0, 0.01) for _ in range(n)] for _ in range(8)]
    pbo_noise = calibration.compute_pbo_cscv(noise_arms, max_blocks=12)
    assert pbo_noise.num_blocks == 12
    assert pbo_noise.num_splits == math.comb(12, 6)
    assert pbo_noise.pbo > 0.30

    strong_arm = [0.005 + rng.gauss(0.0, 0.008) for _ in range(n)]
    pbo_strong = calibration.compute_pbo_cscv([strong_arm, *noise_arms[:7]], max_blocks=12)
    assert pbo_strong.pbo < 0.05
    assert pbo_strong.median_oos_sharpe_of_is_winner > 0.2

    dup = [strong_arm, list(strong_arm), list(strong_arm)]
    pbo_dup = calibration.compute_pbo_cscv(dup, max_blocks=8)
    assert math.isclose(pbo_dup.pbo, 1.0, abs_tol=1e-12)

    with pytest.raises(ValueError, match="至少需要 2 条"):
        calibration.compute_pbo_cscv([strong_arm])
    with pytest.raises(ValueError, match="偶数"):
        calibration.compute_pbo_cscv(noise_arms[:2], max_blocks=9)


# --- Stage 0 (Decision 0060): Bug #1, Bug #2, correlation budgeting, stepped DD tiers ---


def _calendar_dates(n: int, start: date = date(2021, 1, 1)) -> tuple[date, ...]:
    return tuple(start + timedelta(days=i) for i in range(n))


def test_stage0_bug1_vol_targeting_eliminates_feedback_overshoot():
    """Bug #1 fix: realized portfolio vol converges to target_annual_vol, not sqrt(target*raw)."""
    rng = random.Random(20261230)
    n = 1000
    dates = _biz_dates(n)
    raw_ann_vol = 0.24
    raw_daily_sd = raw_ann_vol / math.sqrt(252.0)
    rets = tuple(rng.gauss(0.0, raw_daily_sd) for _ in range(n))
    sleeve = model.SleeveSeries("high_vol", "track_a", "return_driver", dates, rets)

    cfg = model.UnifiedModelConfig(
        periods_per_year=252.0,
        ewma_vol_half_life=20.0,
        min_vol_periods=20,
        target_annual_vol=0.12,
        max_gross_leverage=1.0,
        max_single_sleeve_weight=1.0,
        no_trade_band_abs=0.0,
        hard_drawdown_cap_sigma=10.0,
    )
    res = model.combine_sleeves([sleeve], config=cfg, capital_usd=50_000.0)

    # Post-warmup realized vol must land near 12.0%, NOT the old buggy fixed point ~16.97%!
    post = res.gross_returns[60:]
    _, _, realized_vol = costs.compute_cagr_and_max_drawdown(post, periods_per_year=252.0)
    assert 0.110 <= realized_vol <= 0.130, f"expected ~12% vol, got {realized_vol:.4f}"
    avg_w = sum(w.get("high_vol", 0.0) for w in res.weights_history[60:]) / len(post)
    assert 0.45 <= avg_w <= 0.56

    # Multi-sleeve leveraged target (4 orthogonal 24%-vol sleeves -> unit vol ~12%, scale ~1.5x).
    sleeves_4 = [
        model.SleeveSeries(
            f"orth_{i}",
            "track_a",
            "return_driver",
            dates,
            tuple(rng.gauss(0.0, raw_daily_sd) for _ in range(n)),
        )
        for i in range(4)
    ]
    cfg_lev = model.UnifiedModelConfig(
        periods_per_year=252.0,
        ewma_vol_half_life=20.0,
        min_vol_periods=20,
        target_annual_vol=0.18,
        max_gross_leverage=2.0,
        max_single_sleeve_weight=0.50,
        no_trade_band_abs=0.0,
        hard_drawdown_cap_sigma=10.0,
    )
    res_4 = model.combine_sleeves(sleeves_4, config=cfg_lev, capital_usd=50_000.0)
    _, _, vol_4 = costs.compute_cagr_and_max_drawdown(
        res_4.gross_returns[60:], periods_per_year=252.0
    )
    assert 0.165 <= vol_4 <= 0.195, f"expected ~18% vol, got {vol_4:.4f}"


def test_stage0_bug2_cross_calendar_weekend_hold_delisting_and_causality():
    """Bug #2 fix: 365d crypto + 252d NYSE holds U2 across closures with zero weekend trades."""
    from sqp.research import calendar

    rng = random.Random(20261231)
    cal_dates = _calendar_dates(220, start=date(2022, 1, 1))
    nyse_dates = tuple(d for d in cal_dates if calendar.is_trading_day("nyse_trading_days", d))
    rf_map = {d: 0.04 / 365.0 for d in cal_dates}

    u1_rets = tuple(0.0005 + rng.gauss(0.0, 0.008) for _ in cal_dates)
    u2_rets = tuple(0.0004 + rng.gauss(0.0, 0.008) for _ in nyse_dates)

    u1 = model.SleeveSeries(
        "u1_crypto",
        "track_a",
        "return_driver",
        cal_dates,
        u1_rets,
        is_long_only=False,
        calendar_id="crypto_utc_daily",
        cost_model_key="u1_crypto",
    )
    u2 = model.SleeveSeries(
        "u2_ucits",
        "track_s",
        "return_driver",
        nyse_dates,
        u2_rets,
        is_long_only=True,
        dividend_yield_annual=0.015,
        calendar_id="nyse_trading_days",
        cost_model_key="u2_ucits",
    )
    cfg = model.UnifiedModelConfig(
        periods_per_year=365.0,
        min_vol_periods=20,
        max_single_sleeve_weight=0.60,
        no_trade_band_abs=0.04,
        rebalance_every_n_periods=1,
    )
    res = model.combine_sleeves(
        [u1, u2], config=cfg, capital_usd=50_000.0, risk_free_returns=rf_map
    )

    closed_days_checked = 0
    for dt, w_map, ex in zip(res.dates, res.weights_history, res.executions, strict=True):
        if dt < date(2022, 2, 15):
            continue
        if not calendar.is_trading_day("nyse_trading_days", dt):
            closed_days_checked += 1
            # U2 stays held over weekends/NYSE holidays (NOT liquidated to 0!).
            assert w_map.get("u2_ucits", 0.0) > 0.15, f"U2 wrongly dropped on {dt}"
            # Zero trade legs emitted for market-closed U2.
            assert all(leg.cost_model_key != "u2_ucits" for leg in ex.legs)
            # U2 capital stays invested (NOT counted as fake idle cash!).
            assert math.isclose(ex.invested_weight, w_map["u2_ucits"], abs_tol=1e-12)
            assert math.isclose(ex.idle_cash_weight, 1.0 - w_map["u2_ucits"], abs_tol=1e-12)
    assert (
        closed_days_checked >= 45
    )  # weekends + Presidents' Day + Good Friday + Memorial Day + Jul 4

    ann_turnover = (sum(res.turnovers[45:]) / len(res.turnovers[45:])) * 365.0
    assert ann_turnover < 5.0, f"phantom weekend turnover not eliminated: {ann_turnover:.2f}x/yr"

    # Genuine delisting on an open NYSE trading day STILL force-exits U2 to 0.0!
    delist_cut_idx = 60
    u2_delisted = model.SleeveSeries(
        "u2_ucits",
        "track_s",
        "return_driver",
        nyse_dates[:delist_cut_idx],
        u2_rets[:delist_cut_idx],
        is_long_only=True,
        calendar_id="nyse_trading_days",
        cost_model_key="u2_ucits",
    )
    delist_day = nyse_dates[delist_cut_idx]
    res_delist = model.combine_sleeves(
        [u1, u2_delisted], config=cfg, capital_usd=50_000.0, risk_free_returns=rf_map
    )
    delist_pos = res_delist.dates.index(delist_day)
    assert res_delist.weights_history[delist_pos - 1].get("u2_ucits", 0.0) > 0.10
    assert res_delist.weights_history[delist_pos].get("u2_ucits", 0.0) == 0.0

    # Strict causality under mixed calendars: mutating/truncating future data after `cut` leaves
    # weights[<= cut] and returns[< cut] bit-for-bit identical!
    cut_day = date(2022, 5, 14)  # Saturday (tests causality right on a market closure!)
    cut_pos = res.dates.index(cut_day)
    u1_mut_rets = list(u1_rets)
    for i, d in enumerate(cal_dates):
        if d >= cut_day:
            u1_mut_rets[i] = -0.25 if i % 2 == 0 else 0.30
    u2_trunc_dates = tuple(d for d in nyse_dates if d < cut_day)
    u2_trunc_rets = u2_rets[: len(u2_trunc_dates)]
    res_mut = model.combine_sleeves(
        [
            model.SleeveSeries(
                "u1_crypto",
                "track_a",
                "return_driver",
                cal_dates,
                tuple(u1_mut_rets),
                is_long_only=False,
                calendar_id="crypto_utc_daily",
                cost_model_key="u1_crypto",
            ),
            model.SleeveSeries(
                "u2_ucits",
                "track_s",
                "return_driver",
                u2_trunc_dates,
                u2_trunc_rets,
                is_long_only=True,
                dividend_yield_annual=0.015,
                calendar_id="nyse_trading_days",
                cost_model_key="u2_ucits",
            ),
        ],
        config=cfg,
        capital_usd=50_000.0,
        risk_free_returns=rf_map,
    )
    for t in range(cut_pos + 1):
        assert res.weights_history[t] == res_mut.weights_history[t], f"lookahead at t={t}"
    for t in range(cut_pos):
        assert res.gross_returns[t] == res_mut.gross_returns[t]
        assert res.skill_excess_returns[t] == res_mut.skill_excess_returns[t]


def test_stage0_corr_penalized_inverse_vol_clone_invariance_and_causality():
    """Correlation-penalized sizing neutralizes duplicate sleeves and preserves causality."""
    rng = random.Random(20270101)
    n = 260
    dates = _biz_dates(n)
    rf_map = {d: 0.04 / 252.0 for d in dates}
    sd = 0.16 / math.sqrt(252.0)

    r_orth = [0.0003 + rng.gauss(0.0, sd) for _ in range(n)]
    r_base = [0.0003 + rng.gauss(0.0, sd) for _ in range(n)]
    # Near-clone of r_base (rho ~= 0.99) + negatively correlated crisis hedge (rho ~= -0.90).
    r_clone = [x + rng.gauss(0.0, sd * 0.05) for x in r_base]
    r_hedge = [-x + rng.gauss(0.0, sd * 0.20) for x in r_orth]

    sleeves = [
        model.SleeveSeries("orth_a", "track_a", "return_driver", dates, tuple(r_orth)),
        model.SleeveSeries("dup_b1", "track_a", "return_driver", dates, tuple(r_base)),
        model.SleeveSeries("dup_b2", "track_a", "return_driver", dates, tuple(r_clone)),
    ]
    cfg_plain = model.UnifiedModelConfig(
        min_vol_periods=20,
        max_single_sleeve_weight=0.80,
        no_trade_band_abs=0.0,
        risk_budgeting_method="inverse_ewma_vol",
    )
    cfg_corr = model.UnifiedModelConfig(
        min_vol_periods=20,
        max_single_sleeve_weight=0.80,
        no_trade_band_abs=0.0,
        risk_budgeting_method="corr_penalized_inverse_vol",
        ewma_corr_half_life=30.0,
        min_corr_periods=20,
    )
    res_plain = model.combine_sleeves(
        sleeves, config=cfg_plain, capital_usd=50_000.0, risk_free_returns=rf_map
    )
    res_corr = model.combine_sleeves(
        sleeves, config=cfg_corr, capital_usd=50_000.0, risk_free_returns=rf_map
    )

    w_p = res_plain.weights_history[-1]
    w_c = res_corr.weights_history[-1]
    share_orth_plain = w_p["orth_a"] / sum(w_p.values())
    share_orth_corr = w_c["orth_a"] / sum(w_c.values())
    share_dups_corr = (w_c["dup_b1"] + w_c["dup_b2"]) / sum(w_c.values())
    # Plain inverse-vol gives orth_a ~33%, dups ~67%; corr-penalized restores ~50% vs ~50%!
    assert share_orth_plain < 0.40
    assert abs(share_orth_corr - 0.50) < 0.06
    assert abs(share_dups_corr - 0.50) < 0.06

    # Negatively correlated hedge is NEVER penalized by positive-correlation crowding.
    res_hedge = model.combine_sleeves(
        [
            model.SleeveSeries("orth_a", "track_a", "return_driver", dates, tuple(r_orth)),
            model.SleeveSeries("neg_hedge", "track_a", "crisis_hedge", dates, tuple(r_hedge)),
        ],
        config=cfg_corr,
        capital_usd=50_000.0,
        risk_free_returns=rf_map,
    )
    w_h = res_hedge.weights_history[-1]
    assert w_h["neg_hedge"] > 0.35 * sum(w_h.values())

    # Strict causality: mutating future returns at >= cut leaves weights[<= cut] identical!
    cut = 140
    r_mut = list(r_base)
    for t in range(cut, n):
        r_mut[t] = -0.20 if t % 2 == 0 else 0.25
    res_mut = model.combine_sleeves(
        [
            sleeves[0],
            model.SleeveSeries("dup_b1", "track_a", "return_driver", dates, tuple(r_mut)),
            sleeves[2],
        ],
        config=cfg_corr,
        capital_usd=50_000.0,
        risk_free_returns=rf_map,
    )
    for t in range(cut + 1):
        assert res_corr.weights_history[t] == res_mut.weights_history[t]

    # Capital invariance (B4) and S2 skill_basis_key rejection across budgeting methods.
    res_corr_small = model.combine_sleeves(
        sleeves, config=cfg_corr, capital_usd=1_500.0, risk_free_returns=rf_map
    )
    assert res_corr_small.skill_excess_returns == res_corr.skill_excess_returns
    assert res_corr_small.evaluation == res_corr.evaluation
    with pytest.raises(ValueError, match="不一致"):
        model.evaluate_signal_admission(
            model.AdmissionSpec(
                "H-0091", "u1.corr-check", "return_driver", "marginal_contribution"
            ),
            existing_family_roles={},
            baseline_result=res_plain,
            augmented_result=res_corr,
        )


def test_stage0_stepped_drawdown_tiers_band_bypass_recovery_and_weekend_reopen():
    """Stepped drawdown_tiers escalate strictly causally, bypass bands, and reset at new peak."""
    from sqp.research import calendar

    # Validation fails closed on malformed tiers.
    for bad_tiers in (
        ((0.20, 0.70), (0.15, 0.40)),  # non-ascending thresholds
        ((0.15, 0.50), (0.22, 0.60)),  # non-descending scales
        ((0.0, 0.70),),  # zero threshold
        ((0.15, 1.0),),  # scale >= 1.0
        ((1.0, 0.50),),  # threshold >= 1.0
    ):
        with pytest.raises(ValueError):
            model.UnifiedModelConfig(drawdown_tiers=bad_tiers)

    n = 150
    dates = _biz_dates(n)
    # Warmup 25 days flat-ish low vol so weight is ~1.0, then lose ~17% (tier 1 -> 0.70x),
    # then lose further past 22% (tier 2 -> 0.40x), then rally back to a new equity peak.
    rets: list[float] = []
    for i in range(n):
        if i < 25:
            rets.append(0.002 if i % 2 == 0 else -0.001)
        elif i < 36:
            rets.append(-0.017)  # ~17% drop -> trips 15% tier
        elif i < 46:
            rets.append(-0.016)  # deeper past 22% -> trips 22% tier
        elif i < 55:
            rets.append(0.005)  # partial bounce, still below peak -> stays ratcheted
        else:
            rets.append(0.008)  # full recovery past peak -> resets to 1.0x

    sleeve = model.SleeveSeries("s", "track_s", "return_driver", dates, tuple(rets))
    cfg = model.UnifiedModelConfig(
        min_vol_periods=20,
        target_annual_vol=0.25,
        max_gross_leverage=1.0,
        max_single_sleeve_weight=1.0,
        no_trade_band_abs=0.05,
        rebalance_every_n_periods=5,
        drawdown_tiers=((0.15, 0.70), (0.22, 0.40)),
    )
    res = model.combine_sleeves([sleeve], config=cfg, capital_usd=50_000.0)
    assert any(res.drawdown_cap_active), "stepped drawdown tiers never activated"
    first_active = res.drawdown_cap_active.index(True)
    # Tier 1 triggered immediately, cutting weight despite no_trade_band_abs=0.05 & 5-day cadence!
    assert (
        res.weights_history[first_active]["s"] < res.weights_history[first_active - 1]["s"] * 0.80
    )
    # Tier 2 cuts even deeper than Tier 1!
    min_w_during_dd = min(w["s"] for w in res.weights_history[first_active:60])
    assert min_w_during_dd < res.weights_history[first_active]["s"] * 0.75
    # After full equity recovery, drawdown_cap_active resets to False!
    assert res.drawdown_cap_active[-1] is False

    # Weekend crypto crash triggers tier while NYSE is closed -> NYSE immediately cuts on Monday!
    cal_dates = _calendar_dates(90, start=date(2022, 1, 1))
    nyse_dates = tuple(d for d in cal_dates if calendar.is_trading_day("nyse_trading_days", d))
    # Pick a Saturday strictly after t=40 (so U2 has >20 NYSE days and entered at t=40) where
    # Monday is NOT a cadence day (mon_idx % 10 != 0).
    sat_idx = next(
        i for i, d in enumerate(cal_dates) if i >= 41 and d.weekday() == 5 and (i + 2) % 10 != 0
    )
    u1_rets = [0.001 if i % 2 == 0 else -0.0005 for i in range(len(cal_dates))]
    u1_rets[sat_idx] = -0.35  # Saturday crash trips 10% tier on Sunday!
    u2_rets = [0.001 if i % 2 == 0 else -0.0005 for i in range(len(nyse_dates))]

    res_wknd = model.combine_sleeves(
        [
            model.SleeveSeries(
                "u1",
                "track_a",
                "return_driver",
                cal_dates,
                tuple(u1_rets),
                is_long_only=False,
                calendar_id="crypto_utc_daily",
                cost_model_key="u1",
            ),
            model.SleeveSeries(
                "u2",
                "track_s",
                "return_driver",
                nyse_dates,
                tuple(u2_rets),
                is_long_only=True,
                calendar_id="nyse_trading_days",
                cost_model_key="u2",
            ),
        ],
        config=model.UnifiedModelConfig(
            periods_per_year=365.0,
            min_vol_periods=20,
            target_annual_vol=0.20,
            max_single_sleeve_weight=0.60,
            no_trade_band_abs=0.04,
            rebalance_every_n_periods=10,  # Monday is off-cadence
            drawdown_tiers=((0.10, 0.50),),
        ),
        capital_usd=50_000.0,
    )
    sun_idx = sat_idx + 1
    mon_idx = next(
        i
        for i in range(sun_idx + 1, len(cal_dates))
        if calendar.is_trading_day("nyse_trading_days", cal_dates[i])
    )
    assert mon_idx % 10 != 0
    assert res_wknd.drawdown_cap_active[sun_idx] is True
    assert res_wknd.weights_history[sun_idx]["u2"] > 0.20
    # Zero U2 trade legs on Sunday while NYSE is closed, then immediate cut on off-cadence Monday!
    assert all(leg.cost_model_key != "u2" for leg in res_wknd.executions[sun_idx].legs)
    assert any(leg.cost_model_key == "u2" for leg in res_wknd.executions[mon_idx].legs)
    assert res_wknd.weights_history[mon_idx]["u2"] < res_wknd.weights_history[sun_idx]["u2"] * 0.70
