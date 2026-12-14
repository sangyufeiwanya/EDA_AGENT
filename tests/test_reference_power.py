import unittest
from types import SimpleNamespace
from xml.etree import ElementTree as ET
from eda_agent import reference_power as power


def case(ind=True, rect=True):
    parts = {
        "C54792": SimpleNamespace(mpn="TPS63700DRCR", footprint_id="lib:VSON-10_X"),
        "C7428237": SimpleNamespace(mpn="SS36(SMA)", footprint_id="lib:DO-214AC_X"),
        "C13": SimpleNamespace(mpn="fixture-coil", footprint_id="lib:L") }
    refs = {"IC7":"C54792", "L55":"C13", "D22":"C7428237"}
    doc = ET.Element("export")
    comps = ET.SubElement(doc, "components")
    for ref, code in refs.items():
        meta = parts[code]
        c = ET.SubElement(comps, "comp", ref=ref)
        ET.SubElement(c, "footprint").text = meta.footprint_id
        fields = ET.SubElement(c, "fields")
        ET.SubElement(fields, "field", name="LCSC Part").text = code
        ET.SubElement(fields, "field", name="MPN").text = meta.mpn
    nets = ET.SubElement(doc, "nets")
    groups = [["IC7.5"], ["IC7.6","L55.1"], ["IC7.8"], ["IC7.2","IC7.7","IC7.11"]]
    groups[3 if ind else 0].append("L55.2")
    groups[1].append("D22.1" if rect else "D22.2")
    groups[2].append("D22.2" if rect else "D22.1")
    for k, group in enumerate(groups):
        net = ET.SubElement(nets,"net",name=f"任意-{k}")
        for edge in group:
            ref, pin = edge.split(".")
            ET.SubElement(net,"node",ref=ref,pin=pin)
    return doc, SimpleNamespace(parts=parts), {k:"power-x" for k in refs}


class ReferenceInverterTest(unittest.TestCase):
    def test_separates_two_errors_and_correct_branch(self):
        for i, d, expected in ((True,True,[]),(False,True,["inductor_return"]),
                 (True,False,["rectifier_direction"]),(False,False,["inductor_return","rectifier_direction"])):
            with self.subTest(i=i,d=d):
                result, = power.inspect(*case(i,d))
                self.assertEqual([issue["id"] for issue in result["issues"]], expected)
                self.assertEqual(len(result["moves"]), (0 if i else 1)+(0 if d else 2))

    def test_unverified_symbol_or_other_sheet_is_not_a_pass(self):
        xml, material, owners = case()
        part = xml.find("./components/comp[@ref='D22']/fields/field[@name='MPN']")
        part.text = "SS36-other"
        row, = power.inspect(xml,material,owners)
        self.assertEqual(row["issues"][0]["id"], "unverified_rectifier")
        part.text = "SS36(SMA)"
        owners["D22"] = "unrelated sheet"
        row, = power.inspect(xml,material,owners)
        self.assertEqual(row["issues"][0]["id"], "unverified_rectifier")
        self.assertEqual(row["moves"], [])
