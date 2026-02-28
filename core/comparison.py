"""
Comparison Engine
Compares Power BI DAX results against SQL Server query results.
Supports: scalar measures and grouped/visual (row-by-row) comparisons.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional
import pandas as pd


# ── Result dataclass ──────────────────────────────────────────────────────────

@dataclass
class ComparisonResult:
    name           : str
    validation_type: str                  # "Scalar" | "Visual"
    status         : str                  # "PASS" | "WARN" | "FAIL" | "SKIP"
    notes          : str = ""

    # Scalar fields
    pbi_scalar     : Optional[float] = None
    sql_scalar     : Optional[float] = None
    diff_pct       : float = 0.0

    # Visual (grouped) fields
    total_rows     : int = 0
    mismatch_rows  : int = 0
    max_diff_pct   : float = 0.0
    mismatches     : list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "name"           : self.name,
            "validation_type": self.validation_type,
            "status"         : self.status,
            "notes"          : self.notes,
            "pbi_scalar"     : self.pbi_scalar,
            "sql_scalar"     : self.sql_scalar,
            "diff_pct"       : round(self.diff_pct, 4),
            "total_rows"     : self.total_rows,
            "mismatch_rows"  : self.mismatch_rows,
            "max_diff_pct"   : round(self.max_diff_pct, 4),
            "mismatches"     : self.mismatches[:20],  # cap at 20 rows for UI
        }


# ── Engine ────────────────────────────────────────────────────────────────────

class ComparisonEngine:
    """
    Compares Power BI results against SQL results with a configurable
    tolerance percentage. Results within tolerance → PASS; slightly over → WARN;
    significantly over → FAIL.
    """

    def __init__(self, tolerance_pct: float = 1.0, warn_pct: float = 0.5):
        """
        Args:
            tolerance_pct: Percentage difference at or below which → PASS.
            warn_pct:      Percentage at or below which → WARN (must be < tolerance_pct).
        """
        self.tolerance_pct = tolerance_pct
        self.warn_pct      = min(warn_pct, tolerance_pct)

    # ── Scalar ────────────────────────────────────────────────────────────────

    def compare_scalar(
        self,
        name      : str,
        pbi_value : float,
        sql_value : float,
    ) -> ComparisonResult:
        """
        Compare two scalar float values.
        Difference is computed as:
            abs(pbi - sql) / max(abs(pbi), 1) * 100
        """
        diff_pct = _pct_diff(pbi_value, sql_value)

        if diff_pct <= self.warn_pct:
            status = "PASS"
            notes  = f"Values match within {self.warn_pct}% tolerance."
        elif diff_pct <= self.tolerance_pct:
            status = "WARN"
            notes  = f"Small difference ({diff_pct:.2f}%) — within warning threshold."
        else:
            status = "FAIL"
            notes  = f"Difference {diff_pct:.2f}% exceeds tolerance {self.tolerance_pct}%."

        return ComparisonResult(
            name            = name,
            validation_type = "Scalar",
            status          = status,
            notes           = notes,
            pbi_scalar      = pbi_value,
            sql_scalar      = sql_value,
            diff_pct        = diff_pct,
        )

    # ── Grouped / Visual ─────────────────────────────────────────────────────

    def compare_grouped(
        self,
        name     : str,
        pbi_df   : pd.DataFrame,
        sql_df   : pd.DataFrame,
        join_key : str,
        value_col: str,
    ) -> ComparisonResult:
        """
        Row-by-row comparison of two DataFrames joined on join_key.
        Finds the value_col in each side using fuzzy column matching.
        """
        if pbi_df.empty and sql_df.empty:
            return ComparisonResult(
                name="", validation_type="Visual", status="SKIP",
                notes="Both PBI and SQL returned no rows."
            )

        # ── Fuzzy-match the join key column in each DF ────────────────────
        pbi_key = _find_col_fuzzy(pbi_df.columns, join_key)
        sql_key = _find_col_fuzzy(sql_df.columns, join_key)

        if not pbi_key or not sql_key:
            return ComparisonResult(
                name            = name,
                validation_type = "Visual",
                status          = "SKIP",
                notes           = (
                    f"Cannot find join key '{join_key}' in DataFrames. "
                    f"PBI cols: {list(pbi_df.columns)} | SQL cols: {list(sql_df.columns)}"
                ),
            )

        # ── Fuzzy-match the value column ──────────────────────────────────
        pbi_val = _find_col_fuzzy(pbi_df.columns, value_col)
        sql_val = _find_col_fuzzy(sql_df.columns, value_col)

        if not pbi_val or not sql_val:
            return ComparisonResult(
                name            = name,
                validation_type = "Visual",
                status          = "SKIP",
                notes           = (
                    f"Cannot find value column '{value_col}' in DataFrames. "
                    f"PBI cols: {list(pbi_df.columns)} | SQL cols: {list(sql_df.columns)}"
                ),
            )

        # ── Normalise and merge ───────────────────────────────────────────
        pbi_clean = pbi_df[[pbi_key, pbi_val]].rename(
            columns={pbi_key: "_key", pbi_val: "_pbi"}
        )
        sql_clean = sql_df[[sql_key, sql_val]].rename(
            columns={sql_key: "_key", sql_val: "_sql"}
        )

        pbi_clean["_key"] = pbi_clean["_key"].astype(str).str.strip()
        sql_clean["_key"] = sql_clean["_key"].astype(str).str.strip()

        merged = pd.merge(pbi_clean, sql_clean, on="_key", how="outer").fillna(0)

        # ── Row-level comparison ──────────────────────────────────────────
        merged["_pbi"] = pd.to_numeric(merged["_pbi"], errors="coerce").fillna(0)
        merged["_sql"] = pd.to_numeric(merged["_sql"], errors="coerce").fillna(0)
        merged["_diff_pct"] = merged.apply(
            lambda r: _pct_diff(r["_pbi"], r["_sql"]), axis=1
        )

        mismatches_df = merged[merged["_diff_pct"] > self.tolerance_pct].copy()
        mismatches_df = mismatches_df.rename(columns={
            "_key": join_key,
            "_pbi": f"PBI_{value_col}",
            "_sql": f"SQL_{value_col}",
            "_diff_pct": "Diff_%",
        }).round(4)

        total_rows     = len(merged)
        mismatch_rows  = len(mismatches_df)
        max_diff_pct   = float(merged["_diff_pct"].max()) if total_rows else 0.0

        if mismatch_rows == 0:
            status = "PASS"
            notes  = f"All {total_rows} rows match within {self.tolerance_pct}% tolerance."
        elif mismatch_rows / max(total_rows, 1) <= 0.05:
            status = "WARN"
            notes  = f"{mismatch_rows}/{total_rows} rows differ (≤5% of total)."
        else:
            status = "FAIL"
            notes  = f"{mismatch_rows}/{total_rows} rows differ — exceeds tolerance."

        return ComparisonResult(
            name            = name,
            validation_type = "Visual",
            status          = status,
            notes           = notes,
            total_rows      = total_rows,
            mismatch_rows   = mismatch_rows,
            max_diff_pct    = max_diff_pct,
            mismatches      = mismatches_df.to_dict(orient="records"),
        )


# ── Private helpers ────────────────────────────────────────────────────────────

def _pct_diff(a: float, b: float) -> float:
    """Percentage difference relative to the larger magnitude."""
    denom = max(abs(a), abs(b), 1e-9)
    return round(abs(a - b) / denom * 100, 6)


def _find_col_fuzzy(columns, target: str) -> str | None:
    """
    Find a column in a DataFrame that best matches `target`.
    Priority: exact match → case-insensitive → strip brackets → contains.
    """
    target_clean = target.strip().strip("[]").lower()
    cols_lower   = [c.lower().strip().strip("[]") for c in columns]

    # 1. Exact
    if target in columns:
        return target

    # 2. Case-insensitive exact
    for orig, low in zip(columns, cols_lower):
        if low == target_clean:
            return orig

    # 3. Contains
    for orig, low in zip(columns, cols_lower):
        if target_clean in low or low in target_clean:
            return orig

    return None