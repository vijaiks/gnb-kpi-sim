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

A sleeping cell reports itself up, but carries no traffic, and handovers into it fail.

**Signal (a), the cell itself.** A minute is *silent* when all of these hold:

- `CellAvailNRCellDU` = 100;
- `DRB.MeanActiveUeDl` = 0;
- `RRC.ConnEstabAtt` = 0.

A cell in a planned energy-saving sleep (`VS.EsSleepTime` > 0) is not silent.

**Signal (b), its neighbours.** These are the failed handovers of the cell's neighbours:
`MM.HoExeIntraReq + MM.HoExeInterReq − MM.HoExeIntraSucc − MM.HoExeInterSucc`, summed over the
neighbours and over the K silent minutes. The sum is compared with a baseline for the same
cell and hour of the week (UTC): the median and MAD (× 1.4826) of the earlier
non-overlapping K-minute sums of that hour, over the last 4 weeks. Signal (b) holds when the
sum is above median + 3 × max(MAD, 1).

**Episodes.**

- K = 5 silent minutes in a row open an episode. At the 5th minute the rApp sends
  `sleeping_cell.detected`:
  - `confirmed` when signal (b) holds; the alert then recommends `cell_restart`;
  - `suspected` otherwise.
- A baseline needs one earlier week of that hour, so during a run's first week alerts are
  `suspected` only.
- Two non-silent minutes in a row close the episode with `sleeping_cell.cleared`.
- A minute without the cell's DU or CU record changes nothing.
- Both alerts carry the same `episode_id`. The `evidence` field holds the values behind the
  decision.

Parameters: `--k`, `--clear-after`, `--mad-k`, `--mad-floor` and `--history-weeks`.

### Run it

```bash
make rapp-sleeping-cell RUN_ID=p4-90d     # Job in namespace data; alerts to rapp.action.v1 -> rapp_actions
make rapp-sleeping-cell RUN_ID=p4-90d RAPP_OUTPUT=jsonl   # alerts in the Job log only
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
catch the rest but bring 295 night-time false alarms, about 22 per 1,000 cell-days. P4.3
scores both levels against the labels, with detection and clearing delays.
