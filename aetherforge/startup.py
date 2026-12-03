"""Ordered, fail-closed trading startup orchestration."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable

from .lease import LeaseManager, TradingGate


@dataclass(frozen=True)
class StartupResult:
    ready: bool
    mode: str
    status: str
    completed_steps: tuple[str, ...]
    failed_step: str | None = None
    reason: str = ""


class StartupCoordinator:
    REQUIRED_STEPS = (
        "config_validation",
        "logging_and_storage",
        "broker_credentials",
        "broker_reconciliation",
        "strategy_state",
        "strategy_warmup_and_health",
    )

    def __init__(
        self, *, mode: str, gate: TradingGate, lease: LeaseManager | Callable[[], LeaseManager | None] | None,
        store=None, steps: dict[str, Callable[[], None]],
        on_failure: Callable[[str], None] | None = None,
    ):
        missing = [step for step in self.REQUIRED_STEPS if step not in steps]
        if missing:
            raise ValueError(f"startup steps missing: {', '.join(missing)}")
        self.mode = mode
        self.gate = gate
        self.lease = lease
        self.store = store
        self.steps = steps
        self.on_failure = on_failure

    def run(self) -> StartupResult:
        self.gate.disable("startup checks are in progress")
        completed: list[str] = []
        for step in self.REQUIRED_STEPS:
            try:
                self.steps[step]()
                completed.append(step)
                store = self._store()
                if store is not None:
                    store.record_event("STARTUP_STEP_COMPLETED", {"step": step})
                logging.info("Startup step completed: %s", step)
            except Exception as exc:
                reason = f"{step} failed: {exc}"
                self.gate.disable(reason)
                logging.exception("Trading startup blocked at %s", step)
                try:
                    store = self._store()
                    if store is not None:
                        store.record_event("STARTUP_STEP_FAILED", {"step": step, "error": repr(exc)})
                except Exception:
                    logging.exception("Unable to persist startup failure event")
                if self.on_failure is not None:
                    self.on_failure(reason)
                return StartupResult(False, self.mode, "READ_ONLY", tuple(completed), step, reason)

        try:
            lease = self._lease()
            if lease is None or not lease.acquire():
                reason = "another live instance owns the account lease"
                self.gate.disable(reason)
                return StartupResult(False, self.mode, "STANDBY", tuple(completed), "account_lease", reason)
        except Exception as exc:
            reason = f"account lease acquisition failed: {exc}"
            self.gate.disable(reason)
            logging.exception("Trading startup blocked while acquiring account lease")
            try:
                store = self._store()
                if store is not None:
                    store.record_event("STARTUP_STEP_FAILED", {"step": "account_lease", "error": repr(exc)})
            except Exception:
                logging.exception("Unable to persist lease failure event")
            if self.on_failure is not None:
                self.on_failure(reason)
            return StartupResult(False, self.mode, "READ_ONLY", tuple(completed), "account_lease", reason)

        store = self._store()
        try:
            if store is not None:
                store.record_event("TRADING_READY", {"mode": self.mode, "instance_id": lease.instance_id})
        except Exception as exc:
            reason = f"trading readiness audit failed: {exc}"
            self.gate.disable(reason)
            lease.release()
            logging.exception("Trading startup blocked because readiness could not be audited")
            return StartupResult(False, self.mode, "READ_ONLY", tuple(completed), "readiness_audit", reason)
        self.gate.enable()
        return StartupResult(True, self.mode, "ACTIVE", tuple(completed + ["account_lease"]))

    def _store(self):
        return self.store() if callable(self.store) else self.store

    def _lease(self):
        return self.lease() if callable(self.lease) else self.lease
