# rApps

rApps live in `rapps/`, one folder each, plus `rapps/common/` for the shared code:

- `client.py`: the data API client.
- `actions.py`: the `rapp.action.v1` records and where they are written.

Two rules hold for every rApp:

- **Data only through the data API.** No ClickHouse, Redis or simulator imports; an import
  check in `tests/test_rapps_no_labels.py` enforces it.
- **No fault labels.** The client has no method for `/v1/faults` and refuses any path outside
  `/v1/datatypes`, `/v1/runs`, `/v1/topology`, `/v1/pm` and `/v1/kpi`. PM records from the API
  never carry `active_faults`. The labels exist to score rApps (`make score-rapp`, next step).

rApps write only `rapp.action.v1` records (`schemas/rapp-action.schema.json`), validated before
they are sent. Ids are deterministic, so a replay produces the same ids.

## Sleeping-cell rApp (`rapps/sleeping_cell`)

**On a held-out run (seed 44): 89% of sleeping cells confirmed within 4 minutes, at 81% precision (0.44 false confirmations per 1,000 cell-days).**

**Only `confirmed` is an alarm.** `suspected` is a watch list: it catches every fault but
carries about 40 false alerts per 1,000 cell-days (p4-90d-s44), nearly all quiet nights.

A sleeping cell reports itself up, but carries no traffic, and handovers into it fail.

**Signal (a), the cell itself.** A minute is *silent* when all of these hold:

- `CellAvailNRCellDU` = 100;
- `DRB.MeanActiveUeDl` = 0;
- `RRC.ConnEstabAtt` = 0.

A cell in a planned energy-saving sleep (`VS.EsSleepTime` > 0) is not silent.

**Baselines are in the cell's local time.** Signals (b) and (c) compare the episode with the
same cell and hour of the week in the cell's time zone, from `/v1/topology` (`timezone`).
Traffic follows local time, so a UTC baseline would be one hour off for weeks after a DST
change (the 90-day runs cross 2026-03-08). The rApp refuses cells without a time zone; for
topology published before topology schema version 3, run `make topology-republish RUN_ID=...`.

**Signal (b), its neighbours.** These are the failed handovers of the cell's neighbours:
`MM.HoExeIntraReq + MM.HoExeInterReq − MM.HoExeIntraSucc − MM.HoExeInterSucc`, summed over the
neighbours and over the K silent minutes. The baseline is the median and MAD (× 1.4826) of
the earlier non-overlapping K-minute sums of that hour of the week, over the last 4 weeks.
Signal (b) holds when the sum is above median + 3 × max(MAD, 1).

**Signal (c), silent while it should be busy** (from rApp version 0.2.1). λ is the cell's mean
`RRC.ConnEstabAtt` per minute in that hour of the week, over the completed hours of the last 4
weeks (at least 60 minutes). Signal (c) holds when the probability of K minutes without an
attempt, e^(−λK), is below α = 1e-5; with K = 5 that is λ above 2.30 attempts a minute.
Night silence is burstier than Poisson, so a textbook α = 1e-3 (λ above 1.38) confirms many
quiet-night runs: 38 of 295 on p4-90d.

**Episodes.**

- K = 5 silent minutes in a row open an episode. At the 5th minute the rApp sends
  `sleeping_cell.detected`:
  - `confirmed` when signal (b) or (c) holds; the alert then recommends `cell_restart`;
  - `suspected` otherwise.
- The baselines need one earlier week of that hour, so during a run's first week alerts are
  `suspected` only.
- Two non-silent minutes in a row close the episode with `sleeping_cell.cleared`.
- A minute without the cell's DU or CU record changes nothing.
- Both alerts carry the same `episode_id`. The `evidence` field holds the values behind the
  decision, including `signal_b`, `signal_c`, `own_rrc_rate_baseline` and `p_silent_k`.

Parameters: `--k`, `--clear-after`, `--mad-k`, `--mad-floor`, `--history-weeks` and `--alpha`.

### Run it

```bash
make rapp-sleeping-cell RUN_ID=p4-90d     # Job in namespace data; alerts to rapp.action.v1 -> rapp_actions
make rapp-sleeping-cell RUN_ID=p4-90d RAPP_OUTPUT=jsonl   # alerts in the Job log only
make rapp-actions-drop RUN_ID=p4-90d     # before replaying the SAME rApp version with other settings
```

Action ids include the rApp version (rapp.action.v1 schema version 2), and `rapp_actions` is
keyed by rApp and version, so a new version replayed on a run keeps its own records next to
the old ones. `make score-rapp ... RAPP_VERSION=0.2.1` picks one (required when a run has
several). Records written before schema version 2 keep their ids, which were computed without
the version. A replay of the same version with other settings makes the same ids, and the
first record of an id wins, so drop that version's records first.

```bash
uv run python -m rapps.sleeping_cell --api http://localhost:8080 --run-id p4-90d --out alerts.jsonl
```

Replay reads the run one hour per `/v1/pm` query, fetching the next hour while it processes
the current one, and steps the detector minute by minute.

### What the signals see in p4-90d

These numbers come from `pm_1m` of the reference run (seed 42, 90 days, 150 cells), with the
labels used only to measure.

- **Signal (a) alone is not specific.** Low-traffic cells are often silent at night. Cell-minutes
  that carry no label but are silent: 124,548. Silent and labelled: 13,395.
- **Silent runs of 5 minutes or more:**
  - 36 overlap the 36 `sleeping_cell` faults, one each, averaging about 6 hours;
  - 295 do not. These are 5 to 11 minutes long, start between 01:00 and 05:00 local time, and
    are mostly rural cells.
- **Signal (b) on those runs**, with the defaults (3 × MAD, floor 1): it holds for 18 of the 36
  faults when every earlier week counts, and for none of the 295 quiet-night runs. For 3 faults
  in the first week there is no baseline yet. For the rest, too few handovers were attempted
  toward the cell in its first 5 minutes to stand out.

**Replay of p4-90d** (all 2,160 hours, 29 minutes through the data API, defaults):

| | Alerts | Match a sleeping-cell fault | Do not |
|---|---|---|---|
| `detected`, `confirmed` | 17 | 17 | 0 |
| `detected`, `suspected` | 314 | 19 | 295 |

All 36 faults are detected. The rApp keeps 4 weeks of history, so it confirms 17 rather than
18. `confirmed` alerts are precise and catch about half of the faults. `suspected` alerts
catch the rest but bring 295 night-time false alarms, about 22 per 1,000 cell-days.

## Scoring (`scoring/`)

The scorer compares an rApp's alerts with the fault labels of a run. It is not an rApp: it
reads `/v1/faults` (so the data API must have evaluation on) and `/v1/actions`, and `rapps/`
may not import it.

```bash
make score-rapp RUN_ID=p4-90d LABEL=development   # runs in the data API pod
make score-rapp RUN_ID=p4-90d-s43 LABEL=blind JSON=1   # JSON=1 also prints the report as JSON
uv run python -m scoring.sleeping_cell --api http://localhost:8080 --run-id p4-90d --json score.json
```

Definitions:

- A `detected` alert is **true** when a `sleeping_cell` fault on the same NRCellDU is active at
  its `data_time`. Otherwise it is a **false alarm**.
- A fault matched by several alerts (its silence was interrupted) is detected once. The extra
  true alerts are **duplicates**.
- Each episode has one `detected` alert, either `confirmed` or `suspected`. The report scores
  the confirmed alerts, the suspected alerts, and all of them (`any`), each on its own.
- Precision = true alerts / alerts. Recall = faults detected / faults.
- False alarms per 1,000 cell-days use the NRCellDU count × run days.
- **Detection delay** = first true alert − fault start, in minutes. With K = 5 it is at
  least 4: the alert carries the time of the 5th silent minute.
- **Clearing delay** = the `cleared` alert of the fault's last true episode − fault end. It is
  negative when the episode closed before the fault ended. Episodes still open at run end
  are counted, not timed.

### Development and blind scores (rApp 0.2.0: signals a and b, UTC baselines)

All parameters were chosen on **p4-90d** (seed 42), so its numbers are *development*
numbers. **p4-90d-s43** is the same scenario and settings with seed 43, generated after the
settings were fixed. The rApp ran on it once, with the same defaults. Its numbers are the
*blind* (final) ones.

| Run | Level | Alerts | True | False | Precision | Recall | F1 | False / 1,000 cell-days |
|---|---|---|---|---|---|---|---|---|
| p4-90d (development, 36 faults) | confirmed | 17 | 17 | 0 | 1.000 | 0.472 | 0.642 | 0.00 |
| | suspected | 314 | 19 | 295 | 0.061 | 0.528 | 0.109 | 21.85 |
| | any | 331 | 36 | 295 | 0.109 | 1.000 | 0.196 | 21.85 |
| **p4-90d-s43 (blind, 26 faults)** | confirmed | 8 | 8 | 0 | 1.000 | 0.308 | 0.471 | 0.00 |
| | suspected | 478 | 18 | 460 | 0.038 | 0.692 | 0.071 | 34.07 |
| | any | 486 | 26 | 460 | 0.054 | 1.000 | 0.102 | 34.07 |

No duplicates and no missed faults in either run.

Delays in minutes (median / p90 / max), by the confidence of the alert:

| Run | Level | Detection delay | Clearing delay | Not cleared at run end |
|---|---|---|---|---|
| p4-90d | confirmed | 4 / 4 / 4 | 1 / 1 / 1 | 0 |
| | suspected | 4 / 4 / 4 | 1 / 1 / 1 | 1 |
| p4-90d-s43 | confirmed | 4 / 4 / 4 | 1 / 1 / 1 | 0 |
| | suspected | 4 / 4 / 4 | 1 / 1 / 3 | 0 |

**Blind result (held-out seed 43):**

- `confirmed` alerts: precision 1.0 (no false alarm), recall 0.31 (8 of 26 faults).
- Every fault is flagged, at least as `suspected` (26 of 26).
- `suspected` false alarms: 34 per 1,000 cell-days (460). All 460 start between 00:00 and
  05:59 local; 373 of them (81%) are on rural cells, the rest residential and business.
- Detection takes 4 minutes (the minimum with K = 5). Clearing comes 1 minute after the fault
  ends, at most 3.

Against development, `confirmed` recall falls from 0.47 to 0.31, and `suspected` false alarms
rise from 22 to 34 per 1,000 cell-days. Both runs have 3 faults in the first week, before any
baseline exists. The `suspected` level is not usable as an alarm on its own. Signal (c) below
targets both gaps.

### Faults never confirmed (p4-90d)

19 of the 36 development faults are detected only as `suspected`. Compared with the 17
confirmed:

| | Confirmed (17) | Not confirmed (19) |
|---|---|---|
| Neighbour HO attempts toward the cell, first 5 min (median) | 73 | 127 |
| Failed share of those attempts | 12.2% | 4.2% |
| Own expected `RRC.ConnEstabAtt` per minute, hour-of-week median | 82 | 19 |
| On n28 (rural and wide-area cells) | 1 | 11 |
| Start between 00:00 and 05:59 local | 1 | 5 |
| Persona: business / residential / rural / transport hub / stadium | 3 / 10 / 0 / 3 / 1 | 5 / 7 / 6 / 1 / 0 |

Low handover volume is **not** the cause. The unconfirmed faults see more attempts, but a
smaller failed share. Most of their neighbours' handovers go elsewhere, so the failures toward
the sleeping cell are lost in the neighbours' normal failure count. 3 of the 19 fall in the
first week, before any baseline exists.

### Signal (c): tuning on p4-90d

Signal (c) was tuned on p4-90d only, offline from `pm_1m`, over its 331 detected episodes,
with the baseline in local time. A first sweep with a UTC baseline gave 5 false confirmations
at α = 1e-5; local time gives 3.

| α | λ threshold (per min) | True confirmed | False confirmed | False / 1,000 cell-days |
|---|---|---|---|---|
| 1e-3 | 1.38 | 33 | 38 | 2.81 |
| 1e-4 | 1.84 | 33 | 8 | 0.59 |
| **1e-5** | **2.30** | **33** | **3** | **0.22** |
| 1e-6 | 2.76 | 33 | 1 | 0.07 |

Recall does not move with α: the lowest λ of a true episode is 3.52, the highest of a false
one 3.14. α = 1e-5 keeps a wide margin below the true episodes; 1e-6 would fit the narrow gap
between 3.14 and 3.52. The 3 faults (c) cannot confirm are in the first week, before any
baseline. An earlier proposal used the median rate (≥ 1.4 per minute); integer medians proved
too coarse.

### Signal (c): development and blind results

rApp 0.2.1 with frozen settings (α = 1e-5, local-time baselines, other defaults). The s43 row
is rApp 0.2.0 (signal b only, UTC baselines), from the previous section. p4-90d-s44 (seed 44)
was generated before signal (c) was built, and nothing was tuned after it was scored.

| Run | rApp | Faults | Confirmed alerts (true / false) | Confirmed precision | Confirmed recall | Confirmed false / 1,000 cell-days | Faults flagged at least suspected | All-alert false / 1,000 cell-days | Detection delay (median / p90 / max) | Clearing delay (median / p90 / max) |
|---|---|---|---|---|---|---|---|---|---|---|
| p4-90d (s42), development | 0.2.1 (b or c) | 36 | 37 (33 / 4) | 0.89 | 0.92 | 0.30 | 36/36 | 21.85 | 4 / 4 / 4 | 1 / 1 / 1 |
| p4-90d-s43, blind (b) | 0.2.0 (b) | 26 | 8 (8 / 0) | 1.00 | 0.31 | 0 | 26/26 | 34.07 | 4 / 4 / 4 | 1 / 1 / 3 |
| **p4-90d-s44, blind (c)** | 0.2.1 (b or c) | 28 | 31 (25 / 6) | **0.81** | **0.89** | **0.44** | 28/28 | 40.37 | 4 / 4 / 4 | 1 / 1 / 2 |

Delays are in minutes, for all alerts.

On s44:

- **Recall of confirmed alerts:** 25 of 28 faults. One of the 3 unconfirmed is in the first week,
  with no baseline. The other two have λ = 1.64 and 1.98, below the 2.30 threshold.
- **False confirmations:** 6 (0.44 per 1,000 cell-days), all between 01:00 and 03:59 local:
  - 4 by (c): business and residential cells, λ 2.45–2.93;
  - 2 by (b): rural cells.
- **Precision against recall:** (c) trades confirmed precision (1.00 to 0.81) for recall (0.31 to 0.89).
- **All alerts:** every fault is still flagged at least as `suspected`. The all-alert false rate
  (40 per 1,000 cell-days) comes from the suspected level and does not depend on (c). So
  `suspected` is a watch list, and only `confirmed` is an alarm.
- **A note on development:** p4-90d has 4 false confirmations where the offline sweep had 3.
  The rApp's baseline uses whole local hours; the sweep used a minute window. The extra one
  (λ 2.42) is on the DST day itself.

## Energy-saving rApp (`rapps/energy_saving`)

The rApp puts n78 capacity cells to sleep at night, when their load is low and their n78
neighbours can take it, and wakes them before the load returns. It runs live against a paced
run: it reads the newest PM records (`/v1/pm/latest`) and its control results (`/v1/actions`)
through the data API, and sends `cell_sleep` / `cell_wake` requests on `rapp.action.v1`. The
simulator applies them from the next ROP (ASSUMPTIONS.md A1–A8).

Policy, fixed before tuning:

- **Which cells may sleep:** only n78 cells (capacity layer). Their n78 neighbours take the
  load. n28 cells (coverage layer) never sleep.
- **Faults:** the simulator refuses sleep for a cell with an active alarmed fault (`in_fault`:
  `cell_outage`, `transport_bottleneck`). A fault without an alarm (`sleeping_cell`,
  `interference_spike`, `gradual_degradation`) does not stop a sleep. Until the version after
  the blind run, `in_fault` applied to every fault type (see below). The rApp does not use
  control results to detect anything; after a rejection it only waits before it asks again for
  that cell.

### Success criteria (fixed before tuning)

Each paced run with the rApp is compared with the same seed and config without it (the
counterfactual), over the paced run's 14 days. The baselines are the first 14 days of
`p4-90d` (seed 42) and `p4-90d-s43` (seed 43). A fresh 14-day run of seed 42 and a 1-day run of
seed 43 at speed max matched those runs record for record (6,168,960 and 440,640 rows; per-day
hashes over every column except `run_id` and `ingest_time`). So only the two runs with the rApp
are needed.

Each night runs from 20:00 to 08:00 local time (America/Los_Angeles) and is named by its start
date. Sums are over all 3 gNBs unless a row says otherwise.

| # | Criterion | Measure | Pass |
|---|---|---|---|
| S1 | Energy saved | Σ `PEE.Energy` (baseline − rApp) as % of the baseline: per night, and over the whole run | Reported (the objective); no threshold |
| S2 | Traffic lost | Σ (`DRB.PdcpSduVolumeDL` + `DRB.PdcpSduVolumeUL`) over all NRCellCU, (baseline − rApp) / baseline, over the whole run (each night also reported) | < 0.1 % |
| S3 | Neighbour PRB | Every n78 cell and 15-minute period in which at least one of its n78 neighbours slept (`VS.EsSleepTime` > 0): DL PRB utilisation (`dl_prb_util`, Σ `RRU.PrbUsedDl` / Σ `RRU.PrbAvailDl`) with the rApp | ≤ 70 %; where the baseline is already above 70 %, at most the baseline + 1 pp. Zero violations |
| S4 | Accessibility | `total_drb_accessibility` (TS 28.554, from summed counters) per gNB and night, rApp − baseline | A drop of at most max(0.2 pp, 3σ) in every tested gNB-night (one-sided: a rise never fails) |
| S5 | Handover success | `ho_success_rate` per gNB and night, rApp − baseline | A drop of at most max(0.2 pp, 3σ) in every tested gNB-night (one-sided: a rise never fails) |

σ in S4 and S5 is the sampling noise of the difference of two rates:
σ = 100 × √(p (1 − p) (1/n_baseline + 1/n_rApp)), where p is the pooled rate and n the
attempts (`RRC.ConnEstabAtt` for S4, `MM.HoExeIntraReq` + `MM.HoExeInterReq` for S5). The two
runs follow different random paths on the cells around a sleep (ASSUMPTIONS.md A7), so a
difference within 3σ is not evidence of a change. 0.2 pp is the floor where the counts are
large.

**Excluded from S4 and S5:** every gNB-night in which a labelled fault (any type) is active on
a cell while it sleeps (`VS.EsSleepTime` > 0 and the fault in the record's `active_faults`).
A fault during sleep keeps its label but has no effect (precedence (a),
[faults.md](faults.md)), so the baseline has the fault and the rApp run does not; the same rule
as the sleeping-cell scorer's hidden faults. The report lists each excluded gNB-night with its
cells and faults.

**False failures:** one-sided at 3σ, one gNB-night fails by noise alone with probability
0.135 %. Over n tested gNB-nights that is 1 − (1 − 0.00135)^n per criterion and run: 5.9 % for
45, 5.6 % for 42. It is an upper bound, because where the 0.2 pp floor is wider than 3σ the
chance is lower. The report states it for each run.

S4 and S5 were made one-sided, with the exclusion, after the development run and before the
blind run (decided 2026-12-24). The first version tested |Δ| on every gNB-night.

**Done when:** the Grafana dashboard "Energy saving" shows, for a run and its baseline, gNB
power falling while cells sleep and the DL PRB of their n78 neighbours rising.

Tuning uses only the development seed (42). The blind seed (43) is run once with the frozen
settings and is not tuned on.

### Rules and frozen settings (rApp 0.1.0)

The rules are in the docstring of `rapps/energy_saving/policy.py`; the settings are `Params`
there (each has a `--flag` on `python -m rapps.energy_saving`). In short:

- **Sleep** (evaluated every 15 min, new sleeps 00:00–05:00 local): mean DL PRB of the last
  15 min ≤ 15 % and its busiest minute ≤ 25 %; once a week of history exists, the next hour of
  the week also ≤ 15 %. At least 3 awake n78 neighbours, whose mean SINR (`VS.SinrAvgDb`) is
  at most 2 dB below the cell's, and none of them above 50 % DL PRB with its share of the load
  (scaled by the Shannon capacity ratio of the two SINRs). At most 60 % of a gNB's n78 cells
  asleep.
- **Wake:** at once when an awake neighbour reaches 60 % DL PRB in any minute; otherwise after
  at least 30 min of sleep, from 06:00 local or when the next hour's load is above 15 %.
- **Waits:** 60 min awake before the next sleep, 60 min after a rejected request.
- **Overload wakes** (`neighbour_load_high`) are never `rate_limited` by the simulator
  (ASSUMPTIONS.md A2): a neighbour at 60 % is relieved at once, even within 15 min of the
  sleep. In the first development run, 4 such wakes were rejected (2 on the first night); the
  handler was fixed before the blind run.

### Tuning on seed 42

**Finding:** selection by load alone put the cells with the best radio to sleep. A rule that
the absorbing n78 neighbours' mean SINR is at most 2 dB below the sleeping cell's fixed it:
maximum neighbour PRB fell from 68.6 % to 55.6 %, at the cost of energy saved falling from
5.17 % to 4.80 %.

Tuning ran in-process: the simulator pipeline and the action handler, with the policy deciding
every ROP from the records just produced (the same code as a paced run, without Kafka). 14 days,
seed 42, against the same 14 days without the rApp.

| Version | S1 energy saved | S2 traffic lost | S3 max neighbour PRB | S4 | S5 | Requests applied / rejected |
|---|---|---|---|---|---|---|
| v1: PRB rules only | 5.17 % (≈ 12 % per night) | −0.002 % | 68.6 % | pass | 2 of 45 gNB-nights fail | 1606 / 56 |
| v2: + SINR rule | 4.80 % (10–12 % per night) | −0.006 % | 55.6 % | pass | 1 of 45 gNB-nights fails | 1474 / 2 |
| v2 + overload wakes never rate-limited (frozen rApp 0.1.0; S4 / S5 one-sided with the exclusion) | 4.80 % | −0.006 % | 53.9 % | pass (0 of 43; 2 excluded) | pass (0 of 43; 2 excluded); gNB 1003 largest drop 0.245 pp, tolerance 0.252 pp | 1474 / 0 |

- **v1** chose cells by load alone, which picked cells with good radio: the cells it put to
  sleep were 1.3–3 dB above their gNB's mean SINR. Their UEs moved to worse neighbours, which
  needed more PRBs than the plan assumed (S3 came within 1.5 pp of the ceiling at
  `gnb1003-c040`), and handover success on gNB 1003 fell slightly on 14 of 15 nights
  (−0.33 pp on 2026-01-11, outside tolerance).
- **v2** adds the SINR rule and scales each absorber's share by the capacity ratio. gNB 1003's
  largest drop is −0.25 pp (tolerance 0.25 pp), so the margin is thin.
- **The remaining S5 failure is not a policy effect.** On gNB 1001, night 2026-01-06, the rApp
  put `gnb1001-c037` to sleep at 00:01 local. A `sleeping_cell` fault started on that cell at
  00:09. A fault during sleep keeps its label, but a sleeping cell has no traffic, so the fault
  has no effect (precedence (a), [faults.md](faults.md)). The baseline has the fault's failed
  handovers and the rApp run does not, so handover success is +1.2 pp *better*. The first,
  two-sided S5 counted it as a failure. The one-sided S5 with the exclusion (above) does not.
- With the two-sided test, 45 gNB-nights at 3σ gave about 11 % false-failure chance per
  criterion and run; one-sided, about 5.9 %.

### Development and blind results (rApp 0.1.0, paced runs)

Both are live paced runs (speed 120, 14 days) with the frozen rApp 0.1.0, scored against the
first 14 days of `p4-90d` / `p4-90d-s43`. Action logs and scores are in
`results/action-logs/` and `results/scores/`; each run replays bit-identically from its log
(same hash over every data column of all 6,168,960 rows). The blind numbers were accepted as
they came out; nothing was changed after the blind run.

| Run | S1 energy saved | S2 traffic lost | S3 max neighbour PRB | S4 | S5 | Requests applied / rejected |
|---|---|---|---|---|---|---|
| es-dev2 (seed 42, development) | 4.47 % (967.5 kWh) | −0.0056 % | 54.47 % (0 of 31,016 over) | pass (0 of 44; 1 excluded) | **FAIL**: 1 of 44 (1 excluded); gNB 1001, night 2026-01-06, −1.025 pp, tolerance 0.291 pp | 1446 / 5 (`in_fault`) |
| **es-blind-s43 (seed 43, blind)** | **4.23 %** (933.7 kWh) | **−0.0032 %** | **54.15 %** (0 of 29,934 over) | **pass** (0 of 45; 0 excluded) | **FAIL**: 1 of 45 (0 excluded); gNB 1001, night 2026-01-08, −0.283 pp, tolerance 0.219 pp | 1418 / 15 (`in_fault`) |

- **False-failure chance:** at most 5.8 % (dev) and 5.9 % (blind) per criterion and run.
- **gNB 1003's handover margin** (tolerance − drop, tightest night): dev 0.027 pp (night
  2026-01-06: −0.210 pp, tolerance 0.238 pp); blind 0.150 pp (night 2026-01-14: −0.050 pp,
  tolerance 0.200 pp).
- **No overload wake was rate-limited** in either run (the 4 such rejections of the first
  development run were fixed before these runs).

**Root cause of both S5 failures: sleeping neighbours concentrate handovers onto an
undetected sleeping-cell fault.** A cell with a `sleeping_cell` fault is still on air, so it
stays a handover target and every handover into it fails (ASSUMPTIONS.md C28). An
energy-saving sleep removes a cell from the target list (A5). When the rApp puts some of an
awake cell's other neighbours to sleep, that cell sends a larger share of its handovers to the
faulty neighbour, and more of them fail. The exclusion rule does not cover
this: the fault is on an awake cell.

- **Blind:** `fr-004-1001c049-1` on `gnb1001-c049`, 2026-01-09 01:31–05:39 local. Three of the
  eight neighbours of `gnb1001-c041` (c031, c038, c039) slept for 227 min in that window, so
  c041's share of handovers to c049 rose from 1/8 to 1/5. c041's handover failure rate in those
  hours went from 9–11 % to 19–22 % with unchanged SINR and load; c040 (same neighbours) added
  97 failures.
- **Development:** `fr-002-1001c037-1` on `gnb1001-c037`, 2026-01-07 00:09–08:11 local. The rApp
  had 5 of c037's neighbours asleep (c035, c036, c038, c040, c048); failed handovers rose from
  455 to 1207 on c034 and from 483 to 893 on c039.

The rApp itself tried to put the faulty cell to sleep and was refused (`in_fault`): 5 times on
c037, 2 times on c049. That refusal revealed a fault that raises no alarm. After the blind run
`in_fault` was limited to alarmed fault types (`cell_outage`, `transport_bottleneck`;
ASSUMPTIONS.md A2), so the simulator no longer reveals a `sleeping_cell` fault. **The dev and
blind seed-43 numbers above come from the version before that fix**: they were not re-run.
Coordination with the sleeping-cell rApp is in the backlog (v0.3.0), to be evaluated on seed 44
together with the fix.

### Run it

```bash
make sim-ctl ARGS="start --run-id es-dev --mode accelerated --speed 120 --days 14 --seed 42"
make rapp-energy-saving RUN_ID=es-dev        # Job: follows the run live, ends with it
make action-log RUN_ID=es-dev                # results/action-logs/es-dev.jsonl
make sim-replay RUN_ID=es-dev-replay LOG=results/action-logs/es-dev.jsonl DAYS=14 SEED=42
make score-es RUN_ID=es-dev BASELINE=p4-90d  # S1–S5; JSON=file adds JSON
```

The dashboard "Energy saving" (uid `gnb-energy-saving`) shows a run against a baseline of the
same seed and start.
