"""Tests for G4 PR #1 production protocol verdict (`verdict.py`, Decisions 0038 & 0039)."""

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
from sqp.research import calibration, engine, studies, verdict

_REPO_ROOT = Path(__file__).resolve().parents[1]
_REAL_PROTOCOL = _REPO_ROOT / config.PROTOCOL_PATH


def _wilson_upper(k: int, n: int, z: float = 1.959963984540054) -> float:
    p = k / n
    denom = 1.0 + (z * z) / n
    center = (p + (z * z) / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * n)) / n)) / denom
    return min(1.0, center + half)


def _business_dates(start: date, end: date, target_count: int | None = None) -> list[date]:
    """Generate weekday dates within [start, end] (optionally exact count preserving endpoints)."""
    days: list[date] = []
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    if target_count is None or len(days) == target_count:
        return days
    if target_count > len(days):
        # Include Saturdays/Sundays cleanly if caller needs more points inside [start, end].
        all_days: list[date] = []
        cur = start
        while cur <= end:
            all_days.append(cur)
            cur += timedelta(days=1)
        days = all_days
    # Subsample deterministically while preserving exact first and last date.
    step = (len(days) - 1) / (target_count - 1)
    return [days[round(i * step)] for i in range(target_count)]


def _monthly_dates(start_year: int, end_year: int) -> list[date]:
    out: list[date] = []
    for y in range(start_year, end_year + 1):
        for m in range(1, 13):
            out.append(date(y, m, 28))
    return out


def _write_temp_repo(
    root: Path,
    *,
    protocol_text: str | None = None,
    universe_id: str = "U2",
    domain: str = "tradfi",
    inherited_by_domain: dict[str, int] | None = None,
    hypothesis_id: str = "H-9001",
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
            f"burned_through = {burned_through}\n",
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

    # Hypothesis card
    segs = segments_planned if segments_planned is not None else ["confirmation"]
    lines = [
        f'id = "{hypothesis_id}"',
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
        lines.extend(
            [
                "[thresholds]",
                f"t_stat = {card_t_stat}",
                f"deflated_sharpe = {card_dsr}",
                f"pbo = {card_pbo}",
                f"cost_multiplier = {card_cost_mult}",
            ]
        )
    (root / f"registry/hypotheses/{hypothesis_id}.toml").write_text(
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
    """Build synthetic series with controlled AR(lag) autocorrelation and exact target `t_hac`.

    `target_t_hac` is hit on the production statistic: by default the Gate D effective HAC t
    with the `max(Bartlett, EWC(12))` long-run variance floor. An optional slow sine wave
    (`wave_cycles` full cycles over the sample) injects low-frequency drift that Bartlett's
    20-lag window and lag-1 autocorrelation barely see but EWC captures.
    """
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
    """Zero-mean slow regime drift: sqrt(1-w)*e_t + sqrt(w)*z_t with z_t = 0.99*z_{t-1} + eta.

    Mirrors the Gate D calibration grid (`slow_drift_0050` = weight 0.005): long-run variance
    ratio ~ (1-w) + w*(1+phi)/(1-phi) ~ 1.99, most of it beyond Bartlett's 20-lag window.
    """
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
    periods = 2012
    ppy = 252.0
    m_trials = 5
    sqrt_rho = math.sqrt(0.50)
    sqrt_1mr = math.sqrt(0.50)
    u2_dates = _business_dates(date(2016, 1, 4), date(2023, 12, 29), target_count=periods)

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
        res = verdict.adjudicate_protocol(
            cand,
            return_dates=u2_dates,
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=ppy,
            return_basis="self_financing_long_short",
            peer_return_series=peers,
            missing_series_trials=0,
            stressed_cost_returns=cand,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            pbo=0.0,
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
            status="registered",
            mechanism_exception="g4_fwer_regression_mech",
            card_t_stat=2.85,
            ledger_trials=[
                {
                    "type": "trial",
                    "hypothesis": "H-9001",
                    "study": "fwer_regression",
                    "segment": "confirmation",
                    "params": {},
                    "note": "regression family",
                    "tests": 5,
                }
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
    assert spec.max_calendar_gap_days_floor == 14
    assert spec.max_calendar_gap_period_multiplier == pytest.approx(1.5)
    assert spec.max_segment_boundary_slack_days_floor == 7
    assert spec.max_segment_boundary_slack_period_multiplier == pytest.approx(1.2)
    assert spec.allowed_return_bases == ("excess_over_risk_free", "self_financing_long_short")
    assert spec.segments == ("exploration", "confirmation", "vault", "forward")
    assert spec.effective_trials_method == "mc_max_equivalent_bldp"
    assert spec.mc_draws == 4000
    assert spec.confidence_z == pytest.approx(2.0)
    assert len(spec.protocol_sha256) == 64

    raw_text = _REAL_PROTOCOL.read_text(encoding="utf-8")

    # Non-HAC statistic_basis MUST be refused; so must the pre-Gate-D Bartlett-only basis.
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
        (
            'allowed_return_bases = ["excess_over_risk_free", "self_financing_long_short"]',
            "allowed_return_bases",
        ),
    ]:
        missing_file = tmp_path / f"missing_{key_name}.toml"
        missing_file.write_text(raw_text.replace(needle, ""), encoding="utf-8")
        with pytest.raises(ValueError, match=key_name):
            verdict.load_protocol_spec(missing_file)

    # Out-of-range Gate D parameters MUST fail closed.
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
    ]:
        bad_file = tmp_path / f"bad_{key_name}.toml"
        bad_file.write_text(raw_text.replace(needle, bad), encoding="utf-8")
        with pytest.raises(ValueError, match=key_name):
            verdict.load_protocol_spec(bad_file)

    # Editing a file in-place (even within the same millisecond) immediately updates spec & hash.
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
    dates = _business_dates(date(2016, 1, 4), date(2023, 12, 29), target_count=1000)

    repo_default = _write_temp_repo(
        tmp_path / "repo_default",
        inherited_by_domain={"tradfi": 0},
        card_t_stat=3.0,
    )
    series = _series_with_target_t_hac(
        n=1000, periods_per_year=252.0, phi=0.0, target_t_hac=3.20, seed=101
    )
    res_default = verdict.adjudicate_protocol(
        series,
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
        repo_root=repo_default,
    )
    assert res_default.passed
    assert res_default.verdict == "通过"
    assert res_default.verdict in studies.VERDICTS
    assert not res_default.uses_official_repo_registry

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
    # Test files are allowed to pass temp paths.
    assert code_check._verdict_override_violations("tests/test_verdict.py", bad_src) == []


def test_b1_condition_c_lag1_and_high_order_lrr20_block_mechanism_exception(
    tmp_path: Path,
) -> None:
    """B1 + Condition C + Gate D: lag-1 > 0.30 OR LRR(20) > 2.0 blocks `t >= 2.85`."""
    dates = _business_dates(date(2016, 1, 4), date(2023, 12, 29), target_count=1000)
    repo = _write_temp_repo(
        tmp_path / "repo_mech",
        inherited_by_domain={"tradfi": 0},
        mechanism_exception="structural_carry_mechanism",
        card_t_stat=2.85,
    )

    def _adj(series: list[float], **extra: object) -> verdict.ProtocolVerdict:
        return verdict.adjudicate_protocol(
            series,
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
            repo_root=repo,
            **extra,
        )

    # 1) Mild AR(1) phi=0.15 (lag-1 <= 0.30, LRR(20) <= 2.0, LRR_EWC(12) <= 2.0):
    #    effective t_hac ≈ 2.92 PASSES the 2.85 mechanism tier; ≈ 2.75 FAILS it.
    mild_ar = _series_with_target_t_hac(
        n=1000, periods_per_year=252.0, phi=0.15, target_t_hac=2.92, seed=202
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
        n=1000, periods_per_year=252.0, phi=0.15, target_t_hac=2.75, seed=202
    )
    res_mild_low = _adj(mild_ar_low)
    assert res_mild_low.mechanism_exception_applied
    assert not res_mild_low.passed
    assert "t_stat_hac" in res_mild_low.failed_gates

    # 2) Strong lag-1 AR(1) phi=0.45 with t_hac ≈ 2.75 -> DENIED by lag-1 (> 0.30).
    strong_ar1 = _series_with_target_t_hac(
        n=1000, periods_per_year=252.0, phi=0.45, target_t_hac=2.75, seed=303
    )
    assert verdict.sample_lag1_autocorr(strong_ar1) > 0.30
    res_ar1_fail = verdict.adjudicate_protocol(
        strong_ar1,
        return_dates=dates,
        hypothesis_id="H-9001",
        segment="confirmation",
        periods_per_year=252.0,
        return_basis="self_financing_long_short",
        peer_return_series=(),
        missing_series_trials=0,
        stressed_cost_returns=strong_ar1,
        stressed_cost_multiplier=2.0,
        param_perturbation_sign_preserved=True,
        repo_root=repo,
    )
    assert not res_ar1_fail.passed
    assert not res_ar1_fail.mechanism_exception_applied
    assert res_ar1_fail.effective_t_threshold == pytest.approx(3.0)
    assert res_ar1_fail.mechanism_exception_denied_reason is not None
    assert "滞后 1 阶" in res_ar1_fail.mechanism_exception_denied_reason

    # 3) B1 adversarial lag-2 AR (`x_t = 0.50 * x_{t-2} + e`): lag-1 ≈ 0 <= 0.30, LRR(20) > 2.0!
    lag2_ar = _series_with_target_t_hac(
        n=1000, periods_per_year=252.0, phi=0.50, target_t_hac=2.75, seed=606, lag=2
    )
    assert abs(verdict.sample_lag1_autocorr(lag2_ar)) < 0.15
    assert engine.long_run_ratio(lag2_ar, 20) > 2.0
    res_lag2_blocked = verdict.adjudicate_protocol(
        lag2_ar,
        return_dates=dates,
        hypothesis_id="H-9001",
        segment="confirmation",
        periods_per_year=252.0,
        return_basis="self_financing_long_short",
        peer_return_series=(),
        missing_series_trials=0,
        stressed_cost_returns=lag2_ar,
        stressed_cost_multiplier=2.0,
        param_perturbation_sign_preserved=True,
        repo_root=repo,
    )
    assert not res_lag2_blocked.passed
    assert not res_lag2_blocked.mechanism_exception_applied
    assert res_lag2_blocked.effective_t_threshold == pytest.approx(3.0)
    assert res_lag2_blocked.mechanism_exception_denied_reason is not None
    assert "LRR(20)" in res_lag2_blocked.mechanism_exception_denied_reason
    assert "t_stat_hac" in res_lag2_blocked.failed_gates

    # Same lag-2 AR series with t_hac ≈ 3.35 still passes default 3.0 tier!
    lag2_ar_pass = _series_with_target_t_hac(
        n=1000, periods_per_year=252.0, phi=0.50, target_t_hac=3.35, seed=606, lag=2
    )
    res_lag2_pass = verdict.adjudicate_protocol(
        lag2_ar_pass,
        return_dates=dates,
        hypothesis_id="H-9001",
        segment="confirmation",
        periods_per_year=252.0,
        return_basis="self_financing_long_short",
        peer_return_series=(),
        missing_series_trials=0,
        stressed_cost_returns=lag2_ar_pass,
        stressed_cost_multiplier=2.0,
        param_perturbation_sign_preserved=True,
        repo_root=repo,
    )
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
        res_tight_lrr = verdict.adjudicate_protocol(
            mild_ar,
            return_dates=dates,
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=mild_ar,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            protocol_path=tight_lrr_proto,
            repo_root=repo,
        )
        assert not res_tight_lrr.mechanism_exception_applied
        assert res_tight_lrr.effective_t_threshold == pytest.approx(3.0)


def test_gate_d_slow_drift_invisible_to_bartlett_is_denied_and_deflated_by_ewc(
    tmp_path: Path,
) -> None:
    """Gate D (Decision 0041): slow low-frequency drift with lag-1 <= 0.30 and LRR(20) <= 2.0
    but LRR_EWC(12) > 2.0 MUST be denied the 2.85 tier AND deflated via the EWC floor."""
    dates = _business_dates(date(2016, 1, 4), date(2023, 12, 29), target_count=1000)
    repo = _write_temp_repo(
        tmp_path / "repo_drift",
        inherited_by_domain={"tradfi": 0},
        mechanism_exception="structural_carry_mechanism",
        card_t_stat=2.85,
    )
    drift = _series_with_target_t_hac(
        n=1000,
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
        repo_root=repo,
    )
    # Denied: only the EWC criterion fires.
    assert not res.mechanism_exception_applied
    assert res.mechanism_exception_denied_reason is not None
    assert "LRR_EWC(12)" in res.mechanism_exception_denied_reason
    assert "滞后 1 阶" not in res.mechanism_exception_denied_reason
    assert "LRR(20)" not in res.mechanism_exception_denied_reason
    assert res.effective_t_threshold == pytest.approx(3.0)
    assert not res.passed
    assert "t_stat_hac" in res.failed_gates
    assert res.ewc_long_run_ratio == pytest.approx(ewc12)

    # Deflated: the effective variance ratio is the EWC floor, not the Bartlett estimate.
    ev = res.evaluation
    assert ev.ewc_long_run_ratio == pytest.approx(ewc12)
    assert ev.autocorrelation_factor == pytest.approx(max(ev.bartlett_long_run_ratio, ewc12))
    assert ev.autocorrelation_factor > ev.bartlett_long_run_ratio
    bartlett_only = calibration.evaluate_return_series(drift, periods_per_year=252.0, trials=1)
    assert bartlett_only.ewc_long_run_ratio is None
    assert bartlett_only.t_stat_hac > 3.0 > ev.t_stat_hac
    # Pre-Gate-D Bartlett-only statistic would have passed even the default 3.0 tier.
    assert bartlett_only.t_stat_hac == pytest.approx(
        ev.t_stat_hac * math.sqrt(ev.autocorrelation_factor / ev.bartlett_long_run_ratio)
    )

    d = res.to_dict()
    assert d["ewc_long_run_variance_nu"] == 12
    assert d["ewc_long_run_ratio"] == pytest.approx(ewc12, abs=1e-6)
    assert d["bartlett_long_run_ratio"] == pytest.approx(ev.bartlett_long_run_ratio, abs=1e-6)

    # Loosening the EWC denial bound in protocol.toml (all else equal) flips denial off.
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
        protocol_path=loose_ewc,
        repo_root=repo,
    )
    assert res_loose.mechanism_exception_applied
    assert res_loose.effective_t_threshold == pytest.approx(2.85)


def test_b2_s1_s3_s4_s5_c1_strict_registry_ledger_window_basis_and_degenerate_peers(
    tmp_path: Path,
) -> None:
    """Comprehensive verification of B2, S1, S3, S4, S5, and C1."""
    # 1) Live integration against REAL repo (H-0002, U1, exploration: 7 ledger trials, 9 inherited).
    u1_exp_dates = _business_dates(date(2019, 12, 1), date(2024, 1, 31), target_count=1000)
    u1_series = _series_with_target_t_hac(
        n=1000, periods_per_year=365.0, phi=0.0, target_t_hac=4.20, seed=701
    )
    live_res = verdict.adjudicate_protocol(
        u1_series,
        return_dates=u1_exp_dates,
        hypothesis_id="H-0002",
        segment="exploration",
        periods_per_year=365.0,
        return_basis="self_financing_long_short",
        peer_return_series=(),
        missing_series_trials=6,  # 1 + 0 + 6 == 7 (T-0003 tests=4 + T-0004 + T-0005 + T-0006)
        stressed_cost_returns=[x - 0.0001 for x in u1_series],
        stressed_cost_multiplier=2.0,
        param_perturbation_sign_preserved=True,
        pbo=0.05,
    )
    assert live_res.uses_official_repo_protocol
    assert live_res.uses_official_repo_registry
    assert live_res.inherited_trials == 9
    assert live_res.ledger_segment_trials == 7
    assert live_res.effective_trials_total == 9 + live_res.effective_trials_mc + 6
    assert len(live_res.returns_sha256) == 64

    # 2) U2 multi-trial repo (real inherited tradfi=10, ledger=5, PBO, card mult=2.5).
    u2_dates = _business_dates(date(2016, 1, 4), date(2023, 12, 29), target_count=600)
    series = _series_with_target_t_hac(
        n=600, periods_per_year=252.0, phi=0.0, target_t_hac=4.20, seed=505
    )
    rng = random.Random(506)
    peer1 = [0.8 * x + 0.6 * rng.gauss(0.0, 1.0) for x in series]
    peer2 = [rng.gauss(0.0, 1.0) for _ in range(600)]
    flat_peer = [0.007] * 600  # S5: degenerate constant non-zero peer

    repo_u2 = _write_temp_repo(
        tmp_path / "repo_u2",
        universe_id="U2",
        domain="tradfi",
        card_pbo=0.08,
        card_cost_mult=2.5,
        ledger_trials=[
            {
                "type": "trial",
                "hypothesis": "H-9001",
                "study": "u2_study",
                "segment": "confirmation",
                "params": {},
                "note": "5 trials total",
                "tests": 5,
            }
        ],
    )

    # S5 + S1 + C1: degenerate peer auto-demoted to missing (+1), peer order invariant, returns SHA.
    res_a = verdict.adjudicate_protocol(
        series,
        return_dates=u2_dates,
        hypothesis_id="H-9001",
        segment="confirmation",
        periods_per_year=252.0,
        return_basis="excess_over_risk_free",
        risk_free_series_id="us_treasury_3m_cmt",
        peer_return_series=[peer1, peer2, flat_peer],
        missing_series_trials=1,  # 1 + 3 + 1 == 5
        stressed_cost_returns=[x - 0.0001 for x in series],
        stressed_cost_multiplier=2.5,
        param_perturbation_sign_preserved=True,
        pbo=0.06,
        repo_root=repo_u2,
    )
    res_b = verdict.adjudicate_protocol(
        [(-0.0 if x == 0.0 else x) for x in series],
        return_dates=u2_dates,
        hypothesis_id="H-9001",
        segment="confirmation",
        periods_per_year=252.0,
        return_basis="excess_over_risk_free",
        risk_free_series_id="us_treasury_3m_cmt",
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
    assert res_a.missing_series_trials == 2  # 1 explicit + 1 degenerate peer
    assert res_a.effective_trials_total == 10 + res_a.effective_trials_mc + 2
    assert res_a.to_dict() == res_b.to_dict()
    assert res_a.returns_sha256 == res_b.returns_sha256
    assert res_a.derived_mc_seed == res_b.derived_mc_seed
    payload = json.loads(json.dumps(res_a.to_dict(), ensure_ascii=False))
    assert payload["risk_free_series_id"] == "us_treasury_3m_cmt"
    assert payload["returns_sha256"] == res_a.returns_sha256

    # C-1: 1-ULP perturbation changes returns_sha256 but keeps protocol-only mc_seed identical!
    series_1ulp = [math.nextafter(series[0], math.inf), *series[1:]]
    res_1ulp = verdict.adjudicate_protocol(
        series_1ulp,
        return_dates=u2_dates,
        hypothesis_id="H-9001",
        segment="confirmation",
        periods_per_year=252.0,
        return_basis="excess_over_risk_free",
        risk_free_series_id="us_treasury_3m_cmt",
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

    # B2 abuse checks:
    # (a) Omitting peers so count != ledger (5) -> MUST fail closed!
    with pytest.raises(ValueError, match="账本不一致"):
        verdict.adjudicate_protocol(
            series,
            return_dates=u2_dates,
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.5,
            param_perturbation_sign_preserved=True,
            pbo=0.06,
            repo_root=repo_u2,
        )

    # (b) Omitting PBO when peers/missing exist -> MUST fail closed!
    with pytest.raises(ValueError, match="回测过拟合概率 pbo"):
        verdict.adjudicate_protocol(
            series,
            return_dates=u2_dates,
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=[peer1, peer2, flat_peer],
            missing_series_trials=1,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.5,
            param_perturbation_sign_preserved=True,
            pbo=None,
            repo_root=repo_u2,
        )

    # (c) Stress cost multiplier below card's 2.5 -> MUST fail closed!
    with pytest.raises(ValueError, match="stressed_cost_multiplier"):
        verdict.adjudicate_protocol(
            series,
            return_dates=u2_dates,
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=[peer1, peer2, flat_peer],
            missing_series_trials=1,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            pbo=0.06,
            repo_root=repo_u2,
        )

    # (d) Failing robustness gates: 2.5x cost negative, PBO > card 0.08, perturbation flip.
    res_rob_fail = verdict.adjudicate_protocol(
        series,
        return_dates=u2_dates,
        hypothesis_id="H-9001",
        segment="confirmation",
        periods_per_year=252.0,
        return_basis="self_financing_long_short",
        peer_return_series=[peer1, peer2, flat_peer],
        missing_series_trials=1,
        stressed_cost_returns=[-0.001] * 600,
        stressed_cost_multiplier=2.5,
        param_perturbation_sign_preserved=False,
        pbo=0.09,  # <= protocol 0.10, but > card 0.08!
        repo_root=repo_u2,
    )
    assert not res_rob_fail.passed
    assert set(res_rob_fail.failed_gates) >= {"cost_multiplier", "param_perturbation", "pbo"}

    # (e) S4: raw_total_return and missing risk_free_series_id MUST fail closed!
    with pytest.raises(ValueError, match="return_basis"):
        verdict.adjudicate_protocol(
            series,
            return_dates=u2_dates,
            hypothesis_id="H-9001",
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
            return_dates=u2_dates,
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="excess_over_risk_free",
            peer_return_series=[peer1, peer2, flat_peer],
            missing_series_trials=1,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.5,
            param_perturbation_sign_preserved=True,
            pbo=0.06,
            repo_root=repo_u2,
        )

    # (f) S3: window coverage, min periods, boundaries, interior gap, naive dt, monthly!
    repo_single = _write_temp_repo(tmp_path / "repo_single", inherited_by_domain={"tradfi": 0})
    with pytest.raises(ValueError, match="最短要求"):
        verdict.adjudicate_protocol(
            series[:20],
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
            repo_root=repo_single,
        )
    # Cherry-picked sub-slice 2018..2020 of 2016..2023 confirmation segment -> refused!
    sub_dates = _business_dates(date(2018, 1, 2), date(2020, 12, 31), target_count=600)
    with pytest.raises(ValueError, match="未完整覆盖"):
        verdict.adjudicate_protocol(
            series,
            return_dates=sub_dates,
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=series,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            repo_root=repo_single,
        )
    # Out-of-segment leakage (starts in 2015) -> refused!
    leak_dates = [date(2015, 12, 30), *u2_dates[1:]]
    with pytest.raises(ValueError, match="越出了"):
        verdict.adjudicate_protocol(
            series,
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
            repo_root=repo_single,
        )
    # Naive datetime refused; UTC datetime accepted.
    naive_dts = [datetime(d.year, d.month, d.day) for d in u2_dates]
    with pytest.raises(ValueError, match="时区"):
        verdict.adjudicate_protocol(
            series,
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
            repo_root=repo_single,
        )
    utc_dts = [datetime(d.year, d.month, d.day, 21, 0, tzinfo=UTC) for d in u2_dates]
    assert verdict.adjudicate_protocol(
        series,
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
        repo_root=repo_single,
    ).passed

    # Interior gap > 14 days on daily cadence refused!
    gapped_dates = [d for d in u2_dates if not (date(2019, 3, 1) <= d <= date(2019, 3, 25))]
    with pytest.raises(ValueError, match="缺口达"):
        verdict.adjudicate_protocol(
            series[: len(gapped_dates)],
            return_dates=gapped_dates,
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=series[: len(gapped_dates)],
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            repo_root=repo_single,
        )

    # Monthly cadence (96 months across 2016..2023) works cleanly; skipping 1 full month fails!
    m_dates = _monthly_dates(2016, 2023)
    m_series = _series_with_target_t_hac(
        n=len(m_dates), periods_per_year=12.0, phi=0.0, target_t_hac=3.60, seed=808
    )
    assert verdict.adjudicate_protocol(
        m_series,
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
        repo_root=repo_single,
    ).passed
    m_dates_skip = [*m_dates[:20], *m_dates[21:]]
    with pytest.raises(ValueError, match="缺口达"):
        verdict.adjudicate_protocol(
            m_series[: len(m_dates_skip)],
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
            repo_root=repo_single,
        )

    # (g) Draft card on confirmation, burned family on confirmation, and flat constant candidate.
    repo_draft = _write_temp_repo(tmp_path / "repo_draft", status="draft")
    with pytest.raises(ValueError, match="registered 或 confirmed"):
        verdict.adjudicate_protocol(
            series,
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
            repo_root=repo_burned,
        )

    # Constant non-zero IEEE-754 float roundoff candidate MUST fail closed.
    for const_val in (0.0, 0.01, 0.007):
        flat = verdict.adjudicate_protocol(
            [const_val] * len(u2_dates),
            return_dates=u2_dates,
            hypothesis_id="H-9001",
            segment="confirmation",
            periods_per_year=252.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=[const_val] * len(u2_dates),
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            repo_root=repo_single,
        )
        assert not flat.passed
        assert flat.effective_trials_total == 1
        assert "t_stat_hac" in flat.failed_gates

    # (h) Corrupted ledger hash chain & missing hypothesis trial in ledger MUST fail closed.
    repo_bad_chain = _write_temp_repo(tmp_path / "repo_bad_chain")
    lpath = repo_bad_chain / "registry/ledger/trials.jsonl"
    lpath.write_text(lpath.read_text("utf-8").replace("test trial", "tampered"), encoding="utf-8")
    with pytest.raises(ValueError, match="哈希链损坏"):
        verdict.adjudicate_protocol(
            series,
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
            repo_root=repo_bad_chain,
        )

    repo_no_trial = _write_temp_repo(tmp_path / "repo_no_trial", ledger_trials=[])
    with pytest.raises(ValueError, match="不存在"):
        verdict.adjudicate_protocol(
            series,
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
            repo_root=repo_no_trial,
        )

    # (i) M2 / N5: Forward segment MUST fail closed until Decision 0030 forward rules land.
    repo_fwd = _write_temp_repo(
        tmp_path / "repo_fwd",
        inherited_by_domain={"tradfi": 0},
        segments_planned=["forward"],
        registered_at="2026-12-15",
        ledger_trials=[
            {
                "type": "trial",
                "hypothesis": "H-9001",
                "study": "fwd_study",
                "segment": "forward",
                "params": {},
                "note": "forward test",
            }
        ],
    )
    fwd_dates = [date(2026, 12, 16) + timedelta(days=i) for i in range(60)]
    fwd_series = _series_with_target_t_hac(
        n=60, periods_per_year=365.0, phi=0.0, target_t_hac=3.60, seed=909
    )
    with pytest.raises(ValueError, match="前向裁决规则尚未由决策定义"):
        verdict.adjudicate_protocol(
            fwd_series,
            return_dates=fwd_dates,
            hypothesis_id="H-9001",
            segment="forward",
            periods_per_year=365.0,
            return_basis="self_financing_long_short",
            peer_return_series=(),
            missing_series_trials=0,
            stressed_cost_returns=fwd_series,
            stressed_cost_multiplier=2.0,
            param_perturbation_sign_preserved=True,
            repo_root=repo_fwd,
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
                repo_root=bad_repo,
            )


def test_production_verdict_worst_case_fwer_regression_2000_reps() -> None:
    """Decision 0038 Condition A #3 + Model B S2: 2,000-rep U2 `ar1_pos` mechanism regression."""
    spec = verdict.load_protocol_spec()
    hits, mech_applied, _, n_total = _run_parallel_fwer(
        total_reps=2000, base_seed=20261202, noise_kind="ar1_pos"
    )
    assert n_total == 2000
    # Most ar1_pos(0.25) reps genuinely exercise the t >= 2.85 mechanism tier. True LRR is
    # (1+0.25)/(1-0.25) = 1.67, so the noisy EWC(12) estimate exceeds 2.0 in roughly a quarter
    # of reps (Gate D, Decision 0041) and those are correctly denied.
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
    # LRR(20) > 2.0 MUST block mechanism downgrade on >90% of lag-2 AR(0.50) replications.
    assert mech_denied / n_total > 0.90

    wilson_hi = _wilson_upper(hits, n_total)
    assert wilson_hi < spec.nominal_fwer_cap, (
        f"生产裁决函数在隔日自相关对抗格（lag-2 AR 0.50）纯噪声 FWER 超标："
        f"{hits}/{n_total} = {hits / n_total:.2%}，95% Wilson 上界 {wilson_hi:.2%} "
        f">= 名义上限 {spec.nominal_fwer_cap:.2%}"
    )


def test_production_verdict_slow_drift_fwer_regression_2000_reps() -> None:
    """Gate D (Decision 0041): 2,000-rep U2 `slow_drift 0.50%` mechanism-tier regression.

    Pure-noise families with 0.5% variance share in a phi = 0.99 regime drift (true long-run
    variance ratio ~ 1.99, mostly beyond Bartlett's 20-lag window). Pre-Gate-D production
    measured ~11.6% here; the EWC(12) floor + 2.85 tier must keep the 95% Wilson upper < 5%.
    """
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
