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

    def _apply_fill_cash_and_holdings(self, fill: FillEvent, errors: list[str]) -> float:
        qty = fill.quantity
        px = fill.fill_price
        fee = fill.fee_usd
        prev_pos = self.positions.get(fill.symbol, 0.0)
        signed_dq = qty if fill.side == "buy" else -qty
        new_pos = prev_pos + signed_dq
        if not self.allow_short and new_pos < -_ZERO_QTY_TOL:
            errors.append(f"short_disallowed:{fill.symbol}")
        self.cash_usd -= signed_dq * px + fee
        if not self.allow_margin_cash and self.cash_usd < -1e-6:
            errors.append(f"negative_cash_disallowed:{fill.symbol}")

        realized_delta = 0.0
        prev_avg = self.avg_entry_prices.get(fill.symbol, 0.0)
        if abs(prev_pos) <= _ZERO_QTY_TOL:
            if abs(new_pos) > _ZERO_QTY_TOL:
                self.avg_entry_prices[fill.symbol] = px
        elif prev_pos * signed_dq > 0.0:
            total_abs = abs(prev_pos) + abs(signed_dq)
            self.avg_entry_prices[fill.symbol] = (
                abs(prev_pos) * prev_avg + abs(signed_dq) * px
            ) / total_abs
        else:
            closed = min(abs(prev_pos), abs(signed_dq))
            direction = 1.0 if prev_pos > 0.0 else -1.0
            realized_delta = closed * (px - prev_avg) * direction
            if abs(new_pos) <= _ZERO_QTY_TOL:
                self.avg_entry_prices.pop(fill.symbol, None)
            elif prev_pos * new_pos < 0.0:
                self.avg_entry_prices[fill.symbol] = px

        if abs(new_pos) <= _ZERO_QTY_TOL:
            self.positions.pop(fill.symbol, None)
            self.avg_entry_prices.pop(fill.symbol, None)
        else:
            self.positions[fill.symbol] = new_pos
        return realized_delta

    def _apply_fill_perp_margin(self, fill: FillEvent) -> float:
        qty = fill.quantity
        px = fill.fill_price
        fee = fill.fee_usd
        prev_pos = self.positions.get(fill.symbol, 0.0)
        prev_avg = self.avg_entry_prices.get(fill.symbol, 0.0)
        signed_dq = qty if fill.side == "buy" else -qty
        new_pos = prev_pos + signed_dq

        realized_delta = 0.0
        if abs(prev_pos) <= _ZERO_QTY_TOL:
            if abs(new_pos) > _ZERO_QTY_TOL:
                self.avg_entry_prices[fill.symbol] = px
        elif prev_pos * signed_dq > 0.0:
            total_abs = abs(prev_pos) + abs(signed_dq)
            self.avg_entry_prices[fill.symbol] = (
                abs(prev_pos) * prev_avg + abs(signed_dq) * px
            ) / total_abs
        else:
            closed = min(abs(prev_pos), abs(signed_dq))
            direction = 1.0 if prev_pos > 0.0 else -1.0
            realized_delta = closed * (px - prev_avg) * direction
            if abs(new_pos) <= _ZERO_QTY_TOL:
                self.avg_entry_prices.pop(fill.symbol, None)
            elif prev_pos * new_pos < 0.0:
                self.avg_entry_prices[fill.symbol] = px

        self.cash_usd += realized_delta - fee
        if abs(new_pos) <= _ZERO_QTY_TOL:
            self.positions.pop(fill.symbol, None)
            self.avg_entry_prices.pop(fill.symbol, None)
        else:
            self.positions[fill.symbol] = new_pos
        return realized_delta

    def step_period(
        self,
        *,
        as_of_utc: datetime,
        fills: Sequence[FillEvent],
        mark_prices: Mapping[str, float],
        cashflows_usd: float = 0.0,
    ) -> PeriodStepResult:
        """Advance portfolio by one period, apply fills/cashflows, mark to market, and reconcile."""
        if self.busted:
            raise RuntimeError("模拟账户已爆仓停机，禁止继续推进")
        ts = _require_utc(as_of_utc, "as_of_utc")
        if ts <= self.last_as_of_utc:
            raise ValueError("as_of_utc 必须严格晚于上一期时间戳")
        cf = _require_finite_float(cashflows_usd, "cashflows_usd")

        validated_marks: dict[str, float] = {}
        for sym, px in mark_prices.items():
            validated_marks[sym] = _require_pos_float(px, f"mark_prices[{sym!r}]")

        errors: list[str] = []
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

        period_fees = 0.0
        period_realized = 0.0
        for fill in fills:
            period_fees += fill.fee_usd
            if self.accounting_mode == "cash_and_holdings":
                period_realized += self._apply_fill_cash_and_holdings(fill, errors)
            else:
                period_realized += self._apply_fill_perp_margin(fill)

        self.cash_usd += cf
        self.cumulative_fees_usd += period_fees
        self.cumulative_realized_pnl_usd += period_realized
        self.cumulative_cashflows_usd += cf

        needed_symbols = set(prev_positions) | set(self.positions) | {f.symbol for f in fills}
        missing_marks = sorted(sym for sym in needed_symbols if sym not in validated_marks)
        for sym in missing_marks:
            errors.append(f"missing_mark_price:{sym}")

        # Mark-to-market equity and exposure calculation.
        gross_exposure = 0.0
        net_exposure = 0.0
        unrealized_pnl = 0.0
        holdings_value = 0.0
        for sym, pos in self.positions.items():
            mark = validated_marks.get(
                sym, prev_marks.get(sym, self.avg_entry_prices.get(sym, 0.0))
            )
            holdings_value += pos * mark
            avg_px = self.avg_entry_prices.get(sym, mark)
            unrealized_pnl += pos * (mark - avg_px)
            gross_exposure += abs(pos * mark)
            net_exposure += pos * mark

        if self.accounting_mode == "cash_and_holdings":
            equity = self.cash_usd + holdings_value
        else:
            equity = self.cash_usd + unrealized_pnl

        # Independent exact algebraic reconciliation of equity change.
        if not missing_marks:
            holding_pnl = 0.0
            for sym, prev_pos in prev_positions.items():
                if sym not in prev_marks:
                    errors.append(f"missing_prev_mark_price:{sym}")
                    continue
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
        else:
            expected_equity = prev_equity
            recon_diff = equity - expected_equity

        account_bust = equity <= 0.0 or prev_equity <= 0.0
        if account_bust:
            self.busted = True
            period_ret = -1.0 if prev_equity > 0.0 else 0.0
        else:
            period_ret = (equity - prev_equity) / prev_equity

        if equity > self.peak_equity_usd:
            self.peak_equity_usd = equity
        if self.peak_equity_usd <= 0.0 or equity <= 0.0:
            drawdown_pct = 1.0
        else:
            drawdown_pct = max(0.0, (self.peak_equity_usd - equity) / self.peak_equity_usd)

        net_exp_ratio = (net_exposure / equity) if equity > 0.0 else 0.0
        recon_ok = len(errors) == 0
        self.total_reconciliation_errors += len(errors)

        self.last_as_of_utc = ts
        self.last_equity_usd = equity
        self.last_mark_prices = {
            sym: validated_marks[sym] for sym in self.positions if sym in validated_marks
        }

        return PeriodStepResult(
            as_of_utc=ts,
            prev_equity_usd=prev_equity,
            equity_usd=equity,
            expected_equity_usd=expected_equity,
            reconciliation_diff_usd=recon_diff,
            reconciliation_ok=recon_ok,
            reconciliation_errors=tuple(errors),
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
