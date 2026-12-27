"""G6 public-data conservative paper-trading simulator, stop monitor, and E5 evaluator.

Strictly offline/public-market simulation with zero exchange authentication or live execution
code (Rule 1, Decision 0058, Decision 0059).
"""

from sqp.paper.e5 import (
    CycleSlippageRecord,
    E5Status,
    PaperE5Verdict,
    evaluate_paper_e5,
    student_t_critical_95,
    student_t_two_sided_cdf,
)
from sqp.paper.portfolio import AccountingMode, PaperPortfolio, PeriodStepResult
from sqp.paper.simulator import (
    CycleSlippageSummary,
    ExecutionBar,
    ExecutionStyle,
    FillEvent,
    FillIntent,
    FillResult,
    FillStatus,
    Side,
    aggregate_cycle_slippage,
    signed_slippage_bps,
    simulate_fill,
)
from sqp.paper.stops import (
    ReturnBasis,
    StopCheckResult,
    StopConditionsSpec,
    StopMonitor,
    UniverseId,
    evaluate_cusum_state,
    validate_stop_conditions,
)
from sqp.paper.store import (
    GENESIS_SHA256,
    PAPER_SCHEMA_VERSION,
    PaperIntegrityError,
    StoredPaperSession,
    append_paper_day_record,
    evaluate_stored_paper_session,
    init_paper_session_store,
    load_paper_session,
    paper_day_key,
    paper_days_prefix,
    paper_reports_prefix,
    paper_spec_key,
)

__all__ = [
    "GENESIS_SHA256",
    "PAPER_SCHEMA_VERSION",
    "AccountingMode",
    "CycleSlippageRecord",
    "CycleSlippageSummary",
    "E5Status",
    "ExecutionBar",
    "ExecutionStyle",
    "FillEvent",
    "FillIntent",
    "FillResult",
    "FillStatus",
    "PaperE5Verdict",
    "PaperIntegrityError",
    "PaperPortfolio",
    "PeriodStepResult",
    "ReturnBasis",
    "Side",
    "StopCheckResult",
    "StopConditionsSpec",
    "StopMonitor",
    "StoredPaperSession",
    "UniverseId",
    "aggregate_cycle_slippage",
    "append_paper_day_record",
    "evaluate_cusum_state",
    "evaluate_paper_e5",
    "evaluate_stored_paper_session",
    "init_paper_session_store",
    "load_paper_session",
    "paper_day_key",
    "paper_days_prefix",
    "paper_reports_prefix",
    "paper_spec_key",
    "signed_slippage_bps",
    "simulate_fill",
    "student_t_critical_95",
    "student_t_two_sided_cdf",
    "validate_stop_conditions",
]
