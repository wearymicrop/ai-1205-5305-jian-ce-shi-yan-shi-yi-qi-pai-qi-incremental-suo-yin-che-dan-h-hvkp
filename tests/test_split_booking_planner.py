"""Unit tests for split_booking_planner subpackage.

Covers same-rig segment splits, cross-rig relay handoffs, cert completeness,
tombstone/quarantine exclusion, minimum segment length, effective machine-hour
capacity, and all-or-nothing atomic segment submission.
"""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from lab_rig_index.bench_gen_pointer import BenchGenPointerService
from lab_rig_index.cert_shard_posting import CertShardPostingService
from lab_rig_index.core import GenerationSnapshotStore, LabIndexError
from lab_rig_index.rig_calendar_ingest import RigCalendarIngestService
from lab_rig_index.rig_calendar_ingest.contracts import RigCalendarRecord, TimeSlotInterval
from lab_rig_index.split_booking_planner import (
    ComboPlan,
    SplitBookingPlannerService,
    SplitBookingRequest,
)


def _req(
    duration: int = 120,
    min_segment: int = 30,
    handoff: int = 20,
    window: tuple[int, int] = (0, 1440),
    certs: tuple[str, ...] = ("CNAS-PEST-01", "CMA-ADD-05"),
    request_id: str = "REQ-SPLIT-1",
) -> SplitBookingRequest:
    return SplitBookingRequest(
        request_id=request_id,
        shard_id="CHEM-LCMS",
        required_certs=certs,
        window_start=window[0],
        window_end=window[1],
        duration_minutes=duration,
        min_segment_minutes=min_segment,
        handoff_gap_minutes=handoff,
    )


class TestSplitBookingPlanner(unittest.TestCase):
    """Tests for combo-slot enumeration, ranking, constraints, and atomic submission."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = GenerationSnapshotStore(Path(self.tmp.name) / "split.db")
        self.ptr = BenchGenPointerService(self.store)
        self.ptr.advance_generation("gen-1", {"init": True}, expected_active_gen_id="")
        self.ingest = RigCalendarIngestService()
        # RIG-A: full certs, two 90-minute windows separated by a 10-minute gap:
        # no single window fits a 120-min order, so an order of 120 minutes forces
        # either a same-rig split that bridges the gap or a cross-rig relay.
        # RIG-B: full certs, one separate 100-minute window enabling relay handoffs.
        # RIG-C: incomplete certs, must never be selected.
        batch = self.ingest.ingest_rigs(
            [
                {
                    "rig_id": "RIG-A",
                    "shard_id": "CHEM-LCMS",
                    "certs": ["CNAS-PEST-01", "CMA-ADD-05"],
                    "free_intervals": [{"start": 60, "end": 150}, {"start": 160, "end": 250}],
                },
                {
                    "rig_id": "RIG-B",
                    "shard_id": "CHEM-LCMS",
                    "certs": ["CNAS-PEST-01", "CMA-ADD-05"],
                    "free_intervals": [{"start": 300, "end": 400}],
                },
                {
                    "rig_id": "RIG-C",
                    "shard_id": "CHEM-LCMS",
                    "certs": ["CNAS-PEST-01"],
                    "free_intervals": [{"start": 0, "end": 1440}],
                },
            ]
        )
        self.records = batch.records
        self.posting = CertShardPostingService(gen_pointer=self.ptr)
        self.posting.build_index(self.records, gen_id="gen-1")
        self.planner = SplitBookingPlannerService(
            shard_posting=self.posting,
            calendar_ingest=self.ingest,
            gen_pointer=self.ptr,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_same_rig_split_chains_when_no_continuous_long_window(self) -> None:
        """A rig without one long window still yields a confirmable same-rig segmented plan."""
        result = self.planner.plan_combo_slots(_req(duration=120), self.records)
        self.assertEqual(result.status, "PLANNED")
        same_rig_plans = [p for p in result.ranked_plans if p.same_rig]
        self.assertTrue(same_rig_plans, "expected at least one same-rig split plan")
        plan = same_rig_plans[0]
        self.assertEqual(plan.total_work_minutes, 120)
        self.assertEqual(plan.distinct_rig_count, 1)
        self.assertGreaterEqual(len(plan.segments), 2)
        for seg in plan.segments:
            self.assertGreaterEqual(seg.minutes, 30)

    def test_every_segment_respects_half_open_bounds_and_min_length(self) -> None:
        """All segments lie in the window, meet min length, and cover the full duration."""
        result = self.planner.plan_combo_slots(_req(duration=150, min_segment=40), self.records)
        self.assertEqual(result.status, "PLANNED")
        for plan in result.ranked_plans:
            self.assertEqual(sum(s.minutes for s in plan.segments), 150)
            for seg in plan.segments:
                self.assertGreaterEqual(seg.minutes, 40)
                self.assertGreaterEqual(seg.start_min, 0)
                self.assertLessEqual(seg.end_min, 1440)
                self.assertLess(seg.start_min, seg.end_min)
            for prev, seg in zip(plan.segments, plan.segments[1:]):
                self.assertLessEqual(prev.end_min, seg.start_min)

    def test_cross_rig_relay_reserves_handoff_gap_before_next_segment(self) -> None:
        """A relay segment on another rig cannot start before prev_end + handoff gap."""
        request = _req(duration=120, handoff=20)
        result = self.planner.plan_combo_slots(request, self.records)
        relay_plans = [p for p in result.ranked_plans if p.relay]
        self.assertTrue(relay_plans, "expected at least one cross-rig relay plan")
        for plan in relay_plans:
            self.assertGreaterEqual(plan.total_handoff_gap_minutes, 20)
            for prev, seg in zip(plan.segments, plan.segments[1:]):
                if prev.rig_id != seg.rig_id:
                    self.assertEqual(seg.handoff_gap_before, 20)
                    self.assertGreaterEqual(seg.start_min, prev.end_min + 20)
                else:
                    self.assertEqual(seg.handoff_gap_before, 0)

    def test_relay_can_finish_earlier_than_same_rig_split_and_ranks_first(self) -> None:
        """When the relay completes sooner, it outranks the same-rig plan."""
        result = self.planner.plan_combo_slots(_req(duration=120), self.records)
        top = result.ranked_plans[0]
        same_rig = next(p for p in result.ranked_plans if p.same_rig)
        self.assertLessEqual(top.plan_end_min, same_rig.plan_end_min)
        # Deterministic ordering: no plan ends later while ranking earlier on equal keys.
        ends = [p.plan_end_min for p in result.ranked_plans]
        self.assertEqual(ends, sorted(ends))

    def test_incomplete_cert_rig_never_selected(self) -> None:
        """RIG-C lacks CMA-ADD-05 and must be absent from every returned segment."""
        result = self.planner.plan_combo_slots(_req(duration=120), self.records)
        self.assertEqual(result.status, "PLANNED")
        for plan in result.ranked_plans:
            self.assertTrue(all(s.rig_id in {"RIG-A", "RIG-B"} for s in plan.segments))

    def test_quarantined_tombstoned_rig_excluded_from_combos(self) -> None:
        """A tombstoned (isolated) rig is filtered by the bitmask and cannot host segments."""
        self.assertTrue(self.posting.tombstone_rig("CHEM-LCMS", "RIG-B", "gen-1"))
        result = self.planner.plan_combo_slots(_req(duration=120), self.records)
        self.assertEqual(result.status, "PLANNED")
        for plan in result.ranked_plans:
            self.assertTrue(all(s.rig_id != "RIG-B" for s in plan.segments))
        eligible = self.posting.query_eligible_rigs(
            "CHEM-LCMS", ("CNAS-PEST-01", "CMA-ADD-05")
        ).eligible_rig_ids
        self.assertNotIn("RIG-B", eligible)

    def test_no_combo_slot_when_effective_hours_insufficient(self) -> None:
        """Total effective free hours below the order duration returns NO_COMBO_SLOT."""
        result = self.planner.plan_combo_slots(_req(duration=9999), self.records)
        self.assertEqual(result.status, "NO_COMBO_SLOT")
        self.assertIn("NO_COMBO_SLOT", result.diagnostics)
        self.assertEqual(result.ranked_plans, ())

    def test_no_combo_slot_when_min_segment_cannot_be_met(self) -> None:
        """A long minimum segment length that no window supports yields NO_COMBO_SLOT."""
        result = self.planner.plan_combo_slots(_req(duration=120, min_segment=300), self.records)
        self.assertEqual(result.status, "NO_COMBO_SLOT")

    def test_effective_free_minutes_cover_work_plus_handoffs(self) -> None:
        """Plan effective usage equals work minutes plus all inter-rig handoff gaps."""
        result = self.planner.plan_combo_slots(_req(duration=120, handoff=25), self.records)
        plan = result.ranked_plans[0]
        self.assertEqual(
            plan.effective_free_minutes,
            plan.total_work_minutes + plan.total_handoff_gap_minutes,
        )
        self.assertEqual(plan.total_work_minutes, 120)

    def test_inverted_window_and_nonpositive_duration_rejected(self) -> None:
        """Invalid half-open windows and durations raise the shared interval reason code."""
        bad_window = SplitBookingRequest(
            "REQ-BAD", "CHEM-LCMS", ("CNAS-PEST-01",), 400, 400, 60, 30, 20
        )
        with self.assertRaises(LabIndexError) as ctx1:
            self.planner.plan_combo_slots(bad_window, self.records)
        self.assertEqual(ctx1.exception.reason_code, "INVERTED_OR_ZERO_INTERVAL")

        bad_duration = SplitBookingRequest(
            "REQ-BAD", "CHEM-LCMS", ("CNAS-PEST-01",), 0, 1440, 0, 30, 20
        )
        with self.assertRaises(LabIndexError) as ctx2:
            self.planner.plan_combo_slots(bad_duration, self.records)
        self.assertEqual(ctx2.exception.reason_code, "INVERTED_OR_ZERO_INTERVAL")

        with self.assertRaises(LabIndexError) as ctx3:
            self.planner.plan_combo_slots(
                SplitBookingRequest("REQ-BAD", "CHEM-LCMS", ("C1",), 0, 1440, 60, 0, 20),
                self.records,
            )
        self.assertEqual(ctx3.exception.reason_code, "SEGMENT_BELOW_MIN_LENGTH")

        with self.assertRaises(LabIndexError) as ctx4:
            self.planner.plan_combo_slots(
                SplitBookingRequest("REQ-BAD", "CHEM-LCMS", ("C1",), 0, 1440, 60, 30, -1),
                self.records,
            )
        self.assertEqual(ctx4.exception.reason_code, "HANDOFF_GAP_INSUFFICIENT")

        with self.assertRaises(LabIndexError) as ctx5:
            self.planner.plan_combo_slots(
                SplitBookingRequest("REQ-BAD", "CHEM-LCMS", (), 0, 1440, 60, 30, 20),
                self.records,
            )
        self.assertEqual(ctx5.exception.reason_code, "SPLIT_EMPTY_CERTS")

    def test_atomic_submission_commits_all_segments_and_reserves_free_pool(self) -> None:
        """Happy path: every segment lands in WAL and each rig loses exactly booked minutes."""
        request = _req(duration=120)
        result = self.planner.plan_combo_slots(request, self.records)
        plan = result.ranked_plans[0]
        free_before = {rid: rec.total_free_minutes for rid, rec in self.records.items()}

        receipt, updated = self.planner.submit_combo_booking(
            request=request,
            plan=plan,
            rig_records=self.records,
            store=self.store,
            expected_active_gen_id="gen-1",
        )
        self.assertEqual(receipt.status, "COMMITTED")
        self.assertEqual(receipt.committed_count, len(plan.segments))
        self.assertEqual(receipt.rolled_back_count, 0)
        self.assertEqual(len(receipt.segment_booking_ids), len(plan.segments))

        rows = self.store.list_bookings()
        self.assertEqual(len(rows), len(plan.segments))
        self.assertTrue(all(r["status"] == "ACTIVE" for r in rows))
        booked_per_rig: dict[str, int] = {}
        for seg in plan.segments:
            booked_per_rig[seg.rig_id] = booked_per_rig.get(seg.rig_id, 0) + seg.minutes
        for rig_id, booked in booked_per_rig.items():
            self.assertEqual(updated[rig_id].total_free_minutes, free_before[rig_id] - booked)

    def test_submission_aborts_without_placeholder_on_ledger_failure(self) -> None:
        """A duplicate booking id inside the batch rolls back every segment, leaving no rows."""
        request = _req(duration=120)
        result = self.planner.plan_combo_slots(request, self.records)
        plan = result.ranked_plans[0]

        # First successful submission occupies the deterministic booking ids.
        receipt1, _ = self.planner.submit_combo_booking(
            request=request,
            plan=plan,
            rig_records=self.records,
            store=self.store,
            expected_active_gen_id="gen-1",
        )
        self.assertEqual(receipt1.status, "COMMITTED")
        rows_after_first = len(self.store.list_bookings())

        # Second submission of the same plan must fail atomically on the PK conflict.
        with self.assertRaises(LabIndexError) as ctx:
            self.planner.submit_combo_booking(
                request=request,
                plan=plan,
                rig_records=self.records,
                store=self.store,
                expected_active_gen_id="gen-1",
            )
        self.assertEqual(ctx.exception.reason_code, "COMBO_SEGMENT_LEDGER_FAILED")
        self.assertEqual(len(self.store.list_bookings()), rows_after_first)

    def test_submission_aborts_when_free_pool_cannot_cover_segment(self) -> None:
        """If a segment is no longer free at commit time, nothing is written to the WAL."""
        request = _req(duration=120)
        result = self.planner.plan_combo_slots(request, self.records)
        plan = result.ranked_plans[0]

        # Simulate a concurrent reservation that consumes part of the first segment.
        first_seg = plan.segments[0]
        rec = self.records[first_seg.rig_id]
        shrunk, _ = self.ingest.subtract_intervals(
            rec.free_intervals,
            [TimeSlotInterval(first_seg.start_min, first_seg.end_min)],
        )
        stale_records = dict(self.records)
        stale_records[first_seg.rig_id] = replace(
            rec,
            free_intervals=tuple(shrunk),
            total_free_minutes=sum(iv.minutes for iv in shrunk),
        )
        with self.assertRaises(LabIndexError) as ctx:
            self.planner.submit_combo_booking(
                request=request,
                plan=plan,
                rig_records=stale_records,
                store=self.store,
                expected_active_gen_id="gen-1",
            )
        self.assertEqual(ctx.exception.reason_code, "COMBO_SEGMENT_LEDGER_FAILED")
        self.assertEqual(self.store.list_bookings(), [])

    def test_stale_generation_blocks_submission(self) -> None:
        """A stale expected generation id blocks the whole combo submission up front."""
        request = _req(duration=120)
        plan = self.planner.plan_combo_slots(request, self.records).ranked_plans[0]
        with self.assertRaises(LabIndexError) as ctx:
            self.planner.submit_combo_booking(
                request=request,
                plan=plan,
                rig_records=self.records,
                store=self.store,
                expected_active_gen_id="gen-stale",
            )
        self.assertEqual(ctx.exception.reason_code, "STALE_GENERATION_CONFLICT")
        self.assertEqual(self.store.list_bookings(), [])

    def test_handoff_gap_zero_allows_adjacent_relay_at_boundary(self) -> None:
        """With zero handoff gap, a cross-rig segment may begin exactly at prev_end."""
        request = _req(duration=120, handoff=0)
        result = self.planner.plan_combo_slots(request, self.records)
        self.assertEqual(result.status, "PLANNED")
        for plan in result.ranked_plans:
            for prev, seg in zip(plan.segments, plan.segments[1:]):
                if prev.rig_id != seg.rig_id:
                    self.assertGreaterEqual(seg.start_min, prev.end_min)

    def test_same_rig_split_bridges_window_gap_without_swallowing_idle_minutes(self) -> None:
        """Same-rig segments spanning a free-window gap leave the gap out of work minutes."""
        request = _req(duration=120, min_segment=30, handoff=20)
        result = self.planner.plan_combo_slots(request, self.records)
        same_rig = next(p for p in result.ranked_plans if p.same_rig and len(p.segments) >= 2)
        # The 10-minute idle gap between RIG-A's two windows is not work and not a handoff.
        self.assertEqual(same_rig.total_work_minutes, 120)
        self.assertEqual(same_rig.total_handoff_gap_minutes, 0)
        for prev, seg in zip(same_rig.segments, same_rig.segments[1:]):
            self.assertEqual(prev.rig_id, seg.rig_id)
            self.assertEqual(seg.handoff_gap_before, 0)
            self.assertGreaterEqual(seg.start_min, prev.end_min)

    def test_submission_rejects_plan_with_out_of_window_or_overlapping_segment(self) -> None:
        """Tampered plans escaping the window or reversing time are rejected pre-ledger."""
        from dataclasses import replace as dc_replace

        request = _req(duration=120)
        plan = self.planner.plan_combo_slots(request, self.records).ranked_plans[0]
        bad_seg = dc_replace(plan.segments[0], start_min=request.window_end - 10, end_min=request.window_end + 50)
        tampered = dc_replace(plan, segments=(bad_seg,) + plan.segments[1:])
        with self.assertRaises(LabIndexError) as ctx:
            self.planner.submit_combo_booking(
                request=request,
                plan=tampered,
                rig_records=self.records,
                store=self.store,
                expected_active_gen_id="gen-1",
            )
        self.assertEqual(ctx.exception.reason_code, "SEGMENT_OUTSIDE_WINDOW")
        self.assertEqual(self.store.list_bookings(), [])

    def test_plan_digest_is_stable_for_identical_geometry(self) -> None:
        """Two plans with identical segment geometry produce the same canonical digest."""
        result = self.planner.plan_combo_slots(_req(duration=120), self.records)
        plan_a: ComboPlan = result.ranked_plans[0]
        plan_b = ComboPlan(**{**plan_a.__dict__, "plan_id": "PLAN-OTHER"})
        self.assertEqual(self.planner.plan_digest(plan_a), self.planner.plan_digest(plan_b))


if __name__ == "__main__":
    unittest.main()
