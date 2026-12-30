"""Shared ClickHouse fixture: the migrations (except the Kafka ones) in a throwaway database."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from ..conftest import REPO_ROOT

DB = "gnb_it"
# DETACH / ATTACH TABLE [IF [NOT] EXISTS] <db>.<name>_kafka, e.g. in 012 and 020
KAFKA_DETACH_ATTACH = re.compile(r"(DETACH|ATTACH) TABLE (IF (NOT )?EXISTS )?\S+_kafka;?$")


def statements(sql: str) -> list[str]:
    """Split a migration into statements (each ends with ';' at the end of a line)."""
    parts = re.split(r";[ \t]*(?:\n|$)", sql)
    out = []
    for p in parts:
        body = "\n".join(line for line in p.splitlines() if not line.strip().startswith("--"))
        if body.strip():
            out.append(p.strip())
    return out


def migration_order(files: list[Path]) -> list[Path]:
    """As deploy/scripts/migrate.sh: hand-written files first, then the generated ones."""
    generated = [f for f in files if f.read_text().startswith("-- GENERATED")]
    return [f for f in files if f not in generated] + generated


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
    for f in migration_order(sorted((REPO_ROOT / "clickhouse/migrations").glob("*.sql"))):
        if "_kafka_" in f.name or f.name.startswith("000_"):
            continue
        for stmt in statements(f.read_text().replace("default.", f"{DB}.")):
            if KAFKA_DETACH_ATTACH.match(stmt.strip()):
                continue  # DETACH/ATTACH of a Kafka engine table, which is not built here
            client.command(stmt)
    yield client
    client.command(f"DROP DATABASE IF EXISTS {DB}")
    client.close()
