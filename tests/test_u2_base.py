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
    assert row["knowable_time"].item() == datetime(2024, 1, 2, 23, 0, 0, tzinfo=UTC)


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

    # Room cap stops writes cleanly without corrupting store.
    tiny = storage.LocalStore(tmp_path / "tiny")
    capped = u2_base.sync_kenneth_french(REPO, tiny, fetch=fake_fetch, now=t1, room=10)
    assert len(capped.written) == 0
    assert len(capped.capped) == 5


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

    rc2 = cli.main(["data", "build-u2-base", "--local", str(tmp_path), "--source", "all"])
    assert rc2 == 0
