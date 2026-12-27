"""Decide control requests (cell_sleep / cell_wake) and build their control_result records.

A request is decided at the ROP it is applied to (the effective ROP: the first ROP not yet
published when the run sees it). Checks, in this order (ASSUMPTIONS.md A2):
  duplicate action_id        ignored, no result (ClickHouse keeps the first result anyway)
  unknown_cell               target_dn is not an NRCellDU of the run, or cell_id / gnb_id differ
  too_late                   data_time is more than max_age_rops ROPs before the effective ROP
  already_asleep / not_asleep  cell_sleep on a sleeping cell / cell_wake on an awake one
  rate_limited               the cell's state changed less than min_dwell_rops ROPs ago; never for
                             an overload wake (a cell_wake whose reason is one of
                             overload_wake_reasons, e.g. neighbour_load_high)
  in_fault                   cell_sleep while an alarmed fault (alarmed_fault_types: by default
                             cell_outage and transport_bottleneck) targets the cell in the
                             effective ROP
Otherwise the request is applied from the effective ROP on.

in_fault is the one reason that depends on the faults. It only reflects faults that raise an
alarm, which the operator (and an rApp) would see anyway. A fault without an alarm
(sleeping_cell, interference_spike, gradual_degradation) never changes a decision, so no
control_result reveals it.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sim.actions.state import SleepState
from sim.config.models import ActionsConfig
from sim.topology.build import Topology

ACTION_TYPES = ("cell_sleep", "cell_wake")


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def iso_z(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_ms() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


@dataclass(frozen=True)
class Decision:
    request: dict[str, Any]
    minute: int  # the effective ROP (run minute) it was decided at
    status: str  # applied | rejected
    reject_reason: str | None
    cell_pos: int | None

    @property
    def applied(self) -> bool:
        return self.status == "applied"


class ActionHandler:
    def __init__(self, cfg: ActionsConfig, topo: Topology, start_utc: datetime, gran_s: int):
        self._cfg = cfg
        self._alarmed = frozenset(cfg.alarmed_fault_types)
        self._cells = {c.du_ldn: c for c in topo.cells}
        self._start = start_utc
        self._gran = gran_s
        self.state = SleepState(len(topo.cells))
        self._seen: set[str] = set()

    def minute_of(self, t: datetime) -> int:
        return int((t - self._start).total_seconds() // self._gran)

    def rop_time(self, minute: int) -> datetime:
        return self._start + timedelta(seconds=minute * self._gran)

    def decide(
        self, req: dict[str, Any], minute: int, faults_at: Callable[[int], Collection[str]]
    ) -> Decision | None:
        """faults_at(pos): the types of the faults that target the cell at position pos in ROP
        `minute`. None: a duplicate action_id (no result)."""
        if req.get("record_type") != "control" or req.get("action_type") not in ACTION_TYPES:
            raise ValueError(f"not a control request: {req.get('record_type')!r}")
        action_id = req["action_id"]
        if action_id in self._seen:
            return None
        self._seen.add(action_id)
        cell = self._cells.get(req["target_dn"])
        if cell is None or cell.cell_id != req["cell_id"] or cell.gnb_id != req["gnb_id"]:
            return Decision(req, minute, "rejected", "unknown_cell", None)
        pos = cell.pos
        reason = self._reject_reason(req, minute, pos, faults_at)
        if reason is not None:
            return Decision(req, minute, "rejected", reason, pos)
        if req["action_type"] == "cell_sleep":
            self.state.sleep(pos, minute, action_id)
        else:
            self.state.wake(pos, minute)
        return Decision(req, minute, "applied", None, pos)

    def _reject_reason(
        self,
        req: dict[str, Any],
        minute: int,
        pos: int,
        faults_at: Callable[[int], Collection[str]],
    ) -> str | None:
        if minute - self.minute_of(parse_time(req["data_time"])) > self._cfg.max_age_rops:
            return "too_late"
        sleep = req["action_type"] == "cell_sleep"
        asleep = self.state.asleep(pos)
        if sleep and asleep:
            return "already_asleep"
        if not sleep and not asleep:
            return "not_asleep"
        last = self.state.last_change(pos)
        overload_wake = not sleep and req.get("reason") in self._cfg.overload_wake_reasons
        if not overload_wake and last is not None and minute - last < self._cfg.min_dwell_rops:
            return "rate_limited"
        if sleep and self._alarmed.intersection(faults_at(pos)):
            return "in_fault"
        return None

    def result(self, d: Decision, published_at: str | None = None) -> dict[str, Any]:
        """The control_result record (schemas/rapp-action.schema.json) of a decision."""
        r = d.request
        out = {
            "record_type": "control_result",
            "action_id": r["action_id"],
            "action_type": r["action_type"],
            "run_id": r["run_id"],
            "rapp_id": r["rapp_id"],
            "rapp_version": r["rapp_version"],
            "producer": "sim",
            "target_dn": r["target_dn"],
            "cell_id": r["cell_id"],
            "gnb_id": r["gnb_id"],
            "episode_id": r["episode_id"],
            "data_time": r["data_time"],
            "published_at": published_at or now_ms(),
            "status": d.status,
            "effective_rop": iso_z(self.rop_time(d.minute)) if d.applied else None,
            "reject_reason": d.reject_reason,
        }
        if r.get("reason") is not None:  # the request's reason, repeated
            out["reason"] = r["reason"]
        return out
