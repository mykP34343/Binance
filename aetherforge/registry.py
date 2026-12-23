"""Declarative multi-symbol, multi-strategy registry."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class StrategySpec:
    strategy_id: str
    name: str
    version: str
    symbol: str
    timeframe: str
    allocation_pct: float = 0.5
    enabled: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)


class StrategyRegistry:
    """Tracks registered strategies across one or more symbols without hardcoding in server.py."""

    def __init__(self) -> None:
        self._specs: dict[str, StrategySpec] = {}
        self._services: dict[str, Any] = {}

    def register(self, spec: StrategySpec, service: Any = None) -> None:
        key = f"{spec.strategy_id}:{spec.symbol}"
        self._specs[key] = spec
        if service is not None:
            self._services[key] = service

    def attach_service(self, strategy_id: str, symbol: str, service: Any) -> None:
        key = f"{strategy_id}:{symbol}"
        if key not in self._specs:
            raise KeyError(f"strategy not registered: {key}")
        self._services[key] = service

    def specs(self, *, symbol: str | None = None) -> list[StrategySpec]:
        items = list(self._specs.values())
        if symbol is not None:
            items = [s for s in items if s.symbol == symbol]
        return items

    def symbols(self) -> list[str]:
        return sorted({spec.symbol for spec in self._specs.values()})

    def services(self) -> dict[str, Any]:
        return dict(self._services)

    def status_all(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for key, spec in self._specs.items():
            svc = self._services.get(key)
            st = svc.status() if (svc is not None and hasattr(svc, "status")) else None
            out.append({
                "strategy_id": spec.strategy_id,
                "name": spec.name,
                "version": spec.version,
                "symbol": spec.symbol,
                "timeframe": spec.timeframe,
                "allocation_pct": spec.allocation_pct,
                "enabled": spec.enabled,
                "status": st,
            })
        return out

    def stop_all(self) -> None:
        for svc in self._services.values():
            if hasattr(svc, "stop"):
                try:
                    svc.stop()
                except Exception:
                    pass
