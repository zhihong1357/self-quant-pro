"""Unified portfolio, canonical Track S TSMOM sleeve, and signal admission engine.

Implements Decision 0009, Decision 0030, and Decision 0044.

Pure deterministic math with zero I/O and zero new external dependencies (stdlib +
`sqp.research.gates`, `sqp.research.calibration`, `sqp.research.costs`).

Strict causality guarantee:
Every weight, volatility scale, small-capital sleeve cap, Layer 1 portfolio 3.5-sigma
hard drawdown halving, Layer 2 per-sleeve Page CUSUM kill switch, and TSMOM trend signal
at period `t` depends ONLY on observations strictly prior to `t` (`0 .. t-1`).
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from sqp.research import calibration, costs, gates

VALID_TRACKS = frozenset({"track_s", "track_a"})
VALID_ADMISSION_MODES = frozenset({"marginal_contribution", "precommitted_pool"})


def _check_finite(value: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{label} 必须是有限数字")
    return float(value)


def _check_positive(value: float, label: str) -> float:
    v = _check_finite(value, label)
    if v <= 0.0:
        raise ValueError(f"{label} 必须是正数")
    return v


def _check_non_negative(value: float, label: str) -> float:
    v = _check_finite(value, label)
    if v < 0.0:
        raise ValueError(f"{label} 不能为负数")
    return v


def _validate_strictly_ascending_dates(dates: Sequence[date], label: str) -> tuple[date, ...]:
    if not dates:
        raise ValueError(f"{label} 不能为空")
    out: list[date] = []
    prev: date | None = None
    for idx, d in enumerate(dates):
        if type(d) is not date:
            raise ValueError(f"{label}[{idx}] 必须是 datetime.date 对象")
        if prev is not None and d <= prev:
            raise ValueError(f"{label} 必须严格递增且无重复日期（第 {idx} 项 {d} <= {prev}）")
        out.append(d)
        prev = d
    return tuple(out)


@dataclass(frozen=True)
class SleeveSeries:
    """One Track S or Track A return sleeve entering the G4 unified portfolio model."""

    sleeve_id: str
    track: str
    role: str
    dates: tuple[date, ...]
    returns: tuple[float, ...]
    risk_budget: float = 1.0
    is_long_only: bool = True
    cusum_spec: gates.CusumSpec | None = None
    adv_usd: float = 1_000_000_000.0
    share_price_usd: float = 100.0
    internal_turnovers: tuple[float, ...] | None = None
    internal_invested_weights: tuple[float, ...] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.sleeve_id, str) or not self.sleeve_id.strip():
            raise ValueError("sleeve_id 必须是非空字符串")
        if self.track not in VALID_TRACKS:
            raise ValueError(f"track 必须是 {'/'.join(sorted(VALID_TRACKS))} 之一")
        if self.role not in gates.VALID_ROLES:
            raise ValueError(f"role 必须是 {'/'.join(sorted(gates.VALID_ROLES))} 之一")
        _validate_strictly_ascending_dates(self.dates, f"{self.sleeve_id}.dates")
        if len(self.returns) != len(self.dates):
            raise ValueError(f"{self.sleeve_id}.returns 长度与 dates 不一致")
        for idx, r in enumerate(self.returns):
            _check_finite(r, f"{self.sleeve_id}.returns[{idx}]")
        _check_positive(self.risk_budget, f"{self.sleeve_id}.risk_budget")
        if type(self.is_long_only) is not bool:
            raise ValueError("is_long_only 必须是布尔值")
        _check_positive(self.adv_usd, f"{self.sleeve_id}.adv_usd")
        _check_positive(self.share_price_usd, f"{self.sleeve_id}.share_price_usd")
        if self.internal_turnovers is not None:
            if len(self.internal_turnovers) != len(self.dates):
                raise ValueError(f"{self.sleeve_id}.internal_turnovers 长度与 dates 不一致")
            for idx, to in enumerate(self.internal_turnovers):
                _check_non_negative(to, f"{self.sleeve_id}.internal_turnovers[{idx}]")
        if self.internal_invested_weights is not None:
            if len(self.internal_invested_weights) != len(self.dates):
                raise ValueError(f"{self.sleeve_id}.internal_invested_weights 长度与 dates 不一致")
            for idx, iw in enumerate(self.internal_invested_weights):
                _check_non_negative(iw, f"{self.sleeve_id}.internal_invested_weights[{idx}]")


@dataclass(frozen=True)
class UnifiedModelConfig:
    """Frozen-default configuration for the G4 unified portfolio model (Decision 0044)."""

    periods_per_year: float = 252.0
    ewma_vol_half_life: float = 20.0
    min_vol_periods: int = 20
    vol_floor_annual: float = 0.02
    target_annual_vol: float = 0.12
    max_gross_leverage: float = 1.0
    max_single_sleeve_weight: float = 0.40
    no_trade_band_abs: float = 0.04
    full_exit_bypasses_band: bool = True
    small_capital_threshold_usd: float = 3_000.0
    small_capital_max_positions: int = 5
    hard_drawdown_cap_sigma: float = 3.5
    hard_drawdown_risk_scale: float = 0.50
    rebalance_every_n_periods: int = 1
    ewc_nu: int | None = 12
    trials: int = 1

    def __post_init__(self) -> None:
        _check_positive(self.periods_per_year, "periods_per_year")
        _check_positive(self.ewma_vol_half_life, "ewma_vol_half_life")
        if isinstance(self.min_vol_periods, bool) or self.min_vol_periods < 2:
            raise ValueError("min_vol_periods 必须是不少于 2 的整数")
        _check_positive(self.vol_floor_annual, "vol_floor_annual")
        _check_positive(self.target_annual_vol, "target_annual_vol")
        _check_positive(self.max_gross_leverage, "max_gross_leverage")
        max_w = _check_positive(self.max_single_sleeve_weight, "max_single_sleeve_weight")
        if max_w > self.max_gross_leverage + 1e-12:
            raise ValueError("max_single_sleeve_weight 不能超过 max_gross_leverage")
        _check_non_negative(self.no_trade_band_abs, "no_trade_band_abs")
        if type(self.full_exit_bypasses_band) is not bool:
            raise ValueError("full_exit_bypasses_band 必须是布尔值")
        _check_non_negative(self.small_capital_threshold_usd, "small_capital_threshold_usd")
        if (
            isinstance(self.small_capital_max_positions, bool)
            or self.small_capital_max_positions < 1
        ):
            raise ValueError("small_capital_max_positions 必须是正整数")
        _check_positive(self.hard_drawdown_cap_sigma, "hard_drawdown_cap_sigma")
        scale = _check_positive(self.hard_drawdown_risk_scale, "hard_drawdown_risk_scale")
        if scale > 1.0:
            raise ValueError("hard_drawdown_risk_scale 不能大于 1.0")
        if isinstance(self.rebalance_every_n_periods, bool) or self.rebalance_every_n_periods < 1:
            raise ValueError("rebalance_every_n_periods 必须是正整数")
        if isinstance(self.trials, bool) or self.trials < 1:
            raise ValueError("trials 必须是正整数")


@dataclass(frozen=True)
class UnifiedModelResult:
    """Output of `combine_sleeves`: returns, weights, kill switches, and capacity executions."""

    dates: tuple[date, ...]
    gross_returns: tuple[float, ...]
    net_total_returns: tuple[float, ...]
    net_excess_returns: tuple[float, ...]
    stressed_excess_returns: tuple[float, ...]
    turnovers: tuple[float, ...]
    idle_cash_weights: tuple[float, ...]
    weights_history: tuple[dict[str, float], ...]
    drawdown_cap_active: tuple[bool, ...]
    sleeve_cusum_final_states: dict[str, str]
    executions: tuple[costs.PeriodExecution, ...]
    evaluation: calibration.SeriesEvaluation | None
    cagr: float
    max_drawdown: float
    annual_vol: float


def _allocate_capped_weights(
    raw_scores: Mapping[str, float],
    *,
    max_weight: float,
) -> dict[str, float]:
    """Normalize positive raw scores into weights summing to <= 1.0, each <= `max_weight`."""
    remaining = {k: v for k, v in raw_scores.items() if v > 0.0}
    if not remaining:
        return {}
    fixed: dict[str, float] = {}
    budget = 1.0
    while remaining and budget > 1e-12:
        total_score = sum(remaining.values())
        if total_score <= 0.0:
            break
        capped_this_round: list[str] = []
        for k, score in remaining.items():
            w = budget * (score / total_score)
            if w > max_weight + 1e-12:
                capped_this_round.append(k)
        if not capped_this_round:
            for k, score in remaining.items():
                fixed[k] = budget * (score / total_score)
            break
        for k in capped_this_round:
            fixed[k] = max_weight
            budget = max(0.0, budget - max_weight)
            del remaining[k]
    return fixed


def _apply_leveraged_band(
    current_weights: Mapping[str, float],
    target_weights: Mapping[str, float],
    *,
    max_gross_leverage: float,
    band_abs: float,
    full_exit_bypasses_band: bool,
) -> dict[str, float]:
    """Reuse `gates.apply_no_trade_band` for unlevered (1.0) and leveraged (>1.0) books."""
    scale = max(1.0, max_gross_leverage)
    # Normalize current drifted weights into [0, 1] sum bound before invoking no-trade band.
    cur_sum = sum(current_weights.values())
    cur_norm_scale = max(scale, cur_sum)
    cur_norm = {k: v / cur_norm_scale for k, v in current_weights.items() if v > 0.0}
    tgt_norm = {k: v / scale for k, v in target_weights.items() if v > 0.0}
    res = gates.apply_no_trade_band(
        cur_norm,
        tgt_norm,
        band_abs=band_abs / scale,
        full_exit_bypasses_band=full_exit_bypasses_band,
    )
    return {k: w * scale for k, w in res.weights.items() if w > 1e-15}


def combine_sleeves(
    sleeves: Sequence[SleeveSeries],
    *,
    config: UnifiedModelConfig = UnifiedModelConfig(),
    capital_usd: float = 10_000.0,
    risk_free_returns: Mapping[date, float] | None = None,
    one_way_cost_rate: float = 0.0,
    stressed_cost_multiplier: float = 2.0,
) -> UnifiedModelResult:
    """Combine Track S and Track A sleeves under strictly causal risk budgeting and kill switches.

    Every period `t` executes in exact causal order:
    1. Read lagged sleeve EWMA vol (`t-1`) and lagged Layer 2 CUSUM state (`t-1`);
    2. Apply small-capital position cap (`capital_usd < small_capital_threshold_usd`);
    3. Compute inverse-EWMA-vol risk-budget weights capped at `max_single_sleeve_weight`;
    4. Scale to `target_annual_vol` via lagged EWMA portfolio vol (capped at `max_gross_leverage`);
    5. Apply Layer 1 portfolio `3.5*sigma` hard drawdown halving from equity strictly through `t-1`;
    6. Apply rebalance cadence + `gates.apply_no_trade_band` (full exits & kill switches bypass);
    7. Realize period `t` returns + idle-cash 0-3M Treasury parking, emit `PeriodExecution` for
       capacity curves, and update drifted weights / equity / causal trackers for `t+1`.
    """
    if not sleeves:
        raise ValueError("sleeves 不能为空")
    cap = _check_positive(capital_usd, "capital_usd")
    cost_rate = _check_non_negative(one_way_cost_rate, "one_way_cost_rate")
    stress_mult = _check_positive(stressed_cost_multiplier, "stressed_cost_multiplier")

    sleeve_map: dict[str, SleeveSeries] = {}
    for s in sleeves:
        if s.sleeve_id in sleeve_map:
            raise ValueError(f"sleeve_id 重复：{s.sleeve_id!r}")
        sleeve_map[s.sleeve_id] = s

    # Build calendar union and per-sleeve strictly causal precomputed arrays.
    timeline = tuple(sorted({d for s in sleeves for d in s.dates}))
    date_to_idx: dict[str, dict[date, int]] = {}
    sleeve_vols: dict[str, list[float | None]] = {}
    sleeve_cusum_scales: dict[str, list[float]] = {}
    sleeve_cusum_final: dict[str, str] = {}

    for s in sleeves:
        date_to_idx[s.sleeve_id] = {d: i for i, d in enumerate(s.dates)}
        vols = gates.ewma_volatility(
            s.returns,
            half_life=config.ewma_vol_half_life,
            periods_per_year=config.periods_per_year,
            min_periods=config.min_vol_periods,
        )
        sleeve_vols[s.sleeve_id] = vols

        if s.cusum_spec is not None and len(s.returns) > config.min_vol_periods:
            offset, z_vals = gates.standardize_for_cusum(
                s.returns,
                half_life=config.ewma_vol_half_life,
                min_periods=config.min_vol_periods,
            )
            cres = gates.run_cusum_kill_switch(z_vals, s.cusum_spec)
            # Lagged scale at sleeve index k uses strictly steps up to k-1 (never sees k!).
            lagged_scales = [1.0] * len(s.returns)
            for k in range(offset + 1, len(s.returns)):
                lagged_scales[k] = cres.steps[k - 1 - offset].risk_scale
            sleeve_cusum_scales[s.sleeve_id] = lagged_scales
            sleeve_cusum_final[s.sleeve_id] = cres.final_state
        else:
            sleeve_cusum_scales[s.sleeve_id] = [1.0] * len(s.returns)
            sleeve_cusum_final[s.sleeve_id] = "normal"

    # Incremental causal EWMA variance tracker for unscaled portfolio returns.
    alpha_p = gates.ewma_alpha(half_life=config.ewma_vol_half_life)
    decay_p = 1.0 - alpha_p
    ann_factor = math.sqrt(config.periods_per_year)
    p_var_num = 0.0
    p_var_den = 0.0
    p_active_obs = 0

    cur_eq = 1.0
    peak_eq = 1.0
    dd_active = False
    dd_threshold = config.hard_drawdown_cap_sigma * config.target_annual_vol
    drifted_weights: dict[str, float] = {}

    gross_list: list[float] = []
    net_total_list: list[float] = []
    net_excess_list: list[float] = []
    stressed_excess_list: list[float] = []
    turnover_list: list[float] = []
    idle_list: list[float] = []
    weights_hist: list[dict[str, float]] = []
    dd_hist: list[bool] = []
    executions: list[costs.PeriodExecution] = []

    for t, dt in enumerate(timeline):
        # 1. Identify eligible sleeves using ONLY observations strictly before t.
        eligible: list[tuple[SleeveSeries, int, float, float]] = []
        for s in sleeves:
            k = date_to_idx[s.sleeve_id].get(dt)
            if k is None or k < config.min_vol_periods:
                continue
            prev_vol = sleeve_vols[s.sleeve_id][k - 1]
            if prev_vol is None:
                continue
            c_scale = sleeve_cusum_scales[s.sleeve_id][k]
            if c_scale <= 0.0:
                continue
            eligible.append((s, k, max(config.vol_floor_annual, prev_vol), c_scale))

        # 2. Small-capital position cap (static risk_budget ordering, zero return peeking).
        if (
            cap < config.small_capital_threshold_usd
            and len(eligible) > config.small_capital_max_positions
        ):
            eligible.sort(key=lambda item: (-item[0].risk_budget, item[0].sleeve_id))
            eligible = eligible[: config.small_capital_max_positions]

        # 3. Inverse-EWMA-vol risk budgeting capped per sleeve.
        raw_scores = {
            s.sleeve_id: (s.risk_budget * c_scale) / prev_vol
            for s, _, prev_vol, c_scale in eligible
        }
        unit_weights = _allocate_capped_weights(
            raw_scores,
            max_weight=min(1.0, config.max_single_sleeve_weight),
        )

        # 4. Lagged portfolio volatility targeting.
        prev_vol_map = {s.sleeve_id: prev_vol for s, _, prev_vol, _ in eligible}
        if unit_weights:
            ex_ante_vol = sum(w * prev_vol_map[sid] for sid, w in unit_weights.items())
            if p_active_obs >= config.min_vol_periods and p_var_den > 0.0:
                realized_vol = math.sqrt(max(0.0, p_var_num / p_var_den)) * ann_factor
                vol_est = max(config.vol_floor_annual, realized_vol)
            else:
                vol_est = max(config.vol_floor_annual, ex_ante_vol)
            vol_scale = min(config.max_gross_leverage, config.target_annual_vol / vol_est)
            unscaled_target = {
                sid: min(config.max_single_sleeve_weight, w * vol_scale)
                for sid, w in unit_weights.items()
            }
        else:
            unscaled_target = {}

        # 5. Layer 1 portfolio 3.5-sigma hard drawdown cap (strictly through t-1 equity).
        dd_prev = 1.0 - (cur_eq / peak_eq) if peak_eq > 0.0 else 1.0
        was_dd_active = dd_active
        if dd_prev >= dd_threshold:
            dd_active = True
        elif dd_active and cur_eq >= peak_eq:
            dd_active = False

        if dd_active:
            target_weights = {
                sid: w * config.hard_drawdown_risk_scale for sid, w in unscaled_target.items()
            }
        else:
            target_weights = dict(unscaled_target)

        # 6. Rebalance cadence + no-trade band (full exits and new DD halving always bypass).
        has_forced_exit = any(
            drifted_weights.get(sid, 0.0) > 0.0 and target_weights.get(sid, 0.0) == 0.0
            for sid in drifted_weights
        )
        dd_just_triggered = dd_active and not was_dd_active
        is_rebal_day = (
            (t % config.rebalance_every_n_periods == 0) or has_forced_exit or dd_just_triggered
        )

        if is_rebal_day:
            new_weights = _apply_leveraged_band(
                drifted_weights,
                target_weights,
                max_gross_leverage=config.max_gross_leverage,
                band_abs=config.no_trade_band_abs,
                full_exit_bypasses_band=config.full_exit_bypasses_band,
            )
            # Delisted/absent sleeves can never remain held even if full_exit_bypasses_band=False.
            new_weights = {sid: w for sid, w in new_weights.items() if dt in date_to_idx[sid]}
        else:
            # Hold drifted weights (dropping any sleeve absent today).
            new_weights = {
                sid: w for sid, w in drifted_weights.items() if dt in date_to_idx[sid] and w > 1e-15
            }

        all_sids = sorted(set(drifted_weights) | set(new_weights))
        legs: list[costs.TradeLeg] = []
        turnover_t = 0.0
        for sid in all_sids:
            s_obj = sleeve_map[sid]
            k_now = date_to_idx[sid].get(dt)
            w_new = new_weights.get(sid, 0.0)
            dw_outer = w_new - drifted_weights.get(sid, 0.0)
            dw_internal = (
                w_new * s_obj.internal_turnovers[k_now]
                if (w_new > 0.0 and k_now is not None and s_obj.internal_turnovers is not None)
                else 0.0
            )
            eff_dw = abs(dw_outer) + dw_internal
            if eff_dw > 1e-12:
                turnover_t += eff_dw
                # Use lagged daily vol for impact modeling (strictly causal).
                if k_now is not None and k_now >= 1 and sleeve_vols[sid][k_now - 1] is not None:
                    est_daily_vol = float(sleeve_vols[sid][k_now - 1]) / ann_factor
                else:
                    est_daily_vol = config.target_annual_vol / ann_factor
                legs.append(
                    costs.TradeLeg(
                        weight_delta=eff_dw,
                        adv_usd=s_obj.adv_usd,
                        daily_vol=max(1e-4, est_daily_vol),
                        share_price_usd=s_obj.share_price_usd,
                    )
                )

        # 7. Realize period t returns & idle-cash 0-3M Treasury parking.
        sleeve_contrib = 0.0
        unscaled_contrib = 0.0
        for sid, w in new_weights.items():
            k_now = date_to_idx[sid][dt]
            sleeve_contrib += w * sleeve_map[sid].returns[k_now]
        for sid, uw in unscaled_target.items():
            k_now = date_to_idx[sid][dt]
            unscaled_contrib += uw * sleeve_map[sid].returns[k_now]

        allocated_long = sum(w for sid, w in new_weights.items() if sleeve_map[sid].is_long_only)
        # Portfolio-level idle cash never double-counts T-bills already inside a dynamic sleeve.
        idle_cash = max(0.0, 1.0 - allocated_long)
        # Taxable/TER-bearing exposure reflects actual risky ETF weight inside dynamic sleeves.
        taxable_invested = 0.0
        for sid, w in new_weights.items():
            s_obj = sleeve_map[sid]
            if not s_obj.is_long_only:
                continue
            if s_obj.internal_invested_weights is not None:
                taxable_invested += w * s_obj.internal_invested_weights[date_to_idx[sid][dt]]
            else:
                taxable_invested += w
        rf_t = (
            0.0
            if risk_free_returns is None
            else _check_finite(risk_free_returns.get(dt, 0.0), "rf")
        )

        gross_t = sleeve_contrib + idle_cash * rf_t
        net_total_t = gross_t - turnover_t * cost_rate
        net_excess_t = net_total_t - rf_t
        stressed_excess_t = (gross_t - turnover_t * cost_rate * stress_mult) - rf_t

        gross_list.append(gross_t)
        net_total_list.append(net_total_t)
        net_excess_list.append(net_excess_t)
        stressed_excess_list.append(stressed_excess_t)
        turnover_list.append(turnover_t)
        idle_list.append(idle_cash)
        weights_hist.append(dict(new_weights))
        dd_hist.append(dd_active)
        executions.append(
            costs.PeriodExecution(
                gross_return=sleeve_contrib,
                invested_weight=taxable_invested,
                idle_cash_weight=idle_cash,
                risk_free_return=rf_t,
                legs=tuple(legs),
            )
        )

        # Update causal trackers AFTER period t completes (for t + 1).
        cur_eq = max(0.0, cur_eq * (1.0 + net_total_t))
        if cur_eq > peak_eq:
            peak_eq = cur_eq
        if unscaled_target:
            p_var_num = decay_p * p_var_num + alpha_p * (unscaled_contrib * unscaled_contrib)
            p_var_den = decay_p * p_var_den + alpha_p
            p_active_obs += 1

        denom = 1.0 + gross_t
        if denom > 1e-12:
            next_drifted: dict[str, float] = {}
            for sid, w in new_weights.items():
                k_now = date_to_idx[sid][dt]
                r_s = sleeve_map[sid].returns[k_now]
                w_after = w * (1.0 + r_s) / denom
                if w_after > 1e-15:
                    next_drifted[sid] = w_after
            drifted_weights = next_drifted
        else:
            drifted_weights = {}

    ev = (
        calibration.evaluate_return_series(
            net_excess_list,
            periods_per_year=config.periods_per_year,
            trials=config.trials,
            ewc_nu=config.ewc_nu,
        )
        if len(net_excess_list) >= 4
        else None
    )
    if len(net_total_list) >= 2:
        cagr, max_dd, ann_vol = costs.compute_cagr_and_max_drawdown(
            net_total_list, periods_per_year=config.periods_per_year
        )
    else:
        cagr, max_dd, ann_vol = 0.0, 0.0, 0.0

    return UnifiedModelResult(
        dates=timeline,
        gross_returns=tuple(gross_list),
        net_total_returns=tuple(net_total_list),
        net_excess_returns=tuple(net_excess_list),
        stressed_excess_returns=tuple(stressed_excess_list),
        turnovers=tuple(turnover_list),
        idle_cash_weights=tuple(idle_list),
        weights_history=tuple(weights_hist),
        drawdown_cap_active=tuple(dd_hist),
        sleeve_cusum_final_states=sleeve_cusum_final,
        executions=tuple(executions),
        evaluation=ev,
        cagr=cagr,
        max_drawdown=max_dd,
        annual_vol=ann_vol,
    )


# --- Canonical Track S Trend + EWMA Volatility-Targeted Sleeve (Decision 0034) ---


@dataclass(frozen=True)
class TsmomSleeveResult:
    """Strictly causal canonical Track S time-series momentum sleeve output."""

    dates: tuple[date, ...]
    weights: tuple[float, ...]
    turnovers: tuple[float, ...]
    gross_returns: tuple[float, ...]
    excess_returns: tuple[float, ...]

    def to_sleeve_series(
        self,
        *,
        sleeve_id: str,
        role: str = "return_driver",
        risk_budget: float = 1.0,
        cusum_spec: gates.CusumSpec | None = None,
        adv_usd: float = 1_000_000_000.0,
        share_price_usd: float = 100.0,
    ) -> SleeveSeries:
        """Convert into a `SleeveSeries` ready for `combine_sleeves`."""
        return SleeveSeries(
            sleeve_id=sleeve_id,
            track="track_s",
            role=role,
            dates=self.dates,
            returns=self.gross_returns,
            risk_budget=risk_budget,
            is_long_only=True,
            cusum_spec=cusum_spec,
            adv_usd=adv_usd,
            share_price_usd=share_price_usd,
            internal_turnovers=self.turnovers,
            internal_invested_weights=self.weights,
        )


def tsmom_sleeve_returns(
    dates: Sequence[date],
    asset_returns: Sequence[float],
    *,
    risk_free_returns: Sequence[float] | None = None,
    lookbacks_periods: Sequence[int] = (21, 63, 252),
    periods_per_year: float = 252.0,
    ewma_vol_half_life: float = 20.0,
    min_vol_periods: int = 20,
    target_annual_vol: float = 0.12,
    vol_floor_annual: float = 0.02,
    max_weight: float = 1.0,
    no_trade_band_abs: float = 0.04,
    full_exit_bypasses_band: bool = True,
    rebalance_every_n_periods: int = 21,
) -> TsmomSleeveResult:
    """Canonical zero-free-parameter Track S long-only trend + EWMA vol-targeting sleeve.

    Follows `config/protocol.toml [parsimony]` (`canonical_trend_lookbacks_months = [1, 3, 12]`,
    equivalent to `(21, 63, 252)` trading days). At each period `t`:
    - Computes the equal-weighted fraction of lookbacks with positive cumulative excess return
      strictly through `t - 1` (`0 .. t-1`);
    - Scales by `target_annual_vol / max(vol_floor, ewma_vol[t - 1])`, capped at `max_weight`;
    - Applies `gates.apply_no_trade_band` (full exit to 0.0 bypasses both band and cadence);
    - Parks idle cash (`1 - weight`) at `risk_free_returns[t]`.
    """
    clean_dates = _validate_strictly_ascending_dates(dates, "dates")
    n = len(clean_dates)
    if len(asset_returns) != n:
        raise ValueError("asset_returns 长度与 dates 不一致")
    if risk_free_returns is not None and len(risk_free_returns) != n:
        raise ValueError("risk_free_returns 长度与 dates 不一致")
    if not lookbacks_periods:
        raise ValueError("lookbacks_periods 不能为空")
    lbs = tuple(int(lb) for lb in lookbacks_periods)
    if any(lb < 1 for lb in lbs):
        raise ValueError("lookbacks_periods 必须全部为正整数")
    _check_positive(periods_per_year, "periods_per_year")
    _check_positive(target_annual_vol, "target_annual_vol")
    _check_positive(vol_floor_annual, "vol_floor_annual")
    max_w = _check_positive(max_weight, "max_weight")
    if max_w > 1.0 + 1e-12:
        raise ValueError("long-only TSMOM 槽位 max_weight 不能超过 1.0")
    _check_non_negative(no_trade_band_abs, "no_trade_band_abs")
    if isinstance(rebalance_every_n_periods, bool) or rebalance_every_n_periods < 1:
        raise ValueError("rebalance_every_n_periods 必须是正整数")

    rets = [_check_finite(r, f"asset_returns[{i}]") for i, r in enumerate(asset_returns)]
    rfs = (
        [0.0] * n
        if risk_free_returns is None
        else [_check_finite(r, f"risk_free_returns[{i}]") for i, r in enumerate(risk_free_returns)]
    )
    excess_asset = [r - rf for r, rf in zip(rets, rfs, strict=True)]

    # Prefix log-wealth of (1 + excess_asset) for O(1) strictly causal lookback checks.
    # Whenever a window contains an extreme period <= -0.999999, fall back to direct product.
    log_prefix = [0.0] * (n + 1)
    bad_prefix = [0] * (n + 1)
    for i, ex in enumerate(excess_asset):
        if ex <= -0.999999:
            log_prefix[i + 1] = log_prefix[i]
            bad_prefix[i + 1] = bad_prefix[i] + 1
        else:
            log_prefix[i + 1] = log_prefix[i] + math.log1p(ex)
            bad_prefix[i + 1] = bad_prefix[i]

    vols = gates.ewma_volatility(
        rets,
        half_life=ewma_vol_half_life,
        periods_per_year=periods_per_year,
        min_periods=min_vol_periods,
    )
    warmup = max(max(lbs), min_vol_periods)

    cur_w = 0.0
    weights_out: list[float] = []
    turnovers_out: list[float] = []
    gross_out: list[float] = []
    excess_out: list[float] = []

    for t in range(n):
        if t < warmup:
            tgt_w = 0.0
        else:
            pos_votes = 0
            for lb in lbs:
                if bad_prefix[t] == bad_prefix[t - lb]:
                    if log_prefix[t] - log_prefix[t - lb] > 0.0:
                        pos_votes += 1
                else:
                    cum = 1.0
                    for j in range(t - lb, t):
                        cum *= 1.0 + excess_asset[j]
                    if cum > 1.0:
                        pos_votes += 1
            trend_frac = pos_votes / len(lbs)
            prev_vol = vols[t - 1]
            if prev_vol is None or trend_frac == 0.0:
                tgt_w = 0.0
            else:
                raw_w = trend_frac * (target_annual_vol / max(vol_floor_annual, prev_vol))
                tgt_w = min(max_w, max(0.0, raw_w))

        is_exit = full_exit_bypasses_band and tgt_w == 0.0 and cur_w > 0.0
        if t % rebalance_every_n_periods == 0 or is_exit:
            reb = gates.apply_no_trade_band(
                {"asset": cur_w} if cur_w > 0.0 else {},
                {"asset": tgt_w} if tgt_w > 0.0 else {},
                band_abs=no_trade_band_abs,
                full_exit_bypasses_band=full_exit_bypasses_band,
            )
            new_w = reb.weights.get("asset", 0.0)
            to_t = reb.traded_abs
        else:
            new_w = cur_w
            to_t = 0.0

        idle = max(0.0, 1.0 - new_w)
        gross_t = new_w * rets[t] + idle * rfs[t]
        excess_t = gross_t - rfs[t]

        weights_out.append(new_w)
        turnovers_out.append(to_t)
        gross_out.append(gross_t)
        excess_out.append(excess_t)

        # Drift weight for next period.
        denom = 1.0 + gross_t
        cur_w = max(0.0, min(1.0, new_w * (1.0 + rets[t]) / denom)) if denom > 1e-12 else 0.0

    return TsmomSleeveResult(
        dates=clean_dates,
        weights=tuple(weights_out),
        turnovers=tuple(turnovers_out),
        gross_returns=tuple(gross_out),
        excess_returns=tuple(excess_out),
    )


# --- Signal Admission Framework (Protocol §7 & Decision 0030 §3) ---


@dataclass(frozen=True)
class AdmissionSpec:
    """Frozen rules for admitting a candidate signal into the G4 unified model."""

    hypothesis_id: str
    family: str
    role: str
    mode: str  # "marginal_contribution" | "precommitted_pool"
    periods_per_year: float = 252.0
    ewc_nu: int | None = 12
    trials: int = 1
    min_sharpe_improvement: float = 0.05
    min_t_hac_improvement: float = 0.15
    max_drawdown_worsening: float = 0.03
    require_stressed_cost_positive: bool = True
    # Required for `mode == "precommitted_pool"` (Decision 0030 §2-3):
    precommitted_decision_id: str | None = None
    frozen_trial_id: str | None = None
    # Required for `role == "crisis_hedge"`:
    hedge_spec: gates.HedgeSpec | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.hypothesis_id, str) or not self.hypothesis_id.strip():
            raise ValueError("hypothesis_id 不能为空")
        if not isinstance(self.family, str) or not self.family.strip():
            raise ValueError("family 不能为空")
        if self.role not in gates.VALID_ROLES:
            raise ValueError(f"role 必须是 {'/'.join(sorted(gates.VALID_ROLES))} 之一")
        if self.mode not in VALID_ADMISSION_MODES:
            raise ValueError(f"mode 必须是 {'/'.join(sorted(VALID_ADMISSION_MODES))} 之一")
        _check_positive(self.periods_per_year, "periods_per_year")
        if isinstance(self.trials, bool) or self.trials < 1:
            raise ValueError("trials 必须是正整数")
        _check_finite(self.min_sharpe_improvement, "min_sharpe_improvement")
        _check_finite(self.min_t_hac_improvement, "min_t_hac_improvement")
        _check_non_negative(self.max_drawdown_worsening, "max_drawdown_worsening")


@dataclass(frozen=True)
class AdmissionResult:
    """Deterministic verdict of signal admission into the G4 unified model."""

    admitted: bool
    status: str  # "admitted_e2" | "admitted_provisional_pool" | "rejected"
    evidence_level: str  # "E2_provisional" | "E1_provisional_pool" | "E1_rejected"
    mode: str
    hypothesis_id: str
    family: str
    role: str
    failed_checks: tuple[str, ...]
    reasons: tuple[str, ...]
    delta_sharpe_annual: float | None = None
    delta_t_stat_hac: float | None = None
    delta_max_drawdown: float | None = None  # negative = drawdown reduced (improved)
    baseline_sharpe_annual: float | None = None
    augmented_sharpe_annual: float | None = None
    forward_data_inspected: bool = False


def evaluate_signal_admission(
    spec: AdmissionSpec,
    *,
    existing_family_roles: Mapping[str, str],
    existing_hedge_specs: Mapping[str, gates.HedgeSpec] | None = None,
    # Inputs for `mode == "marginal_contribution"`:
    dates: Sequence[date] | None = None,
    baseline_excess_returns: Sequence[float] | None = None,
    augmented_excess_returns: Sequence[float] | None = None,
    augmented_stressed_excess_returns: Sequence[float] | None = None,
    crisis_window_returns: Mapping[str, float] | None = None,
    # Inputs for `mode == "precommitted_pool"` (Decision 0030):
    exploration_net_positive: bool | None = None,
    exploration_stressed_cost_positive: bool | None = None,
    exploration_mechanism_consistent: bool | None = None,
) -> AdmissionResult:
    """Evaluate whether a signal enters the G4 unified model (Protocol §7 & Decision 0030).

    Always enforces anti-role-laundering (`gates.check_role_registration`) first.
    Supports two explicit, non-overlapping admission paths:
    1. `marginal_contribution`: compares baseline vs baseline+candidate on identical dates and
       cost/capital conventions using Gate D (`bartlett_ewc_floor_hac`) metrics (return drivers)
       or frozen `HedgeSpec` crisis-sign & marginal drawdown/Calmar contribution (crisis hedges).
    2. `precommitted_pool`: Decision 0030 §2-3 unconditional G4 pool admission (e.g. `H-0009`),
       verifying frozen decision/trial provenance and exploration-stage sanity checks WITHOUT
       peeking at forward performance; enters as `E1_provisional_pool` pending unified-model
       forward confirmation.
    """
    role_check = gates.check_role_registration(
        family=spec.family,
        role=spec.role,
        existing_family_roles=existing_family_roles,
        existing_hedge_specs=existing_hedge_specs,
        crisis_predictions=None if spec.hedge_spec is None else spec.hedge_spec.crisis_predictions,
        benchmark_portfolio=None
        if spec.hedge_spec is None
        else spec.hedge_spec.benchmark_portfolio,
        hedge_weight=None if spec.hedge_spec is None else spec.hedge_spec.hedge_weight,
        contribution_metric=None
        if spec.hedge_spec is None
        else spec.hedge_spec.contribution_metric,
        contribution_threshold=(
            None if spec.hedge_spec is None else spec.hedge_spec.contribution_threshold
        ),
    )
    if not role_check.passed:
        return AdmissionResult(
            admitted=False,
            status="rejected",
            evidence_level="E1_rejected",
            mode=spec.mode,
            hypothesis_id=spec.hypothesis_id,
            family=spec.family,
            role=spec.role,
            failed_checks=("role_governance",),
            reasons=(role_check.reason,),
        )

    if spec.mode == "precommitted_pool":
        failed: list[str] = []
        reasons: list[str] = []
        if spec.role != "return_driver":
            failed.append("precommitted_role")
            reasons.append("预先承诺池准入仅适用于 return_driver 角色")
        if not spec.precommitted_decision_id or not spec.precommitted_decision_id.strip():
            failed.append("precommitted_decision_id")
            reasons.append("缺少预先承诺决策编号（如 0030）")
        if not spec.frozen_trial_id or not spec.frozen_trial_id.strip():
            failed.append("frozen_trial_id")
            reasons.append("缺少冻结规格所绑定的探索集试验编号（如 T-0006）")
        if exploration_net_positive is not True:
            failed.append("exploration_net_positive")
            reasons.append("探索集扣成本后净收益须为正")
        if spec.require_stressed_cost_positive and exploration_stressed_cost_positive is not True:
            failed.append("exploration_stressed_cost_positive")
            reasons.append("探索集压力成本后净收益须为正")
        if exploration_mechanism_consistent is not True:
            failed.append("exploration_mechanism_consistent")
            reasons.append("探索集机制主预测与推论方向须一致")
        admitted = not failed
        return AdmissionResult(
            admitted=admitted,
            status="admitted_provisional_pool" if admitted else "rejected",
            evidence_level="E1_provisional_pool" if admitted else "E1_rejected",
            mode=spec.mode,
            hypothesis_id=spec.hypothesis_id,
            family=spec.family,
            role=spec.role,
            failed_checks=tuple(failed),
            reasons=tuple(reasons),
            forward_data_inspected=False,
        )

    # mode == "marginal_contribution"
    if dates is None or baseline_excess_returns is None or augmented_excess_returns is None:
        raise ValueError(
            "marginal_contribution 准入必须提供 dates、"
            "baseline_excess_returns 和 augmented_excess_returns"
        )
    _validate_strictly_ascending_dates(dates, "dates")
    n = len(dates)
    if n < 4:
        raise ValueError("准入对比序列至少需要 4 期")
    if len(baseline_excess_returns) != n or len(augmented_excess_returns) != n:
        raise ValueError("baseline_excess_returns、augmented_excess_returns 与 dates 长度必须一致")
    if augmented_stressed_excess_returns is None or len(augmented_stressed_excess_returns) != n:
        raise ValueError("必须提供与 dates 等长的 augmented_stressed_excess_returns")

    base_ev = calibration.evaluate_return_series(
        baseline_excess_returns,
        periods_per_year=spec.periods_per_year,
        trials=spec.trials,
        ewc_nu=spec.ewc_nu,
    )
    aug_ev = calibration.evaluate_return_series(
        augmented_excess_returns,
        periods_per_year=spec.periods_per_year,
        trials=spec.trials,
        ewc_nu=spec.ewc_nu,
    )
    base_cagr, base_mdd, _ = costs.compute_cagr_and_max_drawdown(
        baseline_excess_returns, periods_per_year=spec.periods_per_year
    )
    aug_cagr, aug_mdd, _ = costs.compute_cagr_and_max_drawdown(
        augmented_excess_returns, periods_per_year=spec.periods_per_year
    )

    delta_sr = aug_ev.sharpe_annual - base_ev.sharpe_annual
    delta_t = aug_ev.t_stat_hac - base_ev.t_stat_hac
    delta_mdd = aug_mdd - base_mdd  # positive means drawdown got worse

    failed = []
    reasons = []

    if spec.require_stressed_cost_positive and sum(augmented_stressed_excess_returns) <= 0.0:
        failed.append("stressed_cost_positive")
        reasons.append("加入候选信号后，压力成本累计超额收益不为正")

    if spec.role == "return_driver":
        if delta_sr < spec.min_sharpe_improvement:
            failed.append("min_sharpe_improvement")
            reasons.append(
                f"组合年化净夏普边际提升 {delta_sr:+.3f} < {spec.min_sharpe_improvement:.3f}"
            )
        if delta_t < spec.min_t_hac_improvement:
            failed.append("min_t_hac_improvement")
            reasons.append(f"组合 t_hac 边际提升 {delta_t:+.3f} < {spec.min_t_hac_improvement:.3f}")
        if delta_mdd > spec.max_drawdown_worsening:
            failed.append("max_drawdown_worsening")
            reasons.append(f"最大回撤恶化 {delta_mdd:.2%} > 上限 {spec.max_drawdown_worsening:.2%}")
    else:
        # role == "crisis_hedge" (strictly governed by frozen HedgeSpec)
        if spec.hedge_spec is None:
            raise ValueError("crisis_hedge 准入缺少冻结 hedge_spec")
        hspec = spec.hedge_spec
        if not crisis_window_returns:
            failed.append("crisis_predictions")
            reasons.append("缺少危机期实际收益以核对预设危机符号预测")
        else:
            for crisis_id, expected_sign in hspec.crisis_predictions.items():
                if crisis_id not in crisis_window_returns:
                    failed.append("crisis_predictions")
                    reasons.append(f"缺少危机窗口 {crisis_id} 的实际收益")
                    continue
                actual = _check_finite(crisis_window_returns[crisis_id], f"crisis[{crisis_id}]")
                if (expected_sign > 0 and actual <= 0.0) or (expected_sign < 0 and actual >= 0.0):
                    failed.append("crisis_predictions")
                    reasons.append(
                        f"危机窗口 {crisis_id} 收益 {actual:+.2%} "
                        f"与预设符号 {expected_sign:+d} 相反"
                    )

        metric = hspec.contribution_metric.strip().lower()
        if metric == "max_drawdown_reduction":
            contrib = base_mdd - aug_mdd
        elif metric == "sharpe_improvement":
            contrib = delta_sr
        elif metric == "calmar_improvement":
            base_calmar = base_cagr / max(1e-6, base_mdd)
            aug_calmar = aug_cagr / max(1e-6, aug_mdd)
            contrib = aug_calmar - base_calmar
        else:
            raise ValueError(
                f"不支持的对冲评价指标 {hspec.contribution_metric!r}，"
                "可选：max_drawdown_reduction、sharpe_improvement、calmar_improvement"
            )
        if contrib < hspec.contribution_threshold:
            failed.append("hedge_marginal_contribution")
            reasons.append(
                f"对冲边际贡献 {metric} = {contrib:+.4f} "
                f"< 冻结门槛 {hspec.contribution_threshold:.4f}"
            )

    admitted = not failed
    return AdmissionResult(
        admitted=admitted,
        status="admitted_e2" if admitted else "rejected",
        evidence_level="E2_provisional" if admitted else "E1_rejected",
        mode=spec.mode,
        hypothesis_id=spec.hypothesis_id,
        family=spec.family,
        role=spec.role,
        failed_checks=tuple(dict.fromkeys(failed)),
        reasons=tuple(reasons),
        delta_sharpe_annual=delta_sr,
        delta_t_stat_hac=delta_t,
        delta_max_drawdown=delta_mdd,
        baseline_sharpe_annual=base_ev.sharpe_annual,
        augmented_sharpe_annual=aug_ev.sharpe_annual,
        forward_data_inspected=False,
    )
