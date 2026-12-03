"""Frozen U2 12-slot mechanical classification & point-in-time leader selector (Condition B).

Implements Decision 0034 §3.1, Decision 0038 Condition B, and Model B Round-12 hardening
strictly from `config/u2_slots.toml` + `registry/universes/U2.toml` + `config/protocol.toml`:
- Zero hand-picked survivor ticker lists: ETFs are classified solely by exchange (with
  canonical AMEX/NYSE_AMERICAN aliases), legal structure, leverage/inverse/swap/crypto flags,
  asset class, region, static maturity band (`target_index_range_midpoint_or_25_for_20plus`),
  commodity sector count, and exact normalized canonical benchmark index full names;
- Strict mutual exclusivity and fail-closed Treasury maturity checks;
- Time-varying point-in-time metadata intervals (`valid_from`/`valid_to`) supporting index
  changes and immediate forced switch upon disqualification;
- Path-independent state machine starting strictly at or before U2 universe start (1993-01-29)
  with trading-calendar seasoning (`>= 252` trading days since `inception_date`), unbiased
  valid-day incumbent comparison ADV during 1-4 day halts, 60-day consecutive `>= 25%` lead
  buffer, forced switch on delisting/disqualification/5-day halt, `t -> t+1` execution lag,
  and optional `output_from` window slicing.
"""

from __future__ import annotations

import bisect
import hashlib
import itertools
import logging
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
U2_UNIVERSE_PATH = "registry/universes/U2.toml"
_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_SLOTS_FILE = _REPO_ROOT / U2_SLOTS_PATH
_DEFAULT_PROTOCOL_FILE = _REPO_ROOT / config.PROTOCOL_PATH
_DEFAULT_UNIVERSE_FILE = _REPO_ROOT / U2_UNIVERSE_PATH
_CANON_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9.-]{0,15}$")
_WHITESPACE_RE = re.compile(r"\s+")
_DASH_RE = re.compile(r"[\u2010-\u2015\u2212]")
_TRADEMARK_RE = re.compile(r"[\u00ae\u2122\u2120]")  # ®, ™, ℠ (strip BEFORE NFKC!)
_EXPECTED_MATURITY_BASIS = "target_index_range_midpoint_or_25_for_20plus"
_EXPECTED_INCEPTION_DATE_BASIS = "first_us_exchange_trading_day"

_LOGGER = logging.getLogger(__name__)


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


def normalize_benchmark_index_name(text: str) -> str:
    """Strictly normalize an official benchmark index full name for exact matching (S5 + B'-2).

    Rejects invisible Unicode control/format characters (e.g. zero-width spaces), strips
    registered/trademark/service-mark symbols (®, ™, ℠) BEFORE NFKC so ™/℠ never expand into
    literal 'tm'/'sm', normalizes typographic dashes to ASCII '-', collapses whitespace, and
    casefolds. Never strips style/factor modifiers (e.g. 'Growth', 'Momentum', 'Value').
    """
    if not isinstance(text, str):
        raise ValueError("基准指数全名必须是字符串")
    for ch in text:
        if unicodedata.category(ch) in ("Cf", "Cc", "Cs"):
            raise ValueError(f"基准指数全名包含非法不可见或控制字符：{text!r}")
    stripped = _TRADEMARK_RE.sub("", text)
    norm = unicodedata.normalize("NFKC", stripped)
    norm = _DASH_RE.sub("-", norm)
    norm = _WHITESPACE_RE.sub(" ", norm).strip().casefold()
    if not norm:
        raise ValueError("基准指数全名不能为空")
    return norm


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
    exchange_aliases: Mapping[str, str]
    allowed_structures: frozenset[str]
    forbidden_structures: frozenset[str]
    required_leverage_factor: float
    allow_inverse: bool
    allow_embedded_leverage: bool
    allow_total_return_swap_primary: bool
    allow_single_stock: bool
    allow_crypto: bool
    maturity_basis: str
    inception_date_basis: str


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
    universe_start_date: date
    eligibility: EligibilityRules
    selection: SelectionRules
    slots: tuple[SlotRule, ...]
    slots_by_id: Mapping[str, SlotRule]
    benchmark_index_names: Mapping[str, tuple[str, ...]]
    index_name_to_family: Mapping[str, str]
    sha256: str


@dataclass(frozen=True)
class EtfMetadata:
    """Point-in-time product metadata interval from an ETF master list (including delisted ETFs).

    - `inception_date` (B'-4): MUST be the first trading day on a US exchange (e.g. 1993-01-29
      for SPY, NOT trust formation date 1993-01-22).
    - `benchmark_index_name` (B'-3): REQUIRED in production metadata so benchmark family is always
      derived through the frozen canonical full-name registry; direct `benchmark_family`-only
      classification is rejected by default (`allow_direct_family_id=False`).
    - Time-varying intervals (S1 + B'-5): multiple non-overlapping records may exist for the same
      `symbol` with `[valid_from, valid_to]` windows (e.g. AMEX -> NYSE_ARCA migration or index
      change), and MUST cover every trading day continuously from `inception_date` through
      `delist_date` (or end of run) without gaps.
    """

    symbol: str
    exchange: str
    structure: str
    underlying_mechanism: str
    asset_class: str
    region: str
    inception_date: date
    benchmark_family: str | None = None
    benchmark_index_name: str | None = None
    delist_date: date | None = None
    valid_from: date | None = None
    valid_to: date | None = None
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


def _load_u2_start_date(universe_path: Path) -> date:
    if not universe_path.is_file():
        raise ValueError(f"缺少研究宇宙卡 {universe_path}，无法确定 U2 宇宙起点")
    ucard = tomllib.loads(universe_path.read_text(encoding="utf-8"))
    if ucard.get("id") != "U2":
        raise ValueError(f"研究宇宙卡 id 必须为 'U2'，实际为 {ucard.get('id')!r}")
    start = ((ucard.get("segments") or {}).get("exploration") or {}).get("start")
    if type(start) is not date:
        raise ValueError("U2 研究宇宙卡缺少合法日期 segments.exploration.start")
    return start


def load_u2_slot_table(
    path: Path | None = None,
    *,
    protocol_path: Path | None = None,
    universe_path: Path | None = None,
) -> U2SlotTable:
    """Load and strictly validate `config/u2_slots.toml` (fail-closed binding to protocol & U2)."""
    target = path if path is not None else _DEFAULT_SLOTS_FILE
    if not target.is_file():
        raise ValueError(f"缺少 U2 槽位归属表 {target}")
    raw_bytes = target.read_bytes()
    data = tomllib.loads(raw_bytes.decode("utf-8"))

    universe = str(data.get("universe", "")).strip()
    if universe != "U2":
        raise ValueError(f"u2_slots.toml 的 universe 必须为 'U2'，实际为 {universe!r}")
    version = data.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ValueError("u2_slots.toml 缺少合法的整数 version")
    if data.get("frozen_before_etf_download") is not True:
        raise ValueError("u2_slots.toml 必须声明 frozen_before_etf_download = true")

    el = data.get("eligibility")
    se = data.get("selection")
    raw_slots = data.get("slots")
    raw_index_names = data.get("benchmark_index_names")
    if (
        not isinstance(el, dict)
        or not isinstance(se, dict)
        or not isinstance(raw_slots, list)
        or not isinstance(raw_index_names, dict)
    ):
        raise ValueError(
            "u2_slots.toml 缺少 [eligibility]、[selection]、[[slots]] 或 [benchmark_index_names]"
        )

    allowed_exchanges = frozenset(_canon_exchange(x) for x in el["allowed_exchanges"])
    if "NYSE_AMERICAN" not in allowed_exchanges:
        raise ValueError("eligibility.allowed_exchanges 必须包含 NYSE_AMERICAN（覆盖 AMEX 历史）")
    raw_aliases = el.get("exchange_aliases")
    if not isinstance(raw_aliases, dict):
        raise ValueError("u2_slots.toml 缺少 [eligibility.exchange_aliases]")
    exchange_aliases: dict[str, str] = {}
    for alias_k, alias_v in raw_aliases.items():
        k_norm = _canon_exchange(str(alias_k))
        v_norm = _canon_exchange(str(alias_v))
        if v_norm not in allowed_exchanges:
            raise ValueError(f"交易所别名 {alias_k!r} 指向不在白名单内的交易所 {alias_v!r}")
        exchange_aliases[k_norm] = v_norm

    maturity_basis = str(el.get("maturity_basis", "")).strip()
    if maturity_basis != _EXPECTED_MATURITY_BASIS:
        raise ValueError(
            f"eligibility.maturity_basis 必须为 {_EXPECTED_MATURITY_BASIS!r}，"
            f"实际为 {maturity_basis!r}"
        )
    inception_date_basis = str(el.get("inception_date_basis", "")).strip()
    if inception_date_basis != _EXPECTED_INCEPTION_DATE_BASIS:
        raise ValueError(
            f"eligibility.inception_date_basis 必须为 {_EXPECTED_INCEPTION_DATE_BASIS!r}，"
            f"实际为 {inception_date_basis!r}"
        )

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
        exchange_aliases=exchange_aliases,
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
        maturity_basis=maturity_basis,
        inception_date_basis=inception_date_basis,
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

    # Verify US nominal sovereign_bond maturity bands strictly partition (1.0, +inf) without overlap
    # (0-3m T-bills / cash live outside the 12 slots via the US Treasury 3M curve base source, S4).
    treasury_slots = sorted(
        (s for s in slots if s.asset_class == "sovereign_bond" and s.region == "us"),
        key=lambda s: (
            s.maturity_min_years_exclusive if s.maturity_min_years_exclusive is not None else -1.0
        ),
    )
    if len(treasury_slots) != 3:
        raise ValueError("U2 必须精确包含 3 个名义美国国债久期槽位（短/中/长）")
    if treasury_slots[0].maturity_min_years_exclusive != 1.0:
        raise ValueError("短久期美债槽位下限必须为 1.0（1–3 年美债；0–3 月国库券归纯现金）")
    for prev_s, next_s in itertools.pairwise(treasury_slots):
        if prev_s.maturity_max_years_inclusive != next_s.maturity_min_years_exclusive:
            raise ValueError(
                f"美债久期分段存在重叠或断档：{prev_s.id} 上限 "
                f"{prev_s.maturity_max_years_inclusive} != "
                f"{next_s.id} 下限 {next_s.maturity_min_years_exclusive}"
            )
    if treasury_slots[-1].maturity_max_years_inclusive is not None:
        raise ValueError("长久期美债槽位不应设置有限久期上限")

    # Validate exact 1-to-1 canonical benchmark index full-name mapping (S5).
    benchmark_index_names: dict[str, tuple[str, ...]] = {}
    index_name_to_family: dict[str, str] = {}
    for raw_fam, names_list in raw_index_names.items():
        fam = _canon_id(str(raw_fam), field_name="benchmark_family")
        if not isinstance(names_list, list) or not names_list:
            raise ValueError(f"[benchmark_index_names].{fam} 必须是非空指数全名列表")
        cleaned_names: list[str] = []
        for idx_name in names_list:
            norm_name = normalize_benchmark_index_name(idx_name)
            if norm_name in index_name_to_family and index_name_to_family[norm_name] != fam:
                raise ValueError(
                    f"基准指数全名 {idx_name!r} 同时映射到 "
                    f"{index_name_to_family[norm_name]!r} 与 {fam!r}（违反唯一性）"
                )
            index_name_to_family[norm_name] = fam
            cleaned_names.append(str(idx_name).strip())
        benchmark_index_names[fam] = tuple(cleaned_names)

    slot_families = set(seen_benchmarks)
    registry_families = set(benchmark_index_names)
    if missing_fams := sorted(slot_families - registry_families):
        raise ValueError(f"[benchmark_index_names] 缺少槽位基准族：{missing_fams}")
    if extra_fams := sorted(registry_families - slot_families):
        raise ValueError(f"[benchmark_index_names] 包含未分配到任何槽位的孤立族：{extra_fams}")

    slots_by_id = {s.id: s for s in slots}

    # S3: Fail-closed binding against `config/protocol.toml` `[provisional_benchmark.weights]`.
    proto_file = protocol_path if protocol_path is not None else _DEFAULT_PROTOCOL_FILE
    if not proto_file.is_file():
        raise ValueError(f"缺少规程配置文件 {proto_file}，无法校验临时参照组合槽位绑定")
    proto = config.load_protocol(proto_file.read_text(encoding="utf-8"))
    pb = proto.get("provisional_benchmark")
    if not isinstance(pb, dict) or not isinstance(pb.get("weights"), dict) or not pb["weights"]:
        raise ValueError("config/protocol.toml 缺少非空的 [provisional_benchmark.weights]")
    for ref_slot in pb["weights"]:
        canon_ref = _canon_id(str(ref_slot), field_name="provisional_benchmark_slot")
        if canon_ref not in slots_by_id:
            raise ValueError(
                f"config/protocol.toml [provisional_benchmark.weights] 引用的槽位 "
                f"{ref_slot!r} 不在 config/u2_slots.toml 中"
            )

    u2_start = _load_u2_start_date(
        universe_path if universe_path is not None else _DEFAULT_UNIVERSE_FILE
    )

    return U2SlotTable(
        universe=universe,
        version=version,
        frozen_before_etf_download=True,
        universe_start_date=u2_start,
        eligibility=eligibility,
        selection=selection,
        slots=tuple(slots),
        slots_by_id=slots_by_id,
        benchmark_index_names=benchmark_index_names,
        index_name_to_family=index_name_to_family,
        sha256=hashlib.sha256(raw_bytes).hexdigest(),
    )


def resolve_benchmark_family(
    index_name: str,
    table: U2SlotTable | None = None,
    *,
    unmatched_log: list[str] | None = None,
) -> str | None:
    """Resolve an official benchmark index full name strictly by normalized exact match (S5).

    Unmatched index names (e.g. style/factor variants like 'S&P 500 Growth Index') return
    `None` and are logged instead of loosely matching core slots.
    """
    tbl = table if table is not None else load_u2_slot_table()
    norm = normalize_benchmark_index_name(index_name)
    family = tbl.index_name_to_family.get(norm)
    if family is None:
        _LOGGER.info("未命中冻结基准指数全名表（不归类）：%r", index_name)
        if unmatched_log is not None:
            unmatched_log.append(index_name)
    return family


def _resolve_meta_benchmark_family(
    meta: EtfMetadata,
    tbl: U2SlotTable,
    *,
    unmatched_log: list[str] | None = None,
    allow_direct_family_id: bool = False,
) -> str | None:
    if meta.benchmark_index_name is None:
        if not allow_direct_family_id:
            raise ValueError(
                f"产品 {meta.symbol!r} 生产元数据必须提供 benchmark_index_name"
                "（禁止绕过冻结名称表仅填 benchmark_family；直接填族 ID 仅限测试显式开启）"
            )
        if meta.benchmark_family is None:
            raise ValueError(f"{meta.symbol} 必须提供 benchmark_family 或 benchmark_index_name")
        return _canon_id(meta.benchmark_family, field_name="benchmark_family")

    from_name = resolve_benchmark_family(
        meta.benchmark_index_name, tbl, unmatched_log=unmatched_log
    )
    if meta.benchmark_family is not None:
        fam_direct = _canon_id(meta.benchmark_family, field_name="benchmark_family")
        if from_name is None:
            return None
        if from_name != fam_direct:
            raise ValueError(
                f"{meta.symbol} 的 benchmark_family ({fam_direct!r}) "
                f"与 benchmark_index_name ({meta.benchmark_index_name!r} -> {from_name!r}) 冲突"
            )
    return from_name


def _normalize_exchange(exchange: str, rules: EligibilityRules) -> str:
    raw = _canon_exchange(exchange)
    return rules.exchange_aliases.get(raw, raw)


def _passes_global_eligibility(meta: EtfMetadata, rules: EligibilityRules) -> bool:
    if meta.delist_date is not None and meta.delist_date < meta.inception_date:
        raise ValueError(f"{meta.symbol} 的 delist_date 早于 inception_date")
    if meta.valid_from is not None and meta.valid_from < meta.inception_date:
        raise ValueError(f"{meta.symbol} 的 valid_from 早于 inception_date")
    if meta.valid_to is not None:
        eff_from = meta.valid_from if meta.valid_from is not None else meta.inception_date
        if meta.valid_to < eff_from:
            raise ValueError(f"{meta.symbol} 的 valid_to 早于 valid_from")
    if isinstance(meta.leverage_factor, bool) or not math.isfinite(meta.leverage_factor):
        raise ValueError(f"{meta.symbol} 的 leverage_factor 必须是有限数字")
    if _normalize_exchange(meta.exchange, rules) not in rules.allowed_exchanges:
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


def _matches_slot(
    meta: EtfMetadata,
    rule: SlotRule,
    *,
    resolved_family: str,
    maturity_basis: str,
) -> bool:
    if _canon_id(meta.asset_class, field_name="asset_class") != rule.asset_class:
        return False
    if _canon_id(meta.region, field_name="region") != rule.region:
        return False
    if _canon_id(meta.structure, field_name="structure") not in rule.allowed_structures:
        return False
    if _canon_id(meta.underlying_mechanism, field_name="mechanism") not in rule.allowed_mechanisms:
        return False
    if resolved_family not in rule.benchmark_families:
        return False

    if (
        rule.maturity_min_years_exclusive is not None
        or rule.maturity_max_years_inclusive is not None
    ):
        # B2(a): Treasury ETF matching a maturity-banded slot family MUST provide maturity_years.
        if (
            meta.maturity_years is None
            or isinstance(meta.maturity_years, bool)
            or not math.isfinite(meta.maturity_years)
        ):
            raise ValueError(
                f"美债产品 {meta.symbol!r} 命中基准族 {resolved_family!r}，"
                f"但缺少有效久期 maturity_years（须按 {maturity_basis} 提供）"
            )
        if (
            rule.maturity_min_years_exclusive is not None
            and not (meta.maturity_years > rule.maturity_min_years_exclusive)
        ) or (
            rule.maturity_max_years_inclusive is not None
            and not (meta.maturity_years <= rule.maturity_max_years_inclusive)
        ):
            hi_desc = (
                f"{rule.maturity_max_years_inclusive:g}]"
                if rule.maturity_max_years_inclusive is not None
                else "+inf)"
            )
            lo_desc = (
                f"({rule.maturity_min_years_exclusive:g}"
                if rule.maturity_min_years_exclusive is not None
                else "(-inf"
            )
            raise ValueError(
                f"美债产品 {meta.symbol!r} 命中基准族 {resolved_family!r}，"
                f"但久期 maturity_years={meta.maturity_years:g} 落在槽位 {rule.id} 区间 "
                f"{lo_desc}, {hi_desc} 之外（请按 {maturity_basis} 核对久期口径）"
            )

    return not (
        rule.min_commodity_sectors is not None
        and (
            meta.commodity_sectors_count is None
            or isinstance(meta.commodity_sectors_count, bool)
            or meta.commodity_sectors_count < rule.min_commodity_sectors
        )
    )


def classify_etf_slot(
    meta: EtfMetadata,
    table: U2SlotTable | None = None,
    *,
    unmatched_log: list[str] | None = None,
    allow_direct_family_id: bool = False,
) -> str | None:
    """Mechanically classify an ETF into its unique U2 slot, or None if ineligible/outside pool.

    Fails closed (`ValueError`) if:
    - Production metadata omits `benchmark_index_name` (`allow_direct_family_id=False`, B'-3);
    - A product matches more than one slot;
    - A Treasury product matching a maturity-banded slot family is missing/conflicts on
      `maturity_years` (B2a).
    """
    tbl = table if table is not None else load_u2_slot_table()
    if not _passes_global_eligibility(meta, tbl.eligibility):
        return None
    resolved_family = _resolve_meta_benchmark_family(
        meta,
        tbl,
        unmatched_log=unmatched_log,
        allow_direct_family_id=allow_direct_family_id,
    )
    if resolved_family is None:
        return None
    matches = [
        slot.id
        for slot in tbl.slots
        if _matches_slot(
            meta,
            slot,
            resolved_family=resolved_family,
            maturity_basis=tbl.eligibility.maturity_basis,
        )
    ]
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


@dataclass(frozen=True)
class _MetaInterval:
    valid_from: date
    valid_to: date | None
    meta: EtfMetadata
    classified_slot: str | None


def _build_symbol_intervals(
    metadata: Sequence[EtfMetadata],
    tbl: U2SlotTable,
    *,
    unmatched_log: list[str] | None = None,
    allow_direct_family_id: bool = False,
) -> tuple[dict[str, tuple[_MetaInterval, ...]], dict[str, date], dict[str, date | None]]:
    grouped: dict[str, list[_MetaInterval]] = {}
    inception_by_sym: dict[str, date] = {}
    delist_by_sym: dict[str, date | None] = {}

    for m in metadata:
        sym = _canon_symbol(m.symbol)
        slot = classify_etf_slot(
            m,
            tbl,
            unmatched_log=unmatched_log,
            allow_direct_family_id=allow_direct_family_id,
        )
        eff_from = m.valid_from if m.valid_from is not None else m.inception_date
        eff_to = m.valid_to
        if eff_from < m.inception_date:
            raise ValueError(f"产品 {sym!r} 的 valid_from 早于 inception_date")
        if eff_to is not None and eff_to < eff_from:
            raise ValueError(f"产品 {sym!r} 的 valid_to 早于 valid_from")
        if sym in inception_by_sym:
            if inception_by_sym[sym] != m.inception_date:
                raise ValueError(f"产品 {sym!r} 多条元数据的 inception_date 不一致")
            if delist_by_sym[sym] != m.delist_date:
                raise ValueError(f"产品 {sym!r} 多条元数据的 delist_date 不一致")
        else:
            inception_by_sym[sym] = m.inception_date
            delist_by_sym[sym] = m.delist_date
        grouped.setdefault(sym, []).append(
            _MetaInterval(valid_from=eff_from, valid_to=eff_to, meta=m, classified_slot=slot)
        )

    ordered: dict[str, tuple[_MetaInterval, ...]] = {}
    for sym, intervals in grouped.items():
        intervals.sort(key=lambda iv: (iv.valid_from, iv.valid_to or date.max))
        for prev_iv, next_iv in itertools.pairwise(intervals):
            if prev_iv.valid_to is None or next_iv.valid_from <= prev_iv.valid_to:
                raise ValueError(f"产品 {sym!r} 的元数据生效区间存在重叠或未封闭前段")
        ordered[sym] = tuple(intervals)

    return ordered, inception_by_sym, delist_by_sym


def _validate_interval_continuity(
    intervals_by_sym: Mapping[str, tuple[_MetaInterval, ...]],
    inception_by_sym: Mapping[str, date],
    delist_by_sym: Mapping[str, date | None],
    ever_slot_syms: set[str],
    dates: list[date],
) -> None:
    """Enforce contiguous metadata coverage without trading-day gaps (B'-5).

    Every slot member must start at `inception_date`, and every symbol's intervals must cover
    every trading day `t` in `[max(dates[0], inception_date), delist_date)` (or through
    `dates[-1]` if not delisted). Any missing trading day raises `ValueError` instead of
    silently disqualifying an incumbent.
    """
    for sym in sorted(ever_slot_syms):
        ivs = intervals_by_sym[sym]
        inc_d = inception_by_sym[sym]
        if ivs[0].valid_from > inc_d:
            raise ValueError(
                f"产品 {sym!r} 的元数据区间起点 ({ivs[0].valid_from}) 晚于上市日 ({inc_d})，"
                "存在起点缺口"
            )

    for sym in sorted(intervals_by_sym):
        ivs = intervals_by_sym[sym]
        inc_d = inception_by_sym[sym]
        del_d = delist_by_sym[sym]
        start_i = bisect.bisect_left(dates, max(dates[0], inc_d))
        end_i = bisect.bisect_left(dates, del_d) if del_d is not None else len(dates)
        if start_i >= end_i:
            continue
        pos = start_i
        for iv in ivs:
            if iv.valid_to is not None and iv.valid_to < dates[pos]:
                continue
            if iv.valid_from > dates[pos]:
                raise ValueError(
                    f"产品 {sym!r} 的元数据区间在交易日 {dates[pos]} 存在缺口"
                    f"（直到 {iv.valid_from} 才恢复覆盖；若真实丧失资格须显式记录不匹配分类段）"
                )
            if iv.valid_to is None:
                pos = end_i
                break
            pos = min(end_i, bisect.bisect_right(dates, iv.valid_to))
            if pos >= end_i:
                break
        if pos < end_i:
            raise ValueError(
                f"产品 {sym!r} 的元数据区间在交易日 {dates[pos]} 提前终止"
                "（未连续覆盖至退市日或运行终点）"
            )


def _active_interval(intervals: Sequence[_MetaInterval], t: date) -> _MetaInterval | None:
    for iv in intervals:
        if iv.valid_from <= t and (iv.valid_to is None or t <= iv.valid_to):
            return iv
    return None


def select_slot_leaders(
    *,
    slot_id: str,
    trading_dates: Sequence[date],
    metadata: Sequence[EtfMetadata],
    bars: Sequence[UnadjustedBar],
    output_from: date | None = None,
    table: U2SlotTable | None = None,
    unmatched_log: list[str] | None = None,
    allow_direct_family_id: bool = False,
) -> tuple[SlotLeadershipDecision, ...]:
    """Deterministically select point-in-time slot leaders across `trading_dates`.

    Path-independent & strictly causal (B1 + S1 + S2 + B'-3..B'-5):
    - State machine MUST start at or before `table.universe_start_date` (1993-01-29) and at or
      before every slot member's `inception_date` (first US exchange trading day, B'-4;
      ineligible/out-of-slot products with earlier inception dates do not abort selection);
    - Production metadata MUST provide `benchmark_index_name` (`allow_direct_family_id=False`,
      B'-3) and cover every active trading day contiguously without gaps (B'-5);
    - Seasoning counts trading-calendar days from `inception_date` through `t` (`>= 252`);
    - Evaluates dynamic point-in-time metadata intervals (`valid_from`/`valid_to`) on every day `t`,
      forcing immediate switch (`forced_disqualification`) if an incumbent loses slot eligibility;
    - During an incumbent's 1-4 day halt, compares challengers against the incumbent's unbiased
      valid-day ADV mean so a 1-day halt never secretly lowers the 1.25x switch hurdle (S2);
    - Decision at `trading_dates[idx]` uses ONLY bars/metadata on `<= t`, effective `t + 1`.
    """
    tbl = table if table is not None else load_u2_slot_table()
    canon_slot = _canon_id(slot_id, field_name="slot_id")
    if canon_slot not in tbl.slots_by_id:
        raise ValueError(f"未知 U2 槽位：{slot_id!r}")
    if output_from is not None and type(output_from) is not date:
        raise ValueError("output_from 必须是 date 类型")

    dates = list(trading_dates)
    if not dates:
        return ()
    for prev_d, curr_d in itertools.pairwise(dates):
        if curr_d <= prev_d:
            raise ValueError("trading_dates 必须严格递增且无重复日期")

    # B1: Refuse cold-start truncated runs that start after U2 universe start (1993-01-29).
    if dates[0] > tbl.universe_start_date:
        raise ValueError(
            f"trading_dates 起点 ({dates[0]}) 晚于 U2 宇宙起点 ({tbl.universe_start_date})："
            "状态机必须从宇宙起点运行以消除冷启动与路径依赖，截取输出请使用 output_from 参数"
        )

    intervals_by_sym, inception_by_sym, delist_by_sym = _build_symbol_intervals(
        metadata,
        tbl,
        unmatched_log=unmatched_log,
        allow_direct_family_id=allow_direct_family_id,
    )

    # Track every symbol that enters `canon_slot` in at least one metadata interval.
    ever_slot_syms = {
        sym
        for sym, ivs in intervals_by_sym.items()
        if any(iv.classified_slot == canon_slot for iv in ivs)
    }

    # B1 + B'-4: Refuse runs starting after any slot member's inception_date (first US exchange
    # trading day). Ineligible or out-of-slot products (e.g. a 1990 CEF) do not abort selection.
    for sym in sorted(ever_slot_syms):
        inc_d = inception_by_sym[sym]
        if dates[0] > inc_d:
            raise ValueError(f"产品 {sym!r} 上市日 ({inc_d}) 早于 trading_dates 起点 ({dates[0]})")

    # B'-5: Reject any trading-day coverage gap across metadata intervals.
    _validate_interval_continuity(
        intervals_by_sym, inception_by_sym, delist_by_sym, ever_slot_syms, dates
    )

    inception_idx_by_sym = {
        sym: bisect.bisect_left(dates, inception_by_sym[sym]) for sym in ever_slot_syms
    }

    bars_by_sym_date: dict[str, dict[date, UnadjustedBar]] = {sym: {} for sym in ever_slot_syms}
    for b in bars:
        sym = _canon_symbol(b.symbol)
        if sym not in ever_slot_syms:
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

    incumbent: str | None = None
    incumbent_halt_days = 0
    lead_streaks: dict[str, int] = {}
    decisions: list[SlotLeadershipDecision] = []

    for idx, t in enumerate(dates):
        effective_d = dates[idx + lag] if idx + lag < len(dates) else None
        win_start = max(0, idx - win + 1)
        win_dates = dates[win_start : idx + 1]

        # Point-in-time active slot members on date `t` (S1 + B'-5 defense-in-depth).
        active_slot_syms: set[str] = set()
        for sym in ever_slot_syms:
            iv = _active_interval(intervals_by_sym[sym], t)
            if iv is None:
                inc_d = inception_by_sym[sym]
                del_d = delist_by_sym[sym]
                if inc_d <= t and (del_d is None or t < del_d):
                    raise ValueError(f"产品 {sym!r} 在交易日 {t} 缺少元数据覆盖")
                continue
            if iv.classified_slot == canon_slot:
                active_slot_syms.add(sym)

        # Evaluate all candidates eligible to be elected at close `t` (for `t + 1`).
        eligible_adv: dict[str, float] = {}
        if len(win_dates) >= win:
            for sym in active_slot_syms:
                inc_d = inception_by_sym[sym]
                if inc_d > t:
                    continue
                del_d = delist_by_sym[sym]
                if del_d is not None and t >= del_d:
                    continue
                # B1: Trading-calendar seasoning days since inception_date.
                trading_days_listed = idx - inception_idx_by_sym[sym] + 1
                if trading_days_listed < min_listed:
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
            key=lambda s: (-eligible_adv[s], inception_by_sym[s], s),
        )

        # Check incumbent health: disqualification (S1), delisting, or >= 5 halt days.
        forced_drop_reason: str | None = None
        incumbent_adv_for_compare: float | None = None
        if incumbent is not None:
            del_d = delist_by_sym[incumbent]
            inc_bar = bars_by_sym_date[incumbent].get(t)
            delisted_now = (del_d is not None and t >= del_d) or (
                inc_bar is not None and inc_bar.is_delisted
            )
            if delisted_now:
                forced_drop_reason = "forced_delist_or_halt"
            elif incumbent not in active_slot_syms:
                forced_drop_reason = "forced_disqualification"
            elif not _is_valid_trading_bar(inc_bar):
                incumbent_halt_days += 1
                if incumbent_halt_days >= halt_limit:
                    forced_drop_reason = "forced_delist_or_halt"
            else:
                incumbent_halt_days = 0

            if forced_drop_reason is None:
                if incumbent in eligible_adv:
                    incumbent_adv_for_compare = eligible_adv[incumbent]
                elif len(win_dates) >= win:
                    # S2: Average over incumbent's VALID trading days so a 1-4 day halt never
                    # secretly depresses incumbent ADV and lowers the 1.25x switch hurdle.
                    sym_bars = bars_by_sym_date[incumbent]
                    valid_dvs = [
                        b.unadjusted_close * b.unadjusted_volume
                        for d in win_dates
                        if (b := sym_bars.get(d)) is not None and _is_valid_trading_bar(b)
                    ]
                    incumbent_adv_for_compare = (
                        sum(valid_dvs) / len(valid_dvs) if valid_dvs else 0.0
                    )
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
        elif forced_drop_reason is not None:
            incumbent = ranked[0] if ranked else None
            incumbent_halt_days = 0
            lead_streaks.clear()
            switch_reason = forced_drop_reason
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
        if output_from is None or t >= output_from:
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
