"""Simulator service runner: executes control commands from the sim:control channel.

The control API (sim/api/app.py) publishes commands as JSON on the Redis channel
output.redis.control_channel; the runner in the same service subscribes and applies them. Any
other client may publish the same commands. State is mirrored to the Redis hash
output.redis.status_key so other services can read it.

Commands ({"cmd": ...}):
  start   {run_id?, mode?, speed?, days?, seed?, replay?}   run_id/seed default to the values
          set below; replay: an action log (control_result records) to apply again
  stop    {}                                       finish the current ROP, flush, run_stopped
  speed   {speed}                                  accelerated runs only ("max" or a factor)
  seed    {seed}                                   only while no run is active
  run_id  {run_id}                                 only while no run is active
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from sim.actions.sources import ActionSource, ReplaySource
from sim.config.models import Scenario
from sim.output import RecordValidator, RunInfo, Writer, check_run_id
from sim.output.redis_latest import LatestCache
from sim.pacing import Pacer, parse_speed, speed_label
from sim.run import RunRequest, result_sinks, run_simulation

log = logging.getLogger("sim.runner")


class Bus(Protocol):
    def publish(self, command: dict[str, Any]) -> None: ...
    def subscribe(self, handler: Callable[[dict[str, Any]], None]) -> None: ...
    def store_status(self, status: dict[str, Any]) -> None: ...
    def close(self) -> None: ...


class InMemoryBus:
    """Synchronous bus for tests: publish() calls the handler directly."""

    def __init__(self) -> None:
        self._handler: Callable[[dict[str, Any]], None] | None = None
        self.status: dict[str, Any] = {}

    def publish(self, command: dict[str, Any]) -> None:
        if self._handler is not None:
            self._handler(command)

    def subscribe(self, handler: Callable[[dict[str, Any]], None]) -> None:
        self._handler = handler

    def store_status(self, status: dict[str, Any]) -> None:
        self.status = dict(status)

    def close(self) -> None:
        pass


class RedisBus:
    def __init__(self, client: Any, channel: str, status_key: str) -> None:
        self._r = client
        self._channel = channel
        self._status_key = status_key
        self._thread: Any = None

    def publish(self, command: dict[str, Any]) -> None:
        self._r.publish(self._channel, json.dumps(command))

    def subscribe(self, handler: Callable[[dict[str, Any]], None]) -> None:
        pubsub = self._r.pubsub(ignore_subscribe_messages=True)

        def on_message(msg: dict[str, Any]) -> None:
            try:
                handler(json.loads(msg["data"]))
            except Exception:  # noqa: BLE001 - a bad command must not kill the listener
                log.exception("bad control message: %r", msg.get("data"))

        pubsub.subscribe(**{self._channel: on_message})
        self._thread = pubsub.run_in_thread(sleep_time=0.2, daemon=True)

    def store_status(self, status: dict[str, Any]) -> None:
        self._r.hset(self._status_key, mapping={k: str(v) for k, v in status.items()})

    def close(self) -> None:
        if self._thread is not None:
            self._thread.stop()


@dataclass
class Status:
    state: str = "idle"  # idle | running | stopping | completed | stopped | failed
    run_id: str = ""
    mode: str = ""
    speed: str = ""
    seed: int = 0
    days: int = 0
    rops: int = 0
    rows: int = 0
    start_utc: str = ""
    next_run_id: str = ""
    next_seed: int = 0
    error: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        d = {k: v for k, v in self.__dict__.items() if k != "extra"}
        return {**d, **self.extra}


class Runner:
    def __init__(
        self,
        scn: Scenario,
        cfg_hash: str,
        bus: Bus,
        make_writer: Callable[[], Writer],
        make_validator: Callable[[], RecordValidator],
        make_cache: Callable[[], LatestCache | None] = lambda: None,
        default_run_id: str = "live",
        make_actions: Callable[[str], ActionSource | None] = lambda run_id: None,
        interrupted_runs: list[str] | None = None,
    ) -> None:
        """interrupted_runs: runs marked interrupted at startup (sim/output/recovery.py),
        shown in the status until the next start."""
        self._scn = scn
        self._hash = cfg_hash
        self._bus = bus
        self._make_writer = make_writer
        self._make_validator = make_validator
        self._make_cache = make_cache
        self._make_actions = make_actions
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._pacer: Pacer | None = None
        self.status = Status(next_run_id=default_run_id, next_seed=scn.run.seed)
        if interrupted_runs:
            self.status.extra["interrupted_runs"] = list(interrupted_runs)
        bus.subscribe(self.handle)
        self._publish_status()

    # -- state ----------------------------------------------------------------------------------

    @property
    def active(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _publish_status(self) -> None:
        self._bus.store_status(self.status.as_dict())

    def _on_progress(self, info: RunInfo) -> None:
        with self._lock:
            self.status.rops, self.status.rows = info.rops, info.rows
            self._publish_status()

    # -- commands -------------------------------------------------------------------------------

    def handle(self, command: dict[str, Any]) -> None:
        cmd = command.get("cmd")
        with self._lock:
            try:
                if cmd == "start":
                    self._start(command)
                elif cmd == "stop":
                    self._stop_run()
                elif cmd == "speed":
                    self._set_speed(command.get("speed"))
                elif cmd == "seed":
                    self._require_idle("seed")
                    seed = int(command["seed"])
                    if seed < 0:
                        raise ValueError("seed must be >= 0")
                    self.status.next_seed = seed
                elif cmd == "run_id":
                    self._require_idle("run_id")
                    self.status.next_run_id = check_run_id(str(command["run_id"]))
                else:
                    raise ValueError(f"unknown command {cmd!r}")
                if cmd != "start":
                    self.status.error = ""
            except (ValueError, KeyError, TypeError) as err:
                self.status.error = f"{cmd}: {err}"
                log.warning("command rejected: %s", self.status.error)
            self._publish_status()

    def _require_idle(self, what: str) -> None:
        if self.active:
            raise ValueError(f"cannot change {what} while run {self.status.run_id} is active")

    def _start(self, c: dict[str, Any]) -> None:
        self._require_idle("the run")
        run_id = check_run_id(str(c.get("run_id") or self.status.next_run_id))
        seed = int(c["seed"]) if c.get("seed") is not None else self.status.next_seed
        mode = c.get("mode", "accelerated")
        if mode not in ("realtime", "accelerated", "backfill"):
            raise ValueError(f"unknown mode {mode!r}")
        speed = parse_speed(c.get("speed", self._scn.run.speed_factor))
        days = c.get("days")
        days = int(days) if days is not None else None
        if days is None and mode == "backfill":
            raise ValueError("backfill needs days")
        req = RunRequest(run_id=run_id, mode=mode, speed=speed, days=days, seed=seed)
        replay = c.get("replay")
        if replay is not None and not isinstance(replay, list):
            raise ValueError("replay must be a list of control_result records")
        self._pacer = Pacer(mode, speed, self._scn.pm.granularity_sec)
        self._stop = threading.Event()
        self.status = Status(
            state="running",
            run_id=run_id,
            mode=mode,
            speed=speed_label(self._pacer.speed),
            seed=seed,
            days=days or 0,
            next_run_id=self.status.next_run_id,
            next_seed=self.status.next_seed,
        )
        self._thread = threading.Thread(
            target=self._run,
            args=(req, self._pacer, self._stop, replay),
            name=f"run-{run_id}",
            daemon=True,
        )
        self._thread.start()

    def _run(
        self,
        req: RunRequest,
        pacer: Pacer,
        stop: threading.Event,
        replay: list[dict[str, Any]] | None = None,
    ) -> None:
        writer = None
        actions = None
        try:
            writer = self._make_writer()
            # control requests (rapp.action.v1) only in runs that can be paced: a backfill has
            # no rApp in the loop
            if replay is not None:
                actions = ReplaySource.from_results(replay, req.run_id)
                log.info("run %s replays %d applied actions", req.run_id, actions.count)
            elif req.mode != "backfill" and self._scn.actions.enabled:
                actions = self._make_actions(req.run_id)
            # Latest records are written whenever the run is paced; a run started at max speed
            # can be slowed down later (PUT /v1/speed), so it gets the cache too.
            cache = self._make_cache() if req.mode != "backfill" else None
            summary = run_simulation(
                self._scn,
                req,
                cfg_hash=self._hash,
                validator=self._make_validator(),
                writer=writer,
                cache=cache,
                stop=stop,
                pacer=pacer,
                on_progress=self._on_progress,
                actions=actions,
                on_results=result_sinks(writer, None),
            )
            with self._lock:
                self.status.state = summary.status
                self.status.rops, self.status.rows = summary.rops, summary.rows
        except Exception as err:  # noqa: BLE001 - surface any failure in the status
            log.exception("run %s failed", req.run_id)
            with self._lock:
                self.status.state = "failed"
                self.status.error = f"{type(err).__name__}: {err}"
        finally:
            if actions is not None:
                actions.close()
            if writer is not None:
                writer.close()
            with self._lock:
                self._publish_status()

    def _stop_run(self) -> None:
        if not self.active:
            raise ValueError("no active run")
        self.status.state = "stopping"
        self._stop.set()

    def _set_speed(self, value: Any) -> None:
        if not self.active or self._pacer is None:
            raise ValueError("no active run")
        speed = parse_speed(value)
        self._pacer.set_speed(speed, self.status.rops)
        self.status.speed = speed_label(speed)

    def wait(self, timeout: float | None = None) -> None:
        """Wait for the active run to end (tests, shutdown)."""
        if self._thread is not None:
            self._thread.join(timeout)

    def shutdown(self, timeout: float = 30.0) -> None:
        if self.active:
            self._stop.set()
            self.wait(timeout)
        self._bus.close()
