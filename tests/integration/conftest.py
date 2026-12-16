"""Shared ClickHouse fixture: the migrations (except the Kafka ones) in a throwaway database."""

from __future__ import annotations

import os
import re

import pytest

from ..conftest import REPO_ROOT

DB = "gnb_it"


def statements(sql: str) -> list[str]:
    """Split a migration into statements (each ends with ';' at the end of a line)."""
    parts = re.split(r";[ \t]*(?:\n|$)", sql)
    out = []
    for p in parts:
        body = "\n".join(line for line in p.splitlines() if not line.strip().startswith("--"))
        if body.strip():
            out.append(p.strip())
    return out


@pytest.fixture(scope="module")
def ch():
    import clickhouse_connect

    client = clickhouse_connect.get_client(
        host=os.environ["CH_IT_HOST"],
        port=int(os.environ.get("CH_IT_PORT", "8123")),
        username=os.environ.get("CH_IT_USER", "default"),
        password=os.environ.get("CH_IT_PASSWORD", ""),
    )
    client.command(f"DROP DATABASE IF EXISTS {DB}")
    client.command(f"CREATE DATABASE {DB}")
    for f in sorted((REPO_ROOT / "clickhouse/migrations").glob("*.sql")):
        if "_kafka_" in f.name or f.name.startswith("000_"):
            continue
        for stmt in statements(f.read_text().replace("default.", f"{DB}.")):
            if "pm_kafka;" in stmt + ";" and "TABLE" in stmt and "pm_kafka_" not in stmt:
                continue  # DETACH/ATTACH of the Kafka engine table, which is not built here
            client.command(stmt)
    yield client
    client.command(f"DROP DATABASE IF EXISTS {DB}")
    client.close()
