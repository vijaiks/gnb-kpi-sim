"""Energy-saving policy: which capacity cells sleep at night and when they wake (pure, no I/O).

Input: the NRCellDU PM records of each minute, in time order (minutes may be missing), and the
simulator's control results. Output: cell_sleep / cell_wake requests. Every rule reads only PM
values an operator has: DL PRB use (RRU.PrbUsedDl / RRU.PrbAvailDl), CellAvailNRCellDU,
VS.EsSleepTime and VS.SinrAvgDb. Never the fault labels; a rejected request only makes the
rApp wait.

Sleep (checked every eval_every_min minutes, local time in [sleep_start_hour, sleep_end_hour)):
  - the cell is on a capacity carrier (n78), awake for at least min_awake_min, no request open,
    not waiting after a rejection;
  - its own load is low: mean DL PRB of the last window_min minutes <= prb_sleep and its busiest
    minute <= prb_sleep_peak; and, once a week of history exists, the cell's mean DL PRB in
    the next local hour of the week <= prb_sleep;
  - at least min_absorbers of its same-carrier neighbours are awake, and their mean SINR
    (VS.SinrAvgDb over the window) is at most max_sinr_drop_db below the cell's own, so its UEs
    do not move to clearly worse radio conditions;
  - each absorber stays at or below plan_ceiling with its share of the load: busiest minute of
    the window + what this round already gave it + (mean PRB - floor) / awake absorbers x the
    capacity ratio log2(1 + SINR_cell) / log2(1 + SINR_absorber) (a worse absorber needs more
    PRBs for the same traffic);
  - a sleeping neighbour keeps at least min_absorbers awake absorbers without this cell;
  - at most max_share of the gNB's capacity cells asleep or asked to sleep.
  Cells are taken in order of load (lowest first), with the load given to each absorber added
  up within the round.
Wake:
  - any minute: an awake same-carrier neighbour of a sleeping cell at or above prb_wake DL PRB
    (neighbour_load_high; also within min_sleep_min);
  - at an evaluation minute, after min_sleep_min: local time outside the sleep hours
    [sleep_start_hour, wake_hour) (window_end), or the next hour's mean DL PRB of the cell
    above prb_sleep (load_rising).
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

MINUTE = timedelta(minutes=1)


@dataclass(frozen=True)
class Params:
    carriers: tuple[str, ...] = ("n78_100",)  # capacity layer: may sleep; others never do
    sleep_start_hour: int = 0  # new sleeps from 00:00 local ...
    sleep_end_hour: int = 5  # ... until 05:00
    wake_hour: int = 6  # every sleeping cell is woken from 06:00
    prb_sleep: float = 15.0  # % mean DL PRB of the window (and next-hour baseline), at most
    prb_sleep_peak: float = 25.0  # % busiest minute of the window, at most
    plan_ceiling: float = 50.0  # % an absorber may reach with the load it is given
    prb_wake: float = 60.0  # % one minute of an absorber at or above this wakes its sleepers
    floor: float = 5.0  # % idle PRB use (common channels): load = PRB - floor
    min_absorbers: int = 3
    max_share: float = 0.6  # of a gNB's capacity cells asleep or asked to sleep
    min_sleep_min: int = 30
    min_awake_min: int = 60
    backoff_min: int = 60  # after a rejected request
    pending_timeout_min: int = 30  # a request without result or PM evidence is dropped
    eval_every_min: int = 15
    window_min: int = 15
    history_min_minutes: int = 30  # awake minutes in an hour of the week for its baseline
    max_sinr_drop_db: float = 2.0  # absorbers' mean SINR at most this far below the cell's


@dataclass(frozen=True)
class Cell:
    cell_id: str
    gnb_id: int
    du_dn: str
    carrier: str
    neighbours: tuple[str, ...]
    timezone: str


@dataclass(frozen=True)
class Request:
    cell: Cell
    action_type: str  # cell_sleep | cell_wake
    data_time: datetime
    episode_start: datetime
    reason: str
    evidence: dict[str, Any]


@dataclass
class _Pending:
    action_type: str
    sent: datetime
    action_id: str | None = None


@dataclass
class _State:
    asleep: bool = False
    since: datetime | None = None  # last applied change
    episode_start: datetime | None = None
    pending: _Pending | None = None
    backoff_until: datetime | None = None
    recent: deque = field(default_factory=deque)  # (t, prb) of awake minutes in the window
    sinr: deque = field(default_factory=deque)  # (t, VS.SinrAvgDb) of awake minutes
    how_sum: dict[int, float] = field(default_factory=dict)
    how_n: dict[int, int] = field(default_factory=dict)


def prb_of(rec: dict[str, Any]) -> float | None:
    m = rec.get("measurements", {})
    avail = m.get("RRU.PrbAvailDl")
    if not avail or m.get("CellAvailNRCellDU", 100) == 0:
        return None
    return 100.0 * m.get("RRU.PrbUsedDl", 0.0) / avail


def sinr_of(rec: dict[str, Any]) -> float | None:
    v = rec.get("vendor_ext", {}).get("VS.SinrAvgDb")
    return None if v is None else float(v)


def capacity_ratio(sinr_from_db: float, sinr_to_db: float) -> float:
    """PRBs the same traffic needs on the second cell per PRB on the first (Shannon)."""
    se = lambda db: math.log2(1.0 + 10.0 ** (db / 10.0))  # noqa: E731
    return se(sinr_from_db) / max(se(sinr_to_db), 1e-6)


def es_sleep(rec: dict[str, Any]) -> bool:
    return float(rec.get("vendor_ext", {}).get("VS.EsSleepTime", 0.0)) > 0


class Policy:
    def __init__(self, cells: list[Cell], params: Params | None = None) -> None:
        self.p = params or Params()
        self.cells = {c.cell_id: c for c in sorted(cells, key=lambda c: c.cell_id)}
        self.by_dn = {c.du_dn: c for c in self.cells.values()}
        self.eligible = {c.cell_id for c in self.cells.values() if c.carrier in self.p.carriers}
        self.absorbers = {
            c.cell_id: tuple(
                n for n in c.neighbours if n in self.cells and self.cells[n].carrier == c.carrier
            )
            for c in self.cells.values()
        }
        self.sleepers_of: dict[str, list[str]] = {c: [] for c in self.cells}
        for c, nbrs in self.absorbers.items():
            for n in nbrs:
                self.sleepers_of[n].append(c)
        self.s = {c: _State() for c in self.cells}
        self._tz = {c.cell_id: ZoneInfo(c.timezone) for c in self.cells.values()}
        self.last_prb: dict[str, float | None] = {}

    # -- state ----------------------------------------------------------------------------------

    def asleep(self, cell_id: str) -> bool:
        return self.s[cell_id].asleep

    def sleeping(self) -> list[str]:
        return [c for c, st in self.s.items() if st.asleep]

    def _applied(self, cell_id: str, action_type: str, t: datetime) -> None:
        st = self.s[cell_id]
        st.asleep = action_type == "cell_sleep"
        st.since = t
        st.pending = None
        if not st.asleep:
            st.recent.clear()  # its own load is back: start a new window

    def on_sent(self, req: Request, action_id: str) -> None:
        self.s[req.cell.cell_id].pending = _Pending(req.action_type, req.data_time, action_id)

    def on_result(self, rec: dict[str, Any]) -> None:
        """A control_result of this rApp (any order; repeats are harmless)."""
        cell = self.by_dn.get(rec["target_dn"])
        if cell is None:
            return
        st = self.s[cell.cell_id]
        pend = st.pending
        if pend is None or pend.action_id != rec["action_id"]:
            return
        if rec["status"] == "applied":
            t = datetime.fromisoformat(rec["effective_rop"].replace("Z", "+00:00"))
            self._applied(cell.cell_id, rec["action_type"], t)
        else:
            st.pending = None
            if rec["reject_reason"] == "already_asleep":
                st.asleep = True
            elif rec["reject_reason"] == "not_asleep":
                st.asleep = False
            st.backoff_until = pend.sent + timedelta(minutes=self.p.backoff_min)

    # -- one minute -----------------------------------------------------------------------------

    def step(self, t: datetime, records: list[dict[str, Any]]) -> list[Request]:
        """NRCellDU records of minute t (begin_time t) -> requests to send now."""
        self._ingest(t, records)
        out = self._emergency_wakes(t)
        if t.minute % self.p.eval_every_min == 0:  # quarter-hours (whole-hour time zones)
            out += self._scheduled_wakes(t)
            out += self._sleeps(t)
        for r in out:
            self.s[r.cell.cell_id].pending = _Pending(r.action_type, t)
        return out

    def _ingest(self, t: datetime, records: list[dict[str, Any]]) -> None:
        p = self.p
        for rec in records:
            cell = self.by_dn.get(rec.get("meas_obj_ldn", ""))
            if cell is None:
                continue
            c = cell.cell_id
            st = self.s[c]
            prb = prb_of(rec)
            self.last_prb[c] = prb
            # PM evidence of a pending change (faster than the control result)
            if st.pending is not None:
                if st.pending.action_type == "cell_sleep" and es_sleep(rec):
                    self._applied(c, "cell_sleep", t)
                elif st.pending.action_type == "cell_wake" and prb is not None:
                    self._applied(c, "cell_wake", t)
                elif t - st.pending.sent > timedelta(minutes=p.pending_timeout_min):
                    st.pending = None
            for q in (st.recent, st.sinr):
                while q and q[0][0] <= t - timedelta(minutes=p.window_min):
                    q.popleft()
            if prb is None or st.asleep:
                continue
            st.recent.append((t, prb))
            if (snr := sinr_of(rec)) is not None:
                st.sinr.append((t, snr))
            how = self._how(c, t)
            st.how_sum[how] = st.how_sum.get(how, 0.0) + prb
            st.how_n[how] = st.how_n.get(how, 0) + 1

    def _how(self, c: str, t: datetime) -> int:
        lt = t.astimezone(self._tz[c])
        return lt.weekday() * 24 + lt.hour

    def _mean_sinr(self, c: str) -> float | None:
        q = self.s[c].sinr
        return sum(x for _, x in q) / len(q) if q else None

    def baseline_next_hour(self, c: str, t: datetime) -> float | None:
        st = self.s[c]
        how = self._how(c, t + timedelta(hours=1))
        n = st.how_n.get(how, 0)
        if n < self.p.history_min_minutes:
            return None
        return st.how_sum[how] / n

    def _local_hour(self, c: str, t: datetime) -> int:
        return t.astimezone(self._tz[c]).hour

    def _free(self, c: str, t: datetime) -> bool:
        st = self.s[c]
        return st.pending is None and (st.backoff_until is None or t >= st.backoff_until)

    def _wake(self, c: str, t: datetime, reason: str, evidence: dict[str, Any]) -> Request:
        st = self.s[c]
        start = st.episode_start or t
        return Request(self.cells[c], "cell_wake", t, start, reason, evidence)

    def _emergency_wakes(self, t: datetime) -> list[Request]:
        out: list[Request] = []
        woken: set[str] = set()
        for j, prb in sorted(self.last_prb.items()):
            if prb is None or prb < self.p.prb_wake or self.s[j].asleep:
                continue
            for c in self.sleepers_of.get(j, []):
                if c in woken or not self.s[c].asleep or not self._free(c, t):
                    continue
                woken.add(c)
                ev = {"neighbour_cell_id": j, "neighbour_dl_prb_pct": round(prb, 2)}
                out.append(self._wake(c, t, "neighbour_load_high", ev))
        return out

    def _scheduled_wakes(self, t: datetime) -> list[Request]:
        p, out = self.p, []
        for c in self.sleeping():
            st = self.s[c]
            if not self._free(c, t):
                continue
            if st.since is not None and t - st.since < timedelta(minutes=p.min_sleep_min):
                continue
            hour = self._local_hour(c, t)
            base = self.baseline_next_hour(c, t)
            if not p.sleep_start_hour <= hour < p.wake_hour:
                out.append(self._wake(c, t, "window_end", {"local_hour": hour}))
            elif base is not None and base > p.prb_sleep:
                ev = {"baseline_next_hour_dl_prb_pct": round(base, 2)}
                out.append(self._wake(c, t, "load_rising", ev))
        return out

    def _sleeps(self, t: datetime) -> list[Request]:
        p = self.p
        cands = []
        for c in sorted(self.eligible):
            st = self.s[c]
            if st.asleep or not self._free(c, t):
                continue
            if not p.sleep_start_hour <= self._local_hour(c, t) < p.sleep_end_hour:
                continue
            if st.since is not None and t - st.since < timedelta(minutes=p.min_awake_min):
                continue
            prbs = [x for _, x in st.recent]
            if len(prbs) < 0.8 * p.window_min:
                continue
            mean, peak = sum(prbs) / len(prbs), max(prbs)
            base = self.baseline_next_hour(c, t)
            if mean > p.prb_sleep or peak > p.prb_sleep_peak:
                continue
            if base is not None and base > p.prb_sleep:
                continue
            cands.append((mean, c, peak, base))
        planned: dict[str, float] = {}
        going: set[str] = {c for c, st in self.s.items() if st.asleep}
        going |= {
            c
            for c, st in self.s.items()
            if st.pending is not None and st.pending.action_type == "cell_sleep"
        }
        per_gnb: dict[int, int] = {}
        for c in going:
            per_gnb[self.cells[c].gnb_id] = per_gnb.get(self.cells[c].gnb_id, 0) + 1
        n_gnb: dict[int, int] = {}
        for c in self.eligible:
            n_gnb[self.cells[c].gnb_id] = n_gnb.get(self.cells[c].gnb_id, 0) + 1
        out: list[Request] = []
        for mean, c, peak, base in sorted(cands):
            cell = self.cells[c]
            if per_gnb.get(cell.gnb_id, 0) + 1 > p.max_share * n_gnb[cell.gnb_id]:
                continue
            awake = [
                j
                for j in self.absorbers[c]
                if j not in going and self.last_prb.get(j) is not None  # in service
            ]
            if len(awake) < p.min_absorbers:
                continue
            own_sinr = self._mean_sinr(c)
            sinrs = {j: self._mean_sinr(j) for j in awake}
            if own_sinr is None or any(v is None for v in sinrs.values()):
                continue
            nbr_sinr = sum(sinrs.values()) / len(sinrs)  # type: ignore[arg-type]
            if own_sinr - nbr_sinr > p.max_sinr_drop_db:
                continue
            load = max(mean - p.floor, 0.0) / len(awake)
            shares = {j: load * capacity_ratio(own_sinr, sinrs[j]) for j in awake}  # type: ignore[arg-type]
            preds = {}
            for j in awake:
                recent = [x for _, x in self.s[j].recent]
                if not recent:
                    preds = None
                    break
                preds[j] = max(recent) + planned.get(j, 0.0) + shares[j]
            if preds is None or max(preds.values()) > p.plan_ceiling:
                continue
            # a sleeping neighbour must keep enough absorbers without this cell
            if any(
                len([k for k in self.absorbers[s] if k not in going and k != c]) < p.min_absorbers
                for s in self.sleepers_of[c]
                if s in going
            ):
                continue
            for j in awake:
                planned[j] = planned.get(j, 0.0) + shares[j]
            going.add(c)
            per_gnb[cell.gnb_id] = per_gnb.get(cell.gnb_id, 0) + 1
            self.s[c].episode_start = t
            ev = {
                "own_dl_prb_mean_pct": round(mean, 2),
                "own_dl_prb_peak_pct": round(peak, 2),
                "baseline_next_hour_dl_prb_pct": None if base is None else round(base, 2),
                "absorbers": len(awake),
                "own_sinr_db": round(own_sinr, 2),
                "absorbers_sinr_db": round(nbr_sinr, 2),
                "max_absorber_planned_pct": round(max(preds.values()), 2),
                "gnb_cells_asleep_or_asked": per_gnb[cell.gnb_id],
            }
            out.append(Request(cell, "cell_sleep", t, t, "night_low_load", ev))
        return out
