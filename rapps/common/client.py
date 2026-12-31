"""Data API client for rApps.

The client has no method for /v1/faults on purpose: fault labels are evaluation data, used to
score rApps, and an rApp must not read them (tests/test_rapps_no_labels.py checks that no rApp
calls it). It is also the only way an rApp reads data: no ClickHouse, Redis or simulator access.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx

PAGE_LIMIT = 10_000
# Every path an rApp may read; anything else (the evaluation endpoint above all) is refused.
ALLOWED_PREFIXES = (
    "/v1/datatypes",
    "/v1/runs",
    "/v1/topology",
    "/v1/pm",
    "/v1/relations",
    "/v1/kpi",
    "/v1/actions",
)


class DataApiError(RuntimeError):
    """An RFC 7807 problem (or another error) from the data API."""

    def __init__(self, status: int, problem: dict[str, Any]) -> None:
        self.status = status
        self.problem = problem
        code = str(problem.get("type", "")).rsplit(":", 1)[-1]
        super().__init__(f"data API {status} {code}: {problem.get('detail') or problem}")


def iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("times must be timezone-aware")
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC)


class DataApiClient:
    """Thin client of the data API's /v1 endpoints, following next_page_token."""

    allowed: tuple[str, ...] = ALLOWED_PREFIXES

    def __init__(self, base_url: str | None = None, http: httpx.Client | None = None) -> None:
        if http is None:
            if base_url is None:
                raise ValueError("base_url or http is required")
            http = httpx.Client(base_url=base_url, timeout=120.0)
        self._http = http

    def close(self) -> None:
        self._http.close()

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        if not path.startswith(self.allowed):
            raise ValueError(f"rApps may not read {path}")
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        resp = self._http.get(path, params=clean)
        if resp.status_code >= 400:
            try:
                problem = resp.json()
            except ValueError:
                problem = {"detail": resp.text[:200]}
            raise DataApiError(resp.status_code, problem)
        return resp.json()

    def _pages(self, path: str, params: dict[str, Any]) -> Iterator[dict[str, Any]]:
        token = None
        while True:
            body = self._get(path, {**params, "page_token": token})
            yield from body["items"]
            token = body.get("next_page_token")
            if not token:
                return

    # -- catalogue ------------------------------------------------------------------------
    def datatypes(self) -> list[dict[str, Any]]:
        return self._get("/v1/datatypes")["items"]

    def schema(self, datatype_id: str) -> dict[str, Any]:
        return self._get(f"/v1/datatypes/{datatype_id}/schema")

    # -- runs and topology ----------------------------------------------------------------
    def runs(self) -> list[dict[str, Any]]:
        return list(self._pages("/v1/runs", {"limit": 1000}))

    def run(self, run_id: str) -> dict[str, Any]:
        for r in self.runs():
            if r["run_id"] == run_id:
                return r
        raise DataApiError(404, {"type": "unknown-run", "detail": f"no run {run_id!r}"})

    def topology(self, run_id: str, meas_obj_class: str | None = None) -> list[dict[str, Any]]:
        params = {"run_id": run_id, "meas_obj_class": meas_obj_class, "limit": PAGE_LIMIT}
        return list(self._pages("/v1/topology", params))

    # -- PM and KPIs ----------------------------------------------------------------------
    def pm(
        self,
        run_id: str,
        start: datetime,
        end: datetime,
        *,
        meas_obj_class: str | None = None,
        gnb_id: int | None = None,
        cell_id: str | None = None,
        dn: str | None = None,
        measurements: list[str] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """PM records of [start, end), ordered by begin_time and DN, every page."""
        params = {
            "run_id": run_id,
            "from": iso(start),
            "to": iso(end),
            "meas_obj_class": meas_obj_class,
            "gnb_id": gnb_id,
            "cell_id": cell_id,
            "dn": dn,
            "measurements": ",".join(measurements) if measurements else None,
            "limit": PAGE_LIMIT,
        }
        return self._pages("/v1/pm", params)

    def relations(
        self,
        run_id: str,
        start: datetime,
        end: datetime,
        *,
        granularity: str = "1m",
        gnb_id: int | None = None,
        cell_id: str | None = None,
        target_cell_id: str | None = None,
        measurements: list[str] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """NRCellRelation measurements of [start, end) per relation and period (1m, 15m, 1h),
        ordered by period start and relation DN, every page. cell_id: the source cell;
        target_cell_id: the adjacent cell (e.g. the handovers toward one cell)."""
        params = {
            "run_id": run_id,
            "from": iso(start),
            "to": iso(end),
            "granularity": granularity,
            "gnb_id": gnb_id,
            "cell_id": cell_id,
            "target_cell_id": target_cell_id,
            "measurements": ",".join(measurements) if measurements else None,
            "limit": PAGE_LIMIT,
        }
        return self._pages("/v1/relations", params)

    def pm_latest(self, run_id: str, **filters: Any) -> list[dict[str, Any]]:
        return self._get("/v1/pm/latest", {"run_id": run_id, **filters})["items"]

    def actions(
        self, run_id: str, start: datetime, end: datetime, **filters: Any
    ) -> Iterator[dict[str, Any]]:
        """rapp.action.v1 records with data_time in [start, end) (at most 31 days)."""
        params = {"run_id": run_id, "from": iso(start), "to": iso(end), "limit": PAGE_LIMIT}
        return self._pages("/v1/actions", {**params, **filters})

    def kpi(self, run_id: str, **params: Any) -> list[dict[str, Any]]:
        """KPIs; pass from/to as datetimes (start=, end=) or latest=True."""
        start, end = params.pop("start", None), params.pop("end", None)
        q = {"run_id": run_id, "limit": PAGE_LIMIT, **params}
        if start is not None:
            q["from"], q["to"] = iso(start), iso(end)
        if isinstance(q.get("kpis"), list):
            q["kpis"] = ",".join(q["kpis"])
        if "latest" in q:
            q["latest"] = str(bool(q["latest"])).lower()
        return list(self._pages("/v1/kpi", q))
