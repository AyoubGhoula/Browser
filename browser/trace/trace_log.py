from dataclasses import dataclass
from enum import Enum


class Step(Enum):
    DNS, TCP, TLS, REQUEST, RESPONSE, REDIRECT, CACHE, COOKIE, ERROR = range(9)


@dataclass(frozen=True, slots=True)
class TraceEvent:
    step: Step
    detail: str
    millis: float
    label: str
    peer: str = ""
    outgoing: bool | None = None


class TraceLog:
    def __init__(self) -> None:
        self.events: list[TraceEvent] = []

    def add(
        self, step: Step, detail: str, millis: float, *, label: str = "", peer: str = "",
        outgoing: bool | None = None,
    ) -> None:
        self.events.append(TraceEvent(step, detail, millis, label or detail.split("\n", 1)[0], peer, outgoing))
