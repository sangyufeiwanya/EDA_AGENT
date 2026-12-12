"""Board-only observations do not become drawing edits or hardware passes."""
from copy import deepcopy
from types import SimpleNamespace
import unittest

from eda_agent import schematic_review as page, workflow
from eda_agent.spec import DesignError


class PageReviewRoutes(unittest.TestCase):
    def test_allowed_verdict_requires_exact_page_check_and_link(self):
        allowed = {"support_circuits": "pulse_coordination"}
        bench = page.CheckResult(check_id="support_circuits", verdict="board_validation_pending",
                                 finding="Measure source, clamp and currents.", validation_id="pulse_coordination")
        page.validate_board_dispositions([bench], allowed)
        for checks, routes in [
            ([bench], {}), ([bench, bench], allowed),
            ([bench.model_copy(update={"validation_id": "thermal"})], allowed),
            ([bench.model_copy(update={"check_id": "connectivity"})], allowed),
            ([bench.model_copy(update={"verdict": "pass"})], allowed),
        ]:
            with self.subTest(checks=checks, routes=routes), self.assertRaises(DesignError):
                page.validate_board_dispositions(checks, routes)
        bad_wiring = bench.model_copy(update={"verdict": "unresolved", "validation_id": None})
        page.validate_board_dispositions([bad_wiring], allowed)
        self.assertEqual(bad_wiring.verdict, "unresolved")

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
