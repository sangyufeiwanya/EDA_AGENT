import unittest
from types import SimpleNamespace
from xml.etree import ElementTree as ET

from eda_agent import load_envelope as envelope


class LoadEnvelopeTests(unittest.TestCase):
    def setUp(self):
        self.source = "https://manufacturer.invalid/exact-part.pdf"
        self.part = SimpleNamespace(lcsc_part="C92401", mpn="FIXED33", datasheet_url=self.source)
        self.proof = envelope.OperatingEvidence(
            lcsc_part="C92401", mpn="FIXED33", datasheet_url=self.source,
            minimum_continuous_output_load_ma=0, recommended_input_min_v=3.5,
            recommended_input_max_v=5.5, source_locator="section 6.3", continuous_guarantee=True)

    def test_advisory_locator_length_does_not_discard_electrical_claim(self):
        from pydantic import ValidationError
        source = self.proof.model_dump()
        source["source_locator"] = "Chapter 5 / Table 1, p.12. " + "explanatory detail " * 23
        proof = envelope.OperatingEvidence.model_validate(source)
        self.assertLessEqual(len(proof.source_locator), 320)
        self.assertTrue(proof.source_locator.endswith("…"))
        self.assertIsNone(envelope.validate(self.part, [proof], 5))
        self.assertIn("输入电压", envelope.validate(self.part, [proof], 6))
        with self.assertRaises(ValidationError):
            envelope.OperatingEvidence.model_validate({**source, "source_locator": "a" * 4100})

    def test_operating_leads_do_not_alias_or_infer_missing_electrical_targets(self):
        results = envelope.operating_leads("5 V input to 3V3 low quiescent LDO", 5)
        self.assertEqual(results["C5142805"]["mpn"], "TPS7A0233DBVR")
        self.assertNotEqual(results["C5142805"]["mpn"], results["C2887324"]["mpn"])
        self.assertNotIn("C26833", envelope.operating_leads("3.3 V regulated output", 6))
        self.assertEqual(envelope.operating_leads("unknown set point", 5), {})
        self.assertEqual(envelope.operating_leads("support 3.3 V and 1.8 V", 5), {})

    def test_positive_exact_zero_load_and_input_headroom(self):
        self.assertIsNone(envelope.validate(self.part, [self.proof], 5))
        self.assertIn("输入电压", envelope.validate(self.part, [self.proof], 5.6))

    def test_typical_or_unsupported_load_does_not_count(self):
        self.assertIn("0 mA", envelope.validate(self.part, [
            self.proof.model_copy(update={"minimum_continuous_output_load_ma": 5})], 5))
        self.assertIn("0 mA", envelope.validate(self.part, [
            self.proof.model_copy(update={"continuous_guarantee": False})], 5))

    def test_exact_same_mpn_of_different_code_or_document_does_not_count(self):
        self.assertIn("没有", envelope.validate(self.part, [
            self.proof.model_copy(update={"lcsc_part": "C92402"})], 5))
        self.assertIn("文档", envelope.validate(self.part, [
            self.proof.model_copy(update={"datasheet_url": "https://different.invalid/part.pdf"})], 5))
        self.assertIn("不唯一", envelope.validate(self.part, [self.proof, self.proof], 5))

    def test_scope_is_explicit_ldo_without_independently_requested_preload(self):
        scope = SimpleNamespace(title="3.3 V LDO", scope="Power supply")
        self.assertTrue(envelope.needed("由两针接口输入 5 V 直流，板上 LDO 生成 3.3 V", scope))
        self.assertEqual(envelope.nominal_input("由两针接口输入 5 V 直流，板上 LDO 生成 3.3 V"), 5)
        self.assertFalse(envelope.needed("LDO with guaranteed idle load", scope))
        self.assertFalse(envelope.needed("24V buck regulator", scope))
        self.assertIsNone(envelope.nominal_input("输入 5 V 或输入 12 V"))


    def test_legacy_supply_path_mention_does_not_claim_regulator_placement(self):
        task = "5 V input; on-board LDO generates 3.3 V."
        for title, scope in (
            ("5V Input and Protection", "2-pin input connector, diode and input bulk cap; feeds LDO input."),
            ("受电接口", "上游稳压模块通过连接器送电；为下游 LDO 提供输入。"),
            ("Transducer port", "Powered from the linear regulator on the separate power sheet."),
            ("Power Switch", "Wire the separate bias rail from LDO output to the power switch."),
        ):
            self.assertFalse(envelope.needed(task, SimpleNamespace(title=title, scope=scope)), (title, scope))
        for title, scope in (
            ("3.3V LDO Regulator", "Sources the regulated output."),
            ("Combined power", "Connector and a reverse diode, with LDO providing the local bias."),
            ("合并供电", "含两针接口，并采用低压差稳压器生成 3.3 V。"),
        ):
            self.assertTrue(envelope.needed(task, SimpleNamespace(title=title, scope=scope)), (title, scope))

    def test_structured_scope_and_plan_require_an_owner(self):
        from eda_agent.schematic_blocks import Block, BlockPlan, plan_findings

        task = "Fit a 5 V input and a local low-dropout regulator to the assembly."
        base = dict(shared=["VIN", "GND"], copies=1, channels_per_copy=1, first_channel=1)
        def block(ref, title, scope, role):
            return Block(id=ref, title=title, scope=scope, ldo_role=role, **base)
        pad = block("port", "LDO Power Header", "The LDO input is on another sheet.", "none")
        regulator = block("supply", "Power Conversion", "Build a local 1.8 V bias rail.", "local")
        plan = BlockPlan(blocks=[pad, regulator], interface="VIN and GND join both pages.", decisions=[])
        self.assertEqual([p.id for p in plan.blocks if envelope.needed(task, p)], ["supply"])
        self.assertEqual(plan_findings(task, plan), [])
        no_owner = plan.model_copy(update={"blocks": [pad, regulator.model_copy(update={"ldo_role": "none"})]})
        self.assertIn("actual regulator placement", plan_findings(task, no_owner)[0])
        self.assertEqual(plan_findings("A purely passive jumper", no_owner), [])

    def test_native_final_export_must_use_the_qualified_code_and_page(self):
        xml = ET.fromstring('''<export><components><comp ref="U3"><fields>
            <field name="LCSC Part">C92401</field><field name="MPN">FIXED33</field>
            </fields></comp></components></export>''')
        scopes = {"power.kicad_sch": {"C92401": self.proof.model_dump()}}
        self.assertEqual(envelope.export_missing(xml, {"U3": "power.kicad_sch"}, scopes), [])
        self.assertEqual(envelope.export_missing(xml, {"U3": "unrelated.kicad_sch"}, scopes),
                         ["power.kicad_sch"])
        xml.find(".//field[@name='LCSC Part']").text = "C92402"
        self.assertEqual(envelope.export_missing(xml, {"U3": "power.kicad_sch"}, scopes),
                         ["power.kicad_sch"])


    def test_source_requires_affirmative_no_load_text_not_capacitor_or_iq(self):
        self.assertEqual(
            envelope.affirmative_excerpt("Stable with 0 mA of load current; there is no minimum load requirement."),
            "there is no minimum load requirement")
        self.assertIsNotNone(envelope.affirmative_excerpt("There is no\nminimum output load current required."))
        for source in (
            "The LDO has no minimum ESR requirement. A minimum load of 10 uA is recommended.",
            "Regload: Iout = 1.0 mA to 300 mA. Iq: 0.02 mA.",
            "The device is not stable with 0 mA of load current.",
            "A plot at 0 mA is typical and no guarantee is provided.",
        ):
            with self.subTest(source=source):
                self.assertIsNone(envelope.affirmative_excerpt(source))


    def test_zero_lower_bound_requires_the_normative_table_and_labeled_columns(self):
        row = "IOUT        Output current    0       300      mA"
        heading = "6.3   Recommended Operating Conditions"
        columns = "                         MIN     NOM      MAX  UNIT"
        self.assertEqual(envelope.recommended_zero_row("\n".join((heading, columns, row))),
                         "IOUT Output current 0 300 mA")
        for bad in ("\n".join(("6.3 Electrical Characteristics", columns, row)),
                    "\n".join((heading, row)), "\n".join((heading, columns, "6.4 Typical", row)),
                    "\n".join((heading, columns, row.replace(" 0 ", " 10 ")))):
            self.assertIsNone(envelope.recommended_zero_row(bad))

    def test_newer_manufacturer_pdf_must_match_sku_pdf_repeated_imprint(self):
        imprint = ["Source www.example.invalid", "www.example.invalid"]
        self.assertTrue(envelope.original_publisher(imprint, "https://www.example.invalid/spec.pdf"))
        self.assertFalse(envelope.original_publisher(imprint, "https://www.other.invalid/spec.pdf"))
        self.assertFalse(envelope.original_publisher(imprint[:1], "https://www.example.invalid/spec.pdf"))
        self.assertFalse(envelope.original_publisher(imprint, "http://www.example.invalid/spec.pdf"))


    def test_pdf_parser_dependency_error_becomes_a_bounded_material_error(self):
        from unittest.mock import patch
        from pypdf.errors import DependencyError
        from eda_agent.schematic_ai import PartEvidence
        from eda_agent.spec import DesignError

        p = PartEvidence(refs=["U1"], lcsc_part=self.part.lcsc_part, mpn=self.part.mpn,
                         datasheet_url=self.source, ratings="Fixture regulator", pin_mapping="exact",
                         package_and_pads="instrument fixture")
        linked = f"https://datasheet.lcsc.com/datasheet/pdf/{'1' * 32}.pdf?productCode={p.lcsc_part}"
        with patch.object(envelope, "_download", return_value=b"%PDF-mock"), \
                patch.object(envelope, "_pages", side_effect=DependencyError("AES helper missing")):
            with self.assertRaisesRegex(DesignError, "PDF 无法读取"):
                envelope.pdf_witness(p, lambda _: linked)


    def test_effective_capacitance_contract_ignores_typical_bom_and_remote_bypass(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        floor = envelope.capacitance_floors([
            "Typical Application BOM: example output capacitor 0.1 µF.",
            "An input capacitor of 1 µF is required from the input to ground to provide stability. "
            "This family requires an output capacitor of 1 µF or greater to maintain stability.",
            "For stability, effective output capacitance of 0.5 µF minimum required for stability.",
        ])
        self.assertEqual(floor["input"]["minimum_uf"], 1)
        self.assertEqual(floor["output"], {"minimum_uf": 0.5, "pdf_page": 3, "explicit_effective": True})
        self.assertFalse(envelope.capacitance_floors(["Test configuration: 10 µF output capacitor"]))
        row = {"source_witness": {"capacitance_floors": {
            "output": {"minimum_uf": 1, "pdf_page": 10, "explicit_effective": False}}}}
        parts = {code: SimpleNamespace(mpn=mpn, symbol=kind, pins=pins) for code, mpn, kind, pins in (
            ("C1", "fixture-regulator", "U", {"1": "GND_1", "2": "OUT_2"}),
            ("C2", "different-maker-cap", "C", {"1": "1_1", "2": "2_2"}),
        )}
        placements = {"U7": "C1", "C3": "C2"}
        nets = [[("U7", "1"), ("C3", "2"), ("C9", "2")],
                [("U7", "2"), ("C3", "1"), ("C9", "1")]]
        ev = {"C2": {"ratings": "1 µF ±10%, 25 V X7R"}}
        points = {"url": "fixture", "sha256": "1"*64, "nominal_uf": 1, "points": [(0,0),(3,-8),(4,-10),(5,-20)]}
        with (patch.object(envelope, "_bias_curve", return_value=points),
              patch.object(envelope, "symbol_pins", side_effect=lambda p: [
                  {"number": n, "name": name, "style": 1} for n, name in p.pins.items()]),
              patch("eda_agent.materials.properties", side_effect=lambda s: {"Reference": s})):
            issues = list(envelope.explicit_cap_conflicts(
                placements, nets, ev, {"C1": row}, parts, ["GND", "/power/VDD_3V3"]))
            self.assertIn("0.914", issues[0])
            self.assertIn("低于原厂", issues[0])
            # Agent prose disagrees; the manufacturer's exact nameplate wins.
            conflicting_ratings = {"C2": {"ratings": "2.2 µF ±10%, X7R voltage 25 V"}}
            self.assertEqual(list(envelope.explicit_cap_conflicts(
                placements, nets, conflicting_ratings, {"C1": row}, parts, ["GND", "+3.3V"])), issues)
            points["nominal_uf"] = 2.2
            self.assertFalse(list(envelope.explicit_cap_conflicts(
                placements, nets, conflicting_ratings, {"C1": row}, parts, ["GND", "+3.3V"])))
            self.assertFalse(list(envelope.explicit_cap_conflicts(
                placements, nets, ev, {"C1": row}, parts, ["GND", "UNKNOWN"])))
        body = ('CL10B105KA8NNNC "graphType":"DCBias","dsDcFre":1000,"dsDcSign":1.0,'
                '"chartList":[{"asixYOption":"DeltaC","data":[{"x":"0","y":"0"},{"x":"5","y":"-17.5"}]}]}').encode()
        self.assertEqual(envelope._samsung_curve(body, "CL10B105KA8NNNC"), [(0,0),(5,-17.5)])
        unordered = body.replace(b'{"x":"5","y":"-17.5"}',
                                 b'{"x":"5","y":"-17.5"},{"x":"3","y":"-8"}')
        self.assertEqual(envelope._samsung_curve(unordered, "CL10B105KA8NNNC"),
                         [(0,0),(3,-8),(5,-17.5)])
        conflicting = unordered.replace(b'{"x":"3","y":"-8"}',
                                        b'{"x":"3","y":"-8"},{"x":"3","y":"-7"}')
        self.assertIsNone(envelope._samsung_curve(conflicting, "CL10B105KA8NNNC"))
        self.assertIsNone(envelope._samsung_curve(body, "CL10B105KA8NNNE"))
        self.assertIsNone(envelope._samsung_curve(body.replace(b'1000',b'100'), "CL10B105KA8NNNC"))

    def test_effective_stability_floor_requires_affirmative_bound_on_explicit_endpoint(self):
        parse = envelope.capacitance_floors
        self.assertEqual(parse(["The regulator is stable with an effective capacitance of "
                                "0.25 uF or greater on the output."]), {
            "output": {"minimum_uf": 0.25, "pdf_page": 1, "explicit_effective": True}})
        self.assertEqual(parse(["It is stable with effective capacitance of 0.2 uF or larger at the input. "
                                "An output capacitor of 1 uF is recommended."]), {
            "input": {"minimum_uf": 0.2, "pdf_page": 1, "explicit_effective": True}})
        for text in ("It is not stable with effective capacitance of 1 uF or larger at the output.",
                     "Only if BIAS is enabled, it is stable with effective capacitance of 1 uF or larger at the output.",
                     "It is stable with effective capacitance of 1 uF or larger on the output only if MODE is high.",
                     "It is stable with effective capacitance of 1 uF or larger.",
                     "It is stable with effective capacitance of 1 uF at the output."):
            self.assertEqual(parse([text]), {}, text)

    def test_output_esr_uses_explicit_regulator_limits_and_actual_endpoints(self):
        from test_indicator_polarity import part
        source = ("Frequency compensation for the regulator is provided by capacitor C out and its use is "
                  "mandatory to ensure output stability. A minimum capacitance value of 4.7 /C0109F with an "
                  "equivalent series resistance (ESR) that is within the limits of 33 m/C0087 (typ) to "
                  "2.2 /C0087 is required.")
        window = envelope.output_esr_limit([source])
        self.assertEqual(window, {"max_esr_ohm": 2.2, "pdf_page": 1})
        self.assertIsNone(envelope.output_esr_limit(["Typical capacitor graph ESR 2.2 Ω."]))
        parts = {"C1": part("C1", "U", ["OUT","GND"]), "C2": part("C2", "C", ["1","2"])}
        proof = {"C1":{"source_witness":{"output_capacitor_limits":window}}}
        connected = [[("U4","1"),("C7","1")], [("U4","2"),("C7","2")]]
        placements = {"U4":"C1","C7":"C2"}
        bad = {"C2":{"ratings":"22 uF, ESR 2.4 ohm @ 100 kHz"}}
        self.assertIn("2.4", list(envelope.explicit_cap_conflicts(placements, connected, bad, proof, parts))[0])
        good = {"C2":{"ratings":"22 uF, ESR max 1.1 Ω @ 100 kHz"}}
        self.assertEqual(list(envelope.explicit_cap_conflicts(placements, connected, good, proof, parts)), [])
        xml = ET.fromstring('''<export><components><comp ref="U4"><fields>
                 <field name="LCSC Part">C1</field></fields></comp><comp ref="C7"><fields>
                 <field name="LCSC Part">C2</field></fields></comp></components><nets>
                 <net name="OUT"><node ref="U4" pin="1"/><node ref="C7" pin="1"/></net>
                 <net name="GND"><node ref="U4" pin="2"/><node ref="C7" pin="2"/></net>
                 </nets></export>''')
        owners = {"U4":"power.kicad_sch","C7":"power.kicad_sch"}
        self.assertEqual(len(list(envelope.exported_cap_conflicts(xml, owners,
                         {"power.kicad_sch":proof}, bad, SimpleNamespace(parts=parts)))), 1)
