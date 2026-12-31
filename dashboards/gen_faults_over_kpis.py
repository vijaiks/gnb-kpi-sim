"""Generate dashboards/grafana/faults-over-kpis.json (Grafana "Faults over KPIs").

    uv run python dashboards/gen_faults_over_kpis.py           # write the file
    uv run python dashboards/gen_faults_over_kpis.py --check   # exit 1 if it is stale

tests/test_dashboards.py fails if the committed JSON differs from what this produces.
"""

import json
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent / "grafana" / "faults-over-kpis.json"

DS = {"type": "grafana-clickhouse-datasource", "uid": "clickhouse"}
UID = "gnb-faults-kpis"

# run start (first ROP) of the selected run: the variables read one ROP only (minmax index)
RUN_START = "(SELECT start_utc FROM default.sim_runs FINAL WHERE run_id = '${run}')"
# Panels pass the dashboard range, widened to whole buckets, to the parameterized views
MIN = "toIntervalMinute(if('${res}' = '1h', 60, 15))"
FROM = f"toStartOfInterval($__fromTime, {MIN})"
TO = f"toStartOfInterval($__toTime - INTERVAL 1 SECOND, {MIN}) + {MIN}"
ARGS = f"run_id = '${{run}}', from = {FROM}, to = {TO}"
CELL_DNS = "['${du_ldn}', '${cu_ldn}']"

FAULT_COLOURS = [  # one annotation query per type: Grafana colours per annotation query
    ("cell_outage", "Cell outage", "red"),
    ("sleeping_cell", "Sleeping cell", "purple"),
    ("interference_spike", "Interference spike", "orange"),
    ("transport_bottleneck", "Transport bottleneck", "blue"),
    ("gradual_degradation", "Gradual degradation", "yellow"),
    ("scenario_event", "Scenario event (context)", "green"),
]


def var_query(name, label, sql, hide=0, multi=False):
    return {
        "name": name,
        "label": label,
        "type": "query",
        "datasource": DS,
        "definition": sql,
        "query": {"editorType": "sql", "format": 1, "queryType": "table", "rawSql": sql},
        "refresh": 1,
        "sort": 0,
        "hide": hide,
        "multi": multi,
        "includeAll": False,
    }


templating = [
    var_query(
        "run",
        "Run",
        "SELECT run_id FROM default.sim_runs FINAL ORDER BY start_utc DESC, run_id",
    ),
    var_query(
        "gnb",
        "gNB",
        "SELECT DISTINCT gnb_id FROM default.pm_1m WHERE run_id = '${run}' "
        f"AND meas_obj_class = 'PEE' AND begin_time = {RUN_START} ORDER BY gnb_id",
    ),
    var_query(
        "cell",
        "Cell",
        "SELECT DISTINCT cell_id FROM default.pm_1m WHERE run_id = '${run}' "
        "AND meas_obj_class = 'NRCellDU' AND gnb_id = ${gnb} "
        f"AND begin_time = {RUN_START} ORDER BY cell_id",
    ),
    {
        "name": "res",
        "label": "Rollup",
        "type": "custom",
        "query": "15m,1h",
        "options": [
            {"text": "15m", "value": "15m", "selected": True},
            {"text": "1h", "value": "1h", "selected": False},
        ],
        "current": {"text": "15m", "value": "15m"},
    },
    {
        "name": "scope",
        "label": "Fault shading",
        "type": "custom",
        "query": "cell,gnb",
        "options": [
            {"text": "faults on the cell", "value": "cell", "selected": True},
            {"text": "all faults of the gNB", "value": "gnb", "selected": False},
        ],
        "current": {"text": "faults on the cell", "value": "cell"},
    },
    var_query(
        "du_ldn",
        "NRCellDU DN",
        "SELECT meas_obj_ldn FROM default.pm_1m WHERE run_id = '${run}' "
        "AND meas_obj_class = 'NRCellDU' AND cell_id = '${cell}' "
        f"AND begin_time = {RUN_START}",
        hide=2,
    ),
    var_query(
        "cu_ldn",
        "NRCellCU DN",
        "SELECT meas_obj_ldn FROM default.pm_1m WHERE run_id = '${run}' "
        "AND meas_obj_class = 'NRCellCU' AND cell_id = '${cell}' "
        f"AND begin_time = {RUN_START}",
        hide=2,
    ),
    var_query(
        "run_from_ms",
        "run start (ms)",
        "SELECT toUnixTimestamp64Milli(start_utc) FROM default.sim_runs FINAL "
        "WHERE run_id = '${run}'",
        hide=2,
    ),
    var_query(
        "run_to_ms",
        "run end (ms)",
        "SELECT toUnixTimestamp64Milli(start_utc) + rops * 1000 * (SELECT granularity_sec "
        "FROM default.pm_1m WHERE run_id = '${run}' LIMIT 1) FROM default.sim_runs FINAL "
        "WHERE run_id = '${run}'",
        hide=2,
    ),
]

annotations = [
    {
        "builtIn": 1,
        "datasource": {"type": "grafana", "uid": "-- Grafana --"},
        "enable": True,
        "hide": True,
        "iconColor": "rgba(0, 211, 255, 1)",
        "name": "Annotations & Alerts",
        "type": "dashboard",
    }
]
for ftype, name, colour in FAULT_COLOURS:
    sql = (
        "SELECT start_time AS time, coalesce(end_time, planned_end) AS timeEnd,\n"
        "    concat(fault_id, ': ', type, ' (', source, ')', if(truncated = 1, ', truncated at the "
        "stop', ''), if(label_status != 'ok', concat(', labels ', label_status), ''),\n"
        "        ', gNB ', toString(gnb_id), ', ', toString(length(target_dns)), ' DNs') AS text,\n"
        "    [type, label_status] AS tags\n"
        f"FROM default.fault_periods(run_id = '${{run}}', from = $__fromTime, to = $__toTime)\n"
        f"WHERE type = '{ftype}'\n"
        f"  AND (('${{scope}}' = 'gnb' AND gnb_id = ${{gnb}}) OR hasAny(target_dns, {CELL_DNS}))"
    )
    annotations.append(
        {
            "name": name,
            "datasource": DS,
            "enable": True,
            "iconColor": colour,
            "target": {
                "refId": "Anno",
                "datasource": DS,
                "editorType": "sql",
                "format": 1,
                "queryType": "table",
                "rawSql": sql,
            },
        }
    )

# rApp alert episodes (rapp_actions): from episode_start to the `cleared` alert, or to the
# `detected` alert while the episode is open. One query per confidence, for its own colour.
# An episode shows when one of its alerts falls in the dashboard range.
RAPP_COLOURS = [
    ("confirmed", "rApp episode (confirmed)", "dark-purple"),
    ("suspected", "rApp episode (suspected)", "super-light-purple"),
]
for conf, name, colour in RAPP_COLOURS:
    sql = (
        "SELECT min(episode_start) AS time,\n"
        "    if(countIf(action_type LIKE '%.cleared') > 0,\n"
        "       maxIf(data_time, action_type LIKE '%.cleared'), max(data_time)) AS timeEnd,\n"
        "    concat(rapp_id, ': ', any(confidence), ' ', "
        "replaceOne(minIf(action_type, action_type LIKE '%.detected'), '.detected', ''),\n"
        "        if(countIf(action_type LIKE '%.cleared') = 0, ' (open)', ''), ', episode ', "
        "episode_id) AS text,\n"
        "    [rapp_id, any(confidence)] AS tags\n"
        "FROM default.rapp_actions FINAL\n"
        "WHERE run_id = '${run}' AND record_type = 'alert'\n"
        f"  AND confidence = '{conf}'\n"
        "  AND data_time >= $__fromTime AND data_time < $__toTime\n"
        f"  AND (('${{scope}}' = 'gnb' AND gnb_id = ${{gnb}}) OR has({CELL_DNS}, target_dn))\n"
        "GROUP BY rapp_id, episode_id"
    )
    annotations.append(
        {
            "name": name,
            "datasource": DS,
            "enable": True,
            "iconColor": colour,
            "target": {
                "refId": "Anno",
                "datasource": DS,
                "editorType": "sql",
                "format": 1,
                "queryType": "table",
                "rawSql": sql,
            },
        }
    )


def ts_panel(pid, title, desc, sql, unit, x, y, w=12, h=8, decimals=None, extra=None):
    fill = 0 if sql.split("FROM")[0].count(" AS ") > 2 else 10  # no fill with several series
    fd = {"unit": unit, "custom": {"lineWidth": 1, "fillOpacity": fill, "spanNulls": False}}
    if decimals is not None:
        fd["decimals"] = decimals
    if extra:
        fd.update(extra)
    return {
        "id": pid,
        "type": "timeseries",
        "title": title,
        "description": desc,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "datasource": DS,
        "targets": [
            {
                "refId": "A",
                "datasource": DS,
                "editorType": "sql",
                "format": 0,
                "queryType": "timeseries",
                "rawSql": sql,
            }
        ],
        "fieldConfig": {"defaults": fd, "overrides": []},
        "options": {
            "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
            "tooltip": {"mode": "multi", "sort": "none"},
        },
    }


def kpi(view, cols, key):
    return (
        f"SELECT bucket_start AS time, {cols}\n"
        f"FROM default.{view}({ARGS})\n"
        f"WHERE {key}\nORDER BY time"
    )


def kpi_cell(cols):
    """One-cell view: filtered on the cell's DNs (pm_1m sort key), so only its granules are read."""
    return (
        f"SELECT bucket_start AS time, {cols}\n"
        f"FROM default.kpi_cell_${{res}}({ARGS},\n"
        "    du_ldn = '${du_ldn}', cu_ldn = '${cu_ldn}')\n"
        "ORDER BY time"
    )


def kpi_gnb(cols):
    return kpi("kpi_gnb_${res}", cols, "gnb_id = ${gnb}")


def pm_gnb(cls, cols):
    return kpi("pm_${res}", cols, f"meas_obj_class = '{cls}' AND gnb_id = ${{gnb}}")


def pm_cell(cls, ldn_var, cols):
    """One managed object of the cell from the pm rollup: the DN filter is pushed down to the
    pm_1m sort key, so only the object's granules are read (as kpi_cell_*)."""
    return kpi("pm_${res}", cols, f"meas_obj_class = '{cls}' AND meas_obj_ldn = '${{{ldn_var}}}'")


panels = []
y = 0
panels.append(
    {
        "id": 100,
        "type": "row",
        "title": "Cell ${cell}",
        "collapsed": False,
        "gridPos": {"h": 1, "w": 24, "x": 0, "y": y},
        "panels": [],
    }
)
y += 1
panels += [
    ts_panel(
        1,
        "DL PRB utilisation (dl_prb_util)",
        "RRU.PrbDl, weighted by PRBs available (outage minutes drop out). Shaded: faults.",
        kpi_cell('dl_prb_util AS "DL PRB %", ul_prb_util AS "UL PRB %"'),
        "percent",
        0,
        y,
        decimals=1,
        extra={"min": 0, "max": 100},
    ),
    ts_panel(
        2,
        "DL UE throughput (dl_ue_thp, 28.554 6.3.6.3.1)",
        "VS.ThpVolDl / VS.ThpTimeDl x 1000 over the bucket.",
        kpi_cell('dl_ue_thp AS "DL UE thp", ul_ue_thp AS "UL UE thp"'),
        "Kbits",
        12,
        y,
    ),
]
y += 8
panels += [
    ts_panel(
        3,
        "DL delay in gNB-DU (dl_delay_du, 28.554 6.3.1.3.1)",
        "DRB.RlcSduDelayDl + DRB.AirIfDelayDl, TB-weighted over the bucket, in ms (counter "
        "unit 0.1 ms / 10). NULL (gap) when the cell has no TBs: outage.",
        kpi_cell('dl_delay_du / 10 AS "DL delay gNB-DU"'),
        "ms",
        0,
        y,
        decimals=2,
    ),
    ts_panel(
        4,
        "High load ratio (high_load_ratio, 28.554 6.4.10)",
        "Samples of RRU.PrbTotDlDist >= PRBTH1 (80 %) / samples >= PRBTH2 (10 %). NULL (gap) "
        "when no sample is >= PRBTH2.",
        kpi_cell('high_load_ratio AS "High load ratio"'),
        "percentunit",
        12,
        y,
        extra={"min": 0, "max": 1},
    ),
]
y += 8
panels += [
    ts_panel(
        5,
        "Availability and success rates",
        "cell_availability (6.11.1), rrc_setup_sr, ho_success_rate (6.6.1), "
        "total_drb_accessibility (6.2.7).",
        kpi_cell(
            'cell_availability AS "Cell availability", rrc_setup_sr AS "RRC setup SR", '
            'ho_success_rate AS "HO SR", total_drb_accessibility AS "DRB accessibility"'
        ),
        "percent",
        0,
        y,
        decimals=1,
        extra={"max": 100},
    ),
    ts_panel(
        6,
        "DL BLER",
        "dl_initial_bler and dl_residual_bler (operator KPIs from 28.552 5.1.1.7).",
        kpi_cell('dl_initial_bler AS "DL initial BLER", dl_residual_bler AS "DL residual BLER"'),
        "percent",
        12,
        y,
        decimals=2,
    ),
]
y += 8
panels += [
    ts_panel(
        14,
        "Active UEs (DRB.MeanActiveUeDl)",
        "Mean active DL UEs of the cell (NRCellDU), averaged over the bucket's minutes (pm "
        "rollup). 0 while the cell is sleeping or out.",
        pm_cell("NRCellDU", "du_ldn", "counters['DRB.MeanActiveUeDl'] AS \"Active UEs DL\""),
        "none",
        0,
        y,
        decimals=1,
        extra={"min": 0},
    ),
    ts_panel(
        15,
        "RRC attempts (RRC.ConnEstabAtt)",
        "RRC connection establishment attempts of the cell (NRCellCU), summed over the bucket "
        "(pm rollup): per 15 min or per hour, by the Rollup variable. 0 while the cell is "
        "sleeping or out.",
        pm_cell("NRCellCU", "cu_ldn", "counters['RRC.ConnEstabAtt'] AS \"RRC attempts\""),
        "none",
        12,
        y,
        decimals=0,
        extra={"min": 0},
    ),
]
y += 8
# Handovers toward the selected cell, per source relation, over the dashboard time range (the
# period: pick it with the time picker). Sources = the cells whose topology neighbour list holds
# the cell; filtering on their CU DNs (cell_ldn) is pushed down to the pm_1m sort key, so only
# those cells' granules are read, and target_ldn keeps their relation toward this cell.
REL_REQ, REL_SUCC = "counters['MM.HoExeIntraReq']", "counters['MM.HoExeIntraSucc']"
relations_sql = (
    'SELECT cell_id AS "Source cell",\n'
    f'    sum({REL_REQ}) AS "HO attempts",\n'
    f'    sum({REL_SUCC}) AS "HO successes",\n'
    '    "HO attempts" - "HO successes" AS "Failed HOs",\n'
    '    100 * "HO successes" / nullIf("HO attempts", 0) AS "HO SR"\n'
    "FROM default.pm_relation_1m(run_id = '${run}', from = $__fromTime, to = $__toTime)\n"
    "WHERE cell_ldn IN (SELECT dn FROM default.topology FINAL WHERE run_id = '${run}'\n"
    "        AND meas_obj_class = 'NRCellCU' AND has(neighbour_dns, '${cu_ldn}'))\n"
    "    AND target_ldn = '${cu_ldn}'\n"
    "GROUP BY cell_id, meas_obj_ldn\n"
    'ORDER BY "Failed HOs" DESC, "Source cell"\n'
    "LIMIT 10"
)
panels.append(
    {
        "id": 16,
        "type": "table",
        "title": "Handovers toward ${cell}: relations with the most failures",
        "description": "Intra-gNB handovers from each neighbour toward this cell (NRCellRelation "
        "MM.HoExeIntraReq / MM.HoExeIntraSucc, summed over the time range: pick the period with "
        "the time picker). Failed = Req - Succ (TS 28.552 has no intra-gNB failure counter); "
        "HO SR = relation_ho_success_rate (operator KPI, based on 28.554 6.6.1, per "
        "NRCellRelation). Top 10 by failures.",
        "gridPos": {"h": 8, "w": 24, "x": 0, "y": y},
        "datasource": DS,
        "targets": [
            {
                "refId": "A",
                "datasource": DS,
                "editorType": "sql",
                "format": 1,
                "queryType": "table",
                "rawSql": relations_sql,
            }
        ],
        "fieldConfig": {
            "defaults": {"custom": {"align": "auto", "cellOptions": {"type": "auto"}}},
            "overrides": [
                {
                    "matcher": {"id": "byName", "options": "Failed HOs"},
                    "properties": [
                        {"id": "custom.cellOptions", "value": {"type": "color-background"}},
                        {
                            "id": "thresholds",
                            "value": {
                                "mode": "absolute",
                                "steps": [
                                    {"color": "green", "value": None},
                                    {"color": "orange", "value": 1},
                                ],
                            },
                        },
                    ],
                },
                {
                    "matcher": {"id": "byName", "options": "HO SR"},
                    "properties": [
                        {"id": "unit", "value": "percent"},
                        {"id": "decimals", "value": 1},
                    ],
                },
            ],
        },
        "options": {"showHeader": True, "cellHeight": "sm"},
    }
)
y += 8
panels.append(
    {
        "id": 101,
        "type": "row",
        "title": "gNB ${gnb}",
        "collapsed": False,
        "gridPos": {"h": 1, "w": 24, "x": 0, "y": y},
        "panels": [],
    }
)
y += 1
panels += [
    ts_panel(
        7,
        "Integrated DL delay in RAN (integrated_dl_delay, 28.554 6.3.1.2.1)",
        "CU-UP part (DRB.PdcpSduDelayDl, SDU-weighted) + DU part (gNB cells, TB-weighted), "
        "the gNB as the sub-network, in ms.",
        kpi_gnb('integrated_dl_delay / 10 AS "Integrated DL delay"'),
        "ms",
        0,
        y,
        decimals=2,
    ),
    ts_panel(
        8,
        "CU-UP PDCP delay (DRB.PdcpSduDelayDl)",
        "pm rollup, SDU-weighted, in ms. Rises under a transport bottleneck.",
        pm_gnb("GNBCUUPFunction", "counters['DRB.PdcpSduDelayDl'] / 10 AS \"PDCP SDU delay DL\""),
        "ms",
        12,
        y,
        decimals=2,
    ),
]
y += 8
panels += [
    ts_panel(
        9,
        "Data energy efficiency (data_energy_efficiency, 28.554 6.7.1)",
        "PDCP SDU volume DL + UL / PEE.Energy, bit/J.",
        kpi_gnb('data_energy_efficiency AS "EE (bit/J)"'),
        "none",
        0,
        y,
    ),
    ts_panel(
        10,
        "gNB power (PEE.AvgPower)",
        "Mean input power of the gNB over the bucket (W).",
        pm_gnb("PEE", "counters['PEE.AvgPower'] AS \"Avg power\""),
        "watt",
        12,
        y,
    ),
]
y += 8
panels.append(
    {
        "id": 102,
        "type": "row",
        "title": "Fault labels",
        "collapsed": False,
        "gridPos": {"h": 1, "w": 24, "x": 0, "y": y},
        "panels": [],
    }
)
y += 1
panels.append(
    {
        "id": 11,
        "type": "stat",
        "title": "active_faults vs labels (whole run)",
        "description": "Rows of fault_label_mismatch for the run: 0 = every record's active_faults "
        "matches the labels exactly (make verify-run checks the same).",
        "gridPos": {"h": 4, "w": 6, "x": 0, "y": y},
        "datasource": DS,
        "targets": [
            {
                "refId": "A",
                "datasource": DS,
                "editorType": "sql",
                "format": 1,
                "queryType": "table",
                "rawSql": "SELECT count() AS mismatches FROM "
                "default.fault_label_mismatch(run_id = '${run}')",
            }
        ],
        "fieldConfig": {
            "defaults": {
                "thresholds": {
                    "mode": "absolute",
                    "steps": [{"color": "green", "value": None}, {"color": "red", "value": 1}],
                },
                "unit": "none",
            },
            "overrides": [],
        },
        "options": {
            "colorMode": "background",
            "graphMode": "none",
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
        },
    }
)
panels.append(
    {
        "id": 12,
        "type": "stat",
        "title": "Labels not ok (in range)",
        "description": "Faults and events in the time range whose label_status is not ok "
        "(open, no_start, bad_end).",
        "gridPos": {"h": 4, "w": 6, "x": 6, "y": y},
        "datasource": DS,
        "targets": [
            {
                "refId": "A",
                "datasource": DS,
                "editorType": "sql",
                "format": 1,
                "queryType": "table",
                "rawSql": "SELECT countIf(label_status != 'ok') AS not_ok FROM "
                "default.fault_periods(run_id = '${run}', from = $__fromTime, "
                "to = $__toTime)",
            }
        ],
        "fieldConfig": {
            "defaults": {
                "thresholds": {
                    "mode": "absolute",
                    "steps": [{"color": "green", "value": None}, {"color": "red", "value": 1}],
                },
                "unit": "none",
            },
            "overrides": [],
        },
        "options": {
            "colorMode": "background",
            "graphMode": "none",
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
        },
    }
)
table_sql = (
    "SELECT fault_id, label_status, type, gnb_id AS gNB,\n"
    "    arrayStringConcat(arrayDistinct(arrayMap(d -> extract(d, 'NRCellDU=(\\\\d+)'),\n"
    "        arrayFilter(d -> d LIKE '%NRCellDU=%', target_dns))), ' ') AS cells,\n"
    "    start_time AS start, end_time AS end, planned_end, truncated, source,\n"
    "    start_labels AS starts, end_labels AS ends, parent_fault_id AS parent\n"
    "FROM default.fault_periods(run_id = '${run}', from = $__fromTime, to = $__toTime)\n"
    "ORDER BY label_status = 'ok', start_time, fault_id"
)
panels.append(
    {
        "id": 13,
        "type": "table",
        "title": "Faults and scenario events in range (fault_periods)",
        "description": "One row per fault / scenario event overlapping the time range, all gNBs. "
        "label_status other than ok is highlighted red and sorted first. cells: NRCellDU "
        "numbers of the targets.",
        "gridPos": {"h": 9, "w": 24, "x": 0, "y": y + 4},
        "datasource": DS,
        "targets": [
            {
                "refId": "A",
                "datasource": DS,
                "editorType": "sql",
                "format": 1,
                "queryType": "table",
                "rawSql": table_sql,
            }
        ],
        "fieldConfig": {
            "defaults": {"custom": {"align": "auto", "cellOptions": {"type": "auto"}}},
            "overrides": [
                {
                    "matcher": {"id": "byName", "options": "label_status"},
                    "properties": [
                        {"id": "custom.cellOptions", "value": {"type": "color-background"}},
                        {
                            "id": "mappings",
                            "value": [
                                {
                                    "type": "value",
                                    "options": {"ok": {"color": "green", "index": 0}},
                                },
                                {
                                    "type": "regex",
                                    "options": {
                                        "pattern": "^(?!ok$).+$",
                                        "result": {"color": "red", "index": 1},
                                    },
                                },
                            ],
                        },
                    ],
                },
                {
                    "matcher": {"id": "byName", "options": "type"},
                    "properties": [
                        {"id": "custom.cellOptions", "value": {"type": "color-text"}},
                        {
                            "id": "mappings",
                            "value": [
                                {
                                    "type": "value",
                                    "options": {
                                        t: {"color": c, "index": i}
                                        for i, (t, _, c) in enumerate(FAULT_COLOURS)
                                    },
                                },
                            ],
                        },
                    ],
                },
                {
                    "matcher": {"id": "byName", "options": "fault_id"},
                    "properties": [{"id": "custom.width", "value": 260}],
                },
                {
                    "matcher": {"id": "byName", "options": "label_status"},
                    "properties": [{"id": "custom.width", "value": 110}],
                },
                {
                    "matcher": {"id": "byName", "options": "cells"},
                    "properties": [{"id": "custom.width", "value": 300}],
                },
                {
                    "matcher": {"id": "byName", "options": "truncated"},
                    "properties": [
                        {
                            "id": "mappings",
                            "value": [
                                {
                                    "type": "value",
                                    "options": {
                                        "0": {"text": "no", "index": 0},
                                        "1": {"text": "yes", "color": "orange", "index": 1},
                                    },
                                }
                            ],
                        },
                        {"id": "custom.cellOptions", "value": {"type": "color-text"}},
                    ],
                },
            ],
        },
        "options": {"showHeader": True, "cellHeight": "sm"},
    }
)

dash = {
    "uid": UID,
    "title": "Faults over KPIs",
    "description": "TS 28.554 KPIs of one cell and its gNB with the fault labels of the run "
    "shaded (one colour per fault type). Pick Run -> gNB -> Cell; the 'Run span' "
    "link sets the time range to the whole run.",
    "tags": ["gnb-kpi-sim", "faults", "kpi"],
    "timezone": "utc",
    "editable": False,
    "graphTooltip": 1,
    "schemaVersion": 39,
    "version": 1,
    "time": {"from": "2026-01-05T08:00:00.000Z", "to": "2026-01-07T08:00:00.000Z"},
    "refresh": "",
    "links": [
        {
            "title": "Run span",
            "type": "link",
            "icon": "dashboard",
            "tooltip": "Set the time range to the selected run (start to last ROP)",
            "url": f"/d/{UID}/faults-over-kpis?${{run:queryparam}}&${{gnb:queryparam}}"
            "&${cell:queryparam}&${res:queryparam}&${scope:queryparam}"
            "&from=${run_from_ms}&to=${run_to_ms}",
            "targetBlank": False,
            "keepTime": False,
            "includeVars": False,
        }
    ],
    "annotations": {"list": annotations},
    "templating": {"list": templating},
    "panels": panels,
}
TEXT = json.dumps(dash, indent=2, ensure_ascii=False) + "\n"

if __name__ == "__main__":
    if "--check" in sys.argv[1:]:
        if not OUT.exists() or OUT.read_text(encoding="utf-8") != TEXT:
            print(f"out of date: {OUT} (run python dashboards/gen_faults_over_kpis.py)")
            sys.exit(1)
    else:
        OUT.write_text(TEXT, encoding="utf-8")
        print(f"wrote {OUT}")
