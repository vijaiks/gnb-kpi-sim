"""Fault labels for ran.event.v1 (schemas/event-record.schema.json).

One start label and one end label per fault, keyed by fault_id. The label carries exactly the
values the engine applied (same Fault object): type, target DNs, planned start / end, params.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Literal

from sim.faults.model import Fault, target_dns
from sim.topology.build import Topology


def _iso(t: datetime) -> str:
    return t.isoformat()  # aware UTC -> 'YYYY-MM-DDTHH:MM:SS+00:00', as in PM records


def fault_label(
    fault: Fault,
    phase: Literal["start", "end"],
    *,
    run_id: str,
    topo: Topology,
    run_start_utc: datetime,
    published_at: datetime,
    stop_min: int | None = None,
) -> dict[str, Any]:
    """stop_min: the run stopped at this run minute, before the fault's planned end (end label
    only): the label is truncated and its end is the real stop time."""
    if stop_min is not None and not (phase == "end" and fault.start_min < stop_min < fault.end_min):
        raise ValueError(f"{fault.fault_id}: stop minute {stop_min} is not inside the fault")
    end_min = fault.end_min if stop_min is None else stop_min
    return {
        "run_id": run_id,
        "fault_id": fault.fault_id,
        "phase": phase,
        "type": fault.type,
        "source": fault.source,
        "scenario": None,
        "gnb_id": fault.gnb_id,
        "target_dns": list(target_dns(fault, topo)),
        "start": _iso(run_start_utc + timedelta(minutes=fault.start_min)),
        "end": _iso(run_start_utc + timedelta(minutes=end_min)),
        "params": dict(fault.params),
        "published_at": _iso(published_at),
        "truncated": stop_min is not None,
    }
