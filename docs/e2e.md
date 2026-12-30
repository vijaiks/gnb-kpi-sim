# End-to-end check and measured resources

`make e2e` proves the platform from zero in one command: it creates a throwaway kind cluster
(`kind-e2e`, `deploy/kind/e2e.yaml`, node image pinned in `deploy/versions.env`), runs
`make up-dev`, `migrate`, `register-schemas` and `sim-up`, a 7-day accelerated run, waits until
ClickHouse has ingested everything, checks the row count against the config
(306 × 10,080 = 3,084,480) and `make verify-run` (including the label checks). Then it checks
the data API and the closed loop, runs `make down` and deletes the cluster:

- **Data API** (`make data-api-up`, `deploy/scripts/data-api-check.py` in the data-api pod):
  `/v1/datatypes` lists `pm`, `kpi`, `topology`, `run`, `action` and, with evaluation on,
  `fault`; `/v1/kpi` and `/v1/pm` return the run's data, and no PM record has
  `active_faults`; `/v1/faults` returns the run's labels. Then the data API is deployed again
  with `DATA_API_EVALUATION=false`: `fault` is no longer listed and `/v1/faults` answers 404
  `evaluation-disabled`.
- **Closed loop** (`deploy/scripts/closed-loop-smoke.py` in the sim pod): a paced 1-day run
  `e2e-loop` (accelerated, speed 60). The script picks an n78 capacity cell with no fault on
  the cell or its gNB in the first 3 hours (from the run's own fault schedule), sends one
  `cell_sleep` and, 25 ROPs later, one `cell_wake` on `rapp.action.v1` with the rApps' record
  builder and Kafka sink. The run is then stopped, and ClickHouse must hold 2 `control_result`
  records, both applied, with `VS.EsSleepTime` = 60 on exactly the ROPs from the sleep's
  effective ROP to the one before the wake's. It prints the time of each step and the total, and exits
non-zero on any failure. Cleanup runs from an `EXIT` trap, so a failed step, Ctrl-C or a
kill all end the same way: `make down`, `kind-e2e` deleted, the dev cluster started again (with
`STOP_DEV=1`) and waited for until its pods are ready. `KEEP=1` keeps a failed cluster for
debugging; `E2E_FAIL_AT="make migrate"` fails that step on purpose to test the cleanup.

It never touches the dev cluster silently: while `kind-dev` runs, e2e refuses unless
`STOP_DEV=1`, which stops dev's node containers for the run and starts them again at the end
(their data is kept). It also refuses with less than 10 GiB free (`E2E_MIN_FREE_GIB`).

Resources measured (kind v0.33.0, 3 nodes, 12 CPUs, Docker Desktop on WSL2): four runs of
v0.1.0, one run of v0.2.0 with the data API and closed-loop checks (2026-12-27), and one run
after the NRCellRelation counters of v0.3.0 P5.0 a (2026-12-28), one after Little's law
(P5.0 b, sim memory limit 2.5 GiB, 2026-12-29), and one after the relation views and KPI input
columns (P5.0 c, 2026-12-30), and one with `CHAOS=1` after the P5.0 d run and consumer repairs
(2026-12-30):

| | Peak, v0.1.0 (4 runs) | Peak, v0.2.0 | Peak, v0.3.0 P5.0 a | Peak, v0.3.0 P5.0 b | Peak, v0.3.0 P5.0 c | Peak, v0.3.0 P5.0 d, `CHAOS=1` |
|---|---|---|---|---|---|---|
| RAM, the three kind node containers | 7.0–7.7 GiB | 8.0 GiB (plan for 9 GiB free) | 7.9 GiB | 7.8 GiB (VM 9.6 GiB) | 7.6 GiB (VM 9.7 GiB) | 9.0 GiB (VM 9.8 GiB; the chaos runs) |
| Disk, node `/var` (container images, PVs, logs) | 12.4–13.4 GiB | 13.4 GiB (plan for 15 GiB) | 13.5 GiB | 13.5 GiB | 13.8 GiB | 14.2 GiB |
| of which ClickHouse `pm_1m` (7 days, compressed) | 0.54 GiB | 0.54 GiB | 0.54 GiB (554.8 MiB; relations +2.3 %) | 0.54 GiB (555.4 MiB) | 0.62 GiB (630.3 MiB; KPI input columns +13.5 %) | 0.62 GiB (630.1 MiB) |
| of which Kafka log directory | 2.0 GiB | 2.0 GiB | 2.0 GiB | 2.0 GiB | 2.0 GiB | 2.0 GiB |
| Total time | 17–22 min | 25.5 min: `make up-dev` (image pulls) 15 min, the 7-day run 2 min, data API checks 1 min, closed loop 1 min; plan for 25–30 min | 23.8 min: `make up-dev` 10.5 min, the 7-day run 3.7 min (records with relations: NRCellCU JSON 2.6×), data API checks 0.7 min, closed loop 1.2 min | 16.7 min: `make up-dev` 7.5 min, the 7-day run 2.4 min, data API checks 0.5 min, closed loop 1.0 min | 19.5 min: `make up-dev` 11.2 min, the 7-day run 2.2 min, data API checks (now with `/v1/relations` sums) 0.5 min, closed loop 0.9 min | 20.6 min: `make up-dev` 8.0 min, the 7-day run 2.4 min, data API checks 0.4 min, closed loop 0.9 min; chaos 4.8 min (broker frozen 70 s and killed during a 1-day run: exact rows, verify-run PASS, 2 automatic re-attaches; simulator killed mid-run: `interrupted`, verify-run FAIL as expected, dropped) |

The lighter, cluster-free CI check is described in [reproducibility.md](reproducibility.md#golden-checksum-ci-job-golden).
