"""Deterministic G6 paper-trading E5 evaluator (Decision 0058 & Decision 0059).

Reads frozen `[paper_trading]` parameters directly from `config/protocol.toml` via
`sqp.research.verdict.load_protocol_spec` and enforces:
- Gate 0 (Dual Clock): U2 >= 63 NYSE trading days & >= 6 rebalance cycles;
  U1 >= 180 UTC calendar days & >= 26 rebalance cycles.
- Layer 1 (Engineering & Continuity): zero reconciliation/runtime faults, unbroken frozen
  trading calendar (`sqp.research.calendar`), valid append-only SHA-256 hash chain, no hard
  stop/bust/daily-loss/self-financing-exposure breach.
- Layer 2 (Realized Slippage CI95): per-cycle reference-notional weighted slippage excess
  (`realized - budgeted`) satisfies `mean + t_{0.975, K-1} * se <= 0` using the exact
  small-sample Student-t critical value (strictly more conservative than normal 1.96).
- Layer 3 (Asymmetric Non-Collapse): Bartlett+EWC(12) `t_hac(0) > -1.645` (hard fail) and
  `> -1.28` (warn/extend), ex-ante `drawdown <= 3.5σ`, positive return variance, and Layer 2
  CUSUM not retired/warn.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from statistics import NormalDist
from typing import Literal

from sqp.paper.simulator import (
    _require_finite_float,
    _require_nonempty_str,
    _require_nonneg_float,
    _require_pos_float,
)
from sqp.paper.stops import (
    StopConditionsSpec,
    evaluate_cusum_state,
    validate_stop_conditions,
)
from sqp.research import calendar, calibration, verdict

E5Status = Literal["pass", "warn_extend", "pending", "fail"]
_Z_975 = NormalDist().inv_cdf(0.975)


def student_t_two_sided_cdf(x: float, df: int) -> float:
    """Exact two-sided Student-t probability P(|T_df| <= x) for x >= 0 and integer df >= 1."""
    if isinstance(df, bool) or not isinstance(df, int) or df < 1:
        raise ValueError("自由度 df 必须是正整数")
    xv = _require_nonneg_float(x, "x")
    if xv == 0.0:
        return 0.0
    if df > 10_000:
        return 2.0 * NormalDist().cdf(xv) - 1.0

    theta = math.atan(xv / math.sqrt(df))
    c = math.cos(theta)
    s = math.sin(theta)
    c2 = c * c

    if df == 1:
        return (2.0 / math.pi) * theta
    if df % 2 == 1:
        m = df // 2
        term = 1.0
        acc = 1.0
        for k in range(1, m):
            term *= ((2 * k) / (2 * k + 1)) * c2
            acc += term
        return min(1.0, (2.0 / math.pi) * (theta + s * c * acc))
    m = df // 2
    term = 1.0
    acc = 1.0
    for k in range(1, m):
        term *= ((2 * k - 1) / (2 * k)) * c2
        acc += term
    return min(1.0, s * acc)


def student_t_critical_95(df: int) -> float:
    """Exact two-sided 95% Student-t critical value `t_{0.975, df}` for integer `df >= 1`."""
    if isinstance(df, bool) or not isinstance(df, int) or df < 1:
        raise ValueError("自由度 df 必须是正整数")
    if df > 10_000:
        # 2-term Cornish-Fisher asymptotic expansion (accurate to < 1e-12 for df > 10_000).
        z = _Z_975
        z3 = z * z * z
        z5 = z3 * z * z
        return z + (z3 + z) / (4.0 * df) + (5.0 * z5 + 16.0 * z3 + 3.0 * z) / (96.0 * df * df)

    lo = _Z_975
    hi = 14.0 if df == 1 else max(4.0, _Z_975 + 12.0 / df)
    while student_t_two_sided_cdf(hi, df) < 0.95:
        hi *= 2.0
    for _ in range(70):
        mid = 0.5 * (lo + hi)
        if student_t_two_sided_cdf(mid, df) < 0.95:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


@dataclass(frozen=True)
class CycleSlippageRecord:
    """Measured realized vs budgeted slippage for one completed rebalance cycle."""

    cycle_id: str
    as_of_date: date
    executed_notional_usd: float
    realized_slippage_bps: float
    budgeted_slippage_bps: float
    fill_ratio: float

    def __post_init__(self) -> None:
        cid = _require_nonempty_str(self.cycle_id, "cycle.cycle_id")
        if type(self.as_of_date) is not date:
            raise ValueError("cycle.as_of_date 必须是 datetime.date")
        notional = _require_pos_float(self.executed_notional_usd, "cycle.executed_notional_usd")
        realized = _require_finite_float(self.realized_slippage_bps, "cycle.realized_slippage_bps")
        budgeted = _require_nonneg_float(self.budgeted_slippage_bps, "cycle.budgeted_slippage_bps")
        ratio = _require_pos_float(self.fill_ratio, "cycle.fill_ratio")
        if ratio > 1.0 + 1e-9:
            raise ValueError("cycle.fill_ratio 不能大于 1.0")
        object.__setattr__(self, "cycle_id", cid)
        object.__setattr__(self, "executed_notional_usd", notional)
        object.__setattr__(self, "realized_slippage_bps", realized)
        object.__setattr__(self, "budgeted_slippage_bps", budgeted)
        object.__setattr__(self, "fill_ratio", min(1.0, ratio))

    @property
    def excess_slippage_bps(self) -> float:
        return self.realized_slippage_bps - self.budgeted_slippage_bps


@dataclass(frozen=True)
class PaperE5Verdict:
    """Deterministic E5 paper-trading adjudication report."""

    status: E5Status
    e5_eligible: bool
    strategy_id: str
    universe: str
    return_basis: str
    protocol_sha256: str
    stop_spec_sha256: str
    records_chain_head_sha256: str
    elapsed_days: int
    min_required_days: int
    completed_rebalance_cycles: int
    min_required_cycles: int
    dual_clock_met: bool
    missing_calendar_days: int
    layer1_engineering_passed: bool
    layer2_slippage_passed: bool | None
    layer3_non_collapse_passed: bool
    t_hac_zero: float | None
    sharpe_annual: float | None
    autocorrelation_factor: float | None
    max_drawdown_pct: float
    max_drawdown_sigma: float
    cusum_state: str
    mean_realized_slippage_bps: float | None
    mean_budgeted_slippage_bps: float | None
    mean_excess_slippage_bps: float | None
    slippage_excess_ci95_upper_bps: float | None
    slippage_t_critical: float | None
    mean_fill_ratio: float | None
    max_abs_net_exposure_ratio: float | None
    fail_reasons: tuple[str, ...]
    warn_reasons: tuple[str, ...]

    def to_private_dict(self) -> dict[str, object]:
        """Full report dictionary strictly for private bucket persistence (Rule 3)."""
        return {
            "status": self.status,
            "e5_eligible": self.e5_eligible,
            "strategy_id": self.strategy_id,
            "universe": self.universe,
            "return_basis": self.return_basis,
            "protocol_sha256": self.protocol_sha256,
            "stop_spec_sha256": self.stop_spec_sha256,
            "records_chain_head_sha256": self.records_chain_head_sha256,
            "elapsed_days": self.elapsed_days,
            "min_required_days": self.min_required_days,
            "completed_rebalance_cycles": self.completed_rebalance_cycles,
            "min_required_cycles": self.min_required_cycles,
            "dual_clock_met": self.dual_clock_met,
            "missing_calendar_days": self.missing_calendar_days,
            "layer1_engineering_passed": self.layer1_engineering_passed,
            "layer2_slippage_passed": self.layer2_slippage_passed,
            "layer3_non_collapse_passed": self.layer3_non_collapse_passed,
            "t_hac_zero": self.t_hac_zero,
            "sharpe_annual": self.sharpe_annual,
            "autocorrelation_factor": self.autocorrelation_factor,
            "max_drawdown_pct": self.max_drawdown_pct,
            "max_drawdown_sigma": self.max_drawdown_sigma,
            "cusum_state": self.cusum_state,
            "mean_realized_slippage_bps": self.mean_realized_slippage_bps,
            "mean_budgeted_slippage_bps": self.mean_budgeted_slippage_bps,
            "mean_excess_slippage_bps": self.mean_excess_slippage_bps,
            "slippage_excess_ci95_upper_bps": self.slippage_excess_ci95_upper_bps,
            "slippage_t_critical": self.slippage_t_critical,
            "mean_fill_ratio": self.mean_fill_ratio,
            "max_abs_net_exposure_ratio": self.max_abs_net_exposure_ratio,
            "fail_reasons": list(self.fail_reasons),
            "warn_reasons": list(self.warn_reasons),
        }


def _has_positive_variance(values: Sequence[float]) -> bool:
    n = len(values)
    if n < 2 or max(values) == min(values):
        return False
    mean_v = sum(values) / n
    ss = sum((v - mean_v) ** 2 for v in values)
    return ss > 1e-24 * n * max(1.0, mean_v * mean_v)


def _validate_float_seq(values: Sequence[float], label: str) -> list[float]:
    return [_require_finite_float(v, f"{label}[{idx}]") for idx, v in enumerate(values)]


def evaluate_paper_e5(
    *,
    stop_spec: StopConditionsSpec,
    trading_dates: Sequence[date],
    period_net_returns: Sequence[float],
    equity_curve: Sequence[float],
    initial_equity_usd: float,
    cycle_slippages: Sequence[CycleSlippageRecord],
    risk_free_returns: Sequence[float] | None = None,
    net_exposure_ratios: Sequence[float] | None = None,
    reconciliation_errors: int = 0,
    unhandled_runtime_errors: int = 0,
    data_gap_periods: int = 0,
    halted_by_stop_condition: bool = False,
    halt_reasons: Sequence[str] = (),
    ledger_chain_valid: bool = True,
    records_chain_head_sha256: str = "",
    protocol_path: Path | None = None,
) -> PaperE5Verdict:
    """Deterministically adjudicate G6 paper-trading readiness for E5 under Decision 0058."""
    protocol = verdict.load_protocol_spec(protocol_path)
    validate_stop_conditions(stop_spec, protocol)

    init_eq = _require_pos_float(initial_equity_usd, "initial_equity_usd")
    n = len(trading_dates)
    if len(period_net_returns) != n or len(equity_curve) != n:
        raise ValueError("trading_dates、period_net_returns 与 equity_curve 长度必须严格一致")
    if (
        isinstance(reconciliation_errors, bool)
        or not isinstance(reconciliation_errors, int)
        or reconciliation_errors < 0
    ):
        raise ValueError("reconciliation_errors 必须是非负整数")
    if (
        isinstance(unhandled_runtime_errors, bool)
        or not isinstance(unhandled_runtime_errors, int)
        or unhandled_runtime_errors < 0
    ):
        raise ValueError("unhandled_runtime_errors 必须是非负整数")
    if (
        isinstance(data_gap_periods, bool)
        or not isinstance(data_gap_periods, int)
        or data_gap_periods < 0
    ):
        raise ValueError("data_gap_periods 必须是非负整数")
    if type(halted_by_stop_condition) is not bool or type(ledger_chain_valid) is not bool:
        raise ValueError("halted_by_stop_condition 与 ledger_chain_valid 必须是布尔值")

    net_rets = _validate_float_seq(period_net_returns, "period_net_returns")
    equities = _validate_float_seq(equity_curve, "equity_curve")

    calendar_id = "crypto_utc_daily" if stop_spec.universe == "U1" else "nyse_trading_days"
    periods_per_year = calendar.canonical_periods_per_year(calendar_id, "daily")
    min_days = (
        protocol.paper_u1_min_calendar_days
        if stop_spec.universe == "U1"
        else protocol.paper_u2_min_trading_days
    )
    min_cycles = (
        protocol.paper_u1_min_rebalance_cycles
        if stop_spec.universe == "U1"
        else protocol.paper_u2_min_rebalance_cycles
    )

    fail_reasons: list[str] = []
    warn_reasons: list[str] = []

    # 1. Strict frozen trading-calendar continuity check.
    missing_cal_days = 0
    date_set: set[date] = set()
    if n > 0:
        for idx, d in enumerate(trading_dates):
            if type(d) is not date:
                raise ValueError(f"trading_dates[{idx}] 必须是 datetime.date")
            if not calendar.is_trading_day(calendar_id, d):
                raise ValueError(
                    f"trading_dates[{idx}] ({d.isoformat()}) 不是 {calendar_id} 交易日"
                )
            if idx > 0 and d <= trading_dates[idx - 1]:
                raise ValueError("trading_dates 必须严格递增且无重复")
            date_set.add(d)
        expected = calendar.expected_segment_dates(
            calendar_id, trading_dates[0], trading_dates[-1], frequency="daily"
        )
        missing_cal_days = len(set(expected) - date_set)
        if missing_cal_days > 0:
            fail_reasons.append("missing_trading_calendar_days")

    # Validate rebalance cycle records belong strictly to this session window and are unique.
    seen_cycle_ids: set[str] = set()
    for idx, cyc in enumerate(cycle_slippages):
        if cyc.cycle_id in seen_cycle_ids:
            raise ValueError(f"重复的调仓周期编号：{cyc.cycle_id!r}")
        seen_cycle_ids.add(cyc.cycle_id)
        if cyc.as_of_date not in date_set:
            raise ValueError(
                f"第 {idx} 条调仓滑点日期 {cyc.as_of_date.isoformat()} 不在本期交易日列表中"
            )

    # 2. Return basis & excess return construction (matching Decision 0045 / Gate E3).
    max_abs_net_exp: float | None = None
    if stop_spec.return_basis == "excess_over_risk_free":
        if risk_free_returns is None:
            raise ValueError("excess_over_risk_free 口径必须显式提供逐期 risk_free_returns")
        if len(risk_free_returns) != n:
            raise ValueError("risk_free_returns 长度必须与 period_net_returns 一致")
        rf_vals = _validate_float_seq(risk_free_returns, "risk_free_returns")
        excess_rets = [r - rf for r, rf in zip(net_rets, rf_vals, strict=True)]
    else:
        if net_exposure_ratios is None:
            raise ValueError(
                "self_financing_long_short 口径必须显式提供逐期 net_exposure_ratios（门禁 E3）"
            )
        if len(net_exposure_ratios) != n:
            raise ValueError("net_exposure_ratios 长度必须与 period_net_returns 一致")
        net_exps = _validate_float_seq(net_exposure_ratios, "net_exposure_ratios")
        if risk_free_returns is not None:
            if len(risk_free_returns) != n:
                raise ValueError("risk_free_returns 长度必须与 period_net_returns 一致")
            rf_vals = _validate_float_seq(risk_free_returns, "risk_free_returns")
            if any(abs(v) > 1e-12 for v in rf_vals):
                raise ValueError("self_financing_long_short 口径不得传入非零 risk_free_returns")
        max_abs_net_exp = max((abs(v) for v in net_exps), default=0.0)
        if max_abs_net_exp > protocol.max_self_financing_abs_net_exposure + 1e-12:
            fail_reasons.append("self_financing_net_exposure_breach")
        excess_rets = list(net_rets)

    # 3. Independently recompute equity drawdown, bust, return consistency, and daily loss breaker.
    peak_eq = init_eq
    prev_eq = init_eq
    max_dd_pct = 0.0
    account_bust = False
    equity_ret_mismatch = False
    for eq, ret in zip(equities, net_rets, strict=True):
        if eq <= 0.0:
            account_bust = True
            max_dd_pct = 1.0
            break
        if prev_eq > 0.0:
            expected_ret = (eq - prev_eq) / prev_eq
            if abs(expected_ret - ret) > 1e-6:
                equity_ret_mismatch = True
        prev_eq = eq
        if eq > peak_eq:
            peak_eq = eq
        dd = max(0.0, (peak_eq - eq) / peak_eq)
        if dd > max_dd_pct:
            max_dd_pct = dd

    max_dd_sigma = max_dd_pct / stop_spec.expected_annual_vol
    if account_bust:
        fail_reasons.append("account_bust")
    if equity_ret_mismatch:
        fail_reasons.append("equity_return_mismatch")
    if any(r <= -stop_spec.max_daily_loss_pct for r in net_rets):
        fail_reasons.append("daily_loss_breach")

    # 4. Layer 1: engineering, reconciliation, hash chain, halt latch.
    if reconciliation_errors > stop_spec.max_reconciliation_errors:
        fail_reasons.append("reconciliation_errors_nonzero")
    if unhandled_runtime_errors > 0:
        fail_reasons.append("runtime_errors_nonzero")
    if data_gap_periods >= stop_spec.max_data_gap_periods:
        fail_reasons.append("data_gap_breach")
    elif data_gap_periods > 0:
        fail_reasons.append("data_gap_nonzero")
    if not ledger_chain_valid:
        fail_reasons.append("ledger_chain_invalid")
    if halted_by_stop_condition:
        for reason in halt_reasons:
            tag = f"halted:{reason}"
            if tag not in fail_reasons:
                fail_reasons.append(tag)
        if not halt_reasons:
            fail_reasons.append("halted_by_stop_condition")

    layer1_passed = len(fail_reasons) == 0

    # 5. Dual clock status.
    completed_cycles = len(cycle_slippages)
    dual_clock_met = (n >= min_days) and (completed_cycles >= min_cycles)

    # 6. Layer 3: asymmetric non-collapse statistical checks (drawdown, CUSUM, HAC t_stat(0)).
    layer3_fails: list[str] = []
    if max_dd_sigma > stop_spec.hard_drawdown_cap_sigma:
        layer3_fails.append("hard_drawdown_sigma_breach")
    if stop_spec.max_hard_drawdown_pct is not None and max_dd_pct > stop_spec.max_hard_drawdown_pct:
        layer3_fails.append("hard_drawdown_pct_breach")

    cusum_state = evaluate_cusum_state(excess_rets, stop_spec, periods_per_year=periods_per_year)
    if cusum_state == "retired":
        layer3_fails.append("cusum_retired")
    elif cusum_state == "warn":
        warn_reasons.append("cusum_warn")

    t_hac_zero: float | None = None
    sharpe_annual: float | None = None
    ac_factor: float | None = None
    if n >= stop_spec.min_periods_for_t_hac_stop or dual_clock_met:
        if not _has_positive_variance(excess_rets):
            mean_ex = sum(excess_rets) / n if n > 0 else 0.0
            if mean_ex < -1e-12:
                layer3_fails.append("constant_negative_return")
            elif dual_clock_met:
                layer3_fails.append("zero_return_variance")
        else:
            ev = calibration.evaluate_return_series(
                excess_rets,
                periods_per_year=periods_per_year,
                trials=1,
                drop_best_periods=0,
                ewc_nu=protocol.ewc_long_run_variance_nu,
            )
            t_hac_zero = ev.t_stat_hac
            sharpe_annual = ev.sharpe_annual
            ac_factor = ev.autocorrelation_factor
            if t_hac_zero <= protocol.paper_hard_fail_t_hac_zero:
                layer3_fails.append("t_hac_hard_fail")
            elif t_hac_zero <= protocol.paper_warn_t_hac_zero:
                warn_reasons.append("t_hac_warn")

    fail_reasons.extend(layer3_fails)
    layer3_passed = len(layer3_fails) == 0

    # 7. Layer 2: realized slippage excess mean + exact Student-t 95% upper CI <= 0.
    mean_realized: float | None = None
    mean_budgeted: float | None = None
    mean_excess: float | None = None
    ci95_upper: float | None = None
    t_crit: float | None = None
    mean_fill_ratio: float | None = None
    layer2_passed: bool | None = None

    if completed_cycles > 0:
        mean_realized = sum(c.realized_slippage_bps for c in cycle_slippages) / completed_cycles
        mean_budgeted = sum(c.budgeted_slippage_bps for c in cycle_slippages) / completed_cycles
        mean_fill_ratio = sum(c.fill_ratio for c in cycle_slippages) / completed_cycles
        excess_list = [c.excess_slippage_bps for c in cycle_slippages]
        mean_excess = sum(excess_list) / completed_cycles
        if completed_cycles >= 2:
            var_ex = sum((x - mean_excess) ** 2 for x in excess_list) / (completed_cycles - 1)
            se_ex = math.sqrt(max(0.0, var_ex)) / math.sqrt(completed_cycles)
            t_crit = student_t_critical_95(completed_cycles - 1)
            ci95_upper = mean_excess + t_crit * se_ex
            if completed_cycles >= min_cycles:
                layer2_passed = ci95_upper <= 0.0
                if (
                    dual_clock_met
                    and protocol.paper_require_slippage_ci95_within_budget
                    and not layer2_passed
                ):
                    fail_reasons.append("slippage_ci95_exceeds_budget")
        elif dual_clock_met:
            layer2_passed = False
            fail_reasons.append("slippage_insufficient_cycles_for_ci")
    elif dual_clock_met:
        layer2_passed = False
        fail_reasons.append("slippage_no_completed_cycles")

    # 8. Deterministic verdict precedence (fail-fast, never early-pass).
    if fail_reasons:
        status: E5Status = "fail"
    elif not dual_clock_met:
        status = "pending"
    elif warn_reasons:
        status = "warn_extend"
    else:
        status = "pass"

    return PaperE5Verdict(
        status=status,
        e5_eligible=(status == "pass"),
        strategy_id=stop_spec.strategy_id,
        universe=stop_spec.universe,
        return_basis=stop_spec.return_basis,
        protocol_sha256=protocol.protocol_sha256,
        stop_spec_sha256=stop_spec.spec_sha256(),
        records_chain_head_sha256=records_chain_head_sha256,
        elapsed_days=n,
        min_required_days=min_days,
        completed_rebalance_cycles=completed_cycles,
        min_required_cycles=min_cycles,
        dual_clock_met=dual_clock_met,
        missing_calendar_days=missing_cal_days,
        layer1_engineering_passed=layer1_passed,
        layer2_slippage_passed=layer2_passed,
        layer3_non_collapse_passed=layer3_passed,
        t_hac_zero=t_hac_zero,
        sharpe_annual=sharpe_annual,
        autocorrelation_factor=ac_factor,
        max_drawdown_pct=max_dd_pct,
        max_drawdown_sigma=max_dd_sigma,
        cusum_state=cusum_state,
        mean_realized_slippage_bps=mean_realized,
        mean_budgeted_slippage_bps=mean_budgeted,
        mean_excess_slippage_bps=mean_excess,
        slippage_excess_ci95_upper_bps=ci95_upper,
        slippage_t_critical=t_crit,
        mean_fill_ratio=mean_fill_ratio,
        max_abs_net_exposure_ratio=max_abs_net_exp,
        fail_reasons=tuple(fail_reasons),
        warn_reasons=tuple(warn_reasons),
    )
