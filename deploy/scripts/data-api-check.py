"""Data API check for make e2e: runs inside the data-api pod (standard library only).

    kubectl exec -i deploy/data-api -- python - RUN_ID FROM TO EVALUATION < data-api-check.py

FROM / TO: ISO UTC times inside the run (the first hours are enough). EVALUATION: true or
false, the DATA_API_EVALUATION the pod was deployed with. Checks:
  /v1/datatypes   pm, relation, kpi, topology, run, action listed; fault listed only with
                  evaluation
  /v1/kpi         cell KPIs at 15 min for the run: at least one row
  /v1/pm          NRCellDU records for the run: at least one row, none with active_faults
  /v1/relations   NRCellRelation rows for the run; for 3 sample minutes (first, middle, last of
                  [FROM, TO)) every cell's relations sum to its NRCellCU MM.HoExeIntraReq and
                  MM.HoExeIntraSucc from /v1/pm, and every cell has relations
  /v1/faults      evaluation true: 200 with the run's labels (FAULTS_MIN, default 1);
                  false: 404 evaluation-disabled
Exit 1 with the reason on the first failure.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

BASE = os.environ.get("DATA_API_URL", "http://localhost:8080")


def get(path: str, **params: str) -> tuple[int, dict]:
    url = f"{BASE}{path}?{urllib.parse.urlencode(params)}" if params else f"{BASE}{path}"
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def fail(msg: str) -> None:
    print(f"FAIL {msg}")
    sys.exit(1)


HO = ("MM.HoExeIntraReq", "MM.HoExeIntraSucc")


def pages(path: str, **params: str) -> list[dict]:
    items, token = [], None
    while True:
        extra = {"page_token": token} if token else {}
        code, body = get(path, limit="10000", **params, **extra)
        if code != 200:
            fail(f"{path} {code}: {str(body)[:300]}")
        items += body["items"]
        if not (token := body.get("next_page_token")):
            return items


def check_relations(run_id: str, t_from: str, t_to: str) -> None:
    def parse(t: str) -> datetime:
        return datetime.fromisoformat(t.replace("Z", "+00:00"))

    def fmt(t: datetime) -> str:
        return t.strftime("%Y-%m-%dT%H:%M:%SZ")

    a, b = parse(t_from), parse(t_to)
    mid = a + timedelta(minutes=int((b - a).total_seconds() // 120))
    names = ",".join(HO)
    total = 0
    for t in (a, mid, b - timedelta(minutes=1)):
        win = {"run_id": run_id, "from": fmt(t), "to": fmt(t + timedelta(minutes=1))}
        rels = pages("/v1/relations", **win, measurements=names)
        cells = pages("/v1/pm", **win, meas_obj_class="NRCellCU", measurements=names)
        if not rels or not cells:
            fail(f"/v1/relations at {fmt(t)}: {len(rels)} relations, {len(cells)} NRCellCU records")
        sums: dict[str, list[float]] = {}
        for r in rels:
            s = sums.setdefault(r["cell_id"], [0.0, 0.0])
            for i, k in enumerate(HO):
                s[i] += r["measurements"][k]
        for c in cells:
            want = [c["measurements"][k] for k in HO]
            if sums.get(c["cell_id"]) != want:
                fail(f"relations of {c['cell_id']} at {fmt(t)}: {sums.get(c['cell_id'])} != {want}")
        total += len(rels)
        print(f"ok   /v1/relations {fmt(t)}: {len(rels)} relations sum to the {len(cells)} cells")
    hour = a + timedelta(hours=1)  # the rollup of the first hour, not of the whole run
    code, body = get(
        "/v1/relations", run_id=run_id, granularity="15m", **{"from": fmt(a), "to": fmt(hour)}
    )
    if code != 200 or not body.get("items") or body["items"][0]["rops"] != 15:
        fail(f"/v1/relations 15m {code}: {str(body)[:300]}")
    print(f"ok   /v1/relations: {total} relation-minutes checked, 15-minute rollup served")


def main() -> None:
    run_id, t_from, t_to, evaluation = sys.argv[1:5]
    on = evaluation == "true"
    faults_min = int(os.environ.get("FAULTS_MIN", "1"))

    code, body = get("/v1/datatypes")
    ids = sorted(d["id"] for d in body.get("items", []))
    need = {"pm", "relation", "kpi", "topology", "run", "action"} | ({"fault"} if on else set())
    if code != 200 or not need <= set(ids) or (not on and "fault" in ids):
        fail(f"/v1/datatypes {code}: {ids} (evaluation {evaluation})")
    print(f"ok   /v1/datatypes: {', '.join(ids)}")

    window = {"run_id": run_id, "from": t_from, "to": t_to}
    code, body = get("/v1/kpi", level="cell", granularity="15m", **window)
    if code != 200 or not body.get("items"):
        fail(f"/v1/kpi {code}: {str(body)[:300]}")
    print(f"ok   /v1/kpi: {len(body['items'])} cell rows (first page)")

    code, body = get("/v1/pm", meas_obj_class="NRCellDU", **window)
    items = body.get("items", [])
    if code != 200 or not items:
        fail(f"/v1/pm {code}: {str(body)[:300]}")
    if any("active_faults" in r for r in items):
        fail("/v1/pm returned active_faults (labels must never reach rApps)")
    print(f"ok   /v1/pm: {len(items)} NRCellDU records (first page), no active_faults")

    check_relations(run_id, t_from, t_to)

    code, body = get("/v1/faults", run_id=run_id, **{"from": t_from, "to": t_to})
    if on:
        if code != 200 or len(body.get("items", [])) < faults_min:
            fail(f"/v1/faults {code}, evaluation on: {str(body)[:300]}")
        print(f"ok   /v1/faults: {len(body['items'])} labels (evaluation on)")
    else:
        if code != 404 or not str(body.get("type", "")).endswith("evaluation-disabled"):
            fail(f"/v1/faults {code}, evaluation off: {str(body)[:300]}")
        print("ok   /v1/faults: 404 evaluation-disabled (evaluation off)")


if __name__ == "__main__":
    main()
