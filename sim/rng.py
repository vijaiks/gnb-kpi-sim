"""Per-cell random streams.

Each cell gets independent streams derived from numpy SeedSequence(run.seed) via a spawn key.
The key is the cell's identity (gnb_id, index) plus a purpose, not its position in a list, so
adding, removing or reordering other cells never changes a cell's random numbers. This is the
same mechanism SeedSequence.spawn() uses (children differ only by spawn_key), keyed explicitly.
"""

from __future__ import annotations

from enum import IntEnum

import numpy as np


class Purpose(IntEnum):
    TRAFFIC = 0
    ENGINE = 1
    CELL_STATIC = 2  # fixed per-cell offsets (sim/topology/variation.py)
    RRC_RATIO = 3  # noise on RRC-connected per active UE (sim/traffic/generate.py)
    FAULTS = 4  # random fault draws, one stream per target and run day (sim/faults/schedule.py)
    ENGINE_P3 = 5  # Phase 3 counters (UL TBs, MCS, PRB samples), separate from ENGINE draws
    CU = 6  # NRCellCU Phase 3 counters (UE context, DRB, re-establishment)
    MOBILITY = 7  # handovers: attempts and outcomes of the source cell, then CFRA at the target
    ACTIVE_UES = 8  # active-UE session counts (initial, arrivals per minute), per cell and day
    ACTIVE_UES_UL = 9  # UL-active share of the per-second samples
    ACTIVE_UES_TIMES = 10  # arrival offsets and lifetimes of those sessions
    RELATIONS = 11  # fixed per-relation handover failure rates of the source cell (C32)


def cell_stream(seed: int, gnb_id: int, index: int, purpose: Purpose) -> np.random.Generator:
    ss = np.random.SeedSequence(entropy=seed, spawn_key=(gnb_id, index, int(purpose)))
    return np.random.Generator(np.random.PCG64(ss))


def day_stream(
    seed: int, gnb_id: int, index: int, purpose: Purpose, day: int
) -> np.random.Generator:
    """Stream for one target and one run day: draws for day d never depend on other days, so a
    run generated day by day (realtime) equals one generated in a single pass (backfill).
    gNB-level targets use index 0 (cell indices are 1-based)."""
    ss = np.random.SeedSequence(entropy=seed, spawn_key=(gnb_id, index, int(purpose), day))
    return np.random.Generator(np.random.PCG64(ss))
