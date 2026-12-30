"""Pre-committed strategy stop & rebalance-schedule spec for G6 paper trading (Decision 0059).

Every strategy entering G6 must freeze a `StopConditionsSpec` BEFORE Day 1 and anchor its
`spec_sha256()` inside every append-only daily record:
- Thresholds may only be EQUAL TO or STRICTER than frozen `config/protocol.toml`
  (`[paper_trading]`, `[kill_switch]`, and `[parsimony]`).
- Layer 2 Page CUSUM (`cusum_spec`) is MANDATORY (cannot be omitted to bypass monitoring)
  and validated against frozen `[kill_switch]` (`haircut >= 0.50`, `slack_fraction == 0.50`,
  `warn_h <= 0.70 * retire_h`, and matching daily `periods_per_year`).
- Pre-committed rebalance schedule (`rebalance_cadence`, optional `rebalance_weekday`,
  `min_cycle_fill_ratio` defaulting to `1.0`, and `max_incomplete_cycles` defaulting to `0`)
  defines what qualifies as a complete rebalance cycle for dual-clock E5 accounting.
- Drawdown in sigma units and G6 daily CUSUM standardization use pre-committed ex-ante
  `expected_annual_vol` so monitoring is active from Day 1 and crash-time volatility spikes
  cannot mask drawdowns or decay.
- Once any hard stop triggers, `StopMonitor` latches `halted = True` irreversibly.
"""

from __future__ import annotations

import calendar as pycalendar
import hashlib
import json
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal

from sqp import config
from sqp.paper.simulator import (
    _require_nonempty_str,
    _require_pos_float,
    _require_utc,
)
from sqp.research import calendar, calibration, gates, verdict

UniverseId = Literal["U1", "U2"]
ReturnBasis = Literal["excess_over_risk_free", "self_financing_long_short"]
RebalanceCadence = Literal["daily", "weekly", "monthly"]

_DEFAULT_PROTOCOL_FILE = Path(__file__).resolve().parents[3] / config.PROTOCOL_PATH
_STRATEGY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _require_int_in_range(value: int, label: str, *, lo: int, hi: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} 必须是整数")
    if value < lo or (hi is not None and value > hi):
        bound = f"[{lo}, {hi}]" if hi is not None else f">= {lo}"
        raise ValueError(f"{label} 必须满足 {bound}")
    return value


def _cusum_to_dict(spec: gates.CusumSpec) -> dict[str, float]:
    return {
        "baseline_sharpe_annual": float(spec.baseline_sharpe_annual),
        "periods_per_year": float(spec.periods_per_year),
        "warn_h": float(spec.warn_h),
        "retire_h": float(spec.retire_h),
        "haircut": float(spec.haircut),
        "slack_fraction": float(spec.slack_fraction),
    }


def _cusum_from_dict(raw: object) -> gates.CusumSpec:
    if not isinstance(raw, dict):
        raise ValueError("cusum_spec 必填且必须是 JSON 字典（规程 [kill_switch] 强制启用）")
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


def scheduled_rebalance_dates(
    calendar_id: str,
    start: date,
    end: date,
    cadence: RebalanceCadence,
    rebalance_weekday: int | None = None,
) -> tuple[date, ...]:
    """Return canonical, window-end-invariant scheduled rebalance dates inside `[start, end]`.

    Unlike `calendar.expected_segment_dates` (which marks the end of a fixed research segment),
    G6 paper trading evaluates an expanding rolling window `[start, end]`. To guarantee strict
    prefix stability (advancing `end` never shifts or invalidates prior scheduled dates):
    - `daily`: every frozen trading day in `[start, end]`.
    - `weekly` with `rebalance_weekday=None`: for every COMPLETE ISO week `[Mon..Sun]`
      overlapping `[start, end]`, picks the actual last trading day of that full ISO week
      (e.g. Sunday for crypto, Friday or pre-holiday Thursday for NYSE), then keeps only dates
      inside `[start, end]`. Incomplete trailing weeks are NOT emitted prematurely.
    - `weekly` with `rebalance_weekday` in `0..6` (Mon=0..Sun=6): for every COMPLETE ISO week
      overlapping `[start, end]`, picks that exact weekday if it is a trading day, otherwise
      the next trading day in the same ISO week (or last earlier trading day if none follows),
      then keeps only dates inside `[start, end]`.
    - `monthly`: for every COMPLETE calendar month overlapping `[start, end]`, picks the actual
      last trading day of that full calendar month (accounting for weekends and holidays), then
      keeps only dates inside `[start, end]`. Incomplete trailing months are NOT emitted early.
    """
    if cadence not in ("daily", "weekly", "monthly"):
        raise ValueError(f"不支持的调仓频率：{cadence!r}")
    if rebalance_weekday is not None:
        if cadence != "weekly":
            raise ValueError("只有 weekly 调仓频率才能指定 rebalance_weekday")
        _require_int_in_range(rebalance_weekday, "rebalance_weekday", lo=0, hi=6)
    if type(start) is not date or type(end) is not date or start > end:
        raise ValueError(f"非法日期区间：[{start!r}, {end!r}]")

    if cadence == "daily":
        return calendar.expected_segment_dates(calendar_id, start, end, frequency="daily")

    if cadence == "weekly":
        pad_start = start - timedelta(days=start.weekday())
        pad_end = end + timedelta(days=6 - end.weekday())
        all_days = calendar.expected_segment_dates(
            calendar_id, pad_start, pad_end, frequency="daily"
        )
        by_week: dict[tuple[int, int], list[date]] = {}
        for d in all_days:
            iso = d.isocalendar()
            by_week.setdefault((iso.year, iso.week), []).append(d)

        picked: list[date] = []
        for week_key in sorted(by_week):
            week_days = by_week[week_key]
            if rebalance_weekday is None:
                chosen = week_days[-1]
            else:
                exact = [d for d in week_days if d.weekday() == rebalance_weekday]
                if exact:
                    chosen = exact[0]
                else:
                    after = [d for d in week_days if d.weekday() > rebalance_weekday]
                    chosen = after[0] if after else week_days[-1]
            if start <= chosen <= end:
                picked.append(chosen)
        return tuple(picked)

    # cadence == "monthly": evaluate full calendar months covering [start, end]
    pad_start = date(start.year, start.month, 1)
    last_dom = pycalendar.monthrange(end.year, end.month)[1]
    pad_end = date(end.year, end.month, last_dom)
    all_days = calendar.expected_segment_dates(calendar_id, pad_start, pad_end, frequency="daily")
    by_month: dict[tuple[int, int], list[date]] = {}
    for d in all_days:
        by_month.setdefault((d.year, d.month), []).append(d)

    picked = []
    for month_key in sorted(by_month):
        chosen = by_month[month_key][-1]
        if start <= chosen <= end:
            picked.append(chosen)
    return tuple(picked)


@dataclass(frozen=True)
class StopConditionsSpec:
    """Immutable, pre-committed stop & rebalance-completion rules for one G6 strategy."""

    strategy_id: str
    universe: UniverseId
    return_basis: ReturnBasis
    expected_annual_vol: float
    cusum_spec: gates.CusumSpec
    rebalance_cadence: RebalanceCadence = "weekly"
    rebalance_weekday: int | None = None
    min_cycle_fill_ratio: float = 1.0
    max_incomplete_cycles: int = 0
    hard_drawdown_cap_sigma: float = 3.5
    max_hard_drawdown_pct: float | None = None
    max_daily_loss_pct: float = 0.05
    max_reconciliation_errors: int = 0
    max_data_gap_periods: int = 1
    min_periods_for_t_hac_stop: int = 21

    def __post_init__(self) -> None:
        sid = _require_nonempty_str(self.strategy_id, "strategy_id")
        if not _STRATEGY_ID_RE.match(sid) or ".." in sid:
            raise ValueError(
                "strategy_id 仅允许字母/数字开头，含字母、数字、点、下划线或连字符"
                "（最长 64 位，且不含 ..）"
            )
        if self.universe not in ("U1", "U2"):
            raise ValueError(f"不支持的研究宇宙：{self.universe!r}（仅允许 U1 / U2）")
        if self.return_basis not in ("excess_over_risk_free", "self_financing_long_short"):
            raise ValueError(
                f"不支持的收益口径：{self.return_basis!r}"
                "（仅允许 excess_over_risk_free / self_financing_long_short）"
            )
        vol = _require_pos_float(self.expected_annual_vol, "expected_annual_vol")
        if not isinstance(self.cusum_spec, gates.CusumSpec):
            raise ValueError(
                "cusum_spec 必填且必须是 CusumSpec 实例（规程 [kill_switch] 强制启用）"
            )
        if self.rebalance_cadence not in ("daily", "weekly", "monthly"):
            raise ValueError(
                f"不支持的调仓频率：{self.rebalance_cadence!r}（仅允许 daily / weekly / monthly）"
            )
        if self.rebalance_weekday is not None:
            if self.rebalance_cadence != "weekly":
                raise ValueError("只有 rebalance_cadence='weekly' 时才能设置 rebalance_weekday")
            wd = _require_int_in_range(self.rebalance_weekday, "rebalance_weekday", lo=0, hi=6)
            object.__setattr__(self, "rebalance_weekday", wd)
        fill_min = _require_pos_float(self.min_cycle_fill_ratio, "min_cycle_fill_ratio")
        if fill_min > 1.0:
            raise ValueError("min_cycle_fill_ratio 不能大于 1.0")
        max_inc = _require_int_in_range(self.max_incomplete_cycles, "max_incomplete_cycles", lo=0)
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

        object.__setattr__(self, "strategy_id", sid)
        object.__setattr__(self, "expected_annual_vol", vol)
        object.__setattr__(self, "min_cycle_fill_ratio", fill_min)
        object.__setattr__(self, "max_incomplete_cycles", max_inc)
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
            "cusum_spec": _cusum_to_dict(self.cusum_spec),
            "rebalance_cadence": self.rebalance_cadence,
            "rebalance_weekday": self.rebalance_weekday,
            "min_cycle_fill_ratio": float(self.min_cycle_fill_ratio),
            "max_incomplete_cycles": int(self.max_incomplete_cycles),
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
            cusum_spec=_cusum_from_dict(raw.get("cusum_spec")),
            rebalance_cadence=raw.get("rebalance_cadence", "weekly"),  # type: ignore[arg-type]
            rebalance_weekday=raw.get("rebalance_weekday"),  # type: ignore[arg-type]
            min_cycle_fill_ratio=raw.get("min_cycle_fill_ratio", 1.0),  # type: ignore[arg-type]
            max_incomplete_cycles=raw.get("max_incomplete_cycles", 0),  # type: ignore[arg-type]
            hard_drawdown_cap_sigma=raw.get("hard_drawdown_cap_sigma", 3.5),  # type: ignore[arg-type]
            max_hard_drawdown_pct=raw.get("max_hard_drawdown_pct"),  # type: ignore[arg-type]
            max_daily_loss_pct=raw.get("max_daily_loss_pct", 0.05),  # type: ignore[arg-type]
            max_reconciliation_errors=raw.get("max_reconciliation_errors", 0),  # type: ignore[arg-type]
            max_data_gap_periods=raw.get("max_data_gap_periods", 1),  # type: ignore[arg-type]
            min_periods_for_t_hac_stop=raw.get("min_periods_for_t_hac_stop", 21),  # type: ignore[arg-type]
        )

    def spec_sha256(self) -> str:
        canonical = json.dumps(
            self.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()


def _load_kill_switch_and_cadences(
    protocol_path: Path | None = None,
) -> tuple[float, float, float, tuple[str, ...]]:
    target = (protocol_path if protocol_path is not None else _DEFAULT_PROTOCOL_FILE).resolve()
    proto = config.load_protocol(target.read_text("utf-8"))
    ks = proto.get("kill_switch")
    pars = proto.get("parsimony")
    if not isinstance(ks, dict) or not isinstance(pars, dict):
        raise ValueError("config/protocol.toml 缺少 [kill_switch] 或 [parsimony]")
    haircut = _require_pos_float(ks.get("haircut"), "kill_switch.haircut")
    slack = _require_pos_float(ks.get("slack_fraction"), "kill_switch.slack_fraction")
    warn_ratio = _require_pos_float(ks.get("warn_ratio"), "kill_switch.warn_ratio")
    raw_cadences = pars.get("canonical_rebalance_cadences")
    if not isinstance(raw_cadences, list) or not all(isinstance(x, str) for x in raw_cadences):
        raise ValueError("config/protocol.toml [parsimony].canonical_rebalance_cadences 非法")
    return haircut, slack, warn_ratio, tuple(raw_cadences)


def validate_stop_conditions(
    spec: StopConditionsSpec,
    protocol: verdict.ProtocolSpec,
    *,
    protocol_path: Path | None = None,
) -> None:
    """Enforce `spec` is at least as strict as frozen `config/protocol.toml`."""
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

    ks_haircut, ks_slack, ks_warn_ratio, canonical_cadences = _load_kill_switch_and_cadences(
        protocol_path
    )
    if spec.rebalance_cadence not in canonical_cadences:
        raise ValueError(
            f"调仓频率 {spec.rebalance_cadence!r} 不在规程冻结清单 {canonical_cadences} 中"
        )
    cs = spec.cusum_spec
    if not isinstance(cs, gates.CusumSpec):
        raise ValueError("进入 G6 / E5 必须显式冻结单侧 Page CUSUM 规格（cusum_spec 不能为空）")
    expected_ppy = 365.0 if spec.universe == "U1" else 252.0
    if not math.isclose(cs.periods_per_year, expected_ppy, abs_tol=1e-9):
        raise ValueError(
            f"CUSUM periods_per_year ({cs.periods_per_year:g}) "
            f"与宇宙 {spec.universe} 日频标准 ({expected_ppy:g}) 不一致"
        )
    if cs.haircut < ks_haircut - 1e-12:
        raise ValueError(f"CUSUM haircut ({cs.haircut:g}) 不能低于冻结规程下限 ({ks_haircut:g})")
    if not math.isclose(cs.slack_fraction, ks_slack, abs_tol=1e-9):
        raise ValueError(
            f"CUSUM slack_fraction ({cs.slack_fraction:g}) 必须等于冻结 SPRT 常数 ({ks_slack:g})"
        )
    if cs.warn_h > ks_warn_ratio * cs.retire_h + 1e-12:
        raise ValueError(
            f"CUSUM warn_h ({cs.warn_h:g}) 不能宽松于冻结警戒比 "
            f"{ks_warn_ratio:g} * retire_h ({ks_warn_ratio * cs.retire_h:g})"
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
    """Evaluate mandatory Layer 2 downward Page CUSUM using pre-committed ex-ante period vol."""
    if not excess_returns:
        return "normal"
    period_vol = spec.expected_annual_vol / math.sqrt(periods_per_year)
    z_vals = [float(r) / period_vol for r in excess_returns]
    return gates.run_cusum_kill_switch(z_vals, spec.cusum_spec).final_state


class StopMonitor:
    """Stateful pre-committed stop monitor with an irreversible hard-stop latch.

    Enforces strict UTC timestamp monotonicity (`as_of_utc > last_as_of_utc`) at the
    period-evaluation layer so duplicate or out-of-order observations cannot pollute
    CUSUM or t-HAC samples. Once halted, strictly newer calls return the latched halt
    state without appending new samples or mutating gap counters, while duplicate or
    out-of-order timestamps remain rejected.
    """

    def __init__(
        self,
        spec: StopConditionsSpec,
        protocol: verdict.ProtocolSpec | None = None,
        *,
        protocol_path: Path | None = None,
    ) -> None:
        self.protocol = (
            protocol if protocol is not None else verdict.load_protocol_spec(protocol_path)
        )
        validate_stop_conditions(spec, self.protocol, protocol_path=protocol_path)
        self.spec = spec
        self.periods_per_year: float = 365.0 if spec.universe == "U1" else 252.0
        self.last_as_of_utc: datetime | None = None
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
        if self.last_as_of_utc is not None and ts <= self.last_as_of_utc:
            raise ValueError(
                f"止损监控时间戳必须严格递增：当前 {ts.isoformat()} "
                f"不晚于上一期 {self.last_as_of_utc.isoformat()}"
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

        if self.halted:
            dd_sig = float(drawdown_pct) / self.spec.expected_annual_vol
            cusum_latched = evaluate_cusum_state(
                self._excess_returns, self.spec, periods_per_year=self.periods_per_year
            )
            self.last_as_of_utc = ts
            return StopCheckResult(
                as_of_utc=ts,
                halted=True,
                hard_stop_triggered=False,
                warn_triggered=False,
                hard_stop_reasons=self.halt_reasons,
                warn_reasons=(),
                drawdown_sigma=dd_sig,
                cusum_state=cusum_latched,
                t_hac_zero=None,
            )

        # Stage state updates locally so any unexpected failure leaves monitor untouched.
        next_gaps = (self._consecutive_data_gaps + 1) if data_gap else 0
        next_excess_returns = list(self._excess_returns)
        if not data_gap:
            next_excess_returns.append(float(period_excess_return))

        hard_reasons: list[str] = []
        warn_reasons: list[str] = []

        if account_bust:
            hard_reasons.append("account_bust")
        if reconciliation_errors > self.spec.max_reconciliation_errors:
            hard_reasons.append("reconciliation_error")
        if runtime_errors > 0:
            hard_reasons.append("runtime_error")
        if next_gaps >= self.spec.max_data_gap_periods:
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
            next_excess_returns, self.spec, periods_per_year=self.periods_per_year
        )
        if cusum_state == "retired":
            hard_reasons.append("cusum_retired")
        elif cusum_state == "warn":
            warn_reasons.append("cusum_warn")

        t_hac_val: float | None = None
        n = len(next_excess_returns)
        if n >= self.spec.min_periods_for_t_hac_stop:
            mean_ex = sum(next_excess_returns) / n
            ss_ex = sum((v - mean_ex) ** 2 for v in next_excess_returns)
            has_var = max(next_excess_returns) != min(
                next_excess_returns
            ) and ss_ex > 1e-24 * n * max(1.0, mean_ex * mean_ex)
            if not has_var:
                if mean_ex < -1e-12:
                    hard_reasons.append("constant_negative_return")
            else:
                ev = calibration.evaluate_return_series(
                    next_excess_returns,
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

        # Atomic commit after all checks complete.
        self._consecutive_data_gaps = next_gaps
        self._excess_returns = next_excess_returns
        if hard_triggered:
            self.halted = True
            self.halt_timestamp = ts
            self.halt_reasons = tuple(hard_reasons)
        self.last_as_of_utc = ts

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
