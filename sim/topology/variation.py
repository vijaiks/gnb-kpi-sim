"""Fixed per-cell heterogeneity, drawn once per cell from the run seed (ASSUMPTIONS.md L6, R11).

Cells in the same group share a persona and a group load_scale, but real cells differ: some sit
in hot spots, some have worse coverage. Each cell gets two constants for the whole run:

- load multiplier: lognormal with mean 1, exp(sigma*Z - sigma^2/2); applied on top of load_scale
- SINR offset (dB): normal, mean 0, sd ``sinr_offset_sd_db``; added to the persona SINR mean

Both come from the cell's own CELL_STATIC stream (keyed by gnb_id and index), drawn in a fixed
order (load first, then SINR), so they depend only on the seed and the cell's identity.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from sim.config.models import CellVariationConfig, Scenario
from sim.rng import Purpose, cell_stream
from sim.topology.build import Cell, Topology


@dataclass(frozen=True)
class CellVariation:
    load_mult: float
    sinr_offset_db: float


def draw_variation(seed: int, cell: Cell, cfg: CellVariationConfig) -> CellVariation:
    rng = cell_stream(seed, cell.gnb_id, cell.index, Purpose.CELL_STATIC)
    z_load, z_sinr = rng.standard_normal(2)
    sigma = cfg.load_sigma
    return CellVariation(
        load_mult=math.exp(sigma * z_load - sigma * sigma / 2.0),
        sinr_offset_db=float(cfg.sinr_offset_sd_db * z_sinr),
    )


def cell_variations(scn: Scenario, topo: Topology) -> list[CellVariation]:
    """One CellVariation per cell, in Topology.cells order."""
    cfg = scn.engine.cell_variation
    return [draw_variation(scn.run.seed, c, cfg) for c in topo.cells]


def relation_fail_base(scn: Scenario, topo: Topology) -> list[np.ndarray] | None:
    """Base handover failure probability per neighbour relation (ASSUMPTIONS.md C32), one array
    per cell in neighbour order; None when engine.relation_variation is off (every relation
    then uses model.ho_fail_base, as before v0.3.0).

    Drawn once per source cell from its RELATIONS stream, in a fixed order: a standard normal
    per relation, then a uniform per relation (problem or not), then a uniform per relation
    (the problem relation's failure rate). Every draw is made whether used or not, so the
    rates depend only on the seed, the source cell's identity and its neighbour list.
    """
    cfg = scn.engine.relation_variation
    if not cfg.enabled:
        return None
    base, sigma = scn.engine.model.ho_fail_base, cfg.fail_sigma
    out = []
    for c in topo.cells:
        k = len(c.neighbours)
        rng = cell_stream(scn.run.seed, c.gnb_id, c.index, Purpose.RELATIONS)
        z, u_problem, u_rate = rng.standard_normal(k), rng.random(k), rng.random(k)
        normal = base * np.exp(sigma * z - sigma * sigma / 2.0)
        problem = cfg.problem_fail_min + u_rate * (cfg.problem_fail_max - cfg.problem_fail_min)
        out.append(np.where(u_problem < cfg.problem_share, problem, normal))
    return out
