from sim.config import load_scenario
from sim.tools.gen_sql import KPI_FILE, PARAM_FILTER, ROLLUPS_FILE, _kpi_available, main, render

from .conftest import REPO_ROOT

CONFIG = REPO_ROOT / "config/scenario-1.v2.json"


def test_committed_migrations_match_the_config() -> None:
    assert (
        main(
            ["--config", str(CONFIG), "--out", str(REPO_ROOT / "clickhouse/migrations"), "--check"]
        )
        == 0
    )


def test_rollup_rules() -> None:
    sql = render(load_scenario(CONFIG), "c")[ROLLUPS_FILE]
    assert "'RRC.ConnEstabAtt', toFloat64(sum(src_counters['RRC.ConnEstabAtt']))" in sql
    assert "'RRC.ConnMax', toFloat64(max(src_counters['RRC.ConnMax']))" in sql
    assert "'RRC.ConnMean', avg(src_counters['RRC.ConnMean'])" in sql
    assert "'CARR.WBCQIDist', sumForEach(src_dists['CARR.WBCQIDist'])" in sql
    # UE throughput: volume / time, never an average of per-minute throughputs
    thp = "1000.0 * sum(src_vendor_ext['VS.ThpVolDl']) / sum(src_vendor_ext['VS.ThpTimeDl'])"
    assert thp in sql
    assert "avg(src_counters['DRB.UEThpDl'])" not in sql
    # 4 classes x (15m, 1h), plus the relation views (1m, 15m, 1h)
    assert sql.count("FROM default.pm_1m FINAL") == 11
    # parameterized: run and time filters are applied to pm_1m, under every FINAL read
    assert sql.count(PARAM_FILTER) == 11
    # aggregates read only the renamed inputs, never a column that is also an output alias
    for col in ("counters", "dists", "vendor_ext", "seed", "suspect"):
        assert f"({col}[" not in sql and f"({col})" not in sql


def test_kpis_are_ratios_of_sums_and_pending_ones_are_listed() -> None:
    scn = load_scenario(CONFIG)
    sql = render(scn, "c")[KPI_FILE]
    assert (
        "100.0 * (sumIf(kpi__RRC_ConnEstabSucc, meas_obj_class = 'NRCellCU')) / "
        "nullIf(sumIf(kpi__RRC_ConnEstabAtt, meas_obj_class = 'NRCellCU'), 0)"
        " AS rrc_setup_sr"
    ) in sql
    status = {k.id: _kpi_available(scn, k)[1] for k in scn.pm.derived_kpis_clickhouse}
    assert status["rrc_setup_sr"] == "available"
    for kpi in ("total_drb_accessibility", "drb_retainability", "ho_success_rate"):
        assert status[kpi] == "available" and f"AS {kpi}" in sql  # NRCellCU counters (step 5)
    assert set(status.values()) == {"available"}  # step 8: every configured KPI


def test_terms_bin_share_and_gnb_level_kpis() -> None:
    sql = render(load_scenario(CONFIG), "c")[KPI_FILE]
    du = "meas_obj_class = 'NRCellDU'"
    tb = "kpi__TB_TotNbrDl"
    du_delay = (
        f"sumIf((kpi__DRB_RlcSduDelayDl + kpi__DRB_AirIfDelayDl) * {tb}, {du}) / "
        f"nullIf(sumIf({tb}, {du}), 0)"
    )
    assert f"1.0 * ({du_delay}) AS dl_delay_du" in sql
    # PRBTH1 80 % -> bins 9..10 (1-based), PRBTH2 10 % -> bins 2..10
    dist = "kpi__RRU_PrbTotDlDist"
    assert (
        f"1.0 * sumIf(arraySum(arraySlice({dist}, 9)), {du}) / "
        f"nullIf(sumIf(arraySum(arraySlice({dist}, 2)), {du}), 0) AS high_load_ratio"
    ) in sql
    cuup = "meas_obj_class = 'GNBCUUPFunction'"
    n = "kpi__VS_PdcpSduNbrDl"
    assert (
        f"1.0 * (sumIf(kpi__DRB_PdcpSduDelayDl * {n}, {cuup}) / "
        f"nullIf(sumIf({n}, {cuup}), 0) + {du_delay}) AS integrated_dl_delay"
    ) in sql
    cell_views, gnb_views = sql.split("CREATE OR REPLACE VIEW default.kpi_gnb_15m")
    assert "integrated_dl_delay" not in cell_views.split("kpi_catalog")[0]
    assert "AS data_energy_efficiency" in gnb_views and "AS dl_delay_du" not in gnb_views
    assert gnb_views.count("GROUP BY bucket_start, run_id, gnb_id;") == 2
    assert "countIf(meas_obj_class = 'PEE') AS pee_rops" in gnb_views


def test_weighted_avg_and_per_rop_sql() -> None:
    scn = load_scenario(CONFIG)
    out = render(scn, "c")
    roll, kpi = out[ROLLUPS_FILE], out[KPI_FILE]
    w = "src_counters['RRU.PrbAvailDl']"
    assert (
        f"'RRU.PrbDl', if(sum({w}) > 0, sum(src_counters['RRU.PrbDl'] * {w}) / sum({w}), NULL)"
    ) in roll
    w = "src_counters['TB.TotNbrDl']"
    assert f"sum(src_counters['DRB.AirIfDelayDl'] * {w}) / sum({w}), NULL)" in roll
    assert "nan" not in roll  # undefined rollups are NULL, never NaN
    assert roll.count("'Map(String, Nullable(Float64))') AS counters") == 10  # + 2 relation
    assert (
        "1.0 * (sumIf(kpi__CellAvailNRCellDU, meas_obj_class = 'NRCellDU')) / "
        "nullIf(countIf(meas_obj_class = 'NRCellDU'), 0) AS cell_availability"
    ) in kpi


def test_high_load_thresholds_come_from_the_config() -> None:
    """PRBTH1 / PRBTH2 are config values (bin_share num_min_pct / den_min_pct); the view slices
    RRU.PrbTotDlDist at those bin edges (off-edge values fail config validation, see
    tests/test_config_phase3.py)."""
    import json

    from sim.config import parse_scenario

    raw = json.loads(CONFIG.read_text())
    kpi = next(k for k in raw["pm"]["derived_kpis_clickhouse"] if k["id"] == "high_load_ratio")
    kpi["bin_share"].update(num_min_pct=70, den_min_pct=20)
    sql = render(parse_scenario(raw), "c")[KPI_FILE]
    dist = "kpi__RRU_PrbTotDlDist"
    assert f"sumIf(arraySum(arraySlice({dist}, 8)), meas_obj_class = 'NRCellDU') / " in sql
    assert f"nullIf(sumIf(arraySum(arraySlice({dist}, 3)), meas_obj_class = 'NRCellDU'), 0)" in sql


def test_format_strings_become_sql_concat() -> None:
    from sim.tools.gen_sql import _format_sql

    f = {"gnb_id": "g", "index": "i"}
    assert _format_sql("gnb{gnb_id}-c{index:03d}", f) == (
        "concat('gnb', toString(g), '-c', leftPad(toString(i), 3, '0'))"
    )
    assert _format_sql("{index}", f) == "toString(i)"
    for bad in ("{other}", "{index:>3}", "{index!r}"):
        try:
            _format_sql(bad, f)
        except ValueError:
            continue
        raise AssertionError(bad)


def test_relation_views_and_kpis() -> None:
    scn = load_scenario(CONFIG)
    out = render(scn, "c")
    roll, kpi = out[ROLLUPS_FILE], out[KPI_FILE]
    for v in ("pm_relation_1m", "pm_relation_15m", "pm_relation_1h"):
        assert f"CREATE OR REPLACE VIEW default.{v} AS" in roll
    assert "ARRAY JOIN rel_ldn AS rel_dn, rel_counters AS rel_map" in roll
    assert "'MM.HoExeIntraReq', toFloat64(sum(src_counters['MM.HoExeIntraReq']))" in roll
    # target cell from the config's cell ID format, not a join
    assert "leftPad(toString(target_index), 3, '0')) AS target_cell_id" in roll
    assert (
        "100.0 * (sum(src_counters['MM.HoExeIntraSucc'])) / "
        "nullIf(sum(src_counters['MM.HoExeIntraReq']), 0) AS relation_ho_success_rate"
    ) in kpi
    rel_views = kpi.split("CREATE OR REPLACE VIEW default.kpi_relation_15m")[1]
    assert "GROUP BY bucket_start, run_id, meas_obj_ldn;" in rel_views
    # relation KPIs are not in the cell or gNB views
    cell = kpi.split("CREATE OR REPLACE VIEW default.kpi_relation_15m")[0]
    assert "relation_ho_success_rate" not in cell


def test_relation_views_need_the_cu_dn_format_as_prefix() -> None:
    import json

    import pytest

    from sim.config import parse_scenario

    raw = json.loads(CONFIG.read_text())
    raw["pm"]["dn_format"]["NRCellRelation"] = (
        "ManagedElement=gnb{gnb_id},GNBCUCPFunction=1,NRCellRelation={target_index},X={index}"
    )
    with pytest.raises(ValueError, match="NRCellCU format"):
        render(parse_scenario(raw), "c")


def test_complement_kpi_and_kpi_input_columns() -> None:
    from sim.tools.gen_sql import kpi_input_names

    scn = load_scenario(CONFIG)
    kpi = render(scn, "c")[KPI_FILE]
    assert (
        "100.0 * (1.0 - (sumIf(kpi__DRB_RelActNbr, meas_obj_class = 'NRCellCU')) / "
        "nullIf(sumIf(kpi__DRB_EstabSucc, meas_obj_class = 'NRCellCU'), 0)) AS drb_retained_pct"
    ) in kpi
    names = kpi_input_names(scn)
    assert "MM.HoExeIntraReq" in names and "RRU.PrbTotDlDist" in names
    head, views = kpi.split("CREATE OR REPLACE VIEW", 1)
    assert head.count("ADD COLUMN IF NOT EXISTS kpi__") == len(names)
    assert (
        "ADD COLUMN IF NOT EXISTS kpi__RRU_PrbTotDlDist Array(UInt32) MATERIALIZED "
        "dists['RRU.PrbTotDlDist'] CODEC(ZSTD(1))"
    ) in head
    assert "ADD COLUMN IF NOT EXISTS kpi__VS_ThpVolDl Float64 MATERIALIZED" in head
    for m in ("counters[", "dists[", "vendor_ext["):
        assert m not in views.split("kpi_relation_15m")[0]


def test_relation_and_complement_kpis_are_validated() -> None:
    import json

    import pytest

    from sim.config import ConfigError, parse_scenario

    raw = json.loads(CONFIG.read_text())
    k = next(x for x in raw["pm"]["derived_kpis_clickhouse"] if x["id"] == "drb_retainability")
    k["level"] = "relation"
    scn = parse_scenario(raw)  # valid, but pending: its counters are not relation measurements
    k = next(x for x in scn.pm.derived_kpis_clickhouse if x.id == "drb_retainability")
    assert _kpi_available(scn, k) == (
        False, "pending: not NRCellRelation measurements: DRB.RelActNbr, DRB.SessionTime"
    )  # fmt: skip
    raw = json.loads(CONFIG.read_text())
    del raw["pm"]["phase_v1_ran"]["NRCellRelation"]  # relations off: no relation views or KPIs
    out = render(parse_scenario(raw), "c")
    assert "VIEW default.pm_relation_1m" not in out[ROLLUPS_FILE]
    assert "VIEW default.kpi_relation" not in out[KPI_FILE]
    assert "'relation_ho_success_rate'" in out[KPI_FILE]  # listed in kpi_catalog, as pending
    raw = json.loads(CONFIG.read_text())
    k = next(x for x in raw["pm"]["derived_kpis_clickhouse"] if x["id"] == "dl_delay_du")
    k["complement"] = True
    with pytest.raises(ConfigError, match="need factors"):
        parse_scenario(raw)
