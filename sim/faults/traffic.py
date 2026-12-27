"""Apply scenario events, then faults, to one day of traffic (pure functions).

Order: the crowd multiplier first (it changes what users demand), then the fault effects
(what the network can serve):
- cell_outage and sleeping_cell: the cell's active UEs and offered DL/UL load become 0.
- cell_outage only (spillover): each eligible neighbour (not in outage, not sleeping) is asked for
  an equal part of absorb_share x the outage cell's offered DL load and takes at most its
  headroom = max(0, C_nom x (1 - idle_prb_floor) - own offered DL). C_nom is the neighbour's
  interference-free DL capacity with its own fault SINR drop and transport cap applied (the same
  interference-free view the engine uses for neighbour load, ASSUMPTIONS.md R2; it avoids a
  SINR <-> load loop). The rest is lost. When several outages ask the same neighbour in the same
  minute, its headroom is split pro-rata to their requests (each request x min(1, headroom /
  total requests)), never first-come. Active UEs and UL load move in the same proportion as DL.
  "Absorbed" is offered load handed over to the neighbour; the engine's processor-sharing model
  then decides how much of the neighbour's offered load is served.
Per outage minute: served (0) + absorbed + lost = offered (Spill keeps all three).
- energy-saving sleep (an applied cell_sleep; not a fault, ASSUMPTIONS.md A4): like an outage, but
  the absorbers are the cell's same-carrier neighbours (es_absorbers) and the share asked is
  es_share (actions.es_absorb_share, default 1.0). Its requests share each neighbour's headroom
  pro-rata with the outage requests. A minute that is both outage and sleep is an outage minute.
  Without sleep (es_sleep None) nothing here changes.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

import numpy as np

from sim.faults.apply import DayFaults
from sim.traffic.generate import TrafficDay


@dataclass(frozen=True)
class Spill:
    """Spillover of one outage (kind "outage", fault_id = the fault) or one cell's energy-saving
    sleep (kind "es", fault_id = "es:<cell position>") over day minutes [lo, hi). For "es",
    minutes of [lo, hi) the cell is not asleep have offered = absorbed = lost = 0."""

    fault_id: str
    cell_pos: int
    lo: int
    hi: int
    nbr_pos: tuple[int, ...]
    offered_dl: np.ndarray  # (hi - lo,) outage cell's offered DL after events, Mbit/s
    requested_dl: np.ndarray  # (n_nbrs, hi - lo) asked of each neighbour (0 if not eligible)
    absorbed_dl: np.ndarray  # (n_nbrs, hi - lo) handed over (pro-rata share of headroom)
    lost_dl: np.ndarray  # (hi - lo,)
    offered_ues: np.ndarray
    absorbed_ues: np.ndarray
    lost_ues: np.ndarray
    kind: str = "outage"


def apply_events(t: TrafficDay, mult: np.ndarray) -> TrafficDay:
    """Crowd multiplier on active UEs and offered load (RRC-connected follows active UEs)."""
    if (mult == 1.0).all():
        return t
    return replace(
        t,
        active_ues=t.active_ues * mult,
        offered_dl_mbps=t.offered_dl_mbps * mult,
        offered_ul_mbps=t.offered_ul_mbps * mult,
    )


def apply_faults(
    t: TrafficDay,
    eff: DayFaults,
    neighbours: list[list[int]],
    absorb_share: float,
    capacity_dl: Callable[[int], np.ndarray],
    idle_floor: list[float],
    es_absorbers: list[list[int]] | None = None,
    es_share: float = 1.0,
) -> tuple[TrafficDay, list[Spill]]:
    """capacity_dl(pos): the cell's interference-free DL capacity per minute (fault-adjusted).
    es_absorbers[pos]: the neighbours that take a sleeping cell's load (default: all)."""
    es = eff.es_sleep
    off = eff.outage | eff.sleeping
    if es is not None:
        off = off | es
    if not off.any():
        return t, []
    own_active, own_dl, own_ul = t.active_ues, t.offered_dl_mbps, t.offered_ul_mbps
    active, dl, ul = (np.where(off, 0.0, a) for a in (own_active, own_dl, own_ul))
    n_min = dl.shape[1]
    pos_of = {s.fault_id: i for i, spans in enumerate(eff.cell_spans) for s in spans}

    # 1. requests of every outage, independent of the other outages
    asks: list[tuple[str, int, int, int, list[int], np.ndarray, np.ndarray | None]] = []
    total: dict[int, np.ndarray] = {}
    for f in eff.faults:
        if f.type != "cell_outage":
            continue
        p = pos_of[f.fault_id]
        span = next(s for s in eff.cell_spans[p] if s.fault_id == f.fault_id)
        lo, hi = span.lo, span.hi
        nbrs = list(neighbours[p])
        if nbrs:
            elig = ~off[nbrs, lo:hi]
            per = absorb_share * own_dl[p, lo:hi] / np.maximum(elig.sum(axis=0), 1)
            request = np.where(elig, per, 0.0)
        else:
            request = np.zeros((0, hi - lo))
        for k, j in enumerate(nbrs):
            total.setdefault(j, np.zeros(n_min))[lo:hi] += request[k]
        asks.append((f.fault_id, p, lo, hi, nbrs, request, None))

    # 1b. requests of every sleeping cell (after the outages: a day without sleep is unchanged)
    if es is not None:
        for p in map(int, np.flatnonzero(es.any(axis=1))):
            on = np.flatnonzero(es[p])
            lo, hi = int(on[0]), int(on[-1]) + 1
            asleep = es[p, lo:hi]
            nbrs = list(es_absorbers[p] if es_absorbers is not None else neighbours[p])
            if nbrs:
                elig = ~off[nbrs, lo:hi] & asleep
                per = es_share * own_dl[p, lo:hi] / np.maximum(elig.sum(axis=0), 1)
                request = np.where(elig, per, 0.0)
            else:
                request = np.zeros((0, hi - lo))
            for k, j in enumerate(nbrs):
                total.setdefault(j, np.zeros(n_min))[lo:hi] += request[k]
            asks.append((f"es:{p}", p, lo, hi, nbrs, request, asleep))

    # 2. pro-rata share of each neighbour's headroom
    scale: dict[int, np.ndarray] = {}
    for j, req in total.items():
        headroom = np.maximum(capacity_dl(j) * (1.0 - idle_floor[j]) - dl[j], 0.0)
        scale[j] = np.where(
            req > headroom, np.divide(headroom, req, where=req > 0, out=np.ones(n_min)), 1.0
        )

    # 3. hand the absorbed load over
    spills: list[Spill] = []
    for fault_id, p, lo, hi, nbrs, request, asleep in asks:
        o_dl, o_ues, o_ul = own_dl[p, lo:hi], own_active[p, lo:hi], own_ul[p, lo:hi]
        if asleep is not None:  # sleep: only the sleeping minutes are offered
            o_dl, o_ues, o_ul = (np.where(asleep, a, 0.0) for a in (o_dl, o_ues, o_ul))
        absorbed = (
            np.stack([request[k] * scale[j][lo:hi] for k, j in enumerate(nbrs)])
            if nbrs
            else request
        )
        frac = np.divide(absorbed, o_dl, out=np.zeros_like(absorbed), where=o_dl > 0)
        for k, j in enumerate(nbrs):
            dl[j, lo:hi] += absorbed[k]
            active[j, lo:hi] += frac[k] * o_ues
            ul[j, lo:hi] += frac[k] * o_ul
        abs_ues = frac * o_ues
        spills.append(
            Spill(
                fault_id=fault_id,
                cell_pos=p,
                lo=lo,
                hi=hi,
                nbr_pos=tuple(nbrs),
                offered_dl=o_dl.copy(),
                requested_dl=request,
                absorbed_dl=absorbed,
                lost_dl=o_dl - absorbed.sum(axis=0),
                offered_ues=o_ues.copy(),
                absorbed_ues=abs_ues,
                lost_ues=o_ues - abs_ues.sum(axis=0),
                kind="outage" if asleep is None else "es",
            )
        )
    return replace(t, active_ues=active, offered_dl_mbps=dl, offered_ul_mbps=ul), spills
