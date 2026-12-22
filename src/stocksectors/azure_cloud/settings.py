"""Azure settings for remote OCR: endpoints and names only, never credentials.

Read from config.yaml ``azure:``; every value can be overridden by
an environment variable (the Ubuntu workers use only environment variables, from
/etc/stocksectors/worker.env). Authentication is the VM's managed identity.

``emulator_dir`` (or STOCKSECTORS_AZURE_EMULATOR_DIR) replaces Blob Storage and Service
Bus with folders on disk, so the whole coordinator -> worker -> coordinator flow can run on
one machine (tests, a laptop pilot) without any Azure resource.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, fields

from ..config import get_config

ENV = {
    "storage_account_url": "AZURE_STORAGE_ACCOUNT_URL",
    "reports_container": "AZURE_REPORTS_CONTAINER",
    "ocr_results_container": "AZURE_OCR_RESULTS_CONTAINER",
    "backup_container": "AZURE_BACKUP_CONTAINER",
    "service_bus_namespace": "AZURE_SERVICEBUS_NAMESPACE",
    "ocr_tasks_queue": "AZURE_OCR_TASK_QUEUE",
    "ocr_results_queue": "AZURE_OCR_RESULT_QUEUE",
    "emulator_dir": "STOCKSECTORS_AZURE_EMULATOR_DIR",
    "role": "STOCKSECTORS_ROLE",
    "database_api_url": "STOCKSECTORS_DATABASE_API",
    "leader_ips": "STOCKSECTORS_LEADER_IPS",
}
ROLES = ("single", "database", "leader")


@dataclass
class AzureSettings:
    enabled: bool = False
    storage_account_url: str = ""
    reports_container: str = "annual-reports"
    ocr_results_container: str = "ocr-results"
    backup_container: str = "processing-backups"
    service_bus_namespace: str = ""
    ocr_tasks_queue: str = "ocr-tasks"
    ocr_results_queue: str = "ocr-results"
    emulator_dir: str = ""
    role: str = "single"
    database_api_url: str = ""
    leader_ips: str = ""

    @property
    def allowed_leader_ips(self) -> set[str]:
        return {ip.strip() for ip in self.leader_ips.split(",") if ip.strip()}

    @property
    def emulated(self) -> bool:
        return bool(self.emulator_dir)

    def problem(self) -> str | None:
        """Why remote OCR cannot be used with these settings (None: it can)."""
        if self.role not in ROLES:
            return f"azure.role must be one of {', '.join(ROLES)}, not {self.role!r}"
        if self.role == "leader" and not self.database_api_url.startswith(("http://", "https://")):
            return "azure.database_api_url (the database VM's API, http://<ip>:8000) is not set"
        if self.emulated:
            return None
        if not self.enabled:
            return "azure.enabled is false"
        for name in ("storage_account_url", "service_bus_namespace", "reports_container",
                     "ocr_results_container", "ocr_tasks_queue", "ocr_results_queue"):
            value = getattr(self, name)
            if not value:
                return f"azure.{name} is empty"
            if "<" in value or ">" in value:
                return f"azure.{name} is still a placeholder ({value})"
        if not self.storage_account_url.startswith("https://"):
            return "azure.storage_account_url must start with https://"
        if "://" in self.service_bus_namespace:
            return "azure.service_bus_namespace is a host name (<name>.servicebus.windows.net)"
        return None


def _with_env(values: dict) -> AzureSettings:
    for key, env in ENV.items():
        if os.environ.get(env):
            values[key] = os.environ[env]
    if os.environ.get("STOCKSECTORS_AZURE_ENABLED"):
        values["enabled"] = os.environ["STOCKSECTORS_AZURE_ENABLED"].lower() in ("1", "true", "yes")
    known = {f.name for f in fields(AzureSettings)}
    return AzureSettings(**{k: v for k, v in values.items() if k in known})


def load() -> AzureSettings:
    """Coordinator settings: config.yaml azure: plus environment overrides."""
    section = getattr(get_config(), "azure", None)
    values = dict(vars(section)) if section is not None else {}
    values["enabled"] = bool(values.get("enabled", False))
    return _with_env(values)


def from_env() -> AzureSettings:
    """Worker settings: environment variables only (no config.yaml needed)."""
    return _with_env({"enabled": True})


def quiet_azure_logs() -> None:
    """The Azure SDK logs every HTTP request and AMQP state change at INFO, which buries
    the worker's and leader's own messages. AZURE_LOG_LEVEL=INFO brings them back."""
    import logging
    import os
    logging.getLogger("azure").setLevel(os.environ.get("AZURE_LOG_LEVEL", "WARNING").upper())

