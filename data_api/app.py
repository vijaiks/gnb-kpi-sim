"""Data API for rApps: a DME-like, read-only REST API (Phase 4).

    uvicorn data_api.app:app --host 0.0.0.0 --port 8080

Sources: ClickHouse (runs, topology, PM, KPIs, fault labels), Redis (newest PM record per
object) and the schema registry (record schemas). Rules:
- /v1 paths; every list is keyset-paginated with an opaque page_token, at most 10 000 rows a
  page; time windows are [from, to) in UTC, at most 31 days.
- Values are bound query parameters, never text in SQL; the ClickHouse user is read-only.
- Errors are RFC 7807 problem details (application/problem+json).
- Fault labels are served only by /v1/faults, for scoring; PM records never carry them.
- No authentication in dev (OAuth2 is in the backlog, Phase 7).

Environment: CLICKHOUSE_HOST, CLICKHOUSE_PORT (8123), CLICKHOUSE_USER (data_api),
CLICKHOUSE_PASSWORD, CLICKHOUSE_DATABASE (default), REDIS_URL, REDIS_PASSWORD,
PM_LATEST_KEY (pm:latest:{meas_obj_ldn}), SCHEMA_REGISTRY_URL, SCHEMA_MANIFEST
(schemas/registry.json), KAFKA_BOOTSTRAP_SERVERS, DATA_API_EVALUATION (true: serve
/v1/faults; false: 404 evaluation-disabled, and the fault data type is not listed).
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import FastAPI, Query
from pydantic import BaseModel, Field

from data_api import paging
from data_api.datatypes import BY_ID, DATATYPES, describe
from data_api.latest import LatestReader
from data_api.paging import DEFAULT_LIMIT, MAX_LIMIT, ch_time, iso
from data_api.problems import RESPONSES, bad_request, install, not_found, unavailable
from data_api.schemas import SchemaCache
from data_api.store import GRANULARITY, Store
from sim.tools.schema_registry import Manifest

VERSION = "1"
RUN_ID = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
MOC = Literal["NRCellDU", "NRCellCU", "GNBCUUPFunction", "PEE"]


@dataclass
class Deps:
    store: Store
    latest: LatestReader | None
    schemas: SchemaCache
    manifest: Manifest
    bootstrap_servers: str | None
    evaluation: bool = True  # serve /v1/faults (fault labels, for scoring)


# -- response models --------------------------------------------------------------------
class Page(BaseModel):
    items: list[dict[str, Any]]
    next_page_token: str | None = Field(
        description="pass as page_token for the next page; null on the last page"
    )


class KpiPage(Page):
    level: Literal["cell", "gnb", "relation"]
    granularity: Literal["15m", "1h"]
    window: dict[str, str] = Field(description="[from, to) of the query, UTC")
    kpis: list[str]


class Items(BaseModel):
    items: list[dict[str, Any]]


class Subscriptions(BaseModel):
    bootstrap_servers: str | None
    items: list[dict[str, Any]]


# -- parameters -------------------------------------------------------------------------
RunId = Annotated[str, Query(pattern=RUN_ID, description="run id (see /v1/runs)")]
From = Annotated[datetime, Query(alias="from", description="inclusive, ISO 8601 with zone")]
To = Annotated[datetime, Query(alias="to", description="exclusive, ISO 8601 with zone")]
OptFrom = Annotated[datetime | None, Query(alias="from", description="inclusive, ISO 8601")]
OptTo = Annotated[datetime | None, Query(alias="to", description="exclusive, ISO 8601")]
Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT, description="rows per page")]
Token = Annotated[str | None, Query(max_length=1024, description="from next_page_token")]
GnbId = Annotated[int | None, Query(ge=0, le=2**32 - 1)]
CellId = Annotated[str | None, Query(max_length=128)]
Dn = Annotated[str | None, Query(max_length=512, description="meas_obj_ldn / DN")]
Names = Annotated[str | None, Query(max_length=4096, description="comma-separated names")]


def _names(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    names = [n.strip() for n in raw.split(",") if n.strip()]
    return names or None


def _page(rows: list[dict[str, Any]], limit: int, params: dict[str, Any], key) -> tuple[list, Any]:
    more = len(rows) > limit
    rows = rows[:limit]
    token = paging.encode_token(params, key(rows[-1])) if more else None
    return rows, token


def _jsonable(row: dict[str, Any]) -> dict[str, Any]:
    return {k: iso(v) if isinstance(v, datetime) else v for k, v in row.items()}


def pm_record(row: dict[str, Any]) -> dict[str, Any]:
    """pm_1m row -> PM record shape (schemas/pm-record.schema.json), without active_faults."""
    begin = row["begin_time"]
    return {
        "begin_time": iso(begin),
        "end_time": iso(begin + timedelta(seconds=row["granularity_sec"])),
        "granularity_sec": row["granularity_sec"],
        "run_id": row["run_id"],
        "seed": row["seed"],
        "gnb_id": row["gnb_id"],
        "meas_obj_class": row["meas_obj_class"],
        "meas_obj_ldn": row["meas_obj_ldn"],
        "cell_id": row["cell_id"],
        "persona": row["persona"],
        "suspect": bool(row["suspect"]),
        "measurements": {**row["counters"], **row["dists"]},
        "vendor_ext": dict(row["vendor_ext"]),
        **(
            {
                "relations": [
                    {"meas_obj_ldn": dn, "measurements": dict(m)}
                    for dn, m in zip(row["rel_ldn"], row["rel_counters"], strict=True)
                ]
            }
            if row.get("rel_ldn") and any(row["rel_counters"])  # none left by a names filter
            else {}
        ),
    }


def relation_record(row: dict[str, Any]) -> dict[str, Any]:
    """pm_relation_* row -> one NRCellRelation's measurements of one period."""
    begin = row["begin_time"]
    return {
        "begin_time": iso(begin),
        "end_time": iso(begin + timedelta(seconds=row["granularity_sec"])),
        "granularity_sec": row["granularity_sec"],
        "rops": row["rops"],
        "run_id": row["run_id"],
        "gnb_id": row["gnb_id"],
        "meas_obj_class": "NRCellRelation",
        "meas_obj_ldn": row["meas_obj_ldn"],
        "cell_id": row["cell_id"],
        "cell_ldn": row["cell_ldn"],
        "target_cell_id": row["target_cell_id"],
        "target_ldn": row["target_ldn"],
        "persona": row["persona"],
        "suspect": bool(row["suspect"]),
        "measurements": dict(row["counters"]),
    }


ACTION_COMMON = (
    "record_type", "action_id", "action_type", "run_id", "rapp_id", "rapp_version", "producer",
    "target_dn", "cell_id", "gnb_id", "episode_id", "data_time", "published_at",
)  # fmt: skip
ACTION_FIELDS = {
    "alert": ("episode_start", "confidence", "evidence", "recommended_action"),
    "control": ("reason", "evidence"),
    "control_result": ("status", "effective_rop", "reject_reason"),
}


def action_record(row: dict[str, Any]) -> dict[str, Any]:
    """rapp_actions row -> rapp.action.v1 record (the fields of its record_type)."""
    out = {k: row[k] for k in ACTION_COMMON}
    for k in ACTION_FIELDS.get(row["record_type"], ()):
        v = row[k]
        if k == "evidence":
            v = json.loads(v) if v else {}
        elif k in ("recommended_action", "reject_reason") and v == "":
            v = None
        out[k] = v
    return _jsonable(out)


def create_app(build: Callable[[], Deps] | None = None) -> FastAPI:
    state: dict[str, Deps] = {}

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        state["d"] = (build or build_from_env)()
        yield

    app = FastAPI(
        title="gnb-kpi-sim data API",
        version=VERSION,
        description=(
            "Read-only, DME-like data API for rApps: runs, topology, PM records, KPIs and the "
            "newest PM record per object. Fault labels (/v1/faults) are evaluation data for "
            "scoring, never for rApps. No authentication in dev."
        ),
        lifespan=lifespan,
        responses=RESPONSES,
    )
    install(app)

    def deps() -> Deps:
        return state["d"]

    def offered():
        return [d for d in DATATYPES if deps().evaluation or not d.evaluation_only]

    def known_run(run_id: str) -> dict[str, Any]:
        run = deps().store.run(run_id)
        if run is None:
            raise not_found("unknown-run", f"run {run_id!r} is not in sim_runs")
        return run

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    # -- catalogue ------------------------------------------------------------------------
    @app.get("/v1/datatypes", response_model=Items, tags=["catalogue"])
    def datatypes() -> dict[str, Any]:
        """Data types offered (the DME data type catalogue)."""
        return {"items": [describe(d, deps().manifest) for d in offered()]}

    @app.get("/v1/datatypes/{datatype_id}", tags=["catalogue"])
    def datatype(datatype_id: str) -> dict[str, Any]:
        """One data type; for kpi, the KPI catalogue (id, formula, 3GPP clause, unit, level)."""
        d = BY_ID.get(datatype_id)
        if d is None or d not in offered():
            raise not_found("unknown-datatype", f"no data type {datatype_id!r}")
        out = describe(d, deps().manifest)
        if d.id == "kpi":
            out["kpis"] = deps().store.kpi_catalog()
        return out

    @app.get("/v1/datatypes/{datatype_id}/schema", tags=["catalogue"])
    def datatype_schema(datatype_id: str) -> dict[str, Any]:
        """JSON schema of the data type's records, from the schema registry (pinned version)."""
        d = BY_ID.get(datatype_id)
        if d is None or d not in offered():
            raise not_found("unknown-datatype", f"no data type {datatype_id!r}")
        if d.schema_kind is None:
            raise not_found("no-schema", f"data type {datatype_id!r} has no record schema")
        return deps().schemas.get(d.schema_kind)

    @app.get("/v1/subscriptions", response_model=Subscriptions, tags=["catalogue"])
    def subscriptions() -> dict[str, Any]:
        """Streaming delivery: the Kafka topic of each data type (consume it directly)."""
        items = []
        for d in offered():
            if d.topic is None:
                continue
            desc = describe(d, deps().manifest)
            items.append(
                {
                    "datatype": d.id,
                    "kafka_topic": d.topic,
                    "key": d.key,
                    "schema": desc["schema"],
                    "evaluation_only": d.evaluation_only,
                }
            )
        return {"bootstrap_servers": deps().bootstrap_servers, "items": items}

    # -- runs and topology ----------------------------------------------------------------
    @app.get("/v1/runs", response_model=Page, tags=["runs"])
    def runs(limit: Limit = DEFAULT_LIMIT, page_token: Token = None) -> dict[str, Any]:
        """Simulator runs (sim_runs), by run_id."""
        params: dict[str, Any] = {"ep": "runs"}
        after = paging.decode_token(page_token, params, 1)
        rows = deps().store.runs(limit, after)
        rows, token = _page(rows, limit, params, lambda r: [r["run_id"]])
        return {"items": [_jsonable(r) for r in rows], "next_page_token": token}

    @app.get("/v1/topology", response_model=Page, tags=["runs"])
    def topology(
        run_id: RunId,
        meas_obj_class: MOC | None = None,
        gnb_id: GnbId = None,
        cell_id: CellId = None,
        limit: Limit = DEFAULT_LIMIT,
        page_token: Token = None,
    ) -> dict[str, Any]:
        """Managed objects of a run (cells, neighbours, carriers, site time zone), by class
        and DN. `timezone` is null for topology published before schema version 3."""
        known_run(run_id)
        params = {"ep": "topology", "run_id": run_id, "cls": meas_obj_class, "gnb": gnb_id}
        params["cell"] = cell_id
        after = paging.decode_token(page_token, params, 2)
        rows = deps().store.topology(run_id, meas_obj_class, gnb_id, cell_id, limit, after)
        rows, token = _page(rows, limit, params, lambda r: [r["meas_obj_class"], r["dn"]])
        return {"items": rows, "next_page_token": token}

    # -- PM -------------------------------------------------------------------------------
    @app.get("/v1/pm", response_model=Page, tags=["pm"])
    def pm(
        run_id: RunId,
        start: From,
        end: To,
        meas_obj_class: MOC | None = None,
        gnb_id: GnbId = None,
        cell_id: CellId = None,
        dn: Dn = None,
        measurements: Names = None,
        limit: Limit = DEFAULT_LIMIT,
        page_token: Token = None,
    ) -> dict[str, Any]:
        """1-minute PM records (TS 28.552), ordered by begin_time and DN; `measurements`
        keeps only the named counters, distributions and VS. values."""
        start, end = paging.window(start, end)
        known_run(run_id)
        names = _names(measurements)
        params = {
            "ep": "pm",
            "run_id": run_id,
            "from": ch_time(start),
            "to": ch_time(end),
            "cls": meas_obj_class,
            "gnb": gnb_id,
            "cell": cell_id,
            "dn": dn,
            "names": names,
        }
        after = paging.decode_token(page_token, params, 2)
        rows = deps().store.pm(
            run_id, start, end, meas_obj_class, gnb_id, cell_id, dn, names, limit, after
        )
        rows, token = _page(
            rows, limit, params, lambda r: [ch_time(r["begin_time"]), r["meas_obj_ldn"]]
        )
        return {"items": [pm_record(r) for r in rows], "next_page_token": token}

    @app.get("/v1/pm/latest", response_model=Items, tags=["pm"])
    def pm_latest(
        run_id: RunId,
        meas_obj_class: MOC | None = None,
        gnb_id: GnbId = None,
        cell_id: CellId = None,
        dn: Dn = None,
    ) -> dict[str, Any]:
        """Newest PM record of each object from Redis (paced runs only; empty otherwise)."""
        known_run(run_id)
        reader = deps().latest
        if reader is None:
            raise unavailable("redis-unavailable", "no Redis is configured")
        try:
            recs = reader.records(dn)
        except Exception as e:  # redis.RedisError and connection errors
            raise unavailable("redis-unavailable", "Redis cannot be reached") from e
        out = [
            r
            for r in recs
            if r.get("run_id") == run_id
            and (meas_obj_class is None or r.get("meas_obj_class") == meas_obj_class)
            and (gnb_id is None or r.get("gnb_id") == gnb_id)
            and (cell_id is None or r.get("cell_id") == cell_id)
        ]
        return {"items": out}

    @app.get("/v1/relations", response_model=Page, tags=["pm"])
    def relations(
        run_id: RunId,
        start: From,
        end: To,
        granularity: Literal["1m", "15m", "1h"] = "1m",
        gnb_id: GnbId = None,
        cell_id: Annotated[str | None, Query(max_length=128, description="source cell")] = None,
        target_cell_id: Annotated[
            str | None, Query(max_length=128, description="target (adjacent) cell")
        ] = None,
        dn: Dn = None,
        measurements: Names = None,
        limit: Limit = DEFAULT_LIMIT,
        page_token: Token = None,
    ) -> dict[str, Any]:
        """NRCellRelation measurements (TS 28.552, intra-gNB handovers per neighbour relation),
        one item per relation and period: per minute, or rolled up per 15 min / 1 h; ordered by
        period start and relation DN. cell_id is the source cell (the relation's NRCellCU),
        target_cell_id the adjacent cell."""
        start, end = paging.window(start, end)
        known_run(run_id)
        names = _names(measurements)
        params = {
            "ep": "relations",
            "run_id": run_id,
            "g": granularity,
            "from": ch_time(start),
            "to": ch_time(end),
            "gnb": gnb_id,
            "cell": cell_id,
            "target": target_cell_id,
            "dn": dn,
            "names": names,
        }
        after = paging.decode_token(page_token, params, 2)
        rows = deps().store.relations(
            granularity, run_id, start, end, gnb_id, cell_id, target_cell_id, dn, names,
            limit, after,
        )  # fmt: skip
        rows, token = _page(
            rows, limit, params, lambda r: [ch_time(r["begin_time"]), r["meas_obj_ldn"]]
        )
        return {"items": [relation_record(r) for r in rows], "next_page_token": token}

    # -- KPIs -----------------------------------------------------------------------------
    @app.get("/v1/kpi", response_model=KpiPage, tags=["kpi"])
    def kpi(
        run_id: RunId,
        level: Literal["cell", "gnb", "relation"] = "cell",
        granularity: Literal["15m", "1h"] = "15m",
        start: OptFrom = None,
        end: OptTo = None,
        latest: bool = False,
        gnb_id: GnbId = None,
        cell_id: CellId = None,
        target_cell_id: Annotated[
            str | None, Query(max_length=128, description="level=relation: the target cell")
        ] = None,
        kpis: Names = None,
        limit: Limit = DEFAULT_LIMIT,
        page_token: Token = None,
    ) -> dict[str, Any]:
        """KPIs per cell, gNB or NRCellRelation and period, ordered by period start and cell /
        gNB / relation DN. level=relation: cell_id is the source cell, target_cell_id the
        adjacent one. latest=true: the last closed period in ClickHouse (from and to not
        allowed)."""
        store = deps().store
        if latest:
            if start is not None or end is not None:
                raise bad_request("invalid-window", "latest=true takes no from or to")
        elif start is None or end is None:
            raise bad_request("invalid-window", "from and to are required (or latest=true)")
        else:
            start, end = paging.window(start, end)
        if level == "gnb" and cell_id:
            raise bad_request("invalid-parameter", "cell_id needs level=cell or relation")
        if level != "relation" and target_cell_id:
            raise bad_request("invalid-parameter", "target_cell_id needs level=relation")
        known_run(run_id)
        if latest:
            win = store.last_closed(run_id, GRANULARITY[granularity][0])
            if win is None:
                raise not_found("no-data", f"run {run_id!r} has no PM data yet")
            start, end = win
        catalog = [
            k["id"]
            for k in store.kpi_catalog()
            if k["level"] == level and k["status"] == "available"
        ]
        wanted = _names(kpis) or catalog
        unknown = [k for k in wanted if k not in catalog]
        if unknown:
            raise bad_request(
                "unknown-kpi",
                f"not {level}-level KPIs: {', '.join(unknown)} (see /v1/datatypes/kpi)",
            )
        cell_dns = None
        if cell_id and level == "cell":
            cell_dns = store.cell_dns(run_id, cell_id)
            if cell_dns is None:
                raise not_found("unknown-cell", f"no cell {cell_id!r} in run {run_id!r}")
        params = {
            "ep": "kpi",
            "run_id": run_id,
            "level": level,
            "g": granularity,
            "from": ch_time(start),
            "to": ch_time(end),
            "gnb": gnb_id,
            "cell": cell_id,
            "target": target_cell_id,
            "kpis": wanted,
        }
        after = paging.decode_token(page_token, params, 2)
        key_col = {"gnb": "gnb_id", "relation": "meas_obj_ldn"}.get(level, "cell_id")
        rel = {"cell_id": cell_id, "target_cell_id": target_cell_id} if level == "relation" else {}
        rows = store.kpi(
            level, granularity, run_id, start, end, wanted, gnb_id, cell_dns, limit, after, **rel
        )
        rows, token = _page(rows, limit, params, lambda r: [ch_time(r["bucket_start"]), r[key_col]])
        return {
            "items": [_jsonable(r) for r in rows],
            "next_page_token": token,
            "level": level,
            "granularity": granularity,
            "window": {"from": iso(start), "to": iso(end)},
            "kpis": wanted,
        }

    # -- rApp actions ---------------------------------------------------------------------
    @app.get("/v1/actions", response_model=Page, tags=["actions"])
    def actions_(
        run_id: RunId,
        start: From,
        end: To,
        rapp_id: Annotated[str | None, Query(max_length=64)] = None,
        rapp_version: Annotated[str | None, Query(max_length=32)] = None,
        record_type: Literal["alert", "control", "control_result"] | None = None,
        action_type: Annotated[str | None, Query(max_length=64)] = None,
        dn: Dn = None,
        limit: Limit = DEFAULT_LIMIT,
        page_token: Token = None,
    ) -> dict[str, Any]:
        """rapp.action.v1 records (alerts, control requests, control results) with data_time in
        [from, to), in the record shape of schemas/rapp-action.schema.json; ordered by
        data_time, action_id and record_type. The first record of each id wins."""
        start, end = paging.window(start, end)
        known_run(run_id)
        params = {
            "ep": "actions",
            "run_id": run_id,
            "from": ch_time(start),
            "to": ch_time(end),
            "rapp": rapp_id,
            "rv": rapp_version,
            "rt": record_type,
            "at": action_type,
            "dn": dn,
        }
        after = paging.decode_token(page_token, params, 3)
        rows = deps().store.actions(
            run_id, start, end, rapp_id, rapp_version, record_type, action_type, dn, limit, after
        )
        rows, token = _page(
            rows,
            limit,
            params,
            lambda r: [ch_time(r["data_time"]), r["action_id"], r["record_type"]],
        )
        return {"items": [action_record(r) for r in rows], "next_page_token": token}

    # -- fault labels ---------------------------------------------------------------------
    @app.get("/v1/faults", response_model=Page, tags=["evaluation"])
    def faults(
        run_id: RunId,
        start: From,
        end: To,
        type: Annotated[str | None, Query(max_length=64, description="fault type")] = None,
        gnb_id: GnbId = None,
        dn: Dn = None,
        limit: Limit = DEFAULT_LIMIT,
        page_token: Token = None,
    ) -> dict[str, Any]:
        """Fault labels overlapping [from, to): evaluation data for scoring rApps. rApps must
        not call this (their client has no method for it). DATA_API_EVALUATION=false turns it
        off (404 evaluation-disabled)."""
        if not deps().evaluation:
            raise not_found("evaluation-disabled", "fault labels are not served here")
        start, end = paging.window(start, end)
        known_run(run_id)
        params = {
            "ep": "faults",
            "run_id": run_id,
            "from": ch_time(start),
            "to": ch_time(end),
            "type": type,
            "gnb": gnb_id,
            "dn": dn,
        }
        after = paging.decode_token(page_token, params, 2)
        rows = deps().store.faults(run_id, start, end, type, gnb_id, dn, limit, after)
        rows, token = _page(
            rows, limit, params, lambda r: [ch_time(r["start_time"]), r["fault_id"]]
        )
        return {"items": [_jsonable(r) for r in rows], "next_page_token": token}

    return app


def build_from_env() -> Deps:
    import clickhouse_connect

    from data_api.schemas import registry_fetch
    from data_api.store import clickhouse_query
    from sim.output.redis_latest import redis_client

    env = os.environ.get
    client = clickhouse_connect.get_client(
        host=env("CLICKHOUSE_HOST", "localhost"),
        port=int(env("CLICKHOUSE_PORT", "8123")),
        username=env("CLICKHOUSE_USER", "data_api"),
        password=env("CLICKHOUSE_PASSWORD", ""),
        autogenerate_session_id=False,  # one client shared by the request threads
    )
    store = Store(clickhouse_query(client), env("CLICKHOUSE_DATABASE", "default"))
    redis_url = env("REDIS_URL")
    latest = None
    if redis_url:
        latest = LatestReader(
            redis_client(redis_url, env("REDIS_PASSWORD")),
            env("PM_LATEST_KEY", "pm:latest:{meas_obj_ldn}"),
        )
    manifest = Manifest.load(env("SCHEMA_MANIFEST", "schemas/registry.json"))
    url = env("SCHEMA_REGISTRY_URL")
    schemas = SchemaCache(manifest, registry_fetch(url) if url else None)
    evaluation = env("DATA_API_EVALUATION", "true").strip().lower() not in ("false", "0", "no")
    return Deps(store, latest, schemas, manifest, env("KAFKA_BOOTSTRAP_SERVERS"), evaluation)


app = create_app()
