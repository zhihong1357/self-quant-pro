"""The cross-sectional engine, on tables small enough to check by hand."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import polars as pl
import pytest

from sqp.research import engine

H = timedelta(hours=1)


def at(hour: int) -> datetime:
    return datetime(2022, 1, 1, tzinfo=UTC) + hour * H


def klines(bars: dict[str, list[tuple[int, float]]]) -> pl.DataFrame:
    """symbol -> [(hour the bar becomes knowable, close)]."""
    rows = [(s, at(h), c) for s, items in bars.items() for h, c in items]
    return pl.DataFrame(rows, schema=["symbol", "knowable_time", "close"], orient="row")


def test_rebalance_times_include_both_ends():
    assert engine.rebalance_times(at(0), at(16), 8 * H) == [at(0), at(8), at(16)]
    with pytest.raises(ValueError):
        engine.rebalance_times(at(0), at(1), timedelta(0))


def test_prices_are_the_latest_knowable_bar_and_staleness_decides_tradability():
    k = klines({"A": [(0, 10.0), (1, 11.0), (2, 12.0)], "B": [(0, 5.0)]})
    p = engine.prices_at(k, [at(1), at(2), at(3)], max_staleness=H)
    rows = {(r["symbol"], r["time"]): (r["price"], r["fresh"]) for r in p.to_dicts()}
    assert rows[("A", at(1))] == (11.0, True)
    assert rows[("A", at(3))] == (12.0, True)  # one hour old is still fresh
    assert rows[("B", at(1))] == (5.0, True)
    assert rows[("B", at(2))] == (5.0, False)  # stopped trading: stale, price kept


def test_bad_bars_are_ignored_and_duplicate_bars_resolve_the_same_way_every_run():
    k = klines({"A": [(0, 10.0), (0, 12.0), (1, 0.0), (2, float("nan"))]})
    p = engine.prices_at(k, [at(0), at(1), at(2)], max_staleness=2 * H)
    assert p["price"].to_list() == [12.0, 12.0, 12.0]  # the larger duplicate; 0 and NaN skipped
    shuffled = engine.prices_at(k.reverse(), [at(0), at(1), at(2)], max_staleness=2 * H)
    assert shuffled.equals(p)


def test_a_symbol_has_no_price_before_its_first_bar():
    p = engine.prices_at(klines({"A": [(0, 1.0)], "N": [(2, 1.0)]}), [at(1), at(2)], H)
    assert set(map(tuple, p.select("symbol", "time").rows())) == {
        ("A", at(1)),
        ("A", at(2)),
        ("N", at(2)),
    }


def test_a_delisted_contract_exits_at_its_last_price_instead_of_vanishing():
    k = klines({"B": [(0, 100.0), (1, 50.0)]})  # falls by half, then stops trading
    prices = engine.prices_at(k, [at(0), at(1), at(2)], max_staleness=timedelta(0))
    r = engine.period_returns(prices).to_dicts()
    assert [(x["time"], x["ret"]) for x in r] == [(at(0), -0.5), (at(1), 0.0)]


def ten_signals(time: datetime, knowable: datetime | None = None) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "symbol": [f"S{i}" for i in range(10)],
            "time": [time] * 10,
            "value": [float(i) for i in range(10)],
            "knowable_time": [knowable or time] * 10,
        }
    )


def fresh(symbols: list[str], time: datetime) -> pl.DataFrame:
    return pl.DataFrame({"symbol": symbols, "time": [time] * len(symbols), "fresh": True})


def test_quintiles_are_dollar_neutral_with_gross_exposure_one():
    w = engine.quantile_weights(
        ten_signals(at(0)),
        fresh([f"S{i}" for i in range(10)], at(0)),
        groups=5,
        long="low",
        min_names=10,
    )
    weights = dict(zip(w["symbol"], w["weight"], strict=True))
    assert weights == {"S0": 0.25, "S1": 0.25, "S8": -0.25, "S9": -0.25}
    high = engine.quantile_weights(
        ten_signals(at(0)),
        fresh([f"S{i}" for i in range(10)], at(0)),
        groups=5,
        long="high",
        min_names=10,
    )
    assert dict(zip(high["symbol"], high["weight"], strict=True))["S9"] == 0.25


def test_too_few_names_give_no_portfolio_and_stale_names_are_skipped():
    names = [f"S{i}" for i in range(10)]
    signal = ten_signals(at(0))
    assert engine.quantile_weights(
        signal, fresh(names, at(0)), groups=5, long="low", min_names=11
    ).is_empty()
    tradable = fresh(names, at(0)).with_columns(fresh=pl.col("symbol") != "S0")
    w = engine.quantile_weights(signal, tradable, groups=3, long="low", min_names=9)
    assert "S0" not in w["symbol"].to_list()


def test_ties_are_broken_by_symbol_and_bad_values_are_no_signal():
    signal = ten_signals(at(0)).with_columns(
        value=pl.Series([1.0, 1.0, 5.0, 5.0, 5.0, 5.0, 9.0, 9.0, float("nan"), float("inf")])
    )
    w = engine.quantile_weights(
        signal, fresh([f"S{i}" for i in range(10)], at(0)), groups=4, long="low", min_names=8
    )
    # S8 (NaN) and S9 (infinite) are not ranked at all: 8 names, 2 per group.
    assert dict(zip(w["symbol"], w["weight"], strict=True)) == {
        "S0": 0.25,
        "S1": 0.25,
        "S6": -0.25,
        "S7": -0.25,
    }


def test_a_signal_without_a_knowable_time_is_an_error():
    signal = ten_signals(at(0)).with_columns(
        knowable_time=pl.when(pl.col("symbol") == "S3").then(None).otherwise(pl.col("time"))
    )
    with pytest.raises(ValueError, match="缺少可知时间"):
        engine.quantile_weights(
            signal, fresh([f"S{i}" for i in range(10)], at(0)), groups=5, long="low", min_names=5
        )


def test_fewer_names_than_groups_could_leave_a_side_empty_so_it_is_refused():
    with pytest.raises(ValueError, match="美元中性"):
        engine.quantile_weights(
            ten_signals(at(0)), fresh(["S0"], at(0)), groups=5, long="low", min_names=4
        )


def test_a_signal_not_yet_knowable_is_an_error():
    with pytest.raises(ValueError, match="前视"):
        engine.quantile_weights(
            ten_signals(at(0), knowable=at(1)),
            fresh([f"S{i}" for i in range(10)], at(0)),
            groups=5,
            long="low",
            min_names=5,
        )


def test_returns_carry_turnover_and_costs_by_hand():
    times = [at(0), at(1)]
    weights = pl.DataFrame(
        {
            "symbol": ["X", "Y", "X", "Y"],
            "time": [times[0]] * 2 + [times[1]] * 2,
            "weight": [0.5, -0.5] * 2,
        }
    )
    returns = pl.DataFrame(
        {
            "symbol": ["X", "Y", "X", "Y"],
            "time": [times[0]] * 2 + [times[1]] * 2,
            "next_time": [at(1)] * 2 + [at(2)] * 2,
            "ret": [0.10, -0.10, 0.0, 0.0],
        }
    )
    carry = pl.DataFrame({"symbol": ["X", "Y"], "time": [times[0]] * 2, "carry": [-0.01, -0.02]})
    out = engine.portfolio_returns(weights, returns, carry=carry, cost_rate=0.001).to_dicts()
    first, second = out
    assert first["gross"] == pytest.approx(0.10)  # long X +10 %, short Y -10 %
    assert first["carry"] == pytest.approx(0.5 * -0.01 + -0.5 * -0.02)  # short receives
    assert first["turnover"] == pytest.approx(1.0)  # from cash into gross exposure 1
    assert first["net"] == pytest.approx(0.10 + 0.005 - 0.001)
    # The account grew by 1 + 0.10 + 0.005 (prices plus funding, which is cash), so
    # before the second rebalance X is 0.5 * 1.1 / 1.105 of it and Y -0.5 * 0.9 / 1.105.
    traded = abs(0.5 - 0.5 * 1.1 / 1.105) + abs(-0.5 + 0.5 * 0.9 / 1.105)
    assert second["turnover"] == pytest.approx(traded)
    assert second["cost"] == pytest.approx(0.001 * traded)
    assert (first["longs"], first["shorts"]) == (1, 1)


def test_closing_at_a_time_with_too_few_names_is_charged_to_the_period_before():
    """Portfolios at hours 0 and 2; hour 1 had too few names, so the first portfolio is
    closed there and the second opened from cash. The last time (3) is not a trade."""
    times = [at(0), at(1), at(2), at(3)]
    weights = pl.DataFrame(
        {
            "symbol": ["X", "Y", "X", "Y"],
            "time": [times[0]] * 2 + [times[2]] * 2,
            "weight": [0.5, -0.5] * 2,
        }
    )
    returns = pl.DataFrame(
        {
            "symbol": ["X", "Y"] * 3,
            "time": [times[0]] * 2 + [times[1]] * 2 + [times[2]] * 2,
            "next_time": [times[1]] * 2 + [times[2]] * 2 + [times[3]] * 2,
            "ret": [0.10, -0.10, 0.0, 0.0, 0.0, 0.0],
        }
    )
    first, second = engine.portfolio_returns(weights, returns, cost_rate=0.001).to_dicts()
    closing = 0.5 * 1.1 / 1.1 + 0.5 * 0.9 / 1.1  # the drifted weights at hour 1
    assert first["time"] == times[0]
    assert first["turnover"] == pytest.approx(1.0 + closing)
    assert first["cost"] == pytest.approx(0.001 * (1.0 + closing))
    assert second["turnover"] == pytest.approx(1.0)  # from cash again; nothing at hour 3
    assert second["net"] == pytest.approx(-0.001)


def test_an_exchange_wide_outage_still_charges_the_close_out():
    """At hour 1 nothing has a fresh price, so `returns` has no row for it at all; the
    first portfolio is still closed there and pays for it (Gemini's second review)."""
    weights = pl.DataFrame(
        {"symbol": ["X", "Y"] * 2, "time": [at(0)] * 2 + [at(2)] * 2, "weight": [0.5, -0.5] * 2}
    )
    returns = pl.DataFrame(
        {
            "symbol": ["X", "Y"] * 2,
            "time": [at(0)] * 2 + [at(2)] * 2,
            "next_time": [at(1)] * 2 + [at(3)] * 2,
            "ret": [0.10, -0.10, 0.0, 0.0],
        }
    )
    first, second = engine.portfolio_returns(weights, returns, cost_rate=0.001).to_dicts()
    closing = 0.5 * 1.1 / 1.1 + 0.5 * 0.9 / 1.1
    assert first["turnover"] == pytest.approx(1.0 + closing)
    assert second["turnover"] == pytest.approx(1.0)  # nothing charged at the last time


def test_a_period_that_wipes_out_the_account_is_an_error():
    weights = pl.DataFrame({"symbol": ["X", "Y"], "time": [at(0)] * 2, "weight": [0.5, -0.5]})
    returns = pl.DataFrame(
        {"symbol": ["X", "Y"], "time": [at(0)] * 2, "next_time": [at(1)] * 2, "ret": [-1.0, 1.0]}
    )
    with pytest.raises(ValueError, match="亏光"):
        engine.portfolio_returns(weights, returns)


def test_a_cost_table_charges_each_contract_its_own_rate():
    """Y is replaced by Z at hour 1: Y's exit pays Y's rate, Z's entry Z's."""
    weights = pl.DataFrame(
        {
            "symbol": ["X", "Y", "X", "Z"],
            "time": [at(0), at(0), at(1), at(1)],
            "weight": [0.5, -0.5, 0.5, -0.5],
        }
    )
    returns = pl.DataFrame(
        {
            "symbol": ["X", "Y", "X", "Z"],
            "time": [at(0), at(0), at(1), at(1)],
            "next_time": [at(1), at(1), at(2), at(2)],
            "ret": [0.0] * 4,
        }
    )
    rates = pl.DataFrame(
        {
            "symbol": ["X", "Y", "Z"] * 2,
            "time": [at(0)] * 3 + [at(1)] * 3,
            "cost_rate": [0.001, 0.002, 0.003] * 2,
        }
    )
    first, second = engine.portfolio_returns(weights, returns, cost_rate=rates).to_dicts()
    assert first["cost"] == pytest.approx(0.5 * 0.001 + 0.5 * 0.002)
    assert second["cost"] == pytest.approx(0.5 * 0.002 + 0.5 * 0.003)  # out of Y, into Z
    assert second["turnover"] == pytest.approx(1.0)
    without_z = rates.filter(~((pl.col("symbol") == "Z") & (pl.col("time") == at(1))))
    with pytest.raises(ValueError, match="成本表缺少"):
        engine.portfolio_returns(weights, returns, cost_rate=without_z)


def test_a_key_that_appears_twice_is_an_error_not_counted_twice():
    weights = pl.DataFrame({"symbol": ["X"], "time": [at(0)], "weight": [0.5]})
    returns = pl.DataFrame({"symbol": ["X"], "time": [at(0)], "next_time": [at(1)], "ret": [0.1]})
    carry = pl.DataFrame({"symbol": ["X", "X"], "time": [at(0)] * 2, "carry": [0.01, 0.01]})
    with pytest.raises(ValueError, match="资金费表里有重复"):
        engine.portfolio_returns(weights, returns, carry=carry)
    with pytest.raises(ValueError, match="权重表里有重复"):
        engine.portfolio_returns(pl.concat([weights, weights]), returns)
    twice = pl.concat([ten_signals(at(0)), ten_signals(at(0))])
    with pytest.raises(ValueError, match="信号里有重复"):
        engine.quantile_weights(
            twice, fresh([f"S{i}" for i in range(10)], at(0)), groups=5, long="low", min_names=5
        )


def test_positions_earn_the_next_period_not_the_one_that_made_the_signal():
    """The look-ahead canary: a signal built from the return that just happened must
    earn the return that follows it, here zero."""
    k = klines(
        {"UP": [(0, 100.0), (1, 110.0), (2, 110.0)], "DOWN": [(0, 100.0), (1, 90.0), (2, 90.0)]}
    )
    times = [at(0), at(1), at(2)]
    prices = engine.prices_at(k, times, max_staleness=H)
    returns = engine.period_returns(prices)
    past = returns.filter(pl.col("time") == at(0)).select(
        "symbol",
        pl.lit(at(1)).cast(engine.TIME).alias("time"),
        pl.col("ret").alias("value"),
        pl.lit(at(1)).cast(engine.TIME).alias("knowable_time"),
    )
    w = engine.quantile_weights(past, prices, groups=2, long="high", min_names=2)
    out = engine.portfolio_returns(w, returns)
    assert out["gross"].to_list() == [0.0]


def test_a_holding_without_a_return_is_an_error():
    weights = pl.DataFrame({"symbol": ["X"], "time": [at(0)], "weight": [0.5]})
    returns = pl.DataFrame({"symbol": ["Y"], "time": [at(0)], "next_time": [at(1)], "ret": [0.0]})
    with pytest.raises(ValueError, match="没有这一期的收益"):
        engine.portfolio_returns(weights, returns)


def test_summary_by_hand():
    values = [0.02, -0.01, 0.03, -0.02, 0.01, 0.00, 0.02, -0.01]
    times = [datetime(2021, 12, 28, tzinfo=UTC) + timedelta(days=i) for i in range(8)]
    s = engine.summarize(pl.DataFrame({"time": times, "net": values}), periods_per_year=365)
    mean = sum(values) / 8
    sd = math.sqrt(sum((v - mean) ** 2 for v in values) / 7)
    assert s["periods"] == 8
    assert s["sharpe_annual"] == pytest.approx(mean / sd * math.sqrt(365), rel=1e-9)
    assert s["mean_annual"] == pytest.approx(mean * 365, rel=1e-9)
    assert s["max_drawdown"] == pytest.approx(-0.02, rel=1e-9)  # the -2 % day after a peak
    assert set(s["sharpe_by_year"]) == {"2021", "2022"}
    assert s["positive_quarters"] == 4  # (2,-1) (3,-2) (1,0) (2,-1) all sum to +1


def test_the_summary_handles_short_flat_and_recent_samples():
    times = [datetime(2021, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(500)]
    values = [0.01 if i < 135 else (0.02 if i % 2 else -0.01) for i in range(500)]
    s = engine.summarize(pl.DataFrame({"time": times, "net": values}), periods_per_year=365)
    recent = values[-365:]  # the last 365 days: times after the last one minus 365 days
    mean = sum(recent) / 365
    sd = math.sqrt(sum((v - mean) ** 2 for v in recent) / 364)
    assert s["sharpe_last_365_days"] == pytest.approx(mean / sd * math.sqrt(365), rel=1e-9)
    flat = engine.summarize(
        pl.DataFrame({"time": times[:5], "net": [0.0] * 5}), periods_per_year=365
    )
    assert (flat["sharpe_annual"], flat["t_stat"], flat["vol_annual"]) == (0.0, 0.0, 0.0)
    with pytest.raises(ValueError, match="至少要 4 期"):
        engine.summarize(pl.DataFrame({"time": times[:3], "net": [0.1] * 3}), periods_per_year=1)


def ar1(rho: float, n: int, seed: int) -> list[float]:
    import random

    rng, x, out = random.Random(seed), 0.0, []
    for _ in range(n):
        x = rho * x + rng.gauss(0, 1)
        out.append(0.05 + x)
    return out


def test_autocorrelation_makes_results_look_better_than_they_are_and_is_corrected():
    """With AR(1) returns the variance of the mean is (1 + rho) / (1 - rho) times what
    independent returns would give: 2.33 at rho = 0.4. Negative autocorrelation is not
    allowed to flatter a result."""
    # Over 200 seeds, with a week of 8-hour lags: rho 0.4 averages 2.23 (sd 0.17), and
    # independent returns 1.03 (at most 1.19): a slight penalty, never a bonus.
    week = 21
    assert engine.long_run_ratio(ar1(0.4, 4000, 1), week) == pytest.approx(2.33, rel=0.2)
    assert 1.0 <= engine.long_run_ratio(ar1(0.0, 4000, 2), week) < 1.25
    assert engine.long_run_ratio(ar1(-0.4, 4000, 3), week) == 1.0
    times = [datetime(2021, 1, 1, tzinfo=UTC) + timedelta(hours=8 * i) for i in range(4000)]
    s = engine.summarize(
        pl.DataFrame({"time": times, "net": ar1(0.4, 4000, 1)}), periods_per_year=1095
    )
    factor = math.sqrt(s["autocorrelation_factor"])
    assert s["sharpe_annual_hac"] == pytest.approx(s["sharpe_annual"] / factor, rel=1e-6)
    assert s["t_stat_hac"] == pytest.approx(s["t_stat"] / factor, rel=1e-6)
    assert s["sharpe_last_365_days_hac"] == pytest.approx(
        s["sharpe_last_365_days"] / factor, rel=1e-6
    )


def _ewc_by_hand(values: list[float], nu: int) -> float:
    """Independent LLSW (2018) EWC formula: (1/nu) * sum_j (sqrt(2/T) sum_t cos(...) u_t)^2."""
    n = len(values)
    mean = sum(values) / n
    u = [v - mean for v in values]
    omega = 0.0
    for j in range(1, nu + 1):
        lam = math.sqrt(2.0 / n) * sum(
            math.cos(math.pi * j * (t - 0.5) / n) * u[t - 1] for t in range(1, n + 1)
        )
        omega += lam * lam / nu
    plain = sum(x * x for x in u) / n
    return max(1.0, omega / plain)


def test_ewc_long_run_ratio_matches_llsw_formula_and_fails_closed():
    """Gate D (Decision 0041): equal-weighted cosine long-run variance ratio, floored at 1."""
    trend = [0.01 * t + (0.003 if t % 2 else -0.003) for t in range(120)]
    assert engine.ewc_long_run_ratio(trend, 12) == pytest.approx(_ewc_by_hand(trend, 12), rel=1e-12)
    assert engine.ewc_long_run_ratio(trend, 12) > 5.0  # Parseval ceiling is n/nu = 10.0
    wobble = [0.02, -0.01, 0.03, -0.02, 0.01, 0.00, 0.02, -0.01, 0.015, 0.005]
    assert engine.ewc_long_run_ratio(wobble, 4) == pytest.approx(_ewc_by_hand(wobble, 4), rel=1e-12)
    # nu is clipped to n - 1 orthogonal waves on short samples.
    assert engine.ewc_long_run_ratio(trend[:6], 12) == pytest.approx(_ewc_by_hand(trend[:6], 5))
    # Constant and near-constant series never inflate.
    assert engine.ewc_long_run_ratio([0.01] * 50, 12) == 1.0
    assert engine.ewc_long_run_ratio([0.0] * 50, 12) == 1.0
    for bad_nu in (0, -3, True, 12.0):
        with pytest.raises(ValueError, match="nu"):
            engine.ewc_long_run_ratio(trend, bad_nu)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="至少要 4 期"):
        engine.ewc_long_run_ratio([0.1, 0.2, 0.3], 12)


def test_ewc_long_run_ratio_tracks_autocorrelation_and_sees_slow_drift_bartlett_misses():
    """EWC(12) averages ~ (1+rho)/(1-rho) for AR(1); never rewards negative dependence; and
    detects a slow regime wave that lag-1 and a 20-lag Bartlett window barely register."""
    pos = [engine.ewc_long_run_ratio(ar1(0.4, 4000, s), 12) for s in range(40)]
    assert sum(pos) / len(pos) == pytest.approx(2.33, rel=0.15)
    iid = [engine.ewc_long_run_ratio(ar1(0.0, 4000, 100 + s), 12) for s in range(40)]
    assert 1.0 <= sum(iid) / len(iid) < 1.35
    assert engine.ewc_long_run_ratio(ar1(-0.4, 4000, 3), 12) == 1.0

    import random

    rng = random.Random(7)
    n = 2000
    wave = [rng.gauss(0, 1) + 0.25 * math.sin(2 * math.pi * 1.3 * t / n) for t in range(n)]
    assert engine.long_run_ratio(wave, 20) < 2.0
    assert engine.ewc_long_run_ratio(wave, 12) > 2.0


def test_results_are_rounded_to_ten_digits():
    assert engine.rounded(1 / 3) == float("0.3333333333")
    assert engine.rounded(float("nan")) is None
    # A sum that should be 0 can come out as 1e-17 on one machine and 0 on another.
    assert engine.rounded(1.1102230246251565e-16) == 0.0
    assert engine.rounded(-3e-13) == 0.0


# --- Stage 0 (Decision 0060): EWMA vol, rank hysteresis, beta neutrality, liquidation stress ---


def test_ewma_volatility_table_matches_gates_and_is_strictly_causal():
    import random

    from sqp.research import gates

    rng = random.Random(20261230)
    closes = [100.0]
    for _ in range(80):
        closes.append(closes[-1] * (1.0 + rng.gauss(0.0, 0.015)))
    rets = [closes[i] / closes[i - 1] - 1.0 for i in range(1, len(closes))]
    expected_vols = gates.ewma_volatility(
        rets, half_life=24.0, periods_per_year=8760.0, min_periods=12
    )

    k = klines({"A": [(i, c) for i, c in enumerate(closes)]})
    query_times = [at(10), at(20), at(50), at(80)]
    vt = engine.ewma_volatility_table(
        k, query_times, half_life_bars=24.0, min_bars=12, periods_per_year=8760.0
    )
    by_t = {r["time"]: (r["vol"], r["knowable_time"]) for r in vt.to_dicts()}
    assert at(10) not in by_t  # only 10 returns < min_bars=12
    assert by_t[at(20)][0] == pytest.approx(expected_vols[19], rel=1e-10)
    assert by_t[at(50)][0] == pytest.approx(expected_vols[49], rel=1e-10)
    assert by_t[at(80)][0] == pytest.approx(expected_vols[79], rel=1e-10)
    assert all(kt <= t for t, (_, kt) in by_t.items())

    # Causality: mutating closes after hour 50 MUST NOT change vol at <= hour 50!
    closes_mut = list(closes)
    for i in range(51, len(closes_mut)):
        closes_mut[i] = closes_mut[i - 1] * (1.30 if i % 2 == 0 else 0.75)
    vt_mut = engine.ewma_volatility_table(
        klines({"A": [(i, c) for i, c in enumerate(closes_mut)]}),
        query_times,
        half_life_bars=24.0,
        min_bars=12,
        periods_per_year=8760.0,
    )
    by_t_mut = {r["time"]: r["vol"] for r in vt_mut.to_dicts()}
    assert by_t_mut[at(20)] == pytest.approx(by_t[at(20)][0], rel=1e-12)
    assert by_t_mut[at(50)] == pytest.approx(by_t[at(50)][0], rel=1e-12)
    assert by_t_mut[at(80)] > by_t[at(80)][0] * 3.0


def test_rank_buffer_weights_hysteresis_inverse_vol_max_names_and_causality():
    syms = [f"S{i:02d}" for i in range(20)]
    t0, t1 = at(0), at(24)

    # At t0, S00..S02 are top 3 longs (lowest signal), S17..S19 are top 3 shorts.
    # At t1, S02 slips from rank 2 (15%) to rank 4 (25%, still inside exit_frac=0.35),
    # while S03 rises to rank 2. Hysteresis keeps S02 rather than churning it out!
    vals_t0 = [float(i) for i in range(20)]
    vals_t1 = [float(i) for i in range(20)]
    vals_t1[2] = 4.5  # S02 slips to rank 4
    vals_t1[3] = 2.5  # S03 moves into rank 2
    vals_t1[4] = 3.5

    sig = pl.DataFrame(
        {
            "symbol": syms + syms,
            "time": [t0] * 20 + [t1] * 20,
            "value": vals_t0 + vals_t1,
            "knowable_time": [t0] * 20 + [t1] * 20,
        }
    )
    trad = pl.DataFrame({"symbol": syms + syms, "time": [t0] * 20 + [t1] * 20, "fresh": True})
    vol = pl.DataFrame(
        {
            "symbol": syms + syms,
            "time": [t0] * 20 + [t1] * 20,
            "vol": ([0.20 if i == 0 else 0.80 for i in range(20)]) * 2,
            "knowable_time": [t0] * 20 + [t1] * 20,
        }
    )

    w_sharp = engine.rank_buffer_weights(
        sig, trad, long="low", enter_frac=0.15, exit_frac=0.15, min_names=10
    )
    w_buf = engine.rank_buffer_weights(
        sig,
        trad,
        long="low",
        enter_frac=0.15,
        exit_frac=0.35,
        min_names=10,
        volatility=vol,
        vol_floor=0.10,
        gross_exposure=2.0,
    )
    # Sharp cutoff drops S02 at t1; hysteresis retains S02!
    sharp_t1 = set(w_sharp.filter(pl.col("time") == t1)["symbol"].to_list())
    buf_t1_rows = w_buf.filter(pl.col("time") == t1).to_dicts()
    buf_t1 = {r["symbol"]: r["weight"] for r in buf_t1_rows}
    assert "S02" not in sharp_t1
    assert "S02" in buf_t1 and buf_t1["S02"] > 0.0

    # Exact dollar neutrality, gross exposure = 2.0, and inverse-vol ratio 4:1 (0.80/0.20).
    assert sum(buf_t1.values()) == pytest.approx(0.0, abs=1e-12)
    assert sum(abs(v) for v in buf_t1.values()) == pytest.approx(2.0, abs=1e-12)
    assert buf_t1["S00"] / buf_t1["S01"] == pytest.approx(0.80 / 0.20, rel=1e-10)

    # Small-capital max_names_per_side cap keeps <= 2 names per side and matches gross.
    w_cap = engine.rank_buffer_weights(
        sig,
        trad,
        long="low",
        enter_frac=0.25,
        exit_frac=0.40,
        min_names=10,
        max_names_per_side=2,
        max_single_weight=0.20,
        gross_exposure=1.0,
    )
    for t in (t0, t1):
        wt = w_cap.filter(pl.col("time") == t)
        assert wt.filter(pl.col("weight") > 0).height <= 2
        assert wt.filter(pl.col("weight") < 0).height <= 2
        assert wt["weight"].sum() == pytest.approx(0.0, abs=1e-12)
        assert wt["weight"].abs().max() <= 0.20 + 1e-12

    # All-equal signal values still produce strictly disjoint long & short legs.
    tied = sig.filter(pl.col("time") == t0).with_columns(value=pl.lit(1.0))
    w_tied = engine.rank_buffer_weights(
        tied, trad.filter(pl.col("time") == t0), long="low", enter_frac=0.20, exit_frac=0.40
    )
    assert w_tied.height == 8
    assert w_tied["weight"].sum() == pytest.approx(0.0, abs=1e-12)

    # Future knowable_time in volatility fails closed!
    bad_vol = vol.with_columns(knowable_time=pl.col("time") + H)
    with pytest.raises(ValueError, match="前视"):
        engine.rank_buffer_weights(sig, trad, long="low", volatility=bad_vol)


def test_beta_neutralize_weights_exact_neutrality_cap_and_causality():
    import random

    rng = random.Random(20270202)
    n_bars = 120
    btc_rets = [rng.gauss(0.0, 0.015) for _ in range(n_bars)]
    # Construct 6 alts with clear overlapping betas (longs avg ~1.8, shorts avg ~0.9).
    target_betas = {
        "L0": 2.4,
        "L1": 1.8,
        "L2": 1.2,
        "S0": 1.6,
        "S1": 0.8,
        "S2": 0.4,
    }
    bars_dict: dict[str, list[tuple[int, float]]] = {}
    btc_px = 100.0
    btc_series = [(0, btc_px)]
    for h, r in enumerate(btc_rets, start=1):
        btc_px *= 1.0 + r
        btc_series.append((h, btc_px))
    bars_dict["BTCUSDT"] = btc_series

    for sym, beta in target_betas.items():
        px = 10.0
        series = [(0, px)]
        for h, br in enumerate(btc_rets, start=1):
            r = beta * br + rng.gauss(0.0, 0.002)
            px *= 1.0 + r
            series.append((h, px))
        bars_dict[sym] = series

    k = klines(bars_dict)
    t_reb = at(100)
    raw_w = pl.DataFrame(
        {
            "symbol": ["L0", "L1", "L2", "S0", "S1", "S2"],
            "time": [t_reb] * 6,
            "weight": [1 / 6, 1 / 6, 1 / 6, -1 / 6, -1 / 6, -1 / 6],
        }
    )
    bn = engine.beta_neutralize_weights(
        raw_w, k, benchmark_symbol="BTCUSDT", lookback_bars=80, min_bars=30
    )
    w_map = dict(zip(bn["symbol"], bn["weight"], strict=True))
    # Exact dollar neutrality, exact gross exposure = 1.0, and same sign for every leg!
    assert sum(w_map.values()) == pytest.approx(0.0, abs=1e-12)
    assert sum(abs(v) for v in w_map.values()) == pytest.approx(1.0, abs=1e-12)
    assert all(w_map[s] > 0 for s in ("L0", "L1", "L2"))
    assert all(w_map[s] < 0 for s in ("S0", "S1", "S2"))
    # Net true BTC beta slashed from ~+0.45 down to near zero (< 0.03 residual estimation noise)!
    raw_net_beta = sum((1 / 6) * target_betas[s] for s in ("L0", "L1", "L2")) - sum(
        (1 / 6) * target_betas[s] for s in ("S0", "S1", "S2")
    )
    adj_net_beta = sum(w * target_betas[s] for s, w in w_map.items())
    assert abs(raw_net_beta) > 0.40
    assert abs(adj_net_beta) < 0.03

    # Feasible max_single_weight cap passes ALL post-conditions simultaneously;
    # infeasible cap (0.28 cannot neutralize L=[2.4,1.8,1.2] vs S=[1.6,0.8,0.4]) fails closed.
    bn_cap = engine.beta_neutralize_weights(
        raw_w, k, benchmark_symbol="BTCUSDT", lookback_bars=80, min_bars=30, max_single_weight=0.42
    )
    assert bn_cap["weight"].abs().max() <= 0.42 + 1e-10
    assert bn_cap["weight"].sum() == pytest.approx(0.0, abs=1e-12)
    cap_map = dict(zip(bn_cap["symbol"], bn_cap["weight"], strict=True))
    assert abs(sum(w * target_betas[s] for s, w in cap_map.items())) < 0.03

    with pytest.raises(ValueError, match="max_single_weight_breach"):
        engine.beta_neutralize_weights(
            raw_w,
            k,
            benchmark_symbol="BTCUSDT",
            lookback_bars=80,
            min_bars=30,
            max_single_weight=0.28,
        )

    # Strict causality: mutating future klines after t_reb leaves weights bit-for-bit identical!
    bars_mut = {
        s: [(h, p * (2.5 if h > 100 and s == "L0" else 1.0)) for h, p in items]
        for s, items in bars_dict.items()
    }
    bn_mut = engine.beta_neutralize_weights(
        raw_w, klines(bars_mut), benchmark_symbol="BTCUSDT", lookback_bars=80, min_bars=30
    )
    assert bn_mut.equals(bn)

    # One-sided weights fail closed.
    with pytest.raises(ValueError, match="多头和空头"):
        engine.beta_neutralize_weights(raw_w.filter(pl.col("weight") > 0), k)


def test_hourly_liquidation_stress_catches_intraday_wicks_and_gap_shocks():
    # Flat period closes (+0%), but hour 3 has a violent adverse wick: L drops -35%, S spikes +35%!
    rows = []
    for h in range(7):
        if h == 3:
            rows.append(("L", at(h), 100.0, 65.0, 100.0))  # high, low, close
            rows.append(("S", at(h), 135.0, 100.0, 100.0))
        else:
            rows.append(("L", at(h), 101.0, 99.0, 100.0))
            rows.append(("S", at(h), 101.0, 99.0, 100.0))
    ohlc = pl.DataFrame(
        rows, schema=["symbol", "knowable_time", "high", "low", "close"], orient="row"
    )
    wts = pl.DataFrame({"symbol": ["L", "S"], "time": [at(0), at(0)], "weight": [0.5, -0.5]})
    times = [at(0), at(6)]

    # 1.0x leverage survives the -35%/+35% wick with 0.65 equity vs 0.05 MMR (~13x buffer).
    res_1x = engine.hourly_liquidation_stress(
        wts, ohlc, times=times, leverage_multiplier=1.0, maintenance_margin_rate=0.05
    )
    assert res_1x.passed is True
    assert res_1x.liquidation_events == 0
    assert res_1x.hours_checked == 6
    assert res_1x.worst_bar_time == at(3)
    assert res_1x.worst_hourly_drawdown == pytest.approx(0.35, abs=1e-9)
    assert res_1x.min_margin_buffer > 10.0

    # 3.0x leverage gets wiped out mid-period at hour 3 despite flat period-end close!
    res_3x = engine.hourly_liquidation_stress(
        wts, ohlc, times=times, leverage_multiplier=3.0, maintenance_margin_rate=0.05
    )
    assert res_3x.passed is False
    assert res_3x.liquidation_events == 1
    assert res_3x.min_margin_buffer == 0.0
    assert res_3x.final_equity == 0.0
    assert res_3x.worst_bar_time == at(3)

    # Calm bars at 2.5x leverage pass without shock, but fail under a 35% simultaneous gap shock!
    calm_rows = [(sym, at(h), 101.0, 99.0, 100.0) for h in range(7) for sym in ("L", "S")]
    calm = pl.DataFrame(
        calm_rows, schema=["symbol", "knowable_time", "high", "low", "close"], orient="row"
    )
    res_calm = engine.hourly_liquidation_stress(
        wts, calm, times=times, leverage_multiplier=2.5, shock_adverse_move=0.0
    )
    assert res_calm.passed is True
    res_shock = engine.hourly_liquidation_stress(
        wts, calm, times=times, leverage_multiplier=2.5, shock_adverse_move=0.35
    )
    assert res_shock.passed is False
    assert res_shock.liquidation_events >= 1
    assert res_shock.data_complete is True
    assert res_shock.expected_hours == 6
    assert isinstance(res_shock.to_dict()["min_margin_buffer"], float)


def test_p66_01_hourly_liquidation_stress_grid_completeness_and_freshness():
    """P66-01 regression: missing hourly bars, market-wide gaps, stale exits, and bad OHLC
    must fail closed and never produce passed=True or fabricate flat last_close."""
    base_rows = [(sym, at(h), 101.0, 99.0, 100.0) for h in range(7) for sym in ("L", "S")]
    wts = pl.DataFrame({"symbol": ["L", "S"], "time": [at(0), at(0)], "weight": [0.5, -0.5]})
    times = [at(0), at(6)]

    # 1. Single held asset missing one middle hour (L missing at(3)) -> fails closed.
    single_gap = pl.DataFrame(
        [r for r in base_rows if not (r[0] == "L" and r[1] == at(3))],
        schema=["symbol", "knowable_time", "high", "low", "close"],
        orient="row",
    )
    t3_iso = at(3).isoformat().replace("+", r"\+")
    with pytest.raises(ValueError, match=rf"missing_hourly_bars.*L@{t3_iso}"):
        engine.hourly_liquidation_stress(wts, single_gap, times=times)

    # 2. All held assets simultaneously missing an hour (at(3) absent for both L and S) -> fails!
    all_gap = pl.DataFrame(
        [r for r in base_rows if r[1] != at(3)],
        schema=["symbol", "knowable_time", "high", "low", "close"],
        orient="row",
    )
    with pytest.raises(
        ValueError,
        match=rf"missing_hourly_bars.*L@{t3_iso}.*S@{t3_iso}",
    ):
        engine.hourly_liquidation_stress(wts, all_gap, times=times)

    # 3. Consecutive multi-hour gap (hours 2, 3, 4 missing for L) -> fails closed with count 3.
    multi_gap = pl.DataFrame(
        [r for r in base_rows if not (r[0] == "L" and r[1] in {at(2), at(3), at(4)})],
        schema=["symbol", "knowable_time", "high", "low", "close"],
        orient="row",
    )
    with pytest.raises(ValueError, match=r"missing_hourly_bars.*缺失 3 条"):
        engine.hourly_liquidation_stress(wts, multi_gap, times=times)

    # 4. Exit price exists on an ALIGNED interval (00:00 -> 06:00) but is stale beyond
    # max_staleness=30m (latest bar at 05:00 is 1h old) -> fails closed with stale_exit_price.
    stale_exit_rows = [r for r in base_rows if r[1] != at(6)]
    stale_exit_df = pl.DataFrame(
        stale_exit_rows, schema=["symbol", "knowable_time", "high", "low", "close"], orient="row"
    )
    t6_iso = at(6).isoformat().replace("+", r"\+")
    with pytest.raises(ValueError, match=rf"stale_exit_price.*{t6_iso}"):
        engine.hourly_liquidation_stress(
            wts,
            stale_exit_df,
            times=[at(0), at(6)],
            bar_interval=timedelta(hours=1),
            max_staleness=timedelta(minutes=30),
        )

    # 5. Conflicting duplicate OHLC bar at same (symbol, knowable_time) -> fails closed.
    dup_conflict = pl.DataFrame(
        [*base_rows, ("L", at(3), 105.0, 95.0, 100.0)],
        schema=["symbol", "knowable_time", "high", "low", "close"],
        orient="row",
    )
    with pytest.raises(ValueError, match=r"conflicting_duplicate_bar.*L.*03:00:00"):
        engine.hourly_liquidation_stress(wts, dup_conflict, times=times)

    # 6. Invalid OHLC (high < low) inside active interval -> fails closed.
    bad_ohlc = pl.DataFrame(
        [
            (s, t, 98.0, 102.0, 100.0) if (s == "L" and t == at(4)) else (s, t, hi, lo, cl)
            for s, t, hi, lo, cl in base_rows
        ],
        schema=["symbol", "knowable_time", "high", "low", "close"],
        orient="row",
    )
    with pytest.raises(ValueError, match=r"invalid_ohlc.*L.*04:00:00"):
        engine.hourly_liquidation_stress(wts, bad_ohlc, times=times)

    # 7. Unaligned 00:01 -> 06:01 interval under 1h bar_interval has uncovered head/tail stubs ->
    # MUST be rejected with [unaligned_interval], never passed via max_staleness!
    offset_times = [at(0) + timedelta(minutes=1), at(6) + timedelta(minutes=1)]
    offset_wts = pl.DataFrame(
        {"symbol": ["L", "S"], "time": [offset_times[0], offset_times[0]], "weight": [0.5, -0.5]}
    )
    full_df = pl.DataFrame(
        base_rows, schema=["symbol", "knowable_time", "high", "low", "close"], orient="row"
    )
    with pytest.raises(ValueError, match="unaligned_interval"):
        engine.hourly_liquidation_stress(
            offset_wts, full_df, times=offset_times, max_staleness=timedelta(hours=1)
        )


def _synthetic_beta_klines(
    target_betas: dict[str, float], *, seed: int = 20270303, noise_std: float = 0.001
) -> pl.DataFrame:
    import random

    rng = random.Random(seed)
    n_bars = 120
    btc_rets = [rng.gauss(0.0, 0.015) for _ in range(n_bars)]
    bars_dict: dict[str, list[tuple[int, float]]] = {}
    btc_px = 100.0
    btc_series = [(0, btc_px)]
    for h, r in enumerate(btc_rets, start=1):
        btc_px *= 1.0 + r
        btc_series.append((h, btc_px))
    bars_dict["BTCUSDT"] = btc_series

    for sym, beta in sorted(target_betas.items()):
        px = 10.0
        series = [(0, px)]
        for h, br in enumerate(btc_rets, start=1):
            r = beta * br + (rng.gauss(0.0, noise_std) if noise_std > 0.0 else 0.0)
            px *= 1.0 + r
            series.append((h, px))
        bars_dict[sym] = series
    return klines(bars_dict)


def test_p66_02_beta_neutralize_weights_enforces_dollar_neutral_input():
    """P66-02 regression: enforce strict long/short gross balance per rebalance time."""
    target_betas = {"L0": 2.0, "L1": 1.0, "S0": 1.5, "S1": 0.5}
    k = _synthetic_beta_klines(target_betas)
    t1, t2 = at(90), at(100)
    t1_iso = t1.isoformat().replace("+", r"\+")
    t2_iso = t2.isoformat().replace("+", r"\+")

    # 1. Imbalanced 60% long / 40% short -> rejected with timestamp, grosses, and diff.
    imbalanced = pl.DataFrame(
        {
            "symbol": ["L0", "L1", "S0", "S1"],
            "time": [t1] * 4,
            "weight": [0.30, 0.30, -0.20, -0.20],
        }
    )
    with pytest.raises(
        ValueError,
        match=rf"input_infeasible.*{t1_iso}.*long_gross=0\.6.*short_gross=0\.4.*diff=\+0\.2",
    ):
        engine.beta_neutralize_weights(imbalanced, k, lookback_bars=80, min_bars=30)

    # 2. Balanced 50% long / 50% short -> allowed and preserves exact grosses, net 0, signs.
    balanced = pl.DataFrame(
        {
            "symbol": ["L0", "L1", "S0", "S1"],
            "time": [t1] * 4,
            "weight": [0.25, 0.25, -0.25, -0.25],
        }
    )
    out = engine.beta_neutralize_weights(balanced, k, lookback_bars=80, min_bars=30)
    w_map = dict(zip(out["symbol"], out["weight"], strict=True))
    assert sum(v for v in w_map.values() if v > 0) == pytest.approx(0.5, abs=1e-12)
    assert sum(-v for v in w_map.values() if v < 0) == pytest.approx(0.5, abs=1e-12)
    assert sum(w_map.values()) == pytest.approx(0.0, abs=1e-12)
    assert w_map["L0"] > 0 and w_map["L1"] > 0 and w_map["S0"] < 0 and w_map["S1"] < 0

    # 3. Multi-date input with Day 2 imbalanced -> whole input rejected naming Day 2.
    multi = pl.concat(
        [
            balanced,
            pl.DataFrame(
                {
                    "symbol": ["L0", "L1", "S0", "S1"],
                    "time": [t2] * 4,
                    "weight": [0.30, 0.25, -0.25, -0.20],
                }
            ),
        ]
    )
    with pytest.raises(ValueError, match=rf"input_infeasible.*{t2_iso}"):
        engine.beta_neutralize_weights(multi, k, lookback_bars=80, min_bars=30)

    # 4. Invalid rows (NaN, zero weight, blank symbol) rejected cleanly.
    bad_nan = pl.DataFrame(
        {
            "symbol": ["L0", "L1", "S0", "S1"],
            "time": [t1] * 4,
            "weight": [float("nan"), 0.5, -0.25, -0.25],
        }
    )
    with pytest.raises(ValueError, match="input_infeasible"):
        engine.beta_neutralize_weights(bad_nan, k, lookback_bars=80, min_bars=30)

    bad_zero = pl.DataFrame(
        {"symbol": ["L0", "L1", "S0", "S1"], "time": [t1] * 4, "weight": [0.5, 0.0, -0.25, -0.25]}
    )
    with pytest.raises(ValueError, match="input_infeasible"):
        engine.beta_neutralize_weights(bad_zero, k, lookback_bars=80, min_bars=30)


def test_p66_03_beta_neutralize_weights_unified_cap_and_feasibility_guards():
    """P66-03 regression: zero branches may bypass max_single_weight or return non-neutral books."""
    t_reb = at(100)

    # Genuine matched OLS beta == 1.0 (noise_std=0.0, 80 >= 30 matched samples -> exact nb0 == 0).
    k_flat = _synthetic_beta_klines({"L0": 1.0, "L1": 1.0, "S0": 1.0, "S1": 1.0}, noise_std=0.0)

    # 1. Initially beta-neutral (nb0 == 0), but L0=0.40 exceeds max_single_weight=0.30 -> rejected!
    neutral_over_cap = pl.DataFrame(
        {
            "symbol": ["L0", "L1", "S0", "S1"],
            "time": [t_reb] * 4,
            "weight": [0.40, 0.10, -0.25, -0.25],
        }
    )
    with pytest.raises(ValueError, match=r"max_single_weight_breach.*L0"):
        engine.beta_neutralize_weights(
            neutral_over_cap,
            k_flat,
            lookback_bars=80,
            min_bars=30,
            max_single_weight=0.30,
        )

    # 2. Initially beta-neutral (nb0 == 0) AND every leg within max_single_weight=0.30 -> passes!
    neutral_ok = pl.DataFrame(
        {
            "symbol": ["L0", "L1", "S0", "S1"],
            "time": [t_reb] * 4,
            "weight": [0.25, 0.25, -0.25, -0.25],
        }
    )
    out_ok = engine.beta_neutralize_weights(
        neutral_ok,
        k_flat,
        lookback_bars=80,
        min_bars=30,
        max_single_weight=0.30,
    )
    assert out_ok.equals(neutral_ok.sort("time", "symbol"))

    # 3. Initial weights exceed cap AND tilt moves the over-cap leg even higher -> fails closed!
    # L0 has low beta (1.0) with w=0.40; L1 has high beta (2.0) with w=0.10 -> long avg beta 1.2;
    # S0/S1 have betas 0.8 / 0.4 -> short avg beta 0.6 -> nb0 > 0, so positive tilt pushes L0 UP!
    k_tilt = _synthetic_beta_klines({"L0": 1.0, "L1": 2.0, "S0": 1.4, "S1": 0.4})
    over_cap_unfixable = pl.DataFrame(
        {
            "symbol": ["L0", "L1", "S0", "S1"],
            "time": [t_reb] * 4,
            "weight": [0.40, 0.10, -0.25, -0.25],
        }
    )
    with pytest.raises(ValueError, match="max_single_weight_breach"):
        engine.beta_neutralize_weights(
            over_cap_unfixable,
            k_tilt,
            lookback_bars=80,
            min_bars=30,
            max_single_weight=0.35,
        )

    # 4. Feasible cap succeeds and passes all post-conditions simultaneously.
    balanced_tilt = pl.DataFrame(
        {
            "symbol": ["L0", "L1", "S0", "S1"],
            "time": [t_reb] * 4,
            "weight": [0.25, 0.25, -0.25, -0.25],
        }
    )
    bn_feas = engine.beta_neutralize_weights(
        balanced_tilt,
        k_tilt,
        lookback_bars=80,
        min_bars=30,
        max_single_weight=0.45,
    )
    assert bn_feas["weight"].abs().max() <= 0.45 + 1e-12
    assert bn_feas["weight"].sum() == pytest.approx(0.0, abs=1e-12)
    assert bn_feas["weight"].abs().sum() == pytest.approx(1.0, abs=1e-12)
    fm = dict(zip(bn_feas["symbol"], bn_feas["weight"], strict=True))
    assert fm["L0"] > 0 and fm["L1"] > 0 and fm["S0"] < 0 and fm["S1"] < 0

    # 5. Mathematically impossible max_single_weight for side cardinality -> input_infeasible.
    with pytest.raises(ValueError, match="input_infeasible"):
        engine.beta_neutralize_weights(
            balanced_tilt, k_tilt, lookback_bars=80, min_bars=30, max_single_weight=0.20
        )

    # 6. Disjoint beta ranges (longs all >= 2.0, shorts all <= 0.8) -> input_infeasible.
    k_disjoint = _synthetic_beta_klines({"L0": 2.4, "L1": 2.0, "S0": 0.8, "S1": 0.4})
    with pytest.raises(ValueError, match="input_infeasible"):
        engine.beta_neutralize_weights(balanced_tilt, k_disjoint, lookback_bars=80, min_bars=30)

    # 7. Insufficient max_tilt_theta boundary -> boundary_not_neutral (no silent approximate book!).
    with pytest.raises(ValueError, match="boundary_not_neutral"):
        engine.beta_neutralize_weights(
            balanced_tilt,
            k_tilt,
            lookback_bars=80,
            min_bars=30,
            max_tilt_theta=0.05,
        )


def test_p66_04_hourly_liquidation_stress_interval_alignment_and_finer_bars():
    """P66-04 regression: enforce full head/mid/tail OHLC coverage; freshness never waives gaps."""
    base_rows = [(sym, at(h), 101.0, 99.0, 100.0) for h in range(7) for sym in ("L", "S")]
    full_hourly = pl.DataFrame(
        base_rows, schema=["symbol", "knowable_time", "high", "low", "close"], orient="row"
    )

    # 1. Unaligned 00:01 -> 06:59 with max_staleness=1h (06:00 close is 59m old, so price is fresh!)
    # MUST still be rejected because (06:00, 06:59] has zero OHLC coverage!
    t_unaligned_start = at(0) + timedelta(minutes=1)
    t_unaligned_end = at(6) + timedelta(minutes=59)
    wts_unaligned = pl.DataFrame(
        {
            "symbol": ["L", "S"],
            "time": [t_unaligned_start, t_unaligned_start],
            "weight": [0.5, -0.5],
        }
    )
    with pytest.raises(ValueError, match="unaligned_interval"):
        engine.hourly_liquidation_stress(
            wts_unaligned,
            full_hourly,
            times=[t_unaligned_start, t_unaligned_end],
            bar_interval=timedelta(hours=1),
            max_staleness=timedelta(hours=1),
        )

    # 2. Exact aligned 00:00 -> 06:00 with complete 1h bars passes with data_complete=True.
    wts_aligned = pl.DataFrame(
        {"symbol": ["L", "S"], "time": [at(0), at(0)], "weight": [0.5, -0.5]}
    )
    res_aligned = engine.hourly_liquidation_stress(
        wts_aligned, full_hourly, times=[at(0), at(6)], bar_interval=timedelta(hours=1)
    )
    assert res_aligned.passed is True
    assert res_aligned.data_complete is True
    assert res_aligned.expected_hours == 6
    assert res_aligned.hours_checked == 6
    assert res_aligned.bar_interval_seconds == 3600

    # 3. Changing max_staleness CANNOT turn a missing-OHLC interval (missing 06:00 tail bar)
    # from fail to pass! With 30m -> stale_exit_price; with 2h or 24h -> missing_hourly_bars.
    missing_tail = pl.DataFrame(
        [r for r in base_rows if r[1] != at(6)],
        schema=["symbol", "knowable_time", "high", "low", "close"],
        orient="row",
    )
    with pytest.raises(ValueError, match="stale_exit_price"):
        engine.hourly_liquidation_stress(
            wts_aligned,
            missing_tail,
            times=[at(0), at(6)],
            bar_interval=timedelta(hours=1),
            max_staleness=timedelta(minutes=30),
        )
    for relaxed in (timedelta(hours=2), timedelta(hours=24)):
        with pytest.raises(ValueError, match="missing_hourly_bars"):
            engine.hourly_liquidation_stress(
                wts_aligned,
                missing_tail,
                times=[at(0), at(6)],
                bar_interval=timedelta(hours=1),
                max_staleness=relaxed,
            )

    # 4. Finer 1-minute bar granularity properly covers 00:01 -> 00:05 head, middle, and tail,
    # catches a tail-minute liquidation wick at 00:05, and rejects missing or unaligned sub-minute.
    m = timedelta(minutes=1)
    t_m1, t_m5 = at(0) + 1 * m, at(0) + 5 * m
    fine_rows = []
    for k_min in range(1, 6):
        kt = at(0) + k_min * m
        if k_min == 5:
            fine_rows.append(("L", kt, 100.0, 60.0, 100.0))  # tail minute -40% wick!
            fine_rows.append(("S", kt, 140.0, 100.0, 100.0))  # tail minute +40% wick!
        else:
            fine_rows.append(("L", kt, 100.5, 99.5, 100.0))
            fine_rows.append(("S", kt, 100.5, 99.5, 100.0))
    fine_df = pl.DataFrame(
        fine_rows, schema=["symbol", "knowable_time", "high", "low", "close"], orient="row"
    )
    fine_wts = pl.DataFrame({"symbol": ["L", "S"], "time": [t_m1, t_m1], "weight": [0.5, -0.5]})

    res_fine_1x = engine.hourly_liquidation_stress(
        fine_wts,
        fine_df,
        times=[t_m1, t_m5],
        bar_interval=m,
        max_staleness=m,
        leverage_multiplier=1.0,
    )
    assert res_fine_1x.passed is True
    assert res_fine_1x.data_complete is True
    assert res_fine_1x.expected_hours == 4
    assert res_fine_1x.hours_checked == 4
    assert res_fine_1x.bar_interval_seconds == 60
    assert res_fine_1x.worst_bar_time == t_m5
    assert res_fine_1x.worst_hourly_drawdown == pytest.approx(0.40, abs=1e-9)

    res_fine_3x = engine.hourly_liquidation_stress(
        fine_wts,
        fine_df,
        times=[t_m1, t_m5],
        bar_interval=m,
        max_staleness=m,
        leverage_multiplier=3.0,
    )
    assert res_fine_3x.passed is False
    assert res_fine_3x.liquidation_events == 1
    assert res_fine_3x.worst_bar_time == t_m5

    # Missing head minute 00:02 under 1-minute grid -> fails closed even with 1h staleness.
    fine_missing_head = fine_df.filter(pl.col("knowable_time") != (at(0) + 2 * m))
    with pytest.raises(ValueError, match="missing_hourly_bars"):
        engine.hourly_liquidation_stress(
            fine_wts,
            fine_missing_head,
            times=[t_m1, t_m5],
            bar_interval=m,
            max_staleness=timedelta(hours=1),
        )

    # Unaligned 30-second tail under 1-minute grid -> fails closed with unaligned_interval.
    with pytest.raises(ValueError, match="unaligned_interval"):
        engine.hourly_liquidation_stress(
            fine_wts,
            fine_df,
            times=[t_m1, t_m5 + timedelta(seconds=30)],
            bar_interval=m,
            max_staleness=timedelta(hours=1),
        )


def test_p66_05_beta_neutralize_matched_intervals_conflicts_and_samples():
    """P66-05 regression: exact (start, end) return pairing, conflict rejection, and min_bars."""
    # Construct deterministic BTC series with alternating non-zero moves + exact 100/110/110 motif
    # at hours 0, 1, 2 so a missing hour-1 bar on L0 produces a 2-hour return (00:00 -> 02:00)
    # that would severely bias OLS if paired with BTC's 1-hour (01:00 -> 02:00) return = 0%.
    n_bars = 50
    btc_closes = [100.0, 110.0, 110.0]
    for h in range(3, n_bars + 1):
        step = 0.02 if h % 3 == 0 else (-0.015 if h % 3 == 1 else 0.01)
        btc_closes.append(btc_closes[-1] * (1.0 + step))
    btc_rets = [btc_closes[i] / btc_closes[i - 1] - 1.0 for i in range(1, n_bars + 1)]

    def _build_series(beta: float) -> list[tuple[int, float]]:
        px = 10.0
        out = [(0, px)]
        for h, br in enumerate(btc_rets, start=1):
            px *= 1.0 + beta * br
            out.append((h, px))
        return out

    # True matched betas: L0=2.0, L1=1.0, S0=1.5, S1=0.5.
    base_bars = {
        "BTCUSDT": [(h, c) for h, c in enumerate(btc_closes)],
        "L0": _build_series(2.0),
        "L1": _build_series(1.0),
        "S0": _build_series(1.5),
        "S1": _build_series(0.5),
    }
    t_reb = at(40)
    wts = pl.DataFrame(
        {
            "symbol": ["L0", "L1", "S0", "S1"],
            "time": [t_reb] * 4,
            "weight": [0.25, 0.25, -0.25, -0.25],
        }
    )

    k_full = klines(base_bars)
    out_full = engine.beta_neutralize_weights(wts, k_full, lookback_bars=40, min_bars=35)

    # 1. Drop hour 1 for L0 (so L0's bar at hour 2 forms a 2-hour return (00:00 -> 02:00)
    # of +21%+, while BTC's (01:00 -> 02:00) return is 0%). Also inflate L0's hour-2 jump
    # by multiplying hours >= 2 by 3x: since (00:00->02:00) has a different start time from
    # BTC's (01:00->02:00), it MUST be excluded and the remaining 38 exact 1h returns still
    # recover the exact true beta=2.0 -> weights MUST match out_full bit-for-bit!
    l0_gapped = [(0, 10.0)] + [(h, c * 3.0) for h, c in base_bars["L0"] if h >= 2]
    k_gapped = klines({**base_bars, "L0": l0_gapped})
    out_gapped = engine.beta_neutralize_weights(wts, k_gapped, lookback_bars=40, min_bars=35)
    assert out_gapped["symbol"].to_list() == out_full["symbol"].to_list()
    assert out_gapped["weight"].to_list() == pytest.approx(out_full["weight"].to_list(), abs=1e-12)

    # 2. Same end_knowable_time (hour 2) with mismatched start (hour 0 vs hour 1) is EXCLUDED
    # from matched count: dropping hour 1 reduces L0's exact matched count in 40 bars from 40
    # down to 38 (< min_bars=39), so min_bars=39 MUST fail with [insufficient_beta_samples]!
    with pytest.raises(ValueError, match=r"insufficient_beta_samples.*L0.*38"):
        engine.beta_neutralize_weights(wts, k_gapped, lookback_bars=40, min_bars=39)

    # 3. Identical duplicate (symbol, knowable_time) with equal close deduplicates cleanly.
    k_dup_same = pl.concat(
        [k_full, k_full.filter((pl.col("symbol") == "L0") & (pl.col("knowable_time") == at(10)))]
    )
    out_dup_same = engine.beta_neutralize_weights(wts, k_dup_same, lookback_bars=40, min_bars=35)
    assert out_dup_same.equals(out_full)

    # 4. Conflicting duplicate (symbol, knowable_time) with differing close MUST fail closed
    # regardless of row order (never silently pick higher or lower close!).
    conflict_row = pl.DataFrame(
        [("L0", at(10), 999.0)], schema=["symbol", "knowable_time", "close"], orient="row"
    )
    for k_bad in (pl.concat([k_full, conflict_row]), pl.concat([conflict_row, k_full])):
        with pytest.raises(ValueError, match=r"conflicting_duplicate_bar.*L0.*10:00:00"):
            engine.beta_neutralize_weights(wts, k_bad, lookback_bars=40, min_bars=35)

    # 5. Bad close (NaN / non-positive) and timezone-naive knowable_time fail closed.
    k_nan = k_full.with_columns(
        close=pl.when((pl.col("symbol") == "L0") & (pl.col("knowable_time") == at(5)))
        .then(pl.lit(float("nan")))
        .otherwise(pl.col("close"))
    )
    with pytest.raises(ValueError, match="invalid_close_bars"):
        engine.beta_neutralize_weights(wts, k_nan, lookback_bars=40, min_bars=35)

    k_naive = k_full.with_columns(knowable_time=pl.col("knowable_time").dt.replace_time_zone(None))
    with pytest.raises(ValueError, match="invalid_close_bars"):
        engine.beta_neutralize_weights(wts, k_naive, lookback_bars=40, min_bars=35)

    # 6. Strict causality: mutating closes or injecting conflict AFTER rebalance_time leaves
    # weights at t_reb unchanged!
    future_conflict = pl.DataFrame(
        [("L0", at(45), 9999.0)], schema=["symbol", "knowable_time", "close"], orient="row"
    )
    out_future_mut = engine.beta_neutralize_weights(
        wts, pl.concat([k_full, future_conflict]), lookback_bars=40, min_bars=35
    )
    assert out_future_mut.equals(out_full)

    # 7. Independent per-symbol and per-date sample counts:
    # (a) Only S1 has insufficient matched samples while L0/L1/S0 have plenty -> rejects naming S1.
    s1_short = [(h, c) for h, c in base_bars["S1"] if h >= 20]  # only 20 intervals up to at(40)
    k_s1_short = klines({**base_bars, "S1": s1_short})
    with pytest.raises(ValueError, match=r"insufficient_beta_samples.*S1.*20"):
        engine.beta_neutralize_weights(wts, k_s1_short, lookback_bars=40, min_bars=30)

    # (b) Two rebalance dates: t1=at(35) has 35 matched samples (>= 30), while t2=at(45) drops
    # L0 hours 36..45 -> only 25 matched in latest 35 bars -> rejects naming t2 & L0.
    l0_drop_late = [(h, c) for h, c in base_bars["L0"] if h <= 35]
    k_multi_date = klines({**base_bars, "L0": l0_drop_late})
    t1_d, t2_d = at(35), at(45)
    t2_iso = t2_d.isoformat().replace("+", r"\+")
    wts_multi = pl.DataFrame(
        {
            "symbol": ["L0", "L1", "S0", "S1"] * 2,
            "time": [t1_d] * 4 + [t2_d] * 4,
            "weight": [0.25, 0.25, -0.25, -0.25] * 2,
        }
    )
    with pytest.raises(ValueError, match=rf"insufficient_beta_samples.*{t2_iso}.*L0.*25"):
        engine.beta_neutralize_weights(wts_multi, k_multi_date, lookback_bars=35, min_bars=30)


def test_p66_08_hourly_liquidation_stress_entry_exit_conflicts_and_order_invariance():
    """P66-08 regression: entry t_start, pre-entry, interior, and exit OHLC conflicts must fail
    closed before prices_at() selects prices; identical duplicates deduplicate order-invariantly."""
    import random

    base_rows = [(sym, at(h), 101.0, 99.0, 100.0) for h in range(7) for sym in ("L", "S")]
    wts = pl.DataFrame({"symbol": ["L", "S"], "time": [at(0), at(0)], "weight": [0.5, -0.5]})
    times = [at(0), at(6)]
    schema = ["symbol", "knowable_time", "high", "low", "close"]

    clean_df = pl.DataFrame(base_rows, schema=schema, orient="row")
    baseline = engine.hourly_liquidation_stress(wts, clean_df, times=times)
    assert baseline.passed is True
    assert baseline.data_complete is True
    assert baseline.hours_checked == 6

    t0_iso = at(0).isoformat().replace("+", r"\+")
    t3_iso = at(3).isoformat().replace("+", r"\+")
    t6_iso = at(6).isoformat().replace("+", r"\+")

    # A1. Entry t_start conflicting close (100 vs 101) MUST reject with symbol, timestamp, field!
    entry_close_conflict = pl.DataFrame(
        [*base_rows, ("L", at(0), 101.0, 99.0, 101.0)], schema=schema, orient="row"
    )
    with pytest.raises(ValueError, match=rf"conflicting_duplicate_bar.*L.*{t0_iso}.*close"):
        engine.hourly_liquidation_stress(wts, entry_close_conflict, times=times)

    # A2. Entry t_start identical close (100) but conflicting high (101 vs 105) MUST reject!
    entry_high_conflict = pl.DataFrame(
        [*base_rows, ("L", at(0), 105.0, 99.0, 100.0)], schema=schema, orient="row"
    )
    with pytest.raises(ValueError, match=rf"conflicting_duplicate_bar.*L.*{t0_iso}.*high"):
        engine.hourly_liquidation_stress(wts, entry_high_conflict, times=times)

    # A3. Optional `open` column conflict at t_start (high/low/close identical, open differs)!
    open_rows = [(s, t, hi, lo, cl, 100.0) for s, t, hi, lo, cl in base_rows]
    open_conflict = pl.DataFrame(
        [*open_rows, ("L", at(0), 101.0, 99.0, 100.0, 100.5)],
        schema=[*schema, "open"],
        orient="row",
    )
    with pytest.raises(ValueError, match=rf"conflicting_duplicate_bar.*L.*{t0_iso}.*open"):
        engine.hourly_liquidation_stress(wts, open_conflict, times=times)

    # A4. Invalid OHLC at t_start (high < low / NaN close) MUST reject even with a valid prior bar!
    prior_bar = [("L", at(0) - H, 101.0, 99.0, 100.0), ("S", at(0) - H, 101.0, 99.0, 100.0)]
    bad_entry_nan = pl.DataFrame(
        [
            *prior_bar,
            *[
                (s, t, hi, lo, float("nan")) if (s == "L" and t == at(0)) else (s, t, hi, lo, cl)
                for s, t, hi, lo, cl in base_rows
            ],
        ],
        schema=schema,
        orient="row",
    )
    with pytest.raises(ValueError, match=rf"invalid_ohlc.*L.*{t0_iso}.*close"):
        engine.hourly_liquidation_stress(wts, bad_entry_nan, times=times, max_staleness=2 * H)

    bad_entry_hilo = pl.DataFrame(
        [
            *prior_bar,
            *[
                (s, t, 98.0, 102.0, 100.0) if (s == "L" and t == at(0)) else (s, t, hi, lo, cl)
                for s, t, hi, lo, cl in base_rows
            ],
        ],
        schema=schema,
        orient="row",
    )
    with pytest.raises(ValueError, match=rf"invalid_ohlc.*L.*{t0_iso}"):
        engine.hourly_liquidation_stress(wts, bad_entry_hilo, times=times, max_staleness=2 * H)

    # A5. Pre-entry fallback bar conflict (no bar at t_start, two conflicting bars at t_start-30m):
    # relaxing max_staleness MUST NOT waive conflict detection!
    t_pre = at(0) - timedelta(minutes=30)
    t_pre_iso = t_pre.isoformat().replace("+", r"\+")
    fallback_rows = [
        *[r for r in base_rows if not (r[0] == "L" and r[1] == at(0))],
        ("L", t_pre, 101.0, 99.0, 100.0),
        ("L", t_pre, 101.0, 99.0, 100.5),
    ]
    fallback_df = pl.DataFrame(fallback_rows, schema=schema, orient="row")
    for stale in (H, timedelta(hours=24)):
        with pytest.raises(ValueError, match=rf"conflicting_duplicate_bar.*L.*{t_pre_iso}.*close"):
            engine.hourly_liquidation_stress(wts, fallback_df, times=times, max_staleness=stale)

    # B. Identical duplicate OHLC rows at t_start, interior at(3), and exit t_end deduplicate
    # deterministically to the EXACT same result as single-row data.
    dup_identical_rows = [
        *base_rows,
        ("L", at(0), 101.0, 99.0, 100.0),
        ("S", at(0), 101.0, 99.0, 100.0),
        ("L", at(3), 101.0, 99.0, 100.0),
        ("S", at(6), 101.0, 99.0, 100.0),
    ]
    dup_identical_df = pl.DataFrame(dup_identical_rows, schema=schema, orient="row")
    res_dup_ident = engine.hourly_liquidation_stress(wts, dup_identical_df, times=times)
    assert res_dup_ident == baseline

    # C. Interior conflict at at(3) continues to fail closed with symbol, timestamp, and field.
    interior_conflict = pl.DataFrame(
        [*base_rows, ("S", at(3), 104.0, 99.0, 100.0)], schema=schema, orient="row"
    )
    with pytest.raises(ValueError, match=rf"conflicting_duplicate_bar.*S.*{t3_iso}.*high"):
        engine.hourly_liquidation_stress(wts, interior_conflict, times=times)

    # D. Exit boundary t_end conflict MUST reject even with relaxed max_staleness=24h;
    # missing exit continues to fail closed; direct prices_at(strict=True) rejects conflicts.
    exit_conflict = pl.DataFrame(
        [*base_rows, ("S", at(6), 101.0, 98.0, 100.0)], schema=schema, orient="row"
    )
    for stale in (H, timedelta(hours=24)):
        with pytest.raises(ValueError, match=rf"conflicting_duplicate_bar.*S.*{t6_iso}.*low"):
            engine.hourly_liquidation_stress(wts, exit_conflict, times=times, max_staleness=stale)

    missing_exit = pl.DataFrame(
        [r for r in base_rows if r[1] != at(6)], schema=schema, orient="row"
    )
    with pytest.raises(ValueError, match="stale_exit_price"):
        engine.hourly_liquidation_stress(
            wts, missing_exit, times=times, max_staleness=timedelta(minutes=30)
        )
    with pytest.raises(ValueError, match="missing_hourly_bars"):
        engine.hourly_liquidation_stress(
            wts, missing_exit, times=times, max_staleness=timedelta(hours=2)
        )

    with pytest.raises(ValueError, match=rf"conflicting_duplicate_bar.*L.*{t0_iso}"):
        engine.prices_at(entry_close_conflict, times, max_staleness=H, strict=True)

    # E. Input row-order invariance across forward, reverse, and 5 deterministic shuffles:
    # conflicting data ALWAYS fails closed; identical duplicates ALWAYS match baseline.
    rng = random.Random(20261231)
    for df_conflict, pat in (
        (entry_close_conflict, rf"conflicting_duplicate_bar.*L.*{t0_iso}.*close"),
        (interior_conflict, rf"conflicting_duplicate_bar.*S.*{t3_iso}.*high"),
        (exit_conflict, rf"conflicting_duplicate_bar.*S.*{t6_iso}.*low"),
    ):
        rows_list = df_conflict.to_dicts()
        orderings = [rows_list, list(reversed(rows_list))]
        for _ in range(5):
            perm = list(rows_list)
            rng.shuffle(perm)
            orderings.append(perm)
        for perm in orderings:
            with pytest.raises(ValueError, match=pat):
                engine.hourly_liquidation_stress(
                    wts, pl.DataFrame(perm).select(schema), times=times
                )

    ident_list = dup_identical_df.to_dicts()
    ident_orderings = [ident_list, list(reversed(ident_list))]
    for _ in range(5):
        perm = list(ident_list)
        rng.shuffle(perm)
        ident_orderings.append(perm)
    for perm in ident_orderings:
        res_perm = engine.hourly_liquidation_stress(
            wts, pl.DataFrame(perm).select(schema), times=times
        )
        assert res_perm == baseline
