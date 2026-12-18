"""G5 30-day settlement audits: aggregate & per-symbol BBO bias/coverage (N9, N10, N11) and Vision
reconciliation (N3).

Implements Decision 0051 & Decision 0052:
1. **Aggregate & per-symbol BBO bias & coverage settlement audit (N9 #1, N10 #4, N11)**:
   - Requires an explicit 40-char lowercase `code_commit` and verifies every included day under
     that exact frozen commit (N8 + Round-30 §3.3).
   - Evaluates signed residuals:
       * `d_ask = 10_000 * (nearest_buy - tokyo_best_ask) / mid` (`= buy_vs_ask_bps`)
       * `d_bid = 10_000 * (tokyo_best_bid - nearest_sell) / mid` (`= -sell_vs_bid_bps`)
     so systematic spread compression shifts BOTH `d_ask` and `d_bid` positive, while spread
     inflation shifts BOTH negative.
   - Splits snapshots into liquidity terciles (`tight`, `medium`, `wide`) preferably using
     **exogenous liquidity** (30-day median daily quote volume from public Binance Vision
     `um-klines-1h`, strictly inside `U1` forward segment `>= 2026-11-01`, or caller-supplied
     exogenous liquidity; falls back to recorded half-spread only when unavailable and labels
     `tercile_grouping_basis` explicitly), AND audits each non-empty endpoint source
     (`orderbook_depth`, `live_quote`) separately.
   - Every group must satisfy:
       * Verified coverage `>= 90%` (N10 #4; `< 90%` fails the group — no cost conclusion allowed)
       * `|median(d_ask)| <= max(0.5 bps, 0.25 * group_median_recorded_half_spread_bps)`
       * `|median(d_bid)| <= max(0.5 bps, 0.25 * group_median_recorded_half_spread_bps)`
     alongside deterministic bootstrap 95% CIs and `agg_implied_half_spread_bps` median comparison.
   - **Per-symbol bias gate (N11, Decision 0052)**: catches partial-symbol spread compression
     diluted out of group medians. For every symbol `c` with `>= 15` trade-matched snapshots:
       * `|median(d_ask)| <= max(0.5 bps, 0.25 * sym_median_recorded_half_spread_bps, 3 * se_ask)`
       * `|median(d_bid)| <= max(0.5 bps, 0.25 * sym_median_recorded_half_spread_bps, 3 * se_bid)`
     Any failing symbol cannot support cost conclusions (`cost_conclusion_allowed=False`);
     if `> 10%` of eligible symbols fail, the entire settlement audit fails.

2. **T+1 Vision frozen-track reconciliation (N3, Decision 0051 & 0052)**:
   - Recomputes `frozen_t0006` weights on each shadow rebalance day directly from committed
     Binance Vision monthly `um-klines-1h` and `um-funding` tables (strictly inside `U1` forward
     segment `>= 2026-11-01T00:00:00Z`, NEVER reading the vault — Rule 9) and compares against
     the Tokyo daily shadow record.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import random
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta

import polars as pl

from sqp.data import vision
from sqp.data.build import DATASET_PREFIX, VERSION, checksum_key
from sqp.research.engine import rounded
from sqp.shadow import u1_h0009 as sh
from sqp.storage import ObjectExists, Store

DEFAULT_MIN_COVERAGE_RATE = 0.90
DEFAULT_BIAS_FLOOR_BPS = 0.5
DEFAULT_BIAS_SPREAD_FRACTION = 0.25
DEFAULT_BOOTSTRAP_DRAWS = 1_000
DEFAULT_BOOTSTRAP_SEED = 42
DEFAULT_SYMBOL_MIN_SAMPLES = 15
DEFAULT_SYMBOL_MIN_SIDE_SAMPLES = 10
DEFAULT_SYMBOL_SE_MULTIPLIER = 3.0
DEFAULT_MAX_FAILED_SYMBOL_RATIO = 0.10
DEFAULT_MIN_SETTLEMENT_DAYS = 28
DEFAULT_RECONCILE_L1_TOL = 1e-4

# U1 `segments.forward.start` from frozen `registry/universes/U1.toml` (Rule 9: NEVER read vault).
U1_FORWARD_START_UTC = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
_PART_RE = re.compile(r"/(?P<month>\d{4}-\d{2})\.r\d{2,}\.parquet$")


@dataclass(frozen=True)
class SettlementBboGroup:
    group_name: str
    total_snapshots: int
    verified_ok_count: int
    trade_matched_count: int
    no_trades_count: int
    mismatch_count: int
    hard_error_count: int
    missing_archive_count: int
    coverage_rate: float
    trade_match_rate: float
    coverage_passed: bool
    median_recorded_half_spread_bps: float | None
    median_implied_half_spread_bps: float | None
    spread_gap_bps: float | None
    bias_limit_bps: float
    n_ask_samples: int
    median_d_ask_bps: float | None
    ci95_d_ask_bps: tuple[float, float] | None
    n_bid_samples: int
    median_d_bid_bps: float | None
    ci95_d_bid_bps: tuple[float, float] | None
    bias_passed: bool
    passed: bool


@dataclass(frozen=True)
class SettlementSymbolBboCheck:
    """N11 per-symbol bias test result (Decision 0052)."""

    symbol: str
    total_snapshots: int
    trade_matched_count: int
    eligible: bool
    median_recorded_half_spread_bps: float | None
    n_ask_samples: int
    median_d_ask_bps: float | None
    bootstrap_se_d_ask_bps: float | None
    ask_limit_bps: float | None
    n_bid_samples: int
    median_d_bid_bps: float | None
    bootstrap_se_d_bid_bps: float | None
    bid_limit_bps: float | None
    passed: bool | None
    cost_conclusion_allowed: bool


@dataclass(frozen=True)
class SettlementAuditOutcome:
    start_day: str
    end_day: str
    code_commit: str
    out_key: str
    written: bool
    days_audited: int
    total_snapshots: int
    hard_error_count: int
    missing_archive_count: int
    tercile_groups: list[SettlementBboGroup]
    source_groups: list[SettlementBboGroup]
    passed: bool
    fail_reasons: tuple[str, ...]
    tercile_grouping_basis: str = "fallback_recorded_half_spread"
    symbol_checks: list[SettlementSymbolBboCheck] = field(default_factory=list)
    eligible_symbol_count: int = 0
    failed_symbol_count: int = 0
    failed_symbol_ratio: float = 0.0
    symbol_gate_passed: bool = True
    rehearsal: bool = False
    excluded_non_trading_count: int = 0


@dataclass(frozen=True)
class VisionReconcileDay:
    day: str
    rebalance_utc: str
    shadow_record_hash: str
    shadow_holdings: int
    vision_holdings: int
    l1_weight_diff: float | None
    max_abs_weight_diff: float | None
    only_in_shadow: tuple[str, ...]
    only_in_vision: tuple[str, ...]
    status: str  # "matched" | "weight_mismatch" | "missing_vision_month"
    detail: str


@dataclass(frozen=True)
class VisionReconcileOutcome:
    start_day: str
    end_day: str
    code_commit: str
    out_key: str
    written: bool
    rebalance_days_checked: int
    matched_count: int
    mismatch_count: int
    missing_vision_count: int
    days: list[VisionReconcileDay]
    passed: bool
    rehearsal: bool = False


def _require_hex40(code_commit: str, *, context: str) -> str:
    cleaned = (code_commit or "").strip()
    if not sh.HEX40_RE.match(cleaned):
        raise ValueError(
            f"{context}必须绑定 40 位小写十六进制代码提交号（HEX40），实际收到：{code_commit!r}"
        )
    return cleaned


def _median(vals: list[float]) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    n = len(s)
    mid = n // 2
    return s[mid] if n % 2 == 1 else 0.5 * (s[mid - 1] + s[mid])


def _quantile_sorted(sorted_vals: list[float], q: float) -> float:
    n = len(sorted_vals)
    if n == 1:
        return sorted_vals[0]
    pos = q * (n - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_vals[lo]
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _bootstrap_median_stats(
    vals: list[float],
    *,
    draws: int = DEFAULT_BOOTSTRAP_DRAWS,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
) -> tuple[tuple[float, float], float] | None:
    """Return `(ci95, bootstrap_se)` of the sample median using a deterministic RNG."""
    if not vals:
        return None
    if len(vals) == 1 or draws <= 0:
        v = rounded(vals[0]) or vals[0]
        return (v, v), 0.0
    rng = random.Random(seed)
    n = len(vals)
    boot: list[float] = []
    for _ in range(draws):
        sample = [vals[rng.randrange(n)] for _ in range(n)]
        med = _median(sample)
        if med is not None:
            boot.append(med)
    mean_b = sum(boot) / len(boot)
    var_b = sum((x - mean_b) ** 2 for x in boot) / (len(boot) - 1) if len(boot) > 1 else 0.0
    se = math.sqrt(max(0.0, var_b))
    boot.sort()
    lo = _quantile_sorted(boot, 0.025)
    hi = _quantile_sorted(boot, 0.975)
    ci = (rounded(lo) if lo is not None else lo, rounded(hi) if hi is not None else hi)
    return ci, se


def _bootstrap_median_ci(
    vals: list[float],
    *,
    draws: int = DEFAULT_BOOTSTRAP_DRAWS,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
) -> tuple[float, float] | None:
    stats = _bootstrap_median_stats(vals, draws=draws, seed=seed)
    return None if stats is None else stats[0]


def _evaluate_group(
    group_name: str,
    checks: list[sh.BboCrossCheck],
    *,
    min_coverage_rate: float,
    bias_floor_bps: float,
    bias_spread_fraction: float,
    bootstrap_draws: int,
    seed: int,
) -> SettlementBboGroup:
    total = len(checks)
    verified_ok = sum(1 for c in checks if c.status in ("ok", "one_sided_ok"))
    mismatch_n = sum(1 for c in checks if c.status == "bbo_mismatch")
    no_trades_n = sum(1 for c in checks if c.status == "no_trades_in_window")
    missing_n = sum(1 for c in checks if c.status == "missing_agg_archive")
    hard_err_n = sum(1 for c in checks if c.status in ("invalid_bbo", "parse_error"))
    trade_matched = verified_ok + mismatch_n

    cov_rate = verified_ok / total if total > 0 else 0.0
    match_rate = trade_matched / total if total > 0 else 0.0
    cov_passed = total > 0 and cov_rate >= min_coverage_rate

    rec_spreads = [
        c.tokyo_top_half_spread_bps
        for c in checks
        if c.tokyo_top_half_spread_bps is not None and math.isfinite(c.tokyo_top_half_spread_bps)
    ]
    med_rec = _median(rec_spreads)
    implied_spreads = [
        c.agg_implied_half_spread_bps
        for c in checks
        if c.agg_implied_half_spread_bps is not None
        and math.isfinite(c.agg_implied_half_spread_bps)
    ]
    med_imp = _median(implied_spreads)
    spread_gap = (med_imp - med_rec) if (med_imp is not None and med_rec is not None) else None

    bias_limit = max(
        bias_floor_bps,
        bias_spread_fraction * (med_rec if med_rec is not None and med_rec > 0.0 else 0.0),
    )

    # Signed residuals per Decision 0051 / Model B Round-30 §4:
    # d_ask = (nearest_buy - best_ask) / mid = buy_vs_ask_bps
    # d_bid = (best_bid - nearest_sell) / mid = -sell_vs_bid_bps
    d_ask_vals = [
        c.buy_vs_ask_bps
        for c in checks
        if c.buy_vs_ask_bps is not None and math.isfinite(c.buy_vs_ask_bps)
    ]
    d_bid_vals = [
        -c.sell_vs_bid_bps
        for c in checks
        if c.sell_vs_bid_bps is not None and math.isfinite(c.sell_vs_bid_bps)
    ]
    med_ask = _median(d_ask_vals)
    med_bid = _median(d_bid_vals)
    ci_ask = _bootstrap_median_ci(d_ask_vals, draws=bootstrap_draws, seed=seed)
    ci_bid = _bootstrap_median_ci(d_bid_vals, draws=bootstrap_draws, seed=seed + 1009)

    bias_passed = (
        med_ask is not None
        and med_bid is not None
        and abs(med_ask) <= bias_limit
        and abs(med_bid) <= bias_limit
    )
    group_passed = cov_passed and bias_passed and hard_err_n == 0 and missing_n == 0

    return SettlementBboGroup(
        group_name=group_name,
        total_snapshots=total,
        verified_ok_count=verified_ok,
        trade_matched_count=trade_matched,
        no_trades_count=no_trades_n,
        mismatch_count=mismatch_n,
        hard_error_count=hard_err_n,
        missing_archive_count=missing_n,
        coverage_rate=rounded(cov_rate) or 0.0,
        trade_match_rate=rounded(match_rate) or 0.0,
        coverage_passed=cov_passed,
        median_recorded_half_spread_bps=rounded(med_rec) if med_rec is not None else None,
        median_implied_half_spread_bps=rounded(med_imp) if med_imp is not None else None,
        spread_gap_bps=rounded(spread_gap) if spread_gap is not None else None,
        bias_limit_bps=rounded(bias_limit) or bias_limit,
        n_ask_samples=len(d_ask_vals),
        median_d_ask_bps=rounded(med_ask) if med_ask is not None else None,
        ci95_d_ask_bps=ci_ask,
        n_bid_samples=len(d_bid_vals),
        median_d_bid_bps=rounded(med_bid) if med_bid is not None else None,
        ci95_d_bid_bps=ci_bid,
        bias_passed=bias_passed,
        passed=group_passed,
    )


def _evaluate_symbol(
    symbol: str,
    checks: list[sh.BboCrossCheck],
    *,
    symbol_min_samples: int,
    symbol_min_side_samples: int = DEFAULT_SYMBOL_MIN_SIDE_SAMPLES,
    bias_floor_bps: float,
    bias_spread_fraction: float,
    symbol_se_multiplier: float,
    bootstrap_draws: int,
    seed: int,
) -> SettlementSymbolBboCheck:
    """N11/N13 per-symbol bias check (Decision 0052 & Round-32 §3.2)."""
    total = len(checks)
    trade_matched = sum(1 for c in checks if c.status in ("ok", "one_sided_ok", "bbo_mismatch"))

    rec_spreads = [
        c.tokyo_top_half_spread_bps
        for c in checks
        if c.tokyo_top_half_spread_bps is not None and math.isfinite(c.tokyo_top_half_spread_bps)
    ]
    med_rec = _median(rec_spreads)
    med_rec_pos = med_rec if (med_rec is not None and med_rec > 0.0) else 0.0

    d_ask_vals = [
        c.buy_vs_ask_bps
        for c in checks
        if c.buy_vs_ask_bps is not None and math.isfinite(c.buy_vs_ask_bps)
    ]
    d_bid_vals = [
        -c.sell_vs_bid_bps
        for c in checks
        if c.sell_vs_bid_bps is not None and math.isfinite(c.sell_vs_bid_bps)
    ]
    eligible = (
        trade_matched >= symbol_min_samples
        and len(d_ask_vals) >= symbol_min_side_samples
        and len(d_bid_vals) >= symbol_min_side_samples
    )
    med_ask = _median(d_ask_vals)
    med_bid = _median(d_bid_vals)

    ask_stats = _bootstrap_median_stats(d_ask_vals, draws=bootstrap_draws, seed=seed)
    bid_stats = _bootstrap_median_stats(d_bid_vals, draws=bootstrap_draws, seed=seed + 1009)
    se_ask = None if ask_stats is None else ask_stats[1]
    se_bid = None if bid_stats is None else bid_stats[1]

    ask_limit = (
        max(
            bias_floor_bps,
            bias_spread_fraction * med_rec_pos,
            symbol_se_multiplier * se_ask,
        )
        if se_ask is not None
        else None
    )
    bid_limit = (
        max(
            bias_floor_bps,
            bias_spread_fraction * med_rec_pos,
            symbol_se_multiplier * se_bid,
        )
        if se_bid is not None
        else None
    )

    sym_passed: bool | None
    if not eligible:
        sym_passed = None
    else:
        sym_passed = (
            med_ask is not None
            and med_bid is not None
            and ask_limit is not None
            and bid_limit is not None
            and abs(med_ask) <= ask_limit
            and abs(med_bid) <= bid_limit
        )

    return SettlementSymbolBboCheck(
        symbol=symbol,
        total_snapshots=total,
        trade_matched_count=trade_matched,
        eligible=eligible,
        median_recorded_half_spread_bps=rounded(med_rec) if med_rec is not None else None,
        n_ask_samples=len(d_ask_vals),
        median_d_ask_bps=rounded(med_ask) if med_ask is not None else None,
        bootstrap_se_d_ask_bps=rounded(se_ask) if se_ask is not None else None,
        ask_limit_bps=rounded(ask_limit) if ask_limit is not None else None,
        n_bid_samples=len(d_bid_vals),
        median_d_bid_bps=rounded(med_bid) if med_bid is not None else None,
        bootstrap_se_d_bid_bps=rounded(se_bid) if se_bid is not None else None,
        bid_limit_bps=rounded(bid_limit) if bid_limit is not None else None,
        passed=sym_passed,
        cost_conclusion_allowed=bool(sym_passed),
    )


def _median_daily_volume_by_symbol(k_df: pl.DataFrame) -> dict[str, float]:
    if k_df.is_empty():
        return {}
    daily = (
        k_df.filter(pl.col("quote_volume").is_finite() & (pl.col("quote_volume") >= 0.0))
        .with_columns(pl.col("open_time").dt.truncate("1d").alias("day"))
        .group_by(["symbol", "day"])
        .agg(pl.col("quote_volume").sum().alias("daily_qv"))
    )
    if daily.is_empty():
        return {}
    med_df = daily.group_by("symbol").agg(pl.col("daily_qv").median().alias("med_qv"))
    out: dict[str, float] = {}
    for row in med_df.iter_rows(named=True):
        val = row["med_qv"]
        if val is not None and math.isfinite(float(val)):
            out[str(row["symbol"])] = float(val)
    return out


def _load_exogenous_liquidity_from_vision(
    store: Store,
    *,
    start_day: str,
    end_day: str,
) -> dict[str, float]:
    """Load exogenous 30-day median daily quote volume (USD) per symbol from committed
    Binance Vision `um-klines-1h` strictly within U1 forward segment (Rule 9).

    Prioritizes strictly pre-window `[max(2026-11-01, start_day - 30d), start_day)` bars;
    any symbol listed mid-window falls back to its public Vision volume in `[start_day, end_day]`.
    """
    start_dt = datetime.fromisoformat(f"{start_day}T00:00:00+00:00")
    end_dt = datetime.fromisoformat(f"{end_day}T00:00:00+00:00") + timedelta(days=1)
    if end_dt <= U1_FORWARD_START_UTC:
        return {}
    lookback_start = max(U1_FORWARD_START_UTC, start_dt - timedelta(days=sh.T0006_LIQUIDITY_DAYS))
    k_df = _load_vision_forward_table(
        store,
        "um-klines-1h",
        start_utc=lookback_start,
        end_utc=end_dt,
        dedup_keys=["symbol", "open_time"],
    )
    if k_df.is_empty():
        return {}
    pre_df = k_df.filter(pl.col("knowable_time") <= start_dt)
    out = _median_daily_volume_by_symbol(pre_df)
    in_df = k_df.filter(pl.col("knowable_time") > start_dt)
    for sym, vol in _median_daily_volume_by_symbol(in_df).items():
        out.setdefault(sym, vol)
    return out


def _write_append_only_json(
    store: Store, base_key: str, report_obj: dict[str, object]
) -> tuple[str, bool]:
    payload = json.dumps(report_obj, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8")
    out_key = f"{base_key}.json"
    rev = 0
    while True:
        try:
            store.put(out_key, payload, content_type="application/json")
            return out_key, True
        except ObjectExists:
            if store.get(out_key) == payload:
                return out_key, False
            rev += 1
            out_key = f"{base_key}.r{rev:02d}.json"


def audit_g5_bbo_settlement(
    store: Store,
    *,
    start_day: str,
    end_day: str,
    code_commit: str,
    outcomes: list[sh.ShadowVerifyOutcome] | None = None,
    fetch: vision.Fetch | None = None,
    exogenous_liquidity_by_symbol: dict[str, float] | None = None,
    min_coverage_rate: float = DEFAULT_MIN_COVERAGE_RATE,
    bias_floor_bps: float = DEFAULT_BIAS_FLOOR_BPS,
    bias_spread_fraction: float = DEFAULT_BIAS_SPREAD_FRACTION,
    bootstrap_draws: int = DEFAULT_BOOTSTRAP_DRAWS,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
    symbol_min_samples: int = DEFAULT_SYMBOL_MIN_SAMPLES,
    symbol_min_side_samples: int = DEFAULT_SYMBOL_MIN_SIDE_SAMPLES,
    symbol_se_multiplier: float = DEFAULT_SYMBOL_SE_MULTIPLIER,
    max_failed_symbol_ratio: float = DEFAULT_MAX_FAILED_SYMBOL_RATIO,
    rehearsal: bool = False,
) -> SettlementAuditOutcome:
    """Run the G5 30-day aggregate & per-symbol BBO settlement audit (N9, N10, N11, N13, N14).

    If `outcomes` is omitted, deterministically re-verifies every shadow day in
    `[start_day, end_day]` under the single frozen `code_commit` (N8 settlement discipline).
    When `rehearsal=True`, ALL written reports (both per-day depth checks and the aggregate
    audit report) go strictly under `derived/shadow/u1-h0009/rehearsal/` and the report marks
    `settlement_valid = False` so rehearsal artifacts can never be mistaken for formal settlement.
    """
    norm_commit = _require_hex40(code_commit, context="G5 BBO 结算审计")
    if start_day > end_day:
        raise ValueError(f"起始日期 {start_day} 不能晚于结束日期 {end_day}")

    depth_out_prefix = (
        sh.SHADOW_REHEARSAL_DEPTH_CHECKS_PREFIX if rehearsal else sh.SHADOW_DEPTH_CHECKS_PREFIX
    )
    if outcomes is None:
        history = sh.load_shadow_history(store)
        target_days = [str(r["day"]) for r in history if start_day <= str(r["day"]) <= end_day]
        if not target_days:
            raise FileNotFoundError(f"区间 [{start_day}, {end_day}] 内无影子日记录")
        resolved_outcomes = [
            sh.verify_shadow_day_against_vision(
                store,
                day_s,
                fetch=fetch,
                code_commit=norm_commit,
                output_prefix=depth_out_prefix,
            )
            for day_s in target_days
        ]
    else:
        resolved_outcomes = [o for o in outcomes if start_day <= o.day <= end_day]
        for o in resolved_outcomes:
            if o.code_commit != norm_commit:
                raise ValueError(
                    f"核验结果 {o.day} 的提交号 {o.code_commit!r} 与结算冻结提交号 "
                    f"{norm_commit} 不一致（违反 N8 同一提交号原则）"
                )

    raw_checks: list[sh.BboCrossCheck] = []
    for o in sorted(resolved_outcomes, key=lambda x: x.day):
        raw_checks.extend(o.bbo_checks)
        raw_checks.extend(o.quote_bbo_checks)

    non_trading_checks = [c for c in raw_checks if c.status == "non_trading_delisted"]
    all_checks = [c for c in raw_checks if c.status != "non_trading_delisted"]

    hard_errors = sum(1 for c in all_checks if c.status in ("invalid_bbo", "parse_error"))
    missing_archives = sum(1 for c in all_checks if c.status == "missing_agg_archive")

    # Resolve exogenous liquidity grouping basis (N11 §3.3 #3): prefer caller-supplied or public
    # Vision 30d median daily quote volume so grouping cannot be distorted by tampered spreads.
    audited_syms = {c.symbol for c in all_checks}
    exog_liq: dict[str, float] = {}
    grouping_basis = "fallback_recorded_half_spread"
    if exogenous_liquidity_by_symbol is not None:
        clean_supplied = {
            str(k): float(v)
            for k, v in exogenous_liquidity_by_symbol.items()
            if math.isfinite(float(v)) and float(v) >= 0.0
        }
        if clean_supplied and (audited_syms & set(clean_supplied)):
            exog_liq = clean_supplied
            grouping_basis = "exogenous_supplied_liquidity"
    else:
        vision_liq = _load_exogenous_liquidity_from_vision(
            store, start_day=start_day, end_day=end_day
        )
        if vision_liq and (audited_syms & set(vision_liq)):
            exog_liq = vision_liq
            grouping_basis = "exogenous_vision_30d_volume"

    if exog_liq:

        def _sort_key(c: sh.BboCrossCheck) -> tuple[int, float, str, str, str]:
            vol = exog_liq.get(c.symbol)
            if vol is not None and math.isfinite(vol) and vol >= 0.0:
                return (0, -vol, c.day, c.symbol, c.source)
            return (1, 0.0, c.day, c.symbol, c.source)
    else:

        def _sort_key(c: sh.BboCrossCheck) -> tuple[int, float, str, str, str]:
            if c.tokyo_top_half_spread_bps is not None and math.isfinite(
                c.tokyo_top_half_spread_bps
            ):
                return (0, c.tokyo_top_half_spread_bps, c.day, c.symbol, c.source)
            return (1, float("inf"), c.day, c.symbol, c.source)

    ordered = sorted(all_checks, key=_sort_key)
    n = len(ordered)
    tercile_specs: list[tuple[str, list[sh.BboCrossCheck]]]
    if n >= 3:
        k1 = n // 3
        k2 = (2 * n) // 3
        tercile_specs = [
            ("tercile_tight", ordered[:k1]),
            ("tercile_medium", ordered[k1:k2]),
            ("tercile_wide", ordered[k2:]),
        ]
    elif n > 0:
        tercile_specs = [("all_snapshots", ordered)]
    else:
        tercile_specs = []

    tercile_groups = [
        _evaluate_group(
            name,
            grp,
            min_coverage_rate=min_coverage_rate,
            bias_floor_bps=bias_floor_bps,
            bias_spread_fraction=bias_spread_fraction,
            bootstrap_draws=bootstrap_draws,
            seed=seed + idx * 17,
        )
        for idx, (name, grp) in enumerate(tercile_specs)
    ]

    # Also audit each non-empty endpoint source independently so bias in `/depth` cannot hide
    # behind larger sample volume from `/bookTicker` (and vice versa).
    source_groups: list[SettlementBboGroup] = []
    for idx, src in enumerate(("orderbook_depth", "live_quote")):
        src_checks = [c for c in all_checks if c.source == src]
        if src_checks:
            source_groups.append(
                _evaluate_group(
                    f"source_{src}",
                    src_checks,
                    min_coverage_rate=min_coverage_rate,
                    bias_floor_bps=bias_floor_bps,
                    bias_spread_fraction=bias_spread_fraction,
                    bootstrap_draws=bootstrap_draws,
                    seed=seed + 500 + idx * 17,
                )
            )

    # N11/N13: Per-symbol bias check across symbols with >= symbol_min_samples matched trades
    # and >= symbol_min_side_samples on BOTH ask and bid sides. Zero eligible symbols MUST fail!
    by_sym: dict[str, list[sh.BboCrossCheck]] = {}
    for c in all_checks:
        by_sym.setdefault(c.symbol, []).append(c)
    symbol_checks = [
        _evaluate_symbol(
            sym,
            by_sym[sym],
            symbol_min_samples=symbol_min_samples,
            symbol_min_side_samples=symbol_min_side_samples,
            bias_floor_bps=bias_floor_bps,
            bias_spread_fraction=bias_spread_fraction,
            symbol_se_multiplier=symbol_se_multiplier,
            bootstrap_draws=bootstrap_draws,
            seed=seed + 2_000 + idx * 31,
        )
        for idx, sym in enumerate(sorted(by_sym))
    ]
    eligible_syms = [s for s in symbol_checks if s.eligible]
    failed_syms = [s for s in eligible_syms if s.passed is False]
    eligible_sym_n = len(eligible_syms)
    failed_sym_n = len(failed_syms)
    failed_sym_ratio = (failed_sym_n / eligible_sym_n) if eligible_sym_n > 0 else 0.0
    symbol_gate_passed = eligible_sym_n > 0 and (failed_sym_ratio <= max_failed_symbol_ratio)

    fail_reasons: list[str] = []
    if not all_checks:
        fail_reasons.append("zero_bbo_snapshots")
    if hard_errors > 0:
        fail_reasons.append(f"hard_errors:{hard_errors}")
    if missing_archives > 0:
        fail_reasons.append(f"missing_agg_archives:{missing_archives}")
    for grp in (*tercile_groups, *source_groups):
        if not grp.coverage_passed:
            fail_reasons.append(f"coverage_below_threshold:{grp.group_name}")
        if not grp.bias_passed:
            fail_reasons.append(f"bias_exceeds_limit:{grp.group_name}")
    if not symbol_gate_passed:
        if eligible_sym_n == 0:
            fail_reasons.append("symbol_bias_no_eligible_symbols")
        else:
            fail_reasons.append(
                f"symbol_bias_failure_rate_exceeds_limit:{failed_sym_n}/{eligible_sym_n}"
            )

    passed = len(fail_reasons) == 0

    report_obj: dict[str, object] = {
        "schema_version": 2,
        "mode": "rehearsal" if rehearsal else "formal",
        "rehearsal": rehearsal,
        "settlement_valid": (not rehearsal) and passed,
        "start_day": start_day,
        "end_day": end_day,
        "code_commit": norm_commit,
        "days_audited": len(resolved_outcomes),
        "total_snapshots": len(all_checks),
        "excluded_non_trading_count": len(non_trading_checks),
        "excluded_non_trading_snapshots": [
            {
                "day": c.day,
                "symbol": c.symbol,
                "source": c.source,
                "detail": c.detail,
            }
            for c in non_trading_checks
        ],
        "hard_error_count": hard_errors,
        "missing_archive_count": missing_archives,
        "min_coverage_rate": min_coverage_rate,
        "bias_floor_bps": bias_floor_bps,
        "bias_spread_fraction": bias_spread_fraction,
        "bootstrap_draws": bootstrap_draws,
        "bootstrap_seed": seed,
        "tercile_grouping_basis": grouping_basis,
        "symbol_min_samples": symbol_min_samples,
        "symbol_min_side_samples": symbol_min_side_samples,
        "symbol_se_multiplier": symbol_se_multiplier,
        "max_failed_symbol_ratio": max_failed_symbol_ratio,
        "eligible_symbol_count": eligible_sym_n,
        "failed_symbol_count": failed_sym_n,
        "failed_symbol_ratio": rounded(failed_sym_ratio) or 0.0,
        "symbol_gate_passed": symbol_gate_passed,
        "passed": passed,
        "fail_reasons": fail_reasons,
        "tercile_groups": [asdict(g) for g in tercile_groups],
        "source_groups": [asdict(g) for g in source_groups],
        "symbol_checks": [asdict(s) for s in symbol_checks],
    }
    out_prefix = sh.SHADOW_REHEARSAL_SETTLEMENT_PREFIX if rehearsal else sh.SHADOW_SETTLEMENT_PREFIX
    out_key, written = _write_append_only_json(
        store,
        f"{out_prefix}{start_day}_{end_day}",
        report_obj,
    )
    return SettlementAuditOutcome(
        start_day=start_day,
        end_day=end_day,
        code_commit=norm_commit,
        out_key=out_key,
        written=written,
        days_audited=len(resolved_outcomes),
        total_snapshots=len(all_checks),
        hard_error_count=hard_errors,
        missing_archive_count=missing_archives,
        tercile_groups=tercile_groups,
        source_groups=source_groups,
        passed=passed,
        fail_reasons=tuple(fail_reasons),
        tercile_grouping_basis=grouping_basis,
        symbol_checks=symbol_checks,
        eligible_symbol_count=eligible_sym_n,
        failed_symbol_count=failed_sym_n,
        failed_symbol_ratio=rounded(failed_sym_ratio) or 0.0,
        symbol_gate_passed=symbol_gate_passed,
        rehearsal=rehearsal,
        excluded_non_trading_count=len(non_trading_checks),
    )


# --- N3: T+1 Binance Vision frozen-track reconciliation ----------------------


def _month_str(dt: datetime) -> str:
    return f"{dt.year:04d}-{dt.month:02d}"


def _load_vision_forward_table(
    store: Store,
    dataset: str,
    *,
    start_utc: datetime,
    end_utc: datetime,
    dedup_keys: list[str],
) -> pl.DataFrame:
    """Read committed Vision monthly parquet parts strictly within U1 forward segment (Rule 9)."""
    if start_utc < U1_FORWARD_START_UTC:
        raise ValueError(
            f"N3 Vision 对账只允许读取前向段（>= {U1_FORWARD_START_UTC.date().isoformat()}），"
            f"拒绝读取可能触及金库的历史区间起始 {start_utc.isoformat()}"
        )
    prefix = f"{DATASET_PREFIX}{dataset}/{VERSION}/"
    keys = store.keys(prefix)
    present = set(keys)
    committed = {k.removesuffix(".inputs.json") for k in keys if k.endswith(".inputs.json")}
    first_month = _month_str(start_utc)
    last_month = _month_str(end_utc)

    frames: list[pl.DataFrame] = []
    for key in sorted(keys):
        m = _PART_RE.search(key)
        if m is None or not (first_month <= m.group("month") <= last_month):
            continue
        if key.removesuffix(".parquet") not in committed:
            continue
        raw = store.get(key)
        ck = checksum_key(key)
        if ck not in present:
            raise ValueError(f"Vision 分块缺少校验文件：{ck}")
        expected_sha = str(json.loads(store.get(ck))["sha256"])
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != expected_sha:
            raise ValueError(f"Vision 分块校验和不符：{key}")
        frames.append(pl.read_parquet(io.BytesIO(raw)))
    if not frames:
        return pl.DataFrame()
    df = pl.concat(frames, how="vertical").filter(
        (pl.col("knowable_time") >= start_utc) & (pl.col("knowable_time") <= end_utc)
    )
    return df.unique(subset=dedup_keys, keep="last").sort(dedup_keys)


def reconcile_frozen_track_with_vision(
    store: Store,
    *,
    start_day: str,
    end_day: str,
    code_commit: str,
    vision_klines_1h: pl.DataFrame | None = None,
    vision_funding: pl.DataFrame | None = None,
    weight_l1_tol: float = DEFAULT_RECONCILE_L1_TOL,
    rehearsal: bool = False,
) -> VisionReconcileOutcome:
    """Post-hoc T+1 reconciliation of Tokyo frozen shadow weights vs Binance Vision tables (N3).

    For each rebalance day recorded under `derived/shadow/u1-h0009/days/` in `[start_day, end_day]`:
    - Recomputes `compute_h0009_frozen_weights` directly from committed Binance Vision monthly
      `um-klines-1h` and `um-funding` tables (strictly forward segment `>= 2026-11-01`).
    - Flags `missing_vision_month` if Vision tables do not yet cover `[rebalance - 30d, rebalance]`.
    - Flags `weight_mismatch` if L1 weight difference exceeds `weight_l1_tol`.
    - When `rehearsal=True`, writes strictly under `derived/shadow/u1-h0009/rehearsal/` and marks
      `settlement_valid = False` so rehearsal reports can never be mistaken for formal settlement.
    """
    norm_commit = _require_hex40(code_commit, context="N3 Vision 对账")
    if start_day > end_day:
        raise ValueError(f"起始日期 {start_day} 不能晚于结束日期 {end_day}")

    history = sh.load_shadow_history(store)
    rebalance_records = [
        r
        for r in history
        if start_day <= str(r["day"]) <= end_day and bool(r.get("is_rebalance_day"))
    ]

    if rebalance_records and (vision_klines_1h is None or vision_funding is None):
        first_day = date.fromisoformat(str(rebalance_records[0]["day"]))
        last_day = date.fromisoformat(str(rebalance_records[-1]["day"]))
        lookback_start = sh.rebalance_timestamp_for_day(first_day) - timedelta(
            days=sh.HISTORY_LOOKBACK_DAYS
        )
        max_end = sh.rebalance_timestamp_for_day(last_day)
        if vision_klines_1h is None:
            vision_klines_1h = _load_vision_forward_table(
                store,
                "um-klines-1h",
                start_utc=lookback_start,
                end_utc=max_end,
                dedup_keys=["symbol", "open_time"],
            )
        if vision_funding is None:
            vision_funding = _load_vision_forward_table(
                store,
                "um-funding",
                start_utc=lookback_start,
                end_utc=max_end,
                dedup_keys=["symbol", "calc_time"],
            )

    k_df = vision_klines_1h if vision_klines_1h is not None else pl.DataFrame()
    f_df = vision_funding if vision_funding is not None else pl.DataFrame()

    days_out: list[VisionReconcileDay] = []
    for rec in rebalance_records:
        day_str = str(rec["day"])
        day_utc = date.fromisoformat(day_str)
        reb_utc = sh.rebalance_timestamp_for_day(day_utc)
        shadow_w = {
            str(sym): float(w)
            for sym, w in dict(rec["frozen_t0006"]["weights"]).items()  # type: ignore[index,arg-type]
        }

        has_coverage = False
        if not k_df.is_empty() and not f_df.is_empty():
            k_win = k_df.filter(
                (pl.col("knowable_time") >= reb_utc - timedelta(days=sh.HISTORY_LOOKBACK_DAYS))
                & (pl.col("knowable_time") <= reb_utc)
            )
            f_win = f_df.filter(
                (pl.col("knowable_time") >= reb_utc - timedelta(days=sh.HISTORY_LOOKBACK_DAYS))
                & (pl.col("knowable_time") <= reb_utc)
            )
            if not k_win.is_empty() and not f_win.is_empty():
                k_min = k_win["knowable_time"].min()
                k_max = k_win["knowable_time"].max()
                f_max = f_win["knowable_time"].max()
                if (
                    isinstance(k_min, datetime)
                    and isinstance(k_max, datetime)
                    and isinstance(f_max, datetime)
                    and k_min <= reb_utc - timedelta(days=sh.T0006_LIQUIDITY_DAYS - 1)
                    and k_max >= reb_utc - sh.HOUR
                    and f_max >= reb_utc - timedelta(hours=8)
                ):
                    has_coverage = True

        if not has_coverage:
            days_out.append(
                VisionReconcileDay(
                    day=day_str,
                    rebalance_utc=reb_utc.isoformat().replace("+00:00", "Z"),
                    shadow_record_hash=str(rec["hash"]),
                    shadow_holdings=len(shadow_w),
                    vision_holdings=0,
                    l1_weight_diff=None,
                    max_abs_weight_diff=None,
                    only_in_shadow=(),
                    only_in_vision=(),
                    status="missing_vision_month",
                    detail="Binance Vision 月度表尚未覆盖该调仓日的 30 天回看窗口或当日收盘",
                )
            )
            continue

        vision_w = sh.compute_h0009_frozen_weights(k_df, f_df, reb_utc)
        all_syms = sorted(set(shadow_w) | set(vision_w))
        l1_diff = sum(abs(shadow_w.get(s, 0.0) - vision_w.get(s, 0.0)) for s in all_syms)
        max_diff = max(
            (abs(shadow_w.get(s, 0.0) - vision_w.get(s, 0.0)) for s in all_syms), default=0.0
        )
        only_shadow = tuple(sorted(set(shadow_w) - set(vision_w)))
        only_vision = tuple(sorted(set(vision_w) - set(shadow_w)))
        matched = l1_diff <= weight_l1_tol and not only_shadow and not only_vision
        days_out.append(
            VisionReconcileDay(
                day=day_str,
                rebalance_utc=reb_utc.isoformat().replace("+00:00", "Z"),
                shadow_record_hash=str(rec["hash"]),
                shadow_holdings=len(shadow_w),
                vision_holdings=len(vision_w),
                l1_weight_diff=rounded(l1_diff) or 0.0,
                max_abs_weight_diff=rounded(max_diff) or 0.0,
                only_in_shadow=only_shadow,
                only_in_vision=only_vision,
                status="matched" if matched else "weight_mismatch",
                detail=(
                    "东京冻结轨持仓权重与 Binance Vision 月度表重算一致"
                    if matched
                    else f"东京冻结轨与 Vision 重算存在偏差（L1={l1_diff:.6f} > {weight_l1_tol:g}）"
                ),
            )
        )

    matched_n = sum(1 for d in days_out if d.status == "matched")
    mismatch_n = sum(1 for d in days_out if d.status == "weight_mismatch")
    missing_n = sum(1 for d in days_out if d.status == "missing_vision_month")
    passed = len(days_out) > 0 and mismatch_n == 0 and missing_n == 0

    report_obj: dict[str, object] = {
        "schema_version": 1,
        "mode": "rehearsal" if rehearsal else "formal",
        "rehearsal": rehearsal,
        "settlement_valid": (not rehearsal) and passed,
        "start_day": start_day,
        "end_day": end_day,
        "code_commit": norm_commit,
        "weight_l1_tol": weight_l1_tol,
        "rebalance_days_checked": len(days_out),
        "matched_count": matched_n,
        "mismatch_count": mismatch_n,
        "missing_vision_count": missing_n,
        "passed": passed,
        "days": [asdict(d) for d in days_out],
    }
    out_prefix = sh.SHADOW_REHEARSAL_RECONCILE_PREFIX if rehearsal else sh.SHADOW_RECONCILE_PREFIX
    out_key, written = _write_append_only_json(
        store,
        f"{out_prefix}{start_day}_{end_day}",
        report_obj,
    )
    return VisionReconcileOutcome(
        start_day=start_day,
        end_day=end_day,
        code_commit=norm_commit,
        out_key=out_key,
        written=written,
        rebalance_days_checked=len(days_out),
        matched_count=matched_n,
        mismatch_count=mismatch_n,
        missing_vision_count=missing_n,
        days=days_out,
        passed=passed,
        rehearsal=rehearsal,
    )
