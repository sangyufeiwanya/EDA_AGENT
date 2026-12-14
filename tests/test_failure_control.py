import unittest

from eda_agent.failure_control import RecoverableStageError, StageFinding, recovery_decision


def error(kind, signature):
    return RecoverableStageError("diagnostic prose", [
        StageFinding("fixture_rule", kind, "U1", signature),
    ])


class FailureControlTests(unittest.TestCase):
    def test_allows_changed_evidence_but_detects_cycles(self):
        first = recovery_decision(error("candidate_defect", "A"), None, revision=0, attempt=1)
        second = recovery_decision(error("candidate_defect", "B"), first, revision=0, attempt=2)
        third = recovery_decision(error("candidate_defect", "A"), second, revision=0, attempt=3)
        self.assertEqual(first["route"], "repair_candidate")
        self.assertEqual(second["route"], "repair_candidate")
        self.assertEqual(third["route"], "check_stalled_repair")
        retry = recovery_decision(error("candidate_defect", "A"), third, revision=3, attempt=4)
        self.assertEqual(retry["route"], "repair_candidate")
        self.assertEqual(len(retry["seen"]), 1)

    def test_evidence_gap_is_never_a_redraw(self):
        mixed = RecoverableStageError("both kinds", [
            StageFinding("source", "evidence_gap", "U1", "unresolved role"),
            StageFinding("wiring", "candidate_defect", "U2", "shorted pins"),
        ])
        self.assertEqual(recovery_decision(mixed, None, revision=0, attempt=1)["route"], "verify_evidence")
