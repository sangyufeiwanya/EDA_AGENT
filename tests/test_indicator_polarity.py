from pathlib import Path
from types import SimpleNamespace

import unittest
from xml.etree import ElementTree as ET

from eda_agent import indicator_polarity, sexp
from eda_agent.materials import ImportedPart, footprint_signature
from eda_agent.schematic_drawing import CompactDrawing
from eda_agent.spec import DesignError


def part(code, kind, names):
    pins = "".join(f'(pin passive line (at -5 {i} 0) (length 2) '
                   f'(name "{name}") (number "{i}"))' for i, name in enumerate(names, 1))
    sym = sexp.parse(f'(symbol "test" (property "Reference" "{kind}") (symbol "test_1_1" {pins}))')
    fp = sexp.parse('(footprint "test" (pad "1" smd rect (at 0 0)) (pad "2" smd rect (at 1 0)))')
    return ImportedPart(code, "SYNTHETIC", "local:test", "local:test", sym, Path(), Path(), footprint_signature(fp))


def drawing(*, led="C2", swapped=False, positive="+3V3", extra=False, shared=False):
    a, k = ("2", "1") if swapped else ("1", "2")
    return CompactDrawing.model_validate({
        "placements": [dict(ref=ref, part=code, x=x, y=70, rotation=0, value=value)
                       for ref,code,x,value in [("D1",led,75,"LED"),("R1","C4",50,"1k")] ],
        "nets": [dict(name=positive,pins=[["R1","1"]]),
                 dict(name="LED_BRANCH",pins=[["R1","2"],["D1",k]] + ([["J1","3"]] if extra else []),shared=shared),
                 dict(name="GND",pins=[["D1",a]])],
        "no_connects": []})


class IndicatorPolarityTests(unittest.TestCase):
    def test_r1_orientation_is_blocked_before_writing(self):
        l = SimpleNamespace(parts={"C2":part("C2","LED",["A","K"]), "C4":part("C4","R",["1","2"])})
        d = drawing()
        original = d.model_dump()
        with self.assertRaisesRegex(DesignError, r"D1 C2 SYNTHETIC.*1 \(A\).*GND.*2 \(K\).*LED_BRANCH"):
            indicator_polarity.validate(d,l)
        assert d.model_dump() == original
        indicator_polarity.validate(drawing(swapped=True),l)


    def test_another_part_with_opposite_numbering_uses_exact_roles(self):
        l = SimpleNamespace(parts={"C3":part("C3","LED",["CATHODE","ANODE"]), "C4":part("C4","R",["1","2"])})
        indicator_polarity.validate(drawing(led="C3"),l)
        assert len(list(indicator_polarity.reversed_indicators(drawing(led="C3",swapped=True),l))) == 1


    def test_unknown_conditions_do_not_authorize_a_wiring_claim(self):
        l = SimpleNamespace(parts={"C2":part("C2","LED",["A","K"]), "C4":part("C4","R",["1","2"])})
        for args in (dict(positive="GPIO"),dict(positive="-12V"),dict(extra=True),dict(shared=True)):
            indicator_polarity.validate(drawing(**args),l)
        l.parts["C2"] = part("C2","D",["A","K"])
        indicator_polarity.validate(drawing(),l)


    def test_native_pad_networks_gate_after_saved_edits(self):
        library = SimpleNamespace(parts={"C2": part("C2", "LED", ["A", "K"]),
                                         "C4": part("C4", "R", ["1", "2"])})
        xml = ET.fromstring('''<export><components>
          <comp ref="D8"><fields><field name="LCSC Part">C2</field><field name="MPN">SYNTHETIC</field></fields></comp>
          <comp ref="R2"><fields><field name="LCSC Part">C4</field><field name="MPN">SYNTHETIC</field></fields></comp>
          </components><nets>
          <net name="+3V3"><node ref="R2" pin="1"/></net>
          <net name="/Power/LED"><node ref="R2" pin="2"/><node ref="D8" pin="2"/></net>
          <net name="GND"><node ref="D8" pin="1"/></net>
          </nets></export>''')
        issues = indicator_polarity.exported_issues(xml, library)
        self.assertEqual([ref for ref, _ in issues], ["D8"])
        for node in xml.findall(".//node[@ref='D8']"):
            node.set("pin", "1" if node.get("pin") == "2" else "2")
        self.assertEqual(indicator_polarity.exported_issues(xml, library), [])
