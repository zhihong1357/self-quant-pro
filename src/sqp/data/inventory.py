"""Read-only private bucket coverage inventory (metadata only, zero derived values).

Strictly obeys decision 0011: never reads or outputs prices, returns, funding rates,
open-interest values, GEX values, or any derived market statistics. Only inspects object
keys, byte sizes, manifest headers, window timestamps, and (optionally) git bundle commit
dates to report:
1. Bucket space headroom vs the 4.5 GB free-tier guardrail;
2. Binance Vision monthly table readiness (e.g. checking when `2026-11` is ready for T-0007);
3. Tokyo 30-minute Binance API recorder coverage & exact gap intervals (OI / klines / funding);
4. Gen1 imported recordings coverage (Deribit options & GEX snapshots for Goldmine #1);
5. U2 zero-cost base sources coverage (US Treasury & Kenneth French).
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from sqp.data import gen1
from sqp.storage import Store

_VISION_INPUTS = re.compile(
    r"^datasets/binance-vision/(?P<dataset>[^/]+)/v\d+/(?P<month>\d{4}-\d{2})\.r\d{2,}\.inputs\.json$"
)
_TOKYO_WINDOW = re.compile(
    r"^raw/binance-api/um/(?P<dataset>[^/]+)/"
    r"(?:.+/)?(?P<start>\d{8}T\d{2}Z)_(?P<end>\d{8}T\d{2}Z)\.jsonl\.gz$"
)
_TOKYO_TS = "%Y%m%dT%HZ"
_GEN1_RAW = re.compile(r"^raw/gen1/(?P<branch>[^/]+/[^/]+)/[^/]+\.bundle$")
_U2_TREASURY_RAW = re.compile(
    r"^raw/us-treasury/(?P<dataset>[^/]+)/(?P<year>\d{4})(?:_asof_\d{8})?\.csv$"
)
_U2_FRENCH_RAW = re.compile(r"^raw/kenneth-french/(?P<dataset>[^/]+)/(?P<asof>\d{8})_[^/]+\.zip$")
_U2_FED_H15_RAW = re.compile(r"^raw/fed-h15/(?P<dataset>[^/]+)/(?P<asof>\d{8})_[^/]+\.csv$")
_U2_TREASURY_DS = re.compile(
    r"^datasets/us-treasury/(?P<dataset>[^/]+)/v\d+/(?P<year>\d{4})\.r\d{2,}\.inputs\.json$"
)
_U2_FRENCH_DS = re.compile(
    r"^datasets/kenneth-french/(?P<dataset>[^/]+)/v\d+/snapshot_(?P<asof>\d{8})\.r\d{2,}\.inputs\.json$"
)
_U2_FED_H15_DS = re.compile(
    r"^datasets/fed-h15/(?P<dataset>[^/]+)/v\d+/snapshot_(?P<asof>\d{8})\.r\d{2,}\.inputs\.json$"
)
_GIT_SHA = re.compile(r"^[0-9a-f]{40}$")


@dataclass(frozen=True)
class PrefixUsage:
    prefix: str
    objects: int
    bytes: int


@dataclass(frozen=True)
class VisionDatasetCoverage:
    dataset: str
    months: int
    earliest_month: str | None
    latest_month: str | None
    missing_months: tuple[str, ...]
    check_month: str | None
    check_month_ready: bool | None


@dataclass(frozen=True)
class GapWindow:
    start_utc: str
    end_utc: str
    hours: float


@dataclass(frozen=True)
class TokyoDatasetCoverage:
    dataset: str
    objects: int
    bytes: int
    earliest_utc: str | None
    latest_utc: str | None
    stale_hours: float | None
    covered_hours: float
    anomalous_windows: int
    gap_count: int
    total_gap_hours: float
    largest_gaps: tuple[GapWindow, ...]


@dataclass(frozen=True)
class Gen1BranchCoverage:
    name: str
    bundles: int
    bytes: int
    latest_tip_time: str | None
    stale_days: int | None
    earliest_date: str | None
    latest_date: str | None
    unique_dates: int | None
    missing_calendar_days: int | None


@dataclass(frozen=True)
class U2BaseCoverage:
    source: str
    dataset: str
    raw_objects: int
    built_buckets: int
    earliest_tag: str | None
    latest_tag: str | None


@dataclass(frozen=True)
class BucketInventory:
    total_objects: int
    total_bytes: int
    limit_bytes: int
    used_ratio: float
    remaining_bytes: int
    by_prefix: tuple[PrefixUsage, ...]
    vision: tuple[VisionDatasetCoverage, ...]
    tokyo: tuple[TokyoDatasetCoverage, ...]
    gen1: tuple[Gen1BranchCoverage, ...]
    u2_base: tuple[U2BaseCoverage, ...]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _month_range(start_ym: str, end_ym: str) -> list[str]:
    sy, sm = int(start_ym[:4]), int(start_ym[5:7])
    ey, em = int(end_ym[:4]), int(end_ym[5:7])
    out: list[str] = []
    y, m = sy, sm
    while (y, m) <= (ey, em):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            y += 1
            m = 1
    return out


def _summarize_prefixes(sizes: dict[str, int]) -> tuple[PrefixUsage, ...]:
    counts: dict[str, int] = defaultdict(int)
    totals: dict[str, int] = defaultdict(int)
    for key, nbytes in sizes.items():
        head = key.split("/", 1)[0] + "/" if "/" in key else "(root)"
        counts[head] += 1
        totals[head] += nbytes
    items = [PrefixUsage(p, counts[p], totals[p]) for p in totals]
    items.sort(key=lambda x: (-x.bytes, x.prefix))
    return tuple(items)


def _vision_coverage(
    sizes: dict[str, int], *, check_month: str | None
) -> tuple[VisionDatasetCoverage, ...]:
    months_by_ds: dict[str, set[str]] = defaultdict(set)
    for key in sizes:
        m = _VISION_INPUTS.match(key)
        if m:
            months_by_ds[m["dataset"]].add(m["month"])

    out: list[VisionDatasetCoverage] = []
    for ds in sorted(months_by_ds):
        ordered = sorted(months_by_ds[ds])
        earliest, latest = ordered[0], ordered[-1]
        expected = _month_range(earliest, latest)
        missing = tuple(m for m in expected if m not in months_by_ds[ds])
        ready = None if check_month is None else (check_month in months_by_ds[ds])
        out.append(
            VisionDatasetCoverage(
                dataset=ds,
                months=len(ordered),
                earliest_month=earliest,
                latest_month=latest,
                missing_months=missing,
                check_month=check_month,
                check_month_ready=ready,
            )
        )
    return tuple(out)


def _tokyo_coverage(sizes: dict[str, int], *, now: datetime) -> tuple[TokyoDatasetCoverage, ...]:
    intervals_by_ds: dict[str, list[tuple[datetime, datetime]]] = defaultdict(list)
    obj_count: dict[str, int] = defaultdict(int)
    byte_total: dict[str, int] = defaultdict(int)
    anomalous_count: dict[str, int] = defaultdict(int)

    for key, nbytes in sizes.items():
        m = _TOKYO_WINDOW.match(key)
        if not m:
            continue
        ds = m["dataset"]
        t0 = datetime.strptime(m["start"], _TOKYO_TS).replace(tzinfo=UTC)
        t1 = datetime.strptime(m["end"], _TOKYO_TS).replace(tzinfo=UTC)
        obj_count[ds] += 1
        byte_total[ds] += nbytes
        if t1 > t0:
            intervals_by_ds[ds].append((t0, t1))
        else:
            anomalous_count[ds] += 1

    out: list[TokyoDatasetCoverage] = []
    for ds in sorted(obj_count):
        raw_iv = sorted(intervals_by_ds[ds])
        if not raw_iv:
            out.append(
                TokyoDatasetCoverage(
                    dataset=ds,
                    objects=obj_count[ds],
                    bytes=byte_total[ds],
                    earliest_utc=None,
                    latest_utc=None,
                    stale_hours=None,
                    covered_hours=0.0,
                    anomalous_windows=anomalous_count[ds],
                    gap_count=0,
                    total_gap_hours=0.0,
                    largest_gaps=(),
                )
            )
            continue

        merged: list[tuple[datetime, datetime]] = [raw_iv[0]]
        for s, e in raw_iv[1:]:
            ps, pe = merged[-1]
            if s <= pe:
                merged[-1] = (ps, max(pe, e))
            else:
                merged.append((s, e))

        covered_h = sum((e - s).total_seconds() / 3600.0 for s, e in merged)
        stale_h = round(max(0.0, (now - merged[-1][1]).total_seconds() / 3600.0), 1)
        gaps: list[GapWindow] = []
        for idx in range(1, len(merged)):
            gs, ge = merged[idx - 1][1], merged[idx][0]
            gh = (ge - gs).total_seconds() / 3600.0
            if gh > 0.0:
                gaps.append(
                    GapWindow(
                        start_utc=gs.strftime("%Y-%m-%dT%H:%MZ"),
                        end_utc=ge.strftime("%Y-%m-%dT%H:%MZ"),
                        hours=round(gh, 2),
                    )
                )
        gaps_sorted = sorted(gaps, key=lambda g: (-g.hours, g.start_utc))
        out.append(
            TokyoDatasetCoverage(
                dataset=ds,
                objects=obj_count[ds],
                bytes=byte_total[ds],
                earliest_utc=merged[0][0].strftime("%Y-%m-%dT%H:%MZ"),
                latest_utc=merged[-1][1].strftime("%Y-%m-%dT%H:%MZ"),
                stale_hours=stale_h,
                covered_hours=round(covered_h, 2),
                anomalous_windows=anomalous_count[ds],
                gap_count=len(gaps),
                total_gap_hours=round(sum(g.hours for g in gaps), 2),
                largest_gaps=tuple(gaps_sorted[:5]),
            )
        )
    return tuple(out)


def _inspect_bundle_commit_dates(
    store: Store,
    bundle_keys: list[str],
    tip: str | None,
    paths: tuple[str, ...],
) -> tuple[str | None, str | None, int, int]:
    """Restore git bundles into a temp bare repo and count unique commit dates (zero values!)."""
    if not bundle_keys:
        return None, None, 0, 0
    if tip is not None and not _GIT_SHA.match(tip):
        raise ValueError(f"非法的 git 提交哈希：{tip}")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        bare = root / "restore.git"
        subprocess.run(
            ["git", "init", "--bare", "--quiet", str(bare)],
            check=True,
            capture_output=True,
        )
        for idx, bkey in enumerate(bundle_keys):
            bpath = root / f"b{idx:04d}.bundle"
            bpath.write_bytes(store.get(bkey))
            subprocess.run(
                ["git", "-C", str(bare), "fetch", "--quiet", str(bpath), "+refs/*:refs/*"],
                check=True,
                capture_output=True,
            )
        if tip is not None:
            cmd = ["git", "-C", str(bare), "log", "--format=%cs", "--end-of-options", tip]
        else:
            cmd = ["git", "-C", str(bare), "log", "--format=%cs", "--all"]
        if paths:
            cmd.extend(["--", *paths])
        proc = subprocess.run(cmd, check=True, capture_output=True, text=True)
        unique = sorted({line.strip() for line in proc.stdout.splitlines() if line.strip()})
        if not unique:
            return None, None, 0, 0
        d0 = date.fromisoformat(unique[0])
        d1 = date.fromisoformat(unique[-1])
        span_days = (d1 - d0).days + 1
        missing = max(0, span_days - len(unique))
        return unique[0], unique[-1], len(unique), missing


def _gen1_coverage(
    repo_root: Path,
    store: Store,
    sizes: dict[str, int],
    *,
    now: datetime,
    inspect_dates: bool,
) -> tuple[Gen1BranchCoverage, ...]:
    branch_paths: dict[str, tuple[str, ...]] = {}
    if (repo_root / gen1.SOURCE_PATH).exists():
        for b in gen1.load_branches(repo_root):
            branch_paths[b.name] = b.paths

    bundles_count: dict[str, int] = defaultdict(int)
    bytes_by_branch: dict[str, int] = defaultdict(int)
    for key, nbytes in sizes.items():
        m = _GEN1_RAW.match(key)
        if m:
            bundles_count[m["branch"]] += 1
            bytes_by_branch[m["branch"]] += nbytes

    # Walk manifests chronologically to gather ordered bundle chain per branch.
    ordered_bundles: dict[str, list[str]] = defaultdict(list)
    seen_bundle: dict[str, set[str]] = defaultdict(set)
    latest_rec: dict[str, dict] = {}
    for mkey in sorted(k for k in sizes if k.startswith(gen1.MANIFEST_PREFIX)):
        for line in store.get(mkey).decode("utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            name = rec.get("name")
            bkey = rec.get("key")
            if isinstance(name, str):
                latest_rec[name] = rec
                if isinstance(bkey, str) and bkey not in seen_bundle[name] and bkey in sizes:
                    ordered_bundles[name].append(bkey)
                    seen_bundle[name].add(bkey)

    names = sorted(set(bundles_count) | set(latest_rec))
    out: list[Gen1BranchCoverage] = []
    for name in names:
        rec = latest_rec.get(name, {})
        tip_time = rec.get("tip_time") if isinstance(rec.get("tip_time"), str) else None
        stale_days: int | None = None
        if tip_time:
            when = datetime.fromisoformat(tip_time).astimezone(UTC)
            stale_days = max(0, (now - when).days)

        d0 = d1 = None
        unique_n = missing_n = None
        if inspect_dates and ordered_bundles.get(name):
            tip = rec.get("tip") if isinstance(rec.get("tip"), str) else None
            d0, d1, unique_n, missing_n = _inspect_bundle_commit_dates(
                store, ordered_bundles[name], tip, branch_paths.get(name, ())
            )
        out.append(
            Gen1BranchCoverage(
                name=name,
                bundles=bundles_count[name],
                bytes=bytes_by_branch[name],
                latest_tip_time=tip_time,
                stale_days=stale_days,
                earliest_date=d0,
                latest_date=d1,
                unique_dates=unique_n,
                missing_calendar_days=missing_n,
            )
        )
    return tuple(out)


def _u2_base_coverage(sizes: dict[str, int]) -> tuple[U2BaseCoverage, ...]:
    raw_counts: dict[tuple[str, str], int] = defaultdict(int)
    tags: dict[tuple[str, str], set[str]] = defaultdict(set)
    built_buckets: dict[tuple[str, str], set[str]] = defaultdict(set)

    for key in sizes:
        mt = _U2_TREASURY_RAW.match(key)
        if mt:
            k = ("us-treasury", mt["dataset"])
            raw_counts[k] += 1
            tags[k].add(mt["year"])
            continue
        mf = _U2_FRENCH_RAW.match(key)
        if mf:
            k = ("kenneth-french", mf["dataset"])
            raw_counts[k] += 1
            tags[k].add(mf["asof"])
            continue
        mh = _U2_FED_H15_RAW.match(key)
        if mh:
            k = ("fed-h15", mh["dataset"])
            raw_counts[k] += 1
            tags[k].add(mh["asof"])
            continue
        mdt = _U2_TREASURY_DS.match(key)
        if mdt:
            built_buckets[("us-treasury", mdt["dataset"])].add(mdt["year"])
            continue
        mdf = _U2_FRENCH_DS.match(key)
        if mdf:
            built_buckets[("kenneth-french", mdf["dataset"])].add(mdf["asof"])
            continue
        mdh = _U2_FED_H15_DS.match(key)
        if mdh:
            built_buckets[("fed-h15", mdh["dataset"])].add(mdh["asof"])

    keys = sorted(set(raw_counts) | set(built_buckets))
    out: list[U2BaseCoverage] = []
    for src, ds in keys:
        ordered = sorted(tags[(src, ds)] | built_buckets[(src, ds)])
        out.append(
            U2BaseCoverage(
                source=src,
                dataset=ds,
                raw_objects=raw_counts[(src, ds)],
                built_buckets=len(built_buckets[(src, ds)]),
                earliest_tag=ordered[0] if ordered else None,
                latest_tag=ordered[-1] if ordered else None,
            )
        )
    return tuple(out)


def inspect_bucket(
    repo_root: Path,
    store: Store,
    *,
    limit_bytes: int,
    check_month: str | None = None,
    inspect_gen1_dates: bool = False,
    now: datetime | None = None,
) -> BucketInventory:
    """Compute a complete metadata-only inventory of the store (zero derived market values)."""
    ts = (now or datetime.now(UTC)).astimezone(UTC)
    sizes = store.sizes()
    total_bytes = sum(sizes.values())
    ratio = (total_bytes / limit_bytes) if limit_bytes > 0 else 0.0
    return BucketInventory(
        total_objects=len(sizes),
        total_bytes=total_bytes,
        limit_bytes=limit_bytes,
        used_ratio=round(ratio, 4),
        remaining_bytes=max(0, limit_bytes - total_bytes),
        by_prefix=_summarize_prefixes(sizes),
        vision=_vision_coverage(sizes, check_month=check_month),
        tokyo=_tokyo_coverage(sizes, now=ts),
        gen1=_gen1_coverage(repo_root, store, sizes, now=ts, inspect_dates=inspect_gen1_dates),
        u2_base=_u2_base_coverage(sizes),
    )


def _mb(n: int) -> str:
    return f"{n / 1e6:,.1f} MB"


def format_inventory(inv: BucketInventory) -> str:
    """Render a concise Chinese metadata-only report (zero market numbers)."""
    lines: list[str] = []
    lines.append(
        f"存储桶元数据盘点（零交易数值）：共 {inv.total_objects:,} 个对象，"
        f"已用 {_mb(inv.total_bytes)} / 上限 {_mb(inv.limit_bytes)}"
        f"（{inv.used_ratio:.1%}，剩余 {_mb(inv.remaining_bytes)}）"
    )
    if inv.by_prefix:
        parts = "、".join(f"{p.prefix} {_mb(p.bytes)}（{p.objects}）" for p in inv.by_prefix)
        lines.append(f"按前缀占用：{parts}")

    lines.append("\n[1] Binance Vision 月度表（U1）")
    if not inv.vision:
        lines.append("  （暂无已提交分块）")
    for v in inv.vision:
        miss = f"，缺失 {len(v.missing_months)} 月" if v.missing_months else "，无缺月"
        chk = ""
        if v.check_month is not None:
            chk = f"；目标月 {v.check_month}：{'已就绪' if v.check_month_ready else '未到齐'}"
        lines.append(
            f"  - {v.dataset}：{v.earliest_month} 至 {v.latest_month}"
            f"（共 {v.months} 月{miss}{chk}）"
        )

    lines.append("\n[2] 东京 30 分钟录制（U1 持仓量/资金费率/K 线）")
    if not inv.tokyo:
        lines.append("  （暂无录制对象）")
    for t in inv.tokyo:
        gap_txt = (
            f"，发现 {t.gap_count} 处缺口（共 {t.total_gap_hours:.1f} 小时）"
            if t.gap_count
            else "，连续无缺口"
        )
        stale_txt = f"，距今 {t.stale_hours:.1f} 小时" if t.stale_hours is not None else ""
        anom_txt = f"，异常窗口 {t.anomalous_windows} 个" if t.anomalous_windows else ""
        lines.append(
            f"  - {t.dataset}：{t.earliest_utc} 至 {t.latest_utc}，"
            f"覆盖 {t.covered_hours:.1f} 小时（{t.objects} 个对象，{_mb(t.bytes)}"
            f"{stale_txt}{anom_txt}{gap_txt}）"
        )
        for g in t.largest_gaps:
            lines.append(f"      缺口：{g.start_utc} → {g.end_utc}（{g.hours:.1f} 小时）")

    lines.append("\n[3] 第一代录制归档（含 Deribit 期权 / GEX）")
    if not inv.gen1:
        lines.append("  （暂无第一代归档）")
    for g in inv.gen1:
        date_info = ""
        if g.unique_dates is not None:
            date_info = (
                f"，有效日期 {g.earliest_date} 至 {g.latest_date}"
                f"（共 {g.unique_dates} 天，缺 {g.missing_calendar_days} 天）"
            )
        stale = f"，距最新提交 {g.stale_days} 天" if g.stale_days is not None else ""
        lines.append(
            f"  - {g.name}：{g.bundles} 个 bundle（{_mb(g.bytes)}），"
            f"最新提交 {g.latest_tip_time or '未知'}{stale}{date_info}"
        )

    lines.append("\n[4] U2 零成本基础源（财政部 / Kenneth French / 美联储 H.15）")
    if not inv.u2_base:
        lines.append("  （尚未同步）")
    for u in inv.u2_base:
        lines.append(
            f"  - {u.source}/{u.dataset}：原始 {u.raw_objects} 个、已建表 {u.built_buckets} 份"
            f"（范围 {u.earliest_tag} 至 {u.latest_tag}）"
        )
    return "\n".join(lines)
