"""Service Bus queues in Peek-Lock mode: Azure, or a folder on disk (emulator).

A received message is locked, not removed. The receiver must settle it:
complete (done), abandon (retry later), or dead_letter (give up, with a reason). A lock
that is not settled or renewed in time expires and the message is delivered again, so
every handler must be idempotent. After ``max_delivery_count`` deliveries the message goes
to the queue's dead-letter sub-queue, which the coordinator reconciles.

DirectoryBus keeps these semantics with atomic file renames, so it works across
processes (a coordinator and a worker on one laptop) and in tests.
"""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from .settings import AzureSettings


class LockLost(RuntimeError):
    """The message lock expired (another receiver may have it now); do not settle it."""


@dataclass
class Message:
    body: str
    message_id: str
    delivery_count: int
    queue: str
    dead_letter_reason: str | None = None
    dead_letter_description: str | None = None
    _raw: Any = field(default=None, repr=False)
    _owner: Any = field(default=None, repr=False)


# ------------------------------------------------------------------ emulator
class DirectoryBus:
    """Service Bus emulated in a folder: <root>/<queue>/{ready,locked,dead,dead_locked}."""

    def __init__(self, root: Path | str, lock_seconds: float = 300.0,
                 max_delivery_count: int = 5) -> None:
        self.root = Path(root)
        self.lock_seconds = lock_seconds
        self.max_delivery_count = max_delivery_count

    def _dir(self, queue: str, kind: str) -> Path:
        d = self.root / queue / kind
        d.mkdir(parents=True, exist_ok=True)
        return d

    @staticmethod
    def _write(target: Path, data: dict) -> None:
        fd, tmp = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, target)

    def send(self, queue: str, body: str, message_id: str | None = None) -> None:
        mid = message_id or uuid.uuid4().hex
        name = f"{time.time_ns():020d}-{uuid.uuid4().hex[:8]}.json"
        self._write(self._dir(queue, "ready") / name,
                    {"message_id": mid, "body": body, "delivery_count": 0})

    def _expire_locks(self, queue: str, ready: str, locked: str) -> None:
        now = time.time()
        for f in self._dir(queue, locked).glob("*.json"):
            try:
                if now - f.stat().st_mtime > self.lock_seconds:
                    os.replace(f, self._dir(queue, ready) / f.name)
            except OSError:
                pass

    def receive(self, queue: str, max_count: int = 1, max_wait: float = 5.0,
                dead_letter: bool = False) -> list[Message]:
        ready, locked = ("dead", "dead_locked") if dead_letter else ("ready", "locked")
        deadline = time.monotonic() + max(0.0, max_wait)
        out: list[Message] = []
        while True:
            self._expire_locks(queue, ready, locked)
            for f in sorted(self._dir(queue, ready).glob("*.json")):
                if len(out) >= max_count:
                    break
                target = self._dir(queue, locked) / f.name
                try:
                    os.rename(f, target)          # atomic: only one receiver gets it
                except OSError:
                    continue
                try:
                    data = json.loads(target.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                data["delivery_count"] = int(data.get("delivery_count", 0)) + 1
                if not dead_letter and data["delivery_count"] > self.max_delivery_count:
                    data.update(reason="MaxDeliveryCountExceeded",
                                description=f"delivered {data['delivery_count'] - 1} times")
                    self._write(self._dir(queue, "dead") / f.name, data)
                    target.unlink(missing_ok=True)
                    continue
                self._write(target, data)
                out.append(Message(data["body"], data["message_id"], data["delivery_count"],
                                   queue, data.get("reason"), data.get("description"),
                                   _raw=target, _owner=self))
            if out or time.monotonic() >= deadline:
                return out
            time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))

    def _locked(self, msg: Message) -> Path:
        path: Path = msg._raw
        if not path.exists():
            raise LockLost(f"lock on message {msg.message_id} expired")
        return path

    def complete(self, msg: Message) -> None:
        self._locked(msg).unlink()

    def abandon(self, msg: Message) -> None:
        path = self._locked(msg)
        kind = "dead" if path.parent.name == "dead_locked" else "ready"
        os.replace(path, self._dir(msg.queue, kind) / path.name)

    def dead_letter(self, msg: Message, reason: str, description: str = "") -> None:
        path = self._locked(msg)
        data = json.loads(path.read_text(encoding="utf-8"))
        data.update(reason=reason, description=description[:4000])
        self._write(self._dir(msg.queue, "dead") / path.name, data)
        path.unlink(missing_ok=True)

    def renew_lock(self, msg: Message) -> None:
        os.utime(self._locked(msg))

    @contextlib.contextmanager
    def keep_lock(self, msg: Message, max_seconds: float = 3600.0) -> Iterator[None]:
        stop = threading.Event()

        def renew() -> None:
            end = time.monotonic() + max_seconds
            while not stop.wait(max(0.05, self.lock_seconds / 3)) and time.monotonic() < end:
                with contextlib.suppress(LockLost, OSError):
                    self.renew_lock(msg)

        t = threading.Thread(target=renew, daemon=True)
        t.start()
        try:
            yield
        finally:
            stop.set()
            t.join(timeout=5)

    def depth(self, queue: str) -> dict[str, int]:
        return {k: len(list(self._dir(queue, k).glob("*.json")))
                for k in ("ready", "locked", "dead")}

    def close(self) -> None:
        pass


# ------------------------------------------------------------------ Azure
class AzureServiceBus:
    """Azure Service Bus through the VM's managed identity (azure-servicebus).

    Receivers and senders are not thread-safe: each thread gets its own. Locks of long
    tasks are renewed by an AutoLockRenewer while ``keep_lock`` is active."""

    def __init__(self, namespace: str) -> None:
        from azure.servicebus import AutoLockRenewer, ServiceBusClient
        from .identity import credential
        self._client = ServiceBusClient(fully_qualified_namespace=namespace,
                                        credential=credential())
        self._renewer = AutoLockRenewer()
        self._local = threading.local()

    def _cache(self) -> dict:
        if not hasattr(self._local, "links"):
            self._local.links = {}
        return self._local.links

    def _sender(self, queue: str):
        key = ("send", queue)
        cache = self._cache()
        if key not in cache:
            cache[key] = self._client.get_queue_sender(queue_name=queue)
        return cache[key]

    def _receiver(self, queue: str, dead_letter: bool):
        from azure.servicebus import ServiceBusReceiveMode, ServiceBusSubQueue
        key = ("receive", queue, dead_letter)
        cache = self._cache()
        if key not in cache:
            kwargs = {"queue_name": queue, "receive_mode": ServiceBusReceiveMode.PEEK_LOCK,
                      "prefetch_count": 0}
            if dead_letter:
                kwargs["sub_queue"] = ServiceBusSubQueue.DEAD_LETTER
            cache[key] = self._client.get_queue_receiver(**kwargs)
        return cache[key]

    def send(self, queue: str, body: str, message_id: str | None = None) -> None:
        from azure.servicebus import ServiceBusMessage
        self._sender(queue).send_messages(ServiceBusMessage(
            body, message_id=message_id or uuid.uuid4().hex, content_type="application/json"))

    def receive(self, queue: str, max_count: int = 1, max_wait: float = 5.0,
                dead_letter: bool = False) -> list[Message]:
        r = self._receiver(queue, dead_letter)
        msgs = r.receive_messages(max_message_count=max_count, max_wait_time=max(1.0, max_wait))
        return [Message(str(m), str(m.message_id), int(m.delivery_count or 0), queue,
                        m.dead_letter_reason, m.dead_letter_error_description,
                        _raw=m, _owner=r) for m in msgs]

    def _settle(self, action: str, msg: Message, **kw) -> None:
        from azure.servicebus.exceptions import MessageLockLostError
        try:
            getattr(msg._owner, action)(msg._raw, **kw)
        except MessageLockLostError as e:
            raise LockLost(str(e)) from e

    def complete(self, msg: Message) -> None:
        self._settle("complete_message", msg)

    def abandon(self, msg: Message) -> None:
        self._settle("abandon_message", msg)

    def dead_letter(self, msg: Message, reason: str, description: str = "") -> None:
        self._settle("dead_letter_message", msg, reason=reason[:200],
                     error_description=description[:4000])

    def renew_lock(self, msg: Message) -> None:
        self._settle("renew_message_lock", msg)

    @contextlib.contextmanager
    def keep_lock(self, msg: Message, max_seconds: float = 3600.0) -> Iterator[None]:
        self._renewer.register(msg._owner, msg._raw, max_lock_renewal_duration=max_seconds)
        yield       # renewal stops by itself once the message is settled

    def close(self) -> None:
        for link in self._cache().values():
            with contextlib.suppress(Exception):
                link.close()
        with contextlib.suppress(Exception):
            self._renewer.close()
        with contextlib.suppress(Exception):
            self._client.close()


def make_bus(settings: AzureSettings, **emulator_kw):
    if settings.emulated:
        return DirectoryBus(Path(settings.emulator_dir) / "queues", **emulator_kw)
    return AzureServiceBus(settings.service_bus_namespace)
