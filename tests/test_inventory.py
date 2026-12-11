"""Tests for read-only metadata-only private bucket coverage inventory (`inventory.py`)."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sqp import cli, storage
from sqp.data import gen1, inventory

REPO = Path(__file__).resolve().parents[1]


def _git_commit(repo: Path, rel_path: str, content: str, iso_date: str) -> None:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_AUTHOR_DATE": iso_date,
        "GIT_COMMITTER_DATE": iso_date,
    }
    subprocess.run(["git", "-C", str(repo), "add", rel_path], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "--quiet", "-m", f"add {iso_date}"],
        check=True,
        env=env,
    )


def _create_gen1_bundle_in_store(tmp_path: Path, store: storage.LocalStore) -> None:
    """Create a realistic synthetic Gen1 git repo (3 commits across 4 days -> 1 missing day)."""
    clones = tmp_path / "clones"
    fakeout = clones / "fakeout-backtest"
    fakeout.mkdir(parents=True)
    subprocess.run(["git", "-C", str(fakeout), "init", "--quiet", "-b", "main"], check=True)
    # Deliberate sentinel number inside CSV to verify inventory NEVER leaks payload values.
    _git_commit(fakeout, "data/gex/2026-11-25.csv", "gex_val\n987654321\n", "2026-11-25T12:00:00Z")
    _git_commit(fakeout, "data/gex/2026-11-26.csv", "gex_val\n987654321\n", "2026-11-26T12:00:00Z")
    # Skip 2026-11-27 -> 1 missing calendar day between Nov 25 and Nov 28.
    _git_commit(fakeout, "data/gex/2026-11-28.csv", "gex_val\n987654321\n", "2026-11-28T12:00:00Z")

    branch = gen1.Branch(
        repo="zhihong1357/fakeout-backtest",
        branch="main",
        paths=("data/gex",),
        stale_after_days=3,
    )
    gen1.import_branches(
        [branch],
        clones,
        store,
        run_id="20261129T000000Z",
        room=10**9,
        now=datetime(2026, 11, 29, 0, 0, tzinfo=UTC),
    )


def test_inventory_vision_tokyo_gen1_u2_and_zero_leakage(tmp_path: Path) -> None:
    store = storage.LocalStore(tmp_path / "bucket")

    # 1. Binance Vision monthly tables: 2026-08, 2026-10 (missing 2026-09, 2026-11 not ready).
    store.put("datasets/binance-vision/um-klines-1h/v1/2026-08.r01.inputs.json", b"{}")
    store.put("datasets/binance-vision/um-klines-1h/v1/2026-10.r01.inputs.json", b"{}")
    # Uncommitted parquet (without inputs.json) must NOT count as ready.
    store.put("datasets/binance-vision/um-klines-1h/v1/2026-11.r01.parquet", b"PQ")

    # 2. Tokyo 30m recorder windows with a deliberate 6-hour gap.
    store.put(
        "raw/binance-api/um/open-interest-30m/20261126T00Z_20261127T00Z.jsonl.gz", b"gz1" * 10
    )
    store.put(
        "raw/binance-api/um/open-interest-30m/20261127T06Z_20261128T00Z.jsonl.gz", b"gz2" * 10
    )

    # 3. Gen1 Deribit GEX git bundle.
    _create_gen1_bundle_in_store(tmp_path, store)

    # 4. U2 zero-cost base source artifacts (US Treasury + Fed H.15).
    store.put("raw/us-treasury/ust-par-yield-curve/2025.csv", b"Date,10 Yr\n01/02/2025,4.5\n")
    store.put("datasets/us-treasury/ust-par-yield-curve/v1/2025.r01.inputs.json", b"{}")
    store.put("raw/fed-h15/h15-cmt-daily/20261211_h15_cmt_daily.csv", b"Time Period\n")
    store.put("datasets/fed-h15/h15-cmt-daily/v1/snapshot_20261211.r01.inputs.json", b"{}")

    inv = inventory.inspect_bucket(
        REPO,
        store,
        limit_bytes=4_500_000_000,
        check_month="2026-11",
        inspect_gen1_dates=True,
        now=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
    )

    # Vision checks.
    assert len(inv.vision) == 1
    v = inv.vision[0]
    assert v.dataset == "um-klines-1h"
    assert v.earliest_month == "2026-08"
    assert v.latest_month == "2026-10"
    assert v.missing_months == ("2026-09",)
    assert v.check_month_ready is False

    # Tokyo checks: 24h + 18h = 42h covered, 1 gap of 6.0h, 36.0h stale, 0 anomalous.
    assert len(inv.tokyo) == 1
    t = inv.tokyo[0]
    assert t.dataset == "open-interest-30m"
    assert t.covered_hours == pytest.approx(42.0)
    assert t.stale_hours == pytest.approx(36.0)
    assert t.anomalous_windows == 0
    assert t.gap_count == 1
    assert t.total_gap_hours == pytest.approx(6.0)
    assert t.largest_gaps[0].start_utc == "2026-11-27T00:00Z"
    assert t.largest_gaps[0].end_utc == "2026-11-27T06:00Z"

    # Gen1 Deribit GEX date coverage: Nov 25, 26, 28 -> 3 unique dates, 1 missing calendar day.
    assert len(inv.gen1) == 1
    g = inv.gen1[0]
    assert g.name == "fakeout-backtest/main"
    assert g.bundles == 1
    assert g.earliest_date == "2026-11-25"
    assert g.latest_date == "2026-11-28"
    assert g.unique_dates == 3
    assert g.missing_calendar_days == 1

    # U2 base checks (both us-treasury and fed-h15).
    assert len(inv.u2_base) == 2
    by_u2 = {(u.source, u.dataset): u for u in inv.u2_base}
    assert by_u2[("us-treasury", "ust-par-yield-curve")].raw_objects == 1
    assert by_u2[("us-treasury", "ust-par-yield-curve")].built_buckets == 1
    assert by_u2[("fed-h15", "h15-cmt-daily")].raw_objects == 1
    assert by_u2[("fed-h15", "h15-cmt-daily")].built_buckets == 1

    # Zero leakage of sentinel payload value anywhere in text or JSON output.
    rendered = inventory.format_inventory(inv)
    as_json = json.dumps(inv.to_dict())
    assert "987654321" not in rendered
    assert "987654321" not in as_json
    assert "美联储 H.15" in rendered
    assert "fed-h15/h15-cmt-daily" in rendered
    assert "目标月 2026-11：未到齐" in rendered
    assert "距今 36.0 小时" in rendered
    assert "缺 1 天" in rendered


def test_inventory_c1_c2_c3_hardening(tmp_path: Path) -> None:
    """Verify Model B PR #36 C1 (git option injection), C2 (anomalous windows), C3 (stale_hours)."""
    store = storage.LocalStore(tmp_path / "bucket")

    # C2 + C3: mix of valid, reversed, and zero-length Tokyo windows.
    store.put("raw/binance-api/um/funding-rate/20261128T00Z_20261128T12Z.jsonl.gz", b"ok")
    store.put("raw/binance-api/um/funding-rate/20261128T18Z_20261128T12Z.jsonl.gz", b"rev")
    store.put("raw/binance-api/um/funding-rate/20261128T12Z_20261128T12Z.jsonl.gz", b"zero")
    # Dataset containing ONLY an anomalous window reports stale_hours=None and anomalous_windows=1.
    store.put("raw/binance-api/um/klines-30m/20261128T10Z_20261128T10Z.jsonl.gz", b"only-zero")

    now = datetime(2026, 11, 29, 0, 30, tzinfo=UTC)
    inv = inventory.inspect_bucket(REPO, store, limit_bytes=4_500_000_000, now=now)
    by_ds = {t.dataset: t for t in inv.tokyo}

    fr = by_ds["funding-rate"]
    assert fr.objects == 3
    assert fr.covered_hours == pytest.approx(12.0)
    assert fr.anomalous_windows == 2
    assert fr.stale_hours == pytest.approx(12.5)

    kl = by_ds["klines-30m"]
    assert kl.objects == 1
    assert kl.covered_hours == pytest.approx(0.0)
    assert kl.anomalous_windows == 1
    assert kl.stale_hours is None

    rendered = inventory.format_inventory(inv)
    assert "异常窗口 2 个" in rendered
    assert "距今 12.5 小时" in rendered
    assert "异常窗口 1 个" in rendered

    # C1: git log option injection via malicious manifest `tip` MUST be rejected before subprocess.
    _create_gen1_bundle_in_store(tmp_path, store)
    bundles = [k for k in store.keys("raw/gen1/") if k.endswith(".bundle")]
    assert len(bundles) == 1
    for bad_tip in ("--output=/tmp/should_not_exist", "-n1", "not-a-sha", "A" * 40):
        with pytest.raises(ValueError, match="非法的 git 提交哈希"):
            inventory._inspect_bundle_commit_dates(store, bundles, bad_tip, ("data/gex",))
    assert not Path("/tmp/should_not_exist").exists()


def test_cli_data_inventory_text_and_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = storage.LocalStore(tmp_path)
    store.put("datasets/binance-vision/um-klines-1h/v1/2026-11.r01.inputs.json", b"{}")

    rc = cli.main(
        [
            "data",
            "inventory",
            "--repo",
            str(REPO),
            "--local",
            str(tmp_path),
            "--check-month",
            "2026-11",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "目标月 2026-11：已就绪" in out

    rc_json = cli.main(
        [
            "data",
            "inventory",
            "--repo",
            str(REPO),
            "--local",
            str(tmp_path),
            "--check-month",
            "2026-11",
            "--json",
        ]
    )
    assert rc_json == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["vision"][0]["check_month_ready"] is True
