"""Sleeping-cell detection: pure, minute by minute, no I/O.

A sleeping cell reports itself available but carries no traffic, and handovers into it fail.

Signal (a), the cell's own records: a minute is *silent* when CellAvailNRCellDU = 100,
DRB.MeanActiveUeDl = 0 and RRC.ConnEstabAtt = 0. A cell in a planned energy-saving sleep
(VS.EsSleepTime > 0) is not silent: that sleep is an action, not a fault.

Baselines are per cell and hour of the week in the cell's local time zone (from the
topology), so they follow the traffic across a DST change.

Signal (b), the neighbours: failed handovers of the cell's neighbours,
sum over neighbours of (MM.HoExeIntraReq + MM.HoExeInterReq - MM.HoExeIntraSucc -
MM.HoExeInterSucc), summed over the K silent minutes. It is compared with the median and MAD
(scaled by 1.4826) of the earlier non-overlapping K-minute sums of that hour of the week, over
the last `history_weeks` weeks. Signal (b) holds when the sum is above
median + mad_k * max(MAD, mad_floor). The neighbours' failures include handovers to other
targets, which is what the baseline absorbs.

Signal (c), silent while it should be busy: lam = the cell's mean RRC.ConnEstabAtt per minute
in that hour of the week, over the completed hours of the last `history_weeks` weeks (at least
`min_rrc_minutes` minutes). Signal (c) holds when P(no attempt in K minutes) = exp(-lam K) is
below `alpha`. Night silence is burstier than Poisson, hence the small alpha (1e-5, tuned on
the development run p4-90d only).

Episodes: K consecutive silent minutes open an episode and raise `sleeping_cell.detected` at
the K-th minute: "confirmed" when (b) or (c) holds, else "suspected". The baselines need about
one earlier week of that hour, so the first week is "suspected" only. `clear_after`
consecutive non-silent minutes close the episode with `sleeping_cell.cleared`. A minute
without the cell's DU or CU record changes nothing.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo

import numpy as np

MAD_SCALE = 1.4826


@dataclass(frozen=True)
class Params:
    k: int = 5  # silent minutes that open an episode
    clear_after: int = 2  # non-silent minutes that close it
    mad_k: float = 3.0
    mad_floor: float = 1.0  # failures; the MAD of small counts is often 0
    history_weeks: int = 4
    min_windows: int | None = None  # earlier K-minute sums needed; default: one hour's worth
    alpha: float = 1e-5  # signal (c): P(K silent minutes | own mean rate) below this
    min_rrc_minutes: int = 60  # signal (c): baseline minutes needed

    def __post_init__(self) -> None:
        if self.k < 1 or 60 % self.k:
            raise ValueError("k must divide 60")
        if self.clear_after < 1 or self.history_weeks < 1 or self.mad_k <= 0:
            raise ValueError("clear_after, history_weeks and mad_k must be positive")
        if not 0 < self.alpha < 1 or self.min_rrc_minutes < 1:
            raise ValueError("alpha must be in (0, 1) and min_rrc_minutes positive")

    @property
    def windows_per_hour(self) -> int:
        return 60 // self.k

    @property
    def needed_windows(self) -> int:
        return self.min_windows if self.min_windows is not None else self.windows_per_hour


@dataclass(frozen=True)
class Cell:
    cell_id: str
    gnb_id: int
    du_dn: str
    cu_dn: str
    neighbours: tuple[str, ...]
    timezone: str = "UTC"  # IANA name, from the topology

    @property
    def tz(self) -> tzinfo:
        return UTC if self.timezone == "UTC" else ZoneInfo(self.timezone)


@dataclass
class Obs:
    """One cell's values of one minute; None where its DU or CU record is missing."""

    avail: float | None = None
    ue: float | None = None
    es_sleep: float = 0.0
    rrc: float | None = None
    ho_fail: float | None = None  # this cell's own failed handovers (to any target)

    @property
    def complete(self) -> bool:
        return None not in (self.avail, self.ue, self.rrc)

    @property
    def silent(self) -> bool:
        return (
            self.complete
            and self.avail == 100.0
            and self.ue == 0.0
            and self.rrc == 0.0
            and self.es_sleep <= 0.0
        )


@dataclass(frozen=True)
class Event:
    action_type: str  # sleeping_cell.detected | sleeping_cell.cleared
    cell: Cell
    episode_start: datetime
    data_time: datetime
    confidence: str
    evidence: dict[str, float | int | str | bool | None]


@dataclass
class _CellState:
    silent_run: int = 0
    run_start: datetime | None = None
    run_nbr_fail: list[float] = field(default_factory=list)
    episode_start: datetime | None = None
    episode_minutes: int = 0
    confidence: str = ""
    non_silent_run: int = 0
    win_start: int | None = None  # minute index of the K-minute window being summed
    win_sum: float = 0.0
    win_n: int = 0
    history: dict[int, deque] = field(default_factory=dict)  # hour of week -> (start, sum)
    hour_start: int | None = None  # minute index of the local hour being summed (signal c)
    hour_how: int = 0
    hour_rrc: float = 0.0
    hour_n: int = 0
    rrc_history: dict[int, deque] = field(default_factory=dict)  # how -> (start, sum, n)


def minute_index(t: datetime) -> int:
    return int(t.astimezone(UTC).timestamp()) // 60


def hour_of_week(t: datetime, tz: tzinfo = UTC) -> int:
    """Monday 00:00-00:59 is 0, in time zone `tz`."""
    t = t.astimezone(tz)
    return t.weekday() * 24 + t.hour


def local_hour_start(t: datetime, tz: tzinfo) -> int:
    """Minute index of the start of `t`'s local hour (also right for half-hour zones)."""
    return minute_index(t) - t.astimezone(tz).minute


class Detector:
    def __init__(self, cells: list[Cell], params: Params | None = None) -> None:
        self.p = params or Params()
        self.cells = sorted(cells, key=lambda c: c.cell_id)
        known = {c.cell_id for c in self.cells}
        self._nbrs = {c.cell_id: tuple(n for n in c.neighbours if n in known) for c in self.cells}
        self._state = {c.cell_id: _CellState() for c in self.cells}
        self._tz = {c.cell_id: c.tz for c in self.cells}
        self._last: datetime | None = None

    def open_episodes(self) -> dict[str, datetime]:
        return {c: s.episode_start for c, s in self._state.items() if s.episode_start}

    def nbr_failures(self, obs: dict[str, Obs], cell_id: str) -> float | None:
        vals = [obs[n].ho_fail for n in self._nbrs[cell_id] if n in obs]
        vals = [v for v in vals if v is not None]
        return float(sum(vals)) if vals else None

    def baseline(self, cell_id: str, before: datetime) -> tuple[float, float, int] | None:
        """(median, scaled MAD, n) of the earlier K-minute sums of `before`'s hour of week."""
        hist = self._state[cell_id].history.get(hour_of_week(before, self._tz[cell_id]))
        limit = minute_index(before)
        vals = [v for start, v in hist or () if start + self.p.k <= limit]
        if len(vals) < self.p.needed_windows:
            return None
        a = np.asarray(vals, dtype=float)
        med = float(np.median(a))
        return med, float(np.median(np.abs(a - med)) * MAD_SCALE), len(vals)

    def rrc_rate(self, cell_id: str, before: datetime) -> tuple[float, int] | None:
        """(mean RRC attempts per minute, minutes) of the completed earlier hours with
        `before`'s local hour of week; None below min_rrc_minutes."""
        hist = self._state[cell_id].rrc_history.get(hour_of_week(before, self._tz[cell_id]))
        limit = minute_index(before)
        rows = [(v, n) for start, v, n in hist or () if start + 60 <= limit]
        n = sum(r[1] for r in rows)
        if n < self.p.min_rrc_minutes:
            return None
        return sum(r[0] for r in rows) / n, n

    def step(self, t: datetime, obs: dict[str, Obs]) -> list[Event]:
        """Advance one minute (t = begin_time, UTC). Minutes must be given in order."""
        if self._last is not None and t <= self._last:
            raise ValueError(f"minutes out of order: {t} after {self._last}")
        self._last = t
        events = []
        for cell in self.cells:
            nf = self.nbr_failures(obs, cell.cell_id)
            self._add_to_baseline(cell.cell_id, t, nf)
            o = obs.get(cell.cell_id)
            self._add_rrc(cell.cell_id, t, o)
            if o is None or not o.complete:
                continue
            ev = self._advance(cell, t, o, nf)
            if ev is not None:
                events.append(ev)
        return events

    def _add_to_baseline(self, cell_id: str, t: datetime, nf: float | None) -> None:
        s, k, m = self._state[cell_id], self.p.k, minute_index(t)
        start = m - m % k
        if s.win_start != start:
            s.win_start, s.win_sum, s.win_n = start, 0.0, 0
        if nf is not None:
            s.win_sum += nf
            s.win_n += 1
        if m % k == k - 1 and s.win_n == k:
            how = hour_of_week(t, self._tz[cell_id])
            maxlen = self.p.windows_per_hour * self.p.history_weeks
            s.history.setdefault(how, deque(maxlen=maxlen)).append((start, s.win_sum))

    def _add_rrc(self, cell_id: str, t: datetime, o: Obs | None) -> None:
        """Sum the cell's own RRC attempts per local hour; keep the last history_weeks hours
        of each hour of week. An hour enters the history once the next one starts."""
        s, tz = self._state[cell_id], self._tz[cell_id]
        start = local_hour_start(t, tz)
        if s.hour_start != start:
            if s.hour_start is not None and s.hour_n:
                maxlen = self.p.history_weeks
                h = s.rrc_history.setdefault(s.hour_how, deque(maxlen=maxlen))
                h.append((s.hour_start, s.hour_rrc, s.hour_n))
            s.hour_start, s.hour_how, s.hour_rrc, s.hour_n = start, hour_of_week(t, tz), 0.0, 0
        if o is not None and o.rrc is not None:
            s.hour_rrc += o.rrc
            s.hour_n += 1

    def _advance(self, cell: Cell, t: datetime, o: Obs, nf: float | None) -> Event | None:
        s, p = self._state[cell.cell_id], self.p
        if o.silent:
            s.non_silent_run = 0
            if s.silent_run == 0:
                s.run_start, s.run_nbr_fail = t, []
            s.silent_run += 1
            s.run_nbr_fail.append(nf or 0.0)
            if s.episode_start is not None:
                s.episode_minutes += 1
                return None
            if s.silent_run < p.k:
                return None
            return self._detect(cell, t)
        s.silent_run = 0
        if s.episode_start is None:
            return None
        s.non_silent_run += 1
        if s.non_silent_run < p.clear_after:
            return None
        ev = Event(
            "sleeping_cell.cleared",
            cell,
            s.episode_start,
            t,
            s.confidence,
            {
                "silent_minutes": s.episode_minutes,
                "non_silent_minutes": s.non_silent_run,
                "mean_active_ue_dl": o.ue,
                "rrc_conn_estab_att": o.rrc,
                "cell_avail_pct": o.avail,
            },
        )
        s.episode_start, s.episode_minutes, s.non_silent_run, s.confidence = None, 0, 0, ""
        return ev

    def _detect(self, cell: Cell, t: datetime) -> Event:
        s, p = self._state[cell.cell_id], self.p
        assert s.run_start is not None
        x = float(sum(s.run_nbr_fail[-p.k :]))
        base = self.baseline(cell.cell_id, s.run_start)
        if base is None:
            sig_b, med, mad, n, threshold = False, None, None, 0, None
        else:
            med, mad, n = base
            threshold = med + p.mad_k * max(mad, p.mad_floor)
            sig_b = x > threshold
        rate = self.rrc_rate(cell.cell_id, s.run_start)
        lam, lam_n, p_silent = (None, 0, None) if rate is None else (*rate, None)
        if lam is not None:
            p_silent = math.exp(-lam * p.k)
        sig_c = p_silent is not None and p_silent < p.alpha
        s.episode_start, s.episode_minutes = s.run_start, s.silent_run
        s.confidence = "confirmed" if sig_b or sig_c else "suspected"
        return Event(
            "sleeping_cell.detected",
            cell,
            s.run_start,
            t,
            s.confidence,
            {
                "silent_minutes": s.silent_run,
                "mean_active_ue_dl": 0.0,
                "rrc_conn_estab_att": 0,
                "cell_avail_pct": 100.0,
                "nbr_ho_failures": x,
                "nbr_ho_failures_baseline_median": med,
                "nbr_ho_failures_baseline_mad": mad,
                "nbr_ho_failures_threshold": threshold,
                "baseline_windows": n,
                "own_rrc_rate_baseline": lam,
                "own_rrc_baseline_minutes": lam_n,
                "p_silent_k": p_silent,
                "signal_b": sig_b,
                "signal_c": sig_c,
            },
        )


def minutes(start: datetime, end: datetime) -> list[datetime]:
    n = int((end - start).total_seconds() // 60)
    return [start + timedelta(minutes=i) for i in range(n)]
