"""Tests for G4 dual-end transaction costs, tax drag, and capacity curves (Decision 0044)."""

from __future__ import annotations

import math
import random

import pytest

from sqp.research import costs


def test_ibkr_tiered_and_fixed_commission_edge_cases():
    tiered = costs.EtfCostModel.ibkr_pro_tiered(
        half_spread_bps=0.0,
        dividend_withholding_tax_rate=0.0,
    )
    # Remove impact to verify exact IBKR commission formula first.
    tiered_pure = costs.EtfCostModel(
        commission_plan="ibkr_pro_tiered",
        per_share_usd=0.0035,
        min_commission_usd=0.35,
        max_commission_pct=0.01,
        half_spread_bps=0.0,
        impact_coeff=0.0,
        dividend_withholding_tax_rate=0.0,
    )
    fixed_pure = costs.EtfCostModel(
        commission_plan="ibkr_pro_fixed",
        per_share_usd=0.005,
        min_commission_usd=1.00,
        max_commission_pct=0.01,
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
    assert tiered.name == "u2_ibkr_pro_tiered_tax0pct"


def test_crypto_cost_model_taker_maker_impact_and_adv_ceiling():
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
    # Exact check: 100k * (0.0007 + 0.15 * 0.03 * sqrt(0.01)) = 100k * (0.0007 + 0.00045) = $115
    assert math.isclose(c_t, 115.0, rel_tol=1e-12)

    # 2x cost multiplier doubles execution friction exactly.
    c_t2, _, _ = taker.leg_cost_usd(
        100_000.0, daily_vol=0.03, adv_usd=10_000_000.0, cost_multiplier=2.0
    )
    assert math.isclose(c_t2, 2.0 * c_t, rel_tol=1e-12)

    # Exceeding 5% ADV participation flags breach.
    _, br_big, _ = taker.leg_cost_usd(600_000.0, daily_vol=0.03, adv_usd=10_000_000.0)
    assert br_big is True


def test_etf_dividend_tax_0_vs_30_and_idle_cash_tbill_parking():
    n = 252
    rf_daily = 0.04 / 252.0
    # 50% invested in ETF earning +10% ann, 50% idle cash parked in T-bills.
    execs = [
        costs.PeriodExecution(
            gross_return=0.50 * (0.10 / 252.0),
            invested_weight=0.50,
            idle_cash_weight=0.50,
            risk_free_return=rf_daily,
            legs=(),
        )
        for _ in range(n)
    ]

    m0 = costs.EtfCostModel.ibkr_pro_tiered(
        dividend_withholding_tax_rate=0.0,
        dividend_yield_annual=0.014,
        park_idle_cash=True,
    )
    m30 = m0.with_tax_rate(0.30)
    m0_nopark = costs.EtfCostModel.ibkr_pro_tiered(
        dividend_withholding_tax_rate=0.0,
        dividend_yield_annual=0.014,
        park_idle_cash=False,
    )

    sim0 = costs.simulate_cost_adjusted_returns(
        execs, m0, capital_usd=100_000.0, periods_per_year=252.0
    )
    sim30 = costs.simulate_cost_adjusted_returns(
        execs, m30, capital_usd=100_000.0, periods_per_year=252.0
    )
    sim_np = costs.simulate_cost_adjusted_returns(
        execs, m0_nopark, capital_usd=100_000.0, periods_per_year=252.0
    )

    # Annual holding drag difference = 0.50 invested * 0.014 div * 0.30 tax = 0.0021 (21 bps/yr).
    drag_diff = sum(sim30.holding_drag_returns) - sum(sim0.holding_drag_returns)
    assert math.isclose(drag_diff, 0.50 * 0.014 * 0.30, rel_tol=1e-12)
    assert sum(sim0.net_total_returns) > sum(sim30.net_total_returns)

    # Idle-cash T-bill parking adds exactly 0.50 * 4% = 2.0%/yr.
    park_diff = sum(sim0.net_total_returns) - sum(sim_np.net_total_returns)
    assert math.isclose(park_diff, 0.50 * 0.04, rel_tol=1e-12)


def test_inverted_u_capacity_curve_small_cap_floor_and_large_cap_ceiling():
    """Fixed commissions create a left floor and market impact/ADV creates a right ceiling."""
    rng = random.Random(123)
    n = 504  # 2 trading years
    execs: list[costs.PeriodExecution] = []
    # Strategy trades 4 ETF legs weekly (every 5 trading days), modest gross alpha (~8%/yr, 8% vol).
    for i in range(n):
        gross = 0.08 / 252.0 + rng.gauss(0.0, 0.08 / math.sqrt(252.0))
        if i % 5 == 0:
            # 4 legs of 5% weight each on $20M ADV ETFs: $1k pays heavy fixed fee drag,
            # while $10M-$50M hit square-root impact and the 5% ADV ceiling.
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
    )
    curve = costs.build_capacity_curve(
        execs,
        model,
        periods_per_year=252.0,
        capital_grid_usd=(
            1_000.0,
            3_000.0,
            10_000.0,
            100_000.0,
            1_000_000.0,
            10_000_000.0,
            50_000_000.0,
        ),
        label="Synthetic U2 Test",
    )

    by_cap = {p.capital_usd: p for p in curve.points}
    # Left floor: $1,000 pays $0.50/leg (1% cap) * 4 legs = ~10%/yr drag -> NOT viable!
    assert by_cap[1_000.0].viable is False
    # Mid-cap sweet spot: $100k is cleanly viable with much higher Sharpe than both ends.
    assert by_cap[100_000.0].viable is True
    assert by_cap[100_000.0].sharpe_annual > by_cap[1_000.0].sharpe_annual
    assert by_cap[100_000.0].sharpe_annual > by_cap[50_000_000.0].sharpe_annual
    # Right ceiling: $50M breaches 5% ADV (5% * $50M = $2.5M > $1M = 5% of $20M ADV) -> NOT viable!
    assert by_cap[50_000_000.0].participation_breach_fraction > 0.0
    assert by_cap[50_000_000.0].viable is False

    assert curve.min_viable_capital_usd is not None and curve.min_viable_capital_usd > 1_000.0
    assert curve.max_capacity_usd is not None and curve.max_capacity_usd < 50_000_000.0
    assert curve.optimal_capital_range_usd is not None
    opt_lo, opt_hi = curve.optimal_capital_range_usd
    assert curve.min_viable_capital_usd <= opt_lo <= opt_hi <= curve.max_capacity_usd

    # Serialization & markdown formatting work cleanly.
    payload = curve.to_dict()
    assert payload["min_viable_capital_usd"] == curve.min_viable_capital_usd
    md = curve.format_markdown()
    assert "最小可行本金" in md and "最佳资金区间" in md and "最大容量上限" in md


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
    assert compared["tax_0pct"].points[1].cagr > compared["tax_30pct"].points[1].cagr


def test_compute_cagr_and_max_drawdown_handles_wipeout():
    cagr, mdd, ann_vol = costs.compute_cagr_and_max_drawdown(
        [0.1, -1.0, 0.05], periods_per_year=252.0
    )
    assert cagr == -1.0
    assert mdd == 1.0
    assert ann_vol > 0.0

    with pytest.raises(ValueError, match="至少需要 2 期"):
        costs.compute_cagr_and_max_drawdown([0.01], periods_per_year=252.0)
