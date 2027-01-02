"""Deterministic in-memory graph-style risk signals, with no external I/O."""

from collections import deque
from dataclasses import dataclass, field
from typing import Any

from agent.contracts import CallEvent

DEFAULT_WINDOW_SECONDS = 60.0


@dataclass(frozen=True)
class GraphScoreResult:
    graph_risk_score: float
    evidence: str
    factors: list[dict[str, Any]]
    # Seconds between this call and the nearest recent call for each object.
    object_ages: dict[str, float] = field(default_factory=dict)

    def fan_out(self, window_seconds: float) -> int:
        """How many different objects were read inside the window, this call included."""
        return sum(age <= window_seconds for age in self.object_ages.values())


class IntentGraphStore:
    RECENT_CALLS = 10

    def __init__(self) -> None:
        self._events: dict[str, deque[CallEvent]] = {}

    def score(self, event: CallEvent, window_seconds: float = DEFAULT_WINDOW_SECONDS) -> GraphScoreResult:
        ages: dict[str, float] = {}
        for item in (*self._events.get(event.identity_id, ()), event):
            if item.object_id:
                # Calls can arrive out of order, so a slightly later one counts too.
                age = abs((event.timestamp - item.timestamp).total_seconds())
                ages[item.object_id] = min(age, ages.get(item.object_id, age))
        fan_out = sum(age <= window_seconds for age in ages.values())
        cross_tenant = bool(event.tenant_id and event.home_tenant_id and event.tenant_id != event.home_tenant_id)
        risk = .9 if cross_tenant else min(.8, max(0.0, (fan_out - 4) * .12))
        evidence = "cross-tenant target access" if cross_tenant else f"{fan_out} distinct objects in recent identity graph"
        return GraphScoreResult(risk, evidence, [{"fan_out": fan_out}, {"cross_tenant": cross_tenant}], ages)

    def record_call(self, event: CallEvent) -> None:
        self._events.setdefault(event.identity_id, deque(maxlen=self.RECENT_CALLS)).append(event)
