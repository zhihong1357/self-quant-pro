"""Single production protocol adjudication entrypoint (Decisions 0038, 0039, 0041, 0043).

Every threshold, effective-trials setting, strong-autocorrelation boundary (lag-1, Bartlett
LRR(20), and Gate D EWC(nu) floor), exact trading calendar requirement, and self-financing
net exposure ceiling is loaded exclusively from the frozen `config/protocol.toml` on disk —
zero hardcoded gate constants and zero caller-injected `ProtocolSpec` objects exist in
production verdict logic.

Gate D (Decision 0041, owner-approved Option A):
- Both HAC t-statistic and HAC DSR use `effective_lrr = max(LRR_Bartlett, LRR_EWC(nu))` with
  Lazarus-Lewis-Stock-Watson (2018) equal-weighted cosine estimator (`nu = 12`), and the
  mechanism tier (`t >= 2.85`) is additionally denied whenever `LRR_EWC(12) > 2.0`.

Gate E (Decision 0043):
- E1: Bounded segments MUST match the universe's exact frozen trading calendar (`calendar.py`,
  element-for-element for `daily`, `weekly`, or `monthly` period-end trading dates) — zero
  deleted days, zero interior gaps, zero boundary slack.
- E2: Reconciles candidate and peer return series SHA-256 hashes against `trials.jsonl` AND
  the store ledger (`ledger/trials/<T>.completed.json`) for `(universe, segment)` with exact
  multiset equality — blocks peer duplication, omission, and substitution.
- E3: `excess_over_risk_free` requires the universe card's unique registered `risk_free.series_id`
  plus a 64-hex `rf_inputs_sha256` from the runner's checksum-verified RF Parquet read;
  `self_financing_long_short` requires per-period `net_exposures` with `max(|e|) <= 1%`.
- E5: Records full cryptographic content hashes of every input file and return series (and a
  master `adjudication_inputs_sha256`), without relying on in-process self-reported booleans;
  paired with out-of-process replay verification (`sqp.research.replay`).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import struct
import subprocess
import tomllib
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from sqp import config, ledger
from sqp.research import calendar, calibration, engine, trials
from sqp.storage import Store

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_PROTOCOL_FILE = _REPO_ROOT / config.PROTOCOL_PATH
_GUARDED_SEGMENTS = frozenset({"confirmation", "vault", "forward"})
_VALID_HYPOTHESIS_STATUSES = frozenset(
    {"draft", "registered", "confirmed", "inconclusive", "rejected", "retired"}
)
_PRODUCTION_ACTION_EVENTS = frozenset({"schedule", "workflow_dispatch"})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_MAX_CACHE_ENTRIES = 128

_PROTOCOL_CACHE: dict[tuple[Path, str], ProtocolSpec] = {}
_TOML_CACHE: dict[tuple[Path, str], dict] = {}
_JSON_CACHE: dict[tuple[Path, str], dict] = {}
_LEDGER_CACHE: dict[tuple[Path, str], tuple[trials.Trial, ...]] = {}


def official_repo_root() -> Path:
    """Return the resolved official repository root housing this module."""
    return _REPO_ROOT.resolve()


def completed_key(tid: str) -> str:
    return f"ledger/trials/{tid}.completed.json"


def returns_key(tid: str) -> str:
    return f"derived/trials/{tid}/returns.json"


def verdict_key(tid: str) -> str:
    return f"derived/trials/{tid}/verdict.json"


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
    require_exact_trading_calendar: bool
    max_self_financing_abs_net_exposure: float
    allowed_return_bases: tuple[str, ...]
    segments: tuple[str, ...]
    effective_trials_method: str
    mc_draws: int
    confidence_z: float
    aggregation_scope: str
    inherited_trials_counting: str
    missing_series_counting: str
    protocol_sha256: str
    forward_verdict_closed: bool
    forward_t_stat_single_trial: float
    forward_t_stat_multi_trial_tier1: float
    forward_multi_trial_tier1_max_trials: int
    forward_t_stat_multi_trial_tier2: float
    forward_ewc_short_window_nu: int
    forward_min_daily_periods_nyse: int
    forward_min_daily_periods_crypto: int
    forward_min_weekly_periods: int
    forward_min_monthly_periods: int
    forward_require_prelocked_window: bool
    forward_require_single_shot_lock: bool
    forward_allow_early_graduation: bool
    forward_count_inherited_historical_trials: bool
    forward_precommitted_clocks: tuple[tuple[str, str, date, date], ...]
    paper_u2_min_trading_days: int
    paper_u2_min_rebalance_cycles: int
    paper_u1_min_calendar_days: int
    paper_u1_min_rebalance_cycles: int
    paper_hard_fail_t_hac_zero: float
    paper_warn_t_hac_zero: float
    paper_hard_drawdown_cap_sigma: float
    paper_require_slippage_ci95_within_budget: bool

    def precommitted_clock_map(self) -> dict[str, calendar.PrecommittedClock]:
        return {
            hyp_id: calendar.PrecommittedClock(
                decision_id=dec_id,
                start_date=start_d,
                max_registered_at=max_reg_d,
            )
            for hyp_id, dec_id, start_d, max_reg_d in self.forward_precommitted_clocks
        }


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


def _require_bool(section: dict, key: str, section_name: str) -> bool:
    val = section.get(key)
    if type(val) is not bool:
        raise ValueError(f"config/protocol.toml [{section_name}].{key} 缺失或不是布尔值")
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
    require_exact_cal = _require_bool(th, "require_exact_trading_calendar", "thresholds")
    max_net_exp = _require_number(th, "max_self_financing_abs_net_exposure", "thresholds")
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
    if not require_exact_cal:
        raise ValueError("require_exact_trading_calendar 必须为 true（门禁 E1，决策 0043）")
    if not (0.0 < max_net_exp <= 0.05):
        raise ValueError("max_self_financing_abs_net_exposure 必须在 (0, 0.05] 之间")

    # Reject stale pre-Gate-E gap/slack keys if someone tries to re-introduce them.
    for obsolete in (
        "max_calendar_gap_days_floor",
        "max_calendar_gap_period_multiplier",
        "max_segment_boundary_slack_days_floor",
        "max_segment_boundary_slack_period_multiplier",
    ):
        if obsolete in th:
            raise ValueError(f"临时松弛参数 {obsolete} 已由门禁 E1（决策 0043）废止，禁止保留")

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

    adm = proto.get("admission")
    fwd = proto.get("forward")
    paper = proto.get("paper_trading")
    if not isinstance(adm, dict):
        raise ValueError("config/protocol.toml 缺少 [admission]")
    if not isinstance(fwd, dict):
        raise ValueError("config/protocol.toml 缺少 [forward]（决策 0058）")
    if not isinstance(paper, dict):
        raise ValueError("config/protocol.toml 缺少 [paper_trading]（决策 0058）")

    forward_verdict_closed = _require_bool(
        adm, "forward_verdict_remains_closed_pending_calibration", "admission"
    )
    fwd_t_single = _require_number(fwd, "t_stat_single_trial", "forward")
    fwd_t_tier1 = _require_number(fwd, "t_stat_multi_trial_tier1", "forward")
    fwd_tier1_max = _require_int(fwd, "multi_trial_tier1_max_trials", "forward")
    fwd_t_tier2 = _require_number(fwd, "t_stat_multi_trial_tier2", "forward")
    fwd_ewc_short_nu = _require_int(fwd, "ewc_short_window_nu", "forward")
    fwd_min_nyse = _require_int(fwd, "min_daily_periods_nyse", "forward")
    fwd_min_crypto = _require_int(fwd, "min_daily_periods_crypto", "forward")
    fwd_min_weekly = _require_int(fwd, "min_weekly_periods", "forward")
    fwd_min_monthly = _require_int(fwd, "min_monthly_periods", "forward")
    fwd_req_prelock = _require_bool(fwd, "require_prelocked_window", "forward")
    fwd_req_single_shot = _require_bool(fwd, "require_single_shot_lock", "forward")
    fwd_allow_early = _require_bool(fwd, "allow_early_graduation", "forward")
    fwd_count_inherited = _require_bool(fwd, "count_inherited_historical_trials", "forward")
    precommitted_map = calendar.parse_precommitted_clocks(fwd)

    if not (0.0 < fwd_t_single <= fwd_t_tier1 <= fwd_t_tier2 <= t_stat):
        raise ValueError(
            "config/protocol.toml [forward] 必须满足 "
            "0 < t_stat_single_trial <= t_stat_multi_trial_tier1 <= "
            "t_stat_multi_trial_tier2 <= thresholds.t_stat"
        )
    if fwd_tier1_max < 2:
        raise ValueError("forward.multi_trial_tier1_max_trials 至少为 2")
    if not (4 <= fwd_ewc_short_nu < ewc_nu):
        raise ValueError(
            "forward.ewc_short_window_nu 必须满足 4 <= ewc_short_window_nu < "
            "thresholds.ewc_long_run_variance_nu"
        )
    if fwd_min_nyse < 252:
        raise ValueError("forward.min_daily_periods_nyse 至少为 252")
    if fwd_min_crypto < 365:
        raise ValueError("forward.min_daily_periods_crypto 至少为 365")
    if fwd_min_weekly < 52:
        raise ValueError("forward.min_weekly_periods 至少为 52")
    if fwd_min_monthly < min_eval_periods:
        raise ValueError("forward.min_monthly_periods 不能低于 thresholds.min_evaluation_periods")
    if not fwd_req_prelock:
        raise ValueError("forward.require_prelocked_window 必须为 true（决策 0058）")
    if not fwd_req_single_shot:
        raise ValueError("forward.require_single_shot_lock 必须为 true（决策 0058）")
    if fwd_allow_early:
        raise ValueError("forward.allow_early_graduation 必须为 false（决策 0058）")

    paper_u2_days = _require_int(paper, "u2_min_trading_days", "paper_trading")
    paper_u2_cycles = _require_int(paper, "u2_min_rebalance_cycles", "paper_trading")
    paper_u1_days = _require_int(paper, "u1_min_calendar_days", "paper_trading")
    paper_u1_cycles = _require_int(paper, "u1_min_rebalance_cycles", "paper_trading")
    paper_hard_t = _require_number(paper, "hard_fail_t_hac_zero", "paper_trading")
    paper_warn_t = _require_number(paper, "warn_t_hac_zero", "paper_trading")
    paper_dd_sigma = _require_number(paper, "hard_drawdown_cap_sigma", "paper_trading")
    paper_req_slip = _require_bool(paper, "require_slippage_ci95_within_budget", "paper_trading")

    if paper_u2_days < 1 or paper_u2_cycles < 1 or paper_u1_days < 1 or paper_u1_cycles < 1:
        raise ValueError("config/protocol.toml [paper_trading] 全部最短天数与调仓周期至少为 1")
    if not (paper_hard_t < paper_warn_t < 0.0):
        raise ValueError(
            "config/protocol.toml [paper_trading] 必须满足 "
            "hard_fail_t_hac_zero < warn_t_hac_zero < 0"
        )
    if paper_dd_sigma <= 0.0:
        raise ValueError("paper_trading.hard_drawdown_cap_sigma 必须为正数")
    if not paper_req_slip:
        raise ValueError("paper_trading.require_slippage_ci95_within_budget 必须为 true")

    precommitted_tuple = tuple(
        sorted(
            (hyp_id, entry.decision_id, entry.start_date, entry.max_registered_at)
            for hyp_id, entry in precommitted_map.items()
        )
    )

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
        require_exact_trading_calendar=require_exact_cal,
        max_self_financing_abs_net_exposure=max_net_exp,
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
        forward_verdict_closed=forward_verdict_closed,
        forward_t_stat_single_trial=fwd_t_single,
        forward_t_stat_multi_trial_tier1=fwd_t_tier1,
        forward_multi_trial_tier1_max_trials=fwd_tier1_max,
        forward_t_stat_multi_trial_tier2=fwd_t_tier2,
        forward_ewc_short_window_nu=fwd_ewc_short_nu,
        forward_min_daily_periods_nyse=fwd_min_nyse,
        forward_min_daily_periods_crypto=fwd_min_crypto,
        forward_min_weekly_periods=fwd_min_weekly,
        forward_min_monthly_periods=fwd_min_monthly,
        forward_require_prelocked_window=fwd_req_prelock,
        forward_require_single_shot_lock=fwd_req_single_shot,
        forward_allow_early_graduation=fwd_allow_early,
        forward_count_inherited_historical_trials=fwd_count_inherited,
        forward_precommitted_clocks=precommitted_tuple,
        paper_u2_min_trading_days=paper_u2_days,
        paper_u2_min_rebalance_cycles=paper_u2_cycles,
        paper_u1_min_calendar_days=paper_u1_days,
        paper_u1_min_rebalance_cycles=paper_u1_cycles,
        paper_hard_fail_t_hac_zero=paper_hard_t,
        paper_warn_t_hac_zero=paper_warn_t,
        paper_hard_drawdown_cap_sigma=paper_dd_sigma,
        paper_require_slippage_ci95_within_budget=paper_req_slip,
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


def canonical_series_sha256(vals: Sequence[float]) -> str:
    """SHA-256 of canonical little-endian IEEE-754 float64 bytes (normalizing -0.0 -> 0.0)."""
    norm = [0.0 if v == 0.0 else float(v) for v in vals]
    packed = struct.pack(f"<{len(norm)}d", *norm)
    return hashlib.sha256(packed).hexdigest()


def canonical_dates_sha256(dates: Sequence[date]) -> str:
    """SHA-256 of canonical ISO-8601 date list."""
    return hashlib.sha256(ledger.canonical([d.isoformat() for d in dates])).hexdigest()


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


def _validate_exact_trading_calendar(
    dates: Sequence[date],
    *,
    universe_card: dict,
    segment: str,
    periods_per_year: float,
    planned_window: tuple[date, date] | None = None,
) -> tuple[str, str]:
    """Gate E1: segment `return_dates` must equal exact frozen trading calendar."""
    segments = universe_card.get("segments")
    if not isinstance(segments, dict) or not isinstance(segments.get(segment), dict):
        raise ValueError(f"研究宇宙缺少分段定义 segments.{segment}")
    if segment == "forward":
        if planned_window is None:
            raise ValueError("前向分段必须提供冻结的 planned_window（决策 0058）")
        seg_start, seg_end = planned_window
    else:
        seg_def = segments[segment]
        seg_start = seg_def.get("start")
        seg_end = seg_def.get("end")
    if type(seg_start) is not date or type(seg_end) is not date or seg_end < seg_start:
        raise ValueError(f"研究宇宙 segments.{segment} 缺少合法有界起止日期")

    cal_id = calendar.parse_universe_calendar(universe_card)
    freq = calendar.infer_frequency(cal_id, periods_per_year)
    expected = calendar.expected_segment_dates(cal_id, seg_start, seg_end, freq)
    actual = tuple(dates)
    if actual != expected:
        expected_set = set(expected)
        actual_set = set(actual)
        missing = sorted(expected_set - actual_set)
        extra = sorted(actual_set - expected_set)
        parts = [f"实测 {len(actual)} 期 != 冻结日历 {cal_id}({freq}) 应有 {len(expected)} 期"]
        if missing:
            parts.append(f"缺少 {len(missing)} 期（首缺 {missing[0].isoformat()}）")
        if extra:
            parts.append(f"多出/越界 {len(extra)} 期（首项 {extra[0].isoformat()}）")
        raise ValueError(
            f"收益日期与 {segment} 分段 [{seg_start}, {seg_end}] 冻结交易日历不完全一致"
            "（门禁 E1）：" + "；".join(parts)
        )
    return cal_id, freq


def _load_inherited_trials(root: Path, domain: str) -> tuple[int, str]:
    data, digest = _load_json_cached(root / trials.INHERITED, trials.INHERITED)
    summary = data.get("summary")
    if not isinstance(summary, dict) or not isinstance(summary.get("counted_by_domain"), dict):
        raise ValueError(f"{trials.INHERITED} 缺少 summary.counted_by_domain")
    by_domain = summary["counted_by_domain"]
    for key, val in by_domain.items():
        if not isinstance(key, str) or isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise ValueError(f"{trials.INHERITED} 的 counted_by_domain[{key!r}] 不是非负整数")
    return int(by_domain.get(domain, 0)), digest


def _load_card_thresholds(
    card: dict,
    *,
    segment: str,
    spec: ProtocolSpec,
) -> tuple[str | None, float, float, float, float]:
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

    planned = registration.get("segments") if isinstance(registration, dict) else None
    is_forward_only = isinstance(planned, list) and len(planned) > 0 and set(planned) == {"forward"}
    has_window = (
        isinstance(registration, dict)
        and type(registration.get("planned_forward_start_date")) is date
        and type(registration.get("planned_forward_end_date")) is date
    )
    if is_forward_only and has_window:
        min_allowed_t = spec.forward_t_stat_single_trial
    else:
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

    return mech_exc, card_t, card_dsr, card_pbo, card_cost_mult


def _read_completed_doc(store: Store, tid: str, expected_card_hash: str) -> dict | None:
    key = completed_key(tid)
    if not store.exists(key):
        return None
    try:
        doc = json.loads(store.get(key).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"存储账本 {key} 损坏：{exc}") from exc
    if not isinstance(doc, dict):
        raise ValueError(f"存储账本 {key} 顶层必须是 JSON 对象")
    if doc.get("trial") != tid or doc.get("card_hash") != expected_card_hash:
        raise ValueError(
            f"存储账本 {key} 与 git 试验账本卡指纹不一致"
            f"（trial={doc.get('trial')!r}, card_hash 不匹配）"
        )
    return doc


def _extract_completed_hashes(doc: dict, tid: str, max_tests: int) -> list[str]:
    hashes: list[str] = []
    primary = doc.get("returns_sha256")
    if primary is not None:
        if not isinstance(primary, str) or not _SHA256_RE.match(primary):
            raise ValueError(f"存储账本 {completed_key(tid)} 的 returns_sha256 非法")
        hashes.append(primary)
    intra = doc.get("intra_card_peer_returns_sha256")
    if intra is not None:
        if not isinstance(intra, list) or any(
            not isinstance(h, str) or not _SHA256_RE.match(h) for h in intra
        ):
            raise ValueError(
                f"存储账本 {completed_key(tid)} 的 intra_card_peer_returns_sha256 非法"
            )
        hashes.extend(intra)
    if len(hashes) > max_tests:
        raise ValueError(
            f"存储账本 {completed_key(tid)} 记录的序列数 ({len(hashes)}) "
            f"超过试验卡 tests ({max_tests})"
        )
    return hashes


def parse_utc_timestamp(raw: object) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp string (with or without microseconds) to UTC datetime."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None
    return dt.astimezone(UTC)


def _verify_store_returns_object(store: Store, tid: str, expected_hashes: Sequence[str]) -> None:
    """Confirm `derived/trials/<T>/returns.json` matches primary and intra-card SHA-256 hashes."""
    key = returns_key(tid)
    if not store.exists(key):
        raise ValueError(f"存储缺少同族试验 {tid} 的收益序列文件 {key}")
    try:
        doc = json.loads(store.get(key).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"收益序列文件 {key} 损坏：{exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("returns"), list):
        raise ValueError(f"收益序列文件 {key} 缺少 returns 列表")
    vals = _validate_float_series(doc["returns"], f"{tid} 收益序列")
    actual = canonical_series_sha256(vals)
    if actual != expected_hashes[0]:
        raise ValueError(
            f"同族试验 {tid} 收益序列内容哈希 ({actual[:12]}) "
            f"与账本记录 ({expected_hashes[0][:12]}) 不一致（门禁 E2）"
        )
    exp_intra = expected_hashes[1:]
    raw_intra = doc.get("intra_card_peer_returns") or []
    if not isinstance(raw_intra, list) or len(raw_intra) != len(exp_intra):
        raise ValueError(f"同族试验 {tid} 卡内同族臂数量与账本记录不一致（门禁 E2）")
    for idx, (arm_raw, exp_h) in enumerate(zip(raw_intra, exp_intra, strict=True)):
        if not isinstance(arm_raw, list):
            raise ValueError(f"同族试验 {tid} 第 {idx} 臂不是列表")
        arm_vals = _validate_float_series(arm_raw, f"{tid} 第 {idx} 臂")
        if canonical_series_sha256(arm_vals) != exp_h:
            raise ValueError(f"同族试验 {tid} 第 {idx} 臂内容哈希与账本记录不一致（门禁 E2）")


def _reconcile_ledger_and_store_peers(
    root: Path,
    store: Store,
    *,
    trial_id: str,
    hypothesis_id: str,
    universe: str,
    segment: str,
    candidate_len: int,
    candidate_sha256: str,
    provided_peer_hashes: Sequence[str],
    missing_series_trials: int,
    candidate_dates_sha256: str | None = None,
) -> tuple[int, str, int]:
    """Gate E2: verify `trials.jsonl` chain & exact multiset hash match against store ledger.

    Returns `(ledger_total, ledger_sha256, intra_card_missing)` where `intra_card_missing` is the
    number of unreported intra-card parameter arms on `trial_id` (`tests - 1 - provided_intra`).
    Cross-card peers that have no observable same-axis series (failed, in-progress/concurrent,
    different evaluation frequency/length, or different forward calendar window) STILL count 100%
    toward `missing_series_trials`, `effective_trials_total`, `forward_tier_trials`, and `DSR_HAC`.
    """
    if segment == "forward" and candidate_dates_sha256 is None:
        raise ValueError("前向分段同族序列核对必须提供 candidate_dates_sha256（决策 0058）")
    parsed_trials, ledger_sha256 = _load_trials_ledger_cached(root / trials.TRIALS)
    hyp_universe_cache: dict[str, str] = {}
    same_scope: list[trials.Trial] = []
    current_card: trials.Trial | None = None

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
        same_scope.append(item)
        if item.id == trial_id:
            current_card = item

    if current_card is None:
        raise ValueError(
            f"试验账本 {trials.TRIALS} 中不存在 ({trial_id}, {universe}, {segment}) 的已登记试验卡"
        )
    if current_card.hypothesis != hypothesis_id:
        raise ValueError(
            f"试验卡 {trial_id} 对应的假说是 {current_card.hypothesis}，"
            f"与传入 {hypothesis_id} 不一致"
        )
    if current_card.mode != "standard":
        raise ValueError(f"试验卡 {trial_id} 的 mode 为 {current_card.mode!r}，不能走普通规程裁决")

    current_tests = int(current_card.record.get("tests", 1))
    curr_doc = _read_completed_doc(store, trial_id, current_card.record["hash"])
    curr_adj_dt = (
        parse_utc_timestamp(curr_doc.get("adjudicated_at") or curr_doc.get("at"))
        if curr_doc is not None
        else None
    )
    curr_included_peers: set[str] | None = None
    if curr_doc is not None and isinstance(curr_doc.get("peer_trials_included"), list):
        curr_included_peers = {str(x) for x in curr_doc["peer_trials_included"]}

    ledger_total = 0
    expected_peer_hashes: Counter[str] = Counter()
    expected_missing = 0

    for item in same_scope:
        tests_val = item.record.get("tests", 1)
        if isinstance(tests_val, bool) or not isinstance(tests_val, int) or tests_val < 1:
            raise ValueError(f"试验 {item.id} 的 tests 字段非法：{tests_val!r}")
        ledger_total += tests_val
        if item.id == trial_id:
            continue
        doc = _read_completed_doc(store, item.id, item.record["hash"])
        if doc is None:
            expected_missing += tests_val
            continue
        if curr_adj_dt is not None and curr_included_peers is not None:
            peer_adj_dt = parse_utc_timestamp(doc.get("adjudicated_at") or doc.get("at"))
            if (
                item.id not in curr_included_peers
                and peer_adj_dt is not None
                and peer_adj_dt > curr_adj_dt
            ):
                # Peer completed strictly after `trial_id` was adjudicated: was legitimately
                # counted conservatively as an independent missing trial at adjudication time.
                expected_missing += tests_val
                continue
        rec_hashes = _extract_completed_hashes(doc, item.id, tests_val)
        expected_missing += tests_val - len(rec_hashes)
        if not rec_hashes:
            continue
        peer_periods = doc.get("sample_periods")
        different_len = (
            peer_periods is not None
            and not isinstance(peer_periods, bool)
            and isinstance(peer_periods, int)
            and peer_periods != candidate_len
        )
        different_forward_window = (
            segment == "forward" and doc.get("return_dates_sha256") != candidate_dates_sha256
        )
        if different_len or different_forward_window:
            # Different evaluation frequency or forward calendar window: verify stored series
            # integrity, then count conservatively as independent missing trials.
            _verify_store_returns_object(store, item.id, rec_hashes)
            expected_missing += len(rec_hashes)
        else:
            expected_peer_hashes.update(rec_hashes)

    provided_total = 1 + len(provided_peer_hashes) + missing_series_trials
    if provided_total != ledger_total:
        raise ValueError(
            f"同宇宙同分段试验计数与账本不一致：1 + 同族序列 ({len(provided_peer_hashes)}) + "
            f"缺失数 ({missing_series_trials}) = {provided_total}，"
            f"但 {trials.TRIALS} 登记为 {ledger_total}"
        )

    actual_peer_hashes = Counter(provided_peer_hashes)
    if curr_doc is not None:
        # Post-completion / replay audit: BOTH candidate and any intra-card peer hashes MUST match.
        rec_cand = curr_doc.get("returns_sha256")
        if rec_cand != candidate_sha256:
            raise ValueError(
                f"候选收益序列哈希 ({candidate_sha256[:12]}) 与存储账本 "
                f"{completed_key(trial_id)} 记录 ({str(rec_cand)[:12]}) 不一致（门禁 E2）"
            )
        rec_all = _extract_completed_hashes(curr_doc, trial_id, current_tests)
        rec_intra = rec_all[1:]
        intra_card_missing = current_tests - 1 - len(rec_intra)
        expected_peer_hashes.update(rec_intra)
        expected_missing += intra_card_missing
        if actual_peer_hashes != expected_peer_hashes:
            raise ValueError(
                "同族收益序列哈希多重集与存储账本记录不完全一致"
                "（门禁 E2：严禁缺漏、重复或替换同族序列）"
            )
        if missing_series_trials != expected_missing:
            raise ValueError(
                f"缺失序列试验数 ({missing_series_trials}) 与存储账本核对值 "
                f"({expected_missing}) 不一致（门禁 E2）"
            )
    elif current_tests == 1:
        intra_card_missing = 0
        if actual_peer_hashes != expected_peer_hashes:
            raise ValueError(
                "同族收益序列哈希多重集与存储账本记录不完全一致"
                "（门禁 E2：严禁缺漏、重复或替换同族序列）"
            )
        if missing_series_trials != expected_missing:
            raise ValueError(
                f"缺失序列试验数 ({missing_series_trials}) 与存储账本核对值 "
                f"({expected_missing}) 不一致（门禁 E2）"
            )
    else:
        # Live multi-arm trial (`tests > 1`): every recorded peer hash MUST be present; remaining
        # slots belong strictly to intra-card arms (`<= current_tests - 1`).
        missing_recorded = expected_peer_hashes - actual_peer_hashes
        if missing_recorded:
            raise ValueError(
                "缺少存储账本中已记录的同族收益序列哈希（门禁 E2：严禁省略或替换已有同族序列）"
            )
        intra_extra = sum((actual_peer_hashes - expected_peer_hashes).values())
        if intra_extra > current_tests - 1:
            raise ValueError(
                f"卡内额外同族序列数 ({intra_extra}) 超过本卡 tests - 1 "
                f"({current_tests - 1})（门禁 E2）"
            )
        intra_card_missing = current_tests - 1 - intra_extra
        expected_total_missing = expected_missing + intra_card_missing
        if missing_series_trials != expected_total_missing:
            raise ValueError(
                f"缺失序列试验数 ({missing_series_trials}) 与存储账本核对值 "
                f"({expected_total_missing}) 不一致（门禁 E2）"
            )

    return ledger_total, ledger_sha256, intra_card_missing


def preflight_adjudication_static(
    *,
    trial_id: str,
    hypothesis_id: str,
    segment: str,
    store: Store,
    repo_root: Path | None = None,
    protocol_path: Path | None = None,
) -> tuple[ProtocolSpec, dict, dict, tuple[date, date] | None]:
    """Validate every run-independent precondition of `adjudicate_protocol` before writing locks.

    Called by `run.run_trial` BEFORE writing `started.json` or any irreversible one-shot lock
    (`ledger/confirmations/...`, `ledger/forwards/...`) so static card/protocol/ledger/store
    defects can never burn a one-shot trial opportunity.
    """
    root = (repo_root if repo_root is not None else _REPO_ROOT).resolve()
    proto_file = (
        protocol_path if protocol_path is not None else (root / config.PROTOCOL_PATH)
    ).resolve()
    spec = load_protocol_spec(proto_file)

    if not isinstance(trial_id, str) or not trials.TRIAL_ID.match(trial_id):
        raise ValueError(f"trial_id 必须形如 T-0001，实际为 {trial_id!r}")
    if not isinstance(hypothesis_id, str) or not trials.HYPOTHESIS.match(hypothesis_id):
        raise ValueError(f"hypothesis_id 必须形如 H-0001，实际为 {hypothesis_id!r}")
    if not isinstance(segment, str) or segment not in spec.segments:
        raise ValueError(f"segment 必须是 {'/'.join(spec.segments)} 之一，实际为 {segment!r}")
    if segment == "forward" and spec.forward_verdict_closed:
        raise ValueError(
            "config/protocol.toml [admission] 已关闭前向裁决开关"
            "（forward_verdict_remains_closed_pending_calibration = true）"
        )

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

    _load_card_thresholds(hcard, segment=segment, spec=spec)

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

    calendar.parse_universe_calendar(ucard)
    calendar.parse_universe_risk_free(ucard)
    _load_inherited_trials(root, domain)

    planned_window: tuple[date, date] | None = None
    if segment == "forward":
        planned_start, planned_end, _ = calendar.validate_forward_window(
            hcard,
            ucard,
            min_daily_nyse=spec.forward_min_daily_periods_nyse,
            min_daily_crypto=spec.forward_min_daily_periods_crypto,
            min_weekly=spec.forward_min_weekly_periods,
            min_monthly=spec.forward_min_monthly_periods,
            precommitted_clocks=spec.precommitted_clock_map(),
        )
        planned_window = (planned_start, planned_end)

    # Verify trials.jsonl hash chain, current card match, and integrity of recorded peer docs.
    parsed_trials, _ = _load_trials_ledger_cached(root / trials.TRIALS)
    hyp_universe_cache: dict[str, str] = {}
    current_card: trials.Trial | None = None
    for item in parsed_trials:
        if item.segment != segment:
            continue
        hyp = item.hypothesis
        if hyp not in hyp_universe_cache:
            peer_card, _ = _load_toml_cached(
                root / f"registry/hypotheses/{hyp}.toml",
                f"registry/hypotheses/{hyp}.toml",
            )
            u_val = peer_card.get("universe")
            if not isinstance(u_val, str) or not u_val.strip():
                raise ValueError(f"试验 {item.id} 对应的假说卡 {hyp} 缺少 universe")
            hyp_universe_cache[hyp] = u_val.strip()
        if hyp_universe_cache[hyp] != universe:
            continue
        tests_val = item.record.get("tests", 1)
        if isinstance(tests_val, bool) or not isinstance(tests_val, int) or tests_val < 1:
            raise ValueError(f"试验 {item.id} 的 tests 字段非法：{tests_val!r}")
        if item.id == trial_id:
            current_card = item
            continue
        doc = _read_completed_doc(store, item.id, item.record["hash"])
        if doc is not None:
            _extract_completed_hashes(doc, item.id, tests_val)

    if current_card is None:
        raise ValueError(
            f"试验账本 {trials.TRIALS} 中不存在 ({trial_id}, {universe}, {segment}) 的已登记试验卡"
        )
    if current_card.hypothesis != hypothesis_id:
        raise ValueError(
            f"试验卡 {trial_id} 对应的假说是 {current_card.hypothesis}，"
            f"与传入 {hypothesis_id} 不一致"
        )
    if current_card.mode != "standard":
        raise ValueError(f"试验卡 {trial_id} 的 mode 为 {current_card.mode!r}，不能走普通规程裁决")

    return spec, hcard, ucard, planned_window


def _resolve_git_commit(root: Path, explicit: str | None) -> str | None:
    if explicit is not None:
        if not isinstance(explicit, str) or not _COMMIT_RE.match(explicit):
            raise ValueError(f"code_commit 必须是 40 位小写十六进制提交号，实际为 {explicit!r}")
        return explicit
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    sha = proc.stdout.strip()
    return sha if _COMMIT_RE.match(sha) else None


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
    """Auditable deterministic verdict produced by `adjudicate_protocol` (Gates D & E)."""

    passed: bool
    verdict: str  # "通过" | "不通过" (aligned with sqp.research.studies.VERDICTS)
    trial_id: str
    hypothesis_id: str
    universe: str
    segment: str
    calendar_id: str
    evaluation_frequency: str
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
    max_abs_net_exposure: float | None
    code_commit: str | None
    derived_mc_seed: int
    mc_draws: int
    protocol_sha256: str
    hypothesis_card_sha256: str
    universe_card_sha256: str
    inherited_trials_sha256: str
    trials_ledger_sha256: str
    returns_sha256: str
    return_dates_sha256: str
    stressed_cost_returns_sha256: str
    peer_returns_sha256: tuple[str, ...]
    rf_inputs_sha256: str | None
    net_exposures_sha256: str | None
    adjudication_inputs_sha256: str
    ewc_short_long_run_ratio: float | None = None
    ewc_short_window_nu: int | None = None
    forward_planned_start_date: str | None = None
    forward_planned_end_date: str | None = None
    forward_tier_trials: int | None = None
    forward_inherited_trials_excluded: bool = False

    def to_dict(self) -> dict[str, object]:
        """JSON-serializable summary for private bucket `verdict.json` (never public logs)."""
        return {
            "passed": self.passed,
            "verdict": self.verdict,
            "trial_id": self.trial_id,
            "hypothesis_id": self.hypothesis_id,
            "universe": self.universe,
            "segment": self.segment,
            "calendar_id": self.calendar_id,
            "evaluation_frequency": self.evaluation_frequency,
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
            "ewc_short_long_run_ratio": (
                None
                if self.ewc_short_long_run_ratio is None
                else round(self.ewc_short_long_run_ratio, 6)
            ),
            "ewc_short_window_nu": self.ewc_short_window_nu,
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
            "forward_planned_start_date": self.forward_planned_start_date,
            "forward_planned_end_date": self.forward_planned_end_date,
            "forward_tier_trials": self.forward_tier_trials,
            "forward_inherited_trials_excluded": self.forward_inherited_trials_excluded,
            "effective_t_threshold": self.effective_t_threshold,
            "effective_dsr_threshold": self.effective_dsr_threshold,
            "effective_pbo_threshold": self.effective_pbo_threshold,
            "effective_cost_multiplier": self.effective_cost_multiplier,
            "mechanism_exception_applied": self.mechanism_exception_applied,
            "mechanism_exception_denied_reason": self.mechanism_exception_denied_reason,
            "max_abs_net_exposure": (
                None if self.max_abs_net_exposure is None else round(self.max_abs_net_exposure, 6)
            ),
            "code_commit": self.code_commit,
            "derived_mc_seed": self.derived_mc_seed,
            "mc_draws": self.mc_draws,
            "protocol_sha256": self.protocol_sha256,
            "hypothesis_card_sha256": self.hypothesis_card_sha256,
            "universe_card_sha256": self.universe_card_sha256,
            "inherited_trials_sha256": self.inherited_trials_sha256,
            "trials_ledger_sha256": self.trials_ledger_sha256,
            "returns_sha256": self.returns_sha256,
            "return_dates_sha256": self.return_dates_sha256,
            "stressed_cost_returns_sha256": self.stressed_cost_returns_sha256,
            "peer_returns_sha256": list(self.peer_returns_sha256),
            "rf_inputs_sha256": self.rf_inputs_sha256,
            "net_exposures_sha256": self.net_exposures_sha256,
            "adjudication_inputs_sha256": self.adjudication_inputs_sha256,
        }

    def to_canonical_bytes(self) -> bytes:
        """Canonical UTF-8 JSON bytes for `derived/trials/<T>/verdict.json` & replay comparison."""
        return ledger.canonical(self.to_dict())


def adjudicate_protocol(
    returns: Sequence[float],
    *,
    trial_id: str,
    store: Store,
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
    rf_inputs_sha256: str | None = None,
    net_exposures: Sequence[float] | None = None,
    code_commit: str | None = None,
    protocol_path: Path | None = None,
    repo_root: Path | None = None,
) -> ProtocolVerdict:
    """Single production adjudication function governed strictly by `config/protocol.toml`."""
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

    if not isinstance(trial_id, str) or not trials.TRIAL_ID.match(trial_id):
        raise ValueError(f"trial_id 必须形如 T-0001，实际为 {trial_id!r}")
    if not isinstance(hypothesis_id, str) or not trials.HYPOTHESIS.match(hypothesis_id):
        raise ValueError(f"hypothesis_id 必须形如 H-0001，实际为 {hypothesis_id!r}")
    if not isinstance(segment, str) or segment not in spec.segments:
        raise ValueError(f"segment 必须是 {'/'.join(spec.segments)} 之一，实际为 {segment!r}")
    if segment == "forward" and spec.forward_verdict_closed:
        raise ValueError(
            "config/protocol.toml [admission] 已关闭前向裁决开关"
            "（forward_verdict_remains_closed_pending_calibration = true）"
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
    hcard, hypothesis_card_sha256 = _load_toml_cached(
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

    mech_exc, card_t, card_dsr, card_pbo, card_cost_mult = _load_card_thresholds(
        hcard, segment=segment, spec=spec
    )

    effective_cost_multiplier = max(spec.cost_multiplier, card_cost_mult)
    if cost_mult_tested < effective_cost_multiplier:
        raise ValueError(
            f"stressed_cost_multiplier ({cost_mult_tested:g}) "
            f"低于规程/假说卡要求的成本加倍倍数 ({effective_cost_multiplier:g})"
        )

    # Load universe card, verify exposure, frozen calendar/RF, and inherited trials by domain.
    ucard, universe_card_sha256 = _load_toml_cached(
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

    # E3: Strictly enforce universe-registered risk-free series ID / RF hash or <= 1% net exposure.
    rf_cfg = calendar.parse_universe_risk_free(ucard)
    rf_id_clean: str | None = None
    rf_hash_clean: str | None = None
    net_exp_vals: list[float] | None = None
    max_abs_net_exposure: float | None = None
    net_exposures_sha256: str | None = None

    # Validate candidate return series, timestamps, and Gate E1 exact frozen trading calendar.
    vals = _validate_float_series(returns, "收益序列")
    if len(vals) < spec.min_evaluation_periods:
        raise ValueError(
            f"收益序列长度 ({len(vals)}) 低于规程最短要求 ({spec.min_evaluation_periods} 期)"
        )
    dates = _normalize_dates(return_dates, len(vals))
    planned_fwd_start: date | None = None
    planned_fwd_end: date | None = None
    planned_window: tuple[date, date] | None = None
    if segment == "forward":
        cal_id_pre = calendar.parse_universe_calendar(ucard)
        freq_pre = calendar.infer_frequency(cal_id_pre, ppy)
        planned_fwd_start, planned_fwd_end, _ = calendar.validate_forward_window(
            hcard,
            ucard,
            min_daily_nyse=spec.forward_min_daily_periods_nyse,
            min_daily_crypto=spec.forward_min_daily_periods_crypto,
            min_weekly=spec.forward_min_weekly_periods,
            min_monthly=spec.forward_min_monthly_periods,
            precommitted_clocks=spec.precommitted_clock_map(),
            frequency=freq_pre,
        )
        planned_window = (planned_fwd_start, planned_fwd_end)
    cal_id, eval_freq = _validate_exact_trading_calendar(
        dates,
        universe_card=ucard,
        segment=segment,
        periods_per_year=ppy,
        planned_window=planned_window,
    )

    if basis_clean == "excess_over_risk_free":
        if (
            not isinstance(risk_free_series_id, str)
            or risk_free_series_id.strip() != rf_cfg.series_id
        ):
            raise ValueError(
                f"超额收益口径（excess_over_risk_free）要求 risk_free_series_id 精确等于研究宇宙"
                f"冻结无风险利率 {rf_cfg.series_id!r}，实际为 {risk_free_series_id!r}（门禁 E3）"
            )
        if not isinstance(rf_inputs_sha256, str) or not _SHA256_RE.match(rf_inputs_sha256):
            raise ValueError(
                "超额收益口径必须提供运行器实算无风险利率的数据快照哈希 rf_inputs_sha256（门禁 E3）"
            )
        rf_id_clean = rf_cfg.series_id
        rf_hash_clean = rf_inputs_sha256
    else:
        # self_financing_long_short
        if risk_free_series_id is not None or rf_inputs_sha256 is not None:
            raise ValueError(
                "self_financing_long_short 口径不得携带 risk_free_series_id 或 rf_inputs_sha256"
            )
        if net_exposures is None:
            raise ValueError(
                "self_financing_long_short 口径必须提供每期净敞口序列 net_exposures "
                "并核验 |净敞口| <= 1%（门禁 E3）"
            )
        if len(net_exposures) != len(vals):
            raise ValueError(
                f"net_exposures 长度 ({len(net_exposures)}) 与 returns ({len(vals)}) 不一致"
            )
        net_exp_vals = _validate_float_series(net_exposures, "净敞口序列")
        max_abs_net_exposure = max(abs(x) for x in net_exp_vals)
        if max_abs_net_exposure > spec.max_self_financing_abs_net_exposure:
            raise ValueError(
                f"self_financing_long_short 口径最大绝对净敞口 {max_abs_net_exposure:.4%} "
                f"超过规程上限 {spec.max_self_financing_abs_net_exposure:.2%}（门禁 E3）"
            )
        net_exposures_sha256 = canonical_series_sha256(net_exp_vals)

    inherited_trials, inherited_trials_sha256 = _load_inherited_trials(root, domain)

    # Validate mandatory stressed-cost returns (B2).
    if len(stressed_cost_returns) != len(vals):
        raise ValueError(
            f"stressed_cost_returns 长度 ({len(stressed_cost_returns)}) "
            f"与 returns ({len(vals)}) 不一致"
        )
    dc_vals = _validate_float_series(stressed_cost_returns, "压力成本收益序列")

    # Validate peer return series, compute canonical hashes, and demote degenerate peers (S5).
    returns_sha256 = canonical_series_sha256(vals)
    return_dates_sha256 = canonical_dates_sha256(dates)
    stressed_cost_returns_sha256 = canonical_series_sha256(dc_vals)

    all_peer_hashes: list[str] = []
    valid_peers_with_hash: list[tuple[str, list[float]]] = []
    degenerate_peers = 0
    for idx, raw_peer in enumerate(peer_return_series):
        if len(raw_peer) != len(vals):
            raise ValueError(
                f"第 {idx} 条同族序列长度 ({len(raw_peer)}) 与候选序列 ({len(vals)}) 不一致"
            )
        p_vals = _validate_float_series(raw_peer, f"第 {idx} 条同族序列")
        p_hash = canonical_series_sha256(p_vals)
        all_peer_hashes.append(p_hash)
        if _has_positive_variance(p_vals):
            valid_peers_with_hash.append((p_hash, p_vals))
        else:
            degenerate_peers += 1
    all_peer_hashes.sort()
    valid_peers_with_hash.sort(key=lambda pair: pair[0])
    valid_peers = [p for _, p in valid_peers_with_hash]

    # Gate E2: reconcile counts AND exact peer/candidate hash multiset against git + store ledgers.
    ledger_segment_trials, trials_ledger_sha256, intra_card_missing = (
        _reconcile_ledger_and_store_peers(
            root,
            store,
            trial_id=trial_id,
            hypothesis_id=hypothesis_id,
            universe=universe,
            segment=segment,
            candidate_len=len(vals),
            candidate_sha256=returns_sha256,
            provided_peer_hashes=all_peer_hashes,
            missing_series_trials=missing_series_trials,
            candidate_dates_sha256=return_dates_sha256 if segment == "forward" else None,
        )
    )

    # Mandatory PBO whenever same-axis comparable peer series exist OR the current multi-arm card
    # omitted intra-card arms (`tests > 1` with missing arms). Cross-card peers lacking an
    # observable same-axis series (failed, in-progress/concurrent, different frequency/length, or
    # different forward calendar window) cannot enter a same-axis CSCV matrix, yet STILL count
    # 100% toward `missing_series_trials`, `forward_tier_trials`, `effective_trials_total`, and
    # `DSR_HAC` (Decision 0058).
    if (len(peer_return_series) > 0 or intra_card_missing > 0) and pbo is None:
        raise ValueError(
            "同宇宙同分段存在其他可比试验或卡内多臂未交齐时，必须提供回测过拟合概率 pbo"
        )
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

    # Condition C (Decisions 0038 & 0039) + Gate D (Decision 0041) + Decision 0058 dual EWC floor.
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

    mech_applied = False
    mech_denied_reason: str | None = None
    ewc_short_lrr: float | None = None
    ewc_short_nu_out: int | None = None
    forward_tier_trials: int | None = None
    forward_inherited_excluded = False
    extra_ewc_nus: tuple[int, ...] = ()

    if segment == "forward":
        ewc_short_nu_out = spec.forward_ewc_short_window_nu
        ewc_short_lrr = (
            engine.ewc_long_run_ratio(vals, spec.forward_ewc_short_window_nu)
            if candidate_has_variance
            else 1.0
        )
        extra_ewc_nus = (spec.forward_ewc_short_window_nu,)
        forward_effective_trials = n_eff_mc + n_missing_eff
        forward_tier_trials = max(ledger_segment_trials, forward_effective_trials)
        if forward_tier_trials <= 1:
            base_t = spec.forward_t_stat_single_trial
        elif forward_tier_trials <= spec.forward_multi_trial_tier1_max_trials:
            base_t = spec.forward_t_stat_multi_trial_tier1
        else:
            base_t = spec.forward_t_stat_multi_trial_tier2
        forward_inherited_excluded = not spec.forward_count_inherited_historical_trials
        total_trials = (
            0 if forward_inherited_excluded else inherited_trials
        ) + forward_effective_trials
    else:
        has_mechanism = mech_exc is not None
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
        total_trials = inherited_trials + n_eff_mc + n_missing_eff

    effective_t = max(base_t, card_t)
    effective_dsr = max(spec.deflated_sharpe, card_dsr)
    effective_pbo_max = min(spec.pbo_max, card_pbo)

    ev = calibration.evaluate_return_series(
        vals,
        periods_per_year=ppy,
        trials=max(1, total_trials),
        drop_best_periods=spec.drop_best_periods,
        ewc_nu=spec.ewc_long_run_variance_nu,
        extra_ewc_nus=extra_ewc_nus,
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

    resolved_commit = _resolve_git_commit(root, code_commit)
    inputs_manifest: dict[str, object] = {
        "trial_id": trial_id,
        "hypothesis_id": hypothesis_id,
        "universe": universe,
        "segment": segment,
        "calendar_id": cal_id,
        "evaluation_frequency": eval_freq,
        "periods_per_year": ppy,
        "return_basis": basis_clean,
        "risk_free_series_id": rf_id_clean,
        "stressed_cost_multiplier": cost_mult_tested,
        "param_perturbation_sign_preserved": param_perturbation_sign_preserved,
        "pbo": pbo_val,
        "missing_series_trials": missing_series_trials,
        "code_commit": resolved_commit,
        "protocol_sha256": spec.protocol_sha256,
        "hypothesis_card_sha256": hypothesis_card_sha256,
        "universe_card_sha256": universe_card_sha256,
        "inherited_trials_sha256": inherited_trials_sha256,
        "trials_ledger_sha256": trials_ledger_sha256,
        "returns_sha256": returns_sha256,
        "return_dates_sha256": return_dates_sha256,
        "stressed_cost_returns_sha256": stressed_cost_returns_sha256,
        "peer_returns_sha256": all_peer_hashes,
        "rf_inputs_sha256": rf_hash_clean,
        "net_exposures_sha256": net_exposures_sha256,
    }
    if segment == "forward" and planned_fwd_start is not None and planned_fwd_end is not None:
        inputs_manifest["forward_planned_start_date"] = planned_fwd_start.isoformat()
        inputs_manifest["forward_planned_end_date"] = planned_fwd_end.isoformat()
    adjudication_inputs_sha256 = hashlib.sha256(ledger.canonical(inputs_manifest)).hexdigest()

    passed = not failed_gates
    return ProtocolVerdict(
        passed=passed,
        verdict="通过" if passed else "不通过",
        trial_id=trial_id,
        hypothesis_id=hypothesis_id,
        universe=universe,
        segment=segment,
        calendar_id=cal_id,
        evaluation_frequency=eval_freq,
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
        max_abs_net_exposure=max_abs_net_exposure,
        code_commit=resolved_commit,
        derived_mc_seed=derived_mc_seed,
        mc_draws=spec.mc_draws,
        protocol_sha256=spec.protocol_sha256,
        hypothesis_card_sha256=hypothesis_card_sha256,
        universe_card_sha256=universe_card_sha256,
        inherited_trials_sha256=inherited_trials_sha256,
        trials_ledger_sha256=trials_ledger_sha256,
        returns_sha256=returns_sha256,
        return_dates_sha256=return_dates_sha256,
        stressed_cost_returns_sha256=stressed_cost_returns_sha256,
        peer_returns_sha256=tuple(all_peer_hashes),
        rf_inputs_sha256=rf_hash_clean,
        net_exposures_sha256=net_exposures_sha256,
        adjudication_inputs_sha256=adjudication_inputs_sha256,
        ewc_short_long_run_ratio=ewc_short_lrr,
        ewc_short_window_nu=ewc_short_nu_out,
        forward_planned_start_date=(
            None if planned_fwd_start is None else planned_fwd_start.isoformat()
        ),
        forward_planned_end_date=(None if planned_fwd_end is None else planned_fwd_end.isoformat()),
        forward_tier_trials=forward_tier_trials,
        forward_inherited_trials_excluded=forward_inherited_excluded,
    )
