"""Tests for G4 dual-end costs, realistic IBKR idle cash, tax drag, and capacity curves."""

from __future__ import annotations

import math
import random
import tomllib
from pathlib import Path

import pytest

from sqp.research import costs

ROOT = Path(__file__).resolve().parents[1]


def test_ibkr_tiered_and_fixed_commission_and_passthrough_fees():
    tiered = costs.EtfCostModel.ibkr_pro_tiered(
        half_spread_bps=0.0,
        dividend_withholding_tax_rate=0.0,
    )
    tiered_pure = costs.EtfCostModel(
        commission_plan="ibkr_pro_tiered",
        per_share_usd=0.0035,
        min_commission_usd=0.35,
        max_commission_pct=0.01,
        pass_through_per_share_usd=0.0,
        pass_through_bps=0.0,
        half_spread_bps=0.0,
        impact_coeff=0.0,
        dividend_withholding_tax_rate=0.0,
    )
    fixed_pure = costs.EtfCostModel(
        commission_plan="ibkr_pro_fixed",
        per_share_usd=0.005,
        min_commission_usd=1.00,
        max_commission_pct=0.01,
        pass_through_per_share_usd=0.0,
        pass_through_bps=0.0,
        half_spread_bps=0.0,
        impact_coeff=0.0,
        dividend_withholding_tax_rate=0.0,
    )

    # $20 trade -> 1% cap ($0.20) binds on both Tiered ($0.35 min) and Fixed ($1.00 min).
    c_t20, br, low = tiered_pure.leg_cost_usd(
        20.0, daily_vol=0.01, adv_usd=1e9, share_price_usd=100.0
    )
    c_f20, _, _ = fixed_pure.leg_cost_usd(20.0, daily_vol=0.01, adv_usd=1e9, share_price_usd=100.0)
    assert math.isclose(c_t20, 0.20, abs_tol=1e-12)
    assert math.isclose(c_f20, 0.20, abs_tol=1e-12)
    assert not br and not low

    # $100 trade (1 share @ $100) -> min commission binds ($0.35 Tiered vs $1.00 Fixed).
    c_t100, _, _ = tiered_pure.leg_cost_usd(
        100.0, daily_vol=0.01, adv_usd=1e9, share_price_usd=100.0
    )
    c_f100, _, _ = fixed_pure.leg_cost_usd(
        100.0, daily_vol=0.01, adv_usd=1e9, share_price_usd=100.0
    )
    assert math.isclose(c_t100, 0.35, abs_tol=1e-12)
    assert math.isclose(c_f100, 1.00, abs_tol=1e-12)

    # $100,000 trade (1,000 shares @ $100) -> per-share binds ($3.50 Tiered vs $5.00 Fixed).
    c_t100k, _, _ = tiered_pure.leg_cost_usd(
        100_000.0, daily_vol=0.01, adv_usd=1e9, share_price_usd=100.0
    )
    c_f100k, _, _ = fixed_pure.leg_cost_usd(
        100_000.0, daily_vol=0.01, adv_usd=1e9, share_price_usd=100.0
    )
    assert math.isclose(c_t100k, 3.50, abs_tol=1e-12)
    assert math.isclose(c_f100k, 5.00, abs_tol=1e-12)

    # S3: IBKR Pro Tiered includes NSCC/DTC ($0.0002/sh) + 0.25 bps pass-through fees.
    tiered_pt = costs.EtfCostModel.ibkr_pro_tiered(
        half_spread_bps=0.0,
        dividend_withholding_tax_rate=0.0,
    )
    tiered_pt_no_impact = costs.EtfCostModel(
        commission_plan="ibkr_pro_tiered",
        per_share_usd=0.0035,
        min_commission_usd=0.35,
        max_commission_pct=0.01,
        pass_through_per_share_usd=0.0002,
        pass_through_bps=0.25,
        half_spread_bps=0.0,
        impact_coeff=0.0,
    )
    c_pt, _, _ = tiered_pt_no_impact.leg_cost_usd(
        100_000.0, daily_vol=0.01, adv_usd=1e9, share_price_usd=100.0
    )
    # $3.50 + 1000 * $0.0002 ($0.20) + $100k * 0.25e-4 ($2.50) = $6.20
    assert math.isclose(c_pt, 6.20, abs_tol=1e-12)
    assert tiered.name == "u2_ibkr_pro_tiered_ibkr_cash_tax0pct"
    assert tiered_pt.pass_through_per_share_usd == 0.0002


def test_b1_idle_cash_four_capital_points_exact_rules():
    """Model B Round-17 B1: exact idle-cash returns at $1k, $3k, $10k, $100k across all 3 modes."""
    n = 252
    bm_annual = 0.04
    rf_daily = bm_annual / n
    # 100% idle cash for 1 full year (252 trading days).
    execs_100 = [
        costs.PeriodExecution(
            gross_return=0.0,
            invested_weight=0.0,
            idle_cash_weight=1.0,
            risk_free_return=rf_daily,
            legs=(),
        )
        for _ in range(n)
    ]

    # 1) ibkr_cash: <= $10,000 earns 0%; > $10,000 earns (BM - 0.5%) * min(1, NAV / $100,000).
    m_cash = costs.EtfCostModel.ibkr_pro_tiered(
        idle_cash_model="ibkr_cash", dividend_withholding_tax_rate=0.30
    )
    for small_cap in (1_000.0, 3_000.0, 10_000.0):
        sim = costs.simulate_cost_adjusted_returns(
            execs_100, m_cash, capital_usd=small_cap, periods_per_year=252.0
        )
        assert math.isclose(sum(sim.idle_cash_returns), 0.0, abs_tol=1e-12)
        assert math.isclose(sum(sim.net_total_returns), 0.0, abs_tol=1e-12)

    # At $100,000: $90,000 bears (4.0% - 0.5%) * 1.0 = 3.5% => 0.90 * 3.5% = 3.15%/yr.
    sim_100k = costs.simulate_cost_adjusted_returns(
        execs_100, m_cash, capital_usd=100_000.0, periods_per_year=252.0
    )
    assert math.isclose(sum(sim_100k.idle_cash_returns), 0.90 * 0.035, rel_tol=1e-12)

    # At $50,000: $40,000 bears 3.5% * (50k/100k = 0.5) = 1.75% => 0.80 * 1.75% = 1.40%/yr.
    sim_50k = costs.simulate_cost_adjusted_returns(
        execs_100, m_cash, capital_usd=50_000.0, periods_per_year=252.0
    )
    assert math.isclose(sum(sim_50k.idle_cash_returns), 0.80 * 0.035 * 0.5, rel_tol=1e-12)

    # 2) tbill_direct: 0% withholding tax, $1,000 min face, day-0 buy + 4 quarterly rolls
    #    (each max($5, 0.002% * face) + 0.5 bps half-spread, Decision 0056).
    m_dir = costs.EtfCostModel.ibkr_pro_tiered(
        idle_cash_model="tbill_direct", dividend_withholding_tax_rate=0.30
    )
    for cap in (1_000.0, 3_000.0, 10_000.0, 100_000.0):
        sim_d = costs.simulate_cost_adjusted_returns(
            execs_100, m_dir, capital_usd=cap, periods_per_year=252.0
        )
        one_trade_usd = max(5.0, cap * 0.00002) + cap * 0.00005
        expected_net = 0.04 - (5.0 * one_trade_usd) / cap  # 1 initial buy + 4 quarterly rolls
        assert math.isclose(sum(sim_d.idle_cash_returns), expected_net, rel_tol=1e-12)
    # Sub-$1,000 idle cash ($640 on a $1,000 account at 64% idle) cannot buy a T-bill -> 0%!
    execs_64 = [
        costs.PeriodExecution(0.0, 0.36, idle_cash_weight=0.64, risk_free_return=rf_daily)
        for _ in range(n)
    ]
    sim_sub1k = costs.simulate_cost_adjusted_returns(
        execs_64, m_dir, capital_usd=1_000.0, periods_per_year=252.0
    )
    assert math.isclose(sum(sim_sub1k.idle_cash_returns), 0.0, abs_tol=1e-12)

    # 3) tbill_etf: deducts TER (9 bps), selected withholding tax (0% vs 30%), and trade commission.
    m_etf0 = costs.EtfCostModel.ibkr_pro_tiered(
        idle_cash_model="tbill_etf", dividend_withholding_tax_rate=0.0
    )
    m_etf30 = m_etf0.with_tax_rate(0.30)
    sim_e0_1k = costs.simulate_cost_adjusted_returns(
        execs_100, m_etf0, capital_usd=1_000.0, periods_per_year=252.0
    )
    sim_e30_1k = costs.simulate_cost_adjusted_returns(
        execs_100, m_etf30, capital_usd=1_000.0, periods_per_year=252.0
    )
    sim_e30_100k = costs.simulate_cost_adjusted_returns(
        execs_100, m_etf30, capital_usd=100_000.0, periods_per_year=252.0
    )
    # 0% tax strictly beats 30% tax by 30% * (4.0% - 0.09%) = 1.173%/yr.
    assert math.isclose(
        sum(sim_e0_1k.idle_cash_returns) - sum(sim_e30_1k.idle_cash_returns),
        0.30 * (0.04 - 0.0009),
        rel_tol=1e-9,
    )
    # $1k pays higher percentage entry commission than $100k on the initial buy into T-bill ETF.
    assert sum(sim_e30_100k.idle_cash_returns) > sum(sim_e30_1k.idle_cash_returns)
    assert sum(sim_e30_1k.exec_cost_returns) > 0.0


def test_crypto_cost_model_taker_maker_impact_adv_and_min_notional_s5():
    taker = costs.CryptoCostModel()
    maker = costs.CryptoCostModel(use_maker=True)

    # Small trade below min notional ($5 < $10) flags below_min.
    c_small, br_s, low_s = taker.leg_cost_usd(5.0, daily_vol=0.03, adv_usd=10_000_000.0)
    assert c_small > 0.0 and not br_s and low_s

    # Maker is strictly cheaper than taker at identical size.
    c_t, br_t, low_t = taker.leg_cost_usd(100_000.0, daily_vol=0.03, adv_usd=10_000_000.0)
    c_m, _, _ = maker.leg_cost_usd(100_000.0, daily_vol=0.03, adv_usd=10_000_000.0)
    assert not br_t and not low_t
    assert c_m < c_t
    assert math.isclose(c_t, 115.0, rel_tol=1e-12)

    # 2x cost multiplier doubles execution friction exactly.
    c_t2, _, _ = taker.leg_cost_usd(
        100_000.0, daily_vol=0.03, adv_usd=10_000_000.0, cost_multiplier=2.0
    )
    assert math.isclose(c_t2, 2.0 * c_t, rel_tol=1e-12)

    # Exceeding 5% ADV participation flags breach.
    _, br_big, _ = taker.leg_cost_usd(600_000.0, daily_vol=0.03, adv_usd=10_000_000.0)
    assert br_big is True

    # S5: $1,000 crypto account with 0.5% trade leg ($5 < $10 min) MUST be marked non-viable!
    rng = random.Random(31)
    execs = [
        costs.PeriodExecution(
            gross_return=0.002 + rng.gauss(0.0, 0.005),
            invested_weight=0.5,
            legs=(costs.TradeLeg(0.005, adv_usd=50_000_000.0, daily_vol=0.03),)
            if i % 7 == 0
            else (),
        )
        for i in range(120)
    ]
    curve = costs.build_capacity_curve(
        execs,
        taker,
        periods_per_year=365.0,
        capital_grid_usd=(1_000.0, 10_000.0),
        enforce_min_trade_notional=True,
    )
    assert curve.points[0].below_min_notional_legs > 0
    assert curve.points[0].viable is False
    assert curve.points[1].below_min_notional_legs == 0
    assert curve.points[1].viable is True
    assert curve.min_viable_capital_usd == 10_000.0


def test_etf_dividend_tax_0_vs_30_and_s4_per_period_dividend_yield():
    n = 252
    rf_daily = 0.04 / 252.0
    # S4: gold slot (0% div yield) vs bond slot (4% div yield).
    execs_gold = [
        costs.PeriodExecution(
            gross_return=0.50 * (0.10 / 252.0),
            invested_weight=0.50,
            idle_cash_weight=0.50,
            risk_free_return=rf_daily,
            dividend_yield_annual=0.0,
        )
        for _ in range(n)
    ]
    execs_bond = [
        costs.PeriodExecution(
            gross_return=0.50 * (0.10 / 252.0),
            invested_weight=0.50,
            idle_cash_weight=0.50,
            risk_free_return=rf_daily,
            dividend_yield_annual=0.04,
        )
        for _ in range(n)
    ]

    m30 = costs.EtfCostModel.ibkr_pro_tiered(
        dividend_withholding_tax_rate=0.30,
        idle_cash_model="ibkr_cash",
    )
    sim_gold = costs.simulate_cost_adjusted_returns(
        execs_gold, m30, capital_usd=100_000.0, periods_per_year=252.0
    )
    sim_bond = costs.simulate_cost_adjusted_returns(
        execs_bond, m30, capital_usd=100_000.0, periods_per_year=252.0
    )
    assert math.isclose(sum(sim_gold.holding_drag_returns), 0.0, abs_tol=1e-12)
    # 0.50 invested * 4.0% div yield * 30% tax = 0.60%/yr.
    assert math.isclose(sum(sim_bond.holding_drag_returns), 0.50 * 0.04 * 0.30, rel_tol=1e-12)


def test_inverted_u_capacity_curve_and_u2_three_idle_cash_suite():
    """Verify left fee floor, right impact/ADV ceiling, and all 3 U2 idle-cash models."""
    rng = random.Random(123)
    n = 504
    execs: list[costs.PeriodExecution] = []
    for i in range(n):
        gross = 0.08 / 252.0 + rng.gauss(0.0, 0.08 / math.sqrt(252.0))
        if i % 5 == 0:
            legs = tuple(
                costs.TradeLeg(
                    weight_delta=0.05,
                    adv_usd=20_000_000.0,
                    daily_vol=0.012,
                    share_price_usd=100.0,
                )
                for _ in range(4)
            )
        else:
            legs = ()
        execs.append(
            costs.PeriodExecution(
                gross_return=gross,
                invested_weight=0.80,
                idle_cash_weight=0.20,
                risk_free_return=0.02 / 252.0,
                legs=legs,
            )
        )

    model = costs.EtfCostModel.ibkr_pro_fixed(
        dividend_withholding_tax_rate=0.30,
        half_spread_bps=1.0,
        idle_cash_model="ibkr_cash",
    )
    grid = (1_000.0, 3_000.0, 10_000.0, 100_000.0, 1_000_000.0, 10_000_000.0, 50_000_000.0)
    suite = costs.build_u2_capacity_suite(
        execs,
        model,
        periods_per_year=252.0,
        capital_grid_usd=grid,
        label="Synthetic U2 Test",
    )
    assert set(suite.curves) == {"ibkr_cash", "tbill_etf", "tbill_direct"}
    curve = suite.curves["ibkr_cash"]
    by_cap = {p.capital_usd: p for p in curve.points}
    assert by_cap[1_000.0].viable is False
    assert by_cap[100_000.0].viable is True
    assert by_cap[100_000.0].sharpe_annual > by_cap[1_000.0].sharpe_annual
    assert by_cap[100_000.0].sharpe_annual > by_cap[50_000_000.0].sharpe_annual
    assert by_cap[50_000_000.0].participation_breach_fraction > 0.0
    assert by_cap[50_000_000.0].viable is False

    assert curve.min_viable_capital_usd is not None and curve.min_viable_capital_usd > 1_000.0
    assert curve.max_capacity_usd is not None and curve.max_capacity_usd < 50_000_000.0
    assert curve.optimal_capital_range_usd is not None
    opt_lo, opt_hi = curve.optimal_capital_range_usd
    assert curve.min_viable_capital_usd <= opt_lo <= opt_hi <= curve.max_capacity_usd
    assert suite.conservative_min_viable_capital_usd is not None
    assert suite.conservative_min_viable_capital_usd >= curve.min_viable_capital_usd or (
        suite.conservative_min_viable_capital_usd >= 10_000.0
    )

    md = suite.format_markdown()
    assert "ibkr_cash" in md and "tbill_etf" in md and "tbill_direct" in md
    assert "最保守最小可行本金" in md


def test_compare_etf_tax_regimes_and_simple_capacity_curve():
    rng = random.Random(7)
    n = 252
    gross = [0.12 / 252.0 + rng.gauss(0.0, 0.08 / math.sqrt(252.0)) for _ in range(n)]
    turnovers = [0.20 if i % 21 == 0 else 0.0 for i in range(n)]

    c_simple = costs.build_simple_capacity_curve(
        gross,
        turnovers,
        costs.CryptoCostModel(),
        periods_per_year=252.0,
        representative_adv_usd=50_000_000.0,
        representative_daily_vol=0.03,
        capital_grid_usd=(1_000.0, 10_000.0, 1_000_000.0),
    )
    assert len(c_simple.points) == 3

    execs = [
        costs.PeriodExecution(
            gross_return=g,
            invested_weight=1.0,
            idle_cash_weight=0.0,
            risk_free_return=0.02 / 252.0,
            legs=((costs.TradeLeg(0.20, adv_usd=500_000_000.0, daily_vol=0.01),) if to > 0 else ()),
        )
        for g, to in zip(gross, turnovers, strict=True)
    ]
    compared = costs.compare_etf_tax_regimes(
        execs,
        costs.EtfCostModel.ibkr_pro_tiered(),
        periods_per_year=252.0,
        capital_grid_usd=(10_000.0, 100_000.0),
    )
    assert set(compared) == {"tax_0pct", "tax_30pct"}
    assert (
        compared["tax_0pct"].curves["ibkr_cash"].points[1].cagr
        > compared["tax_30pct"].curves["ibkr_cash"].points[1].cagr
    )


def test_compute_cagr_and_max_drawdown_handles_wipeout():
    cagr, mdd, ann_vol = costs.compute_cagr_and_max_drawdown(
        [0.1, -1.0, 0.05], periods_per_year=252.0
    )
    assert cagr == -1.0
    assert mdd == 1.0
    assert ann_vol > 0.0

    with pytest.raises(ValueError, match="至少需要 2 期"):
        costs.compute_cagr_and_max_drawdown([0.01], periods_per_year=252.0)


def test_b3_risk_free_idle_cash_model_is_capital_and_tax_invariant():
    """Model B Round-18 B3: risk_free yields exact idle_w * rf with zero fees across all caps."""
    assert "risk_free" in costs.VALID_IDLE_CASH_MODELS
    assert "risk_free" not in costs.U2_IDLE_CASH_MODELS

    rf_t = 0.045 / 252.0
    idle_w = 0.78
    for tax_rate in (0.0, 0.30):
        m = costs.EtfCostModel.ibkr_pro_tiered(
            idle_cash_model="risk_free",
            dividend_withholding_tax_rate=tax_rate,
        )
        for cap in (1_000.0, 3_000.0, 10_000.0, 1_000_000.0):
            for mult in (1.0, 2.0):
                carry, exec_c = m.idle_cash_period_effect(
                    capital_usd=cap,
                    idle_cash_weight=idle_w,
                    prev_idle_cash_weight=0.10,
                    risk_free_return=rf_t,
                    periods_per_year=252.0,
                    cost_multiplier=mult,
                )
                assert math.isclose(carry, idle_w * rf_t, abs_tol=1e-15)
                assert exec_c == 0.0


def test_tbill_direct_rebalance_charges_commission_and_spread_including_full_exit():
    """Model B Round-39 §3 / Decision 0056: tbill_direct charges per-period lot changes + spread."""
    proto = tomllib.loads((ROOT / "config/protocol.toml").read_text(encoding="utf-8"))
    u2_cfg = proto["costs"]["u2_ibkr_etf"]
    m = costs.EtfCostModel.ibkr_pro_tiered(
        idle_cash_model="tbill_direct", dividend_withholding_tax_rate=0.30
    )
    assert m.tbill_direct_min_commission_usd == u2_cfg["tbill_direct_min_commission_usd"]
    assert m.tbill_direct_fee_rate == u2_cfg["tbill_direct_fee_rate"]
    assert m.tbill_direct_roll_months == u2_cfg["tbill_direct_roll_months"]
    assert m.tbill_direct_min_face_usd == u2_cfg["tbill_direct_min_face_usd"]
    assert m.tbill_direct_half_spread_bps == u2_cfg["tbill_direct_half_spread_bps"]

    rf_daily = 0.04 / 252.0
    cap_10k = 10_000.0
    spread_rate = 0.5e-4  # 0.5 bps

    # 1) Sub-$1,000 drift ($5,100 -> $5,900 -> still 5 lots = $5,000): roll only, ZERO rebalance.
    c_hold, cost_hold = m.idle_cash_period_effect(
        capital_usd=cap_10k,
        idle_cash_weight=0.59,
        prev_idle_cash_weight=0.51,
        risk_free_return=rf_daily,
        periods_per_year=252.0,
    )
    assert math.isclose(c_hold, (5_000.0 / cap_10k) * rf_daily, rel_tol=1e-12)
    exp_roll_5k = ((5.0 + 5_000.0 * spread_rate) * 4.0 / 252.0) / cap_10k
    assert math.isclose(cost_hold, exp_roll_5k, rel_tol=1e-12)

    # 2) Lot increase ($2,000 -> $5,000, delta=$3,000): charges $5 min + 0.5 bps * $3,000 + roll.
    _, cost_up = m.idle_cash_period_effect(
        capital_usd=cap_10k,
        idle_cash_weight=0.50,
        prev_idle_cash_weight=0.20,
        risk_free_return=rf_daily,
        periods_per_year=252.0,
    )
    exp_rebal_3k = (5.0 + 3_000.0 * spread_rate) / cap_10k
    assert math.isclose(cost_up, exp_roll_5k + exp_rebal_3k, rel_tol=1e-12)

    # 3) Partial decrease ($5,000 -> $2,000, delta=$3,000): charges same rebalance fee + 2k roll.
    _, cost_dn = m.idle_cash_period_effect(
        capital_usd=cap_10k,
        idle_cash_weight=0.20,
        prev_idle_cash_weight=0.50,
        risk_free_return=rf_daily,
        periods_per_year=252.0,
    )
    exp_roll_2k = ((5.0 + 2_000.0 * spread_rate) * 4.0 / 252.0) / cap_10k
    assert math.isclose(cost_dn, exp_roll_2k + exp_rebal_3k, rel_tol=1e-12)

    # 4) Full exit to $0 ($2,000 -> $0): carry=0, roll=0, STILL charges exit fee on $2,000!
    c_exit, cost_exit = m.idle_cash_period_effect(
        capital_usd=cap_10k,
        idle_cash_weight=0.05,  # $500 -> 0 lots
        prev_idle_cash_weight=0.20,  # $2,000 -> 2 lots
        risk_free_return=rf_daily,
        periods_per_year=252.0,
    )
    assert c_exit == 0.0
    assert math.isclose(cost_exit, (5.0 + 2_000.0 * spread_rate) / cap_10k, rel_tol=1e-12)

    # 5) 2x cost multiplier doubles both rebalance and roll costs exactly.
    _, cost_up_2x = m.idle_cash_period_effect(
        capital_usd=cap_10k,
        idle_cash_weight=0.50,
        prev_idle_cash_weight=0.20,
        risk_free_return=rf_daily,
        periods_per_year=252.0,
        cost_multiplier=2.0,
    )
    assert math.isclose(cost_up_2x, 2.0 * cost_up, rel_tol=1e-12)

    # 6) Large account ($10M, 0.30 -> 0.50, delta=$2M): proportional 0.002% ($40 > $5) + 0.5 bps.
    cap_10m = 10_000_000.0
    _, cost_lg = m.idle_cash_period_effect(
        capital_usd=cap_10m,
        idle_cash_weight=0.50,
        prev_idle_cash_weight=0.30,
        risk_free_return=rf_daily,
        periods_per_year=252.0,
    )
    exp_roll_5m = ((5_000_000.0 * 0.00002 + 5_000_000.0 * spread_rate) * 4.0 / 252.0) / cap_10m
    exp_rebal_2m = (2_000_000.0 * 0.00002 + 2_000_000.0 * spread_rate) / cap_10m
    assert math.isclose(cost_lg, exp_roll_5m + exp_rebal_2m, rel_tol=1e-12)

    # 7) Multi-rebalance year (12 monthly swings between 40% and 70% idle) penalizes $3k heavily.
    weights = [0.40 if (i // 21) % 2 == 0 else 0.70 for i in range(252)]
    execs_sw = [
        costs.PeriodExecution(
            gross_return=0.0,
            invested_weight=1.0 - w,
            idle_cash_weight=w,
            risk_free_return=rf_daily,
        )
        for w in weights
    ]
    sim_3k = costs.simulate_cost_adjusted_returns(
        execs_sw, m, capital_usd=3_000.0, periods_per_year=252.0
    )
    sim_10k = costs.simulate_cost_adjusted_returns(
        execs_sw, m, capital_usd=10_000.0, periods_per_year=252.0
    )
    # 12 lot adjustments ($5+ each) on $3k > 2.0%/yr total exec cost; on $10k > 0.6%/yr.
    assert sum(sim_3k.exec_cost_returns) > 0.025
    assert sum(sim_10k.exec_cost_returns) > 0.007
    assert sum(sim_3k.exec_cost_returns) > sum(sim_10k.exec_cost_returns)


def test_ireland_ucits_lse_cost_model_commission_and_split_tax_rates():
    """Decision 0060: Ireland UCITS LSE 5 bps/$1.70 + GBP 0.10 min exch + GBP 0.06 clearing."""
    fx = 1.27
    ucits = costs.EtfCostModel.ibkr_lse_ireland_ucits(gbp_to_usd_rate=fx, fx_as_of="2026-12-31")
    assert ucits.commission_plan == "ibkr_lse_ucits_tiered"
    assert ucits.dividend_withholding_tax_rate == 0.15
    assert ucits.idle_cash_tax_rate == 0.0
    assert ucits.min_commission_native == 1.70
    assert ucits.min_commission_usd == 1.70
    assert ucits.commission_bps == 5.0
    assert ucits.pass_through_min_fee_native == 0.10
    assert ucits.clearing_fee_per_trade_native == 0.06
    assert ucits.external_fee_currency == "GBP"
    assert ucits.settlement_currency == "USD"
    assert ucits.settlement_to_usd_rate == 1.0
    assert ucits.external_fee_to_usd_rate == fx
    assert ucits.fx_as_of == "2026-12-31"

    # Small leg ($500 USD): $1.70 min + max(£400-equiv*0.45bps, £0.10)*1.27 + £0.06*1.27.
    c_small, _, _ = ucits.leg_cost_usd(500.0, daily_vol=0.01, adv_usd=50_000_000.0)
    exp_small_comm = 1.70 + 0.10 * fx + 0.06 * fx
    exp_small_mkt = 500.0 * (2.0e-4 + 0.15 * 0.01 * math.sqrt(500.0 / 50_000_000.0))
    assert math.isclose(c_small, exp_small_comm + exp_small_mkt, rel_tol=1e-12)

    # Large leg ($50,000 USD): 5 bps ($25) + 0.45 bps ($2.25 > £0.10*1.27) + £0.06*1.27.
    c_large, _, _ = ucits.leg_cost_usd(50_000.0, daily_vol=0.01, adv_usd=50_000_000.0)
    exp_large_comm = 50_000.0 * (5.0e-4 + 0.45e-4) + 0.06 * fx
    exp_large_mkt = 50_000.0 * (2.0e-4 + 0.15 * 0.01 * math.sqrt(50_000.0 / 50_000_000.0))
    assert math.isclose(c_large, exp_large_comm + exp_large_mkt, rel_tol=1e-12)

    # Equity holding drag uses 15% WHT, while Ireland UCITS T-bill ETF idle cash pays 0% WHT!
    rf_daily = 0.04 / 252.0
    assert math.isclose(ucits.holding_drag_per_period(252.0), 0.014 * 0.15 / 252.0, rel_tol=1e-12)
    carry_ie, _ = ucits.idle_cash_period_effect(
        capital_usd=20_000.0,
        idle_cash_weight=0.50,
        prev_idle_cash_weight=0.50,
        risk_free_return=rf_daily,
        periods_per_year=252.0,
    )
    assert math.isclose(carry_ie, 0.50 * (0.04 - 0.0007) / 252.0, rel_tol=1e-12)

    us_tbill = costs.EtfCostModel.ibkr_pro_tiered(
        dividend_withholding_tax_rate=0.30, idle_cash_model="tbill_etf"
    )
    carry_us, _ = us_tbill.idle_cash_period_effect(
        capital_usd=20_000.0,
        idle_cash_weight=0.50,
        prev_idle_cash_weight=0.50,
        risk_free_return=rf_daily,
        periods_per_year=252.0,
    )
    assert carry_ie > carry_us * 1.40


def test_crypto_cost_model_optional_yield_bearing_collateral():
    """Default CryptoCostModel yields 0%; opting into yield_collateral accrues net spread carry."""
    base = costs.CryptoCostModel()
    assert base.idle_cash_model == "none"
    assert base.idle_cash_period_effect(
        capital_usd=10_000.0,
        idle_cash_weight=0.80,
        prev_idle_cash_weight=0.80,
        risk_free_return=0.04 / 365.0,
        periods_per_year=365.0,
    ) == (0.0, 0.0)

    yielding = costs.CryptoCostModel(
        use_maker=True,
        collateral_yield_fraction=0.80,
        collateral_yield_spread_annual=0.005,
    )
    assert yielding.idle_cash_model == "yield_collateral"
    carry, exec_c = yielding.idle_cash_period_effect(
        capital_usd=10_000.0,
        idle_cash_weight=0.75,
        prev_idle_cash_weight=0.75,
        risk_free_return=0.04 / 365.0,
        periods_per_year=365.0,
    )
    assert exec_c == 0.0
    assert math.isclose(carry, 0.75 * 0.80 * (0.04 - 0.005) / 365.0, rel_tol=1e-12)

    with pytest.raises(ValueError, match="collateral_yield_fraction"):
        costs.CryptoCostModel(collateral_yield_fraction=1.2)


def test_mixed_cost_model_heterogeneous_u1_u2_routing_and_capacity_curve():
    """MixedCostModel prices U1 crypto legs and U2 UCITS legs by key and fails closed on unknown."""
    u1_m = costs.CryptoCostModel(use_maker=True, half_spread_bps=1.0, impact_coeff=0.10)
    u2_m = costs.EtfCostModel.ibkr_lse_ireland_ucits(
        gbp_to_usd_rate=1.27, idle_cash_model="tbill_etf"
    )
    mixed = costs.MixedCostModel.from_models(
        {"u1_crypto": u1_m, "u2_ucits": u2_m},
        default_key="u1_crypto",
        cash_model_key="u2_ucits",
        holding_model_key="u2_ucits",
    )
    assert mixed.name == "mixed(u1_crypto+u2_ucits)"
    assert mixed.idle_cash_model == "tbill_etf"
    assert mixed.dividend_withholding_tax_rate == 0.15

    rng = random.Random(20261230)
    n = 120
    execs = [
        costs.PeriodExecution(
            gross_return=0.0008 + rng.gauss(0.0, 0.004),
            invested_weight=0.40,
            idle_cash_weight=0.60,
            risk_free_return=0.04 / 365.0,
            legs=(
                (
                    costs.TradeLeg(
                        0.10, adv_usd=20_000_000.0, daily_vol=0.03, cost_model_key="u1_crypto"
                    ),
                    costs.TradeLeg(
                        0.10, adv_usd=100_000_000.0, daily_vol=0.01, cost_model_key="u2_ucits"
                    ),
                )
                if i % 7 == 0
                else ()
            ),
        )
        for i in range(n)
    ]

    sim = costs.simulate_cost_adjusted_returns(
        execs, mixed, capital_usd=20_000.0, periods_per_year=365.0
    )
    # Check period 0 exact leg cost = u1_m($2,000) + u2_m($2,000) + u2_m idle-cash entry cost!
    c_u1, _, _ = u1_m.leg_cost_usd(2_000.0, daily_vol=0.03, adv_usd=20_000_000.0)
    c_u2, _, _ = u2_m.leg_cost_usd(2_000.0, daily_vol=0.01, adv_usd=100_000_000.0)
    _, idle_e0 = u2_m.idle_cash_period_effect(
        capital_usd=20_000.0,
        idle_cash_weight=0.60,
        prev_idle_cash_weight=0.0,
        risk_free_return=0.04 / 365.0,
        periods_per_year=365.0,
    )
    assert math.isclose(sim.exec_cost_returns[0], (c_u1 + c_u2) / 20_000.0 + idle_e0, rel_tol=1e-12)

    curve = costs.build_capacity_curve(
        execs,
        mixed,
        periods_per_year=365.0,
        capital_grid_usd=(3_000.0, 20_000.0, 100_000.0),
        label="U1+U2 Mixed",
    )
    assert len(curve.points) == 3
    assert curve.cost_model_name == "mixed(u1_crypto+u2_ucits)"
    assert curve.cost_model_sha256 == mixed.config_sha256()

    # Unknown cost_model_key fails closed!
    bad_execs = [
        costs.PeriodExecution(
            gross_return=0.001,
            invested_weight=0.5,
            idle_cash_weight=0.5,
            legs=(
                costs.TradeLeg(0.1, adv_usd=1e7, daily_vol=0.01, cost_model_key="unknown_venue"),
            ),
        )
        for _ in range(4)
    ]
    with pytest.raises(ValueError, match="未知的成本模型键"):
        costs.simulate_cost_adjusted_returns(
            bad_execs, mixed, capital_usd=10_000.0, periods_per_year=365.0
        )


def test_p66_06_lse_ucits_exchange_min_clearing_fee_fx_and_identity():
    """P66-06 regression: LSE ETF exchange min (GBP 0.10), clearing (GBP 0.06), FX & identity."""
    # 1. USD settlement: FX direction & exact numerical sensitivity (1.25 vs 1.35 USD/GBP).
    usd_125 = costs.EtfCostModel.ibkr_lse_ireland_ucits(
        settlement_currency="USD",
        gbp_to_usd_rate=1.25,
        half_spread_bps=0.0,
    )
    usd_135 = costs.EtfCostModel.ibkr_lse_ireland_ucits(
        settlement_currency="USD",
        gbp_to_usd_rate=1.35,
        half_spread_bps=0.0,
    )
    # Stronger GBP (1.35 > 1.25) MUST increase USD cost by exactly (£0.10 + £0.06) * 0.10 = $0.016
    # on a small $500 USD trade, and by £0.06 * 0.10 = $0.006 on a large $50,000 USD trade!
    c_s_125, _, _ = usd_125.leg_cost_usd(500.0, daily_vol=0.0, adv_usd=50_000_000.0)
    c_s_135, _, _ = usd_135.leg_cost_usd(500.0, daily_vol=0.0, adv_usd=50_000_000.0)
    assert math.isclose(c_s_125, 1.70 + 0.10 * 1.25 + 0.06 * 1.25, abs_tol=1e-12)
    assert math.isclose(c_s_135, 1.70 + 0.10 * 1.35 + 0.06 * 1.35, abs_tol=1e-12)
    assert math.isclose(c_s_135 - c_s_125, 0.16 * 0.10, abs_tol=1e-12)

    c_l_125, _, _ = usd_125.leg_cost_usd(50_000.0, daily_vol=0.0, adv_usd=50_000_000.0)
    c_l_135, _, _ = usd_135.leg_cost_usd(50_000.0, daily_vol=0.0, adv_usd=50_000_000.0)
    assert math.isclose(c_l_125, 25.0 + 2.25 + 0.06 * 1.25, abs_tol=1e-12)
    assert math.isclose(c_l_135, 25.0 + 2.25 + 0.06 * 1.35, abs_tol=1e-12)
    assert math.isclose(c_l_135 - c_l_125, 0.06 * 0.10, abs_tol=1e-12)

    # Identical config + FX snapshot produces deterministic identical costs & SHA-256 identity.
    usd_125_clone = costs.EtfCostModel.ibkr_lse_ireland_ucits(
        settlement_currency="USD",
        gbp_to_usd_rate=1.25,
        half_spread_bps=0.0,
    )
    assert usd_125.config_sha256() == usd_125_clone.config_sha256()
    assert usd_125.leg_cost_usd(500.0, daily_vol=0.01, adv_usd=50_000_000.0) == (
        usd_125_clone.leg_cost_usd(500.0, daily_vol=0.01, adv_usd=50_000_000.0)
    )

    # 2. Buy (+0.05) and sell (-0.05) TradeLegs in same period each incur one model trade's LSE
    #    fees in USD under MixedCostModel, while crypto TradeLeg is unaffected by LSE fees.
    crypto = costs.CryptoCostModel(use_maker=True, half_spread_bps=1.0, impact_coeff=0.0)
    mixed_125 = costs.MixedCostModel.from_models(
        {"u1": crypto, "u2": usd_125},
        default_key="u1",
        cash_model_key="u1",
        holding_model_key="u2",
    )
    mixed_135 = costs.MixedCostModel.from_models(
        {"u1": crypto, "u2": usd_135},
        default_key="u1",
        cash_model_key="u1",
        holding_model_key="u2",
    )
    execs = [
        costs.PeriodExecution(
            gross_return=0.002,
            invested_weight=0.5,
            idle_cash_weight=0.5,
            legs=(
                (
                    costs.TradeLeg(0.05, adv_usd=50_000_000.0, daily_vol=0.0, cost_model_key="u2"),
                    costs.TradeLeg(-0.05, adv_usd=50_000_000.0, daily_vol=0.0, cost_model_key="u2"),
                    costs.TradeLeg(0.05, adv_usd=50_000_000.0, daily_vol=0.0, cost_model_key="u1"),
                )
                if i == 0
                else ()
            ),
        )
        for i in range(6)
    ]
    sim = costs.simulate_cost_adjusted_returns(
        execs, mixed_125, capital_usd=10_000.0, periods_per_year=252.0
    )
    # Two $500 LSE legs (buy + sell) + one $500 crypto leg (2 bps maker + 1 bps spread = $0.15).
    exp_p0_usd = 2.0 * (1.70 + 0.16 * 1.25) + 500.0 * 3.0e-4
    assert math.isclose(sim.exec_cost_returns[0] * 10_000.0, exp_p0_usd, abs_tol=1e-12)

    # 3. Changing FX or LSE external fee params MUST change cost model & CapacityCurve identity!
    usd_diff_clear = costs.EtfCostModel.ibkr_lse_ireland_ucits(
        settlement_currency="USD",
        gbp_to_usd_rate=1.25,
        clearing_fee_gbp=0.08,
        half_spread_bps=0.0,
    )
    assert (
        len({usd_125.config_sha256(), usd_135.config_sha256(), usd_diff_clear.config_sha256()}) == 3
    )
    assert mixed_125.config_sha256() != mixed_135.config_sha256()

    rng = random.Random(20261231)
    cap_execs = [
        costs.PeriodExecution(
            gross_return=0.001 + rng.gauss(0.0, 0.005),
            invested_weight=0.5,
            idle_cash_weight=0.5,
            legs=(
                (costs.TradeLeg(0.05, adv_usd=50_000_000.0, daily_vol=0.01, cost_model_key="u2"),)
                if i % 5 == 0
                else ()
            ),
        )
        for i in range(60)
    ]
    curve_125 = costs.build_capacity_curve(
        cap_execs, mixed_125, periods_per_year=252.0, capital_grid_usd=(5_000.0, 50_000.0)
    )
    curve_135 = costs.build_capacity_curve(
        cap_execs, mixed_135, periods_per_year=252.0, capital_grid_usd=(5_000.0, 50_000.0)
    )
    assert curve_125.cost_model_sha256 == mixed_125.config_sha256()
    assert curve_135.cost_model_sha256 == mixed_135.config_sha256()
    assert curve_125.cost_model_sha256 != curve_135.cost_model_sha256
    assert curve_125.to_dict()["cost_model_sha256"] == mixed_125.config_sha256()


def test_p66_07_etf_cost_model_usd_unit_invariant_fx_and_mixed_isolation():
    """P66-07 regression: ALL leg_cost_usd & simulation outputs are strictly USD regardless of
    settlement_currency (USD/GBP/EUR); no hardcoded FX; invalid/missing FX fails closed."""
    from dataclasses import replace

    # A1. Standalone LSE external fees converted GBP -> USD at non-1.0 FX (1.25 USD/GBP):
    # exchange minimum USD = 0.10 * 1.25 = $0.125; clearing USD = 0.06 * 1.25 = $0.075;
    # combined = 0.16 * 1.25 = $0.20 (zero brokerage / spread / impact).
    fx_gbp = 1.25
    ext_only_exch = replace(
        costs.EtfCostModel.ibkr_lse_ireland_ucits(
            gbp_to_usd_rate=fx_gbp,
            commission_bps=0.0,
            min_commission_native=0.0,
            clearing_fee_gbp=0.0,
            half_spread_bps=0.0,
        ),
        impact_coeff=0.0,
    )
    ext_only_clear = replace(
        costs.EtfCostModel.ibkr_lse_ireland_ucits(
            gbp_to_usd_rate=fx_gbp,
            commission_bps=0.0,
            min_commission_native=0.0,
            pass_through_bps=0.0,
            pass_through_min_fee_gbp=0.0,
            half_spread_bps=0.0,
        ),
        impact_coeff=0.0,
    )
    ext_only_both = replace(
        costs.EtfCostModel.ibkr_lse_ireland_ucits(
            gbp_to_usd_rate=fx_gbp,
            commission_bps=0.0,
            min_commission_native=0.0,
            half_spread_bps=0.0,
        ),
        impact_coeff=0.0,
    )
    c_exch_usd, _, _ = ext_only_exch.leg_cost_usd(500.0, daily_vol=0.01, adv_usd=50_000_000.0)
    c_clear_usd, _, _ = ext_only_clear.leg_cost_usd(500.0, daily_vol=0.01, adv_usd=50_000_000.0)
    c_both_usd, _, _ = ext_only_both.leg_cost_usd(500.0, daily_vol=0.01, adv_usd=50_000_000.0)
    assert math.isclose(c_exch_usd, 0.10 * fx_gbp, abs_tol=1e-12)
    assert math.isclose(c_clear_usd, 0.06 * fx_gbp, abs_tol=1e-12)
    assert math.isclose(c_both_usd, 0.16 * fx_gbp, abs_tol=1e-12)

    # A2. GBP settlement currency: leg_cost_usd(500 USD) MUST return USD, NEVER raw GBP (1.16)!
    # At gbp_to_usd_rate=1.25: $500 USD = £400 GBP.
    #   Broker: max(£1.00, £400 * 5 bps = £0.20) * 1.25 = £1.00 * 1.25 = $1.250 USD
    #   Exchange: max(£400 * 0.45 bps = £0.018, £0.10) * 1.25 = £0.10 * 1.25 = $0.125 USD
    #   Clearing: £0.06 * 1.25 = $0.075 USD
    #   Total (0 spread/impact) = £1.16 * 1.25 = $1.450 USD (strictly != 1.16!).
    gbp_125 = replace(
        costs.EtfCostModel.ibkr_lse_ireland_ucits(
            settlement_currency="GBP",
            gbp_to_usd_rate=1.25,
            fx_as_of="2026-12-31",
            half_spread_bps=0.0,
        ),
        impact_coeff=0.0,
    )
    assert gbp_125.min_commission_native == 1.00
    assert math.isclose(gbp_125.min_commission_usd, 1.00 * 1.25, abs_tol=1e-12)
    assert gbp_125.settlement_to_usd_rate == 1.25
    assert gbp_125.external_fee_to_usd_rate == 1.25

    c_gbp_small_usd, _, _ = gbp_125.leg_cost_usd(500.0, daily_vol=0.01, adv_usd=50_000_000.0)
    assert math.isclose(c_gbp_small_usd, (1.00 + 0.10 + 0.06) * 1.25, abs_tol=1e-12)
    assert not math.isclose(c_gbp_small_usd, 1.16, abs_tol=1e-2)

    # Large trade ($50,000 USD = £40,000 GBP at 1.25):
    #   Broker: (£40,000 * 5 bps = £20.00) * 1.25 = $25.00 USD
    #   Exchange: (£40,000 * 0.45 bps = £1.80 > £0.10) * 1.25 = $2.25 USD
    #   Clearing: £0.06 * 1.25 = $0.075 USD -> Total = $27.325 USD.
    c_gbp_large_usd, _, _ = gbp_125.leg_cost_usd(50_000.0, daily_vol=0.01, adv_usd=50_000_000.0)
    assert math.isclose(c_gbp_large_usd, 25.00 + 2.25 + 0.06 * 1.25, abs_tol=1e-12)

    # Non-zero spread + square-root impact also compute strictly in USD under GBP settlement.
    gbp_125_with_mkt = costs.EtfCostModel.ibkr_lse_ireland_ucits(
        settlement_currency="GBP",
        gbp_to_usd_rate=1.25,
        half_spread_bps=2.0,
    )
    c_gbp_mkt_usd, _, _ = gbp_125_with_mkt.leg_cost_usd(500.0, daily_vol=0.01, adv_usd=50_000_000.0)
    exp_mkt_usd = 500.0 * (2.0e-4 + 0.15 * 0.01 * math.sqrt(500.0 / 50_000_000.0))
    assert math.isclose(c_gbp_mkt_usd, 1.16 * 1.25 + exp_mkt_usd, abs_tol=1e-12)

    # A3. EUR settlement currency: EUR broker min converts via eur_to_usd_rate (1.10), while GBP
    # LSE exchange min & clearing fee convert via gbp_to_usd_rate (1.25), returning pure USD!
    eur_110_gbp_125 = replace(
        costs.EtfCostModel.ibkr_lse_ireland_ucits(
            settlement_currency="EUR",
            gbp_to_usd_rate=1.25,
            eur_to_usd_rate=1.10,
            fx_as_of="2026-12-31",
            half_spread_bps=0.0,
        ),
        impact_coeff=0.0,
    )
    assert eur_110_gbp_125.min_commission_native == 1.25
    assert math.isclose(eur_110_gbp_125.min_commission_usd, 1.25 * 1.10, abs_tol=1e-12)
    c_eur_small_usd, _, _ = eur_110_gbp_125.leg_cost_usd(
        500.0, daily_vol=0.01, adv_usd=50_000_000.0
    )
    assert math.isclose(c_eur_small_usd, 1.25 * 1.10 + 0.10 * 1.25 + 0.06 * 1.25, abs_tol=1e-12)
    c_eur_large_usd, _, _ = eur_110_gbp_125.leg_cost_usd(
        50_000.0, daily_vol=0.01, adv_usd=50_000_000.0
    )
    assert math.isclose(c_eur_large_usd, 25.00 + 2.25 + 0.06 * 1.25, abs_tol=1e-12)

    # B & C. FX direction & sensitivity across GBP and EUR with independent hand formulas:
    # Stronger GBP (1.35 > 1.25) increases GBP small-trade USD cost by £1.16 * 0.10 = +$0.116;
    # Stronger EUR (1.20 > 1.10) increases EUR small-trade USD cost by €1.25 * 0.10 = +$0.125.
    gbp_135 = replace(
        costs.EtfCostModel.ibkr_lse_ireland_ucits(
            settlement_currency="GBP",
            gbp_to_usd_rate=1.35,
            fx_as_of="2026-12-31",
            half_spread_bps=0.0,
        ),
        impact_coeff=0.0,
    )
    c_gbp_small_135, _, _ = gbp_135.leg_cost_usd(500.0, daily_vol=0.01, adv_usd=50_000_000.0)
    assert math.isclose(c_gbp_small_135, 1.16 * 1.35, abs_tol=1e-12)
    assert c_gbp_small_135 > c_gbp_small_usd
    assert math.isclose(c_gbp_small_135 - c_gbp_small_usd, 1.16 * 0.10, abs_tol=1e-12)

    eur_120_gbp_125 = replace(
        costs.EtfCostModel.ibkr_lse_ireland_ucits(
            settlement_currency="EUR",
            gbp_to_usd_rate=1.25,
            eur_to_usd_rate=1.20,
            fx_as_of="2026-12-31",
            half_spread_bps=0.0,
        ),
        impact_coeff=0.0,
    )
    c_eur_small_120, _, _ = eur_120_gbp_125.leg_cost_usd(
        500.0, daily_vol=0.01, adv_usd=50_000_000.0
    )
    assert math.isclose(c_eur_small_120, 1.25 * 1.20 + 0.16 * 1.25, abs_tol=1e-12)
    assert math.isclose(c_eur_small_120 - c_eur_small_usd, 1.25 * 0.10, abs_tol=1e-12)

    # C (fail-closed validation): missing FX, unused EUR FX, direct non-USD without FX, and
    # invalid FX types/values (0, negative, NaN, inf, bool, string) MUST ALL raise ValueError!
    for sc in ("USD", "GBP", "EUR"):
        with pytest.raises(ValueError, match="gbp_to_usd_rate"):
            costs.EtfCostModel.ibkr_lse_ireland_ucits(settlement_currency=sc)

    with pytest.raises(ValueError, match="eur_to_usd_rate"):
        costs.EtfCostModel.ibkr_lse_ireland_ucits(settlement_currency="EUR", gbp_to_usd_rate=1.25)

    for sc in ("USD", "GBP"):
        with pytest.raises(ValueError, match="eur_to_usd_rate"):
            costs.EtfCostModel.ibkr_lse_ireland_ucits(
                settlement_currency=sc, gbp_to_usd_rate=1.25, eur_to_usd_rate=1.10
            )

    for bad_fx in (0.0, -1.25, float("nan"), float("inf"), float("-inf"), True, False, "1.25"):
        with pytest.raises(ValueError, match="gbp_to_usd_rate"):
            costs.EtfCostModel.ibkr_lse_ireland_ucits(
                settlement_currency="USD",
                gbp_to_usd_rate=bad_fx,  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError, match="eur_to_usd_rate"):
            costs.EtfCostModel.ibkr_lse_ireland_ucits(
                settlement_currency="EUR",
                gbp_to_usd_rate=1.25,
                eur_to_usd_rate=bad_fx,  # type: ignore[arg-type]
            )

    # Direct EtfCostModel construction without explicit FX or with mismatched rates fails closed!
    with pytest.raises(ValueError, match="settlement_to_usd_rate"):
        costs.EtfCostModel(
            settlement_currency="GBP",
            min_commission_native=1.0,
            min_commission_usd=1.25,
            external_fee_currency="GBP",
            external_fee_to_usd_rate=1.25,
        )
    with pytest.raises(ValueError, match="external_fee_to_usd_rate"):
        costs.EtfCostModel(external_fee_currency="GBP")
    with pytest.raises(ValueError, match="必须与 settlement_to_usd_rate 一致"):
        costs.EtfCostModel(
            settlement_currency="GBP",
            settlement_to_usd_rate=1.25,
            external_fee_currency="GBP",
            external_fee_to_usd_rate=1.30,
            min_commission_native=1.0,
            min_commission_usd=1.25,
        )
    with pytest.raises(ValueError, match="min_commission_native"):
        costs.EtfCostModel(
            settlement_currency="GBP",
            settlement_to_usd_rate=1.25,
            external_fee_currency="GBP",
            external_fee_to_usd_rate=1.25,
            min_commission_usd=1.0,
        )
    with pytest.raises(ValueError, match="不一致"):
        costs.EtfCostModel(
            settlement_currency="GBP",
            settlement_to_usd_rate=1.25,
            external_fee_currency="GBP",
            external_fee_to_usd_rate=1.25,
            min_commission_native=1.0,
            min_commission_usd=1.0,
        )

    # D. Model identity: output_currency=="USD"; identical config -> identical SHA;
    # changing FX, fx_as_of, or settlement_currency changes SHA.
    usd_125 = replace(
        costs.EtfCostModel.ibkr_lse_ireland_ucits(
            settlement_currency="USD",
            gbp_to_usd_rate=1.25,
            fx_as_of="2026-12-31",
            half_spread_bps=0.0,
        ),
        impact_coeff=0.0,
    )
    gbp_125_diff_date = replace(gbp_125, fx_as_of="2027-01-02")
    crypto = costs.CryptoCostModel(use_maker=True, half_spread_bps=1.0, impact_coeff=0.0)
    mixed_gbp = costs.MixedCostModel.from_models(
        {"u1": crypto, "u2_gbp": gbp_125},
        default_key="u1",
        cash_model_key="u1",
        holding_model_key="u2_gbp",
    )
    assert crypto.config_dict()["output_currency"] == "USD"
    assert gbp_125.config_dict()["output_currency"] == "USD"
    assert mixed_gbp.config_dict()["output_currency"] == "USD"
    assert (
        len(
            {
                usd_125.config_sha256(),
                gbp_125.config_sha256(),
                gbp_135.config_sha256(),
                gbp_125_diff_date.config_sha256(),
                eur_110_gbp_125.config_sha256(),
                eur_120_gbp_125.config_sha256(),
            }
        )
        == 6
    )

    # E. MixedCostModel isolation (GBP-settled ETF + crypto): ETF buy & sell legs billed once each
    # in USD (NO GBP mixing, NO double charging); crypto leg pays ONLY crypto maker+spread in USD.
    mixed_execs = [
        costs.PeriodExecution(
            gross_return=0.002,
            invested_weight=0.5,
            idle_cash_weight=0.5,
            legs=(
                (
                    costs.TradeLeg(
                        0.05, adv_usd=50_000_000.0, daily_vol=0.01, cost_model_key="u2_gbp"
                    ),
                    costs.TradeLeg(
                        -0.05, adv_usd=50_000_000.0, daily_vol=0.01, cost_model_key="u2_gbp"
                    ),
                    costs.TradeLeg(0.05, adv_usd=50_000_000.0, daily_vol=0.03, cost_model_key="u1"),
                )
                if i == 0
                else ()
            ),
        )
        for i in range(6)
    ]
    sim_mixed = costs.simulate_cost_adjusted_returns(
        mixed_execs, mixed_gbp, capital_usd=10_000.0, periods_per_year=252.0
    )
    # 2 x $500 USD GBP-settled LSE legs = 2 * (£1.16 * 1.25) = $2.90 USD
    # + 1 x $500 USD crypto leg = $500 * (2 bps maker + 1 bps half-spread) = $0.15 USD -> $3.05 USD
    exp_mixed_p0_usd = 2.0 * (1.16 * 1.25) + 500.0 * 3.0e-4
    assert math.isclose(sim_mixed.exec_cost_returns[0] * 10_000.0, exp_mixed_p0_usd, abs_tol=1e-12)
    # Direct MixedCostModel.leg_cost_usd routing matches single-leg models identically
    # (verifies zero double charging across ETF and crypto legs).
    assert mixed_gbp.leg_cost_usd(
        500.0, daily_vol=0.01, adv_usd=50_000_000.0, cost_model_key="u2_gbp"
    ) == gbp_125.leg_cost_usd(500.0, daily_vol=0.01, adv_usd=50_000_000.0)
    assert mixed_gbp.leg_cost_usd(
        500.0, daily_vol=0.03, adv_usd=50_000_000.0, cost_model_key="u1"
    ) == crypto.leg_cost_usd(500.0, daily_vol=0.03, adv_usd=50_000_000.0)


def test_p66_09_lse_uk_tiered_currency_min_max_commission_bounds():
    """P66-09 regression: IBKR UK Tiered currency-native brokerage min/max bounds
    (USD 1.70/39.00, GBP 1.00/None, EUR 1.25/29.00), no US 1% cap, strict venue fee isolation."""
    from dataclasses import replace

    # Helper: brokerage-only models (zero spread, impact, exchange fee, clearing fee).
    usd_broker = replace(
        costs.EtfCostModel.ibkr_lse_ireland_ucits(
            settlement_currency="USD",
            gbp_to_usd_rate=1.25,
            pass_through_bps=0.0,
            pass_through_min_fee_gbp=0.0,
            clearing_fee_gbp=0.0,
            half_spread_bps=0.0,
        ),
        impact_coeff=0.0,
    )
    gbp_broker = replace(
        costs.EtfCostModel.ibkr_lse_ireland_ucits(
            settlement_currency="GBP",
            gbp_to_usd_rate=1.25,
            pass_through_bps=0.0,
            pass_through_min_fee_gbp=0.0,
            clearing_fee_gbp=0.0,
            half_spread_bps=0.0,
        ),
        impact_coeff=0.0,
    )
    eur_broker = replace(
        costs.EtfCostModel.ibkr_lse_ireland_ucits(
            settlement_currency="EUR",
            gbp_to_usd_rate=1.25,
            eur_to_usd_rate=1.10,
            pass_through_bps=0.0,
            pass_through_min_fee_gbp=0.0,
            clearing_fee_gbp=0.0,
            half_spread_bps=0.0,
        ),
        impact_coeff=0.0,
    )

    assert usd_broker.min_commission_native == 1.70
    assert usd_broker.max_commission_native == 39.00
    assert usd_broker.max_commission_pct is None
    assert gbp_broker.min_commission_native == 1.00
    assert gbp_broker.max_commission_native is None
    assert gbp_broker.max_commission_pct is None
    assert eur_broker.min_commission_native == 1.25
    assert eur_broker.max_commission_native == 29.00
    assert eur_broker.max_commission_pct is None

    # A. Minimum commission tests at notional_usd=$50 (1% = $0.50 MUST NOT depress UK minimums!):
    # USD: $1.70; GBP (1.25): £1.00 * 1.25 = $1.25; EUR (1.10): €1.25 * 1.10 = $1.375.
    c_usd_50, _, _ = usd_broker.leg_cost_usd(50.0, daily_vol=0.01, adv_usd=50_000_000.0)
    c_gbp_50, _, _ = gbp_broker.leg_cost_usd(50.0, daily_vol=0.01, adv_usd=50_000_000.0)
    c_eur_50, _, _ = eur_broker.leg_cost_usd(50.0, daily_vol=0.01, adv_usd=50_000_000.0)
    assert math.isclose(c_usd_50, 1.70, abs_tol=1e-12)
    assert math.isclose(c_gbp_50, 1.00 * 1.25, abs_tol=1e-12)
    assert math.isclose(c_eur_50, 1.25 * 1.10, abs_tol=1e-12)

    # B. Maximum commission tests (below / exact / above cap for USD & EUR; uncapped for GBP):
    # USD cap = USD 39.00 (5 bps break-even = $78,000 USD).
    for notional, expected in (
        (50_000.0, 25.00),  # strictly inside (min, max)
        (77_000.0, 38.50),  # just below cap
        (78_000.0, 39.00),  # exact cap
        (79_000.0, 39.00),  # just above cap -> capped at USD 39
        (200_000.0, 39.00),  # large order -> capped at USD 39
    ):
        got, _, _ = usd_broker.leg_cost_usd(notional, daily_vol=0.01, adv_usd=500_000_000.0)
        assert math.isclose(got, expected, abs_tol=1e-12)

    # EUR cap = EUR 29.00 (5 bps break-even = €58,000 = $63,800 USD at eur_to_usd_rate=1.10).
    for notional, expected in (
        (50_000.0, 25.00),  # inside (min, max)
        (60_000.0, 30.00),  # just below cap (€27.2727... * 1.10)
        (63_800.0, 29.00 * 1.10),  # exact cap (€29.00 * 1.10 = $31.90)
        (66_000.0, 29.00 * 1.10),  # just above cap -> capped at €29 * 1.10 = $31.90
        (200_000.0, 29.00 * 1.10),  # large order -> capped at €29 * 1.10 = $31.90
    ):
        got, _, _ = eur_broker.leg_cost_usd(notional, daily_vol=0.01, adv_usd=500_000_000.0)
        assert math.isclose(got, expected, abs_tol=1e-12)

    # GBP cap = None (uncapped): grows linearly at 5 bps across large orders!
    for notional, expected in (
        (50_000.0, 25.00),
        (200_000.0, 100.00),
        (1_000_000.0, 500.00),
    ):
        got, _, _ = gbp_broker.leg_cost_usd(notional, daily_vol=0.01, adv_usd=5_000_000_000.0)
        assert math.isclose(got, expected, abs_tol=1e-12)

    # C. Strict fee isolation: brokerage cap NEVER truncates LSE exchange, clearing, spread, impact!
    usd_full = costs.EtfCostModel.ibkr_lse_ireland_ucits(
        settlement_currency="USD", gbp_to_usd_rate=1.25, half_spread_bps=2.0
    )
    eur_full = costs.EtfCostModel.ibkr_lse_ireland_ucits(
        settlement_currency="EUR", gbp_to_usd_rate=1.25, eur_to_usd_rate=1.10, half_spread_bps=2.0
    )
    adv_big = 50_000_000.0
    n_big = 100_000.0
    exp_exch_big = max((n_big / 1.25) * 0.45e-4, 0.10) * 1.25  # $4.50 USD
    exp_clear_big = 0.06 * 1.25  # $0.075 USD
    exp_mkt_big = n_big * (2.0e-4 + 0.15 * 0.01 * math.sqrt(n_big / adv_big))

    c_usd_full_big, _, _ = usd_full.leg_cost_usd(n_big, daily_vol=0.01, adv_usd=adv_big)
    assert math.isclose(
        c_usd_full_big, 39.00 + exp_exch_big + exp_clear_big + exp_mkt_big, abs_tol=1e-12
    )
    c_eur_full_big, _, _ = eur_full.leg_cost_usd(n_big, daily_vol=0.01, adv_usd=adv_big)
    assert math.isclose(
        c_eur_full_big, 29.00 * 1.10 + exp_exch_big + exp_clear_big + exp_mkt_big, abs_tol=1e-12
    )

    # Small $50 trade with real LSE venue fees:
    # min broker $1.70 + min exchange $0.125 + clearing $0.075.
    usd_full_nomkt = replace(usd_full, half_spread_bps=0.0, impact_coeff=0.0)
    c_usd_full_50, _, _ = usd_full_nomkt.leg_cost_usd(50.0, daily_vol=0.01, adv_usd=adv_big)
    assert math.isclose(c_usd_full_50, 1.70 + 0.10 * 1.25 + 0.06 * 1.25, abs_tol=1e-12)

    # D. Configuration SHA stability & invalid max_commission_native rejection:
    usd_full_clone = costs.EtfCostModel.ibkr_lse_ireland_ucits(
        settlement_currency="USD", gbp_to_usd_rate=1.25, half_spread_bps=2.0
    )
    usd_custom_cap = costs.EtfCostModel.ibkr_lse_ireland_ucits(
        settlement_currency="USD",
        gbp_to_usd_rate=1.25,
        half_spread_bps=2.0,
        max_commission_native=50.0,
    )
    usd_uncapped = costs.EtfCostModel.ibkr_lse_ireland_ucits(
        settlement_currency="USD",
        gbp_to_usd_rate=1.25,
        half_spread_bps=2.0,
        max_commission_native=None,
    )
    gbp_uncapped = costs.EtfCostModel.ibkr_lse_ireland_ucits(
        settlement_currency="GBP", gbp_to_usd_rate=1.25, half_spread_bps=2.0
    )
    gbp_capped = costs.EtfCostModel.ibkr_lse_ireland_ucits(
        settlement_currency="GBP",
        gbp_to_usd_rate=1.25,
        half_spread_bps=2.0,
        max_commission_native=25.0,
    )
    assert usd_full.config_sha256() == usd_full_clone.config_sha256()
    assert gbp_uncapped.config_dict()["max_commission_native"] is None
    assert gbp_uncapped.config_dict()["max_commission_pct"] is None
    assert (
        len(
            {
                usd_full.config_sha256(),
                usd_custom_cap.config_sha256(),
                usd_uncapped.config_sha256(),
                gbp_uncapped.config_sha256(),
                gbp_capped.config_sha256(),
            }
        )
        == 5
    )

    for bad_max in (-1.0, True, False, float("nan"), float("inf"), float("-inf"), "39.0"):
        with pytest.raises(ValueError, match="max_commission_native"):
            costs.EtfCostModel.ibkr_lse_ireland_ucits(
                settlement_currency="USD",
                gbp_to_usd_rate=1.25,
                max_commission_native=bad_max,  # type: ignore[arg-type]
            )
    # Contradictory bound (max < min) fails closed.
    with pytest.raises(ValueError, match="max_commission_native"):
        costs.EtfCostModel.ibkr_lse_ireland_ucits(
            settlement_currency="USD",
            gbp_to_usd_rate=1.25,
            min_commission_native=1.70,
            max_commission_native=1.00,
        )

    # E. Backward compatibility (US 1% cap unchanged) & MixedCostModel single-charge isolation:
    us_fixed = replace(costs.EtfCostModel.ibkr_pro_fixed(half_spread_bps=0.0), impact_coeff=0.0)
    # US Fixed: $50 trade -> $1.00 min capped by US 1% cap = $0.50 (historical behavior preserved!).
    c_us_50, _, _ = us_fixed.leg_cost_usd(50.0, daily_vol=0.01, adv_usd=50_000_000.0)
    assert math.isclose(c_us_50, 0.50, abs_tol=1e-12)

    crypto = costs.CryptoCostModel(use_maker=True, half_spread_bps=1.0, impact_coeff=0.0)
    mixed = costs.MixedCostModel.from_models(
        {"u1": crypto, "u2_usd": usd_full, "u2_eur": eur_full},
        default_key="u1",
        cash_model_key="u1",
        holding_model_key="u2_usd",
    )
    assert mixed.leg_cost_usd(
        n_big, daily_vol=0.01, adv_usd=adv_big, cost_model_key="u2_eur"
    ) == eur_full.leg_cost_usd(n_big, daily_vol=0.01, adv_usd=adv_big)
    assert mixed.leg_cost_usd(
        50.0, daily_vol=0.01, adv_usd=adv_big, cost_model_key="u2_usd"
    ) == usd_full.leg_cost_usd(50.0, daily_vol=0.01, adv_usd=adv_big)
    assert mixed.leg_cost_usd(
        n_big, daily_vol=0.03, adv_usd=adv_big, cost_model_key="u1"
    ) == crypto.leg_cost_usd(n_big, daily_vol=0.03, adv_usd=adv_big)
