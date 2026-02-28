"""
Power BI Report Client — REST API to extract visual definitions from a report.
Requires an Azure AD app registration with Power BI permissions.
"""
import json
import re
import requests
import msal
from typing import Optional, List, Dict
from config import PowerBIRestConfig


class PowerBIReportClient:
    def __init__(self, config: PowerBIRestConfig):
        self.tenant_id = config.tenant_id
        self.client_id = config.client_id
        self.client_secret = config.client_secret
        self.access_token = None
        self._get_token()

    def _get_token(self):
        app = msal.ConfidentialClientApplication(
            self.client_id,
            authority=f"https://login.microsoftonline.com/{self.tenant_id}",
            client_credential=self.client_secret
        )
        result = app.acquire_token_for_client(
            scopes=["https://analysis.windows.net/powerbi/api/.default"]
        )
        if "access_token" in result:
            self.access_token = result["access_token"]
        else:
            raise Exception(f"Token acquisition failed: {result.get('error_description')}")

    def _get_headers(self):
        return {"Authorization": f"Bearer {self.access_token}"}

    @staticmethod
    def _norm(text: str) -> str:
        return (text or "").strip().lower()

    @staticmethod
    def _is_guid(text: str) -> bool:
        return bool(re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", (text or "").strip()))

    @staticmethod
    def _target_to_ref(target: Dict) -> str:
        table = str(target.get("table") or "").strip()
        column = str(target.get("column") or target.get("hierarchy") or target.get("measure") or "").strip()
        if table and column:
            return f"{table}[{column}]"
        if column:
            return column
        return ""

    def _get_json(self, url: str) -> Dict:
        resp = requests.get(url, headers=self._get_headers())
        if resp.status_code != 200:
            raise Exception(f"Power BI API call failed ({resp.status_code}): {resp.text}")
        return resp.json()

    def list_workspaces(self) -> List[Dict]:
        """List workspaces accessible to the service principal."""
        url = "https://api.powerbi.com/v1.0/myorg/groups?$top=5000"
        return self._get_json(url).get("value", [])

    def resolve_workspace(self, workspace_or_id: str) -> Optional[Dict]:
        """
        Resolve workspace by GUID or display name.
        Returns workspace object when found, else None.
        """
        candidate = (workspace_or_id or "").strip()
        if not candidate:
            return None

        # If caller already provided workspace ID, verify access directly.
        if self._is_guid(candidate):
            try:
                ws = self._get_json(f"https://api.powerbi.com/v1.0/myorg/groups/{candidate}")
                if ws.get("id"):
                    return ws
            except Exception:
                pass

        groups = self.list_workspaces()
        wanted = self._norm(candidate)

        exact = next((g for g in groups if self._norm(g.get("name", "")) == wanted), None)
        if exact:
            return exact

        starts = next((g for g in groups if self._norm(g.get("name", "")).startswith(wanted)), None)
        if starts:
            return starts

        contains = next((g for g in groups if wanted in self._norm(g.get("name", ""))), None)
        if contains:
            return contains
        return None

    def get_workspace_id_by_name(self, workspace_name: str) -> Optional[str]:
        """Resolve a workspace display name to its GUID."""
        ws = self.resolve_workspace(workspace_name)
        return ws.get("id") if ws else None

    def get_report_by_name(self, workspace_id: str, report_name: str) -> Optional[Dict]:
        """Find a report by name in the given workspace (by ID)."""
        url = f"https://api.powerbi.com/v1.0/myorg/groups/{workspace_id}/reports"
        reports = self._get_json(url).get("value", [])
        wanted = self._norm(report_name)

        for r in reports:
            if self._norm(r.get("name", "")) == wanted:
                return r
        for r in reports:
            if wanted and wanted in self._norm(r.get("name", "")):
                return r
        return None

    def get_report_by_name_global(self, report_name: str) -> Optional[Dict]:
        """
        Find a report by name across all accessible reports.
        Useful fallback when /groups returns empty but reports are still visible.
        """
        url = "https://api.powerbi.com/v1.0/myorg/reports?$top=5000"
        reports = self._get_json(url).get("value", [])
        wanted = self._norm(report_name)
        for r in reports:
            if self._norm(r.get("name", "")) == wanted:
                return r
        for r in reports:
            if wanted and wanted in self._norm(r.get("name", "")):
                return r
        return None

    def get_visuals_from_report(self, workspace_id: str, report_id: str) -> List[Dict]:
        """
        Retrieve all visuals from a report, extracting fields where possible.
        Note: The Power BI REST API does not directly expose the fields used in a visual.
        This implementation extracts the visual's title, type, and attempts to parse
        the 'data' field from the visual configuration. It is a best-effort approach
        and may need refinement based on actual API responses.
        """
        visuals = []
        # First get pages
        pages_url = f"https://api.powerbi.com/v1.0/myorg/groups/{workspace_id}/reports/{report_id}/pages"
        pages = self._get_json(pages_url).get("value", [])

        for page in pages:
            page_name = page["name"]
            visuals_url = f"https://api.powerbi.com/v1.0/myorg/groups/{workspace_id}/reports/{report_id}/pages/{page_name}/visuals"
            page_visuals = self._get_json(visuals_url).get("value", [])

            for vis in page_visuals:
                # Basic info
                title = vis.get("title", "Untitled")
                visual_type = vis.get("type", "unknown").lower()
                # Map to our internal types: pie, bar, column, table
                if "pie" in visual_type:
                    vtype = "pie"
                elif "bar" in visual_type or "column" in visual_type:
                    vtype = "bar"
                elif "table" in visual_type or "matrix" in visual_type:
                    vtype = "table"
                else:
                    vtype = "bar"  # default

                # Try to extract fields from the visual's data configuration
                # This is highly dependent on the API response structure.
                # We'll look for a 'data' field that might contain the columns.
                fields = self._extract_fields_from_visual(vis)
                if fields and "category" in fields and "values" in fields:
                    dimension = fields["category"]
                    measure = fields["values"][0] if fields["values"] else ""
                else:
                    # Fallback: use title as dimension, no measure (will be rejected later)
                    dimension = title
                    measure = ""

                visuals.append({
                    "visual_name": title,
                    "visual_type": vtype,
                    "dimension": dimension,
                    "measure": measure,
                    "page": page_name,
                    "filters": self._extract_simple_filter_pairs(vis.get("filters")),
                })
        return visuals

    def get_report_filter_context(self, workspace_id: str, report_id: str) -> Dict:
        """
        Best-effort extraction of report/page/visual filter context.
        Does not require edit permissions; only read access to report endpoints.
        """
        context = {
            "global_filters": {},
            "page_filters": {},
            "visual_filters_by_name": {},
        }

        report_url = f"https://api.powerbi.com/v1.0/myorg/groups/{workspace_id}/reports/{report_id}"
        report_payload = self._get_json(report_url)
        context["global_filters"] = self._extract_simple_filter_pairs(
            report_payload.get("filters") or report_payload.get("reportLevelFilters")
        )

        pages_url = f"https://api.powerbi.com/v1.0/myorg/groups/{workspace_id}/reports/{report_id}/pages"
        pages = self._get_json(pages_url).get("value", [])
        for page in pages:
            page_name = page.get("name", "")
            page_title = page.get("displayName") or page_name

            page_filters = self._extract_simple_filter_pairs(
                page.get("filters") or page.get("pageLevelFilters")
            )
            if page_filters:
                context["page_filters"].update(page_filters)

            visuals_url = f"https://api.powerbi.com/v1.0/myorg/groups/{workspace_id}/reports/{report_id}/pages/{page_name}/visuals"
            visuals = self._get_json(visuals_url).get("value", [])
            for vis in visuals:
                title = vis.get("title") or vis.get("name") or f"{page_title}:{vis.get('type','visual')}"
                vf = self._extract_simple_filter_pairs(vis.get("filters"))
                if vf:
                    context["visual_filters_by_name"][title] = vf

        return context

    def _extract_simple_filter_pairs(self, payload) -> Dict:
        """
        Flatten known Power BI filter payloads into a simple dict:
        { "Table[Column]": value_or_list }
        """
        out: Dict = {}
        if not payload:
            return out

        # Accept direct map from API, if any.
        if isinstance(payload, dict) and all(isinstance(k, str) for k in payload.keys()):
            for k, v in payload.items():
                if not isinstance(v, (dict, list)):
                    out[k] = v

        nodes = payload if isinstance(payload, list) else [payload]
        stack = list(nodes)

        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
                continue
            if not isinstance(node, dict):
                continue

            target = node.get("target")
            values = node.get("values")
            operator = str(node.get("operator", "")).strip().lower()
            if isinstance(target, dict):
                key = self._target_to_ref(target)
                if key:
                    if isinstance(values, list):
                        if operator == "in":
                            out[key] = values
                        elif len(values) == 1:
                            out[key] = values[0]
                        else:
                            out[key] = values
                    elif values is not None and not isinstance(values, (dict, list)):
                        out[key] = values

            for child in node.values():
                if isinstance(child, (dict, list)):
                    stack.append(child)

        return out

    def _extract_fields_from_visual(self, visual: Dict) -> Dict:
        """
        Attempt to parse the visual JSON to extract the category and value fields.
        This is a placeholder; actual implementation depends on the API's schema.
        """
        # In a real implementation, you would navigate through the visual's
        # 'data' or 'visual' property to find the column bindings.
        # For now, we return an empty dict.
        for key in ("data", "query", "queryDefinition", "config"):
            payload = visual.get(key)
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except Exception:
                    continue
            if isinstance(payload, dict):
                # Best-effort extraction from common shape
                category = payload.get("category") or payload.get("x") or payload.get("axis")
                values = payload.get("values") or payload.get("y")
                if isinstance(category, str):
                    if isinstance(values, str):
                        values = [values]
                    if isinstance(values, list):
                        return {"category": category, "values": values}
        return {}
