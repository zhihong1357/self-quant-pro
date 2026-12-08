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
        "hash": "d" * 64,
        "prev_hash": sh.GENESIS_HASH,
        "orderbook_depths": {"OKUSDT": asdict(ok_snap), "THINUSDT": asdict(thin_snap)},
    }
    store.put("derived/shadow/u1-h0009/days/2026-12-09.json", json.dumps(rec_info).encode())
    rc_info = cli.main(["shadow", "verify-depth", "--local", str(tmp_path), "--date", "2026-12-09"])
    out_info = capsys.readouterr().out
    assert rc_info == 0
    assert (
        "双边通过 1" in out_info and "单侧上界通过 1" in out_info and "深度偏差超限 0" in out_info
    )
    assert "双向通过 2" in out_info

    rec_bad = {
        "day": "2026-12-10",
        "hash": "e" * 64,
        "prev_hash": "d" * 64,
        "orderbook_depths": {"LOWMISMATCHUSDT": asdict(low_snap)},
    }
    store.put("derived/shadow/u1-h0009/days/2026-12-10.json", json.dumps(rec_bad).encode())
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
    store.put(
        "derived/shadow/u1-h0009/days/2026-12-09.json",
        json.dumps(
            {
                "day": "2026-12-09",
                "hash": "a" * 64,
                "prev_hash": sh.GENESIS_HASH,
                "orderbook_depths": {"BTCUSDT": asdict(btc_normal)},
            }
        ).encode(),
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
    store.put(
        "derived/shadow/u1-h0009/days/2026-12-10.json",
        json.dumps(
            {
                "day": "2026-12-10",
                "hash": "b" * 64,
                "prev_hash": "a" * 64,
                "orderbook_depths": {"BTCUSDT": asdict(btc_1000x)},
            }
        ).encode(),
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
        "hash": "c" * 64,
        "prev_hash": "b" * 64,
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
    store.put("derived/shadow/u1-h0009/days/2026-12-11.json", json.dumps(legacy_rec).encode())
    rc_legacy = cli.main(
        ["shadow", "verify-depth", "--local", str(tmp_path), "--date", "2026-12-11"]
    )
    out_legacy = capsys.readouterr().out
    assert rc_legacy == 1
    assert "档位缺失 1" in out_legacy

    # Case 4: Non-rebalance day (0 symbols) still exits 0!
    empty_rec = {
        "day": "2026-12-12",
        "hash": "d" * 64,
        "prev_hash": "c" * 64,
        "orderbook_depths": {},
    }
    store.put("derived/shadow/u1-h0009/days/2026-12-12.json", json.dumps(empty_rec).encode())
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
    store.put(
        "derived/shadow/u1-h0009/days/2026-12-09.json",
        json.dumps(
            {
                "day": "2026-12-09",
                "hash": "1" * 64,
                "prev_hash": sh.GENESIS_HASH,
                "orderbook_depths": {
                    "BTCUSDT": asdict(btc_snap),
                    "ETHUSDT": asdict(eth_snap),
                    "SOLUSDT": asdict(sol_crossed),
                },
            }
        ).encode(),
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
    store.put(
        "derived/shadow/u1-h0009/days/2026-12-10.json",
        json.dumps(
            {
                "day": "2026-12-10",
                "hash": "2" * 64,
                "prev_hash": "1" * 64,
                "orderbook_depths": {
                    "BTCUSDT": asdict(btc_snap),
                    "ETHUSDT": asdict(eth_snap),
                },
            }
        ).encode(),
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
    store.put(
        "derived/shadow/u1-h0009/days/2026-12-11.json",
        json.dumps(
            {
                "day": "2026-12-11",
                "hash": "3" * 64,
                "prev_hash": "2" * 64,
                "orderbook_depths": {"BTCUSDT": asdict(btc_snap)},
            }
        ).encode(),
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
        "hash": "c" * 64,
        "prev_hash": sh.GENESIS_HASH,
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
    store.put("derived/shadow/u1-h0009/days/2026-12-09.json", json.dumps(day_rec).encode())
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
