"""End-to-end & adversarial tests for Gate E (E1-E5 + out-of-process replay, Decision 0043)."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import polars as pl
import pytest

from sqp import cli, config, ledger
from sqp.data.build import checksum_key
from sqp.data.pit import IntegrityError
from sqp.research import calendar, replay, run, trials
from sqp.research import verdict as verdict_mod
from sqp.storage import LocalStore

ROOT = Path(__file__).resolve().parents[1]


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


def _merge(root: Path, msg: str = "merge") -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", msg, "--allow-empty")
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    return _git(root, "rev-parse", "HEAD")


def _write_treasury_rf_store(
    store: LocalStore,
    *,
    start_year: int,
    end_year: int,
    annual_rate: float = 0.04,
) -> None:
    """Populate checksum-verified `datasets/us-treasury/ust-par-yield-curve/v1/` Parquet parts."""
    for year in range(start_year, end_year + 1):
        dates: list[date] = []
        series: list[str] = []
        values: list[float] = []
        knowables: list[datetime] = []
        cur = date(year, 1, 1)
        end = date(year, 12, 31)
        while cur <= end:
            if cur.weekday() < 5:
                dates.append(cur)
                series.append("3 Mo")
                values.append(annual_rate)
                knowables.append(
                    datetime(cur.year, cur.month, cur.day, tzinfo=UTC) + timedelta(days=1)
                )
            cur += timedelta(days=1)
        df = pl.DataFrame(
            {
                "date": dates,
                "series": series,
                "value": values,
                "knowable_time": pl.Series(knowables).cast(pl.Datetime("us", "UTC")),
            }
        )
        buf = io.BytesIO()
        df.write_parquet(buf)
        raw = buf.getvalue()
        pq_key = f"datasets/us-treasury/ust-par-yield-curve/v1/{year}.r01.parquet"
        store.put(pq_key, raw)
        store.put(
            checksum_key(pq_key),
            ledger.canonical(
                {"key": pq_key, "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
            ),
        )
        store.put(
            pq_key.removesuffix(".parquet") + ".inputs.json",
            ledger.canonical({"part": pq_key, "inputs": [f"raw/us-treasury/{year}.csv"]}),
        )


_GATE_E_STUDY_CODE = """
from __future__ import annotations

import math
import random
from datetime import date, timedelta

from sqp.research.studies import SECTIONS, Outcome


def _daily_dates(
    start_iso: str, end_iso: str, nyse_holidays: list[str], weekdays_only: bool
) -> list[str]:
    hols = set(nyse_holidays)
    out = []
    cur = date.fromisoformat(start_iso)
    end = date.fromisoformat(end_iso)
    while cur <= end:
        if (not weekdays_only) or (cur.weekday() < 5 and cur.isoformat() not in hols):
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def run(pit, params):
    full = {s: "Gate E test section" for s in SECTIONS}
    mode = params["mode"]
    dates = params["dates"]
    n = len(dates)
    rng = random.Random(params["seed"])
    drift = float(params["drift"])
    vol = float(params["vol"])
    rets = [drift + vol * rng.gauss(0.0, 1.0) for _ in range(n)]

    if mode == "self_reported_verdict":
        return Outcome(metrics={"n": n}, sections=full, verdict="通过")

    if mode == "missing_adjudication":
        return Outcome(metrics={"n": n}, sections=full, verdict=None, adjudication=None)

    if mode == "sf_ok":
        if "probe_end_iso" in params and pit is not None:
            from datetime import datetime as _dt

            pit.table(
                "us-treasury/ust-par-yield-curve",
                start=_dt.fromisoformat(params.get("probe_start_iso", "2025-01-01T00:00:00+00:00")),
                end=_dt.fromisoformat(params["probe_end_iso"]),
            )
        adj = {
            "return_basis": "self_financing_long_short",
            "evaluation_frequency": params.get("freq", "daily"),
            "return_dates": dates,
            "returns": rets,
            "stressed_cost_returns": [r - 0.0001 for r in rets],
            "stressed_cost_multiplier": params.get("cost_mult", 2.0),
            "param_perturbation_sign_preserved": True,
            "net_exposures": [params.get("net_exp", 0.002)] * n,
        }
        if "pbo" in params:
            adj["pbo"] = params["pbo"]
        return Outcome(metrics={"n": n}, sections=full, verdict=None, adjudication=adj)

    if mode == "excess_ok":
        adj = {
            "return_basis": "excess_over_risk_free",
            "evaluation_frequency": params.get("freq", "daily"),
            "return_dates": dates,
            "total_returns": rets,
            "stressed_cost_total_returns": [r - 0.0001 for r in rets],
            "stressed_cost_multiplier": 2.0,
            "param_perturbation_sign_preserved": True,
        }
        if "risk_free_sha256" in params:
            adj["risk_free_sha256"] = params["risk_free_sha256"]
        if "pbo" in params:
            adj["pbo"] = params["pbo"]
        return Outcome(metrics={"n": n}, sections=full, verdict=None, adjudication=adj)

    if mode == "excess_presubtracted_cheat":
        adj = {
            "return_basis": "excess_over_risk_free",
            "evaluation_frequency": "daily",
            "return_dates": dates,
            "returns": rets,
            "stressed_cost_returns": rets,
            "stressed_cost_multiplier": 2.0,
            "param_perturbation_sign_preserved": True,
        }
        return Outcome(metrics={"n": n}, sections=full, verdict=None, adjudication=adj)

    raise ValueError(f"unknown mode {mode}")
"""


def _build_full_git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    """Create a self-contained git repo (src/, config/, registry/) for E4/E5 replay tests."""
    repo = tmp_path / "fullrepo"
    repo.mkdir()
    shutil.copytree(ROOT / "src", repo / "src")
    shutil.copytree(ROOT / "config", repo / "config")
    for sub in (
        "registry/universes",
        "registry/hypotheses",
        "registry/inherited",
        "registry/ledger",
    ):
        (repo / sub).mkdir(parents=True)
    shutil.copy(ROOT / "registry/universes/U1.toml", repo / "registry/universes/U1.toml")
    shutil.copy(ROOT / "registry/universes/U2.toml", repo / "registry/universes/U2.toml")
    (repo / "registry/inherited/trials.json").write_text(
        json.dumps(
            {
                "summary": {"counted_by_domain": {"tradfi": 0, "crypto": 0}, "families": {}},
                "records": [],
            }
        ),
        encoding="utf-8",
    )
    for hid in ("H-9001", "H-9002", "H-9003", "H-9004"):
        (repo / f"registry/hypotheses/{hid}.toml").write_text(
            f'id = "{hid}"\n'
            f'title = "Gate E test {hid}"\n'
            f'family = "tradfi.gate-e-test"\n'
            f'universe = "U2"\n'
            f'status = "registered"\n'
            f"created = 2026-12-01\n"
            f'mechanism = "test"\n'
            f'predictions = ["p"]\n'
            f'falsification = "f"\n'
            f"[registration]\n"
            f"registered_at = 2026-12-01\n"
            f'segments = ["confirmation"]\n'
            f"min_effect_sharpe = 1.0\n"
            f'test_plan = "plan"\n'
            f'literature_exposure = "none"\n'
            f"[thresholds]\n"
            f"t_stat = 3.0\n"
            f"deflated_sharpe = 0.95\n"
            f"pbo = 0.10\n"
            f"cost_multiplier = 2.0\n",
            encoding="utf-8",
        )
    for name in ("approvals.jsonl", "refusals.jsonl", "trials.jsonl"):
        (repo / "registry/ledger" / name).write_text("", encoding="utf-8")

    # Add study module directly inside repo AND into an importable test package.
    (repo / "src/sqp/research/studies/gate_e_study.py").write_text(
        _GATE_E_STUDY_CODE, encoding="utf-8"
    )
    pkg_dir = tmp_path / "extpkg" / "gateepkg"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "gate_e_study.py").write_text(_GATE_E_STUDY_CODE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path / "extpkg"))

    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "test")
    _git(repo, "config", "commit.gpgsign", "false")
    _merge(repo, "initial full repo")

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setattr(verdict_mod, "_REPO_ROOT", repo)
    monkeypatch.setattr(verdict_mod, "_DEFAULT_PROTOCOL_FILE", repo / config.PROTOCOL_PATH)
    return repo, "gateepkg"


# --- E1: Frozen trading calendars ---------------------------------------------


def test_e1_frozen_calendars_exact_counts_and_holidays() -> None:
    u2_conf = calendar.expected_segment_dates(
        "nyse_trading_days", date(2016, 1, 1), date(2023, 12, 31), "daily"
    )
    assert len(u2_conf) == 2012
    assert u2_conf[0] == date(2016, 1, 4)
    assert u2_conf[-1] == date(2023, 12, 29)
    # Key historical NYSE closures MUST be absent; Dec 31 preceding Sat Jan 1 MUST be present.
    assert date(2018, 12, 5) not in u2_conf  # Bush mourning day
    assert date(2022, 6, 20) not in u2_conf  # Juneteenth observed (started 2022)
    assert date(2021, 6, 18) in u2_conf  # Juneteenth NOT yet a NYSE holiday in 2021
    assert date(2021, 12, 31) in u2_conf  # 2022-01-01 Saturday NOT observed on Friday Dec 31

    u2_vault = calendar.expected_segment_dates(
        "nyse_trading_days", date(2024, 1, 1), date(2026, 11, 30), "daily"
    )
    assert date(2025, 1, 9) not in u2_vault  # Carter mourning day

    # Historical extraordinary closures in U2 exploration (1993-2015).
    u2_exp = calendar.expected_segment_dates(
        "nyse_trading_days", date(1993, 1, 29), date(2015, 12, 31), "daily"
    )
    for closed in (
        date(1994, 4, 27),
        date(2001, 9, 11),
        date(2001, 9, 14),
        date(2004, 6, 11),
        date(2007, 1, 2),
        date(2012, 10, 29),
        date(2012, 10, 30),
    ):
        assert closed not in u2_exp
    assert date(1997, 1, 20) in u2_exp  # MLK Day began on NYSE in 1998
    assert date(1998, 1, 19) not in u2_exp

    # U1 crypto UTC daily confirmation (2024-02-01..2025-10-31, includes 2024-02-29 leap day).
    u1_conf = calendar.expected_segment_dates(
        "crypto_utc_daily", date(2024, 2, 1), date(2025, 10, 31), "daily"
    )
    assert len(u1_conf) == 639
    assert date(2024, 2, 29) in u1_conf

    # Weekly & monthly period ends and frequency validation.
    u2_monthly = calendar.expected_segment_dates(
        "nyse_trading_days", date(2016, 1, 1), date(2023, 12, 31), "monthly"
    )
    assert len(u2_monthly) == 96
    assert u2_monthly[0] == date(2016, 1, 29)
    assert u2_monthly[-1] == date(2023, 12, 29)

    assert calendar.infer_frequency("nyse_trading_days", 252.0) == "daily"
    assert calendar.infer_frequency("crypto_utc_daily", 365.0) == "daily"
    assert calendar.infer_frequency("nyse_trading_days", 52.0) == "weekly"
    assert calendar.infer_frequency("nyse_trading_days", 12.0) == "monthly"
    with pytest.raises(ValueError, match="标准频率"):
        calendar.infer_frequency("nyse_trading_days", 365.0)


# --- E3: Checksum-verified RF loader & excess return calculation --------------


def test_e3_risk_free_loader_pit_accrual_and_checksum_integrity(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "rf_store")
    _write_treasury_rf_store(store, start_year=2015, end_year=2023, annual_rate=0.05)

    u2_dates = list(
        calendar.expected_segment_dates("nyse_trading_days", date(2016, 1, 1), date(2023, 12, 31))
    )
    rf_cfg = calendar.RiskFreeConfig(
        series_id="us_treasury_3m_cmt",
        dataset="datasets/us-treasury/ust-par-yield-curve/v1",
        column="3 Mo",
        day_count=365.0,
        max_staleness_days=10,
    )
    res = calendar.compute_risk_free_returns(
        store,
        rf_cfg,
        calendar_id="nyse_trading_days",
        frequency="daily",
        segment_start=date(2016, 1, 1),
        return_dates=u2_dates,
    )
    assert len(res.returns) == 2012
    assert len(res.rf_inputs_sha256) == 64
    # First day 2016-01-04 accrues 4 days from prior trading day 2015-12-31!
    assert res.returns[0] == pytest.approx(0.05 * (4.0 / 365.0), rel=1e-12)
    # Second day 2016-01-05 accrues 1 day from 2016-01-04!
    assert res.returns[1] == pytest.approx(0.05 * (1.0 / 365.0), rel=1e-12)
    # Sum of accruals over exact 8 years (2015-12-31 to 2023-12-29 = 2920 days) == 0.05 * 2920/365.
    assert sum(res.returns) == pytest.approx(
        0.05 * ((date(2023, 12, 29) - date(2015, 12, 31)).days / 365.0), rel=1e-12
    )

    # Tampering a Parquet file without updating checksum MUST fail closed with IntegrityError!
    pq_file = store.root / "datasets/us-treasury/ust-par-yield-curve/v1/2018.r01.parquet"
    pq_file.write_bytes(pq_file.read_bytes() + b"corrupt")
    with pytest.raises(IntegrityError, match="校验失败"):
        calendar.compute_risk_free_returns(
            store,
            rf_cfg,
            calendar_id="nyse_trading_days",
            frequency="daily",
            segment_start=date(2016, 1, 1),
            return_dates=u2_dates,
        )


# --- E2 + E3 + E4 + E5: Full runner -> store -> out-of-process commit replay --


def test_e2_e3_e4_e5_runner_adjudication_and_out_of_process_commit_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Full end-to-end Gate E test:
    1. T-0001 (self_financing_long_short) passes through `run.run_trial`;
    2. T-0002 (excess_over_risk_free, T-bill-like 4.5% total return vs 5.0% Treasury RF) is
       adjudicated with T-0001 as store-verified peer and FAILS ("不通过") once RF is subtracted;
    3. Out-of-process `replay_trial` AND CLI `sqp trial replay` verify BOTH T-0001 and T-0002
       bit-for-bit at their exact recorded `code_commit`, even after working-tree edits;
    4. Tampering verdict.json (+ forged completed hash), returns.json, peer returns.json, or RF
       Parquet are ALL caught loud by out-of-process replay!
    """
    repo, pkg = _build_full_git_repo(tmp_path, monkeypatch)
    store = LocalStore(tmp_path / "lake")
    _write_treasury_rf_store(store, start_year=2015, end_year=2023, annual_rate=0.05)

    from sqp.research import model

    u2_dates = calendar.expected_segment_dates(
        "nyse_trading_days", date(2016, 1, 1), date(2023, 12, 31)
    )
    u2_dates_iso = [d.isoformat() for d in u2_dates]
    rf_expected = calendar.compute_risk_free_returns(
        store,
        calendar.RiskFreeConfig(
            series_id="us_treasury_3m_cmt",
            dataset="datasets/us-treasury/ust-par-yield-curve/v1",
            column="3 Mo",
            day_count=365.0,
            max_staleness_days=10,
        ),
        calendar_id="nyse_trading_days",
        frequency="daily",
        segment_start=date(2016, 1, 1),
        return_dates=u2_dates,
    )
    expected_rf_sha = model.hash_risk_free_series(u2_dates, rf_expected.returns)

    # Register BOTH T-0001 and T-0002 in the SAME commit (tests same-commit timestamp guard!).
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-9001",
            "study": "gate_e_study",
            "segment": "confirmation",
            "params": {
                "mode": "sf_ok",
                "dates": u2_dates_iso,
                "seed": 11,
                "drift": 0.0018,  # strong positive signal (~2.8 annualized Sharpe)
                "vol": 0.01,
                "net_exp": 0.004,
                "pbo": 0.02,
            },
            "note": "T-0001 self-financing passing candidate",
        },
    )
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-9002",
            "study": "gate_e_study",
            "segment": "confirmation",
            "params": {
                "mode": "excess_ok",
                "dates": u2_dates_iso,
                "seed": 22,
                # T-bill-like 4.5% annualized total return (~0.000178/day) with tiny vol ->
                # raw t would be huge, but runner subtracts 5.0% Treasury RF -> NEGATIVE excess!
                "drift": 0.045 / 252.0,
                "vol": 0.0002,
                "pbo": 0.02,
                "risk_free_sha256": expected_rf_sha,
            },
            "note": "T-0002 T-bill-like total return defeated by E3 runner RF subtraction",
        },
    )
    commit1 = _merge(repo, "register T-0001 and T-0002")

    # 1) Run T-0001 (at this moment T-0002 has not run yet -> missing=1).
    done1 = run.run_trial(repo, store, "T-0001", package=pkg, isolation="subprocess")
    assert "判定：通过" in done1.lines
    comp1 = json.loads(store.get(run.completed_key("T-0001")))
    assert comp1["verdict"] == "通过"
    assert comp1["code_commit"] == commit1
    assert comp1["peer_trials_included"] == []
    assert len(comp1["verdict_sha256"]) == 64

    # 2) Run T-0002 (automatically loads T-0001 from store, verifies SHA-256, subtracts 5% RF!).
    done2 = run.run_trial(repo, store, "T-0002", package=pkg, isolation="subprocess")
    assert "判定：不通过" in done2.lines
    comp2 = json.loads(store.get(run.completed_key("T-0002")))
    assert comp2["verdict"] == "不通过"
    assert comp2["peer_trials_included"] == ["T-0001"]
    assert comp2["peer_returns_sha256"] == [comp1["returns_sha256"]]
    assert len(comp2["rf_inputs_sha256"]) == 64
    rdoc2 = json.loads(store.get(verdict_mod.returns_key("T-0002")))
    assert rdoc2["study_risk_free_sha256"] == expected_rf_sha
    vdoc2 = json.loads(store.get(verdict_mod.verdict_key("T-0002")))
    assert vdoc2["t_stat_hac"] < 0.0  # 4.5% total - 5.0% RF < 0!
    assert "t_stat_hac" in vdoc2["failed_gates"]

    # 3) Mutate working-tree `config/protocol.toml` (uncommitted!) to prove replay strictly uses
    #    `git archive <code_commit>` and NEVER reads the working tree!
    proto_path = repo / config.PROTOCOL_PATH
    orig_proto = proto_path.read_text(encoding="utf-8")
    proto_path.write_text(orig_proto.replace("t_stat = 3.0", "t_stat = 9.9"), encoding="utf-8")

    # Out-of-process replay of BOTH T-0001 (even though T-0002 finished after it!) AND T-0002!
    r1 = replay.replay_trial(repo, store, "T-0001")
    assert r1.verdict == "通过"
    assert r1.verdict_sha256 == comp1["verdict_sha256"]
    assert r1.adjudication_inputs_sha256 == comp1["adjudication_inputs_sha256"]

    r2 = replay.replay_trial(repo, store, "T-0002")
    assert r2.verdict == "不通过"
    assert r2.verdict_sha256 == comp2["verdict_sha256"]
    assert r2.adjudication_inputs_sha256 == comp2["adjudication_inputs_sha256"]

    # CLI `sqp trial replay T-0002` exits 0 and prints fingerprints without any raw metrics!
    rc = cli.main(["trial", "replay", "T-0002", "--repo", str(repo), "--local", str(store.root)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "进程外重放一致：T-0002" in out
    assert comp2["verdict_sha256"] in out

    # Restore clean working tree.
    proto_path.write_text(orig_proto, encoding="utf-8")

    # 4) Adversarial out-of-process replay tamper matrix!
    # (a) Simulate in-memory threshold hack during original run (Model B Round-14 §4.2):
    #     forged verdict.json says "通过" AND completed.json verdict_sha256 matches the forgery!
    v2_path = store.root / verdict_mod.verdict_key("T-0002")
    c2_path = store.root / run.completed_key("T-0002")
    orig_v2 = v2_path.read_bytes()
    orig_c2 = c2_path.read_bytes()
    forged_vdoc = dict(vdoc2, passed=True, verdict="通过", failed_gates=[], reasons=[])
    forged_vbytes = ledger.canonical(forged_vdoc)
    v2_path.write_bytes(forged_vbytes)
    forged_comp2 = dict(
        comp2,
        verdict="通过",
        verdict_sha256=hashlib.sha256(forged_vbytes).hexdigest(),
    )
    c2_path.write_bytes(ledger.canonical(forged_comp2))
    with pytest.raises(replay.ReplayMismatchError, match="逐字节不一致"):
        replay.replay_trial(repo, store, "T-0002")
    v2_path.write_bytes(orig_v2)
    c2_path.write_bytes(orig_c2)

    # (b) Tamper 1 float in T-0002 returns.json -> caught!
    r2_path = store.root / verdict_mod.returns_key("T-0002")
    orig_r2 = r2_path.read_bytes()
    tampered_r2 = json.loads(orig_r2)
    tampered_r2["returns"][0] += 0.001
    r2_path.write_bytes(ledger.canonical(tampered_r2))
    with pytest.raises(replay.ReplayMismatchError, match="收益哈希"):
        replay.replay_trial(repo, store, "T-0002")
    r2_path.write_bytes(orig_r2)

    # (b2) R5: deleting or altering study_risk_free_sha256 in returns.json -> caught on replay!
    tampered_r2_no_rfsha = json.loads(orig_r2)
    tampered_r2_no_rfsha.pop("study_risk_free_sha256")
    r2_path.write_bytes(ledger.canonical(tampered_r2_no_rfsha))
    with pytest.raises(replay.ReplayMismatchError, match="study_risk_free_sha256"):
        replay.replay_trial(repo, store, "T-0002")
    tampered_r2_bad_rfsha = json.loads(orig_r2)
    tampered_r2_bad_rfsha["study_risk_free_sha256"] = "0" * 64
    r2_path.write_bytes(ledger.canonical(tampered_r2_bad_rfsha))
    with pytest.raises(replay.ReplayMismatchError, match="study_risk_free_sha256"):
        replay.replay_trial(repo, store, "T-0002")
    r2_path.write_bytes(orig_r2)

    # (c) Tamper 1 float in peer T-0001 returns.json -> caught when replaying T-0002!
    r1_path = store.root / verdict_mod.returns_key("T-0001")
    orig_r1 = r1_path.read_bytes()
    tampered_r1 = json.loads(orig_r1)
    tampered_r1["returns"][0] += 0.001
    r1_path.write_bytes(ledger.canonical(tampered_r1))
    with pytest.raises(replay.ReplayMismatchError, match="T-0001"):
        replay.replay_trial(repo, store, "T-0002")
    r1_path.write_bytes(orig_r1)

    # (d) Swap Treasury RF Parquet (even with re-signed checksum!) -> caught via part_hashes
    #     AND even if returns.json rf_part_hashes is forged too, caught via rf_inputs_sha256!
    rf_key_18 = "datasets/us-treasury/ust-par-yield-curve/v1/2018.r01.parquet"
    rf_pq = store.root / rf_key_18
    rf_chk = store.root / checksum_key(rf_key_18)
    orig_rf_pq = rf_pq.read_bytes()
    orig_rf_chk = rf_chk.read_bytes()
    df_2018 = pl.read_parquet(io.BytesIO(orig_rf_pq)).with_columns(pl.lit(0.0).alias("value"))
    buf = io.BytesIO()
    df_2018.write_parquet(buf)
    fake_pq = buf.getvalue()
    fake_sha = hashlib.sha256(fake_pq).hexdigest()
    rf_pq.write_bytes(fake_pq)
    rf_chk.write_bytes(
        ledger.canonical({"key": rf_key_18, "sha256": fake_sha, "bytes": len(fake_pq)})
    )
    with pytest.raises(replay.ReplayMismatchError, match="分块哈希映射"):
        replay.replay_trial(repo, store, "T-0002")
    tampered_r2_rf = json.loads(orig_r2)
    tampered_r2_rf["rf_part_hashes"][rf_key_18] = fake_sha
    r2_path.write_bytes(ledger.canonical(tampered_r2_rf))
    with pytest.raises(replay.ReplayMismatchError, match="无风险利率快照哈希"):
        replay.replay_trial(repo, store, "T-0002")
    r2_path.write_bytes(orig_r2)
    rf_pq.write_bytes(orig_rf_pq)
    rf_chk.write_bytes(orig_rf_chk)

    # (e) Appending a brand-new `2018.r02.parquet` revision later MUST NOT break `T-0002` replay,
    #     while a fresh live `compute_risk_free_returns` cleanly picks up `2018.r02.parquet`!
    rf_key_18_r2 = "datasets/us-treasury/ust-par-yield-curve/v1/2018.r02.parquet"
    df_2018_r2 = pl.read_parquet(io.BytesIO(orig_rf_pq)).with_columns(pl.lit(0.06).alias("value"))
    buf2 = io.BytesIO()
    df_2018_r2.write_parquet(buf2)
    r2_pq_bytes = buf2.getvalue()
    store.put(rf_key_18_r2, r2_pq_bytes)
    store.put(
        checksum_key(rf_key_18_r2),
        ledger.canonical(
            {
                "key": rf_key_18_r2,
                "sha256": hashlib.sha256(r2_pq_bytes).hexdigest(),
                "bytes": len(r2_pq_bytes),
            }
        ),
    )
    store.put(
        rf_key_18_r2.removesuffix(".parquet") + ".inputs.json",
        ledger.canonical({"part": rf_key_18_r2, "inputs": ["raw/us-treasury/2018_r2.csv"]}),
    )
    # Historical T-0002 still replays 100% bit-for-bit using pinned 2018.r01.parquet!
    assert replay.replay_trial(repo, store, "T-0002").verdict_sha256 == comp2["verdict_sha256"]
    # Meanwhile a live RF read picks up 2018.r02.parquet without any cross-revision conflict!
    rf_cfg = calendar.RiskFreeConfig(
        series_id="us_treasury_3m_cmt",
        dataset="datasets/us-treasury/ust-par-yield-curve/v1",
        column="3 Mo",
        day_count=365.0,
        max_staleness_days=10,
    )
    live_rf = calendar.compute_risk_free_returns(
        store,
        rf_cfg,
        calendar_id="nyse_trading_days",
        frequency="daily",
        segment_start=date(2018, 1, 1),
        return_dates=calendar.expected_segment_dates(
            "nyse_trading_days", date(2018, 1, 1), date(2018, 1, 31)
        ),
    )
    assert rf_key_18_r2 in live_rf.part_hashes and rf_key_18 not in live_rf.part_hashes
    assert live_rf.returns[2] == pytest.approx(0.06 / 365.0, rel=1e-12)

    # (f) R1: parent process on current `main` NEVER trusts a lying child's `{"ok": true}` or
    #     forged bytes; parent independently compares raw bytes & hashes against store!
    orig_spawn = replay._spawn_recompute_child
    monkeypatch.setattr(
        replay,
        "_spawn_recompute_child",
        lambda *a, **kw: ledger.canonical(dict(vdoc2, passed=True, verdict="通过")),
    )
    with pytest.raises(replay.ReplayMismatchError, match="逐字节不一致"):
        replay.replay_trial(repo, store, "T-0002")
    monkeypatch.setattr(replay, "_spawn_recompute_child", orig_spawn)

    # Also prove `_spawn_recompute_child` itself rejects a legacy `{"ok": true}` payload!
    orig_sub_run = subprocess.run

    def _fake_ok_only_run(cmd, *a, **kw):
        if isinstance(cmd, list) and "-I" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout='{"ok": true, "trial_id": "T-0002"}', stderr=""
            )
        return orig_sub_run(cmd, *a, **kw)

    monkeypatch.setattr(replay.subprocess, "run", _fake_ok_only_run)
    with pytest.raises(replay.ReplayMismatchError, match="verdict_bytes_b64"):
        replay.replay_trial(repo, store, "T-0002")
    monkeypatch.setattr(replay.subprocess, "run", orig_sub_run)

    # (g) R2: reject any `code_commit` NOT an ancestor of `origin/main`, and enforce
    #     `expected_commit` match!
    with pytest.raises(replay.ReplayMismatchError, match="要求核验的提交"):
        replay.replay_trial(repo, store, "T-0002", expected_commit="0" * 40)

    # Create a side-branch commit NOT reachable from `refs/remotes/origin/main`.
    _git(repo, "checkout", "-qb", "rogue-side-branch")
    (repo / "ROGUE.txt").write_text("unmerged\n", encoding="utf-8")
    _git(repo, "add", "ROGUE.txt")
    _git(repo, "commit", "-qm", "rogue unmerged commit")
    rogue_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    rogue_comp2 = dict(comp2, code_commit=rogue_sha)
    c2_path.write_bytes(ledger.canonical(rogue_comp2))
    with pytest.raises(replay.ReplayMismatchError, match="不是 origin/main 的祖先提交"):
        replay.replay_trial(repo, store, "T-0002")
    c2_path.write_bytes(orig_c2)

    # (h) R3: `--post-run` workflow hook handles single guarded card, empty-trial batch mode
    #     (replaying all guarded standard trials at `expected_commit`), and skips exploration!
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-9003",
            "study": "gate_e_study",
            "segment": "exploration",
            "params": {
                "mode": "sf_ok",
                "dates": u2_dates_iso,
                "seed": 33,
                "drift": 0.0,
                "vol": 0.01,
            },
            "note": "T-0003 exploration trial should be skipped by --post-run",
        },
    )
    _merge(repo, "register T-0003 exploration")

    rc_single = cli.main(
        [
            "trial",
            "replay",
            "--post-run",
            "--expected-commit",
            commit1,
            "--repo",
            str(repo),
            "--local",
            str(store.root),
            "--",
            "T-0002",
        ]
    )
    out_single = capsys.readouterr().out
    assert rc_single == 0 and "进程外重放一致：T-0002" in out_single

    rc_batch = cli.main(
        [
            "trial",
            "replay",
            "--post-run",
            "--expected-commit",
            commit1,
            "--repo",
            str(repo),
            "--local",
            str(store.root),
            "--",
            "",
        ]
    )
    out_batch = capsys.readouterr().out
    assert rc_batch == 0
    assert "进程外重放一致：T-0001" in out_batch
    assert "进程外重放一致：T-0002" in out_batch

    rc_skip = cli.main(
        [
            "trial",
            "replay",
            "--post-run",
            "--expected-commit",
            commit1,
            "--repo",
            str(repo),
            "--local",
            str(store.root),
            "--",
            "T-0003",
        ]
    )
    out_skip = capsys.readouterr().out
    assert rc_skip == 0
    assert "没有需要进程外重放验真" in out_skip


def test_e4_runner_blocks_study_self_reported_verdict_and_bad_adjudication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E4 + E3 + R4 runner rejection tests: self-reported verdict, >1% net exp,
    pre-subtracted excess returns, and `stressed_cost_multiplier < protocol` fail closed."""
    repo, pkg = _build_full_git_repo(tmp_path, monkeypatch)
    store = LocalStore(tmp_path / "lake_bad")
    u2_dates_iso = [
        d.isoformat()
        for d in calendar.expected_segment_dates(
            "nyse_trading_days", date(2016, 1, 1), date(2023, 12, 31)
        )
    ]

    cases = [
        (
            "H-9001",
            {
                "mode": "self_reported_verdict",
                "dates": u2_dates_iso,
                "seed": 1,
                "drift": 0.0,
                "vol": 0.01,
            },
            "严禁研究代码自报判定",
        ),
        (
            "H-9002",
            {
                "mode": "excess_presubtracted_cheat",
                "dates": u2_dates_iso,
                "seed": 2,
                "drift": 0.0,
                "vol": 0.01,
            },
            "禁止研究代码直接提交预扣",
        ),
        (
            "H-9003",
            {
                "mode": "sf_ok",
                "dates": u2_dates_iso,
                "seed": 3,
                "drift": 0.002,
                "vol": 0.01,
                "net_exp": 0.02,  # 2% > 1% ceiling!
                "pbo": 0.01,
            },
            "最大绝对净敞口",
        ),
        (
            "H-9004",
            {
                "mode": "sf_ok",
                "dates": u2_dates_iso,
                "seed": 4,
                "drift": 0.002,
                "vol": 0.01,
                "net_exp": 0.002,
                "cost_mult": 1.5,  # 1.5 < 2.0 protocol floor (R4)!
                "pbo": 0.01,
            },
            "低于规程/假说卡要求的成本加倍倍数",
        ),
    ]
    for hid, params, _ in cases:
        ledger.append(
            repo / trials.TRIALS,
            {
                "type": "trial",
                "hypothesis": hid,
                "study": "gate_e_study",
                "segment": "confirmation",
                "params": params,
                "note": f"bad case {hid}",
            },
        )
    _merge(repo, "register bad cases")

    for idx, (_, _, match) in enumerate(cases, start=1):
        tid = f"T-{idx:04d}"
        with pytest.raises(ValueError, match=match):
            run.run_trial(repo, store, tid, package=pkg, isolation="subprocess")
        assert store.exists(f"ledger/trials/{tid}.failed.json")
        assert not store.exists(run.completed_key(tid))


# --- E4: `sqp check` hypothesis [adjudication] fingerprint enforcement --------


def test_e4_sqp_check_enforces_confirmed_adjudication_fingerprints(sandbox) -> None:
    """`sqp check` requires non-numerical [adjudication] fingerprints on confirmed hypotheses."""
    from conftest import UNIVERSE

    u9 = (
        UNIVERSE
        + '[calendar]\nid = "crypto_utc_daily"\n'
        + '[risk_free]\nseries_id = "us_treasury_3m_cmt"\n'
        + 'dataset = "datasets/us-treasury/ust-par-yield-curve/v1"\n'
        + 'column = "3 Mo"\nday_count = 365.0\n'
    )
    sandbox.write("registry/universes/U9.toml", u9)
    reg_card = (
        'id = "H-0001"\n'
        'title = "测试假说"\n'
        'family = "crypto.test"\n'
        'universe = "U9"\n'
        'status = "registered"\n'
        "created = 2026-11-24\n"
        'mechanism = "机制"\n'
        'predictions = ["预测"]\n'
        'falsification = "证伪"\n'
        "[registration]\n"
        "registered_at = 2026-11-25\n"
        'segments = ["confirmation"]\n'
        "min_effect_sharpe = 1.5\n"
        'test_plan = "方案"\n'
        'literature_exposure = "无"\n'
        "[thresholds]\n"
        "t_stat = 3.0\n"
        "deflated_sharpe = 0.95\n"
        "pbo = 0.10\n"
        "cost_multiplier = 2.0\n"
    )
    sandbox.write("registry/hypotheses/H-0001.toml", reg_card)
    sandbox.write("src/sqp/research/studies/probe.py", "x = 1\n")
    sandbox.write("registry/ledger/approvals.jsonl", "")
    tpath = sandbox.root / trials.TRIALS
    tpath.parent.mkdir(parents=True, exist_ok=True)
    tpath.write_text("", encoding="utf-8")
    ledger.append(
        tpath,
        {
            "type": "trial",
            "hypothesis": "H-0001",
            "study": "probe",
            "segment": "confirmation",
            "params": {},
            "note": "conf trial",
        },
    )
    base = sandbox.commit("registered baseline")
    assert sandbox.rules(base) == set()

    # 1) Transitioning to confirmed WITHOUT [adjudication] -> blocked!
    confirmed_bare = reg_card.replace('status = "registered"', 'status = "confirmed"')
    sandbox.write("registry/hypotheses/H-0001.toml", confirmed_bare)
    assert "hypothesis-adjudication" in sandbox.rules(base)

    # 2) Valid [adjudication] fingerprints -> passes cleanly (including hypothesis-frozen!).
    valid_adj = (
        "\n[adjudication]\n"
        'trial_id = "T-0001"\n'
        'segment = "confirmation"\n'
        'verdict = "通过"\n'
        f'code_commit = "{"a" * 40}"\n'
        f'verdict_sha256 = "{"1" * 64}"\n'
        f'returns_sha256 = "{"2" * 64}"\n'
        f'protocol_sha256 = "{"3" * 64}"\n'
        f'adjudication_inputs_sha256 = "{"4" * 64}"\n'
    )
    sandbox.write("registry/hypotheses/H-0001.toml", confirmed_bare + valid_adj)
    assert sandbox.rules(base) == set()

    # 3) Leaking derived numeric key (e.g. sharpe) inside [adjudication] -> derived-results!
    sandbox.write("registry/hypotheses/H-0001.toml", confirmed_bare + valid_adj + "sharpe = 2.5\n")
    assert "derived-results" in sandbox.rules(base)

    # 4) Confirmed with verdict = "不通过" -> blocked!
    sandbox.write(
        "registry/hypotheses/H-0001.toml",
        confirmed_bare + valid_adj.replace('verdict = "通过"', 'verdict = "不通过"'),
    )
    assert "hypothesis-adjudication" in sandbox.rules(base)

    # 5) Unknown trial_id -> blocked!
    sandbox.write(
        "registry/hypotheses/H-0001.toml",
        confirmed_bare + valid_adj.replace('trial_id = "T-0001"', 'trial_id = "T-9999"'),
    )
    assert "hypothesis-adjudication" in sandbox.rules(base)


def test_e5_trial_workflow_runs_automatic_post_run_replay() -> None:
    """Gate E5 / R3: `.github/workflows/trial.yml` must fetch full history & run replay."""
    wf = (ROOT / ".github/workflows/trial.yml").read_text(encoding="utf-8")
    assert "fetch-depth: 0" in wf
    assert (
        'uv run sqp trial replay --post-run --expected-commit "$EXPECTED_COMMIT" -- "$TRIAL"' in wf
    )


def test_e4_ipc_outcome_adjudication_roundtrip_and_type_guards() -> None:
    """IPC carries Outcome.adjudication strictly with built-in types only."""
    from sqp.research import ipc
    from sqp.research.studies import SECTIONS, Outcome

    full = {s: "ok" for s in SECTIONS}
    adj = {"return_basis": "self_financing_long_short", "returns": [0.01, -0.005]}
    encoded = ipc.encode_result(Outcome(metrics={"m": 1}, sections=full, adjudication=adj))
    decoded = ipc.decode_result(encoded)
    assert isinstance(decoded, Outcome)
    assert decoded.adjudication == adj
    assert decoded.verdict is None

    # Subclass dict in adjudication MUST be rejected by IPC!
    class SneakyDict(dict):
        pass

    with pytest.raises(TypeError):
        ipc.encode_result(Outcome(metrics={}, sections=full, adjudication=SneakyDict(adj)))


def test_r4_runner_cscv_pbo_floor_overrides_underreported_study_pbo(tmp_path) -> None:
    """Decision 0044 / Model B R4: runner computes CSCV PBO floor for multi-arm cards."""
    import random

    from sqp.research import calibration

    rng = random.Random(2026)
    dates = calendar.expected_segment_dates(
        "crypto_utc_daily", date(2024, 2, 1), date(2024, 4, 20), "daily"
    )
    n = len(dates)
    primary = [rng.gauss(0.0, 0.01) for _ in range(n)]
    peers = [[rng.gauss(0.0, 0.01) for _ in range(n)] for _ in range(5)]
    expected_pbo = calibration.compute_pbo_cscv([primary, *peers]).pbo
    assert expected_pbo > 0.25

    ucard = {
        "id": "U9",
        "calendar": {"id": "crypto_utc_daily"},
        "segments": {"confirmation": {"start": date(2024, 2, 1), "end": date(2024, 4, 20)}},
    }
    store = LocalStore(tmp_path / "store")

    # Study tries to report fake pbo = 0.0 -> runner overrides with exact CSCV PBO!
    adj = {
        "return_basis": "self_financing_long_short",
        "evaluation_frequency": "daily",
        "return_dates": [d.isoformat() for d in dates],
        "returns": primary,
        "stressed_cost_returns": primary,
        "stressed_cost_multiplier": 2.0,
        "param_perturbation_sign_preserved": True,
        "pbo": 0.0,
        "net_exposures": [0.0] * n,
        "intra_card_peer_returns": peers,
    }
    prepared = replay.prepare_adjudication_inputs(
        adj, store=store, universe_card=ucard, segment="confirmation"
    )
    assert prepared.pbo is not None
    assert abs(prepared.pbo - expected_pbo) < 1e-12

    # Study reporting HIGHER (more conservative) PBO than runner floor keeps the stricter value.
    adj_strict = dict(adj, pbo=0.99)
    prepared_strict = replay.prepare_adjudication_inputs(
        adj_strict, store=store, universe_card=ucard, segment="confirmation"
    )
    assert prepared_strict.pbo == 0.99

    # Model B Round-17 S1: forged near-clone arms (`primary - 1e-9`) MUST be rejected!
    forged_peers = [[v - 1e-9 for v in primary] for _ in range(4)]
    adj_forged = dict(adj, intra_card_peer_returns=forged_peers)
    with pytest.raises(ValueError, match="近似克隆同族臂"):
        replay.prepare_adjudication_inputs(
            adj_forged, store=store, universe_card=ucard, segment="confirmation"
        )


def test_r2_runner_verifies_study_risk_free_sha256_against_frozen_cmt(tmp_path) -> None:
    """Model B Round-20 R2 #2: Gate E machine-verifies study `risk_free_sha256` against runner."""
    from sqp.research import model

    store = LocalStore(tmp_path / "store")
    _write_treasury_rf_store(store, start_year=2023, end_year=2024, annual_rate=0.04)

    ucard = {
        "id": "U2",
        "calendar": {"id": "nyse_trading_days"},
        "segments": {"confirmation": {"start": date(2024, 1, 2), "end": date(2024, 3, 28)}},
        "risk_free": {
            "series_id": "us_treasury_3m_cmt",
            "dataset": "datasets/us-treasury/ust-par-yield-curve/v1",
            "column": "3 Mo",
            "day_count": 365.0,
        },
    }
    dates = calendar.expected_segment_dates(
        "nyse_trading_days", date(2024, 1, 2), date(2024, 3, 28), "daily"
    )
    rf_cfg = calendar.parse_universe_risk_free(ucard)
    rf = calendar.compute_risk_free_returns(
        store,
        rf_cfg,
        calendar_id="nyse_trading_days",
        frequency="daily",
        segment_start=date(2024, 1, 2),
        return_dates=dates,
    )
    ts = model.tsmom_sleeve_returns(
        dates,
        [0.002 if i % 2 == 0 else -0.001 for i in range(len(dates))],
        risk_free_returns=rf.returns,
        lookbacks_periods=(5, 10),
        min_vol_periods=5,
        rebalance_every_n_periods=5,
    )
    assert ts.total_returns_idle_at_rf is not None

    base_adj = {
        "return_basis": "excess_over_risk_free",
        "evaluation_frequency": "daily",
        "return_dates": [d.isoformat() for d in dates],
        "total_returns": list(ts.total_returns_idle_at_rf),
        "stressed_cost_total_returns": list(ts.total_returns_idle_at_rf),
        "stressed_cost_multiplier": 2.0,
        "param_perturbation_sign_preserved": True,
        "pbo": None,
        "risk_free_sha256": ts.risk_free_sha256,
    }
    prepared = replay.prepare_adjudication_inputs(
        base_adj, store=store, universe_card=ucard, segment="confirmation"
    )
    assert prepared.study_risk_free_sha256 == ts.risk_free_sha256
    payload = replay.build_returns_document(
        trial_id="T-0001",
        hypothesis_id="H-0001",
        universe="U2",
        segment="confirmation",
        prepared=prepared,
    )
    assert payload["study_risk_free_sha256"] == ts.risk_free_sha256

    # Mismatched RF series (e.g. shifted by 1 bp) -> rejected fail-closed!
    wrong_sha = model.hash_risk_free_series(dates, [r + 1e-4 for r in rf.returns])
    with pytest.raises(ValueError, match="无风险利率指纹"):
        replay.prepare_adjudication_inputs(
            dict(base_adj, risk_free_sha256=wrong_sha),
            store=store,
            universe_card=ucard,
            segment="confirmation",
        )

    # Omitting RF inside study (`risk_free_sha256 == "none"`) -> rejected fail-closed!
    with pytest.raises(ValueError, match="64 位小写十六进制"):
        replay.prepare_adjudication_inputs(
            dict(base_adj, risk_free_sha256="none"),
            store=store,
            universe_card=ucard,
            segment="confirmation",
        )

    # R5 (Decision 0045): omitting `risk_free_sha256` (e.g. 25%-inflated RF attack without hash)
    # or setting it to None / "" MUST fail closed!
    ts_inflated = model.tsmom_sleeve_returns(
        dates,
        [0.002 if i % 2 == 0 else -0.001 for i in range(len(dates))],
        risk_free_returns=[1.25 * r for r in rf.returns],
        lookbacks_periods=(5, 10),
        min_vol_periods=5,
        rebalance_every_n_periods=5,
    )
    assert ts_inflated.total_returns_idle_at_rf is not None
    adj_omitted = {k: v for k, v in base_adj.items() if k != "risk_free_sha256"}
    adj_omitted["total_returns"] = list(ts_inflated.total_returns_idle_at_rf)
    adj_omitted["stressed_cost_total_returns"] = list(ts_inflated.total_returns_idle_at_rf)
    with pytest.raises(ValueError, match=r"必须提供 Outcome\.adjudication\.risk_free_sha256"):
        replay.prepare_adjudication_inputs(
            adj_omitted, store=store, universe_card=ucard, segment="confirmation"
        )
    with pytest.raises(ValueError, match=r"必须提供 Outcome\.adjudication\.risk_free_sha256"):
        replay.prepare_adjudication_inputs(
            dict(base_adj, risk_free_sha256=None),
            store=store,
            universe_card=ucard,
            segment="confirmation",
        )
    with pytest.raises(ValueError, match="64 位小写十六进制"):
        replay.prepare_adjudication_inputs(
            dict(base_adj, risk_free_sha256=""),
            store=store,
            universe_card=ucard,
            segment="confirmation",
        )

    # Defensive guard: build_returns_document also refuses excess_over_risk_free without RF hash.
    from dataclasses import replace

    with pytest.raises(ValueError, match="study_risk_free_sha256"):
        replay.build_returns_document(
            trial_id="T-0001",
            hypothesis_id="H-0001",
            universe="U2",
            segment="confirmation",
            prepared=replace(prepared, study_risk_free_sha256=None),
        )


def test_r5_runner_rejects_excess_over_rf_without_rf_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end R5 (Decision 0045): `run.run_trial` rejects excess_over_risk_free without hash."""
    repo, pkg = _build_full_git_repo(tmp_path, monkeypatch)
    store = LocalStore(tmp_path / "lake_r5")
    _write_treasury_rf_store(store, start_year=2015, end_year=2023, annual_rate=0.05)

    u2_dates_iso = [
        d.isoformat()
        for d in calendar.expected_segment_dates(
            "nyse_trading_days", date(2016, 1, 1), date(2023, 12, 31)
        )
    ]
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-9002",
            "study": "gate_e_study",
            "segment": "confirmation",
            "params": {
                "mode": "excess_ok",
                "dates": u2_dates_iso,
                "seed": 77,
                "drift": 0.001,
                "vol": 0.005,
                # Deliberately omit `risk_free_sha256` -> R5 must fail closed!
            },
            "note": "R5 end-to-end missing risk_free_sha256",
        },
    )
    _merge(repo, "register R5 missing rf_sha256 test")

    with pytest.raises(ValueError, match=r"必须提供 Outcome\.adjudication\.risk_free_sha256"):
        run.run_trial(repo, store, "T-0001", package=pkg, isolation="subprocess")
    assert store.exists("ledger/trials/T-0001.failed.json")
    assert not store.exists(run.completed_key("T-0001"))


def test_decision_0058_forward_end_to_end_and_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end Decision 0058: forward run_trial + out-of-process replay + one-shot lock."""
    repo, pkg = _build_full_git_repo(tmp_path, monkeypatch)
    # Use a synthetic universe whose forward segment already elapsed (2025-01-01..2026-02-03)
    # so the real UTC clock passes the anti-early-graduation check without monkeypatching.
    u_fwd_text = (
        'id = "U2"\n'
        'name = "Forward E2E Universe"\n'
        'domain = "tradfi"\n'
        'scope = "test"\n'
        "created = 2024-12-01\n"
        "[segments.exploration]\nstart = 1993-01-29\nend = 2015-12-31\n"
        "[segments.confirmation]\nstart = 2016-01-01\nend = 2023-12-31\n"
        "[segments.vault]\nstart = 2024-01-01\nend = 2024-12-31\n"
        "[segments.forward]\nstart = 2025-01-01\n"
        "[exposure]\nfamilies_burned = []\nvault_burned = []\nburned_through = 2024-12-31\n"
        '[calendar]\nid = "nyse_trading_days"\n'
        '[risk_free]\nseries_id = "us_treasury_3m_cmt"\n'
        'dataset = "datasets/us-treasury/ust-par-yield-curve/v1"\n'
        'column = "3 Mo"\nday_count = 365.0\nmax_staleness_days = 10\n'
    )
    (repo / "registry/universes/U2.toml").write_text(u_fwd_text, encoding="utf-8")

    # Planned window starts STRICTLY AFTER universe.segments.forward.start (2025-02-03 > 2025-01-01)
    # so period-0 RF accrual verifies replay anchors to planned_forward_start_date.
    fwd_start, fwd_end = date(2025, 2, 3), date(2026, 2, 3)
    fwd_dates = list(calendar.expected_segment_dates("nyse_trading_days", fwd_start, fwd_end))
    assert len(fwd_dates) >= 252
    fwd_dates_iso = [d.isoformat() for d in fwd_dates]

    for hid, t_floor in (("H-9101", 2.20), ("H-9102", 2.20), ("H-9103", 2.20)):
        reg_at = "2025-02-01"
        end_s = "2026-02-03" if hid != "H-9103" else "2028-02-03"
        (repo / f"registry/hypotheses/{hid}.toml").write_text(
            f'id = "{hid}"\n'
            f'title = "Forward E2E {hid}"\n'
            f'family = "tradfi.fwd-e2e"\n'
            f'universe = "U2"\n'
            f'status = "registered"\n'
            f"created = 2025-01-15\n"
            f'mechanism = "test"\n'
            f'predictions = ["p"]\n'
            f'falsification = "f"\n'
            f"[registration]\n"
            f"registered_at = {reg_at}\n"
            f'segments = ["forward"]\n'
            f"planned_forward_start_date = 2025-02-03\n"
            f"planned_forward_end_date = {end_s}\n"
            f"min_effect_sharpe = 1.0\n"
            f'test_plan = "plan"\n'
            f'literature_exposure = "none"\n'
            f"[thresholds]\n"
            f"t_stat = {t_floor}\n"
            f"deflated_sharpe = 0.95\n"
            f"pbo = 0.10\n"
            f"cost_multiplier = 2.0\n",
            encoding="utf-8",
        )

    store = LocalStore(tmp_path / "lake_fwd")
    _write_treasury_rf_store(store, start_year=2024, end_year=2026, annual_rate=0.04)
    from sqp.research import model

    rf_cfg = calendar.parse_universe_risk_free(
        {
            "risk_free": {
                "series_id": "us_treasury_3m_cmt",
                "dataset": "datasets/us-treasury/ust-par-yield-curve/v1",
                "column": "3 Mo",
                "day_count": 365.0,
                "max_staleness_days": 10,
            }
        }
    )
    rf = calendar.compute_risk_free_returns(
        store,
        rf_cfg,
        calendar_id="nyse_trading_days",
        frequency="daily",
        segment_start=fwd_start,
        return_dates=fwd_dates,
    )
    study_rf_sha = model.hash_risk_free_series(fwd_dates, rf.returns)

    # 1. Self-financing forward trial (M=1 -> tier 2.20) + out-of-process replay.
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-9101",
            "study": "gate_e_study",
            "segment": "forward",
            "params": {
                "mode": "sf_ok",
                "dates": fwd_dates_iso,
                "seed": 11,
                "drift": 0.002,
                "vol": 0.008,
                "pbo": 0.05,
            },
            "note": "forward sf E2E",
        },
    )
    # 2. Excess-over-RF forward trial (same window, M=2 -> auto-ratchets to 2.85) + replay.
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-9102",
            "study": "gate_e_study",
            "segment": "forward",
            "params": {
                "mode": "excess_ok",
                "dates": fwd_dates_iso,
                "seed": 22,
                "drift": 0.002,
                "vol": 0.008,
                "risk_free_sha256": study_rf_sha,
                "pbo": 0.05,
            },
            "note": "forward excess E2E",
        },
    )
    # 3. Future planned_forward_end_date refused cleanly before started.json / forward lock.
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-9103",
            "study": "gate_e_study",
            "segment": "forward",
            "params": {
                "mode": "sf_ok",
                "dates": fwd_dates_iso,
                "seed": 33,
                "drift": 0.002,
                "vol": 0.008,
            },
            "note": "forward early graduation check",
        },
    )
    commit_sha = _merge(repo, "register forward E2E trials")

    # Early graduation blocked before writing started.json or forward lock.
    with pytest.raises(run.TrialRefused, match="尚未完整结束"):
        run.run_trial(repo, store, "T-0003", package=pkg, isolation="subprocess")
    assert not store.exists(run.started_key("T-0003"))
    assert not store.exists("ledger/forwards/U2/H-9103.json")

    run.run_trial(repo, store, "T-0001", package=pkg, isolation="subprocess")
    assert store.exists("ledger/forwards/U2/H-9101.json")
    v1 = json.loads(store.get(verdict_mod.verdict_key("T-0001")).decode("utf-8"))
    assert v1["forward_planned_start_date"] == "2025-02-03"
    assert v1["forward_planned_end_date"] == "2026-02-03"
    assert v1["ewc_short_window_nu"] == 6
    assert v1["ewc_short_long_run_ratio"] is not None
    # Note: T-0002 & T-0003 are already in trials.jsonl as missing forward peers (ledger total = 3).
    assert v1["forward_tier_trials"] == 3
    assert v1["effective_t_threshold"] == pytest.approx(2.85)
    assert v1["forward_inherited_trials_excluded"] is True

    r1 = replay.replay_trial(repo, store, "T-0001", expected_commit=commit_sha)
    assert r1.code_commit == commit_sha

    run.run_trial(repo, store, "T-0002", package=pkg, isolation="subprocess")
    assert store.exists("ledger/forwards/U2/H-9102.json")
    r2 = replay.replay_trial(repo, store, "T-0002", expected_commit=commit_sha)
    assert r2.code_commit == commit_sha

    # 1. For a fresh hypothesis not duplicated in trials.jsonl, a pre-existing
    # `ledger/forwards/<U>/<H>.json` lock in the bucket blocks execution before started.json.
    (repo / "registry/hypotheses/H-9104.toml").write_text(
        (repo / "registry/hypotheses/H-9101.toml")
        .read_text(encoding="utf-8")
        .replace("H-9101", "H-9104"),
        encoding="utf-8",
    )
    store.put(
        "ledger/forwards/U2/H-9104.json",
        ledger.canonical({"trial": "T-0000", "at": "2026-02-04T00:00:00Z"}),
    )
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-9104",
            "study": "gate_e_study",
            "segment": "forward",
            "params": {
                "mode": "sf_ok",
                "dates": fwd_dates_iso,
                "seed": 55,
                "drift": 0.002,
                "vol": 0.008,
                "pbo": 0.05,
            },
            "note": "store lock check",
        },
    )
    _merge(repo, "append H-9104 forward store-lock test")
    with pytest.raises(run.TrialRefused, match="已经做过前向检验"):
        run.run_trial(repo, store, "T-0004", package=pkg, isolation="subprocess")
    assert not store.exists(run.started_key("T-0004"))

    # 2. Running a second card for already-registered H-9101 is blocked by ledger-wide check.
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-9101",
            "study": "gate_e_study",
            "segment": "forward",
            "params": {
                "mode": "sf_ok",
                "dates": fwd_dates_iso,
                "seed": 44,
                "drift": 0.002,
                "vol": 0.008,
            },
            "note": "second forward attempt",
        },
    )
    _merge(repo, "append duplicate forward attempt")
    with pytest.raises(run.TrialRefused, match="已经有前向检验"):
        run.run_trial(repo, store, "T-0005", package=pkg, isolation="subprocess")
    assert not store.exists(run.started_key("T-0005"))


def test_decision_0058_p1_1_forward_pit_blocks_post_window_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-1: Standard forward PointInTime enforces max_knowable_time = (planned_end+1d) 00:00Z."""
    from sqp.data.pit import AccessRefused

    repo, pkg = _build_full_git_repo(tmp_path, monkeypatch)
    u_fwd_text = (
        'id = "U2"\n'
        'name = "Forward PIT Upper Bound Universe"\n'
        'domain = "tradfi"\n'
        'scope = "test"\n'
        "created = 2024-12-01\n"
        "[segments.exploration]\nstart = 1993-01-29\nend = 2015-12-31\n"
        "[segments.confirmation]\nstart = 2016-01-01\nend = 2023-12-31\n"
        "[segments.vault]\nstart = 2024-01-01\nend = 2024-12-31\n"
        "[segments.forward]\nstart = 2025-01-01\n"
        "[exposure]\nfamilies_burned = []\nvault_burned = []\nburned_through = 2024-12-31\n"
        '[calendar]\nid = "nyse_trading_days"\n'
        '[risk_free]\nseries_id = "us_treasury_3m_cmt"\n'
        'dataset = "datasets/us-treasury/ust-par-yield-curve/v1"\n'
        'column = "3 Mo"\nday_count = 365.0\nmax_staleness_days = 10\n'
    )
    (repo / "registry/universes/U2.toml").write_text(u_fwd_text, encoding="utf-8")

    fwd_start, fwd_end = date(2025, 2, 3), date(2026, 2, 3)
    fwd_dates_iso = [
        d.isoformat()
        for d in calendar.expected_segment_dates("nyse_trading_days", fwd_start, fwd_end)
    ]
    for hid in ("H-9201", "H-9202"):
        (repo / f"registry/hypotheses/{hid}.toml").write_text(
            f'id = "{hid}"\n'
            f'title = "Forward PIT {hid}"\n'
            f'family = "tradfi.fwd-pit"\n'
            f'universe = "U2"\n'
            f'status = "registered"\n'
            f"created = 2025-01-15\n"
            f'mechanism = "test"\n'
            f'predictions = ["p"]\n'
            f'falsification = "f"\n'
            f"[registration]\n"
            f"registered_at = 2025-02-01\n"
            f'segments = ["forward"]\n'
            f"planned_forward_start_date = 2025-02-03\n"
            f"planned_forward_end_date = 2026-02-03\n"
            f"min_effect_sharpe = 1.0\n"
            f'test_plan = "plan"\n'
            f'literature_exposure = "none"\n'
            f"[thresholds]\n"
            f"t_stat = 2.20\n"
            f"deflated_sharpe = 0.95\n"
            f"pbo = 0.10\n"
            f"cost_multiplier = 2.0\n",
            encoding="utf-8",
        )

    store = LocalStore(tmp_path / "lake_pit")
    _write_treasury_rf_store(store, start_year=2024, end_year=2026, annual_rate=0.04)

    # 1) Reading even 1 second past (planned_end + 1d) 00:00:00Z is refused and logged!
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-9201",
            "study": "gate_e_study",
            "segment": "forward",
            "params": {
                "mode": "sf_ok",
                "dates": fwd_dates_iso,
                "seed": 102,
                "drift": 0.002,
                "vol": 0.008,
                "probe_start_iso": "2025-02-03T00:00:00+00:00",
                "probe_end_iso": "2026-02-04T00:00:01+00:00",
            },
            "note": "forbidden post-window read",
        },
    )
    _merge(repo, "register T-0001 forbidden post-window read")
    with pytest.raises(AccessRefused):
        run.run_trial(repo, store, "T-0001", package=pkg, isolation="subprocess")
    refusals_text = (repo / "registry/ledger/refusals.jsonl").read_text(encoding="utf-8")
    assert "2026-02-04" in refusals_text or "越界" in refusals_text or "晚于" in refusals_text

    # 2) Reading historical lookback (2024-06-01) up through (planned_end + 1d) 00:00:00Z succeeds!
    fwd_b_start, fwd_b_end = date(2025, 3, 3), date(2026, 3, 3)
    fwd_b_dates_iso = [
        d.isoformat()
        for d in calendar.expected_segment_dates("nyse_trading_days", fwd_b_start, fwd_b_end)
    ]
    (repo / "registry/hypotheses/H-9202.toml").write_text(
        (repo / "registry/hypotheses/H-9201.toml")
        .read_text(encoding="utf-8")
        .replace("H-9201", "H-9202")
        .replace("2025-02-03", "2025-03-03")
        .replace("2026-02-03", "2026-03-03"),
        encoding="utf-8",
    )
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-9202",
            "study": "gate_e_study",
            "segment": "forward",
            "params": {
                "mode": "sf_ok",
                "dates": fwd_b_dates_iso,
                "seed": 103,
                "drift": 0.002,
                "vol": 0.008,
                "probe_start_iso": "2025-01-01T00:00:00+00:00",
                "probe_end_iso": "2026-03-04T00:00:00+00:00",
            },
            "note": "allowed exact boundary + lookback",
        },
    )
    _merge(repo, "register T-0002 allowed PIT boundary")
    run.run_trial(repo, store, "T-0002", package=pkg, isolation="subprocess")
    assert store.exists(run.completed_key("T-0002"))


def test_decision_0058_p1_3_cross_window_and_same_window_auto_cscv_pbo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-3 + P2-3 E2E: T1(winA, pbo=None) -> T2(winB, pbo=None) -> T3(winB, pbo=None auto CSCV)."""
    from sqp.research import calibration

    repo, pkg = _build_full_git_repo(tmp_path, monkeypatch)
    u_fwd_text = (
        'id = "U2"\n'
        'name = "Forward P1-3 E2E Universe"\n'
        'domain = "tradfi"\n'
        'scope = "test"\n'
        "created = 2024-12-01\n"
        "[segments.exploration]\nstart = 1993-01-29\nend = 2015-12-31\n"
        "[segments.confirmation]\nstart = 2016-01-01\nend = 2023-12-31\n"
        "[segments.vault]\nstart = 2024-01-01\nend = 2024-12-31\n"
        "[segments.forward]\nstart = 2025-01-01\n"
        "[exposure]\nfamilies_burned = []\nvault_burned = []\nburned_through = 2024-12-31\n"
        '[calendar]\nid = "nyse_trading_days"\n'
        '[risk_free]\nseries_id = "us_treasury_3m_cmt"\n'
        'dataset = "datasets/us-treasury/ust-par-yield-curve/v1"\n'
        'column = "3 Mo"\nday_count = 365.0\nmax_staleness_days = 10\n'
    )
    (repo / "registry/universes/U2.toml").write_text(u_fwd_text, encoding="utf-8")

    win_a = (date(2025, 2, 3), date(2026, 2, 3))
    win_b = (date(2025, 3, 3), date(2026, 3, 3))
    dates_a = [d.isoformat() for d in calendar.expected_segment_dates("nyse_trading_days", *win_a)]
    dates_b = [d.isoformat() for d in calendar.expected_segment_dates("nyse_trading_days", *win_b)]

    def _write_h(hid: str, start_d: date, end_d: date) -> None:
        (repo / f"registry/hypotheses/{hid}.toml").write_text(
            f'id = "{hid}"\n'
            f'title = "Forward P1-3 {hid}"\n'
            f'family = "tradfi.fwd-p13"\n'
            f'universe = "U2"\n'
            f'status = "registered"\n'
            f"created = 2025-01-15\n"
            f'mechanism = "test"\n'
            f'predictions = ["p"]\n'
            f'falsification = "f"\n'
            f"[registration]\n"
            f"registered_at = 2025-02-01\n"
            f'segments = ["forward"]\n'
            f"planned_forward_start_date = {start_d.isoformat()}\n"
            f"planned_forward_end_date = {end_d.isoformat()}\n"
            f"min_effect_sharpe = 1.0\n"
            f'test_plan = "plan"\n'
            f'literature_exposure = "none"\n'
            f"[thresholds]\n"
            f"t_stat = 2.20\n"
            f"deflated_sharpe = 0.95\n"
            f"pbo = 0.10\n"
            f"cost_multiplier = 2.0\n",
            encoding="utf-8",
        )

    _write_h("H-9301", *win_a)
    _write_h("H-9302", *win_b)
    _write_h("H-9303", *win_b)

    store = LocalStore(tmp_path / "lake_p13")

    # Step 1: T-0001 on window A, single-arm, pbo omitted (None).
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-9301",
            "study": "gate_e_study",
            "segment": "forward",
            "params": {
                "mode": "sf_ok",
                "dates": dates_a,
                "seed": 201,
                "drift": 0.002,
                "vol": 0.008,
            },
            "note": "window A single arm",
        },
    )
    c1 = _merge(repo, "register T-0001 window A")
    run.run_trial(repo, store, "T-0001", package=pkg, isolation="subprocess")
    v1 = json.loads(store.get(verdict_mod.verdict_key("T-0001")).decode("utf-8"))
    assert v1["forward_tier_trials"] == 1
    assert v1["effective_t_threshold"] == pytest.approx(2.20)
    replay.replay_trial(repo, store, "T-0001", expected_commit=c1)

    # Step 2: T-0002 on DIFFERENT window B, single-arm, pbo omitted (None) -> MUST NOT CRASH!
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-9302",
            "study": "gate_e_study",
            "segment": "forward",
            "params": {
                "mode": "sf_ok",
                "dates": dates_b,
                "seed": 202,
                "drift": 0.002,
                "vol": 0.008,
            },
            "note": "window B single arm",
        },
    )
    c2 = _merge(repo, "register T-0002 window B")
    run.run_trial(repo, store, "T-0002", package=pkg, isolation="subprocess")
    r2_doc = json.loads(store.get(verdict_mod.returns_key("T-0002")).decode("utf-8"))
    v2 = json.loads(store.get(verdict_mod.verdict_key("T-0002")).decode("utf-8"))
    assert r2_doc["pbo"] is None
    assert v2["missing_series_trials"] == 1
    assert v2["forward_tier_trials"] == 2
    assert v2["effective_t_threshold"] == pytest.approx(2.85)
    replay.replay_trial(repo, store, "T-0002", expected_commit=c2)

    # Step 3: T-0003 on SAME window B, single-arm, pbo omitted (None) -> runner auto-computes
    # cross-peer CSCV PBO against [T-0003, T-0002], stores it in returns.json, & replays!
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-9303",
            "study": "gate_e_study",
            "segment": "forward",
            "params": {
                "mode": "sf_ok",
                "dates": dates_b,
                "seed": 203,
                "drift": 0.002,
                "vol": 0.008,
            },
            "note": "window B second single arm",
        },
    )
    c3 = _merge(repo, "register T-0003 same window B")
    run.run_trial(repo, store, "T-0003", package=pkg, isolation="subprocess")
    r3_doc = json.loads(store.get(verdict_mod.returns_key("T-0003")).decode("utf-8"))
    v3 = json.loads(store.get(verdict_mod.verdict_key("T-0003")).decode("utf-8"))
    expected_cross_pbo = calibration.compute_pbo_cscv([r3_doc["returns"], r2_doc["returns"]]).pbo
    assert r3_doc["pbo"] is not None
    assert r3_doc["pbo"] == pytest.approx(expected_cross_pbo, abs=1e-12)
    assert v3["ledger_segment_trials"] == 3
    assert v3["missing_series_trials"] == 1
    assert v3["forward_tier_trials"] == max(3, v3["effective_trials_mc"] + 1)
    expected_t_thr = 3.00 if v3["forward_tier_trials"] >= 4 else 2.85
    assert v3["effective_t_threshold"] == pytest.approx(expected_t_thr)
    replay.replay_trial(repo, store, "T-0003", expected_commit=c3)

    # Tampering T-0003 returns.json to drop pbo to None or below runner floor MUST be rejected!
    r3_path = store.root / verdict_mod.returns_key("T-0003")
    orig_r3_bytes = r3_path.read_bytes()
    r3_path.write_bytes(ledger.canonical(dict(r3_doc, pbo=None)))
    with pytest.raises(replay.ReplayMismatchError):
        replay.replay_trial(repo, store, "T-0003", expected_commit=c3)
    if expected_cross_pbo > 0.01:
        r3_path.write_bytes(ledger.canonical(dict(r3_doc, pbo=0.0)))
        with pytest.raises(replay.ReplayMismatchError):
            replay.replay_trial(repo, store, "T-0003", expected_commit=c3)
    r3_path.write_bytes(orig_r3_bytes)

    # P2-3 E2E: flipping forward_verdict_remains_closed_pending_calibration = true blocks run_trial
    # BEFORE writing started.json or ledger/forwards/<U>/<H>.json!
    _write_h("H-9304", *win_b)
    proto_p = repo / "config/protocol.toml"
    proto_p.write_text(
        proto_p.read_text(encoding="utf-8").replace(
            "forward_verdict_remains_closed_pending_calibration = false",
            "forward_verdict_remains_closed_pending_calibration = true",
        ),
        encoding="utf-8",
    )
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-9304",
            "study": "gate_e_study",
            "segment": "forward",
            "params": {
                "mode": "sf_ok",
                "dates": dates_b,
                "seed": 204,
                "drift": 0.002,
                "vol": 0.008,
            },
            "note": "closed switch pre-flight check",
        },
    )
    _merge(repo, "close forward verdict switch for T-0004")
    with pytest.raises(run.TrialRefused, match="已关闭前向裁决开关"):
        run.run_trial(repo, store, "T-0004", package=pkg, isolation="subprocess")
    assert not store.exists(run.started_key("T-0004"))
    assert not store.exists("ledger/forwards/U2/H-9304.json")


def test_decision_0058_round49_same_window_failed_concurrent_and_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 49 E2E: same-window failed peer, concurrent peer, & pre-lock static preflight."""
    repo, pkg = _build_full_git_repo(tmp_path, monkeypatch)
    u_fwd_text = (
        'id = "U2"\n'
        'name = "Forward Round49 E2E Universe"\n'
        'domain = "tradfi"\n'
        'scope = "test"\n'
        "created = 2024-12-01\n"
        "[segments.exploration]\nstart = 1993-01-29\nend = 2015-12-31\n"
        "[segments.confirmation]\nstart = 2016-01-01\nend = 2023-12-31\n"
        "[segments.vault]\nstart = 2024-01-01\nend = 2024-12-31\n"
        "[segments.forward]\nstart = 2025-01-01\n"
        "[exposure]\nfamilies_burned = []\nvault_burned = []\nburned_through = 2024-12-31\n"
        '[calendar]\nid = "nyse_trading_days"\n'
        '[risk_free]\nseries_id = "us_treasury_3m_cmt"\n'
        'dataset = "datasets/us-treasury/ust-par-yield-curve/v1"\n'
        'column = "3 Mo"\nday_count = 365.0\nmax_staleness_days = 10\n'
    )
    (repo / "registry/universes/U2.toml").write_text(u_fwd_text, encoding="utf-8")

    win_b = (date(2025, 3, 3), date(2026, 3, 3))
    dates_b = [d.isoformat() for d in calendar.expected_segment_dates("nyse_trading_days", *win_b)]

    def _write_h(hid: str, *, t_stat: float = 2.20) -> None:
        (repo / f"registry/hypotheses/{hid}.toml").write_text(
            f'id = "{hid}"\n'
            f'title = "Forward R49 {hid}"\n'
            f'family = "tradfi.fwd-r49"\n'
            f'universe = "U2"\n'
            f'status = "registered"\n'
            f"created = 2025-01-15\n"
            f'mechanism = "test"\n'
            f'predictions = ["p"]\n'
            f'falsification = "f"\n'
            f"[registration]\n"
            f"registered_at = 2025-02-01\n"
            f'segments = ["forward"]\n'
            f"planned_forward_start_date = {win_b[0].isoformat()}\n"
            f"planned_forward_end_date = {win_b[1].isoformat()}\n"
            f"min_effect_sharpe = 1.0\n"
            f'test_plan = "plan"\n'
            f'literature_exposure = "none"\n'
            f"[thresholds]\n"
            f"t_stat = {t_stat}\n"
            f"deflated_sharpe = 0.95\n"
            f"pbo = 0.10\n"
            f"cost_multiplier = 2.0\n",
            encoding="utf-8",
        )

    _write_h("H-9401")
    _write_h("H-9402")
    _write_h("H-9403")
    _write_h("H-9404", t_stat=1.50)  # Violates protocol 2.20 floor -> caught in pre-flight!
    store = LocalStore(tmp_path / "lake_r49")

    # Register T-0001 (will crash), T-0002 (candidate, pbo=None), T-0003 (concurrent peer on SAME
    # window B that completes AFTER T-0002 is adjudicated!).
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-9401",
            "study": "gate_e_study",
            "segment": "forward",
            "params": {"mode": "crash_now", "dates": dates_b, "seed": 1, "drift": 0.0, "vol": 0.01},
            "note": "same-window failing peer",
        },
    )
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-9402",
            "study": "gate_e_study",
            "segment": "forward",
            "params": {"mode": "sf_ok", "dates": dates_b, "seed": 2, "drift": 0.002, "vol": 0.008},
            "note": "same-window single-arm candidate without pbo",
        },
    )
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-9403",
            "study": "gate_e_study",
            "segment": "forward",
            "params": {"mode": "sf_ok", "dates": dates_b, "seed": 3, "drift": 0.002, "vol": 0.008},
            "note": "same-window concurrent peer finishing after T-0002",
        },
    )
    c_main = _merge(repo, "register R49 same-window failed + concurrent trials")

    # 1) T-0001 crashes inside study -> writes failed.json.
    with pytest.raises(ValueError):
        run.run_trial(repo, store, "T-0001", package=pkg, isolation="subprocess")
    assert store.exists("ledger/trials/T-0001.failed.json")
    assert not store.exists(run.completed_key("T-0001"))

    # 2) T-0002 runs with pbo=None while T-0001 failed AND T-0003 is still uncompleted on SAME
    # window B -> MUST NOT crash or burn lock; counts both missing peers (missing=2, tier=3->2.85)!
    run.run_trial(repo, store, "T-0002", package=pkg, isolation="subprocess")
    assert store.exists(run.completed_key("T-0002"))
    v2 = json.loads(store.get(verdict_mod.verdict_key("T-0002")).decode("utf-8"))
    assert v2["missing_series_trials"] == 2
    assert v2["forward_tier_trials"] == 3
    assert v2["effective_t_threshold"] == pytest.approx(2.85)

    # 3) T-0003 completes AFTER T-0002 (concurrent completion): auto-computes CSCV PBO against
    # T-0002, counts T-0001 as missing=1; BOTH T-0002 and T-0003 replay bit-for-bit identically!
    run.run_trial(repo, store, "T-0003", package=pkg, isolation="subprocess")
    assert store.exists(run.completed_key("T-0003"))
    r3_doc = json.loads(store.get(verdict_mod.returns_key("T-0003")).decode("utf-8"))
    assert r3_doc["pbo"] is not None
    replay.replay_trial(repo, store, "T-0002", expected_commit=c_main)
    replay.replay_trial(repo, store, "T-0003", expected_commit=c_main)

    # 4) Pre-flight static guard: H-9404 has t_stat=1.50 (< 2.20 floor) -> refused cleanly BEFORE
    # writing started.json or burning ledger/forwards/U2/H-9404.json!
    ledger.append(
        repo / trials.TRIALS,
        {
            "type": "trial",
            "hypothesis": "H-9404",
            "study": "gate_e_study",
            "segment": "forward",
            "params": {"mode": "sf_ok", "dates": dates_b, "seed": 4, "drift": 0.002, "vol": 0.008},
            "note": "static preflight invalid threshold card",
        },
    )
    _merge(repo, "register T-0004 invalid threshold card")
    with pytest.raises(run.TrialRefused, match="不能低于规程下限"):
        run.run_trial(repo, store, "T-0004", package=pkg, isolation="subprocess")
    assert not store.exists(run.started_key("T-0004"))
    assert not store.exists("ledger/forwards/U2/H-9404.json")
