"""G3 meta-research calibration engine: effective independent trials and pure-noise FPR.

Pure synthetic simulation & linear-algebra utilities with zero I/O and zero new external
dependencies (stdlib + existing Polars / `sqp.stats` / `sqp.research.engine`).

Used in G3 (docs/roadmap.md) to:
1. Measure actual false-positive and family-wise error rates of the research protocol on
   pure zero-edge noise (Gaussian, fat-tailed Student-t, autocorrelated AR(1), and
   combined fat-tail + AR(1) + volatility clustering), plus end-to-end verification through
   the real `sqp.research.engine` cross-sectional pipeline.
2. Estimate the effective number of independent trials (`N_eff`) from a set of correlated
   trial return series, avoiding both naive over-counting of near-duplicate tweaks and
   dangerous under-counting of genuinely distinct tests.
"""

from __future__ import annotations

import itertools
import math
import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from statistics import NormalDist

import polars as pl

from sqp import stats
from sqp.research import engine

NOISE_REGIMES = ("gaussian", "fat_tail_t4", "ar1_pos", "fat_tail_ar1")
_Z = NormalDist()


# --- 1. Pure-Python Jacobi symmetric eigendecomposition & effective independent trials ---


def symmetric_eigendecomposition(
    matrix: Sequence[Sequence[float]],
    *,
    tol: float = 1e-12,
    max_sweeps: int = 100,
) -> tuple[tuple[float, ...], tuple[tuple[float, ...], ...]]:
    """Eigenvalues (descending) and orthonormal eigenvectors (columns) of a symmetric matrix.

    Uses classical Jacobi rotations; raises RuntimeError if off-diagonal elements do not
    converge within `max_sweeps` sweeps (never returns silently inaccurate results).
    """
    n = len(matrix)
    if n == 0:
        raise ValueError("矩阵不能为空")
    if max_sweeps < 1:
        raise ValueError("max_sweeps 至少为 1")
    a = [[float(v) for v in row] for row in matrix]
    for i, row in enumerate(a):
        if len(row) != n:
            raise ValueError("矩阵必须是方阵")
        for j, v in enumerate(row):
            if not math.isfinite(v):
                raise ValueError(f"矩阵元素 ({i}, {j}) 包含非有限数值")
    for i in range(n):
        for j in range(i + 1, n):
            if abs(a[i][j] - a[j][i]) > 1e-8:
                raise ValueError(f"矩阵不对称：({i}, {j}) 与 ({j}, {i}) 差异过大")
            avg = 0.5 * (a[i][j] + a[j][i])
            a[i][j] = avg
            a[j][i] = avg

    if n == 1:
        return (a[0][0],), ((1.0,),)

    vecs = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
    converged = False
    max_off = 0.0

    for _ in range(max_sweeps):
        max_off = 0.0
        for p in range(n - 1):
            for q in range(p + 1, n):
                apq = a[p][q]
                abs_apq = abs(apq)
                if abs_apq > max_off:
                    max_off = abs_apq
                if abs_apq <= tol:
                    continue
                app = a[p][p]
                aqq = a[q][q]
                tau = (aqq - app) / (2.0 * apq)
                if tau >= 0.0:
                    t = 1.0 / (tau + math.hypot(1.0, tau))
                else:
                    t = -1.0 / (-tau + math.hypot(1.0, tau))
                c = 1.0 / math.hypot(1.0, t)
                s = t * c

                a[p][p] = app - t * apq
                a[q][q] = aqq + t * apq
                a[p][q] = 0.0
                a[q][p] = 0.0

                for r in range(n):
                    if r in (p, q):
                        continue
                    arp = a[r][p]
                    arq = a[r][q]
                    nrp = c * arp - s * arq
                    nrq = s * arp + c * arq
                    a[r][p] = nrp
                    a[p][r] = nrp
                    a[r][q] = nrq
                    a[q][r] = nrq

                for r in range(n):
                    vrp = vecs[r][p]
                    vrq = vecs[r][q]
                    vecs[r][p] = c * vrp - s * vrq
                    vecs[r][q] = s * vrp + c * vrq

        # Verify actual remaining off-diagonal norm after this sweep.
        rem_off = 0.0
        for p in range(n - 1):
            for q in range(p + 1, n):
                val = abs(a[p][q])
                if val > rem_off:
                    rem_off = val
        max_off = rem_off
        if max_off <= tol:
            converged = True
            break

    if not converged:
        raise RuntimeError(
            f"Jacobi 特征值求解在 {max_sweeps} 轮内未收敛（剩余最大非对角元 {max_off:.3e}）"
        )

    order = sorted(range(n), key=lambda i: a[i][i], reverse=True)
    eigvals = tuple(a[i][i] for i in order)
    eigvecs = tuple(tuple(vecs[r][c] for c in order) for r in range(n))
    return eigvals, eigvecs


def symmetric_eigenvalues(
    matrix: Sequence[Sequence[float]],
    *,
    tol: float = 1e-12,
    max_sweeps: int = 100,
) -> tuple[float, ...]:
    """Eigenvalues of a real symmetric matrix (descending) via classical Jacobi rotations."""
    eigvals, _ = symmetric_eigendecomposition(matrix, tol=tol, max_sweeps=max_sweeps)
    return eigvals


def expected_max_z_bldp(n: int) -> float:
    """Bailey & Lopez de Prado (2014) expected max of `n` iid standard normals."""
    if n <= 1:
        return 0.0
    z1 = _Z.inv_cdf(1.0 - 1.0 / n)
    z2 = _Z.inv_cdf(1.0 - 1.0 / (n * math.e))
    return (1.0 - stats.EULER_MASCHERONI) * z1 + stats.EULER_MASCHERONI * z2


def _expected_max_z_iid(m: int) -> float:
    """Exact numerical E[max of m iid N(0, 1)] via midpoint quadrature."""
    if m <= 1:
        return 0.0
    h = 0.01
    return h * sum(
        (i * h) * m * _Z.pdf(i * h) * (_Z.cdf(i * h) ** (m - 1)) for i in range(-1000, 1001)
    )


def _min_bldp_trials(target: float) -> int:
    """Smallest integer N >= 1 such that `expected_max_z_bldp(N) >= target`."""
    if target <= 1e-12:
        return 1
    lo, hi = 1, 2
    while expected_max_z_bldp(hi) < target - 1e-12:
        lo = hi
        hi *= 2
        if hi > 10_000_000:
            raise ValueError(f"目标期望最大值过大，无法映射到有限试验数：{target:.4f}")
    while lo < hi:
        mid = (lo + hi) // 2
        if expected_max_z_bldp(mid) >= target - 1e-12:
            hi = mid
        else:
            lo = mid + 1
    return lo


@dataclass(frozen=True)
class EffectiveTrialsResult:
    """Effective independent trial count estimated from a correlation matrix.

    `conservative_trials` is the max-equivalent independent trial count N >= 1 used for DSR
    deflation: the smallest integer N whose Bailey & Lopez de Prado expected-max hurdle covers
    the upper confidence bound (E_hat + 2*se) of E[max_i Z_i] for Z ~ N(0, C). Note that by
    Slepian's inequality (and BLdP's slight underestimate at M=2), negatively correlated or
    small independent families can legitimately yield N > M.

    `participation_ratio`, `spectral_entropy`, and `li_ji` are spectral diagnostics only
    and are NOT used to set the DSR hurdle (spectral dispersion under-counts high-rho sets).
    """

    nominal_trials: int
    expected_max_z: float
    expected_max_z_se: float
    conservative_trials: int
    participation_ratio: float
    spectral_entropy: float
    li_ji: float
    mean_abs_offdiag_corr: float
    eigenvalues: tuple[float, ...]


def correlation_matrix(return_series: Sequence[Sequence[float]]) -> list[list[float]]:
    """Sample Pearson correlation matrix across M equal-length trial return series."""
    m = len(return_series)
    if m == 0:
        raise ValueError("试验收益序列列表不能为空")
    n = len(return_series[0])
    if n < 3:
        raise ValueError("每个试验序列至少需要 3 期数据才能估计相关性")
    centred: list[list[float]] = []
    norms: list[float] = []
    for idx, raw in enumerate(return_series):
        if len(raw) != n:
            raise ValueError(f"第 {idx} 条试验序列长度 ({len(raw)}) 与第 0 条 ({n}) 不一致")
        vals = [float(v) for v in raw]
        if not all(math.isfinite(v) for v in vals):
            raise ValueError(f"第 {idx} 条试验序列包含非有限数值")
        mean = sum(vals) / n
        c = [v - mean for v in vals]
        ss = sum(x * x for x in c)
        if max(vals) == min(vals) or ss <= 1e-24 * n * max(1.0, mean * mean):
            raise ValueError(f"第 {idx} 条试验序列方差为零，无法计算相关性")
        norm = math.sqrt(ss)
        centred.append(c)
        norms.append(norm)

    corr = [[1.0 if i == j else 0.0 for j in range(m)] for i in range(m)]
    sumprod = math.sumprod
    for i in range(m):
        ci = centred[i]
        ni = norms[i]
        for j in range(i + 1, m):
            dot = sumprod(ci, centred[j])
            r = max(-1.0, min(1.0, dot / (ni * norms[j])))
            corr[i][j] = r
            corr[j][i] = r
    return corr


def _mc_expected_max_z(
    eigvals: Sequence[float],
    eigvecs: Sequence[Sequence[float]],
    *,
    draws: int,
    seed: int,
) -> tuple[float, float]:
    """Estimate E[max_i Z_i] and its standard error for Z ~ N(0, V diag(lambda+) V^T).

    Uses antithetic pairs `(g, -g)` so `m_k = 0.5 * (max(Lg) - min(Lg))` is strictly
    unbiased with substantially reduced variance and exact 0.0 for identical trials.
    """
    m = len(eigvals)
    pos_cols = [(idx, math.sqrt(ev)) for idx, ev in enumerate(eigvals) if ev > 1e-12]
    if not pos_cols:
        return 0.0, 0.0
    # Factor rows: L[i][j] = V[i][col_j] * sqrt(lambda_j)
    factor = [[eigvecs[i][c] * root for c, root in pos_cols] for i in range(m)]
    r = len(pos_cols)

    # Exact fast-path for all-identical (rank-1 equal-row) correlation matrix.
    if r == 1 and all(abs(factor[i][0] - factor[0][0]) <= 1e-9 for i in range(1, m)):
        return 0.0, 0.0

    pairs = max(100, draws // 2)
    rng = random.Random(seed)
    gauss = rng.gauss
    sumprod = math.sumprod
    sample_means: list[float] = []

    for _ in range(pairs):
        g = [gauss(0.0, 1.0) for _ in range(r)]
        hi = -math.inf
        lo = math.inf
        for row in factor:
            val = sumprod(row, g)
            if val > hi:
                hi = val
            if val < lo:
                lo = val
        sample_means.append(0.5 * (hi - lo))

    mean = sum(sample_means) / pairs
    var = sum((x - mean) ** 2 for x in sample_means) / (pairs - 1)
    se = math.sqrt(var / pairs)
    return mean, se


def effective_trials_from_corr(
    corr: Sequence[Sequence[float]],
    *,
    mc_draws: int = 4000,
    confidence_z: float = 2.0,
    seed: int = 0,
) -> EffectiveTrialsResult:
    """Compute max-equivalent effective independent trials from an M x M correlation matrix.

    Finds the smallest integer N >= 1 such that `expected_max_z_bldp(N) >= E_hat + confidence_z*se`,
    where `E_hat` estimates E[max_i Z_i] for Z ~ N(0, corr) via deterministic antithetic
    Monte Carlo using the Jacobi factor `L = V diag(sqrt(lambda+))` (or exact numerical
    quadrature when `corr` is the identity matrix). Does NOT cap N at M so negatively
    correlated or small independent families (e.g. signal + opposite) are never under-counted.

    Also reports spectral diagnostics (`participation_ratio`, `spectral_entropy`, `li_ji`)
    for inspection only; they are NOT used to set `conservative_trials`.
    """
    m = len(corr)
    if m == 0:
        raise ValueError("相关矩阵不能为空")
    if mc_draws < 200:
        raise ValueError("mc_draws 至少为 200")
    if not math.isfinite(confidence_z) or confidence_z < 0.0:
        raise ValueError("confidence_z 必须是非负有限数字")
    for i in range(m):
        if len(corr[i]) != m:
            raise ValueError("相关矩阵必须是方阵")
        if abs(float(corr[i][i]) - 1.0) > 1e-6:
            raise ValueError(f"相关矩阵对角线 ({i}, {i}) 必须为 1.0")
        for j in range(m):
            val = float(corr[i][j])
            if not math.isfinite(val) or val < -1.0 - 1e-6 or val > 1.0 + 1e-6:
                raise ValueError(f"相关矩阵元素 ({i}, {j}) 超出 [-1, 1] 范围")

    if m == 1:
        return EffectiveTrialsResult(
            nominal_trials=1,
            expected_max_z=0.0,
            expected_max_z_se=0.0,
            conservative_trials=1,
            participation_ratio=1.0,
            spectral_entropy=1.0,
            li_ji=1.0,
            mean_abs_offdiag_corr=0.0,
            eigenvalues=(1.0,),
        )

    raw_eigs, eigvecs = symmetric_eigendecomposition(corr)
    if raw_eigs[-1] < -1e-6:
        raise ValueError(f"矩阵不是半正定相关矩阵（最小特征值 {raw_eigs[-1]:.3e}）")
    eigs = [max(0.0, e) for e in raw_eigs]
    eig_sum = sum(eigs)
    if eig_sum <= 0.0:
        raise ValueError("相关矩阵特征值之和非正")
    scale = m / eig_sum
    eigs = [e * scale for e in eigs]

    sum_sq = sum(e * e for e in eigs)
    pr = max(1.0, min(float(m), (m * m) / sum_sq))

    entropy = 0.0
    for e in eigs:
        p = e / m
        if p > 1e-15:
            entropy -= p * math.log(p)
    spec_ent = max(1.0, min(float(m), math.exp(entropy)))

    li_ji = 0.0
    for e in eigs:
        rounded_e = round(e)
        if abs(e - rounded_e) <= 1e-9:
            e = float(rounded_e)
        li_ji += (1.0 if e >= 1.0 else 0.0) + (e - math.floor(e))
    li_ji = max(1.0, min(float(m), li_ji))

    off_sum = 0.0
    max_abs_off = 0.0
    for i in range(m):
        for j in range(i + 1, m):
            val = abs(float(corr[i][j]))
            off_sum += val
            if val > max_abs_off:
                max_abs_off = val
    mean_abs_corr = off_sum / (m * (m - 1) / 2.0)

    if max_abs_off <= 1e-12:
        e_max = _expected_max_z_iid(m)
        e_se = 0.0
        conservative = max(m, _min_bldp_trials(e_max))
    else:
        e_max, e_se = _mc_expected_max_z(eigs, eigvecs, draws=mc_draws, seed=seed)
        conservative = _min_bldp_trials(e_max + confidence_z * e_se)

    return EffectiveTrialsResult(
        nominal_trials=m,
        expected_max_z=e_max,
        expected_max_z_se=e_se,
        conservative_trials=conservative,
        participation_ratio=pr,
        spectral_entropy=spec_ent,
        li_ji=li_ji,
        mean_abs_offdiag_corr=mean_abs_corr,
        eigenvalues=tuple(eigs),
    )


def effective_independent_trials(
    return_series: Sequence[Sequence[float]],
    *,
    mc_draws: int = 4000,
    confidence_z: float = 2.0,
    seed: int = 0,
) -> EffectiveTrialsResult:
    """Estimate max-equivalent independent trials directly from M equal-length return series."""
    return effective_trials_from_corr(
        correlation_matrix(return_series),
        mc_draws=mc_draws,
        confidence_z=confidence_z,
        seed=seed,
    )


# --- 2. Pure-noise synthetic series generators (strictly zero true alpha) ---


def _student_t(rng: random.Random, df: float) -> float:
    """Unit-variance Student-t draw (df > 2) using stdlib Gauss and Gamma."""
    z = rng.gauss(0.0, 1.0)
    chi2 = rng.gammavariate(0.5 * df, 2.0)
    raw = z / math.sqrt(chi2 / df)
    return raw / math.sqrt(df / (df - 2.0))


def generate_null_returns(
    n: int,
    *,
    regime: str,
    rng: random.Random,
    period_vol: float = 0.01,
) -> list[float]:
    """Generate a synthetic pure-noise (zero-edge) return series of length `n`."""
    if n < 4:
        raise ValueError("n 至少为 4")
    if regime not in NOISE_REGIMES:
        raise ValueError(f"未知噪声体制 {regime!r}，可选：{', '.join(NOISE_REGIMES)}")

    if regime == "gaussian":
        return [rng.gauss(0.0, period_vol) for _ in range(n)]

    if regime == "fat_tail_t4":
        return [_student_t(rng, 4.0) * period_vol for _ in range(n)]

    if regime == "ar1_pos":
        phi = 0.25
        innov_scale = math.sqrt(1.0 - phi * phi) * period_vol
        out = [0.0] * n
        x = rng.gauss(0.0, period_vol)
        out[0] = x
        for i in range(1, n):
            x = phi * x + rng.gauss(0.0, innov_scale)
            out[i] = x
        return out

    # fat_tail_ar1: AR(1) phi=0.20 + Student-t(5) innovations + GARCH(1,1) vol clustering
    phi = 0.20
    omega, alpha_g, beta_g = 0.05, 0.10, 0.85
    innov_scale = math.sqrt(1.0 - phi * phi)
    h = 1.0
    out = [0.0] * n
    prev = 0.0
    for i in range(n):
        eps = _student_t(rng, 5.0)
        shock = math.sqrt(h) * eps
        val = phi * prev + innov_scale * shock
        out[i] = val * period_vol
        prev = val
        h = omega + alpha_g * (shock * shock) + beta_g * h
    return out


# --- 3. Exact protocol gate evaluation matching `engine.summarize` & `sqp.stats` ---


@dataclass(frozen=True)
class GateThresholds:
    """Protocol thresholds evaluated during G3 pure-noise calibration."""

    t_stat: float = 3.0
    deflated_sharpe: float = 0.95
    drop_best_periods: int = 2
    min_positive_quarters: int = 3


@dataclass(frozen=True)
class SeriesEvaluation:
    """Exact summary metrics for one return series, matching `engine.summarize`."""

    sharpe_per_period: float
    sharpe_annual: float
    t_stat: float
    t_stat_hac: float
    autocorrelation_factor: float
    skew: float
    kurtosis: float
    dsr_raw: float
    dsr_hac: float
    drop_best_positive: bool
    positive_quarters: int
    bartlett_long_run_ratio: float = 1.0
    ewc_long_run_ratio: float | None = None
    ewc_short_long_run_ratio: float | None = None


def evaluate_return_series(
    values: Sequence[float],
    *,
    periods_per_year: float,
    trials: int,
    drop_best_periods: int = 2,
    ewc_nu: int | None = None,
    extra_ewc_nus: Sequence[int] = (),
) -> SeriesEvaluation:
    """Compute fat-tail t, HAC t (Bartlett or Bartlett+EWC floor), raw & HAC DSR, and flags.

    Uses the identical Bartlett lag rule and moment formulas as `sqp.research.engine.summarize`
    and `sqp.stats.deflated_sharpe`. When `ewc_nu` and/or `extra_ewc_nus` are provided (Gate D /
    Decision 0058), enforces the low-frequency variance floor across Bartlett and all requested
    EWC degrees of freedom for BOTH `t_stat_hac` and `dsr_hac`.
    """
    n = len(values)
    if n < 4:
        raise ValueError("至少需要 4 期收益")
    if ewc_nu is not None and (
        isinstance(ewc_nu, bool) or not isinstance(ewc_nu, int) or ewc_nu < 1
    ):
        raise ValueError("ewc_nu 必须是正整数或 None")
    if isinstance(extra_ewc_nus, (str, bytes)):
        raise ValueError("extra_ewc_nus 必须是正整数序列")
    extra_nus_tuple = tuple(extra_ewc_nus)
    for nu in extra_nus_tuple:
        if isinstance(nu, bool) or not isinstance(nu, int) or nu < 1:
            raise ValueError("extra_ewc_nus 中的每一项都必须是正整数")
    vals = [float(v) for v in values]
    mean = sum(vals) / n
    centred = [v - mean for v in vals]
    var = sum(c * c for c in centred) / (n - 1)
    if max(vals) == min(vals) or var <= 1e-24 * max(1.0, mean * mean):
        return SeriesEvaluation(
            sharpe_per_period=0.0,
            sharpe_annual=0.0,
            t_stat=0.0,
            t_stat_hac=0.0,
            autocorrelation_factor=1.0,
            skew=0.0,
            kurtosis=3.0,
            dsr_raw=0.5,
            dsr_hac=0.5,
            drop_best_positive=False,
            positive_quarters=0,
            bartlett_long_run_ratio=1.0,
            ewc_long_run_ratio=1.0 if ewc_nu is not None else None,
            ewc_short_long_run_ratio=1.0 if extra_nus_tuple else None,
        )

    sd = math.sqrt(var)
    m2 = sum(c * c for c in centred) / n
    skew = sum(c**3 for c in centred) / n / (m2**1.5)
    kurt = sum(c**4 for c in centred) / n / (m2**2)
    sr = mean / sd
    se = stats.sharpe_standard_error(sr, n, skew, kurt)
    t_stat = sr / se

    lags = max(int(4 * (n / 100) ** (2 / 9)), round(7 * periods_per_year / 365))
    lrr_bartlett = engine.long_run_ratio(vals, lags)
    lrr_ewc = engine.ewc_long_run_ratio(vals, ewc_nu) if ewc_nu is not None else None
    extra_lrrs = [engine.ewc_long_run_ratio(vals, nu) for nu in extra_nus_tuple]
    lrr_ewc_short = max(extra_lrrs) if extra_lrrs else None
    lrr_candidates = [lrr_bartlett]
    if lrr_ewc is not None:
        lrr_candidates.append(lrr_ewc)
    lrr_candidates.extend(extra_lrrs)
    effective_lrr = max(lrr_candidates)
    inflation = math.sqrt(effective_lrr)
    t_stat_hac = t_stat / inflation

    dsr_raw = stats.deflated_sharpe(sr, n, max(1, trials), skew=skew, kurtosis=kurt)
    # Exact continuous HAC-adjusted DSR: under positive autocorrelation (Lo 2002), both
    # the null Sharpe dispersion (expected max) and estimator SE inflate by sqrt(effective_lrr).
    eff_trials = max(1, trials)
    if eff_trials > 1:
        z1 = _Z.inv_cdf(1.0 - 1.0 / eff_trials)
        z2 = _Z.inv_cdf(1.0 - 1.0 / (eff_trials * math.e))
        bar_iid = ((1.0 - stats.EULER_MASCHERONI) * z1 + stats.EULER_MASCHERONI * z2) / math.sqrt(
            n - 1
        )
    else:
        bar_iid = 0.0
    se_hac = se * inflation
    bar_hac = bar_iid * inflation
    dsr_hac = _Z.cdf((sr - bar_hac) / se_hac)

    k_drop = min(max(0, drop_best_periods), n - 1)
    if k_drop == 0:
        drop_pos = sum(vals) > 0.0
    else:
        ordered = sorted(vals)
        drop_pos = sum(ordered[:-k_drop]) > 0.0

    quarter = n // 4
    pos_q = 0
    for q in range(4):
        piece = vals[q * quarter : (q + 1) * quarter if q < 3 else n]
        if sum(piece) > 0.0:
            pos_q += 1

    return SeriesEvaluation(
        sharpe_per_period=sr,
        sharpe_annual=sr * math.sqrt(periods_per_year),
        t_stat=t_stat,
        t_stat_hac=t_stat_hac,
        autocorrelation_factor=effective_lrr,
        skew=skew,
        kurtosis=kurt,
        dsr_raw=dsr_raw,
        dsr_hac=dsr_hac,
        drop_best_positive=drop_pos,
        positive_quarters=pos_q,
        bartlett_long_run_ratio=lrr_bartlett,
        ewc_long_run_ratio=lrr_ewc,
        ewc_short_long_run_ratio=lrr_ewc_short,
    )


@dataclass(frozen=True)
class RegimeCalibrationResult:
    """Empirical false-positive / family-wise error rates under one pure-noise regime."""

    regime: str
    periods: int
    periods_per_year: float
    replications: int
    trials_per_rep: int
    pairwise_corr: float
    mean_effective_trials: float
    fpr_raw_t: float
    fpr_hac_t: float
    fpr_hac_and_dsr_raw: float
    fpr_full_protocol: float
    mean_max_sharpe: float
    p95_max_sharpe: float


def calibrate_null_thresholds(
    *,
    periods: int,
    periods_per_year: float,
    replications: int = 400,
    trials_per_rep: int = 1,
    pairwise_corr: float = 0.0,
    regimes: Sequence[str] = NOISE_REGIMES,
    thresholds: GateThresholds = GateThresholds(),
    neff_draws: int = 4000,
    seed: int = 42,
) -> tuple[RegimeCalibrationResult, ...]:
    """Measure empirical FPR (trials_per_rep=1) or FWER (trials_per_rep>1) on pure noise.

    When `trials_per_rep > 1`, simulates a family of M zero-edge trials with pairwise
    correlation `pairwise_corr` (via a shared common factor), estimates `N_eff` on each
    replication via `effective_independent_trials`, selects the highest-Sharpe trial
    (mimicking researcher selection bias), and checks what fraction survive each gate.
    """
    if periods < 16:
        raise ValueError("periods 至少为 16")
    if replications < 20:
        raise ValueError("replications 至少为 20")
    if trials_per_rep < 1:
        raise ValueError("trials_per_rep 至少为 1")
    if not (0.0 <= pairwise_corr < 1.0):
        raise ValueError("pairwise_corr 必须在 [0, 1) 之间")

    rng = random.Random(seed)
    results: list[RegimeCalibrationResult] = []
    sqrt_rho = math.sqrt(pairwise_corr)
    sqrt_one_minus_rho = math.sqrt(1.0 - pairwise_corr)

    for regime in regimes:
        pass_raw_t = 0
        pass_hac_t = 0
        pass_hac_dsr_raw = 0
        pass_full = 0
        max_sharpes: list[float] = []
        n_eff_sum = 0.0

        for _ in range(replications):
            if trials_per_rep == 1:
                family = [generate_null_returns(periods, regime=regime, rng=rng)]
                n_eff = 1
            else:
                if pairwise_corr > 0.0:
                    common = generate_null_returns(periods, regime=regime, rng=rng)
                    family = []
                    for _ in range(trials_per_rep):
                        idio = generate_null_returns(periods, regime=regime, rng=rng)
                        family.append(
                            [
                                sqrt_rho * f + sqrt_one_minus_rho * e
                                for f, e in zip(common, idio, strict=True)
                            ]
                        )
                else:
                    family = [
                        generate_null_returns(periods, regime=regime, rng=rng)
                        for _ in range(trials_per_rep)
                    ]
                n_eff = effective_independent_trials(
                    family, mc_draws=neff_draws, seed=seed
                ).conservative_trials

            n_eff_sum += n_eff
            # Pick the best-Sharpe trial (worst-case researcher data-mining selection).
            best_eval: SeriesEvaluation | None = None
            for series in family:
                ev = evaluate_return_series(
                    series,
                    periods_per_year=periods_per_year,
                    trials=n_eff,
                    drop_best_periods=thresholds.drop_best_periods,
                )
                if best_eval is None or ev.sharpe_annual > best_eval.sharpe_annual:
                    best_eval = ev
            assert best_eval is not None

            max_sharpes.append(best_eval.sharpe_annual)
            if best_eval.t_stat >= thresholds.t_stat:
                pass_raw_t += 1
            if best_eval.t_stat_hac >= thresholds.t_stat:
                pass_hac_t += 1
            if (
                best_eval.t_stat_hac >= thresholds.t_stat
                and best_eval.dsr_raw >= thresholds.deflated_sharpe
            ):
                pass_hac_dsr_raw += 1
            if (
                best_eval.t_stat_hac >= thresholds.t_stat
                and best_eval.dsr_hac >= thresholds.deflated_sharpe
                and best_eval.drop_best_positive
                and best_eval.positive_quarters >= thresholds.min_positive_quarters
            ):
                pass_full += 1

        max_sharpes.sort()
        p95_idx = min(replications - 1, math.ceil(0.95 * replications) - 1)
        results.append(
            RegimeCalibrationResult(
                regime=regime,
                periods=periods,
                periods_per_year=periods_per_year,
                replications=replications,
                trials_per_rep=trials_per_rep,
                pairwise_corr=pairwise_corr,
                mean_effective_trials=n_eff_sum / replications,
                fpr_raw_t=pass_raw_t / replications,
                fpr_hac_t=pass_hac_t / replications,
                fpr_hac_and_dsr_raw=pass_hac_dsr_raw / replications,
                fpr_full_protocol=pass_full / replications,
                mean_max_sharpe=sum(max_sharpes) / replications,
                p95_max_sharpe=max_sharpes[p95_idx],
            )
        )
    return tuple(results)


# --- 4. End-to-end real `engine.py` cross-sectional noise calibration ---


@dataclass(frozen=True)
class EngineNoiseCalibration:
    replications: int
    symbols: int
    periods: int
    cost_rate: float
    mean_gross_sharpe: float
    mean_net_sharpe: float
    fpr_gross_t_hac: float
    fpr_net_t_hac: float
    seed: int


def calibrate_engine_panel_noise(
    *,
    replications: int = 30,
    symbols: int = 12,
    periods: int = 90,
    groups: int = 3,
    cost_rate: float = 0.0005,
    t_threshold: float = 3.0,
    periods_per_year: float = 365.0,
    seed: int = 42,
) -> EngineNoiseCalibration:
    """Feed pure zero-edge synthetic panels through the REAL `sqp.research.engine` pipeline.

    Verifies that `prices_at -> period_returns -> quantile_weights -> portfolio_returns ->
    summarize` does not introduce lookahead or false-positive inflation on random signals.
    """
    if replications < 5 or symbols < groups * 2 or periods < 12:
        raise ValueError("参数过小：请保证 replications >= 5、symbols >= 2*groups、periods >= 12")
    rng = random.Random(seed)
    start = datetime(2024, 1, 1, tzinfo=UTC)
    times = engine.rebalance_times(start, start + timedelta(days=periods), timedelta(days=1))
    sym_names = [f"SYM{i:02d}" for i in range(symbols)]

    gross_sharpes: list[float] = []
    net_sharpes: list[float] = []
    gross_hits = 0
    net_hits = 0

    for _ in range(replications):
        k_sym: list[str] = []
        k_time: list[datetime] = []
        k_close: list[float] = []
        s_sym: list[str] = []
        s_time: list[datetime] = []
        s_know: list[datetime] = []
        s_val: list[float] = []

        for sym in sym_names:
            price = 100.0
            for idx, t in enumerate(times):
                k_sym.append(sym)
                k_time.append(t)
                k_close.append(price)
                if idx < len(times) - 1:
                    s_sym.append(sym)
                    s_time.append(t)
                    s_know.append(t)
                    s_val.append(rng.gauss(0.0, 1.0))
                # Independent zero-mean log-return for the next period (strictly unforecastable).
                price *= math.exp(rng.gauss(0.0, 0.02))

        klines = pl.DataFrame(
            {
                "symbol": k_sym,
                "close": k_close,
                "knowable_time": pl.Series(k_time).cast(engine.TIME),
            }
        )
        signal = pl.DataFrame(
            {
                "symbol": s_sym,
                "time": pl.Series(s_time).cast(engine.TIME),
                "knowable_time": pl.Series(s_know).cast(engine.TIME),
                "value": s_val,
            }
        )

        prices = engine.prices_at(klines, times, max_staleness=timedelta(hours=24))
        rets = engine.period_returns(prices)
        weights = engine.quantile_weights(
            signal, prices, groups=groups, long="high", min_names=symbols
        )
        port = engine.portfolio_returns(weights, rets, cost_rate=cost_rate)
        gross_sum = engine.summarize(port, column="gross", periods_per_year=periods_per_year)
        net_sum = engine.summarize(port, column="net", periods_per_year=periods_per_year)

        gross_sharpes.append(float(gross_sum["sharpe_annual_hac"]))
        net_sharpes.append(float(net_sum["sharpe_annual_hac"]))
        if float(gross_sum["t_stat_hac"]) >= t_threshold:
            gross_hits += 1
        if float(net_sum["t_stat_hac"]) >= t_threshold:
            net_hits += 1

    return EngineNoiseCalibration(
        replications=replications,
        symbols=symbols,
        periods=periods,
        cost_rate=cost_rate,
        mean_gross_sharpe=sum(gross_sharpes) / replications,
        mean_net_sharpe=sum(net_sharpes) / replications,
        fpr_gross_t_hac=gross_hits / replications,
        fpr_net_t_hac=net_hits / replications,
        seed=seed,
    )


# --- 5. Combinatorially Symmetric Cross-Validation (CSCV) PBO (Bailey et al. 2017) ---


@dataclass(frozen=True)
class PboCscvResult:
    """Probability of Backtest Overfitting computed via exact CSCV block splits.

    Reference: Bailey, Borwein, Lopez de Prado, Zhu (2017), *The Probability of Backtest
    Overfitting*, Journal of Computational Finance. Pure stdlib implementation using
    mean-centered block sufficient statistics for exact, cancellation-free evaluation.
    """

    pbo: float
    num_blocks: int
    num_splits: int
    num_arms: int
    median_oos_sharpe_of_is_winner: float
    mean_logit: float


def compute_pbo_cscv(
    arm_returns: Sequence[Sequence[float]],
    *,
    max_blocks: int = 16,
    min_block_len: int = 4,
) -> PboCscvResult:
    """Compute exact CSCV PBO across `M >= 2` equal-length strategy/parameter arms.

    Partitions the `N` periods into the largest even number `S <= max_blocks` of contiguous
    blocks with each block having at least `min_block_len` periods (distributing `N % S`
    evenly so zero observations are dropped). Across all `C(S, S/2)` equal-half splits
    into in-sample (IS) and out-of-sample (OOS), measures the fraction of splits where the
    IS Sharpe winner ranks at or below the OOS median (`rel_rank <= 0.5`, i.e., `logit <= 0`).
    Ties for IS winner are broken conservatively by taking the tied arm with lowest OOS Sharpe.
    """
    m = len(arm_returns)
    if m < 2:
        raise ValueError("计算 CSCV PBO 至少需要 2 条同长收益序列（多臂比较）")
    if isinstance(max_blocks, bool) or not isinstance(max_blocks, int) or max_blocks < 4:
        raise ValueError("max_blocks 必须是不少于 4 的偶数")
    if max_blocks % 2 != 0:
        raise ValueError("max_blocks 必须是偶数")
    if isinstance(min_block_len, bool) or not isinstance(min_block_len, int) or min_block_len < 2:
        raise ValueError("min_block_len 必须是不少于 2 的整数")

    n = len(arm_returns[0])
    if n < 4 * min_block_len:
        raise ValueError(
            f"收益序列长度 ({n}) 过短，至少需要 {4 * min_block_len} 期才能构成 4 个以上 CSCV 分块"
        )

    cleaned: list[list[float]] = []
    for idx, raw in enumerate(arm_returns):
        if len(raw) != n:
            raise ValueError(f"第 {idx} 臂序列长度 ({len(raw)}) 与第 0 臂 ({n}) 不一致")
        vals: list[float] = []
        for j, v in enumerate(raw):
            if (
                isinstance(v, bool)
                or not isinstance(v, (int, float))
                or not math.isfinite(float(v))
            ):
                raise ValueError(f"第 {idx} 臂第 {j} 期包含非有限数值")
            vals.append(float(v))
        cleaned.append(vals)

    raw_s = min(max_blocks, n // min_block_len)
    s = raw_s if raw_s % 2 == 0 else raw_s - 1
    if s < 4:
        raise ValueError("有效 CSCV 分块数不足 4 块")
    half_s = s // 2

    # Partition [0, n) into S contiguous blocks without dropping any observations.
    base_len, rem = divmod(n, s)
    block_lens: list[int] = [base_len + (1 if b < rem else 0) for b in range(s)]
    block_bounds: list[tuple[int, int]] = []
    pos = 0
    for bl in block_lens:
        block_bounds.append((pos, pos + bl))
        pos += bl

    # Precompute mean-centered sufficient statistics per (arm, block) to prevent cancellation.
    arm_means: list[float] = []
    block_sums: list[list[float]] = []
    block_sqs: list[list[float]] = []
    tot_sqs: list[float] = []
    for vals in cleaned:
        mu = sum(vals) / n
        arm_means.append(mu)
        b_sums: list[float] = []
        b_sqs: list[float] = []
        tq = 0.0
        for lo, hi in block_bounds:
            bs = 0.0
            bq = 0.0
            for t in range(lo, hi):
                y = vals[t] - mu
                bs += y
                bq += y * y
            b_sums.append(bs)
            b_sqs.append(bq)
            tq += bq
        block_sums.append(b_sums)
        block_sqs.append(b_sqs)
        tot_sqs.append(tq)

    overfit_splits = 0
    num_splits = 0
    logit_sum = 0.0
    winner_oos_list: list[float] = []
    inv_m_plus_1 = 1.0 / (m + 1.0)
    tie_tol = 1e-12

    for comb in itertools.combinations(range(s), half_s):
        n_is = 0
        for b in comb:
            n_is += block_lens[b]
        n_oos = n - n_is
        inv_n_is = 1.0 / n_is
        inv_n_oos = 1.0 / n_oos
        inv_df_is = 1.0 / (n_is - 1)
        inv_df_oos = 1.0 / (n_oos - 1)

        sr_is: list[float] = []
        sr_oos: list[float] = []
        best_is = -math.inf

        for a in range(m):
            mu = arm_means[a]
            bs_a = block_sums[a]
            bq_a = block_sqs[a]
            y_sum_is = 0.0
            y_sq_is = 0.0
            for b in comb:
                y_sum_is += bs_a[b]
                y_sq_is += bq_a[b]
            # Because y is full-sample centered, sum(y_all) == 0 => y_sum_oos = -y_sum_is.
            y_sum_oos = -y_sum_is
            y_sq_oos = tot_sqs[a] - y_sq_is

            mean_is = mu + y_sum_is * inv_n_is
            var_is = (y_sq_is - y_sum_is * y_sum_is * inv_n_is) * inv_df_is
            tol_is = 1e-24 * max(1.0, mean_is * mean_is)
            val_is = 0.0 if var_is <= tol_is else mean_is / math.sqrt(var_is)

            mean_oos = mu + y_sum_oos * inv_n_oos
            var_oos = (y_sq_oos - y_sum_oos * y_sum_oos * inv_n_oos) * inv_df_oos
            tol_oos = 1e-24 * max(1.0, mean_oos * mean_oos)
            val_oos = 0.0 if var_oos <= tol_oos else mean_oos / math.sqrt(var_oos)

            sr_is.append(val_is)
            sr_oos.append(val_oos)
            if val_is > best_is:
                best_is = val_is

        # Conservative IS tie-breaking: among arms tied for best IS Sharpe, take lowest OOS Sharpe.
        winner_oos = min(sr_oos[a] for a in range(m) if sr_is[a] >= best_is - tie_tol)
        winner_oos_list.append(winner_oos)

        below = 0
        equal = 0
        for val_oos in sr_oos:
            if val_oos < winner_oos - tie_tol:
                below += 1
            elif abs(val_oos - winner_oos) <= tie_tol:
                equal += 1
        rank_1based = below + 0.5 * (equal + 1)
        rel_rank = rank_1based * inv_m_plus_1
        logit = math.log(rel_rank / (1.0 - rel_rank))
        logit_sum += logit
        if rel_rank <= 0.5 + tie_tol:
            overfit_splits += 1
        num_splits += 1

    winner_oos_list.sort()
    mid = num_splits // 2
    if num_splits % 2 == 1:
        med_oos = winner_oos_list[mid]
    else:
        med_oos = 0.5 * (winner_oos_list[mid - 1] + winner_oos_list[mid])

    return PboCscvResult(
        pbo=overfit_splits / num_splits,
        num_blocks=s,
        num_splits=num_splits,
        num_arms=m,
        median_oos_sharpe_of_is_winner=med_oos,
        mean_logit=logit_sum / num_splits,
    )
