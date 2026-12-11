"""U2 $0 1962-2015 Stagflation & Rising-Rate Stock/Bond Stress Test (`T-0010`).

Strictly reads ONLY the U2 `exploration` segment (`knowable_time <= 2015-12-31T23:59:59Z`)
via `PointInTime` — NEVER reads 2016-2023 confirmation, 2024-2026-11 vault, or 2026-12+
forward data (Decision 0034, Decision 0055).

STRICT PROXY SEPARATION:
Every metric and report section is explicitly tagged `proxy_only_not_real_etf = True`.
Synthetic index proxies (Kenneth French 1926+ CRSP equities + Federal Reserve Board H.15
1962+ daily 10Y CMT yields) are NEVER mixed with live/real ETF results and include the
frozen 10 bps/yr proxy TER (`proxy_annual_expense_ratio = 0.0010`).

ZERO FREE PARAMETERS:
Uses the EXACT canonical Track S TSMOM sleeve parameters (`lookbacks=(21, 63, 252)`,
`ewma_vol_half_life=20`, `target_annual_vol=0.12`, `no_trade_band_abs=0.04`,
`rebalance_every_n_periods=21`) and Decision 0044 `UnifiedModelConfig` from `T-0009`
(`u2_proxy_stress`), extending the stock + 10Y bond unified test backward from 1993 to
1962-01-02 to confront the 1962-1981 secular rising-rate bond bear market, 1968-1982
stagflation, 1973-1974 oil shock, and 1979-1982 Volcker shock head-on.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import replace
from datetime import UTC, date, datetime

import polars as pl

from sqp.data.pit import PointInTime
from sqp.research.costs import (
    EtfCostModel,
    compare_etf_tax_regimes,
    compute_cagr_and_max_drawdown,
)
from sqp.research.engine import rounded
from sqp.research.model import (
    UnifiedModelConfig,
    combine_sleeves,
    hash_risk_free_series,
    tsmom_sleeve_returns,
)
from sqp.research.studies import SECTIONS, Outcome

U2_EXPLORATION_END_LIMIT = datetime(2015, 12, 31, 23, 59, 59, tzinfo=UTC)
DEFAULT_FF_FACTORS = "kenneth-french/ff-us-factors-daily"
DEFAULT_FED_H15 = "fed-h15/h15-cmt-daily"
DEFAULT_UST_CURVE = "us-treasury/ust-par-yield-curve"

REGIME_WINDOWS: tuple[tuple[str, date, date], ...] = (
    ("full_1962_2015", date(1962, 1, 2), date(2015, 12, 31)),
    ("secular_rising_rates_1962_1981", date(1962, 1, 2), date(1981, 9, 30)),
    ("stagflation_1968_1982", date(1968, 1, 1), date(1982, 12, 31)),
    ("oil_shock_1973_1974", date(1973, 1, 1), date(1974, 12, 31)),
    ("volcker_shock_1979_1982", date(1979, 1, 1), date(1982, 8, 31)),
    ("disinflation_bull_1982_1999", date(1982, 9, 1), date(1999, 12, 31)),
    ("dotcom_and_gfc_2000_2009", date(2000, 1, 1), date(2009, 6, 30)),
    ("qe_2010_2015", date(2010, 1, 1), date(2015, 12, 31)),
)


def parse_utc(text: str) -> datetime:
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def par_bond_duration_convexity(
    yield_annual: float, maturity_years: int = 10
) -> tuple[float, float]:
    """Exact semi-annual par-bond modified duration and convexity at `yield_annual`."""
    y = max(0.0005, float(yield_annual))
    n_periods = maturity_years * 2
    c = y / 2.0
    one_plus = 1.0 + c
    mod_dur = ((1.0 - one_plus ** (-n_periods)) / y) / one_plus
    conv_sum = 0.0
    for k in range(1, n_periods + 1):
        cf = c if k < n_periods else (1.0 + c)
        conv_sum += (k * (k + 1) / 4.0) * cf / (one_plus**k)
    convexity = conv_sum / (one_plus * one_plus)
    return mod_dur, convexity


def synthetic_10y_treasury_returns(
    dates: list[date],
    yield_by_date: dict[date, float],
) -> list[float]:
    """Strictly causal synthetic constant-maturity 10Y Treasury total return proxy.

    Uses only lagged yield `y_{t-1}` for carry, duration, and convexity; on equity trading
    days when the bond market was closed, forward-fills `y_{t-1}` so `delta_y = 0` (carry only).
    When an observation strictly earlier than `dates[0]` exists, day 0 uses that prior yield
    so sub-window slices (e.g. 1982+, 1993+) have zero day-0 lookahead.
    """
    if not dates:
        raise ValueError("dates 不能为空")
    avail_dates = sorted(yield_by_date)
    if not avail_dates:
        raise ValueError("缺少 10 Yr 恒定期限美债收益率数据")

    prior_d: date | None = None
    for d in avail_dates:
        if d < dates[0]:
            prior_d = d
        else:
            break

    out: list[float] = []
    if prior_d is not None:
        prev_y = yield_by_date[prior_d]
        prev_d = prior_d
        for d in dates:
            cur_y = yield_by_date.get(d, prev_y)
            dt_days = max(1, (d - prev_d).days)
            dy = cur_y - prev_y
            mod_dur, conv = par_bond_duration_convexity(prev_y, maturity_years=10)
            ret = prev_y * (dt_days / 365.0) - mod_dur * dy + 0.5 * conv * dy * dy
            out.append(max(-0.95, min(0.95, ret)))
            prev_y = cur_y
            prev_d = d
        return out

    if dates[0] not in yield_by_date:
        raise ValueError(f"10 Yr 收益率在 {dates[0].isoformat()} 及之前无观测")
    prev_y = yield_by_date[dates[0]]
    prev_d = dates[0]
    for idx, d in enumerate(dates):
        cur_y = yield_by_date.get(d, prev_y)
        if idx == 0:
            ret = prev_y / 365.0
        else:
            dt_days = max(1, (d - prev_d).days)
            dy = cur_y - prev_y
            mod_dur, conv = par_bond_duration_convexity(prev_y, maturity_years=10)
            ret = prev_y * (dt_days / 365.0) - mod_dur * dy + 0.5 * conv * dy * dy
            ret = max(-0.95, min(0.95, ret))
        out.append(ret)
        prev_y = cur_y
        prev_d = d
    return out


def lagged_cmt_rf_returns(
    dates: list[date],
    yield_3m_by_date: dict[date, float],
) -> list[float]:
    """Strictly causal daily risk-free return from lagged 3M CMT (`y_{t-1} * dt / 365`)."""
    avail = sorted(yield_3m_by_date)
    if not avail:
        raise ValueError("缺少 3 Mo 恒定期限收益率数据")
    prior_d: date | None = None
    for d in avail:
        if d < dates[0]:
            prior_d = d
        else:
            break
    if prior_d is not None:
        prev_y = yield_3m_by_date[prior_d]
        prev_d = prior_d
        out: list[float] = []
        for d in dates:
            dt_days = max(1, (d - prev_d).days)
            out.append(max(0.0, prev_y) * (dt_days / 365.0))
            if d in yield_3m_by_date:
                prev_y = yield_3m_by_date[d]
            prev_d = d
        return out

    if dates[0] not in yield_3m_by_date:
        raise ValueError(f"3 Mo 收益率在 {dates[0].isoformat()} 及之前无观测")
    prev_y = yield_3m_by_date[dates[0]]
    prev_d = dates[0]
    out = []
    for idx, d in enumerate(dates):
        if idx == 0:
            rf = max(0.0, prev_y) / 365.0
        else:
            dt_days = max(1, (d - prev_d).days)
            rf = max(0.0, prev_y) * (dt_days / 365.0)
        out.append(rf)
        if d in yield_3m_by_date:
            prev_y = yield_3m_by_date[d]
        prev_d = d
    return out


def extract_wide_series(df: pl.DataFrame, series_names: list[str]) -> dict[date, dict[str, float]]:
    if df.is_empty():
        return {}
    filtered = df.filter(pl.col("series").is_in(series_names)).sort("date", "series")
    out: dict[date, dict[str, float]] = {}
    for row in filtered.iter_rows(named=True):
        d = row["date"]
        val = float(row["value"])
        if math.isfinite(val):
            out.setdefault(d, {})[str(row["series"])] = val
    return out


def slice_metrics(
    dates: list[date],
    total_returns: list[float],
    excess_returns: list[float],
    start_d: date,
    end_d: date,
    *,
    ppy: float = 252.0,
) -> dict[str, float | int | None]:
    tot_s: list[float] = []
    exc_s: list[float] = []
    for d, tr, er in zip(dates, total_returns, excess_returns, strict=True):
        if start_d <= d <= end_d:
            tot_s.append(tr)
            exc_s.append(er)
    n = len(tot_s)
    if n < 20:
        return {
            "periods": n,
            "cagr": None,
            "annual_vol": None,
            "max_drawdown": None,
            "sharpe_annual": None,
        }
    cagr, mdd, ann_vol = compute_cagr_and_max_drawdown(tot_s, periods_per_year=ppy)
    mean_ex = sum(exc_s) / n
    var_ex = sum((x - mean_ex) ** 2 for x in exc_s) / (n - 1)
    sd_ex = math.sqrt(max(0.0, var_ex))
    sr = (mean_ex / sd_ex) * math.sqrt(ppy) if sd_ex > 1e-12 else 0.0
    return {
        "periods": n,
        "cagr": rounded(cagr),
        "annual_vol": rounded(ann_vol),
        "max_drawdown": rounded(mdd),
        "sharpe_annual": rounded(sr),
    }


def overlap_yield_check(
    fed_10y: dict[date, float],
    ust_10y: dict[date, float],
) -> dict[str, float | int | str | None]:
    """Cross-check Fed H.15 10 Yr vs U.S. Treasury 10 Yr over their common dates."""
    common = sorted(set(fed_10y) & set(ust_10y))
    n = len(common)
    if n < 2:
        return {
            "overlap_days": n,
            "start_date": common[0].isoformat() if common else None,
            "end_date": common[-1].isoformat() if common else None,
            "mean_diff_bps": None,
            "median_abs_diff_bps": None,
            "p95_abs_diff_bps": None,
            "max_abs_diff_bps": None,
            "correlation": None,
        }
    xs = [fed_10y[d] for d in common]
    ys = [ust_10y[d] for d in common]
    diffs_bps = [(a - b) * 10_000.0 for a, b in zip(xs, ys, strict=True)]
    abs_sorted = sorted(abs(v) for v in diffs_bps)
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((a - mx) ** 2 for a in xs)
    syy = sum((b - my) ** 2 for b in ys)
    sxy = sum((a - mx) * (b - my) for a, b in zip(xs, ys, strict=True))
    corr = (sxy / math.sqrt(sxx * syy)) if (sxx > 0 and syy > 0) else None
    p95_idx = min(n - 1, int(0.95 * (n - 1)))
    return {
        "overlap_days": n,
        "start_date": common[0].isoformat(),
        "end_date": common[-1].isoformat(),
        "mean_diff_bps": rounded(sum(diffs_bps) / n),
        "median_abs_diff_bps": rounded(statistics.median(abs_sorted)),
        "p95_abs_diff_bps": rounded(abs_sorted[p95_idx]),
        "max_abs_diff_bps": rounded(abs_sorted[-1]),
        "correlation": rounded(corr),
    }


def _avg_invested_weights(
    dates: list[date],
    eq_w: tuple[float, ...],
    bond_w: tuple[float, ...],
    start_d: date,
    end_d: date,
) -> dict[str, float | int | None]:
    eq_s = [w for d, w in zip(dates, eq_w, strict=True) if start_d <= d <= end_d]
    bd_s = [w for d, w in zip(dates, bond_w, strict=True) if start_d <= d <= end_d]
    if not eq_s:
        return {"periods": 0, "avg_equity_weight": None, "avg_bond_weight": None}
    return {
        "periods": len(eq_s),
        "avg_equity_weight": rounded(sum(eq_s) / len(eq_s)),
        "avg_bond_weight": rounded(sum(bd_s) / len(bd_s)),
    }


def _run_unified_stock_bond(
    dates: list[date],
    eq_total: list[float],
    bond_total: list[float],
    rf_series: list[float],
    *,
    ewc_nu: int,
    one_way_cost: float,
    stress_mult: float,
) -> tuple[object, object, object, str]:
    rf_sha = hash_risk_free_series(dates, rf_series)
    rf_map = dict(zip(dates, rf_series, strict=True))

    ts_eq = tsmom_sleeve_returns(
        dates,
        eq_total,
        risk_free_returns=rf_series,
        lookbacks_periods=(21, 63, 252),
        periods_per_year=252.0,
        ewma_vol_half_life=20.0,
        min_vol_periods=20,
        target_annual_vol=0.12,
        no_trade_band_abs=0.04,
        rebalance_every_n_periods=21,
    )
    ts_10y = tsmom_sleeve_returns(
        dates,
        bond_total,
        risk_free_returns=rf_series,
        lookbacks_periods=(21, 63, 252),
        periods_per_year=252.0,
        ewma_vol_half_life=20.0,
        min_vol_periods=20,
        target_annual_vol=0.12,
        no_trade_band_abs=0.04,
        rebalance_every_n_periods=21,
    )
    if ts_eq.risk_free_sha256 != rf_sha or ts_10y.risk_free_sha256 != rf_sha:
        raise ValueError("TSMOM 槽位无风险利率指纹不一致")

    sleeve_eq = ts_eq.to_sleeve_series(
        sleeve_id="us_equity_proxy_tsmom",
        risk_budget=1.0,
        adv_usd=10_000_000_000.0,
        share_price_usd=200.0,
        dividend_yield_annual=0.018,
    )
    sleeve_10y = ts_10y.to_sleeve_series(
        sleeve_id="fed_h15_10y_proxy_tsmom",
        risk_budget=1.0,
        adv_usd=1_000_000_000.0,
        share_price_usd=100.0,
        dividend_yield_annual=0.035,
    )
    cfg = UnifiedModelConfig(
        periods_per_year=252.0,
        ewma_vol_half_life=20.0,
        min_vol_periods=20,
        target_annual_vol=0.12,
        max_gross_leverage=1.0,
        max_single_sleeve_weight=0.50,
        no_trade_band_abs=0.04,
        small_capital_threshold_usd=3_000.0,
        small_capital_max_positions=5,
        idle_cash_model="ibkr_cash",
        ewc_nu=ewc_nu,
    )
    res = combine_sleeves(
        [sleeve_eq, sleeve_10y],
        config=cfg,
        capital_usd=10_000.0,
        risk_free_returns=rf_map,
        one_way_cost_rate=one_way_cost,
        stressed_cost_multiplier=stress_mult,
    )
    if res.run_settings is None or res.run_settings.risk_free_sha256 != rf_sha:
        raise ValueError("统一模型 run_settings.risk_free_sha256 与预期无风险利率指纹不一致")
    return res, ts_eq, ts_10y, rf_sha


def evaluate(
    ff_factors: pl.DataFrame,
    fed_h15: pl.DataFrame,
    ust_curve: pl.DataFrame,
    rf_1993_info: dict[str, object] | None,
    dates_1993: list[date],
    params: dict,
) -> Outcome:
    if ff_factors.is_empty():
        raise ValueError("缺少 Kenneth French ff-us-factors-daily 探索集数据")
    if fed_h15.is_empty():
        raise ValueError("缺少美联储 H.15 h15-cmt-daily 探索集数据")

    ff_map = extract_wide_series(ff_factors, ["Mkt-RF", "RF"])
    fed_map = extract_wide_series(fed_h15, ["10 Yr", "3 Mo"])
    fed_10y = {d: v["10 Yr"] for d, v in fed_map.items() if "10 Yr" in v}
    fed_3m = {d: v["3 Mo"] for d, v in fed_map.items() if "3 Mo" in v}
    if not fed_10y:
        raise ValueError("美联储 H.15 中缺少 10 Yr 序列")

    ust_map = extract_wide_series(ust_curve, ["10 Yr"])
    ust_10y = {d: v["10 Yr"] for d, v in ust_map.items() if "10 Yr" in v}
    overlap_stats = overlap_yield_check(fed_10y, ust_10y)

    start_d = date.fromisoformat(str(params.get("start_date", "1962-01-02")))
    first_h15_d = min(fed_10y)
    last_h15_d = max(fed_10y)
    eff_start = max(start_d, first_h15_d)
    dates = sorted(
        d
        for d, vals in ff_map.items()
        if eff_start <= d <= last_h15_d and "Mkt-RF" in vals and "RF" in vals
    )
    if len(dates) < 500:
        raise ValueError(f"1962–2015 共同有效交易日不足 500 天（实际 {len(dates)} 天）")

    eq_total = [ff_map[d]["Mkt-RF"] + ff_map[d]["RF"] for d in dates]
    eq_excess = [ff_map[d]["Mkt-RF"] for d in dates]
    rf_ff = [ff_map[d]["RF"] for d in dates]
    bond_total = synthetic_10y_treasury_returns(dates, fed_10y)
    bond_excess = [b - r for b, r in zip(bond_total, rf_ff, strict=True)]
    bh6040_total = [0.6 * e + 0.4 * b for e, b in zip(eq_total, bond_total, strict=True)]
    bh6040_excess = [t - r for t, r in zip(bh6040_total, rf_ff, strict=True)]

    ewc_nu = int(params.get("ewc_nu", 12))
    one_way_cost = float(params.get("unified_one_way_cost_rate", 0.0005))
    stress_mult = float(params.get("stressed_cost_multiplier", 2.0))

    res_full, ts_eq_full, ts_10y_full, full_rf_sha = _run_unified_stock_bond(
        dates,
        eq_total,
        bond_total,
        rf_ff,
        ewc_nu=ewc_nu,
        one_way_cost=one_way_cost,
        stress_mult=stress_mult,
    )
    assert res_full.evaluation is not None
    assert res_full.skill_total_returns is not None
    assert res_full.skill_excess_returns is not None
    assert ts_eq_full.total_returns_idle_at_rf is not None
    assert ts_10y_full.total_returns_idle_at_rf is not None
    uni_tot = list(res_full.skill_total_returns)
    uni_exc = list(res_full.skill_excess_returns)
    eq_ts_tot = list(ts_eq_full.total_returns_idle_at_rf)
    eq_ts_exc = list(ts_eq_full.risky_excess_returns)
    bd_ts_tot = list(ts_10y_full.total_returns_idle_at_rf)
    bd_ts_exc = list(ts_10y_full.risky_excess_returns)

    regime_matrix: dict[str, dict[str, object]] = {}
    for label, r_start, r_end in REGIME_WINDOWS:
        regime_matrix[label] = {
            "tsmom_stock_bond_unified": slice_metrics(dates, uni_tot, uni_exc, r_start, r_end),
            "tsmom_equity_sleeve": slice_metrics(dates, eq_ts_tot, eq_ts_exc, r_start, r_end),
            "tsmom_10y_bond_sleeve": slice_metrics(dates, bd_ts_tot, bd_ts_exc, r_start, r_end),
            "buy_and_hold_60_40": slice_metrics(dates, bh6040_total, bh6040_excess, r_start, r_end),
            "buy_and_hold_equity": slice_metrics(dates, eq_total, eq_excess, r_start, r_end),
            "buy_and_hold_10y_bond": slice_metrics(dates, bond_total, bond_excess, r_start, r_end),
            "tsmom_sleeve_weights": _avg_invested_weights(
                dates, ts_eq_full.weights, ts_10y_full.weights, r_start, r_end
            ),
        }

    # --- RF Cross-Check 1: 1982-2015 with Fed H.15 3 Mo CMT vs Kenneth French RF ---
    rf_crosscheck_1982: dict[str, object] | None = None
    if fed_3m:
        start_82 = max(date(1982, 1, 4), min(fed_3m))
        dates_82 = [d for d in dates if d >= start_82]
        if len(dates_82) >= 252:
            eq_82 = [ff_map[d]["Mkt-RF"] + ff_map[d]["RF"] for d in dates_82]
            bd_82 = synthetic_10y_treasury_returns(dates_82, fed_10y)
            rf_h15_82 = lagged_cmt_rf_returns(dates_82, fed_3m)
            rf_ff_82 = [ff_map[d]["RF"] for d in dates_82]
            res_82_h15, _, _, sha_82_h15 = _run_unified_stock_bond(
                dates_82,
                eq_82,
                bd_82,
                rf_h15_82,
                ewc_nu=ewc_nu,
                one_way_cost=one_way_cost,
                stress_mult=stress_mult,
            )
            res_82_ff, _, _, sha_82_ff = _run_unified_stock_bond(
                dates_82,
                eq_82,
                bd_82,
                rf_ff_82,
                ewc_nu=ewc_nu,
                one_way_cost=one_way_cost,
                stress_mult=stress_mult,
            )
            assert res_82_h15.evaluation is not None and res_82_ff.evaluation is not None
            rf_crosscheck_1982 = {
                "date_range": [dates_82[0].isoformat(), dates_82[-1].isoformat()],
                "periods": len(dates_82),
                "fed_h15_3m_cmt_rf_sha256": sha_82_h15,
                "fed_h15_3m_cmt_sharpe_annual": rounded(res_82_h15.evaluation.sharpe_annual),
                "fed_h15_3m_cmt_t_stat_hac": rounded(res_82_h15.evaluation.t_stat_hac),
                "kenneth_french_rf_sha256": sha_82_ff,
                "kenneth_french_rf_sharpe_annual": rounded(res_82_ff.evaluation.sharpe_annual),
                "kenneth_french_rf_t_stat_hac": rounded(res_82_ff.evaluation.t_stat_hac),
            }

    # --- RF Cross-Check 2: 1993-2015 with official frozen US Treasury 3M CMT via pit ---
    rf_crosscheck_1993: dict[str, object] | None = None
    if rf_1993_info is not None and len(dates_1993) >= 252:
        cmt_rf_93 = [float(x) for x in rf_1993_info["returns"]]
        eq_93 = [ff_map[d]["Mkt-RF"] + ff_map[d]["RF"] for d in dates_1993]
        bd_93 = synthetic_10y_treasury_returns(dates_1993, fed_10y)
        res_93, _, _, sha_93 = _run_unified_stock_bond(
            dates_1993,
            eq_93,
            bd_93,
            cmt_rf_93,
            ewc_nu=ewc_nu,
            one_way_cost=one_way_cost,
            stress_mult=stress_mult,
        )
        assert res_93.evaluation is not None
        expected_rf93_sha = str(rf_1993_info["risk_free_sha256"])
        if sha_93 != expected_rf93_sha:
            raise ValueError("1993–2015 官方 3M CMT 无风险利率指纹不一致")
        rf_crosscheck_1993 = {
            "date_range": [dates_1993[0].isoformat(), dates_1993[-1].isoformat()],
            "periods": len(dates_1993),
            "risk_free_series_id": str(rf_1993_info["series_id"]),
            "risk_free_sha256": expected_rf93_sha,
            "rf_inputs_sha256": str(rf_1993_info["rf_inputs_sha256"]),
            "sharpe_annual": rounded(res_93.evaluation.sharpe_annual),
            "t_stat_hac": rounded(res_93.evaluation.t_stat_hac),
        }

    # --- Full 54-Year Tax x Idle-Cash x 1x/2x Cost Capacity Suites ---
    cap_grid = tuple(float(c) for c in params["capital_grid_usd"])
    tax_rates = tuple(float(r) for r in params["tax_rates"])
    proxy_ter = float(params.get("proxy_annual_expense_ratio", 0.0010))
    base_div_yield = float(params.get("base_dividend_yield_annual", 0.025))
    high_div_yield = float(params.get("stagflation_dividend_yield_annual", 0.060))

    base_etf_model = EtfCostModel.ibkr_pro_tiered(
        annual_expense_ratio=proxy_ter,
        dividend_yield_annual=base_div_yield,
    )
    high_yield_etf_model = EtfCostModel.ibkr_pro_tiered(
        annual_expense_ratio=proxy_ter,
        dividend_yield_annual=high_div_yield,
    )
    # PeriodExecution carries per-sleeve dividend_yield_annual which overrides EtfCostModel;
    # explicitly apply the two stress yields on copies so both regimes are genuinely evaluated.
    base_executions = tuple(
        replace(ex, dividend_yield_annual=base_div_yield) for ex in res_full.executions
    )
    high_yield_executions = tuple(
        replace(ex, dividend_yield_annual=high_div_yield) for ex in res_full.executions
    )
    suites_base = compare_etf_tax_regimes(
        base_executions,
        base_etf_model,
        periods_per_year=252.0,
        tax_rates=tax_rates,
        capital_grid_usd=cap_grid,
        stressed_cost_multiplier=stress_mult,
        ewc_nu=ewc_nu,
        label="U2 代理·1962–2015 股债双槽统一模型（常规分红率 2.5%）",
    )
    suites_high_yield = compare_etf_tax_regimes(
        high_yield_executions,
        high_yield_etf_model,
        periods_per_year=252.0,
        tax_rates=tax_rates,
        capital_grid_usd=cap_grid,
        stressed_cost_multiplier=stress_mult,
        ewc_nu=ewc_nu,
        label="U2 代理·1962–2015 股债双槽高息税负压力（保守 6.0% 派息上限）",
    )

    tax0_base = suites_base.get("tax_0pct")
    tax30_base = suites_base.get("tax_30pct")
    tax30_hi = suites_high_yield.get("tax_30pct")

    metrics = {
        "proxy_only_not_real_etf": True,
        "segment": "exploration",
        "full_date_range": [dates[0].isoformat(), dates[-1].isoformat()],
        "full_periods": len(dates),
        "full_rf_source": "kenneth_french_1m_tbill_rf_proxy",
        "full_rf_sha256": full_rf_sha,
        "proxy_annual_expense_ratio": proxy_ter,
        "base_dividend_yield_annual": base_div_yield,
        "stagflation_dividend_yield_annual": high_div_yield,
        "fed_h15_vs_ust_10y_overlap": overlap_stats,
        "full_1962_2015_skill_evaluation": {
            "sharpe_annual": rounded(res_full.evaluation.sharpe_annual),
            "t_stat_hac": rounded(res_full.evaluation.t_stat_hac),
            "bartlett_lrr": rounded(res_full.evaluation.bartlett_long_run_ratio),
            "ewc_lrr": rounded(res_full.evaluation.ewc_long_run_ratio),
        },
        "regime_matrix": regime_matrix,
        "rf_crosscheck_1982_2015": rf_crosscheck_1982,
        "rf_crosscheck_1993_2015_official_cmt": rf_crosscheck_1993,
        "capacity_suites_1962_2015": {
            "base_yield_2_5pct": {k: v.to_dict() for k, v in suites_base.items()},
            "high_yield_stress_6_0pct": {k: v.to_dict() for k, v in suites_high_yield.items()},
        },
    }

    def _fmt_usd(val: float | None) -> str:
        return "无" if val is None else f"${val:,.0f}"

    def _fmt_pct(val: float | None) -> str:
        return "无" if val is None else f"{val * 100:.2f}%"

    stag = regime_matrix["stagflation_1968_1982"]
    stag_uni = stag["tsmom_stock_bond_unified"]
    stag_6040 = stag["buy_and_hold_60_40"]
    stag_bd = stag["buy_and_hold_10y_bond"]
    stag_w = stag["tsmom_sleeve_weights"]
    rise = regime_matrix["secular_rising_rates_1962_1981"]
    rise_bd_ts = rise["tsmom_10y_bond_sleeve"]
    rise_bd_bh = rise["buy_and_hold_10y_bond"]
    rise_w = rise["tsmom_sleeve_weights"]
    volk = regime_matrix["volcker_shock_1979_1982"]
    volk_uni = volk["tsmom_stock_bond_unified"]
    volk_6040 = volk["buy_and_hold_60_40"]
    full_r = regime_matrix["full_1962_2015"]
    full_uni = full_r["tsmom_stock_bond_unified"]
    full_6040 = full_r["buy_and_hold_60_40"]

    cons_0 = _fmt_usd(tax0_base.conservative_min_viable_capital_usd) if tax0_base else "无"
    cons_30 = _fmt_usd(tax30_base.conservative_min_viable_capital_usd) if tax30_base else "无"
    cons_30_hi = _fmt_usd(tax30_hi.conservative_min_viable_capital_usd) if tax30_hi else "无"

    cap_md_blocks: list[str] = []
    for suite in (tax0_base, tax30_base, tax30_hi):
        if suite is not None:
            cap_md_blocks.append(suite.format_markdown())

    sections = {
        SECTIONS[0]: (
            "【严格代理口径·非真实 ETF】U2 `$0` 美联储 H.15（1962–2015，共 54 年）"
            "高通胀滞胀与股债双杀压测完成，全程零触碰 2016–2023 确认段与 2024+ 金库段。"
            f"全段（{dates[0]} 至 {dates[-1]}）零自由参数股债双槽统一模型固定统计夏普 "
            f"{res_full.evaluation.sharpe_annual:.2f}（门禁 D `t_hac = "
            f"{res_full.evaluation.t_stat_hac:.2f}`），全段 CAGR {_fmt_pct(full_uni['cagr'])}、"
            f"最大回撤 {_fmt_pct(full_uni['max_drawdown'])}（对比 60/40 买入持有 CAGR "
            f"{_fmt_pct(full_6040['cagr'])}、最大回撤 {_fmt_pct(full_6040['max_drawdown'])}）。"
            f"1968–1982 滞胀期统一模型夏普 {stag_uni['sharpe_annual']}、最大回撤 "
            f"{_fmt_pct(stag_uni['max_drawdown'])}（对比 60/40 夏普 {stag_6040['sharpe_annual']}、"
            f"最大回撤 {_fmt_pct(stag_6040['max_drawdown'])}，10 年美债买入持有最大回撤 "
            f"{_fmt_pct(stag_bd['max_drawdown'])}）。"
            f"54 年扣费扣税后最小可行本金：0% 税 {cons_0}、30% 税（常规 2.5% 派息）{cons_30}、"
            f"30% 税（高息 6.0% 压测上限）{cons_30_hi}。"
        ),
        SECTIONS[1]: (
            "承接草稿假说卡 `registry/hypotheses/H-0011.toml`"
            "（Track S 零自由参数规范趋势与波动率目标）。"
            "`T-0009` 仅覆盖 1993–2015（23 年利率单边下行牛市），本试验用公有领域美联储 DDP H.15 "
            "将美债 10 年恒定期限收益前推至 1962-01-02，直接检验该机制在 20 年利率单边上行"
            "（1962–1981）与 1968–1982 滞胀/1979–1982 沃尔克加息股债双杀中是否真正能通过"
            "机械空仓/减仓保护本金。"
        ),
        SECTIONS[2]: (
            f"严格只读 U2 探索段（`knowable_time <= {params['end']}`）："
            f"Kenneth French 日频美股因子（`{DEFAULT_FF_FACTORS}`）、"
            f"美联储理事会公有领域 DDP H.15（`{DEFAULT_FED_H15}`，T+1 营业日保守滞后）"
            f"与美国财政部名义曲线（`{DEFAULT_UST_CURVE}`，1990–2015 重叠校验）。"
            f"1990–2015 重叠 {overlap_stats['overlap_days']} 个交易日 10 Yr 核对："
            f"中位绝对偏差 {overlap_stats['median_abs_diff_bps']} bps，"
            f"最大绝对偏差 {overlap_stats['max_abs_diff_bps']} bps，"
            f"相关系数 {overlap_stats['correlation']}。"
            "1962–2015 全段无风险利率显式采用 Kenneth French 1M 国库券代理"
            f"（指纹 `{full_rf_sha}`），"
            "并附 1982–2015 美联储 H.15 3M CMT 与 1993–2015 官方冻结财政部 3M CMT 交叉核对。"
        ),
        SECTIONS[3]: (
            "零自由参数逐字沿用 `T-0009` Track S 规范趋势构件（21/63/252 日、"
            "20 日 EWMA 12% 目标波、4% 不交易区间、21 日再平衡）与决策 0044 统一模型"
            "（单槽上限 50%、杠杆上限 1.0）。"
            "10 年美债日收益由严格滞后 `y_{t-1}` 的平价久期与凸性公式合成，零前视；"
            "所有体制均与 60/40 买入持有、纯美股、纯 10 年美债三组基准同口径对比。"
        ),
        SECTIONS[4]: (
            f"1962–1981 利率单边上行期（20 年债熊）：10 年美债趋势单槽平均持仓 "
            f"{rise_w['avg_bond_weight']}、CAGR {_fmt_pct(rise_bd_ts['cagr'])}、"
            f"最大回撤 {_fmt_pct(rise_bd_ts['max_drawdown'])}（对比 10 年美债买入持有 "
            f"CAGR {_fmt_pct(rise_bd_bh['cagr'])}、"
            f"最大回撤 {_fmt_pct(rise_bd_bh['max_drawdown'])}）。"
            f"1968–1982 滞胀期：统一模型平均持仓权重（股票 {stag_w['avg_equity_weight']}、"
            f"美债 {stag_w['avg_bond_weight']}），CAGR {_fmt_pct(stag_uni['cagr'])}、"
            f"夏普 {stag_uni['sharpe_annual']}、最大回撤 {_fmt_pct(stag_uni['max_drawdown'])}；"
            f"对比 60/40 买入持有 CAGR {_fmt_pct(stag_6040['cagr'])}、"
            f"夏普 {stag_6040['sharpe_annual']}、最大回撤 {_fmt_pct(stag_6040['max_drawdown'])}。"
            f"1979–1982 沃尔克加息期：统一模型夏普 {volk_uni['sharpe_annual']}、"
            f"最大回撤 {_fmt_pct(volk_uni['max_drawdown'])}（对比 60/40 夏普 "
            f"{volk_6040['sharpe_annual']}、最大回撤 {_fmt_pct(volk_6040['max_drawdown'])}）。"
        ),
        SECTIONS[5]: (
            "不适用：本试验为 1962–2015 探索段长历史机制压测，不新增信号槽位、不执行准入裁决。"
        ),
        SECTIONS[6]: "\n\n---\n\n".join(cap_md_blocks),
        SECTIONS[7]: (
            "无风险利率稳健性交叉核对："
            + (
                "1982–2015 美联储 H.15 3M CMT 夏普 "
                f"{rf_crosscheck_1982['fed_h15_3m_cmt_sharpe_annual']}"
                f"（vs KF RF 夏普 {rf_crosscheck_1982['kenneth_french_rf_sharpe_annual']}）；"
                if rf_crosscheck_1982
                else "1982–2015 样本不足跳过；"
            )
            + (
                "1993–2015 官方冻结财政部 3M CMT"
                f"（`{rf_crosscheck_1993['risk_free_sha256'][:12]}`）"
                f"夏普 {rf_crosscheck_1993['sharpe_annual']}、"
                f"`t_hac = {rf_crosscheck_1993['t_stat_hac']}`。"
                if rf_crosscheck_1993
                else "1993–2015 样本不足跳过。"
            )
            + "同时并列常规 2.5% 派息与滞胀高息 6.0% 派息上限两档 30% 预扣税压力测试"
            "（注：美国国债 ETF 合格利息收入 QII 在美国税法下可能免扣，故 30% 税率属保守上限）。"
        ),
        SECTIONS[8]: (
            "本报告全部数字均属 U2 探索段合成代理压测（`proxy_only_not_real_etf = True`），"
            "严禁与真实可交易 ETF 混算，亦不构成 E2 确认结论；"
            "仅用于评估 Track S 股债趋势在 1968–1982 高通胀股债双杀体制下是否稳健，"
            "以辅助后续数据与实盘规划。"
        ),
    }

    return Outcome(metrics=metrics, sections=sections)


def run(pit: PointInTime, params: dict) -> Outcome:
    end_dt = parse_utc(params["end"])
    if end_dt > U2_EXPLORATION_END_LIMIT:
        raise ValueError(
            "u2_stagflation_stress 严禁读取 U2 探索段（2015-12-31）之后的任何确认/金库/前向数据"
        )
    ff_ds = str(params.get("ff_factors_dataset", DEFAULT_FF_FACTORS))
    h15_ds = str(params.get("fed_h15_dataset", DEFAULT_FED_H15))
    ust_ds = str(params.get("ust_dataset", DEFAULT_UST_CURVE))
    u2_1993_start = date.fromisoformat(str(params.get("u2_1993_start", "1993-01-29")))

    ff_factors = pit.table(ff_ds, end=end_dt)
    fed_h15 = pit.table(h15_ds, end=end_dt)
    ust_read_start = datetime(1990, 1, 1, tzinfo=UTC)
    ust_curve = pit.table(ust_ds, start=ust_read_start, end=end_dt)

    ff_map = extract_wide_series(ff_factors, ["Mkt-RF", "RF"])
    fed_map = extract_wide_series(fed_h15, ["10 Yr"])
    last_h15_d = max(fed_map) if fed_map else date(1962, 1, 1)
    dates_1993 = sorted(
        d
        for d, vals in ff_map.items()
        if u2_1993_start <= d <= last_h15_d and "Mkt-RF" in vals and "RF" in vals
    )
    rf_1993_info: dict[str, object] | None = None
    if len(dates_1993) >= 252 and not ust_curve.is_empty():
        rf_1993_info = pit.risk_free_returns(
            dates_1993, frequency="daily", segment_start=u2_1993_start
        )

    return evaluate(ff_factors, fed_h15, ust_curve, rf_1993_info, dates_1993, params)
