"""Bounded routing for structured, independently checkable stage failures."""
from dataclasses import dataclass
from typing import Literal

from .spec import DesignError


@dataclass(frozen=True)
class StageFinding:
    rule: str
    kind: Literal["candidate_defect", "evidence_gap"]
    subject: str
    fingerprint: str


class RecoverableStageError(DesignError):
    def __init__(self, message: str, findings: list[StageFinding]):
        super().__init__(message)
        self.findings = findings


def recovery_decision(error: RecoverableStageError, previous: dict | None,
                      *, revision: int, attempt: int) -> dict:
    """Compare failing evidence, not prose or the geometry of an entire draft."""
    signatures = sorted({(f.rule, f.kind, f.subject, f.fingerprint) for f in error.findings})
    entries = [list(signature) for signature in signatures]
    same_revision = previous and previous.get("revision") == revision
    seen = previous.get("seen", []) if same_revision else []
    repeated = entries in seen
    if any(f.kind == "evidence_gap" for f in error.findings):
        route = "verify_evidence"
    elif repeated:
        route = "check_stalled_repair"
    else:
        route = "repair_candidate"
    return {"route": route, "attempt": attempt, "revision": revision,
            "findings": entries, "seen": seen if repeated else [*seen, entries]}
