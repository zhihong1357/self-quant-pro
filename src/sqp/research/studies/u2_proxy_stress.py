"""G4 Step 2 Task B: U2 $0 zero-cost century & 1993-2015 exploration proxy stress test.

Strictly reads ONLY the U2 `exploration` segment (`knowable_time <= 2015-12-31T23:59:59Z`)
via `PointInTime` — NEVER reads 2016-2023 confirmation, 2024-2026-11 vault, or 2026-12+
forward data (Decision 0034).

STRICT PROXY SEPARATION:
Every metric and report section is explicitly tagged `proxy_only_not_real_etf = True`.
Synthetic index proxies (Kenneth French 1926+ CRSP equities + U.S. Treasury 1990+ par yield
curve) are NEVER mixed with live/real ETF results and include the frozen 10 bps/yr proxy TER
(`config/protocol.toml [costs.u2_ibkr_etf] proxy_annual_expense_ratio = 0.0010`).

Model B Round-22 §3 compliance:
- For the 1993-2015 U2 exploration window, risk-free returns are fetched exclusively via
  `pit.risk_free_returns(...)` (which invokes the exact runner `calendar.compute_risk_free_returns`
  over checksum-verified `us-treasury/ust-par-yield-curve` 3M CMT).
- Records `risk_free_sha256`, `rf_inputs_sha256`, and `run_settings.risk_free_sha256` directly
  in `Outcome.metrics`, and passes `expected_risk_free_sha256` into `evaluate_signal_admission`.
"""

from __future__ import annotations

import math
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
    AdmissionSpec,
    SleeveSeries,
    UnifiedModelConfig,
    combine_sleeves,
    evaluate_signal_admission,
    hash_risk_free_series,
    tsmom_sleeve_returns,
)
from sqp.research.studies import SECTIONS, Outcome

U2_EXPLORATION_END_LIMIT = datetime(2015, 12, 31, 23, 59, 59, tzinfo=UTC)
DEFAULT_FF_FACTORS = "kenneth-french/ff-us-factors-daily"
DEFAULT_FF_IND49 = "kenneth-french/ff-us-49-industries-daily"
DEFAULT_UST_CURVE = "us-treasury/ust-par-yield-curve"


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

    Uses only lagged yield `y_{t-1}` for carry, duration, and convexity; on NYSE equity days
    when the U.S. bond market was closed, forward-fills `y_{t-1}` so `delta_y = 0` (carry only).
    """
    if not dates:
        raise ValueError("dates 不能为空")
    avail_dates = sorted(yield_by_date)
    if not avail_dates:
        raise ValueError("缺少美国财政部 10 Yr 收益率数据")

    # Find latest yield strictly before dates[0] (or on dates[0] as initial level).
    prev_y: float | None = None
    for d in avail_dates:
        if d <= dates[0]:
            prev_y = yield_by_date[d]
        else:
            break
    if prev_y is None:
        raise ValueError(f"10 Yr 收益率在 {dates[0].isoformat()} 及之前无观测")

    prev_d = dates[0]
    out: list[float] = []
    for idx, d in enumerate(dates):
        cur_y = yield_by_date.get(d, prev_y)
        if idx == 0:
            # Period 0 has no prior trading interval change; carry for 1 day from initial level.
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
        return {"periods": n, "cagr": None, "max_drawdown": None, "sharpe_annual": None}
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


def extract_wide_series(df: pl.DataFrame, series_names: list[str]) -> dict[date, dict[str, float]]:
    filtered = df.filter(pl.col("series").is_in(series_names)).sort("date", "series")
    out: dict[date, dict[str, float]] = {}
    for row in filtered.iter_rows(named=True):
        d = row["date"]
        val = float(row["value"])
        if math.isfinite(val):
            out.setdefault(d, {})[str(row["series"])] = val
    return out


def build_industry_breadth_sleeve(
    ind_df: pl.DataFrame,
    u2_dates: list[date],
    cmt_rf: list[float],
    *,
    adv_usd: float,
    share_price_usd: float,
    dividend_yield_annual: float,
) -> tuple[SleeveSeries | None, int]:
    """Build equal-weighted canonical TSMOM breadth sleeve across complete 49 industries."""
    if ind_df.is_empty():
        return None, 0
    date_set = set(u2_dates)
    n = len(u2_dates)
    filtered = ind_df.filter(pl.col("date").is_in(list(date_set))).sort("series", "date")
    by_ind: dict[str, dict[date, float]] = {}
    for row in filtered.iter_rows(named=True):
        val = float(row["value"])
        if math.isfinite(val) and -0.95 < val < 0.95:
            by_ind.setdefault(str(row["series"]), {})[row["date"]] = val

    eligible_names = sorted(name for name, mapping in by_ind.items() if len(mapping) == n)
    if len(eligible_names) < 5:
        return None, len(eligible_names)

    agg_gross = [0.0] * n
    agg_inv = [0.0] * n
    agg_to = [0.0] * n
    k_inv = 1.0 / len(eligible_names)
    for name in eligible_names:
        mapping = by_ind[name]
        rets = [mapping[d] for d in u2_dates]
        ts = tsmom_sleeve_returns(
            u2_dates,
            rets,
            risk_free_returns=cmt_rf,
            lookbacks_periods=(21, 63, 252),
            periods_per_year=252.0,
            ewma_vol_half_life=20.0,
            min_vol_periods=20,
            target_annual_vol=0.12,
            no_trade_band_abs=0.04,
            rebalance_every_n_periods=21,
        )
        for i in range(n):
            agg_gross[i] += k_inv * ts.gross_returns[i]
            agg_inv[i] += k_inv * ts.weights[i]
            agg_to[i] += k_inv * ts.turnovers[i]

    sleeve = SleeveSeries(
        sleeve_id="us_industry_breadth_proxy_tsmom",
        track="track_s",
        role="return_driver",
        dates=tuple(u2_dates),
        returns=tuple(agg_gross),
        risk_budget=1.0,
        is_long_only=True,
        adv_usd=adv_usd,
        share_price_usd=share_price_usd,
        internal_turnovers=tuple(agg_to),
        internal_invested_weights=tuple(agg_inv),
        dividend_yield_annual=dividend_yield_annual,
    )
    return sleeve, len(eligible_names)


def evaluate(
    ff_factors: pl.DataFrame,
    ff_ind49: pl.DataFrame,
    ust_curve: pl.DataFrame,
    rf_info: dict[str, object],
    u2_dates: list[date],
    params: dict,
) -> Outcome:
    if ff_factors.is_empty():
        raise ValueError("缺少 Kenneth French ff-us-factors-daily 探索集数据")
    if ust_curve.is_empty():
        raise ValueError("缺少美国财政部 ust-par-yield-curve 探索集数据")

    # --- Track 1: Century US Equity Proxy Stress Test (1926-2015, Kenneth French) ---
    ff_map = extract_wide_series(ff_factors, ["Mkt-RF", "RF"])
    century_dates = sorted(d for d, vals in ff_map.items() if "Mkt-RF" in vals and "RF" in vals)
    if len(century_dates) < 500:
        raise ValueError("Kenneth French 百年日频样本不足 500 个交易日")

    cent_mkt_total = [ff_map[d]["Mkt-RF"] + ff_map[d]["RF"] for d in century_dates]
    cent_rf = [ff_map[d]["RF"] for d in century_dates]
    cent_mkt_excess = [ff_map[d]["Mkt-RF"] for d in century_dates]
    century_rf_sha = hash_risk_free_series(century_dates, cent_rf)

    cent_ts = tsmom_sleeve_returns(
        century_dates,
        cent_mkt_total,
        risk_free_returns=cent_rf,
        lookbacks_periods=(21, 63, 252),
        periods_per_year=252.0,
        ewma_vol_half_life=20.0,
        min_vol_periods=20,
        target_annual_vol=0.12,
        no_trade_band_abs=0.04,
        rebalance_every_n_periods=21,
    )
    assert cent_ts.total_returns_idle_at_rf is not None
    cent_ts_tot = list(cent_ts.total_returns_idle_at_rf)
    cent_ts_exc = list(cent_ts.risky_excess_returns)

    century_windows = [
        ("full_century", century_dates[0], century_dates[-1]),
        ("great_depression_1929_1939", date(1929, 9, 1), date(1939, 12, 31)),
        ("stagflation_1973_1982", date(1973, 1, 1), date(1982, 12, 31)),
        ("dotcom_bust_2000_2002", date(2000, 1, 1), date(2002, 12, 31)),
        ("gfc_2007_2009", date(2007, 10, 1), date(2009, 6, 30)),
        ("qe_2010_2015", date(2010, 1, 1), date(2015, 12, 31)),
    ]
    century_summary = {
        label: {
            "tsmom_proxy_rf_idle": slice_metrics(century_dates, cent_ts_tot, cent_ts_exc, s, e),
            "buy_and_hold_equity": slice_metrics(
                century_dates, cent_mkt_total, cent_mkt_excess, s, e
            ),
        }
        for label, s, e in century_windows
    }

    # --- Track 2: 1993-2015 U2 Exploration Proxy Unified Model & Tax x Idle-Cash Suite ---
    cmt_rf = [float(x) for x in rf_info["returns"]]
    cmt_rf_map = dict(zip(u2_dates, cmt_rf, strict=True))
    expected_rf_sha = str(rf_info["risk_free_sha256"])
    rf_inputs_sha = str(rf_info["rf_inputs_sha256"])

    u2_eq_total = [ff_map[d]["Mkt-RF"] + ff_map[d]["RF"] for d in u2_dates]
    ust_10y_raw = extract_wide_series(ust_curve, ["10 Yr"])
    ust_10y_by_date = {d: vals["10 Yr"] for d, vals in ust_10y_raw.items() if "10 Yr" in vals}
    u2_10y_total = synthetic_10y_treasury_returns(u2_dates, ust_10y_by_date)

    ts_eq = tsmom_sleeve_returns(
        u2_dates,
        u2_eq_total,
        risk_free_returns=cmt_rf,
        lookbacks_periods=(21, 63, 252),
        periods_per_year=252.0,
        ewma_vol_half_life=20.0,
        min_vol_periods=20,
        target_annual_vol=0.12,
        no_trade_band_abs=0.04,
        rebalance_every_n_periods=21,
    )
    ts_10y = tsmom_sleeve_returns(
        u2_dates,
        u2_10y_total,
        risk_free_returns=cmt_rf,
        lookbacks_periods=(21, 63, 252),
        periods_per_year=252.0,
        ewma_vol_half_life=20.0,
        min_vol_periods=20,
        target_annual_vol=0.12,
        no_trade_band_abs=0.04,
        rebalance_every_n_periods=21,
    )
    if ts_eq.risk_free_sha256 != expected_rf_sha or ts_10y.risk_free_sha256 != expected_rf_sha:
        raise ValueError("TSMOM 槽位无风险利率指纹与冻结 3M CMT 不一致")

    sleeve_eq = ts_eq.to_sleeve_series(
        sleeve_id="us_equity_proxy_tsmom",
        risk_budget=1.0,
        adv_usd=10_000_000_000.0,
        share_price_usd=200.0,
        dividend_yield_annual=0.018,
    )
    sleeve_10y = ts_10y.to_sleeve_series(
        sleeve_id="ust_10y_proxy_tsmom",
        risk_budget=1.0,
        adv_usd=1_000_000_000.0,
        share_price_usd=100.0,
        dividend_yield_annual=0.035,
    )

    model_cfg = UnifiedModelConfig(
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
        ewc_nu=int(params.get("ewc_nu", 12)),
    )
    one_way_cost = float(params.get("unified_one_way_cost_rate", 0.0005))
    stress_mult = float(params.get("stressed_cost_multiplier", 2.0))

    res_eq_only = combine_sleeves(
        [sleeve_eq],
        config=UnifiedModelConfig(
            periods_per_year=252.0,
            ewma_vol_half_life=20.0,
            min_vol_periods=20,
            target_annual_vol=0.12,
            max_gross_leverage=1.0,
            max_single_sleeve_weight=1.0,
            no_trade_band_abs=0.04,
            idle_cash_model="ibkr_cash",
            ewc_nu=int(params.get("ewc_nu", 12)),
        ),
        capital_usd=10_000.0,
        risk_free_returns=cmt_rf_map,
        one_way_cost_rate=one_way_cost,
        stressed_cost_multiplier=stress_mult,
    )
    res_base = combine_sleeves(
        [sleeve_eq, sleeve_10y],
        config=model_cfg,
        capital_usd=10_000.0,
        risk_free_returns=cmt_rf_map,
        one_way_cost_rate=one_way_cost,
        stressed_cost_multiplier=stress_mult,
    )
    assert res_base.run_settings is not None
    assert res_base.evaluation is not None
    if res_base.run_settings.risk_free_sha256 != expected_rf_sha:
        raise ValueError("统一模型基线 run_settings.risk_free_sha256 与冻结 3M CMT 不一致")

    cap_grid = tuple(float(c) for c in params["capital_grid_usd"])
    tax_rates = tuple(float(r) for r in params["tax_rates"])
    proxy_ter = float(params.get("proxy_annual_expense_ratio", 0.0010))
    base_etf_model = EtfCostModel.ibkr_pro_tiered(
        annual_expense_ratio=proxy_ter,
        dividend_yield_annual=0.020,
    )

    suites_eq = compare_etf_tax_regimes(
        res_eq_only.executions,
        base_etf_model,
        periods_per_year=252.0,
        tax_rates=tax_rates,
        capital_grid_usd=cap_grid,
        stressed_cost_multiplier=stress_mult,
        ewc_nu=int(params.get("ewc_nu", 12)),
        label="U2 代理·美股单槽 TSMOM (1993-2015)",
    )
    suites_core = compare_etf_tax_regimes(
        res_base.executions,
        base_etf_model,
        periods_per_year=252.0,
        tax_rates=tax_rates,
        capital_grid_usd=cap_grid,
        stressed_cost_multiplier=stress_mult,
        ewc_nu=int(params.get("ewc_nu", 12)),
        label="U2 代理·股债双槽统一模型 (1993-2015)",
    )

    # --- Track 3: Exploration Marginal Contribution Dry-Run (49 Industries Breadth Proxy) ---
    sleeve_ind, ind_count = build_industry_breadth_sleeve(
        ff_ind49,
        u2_dates,
        cmt_rf,
        adv_usd=2_000_000_000.0,
        share_price_usd=100.0,
        dividend_yield_annual=0.018,
    )
    admission_out: dict[str, object] | None = None
    suites_aug_dict: dict[str, object] | None = None
    aug_rf_sha: str | None = None
    if sleeve_ind is not None:
        res_aug = combine_sleeves(
            [sleeve_eq, sleeve_10y, sleeve_ind],
            config=model_cfg,
            capital_usd=10_000.0,
            risk_free_returns=cmt_rf_map,
            one_way_cost_rate=one_way_cost,
            stressed_cost_multiplier=stress_mult,
        )
        assert res_aug.run_settings is not None
        aug_rf_sha = res_aug.run_settings.risk_free_sha256
        adm_spec = AdmissionSpec(
            hypothesis_id="H-0011",
            family="tradfi.ts-trend",
            role="return_driver",
            mode="marginal_contribution",
            periods_per_year=252.0,
            ewc_nu=int(params.get("ewc_nu", 12)),
        )
        adm = evaluate_signal_admission(
            adm_spec,
            existing_family_roles={},
            baseline_result=res_base,
            augmented_result=res_aug,
            expected_risk_free_sha256=expected_rf_sha,
        )
        admission_out = {
            "admitted_on_exploration_proxy": adm.admitted,
            "status": adm.status,
            "evidence_level": "E1_proxy_exploration_only",
            "industries_included": ind_count,
            "delta_sharpe_annual": rounded(adm.delta_sharpe_annual),
            "delta_t_stat_hac": rounded(adm.delta_t_stat_hac),
            "delta_max_drawdown": rounded(adm.delta_max_drawdown),
            "baseline_sharpe_annual": rounded(adm.baseline_sharpe_annual),
            "augmented_sharpe_annual": rounded(adm.augmented_sharpe_annual),
            "risk_free_sha256": adm.risk_free_sha256,
            "failed_checks": list(adm.failed_checks),
            "reasons": list(adm.reasons),
        }
        suites_aug = compare_etf_tax_regimes(
            res_aug.executions,
            base_etf_model,
            periods_per_year=252.0,
            tax_rates=tax_rates,
            capital_grid_usd=cap_grid,
            stressed_cost_multiplier=stress_mult,
            ewc_nu=int(params.get("ewc_nu", 12)),
            label="U2 代理·股债+行业广度三槽统一模型 (1993-2015)",
        )
        suites_aug_dict = {k: v.to_dict() for k, v in suites_aug.items()}

    # U2 exploration regime matrix breakdown (strictly from U2.toml exploration regimes).
    assert res_base.skill_total_returns is not None
    assert res_base.skill_excess_returns is not None
    u2_regimes = {
        "dotcom_bust": slice_metrics(
            u2_dates,
            list(res_base.skill_total_returns),
            list(res_base.skill_excess_returns),
            date(2000, 1, 1),
            date(2002, 12, 31),
        ),
        "gfc_liquidity_crisis": slice_metrics(
            u2_dates,
            list(res_base.skill_total_returns),
            list(res_base.skill_excess_returns),
            date(2007, 10, 1),
            date(2009, 6, 30),
        ),
        "qe_recovery_neg_corr": slice_metrics(
            u2_dates,
            list(res_base.skill_total_returns),
            list(res_base.skill_excess_returns),
            date(2010, 1, 1),
            date(2015, 12, 31),
        ),
    }

    tax0_core = suites_core.get("tax_0pct")
    tax30_core = suites_core.get("tax_30pct")

    metrics = {
        "proxy_only_not_real_etf": True,
        "segment": "exploration",
        "risk_free_series_id": str(rf_info["series_id"]),
        "risk_free_sha256": expected_rf_sha,
        "rf_inputs_sha256": rf_inputs_sha,
        "unified_base_rf_sha256": res_base.run_settings.risk_free_sha256,
        "unified_aug_rf_sha256": aug_rf_sha,
        "century_rf_source": "kenneth_french_rf_proxy_pre_1990",
        "century_rf_sha256": century_rf_sha,
        "century_date_range": [century_dates[0].isoformat(), century_dates[-1].isoformat()],
        "u2_proxy_date_range": [u2_dates[0].isoformat(), u2_dates[-1].isoformat()],
        "u2_proxy_periods": len(u2_dates),
        "proxy_annual_expense_ratio": proxy_ter,
        "century_equity_stress": century_summary,
        "u2_core_skill_evaluation": {
            "sharpe_annual": rounded(res_base.evaluation.sharpe_annual),
            "t_stat_hac": rounded(res_base.evaluation.t_stat_hac),
            "bartlett_lrr": rounded(res_base.evaluation.bartlett_long_run_ratio),
            "ewc_lrr": rounded(res_base.evaluation.ewc_long_run_ratio),
        },
        "u2_exploration_regimes": u2_regimes,
        "u2_capacity_suites": {
            "equity_only_proxy": {k: v.to_dict() for k, v in suites_eq.items()},
            "equity_bond_core_proxy": {k: v.to_dict() for k, v in suites_core.items()},
            "equity_bond_industry_breadth_proxy": suites_aug_dict,
        },
        "industry_breadth_admission_proxy": admission_out,
    }

    def fmt_usd(val: float | None) -> str:
        return "无" if val is None else f"${val:,.0f}"

    cons_0 = fmt_usd(tax0_core.conservative_min_viable_capital_usd) if tax0_core else "无"
    cons_30 = fmt_usd(tax30_core.conservative_min_viable_capital_usd) if tax30_core else "无"
    cap_md_blocks: list[str] = []
    if tax0_core is not None:
        cap_md_blocks.append(tax0_core.format_markdown())
    if tax30_core is not None:
        cap_md_blocks.append(tax30_core.format_markdown())

    full_c = century_summary["full_century"]
    ts_cagr = full_c["tsmom_proxy_rf_idle"]["cagr"]
    ts_mdd = full_c["tsmom_proxy_rf_idle"]["max_drawdown"]
    bh_mdd = full_c["buy_and_hold_equity"]["max_drawdown"]

    sections = {
        SECTIONS[0]: (
            "【严格代理口径·非真实 ETF】U2 `$0` 百年（1926–2015）"
            "与探索段（1993–2015）代理压测完成，"
            "全程零触碰 2016–2023 确认段与 2024–2026-11 金库段。"
            f"1993–2015 股债双槽代理统一模型固定统计夏普 {res_base.evaluation.sharpe_annual:.2f}"
            f"（门禁 D `t_hac = {res_base.evaluation.t_stat_hac:.2f}`）；"
            f"扣 10 bps 代理管理费与三口径真实闲置现金后，0% 税小资金保守最小可行本金 {cons_0}，"
            f"30% 非美股息预扣税小资金保守最小可行本金 {cons_30}。"
        ),
        SECTIONS[1]: (
            "假说卡 `registry/hypotheses/H-0011.toml`（草稿，Track S 结构性趋势与跨资产波动率目标，"
            "已文献暴露，不宣称盲 E2）。本次 `$0` 压测用于验证机制在百年极端体制下是否成立、"
            "以及 30% 非美预扣税与小资金闲置现金拖拽后的净收益空间，"
            "帮所有者决定是否采购商业美股 ETF 数据。"
        ),
        SECTIONS[2]: (
            f"严格只读 U2 探索段（`knowable_time <= {params['end']}`）："
            f"Kenneth French 美股因子（{century_dates[0]} 至 {century_dates[-1]}，"
            f"{len(century_dates)} 日）、"
            f"49 行业（入样完整行业 {ind_count} 个）与美国财政部名义平价收益率曲线（1990–2015）。"
            f"1993–2015 无风险利率全部经 `pit.risk_free_returns`"
            "（与运行器 `calendar` 同源冻结 3M CMT）获取，"
            f"指纹 `risk_free_sha256 = {expected_rf_sha}`，"
            f"`rf_inputs_sha256 = {rf_inputs_sha}`。"
        ),
        SECTIONS[3]: (
            "零自由参数规范 Track S 趋势构件（1/3/12 个月即 21/63/252 交易日、20 日半衰期 EWMA "
            "12% 目标波动、4% 不交易区间、21 日再平衡），合入决策 0044 统一模型；"
            "合成 10 年美债收益采用严格滞后久期/凸性近似并显式标注代理口径；"
            "成本按 IBKR Pro Tiered + 10 bps 合成代理年费率 + "
            "0%/30% 股息税 × 三闲置现金口径并列输出。"
        ),
        SECTIONS[4]: (
            f"百年美股（1926–2015）TSMOM 代理全段 CAGR {ts_cagr}，"
            f"最大回撤 {ts_mdd}（对比买入持有最大回撤 {bh_mdd}）；"
            f"1993–2015 股债双槽探索段门禁 D `t_hac = {res_base.evaluation.t_stat_hac:.2f}`，"
            f"2000–2002 / 2007–2009 / 2010–2015 三大体制均已逐栏留痕。"
        ),
        SECTIONS[5]: (
            "探索段代理边际贡献预演"
            "（加入 49 行业广度趋势代理，强制校验 `expected_risk_free_sha256`）："
            + (
                f"探索代理通过={admission_out['admitted_on_exploration_proxy']}，"
                f"Δ夏普={admission_out['delta_sharpe_annual']}，"
                f"Δt_hac={admission_out['delta_t_stat_hac']}，"
                f"Δ回撤={admission_out['delta_max_drawdown']}，"
                f"指纹一致={admission_out['risk_free_sha256'] == expected_rf_sha}。"
                if admission_out is not None
                else "无足够完整行业样本，跳过行业广度预演。"
            )
        ),
        SECTIONS[6]: "\n\n---\n\n".join(cap_md_blocks),
        SECTIONS[7]: (
            "所有容量套件均逐档并列 0% vs 30% 非美股息预扣税、三种真实闲置现金模型"
            "（`ibkr_cash`、`tbill_etf`、`tbill_direct`）以及 1 倍与 2 倍执行成本压力，"
            "并在百年尺度上单独检验大萧条、1970s 滞胀、互联网泡沫与 2008 金融危机。"
        ),
        SECTIONS[8]: (
            "本报告全部数字均属 U2 探索段合成代理压测（`proxy_only_not_real_etf = True`），"
            "严禁与真实可交易 ETF 混算，亦不构成 E2 确认结论；"
            "若所有者据此拍板采购商业 ETF 数据源（Sharadar SFP 或 Norgate Platinum），"
            "须建独立可删除存储前缀，再在未碰过的真实 ETF 数据上执行正式流程。"
        ),
    }

    return Outcome(
        metrics=metrics,
        sections=sections,
    )


def run(pit: PointInTime, params: dict) -> Outcome:
    end_dt = parse_utc(params["end"])
    if end_dt > U2_EXPLORATION_END_LIMIT:
        raise ValueError(
            "u2_proxy_stress 严禁读取 U2 探索段（2015-12-31）之后的任何确认/金库/前向数据"
        )
    u2_start = date.fromisoformat(params.get("u2_start", "1993-01-29"))
    ff_factors_ds = str(params.get("ff_factors_dataset", DEFAULT_FF_FACTORS))
    ff_ind49_ds = str(params.get("ff_ind49_dataset", DEFAULT_FF_IND49))
    ust_ds = str(params.get("ust_dataset", DEFAULT_UST_CURVE))

    u2_read_start = datetime(u2_start.year - 1, 12, 1, tzinfo=UTC)
    ff_factors = pit.table(ff_factors_ds, end=end_dt)
    ff_ind49 = pit.table(ff_ind49_ds, start=u2_read_start, end=end_dt)
    ust_curve = pit.table(ust_ds, start=u2_read_start, end=end_dt)

    ff_map = extract_wide_series(ff_factors, ["Mkt-RF", "RF"])
    u2_dates = sorted(
        d for d, vals in ff_map.items() if d >= u2_start and "Mkt-RF" in vals and "RF" in vals
    )
    if len(u2_dates) < 252:
        raise ValueError("U2 探索段有效交易日不足 252 天")

    rf_info = pit.risk_free_returns(u2_dates, frequency="daily", segment_start=u2_start)
    return evaluate(ff_factors, ff_ind49, ust_curve, rf_info, u2_dates, params)
