"""Shared interfaces for the next Anti-Artex components.

These types define boundaries. They do not route production traffic or execute
model-generated code.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Mapping, Protocol, Sequence


@dataclass(frozen=True)
class RequestObservation:
    session_id: str
    method: str
    path: str
    timestamp: str
    # Only normalized, allowlisted attributes belong here. Raw payloads stay in audit storage.
    attributes: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DetectionDecision:
    risk_score: int
    category: Literal["normal", "suspicious", "automated_probe"]
    reasons: tuple[str, ...] = ()
    # Candidate labels are hypotheses, never proof of a particular framework.
    framework_candidates: tuple[str, ...] = ()


@dataclass(frozen=True)
class RouteDecision:
    destination: Literal["origin", "mirror"]
    reason: str
    sticky: bool = False


@dataclass(frozen=True)
class ScenarioChoice:
    scenario_id: str
    action_id: str
    values: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class EvidenceEvent:
    session_id: str
    kind: str
    timestamp: str
    fields: Mapping[str, str] = field(default_factory=dict)


class Detector(Protocol):
    def assess(
        self, current: RequestObservation, recent: Sequence[RequestObservation]
    ) -> DetectionDecision: ...


class SessionRouter(Protocol):
    def choose(
        self, decision: DetectionDecision, previous: RouteDecision | None
    ) -> RouteDecision: ...


class ScenarioDirector(Protocol):
    def choose(
        self, current: RequestObservation, allowed_actions: Sequence[str]
    ) -> ScenarioChoice: ...


class EvidenceSink(Protocol):
    def record(self, event: EvidenceEvent) -> None: ...

class FictionalAttachmentProvider(Protocol):
    """Return JSON-safe fictional material for one isolated mirror session."""

    def catalog(self, session_id: str) -> Mapping[str, object]: ...

    def document(
        self, session_id: str, document_id: str
    ) -> Mapping[str, object] | None: ...
