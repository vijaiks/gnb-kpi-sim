# Mapping to the O-RAN R1 interface

The data API ([data-api.md](data-api.md)) and the Kafka topics are **DME-like, not an R1
implementation**. An rApp written against them works the way an R1 rApp works: it discovers
data types, reads PM and topology, and sends alerts and control requests. However, the
resources, the parameters and the subscription model are simpler than R1. This page maps each
R1 service to what this repo offers and names the gaps, so that an R1 adapter could be added
later without changing the rApps' logic.

References:
- **R1GAP:** ETSI TS 104 228 V11.0.0 (2026-02) = O-RAN.WG2.TS.R1GAP-R004-v11.00, R1 interface
  general aspects and principles (the services and their procedures).
- **R1AP:** ETSI TS 104 231 V8.0.0 (2026-03) = O-RAN.WG2.TS.R1AP-R004-v08.00, R1 interface
  application protocols (the REST APIs).

## Services

| R1 service (R1GAP clause; R1AP API) | Here | Gap |
|---|---|---|
| **Service management and exposure** (5.1): bootstrap, service registration and discovery (R1AP 6.1–6.4, CAPIF-based `published-apis`, `service-apis`) | None. The API is a fixed set of paths under `/v1`, described by `data_api/openapi.json` | No service registry; rApps are configured with the API's URL |
| Authentication and authorization (5.1.6) | None in dev | OAuth2 client credentials: [backlog](backlog.md), Phase 7 |
| rApp registration (5.1.7) | None. `rapp_id` and `rapp_version` are fields of every `rapp.action.v1` record | No rApp lifecycle |
| **Data registration** (5.2.2; R1AP 7.1 `data-registration/v1/production-capabilities`) | None. The data types are fixed in code and in `schemas/registry.json`. The simulator does not register what it produces | No production capabilities, producer constraints or deregistration |
| **Data discovery** (5.2.3; R1AP 7.2 `data-discovery/v1/dme-types`, `.../dme-types/{dmeTypeId}`) | `GET /v1/datatypes`, `/v1/datatypes/{id}`, `/v1/datatypes/{id}/schema`. The data type id plays the DME type identifier; the schema is the registered (Apicurio) version pinned in `schemas/registry.json` | No "subscribe to DME type changes" (the catalogue is static) |
| **Data request** (5.2.4; R1AP 7.3 `data-access/v1/data-jobs`) | Synchronous queries: `/v1/pm`, `/v1/relations`, `/v1/kpi`, `/v1/topology`, `/v1/runs`, `/v1/actions`. One call is both the request and the pull | No data job resource, so no cancel, update or status query. A query answers at once or fails |
| **Data subscription** (5.2.5; R1AP 7.3 data jobs with a delivery mode) | `GET /v1/subscriptions` **only lists delivery details**: the Kafka topic, key and schema of each data type. A consumer then reads the topic with its own consumer group | No per-consumer create, read, update or delete of subscriptions (data jobs), and no "notify data availability". Kafka consumer groups play that role |
| **Data delivery** (5.2.6): pull | The query endpoints, with keyset pages | See "Conventions" for how pages differ |
| Data delivery: push (5.2.6.3; R1AP 7.4) | None | |
| Data delivery: point-to-multipoint streaming (5.2.6.4; R1AP delivery mode `STREAMING_KAFKA`) | The topics `ran.pm.v1`, `ran.topology.v1`, `sim.run.v1`, `rapp.action.v1` | The closest match. In R1 the DME tells producer and consumer which stream to use per data job; here the topics are fixed |
| **Data offer** (5.2.7; R1AP 7.6 `data-offer/v1/offers`) | rApps publish their records on `rapp.action.v1` directly (the topic is fixed) | No offer resource; ClickHouse collects the topic |
| **A1-related** (5.3): policy, enrichment information, ML model management | None | Out of scope |
| **RAN OAM: network information** (5.4.2, query cell-related information) | `GET /v1/topology`: cells, carriers, personas, neighbours, site time zone | R1GAP leaves the query format open |
| **RAN OAM: fault management** (5.4.3, query alarms, change acknowledgement) | None | `/v1/faults` is **not** an alarm list: it serves the simulator's ground-truth fault labels to score rApps, and `DATA_API_EVALUATION=false` turns it off. A real network has no such endpoint |
| **RAN OAM: performance management** (5.4.4, query performance information) | `/v1/pm` (TS 28.552 counters per ROP), `/v1/relations` (NRCellRelation measurements, one item per relation), `/v1/pm/latest`, `/v1/kpi` (TS 28.554 KPIs) | R1GAP leaves the query format open |
| **RAN OAM: configuration management** (5.4.5, get schemas, read and write configuration; R1AP 8.1, 8.3) | Planned in P4.5: `control` records (`cell_sleep`, `cell_wake`) on `rapp.action.v1`, applied by the simulator, which answers with a `control_result` (`applied` with the effective ROP, or `rejected` with a reason) | An asynchronous request and answer on Kafka, not a synchronous "Write Configuration" on managed entities; no configuration read or schemas |
| **O2-related** (5.5) | None | Out of scope |
| **AI/ML workflow** (5.6): model registration, discovery, training, deployment | None in v0.2.0 (Phase 6: training and forecasting) | |

## Data instance parameters

R1GAP 5.2.1 lists the parameters that define a data instance. Here they are query parameters:

| R1GAP 5.2.1 | Here |
|---|---|
| DME type identifier | the path (`/v1/pm`, `/v1/kpi`, ...) |
| Time interval | `from`, `to` (at most 31 days per query) |
| Granularity of collection | fixed at 60 s for PM; `granularity` = `15m` or `1h` for KPIs |
| Periodicity of delivery | none for queries. Streaming delivers each ROP as it is produced |
| Scope (filter on the data) | `measurements` (PM), `kpis` (KPIs), `record_type`, `action_type` (actions) |
| Target (filter on managed objects) | `meas_obj_class`, `gnb_id`, `cell_id`, `dn` |

## Conventions

| R1AP 5 | Here |
|---|---|
| URIs `{apiRoot}/<apiName>/<apiVersion>/<resource>`, one API per service | One API: `/v1/<resource>` |
| Errors: HTTP status with a `ProblemDetails` body (RFC 7807) | RFC 7807 `application/problem+json` with `type` `urn:gnb-kpi-sim:problem:<code>`; validation errors are 400 |
| Large query results as in ETSI GS NFV-SOL 013 clause 5.4.2 | An opaque `next_page_token` in the response body, passed back as `page_token` |
| An undefined method on a resource: 405, optionally with `ProblemDetails` | 405 with a problem body |

## What an R1 adapter would add

The rApps read through one client (`rapps/common/client.py`). An adapter could therefore sit
between the rApps and this API, or replace the client, without touching the detectors:

- R1AP data discovery (`dme-types`) built from `/v1/datatypes`;
- R1AP data jobs with the `STREAMING_KAFKA` delivery mode, returning the topic from
  `/v1/subscriptions`, and pull delivery built on the query endpoints;
- CAPIF service registration and discovery for the API itself;
- OAuth2 client credentials (backlog, Phase 7);
- a CM "Write Configuration" front for the control records of P4.5.
