"""Topology records for ran.topology.v1 (schemas/topology-record.schema.json).

One record per managed object (NRCellDU, NRCellCU, GNBCUUPFunction, PEE), keyed by DN and
published at run start. Neighbours are given as cell IDs and as DNs of the same class.
"""

from __future__ import annotations

from typing import Any

from sim.config.models import Scenario
from sim.topology.build import Topology


def topology_records(
    scn: Scenario, topo: Topology, run_id: str, config_hash: str, published_at: str
) -> list[dict[str, Any]]:
    index = topo.by_id()
    common = {
        "run_id": run_id,
        "config_hash": config_hash,
        "scenario_id": scn.scenario_id,
        "timezone": scn.run.timezone,
        "published_at": published_at,
    }
    out: list[dict[str, Any]] = []
    for c in topo.cells:
        nbr_ids = list(c.neighbours)
        for cls, dn, nbr_dns in (
            ("NRCellDU", c.du_ldn, [index[n].du_ldn for n in nbr_ids]),
            ("NRCellCU", c.cu_ldn, [index[n].cu_ldn for n in nbr_ids]),
        ):
            out.append(
                {
                    "dn": dn,
                    "meas_obj_class": cls,
                    "gnb_id": c.gnb_id,
                    "cell_id": c.cell_id,
                    "cell_group": c.group_id,
                    "persona": c.persona,
                    "carrier": c.carrier,
                    "neighbour_cell_ids": nbr_ids,
                    "neighbour_dns": nbr_dns,
                    **common,
                }
            )
    for o in topo.gnb_objects:
        out.append(
            {
                "dn": o.ldn,
                "meas_obj_class": o.meas_obj_class,
                "gnb_id": o.gnb_id,
                "cell_id": None,
                "cell_group": None,
                "persona": None,
                "carrier": None,
                "neighbour_cell_ids": [],
                "neighbour_dns": [],
                **common,
            }
        )
    return out
