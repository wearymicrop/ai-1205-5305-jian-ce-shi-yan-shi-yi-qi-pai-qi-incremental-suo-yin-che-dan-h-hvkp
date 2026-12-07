"""Serial segment enumeration for same-rig split and cross-rig relay combo plans.

All time arithmetic follows the half-open ``[start, end)`` minute algebra shared
with :mod:`lab_rig_index.rig_calendar_ingest`: boundary minutes are never double
counted, and a handoff gap of ``g`` minutes between two segments means the next
segment may start at ``prev_end + g``.
"""

from __future__ import annotations

from lab_rig_index.rig_calendar_ingest.contracts import RigCalendarRecord, TimeSlotInterval
from lab_rig_index.split_booking_planner.contracts import SegmentSlot


def _clip_free_intervals(
    record: RigCalendarRecord,
    window_start: int,
    window_end: int,
) -> list[TimeSlotInterval]:
    """Return a rig's free intervals clipped to the request half-open window."""
    clipped: list[TimeSlotInterval] = []
    for iv in record.free_intervals:
        start = max(iv.start, window_start)
        end = min(iv.end, window_end)
        if end > start:
            clipped.append(TimeSlotInterval(start, end))
    return clipped


def enumerate_segment_chains(
    rig_records: dict[str, RigCalendarRecord],
    eligible_rig_ids: tuple[str, ...],
    window_start: int,
    window_end: int,
    remaining_minutes: int,
    min_segment_minutes: int,
    handoff_gap_minutes: int,
    max_plans: int,
) -> list[list[SegmentSlot]]:
    """Enumerate feasible serial segment chains covering ``remaining_minutes`` of work.

    Eligibility, tombstone exclusion, and cert completeness are enforced by the
    caller; this function only performs the half-open interval search over the
    already-filtered ``eligible_rig_ids``.

    Rules applied per chain:
      * every segment length is >= ``min_segment_minutes`` (the final segment too);
      * a segment on a different rig than the previous one may only start at
        ``prev_end + handoff_gap_minutes`` or later; a same-rig continuation needs
        no extra gap beyond the half-open adjacency rule;
      * segment work minutes sum exactly to ``remaining_minutes``;
      * every segment lies inside ``[window_start, window_end)``.
    """
    rig_windows: dict[str, list[TimeSlotInterval]] = {}
    for rig_id in eligible_rig_ids:
        rec = rig_records.get(rig_id)
        if rec is None:
            continue
        rig_windows[rig_id] = _clip_free_intervals(rec, window_start, window_end)

    chains: list[list[SegmentSlot]] = []
    dead_states: set[tuple[int, int, str | None]] = set()

    def _next_start(prev: SegmentSlot | None, rig_id: str) -> int:
        if prev is None:
            return window_start
        if prev.rig_id == rig_id:
            return prev.end_min
        return prev.end_min + handoff_gap_minutes

    def _search(cursor: int, remaining: int, path: list[SegmentSlot], prev_rig: str | None) -> bool:
        """Return True if at least one complete chain was emitted from this state."""
        if remaining == 0:
            chains.append(list(path))
            return True
        state = (cursor, remaining, prev_rig)
        if state in dead_states or remaining < min_segment_minutes:
            # The tail can never form a valid minimum-length segment.
            return False

        found = False
        for rig_id in eligible_rig_ids:
            if len(chains) >= max_plans:
                break
            earliest = cursor if prev_rig is None else _next_start(path[-1], rig_id)
            for iv in rig_windows.get(rig_id, ()):
                if iv.end <= earliest:
                    continue
                if iv.start >= window_end:
                    break
                # Same-rig continuation starts exactly at prev_end (no handoff) and
                # may land in a later non-adjacent window; the unbooked gap between
                # two windows is simply idle instrument time, never counted as work.
                # Cross-rig handoff starts at/after prev_end + handoff_gap_minutes.
                seg_start = max(iv.start, earliest)
                window_cap = min(iv.end, window_end) - seg_start
                if window_cap < min_segment_minutes:
                    continue
                if remaining > window_cap:
                    # The work does not fit in this window: fill it to its boundary
                    # so the DFS continues with another serial segment. A shorter
                    # interior cut could never leave a minimum-length remainder here.
                    take = window_cap
                else:
                    take = remaining
                if take < min_segment_minutes:
                    continue
                gap_before = 0 if not path or path[-1].rig_id == rig_id else handoff_gap_minutes
                slot = SegmentSlot(
                    segment_index=len(path),
                    rig_id=rig_id,
                    start_min=seg_start,
                    end_min=seg_start + take,
                    minutes=take,
                    handoff_gap_before=gap_before,
                    booking_id="",
                )
                path.append(slot)
                if _search(slot.end_min, remaining - take, path, rig_id):
                    found = True
                path.pop()

        if not found:
            dead_states.add(state)
        return found

    _search(window_start, remaining_minutes, [], None)
    return chains


def assign_booking_ids(
    request_id: str,
    plan_id: str,
    segments: tuple[SegmentSlot, ...],
) -> tuple[SegmentSlot, ...]:
    """Assign deterministic per-segment booking identifiers to a chain."""
    named: list[SegmentSlot] = []
    for seg in segments:
        named.append(
            SegmentSlot(
                segment_index=seg.segment_index,
                rig_id=seg.rig_id,
                start_min=seg.start_min,
                end_min=seg.end_min,
                minutes=seg.minutes,
                handoff_gap_before=seg.handoff_gap_before,
                booking_id=f"{request_id}:{plan_id}:SEG-{seg.segment_index + 1:02d}",
            )
        )
    return tuple(named)
