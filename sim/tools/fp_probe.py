"""Floating-point probe: does this machine compute numpy's transcendental functions bit for bit
like the machine that made the golden?

    python -m sim.tools.fp_probe

Prints the CPU, the SIMD features numpy dispatches to, and a SHA-256 (first 16 hex digits) of
each ufunc the simulator uses over fixed inputs in the simulator's ranges. Two machines that print
the same hashes compute these functions identically; a differing hash names the function that
breaks reproducibility there (numpy picks per-CPU SIMD implementations of exp/log at run time,
and those are not correctly rounded; sim/__init__.py turns the AVX-512 ones off). Exits 1 when a
hash differs from the reference machines. Used by the CI golden job.
"""

from __future__ import annotations

import hashlib
import os
import platform
import sys

import numpy as np

from sim import NUMPY_DISABLED_SIMD, numpy_simd_active

# Hashes on the reference machines (ARM64, AVX2 x86_64; AVX-512 x86_64 with the targets off).
EXPECTED = {
    "exp": "37b9fbd52d5a0ff3",
    "log1p": "e0c80ef7917c1201",
    "log10": "ca8d6f91d4c6b5a9",
    "sqrt": "ec4816de77b92e06",
}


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


def main() -> int:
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
    print(f"NPY_DISABLE_CPU_FEATURES={os.environ.get('NPY_DISABLE_CPU_FEATURES', '')!r}")
    print(
        f"AVX-512 targets active: {' '.join(numpy_simd_active()) or 'none'}"
        f" (turned off by sim: {' '.join(NUMPY_DISABLED_SIMD)})"
    )
    bad = 0
    for name, x in inputs().items():
        d = digest(getattr(np, name)(x))
        ok = d == EXPECTED[name]
        bad += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {name:6s} {d}  (expected {EXPECTED[name]})")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
