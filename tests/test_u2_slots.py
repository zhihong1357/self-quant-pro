"""Tests for frozen U2 12-slot membership table & point-in-time leader selection (Decision 0039)."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from sqp import config
from sqp.data import u2_slots


def _make_trading_dates(n: int, start: date = date(2005, 1, 3)) -> list[date]:
    out: list[date] = []
    d = start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _meta(
    symbol: str,
    *,
    asset_class: str = "equity",
    region: str = "us",
    benchmark_family: str = "sp_500",
    structure: str = "etf",
    underlying_mechanism: str = "equity_basket",
    exchange: str = "NYSE_ARCA",
    inception_date: date = date(2000, 1, 3),
    delist_date: date | None = None,
    leverage_factor: float = 1.0,
    is_inverse: bool = False,
    has_embedded_leverage: bool = False,
    uses_total_return_swap_primary: bool = False,
    is_single_stock: bool = False,
    is_crypto: bool = False,
    maturity_years: float | None = None,
    commodity_sectors_count: int | None = None,
) -> u2_slots.EtfMetadata:
    return u2_slots.EtfMetadata(
        symbol=symbol,
        exchange=exchange,
        structure=structure,
        underlying_mechanism=underlying_mechanism,
        asset_class=asset_class,
        region=region,
        benchmark_family=benchmark_family,
        inception_date=inception_date,
        delist_date=delist_date,
        leverage_factor=leverage_factor,
        is_inverse=is_inverse,
        has_embedded_leverage=has_embedded_leverage,
        uses_total_return_swap_primary=uses_total_return_swap_primary,
        is_single_stock=is_single_stock,
        is_crypto=is_crypto,
        maturity_years=maturity_years,
        commodity_sectors_count=commodity_sectors_count,
    )


def test_load_frozen_u2_slot_table_and_protocol_binding(tmp_path: Path) -> None:
    tbl = u2_slots.load_u2_slot_table()
    assert tbl.universe == "U2"
    assert tbl.version == 1
    assert tbl.frozen_before_etf_download is True
    assert len(tbl.slots) == 12
    assert len(tbl.sha256) == 64

    # Cross-check exact 12 orthogonal slot IDs & binding to config/protocol.toml.
    expected_ids = {
        "us_large_cap_equity",
        "us_small_value_equity",
        "developed_ex_us_equity",
        "emerging_market_equity",
        "us_short_treasury_cash",
        "us_intermediate_treasury",
        "us_long_treasury",
        "us_tips",
        "us_investment_grade_credit",
        "gold",
        "broad_commodities",
        "us_reits",
    }
    assert set(tbl.slots_by_id) == expected_ids

    repo_root = Path(__file__).resolve().parents[1]
    proto = config.load_protocol((repo_root / config.PROTOCOL_PATH).read_text(encoding="utf-8"))
    for ref_slot in proto["provisional_benchmark"]["weights"]:
        assert ref_slot in tbl.slots_by_id

    # Tampering: duplicate benchmark family across slots MUST fail closed.
    raw = (repo_root / u2_slots.U2_SLOTS_PATH).read_text(encoding="utf-8")
    dup_bench = tmp_path / "dup_bench.toml"
    dup_bench.write_text(raw.replace('"russell_2000"', '"sp_500"'), encoding="utf-8")
    with pytest.raises(ValueError, match="违反互斥"):
        u2_slots.load_u2_slot_table(dup_bench)

    # Tampering: gap in US Treasury maturity partition MUST fail closed.
    bad_mat = tmp_path / "bad_mat.toml"
    bad_mat.write_text(
        raw.replace("maturity_min_years_exclusive = 3.0", "maturity_min_years_exclusive = 4.0"),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="久期分段存在重叠或断档"):
        u2_slots.load_u2_slot_table(bad_mat)

    # Tampering: protocol.toml references missing slot ID MUST fail closed.
    bad_proto = tmp_path / "bad_proto.toml"
    bad_proto.write_text(
        "[provisional_benchmark.weights]\nnonexistent_slot = 1.0\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match=r"不在 config/u2_slots\.toml 中"):
        u2_slots.load_u2_slot_table(protocol_path=bad_proto)


def test_mechanical_classification_all_12_slots_and_disqualifications() -> None:
    tbl = u2_slots.load_u2_slot_table()
    samples = [
        ("us_large_cap_equity", _meta("SPY", benchmark_family="sp_500")),
        ("us_small_value_equity", _meta("IWM", benchmark_family="russell_2000")),
        (
            "developed_ex_us_equity",
            _meta("EFA", region="developed_ex_us", benchmark_family="msci_eafe"),
        ),
        (
            "emerging_market_equity",
            _meta("EEM", region="emerging", benchmark_family="msci_emerging_markets"),
        ),
        (
            "us_short_treasury_cash",
            _meta(
                "SHY",
                asset_class="sovereign_bond",
                underlying_mechanism="sovereign_bond_basket",
                benchmark_family="ice_us_treasury_1_3y",
                maturity_years=3.0,  # exact upper inclusive boundary of (0, 3]
            ),
        ),
        (
            "us_intermediate_treasury",
            _meta(
                "IEF",
                asset_class="sovereign_bond",
                underlying_mechanism="sovereign_bond_basket",
                benchmark_family="ice_us_treasury_7_10y",
                maturity_years=10.0,  # exact upper inclusive boundary of (3, 10]
            ),
        ),
        (
            "us_long_treasury",
            _meta(
                "TLT",
                asset_class="sovereign_bond",
                underlying_mechanism="sovereign_bond_basket",
                benchmark_family="ice_us_treasury_20_plus_y",
                maturity_years=10.01,  # just above 10 -> strictly (10, +inf)
            ),
        ),
        (
            "us_tips",
            _meta(
                "TIP",
                asset_class="inflation_linked_bond",
                underlying_mechanism="inflation_linked_bond_basket",
                benchmark_family="bloomberg_us_tips",
            ),
        ),
        (
            "us_investment_grade_credit",
            _meta(
                "LQD",
                asset_class="corporate_bond",
                underlying_mechanism="corporate_bond_basket",
                benchmark_family="markit_iboxx_usd_liquid_ig",
            ),
        ),
        (
            "gold",
            _meta(
                "GLD",
                asset_class="precious_metal",
                region="global",
                structure="physical_bullion_trust",
                underlying_mechanism="physical_bullion",
                benchmark_family="lbma_gold_price",
            ),
        ),
        (
            "broad_commodities",
            _meta(
                "DBC",
                asset_class="commodities",
                region="global",
                structure="commodity_futures_pool",
                underlying_mechanism="exchange_traded_futures",
                benchmark_family="dbiq_optimum_yield_diversified_commodity",
                commodity_sectors_count=3,
            ),
        ),
        (
            "us_reits",
            _meta(
                "IYR",
                asset_class="real_estate",
                underlying_mechanism="equity_reit_basket",
                benchmark_family="dow_jones_us_real_estate",
            ),
        ),
    ]
    for expected_slot, m in samples:
        assert u2_slots.classify_etf_slot(m, tbl) == expected_slot

    # Disqualifications: ETN, leveraged, inverse, swap, single-stock, crypto, non-US, narrow tech,
    # single-commodity oil, gold miner, and 0-maturity Treasury MUST all return None.
    disqualified = [
        _meta("SSO", leverage_factor=2.0),
        _meta("SH", is_inverse=True),
        _meta("NTSX", has_embedded_leverage=True),
        _meta("SWP", uses_total_return_swap_primary=True),
        _meta("TSLL", is_single_stock=True),
        _meta("IBIT", is_crypto=True),
        _meta("CSPX", exchange="LSE"),
        _meta("QQQ", benchmark_family="nasdaq_100"),
        _meta(
            "DJP",
            asset_class="commodities",
            region="global",
            structure="etn",
            underlying_mechanism="exchange_traded_futures",
            benchmark_family="bloomberg_commodity_index",
            commodity_sectors_count=4,
        ),
        _meta(
            "USO",
            asset_class="commodities",
            region="global",
            structure="commodity_futures_pool",
            underlying_mechanism="exchange_traded_futures",
            benchmark_family="bloomberg_commodity_index",
            commodity_sectors_count=1,
        ),
        _meta(
            "GDX",
            asset_class="precious_metal",
            region="global",
            structure="etf",
            underlying_mechanism="equity_basket",
            benchmark_family="lbma_gold_price",
        ),
        _meta(
            "BADT",
            asset_class="sovereign_bond",
            underlying_mechanism="sovereign_bond_basket",
            benchmark_family="ice_us_treasury_1_3y",
            maturity_years=0.0,
        ),
    ]
    for m in disqualified:
        assert u2_slots.classify_etf_slot(m, tbl) is None

    # Invisible Unicode character in benchmark_family MUST raise ValueError.
    with pytest.raises(ValueError, match="非法 benchmark_family"):
        u2_slots.classify_etf_slot(_meta("BAD", benchmark_family="sp_500\u200b"), tbl)


def test_point_in_time_seasoning_hysteresis_buffer_reset_and_t_plus_1_lag() -> None:
    dates = _make_trading_dates(500)
    etf_a = _meta("ETFA", inception_date=dates[0])
    etf_b = _meta("ETFB", inception_date=dates[0])

    # - Days 0..250 (251 days): neither seasoned (< 252).
    # - Day 251 (252nd day): both seasoned; ETFA ($100M) > ETFB ($90M) -> ETFA elected (eff. 252).
    # - Days 252+: ETFB jumps to $400M/day -> 60d ADV crosses $125M on idx 258 (7th day of $400M).
    #   Streak runs 58 days on idx 258..315; on idx 316 (what would be day 59) an ETFA single-day
    #   $20B volume spike lifts ETFA's 60d ADV above ETFB/1.25, resetting ETFB's streak to 0!
    # - Days 316..375: ETFA's day-316 spike sits inside its 60d window -> streak stays 0.
    # - Day 376: spike rolls out; ETFB ($400M) >= 1.25 * ETFA ($100M) starts clean 60-day streak ->
    #   idx 435 is the exact 60th consecutive day -> switches on 435 close, effective 436!
    bars500: list[u2_slots.UnadjustedBar] = []
    for i, d in enumerate(dates):
        if i <= 251:
            vol_a, vol_b = 1_000_000.0, 900_000.0
        elif i == 316:
            vol_a, vol_b = 200_000_000.0, 4_000_000.0
        else:
            vol_a, vol_b = 1_000_000.0, 4_000_000.0
        bars500.append(u2_slots.UnadjustedBar(d, "ETFA", 100.0, vol_a))
        bars500.append(u2_slots.UnadjustedBar(d, "ETFB", 100.0, vol_b))

    dec = u2_slots.select_slot_leaders(
        slot_id="us_large_cap_equity",
        trading_dates=dates,
        metadata=[etf_a, etf_b],
        bars=bars500,
    )
    assert len(dec) == len(dates)

    # First 251 trading days (idx 0..250): strictly None (< 252 seasoning).
    assert all(item.leader_symbol is None for item in dec[:251])
    # Day 252 (idx 251): ETFA elected at close t, effective t+1!
    assert dec[251].leader_symbol == "ETFA"
    assert dec[251].switch_reason == "initial_selection"
    assert dec[251].decision_date == dates[251]
    assert dec[251].effective_date == dates[252]

    # Streak interrupted on day 316 (day 59 < 60) -> ETFA remains leader through idx 434!
    assert dec[316].leader_symbol == "ETFA"
    assert dec[375].leader_symbol == "ETFA"
    assert dec[434].leader_symbol == "ETFA"

    # Exact 60th consecutive uninterrupted day after idx 376 (376..435 inclusive = 60 days):
    switches = [item for item in dec if item.switch_reason == "buffer_switch"]
    assert len(switches) == 1
    assert switches[0].decision_date == dates[435]
    assert switches[0].effective_date == dates[436]
    assert switches[0].leader_symbol == "ETFB"
    assert dec[435].leader_symbol == "ETFB"

    # Also verify a sub-25% lead (1.24x) NEVER switches even over 200+ consecutive days.
    bars_sub25 = [u2_slots.UnadjustedBar(d, "ETFA", 100.0, 1_000_000.0) for d in dates] + [
        u2_slots.UnadjustedBar(d, "ETFB", 100.0, 900_000.0 if i <= 251 else 1_240_000.0)
        for i, d in enumerate(dates)
    ]
    dec_sub25 = u2_slots.select_slot_leaders(
        slot_id="us_large_cap_equity",
        trading_dates=dates,
        metadata=[etf_a, etf_b],
        bars=bars_sub25,
    )
    assert all(item.leader_symbol == "ETFA" for item in dec_sub25[251:])
    assert not any(item.switch_reason == "buffer_switch" for item in dec_sub25)


def test_forced_switch_on_delist_and_five_day_halt_without_one_day_thrashing() -> None:
    dates = _make_trading_dates(300)
    etf_a = _meta("ETFA", inception_date=dates[0])
    etf_b = _meta("ETFB", inception_date=dates[0])

    # Scenario 1: 4 halt days on ETFA do NOT switch; 5th consecutive halt day forces switch.
    bars: list[u2_slots.UnadjustedBar] = []
    for i, d in enumerate(dates):
        halted = 260 <= i <= 264  # 5 consecutive halt days
        bars.append(
            u2_slots.UnadjustedBar(
                d,
                "ETFA",
                unadjusted_close=100.0,
                unadjusted_volume=0.0 if halted else 2_000_000.0,
                is_halted=halted,
            )
        )
        bars.append(u2_slots.UnadjustedBar(d, "ETFB", 100.0, 1_000_000.0))

    dec = u2_slots.select_slot_leaders(
        slot_id="us_large_cap_equity",
        trading_dates=dates,
        metadata=[etf_a, etf_b],
        bars=bars,
    )
    assert dec[251].leader_symbol == "ETFA"
    assert dec[263].leader_symbol == "ETFA"  # 4th halt day (< 5): no premature thrashing
    assert dec[264].leader_symbol == "ETFB"  # 5th halt day (>= 5): forced switch!
    assert dec[264].switch_reason == "forced_delist_or_halt"
    assert dec[264].effective_date == dates[265]

    # Scenario 2: Delisting on day 260 immediately switches on day 260 close (effective day 261).
    etf_a_delist = _meta("ETFA", inception_date=dates[0], delist_date=dates[260])
    bars_delist = [
        u2_slots.UnadjustedBar(d, "ETFA", 100.0, 2_000_000.0, is_delisted=(i >= 260))
        for i, d in enumerate(dates)
    ] + [u2_slots.UnadjustedBar(d, "ETFB", 100.0, 1_000_000.0) for d in dates]
    dec_delist = u2_slots.select_slot_leaders(
        slot_id="us_large_cap_equity",
        trading_dates=dates,
        metadata=[etf_a_delist, etf_b],
        bars=bars_delist,
    )
    assert dec_delist[259].leader_symbol == "ETFA"
    assert dec_delist[260].leader_symbol == "ETFB"
    assert dec_delist[260].switch_reason == "forced_delist_or_halt"
    assert dec_delist[260].effective_date == dates[261]

    # Deterministic tie-breaker: equal ADV picks earliest inception_date, then alphabetical symbol.
    etf_old = _meta("ZOLD", inception_date=dates[0])
    etf_new = _meta("ANEW", inception_date=dates[0] + timedelta(days=1))
    bars_tie = [u2_slots.UnadjustedBar(d, "ZOLD", 100.0, 1_000_000.0) for d in dates] + [
        u2_slots.UnadjustedBar(d, "ANEW", 100.0, 1_000_000.0) for d in dates
    ]
    dec_tie = u2_slots.select_slot_leaders(
        slot_id="us_large_cap_equity",
        trading_dates=dates,
        metadata=[etf_new, etf_old],
        bars=bars_tie,
    )
    assert dec_tie[251].leader_symbol == "ZOLD"


def test_strict_causality_and_invalid_input_rejection() -> None:
    dates = _make_trading_dates(340)
    etf_a = _meta("ETFA", inception_date=dates[0])
    etf_b = _meta("ETFB", inception_date=dates[0])

    bars_base = [u2_slots.UnadjustedBar(d, "ETFA", 100.0, 1_000_000.0) for d in dates] + [
        u2_slots.UnadjustedBar(d, "ETFB", 100.0, 800_000.0) for d in dates
    ]

    # Inject huge 1000x volume spike for ETFB starting on day 270; days 0..269 MUST be identical!
    bars_future_spike = [u2_slots.UnadjustedBar(d, "ETFA", 100.0, 1_000_000.0) for d in dates] + [
        u2_slots.UnadjustedBar(d, "ETFB", 100.0, 800_000_000.0 if i >= 270 else 800_000.0)
        for i, d in enumerate(dates)
    ]

    dec_base = u2_slots.select_slot_leaders(
        slot_id="us_large_cap_equity",
        trading_dates=dates,
        metadata=[etf_a, etf_b],
        bars=bars_base,
    )
    dec_spike = u2_slots.select_slot_leaders(
        slot_id="us_large_cap_equity",
        trading_dates=dates,
        metadata=[etf_a, etf_b],
        bars=bars_future_spike,
    )
    assert dec_base[:270] == dec_spike[:270]

    # Invalid inputs fail closed: duplicate bars, negative prices, unsorted dates, unknown slot.
    with pytest.raises(ValueError, match="重复的日频行情条"):
        u2_slots.select_slot_leaders(
            slot_id="us_large_cap_equity",
            trading_dates=dates[:5],
            metadata=[etf_a],
            bars=[
                u2_slots.UnadjustedBar(dates[0], "ETFA", 100.0, 1e6),
                u2_slots.UnadjustedBar(dates[0], "ETFA", 100.0, 1e6),
            ],
        )
    with pytest.raises(ValueError, match="行情条非法"):
        u2_slots.select_slot_leaders(
            slot_id="us_large_cap_equity",
            trading_dates=dates[:5],
            metadata=[etf_a],
            bars=[u2_slots.UnadjustedBar(dates[0], "ETFA", -10.0, 1e6)],
        )
    with pytest.raises(ValueError, match="严格递增"):
        u2_slots.select_slot_leaders(
            slot_id="us_large_cap_equity",
            trading_dates=[dates[1], dates[0]],
            metadata=[etf_a],
            bars=[],
        )
    with pytest.raises(ValueError, match="未知 U2 槽位"):
        u2_slots.select_slot_leaders(
            slot_id="unknown_slot",
            trading_dates=dates[:5],
            metadata=[etf_a],
            bars=[],
        )
