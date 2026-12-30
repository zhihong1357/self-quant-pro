"""Unified portfolio, canonical Track S TSMOM sleeve, and signal admission engine.

Implements Decision 0009, Decision 0030, and Decision 0044 (including Model B Round-17 B1, B2,
S2, S4, and S7).

Pure deterministic math with zero I/O and zero new external dependencies (stdlib +
`sqp.research.gates`, `sqp.research.calibration`, `sqp.research.costs`).

Strict causality guarantee:
Every weight, volatility scale, small-capital sleeve cap, Layer 1 portfolio 3.5-sigma
hard drawdown halving, Layer 2 per-sleeve Page CUSUM kill switch, and TSMOM trend signal
at period `t` depends ONLY on observations strictly prior to `t` (`0 .. t-1`).

Idle-cash and funding conventions:
- Neither `tsmom_sleeve_returns` nor `combine_sleeves` ever bakes free risk-free interest into
  sleeve returns; all idle cash (both sleeve-internal cash from `internal_invested_weights` and
  outer unallocated portfolio cash) is consolidated into `idle_cash_weight` and priced through
  the same realistic `costs.EtfCostModel(idle_cash_model=...)` schedule.
- For U1 perpetual sleeves, funding carry may either be included directly inside `returns` or
  supplied separately via `SleeveSeries.funding_returns` (never both).
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from sqp.research import _calendars, calibration, costs, gates

VALID_TRACKS = frozenset({"track_s", "track_a"})
VALID_ADMISSION_MODES = frozenset({"marginal_contribution", "precommitted_pool"})
VALID_RISK_BUDGETING_METHODS = frozenset({"inverse_ewma_vol", "corr_penalized_inverse_vol"})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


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
    """One Track S or Track A return sleeve entering the G4 unified portfolio model.

    Return-basis convention (Model B Round-19 S1):
    - Any portion NOT counted as invested (`is_long_only=False` whole sleeve, or the
      `1 - internal_invested_weights` portion of a long-only sleeve) MUST provide pure
      self-financing excess returns with ZERO embedded risk-free interest (otherwise
      `combine_sleeves` would double-count RF on the idle-cash leg).
    - Consequently, whenever `internal_invested_weights[t] == 0`, `returns[t]` MUST equal `0.0`,
      and `|returns[t]| <= internal_invested_weights[t] + 1e-12` (checked fail-closed in
      `__post_init__`, S1/R3).
    - **R3 single-period move premise (Model B Round-21 N2)**: the bound
      `|returns[t]| <= internal_invested_weights[t]` assumes single-period risky-asset price moves
      do not exceed 100% (`|r_t| <= 1.0`). This holds for U2 daily broad-market ETFs, and MUST be
      re-evaluated before introducing leveraged/volatility products, lower-frequency bars, or
      crypto sleeves using `internal_invested_weights`.
    - For U2 dynamic sleeves (e.g. `TsmomSleeveResult`), use `.to_sleeve_series()`, which passes
      pure risky returns `w * r`, `internal_turnovers`, and `internal_invested_weights = w`.
    - For U1 perpetual sleeves, funding carry may either be included in `returns` or passed
      separately via `funding_returns` (never both).
    """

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
    dividend_yield_annual: float | None = None
    funding_returns: tuple[float, ...] | None = None
    calendar_id: str | None = None
    cost_model_key: str | None = None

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
                v = _check_non_negative(iw, f"{self.sleeve_id}.internal_invested_weights[{idx}]")
                if v > 1.0 + 1e-12:
                    raise ValueError(
                        f"{self.sleeve_id}.internal_invested_weights[{idx}] 不能超过 1.0"
                    )
                if v <= 1e-15 and abs(self.returns[idx]) > 1e-12:
                    raise ValueError(
                        f"{self.sleeve_id} 在第 {idx} 期已投资权重为 0，但 returns[{idx}]="
                        f"{self.returns[idx]} 非零（槽内闲置部分不得混入无风险利率，门禁 S1）"
                    )
                if abs(self.returns[idx]) > v + 1e-12:
                    raise ValueError(
                        f"{self.sleeve_id} 在第 {idx} 期 |returns[{idx}]|={abs(self.returns[idx])}"
                        f" 超过已投资权重 {v}（单期非杠杆槽收益不可能超过 100% × 已投资权重，R3）"
                    )
        if self.dividend_yield_annual is not None:
            _check_non_negative(
                self.dividend_yield_annual, f"{self.sleeve_id}.dividend_yield_annual"
            )
        if self.funding_returns is not None:
            if len(self.funding_returns) != len(self.dates):
                raise ValueError(f"{self.sleeve_id}.funding_returns 长度与 dates 不一致")
            for idx, fr in enumerate(self.funding_returns):
                _check_finite(fr, f"{self.sleeve_id}.funding_returns[{idx}]")
        if self.calendar_id is not None and (
            not isinstance(self.calendar_id, str)
            or self.calendar_id not in _calendars.ALLOWED_CALENDAR_IDS
        ):
            allowed = "/".join(sorted(_calendars.ALLOWED_CALENDAR_IDS))
            raise ValueError(
                f"{self.sleeve_id}.calendar_id 非法：{self.calendar_id!r}（仅允许 {allowed}）"
            )
        if self.cost_model_key is not None and (
            not isinstance(self.cost_model_key, str) or not self.cost_model_key.strip()
        ):
            raise ValueError(f"{self.sleeve_id}.cost_model_key 必须是非空字符串或 None")


@dataclass(frozen=True)
class UnifiedModelConfig:
    """Frozen-default configuration for the G4 unified portfolio model (Decision 0044, 0060)."""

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
    idle_cash_model: str = "ibkr_cash"
    ewc_nu: int | None = 12
    trials: int = 1
    risk_budgeting_method: str = "inverse_ewma_vol"
    ewma_corr_half_life: float = 40.0
    min_corr_periods: int = 20
    drawdown_tiers: tuple[tuple[float, float], ...] = ()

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
        if self.idle_cash_model not in costs.VALID_IDLE_CASH_MODELS:
            raise ValueError(
                f"idle_cash_model 必须是 {'/'.join(sorted(costs.VALID_IDLE_CASH_MODELS))} 之一"
            )
        if isinstance(self.trials, bool) or self.trials < 1:
            raise ValueError("trials 必须是正整数")
        if self.risk_budgeting_method not in VALID_RISK_BUDGETING_METHODS:
            raise ValueError(
                "risk_budgeting_method 必须是 "
                f"{'/'.join(sorted(VALID_RISK_BUDGETING_METHODS))} 之一"
            )
        _check_positive(self.ewma_corr_half_life, "ewma_corr_half_life")
        if (
            isinstance(self.min_corr_periods, bool)
            or not isinstance(self.min_corr_periods, int)
            or self.min_corr_periods < 2
        ):
            raise ValueError("min_corr_periods 必须是不少于 2 的整数")
        if not isinstance(self.drawdown_tiers, tuple):
            raise ValueError("drawdown_tiers 必须是 (回撤门槛, 风险缩放系数) 元组的元组")
        prev_dd: float | None = None
        prev_sc: float | None = None
        for idx, tier in enumerate(self.drawdown_tiers):
            if not isinstance(tier, tuple) or len(tier) != 2:
                raise ValueError(f"drawdown_tiers[{idx}] 必须是二元组 (threshold, risk_scale)")
            dd_thr = _check_positive(tier[0], f"drawdown_tiers[{idx}][0]")
            dd_sc = _check_positive(tier[1], f"drawdown_tiers[{idx}][1]")
            if dd_thr >= 1.0:
                raise ValueError(f"drawdown_tiers[{idx}] 回撤门槛必须小于 1.0")
            if dd_sc >= 1.0:
                raise ValueError(f"drawdown_tiers[{idx}] 风险缩放系数必须小于 1.0")
            if prev_dd is not None and dd_thr <= prev_dd:
                raise ValueError("drawdown_tiers 的回撤门槛必须严格递增")
            if prev_sc is not None and dd_sc >= prev_sc:
                raise ValueError("drawdown_tiers 的风险缩放系数必须严格递减")
            prev_dd = dd_thr
            prev_sc = dd_sc


def _hash_sleeve_series(sleeve: SleeveSeries) -> str:
    """Canonical SHA-256 fingerprint over ALL fields of a `SleeveSeries` (Model B Round-20 R1).

    Intentional strictness (Model B Round-21 N3): hashes all `SleeveSeries` fields — including
    account-layer metadata (`adv_usd`, `share_price_usd`, `dividend_yield_annual`,
    `calendar_id`, `cost_model_key`) — plus all 6 `CusumSpec` fields, ensuring baseline and
    augmented admission runs use identical data snapshots.
    """
    h = hashlib.sha256()

    def _u(s: str) -> None:
        h.update(s.encode("utf-8"))
        h.update(b"\n")

    _u(f"sleeve_id={sleeve.sleeve_id}")
    _u(f"track={sleeve.track}")
    _u(f"role={sleeve.role}")
    _u(f"risk_budget={float(sleeve.risk_budget):.17g}")
    _u(f"is_long_only={int(sleeve.is_long_only)}")
    _u(f"adv_usd={float(sleeve.adv_usd):.17g}")
    _u(f"share_price_usd={float(sleeve.share_price_usd):.17g}")
    if sleeve.dividend_yield_annual is None:
        _u("dividend_yield_annual=none")
    else:
        _u(f"dividend_yield_annual={float(sleeve.dividend_yield_annual):.17g}")
    _u(f"calendar_id={sleeve.calendar_id or 'none'}")
    _u(f"cost_model_key={sleeve.cost_model_key or 'none'}")
    if sleeve.cusum_spec is None:
        _u("cusum_spec=none")
    else:
        cs = sleeve.cusum_spec
        _u(
            f"cusum_spec={float(cs.baseline_sharpe_annual):.17g},"
            f"{float(cs.periods_per_year):.17g},"
            f"{float(cs.warn_h):.17g},"
            f"{float(cs.retire_h):.17g},"
            f"{float(cs.haircut):.17g},"
            f"{float(cs.slack_fraction):.17g}"
        )
    _u(f"n={len(sleeve.dates)}")
    for dt, r in zip(sleeve.dates, sleeve.returns, strict=True):
        _u(f"d={dt.isoformat()}:{float(r):.17g}")
    for name, seq in (
        ("internal_turnovers", sleeve.internal_turnovers),
        ("internal_invested_weights", sleeve.internal_invested_weights),
        ("funding_returns", sleeve.funding_returns),
    ):
        if seq is None:
            _u(f"{name}=none")
        else:
            _u(f"{name}=present")
            for val in seq:
                _u(f"{float(val):.17g}")
    return h.hexdigest()


@dataclass(frozen=True)
class UnifiedRunSettings:
    """Recorded run settings & sleeve fingerprints for admission verification (S2/S1c/R1)."""

    config: UnifiedModelConfig
    one_way_cost_rate: float
    stressed_cost_multiplier: float
    risk_free_sha256: str
    non_long_only_sleeves: tuple[str, ...] = ()
    sleeve_fingerprints: tuple[tuple[str, str], ...] = ()

    def skill_basis_key(self) -> tuple[object, ...]:
        """Settings that govern `skill_*` returns (excludes account-only capital/idle choices)."""
        c = self.config
        return (
            c.periods_per_year,
            c.ewma_vol_half_life,
            c.min_vol_periods,
            c.vol_floor_annual,
            c.target_annual_vol,
            c.max_gross_leverage,
            c.max_single_sleeve_weight,
            c.no_trade_band_abs,
            c.full_exit_bypasses_band,
            c.hard_drawdown_cap_sigma,
            c.hard_drawdown_risk_scale,
            c.rebalance_every_n_periods,
            c.ewc_nu,
            c.trials,
            c.risk_budgeting_method,
            c.ewma_corr_half_life,
            c.min_corr_periods,
            c.drawdown_tiers,
            self.one_way_cost_rate,
            self.stressed_cost_multiplier,
            self.risk_free_sha256,
        )


def hash_risk_free_series(
    timeline: Sequence[date],
    risk_free_returns: Mapping[date, float] | Sequence[float] | None,
) -> str:
    """Canonical SHA-256 fingerprint of an RF series aligned to `timeline` (`'none'` if omitted).

    Shared by `combine_sleeves`, `tsmom_sleeve_returns`, and `replay.py` so Gate E can
    machine-verify date-for-date RF equality between study code and runner (Model B R2 #2).
    """
    if risk_free_returns is None:
        return "none"
    h = hashlib.sha256()
    if isinstance(risk_free_returns, Mapping):
        for dt in timeline:
            h.update(f"{dt.isoformat()}:{float(risk_free_returns[dt]):.17g}\n".encode("ascii"))
    else:
        if len(risk_free_returns) != len(timeline):
            raise ValueError("risk_free_returns 长度与 timeline 不一致")
        for dt, val in zip(timeline, risk_free_returns, strict=True):
            h.update(f"{dt.isoformat()}:{float(val):.17g}\n".encode("ascii"))
    return h.hexdigest()


@dataclass(frozen=True)
class UnifiedModelResult:
    """Output of `combine_sleeves`: account returns, fixed skill returns, and executions.

    Two-basis separation (Model B Round-18 B3, Round-19 B4/S3, Round-20 R1/R2, Round-21 R4):
    - `skill_total_returns`, `skill_excess_returns`, `skill_stressed_excess_returns`, and
      `evaluation` ALWAYS reflect the standard portfolio unconstrained by the small-capital
      position cap (`idle_cash_model="risk_free"`, idle cash earns `idle_weight * rf` with zero
      idle fees) — strictly invariant to `capital_usd` (including `< $3,000`) and account
      `idle_cash_model`. When `risk_free_returns is None`, ALL FOUR statistical-basis outputs
      (`skill_total_returns`, `skill_excess_returns`, `skill_stressed_excess_returns`, and
      `evaluation`) fail closed to `None` (per R2 #1 & R4 / Decision 0045 so omitted RF can never
      silently understate Gate E total returns or resurrect B3 in admission / self-evaluation).
      Multi-sleeve Gate E guarded adjudication MUST pass frozen 3M CMT `risk_free_returns` and
      submit `skill_total_returns` plus `run_settings.risk_free_sha256` (NEVER `net_total_returns`).
    - `weights_history`, `executions`, `net_total_returns`, `net_excess_returns`, and
      `stressed_excess_returns` reflect the real account portfolio under `(capital_usd,
      idle_cash_model)` — INCLUDING the `< $3,000` small-capital position cap — strictly for
      capacity curves, minimum viable capital, and personal return estimation.
    """

    dates: tuple[date, ...]
    gross_returns: tuple[float, ...]
    net_total_returns: tuple[float, ...]
    net_excess_returns: tuple[float, ...]
    stressed_excess_returns: tuple[float, ...]
    skill_total_returns: tuple[float, ...] | None
    skill_excess_returns: tuple[float, ...] | None
    skill_stressed_excess_returns: tuple[float, ...] | None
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
    run_settings: UnifiedRunSettings | None = None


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
    idle_cash_cost_model: costs.EtfCostModel | None = None,
) -> UnifiedModelResult:
    """Combine Track S and Track A sleeves under strictly causal risk budgeting and kill switches.

    Every period `t` executes in exact causal order:
    1. Read lagged sleeve EWMA vol (`t-1`) and lagged Layer 2 CUSUM state (`t-1`);
    2. Apply small-capital position cap (`capital_usd < small_capital_threshold_usd`);
    3. Compute inverse-EWMA-vol risk-budget weights capped at `max_single_sleeve_weight`;
    4. Scale to `target_annual_vol` via lagged EWMA portfolio vol (capped at `max_gross_leverage`);
    5. Apply Layer 1 portfolio `3.5*sigma` hard drawdown halving from equity strictly through `t-1`;
    6. Apply rebalance cadence + `gates.apply_no_trade_band` (full exits & kill switches bypass);
    7. Realize period `t` risky returns + funding + unified idle-cash return (via realistic
       `idle_cash_model` applied to BOTH sleeve-internal and portfolio-level idle cash), emit
       `PeriodExecution` for capacity curves, and update causal trackers for `t+1`.

    Fail-closed RF guard (Model B S2): when `risk_free_returns` is provided, every date in the
    union timeline MUST be present in `risk_free_returns` (missing dates raise ValueError).
    """
    if not sleeves:
        raise ValueError("sleeves 不能为空")
    cap = _check_positive(capital_usd, "capital_usd")
    cost_rate = _check_non_negative(one_way_cost_rate, "one_way_cost_rate")
    stress_mult = _check_positive(stressed_cost_multiplier, "stressed_cost_multiplier")

    cash_model = (
        idle_cash_cost_model
        if idle_cash_cost_model is not None
        else costs.EtfCostModel.ibkr_pro_tiered(idle_cash_model=config.idle_cash_model)
    )

    sleeve_map: dict[str, SleeveSeries] = {}
    for s in sleeves:
        if s.sleeve_id in sleeve_map:
            raise ValueError(f"sleeve_id 重复：{s.sleeve_id!r}")
        sleeve_map[s.sleeve_id] = s

    # Build calendar union and verify RF coverage up front (Model B S2: fail closed).
    timeline = tuple(sorted({d for s in sleeves for d in s.dates}))
    if risk_free_returns is not None:
        missing_rf = [d.isoformat() for d in timeline if d not in risk_free_returns]
        if missing_rf:
            sample = "、".join(missing_rf[:5])
            raise ValueError(
                f"无风险利率序列缺少 {len(missing_rf)} 个日期（如 {sample}），拒绝静默按 0 填充"
            )

    date_to_idx: dict[str, dict[date, int]] = {}
    sleeve_vols: dict[str, list[float | None]] = {}
    sleeve_ppy_map: dict[str, float] = {}
    sleeve_cusum_after: dict[str, list[float]] = {}
    sleeve_cusum_final: dict[str, str] = {}

    for s in sleeves:
        date_to_idx[s.sleeve_id] = {d: i for i, d in enumerate(s.dates)}
        sleeve_ppy = (
            252.0
            if (
                s.calendar_id == "nyse_trading_days"
                and math.isclose(config.periods_per_year, 365.0, abs_tol=1e-9)
            )
            else config.periods_per_year
        )
        sleeve_ppy_map[s.sleeve_id] = sleeve_ppy
        vols = gates.ewma_volatility(
            s.returns,
            half_life=config.ewma_vol_half_life,
            periods_per_year=sleeve_ppy,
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
            after_scales = [1.0] * len(s.returns)
            for k in range(offset, len(s.returns)):
                after_scales[k] = cres.steps[k - offset].risk_scale
            sleeve_cusum_after[s.sleeve_id] = after_scales
            sleeve_cusum_final[s.sleeve_id] = cres.final_state
        else:
            sleeve_cusum_after[s.sleeve_id] = [1.0] * len(s.returns)
            sleeve_cusum_final[s.sleeve_id] = "normal"

    # Strictly causal pairwise EWMA correlations on common trading dates (Decision 0060).
    pair_common_idx: dict[tuple[str, str], dict[date, int]] = {}
    pair_corrs: dict[tuple[str, str], list[float | None]] = {}
    pair_last_idx: dict[tuple[str, str], int] = {}
    if config.risk_budgeting_method == "corr_penalized_inverse_vol" and len(sleeves) >= 2:
        for i in range(len(sleeves)):
            for j in range(i + 1, len(sleeves)):
                s_a, s_b = sleeves[i], sleeves[j]
                key = (
                    (s_a.sleeve_id, s_b.sleeve_id)
                    if s_a.sleeve_id < s_b.sleeve_id
                    else (s_b.sleeve_id, s_a.sleeve_id)
                )
                s1, s2 = sleeve_map[key[0]], sleeve_map[key[1]]
                common_dates = sorted(set(date_to_idx[key[0]]) & set(date_to_idx[key[1]]))
                pair_common_idx[key] = {d: idx for idx, d in enumerate(common_dates)}
                pair_last_idx[key] = -1
                if len(common_dates) >= config.min_corr_periods:
                    r1 = [s1.returns[date_to_idx[key[0]][d]] for d in common_dates]
                    r2 = [s2.returns[date_to_idx[key[1]][d]] for d in common_dates]
                    pair_corrs[key] = gates.ewma_correlation(
                        r1,
                        r2,
                        half_life=config.ewma_corr_half_life,
                        min_periods=config.min_corr_periods,
                    )
                else:
                    pair_corrs[key] = []

    # Incremental causal EWMA variance tracker for pre-vol-scale `unit_weights` returns (Bug #1).
    alpha_p = gates.ewma_alpha(half_life=config.ewma_vol_half_life)
    decay_p = 1.0 - alpha_p
    ann_factor = math.sqrt(config.periods_per_year)
    p_var_num = 0.0
    p_var_den = 0.0
    p_active_obs = 0

    cur_eq = 1.0
    peak_eq = 1.0
    dd_active = False
    dd_tier_idx = -1
    dd_threshold = config.hard_drawdown_cap_sigma * config.target_annual_vol
    pending_dd_rebal_sids: set[str] = set()
    drifted_weights: dict[str, float] = {}
    last_obs_idx: dict[str, int | None] = {s.sleeve_id: None for s in sleeves}
    prev_idle_cash = 0.0

    gross_list: list[float] = []
    net_total_list: list[float] = []
    net_excess_list: list[float] = []
    stressed_excess_list: list[float] = []
    skill_total_list: list[float] = []
    skill_excess_list: list[float] = []
    skill_stressed_excess_list: list[float] = []
    turnover_list: list[float] = []
    idle_list: list[float] = []
    weights_hist: list[dict[str, float]] = []
    dd_hist: list[bool] = []
    executions: list[costs.PeriodExecution] = []

    for t, dt in enumerate(timeline):
        # 1. Identify eligible sleeves & deterministic market closures strictly from obs < dt.
        closed_sids: set[str] = set()
        eligible: list[tuple[SleeveSeries, int, float, float]] = []
        for s in sleeves:
            k_now = date_to_idx[s.sleeve_id].get(dt)
            if k_now is not None:
                prev_k = k_now - 1
            else:
                prev_seen = last_obs_idx[s.sleeve_id]
                if (
                    s.calendar_id is not None
                    and prev_seen is not None
                    and not _calendars.is_trading_day(s.calendar_id, dt)
                ):
                    closed_sids.add(s.sleeve_id)
                    prev_k = prev_seen
                else:
                    continue
            if prev_k < config.min_vol_periods - 1:
                continue
            prev_vol = sleeve_vols[s.sleeve_id][prev_k]
            if prev_vol is None:
                continue
            c_scale = sleeve_cusum_after[s.sleeve_id][prev_k]
            if c_scale <= 0.0:
                continue
            eligible.append((s, prev_k, max(config.vol_floor_annual, prev_vol), c_scale))

        # 2. Small-capital position cap (static risk_budget ordering, zero return peeking).
        if (
            cap < config.small_capital_threshold_usd
            and len(eligible) > config.small_capital_max_positions
        ):
            eligible.sort(key=lambda item: (-item[0].risk_budget, item[0].sleeve_id))
            eligible = eligible[: config.small_capital_max_positions]

        # 3. Risk budgeting: inverse EWMA vol, or clone-invariant correlation-penalized sizing.
        rho_map: dict[tuple[str, str], float] = {}
        if config.risk_budgeting_method == "corr_penalized_inverse_vol":
            elig_ids = [item[0].sleeve_id for item in eligible]
            for i_idx, sid_a in enumerate(elig_ids):
                for sid_b in elig_ids[i_idx + 1 :]:
                    key = (sid_a, sid_b) if sid_a < sid_b else (sid_b, sid_a)
                    c_idx = pair_last_idx.get(key, -1)
                    c_series = pair_corrs.get(key, [])
                    val = c_series[c_idx] if (0 <= c_idx < len(c_series)) else None
                    rho_map[key] = 0.0 if val is None else float(val)
            raw_scores: dict[str, float] = {}
            for s, _, prev_vol, c_scale in eligible:
                crowd = 1.0
                for other_s, _, _, _ in eligible:
                    if other_s.sleeve_id == s.sleeve_id:
                        continue
                    key = (
                        (s.sleeve_id, other_s.sleeve_id)
                        if s.sleeve_id < other_s.sleeve_id
                        else (other_s.sleeve_id, s.sleeve_id)
                    )
                    crowd += max(0.0, rho_map.get(key, 0.0))
                raw_scores[s.sleeve_id] = (s.risk_budget * c_scale) / (prev_vol * crowd)
        else:
            raw_scores = {
                s.sleeve_id: (s.risk_budget * c_scale) / prev_vol
                for s, _, prev_vol, c_scale in eligible
            }
        unit_weights = _allocate_capped_weights(
            raw_scores,
            max_weight=min(1.0, config.max_single_sleeve_weight),
        )

        # 4. Lagged portfolio volatility targeting (tracks pre-vol-scale `unit_weights`, Bug #1).
        prev_vol_map = {s.sleeve_id: prev_vol for s, _, prev_vol, _ in eligible}
        if unit_weights:
            if config.risk_budgeting_method == "corr_penalized_inverse_vol":
                u_items = list(unit_weights.items())
                var_ex = 0.0
                for i_idx, (si, wi) in enumerate(u_items):
                    vi = prev_vol_map[si]
                    var_ex += (wi * vi) * (wi * vi)
                    for sj, wj in u_items[i_idx + 1 :]:
                        vj = prev_vol_map[sj]
                        key = (si, sj) if si < sj else (sj, si)
                        var_ex += 2.0 * wi * wj * vi * vj * rho_map.get(key, 0.0)
                ex_ante_vol = math.sqrt(max(0.0, var_ex))
            else:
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

        # 5. Layer 1 portfolio drawdown cap (legacy 3.5-sigma or stepped `drawdown_tiers`).
        dd_prev = 1.0 - (cur_eq / peak_eq) if peak_eq > 0.0 else 1.0
        if config.drawdown_tiers:
            prev_dd_tier = dd_tier_idx
            hit_idx = -1
            for idx, (thr, _) in enumerate(config.drawdown_tiers):
                if dd_prev >= thr:
                    hit_idx = idx
            if hit_idx > dd_tier_idx:
                dd_tier_idx = hit_idx
            elif dd_tier_idx >= 0 and cur_eq >= peak_eq:
                dd_tier_idx = -1
            dd_active = dd_tier_idx >= 0
            dd_risk_scale = 1.0 if dd_tier_idx < 0 else config.drawdown_tiers[dd_tier_idx][1]
            dd_just_triggered = dd_tier_idx > prev_dd_tier
            bypass_band_for_dd = dd_just_triggered
            if dd_tier_idx < 0:
                pending_dd_rebal_sids.clear()
        else:
            was_dd_active = dd_active
            if dd_prev >= dd_threshold:
                dd_active = True
            elif dd_active and cur_eq >= peak_eq:
                dd_active = False
            dd_risk_scale = config.hard_drawdown_risk_scale if dd_active else 1.0
            dd_just_triggered = dd_active and not was_dd_active
            bypass_band_for_dd = False
            if not dd_active:
                pending_dd_rebal_sids.clear()

        if dd_risk_scale < 1.0:
            target_weights = {sid: w * dd_risk_scale for sid, w in unscaled_target.items()}
        else:
            target_weights = dict(unscaled_target)

        # 6. Rebalance cadence + no-trade band + market-closure freeze (Bug #2).
        held_closed = {
            sid: w for sid, w in drifted_weights.items() if sid in closed_sids and w > 1e-15
        }
        drifted_open = {sid: w for sid, w in drifted_weights.items() if sid not in closed_sids}
        target_open = {
            sid: w
            for sid, w in target_weights.items()
            if sid not in closed_sids and dt in date_to_idx[sid]
        }
        closed_gross = sum(held_closed.values())
        open_gross_cap = max(0.0, config.max_gross_leverage - closed_gross)
        target_open_sum = sum(target_open.values())
        if target_open_sum > open_gross_cap + 1e-12 and target_open_sum > 0.0:
            shrink = open_gross_cap / target_open_sum
            target_open = {sid: w * shrink for sid, w in target_open.items()}

        if dd_just_triggered and held_closed:
            pending_dd_rebal_sids.update(held_closed)
        reopened_dd_sids = {
            sid
            for sid in pending_dd_rebal_sids
            if sid not in closed_sids and dt in date_to_idx[sid]
        }
        if reopened_dd_sids:
            pending_dd_rebal_sids.difference_update(reopened_dd_sids)
            if config.drawdown_tiers:
                bypass_band_for_dd = True

        has_forced_exit = any(
            drifted_open.get(sid, 0.0) > 0.0 and target_open.get(sid, 0.0) == 0.0
            for sid in drifted_open
        )
        is_rebal_day = (
            (t % config.rebalance_every_n_periods == 0)
            or has_forced_exit
            or dd_just_triggered
            or bool(reopened_dd_sids)
        )

        if is_rebal_day:
            if drifted_open or target_open:
                eff_band = 0.0 if bypass_band_for_dd else config.no_trade_band_abs
                new_open = _apply_leveraged_band(
                    drifted_open,
                    target_open,
                    max_gross_leverage=config.max_gross_leverage,
                    band_abs=eff_band,
                    full_exit_bypasses_band=config.full_exit_bypasses_band,
                )
                # Delisted/absent open sleeves can never remain held even if bypass=False.
                new_open = {sid: w for sid, w in new_open.items() if dt in date_to_idx[sid]}
            else:
                new_open = {}
            new_weights = {**held_closed, **new_open}
        else:
            new_open = {
                sid: w for sid, w in drifted_open.items() if dt in date_to_idx[sid] and w > 1e-15
            }
            new_weights = {**held_closed, **new_open}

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
                s_ann = math.sqrt(sleeve_ppy_map[sid])
                if k_now is not None and k_now >= 1 and sleeve_vols[sid][k_now - 1] is not None:
                    est_daily_vol = float(sleeve_vols[sid][k_now - 1]) / s_ann
                else:
                    est_daily_vol = config.target_annual_vol / ann_factor
                legs.append(
                    costs.TradeLeg(
                        weight_delta=eff_dw,
                        adv_usd=s_obj.adv_usd,
                        daily_vol=max(1e-4, est_daily_vol),
                        share_price_usd=s_obj.share_price_usd,
                        cost_model_key=s_obj.cost_model_key,
                    )
                )

        # 7. Realize period t risky returns, funding, and unified idle-cash return (B1 #2).
        sleeve_contrib = 0.0
        funding_contrib = 0.0
        unit_contrib = 0.0
        for sid, w in new_weights.items():
            s_obj = sleeve_map[sid]
            k_now = date_to_idx[sid].get(dt)
            if k_now is None:
                continue
            sleeve_contrib += w * s_obj.returns[k_now]
            if s_obj.funding_returns is not None:
                funding_contrib += w * s_obj.funding_returns[k_now]
        for sid, uw in unit_weights.items():
            s_obj = sleeve_map[sid]
            k_now = date_to_idx[sid].get(dt)
            if k_now is None:
                continue
            unit_contrib += uw * s_obj.returns[k_now]
            if s_obj.funding_returns is not None:
                unit_contrib += uw * s_obj.funding_returns[k_now]

        # Actual risky invested weight (market-closed holdings remain invested over closures).
        taxable_invested = 0.0
        div_weighted_sum = 0.0
        div_weight_total = 0.0
        for sid, w in new_weights.items():
            s_obj = sleeve_map[sid]
            if not s_obj.is_long_only:
                continue
            k_now = date_to_idx[sid].get(dt)
            k_inv = k_now if k_now is not None else last_obs_idx[sid]
            if s_obj.internal_invested_weights is not None and k_inv is not None:
                eff_inv = w * s_obj.internal_invested_weights[k_inv]
            else:
                eff_inv = w
            taxable_invested += eff_inv
            if s_obj.dividend_yield_annual is not None and eff_inv > 0.0:
                div_weighted_sum += eff_inv * s_obj.dividend_yield_annual
                div_weight_total += eff_inv

        # Unified idle cash = BOTH sleeve-internal cash AND portfolio-level unallocated cash!
        total_idle_cash = max(0.0, 1.0 - taxable_invested)
        period_div_yield = div_weighted_sum / div_weight_total if div_weight_total > 1e-12 else None
        rf_t = (
            0.0 if risk_free_returns is None else _check_finite(risk_free_returns[dt], f"rf[{dt}]")
        )

        idle_carry_1x, idle_exec_1x = cash_model.idle_cash_period_effect(
            capital_usd=cap,
            idle_cash_weight=total_idle_cash,
            prev_idle_cash_weight=prev_idle_cash,
            risk_free_return=rf_t,
            periods_per_year=config.periods_per_year,
            cost_multiplier=1.0,
        )
        idle_carry_st, idle_exec_st = cash_model.idle_cash_period_effect(
            capital_usd=cap,
            idle_cash_weight=total_idle_cash,
            prev_idle_cash_weight=prev_idle_cash,
            risk_free_return=rf_t,
            periods_per_year=config.periods_per_year,
            cost_multiplier=stress_mult,
        )
        prev_idle_cash = total_idle_cash

        # Fixed capital-invariant statistical basis (`idle_cash_model="risk_free"`, Model B B3).
        skill_gross_t = sleeve_contrib + funding_contrib + total_idle_cash * rf_t
        skill_net_total_t = skill_gross_t - turnover_t * cost_rate
        skill_excess_t = skill_net_total_t - rf_t
        skill_stressed_excess_t = (skill_gross_t - turnover_t * cost_rate * stress_mult) - rf_t

        # Account-level return under selected `(capital_usd, idle_cash_model)` for personal view.
        gross_t = sleeve_contrib + funding_contrib + idle_carry_1x
        net_total_t = gross_t - turnover_t * cost_rate - idle_exec_1x
        net_excess_t = net_total_t - rf_t
        stressed_total_t = (
            sleeve_contrib
            + funding_contrib
            + idle_carry_st
            - turnover_t * cost_rate * stress_mult
            - idle_exec_st
        )
        stressed_excess_t = stressed_total_t - rf_t

        gross_list.append(gross_t)
        net_total_list.append(net_total_t)
        net_excess_list.append(net_excess_t)
        stressed_excess_list.append(stressed_excess_t)
        skill_total_list.append(skill_net_total_t)
        skill_excess_list.append(skill_excess_t)
        skill_stressed_excess_list.append(skill_stressed_excess_t)
        turnover_list.append(turnover_t)
        idle_list.append(total_idle_cash)
        weights_hist.append(dict(new_weights))
        dd_hist.append(dd_active)
        executions.append(
            costs.PeriodExecution(
                gross_return=sleeve_contrib,
                invested_weight=taxable_invested,
                idle_cash_weight=total_idle_cash,
                risk_free_return=rf_t,
                funding_return=funding_contrib,
                legs=tuple(legs),
                dividend_yield_annual=period_div_yield,
            )
        )

        # Update causal trackers AFTER period t completes (for t + 1).
        # Drive drawdown cap and weight drift from the fixed skill basis so `evaluation` and
        # `skill_excess_returns` are strictly invariant to `capital_usd` and `idle_cash_model`.
        cur_eq = max(0.0, cur_eq * (1.0 + skill_net_total_t))
        if cur_eq > peak_eq:
            peak_eq = cur_eq
        if unit_weights:
            p_var_num = decay_p * p_var_num + alpha_p * (unit_contrib * unit_contrib)
            p_var_den = decay_p * p_var_den + alpha_p
            p_active_obs += 1

        denom = 1.0 + skill_gross_t
        if denom > 1e-12:
            next_drifted: dict[str, float] = {}
            for sid, w in new_weights.items():
                k_now = date_to_idx[sid].get(dt)
                r_s = sleeve_map[sid].returns[k_now] if k_now is not None else 0.0
                w_after = w * (1.0 + r_s) / denom
                if w_after > 1e-15:
                    next_drifted[sid] = w_after
            drifted_weights = next_drifted
        else:
            drifted_weights = {}

        for s in sleeves:
            k_obs = date_to_idx[s.sleeve_id].get(dt)
            if k_obs is not None:
                last_obs_idx[s.sleeve_id] = k_obs
        for key, c_map in pair_common_idx.items():
            c_obs = c_map.get(dt)
            if c_obs is not None:
                pair_last_idx[key] = c_obs

    # B4 + R2 #1 + R4 (Decision 0045): Statistical basis (`skill_*` & `evaluation`) ALWAYS uses
    # the standard portfolio unconstrained by the `< small_capital_threshold_usd` position cap,
    # and fails closed to `None` when `risk_free_returns is None` (preventing B3 recurrence via
    # omitted RF while keeping account-level `weights_history`, `executions`, and `net_*` intact).
    skill_total_out: tuple[float, ...] | None
    skill_excess_out: tuple[float, ...] | None
    skill_stressed_out: tuple[float, ...] | None
    if cap < config.small_capital_threshold_usd:
        ref = combine_sleeves(
            sleeves,
            config=config,
            capital_usd=config.small_capital_threshold_usd,
            risk_free_returns=risk_free_returns,
            one_way_cost_rate=one_way_cost_rate,
            stressed_cost_multiplier=stressed_cost_multiplier,
            idle_cash_cost_model=costs.EtfCostModel.ibkr_pro_tiered(idle_cash_model="risk_free"),
        )
        skill_total_out = ref.skill_total_returns
        skill_excess_out = ref.skill_excess_returns
        skill_stressed_out = ref.skill_stressed_excess_returns
        ev = ref.evaluation
    elif risk_free_returns is None:
        skill_total_out = None
        skill_excess_out = None
        skill_stressed_out = None
        ev = None
    else:
        skill_total_out = tuple(skill_total_list)
        skill_excess_out = tuple(skill_excess_list)
        skill_stressed_out = tuple(skill_stressed_excess_list)
        ev = (
            calibration.evaluate_return_series(
                skill_excess_list,
                periods_per_year=config.periods_per_year,
                trials=config.trials,
                ewc_nu=config.ewc_nu,
            )
            if len(skill_excess_list) >= 4
            else None
        )

    if len(net_total_list) >= 2:
        cagr, max_dd, ann_vol = costs.compute_cagr_and_max_drawdown(
            net_total_list, periods_per_year=config.periods_per_year
        )
    else:
        cagr, max_dd, ann_vol = 0.0, 0.0, 0.0

    run_settings = UnifiedRunSettings(
        config=config,
        one_way_cost_rate=cost_rate,
        stressed_cost_multiplier=stress_mult,
        risk_free_sha256=hash_risk_free_series(timeline, risk_free_returns),
        non_long_only_sleeves=tuple(sorted(s.sleeve_id for s in sleeves if not s.is_long_only)),
        sleeve_fingerprints=tuple(sorted((s.sleeve_id, _hash_sleeve_series(s)) for s in sleeves)),
    )

    return UnifiedModelResult(
        dates=timeline,
        gross_returns=tuple(gross_list),
        net_total_returns=tuple(net_total_list),
        net_excess_returns=tuple(net_excess_list),
        stressed_excess_returns=tuple(stressed_excess_list),
        skill_total_returns=skill_total_out,
        skill_excess_returns=skill_excess_out,
        skill_stressed_excess_returns=skill_stressed_out,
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
        run_settings=run_settings,
    )


# --- Canonical Track S Trend + EWMA Volatility-Targeted Sleeve (Decision 0034) ---


@dataclass(frozen=True)
class TsmomSleeveResult:
    """Strictly causal canonical Track S time-series momentum sleeve output (Model B B1, B3, S3).

    - `gross_returns`: pure risky-asset return (`w * r`) with ZERO baked-in RF; passed to
      `combine_sleeves` via `to_sleeve_series()` so account capacity curves price all idle cash
      through `idle_cash_model` (`ibkr_cash`, `tbill_etf`, `tbill_direct`).
    - `total_returns_idle_at_rf`: `w * r + (1 - w) * rf` when `risk_free_returns` is explicitly
      supplied (or `None` when omitted, failing closed per Model B Round-19 S3). Gate E guarded
      confirmation/vault studies MUST pass the runner's exact date-aligned frozen 3M CMT series
      and submit `total_returns_idle_at_rf` as `Outcome.adjudication["total_returns"]` so runner
      RF subtraction recovers exact `w * (r - rf)`.
    - `risky_excess_returns`: `w * (r - rf) == total_returns_idle_at_rf - rf`.
    """

    dates: tuple[date, ...]
    weights: tuple[float, ...]
    idle_cash_weights: tuple[float, ...]
    turnovers: tuple[float, ...]
    gross_returns: tuple[float, ...]
    risky_excess_returns: tuple[float, ...]
    total_returns_idle_at_rf: tuple[float, ...] | None
    risk_free_sha256: str = "none"

    def to_sleeve_series(
        self,
        *,
        sleeve_id: str,
        role: str = "return_driver",
        risk_budget: float = 1.0,
        cusum_spec: gates.CusumSpec | None = None,
        adv_usd: float = 1_000_000_000.0,
        share_price_usd: float = 100.0,
        dividend_yield_annual: float | None = None,
        calendar_id: str | None = None,
        cost_model_key: str | None = None,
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
            dividend_yield_annual=dividend_yield_annual,
            calendar_id=calendar_id,
            cost_model_key=cost_model_key,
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
    - Records pure risky-asset return `gross_returns = w * r` (for `combine_sleeves` & account
      capacity curves) AND fixed statistical-basis `total_returns_idle_at_rf = w * r + (1 - w) * rf`
      when `risk_free_returns` is explicitly provided (`None` if omitted, S3b). For Gate E guarded
      adjudication, `risk_free_returns` MUST match the runner's frozen 3M CMT series date-for-date.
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
    idle_out: list[float] = []
    turnovers_out: list[float] = []
    gross_out: list[float] = []
    risky_excess_out: list[float] = []
    total_idle_rf_out: list[float] = []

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
        risky_ret_t = new_w * rets[t]
        risky_exc_t = new_w * excess_asset[t]
        total_idle_rf_t = risky_ret_t + idle * rfs[t]

        weights_out.append(new_w)
        idle_out.append(idle)
        turnovers_out.append(to_t)
        gross_out.append(risky_ret_t)
        risky_excess_out.append(risky_exc_t)
        total_idle_rf_out.append(total_idle_rf_t)

        # Drift risky weight cleanly (assuming 0% cash return inside the pure-risky sleeve;
        # portfolio-level cash accrual is handled by `idle_cash_model`).
        denom = 1.0 + risky_ret_t
        cur_w = max(0.0, min(1.0, new_w * (1.0 + rets[t]) / denom)) if denom > 1e-12 else 0.0

    return TsmomSleeveResult(
        dates=clean_dates,
        weights=tuple(weights_out),
        idle_cash_weights=tuple(idle_out),
        turnovers=tuple(turnovers_out),
        gross_returns=tuple(gross_out),
        risky_excess_returns=tuple(risky_excess_out),
        total_returns_idle_at_rf=(None if risk_free_returns is None else tuple(total_idle_rf_out)),
        risk_free_sha256=hash_risk_free_series(clean_dates, risk_free_returns),
    )


# --- Signal Admission Framework (Protocol §7, Decision 0030 §3, Model B B2) ---


def parse_precommitted_allowlist(
    protocol_doc: Mapping[str, object],
) -> dict[str, tuple[str, str]]:
    """Parse frozen `config/protocol.toml [admission.precommitted_pool]` allowlist (zero I/O).

    Returns `{hypothesis_id: (decision_id, frozen_trial_id)}` and fails closed on any malformed
    or missing entry so callers can pass it directly to `evaluate_signal_admission`.
    """
    adm = protocol_doc.get("admission")
    if not isinstance(adm, Mapping):
        raise ValueError("规程配置缺少 [admission] 节")
    pool = adm.get("precommitted_pool")
    if not isinstance(pool, Mapping):
        raise ValueError("规程配置缺少 [admission.precommitted_pool] 冻结名单")
    out: dict[str, tuple[str, str]] = {}
    for hyp_id, entry in pool.items():
        if not isinstance(hyp_id, str) or not hyp_id.strip():
            raise ValueError("precommitted_pool 存在非法假说编号")
        if not isinstance(entry, Mapping):
            raise ValueError(f"precommitted_pool.{hyp_id} 必须是映射表")
        dec = entry.get("decision_id")
        tid = entry.get("frozen_trial_id")
        if not isinstance(dec, str) or not dec.strip():
            raise ValueError(f"precommitted_pool.{hyp_id} 缺少非空 decision_id")
        if not isinstance(tid, str) or not tid.strip():
            raise ValueError(f"precommitted_pool.{hyp_id} 缺少非空 frozen_trial_id")
        out[hyp_id.strip()] = (dec.strip(), tid.strip())
    return out


def parse_self_financing_families(
    protocol_doc: Mapping[str, object],
) -> frozenset[str]:
    """Parse frozen `config/protocol.toml [admission] self_financing_families` allowlist (S1c)."""
    adm = protocol_doc.get("admission")
    if not isinstance(adm, Mapping):
        raise ValueError("规程配置缺少 [admission] 节")
    raw = adm.get("self_financing_families")
    if not isinstance(raw, list) or not all(isinstance(x, str) and x.strip() for x in raw):
        raise ValueError("规程配置 [admission] 缺少合法的 self_financing_families 字符串列表")
    return frozenset(x.strip() for x in raw)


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
    risk_free_sha256: str | None = None


def evaluate_signal_admission(
    spec: AdmissionSpec,
    *,
    existing_family_roles: Mapping[str, str],
    existing_hedge_specs: Mapping[str, gates.HedgeSpec] | None = None,
    # Required for `mode == "precommitted_pool"` (Model B Round-17 B2):
    precommitted_allowlist: Mapping[str, tuple[str, str]] | None = None,
    # Frozen allowlist of families permitted to add `is_long_only=False` sleeves (Round-19 S1c):
    self_financing_allowlist: Collection[str] = (),
    # Required for `mode == "marginal_contribution"` (Model B Round-18 B3 & Round-19 B4/S2):
    baseline_result: UnifiedModelResult | None = None,
    augmented_result: UnifiedModelResult | None = None,
    expected_risk_free_sha256: str | None = None,
    crisis_window_returns: Mapping[str, float] | None = None,
    # Inputs for `mode == "precommitted_pool"` (Decision 0030):
    exploration_net_positive: bool | None = None,
    exploration_stressed_cost_positive: bool | None = None,
    exploration_mechanism_consistent: bool | None = None,
) -> AdmissionResult:
    """Evaluate whether a signal enters the G4 unified model (Protocol §7, Decision 0030/0044/0045).

    Always enforces anti-role-laundering (`gates.check_role_registration`) first.
    Supports two explicit, non-overlapping admission paths:
    1. `marginal_contribution`: accepts ONLY two `UnifiedModelResult` instances (`baseline_result`
       and `augmented_result`) with identical dates, matching `run_settings.skill_basis_key()`
       (config, cost rate, stress multiplier, RF SHA-256; S2), an explicit non-`"none"` frozen RF
       fingerprint (R4 / Decision 0045), identical baseline sleeve fingerprints (R1), reads ONLY
       their capital-invariant `skill_excess_returns` / `skill_stressed_excess_returns`
       (`idle_cash_model="risk_free"`, unconstrained by small-capital cap; B3/B4), and rejects
       newly added `is_long_only=False` sleeves unless `spec.family` is in frozen
       `self_financing_allowlist` (S1c).
    2. `precommitted_pool`: Decision 0030 §2-3 unconditional G4 pool admission (e.g. `H-0009`).
       REQUIRES `precommitted_allowlist` read from frozen `config/protocol.toml` mapping
       `hypothesis_id -> (decision_id, frozen_trial_id)`; all three MUST match verbatim or
       admission is refused. Verifies exploration-stage sanity WITHOUT peeking at forward data.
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
        if precommitted_allowlist is None:
            raise ValueError(
                "precommitted_pool 准入必须提供从冻结规程读取的 precommitted_allowlist（门禁 B2）"
            )
        failed: list[str] = []
        reasons: list[str] = []
        if spec.role != "return_driver":
            failed.append("precommitted_role")
            reasons.append("预先承诺池准入仅适用于 return_driver 角色")

        hyp_clean = spec.hypothesis_id.strip()
        dec_clean = (spec.precommitted_decision_id or "").strip()
        tid_clean = (spec.frozen_trial_id or "").strip()

        if hyp_clean not in precommitted_allowlist:
            failed.append("precommitted_allowlist")
            reasons.append(f"假说 {hyp_clean} 不在冻结预承诺白名单中，拒绝无条件入池")
        else:
            expected_pair = precommitted_allowlist[hyp_clean]
            if not isinstance(expected_pair, tuple) or len(expected_pair) != 2:
                raise ValueError(
                    f"precommitted_allowlist[{hyp_clean!r}] 必须是 (decision_id, frozen_trial_id)"
                )
            exp_dec, exp_tid = expected_pair[0].strip(), expected_pair[1].strip()
            if dec_clean != exp_dec:
                failed.append("precommitted_allowlist")
                reasons.append(
                    f"预承诺决策编号不匹配：提交 {dec_clean!r}，冻结名单要求 {exp_dec!r}"
                )
            if tid_clean != exp_tid:
                failed.append("precommitted_allowlist")
                reasons.append(f"冻结试验编号不匹配：提交 {tid_clean!r}，冻结名单要求 {exp_tid!r}")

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
            failed_checks=tuple(dict.fromkeys(failed)),
            reasons=tuple(reasons),
            forward_data_inspected=False,
        )

    # mode == "marginal_contribution" — strictly reads fixed skill basis from UnifiedModelResult.
    if not isinstance(baseline_result, UnifiedModelResult) or not isinstance(
        augmented_result, UnifiedModelResult
    ):
        raise ValueError(
            "marginal_contribution 准入必须传入基线与增强后的两份 UnifiedModelResult"
            "（自动读取与资本无关的 skill_excess_returns，门禁 B3/B4）"
        )
    if baseline_result.dates != augmented_result.dates:
        raise ValueError("baseline_result 与 augmented_result 的日期序列必须完全一致")
    if baseline_result.run_settings is None or augmented_result.run_settings is None:
        raise ValueError(
            "baseline_result 与 augmented_result 必须包含由 combine_sleeves "
            "生成的 run_settings（S2）"
        )
    if (
        baseline_result.run_settings.skill_basis_key()
        != augmented_result.run_settings.skill_basis_key()
    ):
        raise ValueError(
            "baseline_result 与 augmented_result 的模型配置、单边成本率、"
            "压力倍数或无风险利率序列不一致，拒绝跨口径比较（S2）"
        )
    # R4 (Decision 0045): marginal_contribution admission REQUIRES an explicit frozen RF series;
    # omitting RF (`risk_free_sha256 == "none"`) treats idle cash as 0% and resurrects B3.
    rf_sha = baseline_result.run_settings.risk_free_sha256
    if type(rf_sha) is not str or rf_sha == "none" or not _SHA256_RE.match(rf_sha):
        raise ValueError(
            "marginal_contribution 准入必须传入冻结 3M CMT 无风险利率，拒绝无 rf 对比"
            f"（门禁 R4 / 决策 0045，当前 risk_free_sha256={rf_sha!r}）"
        )
    # Model B Round-22 §3: optional machine check against runner/PIT-computed frozen 3M CMT hash.
    if expected_risk_free_sha256 is not None:
        if type(expected_risk_free_sha256) is not str or not _SHA256_RE.match(
            expected_risk_free_sha256
        ):
            raise ValueError(
                "expected_risk_free_sha256 必须是 64 位小写十六进制 SHA-256（模型 B 第 22 轮 §3）"
            )
        if rf_sha != expected_risk_free_sha256:
            raise ValueError(
                f"准入所用无风险利率指纹 ({rf_sha[:12]}) 与冻结 3M CMT 预期指纹 "
                f"({expected_risk_free_sha256[:12]}) 不一致，拒绝错误或全零 RF 序列"
            )
    # R1: every baseline sleeve MUST remain present with an identical content fingerprint.
    base_fps = dict(baseline_result.run_settings.sleeve_fingerprints)
    aug_fps = dict(augmented_result.run_settings.sleeve_fingerprints)
    for sid, fp in base_fps.items():
        if sid not in aug_fps:
            raise ValueError(
                f"增强组合缺少基线原有槽位 {sid!r}，边际贡献对比只允许在原槽位上新增候选（R1）"
            )
        if aug_fps[sid] != fp:
            raise ValueError(
                f"基线原有槽位 {sid!r} 在增强组合中内容或参数已变更，拒绝跨组合边际贡献比较（R1）"
            )
    n = len(baseline_result.dates)
    if n < 4:
        raise ValueError("准入对比序列至少需要 4 期")

    base_skill = baseline_result.skill_excess_returns
    aug_skill = augmented_result.skill_excess_returns
    aug_skill_stressed = augmented_result.skill_stressed_excess_returns
    if base_skill is None or aug_skill is None or aug_skill_stressed is None:
        raise ValueError(
            "UnifiedModelResult 缺少统计口径 skill_excess_returns（请传入冻结无风险利率，门禁 R4）"
        )
    if len(base_skill) != n or len(aug_skill) != n or len(aug_skill_stressed) != n:
        raise ValueError("UnifiedModelResult 的 skill_excess_returns 长度与日期不一致")

    base_ev = calibration.evaluate_return_series(
        base_skill,
        periods_per_year=spec.periods_per_year,
        trials=spec.trials,
        ewc_nu=spec.ewc_nu,
    )
    aug_ev = calibration.evaluate_return_series(
        aug_skill,
        periods_per_year=spec.periods_per_year,
        trials=spec.trials,
        ewc_nu=spec.ewc_nu,
    )
    base_cagr, base_mdd, _ = costs.compute_cagr_and_max_drawdown(
        base_skill, periods_per_year=spec.periods_per_year
    )
    aug_cagr, aug_mdd, _ = costs.compute_cagr_and_max_drawdown(
        aug_skill, periods_per_year=spec.periods_per_year
    )

    delta_sr = aug_ev.sharpe_annual - base_ev.sharpe_annual
    delta_t = aug_ev.t_stat_hac - base_ev.t_stat_hac
    delta_mdd = aug_mdd - base_mdd  # positive means drawdown got worse

    failed = []
    reasons = []

    # S1c: reject newly introduced `is_long_only=False` sleeves unless family is allowlisted.
    new_non_long_only = set(augmented_result.run_settings.non_long_only_sleeves) - set(
        baseline_result.run_settings.non_long_only_sleeves
    )
    allowed_sf = {f.strip() for f in self_financing_allowlist}
    if new_non_long_only and spec.family.strip() not in allowed_sf:
        failed.append("self_financing_allowlist")
        reasons.append(
            f"候选家族 {spec.family.strip()!r} 引入了 is_long_only=False 槽位 "
            f"{sorted(new_non_long_only)}，但不在冻结的 self_financing_families 白名单中（S1c）"
        )

    if spec.require_stressed_cost_positive and sum(aug_skill_stressed) <= 0.0:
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
        risk_free_sha256=rf_sha,
    )
