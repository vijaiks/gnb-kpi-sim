## What and why

<!-- What does this change, and why? Link the issue if there is one. -->

## Checklist

- [ ] `make lint` and `make test` pass
- [ ] Output for the same seed and config is **unchanged** (goldens pass as they are),
      **or** it changes on purpose: both goldens are regenerated in this PR
      (`make golden-update`, `tests/data/phase2_checksums.json`) and the description says so
- [ ] `CHANGELOG.md` has a line under "Unreleased" for user-visible changes
- [ ] Modelling choices are documented in `sim/engine/ASSUMPTIONS.md`
- [ ] Config aggregation rules or KPIs changed: `make gen-sql` run and the SQL committed
- [ ] Schemas changed: `make schema-check` passes (BACKWARD compatible)
- [ ] New pinned versions are in `deploy/versions.env` only; no secrets added
