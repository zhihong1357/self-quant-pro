"""Append-only sync, parsing, and Parquet table builders for zero-cost U2 base sources.

Covers the three sources registered in decisions 0034 and 0055:
- U.S. Department of the Treasury daily yield curves (`registry/sources/us-treasury.toml`,
  Public Domain, 1990+): used for cash/risk-free benchmarks, rate-curve slope, and macro regimes.
- Kenneth R. French Data Library (`registry/sources/kenneth-french.toml`, 1926+ CRSP,
  inferred research use, private bucket only): used strictly for equity-only long-history
  stress testing and mechanism falsification (never mixed with live/real ETF results).
- Federal Reserve Board DDP H.15 (`registry/sources/fed-h15.toml`, Public Domain, 1962+):
  daily constant-maturity Treasury yields back to 1962-01-02 for stagflation & rising-rate
  bond stress testing (approximate T+1 business-day lag in history; `fetched_at` in forward).

Storage layout (strictly create-only, never overwrites existing objects):
- Raw archives:
  - `raw/us-treasury/<dataset>/<YYYY>.csv` (completed past years)
  - `raw/us-treasury/<dataset>/<YYYY>_asof_<YYYYMMDD>.csv` (current year snapshots)
  - `raw/kenneth-french/<dataset>/<YYYYMMDD>_<zip_filename>` (dated full-history snapshots)
  - `raw/fed-h15/<dataset>/<YYYYMMDD>_<csv_filename>` (dated full-history snapshots)
- Manifests:
  - `manifests/us-treasury/<timestamp>.jsonl`
  - `manifests/kenneth-french/<timestamp>.jsonl`
  - `manifests/fed-h15/<timestamp>.jsonl`
- Research Parquet tables (tidy long format: `date`, `series`, `value`, `knowable_time`):
  - `datasets/us-treasury/<dataset>/v1/<YYYY>.rNN.{parquet,sha256.json,inputs.json}`
  - `datasets/kenneth-french/<dataset>/v1/snapshot_<YYYYMMDD>.rNN.{parquet,sha256.json,inputs.json}`
  - `datasets/fed-h15/<dataset>/v1/snapshot_<YYYYMMDD>.rNN.{parquet,sha256.json,inputs.json}`
"""

from __future__ import annotations

import calendar
import csv
import hashlib
import http.client
import io
import json
import math
import re
import statistics
import time
import tomllib
import urllib.error
import urllib.request
import zipfile
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import polars as pl

from sqp.data import build, vision
from sqp.storage import ObjectExists, Store

TREASURY_SOURCE = "registry/sources/us-treasury.toml"
FRENCH_SOURCE = "registry/sources/kenneth-french.toml"
FED_H15_SOURCE = "registry/sources/fed-h15.toml"

TREASURY_RAW_PREFIX = "raw/us-treasury/"
TREASURY_MANIFEST_PREFIX = "manifests/us-treasury/"
TREASURY_DATASET_PREFIX = "datasets/us-treasury/"

FRENCH_RAW_PREFIX = "raw/kenneth-french/"
FRENCH_MANIFEST_PREFIX = "manifests/kenneth-french/"
FRENCH_DATASET_PREFIX = "datasets/kenneth-french/"

FED_H15_RAW_PREFIX = "raw/fed-h15/"
FED_H15_MANIFEST_PREFIX = "manifests/fed-h15/"
FED_H15_DATASET_PREFIX = "datasets/fed-h15/"

FED_H15_USER_AGENT = "self-quant-pro/1.0 (+https://github.com/zhihong1357/self-quant-pro)"
FED_H15_OVERLAP_MAX_MEDIAN_BPS = 0.5
FED_H15_OVERLAP_MAX_ABS_BPS = 5.0
FED_H15_SERIES_MAP: dict[str, str] = {
    "RIFLGFCM01_N.B": "1 Mo",
    "RIFLGFCM03_N.B": "3 Mo",
    "RIFLGFCM06_N.B": "6 Mo",
    "RIFLGFCY01_N.B": "1 Yr",
    "RIFLGFCY02_N.B": "2 Yr",
    "RIFLGFCY03_N.B": "3 Yr",
    "RIFLGFCY05_N.B": "5 Yr",
    "RIFLGFCY07_N.B": "7 Yr",
    "RIFLGFCY10_N.B": "10 Yr",
    "RIFLGFCY20_N.B": "20 Yr",
    "RIFLGFCY30_N.B": "30 Yr",
}

VERSION = "v1"
MAX_UNZIPPED_BYTES = 50_000_000  # 50 MB guard against malformed or hostile ZIPs
U2_FORWARD_START = date(2026, 12, 1)  # Decision 0034 forward clock start date

TREASURY_START_YEARS: dict[str, int] = {
    "ust-par-yield-curve": 1990,
    "ust-bill-rates": 2002,
    "ust-real-yield-curve": 2003,
}

_DATE_8 = re.compile(r"^\d{8}$")
_TREASURY_KEY = re.compile(
    r"^raw/us-treasury/(?P<dataset>[^/]+)/(?P<year>\d{4})(?:_asof_(?P<asof>\d{8}))?\.csv$"
)
_FRENCH_KEY = re.compile(r"^raw/kenneth-french/(?P<dataset>[^/]+)/(?P<asof>\d{8})_[^/]+\.zip$")
_FED_H15_KEY = re.compile(r"^raw/fed-h15/(?P<dataset>[^/]+)/(?P<asof>\d{8})_[^/]+\.csv$")
_PART_KEY = re.compile(r"/(?P<bucket>[^/]+)\.r(?P<part>\d{2,})\.(?P<ext>parquet|inputs\.json)$")
_FRENCH_MISSING = frozenset({"-99.99", "-999", "-999.0", "-999.00", "-999.99", "-99.9"})

Fetch = Callable[[str], bytes]


def fed_http_get(url: str, *, attempts: int = 4, timeout: float = 60) -> bytes:
    """HTTP GET with explicit User-Agent (federalreserve.gov rejects default Python-urllib)."""
    for attempt in range(attempts):
        req = urllib.request.Request(url, headers={"User-Agent": FED_H15_USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            retry = exc.code == 429 or exc.code >= 500
            if not retry or attempt == attempts - 1:
                raise
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError):
            if attempt == attempts - 1:
                raise
        time.sleep(2**attempt)
    raise AssertionError("unreachable")


@dataclass(frozen=True)
class TreasuryDataset:
    id: str
    url_template: str
    start_year: int


@dataclass(frozen=True)
class FrenchDataset:
    id: str
    file: str
    url: str


@dataclass(frozen=True)
class FedH15Dataset:
    id: str
    file: str
    url: str


@dataclass
class SyncReport:
    source: str
    written: list[str] = field(default_factory=list)
    skipped_existing: int = 0
    skipped_unchanged: int = 0
    failed: list[str] = field(default_factory=list)
    capped: list[str] = field(default_factory=list)
    bytes_written: int = 0
    manifest: str | None = None


@dataclass
class BuildReport:
    source: str
    parts: int = 0
    rows: int = 0
    bytes_written: int = 0
    capped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def load_treasury_datasets(repo_root: Path) -> tuple[TreasuryDataset, ...]:
    with (repo_root / TREASURY_SOURCE).open("rb") as f:
        doc = tomllib.load(f)
    out: list[TreasuryDataset] = []
    for ds in doc["datasets"]:
        ds_id = str(ds["id"])
        out.append(
            TreasuryDataset(
                id=ds_id,
                url_template=str(ds["url_template"]),
                start_year=TREASURY_START_YEARS.get(ds_id, 1990),
            )
        )
    return tuple(out)


def load_french_datasets(repo_root: Path) -> tuple[FrenchDataset, ...]:
    with (repo_root / FRENCH_SOURCE).open("rb") as f:
        doc = tomllib.load(f)
    base = str(doc["ftp_base"]).rstrip("/") + "/"
    return tuple(
        FrenchDataset(id=str(ds["id"]), file=str(ds["file"]), url=base + str(ds["file"]))
        for ds in doc["datasets"]
    )


def load_fed_h15_datasets(repo_root: Path) -> tuple[FedH15Dataset, ...]:
    with (repo_root / FED_H15_SOURCE).open("rb") as f:
        doc = tomllib.load(f)
    return tuple(
        FedH15Dataset(id=str(ds["id"]), file=str(ds["file"]), url=str(ds["url"]))
        for ds in doc["datasets"]
    )


def _latest_manifest_hashes(store: Store, manifest_prefix: str) -> dict[str, str]:
    """Return latest recorded SHA-256 keyed by `(dataset, bucket_tag)` from manifests."""
    latest: dict[str, str] = {}
    for key in sorted(store.keys(manifest_prefix)):
        for line in store.get(key).decode("utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            tag = rec.get("tag")
            sha = rec.get("sha256")
            if isinstance(tag, str) and isinstance(sha, str):
                latest[tag] = sha
    return latest


def _manifest_fetched_at(
    store: Store, manifest_prefix: str
) -> tuple[dict[str, datetime], list[str]]:
    """Return `(fetched_by_key, errors)` from manifests; never silently skip corrupt lines."""
    out: dict[str, datetime] = {}
    errors: list[str] = []
    for key in sorted(store.keys(manifest_prefix)):
        try:
            text = store.get(key).decode("utf-8")
        except Exception as exc:
            errors.append(f"清单读取失败 {key}: {type(exc).__name__}: {exc}"[:200])
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                errors.append(f"清单格式错误 {key}#L{lineno}: {exc.msg}"[:200])
                continue
            if not isinstance(rec, dict):
                errors.append(f"清单记录非对象 {key}#L{lineno}")
                continue
            raw_key = rec.get("key")
            fetched_raw = rec.get("fetched_at")
            if not isinstance(raw_key, str) or not raw_key or not isinstance(fetched_raw, str):
                errors.append(f"清单缺少 key 或 fetched_at：{key}#L{lineno}")
                continue
            try:
                dt = datetime.fromisoformat(fetched_raw.replace("Z", "+00:00")).astimezone(UTC)
            except ValueError:
                errors.append(f"清单 fetched_at 无法解析：{key}#L{lineno} ({fetched_raw!r})"[:200])
                continue
            prev = out.get(raw_key)
            if prev is None or dt < prev:
                out[raw_key] = dt
    return out, errors


def _write_manifest(store: Store, prefix: str, records: list[dict], now: datetime) -> str | None:
    if not records:
        return None
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    payload = ("\n".join(json.dumps(r, sort_keys=True) for r in records) + "\n").encode("utf-8")
    for seq in range(100):
        suffix = "" if seq == 0 else f"-{seq:02d}"
        key = f"{prefix}{stamp}{suffix}.jsonl"
        try:
            store.put(key, payload, content_type="application/x-ndjson")
            return key
        except ObjectExists:
            continue
    raise RuntimeError(f"无法写入清单：{prefix}{stamp}")


def sync_us_treasury(
    repo_root: Path,
    store: Store,
    *,
    fetch: Fetch = vision.http_get,
    now: datetime | None = None,
    start_year: int | None = None,
    end_year: int | None = None,
    room: int = 10**12,
    dry_run: bool = False,
) -> SyncReport:
    """Mirror U.S. Treasury yearly CSVs into append-only storage after pre-put validation."""
    ts = (now or datetime.now(UTC)).astimezone(UTC)
    cur_year = ts.year
    asof = ts.strftime("%Y%m%d")
    report = SyncReport(source="us-treasury")

    existing_keys = set(store.keys(TREASURY_RAW_PREFIX))
    latest_sha = _latest_manifest_hashes(store, TREASURY_MANIFEST_PREFIX)
    manifest_records: list[dict] = []
    remaining = max(0, room)

    for ds in load_treasury_datasets(repo_root):
        lo = max(ds.start_year, start_year) if start_year is not None else ds.start_year
        hi = min(cur_year, end_year) if end_year is not None else cur_year
        for year in range(lo, hi + 1):
            is_past = year < cur_year
            if is_past:
                key = f"{TREASURY_RAW_PREFIX}{ds.id}/{year}.csv"
                if key in existing_keys:
                    report.skipped_existing += 1
                    continue
            else:
                key = f"{TREASURY_RAW_PREFIX}{ds.id}/{year}_asof_{asof}.csv"
                if key in existing_keys:
                    report.skipped_existing += 1
                    continue

            url = ds.url_template.format(year=year)
            if dry_run:
                report.written.append(key)
                continue

            try:
                raw = fetch(url)
            except Exception as exc:
                report.failed.append(f"{ds.id}/{year}: {type(exc).__name__}: {exc}"[:200])
                continue

            if not raw.strip():
                report.failed.append(f"{ds.id}/{year}: 空响应")
                continue

            # Validate payload BEFORE writing to append-only storage so HTTP 200 HTML error
            # pages or truncated responses can never become permanent poison pills.
            try:
                parsed = parse_treasury_csv(raw)
            except Exception as exc:
                report.failed.append(
                    f"{ds.id}/{year}: 内容校验失败: {type(exc).__name__}: {exc}"[:200]
                )
                continue
            if parsed.height < 1:
                report.failed.append(f"{ds.id}/{year}: 内容校验失败: CSV 无有效数据行")
                continue

            sha = hashlib.sha256(raw).hexdigest()
            tag = f"{ds.id}/{year}"
            if not is_past and latest_sha.get(tag) == sha:
                report.skipped_unchanged += 1
                continue

            if len(raw) > remaining:
                report.capped.append(key)
                continue

            try:
                store.put(key, raw, content_type="text/csv")
            except ObjectExists:
                report.skipped_existing += 1
                continue

            remaining -= len(raw)
            report.bytes_written += len(raw)
            report.written.append(key)
            latest_sha[tag] = sha
            manifest_records.append(
                {
                    "key": key,
                    "dataset": ds.id,
                    "year": year,
                    "tag": tag,
                    "bytes": len(raw),
                    "sha256": sha,
                    "url": url,
                    "fetched_at": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
            )

    if not dry_run and manifest_records:
        report.manifest = _write_manifest(store, TREASURY_MANIFEST_PREFIX, manifest_records, ts)
    return report


def sync_kenneth_french(
    repo_root: Path,
    store: Store,
    *,
    fetch: Fetch = vision.http_get,
    now: datetime | None = None,
    room: int = 10**12,
    dry_run: bool = False,
) -> SyncReport:
    """Mirror dated Kenneth French ZIP snapshots into append-only storage (validated & deduped)."""
    ts = (now or datetime.now(UTC)).astimezone(UTC)
    asof = ts.strftime("%Y%m%d")
    report = SyncReport(source="kenneth-french")

    existing_keys = set(store.keys(FRENCH_RAW_PREFIX))
    latest_sha = _latest_manifest_hashes(store, FRENCH_MANIFEST_PREFIX)
    manifest_records: list[dict] = []
    remaining = max(0, room)

    for ds in load_french_datasets(repo_root):
        key = f"{FRENCH_RAW_PREFIX}{ds.id}/{asof}_{ds.file}"
        if key in existing_keys:
            report.skipped_existing += 1
            continue
        if dry_run:
            report.written.append(key)
            continue

        try:
            raw = fetch(ds.url)
        except Exception as exc:
            report.failed.append(f"{ds.id}: {type(exc).__name__}: {exc}"[:200])
            continue

        if not raw or not zipfile.is_zipfile(io.BytesIO(raw)):
            report.failed.append(f"{ds.id}: 内容校验失败: 响应不是有效 ZIP 文件")
            continue

        try:
            parsed = parse_french_zip(raw)
        except Exception as exc:
            report.failed.append(f"{ds.id}: 内容校验失败: {type(exc).__name__}: {exc}"[:200])
            continue
        if parsed.height < 1:
            report.failed.append(f"{ds.id}: 内容校验失败: ZIP 无有效数据行")
            continue

        sha = hashlib.sha256(raw).hexdigest()
        if latest_sha.get(ds.id) == sha:
            report.skipped_unchanged += 1
            continue

        if len(raw) > remaining:
            report.capped.append(key)
            continue

        try:
            store.put(key, raw, content_type="application/zip")
        except ObjectExists:
            report.skipped_existing += 1
            continue

        remaining -= len(raw)
        report.bytes_written += len(raw)
        report.written.append(key)
        latest_sha[ds.id] = sha
        manifest_records.append(
            {
                "key": key,
                "dataset": ds.id,
                "tag": ds.id,
                "bytes": len(raw),
                "sha256": sha,
                "url": ds.url,
                "fetched_at": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        )

    if not dry_run and manifest_records:
        report.manifest = _write_manifest(store, FRENCH_MANIFEST_PREFIX, manifest_records, ts)
    return report


# --- Deterministic CSV / ZIP parsers ---


def _parse_treasury_date(raw: str) -> date:
    s = raw.strip()
    if "/" in s:
        mm, dd, yyyy = s.split("/")
        return date(int(yyyy), int(mm), int(dd))
    return date.fromisoformat(s)


def _treasury_knowable(
    d: date,
    *,
    seen_at: datetime | None = None,
    require_forward_seen: bool = False,
) -> datetime:
    """Conservative release time: next UTC midnight (00:00Z = 19:00 EST / 20:00 EDT).

    Gives at least a 1-hour buffer beyond the 15:30-18:00 ET publication window in both
    winter (EST) and summer (EDT). For forward observations (`d >= U2_FORWARD_START`),
    takes `max(rule_time, seen_at)`; when `require_forward_seen=True` and `seen_at is None`,
    fails closed with `ValueError` instead of falling back to rule time.
    """
    rule_time = datetime(d.year, d.month, d.day, tzinfo=UTC) + timedelta(days=1)
    if d >= U2_FORWARD_START:
        if seen_at is None:
            if require_forward_seen:
                raise ValueError(
                    f"前向日期 {d.isoformat()} 缺少清单抓取时间 fetched_at（拒绝退回规则时间）"
                )
            return rule_time
        return max(rule_time, seen_at.astimezone(UTC))
    return rule_time


def _french_knowable(
    d: date,
    *,
    seen_at: datetime | None = None,
    require_forward_seen: bool = False,
) -> datetime:
    """Conservative monthly-lagged release time: end of the following calendar month.

    For forward observations (`d >= U2_FORWARD_START`), takes `max(rule_time, seen_at)`;
    when `require_forward_seen=True` and `seen_at is None`, fails closed with `ValueError`.
    """
    if d.month == 12:
        ny, nm = d.year + 1, 1
    else:
        ny, nm = d.year, d.month + 1
    last_day = calendar.monthrange(ny, nm)[1]
    rule_time = datetime(ny, nm, last_day, 23, 59, 59, tzinfo=UTC)
    if d >= U2_FORWARD_START:
        if seen_at is None:
            if require_forward_seen:
                raise ValueError(
                    f"前向日期 {d.isoformat()} 缺少清单抓取时间 fetched_at（拒绝退回规则时间）"
                )
            return rule_time
        return max(rule_time, seen_at.astimezone(UTC))
    return rule_time


def _empty_tidy_frame() -> pl.DataFrame:
    return pl.DataFrame(
        schema={
            "date": pl.Date,
            "series": pl.String,
            "value": pl.Float64,
            "knowable_time": pl.Datetime("us", "UTC"),
        }
    )


def _dedup_or_raise(df: pl.DataFrame, *, label: str) -> pl.DataFrame:
    """Deduplicate exact `(date, series, value)` rows; raise if `(date, series)` conflicts."""
    deduped = df.unique(subset=["date", "series", "value"], keep="first")
    conflicts = (
        deduped.group_by(["date", "series"]).agg(pl.len().alias("n")).filter(pl.col("n") > 1)
    )
    if conflicts.height > 0:
        sample = conflicts.sort("date", "series").row(0, named=True)
        raise ValueError(f"{label}存在同日同序列冲突值：{sample['date']} / {sample['series']}")
    return deduped.sort("date", "series")


def _val_key(decimal_value: float) -> float:
    return round(decimal_value, 12)


def parse_treasury_csv(
    raw: bytes,
    *,
    fetched_at: datetime | None = None,
    first_seen: dict[tuple[date, str, float], datetime] | None = None,
    require_forward_seen: bool = False,
) -> pl.DataFrame:
    """Parse a U.S. Treasury daily interest-rate CSV into a tidy long Polars DataFrame.

    Yields are converted from percentage points (e.g. `4.25`) to decimal (`0.0425`).
    Handles changing historical maturity columns seamlessly in tidy `(date, series, value)` form.
    Raises `ValueError` on missing Date header, conflicting duplicate `(date, series)` values,
    or missing forward `fetched_at` when `require_forward_seen=True`.
    """
    text = raw.decode("utf-8-sig")
    reader = csv.reader(io.StringIO(text))
    header: list[str] | None = None
    for row in reader:
        if any(cell.strip() for cell in row):
            header = [re.sub(r"\s+", " ", c.strip()) for c in row]
            break
    if not header or header[0].lower() != "date":
        raise ValueError("财政部 CSV 缺少 Date 表头")

    series_cols = header[1:]
    dates: list[date] = []
    series: list[str] = []
    values: list[float] = []
    knowables: list[datetime] = []

    for row in reader:
        if not row or not row[0].strip():
            continue
        d = _parse_treasury_date(row[0])
        for col_name, cell in zip(series_cols, row[1:], strict=False):
            if not col_name:
                continue
            token = cell.strip()
            if not token or token.upper() in {"N/A", "NA", "ND", "-"}:
                continue
            val = float(token)
            if not math.isfinite(val):
                continue
            dec = val / 100.0
            seen = first_seen.get((d, col_name, _val_key(dec))) if first_seen else None
            if seen is None:
                seen = fetched_at
            dates.append(d)
            series.append(col_name)
            values.append(dec)
            knowables.append(
                _treasury_knowable(d, seen_at=seen, require_forward_seen=require_forward_seen)
            )

    if not dates:
        return _empty_tidy_frame()

    frame = pl.DataFrame(
        {
            "date": dates,
            "series": series,
            "value": values,
            "knowable_time": pl.Series(knowables).cast(pl.Datetime("us", "UTC")),
        }
    )
    return _dedup_or_raise(frame, label="财政部 CSV ")


def parse_french_zip(
    raw: bytes,
    *,
    fetched_at: datetime | None = None,
    require_forward_seen: bool = False,
) -> pl.DataFrame:
    """Parse the primary daily return table from a Kenneth French ZIP archive.

    Extracts the first consecutive block of `YYYYMMDD` daily rows (for multi-table files
    such as 49 Industries, this is the primary Value-Weighted Daily Returns table),
    maps missing sentinels (`-99.99`, `-999`, etc.) to null/omitted, and divides
    percentage returns by 100 into decimal returns. Raises `ValueError` on conflicting
    duplicate `(date, series)` values or missing forward `fetched_at` when required.
    """
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        csv_infos = [i for i in zf.infolist() if i.filename.lower().endswith(".csv")]
        if not csv_infos:
            raise ValueError("Kenneth French ZIP 中未找到 CSV 文件")
        info = csv_infos[0]
        if info.file_size > MAX_UNZIPPED_BYTES:
            raise ValueError(f"ZIP 解压体积超限：{info.file_size} > {MAX_UNZIPPED_BYTES}")
        content = zf.read(info)
        if len(content) > MAX_UNZIPPED_BYTES:
            raise ValueError("ZIP 解压后字节数超限")

    lines = content.decode("latin-1").splitlines()
    first_data_idx: int | None = None
    for idx, line in enumerate(lines):
        first_cell = line.split(",", 1)[0].strip()
        if _DATE_8.match(first_cell):
            first_data_idx = idx
            break
    if first_data_idx is None or first_data_idx == 0:
        raise ValueError("Kenneth French CSV 中未找到 YYYYMMDD 日频数据段或表头")

    # Find the nearest non-empty comma-separated header line above the first data row.
    header_cols: list[str] | None = None
    for back in range(first_data_idx - 1, -1, -1):
        cand = lines[back].strip()
        if cand and "," in cand:
            header_cols = [re.sub(r"\s+", " ", c.strip()) for c in lines[back].split(",")[1:]]
            break
    if not header_cols or not any(header_cols):
        raise ValueError("Kenneth French CSV 表头解析失败")

    dates: list[date] = []
    series: list[str] = []
    values: list[float] = []
    knowables: list[datetime] = []

    for line in lines[first_data_idx:]:
        parts = [p.strip() for p in line.split(",")]
        if not parts or not _DATE_8.match(parts[0]):
            break  # End of primary daily block (e.g. blank line before equal-weighted table)
        token_d = parts[0]
        d = date(int(token_d[:4]), int(token_d[4:6]), int(token_d[6:8]))
        kt = _french_knowable(d, seen_at=fetched_at, require_forward_seen=require_forward_seen)
        for col_name, cell in zip(header_cols, parts[1:], strict=False):
            if not col_name or not cell or cell in _FRENCH_MISSING:
                continue
            val = float(cell)
            if not math.isfinite(val) or abs(val + 99.99) < 1e-6 or abs(val + 999.0) < 1e-6:
                continue
            dates.append(d)
            series.append(col_name)
            values.append(val / 100.0)
            knowables.append(kt)

    if not dates:
        return _empty_tidy_frame()

    frame = pl.DataFrame(
        {
            "date": dates,
            "series": series,
            "value": values,
            "knowable_time": pl.Series(knowables).cast(pl.Datetime("us", "UTC")),
        }
    )
    return _dedup_or_raise(frame, label="Kenneth French CSV ")


# --- Append-only Parquet part builders ---


def _treasury_order(key: str) -> tuple[str, str]:
    """Order key placing final `{year}.csv` strictly after all `{year}_asof_{YYYYMMDD}.csv`."""
    match = _TREASURY_KEY.match(key)
    if match is None:
        raise ValueError(f"非法财政部原始键：{key}")
    return (match["year"], match["asof"] or "99999999")


def _treasury_first_seen(
    store: Store,
    ordered_keys: list[str],
    fetched_by_key: dict[str, datetime],
) -> dict[tuple[date, str, float], datetime]:
    """Track when each `(date, series)` observation's current unbroken value first appeared.

    Walking snapshots chronologically ensures:
    - Unchanged values keep their earliest capture time across snapshots and final `{year}.csv`;
    - Revised values (e.g. 4.10 on Dec 15 revised to 4.20 on Dec 16) receive the capture time when
      the revised value first appeared (preventing revision lookahead).
    """
    current_run: dict[tuple[date, str], tuple[float, datetime]] = {}
    for key in ordered_keys:
        seen_at = fetched_by_key.get(key)
        if seen_at is None:
            continue
        try:
            frame = parse_treasury_csv(store.get(key))
        except Exception:
            continue
        present: set[tuple[date, str]] = set()
        for row_date, row_series, row_val in zip(
            frame["date"], frame["series"], frame["value"], strict=True
        ):
            if row_date < U2_FORWARD_START:
                continue
            pair = (row_date, row_series)
            vkey = _val_key(float(row_val))
            present.add(pair)
            prev = current_run.get(pair)
            if prev is None or prev[0] != vkey:
                current_run[pair] = (vkey, seen_at)
        for missing_pair in list(current_run):
            if missing_pair not in present:
                del current_run[missing_pair]
    return {(d, s, v): ts for (d, s), (v, ts) in current_run.items()}


def _existing_parts(store: Store, dataset_prefix: str, dataset: str) -> dict[str, dict]:
    buckets: dict[str, dict] = defaultdict(lambda: {"next": 1, "seen_inputs": set()})
    for key in store.keys(f"{dataset_prefix}{dataset}/{VERSION}/"):
        match = _PART_KEY.search(key)
        if not match:
            continue
        b = buckets[match["bucket"]]
        b["next"] = max(b["next"], int(match["part"]) + 1)
        if match["ext"] == "inputs.json":
            doc = json.loads(store.get(key))
            for inp in doc.get("inputs", []):
                b["seen_inputs"].add((inp.get("key"), inp.get("sha256")))
    return buckets


def _write_parquet_part(
    store: Store,
    *,
    dataset_prefix: str,
    dataset: str,
    bucket: str,
    part_no: int,
    frame: pl.DataFrame,
    input_meta: list[dict],
    room: int,
) -> int | None:
    """Write parquet, sha256 checksum, and inputs manifest; returns bytes written or None."""
    buf = io.BytesIO()
    frame.write_parquet(buf, compression="zstd")
    pq_bytes = buf.getvalue()
    pq_key = f"{dataset_prefix}{dataset}/{VERSION}/{bucket}.r{part_no:02d}.parquet"
    chk_key = build.checksum_key(pq_key)
    chk_bytes = build.checksum_doc(pq_key, pq_bytes)
    inp_key = f"{dataset_prefix}{dataset}/{VERSION}/{bucket}.r{part_no:02d}.inputs.json"
    inp_bytes = json.dumps(
        {"dataset": dataset, "bucket": bucket, "rows": frame.height, "inputs": input_meta},
        sort_keys=True,
    ).encode("utf-8")

    total = len(pq_bytes) + len(chk_bytes) + len(inp_bytes)
    if total > room:
        return None
    store.put(pq_key, pq_bytes, content_type="application/octet-stream")
    store.put(chk_key, chk_bytes, content_type="application/json")
    store.put(inp_key, inp_bytes, content_type="application/json")
    return total


def build_us_treasury(store: Store, *, room: int = 10**12) -> BuildReport:
    """Build append-only Parquet tables for all raw U.S. Treasury CSVs not yet materialized."""
    report = BuildReport(source="us-treasury")
    grouped: dict[tuple[str, str], list[str]] = defaultdict(list)
    for key in sorted(store.keys(TREASURY_RAW_PREFIX)):
        match = _TREASURY_KEY.match(key)
        if match:
            grouped[(match["dataset"], match["year"])].append(key)

    fetched_by_key, manifest_errors = _manifest_fetched_at(store, TREASURY_MANIFEST_PREFIX)
    report.failed.extend(manifest_errors)
    remaining = max(0, room)
    parts_by_ds: dict[str, dict[str, dict]] = {}

    for (dataset, year), raw_keys in sorted(grouped.items()):
        if dataset not in parts_by_ds:
            parts_by_ds[dataset] = _existing_parts(store, TREASURY_DATASET_PREFIX, dataset)
        info = parts_by_ds[dataset][year]

        # Order final `{year}.csv` strictly after `{year}_asof_{YYYYMMDD}.csv` snapshots.
        ordered_keys = sorted(raw_keys, key=_treasury_order)
        latest_key = ordered_keys[-1]
        try:
            raw_bytes = store.get(latest_key)
            sha = hashlib.sha256(raw_bytes).hexdigest()
            if (latest_key, sha) in info["seen_inputs"]:
                continue

            latest_fetched = fetched_by_key.get(latest_key)
            # Only compute prior first-seen when latest_key itself has a valid manifest record;
            # otherwise any forward date >= U2_FORWARD_START fails closed cleanly.
            first_seen = (
                _treasury_first_seen(store, ordered_keys, fetched_by_key)
                if (int(year) >= U2_FORWARD_START.year and latest_fetched is not None)
                else None
            )
            frame = parse_treasury_csv(
                raw_bytes,
                fetched_at=latest_fetched,
                first_seen=first_seen,
                require_forward_seen=True,
            )
            if frame.height < 1:
                raise ValueError("解析后无有效数据行")
            written = _write_parquet_part(
                store,
                dataset_prefix=TREASURY_DATASET_PREFIX,
                dataset=dataset,
                bucket=year,
                part_no=info["next"],
                frame=frame,
                input_meta=[{"key": latest_key, "sha256": sha, "bytes": len(raw_bytes)}],
                room=remaining,
            )
        except Exception as exc:
            report.failed.append(
                f"{dataset}/{year} ({latest_key}): {type(exc).__name__}: {exc}"[:200]
            )
            continue

        if written is None:
            report.capped.append(f"{dataset}/{year}")
            continue
        info["next"] += 1
        info["seen_inputs"].add((latest_key, sha))
        remaining -= written
        report.parts += 1
        report.rows += frame.height
        report.bytes_written += written

    return report


def build_kenneth_french(store: Store, *, room: int = 10**12) -> BuildReport:
    """Build append-only Parquet tables for all raw Kenneth French ZIP snapshots not yet built."""
    report = BuildReport(source="kenneth-french")
    grouped: dict[tuple[str, str], list[str]] = defaultdict(list)
    for key in sorted(store.keys(FRENCH_RAW_PREFIX)):
        match = _FRENCH_KEY.match(key)
        if match:
            grouped[(match["dataset"], match["asof"])].append(key)

    fetched_by_key, manifest_errors = _manifest_fetched_at(store, FRENCH_MANIFEST_PREFIX)
    report.failed.extend(manifest_errors)
    remaining = max(0, room)
    parts_by_ds: dict[str, dict[str, dict]] = {}

    for (dataset, asof), raw_keys in sorted(grouped.items()):
        if dataset not in parts_by_ds:
            parts_by_ds[dataset] = _existing_parts(store, FRENCH_DATASET_PREFIX, dataset)
        bucket = f"snapshot_{asof}"
        info = parts_by_ds[dataset][bucket]

        raw_key = raw_keys[-1]
        try:
            raw_bytes = store.get(raw_key)
            sha = hashlib.sha256(raw_bytes).hexdigest()
            if (raw_key, sha) in info["seen_inputs"]:
                continue

            frame = parse_french_zip(
                raw_bytes,
                fetched_at=fetched_by_key.get(raw_key),
                require_forward_seen=True,
            )
            if frame.height < 1:
                raise ValueError("解析后无有效数据行")
            written = _write_parquet_part(
                store,
                dataset_prefix=FRENCH_DATASET_PREFIX,
                dataset=dataset,
                bucket=bucket,
                part_no=info["next"],
                frame=frame,
                input_meta=[{"key": raw_key, "sha256": sha, "bytes": len(raw_bytes)}],
                room=remaining,
            )
        except Exception as exc:
            report.failed.append(
                f"{dataset}/{bucket} ({raw_key}): {type(exc).__name__}: {exc}"[:200]
            )
            continue

        if written is None:
            report.capped.append(f"{dataset}/{bucket}")
            continue
        info["next"] += 1
        info["seen_inputs"].add((raw_key, sha))
        remaining -= written
        report.parts += 1
        report.rows += frame.height
        report.bytes_written += written

    return report


# --- Federal Reserve Board DDP H.15 (1962+ Public Domain daily CMT yields) ---


def _fed_h15_knowable(
    d: date,
    *,
    seen_at: datetime | None = None,
    require_forward_seen: bool = False,
) -> datetime:
    """Approximate release time for Fed H.15 daily CMT yields (T+1 business day 16:15 ET).

    Fed H.15 publishes prior business day yields at ~16:15 ET on the next business day
    (Fri -> Mon 16:15 ET; Mon-Thu -> next day 16:15 ET). We advance to the next UTC midnight
    after that weekday. Note: no U.S. federal holiday calendar is embedded, so dates around
    holidays may be 1-3 days early; this carries no economic lookahead in history (10Y yields
    are observable market rates on day `d`, and the exploration cutoff 2015-12-29/30/31 is safe).
    For forward observations (`d >= U2_FORWARD_START`), takes `max(rule_time, seen_at)` and
    fails closed when `require_forward_seen=True` and `seen_at is None`.
    """
    wd = d.weekday()
    if wd == 4:  # Friday -> Monday publication
        pub_day = d + timedelta(days=3)
    elif wd == 5:  # Saturday -> Monday publication
        pub_day = d + timedelta(days=2)
    else:
        pub_day = d + timedelta(days=1)
    rule_time = datetime(pub_day.year, pub_day.month, pub_day.day, tzinfo=UTC) + timedelta(days=1)
    if d >= U2_FORWARD_START:
        if seen_at is None:
            if require_forward_seen:
                raise ValueError(
                    f"前向日期 {d.isoformat()} 缺少清单抓取时间 fetched_at（拒绝退回规则时间）"
                )
            return rule_time
        return max(rule_time, seen_at.astimezone(UTC))
    return rule_time


def parse_fed_h15_csv(
    raw: bytes,
    *,
    fetched_at: datetime | None = None,
    require_forward_seen: bool = False,
) -> pl.DataFrame:
    """Parse a Federal Reserve Board DDP H.15 CMT CSV into a tidy long Polars DataFrame.

    Validates the DDP metadata header (`Time Period` row, `Unit: Percent:_Per_Year`,
    `Multiplier: 1`, and presence of 10-year CMT `RIFLGFCY10_N.B`), maps Fed series codes
    to canonical Treasury maturity labels (`10 Yr`, `3 Mo`, etc.), skips `ND`/blank cells,
    converts percentage points to decimal yields, and rejects conflicting duplicate cells.
    """
    text = raw.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))
    header_idx: int | None = None
    unit_row: list[str] | None = None
    mult_row: list[str] | None = None
    for idx, row in enumerate(rows[:20]):
        if not row:
            continue
        first = row[0].strip()
        if first.lower().startswith("unit:"):
            unit_row = [c.strip() for c in row]
        elif first.lower().startswith("multiplier:"):
            mult_row = [c.strip() for c in row]
        elif first == "Time Period":
            header_idx = idx
            break
    if header_idx is None:
        raise ValueError("美联储 H.15 CSV 缺少 Time Period 表头")
    if unit_row is None or mult_row is None:
        raise ValueError("美联储 H.15 CSV 缺少 Unit 或 Multiplier 元数据行")

    header = [c.strip() for c in rows[header_idx]]
    col_specs: list[tuple[int, str]] = []
    for col_idx in range(1, len(header)):
        code = header[col_idx]
        canonical = FED_H15_SERIES_MAP.get(code)
        if canonical is None:
            continue
        unit_val = unit_row[col_idx] if col_idx < len(unit_row) else ""
        if unit_val != "Percent:_Per_Year":
            raise ValueError(f"美联储 H.15 列 {code} 单位异常：{unit_val!r}")
        mult_val = mult_row[col_idx] if col_idx < len(mult_row) else ""
        if mult_val != "1":
            raise ValueError(f"美联储 H.15 列 {code} 乘数异常：{mult_val!r}")
        col_specs.append((col_idx, canonical))

    if not any(label == "10 Yr" for _, label in col_specs):
        raise ValueError("美联储 H.15 CSV 缺少 10 年期恒定期限列 RIFLGFCY10_N.B")

    dates: list[date] = []
    series: list[str] = []
    values: list[float] = []
    knowables: list[datetime] = []

    for row in rows[header_idx + 1 :]:
        if not row or not row[0].strip():
            continue
        d = date.fromisoformat(row[0].strip())
        kt = _fed_h15_knowable(d, seen_at=fetched_at, require_forward_seen=require_forward_seen)
        for col_idx, canonical in col_specs:
            if col_idx >= len(row):
                continue
            token = row[col_idx].strip()
            if not token or token.upper() in {"ND", "N/A", "NA", "-"}:
                continue
            val = float(token)
            if not math.isfinite(val):
                continue
            dates.append(d)
            series.append(canonical)
            values.append(val / 100.0)
            knowables.append(kt)

    if not dates:
        return _empty_tidy_frame()

    frame = pl.DataFrame(
        {
            "date": dates,
            "series": series,
            "value": values,
            "knowable_time": pl.Series(knowables).cast(pl.Datetime("us", "UTC")),
        }
    )
    return _dedup_or_raise(frame, label="美联储 H.15 CSV ")


def sync_fed_h15(
    repo_root: Path,
    store: Store,
    *,
    fetch: Fetch = fed_http_get,
    now: datetime | None = None,
    room: int = 10**12,
    dry_run: bool = False,
) -> SyncReport:
    """Mirror dated Federal Reserve H.15 CSV snapshots into append-only storage (validated)."""
    ts = (now or datetime.now(UTC)).astimezone(UTC)
    asof = ts.strftime("%Y%m%d")
    report = SyncReport(source="fed-h15")

    existing_keys = set(store.keys(FED_H15_RAW_PREFIX))
    latest_sha = _latest_manifest_hashes(store, FED_H15_MANIFEST_PREFIX)
    manifest_records: list[dict] = []
    remaining = max(0, room)

    for ds in load_fed_h15_datasets(repo_root):
        key = f"{FED_H15_RAW_PREFIX}{ds.id}/{asof}_{ds.file}"
        if key in existing_keys:
            report.skipped_existing += 1
            continue
        if dry_run:
            report.written.append(key)
            continue

        try:
            raw = fetch(ds.url)
        except Exception as exc:
            report.failed.append(f"{ds.id}: {type(exc).__name__}: {exc}"[:200])
            continue

        if not raw.strip():
            report.failed.append(f"{ds.id}: 空响应")
            continue

        try:
            parsed = parse_fed_h15_csv(raw)
        except Exception as exc:
            report.failed.append(f"{ds.id}: 内容校验失败: {type(exc).__name__}: {exc}"[:200])
            continue
        if parsed.height < 1:
            report.failed.append(f"{ds.id}: 内容校验失败: CSV 无有效数据行")
            continue

        sha = hashlib.sha256(raw).hexdigest()
        if latest_sha.get(ds.id) == sha:
            report.skipped_unchanged += 1
            continue

        if len(raw) > remaining:
            report.capped.append(key)
            continue

        try:
            store.put(key, raw, content_type="text/csv")
        except ObjectExists:
            report.skipped_existing += 1
            continue

        remaining -= len(raw)
        report.bytes_written += len(raw)
        report.written.append(key)
        latest_sha[ds.id] = sha
        manifest_records.append(
            {
                "key": key,
                "dataset": ds.id,
                "tag": ds.id,
                "bytes": len(raw),
                "sha256": sha,
                "url": ds.url,
                "fetched_at": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        )

    if not dry_run and manifest_records:
        report.manifest = _write_manifest(store, FED_H15_MANIFEST_PREFIX, manifest_records, ts)
    return report


_YEAR_PQ_KEY = re.compile(r"/(?P<year>\d{4})\.r(?P<rev>\d{2,})\.parquet$")


def _load_treasury_10y_reference(store: Store) -> dict[date, float]:
    """Load verified latest committed US Treasury 10 Yr yields for build-time overlap checking."""
    prefix = f"{TREASURY_DATASET_PREFIX}ust-par-yield-curve/{VERSION}/"
    keys = store.keys(prefix)
    if not keys:
        return {}
    present = set(keys)
    committed = {k.removesuffix(".inputs.json") for k in keys if k.endswith(".inputs.json")}
    latest_by_year: dict[int, tuple[int, str]] = {}
    for key in keys:
        match = _YEAR_PQ_KEY.search(key)
        if match is None:
            continue
        stem = key.removesuffix(".parquet")
        if stem not in committed:
            continue
        yr = int(match.group("year"))
        rev = int(match.group("rev"))
        prev = latest_by_year.get(yr)
        if prev is None or rev > prev[0]:
            latest_by_year[yr] = (rev, key)

    out: dict[date, float] = {}
    for yr in sorted(latest_by_year):
        pq_key = latest_by_year[yr][1]
        sha_key = build.checksum_key(pq_key)
        if sha_key not in present:
            raise ValueError(f"财政部参考分块缺少校验值：{pq_key}")
        meta = json.loads(store.get(sha_key))
        raw = store.get(pq_key)
        if (
            not isinstance(meta, dict)
            or meta.get("key") != pq_key
            or meta.get("sha256") != hashlib.sha256(raw).hexdigest()
        ):
            raise ValueError(f"财政部参考分块校验失败：{pq_key}")
        df = pl.read_parquet(io.BytesIO(raw), columns=["date", "series", "value"]).filter(
            pl.col("series") == "10 Yr"
        )
        for row in df.iter_rows(named=True):
            val = float(row["value"])
            if math.isfinite(val):
                out[row["date"]] = val
    return out


def _check_fed_vs_treasury_10y_overlap(
    frame: pl.DataFrame,
    ust_10y_ref: dict[date, float],
    *,
    max_median_bps: float = FED_H15_OVERLAP_MAX_MEDIAN_BPS,
    max_abs_bps: float = FED_H15_OVERLAP_MAX_ABS_BPS,
) -> None:
    """Fail closed at build time if Fed H.15 10 Yr diverges from US Treasury 10 Yr (Decision 0056).

    Error messages intentionally omit market/derived numbers (Rule 3).
    """
    if not ust_10y_ref:
        return
    fed_10y: dict[date, float] = {}
    for row in frame.filter(pl.col("series") == "10 Yr").iter_rows(named=True):
        val = float(row["value"])
        if math.isfinite(val):
            fed_10y[row["date"]] = val
    if not fed_10y:
        raise ValueError("美联储 H.15 缺少有效 10 Yr 观测")

    fed_min, fed_max = min(fed_10y), max(fed_10y)
    ust_min, ust_max = min(ust_10y_ref), max(ust_10y_ref)
    if fed_max < ust_min or fed_min > ust_max:
        return

    common = sorted(set(fed_10y) & set(ust_10y_ref))
    if not common:
        raise ValueError(
            "美联储 H.15 与财政部 10 Yr 日期区间重叠但共同交易日为 0，疑为日期解析错位"
        )

    abs_diffs_bps = [abs(fed_10y[d] - ust_10y_ref[d]) * 10_000.0 for d in common]
    med_bps = statistics.median(abs_diffs_bps)
    max_bps = max(abs_diffs_bps)
    if med_bps > max_median_bps or max_bps > max_abs_bps:
        raise ValueError(
            f"美联储 H.15 与财政部 10 Yr 重叠校验未通过（重叠 {len(common)} 日，"
            f"超出允许上限 median <= {max_median_bps} bps 且 max <= {max_abs_bps} bps）"
        )


def build_fed_h15(store: Store, *, room: int = 10**12) -> BuildReport:
    """Build append-only Parquet tables for all raw Fed H.15 CSV snapshots not yet materialized."""
    report = BuildReport(source="fed-h15")
    grouped: dict[tuple[str, str], list[str]] = defaultdict(list)
    for key in sorted(store.keys(FED_H15_RAW_PREFIX)):
        match = _FED_H15_KEY.match(key)
        if match:
            grouped[(match["dataset"], match["asof"])].append(key)

    fetched_by_key, manifest_errors = _manifest_fetched_at(store, FED_H15_MANIFEST_PREFIX)
    report.failed.extend(manifest_errors)
    remaining = max(0, room)
    parts_by_ds: dict[str, dict[str, dict]] = {}
    ust_10y_ref: dict[date, float] | None = None

    for (dataset, asof), raw_keys in sorted(grouped.items()):
        if dataset not in parts_by_ds:
            parts_by_ds[dataset] = _existing_parts(store, FED_H15_DATASET_PREFIX, dataset)
        bucket = f"snapshot_{asof}"
        info = parts_by_ds[dataset][bucket]

        raw_key = raw_keys[-1]
        try:
            raw_bytes = store.get(raw_key)
            sha = hashlib.sha256(raw_bytes).hexdigest()
            if (raw_key, sha) in info["seen_inputs"]:
                continue

            frame = parse_fed_h15_csv(
                raw_bytes,
                fetched_at=fetched_by_key.get(raw_key),
                require_forward_seen=True,
            )
            if frame.height < 1:
                raise ValueError("解析后无有效数据行")
            if ust_10y_ref is None:
                ust_10y_ref = _load_treasury_10y_reference(store)
            _check_fed_vs_treasury_10y_overlap(frame, ust_10y_ref)
            written = _write_parquet_part(
                store,
                dataset_prefix=FED_H15_DATASET_PREFIX,
                dataset=dataset,
                bucket=bucket,
                part_no=info["next"],
                frame=frame,
                input_meta=[{"key": raw_key, "sha256": sha, "bytes": len(raw_bytes)}],
                room=remaining,
            )
        except Exception as exc:
            report.failed.append(
                f"{dataset}/{bucket} ({raw_key}): {type(exc).__name__}: {exc}"[:200]
            )
            continue

        if written is None:
            report.capped.append(f"{dataset}/{bucket}")
            continue
        info["next"] += 1
        info["seen_inputs"].add((raw_key, sha))
        remaining -= written
        report.parts += 1
        report.rows += frame.height
        report.bytes_written += written

    return report
