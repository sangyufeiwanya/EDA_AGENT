from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from lxml import etree
from pydantic import ValidationError

from eda_agent.design_document_sections import ProposalDraft, validate_proposal_completeness
from eda_agent.design_plan import ComponentSelection, ManufacturerEvidence, PinEndpoint
from eda_agent.document_review import RequirementItem
from eda_agent.schematic_analysis import (CircuitAnalysis, CircuitComponent, CircuitNet, CircuitPin, SourceComponent,
                                          verify_planned_connectivity)
from eda_agent.spec import DesignError


class ProposalCompletenessTests(TestCase):
    def test_manufacturer_document_can_be_a_direct_pdf_mirror(self):
        details = {"package": "0603", "ratings_reference": "Electrical characteristics",
                   "pinout_reference": "Termination drawing", "package_reference": "0603 package dimensions"}
        pdf = "https://datasheet.lcsc.com/datasheet/pdf/part.pdf?productCode=C25804"
        self.assertEqual(ManufacturerEvidence(datasheet_url=pdf, **details).datasheet_url, pdf)
        with self.assertRaises(ValidationError):
            ManufacturerEvidence(datasheet_url="https://www.lcsc.com/product-detail/C25804.html", **details)

    def test_component_reply_accepts_observed_field_aliases_and_keeps_canonical_schema(self):
        row = {
            "reference": "U3", "manufacturerPartNumber": "ADS8588SIPM", "value": "ADS8588S",
            "lcscPartNumber": "C1543171", "rationale": "同步采样",
            "manufacturerEvidence": {
                "datasheet": "https://www.ti.com/lit/ds/symlink/ads8588s.pdf", "package": "LQFP-64",
                "ratingsReference": "Section 7.3", "pinoutReference": "Section 6",
                "packageReference": "Package Outline",
            },
        }
        part = ComponentSelection.model_validate(row)
        self.assertEqual((part.ref, part.part, part.lcsc_part), ("U3", "ADS8588SIPM", "C1543171"))
        fields = ComponentSelection.model_json_schema()["properties"]
        self.assertEqual(set(fields), set(part.model_dump()))
        self.assertEqual(part.evidence.pinout_reference, "Section 6")
        with self.assertRaises(ValidationError):
            ComponentSelection.model_validate({**row, "lcscPartNumber": "unknown"})

    def records(self) -> tuple[ProposalDraft, CircuitAnalysis, dict[str, RequirementItem]]:
        evidence = {"datasheet_url": "https://manufacturer.example/data/part.pdf", "package": "SMD2",
                    "ratings_reference": "Table 1", "pinout_reference": "Figure 1",
                    "package_reference": "Drawing 1"}
        proposal = ProposalDraft.model_validate({
            "summary": "LED 驱动", "components": [
                {"ref": ref, "lcsc_part": "C1234", "part": ref, "value": ref, "reason": "配套", "evidence": evidence}
                for ref in ("D1", "R1")
            ], "modules": [{"name": "显示", "component_refs": ["D1", "R1"], "circuit": "串联"}],
            "critical_connections": [{"name": "SIGNAL", "endpoints": [{"ref": "D1", "pin": "1"},
                                                                      {"ref": "R1", "pin": "1"}], "purpose": "信号"}],
            "intentional_no_connects": [{"ref": "D1", "pin": "2", "reason": "演示备用端口"}],
            "block_diagram": ["信号 → 显示"], "power_tree": ["供电"], "power_sequence": "同步",
            "power_circuit": "供电说明", "grounding": "公共地", "pcb_layout": "显示放在边缘", "environment": "室内",
            "ancillary_design": dict.fromkeys(("reliability", "emc", "testability", "manufacturability",
                                               "maintainability", "safety", "cost"), "文档见设计说明"),
            "controller_pins": [], "interface_pins": [], "coverage": [
                {"requirement_id": "REQ-01", "design": "显示电路", "verification": "通电检查", "module_names": ["显示"]}
            ],
        })
        connected = CircuitPin(number="1", name="PIN", pin_type="passive", x=0, y=0, angle=0, existing_net=None,
                               planned_net="SIGNAL", no_connect=False)
        deliberate_nc = connected.model_copy(update={"number": "2", "no_connect": True, "planned_net": None})
        parts = tuple(CircuitComponent(ref=ref, unit=1, symbol_id="lib:part", footprint_id="lib:footprint",
                                       value=ref, lcsc_part="C1234", pins=pins)
                      for ref, pins in (("D1", (connected, deliberate_nc)), ("R1", (connected,))))
        net = CircuitNet(name="SIGNAL", endpoints=(PinEndpoint(ref="D1", pin="1"), PinEndpoint(ref="R1", pin="1")))
        analysis = CircuitAnalysis(sheets=(), components=parts, source_components=(), existing_nets=(),
                                   planned_nets=(net,), source_no_connects=(),
                                   planned_no_connects=(PinEndpoint(ref="D1", pin="2"),))
        requirements = {"REQ-01": RequirementItem(category="功能需求", name="显示", target="点亮", verification="通电")}
        return proposal, analysis, requirements

    def test_complete_new_plan_can_enter_drawing(self):
        proposal, analysis, requirements = self.records()
        validate_proposal_completeness(proposal, analysis, requirements, new_design=True, layout_only=False)

    def test_missing_evidence_and_circuit_details_block_a_new_plan(self):
        proposal, analysis, requirements = self.records()
        proposal.components[0].evidence = None
        proposal.coverage[0].status = "blocked"
        source = analysis.components[0]
        floating = source.pins[0].model_copy(update={"planned_net": None})
        analysis = analysis.model_copy(update={"components": (source.model_copy(update={"pins": (floating,)}),)})
        with self.assertRaises(DesignError) as caught:
            validate_proposal_completeness(proposal, analysis, requirements, new_design=True, layout_only=False)
        self.assertIn("REQ-01 未落实", str(caught.exception))
        self.assertIn("D1/C1234 缺少厂家资料", str(caught.exception))
        self.assertIn("D1.1", str(caught.exception))
        self.assertIn("D1 没有任何连接至另一实体器件的网络", str(caught.exception))

    def test_unchanged_source_part_can_use_retained_connections(self):
        proposal, analysis, requirements = self.records()
        proposal.components[0].evidence = None
        original = SourceComponent(ref="D1", value="D1", lcsc_part="C1234", pins=("1", "2"))
        analysis = analysis.model_copy(update={"source_components": (original,)})
        validate_proposal_completeness(proposal, analysis, requirements, new_design=False, layout_only=False)

    def test_planned_no_connect_is_required_in_final_netlist(self):
        _, analysis, _ = self.records()
        xml = etree.fromstring(b'''<export><components><comp ref="D1"/><comp ref="R1"/></components><nets>
            <net name="SIGNAL"><node ref="D1" pin="1"/><node ref="R1" pin="1"/></net>
            <net name="unconnected-(D1-Pad2)"><node ref="D1" pin="2" pintype="passive"/></net>
            </nets></export>''')
        with patch("eda_agent.schematic_analysis.load_netlist_xml", return_value=xml):
            with self.assertRaisesRegex(DesignError, "missing no-connect marker for D1.2"):
                verify_planned_connectivity(analysis, Path("unused.xml"))
            xml.find(".//node[@pin='2']").set("pintype", "passive+no_connect")
            verify_planned_connectivity(analysis, Path("unused.xml"))


class ProposalFindingLocationTests(TestCase):
    def test_findings_resolve_through_chapters_designators_nets_and_rows(self):
        from eda_agent.proposal_batches import proposal_finding_locations

        previous = {
            "modules": [{"name": "同步ADC CH01–08", "component_refs": ["U3", "R422"]},
                        {"name": "24 V电源与保护", "component_refs": ["U111"]}],
            "components": [{"ref": "U3", "lcsc_part": "C1543171"}, {"ref": "U111", "lcsc_part": "C44377"},
                           {"ref": "R422", "lcsc_part": "C25804"}],
            "critical_connections": [{"name": "ADC1_AIN1P", "endpoints": [{"ref": "U3", "pin": "49"}]}],
        }
        coverage, sources = {"coverage:REQ-15"}, {"material:C22790"}

        def locate(location):
            return proposal_finding_locations([{"location": location, "issue": "x", "correction": "y"}],
                                              previous, coverage, sources)

        self.assertEqual(set(locate("同步ADC CH01–08、24 V电源与保护")), {"同步ADC CH01–08", "24 V电源与保护"})
        self.assertEqual(set(locate("U111（TPS54360DDAR，表3-1 U111 行“管脚”栏）")), {"24 V电源与保护"})
        self.assertEqual(set(locate("关键网络 ADC1_AIN1P（U3.49、R422.2）")), {"同步ADC CH01–08"})
        self.assertEqual(set(locate("coverage:REQ-15；24 V电源与保护（REQ-18）")),
                         {"coverage:REQ-15", "24 V电源与保护"})
        self.assertEqual(set(locate("material:C22790 的厂家资料链接")), {"material:C22790"})
        self.assertEqual(locate("整体文档的文字风格"), {})
