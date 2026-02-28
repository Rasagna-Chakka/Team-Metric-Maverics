"""
Power BI Client — ADOMD-based
Extracts: measures, tables, columns, relationships + visual data via DAX
"""
from __future__ import annotations
import sys, os
import pandas as pd
from config import PBIConfig

_DLL_PATH = r"C:\Program Files\Microsoft.NET\ADOMD.NET\170"
sys.path.append(_DLL_PATH)
os.environ["PATH"] += os.pathsep + _DLL_PATH

import clr
clr.AddReference("Microsoft.AnalysisServices.AdomdClient")
from pyadomd import Pyadomd


# ── Helpers ────────────────────────────────────────────────────────────────────
def _cursor_to_df(cursor) -> pd.DataFrame:
    """Convert ADOMD cursor → clean DataFrame with stripped column names."""
    columns = [c[0] for c in cursor.description]
    rows    = cursor.fetchall()
    df      = pd.DataFrame([dict(zip(columns, r)) for r in rows], columns=columns)
    # Strip bracket prefixes: [Sales].[Region] → Region
    df.columns = [
        col.split("].[")[-1].strip("[]") if "].[" in col
        else col.split("[")[-1].strip("[]")
        for col in df.columns
    ]
    return df


def _find_col(columns: list[str], keywords: list[str]) -> str | None:
    """Find first column name that contains any of the keywords (case-insensitive)."""
    for c in columns:
        for k in keywords:
            if k.lower() in c.lower():
                return c
    return None


class PowerBIClient:

    def __init__(self, workspace: str, dataset: str):
        self.conn_str = (
            "Provider=MSOLAP;"
            f"Data Source=powerbi://api.powerbi.com/v1.0/myorg/{workspace};"
            f"Initial Catalog={dataset};"
            "Authentication Scheme=AzureAD;"
        )

    def _run_dax(self, dax: str) -> pd.DataFrame:
        """Single entry point for all DAX/DMV execution."""
        with Pyadomd(self.conn_str) as conn:
            with conn.cursor() as cur:
                cur.execute(dax)
                return _cursor_to_df(cur)

    # ── Full model metadata ────────────────────────────────────────────────────
    def extract_full_model(self) -> dict:
        """
        Uses SELECT * on all TMSCHEMA views then dynamically finds
        the right columns — avoids 'column not found' errors across
        different PBI Desktop / XMLA versions.
        """

        # ── Tables ────────────────────────────────────────────────────────────
        tables = []
        try:
            df       = self._run_dax("SELECT * FROM $SYSTEM.TMSCHEMA_TABLES")
            cols     = list(df.columns)
            name_col = _find_col(cols, ["name"])
            id_col   = _find_col(cols, ["id"])
            if name_col:
                tables = df[name_col].dropna().tolist()

            # Build id → name map for later joins
            id_map: dict = {}
            if id_col and name_col:
                id_map = dict(zip(df[id_col], df[name_col]))
        except Exception as e:
            print(f"Warning: Could not extract tables: {e}")
            id_map = {}

        # ── Columns ───────────────────────────────────────────────────────────
        columns = []
        try:
            df      = self._run_dax("SELECT * FROM $SYSTEM.TMSCHEMA_COLUMNS")
            dcols   = list(df.columns)
            tid_col  = _find_col(dcols, ["tableid"])
            name_col = _find_col(dcols, ["explicitname", "name"])
            dtype_col= _find_col(dcols, ["datatype"])
            type_col = _find_col(dcols, ["columntype", "type"])
            hidden_col = _find_col(dcols, ["ishidden", "hidden"])

            for _, row in df.iterrows():
                # Skip calculated/hidden columns if columntype exists
                if type_col:
                    col_type = str(row.get(type_col, "1"))
                    if col_type not in ("1", "2", "data", "DataColumn"):
                        continue

                tname = id_map.get(row.get(tid_col), "Unknown") if tid_col else "Unknown"
                col_name = row.get(name_col, "") if name_col else ""
                dtype    = row.get(dtype_col, "") if dtype_col else ""

                if col_name:
                    columns.append({
                        "table"    : str(tname),
                        "column"   : str(col_name),
                        "data_type": str(dtype),
                    })
        except Exception as e:
            print(f"Warning: Could not extract columns: {e}")

        # ── Relationships ─────────────────────────────────────────────────────
        relationships = []
        try:
            df    = self._run_dax("SELECT * FROM $SYSTEM.TMSCHEMA_RELATIONSHIPS")
            rcols = list(df.columns)
            from_tid = _find_col(rcols, ["fromtableid", "from_table"])
            to_tid   = _find_col(rcols, ["totableid",   "to_table"])
            cross    = _find_col(rcols, ["crossfilter", "crossfilt"])
            active   = _find_col(rcols, ["isactive", "active"])

            for _, row in df.iterrows():
                # Skip inactive relationships
                if active:
                    is_active = row.get(active)
                    if str(is_active).upper() in ("FALSE", "0", "NONE"):
                        continue
                relationships.append({
                    "from_table" : str(id_map.get(row.get(from_tid), row.get(from_tid, ""))),
                    "to_table"   : str(id_map.get(row.get(to_tid),   row.get(to_tid,   ""))),
                    "cross_filter": str(row.get(cross, "")) if cross else "",
                })
        except Exception as e:
            print(f"Warning: Could not extract relationships: {e}")

        return {
            "tables"       : tables,
            "columns"      : columns,
            "relationships": relationships,
        }

    # ── Measures ───────────────────────────────────────────────────────────────
    def extract_measures(self) -> list[dict]:
        """Extract all DAX measures using SELECT * + dynamic column detection."""
        try:
            df       = self._run_dax("SELECT * FROM $SYSTEM.TMSCHEMA_MEASURES")
            cols     = list(df.columns)
            name_col = _find_col(cols, ["name"])
            expr_col = _find_col(cols, ["expression"])
            desc_col = _find_col(cols, ["description"])
            tid_col  = _find_col(cols, ["tableid"])

            measures = []
            for _, row in df.iterrows():
                name = row.get(name_col, "") if name_col else ""
                dax  = row.get(expr_col,  "") if expr_col else ""
                if name and dax:
                    measures.append({
                        "name"       : str(name),
                        "dax"        : str(dax),
                        "description": str(row.get(desc_col, "")) if desc_col else "",
                        "table_id"   : str(row.get(tid_col,  "")) if tid_col  else "",
                    })
            return measures
        except Exception as e:
            print(f"Warning: Could not extract measures: {e}")
            return []

    # ── Scalar measure execution ───────────────────────────────────────────────
    def execute_scalar_measure(self, dax_expression: str) -> float:
        """Wrap any DAX expression into EVALUATE ROW(...) and return a float."""
        dax = f'EVALUATE ROW("Result", {dax_expression})'
        df  = self._run_dax(dax)
        val = df.iloc[0, 0]
        return float(val) if val is not None else 0.0

    # ── Visual grouped extraction ─────────────────────────────────────────────
    def extract_visual_grouped(
        self,
        table          : str,
        group_by_column: str,
        measure_dax    : str,
        measure_alias  : str = "MeasureValue",
        filters        : dict | None = None,
    ) -> pd.DataFrame:
        """
        Reconstructs SUMMARIZECOLUMNS DAX for grouped visuals
        (pie, bar, column, table matrix).
        Returns the same data Power BI renders in the visual.
        """
        group_ref = (group_by_column or "").strip()
        if not group_ref:
            raise ValueError("group_by_column is required")

        def _quote_table(tbl: str) -> str:
            """Wrap table name in single quotes if it contains spaces or is not already quoted."""
            tbl = tbl.strip().strip("'")
            if " " in tbl:
                return f"'{tbl}'"
            return tbl

        def _qualify(tbl: str, col: str) -> str:
            """Build a fully-qualified DAX column ref with correct quoting."""
            return f"{_quote_table(tbl)}[{col.strip()}]"

        if "[" in group_ref and "]" in group_ref:
            # Already qualified — e.g. "Medical Dimension[Category]"
            # Re-parse and re-quote to guarantee correct syntax
            tbl_part = group_ref.split("[", 1)[0].strip()
            col_part = group_ref.split("[", 1)[1].rstrip("]").strip()
            dax_group_col = _qualify(tbl_part, col_part)
        else:
            if not table:
                raise ValueError("table is required when group_by_column is not fully qualified")
            dax_group_col = _qualify(table, group_ref)

        # Quoted table name for use in FILTER / ALL clauses
        quoted_table = _quote_table(table) if table else dax_group_col.split("[")[0]

        filter_clause = ""
        if filters:
            parts = [
                f"{col} = {val!r}" if isinstance(val, str) else f"{col} = {val}"
                for col, val in filters.items()
            ]
            filter_clause = f",\n    FILTER(ALL({quoted_table}), {' && '.join(parts)})"

        dax = f"""
EVALUATE
SUMMARIZECOLUMNS (
    {dax_group_col}{filter_clause},
    "{measure_alias}", {measure_dax}
)
ORDER BY {dax_group_col} ASC
"""
        return self._run_dax(dax)

    # ── Pie chart (adds % column) ──────────────────────────────────────────────
    def extract_pie_chart(
        self,
        table          : str,
        group_by_column: str,
        measure_dax    : str,
        measure_alias  : str = "TotalValue",
    ) -> pd.DataFrame:
        df = self.extract_visual_grouped(table, group_by_column, measure_dax, measure_alias)
        if measure_alias in df.columns:
            total            = df[measure_alias].sum()
            df["Percentage"] = (df[measure_alias] / total * 100).round(4)
        return df