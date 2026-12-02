"""Single production protocol adjudication entrypoint (G4 PR #1, Decision 0038 Conditions A & C).

Every threshold, effective-trials setting, and strong-autocorrelation boundary is loaded
exclusively from the frozen `config/protocol.toml` — zero hardcoded gate constants exist in
production verdict logic.

Internal calculations directly reuse the G3-calibrated primitives:
- `sqp.research.calibration.correlation_matrix`
- `sqp.research.calibration.effective_trials_from_corr` (`mc_draws` read from `protocol.toml`)
- `sqp.research.calibration.evaluate_return_series` (`drop_best_periods` read from `protocol.toml`)
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from sqp import config
from sqp.research import calibration

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_PROTOCOL_FILE = _REPO_ROOT / config.PROTOCOL_PATH


@dataclass(frozen=True)
class ProtocolSpec:
    """Frozen protocol parameters loaded strictly from `config/protocol.toml`."""

    statistic_basis: str
    t_stat: float
    t_stat_with_mechanism: float
    mechanism_exception_max_lag1_autocorr: float
    deflated_sharpe: float
    pbo_max: float
    cost_multiplier: float
    drop_best_periods: int
    param_perturbation: float
    min_positive_quarters: int
    nominal_fwer_cap: float
    effective_trials_method: str
    mc_draws: int
    confidence_z: float
    aggregation_scope: str
    inherited_trials_counting: str
    missing_series_counting: str
    protocol_sha256: str


def _require_number(section: dict, key: str, section_name: str) -> float:
    val = section.get(key)
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
        raise ValueError(f"config/protocol.toml [{section_name}].{key} 缺失或不是有限数字")
    return float(val)


def _require_int(section: dict, key: str, section_name: str) -> int:
    val = section.get(key)
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"config/protocol.toml [{section_name}].{key} 缺失或不是整数")
    return val


def _require_str(section: dict, key: str, section_name: str) -> str:
    val = section.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"config/protocol.toml [{section_name}].{key} 缺失或不是非空字符串")
    return val.strip()


def load_protocol_spec(path: Path | None = None) -> ProtocolSpec:
    """Load and validate all production adjudication parameters from `config/protocol.toml`."""
    target = path if path is not None else _DEFAULT_PROTOCOL_FILE
    raw_bytes = target.read_bytes()
    proto = config.load_protocol(raw_bytes.decode("utf-8"))

    th = proto.get("thresholds")
    eff = proto.get("effective_trials")
    if not isinstance(th, dict) or not isinstance(eff, dict):
        raise ValueError("config/protocol.toml 缺少 [thresholds] 或 [effective_trials] 小节")

    statistic_basis = _require_str(th, "statistic_basis", "thresholds")
    if statistic_basis != "bartlett_hac":
        raise ValueError(
            f"规程要求 statistic_basis 必须为 'bartlett_hac'，实际为 {statistic_basis!r}"
        )

    t_stat = _require_number(th, "t_stat", "thresholds")
    t_stat_with_mechanism = _require_number(th, "t_stat_with_mechanism", "thresholds")
    max_lag1 = _require_number(th, "mechanism_exception_max_lag1_autocorr", "thresholds")
    deflated_sharpe = _require_number(th, "deflated_sharpe", "thresholds")
    pbo_max = _require_number(th, "pbo", "thresholds")
    cost_multiplier = _require_number(th, "cost_multiplier", "thresholds")
    drop_best_periods = _require_int(th, "drop_best_periods", "thresholds")
    param_perturbation = _require_number(th, "param_perturbation", "thresholds")
    min_positive_quarters = _require_int(th, "min_positive_quarters", "thresholds")
    nominal_fwer_cap = _require_number(th, "nominal_fwer_cap", "thresholds")

    if t_stat <= 0.0 or t_stat_with_mechanism <= 0.0 or t_stat_with_mechanism > t_stat:
        raise ValueError("config/protocol.toml 必须满足 0 < t_stat_with_mechanism <= t_stat")
    if not (0.0 <= max_lag1 < 1.0):
        raise ValueError("mechanism_exception_max_lag1_autocorr 必须在 [0, 1) 之间")
    if not (0.5 <= deflated_sharpe < 1.0):
        raise ValueError("deflated_sharpe 必须在 [0.5, 1) 之间")
    if not (0.0 < pbo_max <= 1.0):
        raise ValueError("pbo 必须在 (0, 1] 之间")
    if cost_multiplier < 1.0:
        raise ValueError("cost_multiplier 必须不少于 1.0")
    if drop_best_periods < 0:
        raise ValueError("drop_best_periods 不能为负数")
    if not (0.0 < param_perturbation < 1.0):
        raise ValueError("param_perturbation 必须在 (0, 1) 之间")
    if not (0 <= min_positive_quarters <= 4):
        raise ValueError("min_positive_quarters 必须在 [0, 4] 之间")
    if not (0.0 < nominal_fwer_cap < 0.5):
        raise ValueError("nominal_fwer_cap 必须在 (0, 0.5) 之间")

    method = _require_str(eff, "method", "effective_trials")
    if method != "mc_max_equivalent_bldp":
        raise ValueError(
            f"规程要求 effective_trials.method 为 'mc_max_equivalent_bldp'，实际为 {method!r}"
        )
    mc_draws = _require_int(eff, "mc_draws", "effective_trials")
    confidence_z = _require_number(eff, "confidence_z", "effective_trials")
    if mc_draws < 200:
        raise ValueError("effective_trials.mc_draws 至少为 200")
    if confidence_z < 0.0:
        raise ValueError("effective_trials.confidence_z 不能为负数")

    return ProtocolSpec(
        statistic_basis=statistic_basis,
        t_stat=t_stat,
        t_stat_with_mechanism=t_stat_with_mechanism,
        mechanism_exception_max_lag1_autocorr=max_lag1,
        deflated_sharpe=deflated_sharpe,
        pbo_max=pbo_max,
        cost_multiplier=cost_multiplier,
        drop_best_periods=drop_best_periods,
        param_perturbation=param_perturbation,
        min_positive_quarters=min_positive_quarters,
        nominal_fwer_cap=nominal_fwer_cap,
        effective_trials_method=method,
        mc_draws=mc_draws,
        confidence_z=confidence_z,
        aggregation_scope=_require_str(eff, "aggregation_scope", "effective_trials"),
        inherited_trials_counting=_require_str(
            eff, "inherited_trials_counting", "effective_trials"
        ),
        missing_series_counting=_require_str(eff, "missing_series_counting", "effective_trials"),
        protocol_sha256=hashlib.sha256(raw_bytes).hexdigest(),
    )


def sample_lag1_autocorr(values: Sequence[float]) -> float:
    """Compute sample lag-1 autocorrelation used by Decision 0038 Condition C."""
    n = len(values)
    if n < 4:
        raise ValueError("至少需要 4 期收益才能估计滞后 1 阶自相关")
    if any(isinstance(v, bool) for v in values):
        raise ValueError("收益序列不能包含布尔值")
    vals = [float(v) for v in values]
    if not all(math.isfinite(v) for v in vals):
        raise ValueError("收益序列包含非有限数值")
    mean = sum(vals) / n
    centred = [v - mean for v in vals]
    denom = sum(c * c for c in centred)
    if max(vals) == min(vals) or denom <= 1e-24 * n * max(1.0, mean * mean):
        return 0.0
    num = sum(centred[i] * centred[i - 1] for i in range(1, n))
    return max(-1.0, min(1.0, num / denom))


@dataclass(frozen=True)
class ProtocolVerdict:
    """Auditable deterministic verdict produced by `adjudicate_protocol`."""

    passed: bool
    verdict: str  # "通过" | "不通过" (aligned with sqp.research.studies.VERDICTS)
    failed_gates: tuple[str, ...]
    reasons: tuple[str, ...]
    evaluation: calibration.SeriesEvaluation
    lag1_autocorr: float
    effective_trials_total: int
    effective_trials_mc: int
    inherited_trials: int
    missing_series_trials: int
    effective_t_threshold: float
    effective_dsr_threshold: float
    mechanism_exception_applied: bool
    mechanism_exception_denied_reason: str | None
    protocol_sha256: str
    mc_draws: int

    def to_dict(self) -> dict[str, object]:
        """JSON-serializable summary for private bucket trial results (never public logs)."""
        return {
            "passed": self.passed,
            "verdict": self.verdict,
            "failed_gates": list(self.failed_gates),
            "reasons": list(self.reasons),
            "sharpe_annual": round(self.evaluation.sharpe_annual, 6),
            "t_stat": round(self.evaluation.t_stat, 6),
            "t_stat_hac": round(self.evaluation.t_stat_hac, 6),
            "autocorrelation_factor": round(self.evaluation.autocorrelation_factor, 6),
            "lag1_autocorr": round(self.lag1_autocorr, 6),
            "dsr_raw": round(self.evaluation.dsr_raw, 6),
            "dsr_hac": round(self.evaluation.dsr_hac, 6),
            "drop_best_positive": self.evaluation.drop_best_positive,
            "positive_quarters": self.evaluation.positive_quarters,
            "effective_trials_total": self.effective_trials_total,
            "effective_trials_mc": self.effective_trials_mc,
            "inherited_trials": self.inherited_trials,
            "missing_series_trials": self.missing_series_trials,
            "effective_t_threshold": self.effective_t_threshold,
            "effective_dsr_threshold": self.effective_dsr_threshold,
            "mechanism_exception_applied": self.mechanism_exception_applied,
            "mechanism_exception_denied_reason": self.mechanism_exception_denied_reason,
            "protocol_sha256": self.protocol_sha256,
            "mc_draws": self.mc_draws,
        }


def adjudicate_protocol(
    returns: Sequence[float],
    *,
    periods_per_year: float,
    peer_return_series: Sequence[Sequence[float]] = (),
    inherited_trials: int = 0,
    missing_series_trials: int = 0,
    mechanism_exception: str | None = None,
    card_t_stat_threshold: float | None = None,
    card_dsr_threshold: float | None = None,
    card_pbo_threshold: float | None = None,
    double_cost_returns: Sequence[float] | None = None,
    pbo: float | None = None,
    param_perturbation_sign_preserved: bool | None = None,
    protocol: ProtocolSpec | None = None,
    mc_seed: int = 0,
) -> ProtocolVerdict:
    """Single production adjudication function governed strictly by `config/protocol.toml`.

    Enforces:
    - All thresholds & `mc_draws` loaded from `config/protocol.toml` (zero hardcoded thresholds);
    - Exact S7 trial aggregation:
      `N_total = inherited + N_eff_MC([returns, *peer_return_series]) + missing_series`;
    - Exact Bartlett HAC `t_stat_hac` & `dsr_hac` via `calibration.evaluate_return_series`;
    - Decision 0038 Condition C: denies `t_stat_with_mechanism` whenever sample lag-1
      autocorrelation exceeds `protocol.mechanism_exception_max_lag1_autocorr` (0.30);
    - Optional robustness checks (`double_cost_returns`, `pbo`, `param_perturbation_sign_preserved`)
      fail closed whenever supplied.
    """
    spec = protocol if protocol is not None else load_protocol_spec()

    if (
        isinstance(periods_per_year, bool)
        or not math.isfinite(periods_per_year)
        or periods_per_year <= 0.0
    ):
        raise ValueError("periods_per_year 必须是有限正数")
    if isinstance(inherited_trials, bool) or inherited_trials < 0:
        raise ValueError("inherited_trials 必须是非负整数")
    if isinstance(missing_series_trials, bool) or missing_series_trials < 0:
        raise ValueError("missing_series_trials 必须是非负整数")
    if len(returns) < 4:
        raise ValueError("收益序列至少需要 4 期")
    if any(isinstance(v, bool) for v in returns):
        raise ValueError("收益序列不能包含布尔值")
    vals = [float(v) for v in returns]
    if not all(math.isfinite(v) for v in vals):
        raise ValueError("收益序列包含非有限数值")

    has_mechanism = isinstance(mechanism_exception, str) and bool(mechanism_exception.strip())
    if card_t_stat_threshold is not None:
        if isinstance(card_t_stat_threshold, bool) or not math.isfinite(card_t_stat_threshold):
            raise ValueError("card_t_stat_threshold 必须是有限数字")
        min_allowed_t = spec.t_stat_with_mechanism if has_mechanism else spec.t_stat
        if card_t_stat_threshold < min_allowed_t:
            raise ValueError(
                f"假说卡 t_stat 门槛 ({card_t_stat_threshold:g}) "
                f"不能低于规程下限 ({min_allowed_t:g})"
            )

    if card_dsr_threshold is not None:
        if isinstance(card_dsr_threshold, bool) or not math.isfinite(card_dsr_threshold):
            raise ValueError("card_dsr_threshold 必须是有限数字")
        if card_dsr_threshold < spec.deflated_sharpe:
            raise ValueError(
                f"假说卡 deflated_sharpe 门槛 ({card_dsr_threshold:g}) "
                f"不能低于规程下限 ({spec.deflated_sharpe:g})"
            )

    if card_pbo_threshold is not None:
        if (
            isinstance(card_pbo_threshold, bool)
            or not math.isfinite(card_pbo_threshold)
            or not (0.0 <= card_pbo_threshold <= 1.0)
        ):
            raise ValueError("card_pbo_threshold 必须是 [0, 1] 之间的有限数字")
        if card_pbo_threshold > spec.pbo_max:
            raise ValueError(
                f"假说卡 pbo 上限 ({card_pbo_threshold:g}) 不能宽松于规程上限 ({spec.pbo_max:g})"
            )

    # Condition C: strong lag-1 autocorrelation disqualifies mechanism exception.
    lag1 = sample_lag1_autocorr(vals)
    mech_applied = False
    mech_denied_reason: str | None = None
    if has_mechanism:
        if lag1 > spec.mechanism_exception_max_lag1_autocorr:
            mech_denied_reason = (
                f"滞后 1 阶自相关 {lag1:.3f} > {spec.mechanism_exception_max_lag1_autocorr:g}"
                f"（条件 C），禁止使用 t ≥ {spec.t_stat_with_mechanism:g} 机制降档，"
                f"强制适用默认 t ≥ {spec.t_stat:g}"
            )
            base_t = spec.t_stat
        else:
            mech_applied = True
            base_t = spec.t_stat_with_mechanism
    else:
        base_t = spec.t_stat

    effective_t = (
        max(base_t, card_t_stat_threshold) if card_t_stat_threshold is not None else base_t
    )
    effective_dsr = (
        max(spec.deflated_sharpe, card_dsr_threshold)
        if card_dsr_threshold is not None
        else spec.deflated_sharpe
    )
    effective_pbo_max = (
        min(spec.pbo_max, card_pbo_threshold) if card_pbo_threshold is not None else spec.pbo_max
    )

    # S7 trial aggregation via calibrated `effective_trials_from_corr`.
    mean_v = sum(vals) / len(vals)
    ss_v = sum((v - mean_v) ** 2 for v in vals)
    candidate_has_variance = max(vals) != min(vals) and ss_v > 1e-24 * len(vals) * max(
        1.0, mean_v * mean_v
    )
    if candidate_has_variance:
        corr = calibration.correlation_matrix([vals, *peer_return_series])
        n_eff_mc = calibration.effective_trials_from_corr(
            corr, mc_draws=spec.mc_draws, confidence_z=spec.confidence_z, seed=mc_seed
        ).conservative_trials
        n_missing_eff = missing_series_trials
    else:
        # Degenerate zero-variance candidate cannot enter a correlation matrix; count peers
        # if any, count degenerate candidate independently, and let statistical gates fail it.
        if peer_return_series:
            peer_corr = calibration.correlation_matrix(peer_return_series)
            n_eff_mc = calibration.effective_trials_from_corr(
                peer_corr, mc_draws=spec.mc_draws, confidence_z=spec.confidence_z, seed=mc_seed
            ).conservative_trials
        else:
            n_eff_mc = 0
        n_missing_eff = missing_series_trials + 1

    total_trials = inherited_trials + n_eff_mc + n_missing_eff

    ev = calibration.evaluate_return_series(
        vals,
        periods_per_year=periods_per_year,
        trials=max(1, total_trials),
        drop_best_periods=spec.drop_best_periods,
    )

    failed_gates: list[str] = []
    reasons: list[str] = []

    if ev.t_stat_hac < effective_t:
        failed_gates.append("t_stat_hac")
        reasons.append(f"t_hac = {ev.t_stat_hac:.3f} < {effective_t:g}")
    if ev.dsr_hac < effective_dsr:
        failed_gates.append("dsr_hac")
        reasons.append(
            f"dsr_hac = {ev.dsr_hac:.4f} < {effective_dsr:g}（N_total = {total_trials}）"
        )
    if not ev.drop_best_positive:
        failed_gates.append("drop_best_periods")
        reasons.append(f"去掉收益最好的 {spec.drop_best_periods} 期后累计收益不为正")
    if ev.positive_quarters < spec.min_positive_quarters:
        failed_gates.append("min_positive_quarters")
        reasons.append(f"正收益子时期 {ev.positive_quarters}/4 < {spec.min_positive_quarters}/4")

    if double_cost_returns is not None:
        if len(double_cost_returns) != len(vals):
            raise ValueError(
                f"double_cost_returns 长度 ({len(double_cost_returns)}) "
                f"与 returns ({len(vals)}) 不一致"
            )
        if any(isinstance(v, bool) for v in double_cost_returns):
            raise ValueError("double_cost_returns 不能包含布尔值")
        dc_vals = [float(v) for v in double_cost_returns]
        if not all(math.isfinite(v) for v in dc_vals):
            raise ValueError("double_cost_returns 包含非有限数值")
        if sum(dc_vals) <= 0.0:
            failed_gates.append("cost_multiplier")
            reasons.append(f"{spec.cost_multiplier:g} 倍成本后累计净收益不为正")

    if pbo is not None:
        if isinstance(pbo, bool) or not math.isfinite(pbo) or not (0.0 <= pbo <= 1.0):
            raise ValueError("pbo 必须是 [0, 1] 之间的有限数字")
        if pbo > effective_pbo_max:
            failed_gates.append("pbo")
            reasons.append(f"回测过拟合概率 PBO = {pbo:.3f} > {effective_pbo_max:g}")

    if param_perturbation_sign_preserved is not None:
        if type(param_perturbation_sign_preserved) is not bool:
            raise ValueError("param_perturbation_sign_preserved 必须是布尔值")
        if not param_perturbation_sign_preserved:
            failed_gates.append("param_perturbation")
            reasons.append(f"参数上下扰动 {spec.param_perturbation:.0%} 后结论符号翻转")

    passed = not failed_gates
    return ProtocolVerdict(
        passed=passed,
        verdict="通过" if passed else "不通过",
        failed_gates=tuple(failed_gates),
        reasons=tuple(reasons),
        evaluation=ev,
        lag1_autocorr=lag1,
        effective_trials_total=total_trials,
        effective_trials_mc=n_eff_mc,
        inherited_trials=inherited_trials,
        missing_series_trials=n_missing_eff,
        effective_t_threshold=effective_t,
        effective_dsr_threshold=effective_dsr,
        mechanism_exception_applied=mech_applied,
        mechanism_exception_denied_reason=mech_denied_reason,
        protocol_sha256=spec.protocol_sha256,
        mc_draws=spec.mc_draws,
    )
