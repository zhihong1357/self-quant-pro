"""Tests for G5 U1 shadow runner, daily delisting risk control, objective settlement rule,
orderbook spread/depth measurement, Vision bookDepth cross-checks, and pinned bootstrap."""

from __future__ import annotations

import importlib.util
import io
import json
import math
import os
import re
import subprocess
import sys
import urllib.request
import zipfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import polars as pl
import pytest

from sqp.data import binance_api as api
from sqp.research.engine import TIME
from sqp.research.studies import h0009_capacity_admission
from sqp.shadow import u1_h0009 as sh
from sqp.storage import LocalStore

ROOT = Path(__file__).resolve().parents[1]
SHA40 = "a" * 40


def _shadow_bootstrap():
    path = ROOT / "scripts/shadow/bootstrap.py"
    spec = importlib.util.spec_from_file_location("shadow_bootstrap", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_zip_with_comment(filename: str, content: bytes, comment: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(filename, content)
        zf.comment = comment
    return buf.getvalue()


def _put_chained_shadow_day(store: LocalStore, rec: dict[str, object]) -> dict[str, object]:
    """Write a daily shadow record with a real SHA-256 hash chained to the previous day."""
    day_keys = sorted(k for k in store.keys(sh.SHADOW_DAYS_PREFIX) if sh._DAY_KEY.match(k))
    prev_hash = sh.GENESIS_HASH
    if day_keys:
        prev_rec = json.loads(store.get(day_keys[-1]))
        prev_hash = str(prev_rec["hash"])
    body = {k: v for k, v in rec.items() if k != "hash"}
    body["prev_hash"] = prev_hash
    body["hash"] = sh.canonical_record_hash(body)
    store.put(
        f"{sh.SHADOW_DAYS_PREFIX}{body['day']}.json",
        json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8"),
    )
    return body


def test_h0009_rebalance_schedule_is_wednesdays_exact():
    # 2020-01-01 was a Wednesday; 2026-12-02 and 2026-12-09 are Wednesdays.
    assert sh.is_h0009_rebalance_day(date(2020, 1, 1))
    assert not sh.is_h0009_rebalance_day(date(2020, 1, 2))
    assert sh.is_h0009_rebalance_day(date(2026, 12, 2))
    assert sh.is_h0009_rebalance_day(date(2026, 12, 9))
    assert not sh.is_h0009_rebalance_day(date(2026, 12, 8))
    assert not sh.is_h0009_rebalance_day(date(2026, 12, 10))


def test_combine_30m_to_1h_exact_and_drops_incomplete_hours():
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    rows = [
        # Complete hour 00:00 (two 30m bars)
        (
            "AAAUSDT",
            t0,
            t0 + timedelta(minutes=29, seconds=59, milliseconds=999),
            100.0,
            105.0,
            99.0,
            102.0,
            10.0,
            1010.0,
        ),
        (
            "AAAUSDT",
            t0 + timedelta(minutes=30),
            t0 + timedelta(minutes=59, seconds=59, milliseconds=999),
            102.0,
            108.0,
            101.0,
            106.0,
            20.0,
            2090.0,
        ),
        # Incomplete hour 01:00 (only :00 bar present -> MUST be dropped)
        (
            "AAAUSDT",
            t0 + timedelta(hours=1),
            t0 + timedelta(hours=1, minutes=29, seconds=59, milliseconds=999),
            106.0,
            107.0,
            105.0,
            106.5,
            5.0,
            530.0,
        ),
    ]
    df30 = pl.DataFrame(
        rows,
        orient="row",
        schema={
            "symbol": pl.String,
            "open_time": TIME,
            "close_time": TIME,
            "open": pl.Float64,
            "high": pl.Float64,
            "low": pl.Float64,
            "close": pl.Float64,
            "volume": pl.Float64,
            "quote_volume": pl.Float64,
        },
    )
    h1 = sh.combine_30m_to_1h_klines(df30)
    assert h1.height == 1
    row = h1.row(0, named=True)
    assert row["open"] == 100.0
    assert row["high"] == 108.0
    assert row["low"] == 99.0
    assert row["close"] == 106.0
    assert math.isclose(row["volume"], 30.0)
    assert math.isclose(row["quote_volume"], 3100.0)
    assert row["knowable_time"] == t0 + timedelta(hours=1)


def test_parse_book_ticker_and_orderbook_depth_exact_sweep_math():
    bt_body = json.dumps(
        [
            {
                "symbol": "AAAUSDT",
                "bidPrice": "99.98",
                "bidQty": "100",
                "askPrice": "100.02",
                "askQty": "100",
                "time": 1700000000000,
            },
            {
                "symbol": "CROSSEDUSDT",
                "bidPrice": "101.0",
                "bidQty": "10",
                "askPrice": "100.0",
                "askQty": "10",
                "time": 1700000000000,
            },
        ]
    ).encode()
    quotes = sh.parse_book_ticker(bt_body, fetched_at="2026-12-09T00:05:00Z")
    assert quotes["AAAUSDT"].valid
    assert math.isclose(quotes["AAAUSDT"].mid_price, 100.0, abs_tol=1e-9)
    # Half-spread: 10000 * (100.02 - 99.98) / (100.02 + 99.98) = 2.0 bps exact
    assert math.isclose(quotes["AAAUSDT"].half_spread_bps, 2.0, abs_tol=1e-9)
    assert not quotes["CROSSEDUSDT"].valid
    assert quotes["CROSSEDUSDT"].half_spread_bps is None

    # Orderbook with $5k at top level (±2 bps) and $20k at second level (±6 bps); total depth $25k.
    depth_body = json.dumps(
        {
            "E": 1700000000000,
            "bids": [["99.98", "50.010002"], ["99.94", "200.120072"]],
            "asks": [["100.02", "49.990002"], ["100.06", "199.880072"]],
        }
    ).encode()
    snap = sh.parse_orderbook_depth("AAAUSDT", depth_body, fetched_at="2026-12-09T00:05:00Z")
    assert math.isclose(snap.top_half_spread_bps, 2.0, abs_tol=1e-6)
    # $1,000 fills entirely on top level -> 2.0 bps exact
    assert math.isclose(snap.sweep_half_spread_bps["1000"], 2.0, abs_tol=1e-4)
    # $10,000 fills $5k at 2 bps and $5k at 6 bps -> ~4.0 bps
    assert snap.sweep_half_spread_bps["10000"] is not None
    assert 3.9 < snap.sweep_half_spread_bps["10000"] < 4.1
    # $100,000 exceeds total $25k top-20 depth -> None (explicitly unfillable in top 20!)
    assert snap.sweep_half_spread_bps["100000"] is None


def test_objective_exchange_settlement_rule_closes_zero_volume_loophole():
    """Model B Round-26 §2 #2: zero volume WITHOUT objective exchange evidence stays ordinary."""
    assert sh.classify_exit_execution(0.0, objective_evidence=None) == "ordinary_trade"
    assert (
        sh.classify_exit_execution(0.0, objective_evidence=sh.ObjectiveExchangeEvidence())
        == "ordinary_trade"
    )
    # Blank strings do NOT qualify as verified evidence
    assert (
        sh.classify_exit_execution(
            0.0,
            objective_evidence=sh.ObjectiveExchangeEvidence(
                status_non_trading="   ", delisting_announcement_ref=""
            ),
        )
        == "ordinary_trade"
    )
    # Positive volume ALWAYS stays ordinary_trade even with exchange event!
    ev_delist = sh.ObjectiveExchangeEvidence(status_non_trading="DELIVERING")
    assert sh.classify_exit_execution(50_000.0, objective_evidence=ev_delist) == "ordinary_trade"

    # Zero volume + ANY of the 4 verified objective exchange evidences -> exchange_settlement
    for ev in (
        sh.ObjectiveExchangeEvidence(status_non_trading="DELIVERING"),
        sh.ObjectiveExchangeEvidence(delivery_date_reached=True),
        sh.ObjectiveExchangeEvidence(delisting_announcement_ref="binance-notice-2026-12"),
        sh.ObjectiveExchangeEvidence(vision_archive_last_date="2026-12-08"),
    ):
        assert sh.classify_exit_execution(0.0, objective_evidence=ev) == "exchange_settlement"


def test_daily_delisting_risk_covers_all_six_triggers_and_zero_lookahead():
    as_of = datetime(2026, 12, 10, 0, 5, tzinfo=UTC)
    as_of_ms = int(as_of.timestamp() * 1000)
    contracts = {
        "HEALTHYUSDT": sh.ContractStatus("HEALTHYUSDT", "TRADING", delivery_date_ms=4133404800000),
        "DELIVERINGUSDT": sh.ContractStatus(
            "DELIVERINGUSDT", "PRE_DELIVERING", delivery_date_ms=4133404800000
        ),
        "SOON72HUSDT": sh.ContractStatus(
            "SOON72HUSDT", "TRADING", delivery_date_ms=as_of_ms + 36 * 3_600_000
        ),
        "NOTICEDUSDT": sh.ContractStatus("NOTICEDUSDT", "TRADING", delivery_date_ms=4133404800000),
        "LOWMEDUSDT": sh.ContractStatus("LOWMEDUSDT", "TRADING", delivery_date_ms=4133404800000),
        "COLLAPSE3DUSDT": sh.ContractStatus(
            "COLLAPSE3DUSDT", "TRADING", delivery_date_ms=4133404800000
        ),
    }
    # Complete UTC days strictly before 2026-12-10: Dec 7, 8, 9.
    # Also plant a future day (Dec 10) with $0 volume on HEALTHYUSDT to prove ZERO lookahead!
    vol_rows = []
    for sym in contracts:
        for d_off, vol in ((3, 2_000_000.0), (2, 2_000_000.0), (1, 2_000_000.0)):
            v = 100_000.0 if sym == "COLLAPSE3DUSDT" else vol
            vol_rows.append((sym, datetime(2026, 12, 10 - d_off, tzinfo=UTC), v))
    vol_rows.append(("HEALTHYUSDT", datetime(2026, 12, 10, tzinfo=UTC), 0.0))  # same-day ignored
    daily_vol = pl.DataFrame(
        vol_rows, orient="row", schema={"symbol": pl.String, "day": TIME, "volume": pl.Float64}
    )
    lagged_med = {
        "HEALTHYUSDT": 5_000_000.0,
        "DELIVERINGUSDT": 5_000_000.0,
        "SOON72HUSDT": 5_000_000.0,
        "NOTICEDUSDT": 5_000_000.0,
        "LOWMEDUSDT": 900_000.0,  # < $1M
        "COLLAPSE3DUSDT": 3_000_000.0,  # 30d median still high, but last 3d collapsed < $500k!
        "MISSINGUSDT": 5_000_000.0,
    }
    alerts = sh.evaluate_daily_delisting_risk(
        list(lagged_med),
        as_of_utc=as_of,
        contracts=contracts,
        daily_quote_volume=daily_vol,
        lagged_median_30d=lagged_med,
        external_delisting_notices={"NOTICEDUSDT"},
    )
    by_sym = {a.symbol: a for a in alerts}
    assert "HEALTHYUSDT" not in by_sym  # year-2100 deliveryDate & same-day $0 vol NOT triggered
    assert "missing_from_exchange_info" in by_sym["MISSINGUSDT"].triggers
    assert by_sym["MISSINGUSDT"].has_objective_exchange_evidence
    assert "status_non_trading" in by_sym["DELIVERINGUSDT"].triggers
    assert by_sym["DELIVERINGUSDT"].has_objective_exchange_evidence
    assert "delivery_within_buffer" in by_sym["SOON72HUSDT"].triggers
    assert by_sym["SOON72HUSDT"].has_objective_exchange_evidence
    assert "delisting_notice" in by_sym["NOTICEDUSDT"].triggers
    assert by_sym["NOTICEDUSDT"].has_objective_exchange_evidence
    assert "median_30d_volume_below_min" in by_sym["LOWMEDUSDT"].triggers
    assert not by_sym[
        "LOWMEDUSDT"
    ].has_objective_exchange_evidence  # liquidity only -> NOT settlement
    assert "consecutive_3d_low_volume" in by_sym["COLLAPSE3DUSDT"].triggers
    assert not by_sym["COLLAPSE3DUSDT"].has_objective_exchange_evidence


def test_frozen_t0006_weights_parity_with_h0009_study_to_1e12():
    """Verify shadow `compute_h0009_frozen_weights` matches `h0009_capacity_admission` exactly."""
    # Build 35 days of hourly klines + 8h funding for 36 contracts ending at 2026-12-09 00:01Z.
    rebalance = datetime(2026, 12, 9, 0, 1, tzinfo=UTC)
    start = datetime(2026, 11, 3, 0, 0, tzinfo=UTC)
    n_syms = 36
    syms = [f"S{i:02d}USDT" for i in range(n_syms)]

    k_rows = []
    f_rows = []
    cur = start
    while cur < datetime(2026, 12, 9, 0, 0, tzinfo=UTC):
        h_idx = int((cur - start).total_seconds() // 3600)
        for i, sym in enumerate(syms):
            base_p = 10.0 + i * 0.5
            osc = 1.0 + 0.005 * ((h_idx + i) % 3 - 1)
            c = base_p * osc
            qv = (1_500_000.0 + i * 400_000.0) / 24.0
            k_rows.append(
                (
                    sym,
                    cur,
                    cur + timedelta(minutes=59, milliseconds=999),
                    cur + timedelta(hours=1),
                    c,
                    c * 1.003,
                    c * 0.997,
                    c,
                    qv / c,
                    qv,
                )
            )
            if cur.hour in (0, 8, 16):
                rate = -0.0005 + i * 0.00004
                f_rows.append((sym, cur, cur, 8, rate))
        cur += timedelta(hours=1)
    # Add 2026-12-09 00:00Z settlement
    for i, sym in enumerate(syms):
        f_rows.append(
            (
                sym,
                datetime(2026, 12, 9, 0, 0, tzinfo=UTC),
                datetime(2026, 12, 9, 0, 0, tzinfo=UTC),
                8,
                -0.0005 + i * 0.00004,
            )
        )

    klines_1h = pl.DataFrame(
        k_rows,
        orient="row",
        schema={
            "symbol": pl.String,
            "open_time": TIME,
            "close_time": TIME,
            "knowable_time": TIME,
            "open": pl.Float64,
            "high": pl.Float64,
            "low": pl.Float64,
            "close": pl.Float64,
            "volume": pl.Float64,
            "quote_volume": pl.Float64,
        },
    )
    funding = pl.DataFrame(
        f_rows,
        orient="row",
        schema={
            "symbol": pl.String,
            "calc_time": TIME,
            "knowable_time": TIME,
            "funding_interval_hours": pl.Int64,
            "funding_rate": pl.Float64,
        },
    )

    shadow_w = sh.compute_h0009_frozen_weights(klines_1h, funding, rebalance)
    assert len(shadow_w) > 0
    assert math.isclose(sum(abs(w) for w in shadow_w.values()), 1.0, abs_tol=1e-12)
    assert math.isclose(sum(shadow_w.values()), 0.0, abs_tol=1e-12)

    # Compare against h0009_capacity_admission exact pipeline at the same timestamp!
    bars = h0009_capacity_admission.valid_bars(klines_1h)
    times = [rebalance, rebalance + timedelta(hours=168)]
    prices = h0009_capacity_admission.prices_at(bars, times, max_staleness=timedelta(hours=1))
    liq = h0009_capacity_admission.liquidity_table(
        h0009_capacity_admission.daily_volume(bars), 30, 20
    )
    spread = h0009_capacity_admission.half_spread_table(bars, 30, 20)
    thirds = h0009_capacity_admission.eligible_thirds(prices, liq, spread, 1_000_000.0)
    small = thirds.filter((pl.col("third") <= 2) & (pl.col("time") == rebalance))
    tradable = prices.join(small, on=["symbol", "time"], how="semi")
    sig = h0009_capacity_admission.funding_signal(funding, times, window=timedelta(hours=168))
    ref_df = h0009_capacity_admission.quantile_weights(
        sig, tradable, groups=5, long="low", min_names=20
    ).filter(pl.col("time") == rebalance)
    ref_w = {str(r["symbol"]): float(r["weight"]) for r in ref_df.iter_rows(named=True)}

    assert set(shadow_w) == set(ref_w)
    for sym in ref_w:
        assert math.isclose(shadow_w[sym], ref_w[sym], abs_tol=1e-12)


def test_dual_track_shadow_midweek_early_exit_preserves_frozen_track_and_hash_chain():
    """End-to-end 3-day dual-track step: rebalance -> mid-week delisting -> mid-week low-vol."""
    day1 = datetime(2026, 12, 9, 0, 5, tzinfo=UTC)  # Wednesday rebalance
    day2 = datetime(2026, 12, 10, 0, 5, tzinfo=UTC)  # Thursday delisting event on L1
    day3 = datetime(2026, 12, 11, 0, 5, tzinfo=UTC)  # Friday zero-vol WITHOUT event on S1

    signal = {"L1": 0.25, "L2": 0.25, "S1": -0.25, "S2": -0.25}
    contracts_d1 = {
        s: sh.ContractStatus(s, "TRADING", delivery_date_ms=4133404800000) for s in signal
    }
    vol_d1 = pl.DataFrame(
        [(s, datetime(2026, 12, 8 - k, tzinfo=UTC), 3_000_000.0) for s in signal for k in range(3)],
        orient="row",
        schema={"symbol": pl.String, "day": TIME, "volume": pl.Float64},
    )
    med_d1 = {s: 3_000_000.0 for s in signal}
    prices_d1 = {"L1": 100.0, "L2": 100.0, "S1": 100.0, "S2": 100.0}
    quotes_d1 = {
        s: sh.BookQuote(s, 99.98, 100.0, 100.02, 100.0, 100.0, 2.0, 9998.0, 10002.0, 1, "t", True)
        for s in signal
    }
    depths_d1 = {
        s: sh.DepthSnapshot(
            s,
            "2026-12-09T00:05:00Z",
            99.98,
            100.02,
            100.0,
            2.0,
            50_000.0,
            50_000.0,
            20,
            20,
            {"1000": 2.0, "10000": 3.5, "100000": None},
        )
        for s in signal
    }

    r1 = sh.step_dual_track_shadow(
        None,
        as_of_utc=day1,
        is_rebalance_day=True,
        code_commit=SHA40,
        frozen_signal_weights=signal,
        contracts=contracts_d1,
        daily_quote_volume=vol_d1,
        lagged_median_30d=med_d1,
        curr_prices=prices_d1,
        settled_funding={},
        book_tickers=quotes_d1,
        depth_snapshots=depths_d1,
        input_manifests={"raw/a": "1" * 64},
    )
    assert r1["prev_hash"] == sh.GENESIS_HASH
    assert r1["frozen_t0006"]["weights"] == signal
    assert r1["risk_controlled"]["weights"] == signal

    # Day 2: L1 enters DELIVERING with zero lagged & yesterday volume -> exchange_settlement!
    contracts_d2 = dict(contracts_d1)
    contracts_d2["L1"] = sh.ContractStatus("L1", "DELIVERING", delivery_date_ms=4133404800000)
    vol_d2 = pl.DataFrame(
        [
            (s, datetime(2026, 12, 9 - k, tzinfo=UTC), 0.0 if s == "L1" else 3_000_000.0)
            for s in signal
            for k in range(3)
        ],
        orient="row",
        schema={"symbol": pl.String, "day": TIME, "volume": pl.Float64},
    )
    med_d2 = {"L1": 0.0, "L2": 3_000_000.0, "S1": 3_000_000.0, "S2": 3_000_000.0}
    r2 = sh.step_dual_track_shadow(
        r1,
        as_of_utc=day2,
        is_rebalance_day=False,
        code_commit=SHA40,
        frozen_signal_weights={},
        contracts=contracts_d2,
        daily_quote_volume=vol_d2,
        lagged_median_30d=med_d2,
        curr_prices={"L1": 90.0, "L2": 101.0, "S1": 99.0, "S2": 100.0},
        settled_funding={"L1": 0.001, "L2": 0.001, "S1": -0.001, "S2": -0.001},
        book_tickers=quotes_d1,
        depth_snapshots={"L1": depths_d1["L1"]},
        input_manifests={"raw/b": "2" * 64},
    )
    # Frozen track STILL holds L1 unchanged (zero mid-week trades)!
    assert "L1" in r2["frozen_t0006"]["weights"]
    assert r2["frozen_t0006"]["trades"] == []
    # Risk-controlled track IMMEDIATELY exited L1 as verified exchange_settlement!
    assert "L1" not in r2["risk_controlled"]["weights"]
    assert len(r2["risk_controlled"]["trades"]) == 1
    assert r2["risk_controlled"]["trades"][0]["symbol"] == "L1"
    assert r2["risk_controlled"]["trades"][0]["execution_class"] == "exchange_settlement"
    assert r2["risk_controlled"]["exchange_settlement_count"] == 1

    # Day 3: S1 drops to $0 volume for 3 days while STILL TRADING (no objective exchange event)
    # -> Risk-controlled MUST exit S1 early, AND execution_class MUST stay ordinary_trade!
    vol_d3 = pl.DataFrame(
        [
            (s, datetime(2026, 12, 10 - k, tzinfo=UTC), 0.0 if s in ("L1", "S1") else 3_000_000.0)
            for s in signal
            for k in range(3)
        ],
        orient="row",
        schema={"symbol": pl.String, "day": TIME, "volume": pl.Float64},
    )
    med_d3 = {"L1": 0.0, "L2": 3_000_000.0, "S1": 0.0, "S2": 3_000_000.0}
    r3 = sh.step_dual_track_shadow(
        r2,
        as_of_utc=day3,
        is_rebalance_day=False,
        code_commit=SHA40,
        frozen_signal_weights={},
        contracts=contracts_d2,
        daily_quote_volume=vol_d3,
        lagged_median_30d=med_d3,
        curr_prices={"L1": 90.0, "L2": 102.0, "S1": 98.0, "S2": 100.0},
        settled_funding={},
        book_tickers=quotes_d1,
        depth_snapshots={"S1": depths_d1["S1"]},
        input_manifests={"raw/c": "3" * 64},
    )
    assert "S1" in r3["frozen_t0006"]["weights"]
    assert "S1" not in r3["risk_controlled"]["weights"]
    assert len(r3["risk_controlled"]["trades"]) == 1
    assert r3["risk_controlled"]["trades"][0]["symbol"] == "S1"
    # Round-26 §2 #2 invariant: ZERO volume without objective exchange event -> ordinary_trade!
    assert r3["risk_controlled"]["trades"][0]["execution_class"] == "ordinary_trade"
    assert r3["risk_controlled"]["exchange_settlement_count"] == 0

    # Hash chain verification passes intact, and fails closed on any tamper
    sh.verify_shadow_chain([r1, r2, r3])
    tampered = json.loads(json.dumps(r2))
    tampered["frozen_t0006"]["equity_index"] = 999.0
    with pytest.raises(ValueError, match="内容哈希不符"):
        sh.verify_shadow_chain([r1, tampered, r3])


def test_run_daily_shadow_end_to_end_and_vision_depth_cross_check(tmp_path: Path):
    store = LocalStore(tmp_path)
    # Wednesday 2026-12-09 00:05 UTC
    now_dt = datetime(2026, 12, 9, 0, 5, tzinfo=UTC)
    now_ms = int(now_dt.timestamp() * 1000)
    n_syms = 30
    syms = [f"C{i:02d}USDT" for i in range(n_syms)]

    # Fake public Binance endpoint serving 30 USDT perpetuals with realistic 30m klines & funding.
    def fake_get(path: str, params: dict) -> api.Reply:
        assert path in api.PATHS
        if path == "/fapi/v1/time":
            return api.Reply(200, json.dumps({"serverTime": now_ms}).encode(), {})
        if path == "/fapi/v1/exchangeInfo":
            rows = [
                {
                    "symbol": s,
                    "contractType": "PERPETUAL",
                    "quoteAsset": "USDT",
                    "status": "TRADING",
                    "deliveryDate": 4133404800000,
                }
                for s in syms
            ]
            return api.Reply(200, json.dumps({"symbols": rows}).encode(), {})
        if path == "/fapi/v1/ticker/bookTicker":
            rows = [
                {
                    "symbol": s,
                    "bidPrice": "99.98",
                    "bidQty": "100",
                    "askPrice": "100.02",
                    "askQty": "100",
                    "time": now_ms,
                }
                for s in syms
            ]
            return api.Reply(200, json.dumps(rows).encode(), {})
        if path == "/fapi/v1/depth":
            body = {
                "E": now_ms,
                # Covers ±1% around mid=100.0 (bid <= 99.0, ask >= 101.0);
                # ±1% notional = 99.98*200 + 99.50*300 = 49,846 (bid), 50,154 (ask).
                "bids": [["99.98", "200"], ["99.50", "300"], ["98.90", "50"]],
                "asks": [["100.02", "200"], ["100.50", "300"], ["101.10", "50"]],
            }
            return api.Reply(200, json.dumps(body).encode(), {})
        if path == "/fapi/v1/klines":
            sym = params["symbol"]
            idx = syms.index(sym)
            step = api.HOUR_MS // 2
            start, end, limit = params["startTime"], params["endTime"], params["limit"]
            first = -(-start // step) * step
            bars = []
            t = first
            while t <= end and len(bars) < limit:
                p = 100.0 + 0.1 * ((t // step + idx) % 3 - 1)
                qv = (2_000_000.0 + idx * 300_000.0) / 48.0
                bars.append(
                    [
                        t,
                        str(p),
                        str(p * 1.002),
                        str(p * 0.998),
                        str(p),
                        str(qv / p),
                        t + step - 1,
                        str(qv),
                    ]
                )
                t += step
            return api.Reply(200, json.dumps(bars).encode(), {})
        assert path == "/fapi/v1/fundingRate"
        start, end = params["startTime"], params["endTime"]
        first = -(-start // (8 * api.HOUR_MS)) * (8 * api.HOUR_MS)
        rows = []
        t = first
        while t <= end:
            for idx, s in enumerate(syms):
                rows.append(
                    {"symbol": s, "fundingTime": t, "fundingRate": f"{-0.0004 + idx * 0.00003:.6f}"}
                )
            t += 8 * api.HOUR_MS
        return api.Reply(200, json.dumps(rows[: params["limit"]]).encode(), {})

    client = api.Client(fake_get, sleep=lambda _: None, clock=lambda: 0.0)
    summary = sh.run_daily_shadow(
        client, store, now_ms=now_ms, limit_bytes=10**12, code_commit=SHA40
    )
    assert summary.day == "2026-12-09"
    assert summary.is_rebalance_day
    assert summary.frozen_holdings > 0
    assert summary.risk_controlled_holdings == summary.frozen_holdings
    assert summary.depth_symbols_recorded == summary.frozen_holdings
    assert not summary.already_existed

    # Second call on the same day is strictly idempotent (create-only, never overwrites).
    again = sh.run_daily_shadow(client, store, now_ms=now_ms, limit_bytes=10**12, code_commit=SHA40)
    assert again.already_existed
    assert again.record_hash == summary.record_hash

    # Cross-verify Tokyo depth snapshots against mock Binance Vision daily bookDepth zips.
    rec = json.loads(store.get(summary.record_key))
    held_syms = sorted(rec["orderbook_depths"])
    assert held_syms

    def fake_vision_fetch(url: str) -> bytes:
        # Make first symbol ok (bookDepth 2 min gap + ±1% depth ratio ~1.0, aggTrades BBO exact),
        # second symbol stale (45 min gap), rest missing.
        if "/aggTrades/" in url:
            if f"/{held_syms[0]}/" in url:
                agg_csv = (
                    f"agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
                    f"1,100.02,1.0,1,1,{now_ms + 100},false\n"
                    f"2,99.98,1.0,2,2,{now_ms + 200},true\n"
                ).encode()
                return _make_zip_with_comment("agg.csv", agg_csv, b"")
            raise OSError("404 not found")
        if f"/{held_syms[0]}/" in url:
            csv_txt = (
                b"timestamp,percentage,depth,notional\n"
                b"2026-12-09 00:07:00,-1,500,50000\n"
                b"2026-12-09 00:07:00,1,520,52000\n"
            )
            return _make_zip_with_comment("depth.csv", csv_txt, b"")
        if len(held_syms) > 1 and f"/{held_syms[1]}/" in url:
            csv_txt = (
                b"timestamp,percentage,depth,notional\n"
                b"2026-12-09 00:50:00,-1,500,50000\n"
                b"2026-12-09 00:50:00,1,520,52000\n"
            )
            return _make_zip_with_comment("depth.csv", csv_txt, b"")
        raise OSError("404 not found")

    outcome = sh.verify_shadow_day_against_vision(
        store,
        "2026-12-09",
        fetch=fake_vision_fetch,
        max_time_gap_minutes=15.0,
        code_commit=SHA40,
    )
    assert outcome.code_commit == SHA40
    assert outcome.written is True
    by_sym = {c.symbol: c for c in outcome.depth_checks}
    assert by_sym[held_syms[0]].status == "ok"
    assert by_sym[held_syms[0]].vision_bid_1pct_notional_usd == 50000.0
    assert by_sym[held_syms[0]].tokyo_bid_1pct_depth_usd == 49846.0
    assert by_sym[held_syms[0]].bid_1pct_ratio is not None
    assert 0.5 <= by_sym[held_syms[0]].bid_1pct_ratio <= 2.0
    assert by_sym[held_syms[0]].ask_1pct_ratio is not None
    assert 0.5 <= by_sym[held_syms[0]].ask_1pct_ratio <= 2.0
    if len(held_syms) > 1:
        assert by_sym[held_syms[1]].status == "stale_timestamp"
    if len(held_syms) > 2:
        assert by_sym[held_syms[2]].status == "missing_vision_archive"
    bbo_by_sym = {c.symbol: c for c in outcome.bbo_checks}
    assert bbo_by_sym[held_syms[0]].status == "ok"
    assert store.exists(outcome.out_key)


def test_shadow_bootstrap_fails_closed_without_pinned_commit():
    """Rule 10: G5 bootstrap MUST refuse floating main or mismatched archive commit."""
    boot = _shadow_bootstrap()
    with pytest.raises(ValueError, match="SQP_DEPLOY_COMMIT"):
        boot.pinned_commit({})
    with pytest.raises(ValueError, match="SQP_DEPLOY_COMMIT"):
        boot.pinned_commit({"SQP_DEPLOY_COMMIT": "main"})
    with pytest.raises(ValueError, match="SQP_DEPLOY_COMMIT"):
        boot.pinned_commit({"SQP_DEPLOY_COMMIT": "A" * 40})  # uppercase rejected
    assert boot.pinned_commit({"SQP_DEPLOY_COMMIT": SHA40}) == SHA40

    good_zip = zipfile.ZipFile(
        io.BytesIO(_make_zip_with_comment("repo/README.md", b"x", SHA40.encode()))
    )
    assert boot.verify_archive_commit(good_zip, SHA40) == SHA40

    bad_zip = zipfile.ZipFile(
        io.BytesIO(_make_zip_with_comment("repo/README.md", b"x", ("b" * 40).encode()))
    )
    with pytest.raises(ValueError, match="提交号与已审批提交不符"):
        boot.verify_archive_commit(bad_zip, SHA40)


def test_setup_shadow_script_pins_bootstrap_to_deploy_commit_and_isolates_prod_attr(monkeypatch):
    """Rule 10 & Round-27 B1/N1: inline Cloud Run loader must pin SQP_DEPLOY_COMMIT (never /main/)
    and OIDC provider must isolate production via dedicated attribute.sqp_prod_env."""
    script_path = ROOT / "scripts/gcp/setup-shadow-u1.sh"
    text = script_path.read_text(encoding="utf-8")

    # Extract exact bash definitions from setup-shadow-u1.sh.
    m_prefix = re.search(r'^readonly BOOTSTRAP_PREFIX="([^"]+)"$', text, re.M)
    m_suffix = re.search(r'^readonly BOOTSTRAP_SUFFIX="([^"]+)"$', text, re.M)
    m_code = re.search(r'^readonly CODE="([^"]+)"$', text, re.M)
    m_mapping = re.search(r'^readonly PROD_MAPPING="([^"]+)"$', text, re.M)
    m_member = re.search(r'^readonly PROD_MEMBER="([^"]+)"$', text, re.M)
    assert m_prefix and m_suffix and m_code and m_mapping and m_member

    expanded_code = (
        m_code.group(1)
        .replace("${BOOTSTRAP_PREFIX}", m_prefix.group(1))
        .replace("${BOOTSTRAP_SUFFIX}", m_suffix.group(1))
    )
    # B1 static invariants: zero floating /main/, gcloud ^|^ delimiter safe, SQP_DEPLOY_COMMIT used.
    assert "/main/" not in expanded_code
    assert "/main/" not in m_prefix.group(1)
    assert "/main/" not in m_suffix.group(1)
    assert "SQP_DEPLOY_COMMIT" in expanded_code
    assert "|" not in expanded_code
    assert '--args="^|^-c|${CODE}"' in text

    # N1 static invariants: dedicated attribute mapped only on prod provider and matched in member.
    assert "attribute.sqp_prod_env=assertion.environment" in m_mapping.group(1)
    assert "/attribute.sqp_prod_env/production" in m_member.group(1)

    # B1 runtime fail-closed tests via real Python subprocess.
    base_env = {k: v for k, v in os.environ.items() if k != "SQP_DEPLOY_COMMIT"}
    for bad_val in (None, "", "main", "A" * 40, "1234567"):
        env = dict(base_env)
        if bad_val is not None:
            env["SQP_DEPLOY_COMMIT"] = bad_val
        res = subprocess.run(
            [sys.executable, "-c", expanded_code],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode != 0
        assert "missing or invalid SQP_DEPLOY_COMMIT" in res.stderr

    # B1 runtime positive test: valid 40-char lowercase SHA fetches pinned commit URL only.
    fetched_urls: list[str] = []

    class _FakeResp:
        def read(self) -> bytes:
            return b"PINNED_BOOTSTRAP_RAN = True\n"

    def _fake_urlopen(url: str):
        fetched_urls.append(url)
        return _FakeResp()

    monkeypatch.setenv("SQP_DEPLOY_COMMIT", SHA40)
    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    ns: dict[str, object] = {}
    exec(expanded_code, ns)
    assert fetched_urls == [
        f"https://raw.githubusercontent.com/zhihong1357/self-quant-pro/{SHA40}/scripts/shadow/bootstrap.py"
    ]
    assert ns.get("PINNED_BOOTSTRAP_RAN") is True


def test_verify_depth_against_vision_numeric_1pct_consistency(tmp_path: Path, monkeypatch, capsys):
    """Round-27 B2-B & Round-28 N6: verify all 7 depth statuses and CLI exit codes."""
    from dataclasses import asdict

    from sqp import cli

    fetched_at = "2026-12-09T00:05:00Z"

    def _snap(sym: str, bids: list[list[str]], asks: list[list[str]]) -> sh.DepthSnapshot:
        body = json.dumps({"E": 1700000000000, "bids": bids, "asks": asks}).encode()
        return sh.parse_orderbook_depth(sym, body, fetched_at=fetched_at)

    # Mid = 100.0 for all synthetic books -> ±1% band is [99.0, 101.0].
    # 1. OKUSDT: covers ±1% (98.9..101.1), bid ±1% = 40,000, ask ±1% = 60,000 -> ratios 0.8 & 1.2.
    ok_snap = _snap(
        "OKUSDT",
        [["100.0", "400"], ["98.9", "10"]],
        [["100.0", "600"], ["101.1", "10"]],
    )
    assert ok_snap.covers_bid_1pct and ok_snap.covers_ask_1pct
    assert ok_snap.bid_depth_1pct_usd == 40000.0
    assert ok_snap.ask_depth_1pct_usd == 60000.0

    # 2. THINUSDT: tight top-20 spans 99.95..100.05 (inside ±1%), depth ~40k <= 50k*2 -> bound_ok.
    thin_snap = _snap(
        "THINUSDT",
        [["99.98", "200"], ["99.95", "200"]],
        [["100.02", "200"], ["100.05", "200"]],
    )
    assert not thin_snap.covers_bid_1pct and not thin_snap.covers_ask_1pct

    # 3. ONESIDEUSDT: bids cover ±1% (ratio 1.0), asks stop at 100.2 (ratio 1.0 <= 2) -> bound_ok.
    oneside_snap = _snap(
        "ONESIDEUSDT",
        [["100.0", "500"], ["98.9", "10"]],
        [["100.0", "500"], ["100.2", "10"]],
    )
    assert oneside_snap.covers_bid_1pct and not oneside_snap.covers_ask_1pct

    # 3b. ONESIDELOWUSDT: bids cover ±1% with ratio 0.2 (< 0.5), asks uncovered -> depth_mismatch.
    oneside_low_snap = _snap(
        "ONESIDELOWUSDT",
        [["100.0", "100"], ["98.9", "10"]],
        [["100.0", "200"], ["100.2", "10"]],
    )

    # 3c. LEGACYUSDT: missing ±1% depth fields (legacy or invalid book) -> levels_insufficient.
    legacy_snap = sh.DepthSnapshot(
        symbol="LEGACYUSDT",
        fetched_at=fetched_at,
        best_bid=99.98,
        best_ask=100.02,
        mid_price=100.0,
        top_half_spread_bps=2.0,
        bid_depth_usd=40000.0,
        ask_depth_usd=40000.0,
        levels_bid=20,
        levels_ask=20,
        sweep_half_spread_bps={"1000": 2.0, "10000": 2.5, "100000": None},
    )

    # 4. LOWMISMATCHUSDT: covers ±1%, bid ±1% = 10,000 vs Vision 50,000 -> ratio 0.2 (< 0.5).
    low_snap = _snap(
        "LOWMISMATCHUSDT",
        [["100.0", "100"], ["98.9", "10"]],
        [["100.0", "500"], ["101.1", "10"]],
    )

    # 5. HIGHMISMATCHUSDT: covers ±1%, ask ±1% = 150,000 vs Vision 50,000 -> ratio 3.0 (> 2.0).
    high_snap = _snap(
        "HIGHMISMATCHUSDT",
        [["100.0", "500"], ["98.9", "10"]],
        [["100.0", "1500"], ["101.1", "10"]],
    )

    # 6. STALEUSDT, NOBANDUSDT, MISSUSDT: cover ±1% with matching depth to isolate other statuses.
    stale_snap = _snap(
        "STALEUSDT",
        [["100.0", "500"], ["98.9", "10"]],
        [["100.0", "500"], ["101.1", "10"]],
    )
    noband_snap = _snap(
        "NOBANDUSDT",
        [["100.0", "500"], ["98.9", "10"]],
        [["100.0", "500"], ["101.1", "10"]],
    )
    miss_snap = _snap(
        "MISSUSDT",
        [["100.0", "500"], ["98.9", "10"]],
        [["100.0", "500"], ["101.1", "10"]],
    )

    good_csv = (
        b"timestamp,percentage,depth,notional\n"
        b"2026-12-09 00:06:00,-1,500,50000\n"
        b"2026-12-09 00:06:00,1,500,50000\n"
    )
    stale_csv = (
        b"timestamp,percentage,depth,notional\n"
        b"2026-12-09 00:35:00,-1,500,50000\n"
        b"2026-12-09 00:35:00,1,500,50000\n"
    )
    noband_csv = (
        b"timestamp,percentage,depth,notional\n"
        b"2026-12-09 00:06:00,-2,500,50000\n"
        b"2026-12-09 00:06:00,2,500,50000\n"
    )

    checks = sh.verify_depth_against_vision(
        {
            "OKUSDT": ok_snap,
            "THINUSDT": thin_snap,
            "ONESIDEUSDT": oneside_snap,
            "ONESIDELOWUSDT": oneside_low_snap,
            "LEGACYUSDT": legacy_snap,
            "LOWMISMATCHUSDT": low_snap,
            "HIGHMISMATCHUSDT": high_snap,
            "STALEUSDT": stale_snap,
            "NOBANDUSDT": noband_snap,
            "MISSUSDT": miss_snap,
        },
        {
            "OKUSDT": good_csv,
            "THINUSDT": good_csv,
            "ONESIDEUSDT": good_csv,
            "ONESIDELOWUSDT": good_csv,
            "LEGACYUSDT": good_csv,
            "LOWMISMATCHUSDT": good_csv,
            "HIGHMISMATCHUSDT": good_csv,
            "STALEUSDT": stale_csv,
            "NOBANDUSDT": noband_csv,
            "MISSUSDT": None,
        },
        day_str="2026-12-09",
        max_time_gap_minutes=15.0,
    )
    by_sym = {c.symbol: c for c in checks}
    assert by_sym["OKUSDT"].status == "ok"
    assert by_sym["OKUSDT"].bid_1pct_ratio == 0.8
    assert by_sym["OKUSDT"].ask_1pct_ratio == 1.2
    assert by_sym["THINUSDT"].status == "bound_ok"
    assert by_sym["THINUSDT"].bid_1pct_ratio is not None
    assert by_sym["THINUSDT"].bid_1pct_ratio <= 2.0
    assert by_sym["ONESIDEUSDT"].status == "bound_ok"
    assert by_sym["ONESIDELOWUSDT"].status == "depth_mismatch"
    assert by_sym["LEGACYUSDT"].status == "levels_insufficient"
    assert by_sym["LEGACYUSDT"].bid_1pct_ratio is None
    assert by_sym["LOWMISMATCHUSDT"].status == "depth_mismatch"
    assert by_sym["LOWMISMATCHUSDT"].bid_1pct_ratio == 0.2
    assert by_sym["HIGHMISMATCHUSDT"].status == "depth_mismatch"
    assert by_sym["HIGHMISMATCHUSDT"].ask_1pct_ratio == 3.0
    assert by_sym["STALEUSDT"].status == "stale_timestamp"
    assert by_sym["NOBANDUSDT"].status == "parse_error"
    assert by_sym["MISSUSDT"].status == "missing_vision_archive"

    # CLI exit codes: ok + bound_ok passes (0); depth_mismatch fails (1).
    store = LocalStore(tmp_path)
    zip_ok = _make_zip_with_comment("bookDepth.csv", good_csv, b"")
    agg_100_zip = _make_zip_with_comment(
        "aggTrades.csv",
        (
            b"agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
            b"1,100.01,1.0,1,1,1700000000100,false\n"
            b"2,99.99,1.0,2,2,1700000000200,true\n"
        ),
        b"",
    )
    monkeypatch.setattr(
        sh.vision,
        "http_get",
        lambda url, **kw: agg_100_zip if "/aggTrades/" in url else zip_ok,
    )

    rec_info = {
        "day": "2026-12-09",
        "orderbook_depths": {"OKUSDT": asdict(ok_snap), "THINUSDT": asdict(thin_snap)},
    }
    _put_chained_shadow_day(store, rec_info)
    rc_info = cli.main(["shadow", "verify-depth", "--local", str(tmp_path), "--date", "2026-12-09"])
    out_info = capsys.readouterr().out
    assert rc_info == 0
    assert (
        "双边通过 1" in out_info and "单侧上界通过 1" in out_info and "深度偏差超限 0" in out_info
    )
    assert "双向通过 2" in out_info

    rec_bad = {
        "day": "2026-12-10",
        "orderbook_depths": {"LOWMISMATCHUSDT": asdict(low_snap)},
    }
    _put_chained_shadow_day(store, rec_bad)
    rc_bad = cli.main(["shadow", "verify-depth", "--local", str(tmp_path), "--date", "2026-12-10"])
    out_bad = capsys.readouterr().out
    assert rc_bad == 1
    assert "深度偏差超限 1" in out_bad
    for canary in ("10000", "50000", "40000", "60000"):
        assert canary not in out_bad and canary not in out_info


def test_n6_btc_20level_adversarial_probe_and_empty_pass_exit_code_2(
    tmp_path: Path, monkeypatch, capsys
):
    """Round-28 N6 & Round-29 N7 regression: BTC 20-level tight book -> bound_ok (0);
    1000x inflated -> depth_mismatch (1); missing archives -> exit 2; legacy/broken
    levels_insufficient -> exit 1 (N7); 0-symbol day -> exit 0; re-run appends .r01.json."""
    from dataclasses import asdict

    from sqp import cli

    fetched_at = "2026-12-09T00:05:00Z"
    # Model B Round-28 adversarial probe: BTC-like 20-level continuous book (0.10 tick = 0.011 bps,
    # total span 0.0022% << ±1%). Normal ~3.6M/side vs Vision ±1% = 150M; 1000x = 3.6B (24x).
    mid = 90_000.0
    bids_normal = [[f"{mid - 0.1 * (i + 1):.1f}", "2.0"] for i in range(20)]
    asks_normal = [[f"{mid + 0.1 * (i + 1):.1f}", "2.0"] for i in range(20)]
    # Deliberately scramble level order to verify parse_orderbook_depth explicitly sorts (R28 §6).
    bids_scrambled = list(reversed(bids_normal))
    asks_scrambled = list(reversed(asks_normal))
    btc_normal = sh.parse_orderbook_depth(
        "BTCUSDT",
        json.dumps({"E": 1700000000000, "bids": bids_scrambled, "asks": asks_scrambled}).encode(),
        fetched_at=fetched_at,
    )
    assert btc_normal.best_bid == 89999.9
    assert btc_normal.best_ask == 90000.1
    assert not btc_normal.covers_bid_1pct and not btc_normal.covers_ask_1pct
    assert btc_normal.bid_depth_1pct_usd is not None
    assert 3_500_000.0 < btc_normal.bid_depth_1pct_usd < 3_700_000.0

    bids_1000x = [[p, "2000.0"] for p, _ in bids_normal]
    asks_1000x = [[p, "2000.0"] for p, _ in asks_normal]
    btc_1000x = sh.parse_orderbook_depth(
        "BTCUSDT",
        json.dumps({"E": 1700000000000, "bids": bids_1000x, "asks": asks_1000x}).encode(),
        fetched_at=fetched_at,
    )
    assert not btc_1000x.covers_bid_1pct and not btc_1000x.covers_ask_1pct

    vision_btc_csv = (
        b"timestamp,percentage,depth,notional\n"
        b"2026-12-09 00:06:00,-1,1666.7,150000000\n"
        b"2026-12-09 00:06:00,1,1666.7,150000000\n"
    )
    vision_btc_zip = _make_zip_with_comment("BTCUSDT-bookDepth.csv", vision_btc_csv, b"")
    vision_btc_agg_zip = _make_zip_with_comment(
        "BTCUSDT-aggTrades.csv",
        (
            b"agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
            b"10,90000.1,0.5,10,10,1700000000100,false\n"
            b"11,89999.9,0.5,11,11,1700000000200,true\n"
        ),
        b"",
    )

    store = LocalStore(tmp_path)

    # Case 1: Normal BTC 20-level book -> bound_ok, CLI exit 0.
    _put_chained_shadow_day(
        store,
        {
            "day": "2026-12-09",
            "orderbook_depths": {"BTCUSDT": asdict(btc_normal)},
        },
    )
    # First run BEFORE Vision archives are published -> all missing -> CLI exit 2!
    monkeypatch.setattr(
        sh.vision, "http_get", lambda url, **kw: (_ for _ in ()).throw(OSError("404"))
    )
    rc_miss = cli.main(["shadow", "verify-depth", "--local", str(tmp_path), "--date", "2026-12-09"])
    out_miss = capsys.readouterr().out
    assert rc_miss == 2
    assert "不算通过" in out_miss
    assert store.exists(f"{sh.SHADOW_DEPTH_CHECKS_PREFIX}2026-12-09.json")

    # Re-run AFTER Vision archives are published -> bound_ok + BBO ok, exit 0, appended .r01.json!
    monkeypatch.setattr(
        sh.vision,
        "http_get",
        lambda url, **kw: vision_btc_agg_zip if "/aggTrades/" in url else vision_btc_zip,
    )
    rc_ok = cli.main(["shadow", "verify-depth", "--local", str(tmp_path), "--date", "2026-12-09"])
    out_ok = capsys.readouterr().out
    assert rc_ok == 0
    assert "单侧上界通过 1" in out_ok
    assert "双向通过 1" in out_ok
    r01_key = f"{sh.SHADOW_DEPTH_CHECKS_PREFIX}2026-12-09.r01.json"
    assert store.exists(r01_key)
    r01 = json.loads(store.get(r01_key))
    assert r01["bound_ok_count"] == 1
    assert r01["bbo_ok_count"] == 1
    assert r01["checks"][0]["status"] == "bound_ok"
    assert r01["bbo_checks"][0]["status"] == "ok"

    # Case 2: 1000x inflated BTC 20-level book (3.6B vs 150M = 24x) -> depth_mismatch, CLI exit 1!
    _put_chained_shadow_day(
        store,
        {
            "day": "2026-12-10",
            "orderbook_depths": {"BTCUSDT": asdict(btc_1000x)},
        },
    )
    rc_inflated = cli.main(
        ["shadow", "verify-depth", "--local", str(tmp_path), "--date", "2026-12-10"]
    )
    out_inflated = capsys.readouterr().out
    assert rc_inflated == 1
    assert "深度偏差超限 1" in out_inflated
    for canary in ("90000", "150000000", "3599"):
        assert canary not in out_inflated and canary not in out_ok

    # Case 3 (N7): levels_insufficient (missing ±1% fields / broken book) -> hard failure exit 1!
    legacy_rec = {
        "day": "2026-12-11",
        "orderbook_depths": {
            "BTCUSDT": {
                "symbol": "BTCUSDT",
                "fetched_at": fetched_at,
                "best_bid": 89999.9,
                "best_ask": 90000.1,
                "mid_price": 90000.0,
                "top_half_spread_bps": 0.01,
                "bid_depth_usd": 3600000.0,
                "ask_depth_usd": 3600000.0,
                "levels_bid": 20,
                "levels_ask": 20,
                "sweep_half_spread_bps": {"1000": 0.01},
                "event_time_ms": 1700000000000,
            }
        },
    }
    _put_chained_shadow_day(store, legacy_rec)
    rc_legacy = cli.main(
        ["shadow", "verify-depth", "--local", str(tmp_path), "--date", "2026-12-11"]
    )
    out_legacy = capsys.readouterr().out
    assert rc_legacy == 1
    assert "档位缺失 1" in out_legacy

    # Case 4: Non-rebalance day (0 symbols) still exits 0!
    empty_rec = {
        "day": "2026-12-12",
        "orderbook_depths": {},
    }
    _put_chained_shadow_day(store, empty_rec)
    rc_zero = cli.main(["shadow", "verify-depth", "--local", str(tmp_path), "--date", "2026-12-12"])
    assert rc_zero == 0


def test_r29_aggtrades_bbo_n7_partial_empty_and_n8_code_commit(tmp_path: Path, monkeypatch, capsys):
    """Round-29 N6(c) + N7 + N8 comprehensive adversarial regression test."""
    from dataclasses import asdict

    from sqp import cli

    fetched_at = "2026-12-09T00:05:00Z"
    e_ms = 1_765_238_700_000

    # 1. N6(c) streaming parser: early-stop past E+window+60s + microsecond normalization.
    agg_stream_csv = (
        f"agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
        f"1,89990.0,1.0,1,1,{e_ms - 5000},true\n"  # outside window
        # Same-ms sweep: id=2 hits best_ask 90000.1, id=3 walks to 90050.0 -> id=2 wins tie!
        f"2,90000.1,1.0,2,2,{e_ms},false\n"
        f"3,90050.0,5.0,3,3,{e_ms},false\n"
        # Microsecond timestamp inside window (best_bid 89999.9)
        f"4,89999.9,2.0,4,4,{(e_ms + 300) * 1000},true\n"
        f"5,91000.0,1.0,5,5,{e_ms + 70_000},false\n"  # triggers early stop (> E+window+60s)
        f"6,99999.0,1.0,6,6,{e_ms},false\n"  # trailing row after early-stop is never read
    ).encode()
    valid_n, win_rows = sh.extract_agg_trades_in_window(
        _make_zip_with_comment("agg.csv", agg_stream_csv, b""),
        center_ms=e_ms,
        window_ms=2_000,
    )
    assert valid_n == 5  # stopped on row 5, never read row 6
    assert [r.agg_trade_id for r in win_rows] == [2, 3, 4]

    # 2. N6(c) BBO checks: ok, collapsed spread, inflated spread, crossed/invalid BBO, one-sided,
    #    no_trades_in_window, missing_agg_archive, and parse_error.
    def _mk_snap(sym: str, bid: float | None, ask: float | None) -> sh.DepthSnapshot:
        mid = None if (bid is None or ask is None or bid > ask) else 0.5 * (bid + ask)
        half = (
            None
            if (bid is None or ask is None or bid > ask)
            else 10_000.0 * (ask - bid) / (ask + bid)
        )
        return sh.DepthSnapshot(
            symbol=sym,
            fetched_at=fetched_at,
            best_bid=bid,
            best_ask=ask,
            mid_price=mid,
            top_half_spread_bps=half,
            bid_depth_usd=100_000.0,
            ask_depth_usd=100_000.0,
            levels_bid=20,
            levels_ask=20,
            sweep_half_spread_bps={"1000": half},
            event_time_ms=e_ms,
            bid_depth_1pct_usd=100_000.0 if mid is not None else None,
            ask_depth_1pct_usd=100_000.0 if mid is not None else None,
            covers_bid_1pct=False,
            covers_ask_1pct=False,
        )

    wide_real_agg = (
        f"10,100.40,1.0,10,10,{e_ms + 100},false\n11,99.60,1.0,11,11,{e_ms + 200},true\n"
    ).encode()
    onesided_agg = f"12,90000.1,1.0,12,12,{e_ms + 50},false\n".encode()
    quiet_agg = f"13,90000.1,1.0,13,13,{e_ms - 10_000},false\n".encode()

    bbo_checks = sh.verify_bbo_against_agg_trades(
        {
            "OKBTC": _mk_snap("OKBTC", 89999.9, 90000.1),
            # Collapsed spread: real trades 99.60/100.40 (40 bps), Tokyo fakes 99.99/100.01
            "COLLAPSED": _mk_snap("COLLAPSED", 99.99, 100.01),
            # Inflated spread attack: real trades at 90000, Tokyo fakes 89640/90360 (±40 bps)
            "INFLATED": _mk_snap("INFLATED", 89640.0, 90360.0),
            # Crossed book with missing archive -> invalid_bbo FIRST (never hides behind missing!)
            "CROSSED": _mk_snap("CROSSED", 101.0, 99.0),
            "ONESIDED": _mk_snap("ONESIDED", 89999.9, 90000.1),
            "QUIET": _mk_snap("QUIET", 89999.9, 90000.1),
            "MISSING": _mk_snap("MISSING", 89999.9, 90000.1),
            "CORRUPT": _mk_snap("CORRUPT", 89999.9, 90000.1),
        },
        {
            "OKBTC": agg_stream_csv,
            "COLLAPSED": wide_real_agg,
            "INFLATED": agg_stream_csv,
            "CROSSED": None,
            "ONESIDED": onesided_agg,
            "QUIET": quiet_agg,
            "MISSING": None,
            "CORRUPT": b"PK\x03\x04not-a-valid-zip",
        },
        day_str="2026-12-09",
        window_ms=2_000,
        tolerance_bps=20.0,
    )
    bbo_by_sym = {c.symbol: c for c in bbo_checks}
    assert bbo_by_sym["OKBTC"].status == "ok"
    assert bbo_by_sym["OKBTC"].nearest_buy_price == 90000.1  # id=2 beat swept id=3
    assert bbo_by_sym["OKBTC"].nearest_sell_price == 89999.9
    assert bbo_by_sym["COLLAPSED"].status == "bbo_mismatch"
    assert bbo_by_sym["INFLATED"].status == "bbo_mismatch"
    assert bbo_by_sym["CROSSED"].status == "invalid_bbo"
    assert bbo_by_sym["ONESIDED"].status == "one_sided_ok"
    assert bbo_by_sym["QUIET"].status == "no_trades_in_window"
    assert bbo_by_sym["MISSING"].status == "missing_agg_archive"
    assert bbo_by_sym["CORRUPT"].status == "parse_error"

    # 3. N7 partial empty pass & crossed book CLI probe (exact Model B Round-29 §4.2 scenario).
    store = LocalStore(tmp_path)
    btc_snap = _mk_snap("BTCUSDT", 89999.9, 90000.1)
    eth_snap = _mk_snap("ETHUSDT", 3000.0, 3000.2)
    sol_crossed = sh.parse_orderbook_depth(
        "SOLUSDT",
        json.dumps({"E": e_ms, "bids": [["151.0", "10"]], "asks": [["150.0", "10"]]}).encode(),
        fetched_at=fetched_at,
    )
    assert sol_crossed.bid_depth_1pct_usd is None

    depth_zip = _make_zip_with_comment(
        "depth.csv",
        (
            b"timestamp,percentage,depth,notional\n"
            b"2026-12-09 00:06:00,-1,1666.7,150000000\n"
            b"2026-12-09 00:06:00,1,1666.7,150000000\n"
        ),
        b"",
    )
    btc_agg_zip = _make_zip_with_comment("agg.csv", agg_stream_csv, b"")

    def _fetch_btc_only(url: str, **kw) -> bytes:
        if "/BTCUSDT/" in url:
            return btc_agg_zip if "/aggTrades/" in url else depth_zip
        raise OSError("404 not found")

    monkeypatch.setattr(sh.vision, "http_get", _fetch_btc_only)

    # Day A: BTC ok, ETH missing, SOL crossed -> hard failure exit 1!
    _put_chained_shadow_day(
        store,
        {
            "day": "2026-12-09",
            "orderbook_depths": {
                "BTCUSDT": asdict(btc_snap),
                "ETHUSDT": asdict(eth_snap),
                "SOLUSDT": asdict(sol_crossed),
            },
        },
    )
    rc_a = cli.main(
        [
            "shadow",
            "verify-depth",
            "--local",
            str(tmp_path),
            "--date",
            "2026-12-09",
            "--code-commit",
            SHA40,
        ]
    )
    out_a = capsys.readouterr().out
    assert rc_a == 1
    assert "BBO无效 1" in out_a

    # Day B: BTC ok, ETH missing (NO crossed book) -> partial empty pass -> exit 2 (never 0!).
    _put_chained_shadow_day(
        store,
        {
            "day": "2026-12-10",
            "orderbook_depths": {
                "BTCUSDT": asdict(btc_snap),
                "ETHUSDT": asdict(eth_snap),
            },
        },
    )
    rc_b = cli.main(
        [
            "shadow",
            "verify-depth",
            "--local",
            str(tmp_path),
            "--date",
            "2026-12-10",
            "--code-commit",
            SHA40,
        ]
    )
    out_b = capsys.readouterr().out
    assert rc_b == 2
    assert "缺公开归档 1" in out_b

    # 4. N8 code_commit + idempotent message + new commit writes .r01.json.
    _put_chained_shadow_day(
        store,
        {
            "day": "2026-12-11",
            "orderbook_depths": {"BTCUSDT": asdict(btc_snap)},
        },
    )
    sha_v1 = "1" * 40
    sha_v2 = "2" * 40
    rc_v1 = cli.main(
        [
            "shadow",
            "verify-depth",
            "--local",
            str(tmp_path),
            "--date",
            "2026-12-11",
            "--code-commit",
            sha_v1,
        ]
    )
    out_v1 = capsys.readouterr().out
    assert rc_v1 == 0
    assert "详细核验结果已写入私有存储" in out_v1
    rep_v1 = json.loads(store.get(f"{sh.SHADOW_DEPTH_CHECKS_PREFIX}2026-12-11.json"))
    assert rep_v1["code_commit"] == sha_v1

    # Same commit & same data -> idempotent, prints "与已有报告相同，未新写", no .r01.json.
    rc_v1_again = cli.main(
        [
            "shadow",
            "verify-depth",
            "--local",
            str(tmp_path),
            "--date",
            "2026-12-11",
            "--code-commit",
            sha_v1,
        ]
    )
    out_v1_again = capsys.readouterr().out
    assert rc_v1_again == 0
    assert "与已有报告相同，未新写" in out_v1_again
    assert not store.exists(f"{sh.SHADOW_DEPTH_CHECKS_PREFIX}2026-12-11.r01.json")

    # Different code_commit -> creates new revision .r01.json carrying sha_v2!
    rc_v2 = cli.main(
        [
            "shadow",
            "verify-depth",
            "--local",
            str(tmp_path),
            "--date",
            "2026-12-11",
            "--code-commit",
            sha_v2,
        ]
    )
    out_v2 = capsys.readouterr().out
    assert rc_v2 == 0
    assert "详细核验结果已写入私有存储" in out_v2
    rep_v2 = json.loads(store.get(f"{sh.SHADOW_DEPTH_CHECKS_PREFIX}2026-12-11.r01.json"))
    assert rep_v2["code_commit"] == sha_v2

    # Without --code-commit, GITHUB_SHA env (as in GitHub Actions) is picked up automatically!
    sha_v3 = "3" * 40
    monkeypatch.delenv("SQP_CODE_COMMIT", raising=False)
    monkeypatch.setenv("GITHUB_SHA", sha_v3)
    rc_v3 = cli.main(["shadow", "verify-depth", "--local", str(tmp_path), "--date", "2026-12-11"])
    assert rc_v3 == 0
    rep_v3 = json.loads(store.get(f"{sh.SHADOW_DEPTH_CHECKS_PREFIX}2026-12-11.r02.json"))
    assert rep_v3["code_commit"] == sha_v3


def test_shadow_cli_prints_zero_market_values(tmp_path: Path, monkeypatch, capsys):
    """Rule 3: CLI output for `sqp shadow` prints operational metadata only, zero prices/spreads."""
    from sqp import cli

    monkeypatch.setattr(
        api,
        "http_get",
        lambda path, params, timeout=30: api.Reply(200, b'{"serverTime": 1700000000000}', {}),
    )
    assert cli.main(["shadow", "run-u1", "--probe"]) == 0
    out = capsys.readouterr().out
    assert "200" in out

    # Seed a shadow day record with distinct canary market values and verify CLI never prints them.
    store = LocalStore(tmp_path)
    day_rec = {
        "day": "2026-12-09",
        "is_rebalance_day": True,
        "code_commit": SHA40,
        "mark_prices": {"AAAUSDT": 12345.6789},
        "orderbook_depths": {
            "AAAUSDT": {
                "symbol": "AAAUSDT",
                "fetched_at": "2026-12-09T00:05:00Z",
                "best_bid": 12345.0,
                "best_ask": 12346.0,
                "mid_price": 12345.5,
                "top_half_spread_bps": 0.405,
                "bid_depth_usd": 987654.32,
                "ask_depth_usd": 876543.21,
                "levels_bid": 20,
                "levels_ask": 20,
                "sweep_half_spread_bps": {"1000": 0.405, "10000": 0.5, "100000": 1.2},
                "event_time_ms": 1700000000000,
                "bid_depth_1pct_usd": 987654.32,
                "ask_depth_1pct_usd": 876543.21,
                "covers_bid_1pct": True,
                "covers_ask_1pct": True,
            }
        },
        "frozen_t0006": {"weights": {"AAAUSDT": 0.5}},
        "risk_controlled": {"weights": {"AAAUSDT": 0.5}, "risk_triggers": []},
    }
    _put_chained_shadow_day(store, day_rec)
    csv_zip = _make_zip_with_comment(
        "AAAUSDT-bookDepth-2026-12-09.csv",
        (
            b"timestamp,percentage,depth,notional\n"
            b"2026-12-09 00:06:00,-1,10,987654.32\n"
            b"2026-12-09 00:06:00,1,10,876543.21\n"
        ),
        b"",
    )
    agg_zip = _make_zip_with_comment(
        "AAAUSDT-aggTrades-2026-12-09.csv",
        (
            b"agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
            b"1,12346.0,1.0,1,1,1700000000100,false\n"
            b"2,12345.0,1.0,2,2,1700000000200,true\n"
        ),
        b"",
    )
    monkeypatch.setattr(
        sh.vision, "http_get", lambda url, **kw: agg_zip if "/aggTrades/" in url else csv_zip
    )
    rc = cli.main(["shadow", "verify-depth", "--local", str(tmp_path), "--date", "2026-12-09"])
    assert rc == 0
    verify_out = capsys.readouterr().out
    assert "双边通过 1" in verify_out and "双向通过 1" in verify_out
    for canary in ("12345", "12346", "987654", "876543", "0.405"):
        assert canary not in verify_out


def test_n9_exogenous_bbo_tolerance_catches_model_b_probe_p1():
    """Round-30 N9(2) Probe P1: exogenous tol catches 12x squeeze, 6x wide, and 19 bps shift."""
    e_ms = 1_765_238_700_000
    fetched_at = "2026-12-09T00:05:00Z"

    # 1. Causal 1m klines over [E - 60m, E] (~0.9 bps/s) + post-E jump that MUST be ignored.
    k_lines = ["open_time,open,high,low,close,volume,close_time,quote_volume,count,tbv,tbqv,ignore"]
    price = 100.0
    for i in range(60):
        open_t = e_ms - (60 - i) * 60_000
        close_t = open_t + 59_999
        step = 0.0007 if i % 2 == 0 else -0.0007
        price = 100.0 * (1.0 + step)
        k_lines.append(
            f"{open_t},{price:.4f},{price:.4f},{price:.4f},{price:.4f},10,{close_t},1000,5,5,500,0"
        )
    # Post-snapshot bar with 50% jump (must be strictly excluded by causality!).
    k_lines.append(f"{e_ms},100,150,100,150,10,{e_ms + 59_999},1500,5,5,500,0")
    k1m_zip = _make_zip_with_comment("1m.csv", "\n".join(k_lines).encode(), b"")
    sig_1s = sh.parse_vision_1m_klines_sigma_1s_bps([k1m_zip], anchor_ms=e_ms)
    assert sig_1s is not None
    assert 0.5 < sig_1s < 3.0  # post-E 50% jump was strictly ignored!

    # 2. Model B Probe P1: real market bid=99.97, ask=100.03 (6 bps spread, tick=0.01 = 1 bps).
    agg_p1 = (
        f"agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
        f"1,100.03,1.0,1,1,{e_ms + 20},false\n"
        f"2,99.97,1.0,2,2,{e_ms - 20},true\n"
    ).encode()

    def _mk(sym: str, bid: float, ask: float) -> sh.DepthSnapshot:
        mid = 0.5 * (bid + ask)
        half = 10_000.0 * (ask - bid) / (ask + bid)
        return sh.DepthSnapshot(
            symbol=sym,
            fetched_at=fetched_at,
            best_bid=bid,
            best_ask=ask,
            mid_price=mid,
            top_half_spread_bps=half,
            bid_depth_usd=100_000.0,
            ask_depth_usd=100_000.0,
            levels_bid=20,
            levels_ask=20,
            sweep_half_spread_bps={"1000": half},
            event_time_ms=e_ms,
            bid_depth_1pct_usd=100_000.0,
            ask_depth_1pct_usd=100_000.0,
        )

    # BTC tight-tick check: 15 distinct ticks at 0.1 (~0.011 bps) -> tol ~0.8 bps catches 1.5 bps!
    btc_rows = [
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker"
    ]
    for i in range(15):
        btc_rows.append(
            f"{i + 1},{89999.3 + 0.1 * i:.1f},0.5,{i + 1},{i + 1},{e_ms - 5000 + i * 100},true"
        )
    btc_rows.append(f"100,90000.1,0.5,100,100,{e_ms + 20},false")
    btc_rows.append(f"101,89999.9,0.5,101,101,{e_ms - 20},true")
    agg_btc = "\n".join(btc_rows).encode()

    checks = sh.verify_bbo_against_agg_trades(
        {
            "P1_OK": _mk("P1_OK", 99.97, 100.03),
            "P1_COMPRESSED_12X": _mk("P1_COMPRESSED_12X", 99.9975, 100.0025),
            "P1_WIDE_6X": _mk("P1_WIDE_6X", 99.82, 100.18),
            "P1_SHIFT_19BPS": _mk("P1_SHIFT_19BPS", 100.16, 100.22),
            "BTC_SHIFT_1_5BPS": _mk("BTC_SHIFT_1_5BPS", 90013.4, 90013.6),
        },
        {
            "P1_OK": agg_p1,
            "P1_COMPRESSED_12X": agg_p1,
            "P1_WIDE_6X": agg_p1,
            "P1_SHIFT_19BPS": agg_p1,
            "BTC_SHIFT_1_5BPS": agg_btc,
        },
        day_str="2026-12-09",
        sigma_1s_by_symbol={
            "P1_OK": sig_1s,
            "P1_COMPRESSED_12X": sig_1s,
            "P1_WIDE_6X": sig_1s,
            "P1_SHIFT_19BPS": sig_1s,
            "BTC_SHIFT_1_5BPS": 0.9,
        },
    )
    by_sym = {c.symbol: c for c in checks}
    assert by_sym["P1_OK"].status == "ok"
    assert by_sym["P1_OK"].sigma_source == "vision_1m_klines"
    assert by_sym["P1_OK"].exogenous_tick_bps == 1.0
    assert by_sym["P1_OK"].buy_tol_bps is not None and by_sym["P1_OK"].buy_tol_bps <= 2.5
    # All three attacks that slipped past fixed 20 bps are NOW caught!
    assert by_sym["P1_COMPRESSED_12X"].status == "bbo_mismatch"
    assert by_sym["P1_WIDE_6X"].status == "bbo_mismatch"
    assert by_sym["P1_SHIFT_19BPS"].status == "bbo_mismatch"
    # BTC tight-tick tol (~0.805 bps) catches even a 1.5 bps shift!
    assert by_sym["BTC_SHIFT_1_5BPS"].status == "bbo_mismatch"
    assert by_sym["BTC_SHIFT_1_5BPS"].buy_tol_bps is not None
    assert by_sym["BTC_SHIFT_1_5BPS"].buy_tol_bps < 1.0


def test_n10_progressive_windows_daily_live_quotes_and_no_trades_exit_2(
    tmp_path: Path, monkeypatch, capsys
):
    """Round-30 N10 Probe P2: progressive ±2s->±10s->±60s recovers quiet altcoin, verifies daily
    `live_quotes` on non-rebalance holding days, and exits 2 on remaining `no_trades_in_window`."""
    from dataclasses import asdict

    from sqp import cli

    e_ms = 1_765_238_700_000
    fetched_at = "2026-12-10T00:05:00Z"

    # Model B Probe P2: ALT buy at +30s (100.05), sell at -45s (99.95); DEAD trade at -120s.
    alt_agg = _make_zip_with_comment(
        "ALTUSDT-aggTrades.csv",
        (
            f"agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
            f"1,99.95,10.0,1,1,{e_ms - 45_000},true\n"
            f"2,100.05,10.0,2,2,{e_ms + 30_000},false\n"
        ).encode(),
        b"",
    )
    dead_agg = _make_zip_with_comment(
        "DEADUSDT-aggTrades.csv",
        (
            f"agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
            f"1,50.00,1.0,1,1,{e_ms - 120_000},true\n"
        ).encode(),
        b"",
    )

    alt_quote = sh.BookQuote(
        symbol="ALTUSDT",
        bid_price=99.97,
        bid_qty=100.0,
        ask_price=100.03,
        ask_qty=100.0,
        mid_price=100.0,
        half_spread_bps=3.0,
        top_bid_notional_usd=9997.0,
        top_ask_notional_usd=10003.0,
        quote_time_ms=e_ms,
        fetched_at=fetched_at,
        valid=True,
    )
    dead_quote = sh.BookQuote(
        symbol="DEADUSDT",
        bid_price=49.95,
        bid_qty=10.0,
        ask_price=50.05,
        ask_qty=10.0,
        mid_price=50.0,
        half_spread_bps=10.0,
        top_bid_notional_usd=499.5,
        top_ask_notional_usd=500.5,
        quote_time_ms=e_ms,
        fetched_at=fetched_at,
        valid=True,
    )

    def _fetch(url: str, **kw) -> bytes:
        if "/aggTrades/" in url and "/ALTUSDT/" in url:
            return alt_agg
        if "/aggTrades/" in url and "/DEADUSDT/" in url:
            return dead_agg
        raise OSError("404")

    monkeypatch.setattr(sh.vision, "http_get", _fetch)
    store = LocalStore(tmp_path)

    # Non-rebalance day with daily live_quotes only (0 depth snaps): ALT recovers via ±60s -> 0!
    _put_chained_shadow_day(
        store,
        {
            "day": "2026-12-10",
            "orderbook_depths": {},
            "live_quotes": {"ALTUSDT": asdict(alt_quote)},
        },
    )
    rc_alt = cli.main(
        [
            "shadow",
            "verify-depth",
            "--local",
            str(tmp_path),
            "--date",
            "2026-12-10",
            "--code-commit",
            SHA40,
        ]
    )
    out_alt = capsys.readouterr().out
    assert rc_alt == 0
    assert "每日实时盘口核验" in out_alt and "双向通过 1" in out_alt
    for canary in ("99.97", "100.03", "99.95", "100.05"):
        assert canary not in out_alt
    rep_alt = json.loads(store.get(f"{sh.SHADOW_DEPTH_CHECKS_PREFIX}2026-12-10.json"))
    qchk = rep_alt["quote_bbo_checks"][0]
    assert qchk["source"] == "live_quote"
    assert qchk["anchor_source"] == "quote_time_ms"
    assert qchk["window_ms"] == 60_000
    assert qchk["status"] == "ok"
    assert qchk["buy_tol_bps"] > 5.0 and qchk["sell_tol_bps"] > qchk["buy_tol_bps"]

    # Day with ALT (ok) + DEAD (no_trades_in_window even in ±60s) -> N10(3) MUST exit 2!
    _put_chained_shadow_day(
        store,
        {
            "day": "2026-12-11",
            "orderbook_depths": {},
            "live_quotes": {"ALTUSDT": asdict(alt_quote), "DEADUSDT": asdict(dead_quote)},
        },
    )
    rc_dead = cli.main(
        [
            "shadow",
            "verify-depth",
            "--local",
            str(tmp_path),
            "--date",
            "2026-12-11",
            "--code-commit",
            SHA40,
        ]
    )
    out_dead = capsys.readouterr().out
    assert rc_dead == 2
    assert "窗口无成交 1" in out_dead

    # Daily live_quotes mismatch (15 bps fake wide spread on ALT with ±2s exact trade) -> exit 1!
    bad_quote = sh.BookQuote(
        symbol="ALTUSDT",
        bid_price=99.50,
        bid_qty=100.0,
        ask_price=100.50,
        ask_qty=100.0,
        mid_price=100.0,
        half_spread_bps=50.0,
        top_bid_notional_usd=9950.0,
        top_ask_notional_usd=10050.0,
        quote_time_ms=e_ms,
        fetched_at=fetched_at,
        valid=True,
    )
    _put_chained_shadow_day(
        store,
        {
            "day": "2026-12-12",
            "orderbook_depths": {},
            "live_quotes": {"ALTUSDT": asdict(bad_quote)},
        },
    )
    rc_bad = cli.main(
        [
            "shadow",
            "verify-depth",
            "--local",
            str(tmp_path),
            "--date",
            "2026-12-12",
            "--code-commit",
            SHA40,
        ]
    )
    out_bad = capsys.readouterr().out
    assert rc_bad == 1
    assert "BBO偏差超限 1" in out_bad


def test_n9_n10_settlement_aggregate_bbo_audit_terciles_bias_coverage_and_source_isolation(
    tmp_path: Path, capsys
):
    """Round-30 N9(1) + N10(4): 30-day aggregate BBO settlement audit (terciles, signed d_ask/d_bid,
    deterministic bootstrap 95% CI, endpoint isolation, >=90% coverage gate, HEX40 enforcement)."""
    from sqp import cli
    from sqp.shadow import u1_settlement as settle

    def _mk_chk(
        *,
        day: str,
        sym: str,
        source: str,
        half_bps: float,
        d_ask: float | None,
        d_bid: float | None,
        status: str = "ok",
    ) -> sh.BboCrossCheck:
        # Remember: buy_vs_ask_bps == d_ask, sell_vs_bid_bps == -d_bid!
        implied = (
            half_bps + 0.5 * (d_ask + d_bid) if (d_ask is not None and d_bid is not None) else None
        )
        return sh.BboCrossCheck(
            symbol=sym,
            day=day,
            anchor_time_ms=1_765_238_700_000,
            anchor_source="quote_time_ms" if source == "live_quote" else "event_time_ms",
            window_ms=2_000,
            tolerance_bps=2.0,
            tokyo_best_bid=100.0 * (1.0 - half_bps / 10_000.0),
            tokyo_best_ask=100.0 * (1.0 + half_bps / 10_000.0),
            tokyo_top_half_spread_bps=half_bps,
            nearest_buy_price=100.0 if d_ask is not None else None,
            nearest_buy_gap_ms=50 if d_ask is not None else None,
            buy_vs_ask_bps=d_ask,
            nearest_sell_price=100.0 if d_bid is not None else None,
            nearest_sell_gap_ms=-50 if d_bid is not None else None,
            sell_vs_bid_bps=(-d_bid if d_bid is not None else None),
            agg_implied_half_spread_bps=implied,
            window_trade_count=2 if status == "ok" else 0,
            status=status,  # type: ignore[arg-type]
            detail="test",
            source=source,  # type: ignore[arg-type]
        )

    def _build_outcomes(
        *,
        bias_wide: float = 0.0,
        bias_depth_only: float = 0.0,
        wide_no_trade_frac: float = 0.0,
        commit: str = SHA40,
    ) -> list[sh.ShadowVerifyOutcome]:
        outcomes: list[sh.ShadowVerifyOutcome] = []
        base_d = date(2026, 12, 9)
        for d_idx in range(30):
            day_s = (base_d + timedelta(days=d_idx)).isoformat()
            q_checks: list[sh.BboCrossCheck] = []
            d_checks: list[sh.BboCrossCheck] = []
            noise = 0.12 if d_idx % 2 == 0 else -0.12
            # 3 liquidity tiers per day: tight (1 bps), medium (4 bps), wide (10 bps)
            for tier_sym, half_s in (("TIGHT", 1.0), ("MED", 4.0), ("WIDE", 10.0)):
                is_nt = tier_sym == "WIDE" and (d_idx < int(30 * wide_no_trade_frac))
                b = bias_wide if tier_sym == "WIDE" else 0.0
                q_checks.append(
                    _mk_chk(
                        day=day_s,
                        sym=tier_sym,
                        source="live_quote",
                        half_bps=half_s,
                        d_ask=None if is_nt else (b + noise),
                        d_bid=None if is_nt else (b - noise),
                        status="no_trades_in_window" if is_nt else "ok",
                    )
                )
            if d_idx % 7 == 0:
                for tier_sym, half_s in (("TIGHT", 1.0), ("MED", 4.0), ("WIDE", 10.0)):
                    d_checks.append(
                        _mk_chk(
                            day=day_s,
                            sym=tier_sym,
                            source="orderbook_depth",
                            half_bps=half_s,
                            d_ask=bias_depth_only + noise,
                            d_bid=bias_depth_only - noise,
                            status="ok",
                        )
                    )
            outcomes.append(
                sh.ShadowVerifyOutcome(
                    day=day_s,
                    code_commit=commit,
                    out_key=f"derived/shadow/u1-h0009/depth-checks/{day_s}.json",
                    written=False,
                    depth_checks=[],
                    bbo_checks=d_checks,
                    quote_bbo_checks=q_checks,
                )
            )
        return outcomes

    store = LocalStore(tmp_path)

    # Case A: Clean 30-day dataset passes all terciles & sources + deterministic idempotence.
    clean_out = settle.audit_g5_bbo_settlement(
        store,
        start_day="2026-12-09",
        end_day="2027-01-07",
        code_commit=SHA40,
        outcomes=_build_outcomes(),
    )
    assert clean_out.passed is True
    assert clean_out.written is True
    assert len(clean_out.tercile_groups) == 3
    assert len(clean_out.source_groups) == 2
    assert all(g.passed and g.coverage_rate == 1.0 for g in clean_out.tercile_groups)
    assert all(
        g.ci95_d_ask_bps is not None and g.ci95_d_bid_bps is not None
        for g in clean_out.tercile_groups
    )
    # Deterministic re-run is byte-identical (written=False).
    clean_again = settle.audit_g5_bbo_settlement(
        store,
        start_day="2026-12-09",
        end_day="2027-01-07",
        code_commit=SHA40,
        outcomes=_build_outcomes(),
    )
    assert clean_again.written is False and clean_again.out_key == clean_out.out_key

    # Case B: +3.5 bps spread compression on WIDE tercile (> max(0.5, 0.25*10) = 2.5 bps).
    comp_out = settle.audit_g5_bbo_settlement(
        store,
        start_day="2026-12-09",
        end_day="2027-01-07",
        code_commit=SHA40,
        outcomes=_build_outcomes(bias_wide=3.5),
    )
    assert comp_out.passed is False
    wide_g = {g.group_name: g for g in comp_out.tercile_groups}["tercile_wide"]
    assert wide_g.median_d_ask_bps is not None and abs(wide_g.median_d_ask_bps - 3.5) < 0.2
    assert wide_g.median_d_bid_bps is not None and abs(wide_g.median_d_bid_bps - 3.5) < 0.2
    assert wide_g.bias_passed is False
    assert "bias_exceeds_limit:tercile_wide" in comp_out.fail_reasons

    # Case C: Endpoint isolation — only /depth compressed +3 bps while /bookTicker is clean!
    depth_bias_out = settle.audit_g5_bbo_settlement(
        store,
        start_day="2026-12-09",
        end_day="2027-01-07",
        code_commit=SHA40,
        outcomes=_build_outcomes(bias_depth_only=3.0),
    )
    assert depth_bias_out.passed is False
    assert "bias_exceeds_limit:source_orderbook_depth" in depth_bias_out.fail_reasons

    # Case D (N10 #4): 20% no_trades_in_window on WIDE tercile -> coverage < 90% -> FAIL!
    low_cov_out = settle.audit_g5_bbo_settlement(
        store,
        start_day="2026-12-09",
        end_day="2027-01-07",
        code_commit=SHA40,
        outcomes=_build_outcomes(wide_no_trade_frac=0.20),
    )
    assert low_cov_out.passed is False
    wide_cov = {g.group_name: g for g in low_cov_out.tercile_groups}["tercile_wide"]
    assert wide_cov.coverage_rate < 0.90 and wide_cov.coverage_passed is False
    assert "coverage_below_threshold:tercile_wide" in low_cov_out.fail_reasons

    # Case E (N8 / §3.3 nit #3): invalid or mismatched code_commit refused fail-closed!
    with pytest.raises(ValueError, match="HEX40"):
        settle.audit_g5_bbo_settlement(
            store, start_day="2026-12-09", end_day="2027-01-07", code_commit="main", outcomes=[]
        )
    with pytest.raises(ValueError, match="不一致"):
        settle.audit_g5_bbo_settlement(
            store,
            start_day="2026-12-09",
            end_day="2027-01-07",
            code_commit="b" * 40,
            outcomes=_build_outcomes(commit=SHA40),
        )
    # CLI invalid --code-commit rejected cleanly with exit 2.
    rc_bad_sha = cli.main(
        [
            "shadow",
            "settle-audit",
            "--local",
            str(tmp_path),
            "--start-date",
            "2026-12-09",
            "--end-date",
            "2027-01-07",
            "--code-commit",
            "main",
        ]
    )
    assert rc_bad_sha == 2
    assert "40 位小写" in capsys.readouterr().out


def test_r30_nits_truncated_zlib_isolated_and_hex40_cli_reject(tmp_path: Path, monkeypatch, capsys):
    """Round-30 §3.3 nits: corrupt/truncated zlib stream yields per-symbol parse_error without
    aborting sibling symbols; invalid --code-commit rejected; non-hex40 commit normalized."""
    from dataclasses import asdict

    from sqp import cli

    e_ms = 1_765_238_700_000
    fetched_at = "2026-12-09T00:05:00Z"

    # Build a genuinely compressed ZIP, then corrupt bytes inside the compressed deflate stream
    # (keeping the central directory intact so ZipFile opens cleanly and zf.open().read() raises
    # zlib.error / BadZipFile / EOFError mid-stream!).
    big_csv = (
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
        + "".join(f"{i},100.01,1.0,{i},{i},{e_ms + i},false\n" for i in range(1, 200))
    ).encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("agg.csv", big_csv)
    corrupt_zip = bytearray(buf.getvalue())
    # Corrupt middle of deflate payload (after 30-byte local header + filename).
    for idx in range(55, min(95, len(corrupt_zip) - 50)):
        corrupt_zip[idx] ^= 0xFF
    corrupt_bytes = bytes(corrupt_zip)

    # Confirm scan_agg_trades_exogenous fails closed (valid_rows=0) without raising!
    scan = sh.scan_agg_trades_exogenous(
        corrupt_bytes, min_center_ms=e_ms, max_center_ms=e_ms, max_window_ms=2_000
    )
    assert scan.valid_rows == 0

    good_depth_zip = _make_zip_with_comment(
        "depth.csv",
        (
            b"timestamp,percentage,depth,notional\n"
            b"2026-12-09 00:06:00,-1,500,50000\n"
            b"2026-12-09 00:06:00,1,500,50000\n"
        ),
        b"",
    )
    good_agg_zip = _make_zip_with_comment(
        "agg.csv",
        (
            f"agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
            f"1,100.01,1.0,1,1,{e_ms + 50},false\n"
            f"2,99.99,1.0,2,2,{e_ms - 50},true\n"
        ).encode(),
        b"",
    )

    def _mk_snap(sym: str) -> sh.DepthSnapshot:
        return sh.parse_orderbook_depth(
            sym,
            json.dumps(
                {
                    "E": e_ms,
                    "bids": [["99.99", "250"], ["99.50", "250"], ["98.90", "10"]],
                    "asks": [["100.01", "250"], ["100.50", "250"], ["101.10", "10"]],
                }
            ).encode(),
            fetched_at=fetched_at,
        )

    store = LocalStore(tmp_path)
    _put_chained_shadow_day(
        store,
        {
            "day": "2026-12-09",
            "orderbook_depths": {
                "BADZLIBUSDT": asdict(_mk_snap("BADZLIBUSDT")),
                "GOODUSDT": asdict(_mk_snap("GOODUSDT")),
            },
        },
    )

    def _fetch(url: str, **kw) -> bytes:
        if "/BADZLIBUSDT/" in url:
            if "/klines/" in url:
                return corrupt_bytes
            return corrupt_bytes
        if "/aggTrades/" in url:
            return good_agg_zip
        if "/bookDepth/" in url:
            return good_depth_zip
        raise OSError("404")

    # Non-hex40 commit normalized to "" inside verify_shadow_day_against_vision.
    outcome = sh.verify_shadow_day_against_vision(
        store, "2026-12-09", fetch=_fetch, code_commit="main"
    )
    assert outcome.code_commit == ""
    d_by = {c.symbol: c for c in outcome.depth_checks}
    b_by = {c.symbol: c for c in outcome.bbo_checks}
    assert d_by["BADZLIBUSDT"].status == "parse_error"
    assert b_by["BADZLIBUSDT"].status == "parse_error"
    assert d_by["GOODUSDT"].status == "ok"
    assert b_by["GOODUSDT"].status == "ok"

    # CLI explicitly refuses --code-commit main (exit 2).
    monkeypatch.setattr(sh.vision, "http_get", _fetch)
    rc_bad = cli.main(
        [
            "shadow",
            "verify-depth",
            "--local",
            str(tmp_path),
            "--date",
            "2026-12-09",
            "--code-commit",
            "main",
        ]
    )
    assert rc_bad == 2
    assert "40 位小写" in capsys.readouterr().out


def test_n2_missing_data_vs_low_volume_and_data_quality_counters():
    """Round-27 N2: separate missing-data vs low-volume triggers & record data-quality counts."""
    as_of = datetime(2026, 12, 10, 0, 5, tzinfo=UTC)

    # 1. Incomplete 1-bar hour is dropped and counted by combine_30m_to_1h_klines_with_stats.
    k30 = pl.DataFrame(
        [
            # Complete hour 00:00 (2 x 30m bars)
            (
                "AAAUSDT",
                datetime(2026, 12, 9, 0, 0, tzinfo=UTC),
                datetime(2026, 12, 9, 0, 29, 59, 999000, tzinfo=UTC),
                100.0,
                101.0,
                99.0,
                100.5,
                10.0,
                1000.0,
            ),
            (
                "AAAUSDT",
                datetime(2026, 12, 9, 0, 30, tzinfo=UTC),
                datetime(2026, 12, 9, 0, 59, 59, 999000, tzinfo=UTC),
                100.5,
                102.0,
                100.0,
                101.0,
                15.0,
                1500.0,
            ),
            # Incomplete hour 01:00 (only 1 x 30m bar -> dropped!)
            (
                "AAAUSDT",
                datetime(2026, 12, 9, 1, 0, tzinfo=UTC),
                datetime(2026, 12, 9, 1, 29, 59, 999000, tzinfo=UTC),
                101.0,
                101.5,
                100.5,
                101.2,
                5.0,
                500.0,
            ),
        ],
        orient="row",
        schema={
            "symbol": pl.String,
            "open_time": TIME,
            "close_time": TIME,
            "open": pl.Float64,
            "high": pl.Float64,
            "low": pl.Float64,
            "close": pl.Float64,
            "volume": pl.Float64,
            "quote_volume": pl.Float64,
        },
    )
    k1h, dropped = sh.combine_30m_to_1h_klines_with_stats(k30)
    assert k1h.height == 1
    assert dropped == 1

    # 2. Separate missing-data vs true low-volume triggers in evaluate_daily_delisting_risk.
    syms = ["MISSINGMED", "TRUELOWMED", "MISSING3D", "MIXED3D", "TRUELOW3D"]
    contracts = {s: sh.ContractStatus(s, "TRADING", delivery_date_ms=4133404800000) for s in syms}
    vol_rows = [
        # MISSINGMED & TRUELOWMED have healthy 3-day volume
        *[
            (s, datetime(2026, 12, 9 - k, tzinfo=UTC), 2_000_000.0)
            for s in ("MISSINGMED", "TRUELOWMED")
            for k in range(3)
        ],
        # MIXED3D: 2 low-volume days + 1 missing day (Dec 9 missing)
        ("MIXED3D", datetime(2026, 12, 7, tzinfo=UTC), 200_000.0),
        ("MIXED3D", datetime(2026, 12, 8, tzinfo=UTC), 200_000.0),
        # TRUELOW3D: all 3 days observed & < $500k
        *[("TRUELOW3D", datetime(2026, 12, 9 - k, tzinfo=UTC), 200_000.0) for k in range(3)],
    ]
    daily_vol = pl.DataFrame(
        vol_rows,
        orient="row",
        schema={"symbol": pl.String, "day": TIME, "volume": pl.Float64},
    )
    lagged_med = {
        # MISSINGMED intentionally absent!
        "TRUELOWMED": 400_000.0,
        "MISSING3D": 2_000_000.0,
        "MIXED3D": 2_000_000.0,
        "TRUELOW3D": 2_000_000.0,
    }
    alerts = {
        a.symbol: a
        for a in sh.evaluate_daily_delisting_risk(
            syms,
            as_of_utc=as_of,
            contracts=contracts,
            daily_quote_volume=daily_vol,
            lagged_median_30d=lagged_med,
        )
    }
    assert alerts["MISSINGMED"].triggers == ("median_30d_volume_missing_data",)
    assert alerts["TRUELOWMED"].triggers == ("median_30d_volume_below_min",)
    assert alerts["MISSING3D"].triggers == ("consecutive_3d_volume_missing_data",)
    assert alerts["MIXED3D"].triggers == ("consecutive_3d_low_or_missing_volume",)
    assert alerts["TRUELOW3D"].triggers == ("consecutive_3d_low_volume",)

    # 3. Missing mark prices & dropped_incomplete_hours persisted in day_record["data_quality"].
    r1 = sh.step_dual_track_shadow(
        None,
        as_of_utc=datetime(2026, 12, 9, 0, 5, tzinfo=UTC),
        is_rebalance_day=True,
        code_commit=SHA40,
        frozen_signal_weights={"L1": 0.5, "S1": -0.5},
        contracts={
            s: sh.ContractStatus(s, "TRADING", delivery_date_ms=4133404800000) for s in ("L1", "S1")
        },
        daily_quote_volume=pl.DataFrame(
            [
                (s, datetime(2026, 12, 8 - k, tzinfo=UTC), 3e6)
                for s in ("L1", "S1")
                for k in range(3)
            ],
            orient="row",
            schema={"symbol": pl.String, "day": TIME, "volume": pl.Float64},
        ),
        lagged_median_30d={"L1": 3e6, "S1": 3e6},
        curr_prices={"L1": 100.0, "S1": 100.0},
        settled_funding={},
        book_tickers={},
        depth_snapshots={},
        input_manifests={},
        dropped_incomplete_hours=2,
    )
    assert r1["data_quality"]["dropped_incomplete_hours"] == 2  # type: ignore[index]
    r2 = sh.step_dual_track_shadow(
        r1,
        as_of_utc=as_of,
        is_rebalance_day=False,
        code_commit=SHA40,
        frozen_signal_weights={},
        contracts={
            s: sh.ContractStatus(s, "TRADING", delivery_date_ms=4133404800000) for s in ("L1", "S1")
        },
        daily_quote_volume=pl.DataFrame(
            [
                (s, datetime(2026, 12, 9 - k, tzinfo=UTC), 3e6)
                for s in ("L1", "S1")
                for k in range(3)
            ],
            orient="row",
            schema={"symbol": pl.String, "day": TIME, "volume": pl.Float64},
        ),
        lagged_median_30d={"L1": 3e6, "S1": 3e6},
        curr_prices={"L1": 101.0},  # S1 mark price missing!
        settled_funding={},
        book_tickers={},
        depth_snapshots={},
        input_manifests={},
        dropped_incomplete_hours=3,
    )
    dq2 = r2["data_quality"]
    assert dq2["dropped_incomplete_hours"] == 3  # type: ignore[index]
    assert dq2["frozen_missing_mark_prices"] == 1  # type: ignore[index]
    assert dq2["tracked_missing_mark_prices"] == 1  # type: ignore[index]


def test_n3_vision_reconcile_frozen_track_and_vault_guard(tmp_path: Path, capsys):
    """Round-27 N3 + Rule 9: T+1 Vision frozen-track reconciliation reads committed forward-only
    parquet parts with checksum verification, catches weight mismatches & missing months, and
    refuses any lookback touching the U1 vault (< 2026-11-01)."""
    import hashlib

    from sqp import cli
    from sqp.data import build as data_build
    from sqp.shadow import u1_settlement as settle

    rebalance = datetime(2026, 12, 9, 0, 1, tzinfo=UTC)
    syms = [f"C{i:02d}USDT" for i in range(30)]
    start = datetime(2026, 11, 4, 0, 0, tzinfo=UTC)  # strictly >= 2026-11-01 (forward segment!)

    k_rows: list[tuple] = []
    f_rows: list[tuple] = []
    cur = start
    while cur < datetime(2026, 12, 9, 0, 0, tzinfo=UTC):
        h_idx = int((cur - start).total_seconds() // 3600)
        for i, sym in enumerate(syms):
            base_p = 10.0 + i * 0.5
            c = base_p * (1.0 + 0.005 * ((h_idx + i) % 3 - 1))
            qv = (1_500_000.0 + i * 400_000.0) / 24.0
            k_rows.append(
                (
                    sym,
                    cur,
                    cur + timedelta(minutes=59, milliseconds=999),
                    cur + timedelta(hours=1),
                    c,
                    c * 1.003,
                    c * 0.997,
                    c,
                    qv / c,
                    qv,
                )
            )
            if cur.hour in (0, 8, 16):
                f_rows.append((sym, cur, cur, 8, -0.0005 + i * 0.00004))
        cur += timedelta(hours=1)
    for i, sym in enumerate(syms):
        f_rows.append(
            (
                sym,
                datetime(2026, 12, 9, 0, 0, tzinfo=UTC),
                datetime(2026, 12, 9, 0, 0, tzinfo=UTC),
                8,
                -0.0005 + i * 0.00004,
            )
        )

    klines_df = pl.DataFrame(
        k_rows,
        orient="row",
        schema={
            "symbol": pl.String,
            "open_time": TIME,
            "close_time": TIME,
            "knowable_time": TIME,
            "open": pl.Float64,
            "high": pl.Float64,
            "low": pl.Float64,
            "close": pl.Float64,
            "volume": pl.Float64,
            "quote_volume": pl.Float64,
        },
    )
    funding_df = pl.DataFrame(
        f_rows,
        orient="row",
        schema={
            "symbol": pl.String,
            "calc_time": TIME,
            "knowable_time": TIME,
            "funding_interval_hours": pl.Int64,
            "funding_rate": pl.Float64,
        },
    )
    expected_w = sh.compute_h0009_frozen_weights(klines_df, funding_df, rebalance)
    assert len(expected_w) > 0

    def _write_committed_month(store_obj: LocalStore, dataset: str, month: str, df: pl.DataFrame):
        buf = io.BytesIO()
        df.write_parquet(buf)
        raw = buf.getvalue()
        pkey = f"{data_build.DATASET_PREFIX}{dataset}/{data_build.VERSION}/{month}.r01.parquet"
        ckey = data_build.checksum_key(pkey)
        ikey = pkey.removesuffix(".parquet") + ".inputs.json"
        store_obj.put(pkey, raw)
        store_obj.put(
            ckey,
            json.dumps(
                {"key": pkey, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
            ).encode(),
        )
        store_obj.put(ikey, json.dumps({"inputs": []}).encode())

    # 1. Exact match via committed Vision monthly parquet tables in LocalStore + CLI exit 0!
    store = LocalStore(tmp_path / "match")
    for month, m_start, m_end in (
        ("2026-11", datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 12, 1, tzinfo=UTC)),
        ("2026-12", datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC)),
    ):
        _write_committed_month(
            store,
            "um-klines-1h",
            month,
            klines_df.filter((pl.col("open_time") >= m_start) & (pl.col("open_time") < m_end)),
        )
        _write_committed_month(
            store,
            "um-funding",
            month,
            funding_df.filter((pl.col("calc_time") >= m_start) & (pl.col("calc_time") < m_end)),
        )

    rec_payload = {
        "schema_version": 1,
        "day": "2026-12-09",
        "is_rebalance_day": True,
        "prev_hash": sh.GENESIS_HASH,
        "frozen_t0006": {"weights": expected_w},
    }
    rec_payload["hash"] = sh.canonical_record_hash(rec_payload)
    store.put("derived/shadow/u1-h0009/days/2026-12-09.json", json.dumps(rec_payload).encode())

    rc_ok = cli.main(
        [
            "shadow",
            "reconcile-vision",
            "--local",
            str(tmp_path / "match"),
            "--start-date",
            "2026-12-09",
            "--end-date",
            "2026-12-09",
            "--code-commit",
            SHA40,
        ]
    )
    out_ok = capsys.readouterr().out
    assert rc_ok == 0
    assert "调仓日 1 天" in out_ok and "一致 1" in out_ok
    for sym in expected_w:
        assert sym not in out_ok  # Rule 3: zero symbol/weight values in CLI stdout!

    # 2. Tamper one weight in shadow record -> mismatch (exit 1)!
    tampered_w = dict(expected_w)
    first_sym = sorted(tampered_w)[0]
    tampered_w[first_sym] += 0.05
    bad_rec = {
        "schema_version": 1,
        "day": "2026-12-09",
        "is_rebalance_day": True,
        "prev_hash": sh.GENESIS_HASH,
        "frozen_t0006": {"weights": tampered_w},
    }
    bad_rec["hash"] = sh.canonical_record_hash(bad_rec)
    store_bad = LocalStore(tmp_path / "mismatch")
    store_bad.put("derived/shadow/u1-h0009/days/2026-12-09.json", json.dumps(bad_rec).encode())
    out_mis = settle.reconcile_frozen_track_with_vision(
        store_bad,
        start_day="2026-12-09",
        end_day="2026-12-09",
        code_commit=SHA40,
        vision_klines_1h=klines_df,
        vision_funding=funding_df,
    )
    assert out_mis.passed is False and out_mis.mismatch_count == 1
    assert out_mis.days[0].status == "weight_mismatch"

    # 3. Missing Vision monthly table -> missing_vision_month (exit 2)!
    store_empty = LocalStore(tmp_path / "missing_vision")
    store_empty.put(
        "derived/shadow/u1-h0009/days/2026-12-09.json", json.dumps(rec_payload).encode()
    )
    rc_miss = cli.main(
        [
            "shadow",
            "reconcile-vision",
            "--local",
            str(tmp_path / "missing_vision"),
            "--start-date",
            "2026-12-09",
            "--end-date",
            "2026-12-09",
            "--code-commit",
            SHA40,
        ]
    )
    assert rc_miss == 2
    assert "缺 Vision 月表 1" in capsys.readouterr().out

    # 4. Rule 9 Vault Guard: pre-forward lookback (< 2026-11-01) is strictly refused!
    store_vault = LocalStore(tmp_path / "vault_guard")
    early_rec = {
        "schema_version": 1,
        "day": "2026-11-18",  # 35-day lookback -> 2026-10-14 (inside U1 vault!)
        "is_rebalance_day": True,
        "prev_hash": sh.GENESIS_HASH,
        "frozen_t0006": {"weights": expected_w},
    }
    early_rec["hash"] = sh.canonical_record_hash(early_rec)
    store_vault.put("derived/shadow/u1-h0009/days/2026-11-18.json", json.dumps(early_rec).encode())
    with pytest.raises(ValueError, match="拒绝读取可能触及金库"):
        settle.reconcile_frozen_track_with_vision(
            store_vault, start_day="2026-11-18", end_day="2026-11-18", code_commit=SHA40
        )


def test_n4_n5_supply_chain_pinning_and_gcs_prefix_condition():
    """Round-27 N4 & N5: pinned Python image digest, uv wheel SHA-256 hashes, and GCS write-prefix
    IAM Condition restricting objectCreator strictly to shadow prefixes."""
    boot = _shadow_bootstrap()
    assert boot.UV == "0.11.32"
    assert len(boot.UV_HASHES) == 4
    req_txt = boot.build_uv_requirements()
    assert f"uv=={boot.UV}" in req_txt
    for h in boot.UV_HASHES:
        assert re.fullmatch(r"[0-9a-f]{64}", h)
        assert f"--hash=sha256:{h}" in req_txt

    boot_src = (ROOT / "scripts/shadow/bootstrap.py").read_text(encoding="utf-8")
    assert "--only-binary=:all:" in boot_src
    assert "--require-hashes" in boot_src

    setup_src = (ROOT / "scripts/gcp/setup-shadow-u1.sh").read_text(encoding="utf-8")
    m_img = re.search(r'^readonly IMAGE="([^"]+)"$', setup_src, re.M)
    assert m_img is not None
    assert re.fullmatch(r"docker\.io/library/python:3\.12-slim@sha256:[0-9a-f]{64}", m_img.group(1))
    # N5: objectCreator restricted to the 3 shadow prefixes via resource.name.startsWith only
    # (never resource.type in GCS IAM condition, which disables GCS managed folders).
    m_cond = re.search(r'^readonly CREATOR_COND="([^"]+)"$', setup_src, re.M)
    assert m_cond is not None
    creator_cond = m_cond.group(1)
    assert "resource.type" not in creator_cond
    assert '--condition="expression=${CREATOR_COND},' in setup_src
    allowed_prefixes = re.findall(
        r"resource\.name\.startsWith\('projects/_/buckets/\$\{BUCKET\}/objects/([^']+)'\)",
        creator_cond,
    )
    assert set(allowed_prefixes) == {
        f"{api.RAW_PREFIX}shadow-",
        f"{api.MANIFEST_PREFIX}shadow-",
        sh.SHADOW_PREFIX,
    }
    # Verify every real write path produced by run_daily_shadow is allowed and non-shadow denied!
    for allowed_key in (
        f"{api.RAW_PREFIX}shadow-exchange-info/20261209T000500Z.jsonl.gz",
        f"{api.RAW_PREFIX}shadow-book-ticker/20261209T000500Z.jsonl.gz",
        f"{api.RAW_PREFIX}shadow-klines-30m/20261208T000000Z_20261209T000000Z.jsonl.gz",
        f"{api.RAW_PREFIX}shadow-funding/20261208T000000Z_20261209T000000Z.jsonl.gz",
        f"{api.RAW_PREFIX}shadow-orderbook-depth/20261209T000500Z.jsonl.gz",
        api.manifest_key(f"{api.RAW_PREFIX}shadow-book-ticker/20261209T000500Z.jsonl.gz"),
        f"{sh.SHADOW_DAYS_PREFIX}2026-12-09.json",
    ):
        assert any(allowed_key.startswith(p) for p in allowed_prefixes), allowed_key
    for denied_key in (
        f"{api.RAW_PREFIX}klines-30m/20261209.jsonl.gz",
        f"{api.MANIFEST_PREFIX}klines-30m/20261209.json",
        "datasets/binance-vision/um-klines-1h/v1/2026-12.r01.parquet",
        "derived/trials/T-0008/result.json",
        "ledger/approvals/1.used.json",
    ):
        assert not any(denied_key.startswith(p) for p in allowed_prefixes), denied_key

    # Round-31 §2.5 N5 polish: add conditional binding FIRST, remove unconditional SECOND,
    # and assert via get-iam-policy + N5_VERIFY_CODE that zero unconditional binding remains.
    add_pos = setup_src.index('--condition="expression=${CREATOR_COND},')
    rem_pos = setup_src.index("remove-iam-policy-binding")
    assert add_pos < rem_pos, "must add conditional binding before removing legacy unconditional"
    m_verify = re.search(r'^readonly N5_VERIFY_CODE="([^"]+)"$', setup_src, re.M)
    assert m_verify is not None
    verify_code = m_verify.group(1)
    assert "get-iam-policy" in setup_src

    sa_member = "serviceAccount:sqp-shadow-u1@demo.iam.gserviceaccount.com"
    want_expr = creator_cond.replace("${BUCKET}", "demo-sqp-data")

    def _run_verify(policy: dict) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", verify_code, sa_member, want_expr],
            input=json.dumps(policy),
            capture_output=True,
            text=True,
            check=False,
        )

    # Valid policy: only conditional objectCreator + unconditional objectViewer -> exit 0!
    ok_res = _run_verify(
        {
            "bindings": [
                {
                    "role": "roles/storage.objectCreator",
                    "members": [sa_member],
                    "condition": {"expression": want_expr, "title": "t"},
                },
                {"role": "roles/storage.objectViewer", "members": [sa_member]},
            ]
        }
    )
    assert ok_res.returncode == 0

    # Leaked legacy unconditional binding alongside conditional -> MUST FAIL!
    leaked_res = _run_verify(
        {
            "bindings": [
                {
                    "role": "roles/storage.objectCreator",
                    "members": [sa_member],
                    "condition": {"expression": want_expr, "title": "t"},
                },
                {"role": "roles/storage.objectCreator", "members": [sa_member]},
            ]
        }
    )
    assert leaked_res.returncode != 0
    assert "N5 IAM 核验失败" in leaked_res.stderr

    # Leftover broader conditional binding alongside exact CREATOR_COND -> MUST FAIL (§2.3)!
    broader_res = _run_verify(
        {
            "bindings": [
                {
                    "role": "roles/storage.objectCreator",
                    "members": [sa_member],
                    "condition": {"expression": want_expr, "title": "exact"},
                },
                {
                    "role": "roles/storage.objectCreator",
                    "members": [sa_member],
                    "condition": {
                        "expression": (
                            "resource.name.startsWith("
                            "'projects/_/buckets/demo-sqp-data/objects/raw/')"
                        ),
                        "title": "legacy-too-broad",
                    },
                },
            ]
        }
    )
    assert broader_res.returncode != 0
    assert "N5 IAM 核验失败" in broader_res.stderr

    # Missing or wrong conditional expression -> MUST FAIL!
    wrong_res = _run_verify(
        {
            "bindings": [
                {
                    "role": "roles/storage.objectCreator",
                    "members": [sa_member],
                    "condition": {"expression": "true", "title": "wrong"},
                }
            ]
        }
    )
    assert wrong_res.returncode != 0


def test_n11_per_symbol_bias_probe_and_exogenous_liquidity_terciles(
    tmp_path: Path, monkeypatch, capsys
):
    """Round-31 N11: exact 6/30-symbol 1 bps compression probe passes old group medians yet fails
    per-symbol check; <=10% failing excludes only those symbols; Vision 30d volume drives terciles;
    CLI prints counts only (zero symbol names or bps values, Rule 3)."""
    import hashlib
    import random

    from sqp import cli
    from sqp.data import build as data_build
    from sqp.shadow import u1_settlement as settle

    syms = [f"S{i:02d}USDT" for i in range(30)]
    # 6/30 symbols (20%, 2 per spread tier) compressed 1.0 bps across 1.2..4.1 bps spreads.
    compressed_6 = {syms[i] for i in (2, 7, 12, 17, 22, 27)}

    def _build_probe_outcomes(
        compressed: set[str],
        *,
        extra_short_sym: bool = False,
        tamper_spread_on_low_vol: bool = False,
    ) -> list[sh.ShadowVerifyOutcome]:
        rng = random.Random(31415)
        base_d = date(2026, 12, 9)
        outcomes: list[sh.ShadowVerifyOutcome] = []
        for d_idx in range(30):
            day_s = (base_d + timedelta(days=d_idx)).isoformat()
            q_checks: list[sh.BboCrossCheck] = []
            for idx, sym in enumerate(syms):
                is_comp = sym in compressed
                bias = 1.0 if is_comp else 0.0
                # True half-spreads span 1.2..4.1 bps; compressed symbols drop by 1.0 bps, so
                # <=30% of each tercile is affected (old tercile medians stay well below limit!).
                true_half = 1.2 + 0.1 * idx
                rec_half = round(true_half - bias, 4)
                if tamper_spread_on_low_vol:
                    rec_half = 0.5 if idx >= 20 else 3.0
                d_ask = bias + rng.gauss(0.0, 0.3)
                d_bid = bias + rng.gauss(0.0, 0.3)
                # All individual snapshots stay < 2.0 bps tol -> status == "ok"!
                d_ask = max(-1.85, min(1.85, d_ask))
                d_bid = max(-1.85, min(1.85, d_bid))
                q_checks.append(
                    sh.BboCrossCheck(
                        symbol=sym,
                        day=day_s,
                        anchor_time_ms=1_765_238_700_000,
                        anchor_source="quote_time_ms",
                        window_ms=2_000,
                        tolerance_bps=2.0,
                        tokyo_best_bid=100.0 * (1.0 - rec_half / 10_000.0),
                        tokyo_best_ask=100.0 * (1.0 + rec_half / 10_000.0),
                        tokyo_top_half_spread_bps=rec_half,
                        nearest_buy_price=100.0,
                        nearest_buy_gap_ms=40,
                        buy_vs_ask_bps=d_ask,
                        nearest_sell_price=100.0,
                        nearest_sell_gap_ms=-40,
                        sell_vs_bid_bps=-d_bid,
                        agg_implied_half_spread_bps=rec_half + 0.5 * (d_ask + d_bid),
                        window_trade_count=2,
                        status="ok",
                        detail="probe",
                        source="live_quote",
                    )
                )
            if extra_short_sym and d_idx < 10:
                # Only 10 samples (< 15 min) -> ineligible for per-symbol bias test!
                q_checks.append(
                    sh.BboCrossCheck(
                        symbol="SHORTUSDT",
                        day=day_s,
                        anchor_time_ms=1_765_238_700_000,
                        anchor_source="quote_time_ms",
                        window_ms=2_000,
                        tolerance_bps=2.0,
                        tokyo_best_bid=99.97,
                        tokyo_best_ask=100.03,
                        tokyo_top_half_spread_bps=3.0,
                        nearest_buy_price=100.03,
                        nearest_buy_gap_ms=40,
                        buy_vs_ask_bps=0.05,
                        nearest_sell_price=99.97,
                        nearest_sell_gap_ms=-40,
                        sell_vs_bid_bps=-0.05,
                        agg_implied_half_spread_bps=3.0,
                        window_trade_count=2,
                        status="ok",
                        detail="short",
                        source="live_quote",
                    )
                )
            outcomes.append(
                sh.ShadowVerifyOutcome(
                    day=day_s,
                    code_commit=SHA40,
                    out_key=f"derived/shadow/u1-h0009/depth-checks/{day_s}.json",
                    written=False,
                    depth_checks=[],
                    bbo_checks=[],
                    quote_bbo_checks=q_checks,
                )
            )
        return outcomes

    # 1. Model B Round-31 §3.2 exact probe: old group medians ALL pass, N11 catches all 6/30!
    store = LocalStore(tmp_path / "probe6")
    probe_out = settle.audit_g5_bbo_settlement(
        store,
        start_day="2026-12-09",
        end_day="2027-01-07",
        code_commit=SHA40,
        outcomes=_build_probe_outcomes(compressed_6),
    )
    assert all(g.passed for g in probe_out.tercile_groups), "old terciles must pass on 6/30 probe"
    assert all(g.passed for g in probe_out.source_groups), "old source group must pass on probe"
    assert probe_out.eligible_symbol_count == 30
    assert probe_out.failed_symbol_count == 6
    assert probe_out.failed_symbol_ratio == 0.2
    assert probe_out.symbol_gate_passed is False
    assert probe_out.passed is False
    assert "symbol_bias_failure_rate_exceeds_limit:6/30" in probe_out.fail_reasons
    sym_map = {s.symbol: s for s in probe_out.symbol_checks}
    for s in syms:
        if s in compressed_6:
            assert sym_map[s].passed is False and sym_map[s].cost_conclusion_allowed is False
        else:
            assert sym_map[s].passed is True and sym_map[s].cost_conclusion_allowed is True

    # 2. Sub-10% (2/30 = 6.7%) + short-lived symbol (< 15 samples): overall passes, 2 excluded!
    compressed_2 = {syms[0], syms[1]}
    sub10_out = settle.audit_g5_bbo_settlement(
        LocalStore(tmp_path / "probe2"),
        start_day="2026-12-09",
        end_day="2027-01-07",
        code_commit=SHA40,
        outcomes=_build_probe_outcomes(compressed_2, extra_short_sym=True),
    )
    assert sub10_out.eligible_symbol_count == 30
    assert sub10_out.failed_symbol_count == 2
    assert sub10_out.symbol_gate_passed is True
    assert sub10_out.passed is True
    s2_map = {s.symbol: s for s in sub10_out.symbol_checks}
    assert s2_map[syms[0]].passed is False and s2_map[syms[0]].cost_conclusion_allowed is False
    assert s2_map[syms[1]].passed is False and s2_map[syms[1]].cost_conclusion_allowed is False
    assert s2_map["SHORTUSDT"].eligible is False
    assert s2_map["SHORTUSDT"].passed is None
    assert s2_map["SHORTUSDT"].cost_conclusion_allowed is False

    # 3. Exogenous liquidity terciles from committed forward Vision `um-klines-1h` (2026-11):
    # S00..S09 = $50M/day, S10..S19 = $5M/day, S20..S29 = $1.2M/day. Even if Tokyo tampers
    # S20..S29's recorded half-spread down to 0.5 bps, exogenous volume pins them in tercile_wide!
    store_vis = LocalStore(tmp_path / "exog_vis")
    k_rows: list[tuple] = []
    for d_off in range(5):
        bar_t = datetime(2026, 11, 15 + d_off, 0, 0, tzinfo=UTC)
        for idx, sym in enumerate(syms):
            qv = 50_000_000.0 if idx < 10 else (5_000_000.0 if idx < 20 else 1_200_000.0)
            k_rows.append(
                (
                    sym,
                    bar_t,
                    bar_t + timedelta(minutes=59, milliseconds=999),
                    bar_t + timedelta(hours=1),
                    100.0,
                    100.5,
                    99.5,
                    100.0,
                    qv / 100.0,
                    qv,
                )
            )
    k_df = pl.DataFrame(
        k_rows,
        orient="row",
        schema={
            "symbol": pl.String,
            "open_time": TIME,
            "close_time": TIME,
            "knowable_time": TIME,
            "open": pl.Float64,
            "high": pl.Float64,
            "low": pl.Float64,
            "close": pl.Float64,
            "volume": pl.Float64,
            "quote_volume": pl.Float64,
        },
    )
    buf = io.BytesIO()
    k_df.write_parquet(buf)
    raw_pq = buf.getvalue()
    pkey = f"{data_build.DATASET_PREFIX}um-klines-1h/{data_build.VERSION}/2026-11.r01.parquet"
    store_vis.put(pkey, raw_pq)
    store_vis.put(
        data_build.checksum_key(pkey),
        json.dumps(
            {"key": pkey, "bytes": len(raw_pq), "sha256": hashlib.sha256(raw_pq).hexdigest()}
        ).encode(),
    )
    store_vis.put(
        pkey.removesuffix(".parquet") + ".inputs.json", json.dumps({"inputs": []}).encode()
    )

    exog_out = settle.audit_g5_bbo_settlement(
        store_vis,
        start_day="2026-12-09",
        end_day="2027-01-07",
        code_commit=SHA40,
        outcomes=_build_probe_outcomes(set(), tamper_spread_on_low_vol=True),
    )
    assert exog_out.tercile_grouping_basis == "exogenous_vision_30d_volume"
    assert exog_out.passed is True
    # S20..S29 (fake 0.5 bps spread, lowest Vision volume) MUST stay in tercile_wide!
    t_by = {g.group_name: g for g in exog_out.tercile_groups}
    assert t_by["tercile_wide"].median_recorded_half_spread_bps == 0.5
    assert t_by["tercile_tight"].median_recorded_half_spread_bps == 3.0

    # 4. CLI `sqp shadow settle-audit` returns exit 1 and prints ZERO symbol names / bps values!
    monkeypatch.setattr(settle, "audit_g5_bbo_settlement", lambda *a, **kw: probe_out)
    rc = cli.main(
        [
            "shadow",
            "settle-audit",
            "--local",
            str(tmp_path / "probe6"),
            "--start-date",
            "2026-12-09",
            "--end-date",
            "2027-01-07",
            "--code-commit",
            SHA40,
        ]
    )
    cli_out = capsys.readouterr().out
    assert rc == 1
    assert "单合约偏差检验：达标样本合约 30 个，不通过 6 个（单合约门禁 不过）" in cli_out
    for sym in syms:
        assert sym not in cli_out
    for canary in ("1.02", "0.94", "1.07", "2.0", "3.0"):
        assert canary not in cli_out


def test_n13_short_window_zero_eligible_symbols_and_one_sided_min_samples(
    tmp_path: Path, monkeypatch, capsys
):
    """Round-32 N13 & §3.2: 10-day probe with 0 eligible symbols fails closed (never empty pass);
    CLI rejects <28-day windows with exit 2; <10 one-sided samples marked insufficient."""
    import random

    from sqp import cli
    from sqp.shadow import u1_settlement as settle

    syms = [f"S{i:02d}USDT" for i in range(30)]
    compressed_6 = {syms[i] for i in (2, 7, 12, 17, 22, 27)}
    rng = random.Random(32001)
    base_d = date(2026, 12, 9)

    # 1. Exact Model B Round-32 §3.1 10-day probe: 6/30 symbols compressed 1 bps across terciles.
    #    Old tercile/source medians pass, eligible_symbol_count == 0 -> N13 MUST FAIL!
    outcomes_10d: list[sh.ShadowVerifyOutcome] = []
    for d_idx in range(10):
        day_s = (base_d + timedelta(days=d_idx)).isoformat()
        q_checks: list[sh.BboCrossCheck] = []
        for idx, sym in enumerate(syms):
            bias = 1.0 if sym in compressed_6 else 0.0
            rec_half = round((1.2 + 0.1 * idx) - bias, 4)
            d_ask = max(-1.85, min(1.85, bias + rng.gauss(0.0, 0.3)))
            d_bid = max(-1.85, min(1.85, bias + rng.gauss(0.0, 0.3)))
            q_checks.append(
                sh.BboCrossCheck(
                    symbol=sym,
                    day=day_s,
                    anchor_time_ms=1_765_238_700_000,
                    anchor_source="quote_time_ms",
                    window_ms=2_000,
                    tolerance_bps=2.0,
                    tokyo_best_bid=100.0 * (1.0 - rec_half / 10_000.0),
                    tokyo_best_ask=100.0 * (1.0 + rec_half / 10_000.0),
                    tokyo_top_half_spread_bps=rec_half,
                    nearest_buy_price=100.0,
                    nearest_buy_gap_ms=40,
                    buy_vs_ask_bps=d_ask,
                    nearest_sell_price=100.0,
                    nearest_sell_gap_ms=-40,
                    sell_vs_bid_bps=-d_bid,
                    agg_implied_half_spread_bps=rec_half + 0.5 * (d_ask + d_bid),
                    window_trade_count=2,
                    status="ok",
                    detail="probe-10d",
                    source="live_quote",
                )
            )
        outcomes_10d.append(
            sh.ShadowVerifyOutcome(
                day=day_s,
                code_commit=SHA40,
                out_key=f"derived/shadow/u1-h0009/depth-checks/{day_s}.json",
                written=False,
                depth_checks=[],
                bbo_checks=[],
                quote_bbo_checks=q_checks,
            )
        )

    out_10d = settle.audit_g5_bbo_settlement(
        LocalStore(tmp_path / "p10"),
        start_day="2026-12-09",
        end_day="2026-12-18",
        code_commit=SHA40,
        outcomes=outcomes_10d,
    )
    assert all(g.passed for g in out_10d.tercile_groups)
    assert all(g.passed for g in out_10d.source_groups)
    assert out_10d.eligible_symbol_count == 0
    assert out_10d.symbol_gate_passed is False
    assert out_10d.passed is False
    assert "symbol_bias_no_eligible_symbols" in out_10d.fail_reasons

    # 2. CLI rejects < 28-day windows (10 days and 27 days) with exit code 2!
    for end_short in ("2026-12-18", "2027-01-04"):
        rc_short = cli.main(
            [
                "shadow",
                "settle-audit",
                "--local",
                str(tmp_path / "cli_short"),
                "--start-date",
                "2026-12-09",
                "--end-date",
                end_short,
                "--code-commit",
                SHA40,
            ]
        )
        out_short = capsys.readouterr().out
        assert rc_short == 2
        assert "窗口过短" in out_short

    # 28-day boundary (2026-12-09..2027-01-05) passes the CLI length check!
    called_28d: list[tuple[str, str]] = []

    def _fake_audit(store, *, start_day, end_day, code_commit, min_coverage_rate, rehearsal=False):
        assert rehearsal is False
        called_28d.append((start_day, end_day))
        return settle.SettlementAuditOutcome(
            start_day=start_day,
            end_day=end_day,
            code_commit=code_commit,
            out_key="derived/shadow/u1-h0009/settlement-audits/28d.json",
            written=True,
            days_audited=28,
            total_snapshots=840,
            hard_error_count=0,
            missing_archive_count=0,
            tercile_groups=[],
            source_groups=[],
            passed=True,
            fail_reasons=(),
            eligible_symbol_count=30,
            failed_symbol_count=0,
            symbol_gate_passed=True,
        )

    monkeypatch.setattr(settle, "audit_g5_bbo_settlement", _fake_audit)
    rc_28d = cli.main(
        [
            "shadow",
            "settle-audit",
            "--local",
            str(tmp_path / "cli_28d"),
            "--start-date",
            "2026-12-09",
            "--end-date",
            "2027-01-05",
            "--code-commit",
            SHA40,
        ]
    )
    capsys.readouterr()
    assert rc_28d == 0
    assert called_28d == [("2026-12-09", "2027-01-05")]

    # 3. Round-32 §3.2: symbol with 20 matched trades but only 2 bid samples (< 10 per side)
    #    is marked insufficient (eligible=False, passed=None, cost_conclusion_allowed=False).
    sparse_side_checks: list[sh.BboCrossCheck] = []
    for d_idx in range(20):
        day_s = (base_d + timedelta(days=d_idx)).isoformat()
        has_bid = d_idx < 2
        sparse_side_checks.append(
            sh.BboCrossCheck(
                symbol="SPARSEBIDUSDT",
                day=day_s,
                anchor_time_ms=1_765_238_700_000,
                anchor_source="quote_time_ms",
                window_ms=2_000,
                tolerance_bps=2.0,
                tokyo_best_bid=99.97,
                tokyo_best_ask=100.03,
                tokyo_top_half_spread_bps=3.0,
                nearest_buy_price=100.03,
                nearest_buy_gap_ms=40,
                buy_vs_ask_bps=0.05,
                nearest_sell_price=99.97 if has_bid else None,
                nearest_sell_gap_ms=-40 if has_bid else None,
                sell_vs_bid_bps=-1.2 if has_bid else None,  # 2 noisy bid samples!
                agg_implied_half_spread_bps=3.0 if has_bid else None,
                window_trade_count=2 if has_bid else 1,
                status="ok" if has_bid else "one_sided_ok",
                detail="sparse-bid",
                source="live_quote",
            )
        )
    sym_res = settle._evaluate_symbol(
        "SPARSEBIDUSDT",
        sparse_side_checks,
        symbol_min_samples=15,
        symbol_min_side_samples=10,
        bias_floor_bps=0.5,
        bias_spread_fraction=0.25,
        symbol_se_multiplier=3.0,
        bootstrap_draws=200,
        seed=42,
    )
    assert sym_res.trade_matched_count == 20
    assert sym_res.n_ask_samples == 20 and sym_res.n_bid_samples == 2
    assert sym_res.eligible is False
    assert sym_res.passed is None
    assert sym_res.cost_conclusion_allowed is False


def test_n14_rehearsal_mode_never_returns_zero_and_isolates_storage_prefix(
    tmp_path: Path, monkeypatch, capsys
):
    """Round-33 N14: --rehearsal permits <28-day windows, writes strictly under
    derived/shadow/u1-h0009/rehearsal/ (including per-day depth-checks), NEVER returns exit 0
    (returns 3 when clean and 1 on any failure), and closes 0-rebalance-day empty pass."""
    import hashlib
    from dataclasses import asdict

    from sqp import cli
    from sqp.data import build as data_build

    base_d = date(2026, 12, 9)
    syms = ["RH0USDT", "RH1USDT", "RH2USDT"]
    agg_zips: dict[str, bytes] = {}
    k1m_zips: dict[str, bytes] = {}

    # 1. Build 15 real shadow days (2026-12-09..2026-12-23, < 28 days) with clean Vision archives.
    store_15d = LocalStore(tmp_path / "rehearsal_15d")
    prev_h = sh.GENESIS_HASH
    for d_idx in range(15):
        day_s = (base_d + timedelta(days=d_idx)).isoformat()
        e_ms = int(datetime.fromisoformat(f"{day_s}T00:05:00+00:00").timestamp() * 1000)
        fetched_at = f"{day_s}T00:05:00Z"
        quotes = {
            sym: asdict(
                sh.BookQuote(
                    symbol=sym,
                    bid_price=99.98,
                    bid_qty=50.0,
                    ask_price=100.02,
                    ask_qty=50.0,
                    mid_price=100.0,
                    half_spread_bps=2.0,
                    top_bid_notional_usd=4999.0,
                    top_ask_notional_usd=5001.0,
                    quote_time_ms=e_ms,
                    fetched_at=fetched_at,
                    valid=True,
                )
            )
            for sym in syms
        }
        rec = {
            "schema_version": 1,
            "day": day_s,
            "is_rebalance_day": False,
            "prev_hash": prev_h,
            "orderbook_depths": {},
            "live_quotes": quotes,
        }
        rec["hash"] = sh.canonical_record_hash(rec)
        prev_h = rec["hash"]
        store_15d.put(f"{sh.SHADOW_DAYS_PREFIX}{day_s}.json", json.dumps(rec).encode())

        agg_csv = (
            "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
            f"1,100.02,1.0,1,1,{e_ms + 50},false\n"
            f"2,99.98,1.0,2,2,{e_ms - 50},true\n"
        ).encode()
        agg_zips[day_s] = _make_zip_with_comment("agg.csv", agg_csv, b"")
        k1m_rows = ["open_time,open,high,low,close,volume,close_time"]
        for m_off in range(30, 0, -1):
            t_m = e_ms - m_off * 60_000
            p_m = 100.0 + (0.01 if m_off % 2 == 0 else -0.01)
            k1m_rows.append(f"{t_m},{p_m},{p_m + 0.01},{p_m - 0.01},{p_m},10,{t_m + 59999}")
        k1m_zips[day_s] = _make_zip_with_comment(
            "k1m.csv", ("\n".join(k1m_rows) + "\n").encode(), b""
        )

    def _fetch_clean(url: str, **kw) -> bytes:
        for d_s, blob in agg_zips.items():
            if f"-aggTrades-{d_s}.zip" in url:
                return blob
        for d_s, blob in k1m_zips.items():
            if f"-1m-{d_s}.zip" in url:
                return blob
        raise OSError("404")

    monkeypatch.setattr(sh.vision, "http_get", _fetch_clean)

    # Formal mode MUST still refuse the 15-day window (exit 2) and write NOTHING!
    rc_formal_short = cli.main(
        [
            "shadow",
            "settle-audit",
            "--local",
            str(tmp_path / "rehearsal_15d"),
            "--start-date",
            "2026-12-09",
            "--end-date",
            "2026-12-23",
            "--code-commit",
            SHA40,
        ]
    )
    capsys.readouterr()
    assert rc_formal_short == 2
    assert not store_15d.keys(sh.SHADOW_SETTLEMENT_PREFIX)
    assert not store_15d.keys(sh.SHADOW_DEPTH_CHECKS_PREFIX)
    assert not store_15d.keys(sh.SHADOW_REHEARSAL_PREFIX)

    # Rehearsal mode allows 15-day window, exits 3 (NEVER 0!), writes strictly under rehearsal/!
    rc_reh_ok = cli.main(
        [
            "shadow",
            "settle-audit",
            "--rehearsal",
            "--local",
            str(tmp_path / "rehearsal_15d"),
            "--start-date",
            "2026-12-09",
            "--end-date",
            "2026-12-23",
            "--code-commit",
            SHA40,
        ]
    )
    out_reh = capsys.readouterr().out
    assert rc_reh_ok == 3
    assert "演练审计（不作正式结算" in out_reh
    assert "演练完成（不作正式结算，退出码 3）" in out_reh
    for sym in syms:
        assert sym not in out_reh  # Rule 3: zero symbol names in CLI stdout
    for canary in ("99.98", "100.02"):
        assert canary not in out_reh

    # Complete storage isolation: ZERO files under formal prefixes, ALL files under rehearsal/!
    assert not store_15d.keys(sh.SHADOW_SETTLEMENT_PREFIX)
    assert not store_15d.keys(sh.SHADOW_DEPTH_CHECKS_PREFIX)
    assert not store_15d.keys(sh.SHADOW_RECONCILE_PREFIX)
    reh_audits = store_15d.keys(sh.SHADOW_REHEARSAL_SETTLEMENT_PREFIX)
    reh_depths = store_15d.keys(sh.SHADOW_REHEARSAL_DEPTH_CHECKS_PREFIX)
    assert reh_audits == [f"{sh.SHADOW_REHEARSAL_SETTLEMENT_PREFIX}2026-12-09_2026-12-23.json"]
    assert len(reh_depths) == 15
    rep = json.loads(store_15d.get(reh_audits[0]))
    assert rep["mode"] == "rehearsal"
    assert rep["rehearsal"] is True
    assert rep["passed"] is True
    assert rep["settlement_valid"] is False

    # Rehearsal on >= 28-day window STILL returns 3 (NEVER 0!) and stays under rehearsal/!
    rc_reh_30 = cli.main(
        [
            "shadow",
            "settle-audit",
            "--rehearsal",
            "--local",
            str(tmp_path / "rehearsal_15d"),
            "--start-date",
            "2026-12-09",
            "--end-date",
            "2027-01-07",
            "--code-commit",
            SHA40,
        ]
    )
    capsys.readouterr()
    assert rc_reh_30 == 3
    assert not store_15d.keys(sh.SHADOW_SETTLEMENT_PREFIX)

    # Rehearsal failures (10d zero eligible symbols, missing archives, empty store, bad commit,
    # inverted dates) MUST ALL return 1 (NEVER 0!).
    rc_reh_10d = cli.main(
        [
            "shadow",
            "settle-audit",
            "--rehearsal",
            "--local",
            str(tmp_path / "rehearsal_15d"),
            "--start-date",
            "2026-12-09",
            "--end-date",
            "2026-12-18",
            "--code-commit",
            SHA40,
        ]
    )
    out_10d = capsys.readouterr().out
    assert rc_reh_10d == 1
    assert "symbol_bias_no_eligible_symbols" in out_10d

    monkeypatch.setattr(sh.vision, "http_get", lambda url, **kw: (_ for _ in ()).throw(OSError()))
    rc_reh_miss = cli.main(
        [
            "shadow",
            "settle-audit",
            "--rehearsal",
            "--local",
            str(tmp_path / "rehearsal_15d"),
            "--start-date",
            "2026-12-09",
            "--end-date",
            "2026-12-23",
            "--code-commit",
            SHA40,
        ]
    )
    capsys.readouterr()
    assert rc_reh_miss == 1

    for bad_args in (
        ["--start-date", "2026-12-09", "--end-date", "2026-12-23", "--code-commit", "main"],
        ["--start-date", "2026-12-23", "--end-date", "2026-12-09", "--code-commit", SHA40],
        ["--start-date", "2027-02-01", "--end-date", "2027-02-15", "--code-commit", SHA40],
    ):
        rc_err = cli.main(
            [
                "shadow",
                "settle-audit",
                "--rehearsal",
                "--local",
                str(tmp_path / "rehearsal_15d"),
                *bad_args,
            ]
        )
        capsys.readouterr()
        assert rc_err == 1

    # 2. reconcile-vision --rehearsal & 0-rebalance-day guard (no empty pass!).
    LocalStore(tmp_path / "rehearsal_rec")
    # Empty / 0-rebalance-day window: formal exits 2 (never 0!), rehearsal exits 1 (never 0!).
    rc_rec_zero_formal = cli.main(
        [
            "shadow",
            "reconcile-vision",
            "--local",
            str(tmp_path / "rehearsal_rec"),
            "--start-date",
            "2026-12-10",
            "--end-date",
            "2026-12-11",
            "--code-commit",
            SHA40,
        ]
    )
    capsys.readouterr()
    assert rc_rec_zero_formal == 2
    rc_rec_zero_reh = cli.main(
        [
            "shadow",
            "reconcile-vision",
            "--rehearsal",
            "--local",
            str(tmp_path / "rehearsal_rec"),
            "--start-date",
            "2026-12-10",
            "--end-date",
            "2026-12-11",
            "--code-commit",
            SHA40,
        ]
    )
    capsys.readouterr()
    assert rc_rec_zero_reh == 1

    # Build a clean matched Vision rebalance day and verify reconcile-vision --rehearsal exits 3!
    rebalance = datetime(2026, 12, 9, 0, 1, tzinfo=UTC)
    rec_syms = [f"R{i:02d}USDT" for i in range(24)]
    k_rows: list[tuple] = []
    f_rows: list[tuple] = []
    cur = datetime(2026, 11, 4, 0, 0, tzinfo=UTC)
    while cur < datetime(2026, 12, 9, 0, 0, tzinfo=UTC):
        h_idx = int((cur - datetime(2026, 11, 4, 0, 0, tzinfo=UTC)).total_seconds() // 3600)
        for i, sym in enumerate(rec_syms):
            c = (10.0 + i * 0.5) * (1.0 + 0.004 * ((h_idx + i) % 3 - 1))
            qv = (1_500_000.0 + i * 400_000.0) / 24.0
            k_rows.append(
                (
                    sym,
                    cur,
                    cur + timedelta(minutes=59, milliseconds=999),
                    cur + timedelta(hours=1),
                    c,
                    c * 1.002,
                    c * 0.998,
                    c,
                    qv / c,
                    qv,
                )
            )
            if cur.hour in (0, 8, 16):
                f_rows.append((sym, cur, cur, 8, -0.0004 + i * 0.00004))
        cur += timedelta(hours=1)
    for i, sym in enumerate(rec_syms):
        f_rows.append(
            (
                sym,
                datetime(2026, 12, 9, 0, 0, tzinfo=UTC),
                datetime(2026, 12, 9, 0, 0, tzinfo=UTC),
                8,
                -0.0004 + i * 0.00004,
            )
        )
    k_df = pl.DataFrame(
        k_rows,
        orient="row",
        schema={
            "symbol": pl.String,
            "open_time": TIME,
            "close_time": TIME,
            "knowable_time": TIME,
            "open": pl.Float64,
            "high": pl.Float64,
            "low": pl.Float64,
            "close": pl.Float64,
            "volume": pl.Float64,
            "quote_volume": pl.Float64,
        },
    )
    f_df = pl.DataFrame(
        f_rows,
        orient="row",
        schema={
            "symbol": pl.String,
            "calc_time": TIME,
            "knowable_time": TIME,
            "funding_interval_hours": pl.Int64,
            "funding_rate": pl.Float64,
        },
    )
    expected_w = sh.compute_h0009_frozen_weights(k_df, f_df, rebalance)
    store_rec_ok = LocalStore(tmp_path / "rehearsal_rec_ok")
    for month, m_start, m_end in (
        ("2026-11", datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 12, 1, tzinfo=UTC)),
        ("2026-12", datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC)),
    ):
        for ds_name, df_part in (
            (
                "um-klines-1h",
                k_df.filter((pl.col("open_time") >= m_start) & (pl.col("open_time") < m_end)),
            ),
            (
                "um-funding",
                f_df.filter((pl.col("calc_time") >= m_start) & (pl.col("calc_time") < m_end)),
            ),
        ):
            buf = io.BytesIO()
            df_part.write_parquet(buf)
            raw = buf.getvalue()
            pkey = f"{data_build.DATASET_PREFIX}{ds_name}/{data_build.VERSION}/{month}.r01.parquet"
            store_rec_ok.put(pkey, raw)
            store_rec_ok.put(
                data_build.checksum_key(pkey),
                json.dumps(
                    {"key": pkey, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
                ).encode(),
            )
            store_rec_ok.put(
                pkey.removesuffix(".parquet") + ".inputs.json", json.dumps({"inputs": []}).encode()
            )
    day_rec = {
        "schema_version": 1,
        "day": "2026-12-09",
        "is_rebalance_day": True,
        "prev_hash": sh.GENESIS_HASH,
        "frozen_t0006": {"weights": expected_w},
    }
    day_rec["hash"] = sh.canonical_record_hash(day_rec)
    store_rec_ok.put(f"{sh.SHADOW_DAYS_PREFIX}2026-12-09.json", json.dumps(day_rec).encode())

    rc_rec_reh_ok = cli.main(
        [
            "shadow",
            "reconcile-vision",
            "--rehearsal",
            "--local",
            str(tmp_path / "rehearsal_rec_ok"),
            "--start-date",
            "2026-12-09",
            "--end-date",
            "2026-12-09",
            "--code-commit",
            SHA40,
        ]
    )
    out_rec_ok = capsys.readouterr().out
    assert rc_rec_reh_ok == 3
    assert "演练对账（不作正式结算" in out_rec_ok
    assert "演练完成（不作正式结算，退出码 3）" in out_rec_ok
    for sym in expected_w:
        assert sym not in out_rec_ok
    assert not store_rec_ok.keys(sh.SHADOW_RECONCILE_PREFIX)
    reh_rec_keys = store_rec_ok.keys(sh.SHADOW_REHEARSAL_RECONCILE_PREFIX)
    assert reh_rec_keys == [f"{sh.SHADOW_REHEARSAL_RECONCILE_PREFIX}2026-12-09_2026-12-09.json"]
    rec_rep = json.loads(store_rec_ok.get(reh_rec_keys[0]))
    assert rec_rep["mode"] == "rehearsal"
    assert rec_rep["rehearsal"] is True
    assert rec_rep["passed"] is True
    assert rec_rep["settlement_valid"] is False

    # Missing Vision month under --rehearsal returns 1 (never 0!).
    store_rec_miss = LocalStore(tmp_path / "rehearsal_rec_miss")
    store_rec_miss.put(f"{sh.SHADOW_DAYS_PREFIX}2026-12-09.json", json.dumps(day_rec).encode())
    rc_rec_reh_miss = cli.main(
        [
            "shadow",
            "reconcile-vision",
            "--rehearsal",
            "--local",
            str(tmp_path / "rehearsal_rec_miss"),
            "--start-date",
            "2026-12-09",
            "--end-date",
            "2026-12-09",
            "--code-commit",
            SHA40,
        ]
    )
    capsys.readouterr()
    assert rc_rec_reh_miss == 1
    assert not store_rec_miss.keys(sh.SHADOW_RECONCILE_PREFIX)


def _parse_workflow_yaml(text: str) -> dict[str, object]:
    """Minimal indentation-aware parser for GitHub Actions workflow YAML (zero external deps)."""
    lines = text.splitlines()
    top_keys: dict[str, list[str]] = {}
    cur_top: str | None = None
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace() and ":" in line:
            k, _, rest = line.partition(":")
            cur_top = k.strip()
            top_keys[cur_top] = [rest.strip()] if rest.strip() else []
        elif cur_top is not None:
            top_keys[cur_top].append(line)

    # Parse `on:` triggers and `workflow_dispatch.inputs` names
    on_triggers: list[str] = []
    dispatch_inputs: dict[str, dict[str, str]] = {}
    in_inputs = False
    cur_input: str | None = None
    for line in top_keys.get("on", []):
        indent = len(line) - len(line.lstrip())
        s = line.strip()
        if indent == 2 and s.endswith(":"):
            on_triggers.append(s[:-1])
            in_inputs = False
        elif indent == 4 and s == "inputs:":
            in_inputs = True
        elif in_inputs and indent == 6 and s.endswith(":"):
            cur_input = s[:-1]
            dispatch_inputs[cur_input] = {}
        elif in_inputs and cur_input and indent == 8 and ":" in s:
            ik, _, iv = s.partition(":")
            dispatch_inputs[cur_input][ik.strip()] = iv.strip().strip('"')

    # Parse `jobs.settle` timeout-minutes and `steps` list (name, uses, env, run block).
    timeout_min: int | None = None
    steps: list[dict[str, object]] = []
    job_lines = top_keys.get("jobs", [])
    i = 0
    while i < len(job_lines):
        line = job_lines[i]
        s = line.strip()
        if s.startswith("timeout-minutes:"):
            timeout_min = int(s.split(":", 1)[1].strip())
        if re.match(r"^ {6}- ", line):
            step: dict[str, object] = {"env": {}, "with": {}, "run": ""}
            first = line[8:]
            if ":" in first:
                fk, _, fv = first.partition(":")
                step[fk.strip()] = fv.strip()
            i += 1
            while i < len(job_lines) and not re.match(r"^ {6}- ", job_lines[i]):
                sub = job_lines[i]
                sub_s = sub.strip()
                sub_ind = len(sub) - len(sub.lstrip())
                if sub_ind == 8 and sub_s == "run: |":
                    i += 1
                    run_lines: list[str] = []
                    while i < len(job_lines) and (
                        not job_lines[i].strip()
                        or len(job_lines[i]) - len(job_lines[i].lstrip()) >= 10
                    ):
                        run_lines.append(job_lines[i][10:] if len(job_lines[i]) >= 10 else "")
                        i += 1
                    step["run"] = "\n".join(run_lines)
                    continue
                if sub_ind == 8 and sub_s in ("env:", "with:"):
                    block_key = sub_s[:-1]
                    i += 1
                    kv_map: dict[str, str] = {}
                    while i < len(job_lines) and (
                        len(job_lines[i]) - len(job_lines[i].lstrip()) >= 10
                    ):
                        ek, _, ev = job_lines[i].strip().partition(":")
                        kv_map[ek.strip()] = ev.strip()
                        i += 1
                    step[block_key] = kv_map
                    continue
                if sub_ind == 8 and ":" in sub_s:
                    sk, _, sv = sub_s.partition(":")
                    step[sk.strip()] = sv.strip()
                i += 1
            steps.append(step)
            continue
        i += 1

    return {
        "top_keys": top_keys,
        "on_triggers": on_triggers,
        "inputs": dispatch_inputs,
        "timeout_minutes": timeout_min,
        "steps": steps,
    }


def test_n14_n15_n16_settlement_workflow_yaml_ancestor_ledger_and_continuity(tmp_path: Path):
    """N14–N16 & Round-36 §4: parse `.github/workflows/g5-settlement.yml`, verify checkout uses
    `expected_commit` (`fetch-depth: 0`), `git merge-base --is-ancestor`, register-after-rehearsal
    (`g5_deployed_commit` required in both modes; `g5_settlement_commit` only in formal mode),
    and run the real extracted N16 continuity & deployed-commit step."""
    from datetime import date, timedelta

    from sqp import ledger
    from sqp.research import trials as trials_mod

    wf_path = ROOT / ".github/workflows/g5-settlement.yml"
    wf_text = wf_path.read_text(encoding="utf-8")
    parsed = _parse_workflow_yaml(wf_text)

    # 1. Structural assertions from parsed YAML.
    assert parsed["on_triggers"] == ["workflow_dispatch"]
    inputs = parsed["inputs"]
    assert isinstance(inputs, dict)
    for req_in in ("mode", "start_date", "end_date", "expected_commit"):
        assert req_in in inputs and inputs[req_in]["required"] == "true"
    assert inputs["mode"]["default"] == "rehearsal"
    assert "reconcile_start_date" in inputs and "reconcile_end_date" in inputs

    timeout_min = parsed["timeout_minutes"]
    assert isinstance(timeout_min, int) and timeout_min >= 180

    top_keys = parsed["top_keys"]
    assert isinstance(top_keys, dict)
    conc_text = "\n".join(top_keys["concurrency"])
    assert "group: g5-settlement" in conc_text
    assert "cancel-in-progress: false" in conc_text
    perm_text = "\n".join(top_keys["permissions"])
    assert "contents: read" in perm_text and "id-token: write" in perm_text

    steps = parsed["steps"]
    assert isinstance(steps, list) and len(steps) >= 10
    uses_list = [str(st["uses"]) for st in steps if "uses" in st]
    assert len(uses_list) == 3
    for u in uses_list:
        ref = u.split("#", 1)[0].strip()
        assert re.fullmatch(r"[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+@[0-9a-f]{40}", ref), ref

    # N15 §2.2 #1 & #4: actions/checkout MUST check out `${{ inputs.expected_commit }}` directly!
    checkout_steps = [st for st in steps if str(st.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkout_steps) == 1
    checkout_with = checkout_steps[0]["with"]
    assert isinstance(checkout_with, dict)
    assert checkout_with.get("ref") == "${{ inputs.expected_commit }}"
    assert checkout_with.get("fetch-depth") == "0"
    assert checkout_with.get("persist-credentials") == "false"

    # No direct `${{ inputs.* }}` interpolation inside any shell `run:` script!
    for st in steps:
        assert "${{ inputs." not in str(st.get("run", ""))

    names_in_order = [str(st.get("name", "")) for st in steps]
    n16_name = "校验窗口连续无缺日与部署提交号一致（N16）"
    audit_name = "运行 G5 聚合与单合约 BBO 结算审计（settle-audit）"
    assert names_in_order.index(n16_name) < names_in_order.index(audit_name)

    by_name = {str(st.get("name", "")): st for st in steps}
    guard_script = str(by_name["校验主分支与输入参数"]["run"])
    ancestor_script = str(by_name["核对提交号为 main 祖先并校对账本登记"]["run"])
    n16_script = str(by_name[n16_name]["run"])
    audit_script = str(by_name[audit_name]["run"])
    reconcile_script = str(by_name["运行 G5 冻结轨 T+1 Vision 月度对账（reconcile-vision）"]["run"])
    summary_script = str(by_name["写入非数值运行摘要"]["run"])

    assert 'git merge-base --is-ancestor "$EXPECTED_COMMIT" origin/main' in ancestor_script
    assert "g5_settlement_commit" in ancestor_script
    assert "g5_deployed_commit" in ancestor_script
    assert "GITHUB_RUN_ID" in summary_script
    assert "EXPECTED_DEPLOYED_COMMIT" in summary_script
    # N16 step MUST run unconditionally (no `if:` restricting to formal only).
    assert "if" not in by_name[n16_name]

    def _run_bash(
        script: str, env_vars: dict[str, str], *, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        base_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **env_vars}
        return subprocess.run(
            ["bash", "-c", script],
            env=base_env,
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )

    # 2. Execute extracted Step 1 input/branch guard in real bash subprocess!
    valid_env = {
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_SHA": "b" * 40,
        "EXPECTED_COMMIT": SHA40,  # N15: historical commit != GITHUB_SHA is allowed here!
        "MODE": "formal",
        "START_DATE": "2026-12-08",
        "END_DATE": "2027-01-06",
        "RECONCILE_START_DATE": "2026-12-08",
        "RECONCILE_END_DATE": "2026-12-31",
    }
    assert _run_bash(guard_script, valid_env).returncode == 0

    for bad_sha in ("main", SHA40.upper(), "", "deadbeef"):
        r = _run_bash(guard_script, {**valid_env, "EXPECTED_COMMIT": bad_sha})
        assert r.returncode != 0, bad_sha

    r_branch = _run_bash(guard_script, {**valid_env, "GITHUB_REF": "refs/heads/feature"})
    assert r_branch.returncode != 0 and "main 分支" in r_branch.stdout

    assert _run_bash(guard_script, {**valid_env, "MODE": "bypass"}).returncode != 0
    assert _run_bash(guard_script, {**valid_env, "START_DATE": "2027-01-07"}).returncode != 0
    assert (
        _run_bash(
            guard_script,
            {
                **valid_env,
                "RECONCILE_START_DATE": "2026-12-20",
                "RECONCILE_END_DATE": "2026-12-10",
            },
        ).returncode
        != 0
    )

    # 3. N15 + Round-36 §4: Execute extracted Step 3 in a REAL temporary git repo!
    def _git(repo_dir: Path, *args: str) -> str:
        res = subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            capture_output=True,
            text=True,
            check=True,
        )
        return res.stdout.strip()

    deployed_sha = "815d69da1dc2b44c4c46f7cd02e6dfdf9fc81c40"
    origin_bare = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin_bare)], check=True)
    subprocess.run(["git", "clone", str(origin_bare), str(work)], check=True)
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Test")

    # Commit A: candidate frozen settlement commit (on main)
    (work / "registry/ledger").mkdir(parents=True)
    (work / "README.md").write_text("commit A\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "commit A (candidate settlement)")
    sha_a = _git(work, "rev-parse", "HEAD")

    # Commit B0: main registers ONLY g5_deployed_commit (pre-rehearsal state per Round-36 §4!)
    ap_path = work / "registry/ledger/approvals.jsonl"
    ledger.append(
        ap_path,
        {
            "type": "g5_deployed_commit",
            "universe": "U1",
            "hypothesis": "H-0009",
            "commit": deployed_sha,
            "decision": "0054",
            "note": "tokyo deployed",
        },
    )
    _git(work, "add", ".")
    _git(work, "commit", "-m", "commit B0 (register deployed commit only)")
    sha_b0 = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "main")

    # (a0) Pre-rehearsal: rehearsal PASSES and emits deployed_commit, while formal is REFUSED!
    gh_out_file = tmp_path / "gh_out.txt"
    _git(work, "update-ref", "-d", "refs/remotes/origin/main")  # test real git fetch fallback
    _git(work, "checkout", "--detach", sha_a)
    res_reh_pre = _run_bash(
        ancestor_script,
        {
            "MODE": "rehearsal",
            "EXPECTED_COMMIT": sha_a,
            "GITHUB_SHA": sha_b0,
            "GITHUB_OUTPUT": str(gh_out_file),
        },
        cwd=work,
    )
    assert res_reh_pre.returncode == 0, res_reh_pre.stdout + res_reh_pre.stderr
    assert f"deployed_commit={deployed_sha}" in gh_out_file.read_text(encoding="utf-8")

    res_formal_pre = _run_bash(
        ancestor_script,
        {"MODE": "formal", "EXPECTED_COMMIT": sha_a, "GITHUB_SHA": sha_b0},
        cwd=work,
    )
    assert res_formal_pre.returncode != 0
    assert "有且仅有一条 U1 g5_settlement_commit" in (res_formal_pre.stdout + res_formal_pre.stderr)

    # Commit B: post-rehearsal ledger PR appends g5_settlement_commit = sha_a
    _git(work, "checkout", "main")
    ledger.append(
        ap_path,
        {
            "type": "g5_settlement_commit",
            "universe": "U1",
            "hypothesis": "H-0009",
            "commit": sha_a,
            "decision": "0054",
            "note": "test pin",
        },
    )
    _git(work, "add", ".")
    _git(work, "commit", "-m", "commit B (register frozen settlement commit)")
    sha_b = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "main")

    # Commit C: unmerged side-branch commit (NOT an ancestor of origin/main!)
    _git(work, "checkout", "-b", "unmerged-side", sha_a)
    (work / "side.txt").write_text("not merged\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "commit C (unmerged)")
    sha_c = _git(work, "rev-parse", "HEAD")

    # (a) formal mode checking out Commit A (ancestor + matches ledger on origin/main) -> PASS!
    _git(work, "checkout", "--detach", sha_a)
    res_ok = _run_bash(
        ancestor_script,
        {"MODE": "formal", "EXPECTED_COMMIT": sha_a, "GITHUB_SHA": sha_b},
        cwd=work,
    )
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert "账本核验通过" in res_ok.stdout

    # (b) formal mode checking out Commit B (ancestor of main, but NOT the ledger commit!) -> FAIL!
    _git(work, "checkout", "--detach", sha_b)
    res_wrong_formal = _run_bash(
        ancestor_script,
        {"MODE": "formal", "EXPECTED_COMMIT": sha_b, "GITHUB_SHA": sha_b},
        cwd=work,
    )
    assert res_wrong_formal.returncode != 0
    assert "不一致" in (res_wrong_formal.stdout + res_wrong_formal.stderr)

    # (c) rehearsal mode on Commit B (main ancestor, unrestricted by settlement pin) -> PASS!
    res_reh_b = _run_bash(
        ancestor_script,
        {"MODE": "rehearsal", "EXPECTED_COMMIT": sha_b, "GITHUB_SHA": sha_b},
        cwd=work,
    )
    assert res_reh_b.returncode == 0, res_reh_b.stdout + res_reh_b.stderr

    # (d) unmerged Commit C (NOT ancestor of origin/main) -> FAIL in BOTH rehearsal & formal!
    _git(work, "checkout", "--detach", sha_c)
    for m_mode in ("rehearsal", "formal"):
        res_unmerged = _run_bash(
            ancestor_script,
            {"MODE": m_mode, "EXPECTED_COMMIT": sha_c, "GITHUB_SHA": sha_b},
            cwd=work,
        )
        assert res_unmerged.returncode != 0
        assert "不是 origin/main 的祖先提交" in res_unmerged.stdout

    # (e) duplicate g5_settlement_commit ledger -> formal MUST FAIL!
    _git(work, "checkout", "main")
    ledger.append(
        ap_path,
        {
            "type": "g5_settlement_commit",
            "universe": "U1",
            "hypothesis": "H-0009",
            "commit": sha_b,
            "decision": "0055",
            "note": "duplicate",
        },
    )
    _git(work, "add", ".")
    _git(work, "commit", "-m", "duplicate settlement commit")
    sha_dup = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "main")
    _git(work, "checkout", "--detach", sha_a)
    res_dup = _run_bash(
        ancestor_script,
        {"MODE": "formal", "EXPECTED_COMMIT": sha_a, "GITHUB_SHA": sha_dup},
        cwd=work,
    )
    assert res_dup.returncode != 0
    assert "有且仅有一条" in (res_dup.stdout + res_dup.stderr)

    # (f) tampered ledger hash chain -> BOTH rehearsal & formal MUST FAIL!
    _git(work, "checkout", "main")
    ap_path.write_text(ap_path.read_text(encoding="utf-8").replace("test pin", "tampered"), "utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "tampered ledger")
    sha_tamp = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "main")
    _git(work, "checkout", "--detach", sha_a)
    for m_mode in ("rehearsal", "formal"):
        res_tamp = _run_bash(
            ancestor_script,
            {"MODE": m_mode, "EXPECTED_COMMIT": sha_a, "GITHUB_SHA": sha_tamp},
            cwd=work,
        )
        assert res_tamp.returncode != 0
        assert "哈希链校验失败" in (res_tamp.stdout + res_tamp.stderr)

    # 4. Verify real repo's approvals.jsonl & trials.approval_problems (N15 + N16 + Round-36 §4).
    real_ap = (ROOT / "registry/ledger/approvals.jsonl").read_text(encoding="utf-8")
    assert ledger.verify(real_ap) == []
    assert trials_mod.approval_problems(real_ap) == []
    parsed_ap = [json.loads(line) for line in real_ap.splitlines() if line.strip()]
    dep_recs = [r for r in parsed_ap if r.get("type") == "g5_deployed_commit"]
    assert len(dep_recs) == 1
    assert dep_recs[0]["commit"] == deployed_sha
    assert dep_recs[0]["universe"] == "U1"
    # Post-rehearsal (2026-12-24 Actions run 51561620906): unique g5_settlement_commit is locked!
    sett_recs = [r for r in parsed_ap if r.get("type") == "g5_settlement_commit"]
    assert len(sett_recs) == 1
    assert sett_recs[0]["seq"] == 3
    assert sett_recs[0]["universe"] == "U1"
    assert sett_recs[0]["hypothesis"] == "H-0009"
    assert sett_recs[0]["commit"] == "5b096e3758682eec22621e642474e80f69dc6fd3"
    assert sett_recs[0]["rehearsal_run_id"] == "51561620906"

    for rec_type in ("g5_settlement_commit", "g5_deployed_commit"):
        bad_txt = (
            ledger.canonical(
                ledger.build("", {"type": rec_type, "universe": "U1", "commit": "main"})
            ).decode()
            + "\n"
        )
        assert any("40 位小写" in msg for msg in trials_mod.approval_problems(bad_txt))
        dup1 = (
            ledger.canonical(
                ledger.build("", {"type": rec_type, "universe": "U1", "commit": SHA40})
            ).decode()
            + "\n"
        )
        dup2 = (
            dup1
            + ledger.canonical(
                ledger.build(dup1, {"type": rec_type, "universe": "U1", "commit": "b" * 40})
            ).decode()
            + "\n"
        )
        assert any("不能重复登记" in msg for msg in trials_mod.approval_problems(dup2))

    # 5. Round-35 N16: Execute the ACTUAL extracted N16 step script against real LocalStore!
    n16_bin = tmp_path / "n16_bin"
    n16_bin.mkdir()
    n16_uv = n16_bin / "uv"
    n16_shim = (
        "import os, pathlib, sys; import sqp.storage as st; "
        'st.GcsStore = lambda _b, _p: st.LocalStore(pathlib.Path(os.environ["TEST_LOCAL_STORE"])); '
        'exec(compile(sys.stdin.read(), "<n16-workflow>", "exec"), {"__name__": "__main__"})'
    )
    n16_uv.write_text(
        f"#!/usr/bin/env bash\nset -euo pipefail\nexec '{sys.executable}' -c '{n16_shim}'\n",
        encoding="utf-8",
    )
    n16_uv.chmod(0o755)
    n16_path = f"{n16_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}"

    def _populate_shadow_days(
        store_dir: Path,
        start_s: str,
        end_s: str,
        *,
        skip_days: set[str] = frozenset(),
        commit_overrides: dict[str, str] | None = None,
        extra_day_after: str | None = None,
    ) -> LocalStore:
        store = LocalStore(store_dir)
        cur = date.fromisoformat(start_s)
        end_d = date.fromisoformat(end_s)
        days: list[str] = []
        while cur <= end_d:
            d_s = cur.isoformat()
            if d_s not in skip_days:
                days.append(d_s)
            cur += timedelta(days=1)
        if extra_day_after:
            days.append(extra_day_after)
        prev_h = sh.GENESIS_HASH
        for d_s in days:
            cc = (commit_overrides or {}).get(d_s, deployed_sha)
            rec: dict[str, object] = {
                "schema_version": 1,
                "day": d_s,
                "as_of_utc": f"{d_s}T00:05:00Z",
                "is_rebalance_day": False,
                "code_commit": cc,
                "prev_hash": prev_h,
                "mark_prices": {"SECRETCOINUSDT": 123.45},
            }
            rec["hash"] = sh.canonical_record_hash(rec)
            prev_h = str(rec["hash"])
            store.put(
                f"{sh.SHADOW_DAYS_PREFIX}{d_s}.json",
                json.dumps(rec, sort_keys=True, ensure_ascii=False).encode("utf-8"),
            )
        return store

    def _run_n16(store_dir: Path, start_s: str, end_s: str) -> subprocess.CompletedProcess[str]:
        return _run_bash(
            n16_script,
            {
                "PATH": n16_path,
                "TEST_LOCAL_STORE": str(store_dir),
                "START_DATE": start_s,
                "END_DATE": end_s,
                "EXPECTED_DEPLOYED_COMMIT": deployed_sha,
            },
            cwd=ROOT,
        )

    # (5a) Full 30-day formal window (2026-12-08..2027-01-06) + 1 day after window -> PASS!
    st_30_ok = tmp_path / "n16_30_ok"
    _populate_shadow_days(st_30_ok, "2026-12-08", "2027-01-06", extra_day_after="2027-01-07")
    r_30_ok = _run_n16(st_30_ok, "2026-12-08", "2027-01-06")
    assert r_30_ok.returncode == 0, r_30_ok.stdout + r_30_ok.stderr
    assert "N16 校验通过：窗口 30 天，缺日 0 天" in r_30_ok.stdout
    assert "SECRETCOINUSDT" not in (r_30_ok.stdout + r_30_ok.stderr)
    assert "123.45" not in (r_30_ok.stdout + r_30_ok.stderr)

    # (5b) Missing 1 calendar day in 30-day window (chain still intact!) -> MUST FAIL ("缺日 1 天")!
    st_miss = tmp_path / "n16_miss1"
    _populate_shadow_days(st_miss, "2026-12-08", "2027-01-06", skip_days={"2026-12-19"})
    r_miss = _run_n16(st_miss, "2026-12-08", "2027-01-06")
    assert r_miss.returncode == 1
    assert "缺日 1 天" in (r_miss.stdout + r_miss.stderr)

    # (5c) Duplicate / extra file in days/ for a day in window -> MUST FAIL!
    st_extra = tmp_path / "n16_extra"
    extra_store = _populate_shadow_days(st_extra, "2026-12-08", "2027-01-06")
    extra_store.put(f"{sh.SHADOW_DAYS_PREFIX}2026-12-09.r01.json", b"{}")
    r_extra = _run_n16(st_extra, "2026-12-08", "2027-01-06")
    assert r_extra.returncode == 1
    assert "多日/多余文件" in (r_extra.stdout + r_extra.stderr)

    # (5d) 1 day with a different code_commit (redeployed mid-clock!) -> MUST FAIL!
    st_bad_cc = tmp_path / "n16_bad_commit"
    _populate_shadow_days(
        st_bad_cc,
        "2026-12-08",
        "2027-01-06",
        commit_overrides={"2026-12-20": "f" * 40},
    )
    r_bad_cc = _run_n16(st_bad_cc, "2026-12-08", "2027-01-06")
    assert r_bad_cc.returncode == 1
    assert "异常提交号 1 天" in (r_bad_cc.stdout + r_bad_cc.stderr)
    assert "ffffffffffff" in (r_bad_cc.stdout + r_bad_cc.stderr)

    # (5e) Rehearsal 16-day window (2026-12-08..2026-12-23, with 12-24 already written!) -> PASS,
    # and missing 1 day in rehearsal window -> FAIL!
    st_reh_ok = tmp_path / "n16_reh_ok"
    _populate_shadow_days(st_reh_ok, "2026-12-08", "2026-12-23", extra_day_after="2026-12-24")
    r_reh_ok = _run_n16(st_reh_ok, "2026-12-08", "2026-12-23")
    assert r_reh_ok.returncode == 0, r_reh_ok.stdout + r_reh_ok.stderr
    assert "窗口 16 天，缺日 0 天" in r_reh_ok.stdout

    st_reh_miss = tmp_path / "n16_reh_miss"
    _populate_shadow_days(st_reh_miss, "2026-12-08", "2026-12-23", skip_days={"2026-12-12"})
    r_reh_miss = _run_n16(st_reh_miss, "2026-12-08", "2026-12-23")
    assert r_reh_miss.returncode == 1
    assert "缺日 1 天" in (r_reh_miss.stdout + r_reh_miss.stderr)

    # 6. Execute extracted settle-audit & reconcile-vision wrappers with stub `uv` (exit 0/1/2/3).
    stub_bin = tmp_path / "stub_bin"
    stub_bin.mkdir()
    uv_stub = stub_bin / "uv"
    uv_stub.write_text(
        '#!/usr/bin/env bash\nprintf "%s\\n" "$*" > "$STUB_ARGS_FILE"\nexit "$STUB_RC"\n',
        encoding="utf-8",
    )
    uv_stub.chmod(0o755)
    stub_path = f"{stub_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}"

    def _run_step(script: str, *, mode: str, stub_rc: int, extra: dict[str, str] | None = None):
        args_file = tmp_path / f"args_{mode}_{stub_rc}.txt"
        args_file.unlink(missing_ok=True)
        env = {
            "PATH": stub_path,
            "MODE": mode,
            "START_DATE": "2026-12-08",
            "END_DATE": "2027-01-06",
            "RECONCILE_START_DATE": "",
            "RECONCILE_END_DATE": "",
            "EXPECTED_COMMIT": SHA40,
            "STUB_RC": str(stub_rc),
            "STUB_ARGS_FILE": str(args_file),
            **(extra or {}),
        }
        res = _run_bash(script, env)
        invoked = args_file.read_text(encoding="utf-8").strip() if args_file.exists() else ""
        return res, invoked

    res3, cmd3 = _run_step(audit_script, mode="rehearsal", stub_rc=3)
    assert res3.returncode == 0 and "--rehearsal" in cmd3 and "仅演练" in res3.stdout
    res0, _ = _run_step(audit_script, mode="rehearsal", stub_rc=0)
    assert res0.returncode != 0 and "绝不允许返回退出码 0" in res0.stdout
    assert _run_step(audit_script, mode="rehearsal", stub_rc=1)[0].returncode != 0
    assert _run_step(audit_script, mode="rehearsal", stub_rc=2)[0].returncode != 0

    res_f0, cmd_f0 = _run_step(audit_script, mode="formal", stub_rc=0)
    assert res_f0.returncode == 0 and "--rehearsal" not in cmd_f0
    for bad_rc in (1, 2, 3):
        assert _run_step(audit_script, mode="formal", stub_rc=bad_rc)[0].returncode != 0

    res_skip, cmd_skip = _run_step(reconcile_script, mode="rehearsal", stub_rc=1)
    assert res_skip.returncode == 0 and cmd_skip == ""
    res_rec3, cmd_rec3 = _run_step(
        reconcile_script,
        mode="rehearsal",
        stub_rc=3,
        extra={"RECONCILE_END_DATE": "2026-12-31"},
    )
    assert res_rec3.returncode == 0 and "--rehearsal" in cmd_rec3 and "2026-12-31" in cmd_rec3
    assert (
        _run_step(
            reconcile_script,
            mode="rehearsal",
            stub_rc=0,
            extra={"RECONCILE_END_DATE": "2026-12-31"},
        )[0].returncode
        != 0
    )

    res_rf0, cmd_rf0 = _run_step(
        reconcile_script,
        mode="formal",
        stub_rc=0,
        extra={"RECONCILE_END_DATE": "2026-12-31"},
    )
    assert (
        res_rf0.returncode == 0
        and "--rehearsal" not in cmd_rf0
        and "--start-date 2026-12-08 --end-date 2026-12-31" in cmd_rf0
    )


def test_vision_verify_percent_encodes_non_ascii_symbols_and_rejects_coding_errors(
    tmp_path: Path,
) -> None:
    """Non-ASCII (e.g. CJK) USDT perpetuals must be UTF-8 percent-encoded in all three daily
    Vision URLs (`bookDepth`, `aggTrades`, `1m klines`), and non-OSError coding errors such as
    `UnicodeEncodeError` must propagate rather than silently becoming `missing_*_archive`.
    """
    import urllib.parse
    from dataclasses import asdict

    cjk_sym = "测试币USDT"
    encoded = urllib.parse.quote(cjk_sym, safe="")
    day_str = "2026-12-09"
    fetched_at = "2026-12-09T00:05:10Z"
    anchor_ms = int(datetime(2026, 12, 9, 0, 5, 10, tzinfo=UTC).timestamp() * 1000)

    depth_snap = sh.parse_orderbook_depth(
        cjk_sym,
        json.dumps(
            {
                "E": anchor_ms,
                "bids": [["99.99", "250"], ["99.50", "250"], ["98.90", "10"]],
                "asks": [["100.01", "250"], ["100.50", "250"], ["101.10", "10"]],
            }
        ).encode(),
        fetched_at=fetched_at,
    )
    live_quote = sh.BookQuote(
        symbol=cjk_sym,
        bid_price=99.99,
        bid_qty=250.0,
        ask_price=100.01,
        ask_qty=250.0,
        mid_price=100.0,
        half_spread_bps=1.0,
        top_bid_notional_usd=24_997.5,
        top_ask_notional_usd=25_002.5,
        quote_time_ms=anchor_ms,
        fetched_at=fetched_at,
        valid=True,
    )

    store = LocalStore(tmp_path)
    _put_chained_shadow_day(
        store,
        {
            "day": day_str,
            "orderbook_depths": {cjk_sym: asdict(depth_snap)},
            "live_quotes": {cjk_sym: asdict(live_quote)},
        },
    )

    def _zip_csv(name: str, text: str) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(name, text)
        return buf.getvalue()

    depth_csv = (
        "timestamp,percentage,depth,notional\n"
        "2026-12-09 00:05:10,-1,500,49872.5\n"
        "2026-12-09 00:05:10,1,500,50127.5\n"
    )
    agg_csv = (
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
        f"1,100.01,1.0,1,1,{anchor_ms},false\n"
        f"2,99.99,1.0,2,2,{anchor_ms},true\n"
    )
    k1m_rows = "\n".join(
        f"{anchor_ms - (60 - i) * 60_000},100.0,100.1,99.9,100.0,10,"
        f"{anchor_ms - (59 - i) * 60_000 - 1},1000,5,5,500,0"
        for i in range(60)
    )
    depth_zip = _zip_csv(f"{cjk_sym}-bookDepth-{day_str}.csv", depth_csv)
    agg_zip = _zip_csv(f"{cjk_sym}-aggTrades-{day_str}.csv", agg_csv)
    k1m_zip = _zip_csv(f"{cjk_sym}-1m-{day_str}.csv", k1m_rows + "\n")

    seen_urls: list[str] = []

    def _ascii_strict_fetch(url: str) -> bytes:
        # Real urllib.request.urlopen rejects non-ASCII URLs with UnicodeEncodeError.
        url.encode("ascii")
        seen_urls.append(url)
        assert f"/{encoded}/{encoded}-" in url or f"/{encoded}/1m/{encoded}-" in url
        if "/bookDepth/" in url:
            return depth_zip
        if "/aggTrades/" in url:
            return agg_zip
        if f"-1m-{day_str}.zip" in url:
            return k1m_zip
        raise OSError("404 not found")

    commit = "c" * 40
    outcome = sh.verify_shadow_day_against_vision(
        store, day_str, fetch=_ascii_strict_fetch, code_commit=commit
    )
    assert len(seen_urls) == 4  # bookDepth + 2x 1m klines (prev/curr) + aggTrades
    assert [c.status for c in outcome.depth_checks] == ["ok"]
    assert [c.status for c in outcome.bbo_checks] == ["ok"]
    assert [c.status for c in outcome.quote_bbo_checks] == ["ok"]
    assert outcome.bbo_checks[0].symbol == cjk_sym
    assert outcome.bbo_checks[0].sigma_source == "vision_1m_klines"

    # Non-OSError coding errors (e.g. UnicodeEncodeError) must propagate, never become missing_*!
    def _encoding_bug_fetch(_url: str) -> bytes:
        raise UnicodeEncodeError("ascii", cjk_sym, 0, 3, "ordinal not in range(128)")

    with pytest.raises(UnicodeEncodeError):
        sh.verify_shadow_day_against_vision(
            store, day_str, fetch=_encoding_bug_fetch, code_commit=commit
        )


def test_decision_0057_non_trading_delisted_double_proof_and_adversarial_guards(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Decision 0057 (incl. Rounds 42–44 hardening): strict triple-gate `non_trading_delisted`
    exclusion requires:
    1. Full daily shadow SHA-256 hash-chain verification (`load_shadow_history`) BEFORE trusting
       `input_manifests` or snapshot payloads (even in standalone `verify-depth`).
    2. Explicit positive non-trading record strictly from SHA-256-anchored `shadow-exchange-info`
       (`status in NON_TRADING_DELISTED_STATUSES` or `has_valid_expired_delivery` enforcing
       strict integer ms `MIN_DELIVERY_EPOCH_MS <= onboardDate < deliveryDate <= as_of_ms`
       with no non-terminal status contradiction; ZERO unverified `risk_triggers` fallback).
    3. Explicit HTTP 404 from Binance Vision on BOTH `bookDepth` AND `aggTrades` uniformly
       (ANY existing archive — quiet/illiquid, mixed-day, wrong-day, or corrupt — or ANY
       transient 5xx/429/timeout/network error fails closed under full active BBO checks).
    """
    import gzip
    import hashlib
    import http.client
    import urllib.error
    from dataclasses import asdict

    from sqp import cli
    from sqp.data import binance_api as api
    from sqp.shadow import u1_settlement as settle

    day_str = "2026-12-16"
    prev_day_str = "2026-12-15"
    fetched_at = "2026-12-16T00:05:31Z"
    as_of_ms = int(datetime(2026, 12, 16, 0, 5, 31, tzinfo=UTC).timestamp() * 1000)
    delist_past_ms = int(datetime(2026, 12, 14, 9, 0, 0, tzinfo=UTC).timestamp() * 1000)
    early_day_ms = int(datetime(2026, 12, 16, 0, 1, 0, tzinfo=UTC).timestamp() * 1000)
    prev_day_ms = int(datetime(2026, 12, 15, 23, 55, 0, tzinfo=UTC).timestamp() * 1000)
    delist_future_ms = as_of_ms + 11 * 3_600_000  # 11h left -> still TRADING!
    perp_default_ms = 4_133_404_800_000

    def _zip_csv(name: str, text: str) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(name, text)
        return buf.getvalue()

    def _http_err(url: str, code: int) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(url, code, f"HTTP {code}", {}, None)  # type: ignore[arg-type]

    def _write_exchange_info(store: LocalStore, ex_key: str, symbols_rows: list[dict]) -> str:
        body = json.dumps({"symbols": symbols_rows}).encode("utf-8")
        line = {
            "path": "/fapi/v1/exchangeInfo",
            "params": {},
            "status": 200,
            "fetched_at": fetched_at,
            "body": body.decode("utf-8"),
        }
        gz = gzip.compress((json.dumps(line, sort_keys=True) + "\n").encode("utf-8"), mtime=0)
        store.put(ex_key, gz, content_type="application/gzip")
        return hashlib.sha256(gz).hexdigest()

    def _live_depth(sym: str) -> sh.DepthSnapshot:
        return sh.parse_orderbook_depth(
            sym,
            json.dumps(
                {
                    "E": as_of_ms,
                    "bids": [["99.99", "250"], ["99.50", "250"], ["98.90", "10"]],
                    "asks": [["100.01", "250"], ["100.50", "250"], ["101.10", "10"]],
                }
            ).encode(),
            fetched_at=fetched_at,
        )

    def _live_quote(sym: str) -> sh.BookQuote:
        return sh.BookQuote(
            symbol=sym,
            bid_price=99.99,
            bid_qty=250.0,
            ask_price=100.01,
            ask_qty=250.0,
            mid_price=100.0,
            half_spread_bps=1.0,
            top_bid_notional_usd=24_997.5,
            top_ask_notional_usd=25_002.5,
            quote_time_ms=as_of_ms,
            fetched_at=fetched_at,
            valid=True,
        )

    def _empty_depth(
        sym: str, *, event_ms: int, asks: list[list[str]] | None = None
    ) -> sh.DepthSnapshot:
        return sh.parse_orderbook_depth(
            sym,
            json.dumps({"E": event_ms, "bids": [], "asks": asks or []}).encode(),
            fetched_at=fetched_at,
        )

    ex_key = f"{api.RAW_PREFIX}shadow-exchange-info/20261216T000531Z.jsonl.gz"
    depth_csv_ok = (
        "timestamp,percentage,depth,notional\n"
        "2026-12-16 00:05:30,-1,500,49872.5\n"
        "2026-12-16 00:05:30,1,500,50127.5\n"
    )
    agg_csv_ok = (
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
        f"1,100.01,1.0,1,1,{as_of_ms},false\n"
        f"2,99.99,1.0,2,2,{as_of_ms},true\n"
    )
    # Quiet/illiquid active contract: trades end >60s before as_of, clean EOF.
    agg_csv_quiet = (
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
        f"1,5.00,1.0,1,1,{early_day_ms - 10_000},false\n"
        f"2,4.99,1.0,2,2,{early_day_ms},true\n"
    )
    # Mixed-day archive (Round 42 P2-1 repro): previous day trade + 1 early target-day trade.
    agg_csv_mixed_day = (
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
        f"1,5.00,1.0,1,1,{prev_day_ms},false\n"
        f"2,4.99,1.0,2,2,{early_day_ms},true\n"
    )

    # 1. Happy path: 1 active + 1 delivery_within_buffer (still active!) + 3 explicitly SETTLING
    #    delisted variants (empty book, one-sided stale asks, stale two-sided quotes), all with
    #    BOTH Vision bookDepth & aggTrades explicitly returning HTTP 404.
    store = LocalStore(tmp_path / "happy")
    ex_sha = _write_exchange_info(
        store,
        ex_key,
        [
            {
                "symbol": "BTCUSDT",
                "contractType": "PERPETUAL",
                "quoteAsset": "USDT",
                "status": "TRADING",
                "deliveryDate": perp_default_ms,
            },
            {
                "symbol": "SOONUSDT",
                "contractType": "PERPETUAL",
                "quoteAsset": "USDT",
                "status": "TRADING",
                "deliveryDate": delist_future_ms,
            },
            {
                "symbol": "GONE1USDT",
                "contractType": "PERPETUAL",
                "quoteAsset": "USDT",
                "status": "SETTLING",
                "deliveryDate": delist_past_ms,
            },
            {
                "symbol": "GONE2USDT",
                "contractType": "PERPETUAL",
                "quoteAsset": "USDT",
                "status": "SETTLING",
                "deliveryDate": delist_past_ms,
            },
            {
                "symbol": "STALE2SIDEUSDT",
                "contractType": "PERPETUAL",
                "quoteAsset": "USDT",
                "status": "SETTLING",
                "deliveryDate": delist_past_ms,
            },
        ],
    )
    depths = {
        "BTCUSDT": _live_depth("BTCUSDT"),
        "SOONUSDT": _live_depth("SOONUSDT"),
        "GONE1USDT": _empty_depth("GONE1USDT", event_ms=delist_past_ms + 24_000),
        "GONE2USDT": _empty_depth(
            "GONE2USDT", event_ms=delist_past_ms + 48_000, asks=[["0.3369", "100"]]
        ),
        "STALE2SIDEUSDT": sh.parse_orderbook_depth(
            "STALE2SIDEUSDT",
            json.dumps(
                {"E": delist_past_ms, "bids": [["1.00", "10"]], "asks": [["1.01", "10"]]}
            ).encode(),
            fetched_at=fetched_at,
        ),
    }
    quotes = {
        "BTCUSDT": _live_quote("BTCUSDT"),
        "SOONUSDT": _live_quote("SOONUSDT"),
    }
    _put_chained_shadow_day(
        store,
        {
            "schema_version": 1,
            "day": day_str,
            "as_of_utc": fetched_at,
            "is_rebalance_day": True,
            "code_commit": "8" * 40,
            "input_manifests": {ex_key: ex_sha},
            "orderbook_depths": {k: asdict(v) for k, v in depths.items()},
            "live_quotes": {k: asdict(v) for k, v in quotes.items()},
            "risk_controlled": {"risk_triggers": []},
        },
    )

    def _happy_fetch(url: str) -> bytes:
        for active in ("BTCUSDT", "SOONUSDT"):
            if f"/{active}/" in url:
                if "/bookDepth/" in url:
                    return _zip_csv(f"{active}-bookDepth-{day_str}.csv", depth_csv_ok)
                if "/aggTrades/" in url:
                    return _zip_csv(f"{active}-aggTrades-{day_str}.csv", agg_csv_ok)
                raise _http_err(url, 404)
        raise _http_err(url, 404)

    commit = "d" * 40
    outcome = sh.verify_shadow_day_against_vision(
        store, day_str, fetch=_happy_fetch, code_commit=commit
    )
    depth_by_sym = {c.symbol: c.status for c in outcome.depth_checks}
    bbo_by_sym = {c.symbol: c.status for c in outcome.bbo_checks}
    quote_by_sym = {c.symbol: c.status for c in outcome.quote_bbo_checks}
    assert depth_by_sym == {
        "BTCUSDT": "ok",
        "SOONUSDT": "ok",
        "GONE1USDT": "non_trading_delisted",
        "GONE2USDT": "non_trading_delisted",
        "STALE2SIDEUSDT": "non_trading_delisted",
    }
    assert bbo_by_sym == {
        "BTCUSDT": "ok",
        "SOONUSDT": "ok",
        "GONE1USDT": "non_trading_delisted",
        "GONE2USDT": "non_trading_delisted",
        "STALE2SIDEUSDT": "non_trading_delisted",
    }
    assert quote_by_sym == {"BTCUSDT": "ok", "SOONUSDT": "ok"}

    # Verify CLI verify-depth returns 0 and prints 已下架跳过 3 with zero market numbers.
    monkeypatch.setattr(sh.vision, "http_get", _happy_fetch)
    rc_cli = cli.main(
        [
            "shadow",
            "verify-depth",
            "--local",
            str(tmp_path / "happy"),
            "--date",
            day_str,
            "--code-commit",
            commit,
        ]
    )
    out_txt = capsys.readouterr().out
    assert rc_cli == 0
    assert "已下架跳过 3" in out_txt
    assert "BBO无效 0" in out_txt
    assert "缺公开归档 0" in out_txt
    assert "99.99" not in out_txt and "100.01" not in out_txt

    # 2. Adversarial guard A: delivery_within_buffer (TRADING) with empty BBO stays invalid_bbo!
    store_soon = LocalStore(tmp_path / "soon_fail")
    ex_sha_soon = _write_exchange_info(
        store_soon,
        ex_key,
        [
            {
                "symbol": "SOONUSDT",
                "contractType": "PERPETUAL",
                "quoteAsset": "USDT",
                "status": "TRADING",
                "deliveryDate": delist_future_ms,
            }
        ],
    )
    _put_chained_shadow_day(
        store_soon,
        {
            "day": day_str,
            "as_of_utc": fetched_at,
            "input_manifests": {ex_key: ex_sha_soon},
            "orderbook_depths": {"SOONUSDT": asdict(_empty_depth("SOONUSDT", event_ms=as_of_ms))},
            "live_quotes": {},
            "risk_controlled": {
                "risk_triggers": [
                    {
                        "symbol": "SOONUSDT",
                        "has_objective_exchange_evidence": True,
                        "triggers": ["delivery_within_buffer"],
                        "evidence": {
                            "status_non_trading": None,
                            "delivery_date_reached": False,
                            "delisting_announcement_ref": (
                                f"exchangeInfo.deliveryDate={delist_future_ms}"
                            ),
                        },
                    }
                ]
            },
        },
    )
    out_soon = sh.verify_shadow_day_against_vision(
        store_soon,
        day_str,
        fetch=lambda u: (_ for _ in ()).throw(_http_err(u, 404)),
        code_commit=commit,
    )
    assert [c.status for c in out_soon.bbo_checks] == ["invalid_bbo"]
    assert [c.status for c in out_soon.depth_checks] == ["missing_vision_archive"]

    # 3. Adversarial guard P1-A (Round 42 P1): Incomplete exchangeInfo omitting OMITTEDUSDT
    #    (while containing BTCUSDT so parse_exchange_info accepts it!) MUST NEVER exempt
    #    OMITTEDUSDT — neither with quiet aggTrades (>60s before as_of, clean EOF) NOR with 404!
    store_incomplete = LocalStore(tmp_path / "incomplete_ex")
    ex_sha_inc = _write_exchange_info(
        store_incomplete,
        ex_key,
        [
            {
                "symbol": "BTCUSDT",
                "contractType": "PERPETUAL",
                "quoteAsset": "USDT",
                "status": "TRADING",
                "deliveryDate": perp_default_ms,
            }
            # OMITTEDUSDT deliberately absent from truncated/incomplete exchangeInfo!
        ],
    )
    _put_chained_shadow_day(
        store_incomplete,
        {
            "day": day_str,
            "as_of_utc": fetched_at,
            "input_manifests": {ex_key: ex_sha_inc},
            "orderbook_depths": {
                "OMITTEDUSDT": asdict(_empty_depth("OMITTEDUSDT", event_ms=as_of_ms))
            },
            "live_quotes": {},
        },
    )
    out_inc_quiet = sh.verify_shadow_day_against_vision(
        store_incomplete,
        day_str,
        fetch=lambda u: (
            _zip_csv(f"OMITTEDUSDT-aggTrades-{day_str}.csv", agg_csv_quiet)
            if "/aggTrades/" in u
            else (_ for _ in ()).throw(_http_err(u, 404))
        ),
        code_commit=commit,
    )
    assert [c.status for c in out_inc_quiet.bbo_checks] == ["invalid_bbo"]
    assert [c.status for c in out_inc_quiet.depth_checks] == ["missing_vision_archive"]

    out_inc_404 = sh.verify_shadow_day_against_vision(
        store_incomplete,
        day_str,
        fetch=lambda u: (_ for _ in ()).throw(_http_err(u, 404)),
        code_commit=commit,
    )
    assert [c.status for c in out_inc_404.bbo_checks] == ["invalid_bbo"]
    assert [c.status for c in out_inc_404.depth_checks] == ["missing_vision_archive"]

    # Fallback risk_triggers carrying MISSING_FROM_EXCHANGE_INFO MUST also reject exemption!
    store_missing_tr = LocalStore(tmp_path / "missing_tr")
    _put_chained_shadow_day(
        store_missing_tr,
        {
            "day": day_str,
            "as_of_utc": fetched_at,
            "input_manifests": {},
            "orderbook_depths": {
                "OMITTEDUSDT": asdict(_empty_depth("OMITTEDUSDT", event_ms=as_of_ms))
            },
            "live_quotes": {},
            "risk_controlled": {
                "risk_triggers": [
                    {
                        "symbol": "OMITTEDUSDT",
                        "has_objective_exchange_evidence": True,
                        "triggers": ["status_non_trading"],
                        "evidence": {
                            "status_non_trading": "MISSING_FROM_EXCHANGE_INFO",
                            "delivery_date_reached": False,
                        },
                    }
                ]
            },
        },
    )
    out_missing_tr = sh.verify_shadow_day_against_vision(
        store_missing_tr,
        day_str,
        fetch=lambda u: (_ for _ in ()).throw(_http_err(u, 404)),
        code_commit=commit,
    )
    assert [c.status for c in out_missing_tr.bbo_checks] == ["invalid_bbo"]
    assert [c.status for c in out_missing_tr.depth_checks] == ["missing_vision_archive"]

    # 3b. Adversarial guard P1-C & P2-3 (Rounds 43–44):
    #     - Missing/null/empty/blank/UNKNOWN/non-terminal/unrecognized statuses NEVER exempt.
    #     - Expired `deliveryDate` MUST satisfy strict int ms
    #       `MIN_DELIVERY_EPOCH_MS <= onboardDate < deliveryDate <= as_of_ms` AND NOT contradict
    #       any known non-terminal status (`NON_TERMINAL_CONTRACT_STATUSES`).
    #     - Missing/invalid `onboardDate`, `deliveryDate <= onboardDate`, seconds/bool/float/str
    #       timestamps, and duplicate perpetual symbols all fail closed.
    #     - Without SHA-256-anchored `shadow-exchange-info` in `input_manifests`, unverified
    #       `risk_triggers` booleans NEVER grant exemption.
    assert set(sh.NON_TRADING_DELISTED_STATUSES) == {
        "DELIVERING",
        "DELIVERED",
        "SETTLING",
        "CLOSE",
    }
    onboard_past_ms = int(datetime(2024, 1, 1, 0, 0, 0, tzinfo=UTC).timestamp() * 1000)
    bad_ex_rows: list[dict[str, object]] = [
        {"symbol": "MISSSTATUSDT", "contractType": "PERPETUAL", "quoteAsset": "USDT"},
        {
            "symbol": "NULLSTATUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "status": None,
            "onboardDate": onboard_past_ms,
            "deliveryDate": perp_default_ms,
        },
        {
            "symbol": "EMPTYSTATUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "status": "",
            "onboardDate": onboard_past_ms,
            "deliveryDate": perp_default_ms,
        },
        {
            "symbol": "BLANKSTATUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "status": "   ",
            "onboardDate": onboard_past_ms,
            "deliveryDate": perp_default_ms,
        },
        {
            "symbol": "UNKSTATUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "status": "UNKNOWN",
            "onboardDate": onboard_past_ms,
            "deliveryDate": perp_default_ms,
        },
        {
            "symbol": "FOOSTATUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "status": "WEIRD_UNRECOGNIZED",
            "onboardDate": onboard_past_ms,
            "deliveryDate": perp_default_ms,
        },
        {
            "symbol": "BOGUSDELIVUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "status": "TRADING",
            "onboardDate": onboard_past_ms,
            "deliveryDate": 1,
        },
        # Round 44 P2: deliveryDate < onboardDate (both with TRADING and missing status)
        {
            "symbol": "DELIVBEFOREONBUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "status": "TRADING",
            "onboardDate": 1_700_000_000_000,
            "deliveryDate": 1_600_000_000_000,
        },
        {
            "symbol": "DELIVBEFOREONBUNKUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "onboardDate": 1_700_000_000_000,
            "deliveryDate": 1_600_000_000_000,
        },
        # Round 44 P2: deliveryDate == onboardDate
        {
            "symbol": "DELIVEQONBUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "onboardDate": delist_past_ms,
            "deliveryDate": delist_past_ms,
        },
        # Round 44 P2: missing / invalid onboardDate with expired deliveryDate
        {
            "symbol": "NOONBUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "deliveryDate": delist_past_ms,
        },
        {
            "symbol": "SECONBUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "onboardDate": 1_700_000_000,
            "deliveryDate": delist_past_ms,
        },
        {
            "symbol": "BOOLONBUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "onboardDate": True,
            "deliveryDate": delist_past_ms,
        },
        {
            "symbol": "FLOATONBUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "onboardDate": float(onboard_past_ms),
            "deliveryDate": delist_past_ms,
        },
        # Round 44 P2: seconds / bool / float / string deliveryDate with valid onboardDate
        {
            "symbol": "SECDELIVUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "onboardDate": onboard_past_ms,
            "deliveryDate": 1_700_000_000,
        },
        {
            "symbol": "BOOLDELIVUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "onboardDate": onboard_past_ms,
            "deliveryDate": True,
        },
        {
            "symbol": "FLOATDELIVUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "onboardDate": onboard_past_ms,
            "deliveryDate": float(delist_past_ms),
        },
        {
            "symbol": "STRDELIVUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "onboardDate": onboard_past_ms,
            "deliveryDate": str(delist_past_ms),
        },
        # Round 44 P2: ALL known non-terminal statuses contradicting valid expired deliveryDate
        *[
            {
                "symbol": f"CONFLICT{idx}USDT",
                "contractType": "PERPETUAL",
                "quoteAsset": "USDT",
                "status": st_name,
                "onboardDate": onboard_past_ms,
                "deliveryDate": delist_past_ms,
            }
            for idx, st_name in enumerate(sorted(sh.NON_TERMINAL_CONTRACT_STATUSES))
        ],
    ]
    good_ex_rows: list[dict[str, object]] = [
        {
            "symbol": "OKDELIVINGUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "status": "DELIVERING",
            "onboardDate": onboard_past_ms,
            "deliveryDate": perp_default_ms,
        },
        {
            "symbol": "OKDELIVEDUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "status": "DELIVERED",
            "onboardDate": onboard_past_ms,
            "deliveryDate": perp_default_ms,
        },
        {
            "symbol": "OKSETTLINGUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "status": "SETTLING",
            "onboardDate": onboard_past_ms,
            "deliveryDate": perp_default_ms,
        },
        {
            "symbol": "OKCLOSEUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "status": "CLOSE",
            "onboardDate": onboard_past_ms,
            "deliveryDate": perp_default_ms,
        },
        # Missing status + valid strict integer ms onboardDate < deliveryDate <= as_of_ms
        # still qualifies as independent positive delisting evidence!
        {
            "symbol": "OKEXPDELIVUSDT",
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "onboardDate": onboard_past_ms,
            "deliveryDate": delist_past_ms,
        },
    ]
    store_stat = LocalStore(tmp_path / "status_allowlist")
    all_stat_rows = bad_ex_rows + good_ex_rows
    ex_sha_stat = _write_exchange_info(store_stat, ex_key, all_stat_rows)
    _put_chained_shadow_day(
        store_stat,
        {
            "day": day_str,
            "as_of_utc": fetched_at,
            "input_manifests": {ex_key: ex_sha_stat},
            "orderbook_depths": {
                str(r["symbol"]): asdict(_empty_depth(str(r["symbol"]), event_ms=as_of_ms))
                for r in all_stat_rows
            },
            "live_quotes": {},
        },
    )
    out_stat = sh.verify_shadow_day_against_vision(
        store_stat,
        day_str,
        fetch=lambda u: (_ for _ in ()).throw(_http_err(u, 404)),
        code_commit=commit,
    )
    bad_syms = {str(r["symbol"]) for r in bad_ex_rows}
    good_syms = {str(r["symbol"]) for r in good_ex_rows}
    assert {c.symbol: c.status for c in out_stat.bbo_checks} == {
        **{s: "invalid_bbo" for s in bad_syms},
        **{s: "non_trading_delisted" for s in good_syms},
    }
    assert {c.symbol: c.status for c in out_stat.depth_checks} == {
        **{s: "missing_vision_archive" for s in bad_syms},
        **{s: "non_trading_delisted" for s in good_syms},
    }

    # Duplicate perpetual symbol in exchangeInfo MUST raise ValueError (fail-closed)!
    dup_body = json.dumps(
        {
            "symbols": [
                {
                    "symbol": "BTCUSDT",
                    "contractType": "PERPETUAL",
                    "quoteAsset": "USDT",
                    "status": "TRADING",
                },
                {
                    "symbol": "BTCUSDT",
                    "contractType": "PERPETUAL",
                    "quoteAsset": "USDT",
                    "status": "SETTLING",
                },
            ]
        }
    ).encode("utf-8")
    with pytest.raises(ValueError, match="重复永续合约"):
        sh.parse_exchange_info(dup_body)

    # Without SHA-256-anchored `shadow-exchange-info` in `input_manifests`, NO `risk_triggers`
    # entry (not even status_non_trading="CLOSE" or delivery_date_reached=True) may exempt!
    fb_cases: list[tuple[str, object, bool]] = [
        ("FBNULLUSDT", None, False),
        ("FBUNKUSDT", "UNKNOWN", False),
        ("FBMISSUSDT", "MISSING_FROM_EXCHANGE_INFO", False),
        ("FBCLOSEUSDT", "CLOSE", False),
        ("FBDELIVREACHEDUSDT", "UNKNOWN", True),
    ]
    store_fb = LocalStore(tmp_path / "no_exinfo_no_fallback")
    fb_triggers: list[dict[str, object]] = [
        {
            "symbol": sym,
            "has_objective_exchange_evidence": True,
            "triggers": ["status_non_trading"],
            "evidence": {"status_non_trading": st_val, "delivery_date_reached": reached},
        }
        for sym, st_val, reached in fb_cases
    ]
    _put_chained_shadow_day(
        store_fb,
        {
            "day": day_str,
            "as_of_utc": fetched_at,
            "input_manifests": {},
            "orderbook_depths": {
                sym: asdict(_empty_depth(sym, event_ms=as_of_ms)) for sym, _, _ in fb_cases
            },
            "live_quotes": {},
            "risk_controlled": {"risk_triggers": fb_triggers},
        },
    )
    out_fb = sh.verify_shadow_day_against_vision(
        store_fb,
        day_str,
        fetch=lambda u: (_ for _ in ()).throw(_http_err(u, 404)),
        code_commit=commit,
    )
    assert {c.symbol: c.status for c in out_fb.bbo_checks} == {
        sym: "invalid_bbo" for sym, _, _ in fb_cases
    }
    assert {c.symbol: c.status for c in out_fb.depth_checks} == {
        sym: "missing_vision_archive" for sym, _, _ in fb_cases
    }

    # 4. Adversarial guard P1-B & P2-1 (Round 42 P1 + P2): Even with explicit SETTLING in
    #    exchangeInfo, ANY existing Vision archive (late trades, quiet illiquid trades,
    #    mixed-day prev+early archive, wrong-day archive, corrupt ZIP, malformed CSV, or
    #    asymmetric bookDepth=200/aggTrades=404) MUST fail closed (NEVER non_trading_delisted)!
    store_tamper = LocalStore(tmp_path / "tamper")
    ex_sha_t = _write_exchange_info(
        store_tamper,
        ex_key,
        [
            {
                "symbol": "BTCUSDT",
                "contractType": "PERPETUAL",
                "quoteAsset": "USDT",
                "status": "SETTLING",
                "deliveryDate": delist_past_ms,
            }
        ],
    )
    rec_t_body: dict[str, object] = {
        "day": day_str,
        "as_of_utc": fetched_at,
        "input_manifests": {ex_key: ex_sha_t},
        "orderbook_depths": {"BTCUSDT": asdict(_empty_depth("BTCUSDT", event_ms=delist_past_ms))},
        "live_quotes": {},
    }
    _put_chained_shadow_day(store_tamper, rec_t_body)

    late_trade_ms = as_of_ms + 12 * 3_600_000
    agg_csv_late = (
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
        f"1,100.00,1.0,1,1,{as_of_ms - 180_000},false\n"
        f"2,100.05,1.0,2,2,{late_trade_ms},true\n"
    )
    agg_csv_prev_day = (
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
        f"1,5.00,1.0,1,1,{delist_past_ms},false\n"
    )
    agg_csv_malformed = (
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
        f"1,5.00,1.0,1,1,{early_day_ms},false\n"
        "2,5.01,TRUNCATED_ROW\n"
    )

    # 4a. Both bookDepth & late aggTrades exist -> fail closed.
    out_late = sh.verify_shadow_day_against_vision(
        store_tamper,
        day_str,
        fetch=lambda u: (
            _zip_csv(f"BTCUSDT-bookDepth-{day_str}.csv", depth_csv_ok)
            if "/bookDepth/" in u
            else (
                _zip_csv(f"BTCUSDT-aggTrades-{day_str}.csv", agg_csv_late)
                if "/aggTrades/" in u
                else (_ for _ in ()).throw(_http_err(u, 404))
            )
        ),
        code_commit=commit,
    )
    assert [c.status for c in out_late.bbo_checks] == ["invalid_bbo"]
    assert [c.status for c in out_late.depth_checks] == ["levels_insufficient"]

    # 4b. bookDepth=404 but aggTrades exists (quiet, mixed-day, wrong-day, corrupt, malformed)
    #     -> BOTH depth_checks AND bbo_checks MUST reject exemption!
    for agg_blob in (
        _zip_csv(f"BTCUSDT-aggTrades-{day_str}.csv", agg_csv_quiet),
        _zip_csv(f"BTCUSDT-aggTrades-{day_str}.csv", agg_csv_mixed_day),
        _zip_csv(f"BTCUSDT-aggTrades-{day_str}.csv", agg_csv_prev_day),
        _zip_csv(f"BTCUSDT-aggTrades-{day_str}.csv", agg_csv_malformed),
        b"PK\x03\x04corrupt",
    ):
        out_agg_exists = sh.verify_shadow_day_against_vision(
            store_tamper,
            day_str,
            fetch=lambda u, blob=agg_blob: (
                blob if "/aggTrades/" in u else (_ for _ in ()).throw(_http_err(u, 404))
            ),
            code_commit=commit,
        )
        assert [c.status for c in out_agg_exists.bbo_checks] == ["invalid_bbo"]
        assert [c.status for c in out_agg_exists.depth_checks] == ["missing_vision_archive"]

    # 4c. Asymmetric Vision: bookDepth=200 while aggTrades=404 -> NEITHER becomes delisted!
    out_asym = sh.verify_shadow_day_against_vision(
        store_tamper,
        day_str,
        fetch=lambda u: (
            _zip_csv(f"BTCUSDT-bookDepth-{day_str}.csv", depth_csv_ok)
            if "/bookDepth/" in u
            else (_ for _ in ()).throw(_http_err(u, 404))
        ),
        code_commit=commit,
    )
    assert [c.status for c in out_asym.bbo_checks] == ["invalid_bbo"]
    assert [c.status for c in out_asym.depth_checks] == ["levels_insufficient"]

    # 4d. Non-rebalance day (`live_quotes` only, `depth_snap is None`): explicit SETTLING +
    #     aggTrades=404 MUST still probe bookDepth; if bookDepth returns HTTP 200, refuse exemption!
    store_nonreb = LocalStore(tmp_path / "nonreb_asym")
    ex_sha_nr = _write_exchange_info(
        store_nonreb,
        ex_key,
        [
            {
                "symbol": "BTCUSDT",
                "contractType": "PERPETUAL",
                "quoteAsset": "USDT",
                "status": "SETTLING",
                "deliveryDate": delist_past_ms,
            }
        ],
    )
    _put_chained_shadow_day(
        store_nonreb,
        {
            "day": day_str,
            "as_of_utc": fetched_at,
            "input_manifests": {ex_key: ex_sha_nr},
            "orderbook_depths": {},
            "live_quotes": {"BTCUSDT": asdict(_live_quote("BTCUSDT"))},
        },
    )
    out_nr_200 = sh.verify_shadow_day_against_vision(
        store_nonreb,
        day_str,
        fetch=lambda u: (
            _zip_csv(f"BTCUSDT-bookDepth-{day_str}.csv", depth_csv_ok)
            if "/bookDepth/" in u
            else (_ for _ in ()).throw(_http_err(u, 404))
        ),
        code_commit=commit,
    )
    assert [c.status for c in out_nr_200.quote_bbo_checks] == ["missing_agg_archive"]

    # 5. Adversarial guard C (Round 41 §2.2/C5): Transient non-404 errors (HTTP 503, 429, Timeout,
    #    IncompleteRead, generic OSError) MUST NEVER be treated as confirmed Vision 404!
    for transient_exc in (
        _http_err("https://data.binance.vision/x", 503),
        _http_err("https://data.binance.vision/x", 429),
        TimeoutError("read timed out"),
        http.client.IncompleteRead(b"partial"),
        OSError("connection reset"),
    ):
        out_transient = sh.verify_shadow_day_against_vision(
            store_tamper,
            day_str,
            fetch=lambda _u, exc=transient_exc: (_ for _ in ()).throw(exc),
            code_commit=commit,
        )
        assert [c.status for c in out_transient.depth_checks] == ["missing_vision_archive"]
        assert [c.status for c in out_transient.bbo_checks] == ["invalid_bbo"]

    # Direct calls without `confirmed_404_symbols` must default fail-closed!
    direct_depth = sh.verify_depth_against_vision(
        {"BTCUSDT": _empty_depth("BTCUSDT", event_ms=delist_past_ms)},
        {"BTCUSDT": None},
        day_str=day_str,
        non_trading_reasons={"BTCUSDT": "status=SETTLING"},
    )
    assert [c.status for c in direct_depth] == ["missing_vision_archive"]
    direct_bbo = sh.verify_bbo_against_agg_trades(
        {"BTCUSDT": _empty_depth("BTCUSDT", event_ms=delist_past_ms)},
        {"BTCUSDT": None},
        day_str=day_str,
        non_trading_reasons={"BTCUSDT": "status=SETTLING"},
    )
    assert [c.status for c in direct_bbo] == ["invalid_bbo"]

    # 6. Adversarial guard D (Round 42 P2-2 + C1): Standalone `verify-depth` MUST verify the full
    #    shadow daily hash chain BEFORE trusting `input_manifests`, AND verify raw exchangeInfo
    #    existence & SHA-256!
    store_chain = LocalStore(tmp_path / "chain_tamper")
    ex_key_prev = f"{api.RAW_PREFIX}shadow-exchange-info/20261215T000531Z.jsonl.gz"
    ex_sha_prev = _write_exchange_info(
        store_chain,
        ex_key_prev,
        [
            {
                "symbol": "BTCUSDT",
                "contractType": "PERPETUAL",
                "quoteAsset": "USDT",
                "status": "TRADING",
                "deliveryDate": perp_default_ms,
            }
        ],
    )
    _put_chained_shadow_day(
        store_chain,
        {
            "day": prev_day_str,
            "as_of_utc": "2026-12-15T00:05:31Z",
            "input_manifests": {ex_key_prev: ex_sha_prev},
            "orderbook_depths": {},
            "live_quotes": {},
        },
    )
    ex_sha_legit = _write_exchange_info(
        store_chain,
        ex_key,
        [
            {
                "symbol": "BTCUSDT",
                "contractType": "PERPETUAL",
                "quoteAsset": "USDT",
                "status": "TRADING",
                "deliveryDate": perp_default_ms,
            }
        ],
    )
    legit_day2 = _put_chained_shadow_day(
        store_chain,
        {
            "day": day_str,
            "as_of_utc": fetched_at,
            "input_manifests": {ex_key: ex_sha_legit},
            "orderbook_depths": {"BTCUSDT": asdict(_empty_depth("BTCUSDT", event_ms=as_of_ms))},
            "live_quotes": {},
        },
    )
    # 6a. Forge raw exchangeInfo claiming SETTLING + update manifest in day2.json to match forged
    #     SHA while retaining old `hash` -> standalone verify-depth MUST raise ValueError & exit 1!
    forged_ex_key = f"{api.RAW_PREFIX}shadow-exchange-info/20261216T000532Z.jsonl.gz"
    forged_sha = _write_exchange_info(
        store_chain,
        forged_ex_key,
        [
            {
                "symbol": "BTCUSDT",
                "contractType": "PERPETUAL",
                "quoteAsset": "USDT",
                "status": "SETTLING",
                "deliveryDate": delist_past_ms,
            }
        ],
    )
    day2_path = tmp_path / "chain_tamper" / f"derived/shadow/u1-h0009/days/{day_str}.json"
    day1_path = tmp_path / "chain_tamper" / f"derived/shadow/u1-h0009/days/{prev_day_str}.json"
    tampered_day2 = dict(legit_day2, input_manifests={forged_ex_key: forged_sha})
    day2_path.write_bytes(json.dumps(tampered_day2, sort_keys=True).encode("utf-8"))
    with pytest.raises(ValueError, match="哈希不符"):
        sh.verify_shadow_day_against_vision(
            store_chain,
            day_str,
            fetch=lambda u: (_ for _ in ()).throw(_http_err(u, 404)),
            code_commit=commit,
        )
    rc_tampered_cli = cli.main(
        [
            "shadow",
            "verify-depth",
            "--local",
            str(tmp_path / "chain_tamper"),
            "--date",
            day_str,
            "--code-commit",
            commit,
        ]
    )
    assert rc_tampered_cli == 1
    capsys.readouterr()

    # 6b. Restore valid day2, but rewrite predecessor day1 (even with recomputed day1 hash) ->
    #     breaks day2.prev_hash -> verify-depth on day2 MUST raise ValueError!
    day2_path.write_bytes(json.dumps(legit_day2, sort_keys=True).encode("utf-8"))
    tampered_day1_body = {
        "day": prev_day_str,
        "as_of_utc": "2026-12-15T00:05:31Z",
        "prev_hash": sh.GENESIS_HASH,
        "input_manifests": {ex_key_prev: ex_sha_prev},
        "orderbook_depths": {},
        "live_quotes": {},
        "note": "tampered_predecessor",
    }
    tampered_day1 = dict(tampered_day1_body, hash=sh.canonical_record_hash(tampered_day1_body))
    day1_path.write_bytes(json.dumps(tampered_day1, sort_keys=True).encode("utf-8"))
    with pytest.raises(ValueError, match="哈希链断裂"):
        sh.verify_shadow_day_against_vision(
            store_chain,
            day_str,
            fetch=lambda u: (_ for _ in ()).throw(_http_err(u, 404)),
            code_commit=commit,
        )

    # 6c. Valid chained record whose raw shadow-exchange-info has mismatched SHA or is missing!
    store_bad_sha = LocalStore(tmp_path / "bad_sha")
    _write_exchange_info(
        store_bad_sha,
        ex_key,
        [
            {
                "symbol": "BTCUSDT",
                "contractType": "PERPETUAL",
                "quoteAsset": "USDT",
                "status": "SETTLING",
                "deliveryDate": delist_past_ms,
            }
        ],
    )
    _put_chained_shadow_day(store_bad_sha, dict(rec_t_body, input_manifests={ex_key: "0" * 64}))
    with pytest.raises(ValueError, match="校验和不符"):
        sh.verify_shadow_day_against_vision(
            store_bad_sha, day_str, fetch=_happy_fetch, code_commit=commit
        )

    store_missing_ex = LocalStore(tmp_path / "missing_ex")
    _put_chained_shadow_day(store_missing_ex, rec_t_body)
    with pytest.raises(FileNotFoundError, match="原始 exchangeInfo 缺失"):
        sh.verify_shadow_day_against_vision(
            store_missing_ex, day_str, fetch=_happy_fetch, code_commit=commit
        )

    # 7. Settlement audit excludes `non_trading_delisted`, keeps active hard_errors=0 strict, and
    #    fails closed when zero active snapshots remain.
    def _ok_check(sym: str, day_s: str, src: str) -> sh.BboCrossCheck:
        return sh.BboCrossCheck(
            symbol=sym,
            day=day_s,
            anchor_time_ms=as_of_ms,
            anchor_source="quote_time_ms" if src == "live_quote" else "event_time_ms",
            window_ms=2_000,
            tolerance_bps=5.0,
            tokyo_best_bid=99.99,
            tokyo_best_ask=100.01,
            tokyo_top_half_spread_bps=1.0,
            nearest_buy_price=100.01,
            nearest_buy_gap_ms=0,
            buy_vs_ask_bps=0.0,
            nearest_sell_price=99.99,
            nearest_sell_gap_ms=0,
            sell_vs_bid_bps=0.0,
            agg_implied_half_spread_bps=1.0,
            window_trade_count=2,
            status="ok",
            detail="ok",
            source=src,  # type: ignore[arg-type]
        )

    delisted_bbo = [c for c in outcome.bbo_checks if c.status == "non_trading_delisted"]
    assert len(delisted_bbo) == 3
    outcomes_16: list[sh.ShadowVerifyOutcome] = []
    for i in range(16):
        d_s = f"2026-12-{8 + i:02d}"
        bbo_list = [_ok_check(s, d_s, "orderbook_depth") for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT")]
        if d_s == day_str:
            bbo_list.extend(delisted_bbo)
        quote_list = [_ok_check(s, d_s, "live_quote") for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT")]
        outcomes_16.append(
            sh.ShadowVerifyOutcome(
                day=d_s,
                code_commit=commit,
                out_key=f"derived/shadow/u1-h0009/depth-checks/{d_s}.json",
                written=True,
                depth_checks=[],
                bbo_checks=bbo_list,
                quote_bbo_checks=quote_list,
            )
        )

    audit_store = LocalStore(tmp_path / "settle")
    audit_res = settle.audit_g5_bbo_settlement(
        audit_store,
        start_day="2026-12-08",
        end_day="2026-12-23",
        code_commit=commit,
        outcomes=outcomes_16,
        exogenous_liquidity_by_symbol={"BTCUSDT": 1e9, "ETHUSDT": 5e8, "SOLUSDT": 1e8},
        rehearsal=True,
    )
    assert audit_res.passed is True
    assert audit_res.hard_error_count == 0
    assert audit_res.missing_archive_count == 0
    assert audit_res.excluded_non_trading_count == 3
    assert audit_res.total_snapshots == 16 * 6
    saved_report = json.loads(audit_store.get(audit_res.out_key))
    assert saved_report["excluded_non_trading_count"] == 3
    assert len(saved_report["excluded_non_trading_snapshots"]) == 3

    # Active invalid_bbo alongside non_trading_delisted MUST still fail with hard_errors:1!
    bad_active = sh.BboCrossCheck(
        symbol="BTCUSDT",
        day=day_str,
        anchor_time_ms=as_of_ms,
        anchor_source="event_time_ms",
        window_ms=2_000,
        tolerance_bps=5.0,
        tokyo_best_bid=None,
        tokyo_best_ask=100.01,
        tokyo_top_half_spread_bps=None,
        nearest_buy_price=None,
        nearest_buy_gap_ms=None,
        buy_vs_ask_bps=None,
        nearest_sell_price=None,
        nearest_sell_gap_ms=None,
        sell_vs_bid_bps=None,
        agg_implied_half_spread_bps=None,
        window_trade_count=0,
        status="invalid_bbo",
        detail="invalid",
        source="orderbook_depth",
    )
    outcomes_bad = list(outcomes_16)
    outcomes_bad[0] = sh.ShadowVerifyOutcome(
        day=outcomes_16[0].day,
        code_commit=commit,
        out_key=outcomes_16[0].out_key,
        written=True,
        depth_checks=[],
        bbo_checks=[*outcomes_16[0].bbo_checks, bad_active],
        quote_bbo_checks=outcomes_16[0].quote_bbo_checks,
    )
    bad_audit = settle.audit_g5_bbo_settlement(
        LocalStore(tmp_path / "settle_bad"),
        start_day="2026-12-08",
        end_day="2026-12-23",
        code_commit=commit,
        outcomes=outcomes_bad,
        exogenous_liquidity_by_symbol={"BTCUSDT": 1e9, "ETHUSDT": 5e8, "SOLUSDT": 1e8},
        rehearsal=True,
    )
    assert bad_audit.passed is False
    assert bad_audit.hard_error_count == 1
    assert "hard_errors:1" in bad_audit.fail_reasons
    assert bad_audit.excluded_non_trading_count == 3

    # All-delisted audit MUST still fail with zero_bbo_snapshots!
    empty_audit = settle.audit_g5_bbo_settlement(
        LocalStore(tmp_path / "settle_empty"),
        start_day=day_str,
        end_day=day_str,
        code_commit=commit,
        outcomes=[
            sh.ShadowVerifyOutcome(
                day=day_str,
                code_commit=commit,
                out_key="k",
                written=True,
                depth_checks=[],
                bbo_checks=delisted_bbo,
                quote_bbo_checks=[],
            )
        ],
        rehearsal=True,
    )
    assert empty_audit.passed is False
    assert "zero_bbo_snapshots" in empty_audit.fail_reasons
    assert empty_audit.excluded_non_trading_count == 3

    # All-delisted CLI verify-depth MUST return 2 (incomplete), never 0!
    store_all_del = LocalStore(tmp_path / "all_del")
    ex_sha_ad = _write_exchange_info(
        store_all_del,
        ex_key,
        [
            {
                "symbol": "GONE1USDT",
                "contractType": "PERPETUAL",
                "quoteAsset": "USDT",
                "status": "SETTLING",
                "deliveryDate": delist_past_ms,
            }
        ],
    )
    _put_chained_shadow_day(
        store_all_del,
        {
            "day": day_str,
            "as_of_utc": fetched_at,
            "input_manifests": {ex_key: ex_sha_ad},
            "orderbook_depths": {
                "GONE1USDT": asdict(_empty_depth("GONE1USDT", event_ms=delist_past_ms))
            },
            "live_quotes": {},
        },
    )
    rc_all_del = cli.main(
        [
            "shadow",
            "verify-depth",
            "--local",
            str(tmp_path / "all_del"),
            "--date",
            day_str,
            "--code-commit",
            commit,
        ]
    )
    assert rc_all_del == 2
    capsys.readouterr()

    # CLI settle-audit --rehearsal prints `已下架跳过` count with zero market numbers and exits 3.
    monkeypatch.setattr(settle, "audit_g5_bbo_settlement", lambda *a, **kw: audit_res)
    rc_settle = cli.main(
        [
            "shadow",
            "settle-audit",
            "--local",
            str(tmp_path / "settle"),
            "--start-date",
            "2026-12-08",
            "--end-date",
            "2026-12-23",
            "--code-commit",
            commit,
            "--rehearsal",
        ]
    )
    settle_out = capsys.readouterr().out
    assert rc_settle == 3
    assert "已下架跳过 3" in settle_out
    assert "99.99" not in settle_out and "100.01" not in settle_out
