"""Data contracts for outsourced-order split/relay combo-slot scheduling."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class SplitBookingRequest:
    """Outsourced inspection order whose work may be split across serial machine segments."""

    request_id: str
    shard_id: str
    required_certs: tuple[str, ...]
    window_start: int
    window_end: int
    duration_minutes: int
    min_segment_minutes: int
    handoff_gap_minutes: int


@dataclass(frozen=True)
class SegmentSlot:
    """One serial half-open [start, end) machine-hour segment of a combo plan."""

    segment_index: int
    rig_id: str
    start_min: int
    end_min: int
    minutes: int
    handoff_gap_before: int
    booking_id: str


@dataclass(frozen=True)
class ComboPlan:
    """A confirmable serial combo schedule covering the full outsourced order duration."""

    plan_id: str
    request_id: str
    gen_id: str
    segments: tuple[SegmentSlot, ...]
    total_work_minutes: int
    total_handoff_gap_minutes: int
    plan_start_min: int
    plan_end_min: int
    makespan_minutes: int
    distinct_rig_count: int
    same_rig: bool
    relay: bool
    effective_free_minutes: int
    diagnostics: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class SplitPlanResult:
    """Ranked combo-plan output for one SplitBookingRequest."""

    request_id: str
    gen_id: str
    status: str  # "PLANNED" | "NO_COMBO_SLOT"
    ranked_plans: tuple[ComboPlan, ...]
    diagnostics: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class SegmentBookingRecord:
    """Per-segment ledger row submitted together as one atomic combo booking batch."""

    booking_id: str
    plan_id: str
    request_id: str
    segment_index: int
    rig_id: str
    shard_id: str
    assay_code: str
    start_min: int
    end_min: int
    status: str
    gen_id: str


@dataclass(frozen=True)
class ComboBookingReceipt:
    """Outcome of an all-or-nothing combo segment submission."""

    request_id: str
    plan_id: str
    gen_id: str
    status: str  # "COMMITTED" | "ABORTED_NO_PLACEHOLDER"
    segment_booking_ids: tuple[str, ...]
    committed_count: int
    rolled_back_count: int
    reason_code: str = ""
    diagnostics: tuple[str, ...] = field(default_factory=tuple)
