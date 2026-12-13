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
