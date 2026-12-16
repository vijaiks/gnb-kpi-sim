"""A fault as the engine applies it and the labels describe it (one object for both)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from sim.topology.build import Topology

CELL_FAULT_TYPES = (
    "cell_outage",
    "sleeping_cell",
    "interference_spike",
    "gradual_degradation",
)
GNB_FAULT_TYPES = ("transport_bottleneck",)


@dataclass(frozen=True)
class Fault:
    """Times are run minutes: minute m is the ROP starting at run start + m minutes.

    [start_min, end_min) is the planned span; a scheduled fault may start before the run.
    cells: every cell the fault acts on (for transport_bottleneck all cells of the gNB), in
    topology order.
    """

    fault_id: str
    type: str
    gnb_id: int
    cells: tuple[str, ...]
    start_min: int
    end_min: int
    params: tuple[tuple[str, float], ...]
    source: Literal["scheduled", "random"]

    def param(self, name: str) -> float:
        return dict(self.params)[name]

    def overlaps(self, other: Fault) -> bool:
        """Same cell at the same time (the one-fault-per-target rule)."""
        return (
            self.start_min < other.end_min
            and other.start_min < self.end_min
            and not set(self.cells).isdisjoint(other.cells)
        )

    def active(self, minute: int) -> bool:
        return self.start_min <= minute < self.end_min


def cuup_dn(topo: Topology, gnb_id: int) -> str:
    return next(
        o.ldn
        for o in topo.gnb_objects
        if o.gnb_id == gnb_id and o.meas_obj_class == "GNBCUUPFunction"
    )


def target_dns(fault: Fault, topo: Topology) -> tuple[str, ...]:
    """Direct targets only: the DNs of every record that lists the fault in active_faults.

    Cell fault: the cell's DU and CU records. transport_bottleneck: the gNB's CU-UP record, then
    the DU and CU records of all its cells. PEE records never list faults, and CU-UP records list
    only transport faults; consumers relate cell faults to gNB records through gnb_id.
    """
    by_id = topo.by_id()
    dns: list[str] = []
    if fault.type in GNB_FAULT_TYPES:
        dns.append(cuup_dn(topo, fault.gnb_id))
    for cell_id in fault.cells:
        c = by_id[cell_id]
        dns += [c.du_ldn, c.cu_ldn]
    return tuple(dns)
