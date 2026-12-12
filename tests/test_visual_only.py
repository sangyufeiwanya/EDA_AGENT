from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import unittest

from eda_agent import workflow
from eda_agent.schematic_preview import PreviewFinding, PreviewPage, PreviewResult
from eda_agent.spec import DesignError
from eda_agent.visual_only import compare


def xml(*, code="1", pin="2", reverse=False, duplicate=False, mpn="X7R-1234"):
    component = f'<comp ref="C1"><value>100nF</value><fields><field name="MPN">{mpn}</field></fields></comp>'
    nodes = ['<node ref="C1" pin="1" pintype="passive"/>', f'<node ref="U1" pin="{pin}" pintype="power_in"/>']
    if reverse:
        nodes.reverse()
    if duplicate:
        nodes.append(nodes[0])
    return ("<export><components>" + component + '<comp ref="U1"><value>Regulator</value></comp></components>'
            + f'<nets><net name="+3V3" code="{code}">' + "".join(nodes) + '</net></nets></export>')


class VisualOnlyTests(unittest.TestCase):
    def test_native_equivalence_ignores_order_not_component_identity_or_pin_assignments(self):
        with TemporaryDirectory() as tmp:
            before, after = Path(tmp, "one.xml"), Path(tmp, "two.xml")
            before.write_text(xml())
            after.write_text(xml(reverse=True, code="27"))
            good = compare(before, after)
            self.assertTrue(good["same_electrical_signature"])
            self.assertNotEqual(good["before_sha256"], good["after_sha256"])
            after.write_text(xml(mpn="WRONG", pin="3"))
            bad = compare(before, after)
            self.assertEqual(bad["changed_refs"], ["C1"])
            self.assertEqual(bad["changed_nets"], ["+3V3"])
            self.assertFalse(bad["same_electrical_signature"])
            after.write_text(xml(duplicate=True))
            with self.assertRaises(DesignError):
                compare(before, after)

    def test_visual_error_in_sealed_project_preserves_original_and_correct_checkpoint(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            preview = PreviewResult(root / "before.pdf", (PreviewPage({}, root / "before.svg", (297, 210)),),
                (PreviewFinding("fixture.kicad_sch", "text_overlap", "Text needs clearance.", "error", (14, 38)),),
                root / "visual.json")
            for seal in ("design_revision", "rail_revision"):
                state = {"inputs": SimpleNamespace(output=root), "artifacts": {"netlist": "real.xml"},
                         "kicad": None, "schematic_project": None, "snapshot": None, "block_plan": {},
                         "block_records": {"test_block": {seal: {"owner_evidence": {"test_block": {}}}}}}
                with patch.object(workflow, "render_and_inspect", return_value=preview), \
                     patch.object(workflow, "repair_saved_blocks") as redraw:
                    actual = workflow.preview_schematic(state)
                    redraw.assert_not_called()
                self.assertEqual(actual["failed_stage"], "preview_schematic")
                self.assertEqual(actual["preview_attempts"][0]["repair_route"], "separate_geometry_candidate")
                self.assertEqual(actual["artifacts"]["netlist"], "real.xml")
                self.assertIn("不进入任何电气重绘", actual["reason"])
