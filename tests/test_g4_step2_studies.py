"""End-to-end tests for G4 Step 2 scaffolding (multi-source PIT, RF IPC, expected_rf_sha)
and both real-research studies (`h0009_capacity_admission` and `u2_proxy_stress`)."""

from __future__ import annotations

import hashlib
import io
import json
import math
import random
import shutil
import subprocess
import tomllib
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import polars as pl
import pytest

from sqp import ledger
from sqp.data.build import checksum_key
from sqp.data.pit import AccessRefused, IntegrityError, PointInTime, snapshot_datasets_ready
from sqp.research import calendar, engine, ipc, model, run, trials
from sqp.research.studies import h0009_capacity_admission, u2_proxy_stress, u2_stagflation_stress
from sqp.storage import LocalStore

ROOT = Path(__file__).resolve().parents[1]


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


def _merge(root: Path, msg: str = "commit") -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", msg, "--allow-empty")
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    return _git(root, "rev-parse", "HEAD")


def _put_part(store: LocalStore, pq_key: str, df: pl.DataFrame, input_tag: str = "raw/x") -> None:
    buf = io.BytesIO()
    df.write_parquet(buf)
    raw = buf.getvalue()
    store.put(pq_key, raw)
    store.put(
        checksum_key(pq_key),
        ledger.canonical(
            {"key": pq_key, "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
        ),
    )
    store.put(
        pq_key.removesuffix(".parquet") + ".inputs.json",
        ledger.canonical({"part": pq_key, "inputs": [input_tag]}),
    )


def _init_mini_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    shutil.copytree(ROOT / "config", repo / "config")
    subdirs = (
        "registry/universes",
        "registry/hypotheses",
        "registry/inherited",
        "registry/ledger",
        "src/sqp/research/studies",
    )
    for sub in subdirs:
        (repo / sub).mkdir(parents=True)
    shutil.copy(ROOT / "registry/universes/U1.toml", repo / "registry/universes/U1.toml")
    shutil.copy(ROOT / "registry/universes/U2.toml", repo / "registry/universes/U2.toml")
    shutil.copy(ROOT / "registry/hypotheses/H-0009.toml", repo / "registry/hypotheses/H-0009.toml")
    shutil.copy(ROOT / "registry/hypotheses/H-0011.toml", repo / "registry/hypotheses/H-0011.toml")
    shutil.copy(ROOT / "registry/inherited/trials.json", repo / "registry/inherited/trials.json")
    for study_file in (
        "h0009_capacity_admission.py",
        "u2_proxy_stress.py",
        "u2_stagflation_stress.py",
    ):
        shutil.copy(
            ROOT / "src/sqp/research/studies" / study_file,
            repo / "src/sqp/research/studies" / study_file,
        )
    for name in ("approvals.jsonl", "refusals.jsonl", "trials.jsonl"):
        (repo / "registry/ledger" / name).write_text("", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "test")
    _git(repo, "config", "commit.gpgsign", "false")
    _merge(repo, "init")
    return repo


def _populate_u2_store(
    store: LocalStore, *, start_year: int = 2010, end_year: int = 2016
) -> tuple[list[date], list[date]]:
    """Create synthetic checksum-verified US Treasury + Kenneth French datasets."""
    rng = random.Random(20261207)
    all_dates: list[date] = []
    cur = date(start_year, 1, 1)
    while cur <= date(end_year, 12, 31):
        if calendar.is_trading_day("nyse_trading_days", cur):
            all_dates.append(cur)
        cur += timedelta(days=1)

    # 1) US Treasury par yield curve (yearly parts; 2013 gets r01 + r02 to test revision dedup).
    y10 = 0.032
    y3m = 0.025
    by_year_rows: dict[int, list[tuple[date, str, float, datetime]]] = {}
    for d in all_dates:
        y10 = max(0.005, min(0.08, y10 + rng.gauss(-0.00001, 0.0004)))
        y3m = max(0.002, min(0.06, y3m + rng.gauss(0.0, 0.0001)))
        kt = datetime(d.year, d.month, d.day, tzinfo=UTC) + timedelta(days=1)
        by_year_rows.setdefault(d.year, []).append((d, "3 Mo", y3m, kt))
        by_year_rows[d.year].append((d, "10 Yr", y10, kt))

    for yr, rows in by_year_rows.items():
        df = pl.DataFrame(
            {
                "date": [r[0] for r in rows],
                "series": [r[1] for r in rows],
                "value": [r[2] for r in rows],
                "knowable_time": pl.Series([r[3] for r in rows]).cast(pl.Datetime("us", "UTC")),
            }
        )
        if yr == 2013:
            # Plant older r01 revision with different value; PIT must select ONLY r02!
            old_df = df.with_columns(value=pl.col("value") + 0.01)
            _put_part(
                store,
                f"datasets/us-treasury/ust-par-yield-curve/v1/{yr}.r01.parquet",
                old_df,
                f"raw/us-treasury/{yr}_old.csv",
            )
            _put_part(
                store,
                f"datasets/us-treasury/ust-par-yield-curve/v1/{yr}.r02.parquet",
                df,
                f"raw/us-treasury/{yr}.csv",
            )
        else:
            _put_part(
                store,
                f"datasets/us-treasury/ust-par-yield-curve/v1/{yr}.r01.parquet",
                df,
                f"raw/us-treasury/{yr}.csv",
            )

    # 2) Kenneth French factors (two dated snapshots -> PIT must select ONLY latest unless pinned).
    ff_rows: list[tuple[date, str, float, datetime]] = []
    ind_rows: list[tuple[date, str, float, datetime]] = []
    ind_names = [f"Ind{i:02d}" for i in range(8)]
    for idx, d in enumerate(all_dates):
        ny, nm = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
        # End of following month (matches u2_base._french_knowable).
        next_next = date(ny + (1 if nm == 12 else 0), 1 if nm == 12 else nm + 1, 1)
        last_dom = next_next - timedelta(days=1)
        kt = datetime(last_dom.year, last_dom.month, last_dom.day, 23, 59, 59, tzinfo=UTC)
        trend_drift = 0.0006 if (idx % 360) < 240 else -0.0005
        mkt_rf = trend_drift + rng.gauss(0.0, 0.009)
        rf_d = 0.025 / 252.0
        ff_rows.append((d, "Mkt-RF", mkt_rf, kt))
        ff_rows.append((d, "RF", rf_d, kt))
        for j, name in enumerate(ind_names):
            ind_ret = (trend_drift + 0.0001 * (j % 3)) + rng.gauss(0.0, 0.011)
            ind_rows.append((d, name, ind_ret, kt))

    ff_df = pl.DataFrame(
        {
            "date": [r[0] for r in ff_rows],
            "series": [r[1] for r in ff_rows],
            "value": [r[2] for r in ff_rows],
            "knowable_time": pl.Series([r[3] for r in ff_rows]).cast(pl.Datetime("us", "UTC")),
        }
    )
    ind_df = pl.DataFrame(
        {
            "date": [r[0] for r in ind_rows],
            "series": [r[1] for r in ind_rows],
            "value": [r[2] for r in ind_rows],
            "knowable_time": pl.Series([r[3] for r in ind_rows]).cast(pl.Datetime("us", "UTC")),
        }
    )
    # Plant older snapshot 20261101 + newer snapshot 20261201.
    _put_part(
        store,
        "datasets/kenneth-french/ff-us-factors-daily/v1/snapshot_20261101.r01.parquet",
        ff_df.with_columns(value=pl.col("value") * 0.5),
        "raw/kenneth-french/20261101.zip",
    )
    _put_part(
        store,
        "datasets/kenneth-french/ff-us-factors-daily/v1/snapshot_20261201.r01.parquet",
        ff_df,
        "raw/kenneth-french/20261201.zip",
    )
    _put_part(
        store,
        "datasets/kenneth-french/ff-us-49-industries-daily/v1/snapshot_20261201.r01.parquet",
        ind_df,
        "raw/kenneth-french/ind_20261201.zip",
    )
    exp_dates = [d for d in all_dates if d <= date(2015, 11, 30)]
    return all_dates, exp_dates


def test_pit_multi_source_u2_tables_and_risk_free_returns_authorization(tmp_path: Path) -> None:
    """PIT multi-source reads enforce revision/snapshot dedup, checksums, and segment guards."""
    repo = _init_mini_repo(tmp_path)
    store = LocalStore(tmp_path / "lake")
    _, exp_dates = _populate_u2_store(store, start_year=2012, end_year=2016)
    pit = PointInTime(repo, store, universe="U2")

    end_exp = datetime(2015, 12, 31, 23, 59, 59, tzinfo=UTC)
    ust = pit.table("us-treasury/ust-par-yield-curve", end=end_exp)
    # No duplicate (date, series) rows even though 2013 had r01 and r02!
    assert not ust.select(["date", "series"]).is_duplicated().any()
    assert ust["date"].max() <= date(2015, 12, 30)
    assert "datasets/us-treasury/ust-par-yield-curve/v1/2013.r02.parquet" in pit.inputs
    assert "datasets/us-treasury/ust-par-yield-curve/v1/2013.r01.parquet" not in pit.inputs

    # Kenneth French picks ONLY latest snapshot 20261201 unless pinned via @YYYYMMDD.
    ff_latest = pit.table("kenneth-french/ff-us-factors-daily", end=end_exp)
    assert not ff_latest.select(["date", "series"]).is_duplicated().any()
    assert ff_latest["date"].max() == date(2015, 11, 30)
    assert (
        "datasets/kenneth-french/ff-us-factors-daily/v1/snapshot_20261201.r01.parquet" in pit.inputs
    )

    pit_pin = PointInTime(repo, store, universe="U2")
    ff_old = pit_pin.table("kenneth-french/ff-us-factors-daily@20261101", end=end_exp)
    assert ff_old.height == ff_latest.height
    assert (
        "datasets/kenneth-french/ff-us-factors-daily/v1/snapshot_20261101.r01.parquet"
        in pit_pin.inputs
    )

    # Bad dataset names rejected cleanly.
    with pytest.raises(ValueError, match="不支持 @YYYYMMDD"):
        pit.table("us-treasury/ust-par-yield-curve@20261201", end=end_exp)
    with pytest.raises(ValueError, match="dataset 名称不合法"):
        pit.table("../secret/table", end=end_exp)

    # Cross-universe leak guard: U1 exploration (up to 2024-01) MUST NOT read U2 sources
    # (which would leak U2 2016-2023 confirmation!), and U2 MUST NOT read Binance tables.
    pit_u1 = PointInTime(repo, store, universe="U1")
    with pytest.raises(AccessRefused, match="仅限研究宇宙 U2"):
        pit_u1.table(
            "kenneth-french/ff-us-factors-daily",
            end=datetime(2023, 12, 31, tzinfo=UTC),
        )
    with pytest.raises(AccessRefused, match="仅限研究宇宙 U2"):
        pit_u1.table(
            "us-treasury/ust-par-yield-curve",
            end=datetime(2023, 12, 31, tzinfo=UTC),
        )
    with pytest.raises(AccessRefused, match="仅限研究宇宙 U1"):
        pit.table("um-klines-1h", end=end_exp)

    # Reading 2016 confirmation window on exploration PIT MUST fail closed with AccessRefused!
    with pytest.raises(AccessRefused):
        pit.table("us-treasury/ust-par-yield-curve", end=datetime(2016, 2, 1, tzinfo=UTC))

    # pit.risk_free_returns matches direct calendar.compute_risk_free_returns bit-for-bit!
    u2_sub = [d for d in exp_dates if d >= date(2013, 1, 2)]
    rf_pit = pit.risk_free_returns(u2_sub, frequency="daily", segment_start=date(2013, 1, 2))
    ucard = tomllib.loads((repo / "registry/universes/U2.toml").read_text(encoding="utf-8"))
    rf_direct = calendar.compute_risk_free_returns(
        store,
        calendar.parse_universe_risk_free(ucard),
        calendar_id="nyse_trading_days",
        frequency="daily",
        segment_start=date(2013, 1, 2),
        return_dates=u2_sub,
    )
    assert rf_pit["returns"] == list(rf_direct.returns)
    assert rf_pit["risk_free_sha256"] == model.hash_risk_free_series(u2_sub, rf_direct.returns)
    assert rf_pit["rf_inputs_sha256"] == rf_direct.rf_inputs_sha256

    # Requesting 2016 confirmation RF date on exploration PIT -> AccessRefused!
    with pytest.raises(AccessRefused):
        pit.risk_free_returns([*u2_sub, date(2016, 1, 4)], frequency="daily")

    # Tampered Parquet checksum -> IntegrityError!
    pq_path = store.root / "datasets/us-treasury/ust-par-yield-curve/v1/2014.r01.parquet"
    pq_path.write_bytes(pq_path.read_bytes() + b"corrupt")
    with pytest.raises(IntegrityError, match=r"校验失败|对不上"):
        PointInTime(repo, store, universe="U2").table(
            "us-treasury/ust-par-yield-curve", end=end_exp
        )


def test_expected_risk_free_sha256_blocks_all_zero_rf_residual() -> None:
    """Model B Round-22 §3: expected_risk_free_sha256 rejects all-zero fake RF in admission."""
    rng = random.Random(99)
    n = 260
    dates: list[date] = []
    cur = date(2020, 1, 2)
    while len(dates) < n:
        if cur.weekday() < 5:
            dates.append(cur)
        cur += timedelta(days=1)
    dates_t = tuple(dates)
    true_rf = [0.045 / 252.0] * n
    expected_sha = model.hash_risk_free_series(dates_t, true_rf)
    zero_rf_map = dict.fromkeys(dates_t, 0.0)
    true_rf_map = dict(zip(dates_t, true_rf, strict=True))

    base_s = model.SleeveSeries(
        "s_base",
        "track_s",
        "return_driver",
        dates_t,
        tuple(0.0005 + rng.gauss(0.0, 0.008) for _ in range(n)),
    )
    cand_s = model.SleeveSeries(
        "s_cand",
        "track_a",
        "return_driver",
        dates_t,
        tuple(0.045 / 252.0 + rng.gauss(0.0, 0.0005) for _ in range(n)),
    )
    cfg = model.UnifiedModelConfig(min_vol_periods=20)
    spec = model.AdmissionSpec(
        "H-0095", "tradfi.rf-check", "return_driver", "marginal_contribution"
    )

    rb_zero = model.combine_sleeves([base_s], config=cfg, risk_free_returns=zero_rf_map)
    ra_zero = model.combine_sleeves([base_s, cand_s], config=cfg, risk_free_returns=zero_rf_map)
    with pytest.raises(ValueError, match="预期指纹"):
        model.evaluate_signal_admission(
            spec,
            existing_family_roles={},
            baseline_result=rb_zero,
            augmented_result=ra_zero,
            expected_risk_free_sha256=expected_sha,
        )

    rb_ok = model.combine_sleeves([base_s], config=cfg, risk_free_returns=true_rf_map)
    ra_ok = model.combine_sleeves([base_s, cand_s], config=cfg, risk_free_returns=true_rf_map)
    adm = model.evaluate_signal_admission(
        spec,
        existing_family_roles={},
        baseline_result=rb_ok,
        augmented_result=ra_ok,
        expected_risk_free_sha256=expected_sha,
    )
    assert adm.risk_free_sha256 == expected_sha
    assert adm.admitted is False


def test_task_a_h0009_capacity_admission_end_to_end_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Task A (`h0009_capacity_admission`): matches engine turnover, runs in subprocess sandbox."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    repo = _init_mini_repo(tmp_path)
    store = LocalStore(tmp_path / "lake_u1")

    # Build synthetic Binance U1 klines + funding over 2021-11 .. 2022-04 (covers bear_year=2022).
    rng = random.Random(20261208)
    start_dt = datetime(2021, 11, 1, 0, 0, tzinfo=UTC)
    end_dt = datetime(2022, 4, 15, 0, 0, tzinfo=UTC)
    n_symbols = 24  # 8 per third -> 16 in small/mid two-thirds, >= min_names=10
    symbols = [f"COIN{i:02d}USDT" for i in range(n_symbols)]

    # Split into low-funding winners (low negative/zero funding -> we go LONG) vs high-funding
    # losers (high positive funding -> we go SHORT and collect funding + mean reversion).
    base_adv = [2_000_000.0 + i * 800_000.0 for i in range(n_symbols)]
    prices_cur = [10.0 + i for i in range(n_symbols)]

    kline_by_month: dict[str, list[tuple]] = {}
    fund_by_month: dict[str, list[tuple]] = {}
    cur = start_dt
    while cur <= end_dt:
        ym = f"{cur.year:04d}-{cur.month:02d}"
        kt_bar = cur + timedelta(hours=1)
        is_settle = cur.hour in (0, 8, 16)
        for i, sym in enumerate(symbols):
            # Persistent cross-sectional funding rate: lower half negative, upper half positive.
            rank_pos = (i % 8) - 3.5  # spread across all liquidity thirds
            fr = 0.0004 * rank_pos + rng.gauss(0.0, 0.00005)
            # Mildly negative price drift for crowded high-funding longs -> positive carry + price.
            h_ret = -0.00003 * rank_pos + rng.gauss(0.0, 0.003)
            p_close = max(0.5, prices_cur[i] * (1.0 + h_ret))
            p_high = p_close * 1.0025
            p_low = p_close * 0.9975
            prices_cur[i] = p_close
            qvol = base_adv[i] / 24.0
            vol = qvol / p_close
            kline_by_month.setdefault(ym, []).append(
                (sym, cur, p_close, p_high, p_low, vol, qvol, kt_bar)
            )
            if is_settle:
                fund_by_month.setdefault(ym, []).append(
                    (sym, cur, fr, 8, cur + timedelta(seconds=5))
                )
        cur += timedelta(hours=1)

    for ym, rows in kline_by_month.items():
        df = pl.DataFrame(
            {
                "symbol": [r[0] for r in rows],
                "open_time": pl.Series([r[1] for r in rows]).cast(pl.Datetime("us", "UTC")),
                "close": [r[2] for r in rows],
                "high": [r[3] for r in rows],
                "low": [r[4] for r in rows],
                "volume": [r[5] for r in rows],
                "quote_volume": [r[6] for r in rows],
                "knowable_time": pl.Series([r[7] for r in rows]).cast(pl.Datetime("us", "UTC")),
            }
        )
        _put_part(
            store, f"datasets/binance-vision/um-klines-1h/v1/{ym}.r01.parquet", df, f"raw/k/{ym}"
        )

    for ym, rows in fund_by_month.items():
        df = pl.DataFrame(
            {
                "symbol": [r[0] for r in rows],
                "calc_time": pl.Series([r[1] for r in rows]).cast(pl.Datetime("us", "UTC")),
                "funding_rate": [r[2] for r in rows],
                "funding_interval_hours": [r[3] for r in rows],
                "knowable_time": pl.Series([r[4] for r in rows]).cast(pl.Datetime("us", "UTC")),
            }
        )
        _put_part(
            store, f"datasets/binance-vision/um-funding/v1/{ym}.r01.parquet", df, f"raw/f/{ym}"
        )

    params = {
        "bear_year": 2022,
        "capital_grid_usd": [1000.0, 10000.0, 100000.0, 1000000.0, 50000000.0],
        "end": "2022-04-14",
        "ewc_nu": 12,
        "groups": 5,
        "half_spread_bps": 2.0,
        "impact_coeff": 0.15,
        "liquidity_days": 15,
        "liquidity_min_days": 10,
        "maker_fee": 0.0002,
        "maker_fee_bps": 2.0,
        "max_adv_participation": 0.05,
        "micro_drift_band": 0.01,
        "min_names": 10,
        "min_trade_notional_usd": 10.0,
        "min_volume": 1_000_000,
        "offset_minutes": 1,
        "precommitted_allowlist": {"H-0009": ["0030", "T-0006"]},
        "read_from": "2021-11-01",
        "read_until": "2022-04-15T23:59:59",
        "rebalance_hours": 168,
        "spread_days": 15,
        "spread_min_days": 10,
        "start": "2021-12-01",
        "stressed_cost_multiplier": 2.0,
        "taker_fee": 0.0005,
        "taker_fee_bps": 5.0,
    }
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-0009",
            "study": "h0009_capacity_admission",
            "segment": "exploration",
            "params": params,
            "note": "synthetic Task A test",
        },
    )
    _merge(repo, "register T-0001 h0009")

    # 1) Verify execution turnover matches `engine.portfolio_returns` to 1e-12 directly.
    pit_dir = PointInTime(repo, store, universe="U1")
    kl = pit_dir.table(
        "um-klines-1h",
        start=datetime(2021, 11, 1, tzinfo=UTC),
        end=datetime(2022, 4, 15, 23, 59, 59, tzinfo=UTC),
        columns=h0009_capacity_admission.COLUMNS,
    )
    fn = pit_dir.table(
        "um-funding",
        start=datetime(2021, 11, 1, tzinfo=UTC),
        end=datetime(2022, 4, 15, 23, 59, 59, tzinfo=UTC),
    )
    bars = h0009_capacity_admission.valid_bars(kl)
    times = engine.rebalance_times(
        datetime(2021, 12, 1, 0, 1, tzinfo=UTC),
        datetime(2022, 4, 14, 0, 1, tzinfo=UTC),
        timedelta(hours=168),
    )
    px = engine.prices_at(bars, times, max_staleness=timedelta(hours=1))
    rets = engine.period_returns(px)
    liq = h0009_capacity_admission.liquidity_table(
        h0009_capacity_admission.daily_volume(bars), 15, 10
    )
    sp = h0009_capacity_admission.half_spread_table(bars, 15, 10)
    vol_t = h0009_capacity_admission.daily_vol_table(bars, 15, 10)
    thirds = h0009_capacity_admission.eligible_thirds(px, liq, sp, 1_000_000.0)
    tradable = px.join(
        thirds.filter((pl.col("third") <= 2) & (pl.col("time") < times[-1])),
        on=["symbol", "time"],
        how="semi",
    )
    sig = h0009_capacity_admission.funding_signal(fn, times, timedelta(hours=168))
    wts = engine.quantile_weights(sig, tradable, groups=5, long="low", min_names=10)
    cry = h0009_capacity_admission.funding_carry(fn, times)
    eng_net = engine.portfolio_returns(wts, rets, carry=cry, cost_rate=0.0)
    execs_raw, execs_band, _ = h0009_capacity_admission.build_executions(
        wts, rets, cry, liq, vol_t, min_volume=1_000_000.0, micro_drift_band=0.01
    )
    assert len(execs_raw) == eng_net.height
    for ex, row in zip(execs_raw, eng_net.iter_rows(named=True), strict=True):
        assert math.isclose(ex.gross_return, float(row["gross"]), abs_tol=1e-12)
        assert math.isclose(ex.funding_return, float(row["carry"]), abs_tol=1e-12)
        assert math.isclose(
            sum(leg.weight_delta for leg in ex.legs), float(row["turnover"]), abs_tol=1e-12
        )

    # 1b) Stateful 1% no-trade-band variant matches engine.portfolio_returns on realized weights!
    execs_band_chk, actual_wts, _ = h0009_capacity_admission.simulate_band_executions(
        wts, rets, cry, liq, vol_t, min_volume=1_000_000.0, micro_drift_band=0.01
    )
    eng_band = engine.portfolio_returns(actual_wts, rets, carry=cry, cost_rate=0.0)
    assert len(execs_band) == len(execs_band_chk) == eng_band.height
    for ex, row in zip(execs_band_chk, eng_band.iter_rows(named=True), strict=True):
        assert math.isclose(ex.gross_return, float(row["gross"]), abs_tol=1e-12)
        assert math.isclose(ex.funding_return, float(row["carry"]), abs_tol=1e-12)
        assert math.isclose(
            sum(leg.weight_delta for leg in ex.legs), float(row["turnover"]), abs_tol=1e-12
        )

    # 2) Run full study inside isolated subprocess sandbox!
    done = run.run_trial(repo, store, "T-0001", isolation="subprocess")
    assert done.trial == "T-0001"
    report_md = store.get("derived/trials/T-0001/report.md").decode("utf-8")
    assert "准入候选池（E1_provisional_pool）" in report_md
    assert "非冻结 T-0006" in report_md
    assert "探索集全样本" in report_md
    assert "无逆向选择" in report_md
    res_doc = json.loads(store.get("derived/trials/T-0001/result.json"))
    assert res_doc.get("verdict") is None
    m = res_doc["metrics"]
    assert m["admission"]["admitted"] is True
    assert m["admission"]["evidence_level"] == "E1_provisional_pool"
    assert m["admission"]["forward_data_inspected"] is False
    proto_curve = m["capacity_curves"]["frozen_t0006_protocol_taker"]
    band_curve = m["capacity_curves"]["variant_band_1pct_protocol_taker"]
    emp_curve = m["capacity_curves"]["variant_band_1pct_empirical_spread_taker"]
    assert len(proto_curve["points"]) == 5
    # Exact frozen T-0006 (band=0) exposes <$10 micro-drift legs at small AUM, while $50M breaches
    # the 5% ADV cap; stateful 1% no-trade-band variant produces executable viable landmarks.
    assert proto_curve["points"][0]["below_min_notional_legs"] > 0
    assert proto_curve["points"][-1]["participation_breach_fraction"] > 0.0
    assert band_curve["min_viable_capital_usd"] is not None
    assert band_curve["optimal_capital_range_usd"] is not None
    assert band_curve["max_capacity_usd"] is not None
    assert band_curve["points"][-1]["participation_breach_fraction"] > 0.0
    assert emp_curve["min_viable_capital_usd"] is not None
    assert m["leg_diagnostics"]["band_total_turnover"] <= m["leg_diagnostics"]["raw_total_turnover"]

    # 3) Attempting to read past U1 exploration limit fails closed!
    with pytest.raises(ValueError, match="严禁读取 U1 探索集"):
        h0009_capacity_admission.run(pit_dir, dict(params, read_until="2024-02-10T00:00:00"))


def test_b1_stateful_no_trade_band_execution_exact_accounting() -> None:
    """Model B Round-23 B1-A: exact stateful drift accumulation, band=0 parity & engine match."""
    # Scenario 1 (Model B /tmp/r23/clean_drift.py): 1 contract long, target=5%, +8%/wk, 12 weeks.
    t0 = datetime(2022, 1, 1, 0, 1, tzinfo=UTC)
    times = [t0 + timedelta(days=7 * k) for k in range(13)]
    weights = pl.DataFrame(
        {
            "symbol": ["TESTUSDT"] * 12,
            "time": pl.Series(times[:12]).cast(pl.Datetime("us", "UTC")),
            "weight": [0.05] * 12,
        }
    )
    returns = pl.DataFrame(
        {
            "symbol": ["TESTUSDT"] * 12,
            "time": pl.Series(times[:12]).cast(pl.Datetime("us", "UTC")),
            "next_time": pl.Series(times[1:13]).cast(pl.Datetime("us", "UTC")),
            "ret": [0.08] * 12,
        }
    )
    carry = pl.DataFrame(
        schema={"symbol": pl.String, "time": pl.Datetime("us", "UTC"), "carry": pl.Float64}
    )
    liq = pl.DataFrame(
        schema={"symbol": pl.String, "day": pl.Datetime("us", "UTC"), "liquidity": pl.Float64}
    )
    vol_tbl = pl.DataFrame(
        schema={"symbol": pl.String, "day": pl.Datetime("us", "UTC"), "daily_vol": pl.Float64}
    )

    execs_band, actual_wts, diag_band = h0009_capacity_admission.simulate_band_executions(
        weights, returns, carry, liq, vol_tbl, min_volume=10_000_000.0, micro_drift_band=0.01
    )
    all_legs = [leg for ex in execs_band for leg in ex.legs]
    total_turnover = sum(leg.weight_delta for leg in all_legs)
    total_gross = sum(ex.gross_return for ex in execs_band)
    assert len(all_legs) == 4  # 1 entry + 3 rebalances back to 5%
    assert math.isclose(total_turnover, 0.08653454, abs_tol=1e-7)
    assert math.isclose(total_gross, 0.05171957, abs_tol=1e-7)
    assert diag_band["total_legs"] == 4.0
    assert math.isclose(
        diag_band["max_portfolio_gross_exposure_drift"],
        diag_band["max_abs_drift_from_target"],
        abs_tol=1e-6,
    )
    assert math.isclose(
        diag_band["max_portfolio_net_exposure_drift"],
        diag_band["max_abs_drift_from_target"],
        abs_tol=1e-6,
    )
    assert math.isclose(
        diag_band["max_portfolio_l1_exposure_drift"],
        diag_band["max_abs_drift_from_target"],
        abs_tol=1e-6,
    )

    # Check (3): realized-weight engine.portfolio_returns matches stateful variant to 1e-12.
    eng_actual = engine.portfolio_returns(actual_wts, returns, carry=carry, cost_rate=0.0)
    assert len(execs_band) == eng_actual.height
    for ex, row in zip(execs_band, eng_actual.iter_rows(named=True), strict=True):
        assert math.isclose(ex.gross_return, float(row["gross"]), abs_tol=1e-12)
        assert math.isclose(ex.funding_return, float(row["carry"]), abs_tol=1e-12)
        assert math.isclose(
            sum(leg.weight_delta for leg in ex.legs), float(row["turnover"]), abs_tol=1e-12
        )

    # Check (2): band=0.0 matches frozen T-0006 (`execs_raw` & engine) period-by-period to 1e-12.
    execs_zero, zero_wts, diag_zero = h0009_capacity_admission.simulate_band_executions(
        weights, returns, carry, liq, vol_tbl, min_volume=10_000_000.0, micro_drift_band=0.0
    )
    assert diag_zero["max_portfolio_gross_exposure_drift"] == 0.0
    assert diag_zero["max_portfolio_net_exposure_drift"] == 0.0
    assert diag_zero["max_portfolio_l1_exposure_drift"] == 0.0
    execs_raw, _, _ = h0009_capacity_admission.build_executions(
        weights, returns, carry, liq, vol_tbl, min_volume=10_000_000.0, micro_drift_band=0.01
    )
    eng_raw = engine.portfolio_returns(weights, returns, carry=carry, cost_rate=0.0)
    assert zero_wts.equals(weights)
    for ex_z, ex_r, row in zip(execs_zero, execs_raw, eng_raw.iter_rows(named=True), strict=True):
        assert math.isclose(ex_z.gross_return, ex_r.gross_return, abs_tol=1e-12)
        assert math.isclose(ex_z.gross_return, float(row["gross"]), abs_tol=1e-12)
        assert math.isclose(
            sum(leg.weight_delta for leg in ex_z.legs), float(row["turnover"]), abs_tol=1e-12
        )

    # Multi-contract check with entries, exits, sign flips, and funding carry.
    multi_w = pl.DataFrame(
        {
            "symbol": ["A", "B", "A", "B", "A", "C", "A", "C"],
            "time": pl.Series(
                [times[0], times[0], times[1], times[1], times[2], times[2], times[3], times[3]]
            ).cast(pl.Datetime("us", "UTC")),
            "weight": [0.25, -0.25, 0.25, -0.25, -0.25, 0.25, -0.25, 0.25],
        }
    )
    multi_r = pl.DataFrame(
        {
            "symbol": ["A", "B", "A", "B", "A", "C", "A", "C"],
            "time": pl.Series(
                [times[0], times[0], times[1], times[1], times[2], times[2], times[3], times[3]]
            ).cast(pl.Datetime("us", "UTC")),
            "next_time": pl.Series(
                [times[1], times[1], times[2], times[2], times[3], times[3], times[4], times[4]]
            ).cast(pl.Datetime("us", "UTC")),
            "ret": [0.02, -0.01, 0.015, -0.005, -0.03, 0.04, -0.01, 0.02],
        }
    )
    multi_c = pl.DataFrame(
        {
            "symbol": ["A", "B", "A", "B", "A", "C", "A", "C"],
            "time": pl.Series(
                [times[0], times[0], times[1], times[1], times[2], times[2], times[3], times[3]]
            ).cast(pl.Datetime("us", "UTC")),
            "carry": [0.002, -0.003, 0.002, -0.003, -0.004, 0.001, -0.004, 0.001],
        }
    )
    ex_m, w_m, diag_m = h0009_capacity_admission.simulate_band_executions(
        multi_w, multi_r, multi_c, liq, vol_tbl, min_volume=10_000_000.0, micro_drift_band=0.01
    )
    assert diag_m["max_portfolio_gross_exposure_drift"] >= 0.0
    assert diag_m["max_portfolio_net_exposure_drift"] > 0.0
    assert diag_m["max_portfolio_net_exposure_drift"] <= 2 * 0.01 + 1e-9
    assert diag_m["max_portfolio_l1_exposure_drift"] >= max(
        diag_m["max_portfolio_gross_exposure_drift"],
        diag_m["max_portfolio_net_exposure_drift"],
    )
    assert diag_m["max_portfolio_l1_exposure_drift"] <= 2 * 0.01 + 1e-9
    eng_m = engine.portfolio_returns(w_m, multi_r, carry=multi_c, cost_rate=0.0)
    # Period 2 flips A (+ -> -) and exits B -> enters C, so period 2 MUST execute all 3 legs!
    assert len(ex_m[2].legs) == 3
    for ex, row in zip(ex_m, eng_m.iter_rows(named=True), strict=True):
        assert math.isclose(ex.gross_return, float(row["gross"]), abs_tol=1e-12)
        assert math.isclose(ex.funding_return, float(row["carry"]), abs_tol=1e-12)
        assert math.isclose(
            sum(leg.weight_delta for leg in ex.legs), float(row["turnover"]), abs_tol=1e-12
        )


def test_task_b_u2_proxy_stress_end_to_end_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Task B (`u2_proxy_stress`): runs inside subprocess sandbox with calendar-identical RF."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    repo = _init_mini_repo(tmp_path)
    store = LocalStore(tmp_path / "lake_u2")
    _, exp_dates = _populate_u2_store(store, start_year=2010, end_year=2016)

    params = {
        "capital_grid_usd": [1000.0, 10000.0, 100000.0, 1000000.0],
        "end": "2015-12-31T23:59:59+00:00",
        "ewc_nu": 12,
        "ff_factors_dataset": "kenneth-french/ff-us-factors-daily",
        "ff_ind49_dataset": "kenneth-french/ff-us-49-industries-daily",
        "proxy_annual_expense_ratio": 0.001,
        "stressed_cost_multiplier": 2.0,
        "tax_rates": [0.0, 0.3],
        "u2_start": "2011-01-03",
        "unified_one_way_cost_rate": 0.0005,
        "ust_dataset": "us-treasury/ust-par-yield-curve",
    }
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-0011",
            "study": "u2_proxy_stress",
            "segment": "exploration",
            "tests": 3,
            "params": params,
            "note": "synthetic Task B U2 proxy test",
        },
    )
    _merge(repo, "register T-0001 u2_proxy_stress")

    done = run.run_trial(repo, store, "T-0001", isolation="subprocess")
    assert done.trial == "T-0001"
    report_md = store.get("derived/trials/T-0001/report.md").decode("utf-8")
    assert "【严格代理口径·非真实 ETF】" in report_md

    res_doc = json.loads(store.get("derived/trials/T-0001/result.json"))
    assert res_doc.get("verdict") is None
    m = res_doc["metrics"]
    assert m["proxy_only_not_real_etf"] is True
    assert m["segment"] == "exploration"
    # Verify 2016 confirmation data was NEVER touched!
    assert m["u2_proxy_date_range"][1] <= "2015-11-30"
    assert m["century_date_range"][1] <= "2015-11-30"

    # Model B Round-22 §3 verification: RF hash matches runner `calendar.compute_risk_free_returns`!
    u2_sub = [d for d in exp_dates if d >= date(2011, 1, 3)]
    ucard = tomllib.loads((repo / "registry/universes/U2.toml").read_text(encoding="utf-8"))
    rf_direct = calendar.compute_risk_free_returns(
        store,
        calendar.parse_universe_risk_free(ucard),
        calendar_id="nyse_trading_days",
        frequency="daily",
        segment_start=date(2011, 1, 3),
        return_dates=u2_sub,
    )
    expected_sha = model.hash_risk_free_series(u2_sub, rf_direct.returns)
    assert m["risk_free_sha256"] == expected_sha
    assert m["unified_base_rf_sha256"] == expected_sha
    assert m["unified_aug_rf_sha256"] == expected_sha
    assert m["industry_breadth_admission_proxy"]["risk_free_sha256"] == expected_sha
    assert m["rf_inputs_sha256"] == rf_direct.rf_inputs_sha256

    # Dual-tax x 3-idle-cash suites present and 30% tax strictly increases holding drag!
    core_suites = m["u2_capacity_suites"]["equity_bond_core_proxy"]
    assert set(core_suites) == {"tax_0pct", "tax_30pct"}
    for tax_key in ("tax_0pct", "tax_30pct"):
        assert set(core_suites[tax_key]["curves"]) == {"ibkr_cash", "tbill_etf", "tbill_direct"}
    ibkr_0 = core_suites["tax_0pct"]["curves"]["ibkr_cash"]["points"][1]
    ibkr_30 = core_suites["tax_30pct"]["curves"]["ibkr_cash"]["points"][1]
    assert ibkr_30["avg_annual_holding_drag"] > ibkr_0["avg_annual_holding_drag"]

    # Attempting to read past U2 exploration (2015-12-31) fails closed!
    with pytest.raises(ValueError, match="严禁读取 U2 探索段"):
        u2_proxy_stress.run(
            PointInTime(repo, store, universe="U2"),
            dict(params, end="2016-06-01T00:00:00+00:00"),
        )


def test_registered_t0008_and_t0009_match_frozen_protocol_and_t0006() -> None:
    """Verify actual ledger cards T-0008 and T-0009 align verbatim with protocol.toml & T-0006."""
    proto = tomllib.loads((ROOT / "config/protocol.toml").read_text(encoding="utf-8"))
    cards = {t.id: t for t in trials.parse((ROOT / trials.TRIALS).read_text(encoding="utf-8"))}
    t6 = cards["T-0006"]
    t8 = cards["T-0008"]
    t9 = cards["T-0009"]

    assert t8.hypothesis == "H-0009" and t8.segment == "exploration"
    assert t8.study == "h0009_capacity_admission"
    for key in (
        "bear_year",
        "end",
        "groups",
        "liquidity_days",
        "liquidity_min_days",
        "maker_fee",
        "min_names",
        "min_volume",
        "offset_minutes",
        "read_from",
        "read_until",
        "rebalance_hours",
        "spread_days",
        "spread_min_days",
        "start",
        "taker_fee",
    ):
        assert t8.params[key] == t6.params[key], f"T-0008 param {key} drifted from frozen T-0006"

    expected_allow = {k: [v[0], v[1]] for k, v in model.parse_precommitted_allowlist(proto).items()}
    assert t8.params["precommitted_allowlist"] == expected_allow
    assert t8.params["capital_grid_usd"] == proto["capacity"]["capital_grid_usd"]
    assert t8.params["taker_fee_bps"] == proto["costs"]["u1_binance_um"]["taker_fee_bps"]
    assert t8.params["half_spread_bps"] == proto["costs"]["u1_binance_um"]["half_spread_bps"]
    assert t8.params["impact_coeff"] == proto["costs"]["u1_binance_um"]["impact_coeff"]
    assert (
        t8.params["min_trade_notional_usd"]
        == proto["costs"]["u1_binance_um"]["min_trade_notional_usd"]
    )

    assert t9.hypothesis == "H-0011" and t9.segment == "exploration"
    assert t9.study == "u2_proxy_stress"
    assert t9.params["end"] <= "2015-12-31T23:59:59+00:00"
    assert t9.params["capital_grid_usd"] == proto["capacity"]["capital_grid_usd"]
    assert (
        t9.params["tax_rates"] == proto["costs"]["u2_ibkr_etf"]["dividend_withholding_tax_regimes"]
    )
    assert (
        t9.params["proxy_annual_expense_ratio"]
        == proto["costs"]["u2_ibkr_etf"]["proxy_annual_expense_ratio"]
    )


def test_fed_h15_pit_ipc_isolation_and_preflight_prevents_trial_burn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fed H.15 PIT/IPC enforces U2-only isolation and preflight blocks before started.json."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")

    assert ipc._DATASET_RE.fullmatch("fed-h15/h15-cmt-daily") is not None
    assert ipc._DATASET_RE.fullmatch("fed-h15/h15-cmt-daily@20261211") is not None
    assert ipc._DATASET_RE.fullmatch("fed-h15/../escape") is None

    repo = _init_mini_repo(tmp_path)
    store = LocalStore(tmp_path / "lake_h15_guard")
    _populate_u2_store(store, start_year=2013, end_year=2016)

    # Register a U2 exploration trial requiring fed-h15/h15-cmt-daily BEFORE it exists in store.
    params = {
        "capital_grid_usd": [1000.0, 10000.0],
        "end": "2015-12-31T23:59:59+00:00",
        "required_snapshot_datasets": [
            "fed-h15/h15-cmt-daily",
            "kenneth-french/ff-us-factors-daily",
        ],
        "tax_rates": [0.0, 0.3],
    }
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-0011",
            "study": "u2_stagflation_stress",
            "segment": "exploration",
            "params": params,
            "note": "preflight guard test",
        },
    )
    _merge(repo, "register T-0001 requiring fed-h15")

    assert snapshot_datasets_ready(store, ["fed-h15/h15-cmt-daily"]) == ["fed-h15/h15-cmt-daily"]
    with pytest.raises(run.TrialRefused, match="缺少快照数据集 fed-h15/h15-cmt-daily"):
        run.run_trial(repo, store, "T-0001", isolation="subprocess")
    # Critical: started.json MUST NOT exist so the trial card is NOT burned!
    assert not store.exists(run.started_key("T-0001"))

    # Partial snapshot missing .inputs.json / .sha256.json MUST still be treated as not ready.
    h15_df = pl.DataFrame(
        {
            "date": [date(2015, 12, 29), date(2016, 1, 4)],
            "series": ["10 Yr", "10 Yr"],
            "value": [0.0232, 0.0225],
            "knowable_time": pl.Series(
                [datetime(2015, 12, 31, 0, 0, tzinfo=UTC), datetime(2016, 1, 6, 0, 0, tzinfo=UTC)]
            ).cast(pl.Datetime("us", "UTC")),
        }
    )
    buf = io.BytesIO()
    h15_df.write_parquet(buf)
    store.put("datasets/fed-h15/h15-cmt-daily/v1/snapshot_20261211.r01.parquet", buf.getvalue())
    assert snapshot_datasets_ready(store, ["fed-h15/h15-cmt-daily"]) == ["fed-h15/h15-cmt-daily"]

    # Once committed triplet is written, snapshot_datasets_ready passes and PIT enforces U2-only.
    _put_part(
        store,
        "datasets/fed-h15/h15-cmt-daily/v1/snapshot_20261212.r01.parquet",
        h15_df,
        "raw/fed-h15/20261212.csv",
    )
    assert snapshot_datasets_ready(store, ["fed-h15/h15-cmt-daily"]) == []
    assert snapshot_datasets_ready(store, ["fed-h15/h15-cmt-daily@20261212"]) == []
    assert snapshot_datasets_ready(store, ["fed-h15/h15-cmt-daily@20261299"]) == [
        "fed-h15/h15-cmt-daily@20261299"
    ]

    pit_u2 = PointInTime(repo, store, universe="U2")
    end_exp = datetime(2015, 12, 31, 23, 59, 59, tzinfo=UTC)
    got = pit_u2.table("fed-h15/h15-cmt-daily", end=end_exp)
    assert got["date"].to_list() == [date(2015, 12, 29)]  # 2016 row strictly filtered out!

    pit_u1 = PointInTime(repo, store, universe="U1")
    with pytest.raises(AccessRefused, match="仅限研究宇宙 U2"):
        pit_u1.table("fed-h15/h15-cmt-daily", end=datetime(2023, 12, 31, tzinfo=UTC))
    with pytest.raises(AccessRefused):
        pit_u2.table("fed-h15/h15-cmt-daily", end=datetime(2016, 2, 1, tzinfo=UTC))


def _populate_1962_2016_stagflation_store(store: LocalStore) -> tuple[list[date], list[date]]:
    """Build synthetic 1962-2016 U2 tables with a secular 1962-1981 rising-rate bond bear market."""
    rng = random.Random(20261211)
    all_dates: list[date] = []
    cur = date(1962, 1, 2)
    while cur <= date(2016, 6, 30):
        if calendar.is_trading_day("nyse_trading_days", cur):
            all_dates.append(cur)
        cur += timedelta(days=1)

    ff_rows: list[tuple[date, str, float, datetime]] = []
    fed_rows: list[tuple[date, str, float, datetime]] = []
    ust_by_year: dict[int, list[tuple[date, str, float, datetime]]] = {}

    y10 = 0.040
    y3m = 0.030
    for idx, d in enumerate(all_dates):
        # Secular rising rates 1962-1981 (4% -> 14%), secular falling rates 1982-2015 (14% -> 2%).
        if d <= date(1981, 9, 30):
            y10 = max(0.03, min(0.155, y10 + 0.000022 + rng.gauss(0.0, 0.00035)))
            y3m = max(0.02, min(0.160, y3m + 0.000024 + rng.gauss(0.0, 0.00020)))
        else:
            y10 = max(0.015, min(0.155, y10 - 0.000015 + rng.gauss(0.0, 0.00035)))
            y3m = max(0.001, min(0.150, y3m - 0.000018 + rng.gauss(0.0, 0.00015)))

        # Equity: 1973-1974 crash, choppy 1979-1982, 1982-1999 bull, 2000-2002 / 2008 dips.
        if date(1973, 1, 1) <= d <= date(1974, 12, 31):
            eq_drift = -0.0011
        elif date(1979, 1, 1) <= d <= date(1982, 8, 31):
            eq_drift = -0.0002 if (idx % 120) < 60 else 0.0003
        else:
            eq_drift = 0.00045 if (idx % 400) < 300 else -0.00045
        mkt_rf = eq_drift + rng.gauss(0.0, 0.009)
        rf_d = max(0.0, y3m) / 252.0

        # Kenneth French knowable_time: end of following month.
        ny, nm = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
        next_next = date(ny + (1 if nm == 12 else 0), 1 if nm == 12 else nm + 1, 1)
        last_dom = next_next - timedelta(days=1)
        kt_ff = datetime(last_dom.year, last_dom.month, last_dom.day, 23, 59, 59, tzinfo=UTC)
        ff_rows.append((d, "Mkt-RF", mkt_rf, kt_ff))
        ff_rows.append((d, "RF", rf_d, kt_ff))

        # Fed H.15 conservative T+1 business day -> next UTC midnight.
        pub_d = d + timedelta(days=3 if d.weekday() == 4 else 1)
        kt_fed = datetime(pub_d.year, pub_d.month, pub_d.day, tzinfo=UTC) + timedelta(days=1)
        fed_rows.append((d, "10 Yr", y10, kt_fed))
        if d >= date(1981, 9, 1):
            fed_rows.append((d, "3 Mo", y3m, kt_fed))

        # US Treasury 1990+ (matches Fed H.15 10 Yr within <= 1 bp).
        if d.year >= 1990:
            kt_ust = datetime(d.year, d.month, d.day, tzinfo=UTC) + timedelta(days=1)
            ust_by_year.setdefault(d.year, []).append((d, "3 Mo", y3m, kt_ust))
            ust_by_year[d.year].append((d, "10 Yr", y10 + 0.00005, kt_ust))

    ff_df = pl.DataFrame(
        {
            "date": [r[0] for r in ff_rows],
            "series": [r[1] for r in ff_rows],
            "value": [r[2] for r in ff_rows],
            "knowable_time": pl.Series([r[3] for r in ff_rows]).cast(pl.Datetime("us", "UTC")),
        }
    )
    fed_df = pl.DataFrame(
        {
            "date": [r[0] for r in fed_rows],
            "series": [r[1] for r in fed_rows],
            "value": [r[2] for r in fed_rows],
            "knowable_time": pl.Series([r[3] for r in fed_rows]).cast(pl.Datetime("us", "UTC")),
        }
    )
    _put_part(
        store,
        "datasets/kenneth-french/ff-us-factors-daily/v1/snapshot_20261211.r01.parquet",
        ff_df,
        "raw/kenneth-french/20261211.zip",
    )
    _put_part(
        store,
        "datasets/fed-h15/h15-cmt-daily/v1/snapshot_20261211.r01.parquet",
        fed_df,
        "raw/fed-h15/20261211.csv",
    )
    for yr, rows in ust_by_year.items():
        df_y = pl.DataFrame(
            {
                "date": [r[0] for r in rows],
                "series": [r[1] for r in rows],
                "value": [r[2] for r in rows],
                "knowable_time": pl.Series([r[3] for r in rows]).cast(pl.Datetime("us", "UTC")),
            }
        )
        _put_part(
            store,
            f"datasets/us-treasury/ust-par-yield-curve/v1/{yr}.r01.parquet",
            df_y,
            f"raw/us-treasury/{yr}.csv",
        )
    exp_dates_93 = [d for d in all_dates if date(1993, 1, 29) <= d <= date(2015, 11, 30)]
    return all_dates, exp_dates_93


def test_t0010_u2_stagflation_stress_end_to_end_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T-0010 (`u2_stagflation_stress`): 54-yr subprocess run, overlap, 8 regimes & tax stress."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    repo = _init_mini_repo(tmp_path)
    store = LocalStore(tmp_path / "lake_u2_1962")
    _, exp_dates_93 = _populate_1962_2016_stagflation_store(store)

    params = {
        "base_dividend_yield_annual": 0.025,
        "capital_grid_usd": [1000.0, 10000.0, 100000.0, 1000000.0],
        "end": "2015-12-31T23:59:59+00:00",
        "ewc_nu": 12,
        "fed_h15_dataset": "fed-h15/h15-cmt-daily",
        "ff_factors_dataset": "kenneth-french/ff-us-factors-daily",
        "proxy_annual_expense_ratio": 0.001,
        "required_snapshot_datasets": [
            "fed-h15/h15-cmt-daily",
            "kenneth-french/ff-us-factors-daily",
        ],
        "stagflation_dividend_yield_annual": 0.06,
        "start_date": "1962-01-02",
        "stressed_cost_multiplier": 2.0,
        "tax_rates": [0.0, 0.3],
        "u2_1993_start": "1993-01-29",
        "unified_one_way_cost_rate": 0.0005,
        "ust_dataset": "us-treasury/ust-par-yield-curve",
    }
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-0011",
            "study": "u2_stagflation_stress",
            "segment": "exploration",
            "tests": 1,
            "params": params,
            "note": "synthetic T-0010 1962-2015 stagflation stress test",
        },
    )
    _merge(repo, "register T-0001 u2_stagflation_stress")

    done = run.run_trial(repo, store, "T-0001", isolation="subprocess")
    assert done.trial == "T-0001"
    report_md = store.get("derived/trials/T-0001/report.md").decode("utf-8")
    assert "【严格代理口径·非真实 ETF】" in report_md
    assert "1962–1981 利率单边上行期" in report_md
    assert "1968–1982 滞胀期" in report_md

    res_doc = json.loads(store.get("derived/trials/T-0001/result.json"))
    assert res_doc.get("verdict") is None
    m = res_doc["metrics"]
    assert m["proxy_only_not_real_etf"] is True
    assert m["segment"] == "exploration"
    assert m["full_date_range"][0] == "1962-01-02"
    # Strictly inside U2 exploration (zero 2016 peek).
    assert m["full_date_range"][1] <= "2015-11-30"

    # 1990-2015 Fed H.15 vs US Treasury 10 Yr overlap audit (~0.5 bps planted diff).
    ov = m["fed_h15_vs_ust_10y_overlap"]
    assert ov["overlap_days"] > 6000
    assert ov["median_abs_diff_bps"] == pytest.approx(0.5, abs=0.05)
    assert ov["correlation"] > 0.9999

    # All 8 macro regimes populated with unified, standalone sleeves, benchmarks, and weights.
    expected_regimes = {label for label, _, _ in u2_stagflation_stress.REGIME_WINDOWS}
    assert set(m["regime_matrix"]) == expected_regimes
    for label in expected_regimes:
        reg = m["regime_matrix"][label]
        assert set(reg) == {
            "tsmom_stock_bond_unified",
            "tsmom_equity_sleeve",
            "tsmom_10y_bond_sleeve",
            "buy_and_hold_60_40",
            "buy_and_hold_equity",
            "buy_and_hold_10y_bond",
            "tsmom_sleeve_weights",
        }
        assert reg["tsmom_stock_bond_unified"]["periods"] >= 200
        assert reg["tsmom_stock_bond_unified"]["max_drawdown"] is not None
        assert reg["tsmom_10y_bond_sleeve"]["max_drawdown"] is not None

    # Both RF cross-checks populated and 1993-2015 matches runner calendar bit-for-bit!
    assert m["rf_crosscheck_1982_2015"]["periods"] > 8000
    rf93 = m["rf_crosscheck_1993_2015_official_cmt"]
    ucard = tomllib.loads((repo / "registry/universes/U2.toml").read_text(encoding="utf-8"))
    rf_direct = calendar.compute_risk_free_returns(
        store,
        calendar.parse_universe_risk_free(ucard),
        calendar_id="nyse_trading_days",
        frequency="daily",
        segment_start=date(1993, 1, 29),
        return_dates=exp_dates_93,
    )
    assert rf93["risk_free_sha256"] == model.hash_risk_free_series(exp_dates_93, rf_direct.returns)
    assert rf93["rf_inputs_sha256"] == rf_direct.rf_inputs_sha256

    # Dual-tax base (2.5%) vs stagflation high-yield (6.0%): higher yield -> higher 30% drag.
    base_30 = m["capacity_suites_1962_2015"]["base_yield_2_5pct"]["tax_30pct"]["curves"][
        "ibkr_cash"
    ]["points"][1]
    hi_30 = m["capacity_suites_1962_2015"]["high_yield_stress_6_0pct"]["tax_30pct"]["curves"][
        "ibkr_cash"
    ]["points"][1]
    assert hi_30["avg_annual_holding_drag"] > base_30["avg_annual_holding_drag"]

    # Attempting to read past U2 exploration (2015-12-31) fails closed!
    with pytest.raises(ValueError, match="严禁读取 U2 探索段"):
        u2_stagflation_stress.run(
            PointInTime(repo, store, universe="U2"),
            dict(params, end="2016-06-01T00:00:00+00:00"),
        )


def test_registered_t0010_matches_frozen_protocol_and_preflight_guard() -> None:
    """Verify real ledger card T-0010 aligns with config/protocol.toml and protects against burn."""
    proto = tomllib.loads((ROOT / "config/protocol.toml").read_text(encoding="utf-8"))
    cards = {t.id: t for t in trials.parse((ROOT / trials.TRIALS).read_text(encoding="utf-8"))}
    t10 = cards["T-0010"]
    assert t10.hypothesis == "H-0011"
    assert t10.segment == "exploration"
    assert t10.study == "u2_stagflation_stress"
    assert t10.params["end"] <= "2015-12-31T23:59:59+00:00"
    assert t10.params["capital_grid_usd"] == proto["capacity"]["capital_grid_usd"]
    assert (
        t10.params["tax_rates"] == proto["costs"]["u2_ibkr_etf"]["dividend_withholding_tax_regimes"]
    )
    assert (
        t10.params["proxy_annual_expense_ratio"]
        == proto["costs"]["u2_ibkr_etf"]["proxy_annual_expense_ratio"]
    )
    assert "fed-h15/h15-cmt-daily" in t10.params["required_snapshot_datasets"]
    assert "kenneth-french/ff-us-factors-daily" in t10.params["required_snapshot_datasets"]
