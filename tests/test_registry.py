"""Universe and hypothesis cards: schema, stricter-only thresholds, freeze after registration."""

from __future__ import annotations

from conftest import UNIVERSE

DRAFT = """id = "H-0001"
title = "测试假说"
family = "crypto.test"
universe = "U9"
status = "draft"
created = 2026-11-24
mechanism = "谁在付钱，为什么会一直付"
predictions = ["主要预测"]
falsification = "什么结果算否定"
"""

REGISTERED = (
    DRAFT.replace('status = "draft"', 'status = "registered"')
    + """
[registration]
registered_at = 2026-11-25
segments = ["confirmation"]
min_effect_sharpe = 1.5
test_plan = "冻结的检验方案"
literature_exposure = "查过 arXiv:2510.14435，没有覆盖本假说"

[thresholds]
t_stat = 3.0
deflated_sharpe = 0.95
pbo = 0.10
cost_multiplier = 2.0
"""
)

CARD = "registry/hypotheses/H-0001.toml"


def setup(sandbox, card: str) -> None:
    sandbox.write("registry/universes/U9.toml", UNIVERSE)
    sandbox.write(CARD, card)


def test_valid_cards_pass(sandbox):
    setup(sandbox, REGISTERED)
    assert sandbox.rules() == set()


def test_segments_must_be_contiguous(sandbox):
    sandbox.write("registry/universes/U9.toml", UNIVERSE.replace("2021-01-01", "2021-01-05"))
    assert "universe-schema" in sandbox.rules()


def test_unknown_universe(sandbox):
    setup(sandbox, DRAFT.replace('universe = "U9"', 'universe = "U404"'))
    assert "hypothesis-schema" in sandbox.rules()


def test_id_must_match_file_name(sandbox):
    setup(sandbox, DRAFT.replace('id = "H-0001"', 'id = "H-0002"'))
    assert "hypothesis-schema" in sandbox.rules()


def test_thresholds_cannot_be_loosened(sandbox):
    setup(sandbox, REGISTERED.replace("t_stat = 3.0", "t_stat = 2.0"))
    assert "hypothesis-schema" in sandbox.rules()
    setup(sandbox, REGISTERED.replace("pbo = 0.10", "pbo = 0.30"))
    assert "hypothesis-schema" in sandbox.rules()


def test_mechanism_exception_needs_a_reason(sandbox):
    loosened = REGISTERED.replace("t_stat = 3.0", "t_stat = 2.85")
    setup(sandbox, loosened)
    assert "hypothesis-schema" in sandbox.rules()
    reason = 'test_plan = "冻结的检验方案"\nmechanism_exception = "做市商对冲有明确的公开机制"'
    setup(sandbox, loosened.replace('test_plan = "冻结的检验方案"', reason))
    assert sandbox.rules() == set()
    # Gate D (Decision 0041): the pre-Gate-D 2.5 floor now fails even with a mechanism reason.
    too_loose = REGISTERED.replace("t_stat = 3.0", "t_stat = 2.5")
    setup(sandbox, too_loose.replace('test_plan = "冻结的检验方案"', reason))
    assert "hypothesis-schema" in sandbox.rules()


def test_registered_card_is_frozen_except_status(sandbox):
    setup(sandbox, REGISTERED)
    base = sandbox.commit()
    sandbox.write(CARD, REGISTERED.replace("谁在付钱", "换了一个机制"))
    assert "hypothesis-frozen" in sandbox.rules(base)
    sandbox.write(CARD, REGISTERED.replace('status = "registered"', 'status = "rejected"'))
    assert sandbox.rules(base) == set()
    sandbox.write(CARD, REGISTERED.replace('status = "registered"', 'status = "draft"'))
    assert "hypothesis-frozen" in sandbox.rules(base)


def test_drafts_may_change(sandbox):
    setup(sandbox, DRAFT)
    base = sandbox.commit()
    sandbox.write(CARD, DRAFT.replace("谁在付钱", "换了一个机制"))
    assert sandbox.rules(base) == set()


def test_derived_numbers_stay_out_of_public_ledgers(sandbox):
    from sqp import ledger

    path = sandbox.root / "registry/ledger/trials.jsonl"
    ledger.append(path, {"kind": "trial", "result_fingerprint": "sha256:" + "0" * 64})
    assert sandbox.rules() == set()
    ledger.append(path, {"kind": "trial", "metrics": {"sharpe": 1.2}})
    assert "derived-results" in sandbox.rules()


def test_registration_must_declare_literature_exposure(sandbox):
    setup(
        sandbox,
        REGISTERED.replace('literature_exposure = "查过 arXiv:2510.14435，没有覆盖本假说"\n', ""),
    )
    assert "hypothesis-schema" in sandbox.rules()


def test_hypotheses_cannot_be_deleted(sandbox):
    setup(sandbox, DRAFT)
    base = sandbox.commit()
    sandbox.remove(CARD)
    assert "no-delete" in sandbox.rules(base)


def test_forward_only_card_threshold_and_window_rules(sandbox):
    fwd_universe = (
        UNIVERSE
        + """
[calendar]
id = "crypto_utc_daily"

[risk_free]
series_id = "us_treasury_3m_cmt"
dataset = "datasets/us-treasury/ust-par-yield-curve/v1"
column = "3 Mo"
day_count = 365.0
max_staleness_days = 10
"""
    )
    sandbox.write("registry/universes/U9.toml", fwd_universe)
    fwd_card = (
        DRAFT.replace('status = "draft"', 'status = "registered"')
        + """
[registration]
registered_at = 2022-01-01
segments = ["forward"]
planned_forward_start_date = 2022-01-01
planned_forward_end_date = 2023-01-01
min_effect_sharpe = 1.5
test_plan = "纯前向冻结方案"
literature_exposure = "无暴露"

[thresholds]
t_stat = 2.20
deflated_sharpe = 0.95
pbo = 0.10
cost_multiplier = 2.0
"""
    )
    sandbox.write(CARD, fwd_card)
    assert sandbox.rules() == set()

    # Too low (< 2.20) rejected even on forward-only.
    sandbox.write(CARD, fwd_card.replace("t_stat = 2.20", "t_stat = 2.19"))
    assert "hypothesis-schema" in sandbox.rules()

    # Missing pre-locked window rejected on forward-only.
    no_win = fwd_card.replace("planned_forward_start_date = 2022-01-01\n", "").replace(
        "planned_forward_end_date = 2023-01-01\n", ""
    )
    sandbox.write(CARD, no_win)
    assert "hypothesis-schema" in sandbox.rules()

    # Mixed segments ["confirmation", "forward"] MUST NOT use t_stat = 2.20.
    sandbox.write(
        CARD, fwd_card.replace('segments = ["forward"]', 'segments = ["confirmation", "forward"]')
    )
    assert "hypothesis-schema" in sandbox.rules()

    # Short window (< 365 crypto daily days) rejected.
    sandbox.write(
        CARD,
        fwd_card.replace(
            "planned_forward_end_date = 2023-01-01", "planned_forward_end_date = 2022-06-01"
        ),
    )
    assert "hypothesis-schema" in sandbox.rules()

    # Hindsight registration (registered_at > start) rejected without allowlist.
    sandbox.write(
        CARD, fwd_card.replace("registered_at = 2022-01-01", "registered_at = 2022-01-02")
    )
    assert "hypothesis-schema" in sandbox.rules()

    # Retired blind-replication card with confirmation+vault+forward and t_stat=3.0 keeps passing.
    retired_blind = REGISTERED.replace('status = "registered"', 'status = "retired"').replace(
        'segments = ["confirmation"]', 'segments = ["confirmation", "vault", "forward"]'
    )
    sandbox.write(CARD, retired_blind)
    assert sandbox.rules() == set()

    # P2-1: Non-retired mixed-segment card with "forward" MUST declare planned_forward_* window
    # (prevents Rule-7 permanent deadlock after merge).
    mixed_no_win = REGISTERED.replace(
        'segments = ["confirmation"]', 'segments = ["confirmation", "forward"]'
    )
    sandbox.write(CARD, mixed_no_win)
    assert "hypothesis-schema" in sandbox.rules()

    # P2-2: planned_evaluation_frequency = "monthly" requires >= 52 calendar months at registration.
    short_monthly = fwd_card.replace(
        "planned_forward_end_date = 2023-01-01",
        'planned_forward_end_date = 2023-12-31\nplanned_evaluation_frequency = "monthly"',
    )
    sandbox.write(CARD, short_monthly)
    assert "hypothesis-schema" in sandbox.rules()

    long_monthly = fwd_card.replace(
        "planned_forward_end_date = 2023-01-01",
        'planned_forward_end_date = 2026-12-31\nplanned_evaluation_frequency = "monthly"',
    )
    sandbox.write(CARD, long_monthly)
    assert sandbox.rules() == set()

    bad_freq = fwd_card.replace(
        "planned_forward_end_date = 2023-01-01",
        'planned_forward_end_date = 2023-01-01\nplanned_evaluation_frequency = "hourly"',
    )
    sandbox.write(CARD, bad_freq)
    assert "hypothesis-schema" in sandbox.rules()

    # P1-2: Precommitted clock H-0009 registered after max_registered_at (2027-02-28) is rejected.
    h9_path = "registry/hypotheses/H-0009.toml"
    sandbox.remove(CARD)
    h9_base = (
        DRAFT.replace('id = "H-0001"', 'id = "H-0009"').replace(
            'status = "draft"', 'status = "registered"'
        )
        + """
[registration]
registered_at = 2027-02-28
segments = ["forward"]
planned_forward_start_date = 2026-12-01
planned_forward_end_date = 2027-11-30
precommitted_clock_decision = "0030"
min_effect_sharpe = 1.0
test_plan = "H-0009 precommitted"
literature_exposure = "无暴露"

[thresholds]
t_stat = 2.20
deflated_sharpe = 0.95
pbo = 0.10
cost_multiplier = 2.0
"""
    )
    sandbox.write(h9_path, h9_base)
    assert sandbox.rules() == set()
    sandbox.write(
        h9_path, h9_base.replace("registered_at = 2027-02-28", "registered_at = 2027-03-01")
    )
    assert "hypothesis-schema" in sandbox.rules()
    sandbox.remove(h9_path)

    # P2-1 fail-closed: missing [forward] in config/protocol.toml emits a config violation.
    sandbox.write(CARD, fwd_card)
    proto_orig = (sandbox.root / "config/protocol.toml").read_text(encoding="utf-8")
    proto_no_fwd = proto_orig.split("[forward]")[0]
    sandbox.write("config/protocol.toml", proto_no_fwd)
    assert "config" in sandbox.rules()
