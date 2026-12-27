"""Tests for production protocol verdict (`verdict.py`, Decisions 0038, 0039, 0041 & 0043)."""

from __future__ import annotations

import inspect
import json
import math
import multiprocessing
import os
import random
import tempfile
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from sqp import config, ledger
from sqp.checks import code as code_check
from sqp.research import calendar, calibration, engine, studies, trials, verdict
from sqp.storage import ObjectExists, Store

_REPO_ROOT = Path(__file__).resolve().parents[1]
_REAL_PROTOCOL = _REPO_ROOT / config.PROTOCOL_PATH
_FAKE_RF_HASH = "a" * 64


class _MemoryStore(Store):
    """Lightweight in-memory Store for fast unit & 2,000-rep FWER regressions."""

    def __init__(self) -> None:
        self._data: dict[str, bytes] = {}

    def exists(self, key: str) -> bool:
        return key in self._data

    def get(self, key: str) -> bytes:
        return self._data[key]

    def put(self, key: str, data: bytes, *, content_type: str = "application/octet-stream") -> None:
        if key in self._data:
            raise ObjectExists(key)
        self._data[key] = data

    def keys(self, prefix: str = "") -> list[str]:
        return sorted(k for k in self._data if k.startswith(prefix))

    def sizes(self, prefix: str = "") -> dict[str, int]:
        return {k: len(v) for k, v in self._data.items() if k.startswith(prefix)}


def _wilson_upper(k: int, n: int, z: float = 1.959963984540054) -> float:
    p = k / n
    denom = 1.0 + (z * z) / n
    center = (p + (z * z) / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * n)) / n)) / denom
    return min(1.0, center + half)


_U2_CONF_DATES = list(
    calendar.expected_segment_dates("nyse_trading_days", date(2016, 1, 1), date(2023, 12, 31))
)
_U2_CONF_MONTHLY = list(
    calendar.expected_segment_dates(
        "nyse_trading_days", date(2016, 1, 1), date(2023, 12, 31), "monthly"
    )
)
_U1_EXP_DATES = list(
    calendar.expected_segment_dates("crypto_utc_daily", date(2019, 12, 1), date(2024, 1, 31))
)


def _write_temp_repo(
    root: Path,
    *,
    protocol_text: str | None = None,
    universe_id: str = "U2",
    domain: str = "tradfi",
    inherited_by_domain: dict[str, int] | None = None,
    hypothesis_id: str = "H-9001",
    extra_hypotheses: list[str] | None = None,
    family: str = "tradfi.clean-test",
    status: str = "registered",
    segments_planned: list[str] | None = None,
    registered_at: str = "2026-12-01",
    mechanism_exception: str | None = None,
    card_t_stat: float = 3.0,
    card_dsr: float = 0.95,
    card_pbo: float = 0.10,
    card_cost_mult: float = 2.0,
    ledger_trials: list[dict] | None = None,
    families_burned: list[str] | None = None,
    vault_burned: list[str] | None = None,
    burned_through: str = "2026-11-19",
    planned_forward_start_date: str | None = None,
    planned_forward_end_date: str | None = None,
    precommitted_clock_decision: str | None = None,
) -> Path:
    """Create a minimal valid registry tree under `root` for isolated verdict testing."""
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "registry/universes").mkdir(parents=True, exist_ok=True)
    (root / "registry/hypotheses").mkdir(parents=True, exist_ok=True)
    (root / "registry/inherited").mkdir(parents=True, exist_ok=True)
    (root / "registry/ledger").mkdir(parents=True, exist_ok=True)

    proto = protocol_text if protocol_text is not None else _REAL_PROTOCOL.read_text("utf-8")
    (root / "config/protocol.toml").write_text(proto, encoding="utf-8")

    # Universe card
    if (
        universe_id == "U2"
        and domain == "tradfi"
        and families_burned is None
        and vault_burned is None
    ):
        (root / "registry/universes/U2.toml").write_text(
            (_REPO_ROOT / "registry/universes/U2.toml").read_text("utf-8"), encoding="utf-8"
        )
    else:
        fb = json.dumps(families_burned or [])
        vb = json.dumps(vault_burned or [])
        cal_id = "crypto_utc_daily" if domain == "crypto" else "nyse_trading_days"
        (root / f"registry/universes/{universe_id}.toml").write_text(
            f'id = "{universe_id}"\n'
            f'name = "Test Universe"\n'
            f'domain = "{domain}"\n'
            f'scope = "test"\n'
            f"created = 2026-11-29\n"
            f"[segments.exploration]\nstart = 1993-01-29\nend = 2015-12-31\n"
            f"[segments.confirmation]\nstart = 2016-01-01\nend = 2023-12-31\n"
            f"[segments.vault]\nstart = 2024-01-01\nend = 2026-11-30\n"
            f"[segments.forward]\nstart = 2026-12-01\n"
            f"[exposure]\nfamilies_burned = {fb}\nvault_burned = {vb}\n"
            f"burned_through = {burned_through}\n"
            f'[calendar]\nid = "{cal_id}"\n'
            f'[risk_free]\nseries_id = "us_treasury_3m_cmt"\n'
            f'dataset = "datasets/us-treasury/ust-par-yield-curve/v1"\n'
            f'column = "3 Mo"\nday_count = 365.0\nmax_staleness_days = 10\n',
            encoding="utf-8",
        )

    # Inherited trials
    if inherited_by_domain is None:
        (root / "registry/inherited/trials.json").write_text(
            (_REPO_ROOT / "registry/inherited/trials.json").read_text("utf-8"), encoding="utf-8"
        )
    else:
        payload = {
            "summary": {"counted_by_domain": inherited_by_domain, "families": {}},
            "records": [],
        }
        (root / "registry/inherited/trials.json").write_text(
            json.dumps(payload),
            encoding="utf-8",
        )

    # Hypothesis cards
    segs = segments_planned if segments_planned is not None else ["confirmation"]
    for hid in [hypothesis_id, *(extra_hypotheses or [])]:
        lines = [
            f'id = "{hid}"',
            'title = "Synthetic test hypothesis"',
            f'family = "{family}"',
            f'universe = "{universe_id}"',
            f'status = "{status}"',
            "created = 2026-12-01",
            'mechanism = "test mechanism"',
            'predictions = ["positive excess return"]',
            'falsification = "non-positive return"',
        ]
        if status != "draft":
            lines.extend(
                [
                    "[registration]",
                    f"registered_at = {registered_at}",
                    f"segments = {json.dumps(segs)}",
                    "min_effect_sharpe = 1.0",
                    'test_plan = "test"',
                    'literature_exposure = "none"',
                ]
            )
            if mechanism_exception is not None:
                lines.append(f'mechanism_exception = "{mechanism_exception}"')
            if planned_forward_start_date is not None:
                lines.append(f"planned_forward_start_date = {planned_forward_start_date}")
            if planned_forward_end_date is not None:
                lines.append(f"planned_forward_end_date = {planned_forward_end_date}")
            if precommitted_clock_decision is not None:
                lines.append(f'precommitted_clock_decision = "{precommitted_clock_decision}"')
            lines.extend(
                [
                    "[thresholds]",
                    f"t_stat = {card_t_stat}",
                    f"deflated_sharpe = {card_dsr}",
                    f"pbo = {card_pbo}",
                    f"cost_multiplier = {card_cost_mult}",
                ]
            )
        (root / f"registry/hypotheses/{hid}.toml").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )

    # Trials ledger with real hash chain
    entries = (
        ledger_trials
        if ledger_trials is not None
        else [
            {
                "type": "trial",
                "hypothesis": hypothesis_id,
                "study": "test_study",
                "segment": "confirmation",
                "params": {},
                "note": "test trial",
            }
        ]
    )
    ledger_path = root / "registry/ledger/trials.jsonl"
    ledger_path.write_text("", encoding="utf-8")
    for entry in entries:
        ledger.append(ledger_path, entry)

    return root


def _record_peer_completed(
    repo: Path,
    store: Store,
    tid: str,
    series: list[float] | None,
    *,
    return_dates: list[date] | None = None,
) -> None:
    """Write a valid `ledger/trials/<T>.completed.json` entry into `store` matching git ledger."""
    parsed = {t.id: t for t in trials.parse((repo / trials.TRIALS).read_text("utf-8"))}
    card = parsed[tid]
    doc: dict[str, object] = {
        "trial": tid,
        "card_hash": card.record["hash"],
        "code_commit": "0" * 40,
        "at": "2026-12-03T00:00:00Z",
        "adjudicated_at": "2026-12-03T00:00:00.000000Z",
        "returns_sha256": None if series is None else verdict.canonical_series_sha256(series),
        "sample_periods": None if series is None else len(series),
    }
    if return_dates is not None:
        doc["return_dates_sha256"] = verdict.canonical_dates_sha256(return_dates)
    store.put(verdict.completed_key(tid), ledger.canonical(doc))


def _series_with_target_t_hac(
    *,
    n: int,
    periods_per_year: float,
    phi: float,
    target_t_hac: float,
    seed: int,
    lag: int = 1,
    ewc_nu: int | None = 12,
    wave_amplitude: float = 0.0,
    wave_cycles: float = 1.3,
) -> list[float]:
    """Build synthetic series with controlled AR(lag) autocorrelation and exact target `t_hac`."""
    rng = random.Random(seed)
    innov = math.sqrt(max(1e-12, 1.0 - phi * phi))
    raw = [rng.gauss(0.0, 1.0) for _ in range(lag)]
    for i in range(lag, n):
        raw.append(phi * raw[i - lag] + innov * rng.gauss(0.0, 1.0))
    if wave_amplitude:
        raw = [
            v + wave_amplitude * math.sin(2.0 * math.pi * wave_cycles * t / n)
            for t, v in enumerate(raw)
        ]
    m = sum(raw) / n
    centered = [v - m for v in raw]
    sd = math.sqrt(sum(c * c for c in centered) / (n - 1))
    base = [c / sd for c in centered]

    lo, hi = 0.0, 1.0
    for _ in range(45):
        mid = 0.5 * (lo + hi)
        cand = [b + mid for b in base]
        ev = calibration.evaluate_return_series(
            cand, periods_per_year=periods_per_year, trials=1, ewc_nu=ewc_nu
        )
        if ev.t_stat_hac < target_t_hac:
            lo = mid
        else:
            hi = mid
    return [b + 0.5 * (lo + hi) for b in base]


def _generate_lag2_ar_null(n: int, *, phi: float, rng: random.Random) -> list[float]:
    """Generate zero-mean lag-2 AR noise: x_t = phi * x_{t-2} + sqrt(1 - phi^2) * e_t."""
    period_vol = 0.01
    innov = math.sqrt(1.0 - phi * phi) * period_vol
    out = [rng.gauss(0.0, period_vol), rng.gauss(0.0, period_vol)]
    for i in range(2, n):
        out.append(phi * out[i - 2] + rng.gauss(0.0, innov))
    return out


def _generate_slow_drift_null(
    n: int, *, weight: float, rng: random.Random, phi: float = 0.99, burn: int = 500
) -> list[float]:
    """Zero-mean slow regime drift: sqrt(1-w)*e_t + sqrt(w)*z_t with z_t = 0.99*z_{t-1} + eta."""
    period_vol = 0.01
    eta_sd = math.sqrt(1.0 - phi * phi)
    z = rng.gauss(0.0, 1.0)
    for _ in range(burn):
        z = phi * z + rng.gauss(0.0, eta_sd)
    a = math.sqrt(1.0 - weight)
    b = math.sqrt(weight)
    out: list[float] = []
    for _ in range(n):
        z = phi * z + rng.gauss(0.0, eta_sd)
        out.append((a * rng.gauss(0.0, 1.0) + b * z) * period_vol)
    return out


def _fwer_worker_chunk(args: tuple[int, int, int, str, str]) -> tuple[int, int, int, int]:
    """Run deterministic U2 mechanism-tier pure-noise replications via production verdict."""
    start_idx, count, base_seed, noise_kind, temp_repo_str = args
    temp_repo = Path(temp_repo_str)
    u2_dates = _U2_CONF_DATES
    periods = len(u2_dates)
    assert periods == 2012
    ppy = 252.0
    m_trials = 5
    sqrt_rho = math.sqrt(0.50)
    sqrt_1mr = math.sqrt(0.50)
    zero_exp = [0.0] * periods
    parsed = {t.id: t for t in trials.parse((temp_repo / trials.TRIALS).read_text("utf-8"))}

    hits = 0
    mech_applied_count = 0
    mech_denied_count = 0

    for offset in range(count):
        rep_idx = start_idx + offset
        rng = random.Random(base_seed + rep_idx * 1009)
        if noise_kind == "ar1_pos":
            common = calibration.generate_null_returns(periods, regime="ar1_pos", rng=rng)
            family = [
                [
                    sqrt_rho * c + sqrt_1mr * u
                    for c, u in zip(
                        common,
                        calibration.generate_null_returns(periods, regime="ar1_pos", rng=rng),
                        strict=True,
                    )
                ]
                for _ in range(m_trials)
            ]
        elif noise_kind == "lag2_ar_050":
            common = _generate_lag2_ar_null(periods, phi=0.50, rng=rng)
            family = [
                [
                    sqrt_rho * c + sqrt_1mr * u
                    for c, u in zip(
                        common,
                        _generate_lag2_ar_null(periods, phi=0.50, rng=rng),
                        strict=True,
                    )
                ]
                for _ in range(m_trials)
            ]
        elif noise_kind == "slow_drift_050":
            common = _generate_slow_drift_null(periods, weight=0.005, rng=rng)
            family = [
                [
                    sqrt_rho * c + sqrt_1mr * u
                    for c, u in zip(
                        common,
                        _generate_slow_drift_null(periods, weight=0.005, rng=rng),
                        strict=True,
                    )
                ]
                for _ in range(m_trials)
            ]
        else:
            raise ValueError(f"unknown noise_kind={noise_kind!r}")

        best_idx = 0
        best_sr = -math.inf
        for i, series in enumerate(family):
            mean_s = sum(series) / periods
            var_s = sum((v - mean_s) ** 2 for v in series) / (periods - 1)
            sr = mean_s / math.sqrt(var_s) if var_s > 0.0 else -math.inf
            if sr > best_sr:
                best_sr = sr
                best_idx = i

        cand = family[best_idx]
        peers = [family[j] for j in range(m_trials) if j != best_idx]
        # Exercise real E2 store-ledger peer multiset binding on every single replication!
        mem = _MemoryStore()
        for peer_idx, p_series in enumerate(peers, start=1):
            ptid = f"T-{peer_idx:04d}"
            mem.put(
                verdict.completed_key(ptid),
                ledger.canonical(
                    {
                        "trial": ptid,
                        "card_hash": parsed[ptid].record["hash"],
                        "returns_sha256": verdict.canonical_series_sha256(p_series),
                        "sample_periods": periods,
                    }
                ),
            )
        res = verdict.adjudicate_protocol(
            cand,
            trial_id="T-0005",
            store=mem,
            return_dates=u2_dates,
            hypothesis_id="H-9005",
            segment="confirmation",
            periods_per_year=ppy,
            return_basis="self_financing_long_short",
            peer_return_series=peers,
            missing_series_trials=0,
            stressed_cost_returns=cand,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            pbo=0.0,
            net_exposures=zero_exp,
            protocol_path=_REAL_PROTOCOL,
            repo_root=temp_repo,
        )
        if res.mechanism_exception_applied:
            mech_applied_count += 1
        elif res.mechanism_exception_denied_reason is not None:
            mech_denied_count += 1
        if res.passed:
            hits += 1

    return hits, mech_applied_count, mech_denied_count, count


def _run_parallel_fwer(
    *, total_reps: int, base_seed: int, noise_kind: str
) -> tuple[int, int, int, int]:
    workers = max(1, min(4, os.cpu_count() or 1))
    base_chunk = total_reps // workers
    rem = total_reps % workers
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_repo = _write_temp_repo(
            Path(tmpdir),
            universe_id="U2",
            domain="tradfi",
            # Stress-test hardest 0-inherited-trial boundary (stricter than real U2's 10 inherited).
            inherited_by_domain={"tradfi": 0},
            hypothesis_id="H-9001",
            extra_hypotheses=["H-9002", "H-9003", "H-9004", "H-9005"],
            status="registered",
            mechanism_exception="g4_fwer_regression_mech",
            card_t_stat=2.85,
            ledger_trials=[
                {
                    "type": "trial",
                    "hypothesis": f"H-900{i}",
                    "study": "fwer_regression",
                    "segment": "confirmation",
                    "params": {},
                    "note": f"regression peer {i}",
                }
                for i in range(1, 6)
            ],
        )
        tasks: list[tuple[int, int, int, str, str]] = []
        cursor = 0
        for idx in range(workers):
            chunk = base_chunk + (1 if idx < rem else 0)
            if chunk > 0:
                tasks.append((cursor, chunk, base_seed, noise_kind, str(tmp_repo)))
                cursor += chunk

        if workers > 1 and len(tasks) > 1:
            mp_ctx = multiprocessing.get_context("spawn")
            with ProcessPoolExecutor(max_workers=workers, mp_context=mp_ctx) as pool:
                parts = list(pool.map(_fwer_worker_chunk, tasks))
        else:
            parts = [_fwer_worker_chunk(t) for t in tasks]

    hits = sum(p[0] for p in parts)
    mech_applied = sum(p[1] for p in parts)
    mech_denied = sum(p[2] for p in parts)
    n_total = sum(p[3] for p in parts)
    return hits, mech_applied, mech_denied, n_total


def test_load_protocol_spec_reads_frozen_file_and_fails_closed(tmp_path: Path) -> None:
    spec = verdict.load_protocol_spec()
    assert spec.statistic_basis == "bartlett_ewc_floor_hac"
    assert spec.t_stat == pytest.approx(3.0)
    assert spec.t_stat_with_mechanism == pytest.approx(2.85)
    assert spec.mechanism_exception_max_lag1_autocorr == pytest.approx(0.30)
    assert spec.mechanism_exception_max_long_run_ratio == pytest.approx(2.0)
    assert spec.mechanism_exception_lrr_bartlett_lags == 20
    assert spec.ewc_long_run_variance_nu == 12
    assert spec.mechanism_exception_max_ewc_lrr == pytest.approx(2.0)
    assert spec.deflated_sharpe == pytest.approx(0.95)
    assert spec.drop_best_periods == 2
    assert spec.min_positive_quarters == 3
    assert spec.nominal_fwer_cap == pytest.approx(0.05)
    assert spec.min_evaluation_periods == 52
    assert spec.require_exact_trading_calendar is True
    assert spec.max_self_financing_abs_net_exposure == pytest.approx(0.01)
    assert spec.allowed_return_bases == ("excess_over_risk_free", "self_financing_long_short")
    assert spec.segments == ("exploration", "confirmation", "vault", "forward")
    assert spec.effective_trials_method == "mc_max_equivalent_bldp"
    assert spec.mc_draws == 4000
    assert spec.confidence_z == pytest.approx(2.0)
    assert len(spec.protocol_sha256) == 64
    assert spec.forward_t_stat_single_trial == pytest.approx(2.20)
    assert spec.forward_t_stat_multi_trial_tier1 == pytest.approx(2.85)
    assert spec.forward_multi_trial_tier1_max_trials == 3
    assert spec.forward_t_stat_multi_trial_tier2 == pytest.approx(3.00)
    assert spec.forward_ewc_short_window_nu == 6
    assert spec.forward_min_daily_periods_nyse == 252
    assert spec.forward_min_daily_periods_crypto == 365
    assert spec.forward_min_weekly_periods == 52
    assert spec.forward_min_monthly_periods == 52
    assert spec.forward_require_prelocked_window is True
    assert spec.forward_require_single_shot_lock is True
    assert spec.forward_allow_early_graduation is False
    assert spec.forward_count_inherited_historical_trials is False
    assert spec.precommitted_clock_map()["H-0009"].decision_id == "0030"
    assert spec.precommitted_clock_map()["H-0009"].start_date == date(2026, 12, 1)
    assert spec.paper_u2_min_trading_days == 63
    assert spec.paper_u2_min_rebalance_cycles == 6
    assert spec.paper_u1_min_calendar_days == 180
    assert spec.paper_u1_min_rebalance_cycles == 26
    assert spec.paper_hard_fail_t_hac_zero == pytest.approx(-1.645)
    assert spec.paper_warn_t_hac_zero == pytest.approx(-1.28)
    assert spec.paper_hard_drawdown_cap_sigma == pytest.approx(3.5)
    assert spec.paper_require_slippage_ci95_within_budget is True

    raw_text = _REAL_PROTOCOL.read_text(encoding="utf-8")

    # Non-HAC and pre-Gate-D Bartlett-only statistic_basis MUST be refused.
    for replacement in ('"raw"', '"bartlett_hac"'):
        bad_basis = tmp_path / "bad_basis.toml"
        bad_basis.write_text(
            raw_text.replace('"bartlett_ewc_floor_hac"', replacement), encoding="utf-8"
        )
        with pytest.raises(ValueError, match="bartlett_ewc_floor_hac"):
            verdict.load_protocol_spec(bad_basis)

    # Missing required keys MUST fail closed (no silent hardcoded fallback).
    for needle, key_name in [
        ("mechanism_exception_max_lag1_autocorr = 0.30", "mechanism_exception_max_lag1_autocorr"),
        ("mechanism_exception_max_long_run_ratio = 2.0", "mechanism_exception_max_long_run_ratio"),
        ("mechanism_exception_lrr_bartlett_lags = 20", "mechanism_exception_lrr_bartlett_lags"),
        ("ewc_long_run_variance_nu = 12", "ewc_long_run_variance_nu"),
        ("mechanism_exception_max_ewc_lrr = 2.0", "mechanism_exception_max_ewc_lrr"),
        ("min_evaluation_periods = 52", "min_evaluation_periods"),
        ("require_exact_trading_calendar = true", "require_exact_trading_calendar"),
        ("max_self_financing_abs_net_exposure = 0.01", "max_self_financing_abs_net_exposure"),
        (
            'allowed_return_bases = ["excess_over_risk_free", "self_financing_long_short"]',
            "allowed_return_bases",
        ),
        ("ewc_short_window_nu = 6", "ewc_short_window_nu"),
        ("u2_min_trading_days = 63", "u2_min_trading_days"),
    ]:
        missing_file = tmp_path / f"missing_{key_name}.toml"
        missing_file.write_text(raw_text.replace(needle, ""), encoding="utf-8")
        with pytest.raises(ValueError, match=key_name):
            verdict.load_protocol_spec(missing_file)

    # Out-of-range Gate D / Gate E / Decision 0058 parameters MUST fail closed.
    for needle, bad, key_name in [
        (
            "ewc_long_run_variance_nu = 12",
            "ewc_long_run_variance_nu = 3",
            "ewc_long_run_variance_nu",
        ),
        (
            "ewc_long_run_variance_nu = 12",
            "ewc_long_run_variance_nu = 12.0",
            "ewc_long_run_variance_nu",
        ),
        (
            "mechanism_exception_max_ewc_lrr = 2.0",
            "mechanism_exception_max_ewc_lrr = 1.0",
            "mechanism_exception_max_ewc_lrr",
        ),
        ("t_stat_with_mechanism = 2.85", "t_stat_with_mechanism = 3.10", "t_stat_with_mechanism"),
        (
            "require_exact_trading_calendar = true",
            "require_exact_trading_calendar = false",
            "require_exact_trading_calendar",
        ),
        (
            "max_self_financing_abs_net_exposure = 0.01",
            "max_self_financing_abs_net_exposure = 0.10",
            "max_self_financing_abs_net_exposure",
        ),
        ("t_stat_single_trial = 2.20", "t_stat_single_trial = 2.90", "t_stat_single_trial"),
        ("ewc_short_window_nu = 6", "ewc_short_window_nu = 12", "ewc_short_window_nu"),
        ("min_daily_periods_nyse = 252", "min_daily_periods_nyse = 126", "min_daily_periods_nyse"),
        (
            "min_daily_periods_crypto = 365",
            "min_daily_periods_crypto = 180",
            "min_daily_periods_crypto",
        ),
        (
            "allow_early_graduation = false",
            "allow_early_graduation = true",
            "allow_early_graduation",
        ),
        (
            "require_prelocked_window = true",
            "require_prelocked_window = false",
            "require_prelocked_window",
        ),
        (
            "require_single_shot_lock = true",
            "require_single_shot_lock = false",
            "require_single_shot_lock",
        ),
        ("hard_fail_t_hac_zero = -1.645", "hard_fail_t_hac_zero = -1.0", "hard_fail_t_hac_zero"),
        (
            "require_slippage_ci95_within_budget = true",
            "require_slippage_ci95_within_budget = false",
            "require_slippage_ci95_within_budget",
        ),
    ]:
        bad_file = tmp_path / f"bad_{key_name}.toml"
        bad_file.write_text(raw_text.replace(needle, bad), encoding="utf-8")
        with pytest.raises(ValueError, match=key_name):
            verdict.load_protocol_spec(bad_file)

    # Re-introducing obsolete temporary gap/slack keys MUST be refused (Gate E1).
    obsolete_file = tmp_path / "obsolete_gap.toml"
    obsolete_file.write_text(
        raw_text.replace(
            "require_exact_trading_calendar = true",
            "require_exact_trading_calendar = true\nmax_calendar_gap_days_floor = 14",
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="max_calendar_gap_days_floor"):
        verdict.load_protocol_spec(obsolete_file)

    # Editing a file in-place immediately updates spec & hash.
    live_file = tmp_path / "live_protocol.toml"
    live_file.write_text(raw_text, encoding="utf-8")
    spec1 = verdict.load_protocol_spec(live_file)
    live_file.write_text(raw_text.replace("t_stat = 3.0", "t_stat = 3.4"), encoding="utf-8")
    spec2 = verdict.load_protocol_spec(live_file)
    assert spec2.t_stat == pytest.approx(3.4)
    assert spec2.protocol_sha256 != spec1.protocol_sha256


def test_b3_zero_spec_injection_follows_file_and_blocks_prod_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B3: no ProtocolSpec/mc_seed/ad-hoc threshold params; file edits flip verdict; prod guard."""
    sig = inspect.signature(verdict.adjudicate_protocol)
    forbidden_params = {
        "protocol",
        "mc_seed",
        "mechanism_exception",
        "inherited_trials",
        "card_t_stat_threshold",
        "card_dsr_threshold",
        "card_pbo_threshold",
    }
    assert forbidden_params.isdisjoint(sig.parameters)
    # Critical inputs must have NO default values.
    for required_kw in (
        "trial_id",
        "store",
        "return_dates",
        "hypothesis_id",
        "segment",
        "periods_per_year",
        "return_basis",
        "peer_return_series",
        "missing_series_trials",
        "stressed_cost_returns",
        "stressed_cost_multiplier",
        "param_perturbation_sign_preserved",
    ):
        assert sig.parameters[required_kw].default is inspect.Parameter.empty

    raw_text = _REAL_PROTOCOL.read_text(encoding="utf-8")
    dates = _U2_CONF_DATES
    n = len(dates)
    zeros = [0.0] * n

    repo_default = _write_temp_repo(
        tmp_path / "repo_default",
        inherited_by_domain={"tradfi": 0},
        card_t_stat=3.0,
    )
    series = _series_with_target_t_hac(
        n=n, periods_per_year=252.0, phi=0.0, target_t_hac=3.20, seed=101
    )
    store = _MemoryStore()
    res_default = verdict.adjudicate_protocol(
        series,
        trial_id="T-0001",
        store=store,
        return_dates=dates,
        hypothesis_id="H-9001",
        segment="confirmation",
        periods_per_year=252.0,
        return_basis="self_financing_long_short",
        peer_return_series=(),
        missing_series_trials=0,
        stressed_cost_returns=series,
        stressed_cost_multiplier=2.0,
        param_perturbation_sign_preserved=True,
        net_exposures=zeros,
        repo_root=repo_default,
    )
    assert res_default.passed
    assert res_default.verdict == "通过"
    assert res_default.verdict in studies.VERDICTS
    # E5: no self-reported in-process trust booleans; full cryptographic hashes recorded.
    d = res_default.to_dict()
    assert "uses_official_repo_protocol" not in d
    assert "uses_official_repo_registry" not in d
    for hkey in (
        "protocol_sha256",
        "hypothesis_card_sha256",
        "universe_card_sha256",
        "inherited_trials_sha256",
        "trials_ledger_sha256",
        "returns_sha256",
        "return_dates_sha256",
        "stressed_cost_returns_sha256",
        "net_exposures_sha256",
        "adjudication_inputs_sha256",
    ):
        assert isinstance(d[hkey], str) and len(str(d[hkey])) == 64

    # Raise t_stat in protocol.toml to 3.5 (with matching stricter card) -> same series MUST fail!
    stricter_proto = raw_text.replace("t_stat = 3.0", "t_stat = 3.5")
    repo_strict = _write_temp_repo(
        tmp_path / "repo_strict",
        protocol_text=stricter_proto,
        inherited_by_domain={"tradfi": 0},
        card_t_stat=3.5,
    )
    res_strict = verdict.adjudicate_protocol(
        series,
        trial_id="T-0001",
        store=store,
        return_dates=dates,
        hypothesis_id="H-9001",
        segment="confirmation",
        periods_per_year=252.0,
        return_basis="self_financing_long_short",
        peer_return_series=(),
        missing_series_trials=0,
        stressed_cost_returns=series,
        stressed_cost_multiplier=2.0,
        param_perturbation_sign_preserved=True,
        net_exposures=zeros,
        repo_root=repo_strict,
    )
    assert not res_strict.passed
    assert res_strict.effective_t_threshold == pytest.approx(3.5)
    assert res_strict.protocol_sha256 != res_default.protocol_sha256
    assert "t_stat_hac" in res_strict.failed_gates

    # Production GitHub Actions runtime guard blocks protocol_path & repo_root overrides.
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    with pytest.raises(ValueError, match="生产环境不允许覆盖"):
        verdict.adjudicate_protocol(
            series,
            trial_id="T-0001",
            store=store,
            return_dates=dates,
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            net_exposures=zeros,
            repo_root=repo_default,
        )
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)

    # Static governance check (`checks/code.py`) catches override kwargs / aliases in src/.
    bad_src = (
        "from sqp.research.verdict import adjudicate_protocol as adj\n"
        "adj(r, protocol_path=p)\n"
        "verdict.adjudicate_protocol(r, repo_root=rr)\n"
        "verdict.adjudicate_protocol(r, **extra)\n"
    )
    violations = code_check._verdict_override_violations("src/sqp/research/run.py", bad_src)
    assert len(violations) == 3
    assert all(v.rule == "verdict-override" for v in violations)
    assert code_check._verdict_override_violations("tests/test_verdict.py", bad_src) == []


def test_b1_condition_c_lag1_and_high_order_lrr20_block_mechanism_exception(
    tmp_path: Path,
) -> None:
    """B1 + Condition C + Gate D: lag-1 > 0.30 OR LRR(20) > 2.0 blocks `t >= 2.85`."""
    dates = _U2_CONF_DATES
    n = len(dates)
    zeros = [0.0] * n
    repo = _write_temp_repo(
        tmp_path / "repo_mech",
        inherited_by_domain={"tradfi": 0},
        mechanism_exception="structural_carry_mechanism",
        card_t_stat=2.85,
    )
    store = _MemoryStore()

    def _adj(series: list[float], **extra: object) -> verdict.ProtocolVerdict:
        return verdict.adjudicate_protocol(
            series,
            trial_id="T-0001",
            store=store,
            return_dates=dates,
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            net_exposures=zeros,
            repo_root=repo,
            **extra,
        )

    # 1) Mild AR(1) phi=0.15 (lag-1 <= 0.30, LRR(20) <= 2.0, LRR_EWC(12) <= 2.0):
    #    effective t_hac ≈ 2.92 PASSES 2.85; ≈ 2.75 FAILS 2.85.
    mild_ar = _series_with_target_t_hac(
        n=n, periods_per_year=252.0, phi=0.15, target_t_hac=2.92, seed=202
    )
    assert verdict.sample_lag1_autocorr(mild_ar) <= 0.30
    assert engine.long_run_ratio(mild_ar, 20) <= 2.0
    assert engine.ewc_long_run_ratio(mild_ar, 12) <= 2.0
    res_mild = _adj(mild_ar)
    assert res_mild.passed
    assert res_mild.mechanism_exception_applied
    assert res_mild.effective_t_threshold == pytest.approx(2.85)
    assert res_mild.long_run_ratio_check_lags == 20
    assert res_mild.ewc_long_run_variance_nu == 12
    assert res_mild.evaluation.t_stat_hac == pytest.approx(2.92, abs=1e-6)

    mild_ar_low = _series_with_target_t_hac(
        n=n, periods_per_year=252.0, phi=0.15, target_t_hac=2.75, seed=202
    )
    res_mild_low = _adj(mild_ar_low)
    assert res_mild_low.mechanism_exception_applied
    assert not res_mild_low.passed
    assert "t_stat_hac" in res_mild_low.failed_gates

    # 2) Strong lag-1 AR(1) phi=0.45 with t_hac ≈ 2.92 -> DENIED by lag-1 (> 0.30).
    strong_ar1 = _series_with_target_t_hac(
        n=n, periods_per_year=252.0, phi=0.45, target_t_hac=2.92, seed=303
    )
    assert verdict.sample_lag1_autocorr(strong_ar1) > 0.30
    res_ar1_fail = _adj(strong_ar1)
    assert not res_ar1_fail.passed
    assert not res_ar1_fail.mechanism_exception_applied
    assert res_ar1_fail.effective_t_threshold == pytest.approx(3.0)
    assert res_ar1_fail.mechanism_exception_denied_reason is not None
    assert "滞后 1 阶" in res_ar1_fail.mechanism_exception_denied_reason

    # 3) B1 adversarial lag-2 AR (`x_t = 0.50 * x_{t-2} + e`): lag-1 ≈ 0 <= 0.30, LRR(20) > 2.0!
    lag2_ar = _series_with_target_t_hac(
        n=n, periods_per_year=252.0, phi=0.50, target_t_hac=2.92, seed=606, lag=2
    )
    assert abs(verdict.sample_lag1_autocorr(lag2_ar)) < 0.15
    assert engine.long_run_ratio(lag2_ar, 20) > 2.0
    res_lag2_blocked = _adj(lag2_ar)
    assert not res_lag2_blocked.passed
    assert not res_lag2_blocked.mechanism_exception_applied
    assert res_lag2_blocked.effective_t_threshold == pytest.approx(3.0)
    assert res_lag2_blocked.mechanism_exception_denied_reason is not None
    assert "LRR(20)" in res_lag2_blocked.mechanism_exception_denied_reason
    assert "t_stat_hac" in res_lag2_blocked.failed_gates

    # Same lag-2 AR series with t_hac ≈ 3.35 still passes default 3.0 tier!
    lag2_ar_pass = _series_with_target_t_hac(
        n=n, periods_per_year=252.0, phi=0.50, target_t_hac=3.35, seed=606, lag=2
    )
    res_lag2_pass = _adj(lag2_ar_pass)
    assert res_lag2_pass.passed
    assert not res_lag2_pass.mechanism_exception_applied
    assert res_lag2_pass.effective_t_threshold == pytest.approx(3.0)

    # Tightening LRR threshold in protocol.toml directly flips mild_ar!
    raw_text = _REAL_PROTOCOL.read_text(encoding="utf-8")
    tight_lrr_proto = tmp_path / "tight_lrr.toml"
    tight_lrr_proto.write_text(
        raw_text.replace(
            "mechanism_exception_max_long_run_ratio = 2.0",
            "mechanism_exception_max_long_run_ratio = 1.05",
        ),
        encoding="utf-8",
    )
    if engine.long_run_ratio(mild_ar, 20) > 1.05:
        res_tight_lrr = _adj(mild_ar, protocol_path=tight_lrr_proto)
        assert not res_tight_lrr.mechanism_exception_applied
        assert res_tight_lrr.effective_t_threshold == pytest.approx(3.0)


def test_gate_d_slow_drift_invisible_to_bartlett_is_denied_and_deflated_by_ewc(
    tmp_path: Path,
) -> None:
    """Gate D (Decision 0041): slow low-frequency drift with lag-1 <= 0.30 and LRR(20) <= 2.0
    but LRR_EWC(12) > 2.0 MUST be denied the 2.85 tier AND deflated via the EWC floor."""
    dates = _U2_CONF_DATES
    n = len(dates)
    zeros = [0.0] * n
    repo = _write_temp_repo(
        tmp_path / "repo_drift",
        inherited_by_domain={"tradfi": 0},
        mechanism_exception="structural_carry_mechanism",
        card_t_stat=2.85,
    )
    store = _MemoryStore()
    drift = _series_with_target_t_hac(
        n=n,
        periods_per_year=252.0,
        phi=0.0,
        target_t_hac=2.95,
        seed=4242,
        wave_amplitude=0.30,
    )
    lag1 = verdict.sample_lag1_autocorr(drift)
    lrr20 = engine.long_run_ratio(drift, 20)
    ewc12 = engine.ewc_long_run_ratio(drift, 12)
    assert lag1 <= 0.30
    assert lrr20 <= 2.0
    assert ewc12 > 2.0

    res = verdict.adjudicate_protocol(
        drift,
        trial_id="T-0001",
        store=store,
        return_dates=dates,
        hypothesis_id="H-9001",
        segment="confirmation",
        periods_per_year=252.0,
        return_basis="self_financing_long_short",
        peer_return_series=(),
        missing_series_trials=0,
        stressed_cost_returns=drift,
        stressed_cost_multiplier=2.0,
        param_perturbation_sign_preserved=True,
        net_exposures=zeros,
        repo_root=repo,
    )
    assert not res.mechanism_exception_applied
    assert res.mechanism_exception_denied_reason is not None
    assert "LRR_EWC(12)" in res.mechanism_exception_denied_reason
    assert "滞后 1 阶" not in res.mechanism_exception_denied_reason
    assert "LRR(20)" not in res.mechanism_exception_denied_reason
    assert res.effective_t_threshold == pytest.approx(3.0)
    assert not res.passed
    assert "t_stat_hac" in res.failed_gates
    assert res.ewc_long_run_ratio == pytest.approx(ewc12)

    ev = res.evaluation
    assert ev.ewc_long_run_ratio == pytest.approx(ewc12)
    assert ev.autocorrelation_factor == pytest.approx(max(ev.bartlett_long_run_ratio, ewc12))
    assert ev.autocorrelation_factor > ev.bartlett_long_run_ratio
    bartlett_only = calibration.evaluate_return_series(drift, periods_per_year=252.0, trials=1)
    assert bartlett_only.ewc_long_run_ratio is None
    assert bartlett_only.t_stat_hac > 3.0 > ev.t_stat_hac
    assert bartlett_only.t_stat_hac == pytest.approx(
        ev.t_stat_hac * math.sqrt(ev.autocorrelation_factor / ev.bartlett_long_run_ratio)
    )

    d = res.to_dict()
    assert d["ewc_long_run_variance_nu"] == 12
    assert d["ewc_long_run_ratio"] == pytest.approx(ewc12, abs=1e-6)
    assert d["bartlett_long_run_ratio"] == pytest.approx(ev.bartlett_long_run_ratio, abs=1e-6)

    raw_text = _REAL_PROTOCOL.read_text(encoding="utf-8")
    loose_ewc = tmp_path / "loose_ewc.toml"
    loose_ewc.write_text(
        raw_text.replace(
            "mechanism_exception_max_ewc_lrr = 2.0",
            f"mechanism_exception_max_ewc_lrr = {ewc12 + 1}",
        ),
        encoding="utf-8",
    )
    res_loose = verdict.adjudicate_protocol(
        drift,
        trial_id="T-0001",
        store=store,
        return_dates=dates,
        hypothesis_id="H-9001",
        segment="confirmation",
        periods_per_year=252.0,
        return_basis="self_financing_long_short",
        peer_return_series=(),
        missing_series_trials=0,
        stressed_cost_returns=drift,
        stressed_cost_multiplier=2.0,
        param_perturbation_sign_preserved=True,
        net_exposures=zeros,
        protocol_path=loose_ewc,
        repo_root=repo,
    )
    assert res_loose.mechanism_exception_applied
    assert res_loose.effective_t_threshold == pytest.approx(2.85)


def test_b2_s1_s3_s4_s5_c1_strict_registry_ledger_window_basis_and_degenerate_peers(
    tmp_path: Path,
) -> None:
    """Comprehensive verification of B2, S1, S3, S4, S5, C1, plus Gate E1/E2/E3/E5 invariants."""
    # 1) Live integration against REAL repo (T-0004 / H-0002, U1, exploration).
    import tomllib

    u1_exp_total = 0
    for item in trials.parse((_REPO_ROOT / trials.TRIALS).read_text(encoding="utf-8")):
        if item.segment != "exploration":
            continue
        hcard = tomllib.loads(
            (_REPO_ROOT / f"registry/hypotheses/{item.hypothesis}.toml").read_text(encoding="utf-8")
        )
        if hcard.get("universe") == "U1":
            u1_exp_total += int(item.record.get("tests", 1))
    assert u1_exp_total >= 8  # T-0003(4) + T-0004(1) + T-0005(1) + T-0006(1) + T-0008(1) + ...
    missing_u1_exp = u1_exp_total - 1

    u1_exp_dates = _U1_EXP_DATES
    u1_series = _series_with_target_t_hac(
        n=len(u1_exp_dates), periods_per_year=365.0, phi=0.0, target_t_hac=4.20, seed=701
    )
    empty_store = _MemoryStore()
    live_res = verdict.adjudicate_protocol(
        u1_series,
        trial_id="T-0004",
        store=empty_store,
        return_dates=u1_exp_dates,
        hypothesis_id="H-0002",
        segment="exploration",
        periods_per_year=365.0,
        return_basis="self_financing_long_short",
        peer_return_series=(),
        missing_series_trials=missing_u1_exp,
        stressed_cost_returns=[x - 0.0001 for x in u1_series],
        stressed_cost_multiplier=2.0,
        param_perturbation_sign_preserved=True,
        pbo=0.05,
        net_exposures=[0.0] * len(u1_exp_dates),
    )
    assert live_res.calendar_id == "crypto_utc_daily"
    assert live_res.evaluation_frequency == "daily"
    assert live_res.inherited_trials == 9
    assert live_res.ledger_segment_trials == u1_exp_total
    assert live_res.effective_trials_total == 9 + live_res.effective_trials_mc + missing_u1_exp
    assert len(live_res.returns_sha256) == 64

    # 2) U2 multi-trial repo (inherited tradfi=10, 5 ledger trials, 3 completed peers + 1 missing).
    u2_dates = _U2_CONF_DATES
    n = len(u2_dates)
    zeros = [0.0] * n
    series = _series_with_target_t_hac(
        n=n, periods_per_year=252.0, phi=0.0, target_t_hac=4.50, seed=505
    )
    rng = random.Random(506)
    peer1 = [0.8 * x + 0.6 * rng.gauss(0.0, 1.0) for x in series]
    peer2 = [rng.gauss(0.0, 1.0) for _ in range(n)]
    flat_peer = [0.007] * n  # S5: degenerate constant non-zero peer

    repo_u2 = _write_temp_repo(
        tmp_path / "repo_u2",
        universe_id="U2",
        domain="tradfi",
        hypothesis_id="H-9001",
        extra_hypotheses=["H-9002", "H-9003", "H-9004", "H-9005"],
        card_pbo=0.08,
        card_cost_mult=2.5,
        ledger_trials=[
            {
                "type": "trial",
                "hypothesis": f"H-900{i}",
                "study": "u2_study",
                "segment": "confirmation",
                "params": {},
                "note": f"trial {i}",
            }
            for i in range(1, 6)
        ],
    )
    store_u2 = _MemoryStore()
    _record_peer_completed(repo_u2, store_u2, "T-0001", peer1)
    _record_peer_completed(repo_u2, store_u2, "T-0002", peer2)
    _record_peer_completed(repo_u2, store_u2, "T-0003", flat_peer)
    # T-0004 crashed / not completed -> missing_series_trials = 1; T-0005 is candidate!

    res_a = verdict.adjudicate_protocol(
        series,
        trial_id="T-0005",
        store=store_u2,
        return_dates=u2_dates,
        hypothesis_id="H-9005",
        segment="confirmation",
        periods_per_year=252.0,
        return_basis="excess_over_risk_free",
        risk_free_series_id="us_treasury_3m_cmt",
        rf_inputs_sha256=_FAKE_RF_HASH,
        peer_return_series=[peer1, peer2, flat_peer],
        missing_series_trials=1,
        stressed_cost_returns=[x - 0.0001 for x in series],
        stressed_cost_multiplier=2.5,
        param_perturbation_sign_preserved=True,
        pbo=0.06,
        repo_root=repo_u2,
    )
    res_b = verdict.adjudicate_protocol(
        [(-0.0 if x == 0.0 else x) for x in series],
        trial_id="T-0005",
        store=store_u2,
        return_dates=u2_dates,
        hypothesis_id="H-9005",
        segment="confirmation",
        periods_per_year=252.0,
        return_basis="excess_over_risk_free",
        risk_free_series_id="us_treasury_3m_cmt",
        rf_inputs_sha256=_FAKE_RF_HASH,
        peer_return_series=[flat_peer, peer2, peer1],  # reversed peer order
        missing_series_trials=1,
        stressed_cost_returns=[x - 0.0001 for x in series],
        stressed_cost_multiplier=2.5,
        param_perturbation_sign_preserved=True,
        pbo=0.06,
        repo_root=repo_u2,
    )
    assert res_a.passed
    assert res_a.inherited_trials == 10
    assert res_a.degenerate_peer_trials == 1
    assert res_a.missing_series_trials == 2  # 1 uncompleted + 1 degenerate peer
    assert res_a.effective_trials_total == 10 + res_a.effective_trials_mc + 2
    assert res_a.to_dict() == res_b.to_dict()
    assert res_a.to_canonical_bytes() == res_b.to_canonical_bytes()
    assert res_a.returns_sha256 == res_b.returns_sha256
    assert res_a.derived_mc_seed == res_b.derived_mc_seed

    # C-1: 1-ULP perturbation changes returns_sha256 but keeps protocol-only mc_seed identical!
    series_1ulp = [math.nextafter(series[0], math.inf), *series[1:]]
    res_1ulp = verdict.adjudicate_protocol(
        series_1ulp,
        trial_id="T-0005",
        store=store_u2,
        return_dates=u2_dates,
        hypothesis_id="H-9005",
        segment="confirmation",
        periods_per_year=252.0,
        return_basis="excess_over_risk_free",
        risk_free_series_id="us_treasury_3m_cmt",
        rf_inputs_sha256=_FAKE_RF_HASH,
        peer_return_series=[peer1, peer2, flat_peer],
        missing_series_trials=1,
        stressed_cost_returns=[x - 0.0001 for x in series_1ulp],
        stressed_cost_multiplier=2.5,
        param_perturbation_sign_preserved=True,
        pbo=0.06,
        repo_root=repo_u2,
    )
    assert res_1ulp.returns_sha256 != res_a.returns_sha256
    assert res_1ulp.derived_mc_seed == res_a.derived_mc_seed
    assert res_1ulp.effective_trials_mc == res_a.effective_trials_mc

    # B2 & E2 abuse checks:
    # (a) Omitting peers so count != ledger (5) -> MUST fail closed!
    with pytest.raises(ValueError, match="账本不一致"):
        verdict.adjudicate_protocol(
            series,
            trial_id="T-0005",
            store=store_u2,
            return_dates=u2_dates,
            hypothesis_id="H-9005",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.5,
            param_perturbation_sign_preserved=True,
            pbo=0.06,
            net_exposures=zeros,
            repo_root=repo_u2,
        )

    # (a2) E2 duplicate-peer attack: passing 3 copies of candidate instead of real peers -> BLOCKED!
    with pytest.raises(ValueError, match="多重集"):
        verdict.adjudicate_protocol(
            series,
            trial_id="T-0005",
            store=store_u2,
            return_dates=u2_dates,
            hypothesis_id="H-9005",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=[series, series, series],
            missing_series_trials=1,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.5,
            param_perturbation_sign_preserved=True,
            pbo=0.06,
            net_exposures=zeros,
            repo_root=repo_u2,
        )

    # (b) Omitting PBO when peers/missing exist -> MUST fail closed!
    with pytest.raises(ValueError, match="回测过拟合概率 pbo"):
        verdict.adjudicate_protocol(
            series,
            trial_id="T-0005",
            store=store_u2,
            return_dates=u2_dates,
            hypothesis_id="H-9005",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=[peer1, peer2, flat_peer],
            missing_series_trials=1,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.5,
            param_perturbation_sign_preserved=True,
            pbo=None,
            net_exposures=zeros,
            repo_root=repo_u2,
        )

    # (c) Stress cost multiplier below card's 2.5 -> MUST fail closed!
    with pytest.raises(ValueError, match="stressed_cost_multiplier"):
        verdict.adjudicate_protocol(
            series,
            trial_id="T-0005",
            store=store_u2,
            return_dates=u2_dates,
            hypothesis_id="H-9005",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=[peer1, peer2, flat_peer],
            missing_series_trials=1,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            pbo=0.06,
            net_exposures=zeros,
            repo_root=repo_u2,
        )

    # (d) Failing robustness gates: 2.5x cost negative, PBO > card 0.08, perturbation flip.
    res_rob_fail = verdict.adjudicate_protocol(
        series,
        trial_id="T-0005",
        store=store_u2,
        return_dates=u2_dates,
        hypothesis_id="H-9005",
        segment="confirmation",
        periods_per_year=252.0,
        return_basis="self_financing_long_short",
        peer_return_series=[peer1, peer2, flat_peer],
        missing_series_trials=1,
        stressed_cost_returns=[-0.001] * n,
        stressed_cost_multiplier=2.5,
        param_perturbation_sign_preserved=False,
        pbo=0.09,
        net_exposures=zeros,
        repo_root=repo_u2,
    )
    assert not res_rob_fail.passed
    assert set(res_rob_fail.failed_gates) >= {"cost_multiplier", "param_perturbation", "pbo"}

    # (e) S4 + E3: raw_total_return, wrong risk_free_series_id, missing rf hash, >1% net exposure.
    with pytest.raises(ValueError, match="return_basis"):
        verdict.adjudicate_protocol(
            series,
            trial_id="T-0005",
            store=store_u2,
            return_dates=u2_dates,
            hypothesis_id="H-9005",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="raw_total_return",
            peer_return_series=[peer1, peer2, flat_peer],
            missing_series_trials=1,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.5,
            param_perturbation_sign_preserved=True,
            pbo=0.06,
            repo_root=repo_u2,
        )
    with pytest.raises(ValueError, match="risk_free_series_id"):
        verdict.adjudicate_protocol(
            series,
            trial_id="T-0005",
            store=store_u2,
            return_dates=u2_dates,
            hypothesis_id="H-9005",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="excess_over_risk_free",
            risk_free_series_id="arbitrary_made_up_rf",
            rf_inputs_sha256=_FAKE_RF_HASH,
            peer_return_series=[peer1, peer2, flat_peer],
            missing_series_trials=1,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.5,
            param_perturbation_sign_preserved=True,
            pbo=0.06,
            repo_root=repo_u2,
        )
    with pytest.raises(ValueError, match="rf_inputs_sha256"):
        verdict.adjudicate_protocol(
            series,
            trial_id="T-0005",
            store=store_u2,
            return_dates=u2_dates,
            hypothesis_id="H-9005",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="excess_over_risk_free",
            risk_free_series_id="us_treasury_3m_cmt",
            rf_inputs_sha256=None,
            peer_return_series=[peer1, peer2, flat_peer],
            missing_series_trials=1,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.5,
            param_perturbation_sign_preserved=True,
            pbo=0.06,
            repo_root=repo_u2,
        )
    bad_net = [*zeros[:-1], 0.015]  # 1.5% > 1.0% ceiling!
    with pytest.raises(ValueError, match="最大绝对净敞口"):
        verdict.adjudicate_protocol(
            series,
            trial_id="T-0005",
            store=store_u2,
            return_dates=u2_dates,
            hypothesis_id="H-9005",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=[peer1, peer2, flat_peer],
            missing_series_trials=1,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.5,
            param_perturbation_sign_preserved=True,
            pbo=0.06,
            net_exposures=bad_net,
            repo_root=repo_u2,
        )

    # (f) E1 exact trading calendar: drop 1 day, boundary shift, naive dt, monthly end dates!
    repo_single = _write_temp_repo(tmp_path / "repo_single", inherited_by_domain={"tradfi": 0})
    single_store = _MemoryStore()
    with pytest.raises(ValueError, match="最短要求"):
        verdict.adjudicate_protocol(
            series[:20],
            trial_id="T-0001",
            store=single_store,
            return_dates=u2_dates[:20],
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=series[:20],
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            net_exposures=zeros[:20],
            repo_root=repo_single,
        )
    # Dropping a SINGLE worst day (1 day out of 2,012) MUST be blocked by Gate E1!
    dropped_one = [*u2_dates[:500], *u2_dates[501:]]
    with pytest.raises(ValueError, match="冻结交易日历不完全一致"):
        verdict.adjudicate_protocol(
            series[:-1],
            trial_id="T-0001",
            store=single_store,
            return_dates=dropped_one,
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=series[:-1],
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            net_exposures=zeros[:-1],
            repo_root=repo_single,
        )
    # Out-of-segment leakage (replacing first day with 2015-12-31) -> refused!
    leak_dates = [date(2015, 12, 31), *u2_dates[1:]]
    with pytest.raises(ValueError, match="冻结交易日历不完全一致"):
        verdict.adjudicate_protocol(
            series,
            trial_id="T-0001",
            store=single_store,
            return_dates=leak_dates,
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            net_exposures=zeros,
            repo_root=repo_single,
        )
    # Naive datetime refused; UTC datetime on exact trading calendar accepted.
    naive_dts = [datetime(d.year, d.month, d.day) for d in u2_dates]
    with pytest.raises(ValueError, match="时区"):
        verdict.adjudicate_protocol(
            series,
            trial_id="T-0001",
            store=single_store,
            return_dates=naive_dts,
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            net_exposures=zeros,
            repo_root=repo_single,
        )
    utc_dts = [datetime(d.year, d.month, d.day, 21, 0, tzinfo=UTC) for d in u2_dates]
    assert verdict.adjudicate_protocol(
        series,
        trial_id="T-0001",
        store=single_store,
        return_dates=utc_dts,
        hypothesis_id="H-9001",
        segment="confirmation",
        periods_per_year=252.0,
        return_basis="self_financing_long_short",
        peer_return_series=(),
        missing_series_trials=0,
        stressed_cost_returns=series,
        stressed_cost_multiplier=2.0,
        param_perturbation_sign_preserved=True,
        net_exposures=zeros,
        repo_root=repo_single,
    ).passed

    # Exact monthly cadence (96 month-end NYSE trading dates) passes; skipping 1 month fails!
    m_dates = _U2_CONF_MONTHLY
    m_series = _series_with_target_t_hac(
        n=len(m_dates), periods_per_year=12.0, phi=0.0, target_t_hac=3.60, seed=808
    )
    assert verdict.adjudicate_protocol(
        m_series,
        trial_id="T-0001",
        store=single_store,
        return_dates=m_dates,
        hypothesis_id="H-9001",
        segment="confirmation",
        periods_per_year=12.0,
        return_basis="self_financing_long_short",
        peer_return_series=(),
        missing_series_trials=0,
        stressed_cost_returns=m_series,
        stressed_cost_multiplier=2.0,
        param_perturbation_sign_preserved=True,
        net_exposures=[0.0] * len(m_dates),
        repo_root=repo_single,
    ).passed
    m_dates_skip = [*m_dates[:20], *m_dates[21:]]
    with pytest.raises(ValueError, match="冻结交易日历不完全一致"):
        verdict.adjudicate_protocol(
            m_series[: len(m_dates_skip)],
            trial_id="T-0001",
            store=single_store,
            return_dates=m_dates_skip,
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=12.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=m_series[: len(m_dates_skip)],
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            net_exposures=[0.0] * len(m_dates_skip),
            repo_root=repo_single,
        )

    # (g) Draft card on confirmation, burned family on confirmation, and flat constant candidate.
    repo_draft = _write_temp_repo(tmp_path / "repo_draft", status="draft")
    with pytest.raises(ValueError, match="registered 或 confirmed"):
        verdict.adjudicate_protocol(
            series,
            trial_id="T-0001",
            store=single_store,
            return_dates=u2_dates,
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            net_exposures=zeros,
            repo_root=repo_draft,
        )

    repo_burned = _write_temp_repo(
        tmp_path / "repo_burned",
        family="tradfi.credit-spread-lead",
        families_burned=["tradfi.credit-spread-lead"],
    )
    with pytest.raises(ValueError, match="families_burned"):
        verdict.adjudicate_protocol(
            series,
            trial_id="T-0001",
            store=single_store,
            return_dates=u2_dates,
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            net_exposures=zeros,
            repo_root=repo_burned,
        )

    for const_val in (0.0, 0.01, 0.007):
        flat = verdict.adjudicate_protocol(
            [const_val] * n,
            trial_id="T-0001",
            store=single_store,
            return_dates=u2_dates,
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=[const_val] * n,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            net_exposures=zeros,
            repo_root=repo_single,
        )
        assert not flat.passed
        assert flat.effective_trials_total == 1
        assert "t_stat_hac" in flat.failed_gates

    # (h) Corrupted ledger hash chain & missing trial in ledger MUST fail closed.
    repo_bad_chain = _write_temp_repo(tmp_path / "repo_bad_chain")
    lpath = repo_bad_chain / "registry/ledger/trials.jsonl"
    lpath.write_text(lpath.read_text("utf-8").replace("test trial", "tampered"), encoding="utf-8")
    with pytest.raises(ValueError, match="哈希链损坏"):
        verdict.adjudicate_protocol(
            series,
            trial_id="T-0001",
            store=single_store,
            return_dates=u2_dates,
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            net_exposures=zeros,
            repo_root=repo_bad_chain,
        )

    repo_no_trial = _write_temp_repo(tmp_path / "repo_no_trial", ledger_trials=[])
    with pytest.raises(ValueError, match="不存在"):
        verdict.adjudicate_protocol(
            series,
            trial_id="T-0001",
            store=single_store,
            return_dates=u2_dates,
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            net_exposures=zeros,
            repo_root=repo_no_trial,
        )

    # (i) Decision 0058: forward segment is unlocked with mandatory pre-locked window >= 1 year.
    repo_fwd_no_win = _write_temp_repo(
        tmp_path / "repo_fwd_no_win",
        universe_id="U1",
        domain="crypto",
        inherited_by_domain={"crypto": 10},
        segments_planned=["forward"],
        registered_at="2026-12-15",
        ledger_trials=[
            {
                "type": "trial",
                "hypothesis": "H-9001",
                "study": "fwd_study",
                "segment": "forward",
                "params": {},
                "note": "forward test without window",
            }
        ],
    )
    fwd_dates_short = [date(2026, 12, 16) + timedelta(days=i) for i in range(60)]
    fwd_series_short = _series_with_target_t_hac(
        n=60, periods_per_year=365.0, phi=0.0, target_t_hac=3.60, seed=909
    )
    with pytest.raises(ValueError, match="planned_forward_start_date"):
        verdict.adjudicate_protocol(
            fwd_series_short,
            trial_id="T-0001",
            store=single_store,
            return_dates=fwd_dates_short,
            hypothesis_id="H-9001",
            segment="forward",
            periods_per_year=365.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=fwd_series_short,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            net_exposures=[0.0] * 60,
            repo_root=repo_fwd_no_win,
        )

    # (j) Looser hypothesis card thresholds than protocol.toml MUST fail closed.
    for tag, kwargs, match in [
        ("loose_t", {"card_t_stat": 2.5}, "不能低于规程下限"),
        ("loose_dsr", {"card_dsr": 0.90}, "不能低于规程下限"),
        ("loose_pbo", {"card_pbo": 0.20}, "宽松于规程上限"),
        ("loose_cost", {"card_cost_mult": 1.5}, "不能低于规程下限"),
    ]:
        bad_repo = _write_temp_repo(tmp_path / f"repo_{tag}", **kwargs)
        with pytest.raises(ValueError, match=match):
            verdict.adjudicate_protocol(
                series,
                trial_id="T-0001",
                store=single_store,
                return_dates=u2_dates,
                hypothesis_id="H-9001",
                segment="confirmation",
                periods_per_year=252.0,
                return_basis="self_financing_long_short",
                peer_return_series=(),
                missing_series_trials=0,
                stressed_cost_returns=series,
                stressed_cost_multiplier=2.0,
                param_perturbation_sign_preserved=True,
                net_exposures=zeros,
                repo_root=bad_repo,
            )


def test_production_verdict_worst_case_fwer_regression_2000_reps() -> None:
    """Decision 0038 Condition A #3 + Model B S2: 2,000-rep U2 `ar1_pos` mechanism regression."""
    spec = verdict.load_protocol_spec()
    hits, mech_applied, _, n_total = _run_parallel_fwer(
        total_reps=2000, base_seed=20261202, noise_kind="ar1_pos"
    )
    assert n_total == 2000
    assert mech_applied / n_total > 0.60

    wilson_hi = _wilson_upper(hits, n_total)
    assert wilson_hi < spec.nominal_fwer_cap, (
        f"生产裁决函数在最坏格（U2 ar1_pos 机制档）纯噪声 FWER 超标："
        f"{hits}/{n_total} = {hits / n_total:.2%}，95% Wilson 上界 {wilson_hi:.2%} "
        f">= 名义上限 {spec.nominal_fwer_cap:.2%}"
    )


def test_production_verdict_high_order_autocorr_fwer_regression_2000_reps() -> None:
    """Decision 0039 / Model B B1: 2,000-rep lag-2 AR (`x_t = 0.5*x_{t-2} + e`) regression."""
    spec = verdict.load_protocol_spec()
    hits, _, mech_denied, n_total = _run_parallel_fwer(
        total_reps=2000, base_seed=20261203, noise_kind="lag2_ar_050"
    )
    assert n_total == 2000
    assert mech_denied / n_total > 0.90

    wilson_hi = _wilson_upper(hits, n_total)
    assert wilson_hi < spec.nominal_fwer_cap, (
        f"生产裁决函数在隔日自相关对抗格（lag-2 AR 0.50）纯噪声 FWER 超标："
        f"{hits}/{n_total} = {hits / n_total:.2%}，95% Wilson 上界 {wilson_hi:.2%} "
        f">= 名义上限 {spec.nominal_fwer_cap:.2%}"
    )


def test_production_verdict_slow_drift_fwer_regression_2000_reps() -> None:
    """Gate D (Decision 0041): 2,000-rep U2 `slow_drift 0.50%` mechanism-tier regression."""
    spec = verdict.load_protocol_spec()
    hits, _, _, n_total = _run_parallel_fwer(
        total_reps=2000, base_seed=20261204, noise_kind="slow_drift_050"
    )
    assert n_total == 2000

    wilson_hi = _wilson_upper(hits, n_total)
    assert wilson_hi < spec.nominal_fwer_cap, (
        f"生产裁决函数在慢变体制漂移格（slow_drift 0.50%）纯噪声 FWER 超标："
        f"{hits}/{n_total} = {hits / n_total:.2%}，95% Wilson 上界 {wilson_hi:.2%} "
        f">= 名义上限 {spec.nominal_fwer_cap:.2%}"
    )


def _scale_series_for_forward_t_hac(
    *,
    n: int,
    periods_per_year: float,
    target_t_hac: float,
    seed: int,
) -> list[float]:
    rng = random.Random(seed)
    base = [rng.gauss(0.0, 0.01) for _ in range(n)]
    lo, hi = -0.005, 0.01
    for _ in range(40):
        mid = 0.5 * (lo + hi)
        cand = [x + mid for x in base]
        ev = calibration.evaluate_return_series(
            cand,
            periods_per_year=periods_per_year,
            trials=1,
            drop_best_periods=2,
            ewc_nu=12,
            extra_ewc_nus=(6,),
        )
        if ev.t_stat_hac < target_t_hac:
            lo = mid
        else:
            hi = mid
    return [x + 0.5 * (lo + hi) for x in base]


def test_decision_0058_forward_single_trial_dual_ewc_and_anti_peeking(tmp_path: Path) -> None:
    store = _MemoryStore()

    # 1. M=1 NYSE daily (252+ days): passes at t_hac=2.35 (>=2.20), excludes inherited 10 from DSR.
    u2_fwd_dates = list(
        calendar.expected_segment_dates("nyse_trading_days", date(2026, 12, 1), date(2027, 12, 1))
    )
    assert len(u2_fwd_dates) >= 252
    repo_nyse = _write_temp_repo(
        tmp_path / "fwd_nyse",
        inherited_by_domain={"tradfi": 10},
        segments_planned=["forward"],
        registered_at="2026-12-01",
        planned_forward_start_date="2026-12-01",
        planned_forward_end_date="2027-12-01",
        card_t_stat=2.20,
        ledger_trials=[
            {
                "type": "trial",
                "hypothesis": "H-9001",
                "study": "fwd_nyse",
                "segment": "forward",
                "params": {},
                "note": "single forward NYSE test",
            }
        ],
    )
    pass_nyse = _scale_series_for_forward_t_hac(
        n=len(u2_fwd_dates), periods_per_year=252.0, target_t_hac=2.35, seed=101
    )
    res_pass = verdict.adjudicate_protocol(
        pass_nyse,
        trial_id="T-0001",
        store=store,
        return_dates=u2_fwd_dates,
        hypothesis_id="H-9001",
        segment="forward",
        periods_per_year=252.0,
        return_basis="self_financing_long_short",
        peer_return_series=(),
        missing_series_trials=0,
        stressed_cost_returns=pass_nyse,
        stressed_cost_multiplier=2.0,
        param_perturbation_sign_preserved=True,
        net_exposures=[0.0] * len(u2_fwd_dates),
        repo_root=repo_nyse,
    )
    assert res_pass.passed is True
    assert res_pass.effective_t_threshold == pytest.approx(2.20)
    assert res_pass.inherited_trials == 10
    assert res_pass.forward_inherited_trials_excluded is True
    assert res_pass.effective_trials_total == 1
    assert res_pass.forward_tier_trials == 1
    assert res_pass.ewc_short_window_nu == 6
    assert res_pass.ewc_short_long_run_ratio is not None
    assert res_pass.to_dict()["forward_planned_start_date"] == "2026-12-01"
    assert res_pass.to_dict()["forward_planned_end_date"] == "2027-12-01"

    fail_nyse = _scale_series_for_forward_t_hac(
        n=len(u2_fwd_dates), periods_per_year=252.0, target_t_hac=2.15, seed=101
    )
    res_fail = verdict.adjudicate_protocol(
        fail_nyse,
        trial_id="T-0001",
        store=store,
        return_dates=u2_fwd_dates,
        hypothesis_id="H-9001",
        segment="forward",
        periods_per_year=252.0,
        return_basis="self_financing_long_short",
        peer_return_series=(),
        missing_series_trials=0,
        stressed_cost_returns=fail_nyse,
        stressed_cost_multiplier=2.0,
        param_perturbation_sign_preserved=True,
        net_exposures=[0.0] * len(u2_fwd_dates),
        repo_root=repo_nyse,
    )
    assert res_fail.passed is False
    assert "t_stat_hac" in res_fail.failed_gates

    # 2. M=1 Crypto daily (365+ days) + dual EWC(6) floor strictly bites on slow drift.
    u1_fwd_dates = list(
        calendar.expected_segment_dates("crypto_utc_daily", date(2026, 12, 1), date(2027, 11, 30))
    )
    assert len(u1_fwd_dates) == 365
    repo_crypto = _write_temp_repo(
        tmp_path / "fwd_crypto",
        universe_id="U1",
        domain="crypto",
        inherited_by_domain={"crypto": 5},
        segments_planned=["forward"],
        registered_at="2026-12-01",
        planned_forward_start_date="2026-12-01",
        planned_forward_end_date="2027-11-30",
        card_t_stat=2.20,
        ledger_trials=[
            {
                "type": "trial",
                "hypothesis": "H-9001",
                "study": "fwd_crypto",
                "segment": "forward",
                "params": {},
                "note": "single forward crypto test",
            }
        ],
    )
    # Fundamental low-frequency drift (j=2 cosine mode) concentrates energy inside nu <= 6,
    # making EWC(6) strictly double EWC(12) regardless of sample seed.
    slow_vals = [0.002 + 0.01 * math.cos(math.pi * 2.0 * (i + 0.5) / 365.0) for i in range(365)]
    res_slow = verdict.adjudicate_protocol(
        slow_vals,
        trial_id="T-0001",
        store=store,
        return_dates=u1_fwd_dates,
        hypothesis_id="H-9001",
        segment="forward",
        periods_per_year=365.0,
        return_basis="self_financing_long_short",
        peer_return_series=(),
        missing_series_trials=0,
        stressed_cost_returns=slow_vals,
        stressed_cost_multiplier=2.0,
        param_perturbation_sign_preserved=True,
        net_exposures=[0.0] * 365,
        repo_root=repo_crypto,
    )
    assert res_slow.ewc_short_long_run_ratio is not None
    assert res_slow.evaluation.autocorrelation_factor >= res_slow.ewc_short_long_run_ratio
    assert res_slow.ewc_short_long_run_ratio > res_slow.ewc_long_run_ratio

    # 3. Anti-peeking fail-closed rejections.
    bad_cases = [
        (
            "before_fwd_start",
            dict(
                planned_forward_start_date="2026-11-30",
                planned_forward_end_date="2027-12-01",
                registered_at="2026-11-30",
            ),
            u2_fwd_dates,
            252.0,
            "segments.forward.start",
        ),
        (
            "burned_family",
            dict(
                universe_id="U1",
                domain="crypto",
                family="crypto.funding",
                vault_burned=["crypto.funding"],
                burned_through="2026-12-05",
                planned_forward_start_date="2026-12-05",
                planned_forward_end_date="2027-12-05",
                registered_at="2026-12-05",
            ),
            u1_fwd_dates,
            365.0,
            "burned_through",
        ),
        (
            "hindsight_registered_at",
            dict(
                planned_forward_start_date="2026-12-01",
                planned_forward_end_date="2027-12-01",
                registered_at="2026-12-02",
            ),
            u2_fwd_dates,
            252.0,
            "不能晚于",
        ),
        (
            "forged_precommit_allowlist",
            dict(
                hypothesis_id="H-9999",
                planned_forward_start_date="2026-12-01",
                planned_forward_end_date="2027-12-01",
                registered_at="2026-12-10",
                precommitted_clock_decision="0030",
            ),
            u2_fwd_dates,
            252.0,
            "白名单",
        ),
        (
            "precommit_wrong_start",
            dict(
                hypothesis_id="H-0009",
                planned_forward_start_date="2026-12-02",
                planned_forward_end_date="2027-12-01",
                registered_at="2026-12-10",
                precommitted_clock_decision="0030",
            ),
            u2_fwd_dates,
            252.0,
            "预承诺起点",
        ),
        (
            "precommit_reg_after_end",
            dict(
                hypothesis_id="H-0009",
                planned_forward_start_date="2026-12-01",
                planned_forward_end_date="2027-12-01",
                registered_at="2027-12-01",
                precommitted_clock_decision="0030",
            ),
            u2_fwd_dates,
            252.0,
            "max_registered_at",
        ),
        (
            "short_nyse",
            dict(
                planned_forward_start_date="2026-12-01",
                planned_forward_end_date="2027-06-01",
                registered_at="2026-12-01",
            ),
            u2_fwd_dates[:126],
            252.0,
            "低于规程最短要求",
        ),
        (
            "short_monthly",
            dict(
                planned_forward_start_date="2026-12-01",
                planned_forward_end_date="2028-12-31",
                registered_at="2026-12-01",
            ),
            list(
                calendar.expected_segment_dates(
                    "nyse_trading_days", date(2026, 12, 1), date(2028, 12, 31), "monthly"
                )
            ),
            12.0,
            "低于规程最短要求",
        ),
        (
            "mixed_segments_t_220",
            dict(
                segments_planned=["confirmation", "forward"],
                planned_forward_start_date="2026-12-01",
                planned_forward_end_date="2027-12-01",
                registered_at="2026-12-01",
                card_t_stat=2.20,
            ),
            u2_fwd_dates,
            252.0,
            "不能低于规程下限",
        ),
    ]
    for tag, kwargs, dates_arg, ppy_arg, needle in bad_cases:
        hid = kwargs.get("hypothesis_id", "H-9001")
        r_bad = _write_temp_repo(
            tmp_path / f"bad_fwd_{tag}",
            ledger_trials=[
                {
                    "type": "trial",
                    "hypothesis": hid,
                    "study": "fwd_bad",
                    "segment": "forward",
                    "params": {},
                    "note": tag,
                }
            ],
            **{k: v for k, v in kwargs.items() if k != "hypothesis_id"},
            **({"hypothesis_id": hid} if "hypothesis_id" in kwargs else {}),
            **({} if "segments_planned" in kwargs else {"segments_planned": ["forward"]}),
            **({} if "card_t_stat" in kwargs else {"card_t_stat": 2.20}),
        )
        # Ensure min_evaluation_periods doesn't shadow monthly window check.
        vals_arg = [0.001] * max(len(dates_arg), 52)
        if len(dates_arg) < 52:
            vals_arg = [0.001] * len(dates_arg)
            expected_err = "低于规程最短要求"
        else:
            expected_err = needle
        with pytest.raises(ValueError, match=expected_err):
            verdict.adjudicate_protocol(
                vals_arg,
                trial_id="T-0001",
                store=store,
                return_dates=dates_arg,
                hypothesis_id=hid,
                segment="forward",
                periods_per_year=ppy_arg,
                return_basis="self_financing_long_short",
                peer_return_series=(),
                missing_series_trials=0,
                stressed_cost_returns=vals_arg,
                stressed_cost_multiplier=2.0,
                param_perturbation_sign_preserved=True,
                net_exposures=[0.0] * len(vals_arg),
                repo_root=r_bad,
            )

    # Valid H-0009 precommitted clock exception (2026-12-01, registered 2026-12-24 < end).
    r_h9 = _write_temp_repo(
        tmp_path / "fwd_h0009_ok",
        universe_id="U1",
        domain="crypto",
        hypothesis_id="H-0009",
        family="crypto.funding",
        vault_burned=["crypto.funding"],
        burned_through="2026-11-19",
        segments_planned=["forward"],
        registered_at="2026-12-24",
        planned_forward_start_date="2026-12-01",
        planned_forward_end_date="2027-11-30",
        precommitted_clock_decision="0030",
        card_t_stat=2.20,
        ledger_trials=[
            {
                "type": "trial",
                "hypothesis": "H-0009",
                "study": "fwd_h9",
                "segment": "forward",
                "params": {},
                "note": "H-0009 precommitted clock",
            }
        ],
    )
    res_h9 = verdict.adjudicate_protocol(
        pass_nyse[:0] + [0.002 + 0.01 * math.sin(i) for i in range(365)],
        trial_id="T-0001",
        store=store,
        return_dates=u1_fwd_dates,
        hypothesis_id="H-0009",
        segment="forward",
        periods_per_year=365.0,
        return_basis="self_financing_long_short",
        peer_return_series=(),
        missing_series_trials=0,
        stressed_cost_returns=[0.002 + 0.01 * math.sin(i) for i in range(365)],
        stressed_cost_multiplier=2.0,
        param_perturbation_sign_preserved=True,
        net_exposures=[0.0] * 365,
        repo_root=r_h9,
    )
    assert res_h9.forward_planned_start_date == "2026-12-01"

    # Gate E1 rejects truncated forward series (blocks early graduation).
    with pytest.raises(ValueError, match="冻结交易日历不完全一致"):
        verdict.adjudicate_protocol(
            pass_nyse[:-1],
            trial_id="T-0001",
            store=store,
            return_dates=u2_fwd_dates[:-1],
            hypothesis_id="H-9001",
            segment="forward",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=pass_nyse[:-1],
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            net_exposures=[0.0] * (len(u2_fwd_dates) - 1),
            repo_root=repo_nyse,
        )


def test_decision_0058_forward_ratchet_and_different_window_independence(tmp_path: Path) -> None:
    # 1. M=2..3 ratchets to 2.85; M=4 with highly correlated peers still ratchets to 3.00.
    fwd_dates = list(
        calendar.expected_segment_dates("crypto_utc_daily", date(2027, 1, 1), date(2027, 12, 31))
    )
    assert len(fwd_dates) == 365
    rng = random.Random(5858)
    base = [0.002 + rng.gauss(0.0, 0.01) for _ in range(365)]
    peers_corr = [[b + rng.gauss(0.0, 0.0005) for b in base] for _ in range(3)]

    store2 = _MemoryStore()
    repo2 = _write_temp_repo(
        tmp_path / "fwd_m2",
        universe_id="U1",
        domain="crypto",
        inherited_by_domain={"crypto": 10},
        segments_planned=["forward"],
        registered_at="2027-01-01",
        planned_forward_start_date="2027-01-01",
        planned_forward_end_date="2027-12-31",
        card_t_stat=2.20,
        ledger_trials=[
            {
                "type": "trial",
                "hypothesis": "H-9001",
                "study": "s1",
                "segment": "forward",
                "params": {},
                "note": "m1",
            },
            {
                "type": "trial",
                "hypothesis": "H-9001",
                "study": "s2",
                "segment": "forward",
                "params": {},
                "note": "m2",
            },
        ],
    )
    _record_peer_completed(repo2, store2, "T-0001", peers_corr[0], return_dates=fwd_dates)
    res2 = verdict.adjudicate_protocol(
        base,
        trial_id="T-0002",
        store=store2,
        return_dates=fwd_dates,
        hypothesis_id="H-9001",
        segment="forward",
        periods_per_year=365.0,
        return_basis="self_financing_long_short",
        peer_return_series=[peers_corr[0]],
        missing_series_trials=0,
        stressed_cost_returns=base,
        stressed_cost_multiplier=2.0,
        param_perturbation_sign_preserved=True,
        pbo=0.05,
        net_exposures=[0.0] * 365,
        repo_root=repo2,
    )
    assert res2.forward_tier_trials == 2
    assert res2.effective_t_threshold == pytest.approx(2.85)
    assert res2.forward_inherited_trials_excluded is True

    store4 = _MemoryStore()
    repo4 = _write_temp_repo(
        tmp_path / "fwd_m4",
        universe_id="U1",
        domain="crypto",
        inherited_by_domain={"crypto": 10},
        segments_planned=["forward"],
        registered_at="2027-01-01",
        planned_forward_start_date="2027-01-01",
        planned_forward_end_date="2027-12-31",
        card_t_stat=2.20,
        ledger_trials=[
            {
                "type": "trial",
                "hypothesis": "H-9001",
                "study": f"s{i}",
                "segment": "forward",
                "params": {},
                "note": f"m{i}",
            }
            for i in range(1, 5)
        ],
    )
    for i in range(3):
        _record_peer_completed(
            repo4, store4, f"T-000{i + 1}", peers_corr[i], return_dates=fwd_dates
        )
    res4 = verdict.adjudicate_protocol(
        base,
        trial_id="T-0004",
        store=store4,
        return_dates=fwd_dates,
        hypothesis_id="H-9001",
        segment="forward",
        periods_per_year=365.0,
        return_basis="self_financing_long_short",
        peer_return_series=peers_corr,
        missing_series_trials=0,
        stressed_cost_returns=base,
        stressed_cost_multiplier=2.0,
        param_perturbation_sign_preserved=True,
        pbo=0.05,
        net_exposures=[0.0] * 365,
        repo_root=repo4,
    )
    assert res4.forward_tier_trials == 4
    assert res4.effective_t_threshold == pytest.approx(3.00)

    # 2. Equal-length DIFFERENT forward windows (2027 vs 2029, both 365 days) MUST count
    # conservatively as independent missing trials instead of entering the correlation matrix,
    # AND allow pbo=None for a single-arm candidate (P1-3) while still ratcheting tier & DSR.
    dates_2029 = list(
        calendar.expected_segment_dates("crypto_utc_daily", date(2029, 1, 1), date(2029, 12, 31))
    )
    assert len(dates_2029) == 365
    store_diff = _MemoryStore()
    repo_diff = _write_temp_repo(
        tmp_path / "fwd_diff_win",
        universe_id="U1",
        domain="crypto",
        inherited_by_domain={"crypto": 10},
        segments_planned=["forward"],
        registered_at="2027-01-01",
        planned_forward_start_date="2027-01-01",
        planned_forward_end_date="2027-12-31",
        card_t_stat=2.20,
        ledger_trials=[
            {
                "type": "trial",
                "hypothesis": "H-9001",
                "study": "s2029",
                "segment": "forward",
                "params": {},
                "note": "other window",
            },
            {
                "type": "trial",
                "hypothesis": "H-9001",
                "study": "s2027",
                "segment": "forward",
                "params": {},
                "note": "this window",
            },
        ],
    )
    _record_peer_completed(repo_diff, store_diff, "T-0001", peers_corr[0], return_dates=dates_2029)
    store_diff.put(
        verdict.returns_key("T-0001"),
        ledger.canonical({"returns": peers_corr[0], "intra_card_peer_returns": []}),
    )
    res_diff = verdict.adjudicate_protocol(
        base,
        trial_id="T-0002",
        store=store_diff,
        return_dates=fwd_dates,
        hypothesis_id="H-9001",
        segment="forward",
        periods_per_year=365.0,
        return_basis="self_financing_long_short",
        peer_return_series=(),
        missing_series_trials=1,
        stressed_cost_returns=base,
        stressed_cost_multiplier=2.0,
        param_perturbation_sign_preserved=True,
        pbo=None,
        net_exposures=[0.0] * 365,
        repo_root=repo_diff,
    )
    assert res_diff.missing_series_trials == 1
    assert res_diff.effective_trials_total == 2
    assert res_diff.forward_tier_trials == 2
    assert res_diff.effective_t_threshold == pytest.approx(2.85)


def test_decision_0058_round48_hardening_p1_2_p2_2_p2_3_p2_4(tmp_path: Path) -> None:
    """Regression tests for Round 47/48 findings: P1-2, P1-3 aligned missing, P2-2, P2-3, P2-4."""
    from sqp.research import replay

    base_proto = _REAL_PROTOCOL.read_text(encoding="utf-8")
    u1_dates = list(
        calendar.expected_segment_dates("crypto_utc_daily", date(2026, 12, 1), date(2027, 11, 30))
    )
    vals = [0.002 + 0.01 * math.sin(i) for i in range(len(u1_dates))]
    store = _MemoryStore()

    # P1-2 (a): load_protocol_spec rejects missing max_registered_at or max_registered_at < start.
    p_no_max = tmp_path / "proto_no_max_reg.toml"
    p_no_max.write_text(
        base_proto.replace("max_registered_at = 2027-02-28\n", ""), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="max_registered_at"):
        verdict.load_protocol_spec(p_no_max)

    p_bad_max = tmp_path / "proto_bad_max_reg.toml"
    p_bad_max.write_text(
        base_proto.replace("max_registered_at = 2027-02-28", "max_registered_at = 2026-11-30"),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="不能早于 start_date"):
        verdict.load_protocol_spec(p_bad_max)

    # P1-2 (b): H-0009 registered after max_registered_at (2027-03-01 > 2027-02-28) is rejected
    # even though 2027-03-01 < planned_forward_end_date (2027-11-30).
    repo_late_h9 = _write_temp_repo(
        tmp_path / "fwd_h9_late",
        universe_id="U1",
        domain="crypto",
        hypothesis_id="H-0009",
        family="crypto.funding",
        vault_burned=["crypto.funding"],
        burned_through="2026-11-19",
        segments_planned=["forward"],
        registered_at="2027-03-01",
        planned_forward_start_date="2026-12-01",
        planned_forward_end_date="2027-11-30",
        precommitted_clock_decision="0030",
        card_t_stat=2.20,
        ledger_trials=[
            {
                "type": "trial",
                "hypothesis": "H-0009",
                "study": "s_h9",
                "segment": "forward",
                "params": {},
                "note": "late registration",
            }
        ],
    )
    with pytest.raises(ValueError, match="max_registered_at"):
        verdict.adjudicate_protocol(
            vals,
            trial_id="T-0001",
            store=store,
            return_dates=u1_dates,
            hypothesis_id="H-0009",
            segment="forward",
            periods_per_year=365.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=vals,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            net_exposures=[0.0] * len(vals),
            repo_root=repo_late_h9,
        )

    # P2-2: planned_evaluation_frequency mismatch between card ("daily") and study (weekly 52.0).
    repo_freq = _write_temp_repo(
        tmp_path / "fwd_freq_mismatch",
        universe_id="U1",
        domain="crypto",
        segments_planned=["forward"],
        registered_at="2026-12-01",
        planned_forward_start_date="2026-12-01",
        planned_forward_end_date="2027-11-30",
        card_t_stat=2.20,
        ledger_trials=[
            {
                "type": "trial",
                "hypothesis": "H-9001",
                "study": "s_freq",
                "segment": "forward",
                "params": {},
                "note": "freq mismatch",
            }
        ],
    )
    h_path = repo_freq / "registry/hypotheses/H-9001.toml"
    h_path.write_text(
        h_path.read_text(encoding="utf-8").replace(
            "planned_forward_end_date = 2027-11-30",
            'planned_forward_end_date = 2027-11-30\nplanned_evaluation_frequency = "daily"',
        ),
        encoding="utf-8",
    )
    wk_dates = list(
        calendar.expected_segment_dates(
            "crypto_utc_daily", date(2026, 12, 1), date(2027, 11, 30), "weekly"
        )
    )
    with pytest.raises(ValueError, match="planned_evaluation_frequency"):
        verdict.adjudicate_protocol(
            [0.002 + 0.01 * math.sin(i) for i in range(len(wk_dates))],
            trial_id="T-0001",
            store=store,
            return_dates=wk_dates,
            hypothesis_id="H-9001",
            segment="forward",
            periods_per_year=52.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=[0.002 + 0.01 * math.sin(i) for i in range(len(wk_dates))],
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            net_exposures=[0.0] * len(wk_dates),
            repo_root=repo_freq,
        )

    # P2-3: forward_verdict_remains_closed_pending_calibration = true blocks forward adjudication,
    # and omitting it fails load_protocol_spec.
    import re

    p_no_flag = tmp_path / "proto_no_fwd_flag.toml"
    p_no_flag.write_text(
        re.sub(r"(?m)^forward_verdict_remains_closed_pending_calibration = .*\n?", "", base_proto),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="forward_verdict_remains_closed_pending_calibration"):
        verdict.load_protocol_spec(p_no_flag)

    repo_closed = _write_temp_repo(
        tmp_path / "fwd_closed_switch",
        protocol_text=base_proto.replace(
            "forward_verdict_remains_closed_pending_calibration = false",
            "forward_verdict_remains_closed_pending_calibration = true",
        ),
        universe_id="U1",
        domain="crypto",
        segments_planned=["forward"],
        registered_at="2026-12-01",
        planned_forward_start_date="2026-12-01",
        planned_forward_end_date="2027-11-30",
        card_t_stat=2.20,
        ledger_trials=[
            {
                "type": "trial",
                "hypothesis": "H-9001",
                "study": "s_closed",
                "segment": "forward",
                "params": {},
                "note": "closed switch",
            }
        ],
    )
    with pytest.raises(ValueError, match="已关闭前向裁决开关"):
        verdict.adjudicate_protocol(
            vals,
            trial_id="T-0001",
            store=store,
            return_dates=u1_dates,
            hypothesis_id="H-9001",
            segment="forward",
            periods_per_year=365.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=vals,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            net_exposures=[0.0] * len(vals),
            repo_root=repo_closed,
        )

    # P1-3 Option A: same-window missing/failed cross-card peer allows single-arm pbo=None
    # (still counts 100% in missing_series_trials, forward_tier_trials, DSR_HAC, and tier).
    repo_same_missing = _write_temp_repo(
        tmp_path / "fwd_same_win_missing",
        universe_id="U1",
        domain="crypto",
        hypothesis_id="H-9001",
        extra_hypotheses=["H-9002"],
        segments_planned=["forward"],
        registered_at="2026-12-01",
        planned_forward_start_date="2026-12-01",
        planned_forward_end_date="2027-11-30",
        card_t_stat=2.20,
        ledger_trials=[
            {
                "type": "trial",
                "hypothesis": "H-9001",
                "study": "s1",
                "segment": "forward",
                "params": {},
                "note": "failed peer same window",
            },
            {
                "type": "trial",
                "hypothesis": "H-9002",
                "study": "s2",
                "segment": "forward",
                "params": {},
                "note": "candidate same window",
            },
        ],
    )
    res_same_missing = verdict.adjudicate_protocol(
        vals,
        trial_id="T-0002",
        store=store,
        return_dates=u1_dates,
        hypothesis_id="H-9002",
        segment="forward",
        periods_per_year=365.0,
        return_basis="self_financing_long_short",
        peer_return_series=(),
        missing_series_trials=1,
        stressed_cost_returns=vals,
        stressed_cost_multiplier=2.0,
        param_perturbation_sign_preserved=True,
        pbo=None,
        net_exposures=[0.0] * len(vals),
        repo_root=repo_same_missing,
    )
    assert res_same_missing.missing_series_trials == 1
    assert res_same_missing.forward_tier_trials == 2
    assert res_same_missing.effective_trials_total == 2
    assert res_same_missing.effective_t_threshold == pytest.approx(2.85)

    # P1-3 Option A multi-arm guard: tests=3 with only 1 arm reported (intra_card_missing=1)
    # and pbo=None MUST still be rejected!
    repo_multi_arm = _write_temp_repo(
        tmp_path / "fwd_multi_arm_missing",
        universe_id="U1",
        domain="crypto",
        segments_planned=["forward"],
        registered_at="2026-12-01",
        planned_forward_start_date="2026-12-01",
        planned_forward_end_date="2027-11-30",
        card_t_stat=2.20,
        ledger_trials=[
            {
                "type": "trial",
                "hypothesis": "H-9001",
                "study": "s_multi",
                "segment": "forward",
                "params": {},
                "tests": 3,
                "note": "multi-arm missing intra arms",
            }
        ],
    )
    with pytest.raises(ValueError, match="回测过拟合概率 pbo"):
        verdict.adjudicate_protocol(
            vals,
            trial_id="T-0001",
            store=store,
            return_dates=u1_dates,
            hypothesis_id="H-9001",
            segment="forward",
            periods_per_year=365.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=2,
            stressed_cost_returns=vals,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            pbo=None,
            net_exposures=[0.0] * len(vals),
            repo_root=repo_multi_arm,
        )
    # Even when 1 of the 2 extra arms is provided (1 arm still missing), pbo=None MUST be rejected!
    with pytest.raises(ValueError, match="回测过拟合概率 pbo"):
        verdict.adjudicate_protocol(
            vals,
            trial_id="T-0001",
            store=store,
            return_dates=u1_dates,
            hypothesis_id="H-9001",
            segment="forward",
            periods_per_year=365.0,
            return_basis="self_financing_long_short",
            peer_return_series=[[v * 0.9 for v in vals]],
            missing_series_trials=1,
            stressed_cost_returns=vals,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            pbo=None,
            net_exposures=[0.0] * len(vals),
            repo_root=repo_multi_arm,
        )

    # P3-a: omitting planned_evaluation_frequency defaults to "daily" and rejects weekly study.
    with pytest.raises(ValueError, match="未填默认 daily"):
        verdict.adjudicate_protocol(
            [0.002 + 0.01 * math.sin(i) for i in range(len(wk_dates))],
            trial_id="T-0001",
            store=store,
            return_dates=wk_dates,
            hypothesis_id="H-9001",
            segment="forward",
            periods_per_year=52.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=[0.002 + 0.01 * math.sin(i) for i in range(len(wk_dates))],
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            net_exposures=[0.0] * len(wk_dates),
            repo_root=repo_same_missing,
        )

    # P2-4: both _reconcile_ledger_and_store_peers and load_store_peers_for_adjudication
    # fail closed when segment == "forward" and candidate_dates_sha256 is None.
    with pytest.raises(ValueError, match="candidate_dates_sha256"):
        verdict._reconcile_ledger_and_store_peers(
            repo_same_missing,
            store,
            trial_id="T-0002",
            hypothesis_id="H-9002",
            universe="U1",
            segment="forward",
            candidate_len=len(vals),
            candidate_sha256=verdict.canonical_series_sha256(vals),
            provided_peer_hashes=[],
            missing_series_trials=1,
            candidate_dates_sha256=None,
        )
    with pytest.raises(ValueError, match="candidate_dates_sha256"):
        replay.load_store_peers_for_adjudication(
            repo_same_missing,
            store,
            trial_id="T-0002",
            universe="U1",
            segment="forward",
            candidate_len=len(vals),
            candidate_dates_sha256=None,
        )
