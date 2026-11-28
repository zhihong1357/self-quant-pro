"""PR #30 red-team regression tests (P1), originally authored by Model B at 294219e.

Verifies that a blind replication card whose `max_knowable_time` is in the right month
(`2026-11`) but earlier than the study's hardcoded `CUTOFF` (`2026-11-18T00:00Z`) is
refused both statically at gate (`trials.problems`) and before `started.json` / `used.json`
at runtime (`TrialRefused`), while exact `CUTOFF` runs cleanly to `"一致"`. Also pins
`COMPARATOR_SPECS["btc_eth_001"].min_max_knowable_time == btc_eth_001.CUTOFF`.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import test_blind_replication as tb
import test_btc_eth_001_rehearsal as rh
from sqp.data.pit import approval_used_key
from sqp.research import blind, run, trials
from sqp.research.studies import btc_eth_001
from sqp.storage import LocalStore

NULL_REF = {
    "beta_eth": 0.0,
    "se_eth": 0.04,
    "obs_eth": 1414,
    "beta_sol": 0.0,
    "se_sol": 0.05,
    "obs_sol": 1414,
    "beta_h": 0.0,
    "se_h": 0.03,
    "obs_h": 2158,
    "supported": False,
    "boot_p": 0.50,
}


@pytest.fixture(scope="module")
def lake(tmp_path_factory: pytest.TempPathFactory) -> Path:
    base = tmp_path_factory.mktemp("p1_lake")
    rh._write_monthly_lake(base / "lake", rh._generate_hourly_table(seed=12345))
    return base / "lake"


def _blind_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lake: Path, max_kt: str):
    ref_bytes = tb._synthetic_ref_bytes(**NULL_REF)
    repo = rh._setup_real_study_repo(tmp_path, monkeypatch, ref_bytes)
    store = LocalStore(tmp_path / "store")
    shutil.copytree(lake, store.root, dirs_exist_ok=True)
    ref = blind.manifest_entry(
        lambda p: (repo / p).read_text(), "myquant", tb.INHERITED_SPEC["path"]
    )
    assert ref is not None
    store.put(blind.raw_cache_key(ref), ref_bytes)
    seq = tb._append_blind_pair(repo, max_kt=max_kt)
    return repo, store, seq


def test_p1_spec_cutoff_matches_study_constant() -> None:
    assert blind.COMPARATOR_SPECS["btc_eth_001"].min_max_knowable_time == btc_eth_001.CUTOFF


def test_p1_early_max_knowable_time_refused_at_gate_and_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lake: Path
) -> None:
    early = "2026-11-10T00:00:00Z"  # same month as required_end_month, earlier than CUTOFF
    assert early[:7] == btc_eth_001.CUTOFF.strftime("%Y-%m")
    repo, store, seq = _blind_run(tmp_path, monkeypatch, lake, early)

    # Gate layer (`trials.problems`) refuses the card before merge.
    problems = trials.problems(
        (repo / trials.TRIALS).read_text("utf-8"),
        lambda p: (repo / p).read_text("utf-8") if (repo / p).is_file() else None,
        strict={"T-0001"},
        read_bytes=lambda p: (repo / p).read_bytes() if (repo / p).is_file() else None,
    )
    assert any("早于研究读取截止" in m for m in problems)

    # Runtime preflight refuses before started.json or approval consumption.
    with pytest.raises(run.TrialRefused, match="早于研究读取截止"):
        run.run_trial(repo, store, "T-0001", isolation="subprocess")
    assert not store.exists(run.started_key("T-0001"))
    assert not store.exists(approval_used_key(seq))


def test_p1_control_exact_cutoff_is_consistent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lake: Path
) -> None:
    exact = btc_eth_001.CUTOFF.strftime("%Y-%m-%dT%H:%M:%SZ")  # 2026-11-18T00:00:00Z
    repo, store, seq = _blind_run(tmp_path, monkeypatch, lake, exact)
    done = run.run_trial(repo, store, "T-0001", isolation="subprocess")
    assert "判定：一致" in done.lines
    assert store.exists(approval_used_key(seq))
