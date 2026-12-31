"""Data types the API offers (the DME "data type" catalogue) and their delivery channels.

Each type with a record schema names its kind in schemas/registry.json; the schema itself is
served from the schema registry at the version pinned there (GET /v1/datatypes/{id}/schema).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sim.tools.schema_registry import Manifest


@dataclass(frozen=True)
class DataType:
    id: str
    description: str
    endpoints: tuple[str, ...]
    schema_kind: str | None  # key in schemas/registry.json, None: no record schema
    topic: str | None  # Kafka topic carrying the same records, if any
    key: str | None = None  # Kafka record key
    evaluation_only: bool = False  # labels: for scoring, never for rApps
    notes: tuple[str, ...] = field(default_factory=tuple)


DATATYPES: tuple[DataType, ...] = (
    DataType(
        "pm",
        "3GPP TS 28.552 PM records, one per managed object and 1-minute ROP "
        "(NRCellDU, NRCellCU, GNBCUUPFunction, PEE); fault labels removed",
        ("/v1/pm", "/v1/pm/latest"),
        "pm",
        "ran.pm.v1",
        "meas_obj_ldn",
        notes=("active_faults (the labels) is never served",),
    ),
    DataType(
        "relation",
        "3GPP TS 28.552 NRCellRelation measurements (intra-gNB handovers per neighbour "
        "relation), one item per relation and period: 1 minute, or rolled up per 15 minutes or "
        "1 hour in ClickHouse; with the source and target cell",
        ("/v1/relations",),
        None,
        None,
        notes=(
            "no stream of their own: on ran.pm.v1 (data type pm) they travel in the relations "
            "array of their NRCellCU record, which /v1/pm returns too",
            "per-relation KPIs: /v1/kpi?level=relation",
        ),
    ),
    DataType(
        "kpi",
        "3GPP TS 28.554 KPIs (and operator KPIs) per cell, gNB or NRCellRelation, 15-minute or "
        "1-hour periods, "
        "computed in ClickHouse from summed counters",
        ("/v1/kpi",),
        None,
        None,
        notes=("the KPI list is in this data type's kpis field (from kpi_catalog)",),
    ),
    DataType(
        "topology",
        "Managed objects of a run: cells, gNBs, carriers, personas, neighbour lists",
        ("/v1/topology",),
        "topology",
        "ran.topology.v1",
        "dn",
    ),
    DataType(
        "run",
        "Simulator runs and their state (running, completed, stopped, failed, interrupted)",
        ("/v1/runs",),
        "run",
        "sim.run.v1",
        "run_id",
    ),
    DataType(
        "fault",
        "Fault labels (start and end of every injected fault): evaluation data for scoring "
        "rApps; rApps must not read them",
        ("/v1/faults",),
        "event",
        "ran.event.v1",
        "fault_id",
        evaluation_only=True,
    ),
    DataType(
        "action",
        "rApp alerts, control requests and the simulator's control results (rapp.action.v1)",
        ("/v1/actions",),
        "action",
        "rapp.action.v1",
        "target_dn",
    ),
)

BY_ID = {d.id: d for d in DATATYPES}


def describe(d: DataType, manifest: Manifest) -> dict:
    spec = manifest.artifacts.get(d.schema_kind) if d.schema_kind else None
    return {
        "id": d.id,
        "description": d.description,
        "endpoints": list(d.endpoints),
        "evaluation_only": d.evaluation_only,
        "schema": None
        if spec is None
        else {
            "group": manifest.group,
            "artifact": spec.artifact,
            "version": spec.version,
            "href": f"/v1/datatypes/{d.id}/schema",
        },
        "delivery": None if d.topic is None else {"kafka_topic": d.topic, "key": d.key},
        "notes": list(d.notes),
    }
