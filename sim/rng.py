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


def cell_stream(seed: int, gnb_id: int, index: int, purpose: Purpose) -> np.random.Generator:
    ss = np.random.SeedSequence(entropy=seed, spawn_key=(gnb_id, index, int(purpose)))
    return np.random.Generator(np.random.PCG64(ss))
