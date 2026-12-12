import copy
import json
from datetime import UTC as PY_UTC
from datetime import datetime

import pytest

from sim.config import ConfigError, config_hash, load_scenario, parse_scenario
from sim.timeutil import load_zone, local_start_to_utc

from .conftest import REPO_ROOT

CONFIG = REPO_ROOT / "config/scenario-1.v2.json"


@pytest.fixture
def raw() -> dict:
    return json.loads(CONFIG.read_text())


def test_scenario_1_loads() -> None:
    s = load_scenario(CONFIG)
    assert s.run.seed == 42
    assert s.engine.model.ar1_phi == 0.95
    assert sum(cg.count for g in s.gnbs for cg in g.cell_groups) == 150


def test_load_scale_from_config() -> None:
    s = load_scenario(CONFIG)
    scales = {cg.group_id: cg.load_scale for g in s.gnbs for cg in g.cell_groups}
    assert all(0 < v <= 1 for v in scales.values())
    # the small n28 coverage layer carries far less of the persona's demand than n78
    assert scales["sb-coverage"] < scales["sb-residential"]


def test_load_scale_defaults_to_one(raw: dict) -> None:
    del raw["gnbs"][0]["cell_groups"][0]["load_scale"]
    assert parse_scenario(raw).gnbs[0].cell_groups[0].load_scale == 1.0


def test_model_defaults_when_block_missing(raw: dict) -> None:
    del raw["engine"]["model"]
    m = parse_scenario(raw).engine.model
    assert (m.overhead_dl, m.overhead_ul) == (0.14, 0.08)  # TS 38.306 4.1.2, FR1


def test_schema_version_must_be_supported(raw: dict) -> None:
    raw["schema_version"] = "2.0"
    with pytest.raises(ConfigError, match="schema_version"):
        parse_scenario(raw)


def test_idle_prb_floor_defaults_per_carrier(raw: dict) -> None:
    del raw["carriers"]["n28_20"]["idle_prb_floor"]
    assert parse_scenario(raw).carriers["n28_20"].idle_prb_floor == 0.05


@pytest.mark.parametrize(
    ("mutate", "fragment"),
    [
        (lambda d: d["gnbs"][0]["cell_groups"][0].__setitem__("persona", "pirate"), "pirate"),
        (lambda d: d["gnbs"][0]["cell_groups"][0].__setitem__("carrier", "n99"), "n99"),
        (lambda d: d["personas"]["business"]["diurnal_profile"].pop(), "diurnal_profile"),
        (lambda d: d["engine"].__setitem__("typo_key", 1), "typo_key"),
        (lambda d: d["run"].__setitem__("timezone", "Mars/Olympus"), "timezone"),
        (lambda d: d["run"].__setitem__("rop_seconds", 30), "rop_seconds"),
        (lambda d: d["carriers"]["n78_100"].__setitem__("tdd_pattern", None), "tdd_pattern"),
        (lambda d: d["pm"]["phase_v2_core"].__setitem__("enabled", True), "phase_v2_core"),
        (lambda d: d["pm"]["vendor_ext"][0].__setitem__("name", "SinrAvgDb"), "VS."),
        (lambda d: d["gnbs"][1].__setitem__("gnb_id", 1001), "duplicate gnb_id"),
        (lambda d: d["neighbours"].__setitem__("cross_gnb", True), "cross_gnb"),
    ],
)
def test_invalid_configs_fail_fast(raw: dict, mutate, fragment: str) -> None:
    bad = copy.deepcopy(raw)
    mutate(bad)
    with pytest.raises(ConfigError, match="invalid scenario config") as exc:
        parse_scenario(bad)
    assert fragment in str(exc.value)


def test_missing_file_is_clear(tmp_path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_scenario(tmp_path / "nope.json")


def test_start_time_is_local() -> None:
    # 2026-01-05 00:00 in Los Angeles (PST, UTC-8) is 08:00 UTC
    utc = local_start_to_utc(datetime(2026, 1, 5), "America/Los_Angeles")
    assert utc == datetime(2026, 1, 5, 8, tzinfo=PY_UTC)


def test_zones_come_from_tzdata_package() -> None:
    import tzdata

    assert load_zone("America/Los_Angeles").key == "America/Los_Angeles"
    assert tzdata.IANA_VERSION  # the pinned package is importable
    with pytest.raises(ValueError):
        load_zone("../etc/passwd")


def test_config_hash_ignores_formatting_but_not_values(raw: dict) -> None:
    h = config_hash(raw)
    assert len(h) == 64
    reordered = json.loads(json.dumps(raw, indent=4, sort_keys=True))
    assert config_hash(reordered) == h
    raw["run"]["seed"] += 1
    assert config_hash(raw) != h
