# End-to-end check and measured resources

`make e2e` proves the platform from zero in one command: it creates a throwaway kind cluster
(`kind-e2e`, `deploy/kind/e2e.yaml`, node image pinned in `deploy/versions.env`), runs
`make up-dev`, `migrate`, `register-schemas` and `sim-up`, a 7-day accelerated run, waits until
ClickHouse has ingested everything, checks the row count against the config
(306 × 10,080 = 3,084,480) and `make verify-run` (including the label checks), then
`make down` and deletes the cluster. It prints the time of each step and the total, and exits
non-zero on any failure. Cleanup runs from an `EXIT` trap, so a failed step, Ctrl-C or a
kill all end the same way: `make down`, `kind-e2e` deleted, the dev cluster started again (with
`STOP_DEV=1`) and waited for until its pods are ready. `KEEP=1` keeps a failed cluster for
debugging; `E2E_FAIL_AT="make migrate"` fails that step on purpose to test the cleanup.

It never touches the dev cluster silently: while `kind-dev` runs, e2e refuses unless
`STOP_DEV=1`, which stops dev's node containers for the run and starts them again at the end
(their data is kept). It also refuses with less than 10 GiB free (`E2E_MIN_FREE_GIB`).

Resources measured over four `make e2e` runs (kind v0.33.0, 3 nodes, 12 CPUs, Docker Desktop on WSL2):

| | Peak |
|---|---|
| RAM, the three kind node containers | 7.0–7.7 GiB (plan for 8 GiB free) |
| Disk, node `/var` (container images, PVs, logs) | 12.4–13.4 GiB (plan for 15 GiB) |
| of which ClickHouse `pm_1m` (7 days, compressed) | 0.54 GiB |
| of which Kafka log directory | 2.0 GiB |
| Total time | 17–22 min: `make up-dev` (image pulls) about 12 min, the 7-day run 2–3 min; plan for 20–25 min |

The lighter, cluster-free CI check is described in [reproducibility.md](reproducibility.md#golden-checksum-ci-job-golden).
