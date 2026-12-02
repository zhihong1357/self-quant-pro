"""Deterministic risk, decay, kill-switch and governance gate primitives (decision 0034, G3 C6).

Pure functions with zero I/O and zero external dependencies beyond the Python standard library.
Every parameter is explicit so G3 protocol calibration can freeze exact constants in
`config/protocol.toml` without hidden ranges or tuning knobs.
"""

from __future__ import annotations

import math
import random
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

VALID_ROLES = frozenset({"return_driver", "crisis_hedge"})
_VALID_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def _canon_id(text: str) -> str:
    """NFKC + strip + casefold canonicalizer with strict ASCII allowlist.

    Blocks whitespace, case, fullwidth, invisible characters (ZWSP/ZWJ/BOM/soft-hyphen),
    and cross-script homoglyphs (e.g. Cyrillic) across family, slot, and regime IDs.
    """
    canon = unicodedata.normalize("NFKC", text).strip().casefold()
    if not _VALID_ID_RE.match(canon):
        raise ValueError(
            f"非法标识符 {text!r}：规范化后仅允许 1-64 位小写 ASCII 字母/数字/._-"
            "（禁止不可见或同形字符）"
        )
    return canon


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
    if span is None or not math.isfinite(span) or span < 1.0:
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

    Uses causal weighted West/Finch updates so stock-bond correlation flips are detected
    within days. Returns `None` for indices < min_periods - 1 OR whenever either series
    has degenerate (zero/near-zero) variance (e.g. halted or flat series) instead of
    emitting floating-point roundoff noise.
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
            va = decay * va + alpha * (a - prev_ma) * (a - cur_ma)
            vb = decay * vb + alpha * (b - prev_mb) * (b - cur_mb)
            cov = decay * cov + alpha * (a - prev_ma) * (b - cur_mb)
        if idx + 1 < min_periods:
            out.append(None)
            continue
        mean_a = ma / w_sum
        mean_b = mb / w_sum
        var_a = va / w_sum
        var_b = vb / w_sum
        tol_a = 1e-24 + 1e-12 * (mean_a * mean_a)
        tol_b = 1e-24 + 1e-12 * (mean_b * mean_b)
        if var_a <= tol_a or var_b <= tol_b:
            out.append(None)
            continue
        denom = math.sqrt(var_a * var_b)
        out.append(max(-1.0, min(1.0, (cov / w_sum) / denom)))
    return out


# --- 2. One-sided downward Page CUSUM kill switch (C6 #6) ---


def standardize_for_cusum(
    shadow_returns: Sequence[float],
    *,
    half_life: float | None = None,
    span: float | None = None,
    min_periods: int = 20,
    vol_floor: float = 1e-8,
) -> tuple[int, list[float]]:
    """Produce `(offset, z_series)` with lagged `z_t = r_t / sigma_{t-1}` for CUSUM monitoring.

    Returns `(min_periods, z_series)` so `z_series[i]` corresponds exactly to
    `shadow_returns[offset + i]` (making CUSUM's `retire_index` map cleanly to
    `offset + retire_index`). ALWAYS feed unscaled shadow strategy returns (NOT 0.5x
    warn-scaled live returns) so a warning state does not contaminate the CUSUM statistic.
    """
    if min_periods < 2:
        raise ValueError("min_periods 至少为 2")
    if not math.isfinite(vol_floor) or vol_floor <= 0.0:
        raise ValueError("vol_floor 必须是有限正数")
    vols = ewma_volatility(
        shadow_returns,
        half_life=half_life,
        span=span,
        periods_per_year=1.0,
        min_periods=min_periods,
    )
    out: list[float] = []
    for t in range(min_periods, len(shadow_returns)):
        prev_sigma = vols[t - 1]
        if prev_sigma is None:
            raise RuntimeError(f"第 {t - 1} 期滞后波动率缺失")
        r = float(shadow_returns[t])
        out.append(r / max(vol_floor, prev_sigma))
    return min_periods, out


@dataclass(frozen=True)
class CusumSpec:
    """Frozen configuration for the one-sided downward CUSUM strategy kill switch.

    Monitoring is performed on lagged standardized shadow returns z_t = r_t / sigma_{t-1}.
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
    noise_model: str
    ar1_phi: float
    seed: int


def _draw_cusum_noise_path(
    n: int,
    *,
    rng: random.Random,
    ar1_phi: float,
    centered_residuals: list[float] | None,
    avg_block_length: float,
) -> list[float]:
    """Generate zero-mean, unit-variance noise path (iid Gaussian, AR(1), or block bootstrap)."""
    if centered_residuals is not None:
        # Politis & Romano (1994) stationary bootstrap preserving empirical autocorrelation.
        m = len(centered_residuals)
        p_restart = 1.0 / avg_block_length
        pos = rng.randrange(m)
        out: list[float] = []
        for _ in range(n):
            out.append(centered_residuals[pos])
            pos = rng.randrange(m) if rng.random() < p_restart else (pos + 1) % m
        return out

    if ar1_phi == 0.0:
        return [rng.gauss(0.0, 1.0) for _ in range(n)]

    innov_sd = math.sqrt(1.0 - ar1_phi * ar1_phi)
    x = rng.gauss(0.0, 1.0)
    out = [x]
    for _ in range(1, n):
        x = ar1_phi * x + rng.gauss(0.0, innov_sd)
        out.append(x)
    return out


def calibrate_cusum_thresholds(
    *,
    baseline_sharpe_annual: float,
    periods_per_year: float,
    horizon_years: float = 5.0,
    target_false_retire_rate: float = 0.05,
    warn_ratio: float = 0.70,
    haircut: float = 0.5,
    slack_fraction: float = 0.5,
    ar1_phi: float = 0.0,
    residual_series: Sequence[float] | None = None,
    avg_block_length: float = 30.0,
    replications: int = 1000,
    seed: int = 42,
) -> CusumCalibration:
    """Deterministically calibrate `warn_h` and `retire_h` under healthy null dynamics.

    Supports three noise models so autocorrelation (e.g. trend/carry strategies) does not
    cause 3x excess false retirements:
    1. `residual_series` provided: Politis-Romano stationary block bootstrap of empirical
       standardized residuals (re-centered to zero mean and unit variance, default avg block 30);
    2. `ar1_phi > 0`: stationary Gaussian AR(1) noise with autocorrelation `ar1_phi`;
    3. Default (`ar1_phi == 0`, no residuals): iid standard normal noise.
    """
    if not (0.0 < target_false_retire_rate < 0.5):
        raise ValueError("target_false_retire_rate 必须在 (0, 0.5) 之间")
    if not (0.2 < warn_ratio < 1.0):
        raise ValueError("warn_ratio 必须在 (0.2, 1.0) 之间")
    if horizon_years <= 0 or replications < 50:
        raise ValueError("horizon_years 必须为正且 replications 至少为 50")
    if not math.isfinite(ar1_phi) or not (0.0 <= ar1_phi < 0.95):
        raise ValueError("ar1_phi 必须在 [0, 0.95) 之间")
    if not math.isfinite(avg_block_length) or avg_block_length < 1.0:
        raise ValueError("avg_block_length 必须不少于 1")

    centered_res: list[float] | None = None
    if residual_series is not None:
        if ar1_phi != 0.0:
            raise ValueError("提供 residual_series 时不能同时指定非零 ar1_phi")
        if len(residual_series) < 20:
            raise ValueError("residual_series 至少需要 20 期标准化残差")
        vals = [float(v) for v in residual_series]
        if not all(math.isfinite(v) for v in vals):
            raise ValueError("residual_series 包含非有限数值")
        mean_r = sum(vals) / len(vals)
        var_r = sum((v - mean_r) ** 2 for v in vals) / (len(vals) - 1)
        if var_r <= 1e-18:
            raise ValueError("residual_series 方差过小，无法标准化")
        sd_r = math.sqrt(var_r)
        centered_res = [(v - mean_r) / sd_r for v in vals]
        noise_model = f"stationary_bootstrap(avg_block={avg_block_length:g})"
    elif ar1_phi > 0.0:
        noise_model = f"ar1(phi={ar1_phi:g})"
    else:
        noise_model = "iid_gaussian"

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
        eps = _draw_cusum_noise_path(
            n,
            rng=rng,
            ar1_phi=ar1_phi,
            centered_residuals=centered_res,
            avg_block_length=avg_block_length,
        )
        s = 0.0
        m = 0.0
        for e in eps:
            z = probe.mu_0 + e
            s = max(0.0, s + drift_target - z)
            if s > m:
                m = s
        max_stats.append(m)

    max_stats.sort()
    q_idx = min(replications - 1, math.ceil((1.0 - target_false_retire_rate) * replications) - 1)
    retire_h = round(max(1e-6, max_stats[q_idx]), 4)
    warn_h = round(retire_h * warn_ratio, 4)

    false_retires = 0
    false_warns = 0
    for _ in range(replications):
        eps = _draw_cusum_noise_path(
            n,
            rng=rng,
            ar1_phi=ar1_phi,
            centered_residuals=centered_res,
            avg_block_length=avg_block_length,
        )
        s = 0.0
        hit_w = False
        hit_r = False
        for e in eps:
            z = probe.mu_0 + e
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
        eps = _draw_cusum_noise_path(
            n,
            rng=rng,
            ar1_phi=ar1_phi,
            centered_residuals=centered_res,
            avg_block_length=avg_block_length,
        )
        s = 0.0
        for t, e in enumerate(eps):
            s = max(0.0, s + drift_target - e)  # edge completely gone (mean 0)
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
        noise_model=noise_model,
        ar1_phi=ar1_phi,
        seed=seed,
    )


def _bartlett_long_run_ratio(values: Sequence[float], lags: int) -> float:
    """Newey-West Bartlett long-run variance ratio (exact match to `engine.long_run_ratio`)."""
    n = len(values)
    mean = sum(values) / n
    centred = [v - mean for v in values]
    plain = sum(c * c for c in centred) / n
    if plain == 0.0:
        return 1.0
    max_lag = max(0, min(lags, n - 1))
    total = plain
    for k in range(1, max_lag + 1):
        cov = sum(centred[i] * centred[i - k] for i in range(k, n)) / n
        total += 2.0 * (1.0 - k / (max_lag + 1)) * cov
    return max(1.0, total / plain)


def calibrate_cusum_conservative(
    *,
    residual_series: Sequence[float],
    baseline_sharpe_annual: float,
    periods_per_year: float,
    horizon_years: float = 5.0,
    target_false_retire_rate: float = 0.05,
    warn_ratio: float = 0.70,
    haircut: float = 0.5,
    slack_fraction: float = 0.5,
    avg_block_length: float = 30.0,
    lrr_lags: int = 250,
    max_autocorr: float = 0.90,
    replications: int = 1000,
    seed: int = 42,
) -> CusumCalibration:
    """Protocol-frozen 3-branch conservative CUSUM calibration (decision 0037 / Model B S6).

    Takes the strictest `retire_h` across three null models so neither short-range AR(1),
    higher-order short-range clustering (AR(2)), nor slow-moving multi-year droughts
    cause excess false retirements:
    1. Politis-Romano stationary block bootstrap (`avg_block_length = 30.0`);
    2. Gaussian AR(1) fitted to sample lag-1 autocorrelation `phi_lag1` (negative clamped to 0);
    3. Gaussian AR(1) fitted to the equivalent autocorrelation inverted from the `lrr_lags`
       (default 250) Bartlett long-run variance ratio: `phi_lrr = (LRR - 1) / (LRR + 1)`.

    Fails closed if `len(residual_series) < max(20, ceil(10 * avg_block_length))` or if
    either `phi_lag1` or `phi_lrr` exceeds `max_autocorr` (default 0.90, indicating corrupt
    or non-stationary input data rather than silently clamping).
    """
    if not math.isfinite(avg_block_length) or avg_block_length < 1.0:
        raise ValueError("avg_block_length 必须不少于 1")
    if lrr_lags < 1:
        raise ValueError("lrr_lags 必须为正整数")
    if not math.isfinite(max_autocorr) or not (0.0 < max_autocorr < 0.95):
        raise ValueError("max_autocorr 必须在 (0, 0.95) 之间")

    min_periods = max(20, math.ceil(10.0 * avg_block_length))
    if len(residual_series) < min_periods:
        raise ValueError(
            f"residual_series 至少需要 {min_periods} 期标准化残差（不少于 10 倍平均块长）"
        )
    vals = [float(v) for v in residual_series]
    if not all(math.isfinite(v) for v in vals):
        raise ValueError("residual_series 包含非有限数值")
    mean_r = sum(vals) / len(vals)
    centered = [v - mean_r for v in vals]
    denom = sum(c * c for c in centered)
    if denom / (len(vals) - 1) <= 1e-18:
        raise ValueError("residual_series 方差过小，无法估计自相关")

    num = sum(centered[i] * centered[i - 1] for i in range(1, len(centered)))
    raw_phi = num / denom
    if raw_phi > max_autocorr:
        raise ValueError(
            f"residual_series 滞后一阶自相关过高（{raw_phi:.3f} > {max_autocorr:g}），"
            "疑似数据异常或非平稳，拒绝静默截断"
        )
    phi_lag1 = max(0.0, raw_phi)

    eff_lags = min(lrr_lags, len(vals) - 1)
    lrr = _bartlett_long_run_ratio(vals, eff_lags)
    phi_lrr = (lrr - 1.0) / (lrr + 1.0)
    if phi_lrr > max_autocorr:
        raise ValueError(
            f"residual_series {eff_lags} 期长期方差比等效自相关过高"
            f"（LRR={lrr:.2f}, phi_lrr={phi_lrr:.3f} > {max_autocorr:g}），"
            "疑似数据异常或非平稳，拒绝静默截断"
        )

    cal_boot = calibrate_cusum_thresholds(
        baseline_sharpe_annual=baseline_sharpe_annual,
        periods_per_year=periods_per_year,
        horizon_years=horizon_years,
        target_false_retire_rate=target_false_retire_rate,
        warn_ratio=warn_ratio,
        haircut=haircut,
        slack_fraction=slack_fraction,
        residual_series=vals,
        avg_block_length=avg_block_length,
        replications=replications,
        seed=seed,
    )
    cal_ar1 = calibrate_cusum_thresholds(
        baseline_sharpe_annual=baseline_sharpe_annual,
        periods_per_year=periods_per_year,
        horizon_years=horizon_years,
        target_false_retire_rate=target_false_retire_rate,
        warn_ratio=warn_ratio,
        haircut=haircut,
        slack_fraction=slack_fraction,
        ar1_phi=phi_lag1,
        replications=replications,
        seed=seed + 1,
    )
    cal_lrr_raw = calibrate_cusum_thresholds(
        baseline_sharpe_annual=baseline_sharpe_annual,
        periods_per_year=periods_per_year,
        horizon_years=horizon_years,
        target_false_retire_rate=target_false_retire_rate,
        warn_ratio=warn_ratio,
        haircut=haircut,
        slack_fraction=slack_fraction,
        ar1_phi=phi_lrr,
        replications=replications,
        seed=seed + 2,
    )
    cal_lrr = replace(
        cal_lrr_raw,
        noise_model=f"bartlett_lrr_ar1(lags={eff_lags},lrr={lrr:.2f},phi={phi_lrr:.3f})",
    )
    return max((cal_boot, cal_ar1, cal_lrr), key=lambda c: c.retire_h)


# --- 3. Modern decay floor (C6 #1) ---


def check_modern_decay_floor(
    *,
    long_sharpe: float,
    modern_net_sharpe: float,
    min_floor: float = 0.20,
    retention_ratio: float = 0.50,
) -> GateVerdict:
    """Deterministic floor replacing underpowered Sharpe-difference tests (Model B C6 #1).

    Both `long_sharpe` and `modern_net_sharpe` MUST use the exact same convention
    (net of costs, annualised, HAC-adjusted). Passes iff
    `modern_net_sharpe >= max(min_floor, retention_ratio * long_sharpe)`.
    """
    for name, val in (
        ("long_sharpe", long_sharpe),
        ("modern_net_sharpe", modern_net_sharpe),
        ("min_floor", min_floor),
        ("retention_ratio", retention_ratio),
    ):
        if not math.isfinite(val):
            raise ValueError(f"{name} 必须是有限数值")
    if min_floor < 0.0:
        raise ValueError("min_floor 不能为负数")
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


@dataclass(frozen=True)
class HedgeSpec:
    """Frozen four-element marginal contribution + crisis prediction contract for a hedge."""

    crisis_predictions: Mapping[str, int]
    benchmark_portfolio: str
    hedge_weight: float
    contribution_metric: str
    contribution_threshold: float


def check_role_registration(
    *,
    family: str,
    role: str,
    existing_family_roles: Mapping[str, str],
    existing_hedge_specs: Mapping[str, HedgeSpec] | None = None,
    crisis_predictions: Mapping[str, int] | None = None,
    benchmark_portfolio: str | None = None,
    hedge_weight: float | None = None,
    contribution_metric: str | None = None,
    contribution_threshold: float | None = None,
) -> GateVerdict:
    """Prevent role-laundering (case/whitespace/Unicode-safe) and freeze hedge contracts."""
    canon_family = _canon_id(family)
    if not canon_family:
        raise ValueError("family 不能为空")
    if role not in VALID_ROLES:
        return GateVerdict(
            passed=False,
            reason=f"无效的策略角色 {role!r}，只能是 return_driver 或 crisis_hedge",
            details={"family": family, "role": role},
        )

    canon_roles: dict[str, str] = {}
    for k, v in existing_family_roles.items():
        ck = _canon_id(k)
        if ck in canon_roles and canon_roles[ck] != v:
            raise ValueError(f"登记表里 {k!r} 规范化后与其他族角色冲突")
        canon_roles[ck] = v

    prior_role = canon_roles.get(canon_family)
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
        elif not all(type(v) is int and v in (-1, 1) for v in crisis_predictions.values()):
            return GateVerdict(
                passed=False,
                reason=(
                    "crisis_predictions 的每个危机预测符号只能是精确整数 +1 或 -1（不能是布尔值）"
                ),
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

        # Fail closed: re-registering an existing crisis_hedge family MUST provide its
        # previously frozen HedgeSpec so benchmark/weight/metric/threshold cannot be tampered with.
        if prior_role == "crisis_hedge":
            if existing_hedge_specs is None:
                return GateVerdict(
                    passed=False,
                    reason=(
                        f"假说族 {family} 已按 crisis_hedge 登记，"
                        "但未提供已冻结的对冲规格表（拒绝放行）"
                    ),
                    details={"family": family, "missing_frozen_spec": True},
                )
            canon_specs: dict[str, HedgeSpec] = {}
            for k, spec in existing_hedge_specs.items():
                ck = _canon_id(k)
                if ck in canon_specs and canon_specs[ck] != spec:
                    raise ValueError(f"对冲规格表里 {k!r} 规范化后存在冲突")
                canon_specs[ck] = spec
            prior_spec = canon_specs.get(canon_family)
            if prior_spec is None:
                return GateVerdict(
                    passed=False,
                    reason=(
                        f"假说族 {family} 已按 crisis_hedge 登记，"
                        "但冻结规格表缺少该族记录（拒绝放行）"
                    ),
                    details={"family": family, "missing_frozen_spec": True},
                )
            if (
                crisis_predictions is None
                or benchmark_portfolio is None
                or hedge_weight is None
                or contribution_metric is None
                or contribution_threshold is None
            ):
                raise RuntimeError("对冲规格校验前字段缺失")
            prior_preds = {_canon_id(k): v for k, v in prior_spec.crisis_predictions.items()}
            curr_preds = {_canon_id(k): v for k, v in crisis_predictions.items()}
            mismatches: list[str] = []
            if prior_preds != curr_preds:
                mismatches.append("crisis_predictions")
            if _canon_id(prior_spec.benchmark_portfolio) != _canon_id(benchmark_portfolio):
                mismatches.append("benchmark_portfolio")
            if not math.isclose(prior_spec.hedge_weight, hedge_weight, rel_tol=0, abs_tol=1e-9):
                mismatches.append("hedge_weight")
            if _canon_id(prior_spec.contribution_metric) != _canon_id(contribution_metric):
                mismatches.append("contribution_metric")
            if not math.isclose(
                prior_spec.contribution_threshold,
                contribution_threshold,
                rel_tol=0,
                abs_tol=1e-12,
            ):
                mismatches.append("contribution_threshold")
            if mismatches:
                return GateVerdict(
                    passed=False,
                    reason=(
                        f"假说族 {family} 的对冲规格已冻结，禁止篡改：" + "、".join(mismatches)
                    ),
                    details={"family": family, "mismatches": mismatches},
                )

    return GateVerdict(
        passed=True,
        reason=f"假说族 {family} 的角色 {role} 登记合规",
        details={"family": family, "role": role},
    )


# --- 5. Absolute NAV no-trade band (C2 & C6 #9) ---


@dataclass(frozen=True)
class RebalanceResult:
    """Result of applying the absolute-NAV no-trade band.

    `traded_abs` equals `sum(|new_w - current_w|)`, matching `engine.portfolio_returns`'s
    `turnover` definition 1:1 (so `cost = traded_abs * one_way_cost_rate`).
    """

    weights: dict[str, float]
    traded_names: tuple[str, ...]
    traded_abs: float
    raw_traded_abs: float
    traded_abs_saved: float


def apply_no_trade_band(
    current_weights: Mapping[str, float],
    target_weights: Mapping[str, float],
    *,
    band_abs: float,
    full_exit_bypasses_band: bool = True,
) -> RebalanceResult:
    """Apply an absolute portfolio-NAV percentage-point no-trade band (e.g. 0.04 = 4 pp).

    Any asset with `|target - current| < band_abs` STRICTLY keeps its `current` weight
    unless `full_exit_bypasses_band` is True and `target == 0.0` (so mechanical trend or
    kill-switch exits are never blocked by the band).

    If keeping in-band legs while executing buys would make `sum(new_weights) > 1.0`, the
    excess is deducted proportionally ONLY from the buying traded legs (`target > current`)
    so in-band legs are NEVER disturbed (guaranteed feasible whenever `sum(current) <= 1`).
    Any trimmed buy that shrinks strictly below `band_abs` is canceled back to `current`
    so sub-band dust trades never pay unnecessary transaction costs.
    """
    if not math.isfinite(band_abs) or band_abs < 0.0:
        raise ValueError("band_abs 必须是非负有限数值")
    names = sorted(set(current_weights) | set(target_weights))
    for name in names:
        cw = float(current_weights.get(name, 0.0))
        tw = float(target_weights.get(name, 0.0))
        if not (math.isfinite(cw) and math.isfinite(tw)) or cw < 0.0 or tw < 0.0:
            raise ValueError(f"仅支持非负有限权重：{name} (current={cw}, target={tw})")
    if sum(float(current_weights.get(n, 0.0)) for n in names) > 1.0 + 1e-9:
        raise ValueError("当前权重之和超过 1.0（本函数仅用于无杠杆组合）")
    if sum(float(target_weights.get(n, 0.0)) for n in names) > 1.0 + 1e-9:
        raise ValueError("目标权重之和超过 1.0（本函数仅用于无杠杆组合）")

    proposed: dict[str, float] = {}
    traded_set: set[str] = set()
    raw_abs_diff = 0.0

    for name in names:
        cw = float(current_weights.get(name, 0.0))
        tw = float(target_weights.get(name, 0.0))
        diff = abs(tw - cw)
        raw_abs_diff += diff
        is_full_exit = full_exit_bypasses_band and tw == 0.0 and cw > 0.0
        if diff >= band_abs or is_full_exit:
            proposed[name] = tw
            if diff > 0.0:
                traded_set.add(name)
        else:
            proposed[name] = cw

    # If sum exceeds 1.0, trim ONLY buying traded legs so in-band kept legs are untouched.
    total = sum(proposed.values())
    if total > 1.0 + 1e-9:
        excess = total - 1.0
        buys = {
            n: proposed[n] - float(current_weights.get(n, 0.0))
            for n in traded_set
            if proposed[n] > float(current_weights.get(n, 0.0))
        }
        total_buy = sum(buys.values())
        if total_buy <= 0.0:
            raise ValueError("无可用买入腿可削减以恢复无杠杆约束")
        trim_ratio = min(1.0, excess / total_buy)
        for n, delta in buys.items():
            cw = float(current_weights.get(n, 0.0))
            trimmed_delta = delta * (1.0 - trim_ratio)
            # Cancel trimmed buys that fall strictly below the no-trade band (leaves cash,
            # keeps sum <= 1.0, and avoids paying fees on sub-band dust trades).
            if trimmed_delta < band_abs - 1e-12:
                proposed[n] = cw
            else:
                proposed[n] = cw + trimmed_delta

    new_weights = {n: w for n, w in proposed.items() if w > 1e-15}
    traded = tuple(
        n
        for n in names
        if abs(new_weights.get(n, 0.0) - float(current_weights.get(n, 0.0))) > 1e-12
    )
    actual_abs_diff = sum(
        abs(new_weights.get(n, 0.0) - float(current_weights.get(n, 0.0))) for n in names
    )
    return RebalanceResult(
        weights=new_weights,
        traded_names=traded,
        traded_abs=actual_abs_diff,
        raw_traded_abs=raw_abs_diff,
        traded_abs_saved=max(0.0, raw_abs_diff - actual_abs_diff),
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
    """Verify directional agreement across unique orthogonal asset slots or regions (C6 #7).

    Duplicate slot IDs (after canonicalization) raise ValueError. Eligible-length slots
    with non-finite (`NaN`/`Inf`) statistics are counted as FAILED (never silently dropped
    to inflate the positive fraction).
    """
    if min_slots < 1 or min_periods_per_slot < 1:
        raise ValueError("min_slots 与 min_periods_per_slot 至少为 1")
    if not (0.0 < min_positive_fraction <= 1.0):
        raise ValueError("min_positive_fraction 必须在 (0, 1] 之间")

    seen: set[str] = set()
    for o in observations:
        key = _canon_id(o.slot)
        if not key:
            raise ValueError("槽位名称不能为空")
        if key in seen:
            raise ValueError(f"槽位重复：{o.slot!r}")
        seen.add(key)

    eligible = [o for o in observations if o.periods >= min_periods_per_slot]
    if len(eligible) < min_slots:
        return GateVerdict(
            passed=False,
            reason=(
                f"有效槽位仅 {len(eligible)} 个（要求至少 {min_slots} 个，"
                f"每槽至少 {min_periods_per_slot} 期）"
            ),
            details={"eligible_slots": len(eligible), "min_slots": min_slots},
        )
    positive = sum(1 for o in eligible if math.isfinite(o.statistic) and o.statistic > 0.0)
    non_finite = sum(1 for o in eligible if not math.isfinite(o.statistic))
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
            "non_finite_slots": non_finite,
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
    min_eligible_regimes: int = 3,
) -> GateVerdict:
    """Enforce minimum length, slot coverage, and uniqueness before counting regimes (C6 #10).

    Duplicate regime IDs or invalid slot counts (`active < 0` or `active > total`) raise
    ValueError. Non-finite statistics on eligible regimes count as FAILED (not dropped).
    """
    if min_periods_per_regime < 1 or min_eligible_regimes < 1:
        raise ValueError("min_periods_per_regime 与 min_eligible_regimes 至少为 1")
    if not (0.0 < min_slot_coverage <= 1.0) or not (0.0 < min_winning_fraction <= 1.0):
        raise ValueError("覆盖率与胜出比例门槛必须在 (0, 1] 之间")

    seen: set[str] = set()
    for r in regimes:
        key = _canon_id(r.regime_id)
        if not key:
            raise ValueError("regime_id 不能为空")
        if key in seen:
            raise ValueError(f"体制编号重复：{r.regime_id!r}")
        seen.add(key)
        if r.total_slots < 0 or r.active_slots < 0 or r.active_slots > r.total_slots:
            raise ValueError(
                f"体制 {r.regime_id} 的槽位计数非法"
                f"（active={r.active_slots}, total={r.total_slots}）"
            )

    eligible = [
        r
        for r in regimes
        if r.periods >= min_periods_per_regime
        and r.total_slots > 0
        and (r.active_slots / r.total_slots) >= min_slot_coverage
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
    wins = sum(1 for r in eligible if math.isfinite(r.statistic) and r.statistic > 0.0)
    non_finite = sum(1 for r in eligible if not math.isfinite(r.statistic))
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
            "non_finite_regimes": non_finite,
            "winning_fraction": frac,
            "excluded_regimes": [r.regime_id for r in regimes if r not in eligible],
        },
    )
