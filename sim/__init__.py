"""gNB KPI simulator package.

Reproducibility across CPUs (README "Reproducibility", ASSUMPTIONS T5a): numpy chooses SIMD
implementations of exp, log, log1p and log10 per CPU when it is imported. Its AVX-512 versions
(dispatch targets X86_V4, AVX512_ICL, AVX512_SPR) are not bit-identical to the ones used on AVX2
x86_64 and on ARM64, so the same seed gave other output on AVX-512 machines. Importing this
package before numpy turns those targets off (NPY_DISABLE_CPU_FEATURES, x86_64 only); everything
that generates data calls ``require_reproducible_numpy()`` and stops if numpy was imported first.
"""

from __future__ import annotations

import os
import platform
import sys

__version__ = "0.0.1"

NUMPY_DISABLED_SIMD = ("X86_V4", "AVX512_ICL", "AVX512_SPR")
_X86 = platform.machine().lower() in {"x86_64", "amd64"}

if _X86 and "numpy" not in sys.modules:
    _env = os.environ.get("NPY_DISABLE_CPU_FEATURES", "").replace(",", " ").split()
    os.environ["NPY_DISABLE_CPU_FEATURES"] = " ".join(dict.fromkeys([*_env, *NUMPY_DISABLED_SIMD]))


def numpy_simd_active() -> list[str]:
    """The AVX-512 dispatch targets numpy uses in this process (empty when reproducible)."""
    from numpy._core._multiarray_umath import __cpu_features__  # type: ignore[attr-defined]

    return [f for f in NUMPY_DISABLED_SIMD if __cpu_features__.get(f)]


def require_reproducible_numpy() -> None:
    """Stop when numpy uses AVX-512 code paths (numpy was imported before the sim package)."""
    active = numpy_simd_active()
    if active:
        raise RuntimeError(
            f"numpy uses AVX-512 code paths here ({' '.join(active)}), so output would differ "
            "from other machines for the same seed, because numpy was imported before the sim "
            "package. Fix: set NPY_DISABLE_CPU_FEATURES before starting Python, e.g. "
            f"NPY_DISABLE_CPU_FEATURES='{' '.join(NUMPY_DISABLED_SIMD)}' python ..., "
            "or import sim before numpy (or anything that imports numpy)."
        )
