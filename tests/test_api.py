"""Control API + runner over an in-memory bus (no Redis, no Kafka)."""

import time

import pytest
from fastapi.testclient import TestClient

from sim.api.app import create_app
from sim.config import config_hash, load_scenario, read_config
from sim.output import NullWriter, RecordValidator
from sim.output.redis_latest import LatestCache
from sim.run import schema_paths
from sim.runner import InMemoryBus, Runner

from .conftest import REPO_ROOT

CONFIG = REPO_ROOT / "config/scenario-1.v2.json"


@pytest.fixture()
def api():
    scn = load_scenario(CONFIG)
    bus = InMemoryBus()
    writers: list[NullWriter] = []

    def make_writer():
        writers.append(NullWriter())
        return writers[-1]

    runner = Runner(
        scn,
        config_hash(read_config(CONFIG)),
        bus,
        make_writer=make_writer,
        make_validator=lambda: RecordValidator(schema_paths(REPO_ROOT)["pm"], mode="off"),
    )
    app = create_app(lambda: (runner, bus))
    with TestClient(app) as client:
        yield client, runner, bus, writers


def wait_state(runner, states, timeout=60.0):
    end = time.monotonic() + timeout
    while runner.status.state not in states:
        assert time.monotonic() < end, runner.status
        time.sleep(0.05)


@pytest.mark.slow  # a full day through the control API
def test_start_max_speed_run_completes(api) -> None:
    client, runner, bus, writers = api
    r = client.post(
        "/v1/start", json={"run_id": "api-1", "mode": "accelerated", "speed": "max", "days": 1}
    )
    assert r.status_code == 202 and r.json()["status"]["state"] == "running"
    runner.wait(120)
    s = client.get("/v1/status").json()
    assert s["state"] == "completed" and s["rops"] == 1440 and s["rows"] == 440_640
    assert [i.status for i in writers[0].runs] == ["running", "completed"]
    assert bus.status["state"] == "completed"  # mirrored to the status hash


def test_second_start_conflicts_and_stop_ends_run(api) -> None:
    client, runner, _, writers = api
    r = client.post("/v1/start", json={"run_id": "api-2", "mode": "accelerated", "speed": "1"})
    assert r.status_code == 202
    assert client.post("/v1/start", json={"run_id": "api-3"}).status_code == 409
    assert client.put("/v1/seed", json={"seed": 7}).status_code == 409  # only while idle
    assert client.put("/v1/speed", json={"speed": "120"}).json()["status"]["speed"] == "120"
    assert client.post("/v1/stop").status_code == 202
    runner.wait(30)
    assert runner.status.state == "stopped"
    assert writers[0].runs[-1].status == "stopped"


@pytest.mark.slow  # a full day through the control API
def test_seed_and_run_id_apply_to_next_start(api) -> None:
    client, runner, _, writers = api
    assert client.put("/v1/seed", json={"seed": 7}).status_code == 202
    assert client.put("/v1/run_id", json={"run_id": "next-run"}).status_code == 202
    client.post("/v1/start", json={"mode": "accelerated", "speed": "max", "days": 1})
    runner.wait(120)
    first = writers[0].runs[0]
    assert (first.run_id, first.seed) == ("next-run", 7)


def test_validation_errors(api) -> None:
    client, *_ = api
    assert client.post("/v1/start", json={"run_id": "bad id"}).status_code == 422
    assert client.put("/v1/speed", json={"speed": "fast"}).status_code == 422
    assert client.post("/v1/stop").status_code == 409  # nothing running


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    def pipeline(self, transaction: bool = False):
        return self

    def set(self, key: str, value: str, ex: int) -> None:
        self.store[key] = value

    def execute(self) -> None:
        pass


def test_run_started_at_max_speed_writes_latest_once_paced() -> None:
    """Decision 4 (Phase 4): /v1/pm/latest works in paced accelerated runs, also when the run
    started at max speed and was slowed down through the control API."""
    scn = load_scenario(CONFIG)
    bus = InMemoryBus()
    caches: list[LatestCache] = []

    def make_cache():
        caches.append(LatestCache(_FakeRedis(), scn.output.redis.latest_kpi_key, 120))
        return caches[-1]

    runner = Runner(
        scn,
        config_hash(read_config(CONFIG)),
        bus,
        make_writer=NullWriter,
        make_validator=lambda: RecordValidator(schema_paths(REPO_ROOT)["pm"], mode="off"),
        make_cache=make_cache,
    )
    with TestClient(create_app(lambda: (runner, bus))) as client:
        start = {"run_id": "latest-1", "mode": "accelerated", "speed": "max"}
        assert client.post("/v1/start", json=start).status_code == 202
        assert client.put("/v1/speed", json={"speed": "6000"}).status_code == 202
        end = time.monotonic() + 60
        while not (caches and caches[0].writes):
            assert time.monotonic() < end, "no latest record written after the speed change"
            time.sleep(0.05)
        client.post("/v1/stop")
        runner.wait(30)
    assert len(caches) == 1 and caches[0].writes % 306 == 0
