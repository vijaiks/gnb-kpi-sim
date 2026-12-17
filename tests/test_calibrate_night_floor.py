import numpy as np

from sim.tools.calibrate_night_floor import silent_runs


def test_silent_runs_starts_and_lengths() -> None:
    z = np.array([1, 1, 0, 0, 1, 0, 1, 1, 1], dtype=bool)
    start, length = silent_runs(z)
    assert start.tolist() == [0, 4, 6]
    assert length.tolist() == [2, 1, 3]


def test_silent_runs_none() -> None:
    start, length = silent_runs(np.zeros(5, dtype=bool))
    assert start.size == 0 and length.size == 0
