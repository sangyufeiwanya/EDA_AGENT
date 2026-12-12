"""Two native converter instances, one LQFP100, one driven common serial clock."""
import json
import tempfile
import unittest
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from eda_agent import sexp, spi_clock, strap_repair as strap, workflow
from eda_agent.agent_backends import QoderCLI
from eda_agent.kicad import KiCad, find_tools
from eda_agent.materials import MaterialLibrary
from eda_agent.net_partition import exported_partition_findings
from eda_agent.schematic_blocks import BlockReply, commit_block, drawing_digest, review_block_drawings
from eda_agent.schematic_drawing import CompactDrawing
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.spec import DesignError
from test_pin_contracts import fixture_part
from test_strap_repair import PARTS, fixture, net


SCOPE = ("MCU 最小系统；拥有 ADC_CONVST 触发、ADC_SCLK、ADC_RST（高有效）、GAIN_S0/GAIN_S1 增益码、"
         "UART_DBG_TX/RX、CAN1_TX/RX、CAN2_TX/RX、LED_RUN/LED_ERR；SPI1_MISO 收 ADC1_DOUTA，"
         "SPI2_MISO 收 ADC2_DOUTA，BUSY 后每片读 128 个 SCLK")


def connect(drawing, pin):
    drawing.no_connects.remove(("U1", pin))
    net(drawing, "ADC_SCLK").pins.append(("U1", pin))
    return drawing


class SPIClockTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        project = stage_schematic_project("fixture", self.out, None)
        self.plan, adc = fixture()
        self.mcu = self.plan.blocks[0]
        self.mcu.scope = SCOPE
        library = workflow.Library(self.out, None)
        self.materials = MaterialLibrary(self.out, library, include_3d=False)
        for code, args in {**PARTS, "C28730": ("STM32F407VET6", "U", 100), "C111": ("Fixture", "J", 24)}.items():
            part = fixture_part(self.out, code, *args)
            for i, pin in enumerate(sexp.children(sexp.child(part.symbol, "symbol"), "pin")):
                if code == "C28730":
                    sexp.child(pin, "at")[1:3] = [25.4*(i//25), 2.54*(i%25)]
                if code == "C575544":
                    sexp.child(pin, "at")[1:3] = [-27.94+45.72*(i//32), 2.54*(i%32-16)]
            self.materials.parts[code] = part
            self.materials.register(part)
        proposal = strap.StrapRepair(block="adc", attempt=6, sha256="a"*64, ref="U1",
                       profile="ads8588s-5v-external-serial", supply="+3V3", ground="GND", reference="REF25",
                       serial_data="ADC{copy}_DOUTA", join_refcaps=True)
        strap._checked_profile(adc, self.plan.blocks[1], proposal, self.materials, apply=True)
        u = {"ADC_SCLK": 30, "ADC1_DOUTA": 31, "ADC2_DOUTA": 53, "ADC1_CS": 28, "ADC2_CS": 29,
             "ADC_CONVST": 10, "ADC_RST": 11, "BUSY1": 12, "BUSY2": 13}
        nets = {k: [("U1", str(p))] for k, p in u.items()}
        for i, name in enumerate(sorted(set(self.mcu.shared) - u.keys()), 1):
            nets[name] = [("J1", str(i))]
        for i, (name, p) in enumerate(zip(("CAN2_RX","CAN2_TX","CAN1_RX","CAN1_TX"), (91, 92, 95, 96)), 21):
            nets[name] = [("J1", str(i)), ("U1", str(p))]
        self.template = CompactDrawing(placements=[dict(ref="U1", part="C28730", value="MCU", x=50, y=110, rotation=0),
              dict(ref="J1", part="C111", value="Fixture", x=200, y=110, rotation=0)],
              nets=[dict(name=name, pins=p, shared=name in self.mcu.shared) for name, p in nets.items()],
              no_connects=[("U1", str(i)) for i in range(1, 101) if i not in (*u.values(), 91, 92, 95, 96)])
        self.adc = adc
        self.state = dict(inputs=workflow.RunInputs("fixture", self.out, task="fixture", autonomy=3), artifacts={
                          "schematic": project.primary.as_posix()}, schematic_project=project, snapshot=project.snapshot(),
                          library=library, materials=self.materials, block_plan=self.plan.model_dump(), block_queue=[],
                          block_records={}, max_schematic_rounds=5, agent_backends={"schematic_design": QoderCLI(("fake",), None)},
                          schematic_design={"materials": {c: {"mpn": p.mpn} for c, p in self.materials.parts.items()}})

    def save(self):
        state = self.state
        for b, d, indices in zip(self.plan.blocks, [self.template, self.adc], [[6], [39,41]]):
            refs = {f"blocks/{b.id}-{i:02d}.kicad_sch": {"U1": f"U{n}"} for i, n in enumerate(indices, 1)}
            snap, refs = commit_block(state["schematic_project"], state["snapshot"], self.plan, b, d,
                                     self.materials, previous_refs=refs)
            state["snapshot"] = snap
            row = dict(status="saved", drawing_attempt=1, drawing_response=1, sheets=list(refs), references=refs,
                       codes=sorted({p.part for p in d.placements}), drawing_digest=drawing_digest(d),
                       sheet_digests={f: sha256(snap.files[Path(f)].source.encode()).hexdigest() for f in refs})
            state["block_records"][b.id] = row
            folder = self.out/"reports"/"blocks"/b.id
            folder.mkdir(parents=True, exist_ok=True)
            (folder/"drawing-01.json").write_text(BlockReply(drawing=d, missing_materials=[],
                                                             summary="fixture").model_dump_json())

    def tool(self):
        try:
            exe, root = find_tools(None, None)
        except DesignError as error:
            self.skipTest(str(error))
        self.state["kicad"] = self.materials.library.kicad = KiCad(exe, self.out, root)
        workflow.write_library_tables(self.state, self.state["snapshot"])
        return self.state["kicad"]

    def test_actual_dual_spi_queue_and_only_one_existing_nc_may_change(self):
        self.save()
        state = self.state
        update = workflow.review_schematic(state)
        self.assertEqual(update["block_queue"], [self.mcu.id])
        self.assertNotIn("spi_clock_guard", state["block_records"][self.mcu.id])
        row = update["block_records"][self.mcu.id]
        self.assertEqual(row["spi_clock_guard"]["available"], ["52", "47"])
        self.assertIn("U1.52 (PB13)", row["drawing_findings"][0])
        self.assertEqual(workflow.verify_schematic(state)["block_queue"], [self.mcu.id])
        for p in ("47", "52"):
            spi_clock.validate_guard(row, connect(self.template.model_copy(deep=True), p))
        for fault in ("no_change", "both", "nss", "can", "source", "data", "deleted"):
            d = self.template.model_copy(deep=True)
            if fault != "no_change":
                connect(d, "52")
            if fault == "both":
                connect(d, "47")
            if fault == "nss":
                connect(d, "51")
            if fault == "can":
                net(d, "CAN2_TX").pins.remove(("U1", "92"))
            if fault == "source":
                net(d, "ADC_SCLK").pins.remove(("U1", "30"))
            if fault == "data":
                net(d, "ADC1_DOUTA").pins = [("U1", "53")]
            if fault == "deleted":
                d.placements.pop()
            with self.subTest(fault=fault), self.assertRaises(DesignError):
                spi_clock.validate_guard(row, d)
        self.assertEqual(workflow.review_schematic({**state, "max_schematic_rounds": 1})["status"], "failed")

    def test_gpio_and_unproven_templates_are_not_a_hardware_spi_contract(self):
        self.save()
        state = self.state
        for scope in ("ADC_SCLK；SPI1_MISO 收 ADC1_DOUTA，GPIO 软件读取 ADC2_DOUTA",
                      "ADC_SCLK；GPIO 模拟 SPI1_MISO 收 ADC1_DOUTA，SPI2_MISO 收 ADC2_DOUTA",
                      SCOPE.replace("ADC2_DOUTA", "OTHER"), "SPI1_MISO，SPI2_MISO，ADC_SCLK"):
            state["block_plan"]["blocks"][0]["scope"] = scope
            self.assertFalse(workflow._template_repairs(state, "review_schematic"))
        for explicit in ("改用软件 SPI 口采集", "SPI2 为主模式", "GPIO 模拟读取"):
            state["block_plan"] = {**self.plan.model_dump(), "interface": explicit}
            self.assertFalse(workflow._template_repairs(state, "review_schematic"))
        state["block_plan"] = self.plan.model_dump()
        part = self.materials.parts["C28730"]
        self.materials.parts["C28730"] = replace(part, mpn="STM32F407ZET6")
        self.assertFalse(workflow._template_repairs(state, "review_schematic"))
        self.materials.parts["C28730"] = part
        state["block_records"]["adc"]["drawing_digest"] = "stale"
        self.assertFalse(workflow._template_repairs(state, "review_schematic"))

    def test_missing_evidence_or_indirect_bus_does_not_authorize_reassignment(self):
        self.save()
        records = self.state["block_records"]
        pages = review_block_drawings(self.out, self.plan, records, self.state["snapshot"])
        mcu = pages[records[self.mcu.id]["sheets"][0]]
        first = pages[records["adc"]["sheets"][0]]
        self.assertTrue(spi_clock.saved_contract(self.plan, records, pages, self.materials))
        mcu["no_connects"].remove(["U6", "47"])
        self.assertFalse(spi_clock.saved_contract(self.plan, records, pages, self.materials))
        mcu["no_connects"].append(["U6", "47"])
        sck = next(n["pins"] for n in mcu["nets"] if n["name"] == "ADC_SCLK")
        sck.append(["R71", "1"])
        self.assertFalse(spi_clock.saved_contract(self.plan, records, pages, self.materials))
        sck.pop()
        next(n["pins"] for n in first["nets"] if n["name"] == "GND").remove(["U39", "33"])
        self.assertFalse(spi_clock.saved_contract(self.plan, records, pages, self.materials))

    def test_one_free_candidate_may_not_replace_an_occupied_can_pin(self):
        self.template.no_connects.remove(("U1", "52"))
        net(self.template, "CAN2_TX").pins.append(("U1", "52"))
        self.save()
        row = workflow.review_schematic(self.state)["block_records"][self.mcu.id]
        self.assertEqual(row["spi_clock_guard"]["available"], ["47"])
        d = connect(self.template.model_copy(deep=True), "47")
        spi_clock.validate_guard(row, d)
        net(d, "CAN2_TX").pins.remove(("U1", "52"))
        net(d, "ADC_SCLK").pins.append(("U1", "52"))
        with self.assertRaises(DesignError):
            spi_clock.validate_guard(row, d)

    def test_occupied_pads_not_stolen(self):
        for pin in ("47", "52"):
            self.template.no_connects.remove(("U1", pin))
            net(self.template, "CAN2_RX").pins.append(("U1", pin))
        self.save()
        result = workflow.review_schematic(self.state)
        self.assertEqual(result["status"], "failed")
        self.assertIn("已占用", result["reason"])
        self.assertNotIn("block_queue", result)

    def test_kicad_cross_sheet_missing_then_corrected_via_redraw_preserves_adcs(self):
        self.save()
        tool = self.tool()
        state = self.state
        path = self.out/state["schematic_project"].primary
        xml = tool.export_netlist(path)
        self.assertFalse(exported_partition_findings(state, xml))
        check = spi_clock.export_report(state, xml)
        self.assertEqual((check["mcu"], check["miso"][1]["adc"], check["miso"][2]["adc"]), ("U6","U39","U41"))
        self.assertFalse(check["receivers"])
        pages = {file: (self.out/file).read_bytes() for file in state["block_records"]["adc"]["sheets"]}
        state.update(workflow.review_schematic(state))

        def draw(_backend, context, folder, _cwd, attempt):
            self.assertIn("SPI2", context["findings"][0])
            self.assertIn(["U1", "52"], context["previous_drawing"]["no_connects"])
            d = connect(self.template.model_copy(deep=True), "52")
            if attempt == 2:
                connect(d, "47")
            reply = BlockReply(drawing=d, missing_materials=[], summary="fixture")
            (folder/f"drawing-{attempt:02d}.json").write_text(reply.model_dump_json())
            return reply

        with patch.object(workflow, "draw_block", side_effect=draw):
            state.update(workflow.draw_function_block(state))
            self.assertEqual(state["block_queue"], [self.mcu.id])
            state.update(workflow.draw_function_block(state))
        self.assertEqual(state["block_queue"], [])
        self.assertNotIn("spi_clock_guard", state["block_records"][self.mcu.id])
        self.assertFalse(workflow._template_repairs(state, "review_schematic"))
        self.assertEqual(pages, {file:(self.out/file).read_bytes() for file in pages})
        xml = tool.export_netlist(path)
        self.assertFalse(exported_partition_findings(state, xml))
        self.assertEqual(spi_clock.export_report(state, xml)["receivers"], ["52"])

    def test_geometry_only_digest_change_prevents_rewrite_but_not_actual_xml_gate(self):
        self.save()
        self.tool()
        self.state["block_records"][self.mcu.id]["sheet_digests"] = {}
        self.assertFalse(workflow._template_repairs(self.state, "verify_schematic"))
        erc = SimpleNamespace(passed=True, report="test.json", summary=lambda: {})
        # This fixture models only SPI connectivity, not populated power support.
        with patch.object(KiCad, "check", return_value=erc), \
                patch.object(workflow.decoupling, "export_report", return_value={}):
            result = workflow.verify_schematic(self.state)
        self.assertEqual(result["status"], "failed")
        self.assertIn("SPI2", result["reason"])
        self.assertNotIn("netlist", result["artifacts"])

    def test_native_standard_slave_mosi_reports_actual_pin_despite_legacy_plan(self):
        connect(self.template, "52")
        self.template.no_connects.remove(("U1", "54"))
        self.template.no_connects.append(("U1", "53"))
        net(self.template, "ADC2_DOUTA").pins = [("U1", "54")]
        self.save()
        tool = self.tool()
        xml = tool.export_netlist(self.out / self.state["schematic_project"].primary)
        actual = spi_clock.export_report(self.state, xml)
        self.assertEqual(actual["receivers"], ["52"])
        self.assertEqual(actual["miso"][2]["pin"], "54")
        self.assertEqual(actual["spi2_input"], "MOSI")
        self.assertFalse(actual["plan_matches_data_input"])
        link, = spi_clock.review_witness(self.state, xml, "Synchronize both ADCs").values()
        self.assertEqual(link["adc2_receive"]["pin"], "54")
        self.assertEqual(link["clock_receiver"]["direction"], "input")
        self.assertTrue(link["historical_spi2_miso_assignment"])
        self.assertFalse(spi_clock.review_witness(self.state, xml, "Require SPI2 MISO input"))
        self.assertIn("NSS", actual["advisory"])
        self.assertFalse(workflow._template_repairs(self.state, "verify_schematic"))

    def test_pb10_is_valid_even_if_pb13_unused_and_alternate_miso_pc2(self):
        connect(self.template, "47")
        self.template.no_connects.remove(("U1", "17"))
        self.template.no_connects.append(("U1", "53"))
        net(self.template, "ADC2_DOUTA").pins = [("U1", "17")]
        self.save()
        tool = self.tool()
        self.assertFalse(workflow._template_repairs(self.state, "verify_schematic"))
        erc = SimpleNamespace(passed=True, report="test.json", summary=lambda: {})
        # This fixture models only SPI connectivity, not populated power support.
        with patch.object(KiCad, "check", return_value=erc), \
                patch.object(workflow.decoupling, "export_report", return_value={}):
            result = workflow.verify_schematic(self.state)
        self.assertNotIn("status", result)
        report = json.loads((self.out/result["artifacts"]["spi_clock_review"]).read_text(encoding="utf-8"))
        self.assertEqual(report["receivers"], ["47"])
        self.assertIn("BIDIOE=0", report["advisory"])
        self.assertIn("NSS", report["advisory"])
        self.assertNotIn("spi_clock_review", workflow.unverified_artifacts(result["artifacts"]))
