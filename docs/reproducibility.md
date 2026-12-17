# Reproducibility

## What is guaranteed

A run is reproducible from **the same seed, the same config and the same `uv.lock`**. The
random draws come from numpy, and numpy releases can change how a distribution is sampled, so
the same seed gives other values on another numpy version. `pyproject.toml` therefore keeps
numpy below 2.5 (`numpy>=2.4.6,<2.5`), and `uv.lock` resolves one version for every Python. The
`run_started` event on `sim.run.v1` records the versions used (`runtime.python`,
`runtime.numpy`).

## Across CPUs: AVX-512 and `fp_probe`

The same seed, config and `uv.lock` give bit-identical output on all CPUs tested in CI (x86_64
with/without AVX-512, ARM64); run `python -m sim.tools.fp_probe` to check yours. The golden
checksum (`tests/golden/scn1-1d.json`) was generated on ARM64 and the CI job `golden` reproduces
it on x86_64 runners. numpy chooses SIMD versions of `exp` and `log`
per CPU, and its AVX-512 versions are not bit-identical to the others, so the `sim` package turns
them off when it is imported (`NPY_DISABLE_CPU_FEATURES`, x86_64 only) and refuses to generate
data if numpy was imported first. `python -m sim.tools.fp_probe` shows a machine's CPU, numpy's
SIMD features and whether its `exp`/`log1p`/`log10`/`sqrt` match the reference bit for bit.

## Changing numpy

Moving to numpy 2.5 is a deliberate change: in the same PR, regenerate the goldens
(`tests/data/phase2_checksums.json`, `make golden-update`) and add a CHANGELOG note that runs
made before it are not reproducible on the new version.

## Golden checksum (CI job `golden`)

The light CI job `golden` needs no cluster: a 1-day run to Parquet (`--output parquet --out DIR`:
`pm.parquet` with the `pm_1m` columns, `events.parquet`, `run.json`), every record validated
against the JSON schema, the files read back with the expected Arrow schemas and row count, and a
checksum of the canonical records (sorted by `meas_obj_ldn`, `begin_time`; sorted-key JSON;
floats as `.17g`; the label wall-clock field `published_at` left out) compared with
`tests/golden/scn1-1d.json`. After an intended model change, or a numpy minor-version change,
run `make golden-update` and commit the golden in the same PR.
