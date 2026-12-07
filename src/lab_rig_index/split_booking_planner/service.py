"""Service facade for split/relay combo-slot planning and atomic segment submission."""

from __future__ import annotations

import sqlite3
from typing import Any

from lab_rig_index.bench_gen_pointer.service import BenchGenPointerService
from lab_rig_index.cert_shard_posting.service import CertShardPostingService
from lab_rig_index.core.generation_store import LabIndexError, iso_utc_stamp, sha256_canonical
from lab_rig_index.rig_calendar_ingest.contracts import RigCalendarRecord, TimeSlotInterval
from lab_rig_index.rig_calendar_ingest.service import RigCalendarIngestService
from lab_rig_index.split_booking_planner.contracts import (
    ComboBookingReceipt,
    ComboPlan,
    SegmentBookingRecord,
    SegmentSlot,
    SplitBookingRequest,
    SplitPlanResult,
)
from lab_rig_index.split_booking_planner.segment_builder import (
    assign_booking_ids,
    enumerate_segment_chains,
)


class SplitBookingPlannerService:
    """Build confirmable serial combo schedules and submit their segments atomically."""

    def __init__(
        self,
        shard_posting: CertShardPostingService,
        calendar_ingest: RigCalendarIngestService,
        gen_pointer: BenchGenPointerService | None = None,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self.shard_posting = shard_posting
        self.calendar_ingest = calendar_ingest
        self.gen_pointer = gen_pointer
        cfg = (policy or {}).get("split_booking_planner", {})
        self.max_candidate_plans = int(cfg.get("max_candidate_plans", 50))
        self.relay_rig_switch_penalty = int(cfg.get("relay_rig_switch_penalty", 15))

    def _validate_request(self, request: SplitBookingRequest) -> None:
        """Reject malformed half-open windows and non-positive scheduling parameters."""
        if request.window_end <= request.window_start:
            raise LabIndexError(
                "INVERTED_OR_ZERO_INTERVAL",
                f"Split booking window [{request.window_start}, {request.window_end}) is empty or inverted",
            )
        if request.duration_minutes <= 0:
            raise LabIndexError(
                "INVERTED_OR_ZERO_INTERVAL",
                f"Split booking duration must be positive, got {request.duration_minutes}",
            )
        if request.min_segment_minutes <= 0:
            raise LabIndexError(
                "SEGMENT_BELOW_MIN_LENGTH",
                f"min_segment_minutes must be positive, got {request.min_segment_minutes}",
            )
        if request.handoff_gap_minutes < 0:
            raise LabIndexError(
                "HANDOFF_GAP_INSUFFICIENT",
                f"handoff_gap_minutes must be non-negative, got {request.handoff_gap_minutes}",
            )
        if not request.required_certs:
            raise LabIndexError(
                "SPLIT_EMPTY_CERTS",
                "Split booking requires at least one certification code",
            )

    def plan_combo_slots(
        self,
        request: SplitBookingRequest,
        rig_records: dict[str, RigCalendarRecord],
    ) -> SplitPlanResult:
        """Enumerate, rank, and return same-rig split and cross-rig relay combo plans."""
        self._validate_request(request)
        diagnostics: list[str] = []
        active_gen = self.gen_pointer.current_gen_id() if self.gen_pointer else ""

        bitmask_res = self.shard_posting.query_eligible_rigs(
            shard_id=request.shard_id,
            required_certs=request.required_certs,
        )
        gen_id = bitmask_res.gen_id or active_gen
        required = set(request.required_certs)

        # Defense in depth: bitmask already intersects certs and removes tombstoned
        # (quarantined) rigs; re-check per-record cert completeness before searching.
        eligible: list[str] = []
        for rig_id in bitmask_res.eligible_rig_ids:
            rec = rig_records.get(rig_id)
            if rec is None:
                continue
            if not required.issubset(set(rec.certs)):
                diagnostics.append(f"CERT_INCOMPLETE_RIG_SKIPPED:{rig_id}")
                continue
            eligible.append(rig_id)
        if not eligible:
            return SplitPlanResult(
                request_id=request.request_id,
                gen_id=gen_id,
                status="NO_COMBO_SLOT",
                ranked_plans=(),
                diagnostics=tuple(diagnostics + ["NO_ELIGIBLE_RIGS"]),
            )

        chains = enumerate_segment_chains(
            rig_records=rig_records,
            eligible_rig_ids=tuple(eligible),
            window_start=request.window_start,
            window_end=request.window_end,
            remaining_minutes=request.duration_minutes,
            min_segment_minutes=max(1, request.min_segment_minutes),
            handoff_gap_minutes=max(0, request.handoff_gap_minutes),
            max_plans=self.max_candidate_plans,
        )
        if not chains:
            return SplitPlanResult(
                request_id=request.request_id,
                gen_id=gen_id,
                status="NO_COMBO_SLOT",
                ranked_plans=(),
                diagnostics=tuple(diagnostics + ["NO_COMBO_SLOT"]),
            )

        plans: list[ComboPlan] = []
        for idx, chain in enumerate(chains):
            plan_id = f"PLAN-{idx + 1:03d}"
            named = assign_booking_ids(request.request_id, plan_id, tuple(chain))
            plan = self._build_combo_plan(plan_id, request, gen_id, named)
            plans.append(plan)

        plans.sort(key=self._plan_rank_key)
        ranked = tuple(plans[i] for i in range(min(len(plans), self.max_candidate_plans)))
        return SplitPlanResult(
            request_id=request.request_id,
            gen_id=gen_id,
            status="PLANNED",
            ranked_plans=ranked,
            diagnostics=tuple(diagnostics),
        )

    def _build_combo_plan(
        self,
        plan_id: str,
        request: SplitBookingRequest,
        gen_id: str,
        segments: tuple[SegmentSlot, ...],
    ) -> ComboPlan:
        work_minutes = sum(seg.minutes for seg in segments)
        gap_minutes = sum(seg.handoff_gap_before for seg in segments)
        distinct = len({seg.rig_id for seg in segments})
        plan_start = segments[0].start_min
        plan_end = segments[-1].end_min
        effective_free = sum(
            seg.minutes + seg.handoff_gap_before for seg in segments
        )
        diagnostics: list[str] = []
        if work_minutes != request.duration_minutes:
            diagnostics.append(f"WORK_MINUTE_MISMATCH:{work_minutes}!={request.duration_minutes}")
        if any(seg.minutes < request.min_segment_minutes for seg in segments):
            diagnostics.append("SEGMENT_BELOW_MIN_LENGTH")
        if any(
            seg.start_min < request.window_start or seg.end_min > request.window_end
            for seg in segments
        ):
            diagnostics.append("SEGMENT_OUTSIDE_WINDOW")
        return ComboPlan(
            plan_id=plan_id,
            request_id=request.request_id,
            gen_id=gen_id,
            segments=segments,
            total_work_minutes=work_minutes,
            total_handoff_gap_minutes=gap_minutes,
            plan_start_min=plan_start,
            plan_end_min=plan_end,
            makespan_minutes=plan_end - plan_start,
            distinct_rig_count=distinct,
            same_rig=distinct == 1,
            relay=distinct > 1,
            effective_free_minutes=effective_free,
            diagnostics=tuple(diagnostics),
        )

    def _plan_rank_key(self, plan: ComboPlan) -> tuple[Any, ...]:
        """Earlier completion first; same-rig split preferred among equal makespans.

        Cross-rig relay may legitimately finish earlier, so makespan dominates the
        rig-switch preference (a fixed penalty breaks near-ties deterministically).
        """
        switch_penalty = (plan.distinct_rig_count - 1) * self.relay_rig_switch_penalty
        return (
            plan.plan_end_min + switch_penalty,
            plan.plan_end_min,
            plan.distinct_rig_count,
            plan.total_handoff_gap_minutes,
            plan.plan_start_min,
            plan.plan_id,
        )

    def submit_combo_booking(
        self,
        request: SplitBookingRequest,
        plan: ComboPlan,
        rig_records: dict[str, RigCalendarRecord],
        store: Any,
        expected_active_gen_id: str,
    ) -> tuple[ComboBookingReceipt, dict[str, RigCalendarRecord]]:
        """Validate then commit all plan segments in one WAL transaction.

        Any segment ledger failure aborts the whole batch: no placeholder rows may
        remain, and no rig free interval is mutated.
        """
        active_gen = self.gen_pointer.current_gen_id() if self.gen_pointer else plan.gen_id
        if expected_active_gen_id != active_gen:
            raise LabIndexError(
                "STALE_GENERATION_CONFLICT",
                f"expected_active_gen_id={expected_active_gen_id!r}, actual={active_gen!r}",
            )
        self._assert_plan_bookable(request, plan)
        # Dry-run the free-pool reservation first: if any segment is not fully
        # available we abort before touching the WAL, leaving no placeholder rows.
        updated_records = self._reserve_segments(plan, rig_records)

        rows = [
            SegmentBookingRecord(
                booking_id=seg.booking_id,
                plan_id=plan.plan_id,
                request_id=request.request_id,
                segment_index=seg.segment_index,
                rig_id=seg.rig_id,
                shard_id=request.shard_id,
                assay_code="|".join(request.required_certs),
                start_min=seg.start_min,
                end_min=seg.end_min,
                status="ACTIVE",
                gen_id=active_gen,
            )
            for seg in plan.segments
        ]
        # All segments land in one BEGIN IMMEDIATE/COMMIT; any ledger failure rolls
        # back the whole batch and the not-yet-applied free-pool changes are dropped.
        self._insert_bookings_atomic(store, rows)

        receipt = ComboBookingReceipt(
            request_id=request.request_id,
            plan_id=plan.plan_id,
            gen_id=active_gen,
            status="COMMITTED",
            segment_booking_ids=tuple(row.booking_id for row in rows),
            committed_count=len(rows),
            rolled_back_count=0,
        )
        return receipt, updated_records

    def _assert_plan_bookable(self, request: SplitBookingRequest, plan: ComboPlan) -> None:
        if plan.request_id != request.request_id:
            raise LabIndexError(
                "COMBO_PLAN_MISMATCH",
                f"Plan {plan.plan_id} belongs to {plan.request_id!r}, not {request.request_id!r}",
            )
        if plan.total_work_minutes != request.duration_minutes:
            raise LabIndexError(
                "COMBO_CAPACITY_INSUFFICIENT",
                f"Plan covers {plan.total_work_minutes} minutes, order needs {request.duration_minutes}",
            )
        for seg in plan.segments:
            if seg.minutes < request.min_segment_minutes:
                raise LabIndexError(
                    "SEGMENT_BELOW_MIN_LENGTH",
                    f"Segment {seg.segment_index} length {seg.minutes} < {request.min_segment_minutes}",
                )
            if seg.start_min < request.window_start or seg.end_min > request.window_end:
                raise LabIndexError(
                    "SEGMENT_OUTSIDE_WINDOW",
                    f"Segment {seg.segment_index} [{seg.start_min},{seg.end_min}) escapes request window",
                )
        for prev, seg in zip(plan.segments, plan.segments[1:]):
            if seg.start_min < prev.end_min:
                raise LabIndexError(
                    "SEGMENT_ORDER_VIOLATION",
                    f"Segment {seg.segment_index} starts {seg.start_min} before prior segment ends {prev.end_min}",
                )
            if prev.rig_id == seg.rig_id:
                if seg.handoff_gap_before != 0:
                    raise LabIndexError(
                        "HANDOFF_GAP_ON_SAME_RIG",
                        f"Same-rig segment {seg.segment_index} must not carry a handoff gap",
                    )
            elif seg.start_min < prev.end_min + request.handoff_gap_minutes:
                raise LabIndexError(
                    "HANDOFF_GAP_INSUFFICIENT",
                    f"Segment {seg.segment_index} starts {seg.start_min} before handoff earliest "
                    f"{prev.end_min + request.handoff_gap_minutes}",
                )

    def _insert_bookings_atomic(self, store: Any, rows: list[SegmentBookingRecord]) -> None:
        """Insert every segment row inside one BEGIN IMMEDIATE/COMMIT WAL transaction."""
        payload = [
            {
                "booking_id": row.booking_id,
                "rig_id": row.rig_id,
                "shard_id": row.shard_id,
                "assay_code": row.assay_code,
                "start": row.start_min,
                "end": row.end_min,
                "status": row.status,
                "ttl_minutes": 60,
            }
            for row in rows
        ]
        try:
            with store.wal_conn() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    for item in payload:
                        conn.execute(
                            """
                            INSERT INTO rig_bookings
                            (booking_id, rig_id, shard_id, assay_code, start_min, end_min,
                             status, gen_id, ttl_minutes, elapsed_minutes, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?);
                            """,
                            (
                                item["booking_id"],
                                item["rig_id"],
                                item["shard_id"],
                                item["assay_code"],
                                item["start"],
                                item["end"],
                                item["status"],
                                rows[0].gen_id,
                                item["ttl_minutes"],
                                iso_utc_stamp(),
                            ),
                        )
                    conn.execute("COMMIT;")
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise
        except sqlite3.IntegrityError as exc:
            raise LabIndexError("COMBO_SEGMENT_LEDGER_FAILED", f"Segment ledger insert failed: {exc}") from exc
        except sqlite3.DatabaseError as exc:
            raise LabIndexError("COMBO_SEGMENT_LEDGER_FAILED", f"Segment ledger write failed: {exc}") from exc

    def _reserve_segments(
        self,
        plan: ComboPlan,
        rig_records: dict[str, RigCalendarRecord],
    ) -> dict[str, RigCalendarRecord]:
        """Subtract committed segment intervals from each rig's free half-open intervals."""
        cuts_by_rig: dict[str, list[TimeSlotInterval]] = {}
        for seg in plan.segments:
            cuts_by_rig.setdefault(seg.rig_id, []).append(
                TimeSlotInterval(seg.start_min, seg.end_min)
            )
        updated: dict[str, RigCalendarRecord] = {}
        for rig_id, cuts in cuts_by_rig.items():
            rec = rig_records.get(rig_id)
            if rec is None:
                raise LabIndexError("COMBO_SEGMENT_LEDGER_FAILED", f"Rig record unavailable for {rig_id}")
            remaining, removed = self.calendar_ingest.subtract_intervals(rec.free_intervals, cuts)
            removed_minutes = sum(iv.minutes for iv in removed)
            expected = sum(iv.minutes for iv in cuts)
            if removed_minutes != expected:
                raise LabIndexError(
                    "COMBO_SEGMENT_LEDGER_FAILED",
                    f"Rig {rig_id} free-pool reservation mismatch: removed {removed_minutes} != {expected}",
                )
            updated[rig_id] = RigCalendarRecord(
                rig_id=rec.rig_id,
                shard_id=rec.shard_id,
                certs=rec.certs,
                free_intervals=tuple(remaining),
                effective_windows=rec.effective_windows,
                total_free_minutes=sum(iv.minutes for iv in remaining),
                pass_log_odds=rec.pass_log_odds,
                exposure_rank=rec.exposure_rank,
                overlap_diagnostics=rec.overlap_diagnostics,
                rejected_intervals=rec.rejected_intervals,
            )
        return updated

    def plan_digest(self, plan: ComboPlan) -> str:
        """Stable SHA-256 digest over a plan's segment geometry for idempotency checks."""
        body = [
            [seg.segment_index, seg.rig_id, seg.start_min, seg.end_min, seg.minutes]
            for seg in plan.segments
        ]
        return sha256_canonical({"request_id": plan.request_id, "segments": body})
