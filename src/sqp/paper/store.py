"""Append-only SHA-256 hash-chained private persistence for G6 paper-trading sessions.

All numerical paper-trading records and E5 evaluation reports stay strictly inside the private
storage backend (`LocalStore` or `GcsStore`, Rule 3):
- `derived/paper/<strategy_id>/spec.json` — immutable pre-committed stop spec & session config.
- `derived/paper/<strategy_id>/days/YYYY-MM-DD.json` — append-only SHA-256 hash-chained daily
  records, each bound to `stop_spec_sha256` and `prev_sha256`.
- `derived/paper/<strategy_id>/e5-reports/<as_of_date>.json` (or `.rN.json` revisions) — full
  numerical E5 evaluation report written create-only via `Store.put`.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from sqp import storage
from sqp.paper.e5 import CycleSlippageRecord, PaperE5Verdict, evaluate_paper_e5
from sqp.paper.portfolio import AccountingMode
from sqp.paper.simulator import (
    _require_finite_float,
    _require_nonempty_str,
    _require_pos_float,
    _require_utc,
)
from sqp.paper.stops import StopConditionsSpec, validate_stop_conditions
from sqp.research import verdict

PAPER_SCHEMA_VERSION = 1
GENESIS_SHA256 = "0" * 64
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_STRATEGY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class PaperIntegrityError(ValueError):
    """Raised when stored paper-trading specs or daily hash chains fail verification."""


def _canonical_json_bytes(obj: dict[str, object]) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def _sha256_dict(obj: dict[str, object]) -> str:
    return hashlib.sha256(_canonical_json_bytes(obj)).hexdigest()


def _validate_commit(commit: str) -> str:
    if not isinstance(commit, str):
        raise ValueError("code_commit 必须是字符串")
    c = commit.strip()
    if c and not _COMMIT_RE.match(c):
        raise ValueError(f"code_commit 必须是 40 位小写十六进制提交号或空字符串，实际为 {c!r}")
    return c


def _validate_strategy_id(strategy_id: str) -> str:
    sid = _require_nonempty_str(strategy_id, "strategy_id")
    if not _STRATEGY_ID_RE.match(sid) or ".." in sid:
        raise ValueError(
            "strategy_id 仅允许字母/数字开头，含字母、数字、点、下划线或连字符"
            "（最长 64 位，且不含 ..）"
        )
    return sid


def paper_spec_key(strategy_id: str) -> str:
    return f"derived/paper/{_validate_strategy_id(strategy_id)}/spec.json"


def paper_days_prefix(strategy_id: str) -> str:
    return f"derived/paper/{_validate_strategy_id(strategy_id)}/days/"


def paper_day_key(strategy_id: str, day: date) -> str:
    if type(day) is not date:
        raise ValueError("day 必须是 datetime.date")
    return f"{paper_days_prefix(strategy_id)}{day.isoformat()}.json"


def paper_reports_prefix(strategy_id: str) -> str:
    return f"derived/paper/{_validate_strategy_id(strategy_id)}/e5-reports/"


@dataclass(frozen=True)
class StoredPaperSession:
    """Verified immutable session specification plus hash-chained daily records."""

    strategy_id: str
    stop_spec: StopConditionsSpec
    stop_spec_sha256: str
    initial_equity_usd: float
    accounting_mode: AccountingMode
    created_at_utc: str
    spec_code_commit: str
    records: tuple[dict[str, object], ...]
    chain_head_sha256: str


def init_paper_session_store(
    store: storage.Store,
    stop_spec: StopConditionsSpec,
    *,
    initial_equity_usd: float,
    accounting_mode: AccountingMode,
    created_at_utc: datetime | None = None,
    code_commit: str = "",
    protocol_path: Path | None = None,
) -> tuple[str, str]:
    """Persist immutable pre-committed session spec (create-only, refuses overwrite)."""
    protocol = verdict.load_protocol_spec(protocol_path)
    validate_stop_conditions(stop_spec, protocol, protocol_path=protocol_path)
    init_eq = _require_pos_float(initial_equity_usd, "initial_equity_usd")
    if accounting_mode not in ("cash_and_holdings", "perp_margin"):
        raise ValueError(f"不支持的记账模式：{accounting_mode!r}")
    ts = _require_utc(created_at_utc or datetime.now(UTC), "created_at_utc")
    commit = _validate_commit(code_commit)

    body: dict[str, object] = {
        "schema_version": PAPER_SCHEMA_VERSION,
        "strategy_id": stop_spec.strategy_id,
        "stop_spec": stop_spec.to_dict(),
        "stop_spec_sha256": stop_spec.spec_sha256(),
        "initial_equity_usd": init_eq,
        "accounting_mode": accounting_mode,
        "created_at_utc": ts.isoformat(),
        "code_commit": commit,
    }
    digest = _sha256_dict(body)
    payload = dict(body)
    payload["spec_record_sha256"] = digest
    key = paper_spec_key(stop_spec.strategy_id)
    store.put(key, _canonical_json_bytes(payload), content_type="application/json")
    return key, digest


def load_paper_session(store: storage.Store, strategy_id: str) -> StoredPaperSession:
    """Load and cryptographically verify `spec.json` and the entire `days/*.json` hash chain."""
    sid = _validate_strategy_id(strategy_id)
    spec_key = paper_spec_key(sid)
    if not store.exists(spec_key):
        raise PaperIntegrityError(f"找不到模拟盘规格文件：{spec_key}")
    try:
        raw_spec = store.get(spec_key)
    except OSError as exc:
        raise PaperIntegrityError(f"无法读取模拟盘规格文件 {spec_key}：{exc}") from exc
    try:
        spec_doc = json.loads(raw_spec.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PaperIntegrityError(f"模拟盘规格 JSON 解析失败：{exc}") from exc
    if not isinstance(spec_doc, dict):
        raise PaperIntegrityError("模拟盘规格顶层必须是 JSON 对象")
    recorded_spec_hash = spec_doc.get("spec_record_sha256")
    if not isinstance(recorded_spec_hash, str):
        raise PaperIntegrityError("模拟盘规格缺少 spec_record_sha256")
    spec_body = {k: v for k, v in spec_doc.items() if k != "spec_record_sha256"}
    if _sha256_dict(spec_body) != recorded_spec_hash:
        raise PaperIntegrityError("模拟盘规格哈希校验失败（疑似被篡改）")
    if (
        type(spec_doc.get("schema_version")) is not int
        or spec_doc.get("schema_version") != PAPER_SCHEMA_VERSION
    ):
        raise PaperIntegrityError("不支持的模拟盘规格版本")
    if spec_doc.get("strategy_id") != sid:
        raise PaperIntegrityError("模拟盘规格 strategy_id 与请求不一致")

    try:
        stop_spec = StopConditionsSpec.from_dict(spec_doc.get("stop_spec"))  # type: ignore[arg-type]
    except ValueError as exc:
        raise PaperIntegrityError(f"模拟盘停止条件非法：{exc}") from exc
    if stop_spec.strategy_id != sid:
        raise PaperIntegrityError("停止条件 strategy_id 与规格不一致")
    expected_spec_sha = stop_spec.spec_sha256()
    if spec_doc.get("stop_spec_sha256") != expected_spec_sha:
        raise PaperIntegrityError("停止条件内容指纹 stop_spec_sha256 不匹配")

    try:
        init_eq = _require_pos_float(spec_doc.get("initial_equity_usd"), "initial_equity_usd")  # type: ignore[arg-type]
    except ValueError as exc:
        raise PaperIntegrityError(f"initial_equity_usd 非法：{exc}") from exc
    acc_mode = spec_doc.get("accounting_mode")
    if acc_mode not in ("cash_and_holdings", "perp_margin"):
        raise PaperIntegrityError(f"accounting_mode 非法：{acc_mode!r}")
    created_at = spec_doc.get("created_at_utc")
    if not isinstance(created_at, str) or not created_at:
        raise PaperIntegrityError("created_at_utc 缺失")
    spec_commit = spec_doc.get("code_commit", "")
    try:
        spec_commit = _validate_commit(spec_commit)  # type: ignore[arg-type]
    except ValueError as exc:
        raise PaperIntegrityError(str(exc)) from exc

    prefix = paper_days_prefix(sid)
    day_keys = sorted(store.keys(prefix))
    records: list[dict[str, object]] = []
    prev_hash = GENESIS_SHA256
    prev_day: date | None = None
    prev_as_of_utc: datetime | None = None
    seen_halt = False

    for expected_seq, key in enumerate(day_keys, start=1):
        rel = key[len(prefix) :]
        if not rel.endswith(".json") or "/" in rel or not _DAY_RE.match(rel[:-5]):
            raise PaperIntegrityError(f"days/ 下出现非法文件名：{key}")
        file_day_str = rel[:-5]
        try:
            raw_day = store.get(key)
        except OSError as exc:
            raise PaperIntegrityError(f"无法读取日报对象 {key}：{exc}") from exc
        try:
            doc = json.loads(raw_day.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PaperIntegrityError(f"日报 {key} JSON 解析失败：{exc}") from exc
        if not isinstance(doc, dict):
            raise PaperIntegrityError(f"日报 {key} 顶层必须是 JSON 对象")
        rec_hash = doc.get("record_sha256")
        if not isinstance(rec_hash, str):
            raise PaperIntegrityError(f"日报 {key} 缺少 record_sha256")
        body = {k: v for k, v in doc.items() if k != "record_sha256"}
        if _sha256_dict(body) != rec_hash:
            raise PaperIntegrityError(f"日报 {key} SHA-256 哈希校验失败（疑似被篡改）")
        if (
            type(doc.get("schema_version")) is not int
            or doc.get("schema_version") != PAPER_SCHEMA_VERSION
        ):
            raise PaperIntegrityError(f"日报 {key} 版本不匹配")
        if doc.get("strategy_id") != sid:
            raise PaperIntegrityError(f"日报 {key} strategy_id 不一致")
        if doc.get("day") != file_day_str:
            raise PaperIntegrityError(f"日报 {key} 内部日期与文件名不一致")
        if type(doc.get("seq")) is not int or doc.get("seq") != expected_seq:
            raise PaperIntegrityError(f"日报 {key} 序号与期望 {expected_seq} 不连续")
        if doc.get("prev_sha256") != prev_hash:
            raise PaperIntegrityError(f"日报 {key} 前序哈希链断裂")
        if doc.get("stop_spec_sha256") != expected_spec_sha:
            raise PaperIntegrityError(f"日报 {key} 绑定的 stop_spec_sha256 与初始规格不一致")
        if seen_halt:
            raise PaperIntegrityError(f"日报 {key} 出现在不可逆硬停机之后")
        try:
            parsed_day = date.fromisoformat(file_day_str)
        except ValueError as exc:
            raise PaperIntegrityError(f"日报 {key} 日期无效：{exc}") from exc
        if prev_day is not None and parsed_day <= prev_day:
            raise PaperIntegrityError(f"日报 {key} 日期未严格递增")
        as_of_raw = doc.get("as_of_utc")
        if not isinstance(as_of_raw, str) or not as_of_raw:
            raise PaperIntegrityError(f"日报 {key} 缺少 as_of_utc")
        try:
            parsed_as_of = _require_utc(datetime.fromisoformat(as_of_raw), f"{key}.as_of_utc")
        except ValueError as exc:
            raise PaperIntegrityError(f"日报 {key} as_of_utc 无效：{exc}") from exc
        if prev_as_of_utc is not None and parsed_as_of <= prev_as_of_utc:
            raise PaperIntegrityError(f"日报 {key} as_of_utc 未严格递增")
        halted_raw = doc.get("halted")
        if type(halted_raw) is not bool:
            raise PaperIntegrityError(f"日报 {key} 字段 halted 必须是布尔值")
        if halted_raw:
            seen_halt = True
        prev_day = parsed_day
        prev_as_of_utc = parsed_as_of
        prev_hash = rec_hash
        records.append(doc)

    return StoredPaperSession(
        strategy_id=sid,
        stop_spec=stop_spec,
        stop_spec_sha256=expected_spec_sha,
        initial_equity_usd=init_eq,
        accounting_mode=acc_mode,
        created_at_utc=created_at,
        spec_code_commit=spec_commit,
        records=tuple(records),
        chain_head_sha256=prev_hash,
    )


def _strict_float_field(rec: dict[str, object], key: str, day: str) -> float:
    val = rec.get(key)
    try:
        return _require_finite_float(val, f"{day}.{key}")  # type: ignore[arg-type]
    except ValueError as exc:
        raise PaperIntegrityError(f"日报 {day} 字段 {key} 非法：{exc}") from exc


def _strict_optional_float_field(rec: dict[str, object], key: str, day: str) -> float | None:
    val = rec.get(key)
    if val is None:
        return None
    try:
        return _require_finite_float(val, f"{day}.{key}")  # type: ignore[arg-type]
    except ValueError as exc:
        raise PaperIntegrityError(f"日报 {day} 字段 {key} 非法：{exc}") from exc


def _strict_nonneg_int_field(rec: dict[str, object], key: str, day: str) -> int:
    val = rec.get(key, 0)
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise PaperIntegrityError(f"日报 {day} 字段 {key} 必须是非负整数")
    return val


def _strict_bool_field(rec: dict[str, object], key: str, day: str) -> bool:
    val = rec.get(key, False)
    if type(val) is not bool:
        raise PaperIntegrityError(f"日报 {day} 字段 {key} 必须是布尔值")
    return val


def append_paper_day_record(
    store: storage.Store,
    strategy_id: str,
    *,
    day: date,
    as_of_utc: datetime,
    equity_usd: float,
    period_net_return: float,
    drawdown_pct: float,
    risk_free_return: float | None = None,
    net_exposure_ratio: float | None = None,
    reconciliation_errors: int = 0,
    runtime_errors: int = 0,
    data_gap: bool = False,
    halted: bool = False,
    halt_reasons: tuple[str, ...] = (),
    rebalance_cycle: CycleSlippageRecord | None = None,
    rebalance_cycles: Sequence[CycleSlippageRecord] = (),
    code_commit: str = "",
) -> tuple[str, str]:
    """Append one hash-chained daily record to the private store (create-only)."""
    session = load_paper_session(store, strategy_id)
    if any(r.get("halted") is True for r in session.records):
        raise RuntimeError("模拟盘已触发不可逆硬停机，禁止继续追加日报")
    if type(day) is not date:
        raise ValueError("day 必须是 datetime.date")
    ts = _require_utc(as_of_utc, "as_of_utc")
    if session.records:
        last_day = date.fromisoformat(str(session.records[-1]["day"]))
        if day <= last_day:
            raise ValueError(
                f"新日报日期 {day.isoformat()} 必须严格晚于最新日期 {last_day.isoformat()}"
            )
        last_as_of = _require_utc(
            datetime.fromisoformat(str(session.records[-1]["as_of_utc"])),
            "last_as_of_utc",
        )
        if ts <= last_as_of:
            raise ValueError(
                f"新日报时间戳 {ts.isoformat()} 必须严格晚于上一期 {last_as_of.isoformat()}"
            )
    eq = _require_finite_float(equity_usd, "equity_usd")
    ret = _require_finite_float(period_net_return, "period_net_return")
    dd = _require_finite_float(drawdown_pct, "drawdown_pct")
    if dd < 0.0 or dd > 1.0:
        raise ValueError("drawdown_pct 必须在 [0.0, 1.0] 之间")
    rf = (
        _require_finite_float(risk_free_return, "risk_free_return")
        if risk_free_return is not None
        else None
    )
    net_exp = (
        _require_finite_float(net_exposure_ratio, "net_exposure_ratio")
        if net_exposure_ratio is not None
        else None
    )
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
    if type(data_gap) is not bool or type(halted) is not bool:
        raise ValueError("data_gap 与 halted 必须是布尔值")
    commit = _validate_commit(code_commit)

    all_day_cycles: list[CycleSlippageRecord] = []
    if rebalance_cycle is not None:
        all_day_cycles.append(rebalance_cycle)
    all_day_cycles.extend(rebalance_cycles)

    cycle_dicts: list[dict[str, object]] = []
    seen_ids: set[str] = set()
    scheduled_count = 0
    for cyc in all_day_cycles:
        if cyc.as_of_date != day:
            raise ValueError("rebalance_cycle.as_of_date 必须等于当日日期 day")
        if cyc.cycle_id in seen_ids:
            raise ValueError(f"当日存在重复的调仓周期编号：{cyc.cycle_id!r}")
        seen_ids.add(cyc.cycle_id)
        if cyc.cycle_kind == "scheduled":
            scheduled_count += 1
            if scheduled_count > 1:
                raise ValueError(f"当日 {day.isoformat()} 不得重复登记多个 scheduled 调仓周期")
        cycle_dicts.append(
            {
                "cycle_id": cyc.cycle_id,
                "as_of_date": cyc.as_of_date.isoformat(),
                "executed_notional_usd": cyc.executed_notional_usd,
                "realized_slippage_bps": cyc.realized_slippage_bps,
                "budgeted_slippage_bps": cyc.budgeted_slippage_bps,
                "fill_ratio": cyc.fill_ratio,
                "cycle_kind": cyc.cycle_kind,
                "outcome": cyc.outcome,
            }
        )

    seq = len(session.records) + 1
    body: dict[str, object] = {
        "schema_version": PAPER_SCHEMA_VERSION,
        "seq": seq,
        "strategy_id": session.strategy_id,
        "day": day.isoformat(),
        "as_of_utc": ts.isoformat(),
        "stop_spec_sha256": session.stop_spec_sha256,
        "code_commit": commit,
        "prev_sha256": session.chain_head_sha256,
        "equity_usd": eq,
        "period_net_return": ret,
        "risk_free_return": rf,
        "net_exposure_ratio": net_exp,
        "drawdown_pct": dd,
        "reconciliation_errors": reconciliation_errors,
        "runtime_errors": runtime_errors,
        "data_gap": data_gap,
        "halted": halted,
        "halt_reasons": list(halt_reasons),
        "rebalance_cycles": cycle_dicts,
    }
    rec_hash = _sha256_dict(body)
    payload = dict(body)
    payload["record_sha256"] = rec_hash
    key = paper_day_key(session.strategy_id, day)
    store.put(key, _canonical_json_bytes(payload), content_type="application/json")
    return key, rec_hash


def _put_report_revision(store: storage.Store, strategy_id: str, tag: str, data: bytes) -> str:
    prefix = paper_reports_prefix(strategy_id)
    for rev in range(1, 10_000):
        cand = f"{prefix}{tag}.json" if rev == 1 else f"{prefix}{tag}.r{rev}.json"
        try:
            store.put(cand, data, content_type="application/json")
            return cand
        except storage.ObjectExists:
            continue
    raise storage.ObjectExists(f"E5 报告修订次数超限：{prefix}{tag}")


def evaluate_stored_paper_session(
    store: storage.Store,
    strategy_id: str,
    *,
    code_commit: str = "",
    protocol_path: Path | None = None,
    write_report: bool = True,
) -> tuple[PaperE5Verdict, str | None, str | None]:
    """Verify hash-chained records in private store, run E5 adjudication, and persist report."""
    session = load_paper_session(store, strategy_id)
    commit = _validate_commit(code_commit)

    dates: list[date] = []
    net_rets: list[float] = []
    equities: list[float] = []
    rf_list: list[float] = []
    has_any_rf = False
    has_missing_rf = False
    net_exp_list: list[float] = []
    has_missing_net_exp = False
    cycles: list[CycleSlippageRecord] = []
    total_recon_errs = 0
    total_runtime_errs = 0
    total_data_gaps = 0
    halted_any = False
    all_halt_reasons: list[str] = []

    for rec in session.records:
        day_str = str(rec["day"])
        d = date.fromisoformat(day_str)
        dates.append(d)
        net_rets.append(_strict_float_field(rec, "period_net_return", day_str))
        equities.append(_strict_float_field(rec, "equity_usd", day_str))

        rf_val = _strict_optional_float_field(rec, "risk_free_return", day_str)
        if rf_val is None:
            has_missing_rf = True
        else:
            has_any_rf = True
            rf_list.append(rf_val)

        ne_val = _strict_optional_float_field(rec, "net_exposure_ratio", day_str)
        if ne_val is None:
            has_missing_net_exp = True
        else:
            net_exp_list.append(ne_val)

        total_recon_errs += _strict_nonneg_int_field(rec, "reconciliation_errors", day_str)
        total_runtime_errs += _strict_nonneg_int_field(rec, "runtime_errors", day_str)
        if _strict_bool_field(rec, "data_gap", day_str):
            total_data_gaps += 1
        if _strict_bool_field(rec, "halted", day_str):
            halted_any = True
            raw_reasons = rec.get("halt_reasons", [])
            if not isinstance(raw_reasons, list) or not all(
                isinstance(x, str) for x in raw_reasons
            ):
                raise PaperIntegrityError(f"日报 {day_str} halt_reasons 必须是字符串列表")
            for r_str in raw_reasons:
                if r_str not in all_halt_reasons:
                    all_halt_reasons.append(r_str)

        raw_cycles = rec.get("rebalance_cycles", [])
        if not isinstance(raw_cycles, list):
            raise PaperIntegrityError(f"日报 {day_str} rebalance_cycles 必须是列表")
        for cyc in raw_cycles:
            if not isinstance(cyc, dict):
                raise PaperIntegrityError(f"日报 {day_str} rebalance_cycles 项格式非法")
            try:
                cyc_date_raw = cyc.get("as_of_date")
                if not isinstance(cyc_date_raw, str):
                    raise ValueError("as_of_date 必须是字符串")
                cyc_date = date.fromisoformat(cyc_date_raw)
                if cyc_date != d:
                    raise ValueError(f"周期日期 {cyc_date.isoformat()} 与日报日期 {day_str} 不一致")
                cyc_kind_raw = cyc.get("cycle_kind")
                if not isinstance(cyc_kind_raw, str):
                    raise ValueError("cycle_kind 缺失或不是字符串")
                cyc_outcome_raw = cyc.get("outcome")
                if not isinstance(cyc_outcome_raw, str):
                    raise ValueError("outcome 缺失或不是字符串")
                cycles.append(
                    CycleSlippageRecord(
                        cycle_id=cyc.get("cycle_id"),  # type: ignore[arg-type]
                        as_of_date=cyc_date,
                        executed_notional_usd=cyc.get("executed_notional_usd"),  # type: ignore[arg-type]
                        realized_slippage_bps=cyc.get("realized_slippage_bps"),  # type: ignore[arg-type]
                        budgeted_slippage_bps=cyc.get("budgeted_slippage_bps"),  # type: ignore[arg-type]
                        fill_ratio=cyc.get("fill_ratio"),  # type: ignore[arg-type]
                        cycle_kind=cyc_kind_raw,  # type: ignore[arg-type]
                        outcome=cyc_outcome_raw,  # type: ignore[arg-type]
                    )
                )
            except ValueError as exc:
                raise PaperIntegrityError(
                    f"日报 {day_str} rebalance_cycles 字段非法：{exc}"
                ) from exc

    rf_arg: list[float] | None
    if session.stop_spec.return_basis == "excess_over_risk_free":
        if has_missing_rf and dates:
            raise PaperIntegrityError("excess_over_risk_free 会话存在缺失 risk_free_return 的日报")
        rf_arg = rf_list
    else:
        rf_arg = rf_list if (has_any_rf and not has_missing_rf) else None

    net_exp_arg: list[float] | None
    if session.stop_spec.return_basis == "self_financing_long_short":
        if has_missing_net_exp and dates:
            raise PaperIntegrityError(
                "self_financing_long_short 会话存在缺失 net_exposure_ratio 的日报"
            )
        net_exp_arg = net_exp_list
    else:
        net_exp_arg = None

    e5_verdict = evaluate_paper_e5(
        stop_spec=session.stop_spec,
        trading_dates=dates,
        period_net_returns=net_rets,
        equity_curve=equities,
        initial_equity_usd=session.initial_equity_usd,
        cycle_slippages=cycles,
        risk_free_returns=rf_arg,
        net_exposure_ratios=net_exp_arg,
        reconciliation_errors=total_recon_errs,
        unhandled_runtime_errors=total_runtime_errs,
        data_gap_periods=total_data_gaps,
        halted_by_stop_condition=halted_any,
        halt_reasons=all_halt_reasons,
        ledger_chain_valid=True,
        records_chain_head_sha256=session.chain_head_sha256,
        protocol_path=protocol_path,
    )

    if not write_report:
        return e5_verdict, None, None

    tag = dates[-1].isoformat() if dates else "empty"
    report_body = e5_verdict.to_private_dict()
    report_body["evaluated_at_utc"] = datetime.now(UTC).isoformat()
    report_body["code_commit"] = commit
    report_bytes = _canonical_json_bytes(report_body)
    report_sha = hashlib.sha256(report_bytes).hexdigest()
    report_key = _put_report_revision(store, session.strategy_id, tag, report_bytes)
    return e5_verdict, report_key, report_sha
