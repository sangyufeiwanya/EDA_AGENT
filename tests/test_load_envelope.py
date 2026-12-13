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
