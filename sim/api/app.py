"""Control API of the simulator service.

    uvicorn sim.api.app:app --host 0.0.0.0 --port 8000

Commands are published on the Redis control channel (output.redis.control_channel); the runner
in this process subscribes and applies them (sim/runner.py), so other clients can drive the
simulator through the same channel. Responses are 202 with the status after the command was
applied, or 409 if the runner rejected it (e.g. start while a run is active).

On startup the service marks the runs its previous process left running as interrupted
(run_interrupted on sim.run.v1; sim/output/recovery.py) and lists them in the status as
``interrupted_runs``.

Environment: SIM_CONFIG (config/scenario-1.v2.json), SIM_SCHEMAS (.), SIM_VALIDATE (sample),
KAFKA_BOOTSTRAP_SERVERS, REDIS_URL, REDIS_PASSWORD (see sim/run.py).
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, field_validator

from sim.pacing import parse_speed
from sim.runner import Bus, Runner

RUN_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
Speed = Annotated[str, Field(description="speed factor (e.g. 1440) or 'max'")]


def _check_speed(v: str | float | None) -> str | None:
    if v is None:
        return None
    parse_speed(v)  # raises ValueError -> 422
    return str(v)


class StartBody(BaseModel):
    run_id: str | None = Field(None, pattern=RUN_ID_PATTERN)
    mode: Literal["realtime", "accelerated", "backfill"] = "accelerated"
    speed: Speed | None = None
    days: int | None = Field(None, ge=1, le=3660)
    seed: int | None = Field(None, ge=0)
    replay: list[dict[str, Any]] | None = Field(
        None,
        max_length=200_000,
        description="an action log (control_result records): apply its applied requests again "
        "at their effective ROPs instead of reading live requests (ASSUMPTIONS.md A8)",
    )

    _speed = field_validator("speed", mode="before")(_check_speed)


class SpeedBody(BaseModel):
    speed: Speed

    _speed = field_validator("speed", mode="before")(_check_speed)


class SeedBody(BaseModel):
    seed: int = Field(ge=0)


class RunIdBody(BaseModel):
    run_id: str = Field(pattern=RUN_ID_PATTERN)


def create_app(build: Callable[[], tuple[Runner, Bus]] | None = None) -> FastAPI:
    """build() -> (runner, bus); default wiring reads the environment (production)."""
    state: dict[str, Any] = {}

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        runner, bus = (build or build_from_env)()
        state["runner"], state["bus"] = runner, bus
        try:
            yield
        finally:
            runner.shutdown()

    app = FastAPI(title="gnb-kpi-sim control API", version="2", lifespan=lifespan)

    def command(cmd: dict[str, Any]) -> dict[str, Any]:
        runner: Runner = state["runner"]
        before = runner.status.error
        state["bus"].publish(cmd)
        runner_status = runner.status.as_dict()
        err = runner.status.error
        if err and err != before:
            raise HTTPException(status_code=409, detail={"error": err, "status": runner_status})
        shown = {**cmd, "replay": len(cmd["replay"])} if "replay" in cmd else cmd
        return {"accepted": shown, "status": runner_status}

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/status")
    def status() -> dict[str, Any]:
        return state["runner"].status.as_dict()

    @app.post("/v1/start", status_code=202)
    def start(body: StartBody) -> dict[str, Any]:
        return command({"cmd": "start", **body.model_dump(exclude_none=True)})

    @app.post("/v1/stop", status_code=202)
    def stop() -> dict[str, Any]:
        return command({"cmd": "stop"})

    @app.put("/v1/speed", status_code=202)
    def speed(body: SpeedBody) -> dict[str, Any]:
        return command({"cmd": "speed", "speed": body.speed})

    @app.put("/v1/seed", status_code=202)
    def seed(body: SeedBody) -> dict[str, Any]:
        return command({"cmd": "seed", "seed": body.seed})

    @app.put("/v1/run_id", status_code=202)
    def run_id(body: RunIdBody) -> dict[str, Any]:
        return command({"cmd": "run_id", "run_id": body.run_id})

    return app


def build_from_env() -> tuple[Runner, Bus]:
    from sim.config import config_hash, parse_scenario, read_config
    from sim.output import RecordValidator
    from sim.output.recovery import SERVICE_ORIGIN, mark_interrupted
    from sim.output.redis_latest import redis_client
    from sim.run import live_source, make_cache, make_writer, schema_paths
    from sim.runner import RedisBus

    raw = read_config(os.environ.get("SIM_CONFIG", "config/scenario-1.v2.json"))
    scn = parse_scenario(raw)
    schemas = schema_paths(os.environ.get("SIM_SCHEMAS", "."))
    r = scn.output.redis
    client = redis_client(os.environ.get("REDIS_URL", r.url), os.environ.get("REDIS_PASSWORD"))
    client.ping()  # fail fast: the pod restarts until Redis is reachable
    bus = RedisBus(client, r.control_channel, r.status_key)
    # Fails the startup (the pod restarts) while Kafka is unreachable, like Redis above.
    recovery_writer = make_writer("kafka", scn, schemas, origin=SERVICE_ORIGIN)
    try:
        interrupted = mark_interrupted(
            os.environ.get("KAFKA_BOOTSTRAP_SERVERS", scn.output.kafka.bootstrap_servers),
            scn.output.kafka.topics["run"],
            recovery_writer,  # type: ignore[arg-type]
        )
    finally:
        recovery_writer.close()
    runner = Runner(
        scn,
        config_hash(raw),
        bus,
        make_writer=lambda: make_writer("kafka", scn, schemas, origin=SERVICE_ORIGIN),
        make_validator=lambda: RecordValidator(
            schemas["pm"],
            mode=os.environ.get("SIM_VALIDATE", "sample"),  # type: ignore[arg-type]
        ),
        make_cache=lambda: make_cache(scn),
        make_actions=lambda run_id: live_source(scn, run_id),
        interrupted_runs=interrupted,
    )
    return runner, bus


app = create_app()
