"""Electrical addresses use exact physical pads and actual net identity."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from eda_agent import bus_straps, workflow
from eda_agent.schematic_blocks import BlockPlan


class StrapTests(unittest.TestCase):
    def setUp(self):
        self.a = SimpleNamespace(mpn="PCA9535PWR", footprint_id="lcsc_C3202154:TSSOP-24_L7.8")
        self.b = SimpleNamespace(mpn="PCF8574DWR", footprint_id="lcsc_C9:SOIC-16_L10.3")
        self.parts = SimpleNamespace(parts={"C3202154": self.a, "C9": self.b})

    def test_same_pair_across_pages_and_different_device_families(self):
        root, refs = self.fixture()
        report = bus_straps.inspect(root, self.parts, refs)
        self.assertEqual([d["ref"] for d in report["collisions"][0]["devices"]], ["U17", "U28"])
        self.assertEqual(report["collisions"][0]["address_7bit"], "0x20")
        self.assertEqual({d["sheet"] for d in report["collisions"][0]["devices"]}, {"tia-1", "tia-2"})

    def test_geometric_names_irrelevant_distinct_strap_or_bus_is_not_a_collision(self):
        for b_high, other_bus in [(True, False), (False, True)]:
            with self.subTest(b_high=b_high, other_bus=other_bus):
                root, refs = self.fixture(b_high=b_high, other_bus=other_bus)
                report = bus_straps.inspect(root, self.parts, refs)
                self.assertEqual(report["collisions"], [])
                self.assertEqual(len(report["devices"]), 2)
                self.assertEqual(report["devices"][1]["address_7bit"], "0x21" if b_high else "0x20")

    def test_unknown_and_unverified_package_are_never_treated_as_strap_low(self):
        root, refs = self.fixture(floating=True)
        report = bus_straps.inspect(root, self.parts, refs)
        self.assertEqual(report["collisions"], [])
        self.assertEqual(report["devices"][1]["state"], "unknown")
        self.b.footprint_id = "lcsc_C9:QFN-16"
        self.assertEqual([d["ref"] for d in bus_straps.inspect(root, self.parts, refs)["devices"]], ["U17"])
        self.a.footprint_id = "lcsc_C3202154:SOIC-24"
        self.assertFalse(bus_straps.applicable(self.parts))

    def test_fitting_status_and_stale_native_identity_are_excluded(self):
        root, refs = self.fixture()
        c = root.findall("components/comp")[1]
        dnp = ET.SubElement(c, "property", name="dnp")
        self.assertEqual(bus_straps.inspect(root, self.parts, refs)["collisions"], [])
        c.remove(dnp)
        c.find("fields/field[@name='MPN']").text = "PCA9535PWR"
        self.assertEqual(bus_straps.inspect(root, self.parts, refs)["collisions"], [])

    def test_real_workflow_holds_before_asking_ai_to_review_address_conflict(self):
        raw, owners = self.fixture()
        with TemporaryDirectory() as folder:
            out = Path(folder)
            (out / "reports").mkdir()
            file = out / "native.xml"
            ET.ElementTree(raw).write(file, encoding="utf-8")
            project = SimpleNamespace(name="demo", output=out, primary=Path("demo.kicad_sch"))
            plan = BlockPlan(interface="demo", decisions=[], blocks=[
                dict(id="copies", title="Copies", scope="two pages", shared=[], copies=2,
                     channels_per_copy=1, first_channel=1)])
            state = {"inputs": workflow.RunInputs("demo", out, task="Read two I2C ports", autonomy=3),
                     "materials": self.parts, "schematic_project": project, "snapshot": Mock(),
                     "kicad": Mock(), "artifacts": {}, "schematic_design": {"materials": {}},
                     "block_plan": plan.model_dump(), "block_records": {"copies":{"sheets":list(owners.values())}}}
            state["kicad"].export_netlist.return_value = file
            with (patch.object(workflow.pin_contracts, "reviewed_design", return_value=state["schematic_design"]),
                  patch.object(workflow, "review_block_drawings", return_value={}),
                  patch.object(workflow.decoupling, "component_owners", return_value=owners),
                  patch.object(workflow, "review_project", side_effect=AssertionError("no AI review on collision"))):
                checked = workflow._review_current_schematic(state)
            self.assertEqual(checked["status"], "needs_human_review")
            self.assertIn("U17, U28", checked["reason"])
            self.assertIn("0x20", checked["reason"])
            self.assertTrue((out / checked["artifacts"]["i2c_straps"]).is_file())

    def fixture(self, b_high=False, other_bus=False, floating=False):
        data = ET.Element("export")
        comps = ET.SubElement(data, "components")
        for ref, (code, p) in zip(("U17", "U28"), self.parts.parts.items(), strict=True):
            desc = ET.SubElement(comps, "comp", ref=ref)
            ET.SubElement(desc, "footprint").text = p.footprint_id
            fields = ET.SubElement(desc, "fields")
            ET.SubElement(fields, "field", name="LCSC Part").text = code
            ET.SubElement(fields, "field", name="MPN").text = p.mpn
        nets = ET.SubElement(data, "nets")

        def net(name, pins, pintype="input"):
            item = ET.SubElement(nets, "net", name=name)
            for ref, numbers in pins:
                for p in numbers.split():
                    ET.SubElement(item, "node", ref=ref, pin=p, pintype=pintype)
        if other_bus:
            for ref, pins in (("U17", ("22", "23")), ("U28", ("14", "15"))):
                net("CLK", [(ref, pins[0])])
                net("DATA", [(ref, pins[1])])
        else:
            net("CLK_SHARED", [("U17", "22"), ("U28", "14")])
            net("DATA_SHARED", [("U17", "23"), ("U28", "15")])
        net("LOW", [("U17", "12 21 2 3"), ("U28", "8 2 3" if b_high or floating else "8 1 2 3")])
        net("HIGH", [("U17", "24"), ("U28", "16 1" if b_high else "16")])
        if floating:
            net("unconnected-(U28-A0)", [("U28", "1")], "input+no_connect")
        return data, {"U17":"tia-1", "U28":"tia-2"}
