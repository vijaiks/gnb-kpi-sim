# v0.3.0 datasets (Phase 5.1)

The v0.3.0 rApps are tuned and scored on these runs. All four use the simulator from `main` at
`d20a420` (P5.0 a–d merged) and `config/scenario-1.v2.json` (sha256 `9f5cfce4…26f33d0`),
in accelerated mode at speed max, starting 2026-01-05 00:00 America/Los_Angeles.

| Run | Seed | Days | Role |
|---|---|---|---|
| `p5-90d-s42` | 42 | 90 | Development: sleeping-cell rApp 0.3.0 tuning (P5.2) |
| `p5-14d-s42` | 42 | 14 | Development: energy-saving baseline (no rApp) for tuning the coordination (P5.3) |
| `p5-90d-s45` | 45 | 90 | **Blind**: scored once with the frozen sleeping-cell rApp 0.3.0 |
| `p5-14d-s46` | 46 | 14 | **Blind**: no-rApp baseline for the one closed-loop run on seed 46 |

Only the blind runs are checked with `make verify-run`; the development runs are used as they are.

## Fault counts of the blind seeds (published before the runs)

These counts come from the seeded fault schedule alone (`make fault-counts RUNS="45:90 46:14"`).
They were committed before `p5-90d-s45` and `p5-14d-s46` were generated and before any rApp ran
on them. A fault counts if it is active at some minute of the run.

| Seed, days | Total | `sleeping_cell` | `cell_outage` | `interference_spike` | `gradual_degradation` | `transport_bottleneck` |
|---|---|---|---|---|---|---|
| **45, 90** | 195 | **32** (3 start in the first 7 days) | 24 | 125 | 9 | 5 |
| **46, 14** | 34 | **5** (2 start in the first 7 days) | 3 | 22 | 4 | 0 |

Seed 45 has 193 random and 2 scheduled faults (`f-001`, `f-002`); seed 46 has 33 random faults
and `f-001` (`f-002` falls on 2026-01-22, after day 14). Sleeping-cell faults that start in the
first 7 days have no baseline week yet (see [rapps.md](rapps.md)); they still count in recall.

Check of the method: the same command gives 26 sleeping-cell faults for seed 43 and 28 for seed
44 over 90 days, the counts of the v0.2.0 blind runs `p4-90d-s43` and `p4-90d-s44`.

For reference, the development seed: 42 over 90 days has 188 faults (36 `sleeping_cell`) and
over 14 days 34 (4 `sleeping_cell`).
