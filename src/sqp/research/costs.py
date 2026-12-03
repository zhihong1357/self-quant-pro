"""Dual-end realistic transaction cost, tax, and capacity-curve engine (Decision 0009, 0044).

Pure deterministic math with zero I/O and zero new external dependencies (stdlib +
`sqp.research.calibration`). Designed for both:
- U1 (Binance USDT-M perpetuals): taker/maker fees, half-spread, square-root market impact,
  funding carry, and ADV participation ceiling;
- U2 (IBKR Pro US-listed ETFs): exact Tiered (`$0.0035/sh`, min `$0.35`, max 1%) and Fixed
  (`$0.005/sh`, min `$1.00`, max 1%) commission schedules, half-spread, square-root impact,
  optional index-proxy TER, non-US dividend withholding tax (`0%` vs `30%`), and 0-3M
  Treasury idle-cash parking.

Fixed-AUM capacity convention:
Each point `capital_usd` on a capacity curve evaluates every period's trade notional as
`capital_usd * |weight_delta|` (steady-state capacity at candidate AUM `capital_usd`) so
long-horizon compounding does not confound small-capital commission drag with late-sample
equity growth. Every point computes both 1x base and stressed (default 2x) cost curves and
evaluates Gate D (`bartlett_ewc_floor_hac`, `ewc_nu = 12`) risk-adjusted metrics.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace

from sqp.research import calibration

DEFAULT_CAPITAL_GRID_USD: tuple[float, ...] = (
    1_000.0,
    3_000.0,
    10_000.0,
    30_000.0,
    100_000.0,
    300_000.0,
    1_000_000.0,
    3_000_000.0,
    10_000_000.0,
    50_000_000.0,
)


def _check_finite(value: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{label} 必须是有限数字")
    return float(value)


def _check_non_negative(value: float, label: str) -> float:
    v = _check_finite(value, label)
    if v < 0.0:
        raise ValueError(f"{label} 不能为负数")
    return v


def _check_positive(value: float, label: str) -> float:
    v = _check_finite(value, label)
    if v <= 0.0:
        raise ValueError(f"{label} 必须是正数")
    return v


@dataclass(frozen=True)
class CryptoCostModel:
    """U1 Binance USDT-M perpetual execution cost model (Decision 0026: taker default)."""

    taker_fee_bps: float = 5.0
    maker_fee_bps: float = 2.0
    use_maker: bool = False
    half_spread_bps: float = 2.0
    impact_coeff: float = 0.15
    max_adv_participation: float = 0.05
    min_trade_notional_usd: float = 10.0

    def __post_init__(self) -> None:
        _check_non_negative(self.taker_fee_bps, "taker_fee_bps")
        _check_non_negative(self.maker_fee_bps, "maker_fee_bps")
        if type(self.use_maker) is not bool:
            raise ValueError("use_maker 必须是布尔值")
        _check_non_negative(self.half_spread_bps, "half_spread_bps")
        _check_non_negative(self.impact_coeff, "impact_coeff")
        part = _check_positive(self.max_adv_participation, "max_adv_participation")
        if part > 1.0:
            raise ValueError("max_adv_participation 不能超过 1.0")
        _check_non_negative(self.min_trade_notional_usd, "min_trade_notional_usd")

    @property
    def name(self) -> str:
        tier = "maker" if self.use_maker else "taker"
        return f"u1_binance_um_{tier}"

    @property
    def dividend_withholding_tax_rate(self) -> float:
        return 0.0

    @property
    def park_idle_cash(self) -> bool:
        return False

    def holding_drag_per_period(self, periods_per_year: float) -> float:
        _check_positive(periods_per_year, "periods_per_year")
        return 0.0

    def leg_cost_usd(
        self,
        notional_usd: float,
        *,
        daily_vol: float,
        adv_usd: float,
        share_price_usd: float = 1.0,
        cost_multiplier: float = 1.0,
    ) -> tuple[float, bool, bool]:
        """Return `(cost_usd, participation_breached, below_min_notional)` for one trade leg."""
        del share_price_usd  # Unused for perpetual contracts priced in USDT notional.
        notional = _check_non_negative(notional_usd, "notional_usd")
        vol = _check_non_negative(daily_vol, "daily_vol")
        adv = _check_positive(adv_usd, "adv_usd")
        mult = _check_non_negative(cost_multiplier, "cost_multiplier")
        if notional == 0.0:
            return 0.0, False, False

        fee_bps = self.maker_fee_bps if self.use_maker else self.taker_fee_bps
        participation = notional / adv
        breached = participation > self.max_adv_participation
        below_min = notional < self.min_trade_notional_usd
        linear_frac = (fee_bps + self.half_spread_bps) * 1e-4
        impact_frac = self.impact_coeff * vol * math.sqrt(participation)
        cost = notional * (linear_frac + impact_frac) * mult
        return cost, breached, below_min


@dataclass(frozen=True)
class EtfCostModel:
    """U2 IBKR Pro US-listed ETF cost, tax, and idle-cash model (Decision 0034, 0044).

    Note on `annual_expense_ratio`:
    Real ETF total-return series (NAV / dividend-adjusted close) are ALREADY net of the fund's
    internal expense ratio (TER), so `annual_expense_ratio` defaults to `0.0` to avoid double
    counting. When evaluating synthetic index proxies (e.g. Kenneth French or Treasury curves),
    set `annual_expense_ratio` explicitly (e.g. `0.0010` = 10 bps/yr).

    Note on non-US dividend withholding tax:
    US equity/ETF dividends paid to non-US residents without a tax treaty incur 30% withholding
    (`dividend_withholding_tax_rate = 0.30`). Idle cash parked in 0-3M US Treasury bills / T-bill
    interest qualifies for the US portfolio-interest exemption (0% NRA withholding).
    """

    commission_plan: str = "ibkr_pro_tiered"
    per_share_usd: float = 0.0035
    min_commission_usd: float = 0.35
    max_commission_pct: float = 0.01
    half_spread_bps: float = 1.5
    impact_coeff: float = 0.15
    max_adv_participation: float = 0.05
    annual_expense_ratio: float = 0.0
    dividend_yield_annual: float = 0.014
    dividend_withholding_tax_rate: float = 0.30
    min_trade_notional_usd: float = 1.0
    park_idle_cash: bool = True

    def __post_init__(self) -> None:
        if self.commission_plan not in ("ibkr_pro_tiered", "ibkr_pro_fixed", "custom"):
            raise ValueError(
                "commission_plan 必须是 'ibkr_pro_tiered'、'ibkr_pro_fixed' 或 'custom'"
            )
        _check_non_negative(self.per_share_usd, "per_share_usd")
        _check_non_negative(self.min_commission_usd, "min_commission_usd")
        max_pct = _check_non_negative(self.max_commission_pct, "max_commission_pct")
        if max_pct > 1.0:
            raise ValueError("max_commission_pct 不能超过 1.0")
        _check_non_negative(self.half_spread_bps, "half_spread_bps")
        _check_non_negative(self.impact_coeff, "impact_coeff")
        part = _check_positive(self.max_adv_participation, "max_adv_participation")
        if part > 1.0:
            raise ValueError("max_adv_participation 不能超过 1.0")
        _check_non_negative(self.annual_expense_ratio, "annual_expense_ratio")
        _check_non_negative(self.dividend_yield_annual, "dividend_yield_annual")
        tax = _check_non_negative(
            self.dividend_withholding_tax_rate, "dividend_withholding_tax_rate"
        )
        if tax > 1.0:
            raise ValueError("dividend_withholding_tax_rate 不能超过 1.0")
        _check_non_negative(self.min_trade_notional_usd, "min_trade_notional_usd")
        if type(self.park_idle_cash) is not bool:
            raise ValueError("park_idle_cash 必须是布尔值")

    @classmethod
    def ibkr_pro_tiered(
        cls,
        *,
        dividend_withholding_tax_rate: float = 0.30,
        annual_expense_ratio: float = 0.0,
        half_spread_bps: float = 1.5,
        dividend_yield_annual: float = 0.014,
        park_idle_cash: bool = True,
    ) -> EtfCostModel:
        """IBKR Pro Tiered US ETF pricing ($0.0035/share, min $0.35, max 1% of trade value)."""
        return cls(
            commission_plan="ibkr_pro_tiered",
            per_share_usd=0.0035,
            min_commission_usd=0.35,
            max_commission_pct=0.01,
            half_spread_bps=half_spread_bps,
            annual_expense_ratio=annual_expense_ratio,
            dividend_yield_annual=dividend_yield_annual,
            dividend_withholding_tax_rate=dividend_withholding_tax_rate,
            park_idle_cash=park_idle_cash,
        )

    @classmethod
    def ibkr_pro_fixed(
        cls,
        *,
        dividend_withholding_tax_rate: float = 0.30,
        annual_expense_ratio: float = 0.0,
        half_spread_bps: float = 1.5,
        dividend_yield_annual: float = 0.014,
        park_idle_cash: bool = True,
    ) -> EtfCostModel:
        """IBKR Pro Fixed US ETF pricing ($0.005/share, min $1.00, max 1% of trade value)."""
        return cls(
            commission_plan="ibkr_pro_fixed",
            per_share_usd=0.005,
            min_commission_usd=1.00,
            max_commission_pct=0.01,
            half_spread_bps=half_spread_bps,
            annual_expense_ratio=annual_expense_ratio,
            dividend_yield_annual=dividend_yield_annual,
            dividend_withholding_tax_rate=dividend_withholding_tax_rate,
            park_idle_cash=park_idle_cash,
        )

    def with_tax_rate(self, rate: float) -> EtfCostModel:
        """Return a copy with a different dividend withholding tax rate (e.g. 0.0 vs 0.30)."""
        return replace(self, dividend_withholding_tax_rate=rate)

    @property
    def name(self) -> str:
        pct = round(self.dividend_withholding_tax_rate * 100)
        return f"u2_{self.commission_plan}_tax{pct}pct"

    def holding_drag_per_period(self, periods_per_year: float) -> float:
        ppy = _check_positive(periods_per_year, "periods_per_year")
        annual_drag = (
            self.annual_expense_ratio
            + self.dividend_yield_annual * self.dividend_withholding_tax_rate
        )
        return annual_drag / ppy

    def leg_cost_usd(
        self,
        notional_usd: float,
        *,
        daily_vol: float,
        adv_usd: float,
        share_price_usd: float = 100.0,
        cost_multiplier: float = 1.0,
    ) -> tuple[float, bool, bool]:
        """Return `(cost_usd, participation_breached, below_min_notional)` for one ETF trade leg."""
        notional = _check_non_negative(notional_usd, "notional_usd")
        vol = _check_non_negative(daily_vol, "daily_vol")
        adv = _check_positive(adv_usd, "adv_usd")
        px = _check_positive(share_price_usd, "share_price_usd")
        mult = _check_non_negative(cost_multiplier, "cost_multiplier")
        if notional == 0.0:
            return 0.0, False, False

        shares = notional / px
        raw_comm = max(self.min_commission_usd, shares * self.per_share_usd)
        commission = min(raw_comm, self.max_commission_pct * notional)

        participation = notional / adv
        breached = participation > self.max_adv_participation
        below_min = notional < self.min_trade_notional_usd
        spread_frac = self.half_spread_bps * 1e-4
        impact_frac = self.impact_coeff * vol * math.sqrt(participation)
        cost = (commission + notional * (spread_frac + impact_frac)) * mult
        return cost, breached, below_min


CostModel = CryptoCostModel | EtfCostModel


@dataclass(frozen=True)
class TradeLeg:
    """Single asset rebalance leg within one evaluation period."""

    weight_delta: float
    adv_usd: float
    daily_vol: float
    share_price_usd: float = 100.0

    def __post_init__(self) -> None:
        _check_finite(self.weight_delta, "weight_delta")
        _check_positive(self.adv_usd, "adv_usd")
        _check_non_negative(self.daily_vol, "daily_vol")
        _check_positive(self.share_price_usd, "share_price_usd")


@dataclass(frozen=True)
class PeriodExecution:
    """Per-period portfolio gross return, exposure split, funding, RF, and trade legs."""

    gross_return: float
    invested_weight: float
    idle_cash_weight: float = 0.0
    risk_free_return: float = 0.0
    funding_return: float = 0.0
    legs: tuple[TradeLeg, ...] = ()

    def __post_init__(self) -> None:
        _check_finite(self.gross_return, "gross_return")
        _check_non_negative(self.invested_weight, "invested_weight")
        _check_non_negative(self.idle_cash_weight, "idle_cash_weight")
        _check_finite(self.risk_free_return, "risk_free_return")
        _check_finite(self.funding_return, "funding_return")


@dataclass(frozen=True)
class CostSimulationResult:
    """Full per-period cost decomposition at one candidate AUM and execution multiplier."""

    capital_usd: float
    cost_multiplier: float
    net_total_returns: tuple[float, ...]
    net_excess_returns: tuple[float, ...]
    exec_cost_returns: tuple[float, ...]
    holding_drag_returns: tuple[float, ...]
    idle_cash_returns: tuple[float, ...]
    turnovers: tuple[float, ...]
    participation_breached_periods: int
    below_min_notional_legs: int


def simulate_cost_adjusted_returns(
    executions: Sequence[PeriodExecution],
    cost_model: CostModel,
    *,
    capital_usd: float,
    periods_per_year: float,
    cost_multiplier: float = 1.0,
) -> CostSimulationResult:
    """Apply per-leg execution costs, holding drag, and idle-cash parking at `capital_usd`.

    `cost_multiplier` scales execution friction (commissions + spread + market impact) while
    statutory withholding tax and TER remain at their structural 1x values.
    """
    if len(executions) < 4:
        raise ValueError("executions 至少需要 4 期数据")
    cap = _check_positive(capital_usd, "capital_usd")
    ppy = _check_positive(periods_per_year, "periods_per_year")
    mult = _check_non_negative(cost_multiplier, "cost_multiplier")
    hold_rate = cost_model.holding_drag_per_period(ppy)

    net_total: list[float] = []
    net_excess: list[float] = []
    exec_costs: list[float] = []
    hold_drags: list[float] = []
    idle_rets: list[float] = []
    turnovers: list[float] = []
    breached_periods = 0
    below_min_legs = 0

    for item in executions:
        period_cost_usd = 0.0
        period_turnover = 0.0
        period_breached = False
        for leg in item.legs:
            abs_dw = abs(leg.weight_delta)
            if abs_dw == 0.0:
                continue
            period_turnover += abs_dw
            notional = cap * abs_dw
            leg_usd, breached, below_min = cost_model.leg_cost_usd(
                notional,
                daily_vol=leg.daily_vol,
                adv_usd=leg.adv_usd,
                share_price_usd=leg.share_price_usd,
                cost_multiplier=mult,
            )
            period_cost_usd += leg_usd
            if breached:
                period_breached = True
            if below_min:
                below_min_legs += 1

        if period_breached:
            breached_periods += 1

        exec_frac = period_cost_usd / cap
        hold_frac = item.invested_weight * hold_rate
        idle_frac = (
            item.idle_cash_weight * item.risk_free_return if cost_model.park_idle_cash else 0.0
        )
        tot_ret = item.gross_return + item.funding_return + idle_frac - exec_frac - hold_frac
        exc_ret = tot_ret - item.risk_free_return

        net_total.append(tot_ret)
        net_excess.append(exc_ret)
        exec_costs.append(exec_frac)
        hold_drags.append(hold_frac)
        idle_rets.append(idle_frac)
        turnovers.append(period_turnover)

    return CostSimulationResult(
        capital_usd=cap,
        cost_multiplier=mult,
        net_total_returns=tuple(net_total),
        net_excess_returns=tuple(net_excess),
        exec_cost_returns=tuple(exec_costs),
        holding_drag_returns=tuple(hold_drags),
        idle_cash_returns=tuple(idle_rets),
        turnovers=tuple(turnovers),
        participation_breached_periods=breached_periods,
        below_min_notional_legs=below_min_legs,
    )


def compute_cagr_and_max_drawdown(
    returns: Sequence[float],
    *,
    periods_per_year: float,
) -> tuple[float, float, float]:
    """Compute `(cagr, max_drawdown, annual_vol)` safely from per-period simple returns."""
    n = len(returns)
    if n < 2:
        raise ValueError("returns 至少需要 2 期")
    ppy = _check_positive(periods_per_year, "periods_per_year")

    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    wiped_out = False
    vals: list[float] = []
    for r_raw in returns:
        r = _check_finite(r_raw, "return")
        vals.append(r)
        if not wiped_out:
            equity *= 1.0 + r
            if equity <= 0.0:
                equity = 0.0
                max_dd = 1.0
                wiped_out = True
            else:
                if equity > peak:
                    peak = equity
                dd = 1.0 - equity / peak
                if dd > max_dd:
                    max_dd = dd

    years = n / ppy
    cagr = -1.0 if wiped_out else (equity ** (1.0 / years) - 1.0)
    mean = sum(vals) / n
    var = sum((v - mean) ** 2 for v in vals) / (n - 1)
    ann_vol = math.sqrt(max(0.0, var)) * math.sqrt(ppy)
    return cagr, max_dd, ann_vol


@dataclass(frozen=True)
class CapacityPoint:
    """Base (1x) and stressed (e.g. 2x) performance & friction metrics at one AUM."""

    capital_usd: float
    cagr: float
    annual_vol: float
    max_drawdown: float
    sharpe_annual: float
    t_stat_hac: float
    dsr_hac: float
    autocorrelation_factor: float
    avg_annual_turnover: float
    avg_annual_exec_cost_drag: float
    avg_annual_holding_drag: float
    participation_breach_fraction: float
    below_min_notional_legs: int
    stressed_cost_multiplier: float
    stressed_sharpe_annual: float
    stressed_cagr: float
    stressed_cumulative_return: float
    viable: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "capital_usd": self.capital_usd,
            "cagr": round(self.cagr, 6),
            "annual_vol": round(self.annual_vol, 6),
            "max_drawdown": round(self.max_drawdown, 6),
            "sharpe_annual": round(self.sharpe_annual, 6),
            "t_stat_hac": round(self.t_stat_hac, 6),
            "dsr_hac": round(self.dsr_hac, 6),
            "autocorrelation_factor": round(self.autocorrelation_factor, 6),
            "avg_annual_turnover": round(self.avg_annual_turnover, 6),
            "avg_annual_exec_cost_drag": round(self.avg_annual_exec_cost_drag, 6),
            "avg_annual_holding_drag": round(self.avg_annual_holding_drag, 6),
            "participation_breach_fraction": round(self.participation_breach_fraction, 6),
            "below_min_notional_legs": self.below_min_notional_legs,
            "stressed_cost_multiplier": self.stressed_cost_multiplier,
            "stressed_sharpe_annual": round(self.stressed_sharpe_annual, 6),
            "stressed_cagr": round(self.stressed_cagr, 6),
            "stressed_cumulative_return": round(self.stressed_cumulative_return, 6),
            "viable": self.viable,
        }


@dataclass(frozen=True)
class CapacityCurve:
    """Decision 0009 & protocol §8 capacity curve answering 'at what capital does edge live?'."""

    label: str
    cost_model_name: str
    dividend_withholding_tax_rate: float
    stressed_cost_multiplier: float
    sharpe_floor_used: float
    peak_sharpe_annual: float
    peak_capital_usd: float | None
    min_viable_capital_usd: float | None
    optimal_capital_range_usd: tuple[float, float] | None
    max_capacity_usd: float | None
    points: tuple[CapacityPoint, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "label": self.label,
            "cost_model_name": self.cost_model_name,
            "dividend_withholding_tax_rate": self.dividend_withholding_tax_rate,
            "stressed_cost_multiplier": self.stressed_cost_multiplier,
            "sharpe_floor_used": round(self.sharpe_floor_used, 6),
            "peak_sharpe_annual": round(self.peak_sharpe_annual, 6),
            "peak_capital_usd": self.peak_capital_usd,
            "min_viable_capital_usd": self.min_viable_capital_usd,
            "optimal_capital_range_usd": (
                None
                if self.optimal_capital_range_usd is None
                else [self.optimal_capital_range_usd[0], self.optimal_capital_range_usd[1]]
            ),
            "max_capacity_usd": self.max_capacity_usd,
            "points": [p.to_dict() for p in self.points],
        }

    def format_markdown(self) -> str:
        """Render a human-readable capacity table for private-bucket research reports."""
        header = (
            "| 资金规模 (USD) | 年化收益 | 净夏普 | t_hac | 最大回撤 | 年化执行成本 "
            "| 年化税/费拖累 "
            f"| {self.stressed_cost_multiplier:g}x成本夏普 | 参与率超限 | 可行 |\n"
            "|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---:|"
        )
        rows = [header]
        for p in self.points:
            rows.append(
                f"| ${p.capital_usd:,.0f} | {p.cagr:.2%} | {p.sharpe_annual:.2f} | "
                f"{p.t_stat_hac:.2f} | {p.max_drawdown:.2%} | {p.avg_annual_exec_cost_drag:.2%} | "
                f"{p.avg_annual_holding_drag:.2%} | {p.stressed_sharpe_annual:.2f} | "
                f"{p.participation_breach_fraction:.1%} | {'是' if p.viable else '否'} |"
            )
        if self.optimal_capital_range_usd is None:
            opt_txt = "无"
        else:
            lo_opt, hi_opt = self.optimal_capital_range_usd
            opt_txt = f"${lo_opt:,.0f} – ${hi_opt:,.0f}"
        min_txt = (
            "无" if self.min_viable_capital_usd is None else f"${self.min_viable_capital_usd:,.0f}"
        )
        max_txt = "无" if self.max_capacity_usd is None else f"${self.max_capacity_usd:,.0f}"
        summary = f"最小可行本金：{min_txt}｜最佳资金区间：{opt_txt}｜最大容量上限：{max_txt}"
        return "\n".join([*rows, "", summary])


def build_capacity_curve(
    executions: Sequence[PeriodExecution],
    cost_model: CostModel,
    *,
    periods_per_year: float,
    capital_grid_usd: Sequence[float] = DEFAULT_CAPITAL_GRID_USD,
    stressed_cost_multiplier: float = 2.0,
    trials: int = 1,
    ewc_nu: int | None = 12,
    sharpe_hurdle: float | None = None,
    optimal_retention_ratio: float = 0.90,
    capacity_ceiling_sharpe_fraction: float = 0.50,
    max_participation_breach_fraction: float = 0.0,
    label: str = "",
) -> CapacityCurve:
    """Evaluate base (1x) and stressed (e.g. 2x) net metrics across `capital_grid_usd`.

    Landmarks (Decision 0009 & protocol §8):
    - `sharpe_floor_used`: `capacity_ceiling_sharpe_fraction * sharpe_hurdle` when an explicit
      E2 `sharpe_hurdle` is provided, otherwise `capacity_ceiling_sharpe_fraction * peak_sharpe`.
    - A grid point is `viable` iff `sharpe_annual > 0`, `sharpe_annual >= sharpe_floor_used`,
      `stressed_cumulative_return > 0`, and participation breaches stay within cap.
    - `min_viable_capital_usd`: smallest viable capital (left floor, governed by fixed fees).
    - `max_capacity_usd`: largest viable capital (right ceiling, governed by market impact & ADV).
    - `optimal_capital_range_usd`: `(lo, hi)` spanning viable grid points achieving at least
      `optimal_retention_ratio * peak_sharpe_annual`.
    """
    if len(executions) < 4:
        raise ValueError("executions 至少需要 4 期数据")
    if not capital_grid_usd:
        raise ValueError("capital_grid_usd 不能为空")
    ppy = _check_positive(periods_per_year, "periods_per_year")
    stress_mult = _check_positive(stressed_cost_multiplier, "stressed_cost_multiplier")
    if stress_mult < 1.0:
        raise ValueError("stressed_cost_multiplier 不能小于 1.0")
    if isinstance(trials, bool) or not isinstance(trials, int) or trials < 1:
        raise ValueError("trials 必须是正整数")
    if not (0.0 < optimal_retention_ratio <= 1.0):
        raise ValueError("optimal_retention_ratio 必须在 (0, 1] 之间")
    if not (0.0 < capacity_ceiling_sharpe_fraction <= 1.0):
        raise ValueError("capacity_ceiling_sharpe_fraction 必须在 (0, 1] 之间")
    if not (0.0 <= max_participation_breach_fraction <= 1.0):
        raise ValueError("max_participation_breach_fraction 必须在 [0, 1] 之间")
    if sharpe_hurdle is not None:
        _check_positive(sharpe_hurdle, "sharpe_hurdle")

    grid = sorted({_check_positive(c, "capital_grid_usd 项") for c in capital_grid_usd})
    n = len(executions)

    raw_rows: list[dict[str, object]] = []
    for cap in grid:
        base_sim = simulate_cost_adjusted_returns(
            executions,
            cost_model,
            capital_usd=cap,
            periods_per_year=ppy,
            cost_multiplier=1.0,
        )
        stress_sim = simulate_cost_adjusted_returns(
            executions,
            cost_model,
            capital_usd=cap,
            periods_per_year=ppy,
            cost_multiplier=stress_mult,
        )
        base_eval = calibration.evaluate_return_series(
            base_sim.net_excess_returns,
            periods_per_year=ppy,
            trials=trials,
            ewc_nu=ewc_nu,
        )
        stress_eval = calibration.evaluate_return_series(
            stress_sim.net_excess_returns,
            periods_per_year=ppy,
            trials=trials,
            ewc_nu=ewc_nu,
        )
        cagr, max_dd, ann_vol = compute_cagr_and_max_drawdown(
            base_sim.net_total_returns, periods_per_year=ppy
        )
        stress_cagr, _, _ = compute_cagr_and_max_drawdown(
            stress_sim.net_total_returns, periods_per_year=ppy
        )
        raw_rows.append(
            {
                "capital_usd": cap,
                "cagr": cagr,
                "annual_vol": ann_vol,
                "max_drawdown": max_dd,
                "sharpe_annual": base_eval.sharpe_annual,
                "t_stat_hac": base_eval.t_stat_hac,
                "dsr_hac": base_eval.dsr_hac,
                "autocorrelation_factor": base_eval.autocorrelation_factor,
                "avg_annual_turnover": (sum(base_sim.turnovers) / n) * ppy,
                "avg_annual_exec_cost_drag": (sum(base_sim.exec_cost_returns) / n) * ppy,
                "avg_annual_holding_drag": (sum(base_sim.holding_drag_returns) / n) * ppy,
                "participation_breach_fraction": base_sim.participation_breached_periods / n,
                "below_min_notional_legs": base_sim.below_min_notional_legs,
                "stressed_sharpe_annual": stress_eval.sharpe_annual,
                "stressed_cagr": stress_cagr,
                "stressed_cumulative_return": sum(stress_sim.net_excess_returns),
            }
        )

    # Determine peak Sharpe among ADV-compliant points (or all points if none comply).
    adv_ok = [
        r
        for r in raw_rows
        if float(r["participation_breach_fraction"]) <= max_participation_breach_fraction
    ]
    peak_pool = adv_ok if adv_ok else raw_rows
    best_row = max(peak_pool, key=lambda r: float(r["sharpe_annual"]))
    peak_sharpe = float(best_row["sharpe_annual"])
    peak_cap = float(best_row["capital_usd"]) if peak_sharpe > 0.0 else None

    if sharpe_hurdle is not None:
        sharpe_floor = capacity_ceiling_sharpe_fraction * float(sharpe_hurdle)
    else:
        sharpe_floor = capacity_ceiling_sharpe_fraction * max(0.0, peak_sharpe)

    points: list[CapacityPoint] = []
    for r in raw_rows:
        sr = float(r["sharpe_annual"])
        stress_cum = float(r["stressed_cumulative_return"])
        part_frac = float(r["participation_breach_fraction"])
        viable = (
            sr > 0.0
            and sr >= sharpe_floor
            and stress_cum > 0.0
            and part_frac <= max_participation_breach_fraction
        )
        points.append(
            CapacityPoint(
                capital_usd=float(r["capital_usd"]),
                cagr=float(r["cagr"]),
                annual_vol=float(r["annual_vol"]),
                max_drawdown=float(r["max_drawdown"]),
                sharpe_annual=sr,
                t_stat_hac=float(r["t_stat_hac"]),
                dsr_hac=float(r["dsr_hac"]),
                autocorrelation_factor=float(r["autocorrelation_factor"]),
                avg_annual_turnover=float(r["avg_annual_turnover"]),
                avg_annual_exec_cost_drag=float(r["avg_annual_exec_cost_drag"]),
                avg_annual_holding_drag=float(r["avg_annual_holding_drag"]),
                participation_breach_fraction=part_frac,
                below_min_notional_legs=int(r["below_min_notional_legs"]),
                stressed_cost_multiplier=stress_mult,
                stressed_sharpe_annual=float(r["stressed_sharpe_annual"]),
                stressed_cagr=float(r["stressed_cagr"]),
                stressed_cumulative_return=stress_cum,
                viable=viable,
            )
        )

    viable_pts = [p for p in points if p.viable]
    if viable_pts:
        min_viable = viable_pts[0].capital_usd
        max_cap = viable_pts[-1].capital_usd
        best_viable_sr = max(p.sharpe_annual for p in viable_pts)
        opt_cut = best_viable_sr * optimal_retention_ratio
        opt_pts = [p for p in viable_pts if p.sharpe_annual >= opt_cut - 1e-12]
        opt_range: tuple[float, float] | None = (opt_pts[0].capital_usd, opt_pts[-1].capital_usd)
    else:
        min_viable = None
        max_cap = None
        opt_range = None

    return CapacityCurve(
        label=label,
        cost_model_name=cost_model.name,
        dividend_withholding_tax_rate=cost_model.dividend_withholding_tax_rate,
        stressed_cost_multiplier=stress_mult,
        sharpe_floor_used=sharpe_floor,
        peak_sharpe_annual=peak_sharpe,
        peak_capital_usd=peak_cap,
        min_viable_capital_usd=min_viable,
        optimal_capital_range_usd=opt_range,
        max_capacity_usd=max_cap,
        points=tuple(points),
    )


def build_simple_capacity_curve(
    gross_returns: Sequence[float],
    turnovers: Sequence[float],
    cost_model: CostModel,
    *,
    periods_per_year: float,
    representative_adv_usd: float,
    representative_daily_vol: float,
    representative_share_price_usd: float = 100.0,
    legs_per_active_period: int = 2,
    invested_weights: Sequence[float] | None = None,
    risk_free_returns: Sequence[float] | None = None,
    funding_returns: Sequence[float] | None = None,
    capital_grid_usd: Sequence[float] = DEFAULT_CAPITAL_GRID_USD,
    stressed_cost_multiplier: float = 2.0,
    trials: int = 1,
    ewc_nu: int | None = 12,
    sharpe_hurdle: float | None = None,
    label: str = "",
) -> CapacityCurve:
    """Convenience wrapper building a `CapacityCurve` from aggregate gross returns & turnovers."""
    n = len(gross_returns)
    if len(turnovers) != n:
        raise ValueError("gross_returns 与 turnovers 长度必须一致")
    if isinstance(legs_per_active_period, bool) or legs_per_active_period < 1:
        raise ValueError("legs_per_active_period 必须是正整数")
    if invested_weights is not None and len(invested_weights) != n:
        raise ValueError("invested_weights 长度与 gross_returns 不一致")
    if risk_free_returns is not None and len(risk_free_returns) != n:
        raise ValueError("risk_free_returns 长度与 gross_returns 不一致")
    if funding_returns is not None and len(funding_returns) != n:
        raise ValueError("funding_returns 长度与 gross_returns 不一致")

    execs: list[PeriodExecution] = []
    for i in range(n):
        to = _check_non_negative(turnovers[i], f"turnovers[{i}]")
        inv = 1.0 if invested_weights is None else _check_non_negative(invested_weights[i], "inv")
        idle = max(0.0, 1.0 - inv)
        rf_i = 0.0 if risk_free_returns is None else float(risk_free_returns[i])
        fund_i = 0.0 if funding_returns is None else float(funding_returns[i])
        if to > 0.0:
            per_leg = to / legs_per_active_period
            legs = tuple(
                TradeLeg(
                    weight_delta=per_leg,
                    adv_usd=representative_adv_usd,
                    daily_vol=representative_daily_vol,
                    share_price_usd=representative_share_price_usd,
                )
                for _ in range(legs_per_active_period)
            )
        else:
            legs = ()
        execs.append(
            PeriodExecution(
                gross_return=float(gross_returns[i]),
                invested_weight=inv,
                idle_cash_weight=idle,
                risk_free_return=rf_i,
                funding_return=fund_i,
                legs=legs,
            )
        )
    return build_capacity_curve(
        execs,
        cost_model,
        periods_per_year=periods_per_year,
        capital_grid_usd=capital_grid_usd,
        stressed_cost_multiplier=stressed_cost_multiplier,
        trials=trials,
        ewc_nu=ewc_nu,
        sharpe_hurdle=sharpe_hurdle,
        label=label,
    )


def compare_etf_tax_regimes(
    executions: Sequence[PeriodExecution],
    base_model: EtfCostModel,
    *,
    periods_per_year: float,
    tax_rates: Sequence[float] = (0.0, 0.30),
    capital_grid_usd: Sequence[float] = DEFAULT_CAPITAL_GRID_USD,
    stressed_cost_multiplier: float = 2.0,
    trials: int = 1,
    ewc_nu: int | None = 12,
    sharpe_hurdle: float | None = None,
    label: str = "",
) -> dict[str, CapacityCurve]:
    """Compare U2 ETF capacity curves across dividend tax regimes (default 0% vs 30%)."""
    if not tax_rates:
        raise ValueError("tax_rates 不能为空")
    out: dict[str, CapacityCurve] = {}
    for rate in tax_rates:
        r = _check_non_negative(rate, "tax_rate")
        pct = round(r * 100)
        key = f"tax_{pct}pct"
        sub_label = f"{label} ({pct}% dividend tax)".strip()
        out[key] = build_capacity_curve(
            executions,
            base_model.with_tax_rate(r),
            periods_per_year=periods_per_year,
            capital_grid_usd=capital_grid_usd,
            stressed_cost_multiplier=stressed_cost_multiplier,
            trials=trials,
            ewc_nu=ewc_nu,
            sharpe_hurdle=sharpe_hurdle,
            label=sub_label,
        )
    return out
