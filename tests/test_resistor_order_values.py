import unittest
from decimal import Decimal
from types import SimpleNamespace
from xml.etree import ElementTree as ET
from eda_agent import resistor_order_values as values


class ResistanceOrderTests(unittest.TestCase):
    def test_value_decoder_preserves_ohms_and_case_sensitive_prefixes(self):
        for part,value in (("0603WAF1000T5E","100"),("0603WAF100JT5E","10"),
                           ("0603WAF1003T5E","100000"),("0603WAF1912T5E","19100")):
            self.assertEqual(values.nominal_mpn(part),Decimal(value))
        for part in ("C22775","AB1000","0603WAF1000Q3E","0603WAF604JT5E"):
            self.assertIsNone(values.nominal_mpn(part))
        for label,ohms in (("10R","10"),("49R9","49.9"),("19.1 kΩ","19100"),
                           ("1mΩ","0.001"),("1MΩ","1000000"),("100 Ω ±1%","100")):
            self.assertEqual(values.nominal_label(label),Decimal(ohms))

    def test_bom_check_uses_physical_ref_and_completely_matched_installed_identity(self):
        xml=ET.fromstring('<export><components><comp ref="R42"><footprint>lib:R0603</footprint><value>10R</value>'
            '<fields><field name="LCSC Part">C22775</field><field name="MPN">0603WAF1000T5E</field></fields>'
            '</comp></components></export>')
        part=SimpleNamespace(mpn="0603WAF1000T5E",footprint_id="lib:R0603")
        got,=values.inspect(xml,{"C22775":part},{"R42":"power"})
        self.assertEqual((Decimal(got["schematic_ohm"]),Decimal(got["order_ohm"])),(10,100))
        self.assertEqual(values.inspect(xml,{"C22775":part},{}),[])
        comp=xml.find("./components/comp")
        comp.find("value").text="100R"
        self.assertEqual(values.inspect(xml,{"C22775":part},{"R42":"power"}),[])
        comp.find("value").text="10R"
        ET.SubElement(comp,"property",name="dnp")
        self.assertEqual(values.inspect(xml,{"C22775":part},{"R42":"power"}),[])
