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
    assert sql.count("FROM default.pm_1m FINAL") == 8  # 4 classes x (15m, 1h)
    # parameterized: run and time filters are applied to pm_1m, under every FINAL read
    assert sql.count(PARAM_FILTER) == 8
    # aggregates read only the renamed inputs, never a column that is also an output alias
    for col in ("counters", "dists", "vendor_ext", "seed", "suspect"):
        assert f"({col}[" not in sql and f"({col})" not in sql


def test_kpis_are_ratios_of_sums_and_pending_ones_are_listed() -> None:
    scn = load_scenario(CONFIG)
    sql = render(scn, "c")[KPI_FILE]
    assert (
        "100.0 * (sumIf(counters['RRC.ConnEstabSucc'], meas_obj_class = 'NRCellCU')) / "
        "nullIf(sumIf(counters['RRC.ConnEstabAtt'], meas_obj_class = 'NRCellCU'), 0)"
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
    tb = "counters['TB.TotNbrDl']"
    du_delay = (
        f"sumIf((counters['DRB.RlcSduDelayDl'] + counters['DRB.AirIfDelayDl']) * {tb}, {du}) / "
        f"nullIf(sumIf({tb}, {du}), 0)"
    )
    assert f"1.0 * ({du_delay}) AS dl_delay_du" in sql
    # PRBTH1 80 % -> bins 9..10 (1-based), PRBTH2 10 % -> bins 2..10
    dist = "dists['RRU.PrbTotDlDist']"
    assert (
        f"1.0 * sumIf(arraySum(arraySlice({dist}, 9)), {du}) / "
        f"nullIf(sumIf(arraySum(arraySlice({dist}, 2)), {du}), 0) AS high_load_ratio"
    ) in sql
    cuup = "meas_obj_class = 'GNBCUUPFunction'"
    n = "vendor_ext['VS.PdcpSduNbrDl']"
    assert (
        f"1.0 * (sumIf(counters['DRB.PdcpSduDelayDl'] * {n}, {cuup}) / "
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
    assert roll.count("'Map(String, Nullable(Float64))') AS counters") == 8
    assert (
        "1.0 * (sumIf(counters['CellAvailNRCellDU'], meas_obj_class = 'NRCellDU')) / "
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
    dist = "dists['RRU.PrbTotDlDist']"
    assert f"sumIf(arraySum(arraySlice({dist}, 8)), meas_obj_class = 'NRCellDU') / " in sql
    assert f"nullIf(sumIf(arraySum(arraySlice({dist}, 3)), meas_obj_class = 'NRCellDU'), 0)" in sql
