"""Floating-point probe: does this machine compute numpy's transcendental functions bit for bit
like the machine that made the golden?

    python -m sim.tools.fp_probe

Prints the CPU, the SIMD features numpy dispatches to, and a SHA-256 (first 16 hex digits) of
each ufunc the simulator uses over fixed inputs in the simulator's ranges. Two machines that print
the same hashes compute these functions identically; a differing hash names the function that
breaks reproducibility there (numpy picks per-CPU SIMD implementations of exp/log at run time,
and those are not correctly rounded). Used by the CI golden job.
"""

from __future__ import annotations

import hashlib
import platform

import numpy as np


def inputs() -> dict[str, np.ndarray]:
    rng = np.random.default_rng(12345)
    n = 1_000_000
    return {
        "exp": np.concatenate([rng.normal(0.0, 1.0, n), -rng.uniform(0.0, 40.0, n)]),
        "log1p": -rng.random(n),  # -u, u in [0, 1): session lifetimes
        "log10": rng.uniform(1e-6, 1e4, n),
        "sqrt": rng.uniform(0.0, 1e4, n),
    }


def digest(a: np.ndarray) -> str:
    return hashlib.sha256(np.ascontiguousarray(a).tobytes()).hexdigest()[:16]


def main() -> None:
    cpu = platform.processor() or platform.machine()
    try:
        with open("/proc/cpuinfo") as f:
            names = [ln.split(":", 1)[1].strip() for ln in f if ln.startswith("model name")]
        cpu = names[0] if names else cpu
    except OSError:
        pass
    from numpy._core._multiarray_umath import __cpu_features__ as feats  # type: ignore

    on = [k for k, v in feats.items() if v]
    print(f"machine {platform.machine()}  cpu {cpu}  numpy {np.__version__}")
    print(f"numpy SIMD features: {' '.join(on)}")
    for name, x in inputs().items():
        print(f"{name:6s} {digest(getattr(np, name)(x))}")


if __name__ == "__main__":
    main()
