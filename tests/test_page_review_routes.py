"""Board-only observations do not become drawing edits or hardware passes."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from eda_agent import schematic_review as page, workflow


class PageReviewRoutes(unittest.TestCase):
    def test_authorized_verdict_requires_exact_page_check_and_link(self):
        for validation_id in ("thermal", "synthetic_ground_bounce"):
            bench = page.CheckResult(check_id="support_circuits", verdict="board_validation_pending",
                                     finding="Measure the margin, preserve this evidence.", validation_id=validation_id)
            sibling = page.CheckResult(check_id="readability", verdict="pass", finding="Readable.")
            allowed = {"support_circuits": validation_id}
            checks, rejected = page.resolve_board_dispositions([bench, sibling], allowed)
            self.assertEqual(checks[bench.check_id], bench)
            self.assertFalse(rejected)
            for review, routes in [
                (bench, {}), (bench, {"support_circuits": "some_other_test"}),
                (bench, {"connectivity": validation_id}),
                (bench.model_copy(update={"verdict": "pass"}), allowed),
                (bench.model_copy(update={"validation_id": None}), allowed),
            ]:
                with self.subTest(review=review, routes=routes):
                    checks, rejected = page.resolve_board_dispositions([review, sibling], routes)
                    self.assertEqual(checks[review.check_id].verdict, "unresolved")
                    self.assertEqual(checks[review.check_id].finding, review.finding)
                    self.assertIsNone(checks[review.check_id].validation_id)
                    self.assertEqual(rejected[review.check_id]["validation_id"], review.validation_id)
                    self.assertEqual(checks[sibling.check_id], sibling)
            wiring = bench.model_copy(update={"verdict": "unresolved", "validation_id": None})
            checks, rejected = page.resolve_board_dispositions([wiring], allowed)
            self.assertEqual(checks[wiring.check_id], wiring)
            self.assertFalse(rejected)

    def test_same_test_cannot_defer_two_checks(self):
        checks = [page.CheckResult(check_id=key, verdict="board_validation_pending",
                                   validation_id="same", finding=key)
                  for key in ("support_circuits", "connectivity")]
        result, rejected = page.resolve_board_dispositions(checks, {c.check_id: "same" for c in checks})
        self.assertEqual(result["support_circuits"].verdict, "board_validation_pending")
        self.assertEqual(result["connectivity"].verdict, "unresolved")
        self.assertIn("connectivity", rejected)

    def test_only_owner_of_sealed_source_can_report_existing_pending_pulse(self):
        audit = "reports/power-revision-02/audit.json"
        state = {"inputs": SimpleNamespace(schematic_only=True), "block_records": {
            "source_fixture": {"sheets": ["blocks/source.kicad_sch"],
                               "design_revision": {"status": "reviewed", "audit": audit,
                                                   "finding": {"block": "source_fixture"}}},
            "load_fixture": {"sheets": ["blocks/load.kicad_sch"],
                             "design_revision": {"status": "reviewed", "audit": audit,
                                                 "finding": {"block": "source_fixture"}}}}}
        item = {"id": "pulse_coordination"}
        design = {"power_validation": {"audit": audit, "release_status": "blocked", "validation_items": [item],
                    "unqualified_prior_findings": [{"id": "pending", "verdict": "unresolved",
                                                    "pending_validation": item["id"]}]}}
        expected = {"blocks/source.kicad_sch": {"support_circuits": "pulse_coordination"}}
        self.assertEqual(workflow._verified_board_review_routes(state, design), expected)
        for field, value in [("release_status", "pass"), ("validation_items", [item, item]), ("audit", "unrelated")]:
            other = deepcopy(design)
            other["power_validation"][field] = value
            self.assertEqual(workflow._verified_board_review_routes(state, other), {})
        state["inputs"].schematic_only = False
        self.assertEqual(workflow._verified_board_review_routes(state, design), {})

    def test_rejected_board_binding_is_not_an_instruction_to_edit(self):
        state = {"inputs": SimpleNamespace(task="fixture", review_progress=None, schematic_only=True), "artifacts": {},
                 "materials": None, "schematic_project": None, "snapshot": None}
        rejected = {"number": 2, "check_title": "Support", "check_id": "support_circuits",
                    "verdict": "unresolved", "finding": "Unlinked test",
                    "rejected_board_disposition": {"validation_id": "thermal"}}
        circuit = {"number": 3, "check_title": "Wiring", "check_id": "connectivity",
                   "verdict": "unresolved", "finding": "Ground disconnected"}
        with patch.object(workflow, "review_project", return_value={"results": [rejected]}) as report, \
                patch.object(workflow, "schematic_feedback", return_value={}) as feedback:
            only_binding = workflow._review_current_schematic(state)
            self.assertEqual(only_binding["status"], "needs_human_review")
            self.assertIn("Unlinked test", only_binding["reason"])
            feedback.assert_not_called()
            report.return_value = {"results": [rejected, circuit]}
            workflow._review_current_schematic(state)
            self.assertEqual(feedback.call_args.args[2], ["第 3 页 · Wiring · Ground disconnected"])

    def test_stale_spi_assignment_is_scoped_after_native_evidence_only(self):
        other = {"decision": "Keep the unique CAN channels"}
        classifying = {"decision": "DOUTA 分别接 SPI1 和 SPI2 的 MISO，两个独立 CS"}
        design = {"decisions": [other, classifying]}
        unchanged, history = page.scoped_decisions(design, None)
        self.assertEqual(unchanged, design["decisions"])
        self.assertFalse(history)
        changed, history = page.scoped_decisions(design, {"historical_spi2_miso_assignment": True})
        self.assertEqual(changed[0], other)
        self.assertIn("独立 CS", changed[1]["decision"])
        self.assertIn("Only the SPI2", changed[1]["historical_clause"])
        self.assertEqual(history, [classifying["decision"]])

    def test_failed_local_redraw_cannot_route_to_a_locked_global_edit(self):
        state = {"block_records": {"sealed": {"design_revision": {"status": "reviewed"}}}}
        result = workflow.edit_repair_fallback(state, {"status": "failed"}, "Visual finding",
                                               ["Text overlaps label"], stage="preview_schematic")
        self.assertEqual(result["failed_stage"], "preview_schematic")
        self.assertFalse(result["revise_schematic"])
        self.assertIn("Text overlaps label", result["reason"])

    def test_connector_witness_reports_actual_contacts_not_legacy_return_intent(self):
        for count, grounds in [(16, 4), (4, 2)]:
            pins = {str(i): ("SIG" + str(i) if i <= count else "GND")
                    for i in range(1, count + grounds + 1)}
            context = {"project_usage": {"J3": {"physical_ref": "J13", "lcsc_part": "C1234", "pins": pins,
                                              "no_connects": []}},
                       "library_pins": {"C1234": {"pins": [{"type": "passive", "number": pin} for pin in pins]}}}
            result = page.observed_common_return(context)
            self.assertTrue(result)
            self.assertEqual(result["total_contacts"], count + grounds)
            self.assertEqual(len(result["shared_return_contacts"]), grounds)
            self.assertEqual(result["signal_channel_to_contact"][count], str(count))
            self.assertFalse(result["dedicated_return_per_channel"])
            pins["1"] = "SIG2"
            self.assertIsNone(page.observed_common_return(context))
