"""Dual-end realistic transaction cost, tax, and capacity-curve engine (Decision 0009, 0044).

Pure deterministic math with zero I/O and zero new external dependencies (stdlib +
`sqp.research.calibration`). Designed for both:
- U1 (Binance USDT-M perpetuals): taker/maker fees, half-spread, square-root market impact,
  funding carry, minimum trade notional ($10), and 5% ADV participation ceiling;
- U2 (IBKR Pro US-listed ETFs): exact Tiered (`$0.0035/sh`, min `$0.35`, max 1% + clearing/
  regulatory pass-through) and Fixed (`$0.005/sh`, min `$1.00`, max 1%) commission schedules,
  half-spread, square-root impact, optional index-proxy TER, per-period or default dividend
  yield with non-US withholding tax (`0%` vs `30%`), and realistic `idle_cash_model` across
  `ibkr_cash`, `tbill_etf`, and `tbill_direct`.

Fixed-AUM capacity convention:
Each point `capital_usd` on a capacity curve evaluates every period's trade notional as
`capital_usd * |weight_delta|` (steady-state capacity at candidate AUM `capital_usd`) so
long-horizon compounding does not confound small-capital commission drag with late-sample
equity growth. Every point computes both 1x base and stressed (default 2x) cost curves and
evaluates Gate D (`bartlett_ewc_floor_hac`, `ewc_nu = 12`) risk-adjusted metrics.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace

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

VALID_IDLE_CASH_MODELS = frozenset({"none", "risk_free", "ibkr_cash", "tbill_etf", "tbill_direct"})
U2_IDLE_CASH_MODELS: tuple[str, ...] = ("ibkr_cash", "tbill_etf", "tbill_direct")

# Official IBKR UK LSE (LSE, LSEETF, LSEIOB1) ETF fee schedules, verified live 2027-01-02
# (Asia/Kuala_Lumpur; 2027-01-01 UTC):
# - Third-party venue fees: https://www.interactivebrokers.co.uk/en/accounts/fees/LSEstkfees.php
#   * ETFs Exchange Fee: max(Trade Value * 0.000045, GBP 0.10 per Trade)
#   * Clearing Fee (All): GBP 0.06 per Trade
# - Brokerage tiered commissions (UK, Tier I rate):
#   https://www.interactivebrokers.co.uk/en/pricing/commissions-stocks.php
#   * Rate modeled: first monthly volume tier 0.05% (5 bps) of trade value (does NOT model
#     monthly cumulative volume tier discounts below 5 bps).
#   * Per-order minimum / maximum by settlement currency:
#       USD: min USD 1.70, max USD 39.00
#       GBP: min GBP 1.00, max None (uncapped)
#       EUR: min EUR 1.25, max EUR 29.00
# - All internal cost outputs (`leg_cost_usd`, `simulate_cost_adjusted_returns`, capacity curves)
#   are strictly denominated in USD. FX rates are NEVER hardcoded or fetched at runtime and must
#   be provided explicitly by the caller (fail-closed if omitted or invalid).
LSE_FEE_SCHEDULE_VERIFIED_DATE = "2027-01-02"
LSE_ETF_EXCHANGE_FEE_BPS = 0.45
LSE_ETF_EXCHANGE_MIN_FEE_GBP = 0.10
LSE_CLEARING_FEE_GBP = 0.06
LSE_TIERED_MIN_COMMISSION_BY_CURRENCY: Mapping[str, float] = {
    "USD": 1.70,
    "GBP": 1.00,
    "EUR": 1.25,
}
LSE_TIERED_MAX_COMMISSION_BY_CURRENCY: Mapping[str, float | None] = {
    "USD": 39.00,
    "GBP": None,
    "EUR": 29.00,
}
VALID_SETTLEMENT_CURRENCIES = frozenset({"USD", "GBP", "EUR"})
_UNSET = object()


def _config_sha256(payload: Mapping[str, object]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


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
    collateral_yield_fraction: float = 0.0
    collateral_yield_spread_annual: float = 0.0050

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
        cyf = _check_non_negative(self.collateral_yield_fraction, "collateral_yield_fraction")
        if cyf > 1.0:
            raise ValueError("collateral_yield_fraction 不能超过 1.0")
        _check_non_negative(self.collateral_yield_spread_annual, "collateral_yield_spread_annual")

    @property
    def name(self) -> str:
        tier = "maker" if self.use_maker else "taker"
        return f"u1_binance_um_{tier}"

    def config_dict(self) -> dict[str, object]:
        return {"model_type": "CryptoCostModel", "output_currency": "USD", **asdict(self)}

    def config_sha256(self) -> str:
        return _config_sha256(self.config_dict())

    @property
    def idle_cash_model(self) -> str:
        return "none" if self.collateral_yield_fraction == 0.0 else "yield_collateral"

    @property
    def dividend_withholding_tax_rate(self) -> float:
        return 0.0

    def holding_drag_per_period(
        self,
        periods_per_year: float,
        *,
        dividend_yield_annual: float | None = None,
    ) -> float:
        del dividend_yield_annual
        _check_positive(periods_per_year, "periods_per_year")
        return 0.0

    def idle_cash_period_effect(
        self,
        *,
        capital_usd: float,
        idle_cash_weight: float,
        prev_idle_cash_weight: float,
        risk_free_return: float,
        periods_per_year: float,
        cost_multiplier: float = 1.0,
    ) -> tuple[float, float]:
        """Return `(idle_carry_return, idle_exec_cost_return)`.

        Defaults to `(0.0, 0.0)` for standard USDT margin (`collateral_yield_fraction == 0.0`).
        When `collateral_yield_fraction > 0.0`, models yield-bearing collateral earning
        `max(0, rf_annual - collateral_yield_spread_annual)` on that fraction of idle cash.
        """
        if self.collateral_yield_fraction == 0.0:
            del (
                capital_usd,
                idle_cash_weight,
                prev_idle_cash_weight,
                risk_free_return,
                periods_per_year,
                cost_multiplier,
            )
            return 0.0, 0.0
        _check_positive(capital_usd, "capital_usd")
        idle_w = _check_non_negative(idle_cash_weight, "idle_cash_weight")
        _check_non_negative(prev_idle_cash_weight, "prev_idle_cash_weight")
        rf_t = _check_finite(risk_free_return, "risk_free_return")
        ppy = _check_positive(periods_per_year, "periods_per_year")
        _check_non_negative(cost_multiplier, "cost_multiplier")
        bm_annual = rf_t * ppy
        eff_annual = max(0.0, bm_annual - self.collateral_yield_spread_annual)
        carry = idle_w * self.collateral_yield_fraction * (eff_annual / ppy)
        return carry, 0.0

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
    """U2 IBKR Pro ETF cost, tax, and realistic idle-cash model (Decision 0034, 0044, 0060).

    Strict USD output invariant:
    - All inputs (`notional_usd`, `adv_usd`, `share_price_usd`, `capital_usd`) and ALL outputs
      (`leg_cost_usd`, `_commission_and_passthrough_usd`, `simulate_cost_adjusted_returns`,
      capacity curves) are strictly denominated in USD regardless of `settlement_currency` or
      `external_fee_currency`.
    - Non-USD brokerage minimums (`min_commission_native` in `settlement_currency`) convert to
      USD via explicit `settlement_to_usd_rate` (1 settlement unit = x USD).
    - Non-USD venue minimums and fixed clearing fees (`pass_through_min_fee_native`,
      `clearing_fee_per_trade_native` in `external_fee_currency`, e.g. GBP on LSE) convert to
      USD via explicit `external_fee_to_usd_rate` (1 external-fee unit = x USD).
    - FX rates are NEVER hardcoded or fetched at runtime; missing or invalid FX fails closed.

    Model fee granularity assumption:
    - Each non-zero `TradeLeg` is billed as ONE model trade/order (one brokerage minimum check,
      one external exchange-fee minimum check, and one fixed clearing fee). This is a simulation
      model granularity, NOT a claim of matching broker per-child-fill statements if an order
      splits across multiple exchange fills; capacity curves stress execution friction at 2x.

    Idle-cash models (`idle_cash_model`, Decision 0044 / Model B Round-17 B1 & Round-18 B3):
    - `risk_free`: capital-invariant statistical testing basis (`idle_weight * rf`, zero idle
      fees/tax) — strictly for adjudication, signal admission, and `UnifiedModelResult.evaluation`;
    - `ibkr_cash` / `tbill_etf` / `tbill_direct`: account-level capacity models used ONLY for
      capacity curves, minimum viable capital, and personal return estimation:
      * `ibkr_cash`: first `$10,000` -> `0%`; excess -> `max(0, BM - 0.50%) * min(1, NAV / $100k)`;
      * `tbill_etf`: 0-3M T-bill ETF earning `max(0, BM - TER) * (1 - tax_rate)` minus trade costs;
      * `tbill_direct`: direct US T-bills (`$1,000` lots, 0% NRA tax, `max($5, 0.002% * face)` +
        half-spread on BOTH per-period lot adjustments `|delta_face|` and quarterly rolls);
    - `none`: idle cash earns `0%`.

    Note on `annual_expense_ratio`:
    Real ETF total-return series are ALREADY net of internal TER (`annual_expense_ratio = 0.0`).
    For synthetic index proxies (e.g. Kenneth French / Treasury curves), set `0.0010` (10 bps/yr).
    """

    commission_plan: str = "ibkr_pro_tiered"
    per_share_usd: float = 0.0035
    min_commission_usd: float = 0.35
    max_commission_pct: float | None = 0.01
    pass_through_per_share_usd: float = 0.0002
    pass_through_bps: float = 0.25
    half_spread_bps: float = 1.5
    impact_coeff: float = 0.15
    max_adv_participation: float = 0.05
    annual_expense_ratio: float = 0.0
    dividend_yield_annual: float = 0.014
    dividend_withholding_tax_rate: float = 0.30
    min_trade_notional_usd: float = 1.0
    idle_cash_model: str = "ibkr_cash"
    ibkr_cash_zero_tier_usd: float = 10_000.0
    ibkr_cash_spread_annual: float = 0.0050
    ibkr_cash_full_rate_nav_usd: float = 100_000.0
    tbill_etf_expense_ratio: float = 0.0009
    tbill_etf_half_spread_bps: float = 0.5
    tbill_etf_share_price_usd: float = 100.0
    tbill_etf_adv_usd: float = 500_000_000.0
    tbill_direct_min_commission_usd: float = 5.0
    tbill_direct_fee_rate: float = 0.00002
    tbill_direct_roll_months: float = 3.0
    tbill_direct_min_face_usd: float = 1_000.0
    tbill_direct_half_spread_bps: float = 0.5
    commission_bps: float = 0.0
    idle_cash_tax_rate: float | None = None
    min_commission_native: float | None = None
    max_commission_native: float | None = None
    pass_through_min_fee_native: float = 0.0
    clearing_fee_per_trade_native: float = 0.0
    settlement_currency: str = "USD"
    settlement_to_usd_rate: float | None = None
    external_fee_currency: str = "USD"
    external_fee_to_usd_rate: float | None = None
    external_fee_schedule_as_of: str = ""
    fx_as_of: str = ""

    def __post_init__(self) -> None:
        if self.commission_plan not in (
            "ibkr_pro_tiered",
            "ibkr_pro_fixed",
            "ibkr_lse_ucits_tiered",
            "custom",
        ):
            raise ValueError(
                "commission_plan 必须是 'ibkr_pro_tiered'、'ibkr_pro_fixed'、"
                "'ibkr_lse_ucits_tiered' 或 'custom'"
            )
        if self.idle_cash_model not in VALID_IDLE_CASH_MODELS:
            raise ValueError(
                f"idle_cash_model 必须是 {'/'.join(sorted(VALID_IDLE_CASH_MODELS))} 之一"
            )
        _check_non_negative(self.per_share_usd, "per_share_usd")
        _check_non_negative(self.commission_bps, "commission_bps")
        min_comm_usd = _check_non_negative(self.min_commission_usd, "min_commission_usd")
        if self.max_commission_pct is not None:
            max_pct = _check_non_negative(self.max_commission_pct, "max_commission_pct")
            if max_pct > 1.0:
                raise ValueError("max_commission_pct 不能超过 1.0")
        _check_non_negative(self.pass_through_per_share_usd, "pass_through_per_share_usd")
        _check_non_negative(self.pass_through_bps, "pass_through_bps")
        _check_non_negative(self.pass_through_min_fee_native, "pass_through_min_fee_native")
        _check_non_negative(self.clearing_fee_per_trade_native, "clearing_fee_per_trade_native")
        if self.settlement_currency not in VALID_SETTLEMENT_CURRENCIES:
            raise ValueError(
                f"settlement_currency 必须是 {'/'.join(sorted(VALID_SETTLEMENT_CURRENCIES))} 之一"
            )
        if self.external_fee_currency not in VALID_SETTLEMENT_CURRENCIES:
            raise ValueError(
                f"external_fee_currency 必须是 {'/'.join(sorted(VALID_SETTLEMENT_CURRENCIES))} 之一"
            )

        if self.settlement_currency == "USD":
            if self.settlement_to_usd_rate is None:
                set_fx = 1.0
            else:
                set_fx = _check_positive(self.settlement_to_usd_rate, "settlement_to_usd_rate")
                if not math.isclose(set_fx, 1.0, abs_tol=1e-12):
                    raise ValueError(
                        "settlement_currency='USD' 时 settlement_to_usd_rate 必须为 1.0"
                    )
        else:
            if self.settlement_to_usd_rate is None:
                raise ValueError(
                    f"settlement_currency={self.settlement_currency!r} 必须显式提供 "
                    f"settlement_to_usd_rate（1 {self.settlement_currency} 折合 USD 汇率），"
                    "禁止静默使用 1.0"
                )
            set_fx = _check_positive(self.settlement_to_usd_rate, "settlement_to_usd_rate")

        if self.external_fee_currency == "USD":
            if self.external_fee_to_usd_rate is None:
                ext_fx = 1.0
            else:
                ext_fx = _check_positive(self.external_fee_to_usd_rate, "external_fee_to_usd_rate")
                if not math.isclose(ext_fx, 1.0, abs_tol=1e-12):
                    raise ValueError(
                        "external_fee_currency='USD' 时 external_fee_to_usd_rate 必须为 1.0"
                    )
        else:
            if self.external_fee_to_usd_rate is None:
                raise ValueError(
                    f"external_fee_currency={self.external_fee_currency!r} 必须显式提供 "
                    f"external_fee_to_usd_rate（1 {self.external_fee_currency} 折合 USD 汇率），"
                    "禁止静默使用 1.0"
                )
            ext_fx = _check_positive(self.external_fee_to_usd_rate, "external_fee_to_usd_rate")

        if self.external_fee_currency == self.settlement_currency and not math.isclose(
            ext_fx, set_fx, rel_tol=1e-12, abs_tol=1e-12
        ):
            raise ValueError(
                "external_fee_currency 与 settlement_currency 相同时，"
                "external_fee_to_usd_rate 必须与 settlement_to_usd_rate 一致"
            )

        object.__setattr__(self, "settlement_to_usd_rate", set_fx)
        object.__setattr__(self, "external_fee_to_usd_rate", ext_fx)

        if self.min_commission_native is None:
            if self.settlement_currency != "USD":
                raise ValueError(
                    f"settlement_currency={self.settlement_currency!r} 必须显式提供原始币种 "
                    "min_commission_native（禁止直接把非 USD 数值写入 min_commission_usd）"
                )
            lower_native = min_comm_usd
        else:
            lower_native = _check_non_negative(self.min_commission_native, "min_commission_native")
            expected_usd = lower_native * set_fx
            if not math.isclose(min_comm_usd, expected_usd, rel_tol=1e-12, abs_tol=1e-12):
                raise ValueError(
                    f"min_commission_usd={min_comm_usd:g} 与 "
                    f"min_commission_native * settlement_to_usd_rate={expected_usd:g} 不一致"
                )

        if self.max_commission_native is not None:
            max_comm_native = _check_non_negative(
                self.max_commission_native, "max_commission_native"
            )
            if max_comm_native < lower_native - 1e-12:
                raise ValueError(
                    f"max_commission_native={max_comm_native:g} 不能小于 最低佣金 {lower_native:g}"
                )

        if not isinstance(self.external_fee_schedule_as_of, str):
            raise ValueError("external_fee_schedule_as_of 必须是字符串")
        if not isinstance(self.fx_as_of, str):
            raise ValueError("fx_as_of 必须是字符串")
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
        if self.idle_cash_tax_rate is not None:
            ic_tax = _check_non_negative(self.idle_cash_tax_rate, "idle_cash_tax_rate")
            if ic_tax > 1.0:
                raise ValueError("idle_cash_tax_rate 不能超过 1.0")
        _check_non_negative(self.min_trade_notional_usd, "min_trade_notional_usd")
        _check_non_negative(self.ibkr_cash_zero_tier_usd, "ibkr_cash_zero_tier_usd")
        _check_non_negative(self.ibkr_cash_spread_annual, "ibkr_cash_spread_annual")
        _check_positive(self.ibkr_cash_full_rate_nav_usd, "ibkr_cash_full_rate_nav_usd")
        _check_non_negative(self.tbill_etf_expense_ratio, "tbill_etf_expense_ratio")
        _check_non_negative(self.tbill_etf_half_spread_bps, "tbill_etf_half_spread_bps")
        _check_positive(self.tbill_etf_share_price_usd, "tbill_etf_share_price_usd")
        _check_positive(self.tbill_etf_adv_usd, "tbill_etf_adv_usd")
        _check_non_negative(self.tbill_direct_min_commission_usd, "tbill_direct_min_commission_usd")
        _check_non_negative(self.tbill_direct_fee_rate, "tbill_direct_fee_rate")
        _check_positive(self.tbill_direct_roll_months, "tbill_direct_roll_months")
        _check_positive(self.tbill_direct_min_face_usd, "tbill_direct_min_face_usd")
        _check_non_negative(self.tbill_direct_half_spread_bps, "tbill_direct_half_spread_bps")

    @classmethod
    def ibkr_pro_tiered(
        cls,
        *,
        dividend_withholding_tax_rate: float = 0.30,
        annual_expense_ratio: float = 0.0,
        half_spread_bps: float = 1.5,
        dividend_yield_annual: float = 0.014,
        idle_cash_model: str = "ibkr_cash",
        pass_through_per_share_usd: float = 0.0002,
        pass_through_bps: float = 0.25,
    ) -> EtfCostModel:
        """IBKR Pro Tiered ($0.0035/sh, min $0.35, max 1% + NSCC/FINRA/exchange pass-through)."""
        return cls(
            commission_plan="ibkr_pro_tiered",
            per_share_usd=0.0035,
            min_commission_usd=0.35,
            max_commission_pct=0.01,
            pass_through_per_share_usd=pass_through_per_share_usd,
            pass_through_bps=pass_through_bps,
            half_spread_bps=half_spread_bps,
            annual_expense_ratio=annual_expense_ratio,
            dividend_yield_annual=dividend_yield_annual,
            dividend_withholding_tax_rate=dividend_withholding_tax_rate,
            idle_cash_model=idle_cash_model,
        )

    @classmethod
    def ibkr_pro_fixed(
        cls,
        *,
        dividend_withholding_tax_rate: float = 0.30,
        annual_expense_ratio: float = 0.0,
        half_spread_bps: float = 1.5,
        dividend_yield_annual: float = 0.014,
        idle_cash_model: str = "ibkr_cash",
    ) -> EtfCostModel:
        """IBKR Pro Fixed ($0.005/sh, min $1.00, max 1%, clearing bundled)."""
        return cls(
            commission_plan="ibkr_pro_fixed",
            per_share_usd=0.005,
            min_commission_usd=1.00,
            max_commission_pct=0.01,
            pass_through_per_share_usd=0.0,
            pass_through_bps=0.0,
            half_spread_bps=half_spread_bps,
            annual_expense_ratio=annual_expense_ratio,
            dividend_yield_annual=dividend_yield_annual,
            dividend_withholding_tax_rate=dividend_withholding_tax_rate,
            idle_cash_model=idle_cash_model,
        )

    @classmethod
    def ibkr_lse_ireland_ucits(
        cls,
        *,
        gbp_to_usd_rate: float | None = None,
        settlement_currency: str = "USD",
        eur_to_usd_rate: float | None = None,
        fx_as_of: str = "",
        dividend_withholding_tax_rate: float = 0.15,
        idle_cash_tax_rate: float = 0.0,
        annual_expense_ratio: float = 0.0,
        half_spread_bps: float = 2.0,
        dividend_yield_annual: float = 0.014,
        idle_cash_model: str = "tbill_etf",
        commission_bps: float = 5.0,
        min_commission_native: float | None = None,
        max_commission_native: float | object | None = _UNSET,
        pass_through_bps: float = LSE_ETF_EXCHANGE_FEE_BPS,
        pass_through_min_fee_gbp: float = LSE_ETF_EXCHANGE_MIN_FEE_GBP,
        clearing_fee_gbp: float = LSE_CLEARING_FEE_GBP,
        tbill_etf_expense_ratio: float = 0.0007,
        tbill_etf_half_spread_bps: float = 1.0,
    ) -> EtfCostModel:
        """IBKR Pro Tiered LSE Ireland-domiciled accumulating UCITS ETFs (all outputs in USD).

        Official IBKR UK fee schedules verified live on 2027-01-02 (Asia/Kuala_Lumpur; IBKR may
        revise rates over time):
        - Brokerage (`https://www.interactivebrokers.co.uk/en/pricing/commissions-stocks.php`,
          UK Tiered, Tier I scope only — does NOT model monthly cumulative volume discounts below
          5 bps): `5 bps` of trade value in `settlement_currency`, bounded in `settlement_currency`
          by per-order minimum / maximum (`USD`: `1.70` / `39.00`; `GBP`: `1.00` / `None` uncapped;
          `EUR`: `1.25` / `29.00`), then converted to USD via `settlement_to_usd_rate`. No US 1%
          percentage cap (`max_commission_pct=None`).
        - LSE ETF Exchange Fee (`https://www.interactivebrokers.co.uk/en/accounts/fees/LSEstkfees.php`):
          `max(trade_value_gbp * 0.000045, GBP 0.10)`, converted to USD via `gbp_to_usd_rate`
          (strictly isolated from brokerage commission caps).
        - LSE Clearing Fee (All): `GBP 0.06` per model `TradeLeg`, converted to USD via
          `gbp_to_usd_rate` (strictly isolated from brokerage commission caps).
        - UK SDRT (0.5%) is excluded because Ireland-domiciled UCITS ETFs are exempt.

        Explicit FX & reproducibility:
        - `gbp_to_usd_rate` (1 GBP = x USD) is ALWAYS REQUIRED (never hardcoded or fetched);
          omitting it or passing a non-positive/non-finite/non-numeric value fails closed.
        - When `settlement_currency == "EUR"`, `eur_to_usd_rate` (1 EUR = x USD) is ALSO REQUIRED
          to convert EUR brokerage bounds to USD; supplying `eur_to_usd_rate` for non-EUR
          settlement is rejected to avoid unused configuration.
        - Regardless of `settlement_currency`, `leg_cost_usd(notional_usd, ...)` ALWAYS returns
          USD. FX rates, currency fields, min/max bounds, and `fx_as_of` are hashed into
          `config_sha256()` and `CapacityCurve.cost_model_sha256`.
        """
        if settlement_currency not in VALID_SETTLEMENT_CURRENCIES:
            raise ValueError(
                f"settlement_currency 必须是 {'/'.join(sorted(VALID_SETTLEMENT_CURRENCIES))} 之一"
            )
        if gbp_to_usd_rate is None:
            raise ValueError(
                "必须显式提供 gbp_to_usd_rate（1 GBP 折合 USD 汇率），禁止硬编码汇率或静默使用 1.0"
            )
        gbp_fx = _check_positive(gbp_to_usd_rate, "gbp_to_usd_rate")

        if settlement_currency == "USD":
            if eur_to_usd_rate is not None:
                raise ValueError("settlement_currency='USD' 时不应提供 eur_to_usd_rate")
            set_fx = 1.0
        elif settlement_currency == "GBP":
            if eur_to_usd_rate is not None:
                raise ValueError("settlement_currency='GBP' 时不应提供 eur_to_usd_rate")
            set_fx = gbp_fx
        else:  # EUR
            if eur_to_usd_rate is None:
                raise ValueError(
                    "settlement_currency='EUR' 必须显式提供 eur_to_usd_rate"
                    "（1 EUR 折合 USD 汇率），禁止静默使用 1.0"
                )
            set_fx = _check_positive(eur_to_usd_rate, "eur_to_usd_rate")

        min_comm_nat = (
            LSE_TIERED_MIN_COMMISSION_BY_CURRENCY[settlement_currency]
            if min_commission_native is None
            else _check_non_negative(min_commission_native, "min_commission_native")
        )
        if max_commission_native is _UNSET:
            max_comm_nat = LSE_TIERED_MAX_COMMISSION_BY_CURRENCY[settlement_currency]
        elif max_commission_native is None:
            max_comm_nat = None
        else:
            max_comm_nat = _check_non_negative(
                max_commission_native,  # type: ignore[arg-type]
                "max_commission_native",
            )
        return cls(
            commission_plan="ibkr_lse_ucits_tiered",
            per_share_usd=0.0,
            commission_bps=commission_bps,
            min_commission_native=min_comm_nat,
            max_commission_native=max_comm_nat,
            min_commission_usd=min_comm_nat * set_fx,
            max_commission_pct=None,
            pass_through_per_share_usd=0.0,
            pass_through_bps=pass_through_bps,
            pass_through_min_fee_native=pass_through_min_fee_gbp,
            clearing_fee_per_trade_native=clearing_fee_gbp,
            settlement_currency=settlement_currency,
            settlement_to_usd_rate=set_fx,
            external_fee_currency="GBP",
            external_fee_to_usd_rate=gbp_fx,
            external_fee_schedule_as_of=LSE_FEE_SCHEDULE_VERIFIED_DATE,
            fx_as_of=fx_as_of,
            half_spread_bps=half_spread_bps,
            annual_expense_ratio=annual_expense_ratio,
            dividend_yield_annual=dividend_yield_annual,
            dividend_withholding_tax_rate=dividend_withholding_tax_rate,
            idle_cash_tax_rate=idle_cash_tax_rate,
            idle_cash_model=idle_cash_model,
            tbill_etf_expense_ratio=tbill_etf_expense_ratio,
            tbill_etf_half_spread_bps=tbill_etf_half_spread_bps,
        )

    def with_tax_rate(self, rate: float) -> EtfCostModel:
        """Return a copy with a different dividend withholding tax rate (e.g. 0.0 vs 0.30)."""
        return replace(self, dividend_withholding_tax_rate=rate)

    def with_idle_cash_model(self, mode: str) -> EtfCostModel:
        """Return a copy with a different `idle_cash_model`."""
        return replace(self, idle_cash_model=mode)

    @property
    def name(self) -> str:
        pct = round(self.dividend_withholding_tax_rate * 100)
        return f"u2_{self.commission_plan}_{self.idle_cash_model}_tax{pct}pct"

    def config_dict(self) -> dict[str, object]:
        return {"model_type": "EtfCostModel", "output_currency": "USD", **asdict(self)}

    def config_sha256(self) -> str:
        return _config_sha256(self.config_dict())

    def holding_drag_per_period(
        self,
        periods_per_year: float,
        *,
        dividend_yield_annual: float | None = None,
    ) -> float:
        ppy = _check_positive(periods_per_year, "periods_per_year")
        div_y = (
            self.dividend_yield_annual
            if dividend_yield_annual is None
            else _check_non_negative(dividend_yield_annual, "dividend_yield_annual")
        )
        annual_drag = self.annual_expense_ratio + div_y * self.dividend_withholding_tax_rate
        return annual_drag / ppy

    def _commission_and_passthrough_usd(
        self,
        notional_usd: float,
        *,
        share_price_usd: float,
    ) -> float:
        shares = notional_usd / share_price_usd
        assert self.settlement_to_usd_rate is not None
        assert self.external_fee_to_usd_rate is not None
        set_fx = self.settlement_to_usd_rate
        ext_fx = self.external_fee_to_usd_rate

        # 1. Brokerage commission (strictly converted to USD; isolated from venue/clearing fees):
        #    When `min_commission_native` is set, evaluate variable rate, currency-native floor,
        #    and optional currency-native cap in `settlement_currency`, then convert to USD via
        #    `settlement_to_usd_rate` (per-share USD fee converts USD / set_fx -> settlement).
        if self.min_commission_native is not None:
            trade_value_settlement = notional_usd / set_fx
            per_share_settlement = (shares * self.per_share_usd) / set_fx
            variable_native = (
                trade_value_settlement * (self.commission_bps * 1e-4) + per_share_settlement
            )
            raw_native = max(self.min_commission_native, variable_native)
            commission_native = (
                min(raw_native, self.max_commission_native)
                if self.max_commission_native is not None
                else raw_native
            )
            commission_usd = commission_native * set_fx
        else:
            var_comm_usd = shares * self.per_share_usd + notional_usd * (self.commission_bps * 1e-4)
            raw_comm_usd = max(self.min_commission_usd, var_comm_usd)
            commission_usd = (
                min(raw_comm_usd, self.max_commission_native)
                if self.max_commission_native is not None
                else raw_comm_usd
            )
        if self.max_commission_pct is not None:
            commission_usd = min(commission_usd, self.max_commission_pct * notional_usd)

        # 2. Exchange fee: evaluate `max(trade_value_ext * bps, min_fee_native)` in
        #    `external_fee_currency` (e.g. GBP on LSE), then convert to USD via
        #    `external_fee_to_usd_rate` (1 external-fee unit = ext_fx USD).
        trade_value_ext = notional_usd / ext_fx
        var_exchange_ext = trade_value_ext * (self.pass_through_bps * 1e-4)
        exchange_fee_usd = (
            max(var_exchange_ext, self.pass_through_min_fee_native) * ext_fx
            + shares * self.pass_through_per_share_usd
        )

        # 3. Fixed clearing fee in `external_fee_currency` (e.g. GBP 0.06), converted to USD.
        clearing_fee_usd = self.clearing_fee_per_trade_native * ext_fx
        return commission_usd + exchange_fee_usd + clearing_fee_usd

    def idle_cash_period_effect(
        self,
        *,
        capital_usd: float,
        idle_cash_weight: float,
        prev_idle_cash_weight: float,
        risk_free_return: float,
        periods_per_year: float,
        cost_multiplier: float = 1.0,
    ) -> tuple[float, float]:
        """Compute `(idle_carry_return, idle_exec_cost_return)` under `self.idle_cash_model`."""
        cap = _check_positive(capital_usd, "capital_usd")
        idle_w = _check_non_negative(idle_cash_weight, "idle_cash_weight")
        prev_w = _check_non_negative(prev_idle_cash_weight, "prev_idle_cash_weight")
        rf_t = _check_finite(risk_free_return, "risk_free_return")
        ppy = _check_positive(periods_per_year, "periods_per_year")
        mult = _check_non_negative(cost_multiplier, "cost_multiplier")

        if self.idle_cash_model == "none":
            return 0.0, 0.0
        if self.idle_cash_model == "risk_free":
            return idle_w * rf_t, 0.0

        bm_annual = rf_t * ppy
        idle_usd = cap * idle_w

        if self.idle_cash_model == "ibkr_cash":
            bearing_usd = max(0.0, idle_usd - self.ibkr_cash_zero_tier_usd)
            if bearing_usd <= 0.0:
                return 0.0, 0.0
            nav_factor = min(1.0, cap / self.ibkr_cash_full_rate_nav_usd)
            eff_annual = max(0.0, bm_annual - self.ibkr_cash_spread_annual) * nav_factor
            return (bearing_usd / cap) * (eff_annual / ppy), 0.0

        if self.idle_cash_model == "tbill_etf":
            gross_annual = max(0.0, bm_annual - self.tbill_etf_expense_ratio)
            cash_tax = (
                self.dividend_withholding_tax_rate
                if self.idle_cash_tax_rate is None
                else self.idle_cash_tax_rate
            )
            net_annual = gross_annual * (1.0 - cash_tax)
            carry = idle_w * (net_annual / ppy)

            delta_w = abs(idle_w - prev_w)
            exec_cost_frac = 0.0
            if delta_w > 1e-12:
                notional = cap * delta_w
                comm = self._commission_and_passthrough_usd(
                    notional, share_price_usd=self.tbill_etf_share_price_usd
                )
                spread = notional * (self.tbill_etf_half_spread_bps * 1e-4)
                impact = (
                    notional
                    * self.impact_coeff
                    * 0.0005
                    * math.sqrt(notional / self.tbill_etf_adv_usd)
                )
                exec_cost_frac = ((comm + spread + impact) * mult) / cap
            return carry, exec_cost_frac

        # idle_cash_model == "tbill_direct"
        # Direct US Treasury bills trade in $1,000 face increments; 0% NRA withholding tax.
        # Both per-period lot adjustments (|delta_bill_usd|, including full exits to $0) and
        # quarterly maturity rolls incur IBKR Treasury commission + secondary-market half-spread.
        lots = math.floor(idle_usd / self.tbill_direct_min_face_usd)
        bill_usd = lots * self.tbill_direct_min_face_usd
        prev_idle_usd = cap * prev_w
        prev_lots = math.floor(prev_idle_usd / self.tbill_direct_min_face_usd)
        prev_bill_usd = prev_lots * self.tbill_direct_min_face_usd

        carry = (bill_usd / cap) * (max(0.0, bm_annual) / ppy) if bill_usd > 0.0 else 0.0
        half_spread_rate = self.tbill_direct_half_spread_bps * 1e-4

        roll_cost_usd = 0.0
        if bill_usd > 0.0:
            rolls_per_year = 12.0 / self.tbill_direct_roll_months
            roll_comm = max(
                self.tbill_direct_min_commission_usd, bill_usd * self.tbill_direct_fee_rate
            )
            roll_spread = bill_usd * half_spread_rate
            roll_cost_usd = ((roll_comm + roll_spread) * rolls_per_year) / ppy

        rebal_cost_usd = 0.0
        delta_bill_usd = abs(bill_usd - prev_bill_usd)
        if delta_bill_usd > 0.0:
            rebal_comm = max(
                self.tbill_direct_min_commission_usd,
                delta_bill_usd * self.tbill_direct_fee_rate,
            )
            rebal_spread = delta_bill_usd * half_spread_rate
            rebal_cost_usd = rebal_comm + rebal_spread

        total_cost_frac = ((roll_cost_usd + rebal_cost_usd) * mult) / cap
        return carry, total_cost_frac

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

        comm_and_pt = self._commission_and_passthrough_usd(notional, share_price_usd=px)
        participation = notional / adv
        breached = participation > self.max_adv_participation
        below_min = notional < self.min_trade_notional_usd
        spread_frac = self.half_spread_bps * 1e-4
        impact_frac = self.impact_coeff * vol * math.sqrt(participation)
        cost = (comm_and_pt + notional * (spread_frac + impact_frac)) * mult
        return cost, breached, below_min


@dataclass(frozen=True)
class MixedCostModel:
    """Heterogeneous multi-sleeve cost router (e.g., U1 crypto perps + U2 Ireland UCITS ETFs).

    Routes each `TradeLeg` by its `cost_model_key` (falling back to `default_key` when `None`,
    failing closed on unknown keys), while delegating portfolio-level idle-cash carry and
    holding-drag calculations to `cash_model_key` and `holding_model_key` (both defaulting to
    `default_key`).
    """

    entries: tuple[tuple[str, CryptoCostModel | EtfCostModel], ...]
    default_key: str
    cash_model_key: str | None = None
    holding_model_key: str | None = None

    def __post_init__(self) -> None:
        if not self.entries:
            raise ValueError("MixedCostModel.entries 不能为空")
        seen: set[str] = set()
        for key, mdl in self.entries:
            if not isinstance(key, str) or not key.strip():
                raise ValueError("MixedCostModel 的模型键必须是非空字符串")
            if key in seen:
                raise ValueError(f"MixedCostModel 存在重复模型键：{key!r}")
            if not isinstance(mdl, (CryptoCostModel, EtfCostModel)):
                raise ValueError(f"MixedCostModel[{key!r}] 必须是 CryptoCostModel 或 EtfCostModel")
            seen.add(key)
        if self.default_key not in seen:
            raise ValueError(f"default_key {self.default_key!r} 不在 MixedCostModel 模型集合中")
        if self.cash_model_key is not None and self.cash_model_key not in seen:
            raise ValueError(
                f"cash_model_key {self.cash_model_key!r} 不在 MixedCostModel 模型集合中"
            )
        if self.holding_model_key is not None and self.holding_model_key not in seen:
            raise ValueError(
                f"holding_model_key {self.holding_model_key!r} 不在 MixedCostModel 模型集合中"
            )

    @classmethod
    def from_models(
        cls,
        models: Mapping[str, CryptoCostModel | EtfCostModel],
        *,
        default_key: str,
        cash_model_key: str | None = None,
        holding_model_key: str | None = None,
    ) -> MixedCostModel:
        """Build an immutable `MixedCostModel` from a `{key: model}` mapping."""
        if not models:
            raise ValueError("models 不能为空")
        entries = tuple(sorted(models.items(), key=lambda kv: kv[0]))
        return cls(
            entries=entries,
            default_key=default_key,
            cash_model_key=cash_model_key,
            holding_model_key=holding_model_key,
        )

    def model_for_key(self, key: str | None) -> CryptoCostModel | EtfCostModel:
        target = self.default_key if key is None else key
        for k, mdl in self.entries:
            if k == target:
                return mdl
        raise ValueError(f"未知的成本模型键：{target!r}")

    @property
    def name(self) -> str:
        joined = "+".join(k for k, _ in self.entries)
        return f"mixed({joined})"

    def config_dict(self) -> dict[str, object]:
        return {
            "model_type": "MixedCostModel",
            "output_currency": "USD",
            "default_key": self.default_key,
            "cash_model_key": self.cash_model_key,
            "holding_model_key": self.holding_model_key,
            "entries": {k: mdl.config_dict() for k, mdl in self.entries},
        }

    def config_sha256(self) -> str:
        return _config_sha256(self.config_dict())

    @property
    def idle_cash_model(self) -> str:
        return self.model_for_key(self.cash_model_key).idle_cash_model

    @property
    def dividend_withholding_tax_rate(self) -> float:
        return self.model_for_key(self.holding_model_key).dividend_withholding_tax_rate

    def holding_drag_per_period(
        self,
        periods_per_year: float,
        *,
        dividend_yield_annual: float | None = None,
    ) -> float:
        return self.model_for_key(self.holding_model_key).holding_drag_per_period(
            periods_per_year, dividend_yield_annual=dividend_yield_annual
        )

    def idle_cash_period_effect(
        self,
        *,
        capital_usd: float,
        idle_cash_weight: float,
        prev_idle_cash_weight: float,
        risk_free_return: float,
        periods_per_year: float,
        cost_multiplier: float = 1.0,
    ) -> tuple[float, float]:
        return self.model_for_key(self.cash_model_key).idle_cash_period_effect(
            capital_usd=capital_usd,
            idle_cash_weight=idle_cash_weight,
            prev_idle_cash_weight=prev_idle_cash_weight,
            risk_free_return=risk_free_return,
            periods_per_year=periods_per_year,
            cost_multiplier=cost_multiplier,
        )

    def leg_cost_usd(
        self,
        notional_usd: float,
        *,
        daily_vol: float,
        adv_usd: float,
        share_price_usd: float = 100.0,
        cost_multiplier: float = 1.0,
        cost_model_key: str | None = None,
    ) -> tuple[float, bool, bool]:
        """Delegate one trade leg once to its routed model and return USD execution cost."""
        return self.model_for_key(cost_model_key).leg_cost_usd(
            notional_usd,
            daily_vol=daily_vol,
            adv_usd=adv_usd,
            share_price_usd=share_price_usd,
            cost_multiplier=cost_multiplier,
        )


CostModel = CryptoCostModel | EtfCostModel | MixedCostModel


@dataclass(frozen=True)
class TradeLeg:
    """Single asset rebalance leg within one evaluation period (USD notional = capital_usd * |dw|).

    Model billing granularity: each non-zero `TradeLeg` (buy or sell) is billed ONCE as a single
    model trade/order under its routed `CostModel` (one brokerage minimum check, one external
    exchange-fee minimum check, and one fixed clearing fee, all returned in USD). This is a
    simulation model granularity and does not claim equivalence to broker per-child-fill billing
    when a live order splits across multiple exchange executions.
    """

    weight_delta: float
    adv_usd: float
    daily_vol: float
    share_price_usd: float = 100.0
    cost_model_key: str | None = None

    def __post_init__(self) -> None:
        _check_finite(self.weight_delta, "weight_delta")
        _check_positive(self.adv_usd, "adv_usd")
        _check_non_negative(self.daily_vol, "daily_vol")
        _check_positive(self.share_price_usd, "share_price_usd")
        if self.cost_model_key is not None and (
            not isinstance(self.cost_model_key, str) or not self.cost_model_key.strip()
        ):
            raise ValueError("cost_model_key 必须是非空字符串或 None")


@dataclass(frozen=True)
class PeriodExecution:
    """Per-period risky return, exposure split, funding, RF, optional dividend yield, and legs."""

    gross_return: float
    invested_weight: float
    idle_cash_weight: float = 0.0
    risk_free_return: float = 0.0
    funding_return: float = 0.0
    legs: tuple[TradeLeg, ...] = ()
    dividend_yield_annual: float | None = None

    def __post_init__(self) -> None:
        _check_finite(self.gross_return, "gross_return")
        _check_non_negative(self.invested_weight, "invested_weight")
        _check_non_negative(self.idle_cash_weight, "idle_cash_weight")
        _check_finite(self.risk_free_return, "risk_free_return")
        _check_finite(self.funding_return, "funding_return")
        if self.dividend_yield_annual is not None:
            _check_non_negative(self.dividend_yield_annual, "dividend_yield_annual")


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
    """Apply per-leg execution costs, holding drag, and realistic idle-cash rules at `capital_usd`.

    `cost_multiplier` scales execution friction (commissions + pass-through + spread + impact +
    idle-cash ETF/T-bill commissions) while statutory withholding tax and TER remain at 1x.
    """
    if len(executions) < 4:
        raise ValueError("executions 至少需要 4 期数据")
    cap = _check_positive(capital_usd, "capital_usd")
    ppy = _check_positive(periods_per_year, "periods_per_year")
    mult = _check_non_negative(cost_multiplier, "cost_multiplier")

    net_total: list[float] = []
    net_excess: list[float] = []
    exec_costs: list[float] = []
    hold_drags: list[float] = []
    idle_rets: list[float] = []
    turnovers: list[float] = []
    breached_periods = 0
    below_min_legs = 0
    prev_idle_w = 0.0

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
            leg_model = (
                cost_model.model_for_key(leg.cost_model_key)
                if isinstance(cost_model, MixedCostModel)
                else cost_model
            )
            leg_usd, breached, below_min = leg_model.leg_cost_usd(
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

        idle_carry, idle_exec = cost_model.idle_cash_period_effect(
            capital_usd=cap,
            idle_cash_weight=item.idle_cash_weight,
            prev_idle_cash_weight=prev_idle_w,
            risk_free_return=item.risk_free_return,
            periods_per_year=ppy,
            cost_multiplier=mult,
        )
        prev_idle_w = item.idle_cash_weight

        exec_frac = period_cost_usd / cap + idle_exec
        hold_rate = cost_model.holding_drag_per_period(
            ppy, dividend_yield_annual=item.dividend_yield_annual
        )
        hold_frac = item.invested_weight * hold_rate
        tot_ret = item.gross_return + item.funding_return + idle_carry - exec_frac - hold_frac
        exc_ret = tot_ret - item.risk_free_return

        net_total.append(tot_ret)
        net_excess.append(exc_ret)
        exec_costs.append(exec_frac)
        hold_drags.append(hold_frac)
        idle_rets.append(idle_carry - idle_exec)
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
    avg_annual_idle_cash_return: float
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
            "avg_annual_idle_cash_return": round(self.avg_annual_idle_cash_return, 6),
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
    idle_cash_model: str
    dividend_withholding_tax_rate: float
    stressed_cost_multiplier: float
    sharpe_floor_used: float
    peak_sharpe_annual: float
    peak_capital_usd: float | None
    min_viable_capital_usd: float | None
    optimal_capital_range_usd: tuple[float, float] | None
    max_capacity_usd: float | None
    points: tuple[CapacityPoint, ...]
    cost_model_sha256: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "label": self.label,
            "cost_model_name": self.cost_model_name,
            "cost_model_sha256": self.cost_model_sha256,
            "idle_cash_model": self.idle_cash_model,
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
            "| 资金规模 (USD) | 年化收益 | 净夏普 | t_hac | 最大回撤 | 执行成本 "
            "| 税/费拖累 | 闲置现金净息 "
            f"| {self.stressed_cost_multiplier:g}x成本夏普 | 参与率超限 | 可行 |\n"
            "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---:|"
        )
        rows = [header]
        for p in self.points:
            rows.append(
                f"| ${p.capital_usd:,.0f} | {p.cagr:.2%} | {p.sharpe_annual:.2f} | "
                f"{p.t_stat_hac:.2f} | {p.max_drawdown:.2%} | {p.avg_annual_exec_cost_drag:.2%} | "
                f"{p.avg_annual_holding_drag:.2%} | {p.avg_annual_idle_cash_return:.2%} | "
                f"{p.stressed_sharpe_annual:.2f} | "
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
        summary = (
            f"闲置现金口径：{self.idle_cash_model}｜最小可行本金：{min_txt}"
            f"｜最佳资金区间：{opt_txt}｜最大容量上限：{max_txt}"
        )
        return "\n".join([*rows, "", summary])


def _contiguous_segment_containing_peak(points: Sequence[CapacityPoint]) -> list[CapacityPoint]:
    """Return the single contiguous viable segment containing the highest-Sharpe viable point."""
    viable_indices = [i for i, p in enumerate(points) if p.viable]
    if not viable_indices:
        return []
    peak_idx = max(viable_indices, key=lambda i: points[i].sharpe_annual)
    lo = peak_idx
    while lo > 0 and points[lo - 1].viable:
        lo -= 1
    hi = peak_idx
    while hi + 1 < len(points) and points[hi + 1].viable:
        hi += 1
    return list(points[lo : hi + 1])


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
    enforce_min_trade_notional: bool = True,
    label: str = "",
) -> CapacityCurve:
    """Evaluate base (1x) and stressed (e.g. 2x) net metrics across `capital_grid_usd`.

    Landmarks (Decision 0009, protocol §8, Model B S5):
    - `sharpe_floor_used`: `capacity_ceiling_sharpe_fraction * sharpe_hurdle` when an explicit
      E2 `sharpe_hurdle` is provided, otherwise `capacity_ceiling_sharpe_fraction * peak_sharpe`.
    - A grid point is `viable` iff `sharpe_annual > 0`, `sharpe_annual >= sharpe_floor_used`,
      `stressed_cumulative_return > 0`, participation breaches stay within cap, and (when
      `enforce_min_trade_notional=True`) zero legs fall below exchange minimum trade notional.
    - All three landmarks (`min_viable_capital_usd`, `optimal_capital_range_usd`,
      `max_capacity_usd`) are restricted to the single contiguous viable segment containing the
      highest-Sharpe viable point (never bridging across non-viable holes).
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
    if type(enforce_min_trade_notional) is not bool:
        raise ValueError("enforce_min_trade_notional 必须是布尔值")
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
                "avg_annual_idle_cash_return": (sum(base_sim.idle_cash_returns) / n) * ppy,
                "participation_breach_fraction": base_sim.participation_breached_periods / n,
                "below_min_notional_legs": base_sim.below_min_notional_legs,
                "stressed_sharpe_annual": stress_eval.sharpe_annual,
                "stressed_cagr": stress_cagr,
                "stressed_cumulative_return": sum(stress_sim.net_excess_returns),
            }
        )

    # Determine peak Sharpe among executable (ADV & min-notional compliant) points.
    exec_ok = [
        r
        for r in raw_rows
        if float(r["participation_breach_fraction"]) <= max_participation_breach_fraction
        and (not enforce_min_trade_notional or int(r["below_min_notional_legs"]) == 0)
    ]
    peak_pool = exec_ok if exec_ok else raw_rows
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
        below_min = int(r["below_min_notional_legs"])
        viable = (
            sr > 0.0
            and sr >= sharpe_floor
            and stress_cum > 0.0
            and part_frac <= max_participation_breach_fraction
            and (not enforce_min_trade_notional or below_min == 0)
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
                avg_annual_idle_cash_return=float(r["avg_annual_idle_cash_return"]),
                participation_breach_fraction=part_frac,
                below_min_notional_legs=below_min,
                stressed_cost_multiplier=stress_mult,
                stressed_sharpe_annual=float(r["stressed_sharpe_annual"]),
                stressed_cagr=float(r["stressed_cagr"]),
                stressed_cumulative_return=stress_cum,
                viable=viable,
            )
        )

    seg = _contiguous_segment_containing_peak(points)
    if seg:
        min_viable = seg[0].capital_usd
        max_cap = seg[-1].capital_usd
        peak_in_seg_idx = max(range(len(seg)), key=lambda i: seg[i].sharpe_annual)
        best_viable_sr = seg[peak_in_seg_idx].sharpe_annual
        opt_cut = best_viable_sr * optimal_retention_ratio - 1e-12
        lo_opt = peak_in_seg_idx
        while lo_opt > 0 and seg[lo_opt - 1].sharpe_annual >= opt_cut:
            lo_opt -= 1
        hi_opt = peak_in_seg_idx
        while hi_opt + 1 < len(seg) and seg[hi_opt + 1].sharpe_annual >= opt_cut:
            hi_opt += 1
        opt_range: tuple[float, float] | None = (seg[lo_opt].capital_usd, seg[hi_opt].capital_usd)
    else:
        min_viable = None
        max_cap = None
        opt_range = None

    return CapacityCurve(
        label=label,
        cost_model_name=cost_model.name,
        cost_model_sha256=cost_model.config_sha256(),
        idle_cash_model=cost_model.idle_cash_model,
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


@dataclass(frozen=True)
class U2CapacitySuite:
    """Complete U2 ETF capacity report across all 3 idle-cash models (Model B Round-17 B1).

    Always reports `ibkr_cash`, `tbill_etf`, and `tbill_direct` side-by-side. For small
    capital (`< small_cap_conservative_threshold_usd`, default `$10,000`), the headline
    `conservative_min_viable_capital_usd` uses the most conservative of the three models.
    """

    label: str
    dividend_withholding_tax_rate: float
    small_cap_conservative_threshold_usd: float
    curves: dict[str, CapacityCurve]
    conservative_min_viable_capital_usd: float | None

    def to_dict(self) -> dict[str, object]:
        return {
            "label": self.label,
            "dividend_withholding_tax_rate": self.dividend_withholding_tax_rate,
            "small_cap_conservative_threshold_usd": self.small_cap_conservative_threshold_usd,
            "conservative_min_viable_capital_usd": self.conservative_min_viable_capital_usd,
            "curves": {k: v.to_dict() for k, v in self.curves.items()},
        }

    def format_markdown(self) -> str:
        cons_txt = (
            "无"
            if self.conservative_min_viable_capital_usd is None
            else f"${self.conservative_min_viable_capital_usd:,.0f}"
        )
        blocks = [
            f"### {self.label or 'U2 ETF 容量曲线三口径汇总'}"
            f"（股息预扣税 {self.dividend_withholding_tax_rate:.0%}）",
            f"小资金（< ${self.small_cap_conservative_threshold_usd:,.0f}）"
            f"最保守最小可行本金：**{cons_txt}**",
            "",
        ]
        for mode in U2_IDLE_CASH_MODELS:
            if mode in self.curves:
                blocks.append(f"#### 口径：`{mode}`")
                blocks.append(self.curves[mode].format_markdown())
                blocks.append("")
        return "\n".join(blocks).strip()


def build_u2_capacity_suite(
    executions: Sequence[PeriodExecution],
    base_model: EtfCostModel,
    *,
    periods_per_year: float,
    capital_grid_usd: Sequence[float] = DEFAULT_CAPITAL_GRID_USD,
    stressed_cost_multiplier: float = 2.0,
    trials: int = 1,
    ewc_nu: int | None = 12,
    sharpe_hurdle: float | None = None,
    small_cap_conservative_threshold_usd: float = 10_000.0,
    label: str = "",
) -> U2CapacitySuite:
    """Evaluate a U2 ETF strategy across all three idle-cash models (`ibkr_cash/tbill_etf/direct`).

    For capital strictly below `small_cap_conservative_threshold_usd` (`$10,000`), a capital point
    only qualifies for `conservative_min_viable_capital_usd` if ALL three idle-cash models judge
    it viable; at or above `$10,000`, `ibkr_cash` / best available viable floor applies.
    """
    thresh = _check_positive(
        small_cap_conservative_threshold_usd, "small_cap_conservative_threshold_usd"
    )
    curves: dict[str, CapacityCurve] = {}
    for mode in U2_IDLE_CASH_MODELS:
        curves[mode] = build_capacity_curve(
            executions,
            base_model.with_idle_cash_model(mode),
            periods_per_year=periods_per_year,
            capital_grid_usd=capital_grid_usd,
            stressed_cost_multiplier=stressed_cost_multiplier,
            trials=trials,
            ewc_nu=ewc_nu,
            sharpe_hurdle=sharpe_hurdle,
            label=f"{label} [{mode}]".strip(),
        )

    # Below $10,000: require ALL 3 idle-cash models' contiguous peak segments to cover `cap`.
    # At or above $10,000: accept earliest `cap` covered by any model's contiguous peak segment.
    grid = [p.capital_usd for p in curves[U2_IDLE_CASH_MODELS[0]].points]

    def _in_peak_segment(curve: CapacityCurve, cap: float) -> bool:
        return (
            curve.min_viable_capital_usd is not None
            and curve.max_capacity_usd is not None
            and curve.min_viable_capital_usd <= cap <= curve.max_capacity_usd
        )

    conservative_min: float | None = None
    for cap in grid:
        if cap < thresh:
            if all(_in_peak_segment(curves[m], cap) for m in U2_IDLE_CASH_MODELS):
                conservative_min = cap
                break
        elif any(_in_peak_segment(curves[m], cap) for m in U2_IDLE_CASH_MODELS):
            conservative_min = cap
            break

    return U2CapacitySuite(
        label=label,
        dividend_withholding_tax_rate=base_model.dividend_withholding_tax_rate,
        small_cap_conservative_threshold_usd=thresh,
        curves=curves,
        conservative_min_viable_capital_usd=conservative_min,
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
    enforce_min_trade_notional: bool = True,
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
        enforce_min_trade_notional=enforce_min_trade_notional,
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
) -> dict[str, U2CapacitySuite]:
    """Compare U2 ETF capacity suites (all 3 idle-cash models) across 0% vs 30% dividend tax."""
    if not tax_rates:
        raise ValueError("tax_rates 不能为空")
    out: dict[str, U2CapacitySuite] = {}
    for rate in tax_rates:
        r = _check_non_negative(rate, "tax_rate")
        pct = round(r * 100)
        key = f"tax_{pct}pct"
        sub_label = f"{label} ({pct}% dividend tax)".strip()
        out[key] = build_u2_capacity_suite(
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
