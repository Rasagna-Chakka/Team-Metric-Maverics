"""
Groq AI Client
- Receives full Power BI model context AND full SQL DB schema
- Handles: scalar measures, grouped visuals, dimension suggestions
"""
import json
from groq import Groq
from config import GroqConfig


_SYSTEM_PROMPT = (
    "You are a Senior BI/SQL Engineer specialising in translating Power BI DAX into "
    "SQL Server T-SQL. You receive the full Power BI semantic model AND the full SQL "
    "database schema before every task. You ALWAYS return raw JSON with no markdown "
    "fences, no prose. Your SQL must be executable on SQL Server as-is."
)


class AIClient:

    def __init__(self, config: GroqConfig):
        self.client   = Groq(api_key=config.api_key)
        self.model_id = config.model_id   # "groq/compound"

    def _chat(self, prompt: str) -> dict:
        resp = self.client.chat.completions.create(
            model       = self.model_id,
            messages    = [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user",   "content": prompt},
            ],
            temperature = 0,
        )
        content = resp.choices[0].message.content.strip()
        if "```json" in content:
            content = content.split("```json")[1].split("```")[0].strip()
        elif "```" in content:
            content = content.split("```")[1].split("```")[0].strip()
        return json.loads(content)

    # ── Build Power BI context block ──────────────────────────────────────────
    @staticmethod
    def _pbi_context_block(ctx: dict) -> str:
        tables        = ctx.get("tables", [])
        columns       = ctx.get("columns", [])
        relationships = ctx.get("relationships", [])

        col_lines = "\n".join(
            f"  {c['table']}[{c['column']}]  ({c['data_type']})"
            for c in columns[:80]
        )
        rel_lines = "\n".join(
            f"  {r['from_table']} → {r['to_table']}  (cross-filter: {r['cross_filter']})"
            for r in relationships
        ) or "  (none)"

        return f"""
╔══ POWER BI SEMANTIC MODEL ══════════════════════════════════════╗
  Tables      : {', '.join(tables)}

  Columns (Table[Column] — PBI DataType):
{col_lines}

  Relationships:
{rel_lines}
╚═════════════════════════════════════════════════════════════════╝"""

    # ── Build SQL DB context block ────────────────────────────────────────────
    @staticmethod
    def _sql_context_block(db_schema: dict) -> str:
        schema      = db_schema.get("schema", {})
        row_counts  = db_schema.get("row_counts", {})

        lines = []
        for tbl, cols in schema.items():
            rc = row_counts.get(tbl, "?")
            lines.append(f"\n  TABLE: [{tbl}]  ({rc:,} rows)" if isinstance(rc, int) and rc >= 0
                         else f"\n  TABLE: [{tbl}]")
            for c in cols:
                null_flag = "" if c["nullable"] == "YES" else " NOT NULL"
                lines.append(f"    • {c['column']}  {c['data_type'].upper()}{null_flag}")

        return f"""
╔══ SQL SERVER DATABASE SCHEMA ═══════════════════════════════════╗{''.join(lines)}
╚═════════════════════════════════════════════════════════════════╝"""

    # ── SUMX pre-processor (fast-path, no LLM needed) ────────────────────────
    @staticmethod
    def _try_translate_sumx(dax: str) -> str | None:
        """
        Fast-path translator for the most common SUMX patterns.
        Returns a SQL fragment (just the aggregate expression, no SELECT/FROM)
        if the pattern is recognised, else None so the LLM takes over.

        Handles:
          SUMX(Table, T[A] * T[B])   →  SUM(TRY_CAST(A AS FLOAT) * TRY_CAST(B AS FLOAT))
          SUMX(Table, T[A] / T[B])   →  SUM(CASE WHEN B=0 THEN 0 ELSE CAST(A)/B END)
          SUMX(Table, T[A] + T[B])   →  SUM(TRY_CAST(A AS FLOAT) + TRY_CAST(B AS FLOAT))
          SUMX(Table, T[A] - T[B])   →  SUM(TRY_CAST(A AS FLOAT) - TRY_CAST(B AS FLOAT))
        """
        import re
        dax_clean = dax.strip()

        # Match: SUMX(TableName, Left OP Right)  where Left/Right are T[Col] refs
        pattern = re.compile(
            r"SUMX\s*\(\s*(?:FILTER\s*\([^,]+,\s*[^)]+\)|[\w\s]+)\s*,"
            r"\s*([\w\s]*\[[\w\s]+\])\s*([*+\-/])\s*([\w\s]*\[[\w\s]+\])\s*\)",
            re.IGNORECASE,
        )
        m = pattern.search(dax_clean)
        if not m:
            return None

        def bare(col_ref: str) -> str:
            """'Sales[Quantity]' → 'Quantity'"""
            return col_ref.split("[")[-1].rstrip("]").strip()

        left_col  = bare(m.group(1))
        operator  = m.group(2).strip()
        right_col = bare(m.group(3))

        l_cast = f"TRY_CAST({left_col} AS FLOAT)"
        r_cast = f"TRY_CAST({right_col} AS FLOAT)"

        if operator == "/":
            expr = f"CASE WHEN {r_cast} = 0 THEN 0 ELSE {l_cast} / {r_cast} END"
        else:
            expr = f"{l_cast} {operator} {r_cast}"

        return f"SUM({expr})"


    def generate_scalar_sql(
        self,
        model_context: dict,
        db_schema    : dict,
        measure      : dict,
    ) -> str:
        import re
        dax    = measure.get("dax", "").strip()
        tables = list(db_schema.get("schema", {}).keys())

        # ── Fast-path: recognise simple SUMX(Table, A op B) patterns ─────────
        fast_agg = self._try_translate_sumx(dax)
        if fast_agg:
            filter_match = re.search(
                r"SUMX\s*\(\s*FILTER\s*\(\s*([\w\s]+)\s*,\s*([\w\s\[\]\"'=<>!]+)\s*\)",
                dax, re.IGNORECASE,
            )
            if filter_match:
                tbl_name      = filter_match.group(1).strip()
                condition     = filter_match.group(2).strip()
                condition_sql = re.sub(
                    r'[\w\s]*\[([\w\s]+)\]\s*=\s*"([^"]*)"',
                    lambda mm: f"{mm.group(1)} = '{mm.group(2)}'",
                    condition,
                )
                sql_table = next((t for t in tables if t.lower() == tbl_name.lower()), tbl_name)
                return f"SELECT {fast_agg} FROM {sql_table} WHERE {condition_sql}"
            else:
                tbl_match  = re.search(r"SUMX\s*\(\s*([\w]+)\s*,", dax, re.IGNORECASE)
                tbl_name   = tbl_match.group(1).strip() if tbl_match else (tables[0] if tables else "")
                sql_table  = next((t for t in tables if t.lower() == tbl_name.lower()), tbl_name)
                return f"SELECT {fast_agg} FROM {sql_table}"

        pbi_block = self._pbi_context_block(model_context)
        sql_block = self._sql_context_block(db_schema)

        prompt = f"""
{pbi_block}

{sql_block}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
TASK: Convert this Power BI DAX measure to equivalent SQL Server T-SQL.

MEASURE NAME : {measure['name']}
DAX FORMULA  : {dax}
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

CRITICAL DAX → SQL TRANSLATION RULES (follow exactly):

⚑ SUMX  — most commonly mishandled:
  SUMX(Table, Table[Col1] * Table[Col2])
    → SELECT SUM(TRY_CAST(Col1 AS FLOAT) * TRY_CAST(Col2 AS FLOAT)) FROM Table

  SUMX(Table, Table[Col1] / Table[Col2])
    → SELECT SUM(CASE WHEN TRY_CAST(Col2 AS FLOAT)=0 THEN 0
                      ELSE TRY_CAST(Col1 AS FLOAT) / TRY_CAST(Col2 AS FLOAT)
                 END) FROM Table

  SUMX(Table, Table[Col1] + Table[Col2])
    → SELECT SUM(TRY_CAST(Col1 AS FLOAT) + TRY_CAST(Col2 AS FLOAT)) FROM Table

  SUMX(FILTER(Table, condition), Table[Col1] * Table[Col2])
    → SELECT SUM(TRY_CAST(Col1 AS FLOAT) * TRY_CAST(Col2 AS FLOAT))
       FROM Table WHERE <condition translated>

  KEY RULE: SUMX iterates row by row — the inner expression MUST be preserved
  exactly as a per-row calculation inside the SUM(), NOT simplified to SUM of
  a single column.
  WRONG: SELECT SUM(Amount) FROM Sales          ← drops the row formula
  RIGHT: SELECT SUM(Quantity * Amount) FROM Sales  ← preserves the row formula

⚑ AVERAGEX(Table, expr)
    → SELECT AVG(TRY_CAST(<expr> AS FLOAT)) FROM Table

⚑ MAXX / MINX(Table, expr)
    → SELECT MAX/MIN(TRY_CAST(<expr> AS FLOAT)) FROM Table

⚑ COUNTX(Table, expr)
    → SELECT COUNT(<expr>) FROM Table

⚑ Standard aggregates:
  SUM(T[Col])              → SUM(TRY_CAST(Col AS FLOAT))
  AVERAGE(T[Col])          → AVG(TRY_CAST(Col AS FLOAT))
  MAX(T[Col])              → MAX(TRY_CAST(Col AS FLOAT))
  MIN(T[Col])              → MIN(TRY_CAST(Col AS FLOAT))
  DISTINCTCOUNT(T[Col])    → COUNT(DISTINCT Col)
  COUNTROWS(T)             → COUNT(*)

⚑ CALCULATE / FILTER:
  CALCULATE(expr, T[Col]="val")    → expr + WHERE Col = 'val'
  CALCULATE(expr, FILTER(T,cond)) → expr + WHERE <cond>

⚑ Other:
  RELATED(T[Col])          → JOIN or same-table column
  DIVIDE(a, b)             → CASE WHEN b=0 THEN 0 ELSE CAST(a AS FLOAT)/b END
  IF(cond, a, b)           → CASE WHEN cond THEN a ELSE b END
  BLANK()                  → NULL
  YEAR(T[DateCol])         → YEAR(DateCol)

GENERAL RULES:
1. AVAILABLE SQL TABLES: {tables} — use exact names, do NOT invent names.
2. Only use columns that exist in the SQL schema above.
3. Wrap ALL numeric columns in TRY_CAST(col AS FLOAT).
4. Return EXACTLY one scalar numeric value.
5. Use correct SQL Server JOIN syntax if multiple tables are needed.

Return JSON only: {{"sql": "SELECT ..."}}
"""
        try:
            return self._chat(prompt).get("sql", "SELECT 0")
        except Exception as e:
            return f"-- AI error: {e}\nSELECT 0"

    # ── Visual DAX → GROUP BY SQL ─────────────────────────────────────────────
    def generate_visual_sql(
        self,
        model_context  : dict,
        db_schema      : dict,
        group_by_column: str,
        measure_dax    : str,
        measure_alias  : str,
        include_pct    : bool = False,
        filter_context : dict | None = None,
    ) -> str:
        import re
        tables         = list(db_schema.get("schema", {}).keys())
        filter_context = filter_context or {}
        filter_json    = json.dumps(filter_context, ensure_ascii=True)

        # ── Fast-path: resolve SUMX inner expression for the GROUP BY agg ────
        fast_agg = self._try_translate_sumx(measure_dax)

        pbi_block = self._pbi_context_block(model_context)
        sql_block = self._sql_context_block(db_schema)
        pct_rule  = (
            "\n6. Add percentage: SUM(value) * 100.0 / SUM(SUM(value)) OVER () AS Percentage"
            if include_pct else ""
        )
        # Inject the pre-resolved aggregate into the prompt so the LLM
        # only needs to handle the GROUP BY structure, not the formula itself
        sumx_hint = (
            f"\n⚑ PRE-RESOLVED AGGREGATE: The measure DAX above translates to:\n"
            f"  {fast_agg}\n  Use this exact expression in the SELECT — do NOT simplify it.\n"
        ) if fast_agg else ""

        prompt = f"""
{pbi_block}

{sql_block}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
TASK: Convert this Power BI visual into a SQL GROUP BY query.

GROUP BY COLUMN : {group_by_column}
MEASURE DAX     : {measure_dax}
RESULT ALIAS    : {measure_alias}
FILTER CONTEXT  : {filter_json}
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

CRITICAL DAX → SQL TRANSLATION RULES (follow exactly):
{sumx_hint}
⚑ SUMX  — the most commonly mishandled function:
  SUMX(Table, Table[Col1] * Table[Col2])
    → SUM(TRY_CAST(Col1 AS FLOAT) * TRY_CAST(Col2 AS FLOAT))

  SUMX(Table, Table[Col1] / Table[Col2])
    → SUM(CASE WHEN TRY_CAST(Col2 AS FLOAT)=0 THEN 0
               ELSE TRY_CAST(Col1 AS FLOAT)/TRY_CAST(Col2 AS FLOAT) END)

  SUMX(Table, Table[Col1] + Table[Col2])
    → SUM(TRY_CAST(Col1 AS FLOAT) + TRY_CAST(Col2 AS FLOAT))

  KEY RULE: SUMX iterates row by row — preserve the FULL inner expression
  inside SUM(). Never simplify to SUM of a single column.
  WRONG: SUM(TRY_CAST(Amount AS FLOAT))           ← drops Quantity
  RIGHT: SUM(TRY_CAST(Quantity AS FLOAT) * TRY_CAST(Amount AS FLOAT))

⚑ Standard aggregates:
  SUM(T[Col])           → SUM(TRY_CAST(Col AS FLOAT))
  AVERAGE(T[Col])       → AVG(TRY_CAST(Col AS FLOAT))
  DISTINCTCOUNT(T[Col]) → COUNT(DISTINCT Col)
  COUNTROWS(T)          → COUNT(*)

⚑ CALCULATE / FILTER → WHERE clause (add to existing GROUP BY query).

⚑ DIVIDE(a,b) → CASE WHEN b=0 THEN 0 ELSE CAST(a AS FLOAT)/b END

GROUP BY RULES:
1. AVAILABLE SQL TABLES: {tables} — exact names only.
2. GROUP BY {group_by_column}, ORDER BY {group_by_column} ASC.
3. Translate the MEASURE DAX exactly using the rules above.
4. Apply FILTER CONTEXT as WHERE conditions.
5. Use JOINs only if the dimension is in a different table than the measure columns.{pct_rule}

Return JSON only: {{"sql": "SELECT {group_by_column}, <measure> AS {measure_alias} FROM ... GROUP BY {group_by_column} ORDER BY {group_by_column} ASC"}}
"""
        try:
            return self._chat(prompt).get("sql", "SELECT 0")
        except Exception as e:
            return f"-- AI error: {e}\nSELECT 0"

    # ── Resolve unqualified visual fields to DAX references ──────────────────
    def resolve_visual_to_dax(
        self,
        model_context  : dict | None = None,
        db_schema      : dict | None = None,
        visual_name    : str = "",
        visual_type    : str = "",
        dimension      : str = "",
        measure        : str = "",
        visual_spec    : dict | None = None,
        all_measures   : list | None = None,
        **kwargs,
    ) -> dict:
        """
        Resolves an unqualified / partially-qualified visual dimension and measure
        into fully-qualified DAX references that can be used in SUMMARIZECOLUMNS.

        Returns a dict:
        {
            "table"         : "TableName",          # PBI table for the dimension
            "group_by_column": "TableName[Column]",  # fully-qualified dimension
            "measure_dax"   : "SUM(TableName[Col])", # valid DAX expression
            "measure_alias" : "ShortLabel",
            "include_pct"   : false
        }
        """
        # Normalise missing positional args
        model_context = model_context or {}
        db_schema     = db_schema     or {}

        # Allow caller to pass a single visual_spec dict instead of individual args
        if visual_spec is not None:
            visual_name = visual_spec.get("visual_name", visual_name)
            visual_type = visual_spec.get("visual_type", visual_type)
            dimension   = visual_spec.get("dimension",   dimension)
            measure     = visual_spec.get("measure",     measure)

        pbi_block = self._pbi_context_block(model_context)
        sql_block = self._sql_context_block(db_schema)

        # Build measures hint — prefer explicit all_measures list, fallback to model_context
        measures = all_measures if all_measures is not None else model_context.get("measures", [])
        measures_hint = "\n".join(
            f"  {m['name']} = {m['dax']}" for m in measures[:40]
            if isinstance(m, dict) and m.get("name") and m.get("dax")
        ) or "  (none provided)"

        prompt = f"""
{pbi_block}

  Measures:
{measures_hint}

{sql_block}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
TASK: A Power BI visual has unqualified or partially-qualified field references.
Resolve them to fully-qualified DAX references using the semantic model above.

VISUAL NAME  : {visual_name}
VISUAL TYPE  : {visual_type}
DIMENSION    : {dimension}
MEASURE      : {measure}
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

RULES:
1. Find which PBI table contains the dimension column (exact match first,
   then case-insensitive, then partial). Use the columns list above.
2. Produce a fully-qualified dimension_ref: "TableName[ColumnName]".
   CRITICAL: If the table name contains spaces, wrap it in single quotes:
   CORRECT:   'Medical Dimension'[Category]
   INCORRECT: Medical Dimension[Category]
3. For measure_dax — you MUST always return the full executable DAX expression,
   NEVER just the measure name. Follow this priority:
   a) If the measure string already contains "(" → it is a DAX expression, use it as-is
      (but ensure table names with spaces are single-quoted).
   b) If the measure string matches a named measure in the Measures list above →
      copy that measure's FULL DAX formula into measure_dax.
   c) If the measure is just a plain column name → wrap it: SUM(TableName[ColumnName]).
   WRONG:  "measure_dax": "Total Sales"          ← bare name, will break DAX
   CORRECT: "measure_dax": "SUMX(Sales,Sales[Quantity]*Sales[Amount])"  ← full DAX
4. Set include_pct to true only for pie/donut chart types.
5. Return the PBI table name in "dimension_table", the bare column name in "dimension_column",
   the fully-qualified DAX ref in "dimension_ref",
   and the bare SQL column name (no brackets) in "sql_dimension_column".
6. Set confidence to "high" if you matched exact names, "low" if you guessed.

Return JSON only — no markdown, no prose:
{{
  "dimension_table"     : "TableName",
  "dimension_column"    : "ColumnName",
  "dimension_ref"       : "TableName[ColumnName]",
  "sql_dimension_column": "ColumnName",
  "measure_dax"         : "DAX expression",
  "measure_alias"       : "ShortLabel",
  "confidence"          : "high"
}}
"""
        try:
            result = self._chat(prompt)
            # Derive any missing keys from what we do have
            dim_table  = result.get("dimension_table",  "")
            dim_col    = result.get("dimension_column", "")
            dim_ref    = result.get("dimension_ref",    "")
            # Back-fill dimension_ref if missing
            if not dim_ref and dim_table and dim_col:
                result["dimension_ref"] = f"{dim_table}[{dim_col}]"
            # Back-fill column from ref if missing
            if not dim_col and dim_ref and "[" in dim_ref:
                result["dimension_column"] = dim_ref.split("[", 1)[1].rstrip("]")
            # Back-fill table from ref if missing
            if not dim_table and dim_ref and "[" in dim_ref:
                result["dimension_table"] = dim_ref.split("[", 1)[0].strip()
            result.setdefault("dimension_table",      "")
            result.setdefault("dimension_column",     dimension)
            result.setdefault("dimension_ref",        dimension)
            result.setdefault("sql_dimension_column", result.get("dimension_column", dimension))
            result.setdefault("measure_dax",          measure)
            result.setdefault("measure_alias",        "Value")
            result.setdefault("confidence",           "high")
            return result
        except Exception as e:
            dim_col = dimension.split("[")[-1].rstrip("]") if "[" in dimension else dimension
            dim_tbl = dimension.split("[")[0].strip()      if "[" in dimension else ""
            return {
                "dimension_table"     : dim_tbl,
                "dimension_column"    : dim_col,
                "dimension_ref"       : dimension,
                "sql_dimension_column": dim_col,
                "measure_dax"         : measure,
                "measure_alias"       : "Value",
                "confidence"          : "low",
                "error"               : str(e),
            }

    # ── Suggest visual dimensions ─────────────────────────────────────────────
    def suggest_visual_dimensions(
        self,
        model_context: dict,
        db_schema    : dict,
    ) -> list[dict]:
        pbi_block = self._pbi_context_block(model_context)
        sql_block = self._sql_context_block(db_schema)

        prompt = f"""
{pbi_block}

{sql_block}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
TASK: Suggest up to 4 meaningful visual validations (dimension × measure pairs)
that would appear in a typical Power BI dashboard for this dataset.

For each suggestion:
- Pick a dimension column that exists in the SQL schema
- Write a DAX measure expression referencing the correct PBI table/column
- Choose visual_type: "pie" or "bar"

Return JSON only:
{{
  "suggestions": [
    {{
      "dimension_column": "exact SQL column name",
      "measure_dax"     : "SUM(TableName[ColumnName])",
      "measure_alias"   : "ShortLabel",
      "visual_type"     : "pie|bar",
      "visual_name"     : "Human readable chart title"
    }}
  ]
}}
"""
        try:
            return self._chat(prompt).get("suggestions", [])
        except Exception:
            return []