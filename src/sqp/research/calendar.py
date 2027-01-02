"""Frozen trading calendars and point-in-time risk-free series loader (Gate E1 & E3, Decision 0043).

Eliminates the temporary 14-day gap and 7-day boundary slack heuristics from Decision 0039:
every bounded segment evaluation must match its universe's exact frozen trading calendar
element-for-element (`daily`, `weekly`, or `monthly` period-end trading dates), and every
`excess_over_risk_free` trial has its excess returns computed strictly by the trusted runner
from the universe's frozen, checksum-verified risk-free Parquet dataset.
"""

from __future__ import annotations

import bisect
import hashlib
import io
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

import polars as pl

from sqp import ledger
from sqp.data.build import checksum_key
from sqp.data.pit import IntegrityError
from sqp.research._calendars import (
    ALLOWED_CALENDAR_IDS as ALLOWED_CALENDAR_IDS,
)
from sqp.research._calendars import (
    ALLOWED_FREQUENCIES as ALLOWED_FREQUENCIES,
)
from sqp.research._calendars import (
    NYSE_EXTRAORDINARY_CLOSURES as NYSE_EXTRAORDINARY_CLOSURES,
)
from sqp.research._calendars import (
    _gregorian_easter as _gregorian_easter,
)
from sqp.research._calendars import (
    _last_weekday as _last_weekday,
)
from sqp.research._calendars import (
    _nth_weekday as _nth_weekday,
)
from sqp.research._calendars import (
    _observed_nyse as _observed_nyse,
)
from sqp.research._calendars import (
    canonical_periods_per_year as canonical_periods_per_year,
)
from sqp.research._calendars import (
    expected_segment_dates as expected_segment_dates,
)
from sqp.research._calendars import (
    infer_frequency as infer_frequency,
)
from sqp.research._calendars import (
    is_trading_day as is_trading_day,
)
from sqp.research._calendars import (
    nyse_holidays as nyse_holidays,
)
from sqp.research._calendars import (
    previous_period_end_date as previous_period_end_date,
)
from sqp.storage import Store

_YEARLY_PART = re.compile(r"/(?P<year>\d{4})\.r(?P<rev>\d{2,})\.parquet$")


@dataclass(frozen=True)
class RiskFreeConfig:
    series_id: str
    dataset: str
    column: str
    day_count: float
    max_staleness_days: int


@dataclass(frozen=True)
class RiskFreeResult:
    series_id: str
    dataset: str
    column: str
    day_count: float
    returns: tuple[float, ...]
    rf_inputs_sha256: str
    part_hashes: dict[str, str]


def parse_universe_calendar(universe_card: dict) -> str:
    cal = universe_card.get("calendar")
    if not isinstance(cal, dict):
        raise ValueError("研究宇宙卡缺少冻结的 [calendar] 小节（门禁 E1，决策 0043）")
    cal_id = cal.get("id")
    if not isinstance(cal_id, str) or cal_id.strip() not in ALLOWED_CALENDAR_IDS:
        allowed = "/".join(sorted(ALLOWED_CALENDAR_IDS))
        raise ValueError(f"研究宇宙卡 [calendar].id 非法：{cal_id!r}（仅允许 {allowed}）")
    return cal_id.strip()


_PRECOMMITTED_HYP_RE = re.compile(r"^H-\d{4}$")


@dataclass(frozen=True)
class PrecommittedClock:
    """Frozen precommitted forward clock exception entry from `config/protocol.toml`."""

    decision_id: str
    start_date: date
    max_registered_at: date


def parse_precommitted_clocks(forward_section: dict) -> dict[str, PrecommittedClock]:
    """Parse optional `[forward.precommitted_clocks]` allowlist strictly."""
    raw = forward_section.get("precommitted_clocks")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("config/protocol.toml [forward.precommitted_clocks] 必须是映射表")
    out: dict[str, PrecommittedClock] = {}
    for hyp_id, entry in raw.items():
        if not isinstance(hyp_id, str) or not _PRECOMMITTED_HYP_RE.match(hyp_id):
            raise ValueError(
                f"config/protocol.toml [forward.precommitted_clocks] 键非法：{hyp_id!r}"
            )
        if not isinstance(entry, dict):
            raise ValueError(
                f"config/protocol.toml [forward.precommitted_clocks.{hyp_id}] 必须是映射表"
            )
        dec_id = entry.get("decision_id")
        start_d = entry.get("start_date")
        max_reg_d = entry.get("max_registered_at")
        if not isinstance(dec_id, str) or not dec_id.strip():
            raise ValueError(
                f"config/protocol.toml [forward.precommitted_clocks.{hyp_id}].decision_id "
                "必须是非空字符串"
            )
        if type(start_d) is not date:
            raise ValueError(
                f"config/protocol.toml [forward.precommitted_clocks.{hyp_id}].start_date 必须是日期"
            )
        if type(max_reg_d) is not date:
            raise ValueError(
                f"config/protocol.toml [forward.precommitted_clocks.{hyp_id}].max_registered_at "
                "必须是日期"
            )
        if max_reg_d < start_d:
            raise ValueError(
                f"config/protocol.toml [forward.precommitted_clocks.{hyp_id}].max_registered_at "
                f"({max_reg_d}) 不能早于 start_date ({start_d})"
            )
        out[hyp_id] = PrecommittedClock(
            decision_id=dec_id.strip(),
            start_date=start_d,
            max_registered_at=max_reg_d,
        )
    return out


def parse_planned_evaluation_frequency(card: dict) -> str:
    """Parse `registration.planned_evaluation_frequency` (`daily`/`weekly`/`monthly`).

    When omitted, defaults to `"daily"` (Decision 0058) and MUST match the actual evaluation
    frequency at adjudication so weekly/monthly hypotheses cannot bypass registration-time
    minimum window length checks.
    """
    registration = card.get("registration")
    if not isinstance(registration, dict):
        return "daily"
    raw = registration.get("planned_evaluation_frequency")
    if raw is None:
        return "daily"
    if not isinstance(raw, str) or raw.strip() not in ALLOWED_FREQUENCIES:
        raise ValueError(
            "假说卡 registration.planned_evaluation_frequency 必须是 "
            f"{'/'.join(sorted(ALLOWED_FREQUENCIES))} 之一，实际为 {raw!r}"
        )
    return raw.strip()


def validate_forward_window(
    card: dict,
    universe_card: dict,
    *,
    min_daily_nyse: int,
    min_daily_crypto: int,
    min_weekly: int,
    min_monthly: int,
    precommitted_clocks: Mapping[str, PrecommittedClock] | None = None,
    frequency: str | None = None,
) -> tuple[date, date, int]:
    """Validate frozen forward pre-locked window, anti-peeking clock, and min 1-year length.

    Returns `(planned_start, planned_end, expected_period_count)`.
    """
    registration = card.get("registration")
    if not isinstance(registration, dict):
        raise ValueError("前向检验假说卡缺少 [registration] 小节（决策 0058）")
    planned_start = registration.get("planned_forward_start_date")
    planned_end = registration.get("planned_forward_end_date")
    if type(planned_start) is not date or type(planned_end) is not date:
        raise ValueError(
            "前向检验必须在 [registration] 冻结 planned_forward_start_date 与 "
            "planned_forward_end_date（决策 0058）"
        )
    if planned_start >= planned_end:
        raise ValueError(
            f"前向计划窗口非法：planned_forward_start_date ({planned_start}) "
            f"必须早于 planned_forward_end_date ({planned_end})"
        )

    u_fwd_start = ((universe_card.get("segments") or {}).get("forward") or {}).get("start")
    if type(u_fwd_start) is not date:
        raise ValueError("研究宇宙卡缺少合法的 segments.forward.start")
    if planned_start < u_fwd_start:
        raise ValueError(
            f"前向计划起点 {planned_start} 早于研究宇宙 segments.forward.start ({u_fwd_start})"
        )

    family = str(card.get("family") or "").strip()
    exposure = universe_card.get("exposure") or {}
    families_burned = exposure.get("families_burned") or []
    vault_burned = exposure.get("vault_burned") or []
    if family in families_burned or family in vault_burned:
        burned_through = exposure.get("burned_through")
        if type(burned_through) is not date:
            raise ValueError(
                f"研究宇宙缺少合法的 exposure.burned_through，无法核对已暴露族 {family} 的前向起点"
            )
        if planned_start <= burned_through:
            raise ValueError(
                f"已暴露假说族 {family} 的前向计划起点 {planned_start} "
                f"必须严格晚于 exposure.burned_through ({burned_through})"
            )

    reg_at = registration.get("registered_at")
    if type(reg_at) is not date:
        raise ValueError("假说卡 registration.registered_at 必须是日期")

    pre_dec = registration.get("precommitted_clock_decision")
    if pre_dec is not None:
        if not isinstance(pre_dec, str) or not pre_dec.strip():
            raise ValueError("registration.precommitted_clock_decision 必须是非空字符串")
        hyp_id = str(card.get("id") or "").strip()
        allow = precommitted_clocks or {}
        entry = allow.get(hyp_id)
        if entry is None:
            raise ValueError(
                f"假说 {hyp_id} 不在 config/protocol.toml "
                "[forward.precommitted_clocks] 冻结白名单中"
            )
        if entry.decision_id != pre_dec.strip():
            raise ValueError(
                f"假说 {hyp_id} 的 precommitted_clock_decision ({pre_dec!r}) "
                f"与冻结白名单 ({entry.decision_id!r}) 不一致"
            )
        if planned_start != entry.start_date:
            raise ValueError(
                f"假说 {hyp_id} 的 planned_forward_start_date ({planned_start}) "
                f"必须等于冻结预承诺起点 ({entry.start_date})"
            )
        if reg_at > entry.max_registered_at:
            raise ValueError(
                f"预承诺前向假说 registered_at ({reg_at}) "
                f"晚于冻结注册截止日 max_registered_at ({entry.max_registered_at})"
                "（禁止长期观望后事后挑终点，决策 0058）"
            )
        if reg_at >= planned_end:
            raise ValueError(
                f"预承诺前向假说 registered_at ({reg_at}) "
                f"必须严格早于 planned_forward_end_date ({planned_end})"
            )
    elif reg_at > planned_start:
        raise ValueError(
            f"前向检验注册日期 ({reg_at}) 不能晚于 planned_forward_start_date "
            f"({planned_start})（禁止事后挑起点，决策 0058）"
        )

    cal_id = parse_universe_calendar(universe_card)
    daily_dates = expected_segment_dates(cal_id, planned_start, planned_end, "daily")
    min_daily = min_daily_nyse if cal_id == "nyse_trading_days" else min_daily_crypto
    if len(daily_dates) < min_daily:
        raise ValueError(
            f"前向计划窗口 [{planned_start}, {planned_end}] 只有 {len(daily_dates)} 个"
            f"{'交易日' if cal_id == 'nyse_trading_days' else '自然日'}，"
            f"低于规程最短要求 {min_daily} 天（决策 0058）"
        )

    planned_freq = parse_planned_evaluation_frequency(card)
    if frequency is not None:
        if frequency not in ALLOWED_FREQUENCIES:
            raise ValueError(f"不支持的评估频率：{frequency!r}")
        if planned_freq != frequency:
            raise ValueError(
                f"前向研究实际评估频率 ({frequency}) 与假说卡冻结的 "
                f"planned_evaluation_frequency ({planned_freq}；未填默认 daily) 不一致（决策 0058）"
            )
        effective_freq = frequency
    else:
        effective_freq = planned_freq

    freq_dates = expected_segment_dates(cal_id, planned_start, planned_end, effective_freq)
    min_req = {"daily": min_daily, "weekly": min_weekly, "monthly": min_monthly}[effective_freq]
    if len(freq_dates) < min_req:
        raise ValueError(
            f"前向计划窗口 [{planned_start}, {planned_end}] 在 {effective_freq} 频率下只有 "
            f"{len(freq_dates)} 期，低于规程最短要求 {min_req} 期（决策 0058）"
        )
    return planned_start, planned_end, len(freq_dates)


def parse_universe_risk_free(universe_card: dict) -> RiskFreeConfig:
    rf = universe_card.get("risk_free")
    if not isinstance(rf, dict):
        raise ValueError("研究宇宙卡缺少冻结的 [risk_free] 小节（门禁 E3，决策 0043）")
    series_id = rf.get("series_id")
    dataset = rf.get("dataset")
    column = rf.get("column")
    day_count = rf.get("day_count")
    max_staleness = rf.get("max_staleness_days", 10)
    if not isinstance(series_id, str) or not series_id.strip():
        raise ValueError("研究宇宙卡 [risk_free].series_id 缺失或为空")
    if not isinstance(dataset, str) or not dataset.strip():
        raise ValueError("研究宇宙卡 [risk_free].dataset 缺失或为空")
    if not isinstance(column, str) or not column.strip():
        raise ValueError("研究宇宙卡 [risk_free].column 缺失或为空")
    if (
        isinstance(day_count, bool)
        or not isinstance(day_count, (int, float))
        or not math.isfinite(float(day_count))
        or float(day_count) <= 0.0
    ):
        raise ValueError("研究宇宙卡 [risk_free].day_count 必须是正有限数字")
    if isinstance(max_staleness, bool) or not isinstance(max_staleness, int) or max_staleness < 1:
        raise ValueError("研究宇宙卡 [risk_free].max_staleness_days 必须是正整数")
    return RiskFreeConfig(
        series_id=series_id.strip(),
        dataset=dataset.strip().rstrip("/"),
        column=column.strip(),
        day_count=float(day_count),
        max_staleness_days=max_staleness,
    )


def compute_risk_free_returns(
    store: Store,
    rf_cfg: RiskFreeConfig,
    *,
    calendar_id: str,
    frequency: str,
    segment_start: date,
    return_dates: Sequence[date],
    pinned_part_keys: Sequence[str] | None = None,
) -> RiskFreeResult:
    """Load checksum-verified frozen risk-free Parquet parts and compute PIT accrual per period.

    For period `(d_{i-1}, d_i]`, uses the latest risk-free rate observation with
    `obs_date <= d_{i-1}` and `knowable_time <= d_i 00:00:00Z` (matching `u2_base`
    next-UTC-midnight release rule, strictly zero intra-day look-ahead), accrued as
    `annual_rate * (d_i - d_{i-1}).days / day_count`.
    For live runs (`pinned_part_keys=None`), picks the latest committed revision `rNN` per yearly
    bucket so append-only revisions never collide; for out-of-process replay, reads strictly the
    immutable `pinned_part_keys` sealed by `rf_inputs_sha256` in `completed.json`.
    """
    if not return_dates:
        raise ValueError("计算无风险利率收益需要非空 return_dates")
    first_prev = previous_period_end_date(calendar_id, segment_start, frequency)
    min_year = (first_prev - timedelta(days=rf_cfg.max_staleness_days)).year
    max_year = return_dates[-1].year

    prefix = rf_cfg.dataset.rstrip("/") + "/"
    keys = sorted(store.keys(prefix))
    present = set(keys)
    committed = {k.removesuffix(".inputs.json") for k in keys if k.endswith(".inputs.json")}

    selected_keys: list[str]
    if pinned_part_keys is not None:
        if not pinned_part_keys:
            raise ValueError("重放无风险利率时 pinned_part_keys 不能为空")
        seen_pin: set[str] = set()
        selected_keys = []
        for pkey in pinned_part_keys:
            if (
                not isinstance(pkey, str)
                or not pkey.startswith(prefix)
                or not pkey.endswith(".parquet")
                or ".." in pkey.split("/")
            ):
                raise IntegrityError(f"非法无风险利率分块键：{pkey!r}")
            if pkey in seen_pin:
                raise IntegrityError(f"重复的无风险利率分块键：{pkey!r}")
            seen_pin.add(pkey)
            if pkey not in present or pkey.removesuffix(".parquet") not in committed:
                raise IntegrityError(f"存储缺少重放锁定的无风险利率分块：{pkey}")
            selected_keys.append(pkey)
        selected_keys.sort()
    else:
        latest_by_year: dict[int, tuple[int, str]] = {}
        other_keys: list[str] = []
        for key in keys:
            if not key.endswith(".parquet"):
                continue
            if key.removesuffix(".parquet") not in committed:
                continue
            match = _YEARLY_PART.search(key)
            if match is not None:
                yr = int(match.group("year"))
                rev = int(match.group("rev"))
                if yr < min_year or yr > max_year:
                    continue
                prev_rev = latest_by_year.get(yr)
                if prev_rev is None or rev > prev_rev[0]:
                    latest_by_year[yr] = (rev, key)
            else:
                other_keys.append(key)
        selected_keys = sorted([k for _, k in latest_by_year.values()] + other_keys)

    part_hashes: dict[str, str] = {}
    frames: list[pl.DataFrame] = []
    for key in selected_keys:
        chk_key = checksum_key(key)
        if chk_key not in present:
            raise IntegrityError(f"无风险利率分块缺少校验值：{key}")
        try:
            chk_doc = json.loads(store.get(chk_key))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise IntegrityError(f"无风险利率校验值文件损坏：{chk_key}") from exc
        if (
            not isinstance(chk_doc, dict)
            or chk_doc.get("key") != key
            or not isinstance(chk_doc.get("sha256"), str)
        ):
            raise IntegrityError(f"无风险利率校验值文件格式不对：{chk_key}")
        raw = store.get(key)
        digest = hashlib.sha256(raw).hexdigest()
        if digest != chk_doc["sha256"]:
            raise IntegrityError(f"无风险利率分块校验失败：{key}")
        part_hashes[key] = digest
        df = pl.read_parquet(io.BytesIO(raw), columns=["date", "series", "value", "knowable_time"])
        frames.append(df.filter(pl.col("series") == rf_cfg.column))

    if not part_hashes or not frames:
        raise ValueError(
            f"存储中缺少冻结无风险利率数据集 {rf_cfg.dataset}（列 {rf_cfg.column!r}）的已提交分块"
        )

    combined = pl.concat(frames)
    if combined.is_empty():
        raise ValueError(f"冻结无风险利率数据集 {rf_cfg.dataset} 中不存在序列 {rf_cfg.column!r}")

    # Deduplicate exact rows and fail closed on conflicting values for the same date.
    dedup = combined.unique(subset=["date", "value", "knowable_time"]).sort("date", "knowable_time")
    by_date: dict[date, tuple[float, datetime]] = {}
    for row in dedup.iter_rows(named=True):
        obs_d: date = row["date"]
        obs_v = float(row["value"])
        obs_k: datetime = row["knowable_time"].astimezone(UTC)
        if not math.isfinite(obs_v):
            raise ValueError(f"无风险利率序列在 {obs_d} 包含非有限数值")
        prev = by_date.get(obs_d)
        if prev is not None and not math.isclose(prev[0], obs_v, rel_tol=0.0, abs_tol=1e-12):
            raise IntegrityError(f"无风险利率序列在 {obs_d} 存在相互矛盾的重复记录")
        if prev is None or obs_k < prev[1]:
            by_date[obs_d] = (obs_v, obs_k)

    obs_dates = sorted(by_date)
    rf_out: list[float] = []
    for idx, d_i in enumerate(return_dates):
        d_prev = first_prev if idx == 0 else return_dates[idx - 1]
        cutoff = datetime(d_i.year, d_i.month, d_i.day, 0, 0, 0, tzinfo=UTC)
        pos = bisect.bisect_right(obs_dates, d_prev) - 1
        chosen_date: date | None = None
        chosen_rate: float | None = None
        while pos >= 0:
            cand_d = obs_dates[pos]
            if (d_prev - cand_d).days > rf_cfg.max_staleness_days:
                break
            rate_val, know_t = by_date[cand_d]
            if know_t <= cutoff:
                chosen_date = cand_d
                chosen_rate = rate_val
                break
            pos -= 1
        if chosen_date is None or chosen_rate is None:
            raise ValueError(
                f"无风险利率 {rf_cfg.series_id} 在 {d_prev}（覆盖收益期截至 {d_i}）"
                f"前 {rf_cfg.max_staleness_days} 天内无可知观测"
            )
        delta_days = (d_i - d_prev).days
        rf_out.append(chosen_rate * (delta_days / rf_cfg.day_count))

    rf_inputs_sha256 = hashlib.sha256(ledger.canonical(part_hashes)).hexdigest()
    return RiskFreeResult(
        series_id=rf_cfg.series_id,
        dataset=rf_cfg.dataset,
        column=rf_cfg.column,
        day_count=rf_cfg.day_count,
        returns=tuple(rf_out),
        rf_inputs_sha256=rf_inputs_sha256,
        part_hashes=part_hashes,
    )
