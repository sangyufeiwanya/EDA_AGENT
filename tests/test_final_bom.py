import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

from eda_agent import final_bom
from eda_agent.spec import DesignError


class ProcurementBOMTests(unittest.TestCase):
    def test_same_native_connections_do_not_excuse_stale_order_code(self):
        xml=ET.fromstring("""<export><components>
          <comp ref="R116"><value>10R</value><footprint>lib:R0603</footprint><fields>
          <field name="MPN">0603WAF100JT5E</field><field name="LCSC Part">C22859</field>
          </fields></comp>
          <comp ref="R117"><value>10R</value><footprint>lib:R0603</footprint><fields>
          <field name="MPN">0603WAF100JT5E</field><field name="LCSC Part">C22859</field>
          </fields><property name="dnp"/></comp>
          <comp ref="TP2"><value>external</value><property name="exclude_from_bom"/></comp>
          </components><nets><net name="example"><node ref="R116" pin="1"/></net></nets></export>""")
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/"bom.csv"
            base="Reference,Value,Footprint,MPN,LCSC Part,DNP\nR116,10R,lib:R0603,0603WAF100JT5E,C22859,\nR117,10R,lib:R0603,0603WAF100JT5E,C22859,DNP\n"
            path.write_text(base,encoding="utf-8")
            self.assertEqual(final_bom.compare(path,xml),{"instances":2,"dnp":1,"distinct_parts":1})
            for invalid in (base.replace("C22859","C22775",1),base.replace(",DNP\n",",\n"),
                            base.replace("R117,","R116,"),base.replace("Footprint,","Package,"),
                            base.replace("lib:R0603,","lib:R0805,",1)):
                path.write_text(invalid,encoding="utf-8")
                with self.assertRaises(DesignError):
                    final_bom.compare(path,xml)
