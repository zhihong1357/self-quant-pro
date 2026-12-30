"""Cross-sectional portfolios: signal -> weights -> period returns -> summary (G2).

Pure functions on polars tables: nothing here reads or writes data. Studies get
their tables from the point-in-time interface and pass them in, so this module is
on the research-boundary allow-list (studies may import the functions defined here).

The time rule every function keeps:

- a portfolio is formed at a rebalance time t, from information knowable at t
  (`knowable_time <= t`), and held over (t, t_next];
- the entry price at t is the close of the latest bar knowable at t, and a contract
  is tradable at t only if that bar is at most `max_staleness` old;
- the exit price at t_next is the close of the latest bar knowable at t_next, however
  old: a contract that stopped trading (delisted) exits at its last price, so dead
  contracts lose what they lost instead of dropping out of the sample.

Form portfolios only at rebalance times that have a next one: the last time has no
period left to earn, and a holding without a return is an error, not a zero.

Weights are dollar-neutral with gross exposure 1: +1/2 spread over the long group,
-1/2 over the short group. Costs are charged on turnover at each rebalance, as a
one-way rate per unit of notional traded, including the close-out at a time with too
few names for a new portfolio; only the very last close-out, where the sample ends,
is not charged.

Inputs are checked rather than trusted: a key that appears twice, a signal without a
knowable time and a portfolio that cannot be dollar-neutral are errors; missing, NaN
and infinite values are no signal and no price. Nothing is silently counted twice.

Results are rounded to 10 significant digits, and anything smaller than 1e-12 is 0:
polars may add floats in any order, and the last bits (a sum that should be 0 coming
out as 1e-17) must not change a result's fingerprint.
"""

from __future__ import annotations

import bisect
import functools
import itertools
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

import polars as pl

from sqp.stats import sharpe_standard_error

TIME = pl.Datetime("us", "UTC")
DIGITS = 10
TINY = 1e-12


def rounded(x: float | None) -> float | None:
    """`x` to 10 significant digits, so a result does not depend on summation order; a
    value smaller than 1e-12 is 0 (a sum that should be 0 can come out as 1e-17)."""
    if x is None or math.isnan(x) or math.isinf(x):
        return None
    if abs(x) < TINY:
        return 0.0
    return float(f"{x:.{DIGITS}g}")


def _unique(table: pl.DataFrame, name: str, keys: tuple[str, ...] = ("symbol", "time")) -> None:
    """A key that appears twice would be counted twice by every join after it."""
    if table.height and table.select(keys).is_duplicated().any():
        raise ValueError(f"{name}里有重复的（{'，'.join(keys)}）")


def rebalance_times(start: datetime, end: datetime, every: timedelta) -> list[datetime]:
    """start, start + every, ... up to and including end."""
    if every <= timedelta(0):
        raise ValueError("every 必须是正的时间间隔")
    times, t = [], start
    while t <= end:
        times.append(t)
        t += every
    return times


def _times(times: list[datetime]) -> pl.DataFrame:
    if not times or any(a >= b for a, b in itertools.pairwise(times)):
        raise ValueError("调仓时刻必须非空并且严格递增")
    return pl.DataFrame({"time": pl.Series(times).cast(TIME)})


def prices_at(
    klines: pl.DataFrame, times: list[datetime], max_staleness: timedelta
) -> pl.DataFrame:
    """symbol, time, price, fresh: the close of the latest bar knowable at each time.

    `klines` needs symbol, close and knowable_time. A symbol has rows from its first
    bar on; `fresh` says whether that bar is at most `max_staleness` old at `time`. A
    bar without a positive, finite close is ignored. If two bars of a symbol become
    knowable at the same time, the larger close is used, the same way on every run.
    """
    bars = (
        klines.select("symbol", "close", pl.col("knowable_time").cast(TIME))
        .drop_nulls()
        .filter(pl.col("close").is_finite() & (pl.col("close") > 0))
        .sort("knowable_time", "symbol", "close")  # every column: duplicates resolve alike
    )
    grid = _times(times).join(bars.select("symbol").unique(), how="cross").sort("time")
    # Both sides are sorted by time as a whole, hence within every symbol too; polars
    # cannot verify that when `by` is given, so it is said here instead.
    joined = grid.join_asof(
        bars,
        left_on="time",
        right_on="knowable_time",
        by="symbol",
        strategy="backward",
        check_sortedness=False,
    )
    return (
        joined.drop_nulls("close")
        .with_columns(fresh=(pl.col("time") - pl.col("knowable_time")) <= max_staleness)
        .select("symbol", "time", pl.col("close").alias("price"), "fresh")
        .sort("symbol", "time")
    )


def period_returns(prices: pl.DataFrame) -> pl.DataFrame:
    """symbol, time, ret: from the entry price at `time` (only where fresh) to the exit
    price at the next rebalance time. The last time has no next and gives no row."""
    times = prices.select("time").unique().sort("time")
    following = times.with_columns(next_time=pl.col("time").shift(-1)).drop_nulls()
    entry = prices.filter("fresh").select("symbol", "time", pl.col("price").alias("entry"))
    exit_ = prices.select(
        "symbol", pl.col("time").alias("next_time"), pl.col("price").alias("exit")
    )
    return (
        entry.join(following, on="time")
        .join(exit_, on=["symbol", "next_time"], how="left")
        .with_columns(ret=pl.col("exit") / pl.col("entry") - 1)
        .filter(pl.col("ret").is_finite())
        .select("symbol", "time", "next_time", "ret")
        .sort("symbol", "time")
    )


def quantile_weights(
    signal: pl.DataFrame,
    tradable: pl.DataFrame,
    *,
    groups: int,
    long: str,
    min_names: int,
) -> pl.DataFrame:
    """symbol, time, weight: at each time, sort the tradable symbols by `value`; long the
    lowest group (`long="low"`) or the highest (`long="high"`), short the other end.

    `signal` needs symbol, time, value and knowable_time; a value not yet knowable at
    its time, or without a knowable time, is an error, not something to filter away. A
    missing, NaN or infinite value is no signal. `tradable` is the output of prices_at
    (only fresh rows count). Times with fewer than `min_names` symbols get no portfolio;
    `min_names` must be at least `groups`, or a group could be empty and the portfolio
    one-sided. Ties are broken by symbol name, so the result is deterministic.
    """
    if long not in ("low", "high"):
        raise ValueError('long 只能是 "low" 或 "high"')
    if groups < 2:
        raise ValueError("groups 至少是 2")
    if min_names < groups:
        raise ValueError("min_names 不能小于 groups：否则有的组是空的，组合不再美元中性")
    _unique(signal, "信号")
    _unique(tradable, "可交易表")
    unknown = signal.filter(pl.col("knowable_time").is_null()).height
    if unknown:
        raise ValueError(f"信号缺少可知时间：{unknown} 行（无法排除前视）")
    ahead = signal.filter(pl.col("knowable_time").cast(TIME) > pl.col("time").cast(TIME))
    if ahead.height:
        raise ValueError(f"信号在调仓时刻之后才可知：{ahead.height} 行（前视）")
    fresh = tradable.filter("fresh").select("symbol", "time")
    ranked = (
        signal.select("symbol", pl.col("time").cast(TIME), "value")
        .filter(pl.col("value").is_finite())  # drops missing values, NaN and infinities
        .join(fresh, on=["symbol", "time"])
        .sort("time", "value", "symbol")
        .with_columns(
            n=pl.len().over("time"),
            rank=pl.int_range(pl.len()).over("time"),
        )
        .filter(pl.col("n") >= min_names)
        .with_columns(group=(pl.col("rank") * groups // pl.col("n")) + 1)
    )
    low, high = 1, groups
    long_group, short_group = (low, high) if long == "low" else (high, low)
    legs = ranked.filter(pl.col("group").is_in([long_group, short_group])).with_columns(
        side=pl.when(pl.col("group") == long_group).then(1).otherwise(-1)
    )
    return (
        legs.with_columns(size=pl.len().over("time", "side"))
        .with_columns(weight=pl.col("side") * 0.5 / pl.col("size"))
        .select("symbol", "time", "weight")
        .sort("time", "symbol")
    )


def portfolio_returns(
    weights: pl.DataFrame,
    returns: pl.DataFrame,
    *,
    carry: pl.DataFrame | None = None,
    cost_rate: float | pl.DataFrame = 0.0,
) -> pl.DataFrame:
    """time, gross, carry, cost, net, turnover, longs, shorts: one row per rebalance time
    with a portfolio, for the period that starts then.

    gross: sum of weight x price return. carry: sum of weight x `carry` (the return a
    long position earns over the period on top of the price, e.g. minus the funding it
    pays; symbol, time, carry). cost: turnover x one-way cost rate, either a number or
    a table (symbol, time, cost_rate). Turnover is measured against the previous
    weights drifted by their returns; funding is cash, so it changes the account's
    value but not the positions.

    Trades happen at every rebalance time before the last one. Where too few names (or
    none, as in an exchange-wide outage) left no new portfolio, the old one is only
    closed, and that cost belongs to the period that ends there. The last time ends the
    sample: positions are marked there, not closed.
    """
    _unique(weights, "权重表")
    _unique(returns, "收益表")
    if carry is not None:
        _unique(carry, "资金费表")
    if isinstance(cost_rate, pl.DataFrame):
        _unique(cost_rate, "成本表")
    held = weights.join(returns, on=["symbol", "time"], how="left")
    missing = held.filter(pl.col("ret").is_null())
    if missing.height:
        raise ValueError(
            f"有 {missing.height} 个持仓没有这一期的收益：先用 prices_at 过滤可交易的合约"
        )
    if carry is not None:
        held = held.join(carry.select("symbol", "time", "carry"), on=["symbol", "time"], how="left")
    else:
        held = held.with_columns(carry=pl.lit(0.0))
    held = held.with_columns(pl.col("carry").fill_null(0.0))
    per_time = (
        held.sort("time", "symbol")  # a fixed order inside every sum
        .group_by("time")
        .agg(
            gross=(pl.col("weight") * pl.col("ret")).sum(),
            carry=(pl.col("weight") * pl.col("carry")).sum(),
            longs=(pl.col("weight") > 0).sum(),
            shorts=(pl.col("weight") < 0).sum(),
            next_time=pl.col("next_time").first(),
        )
        .sort("time")
    )
    # Weights just before each rebalance: last period's weights drifted by their returns.
    wiped = per_time.filter(1 + pl.col("gross") + pl.col("carry") <= 0).height
    if wiped:
        raise ValueError(f"有 {wiped} 期把账户亏光了（1 + 收益 ≤ 0），之后的权重无从算起")
    drifted = (
        held.join(per_time.select("time", "gross", pl.col("carry").alias("cash")), on="time")
        # Positions drift with prices; funding is cash: it moves the account's value, by
        # which every weight is divided, and leaves the positions alone.
        .with_columns(
            before=pl.col("weight") * (1 + pl.col("ret")) / (1 + pl.col("gross") + pl.col("cash"))
        )
        .select("symbol", pl.col("next_time").alias("time"), "before")
    )
    trades = (
        weights.select("symbol", "time", "weight")
        .join(drifted, on=["symbol", "time"], how="full", coalesce=True)
        .with_columns(pl.col("weight").fill_null(0.0), pl.col("before").fill_null(0.0))
        # Every time before the last: an outage (no fresh price anywhere) is not the end.
        .filter(pl.col("time") < returns["next_time"].max())
        .with_columns(traded=(pl.col("weight") - pl.col("before")).abs())
        .sort("time", "symbol")
    )
    if isinstance(cost_rate, pl.DataFrame):
        trades = trades.join(
            cost_rate.select("symbol", "time", "cost_rate"), on=["symbol", "time"], how="left"
        )
        if trades.filter(pl.col("cost_rate").is_null() & (pl.col("traded") > 0)).height:
            raise ValueError("成本表缺少某些成交的费率")
    else:
        trades = trades.with_columns(cost_rate=pl.lit(float(cost_rate)))
    # Each trade belongs to the portfolio formed at its time, or, where none was formed,
    # to the period that ends there.
    opened = per_time.select("time", period=pl.col("time"))
    closed = per_time.select(pl.col("next_time").alias("time"), period=pl.col("time")).join(
        opened, on="time", how="anti"
    )
    costs = (
        trades.join(pl.concat([opened, closed]), on="time")
        .sort("period", "symbol", "time")
        .group_by("period")
        .agg(
            turnover=pl.col("traded").sum(),
            cost=(pl.col("traded") * pl.col("cost_rate").fill_null(0.0)).sum(),
        )
        .rename({"period": "time"})
    )
    return (
        per_time.join(costs, on="time", how="left")
        .with_columns(pl.col("turnover").fill_null(0.0), pl.col("cost").fill_null(0.0))
        .with_columns(net=pl.col("gross") + pl.col("carry") - pl.col("cost"))
        .select("time", "gross", "carry", "cost", "net", "turnover", "longs", "shorts")
        .sort("time")
    )


def _moments(values: list[float]) -> tuple[float, float, float, float]:
    n = len(values)
    mean = sum(values) / n
    centred = [v - mean for v in values]
    var = sum(c * c for c in centred) / (n - 1)
    sd = math.sqrt(var)
    if sd == 0:
        return mean, 0.0, 0.0, 3.0
    m2 = sum(c * c for c in centred) / n
    skew = sum(c**3 for c in centred) / n / m2**1.5
    kurt = sum(c**4 for c in centred) / n / m2**2
    return mean, sd, skew, kurt


def long_run_ratio(values: list[float], lags: int) -> float:
    """How much autocorrelation inflates the variance of a mean: the Newey-West long-run
    variance (Bartlett weights over `lags` lags) over the plain variance. Never below 1:
    negative autocorrelation is not allowed to make a result look better. Divide a
    Sharpe ratio or t-statistic by its square root (Lo 2002)."""
    n = len(values)
    mean = sum(values) / n
    centred = [v - mean for v in values]
    plain = sum(c * c for c in centred) / n
    if plain == 0:
        return 1.0
    lags = max(0, min(lags, n - 1))
    total = plain
    for k in range(1, lags + 1):
        cov = sum(centred[i] * centred[i - k] for i in range(k, n)) / n
        total += 2 * (1 - k / (lags + 1)) * cov
    return max(1.0, total / plain)


@functools.lru_cache(maxsize=32)
def _ewc_cosine_basis(n: int, nu: int) -> tuple[tuple[float, ...], ...]:
    """Orthonormal low-frequency cosine basis rows for Lazarus-Lewis-Stock-Watson (2018) EWC."""
    pi_over_n = math.pi / n
    return tuple(
        tuple(math.cos(pi_over_n * j * (t + 0.5)) for t in range(n)) for j in range(1, nu + 1)
    )


def ewc_long_run_ratio(values: Sequence[float], nu: int) -> float:
    """Low-frequency Equal-Weighted Cosine (EWC) long-run variance ratio (LLSW 2018, Gate D).

    Projects demeaned returns onto the first `nu` orthogonal low-frequency cosine waves
    (capturing slow drift / regime persistence beyond Bartlett's finite lag window) and
    returns `max(1.0, omega2_ewc / plain_var)`. Never below 1.0 so negative dependence
    cannot inflate Sharpe ratios or t-statistics.
    """
    if isinstance(nu, bool) or not isinstance(nu, int) or nu < 1:
        raise ValueError("EWC 自由度 nu 必须是正整数")
    n = len(values)
    if n < 4:
        raise ValueError(f"只有 {n} 期，至少要 4 期才能计算 EWC 长期方差比")
    vals = [float(v) for v in values]
    mean = sum(vals) / n
    centred = [v - mean for v in vals]
    ss = math.sumprod(centred, centred)
    if max(vals) == min(vals) or ss <= 1e-24 * n * max(1.0, mean * mean):
        return 1.0
    nu_eff = min(nu, n - 1)
    basis = _ewc_cosine_basis(n, nu_eff)
    proj_sq_sum = 0.0
    for row in basis:
        proj = math.sumprod(centred, row)
        proj_sq_sum += proj * proj
    ratio = (2.0 * proj_sq_sum) / (nu_eff * ss)
    return max(1.0, ratio)


def summarize(periods: pl.DataFrame, *, column: str = "net", periods_per_year: float) -> dict:
    """Annualised mean, volatility and Sharpe; t-statistic with a fat-tail standard
    error; the Sharpe ratios and t-statistic again with an allowance for autocorrelation
    over at least a week (`_hac`: divided by the square root of long_run_ratio; the
    last-365-days value reuses the full sample's factor, as a year is too short to
    estimate it well); max drawdown; Sharpe by
    calendar year and over the last 365 days; how many of 4 equal sub-periods had a
    positive mean; turnover and cost per year."""
    rows = periods.sort("time")
    values = rows[column].to_list()
    n = len(values)
    if n < 4:
        raise ValueError(f"只有 {n} 期，至少要 4 期")
    mean, sd, skew, kurt = _moments(values)
    sr = mean / sd if sd else 0.0
    t_stat = sr / sharpe_standard_error(sr, n, skew, kurt) if sd else 0.0
    wealth, peak, drawdown = 1.0, 1.0, 0.0
    for v in values:
        wealth *= 1 + v
        peak = max(peak, wealth)
        drawdown = min(drawdown, wealth / peak - 1)
    times = rows["time"].to_list()
    by_year: dict[str, float | None] = {}
    for year in sorted({t.year for t in times}):
        chunk = [v for t, v in zip(times, values, strict=True) if t.year == year]
        by_year[str(year)] = _annual_sharpe(chunk, periods_per_year)
    recent = [v for t, v in zip(times, values, strict=True) if t > times[-1] - timedelta(days=365)]
    quarter = n // 4
    pieces = [values[i * quarter : (i + 1) * quarter if i < 3 else n] for i in range(4)]
    # The usual rule, floor(4 (n/100)^(2/9)) lags, but never less than a week: funding
    # and liquidity regimes last days, and too short a window under-corrects.
    lags = max(int(4 * (n / 100) ** (2 / 9)), round(7 * periods_per_year / 365))
    inflation = math.sqrt(long_run_ratio(values, lags))
    recent_sharpe = _annual_sharpe(recent, periods_per_year)
    return {
        "periods": n,
        "mean_annual": rounded(mean * periods_per_year),
        "vol_annual": rounded(sd * math.sqrt(periods_per_year)),
        "sharpe_annual": rounded(sr * math.sqrt(periods_per_year)),
        "t_stat": rounded(t_stat),
        "skew": rounded(skew),
        "kurtosis": rounded(kurt),
        "max_drawdown": rounded(drawdown),
        "sharpe_by_year": {k: rounded(v) for k, v in by_year.items()},
        "sharpe_last_365_days": rounded(recent_sharpe),
        "autocorrelation_factor": rounded(inflation**2),
        "sharpe_annual_hac": rounded(sr * math.sqrt(periods_per_year) / inflation),
        "t_stat_hac": rounded(t_stat / inflation),
        "sharpe_last_365_days_hac": (
            None if recent_sharpe is None else rounded(recent_sharpe / inflation)
        ),
        "positive_quarters": sum(sum(p) > 0 for p in pieces),
        "turnover_annual": rounded(_mean(rows, "turnover") * periods_per_year),
        "cost_annual": rounded(_mean(rows, "cost") * periods_per_year),
    }


def _mean(rows: pl.DataFrame, column: str) -> float:
    return float(rows[column].mean()) if column in rows.columns and rows.height else 0.0


def _annual_sharpe(values: list[float], periods_per_year: float) -> float | None:
    if len(values) < 2:
        return None
    mean, sd, _, _ = _moments(values)
    return mean / sd * math.sqrt(periods_per_year) if sd else None


# --- Modern cross-sectional portfolio construction & liquidation stress (Decision 0060) ---


def _check_positive_float(value: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{label} 必须是有限数字")
    if value <= 0.0:
        raise ValueError(f"{label} 必须是正数")
    return float(value)


def _check_int_at_least(value: int, minimum: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{label} 必须是不少于 {minimum} 的整数")
    return value


def _check_knowable(table: pl.DataFrame, label: str) -> None:
    unknown = table.filter(pl.col("knowable_time").is_null()).height
    if unknown:
        raise ValueError(f"{label}缺少可知时间：{unknown} 行（无法排除前视）")
    ahead = table.filter(pl.col("knowable_time").cast(TIME) > pl.col("time").cast(TIME))
    if ahead.height:
        raise ValueError(f"{label}在调仓时刻之后才可知：{ahead.height} 行（前视）")


def _clean_close_bars(klines: pl.DataFrame) -> pl.DataFrame:
    """Valid positive finite close bars deduplicated identically to `prices_at`."""
    return (
        klines.select("symbol", "close", pl.col("knowable_time").cast(TIME))
        .drop_nulls()
        .filter(pl.col("close").is_finite() & (pl.col("close") > 0))
        .sort("symbol", "knowable_time", "close")
        .unique(subset=["symbol", "knowable_time"], keep="last", maintain_order=True)
        .sort("symbol", "knowable_time")
    )


def ewma_volatility_table(
    klines: pl.DataFrame,
    times: list[datetime],
    *,
    half_life_bars: float = 168.0,
    min_bars: int = 48,
    periods_per_year: float = 8760.0,
) -> pl.DataFrame:
    """Strictly causal annualized zero-mean EWMA volatility per `(symbol, time)`.

    Uses only bars with `knowable_time <= time`. Returns columns
    `symbol, time, vol, knowable_time` sorted by `(symbol, time)`.
    """
    hl = _check_positive_float(half_life_bars, "half_life_bars")
    mb = _check_int_at_least(min_bars, 2, "min_bars")
    ppy = _check_positive_float(periods_per_year, "periods_per_year")
    time_df = _times(times)
    empty = pl.DataFrame(
        schema={"symbol": pl.String, "time": TIME, "vol": pl.Float64, "knowable_time": TIME}
    )
    bars = _clean_close_bars(klines)
    if bars.is_empty():
        return empty

    ann = math.sqrt(ppy)
    vol_bars = (
        bars.with_columns(ret=(pl.col("close") / pl.col("close").shift(1).over("symbol") - 1.0))
        .filter(pl.col("ret").is_finite())
        .with_columns(
            ewma_var=(pl.col("ret") * pl.col("ret"))
            .ewm_mean(half_life=hl, adjust=True, min_samples=mb)
            .over("symbol")
        )
        .filter(pl.col("ewma_var").is_finite())
        .with_columns(vol=pl.col("ewma_var").clip(lower_bound=0.0).sqrt() * ann)
        .select("symbol", "knowable_time", "vol")
        .sort("knowable_time", "symbol")
    )
    if vol_bars.is_empty():
        return empty

    grid = time_df.join(vol_bars.select("symbol").unique(), how="cross").sort("time", "symbol")
    joined = grid.join_asof(
        vol_bars,
        left_on="time",
        right_on="knowable_time",
        by="symbol",
        strategy="backward",
        check_sortedness=False,
    )
    return (
        joined.drop_nulls("vol")
        .select("symbol", "time", "vol", "knowable_time")
        .sort("symbol", "time")
    )


def _normalize_side_weights(
    raw_scores: dict[str, float],
    *,
    target_gross: float,
    max_single_weight: float | None,
) -> dict[str, float]:
    """Normalize positive side scores to sum to `<= target_gross`, each `<= max_single_weight`."""
    remaining = {k: v for k, v in raw_scores.items() if v > 0.0}
    if not remaining or target_gross <= 0.0:
        return {}
    if max_single_weight is None:
        total = sum(remaining.values())
        return {k: target_gross * (v / total) for k, v in remaining.items()}
    fixed: dict[str, float] = {}
    budget = target_gross
    while remaining and budget > TINY:
        total = sum(remaining.values())
        if total <= 0.0:
            break
        capped = [
            k for k, v in remaining.items() if budget * (v / total) > max_single_weight + TINY
        ]
        if not capped:
            for k, v in remaining.items():
                fixed[k] = budget * (v / total)
            break
        for k in capped:
            fixed[k] = max_single_weight
            budget = max(0.0, budget - max_single_weight)
            del remaining[k]
    return fixed


def _select_hysteresis_side(
    rank_list: list[dict[str, object]],
    prev_held: set[str],
    *,
    enter_k: int,
    exit_k: int,
    max_names: int | None,
) -> list[dict[str, object]]:
    kept = [row for row in rank_list[:exit_k] if str(row["symbol"]) in prev_held]
    if max_names is not None:
        kept = kept[:max_names]
    kept_syms = {str(row["symbol"]) for row in kept}
    entrants = [row for row in rank_list[:enter_k] if str(row["symbol"]) not in kept_syms]
    if max_names is not None:
        room = max(0, max_names - len(kept))
        return kept + entrants[:room]
    return kept + entrants


def rank_buffer_weights(
    signal: pl.DataFrame,
    tradable: pl.DataFrame,
    *,
    long: str,
    enter_frac: float = 0.15,
    exit_frac: float = 0.30,
    min_names: int = 10,
    max_names_per_side: int | None = None,
    volatility: pl.DataFrame | None = None,
    vol_floor: float = 0.10,
    gross_exposure: float = 1.0,
    max_single_weight: float | None = None,
) -> pl.DataFrame:
    """Strictly causal dollar-neutral weights with rank hysteresis buffer and inverse-vol sizing.

    At each rebalance time in ascending order:
    - Existing holdings stay on their side while ranked inside `exit_frac`; new positions enter
      only inside `enter_frac` (`0 < enter_frac <= exit_frac < 0.5`), reducing rank-cliff churn.
    - Optional `max_names_per_side` caps active positions per side (critical for small accounts
      to keep every leg above exchange minimum trade notional).
    - Optional `volatility` table (`symbol, time, vol, knowable_time`, strictly causal) sizes
      each leg proportional to `1 / max(vol_floor, vol)`; omitting it uses equal weights per side.
    - Both sides are matched to equal gross exposure so exact dollar neutrality holds even when
      `max_single_weight` binds.
    """
    if long not in ("low", "high"):
        raise ValueError('long 只能是 "low" 或 "high"')
    ef = _check_positive_float(enter_frac, "enter_frac")
    xf = _check_positive_float(exit_frac, "exit_frac")
    if ef > xf or xf >= 0.5:
        raise ValueError("必须满足 0 < enter_frac <= exit_frac < 0.5")
    mn = _check_int_at_least(min_names, 2, "min_names")
    max_side = (
        None
        if max_names_per_side is None
        else _check_int_at_least(max_names_per_side, 1, "max_names_per_side")
    )
    vf = _check_positive_float(vol_floor, "vol_floor")
    gross = _check_positive_float(gross_exposure, "gross_exposure")
    max_w = (
        None
        if max_single_weight is None
        else _check_positive_float(max_single_weight, "max_single_weight")
    )

    _unique(signal, "信号")
    _unique(tradable, "可交易表")
    _check_knowable(signal, "信号")
    if volatility is not None:
        _unique(volatility, "波动率表")
        _check_knowable(volatility, "波动率表")

    empty = pl.DataFrame(schema={"symbol": pl.String, "time": TIME, "weight": pl.Float64})
    all_times_df = tradable.select(pl.col("time").cast(TIME)).unique().sort("time")
    if all_times_df.is_empty():
        return empty
    all_times = all_times_df["time"].to_list()

    fresh = tradable.filter("fresh").select("symbol", pl.col("time").cast(TIME))
    eligible = (
        signal.select("symbol", pl.col("time").cast(TIME), "value")
        .filter(pl.col("value").is_finite())
        .join(fresh, on=["symbol", "time"])
    )
    if volatility is not None:
        vol_clean = volatility.select("symbol", pl.col("time").cast(TIME), "vol").filter(
            pl.col("vol").is_finite() & (pl.col("vol") > 0)
        )
        eligible = eligible.join(vol_clean, on=["symbol", "time"])
    else:
        eligible = eligible.with_columns(vol=pl.lit(1.0))

    by_time: dict[datetime, list[dict[str, object]]] = {}
    for row in eligible.sort("time", "value", "symbol").to_dicts():
        by_time.setdefault(row["time"], []).append(row)

    prev_longs: set[str] = set()
    prev_shorts: set[str] = set()
    out_rows: list[tuple[str, datetime, float]] = []
    half_gross = 0.5 * gross

    for t in all_times:
        rows_t = by_time.get(t)
        if not rows_t or len(rows_t) < mn:
            prev_longs = set()
            prev_shorts = set()
            continue
        n = len(rows_t)
        enter_k = max(1, min(n // 2, math.floor(n * ef)))
        if max_side is not None:
            enter_k = min(enter_k, max_side)
        exit_k = min(n // 2, max(enter_k, math.floor(n * xf)))

        # `rows_t` is already sorted ascending by `(value, symbol)`. Using exact reverse
        # guarantees disjoint long/short pools of size `exit_k <= n // 2` even when all values tie.
        if long == "low":
            long_rank = rows_t
            short_rank = list(reversed(rows_t))
        else:
            long_rank = list(reversed(rows_t))
            short_rank = rows_t

        long_sel = _select_hysteresis_side(
            long_rank, prev_longs, enter_k=enter_k, exit_k=exit_k, max_names=max_side
        )
        short_sel = _select_hysteresis_side(
            short_rank, prev_shorts, enter_k=enter_k, exit_k=exit_k, max_names=max_side
        )
        if not long_sel or not short_sel:
            prev_longs = set()
            prev_shorts = set()
            continue

        if volatility is not None:
            long_scores = {str(r["symbol"]): 1.0 / max(vf, float(r["vol"])) for r in long_sel}
            short_scores = {str(r["symbol"]): 1.0 / max(vf, float(r["vol"])) for r in short_sel}
        else:
            long_scores = {str(r["symbol"]): 1.0 for r in long_sel}
            short_scores = {str(r["symbol"]): 1.0 for r in short_sel}

        long_w = _normalize_side_weights(
            long_scores, target_gross=half_gross, max_single_weight=max_w
        )
        short_w = _normalize_side_weights(
            short_scores, target_gross=half_gross, max_single_weight=max_w
        )
        sum_l = sum(long_w.values())
        sum_s = sum(short_w.values())
        matched = min(sum_l, sum_s)
        if matched <= TINY:
            prev_longs = set()
            prev_shorts = set()
            continue
        if sum_l > matched + TINY:
            scale_l = matched / sum_l
            long_w = {k: v * scale_l for k, v in long_w.items()}
        if sum_s > matched + TINY:
            scale_s = matched / sum_s
            short_w = {k: v * scale_s for k, v in short_w.items()}

        prev_longs = set(long_w)
        prev_shorts = set(short_w)
        for sym, w in long_w.items():
            out_rows.append((sym, t, w))
        for sym, w in short_w.items():
            out_rows.append((sym, t, -w))

    if not out_rows:
        return empty
    return pl.DataFrame(
        {
            "symbol": [r[0] for r in out_rows],
            "time": pl.Series([r[1] for r in out_rows]).cast(TIME),
            "weight": [r[2] for r in out_rows],
        }
    ).sort("time", "symbol")


def _exp_tilt_side(
    base_weights: dict[str, float],
    betas: dict[str, float],
    *,
    theta: float,
    side_gross: float,
    sign: float,
) -> dict[str, float]:
    """Exponentially tilt positive side weights by `exp(sign * theta * beta)` safely."""
    exponents = {sym: sign * theta * betas[sym] for sym in base_weights}
    shift = max(exponents.values())
    unnorm = {sym: w * math.exp(exponents[sym] - shift) for sym, w in base_weights.items()}
    total = sum(unnorm.values())
    if total <= 0.0:
        return dict(base_weights)
    return {sym: side_gross * (u / total) for sym, u in unnorm.items()}


def beta_neutralize_weights(
    weights: pl.DataFrame,
    klines: pl.DataFrame,
    *,
    benchmark_symbol: str = "BTCUSDT",
    lookback_bars: int = 168,
    min_bars: int = 48,
    beta_clip: tuple[float, float] = (-2.0, 4.0),
    max_tilt_theta: float = 10.0,
    max_single_weight: float | None = None,
) -> pl.DataFrame:
    """Strictly causal rolling benchmark-beta neutralization preserving exact dollar neutrality.

    At each rebalance time `t`, estimates each held symbol's OLS beta against `benchmark_symbol`
    using ONLY overlapping bar returns with `knowable_time <= t` over the latest `lookback_bars`
    benchmark bars (falling back to beta=1.0 when fewer than `min_bars` overlap). Solves the
    monotone 1D KL-projection `w_L(theta) ~ w_L * exp(-theta * beta)` and
    `w_S(theta) ~ |w_S| * exp(+theta * beta)` via bisection, preserving every leg's sign,
    exact side gross exposures (hence exact dollar neutrality and total gross exposure), and
    optional `max_single_weight` when feasible.
    """
    if not isinstance(benchmark_symbol, str) or not benchmark_symbol.strip():
        raise ValueError("benchmark_symbol 必须是非空字符串")
    lb = _check_int_at_least(lookback_bars, 2, "lookback_bars")
    mb = _check_int_at_least(min_bars, 2, "min_bars")
    if mb > lb:
        raise ValueError("min_bars 不能大于 lookback_bars")
    if (
        not isinstance(beta_clip, tuple)
        or len(beta_clip) != 2
        or not all(
            not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)
            for v in beta_clip
        )
        or beta_clip[0] >= beta_clip[1]
    ):
        raise ValueError("beta_clip 必须是满足 lo < hi 的有限二元组")
    theta_cap = _check_positive_float(max_tilt_theta, "max_tilt_theta")
    max_w = (
        None
        if max_single_weight is None
        else _check_positive_float(max_single_weight, "max_single_weight")
    )

    _unique(weights, "权重表")
    empty = pl.DataFrame(schema={"symbol": pl.String, "time": TIME, "weight": pl.Float64})
    if weights.is_empty():
        return empty
    if weights.filter(~pl.col("weight").is_finite()).height:
        raise ValueError("权重表包含缺失或非有限权重")

    w_norm = weights.select("symbol", pl.col("time").cast(TIME), "weight").sort("time", "symbol")
    rebal_times = w_norm["time"].unique().sort().to_list()
    needed_syms = set(w_norm["symbol"].unique().to_list()) | {benchmark_symbol}

    bars = _clean_close_bars(klines.filter(pl.col("symbol").is_in(sorted(needed_syms))))
    ret_df = (
        bars.with_columns(ret=(pl.col("close") / pl.col("close").shift(1).over("symbol") - 1.0))
        .filter(pl.col("ret").is_finite())
        .select("symbol", "knowable_time", "ret")
        .sort("symbol", "knowable_time")
    )

    # Index per-symbol `(knowable_time, ret)` maps for deterministic strictly causal lookups.
    sym_returns: dict[str, dict[datetime, float]] = {}
    bench_times: list[datetime] = []
    bench_rets: list[float] = []
    for row in ret_df.to_dicts():
        sym = str(row["symbol"])
        kt = row["knowable_time"]
        r = float(row["ret"])
        if sym == benchmark_symbol:
            bench_times.append(kt)
            bench_rets.append(r)
        sym_returns.setdefault(sym, {})[kt] = r

    by_time: dict[datetime, list[tuple[str, float]]] = {}
    for row in w_norm.to_dicts():
        by_time.setdefault(row["time"], []).append((str(row["symbol"]), float(row["weight"])))

    out_rows: list[tuple[str, datetime, float]] = []
    lo_clip, hi_clip = float(beta_clip[0]), float(beta_clip[1])

    for t in rebal_times:
        items = by_time[t]
        longs = {sym: w for sym, w in items if w > 0.0}
        shorts = {sym: -w for sym, w in items if w < 0.0}
        if not longs or not shorts:
            raise ValueError("权重表必须同时包含多头和空头才能进行贝塔中性化")

        end_pos = bisect.bisect_right(bench_times, t)
        start_pos = max(0, end_pos - lb)
        win_ts = bench_times[start_pos:end_pos]
        win_br = bench_rets[start_pos:end_pos]

        betas: dict[str, float] = {}
        for sym in set(longs) | set(shorts):
            if sym == benchmark_symbol:
                betas[sym] = 1.0
                continue
            s_map = sym_returns.get(sym, {})
            xs: list[float] = []
            ys: list[float] = []
            for kt, br in zip(win_ts, win_br, strict=True):
                sr = s_map.get(kt)
                if sr is not None:
                    xs.append(br)
                    ys.append(sr)
            if len(xs) < mb:
                betas[sym] = 1.0
                continue
            mx = sum(xs) / len(xs)
            my = sum(ys) / len(ys)
            vx = sum((x - mx) * (x - mx) for x in xs)
            if vx <= 1e-18:
                betas[sym] = 1.0
                continue
            cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
            betas[sym] = max(lo_clip, min(hi_clip, cov / vx))

        h_l = sum(longs.values())
        h_s = sum(shorts.values())

        def _eval(
            theta: float,
            _longs: dict[str, float] = longs,
            _shorts: dict[str, float] = shorts,
            _betas: dict[str, float] = betas,
            _hl: float = h_l,
            _hs: float = h_s,
        ) -> tuple[float, dict[str, float], dict[str, float]]:
            lw = _exp_tilt_side(_longs, _betas, theta=theta, side_gross=_hl, sign=-1.0)
            sw = _exp_tilt_side(_shorts, _betas, theta=theta, side_gross=_hs, sign=1.0)
            nb = sum(w * _betas[s] for s, w in lw.items()) - sum(
                w * _betas[s] for s, w in sw.items()
            )
            return nb, lw, sw

        def _within_cap(lw: dict[str, float], sw: dict[str, float]) -> bool:
            if max_w is None:
                return True
            return max(max(lw.values()), max(sw.values())) <= max_w + TINY

        nb0, lw0, sw0 = _eval(0.0)
        if abs(nb0) <= TINY:
            best_lw, best_sw = lw0, sw0
        else:
            direction = 1.0 if nb0 > 0.0 else -1.0
            limit = direction * theta_cap
            # If max_single_weight is enforced and theta=0 satisfies it, bound |theta| to feasible.
            if max_w is not None and _within_cap(lw0, sw0):
                _, lw_lim, sw_lim = _eval(limit)
                if not _within_cap(lw_lim, sw_lim):
                    f_lo, f_hi = 0.0, limit
                    for _ in range(48):
                        mid = 0.5 * (f_lo + f_hi)
                        _, lwm, swm = _eval(mid)
                        if _within_cap(lwm, swm):
                            f_lo = mid
                        else:
                            f_hi = mid
                    limit = f_lo

            nb_lim, lw_lim, sw_lim = _eval(limit)
            if (nb0 > 0.0 and nb_lim <= 0.0) or (nb0 < 0.0 and nb_lim >= 0.0):
                a, b = (0.0, limit) if limit >= 0.0 else (limit, 0.0)
                fa, _, _ = _eval(a)
                for _ in range(64):
                    mid = 0.5 * (a + b)
                    fm, _, _ = _eval(mid)
                    if abs(fm) <= TINY:
                        a = b = mid
                        break
                    if (fa > 0.0 and fm > 0.0) or (fa < 0.0 and fm < 0.0):
                        a, fa = mid, fm
                    else:
                        b = mid
                _, best_lw, best_sw = _eval(0.5 * (a + b))
            else:
                best_lw, best_sw = (lw_lim, sw_lim) if abs(nb_lim) < abs(nb0) else (lw0, sw0)

        for sym, w in best_lw.items():
            out_rows.append((sym, t, w))
        for sym, w in best_sw.items():
            out_rows.append((sym, t, -w))

    return pl.DataFrame(
        {
            "symbol": [r[0] for r in out_rows],
            "time": pl.Series([r[1] for r in out_rows]).cast(TIME),
            "weight": [r[2] for r in out_rows],
        }
    ).sort("time", "symbol")


@dataclass(frozen=True)
class LiquidationStressResult:
    """Outcome of conservative hour-by-hour maintenance-margin & gap stress verification."""

    passed: bool
    leverage_multiplier: float
    maintenance_margin_rate: float
    min_required_margin_buffer: float
    shock_adverse_move: float
    hours_checked: int
    liquidation_events: int
    min_margin_buffer: float
    worst_hourly_drawdown: float
    worst_bar_time: datetime | None
    final_equity: float

    def to_dict(self) -> dict[str, object]:
        return {
            "passed": self.passed,
            "leverage_multiplier": self.leverage_multiplier,
            "maintenance_margin_rate": self.maintenance_margin_rate,
            "min_required_margin_buffer": self.min_required_margin_buffer,
            "shock_adverse_move": self.shock_adverse_move,
            "hours_checked": self.hours_checked,
            "liquidation_events": self.liquidation_events,
            "min_margin_buffer": rounded(self.min_margin_buffer),
            "worst_hourly_drawdown": rounded(self.worst_hourly_drawdown),
            "worst_bar_time": None
            if self.worst_bar_time is None
            else self.worst_bar_time.isoformat(),
            "final_equity": rounded(self.final_equity),
        }


def hourly_liquidation_stress(
    weights: pl.DataFrame,
    klines: pl.DataFrame,
    *,
    times: list[datetime],
    max_staleness: timedelta = timedelta(hours=1),
    leverage_multiplier: float = 1.0,
    maintenance_margin_rate: float = 0.05,
    min_required_margin_buffer: float = 2.5,
    shock_adverse_move: float = 0.0,
) -> LiquidationStressResult:
    """Verify hour-by-hour worst-case intraday margin safety across rebalance intervals.

    Conservative assumptions:
    - Within each hour `h` inside `(t_k, t_{k+1}]`, assumes every long simultaneously hits
      `low * (1 - shock_adverse_move)` while every short simultaneously hits
      `high * (1 + shock_adverse_move)`.
    - Checks worst intraday mark-to-market equity against `maintenance_margin_rate` times
      mark-to-market gross notional; records liquidation whenever `margin_buffer <= 1.0` or
      equity hits `<= 0`.
    - Passes iff `hours_checked > 0`, `liquidation_events == 0`, and
      `min_margin_buffer >= min_required_margin_buffer`.
    """
    lev = _check_positive_float(leverage_multiplier, "leverage_multiplier")
    mmr = _check_positive_float(maintenance_margin_rate, "maintenance_margin_rate")
    if mmr >= 1.0:
        raise ValueError("maintenance_margin_rate 必须小于 1.0")
    req_buf = _check_positive_float(min_required_margin_buffer, "min_required_margin_buffer")
    if req_buf < 1.0:
        raise ValueError("min_required_margin_buffer 不能小于 1.0")
    if (
        isinstance(shock_adverse_move, bool)
        or not isinstance(shock_adverse_move, (int, float))
        or not math.isfinite(shock_adverse_move)
        or not (0.0 <= shock_adverse_move < 1.0)
    ):
        raise ValueError("shock_adverse_move 必须在 [0, 1) 之间")
    shock = float(shock_adverse_move)
    _unique(weights, "权重表")
    if weights.height and weights.filter(~pl.col("weight").is_finite()).height:
        raise ValueError("权重表包含缺失或非有限权重")
    _times(times)
    if len(times) < 2:
        raise ValueError("times 至少需要 2 个调仓时刻")

    px = prices_at(klines, times, max_staleness=max_staleness)
    px_map: dict[tuple[str, datetime], tuple[float, bool]] = {
        (str(r["symbol"]), r["time"]): (float(r["price"]), bool(r["fresh"])) for r in px.to_dicts()
    }

    w_norm = weights.select("symbol", pl.col("time").cast(TIME), "weight").sort("time", "symbol")
    held_syms = sorted(w_norm["symbol"].unique().to_list())
    w_by_time: dict[datetime, list[tuple[str, float]]] = {}
    for row in w_norm.to_dicts():
        w_by_time.setdefault(row["time"], []).append((str(row["symbol"]), float(row["weight"])))

    ohlc = (
        klines.filter(pl.col("symbol").is_in(held_syms))
        .select("symbol", "high", "low", "close", pl.col("knowable_time").cast(TIME))
        .drop_nulls()
        .filter(
            pl.col("high").is_finite()
            & pl.col("low").is_finite()
            & pl.col("close").is_finite()
            & (pl.col("high") > 0)
            & (pl.col("low") > 0)
            & (pl.col("close") > 0)
        )
        .sort("knowable_time", "symbol", "close")
        .unique(subset=["symbol", "knowable_time"], keep="last", maintain_order=True)
        .sort("knowable_time", "symbol")
    )
    bars_by_kt: dict[datetime, dict[str, tuple[float, float, float]]] = {}
    for row in ohlc.to_dicts():
        kt = row["knowable_time"]
        lo = min(float(row["low"]), float(row["close"]))
        hi = max(float(row["high"]), float(row["close"]))
        bars_by_kt.setdefault(kt, {})[str(row["symbol"])] = (lo, hi, float(row["close"]))
    sorted_kts = sorted(bars_by_kt)

    equity = 1.0
    peak_equity = 1.0
    hours_checked = 0
    liquidation_events = 0
    min_buf = float("inf")
    worst_dd = 0.0
    worst_time: datetime | None = None
    liquidated = False

    for t_start, t_end in itertools.pairwise(times):
        if liquidated:
            break
        legs = w_by_time.get(t_start)
        if not legs:
            continue
        scaled_legs: list[tuple[str, float, float, float]] = []
        for sym, raw_w in legs:
            if abs(raw_w) <= TINY:
                continue
            entry_rec = px_map.get((sym, t_start))
            exit_rec = px_map.get((sym, t_end))
            if entry_rec is None or not entry_rec[1]:
                raise ValueError(f"持仓 {sym} 在 {t_start.isoformat()} 缺少新鲜入场价格")
            if exit_rec is None:
                raise ValueError(f"持仓 {sym} 在 {t_end.isoformat()} 缺少出场价格")
            scaled_legs.append((sym, raw_w * lev, entry_rec[0], exit_rec[0]))

        if not scaled_legs:
            continue

        last_close = {sym: p0 for sym, _, p0, _ in scaled_legs}
        idx_lo = bisect.bisect_right(sorted_kts, t_start)
        idx_hi = bisect.bisect_right(sorted_kts, t_end)
        for idx in range(idx_lo, idx_hi):
            kt = sorted_kts[idx]
            hour_bars = bars_by_kt[kt]
            pnl_frac = 0.0
            gross_frac = 0.0
            for sym, w_i, p0, _ in scaled_legs:
                bar = hour_bars.get(sym)
                if bar is not None:
                    lo_h, hi_h, close_h = bar
                    last_close[sym] = close_h
                else:
                    c_prev = last_close[sym]
                    lo_h = hi_h = c_prev
                p_worst = max(0.0, lo_h * (1.0 - shock)) if w_i > 0.0 else hi_h * (1.0 + shock)
                pnl_frac += w_i * (p_worst / p0 - 1.0)
                gross_frac += abs(w_i) * (p_worst / p0)

            eq_worst = equity * (1.0 + pnl_frac)
            mm_req = equity * gross_frac * mmr
            if eq_worst <= 0.0:
                buf = 0.0
            elif mm_req > 0.0:
                buf = eq_worst / mm_req
            else:
                buf = float("inf")

            hours_checked += 1
            if buf < min_buf:
                min_buf = buf
                worst_time = kt
            dd_h = 1.0 - max(0.0, eq_worst) / peak_equity if peak_equity > 0.0 else 1.0
            if dd_h > worst_dd:
                worst_dd = dd_h
            if buf <= 1.0 or eq_worst <= 0.0:
                liquidation_events += 1
                equity = max(0.0, eq_worst)
                liquidated = True
                break

        if liquidated:
            break

        period_ret = sum(w_i * (p1 / p0 - 1.0) for _, w_i, p0, p1 in scaled_legs)
        equity = max(0.0, equity * (1.0 + period_ret))
        if equity > peak_equity:
            peak_equity = equity
        if equity <= 0.0:
            liquidation_events += 1
            min_buf = 0.0
            worst_dd = 1.0
            liquidated = True
            break

    passed = hours_checked > 0 and liquidation_events == 0 and min_buf >= req_buf
    return LiquidationStressResult(
        passed=passed,
        leverage_multiplier=lev,
        maintenance_margin_rate=mmr,
        min_required_margin_buffer=req_buf,
        shock_adverse_move=shock,
        hours_checked=hours_checked,
        liquidation_events=liquidation_events,
        min_margin_buffer=0.0 if hours_checked == 0 else min_buf,
        worst_hourly_drawdown=worst_dd,
        worst_bar_time=worst_time,
        final_equity=equity,
    )
