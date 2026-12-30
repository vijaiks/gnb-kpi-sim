# Data API

A read-only REST API for rApps, shaped like the O-RAN R1 data services: a catalogue of data types,
their schemas, and queries over runs, topology, PM records and KPIs. It reads ClickHouse (through a
read-only user), Redis (the newest PM record per object) and the schema registry. It never calls
the simulator.

The OpenAPI document is committed as [data_api/openapi.json](../data_api/openapi.json); when the
API is running, `/docs` shows it.

**No authentication in dev.** Anyone who can reach the service can read every run. OAuth2 is in
the [backlog](backlog.md) (Phase 7).

## Deploy and open

```bash
make up-dev              # once: also creates the read-only ClickHouse user data_api
make data-api-up         # build, kind-load and (re)deploy (namespace data)
make data-api-port-forward   # http://localhost:8080, /docs for the OpenAPI UI
```

`ensure-secrets.sh` creates the Secret `clickhouse-data-api-auth`. ClickHouse reads the password
from its environment. The `data_api` user has `readonly = 1`, `SELECT` on the `default` database
only, a 60 s and 2 GB limit per query, and at most 8 concurrent queries.

## Endpoints

| Path | What | Source |
|---|---|---|
| `GET /v1/datatypes` | Data type catalogue: `pm`, `relation`, `kpi`, `topology`, `run`, `fault`, `action` | code + `schemas/registry.json` |
| `GET /v1/datatypes/{id}` | One data type; for `kpi`, the KPI catalogue (formula, clause, unit, level) | ClickHouse `kpi_catalog` |
| `GET /v1/datatypes/{id}/schema` | JSON schema of the records, at the version pinned in `schemas/registry.json` | schema registry (cached; 503 if it cannot be reached) |
| `GET /v1/subscriptions` | Streaming delivery: the Kafka topic, key and schema of each data type (read-only list; see below) | code |
| `GET /v1/runs` | Runs and their state | `sim_runs` |
| `GET /v1/topology` | Managed objects of a run: cells, carriers, personas, neighbours, site time zone (`timezone`, IANA; null for topology published before topology schema version 3) | `topology` |
| `GET /v1/pm` | 1-minute PM records (TS 28.552), in the record shape, without labels; NRCellCU records carry their `relations` array | `pm_1m` |
| `GET /v1/relations` | NRCellRelation measurements (`MM.HoExeIntraReq/Succ` per neighbour relation), one item per relation and period: 1 min, or rolled up per 15 min / 1 h; with the source cell (`cell_id`, `cell_ldn`) and the target cell (`target_cell_id`, `target_ldn`); filters `gnb_id`, `cell_id`, `target_cell_id`, `dn`, `measurements` | `pm_relation_1m`, `pm_relation_15m`, `pm_relation_1h` |
| `GET /v1/pm/latest` | Newest PM record of each object (paced runs only) | Redis `pm:latest:{dn}` |
| `GET /v1/kpi` | KPIs per cell, gNB or NRCellRelation (`level=relation`: `cell_id` is the source cell, `target_cell_id` the target), 15 min or 1 h | KPI views (`kpi_15m`, `kpi_cell_1h`, `kpi_gnb_15m`, `kpi_relation_15m`, ...) |
| `GET /v1/actions` | rApp alerts, control requests and control results (`rapp.action.v1`), by `data_time` | `rapp_actions` |
| `GET /v1/faults` | Fault labels: **evaluation data**, for scoring only | `fault_periods` |

How each endpoint maps to the O-RAN R1 services, and what is missing: [r1-mapping.md](r1-mapping.md).

**Relations.** On `ran.pm.v1` the NRCellRelation measurements travel in the `relations` array
of their NRCellCU record (ASSUMPTIONS.md C31), so the `relation` data type has no stream of its
own. `/v1/relations` serves them one relation per item, like separate records. All relations
are intra-gNB; failures are `MM.HoExeIntraReq − MM.HoExeIntraSucc` (TS 28.552 has no intra-gNB
failure measurement). For example, the handovers toward one cell per hour:
`/v1/relations?run_id=R&from=…&to=…&granularity=1h&target_cell_id=gnb1001-c039`. The
per-relation KPI `relation_ho_success_rate` (operator KPI, based on TS 28.554 6.6.1) is at
`/v1/kpi?level=relation`.

`/v1/subscriptions` lists delivery details only: which topic carries a data type, its key
and its schema. A consumer then reads the topic directly. Unlike a real DME, the API has no
per-consumer create, read or delete of subscriptions (data jobs): Kafka consumer groups play
that role here.

Every run-scoped endpoint returns 404 `unknown-run` for a run that is not in `sim_runs`. So the
topology of a run whose `sim_runs` row was dropped is not served, even if old topology rows are
still in the table.

## Rules

- **Labels.** `/v1/pm` and `/v1/pm/latest` never return `active_faults`. Fault labels come only
  from `/v1/faults`, which exists to score rApps. rApps must not call it. The rApp client
  (`rapps/common/client.py`) has no method for it and refuses any path outside the ones rApps
  may read. `tests/test_rapps_no_labels.py` checks the client, the rApp sources and a full
  replay through the API. `DATA_API_EVALUATION=false` (chart value `evaluation.enabled`) turns
  `/v1/faults` off: it then answers 404 `evaluation-disabled`, and the `fault` data type is no
  longer listed. The default is on, because scoring needs it.
- **Time windows.** `from` (inclusive) and `to` (exclusive) are ISO 8601 times with a zone,
  e.g. `2026-01-05T08:00:00Z` or `2026-01-05T00:00:00-08:00`. They are converted to UTC. A
  window is at most 31 days. Every time in a response is UTC with `Z`.
- **Pagination.** Each list is ordered by a unique key:
  - `/v1/pm`: `begin_time`, then DN
  - `/v1/relations`: period start, then relation DN
  - `/v1/kpi`: period start, then cell, gNB or relation DN
  - `/v1/topology`: class, then DN
  - `/v1/faults`: start, then fault id
  - `/v1/runs`: run id

  `limit` is 1 to 10 000 (default 1 000). A page with more rows after it carries a
  `next_page_token`. Pass it as `page_token` with the same parameters; only `limit` may change.
  A token used with other parameters is a 400 `invalid-page-token`. Rows that arrive behind the
  last key are not re-read, so page a run after it is ingested (`make wait-ingested`), or page
  closed windows only.
- **Bound parameters.** Values are bound query parameters, never text in the SQL. KPI names are
  checked against `kpi_catalog`.
- **Errors.** Every error is RFC 7807 `application/problem+json`, with `type`
  (`urn:gnb-kpi-sim:problem:<code>`), `title`, `status`, `detail` and `instance`. Invalid
  parameters are 400 `invalid-parameter`, with `invalid_params`. If ClickHouse, Redis or the
  registry cannot be reached, the answer is 503.

## Parameters

| Endpoint | Parameters |
|---|---|
| `/v1/pm` | `run_id`, `from`, `to`; optional `meas_obj_class` (`NRCellDU`, `NRCellCU`, `GNBCUUPFunction`, `PEE`), `gnb_id`, `cell_id`, `dn`, `measurements` (comma-separated names of counters, distributions or `VS.` values to keep) |
| `/v1/pm/latest` | `run_id`; optional `meas_obj_class`, `gnb_id`, `cell_id`, `dn` |
| `/v1/kpi` | `run_id`; `level` (`cell` or `gnb`), `granularity` (`15m` or `1h`); `from` and `to`, or `latest=true` (the last closed period); optional `gnb_id`, `cell_id` (cell level), `kpis` (comma-separated ids from `/v1/datatypes/kpi`) |
| `/v1/topology` | `run_id`; optional `meas_obj_class`, `gnb_id`, `cell_id` |
| `/v1/actions` | `run_id`, `from`, `to` (on `data_time`); optional `rapp_id`, `rapp_version`, `record_type` (`alert`, `control`, `control_result`), `action_type`, `dn` (the target DN). Each item has the fields of its record type; `evidence` is a JSON object. Served with evaluation off too |
| `/v1/faults` | `run_id`, `from`, `to`; optional `type`, `gnb_id`, `dn` (faults whose targets include it) |

`latest=true` takes the newest minute of the run in `pm_1m` and returns the last period that
minute completes. With minutes up to 02:29, for example, it returns 02:15–02:30 at 15 min, and
01:00–02:00 at 1 h. It reads ClickHouse, so it follows ingestion. `/v1/pm/latest` reads Redis,
which the simulator writes only while a run is paced: realtime, or accelerated with a speed,
including a run that started at max speed and was slowed down. A key expires two ROPs after its
last write.

## Examples

```bash
curl -s localhost:8080/v1/runs | jq '.items[] | {run_id, status, start_utc, days}'

# one hour of a cell's DU and CU records, only the counters of a sleeping-cell check
curl -s 'localhost:8080/v1/pm?run_id=p4-90d&from=2026-02-13T17:00:00Z&to=2026-02-13T18:00:00Z&cell_id=gnb1001-c003&measurements=DRB.MeanActiveUeDl,RRC.ConnEstabAtt,CellAvailNRCellDU' \
  | jq '.items[] | {begin_time, meas_obj_class, measurements}'

# the last closed 15-minute period, two KPIs, every cell of gNB 1001
curl -s 'localhost:8080/v1/kpi?run_id=p4-90d&latest=true&gnb_id=1001&kpis=rrc_setup_sr,ho_success_rate'

# every page of a day of DU records
token=; while :; do
  page=$(curl -s "localhost:8080/v1/pm?run_id=p4-90d&from=2026-01-06T00:00:00Z&to=2026-01-07T00:00:00Z&meas_obj_class=NRCellDU&limit=10000${token:+&page_token=$token}")
  echo "$page" | jq -c '.items[]'
  token=$(echo "$page" | jq -r '.next_page_token // empty'); [ -n "$token" ] || break
done | wc -l
```

## Changing the API

After a change to `data_api/`, regenerate the committed document with
`make data-api-openapi`, or `uv run python -m data_api.openapi`. The CI `lint` job runs
`python -m data_api.openapi --check`, and `tests/test_data_api_openapi.py` fails on a stale
file. Unit tests (`tests/test_data_api.py`) use a fake store. The real queries run against
ClickHouse in `tests/integration/test_data_api_store.py`.
