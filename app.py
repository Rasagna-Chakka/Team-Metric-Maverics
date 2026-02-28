"""
Power BI Validation Engine — Flask Web Application
Real-time streaming validation with visual-level support
"""
import os, sys, json, time, queue, threading, re
from dotenv import load_dotenv
from flask import Flask, render_template, request, jsonify, Response, stream_with_context

load_dotenv()

# ── ADOMD bootstrap ────────────────────────────────────────────────────────────
_DLL_PATH = r"C:\Program Files\Microsoft.NET\ADOMD.NET\170"
sys.path.append(_DLL_PATH)
os.environ["PATH"] += os.pathsep + _DLL_PATH

app = Flask(__name__)
app.secret_key = os.urandom(24)

# ── Imports (files live in clients/ and core/ sub-packages) ───────────────────
from clients.pbi_client        import PowerBIClient
from clients.sql_client        import SQLClient
from clients.ai_client         import AIClient
from clients.pbi_report_client import PowerBIReportClient
from core.comparison            import ComparisonEngine
from config                     import PBI_CFG, GROQ_CFG, PBI_REST_CFG


# ══════════════════════════════════════════════════════════════════════════════
#  SSE Event Stream
# ══════════════════════════════════════════════════════════════════════════════
class EventStream:
    def __init__(self):
        self.q       = queue.Queue()
        self._closed = False
        self._lock   = threading.Lock()

    def push(self, event_type: str, data: dict):
        with self._lock:
            if self._closed:
                return
            self.q.put({"type": event_type, "data": data})

    def push_log(self, message: str, level: str = "info"):
        self.push("log", {"message": message, "level": level})

    def push_done(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self.q.put(None)

    def generate(self):
        while True:
            item = self.q.get()
            if item is None:
                yield 'data: {"type": "done"}\n\n'
                break
            yield f"data: {json.dumps(item)}\n\n"


_streams      : dict[str, EventStream]       = {}
_cancel_events: dict[str, threading.Event]   = {}


def _sleep_with_cancel(cancel_event: threading.Event, seconds: float, step: float = 0.1):
    elapsed = 0.0
    while elapsed < seconds:
        if cancel_event.is_set():
            raise InterruptedError("Validation stopped by user.")
        chunk   = min(step, seconds - elapsed)
        time.sleep(chunk)
        elapsed += chunk


def _normalize_filter_context(raw) -> dict:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = {}
    if not isinstance(raw, dict):
        raw = {}
    return {
        "global_filters"          : raw.get("global_filters")           if isinstance(raw.get("global_filters"),           dict) else {},
        "page_filters"            : raw.get("page_filters")             if isinstance(raw.get("page_filters"),             dict) else {},
        "visual_filters_by_name"  : {str(k): v for k, v in raw.get("visual_filters_by_name", {}).items() if isinstance(v, dict)},
    }


def _parse_dimension_ref(dimension_ref: str) -> tuple[str, str]:
    ref = (dimension_ref or "").strip()
    if not ref:
        return "", ""
    if "[" in ref and "]" in ref:
        table = ref.split("[", 1)[0].strip().strip("'").strip("[]")
        col   = ref.split("[", 1)[1].split("]", 1)[0].strip()
        return table, col
    if "." in ref:
        table, col = ref.split(".", 1)
        return table.strip().strip("'").strip("[]"), col.strip().strip("[]")
    return "", ref.strip().strip("[]")


def _safe_alias(name: str) -> str:
    alias = re.sub(r"[^0-9a-zA-Z_]+", "_", (name or "").strip()).strip("_")
    if alias and alias[0].isdigit():
        alias = f"M_{alias}"
    return alias or "MeasureValue"


def _norm_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").strip().lower())


def _first_non_empty(item: dict, keys: list[str]):
    for key in keys:
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _normalize_visual_specs(raw_specs, all_measures: list[dict]) -> tuple[list[dict], list[dict]]:
    if isinstance(raw_specs, str):
        try:
            raw_specs = json.loads(raw_specs)
        except Exception:
            raw_specs = []
    if isinstance(raw_specs, dict):
        raw_specs = [raw_specs]
    if not isinstance(raw_specs, list):
        raw_specs = []

    dax_by_measure_exact = {}
    dax_by_measure_norm  = {}
    for m in all_measures:
        name = str(m.get("name", "")).strip()
        dax  = str(m.get("dax",  "")).strip()
        if not name or not dax:
            continue
        dax_by_measure_exact[name]             = dax
        dax_by_measure_norm[_norm_key(name)]   = dax

    normalized, rejected = [], []
    for idx, item in enumerate(raw_specs):
        if not isinstance(item, dict):
            rejected.append({"index": idx, "reason": "visual item is not an object"})
            continue

        visual_name = str(
            item.get("visual_name") or item.get("title") or item.get("name") or f"Visual_{idx + 1}"
        ).strip()
        visual_type = str(item.get("visual_type") or "bar").strip().lower()
        if visual_type not in {"pie", "bar", "column", "table"}:
            visual_type = "bar"

        dimension_ref = str(_first_non_empty(
            item, ["dimension", "dimension_column", "group_by", "groupBy", "category", "axis", "x_axis", "legend"]
        )).strip()
        dimension_table, dimension_column = _parse_dimension_ref(dimension_ref)

        measure_name = str(_first_non_empty(
            item, ["measure_name", "measure", "value_measure", "y_axis_measure", "measureLabel"]
        )).strip()
        if not measure_name and isinstance(item.get("values"), list) and item.get("values"):
            first_val = item["values"][0]
            if isinstance(first_val, str):
                measure_name = first_val.strip()

        measure_dax = str(_first_non_empty(
            item, ["measure_dax", "dax", "dax_expression", "measure_expression"]
        )).strip()
        if not measure_dax and measure_name:
            measure_dax = (
                dax_by_measure_exact.get(measure_name)
                or dax_by_measure_norm.get(_norm_key(measure_name), "")
            )

        measure_alias    = _safe_alias(str(item.get("measure_alias") or item.get("value_alias") or measure_name or "MeasureValue"))
        sql_dim_col      = str(item.get("sql_dimension_column") or dimension_column).strip()
        filters          = item.get("filters") if isinstance(item.get("filters"), dict) else None

        if not dimension_column or not measure_dax:
            reason = []
            if not dimension_column:
                reason.append("missing dimension")
            if not measure_dax:
                reason.append("missing measure_dax (and measure_name did not map)")
            rejected.append({
                "index"      : idx,
                "visual_name": visual_name,
                "reason"     : ", ".join(reason),
                "keys"       : sorted(list(item.keys())),
            })
            continue

        normalized.append({
            "visual_name"         : visual_name,
            "visual_type"         : visual_type,
            "dimension_table"     : dimension_table,
            "dimension_column"    : dimension_column,
            "dimension_ref"       : f"{dimension_table}[{dimension_column}]" if dimension_table else dimension_column,
            "sql_dimension_column": sql_dim_col,
            "measure_name"        : measure_name,
            "measure_dax"         : measure_dax,
            "measure_alias"       : measure_alias,
            "filters"             : filters,
        })

    return normalized, rejected


# ══════════════════════════════════════════════════════════════════════════════
#  Routes
# ══════════════════════════════════════════════════════════════════════════════
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/list-databases", methods=["POST"])
def list_databases():
    body     = request.json or {}
    server   = body.get("server", "").strip()
    driver   = body.get("driver",  "ODBC Driver 17 for SQL Server")
    trusted  = body.get("trusted",  True)
    username = body.get("username", "")
    password = body.get("password", "")

    if not server:
        return jsonify({"error": "Server name required"}), 400
    try:
        import pyodbc
        if trusted:
            cs = f"DRIVER={{{driver}}};SERVER={server};DATABASE=master;Trusted_Connection=yes;"
        else:
            cs = f"DRIVER={{{driver}}};SERVER={server};DATABASE=master;UID={username};PWD={password};"
        conn = pyodbc.connect(cs, timeout=5)
        rows = conn.cursor().execute(
            "SELECT name FROM sys.databases "
            "WHERE name NOT IN ('master','tempdb','model','msdb') ORDER BY name"
        ).fetchall()
        conn.close()
        return jsonify({"databases": [r[0] for r in rows]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/database-schema", methods=["POST"])
def database_schema():
    body = request.json or {}
    sql  = SQLClient.from_params(
        server   = body.get("server"),
        database = body.get("database"),
        driver   = body.get("driver",  "ODBC Driver 17 for SQL Server"),
        trusted  = body.get("trusted", True),
        username = body.get("username", ""),
        password = body.get("password", ""),
    )
    try:
        return jsonify(sql.get_full_database_schema())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/validate/stream/<run_id>")
def stream_events(run_id):
    stream = _streams.get(run_id)
    if not stream:
        return jsonify({"error": "Unknown run_id"}), 404
    return Response(
        stream_with_context(stream.generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/api/validate/start", methods=["POST"])
def start_validation():
    body         = request.json or {}
    run_id       = f"run_{int(time.time() * 1000)}"
    stream       = EventStream()
    cancel_event = threading.Event()
    _streams[run_id]       = stream
    _cancel_events[run_id] = cancel_event

    thread = threading.Thread(
        target=_run_validation,
        args=(run_id, stream, body, cancel_event),
        daemon=True,
    )
    thread.start()
    return jsonify({"run_id": run_id})


@app.route("/api/validate/stop/<run_id>", methods=["POST"])
def stop_validation(run_id):
    stream       = _streams.get(run_id)
    cancel_event = _cancel_events.get(run_id)
    if not stream or not cancel_event:
        return jsonify({"error": "Unknown run_id"}), 404
    cancel_event.set()
    stream.push_log("⏹ Stop requested. Cancelling validation...", "warn")
    stream.push_done()
    return jsonify({"status": "stopping", "run_id": run_id})


@app.route("/api/report-visuals", methods=["POST"])
def report_visuals():
    """Fetch visuals and filter context from a Power BI report via REST API."""
    body           = request.json or {}
    workspace_name = body.get("workspace",    "").strip()
    report_name    = body.get("report_name",  "").strip()

    if not workspace_name or not report_name:
        return jsonify({"error": "Workspace and report name are required"}), 400

    try:
        client = PowerBIReportClient(PBI_REST_CFG)

        workspace   = client.resolve_workspace(workspace_name)
        fallback_used = False

        if workspace:
            workspace_id = workspace["id"]
            report       = client.get_report_by_name(workspace_id, report_name)
        else:
            report       = client.get_report_by_name_global(report_name)
            workspace_id = report.get("groupId") if isinstance(report, dict) else None
            if report and workspace_id:
                workspace     = {"id": workspace_id, "name": workspace_name}
                fallback_used = True

        if not report:
            available = [w.get("name", "") for w in client.list_workspaces() if w.get("name")]
            preview   = ", ".join(available[:10]) if available else "(none)"
            return jsonify({
                "error": (
                    f"Workspace '{workspace_name}' not found, "
                    f"and report '{report_name}' not found globally."
                ),
                "workspaces_visible_to_app_count"  : len(available),
                "workspaces_visible_to_app_preview": preview,
            }), 404

        if not workspace_id:
            return jsonify({"error": f"Report '{report_name}' found but no groupId returned."}), 404

        report_id      = report["id"]
        visuals        = client.get_visuals_from_report(workspace_id, report_id)
        filter_context = client.get_report_filter_context(workspace_id, report_id)

        spec_list = [
            {
                "visual_name"         : v["visual_name"],
                "visual_type"         : v["visual_type"],
                "dimension"           : v["dimension"],
                "measure_name"        : v["measure"],
                "measure_dax"         : "",
                "sql_dimension_column": v["dimension"].split("[")[-1].strip("]") if "[" in v["dimension"] else v["dimension"],
                "filters"             : v.get("filters") if isinstance(v.get("filters"), dict) else {},
            }
            for v in visuals
        ]

        return jsonify({
            "visuals"       : spec_list,
            "filter_context": filter_context,
            "workspace"     : {"id": workspace_id, "name": workspace.get("name", workspace_name)},
            "report"        : {"id": report_id,    "name": report.get("name", report_name)},
            "fallback_used" : fallback_used,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/report-embed-info", methods=["POST"])
def report_embed_info():
    """Return embed token + URL so the frontend JS SDK can load the report invisibly."""
    body           = request.json or {}
    workspace_name = body.get("workspace",   "").strip()
    report_name    = body.get("report_name", "").strip()

    if not workspace_name or not report_name:
        return jsonify({"error": "Workspace and report name required"}), 400

    try:
        import requests as req_lib
        client    = PowerBIReportClient(PBI_REST_CFG)
        workspace = client.resolve_workspace(workspace_name)

        if not workspace:
            return jsonify({"error": f"Workspace '{workspace_name}' not found"}), 404

        workspace_id = workspace["id"]
        report       = client.get_report_by_name(workspace_id, report_name)
        if not report:
            report = client.get_report_by_name_global(report_name)
            if not report:
                return jsonify({"error": f"Report '{report_name}' not found."}), 404
            workspace_id = report.get("groupId")
            if not workspace_id:
                return jsonify({"error": "Report found but no groupId returned."}), 404

        embed_token_url = (
            f"https://api.powerbi.com/v1.0/myorg/groups/{workspace_id}"
            f"/reports/{report['id']}/GenerateToken"
        )
        token_resp = req_lib.post(
            embed_token_url,
            headers={"Authorization": f"Bearer {client.access_token}", "Content-Type": "application/json"},
            json={"accessLevel": "View"},
        )
        if token_resp.status_code != 200:
            return jsonify({"error": f"Embed Token failed: {token_resp.text}"}), 500

        return jsonify({
            "embed_token": token_resp.json().get("token"),
            "embed_url"  : report["embedUrl"],
            "report_id"  : report["id"],
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ══════════════════════════════════════════════════════════════════════════════
#  Validation Worker
# ══════════════════════════════════════════════════════════════════════════════
def _run_validation(run_id: str, stream: EventStream, config: dict, cancel_event: threading.Event):
    try:
        def ensure_not_cancelled():
            if cancel_event.is_set():
                raise InterruptedError("Validation stopped by user.")

        workspace    = (config.get("workspace") or "").strip() or PBI_CFG.workspace_name
        dataset      = (config.get("dataset")   or "").strip() or PBI_CFG.dataset_name
        server       = config.get("server")   or ""
        database     = config.get("database") or ""
        driver       = config.get("driver")   or "ODBC Driver 17 for SQL Server"
        trusted      = config.get("trusted",   True)
        username     = config.get("username") or ""
        password     = config.get("password") or ""
        measure_filter       = config.get("measure_filter") or []
        raw_visual_specs     = config.get("visual_specs") or config.get("report_visuals") or config.get("visuals") or []
        report_filter_context= _normalize_filter_context(config.get("report_filter_context") or {})

        if not workspace or not dataset:
            raise ValueError("Power BI workspace and dataset are required.")

        # ── 1. Connect to Power BI via XMLA ──────────────────────────────────
        ensure_not_cancelled()
        stream.push_log(f"🔌 Connecting to Power BI semantic model [{workspace} / {dataset}]...", "info")
        pbi = PowerBIClient(workspace, dataset)

        # ── 2. Extract model metadata ─────────────────────────────────────────
        stream.push_log("📐 Extracting model metadata (tables, columns, relationships)...", "info")
        ensure_not_cancelled()
        model_meta = pbi.extract_full_model()
        stream.push("model_meta", model_meta)
        stream.push_log(
            f"✅ Found {len(model_meta['tables'])} tables, "
            f"{len(model_meta['columns'])} columns, "
            f"{len(model_meta['relationships'])} relationships",
            "success",
        )

        # ── 3. Extract measures ───────────────────────────────────────────────
        stream.push_log("📏 Extracting DAX measures from dataset...", "info")
        ensure_not_cancelled()
        all_measures = pbi.extract_measures()
        stream.push_log(f"   ↳ Dataset contains {len(all_measures)} total measures", "info")

        if measure_filter:
            measure_filter_set = set(measure_filter)
            measures = [m for m in all_measures if m["name"] in measure_filter_set]
            if not measures:
                # Filter names don't match any measure in this dataset —
                # likely stale names from a previous report. Validate all.
                measures = all_measures
                stream.push_log(
                    f"   ↳ Filter names didn't match this dataset's measures "
                    f"(stale selection from a previous run) — validating all {len(measures)} measures.",
                    "warn",
                )
            else:
                stream.push_log(f"   ↳ Filtered to {len(measures)} selected measures", "info")
        else:
            measures = all_measures

        stream.push("measures_found", {"measures": measures, "all_measures": all_measures})
        stream.push_log(f"✅ Will validate {len(measures)} measures", "success")

        visual_specs, rejected_visuals = _normalize_visual_specs(raw_visual_specs, all_measures)
        raw_count = len(raw_visual_specs) if isinstance(raw_visual_specs, list) else (1 if raw_visual_specs else 0)
        stream.push_log(f"ℹ Visual payload: raw={raw_count}, usable={len(visual_specs)}, rejected={len(rejected_visuals)}", "info")
        if visual_specs:
            stream.push_log(f"✅ Loaded {len(visual_specs)} visual spec(s)", "success")
        if rejected_visuals:
            preview = rejected_visuals[:3]
            stream.push("visual_rejections", {"items": preview, "total": len(rejected_visuals)})
            stream.push_log(
                f"⚠ {len(rejected_visuals)} visuals rejected: "
                + "; ".join(f"{r.get('visual_name','#'+str(r.get('index')))} => {r.get('reason')}" for r in preview),
                "warn",
            )

        # ── 4. Connect to SQL + discover schema ───────────────────────────────
        ensure_not_cancelled()
        stream.push_log(f"🗄️  Connecting to SQL Server [{server}].[{database}]...", "info")
        sql = SQLClient.from_params(server, database, driver, trusted, username, password)

        stream.push_log("   ↳ Discovering full database schema...", "info")
        db_schema   = sql.get_full_database_schema()
        schema      = db_schema.get("schema", {})
        tables      = list(schema.keys())
        total_cols  = sum(len(v) for v in schema.values())
        stream.push("db_schema", db_schema)
        stream.push_log(f"✅ Found {len(tables)} SQL tables, {total_cols} total columns: {', '.join(tables)}", "success")

        # ── 5. Build AI context ───────────────────────────────────────────────
        ensure_not_cancelled()
        stream.push_log("🧠 Building full context (PBI model + SQL schema) for AI...", "info")
        model_context = {
            "tables"       : model_meta.get("tables",        []),
            "columns"      : model_meta.get("columns",       []),
            "relationships": model_meta.get("relationships", []),
        }
        ai         = AIClient(GROQ_CFG)
        comparator = ComparisonEngine(tolerance_pct=1.0)
        results    = []

        # ── 6. Scalar measure validation ──────────────────────────────────────
        stream.push_log("━━━━ MEASURE VALIDATION ━━━━", "section")
        for idx, m in enumerate(measures):
            ensure_not_cancelled()
            stream.push_log(f"🔢 [{idx+1}/{len(measures)}] Validating: {m['name']}", "info")
            try:
                stream.push_log(f"   ↳ DAX: {m['dax'][:100]}", "dax")
                ensure_not_cancelled()
                pbi_value = pbi.execute_scalar_measure(m["dax"])
                stream.push_log(f"   ↳ PBI result: {pbi_value:,.4f}", "value")

                stream.push_log("   ↳ AI generating SQL with full DB context...", "ai")
                _sleep_with_cancel(cancel_event, 3)
                sql_query = ai.generate_scalar_sql(model_context, db_schema, m)
                stream.push("sql_generated", {"measure": m["name"], "type": "scalar", "sql": sql_query, "dax": m["dax"]})

                stream.push_log("   ↳ Executing SQL...", "info")
                ensure_not_cancelled()
                sql_value = sql.execute_scalar(sql_query)
                stream.push_log(f"   ↳ SQL result: {sql_value:,.4f}", "value")

                result = comparator.compare_scalar(m["name"], pbi_value, sql_value)
                results.append(result.to_dict())
                stream.push("validation_result", result.to_dict())

                icon = "✅" if result.status == "PASS" else ("⚠️" if result.status == "WARN" else "❌")
                stream.push_log(f"   {icon} {result.status}: PBI={pbi_value:,.4f} | SQL={sql_value:,.4f} | Δ={result.diff_pct:.2f}%", result.status.lower())

            except Exception as e:
                err = str(e).split("\n")[0][:200]
                stream.push_log(f"   ⚠️  Skipping '{m['name']}' — {err}", "warn")
                stream.push("sql_generated", {"measure": m["name"], "type": "scalar", "sql": f"-- Skipped: {err}", "dax": m["dax"], "skipped": True})
                stream.push("validation_result", {
                    "name": m["name"], "validation_type": "Scalar", "status": "SKIP",
                    "notes": f"Skipped — {err}", "pbi_scalar": None, "sql_scalar": None,
                    "diff_pct": 0, "total_rows": 0, "mismatch_rows": 0,
                    "max_diff_pct": 0, "mismatches": [],
                })

        # ── 7. Visual validation ──────────────────────────────────────────────
        stream.push_log("━━━━ VISUAL VALIDATION ━━━━", "section")
        stream.push("visual_suggestions", {"suggestions": visual_specs})
        if not visual_specs:
            stream.push_log("⚠ No visual specs provided — skipping visual validation.", "warn")
        else:
            stream.push_log(f"🔍 Validating {len(visual_specs)} visual(s)...", "info")

        for vs in visual_specs:
            ensure_not_cancelled()
            visual_type  = vs.get("visual_type",  "bar")
            visual_name  = vs.get("visual_name",  "Visual")
            filters      = vs.get("filters")

            # ── Merge filter hierarchy: global → page → per-visual → local ──
            merged_filters: dict = {}
            merged_filters.update(report_filter_context.get("global_filters", {}))
            merged_filters.update(report_filter_context.get("page_filters",   {}))
            merged_filters.update(report_filter_context.get("visual_filters_by_name", {}).get(visual_name, {}))
            if isinstance(filters, dict):
                merged_filters.update(filters)
            filters = merged_filters or None

            stream.push_log(f"📊 [{visual_type.upper()}] {visual_name}", "info")

            # ── STEP A: Pull out what we already know from the spec ───────────
            dim_table    = vs.get("dimension_table",      "")
            dim_col      = vs.get("dimension_column",     "")
            dim_ref      = vs.get("dimension_ref",        "")
            sql_dim_col  = vs.get("sql_dimension_column", dim_col)
            measure_dax  = vs.get("measure_dax",          "")
            measure_alias= vs.get("measure_alias",        "TotalValue")

            # ── STEP B: If dimension is unqualified OR measure_dax is missing,
            #           ask AI to resolve using the full PBI semantic model ────
            needs_resolution = (not dim_table) or (not measure_dax) or ("[" not in dim_ref)
            if needs_resolution:
                stream.push_log("   ↳ Unqualified dimension/measure — asking AI to resolve against PBI model...", "ai")
                _sleep_with_cancel(cancel_event, 2)

                resolved = ai.resolve_visual_to_dax(
                    model_context = model_context,
                    visual_spec   = vs,
                    all_measures  = all_measures,
                )

                confidence = resolved.get("confidence", "low")
                if resolved.get("error"):
                    stream.push_log(f"   ⚠ AI resolution failed: {resolved['error'][:120]}", "warn")
                elif not resolved.get("dimension_ref") or not resolved.get("measure_dax"):
                    stream.push_log("   ⚠ AI could not resolve dimension or measure — skipping visual.", "warn")
                    continue
                else:
                    # Merge resolved values — only overwrite if the original was empty
                    dim_table     = resolved.get("dimension_table",      dim_table)
                    dim_col       = resolved.get("dimension_column",      dim_col)
                    dim_ref       = resolved.get("dimension_ref",         dim_ref)
                    sql_dim_col   = resolved.get("sql_dimension_column",  sql_dim_col or dim_col)
                    measure_dax   = resolved.get("measure_dax",           measure_dax)
                    measure_alias = _safe_alias(resolved.get("measure_alias", measure_alias))

                    # ── Normalise measure_dax ─────────────────────────────────
                    # If AI returned a bare measure name (e.g. "Total Sales") instead
                    # of a DAX expression, look it up in all_measures first,
                    # then fall back to wrapping it in [brackets] for direct reference.
                    def _resolve_measure_dax(raw: str, measures_list: list) -> str:
                        raw = (raw or "").strip()
                        if not raw:
                            return raw
                        # Already looks like a DAX expression — has parens or brackets
                        if "(" in raw or raw.startswith("["):
                            return raw
                        # Try exact name match in the extracted measures list
                        for m in measures_list:
                            if m.get("name", "").strip().lower() == raw.lower():
                                return m["dax"]  # return the actual DAX formula
                        # No match — wrap as a named measure reference [Measure Name]
                        inner = raw.strip("[]")
                        return f"[{inner}]"

                    measure_dax = _resolve_measure_dax(measure_dax, all_measures)
                    stream.push_log(
                        f"   ↳ Resolved [{confidence}]: dim={dim_ref}  measure={measure_dax[:60]}",
                        "success" if confidence == "high" else "warn",
                    )
                    stream.push("visual_resolution", {
                        "visual_name" : visual_name,
                        "resolved"    : resolved,
                        "confidence"  : confidence,
                    })

            # ── STEP C: Execute DAX against PBI semantic model ────────────────
            stream.push_log(f"   ↳ Executing DAX SUMMARIZECOLUMNS({dim_ref}, {measure_dax[:40]}...)...", "dax")
            try:
                ensure_not_cancelled()
                pbi_df = pbi.extract_visual_grouped(
                    table           = dim_table,
                    group_by_column = dim_ref,
                    measure_dax     = measure_dax,
                    measure_alias   = measure_alias,
                    filters         = filters,
                )
                stream.push("visual_pbi_data", {
                    "visual_name": visual_name,
                    "visual_type": visual_type,
                    "data"       : pbi_df.to_dict(orient="records"),
                    "columns"    : list(pbi_df.columns),
                })
                stream.push_log(f"   ↳ PBI returned {len(pbi_df)} rows", "success")
            except Exception as e:
                stream.push_log(f"   ✗ PBI DAX error: {str(e)[:150]}", "error")
                continue

            # ── STEP D: AI generates equivalent SQL GROUP BY ──────────────────
            stream.push_log("   ↳ AI generating equivalent SQL GROUP BY query...", "ai")
            _sleep_with_cancel(cancel_event, 3)
            sql_query = ai.generate_visual_sql(
                model_context   = model_context,
                db_schema       = db_schema,
                group_by_column = sql_dim_col,
                measure_dax     = measure_dax,
                measure_alias   = measure_alias,
                include_pct     = (visual_type == "pie"),
                filter_context  = filters or {},
            )
            stream.push("sql_generated", {
                "measure"    : visual_name,
                "type"       : "visual",
                "sql"        : sql_query,
                "visual_type": visual_type,
            })

            # ── STEP E: Execute SQL against source DB ─────────────────────────
            try:
                ensure_not_cancelled()
                sql_df = sql.execute_grouped(sql_query)
                stream.push("visual_sql_data", {
                    "visual_name": visual_name,
                    "data"       : sql_df.to_dict(orient="records"),
                    "columns"    : list(sql_df.columns),
                })
                stream.push_log(f"   ↳ SQL returned {len(sql_df)} rows", "success")
            except Exception as e:
                stream.push_log(f"   ✗ SQL error: {str(e)[:150]}", "error")
                continue

            # ── STEP F: Compare PBI vs SQL row by row ─────────────────────────
            try:
                result = comparator.compare_grouped(
                    name      = visual_name,
                    pbi_df    = pbi_df,
                    sql_df    = sql_df,
                    join_key  = dim_col,
                    value_col = measure_alias,
                )
                results.append(result.to_dict())
                stream.push("validation_result", result.to_dict())
                icon = "✅" if result.status == "PASS" else "❌"
                stream.push_log(f"   {icon} {result.status}: {result.notes}", result.status.lower())
            except Exception as e:
                stream.push_log(f"   ✗ Comparison error: {str(e)[:150]}", "error")

        # ── 8. Summary ────────────────────────────────────────────────────────
        ensure_not_cancelled()
        total   = len(results)
        passed  = sum(1 for r in results if r["status"] == "PASS")
        failed  = sum(1 for r in results if r["status"] == "FAIL")
        warned  = sum(1 for r in results if r["status"] == "WARN")
        skipped = sum(1 for r in results if r["status"] == "SKIP")

        stream.push("summary", {"total": total, "passed": passed, "failed": failed, "warned": warned, "skipped": skipped})
        stream.push_log(
            f"🏁 Complete — {total} | ✅ {passed} PASS | ❌ {failed} FAIL | ⚠️ {warned} WARN | ⏭ {skipped} SKIP",
            "success",
        )

    except InterruptedError:
        stream.push_log("⏹ Validation stopped by user.", "warn")
        stream.push("stopped", {"run_id": run_id})
    except Exception as e:
        stream.push_log(f"💥 Fatal error: {str(e)}", "error")
        stream.push("error", {"message": str(e)})
    finally:
        stream.push_done()
        def cleanup():
            time.sleep(300)
            _streams.pop(run_id, None)
            _cancel_events.pop(run_id, None)
        threading.Thread(target=cleanup, daemon=True).start()


if __name__ == "__main__":
    app.run(debug=True, threaded=True, port=5000)