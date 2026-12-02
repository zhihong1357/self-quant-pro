"""Reproduce every number in `docs/g3-calibration.md` using frozen `config/protocol.toml`.

100% pure synthetic RNG. Zero third-party market data touched. Zero trials spent.

Usage:
    uv run python scripts/g3_calibration.py --part u1
    uv run python scripts/g3_calibration.py --part u2
    uv run python scripts/g3_calibration.py --part stress
    uv run python scripts/g3_calibration.py --part kill
    uv run python scripts/g3_calibration.py --part all
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from sqp import config
from sqp.research import calibration, gates

REGIMES = ("gaussian", "fat_tail_t4", "ar1_pos", "fat_tail_ar1")
REPO_ROOT = Path(__file__).resolve().parents[1]


def load_frozen_params() -> dict:
    """Read frozen G3 parameters directly from `config/protocol.toml`."""
    proto = config.load_protocol((REPO_ROOT / config.PROTOCOL_PATH).read_text(encoding="utf-8"))
    th = proto["thresholds"]
    eff = proto["effective_trials"]
    ks = proto["kill_switch"]
    return {
        "t_default": float(th["t_stat"]),
        "t_mech": float(th["t_stat_with_mechanism"]),
        "dsr": float(th["deflated_sharpe"]),
        "drop_best_periods": int(th["drop_best_periods"]),
        "min_quarters": int(th["min_positive_quarters"]),
        "neff_draws": int(eff["mc_draws"]),
        "haircut": float(ks["haircut"]),
        "target_false_retire_rate": float(ks["target_false_retire_rate"]),
    }


def wilson_ci(k: int, n: int, z: float = 1.959963984540054) -> tuple[float, float]:
    """Exact 95% Wilson score confidence interval for proportion `k / n`."""
    if n <= 0:
        return (0.0, 1.0)
    p = k / n
    denom = 1.0 + (z * z) / n
    center = (p + (z * z) / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * n)) / n)) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(q * (len(sorted_vals) - 1))))
    return sorted_vals[idx]


def _run_regime_chunk(args: tuple) -> dict:
    """Run one slice of replications for `(scenario, regime)` using frozen `sqp` functions."""
    (
        scenario_name,
        regime,
        periods,
        ppy,
        trials_per_rep,
        pairwise_corr,
        params,
        rep_start,
        rep_count,
        base_seed,
    ) = args

    sqrt_rho = math.sqrt(pairwise_corr)
    sqrt_1mr = math.sqrt(1.0 - pairwise_corr)
    t_def = params["t_default"]
    t_mech = params["t_mech"]
    dsr_min = params["dsr"]
    drop_k = params["drop_best_periods"]
    min_q = params["min_quarters"]
    neff_draws = params["neff_draws"]

    counts = {
        "raw_t_default": 0,
        "dsr_raw_only": 0,
        "hac_t_mech_only": 0,
        "fwer_default_any": 0,
        "fwer_mech_any": 0,
        "best_sr_default": 0,
        "best_sr_mech": 0,
    }
    neff_vals: list[int] = []
    best_t_hac: list[float] = []
    best_sharpe: list[float] = []

    for offset in range(rep_count):
        rep_idx = rep_start + offset
        rng = random.Random(base_seed + rep_idx * 1009)
        if trials_per_rep == 1 or pairwise_corr == 0.0:
            series_list = [
                calibration.generate_null_returns(periods, regime=regime, rng=rng)
                for _ in range(trials_per_rep)
            ]
        else:
            common = calibration.generate_null_returns(periods, regime=regime, rng=rng)
            series_list = []
            for _ in range(trials_per_rep):
                idio = calibration.generate_null_returns(periods, regime=regime, rng=rng)
                series_list.append(
                    [sqrt_rho * c + sqrt_1mr * u for c, u in zip(common, idio, strict=True)]
                )

        if trials_per_rep == 1:
            n_eff = 1
        else:
            n_eff = calibration.effective_independent_trials(
                series_list, mc_draws=neff_draws, seed=base_seed + rep_idx
            ).conservative_trials
        neff_vals.append(n_eff)

        evals = [
            calibration.evaluate_return_series(
                s,
                periods_per_year=ppy,
                trials=n_eff,
                drop_best_periods=drop_k,
            )
            for s in series_list
        ]

        best_sr = max(evals, key=lambda e: e.sharpe_annual)
        best_t = max(evals, key=lambda e: e.t_stat_hac)
        best_t_hac.append(best_t.t_stat_hac)
        best_sharpe.append(best_sr.sharpe_annual)

        if any(e.t_stat >= t_def for e in evals):
            counts["raw_t_default"] += 1
        if any(e.dsr_raw >= dsr_min for e in evals):
            counts["dsr_raw_only"] += 1
        if any(e.t_stat_hac >= t_mech for e in evals):
            counts["hac_t_mech_only"] += 1

        if any(
            e.t_stat_hac >= t_def
            and e.dsr_hac >= dsr_min
            and e.drop_best_positive
            and e.positive_quarters >= min_q
            for e in evals
        ):
            counts["fwer_default_any"] += 1
        if any(
            e.t_stat_hac >= t_mech
            and e.dsr_hac >= dsr_min
            and e.drop_best_positive
            and e.positive_quarters >= min_q
            for e in evals
        ):
            counts["fwer_mech_any"] += 1

        if (
            best_sr.t_stat_hac >= t_def
            and best_sr.dsr_hac >= dsr_min
            and best_sr.drop_best_positive
            and best_sr.positive_quarters >= min_q
        ):
            counts["best_sr_default"] += 1
        if (
            best_sr.t_stat_hac >= t_mech
            and best_sr.dsr_hac >= dsr_min
            and best_sr.drop_best_positive
            and best_sr.positive_quarters >= min_q
        ):
            counts["best_sr_mech"] += 1

    return {
        "scenario": scenario_name,
        "regime": regime,
        "n": rep_count,
        "counts": counts,
        "neff_vals": neff_vals,
        "best_t_hac": best_t_hac,
        "best_sharpe": best_sharpe,
    }


def run_fwer_scenario(
    *,
    name: str,
    periods: int,
    ppy: float,
    trials: int,
    rho: float,
    replications: int,
    seed: int,
    params: dict,
    workers: int,
    regimes: tuple[str, ...] = REGIMES,
) -> dict:
    """Run selected noise regimes for one FWER scenario and return structured stats."""
    t_start = time.perf_counter()
    chunks_per_regime = max(1, workers)
    tasks: list[tuple] = []
    for r_idx, regime in enumerate(REGIMES):
        if regime not in regimes:
            continue
        rseed = seed + r_idx * 10_000
        base_size = replications // chunks_per_regime
        rem = replications % chunks_per_regime
        cursor = 0
        for c_idx in range(chunks_per_regime):
            c_n = base_size + (1 if c_idx < rem else 0)
            if c_n > 0:
                tasks.append((name, regime, periods, ppy, trials, rho, params, cursor, c_n, rseed))
                cursor += c_n

    raw_chunks: list[dict] = []
    if workers > 1 and len(tasks) > 1:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            for res in pool.map(_run_regime_chunk, tasks):
                raw_chunks.append(res)
    else:
        for task in tasks:
            raw_chunks.append(_run_regime_chunk(task))

    regimes_out: dict[str, dict] = {}
    for regime in regimes:
        parts = [c for c in raw_chunks if c["regime"] == regime]
        n_tot = sum(p["n"] for p in parts)
        merged = {k: sum(p["counts"][k] for p in parts) for k in parts[0]["counts"]}
        neffs = [v for p in parts for v in p["neff_vals"]]
        t_hacs = sorted(v for p in parts for v in p["best_t_hac"])
        sharpes = sorted(v for p in parts for v in p["best_sharpe"])
        gates_out = {}
        for k, cnt in merged.items():
            lo, hi = wilson_ci(cnt, n_tot)
            gates_out[k] = {
                "hits": cnt,
                "rate": round(cnt / n_tot, 5),
                "ci95": [round(lo, 5), round(hi, 5)],
            }
        regimes_out[regime] = {
            "replications": n_tot,
            "mean_effective_trials": round(sum(neffs) / len(neffs), 3),
            "p95_best_t_hac": round(_quantile(t_hacs, 0.95), 3),
            "p95_best_sharpe": round(_quantile(sharpes, 0.95), 3),
            "gates": gates_out,
        }

    return {
        "scenario": name,
        "meta": {
            "periods": periods,
            "periods_per_year": ppy,
            "trials_per_rep": trials,
            "pairwise_corr": rho,
            "replications": replications,
            "neff_draws": params["neff_draws"],
            "seed": seed,
        },
        "elapsed_seconds": round(time.perf_counter() - t_start, 2),
        "regimes": regimes_out,
    }


def _sim_ar1_path(n: int, mean: float, phi: float, rng: random.Random) -> list[float]:
    if phi == 0.0:
        return [mean + rng.gauss(0.0, 1.0) for _ in range(n)]
    innov_scale = math.sqrt(1.0 - phi * phi)
    e = rng.gauss(0.0, 1.0)
    out = [mean + e]
    for _ in range(1, n):
        e = phi * e + innov_scale * rng.gauss(0.0, 1.0)
        out.append(mean + e)
    return out


def _eval_kill_row(args: tuple) -> dict:
    (
        ppy,
        horizon_years,
        baseline_sharpe,
        haircut,
        target_fpr,
        ar1_phi,
        cal_reps,
        eval_paths,
        seed,
    ) = args
    horizon = max(1, round(horizon_years * ppy))
    sqrt_ppy = math.sqrt(ppy)
    mu_0 = (baseline_sharpe * haircut) / sqrt_ppy
    k = 0.5 * mu_0

    cal_5 = gates.calibrate_cusum_thresholds(
        baseline_sharpe_annual=baseline_sharpe,
        periods_per_year=ppy,
        horizon_years=horizon_years,
        target_false_retire_rate=target_fpr,
        haircut=haircut,
        ar1_phi=ar1_phi,
        replications=cal_reps,
        seed=seed,
    )

    cal_rng = random.Random(seed + 101)
    healthy_max_dds: list[float] = []
    for _ in range(cal_reps):
        path = _sim_ar1_path(horizon, mu_0, ar1_phi, cal_rng)
        cum = 0.0
        peak = 0.0
        max_dd = 0.0
        for z in path:
            cum += z
            if cum > peak:
                peak = cum
            dd = (peak - cum) / sqrt_ppy
            if dd > max_dd:
                max_dd = dd
        healthy_max_dds.append(max_dd)
    healthy_max_dds.sort()
    dd_cap_50 = _quantile(healthy_max_dds, 1.0 - target_fpr)

    eval_rng = random.Random(seed + 999)
    state_means = {
        "healthy": mu_0,
        "dead_zero_edge": 0.0,
        "broken_neg_edge": -0.5 * mu_0,
    }
    eval_out: dict[str, dict] = {}
    for label, m_val in state_means.items():
        cusum_hits = 0
        cusum_times: list[int] = []
        dd_hits = 0
        dd_times: list[int] = []
        for _ in range(eval_paths):
            path = _sim_ar1_path(horizon, m_val, ar1_phi, eval_rng)
            s_c = 0.0
            cum = 0.0
            peak = 0.0
            t_c = -1
            t_d = -1
            for t, z in enumerate(path):
                s_c = max(0.0, s_c + (mu_0 - k) - z)
                cum += z
                if cum > peak:
                    peak = cum
                dd = (peak - cum) / sqrt_ppy
                if t_c < 0 and s_c >= cal_5.retire_h:
                    t_c = t + 1
                if t_d < 0 and dd >= dd_cap_50:
                    t_d = t + 1
            if t_c > 0:
                cusum_hits += 1
                cusum_times.append(t_c)
            if t_d > 0:
                dd_hits += 1
                dd_times.append(t_d)
        cusum_times.sort()
        dd_times.sort()
        eval_out[label] = {
            "pure_cusum_rate": round(cusum_hits / eval_paths, 4),
            "pure_cusum_median_bars": (cusum_times[len(cusum_times) // 2] if cusum_times else None),
            "pure_dd_rate": round(dd_hits / eval_paths, 4),
            "pure_dd_median_bars": dd_times[len(dd_times) // 2] if dd_times else None,
        }

    return {
        "periods_per_year": ppy,
        "horizon_years": horizon_years,
        "horizon_periods": horizon,
        "baseline_sharpe": baseline_sharpe,
        "ar1_phi": ar1_phi,
        "pure_cusum_5pct": {"warn_h": round(cal_5.warn_h, 1), "retire_h": round(cal_5.retire_h, 1)},
        "pure_dd_5pct": {"max_dd_sigma": round(dd_cap_50, 2)},
        "eval_paths": eval_paths,
        "eval": eval_out,
    }


def run_kill_switch_table(*, params: dict, cal_reps: int, eval_paths: int, workers: int) -> dict:
    """Reproduce all 10 rows of `docs/g3-calibration.md` §2."""
    t_start = time.perf_counter()
    specs = [
        (252.0, 5.0, 0.6, 0.0),
        (252.0, 5.0, 0.8, 0.0),
        (252.0, 5.0, 0.8, 0.25),
        (252.0, 5.0, 0.8, 0.50),
        (252.0, 5.0, 1.0, 0.0),
        (252.0, 5.0, 1.0, 0.25),
        (252.0, 5.0, 1.2, 0.25),
        (365.0, 3.0, 1.0, 0.0),
        (365.0, 3.0, 1.0, 0.25),
        (365.0, 3.0, 1.2, 0.25),
    ]
    tasks = [
        (
            ppy,
            hy,
            sr,
            params["haircut"],
            params["target_false_retire_rate"],
            phi,
            cal_reps,
            eval_paths,
            500_000 + idx * 1000,
        )
        for idx, (ppy, hy, sr, phi) in enumerate(specs)
    ]
    if workers > 1:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            rows = list(pool.map(_eval_kill_row, tasks))
    else:
        rows = [_eval_kill_row(t) for t in tasks]
    return {
        "elapsed_seconds": round(time.perf_counter() - t_start, 2),
        "cal_reps": cal_reps,
        "eval_paths": eval_paths,
        "rows": rows,
    }


def _fmt_fwer_markdown(doc: dict) -> str:
    m = doc["meta"]
    lines = [
        f"### {doc['scenario']}（{m['periods']} 期 / 年化 {m['periods_per_year']:g}，"
        f"M={m['trials_per_rep']}，ρ={m['pairwise_corr']:.2f}，"
        f"{m['replications']} 轮，mc_draws={m['neff_draws']}，耗时 {doc['elapsed_seconds']}s）",
        "",
        "| 噪声体制 | 平均 N_eff | 95% 最高 t_hac | 95% 最高夏普 | raw_t≥3.0 | dsr_raw≥0.95 "
        "| t_hac≥2.5 (单用) | 默认严格 FWER [95% CI] | 机制严格 FWER [95% CI] |",
        "|---|---:|---:|---:|---:|---:|---:|---|---|",
    ]
    for regime in doc["regimes"]:
        r = doc["regimes"][regime]
        g = r["gates"]
        d = g["fwer_default_any"]
        mc = g["fwer_mech_any"]
        lines.append(
            f"| `{regime}` | {r['mean_effective_trials']:.2f} | {r['p95_best_t_hac']:.3f} "
            f"| {r['p95_best_sharpe']:.2f} | {g['raw_t_default']['rate']:.2%} "
            f"| {g['dsr_raw_only']['rate']:.2%} | {g['hac_t_mech_only']['rate']:.2%} "
            f"| **{d['rate']:.2%}** `[{d['ci95'][0]:.2%}, {d['ci95'][1]:.2%}]` "
            f"| **{mc['rate']:.2%}** `[{mc['ci95'][0]:.2%}, {mc['ci95'][1]:.2%}]` |"
        )
    return "\n".join(lines)


def _fmt_kill_markdown(doc: dict) -> str:
    lines = [
        f"### 止损开关标定（标定 {doc['cal_reps']} 路径 / 样本外 {doc['eval_paths']} 路径，"
        f"耗时 {doc['elapsed_seconds']}s）",
        "",
        "| 宇宙 / 期限 | 基准夏普 | φ | 纯 CUSUM (warn/retire) | 纯 CUSUM 健康/死/反转（中位期数） "
        "| 纯回撤上限 | 纯回撤 健康/死/反转（中位期数） |",
        "|---|---:|---:|---:|---|---:|---|",
    ]
    for row in doc["rows"]:
        univ = "U2" if row["periods_per_year"] == 252.0 else "U1"
        c = row["pure_cusum_5pct"]
        ev = row["eval"]
        h, d, b = ev["healthy"], ev["dead_zero_edge"], ev["broken_neg_edge"]
        lines.append(
            f"| {univ} · {row['horizon_years']:g} 年 ({row['horizon_periods']}d) "
            f"| {row['baseline_sharpe']:.1f} | {row['ar1_phi']:.2f} "
            f"| {c['warn_h']:.1f} / {c['retire_h']:.1f} "
            f"| {h['pure_cusum_rate']:.1%} / {d['pure_cusum_rate']:.1%} / "
            f"{b['pure_cusum_rate']:.1%} ({d['pure_cusum_median_bars']}d) "
            f"| {row['pure_dd_5pct']['max_dd_sigma']:.2f}σ "
            f"| {h['pure_dd_rate']:.1%} / {d['pure_dd_rate']:.1%} / "
            f"{b['pure_dd_rate']:.1%} ({d['pure_dd_median_bars']}d) |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="复现 docs/g3-calibration.md 全部校准表格")
    parser.add_argument(
        "--part",
        choices=("u1", "u2", "stress", "kill", "all"),
        default="all",
        help="要运行的校准分部",
    )
    parser.add_argument(
        "--regimes",
        default=",".join(REGIMES),
        help="逗号分隔的噪声体制子集（按固定体制索引取种，拆跑与全跑逐比特一致）",
    )
    parser.add_argument("--replications", type=int, default=None, help="覆盖 FWER 重复轮数")
    parser.add_argument("--kill-cal-reps", type=int, default=3000, help="止损标定路径数")
    parser.add_argument("--kill-eval-paths", type=int, default=5000, help="止损样本外评估路径数")
    parser.add_argument(
        "--workers",
        type=int,
        default=max(1, min(4, os.cpu_count() or 1)),
        help="并行进程数",
    )
    parser.add_argument("--json-out", type=Path, default=None, help="可选：输出完整 JSON 路径")
    args = parser.parse_args(argv)

    selected_regimes = tuple(r.strip() for r in args.regimes.split(",") if r.strip())
    unknown = [r for r in selected_regimes if r not in REGIMES]
    if not selected_regimes or unknown:
        raise SystemExit(f"未知体制：{unknown}，可选：{REGIMES}")

    params = load_frozen_params()
    fwer_specs = {
        "u1": ("U1_639d_M9_rho50", 639, 365.0, 9, 0.50, 5000, 100_000),
        "u2": ("U2_2012d_M5_rho50", 2012, 252.0, 5, 0.50, 5000, 210_000),
        "stress": ("U2_2012d_M10_rho85_stress", 2012, 252.0, 10, 0.85, 2000, 320_000),
    }

    parts = ("u1", "u2", "stress", "kill") if args.part == "all" else (args.part,)
    output: dict = {"frozen_params": params}

    for part in parts:
        if part in fwer_specs:
            name, periods, ppy, trials, rho, default_reps, seed = fwer_specs[part]
            reps = args.replications if args.replications is not None else default_reps
            doc = run_fwer_scenario(
                name=name,
                periods=periods,
                ppy=ppy,
                trials=trials,
                rho=rho,
                replications=reps,
                seed=seed,
                params=params,
                workers=args.workers,
                regimes=selected_regimes,
            )
            output[part] = doc
            print(_fmt_fwer_markdown(doc), flush=True)
            print("", flush=True)
        elif part == "kill":
            doc = run_kill_switch_table(
                params=params,
                cal_reps=args.kill_cal_reps,
                eval_paths=args.kill_eval_paths,
                workers=args.workers,
            )
            output["kill"] = doc
            print(_fmt_kill_markdown(doc), flush=True)
            print("", flush=True)

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(output, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
