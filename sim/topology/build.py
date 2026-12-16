"""Expand the scenario's gNBs and cell groups into cells, managed objects and neighbour lists.

Order is deterministic: gNBs in config order, then cell groups in config order, then cells.
Each cell's `index` is 1-based and contiguous across the groups of its gNB; it is used in
both the cell ID (cell_naming.cell_id_format) and the DNs (pm.dn_format), so
gnb1001-c017 <-> ManagedElement=gnb1001,GNBDUFunction=1,NRCellDU=17.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sim.config.models import Scenario


@dataclass(frozen=True)
class ManagedObject:
    meas_obj_class: str
    ldn: str
    gnb_id: int
    cell_id: str | None = None


@dataclass(frozen=True)
class Cell:
    pos: int  # position in Topology.cells (vectorisation only; never used for identity or RNG)
    cell_id: str
    gnb_id: int
    index: int  # 1-based within the gNB
    group_id: str
    group_pos: int  # 0-based position within its cell group
    persona: str
    carrier: str
    load_scale: float
    du_ldn: str
    cu_ldn: str
    neighbours: tuple[str, ...] = field(default=())  # cell IDs, in a fixed order


@dataclass(frozen=True)
class Topology:
    cells: tuple[Cell, ...]
    gnb_objects: tuple[ManagedObject, ...]  # GNBCUUPFunction + PEE per gNB (records since Phase 3)

    @property
    def cell_objects(self) -> tuple[ManagedObject, ...]:
        objs: list[ManagedObject] = []
        for c in self.cells:
            objs.append(ManagedObject("NRCellDU", c.du_ldn, c.gnb_id, c.cell_id))
            objs.append(ManagedObject("NRCellCU", c.cu_ldn, c.gnb_id, c.cell_id))
        return tuple(objs)

    @property
    def objects(self) -> tuple[ManagedObject, ...]:
        return self.cell_objects + self.gnb_objects

    def by_id(self) -> dict[str, Cell]:
        return {c.cell_id: c for c in self.cells}

    def neighbour_positions(self, cell: Cell) -> list[int]:
        index = self.by_id()
        return [index[n].pos for n in cell.neighbours]


def ring_neighbours(group_pos: int, size: int, max_n: int) -> list[int]:
    """Same-group neighbours on a ring: offsets +1, -1, +2, -2, ... up to max_n distinct cells."""
    out: list[int] = []
    step = 1
    limit = min(max_n, size - 1)
    while len(out) < limit:
        for off in (step, -step):
            j = (group_pos + off) % size
            if j != group_pos and j not in out and len(out) < limit:
                out.append(j)
        step += 1
    return out


def cross_group_neighbours(group_pos: int, size: int, other_size: int, max_n: int) -> list[int]:
    """Neighbours in another group: proportional index mapping, then the following cells."""
    base = group_pos * other_size // size
    out: list[int] = []
    for k in range(min(max_n, other_size)):
        out.append((base + k) % other_size)
    return out


def build_topology(scn: Scenario) -> Topology:
    dn = scn.pm.dn_format
    fmt_cell = scn.cell_naming.cell_id_format
    nb = scn.neighbours

    # 1) cells, with their (gnb, group, position-in-group) coordinates
    raw: list[dict] = []
    groups: dict[str, list[int]] = {}  # group_id -> raw indices (in order)
    gnb_groups: dict[int, list[str]] = {}
    for gnb in scn.gnbs:
        index = 0
        gnb_groups[gnb.gnb_id] = []
        for cg in gnb.cell_groups:
            gnb_groups[gnb.gnb_id].append(cg.group_id)
            groups[cg.group_id] = []
            for gpos in range(cg.count):
                index += 1
                groups[cg.group_id].append(len(raw))
                raw.append(
                    dict(
                        pos=len(raw),
                        cell_id=fmt_cell.format(gnb_id=gnb.gnb_id, index=index),
                        gnb_id=gnb.gnb_id,
                        index=index,
                        group_id=cg.group_id,
                        group_pos=gpos,
                        persona=cg.persona,
                        carrier=cg.carrier,
                        load_scale=cg.load_scale,
                        du_ldn=dn.NRCellDU.format(gnb_id=gnb.gnb_id, index=index),
                        cu_ldn=dn.NRCellCU.format(gnb_id=gnb.gnb_id, index=index),
                    )
                )

    # 2) neighbours: ring within the group, then proportional links into the next group of the
    #    same gNB (cyclic over the gNB's groups). No cross-gNB links (rejected by config).
    for r in raw:
        members = groups[r["group_id"]]
        size = len(members)
        ring = ring_neighbours(r["group_pos"], size, nb.same_group_max)
        nbrs = [raw[members[j]]["cell_id"] for j in ring]
        g_list = gnb_groups[r["gnb_id"]]
        if len(g_list) > 1 and nb.cross_group_max > 0:
            nxt = g_list[(g_list.index(r["group_id"]) + 1) % len(g_list)]
            other = groups[nxt]
            for j in cross_group_neighbours(r["group_pos"], size, len(other), nb.cross_group_max):
                nbrs.append(raw[other[j]]["cell_id"])
        r["neighbours"] = tuple(nbrs)

    cells = tuple(Cell(**r) for r in raw)

    gnb_objs: list[ManagedObject] = []
    for gnb in scn.gnbs:
        cuup_ldn = dn.GNBCUUPFunction.format(gnb_id=gnb.gnb_id)
        gnb_objs.append(ManagedObject("GNBCUUPFunction", cuup_ldn, gnb.gnb_id))
        gnb_objs.append(ManagedObject("PEE", dn.PEE.format(gnb_id=gnb.gnb_id), gnb.gnb_id))
    return Topology(cells=cells, gnb_objects=tuple(gnb_objs))
