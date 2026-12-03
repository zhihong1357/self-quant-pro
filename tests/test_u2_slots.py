"""Tests for frozen U2 12-slot table & point-in-time leader selection (Condition B + Round 12)."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from sqp import config
from sqp.data import u2_slots

_U2_START = date(1993, 1, 29)


def _make_trading_dates(n: int, start: date = _U2_START) -> list[date]:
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
    benchmark_family: str | None = "sp_500",
    benchmark_index_name: str | None = None,
    structure: str = "etf",
    underlying_mechanism: str = "equity_basket",
    exchange: str = "NYSE_ARCA",
    inception_date: date = _U2_START,
    delist_date: date | None = None,
    valid_from: date | None = None,
    valid_to: date | None = None,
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
        inception_date=inception_date,
        benchmark_family=benchmark_family,
        benchmark_index_name=benchmark_index_name,
        delist_date=delist_date,
        valid_from=valid_from,
        valid_to=valid_to,
        leverage_factor=leverage_factor,
        is_inverse=is_inverse,
        has_embedded_leverage=has_embedded_leverage,
        uses_total_return_swap_primary=uses_total_return_swap_primary,
        is_single_stock=is_single_stock,
        is_crypto=is_crypto,
        maturity_years=maturity_years,
        commodity_sectors_count=commodity_sectors_count,
    )


def test_load_frozen_u2_slot_table_and_fail_closed_protocol_binding(tmp_path: Path) -> None:
    tbl = u2_slots.load_u2_slot_table()
    assert tbl.universe == "U2"
    assert tbl.version == 1
    assert tbl.frozen_before_etf_download is True
    assert tbl.universe_start_date == _U2_START
    assert tbl.eligibility.maturity_basis == "target_index_range_midpoint_or_25_for_20plus"
    assert "NYSE_AMERICAN" in tbl.eligibility.allowed_exchanges
    assert tbl.eligibility.exchange_aliases["AMEX"] == "NYSE_AMERICAN"
    assert tbl.eligibility.exchange_aliases["NYSE_ALTERNEXT"] == "NYSE_AMERICAN"
    assert tbl.eligibility.exchange_aliases["NYSE_MKT"] == "NYSE_AMERICAN"
    assert len(tbl.slots) == 12
    assert len(tbl.sha256) == 64

    # Exact 12 orthogonal slot IDs & binding to config/protocol.toml.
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

    # S4: Short Treasury narrowed to (1, 3]; TIPS & IG narrowed to broad/all-maturity.
    short_tr = tbl.slots_by_id["us_short_treasury_cash"]
    assert short_tr.maturity_min_years_exclusive == pytest.approx(1.0)
    assert short_tr.maturity_max_years_inclusive == pytest.approx(3.0)
    assert "ice_us_treasury_0_3m" not in short_tr.benchmark_families
    assert "bloomberg_us_tips_0_5y" not in tbl.slots_by_id["us_tips"].benchmark_families
    assert (
        "bloomberg_us_intermediate_corporate_ig"
        not in tbl.slots_by_id["us_investment_grade_credit"].benchmark_families
    )

    # S5: Every slot family has >= 1 exact canonical index full name.
    all_slot_families = {f for s in tbl.slots for f in s.benchmark_families}
    assert set(tbl.benchmark_index_names) == all_slot_families
    assert len(all_slot_families) == 64

    repo_root = Path(__file__).resolve().parents[1]
    proto = config.load_protocol((repo_root / config.PROTOCOL_PATH).read_text(encoding="utf-8"))
    for ref_slot in proto["provisional_benchmark"]["weights"]:
        assert ref_slot in tbl.slots_by_id

    # S3: Missing protocol.toml or missing [provisional_benchmark.weights] MUST fail closed!
    with pytest.raises(ValueError, match="缺少规程配置文件"):
        u2_slots.load_u2_slot_table(protocol_path=tmp_path / "does_not_exist.toml")

    empty_proto = tmp_path / "empty_proto.toml"
    empty_proto.write_text("[thresholds]\nt_stat = 3.0\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"provisional_benchmark\.weights"):
        u2_slots.load_u2_slot_table(protocol_path=empty_proto)

    bad_proto = tmp_path / "bad_proto.toml"
    bad_proto.write_text(
        "[provisional_benchmark.weights]\nnonexistent_slot = 1.0\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match=r"不在 config/u2_slots\.toml 中"):
        u2_slots.load_u2_slot_table(protocol_path=bad_proto)

    with pytest.raises(ValueError, match="缺少研究宇宙卡"):
        u2_slots.load_u2_slot_table(universe_path=tmp_path / "missing_U2.toml")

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


def test_mechanical_classification_all_12_slots_b2_s4_s5() -> None:
    tbl = u2_slots.load_u2_slot_table()
    # B2(b): Early SPY listed on AMEX / NYSE_ALTERNEXT / NYSE_MKT / NYSE_AMERICAN all qualify!
    for hist_ex in ("AMEX", "NYSE_ALTERNEXT", "NYSE_MKT", "NYSE_AMERICAN", "NYSE_ARCA"):
        assert (
            u2_slots.classify_etf_slot(
                _meta(
                    "SPY",
                    exchange=hist_ex,
                    benchmark_family=None,
                    benchmark_index_name="S&P 500 Index",
                ),
                tbl,
            )
            == "us_large_cap_equity"
        )

    # Classify all 12 slots using exact canonical index full names (S5) & midpoint maturity (B2a).
    samples = [
        (
            "us_large_cap_equity",
            _meta("SPY", benchmark_family=None, benchmark_index_name="S&P 500 Index"),
        ),
        (
            "us_small_value_equity",
            _meta("IWM", benchmark_family=None, benchmark_index_name="Russell 2000 Index"),
        ),
        (
            "developed_ex_us_equity",
            _meta(
                "EFA",
                region="developed_ex_us",
                benchmark_family=None,
                benchmark_index_name="MSCI EAFE Index",
            ),
        ),
        (
            "emerging_market_equity",
            _meta(
                "EEM",
                region="emerging",
                benchmark_family=None,
                benchmark_index_name="MSCI Emerging Markets Index",
            ),
        ),
        (
            "us_short_treasury_cash",
            _meta(
                "SHY",
                asset_class="sovereign_bond",
                underlying_mechanism="sovereign_bond_basket",
                benchmark_family=None,
                benchmark_index_name="ICE U.S. Treasury 1–3 Year Index",  # en-dash normalized
                maturity_years=2.0,  # midpoint of 1-3y
            ),
        ),
        (
            "us_intermediate_treasury",
            _meta(
                "IEI",
                asset_class="sovereign_bond",
                underlying_mechanism="sovereign_bond_basket",
                benchmark_family=None,
                benchmark_index_name="ICE U.S. Treasury 3-7 Year Index",
                maturity_years=5.0,  # B2a: midpoint of 3-7y -> strictly in (3, 10]
            ),
        ),
        (
            "us_long_treasury",
            _meta(
                "TLH",
                asset_class="sovereign_bond",
                underlying_mechanism="sovereign_bond_basket",
                benchmark_family=None,
                benchmark_index_name="ICE U.S. Treasury 10-20 Year Index",
                maturity_years=15.0,  # B2a: midpoint of 10-20y -> strictly in (10, +inf)
            ),
        ),
        (
            "us_long_treasury",
            _meta(
                "TLT",
                asset_class="sovereign_bond",
                underlying_mechanism="sovereign_bond_basket",
                benchmark_family=None,
                benchmark_index_name="ICE U.S. Treasury 20+ Year Index",
                maturity_years=25.0,  # B2a: 20+y canonical midpoint 25.0
            ),
        ),
        (
            "us_tips",
            _meta(
                "TIP",
                asset_class="inflation_linked_bond",
                underlying_mechanism="inflation_linked_bond_basket",
                benchmark_family=None,
                benchmark_index_name=(
                    "Bloomberg U.S. Treasury Inflation Protected Securities (TIPS) Index"
                ),
            ),
        ),
        (
            "us_investment_grade_credit",
            _meta(
                "LQD",
                asset_class="corporate_bond",
                underlying_mechanism="corporate_bond_basket",
                benchmark_family=None,
                benchmark_index_name="Markit iBoxx USD Liquid Investment Grade Index",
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
                benchmark_family=None,
                benchmark_index_name="LBMA Gold Price PM",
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
                benchmark_family=None,
                benchmark_index_name="DBIQ Optimum Yield Diversified Commodity Index",
                commodity_sectors_count=3,
            ),
        ),
        (
            "us_reits",
            _meta(
                "IYR",
                asset_class="real_estate",
                underlying_mechanism="equity_reit_basket",
                benchmark_family=None,
                benchmark_index_name="Dow Jones U.S. Real Estate Index",
            ),
        ),
    ]
    for expected_slot, m in samples:
        assert u2_slots.classify_etf_slot(m, tbl) == expected_slot

    # B2(a): Treasury ETF matching a Treasury benchmark family with missing OR out-of-band
    # maturity_years MUST raise ValueError (never silently return None!).
    with pytest.raises(ValueError, match="缺少有效久期 maturity_years"):
        u2_slots.classify_etf_slot(
            _meta(
                "IEI",
                asset_class="sovereign_bond",
                underlying_mechanism="sovereign_bond_basket",
                benchmark_family="ice_us_treasury_3_7y",
                maturity_years=None,
            ),
            tbl,
        )
    with pytest.raises(ValueError, match="落在槽位 us_intermediate_treasury 区间"):
        u2_slots.classify_etf_slot(
            _meta(
                "IEI",
                asset_class="sovereign_bond",
                underlying_mechanism="sovereign_bond_basket",
                benchmark_family="ice_us_treasury_3_7y",
                maturity_years=3.0,  # lower-bound mistake -> loud error!
            ),
            tbl,
        )

    # S5 & S4: Style/factor variants, narrow tech, 0-3m T-bill, 0-5y TIPS, intermediate IG
    # MUST NOT match and MUST be recorded in unmatched_log!
    unmatched: list[str] = []
    excluded_index_names = [
        ("SPYG", "equity", "equity_basket", "S&P 500 Growth Index"),
        ("MTUM", "equity", "equity_basket", "MSCI USA Momentum Index"),
        ("IWD", "equity", "equity_basket", "Russell 1000 Value Index"),
        ("QQQ", "equity", "equity_basket", "NASDAQ-100 Index"),
        ("BIL", "sovereign_bond", "sovereign_bond_basket", "Bloomberg 1-3 Month U.S. T-Bill Index"),
        ("VTIP", "inflation_linked_bond", "inflation_linked_bond_basket", "Bloomberg US TIPS 0-5Y"),
        ("IGIB", "corporate_bond", "corporate_bond_basket", "ICE BofA 5-10 Year US Corporate"),
    ]
    for sym, ac, mech, idx_name in excluded_index_names:
        m = _meta(
            sym,
            asset_class=ac,
            underlying_mechanism=mech,
            benchmark_family=None,
            benchmark_index_name=idx_name,
        )
        assert u2_slots.classify_etf_slot(m, tbl, unmatched_log=unmatched) is None
    assert len(unmatched) == len(excluded_index_names)

    # Disqualified structures & flags return None.
    for m in [
        _meta("SSO", leverage_factor=2.0),
        _meta("SH", is_inverse=True),
        _meta("NTSX", has_embedded_leverage=True),
        _meta("SWP", uses_total_return_swap_primary=True),
        _meta("TSLL", is_single_stock=True),
        _meta("IBIT", is_crypto=True),
        _meta("CSPX", exchange="LSE"),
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
    ]:
        assert u2_slots.classify_etf_slot(m, tbl) is None

    # Invisible Unicode character or conflicting family+index_name MUST fail closed.
    with pytest.raises(ValueError, match="不可见或控制字符"):
        u2_slots.normalize_benchmark_index_name("S&P 500\u200b Index")
    with pytest.raises(ValueError, match="冲突"):
        u2_slots.classify_etf_slot(
            _meta("BAD", benchmark_family="sp_500", benchmark_index_name="Russell 1000 Index"), tbl
        )


def test_b1_cold_start_rejection_and_exact_path_independence() -> None:
    """B1: refuse truncated cold starts; prove 100% path-independence across `output_from`."""
    dates = _make_trading_dates(700, start=_U2_START)
    # SPY on AMEX then migrating to NYSE_ARCA seamlessly via dynamic intervals!
    spy_amex = _meta(
        "SPY",
        exchange="AMEX",
        inception_date=dates[0],
        valid_from=dates[0],
        valid_to=dates[399],
    )
    spy_arca = _meta(
        "SPY",
        exchange="NYSE_ARCA",
        inception_date=dates[0],
        valid_from=dates[400],
        valid_to=None,
    )
    # VOO launches on day 300 and overtakes SPY cleanly later.
    voo = _meta("VOO", inception_date=dates[300])

    bars: list[u2_slots.UnadjustedBar] = []
    for i, d in enumerate(dates):
        bars.append(u2_slots.UnadjustedBar(d, "SPY", 100.0, 1_000_000.0))
        if i >= 300:
            bars.append(u2_slots.UnadjustedBar(d, "VOO", 100.0, 2_000_000.0))

    # Truncated start AFTER 1993-01-29 MUST fail closed!
    with pytest.raises(ValueError, match="晚于 U2 宇宙起点"):
        u2_slots.select_slot_leaders(
            slot_id="us_large_cap_equity",
            trading_dates=dates[300:],
            metadata=[spy_amex, spy_arca, voo],
            bars=bars,
        )

    # Full run from 1993-01-29 vs sliced outputs at day 350 and day 500 MUST match 100%!
    full = u2_slots.select_slot_leaders(
        slot_id="us_large_cap_equity",
        trading_dates=dates,
        metadata=[spy_amex, spy_arca, voo],
        bars=bars,
    )
    from_350 = u2_slots.select_slot_leaders(
        slot_id="us_large_cap_equity",
        trading_dates=dates,
        metadata=[spy_amex, spy_arca, voo],
        bars=bars,
        output_from=dates[350],
    )
    from_500 = u2_slots.select_slot_leaders(
        slot_id="us_large_cap_equity",
        trading_dates=dates,
        metadata=[spy_amex, spy_arca, voo],
        bars=bars,
        output_from=dates[500],
    )
    assert from_350 == full[350:]
    assert from_500 == full[500:]
    # Zero cold-start None gap at day 350 or day 500!
    assert from_350[0].leader_symbol == "SPY"
    assert from_500[0].leader_symbol == "SPY"
    # Seamless AMEX -> NYSE_ARCA migration at day 400 causes zero spurious switch.
    assert full[399].leader_symbol == "SPY"
    assert full[400].leader_symbol == "SPY"
    assert full[400].switch_reason == "none"
    # VOO launches at idx 300 -> 252nd calendar trading day is idx 551 -> 60d consecutive >=25%
    # lead runs idx 551..610 (60 days) -> switches at idx 610 close (effective 611)!
    assert full[609].leader_symbol == "SPY"
    assert full[610].leader_symbol == "VOO"
    assert full[610].switch_reason == "buffer_switch"
    assert full[610].effective_date == dates[611]


def test_s1_dynamic_metadata_disqualification_forced_switch_and_overlap_rejection() -> None:
    """S1: time-varying metadata immediately switches on index/structure disqualification."""
    dates = _make_trading_dates(320, start=_U2_START)
    # ETFA tracks S&P 500 on days 0..269, then changes index to Nasdaq-100 on day 270!
    etfa_sp500 = _meta(
        "ETFA",
        inception_date=dates[0],
        valid_from=dates[0],
        valid_to=dates[269],
        benchmark_family=None,
        benchmark_index_name="S&P 500 Index",
    )
    etfa_ndx = _meta(
        "ETFA",
        inception_date=dates[0],
        valid_from=dates[270],
        valid_to=None,
        benchmark_family=None,
        benchmark_index_name="NASDAQ-100 Index",
    )
    etfb = _meta("ETFB", inception_date=dates[0])
    # ETFC was Nasdaq-100 until day 279, enters S&P 500 on day 280 with huge volume (no lookahead!).
    etfc_ndx = _meta(
        "ETFC",
        inception_date=dates[0],
        valid_from=dates[0],
        valid_to=dates[279],
        benchmark_family=None,
        benchmark_index_name="NASDAQ-100 Index",
    )
    etfc_sp500 = _meta(
        "ETFC",
        inception_date=dates[0],
        valid_from=dates[280],
        valid_to=None,
        benchmark_family=None,
        benchmark_index_name="S&P 500 Index",
    )

    bars = [
        bar
        for d in dates
        for bar in (
            u2_slots.UnadjustedBar(d, "ETFA", 100.0, 2_000_000.0),
            u2_slots.UnadjustedBar(d, "ETFB", 100.0, 1_000_000.0),
            u2_slots.UnadjustedBar(d, "ETFC", 100.0, 5_000_000.0),
        )
    ]

    dec = u2_slots.select_slot_leaders(
        slot_id="us_large_cap_equity",
        trading_dates=dates,
        metadata=[etfa_sp500, etfa_ndx, etfb, etfc_ndx, etfc_sp500],
        bars=bars,
    )
    # Day 251..269: ETFA leads (ETFC is NOT eligible yet because it tracked Nasdaq-100!).
    assert dec[251].leader_symbol == "ETFA"
    assert dec[269].leader_symbol == "ETFA"
    # Day 270: ETFA loses S&P 500 eligibility -> immediate forced_disqualification switch to ETFB!
    assert dec[270].leader_symbol == "ETFB"
    assert dec[270].switch_reason == "forced_disqualification"
    assert dec[270].effective_date == dates[271]
    assert dec[270].eligible_count == 1  # only ETFB (ETFC not in slot until day 280)
    # Day 280: ETFC enters slot -> eligible_count rises to 2, ETFB still leads until 60d buffer!
    assert dec[280].eligible_count == 2
    assert dec[280].leader_symbol == "ETFB"

    # Overlapping metadata intervals MUST raise ValueError!
    overlap_a = _meta("ETFA", inception_date=dates[0], valid_from=dates[0], valid_to=dates[100])
    overlap_b = _meta("ETFA", inception_date=dates[0], valid_from=dates[100], valid_to=None)
    with pytest.raises(ValueError, match="重叠"):
        u2_slots.select_slot_leaders(
            slot_id="us_large_cap_equity",
            trading_dates=dates[:150],
            metadata=[overlap_a, overlap_b],
            bars=[],
        )


def test_s2_incumbent_short_halt_does_not_lower_switch_hurdle_and_hysteresis() -> None:
    """S2 + hysteresis + 4d/5d halt + delist + causality."""
    dates = _make_trading_dates(500, start=_U2_START)
    etf_a = _meta("ETFA", inception_date=dates[0])
    etf_b = _meta("ETFB", inception_date=dates[0])

    # Exact Model B S2 scenario: ETFB trades 1.24x ETFA (< 1.25x); ETFA halts for 1 day on idx 270
    # (and later 4 consecutive days on idx 350..353) -> MUST NEVER trigger buffer_switch!
    bars_s2: list[u2_slots.UnadjustedBar] = []
    for i, d in enumerate(dates):
        halted = (i == 270) or (350 <= i <= 353)
        bars_s2.append(
            u2_slots.UnadjustedBar(
                d,
                "ETFA",
                100.0,
                0.0 if halted else 1_000_000.0,
                is_halted=halted,
            )
        )
        bars_s2.append(
            u2_slots.UnadjustedBar(d, "ETFB", 100.0, 900_000.0 if i <= 251 else 1_240_000.0)
        )

    dec_s2 = u2_slots.select_slot_leaders(
        slot_id="us_large_cap_equity",
        trading_dates=dates,
        metadata=[etf_a, etf_b],
        bars=bars_s2,
    )
    assert dec_s2[251].leader_symbol == "ETFA"
    assert all(item.leader_symbol == "ETFA" for item in dec_s2[251:])
    assert not any(item.switch_reason == "buffer_switch" for item in dec_s2)

    # Hysteresis: 60d consecutive >=25% lead with day-59 streak reset, then clean 60d switch.
    bars_hyst: list[u2_slots.UnadjustedBar] = []
    for i, d in enumerate(dates):
        if i <= 251:
            vol_a, vol_b = 1_000_000.0, 900_000.0
        elif i == 316:
            vol_a, vol_b = 200_000_000.0, 4_000_000.0
        else:
            vol_a, vol_b = 1_000_000.0, 4_000_000.0
        bars_hyst.append(u2_slots.UnadjustedBar(d, "ETFA", 100.0, vol_a))
        bars_hyst.append(u2_slots.UnadjustedBar(d, "ETFB", 100.0, vol_b))

    dec_hyst = u2_slots.select_slot_leaders(
        slot_id="us_large_cap_equity",
        trading_dates=dates,
        metadata=[etf_a, etf_b],
        bars=bars_hyst,
    )
    assert all(item.leader_symbol is None for item in dec_hyst[:251])
    assert dec_hyst[251].leader_symbol == "ETFA"
    assert dec_hyst[434].leader_symbol == "ETFA"
    switches = [item for item in dec_hyst if item.switch_reason == "buffer_switch"]
    assert len(switches) == 1
    assert switches[0].decision_date == dates[435]
    assert switches[0].effective_date == dates[436]
    assert switches[0].leader_symbol == "ETFB"

    # 5th consecutive halt day forces switch; delist forces immediate switch.
    bars_5halt = [
        bar
        for i, d in enumerate(dates[:300])
        for bar in (
            u2_slots.UnadjustedBar(
                d, "ETFA", 100.0, 0.0 if 260 <= i <= 264 else 2_000_000.0, is_halted=260 <= i <= 264
            ),
            u2_slots.UnadjustedBar(d, "ETFB", 100.0, 1_000_000.0),
        )
    ]
    dec_5halt = u2_slots.select_slot_leaders(
        slot_id="us_large_cap_equity",
        trading_dates=dates[:300],
        metadata=[etf_a, etf_b],
        bars=bars_5halt,
    )
    assert dec_5halt[263].leader_symbol == "ETFA"
    assert dec_5halt[264].leader_symbol == "ETFB"
    assert dec_5halt[264].switch_reason == "forced_delist_or_halt"

    etf_a_delist = _meta("ETFA", inception_date=dates[0], delist_date=dates[260])
    bars_delist = [
        u2_slots.UnadjustedBar(d, "ETFA", 100.0, 2_000_000.0, is_delisted=(i >= 260))
        for i, d in enumerate(dates[:300])
    ] + [u2_slots.UnadjustedBar(d, "ETFB", 100.0, 1_000_000.0) for d in dates[:300]]
    dec_delist = u2_slots.select_slot_leaders(
        slot_id="us_large_cap_equity",
        trading_dates=dates[:300],
        metadata=[etf_a_delist, etf_b],
        bars=bars_delist,
    )
    assert dec_delist[259].leader_symbol == "ETFA"
    assert dec_delist[260].leader_symbol == "ETFB"
    assert dec_delist[260].switch_reason == "forced_delist_or_halt"

    # Strict causality: 1000x future spike at day 270 leaves days 0..269 bit-identical.
    bars_base = [u2_slots.UnadjustedBar(d, "ETFA", 100.0, 1_000_000.0) for d in dates[:340]] + [
        u2_slots.UnadjustedBar(d, "ETFB", 100.0, 800_000.0) for d in dates[:340]
    ]
    bars_spike = [u2_slots.UnadjustedBar(d, "ETFA", 100.0, 1_000_000.0) for d in dates[:340]] + [
        u2_slots.UnadjustedBar(d, "ETFB", 100.0, 800_000_000.0 if i >= 270 else 800_000.0)
        for i, d in enumerate(dates[:340])
    ]
    assert (
        u2_slots.select_slot_leaders(
            slot_id="us_large_cap_equity",
            trading_dates=dates[:340],
            metadata=[etf_a, etf_b],
            bars=bars_base,
        )[:270]
        == u2_slots.select_slot_leaders(
            slot_id="us_large_cap_equity",
            trading_dates=dates[:340],
            metadata=[etf_a, etf_b],
            bars=bars_spike,
        )[:270]
    )
