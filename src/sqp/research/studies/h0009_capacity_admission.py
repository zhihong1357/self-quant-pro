"""G4 Step 2 Task A: H-0009 (T-0006) precommitted-pool admission & real-data capacity curve.

Strictly reads ONLY the U1 `exploration` segment (`2019-12-01` .. `2024-01-31`) via
`PointInTime` — NEVER reads confirmation, vault, or forward data (Decision 0030 §2-3).

Reproduces T-0006's frozen weekly small/mid perpetual funding-carry specification:
1. Constructs exact contract-level `PeriodExecution` + `TradeLeg` objects (using strictly
   causal lagged 30-day median daily quote volume as ADV and lagged 30-day daily return
   volatility) whose aggregate gross return, funding carry, and drifted turnover match
   `sqp.research.engine.portfolio_returns` period-for-period;
2. Computes fixed-AUM capacity curves (`$1,000` .. `$50,000,000`, 1x & 2x costs, Gate D
   `ewc_nu = 12`) under:
   - frozen `config/protocol.toml [costs.u1_binance_um]` taker model (5 bps + 2 bps spread +
     sqrt impact + 5% ADV cap + $10 min trade notional),
   - the same protocol taker model with sub-1% same-sign micro-drift dust filtered,
   - an empirical Abdi-Ranaldo half-spread stress curve, and
   - a maker reference curve (reported only);
3. Executes `sqp.research.model.evaluate_signal_admission` in `mode="precommitted_pool"`
   against the frozen allowlist (`H-0009 -> ("0030", "T-0006")`) with zero forward peeking.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import polars as pl

from sqp.data.pit import PointInTime
from sqp.research.costs import (
    CryptoCostModel,
    PeriodExecution,
    TradeLeg,
    build_capacity_curve,
)
from sqp.research.engine import (
    period_returns,
    portfolio_returns,
    prices_at,
    quantile_weights,
    rebalance_times,
    rounded,
    summarize,
)
from sqp.research.model import (
    AdmissionSpec,
    evaluate_signal_admission,
)
from sqp.research.studies import SECTIONS, Outcome

KLINES, FUNDING = "um-klines-1h", "um-funding"
DAY, HOUR = timedelta(days=1), timedelta(hours=1)
TIME = pl.Datetime("us", "UTC")
COLUMNS = ["symbol", "open_time", "close", "high", "low", "volume", "quote_volume"]
EXPLORATION_END_LIMIT = datetime(2024, 1, 31, 23, 59, 59, tzinfo=UTC)


def parse_utc(text: str) -> datetime:
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def every_day(table: pl.DataFrame) -> pl.DataFrame:
    if table.is_empty():
        return table
    days = pl.datetime_range(
        table["day"].min(), table["day"].max(), "1d", time_unit="us", time_zone="UTC", eager=True
    )
    grid = table.select("symbol").unique().join(pl.DataFrame({"day": days}), how="cross")
    return grid.join(table, on=["symbol", "day"], how="left").sort("symbol", "day")


def valid_bars(klines: pl.DataFrame) -> pl.DataFrame:
    prices = [pl.col(c).is_finite() & (pl.col(c) > 0) for c in ("close", "high", "low")]
    volume = pl.col("quote_volume").is_finite() & (pl.col("quote_volume") >= 0)
    return klines.filter(pl.all_horizontal(*prices) & volume)


def settlements(funding: pl.DataFrame) -> pl.DataFrame:
    hours = (
        pl.when(pl.col("funding_interval_hours") > 0)
        .then(pl.col("funding_interval_hours"))
        .otherwise(8)
    )
    return (
        funding.filter(pl.col("funding_rate").is_finite())
        .with_columns(
            pl.col("calc_time", "knowable_time").cast(TIME),
            per_8h=pl.col("funding_rate") * 8 / hours,
        )
        .group_by("symbol", "calc_time")
        .agg(
            pl.col("knowable_time").min(),
            pl.col("funding_rate").mean(),
            pl.col("per_8h").mean(),
        )
        .sort("calc_time", "symbol")
    )


def daily_volume(klines: pl.DataFrame) -> pl.DataFrame:
    return klines.group_by(
        "symbol", pl.col("open_time").cast(TIME).dt.truncate("1d").alias("day")
    ).agg(pl.col("quote_volume").sum().alias("volume"))


def liquidity_table(volume: pl.DataFrame, days: int, min_days: int) -> pl.DataFrame:
    rolled = every_day(volume).with_columns(
        liquidity=pl.col("volume").rolling_median(days, min_samples=min_days).over("symbol"),
    )
    return rolled.select("symbol", (pl.col("day") + DAY).alias("day"), "liquidity").drop_nulls(
        "liquidity"
    )


def daily_vol_table(klines: pl.DataFrame, days: int, min_days: int) -> pl.DataFrame:
    """Strictly causal lagged rolling daily return volatility per contract."""
    daily_close = (
        klines.select(
            "symbol",
            pl.col("open_time").cast(TIME),
            pl.col("open_time").cast(TIME).dt.truncate("1d").alias("day"),
            "close",
        )
        .sort("symbol", "open_time")
        .group_by("symbol", "day")
        .agg(pl.col("close").last().alias("close"))
        .sort("symbol", "day")
        .with_columns(
            prev_close=pl.col("close").shift(1).over("symbol"),
            prev_day=pl.col("day").shift(1).over("symbol"),
        )
        .filter((pl.col("day") - pl.col("prev_day")) == DAY)
        .with_columns(dret=pl.col("close") / pl.col("prev_close") - 1.0)
        .filter(pl.col("dret").is_finite())
        .select("symbol", "day", "dret")
    )
    if daily_close.is_empty():
        return pl.DataFrame(schema={"symbol": pl.String, "day": TIME, "daily_vol": pl.Float64})
    rolled = (
        every_day(daily_close)
        .with_columns(
            daily_vol=pl.col("dret").rolling_std(days, min_samples=min_days).over("symbol"),
        )
        .with_columns(pl.col("daily_vol").forward_fill().over("symbol"))
    )
    return (
        rolled.select(
            "symbol",
            (pl.col("day") + DAY).alias("day"),
            pl.col("daily_vol").clip(lower_bound=0.005),
        )
        .drop_nulls("daily_vol")
        .sort("symbol", "day")
    )


def half_spread_table(klines: pl.DataFrame, days: int, min_days: int) -> pl.DataFrame:
    terms = (
        klines.select(
            "symbol",
            pl.col("open_time").cast(TIME),
            pl.col("close").log().alias("c"),
            ((pl.col("high").log() + pl.col("low").log()) / 2).alias("m"),
        )
        .sort("symbol", "open_time")
        .with_columns(
            m_next=pl.col("m").shift(-1).over("symbol"),
            next_open=pl.col("open_time").shift(-1).over("symbol"),
        )
        .filter(pl.col("next_open") - pl.col("open_time") == HOUR)
        .with_columns(term=4 * (pl.col("c") - pl.col("m")) * (pl.col("c") - pl.col("m_next")))
        .filter(pl.col("term").is_finite())
    )
    daily = terms.group_by("symbol", pl.col("next_open").dt.truncate("1d").alias("day")).agg(
        pl.col("term").mean()
    )
    rolled = (
        every_day(daily)
        .with_columns(s2=pl.col("term").rolling_mean(days, min_samples=min_days).over("symbol"))
        .with_columns(pl.col("s2").forward_fill().over("symbol"))
    )
    return rolled.select(
        "symbol",
        (pl.col("day") + DAY).alias("day"),
        (pl.col("s2").clip(lower_bound=0.0).sqrt() / 2).alias("half_spread"),
    ).drop_nulls("half_spread")


def by_day(table: pl.DataFrame, rows: pl.DataFrame) -> pl.DataFrame:
    return (
        rows.with_columns(day=pl.col("time").dt.truncate("1d"))
        .join(table, on=["symbol", "day"], how="left")
        .drop("day")
    )


def cost_table(
    spread: pl.DataFrame, prices: pl.DataFrame, fee: float, with_spread: bool
) -> pl.DataFrame:
    rows = by_day(spread, prices.select("symbol", "time"))
    widest = (
        rows.group_by("time")
        .agg(widest=pl.col("half_spread").max())
        .sort("time")
        .with_columns(pl.col("widest").forward_fill())
    )
    rows = rows.join(widest, on="time", how="left").with_columns(
        pl.col("half_spread").fill_null(pl.col("widest"))
    )
    spread_part = pl.col("half_spread") if with_spread else pl.lit(0.0)
    return rows.select("symbol", "time", (fee + spread_part).alias("cost_rate"))


def eligible_thirds(
    prices: pl.DataFrame, liq: pl.DataFrame, spread: pl.DataFrame, min_volume: float
) -> pl.DataFrame:
    rows = by_day(spread, by_day(liq, prices.filter("fresh").select("symbol", "time")))
    return (
        rows.filter((pl.col("liquidity") >= min_volume) & pl.col("half_spread").is_not_null())
        .sort("time", "liquidity", "symbol")
        .with_columns(n=pl.len().over("time"), rank=pl.int_range(pl.len()).over("time"))
        .select("symbol", "time", (pl.col("rank") * 3 // pl.col("n") + 1).alias("third"))
    )


def funding_signal(funding: pl.DataFrame, times: list[datetime], window: timedelta) -> pl.DataFrame:
    rates = (
        settlements(funding)
        .select("symbol", "knowable_time", pl.col("per_8h").alias("value"))
        .filter(pl.col("value").is_finite())
        .sort("knowable_time")
    )
    starts = pl.DataFrame({"time": pl.Series(times).cast(TIME)}).sort("time")
    assigned = rates.join_asof(
        starts, left_on="knowable_time", right_on="time", strategy="forward"
    ).filter(pl.col("time") - pl.col("knowable_time") < window)
    return (
        assigned.sort("symbol", "time", "knowable_time")
        .group_by("symbol", "time")
        .agg(pl.col("value").mean(), pl.col("knowable_time").max())
        .sort("time", "symbol")
    )


def funding_carry(funding: pl.DataFrame, times: list[datetime]) -> pl.DataFrame:
    starts = pl.DataFrame({"time": pl.Series(times).cast(TIME)}).sort("time")
    settled = (
        settlements(funding)
        .select("symbol", pl.col("calc_time").dt.truncate("1h").alias("settled"), "funding_rate")
        .sort("settled")
    )
    owner = settled.join_asof(
        starts.with_columns(start=pl.col("time")),
        left_on="settled",
        right_on="start",
        strategy="backward",
        allow_exact_matches=False,
    )
    return (
        owner.drop_nulls("time")
        .group_by("symbol", "time")
        .agg((-pl.col("funding_rate").sum()).alias("carry"))
    )


def build_executions(
    weights: pl.DataFrame,
    returns: pl.DataFrame,
    carry: pl.DataFrame,
    liq: pl.DataFrame,
    vol_tbl: pl.DataFrame,
    *,
    min_volume: float,
    micro_drift_band: float,
) -> tuple[list[PeriodExecution], list[PeriodExecution], dict[str, float]]:
    """Build exact contract-level PeriodExecution lists matching `engine.portfolio_returns`."""
    held = (
        weights.join(returns, on=["symbol", "time"], how="left")
        .join(carry.select("symbol", "time", "carry"), on=["symbol", "time"], how="left")
        .with_columns(pl.col("carry").fill_null(0.0))
    )
    per_time = (
        held.sort("time", "symbol")
        .group_by("time")
        .agg(
            gross=(pl.col("weight") * pl.col("ret")).sum(),
            carry=(pl.col("weight") * pl.col("carry")).sum(),
            next_time=pl.col("next_time").first(),
        )
        .sort("time")
    )
    drifted = (
        held.join(per_time.select("time", "gross", pl.col("carry").alias("cash")), on="time")
        .with_columns(
            before=(
                pl.col("weight") * (1.0 + pl.col("ret")) / (1.0 + pl.col("gross") + pl.col("cash"))
            )
        )
        .select("symbol", pl.col("next_time").alias("time"), "before")
    )
    max_next = returns["next_time"].max()
    trades = (
        weights.select("symbol", "time", "weight")
        .join(drifted, on=["symbol", "time"], how="full", coalesce=True)
        .with_columns(pl.col("weight").fill_null(0.0), pl.col("before").fill_null(0.0))
        .filter(pl.col("time") < max_next)
        .with_columns(traded=(pl.col("weight") - pl.col("before")).abs())
        .filter(pl.col("traded") > 1e-12)
        .sort("time", "symbol")
    )

    # Carry forward per-symbol lagged liquidity for exiting contracts (strictly causal).
    liq_ff = (
        every_day(liq)
        .with_columns(pl.col("liquidity").forward_fill().over("symbol"))
        .drop_nulls("liquidity")
    )
    trades_meta = by_day(vol_tbl, by_day(liq_ff, trades))
    med_vol_by_time = (
        trades_meta.group_by("time")
        .agg(med_vol=pl.col("daily_vol").median())
        .sort("time")
        .with_columns(pl.col("med_vol").forward_fill().fill_null(0.04))
    )
    trades_meta = (
        trades_meta.join(med_vol_by_time, on="time", how="left")
        .with_columns(
            adv=pl.col("liquidity").fill_null(min_volume).clip(lower_bound=1.0),
            dvol=pl.col("daily_vol").fill_null(pl.col("med_vol")).fill_null(0.04),
        )
        .select("symbol", "time", "weight", "before", "traded", "adv", "dvol")
    )

    opened = per_time.select("time", period=pl.col("time"))
    closed = per_time.select(pl.col("next_time").alias("time"), period=pl.col("time")).join(
        opened, on="time", how="anti"
    )
    assigned = trades_meta.join(pl.concat([opened, closed]), on="time").sort(
        "period", "symbol", "time"
    )

    legs_raw_by_period: dict[datetime, list[TradeLeg]] = {}
    legs_clean_by_period: dict[datetime, list[TradeLeg]] = {}
    adv_values: list[float] = []
    dvol_values: list[float] = []
    micro_filtered_count = 0
    total_leg_count = 0
    total_dw_sum = 0.0
    filtered_dw_sum = 0.0

    for row in assigned.iter_rows(named=True):
        p_time = row["period"]
        w_new = float(row["weight"])
        w_old = float(row["before"])
        dw = float(row["traded"])
        adv = float(row["adv"])
        dvol = float(row["dvol"])
        total_leg_count += 1
        total_dw_sum += dw
        adv_values.append(adv)
        dvol_values.append(dvol)
        leg = TradeLeg(weight_delta=dw, adv_usd=adv, daily_vol=dvol, share_price_usd=1.0)
        legs_raw_by_period.setdefault(p_time, []).append(leg)
        same_sign_held = (w_new > 0.0 and w_old > 0.0) or (w_new < 0.0 and w_old < 0.0)
        if same_sign_held and dw < micro_drift_band:
            micro_filtered_count += 1
            filtered_dw_sum += dw
        else:
            legs_clean_by_period.setdefault(p_time, []).append(leg)

    execs_raw: list[PeriodExecution] = []
    execs_clean: list[PeriodExecution] = []
    for row in per_time.iter_rows(named=True):
        p_time = row["time"]
        gross_t = float(row["gross"])
        carry_t = float(row["carry"])
        execs_raw.append(
            PeriodExecution(
                gross_return=gross_t,
                invested_weight=0.0,
                idle_cash_weight=1.0,
                risk_free_return=0.0,
                funding_return=carry_t,
                legs=tuple(legs_raw_by_period.get(p_time, ())),
            )
        )
        execs_clean.append(
            PeriodExecution(
                gross_return=gross_t,
                invested_weight=0.0,
                idle_cash_weight=1.0,
                risk_free_return=0.0,
                funding_return=carry_t,
                legs=tuple(legs_clean_by_period.get(p_time, ())),
            )
        )

    adv_sorted = sorted(adv_values)
    vol_sorted = sorted(dvol_values)
    mid_adv = adv_sorted[len(adv_sorted) // 2] if adv_sorted else 0.0
    mid_vol = vol_sorted[len(vol_sorted) // 2] if vol_sorted else 0.0
    diag = {
        "total_legs": float(total_leg_count),
        "micro_drift_legs_filtered": float(micro_filtered_count),
        "filtered_turnover_share": (
            rounded(filtered_dw_sum / total_dw_sum) if total_dw_sum > 0.0 else 0.0
        )
        or 0.0,
        "median_leg_adv_usd": rounded(mid_adv) or 0.0,
        "median_leg_daily_vol": rounded(mid_vol) or 0.0,
    }
    return execs_raw, execs_clean, diag


def evaluate(klines: pl.DataFrame, funding: pl.DataFrame, params: dict) -> Outcome:
    bars = valid_bars(klines)
    offset = timedelta(minutes=int(params["offset_minutes"]))
    every = timedelta(hours=int(params["rebalance_hours"]))
    times = rebalance_times(
        parse_utc(params["start"]) + offset,
        parse_utc(params["end"]) + offset,
        every,
    )
    prices = prices_at(bars, times, max_staleness=HOUR)
    returns = period_returns(prices)
    liq = liquidity_table(
        daily_volume(bars), int(params["liquidity_days"]), int(params["liquidity_min_days"])
    )
    spread = half_spread_table(bars, int(params["spread_days"]), int(params["spread_min_days"]))
    vol_tbl = daily_vol_table(bars, int(params["liquidity_days"]), 10)
    thirds = eligible_thirds(prices, liq, spread, float(params["min_volume"]))
    small = thirds.filter((pl.col("third") <= 2) & (pl.col("time") < times[-1]))
    tradable = prices.join(small, on=["symbol", "time"], how="semi")
    signal = funding_signal(funding, times, window=every)
    weights = quantile_weights(
        signal,
        tradable,
        groups=int(params["groups"]),
        long="low",
        min_names=int(params["min_names"]),
    )
    carry = funding_carry(funding, times)
    taker_tbl = cost_table(spread, prices, float(params["taker_fee"]), with_spread=True)
    taker_2x_tbl = taker_tbl.with_columns(cost_rate=pl.col("cost_rate") * 2.0)
    maker_tbl = cost_table(spread, prices, float(params["maker_fee"]), with_spread=False)

    ppy = float(round(timedelta(days=365) / every))
    net_1x = portfolio_returns(weights, returns, carry=carry, cost_rate=taker_tbl)
    net_2x = portfolio_returns(weights, returns, carry=carry, cost_rate=taker_2x_tbl)
    net_maker = portfolio_returns(weights, returns, carry=carry, cost_rate=maker_tbl)
    if net_1x.height < 4:
        raise ValueError("H-0009 探索集有效周度期数不足 4 期，无法生成容量曲线与准入结论")

    def _summarize_with_total(frame: pl.DataFrame, col: str) -> dict:
        out = summarize(frame, column=col, periods_per_year=int(ppy))
        wealth = 1.0
        for val in frame.sort("time")[col].to_list():
            wealth *= 1.0 + float(val)
        out["total_return"] = rounded(wealth - 1.0)
        return out

    sum_taker = _summarize_with_total(net_1x, "net")
    sum_taker_2x = _summarize_with_total(net_2x, "net")
    sum_maker = _summarize_with_total(net_maker, "net")
    sum_price = _summarize_with_total(net_1x, "gross")
    sum_carry = _summarize_with_total(net_1x, "carry")

    # Observed median Abdi-Ranaldo half-spread across held contracts (bps).
    held_spreads = by_day(spread, weights.select("symbol", "time")).drop_nulls("half_spread")
    emp_spread_bps = (
        float(held_spreads["half_spread"].median()) * 1e4
        if held_spreads.height > 0
        else float(params["half_spread_bps"])
    )
    if not math.isfinite(emp_spread_bps) or emp_spread_bps < 0.0:
        emp_spread_bps = float(params["half_spread_bps"])

    execs_raw, execs_clean, leg_diag = build_executions(
        weights,
        returns,
        carry,
        liq,
        vol_tbl,
        min_volume=float(params["min_volume"]),
        micro_drift_band=float(params.get("micro_drift_band", 0.01)),
    )

    cap_grid = tuple(float(c) for c in params["capital_grid_usd"])
    stress_mult = float(params.get("stressed_cost_multiplier", 2.0))
    ewc_nu = int(params.get("ewc_nu", 12))

    proto_model = CryptoCostModel(
        taker_fee_bps=float(params["taker_fee_bps"]),
        maker_fee_bps=float(params["maker_fee_bps"]),
        use_maker=False,
        half_spread_bps=float(params["half_spread_bps"]),
        impact_coeff=float(params["impact_coeff"]),
        max_adv_participation=float(params["max_adv_participation"]),
        min_trade_notional_usd=float(params["min_trade_notional_usd"]),
    )
    emp_model = CryptoCostModel(
        taker_fee_bps=float(params["taker_fee_bps"]),
        maker_fee_bps=float(params["maker_fee_bps"]),
        use_maker=False,
        half_spread_bps=emp_spread_bps,
        impact_coeff=float(params["impact_coeff"]),
        max_adv_participation=float(params["max_adv_participation"]),
        min_trade_notional_usd=float(params["min_trade_notional_usd"]),
    )
    maker_model = CryptoCostModel(
        taker_fee_bps=float(params["taker_fee_bps"]),
        maker_fee_bps=float(params["maker_fee_bps"]),
        use_maker=True,
        half_spread_bps=0.0,
        impact_coeff=float(params["impact_coeff"]),
        max_adv_participation=float(params["max_adv_participation"]),
        min_trade_notional_usd=float(params["min_trade_notional_usd"]),
    )

    curve_proto = build_capacity_curve(
        execs_raw,
        proto_model,
        periods_per_year=ppy,
        capital_grid_usd=cap_grid,
        stressed_cost_multiplier=stress_mult,
        ewc_nu=ewc_nu,
        enforce_min_trade_notional=True,
        label="H-0009 规程标准吃单（5 bps + 2 bps 半价差 + 平方根冲击）",
    )
    curve_clean = build_capacity_curve(
        execs_clean,
        proto_model,
        periods_per_year=ppy,
        capital_grid_usd=cap_grid,
        stressed_cost_multiplier=stress_mult,
        ewc_nu=ewc_nu,
        enforce_min_trade_notional=True,
        label="H-0009 规程标准吃单（过滤 <1% 同向微漂移碎单）",
    )
    curve_emp = build_capacity_curve(
        execs_clean,
        emp_model,
        periods_per_year=ppy,
        capital_grid_usd=cap_grid,
        stressed_cost_multiplier=stress_mult,
        ewc_nu=ewc_nu,
        enforce_min_trade_notional=True,
        label=f"H-0009 实测 Abdi-Ranaldo 半价差压力（中位数 {emp_spread_bps:.1f} bps，可执行腿）",
    )
    curve_maker = build_capacity_curve(
        execs_clean,
        maker_model,
        periods_per_year=ppy,
        capital_grid_usd=cap_grid,
        stressed_cost_multiplier=stress_mult,
        ewc_nu=ewc_nu,
        enforce_min_trade_notional=True,
        label="H-0009 挂单参考（2 bps，可执行腿，仅作参照不作裁决）",
    )

    # Precommitted-pool admission strictly per Decision 0030 & 0044 (zero forward data inspected).
    raw_allow = params["precommitted_allowlist"]
    allowlist: dict[str, tuple[str, str]] = {
        str(k): (str(v[0]), str(v[1])) for k, v in raw_allow.items()
    }
    bear_year = str(params["bear_year"])
    bear_sharpe = (sum_taker.get("sharpe_by_year") or {}).get(bear_year)
    exp_net_pos = (
        sum_taker["total_return"] is not None
        and float(sum_taker["total_return"]) > 0.0
        and sum_taker["sharpe_annual_hac"] is not None
        and float(sum_taker["sharpe_annual_hac"]) > 0.0
    )
    exp_stress_pos = (
        sum_taker_2x["total_return"] is not None
        and float(sum_taker_2x["total_return"]) > 0.0
        and any(p.stressed_cumulative_return > 0.0 for p in curve_proto.points)
    )
    exp_mech_ok = (
        bear_sharpe is not None
        and float(bear_sharpe) > 0.0
        and sum_carry["total_return"] is not None
        and float(sum_carry["total_return"]) > 0.0
        and sum_taker["total_return"] is not None
        and float(sum_taker["total_return"]) > 0.0
    )

    adm_spec = AdmissionSpec(
        hypothesis_id="H-0009",
        family="crypto.funding",
        role="return_driver",
        mode="precommitted_pool",
        periods_per_year=ppy,
        ewc_nu=ewc_nu,
        precommitted_decision_id="0030",
        frozen_trial_id="T-0006",
    )
    adm = evaluate_signal_admission(
        adm_spec,
        existing_family_roles={},
        precommitted_allowlist=allowlist,
        exploration_net_positive=exp_net_pos,
        exploration_stressed_cost_positive=exp_stress_pos,
        exploration_mechanism_consistent=exp_mech_ok,
    )

    verdict_label = (
        f"准入候选池（{adm.evidence_level}）"
        if adm.admitted
        else f"拒绝入池（{adm.evidence_level}）"
    )
    adm_dict = {
        "admitted": adm.admitted,
        "status": adm.status,
        "evidence_level": adm.evidence_level,
        "mode": adm.mode,
        "hypothesis_id": adm.hypothesis_id,
        "family": adm.family,
        "role": adm.role,
        "forward_data_inspected": adm.forward_data_inspected,
        "failed_checks": list(adm.failed_checks),
        "reasons": list(adm.reasons),
        "exploration_net_positive": exp_net_pos,
        "exploration_stressed_cost_positive": exp_stress_pos,
        "exploration_mechanism_consistent": exp_mech_ok,
    }

    metrics = {
        "hypothesis": "H-0009",
        "frozen_trial_id": "T-0006",
        "segment": "exploration",
        "periods": net_1x.height,
        "observed_median_half_spread_bps": rounded(emp_spread_bps),
        "leg_diagnostics": leg_diag,
        "t0006_replication_exploration": {
            "taker": sum_taker,
            "taker_2x": sum_taker_2x,
            "maker_reference": sum_maker,
            "gross_price_only": sum_price,
            "carry_only": sum_carry,
        },
        "admission": adm_dict,
        "capacity_curves": {
            "protocol_taker": curve_proto.to_dict(),
            "protocol_taker_clean_drift": curve_clean.to_dict(),
            "empirical_spread_taker": curve_emp.to_dict(),
            "maker_reference": curve_maker.to_dict(),
        },
    }

    def fmt_opt(rng: tuple[float, float] | None) -> str:
        return "无" if rng is None else f"${rng[0]:,.0f} – ${rng[1]:,.0f}"

    def fmt_usd(val: float | None) -> str:
        return "无" if val is None else f"${val:,.0f}"

    min_proto = fmt_usd(curve_proto.min_viable_capital_usd)
    opt_proto = fmt_opt(curve_proto.optimal_capital_range_usd)
    max_proto = fmt_usd(curve_proto.max_capacity_usd)
    min_clean = fmt_usd(curve_clean.min_viable_capital_usd)
    opt_clean = fmt_opt(curve_clean.optimal_capital_range_usd)

    sections = {
        SECTIONS[0]: (
            f"H-0009（T-0006 冻结每周中小永续资金费率套利）在 U1 探索集（{net_1x.height} 周）"
            f"完成预承诺池准入与首条真实数据容量曲线测算，结论：**{verdict_label}**，"
            f"全程零偷看确认集与前向数据（`forward_data_inspected = False`）。"
            f"规程标准吃单（5 bps + 2 bps 半价差 + 平方根冲击）峰值夏普 "
            f"{curve_proto.peak_sharpe_annual:.2f}，最小可行本金 {min_proto}，"
            f"最佳资金区间 {opt_proto}，最大容量上限 {max_proto}；"
            f"过滤 <1% 同向微漂移碎单后最小可行本金 {min_clean}，最佳资金区间 {opt_clean}。"
        ),
        SECTIONS[1]: (
            "假说卡 `registry/hypotheses/H-0009.toml` 与决策 0030："
            "中小永续合约资金费率排名变化慢，每周按过去 7 天平均费率做多最低 20%、"
            "做空最高 20%，市场中性收取资金费差并承受散户杠杆拥挤回落。"
        ),
        SECTIONS[2]: (
            f"仅通过时点接口读取 U1 探索集 `um-klines-1h` 与 `um-funding`"
            f"（{params['read_from']} 至 {params['read_until']}），"
            f"零触碰确认集、金库与 2026-12-01 起的前向段。"
            f"共生成 {int(leg_diag['total_legs'])} 条真实逐合约调仓腿，"
            f"中位单合约 30 日成交额 ${leg_diag['median_leg_adv_usd']:,.0f}，"
            f"实测持仓 Abdi-Ranaldo 半价差中位数 {emp_spread_bps:.1f} bps。"
        ),
        SECTIONS[3]: (
            "严格按决策 0030 冻结的 T-0006 参数复现每周组合与漂移换手，不改动任何参数；"
            "逐合约按滞后 30 日中位成交额与滞后 30 日日波动率构造 `PeriodExecution`，"
            "送入决策 0044 冻结的 `CryptoCostModel` 与 `build_capacity_curve`"
            "（门禁 D `ewc_nu=12`）。"
        ),
        SECTIONS[4]: (
            f"探索集 T-0006 复现（Abdi-Ranaldo 吃单）："
            f"年化 HAC 夏普 {sum_taker['sharpe_annual_hac']}，"
            f"2022 熊市夏普 {bear_sharpe}，"
            f"2 倍吃单总收益 {sum_taker_2x['total_return']}，"
            f"资金费分项总收益 {sum_carry['total_return']}，"
            f"价格分项总收益 {sum_price['total_return']}。"
        ),
        SECTIONS[5]: (
            f"按决策 0030 第 3 条与决策 0044 走冻结白名单 `precommitted_pool` 准入："
            f"假说 `H-0009`、决策 `0030`、试验 `T-0006` 三项精确匹配，探索集三项体检"
            f"（净收益={exp_net_pos}、2 倍压力={exp_stress_pos}、机制一致={exp_mech_ok}），"
            f"准入结论 `{adm.status}` / `{adm.evidence_level}`，零前向窥视。"
        ),
        SECTIONS[6]: (
            "### 1. 规程标准吃单容量曲线"
            "（冻结默认：5 bps + 2 bps + 平方根冲击，严格 $10 最小下单额）\n\n"
            f"{curve_proto.format_markdown()}\n\n"
            "### 2. 过滤 <1% 同向微漂移碎单后的规程吃单容量曲线\n\n"
            f"{curve_clean.format_markdown()}\n\n"
            f"### 3. 实测 Abdi-Ranaldo 半价差压力曲线（中位数 {emp_spread_bps:.1f} bps）\n\n"
            f"{curve_emp.format_markdown()}\n\n"
            "### 4. 挂单参考曲线（2 bps，仅作参照）\n\n"
            f"{curve_maker.format_markdown()}"
        ),
        SECTIONS[7]: (
            "全部容量曲线均已逐档并列计算 2 倍执行成本压力与 5% 日成交额参与率硬上限，"
            f"并额外提供实测中位半价差（{emp_spread_bps:.1f} bps）压力曲线，"
            f"以及挂单参考曲线（峰值夏普 {curve_maker.peak_sharpe_annual:.2f}）。"
        ),
        SECTIONS[8]: (
            "适用范围：Binance U 本位中小永续合约周度横截面资金费率套利。"
            "当前证据等级为 `E1_provisional_pool`（仅探索集 + 预承诺入池），"
            "须待整体统一模型完成前向追踪（自 2026-12-01 起）"
            "并通过单侧 Page CUSUM 与前向门槛后方可升档。"
        ),
    }

    return Outcome(metrics=metrics, sections=sections)


def run(pit: PointInTime, params: dict) -> Outcome:
    read_from = parse_utc(params["read_from"])
    read_until = parse_utc(params["read_until"])
    if read_until > EXPLORATION_END_LIMIT:
        raise ValueError("h0009_capacity_admission 严禁读取 U1 探索集（2024-01-31）之后的任何数据")
    klines = pit.table(KLINES, start=read_from, end=read_until, columns=COLUMNS)
    funding = pit.table(FUNDING, start=read_from, end=read_until)
    return evaluate(klines, funding, params)
