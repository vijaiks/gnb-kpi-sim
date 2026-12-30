"""ClickHouse queries of the data API. Values are always bound parameters ({name:Type});
the only text put into SQL is the database name (checked at start) and KPI column names
(checked against kpi_catalog).

Every query is keyset-paginated: rows are ordered by a unique key, a page reads limit + 1
rows from the key after the last one of the previous page, and the extra row only says that
there is a next page.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from data_api.paging import as_utc, ch_time
from data_api.problems import ProblemError, log, unavailable

Query = Callable[[str, dict[str, Any]], list[dict[str, Any]]]

IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
GRANULARITY = {"15m": (15, "15m"), "1h": (60, "1h")}
RELATION_GRANULARITY = {"1m": 1, "15m": 15, "1h": 60}
RELATION_COLUMNS = (
    "run_id, gnb_id, cell_id, persona, suspect, cell_ldn, meas_obj_ldn, target_cell_id, "
    "target_ldn, counters"
)
PM_COLUMNS = (
    "begin_time, granularity_sec, run_id, seed, gnb_id, meas_obj_class, meas_obj_ldn, cell_id, "
    "persona, suspect"
)  # never active_faults: those are the labels, which rApps must not see


def clickhouse_query(client: Any) -> Query:
    """Query function over a clickhouse-connect client. A connection failure is a 503;
    any other ClickHouse error is logged and is a 500 (it is a bug or a query limit)."""
    from clickhouse_connect.driver.exceptions import ClickHouseError, OperationalError

    def run(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        try:
            return list(client.query(sql, parameters=params).named_results())
        except OperationalError as e:
            log.warning("ClickHouse unavailable: %s", e)
            raise unavailable("clickhouse-unavailable", "ClickHouse cannot be reached") from e
        except ClickHouseError as e:
            log.error("ClickHouse query failed: %s", e)
            raise ProblemError(500, "query-failed", "Query failed", "the query failed") from e

    return run


class Store:
    def __init__(self, query: Query, database: str = "default") -> None:
        if not IDENT.match(database):
            raise ValueError(f"bad database name {database!r}")
        self._q = query
        self.db = database

    # -- runs and topology ---------------------------------------------------------------
    def runs(self, limit: int, after: list[Any] | None) -> list[dict[str, Any]]:
        where, p = "", {"n": limit + 1}
        if after:
            where, p["k"] = "WHERE run_id > {k:String}", after[0]
        return self._q(
            "SELECT run_id, status, seed, config_hash, schema_version, scenario_id, mode, speed, "
            f"start_utc, days, rops, rows, event_time FROM {self.db}.sim_runs FINAL {where} "
            "ORDER BY run_id LIMIT {n:UInt32}",
            p,
        )

    def run(self, run_id: str) -> dict[str, Any] | None:
        rows = self._q(
            "SELECT run_id, status, start_utc, days, rops, rows, event_time "
            f"FROM {self.db}.sim_runs FINAL WHERE run_id = {{run_id:String}}",
            {"run_id": run_id},
        )
        return rows[0] if rows else None

    def topology(
        self,
        run_id: str,
        meas_obj_class: str | None,
        gnb_id: int | None,
        cell_id: str | None,
        limit: int,
        after: list[Any] | None,
    ) -> list[dict[str, Any]]:
        cond, p = ["run_id = {run_id:String}"], {"run_id": run_id, "n": limit + 1}
        if meas_obj_class:
            cond.append("meas_obj_class = {cls:String}")
            p["cls"] = meas_obj_class
        if gnb_id is not None:
            cond.append("gnb_id = {gnb:UInt32}")
            p["gnb"] = gnb_id
        if cell_id:
            cond.append("cell_id = {cell:String}")
            p["cell"] = cell_id
        if after:
            cond.append("(meas_obj_class, dn) > ({k0:String}, {k1:String})")
            p["k0"], p["k1"] = after
        return self._q(
            "SELECT dn, meas_obj_class, gnb_id, cell_id, cell_group, persona, carrier, "
            "nullIf(timezone, '') AS timezone, neighbour_cell_ids, neighbour_dns, config_hash, "
            "scenario_id "
            f"FROM {self.db}.topology FINAL WHERE {' AND '.join(cond)} "
            "ORDER BY meas_obj_class, dn LIMIT {n:UInt32}",
            p,
        )

    def cell_dns(self, run_id: str, cell_id: str) -> tuple[str, str] | None:
        rows = self._q(
            "SELECT meas_obj_class, dn "
            f"FROM {self.db}.topology FINAL WHERE run_id = {{run_id:String}} "
            "AND cell_id = {cell:String} AND meas_obj_class IN ('NRCellDU', 'NRCellCU')",
            {"run_id": run_id, "cell": cell_id},
        )
        dns = {r["meas_obj_class"]: r["dn"] for r in rows}
        if "NRCellDU" not in dns or "NRCellCU" not in dns:
            return None
        return dns["NRCellDU"], dns["NRCellCU"]

    # -- PM ------------------------------------------------------------------------------
    def pm(
        self,
        run_id: str,
        start: datetime,
        end: datetime,
        meas_obj_class: str | None,
        gnb_id: int | None,
        cell_id: str | None,
        dn: str | None,
        names: list[str] | None,
        limit: int,
        after: list[Any] | None,
    ) -> list[dict[str, Any]]:
        cond = [
            "run_id = {run_id:String}",
            "begin_time >= {from:DateTime64(0, 'UTC')}",
            "begin_time < {to:DateTime64(0, 'UTC')}",
        ]
        p: dict[str, Any] = {
            "run_id": run_id,
            "from": ch_time(start),
            "to": ch_time(end),
            "n": limit + 1,
        }
        for col, key, typ, val in [
            ("meas_obj_class", "cls", "String", meas_obj_class),
            ("gnb_id", "gnb", "UInt32", gnb_id),
            ("cell_id", "cell", "String", cell_id),
            ("meas_obj_ldn", "dn", "String", dn),
        ]:
            if val is not None and val != "":
                cond.append(f"{col} = {{{key}:{typ}}}")
                p[key] = val
        if after:
            cond.append("(begin_time, meas_obj_ldn) > ({k0:DateTime64(0, 'UTC')}, {k1:String})")
            p["k0"], p["k1"] = after
        if names:
            p["names"] = names
            keep = "(k, v) -> has({names:Array(String)}, k)"
            maps = ", ".join(
                f"mapFilter({keep}, {m}) AS {m}" for m in ("counters", "dists", "vendor_ext")
            )
            maps += f", rel_ldn, arrayMap(r -> mapFilter({keep}, r), rel_counters) AS rel_counters"
        else:
            maps = "counters, dists, vendor_ext, rel_ldn, rel_counters"
        return self._q(
            f"SELECT {PM_COLUMNS}, {maps} FROM {self.db}.pm_1m FINAL "
            f"WHERE {' AND '.join(cond)} ORDER BY begin_time, meas_obj_ldn LIMIT {{n:UInt32}}",
            p,
        )

    def relations(
        self,
        granularity: str,
        run_id: str,
        start: datetime,
        end: datetime,
        gnb_id: int | None,
        cell_id: str | None,
        target_cell_id: str | None,
        dn: str | None,
        names: list[str] | None,
        limit: int,
        after: list[Any] | None,
    ) -> list[dict[str, Any]]:
        """NRCellRelation measurements per minute (pm_relation_1m) or rolled up per 15 min / 1 h
        (pm_relation_15m / _1h), ordered by period start and relation DN."""
        minutes = RELATION_GRANULARITY[granularity]
        p: dict[str, Any] = {"run_id": run_id, "to": ch_time(end), "n": limit + 1}
        if minutes == 1:
            view, t, extra = "pm_relation_1m", "begin_time", "toUInt32(1) AS rops, "
            p["from"] = ch_time(start)
        else:
            view, t, extra = f"pm_relation_{granularity}", "bucket_start", "rops, "
            # the view aggregates [from, to); a later page starts the view at its first bucket
            p["from"] = max(ch_time(start), after[0]) if after else ch_time(start)
        cond = []
        for col, key, typ, val in [
            ("gnb_id", "gnb", "UInt32", gnb_id),
            ("cell_id", "cell", "String", cell_id),
            ("target_cell_id", "target", "String", target_cell_id),
            ("meas_obj_ldn", "dn", "String", dn),
        ]:
            if val is not None and val != "":
                cond.append(f"{col} = {{{key}:{typ}}}")
                p[key] = val
        if after:
            cond.append(f"({t}, meas_obj_ldn) > ({{k0:DateTime64(0, 'UTC')}}, {{k1:String}})")
            p["k0"], p["k1"] = after
        cols = RELATION_COLUMNS
        if names:
            p["names"] = names
            cols = cols.replace(
                "counters",
                "mapFilter((k, v) -> has({names:Array(String)}, k), counters) AS counters",
            )
        where = f"WHERE {' AND '.join(cond)} " if cond else ""
        args = (
            "run_id = {run_id:String}, from = {from:DateTime64(0, 'UTC')}, "
            "to = {to:DateTime64(0, 'UTC')}"
        )
        return self._q(
            f"SELECT {t} AS begin_time, toUInt32({minutes * 60}) AS granularity_sec, {extra}"
            f"{cols} FROM {self.db}.{view}({args}) {where}"
            f"ORDER BY {t}, meas_obj_ldn LIMIT {{n:UInt32}}",
            p,
        )

    def last_closed(self, run_id: str, minutes: int) -> tuple[datetime, datetime] | None:
        """The last complete period of `minutes` in pm_1m: its last minute has arrived."""
        rows = self._q(
            "SELECT count() AS n, max(begin_time) AS t FROM "
            f"{self.db}.pm_1m WHERE run_id = {{run_id:String}}",
            {"run_id": run_id},
        )
        if not rows or not rows[0]["n"]:
            return None
        last = as_utc(rows[0]["t"])
        step = timedelta(minutes=minutes)
        nxt = last + timedelta(minutes=1)  # end of the newest minute
        end = datetime.fromtimestamp(
            nxt.timestamp() // step.total_seconds() * step.total_seconds(), UTC
        )
        return end - step, end

    # -- KPIs ----------------------------------------------------------------------------
    def kpi_catalog(self) -> list[dict[str, Any]]:
        return self._q(
            f"SELECT id, kpi, clause, formula, unit, level, status FROM {self.db}.kpi_catalog "
            "ORDER BY level, id",
            {},
        )

    def kpi(
        self,
        level: str,
        granularity: str,
        run_id: str,
        start: datetime,
        end: datetime,
        kpis: list[str],
        gnb_id: int | None,
        cell_dns: tuple[str, str] | None,
        limit: int,
        after: list[Any] | None,
        cell_id: str | None = None,
        target_cell_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """level relation: cell_id / target_cell_id filter the source / target cell."""
        for k in kpis:
            if not IDENT.match(k):
                raise ValueError(f"bad KPI column {k!r}")
        suffix = GRANULARITY[granularity][1]
        p: dict[str, Any] = {"run_id": run_id, "to": ch_time(end), "n": limit + 1}
        # The view aggregates [from, to); a later page starts the view at its first bucket.
        p["from"] = max(ch_time(start), after[0]) if after else ch_time(start)
        args = "run_id = {run_id:String}, from = {from:String}, to = {to:String}"
        cond = []
        if level == "gnb":
            view, key, extra = f"kpi_gnb_{suffix}", "gnb_id", "cuup_rops, pee_rops, "
            cols = "bucket_start, run_id, gnb_id, du_rops, cu_rops, "
            k1 = "{k1:UInt32}"
        elif level == "relation":
            view, key, extra = f"kpi_relation_{suffix}", "meas_obj_ldn", ""
            cols = "bucket_start, run_id, gnb_id, cell_id, target_cell_id, meas_obj_ldn, rel_rops, "
            k1 = "{k1:String}"
            for col, k, val in (
                ("cell_id", "cell", cell_id),
                ("target_cell_id", "tgt", target_cell_id),
            ):
                if val:
                    cond.append(f"{col} = {{{k}:String}}")
                    p[k] = val
        else:
            view, key, extra = f"kpi_{suffix}", "cell_id", ""
            cols = "bucket_start, run_id, gnb_id, cell_id, persona, du_rops, cu_rops, "
            k1 = "{k1:String}"
            if cell_dns:
                view = f"kpi_cell_{suffix}"
                args += ", du_ldn = {du:String}, cu_ldn = {cu:String}"
                p["du"], p["cu"] = cell_dns
        if gnb_id is not None:
            cond.append("gnb_id = {gnb:UInt32}")
            p["gnb"] = gnb_id
        if after:
            cond.append(f"(bucket_start, {key}) > ({{k0:DateTime64(0, 'UTC')}}, {k1})")
            p["k0"], p["k1"] = after
        where = f"WHERE {' AND '.join(cond)} " if cond else ""
        return self._q(
            f"SELECT {cols}{extra}{', '.join(kpis)} FROM {self.db}.{view}({args}) {where}"
            f"ORDER BY bucket_start, {key} LIMIT {{n:UInt32}}",
            p,
        )

    # -- rApp actions -------------------------------------------------------------------
    def actions(
        self,
        run_id: str,
        start: datetime,
        end: datetime,
        rapp_id: str | None,
        rapp_version: str | None,
        record_type: str | None,
        action_type: str | None,
        dn: str | None,
        limit: int,
        after: list[Any] | None,
    ) -> list[dict[str, Any]]:
        """rapp.action.v1 records with data_time in [start, end), by data_time, id, type."""
        cond = [
            "run_id = {run_id:String}",
            "data_time >= {from:DateTime64(0, 'UTC')}",
            "data_time < {to:DateTime64(0, 'UTC')}",
        ]
        p: dict[str, Any] = {
            "run_id": run_id,
            "from": ch_time(start),
            "to": ch_time(end),
            "n": limit + 1,
        }
        for col, key, val in [
            ("rapp_id", "rapp", rapp_id),
            ("rapp_version", "rv", rapp_version),
            ("record_type", "rt", record_type),
            ("action_type", "at", action_type),
            ("target_dn", "dn", dn),
        ]:
            if val:
                cond.append(f"{col} = {{{key}:String}}")
                p[key] = val
        if after:
            cond.append(
                "(data_time, action_id, record_type) > "
                "({k0:DateTime64(0, 'UTC')}, {k1:String}, {k2:String})"
            )
            p["k0"], p["k1"], p["k2"] = after
        return self._q(
            "SELECT record_type, action_id, action_type, run_id, rapp_id, rapp_version, producer, "
            "target_dn, cell_id, gnb_id, episode_id, data_time, published_at, episode_start, "
            "confidence, evidence, recommended_action, reason, status, effective_rop, "
            f"reject_reason FROM {self.db}.rapp_actions FINAL WHERE {' AND '.join(cond)} "
            "ORDER BY data_time, action_id, record_type LIMIT {n:UInt32}",
            p,
        )

    # -- fault labels (evaluation only) --------------------------------------------------
    def faults(
        self,
        run_id: str,
        start: datetime,
        end: datetime,
        fault_type: str | None,
        gnb_id: int | None,
        dn: str | None,
        limit: int,
        after: list[Any] | None,
    ) -> list[dict[str, Any]]:
        p: dict[str, Any] = {
            "run_id": run_id,
            "from": ch_time(start),
            "to": ch_time(end),
            "n": limit + 1,
        }
        cond = []
        if fault_type:
            cond.append("type = {type:String}")
            p["type"] = fault_type
        if gnb_id is not None:
            cond.append("gnb_id = {gnb:UInt32}")
            p["gnb"] = gnb_id
        if dn:
            cond.append("has(target_dns, {dn:String})")
            p["dn"] = dn
        if after:
            cond.append("(start_time, fault_id) > ({k0:DateTime64(0, 'UTC')}, {k1:String})")
            p["k0"], p["k1"] = after
        where = f"WHERE {' AND '.join(cond)} " if cond else ""
        return self._q(
            "SELECT fault_id, type, source, gnb_id, target_dns, scenario_kind, parent_fault_id, "
            "params, start_time, planned_end, end_time, truncated, label_status "
            f"FROM {self.db}.fault_periods(run_id = {{run_id:String}}, from = {{from:String}}, "
            f"to = {{to:String}}) {where}ORDER BY start_time, fault_id LIMIT {{n:UInt32}}",
            p,
        )
