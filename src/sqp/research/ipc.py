"""Narrow-channel binary framing and strict validation for isolated study workers (decision 0033).

Wire protocol over an AF_UNIX stream socket:
    +----------------------+------------------+---------------------------------+
    | payload_len (4B u32) | msg_type (1B u8) | payload (payload_len bytes)     |
    +----------------------+------------------+---------------------------------+

Security invariants:
- Unidirectional binary streaming: Arrow IPC bytes flow ONLY parent -> child
  (`MSG_RESP_TABLE`). Child -> parent frames are strictly bounded UTF-8 JSON.
- No NaN/Infinity, no duplicate JSON object keys, bounded nesting depth and
  node count (validated iteratively to avoid RecursionError), and strict exact
  built-in types (no str/int/float/dict/list subclasses).
- Study exceptions carry ONLY `(exc_module, exc_type)` validated against a
  strict allowlist of real built-in and framework exception classes. Free-text
  messages and custom exception names never cross from child to parent.
"""

from __future__ import annotations

import builtins
import io
import json
import math
import re
import socket
import struct
import urllib.error
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timezone
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from sqp.research.studies import BlindMetrics, Outcome

if TYPE_CHECKING:
    import polars as pl

HEADER_FMT = ">IB"
HEADER_SIZE = struct.calcsize(HEADER_FMT)

MSG_INIT = 0x01  # Parent -> Child (JSON)
MSG_REQ_TABLE = 0x02  # Child -> Parent (JSON)
MSG_RESP_TABLE = 0x03  # Parent -> Child (LZ4 Arrow IPC stream)
MSG_RESP_ERROR = 0x04  # Parent -> Child (JSON, fixed error code enum)
MSG_REQ_RESULT = 0x05  # Child -> Parent (JSON, Outcome or BlindMetrics)
MSG_REQ_STUDY_ERROR = 0x06  # Child -> Parent (JSON, allowlisted exception class only)
MSG_RESP_PROBE = 0x07  # Child -> Parent (JSON, preflight probe report)
MSG_REQ_RF = 0x08  # Child -> Parent (JSON, PIT risk-free series request)
MSG_RESP_RF = 0x09  # Parent -> Child (JSON, PIT risk-free series + SHA-256)

MAX_INIT_BYTES = 256 * 1024  # 256 KiB
MAX_TABLE_REQ_BYTES = 64 * 1024  # 64 KiB
MAX_TABLE_RESP_BYTES = 512 * 1024 * 1024  # 512 MiB
MAX_RF_REQ_BYTES = 512 * 1024  # 512 KiB (up to ~30,000 ISO dates)
MAX_RF_RESP_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_ERROR_BYTES = 4 * 1024  # 4 KiB
MAX_RESULT_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_PROBE_BYTES = 16 * 1024  # 16 KiB

MAX_JSON_DEPTH = 10
MAX_JSON_NODES = 50_000
MAX_COLUMNS = 128

ERROR_CODES = frozenset(
    {
        "ACCESS_REFUSED",
        "INTEGRITY_ERROR",
        "INVALID_ARGUMENT",
        "LIMIT_EXCEEDED",
        "NOT_AVAILABLE",
    }
)

_DATASET_RE = re.compile(
    r"^(?:[a-z0-9][a-z0-9-]{0,63}"
    r"|us-treasury/[a-z0-9][a-z0-9-]{0,63}"
    r"|kenneth-french/[a-z0-9][a-z0-9-]{0,63}(?:@\d{8})?"
    r"|fed-h15/[a-z0-9][a-z0-9-]{0,63}(?:@\d{8})?)$"
)
_COLUMN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_BUILTIN_EXCEPTIONS: dict[str, type[Exception]] = {
    name: obj
    for name, obj in vars(builtins).items()
    if isinstance(obj, type) and issubclass(obj, Exception) and obj.__module__ == "builtins"
}

ALLOWED_STUDY_EXCEPTION_KEYS: frozenset[tuple[str, str]] = frozenset(
    {
        *(("builtins", name) for name in _BUILTIN_EXCEPTIONS),
        ("sqp.data.pit", "AccessRefused"),
        ("sqp.data.pit", "IntegrityError"),
        ("urllib.error", "URLError"),
        ("urllib.error", "HTTPError"),
    }
)


def _allowed_exceptions() -> dict[tuple[str, str], type[Exception]]:
    from sqp.data.pit import AccessRefused, IntegrityError

    return {
        **{("builtins", name): cls for name, cls in _BUILTIN_EXCEPTIONS.items()},
        ("sqp.data.pit", "AccessRefused"): AccessRefused,
        ("sqp.data.pit", "IntegrityError"): IntegrityError,
        ("urllib.error", "URLError"): urllib.error.URLError,
        ("urllib.error", "HTTPError"): urllib.error.HTTPError,
    }


def _strict_utc(t: datetime, name: str) -> datetime:
    if type(t) is not datetime:
        raise TypeError(f"{name} 必须是内置 datetime，不能是子类")
    tz = t.tzinfo
    if tz is None:
        raise ValueError(f"{name} 必须带时区")
    is_std_tz = type(tz) is timezone or (type(tz) is ZoneInfo and tz.key == "UTC")
    if not is_std_tz:
        raise TypeError(
            f"{name} 的 tzinfo 必须是内置 timezone 或 ZoneInfo('UTC')，不能是自定义子类"
        )
    if t.utcoffset() is None:
        raise ValueError(f"{name} 必须带时区")
    return t.astimezone(UTC)


def _parse_iso_utc(raw: object) -> datetime | None:
    if type(raw) is not str or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None
    return dt.astimezone(UTC)


_PRIMITIVE_TYPES = (str, int, float, bool, type(None))


class ProtocolError(RuntimeError):
    """Malformed, oversized, or unexpected frame on the sandbox IPC channel."""


class StudyCustomError(Exception):
    """Placeholder for any non-allowlisted exception raised by isolated study code.

    Intentionally absent from `sqp.research.run.error_name`'s allowlist so logs and
    `failed.json` always emit the fixed redacted placeholder rather than a custom name.
    """


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"JSON 不允许非有限数值：{token}")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("JSON 对象存在重复键")
        out[key] = value
    return out


def validate_json_tree(
    value: Any,
    *,
    max_depth: int = MAX_JSON_DEPTH,
    max_nodes: int = MAX_JSON_NODES,
) -> None:
    """Iteratively verify strict built-in JSON types, finite floats, depth, and node count."""
    stack: list[tuple[Any, int]] = [(value, 0)]
    nodes = 0
    while stack:
        item, depth = stack.pop()
        nodes += 1
        if nodes > max_nodes:
            raise ValueError(f"JSON 节点数超过上限 {max_nodes}")
        if depth > max_depth:
            raise ValueError(f"JSON 嵌套深度超过上限 {max_depth}")
        kind = type(item)
        if kind is float:
            if not math.isfinite(item):
                raise ValueError("JSON 不允许 NaN 或 Infinity")
        elif kind in _PRIMITIVE_TYPES:
            continue
        elif kind is dict:
            for k, v in item.items():
                if type(k) is not str:
                    raise ValueError("JSON 对象的键必须是内置字符串")
                stack.append((v, depth + 1))
        elif kind is list:
            for elem in item:
                stack.append((elem, depth + 1))
        else:
            raise ValueError(f"只允许内置 JSON 类型，拒绝 {kind.__name__}")


def dumps_strict(
    obj: Any,
    *,
    max_bytes: int,
    max_depth: int = MAX_JSON_DEPTH,
    max_nodes: int = MAX_JSON_NODES,
) -> bytes:
    """Validate exact built-in types and encode as compact UTF-8 JSON within `max_bytes`."""
    validate_json_tree(obj, max_depth=max_depth, max_nodes=max_nodes)
    data = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(
        "utf-8"
    )
    if len(data) > max_bytes:
        raise ValueError(f"JSON 负载超过上限 {max_bytes} 字节")
    return data


def loads_strict(
    data: bytes,
    *,
    max_bytes: int,
    max_depth: int = MAX_JSON_DEPTH,
    max_nodes: int = MAX_JSON_NODES,
) -> Any:
    """Decode bounded UTF-8 JSON, rejecting NaN/Inf, duplicate keys, and depth/node bombs."""
    if len(data) > max_bytes:
        raise ProtocolError(f"JSON 负载超过上限 {max_bytes} 字节")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProtocolError("JSON 负载不是合法 UTF-8") from exc
    try:
        parsed = json.loads(
            text,
            parse_constant=_reject_non_finite,
            object_pairs_hook=_no_duplicate_keys,
        )
    except (json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise ProtocolError(f"JSON 解析被拒绝：{type(exc).__name__}") from exc
    try:
        validate_json_tree(parsed, max_depth=max_depth, max_nodes=max_nodes)
    except ValueError as exc:
        raise ProtocolError(str(exc)) from exc
    return parsed


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    if size == 0:
        return b""
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = sock.recv(min(65536, remaining))
        if not chunk:
            raise ProtocolError("IPC 连接提前关闭")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def send_frame(sock: socket.socket, msg_type: int, payload: bytes, *, max_bytes: int) -> None:
    if len(payload) > max_bytes:
        raise ProtocolError(f"发送帧超过上限 {max_bytes} 字节")
    header = struct.pack(HEADER_FMT, len(payload), msg_type)
    sock.sendall(header)
    if payload:
        sock.sendall(payload)


def recv_frame(
    sock: socket.socket,
    *,
    max_bytes_by_type: Mapping[int, int],
) -> tuple[int, bytes]:
    header = _recv_exact(sock, HEADER_SIZE)
    payload_len, msg_type = struct.unpack(HEADER_FMT, header)
    limit = max_bytes_by_type.get(msg_type)
    if limit is None:
        raise ProtocolError(f"不允许的 IPC 消息类型：0x{msg_type:02x}")
    if payload_len > limit:
        raise ProtocolError(f"IPC 消息 0x{msg_type:02x} 大小 {payload_len} 超过上限 {limit} 字节")
    payload = _recv_exact(sock, payload_len)
    return msg_type, payload


# --- Table request & Arrow IPC stream (parent -> child ONLY) ------------------


def encode_table_request(
    dataset: str,
    *,
    end: datetime,
    start: datetime | None = None,
    columns: list[str] | None = None,
) -> bytes:
    """Validate and encode a worker -> parent `PointInTime.table` call."""
    if type(dataset) is not str:
        raise ValueError("dataset 必须是内置字符串")
    end_utc = _strict_utc(end, "end")
    start_utc = None if start is None else _strict_utc(start, "start")
    if start_utc is not None and start_utc > end_utc:
        raise ValueError("start 不能晚于 end")
    cols_list: list[str] | None = None
    if columns is not None:
        if type(columns) not in (list, tuple):
            raise TypeError("columns 必须是字符串列表或 None")
        if len(columns) > MAX_COLUMNS:
            raise ValueError(f"columns 数量超过上限 {MAX_COLUMNS}")
        cols_list = []
        for col in columns:
            if type(col) is not str:
                raise TypeError("columns 中的每个列名必须是内置字符串")
            cols_list.append(col)
    doc = {
        "dataset": dataset,
        "end": end_utc.isoformat(),
        "start": None if start_utc is None else start_utc.isoformat(),
        "columns": cols_list,
    }
    return dumps_strict(doc, max_bytes=MAX_TABLE_REQ_BYTES, max_depth=3, max_nodes=256)


def decode_table_request(
    payload: bytes,
) -> tuple[str, datetime | None, datetime, list[str] | None]:
    """Strictly decode and validate a `MSG_REQ_TABLE` frame on the parent side."""
    raw = loads_strict(payload, max_bytes=MAX_TABLE_REQ_BYTES, max_depth=3, max_nodes=256)
    if type(raw) is not dict or set(raw) != {"dataset", "end", "start", "columns"}:
        raise ValueError("数据请求字段不合法")
    dataset = raw["dataset"]
    if type(dataset) is not str or not _DATASET_RE.match(dataset):
        raise ValueError("dataset 名称不合法（仅允许小写字母、数字和连字符，1～64 字符）")
    end_dt = _parse_iso_utc(raw["end"])
    if end_dt is None:
        raise ValueError("end 必须是带 UTC 时区的 ISO 时间字符串")
    start_raw = raw["start"]
    if start_raw is None:
        start_dt = None
    else:
        start_dt = _parse_iso_utc(start_raw)
        if start_dt is None:
            raise ValueError("start 必须是带 UTC 时区的 ISO 时间字符串或 null")
        if start_dt > end_dt:
            raise ValueError("start 不能晚于 end")
    cols_raw = raw["columns"]
    if cols_raw is None:
        columns = None
    else:
        if type(cols_raw) is not list or len(cols_raw) > MAX_COLUMNS:
            raise ValueError("columns 必须是合法列名列表")
        for col in cols_raw:
            if type(col) is not str or not _COLUMN_RE.match(col):
                raise ValueError("columns 包含不合法的列名")
        columns = cols_raw
    return dataset, start_dt, end_dt, columns


def encode_table_ipc(df: pl.DataFrame, *, max_bytes: int = MAX_TABLE_RESP_BYTES) -> bytes:
    """Serialize a Polars DataFrame as an LZ4-compressed Arrow IPC stream (parent -> child)."""
    buf = io.BytesIO()
    df.write_ipc_stream(buf, compression="lz4")
    data = buf.getvalue()
    if len(data) > max_bytes:
        raise ProtocolError(f"数据表序列大小 {len(data)} 超过上限 {max_bytes} 字节")
    return data


def decode_table_ipc(payload: bytes) -> pl.DataFrame:
    """Deserialize an Arrow IPC stream sent by the parent into a Polars DataFrame."""
    import polars as pl

    return pl.read_ipc_stream(io.BytesIO(payload))


# --- Risk-free request & response (parent computes via calendar.py, Model B §3) -


def encode_rf_request(
    return_dates: Sequence[date],
    *,
    frequency: str = "daily",
    segment_start: date | None = None,
) -> bytes:
    """Validate and encode a worker -> parent `PointInTime.risk_free_returns` call."""
    if not return_dates:
        raise ValueError("return_dates 不能为空")
    if type(frequency) is not str or frequency not in ("daily", "weekly", "monthly"):
        raise ValueError("frequency 必须是 daily/weekly/monthly")
    iso_dates: list[str] = []
    prev: date | None = None
    for idx, d in enumerate(return_dates):
        if type(d) is not date:
            raise TypeError(f"return_dates[{idx}] 必须是内置 datetime.date")
        if prev is not None and d <= prev:
            raise ValueError("return_dates 必须严格递增且无重复日期")
        iso_dates.append(d.isoformat())
        prev = d
    seg_iso: str | None = None
    if segment_start is not None:
        if type(segment_start) is not date:
            raise TypeError("segment_start 必须是内置 datetime.date 或 None")
        if segment_start > return_dates[0]:
            raise ValueError("segment_start 不能晚于 return_dates[0]")
        seg_iso = segment_start.isoformat()
    doc = {
        "return_dates": iso_dates,
        "frequency": frequency,
        "segment_start": seg_iso,
    }
    return dumps_strict(
        doc,
        max_bytes=MAX_RF_REQ_BYTES,
        max_depth=3,
        max_nodes=len(iso_dates) + 16,
    )


def decode_rf_request(payload: bytes) -> tuple[list[date], str, date | None]:
    """Strictly decode and validate a `MSG_REQ_RF` frame on the parent side."""
    raw = loads_strict(payload, max_bytes=MAX_RF_REQ_BYTES, max_depth=3, max_nodes=40_000)
    if type(raw) is not dict or set(raw) != {"return_dates", "frequency", "segment_start"}:
        raise ValueError("无风险利率请求字段不合法")
    freq = raw["frequency"]
    if type(freq) is not str or freq not in ("daily", "weekly", "monthly"):
        raise ValueError("frequency 必须是 daily/weekly/monthly")
    raw_dates = raw["return_dates"]
    if type(raw_dates) is not list or not raw_dates:
        raise ValueError("return_dates 必须是非空日期列表")
    dates: list[date] = []
    prev: date | None = None
    for idx, item in enumerate(raw_dates):
        if type(item) is not str or len(item) != 10:
            raise ValueError(f"return_dates[{idx}] 必须是 YYYY-MM-DD 字符串")
        d = date.fromisoformat(item)
        if prev is not None and d <= prev:
            raise ValueError("return_dates 必须严格递增且无重复日期")
        dates.append(d)
        prev = d
    seg_raw = raw["segment_start"]
    seg_start: date | None = None
    if seg_raw is not None:
        if type(seg_raw) is not str or len(seg_raw) != 10:
            raise ValueError("segment_start 必须是 YYYY-MM-DD 字符串或 null")
        seg_start = date.fromisoformat(seg_raw)
        if seg_start > dates[0]:
            raise ValueError("segment_start 不能晚于 return_dates[0]")
    return dates, freq, seg_start


def encode_rf_response(rf_doc: Mapping[str, object]) -> bytes:
    """Encode parent `PointInTime.risk_free_returns` output for the worker."""
    returns_raw = rf_doc["returns"]
    if not isinstance(returns_raw, list):
        raise ValueError("rf returns 必须是列表")
    doc = {
        "series_id": str(rf_doc["series_id"]),
        "returns": [float(x) for x in returns_raw],
        "risk_free_sha256": str(rf_doc["risk_free_sha256"]),
        "rf_inputs_sha256": str(rf_doc["rf_inputs_sha256"]),
    }
    return dumps_strict(
        doc,
        max_bytes=MAX_RF_RESP_BYTES,
        max_depth=3,
        max_nodes=len(returns_raw) + 16,
    )


def decode_rf_response(payload: bytes, return_dates: Sequence[date]) -> dict[str, Any]:
    """Decode `MSG_RESP_RF` on the worker side and rebuild `returns_by_date`."""
    raw = loads_strict(payload, max_bytes=MAX_RF_RESP_BYTES, max_depth=3, max_nodes=40_000)
    if type(raw) is not dict or set(raw) != {
        "series_id",
        "returns",
        "risk_free_sha256",
        "rf_inputs_sha256",
    }:
        raise ProtocolError("无风险利率响应字段不合法")
    returns = raw["returns"]
    if type(returns) is not list or len(returns) != len(return_dates):
        raise ProtocolError("无风险利率响应长度与请求日期不一致")
    if (
        type(raw["series_id"]) is not str
        or type(raw["risk_free_sha256"]) is not str
        or not _SHA256_RE.match(raw["risk_free_sha256"])
        or type(raw["rf_inputs_sha256"]) is not str
        or not _SHA256_RE.match(raw["rf_inputs_sha256"])
    ):
        raise ProtocolError("无风险利率响应元数据非法")
    vals = [float(x) for x in returns]
    return {
        "series_id": raw["series_id"],
        "returns": vals,
        "returns_by_date": dict(zip(return_dates, vals, strict=True)),
        "risk_free_sha256": raw["risk_free_sha256"],
        "rf_inputs_sha256": raw["rf_inputs_sha256"],
    }


# --- Result serialization & reconstruction (child -> parent, JSON only) -------


def encode_result(raw_result: object, *, max_bytes: int = MAX_RESULT_BYTES) -> bytes:
    """Strictly validate and encode `Outcome` or `BlindMetrics` on the worker side."""
    kind = type(raw_result)
    if kind is Outcome:
        assert isinstance(raw_result, Outcome)
        if type(raw_result.metrics) is not dict or type(raw_result.sections) is not dict:
            raise TypeError("研究代码必须返回 Outcome(metrics=dict, sections=dict)")
        if raw_result.verdict is not None and type(raw_result.verdict) is not str:
            raise ValueError("判定只能是内置字符串")
        if raw_result.adjudication is not None and type(raw_result.adjudication) is not dict:
            raise TypeError("Outcome.adjudication 必须是内置字典或 None")
        body: dict[str, Any] = {
            "metrics": raw_result.metrics,
            "sections": raw_result.sections,
            "verdict": raw_result.verdict,
        }
        if raw_result.adjudication is not None:
            body["adjudication"] = raw_result.adjudication
        doc: dict[str, Any] = {
            "kind": "outcome",
            "payload": body,
        }
        return dumps_strict(doc, max_bytes=max_bytes)
    if kind is BlindMetrics:
        assert isinstance(raw_result, BlindMetrics)
        if type(raw_result.values) is not dict or type(raw_result.quality) is not dict:
            raise TypeError("盲复现研究必须返回内置 BlindMetrics(values=dict, quality=dict)")
        doc = {
            "kind": "blind_metrics",
            "payload": {
                "values": raw_result.values,
                "quality": raw_result.quality,
            },
        }
        return dumps_strict(doc, max_bytes=max_bytes)
    raise TypeError("研究代码必须返回内置 Outcome 或 BlindMetrics")


def decode_result(payload: bytes, *, max_bytes: int = MAX_RESULT_BYTES) -> Outcome | BlindMetrics:
    """Reconstruct a validated `Outcome` or `BlindMetrics` on the parent side."""
    raw = loads_strict(payload, max_bytes=max_bytes)
    if type(raw) is not dict or set(raw) != {"kind", "payload"}:
        raise ProtocolError("结果帧结构不合法")
    kind = raw["kind"]
    body = raw["payload"]
    if type(body) is not dict:
        raise ProtocolError("结果帧 payload 必须是对象")
    if kind == "outcome":
        keys = set(body)
        if not (
            {"metrics", "sections", "verdict"}
            <= keys
            <= {"metrics", "sections", "verdict", "adjudication"}
        ):
            raise ProtocolError("Outcome 字段集不合法")
        metrics = body["metrics"]
        sections = body["sections"]
        verdict = body["verdict"]
        adjudication = body.get("adjudication")
        if type(metrics) is not dict or type(sections) is not dict:
            raise ProtocolError("Outcome 的 metrics 与 sections 必须是对象")
        if verdict is not None and type(verdict) is not str:
            raise ProtocolError("Outcome 的 verdict 必须是字符串或 null")
        if adjudication is not None and type(adjudication) is not dict:
            raise ProtocolError("Outcome 的 adjudication 必须是对象或 null")
        return Outcome(
            metrics=metrics, sections=sections, verdict=verdict, adjudication=adjudication
        )
    if kind == "blind_metrics":
        if set(body) != {"values", "quality"}:
            raise ProtocolError("BlindMetrics 字段集不合法")
        values = body["values"]
        quality = body["quality"]
        if type(values) is not dict or type(quality) is not dict:
            raise ProtocolError("BlindMetrics 的 values 与 quality 必须是对象")
        return BlindMetrics(values=values, quality=quality)
    raise ProtocolError(f"不支持的结果类型：{kind!r}")


# --- Error classification & sanitization (never leaks custom names or text) ---


def classify_exception(exc: BaseException) -> tuple[str, str]:
    """Return `(module, name)` ONLY if `type(exc)` is an exact allowlisted class."""
    cls = type(exc)
    key = (cls.__module__, cls.__name__)
    if key not in ALLOWED_STUDY_EXCEPTION_KEYS:
        return ("study_custom", "StudyCustomError")
    if key[0] == "builtins":
        return (
            key if _BUILTIN_EXCEPTIONS.get(key[1]) is cls else ("study_custom", "StudyCustomError")
        )
    if _allowed_exceptions().get(key) is cls:
        return key
    return ("study_custom", "StudyCustomError")


def encode_study_error(exc: BaseException) -> bytes:
    exc_module, exc_type = classify_exception(exc)
    return dumps_strict(
        {"exc_module": exc_module, "exc_type": exc_type},
        max_bytes=MAX_ERROR_BYTES,
        max_depth=2,
        max_nodes=16,
    )


def decode_study_error(payload: bytes) -> tuple[str, str]:
    raw = loads_strict(payload, max_bytes=MAX_ERROR_BYTES, max_depth=2, max_nodes=16)
    if type(raw) is not dict or set(raw) != {"exc_module", "exc_type"}:
        raise ProtocolError("研究异常帧结构不合法")
    exc_module = raw["exc_module"]
    exc_type = raw["exc_type"]
    if type(exc_module) is not str or type(exc_type) is not str:
        raise ProtocolError("研究异常帧字段类型不合法")
    return exc_module, exc_type


def reconstruct_exception(
    exc_module: str,
    exc_type: str,
    *,
    last_pit_error: Exception | None = None,
) -> Exception:
    """Map a child's `(exc_module, exc_type)` through the parent's strict allowlist.

    If the error matches an `AccessRefused` or `IntegrityError` already raised by the
    parent's real `PointInTime` during this trial, re-raise that trusted parent exception.
    Otherwise construct a fresh allowlisted exception with a fixed message (never any
    child-supplied string), or `StudyCustomError` for anything outside the allowlist.
    """
    from sqp.data.pit import AccessRefused, IntegrityError

    key = (exc_module, exc_type)
    if key == ("sqp.data.pit", "AccessRefused") and isinstance(last_pit_error, AccessRefused):
        return last_pit_error
    if key == ("sqp.data.pit", "IntegrityError") and isinstance(last_pit_error, IntegrityError):
        return last_pit_error
    cls = _allowed_exceptions().get(key)
    if cls is None:
        return StudyCustomError("研究代码自己定义的错误类型（名字不打印）")
    if cls is urllib.error.HTTPError:
        return urllib.error.HTTPError("", 0, "研究代码执行时抛出异常", {}, None)  # type: ignore[arg-type]
    if cls is urllib.error.URLError:
        return urllib.error.URLError("研究代码执行时抛出异常")
    if cls is UnicodeDecodeError:
        return UnicodeDecodeError("utf-8", b"", 0, 0, "研究代码执行时抛出异常")
    if cls is UnicodeEncodeError:
        return UnicodeEncodeError("utf-8", "", 0, 0, "研究代码执行时抛出异常")
    if cls is UnicodeTranslateError:
        return UnicodeTranslateError("", 0, 0, "研究代码执行时抛出异常")
    try:
        return cls("研究代码执行时抛出异常")
    except TypeError:
        return StudyCustomError("研究代码自己定义的错误类型（名字不打印）")


def encode_resp_error(code: str) -> bytes:
    if code not in ERROR_CODES:
        raise ValueError(f"未知的响应错误码：{code!r}")
    return dumps_strict({"code": code}, max_bytes=MAX_ERROR_BYTES, max_depth=2, max_nodes=8)


def decode_resp_error(payload: bytes) -> str:
    raw = loads_strict(payload, max_bytes=MAX_ERROR_BYTES, max_depth=2, max_nodes=8)
    if type(raw) is not dict or set(raw) != {"code"}:
        raise ProtocolError("响应错误帧结构不合法")
    code = raw["code"]
    if type(code) is not str or code not in ERROR_CODES:
        raise ProtocolError(f"不支持的响应错误码：{code!r}")
    return code
