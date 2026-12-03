"""Frozen U2 12-slot mechanical classification & point-in-time leader selector (Decision 0039).

Implements Decision 0034 §3.1 and Decision 0038 Condition B strictly from `config/u2_slots.toml`:
- Zero hand-picked survivor ticker lists: ETFs are classified solely by exchange, legal structure,
  leverage/inverse/swap/crypto flags, asset class, region, maturity band, commodity sector count,
  and frozen benchmark index family;
- Strict mutual exclusivity: any candidate matching > 1 slot fails closed;
- Point-in-time leader selection uses ONLY `unadjusted_close * unadjusted_sip_volume` with
  252-trading-day seasoning, 60-trading-day no-gap ADV, 60-day consecutive >= 25% lead buffer,
  forced switch on delisting/merger/5-day halt, and strict `t -> t+1` execution lag.
"""

from __future__ import annotations

import hashlib
import itertools
import math
import re
import tomllib
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from sqp import config

U2_SLOTS_PATH = "config/u2_slots.toml"
_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_SLOTS_FILE = _REPO_ROOT / U2_SLOTS_PATH
_DEFAULT_PROTOCOL_FILE = _REPO_ROOT / config.PROTOCOL_PATH
_CANON_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9.-]{0,15}$")


def _canon_id(text: str, *, field_name: str = "id") -> str:
    canon = unicodedata.normalize("NFKC", text).strip().casefold()
    if not _CANON_ID_RE.match(canon):
        raise ValueError(
            f"非法 {field_name} {text!r}：规范化后仅允许 1-64 位小写 ASCII 字母/数字/._-"
        )
    return canon


def _canon_symbol(text: str) -> str:
    sym = unicodedata.normalize("NFKC", text).strip().upper()
    if not _SYMBOL_RE.match(sym):
        raise ValueError(f"非法证券代码 {text!r}：仅允许 1-16 位大写 ASCII 字母/数字/.-")
    return sym


def _canon_exchange(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip().upper()


def _strict_int(val: object, name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{name} 必须是整数（不能是布尔值）")
    return val


def _strict_float(val: object, name: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
        raise ValueError(f"{name} 必须是有限数字（不能是布尔值）")
    return float(val)


@dataclass(frozen=True)
class EligibilityRules:
    allowed_exchanges: frozenset[str]
    allowed_structures: frozenset[str]
    forbidden_structures: frozenset[str]
    required_leverage_factor: float
    allow_inverse: bool
    allow_embedded_leverage: bool
    allow_total_return_swap_primary: bool
    allow_single_stock: bool
    allow_crypto: bool


@dataclass(frozen=True)
class SelectionRules:
    volume_basis: str
    min_trading_days_listed: int
    adv_window_trading_days: int
    min_valid_days_in_adv_window: int
    switch_lead_ratio: float
    switch_consecutive_days: int
    forced_switch_halt_days: int
    execution_lag_trading_days: int
    tie_breaker: tuple[str, ...]


@dataclass(frozen=True)
class SlotRule:
    id: str
    label: str
    asset_class: str
    region: str
    sub_category: str
    allowed_structures: frozenset[str]
    allowed_mechanisms: frozenset[str]
    benchmark_families: frozenset[str]
    maturity_min_years_exclusive: float | None = None
    maturity_max_years_inclusive: float | None = None
    min_commodity_sectors: int | None = None


@dataclass(frozen=True)
class U2SlotTable:
    universe: str
    version: int
    frozen_before_etf_download: bool
    eligibility: EligibilityRules
    selection: SelectionRules
    slots: tuple[SlotRule, ...]
    slots_by_id: Mapping[str, SlotRule]
    sha256: str


@dataclass(frozen=True)
class EtfMetadata:
    """Point-in-time product metadata from an ETF master list (including delisted ETFs)."""

    symbol: str
    exchange: str
    structure: str
    underlying_mechanism: str
    asset_class: str
    region: str
    benchmark_family: str
    inception_date: date
    delist_date: date | None = None
    leverage_factor: float = 1.0
    is_inverse: bool = False
    has_embedded_leverage: bool = False
    uses_total_return_swap_primary: bool = False
    is_single_stock: bool = False
    is_crypto: bool = False
    maturity_years: float | None = None
    commodity_sectors_count: int | None = None


@dataclass(frozen=True)
class UnadjustedBar:
    """Single unadjusted consolidated daily bar (strictly no split/dividend adjustments)."""

    trade_date: date
    symbol: str
    unadjusted_close: float
    unadjusted_volume: float
    is_halted: bool = False
    is_delisted: bool = False


@dataclass(frozen=True)
class SlotLeadershipDecision:
    """Point-in-time leadership output computed at close `t` and effective on `t + 1`."""

    slot_id: str
    decision_date: date
    effective_date: date | None
    leader_symbol: str | None
    leader_adv_usd: float | None
    switch_reason: str
    eligible_count: int


def load_u2_slot_table(
    path: Path | None = None,
    *,
    protocol_path: Path | None = None,
) -> U2SlotTable:
    """Load and strictly validate `config/u2_slots.toml` (and cross-bind `config/protocol.toml`)."""
    target = path if path is not None else _DEFAULT_SLOTS_FILE
    raw_bytes = target.read_bytes()
    data = tomllib.loads(raw_bytes.decode("utf-8"))

    universe = str(data.get("universe", "")).strip()
    if universe != "U2":
        raise ValueError(f"u2_slots.toml 的 universe 必须为 'U2'，实际为 {universe!r}")
    version = data.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ValueError("u2_slots.toml 缺少合法的整数 version")
    frozen_flag = data.get("frozen_before_etf_download")
    if frozen_flag is not True:
        raise ValueError("u2_slots.toml 必须声明 frozen_before_etf_download = true")

    el = data.get("eligibility")
    se = data.get("selection")
    raw_slots = data.get("slots")
    if not isinstance(el, dict) or not isinstance(se, dict) or not isinstance(raw_slots, list):
        raise ValueError("u2_slots.toml 缺少 [eligibility]、[selection] 或 [[slots]]")

    allowed_exchanges = frozenset(_canon_exchange(x) for x in el["allowed_exchanges"])
    allowed_structures = frozenset(
        _canon_id(x, field_name="structure") for x in el["allowed_structures"]
    )
    forbidden_structures = frozenset(
        _canon_id(x, field_name="structure") for x in el["forbidden_structures"]
    )
    if allowed_structures & forbidden_structures:
        raise ValueError("eligibility.allowed_structures 与 forbidden_structures 存在重叠")

    eligibility = EligibilityRules(
        allowed_exchanges=allowed_exchanges,
        allowed_structures=allowed_structures,
        forbidden_structures=forbidden_structures,
        required_leverage_factor=_strict_float(
            el.get("required_leverage_factor"), "eligibility.required_leverage_factor"
        ),
        allow_inverse=bool(el["allow_inverse"]),
        allow_embedded_leverage=bool(el["allow_embedded_leverage"]),
        allow_total_return_swap_primary=bool(el["allow_total_return_swap_primary"]),
        allow_single_stock=bool(el["allow_single_stock"]),
        allow_crypto=bool(el["allow_crypto"]),
    )
    if not math.isclose(eligibility.required_leverage_factor, 1.0, abs_tol=1e-9):
        raise ValueError("U2 仅允许 1.0 倍非杠杆产品")
    if any(
        (
            eligibility.allow_inverse,
            eligibility.allow_embedded_leverage,
            eligibility.allow_total_return_swap_primary,
            eligibility.allow_single_stock,
            eligibility.allow_crypto,
        )
    ):
        raise ValueError("U2 禁止反向、内嵌杠杆、总收益掉期主导、单股票或加密 ETF")

    selection = SelectionRules(
        volume_basis=str(se["volume_basis"]).strip(),
        min_trading_days_listed=_strict_int(
            se.get("min_trading_days_listed"), "selection.min_trading_days_listed"
        ),
        adv_window_trading_days=_strict_int(
            se.get("adv_window_trading_days"), "selection.adv_window_trading_days"
        ),
        min_valid_days_in_adv_window=_strict_int(
            se.get("min_valid_days_in_adv_window"), "selection.min_valid_days_in_adv_window"
        ),
        switch_lead_ratio=_strict_float(se.get("switch_lead_ratio"), "selection.switch_lead_ratio"),
        switch_consecutive_days=_strict_int(
            se.get("switch_consecutive_days"), "selection.switch_consecutive_days"
        ),
        forced_switch_halt_days=_strict_int(
            se.get("forced_switch_halt_days"), "selection.forced_switch_halt_days"
        ),
        execution_lag_trading_days=_strict_int(
            se.get("execution_lag_trading_days"), "selection.execution_lag_trading_days"
        ),
        tie_breaker=tuple(str(x).strip() for x in se["tie_breaker"]),
    )
    if selection.volume_basis != "unadjusted_close_times_unadjusted_sip_volume":
        raise ValueError("selection.volume_basis 必须为未复权收盘价 × 未复权全美合并成交量")
    if selection.min_trading_days_listed < 1 or selection.adv_window_trading_days < 1:
        raise ValueError("上市天数与成交额窗口必须为正整数")
    if not (1 <= selection.min_valid_days_in_adv_window <= selection.adv_window_trading_days):
        raise ValueError("min_valid_days_in_adv_window 必须在 [1, adv_window_trading_days]")
    if not math.isfinite(selection.switch_lead_ratio) or selection.switch_lead_ratio <= 0.0:
        raise ValueError("switch_lead_ratio 必须为正数")
    if selection.switch_consecutive_days < 1 or selection.forced_switch_halt_days < 1:
        raise ValueError("切换连续天数与强制停牌天数必须为正整数")
    if selection.execution_lag_trading_days < 1:
        raise ValueError("execution_lag_trading_days 至少为 1（防止当日收盘前视）")

    slots: list[SlotRule] = []
    seen_slot_ids: set[str] = set()
    seen_benchmarks: dict[str, str] = {}

    for item in raw_slots:
        sid = _canon_id(item["id"], field_name="slot_id")
        if sid in seen_slot_ids:
            raise ValueError(f"槽位编号重复：{sid!r}")
        seen_slot_ids.add(sid)

        slot_structs = frozenset(
            _canon_id(x, field_name="structure") for x in item["allowed_structures"]
        )
        if not slot_structs or not slot_structs.issubset(allowed_structures):
            raise ValueError(f"槽位 {sid} 的 allowed_structures 必须是全局合格结构的非空子集")
        slot_mechs = frozenset(
            _canon_id(x, field_name="mechanism") for x in item["allowed_mechanisms"]
        )
        if not slot_mechs:
            raise ValueError(f"槽位 {sid} 缺少 allowed_mechanisms")

        families = frozenset(
            _canon_id(x, field_name="benchmark_family") for x in item["benchmark_families"]
        )
        if not families:
            raise ValueError(f"槽位 {sid} 缺少 benchmark_families")
        for fam in families:
            if fam in seen_benchmarks:
                raise ValueError(
                    f"基准指数族 {fam!r} 同时出现在槽位 "
                    f"{seen_benchmarks[fam]!r} 与 {sid!r}（违反互斥）"
                )
            seen_benchmarks[fam] = sid

        mat_lo = item.get("maturity_min_years_exclusive")
        mat_hi = item.get("maturity_max_years_inclusive")
        lo_val = float(mat_lo) if mat_lo is not None else None
        hi_val = float(mat_hi) if mat_hi is not None else None
        if lo_val is not None and (not math.isfinite(lo_val) or lo_val < 0.0):
            raise ValueError(f"槽位 {sid} 的 maturity_min_years_exclusive 非法")
        if hi_val is not None and (not math.isfinite(hi_val) or hi_val <= 0.0):
            raise ValueError(f"槽位 {sid} 的 maturity_max_years_inclusive 非法")
        if lo_val is not None and hi_val is not None and hi_val <= lo_val:
            raise ValueError(f"槽位 {sid} 的久期上限必须严格大于下限")

        min_sectors = item.get("min_commodity_sectors")
        if min_sectors is not None and (isinstance(min_sectors, bool) or int(min_sectors) < 1):
            raise ValueError(f"槽位 {sid} 的 min_commodity_sectors 必须是正整数")

        slots.append(
            SlotRule(
                id=sid,
                label=str(item["label"]).strip(),
                asset_class=_canon_id(item["asset_class"], field_name="asset_class"),
                region=_canon_id(item["region"], field_name="region"),
                sub_category=_canon_id(item["sub_category"], field_name="sub_category"),
                allowed_structures=slot_structs,
                allowed_mechanisms=slot_mechs,
                benchmark_families=families,
                maturity_min_years_exclusive=lo_val,
                maturity_max_years_inclusive=hi_val,
                min_commodity_sectors=int(min_sectors) if min_sectors is not None else None,
            )
        )

    if len(slots) != 12:
        raise ValueError(f"U2 核心结构池必须精确冻结 12 个正交经济槽位，实际为 {len(slots)} 个")

    # Verify US nominal sovereign_bond maturity bands strictly partition (0, +inf) without overlap.
    treasury_slots = sorted(
        (s for s in slots if s.asset_class == "sovereign_bond" and s.region == "us"),
        key=lambda s: (
            s.maturity_min_years_exclusive if s.maturity_min_years_exclusive is not None else -1.0
        ),
    )
    if len(treasury_slots) != 3:
        raise ValueError("U2 必须精确包含 3 个名义美国国债久期槽位（短/中/长）")
    if treasury_slots[0].maturity_min_years_exclusive != 0.0:
        raise ValueError("短久期美债槽位下限必须从 0.0 开始")
    for prev_s, next_s in itertools.pairwise(treasury_slots):
        if prev_s.maturity_max_years_inclusive != next_s.maturity_min_years_exclusive:
            raise ValueError(
                f"美债久期分段存在重叠或断档：{prev_s.id} 上限 "
                f"{prev_s.maturity_max_years_inclusive} != "
                f"{next_s.id} 下限 {next_s.maturity_min_years_exclusive}"
            )
    if treasury_slots[-1].maturity_max_years_inclusive is not None:
        raise ValueError("长久期美债槽位不应设置有限久期上限")

    slots_by_id = {s.id: s for s in slots}

    # Cross-validate against `config/protocol.toml` `[provisional_benchmark.weights]`.
    proto_file = protocol_path if protocol_path is not None else _DEFAULT_PROTOCOL_FILE
    if proto_file.is_file():
        proto = config.load_protocol(proto_file.read_text(encoding="utf-8"))
        pb = proto.get("provisional_benchmark")
        if isinstance(pb, dict) and isinstance(pb.get("weights"), dict):
            for ref_slot in pb["weights"]:
                canon_ref = _canon_id(str(ref_slot), field_name="provisional_benchmark_slot")
                if canon_ref not in slots_by_id:
                    raise ValueError(
                        f"config/protocol.toml [provisional_benchmark.weights] 引用的槽位 "
                        f"{ref_slot!r} 不在 config/u2_slots.toml 中"
                    )

    return U2SlotTable(
        universe=universe,
        version=version,
        frozen_before_etf_download=True,
        eligibility=eligibility,
        selection=selection,
        slots=tuple(slots),
        slots_by_id=slots_by_id,
        sha256=hashlib.sha256(raw_bytes).hexdigest(),
    )


def _passes_global_eligibility(meta: EtfMetadata, rules: EligibilityRules) -> bool:
    if meta.delist_date is not None and meta.delist_date < meta.inception_date:
        raise ValueError(f"{meta.symbol} 的 delist_date 早于 inception_date")
    if isinstance(meta.leverage_factor, bool) or not math.isfinite(meta.leverage_factor):
        raise ValueError(f"{meta.symbol} 的 leverage_factor 必须是有限数字")
    if _canon_exchange(meta.exchange) not in rules.allowed_exchanges:
        return False
    struct = _canon_id(meta.structure, field_name="structure")
    if struct in rules.forbidden_structures or struct not in rules.allowed_structures:
        return False
    if not math.isclose(meta.leverage_factor, rules.required_leverage_factor, abs_tol=1e-9):
        return False
    if meta.is_inverse and not rules.allow_inverse:
        return False
    if meta.has_embedded_leverage and not rules.allow_embedded_leverage:
        return False
    if meta.uses_total_return_swap_primary and not rules.allow_total_return_swap_primary:
        return False
    if meta.is_single_stock and not rules.allow_single_stock:
        return False
    return not (meta.is_crypto and not rules.allow_crypto)


def _matches_slot(meta: EtfMetadata, rule: SlotRule) -> bool:
    if _canon_id(meta.asset_class, field_name="asset_class") != rule.asset_class:
        return False
    if _canon_id(meta.region, field_name="region") != rule.region:
        return False
    if _canon_id(meta.structure, field_name="structure") not in rule.allowed_structures:
        return False
    if _canon_id(meta.underlying_mechanism, field_name="mechanism") not in rule.allowed_mechanisms:
        return False
    if (
        _canon_id(meta.benchmark_family, field_name="benchmark_family")
        not in rule.benchmark_families
    ):
        return False

    if (
        rule.maturity_min_years_exclusive is not None
        or rule.maturity_max_years_inclusive is not None
    ):
        if (
            meta.maturity_years is None
            or isinstance(meta.maturity_years, bool)
            or not math.isfinite(meta.maturity_years)
        ):
            return False
        if rule.maturity_min_years_exclusive is not None and not (
            meta.maturity_years > rule.maturity_min_years_exclusive
        ):
            return False
        if rule.maturity_max_years_inclusive is not None and not (
            meta.maturity_years <= rule.maturity_max_years_inclusive
        ):
            return False

    return not (
        rule.min_commodity_sectors is not None
        and (
            meta.commodity_sectors_count is None
            or isinstance(meta.commodity_sectors_count, bool)
            or meta.commodity_sectors_count < rule.min_commodity_sectors
        )
    )


def classify_etf_slot(meta: EtfMetadata, table: U2SlotTable | None = None) -> str | None:
    """Mechanically classify an ETF into its unique U2 slot, or None if ineligible/outside pool.

    Fails closed (`ValueError`) if a product matches more than one slot.
    """
    tbl = table if table is not None else load_u2_slot_table()
    if not _passes_global_eligibility(meta, tbl.eligibility):
        return None
    matches = [slot.id for slot in tbl.slots if _matches_slot(meta, slot)]
    if len(matches) > 1:
        raise ValueError(
            f"产品 {meta.symbol!r} 同时命中多个槽位：{matches}（违反 12 槽位互斥规则）"
        )
    return matches[0] if matches else None


def _is_valid_trading_bar(bar: UnadjustedBar | None) -> bool:
    return (
        bar is not None
        and not bar.is_halted
        and not bar.is_delisted
        and bar.unadjusted_close > 0.0
        and bar.unadjusted_volume > 0.0
    )


def select_slot_leaders(
    *,
    slot_id: str,
    trading_dates: Sequence[date],
    metadata: Sequence[EtfMetadata],
    bars: Sequence[UnadjustedBar],
    table: U2SlotTable | None = None,
) -> tuple[SlotLeadershipDecision, ...]:
    """Deterministically select point-in-time slot leaders across `trading_dates`.

    Strictly causal: decision at `trading_dates[idx]` uses ONLY bars with `trade_date <= t`
    and takes effect on `trading_dates[idx + 1]` (`execution_lag_trading_days = 1`).
    """
    tbl = table if table is not None else load_u2_slot_table()
    canon_slot = _canon_id(slot_id, field_name="slot_id")
    if canon_slot not in tbl.slots_by_id:
        raise ValueError(f"未知 U2 槽位：{slot_id!r}")

    dates = list(trading_dates)
    if not dates:
        return ()
    for prev_d, curr_d in itertools.pairwise(dates):
        if curr_d <= prev_d:
            raise ValueError("trading_dates 必须严格递增且无重复日期")

    meta_by_sym: dict[str, EtfMetadata] = {}
    slot_members: dict[str, EtfMetadata] = {}
    for m in metadata:
        sym = _canon_symbol(m.symbol)
        if sym in meta_by_sym:
            raise ValueError(f"重复的产品元数据记录：{sym!r}")
        meta_by_sym[sym] = m
        if classify_etf_slot(m, tbl) == canon_slot:
            slot_members[sym] = m

    bars_by_sym_date: dict[str, dict[date, UnadjustedBar]] = {sym: {} for sym in slot_members}
    for b in bars:
        sym = _canon_symbol(b.symbol)
        if sym not in slot_members:
            continue
        if (
            isinstance(b.unadjusted_close, bool)
            or isinstance(b.unadjusted_volume, bool)
            or not math.isfinite(b.unadjusted_close)
            or not math.isfinite(b.unadjusted_volume)
            or b.unadjusted_close < 0.0
            or b.unadjusted_volume < 0.0
        ):
            raise ValueError(
                f"行情条非法：{sym} @ {b.trade_date} "
                f"(close={b.unadjusted_close}, vol={b.unadjusted_volume})"
            )
        if not b.is_halted and not b.is_delisted and b.unadjusted_close == 0.0:
            raise ValueError(f"未停牌/未退市行情收盘价不能为 0：{sym} @ {b.trade_date}")
        if b.trade_date in bars_by_sym_date[sym]:
            raise ValueError(f"重复的日频行情条：{sym} @ {b.trade_date}")
        bars_by_sym_date[sym][b.trade_date] = b

    sel = tbl.selection
    win = sel.adv_window_trading_days
    min_valid_win = sel.min_valid_days_in_adv_window
    min_listed = sel.min_trading_days_listed
    lead_mult = 1.0 + sel.switch_lead_ratio
    need_streak = sel.switch_consecutive_days
    halt_limit = sel.forced_switch_halt_days
    lag = sel.execution_lag_trading_days

    valid_days_seen: dict[str, int] = {sym: 0 for sym in slot_members}
    incumbent: str | None = None
    incumbent_halt_days = 0
    lead_streaks: dict[str, int] = {}
    decisions: list[SlotLeadershipDecision] = []

    for idx, t in enumerate(dates):
        effective_d = dates[idx + lag] if idx + lag < len(dates) else None
        win_start = max(0, idx - win + 1)
        win_dates = dates[win_start : idx + 1]

        # Update observed valid trading days count causally up to `t`.
        for sym, m in slot_members.items():
            if (
                m.inception_date <= t
                and (m.delist_date is None or t < m.delist_date)
                and _is_valid_trading_bar(bars_by_sym_date[sym].get(t))
            ):
                valid_days_seen[sym] += 1

        # Evaluate all candidates eligible to be elected at close `t` (for `t + 1`).
        eligible_adv: dict[str, float] = {}
        if len(win_dates) >= win:
            for sym, m in slot_members.items():
                if m.inception_date > t:
                    continue
                if m.delist_date is not None and t >= m.delist_date:
                    continue
                if valid_days_seen[sym] < min_listed:
                    continue
                sym_bars = bars_by_sym_date[sym]
                valid_cnt = 0
                dv_sum = 0.0
                for d in win_dates:
                    bar = sym_bars.get(d)
                    if _is_valid_trading_bar(bar):
                        assert bar is not None
                        valid_cnt += 1
                        dv_sum += bar.unadjusted_close * bar.unadjusted_volume
                if valid_cnt >= min_valid_win:
                    eligible_adv[sym] = dv_sum / win

        ranked = sorted(
            eligible_adv,
            key=lambda s: (-eligible_adv[s], slot_members[s].inception_date, s),
        )

        # Check incumbent health (delisting or >= 5 consecutive halt/missing days -> forced switch).
        forced_drop = False
        incumbent_adv_for_compare: float | None = None
        if incumbent is not None:
            inc_meta = slot_members[incumbent]
            inc_bar = bars_by_sym_date[incumbent].get(t)
            delisted_now = (inc_meta.delist_date is not None and t >= inc_meta.delist_date) or (
                inc_bar is not None and inc_bar.is_delisted
            )
            if delisted_now:
                forced_drop = True
            elif not _is_valid_trading_bar(inc_bar):
                incumbent_halt_days += 1
                if incumbent_halt_days >= halt_limit:
                    forced_drop = True
            else:
                incumbent_halt_days = 0

            if not forced_drop:
                if incumbent in eligible_adv:
                    incumbent_adv_for_compare = eligible_adv[incumbent]
                elif len(win_dates) >= win:
                    sym_bars = bars_by_sym_date[incumbent]
                    dv_sum = sum(
                        b.unadjusted_close * b.unadjusted_volume
                        for d in win_dates
                        if (b := sym_bars.get(d)) is not None and _is_valid_trading_bar(b)
                    )
                    incumbent_adv_for_compare = dv_sum / win
                else:
                    incumbent_adv_for_compare = 0.0

        switch_reason = "none"
        if incumbent is None:
            if ranked:
                incumbent = ranked[0]
                incumbent_halt_days = 0
                lead_streaks.clear()
                switch_reason = "initial_selection"
            else:
                switch_reason = "no_eligible_candidate"
        elif forced_drop:
            if ranked:
                incumbent = ranked[0]
                incumbent_halt_days = 0
                lead_streaks.clear()
                switch_reason = "forced_delist_or_halt"
            else:
                incumbent = None
                incumbent_halt_days = 0
                lead_streaks.clear()
                switch_reason = "forced_delist_or_halt"
        else:
            # Update consecutive >= 25% lead streaks for every eligible challenger.
            assert incumbent_adv_for_compare is not None
            new_streaks: dict[str, int] = {}
            qualified_challengers: list[str] = []
            for sym in ranked:
                if sym == incumbent:
                    continue
                adv_c = eligible_adv[sym]
                leads = (
                    adv_c > 0.0
                    if incumbent_adv_for_compare == 0.0
                    else adv_c >= lead_mult * incumbent_adv_for_compare
                )
                if leads:
                    streak = lead_streaks.get(sym, 0) + 1
                    new_streaks[sym] = streak
                    if streak >= need_streak:
                        qualified_challengers.append(sym)
                else:
                    new_streaks[sym] = 0
            lead_streaks = new_streaks
            if qualified_challengers:
                incumbent = qualified_challengers[0]  # already sorted by (-adv, inception, sym)
                incumbent_halt_days = 0
                lead_streaks.clear()
                switch_reason = "buffer_switch"

        leader_adv = (
            eligible_adv[incumbent]
            if incumbent is not None and incumbent in eligible_adv
            else incumbent_adv_for_compare
            if incumbent is not None
            else None
        )
        decisions.append(
            SlotLeadershipDecision(
                slot_id=canon_slot,
                decision_date=t,
                effective_date=effective_d,
                leader_symbol=incumbent,
                leader_adv_usd=leader_adv,
                switch_reason=switch_reason,
                eligible_count=len(ranked),
            )
        )

    return tuple(decisions)
