from pathlib import Path
import unittest
from unittest.mock import patch

from eda_agent import sexp
from eda_agent.schematic_visual_correction import _warning_contract, overlay_geometry


def schematic(x, end):
    return f'''(kicad_sch (version 20250114) (generator "test") (uuid "12111111-1111-4111-8111-111111111111")
      (paper "A4") (lib_symbols (symbol "X" (property "Description" "must retain")))
      (wire (pts (xy {x} 30) (xy {end} 30)) (uuid "12222222-1111-4111-8111-111111111111"))
      (global_label "GND" (at {end} 30 180) (uuid "12333333-1111-4111-8111-111111111111"))
      (symbol (lib_id "X") (at {x} 35 0) (uuid "12444444-1111-4111-8111-111111111111")
        (property "MPN" "exact suffix" (at {x} 35 0))))'''


def diagnostic(a,b, kind="pin_to_pin", severity="warning"):
    return ("sheet",{"type":kind,"severity":severity,"description":"example",
                     "items":[{"description":f"Symbol {a} Pin 1 [Name]"},
                              {"description":f"Symbol {b} Pin 1 [Name]"}]})


class GeometryContract(unittest.TestCase):
    def test_overlay_does_not_copy_material_metadata(self):
        old = schematic(30,40)
        incoming = schematic(60,70).replace("A4","A2").replace("exact suffix","wrong")
        result = sexp.parse(overlay_geometry(old,incoming).source)
        self.assertEqual(sexp.child(result,"paper")[1],"A2")
        symbol = sexp.child(result,"symbol")
        self.assertEqual(sexp.child(symbol,"at")[1:3],[60,35])
        self.assertEqual(sexp.child(symbol,"property")[2],"exact suffix")
        self.assertIn("must retain",sexp.dumps(sexp.child(result,"lib_symbols")))

    def test_pin_pair_changes_are_equivalent_only_on_the_same_existing_net(self):
        roles={("A","1"):("VDD","input","A"),("B","1"):("VDD","passive","B"),
               ("C","1"):("VDD","passive","C"),("D","1"):("GND","passive","D")}
        def signature(f):
            with patch("eda_agent.schematic_visual_correction.erc_reconcile._issues",return_value=[f]):
                return _warning_contract(None,Path("ignored"),roles)[0]
        baseline=signature(diagnostic("A","B"))
        self.assertEqual(baseline,signature(diagnostic("A","C")))
        for rejected in (diagnostic("A","D"),diagnostic("A","C",severity="error"),
                         diagnostic("A","C",kind="unconnected_pin"),("other",diagnostic("A","C")[1])):
            self.assertNotEqual(baseline,signature(rejected))
