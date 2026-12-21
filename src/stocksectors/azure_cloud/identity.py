"""Credential factory: the VM's managed identity (DefaultAzureCredential).

No keys, connection strings or SAS tokens anywhere: on the Azure VMs the system-assigned
managed identity is found automatically; on an administrator's machine ``az login`` works.
"""
from __future__ import annotations

import threading

_lock = threading.Lock()
_credential = None


def credential():
    """One shared DefaultAzureCredential per process (thread-safe, caches tokens)."""
    global _credential
    with _lock:
        if _credential is None:
            from azure.identity import DefaultAzureCredential   # requirements-azure.txt
            # interactive browser login is never wanted on a server
            _credential = DefaultAzureCredential(exclude_interactive_browser_credential=True)
        return _credential
