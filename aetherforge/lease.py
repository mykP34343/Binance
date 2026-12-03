"""Persistent account lease and the process-local view of the trading gate."""

from __future__ import annotations

import logging
import os
import platform
import threading
import time
import uuid
from pathlib import Path
from typing import Callable


class TradingGate:
    def __init__(self):
        self._lock = threading.RLock()
        self._enabled = False
        self._reason = "startup has not completed"

    def enable(self) -> None:
        with self._lock:
            self._enabled = True
            self._reason = "startup checks, reconciliation, and lease are healthy"

    def disable(self, reason: str) -> None:
        with self._lock:
            self._enabled = False
            self._reason = reason

    def require_enabled(self) -> None:
        with self._lock:
            if not self._enabled:
                raise RuntimeError(f"trading is blocked: {self._reason}")

    def snapshot(self) -> dict[str, str | bool]:
        with self._lock:
            return {"enabled": self._enabled, "reason": self._reason}


def build_instance_id(root: Path) -> str:
    node_id = os.getenv("SERVER_NODE_ID") or platform.node()
    install_id = os.getenv("APP_INSTALL_ID")
    if not install_id:
        identity_path = root / ".app_install_id"
        try:
            install_id = identity_path.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            candidate = uuid.uuid4().hex
            try:
                with identity_path.open("x", encoding="ascii") as handle:
                    handle.write(candidate)
                install_id = candidate
            except FileExistsError:
                install_id = identity_path.read_text(encoding="ascii").strip()
        if not install_id:
            raise RuntimeError("APP_INSTALL_ID is empty")
    return ":".join((node_id, install_id, platform.system(), node_id, uuid.uuid4().hex))


class LeaseManager:
    def __init__(
        self, store, account_id: str, instance_id: str, gate: TradingGate,
        *, ttl_seconds: int = 30, heartbeat_seconds: int = 5,
        on_lost: Callable[[str], None] | None = None,
    ):
        if ttl_seconds < 15 or heartbeat_seconds < 5 or heartbeat_seconds >= ttl_seconds:
            raise ValueError("lease timing must use a TTL of at least 15s and a shorter heartbeat of at least 5s")
        self.store = store
        self.account_id = account_id
        self.instance_id = instance_id
        self.gate = gate
        self.ttl_seconds = ttl_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self.on_lost = on_lost
        self._lease: dict | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()

    @property
    def active(self) -> bool:
        with self._lock:
            lease = self._lease
        return bool(lease and self.store.owns_lease(self.account_id, self.instance_id, lease["token"]))

    def acquire(self) -> bool:
        token = str(uuid.uuid4())
        lease = self.store.acquire_lease(self.account_id, self.instance_id, token, self.ttl_seconds)
        if lease is None:
            self.store.record_event(
                "LEASE_STANDBY",
                {"instance_id": self.instance_id, "reason": "another live instance owns the account lease"},
                strategy_id=None,
            )
            return False
        with self._lock:
            self._lease = lease
        try:
            self.store.record_event(
                "LEASE_ACQUIRED",
                {"instance_id": self.instance_id, "fencing_token": lease["fencing_token"], "ttl_seconds": self.ttl_seconds},
            )
        except Exception:
            with self._lock:
                self._lease = None
            self.store.release_lease(self.account_id, self.instance_id, lease["token"])
            raise
        self._stop.clear()
        self._thread = threading.Thread(target=self._heartbeat, name="account-lease-heartbeat", daemon=True)
        self._thread.start()
        return True

    def assert_owned(self) -> None:
        self.gate.require_enabled()
        self.assert_lease_owned()

    def assert_lease_owned(self) -> None:
        with self._lock:
            lease = self._lease
        if lease is None or not self.store.owns_lease(self.account_id, self.instance_id, lease["token"]):
            self.lose("persistent account lease is not owned")
            raise RuntimeError("trading is blocked: account lease is not owned")

    def release(self) -> None:
        self.gate.disable("account lease released")
        self._stop.set()
        thread = self._thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout=self.heartbeat_seconds + 1)
        with self._lock:
            lease = self._lease
            self._lease = None
        if lease is not None:
            released = self.store.release_lease(self.account_id, self.instance_id, lease["token"])
            self.store.record_event(
                "LEASE_RELEASED" if released else "LEASE_RELEASE_MISSED",
                {"instance_id": self.instance_id, "fencing_token": lease["fencing_token"]},
            )

    def lose(self, reason: str) -> None:
        self.gate.disable(reason)
        self.store.record_event("LEASE_LOST", {"instance_id": self.instance_id, "reason": reason})
        if self.on_lost is not None:
            self.on_lost(reason)

    def _heartbeat(self) -> None:
        while not self._stop.wait(self.heartbeat_seconds):
            with self._lock:
                lease = self._lease
            if lease is None:
                return
            try:
                renewed = self.store.renew_lease(
                    self.account_id, self.instance_id, lease["token"], self.ttl_seconds
                )
            except Exception:
                logging.exception("Account lease heartbeat failed")
                renewed = False
            if not renewed:
                self.lose("account lease heartbeat failed; trading disabled")
                return
