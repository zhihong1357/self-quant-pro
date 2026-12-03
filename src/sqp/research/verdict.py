"""Single production protocol adjudication entrypoint (G4 PR #1, Decisions 0038 & 0039).

Every threshold, effective-trials setting, strong-autocorrelation boundary (lag-1 AND
Bartlett LRR), sample-window bound, and return-basis whitelist is loaded exclusively from
the frozen `config/protocol.toml` on disk — zero hardcoded gate constants and zero
caller-injected `ProtocolSpec` objects exist in production verdict logic.

Registry inputs (hypothesis card, universe card, inherited trials, and trials ledger) are
read directly from the repository and cross-checked:
- Inherited trial counts come strictly from `registry/inherited/trials.json` by domain;
- `mechanism_exception` and stricter card thresholds come strictly from the registered
  hypothesis card `registry/hypotheses/H-NNNN.toml` (never ad-hoc at evaluation time);
- `1 + len(peer_return_series) + missing_series_trials` MUST equal the verified count of
  same-universe, same-segment trials in `registry/ledger/trials.jsonl`;
- Stress-cost returns, parameter-perturbation sign preservation, and PBO (whenever peer
  or missing trials exist in the segment) are mandatory;
- `mc_seed` is deterministically derived solely from `protocol_sha256` (no caller seed shopping);
- `segment == "forward"` fails closed until Decision 0030 planned length & once-only lock land.

Gate D (Decision 0041, owner-approved Option A): the HAC t-statistic and HAC DSR use the
effective long-run variance ratio `max(LRR_Bartlett, LRR_EWC(nu))` with the Lazarus-Lewis-
Stock-Watson (2018) equal-weighted cosine estimator (`nu` from config), and the mechanism
tier is additionally denied whenever `LRR_EWC(nu) > mechanism_exception_max_ewc_lrr`.

Internal calculations directly reuse the G3-calibrated primitives:
- `sqp.research.engine.long_run_ratio` and `sqp.research.engine.ewc_long_run_ratio`
- `sqp.research.calibration.correlation_matrix`
- `sqp.research.calibration.effective_trials_from_corr` (`mc_draws` & `confidence_z` from config)
- `sqp.research.calibration.evaluate_return_series` (`drop_best_periods` from config)
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import struct
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from sqp import config, ledger
from sqp.research import calibration, engine, trials

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_PROTOCOL_FILE = _REPO_ROOT / config.PROTOCOL_PATH
_GUARDED_SEGMENTS = frozenset({"confirmation", "vault", "forward"})
_VALID_HYPOTHESIS_STATUSES = frozenset(
    {"draft", "registered", "confirmed", "inconclusive", "rejected", "retired"}
)
_PRODUCTION_ACTION_EVENTS = frozenset({"schedule", "workflow_dispatch"})
_MAX_CACHE_ENTRIES = 128

_PROTOCOL_CACHE: dict[tuple[Path, str], ProtocolSpec] = {}
_TOML_CACHE: dict[tuple[Path, str], dict] = {}
_JSON_CACHE: dict[tuple[Path, str], dict] = {}
_LEDGER_CACHE: dict[tuple[Path, str], tuple[trials.Trial, ...]] = {}


@dataclass(frozen=True)
class ProtocolSpec:
    """Frozen protocol parameters loaded strictly from `config/protocol.toml`."""

    statistic_basis: str
    t_stat: float
    t_stat_with_mechanism: float
    mechanism_exception_max_lag1_autocorr: float
    mechanism_exception_max_long_run_ratio: float
    mechanism_exception_lrr_bartlett_lags: int
    ewc_long_run_variance_nu: int
    mechanism_exception_max_ewc_lrr: float
    deflated_sharpe: float
    pbo_max: float
    cost_multiplier: float
    drop_best_periods: int
    param_perturbation: float
    min_positive_quarters: int
    nominal_fwer_cap: float
    min_evaluation_periods: int
    max_calendar_gap_days_floor: int
    max_calendar_gap_period_multiplier: float
    max_segment_boundary_slack_days_floor: int
    max_segment_boundary_slack_period_multiplier: float
    allowed_return_bases: tuple[str, ...]
    segments: tuple[str, ...]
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


def _require_str_list(section: dict, key: str, section_name: str) -> tuple[str, ...]:
    val = section.get(key)
    if not isinstance(val, list) or not val:
        raise ValueError(f"config/protocol.toml [{section_name}].{key} 缺失或不是非空字符串列表")
    out: list[str] = []
    for item in val:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"config/protocol.toml [{section_name}].{key} 包含非法字符串项")
        stripped = item.strip()
        if stripped not in out:
            out.append(stripped)
    return tuple(out)


def _read_bytes_and_sha256(path: Path, label: str) -> tuple[Path, bytes, str]:
    resolved = path.resolve()
    try:
        raw = resolved.read_bytes()
    except OSError as exc:
        raise ValueError(f"无法读取 {label}（{resolved}）：{exc}") from exc
    return resolved, raw, hashlib.sha256(raw).hexdigest()


def _load_toml_cached(path: Path, label: str) -> tuple[dict, str]:
    resolved, raw, digest = _read_bytes_and_sha256(path, label)
    key = (resolved, digest)
    if key in _TOML_CACHE:
        return _TOML_CACHE[key], digest
    try:
        parsed = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"{label} TOML 解析失败：{exc}") from exc
    if len(_TOML_CACHE) >= _MAX_CACHE_ENTRIES:
        _TOML_CACHE.clear()
    _TOML_CACHE[key] = parsed
    return parsed, digest


def _load_json_cached(path: Path, label: str) -> tuple[dict, str]:
    resolved, raw, digest = _read_bytes_and_sha256(path, label)
    key = (resolved, digest)
    if key in _JSON_CACHE:
        return _JSON_CACHE[key], digest
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label} JSON 解析失败：{exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"{label} 顶层必须是 JSON 对象")
    if len(_JSON_CACHE) >= _MAX_CACHE_ENTRIES:
        _JSON_CACHE.clear()
    _JSON_CACHE[key] = parsed
    return parsed, digest


def _load_trials_ledger_cached(path: Path) -> tuple[tuple[trials.Trial, ...], str]:
    resolved, raw, digest = _read_bytes_and_sha256(path, trials.TRIALS)
    key = (resolved, digest)
    if key in _LEDGER_CACHE:
        return _LEDGER_CACHE[key], digest
    text = raw.decode("utf-8")
    if broken := ledger.verify(text):
        raise ValueError("试验账本哈希链损坏：" + "；".join(broken))
    parsed = tuple(trials.parse(text))
    if len(_LEDGER_CACHE) >= _MAX_CACHE_ENTRIES:
        _LEDGER_CACHE.clear()
    _LEDGER_CACHE[key] = parsed
    return parsed, digest


def load_protocol_spec(path: Path | None = None) -> ProtocolSpec:
    """Load and validate all production adjudication parameters from `config/protocol.toml`.

    Always reads raw file bytes from disk and computes SHA-256 freshly; caching is keyed
    strictly by `(resolved_path, raw_sha256)` so edits are reflected immediately and hashes
    can never be forged.
    """
    target = path if path is not None else _DEFAULT_PROTOCOL_FILE
    resolved, raw_bytes, raw_sha256 = _read_bytes_and_sha256(target, config.PROTOCOL_PATH)
    cache_key = (resolved, raw_sha256)
    if cache_key in _PROTOCOL_CACHE:
        return _PROTOCOL_CACHE[cache_key]

    proto = config.load_protocol(raw_bytes.decode("utf-8"))

    th = proto.get("thresholds")
    eff = proto.get("effective_trials")
    segs = proto.get("segments")
    if not isinstance(th, dict) or not isinstance(eff, dict) or not isinstance(segs, dict):
        raise ValueError("config/protocol.toml 缺少 [thresholds]、[effective_trials] 或 [segments]")

    statistic_basis = _require_str(th, "statistic_basis", "thresholds")
    if statistic_basis != "bartlett_ewc_floor_hac":
        raise ValueError(
            f"规程要求 statistic_basis 必须为 'bartlett_ewc_floor_hac'（决策 0041 门禁 D），"
            f"实际为 {statistic_basis!r}"
        )

    t_stat = _require_number(th, "t_stat", "thresholds")
    t_stat_with_mechanism = _require_number(th, "t_stat_with_mechanism", "thresholds")
    max_lag1 = _require_number(th, "mechanism_exception_max_lag1_autocorr", "thresholds")
    max_lrr = _require_number(th, "mechanism_exception_max_long_run_ratio", "thresholds")
    lrr_lags = _require_int(th, "mechanism_exception_lrr_bartlett_lags", "thresholds")
    ewc_nu = _require_int(th, "ewc_long_run_variance_nu", "thresholds")
    max_ewc_lrr = _require_number(th, "mechanism_exception_max_ewc_lrr", "thresholds")
    deflated_sharpe = _require_number(th, "deflated_sharpe", "thresholds")
    pbo_max = _require_number(th, "pbo", "thresholds")
    cost_multiplier = _require_number(th, "cost_multiplier", "thresholds")
    drop_best_periods = _require_int(th, "drop_best_periods", "thresholds")
    param_perturbation = _require_number(th, "param_perturbation", "thresholds")
    min_positive_quarters = _require_int(th, "min_positive_quarters", "thresholds")
    nominal_fwer_cap = _require_number(th, "nominal_fwer_cap", "thresholds")
    min_eval_periods = _require_int(th, "min_evaluation_periods", "thresholds")
    max_gap_floor = _require_int(th, "max_calendar_gap_days_floor", "thresholds")
    max_gap_mult = _require_number(th, "max_calendar_gap_period_multiplier", "thresholds")
    max_slack_floor = _require_int(th, "max_segment_boundary_slack_days_floor", "thresholds")
    max_slack_mult = _require_number(
        th, "max_segment_boundary_slack_period_multiplier", "thresholds"
    )
    allowed_return_bases = _require_str_list(th, "allowed_return_bases", "thresholds")
    segment_names = _require_str_list(segs, "names", "segments")

    if t_stat <= 0.0 or t_stat_with_mechanism <= 0.0 or t_stat_with_mechanism > t_stat:
        raise ValueError("config/protocol.toml 必须满足 0 < t_stat_with_mechanism <= t_stat")
    if not (0.0 <= max_lag1 < 1.0):
        raise ValueError("mechanism_exception_max_lag1_autocorr 必须在 [0, 1) 之间")
    if max_lrr <= 1.0:
        raise ValueError("mechanism_exception_max_long_run_ratio 必须严格大于 1.0")
    if lrr_lags < 2:
        raise ValueError("mechanism_exception_lrr_bartlett_lags 至少为 2")
    if ewc_nu < 4:
        raise ValueError("ewc_long_run_variance_nu 至少为 4")
    if max_ewc_lrr <= 1.0:
        raise ValueError("mechanism_exception_max_ewc_lrr 必须严格大于 1.0")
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
    if min_eval_periods < 4:
        raise ValueError("min_evaluation_periods 至少为 4")
    if max_gap_floor < 1:
        raise ValueError("max_calendar_gap_days_floor 至少为 1")
    if max_gap_mult < 1.0:
        raise ValueError("max_calendar_gap_period_multiplier 必须不少于 1.0")
    if max_slack_floor < 0:
        raise ValueError("max_segment_boundary_slack_days_floor 不能为负数")
    if max_slack_mult < 0.0:
        raise ValueError("max_segment_boundary_slack_period_multiplier 不能为负数")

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

    spec = ProtocolSpec(
        statistic_basis=statistic_basis,
        t_stat=t_stat,
        t_stat_with_mechanism=t_stat_with_mechanism,
        mechanism_exception_max_lag1_autocorr=max_lag1,
        mechanism_exception_max_long_run_ratio=max_lrr,
        mechanism_exception_lrr_bartlett_lags=lrr_lags,
        ewc_long_run_variance_nu=ewc_nu,
        mechanism_exception_max_ewc_lrr=max_ewc_lrr,
        deflated_sharpe=deflated_sharpe,
        pbo_max=pbo_max,
        cost_multiplier=cost_multiplier,
        drop_best_periods=drop_best_periods,
        param_perturbation=param_perturbation,
        min_positive_quarters=min_positive_quarters,
        nominal_fwer_cap=nominal_fwer_cap,
        min_evaluation_periods=min_eval_periods,
        max_calendar_gap_days_floor=max_gap_floor,
        max_calendar_gap_period_multiplier=max_gap_mult,
        max_segment_boundary_slack_days_floor=max_slack_floor,
        max_segment_boundary_slack_period_multiplier=max_slack_mult,
        allowed_return_bases=allowed_return_bases,
        segments=segment_names,
        effective_trials_method=method,
        mc_draws=mc_draws,
        confidence_z=confidence_z,
        aggregation_scope=_require_str(eff, "aggregation_scope", "effective_trials"),
        inherited_trials_counting=_require_str(
            eff, "inherited_trials_counting", "effective_trials"
        ),
        missing_series_counting=_require_str(eff, "missing_series_counting", "effective_trials"),
        protocol_sha256=raw_sha256,
    )
    if len(_PROTOCOL_CACHE) >= _MAX_CACHE_ENTRIES:
        _PROTOCOL_CACHE.clear()
    _PROTOCOL_CACHE[cache_key] = spec
    return spec


def _validate_float_series(values: Sequence[float], label: str) -> list[float]:
    if any(isinstance(v, bool) for v in values):
        raise ValueError(f"{label}不能包含布尔值")
    vals = [float(v) for v in values]
    if not all(math.isfinite(v) for v in vals):
        raise ValueError(f"{label}包含非有限数值")
    return vals


def _has_positive_variance(vals: Sequence[float]) -> bool:
    n = len(vals)
    if n < 2 or max(vals) == min(vals):
        return False
    mean_v = sum(vals) / n
    ss_v = sum((v - mean_v) ** 2 for v in vals)
    return ss_v > 1e-24 * n * max(1.0, mean_v * mean_v)


def _canonical_series_sha256(vals: Sequence[float]) -> str:
    """SHA-256 of canonical little-endian IEEE-754 float64 bytes (normalizing -0.0 -> 0.0)."""
    norm = [0.0 if v == 0.0 else v for v in vals]
    packed = struct.pack(f"<{len(norm)}d", *norm)
    return hashlib.sha256(packed).hexdigest()


def _derive_mc_seed(protocol_sha256: str) -> int:
    """Deterministically derive MC seed solely from `protocol_sha256` (Model B C-1)."""
    digest = hashlib.sha256(protocol_sha256.encode("ascii")).digest()
    return int.from_bytes(digest[:8], "big")


def _normalize_dates(raw_dates: Sequence[date | datetime], expected_len: int) -> list[date]:
    if len(raw_dates) != expected_len:
        raise ValueError(f"return_dates 长度 ({len(raw_dates)}) 与 returns ({expected_len}) 不一致")
    out: list[date] = []
    for idx, item in enumerate(raw_dates):
        if isinstance(item, datetime):
            if item.tzinfo is None or item.utcoffset() is None:
                raise ValueError(f"return_dates[{idx}] 的 datetime 必须带有时区信息（UTC）")
            out.append(item.astimezone(UTC).date())
        elif type(item) is date:
            out.append(item)
        else:
            raise ValueError(f"return_dates[{idx}] 必须是 date 或带时区的 datetime")
    for idx in range(1, len(out)):
        if out[idx] <= out[idx - 1]:
            raise ValueError(
                f"return_dates 必须严格递增：第 {idx - 1} 项 {out[idx - 1]} "
                f">= 第 {idx} 项 {out[idx]}"
            )
    return out


def _validate_window_coverage(
    dates: Sequence[date],
    *,
    universe_card: dict,
    segment: str,
    periods_per_year: float,
    spec: ProtocolSpec,
    registered_at: date | None,
    family_burned: bool,
) -> None:
    segments = universe_card.get("segments")
    if not isinstance(segments, dict) or not isinstance(segments.get(segment), dict):
        raise ValueError(f"研究宇宙缺少分段定义 segments.{segment}")
    seg_def = segments[segment]
    seg_start = seg_def.get("start")
    if type(seg_start) is not date:
        raise ValueError(f"研究宇宙 segments.{segment}.start 必须是日期")

    step_days = 365.25 / periods_per_year
    max_gap_days = max(
        float(spec.max_calendar_gap_days_floor),
        spec.max_calendar_gap_period_multiplier * step_days,
    )
    max_slack_days = max(
        float(spec.max_segment_boundary_slack_days_floor),
        spec.max_segment_boundary_slack_period_multiplier * step_days,
    )

    for idx in range(1, len(dates)):
        gap = (dates[idx] - dates[idx - 1]).days
        if gap > max_gap_days:
            raise ValueError(
                f"收益序列在 {dates[idx - 1]} 至 {dates[idx]} 间缺口达 {gap} 天，"
                f"超过规程上限 {max_gap_days:.1f} 天"
            )

    if "end" in seg_def:
        seg_end = seg_def.get("end")
        if type(seg_end) is not date or seg_end < seg_start:
            raise ValueError(f"研究宇宙 segments.{segment}.end 非法")
        if dates[0] < seg_start or dates[-1] > seg_end:
            raise ValueError(
                f"收益日期范围 [{dates[0]}, {dates[-1]}] 越出了 {segment} 分段边界 "
                f"[{seg_start}, {seg_end}]"
            )
        start_slack = (dates[0] - seg_start).days
        end_slack = (seg_end - dates[-1]).days
        if start_slack > max_slack_days or end_slack > max_slack_days:
            raise ValueError(
                f"收益日期范围 [{dates[0]}, {dates[-1]}] 未完整覆盖 {segment} 分段 "
                f"[{seg_start}, {seg_end}]（首尾缺口 {start_slack}/{end_slack} 天 > "
                f"允许上限 {max_slack_days:.1f} 天）"
            )
    else:
        effective_start = seg_start
        if registered_at is not None:
            effective_start = max(effective_start, registered_at)
        if family_burned:
            exposure = universe_card.get("exposure") or {}
            burned_through = exposure.get("burned_through")
            if type(burned_through) is not date:
                raise ValueError("已烧毁假说族所在宇宙缺少合法的 exposure.burned_through")
            effective_start = max(effective_start, burned_through + timedelta(days=1))
        if dates[0] < effective_start:
            raise ValueError(f"前向收益起始日 {dates[0]} 早于允许的前向起点 {effective_start}")


def _load_inherited_trials(root: Path, domain: str) -> int:
    data, _ = _load_json_cached(root / trials.INHERITED, trials.INHERITED)
    summary = data.get("summary")
    if not isinstance(summary, dict) or not isinstance(summary.get("counted_by_domain"), dict):
        raise ValueError(f"{trials.INHERITED} 缺少 summary.counted_by_domain")
    by_domain = summary["counted_by_domain"]
    for key, val in by_domain.items():
        if not isinstance(key, str) or isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise ValueError(f"{trials.INHERITED} 的 counted_by_domain[{key!r}] 不是非负整数")
    return int(by_domain.get(domain, 0))


def _load_card_thresholds(
    card: dict,
    *,
    segment: str,
    spec: ProtocolSpec,
) -> tuple[str | None, float, float, float, float, date | None]:
    """Extract and validate registration & thresholds strictly from the hypothesis card."""
    status = card.get("status")
    if status not in _VALID_HYPOTHESIS_STATUSES:
        raise ValueError(f"假说卡 status 非法：{status!r}")
    registration = card.get("registration")
    card_thresholds = card.get("thresholds")

    if segment in _GUARDED_SEGMENTS:
        if status not in trials.READABLE_STATUSES:
            raise ValueError(
                f"{segment} 分段裁决要求假说状态为 registered 或 confirmed，当前为 {status!r}"
            )
        if not isinstance(registration, dict) or not isinstance(card_thresholds, dict):
            raise ValueError("受保护分段裁决要求假说卡包含 [registration] 和 [thresholds]")
        planned = registration.get("segments")
        if not isinstance(planned, list) or segment not in planned:
            raise ValueError(f"假说卡注册时未计划使用 {segment} 分段")
        reg_at = registration.get("registered_at")
        if type(reg_at) is not date:
            raise ValueError("假说卡 registration.registered_at 必须是日期")
    else:
        reg_at = (
            registration.get("registered_at")
            if isinstance(registration, dict) and type(registration.get("registered_at")) is date
            else None
        )

    if status == "draft":
        mech_exc: str | None = None
    elif isinstance(registration, dict):
        raw_exc = registration.get("mechanism_exception")
        mech_exc = raw_exc.strip() if isinstance(raw_exc, str) and raw_exc.strip() else None
    else:
        mech_exc = None

    if card_thresholds is None:
        if status != "draft":
            raise ValueError("非草稿假说卡必须包含 [thresholds]")
        return (
            None,
            spec.t_stat,
            spec.deflated_sharpe,
            spec.pbo_max,
            spec.cost_multiplier,
            reg_at,
        )

    if not isinstance(card_thresholds, dict):
        raise ValueError("假说卡 [thresholds] 格式非法")

    def _card_num(key: str) -> float:
        val = card_thresholds.get(key)
        if (
            isinstance(val, bool)
            or not isinstance(val, (int, float))
            or not math.isfinite(float(val))
        ):
            raise ValueError(f"假说卡 thresholds.{key} 缺失或不是有限数字")
        return float(val)

    card_t = _card_num("t_stat")
    card_dsr = _card_num("deflated_sharpe")
    card_pbo = _card_num("pbo")
    card_cost_mult = _card_num("cost_multiplier")

    min_allowed_t = spec.t_stat_with_mechanism if mech_exc is not None else spec.t_stat
    if card_t < min_allowed_t:
        raise ValueError(f"假说卡 t_stat 门槛 ({card_t:g}) 不能低于规程下限 ({min_allowed_t:g})")
    if card_dsr < spec.deflated_sharpe:
        raise ValueError(
            f"假说卡 deflated_sharpe 门槛 ({card_dsr:g}) "
            f"不能低于规程下限 ({spec.deflated_sharpe:g})"
        )
    if not (0.0 <= card_pbo <= 1.0) or card_pbo > spec.pbo_max:
        raise ValueError(f"假说卡 pbo 上限 ({card_pbo:g}) 非法或宽松于规程上限 ({spec.pbo_max:g})")
    if card_cost_mult < spec.cost_multiplier:
        raise ValueError(
            f"假说卡 cost_multiplier ({card_cost_mult:g}) "
            f"不能低于规程下限 ({spec.cost_multiplier:g})"
        )

    return mech_exc, card_t, card_dsr, card_pbo, card_cost_mult, reg_at


def _reconcile_ledger_trials(
    root: Path,
    *,
    hypothesis_id: str,
    universe: str,
    segment: str,
) -> int:
    """Verify `trials.jsonl` chain, confirm card exists, and sum same-universe/segment trials."""
    parsed_trials, _ = _load_trials_ledger_cached(root / trials.TRIALS)
    has_this_hypothesis = False
    total = 0
    hyp_universe_cache: dict[str, str] = {}

    for item in parsed_trials:
        if item.segment != segment:
            continue
        hyp = item.hypothesis
        if hyp not in hyp_universe_cache:
            hcard, _ = _load_toml_cached(
                root / f"registry/hypotheses/{hyp}.toml", f"registry/hypotheses/{hyp}.toml"
            )
            u_val = hcard.get("universe")
            if not isinstance(u_val, str) or not u_val.strip():
                raise ValueError(f"试验 {item.id} 对应的假说卡 {hyp} 缺少 universe")
            hyp_universe_cache[hyp] = u_val.strip()
        if hyp_universe_cache[hyp] != universe:
            continue
        if hyp == hypothesis_id:
            has_this_hypothesis = True
        tests_val = item.record.get("tests", 1)
        if isinstance(tests_val, bool) or not isinstance(tests_val, int) or tests_val < 1:
            raise ValueError(f"试验 {item.id} 的 tests 字段非法：{tests_val!r}")
        total += tests_val

    if not has_this_hypothesis:
        raise ValueError(
            f"试验账本 {trials.TRIALS} 中不存在 ({hypothesis_id}, {segment}) 的已登记试验卡"
        )
    return total


def sample_lag1_autocorr(values: Sequence[float]) -> float:
    """Compute sample lag-1 autocorrelation used by Decision 0038 Condition C."""
    n = len(values)
    if n < 4:
        raise ValueError("至少需要 4 期收益才能估计滞后 1 阶自相关")
    vals = _validate_float_series(values, "收益序列")
    if not _has_positive_variance(vals):
        return 0.0
    mean = sum(vals) / n
    centred = [v - mean for v in vals]
    denom = sum(c * c for c in centred)
    num = sum(centred[i] * centred[i - 1] for i in range(1, n))
    return max(-1.0, min(1.0, num / denom))


@dataclass(frozen=True)
class ProtocolVerdict:
    """Auditable deterministic verdict produced by `adjudicate_protocol`."""

    passed: bool
    verdict: str  # "通过" | "不通过" (aligned with sqp.research.studies.VERDICTS)
    hypothesis_id: str
    universe: str
    segment: str
    return_basis: str
    risk_free_series_id: str | None
    sample_start_date: str
    sample_end_date: str
    sample_periods: int
    failed_gates: tuple[str, ...]
    reasons: tuple[str, ...]
    evaluation: calibration.SeriesEvaluation
    lag1_autocorr: float
    long_run_ratio_check: float
    long_run_ratio_check_lags: int
    ewc_long_run_ratio: float
    ewc_long_run_variance_nu: int
    effective_trials_total: int
    effective_trials_mc: int
    inherited_trials: int
    missing_series_trials: int
    degenerate_peer_trials: int
    ledger_segment_trials: int
    effective_t_threshold: float
    effective_dsr_threshold: float
    effective_pbo_threshold: float
    effective_cost_multiplier: float
    mechanism_exception_applied: bool
    mechanism_exception_denied_reason: str | None
    returns_sha256: str
    derived_mc_seed: int
    protocol_sha256: str
    mc_draws: int
    uses_official_repo_protocol: bool
    uses_official_repo_registry: bool

    def to_dict(self) -> dict[str, object]:
        """JSON-serializable summary for private bucket trial results (never public logs)."""
        return {
            "passed": self.passed,
            "verdict": self.verdict,
            "hypothesis_id": self.hypothesis_id,
            "universe": self.universe,
            "segment": self.segment,
            "return_basis": self.return_basis,
            "risk_free_series_id": self.risk_free_series_id,
            "sample_start_date": self.sample_start_date,
            "sample_end_date": self.sample_end_date,
            "sample_periods": self.sample_periods,
            "failed_gates": list(self.failed_gates),
            "reasons": list(self.reasons),
            "sharpe_annual": round(self.evaluation.sharpe_annual, 6),
            "t_stat": round(self.evaluation.t_stat, 6),
            "t_stat_hac": round(self.evaluation.t_stat_hac, 6),
            "autocorrelation_factor": round(self.evaluation.autocorrelation_factor, 6),
            "bartlett_long_run_ratio": round(self.evaluation.bartlett_long_run_ratio, 6),
            "ewc_long_run_ratio": round(self.ewc_long_run_ratio, 6),
            "ewc_long_run_variance_nu": self.ewc_long_run_variance_nu,
            "lag1_autocorr": round(self.lag1_autocorr, 6),
            "long_run_ratio_check": round(self.long_run_ratio_check, 6),
            "long_run_ratio_check_lags": self.long_run_ratio_check_lags,
            "dsr_raw": round(self.evaluation.dsr_raw, 6),
            "dsr_hac": round(self.evaluation.dsr_hac, 6),
            "drop_best_positive": self.evaluation.drop_best_positive,
            "positive_quarters": self.evaluation.positive_quarters,
            "effective_trials_total": self.effective_trials_total,
            "effective_trials_mc": self.effective_trials_mc,
            "inherited_trials": self.inherited_trials,
            "missing_series_trials": self.missing_series_trials,
            "degenerate_peer_trials": self.degenerate_peer_trials,
            "ledger_segment_trials": self.ledger_segment_trials,
            "effective_t_threshold": self.effective_t_threshold,
            "effective_dsr_threshold": self.effective_dsr_threshold,
            "effective_pbo_threshold": self.effective_pbo_threshold,
            "effective_cost_multiplier": self.effective_cost_multiplier,
            "mechanism_exception_applied": self.mechanism_exception_applied,
            "mechanism_exception_denied_reason": self.mechanism_exception_denied_reason,
            "returns_sha256": self.returns_sha256,
            "derived_mc_seed": self.derived_mc_seed,
            "protocol_sha256": self.protocol_sha256,
            "mc_draws": self.mc_draws,
            "uses_official_repo_protocol": self.uses_official_repo_protocol,
            "uses_official_repo_registry": self.uses_official_repo_registry,
        }


def adjudicate_protocol(
    returns: Sequence[float],
    *,
    return_dates: Sequence[date | datetime],
    hypothesis_id: str,
    segment: str,
    periods_per_year: float,
    return_basis: str,
    peer_return_series: Sequence[Sequence[float]],
    missing_series_trials: int,
    stressed_cost_returns: Sequence[float],
    stressed_cost_multiplier: float,
    param_perturbation_sign_preserved: bool,
    pbo: float | None = None,
    risk_free_series_id: str | None = None,
    protocol_path: Path | None = None,
    repo_root: Path | None = None,
) -> ProtocolVerdict:
    """Single production adjudication function governed strictly by `config/protocol.toml`.

    Enforces Decisions 0038 (Conditions A & C), 0039 and 0041 (Gate D):
    - Always reads and hashes `config/protocol.toml` directly from disk (no `ProtocolSpec`
      injection); blocks custom `protocol_path` / `repo_root` in production Actions events;
    - Loads `mechanism_exception` and card thresholds strictly from the registered hypothesis
      card, `inherited_trials` strictly from `registry/inherited/trials.json` by domain, and
      reconciles `1 + len(peer_return_series) + missing_series_trials` against the verified
      `registry/ledger/trials.jsonl`;
    - Enforces sample window length, monotonic dates, segment boundary coverage, max gap,
      and allowed excess/self-financing return basis;
    - HAC t and HAC DSR use `max(LRR_Bartlett, LRR_EWC(nu))` (Gate D low-frequency floor);
    - Denies `t_stat_with_mechanism` whenever lag-1 autocorrelation > 0.30 OR Bartlett
      `LRR(20) > 2.0` OR `LRR_EWC(nu) > mechanism_exception_max_ewc_lrr`;
    - Deterministically derives MC seed solely from `protocol_sha256`, sorts valid
      peers by hash, and counts degenerate zero-variance peers as independent missing trials;
    - Rejects `segment == "forward"` until Decision 0030 forward rules land (M2);
    - Requires stress-cost returns (`>= effective_cost_multiplier`), parameter perturbation
      sign preservation, and PBO whenever multiple trials exist in the segment.
    """
    if (
        os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ.get("GITHUB_EVENT_NAME") in _PRODUCTION_ACTION_EVENTS
        and (protocol_path is not None or repo_root is not None)
    ):
        raise ValueError("生产环境不允许覆盖 protocol_path 或 repo_root")

    root = (repo_root if repo_root is not None else _REPO_ROOT).resolve()
    proto_file = (
        protocol_path if protocol_path is not None else (root / config.PROTOCOL_PATH)
    ).resolve()
    spec = load_protocol_spec(proto_file)
    uses_official_protocol = proto_file == _DEFAULT_PROTOCOL_FILE.resolve()
    uses_official_registry = root == _REPO_ROOT.resolve()

    if not isinstance(hypothesis_id, str) or not trials.HYPOTHESIS.match(hypothesis_id):
        raise ValueError(f"hypothesis_id 必须形如 H-0001，实际为 {hypothesis_id!r}")
    if not isinstance(segment, str) or segment not in spec.segments:
        raise ValueError(f"segment 必须是 {'/'.join(spec.segments)} 之一，实际为 {segment!r}")
    if segment == "forward":
        raise ValueError(
            "前向裁决规则尚未由决策定义（须待决策 0030 冻结计划最短前向长度与单次裁决锁后再启用）"
        )
    if (
        isinstance(periods_per_year, bool)
        or not isinstance(periods_per_year, (int, float))
        or not math.isfinite(float(periods_per_year))
        or float(periods_per_year) <= 0.0
    ):
        raise ValueError("periods_per_year 必须是有限正数")
    ppy = float(periods_per_year)

    if not isinstance(return_basis, str) or return_basis.strip() not in spec.allowed_return_bases:
        raise ValueError(
            f"return_basis 必须是 {'/'.join(spec.allowed_return_bases)} 之一，"
            f"禁止未扣无风险利率的总收益进入裁决（实际为 {return_basis!r}）"
        )
    basis_clean = return_basis.strip()
    rf_id_clean: str | None
    if risk_free_series_id is None:
        rf_id_clean = None
    elif isinstance(risk_free_series_id, str) and risk_free_series_id.strip():
        rf_id_clean = risk_free_series_id.strip()
    else:
        raise ValueError("risk_free_series_id 如果提供则必须是非空字符串")
    if basis_clean == "excess_over_risk_free" and rf_id_clean is None:
        raise ValueError(
            "超额收益口径（excess_over_risk_free）必须提供所扣冻结无风险利率标识 "
            "risk_free_series_id"
        )

    if (
        isinstance(missing_series_trials, bool)
        or not isinstance(missing_series_trials, int)
        or missing_series_trials < 0
    ):
        raise ValueError("missing_series_trials 必须是非负整数")
    if type(param_perturbation_sign_preserved) is not bool:
        raise ValueError("param_perturbation_sign_preserved 必须是布尔值")
    if (
        isinstance(stressed_cost_multiplier, bool)
        or not isinstance(stressed_cost_multiplier, (int, float))
        or not math.isfinite(float(stressed_cost_multiplier))
    ):
        raise ValueError("stressed_cost_multiplier 必须是有限数字")
    cost_mult_tested = float(stressed_cost_multiplier)

    # Load and validate hypothesis card strictly from registry.
    hcard, _ = _load_toml_cached(
        root / f"registry/hypotheses/{hypothesis_id}.toml",
        f"registry/hypotheses/{hypothesis_id}.toml",
    )
    if hcard.get("id") != hypothesis_id:
        raise ValueError(f"假说卡 id ({hcard.get('id')!r}) 与 {hypothesis_id} 不一致")
    universe = hcard.get("universe")
    family = hcard.get("family")
    if not isinstance(universe, str) or not universe.strip():
        raise ValueError(f"假说卡 {hypothesis_id} 缺少 universe")
    if not isinstance(family, str) or not family.strip():
        raise ValueError(f"假说卡 {hypothesis_id} 缺少 family")
    universe = universe.strip()
    family = family.strip()
    if universe == "synthetic":
        raise ValueError("合成研究宇宙不参与生产规程裁决")

    (
        mech_exc,
        card_t,
        card_dsr,
        card_pbo,
        card_cost_mult,
        registered_at,
    ) = _load_card_thresholds(hcard, segment=segment, spec=spec)

    effective_cost_multiplier = max(spec.cost_multiplier, card_cost_mult)
    if cost_mult_tested < effective_cost_multiplier:
        raise ValueError(
            f"stressed_cost_multiplier ({cost_mult_tested:g}) "
            f"低于规程/假说卡要求的成本加倍倍数 ({effective_cost_multiplier:g})"
        )

    # Load universe card, verify exposure, and load inherited trials by domain.
    ucard, _ = _load_toml_cached(
        root / f"registry/universes/{universe}.toml",
        f"registry/universes/{universe}.toml",
    )
    if ucard.get("id") != universe:
        raise ValueError(f"研究宇宙卡 id ({ucard.get('id')!r}) 与 {universe} 不一致")
    domain = ucard.get("domain")
    if not isinstance(domain, str) or not domain.strip():
        raise ValueError(f"研究宇宙 {universe} 缺少 domain")
    domain = domain.strip()

    exposure = ucard.get("exposure") or {}
    families_burned = exposure.get("families_burned") or []
    vault_burned = exposure.get("vault_burned") or []
    if segment in ("confirmation", "vault") and family in families_burned:
        raise ValueError(
            f"假说族 {family} 已在 {universe} 的 families_burned 中，不能再做 {segment} 裁决"
        )
    if segment == "vault" and family in vault_burned:
        raise ValueError(f"假说族 {family} 已在 {universe} 的 vault_burned 中，不能再做金库裁决")

    inherited_trials = _load_inherited_trials(root, domain)

    # Validate candidate return series, timestamps, and segment window coverage (S3).
    vals = _validate_float_series(returns, "收益序列")
    if len(vals) < spec.min_evaluation_periods:
        raise ValueError(
            f"收益序列长度 ({len(vals)}) 低于规程最短要求 ({spec.min_evaluation_periods} 期)"
        )
    dates = _normalize_dates(return_dates, len(vals))
    _validate_window_coverage(
        dates,
        universe_card=ucard,
        segment=segment,
        periods_per_year=ppy,
        spec=spec,
        registered_at=registered_at,
        family_burned=(family in families_burned or family in vault_burned),
    )

    # Reconcile trial count strictly against `registry/ledger/trials.jsonl` (B2).
    ledger_segment_trials = _reconcile_ledger_trials(
        root, hypothesis_id=hypothesis_id, universe=universe, segment=segment
    )
    provided_segment_trials = 1 + len(peer_return_series) + missing_series_trials
    if provided_segment_trials != ledger_segment_trials:
        raise ValueError(
            f"同宇宙同分段试验计数与账本不一致：1 + 同族序列 ({len(peer_return_series)}) + "
            f"缺失数 ({missing_series_trials}) = {provided_segment_trials}，"
            f"但 {trials.TRIALS} 登记为 {ledger_segment_trials}"
        )

    # Mandatory PBO whenever multiple trials exist in the segment (B2).
    if (len(peer_return_series) > 0 or missing_series_trials > 0) and pbo is None:
        raise ValueError("同宇宙同分段存在其他试验或参数选优时，必须提供回测过拟合概率 pbo")
    if pbo is not None:
        if (
            isinstance(pbo, bool)
            or not isinstance(pbo, (int, float))
            or not math.isfinite(float(pbo))
            or not (0.0 <= float(pbo) <= 1.0)
        ):
            raise ValueError("pbo 必须是 [0, 1] 之间的有限数字")
        pbo_val: float | None = float(pbo)
    else:
        pbo_val = None

    # Validate mandatory stressed-cost returns (B2).
    if len(stressed_cost_returns) != len(vals):
        raise ValueError(
            f"stressed_cost_returns 长度 ({len(stressed_cost_returns)}) "
            f"与 returns ({len(vals)}) 不一致"
        )
    dc_vals = _validate_float_series(stressed_cost_returns, "压力成本收益序列")

    # Validate peer return series and gracefully demote zero-variance peers to missing (S5).
    valid_peers_with_hash: list[tuple[str, list[float]]] = []
    degenerate_peers = 0
    for idx, raw_peer in enumerate(peer_return_series):
        if len(raw_peer) != len(vals):
            raise ValueError(
                f"第 {idx} 条同族序列长度 ({len(raw_peer)}) 与候选序列 ({len(vals)}) 不一致"
            )
        p_vals = _validate_float_series(raw_peer, f"第 {idx} 条同族序列")
        if _has_positive_variance(p_vals):
            valid_peers_with_hash.append((_canonical_series_sha256(p_vals), p_vals))
        else:
            degenerate_peers += 1
    valid_peers_with_hash.sort(key=lambda pair: pair[0])
    valid_peers = [p for _, p in valid_peers_with_hash]

    # Condition C (Decisions 0038 & 0039) + Gate D (Decision 0041): lag-1 > 0.30 OR Bartlett
    # LRR(20) > 2.0 OR LRR_EWC(nu) > 2.0 blocks the mechanism tier.
    candidate_has_variance = _has_positive_variance(vals)
    lag1 = sample_lag1_autocorr(vals)
    lrr_check = (
        engine.long_run_ratio(vals, spec.mechanism_exception_lrr_bartlett_lags)
        if candidate_has_variance
        else 1.0
    )
    ewc_lrr = (
        engine.ewc_long_run_ratio(vals, spec.ewc_long_run_variance_nu)
        if candidate_has_variance
        else 1.0
    )
    has_mechanism = mech_exc is not None
    mech_applied = False
    mech_denied_reason: str | None = None
    if has_mechanism:
        denial_parts: list[str] = []
        if lag1 > spec.mechanism_exception_max_lag1_autocorr:
            denial_parts.append(
                f"滞后 1 阶自相关 {lag1:.3f} > {spec.mechanism_exception_max_lag1_autocorr:g}"
            )
        if lrr_check > spec.mechanism_exception_max_long_run_ratio:
            denial_parts.append(
                f"长期方差比 LRR({spec.mechanism_exception_lrr_bartlett_lags}) = "
                f"{lrr_check:.3f} > {spec.mechanism_exception_max_long_run_ratio:g}"
            )
        if ewc_lrr > spec.mechanism_exception_max_ewc_lrr:
            denial_parts.append(
                f"低频长期方差比 LRR_EWC({spec.ewc_long_run_variance_nu}) = "
                f"{ewc_lrr:.3f} > {spec.mechanism_exception_max_ewc_lrr:g}"
            )
        if denial_parts:
            mech_denied_reason = (
                " 且 ".join(denial_parts) + "（条件 C / 决策 0039 / 决策 0041 门禁 D），"
                f"禁止使用 t ≥ {spec.t_stat_with_mechanism:g} 机制降档，"
                f"强制适用默认 t ≥ {spec.t_stat:g}"
            )
            base_t = spec.t_stat
        else:
            mech_applied = True
            base_t = spec.t_stat_with_mechanism
    else:
        base_t = spec.t_stat

    effective_t = max(base_t, card_t)
    effective_dsr = max(spec.deflated_sharpe, card_dsr)
    effective_pbo_max = min(spec.pbo_max, card_pbo)

    # S1 / C-1 & C1: Canonical returns fingerprint and un-gameable protocol-only MC seed.
    returns_sha256 = _canonical_series_sha256(vals)
    derived_mc_seed = _derive_mc_seed(spec.protocol_sha256)

    # S7 trial aggregation via calibrated `effective_trials_from_corr`.
    corr_inputs = ([vals] if candidate_has_variance else []) + valid_peers
    if corr_inputs:
        corr = calibration.correlation_matrix(corr_inputs)
        n_eff_mc = calibration.effective_trials_from_corr(
            corr,
            mc_draws=spec.mc_draws,
            confidence_z=spec.confidence_z,
            seed=derived_mc_seed,
        ).conservative_trials
    else:
        n_eff_mc = 0
    n_missing_eff = missing_series_trials + degenerate_peers + (0 if candidate_has_variance else 1)
    total_trials = inherited_trials + n_eff_mc + n_missing_eff

    ev = calibration.evaluate_return_series(
        vals,
        periods_per_year=ppy,
        trials=max(1, total_trials),
        drop_best_periods=spec.drop_best_periods,
        ewc_nu=spec.ewc_long_run_variance_nu,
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
    if sum(dc_vals) <= 0.0:
        failed_gates.append("cost_multiplier")
        reasons.append(f"{cost_mult_tested:g} 倍成本后累计净收益不为正")
    if not param_perturbation_sign_preserved:
        failed_gates.append("param_perturbation")
        reasons.append(f"参数上下扰动 {spec.param_perturbation:.0%} 后结论符号翻转")
    if pbo_val is not None and pbo_val > effective_pbo_max:
        failed_gates.append("pbo")
        reasons.append(f"回测过拟合概率 PBO = {pbo_val:.3f} > {effective_pbo_max:g}")

    passed = not failed_gates
    return ProtocolVerdict(
        passed=passed,
        verdict="通过" if passed else "不通过",
        hypothesis_id=hypothesis_id,
        universe=universe,
        segment=segment,
        return_basis=basis_clean,
        risk_free_series_id=rf_id_clean,
        sample_start_date=dates[0].isoformat(),
        sample_end_date=dates[-1].isoformat(),
        sample_periods=len(vals),
        failed_gates=tuple(failed_gates),
        reasons=tuple(reasons),
        evaluation=ev,
        lag1_autocorr=lag1,
        long_run_ratio_check=lrr_check,
        long_run_ratio_check_lags=spec.mechanism_exception_lrr_bartlett_lags,
        ewc_long_run_ratio=ewc_lrr,
        ewc_long_run_variance_nu=spec.ewc_long_run_variance_nu,
        effective_trials_total=total_trials,
        effective_trials_mc=n_eff_mc,
        inherited_trials=inherited_trials,
        missing_series_trials=n_missing_eff,
        degenerate_peer_trials=degenerate_peers,
        ledger_segment_trials=ledger_segment_trials,
        effective_t_threshold=effective_t,
        effective_dsr_threshold=effective_dsr,
        effective_pbo_threshold=effective_pbo_max,
        effective_cost_multiplier=effective_cost_multiplier,
        mechanism_exception_applied=mech_applied,
        mechanism_exception_denied_reason=mech_denied_reason,
        returns_sha256=returns_sha256,
        derived_mc_seed=derived_mc_seed,
        protocol_sha256=spec.protocol_sha256,
        mc_draws=spec.mc_draws,
        uses_official_repo_protocol=uses_official_protocol,
        uses_official_repo_registry=uses_official_registry,
    )
