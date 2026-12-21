"""Remote OCR on Azure: Ubuntu OCR workers fed through Service Bus and Blob Storage.

- settings.py    endpoint / container / queue names (no secrets; managed identity auth)
- identity.py    DefaultAzureCredential factory
- contracts.py   versioned task / result / notification documents (no Azure SDK needed)
- blob_storage.py, service_bus.py   Azure clients, plus on-disk emulators for tests and pilots
- coordinator.py plans tasks, publishes, consumes results (roles single / database / leader)
- task_store.py  task state: SQLite directly, or the database VM API (leader)

The OCR worker entry point is stocksectors.ocr_worker (Ubuntu VMs only).
The Azure SDK packages (requirements-azure.txt) are imported only when a real Azure
client is made, so the local backend and the test suite do not need them.
"""
