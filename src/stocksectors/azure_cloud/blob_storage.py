"""Blob Storage helpers: Azure (managed identity) or a folder on disk (emulator).

Both classes have the same small interface, so the coordinator and the worker do not
know which one they use. Containers are private; names never come from user input
without contracts.split_blob_ref() checking them.
"""
from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path

from .settings import AzureSettings


class BlobNotFound(FileNotFoundError):
    """The blob does not exist."""


class LocalBlobStore:
    """Blob Storage emulated in a folder: <root>/<container>/<name> (atomic writes)."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    def _path(self, container: str, name: str) -> Path:
        p = (self.root / container / name).resolve()
        if self.root.resolve() not in p.parents:
            raise ValueError(f"blob name escapes the store: {container}/{name}")
        return p

    def exists(self, container: str, name: str) -> bool:
        return self._path(container, name).is_file()

    def _write(self, target: Path, data: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, target)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def upload_bytes(self, container: str, name: str, data: bytes, overwrite: bool = True) -> bool:
        target = self._path(container, name)
        if not overwrite and target.exists():
            return False
        self._write(target, data)
        return True

    def upload_file(self, container: str, name: str, path: Path | str,
                    overwrite: bool = False) -> bool:
        return self.upload_bytes(container, name, Path(path).read_bytes(), overwrite)

    def download_bytes(self, container: str, name: str) -> bytes:
        p = self._path(container, name)
        if not p.is_file():
            raise BlobNotFound(f"{container}/{name}")
        return p.read_bytes()

    def download_to(self, container: str, name: str, path: Path | str) -> None:
        Path(path).write_bytes(self.download_bytes(container, name))

    def list_names(self, container: str, prefix: str = "") -> list[str]:
        base = self.root / container
        if not base.exists():
            return []
        out = [p.relative_to(base).as_posix() for p in base.rglob("*")
               if p.is_file() and not p.name.endswith(".tmp")]
        return sorted(n for n in out if n.startswith(prefix))


class AzureBlobStore:
    """Azure Blob Storage through the VM's managed identity (azure-storage-blob)."""

    def __init__(self, account_url: str) -> None:
        from azure.storage.blob import BlobServiceClient
        from .identity import credential
        self._svc = BlobServiceClient(account_url=account_url, credential=credential())

    def _blob(self, container: str, name: str):
        return self._svc.get_blob_client(container=container, blob=name)

    def exists(self, container: str, name: str) -> bool:
        return bool(self._blob(container, name).exists())

    def upload_bytes(self, container: str, name: str, data: bytes, overwrite: bool = True) -> bool:
        from azure.core.exceptions import ResourceExistsError
        try:
            self._blob(container, name).upload_blob(data, overwrite=overwrite)
            return True
        except ResourceExistsError:
            return False

    def upload_file(self, container: str, name: str, path: Path | str,
                    overwrite: bool = False) -> bool:
        from azure.core.exceptions import ResourceExistsError
        try:
            with open(path, "rb") as f:
                self._blob(container, name).upload_blob(f, overwrite=overwrite, max_concurrency=4)
            return True
        except ResourceExistsError:
            return False

    def download_bytes(self, container: str, name: str) -> bytes:
        from azure.core.exceptions import ResourceNotFoundError
        try:
            return self._blob(container, name).download_blob().readall()
        except ResourceNotFoundError as e:
            raise BlobNotFound(f"{container}/{name}") from e

    def download_to(self, container: str, name: str, path: Path | str) -> None:
        from azure.core.exceptions import ResourceNotFoundError
        try:
            with open(path, "wb") as f:
                self._blob(container, name).download_blob(max_concurrency=4).readinto(f)
        except ResourceNotFoundError as e:
            raise BlobNotFound(f"{container}/{name}") from e

    def list_names(self, container: str, prefix: str = "") -> list[str]:
        cc = self._svc.get_container_client(container)
        return sorted(b.name for b in cc.list_blobs(name_starts_with=prefix or None))


def make_blob_store(settings: AzureSettings):
    if settings.emulated:
        return LocalBlobStore(Path(settings.emulator_dir) / "blobs")
    return AzureBlobStore(settings.storage_account_url)
