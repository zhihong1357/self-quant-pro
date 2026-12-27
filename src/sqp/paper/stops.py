"""Pre-committed strategy stop conditions for G6 paper trading (Decision 0059, roadmap G6).

Every strategy entering G6 must freeze a `StopConditionsSpec` BEFORE the paper-trading
session starts and anchor its `spec_sha256()` inside every append-only daily record:
- Thresholds may only be EQUAL TO or STRICTER than `config/protocol.toml [paper_trading]`.
- Drawdown in sigma units uses the pre-committed ex-ante `expected_annual_vol` so a sudden
  volatility spike during a crash cannot mask a `3.5σ` hard drawdown breach.
- Once any hard stop triggers, `StopMonitor` latches `halted = True` irreversibly.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqp.paper.simulator import (
    _require_nonempty_str,
    _require_pos_float,
    _require_utc,
)
from sqp.research import calibration, gates, verdict

UniverseId = Literal["U1", "U2"]
ReturnBasis = Literal["excess_over_risk_free", "self_financing_long_short"]


def _require_int_in_range(value: int, label: str, *, lo: int, hi: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} 必须是整数")
    if value < lo or (hi is not None and value > hi):
        bound = f"[{lo}, {hi}]" if hi is not None else f">= {lo}"
        raise ValueError(f"{label} 必须满足 {bound}")
    return value


def _cusum_to_dict(spec: gates.CusumSpec | None) -> dict[str, float] | None:
    if spec is None:
        return None
    return {
        "baseline_sharpe_annual": float(spec.baseline_sharpe_annual),
        "periods_per_year": float(spec.periods_per_year),
        "warn_h": float(spec.warn_h),
        "retire_h": float(spec.retire_h),
        "haircut": float(spec.haircut),
        "slack_fraction": float(spec.slack_fraction),
    }


def _cusum_from_dict(raw: object) -> gates.CusumSpec | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("cusum_spec 必须是字典或 null")
    return gates.CusumSpec(
        baseline_sharpe_annual=_require_pos_float(
            raw.get("baseline_sharpe_annual"), "cusum_spec.baseline_sharpe_annual"
        ),
        periods_per_year=_require_pos_float(
            raw.get("periods_per_year"), "cusum_spec.periods_per_year"
        ),
        warn_h=_require_pos_float(raw.get("warn_h"), "cusum_spec.warn_h"),
        retire_h=_require_pos_float(raw.get("retire_h"), "cusum_spec.retire_h"),
        haircut=_require_pos_float(raw.get("haircut", 0.5), "cusum_spec.haircut"),
        slack_fraction=_require_pos_float(
            raw.get("slack_fraction", 0.5), "cusum_spec.slack_fraction"
        ),
    )


@dataclass(frozen=True)
class StopConditionsSpec:
    """Immutable, pre-committed stop rules for one G6 paper-trading strategy."""

    strategy_id: str
    universe: UniverseId
    return_basis: ReturnBasis
    expected_annual_vol: float
    hard_drawdown_cap_sigma: float = 3.5
    max_hard_drawdown_pct: float | None = None
    max_daily_loss_pct: float = 0.05
    max_reconciliation_errors: int = 0
    max_data_gap_periods: int = 1
    min_periods_for_t_hac_stop: int = 21
    cusum_spec: gates.CusumSpec | None = None

    def __post_init__(self) -> None:
        sid = _require_nonempty_str(self.strategy_id, "strategy_id")
        if any(ch in sid for ch in ("/", "\\", "..", " ")):
            raise ValueError("strategy_id 不能包含路径分隔符或空格")
        if self.universe not in ("U1", "U2"):
            raise ValueError(f"不支持的研究宇宙：{self.universe!r}（仅允许 U1 / U2）")
        if self.return_basis not in ("excess_over_risk_free", "self_financing_long_short"):
            raise ValueError(
                f"不支持的收益口径：{self.return_basis!r}"
                "（仅允许 excess_over_risk_free / self_financing_long_short）"
            )
        vol = _require_pos_float(self.expected_annual_vol, "expected_annual_vol")
        dd_sig = _require_pos_float(self.hard_drawdown_cap_sigma, "hard_drawdown_cap_sigma")
        max_dd = self.max_hard_drawdown_pct
        if max_dd is not None:
            max_dd = _require_pos_float(max_dd, "max_hard_drawdown_pct")
            if max_dd >= 1.0:
                raise ValueError("max_hard_drawdown_pct 必须严格小于 1.0")
            object.__setattr__(self, "max_hard_drawdown_pct", max_dd)
        daily_loss = _require_pos_float(self.max_daily_loss_pct, "max_daily_loss_pct")
        if daily_loss >= 1.0:
            raise ValueError("max_daily_loss_pct 必须严格小于 1.0")
        recon_max = _require_int_in_range(
            self.max_reconciliation_errors, "max_reconciliation_errors", lo=0, hi=0
        )
        gap_max = _require_int_in_range(self.max_data_gap_periods, "max_data_gap_periods", lo=1)
        min_t_n = _require_int_in_range(
            self.min_periods_for_t_hac_stop, "min_periods_for_t_hac_stop", lo=20
        )
        if self.cusum_spec is not None and not isinstance(self.cusum_spec, gates.CusumSpec):
            raise ValueError("cusum_spec 必须是 CusumSpec 实例或 None")

        object.__setattr__(self, "strategy_id", sid)
        object.__setattr__(self, "expected_annual_vol", vol)
        object.__setattr__(self, "hard_drawdown_cap_sigma", dd_sig)
        object.__setattr__(self, "max_daily_loss_pct", daily_loss)
        object.__setattr__(self, "max_reconciliation_errors", recon_max)
        object.__setattr__(self, "max_data_gap_periods", gap_max)
        object.__setattr__(self, "min_periods_for_t_hac_stop", min_t_n)

    def to_dict(self) -> dict[str, object]:
        return {
            "strategy_id": self.strategy_id,
            "universe": self.universe,
            "return_basis": self.return_basis,
            "expected_annual_vol": float(self.expected_annual_vol),
            "hard_drawdown_cap_sigma": float(self.hard_drawdown_cap_sigma),
            "max_hard_drawdown_pct": (
                float(self.max_hard_drawdown_pct)
                if self.max_hard_drawdown_pct is not None
                else None
            ),
            "max_daily_loss_pct": float(self.max_daily_loss_pct),
            "max_reconciliation_errors": int(self.max_reconciliation_errors),
            "max_data_gap_periods": int(self.max_data_gap_periods),
            "min_periods_for_t_hac_stop": int(self.min_periods_for_t_hac_stop),
            "cusum_spec": _cusum_to_dict(self.cusum_spec),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, object]) -> StopConditionsSpec:
        if not isinstance(raw, dict):
            raise ValueError("停止条件对象必须是 JSON 字典")
        return cls(
            strategy_id=raw.get("strategy_id"),  # type: ignore[arg-type]
            universe=raw.get("universe"),  # type: ignore[arg-type]
            return_basis=raw.get("return_basis"),  # type: ignore[arg-type]
            expected_annual_vol=raw.get("expected_annual_vol"),  # type: ignore[arg-type]
            hard_drawdown_cap_sigma=raw.get("hard_drawdown_cap_sigma", 3.5),  # type: ignore[arg-type]
            max_hard_drawdown_pct=raw.get("max_hard_drawdown_pct"),  # type: ignore[arg-type]
            max_daily_loss_pct=raw.get("max_daily_loss_pct", 0.05),  # type: ignore[arg-type]
            max_reconciliation_errors=raw.get("max_reconciliation_errors", 0),  # type: ignore[arg-type]
            max_data_gap_periods=raw.get("max_data_gap_periods", 1),  # type: ignore[arg-type]
            min_periods_for_t_hac_stop=raw.get("min_periods_for_t_hac_stop", 21),  # type: ignore[arg-type]
            cusum_spec=_cusum_from_dict(raw.get("cusum_spec")),
        )

    def spec_sha256(self) -> str:
        canonical = json.dumps(
            self.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()


def validate_stop_conditions(
    spec: StopConditionsSpec,
    protocol: verdict.ProtocolSpec,
) -> None:
    """Enforce `spec` is at least as strict as frozen `config/protocol.toml [paper_trading]`."""
    if spec.return_basis not in protocol.allowed_return_bases:
        raise ValueError(
            f"停止条件收益口径 {spec.return_basis!r} 不在规程允许清单 "
            f"{protocol.allowed_return_bases} 中"
        )
    if spec.hard_drawdown_cap_sigma > protocol.paper_hard_drawdown_cap_sigma + 1e-12:
        raise ValueError(
            f"停止条件 hard_drawdown_cap_sigma ({spec.hard_drawdown_cap_sigma:g}) "
            f"不能宽松于冻结规程上限 ({protocol.paper_hard_drawdown_cap_sigma:g})"
        )
    if spec.max_reconciliation_errors != 0:
        raise ValueError("停止条件 max_reconciliation_errors 必须严格为 0")
    if spec.cusum_spec is not None:
        expected_ppy = 365.0 if spec.universe == "U1" else 252.0
        if not math.isclose(spec.cusum_spec.periods_per_year, expected_ppy, abs_tol=1e-9):
            raise ValueError(
                f"CUSUM periods_per_year ({spec.cusum_spec.periods_per_year:g}) "
                f"与宇宙 {spec.universe} 日频标准 ({expected_ppy:g}) 不一致"
            )


@dataclass(frozen=True)
class StopCheckResult:
    """Outcome of evaluating pre-committed stop conditions at one period step."""

    as_of_utc: datetime
    halted: bool
    hard_stop_triggered: bool
    warn_triggered: bool
    hard_stop_reasons: tuple[str, ...]
    warn_reasons: tuple[str, ...]
    drawdown_sigma: float
    cusum_state: str
    t_hac_zero: float | None


def evaluate_cusum_state(
    excess_returns: Sequence[float],
    spec: StopConditionsSpec,
    *,
    periods_per_year: float,
) -> str:
    """Evaluate Layer 2 one-sided downward Page CUSUM using pre-committed ex-ante per-period vol."""
    if spec.cusum_spec is None or not excess_returns:
        return "normal"
    period_vol = spec.expected_annual_vol / math.sqrt(periods_per_year)
    z_vals = [float(r) / period_vol for r in excess_returns]
    return gates.run_cusum_kill_switch(z_vals, spec.cusum_spec).final_state


class StopMonitor:
    """Stateful pre-committed stop monitor with an irreversible hard-stop latch."""

    def __init__(
        self,
        spec: StopConditionsSpec,
        protocol: verdict.ProtocolSpec | None = None,
    ) -> None:
        self.protocol = protocol if protocol is not None else verdict.load_protocol_spec()
        validate_stop_conditions(spec, self.protocol)
        self.spec = spec
        self.periods_per_year: float = 365.0 if spec.universe == "U1" else 252.0
        self.halted: bool = False
        self.halt_timestamp: datetime | None = None
        self.halt_reasons: tuple[str, ...] = ()
        self._consecutive_data_gaps: int = 0
        self._excess_returns: list[float] = []

    def check_step(
        self,
        *,
        as_of_utc: datetime,
        period_net_return: float,
        period_excess_return: float,
        drawdown_pct: float,
        reconciliation_errors: int = 0,
        runtime_errors: int = 0,
        data_gap: bool = False,
        account_bust: bool = False,
    ) -> StopCheckResult:
        """Evaluate all pre-committed stop triggers on one completed period."""
        ts = _require_utc(as_of_utc, "as_of_utc")
        if self.halted:
            dd_sig = float(drawdown_pct) / self.spec.expected_annual_vol
            return StopCheckResult(
                as_of_utc=ts,
                halted=True,
                hard_stop_triggered=False,
                warn_triggered=False,
                hard_stop_reasons=self.halt_reasons,
                warn_reasons=(),
                drawdown_sigma=dd_sig,
                cusum_state=evaluate_cusum_state(
                    self._excess_returns, self.spec, periods_per_year=self.periods_per_year
                ),
                t_hac_zero=None,
            )

        if (
            isinstance(period_net_return, bool)
            or isinstance(period_excess_return, bool)
            or isinstance(drawdown_pct, bool)
            or not (
                math.isfinite(period_net_return)
                and math.isfinite(period_excess_return)
                and math.isfinite(drawdown_pct)
            )
        ):
            raise ValueError("止损检查输入包含非有限或布尔数值")
        if drawdown_pct < 0.0 or drawdown_pct > 1.0:
            raise ValueError("drawdown_pct 必须在 [0.0, 1.0] 之间")
        if (
            isinstance(reconciliation_errors, bool)
            or not isinstance(reconciliation_errors, int)
            or reconciliation_errors < 0
        ):
            raise ValueError("reconciliation_errors 必须是非负整数")
        if (
            isinstance(runtime_errors, bool)
            or not isinstance(runtime_errors, int)
            or runtime_errors < 0
        ):
            raise ValueError("runtime_errors 必须是非负整数")
        if type(data_gap) is not bool or type(account_bust) is not bool:
            raise ValueError("data_gap 与 account_bust 必须是布尔值")

        if data_gap:
            self._consecutive_data_gaps += 1
        else:
            self._consecutive_data_gaps = 0
            self._excess_returns.append(float(period_excess_return))

        hard_reasons: list[str] = []
        warn_reasons: list[str] = []

        if account_bust:
            hard_reasons.append("account_bust")
        if reconciliation_errors > self.spec.max_reconciliation_errors:
            hard_reasons.append("reconciliation_error")
        if runtime_errors > 0:
            hard_reasons.append("runtime_error")
        if self._consecutive_data_gaps >= self.spec.max_data_gap_periods:
            hard_reasons.append("data_gap_breach")
        if period_net_return <= -self.spec.max_daily_loss_pct:
            hard_reasons.append("daily_loss_breach")

        dd_sigma = drawdown_pct / self.spec.expected_annual_vol
        if dd_sigma > self.spec.hard_drawdown_cap_sigma:
            hard_reasons.append("hard_drawdown_sigma_breach")
        if (
            self.spec.max_hard_drawdown_pct is not None
            and drawdown_pct > self.spec.max_hard_drawdown_pct
        ):
            hard_reasons.append("hard_drawdown_pct_breach")

        cusum_state = evaluate_cusum_state(
            self._excess_returns, self.spec, periods_per_year=self.periods_per_year
        )
        if cusum_state == "retired":
            hard_reasons.append("cusum_retired")
        elif cusum_state == "warn":
            warn_reasons.append("cusum_warn")

        t_hac_val: float | None = None
        n = len(self._excess_returns)
        if n >= self.spec.min_periods_for_t_hac_stop:
            mean_ex = sum(self._excess_returns) / n
            ss_ex = sum((v - mean_ex) ** 2 for v in self._excess_returns)
            has_var = max(self._excess_returns) != min(
                self._excess_returns
            ) and ss_ex > 1e-24 * n * max(1.0, mean_ex * mean_ex)
            if not has_var:
                if mean_ex < -1e-12:
                    hard_reasons.append("constant_negative_return")
            else:
                ev = calibration.evaluate_return_series(
                    self._excess_returns,
                    periods_per_year=self.periods_per_year,
                    trials=1,
                    drop_best_periods=0,
                    ewc_nu=self.protocol.ewc_long_run_variance_nu,
                )
                t_hac_val = ev.t_stat_hac
                if t_hac_val <= self.protocol.paper_hard_fail_t_hac_zero:
                    hard_reasons.append("t_hac_hard_fail")
                elif t_hac_val <= self.protocol.paper_warn_t_hac_zero:
                    warn_reasons.append("t_hac_warn")

        hard_triggered = bool(hard_reasons)
        if hard_triggered:
            self.halted = True
            self.halt_timestamp = ts
            self.halt_reasons = tuple(hard_reasons)

        return StopCheckResult(
            as_of_utc=ts,
            halted=self.halted,
            hard_stop_triggered=hard_triggered,
            warn_triggered=bool(warn_reasons),
            hard_stop_reasons=tuple(hard_reasons),
            warn_reasons=tuple(warn_reasons),
            drawdown_sigma=dd_sigma,
            cusum_state=cusum_state,
            t_hac_zero=t_hac_val,
        )
