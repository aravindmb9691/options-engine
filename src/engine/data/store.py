"""Partitioned Parquet store: data/parquet/<table>/<part>=<value>/part.parquet.

Writes are atomic (temp file + rename) and replace the whole partition, so re-runs
never duplicate rows. The partition key is a directory name only; the data keeps
its own `date`/`month` columns.
"""

from __future__ import annotations

import os
from pathlib import Path

import pandas as pd
import pandera.pandas as pa

from engine.data.common import Paths
from engine.log import get_logger

log = get_logger(__name__)


class Store:
    def __init__(self, paths: Paths) -> None:
        self.paths = paths

    def table_dir(self, table: str) -> Path:
        return self.paths.parquet / table

    def partition_path(self, table: str, part: str, value: str, name: str = "part") -> Path:
        return self.table_dir(table) / f"{part}={value}" / f"{name}.parquet"

    def write(
        self,
        table: str,
        df: pd.DataFrame,
        *,
        part: str,
        value: str,
        schema: pa.DataFrameSchema | None = None,
        name: str = "part",
    ) -> int:
        """Validate (lazily, all errors at once) and atomically replace one partition file."""
        df = df.reset_index(drop=True)  # pandera's error report breaks on duplicate labels
        if schema is not None:
            try:
                df = schema.validate(df, lazy=True)
            except pa.errors.SchemaErrors as e:
                self._reject(table, value, df)
                raise ValueError(f"{table}[{value}] failed validation:\n{e.failure_cases}") from e
        path = self.partition_path(table, part, value, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".parquet.tmp")
        df.to_parquet(tmp, index=False)
        os.replace(tmp, path)
        return len(df)

    def _reject(self, table: str, value: str, df: pd.DataFrame) -> None:
        out = self.paths.state / "rejects" / f"{table}_{value}.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(out, index=False)
        log.error("validation_failed", table=table, partition=value, saved=str(out))

    def partitions(self, table: str) -> list[str]:
        d = self.table_dir(table)
        if not d.exists():
            return []
        return sorted(p.name.split("=", 1)[1] for p in d.iterdir() if p.is_dir() and "=" in p.name)

    def read(
        self,
        table: str,
        start: str | None = None,
        end: str | None = None,
        columns: list[str] | None = None,
    ) -> pd.DataFrame:
        """Read partitions with start <= value <= end (string compare on ISO dates/months)."""
        files: list[Path] = []
        for v in self.partitions(table):
            if (start is None or v >= start) and (end is None or v <= end):
                files += sorted(self.table_dir(table).glob(f"*={v}/*.parquet"))
        if not files:
            return pd.DataFrame(columns=columns)
        return pd.concat([pd.read_parquet(f, columns=columns) for f in files], ignore_index=True)

    def read_partition(self, table: str, part: str, value: str) -> pd.DataFrame | None:
        p = self.partition_path(table, part, value)
        return pd.read_parquet(p) if p.exists() else None

    def duckdb_glob(self, table: str) -> str:
        """For ad-hoc SQL: duckdb.sql(f"select * from read_parquet('{store.duckdb_glob(t)}')")."""
        return str(self.table_dir(table) / "*" / "*.parquet")
