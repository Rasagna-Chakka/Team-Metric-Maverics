import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class PBIConfig:
    workspace_name: str = os.getenv("PBI_WORKSPACE_NAME", "")
    dataset_name  : str = os.getenv("PBI_DATASET_NAME",   "")

    @property
    def connection_string(self) -> str:
        return (
            "Provider=MSOLAP;"
            f"Data Source=powerbi://api.powerbi.com/v1.0/myorg/{self.workspace_name};"
            f"Initial Catalog={self.dataset_name};"
            "Authentication Scheme=AzureAD;"
        )


@dataclass(frozen=True)
class GroqConfig:
    api_key : str = os.getenv("GROQ_API_KEY", "")
    model_id: str = "groq/compound"


@dataclass(frozen=True)
class PowerBIRestConfig:
    """Azure AD app credentials for Power BI REST API access."""
    tenant_id    : str = os.getenv("PBI_TENANT_ID",     "")
    client_id    : str = os.getenv("PBI_CLIENT_ID",     "")
    client_secret: str = os.getenv("PBI_CLIENT_SECRET", "")


# ── Singletons ────────────────────────────────────────────────────────────────
PBI_CFG      = PBIConfig()
GROQ_CFG     = GroqConfig()
PBI_REST_CFG = PowerBIRestConfig()