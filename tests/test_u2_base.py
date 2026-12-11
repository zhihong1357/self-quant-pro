"""Tests for zero-cost U2 base sources ingestion and Parquet builders (`u2_base.py`)."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from datetime import UTC, date, datetime
from pathlib import Path

import polars as pl
import pytest

from sqp import cli, storage
from sqp.data import u2_base

REPO = Path(__file__).resolve().parents[1]


def _make_zip(filename: str, text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(filename, text.encode("latin-1"))
    return buf.getvalue()


def test_parse_treasury_csv_decimal_conversion_and_knowable_time() -> None:
    csv_bytes = (
        "Date,1 Mo,2 Mo,10 Yr,30 Yr\n01/02/2024,5.55,N/A,3.95,4.08\n01/03/2024,5.54,5.50,3.91,\n"
    ).encode("utf-8-sig")
    df = u2_base.parse_treasury_csv(csv_bytes)
    assert df.columns == ["date", "series", "value", "knowable_time"]
    # 2024-01-02 has 3 non-missing maturities, 2024-01-03 has 3 -> 6 rows total.
    assert df.height == 6
    row = df.filter((pl.col("date") == date(2024, 1, 2)) & (pl.col("series") == "10 Yr"))
    assert row["value"].item() == pytest.approx(0.0395, abs=1e-12)
    # Next UTC midnight (00:00Z = 19:00 EST / 20:00 EDT): >= 1h buffer beyond 18:00 ET.
    assert row["knowable_time"].item() == datetime(2024, 1, 3, 0, 0, 0, tzinfo=UTC)


def test_parse_french_zip_extracts_primary_daily_table_and_drops_sentinels() -> None:
    # Mimics real Kenneth French multi-table ZIP (prose + VW daily + blank + EW daily).
    raw_csv = (
        "This file was created by CMPT_IND_RETS using the 202610 CRSP database.\n"
        "Missing data are indicated by -99.99 or -999.\n"
        "\n"
        "  Average Value Weighted Returns -- Daily\n"
        ",Mkt-RF,SMB,HML,RF\n"
        "19260701,   0.10,  -0.25,  -0.27,  0.009\n"
        "19260702, -99.99,   0.45,  -999,   0.009\n"
        "\n"
        "  Average Equal Weighted Returns -- Daily\n"
        ",Mkt-RF,SMB,HML,RF\n"
        "19260701,   9.99,   9.99,   9.99,  9.99\n"
    )
    df = u2_base.parse_french_zip(_make_zip("F-F_Research_Data_Factors_daily.CSV", raw_csv))
    # 19260701: 4 rows; 19260702: 2 rows (-99.99 and -999 dropped); EW table ignored!
    assert df.height == 6
    mkt = df.filter((pl.col("date") == date(1926, 7, 1)) & (pl.col("series") == "Mkt-RF"))
    assert mkt["value"].item() == pytest.approx(0.001, abs=1e-12)
    # Conservative monthly publication lag: July 1926 knowable at end of August 1926.
    assert mkt["knowable_time"].item() == datetime(1926, 8, 31, 23, 59, 59, tzinfo=UTC)
    # Ensure equal-weighted 9.99 value never leaked into primary table.
    assert df["value"].max() < 0.01


def test_sync_and_build_us_treasury_append_only_and_idempotent(tmp_path: Path) -> None:
    store = storage.LocalStore(tmp_path)
    calls: list[str] = []

    def fake_fetch(url: str) -> bytes:
        calls.append(url)
        if "/2025/" in url:
            return b"Date,10 Yr\n01/02/2025,4.55\n"
        return b"Date,10 Yr\n11/28/2026,5.20\n"

    now1 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    rep1 = u2_base.sync_us_treasury(
        REPO, store, fetch=fake_fetch, now=now1, start_year=2025, end_year=2026
    )
    # 3 datasets x 2 years = 6 raw objects written.
    assert len(rep1.written) == 6
    assert rep1.manifest is not None
    assert not rep1.failed

    # Repeat on next day with unchanged 2026 bytes -> 3 past years skipped_existing,
    # 3 current-year snapshots skipped_unchanged (zero bloat!).
    now2 = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    rep2 = u2_base.sync_us_treasury(
        REPO, store, fetch=fake_fetch, now=now2, start_year=2025, end_year=2026
    )
    assert len(rep2.written) == 0
    assert rep2.skipped_existing == 3
    assert rep2.skipped_unchanged == 3

    # Build Parquet parts with sha256 checksum & inputs manifest.
    b1 = u2_base.build_us_treasury(store)
    assert b1.parts == 6
    assert b1.rows == 6
    assert not b1.failed
    # Verify sha256 checksum matches actual parquet bytes.
    pq_keys = [k for k in store.keys("datasets/us-treasury/") if k.endswith(".parquet")]
    assert len(pq_keys) == 6
    for pq_key in pq_keys:
        pq_bytes = store.get(pq_key)
        chk = json.loads(store.get(pq_key.removesuffix(".parquet") + ".sha256.json"))
        assert chk["sha256"] == hashlib.sha256(pq_bytes).hexdigest()
        assert chk["bytes"] == len(pq_bytes)

    # Second build with no new raw inputs -> 0 new parts (strictly idempotent).
    b2 = u2_base.build_us_treasury(store)
    assert b2.parts == 0


def test_sync_and_build_kenneth_french_dedup_and_room_cap(tmp_path: Path) -> None:
    store = storage.LocalStore(tmp_path)
    zip_v1 = _make_zip("factors.CSV", "Header\n,Mkt-RF,RF\n20200102,0.85,0.01\n")
    zip_v2 = _make_zip(
        "factors.CSV", "Header\n,Mkt-RF,RF\n20200102,0.85,0.01\n20200103,-0.60,0.01\n"
    )
    payload = {"data": zip_v1}

    def fake_fetch(_url: str) -> bytes:
        return payload["data"]

    t1 = datetime(2026, 11, 29, 0, 0, tzinfo=UTC)
    r1 = u2_base.sync_kenneth_french(REPO, store, fetch=fake_fetch, now=t1)
    assert len(r1.written) == 5  # 5 datasets in registry/sources/kenneth-french.toml

    # Unchanged content next day -> skipped_unchanged.
    t2 = datetime(2026, 11, 30, 0, 0, tzinfo=UTC)
    r2 = u2_base.sync_kenneth_french(REPO, store, fetch=fake_fetch, now=t2)
    assert len(r2.written) == 0
    assert r2.skipped_unchanged == 5

    # Updated monthly CRSP snapshot on Dec 1 -> new dated ZIP written without overwriting old!
    payload["data"] = zip_v2
    t3 = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    r3 = u2_base.sync_kenneth_french(REPO, store, fetch=fake_fetch, now=t3)
    assert len(r3.written) == 5

    # Build Parquet tables -> 10 parts (5 datasets x 2 snapshots), zero overwrites.
    b1 = u2_base.build_kenneth_french(store)
    assert b1.parts == 10
    assert b1.rows == 5 * 2 + 5 * 4  # v1 has 2 tidy rows, v2 has 4 tidy rows
    assert not b1.failed

    # Room cap stops writes cleanly without corrupting store.
    tiny = storage.LocalStore(tmp_path / "tiny")
    capped = u2_base.sync_kenneth_french(REPO, tiny, fetch=fake_fetch, now=t1, room=10)
    assert len(capped.written) == 0
    assert len(capped.capped) == 5


def test_treasury_cross_year_final_file_and_forward_first_seen(tmp_path: Path) -> None:
    """B1 + S1 regression: final `2026.csv` must supersede `2026_asof_*` and preserve first-seen."""
    store = storage.LocalStore(tmp_path)
    stage = {"mode": "dec15"}

    def fake_fetch(_url: str) -> bytes:
        if stage["mode"] == "dec15":
            return b"Date,10 Yr\n01/02/2026,4.20\n12/14/2026,4.55\n"
        return b"Date,10 Yr\n01/02/2026,4.20\n12/14/2026,4.55\n12/31/2026,4.65\n"

    # Step 1: 2026-12-15 sync + build -> writes `2026_asof_20261215.csv` and `2026.r01.parquet`.
    t_dec15 = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    s1 = u2_base.sync_us_treasury(
        REPO, store, fetch=fake_fetch, now=t_dec15, start_year=2026, end_year=2026
    )
    assert len(s1.written) == 3
    assert all(k.endswith("2026_asof_20261215.csv") for k in s1.written)
    b1 = u2_base.build_us_treasury(store)
    assert b1.parts == 3

    # Step 2: 2027-01-05 sync -> writes final `2026.csv` containing 12/31/2026.
    stage["mode"] = "jan05"
    t_jan05 = datetime(2027, 1, 5, 12, 0, tzinfo=UTC)
    s2 = u2_base.sync_us_treasury(
        REPO, store, fetch=fake_fetch, now=t_jan05, start_year=2026, end_year=2026
    )
    assert len(s2.written) == 3
    assert all(k.endswith("/2026.csv") for k in s2.written)

    # Step 3: build MUST materialize `2026.r02.parquet` from `2026.csv` (max date = 2026-12-31).
    b2 = u2_base.build_us_treasury(store)
    assert b2.parts == 3
    assert not b2.failed
    r02 = pl.read_parquet(
        io.BytesIO(store.get("datasets/us-treasury/ust-par-yield-curve/v1/2026.r02.parquet"))
    )
    assert r02["date"].max() == date(2026, 12, 31)

    # Verify S1 point-in-time knowable_time rules:
    # - Historical pre-forward date (2026-01-02 < 2026-12-01): rule time 2026-01-03T00:00Z.
    kt_hist = r02.filter(pl.col("date") == date(2026, 1, 2))["knowable_time"].item()
    assert kt_hist == datetime(2026, 1, 3, 0, 0, 0, tzinfo=UTC)
    # - Forward date first seen on 2026-12-15T12:00Z keeps its first-seen timestamp!
    kt_dec14 = r02.filter(pl.col("date") == date(2026, 12, 14))["knowable_time"].item()
    assert kt_dec14 == t_dec15
    # - Forward date first seen only in final 2026.csv on 2027-01-05T12:00Z gets 2027-01-05T12:00Z.
    kt_dec31 = r02.filter(pl.col("date") == date(2026, 12, 31))["knowable_time"].item()
    assert kt_dec31 == t_jan05

    # Early fetch before next UTC midnight still respects the 00:00Z floor.
    early = datetime(2026, 12, 1, 21, 0, tzinfo=UTC)
    df_early = u2_base.parse_treasury_csv(b"Date,10 Yr\n12/01/2026,4.50\n", fetched_at=early)
    assert df_early["knowable_time"].item() == datetime(2026, 12, 2, 0, 0, 0, tzinfo=UTC)


def test_html_poison_pill_blocked_before_put_treasury_and_french(tmp_path: Path) -> None:
    """B2 regression: HTTP 200 HTML error page must never enter append-only storage."""
    html_error = b"<!DOCTYPE html><html><body>Service temporarily unavailable</body></html>"
    store = storage.LocalStore(tmp_path)

    # Step 1 (Treasury): HTTP 200 HTML error page on completed past year 2025 -> 0 written!
    t1 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    r_bad = u2_base.sync_us_treasury(
        REPO, store, fetch=lambda _u: html_error, now=t1, start_year=2025, end_year=2025
    )
    assert r_bad.written == []
    assert len(r_bad.failed) == 3
    assert store.keys("raw/us-treasury/") == []

    # Header-only empty CSV is also rejected before put.
    r_empty = u2_base.sync_us_treasury(
        REPO, store, fetch=lambda _u: b"Date,10 Yr\n", now=t1, start_year=2025, end_year=2025
    )
    assert r_empty.written == []
    assert len(r_empty.failed) == 3

    # Step 2 (Treasury): Next day upstream recovers -> writes cleanly (no permanent poison pill!).
    t2 = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    r_ok = u2_base.sync_us_treasury(
        REPO,
        store,
        fetch=lambda _u: b"Date,10 Yr\n01/02/2025,4.55\n",
        now=t2,
        start_year=2025,
        end_year=2025,
    )
    assert len(r_ok.written) == 3
    assert r_ok.failed == []

    # Step 3 (Treasury): Build succeeds cleanly.
    b_ok = u2_base.build_us_treasury(store)
    assert b_ok.parts == 3
    assert b_ok.failed == []

    # Same protection for Kenneth French: HTML page and empty-row ZIP both rejected before put.
    f_bad = u2_base.sync_kenneth_french(REPO, store, fetch=lambda _u: html_error, now=t1)
    assert f_bad.written == []
    assert len(f_bad.failed) == 5
    assert store.keys("raw/kenneth-french/") == []

    empty_zip = _make_zip("factors.CSV", "Header\n,Mkt-RF\n20200102,-99.99\n")
    f_empty = u2_base.sync_kenneth_french(REPO, store, fetch=lambda _u: empty_zip, now=t1)
    assert f_empty.written == []
    assert len(f_empty.failed) == 5

    good_zip = _make_zip("factors.CSV", "Header\n,Mkt-RF\n20200102,0.50\n")
    f_ok = u2_base.sync_kenneth_french(REPO, store, fetch=lambda _u: good_zip, now=t2)
    assert len(f_ok.written) == 5
    assert f_ok.failed == []


def test_builders_isolate_corrupt_raw_objects_and_cli_exits_nonzero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B2 builder isolation: one corrupt object fails cleanly without halting sibling builds."""
    store = storage.LocalStore(tmp_path)
    store.put("raw/us-treasury/ust-par-yield-curve/2024.csv", b"<!DOCTYPE html>oops")
    store.put("raw/us-treasury/ust-par-yield-curve/2025.csv", b"Date,10 Yr\n01/02/2025,4.55\n")
    store.put("raw/kenneth-french/ff-5-factors-daily/20261129_bad.zip", b"not-a-zip")
    store.put(
        "raw/kenneth-french/ff-5-factors-daily/20261130_ok.zip",
        _make_zip("factors.CSV", "Header\n,Mkt-RF\n20200102,0.50\n"),
    )

    rc = cli.main(["data", "build-u2-base", "--local", str(tmp_path), "--source", "all"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "[us-treasury] 新建分块 1 个" in out
    assert "[us-treasury] 失败 1 项" in out
    assert "[kenneth-french] 新建分块 1 个" in out
    assert "[kenneth-french] 失败 1 项" in out


def test_duplicate_identical_deduped_but_conflicting_values_raise() -> None:
    """C2 regression: identical duplicates deduplicate; conflicting values on same key raise."""
    same_csv = b"Date,10 Yr\n01/02/2024,3.95\n01/02/2024,3.950\n"
    df = u2_base.parse_treasury_csv(same_csv)
    assert df.height == 1
    assert df["value"].item() == pytest.approx(0.0395, abs=1e-12)

    conflict_csv = b"Date,10 Yr\n01/02/2024,3.95\n01/02/2024,4.10\n"
    with pytest.raises(ValueError, match="冲突值"):
        u2_base.parse_treasury_csv(conflict_csv)

    same_zip = _make_zip("factors.CSV", "Header\n,Mkt-RF\n19260701,0.10\n19260701,0.100\n")
    fdf = u2_base.parse_french_zip(same_zip)
    assert fdf.height == 1
    assert fdf["value"].item() == pytest.approx(0.001, abs=1e-12)

    conflict_zip = _make_zip("factors.CSV", "Header\n,Mkt-RF\n19260701,0.10\n19260701,0.25\n")
    with pytest.raises(ValueError, match="冲突值"):
        u2_base.parse_french_zip(conflict_zip)


def test_treasury_revised_forward_value_advances_knowable_time(tmp_path: Path) -> None:
    """Round-9 S1: a revised forward observation must take the revision's capture timestamp."""
    store = storage.LocalStore(tmp_path)
    stage = {"mode": "dec15"}

    def fake_fetch(_url: str) -> bytes:
        if stage["mode"] == "dec15":
            return b"Date,2 Yr,10 Yr\n12/14/2026,3.80,4.10\n"
        if stage["mode"] == "dec16":
            return b"Date,2 Yr,10 Yr\n12/14/2026,3.80,4.20\n"
        return b"Date,2 Yr,10 Yr\n12/14/2026,3.80,4.20\n12/31/2026,3.85,4.25\n"

    t_dec15 = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    t_dec16 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    t_jan05 = datetime(2027, 1, 5, 12, 0, tzinfo=UTC)

    u2_base.sync_us_treasury(
        REPO, store, fetch=fake_fetch, now=t_dec15, start_year=2026, end_year=2026
    )
    stage["mode"] = "dec16"
    u2_base.sync_us_treasury(
        REPO, store, fetch=fake_fetch, now=t_dec16, start_year=2026, end_year=2026
    )
    stage["mode"] = "jan05"
    u2_base.sync_us_treasury(
        REPO, store, fetch=fake_fetch, now=t_jan05, start_year=2026, end_year=2026
    )

    rep = u2_base.build_us_treasury(store)
    assert rep.parts == 3
    assert not rep.failed
    df = pl.read_parquet(
        io.BytesIO(store.get("datasets/us-treasury/ust-par-yield-curve/v1/2026.r01.parquet"))
    )
    # Unchanged 2 Yr keeps Dec 15 capture time.
    kt_2y = df.filter((pl.col("date") == date(2026, 12, 14)) & (pl.col("series") == "2 Yr"))[
        "knowable_time"
    ].item()
    assert kt_2y == t_dec15
    # Revised 10 Yr (4.10 -> 4.20 on Dec 16) MUST advance to Dec 16 (not Dec 15, not Jan 5).
    row_10y = df.filter((pl.col("date") == date(2026, 12, 14)) & (pl.col("series") == "10 Yr"))
    assert row_10y["value"].item() == pytest.approx(0.0420, abs=1e-12)
    assert row_10y["knowable_time"].item() == t_dec16


def test_missing_or_corrupt_manifest_fails_closed_for_forward_dates(tmp_path: Path) -> None:
    """Round-9 S2: missing fetched_at on forward dates and corrupt manifest lines fail closed."""
    store = storage.LocalStore(tmp_path)
    # Raw forward Treasury snapshot without any manifest record -> MUST fail closed (0 parts).
    store.put(
        "raw/us-treasury/ust-par-yield-curve/2026_asof_20261220.csv",
        b"Date,10 Yr\n12/15/2026,4.55\n",
    )
    rep_missing = u2_base.build_us_treasury(store)
    assert rep_missing.parts == 0
    assert any("缺少清单抓取时间" in err for err in rep_missing.failed)

    # Corrupt manifest lines (bad JSON & missing fetched_at) MUST be reported, never skipped.
    store.put(
        "manifests/us-treasury/20261220T000000Z.jsonl",
        b'{not-json\n{"key": "raw/us-treasury/ust-par-yield-curve/2026_asof_20261220.csv"}\n',
    )
    rep_corrupt = u2_base.build_us_treasury(store)
    assert rep_corrupt.parts == 0
    assert any("清单格式错误" in err for err in rep_corrupt.failed)
    assert any("清单缺少 key 或 fetched_at" in err for err in rep_corrupt.failed)

    # Same fail-closed protection for forward Kenneth French snapshot missing manifest fetched_at.
    store.put(
        "raw/kenneth-french/ff-5-factors-daily/20261220_ff.zip",
        _make_zip("factors.CSV", "Header\n,Mkt-RF\n20261215,0.40\n"),
    )
    rep_french = u2_base.build_kenneth_french(store)
    assert rep_french.parts == 0
    assert any("缺少清单抓取时间" in err for err in rep_french.failed)


def test_cli_sync_u2_base_dry_run_and_build_empty(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = cli.main(
        [
            "data",
            "sync-u2-base",
            "--repo",
            str(REPO),
            "--local",
            str(tmp_path),
            "--source",
            "all",
            "--start-year",
            "2025",
            "--end-year",
            "2026",
            "--dry-run",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "[us-treasury] 计划同步 6 个对象" in out
    assert "[kenneth-french] 计划同步 5 个对象" in out
    assert "[fed-h15] 计划同步 1 个对象" in out

    rc2 = cli.main(["data", "build-u2-base", "--local", str(tmp_path), "--source", "all"])
    assert rc2 == 0


def _sample_fed_h15_csv(body_lines: list[str]) -> bytes:
    header = [
        '"Series Description","Market yield 3M CMT","Market yield 10Y CMT"',
        "Unit:,Percent:_Per_Year,Percent:_Per_Year",
        "Multiplier:,1,1",
        "Currency:,NA,NA",
        "Unique Identifier:,H15/H15/RIFLGFCM03_N.B,H15/H15/RIFLGFCY10_N.B",
        "Time Period,RIFLGFCM03_N.B,RIFLGFCY10_N.B",
    ]
    return ("\n".join(header + body_lines) + "\n").encode("utf-8")


def test_parse_fed_h15_csv_metadata_lag_and_validation() -> None:
    raw = _sample_fed_h15_csv(
        [
            "1962-01-02,ND,4.06",
            "1979-10-05,ND,9.62",  # Friday -> Monday pub -> Tuesday 00:00Z
            "2015-12-29,0.23,2.32",  # Tue -> Wed pub -> 2015-12-31 00:00Z (in exploration)
            "2015-12-30,0.21,2.31",  # Wed -> Thu pub -> 2016-01-01 00:00Z (outside)
            "2015-12-31,0.16,2.27",  # Thu -> 2016-01-02 00:00Z (outside exploration)
            "2015-12-29,0.230,2.320",  # Identical duplicate -> deduped cleanly
        ]
    )
    df = u2_base.parse_fed_h15_csv(raw)
    assert df.columns == ["date", "series", "value", "knowable_time"]
    # 1962-01-02 (1) + 1979-10-05 (1) + 2015-12-29 (2) + 2015-12-30 (2) + 2015-12-31 (2) = 8 rows.
    assert df.height == 8

    row_62 = df.filter((pl.col("date") == date(1962, 1, 2)) & (pl.col("series") == "10 Yr"))
    assert row_62["value"].item() == pytest.approx(0.0406, abs=1e-12)
    assert row_62["knowable_time"].item() == datetime(1962, 1, 4, 0, 0, tzinfo=UTC)

    row_fri = df.filter((pl.col("date") == date(1979, 10, 5)) & (pl.col("series") == "10 Yr"))
    assert row_fri["knowable_time"].item() == datetime(1979, 10, 9, 0, 0, tzinfo=UTC)

    # Boundary: 2015-12-29 <= 2015-12-31T23:59:59Z, while 2015-12-30 & 12-31 are >= 2016-01-01.
    exp_limit = datetime(2015, 12, 31, 23, 59, 59, tzinfo=UTC)
    kt_29 = df.filter((pl.col("date") == date(2015, 12, 29)) & (pl.col("series") == "10 Yr"))[
        "knowable_time"
    ].item()
    kt_30 = df.filter((pl.col("date") == date(2015, 12, 30)) & (pl.col("series") == "10 Yr"))[
        "knowable_time"
    ].item()
    kt_31 = df.filter((pl.col("date") == date(2015, 12, 31)) & (pl.col("series") == "10 Yr"))[
        "knowable_time"
    ].item()
    assert kt_29 <= exp_limit
    assert kt_30 > exp_limit
    assert kt_31 > exp_limit

    # Forward date >= 2026-12-01 takes max(rule_time, fetched_at) and fails closed if missing.
    fwd_raw = _sample_fed_h15_csv(["2026-12-09,4.25,4.15"])
    seen = datetime(2026, 12, 11, 8, 5, tzinfo=UTC)
    df_fwd = u2_base.parse_fed_h15_csv(fwd_raw, fetched_at=seen, require_forward_seen=True)
    assert df_fwd["knowable_time"].unique().to_list() == [seen]
    with pytest.raises(ValueError, match="缺少清单抓取时间"):
        u2_base.parse_fed_h15_csv(fwd_raw, fetched_at=None, require_forward_seen=True)

    # Validation failures: missing header, unit/mult, bad unit/mult, missing 10 Yr, conflict.
    with pytest.raises(ValueError, match="Time Period"):
        u2_base.parse_fed_h15_csv(b"<html>403 Forbidden</html>")
    with pytest.raises(ValueError, match="Unit 或 Multiplier"):
        u2_base.parse_fed_h15_csv(b"Time Period,RIFLGFCY10_N.B\n1962-01-02,4.06\n")
    with pytest.raises(ValueError, match="单位异常"):
        u2_base.parse_fed_h15_csv(
            b"Unit:,Basis_Points\nMultiplier:,1\nTime Period,RIFLGFCY10_N.B\n1962-01-02,406\n"
        )
    with pytest.raises(ValueError, match="乘数异常"):
        u2_base.parse_fed_h15_csv(
            b"Unit:,Percent:_Per_Year\nMultiplier:,100\n"
            b"Time Period,RIFLGFCY10_N.B\n1962-01-02,4.06\n"
        )
    with pytest.raises(ValueError, match=r"RIFLGFCY10_N\.B"):
        u2_base.parse_fed_h15_csv(
            b"Unit:,Percent:_Per_Year\nMultiplier:,1\nTime Period,RIFLGFCM03_N.B\n1982-01-04,11.5\n"
        )
    conflict_raw = _sample_fed_h15_csv(["1962-01-02,ND,4.06", "1962-01-02,ND,4.25"])
    with pytest.raises(ValueError, match="冲突值"):
        u2_base.parse_fed_h15_csv(conflict_raw)


def test_sync_and_build_fed_h15_append_only_dedup_and_user_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store = storage.LocalStore(tmp_path)
    t1 = datetime(2026, 12, 11, 8, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 12, 8, 0, tzinfo=UTC)
    t3 = datetime(2026, 12, 13, 8, 0, tzinfo=UTC)

    # Bad HTML response and empty-row CSV must be rejected BEFORE putting anything into store.
    bad = u2_base.sync_fed_h15(REPO, store, fetch=lambda _u: b"<html>403</html>", now=t1)
    assert bad.written == [] and len(bad.failed) == 1
    assert store.keys("raw/fed-h15/") == []

    empty_csv = _sample_fed_h15_csv(["1962-01-02,ND,ND"])
    bad_empty = u2_base.sync_fed_h15(REPO, store, fetch=lambda _u: empty_csv, now=t1)
    assert bad_empty.written == [] and len(bad_empty.failed) == 1

    # Valid sync -> writes raw CSV + manifest; unchanged re-sync on t2 skips via SHA-256.
    csv_v1 = _sample_fed_h15_csv(["1962-01-02,ND,4.06", "2026-12-09,4.25,4.15"])
    r1 = u2_base.sync_fed_h15(REPO, store, fetch=lambda _u: csv_v1, now=t1)
    assert r1.written == ["raw/fed-h15/h15-cmt-daily/20261211_H15_CMT_daily.csv"]
    assert r1.manifest is not None and not r1.failed

    r2 = u2_base.sync_fed_h15(REPO, store, fetch=lambda _u: csv_v1, now=t2)
    assert r2.written == [] and r2.skipped_unchanged == 1

    # Updated CSV on t3 writes new dated file; room cap blocks oversized write cleanly.
    csv_v2 = _sample_fed_h15_csv(
        ["1962-01-02,ND,4.06", "2026-12-09,4.25,4.15", "2026-12-10,4.24,4.18"]
    )
    r_cap = u2_base.sync_fed_h15(REPO, store, fetch=lambda _u: csv_v2, now=t3, room=10)
    assert len(r_cap.capped) == 1 and r_cap.written == []

    r3 = u2_base.sync_fed_h15(REPO, store, fetch=lambda _u: csv_v2, now=t3)
    assert r3.written == ["raw/fed-h15/h15-cmt-daily/20261213_H15_CMT_daily.csv"]

    # Build Parquet tables -> snapshot_20261211.r01 & snapshot_20261213.r01; idempotent rerun.
    rc = cli.main(["data", "build-u2-base", "--local", str(tmp_path), "--source", "fed-h15"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "[fed-h15] 新建分块 2 个" in out
    pq_key = "datasets/fed-h15/h15-cmt-daily/v1/snapshot_20261213.r01.parquet"
    assert store.exists(pq_key)
    assert store.exists(pq_key.removesuffix(".parquet") + ".sha256.json")
    assert store.exists(pq_key.removesuffix(".parquet") + ".inputs.json")
    df = pl.read_parquet(io.BytesIO(store.get(pq_key)))
    assert df.height == 5
    fwd_kt = df.filter((pl.col("date") == date(2026, 12, 10)) & (pl.col("series") == "10 Yr"))[
        "knowable_time"
    ].item()
    assert fwd_kt == t3

    rep_again = u2_base.build_fed_h15(store)
    assert rep_again.parts == 0 and not rep_again.failed

    # Forward raw snapshot lacking manifest fetched_at MUST fail closed on build.
    store.put("raw/fed-h15/h15-cmt-daily/20261215_H15_CMT_daily.csv", csv_v2)
    rep_fail = u2_base.build_fed_h15(store)
    assert rep_fail.parts == 0
    assert any("缺少清单抓取时间" in err for err in rep_fail.failed)

    # Verify fed_http_get sends explicit User-Agent header (avoiding federalreserve.gov 403).
    captured: list[object] = []

    class _FakeResp:
        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self) -> bytes:
            return b"ok"

    def _fake_urlopen(req: object, timeout: float = 60) -> _FakeResp:
        captured.append((req, timeout))
        return _FakeResp()

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    assert u2_base.fed_http_get("https://www.federalreserve.gov/test.csv") == b"ok"
    req_obj, _ = captured[0]
    assert req_obj.get_header("User-agent") == u2_base.FED_H15_USER_AGENT
    assert "https://github.com/zhihong1357/self-quant-pro" in u2_base.FED_H15_USER_AGENT


def test_build_fed_h15_treasury_10y_overlap_guard(tmp_path: Path) -> None:
    """Model B Round-38 §2.2: build_fed_h15 fails closed when 10 Yr diverges from US Treasury."""
    t_sync = datetime(2026, 12, 11, 8, 0, tzinfo=UTC)

    def _seed_treasury(store: storage.LocalStore) -> None:
        ust_csv = (
            b"Date,10 Yr\n"
            b"01/02/2015,2.12\n"
            b"01/05/2015,2.04\n"
            b"01/06/2015,1.97\n"
            b"01/07/2015,1.96\n"
            b"01/08/2015,2.03\n"
        )
        store.put("raw/us-treasury/ust-par-yield-curve/2015.csv", ust_csv)
        rep_ust = u2_base.build_us_treasury(store)
        assert rep_ust.parts == 1 and not rep_ust.failed

    # 1) Within threshold (<= 0.5 bps median, <= 5.0 bps max) -> build succeeds.
    s_ok = storage.LocalStore(tmp_path / "ok")
    _seed_treasury(s_ok)
    ok_csv = _sample_fed_h15_csv(
        [
            "2015-01-02,0.02,2.120",
            "2015-01-05,0.03,2.044",  # +0.4 bps
            "2015-01-06,0.03,1.970",
            "2015-01-07,0.03,1.960",
            "2015-01-08,0.03,2.030",
        ]
    )
    u2_base.sync_fed_h15(REPO, s_ok, fetch=lambda _u: ok_csv, now=t_sync)
    rep_ok = u2_base.build_fed_h15(s_ok)
    assert rep_ok.parts == 1 and not rep_ok.failed

    # 2) Systematic median offset (+1.0 bps > 0.5 bps) -> build fails closed, 0 Parquet written.
    s_med = storage.LocalStore(tmp_path / "bad_med")
    _seed_treasury(s_med)
    bad_med_csv = _sample_fed_h15_csv(
        [
            "2015-01-02,0.02,2.130",
            "2015-01-05,0.03,2.050",
            "2015-01-06,0.03,1.980",
            "2015-01-07,0.03,1.970",
            "2015-01-08,0.03,2.040",
        ]
    )
    u2_base.sync_fed_h15(REPO, s_med, fetch=lambda _u: bad_med_csv, now=t_sync)
    rep_med = u2_base.build_fed_h15(s_med)
    assert rep_med.parts == 0 and len(rep_med.failed) == 1
    assert "重叠校验未通过" in rep_med.failed[0]
    assert "2.13" not in rep_med.failed[0]  # Rule 3: no raw market values in logs/errors
    assert s_med.keys("datasets/fed-h15/") == []

    # 3) Single outlier (+8.0 bps > 5.0 bps max, even though median is 0.0 bps) -> fails closed.
    s_max = storage.LocalStore(tmp_path / "bad_max")
    _seed_treasury(s_max)
    bad_max_csv = _sample_fed_h15_csv(
        [
            "2015-01-02,0.02,2.120",
            "2015-01-05,0.03,2.040",
            "2015-01-06,0.03,2.050",  # +8.0 bps spike
            "2015-01-07,0.03,1.960",
            "2015-01-08,0.03,2.030",
        ]
    )
    u2_base.sync_fed_h15(REPO, s_max, fetch=lambda _u: bad_max_csv, now=t_sync)
    rep_max = u2_base.build_fed_h15(s_max)
    assert rep_max.parts == 0 and len(rep_max.failed) == 1
    assert "重叠校验未通过" in rep_max.failed[0]
    assert s_max.keys("datasets/fed-h15/") == []

    # 4) Overlapping date span with 0 common dates (date misalignment) -> fails closed.
    s_mis = storage.LocalStore(tmp_path / "bad_dates")
    _seed_treasury(s_mis)
    bad_dates_csv = _sample_fed_h15_csv(["2015-01-03,0.02,2.120", "2015-01-04,0.02,2.040"])
    u2_base.sync_fed_h15(REPO, s_mis, fetch=lambda _u: bad_dates_csv, now=t_sync)
    rep_mis = u2_base.build_fed_h15(s_mis)
    assert rep_mis.parts == 0 and len(rep_mis.failed) == 1
    assert "共同交易日为 0" in rep_mis.failed[0]
    assert s_mis.keys("datasets/fed-h15/") == []


def test_u2_base_sync_workflow_includes_fed_h15() -> None:
    wf = (REPO / ".github/workflows/u2-base-sync.yml").read_text(encoding="utf-8")
    assert "- fed-h15" in wf
    assert 'cron: "47 2 * * 3"' in wf
    assert 'elif [ "$SCHEDULE" = "47 2 * * 3" ]; then' in wf
    assert 'src="fed-h15"' in wf
    assert "all|us-treasury|kenneth-french|fed-h15)" in wf
