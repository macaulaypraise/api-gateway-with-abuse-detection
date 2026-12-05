"""Plain data types shared by generators, the driver and the report."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class Role(StrEnum):
    ATTACKER = "attacker"
    HUMAN = "human"
    PROBE = "probe"  # legitimate login traffic used to measure collateral damage


@dataclass(frozen=True)
class Session:
    id: str
    role: Role
    label: str  # adversary or population name, e.g. "A1"
    ip: str
    username: str
    authenticated: bool  # driver attaches a JWT for this username


@dataclass(frozen=True)
class Event:
    t: float  # seconds from scenario start (simulated time)
    session_id: str
    method: str
    path: str
    json: dict[str, Any] | None = None
    headers: dict[str, str] | None = None


@dataclass
class Scenario:
    name: str
    description: str
    duration_s: float
    sessions: dict[str, Session] = field(default_factory=dict)
    events: list[Event] = field(default_factory=list)

    def add(
        self,
        session: Session,
        times: list[float],
        method: str,
        path: str | list[str],
        bodies: Sequence[dict[str, Any] | None] | None = None,
        headers: Sequence[dict[str, str] | None] | None = None,
    ) -> None:
        self.sessions[session.id] = session
        for i, t in enumerate(times):
            body = bodies[i] if bodies is not None else None
            hdrs = headers[i] if headers is not None else None
            p = path[i] if isinstance(path, list) else path
            self.events.append(Event(t, session.id, method, p, body, hdrs))

    def merge(self, other: "Scenario") -> None:
        self.sessions.update(other.sessions)
        self.events.extend(other.events)
