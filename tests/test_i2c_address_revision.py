import unittest
from copy import deepcopy
from types import SimpleNamespace
from xml.etree import ElementTree as ET

from eda_agent import bus_straps, i2c_address_revision as revision
from eda_agent.schematic_blocks import Block, instantiated_drawing
from eda_agent.schematic_drawing import CompactDrawing
from eda_agent.spec import DesignError


def xml(moved=False):
    data = ET.fromstring("""<export><components>
        <comp ref="U1"><footprint>lib:SOIC-16</footprint><fields><field name="LCSC Part">C1</field><field name="MPN">PCF8574DWR</field></fields></comp>
        <comp ref="U2"><footprint>lib:SOIC-16</footprint><fields><field name="LCSC Part">C1</field><field name="MPN">PCF8574DWR</field></fields></comp>
        </components><nets>
        <net name="CLK"><node ref="U1" pin="14"/><node ref="U2" pin="14"/></net>
        <net name="DAT"><node ref="U1" pin="15"/><node ref="U2" pin="15"/></net>
        <net name="0V"><node ref="U1" pin="8"/><node ref="U1" pin="1"/><node ref="U1" pin="2"/><node ref="U1" pin="3"/>
                       <node ref="U2" pin="8"/><node ref="U2" pin="1"/><node ref="U2" pin="2"/><node ref="U2" pin="3"/></net>
        <net name="VIO"><node ref="U1" pin="16"/><node ref="U2" pin="16"/></net></nets></export>""")
    if moved:
        low, high = (data.find(f"./nets/net[@name='{rail}']") for rail in ("0V", "VIO"))
        pin = low.find("node[@ref='U2'][@pin='1']")
        low.remove(pin)
        high.append(pin)
    return data


class InstanceRevisionTests(unittest.TestCase):
    def setUp(self):
        self.parts = SimpleNamespace(parts={"C1": SimpleNamespace(mpn="PCF8574DWR", footprint_id="lib:SOIC-16")})
        self.owners = {"U1": "first", "U2": "second"}
        self.proposal = {"ref": "U2", "address": "0x21", "report_sha256": "a" * 64}
        self.base = xml()

    def test_plans_physical_pin_from_exact_package_and_detects_crosstalk(self):
        checked = bus_straps.inspect(self.base, self.parts, self.owners)
        target, moves = revision.plan_moves(checked, self.proposal, self.base)
        self.assertEqual(target["sheet"], "second")
        self.assertEqual(moves, [{"endpoint": ["U2", "1"], "from": "0V", "to": "VIO"}])
        cand = xml(moved=True)
        self.assertEqual(revision.verify_delta(self.base, cand, moves), 14)
        self.assertFalse(bus_straps.inspect(cand, self.parts, self.owners)["collisions"])
        for problem in ("swap", "split"):
            trial = deepcopy(cand)
            nodes = trial.find("./nets/net[@name='CLK']")
            pin = nodes.find("node[@ref='U1']")
            nodes.remove(pin)
            if problem == "swap":
                trial.find("./nets/net[@name='DAT']").append(pin)
            else:
                ET.SubElement(trial.find("nets"), "net", name="CLK").append(pin)
            with self.subTest(problem=problem), self.assertRaises(DesignError):
                revision.verify_delta(self.base, trial, moves)

    def test_disallows_bad_request_noncollision_unchanged_and_out_of_range(self):
        checked = bus_straps.inspect(self.base, self.parts, self.owners)
        for changes in ({"ref": "U9"}, {"address": "0x20"}, {"address": "0x28"}):
            with self.subTest(changes=changes), self.assertRaises(DesignError):
                revision.plan_moves(checked, {**self.proposal, **changes}, self.base)
        with self.assertRaises(DesignError):
            revision.normalize({**self.proposal, "pin": "8"})
        with self.assertRaises(DesignError):
            revision.bind_revision({"status": "failed"}, proposal=self.proposal)

    def test_overlay_keeps_another_copy_and_template_unchanged(self):
        drawing = CompactDrawing.model_validate({"placements": [{"ref": "U1", "x": 100, "y": 80, "part": "C1",
            "value": "PCF8574DWR", "rotation": 0}], "nets": [
            {"name": "0V", "shared": True, "pins": [["U1","1"], ["U1","8"]]},
            {"name": "VIO", "shared": True, "pins": [["U1","16"]]}], "no_connects": []})
        block = Block(id="copies", title="Copies", scope="two sheets", shared=["0V", "VIO"], copies=2,
                      channels_per_copy=1, first_channel=1)
        before = drawing.model_dump_json()
        first = instantiated_drawing(drawing, block, 0, {"U1": "U1"})
        patch = [{"endpoint": ["U2","1"], "from": "0V", "to": "VIO"}]
        second = instantiated_drawing(drawing, block, 1, {"U1":"U2"}, patch)
        self.assertEqual(first.nets[0].pins, [("U1","1"), ("U1","8")])
        self.assertEqual(second.nets[0].pins, [("U2","8")])
        self.assertIn(("U2","1"), second.nets[1].pins)
        self.assertEqual(drawing.model_dump_json(), before)
        with self.assertRaises(DesignError):
            instantiated_drawing(drawing, block, 0, {"U1":"U1"}, patch)

    def test_web_retry_binds_terminal_report_not_review_entry(self):
        import sys
        import tempfile
        import time
        from hashlib import sha256
        from pathlib import Path
        from unittest.mock import Mock, patch
        from eda_agent import workflow
        from eda_agent.schematic_project import stage_schematic_project
        from eda_agent.web import Job, JobManager, parse_run_request

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            output = root / "original"
            stage = "review_schematic"
            history = root / "runs.sqlite3"
            manager = JobManager(history_path=history)
            old = Job(parse_run_request({"project": "demo", "output": str(output), "task": "test",
                                         "autonomy": 3, "schematic_only": True}), store=manager.store)
            project = stage_schematic_project("demo", output, None)
            state = {"inputs": old.request.to_inputs(old.add_event, old.set_stage), "project_initialized": True,
                     "schematic_project": project, "snapshot": project.snapshot(), "artifacts": {}}
            old.enter_stage(stage, state)
            report = output / revision.REPORT
            report.parent.mkdir(exist_ok=True)
            report.write_bytes(b"checked snapshot")
            state["artifacts"] = {"i2c_straps": revision.REPORT}
            old.enter_stage("summarize", {**state, "status": "needs_human_review", "failed_stage": stage})
            old.status, old.failed_stage, old.finished = "needs_human_review", stage, time.time()
            old.persist()
            manager.close()
            manager = JobManager(history_path=history)
            try:
                with patch.object(manager, "_launch", new=Mock()):
                    with self.assertRaises(DesignError):
                        manager.retry(old.id, stage, output=output / "wrong", address_revision=self.proposal)
                    valid = {**self.proposal, "report_sha256": sha256(report.read_bytes()).hexdigest()}
                    child = manager.retry(old.id, stage, output=output / "child", address_revision=valid)
                saved = manager.store.restore(child.id, stage, child.output)
                self.assertEqual(saved["pending_address_revision"], valid)
                self.assertEqual((child.output / revision.REPORT).read_bytes(), report.read_bytes())
                self.assertEqual(child.parent_run, old.id)
            finally:
                manager.close()
