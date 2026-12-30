"""Deterministic G6 paper-trading portfolio accounting & exact equity reconciliation.

Supports two accounting modes:
- `cash_and_holdings`: unlevered cash equities / US ETFs (U2), where purchases debit cash
  and holdings mark to market; optional short/margin guards default to long-only cash.
- `perp_margin`: USDT-margined perpetual futures (U1), where entries track weighted-average
  entry price, reductions settle realized PnL to cash, funding cashflows settle to cash,
  and equity equals `cash + unrealized_pnl`.

Every `step_period` enforces strict timestamp causality on fills, fails closed on any missing
mark price for an open position, and checks the exact equity conservation identity:
    equity_t - equity_{t-1}
        == sum(pos_{t-1} * (M_t - M_{t-1}))
         + sum(side_sign * qty * (M_t - fill_price))
         - fees_t + cashflows_t
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqp.paper.simulator import (
    FillEvent,
    _require_finite_float,
    _require_pos_float,
    _require_utc,
)

AccountingMode = Literal["cash_and_holdings", "perp_margin"]
_ZERO_QTY_TOL = 1e-12


@dataclass(frozen=True)
class PeriodStepResult:
    """Reconciled end-of-period accounting snapshot."""

    as_of_utc: datetime
    prev_equity_usd: float
    equity_usd: float
    expected_equity_usd: float
    reconciliation_diff_usd: float
    reconciliation_ok: bool
    reconciliation_errors: tuple[str, ...]
    period_net_return: float
    cash_usd: float
    realized_pnl_usd: float
    unrealized_pnl_usd: float
    fees_usd: float
    cashflows_usd: float
    peak_equity_usd: float
    drawdown_pct: float
    gross_exposure_usd: float
    net_exposure_usd: float
    net_exposure_ratio: float
    account_bust: bool


class PaperPortfolio:
    """Stateful, strictly reconciled offline paper-trading portfolio."""

    def __init__(
        self,
        *,
        initial_cash_usd: float,
        start_time_utc: datetime,
        accounting_mode: AccountingMode,
        allow_short: bool = False,
        allow_margin_cash: bool = False,
    ) -> None:
        if accounting_mode not in ("cash_and_holdings", "perp_margin"):
            raise ValueError(
                f"不支持的记账模式：{accounting_mode!r}（仅允许 cash_and_holdings / perp_margin）"
            )
        if type(allow_short) is not bool or type(allow_margin_cash) is not bool:
            raise ValueError("allow_short 与 allow_margin_cash 必须是布尔值")
        self.initial_cash_usd = _require_pos_float(initial_cash_usd, "initial_cash_usd")
        self.accounting_mode: AccountingMode = accounting_mode
        self.allow_short = True if accounting_mode == "perp_margin" else allow_short
        self.allow_margin_cash = allow_margin_cash

        self.last_as_of_utc: datetime = _require_utc(start_time_utc, "start_time_utc")
        self.cash_usd: float = self.initial_cash_usd
        self.positions: dict[str, float] = {}
        self.avg_entry_prices: dict[str, float] = {}
        self.last_mark_prices: dict[str, float] = {}
        self.last_equity_usd: float = self.initial_cash_usd
        self.peak_equity_usd: float = self.initial_cash_usd
        self.cumulative_realized_pnl_usd: float = 0.0
        self.cumulative_fees_usd: float = 0.0
        self.cumulative_cashflows_usd: float = 0.0
        self.total_reconciliation_errors: int = 0
        self.busted: bool = False

    def _apply_fill_cash_and_holdings_staged(
        self,
        fill: FillEvent,
        *,
        cash_usd: float,
        positions: dict[str, float],
        avg_entry_prices: dict[str, float],
        errors: list[str],
    ) -> tuple[float, float]:
        qty = fill.quantity
        px = fill.fill_price
        fee = fill.fee_usd
        prev_pos = positions.get(fill.symbol, 0.0)
        signed_dq = qty if fill.side == "buy" else -qty
        new_pos = prev_pos + signed_dq
        if not self.allow_short and new_pos < -_ZERO_QTY_TOL:
            errors.append(f"short_disallowed:{fill.symbol}")
        new_cash = cash_usd - (signed_dq * px + fee)
        if not self.allow_margin_cash and new_cash < -1e-6:
            errors.append(f"negative_cash_disallowed:{fill.symbol}")

        realized_delta = 0.0
        prev_avg = avg_entry_prices.get(fill.symbol, 0.0)
        if abs(prev_pos) <= _ZERO_QTY_TOL:
            if abs(new_pos) > _ZERO_QTY_TOL:
                avg_entry_prices[fill.symbol] = px
        elif prev_pos * signed_dq > 0.0:
            total_abs = abs(prev_pos) + abs(signed_dq)
            avg_entry_prices[fill.symbol] = (
                abs(prev_pos) * prev_avg + abs(signed_dq) * px
            ) / total_abs
        else:
            closed = min(abs(prev_pos), abs(signed_dq))
            direction = 1.0 if prev_pos > 0.0 else -1.0
            realized_delta = closed * (px - prev_avg) * direction
            if abs(new_pos) <= _ZERO_QTY_TOL:
                avg_entry_prices.pop(fill.symbol, None)
            elif prev_pos * new_pos < 0.0:
                avg_entry_prices[fill.symbol] = px

        if abs(new_pos) <= _ZERO_QTY_TOL:
            positions.pop(fill.symbol, None)
            avg_entry_prices.pop(fill.symbol, None)
        else:
            positions[fill.symbol] = new_pos
        return new_cash, realized_delta

    def _apply_fill_perp_margin_staged(
        self,
        fill: FillEvent,
        *,
        cash_usd: float,
        positions: dict[str, float],
        avg_entry_prices: dict[str, float],
    ) -> tuple[float, float]:
        qty = fill.quantity
        px = fill.fill_price
        fee = fill.fee_usd
        prev_pos = positions.get(fill.symbol, 0.0)
        prev_avg = avg_entry_prices.get(fill.symbol, 0.0)
        signed_dq = qty if fill.side == "buy" else -qty
        new_pos = prev_pos + signed_dq

        realized_delta = 0.0
        if abs(prev_pos) <= _ZERO_QTY_TOL:
            if abs(new_pos) > _ZERO_QTY_TOL:
                avg_entry_prices[fill.symbol] = px
        elif prev_pos * signed_dq > 0.0:
            total_abs = abs(prev_pos) + abs(signed_dq)
            avg_entry_prices[fill.symbol] = (
                abs(prev_pos) * prev_avg + abs(signed_dq) * px
            ) / total_abs
        else:
            closed = min(abs(prev_pos), abs(signed_dq))
            direction = 1.0 if prev_pos > 0.0 else -1.0
            realized_delta = closed * (px - prev_avg) * direction
            if abs(new_pos) <= _ZERO_QTY_TOL:
                avg_entry_prices.pop(fill.symbol, None)
            elif prev_pos * new_pos < 0.0:
                avg_entry_prices[fill.symbol] = px

        new_cash = cash_usd + realized_delta - fee
        if abs(new_pos) <= _ZERO_QTY_TOL:
            positions.pop(fill.symbol, None)
            avg_entry_prices.pop(fill.symbol, None)
        else:
            positions[fill.symbol] = new_pos
        return new_cash, realized_delta

    def step_period(
        self,
        *,
        as_of_utc: datetime,
        fills: Sequence[FillEvent],
        mark_prices: Mapping[str, float],
        cashflows_usd: float = 0.0,
    ) -> PeriodStepResult:
        """Advance portfolio by one period atomically; fail closed on missing marks or errors."""
        if self.busted:
            raise RuntimeError("模拟账户已爆仓停机，禁止继续推进")
        ts = _require_utc(as_of_utc, "as_of_utc")
        if ts <= self.last_as_of_utc:
            raise ValueError("as_of_utc 必须严格晚于上一期时间戳")
        cf = _require_finite_float(cashflows_usd, "cashflows_usd")

        validated_marks: dict[str, float] = {}
        for sym, px in mark_prices.items():
            if not isinstance(sym, str) or not sym.strip():
                raise ValueError(f"mark_prices 标的符号无效：{sym!r}")
            validated_marks[sym] = _require_pos_float(px, f"mark_prices[{sym!r}]")

        prev_positions = dict(self.positions)
        prev_marks = dict(self.last_mark_prices)
        prev_equity = self.last_equity_usd

        prev_fill_time: datetime | None = None
        for idx, fill in enumerate(fills):
            if not (self.last_as_of_utc < fill.fill_time <= ts):
                raise ValueError(
                    f"第 {idx} 笔成交时间 {fill.fill_time.isoformat()} "
                    f"不在本期因果窗口 ({self.last_as_of_utc.isoformat()}, {ts.isoformat()}] 内"
                )
            if prev_fill_time is not None and fill.fill_time < prev_fill_time:
                raise ValueError(f"第 {idx} 笔成交时间未按时间非降序排列")
            prev_fill_time = fill.fill_time

        # Pre-check prior and ending mark completeness BEFORE any staged or live mutation.
        missing_prev_marks = sorted(sym for sym in prev_positions if sym not in prev_marks)
        if missing_prev_marks:
            raise ValueError(
                "缺失期初持仓上一期盯市价（missing_prev_mark_price）："
                f"{', '.join(missing_prev_marks)}，拒绝推进账户状态"
            )

        required_symbols = sorted(set(prev_positions) | {f.symbol for f in fills})
        missing_marks = [sym for sym in required_symbols if sym not in validated_marks]
        if missing_marks:
            raise ValueError(
                f"缺失本期盯市价（missing_mark_price）：{', '.join(missing_marks)}，"
                f"拒绝推进账户状态（区间 {self.last_as_of_utc.isoformat()} -> {ts.isoformat()}）"
            )

        # Apply fills, cashflows, mark-to-market, and reconciliation strictly on staged state.
        staged_cash = self.cash_usd
        staged_positions = dict(self.positions)
        staged_avg_entry = dict(self.avg_entry_prices)
        errors: list[str] = []

        period_fees = 0.0
        period_realized = 0.0
        for fill in fills:
            period_fees += fill.fee_usd
            if self.accounting_mode == "cash_and_holdings":
                staged_cash, realized_delta = self._apply_fill_cash_and_holdings_staged(
                    fill,
                    cash_usd=staged_cash,
                    positions=staged_positions,
                    avg_entry_prices=staged_avg_entry,
                    errors=errors,
                )
            else:
                staged_cash, realized_delta = self._apply_fill_perp_margin_staged(
                    fill,
                    cash_usd=staged_cash,
                    positions=staged_positions,
                    avg_entry_prices=staged_avg_entry,
                )
            period_realized += realized_delta

        staged_cash += cf

        # Defensive check: every remaining position must have an explicit validated mark.
        missing_post_marks = sorted(sym for sym in staged_positions if sym not in validated_marks)
        if missing_post_marks:
            raise ValueError(
                f"缺失期末持仓盯市价（missing_mark_price）：{', '.join(missing_post_marks)}，"
                "拒绝推进账户状态"
            )

        # Mark-to-market equity and exposure calculation (no implicit fallback prices).
        gross_exposure = 0.0
        net_exposure = 0.0
        unrealized_pnl = 0.0
        holdings_value = 0.0
        for sym in sorted(staged_positions):
            pos = staged_positions[sym]
            mark = validated_marks[sym]
            holdings_value += pos * mark
            avg_px = staged_avg_entry[sym]
            unrealized_pnl += pos * (mark - avg_px)
            gross_exposure += abs(pos * mark)
            net_exposure += pos * mark

        if self.accounting_mode == "cash_and_holdings":
            equity = staged_cash + holdings_value
        else:
            equity = staged_cash + unrealized_pnl

        # Independent exact algebraic reconciliation of equity change.
        holding_pnl = 0.0
        for sym in sorted(prev_positions):
            prev_pos = prev_positions[sym]
            holding_pnl += prev_pos * (validated_marks[sym] - prev_marks[sym])
        trade_pnl = 0.0
        for fill in fills:
            side_sign = 1.0 if fill.side == "buy" else -1.0
            trade_pnl += (
                side_sign * fill.quantity * (validated_marks[fill.symbol] - fill.fill_price)
            )
        expected_equity = prev_equity + holding_pnl + trade_pnl - period_fees + cf
        recon_diff = equity - expected_equity
        tol = max(1e-6, 1e-9 * max(abs(prev_equity), abs(equity), 1.0))
        if abs(recon_diff) > tol:
            errors.append(f"equity_identity_mismatch:{recon_diff:.6e}")

        if errors:
            raise ValueError(
                f"账户推进对账或仓位约束校验失败，已拒绝推进且保持原状态不变：{', '.join(errors)}"
            )

        account_bust = equity <= 0.0 or prev_equity <= 0.0
        staged_busted = self.busted or account_bust
        period_ret = (
            (-1.0 if prev_equity > 0.0 else 0.0)
            if account_bust
            else ((equity - prev_equity) / prev_equity)
        )

        staged_peak = max(self.peak_equity_usd, equity)
        if staged_peak <= 0.0 or equity <= 0.0:
            drawdown_pct = 1.0
        else:
            drawdown_pct = max(0.0, (staged_peak - equity) / staged_peak)

        net_exp_ratio = (net_exposure / equity) if equity > 0.0 else 0.0
        staged_last_marks = {sym: validated_marks[sym] for sym in sorted(staged_positions)}

        # Atomic commit: only reached when all validations and exact reconciliation succeed.
        self.cash_usd = staged_cash
        self.positions = staged_positions
        self.avg_entry_prices = staged_avg_entry
        self.cumulative_fees_usd += period_fees
        self.cumulative_realized_pnl_usd += period_realized
        self.cumulative_cashflows_usd += cf
        self.busted = staged_busted
        self.peak_equity_usd = staged_peak
        self.last_as_of_utc = ts
        self.last_equity_usd = equity
        self.last_mark_prices = staged_last_marks

        return PeriodStepResult(
            as_of_utc=ts,
            prev_equity_usd=prev_equity,
            equity_usd=equity,
            expected_equity_usd=expected_equity,
            reconciliation_diff_usd=recon_diff,
            reconciliation_ok=True,
            reconciliation_errors=(),
            period_net_return=period_ret,
            cash_usd=self.cash_usd,
            realized_pnl_usd=period_realized,
            unrealized_pnl_usd=unrealized_pnl,
            fees_usd=period_fees,
            cashflows_usd=cf,
            peak_equity_usd=self.peak_equity_usd,
            drawdown_pct=drawdown_pct,
            gross_exposure_usd=gross_exposure,
            net_exposure_usd=net_exposure,
            net_exposure_ratio=net_exp_ratio,
            account_bust=account_bust,
        )
