"""Deterministic risk, decay, kill-switch and governance gate primitives (decision 0034, G3 C6).

Pure functions with zero I/O and zero external dependencies beyond the Python standard library.
Every parameter is explicit so G3 protocol calibration can freeze exact constants in
`config/protocol.toml` without hidden ranges or tuning knobs.
"""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

VALID_ROLES = frozenset({"return_driver", "crisis_hedge"})


@dataclass(frozen=True)
class GateVerdict:
    """Outcome of a single deterministic governance or robustness gate."""

    passed: bool
    reason: str
    details: dict[str, object]


# --- 1. Explicit EWMA fast risk estimators (C6 #4) ---


def ewma_alpha(*, half_life: float | None = None, span: float | None = None) -> float:
    """Convert an explicit `half_life` OR `span` into the EWMA decay factor alpha.

    Exactly one of `half_life` or `span` must be given so there is never ambiguity
    between the two conventions (half-life 60 ~= span 173).
    """
    if (half_life is None) == (span is None):
        raise ValueError("必须且只能指定 half_life 或 span 中的一个，不能同时指定或留空")
    if half_life is not None:
        if not math.isfinite(half_life) or half_life <= 0:
            raise ValueError("half_life 必须是有限正数")
        return 1.0 - 2.0 ** (-1.0 / half_life)
    assert span is not None
    if not math.isfinite(span) or span < 1.0:
        raise ValueError("span 必须是不少于 1 的有限数值")
    return 2.0 / (span + 1.0)


def ewma_volatility(
    returns: Sequence[float],
    *,
    half_life: float | None = None,
    span: float | None = None,
    periods_per_year: float = 252.0,
    min_periods: int = 5,
) -> list[float | None]:
    """Strictly causal annualised zero-mean EWMA volatility series.

    At index t, uses only returns[0..t] (bias-corrected normalized EWMA weights).
    Returns None for indices < min_periods - 1.
    """
    if not math.isfinite(periods_per_year) or periods_per_year <= 0:
        raise ValueError("periods_per_year 必须是有限正数")
    if min_periods < 1:
        raise ValueError("min_periods 至少为 1")
    alpha = ewma_alpha(half_life=half_life, span=span)
    decay = 1.0 - alpha
    ann = math.sqrt(periods_per_year)

    num = 0.0
    den = 0.0
    out: list[float | None] = []
    for idx, raw in enumerate(returns):
        r = float(raw)
        if not math.isfinite(r):
            raise ValueError(f"returns[{idx}] 包含非有限数值")
        num = decay * num + alpha * (r * r)
        den = decay * den + alpha
        if idx + 1 < min_periods:
            out.append(None)
        else:
            out.append(math.sqrt(max(0.0, num / den)) * ann)
    return out


def ewma_correlation(
    series_a: Sequence[float],
    series_b: Sequence[float],
    *,
    half_life: float | None = None,
    span: float | None = None,
    min_periods: int = 10,
) -> list[float | None]:
    """Strictly causal EWMA correlation between two equal-length return series.

    Uses causal EWMA means, variances and covariance with bias correction so
    stock-bond correlation regime flips are detected within days.
    """
    if len(series_a) != len(series_b):
        raise ValueError("两个收益序列长度必须一致")
    if min_periods < 2:
        raise ValueError("min_periods 至少为 2")
    alpha = ewma_alpha(half_life=half_life, span=span)
    decay = 1.0 - alpha

    w_sum = 0.0
    ma = 0.0
    mb = 0.0
    va = 0.0
    vb = 0.0
    cov = 0.0
    out: list[float | None] = []
    for idx, (raw_a, raw_b) in enumerate(zip(series_a, series_b, strict=True)):
        a = float(raw_a)
        b = float(raw_b)
        if not (math.isfinite(a) and math.isfinite(b)):
            raise ValueError(f"第 {idx} 项包含非有限数值")
        if idx == 0:
            w_sum = alpha
            ma = alpha * a
            mb = alpha * b
            va = 0.0
            vb = 0.0
            cov = 0.0
        else:
            prev_ma = ma / w_sum
            prev_mb = mb / w_sum
            w_sum = decay * w_sum + alpha
            ma = decay * ma + alpha * a
            mb = decay * mb + alpha * b
            cur_ma = ma / w_sum
            cur_mb = mb / w_sum
            # Causal centered update using current causal mean and prior mean shift.
            va = decay * va + alpha * (a - prev_ma) * (a - cur_ma)
            vb = decay * vb + alpha * (b - prev_mb) * (b - cur_mb)
            cov = decay * cov + alpha * (a - prev_ma) * (b - cur_mb)
        if idx + 1 < min_periods:
            out.append(None)
            continue
        denom = math.sqrt(max(0.0, va) * max(0.0, vb))
        if denom == 0.0:
            out.append(0.0)
        else:
            out.append(max(-1.0, min(1.0, cov / denom)))
    return out


# --- 2. One-sided downward Page CUSUM kill switch (C6 #6) ---


@dataclass(frozen=True)
class CusumSpec:
    """Frozen configuration for the one-sided downward CUSUM strategy kill switch.

    Monitoring is performed on standardized per-period returns z_t = r_t / sigma_{t-1}.
    Under the haircutted healthy baseline, E[z_t] = mu_0 = baseline_sharpe_annual * haircut
    / sqrt(periods_per_year). When true edge decays to 0, E[z_t] = 0.

    The exact SPRT reference slack for a shift from mu_0 to 0 is k = slack_fraction * mu_0
    with slack_fraction = 0.5 (strictly 0 < k < mu_0).
    """

    baseline_sharpe_annual: float
    periods_per_year: float
    warn_h: float
    retire_h: float
    haircut: float = 0.5
    slack_fraction: float = 0.5

    def __post_init__(self) -> None:
        if not math.isfinite(self.baseline_sharpe_annual) or self.baseline_sharpe_annual <= 0:
            raise ValueError("baseline_sharpe_annual 必须是有限正数")
        if not math.isfinite(self.periods_per_year) or self.periods_per_year <= 0:
            raise ValueError("periods_per_year 必须是有限正数")
        if not math.isfinite(self.haircut) or not (0.0 < self.haircut <= 1.0):
            raise ValueError("haircut 必须在 (0, 1] 之间")
        if not math.isfinite(self.slack_fraction) or not (0.0 < self.slack_fraction < 1.0):
            raise ValueError("slack_fraction 必须在 (0, 1) 之间，保证 0 < k < mu_0")
        if not (math.isfinite(self.warn_h) and math.isfinite(self.retire_h)):
            raise ValueError("warn_h 与 retire_h 必须是有限数值")
        if self.warn_h <= 0 or self.retire_h <= self.warn_h:
            raise ValueError("必须满足 0 < warn_h < retire_h")

    @property
    def mu_0(self) -> float:
        """Discounted expected per-period standardized return under healthy operation."""
        return self.baseline_sharpe_annual * self.haircut / math.sqrt(self.periods_per_year)

    @property
    def k(self) -> float:
        """Reference slack in per-period standardized return units."""
        return self.slack_fraction * self.mu_0


@dataclass(frozen=True)
class CusumStep:
    index: int
    z_value: float
    statistic: float
    state: str  # "normal" | "warn" | "retired"
    risk_scale: float  # 1.0 | 0.5 | 0.0


@dataclass(frozen=True)
class CusumResult:
    final_state: str
    final_risk_scale: float
    max_statistic: float
    first_warn_index: int | None
    retire_index: int | None
    steps: tuple[CusumStep, ...]


def run_cusum_kill_switch(
    standardized_returns: Sequence[float],
    spec: CusumSpec,
) -> CusumResult:
    """Run the irreversible one-sided downward CUSUM kill switch.

    - Normal: risk_scale = 1.0
    - Crosses `warn_h`: state = "warn", risk_scale = 0.5 (can recover to normal if S_t falls
      back to 0 before hitting `retire_h`)
    - Crosses `retire_h`: state = "retired", risk_scale = 0.0 permanently (revival requires
      a brand-new hypothesis registration, never silent recovery)
    """
    drift_target = spec.mu_0 - spec.k
    stat = 0.0
    max_stat = 0.0
    first_warn: int | None = None
    retire_idx: int | None = None
    retired = False
    warned = False
    steps: list[CusumStep] = []

    for idx, raw in enumerate(standardized_returns):
        z = float(raw)
        if not math.isfinite(z):
            raise ValueError(f"standardized_returns[{idx}] 包含非有限数值")
        if retired:
            steps.append(CusumStep(idx, z, stat, "retired", 0.0))
            continue
        stat = max(0.0, stat + drift_target - z)
        if stat > max_stat:
            max_stat = stat
        if stat >= spec.retire_h:
            retired = True
            retire_idx = idx
            if first_warn is None:
                first_warn = idx
            steps.append(CusumStep(idx, z, stat, "retired", 0.0))
        elif stat >= spec.warn_h:
            warned = True
            if first_warn is None:
                first_warn = idx
            steps.append(CusumStep(idx, z, stat, "warn", 0.5))
        else:
            if warned and stat == 0.0:
                warned = False
            state = "warn" if warned else "normal"
            scale = 0.5 if warned else 1.0
            steps.append(CusumStep(idx, z, stat, state, scale))

    final_state = steps[-1].state if steps else "normal"
    final_scale = steps[-1].risk_scale if steps else 1.0
    return CusumResult(
        final_state=final_state,
        final_risk_scale=final_scale,
        max_statistic=max_stat,
        first_warn_index=first_warn,
        retire_index=retire_idx,
        steps=tuple(steps),
    )


@dataclass(frozen=True)
class CusumCalibration:
    warn_h: float
    retire_h: float
    healthy_false_retire_rate: float
    healthy_false_warn_rate: float
    dead_detection_rate: float
    dead_median_periods: float | None
    horizon_periods: int
    replications: int
    seed: int


def calibrate_cusum_thresholds(
    *,
    baseline_sharpe_annual: float,
    periods_per_year: float,
    horizon_years: float = 5.0,
    target_false_retire_rate: float = 0.05,
    warn_ratio: float = 0.70,
    haircut: float = 0.5,
    slack_fraction: float = 0.5,
    replications: int = 1000,
    seed: int = 42,
) -> CusumCalibration:
    """Deterministically calibrate `warn_h` and `retire_h` by Monte Carlo under healthy null.

    Simulates `replications` healthy paths with true per-period mean `mu_0` over
    `horizon_years`, sets `retire_h` to the (1 - target_false_retire_rate) quantile of the
    maximum CUSUM statistic, sets `warn_h = warn_ratio * retire_h`, and reports detection
    speed on a completely decayed (zero-edge) strategy.
    """
    if not (0.0 < target_false_retire_rate < 0.5):
        raise ValueError("target_false_retire_rate 必须在 (0, 0.5) 之间")
    if not (0.2 < warn_ratio < 1.0):
        raise ValueError("warn_ratio 必须在 (0.2, 1.0) 之间")
    if horizon_years <= 0 or replications < 50:
        raise ValueError("horizon_years 必须为正且 replications 至少为 50")

    probe = CusumSpec(
        baseline_sharpe_annual=baseline_sharpe_annual,
        periods_per_year=periods_per_year,
        warn_h=1.0,
        retire_h=2.0,
        haircut=haircut,
        slack_fraction=slack_fraction,
    )
    n = max(10, round(horizon_years * periods_per_year))
    drift_target = probe.mu_0 - probe.k
    rng = random.Random(seed)

    max_stats: list[float] = []
    for _ in range(replications):
        s = 0.0
        m = 0.0
        for _ in range(n):
            z = rng.gauss(probe.mu_0, 1.0)
            s = max(0.0, s + drift_target - z)
            if s > m:
                m = s
        max_stats.append(m)

    max_stats.sort()
    q_idx = min(replications - 1, math.ceil((1.0 - target_false_retire_rate) * replications) - 1)
    retire_h = round(max(1e-6, max_stats[q_idx]), 4)
    warn_h = round(retire_h * warn_ratio, 4)

    # Evaluate empirical rates on independent draws (still seeded deterministically).
    false_retires = 0
    false_warns = 0
    for _ in range(replications):
        s = 0.0
        hit_w = False
        hit_r = False
        for _ in range(n):
            z = rng.gauss(probe.mu_0, 1.0)
            s = max(0.0, s + drift_target - z)
            if s >= warn_h:
                hit_w = True
            if s >= retire_h:
                hit_r = True
                break
        false_warns += int(hit_w)
        false_retires += int(hit_r)

    detect_times: list[int] = []
    for _ in range(replications):
        s = 0.0
        for t in range(n):
            z = rng.gauss(0.0, 1.0)  # edge completely gone
            s = max(0.0, s + drift_target - z)
            if s >= retire_h:
                detect_times.append(t + 1)
                break

    median_detect: float | None = None
    if detect_times:
        detect_times.sort()
        mid = len(detect_times) // 2
        if len(detect_times) % 2 == 1:
            median_detect = float(detect_times[mid])
        else:
            median_detect = 0.5 * (detect_times[mid - 1] + detect_times[mid])

    return CusumCalibration(
        warn_h=warn_h,
        retire_h=retire_h,
        healthy_false_retire_rate=false_retires / replications,
        healthy_false_warn_rate=false_warns / replications,
        dead_detection_rate=len(detect_times) / replications,
        dead_median_periods=median_detect,
        horizon_periods=n,
        replications=replications,
        seed=seed,
    )


# --- 3. Modern decay floor (C6 #1) ---


def check_modern_decay_floor(
    *,
    long_sharpe: float,
    modern_net_sharpe: float,
    min_floor: float = 0.20,
    retention_ratio: float = 0.50,
) -> GateVerdict:
    """Deterministic floor replacing underpowered Sharpe-difference tests (Model B C6 #1).

    Passes iff `modern_net_sharpe >= max(min_floor, retention_ratio * long_sharpe)`.
    """
    for name, val in (
        ("long_sharpe", long_sharpe),
        ("modern_net_sharpe", modern_net_sharpe),
        ("min_floor", min_floor),
        ("retention_ratio", retention_ratio),
    ):
        if not math.isfinite(val):
            raise ValueError(f"{name} 必须是有限数值")
    if retention_ratio < 0.0 or retention_ratio > 1.0:
        raise ValueError("retention_ratio 必须在 [0, 1] 之间")

    hurdle = max(min_floor, retention_ratio * long_sharpe)
    passed = modern_net_sharpe >= hurdle
    reason = (
        f"近现代净夏普 {modern_net_sharpe:.3f} 达到衰减下限 {hurdle:.3f}"
        if passed
        else f"近现代净夏普 {modern_net_sharpe:.3f} 低于衰减下限 {hurdle:.3f}（一票否决）"
    )
    return GateVerdict(
        passed=passed,
        reason=reason,
        details={
            "long_sharpe": long_sharpe,
            "modern_net_sharpe": modern_net_sharpe,
            "hurdle": hurdle,
            "min_floor": min_floor,
            "retention_ratio": retention_ratio,
        },
    )


# --- 4. Anti-role-laundering & hedge registration check (C6 #2 & #3) ---


def check_role_registration(
    *,
    family: str,
    role: str,
    existing_family_roles: Mapping[str, str],
    crisis_predictions: Mapping[str, int] | None = None,
    benchmark_portfolio: str | None = None,
    hedge_weight: float | None = None,
    contribution_metric: str | None = None,
    contribution_threshold: float | None = None,
) -> GateVerdict:
    """Prevent role-laundering and enforce frozen marginal-contribution fields for hedges."""
    if not family.strip():
        raise ValueError("family 不能为空")
    if role not in VALID_ROLES:
        return GateVerdict(
            passed=False,
            reason=f"无效的策略角色 {role!r}，只能是 return_driver 或 crisis_hedge",
            details={"family": family, "role": role},
        )
    prior_role = existing_family_roles.get(family)
    if prior_role is not None and prior_role != role:
        return GateVerdict(
            passed=False,
            reason=(
                f"假说族 {family} 已按角色 {prior_role} 登记，禁止切换为 {role}（防止角色洗白）"
            ),
            details={"family": family, "prior_role": prior_role, "requested_role": role},
        )
    if role == "crisis_hedge":
        missing: list[str] = []
        if not crisis_predictions:
            missing.append("crisis_predictions（危机期收益符号预测）")
        elif not all(v in (-1, 1) for v in crisis_predictions.values()):
            return GateVerdict(
                passed=False,
                reason="crisis_predictions 的每个危机预测符号只能是 +1 或 -1",
                details={"family": family},
            )
        if not benchmark_portfolio or not benchmark_portfolio.strip():
            missing.append("benchmark_portfolio（参照组合）")
        if hedge_weight is None or not math.isfinite(hedge_weight) or not (0.0 < hedge_weight <= 1):
            missing.append("hedge_weight（对冲腿权重，须在 (0, 1]）")
        if not contribution_metric or not contribution_metric.strip():
            missing.append("contribution_metric（评价指标）")
        if (
            contribution_threshold is None
            or not math.isfinite(contribution_threshold)
            or contribution_threshold <= 0
        ):
            missing.append("contribution_threshold（正的边际贡献阈值）")
        if missing:
            return GateVerdict(
                passed=False,
                reason="对冲型组件注册缺少必须冻结的字段：" + "、".join(missing),
                details={"family": family, "missing": missing},
            )
    return GateVerdict(
        passed=True,
        reason=f"假说族 {family} 的角色 {role} 登记合规",
        details={"family": family, "role": role},
    )


# --- 5. Absolute NAV no-trade band (C2 & C6 #9) ---


@dataclass(frozen=True)
class RebalanceResult:
    weights: dict[str, float]
    traded_names: tuple[str, ...]
    one_way_turnover: float
    raw_one_way_turnover: float
    turnover_saved: float


def apply_no_trade_band(
    current_weights: Mapping[str, float],
    target_weights: Mapping[str, float],
    *,
    band_abs: float,
    full_exit_bypasses_band: bool = True,
) -> RebalanceResult:
    """Apply an absolute portfolio-NAV percentage-point no-trade band (e.g. 0.04 = 4 pp).

    Any asset with `|target - current| < band_abs` keeps its `current` weight unless
    `full_exit_bypasses_band` is True and `target == 0.0` (so mechanical trend or
    kill-switch exits are never blocked by the band). Works for long-only portfolios
    where sum(weights) <= 1.0 (residual weight is cash/short T-bills).
    """
    if not math.isfinite(band_abs) or band_abs < 0.0:
        raise ValueError("band_abs 必须是非负有限数值")
    names = sorted(set(current_weights) | set(target_weights))
    for name in names:
        cw = float(current_weights.get(name, 0.0))
        tw = float(target_weights.get(name, 0.0))
        if not (math.isfinite(cw) and math.isfinite(tw)) or cw < 0.0 or tw < 0.0:
            raise ValueError(f"仅支持非负有限权重：{name} (current={cw}, target={tw})")
    if sum(float(target_weights.get(n, 0.0)) for n in names) > 1.0 + 1e-9:
        raise ValueError("目标权重之和超过 1.0（本函数仅用于无杠杆组合）")

    new_weights: dict[str, float] = {}
    traded: list[str] = []
    raw_abs_diff = 0.0
    actual_abs_diff = 0.0
    for name in names:
        cw = float(current_weights.get(name, 0.0))
        tw = float(target_weights.get(name, 0.0))
        diff = abs(tw - cw)
        raw_abs_diff += diff
        is_full_exit = full_exit_bypasses_band and tw == 0.0 and cw > 0.0
        if diff >= band_abs or is_full_exit:
            nw = tw
            if diff > 0.0:
                traded.append(name)
                actual_abs_diff += diff
        else:
            nw = cw
        if nw > 0.0:
            new_weights[name] = nw

    # Guard against numerical/drift overshoot above 1.0 when keeping drifted longs.
    total = sum(new_weights.values())
    if total > 1.0 + 1e-9:
        scale = 1.0 / total
        new_weights = {k: v * scale for k, v in new_weights.items()}
        actual_abs_diff = sum(
            abs(new_weights.get(n, 0.0) - float(current_weights.get(n, 0.0))) for n in names
        )
        traded = [
            n
            for n in names
            if abs(new_weights.get(n, 0.0) - float(current_weights.get(n, 0.0))) > 1e-12
        ]

    raw_to = raw_abs_diff / 2.0
    actual_to = actual_abs_diff / 2.0
    return RebalanceResult(
        weights=new_weights,
        traded_names=tuple(traded),
        one_way_turnover=actual_to,
        raw_one_way_turnover=raw_to,
        turnover_saved=max(0.0, raw_to - actual_to),
    )


# --- 6. Cross-asset breadth & regime coverage checks (C6 #7 & #10) ---


@dataclass(frozen=True)
class SlotObservation:
    slot: str
    statistic: float
    periods: int


def check_cross_asset_breadth(
    observations: Sequence[SlotObservation],
    *,
    min_slots: int,
    min_periods_per_slot: int,
    min_positive_fraction: float,
) -> GateVerdict:
    """Verify directional agreement across orthogonal asset slots or regions (C6 #7)."""
    if min_slots < 1 or min_periods_per_slot < 1:
        raise ValueError("min_slots 与 min_periods_per_slot 至少为 1")
    if not (0.0 < min_positive_fraction <= 1.0):
        raise ValueError("min_positive_fraction 必须在 (0, 1] 之间")

    eligible = [
        o for o in observations if o.periods >= min_periods_per_slot and math.isfinite(o.statistic)
    ]
    if len(eligible) < min_slots:
        return GateVerdict(
            passed=False,
            reason=(
                f"有效槽位仅 {len(eligible)} 个（要求至少 {min_slots} 个，"
                f"每槽至少 {min_periods_per_slot} 期）"
            ),
            details={"eligible_slots": len(eligible), "min_slots": min_slots},
        )
    positive = sum(1 for o in eligible if o.statistic > 0.0)
    frac = positive / len(eligible)
    passed = frac >= min_positive_fraction
    op = "≥" if passed else "<"
    status_txt = "通过" if passed else "未通过"
    reason = (
        f"跨资产方向一致{status_txt}：{positive}/{len(eligible)}"
        f"（{frac:.0%} {op} {min_positive_fraction:.0%}）"
    )
    return GateVerdict(
        passed=passed,
        reason=reason,
        details={
            "eligible_slots": len(eligible),
            "positive_slots": positive,
            "positive_fraction": frac,
            "min_positive_fraction": min_positive_fraction,
        },
    )


@dataclass(frozen=True)
class RegimeObservation:
    regime_id: str
    statistic: float
    periods: int
    active_slots: int
    total_slots: int


def check_regime_coverage(
    regimes: Sequence[RegimeObservation],
    *,
    min_periods_per_regime: int,
    min_slot_coverage: float,
    min_winning_fraction: float,
    min_eligible_regimes: int = 1,
) -> GateVerdict:
    """Enforce minimum length & slot coverage before counting winning regimes (C6 #10)."""
    if min_periods_per_regime < 1 or min_eligible_regimes < 1:
        raise ValueError("min_periods_per_regime 与 min_eligible_regimes 至少为 1")
    if not (0.0 < min_slot_coverage <= 1.0) or not (0.0 < min_winning_fraction <= 1.0):
        raise ValueError("覆盖率与胜出比例门槛必须在 (0, 1] 之间")

    eligible = [
        r
        for r in regimes
        if r.periods >= min_periods_per_regime
        and r.total_slots > 0
        and (r.active_slots / r.total_slots) >= min_slot_coverage
        and math.isfinite(r.statistic)
    ]
    if len(eligible) < min_eligible_regimes:
        return GateVerdict(
            passed=False,
            reason=(
                f"满足长度与槽位覆盖要求的体制仅 {len(eligible)} 个"
                f"（要求至少 {min_eligible_regimes} 个）"
            ),
            details={
                "eligible_regimes": len(eligible),
                "min_eligible_regimes": min_eligible_regimes,
            },
        )
    wins = sum(1 for r in eligible if r.statistic > 0.0)
    frac = wins / len(eligible)
    passed = frac >= min_winning_fraction
    op = "≥" if passed else "<"
    status_txt = "通过" if passed else "未通过"
    reason = (
        f"体制覆盖胜出{status_txt}：{wins}/{len(eligible)}"
        f"（{frac:.0%} {op} {min_winning_fraction:.0%}）"
    )
    return GateVerdict(
        passed=passed,
        reason=reason,
        details={
            "eligible_regimes": len(eligible),
            "winning_regimes": wins,
            "winning_fraction": frac,
            "excluded_regimes": [r.regime_id for r in regimes if r not in eligible],
        },
    )
