"""Comprehensive & adversarial unit tests for G6 paper-trading engine (`sqp.paper`).

Covers:
1. Conservative market & strict trade-through limit fill simulation, strict causal separation
   between opening-known depth (`bar_start`) and bar-interval volume (`bar_end`), and expiry
   boundaries (Round 50 P1 regression suite).
2. Dual-mode (`cash_and_holdings` / `perp_margin`) accounting & exact equity reconciliation.
3. Pre-committed stop conditions, mandatory protocol-validated CUSUM (Round 50 P2-1),
   pre-committed rebalance schedule & completion rules (Round 50 P2-2), and irreversible latch.
4. Exact Student-t 95% critical values & deterministic E5 adjudication.
5. Append-only SHA-256 hash-chained private store & tampering defenses.
6. Rule-3-clean CLI `sqp paper evaluate` exit codes and zero numerical leak.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from sqp import cli, paper, storage
from sqp.research import calendar, gates, verdict

_COMMIT_40 = "a" * 40


def _utc(y: int, m: int, d: int, hh: int = 0, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=UTC)


def _u2_cusum(*, warn_h: float = 14.0, retire_h: float = 20.0) -> gates.CusumSpec:
    return gates.CusumSpec(
        baseline_sharpe_annual=1.0,
        periods_per_year=252.0,
        warn_h=warn_h,
        retire_h=retire_h,
        haircut=0.5,
        slack_fraction=0.5,
    )


def _u1_cusum(*, warn_h: float = 14.0, retire_h: float = 20.0) -> gates.CusumSpec:
    return gates.CusumSpec(
        baseline_sharpe_annual=1.0,
        periods_per_year=365.0,
        warn_h=warn_h,
        retire_h=retire_h,
        haircut=0.5,
        slack_fraction=0.5,
    )


def _bar(
    *,
    symbol: str = "BTCUSDT",
    start: datetime,
    hours: int = 1,
    op: float = 100.0,
    hi: float = 102.0,
    lo: float = 98.0,
    cl: float = 101.0,
    vol: float = 1000.0,
    tradable: bool = True,
    bid: float | None = None,
    ask: float | None = None,
    bid_size: float | None = None,
    ask_size: float | None = None,
    half_spread_bps: float = 0.0,
) -> paper.ExecutionBar:
    return paper.ExecutionBar(
        symbol=symbol,
        bar_start=start,
        bar_end=start + timedelta(hours=hours),
        open_price=op,
        high_price=hi,
        low_price=lo,
        close_price=cl,
        volume_base=vol,
        tradable=tradable,
        bid_price=bid,
        ask_price=ask,
        bid_size_base=bid_size,
        ask_size_base=ask_size,
        half_spread_bps=half_spread_bps,
    )


# --- 1. Conservative Fill Simulator & Round 50 P1 Causal Volume Separation ---


def test_market_fill_interval_causality_and_adverse_pricing() -> None:
    t0 = _utc(2027, 2, 1, 0, 0)
    t1 = _utc(2027, 2, 1, 1, 0)
    t2 = _utc(2027, 2, 1, 2, 0)
    t3 = _utc(2027, 2, 1, 3, 0)

    # Bar 0 started BEFORE decision_time (00:30) and must never be used.
    # Bar 1 has no opening depth -> interval fill executes at bar_end (t2) using conservative
    # max(open, close) for buy.
    bars = [
        _bar(start=t0, op=90.0, hi=95.0, lo=89.0, cl=94.0, vol=5000.0),
        _bar(start=t1, op=100.0, hi=103.0, lo=99.0, cl=102.0, vol=5000.0, half_spread_bps=2.0),
        _bar(start=t2, op=105.0, hi=106.0, lo=104.0, cl=105.0, vol=5000.0, half_spread_bps=2.0),
    ]
    buy_intent = paper.FillIntent(
        intent_id="m-buy-1",
        symbol="BTCUSDT",
        side="buy",
        execution_style="market",
        quantity=10.0,
        decision_time=_utc(2027, 2, 1, 0, 30),
        reference_price=100.0,
        valid_until=t3,
        expected_slippage_bps=6.0,
        fee_rate=0.0005,
        max_participation_rate=0.05,
    )
    res = paper.simulate_fill(buy_intent, bars, adverse_impact_bps=3.0)
    assert res.status == "filled"
    assert len(res.events) == 1
    ev = res.events[0]
    assert ev.fill_time == t2  # interval fill using volume_base is knowable only at bar_end
    expected_px = 102.0 * (1.0 + 2.0 / 10_000.0) * (1.0 + 3.0 / 10_000.0)
    assert math.isclose(ev.fill_price, expected_px, rel_tol=1e-12)
    assert res.realized_slippage_bps is not None
    assert math.isclose(res.realized_slippage_bps, (expected_px - 100.0) / 100.0 * 10_000.0)
    assert math.isclose(ev.fee_usd, 10.0 * expected_px * 0.0005, rel_tol=1e-12)

    # Opening instant sell with explicit BBO + bid_size executes at bar_start (t1).
    bbo_bars = [
        _bar(
            start=t1,
            op=100.0,
            hi=101.0,
            lo=99.0,
            cl=100.0,
            vol=1000.0,
            bid=99.95,
            ask=100.05,
            bid_size=10.0,
            ask_size=10.0,
        )
    ]
    sell_intent = paper.FillIntent(
        intent_id="m-sell-1",
        symbol="BTCUSDT",
        side="sell",
        execution_style="market",
        quantity=5.0,
        decision_time=t1,
        reference_price=100.0,
        valid_until=t1,  # expires right at open; opening touch still valid!
        fee_rate=0.0005,
    )
    sres = paper.simulate_fill(sell_intent, bbo_bars, adverse_impact_bps=1.0)
    assert sres.status == "filled"
    assert sres.events[0].fill_time == t1
    expected_sell_px = 99.95 * (1.0 - 1.0 / 10_000.0)
    assert math.isclose(sres.events[0].fill_price, expected_sell_px, rel_tol=1e-12)
    assert sres.realized_slippage_bps is not None and sres.realized_slippage_bps > 5.0

    # Mutually exclusive BBO and half_spread_bps; opening sizes require BBO prices.
    with pytest.raises(ValueError, match="双重计价"):
        _bar(start=t1, bid=99.9, ask=100.1, half_spread_bps=2.0)
    with pytest.raises(ValueError, match="bid_price"):
        _bar(start=t1, bid_size=10.0, ask_size=10.0)


def test_p1_expiry_boundaries_and_zero_future_volume_dependence() -> None:
    """Round 50 P1 regression: expiry at open / mid-bar / close and future-volume invariance."""
    t_open = _utc(2027, 2, 1, 9, 0)
    t_mid = _utc(2027, 2, 1, 9, 1)
    t_close = _utc(2027, 2, 1, 10, 0)

    bar_ohlcv_only = _bar(
        symbol="BTCUSDT",
        start=t_open,
        hours=1,
        op=100.0,
        hi=102.0,
        lo=99.0,
        cl=101.0,
        vol=1000.0,
    )

    # 1. Exact reviewer reproducer: 09:00 decision, 09:01 expiry, 09:00-10:00 bar (no open depth).
    # Must NOT use full-bar volume -> unfilled.
    for expiry in (t_open, t_mid):
        intent = paper.FillIntent(
            intent_id=f"m-exp-{expiry.minute}",
            symbol="BTCUSDT",
            side="buy",
            execution_style="market",
            quantity=20.0,
            decision_time=t_open,
            reference_price=100.0,
            valid_until=expiry,
            max_participation_rate=0.05,
        )
        res = paper.simulate_fill(intent, [bar_ohlcv_only])
        assert res.status == "unfilled"
        assert res.filled_quantity == 0.0
        assert res.unfilled_reason == "window_expired_before_bar_close"

    # 2. Expiry equals bar_end (10:00): entire bar lies in window -> fills at 10:00 (bar_end).
    intent_close = paper.FillIntent(
        intent_id="m-exp-close",
        symbol="BTCUSDT",
        side="buy",
        execution_style="market",
        quantity=20.0,
        decision_time=t_open,
        reference_price=100.0,
        valid_until=t_close,
        max_participation_rate=0.05,
    )
    res_close = paper.simulate_fill(intent_close, [bar_ohlcv_only])
    assert res_close.status == "filled"
    assert res_close.events[0].fill_time == t_close
    assert res_close.events[0].fill_price == 101.0  # max(open=100, close=101)

    # 3. Same opening BBO+size (ask_size=8.0) with radically different future bar volume & close:
    # Opening fill at valid_until=09:00 or 09:01 MUST be 100% invariant to future bar volume/close!
    bar_low_vol = _bar(
        symbol="BTCUSDT",
        start=t_open,
        hours=1,
        op=100.0,
        hi=101.0,
        lo=99.0,
        cl=100.2,
        vol=10.0,
        bid=99.9,
        ask=100.1,
        bid_size=8.0,
        ask_size=8.0,
    )
    bar_huge_vol = _bar(
        symbol="BTCUSDT",
        start=t_open,
        hours=1,
        op=100.0,
        hi=120.0,
        lo=80.0,
        cl=115.0,
        vol=10_000_000.0,
        bid=99.9,
        ask=100.1,
        bid_size=8.0,
        ask_size=8.0,
    )
    for expiry in (t_open, t_mid):
        open_intent = paper.FillIntent(
            intent_id="m-open-depth",
            symbol="BTCUSDT",
            side="buy",
            execution_style="market",
            quantity=25.0,
            decision_time=t_open,
            reference_price=100.0,
            valid_until=expiry,
            max_participation_rate=0.05,
        )
        r_low = paper.simulate_fill(open_intent, [bar_low_vol])
        r_huge = paper.simulate_fill(open_intent, [bar_huge_vol])
        assert r_low.status == "partial"
        assert r_low.filled_quantity == 8.0
        assert r_low.events == r_huge.events
        assert r_low.events[0].fill_time == t_open
        assert r_low.events[0].fill_price == 100.1

    # 4. Opening limit gap-through:
    # (a) With opening depth (ask=95 < limit=99, ask_size=6) and valid_until=09:00 -> fills 6 at
    #     09:00 at conservative limit=99, 100% invariant to future volume_base.
    lim_bar_small = _bar(
        symbol="SPY",
        start=t_open,
        hours=1,
        op=95.0,
        hi=96.0,
        lo=94.0,
        cl=95.5,
        vol=10.0,
        bid=94.9,
        ask=95.0,
        bid_size=6.0,
        ask_size=6.0,
    )
    lim_bar_huge = _bar(
        symbol="SPY",
        start=t_open,
        hours=1,
        op=95.0,
        hi=99.5,
        lo=90.0,
        cl=99.0,
        vol=10_000_000.0,
        bid=94.9,
        ask=95.0,
        bid_size=6.0,
        ask_size=6.0,
    )
    lim_open_intent = paper.FillIntent(
        intent_id="l-open-gap",
        symbol="SPY",
        side="buy",
        execution_style="limit",
        quantity=10.0,
        decision_time=t_open,
        reference_price=100.0,
        limit_price=99.0,
        valid_until=t_mid,
    )
    rl1 = paper.simulate_fill(lim_open_intent, [lim_bar_small])
    rl2 = paper.simulate_fill(lim_open_intent, [lim_bar_huge])
    assert rl1.status == "partial"
    assert rl1.filled_quantity == 6.0
    assert rl1.events == rl2.events
    assert rl1.events[0].fill_time == t_open
    assert rl1.events[0].fill_price == 99.0

    # (b) Without opening depth: opening gap (op=95 < limit=99) CANNOT fill before bar_end!
    gap_no_depth = _bar(
        symbol="SPY", start=t_open, hours=1, op=95.0, hi=96.0, lo=94.0, cl=95.5, vol=1000.0
    )
    r_no_depth_exp = paper.simulate_fill(lim_open_intent, [gap_no_depth])
    assert r_no_depth_exp.status == "unfilled"
    assert r_no_depth_exp.unfilled_reason == "window_expired_before_bar_close"

    lim_close_intent = paper.FillIntent(
        intent_id="l-open-gap-close",
        symbol="SPY",
        side="buy",
        execution_style="limit",
        quantity=10.0,
        decision_time=t_open,
        reference_price=100.0,
        limit_price=99.0,
        valid_until=t_close,
    )
    r_no_depth_ok = paper.simulate_fill(lim_close_intent, [gap_no_depth])
    assert r_no_depth_ok.status == "filled"
    assert r_no_depth_ok.events[0].fill_time == t_close
    assert r_no_depth_ok.events[0].fill_price == 99.0


def test_limit_fill_requires_strict_trade_through_and_no_gap_improvement() -> None:
    t1 = _utc(2027, 2, 1, 1, 0)
    t2 = _utc(2027, 2, 1, 2, 0)
    t3 = _utc(2027, 2, 1, 3, 0)

    # Buy limit at 99.0: touching low == 99.0 MUST NOT fill; strict low < 99.0 fills at 99.0.
    buy_limit = paper.FillIntent(
        intent_id="l-buy-1",
        symbol="SPY",
        side="buy",
        execution_style="limit",
        quantity=10.0,
        decision_time=t1,
        reference_price=100.0,
        limit_price=99.0,
        valid_until=t2,
    )
    touch_only = [_bar(symbol="SPY", start=t1, op=100.0, hi=101.0, lo=99.0, cl=100.0, vol=1000.0)]
    r_touch = paper.simulate_fill(buy_limit, touch_only)
    assert r_touch.status == "unfilled"
    assert r_touch.unfilled_reason == "limit_not_strictly_crossed"
    assert r_touch.events == ()

    crossed = [_bar(symbol="SPY", start=t1, op=100.0, hi=101.0, lo=98.99, cl=100.0, vol=1000.0)]
    r_cross = paper.simulate_fill(buy_limit, crossed)
    assert r_cross.status == "filled"
    assert r_cross.events[0].fill_price == 99.0
    assert r_cross.events[0].fill_time == t2

    # Sell limit at 102.0: touching high == 102.0 must not fill;
    # bar ending past valid_until is ignored.
    sell_limit = paper.FillIntent(
        intent_id="l-sell-1",
        symbol="SPY",
        side="sell",
        execution_style="limit",
        quantity=10.0,
        decision_time=t1,
        reference_price=100.0,
        limit_price=102.0,
        valid_until=t2,
    )
    bars = [
        _bar(symbol="SPY", start=t1, op=100.0, hi=102.0, lo=99.5, cl=101.0, vol=1000.0),
        _bar(symbol="SPY", start=t2, op=101.0, hi=105.0, lo=100.5, cl=104.0, vol=1000.0),
    ]
    r_sell = paper.simulate_fill(sell_limit, bars)
    assert r_sell.status == "unfilled"

    sell_limit_ext = paper.FillIntent(
        intent_id="l-sell-2",
        symbol="SPY",
        side="sell",
        execution_style="limit",
        quantity=10.0,
        decision_time=t1,
        reference_price=100.0,
        limit_price=102.0,
        valid_until=t3,
    )
    r_sell_ok = paper.simulate_fill(sell_limit_ext, bars)
    assert r_sell_ok.status == "filled"
    assert r_sell_ok.events[0].fill_price == 102.0
    assert r_sell_ok.events[0].fill_time == t3


def test_participation_cap_partial_fills_halted_skip_min_notional_and_cycle_aggregation() -> None:
    t1 = _utc(2027, 2, 1, 1, 0)
    t2 = _utc(2027, 2, 1, 2, 0)
    t3 = _utc(2027, 2, 1, 3, 0)

    bars = [
        _bar(start=t1, op=100.0, hi=101.0, lo=99.0, cl=100.0, vol=1000.0, tradable=False),
        _bar(start=t2, op=100.1, hi=101.0, lo=100.0, cl=100.1, vol=100.0),  # 5% cap = 5 units
        _bar(start=t3, op=100.3, hi=101.0, lo=100.0, cl=100.3, vol=60.0),  # 5% cap = 3 units
    ]
    intent = paper.FillIntent(
        intent_id="p-1",
        symbol="BTCUSDT",
        side="buy",
        execution_style="market",
        quantity=10.0,
        decision_time=t1,
        reference_price=100.0,
        expected_slippage_bps=20.0,
        fee_rate=0.0005,
        min_fee_usd=0.35,
        max_fee_rate=0.01,
        min_trade_notional=10.0,
        max_participation_rate=0.05,
    )
    res = paper.simulate_fill(intent, bars)
    assert res.status == "partial"
    assert len(res.events) == 2
    assert math.isclose(res.filled_quantity, 8.0)
    assert math.isclose(res.remaining_quantity, 2.0)
    assert math.isclose(res.fill_ratio, 0.8)
    # Reference-notional weighted slippage: (500 * 10bps + 300 * 30bps) / 800 = 17.5 bps.
    assert res.realized_slippage_bps is not None
    assert math.isclose(res.realized_slippage_bps, 17.5, rel_tol=1e-9)

    cyc = paper.aggregate_cycle_slippage([res], cycle_id="C-001", as_of_date="2027-02-01")
    assert cyc.filled_intent_count == 1
    assert cyc.unfilled_intent_count == 0
    assert cyc.realized_slippage_bps is not None
    assert math.isclose(cyc.realized_slippage_bps, 17.5, rel_tol=1e-9)
    assert cyc.excess_slippage_bps is not None
    assert math.isclose(cyc.excess_slippage_bps, -2.5, rel_tol=1e-9)

    tiny = paper.FillIntent(
        intent_id="tiny-1",
        symbol="BTCUSDT",
        side="buy",
        execution_style="market",
        quantity=0.05,
        decision_time=t2,
        reference_price=100.0,
        min_trade_notional=10.0,
    )
    r_tiny = paper.simulate_fill(tiny, bars[1:])
    assert r_tiny.status == "rejected_min_notional"
    assert r_tiny.filled_quantity == 0.0


# --- 2. Portfolio Accounting & Exact Equity Reconciliation ---


def test_portfolio_cash_and_holdings_exact_reconciliation_and_guards() -> None:
    t0 = _utc(2027, 2, 1, 0, 0)
    t1 = _utc(2027, 2, 2, 0, 0)
    t2 = _utc(2027, 2, 3, 0, 0)

    port = paper.PaperPortfolio(
        initial_cash_usd=10_000.0,
        start_time_utc=t0,
        accounting_mode="cash_and_holdings",
    )
    buy_ev = paper.FillEvent(
        intent_id="i1",
        symbol="SPY",
        side="buy",
        execution_style="market",
        fill_time=_utc(2027, 2, 1, 14, 30),
        quantity=50.0,
        fill_price=100.0,
        reference_price=100.0,
        notional_usd=5000.0,
        reference_notional_usd=5000.0,
        fee_usd=1.0,
        slippage_bps=0.0,
    )
    s1 = port.step_period(as_of_utc=t1, fills=[buy_ev], mark_prices={"SPY": 102.0})
    assert s1.reconciliation_ok
    assert math.isclose(s1.equity_usd, 10_099.0, abs_tol=1e-9)
    assert math.isclose(s1.reconciliation_diff_usd, 0.0, abs_tol=1e-9)

    sell_ev = paper.FillEvent(
        intent_id="i2",
        symbol="SPY",
        side="sell",
        execution_style="market",
        fill_time=_utc(2027, 2, 2, 14, 30),
        quantity=20.0,
        fill_price=103.0,
        reference_price=102.0,
        notional_usd=2060.0,
        reference_notional_usd=2040.0,
        fee_usd=1.0,
        slippage_bps=-98.0392,
    )
    s2 = port.step_period(
        as_of_utc=t2,
        fills=[sell_ev],
        mark_prices={"SPY": 104.0},
        cashflows_usd=12.5,
    )
    assert s2.reconciliation_ok
    assert math.isclose(s2.reconciliation_diff_usd, 0.0, abs_tol=1e-9)
    # Prev eq 10099 + holding 50*(104-102)=+100 + sell -20*(104-103)=-20
    # - fee 1 + div 12.5 = 10190.5
    assert math.isclose(s2.equity_usd, 10_190.5, abs_tol=1e-9)

    snap_before = _portfolio_state_snapshot(port)
    with pytest.raises(ValueError, match=r"missing_mark_price.*SPY"):
        port.step_period(as_of_utc=_utc(2027, 2, 4, 0, 0), fills=[], mark_prices={})
    assert _portfolio_state_snapshot(port) == snap_before

    s3 = port.step_period(as_of_utc=_utc(2027, 2, 4, 0, 0), fills=[], mark_prices={"SPY": 105.0})
    assert s3.reconciliation_ok
    assert math.isclose(s3.reconciliation_diff_usd, 0.0, abs_tol=1e-9)
    assert math.isclose(s3.equity_usd, 10_220.5, abs_tol=1e-9)


def test_portfolio_perp_margin_long_short_flip_funding_and_bust() -> None:
    t0 = _utc(2027, 2, 1, 0, 0)
    t1 = _utc(2027, 2, 2, 0, 0)
    t2 = _utc(2027, 2, 3, 0, 0)
    t3 = _utc(2027, 2, 4, 0, 0)

    port = paper.PaperPortfolio(
        initial_cash_usd=1_000.0,
        start_time_utc=t0,
        accounting_mode="perp_margin",
    )
    open_long = paper.FillEvent(
        intent_id="p1",
        symbol="BTCUSDT",
        side="buy",
        execution_style="market",
        fill_time=_utc(2027, 2, 1, 1, 0),
        quantity=10.0,
        fill_price=100.0,
        reference_price=100.0,
        notional_usd=1000.0,
        reference_notional_usd=1000.0,
        fee_usd=0.5,
        slippage_bps=0.0,
    )
    s1 = port.step_period(
        as_of_utc=t1, fills=[open_long], mark_prices={"BTCUSDT": 105.0}, cashflows_usd=2.0
    )
    assert s1.reconciliation_ok
    assert math.isclose(s1.equity_usd, 1051.5, abs_tol=1e-9)

    flip_short = paper.FillEvent(
        intent_id="p2",
        symbol="BTCUSDT",
        side="sell",
        execution_style="market",
        fill_time=_utc(2027, 2, 2, 1, 0),
        quantity=15.0,
        fill_price=106.0,
        reference_price=105.0,
        notional_usd=1590.0,
        reference_notional_usd=1575.0,
        fee_usd=0.8,
        slippage_bps=-95.238,
    )
    s2 = port.step_period(
        as_of_utc=t2, fills=[flip_short], mark_prices={"BTCUSDT": 102.0}, cashflows_usd=-1.0
    )
    assert s2.reconciliation_ok
    assert math.isclose(s2.reconciliation_diff_usd, 0.0, abs_tol=1e-9)
    assert math.isclose(s2.equity_usd, 1079.7, abs_tol=1e-9)

    s3 = port.step_period(as_of_utc=t3, fills=[], mark_prices={"BTCUSDT": 400.0})
    assert s3.account_bust
    assert s3.drawdown_pct == 1.0
    with pytest.raises(RuntimeError, match="爆仓停机"):
        port.step_period(as_of_utc=_utc(2027, 2, 5, 0, 0), fills=[], mark_prices={"BTCUSDT": 100.0})


# --- 3. Mandatory CUSUM (Round 50 P2-1), Stop Conditions & Irreversible Latch ---


def test_stop_conditions_mandatory_cusum_strictness_and_irreversible_latch() -> None:
    proto = verdict.load_protocol_spec()

    # Missing/None cusum_spec MUST be rejected (Round 50 P2-1).
    with pytest.raises(ValueError, match="cusum_spec"):
        paper.StopConditionsSpec(
            strategy_id="s-no-cusum",
            universe="U2",
            return_basis="excess_over_risk_free",
            expected_annual_vol=0.10,
            cusum_spec=None,  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="cusum_spec"):
        paper.StopConditionsSpec.from_dict(
            {
                "strategy_id": "s-no-cusum",
                "universe": "U2",
                "return_basis": "excess_over_risk_free",
                "expected_annual_vol": 0.10,
                "cusum_spec": None,
            }
        )

    # Cannot loosen CUSUM haircut below 0.50 or warn_h > 0.70 * retire_h.
    loose_haircut = paper.StopConditionsSpec(
        strategy_id="s-loose-hc",
        universe="U2",
        return_basis="excess_over_risk_free",
        expected_annual_vol=0.10,
        cusum_spec=gates.CusumSpec(
            baseline_sharpe_annual=1.0,
            periods_per_year=252.0,
            warn_h=7.0,
            retire_h=10.0,
            haircut=0.25,
            slack_fraction=0.5,
        ),
    )
    with pytest.raises(ValueError, match="haircut"):
        paper.validate_stop_conditions(loose_haircut, proto)

    loose_warn_ratio = paper.StopConditionsSpec(
        strategy_id="s-loose-wr",
        universe="U2",
        return_basis="excess_over_risk_free",
        expected_annual_vol=0.10,
        cusum_spec=gates.CusumSpec(
            baseline_sharpe_annual=1.0,
            periods_per_year=252.0,
            warn_h=8.0,
            retire_h=10.0,
            haircut=0.5,
            slack_fraction=0.5,
        ),
    )
    with pytest.raises(ValueError, match="warn_h"):
        paper.validate_stop_conditions(loose_warn_ratio, proto)

    # Cannot loosen 3.5 sigma drawdown cap or max_reconciliation_errors > 0.
    loose_dd = paper.StopConditionsSpec(
        strategy_id="s-loose",
        universe="U2",
        return_basis="excess_over_risk_free",
        expected_annual_vol=0.10,
        cusum_spec=_u2_cusum(),
        hard_drawdown_cap_sigma=4.0,
    )
    with pytest.raises(ValueError, match="不能宽松"):
        paper.validate_stop_conditions(loose_dd, proto)

    with pytest.raises(ValueError, match="max_reconciliation_errors"):
        paper.StopConditionsSpec(
            strategy_id="s-bad-recon",
            universe="U2",
            return_basis="excess_over_risk_free",
            expected_annual_vol=0.10,
            cusum_spec=_u2_cusum(),
            max_reconciliation_errors=1,
        )

    spec = paper.StopConditionsSpec(
        strategy_id="s-ok",
        universe="U2",
        return_basis="excess_over_risk_free",
        expected_annual_vol=0.10,
        cusum_spec=_u2_cusum(warn_h=7.0, retire_h=10.0),
        hard_drawdown_cap_sigma=3.0,
        max_daily_loss_pct=0.04,
    )
    sha1 = spec.spec_sha256()
    assert sha1 == paper.StopConditionsSpec.from_dict(spec.to_dict()).spec_sha256()

    mon = paper.StopMonitor(spec, proto)
    c1 = mon.check_step(
        as_of_utc=_utc(2027, 2, 1),
        period_net_return=0.005,
        period_excess_return=0.005,
        drawdown_pct=0.01,
    )
    assert not c1.halted

    c2 = mon.check_step(
        as_of_utc=_utc(2027, 2, 2),
        period_net_return=-0.05,
        period_excess_return=-0.05,
        drawdown_pct=0.31,
    )
    assert c2.halted
    assert c2.hard_stop_triggered
    assert "daily_loss_breach" in c2.hard_stop_reasons
    assert "hard_drawdown_sigma_breach" in c2.hard_stop_reasons

    # Subsequent healthy day cannot un-halt the monitor.
    c3 = mon.check_step(
        as_of_utc=_utc(2027, 2, 3),
        period_net_return=0.02,
        period_excess_return=0.02,
        drawdown_pct=0.0,
    )
    assert c3.halted
    assert not c3.hard_stop_triggered


def test_cusum_warn_and_retired_transitions_in_monitor_and_e5() -> None:
    """Round 50 P2-1 regression: CUSUM warn -> warn_extend, CUSUM retired -> fail."""
    nyse_days = list(
        calendar.expected_segment_dates(
            "nyse_trading_days", date(2027, 2, 1), date(2027, 6, 30), frequency="daily"
        )
    )[:63]
    sched = list(
        paper.scheduled_rebalance_dates("nyse_trading_days", nyse_days[0], nyse_days[-1], "weekly")
    )
    rf = [0.0001] * 63
    cycles = [
        paper.CycleSlippageRecord(
            cycle_id=f"U2-W{i}",
            as_of_date=d,
            executed_notional_usd=5000.0,
            realized_slippage_bps=1.0,
            budgeted_slippage_bps=3.0,
            fill_ratio=1.0,
            cycle_kind="scheduled",
        )
        for i, d in enumerate(sched)
    ]

    # Mild positive series first 53 days, then steady small drawdown last 10 days so t_hac stays
    # > -1.28 while CUSUM statistic crosses warn_h (6.0) without hitting retire_h (10.0).
    rets_warn = [0.0008 if i % 2 == 0 else -0.0002 for i in range(53)] + [-0.0055] * 10
    eq = 10_000.0
    curve_warn = []
    for r in rets_warn:
        eq *= 1.0 + r
        curve_warn.append(eq)
    spec_warn = paper.StopConditionsSpec(
        strategy_id="u2-cusum-warn",
        universe="U2",
        return_basis="excess_over_risk_free",
        expected_annual_vol=0.12,
        cusum_spec=_u2_cusum(warn_h=6.0, retire_h=10.0),
        rebalance_cadence="weekly",
    )
    v_warn = paper.evaluate_paper_e5(
        stop_spec=spec_warn,
        trading_dates=nyse_days,
        period_net_returns=rets_warn,
        equity_curve=curve_warn,
        initial_equity_usd=10_000.0,
        cycle_slippages=cycles,
        risk_free_returns=rf,
    )
    assert v_warn.cusum_state == "warn"
    assert v_warn.status == "warn_extend"
    assert not v_warn.e5_eligible
    assert "cusum_warn" in v_warn.warn_reasons

    # Deeper drift crosses retire_h -> hard fail with cusum_retired.
    spec_retire = paper.StopConditionsSpec(
        strategy_id="u2-cusum-retire",
        universe="U2",
        return_basis="excess_over_risk_free",
        expected_annual_vol=0.12,
        cusum_spec=_u2_cusum(warn_h=4.0, retire_h=6.0),
        rebalance_cadence="weekly",
    )
    v_ret = paper.evaluate_paper_e5(
        stop_spec=spec_retire,
        trading_dates=nyse_days,
        period_net_returns=rets_warn,
        equity_curve=curve_warn,
        initial_equity_usd=10_000.0,
        cycle_slippages=cycles,
        risk_free_returns=rf,
    )
    assert v_ret.cusum_state == "retired"
    assert v_ret.status == "fail"
    assert "cusum_retired" in v_ret.fail_reasons


# --- 4. Exact Student-t Critical Values & Deterministic E5 Evaluator ---


def test_student_t_critical_95_matches_textbook_values() -> None:
    expected = {
        1: 12.7062047364,
        2: 4.3026527299,
        5: 2.5705818366,
        10: 2.2281388520,
        25: 2.0595385528,
        100: 1.9839715184,
        1000: 1.9623390808,
        20000: 1.9600826,
    }
    for df, ref in expected.items():
        got = paper.student_t_critical_95(df)
        assert math.isclose(got, ref, abs_tol=1e-6), f"df={df}: got {got}, want {ref}"


def _build_synthetic_returns(
    n: int, *, mean: float, sd: float, seed: int
) -> tuple[list[float], list[float]]:
    rng = random.Random(seed)
    rets = [max(-0.02, min(0.03, rng.gauss(mean, sd))) for _ in range(n)]
    eq = 10_000.0
    curve: list[float] = []
    for r in rets:
        eq *= 1.0 + r
        curve.append(eq)
    return rets, curve


def test_e5_u2_pass_pending_fail_fast_calendar_slippage_and_p2_rebalance_rules() -> None:
    nyse_days = list(
        calendar.expected_segment_dates(
            "nyse_trading_days", date(2027, 2, 1), date(2027, 6, 30), frequency="daily"
        )
    )
    days_63 = nyse_days[:63]
    sched_u2 = list(
        paper.scheduled_rebalance_dates("nyse_trading_days", days_63[0], days_63[-1], "weekly")
    )
    assert len(sched_u2) >= 12
    spec_u2 = paper.StopConditionsSpec(
        strategy_id="u2-core",
        universe="U2",
        return_basis="excess_over_risk_free",
        expected_annual_vol=0.12,
        cusum_spec=_u2_cusum(),
        rebalance_cadence="weekly",
    )
    rets, curve = _build_synthetic_returns(63, mean=0.0008, sd=0.005, seed=7)
    rf = [0.0001] * 63

    def _complete_u2_cycles(
        sched_dates: list[date],
        executed_prefix: list[paper.CycleSlippageRecord],
    ) -> list[paper.CycleSlippageRecord]:
        covered = {c.as_of_date for c in executed_prefix if c.cycle_kind == "scheduled"}
        holds = [
            paper.CycleSlippageRecord(
                cycle_id=f"U2-HOLD-{d.isoformat()}",
                as_of_date=d,
                cycle_kind="scheduled",
                outcome="no_trade_hold",
            )
            for d in sched_dates
            if d not in covered
        ]
        return [*executed_prefix, *holds]

    cycles_6_exec = [
        paper.CycleSlippageRecord(
            cycle_id=f"U2-C{i}",
            as_of_date=sched_u2[i],
            executed_notional_usd=5000.0,
            realized_slippage_bps=1.2 + 0.1 * (i % 3),
            budgeted_slippage_bps=3.0,
            fill_ratio=1.0,
            cycle_kind="scheduled",
        )
        for i in range(6)
    ]
    cycles_6 = _complete_u2_cycles(sched_u2, cycles_6_exec)

    # 1. Healthy U2 (63 NYSE days + 6 executed scheduled + remaining no_trade_hold) -> pass.
    v_pass = paper.evaluate_paper_e5(
        stop_spec=spec_u2,
        trading_dates=days_63,
        period_net_returns=rets,
        equity_curve=curve,
        initial_equity_usd=10_000.0,
        cycle_slippages=cycles_6,
        risk_free_returns=rf,
    )
    assert v_pass.status == "pass"
    assert v_pass.e5_eligible
    assert v_pass.dual_clock_met
    assert v_pass.expected_scheduled_cycles == len(sched_u2)
    assert v_pass.missing_scheduled_cycles == 0
    assert v_pass.missing_scheduled_dates == ()
    assert v_pass.completed_rebalance_cycles == 6
    assert v_pass.no_trade_scheduled_cycles == len(sched_u2) - 6
    assert v_pass.incomplete_rebalance_cycles == 0
    assert v_pass.layer1_engineering_passed
    assert v_pass.layer2_slippage_passed is True
    assert v_pass.layer3_non_collapse_passed

    # 2. Round 50 P2-2: Same-day multiple scheduled IDs MUST be rejected!
    same_day_dup = [
        paper.CycleSlippageRecord(
            cycle_id=f"U2-FAKE-{i}",
            as_of_date=sched_u2[0],
            executed_notional_usd=5000.0,
            realized_slippage_bps=1.0,
            budgeted_slippage_bps=3.0,
            fill_ratio=1.0,
            cycle_kind="scheduled",
        )
        for i in range(6)
    ]
    with pytest.raises(ValueError, match="同一预定调仓日"):
        paper.evaluate_paper_e5(
            stop_spec=spec_u2,
            trading_dates=days_63,
            period_net_returns=rets,
            equity_curve=curve,
            initial_equity_usd=10_000.0,
            cycle_slippages=same_day_dup,
            risk_free_returns=rf,
        )

    # 3. Round 50 P2-2: Off-schedule scheduled cycle date MUST be rejected!
    non_sched_day = next(d for d in days_63 if d not in set(sched_u2))
    off_sched = [
        paper.CycleSlippageRecord(
            cycle_id="U2-OFF",
            as_of_date=non_sched_day,
            executed_notional_usd=5000.0,
            realized_slippage_bps=1.0,
            budgeted_slippage_bps=3.0,
            fill_ratio=1.0,
            cycle_kind="scheduled",
        )
    ]
    with pytest.raises(ValueError, match="调仓日程"):
        paper.evaluate_paper_e5(
            stop_spec=spec_u2,
            trading_dates=days_63,
            period_net_returns=rets,
            equity_curve=curve,
            initial_equity_usd=10_000.0,
            cycle_slippages=off_sched,
            risk_free_returns=rf,
        )

    # 4. Round 50 P2-2: Almost-unfilled scheduled cycles (fill_ratio=0.01) do NOT count toward
    #    completed_rebalance_cycles and fail Layer 1 (incomplete_rebalance_cycle_breach).
    tiny_fill_cycles = _complete_u2_cycles(
        sched_u2,
        [
            *cycles_6_exec[:5],
            paper.CycleSlippageRecord(
                cycle_id="U2-TINY",
                as_of_date=sched_u2[5],
                executed_notional_usd=50.0,
                realized_slippage_bps=0.1,
                budgeted_slippage_bps=3.0,
                fill_ratio=0.01,
                cycle_kind="scheduled",
            ),
        ],
    )
    v_tiny = paper.evaluate_paper_e5(
        stop_spec=spec_u2,
        trading_dates=days_63,
        period_net_returns=rets,
        equity_curve=curve,
        initial_equity_usd=10_000.0,
        cycle_slippages=tiny_fill_cycles,
        risk_free_returns=rf,
    )
    assert v_tiny.completed_rebalance_cycles == 5
    assert v_tiny.incomplete_rebalance_cycles == 1
    assert v_tiny.missing_scheduled_cycles == 0
    assert not v_tiny.dual_clock_met
    assert v_tiny.status == "fail"
    assert "incomplete_rebalance_cycle_breach" in v_tiny.fail_reasons

    # 5. Round 50 P2-2: Emergency risk exit on same day does NOT inflate completed_rebalance_cycles,
    #    AND awful slippage inside emergency_risk still fails Layer 2!
    emerg_bad_slip = _complete_u2_cycles(
        sched_u2,
        [
            *cycles_6_exec[:5],
            paper.CycleSlippageRecord(
                cycle_id="U2-EMERG-1",
                as_of_date=sched_u2[0],
                executed_notional_usd=5000.0,
                realized_slippage_bps=1.0,
                budgeted_slippage_bps=3.0,
                fill_ratio=1.0,
                cycle_kind="emergency_risk",
            ),
        ],
    )
    v_emerg_pend = paper.evaluate_paper_e5(
        stop_spec=spec_u2,
        trading_dates=days_63,
        period_net_returns=rets,
        equity_curve=curve,
        initial_equity_usd=10_000.0,
        cycle_slippages=emerg_bad_slip,
        risk_free_returns=rf,
    )
    assert v_emerg_pend.completed_rebalance_cycles == 5
    assert v_emerg_pend.emergency_risk_cycles == 1
    assert v_emerg_pend.missing_scheduled_cycles == 0
    assert v_emerg_pend.status == "pending"  # emergency cycle cannot spoof 6th scheduled cycle!

    # With 6 completed scheduled cycles + 1 awful emergency exit -> Layer 2 catches bad slippage.
    emerg_ugly = [
        *cycles_6,
        paper.CycleSlippageRecord(
            cycle_id="U2-EMERG-UGLY",
            as_of_date=non_sched_day,
            executed_notional_usd=5000.0,
            realized_slippage_bps=25.0,
            budgeted_slippage_bps=3.0,
            fill_ratio=1.0,
            cycle_kind="emergency_risk",
        ),
    ]
    v_emerg_fail = paper.evaluate_paper_e5(
        stop_spec=spec_u2,
        trading_dates=days_63,
        period_net_returns=rets,
        equity_curve=curve,
        initial_equity_usd=10_000.0,
        cycle_slippages=emerg_ugly,
        risk_free_returns=rf,
    )
    assert v_emerg_fail.status == "fail"
    assert "slippage_ci95_exceeds_budget" in v_emerg_fail.fail_reasons

    # 6. Dual clock unmet (62 days or 5 cycles) -> pending (never passes early).
    sched_62 = list(
        paper.scheduled_rebalance_dates("nyse_trading_days", days_63[0], days_63[61], "weekly")
    )
    v_pend = paper.evaluate_paper_e5(
        stop_spec=spec_u2,
        trading_dates=days_63[:62],
        period_net_returns=rets[:62],
        equity_curve=curve[:62],
        initial_equity_usd=10_000.0,
        cycle_slippages=_complete_u2_cycles(sched_62, cycles_6_exec[:5]),
        risk_free_returns=rf[:62],
    )
    assert v_pend.status == "pending"
    assert v_pend.missing_scheduled_cycles == 0
    assert not v_pend.e5_eligible

    # 7. Fail-fast during pending on reconciliation error.
    sched_10 = list(
        paper.scheduled_rebalance_dates("nyse_trading_days", days_63[0], days_63[9], "weekly")
    )
    v_fast = paper.evaluate_paper_e5(
        stop_spec=spec_u2,
        trading_dates=days_63[:10],
        period_net_returns=rets[:10],
        equity_curve=curve[:10],
        initial_equity_usd=10_000.0,
        cycle_slippages=_complete_u2_cycles(sched_10, cycles_6_exec[:1]),
        risk_free_returns=rf[:10],
        reconciliation_errors=1,
    )
    assert v_fast.status == "fail"
    assert "reconciliation_errors_nonzero" in v_fast.fail_reasons

    # 8. Dropping a single NYSE trading day breaks calendar continuity -> Layer 1 fail.
    dropped_days = days_63[:20] + days_63[21:] + [nyse_days[63]]
    sched_drop = [
        d
        for d in paper.scheduled_rebalance_dates(
            "nyse_trading_days", dropped_days[0], dropped_days[-1], "weekly"
        )
        if d in set(dropped_days)
    ]
    v_drop = paper.evaluate_paper_e5(
        stop_spec=spec_u2,
        trading_dates=dropped_days,
        period_net_returns=rets,
        equity_curve=curve,
        initial_equity_usd=10_000.0,
        cycle_slippages=[
            paper.CycleSlippageRecord(
                cycle_id=f"U2-D{i}",
                as_of_date=d,
                executed_notional_usd=5000.0,
                realized_slippage_bps=1.0,
                budgeted_slippage_bps=3.0,
                fill_ratio=1.0,
                cycle_kind="scheduled",
            )
            for i, d in enumerate(sched_drop)
        ],
        risk_free_returns=rf,
    )
    assert v_drop.status == "fail"
    assert v_drop.missing_calendar_days == 1
    assert "missing_trading_calendar_days" in v_drop.fail_reasons

    # 9. Slippage mean slightly BELOW budget, but noisy variance pushes
    # Student-t CI95 upper > 0 -> fail.
    noisy_cycles = _complete_u2_cycles(
        sched_u2,
        [
            paper.CycleSlippageRecord(
                cycle_id=f"U2-N{i}",
                as_of_date=sched_u2[i],
                executed_notional_usd=5000.0,
                realized_slippage_bps=val,
                budgeted_slippage_bps=3.0,
                fill_ratio=1.0,
                cycle_kind="scheduled",
            )
            for i, val in enumerate([0.5, 5.2, 0.4, 5.1, 0.6, 5.0])
        ],
    )
    v_slip = paper.evaluate_paper_e5(
        stop_spec=spec_u2,
        trading_dates=days_63,
        period_net_returns=rets,
        equity_curve=curve,
        initial_equity_usd=10_000.0,
        cycle_slippages=noisy_cycles,
        risk_free_returns=rf,
    )
    assert v_slip.status == "fail"
    assert v_slip.layer2_slippage_passed is False
    assert "slippage_ci95_exceeds_budget" in v_slip.fail_reasons

    # 10. Zero-variance flat excess returns at dual clock -> fail closed.
    flat_rets = [0.0001] * 63
    eq = 10_000.0
    flat_curve = []
    for r in flat_rets:
        eq *= 1.0 + r
        flat_curve.append(eq)
    v_flat = paper.evaluate_paper_e5(
        stop_spec=spec_u2,
        trading_dates=days_63,
        period_net_returns=flat_rets,
        equity_curve=flat_curve,
        initial_equity_usd=10_000.0,
        cycle_slippages=cycles_6,
        risk_free_returns=rf,
    )
    assert v_flat.status == "fail"
    assert "zero_return_variance" in v_flat.fail_reasons

    # 11. Missing risk_free_returns on excess_over_risk_free raises ValueError.
    with pytest.raises(ValueError, match="risk_free_returns"):
        paper.evaluate_paper_e5(
            stop_spec=spec_u2,
            trading_dates=days_63,
            period_net_returns=rets,
            equity_curve=curve,
            initial_equity_usd=10_000.0,
            cycle_slippages=cycles_6,
            risk_free_returns=None,
        )

    # 12. Inconsistent equity_curve vs period_net_returns triggers equity_return_mismatch.
    bad_curve = list(curve)
    bad_curve[10] = bad_curve[10] * 1.05
    v_mismatch = paper.evaluate_paper_e5(
        stop_spec=spec_u2,
        trading_dates=days_63,
        period_net_returns=rets,
        equity_curve=bad_curve,
        initial_equity_usd=10_000.0,
        cycle_slippages=cycles_6,
        risk_free_returns=rf,
    )
    assert v_mismatch.status == "fail"
    assert "equity_return_mismatch" in v_mismatch.fail_reasons


def test_e5_u1_dual_clock_wednesday_schedule_self_financing_and_warn_band() -> None:
    days_180 = list(
        calendar.expected_segment_dates(
            "crypto_utc_daily", date(2027, 2, 1), date(2027, 7, 30), frequency="daily"
        )
    )
    assert len(days_180) == 180
    # U1 H-0009 Wednesday (weekday=2) weekly schedule.
    wed_dates = list(
        paper.scheduled_rebalance_dates(
            "crypto_utc_daily", days_180[0], days_180[-1], "weekly", rebalance_weekday=2
        )
    )
    assert len(wed_dates) == 26
    assert all(d.weekday() == 2 for d in wed_dates)

    spec_u1 = paper.StopConditionsSpec(
        strategy_id="u1-h0009-paper",
        universe="U1",
        return_basis="self_financing_long_short",
        expected_annual_vol=0.15,
        cusum_spec=_u1_cusum(),
        rebalance_cadence="weekly",
        rebalance_weekday=2,
        min_cycle_fill_ratio=0.95,
    )
    rets, curve = _build_synthetic_returns(180, mean=0.0005, sd=0.004, seed=19)
    cycles_26 = [
        paper.CycleSlippageRecord(
            cycle_id=f"U1-W{i}",
            as_of_date=wed_dates[i],
            executed_notional_usd=2000.0,
            realized_slippage_bps=3.5 + (0.2 if i % 2 == 0 else -0.2),
            budgeted_slippage_bps=5.0,
            fill_ratio=0.98,
            cycle_kind="scheduled",
        )
        for i in range(26)
    ]

    v_ok = paper.evaluate_paper_e5(
        stop_spec=spec_u1,
        trading_dates=days_180,
        period_net_returns=rets,
        equity_curve=curve,
        initial_equity_usd=10_000.0,
        cycle_slippages=cycles_26,
        net_exposure_ratios=[0.002] * 180,
    )
    assert v_ok.status == "pass"
    assert v_ok.e5_eligible

    # Net exposure > 1% violates self-financing long-short rule.
    bad_exp = [0.002] * 180
    bad_exp[50] = 0.03
    v_exp = paper.evaluate_paper_e5(
        stop_spec=spec_u1,
        trading_dates=days_180,
        period_net_returns=rets,
        equity_curve=curve,
        initial_equity_usd=10_000.0,
        cycle_slippages=cycles_26,
        net_exposure_ratios=bad_exp,
    )
    assert v_exp.status == "fail"
    assert "self_financing_net_exposure_breach" in v_exp.fail_reasons

    # Alternating residuals around calibrated negative mean keep t_hac in (-1.55, -1.35)
    # while CUSUM thresholds stay high enough to isolate the t_hac warn band cleanly.
    spec_u1_warn = paper.StopConditionsSpec(
        strategy_id="u1-warn-band",
        universe="U1",
        return_basis="self_financing_long_short",
        expected_annual_vol=0.15,
        cusum_spec=_u1_cusum(warn_h=35.0, retire_h=50.0),
        rebalance_cadence="weekly",
        rebalance_weekday=2,
        min_cycle_fill_ratio=0.95,
    )
    base_noise = [0.004 if i % 2 == 0 else -0.004 for i in range(180)]
    warn_rets = [x - 0.00043 for x in base_noise]
    eq = 10_000.0
    warn_curve: list[float] = []
    for r in warn_rets:
        eq *= 1.0 + r
        warn_curve.append(eq)
    v_warn = paper.evaluate_paper_e5(
        stop_spec=spec_u1_warn,
        trading_dates=days_180,
        period_net_returns=warn_rets,
        equity_curve=warn_curve,
        initial_equity_usd=10_000.0,
        cycle_slippages=cycles_26,
        net_exposure_ratios=[0.0] * 180,
    )
    assert v_warn.t_hac_zero is not None
    assert -1.645 < v_warn.t_hac_zero <= -1.28
    assert v_warn.status == "warn_extend"
    assert not v_warn.e5_eligible
    assert "t_hac_warn" in v_warn.warn_reasons


# --- 5. Append-Only Hash-Chained Store, Tampering Detection & Rule-3-Clean CLI ---


def test_store_hash_chain_tampering_halt_latch_and_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = storage.LocalStore(tmp_path)
    spec = paper.StopConditionsSpec(
        strategy_id="u2-cli-test",
        universe="U2",
        return_basis="excess_over_risk_free",
        expected_annual_vol=0.12,
        cusum_spec=_u2_cusum(),
        rebalance_cadence="weekly",
    )
    spec_key, _ = paper.init_paper_session_store(
        store,
        spec,
        initial_equity_usd=10_000.0,
        accounting_mode="cash_and_holdings",
        created_at_utc=_utc(2027, 2, 1, 0, 0),
        code_commit=_COMMIT_40,
    )
    with pytest.raises(storage.ObjectExists):
        paper.init_paper_session_store(
            store,
            spec,
            initial_equity_usd=10_000.0,
            accounting_mode="cash_and_holdings",
            created_at_utc=_utc(2027, 2, 1, 0, 0),
        )

    nyse_days = list(
        calendar.expected_segment_dates(
            "nyse_trading_days", date(2027, 2, 1), date(2027, 6, 30), frequency="daily"
        )
    )[:63]
    all_sched = list(
        paper.scheduled_rebalance_dates("nyse_trading_days", nyse_days[0], nyse_days[-1], "weekly")
    )
    exec_sched_set = set(all_sched[:6])
    hold_sched_set = set(all_sched[6:])
    rets, curve = _build_synthetic_returns(63, mean=0.0009, sd=0.005, seed=31)
    peak = 10_000.0
    cyc_idx = 0
    for day, ret, eq in zip(nyse_days, rets, curve, strict=True):
        peak = max(peak, eq)
        dd = max(0.0, (peak - eq) / peak)
        cyc = None
        if day in exec_sched_set:
            cyc_idx += 1
            cyc = paper.CycleSlippageRecord(
                cycle_id=f"C-{cyc_idx}",
                as_of_date=day,
                executed_notional_usd=4000.0,
                realized_slippage_bps=1.1,
                budgeted_slippage_bps=3.0,
                fill_ratio=1.0,
                cycle_kind="scheduled",
            )
        elif day in hold_sched_set:
            cyc_idx += 1
            cyc = paper.CycleSlippageRecord(
                cycle_id=f"H-{cyc_idx}",
                as_of_date=day,
                cycle_kind="scheduled",
                outcome="no_trade_hold",
            )
        paper.append_paper_day_record(
            store,
            spec.strategy_id,
            day=day,
            as_of_utc=datetime(day.year, day.month, day.day, 21, 0, tzinfo=UTC),
            equity_usd=eq,
            period_net_return=ret,
            drawdown_pct=dd,
            risk_free_return=0.0001,
            rebalance_cycle=cyc,
            code_commit=_COMMIT_40,
        )

    rc = cli.main(
        [
            "paper",
            "evaluate",
            "--strategy",
            spec.strategy_id,
            "--local",
            str(tmp_path),
            "--code-commit",
            _COMMIT_40,
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "状态=pass" in out
    assert "E5 达标=是" in out
    assert "完整数值报告已写入私有存储：derived/paper/u2-cli-test/e5-reports/" in out
    for forbidden in ("sharpe", "t_hac", "slippage_bps", "drawdown_pct", "10000"):
        assert forbidden not in out.lower()

    rc2 = cli.main(
        [
            "paper",
            "evaluate",
            "--strategy",
            spec.strategy_id,
            "--local",
            str(tmp_path),
            "--code-commit",
            _COMMIT_40,
        ]
    )
    assert rc2 == 0
    assert ".r2.json" in capsys.readouterr().out

    # Tampering one byte inside a stored daily JSON triggers PaperIntegrityError -> CLI exit 1.
    day10_file = tmp_path / paper.paper_day_key(spec.strategy_id, nyse_days[10])
    doc = json.loads(day10_file.read_text("utf-8"))
    doc["period_net_return"] = 0.02
    day10_file.write_text(json.dumps(doc), "utf-8")
    rc_tamper = cli.main(
        [
            "paper",
            "evaluate",
            "--strategy",
            spec.strategy_id,
            "--local",
            str(tmp_path),
            "--no-write",
        ]
    )
    assert rc_tamper == 1
    assert "SHA-256 哈希校验失败" in capsys.readouterr().out

    # Irreversible halt refusal on append in a fresh strategy store.
    spec_h = paper.StopConditionsSpec(
        strategy_id="u2-halted-test",
        universe="U2",
        return_basis="excess_over_risk_free",
        expected_annual_vol=0.12,
        cusum_spec=_u2_cusum(),
    )
    paper.init_paper_session_store(
        store,
        spec_h,
        initial_equity_usd=10_000.0,
        accounting_mode="cash_and_holdings",
        created_at_utc=_utc(2027, 2, 1, 0, 0),
    )
    paper.append_paper_day_record(
        store,
        spec_h.strategy_id,
        day=nyse_days[0],
        as_of_utc=datetime(
            nyse_days[0].year, nyse_days[0].month, nyse_days[0].day, 21, 0, tzinfo=UTC
        ),
        equity_usd=9_400.0,
        period_net_return=-0.06,
        drawdown_pct=0.06,
        risk_free_return=0.0001,
        halted=True,
        halt_reasons=("daily_loss_breach",),
    )
    with pytest.raises(RuntimeError, match="不可逆硬停机"):
        paper.append_paper_day_record(
            store,
            spec_h.strategy_id,
            day=nyse_days[1],
            as_of_utc=datetime(
                nyse_days[1].year, nyse_days[1].month, nyse_days[1].day, 21, 0, tzinfo=UTC
            ),
            equity_usd=9_500.0,
            period_net_return=0.0106383,
            drawdown_pct=0.05,
            risk_free_return=0.0001,
        )
    rc_fail = cli.main(
        [
            "paper",
            "evaluate",
            "--strategy",
            spec_h.strategy_id,
            "--local",
            str(tmp_path),
            "--no-write",
        ]
    )
    assert rc_fail == 2
    assert "状态=fail" in capsys.readouterr().out
    assert store.exists(spec_key)


def test_self_audit_adversarial_edge_cases(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Unsorted fill_time inside PaperPortfolio.step_period raises ValueError.
    port = paper.PaperPortfolio(
        initial_cash_usd=10_000.0,
        start_time_utc=_utc(2027, 2, 1, 0, 0),
        accounting_mode="cash_and_holdings",
    )
    f_late = paper.FillEvent(
        intent_id="late",
        symbol="SPY",
        side="buy",
        execution_style="market",
        fill_time=_utc(2027, 2, 1, 15, 0),
        quantity=10.0,
        fill_price=100.0,
        reference_price=100.0,
        notional_usd=1000.0,
        reference_notional_usd=1000.0,
        fee_usd=0.35,
        slippage_bps=0.0,
    )
    f_early = paper.FillEvent(
        intent_id="early",
        symbol="SPY",
        side="buy",
        execution_style="market",
        fill_time=_utc(2027, 2, 1, 14, 0),
        quantity=10.0,
        fill_price=100.0,
        reference_price=100.0,
        notional_usd=1000.0,
        reference_notional_usd=1000.0,
        fee_usd=0.35,
        slippage_bps=0.0,
    )
    with pytest.raises(ValueError, match="时间非降序"):
        port.step_period(
            as_of_utc=_utc(2027, 2, 2, 0, 0),
            fills=[f_late, f_early],
            mark_prices={"SPY": 100.0},
        )

    # 2. Constant negative excess return triggers hard stop in StopMonitor,
    #    while flat 0 excess return (risk-off T-bills) during pending stays pending.
    nyse_25 = list(
        calendar.expected_segment_dates(
            "nyse_trading_days", date(2027, 2, 1), date(2027, 3, 31), frequency="daily"
        )
    )[:25]
    spec = paper.StopConditionsSpec(
        strategy_id="u2-flat-edge",
        universe="U2",
        return_basis="excess_over_risk_free",
        expected_annual_vol=0.12,
        cusum_spec=_u2_cusum(),
        rebalance_cadence="weekly",
    )
    mon_bleed = paper.StopMonitor(spec)
    last_chk = None
    for d in nyse_25:
        last_chk = mon_bleed.check_step(
            as_of_utc=datetime(d.year, d.month, d.day, 21, 0, tzinfo=UTC),
            period_net_return=-0.002,
            period_excess_return=-0.002,
            drawdown_pct=0.04,
        )
    assert last_chk is not None and last_chk.halted
    assert "constant_negative_return" in last_chk.hard_stop_reasons

    eq = 10_000.0
    rf_curve: list[float] = []
    for _ in nyse_25:
        eq *= 1.0001
        rf_curve.append(eq)
    cash_sched = paper.scheduled_rebalance_dates(
        "nyse_trading_days", nyse_25[0], nyse_25[-1], "weekly"
    )
    cash_holds = [
        paper.CycleSlippageRecord(
            cycle_id=f"CASH-HOLD-{d.isoformat()}",
            as_of_date=d,
            cycle_kind="scheduled",
            outcome="no_trade_hold",
        )
        for d in cash_sched
    ]
    v_cash = paper.evaluate_paper_e5(
        stop_spec=spec,
        trading_dates=nyse_25,
        period_net_returns=[0.0001] * 25,
        equity_curve=rf_curve,
        initial_equity_usd=10_000.0,
        cycle_slippages=cash_holds,
        risk_free_returns=[0.0001] * 25,
    )
    assert v_cash.status == "pending"
    assert v_cash.missing_scheduled_cycles == 0
    assert v_cash.no_trade_scheduled_cycles == len(cash_sched)
    assert v_cash.completed_rebalance_cycles == 0

    # 3. Same-day 1 scheduled + 1 emergency_risk allowed in store, duplicate scheduled rejected;
    #    only the scheduled cycle increments completed_rebalance_cycles (1/6) and CLI exits 3.
    store = storage.LocalStore(tmp_path)
    spec_daily = paper.StopConditionsSpec(
        strategy_id="u2-daily-edge",
        universe="U2",
        return_basis="excess_over_risk_free",
        expected_annual_vol=0.12,
        cusum_spec=_u2_cusum(),
        rebalance_cadence="daily",
    )
    paper.init_paper_session_store(
        store,
        spec_daily,
        initial_equity_usd=10_000.0,
        accounting_mode="cash_and_holdings",
        created_at_utc=_utc(2027, 2, 1, 0, 0),
    )
    c_sched = paper.CycleSlippageRecord(
        cycle_id="C-SCHED",
        as_of_date=nyse_25[0],
        executed_notional_usd=1000.0,
        realized_slippage_bps=1.0,
        budgeted_slippage_bps=3.0,
        fill_ratio=1.0,
        cycle_kind="scheduled",
    )
    c_sched_dup = paper.CycleSlippageRecord(
        cycle_id="C-SCHED-2",
        as_of_date=nyse_25[0],
        executed_notional_usd=1000.0,
        realized_slippage_bps=1.0,
        budgeted_slippage_bps=3.0,
        fill_ratio=1.0,
        cycle_kind="scheduled",
    )
    with pytest.raises(ValueError, match="不得重复登记多个 scheduled"):
        paper.append_paper_day_record(
            store,
            spec_daily.strategy_id,
            day=nyse_25[0],
            as_of_utc=datetime(
                nyse_25[0].year, nyse_25[0].month, nyse_25[0].day, 21, 0, tzinfo=UTC
            ),
            equity_usd=10_001.0,
            period_net_return=0.0001,
            drawdown_pct=0.0,
            risk_free_return=0.0001,
            rebalance_cycles=(c_sched, c_sched_dup),
        )

    c_emerg = paper.CycleSlippageRecord(
        cycle_id="C-EMERG",
        as_of_date=nyse_25[0],
        executed_notional_usd=1500.0,
        realized_slippage_bps=1.5,
        budgeted_slippage_bps=3.0,
        fill_ratio=1.0,
        cycle_kind="emergency_risk",
    )
    paper.append_paper_day_record(
        store,
        spec_daily.strategy_id,
        day=nyse_25[0],
        as_of_utc=datetime(nyse_25[0].year, nyse_25[0].month, nyse_25[0].day, 21, 0, tzinfo=UTC),
        equity_usd=10_001.0,
        period_net_return=0.0001,
        drawdown_pct=0.0,
        risk_free_return=0.0001,
        rebalance_cycles=(c_sched, c_emerg),
    )
    rc_pend = cli.main(
        [
            "paper",
            "evaluate",
            "--strategy",
            spec_daily.strategy_id,
            "--local",
            str(tmp_path),
            "--no-write",
        ]
    )
    assert rc_pend == 3
    out_pend = capsys.readouterr().out
    assert "状态=pending" in out_pend
    assert "1/6 次调仓" in out_pend  # emergency cycle does NOT inflate dual clock!

    # 4. Forged post-halt record with recomputed valid SHA-256 hash chain is rejected.
    spec_post = paper.StopConditionsSpec(
        strategy_id="u2-post-halt-forge",
        universe="U2",
        return_basis="excess_over_risk_free",
        expected_annual_vol=0.12,
        cusum_spec=_u2_cusum(),
    )
    paper.init_paper_session_store(
        store,
        spec_post,
        initial_equity_usd=10_000.0,
        accounting_mode="cash_and_holdings",
        created_at_utc=_utc(2027, 2, 1, 0, 0),
    )
    _, h1 = paper.append_paper_day_record(
        store,
        spec_post.strategy_id,
        day=nyse_25[0],
        as_of_utc=datetime(nyse_25[0].year, nyse_25[0].month, nyse_25[0].day, 21, 0, tzinfo=UTC),
        equity_usd=9_400.0,
        period_net_return=-0.06,
        drawdown_pct=0.06,
        risk_free_return=0.0001,
        halted=True,
        halt_reasons=("daily_loss_breach",),
    )
    forged_body: dict[str, object] = {
        "schema_version": paper.PAPER_SCHEMA_VERSION,
        "seq": 2,
        "strategy_id": spec_post.strategy_id,
        "day": nyse_25[1].isoformat(),
        "as_of_utc": datetime(
            nyse_25[1].year, nyse_25[1].month, nyse_25[1].day, 21, 0, tzinfo=UTC
        ).isoformat(),
        "stop_spec_sha256": spec_post.spec_sha256(),
        "code_commit": "",
        "prev_sha256": h1,
        "equity_usd": 9_500.0,
        "period_net_return": 100.0 / 9_400.0,
        "risk_free_return": 0.0001,
        "net_exposure_ratio": None,
        "drawdown_pct": 0.05,
        "reconciliation_errors": 0,
        "runtime_errors": 0,
        "data_gap": False,
        "halted": False,
        "halt_reasons": [],
        "rebalance_cycles": [],
    }
    raw_forged = json.dumps(
        forged_body, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    forged_doc = dict(forged_body)
    forged_doc["record_sha256"] = hashlib.sha256(raw_forged).hexdigest()
    store.put(
        paper.paper_day_key(spec_post.strategy_id, nyse_25[1]),
        json.dumps(forged_doc, sort_keys=True, separators=(",", ":")).encode("utf-8"),
    )
    with pytest.raises(paper.PaperIntegrityError, match="不可逆硬停机之后"):
        paper.load_paper_session(store, spec_post.strategy_id)

    # 5. Strict strategy_id allowlist blocks '.', leading dot, control chars, '..', and >64 chars.
    for bad_sid in (".", ".hidden", "bad\nline", "bad\rid", "bad\x00id", "foo..bar", "a" * 65):
        with pytest.raises(ValueError, match="strategy_id"):
            paper.StopConditionsSpec(
                strategy_id=bad_sid,
                universe="U2",
                return_basis="excess_over_risk_free",
                expected_annual_vol=0.12,
                cusum_spec=_u2_cusum(),
            )
        with pytest.raises(ValueError, match="strategy_id"):
            paper.paper_spec_key(bad_sid)

    # 6. Boolean seq=True (True == 1 trap) & non-bool halted rejected even with valid SHA-256.
    spec_bool = paper.StopConditionsSpec(
        strategy_id="u2-bool-trap",
        universe="U2",
        return_basis="excess_over_risk_free",
        expected_annual_vol=0.12,
        cusum_spec=_u2_cusum(),
    )
    paper.init_paper_session_store(
        store,
        spec_bool,
        initial_equity_usd=10_000.0,
        accounting_mode="cash_and_holdings",
        created_at_utc=_utc(2027, 2, 1, 0, 0),
    )
    bool_seq_body = dict(forged_body)
    bool_seq_body["strategy_id"] = spec_bool.strategy_id
    bool_seq_body["stop_spec_sha256"] = spec_bool.spec_sha256()
    bool_seq_body["prev_sha256"] = paper.GENESIS_SHA256
    bool_seq_body["day"] = nyse_25[0].isoformat()
    bool_seq_body["seq"] = True  # True == 1 in Python; must be rejected!
    raw_bool = json.dumps(
        bool_seq_body, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    bool_doc = dict(bool_seq_body)
    bool_doc["record_sha256"] = hashlib.sha256(raw_bool).hexdigest()
    day0_key = paper.paper_day_key(spec_bool.strategy_id, nyse_25[0])
    store.put(day0_key, json.dumps(bool_doc, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    with pytest.raises(paper.PaperIntegrityError, match="序号"):
        paper.load_paper_session(store, spec_bool.strategy_id)

    # Replace day0 with non-boolean halted="true" and valid seq=1 -> must reject!
    bad_halt_body = dict(bool_seq_body)
    bad_halt_body["seq"] = 1
    bad_halt_body["halted"] = "true"
    raw_halt = json.dumps(
        bad_halt_body, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    bad_halt_doc = dict(bad_halt_body)
    bad_halt_doc["record_sha256"] = hashlib.sha256(raw_halt).hexdigest()
    (tmp_path / day0_key).write_bytes(
        json.dumps(bad_halt_doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    with pytest.raises(paper.PaperIntegrityError, match="halted 必须是布尔值"):
        paper.load_paper_session(store, spec_bool.strategy_id)

    # 7. CLI honors --repo protocol_path and never echoes arbitrary RuntimeError numbers (Rule 3).
    custom_repo = tmp_path / "custom_repo"
    (custom_repo / "config").mkdir(parents=True)
    rc_missing_proto = cli.main(
        [
            "paper",
            "evaluate",
            "--repo",
            str(custom_repo),
            "--strategy",
            spec_daily.strategy_id,
            "--local",
            str(tmp_path),
            "--no-write",
        ]
    )
    assert rc_missing_proto == 1
    out_missing_proto = capsys.readouterr().out
    assert "config/protocol.toml" in out_missing_proto
    assert "custom_repo" in out_missing_proto

    def _boom(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("derived_metric=9.8765")

    monkeypatch.setattr(paper, "evaluate_stored_paper_session", _boom)
    rc_boom = cli.main(
        [
            "paper",
            "evaluate",
            "--strategy",
            spec_daily.strategy_id,
            "--local",
            str(tmp_path),
            "--no-write",
        ]
    )
    assert rc_boom == 1
    out_boom = capsys.readouterr().out
    assert "RuntimeError" in out_boom
    assert "9.8765" not in out_boom
    assert "derived_metric" not in out_boom


# --- 6. Round 51 P2 Regressions: Schedule Completeness & Window-End Invariance ---


def test_r51_p2_schedule_completeness_no_trade_hold_unfilled_and_slippage_parity(
    tmp_path: Path,
) -> None:
    """Round 51 P2-A: Every scheduled rebalance date must be accounted for; no cherry-picking."""
    nyse_63 = list(
        calendar.expected_segment_dates(
            "nyse_trading_days", date(2027, 2, 1), date(2027, 6, 30), frequency="daily"
        )
    )[:63]
    rets, curve = _build_synthetic_returns(63, mean=0.0009, sd=0.005, seed=77)
    rf = [0.0001] * 63

    # 1. CycleSlippageRecord outcome validation guards (fail-closed on forged combinations).
    with pytest.raises(ValueError, match="scheduled"):
        paper.CycleSlippageRecord(
            cycle_id="BAD-EMERG-HOLD",
            as_of_date=nyse_63[0],
            cycle_kind="emergency_risk",
            outcome="no_trade_hold",
        )
    with pytest.raises(ValueError, match="executed_notional_usd 必须为 0"):
        paper.CycleSlippageRecord(
            cycle_id="BAD-HOLD-NOTIONAL",
            as_of_date=nyse_63[0],
            executed_notional_usd=100.0,
            cycle_kind="scheduled",
            outcome="no_trade_hold",
        )
    with pytest.raises(ValueError, match="不得填写"):
        paper.CycleSlippageRecord(
            cycle_id="BAD-HOLD-SLIP",
            as_of_date=nyse_63[0],
            realized_slippage_bps=0.0,
            cycle_kind="scheduled",
            outcome="no_trade_hold",
        )
    with pytest.raises(ValueError, match="fill_ratio 必须为 0 或 None"):
        paper.CycleSlippageRecord(
            cycle_id="BAD-UNFILLED-RATIO",
            as_of_date=nyse_63[0],
            fill_ratio=0.1,
            cycle_kind="scheduled",
            outcome="unfilled",
        )

    # 2. Daily schedule reviewer repro: 63 NYSE days, only 6 executed records, 57 omitted ->
    #    MUST NOT pass; Layer 1 fails with exact missing_scheduled_cycles == 57 & missing dates.
    spec_daily = paper.StopConditionsSpec(
        strategy_id="u2-daily-r51",
        universe="U2",
        return_basis="excess_over_risk_free",
        expected_annual_vol=0.12,
        cusum_spec=_u2_cusum(),
        rebalance_cadence="daily",
    )
    only_6_daily = [
        paper.CycleSlippageRecord(
            cycle_id=f"D-{i}",
            as_of_date=nyse_63[i],
            executed_notional_usd=2000.0,
            realized_slippage_bps=1.0 + 0.1 * (i % 3),
            budgeted_slippage_bps=3.0,
            fill_ratio=1.0,
            cycle_kind="scheduled",
            outcome="executed",
        )
        for i in range(6)
    ]
    v_missing_daily = paper.evaluate_paper_e5(
        stop_spec=spec_daily,
        trading_dates=nyse_63,
        period_net_returns=rets,
        equity_curve=curve,
        initial_equity_usd=10_000.0,
        cycle_slippages=only_6_daily,
        risk_free_returns=rf,
    )
    assert v_missing_daily.status == "fail"
    assert not v_missing_daily.e5_eligible
    assert not v_missing_daily.layer1_engineering_passed
    assert v_missing_daily.expected_scheduled_cycles == 63
    assert v_missing_daily.missing_scheduled_cycles == 57
    assert v_missing_daily.missing_scheduled_dates == tuple(d.isoformat() for d in nyse_63[6:])
    assert "missing_scheduled_rebalance_records" in v_missing_daily.fail_reasons

    # 3. Complete daily schedule: 6 executed + 57 explicit no_trade_hold -> pass!
    #    AND slippage statistics are bit-for-bit identical to the 6 executed cycles alone.
    full_daily_with_holds = [
        *only_6_daily,
        *[
            paper.CycleSlippageRecord(
                cycle_id=f"D-HOLD-{i}",
                as_of_date=nyse_63[i],
                cycle_kind="scheduled",
                outcome="no_trade_hold",
            )
            for i in range(6, 63)
        ],
    ]
    v_full_daily = paper.evaluate_paper_e5(
        stop_spec=spec_daily,
        trading_dates=nyse_63,
        period_net_returns=rets,
        equity_curve=curve,
        initial_equity_usd=10_000.0,
        cycle_slippages=full_daily_with_holds,
        risk_free_returns=rf,
    )
    assert v_full_daily.status == "pass"
    assert v_full_daily.e5_eligible
    assert v_full_daily.expected_scheduled_cycles == 63
    assert v_full_daily.missing_scheduled_cycles == 0
    assert v_full_daily.missing_scheduled_dates == ()
    assert v_full_daily.no_trade_scheduled_cycles == 57
    assert v_full_daily.completed_rebalance_cycles == 6
    assert v_full_daily.total_executed_cycles == 6
    # Verify exact slippage parity: no_trade_hold never enters or dilutes slippage CI95!
    assert v_full_daily.mean_realized_slippage_bps == pytest.approx(
        v_missing_daily.mean_realized_slippage_bps, abs=1e-12
    )
    assert v_full_daily.slippage_excess_ci95_upper_bps == pytest.approx(
        v_missing_daily.slippage_excess_ci95_upper_bps, abs=1e-12
    )

    # 4. All 63 scheduled days as no_trade_hold (0 executed) -> Layer 1 passes (0 missing),
    #    but dual clock is unmet (0/6 completed executed cycles) -> pending, NEVER pass!
    all_holds_daily = [
        paper.CycleSlippageRecord(
            cycle_id=f"D-ONLYHOLD-{i}",
            as_of_date=d,
            cycle_kind="scheduled",
            outcome="no_trade_hold",
        )
        for i, d in enumerate(nyse_63)
    ]
    v_all_holds = paper.evaluate_paper_e5(
        stop_spec=spec_daily,
        trading_dates=nyse_63,
        period_net_returns=rets,
        equity_curve=curve,
        initial_equity_usd=10_000.0,
        cycle_slippages=all_holds_daily,
        risk_free_returns=rf,
    )
    assert v_all_holds.layer1_engineering_passed
    assert v_all_holds.missing_scheduled_cycles == 0
    assert v_all_holds.no_trade_scheduled_cycles == 63
    assert v_all_holds.completed_rebalance_cycles == 0
    assert v_all_holds.total_executed_cycles == 0
    assert v_all_holds.slippage_excess_ci95_upper_bps is None
    assert not v_all_holds.dual_clock_met
    assert v_all_holds.status == "pending"

    # 5. Scheduled unfilled (fill_ratio=0) + partial executed (fill_ratio=0.5) ->
    #    both count as incomplete_rebalance_cycles (fail Layer 1), partial enters slippage CI95
    #    while unfilled does not!
    mixed_fail = [
        *only_6_daily,
        paper.CycleSlippageRecord(
            cycle_id="D-PARTIAL",
            as_of_date=nyse_63[6],
            executed_notional_usd=1000.0,
            realized_slippage_bps=9.0,  # ugly partial slippage MUST enter all_executed CI95
            budgeted_slippage_bps=3.0,
            fill_ratio=0.5,
            cycle_kind="scheduled",
            outcome="executed",
        ),
        paper.CycleSlippageRecord(
            cycle_id="D-UNFILLED",
            as_of_date=nyse_63[7],
            cycle_kind="scheduled",
            outcome="unfilled",
        ),
        *[
            paper.CycleSlippageRecord(
                cycle_id=f"D-H-{i}",
                as_of_date=nyse_63[i],
                cycle_kind="scheduled",
                outcome="no_trade_hold",
            )
            for i in range(8, 63)
        ],
    ]
    v_mixed = paper.evaluate_paper_e5(
        stop_spec=spec_daily,
        trading_dates=nyse_63,
        period_net_returns=rets,
        equity_curve=curve,
        initial_equity_usd=10_000.0,
        cycle_slippages=mixed_fail,
        risk_free_returns=rf,
    )
    assert v_mixed.status == "fail"
    assert v_mixed.missing_scheduled_cycles == 0
    assert v_mixed.completed_rebalance_cycles == 6
    assert v_mixed.incomplete_rebalance_cycles == 2
    assert v_mixed.total_executed_cycles == 7  # 6 completed + 1 partial; unfilled excluded
    assert "incomplete_rebalance_cycle_breach" in v_mixed.fail_reasons
    assert "slippage_ci95_exceeds_budget" in v_mixed.fail_reasons

    # 6. Unfilled emergency_risk fails Layer 1 explicitly.
    emerg_unfilled = [
        *full_daily_with_holds,
        paper.CycleSlippageRecord(
            cycle_id="E-UNFILLED",
            as_of_date=nyse_63[10],
            cycle_kind="emergency_risk",
            outcome="unfilled",
        ),
    ]
    v_emerg_unf = paper.evaluate_paper_e5(
        stop_spec=spec_daily,
        trading_dates=nyse_63,
        period_net_returns=rets,
        equity_curve=curve,
        initial_equity_usd=10_000.0,
        cycle_slippages=emerg_unfilled,
        risk_free_returns=rf,
    )
    assert v_emerg_unf.status == "fail"
    assert v_emerg_unf.emergency_risk_cycles == 1
    assert v_emerg_unf.total_executed_cycles == 6
    assert "unfilled_emergency_risk_cycle" in v_emerg_unf.fail_reasons

    # 7. Store round-trip for outcome="no_trade_hold" / "unfilled" & rejection of missing outcome.
    store = storage.LocalStore(tmp_path)
    paper.init_paper_session_store(
        store,
        spec_daily,
        initial_equity_usd=10_000.0,
        accounting_mode="cash_and_holdings",
        created_at_utc=_utc(2027, 2, 1, 0, 0),
    )
    paper.append_paper_day_record(
        store,
        spec_daily.strategy_id,
        day=nyse_63[0],
        as_of_utc=datetime(nyse_63[0].year, nyse_63[0].month, nyse_63[0].day, 21, 0, tzinfo=UTC),
        equity_usd=10_001.0,
        period_net_return=0.0001,
        drawdown_pct=0.0,
        risk_free_return=0.0001,
        rebalance_cycle=paper.CycleSlippageRecord(
            cycle_id="STORE-HOLD-0",
            as_of_date=nyse_63[0],
            cycle_kind="scheduled",
            outcome="no_trade_hold",
        ),
    )
    v_store_hold, _, _ = paper.evaluate_stored_paper_session(
        store, spec_daily.strategy_id, write_report=False
    )
    assert v_store_hold.status == "pending"
    assert v_store_hold.missing_scheduled_cycles == 0
    assert v_store_hold.no_trade_scheduled_cycles == 1
    assert v_store_hold.completed_rebalance_cycles == 0

    # Stored record missing "outcome" (even with valid SHA-256) raises PaperIntegrityError.
    day0_path = tmp_path / paper.paper_day_key(spec_daily.strategy_id, nyse_63[0])
    raw_doc = json.loads(day0_path.read_text("utf-8"))
    del raw_doc["rebalance_cycles"][0]["outcome"]
    body_no_out = {k: v for k, v in raw_doc.items() if k != "record_sha256"}
    raw_doc["record_sha256"] = hashlib.sha256(
        json.dumps(body_no_out, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    ).hexdigest()
    day0_path.write_text(json.dumps(raw_doc, sort_keys=True, separators=(",", ":")), "utf-8")
    with pytest.raises(paper.PaperIntegrityError, match="outcome"):
        paper.evaluate_stored_paper_session(store, spec_daily.strategy_id, write_report=False)


def test_r51_p2_scheduled_rebalance_dates_window_end_invariance_and_holidays() -> None:
    """Round 51 P2-B: Weekly/monthly schedules must be invariant to rolling window end date."""
    # 1. Reviewer's exact crypto weekly repro (2027-02-01 is Mon, 2027-02-07 is Sun):
    #    mid-week end 2027-02-04 MUST NOT emit 2027-02-04 as a weekly rebalance date!
    assert (
        paper.scheduled_rebalance_dates(
            "crypto_utc_daily", date(2027, 2, 1), date(2027, 2, 4), "weekly"
        )
        == ()
    )
    assert paper.scheduled_rebalance_dates(
        "crypto_utc_daily", date(2027, 2, 1), date(2027, 2, 7), "weekly"
    ) == (date(2027, 2, 7),)
    assert paper.scheduled_rebalance_dates(
        "crypto_utc_daily", date(2027, 2, 1), date(2027, 2, 10), "weekly"
    ) == (date(2027, 2, 7),)

    # 2. NYSE weekly across weekend & Good Friday holiday (2027-03-26 is Good Friday ->
    #    actual last trading day of that ISO week is Thu 2027-03-25).
    assert not calendar.is_trading_day("nyse_trading_days", date(2027, 3, 26))
    assert (
        paper.scheduled_rebalance_dates(
            "nyse_trading_days", date(2027, 3, 22), date(2027, 3, 24), "weekly"
        )
        == ()
    )
    assert paper.scheduled_rebalance_dates(
        "nyse_trading_days", date(2027, 3, 22), date(2027, 3, 25), "weekly"
    ) == (date(2027, 3, 25),)
    assert paper.scheduled_rebalance_dates(
        "nyse_trading_days", date(2027, 3, 22), date(2027, 3, 31), "weekly"
    ) == (date(2027, 3, 25),)

    # 3. NYSE monthly across mid-month end, weekend month-end (Feb 2027 -> Fri 2027-02-26),
    #    and holiday month-end (May 2027 ends on Mon 2027-05-31 Memorial Day -> Fri 2027-05-28).
    assert not calendar.is_trading_day("nyse_trading_days", date(2027, 5, 31))
    assert (
        paper.scheduled_rebalance_dates(
            "nyse_trading_days", date(2027, 2, 1), date(2027, 2, 15), "monthly"
        )
        == ()
    )
    assert paper.scheduled_rebalance_dates(
        "nyse_trading_days", date(2027, 2, 1), date(2027, 2, 26), "monthly"
    ) == (date(2027, 2, 26),)
    assert paper.scheduled_rebalance_dates(
        "nyse_trading_days", date(2027, 2, 1), date(2027, 3, 15), "monthly"
    ) == (date(2027, 2, 26),)
    assert paper.scheduled_rebalance_dates(
        "nyse_trading_days", date(2027, 2, 1), date(2027, 3, 31), "monthly"
    ) == (date(2027, 2, 26), date(2027, 3, 31))
    assert (
        paper.scheduled_rebalance_dates(
            "nyse_trading_days", date(2027, 5, 3), date(2027, 5, 27), "monthly"
        )
        == ()
    )
    assert paper.scheduled_rebalance_dates(
        "nyse_trading_days", date(2027, 5, 3), date(2027, 5, 28), "monthly"
    ) == (date(2027, 5, 28),)
    assert paper.scheduled_rebalance_dates(
        "nyse_trading_days", date(2027, 5, 3), date(2027, 6, 15), "monthly"
    ) == (date(2027, 5, 28),)

    # 4. Explicit rebalance_weekday behavior preserved across holidays:
    #    - NYSE Monday (weekday=0) on Memorial Day 2027-05-31 rolls forward to Tue 2027-06-01.
    #    - NYSE Friday (weekday=4) on Good Friday 2027-03-26 rolls back to Thu 2027-03-25.
    assert paper.scheduled_rebalance_dates(
        "nyse_trading_days", date(2027, 5, 31), date(2027, 6, 4), "weekly", rebalance_weekday=0
    ) == (date(2027, 6, 1),)
    assert paper.scheduled_rebalance_dates(
        "nyse_trading_days", date(2027, 3, 22), date(2027, 3, 26), "weekly", rebalance_weekday=4
    ) == (date(2027, 3, 25),)

    # 5. Exhaustive prefix-stability property across 90 rolling end dates for BOTH calendars
    #    and ALL schedule modes: extending end never alters or drops prior scheduled dates.
    start = date(2027, 2, 1)
    full_end = date(2027, 6, 10)
    for cal_id in ("crypto_utc_daily", "nyse_trading_days"):
        for cadence, wd in (
            ("daily", None),
            ("weekly", None),
            ("weekly", 2),
            ("monthly", None),
        ):
            full_sched = paper.scheduled_rebalance_dates(
                cal_id, start, full_end, cadence, rebalance_weekday=wd
            )
            for offset in range(1, 95, 3):
                sub_end = start + timedelta(days=offset)
                sub_sched = paper.scheduled_rebalance_dates(
                    cal_id, start, sub_end, cadence, rebalance_weekday=wd
                )
                expected_prefix = tuple(d for d in full_sched if d <= sub_end)
                assert sub_sched == expected_prefix, (
                    f"Prefix instability for {cal_id}/{cadence}/{wd} at {sub_end}: "
                    f"{sub_sched} != {expected_prefix}"
                )

    # 6. Shared calendar.expected_segment_dates semantics for fixed segments remain untouched.
    assert calendar.expected_segment_dates(
        "crypto_utc_daily", date(2027, 2, 1), date(2027, 2, 4), frequency="weekly"
    ) == (date(2027, 2, 4),)


# --- 7. Round 52 Independent Review Regression Tests (P65-01 & P65-02) ---


def _portfolio_state_snapshot(port: paper.PaperPortfolio) -> tuple[object, ...]:
    return (
        port.cash_usd,
        dict(port.positions),
        dict(port.avg_entry_prices),
        dict(port.last_mark_prices),
        port.last_as_of_utc,
        port.last_equity_usd,
        port.peak_equity_usd,
        port.cumulative_realized_pnl_usd,
        port.cumulative_fees_usd,
        port.cumulative_cashflows_usd,
        port.total_reconciliation_errors,
        port.busted,
    )


@pytest.mark.parametrize("mode", ["cash_and_holdings", "perp_margin"])
def test_p65_01_portfolio_missing_mark_is_atomic_and_recoverable(
    mode: paper.AccountingMode,
) -> None:
    """P65-01 regression: missing marks fail closed atomically without mutating state."""
    t0 = _utc(2027, 3, 1, 0, 0)
    t1 = _utc(2027, 3, 2, 0, 0)
    t2 = _utc(2027, 3, 3, 0, 0)
    t3 = _utc(2027, 3, 4, 0, 0)

    port = paper.PaperPortfolio(
        initial_cash_usd=20_000.0,
        start_time_utc=t0,
        accounting_mode=mode,
    )

    # Case 1: New buy fill with missing ending mark -> rejected; cash not debited, no open pos.
    buy_a = paper.FillEvent(
        intent_id="b-a",
        symbol="ASSET_A",
        side="buy",
        execution_style="market",
        fill_time=_utc(2027, 3, 1, 12, 0),
        quantity=10.0,
        fill_price=100.0,
        reference_price=100.0,
        notional_usd=1000.0,
        reference_notional_usd=1000.0,
        fee_usd=1.0,
        slippage_bps=0.0,
    )
    snap0 = _portfolio_state_snapshot(port)
    with pytest.raises(ValueError, match=r"missing_mark_price.*ASSET_A"):
        port.step_period(as_of_utc=t1, fills=[buy_a], mark_prices={})
    assert _portfolio_state_snapshot(port) == snap0

    # Recovery for Case 1: supply complete mark -> advances cleanly with zero recon diff.
    s1 = port.step_period(as_of_utc=t1, fills=[buy_a], mark_prices={"ASSET_A": 102.0})
    assert s1.reconciliation_ok
    assert math.isclose(s1.reconciliation_diff_usd, 0.0, abs_tol=1e-9)

    # Case 2: Open holding ASSET_A missing mark next period -> rejected atomically.
    snap1 = _portfolio_state_snapshot(port)
    with pytest.raises(ValueError, match=r"missing_mark_price.*ASSET_A"):
        port.step_period(as_of_utc=t2, fills=[], mark_prices={}, cashflows_usd=5.0)
    assert _portfolio_state_snapshot(port) == snap1

    # Case 3: Multi-asset portfolio — buy ASSET_B while holding ASSET_A, omit ASSET_B mark
    # (and omit ASSET_A mark in second attempt) -> zero partial settlement of either asset.
    buy_b = paper.FillEvent(
        intent_id="b-b",
        symbol="ASSET_B",
        side="buy",
        execution_style="market",
        fill_time=_utc(2027, 3, 2, 12, 0),
        quantity=5.0,
        fill_price=200.0,
        reference_price=200.0,
        notional_usd=1000.0,
        reference_notional_usd=1000.0,
        fee_usd=2.0,
        slippage_bps=0.0,
    )
    with pytest.raises(ValueError, match=r"missing_mark_price.*ASSET_B"):
        port.step_period(as_of_utc=t2, fills=[buy_b], mark_prices={"ASSET_A": 105.0})
    assert _portfolio_state_snapshot(port) == snap1

    with pytest.raises(ValueError, match=r"missing_mark_price.*ASSET_A"):
        port.step_period(as_of_utc=t2, fills=[buy_b], mark_prices={"ASSET_B": 210.0})
    assert _portfolio_state_snapshot(port) == snap1

    # Recovery after restoring complete multi-asset marks from unchanged last_as_of_utc.
    s2 = port.step_period(
        as_of_utc=t2,
        fills=[buy_b],
        mark_prices={"ASSET_A": 105.0, "ASSET_B": 210.0},
        cashflows_usd=5.0,
    )
    assert s2.reconciliation_ok
    assert math.isclose(s2.reconciliation_diff_usd, 0.0, abs_tol=1e-9)
    assert port.last_as_of_utc == t2
    assert set(port.positions) == {"ASSET_A", "ASSET_B"}

    # Case 4: Missing prior mark for open holding -> rejected (no avg_entry fallback).
    port_corrupt = paper.PaperPortfolio(
        initial_cash_usd=20_000.0,
        start_time_utc=t0,
        accounting_mode=mode,
    )
    port_corrupt.step_period(as_of_utc=t1, fills=[buy_a], mark_prices={"ASSET_A": 102.0})
    port_corrupt.last_mark_prices.pop("ASSET_A")
    snap_corrupt = _portfolio_state_snapshot(port_corrupt)
    with pytest.raises(ValueError, match=r"missing_prev_mark_price.*ASSET_A"):
        port_corrupt.step_period(as_of_utc=t2, fills=[], mark_prices={"ASSET_A": 103.0})
    assert _portfolio_state_snapshot(port_corrupt) == snap_corrupt

    # Case 5: Disallowed short in cash_and_holdings also rolls back atomically.
    if mode == "cash_and_holdings":
        snap2 = _portfolio_state_snapshot(port)
        bad_short = paper.FillEvent(
            intent_id="bad-short",
            symbol="ASSET_A",
            side="sell",
            execution_style="market",
            fill_time=_utc(2027, 3, 3, 12, 0),
            quantity=100.0,
            fill_price=105.0,
            reference_price=105.0,
            notional_usd=10500.0,
            reference_notional_usd=10500.0,
            fee_usd=1.0,
            slippage_bps=0.0,
        )
        with pytest.raises(ValueError, match="short_disallowed:ASSET_A"):
            port.step_period(
                as_of_utc=t3,
                fills=[bad_short],
                mark_prices={"ASSET_A": 105.0, "ASSET_B": 210.0},
            )
        assert _portfolio_state_snapshot(port) == snap2


def test_p65_02_stop_monitor_strict_timestamp_monotonicity_and_store_alignment(
    tmp_path: Path,
) -> None:
    """P65-02 regression: reject duplicate/out-of-order timestamps before mutating monitor."""
    proto = verdict.load_protocol_spec()
    spec = paper.StopConditionsSpec(
        strategy_id="u2-p65-02",
        universe="U2",
        return_basis="excess_over_risk_free",
        expected_annual_vol=0.10,
        cusum_spec=_u2_cusum(warn_h=7.0, retire_h=10.0),
        hard_drawdown_cap_sigma=3.0,
        max_daily_loss_pct=0.04,
    )
    mon = paper.StopMonitor(spec, proto)
    assert mon.last_as_of_utc is None

    t1 = _utc(2027, 3, 1, 21, 0)
    t2 = _utc(2027, 3, 2, 21, 0)
    t3 = _utc(2027, 3, 3, 21, 0)
    t4 = _utc(2027, 3, 4, 21, 0)

    c1 = mon.check_step(
        as_of_utc=t2,
        period_net_return=-0.01,
        period_excess_return=-0.01,
        drawdown_pct=0.01,
    )
    assert not c1.halted
    assert mon.last_as_of_utc == t2
    assert len(mon._excess_returns) == 1

    # Duplicate timestamp rejected; CUSUM sample count and state remain unchanged.
    with pytest.raises(ValueError, match="严格递增"):
        mon.check_step(
            as_of_utc=t2,
            period_net_return=-0.01,
            period_excess_return=-0.01,
            drawdown_pct=0.01,
        )
    assert mon.last_as_of_utc == t2
    assert len(mon._excess_returns) == 1
    assert mon._consecutive_data_gaps == 0

    # Out-of-order earlier timestamp (Day 1 after Day 2) rejected; state unchanged.
    with pytest.raises(ValueError, match="严格递增"):
        mon.check_step(
            as_of_utc=t1,
            period_net_return=-0.05,
            period_excess_return=-0.05,
            drawdown_pct=0.35,
            data_gap=True,
        )
    assert not mon.halted
    assert mon.last_as_of_utc == t2
    assert len(mon._excess_returns) == 1
    assert mon._consecutive_data_gaps == 0

    # Trigger hard stop on t3; post-halt duplicate/out-of-order still rejected,
    # while strictly newer t4 returns latched halt without appending samples or un-halting.
    c_halt = mon.check_step(
        as_of_utc=t3,
        period_net_return=-0.05,
        period_excess_return=-0.05,
        drawdown_pct=0.06,
    )
    assert c_halt.halted and c_halt.hard_stop_triggered
    assert "daily_loss_breach" in c_halt.hard_stop_reasons
    assert len(mon._excess_returns) == 2

    with pytest.raises(ValueError, match="严格递增"):
        mon.check_step(
            as_of_utc=t3,
            period_net_return=0.01,
            period_excess_return=0.01,
            drawdown_pct=0.0,
        )
    with pytest.raises(ValueError, match="严格递增"):
        mon.check_step(
            as_of_utc=t2,
            period_net_return=0.01,
            period_excess_return=0.01,
            drawdown_pct=0.0,
        )

    c_post = mon.check_step(
        as_of_utc=t4,
        period_net_return=0.02,
        period_excess_return=0.02,
        drawdown_pct=0.0,
    )
    assert c_post.halted
    assert not c_post.hard_stop_triggered
    assert c_post.hard_stop_reasons == c_halt.hard_stop_reasons
    assert len(mon._excess_returns) == 2
    assert mon.last_as_of_utc == t4

    # Normal sequential CUSUM + t-HAC hard-stop paths continue to fire cleanly.
    spec_stat = paper.StopConditionsSpec(
        strategy_id="u2-p65-02-stat",
        universe="U2",
        return_basis="excess_over_risk_free",
        expected_annual_vol=0.10,
        cusum_spec=_u2_cusum(warn_h=3.0, retire_h=5.0),
        max_daily_loss_pct=0.05,
        hard_drawdown_cap_sigma=3.5,
        min_periods_for_t_hac_stop=20,
    )
    mon_stat = paper.StopMonitor(spec_stat, proto)
    fired_cusum = False
    for idx in range(1, 30):
        step_r = -0.008 if idx % 2 == 0 else -0.004
        res = mon_stat.check_step(
            as_of_utc=_utc(2027, 4, idx, 21, 0),
            period_net_return=step_r,
            period_excess_return=step_r,
            drawdown_pct=min(0.25, 0.005 * idx),
        )
        if res.hard_stop_triggered:
            fired_cusum = "cusum_retired" in res.hard_stop_reasons
            break
    assert fired_cusum

    # Store layer alignment: trading-day ordering and UTC timestamp ordering never contradict.
    store = storage.LocalStore(tmp_path)
    paper.init_paper_session_store(
        store,
        spec,
        initial_equity_usd=10_000.0,
        accounting_mode="cash_and_holdings",
        created_at_utc=_utc(2027, 3, 1, 0, 0),
    )
    paper.append_paper_day_record(
        store,
        spec.strategy_id,
        day=date(2027, 3, 1),
        as_of_utc=_utc(2027, 3, 1, 21, 0),
        equity_usd=10_010.0,
        period_net_return=0.001,
        drawdown_pct=0.0,
        risk_free_return=0.0001,
    )
    with pytest.raises(ValueError, match=r"时间戳.*严格晚于"):
        paper.append_paper_day_record(
            store,
            spec.strategy_id,
            day=date(2027, 3, 2),
            as_of_utc=_utc(2027, 3, 1, 21, 0),
            equity_usd=10_020.0,
            period_net_return=0.001,
            drawdown_pct=0.0,
            risk_free_return=0.0001,
        )


def test_p65_03_compliance_doc_separates_binance_layers_and_evidence_boundaries() -> None:
    """P65-03 regression: compliance doc must separate Binance layers and never infer
    user eligibility from Tokyo server location."""
    repo_root = Path(__file__).resolve().parents[1]
    text = (repo_root / "docs" / "compliance.md").read_text("utf-8")

    # Legacy improper deduction must be absent.
    assert "东京区不在名单上" not in text

    # Three distinct layers must be explicitly separated.
    assert "Binance Vision 公开历史归档" in text
    assert "Binance 公开免鉴权只读行情 API" in text
    assert "Binance 账户、鉴权交易 API 与实盘服务" in text

    # Explicit evidence boundary: server location does not prove user eligibility.
    assert "绝不构成使用者居住地资格" in text
    assert "尚未确认 / 不得据此认定已获授权" in text
    assert "https://data.binance.vision/terms-of-use.html" in text
    assert "https://www.binance.com/en/terms" in text
