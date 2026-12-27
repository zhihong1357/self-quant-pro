"""Conservative G6 paper-trading fill simulator (Decision 0059, roadmap G6).

Strictly public-market, offline, zero-authentication simulation:
- Market fills execute on the first tradable bar strictly at or after `decision_time`
  (`bar.bar_start >= decision_time`) using the conservative adverse touch price plus optional
  adverse market impact, capped by `max_participation_rate * bar.volume_base`.
- Limit fills enforce a strict trade-through rule: buy limits fill only when
  `bar.low_price < limit_price`, sell limits fill only when `bar.high_price > limit_price`
  (exact touch never fills), conservatively at `limit_price` without assuming gap improvement.
- Zero live exchange execution, zero credentials, zero fund-movement logic (Rule 1).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

Side = Literal["buy", "sell"]
ExecutionStyle = Literal["market", "limit"]
FillStatus = Literal["filled", "partial", "unfilled", "rejected_min_notional"]


def _require_utc(value: datetime, label: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} 必须是带时区的 UTC 时间戳")
    return value.astimezone(UTC)


def _require_finite_float(value: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} 必须是有限数值")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"{label} 必须是有限数值")
    return out


def _require_pos_float(value: float, label: str) -> float:
    out = _require_finite_float(value, label)
    if out <= 0.0:
        raise ValueError(f"{label} 必须严格大于 0")
    return out


def _require_nonneg_float(value: float, label: str) -> float:
    out = _require_finite_float(value, label)
    if out < 0.0:
        raise ValueError(f"{label} 不能为负数")
    return out


def _require_nonempty_str(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} 必须是非空字符串")
    return value.strip()


@dataclass(frozen=True)
class ExecutionBar:
    """Single subsequent tradable OHLCV (and optional BBO touch) bar for fill simulation."""

    symbol: str
    bar_start: datetime
    bar_end: datetime
    open_price: float
    high_price: float
    low_price: float
    close_price: float
    volume_base: float
    tradable: bool = True
    bid_price: float | None = None
    ask_price: float | None = None
    half_spread_bps: float = 0.0

    def __post_init__(self) -> None:
        symbol = _require_nonempty_str(self.symbol, "bar.symbol")
        bar_start = _require_utc(self.bar_start, "bar.bar_start")
        bar_end = _require_utc(self.bar_end, "bar.bar_end")
        if bar_end <= bar_start:
            raise ValueError("bar.bar_end 必须严格晚于 bar.bar_start")
        op = _require_pos_float(self.open_price, "bar.open_price")
        hi = _require_pos_float(self.high_price, "bar.high_price")
        lo = _require_pos_float(self.low_price, "bar.low_price")
        cl = _require_pos_float(self.close_price, "bar.close_price")
        if lo > op or lo > cl or hi < op or hi < cl or lo > hi:
            raise ValueError(
                "K 线 OHLC 关系不合法（必须满足 low <= min(open, close) <= max <= high）"
            )
        vol = _require_nonneg_float(self.volume_base, "bar.volume_base")
        if type(self.tradable) is not bool:
            raise ValueError("bar.tradable 必须是布尔值")
        hs = _require_nonneg_float(self.half_spread_bps, "bar.half_spread_bps")
        if hs >= 10_000.0:
            raise ValueError("bar.half_spread_bps 必须严格小于 10000")

        bid = self.bid_price
        ask = self.ask_price
        if (bid is None) != (ask is None):
            raise ValueError("bar.bid_price 与 bar.ask_price 必须同时提供或同时省略")
        if bid is not None and ask is not None:
            bid_f = _require_pos_float(bid, "bar.bid_price")
            ask_f = _require_pos_float(ask, "bar.ask_price")
            if bid_f > ask_f:
                raise ValueError("bar.bid_price 不能大于 bar.ask_price")
            if hs > 0.0:
                raise ValueError(
                    "提供实测 bid/ask 时不得同时设置非零 half_spread_bps（避免双重计价）"
                )
            object.__setattr__(self, "bid_price", bid_f)
            object.__setattr__(self, "ask_price", ask_f)

        object.__setattr__(self, "symbol", symbol)
        object.__setattr__(self, "bar_start", bar_start)
        object.__setattr__(self, "bar_end", bar_end)
        object.__setattr__(self, "open_price", op)
        object.__setattr__(self, "high_price", hi)
        object.__setattr__(self, "low_price", lo)
        object.__setattr__(self, "close_price", cl)
        object.__setattr__(self, "volume_base", vol)
        object.__setattr__(self, "half_spread_bps", hs)


@dataclass(frozen=True)
class FillIntent:
    """Offline simulated execution intent generated by a paper-trading strategy."""

    intent_id: str
    symbol: str
    side: Side
    execution_style: ExecutionStyle
    quantity: float
    decision_time: datetime
    reference_price: float
    limit_price: float | None = None
    valid_until: datetime | None = None
    expected_slippage_bps: float = 0.0
    fee_rate: float = 0.0
    min_fee_usd: float = 0.0
    max_fee_rate: float | None = None
    min_trade_notional: float = 0.0
    max_participation_rate: float = 0.05

    def __post_init__(self) -> None:
        intent_id = _require_nonempty_str(self.intent_id, "intent.intent_id")
        symbol = _require_nonempty_str(self.symbol, "intent.symbol")
        if self.side not in ("buy", "sell"):
            raise ValueError(f"不支持的交易方向：{self.side!r}（仅允许 buy / sell）")
        if self.execution_style not in ("market", "limit"):
            raise ValueError(
                f"不支持的模拟执行方式：{self.execution_style!r}（仅允许 market / limit）"
            )
        qty = _require_pos_float(self.quantity, "intent.quantity")
        decision_time = _require_utc(self.decision_time, "intent.decision_time")
        ref_price = _require_pos_float(self.reference_price, "intent.reference_price")

        if self.execution_style == "limit":
            if self.limit_price is None:
                raise ValueError("限价模拟意图必须指定 limit_price")
            lim = _require_pos_float(self.limit_price, "intent.limit_price")
            object.__setattr__(self, "limit_price", lim)
        else:
            if self.limit_price is not None:
                raise ValueError("市价模拟意图不得指定 limit_price")

        valid_until = self.valid_until
        if valid_until is not None:
            valid_until = _require_utc(valid_until, "intent.valid_until")
            if valid_until < decision_time:
                raise ValueError("intent.valid_until 不能早于 intent.decision_time")
            object.__setattr__(self, "valid_until", valid_until)

        exp_slip = _require_nonneg_float(self.expected_slippage_bps, "intent.expected_slippage_bps")
        fee_rate = _require_nonneg_float(self.fee_rate, "intent.fee_rate")
        if fee_rate >= 1.0:
            raise ValueError("intent.fee_rate 必须严格小于 1.0")
        min_fee = _require_nonneg_float(self.min_fee_usd, "intent.min_fee_usd")
        max_fee_rate = self.max_fee_rate
        if max_fee_rate is not None:
            max_fee_rate = _require_nonneg_float(max_fee_rate, "intent.max_fee_rate")
            if max_fee_rate >= 1.0 or max_fee_rate < fee_rate:
                raise ValueError("intent.max_fee_rate 必须在 [fee_rate, 1.0) 之间")
            object.__setattr__(self, "max_fee_rate", max_fee_rate)
        min_notional = _require_nonneg_float(self.min_trade_notional, "intent.min_trade_notional")
        max_part = _require_pos_float(self.max_participation_rate, "intent.max_participation_rate")
        if max_part > 1.0:
            raise ValueError("intent.max_participation_rate 不能大于 1.0")

        object.__setattr__(self, "intent_id", intent_id)
        object.__setattr__(self, "symbol", symbol)
        object.__setattr__(self, "quantity", qty)
        object.__setattr__(self, "decision_time", decision_time)
        object.__setattr__(self, "reference_price", ref_price)
        object.__setattr__(self, "expected_slippage_bps", exp_slip)
        object.__setattr__(self, "fee_rate", fee_rate)
        object.__setattr__(self, "min_fee_usd", min_fee)
        object.__setattr__(self, "min_trade_notional", min_notional)
        object.__setattr__(self, "max_participation_rate", max_part)


@dataclass(frozen=True)
class FillEvent:
    """Single conservative simulated fill slice on one subsequent bar."""

    intent_id: str
    symbol: str
    side: Side
    execution_style: ExecutionStyle
    fill_time: datetime
    quantity: float
    fill_price: float
    reference_price: float
    notional_usd: float
    reference_notional_usd: float
    fee_usd: float
    slippage_bps: float


@dataclass(frozen=True)
class FillResult:
    """Aggregated conservative simulation outcome for a single `FillIntent`."""

    intent: FillIntent
    status: FillStatus
    events: tuple[FillEvent, ...]
    filled_quantity: float
    remaining_quantity: float
    avg_fill_price: float | None
    total_notional_usd: float
    total_reference_notional_usd: float
    total_fee_usd: float
    realized_slippage_bps: float | None
    fill_ratio: float
    unfilled_reason: str | None


@dataclass(frozen=True)
class CycleSlippageSummary:
    """Reference-notional weighted realized vs budgeted slippage for one rebalance cycle."""

    cycle_id: str
    as_of_date: str
    intent_count: int
    filled_intent_count: int
    unfilled_intent_count: int
    intended_notional_usd: float
    executed_notional_usd: float
    executed_reference_notional_usd: float
    total_fee_usd: float
    fill_ratio: float
    realized_slippage_bps: float | None
    budgeted_slippage_bps: float | None
    excess_slippage_bps: float | None


def signed_slippage_bps(side: Side, reference_price: float, fill_price: float) -> float:
    """Adverse-positive realized slippage in basis points relative to `reference_price`."""
    ref = _require_pos_float(reference_price, "reference_price")
    px = _require_pos_float(fill_price, "fill_price")
    if side == "buy":
        return ((px - ref) / ref) * 10_000.0
    if side == "sell":
        return ((ref - px) / ref) * 10_000.0
    raise ValueError(f"不支持的交易方向：{side!r}")


def _compute_fee(notional_usd: float, intent: FillIntent) -> float:
    fee = max(intent.min_fee_usd, notional_usd * intent.fee_rate)
    if intent.max_fee_rate is not None:
        fee = min(fee, notional_usd * intent.max_fee_rate)
    return fee


def _validate_bar_sequence(symbol: str, bars: Sequence[ExecutionBar]) -> None:
    prev_end: datetime | None = None
    for idx, bar in enumerate(bars):
        if bar.symbol != symbol:
            raise ValueError(f"第 {idx} 根 K 线标的 {bar.symbol!r} 与意图标的 {symbol!r} 不一致")
        if prev_end is not None and bar.bar_start < prev_end:
            raise ValueError(f"第 {idx} 根 K 线时间戳未按严格非重叠升序排列")
        prev_end = bar.bar_end


def simulate_fill(
    intent: FillIntent,
    bars: Sequence[ExecutionBar],
    *,
    adverse_impact_bps: float = 0.0,
    allow_partial_fills: bool = True,
) -> FillResult:
    """Conservatively simulate execution of `intent` over subsequent `ExecutionBar`s.

    Rules enforced:
    1. Strict causality: only bars with `bar.bar_start >= intent.decision_time` are eligible
       (the decision bar itself can never be used).
    2. Market style: executes on the next tradable positive-volume bar with
       `bar.bar_start <= valid_until` (if set), at conservative touch (`ask`/`bid` when BBO is
       provided, else `open ± half_spread_bps`) worsened further by `adverse_impact_bps`.
    3. Limit style: strict trade-through (`bar.low_price < limit_price` for buy,
       `bar.high_price > limit_price` for sell; exact touch never fills), with
       `bar.bar_end <= valid_until` (if set), conservatively filled at `limit_price` without
       assuming gap price improvement.
    4. Participation cap (`max_participation_rate * bar.volume_base`) and `min_trade_notional`.
    """
    impact = _require_nonneg_float(adverse_impact_bps, "adverse_impact_bps")
    if impact >= 10_000.0:
        raise ValueError("adverse_impact_bps 必须严格小于 10000")
    if type(allow_partial_fills) is not bool:
        raise ValueError("allow_partial_fills 必须是布尔值")
    _validate_bar_sequence(intent.symbol, bars)

    remaining = intent.quantity
    dust_tol = 1e-12 * intent.quantity
    events: list[FillEvent] = []
    saw_eligible_bar = False
    saw_tradable_volume_bar = False
    rejected_min_notional = False
    limit_crossed_any = False

    for bar in bars:
        if remaining <= dust_tol:
            remaining = 0.0
            break
        if bar.bar_start < intent.decision_time:
            continue
        if intent.valid_until is not None:
            if intent.execution_style == "market" and bar.bar_start > intent.valid_until:
                break
            if intent.execution_style == "limit" and bar.bar_end > intent.valid_until:
                break

        saw_eligible_bar = True
        if not bar.tradable or bar.volume_base <= 0.0:
            continue
        saw_tradable_volume_bar = True

        if intent.execution_style == "market":
            if bar.bid_price is not None and bar.ask_price is not None:
                touch = bar.ask_price if intent.side == "buy" else bar.bid_price
            else:
                spread_mult = 1.0 + bar.half_spread_bps / 10_000.0
                if intent.side == "sell":
                    spread_mult = 1.0 - bar.half_spread_bps / 10_000.0
                touch = bar.open_price * spread_mult
            impact_mult = (
                1.0 + impact / 10_000.0 if intent.side == "buy" else 1.0 - impact / 10_000.0
            )
            fill_price = touch * impact_mult
            if fill_price <= 0.0 or not math.isfinite(fill_price):
                raise ValueError(f"保守成交价无效：{fill_price}")
            fill_time = bar.bar_start
        else:
            assert intent.limit_price is not None
            limit_px = intent.limit_price
            if intent.side == "buy":
                if not (bar.low_price < limit_px):
                    continue
                fill_time = bar.bar_start if bar.open_price < limit_px else bar.bar_end
            else:
                if not (bar.high_price > limit_px):
                    continue
                fill_time = bar.bar_start if bar.open_price > limit_px else bar.bar_end
            limit_crossed_any = True
            fill_price = limit_px

        bar_cap_qty = bar.volume_base * intent.max_participation_rate
        if not allow_partial_fills and remaining > bar_cap_qty + dust_tol:
            continue
        slice_qty = min(remaining, bar_cap_qty)
        if slice_qty >= remaining - dust_tol:
            slice_qty = remaining

        notional = slice_qty * fill_price
        if notional < intent.min_trade_notional:
            if not events and intent.quantity * fill_price < intent.min_trade_notional:
                rejected_min_notional = True
                break
            continue

        ref_notional = slice_qty * intent.reference_price
        fee_usd = _compute_fee(notional, intent)
        slip_bps = signed_slippage_bps(intent.side, intent.reference_price, fill_price)
        events.append(
            FillEvent(
                intent_id=intent.intent_id,
                symbol=intent.symbol,
                side=intent.side,
                execution_style=intent.execution_style,
                fill_time=fill_time,
                quantity=slice_qty,
                fill_price=fill_price,
                reference_price=intent.reference_price,
                notional_usd=notional,
                reference_notional_usd=ref_notional,
                fee_usd=fee_usd,
                slippage_bps=slip_bps,
            )
        )
        remaining = max(0.0, remaining - slice_qty)
        if remaining <= dust_tol:
            remaining = 0.0
            break

    filled_qty = sum(ev.quantity for ev in events)
    if filled_qty >= intent.quantity - dust_tol:
        filled_qty = intent.quantity
        remaining = 0.0

    total_notional = sum(ev.notional_usd for ev in events)
    total_ref_notional = sum(ev.reference_notional_usd for ev in events)
    total_fee = sum(ev.fee_usd for ev in events)
    fill_ratio = filled_qty / intent.quantity

    if events:
        avg_px: float | None = total_notional / filled_qty
        realized_slip: float | None = (
            sum(ev.reference_notional_usd * ev.slippage_bps for ev in events) / total_ref_notional
        )
        if remaining == 0.0:
            status: FillStatus = "filled"
            reason: str | None = None
        else:
            status = "partial"
            reason = "participation_cap_or_window_exhausted"
    else:
        avg_px = None
        realized_slip = None
        if rejected_min_notional:
            status = "rejected_min_notional"
            reason = "below_min_trade_notional"
        elif not saw_eligible_bar:
            status = "unfilled"
            reason = "no_eligible_subsequent_bars"
        elif not saw_tradable_volume_bar:
            status = "unfilled"
            reason = "halted_or_zero_volume"
        elif intent.execution_style == "limit" and not limit_crossed_any:
            status = "unfilled"
            reason = "limit_not_strictly_crossed"
        else:
            status = "unfilled"
            reason = "liquidity_or_min_notional_unmet"

    return FillResult(
        intent=intent,
        status=status,
        events=tuple(events),
        filled_quantity=filled_qty,
        remaining_quantity=remaining,
        avg_fill_price=avg_px,
        total_notional_usd=total_notional,
        total_reference_notional_usd=total_ref_notional,
        total_fee_usd=total_fee,
        realized_slippage_bps=realized_slip,
        fill_ratio=fill_ratio,
        unfilled_reason=reason,
    )


def aggregate_cycle_slippage(
    results: Sequence[FillResult],
    *,
    cycle_id: str,
    as_of_date: str,
) -> CycleSlippageSummary:
    """Aggregate reference-notional weighted realized vs budgeted slippage across one cycle."""
    cid = _require_nonempty_str(cycle_id, "cycle_id")
    day = _require_nonempty_str(as_of_date, "as_of_date")
    if not results:
        raise ValueError("调仓周期至少需要 1 条模拟执行结果")

    intended_notional = sum(r.intent.quantity * r.intent.reference_price for r in results)
    exec_notional = sum(r.total_notional_usd for r in results)
    exec_ref_notional = sum(r.total_reference_notional_usd for r in results)
    total_fee = sum(r.total_fee_usd for r in results)
    filled_count = sum(1 for r in results if r.events)
    unfilled_count = len(results) - filled_count
    fill_ratio = exec_ref_notional / intended_notional if intended_notional > 0.0 else 0.0

    if exec_ref_notional > 0.0:
        realized_num = sum(
            ev.reference_notional_usd * ev.slippage_bps for r in results for ev in r.events
        )
        budgeted_num = sum(
            r.total_reference_notional_usd * r.intent.expected_slippage_bps
            for r in results
            if r.events
        )
        realized_bps: float | None = realized_num / exec_ref_notional
        budgeted_bps: float | None = budgeted_num / exec_ref_notional
        excess_bps: float | None = realized_bps - budgeted_bps
    else:
        realized_bps = None
        budgeted_bps = None
        excess_bps = None

    return CycleSlippageSummary(
        cycle_id=cid,
        as_of_date=day,
        intent_count=len(results),
        filled_intent_count=filled_count,
        unfilled_intent_count=unfilled_count,
        intended_notional_usd=intended_notional,
        executed_notional_usd=exec_notional,
        executed_reference_notional_usd=exec_ref_notional,
        total_fee_usd=total_fee,
        fill_ratio=fill_ratio,
        realized_slippage_bps=realized_bps,
        budgeted_slippage_bps=budgeted_bps,
        excess_slippage_bps=excess_bps,
    )
