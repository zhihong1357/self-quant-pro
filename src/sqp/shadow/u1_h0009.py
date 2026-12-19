"""G5 U1 (`H-0009`) daily shadow runner, delisting risk control, and orderbook spread checks.

Implements Decision 0046 (§2, §3, §4, §5), Decision 0047, Decision 0048, and Model B
Round-26 §2 #2:

1. **Dual-track shadow accounting (Decision 0046 §4)**:
   - `frozen_t0006`: strictly reproduces frozen T-0006 (`rebalance_hours=168`, Wednesdays
     `00:01 UTC`, 30d median quote volume >= $1M, non-null 30d Abdi-Ranaldo half-spread,
     bottom two-thirds liquidity, 7d `per_8h` funding quintiles) without altering any
     signal parameter — this remains the forward statistical adjudication track.
   - `risk_controlled`: applies Decision 0046 §2 daily holding risk checks (non-TRADING
     status, missing contract, deliveryDate within 72h, external delisting notice, lagged
     30d median < $1M, or 3 consecutive lagged UTC days < $500k) and triggers immediate
     early exits at the next tradable timestamp while excluding flagged symbols on
     rebalance days.

2. **Objective-evidence exchange-settlement classifier (Decision 0046 §3 + Round-26 §2 #2)**:
   - A zero-volume exit (`adv_usd <= 0`) is classified as `exchange_settlement` ONLY when
     corroborated by verified objective exchange evidence (`status_non_trading`,
     `delivery_date_reached`, `delisting_announcement_ref`, or `vision_archive_last_date`).
   - Any zero-volume exit lacking objective exchange evidence MUST remain `ordinary_trade`
     subject to the frozen 5% ADV participation cap and `0.0` breach tolerance.

3. **Compliant live orderbook spread/depth measurement & Vision cross-check (Decision 0046 §5)**:
   - Captures public read-only `/fapi/v1/ticker/bookTicker` (all perpetuals) and
     `/fapi/v1/depth?limit=20` (active, target, and early-exit contracts) exclusively from
     Google Cloud Tokyo (`asia-northeast1`, Decision 0027 — zero account, zero keys, zero
     order endpoints, zero geo-circumvention).
   - Computes exact top-of-book half-spread (bps) and VWAP sweep half-spreads at $1k, $10k,
     and $100k notionals, and cross-checks Tokyo top-20 depth against independent public
     `data.binance.vision/data/futures/um/daily/bookDepth/` archives.

4. **Strict Rule 3 & Rule 1 compliance**:
   - Zero trading or fund-moving paths anywhere.
   - All market values, weights, spreads, and shadow returns stay inside the private
     append-only GCS bucket under `derived/shadow/u1-h0009/` with a SHA-256 hash chain;
     CLI output logs only non-numerical operational metadata and fingerprints.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import http.client
import io
import json
import math
import re
import urllib.error
import urllib.parse
import zipfile
import zlib
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Literal

import polars as pl

from sqp.data import binance_api as api
from sqp.data import vision
from sqp.research.engine import TIME, prices_at, quantile_weights, rounded
from sqp.storage import ObjectExists, Store

# --- Frozen T-0006 & Decision 0046 constants ---------------------------------

T0006_ORIGIN_REBALANCE = datetime(2020, 1, 1, 0, 1, tzinfo=UTC)
T0006_REBALANCE_HOURS = 168
T0006_OFFSET_MINUTES = 1
T0006_MIN_VOLUME_USD = 1_000_000.0
T0006_LIQUIDITY_DAYS = 30
T0006_LIQUIDITY_MIN_DAYS = 20
T0006_SPREAD_DAYS = 30
T0006_SPREAD_MIN_DAYS = 20
T0006_GROUPS = 5
T0006_MIN_NAMES = 20

DELISTING_BUFFER_HOURS = 72.0
LOW_VOLUME_RATIO = 0.5
LOW_VOLUME_CONSECUTIVE_DAYS = 3
DEFAULT_PROBE_NOTIONALS_USD = (1_000.0, 10_000.0, 100_000.0)
DEFAULT_DEPTH_LIMIT = 20
HISTORY_LOOKBACK_DAYS = 35

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
GENESIS_HASH = "0" * 64

SHADOW_PREFIX = "derived/shadow/u1-h0009/"
SHADOW_DAYS_PREFIX = f"{SHADOW_PREFIX}days/"
SHADOW_DEPTH_CHECKS_PREFIX = f"{SHADOW_PREFIX}depth-checks/"
SHADOW_RECONCILE_PREFIX = f"{SHADOW_PREFIX}vision-reconcile/"
SHADOW_SETTLEMENT_PREFIX = f"{SHADOW_PREFIX}settlement-audits/"
SHADOW_REHEARSAL_PREFIX = f"{SHADOW_PREFIX}rehearsal/"
SHADOW_REHEARSAL_DEPTH_CHECKS_PREFIX = f"{SHADOW_REHEARSAL_PREFIX}depth-checks/"
SHADOW_REHEARSAL_RECONCILE_PREFIX = f"{SHADOW_REHEARSAL_PREFIX}vision-reconcile/"
SHADOW_REHEARSAL_SETTLEMENT_PREFIX = f"{SHADOW_REHEARSAL_PREFIX}settlement-audits/"
VISION_BOOK_DEPTH_URL = (
    "https://data.binance.vision/data/futures/um/daily/bookDepth/"
    "{symbol}/{symbol}-bookDepth-{day}.zip"
)
VISION_AGG_TRADES_URL = (
    "https://data.binance.vision/data/futures/um/daily/aggTrades/"
    "{symbol}/{symbol}-aggTrades-{day}.zip"
)
VISION_KLINES_1M_URL = (
    "https://data.binance.vision/data/futures/um/daily/klines/{symbol}/1m/{symbol}-1m-{day}.zip"
)
DEFAULT_AGG_WINDOW_MS = 2_000
AGG_WINDOWS_MS: tuple[int, ...] = (2_000, 10_000, 60_000)
DEFAULT_BBO_TOLERANCE_BPS = 20.0
MIN_SIGMA_1S_BPS = 0.2
DEFAULT_FALLBACK_SIGMA_1S_BPS = 0.5
MIN_TOL_DT_SECONDS = 0.05
SIGMA_TOL_MULTIPLIER = 4.0
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_DAY_KEY = re.compile(r"^derived/shadow/u1-h0009/days/(\d{4}-\d{2}-\d{2})\.json$")
_VALID_FUNDING_INTERVALS = frozenset({1, 2, 4, 8})
_PERP_DEFAULT_DELIVERY_MS = 4_000_000_000_000  # ~year 2096; Binance perpetuals use year 2100


# --- Data structures ---------------------------------------------------------


@dataclass(frozen=True)
class ContractStatus:
    symbol: str
    status: str
    delivery_date_ms: int | None = None
    onboard_date_ms: int | None = None


@dataclass(frozen=True)
class BookQuote:
    symbol: str
    bid_price: float | None
    bid_qty: float | None
    ask_price: float | None
    ask_qty: float | None
    mid_price: float | None
    half_spread_bps: float | None
    top_bid_notional_usd: float | None
    top_ask_notional_usd: float | None
    quote_time_ms: int | None
    fetched_at: str
    valid: bool


@dataclass(frozen=True)
class DepthSnapshot:
    symbol: str
    fetched_at: str
    best_bid: float | None
    best_ask: float | None
    mid_price: float | None
    top_half_spread_bps: float | None
    bid_depth_usd: float
    ask_depth_usd: float
    levels_bid: int
    levels_ask: int
    sweep_half_spread_bps: dict[str, float | None]
    event_time_ms: int | None = None
    bid_depth_1pct_usd: float | None = None
    ask_depth_1pct_usd: float | None = None
    covers_bid_1pct: bool = False
    covers_ask_1pct: bool = False


@dataclass(frozen=True)
class ObjectiveExchangeEvidence:
    """Verifiable exchange event evidence required for `exchange_settlement` (Round-26 §2 #2)."""

    status_non_trading: str | None = None
    delivery_date_reached: bool = False
    delisting_announcement_ref: str | None = None
    vision_archive_last_date: str | None = None

    def is_verified(self) -> bool:
        return bool(
            (self.status_non_trading and self.status_non_trading.strip())
            or self.delivery_date_reached
            or (self.delisting_announcement_ref and self.delisting_announcement_ref.strip())
            or (self.vision_archive_last_date and self.vision_archive_last_date.strip())
        )


@dataclass(frozen=True)
class RiskTrigger:
    symbol: str
    triggers: tuple[str, ...]
    detail: str
    has_objective_exchange_evidence: bool
    evidence: ObjectiveExchangeEvidence


@dataclass(frozen=True)
class TradeRecord:
    symbol: str
    prev_weight: float
    target_weight: float
    weight_delta: float
    reason: str
    execution_class: Literal["ordinary_trade", "exchange_settlement"]
    half_spread_bps: float | None
    sweep_10k_half_spread_bps: float | None
    bid_depth_20_usd: float | None
    ask_depth_20_usd: float | None
    objective_evidence: dict[str, object] | None = None


@dataclass(frozen=True)
class TrackSnapshot:
    track_name: Literal["frozen_t0006", "risk_controlled"]
    weights: dict[str, float]
    daily_gross_return: float
    daily_funding_return: float
    equity_index: float
    trades: list[TradeRecord]
    risk_triggers: list[dict[str, object]]
    exchange_settlement_count: int


DepthCheckStatus = Literal[
    "ok",
    "bound_ok",
    "levels_insufficient",
    "depth_mismatch",
    "stale_timestamp",
    "missing_vision_archive",
    "parse_error",
    "non_trading_delisted",
]


@dataclass(frozen=True)
class DepthCrossCheck:
    symbol: str
    day: str
    tokyo_fetched_at: str
    vision_nearest_ts: str | None
    time_gap_minutes: float | None
    tokyo_bid_depth_usd: float
    tokyo_ask_depth_usd: float
    tokyo_bid_1pct_depth_usd: float | None
    tokyo_ask_1pct_depth_usd: float | None
    vision_bid_1pct_notional_usd: float | None
    vision_ask_1pct_notional_usd: float | None
    bid_1pct_ratio: float | None
    ask_1pct_ratio: float | None
    status: DepthCheckStatus
    detail: str


BboCheckStatus = Literal[
    "ok",
    "one_sided_ok",
    "no_trades_in_window",
    "bbo_mismatch",
    "invalid_bbo",
    "missing_agg_archive",
    "parse_error",
    "non_trading_delisted",
]

# Official Binance USDS-M Futures terminal/non-trading contract statuses
# (https://developers.binance.com/en/docs/products/derivatives-trading-usds-futures/common-definition,
# page last modified 2026-12-09, verified 2026-12-19).
# Explicitly excludes all non-terminal/active/pre-trade/temporary-halt statuses as well as
# missing, `None`, blank, `UNKNOWN`, `MISSING_FROM_EXCHANGE_INFO`, and any unrecognized values.
NON_TRADING_DELISTED_STATUSES: frozenset[str] = frozenset(
    {"DELIVERING", "DELIVERED", "SETTLING", "CLOSE"}
)

# Non-terminal / active / pre-trade / temporary-halt contract statuses that contradict an
# expired deliveryDate claim (fail-closed when status and deliveryDate disagree).
NON_TERMINAL_CONTRACT_STATUSES: frozenset[str] = frozenset(
    {
        "PENDING_TRADING",
        "TRADING",
        "PRE_DELIVERING",
        "PRE_SETTLE",
        "TRADING_HALT",
        "TRADING_CANCEL_ONLY",
    }
)

# Minimum plausible Unix epoch millisecond for a real Binance Futures onboardDate/deliveryDate
# (2017-07-14 UTC; Binance Futures launched in 2019-09). Rejects 0/1/True or seconds-unit values.
MIN_DELIVERY_EPOCH_MS: int = 1_500_000_000_000


@dataclass(frozen=True)
class BboCrossCheck:
    symbol: str
    day: str
    anchor_time_ms: int
    anchor_source: Literal["event_time_ms", "quote_time_ms", "fetched_at"]
    window_ms: int
    tolerance_bps: float
    tokyo_best_bid: float | None
    tokyo_best_ask: float | None
    tokyo_top_half_spread_bps: float | None
    nearest_buy_price: float | None
    nearest_buy_gap_ms: int | None
    buy_vs_ask_bps: float | None
    nearest_sell_price: float | None
    nearest_sell_gap_ms: int | None
    sell_vs_bid_bps: float | None
    agg_implied_half_spread_bps: float | None
    window_trade_count: int
    status: BboCheckStatus
    detail: str
    source: Literal["orderbook_depth", "live_quote"] = "orderbook_depth"
    exogenous_tick_bps: float | None = None
    exogenous_sigma_1s_bps: float | None = None
    sigma_source: Literal["vision_1m_klines", "agg_trades", "fallback", "fixed"] = "fallback"
    buy_tol_bps: float | None = None
    sell_tol_bps: float | None = None


@dataclass(frozen=True)
class ShadowVerifyOutcome:
    day: str
    code_commit: str
    out_key: str
    written: bool
    depth_checks: list[DepthCrossCheck]
    bbo_checks: list[BboCrossCheck]
    quote_bbo_checks: list[BboCrossCheck] = field(default_factory=list)


@dataclass(frozen=True)
class ShadowRunSummary:
    """Operational-only summary safe to print to Cloud Run logs (zero market values, Rule 3)."""

    day: str
    is_rebalance_day: bool
    code_commit: str
    record_key: str
    record_hash: str
    prev_hash: str
    symbols_total: int
    frozen_holdings: int
    risk_controlled_holdings: int
    risk_alert_count: int
    depth_symbols_recorded: int
    depth_refused: int
    raw_written: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    already_existed: bool = False
    dropped_incomplete_hours: int = 0
    missing_mark_prices: int = 0


# --- Schedule & canonical hashing helpers ------------------------------------


def is_h0009_rebalance_day(day_utc: date) -> bool:
    """Exact frozen T-0006 weekly schedule: every 168h from 2020-01-01T00:01:00Z (Wednesdays)."""
    candidate = datetime(
        day_utc.year, day_utc.month, day_utc.day, 0, T0006_OFFSET_MINUTES, tzinfo=UTC
    )
    delta_seconds = int((candidate - T0006_ORIGIN_REBALANCE).total_seconds())
    return delta_seconds >= 0 and delta_seconds % (T0006_REBALANCE_HOURS * 3600) == 0


def rebalance_timestamp_for_day(day_utc: date) -> datetime:
    return datetime(day_utc.year, day_utc.month, day_utc.day, 0, T0006_OFFSET_MINUTES, tzinfo=UTC)


def canonical_record_hash(payload_without_hash: dict[str, object]) -> str:
    body = json.dumps(payload_without_hash, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(body).hexdigest()


def verify_shadow_chain(records: list[dict[str, object]]) -> None:
    """Fail-closed SHA-256 chain check over chronologically ordered daily shadow records."""
    expected_prev = GENESIS_HASH
    prev_day: str | None = None
    for idx, rec in enumerate(records):
        day_str = str(rec.get("day", ""))
        if prev_day is not None and day_str <= prev_day:
            raise ValueError(f"影子账本日期未严格递增：第 {idx + 1} 条 {day_str} <= {prev_day}")
        if rec.get("prev_hash") != expected_prev:
            raise ValueError(
                f"影子账本哈希链断裂（{day_str}）：预期 prev_hash={expected_prev[:12]}，"
                f"实际={str(rec.get('prev_hash'))[:12]}"
            )
        recorded_hash = rec.get("hash")
        body = {k: v for k, v in rec.items() if k != "hash"}
        computed = canonical_record_hash(body)
        if recorded_hash != computed:
            raise ValueError(
                f"影子账本内容哈希不符（{day_str}）：记录={str(recorded_hash)[:12]}，"
                f"重算={computed[:12]}"
            )
        expected_prev = computed
        prev_day = day_str


# --- Public API payload parsers ----------------------------------------------


def _strict_int_ms(value: object) -> int | None:
    """Accept strictly native JSON integers (rejecting booleans, floats, strings, None)."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse_exchange_info(body: bytes) -> dict[str, ContractStatus]:
    """Parse `/fapi/v1/exchangeInfo` into USDT-margined perpetual contract statuses."""
    payload = json.loads(body)
    if not isinstance(payload, dict) or not isinstance(payload.get("symbols"), list):
        raise ValueError("exchangeInfo 格式异常：缺少 symbols 列表")
    out: dict[str, ContractStatus] = {}
    for row in payload["symbols"]:
        if not isinstance(row, dict):
            continue
        if row.get("contractType") != "PERPETUAL" or row.get("quoteAsset") != "USDT":
            continue
        sym = str(row["symbol"])
        if sym in out:
            raise ValueError(f"exchangeInfo 中存在重复永续合约：{sym}")
        raw_status = row.get("status")
        status = raw_status if isinstance(raw_status, str) else "UNKNOWN"
        out[sym] = ContractStatus(
            symbol=sym,
            status=status,
            delivery_date_ms=_strict_int_ms(row.get("deliveryDate")),
            onboard_date_ms=_strict_int_ms(row.get("onboardDate")),
        )
    if not out:
        raise ValueError("exchangeInfo 中未解析到任何 USDT 永续合约")
    return out


def _finite_pos(value: object) -> float | None:
    try:
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) and num > 0.0 else None


def parse_book_ticker(body: bytes, *, fetched_at: str) -> dict[str, BookQuote]:
    """Parse `/fapi/v1/ticker/bookTicker` (list or single object) into live spread quotes."""
    raw = json.loads(body)
    items = raw if isinstance(raw, list) else [raw]
    out: dict[str, BookQuote] = {}
    for row in items:
        sym = str(row.get("symbol", "")).strip()
        if not sym:
            continue
        bid = _finite_pos(row.get("bidPrice"))
        ask = _finite_pos(row.get("askPrice"))
        bqty = _finite_pos(row.get("bidQty"))
        aqty = _finite_pos(row.get("askQty"))
        qtime = row.get("time")
        qtime_ms = int(qtime) if qtime is not None else None
        if bid is None or ask is None or bid > ask:
            out[sym] = BookQuote(
                symbol=sym,
                bid_price=bid,
                bid_qty=bqty,
                ask_price=ask,
                ask_qty=aqty,
                mid_price=None,
                half_spread_bps=None,
                top_bid_notional_usd=None,
                top_ask_notional_usd=None,
                quote_time_ms=qtime_ms,
                fetched_at=fetched_at,
                valid=False,
            )
            continue
        mid = 0.5 * (bid + ask)
        half_bps = 10_000.0 * (ask - bid) / (ask + bid)
        out[sym] = BookQuote(
            symbol=sym,
            bid_price=bid,
            bid_qty=bqty,
            ask_price=ask,
            ask_qty=aqty,
            mid_price=rounded(mid),
            half_spread_bps=rounded(half_bps),
            top_bid_notional_usd=rounded(bid * bqty) if bqty is not None else None,
            top_ask_notional_usd=rounded(ask * aqty) if aqty is not None else None,
            quote_time_ms=qtime_ms,
            fetched_at=fetched_at,
            valid=True,
        )
    return out


def _sweep_vwap(levels: list[tuple[float, float]], target_notional_usd: float) -> float | None:
    """Volume-weighted average execution price sweeping `levels` for `target_notional_usd`."""
    if target_notional_usd <= 0.0:
        return None
    remaining = target_notional_usd
    total_qty = 0.0
    for price, qty in levels:
        level_notional = price * qty
        if level_notional >= remaining:
            total_qty += remaining / price
            remaining = 0.0
            break
        total_qty += qty
        remaining -= level_notional
    if remaining > 1e-9 or total_qty <= 0.0:
        return None
    return target_notional_usd / total_qty


def parse_orderbook_depth(
    symbol: str,
    body: bytes,
    *,
    fetched_at: str,
    probe_notionals_usd: tuple[float, ...] = DEFAULT_PROBE_NOTIONALS_USD,
) -> DepthSnapshot:
    """Parse `/fapi/v1/depth` and compute top-of-book & notional sweep half-spreads (bps)."""
    payload = json.loads(body)
    bids: list[tuple[float, float]] = []
    asks: list[tuple[float, float]] = []
    for p_raw, q_raw in payload.get("bids", []):
        p, q = _finite_pos(p_raw), _finite_pos(q_raw)
        if p is not None and q is not None:
            bids.append((p, q))
    for p_raw, q_raw in payload.get("asks", []):
        p, q = _finite_pos(p_raw), _finite_pos(q_raw)
        if p is not None and q is not None:
            asks.append((p, q))
    bids.sort(key=lambda x: x[0], reverse=True)
    asks.sort(key=lambda x: x[0])

    bid_depth = sum(p * q for p, q in bids)
    ask_depth = sum(p * q for p, q in asks)
    best_bid = bids[0][0] if bids else None
    best_ask = asks[0][0] if asks else None
    event_ms = payload.get("E") or payload.get("T")
    event_time_ms = int(event_ms) if event_ms is not None else None

    if best_bid is None or best_ask is None or best_bid > best_ask:
        return DepthSnapshot(
            symbol=symbol,
            fetched_at=fetched_at,
            best_bid=best_bid,
            best_ask=best_ask,
            mid_price=None,
            top_half_spread_bps=None,
            bid_depth_usd=rounded(bid_depth) or 0.0,
            ask_depth_usd=rounded(ask_depth) or 0.0,
            levels_bid=len(bids),
            levels_ask=len(asks),
            sweep_half_spread_bps={f"{int(n)}": None for n in probe_notionals_usd},
            event_time_ms=event_time_ms,
        )

    mid = 0.5 * (best_bid + best_ask)
    top_half_bps = 10_000.0 * (best_ask - best_bid) / (best_ask + best_bid)
    bid_floor_1pct = mid * 0.99
    ask_ceil_1pct = mid * 1.01
    bid_depth_1pct = sum(p * q for p, q in bids if p >= bid_floor_1pct)
    ask_depth_1pct = sum(p * q for p, q in asks if p <= ask_ceil_1pct)
    covers_bid_1pct = bool(bids) and bids[-1][0] <= bid_floor_1pct
    covers_ask_1pct = bool(asks) and asks[-1][0] >= ask_ceil_1pct
    sweeps: dict[str, float | None] = {}
    for notional in probe_notionals_usd:
        buy_vwap = _sweep_vwap(asks, notional)
        sell_vwap = _sweep_vwap(bids, notional)
        if buy_vwap is None or sell_vwap is None:
            sweeps[f"{int(notional)}"] = None
        else:
            buy_bps = 10_000.0 * (buy_vwap - mid) / mid
            sell_bps = 10_000.0 * (mid - sell_vwap) / mid
            sweeps[f"{int(notional)}"] = rounded(0.5 * (buy_bps + sell_bps))
    return DepthSnapshot(
        symbol=symbol,
        fetched_at=fetched_at,
        best_bid=best_bid,
        best_ask=best_ask,
        mid_price=rounded(mid),
        top_half_spread_bps=rounded(top_half_bps),
        bid_depth_usd=rounded(bid_depth) or 0.0,
        ask_depth_usd=rounded(ask_depth) or 0.0,
        levels_bid=len(bids),
        levels_ask=len(asks),
        sweep_half_spread_bps=sweeps,
        event_time_ms=event_time_ms,
        bid_depth_1pct_usd=rounded(bid_depth_1pct) or 0.0,
        ask_depth_1pct_usd=rounded(ask_depth_1pct) or 0.0,
        covers_bid_1pct=covers_bid_1pct,
        covers_ask_1pct=covers_ask_1pct,
    )


# --- Decision 0029 30m -> 1h aggregation & frozen T-0006 signal --------------


def combine_30m_to_1h_klines_with_stats(klines_30m: pl.DataFrame) -> tuple[pl.DataFrame, int]:
    """Combine exact pairs of 30m bars (`:00` and `:30`) into 1h bars (Decision 0029 & N2).

    Returns `(klines_1h, dropped_incomplete_hours)` where `dropped_incomplete_hours`
    counts `(symbol, hour)` groups that had only 1 of 2 half-hour bars and were dropped.
    """
    schema = {
        "symbol": pl.String,
        "open_time": TIME,
        "close_time": TIME,
        "knowable_time": TIME,
        "open": pl.Float64,
        "high": pl.Float64,
        "low": pl.Float64,
        "close": pl.Float64,
        "volume": pl.Float64,
        "quote_volume": pl.Float64,
    }
    if klines_30m.is_empty():
        return pl.DataFrame(schema=schema), 0

    dedup = (
        klines_30m.select(
            pl.col("symbol").cast(pl.String),
            pl.col("open_time").cast(TIME),
            pl.col("close_time").cast(TIME),
            pl.col("open").cast(pl.Float64),
            pl.col("high").cast(pl.Float64),
            pl.col("low").cast(pl.Float64),
            pl.col("close").cast(pl.Float64),
            pl.col("volume").cast(pl.Float64),
            pl.col("quote_volume").cast(pl.Float64),
        )
        .sort("symbol", "open_time", "close_time")
        .unique(subset=["symbol", "open_time"], keep="last")
        .with_columns(hour_open=pl.col("open_time").dt.truncate("1h"))
        .sort("symbol", "hour_open", "open_time")
    )
    all_hours = dedup.group_by("symbol", "hour_open").agg(
        n=pl.len(),
        open=pl.col("open").first(),
        high=pl.col("high").max(),
        low=pl.col("low").min(),
        close=pl.col("close").last(),
        volume=pl.col("volume").sum(),
        quote_volume=pl.col("quote_volume").sum(),
        close_time=pl.col("close_time").max(),
    )
    complete = all_hours.filter(pl.col("n") == 2)
    dropped = int(all_hours.height - complete.height)
    grouped = (
        complete.with_columns(
            open_time=pl.col("hour_open"),
            knowable_time=pl.col("close_time") + timedelta(milliseconds=1),
        )
        .select(list(schema))
        .sort("symbol", "open_time")
    )
    return grouped, dropped


def combine_30m_to_1h_klines(klines_30m: pl.DataFrame) -> pl.DataFrame:
    """Combine exact pairs of 30m bars (`:00` and `:30`) into 1h bars (Decision 0029)."""
    return combine_30m_to_1h_klines_with_stats(klines_30m)[0]


def _every_day(table: pl.DataFrame) -> pl.DataFrame:
    if table.is_empty():
        return table
    days = pl.datetime_range(
        table["day"].min(), table["day"].max(), "1d", time_unit="us", time_zone="UTC", eager=True
    )
    grid = table.select("symbol").unique().join(pl.DataFrame({"day": days}), how="cross")
    return grid.join(table, on=["symbol", "day"], how="left").sort("symbol", "day")


def _valid_bars(klines: pl.DataFrame) -> pl.DataFrame:
    prices = [pl.col(c).is_finite() & (pl.col(c) > 0) for c in ("close", "high", "low")]
    volume = pl.col("quote_volume").is_finite() & (pl.col("quote_volume") >= 0)
    return klines.filter(pl.all_horizontal(*prices) & volume)


def daily_quote_volume_table(klines_1h: pl.DataFrame, *, as_of_utc: datetime) -> pl.DataFrame:
    """Strictly causal complete-day quote volume (`day < as_of_day`, `knowable_time <= as_of`)."""
    cutoff_day = datetime(as_of_utc.year, as_of_utc.month, as_of_utc.day, tzinfo=UTC)
    causal = _valid_bars(klines_1h).filter(
        (pl.col("knowable_time").cast(TIME) <= as_of_utc)
        & (pl.col("open_time").cast(TIME) < cutoff_day)
    )
    if causal.is_empty():
        return pl.DataFrame(schema={"symbol": pl.String, "day": TIME, "volume": pl.Float64})
    return (
        causal.group_by("symbol", pl.col("open_time").cast(TIME).dt.truncate("1d").alias("day"))
        .agg(pl.col("quote_volume").sum().alias("volume"))
        .sort("symbol", "day")
    )


def lagged_median_volume_at_day(
    daily_vol: pl.DataFrame,
    day_utc: date,
    *,
    days: int = T0006_LIQUIDITY_DAYS,
    min_days: int = T0006_LIQUIDITY_MIN_DAYS,
) -> dict[str, float]:
    """Lagged 30-day median daily quote volume knowable at `day_utc 00:00 UTC`."""
    target_day = datetime(day_utc.year, day_utc.month, day_utc.day, tzinfo=UTC)
    past = daily_vol.filter(pl.col("day").cast(TIME) < target_day)
    if past.is_empty():
        return {}
    window_start = target_day - timedelta(days=days)
    recent = past.filter(pl.col("day").cast(TIME) >= window_start)
    if recent.is_empty():
        return {}
    agg = (
        recent.group_by("symbol")
        .agg(
            n=pl.col("volume").count(),
            liquidity=pl.col("volume").median(),
        )
        .filter((pl.col("n") >= min_days) & pl.col("liquidity").is_not_null())
    )
    return {str(r["symbol"]): float(r["liquidity"]) for r in agg.iter_rows(named=True)}


def compute_h0009_frozen_weights(
    klines_1h: pl.DataFrame,
    funding: pl.DataFrame,
    as_of_rebalance_utc: datetime,
) -> dict[str, float]:
    """Compute exact frozen T-0006 (`H-0009`) target weights at `as_of_rebalance_utc`.

    Matches `h0009_capacity_admission.evaluate` / `first_candidates` bit-for-bit on any
    rebalance timestamp using only information knowable at or before `as_of_rebalance_utc`.
    """
    bars = _valid_bars(klines_1h).filter(pl.col("knowable_time").cast(TIME) <= as_of_rebalance_utc)
    if bars.is_empty():
        return {}
    day_start = datetime(
        as_of_rebalance_utc.year, as_of_rebalance_utc.month, as_of_rebalance_utc.day, tzinfo=UTC
    )
    # Daily volume strictly on complete UTC days before `day_start`.
    vol = daily_quote_volume_table(bars, as_of_utc=as_of_rebalance_utc)
    if vol.is_empty():
        return {}
    liq_rolled = _every_day(vol).with_columns(
        liquidity=pl.col("volume")
        .rolling_median(T0006_LIQUIDITY_DAYS, min_samples=T0006_LIQUIDITY_MIN_DAYS)
        .over("symbol")
    )
    liq = liq_rolled.select("symbol", (pl.col("day") + DAY).alias("day"), "liquidity").drop_nulls(
        "liquidity"
    )

    # Abdi-Ranaldo 30d half-spread strictly before `day_start`.
    terms = (
        bars.select(
            "symbol",
            pl.col("open_time").cast(TIME),
            pl.col("close").log().alias("c"),
            ((pl.col("high").log() + pl.col("low").log()) / 2).alias("m"),
        )
        .sort("symbol", "open_time")
        .with_columns(
            m_next=pl.col("m").shift(-1).over("symbol"),
            next_open=pl.col("open_time").shift(-1).over("symbol"),
        )
        .filter(pl.col("next_open") - pl.col("open_time") == HOUR)
        .with_columns(term=4 * (pl.col("c") - pl.col("m")) * (pl.col("c") - pl.col("m_next")))
        .filter(pl.col("term").is_finite())
    )
    if terms.is_empty():
        return {}
    daily_terms = terms.group_by("symbol", pl.col("next_open").dt.truncate("1d").alias("day")).agg(
        pl.col("term").mean()
    )
    spread = (
        _every_day(daily_terms)
        .with_columns(
            s2=pl.col("term")
            .rolling_mean(T0006_SPREAD_DAYS, min_samples=T0006_SPREAD_MIN_DAYS)
            .over("symbol")
        )
        .with_columns(pl.col("s2").forward_fill().over("symbol"))
        .select(
            "symbol",
            (pl.col("day") + DAY).alias("day"),
            (pl.col("s2").clip(lower_bound=0.0).sqrt() / 2).alias("half_spread"),
        )
        .drop_nulls("half_spread")
    )

    prices = prices_at(bars, [as_of_rebalance_utc], max_staleness=HOUR)
    fresh_rows = prices.filter("fresh").select("symbol", "time").with_columns(day=pl.lit(day_start))
    elig = (
        fresh_rows.join(liq, on=["symbol", "day"], how="left")
        .join(spread, on=["symbol", "day"], how="left")
        .filter((pl.col("liquidity") >= T0006_MIN_VOLUME_USD) & pl.col("half_spread").is_not_null())
        .sort("time", "liquidity", "symbol")
        .with_columns(n=pl.len().over("time"), rank=pl.int_range(pl.len()).over("time"))
        .with_columns(third=pl.col("rank") * 3 // pl.col("n") + 1)
        .filter(pl.col("third") <= 2)
        .select("symbol", "time")
    )
    if elig.height < T0006_MIN_NAMES:
        return {}
    tradable = prices.join(elig, on=["symbol", "time"], how="semi")

    # 7-day funding signal scaled to 8h (`per_8h`), strictly `knowable_time <= as_of_rebalance_utc`.
    if funding.is_empty():
        return {}
    hours = (
        pl.when(pl.col("funding_interval_hours") > 0)
        .then(pl.col("funding_interval_hours"))
        .otherwise(8)
    )
    settled = (
        funding.filter(
            pl.col("funding_rate").is_finite()
            & (pl.col("knowable_time").cast(TIME) <= as_of_rebalance_utc)
        )
        .with_columns(
            pl.col("calc_time", "knowable_time").cast(TIME),
            per_8h=pl.col("funding_rate") * 8 / hours,
        )
        .group_by("symbol", "calc_time")
        .agg(
            pl.col("knowable_time").min(),
            pl.col("per_8h").mean(),
        )
        .filter(
            (as_of_rebalance_utc - pl.col("knowable_time")) < timedelta(hours=T0006_REBALANCE_HOURS)
        )
    )
    if settled.is_empty():
        return {}
    signal = (
        settled.group_by("symbol")
        .agg(
            pl.col("per_8h").mean().alias("value"),
            pl.col("knowable_time").max().alias("knowable_time"),
        )
        .with_columns(time=pl.lit(as_of_rebalance_utc).cast(TIME))
        .select("symbol", "time", "value", "knowable_time")
        .sort("time", "symbol")
    )
    wts = quantile_weights(
        signal,
        tradable,
        groups=T0006_GROUPS,
        long="low",
        min_names=T0006_MIN_NAMES,
    )
    return {str(r["symbol"]): float(r["weight"]) for r in wts.sort("symbol").iter_rows(named=True)}


# --- Decision 0046 §2 & §3: Daily delisting control & objective settlement ---


def evaluate_daily_delisting_risk(
    symbols: list[str],
    *,
    as_of_utc: datetime,
    contracts: dict[str, ContractStatus],
    daily_quote_volume: pl.DataFrame,
    lagged_median_30d: dict[str, float],
    external_delisting_notices: set[str] = frozenset(),
    min_volume_usd: float = T0006_MIN_VOLUME_USD,
    low_volume_ratio: float = LOW_VOLUME_RATIO,
    consecutive_low_days: int = LOW_VOLUME_CONSECUTIVE_DAYS,
    delisting_buffer_hours: float = DELISTING_BUFFER_HOURS,
) -> list[RiskTrigger]:
    """Daily U1 delisting & liquidity-collapse early-exit check (Decision 0046 §2).

    Strictly causal: inspects only complete UTC days strictly before `as_of_utc.date()`.
    Returns one `RiskTrigger` per flagged symbol with explicit separation between
    liquidity-collapse signals and verifiable objective exchange delisting evidence.
    """
    as_of_ms = int(as_of_utc.timestamp() * 1000)
    as_of_day = datetime(as_of_utc.year, as_of_utc.month, as_of_utc.day, tzinfo=UTC)
    low_vol_threshold = min_volume_usd * low_volume_ratio
    buffer_ms = int(delisting_buffer_hours * 3_600_000)

    # Map `(symbol, day)` -> complete-day quote volume strictly before `as_of_day`.
    vol_map: dict[tuple[str, date], float] = {}
    if not daily_quote_volume.is_empty():
        past = daily_quote_volume.filter(pl.col("day").cast(TIME) < as_of_day)
        for row in past.select("symbol", "day", "volume").iter_rows(named=True):
            d_val = row["day"]
            day_key = d_val.date() if isinstance(d_val, datetime) else d_val
            vol_map[(str(row["symbol"]), day_key)] = float(row["volume"])

    recent_days = [
        (as_of_day - timedelta(days=offset)).date() for offset in range(consecutive_low_days, 0, -1)
    ]

    alerts: list[RiskTrigger] = []
    for sym in sorted(set(symbols)):
        triggers: list[str] = []
        details: list[str] = []
        status_non_trading: str | None = None
        delivery_reached = False
        notice_ref: str | None = None

        info = contracts.get(sym)
        if info is None:
            triggers.append("missing_from_exchange_info")
            details.append("exchangeInfo 中已不存在该合约")
            status_non_trading = "MISSING_FROM_EXCHANGE_INFO"
        else:
            if info.status != "TRADING":
                triggers.append("status_non_trading")
                details.append(f"合约状态为 {info.status}（非 TRADING）")
                status_non_trading = info.status
            if (
                info.delivery_date_ms is not None
                and info.delivery_date_ms < _PERP_DEFAULT_DELIVERY_MS
            ):
                remaining_ms = info.delivery_date_ms - as_of_ms
                if remaining_ms <= 0:
                    triggers.append("delivery_reached")
                    details.append("合约已到达或超过交割/下架时间")
                    delivery_reached = True
                elif remaining_ms < buffer_ms:
                    triggers.append("delivery_within_buffer")
                    hours_left = remaining_ms / 3_600_000.0
                    details.append(
                        f"距交割/下架仅剩 {hours_left:.1f} 小时（< {delisting_buffer_hours:g}h）"
                    )
                    delivery_reached = False
                    notice_ref = f"exchangeInfo.deliveryDate={info.delivery_date_ms}"

        if sym in external_delisting_notices:
            triggers.append("delisting_notice")
            details.append("命中交易所下架公告名单")
            notice_ref = notice_ref or "external_delisting_notice"

        med_vol = lagged_median_30d.get(sym)
        if med_vol is None:
            triggers.append("median_30d_volume_missing_data")
            details.append("滞后 30 日中位成交额数据缺失（录制或历史中断）")
        elif med_vol < min_volume_usd:
            triggers.append("median_30d_volume_below_min")
            details.append(f"滞后 30 日中位成交额 ${med_vol:,.0f} < ${min_volume_usd:,.0f}")

        missing_recent = [d for d in recent_days if (sym, d) not in vol_map]
        recent_vols = [vol_map.get((sym, d), 0.0) for d in recent_days]
        if len(missing_recent) == len(recent_days):
            triggers.append("consecutive_3d_volume_missing_data")
            details.append(
                f"连续 {consecutive_low_days} 个完整交易日成交额记录全部缺失（数据中断或已停盘）"
            )
        elif not missing_recent and all(v < low_vol_threshold for v in recent_vols):
            triggers.append("consecutive_3d_low_volume")
            details.append(
                f"连续 {consecutive_low_days} 个完整交易日实测成交额低于 ${low_vol_threshold:,.0f}"
            )
        elif missing_recent and all(v < low_vol_threshold for v in recent_vols):
            triggers.append("consecutive_3d_low_or_missing_volume")
            details.append(
                f"连续 {consecutive_low_days} 个完整交易日存在 {len(missing_recent)} 天数据缺失"
                f"且其余交易日低于 ${low_vol_threshold:,.0f}"
            )

        if triggers:
            evidence = ObjectiveExchangeEvidence(
                status_non_trading=status_non_trading,
                delivery_date_reached=delivery_reached,
                delisting_announcement_ref=notice_ref,
            )
            alerts.append(
                RiskTrigger(
                    symbol=sym,
                    triggers=tuple(triggers),
                    detail="；".join(details),
                    has_objective_exchange_evidence=evidence.is_verified(),
                    evidence=evidence,
                )
            )
    return alerts


def classify_exit_execution(
    adv_usd: float,
    *,
    objective_evidence: ObjectiveExchangeEvidence | None,
) -> Literal["ordinary_trade", "exchange_settlement"]:
    """Classify an exit trade per Decision 0046 §3 + Model B Round-26 §2 #2.

    An exit may be booked as `exchange_settlement` ONLY when BOTH:
      1. Secondary-market lagged volume is zero (`adv_usd <= 0.0`), AND
      2. Verifiable objective exchange evidence confirms a delisting/settlement event.
    Zero-volume exits WITHOUT objective exchange evidence MUST stay `ordinary_trade`
    so the 5% ADV cap and `0.0` breach tolerance cannot be bypassed.
    """
    if not math.isfinite(adv_usd) or adv_usd < 0.0:
        raise ValueError(f"adv_usd 必须是非负有限数字，收到 {adv_usd}")
    if adv_usd == 0.0 and objective_evidence is not None and objective_evidence.is_verified():
        return "exchange_settlement"
    return "ordinary_trade"


# --- Dual-track daily shadow step --------------------------------------------


def _mark_and_drift(
    prev_weights: dict[str, float],
    prev_prices: dict[str, float],
    curr_prices: dict[str, float],
    settled_funding: dict[str, float],
    prev_equity: float,
) -> tuple[float, float, dict[str, float], float, int]:
    """Compute gross return, funding return, drifted weights, new equity, and missing mark count."""
    if not prev_weights:
        return 0.0, 0.0, {}, prev_equity, 0
    gross = 0.0
    carry = 0.0
    missing_marks = 0
    rets: dict[str, float] = {}
    for sym, w in sorted(prev_weights.items()):
        p0 = prev_prices.get(sym)
        p1 = curr_prices.get(sym)
        if p0 and p1 and p0 > 0 and p1 > 0:
            r = p1 / p0 - 1.0
        else:
            r = 0.0
            missing_marks += 1
        rets[sym] = r
        gross += w * r
        carry += w * settled_funding.get(sym, 0.0)
    denom = 1.0 + gross + carry
    if denom <= 0.0:
        raise ValueError(f"影子组合单日净值归零或为负（1 + 收益 = {denom} <= 0）")
    drifted = {
        sym: w * (1.0 + rets[sym]) / denom
        for sym, w in sorted(prev_weights.items())
        if abs(w) > 1e-15
    }
    return gross, carry, drifted, prev_equity * denom, missing_marks


def _renormalize_long_short(weights: dict[str, float]) -> dict[str, float]:
    """Keep dollar-neutral gross=1.0 (+0.5 long, -0.5 short) after excluding flagged names."""
    longs = sorted(s for s, w in weights.items() if w > 0.0)
    shorts = sorted(s for s, w in weights.items() if w < 0.0)
    if not longs or not shorts:
        return {}
    out: dict[str, float] = {}
    w_long = 0.5 / len(longs)
    w_short = -0.5 / len(shorts)
    for sym in longs:
        out[sym] = w_long
    for sym in shorts:
        out[sym] = w_short
    return out


def _build_trades(
    drifted: dict[str, float],
    target: dict[str, float],
    *,
    reason_by_symbol: dict[str, str],
    default_reason: str,
    lagged_median_30d: dict[str, float],
    prev_day_volume: dict[str, float],
    alert_map: dict[str, RiskTrigger],
    book_tickers: dict[str, BookQuote],
    depth_snapshots: dict[str, DepthSnapshot],
) -> tuple[list[TradeRecord], int]:
    trades: list[TradeRecord] = []
    settlement_count = 0
    for sym in sorted(set(drifted) | set(target)):
        w0 = drifted.get(sym, 0.0)
        w1 = target.get(sym, 0.0)
        dw = abs(w1 - w0)
        if dw <= 1e-12:
            continue
        is_exit = abs(w1) <= 1e-15 and abs(w0) > 1e-15
        alert = alert_map.get(sym)
        # Treat market volume as zero ONLY if BOTH lagged 30d median AND yesterday's volume are 0.
        effective_adv = max(lagged_median_30d.get(sym, 0.0), prev_day_volume.get(sym, 0.0))
        if is_exit:
            exec_class = classify_exit_execution(
                effective_adv, objective_evidence=alert.evidence if alert is not None else None
            )
        else:
            exec_class = "ordinary_trade"
        if exec_class == "exchange_settlement":
            settlement_count += 1
        quote = book_tickers.get(sym)
        depth = depth_snapshots.get(sym)
        half_bps = (
            depth.top_half_spread_bps
            if (depth is not None and depth.top_half_spread_bps is not None)
            else (quote.half_spread_bps if quote is not None else None)
        )
        sweep_10k = depth.sweep_half_spread_bps.get("10000") if depth is not None else None
        ev_dict = (
            asdict(alert.evidence)
            if (alert is not None and alert.has_objective_exchange_evidence)
            else None
        )
        trades.append(
            TradeRecord(
                symbol=sym,
                prev_weight=rounded(w0) or 0.0,
                target_weight=rounded(w1) or 0.0,
                weight_delta=rounded(dw) or 0.0,
                reason=reason_by_symbol.get(sym, default_reason),
                execution_class=exec_class,
                half_spread_bps=half_bps,
                sweep_10k_half_spread_bps=sweep_10k,
                bid_depth_20_usd=depth.bid_depth_usd if depth is not None else None,
                ask_depth_20_usd=depth.ask_depth_usd if depth is not None else None,
                objective_evidence=ev_dict,
            )
        )
    return trades, settlement_count


def step_dual_track_shadow(
    prev_record: dict[str, object] | None,
    *,
    as_of_utc: datetime,
    is_rebalance_day: bool,
    code_commit: str,
    frozen_signal_weights: dict[str, float],
    contracts: dict[str, ContractStatus],
    daily_quote_volume: pl.DataFrame,
    lagged_median_30d: dict[str, float],
    curr_prices: dict[str, float],
    settled_funding: dict[str, float],
    book_tickers: dict[str, BookQuote],
    depth_snapshots: dict[str, DepthSnapshot],
    input_manifests: dict[str, str],
    external_delisting_notices: set[str] = frozenset(),
    dropped_incomplete_hours: int = 0,
) -> dict[str, object]:
    """Advance both `frozen_t0006` and `risk_controlled` tracks by one shadow day."""
    prev_hash = str(prev_record["hash"]) if prev_record is not None else GENESIS_HASH
    prev_prices: dict[str, float] = (
        {k: float(v) for k, v in prev_record.get("mark_prices", {}).items()}  # type: ignore[union-attr]
        if prev_record is not None
        else {}
    )
    prev_frozen_w: dict[str, float] = (
        {k: float(v) for k, v in prev_record["frozen_t0006"]["weights"].items()}  # type: ignore[index,union-attr]
        if prev_record is not None
        else {}
    )
    prev_frozen_eq = (
        float(prev_record["frozen_t0006"]["equity_index"])  # type: ignore[index]
        if prev_record is not None
        else 1.0
    )
    prev_rc_w: dict[str, float] = (
        {k: float(v) for k, v in prev_record["risk_controlled"]["weights"].items()}  # type: ignore[index,union-attr]
        if prev_record is not None
        else {}
    )
    prev_rc_eq = (
        float(prev_record["risk_controlled"]["equity_index"])  # type: ignore[index]
        if prev_record is not None
        else 1.0
    )

    yesterday_day = datetime(as_of_utc.year, as_of_utc.month, as_of_utc.day, tzinfo=UTC) - DAY
    prev_day_volume: dict[str, float] = {}
    if not daily_quote_volume.is_empty():
        y_rows = daily_quote_volume.filter(pl.col("day").cast(TIME) == yesterday_day)
        for row in y_rows.select("symbol", "volume").iter_rows(named=True):
            prev_day_volume[str(row["symbol"])] = float(row["volume"])

    # 1. Track A: Frozen T-0006 adjudication track (NEVER altered by risk control).
    f_gross, f_carry, f_drifted, f_eq, f_missing_marks = _mark_and_drift(
        prev_frozen_w, prev_prices, curr_prices, settled_funding, prev_frozen_eq
    )
    f_target = dict(frozen_signal_weights) if is_rebalance_day else dict(f_drifted)
    f_trades, f_settle_n = _build_trades(
        f_drifted,
        f_target,
        reason_by_symbol={},
        default_reason="weekly_rebalance" if is_rebalance_day else "hold",
        lagged_median_30d=lagged_median_30d,
        prev_day_volume=prev_day_volume,
        alert_map={},
        book_tickers=book_tickers,
        depth_snapshots=depth_snapshots,
    )
    frozen_snap = TrackSnapshot(
        track_name="frozen_t0006",
        weights={k: rounded(v) or 0.0 for k, v in sorted(f_target.items()) if abs(v) > 1e-15},
        daily_gross_return=rounded(f_gross) or 0.0,
        daily_funding_return=rounded(f_carry) or 0.0,
        equity_index=rounded(f_eq) or 1.0,
        trades=f_trades,
        risk_triggers=[],
        exchange_settlement_count=f_settle_n,
    )

    # 2. Track B: Decision 0046 §2 daily delisting/low-liquidity risk-controlled track.
    rc_gross, rc_carry, rc_drifted, rc_eq, rc_missing_marks = _mark_and_drift(
        prev_rc_w, prev_prices, curr_prices, settled_funding, prev_rc_eq
    )
    symbols_to_inspect = sorted(
        set(rc_drifted) | (set(frozen_signal_weights) if is_rebalance_day else set())
    )
    alerts = evaluate_daily_delisting_risk(
        symbols_to_inspect,
        as_of_utc=as_of_utc,
        contracts=contracts,
        daily_quote_volume=daily_quote_volume,
        lagged_median_30d=lagged_median_30d,
        external_delisting_notices=external_delisting_notices,
    )
    alert_map = {a.symbol: a for a in alerts}
    reason_by_symbol: dict[str, str] = {}
    if is_rebalance_day:
        clean_signal = {s: w for s, w in frozen_signal_weights.items() if s not in alert_map}
        rc_target = _renormalize_long_short(clean_signal)
        for sym in set(rc_drifted) & set(alert_map):
            reason_by_symbol[sym] = "risk_exit_on_rebalance:" + ",".join(alert_map[sym].triggers)
    else:
        rc_target = dict(rc_drifted)
        for sym in sorted(set(rc_drifted) & set(alert_map)):
            rc_target.pop(sym, None)
            reason_by_symbol[sym] = "early_exit:" + ",".join(alert_map[sym].triggers)

    rc_trades, rc_settle_n = _build_trades(
        rc_drifted,
        rc_target,
        reason_by_symbol=reason_by_symbol,
        default_reason="weekly_rebalance" if is_rebalance_day else "hold",
        lagged_median_30d=lagged_median_30d,
        prev_day_volume=prev_day_volume,
        alert_map=alert_map,
        book_tickers=book_tickers,
        depth_snapshots=depth_snapshots,
    )
    rc_snap = TrackSnapshot(
        track_name="risk_controlled",
        weights={k: rounded(v) or 0.0 for k, v in sorted(rc_target.items()) if abs(v) > 1e-15},
        daily_gross_return=rounded(rc_gross) or 0.0,
        daily_funding_return=rounded(rc_carry) or 0.0,
        equity_index=rounded(rc_eq) or 1.0,
        trades=rc_trades,
        risk_triggers=[
            {
                "symbol": a.symbol,
                "triggers": list(a.triggers),
                "detail": a.detail,
                "has_objective_exchange_evidence": a.has_objective_exchange_evidence,
                "evidence": asdict(a.evidence),
            }
            for a in alerts
        ],
        exchange_settlement_count=rc_settle_n,
    )

    tracked_syms = sorted(
        set(frozen_snap.weights)
        | set(rc_snap.weights)
        | {t.symbol for t in frozen_snap.trades}
        | {t.symbol for t in rc_snap.trades}
    )
    stored_prices = {
        sym: rounded(curr_prices[sym])
        for sym in tracked_syms
        if sym in curr_prices and math.isfinite(curr_prices[sym]) and curr_prices[sym] > 0.0
    }
    missing_tracked_prices = len(tracked_syms) - len(stored_prices)
    stored_depths = {sym: asdict(depth_snapshots[sym]) for sym in sorted(depth_snapshots)}
    stored_quotes = {sym: asdict(book_tickers[sym]) for sym in tracked_syms if sym in book_tickers}

    payload: dict[str, object] = {
        "schema_version": 1,
        "day": as_of_utc.date().isoformat(),
        "as_of_utc": as_of_utc.isoformat().replace("+00:00", "Z"),
        "is_rebalance_day": is_rebalance_day,
        "code_commit": code_commit,
        "prev_hash": prev_hash,
        "input_manifests": dict(sorted(input_manifests.items())),
        "data_quality": {
            "dropped_incomplete_hours": dropped_incomplete_hours,
            "frozen_missing_mark_prices": f_missing_marks,
            "risk_controlled_missing_mark_prices": rc_missing_marks,
            "tracked_missing_mark_prices": missing_tracked_prices,
        },
        "mark_prices": stored_prices,
        "live_quotes": stored_quotes,
        "orderbook_depths": stored_depths,
        "frozen_t0006": asdict(frozen_snap),
        "risk_controlled": asdict(rc_snap),
    }
    payload["hash"] = canonical_record_hash(payload)
    return payload


# --- Raw Tokyo archive readers (klines-30m & funding from GCS) ---------------


def _load_raw_klines_30m_from_store(
    store: Store, *, start_ms: int, end_ms: int
) -> tuple[pl.DataFrame, int]:
    """Read raw 30m klines from GCS (`klines-30m` & `shadow-klines-30m`) covering [start, end]."""
    rows: list[tuple[str, int, int, float, float, float, float, float, float]] = []
    max_close_ms = start_ms - 1
    for dataset in ("klines-30m", "shadow-klines-30m"):
        prefix = f"{api.RAW_PREFIX}{dataset}/"
        for key in sorted(store.keys(prefix)):
            if not key.endswith(".jsonl.gz"):
                continue
            m = api._WINDOW_KEY.search(key)
            if m:
                w_start = api._from_stamp(m.group(1))
                w_end = api._from_stamp(m.group(2)) - 1
                if w_end < start_ms or w_start > end_ms:
                    continue
            with gzip.GzipFile(fileobj=io.BytesIO(store.get(key))) as gz:
                for raw_line in gz:
                    rec = json.loads(raw_line)
                    if rec.get("status") != 200:
                        continue
                    sym = str(rec.get("params", {}).get("symbol", ""))
                    if not sym:
                        continue
                    for bar in json.loads(rec["body"]):
                        open_t = int(bar[0])
                        close_t = int(bar[6])
                        if open_t < start_ms or close_t > end_ms:
                            continue
                        rows.append(
                            (
                                sym,
                                open_t,
                                close_t,
                                float(bar[1]),
                                float(bar[2]),
                                float(bar[3]),
                                float(bar[4]),
                                float(bar[5]),
                                float(bar[7]),
                            )
                        )
                        if close_t > max_close_ms:
                            max_close_ms = close_t
    if not rows:
        return (
            pl.DataFrame(
                schema={
                    "symbol": pl.String,
                    "open_time": TIME,
                    "close_time": TIME,
                    "open": pl.Float64,
                    "high": pl.Float64,
                    "low": pl.Float64,
                    "close": pl.Float64,
                    "volume": pl.Float64,
                    "quote_volume": pl.Float64,
                }
            ),
            max_close_ms,
        )
    df = pl.DataFrame(
        rows,
        orient="row",
        schema={
            "symbol": pl.String,
            "open_ms": pl.Int64,
            "close_ms": pl.Int64,
            "open": pl.Float64,
            "high": pl.Float64,
            "low": pl.Float64,
            "close": pl.Float64,
            "volume": pl.Float64,
            "quote_volume": pl.Float64,
        },
    ).select(
        "symbol",
        pl.from_epoch("open_ms", time_unit="ms").dt.replace_time_zone("UTC").alias("open_time"),
        pl.from_epoch("close_ms", time_unit="ms").dt.replace_time_zone("UTC").alias("close_time"),
        "open",
        "high",
        "low",
        "close",
        "volume",
        "quote_volume",
    )
    return df, max_close_ms


def _infer_funding_intervals(raw_rows: list[tuple[str, int, float]]) -> pl.DataFrame:
    """Convert raw `(symbol, fundingTime_ms, fundingRate)` into `sqp` funding table."""
    schema = {
        "symbol": pl.String,
        "calc_time": TIME,
        "knowable_time": TIME,
        "funding_interval_hours": pl.Int64,
        "funding_rate": pl.Float64,
    }
    if not raw_rows:
        return pl.DataFrame(schema=schema)
    by_sym: dict[str, dict[int, float]] = {}
    for sym, t_ms, rate in raw_rows:
        if math.isfinite(rate):
            by_sym.setdefault(sym, {})[t_ms] = rate
    typed: list[tuple[str, int, int, float]] = []
    for sym, tmap in sorted(by_sym.items()):
        times = sorted(tmap)
        prev_t: int | None = None
        for t_ms in times:
            interval_h = 8
            if prev_t is not None:
                diff_h = round((t_ms - prev_t) / 3_600_000)
                if diff_h in _VALID_FUNDING_INTERVALS:
                    interval_h = int(diff_h)
            typed.append((sym, t_ms, interval_h, tmap[t_ms]))
            prev_t = t_ms
    return pl.DataFrame(
        typed,
        orient="row",
        schema={
            "symbol": pl.String,
            "calc_ms": pl.Int64,
            "funding_interval_hours": pl.Int64,
            "funding_rate": pl.Float64,
        },
    ).select(
        "symbol",
        pl.from_epoch("calc_ms", time_unit="ms").dt.replace_time_zone("UTC").alias("calc_time"),
        pl.from_epoch("calc_ms", time_unit="ms").dt.replace_time_zone("UTC").alias("knowable_time"),
        "funding_interval_hours",
        "funding_rate",
    )


def _load_raw_funding_from_store(
    store: Store, *, start_ms: int, end_ms: int
) -> tuple[list[tuple[str, int, float]], int]:
    rows: list[tuple[str, int, float]] = []
    max_t = start_ms - 1
    for dataset in ("funding", "shadow-funding"):
        prefix = f"{api.RAW_PREFIX}{dataset}/"
        for key in sorted(store.keys(prefix)):
            if not key.endswith(".jsonl.gz"):
                continue
            m = api._WINDOW_KEY.search(key)
            if m:
                w_start = api._from_stamp(m.group(1))
                w_end = api._from_stamp(m.group(2)) - 1
                if w_end < start_ms or w_start > end_ms:
                    continue
            with gzip.GzipFile(fileobj=io.BytesIO(store.get(key))) as gz:
                for raw_line in gz:
                    rec = json.loads(raw_line)
                    if rec.get("status") != 200:
                        continue
                    for item in json.loads(rec["body"]):
                        t_ms = int(item["fundingTime"])
                        if t_ms < start_ms or t_ms > end_ms:
                            continue
                        rows.append((str(item["symbol"]), t_ms, float(item["fundingRate"])))
                        if t_ms > max_t:
                            max_t = t_ms
    return rows, max_t


def _parse_lines_to_klines_df(lines_bytes: bytes) -> pl.DataFrame:
    rows: list[tuple[str, int, int, float, float, float, float, float, float]] = []
    with gzip.GzipFile(fileobj=io.BytesIO(lines_bytes)) as gz:
        for raw_line in gz:
            rec = json.loads(raw_line)
            if rec.get("status") != 200:
                continue
            sym = str(rec.get("params", {}).get("symbol", ""))
            if not sym:
                continue
            for bar in json.loads(rec["body"]):
                rows.append(
                    (
                        sym,
                        int(bar[0]),
                        int(bar[6]),
                        float(bar[1]),
                        float(bar[2]),
                        float(bar[3]),
                        float(bar[4]),
                        float(bar[5]),
                        float(bar[7]),
                    )
                )
    if not rows:
        return pl.DataFrame(
            schema={
                "symbol": pl.String,
                "open_time": TIME,
                "close_time": TIME,
                "open": pl.Float64,
                "high": pl.Float64,
                "low": pl.Float64,
                "close": pl.Float64,
                "volume": pl.Float64,
                "quote_volume": pl.Float64,
            }
        )
    return pl.DataFrame(
        rows,
        orient="row",
        schema={
            "symbol": pl.String,
            "open_ms": pl.Int64,
            "close_ms": pl.Int64,
            "open": pl.Float64,
            "high": pl.Float64,
            "low": pl.Float64,
            "close": pl.Float64,
            "volume": pl.Float64,
            "quote_volume": pl.Float64,
        },
    ).select(
        "symbol",
        pl.from_epoch("open_ms", time_unit="ms").dt.replace_time_zone("UTC").alias("open_time"),
        pl.from_epoch("close_ms", time_unit="ms").dt.replace_time_zone("UTC").alias("close_time"),
        "open",
        "high",
        "low",
        "close",
        "volume",
        "quote_volume",
    )


def _parse_lines_to_funding_rows(lines_bytes: bytes) -> list[tuple[str, int, float]]:
    rows: list[tuple[str, int, float]] = []
    with gzip.GzipFile(fileobj=io.BytesIO(lines_bytes)) as gz:
        for raw_line in gz:
            rec = json.loads(raw_line)
            if rec.get("status") != 200:
                continue
            for item in json.loads(rec["body"]):
                rows.append(
                    (str(item["symbol"]), int(item["fundingTime"]), float(item["fundingRate"]))
                )
    return rows


def load_shadow_history(store: Store) -> list[dict[str, object]]:
    """Load and SHA-256-verify all prior daily shadow records from append-only storage."""
    day_keys = sorted(k for k in store.keys(SHADOW_DAYS_PREFIX) if _DAY_KEY.match(k))
    records = [json.loads(store.get(k)) for k in day_keys]
    verify_shadow_chain(records)
    return records


# --- Live daily shadow runner (runs in Tokyo `asia-northeast1`) --------------


def run_daily_shadow(
    client: api.Client,
    store: Store,
    *,
    now_ms: int,
    limit_bytes: int,
    code_commit: str = "",
    external_delisting_notices: set[str] = frozenset(),
    depth_limit: int = DEFAULT_DEPTH_LIMIT,
) -> ShadowRunSummary:
    """Execute one daily G5 shadow cycle in Tokyo and append create-only records to GCS."""
    as_of_utc = datetime.fromtimestamp(now_ms / 1000, UTC)
    day_utc = as_of_utc.date()
    day_str = day_utc.isoformat()
    record_key = f"{SHADOW_DAYS_PREFIX}{day_str}.json"

    # Fail closed if prior hash chain was tampered; idempotent return if today already ran.
    prior_records = load_shadow_history(store)
    if store.exists(record_key):
        existing = json.loads(store.get(record_key))
        return ShadowRunSummary(
            day=day_str,
            is_rebalance_day=bool(existing["is_rebalance_day"]),
            code_commit=str(existing.get("code_commit", "")),
            record_key=record_key,
            record_hash=str(existing["hash"]),
            prev_hash=str(existing["prev_hash"]),
            symbols_total=0,
            frozen_holdings=len(existing["frozen_t0006"]["weights"]),
            risk_controlled_holdings=len(existing["risk_controlled"]["weights"]),
            risk_alert_count=len(existing["risk_controlled"]["risk_triggers"]),
            depth_symbols_recorded=len(existing.get("orderbook_depths", {})),
            depth_refused=0,
            already_existed=True,
        )

    status = api.probe(client)
    if status != 200:
        raise api.Unreachable(str(status))

    run_stamp = api.stamp(now_ms, "%Y%m%dT%H%M%SZ")
    writer = api.Writer(store, run_stamp, limit_bytes, sum(store.sizes().values()), code_commit)
    raw_report = api.Report()
    input_manifests: dict[str, str] = {}
    warnings: list[str] = []

    # 1. Live public `exchangeInfo` & full-market `bookTicker` (2 requests total).
    fetched_at = as_of_utc.isoformat(timespec="seconds").replace("+00:00", "Z")
    ex_reply = client.call("general", "/fapi/v1/exchangeInfo", {})
    if ex_reply.status != 200:
        raise api.NotFinal(f"/fapi/v1/exchangeInfo：{ex_reply.status}")
    ex_key = f"{api.RAW_PREFIX}shadow-exchange-info/{run_stamp}.jsonl.gz"
    ex_lines = api.Lines.of([api._line("/fapi/v1/exchangeInfo", {}, ex_reply, fetched_at)])
    writer.write("shadow-exchange-info", ex_key, ex_lines, {}, raw_report)
    if store.exists(api.manifest_key(ex_key)):
        input_manifests[ex_key] = json.loads(store.get(api.manifest_key(ex_key)))["sha256"]

    bt_reply, bt_lines = api.fetch_book_ticker(client, now=lambda: fetched_at)
    bt_key = f"{api.RAW_PREFIX}shadow-book-ticker/{run_stamp}.jsonl.gz"
    writer.write("shadow-book-ticker", bt_key, bt_lines, {}, raw_report)
    if store.exists(api.manifest_key(bt_key)):
        input_manifests[bt_key] = json.loads(store.get(api.manifest_key(bt_key)))["sha256"]

    contracts = parse_exchange_info(ex_reply.body)
    book_tickers = parse_book_ticker(bt_reply.body, fetched_at=fetched_at)
    symbols = sorted(contracts)

    # 2. Trailing 35d klines-30m & funding up to `day_utc 00:00:00Z` (GCS + Tokyo API tail).
    day_open_utc = datetime(day_utc.year, day_utc.month, day_utc.day, tzinfo=UTC)
    rebalance_utc = rebalance_timestamp_for_day(day_utc)
    day_end_ms = int(day_open_utc.timestamp() * 1000) - 1  # yesterday 23:59:59.999Z
    funding_end_ms = int(day_open_utc.timestamp() * 1000)  # include 00:00:00Z settlement
    lookback_start_ms = int(
        (day_open_utc - timedelta(days=HISTORY_LOOKBACK_DAYS)).timestamp() * 1000
    )

    k30_df, k30_max_ms = _load_raw_klines_30m_from_store(
        store, start_ms=lookback_start_ms, end_ms=day_end_ms
    )
    if k30_max_ms < day_end_ms:
        tail_start = max(lookback_start_ms, k30_max_ms + 1)
        # Align start to an exact hour boundary for clean window filenames.
        tail_start -= tail_start % api.HOUR_MS
        tail_window = api.Window(tail_start, day_end_ms)
        k_hist = api.HISTORIES[0]  # klines-30m
        k_lines, _ = api.fetch_per_symbol(
            client,
            k_hist.group,
            k_hist.path,
            k_hist.fixed,
            api.pieces(tail_window, k_hist),
            symbols,
            k_hist.time_of,
        )
        k_key = (
            f"{api.RAW_PREFIX}shadow-klines-30m/"
            f"{api.stamp(tail_window.start)}_{api.stamp(tail_window.end + 1)}.jsonl.gz"
        )
        writer.write(
            "shadow-klines-30m",
            k_key,
            k_lines,
            {"window": {"start": tail_window.start, "end": tail_window.end}},
            raw_report,
        )
        if store.exists(k_key):
            tail_df = _parse_lines_to_klines_df(store.get(k_key))
            k30_df = (
                pl.concat([k30_df, tail_df], how="vertical") if not tail_df.is_empty() else k30_df
            )
            if store.exists(api.manifest_key(k_key)):
                input_manifests[k_key] = json.loads(store.get(api.manifest_key(k_key)))["sha256"]

    fund_rows, fund_max_ms = _load_raw_funding_from_store(
        store, start_ms=lookback_start_ms, end_ms=funding_end_ms
    )
    if fund_max_ms < funding_end_ms:
        f_start = max(lookback_start_ms, fund_max_ms + 1)
        f_start -= f_start % api.HOUR_MS
        f_end_aligned = funding_end_ms + api.HOUR_MS - 1  # end of 00:00 hour for clean window
        f_window = api.Window(f_start, funding_end_ms)
        f_lines, _ = api.fetch_funding(client, f_window, symbols)
        f_key = (
            f"{api.RAW_PREFIX}shadow-funding/"
            f"{api.stamp(f_window.start)}_{api.stamp(f_end_aligned + 1)}.jsonl.gz"
        )
        writer.write(
            "shadow-funding",
            f_key,
            f_lines,
            {"window": {"start": f_window.start, "end": f_window.end}},
            raw_report,
        )
        if store.exists(f_key):
            fund_rows.extend(_parse_lines_to_funding_rows(store.get(f_key)))
            if store.exists(api.manifest_key(f_key)):
                input_manifests[f_key] = json.loads(store.get(api.manifest_key(f_key)))["sha256"]

    klines_1h, dropped_incomplete_hours = combine_30m_to_1h_klines_with_stats(k30_df)
    funding_df = _infer_funding_intervals(fund_rows)
    daily_vol = daily_quote_volume_table(klines_1h, as_of_utc=rebalance_utc)
    lagged_med = lagged_median_volume_at_day(daily_vol, day_utc)

    # 3. Frozen T-0006 signal on rebalance days + daily delisting risk check.
    is_reb = is_h0009_rebalance_day(day_utc)
    frozen_weights = (
        compute_h0009_frozen_weights(klines_1h, funding_df, rebalance_utc) if is_reb else {}
    )
    prev_record = prior_records[-1] if prior_records else None
    prev_frozen_syms = set(prev_record["frozen_t0006"]["weights"]) if prev_record else set()  # type: ignore[index,arg-type]
    prev_rc_syms = set(prev_record["risk_controlled"]["weights"]) if prev_record else set()  # type: ignore[index,arg-type]

    # Pre-check risk triggers to know which symbols need live top-20 orderbook depth today.
    pre_alerts = evaluate_daily_delisting_risk(
        sorted(prev_rc_syms | (set(frozen_weights) if is_reb else set())),
        as_of_utc=as_of_utc,
        contracts=contracts,
        daily_quote_volume=daily_vol,
        lagged_median_30d=lagged_med,
        external_delisting_notices=external_delisting_notices,
    )
    depth_targets = sorted(
        (prev_frozen_syms | prev_rc_syms | set(frozen_weights))
        if is_reb
        else {a.symbol for a in pre_alerts}
    )

    depth_snapshots: dict[str, DepthSnapshot] = {}
    depth_refused = 0
    if depth_targets:
        d_lines, d_bodies, depth_refused = api.fetch_orderbook_depth(
            client, depth_targets, limit=depth_limit, now=lambda: fetched_at
        )
        d_key = f"{api.RAW_PREFIX}shadow-orderbook-depth/{run_stamp}.jsonl.gz"
        writer.write(
            "shadow-orderbook-depth",
            d_key,
            d_lines,
            {"symbols": len(depth_targets), "limit": depth_limit, "refused": depth_refused},
            raw_report,
        )
        if store.exists(api.manifest_key(d_key)):
            input_manifests[d_key] = json.loads(store.get(api.manifest_key(d_key)))["sha256"]
        for sym, raw_body in d_bodies.items():
            depth_snapshots[sym] = parse_orderbook_depth(sym, raw_body, fetched_at=fetched_at)

    # 4. Mark prices & settled funding over (prev_as_of, rebalance_utc].
    mark_prices: dict[str, float] = {}
    if not klines_1h.is_empty():
        p_df = prices_at(klines_1h, [rebalance_utc], max_staleness=HOUR)
        for row in p_df.iter_rows(named=True):
            mark_prices[str(row["symbol"])] = float(row["price"])
    for sym, quote in book_tickers.items():
        if sym not in mark_prices and quote.valid and quote.mid_price is not None:
            mark_prices[sym] = quote.mid_price

    settled_funding: dict[str, float] = {}
    if prev_record is not None and not funding_df.is_empty():
        prev_day_dt = datetime.fromisoformat(f"{prev_record['day']}T00:00:00+00:00")
        curr_day_dt = day_open_utc
        period_fund = funding_df.filter(
            (pl.col("calc_time") > prev_day_dt) & (pl.col("calc_time") <= curr_day_dt)
        )
        if not period_fund.is_empty():
            agg = period_fund.group_by("symbol").agg((-pl.col("funding_rate").sum()).alias("carry"))
            for row in agg.iter_rows(named=True):
                settled_funding[str(row["symbol"])] = float(row["carry"])

    # 5. Advance dual-track shadow state and persist append-only JSON record.
    day_record = step_dual_track_shadow(
        prev_record,
        as_of_utc=as_of_utc,
        is_rebalance_day=is_reb,
        code_commit=code_commit,
        frozen_signal_weights=frozen_weights,
        contracts=contracts,
        daily_quote_volume=daily_vol,
        lagged_median_30d=lagged_med,
        curr_prices=mark_prices,
        settled_funding=settled_funding,
        book_tickers=book_tickers,
        depth_snapshots=depth_snapshots,
        input_manifests=input_manifests,
        external_delisting_notices=external_delisting_notices,
        dropped_incomplete_hours=dropped_incomplete_hours,
    )
    dq = day_record.get("data_quality", {})
    missing_marks = int(dq.get("tracked_missing_mark_prices", 0)) if isinstance(dq, dict) else 0
    record_bytes = json.dumps(day_record, sort_keys=True, ensure_ascii=False, indent=2).encode(
        "utf-8"
    )
    if writer.total_bytes + len(record_bytes) > limit_bytes:
        raise RuntimeError("写入影子记录将超出存储桶上限，已中止")
    try:
        store.put(record_key, record_bytes, content_type="application/json")
    except ObjectExists:
        return ShadowRunSummary(
            day=day_str,
            is_rebalance_day=is_reb,
            code_commit=code_commit,
            record_key=record_key,
            record_hash=str(day_record["hash"]),
            prev_hash=str(day_record["prev_hash"]),
            symbols_total=len(symbols),
            frozen_holdings=len(day_record["frozen_t0006"]["weights"]),  # type: ignore[index,arg-type]
            risk_controlled_holdings=len(day_record["risk_controlled"]["weights"]),  # type: ignore[index,arg-type]
            risk_alert_count=len(day_record["risk_controlled"]["risk_triggers"]),  # type: ignore[index,arg-type]
            depth_symbols_recorded=len(depth_snapshots),
            depth_refused=depth_refused,
            already_existed=True,
            dropped_incomplete_hours=dropped_incomplete_hours,
            missing_mark_prices=missing_marks,
        )
    if raw_report.failed:
        warnings.extend(raw_report.failed)

    return ShadowRunSummary(
        day=day_str,
        is_rebalance_day=is_reb,
        code_commit=code_commit,
        record_key=record_key,
        record_hash=str(day_record["hash"]),
        prev_hash=str(day_record["prev_hash"]),
        symbols_total=len(symbols),
        frozen_holdings=len(day_record["frozen_t0006"]["weights"]),  # type: ignore[index,arg-type]
        risk_controlled_holdings=len(day_record["risk_controlled"]["weights"]),  # type: ignore[index,arg-type]
        risk_alert_count=len(day_record["risk_controlled"]["risk_triggers"]),  # type: ignore[index,arg-type]
        depth_symbols_recorded=len(depth_snapshots),
        depth_refused=depth_refused,
        raw_written=tuple(raw_report.written),
        warnings=tuple(warnings),
        dropped_incomplete_hours=dropped_incomplete_hours,
        missing_mark_prices=missing_marks,
    )


# --- Post-hoc Binance Vision `bookDepth` cross-verification (Decision 0046 §5)


def parse_vision_book_depth_csv(csv_bytes: bytes) -> dict[datetime, dict[int, float]]:
    """Parse a Binance Vision daily `bookDepth` CSV (`timestamp,percentage,depth,notional`).

    Returns `{timestamp_utc: {percentage_int: notional_usd}}` for percentage bands
    (typically `-5..-1` bids and `+1..+5` asks).
    """
    text = csv_bytes.decode("utf-8", errors="replace")
    reader = csv.reader(io.StringIO(text))
    by_ts: dict[datetime, dict[int, float]] = {}
    for row in reader:
        if len(row) < 4:
            continue
        ts_raw = row[0].strip()
        if not ts_raw or ts_raw.lower() == "timestamp":
            continue
        try:
            ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            pct = round(float(row[1]))
            notional = float(row[3])
        except ValueError:
            continue
        if math.isfinite(notional) and notional >= 0.0:
            by_ts.setdefault(ts, {})[pct] = notional
    return by_ts


def _extract_single_csv_from_zip(zip_bytes: bytes) -> bytes:
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = zf.namelist()
        if len(names) != 1:
            raise ValueError(f"bookDepth 归档应只含 1 个 CSV，实际 {len(names)} 个")
        return zf.read(names[0])


DEPTH_RATIO_MIN = 0.5
DEPTH_RATIO_MAX = 2.0


def _depth_ratio(tokyo_val: float, vision_val: float) -> float | None:
    if vision_val <= 0.0:
        return 1.0 if (tokyo_val == 0.0 and vision_val == 0.0) else None
    return tokyo_val / vision_val


def _side_depth_ok(
    ratio: float | None,
    *,
    covered: bool,
    min_ratio: float,
    max_ratio: float,
) -> bool:
    if ratio is None:
        return False
    if covered:
        return min_ratio <= ratio <= max_ratio
    return ratio <= max_ratio


def verify_depth_against_vision(
    tokyo_depths: dict[str, DepthSnapshot],
    vision_csv_by_symbol: dict[str, bytes | None],
    *,
    day_str: str,
    max_time_gap_minutes: float = 15.0,
    min_depth_ratio: float = DEPTH_RATIO_MIN,
    max_depth_ratio: float = DEPTH_RATIO_MAX,
    non_trading_reasons: dict[str, str] | None = None,
    confirmed_404_symbols: set[str] | frozenset[str] | None = None,
) -> list[DepthCrossCheck]:
    """Cross-verify Tokyo live top-20 depth against Binance Vision daily `bookDepth` CSVs.

    Checks both timestamp alignment (`<= max_time_gap_minutes`) and cumulative `±1%`
    orderbook depth consistency (Decision 0048, Decision 0049 / N6, Decision 0050, Decision 0057):
    - When both sides cover `±1%` (`covers_bid_1pct` and `covers_ask_1pct`), both
      `tokyo / vision` ratios must lie in `[min_depth_ratio, max_depth_ratio]` (default
      `[0.5, 2.0]`) to be `ok`; otherwise status is `depth_mismatch`.
    - When either side does not cover `±1%` (the norm on liquid tight-tick contracts where
      top-20 spans `< 0.2%`), all 20 levels on that uncovered side lie strictly inside
      `±1%`, so `tokyo_1pct_depth <= vision_1pct_notional * max_depth_ratio` must still hold
      (while any covered side still enforces `[min_depth_ratio, max_depth_ratio]`). Violating
      the bound yields `depth_mismatch`; satisfying it yields `bound_ok`.
    - Quantitative limitation (Decision 0050): `bound_ok` is a one-sided upper bound whose
      minimum detectable inflation factor is approximately `max_depth_ratio / top20_share`
      (where `top20_share = tokyo_top20_usd / vision_1pct_usd`, e.g., ~84x on BTC where
      top-20 is ~2.4% of `±1%` depth, ~10x on thinner contracts at 20% share). It catches
      gross over-reporting only, NOT under-reporting; exact top-of-book bid/ask accuracy is
      verified by `verify_bbo_against_agg_trades` (N6(c)).
    - Snapshots missing `bid_depth_1pct_usd` / `ask_depth_1pct_usd` (crossed or empty books,
      or pre-B2 records) yield `levels_insufficient` (hard failure exit 1 under N7).
    - Double-proof delisting exclusion (Decision 0057): ONLY when a symbol is proven
      non-trading/delisted via `non_trading_reasons` AND Binance Vision explicitly returns
      HTTP 404 for `bookDepth` on `day_str` (`csv_bytes is None` and
      `sym in confirmed_404_symbols`), status is `non_trading_delisted`. Transient
      network/5xx/timeout errors fail closed as `missing_vision_archive`.
    """
    nt_map = non_trading_reasons or {}
    confirmed_404 = confirmed_404_symbols or frozenset()
    results: list[DepthCrossCheck] = []
    for sym in sorted(tokyo_depths):
        snap = tokyo_depths[sym]
        target_ts = datetime.fromisoformat(snap.fetched_at.replace("Z", "+00:00"))
        csv_bytes = vision_csv_by_symbol.get(sym)
        if csv_bytes is None:
            nt_reason = nt_map.get(sym)
            if nt_reason is not None and sym in confirmed_404:
                results.append(
                    DepthCrossCheck(
                        symbol=sym,
                        day=day_str,
                        tokyo_fetched_at=snap.fetched_at,
                        vision_nearest_ts=None,
                        time_gap_minutes=None,
                        tokyo_bid_depth_usd=snap.bid_depth_usd,
                        tokyo_ask_depth_usd=snap.ask_depth_usd,
                        tokyo_bid_1pct_depth_usd=snap.bid_depth_1pct_usd,
                        tokyo_ask_1pct_depth_usd=snap.ask_depth_1pct_usd,
                        vision_bid_1pct_notional_usd=None,
                        vision_ask_1pct_notional_usd=None,
                        bid_1pct_ratio=None,
                        ask_1pct_ratio=None,
                        status="non_trading_delisted",
                        detail=(
                            f"合约已非交易/下架（{nt_reason}），且 Binance Vision 明确返回 "
                            "HTTP 404 无当日 bookDepth 归档，跳过深度核验"
                        ),
                    )
                )
                continue
            results.append(
                DepthCrossCheck(
                    symbol=sym,
                    day=day_str,
                    tokyo_fetched_at=snap.fetched_at,
                    vision_nearest_ts=None,
                    time_gap_minutes=None,
                    tokyo_bid_depth_usd=snap.bid_depth_usd,
                    tokyo_ask_depth_usd=snap.ask_depth_usd,
                    tokyo_bid_1pct_depth_usd=snap.bid_depth_1pct_usd,
                    tokyo_ask_1pct_depth_usd=snap.ask_depth_1pct_usd,
                    vision_bid_1pct_notional_usd=None,
                    vision_ask_1pct_notional_usd=None,
                    bid_1pct_ratio=None,
                    ask_1pct_ratio=None,
                    status="missing_vision_archive",
                    detail="Binance Vision 公开归档中缺少该合约当日 bookDepth 文件",
                )
            )
            continue
        parsed = parse_vision_book_depth_csv(csv_bytes)
        if not parsed:
            results.append(
                DepthCrossCheck(
                    symbol=sym,
                    day=day_str,
                    tokyo_fetched_at=snap.fetched_at,
                    vision_nearest_ts=None,
                    time_gap_minutes=None,
                    tokyo_bid_depth_usd=snap.bid_depth_usd,
                    tokyo_ask_depth_usd=snap.ask_depth_usd,
                    tokyo_bid_1pct_depth_usd=snap.bid_depth_1pct_usd,
                    tokyo_ask_1pct_depth_usd=snap.ask_depth_1pct_usd,
                    vision_bid_1pct_notional_usd=None,
                    vision_ask_1pct_notional_usd=None,
                    bid_1pct_ratio=None,
                    ask_1pct_ratio=None,
                    status="parse_error",
                    detail="bookDepth CSV 未解析到任何有效深度行",
                )
            )
            continue
        nearest_ts = min(parsed, key=lambda ts: abs((ts - target_ts).total_seconds()))
        gap_min = abs((nearest_ts - target_ts).total_seconds()) / 60.0
        bands = parsed[nearest_ts]
        v_bid_1 = bands.get(-1)
        v_ask_1 = bands.get(1)
        bid_ratio: float | None = None
        ask_ratio: float | None = None
        status: DepthCheckStatus
        if gap_min > max_time_gap_minutes:
            status = "stale_timestamp"
            detail = (
                f"最近公开深度快照相差 {gap_min:.1f} 分钟（超过 {max_time_gap_minutes:g} 分钟阈值）"
            )
        elif v_bid_1 is None or v_ask_1 is None:
            status = "parse_error"
            detail = "bookDepth CSV 最近快照缺少 -1% 或 +1% 深度档位"
        elif snap.bid_depth_1pct_usd is None or snap.ask_depth_1pct_usd is None:
            status = "levels_insufficient"
            detail = "东京盘口快照缺少 ±1% 累计深度字段（旧格式或异常盘口），无法做数值比对"
        else:
            bid_ratio = _depth_ratio(snap.bid_depth_1pct_usd, v_bid_1)
            ask_ratio = _depth_ratio(snap.ask_depth_1pct_usd, v_ask_1)
            both_covered = snap.covers_bid_1pct and snap.covers_ask_1pct
            bid_ok = _side_depth_ok(
                bid_ratio,
                covered=snap.covers_bid_1pct,
                min_ratio=min_depth_ratio,
                max_ratio=max_depth_ratio,
            )
            ask_ok = _side_depth_ok(
                ask_ratio,
                covered=snap.covers_ask_1pct,
                min_ratio=min_depth_ratio,
                max_ratio=max_depth_ratio,
            )
            if not (bid_ok and ask_ok):
                status = "depth_mismatch"
                if both_covered:
                    detail = (
                        "东京 ±1% 深度与 Vision bookDepth 偏差超限"
                        f"（允许比值 [{min_depth_ratio:g}, {max_depth_ratio:g}]）"
                    )
                else:
                    detail = (
                        "东京前 20 档深度违反 Vision bookDepth 单侧上界或覆盖侧比值约束"
                        f"（上界倍率 ≤ {max_depth_ratio:g}）"
                    )
            elif both_covered:
                status = "ok"
                detail = (
                    "东京实测盘口与 Binance Vision bookDepth 时间对齐及双侧 ±1% 深度一致性核验通过"
                )
            else:
                status = "bound_ok"
                detail = (
                    "东京前 20 档未完整覆盖 ±1%，已通过单侧上界核验"
                    f"（比值 ≤ {max_depth_ratio:g}；注：仅防偏大错误）"
                )
        results.append(
            DepthCrossCheck(
                symbol=sym,
                day=day_str,
                tokyo_fetched_at=snap.fetched_at,
                vision_nearest_ts=nearest_ts.isoformat().replace("+00:00", "Z"),
                time_gap_minutes=rounded(gap_min),
                tokyo_bid_depth_usd=snap.bid_depth_usd,
                tokyo_ask_depth_usd=snap.ask_depth_usd,
                tokyo_bid_1pct_depth_usd=snap.bid_depth_1pct_usd,
                tokyo_ask_1pct_depth_usd=snap.ask_depth_1pct_usd,
                vision_bid_1pct_notional_usd=rounded(v_bid_1) if v_bid_1 is not None else None,
                vision_ask_1pct_notional_usd=rounded(v_ask_1) if v_ask_1 is not None else None,
                bid_1pct_ratio=rounded(bid_ratio) if bid_ratio is not None else None,
                ask_1pct_ratio=rounded(ask_ratio) if ask_ratio is not None else None,
                status=status,
                detail=detail,
            )
        )
    return results


# --- Post-hoc Binance Vision `aggTrades` & `1m klines` BBO verification (N6c, N9, N10)


@dataclass(frozen=True)
class AggTradeRow:
    agg_trade_id: int
    price: float
    quantity: float
    transact_time_ms: int
    is_buyer_maker: bool


@dataclass(frozen=True)
class AggScanResult:
    valid_rows: int
    window_rows: list[AggTradeRow]
    tick_size: float | None
    ref_price: float | None
    agg_sigma_1s_bps: float | None


def _median_float(values: list[float]) -> float | None:
    if not values:
        return None
    s = sorted(values)
    n = len(s)
    mid = n // 2
    return s[mid] if n % 2 == 1 else 0.5 * (s[mid - 1] + s[mid])


def _sig_decimal_places(raw_price: str) -> int:
    s = raw_price.strip()
    if "." not in s:
        return 0
    frac = s.split(".", 1)[1].rstrip("0")
    return len(frac)


def _infer_exogenous_tick_size(
    distinct_prices: set[float],
    max_sig_decimals: int,
    ref_price: float | None,
) -> float | None:
    """Infer contract tick size strictly from public `aggTrades` prices (zero Tokyo input)."""
    if ref_price is None or not math.isfinite(ref_price) or ref_price <= 0.0:
        return None
    decimal_unit = 10.0 ** (-max_sig_decimals) if max_sig_decimals > 0 else None
    if len(distinct_prices) >= 10:
        ps = sorted(distinct_prices)
        eps = 1e-12 * max(1.0, ref_price)
        diffs = [ps[i + 1] - ps[i] for i in range(len(ps) - 1) if ps[i + 1] - ps[i] > eps]
        if diffs:
            step = min(diffs)
            if decimal_unit is not None:
                step = max(step, decimal_unit)
            if step <= 0.01 * ref_price:
                return step
    return decimal_unit


def _sigma_1s_from_sec_prices(sec_last_price: dict[int, float]) -> float | None:
    """Estimate exogenous 1-second volatility (bps) from public pre-snapshot trade prices."""
    if len(sec_last_price) < 11:
        return None
    ordered = sorted(sec_last_price.items())
    norm_rets: list[float] = []
    for i in range(1, len(ordered)):
        t0, p0 = ordered[i - 1]
        t1, p1 = ordered[i]
        dt_s = t1 - t0
        if 1 <= dt_s <= 60 and p0 > 0.0 and p1 > 0.0:
            norm_rets.append(math.log(p1 / p0) / math.sqrt(float(dt_s)))
    if len(norm_rets) < 10:
        return None
    mean_r = sum(norm_rets) / len(norm_rets)
    var = sum((r - mean_r) ** 2 for r in norm_rets) / (len(norm_rets) - 1)
    sigma_bps = math.sqrt(max(0.0, var)) * 10_000.0
    return max(MIN_SIGMA_1S_BPS, sigma_bps)


def parse_vision_1m_klines_sigma_1s_bps(
    raw_bytes_list: list[bytes],
    *,
    anchor_ms: int,
    lookback_ms: int = 3_600_000,
) -> float | None:
    """Estimate exogenous 1-second volatility (bps) from pre-snapshot public Vision 1m klines.

    Strictly causal: only uses closed 1m bars with `open_time >= anchor_ms - lookback_ms`
    and `close_time <= anchor_ms`. Returns `None` if fewer than 5 consecutive 1m returns exist.
    """
    start_ms = anchor_ms - lookback_ms
    bars: dict[int, float] = {}

    def _scan_klines(text_stream: io.TextIOBase) -> None:
        reader = csv.reader(text_stream)
        for row in reader:
            if len(row) < 7:
                continue
            open_raw = row[0].strip()
            close_time_raw = row[6].strip()
            if not (open_raw.isdigit() and close_time_raw.isdigit()):
                continue
            try:
                open_t = int(open_raw)
                close_p = float(row[4])
                close_t = int(close_time_raw)
            except ValueError:
                continue
            if open_t > 10**14:
                open_t //= 1000
            if close_t > 10**14:
                close_t //= 1000
            if not (math.isfinite(close_p) and close_p > 0.0):
                continue
            if open_t >= start_ms and close_t <= anchor_ms:
                bars[open_t] = close_p

    for raw_bytes in raw_bytes_list:
        if not raw_bytes:
            continue
        try:
            if raw_bytes[:2] == b"PK":
                with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                    names = zf.namelist()
                    if len(names) != 1:
                        continue
                    with (
                        zf.open(names[0]) as raw_fp,
                        io.TextIOWrapper(raw_fp, encoding="utf-8", errors="replace") as txt_fp,
                    ):
                        _scan_klines(txt_fp)
            else:
                with io.TextIOWrapper(
                    io.BytesIO(raw_bytes), encoding="utf-8", errors="replace"
                ) as txt_fp:
                    _scan_klines(txt_fp)
        except (zipfile.BadZipFile, zlib.error, EOFError, OSError, ValueError):
            continue

    if len(bars) < 6:
        return None
    ordered = sorted(bars.items())
    rets: list[float] = []
    for i in range(1, len(ordered)):
        t0, c0 = ordered[i - 1]
        t1, c1 = ordered[i]
        if t1 - t0 == 60_000 and c0 > 0.0 and c1 > 0.0:
            rets.append(math.log(c1 / c0))
    if len(rets) < 5:
        return None
    mean_r = sum(rets) / len(rets)
    var = sum((r - mean_r) ** 2 for r in rets) / (len(rets) - 1)
    sigma_1m = math.sqrt(max(0.0, var))
    return max(MIN_SIGMA_1S_BPS, (sigma_1m / math.sqrt(60.0)) * 10_000.0)


def scan_agg_trades_exogenous(
    raw_bytes: bytes,
    *,
    min_center_ms: int,
    max_center_ms: int,
    max_window_ms: int = AGG_WINDOWS_MS[-1],
) -> AggScanResult:
    """Single-pass O(1)-memory scan of Binance Vision `aggTrades` ZIP/CSV (N6c, N9, N10).

    - Collects all trades in `[min_center_ms - max_window_ms, max_center_ms + max_window_ms]`.
    - Stops early past `max_center_ms + max_window_ms + 60_000`.
    - Extracts strictly exogenous `tick_size`, `ref_price`, and fallback `agg_sigma_1s_bps`.
    - Catches corrupt/truncated ZIP/zlib/CSV streams (`BadZipFile`, `zlib.error`, `EOFError`,
      `csv.Error`) fail-closed as `valid_rows == 0` so a corrupt file never aborts sibling symbols.
    """
    if not raw_bytes:
        return AggScanResult(0, [], None, None, None)
    start_ms = min_center_ms - max_window_ms
    end_ms = max_center_ms + max_window_ms
    early_stop_ms = end_ms + 60_000
    sigma_start_ms = min_center_ms - 3_600_000
    valid_rows = 0
    in_window: list[AggTradeRow] = []
    distinct_prices: set[float] = set()
    max_sig_decimals = 0
    sec_last_price: dict[int, float] = {}

    def _scan(text_stream: io.TextIOBase) -> None:
        nonlocal valid_rows, max_sig_decimals
        reader = csv.reader(text_stream)
        for row in reader:
            if len(row) < 7:
                continue
            first = row[0].strip()
            if not first or not first.isdigit():
                continue
            ibm_raw = row[6].strip().lower()
            if ibm_raw not in ("true", "false"):
                continue
            price_str = row[1].strip()
            try:
                agg_id = int(first)
                price = float(price_str)
                qty = float(row[2])
                ts_raw = int(row[5])
            except ValueError:
                continue
            if not (math.isfinite(price) and price > 0.0 and math.isfinite(qty) and qty >= 0.0):
                continue
            ts_ms = ts_raw // 1000 if ts_raw > 10**14 else ts_raw
            if ts_ms <= 0:
                continue
            valid_rows += 1
            dec = _sig_decimal_places(price_str)
            if dec > max_sig_decimals:
                max_sig_decimals = dec
            if len(distinct_prices) < 5_000:
                distinct_prices.add(price)
            if sigma_start_ms <= ts_ms <= max_center_ms:
                sec_last_price[ts_ms // 1000] = price
            if start_ms <= ts_ms <= end_ms:
                in_window.append(
                    AggTradeRow(
                        agg_trade_id=agg_id,
                        price=price,
                        quantity=qty,
                        transact_time_ms=ts_ms,
                        is_buyer_maker=(ibm_raw == "true"),
                    )
                )
            elif ts_ms > early_stop_ms and ts_ms < 4_000_000_000_000:
                break

    try:
        if raw_bytes[:2] == b"PK":
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                names = zf.namelist()
                if len(names) != 1:
                    return AggScanResult(0, [], None, None, None)
                with (
                    zf.open(names[0]) as raw_fp,
                    io.TextIOWrapper(raw_fp, encoding="utf-8", errors="replace") as txt_fp,
                ):
                    _scan(txt_fp)
        else:
            with io.TextIOWrapper(
                io.BytesIO(raw_bytes), encoding="utf-8", errors="replace"
            ) as txt_fp:
                _scan(txt_fp)
    except (zipfile.BadZipFile, zlib.error, EOFError, OSError, ValueError, csv.Error):
        return AggScanResult(0, [], None, None, None)

    ref_price = (
        _median_float([t.price for t in in_window])
        if in_window
        else _median_float(list(distinct_prices))
    )
    tick_size = _infer_exogenous_tick_size(distinct_prices, max_sig_decimals, ref_price)
    agg_sigma = _sigma_1s_from_sec_prices(sec_last_price)
    return AggScanResult(
        valid_rows=valid_rows,
        window_rows=in_window,
        tick_size=tick_size,
        ref_price=ref_price,
        agg_sigma_1s_bps=agg_sigma,
    )


def extract_agg_trades_in_window(
    raw_bytes: bytes,
    *,
    center_ms: int,
    window_ms: int = DEFAULT_AGG_WINDOW_MS,
) -> tuple[int, list[AggTradeRow]]:
    """Stream a Binance Vision daily UM `aggTrades` ZIP or CSV and collect rows in `[E-w, E+w]`.

    Delegates to `scan_agg_trades_exogenous` with O(1) streaming decompression and fail-closed
    handling of truncated/corrupted archives. Returns `(valid_rows_seen, rows_in_window)`.
    """
    res = scan_agg_trades_exogenous(
        raw_bytes,
        min_center_ms=center_ms,
        max_center_ms=center_ms,
        max_window_ms=window_ms,
    )
    return res.valid_rows, res.window_rows


def compute_exogenous_bbo_tol_bps(
    *,
    dt_ms: int,
    tick_bps: float,
    sigma_1s_bps: float,
) -> float:
    """N9(2) exogenous single-trade BBO tolerance (bps):
    `max(2 * tick_bps, 4 * max(sigma_1s_bps, 0.2) * sqrt(max(|Δt|, 0.05)))`.
    """
    dt_sec = max(abs(dt_ms) / 1000.0, MIN_TOL_DT_SECONDS)
    eff_sigma = max(sigma_1s_bps, MIN_SIGMA_1S_BPS)
    return max(2.0 * max(0.0, tick_bps), SIGMA_TOL_MULTIPLIER * eff_sigma * math.sqrt(dt_sec))


def book_quote_to_bbo_snapshot(quote: BookQuote) -> DepthSnapshot:
    """Adapt a daily tracked `BookQuote` (`live_quotes`) for `aggTrades` BBO verification (N10)."""
    return DepthSnapshot(
        symbol=quote.symbol,
        fetched_at=quote.fetched_at,
        best_bid=quote.bid_price,
        best_ask=quote.ask_price,
        mid_price=quote.mid_price,
        top_half_spread_bps=quote.half_spread_bps,
        bid_depth_usd=quote.top_bid_notional_usd or 0.0,
        ask_depth_usd=quote.top_ask_notional_usd or 0.0,
        levels_bid=1 if quote.bid_price is not None else 0,
        levels_ask=1 if quote.ask_price is not None else 0,
        sweep_half_spread_bps={},
        event_time_ms=quote.quote_time_ms,
    )


def _resolve_agg_windows(
    window_ms: int | None,
    windows_ms: tuple[int, ...] | None,
) -> tuple[int, ...]:
    if windows_ms is not None:
        cleaned = tuple(sorted({int(w) for w in windows_ms if int(w) > 0}))
        if not cleaned:
            raise ValueError("windows_ms 至少包含一个正毫秒窗口")
        return cleaned
    if window_ms is not None:
        if window_ms <= 0:
            raise ValueError("window_ms 必须大于 0")
        return (int(window_ms),)
    return AGG_WINDOWS_MS


def verify_bbo_against_agg_trades(
    tokyo_depths: dict[str, DepthSnapshot],
    agg_bytes_by_symbol: dict[str, bytes | None],
    *,
    day_str: str,
    window_ms: int | None = None,
    windows_ms: tuple[int, ...] | None = None,
    tolerance_bps: float | None = None,
    sigma_1s_by_symbol: dict[str, float | None] | None = None,
    source: Literal["orderbook_depth", "live_quote"] = "orderbook_depth",
    pre_scanned_by_symbol: dict[str, AggScanResult] | None = None,
    non_trading_reasons: dict[str, str] | None = None,
    confirmed_404_symbols: set[str] | frozenset[str] | None = None,
) -> list[BboCrossCheck]:
    """Cross-verify Tokyo `(best_bid, best_ask)` against Binance Vision daily `aggTrades`.

    Upgraded under Decision 0051 (N9 + N10) and Decision 0057:
    - **Progressive window expansion (N10)**: defaults to `±2s -> ±10s -> ±60s`, expanding only
      when one or both sides lack trades in the narrower window. Passing an explicit `window_ms`
      restricts the check to that single radius.
    - **Exogenous single-trade tolerance (N9 #2)**: when `tolerance_bps is None` (default),
      uses `max(2 * tick_bps, 4 * sigma_1s_bps * sqrt(max(|Δt|, 0.05)))`, where `tick_bps` and
      `sigma_1s_bps` come strictly from public Vision data (`1m klines` -> `aggTrades` -> 0.5 bps
      fallback) and NEVER from the Tokyo snapshot under test.
    - **Strict HTTP 404 delisting exclusion (Decision 0057)**: ONLY when a symbol has explicit
      positive non-trading exchangeInfo proof (`non_trading_reasons`) AND Binance Vision
      explicitly confirms archive absence via HTTP 404 (`raw_agg is None`, no `pre_scanned`,
      and `sym in confirmed_404_symbols`), status is `non_trading_delisted`. Whenever an
      `aggTrades` archive exists (even if temporarily quiet/illiquid, partial, or mixed-day)
      or any transient 5xx/429/timeout/network error occurs, the symbol stays active under
      full `invalid_bbo` / `parse_error` / BBO verification (fail-closed).
    - **Invalid/crossed Tokyo BBO** is checked FIRST for all active contracts so a broken
      recording never hides behind a missing Vision archive.
    """
    win_seq = _resolve_agg_windows(window_ms, windows_ms)
    max_win = win_seq[-1]
    sigma_map = sigma_1s_by_symbol or {}
    prescanned = pre_scanned_by_symbol or {}
    nt_map = non_trading_reasons or {}
    confirmed_404 = confirmed_404_symbols or frozenset()
    results: list[BboCrossCheck] = []

    for sym in sorted(tokyo_depths):
        snap = tokyo_depths[sym]
        fetched_ms = int(
            datetime.fromisoformat(snap.fetched_at.replace("Z", "+00:00")).timestamp() * 1000
        )
        if snap.event_time_ms is not None and snap.event_time_ms > 0:
            anchor_ms = snap.event_time_ms
            anchor_src: Literal["event_time_ms", "quote_time_ms", "fetched_at"] = (
                "quote_time_ms" if source == "live_quote" else "event_time_ms"
            )
        else:
            anchor_ms = fetched_ms
            anchor_src = "fetched_at"

        base_tol_report = (
            float(tolerance_bps)
            if tolerance_bps is not None
            else compute_exogenous_bbo_tol_bps(
                dt_ms=0, tick_bps=0.0, sigma_1s_bps=DEFAULT_FALLBACK_SIGMA_1S_BPS
            )
        )
        base_sigma_src: Literal["vision_1m_klines", "agg_trades", "fallback", "fixed"] = (
            "fixed" if tolerance_bps is not None else "fallback"
        )

        raw_agg = agg_bytes_by_symbol.get(sym)
        precomputed_scan: AggScanResult | None = prescanned.get(sym)
        nt_reason = nt_map.get(sym)
        if (
            nt_reason is not None
            and raw_agg is None
            and precomputed_scan is None
            and sym in confirmed_404
        ):
            results.append(
                BboCrossCheck(
                    symbol=sym,
                    day=day_str,
                    anchor_time_ms=anchor_ms,
                    anchor_source=anchor_src,
                    window_ms=max_win,
                    tolerance_bps=rounded(base_tol_report) or base_tol_report,
                    tokyo_best_bid=snap.best_bid,
                    tokyo_best_ask=snap.best_ask,
                    tokyo_top_half_spread_bps=snap.top_half_spread_bps,
                    nearest_buy_price=None,
                    nearest_buy_gap_ms=None,
                    buy_vs_ask_bps=None,
                    nearest_sell_price=None,
                    nearest_sell_gap_ms=None,
                    sell_vs_bid_bps=None,
                    agg_implied_half_spread_bps=None,
                    window_trade_count=0,
                    status="non_trading_delisted",
                    detail=(
                        f"合约已非交易/下架（{nt_reason}），"
                        "且 Binance Vision 明确返回 HTTP 404 无当日公开归档，不计入有效 BBO 样本"
                    ),
                    source=source,
                    sigma_source=base_sigma_src,
                )
            )
            continue

        if (
            snap.best_bid is None
            or snap.best_ask is None
            or not (math.isfinite(snap.best_bid) and math.isfinite(snap.best_ask))
            or snap.best_bid <= 0.0
            or snap.best_ask <= 0.0
            or snap.best_bid > snap.best_ask
        ):
            results.append(
                BboCrossCheck(
                    symbol=sym,
                    day=day_str,
                    anchor_time_ms=anchor_ms,
                    anchor_source=anchor_src,
                    window_ms=win_seq[0],
                    tolerance_bps=rounded(base_tol_report) or base_tol_report,
                    tokyo_best_bid=snap.best_bid,
                    tokyo_best_ask=snap.best_ask,
                    tokyo_top_half_spread_bps=snap.top_half_spread_bps,
                    nearest_buy_price=None,
                    nearest_buy_gap_ms=None,
                    buy_vs_ask_bps=None,
                    nearest_sell_price=None,
                    nearest_sell_gap_ms=None,
                    sell_vs_bid_bps=None,
                    agg_implied_half_spread_bps=None,
                    window_trade_count=0,
                    status="invalid_bbo",
                    detail="东京快照买一/卖一缺失、非正或倒挂（录制异常）",
                    source=source,
                    sigma_source=base_sigma_src,
                )
            )
            continue

        if raw_agg is None and precomputed_scan is None:
            results.append(
                BboCrossCheck(
                    symbol=sym,
                    day=day_str,
                    anchor_time_ms=anchor_ms,
                    anchor_source=anchor_src,
                    window_ms=max_win,
                    tolerance_bps=rounded(base_tol_report) or base_tol_report,
                    tokyo_best_bid=snap.best_bid,
                    tokyo_best_ask=snap.best_ask,
                    tokyo_top_half_spread_bps=snap.top_half_spread_bps,
                    nearest_buy_price=None,
                    nearest_buy_gap_ms=None,
                    buy_vs_ask_bps=None,
                    nearest_sell_price=None,
                    nearest_sell_gap_ms=None,
                    sell_vs_bid_bps=None,
                    agg_implied_half_spread_bps=None,
                    window_trade_count=0,
                    status="missing_agg_archive",
                    detail="Binance Vision 公开归档中缺少该合约当日 aggTrades 文件",
                    source=source,
                    sigma_source=base_sigma_src,
                )
            )
            continue

        scan = (
            precomputed_scan
            if precomputed_scan is not None
            else scan_agg_trades_exogenous(
                raw_agg or b"",
                min_center_ms=anchor_ms,
                max_center_ms=anchor_ms,
                max_window_ms=max_win,
            )
        )
        if scan.valid_rows == 0:
            results.append(
                BboCrossCheck(
                    symbol=sym,
                    day=day_str,
                    anchor_time_ms=anchor_ms,
                    anchor_source=anchor_src,
                    window_ms=max_win,
                    tolerance_bps=rounded(base_tol_report) or base_tol_report,
                    tokyo_best_bid=snap.best_bid,
                    tokyo_best_ask=snap.best_ask,
                    tokyo_top_half_spread_bps=snap.top_half_spread_bps,
                    nearest_buy_price=None,
                    nearest_buy_gap_ms=None,
                    buy_vs_ask_bps=None,
                    nearest_sell_price=None,
                    nearest_sell_gap_ms=None,
                    sell_vs_bid_bps=None,
                    agg_implied_half_spread_bps=None,
                    window_trade_count=0,
                    status="parse_error",
                    detail="aggTrades 归档损坏或未解析到任何有效成交行",
                    source=source,
                    sigma_source=base_sigma_src,
                )
            )
            continue

        # Progressive window search: stop at the narrowest window containing BOTH sides.
        used_window_ms = win_seq[-1]
        used_rows: list[AggTradeRow] = []
        nearest_buy: AggTradeRow | None = None
        nearest_sell: AggTradeRow | None = None
        for w in win_seq:
            w_rows = [t for t in scan.window_rows if abs(t.transact_time_ms - anchor_ms) <= w]
            buys = [t for t in w_rows if not t.is_buyer_maker]
            sells = [t for t in w_rows if t.is_buyer_maker]
            cand_buy = (
                min(buys, key=lambda t: (abs(t.transact_time_ms - anchor_ms), t.agg_trade_id))
                if buys
                else None
            )
            cand_sell = (
                min(sells, key=lambda t: (abs(t.transact_time_ms - anchor_ms), t.agg_trade_id))
                if sells
                else None
            )
            used_window_ms = w
            used_rows = w_rows
            nearest_buy = cand_buy
            nearest_sell = cand_sell
            if nearest_buy is not None and nearest_sell is not None:
                break

        # Exogenous tick_bps and sigma_1s_bps (strictly from public Vision data).
        exog_tick_bps = (
            10_000.0 * scan.tick_size / scan.ref_price
            if (scan.tick_size is not None and scan.ref_price is not None and scan.ref_price > 0.0)
            else 0.0
        )
        exog_sigma: float | None
        sigma_src: Literal["vision_1m_klines", "agg_trades", "fallback", "fixed"]
        if tolerance_bps is not None:
            exog_sigma = None
            sigma_src = "fixed"
            buy_tol = float(tolerance_bps) if nearest_buy is not None else None
            sell_tol = float(tolerance_bps) if nearest_sell is not None else None
            summary_tol = float(tolerance_bps)
        else:
            k1m_sig = sigma_map.get(sym)
            if k1m_sig is not None and math.isfinite(k1m_sig) and k1m_sig > 0.0:
                exog_sigma = max(k1m_sig, MIN_SIGMA_1S_BPS)
                sigma_src = "vision_1m_klines"
            elif (
                scan.agg_sigma_1s_bps is not None
                and math.isfinite(scan.agg_sigma_1s_bps)
                and scan.agg_sigma_1s_bps > 0.0
            ):
                exog_sigma = max(scan.agg_sigma_1s_bps, MIN_SIGMA_1S_BPS)
                sigma_src = "agg_trades"
            else:
                exog_sigma = DEFAULT_FALLBACK_SIGMA_1S_BPS
                sigma_src = "fallback"
            buy_tol = (
                compute_exogenous_bbo_tol_bps(
                    dt_ms=nearest_buy.transact_time_ms - anchor_ms,
                    tick_bps=exog_tick_bps,
                    sigma_1s_bps=exog_sigma,
                )
                if nearest_buy is not None
                else None
            )
            sell_tol = (
                compute_exogenous_bbo_tol_bps(
                    dt_ms=nearest_sell.transact_time_ms - anchor_ms,
                    tick_bps=exog_tick_bps,
                    sigma_1s_bps=exog_sigma,
                )
                if nearest_sell is not None
                else None
            )
            active_tols = [t for t in (buy_tol, sell_tol) if t is not None]
            summary_tol = (
                max(active_tols)
                if active_tols
                else compute_exogenous_bbo_tol_bps(
                    dt_ms=0, tick_bps=exog_tick_bps, sigma_1s_bps=exog_sigma
                )
            )

        mid = 0.5 * (snap.best_bid + snap.best_ask)
        buy_diff_bps = (
            10_000.0 * (nearest_buy.price - snap.best_ask) / mid
            if nearest_buy is not None
            else None
        )
        sell_diff_bps = (
            10_000.0 * (nearest_sell.price - snap.best_bid) / mid
            if nearest_sell is not None
            else None
        )
        implied_half_bps = (
            10_000.0 * 0.5 * (nearest_buy.price - nearest_sell.price) / mid
            if (nearest_buy is not None and nearest_sell is not None)
            else None
        )

        status: BboCheckStatus
        if nearest_buy is None and nearest_sell is None:
            status = "no_trades_in_window"
            detail = (
                f"快照时间 ±{used_window_ms / 1000:g} 秒最大窗口内仍无公开成交，无法比对买一/卖一"
            )
        else:
            buy_bad = (
                buy_diff_bps is not None and buy_tol is not None and abs(buy_diff_bps) > buy_tol
            )
            sell_bad = (
                sell_diff_bps is not None and sell_tol is not None and abs(sell_diff_bps) > sell_tol
            )
            if buy_bad or sell_bad:
                status = "bbo_mismatch"
                detail = (
                    f"东京买一/卖一与公开 aggTrades 成交价偏差超限"
                    f"（外生单笔容差 ≤ ±{summary_tol:.2f} bps）"
                )
            elif nearest_buy is not None and nearest_sell is not None:
                status = "ok"
                detail = (
                    f"东京买一与卖一均通过公开 aggTrades 双向成交核验"
                    f"（窗口 ±{used_window_ms / 1000:g}s）"
                )
            else:
                status = "one_sided_ok"
                detail = (
                    f"最大窗口 ±{used_window_ms / 1000:g}s 内仅单侧有公开成交，"
                    "该侧买一/卖一核验通过"
                )

        results.append(
            BboCrossCheck(
                symbol=sym,
                day=day_str,
                anchor_time_ms=anchor_ms,
                anchor_source=anchor_src,
                window_ms=used_window_ms,
                tolerance_bps=rounded(summary_tol) or summary_tol,
                tokyo_best_bid=snap.best_bid,
                tokyo_best_ask=snap.best_ask,
                tokyo_top_half_spread_bps=snap.top_half_spread_bps,
                nearest_buy_price=nearest_buy.price if nearest_buy is not None else None,
                nearest_buy_gap_ms=(
                    nearest_buy.transact_time_ms - anchor_ms if nearest_buy is not None else None
                ),
                buy_vs_ask_bps=rounded(buy_diff_bps) if buy_diff_bps is not None else None,
                nearest_sell_price=nearest_sell.price if nearest_sell is not None else None,
                nearest_sell_gap_ms=(
                    nearest_sell.transact_time_ms - anchor_ms if nearest_sell is not None else None
                ),
                sell_vs_bid_bps=rounded(sell_diff_bps) if sell_diff_bps is not None else None,
                agg_implied_half_spread_bps=(
                    rounded(implied_half_bps) if implied_half_bps is not None else None
                ),
                window_trade_count=len(used_rows),
                status=status,
                detail=detail,
                source=source,
                exogenous_tick_bps=rounded(exog_tick_bps),
                exogenous_sigma_1s_bps=(rounded(exog_sigma) if exog_sigma is not None else None),
                sigma_source=sigma_src,
                buy_tol_bps=rounded(buy_tol) if buy_tol is not None else None,
                sell_tol_bps=rounded(sell_tol) if sell_tol is not None else None,
            )
        )
    return results


def _snap_anchor_ms(snap: DepthSnapshot) -> int:
    if snap.event_time_ms is not None and snap.event_time_ms > 0:
        return snap.event_time_ms
    return int(datetime.fromisoformat(snap.fetched_at.replace("Z", "+00:00")).timestamp() * 1000)


def _count_bbo_statuses(checks: list[BboCrossCheck], prefix: str) -> dict[str, int]:
    return {
        f"{prefix}_ok_count": sum(1 for c in checks if c.status == "ok"),
        f"{prefix}_one_sided_ok_count": sum(1 for c in checks if c.status == "one_sided_ok"),
        f"{prefix}_no_trades_count": sum(1 for c in checks if c.status == "no_trades_in_window"),
        f"{prefix}_mismatch_count": sum(1 for c in checks if c.status == "bbo_mismatch"),
        f"{prefix}_invalid_count": sum(1 for c in checks if c.status == "invalid_bbo"),
        f"{prefix}_missing_archive_count": sum(
            1 for c in checks if c.status == "missing_agg_archive"
        ),
        f"{prefix}_parse_error_count": sum(1 for c in checks if c.status == "parse_error"),
        f"{prefix}_non_trading_delisted_count": sum(
            1 for c in checks if c.status == "non_trading_delisted"
        ),
    }


_VISION_FETCH_ERRORS = (OSError, http.client.HTTPException)


def _is_vision_confirmed_404(exc: BaseException) -> bool:
    """Only explicit HTTP 404 proves Vision archive absence; 5xx/429/timeouts fail closed."""
    return isinstance(exc, urllib.error.HTTPError) and exc.code == 404


def _vision_url(template: str, *, symbol: str, day: str) -> str:
    """Percent-encode UTF-8 symbol names (e.g., CJK perpetuals) in Binance Vision URLs."""
    return template.format(symbol=urllib.parse.quote(symbol, safe=""), day=day)


def _record_as_of_ms(record: dict[str, object], day_str: str) -> int:
    raw = record.get("as_of_utc")
    if isinstance(raw, str) and raw.strip():
        return int(datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp() * 1000)
    return int(datetime.fromisoformat(f"{day_str}T00:05:00+00:00").timestamp() * 1000)


def has_valid_expired_delivery(info: ContractStatus, *, as_of_ms: int) -> bool:
    """True only when raw `exchangeInfo` proves an expired delivery timestamp consistent with
    both `onboardDate` and `status` (Decision 0057 / Round 44 P2).

    - Both `onboard_date_ms` and `delivery_date_ms` must be strict non-bool integer milliseconds.
    - Must satisfy `MIN_DELIVERY_EPOCH_MS <= onboard_date_ms < delivery_date_ms <= as_of_ms`.
    - Must NOT contradict any known non-terminal status (`NON_TERMINAL_CONTRACT_STATUSES`).
    """
    delivery = info.delivery_date_ms
    onboard = info.onboard_date_ms
    return (
        isinstance(delivery, int)
        and not isinstance(delivery, bool)
        and isinstance(onboard, int)
        and not isinstance(onboard, bool)
        and MIN_DELIVERY_EPOCH_MS <= onboard < delivery <= as_of_ms
        and info.status not in NON_TERMINAL_CONTRACT_STATUSES
    )


def _resolve_non_trading_exchange_reasons(
    store: Store,
    record: dict[str, object],
    symbols: list[str],
    *,
    as_of_ms: int,
) -> dict[str, str]:
    """Identify symbols with EXPLICIT positive non-trading/delisted status at `as_of_ms`
    strictly from SHA-256-anchored raw `shadow-exchange-info` (Decision 0057 / Rounds 42–44).

    - Every real Tokyo daily shadow record unconditionally anchors `shadow-exchange-info/*.jsonl.gz`
      in `input_manifests`. When no such manifest entry exists (e.g., minimal synthetic fixtures),
      returns `{}` fail-closed rather than trusting unverified `risk_triggers` booleans.
    - Whenever `input_manifests` references `shadow-exchange-info/*.jsonl.gz`, that raw object
      MUST be unique, exist in `store`, match its manifest SHA-256 verbatim, contain a single
      HTTP 200 `/fapi/v1/exchangeInfo` record, and parse cleanly without duplicate symbols.
    - Mere absence from `exchangeInfo` (`info is None`), missing/`null`/blank/`UNKNOWN`/arbitrary
      statuses, or non-terminal statuses are NEVER accepted on status alone; ONLY an explicit
      status in `NON_TRADING_DELISTED_STATUSES` (`DELIVERING`, `DELIVERED`, `SETTLING`, `CLOSE`)
      OR `has_valid_expired_delivery(info, as_of_ms=as_of_ms)` qualifies.
    - This function alone NEVER exempts any symbol: callers MUST also pass the independent
      exogenous Binance Vision explicit dual-endpoint HTTP 404 confirmation gate.
    """
    symbol_set = set(symbols)
    if not symbol_set:
        return {}
    manifests = record.get("input_manifests")
    ex_keys: list[str] = []
    if isinstance(manifests, dict):
        ex_keys = sorted(
            k
            for k in manifests
            if isinstance(k, str)
            and k.startswith(f"{api.RAW_PREFIX}shadow-exchange-info/")
            and k.endswith(".jsonl.gz")
        )
    if not ex_keys:
        # Fail closed (Round 44 P2): never trust unverified `risk_triggers` booleans without
        # SHA-256-anchored raw `shadow-exchange-info` timestamps & statuses.
        return {}
    if len(ex_keys) > 1:
        raise ValueError(f"影子记录包含多个 shadow-exchange-info 清单键：{ex_keys}")
    ex_key = ex_keys[0]
    expected_sha = str(manifests[ex_key]).strip()  # type: ignore[index]
    if not store.exists(ex_key):
        raise FileNotFoundError(f"影子记录引用的原始 exchangeInfo 缺失：{ex_key}")
    raw_gz = store.get(ex_key)
    actual_sha = hashlib.sha256(raw_gz).hexdigest()
    if actual_sha != expected_sha:
        raise ValueError(
            f"shadow-exchange-info 校验和不符：{ex_key}"
            f"（清单 {expected_sha[:12]} != 实际 {actual_sha[:12]}）"
        )
    raw_text = gzip.decompress(raw_gz).decode("utf-8")
    lines = [ln for ln in raw_text.splitlines() if ln.strip()]
    if len(lines) != 1:
        raise ValueError(f"shadow-exchange-info 应为单行记录，实际 {len(lines)} 行：{ex_key}")
    entry = json.loads(lines[0])
    if (
        not isinstance(entry, dict)
        or entry.get("status") != 200
        or entry.get("path") != "/fapi/v1/exchangeInfo"
    ):
        raise ValueError(f"shadow-exchange-info 记录路径或状态异常：{ex_key}")
    if "body" in entry:
        body = str(entry["body"]).encode("utf-8")
    elif "body_hex" in entry:
        body = bytes.fromhex(str(entry["body_hex"]))
    else:
        raise ValueError(f"shadow-exchange-info 缺少响应体：{ex_key}")
    contracts = parse_exchange_info(body)
    reasons: dict[str, str] = {}
    for sym in sorted(symbol_set):
        info = contracts.get(sym)
        if info is None:
            # Fail closed (Round 42 P1): absence from an exchangeInfo payload does not prove
            # list completeness or contract delisting.
            continue
        tags: list[str] = []
        # Fail closed (Rounds 43–44): ONLY exact official Binance USDS-M terminal statuses OR
        # strictly consistent expired `onboardDate < deliveryDate <= as_of_ms` qualify.
        if info.status in NON_TRADING_DELISTED_STATUSES:
            tags.append(f"status={info.status}")
        if has_valid_expired_delivery(info, as_of_ms=as_of_ms):
            tags.append("delivery_reached")
        if tags:
            reasons[sym] = "；".join(tags)
    return reasons


def verify_shadow_day_against_vision(
    store: Store,
    day_str: str,
    *,
    fetch: vision.Fetch | None = None,
    max_time_gap_minutes: float = 15.0,
    min_depth_ratio: float = DEPTH_RATIO_MIN,
    max_depth_ratio: float = DEPTH_RATIO_MAX,
    agg_window_ms: int | None = None,
    agg_windows_ms: tuple[int, ...] | None = None,
    bbo_tolerance_bps: float | None = None,
    code_commit: str = "",
    output_prefix: str = SHADOW_DEPTH_CHECKS_PREFIX,
) -> ShadowVerifyOutcome:
    """Download Vision `bookDepth`, `aggTrades`, and `1m klines` symbol-by-symbol (O(1) RAM)
    and verify both rebalance `orderbook_depths` and daily `live_quotes` BBO (N6c, N9, N10)."""
    if not output_prefix.endswith("/"):
        raise ValueError(f"核验输出前缀必须以 / 结尾，实际收到：{output_prefix!r}")
    fetcher = vision.http_get if fetch is None else fetch
    raw_commit = code_commit.strip()
    norm_commit = raw_commit if HEX40_RE.match(raw_commit) else ""
    win_seq = _resolve_agg_windows(agg_window_ms, agg_windows_ms)
    max_win = win_seq[-1]

    record_key = f"{SHADOW_DAYS_PREFIX}{day_str}.json"
    if not store.exists(record_key):
        raise FileNotFoundError(f"找不到 {day_str} 的影子记录：{record_key}")
    # Verify the full daily shadow SHA-256 hash chain BEFORE trusting `input_manifests`,
    # `orderbook_depths`, `live_quotes`, or `risk_triggers` (Decision 0057 / Round 42 P2).
    history = load_shadow_history(store)
    by_day = {str(r["day"]): r for r in history}
    if day_str not in by_day:
        raise ValueError(f"影子记录文件名与内部 day 字段不符：{record_key}")
    record = by_day[day_str]
    raw_target = json.loads(store.get(record_key))
    if raw_target.get("day") != day_str or raw_target.get("hash") != record["hash"]:
        raise ValueError(f"影子记录内容与哈希链目标日不符：{record_key}")

    raw_depths = record.get("orderbook_depths", {}) or {}
    tokyo_depths = {sym: DepthSnapshot(**vals) for sym, vals in raw_depths.items()}
    raw_quotes = record.get("live_quotes", {}) or {}
    tokyo_quotes = {
        sym: book_quote_to_bbo_snapshot(BookQuote(**vals)) for sym, vals in raw_quotes.items()
    }

    prev_day_str = (date.fromisoformat(day_str) - DAY).isoformat()
    depth_checks: list[DepthCrossCheck] = []
    bbo_checks: list[BboCrossCheck] = []
    quote_bbo_checks: list[BboCrossCheck] = []

    # Symbol-by-symbol fetch -> verify -> free loop keeps peak memory O(1) (Round-30 §3.3).
    all_symbols = sorted(set(tokyo_depths) | set(tokyo_quotes))
    as_of_ms = _record_as_of_ms(record, day_str)
    non_trading_reasons = _resolve_non_trading_exchange_reasons(
        store, record, all_symbols, as_of_ms=as_of_ms
    )
    for sym in all_symbols:
        depth_snap = tokyo_depths.get(sym)
        quote_snap = tokyo_quotes.get(sym)
        is_candidate_non_trading = sym in non_trading_reasons

        depth_csv: bytes | None = None
        depth_confirmed_404 = False
        if depth_snap is not None:
            depth_url = _vision_url(VISION_BOOK_DEPTH_URL, symbol=sym, day=day_str)
            try:
                depth_zip = fetcher(depth_url)
            except _VISION_FETCH_ERRORS as exc:
                depth_csv = None
                depth_confirmed_404 = _is_vision_confirmed_404(exc)
            else:
                try:
                    depth_csv = _extract_single_csv_from_zip(depth_zip)
                except (zipfile.BadZipFile, zlib.error, EOFError, OSError, ValueError):
                    depth_csv = b""  # archive fetched but corrupt -> parse_error
                finally:
                    del depth_zip

        anchors = [_snap_anchor_ms(s) for s in (depth_snap, quote_snap) if s is not None]
        min_anchor = min(anchors)
        max_anchor = max(anchors)

        agg_url = _vision_url(VISION_AGG_TRADES_URL, symbol=sym, day=day_str)
        scan: AggScanResult | None = None
        agg_confirmed_404 = False
        try:
            agg_raw = fetcher(agg_url)
        except _VISION_FETCH_ERRORS as exc:
            agg_raw = None
            agg_confirmed_404 = _is_vision_confirmed_404(exc)
        if agg_raw is not None:
            scan = scan_agg_trades_exogenous(
                agg_raw,
                min_center_ms=min_anchor,
                max_center_ms=max_anchor,
                max_window_ms=max_win,
            )
            del agg_raw

        # Uniformly require BOTH bookDepth AND aggTrades to explicitly return HTTP 404 before
        # granting `non_trading_delisted`. On non-rebalance days (`depth_snap is None`), only
        # probe `bookDepth` when `is_candidate_non_trading and agg_confirmed_404` (zero extra
        # fetches for active symbols). If ANY archive exists (HTTP 200) or ANY transient error
        # occurs, stay fail-closed (no exemption).
        if depth_snap is None and is_candidate_non_trading and agg_confirmed_404:
            depth_url = _vision_url(VISION_BOOK_DEPTH_URL, symbol=sym, day=day_str)
            try:
                fetcher(depth_url)
            except _VISION_FETCH_ERRORS as exc:
                depth_confirmed_404 = _is_vision_confirmed_404(exc)
            else:
                depth_confirmed_404 = False
        vision_confirmed_404 = depth_confirmed_404 and agg_confirmed_404
        confirmed_404_set: frozenset[str] = (
            frozenset({sym}) if vision_confirmed_404 else frozenset()
        )

        if depth_snap is not None:
            depth_checks.extend(
                verify_depth_against_vision(
                    {sym: depth_snap},
                    {sym: depth_csv},
                    day_str=day_str,
                    max_time_gap_minutes=max_time_gap_minutes,
                    min_depth_ratio=min_depth_ratio,
                    max_depth_ratio=max_depth_ratio,
                    non_trading_reasons=non_trading_reasons,
                    confirmed_404_symbols=confirmed_404_set,
                )
            )
            del depth_csv

        sigma_1s: float | None = None
        if bbo_tolerance_bps is None and not (is_candidate_non_trading and vision_confirmed_404):
            k1m_blobs: list[bytes] = []
            for k_day in (prev_day_str, day_str):
                k_url = _vision_url(VISION_KLINES_1M_URL, symbol=sym, day=k_day)
                try:
                    k1m_blobs.append(fetcher(k_url))
                except _VISION_FETCH_ERRORS:
                    continue
            if k1m_blobs:
                sigma_1s = parse_vision_1m_klines_sigma_1s_bps(k1m_blobs, anchor_ms=min_anchor)
            del k1m_blobs

        agg_marker: dict[str, bytes | None] = {sym: b"" if scan is not None else None}
        pre_map = {sym: scan} if scan is not None else None
        sig_map = {sym: sigma_1s}

        if depth_snap is not None:
            bbo_checks.extend(
                verify_bbo_against_agg_trades(
                    {sym: depth_snap},
                    agg_marker,
                    day_str=day_str,
                    windows_ms=win_seq,
                    tolerance_bps=bbo_tolerance_bps,
                    sigma_1s_by_symbol=sig_map,
                    source="orderbook_depth",
                    pre_scanned_by_symbol=pre_map,
                    non_trading_reasons=non_trading_reasons,
                    confirmed_404_symbols=confirmed_404_set,
                )
            )
        if quote_snap is not None:
            quote_bbo_checks.extend(
                verify_bbo_against_agg_trades(
                    {sym: quote_snap},
                    agg_marker,
                    day_str=day_str,
                    windows_ms=win_seq,
                    tolerance_bps=bbo_tolerance_bps,
                    sigma_1s_by_symbol=sig_map,
                    source="live_quote",
                    pre_scanned_by_symbol=pre_map,
                    non_trading_reasons=non_trading_reasons,
                    confirmed_404_symbols=confirmed_404_set,
                )
            )
        del scan

    report_obj: dict[str, object] = {
        "day": day_str,
        "code_commit": norm_commit,
        "shadow_record_hash": record["hash"],
        "max_time_gap_minutes": max_time_gap_minutes,
        "depth_ratio_band": [min_depth_ratio, max_depth_ratio],
        "agg_window_ms": win_seq[0],
        "agg_windows_ms": list(win_seq),
        "bbo_tolerance_mode": "exogenous" if bbo_tolerance_bps is None else "fixed",
        "bbo_tolerance_bps": bbo_tolerance_bps,
        "checked_symbols": len(depth_checks),
        "quote_checked_symbols": len(quote_bbo_checks),
        "ok_count": sum(1 for c in depth_checks if c.status == "ok"),
        "bound_ok_count": sum(1 for c in depth_checks if c.status == "bound_ok"),
        "levels_insufficient_count": sum(
            1 for c in depth_checks if c.status == "levels_insufficient"
        ),
        "depth_mismatch_count": sum(1 for c in depth_checks if c.status == "depth_mismatch"),
        "missing_vision_archive_count": sum(
            1 for c in depth_checks if c.status == "missing_vision_archive"
        ),
        "stale_timestamp_count": sum(1 for c in depth_checks if c.status == "stale_timestamp"),
        "parse_error_count": sum(1 for c in depth_checks if c.status == "parse_error"),
        "non_trading_delisted_count": sum(
            1 for c in depth_checks if c.status == "non_trading_delisted"
        ),
        **_count_bbo_statuses(bbo_checks, "bbo"),
        **_count_bbo_statuses(quote_bbo_checks, "quote_bbo"),
        "checks": [asdict(c) for c in depth_checks],
        "bbo_checks": [asdict(c) for c in bbo_checks],
        "quote_bbo_checks": [asdict(c) for c in quote_bbo_checks],
    }
    payload = json.dumps(report_obj, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8")
    base_key = f"{output_prefix}{day_str}"
    out_key = f"{base_key}.json"
    rev = 0
    written = False
    while True:
        try:
            store.put(out_key, payload, content_type="application/json")
            written = True
            break
        except ObjectExists:
            if store.get(out_key) == payload:
                written = False
                break
            rev += 1
            out_key = f"{base_key}.r{rev:02d}.json"
    return ShadowVerifyOutcome(
        day=day_str,
        code_commit=norm_commit,
        out_key=out_key,
        written=written,
        depth_checks=depth_checks,
        bbo_checks=bbo_checks,
        quote_bbo_checks=quote_bbo_checks,
    )
