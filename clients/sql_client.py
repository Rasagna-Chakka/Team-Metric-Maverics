"""
SQL Server Client — dynamic DB selection, full schema discovery
"""
from __future__ import annotations

import pyodbc
import pandas as pd
from typing import Optional


class SQLClient:

    def __init__(self, conn_str: str):
        self.conn_str = conn_str

    @classmethod
    def from_params(
        cls,
        server  : Optional[str] = None,
        database: Optional[str] = None,
        driver  : str           = "ODBC Driver 17 for SQL Server",
        trusted : bool          = True,
        username: str           = "",
        password: str           = "",
    ) -> "SQLClient":
        _server   = server   or ""
        _database = database or ""
        _driver   = driver   or "ODBC Driver 17 for SQL Server"

        if trusted:
            conn_str = (
                f"DRIVER={{{_driver}}};SERVER={_server};"
                f"DATABASE={_database};Trusted_Connection=yes;"
            )
        else:
            conn_str = (
                f"DRIVER={{{_driver}}};SERVER={_server};"
                f"DATABASE={_database};UID={username};PWD={password};"
            )
        return cls(conn_str)

    def _connect(self) -> pyodbc.Connection:
        return pyodbc.connect(self.conn_str)

    def list_tables(self) -> list[str]:
        conn  = self._connect()
        rows  = conn.cursor().execute(
            "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_TYPE='BASE TABLE' ORDER BY TABLE_NAME"
        ).fetchall()
        conn.close()
        return [r[0] for r in rows]

    def get_schema(self, table_name: str) -> list[str]:
        """Return just column names for a single table."""
        conn = self._connect()
        rows = conn.cursor().execute(
            "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
            f"WHERE TABLE_NAME = '{table_name}' ORDER BY ORDINAL_POSITION"
        ).fetchall()
        conn.close()
        return [r[0] for r in rows]

    def get_full_database_schema(self) -> dict:
        """
        Returns the COMPLETE database schema:
        {
          "table_name": [
            {"column": "col_name", "data_type": "varchar", "nullable": "YES"},
            ...
          ],
          ...
        }
        Also returns row counts per table for context.
        """
        conn = self._connect()
        cur  = conn.cursor()

        # ── All columns with data types ───────────────────────────────────────
        col_rows = cur.execute("""
            SELECT
                c.TABLE_NAME,
                c.COLUMN_NAME,
                c.DATA_TYPE,
                c.IS_NULLABLE,
                c.CHARACTER_MAXIMUM_LENGTH,
                c.NUMERIC_PRECISION
            FROM INFORMATION_SCHEMA.COLUMNS c
            INNER JOIN INFORMATION_SCHEMA.TABLES t
                ON c.TABLE_NAME = t.TABLE_NAME
                AND c.TABLE_SCHEMA = t.TABLE_SCHEMA
            WHERE t.TABLE_TYPE = 'BASE TABLE'
            ORDER BY c.TABLE_NAME, c.ORDINAL_POSITION
        """).fetchall()

        schema: dict[str, list] = {}
        for row in col_rows:
            tbl  = row[0]
            col  = row[1]
            dtype= row[2]
            null = row[3]
            if tbl not in schema:
                schema[tbl] = []
            schema[tbl].append({
                "column"  : col,
                "data_type": dtype,
                "nullable": null,
            })

        # ── Row counts per table ──────────────────────────────────────────────
        row_counts: dict[str, int] = {}
        for tbl in schema:
            try:
                cnt = cur.execute(
                    f"SELECT COUNT(*) FROM [{tbl}]"
                ).fetchval()
                row_counts[tbl] = int(cnt) if cnt else 0
            except Exception:
                row_counts[tbl] = -1

        conn.close()
        return {"schema": schema, "row_counts": row_counts}

    def execute_scalar(self, query: str) -> float:
        try:
            conn = self._connect()
            val  = conn.cursor().execute(query).fetchval()
            conn.close()
            return float(val) if val is not None else 0.0
        except Exception as e:
            raise RuntimeError(f"SQL execution failed: {e}") from e

    def execute_grouped(self, query: str) -> pd.DataFrame:
        try:
            conn = self._connect()
            df   = pd.read_sql(query, conn)
            conn.close()
            return df
        except Exception as e:
            raise RuntimeError(f"SQL grouped query failed: {e}") from e