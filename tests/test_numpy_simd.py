"""The numpy AVX-512 guard in sim/__init__.py (ASSUMPTIONS T5a)."""

from __future__ import annotations

import pytest

import sim


def test_passes_when_no_avx512_target_is_active(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sim, "numpy_simd_active", lambda: [])
    sim.require_reproducible_numpy()


def test_error_names_both_fixes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sim, "numpy_simd_active", lambda: ["X86_V4"])
    with pytest.raises(RuntimeError) as err:
        sim.require_reproducible_numpy()
    msg = str(err.value)
    assert "X86_V4" in msg
    assert "set NPY_DISABLE_CPU_FEATURES before starting Python" in msg
    assert "NPY_DISABLE_CPU_FEATURES='X86_V4 AVX512_ICL AVX512_SPR'" in msg
    assert "import sim before numpy" in msg


def test_this_process_is_reproducible() -> None:
    assert sim.numpy_simd_active() == []
