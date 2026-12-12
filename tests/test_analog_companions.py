"""Exercise gain changes by connectivity instead of replacing same-code devices."""

from types import SimpleNamespace
import unittest
from eda_agent import analog_companions as c
from eda_agent.schematic_drawing import CompactDrawing
from eda_agent.spec import DesignError


def drawing(parts, nets, shared=(), flags=()):
    return CompactDrawing(
        placements=[dict(ref=ref, part=part, value=ref, x=30+i*20, y=75, rotation=0, unit=1)
                    for i, (ref, part) in enumerate(parts.items())],
        nets=[dict(name=name,pins=[x.split(".") for x in pins.split()],shared=name in shared)
              for name,pins in nets.items()], no_connects=[], power_flags=list(flags))


class AnalogueCompanionTests(unittest.TestCase):
    def test_tia_not_other_same_code_resistor(self):
        original = drawing({"U3": c.TIA, "U5": c.MUX, "R8": c.OLD_GAIN, "R9": c.OLD_GAIN},
            {"SIG1": "U3.2 R8.1", "TIA_O": "U3.1 R8.2", "TAP": "R9.1 U5.13", "ADC_IN": "R9.2 U3.7",
             "-VA5": "U3.4 U5.7", "+VA5": "U3.8 U5.16"}, shared=("SIG1","-VA5","+VA5"))
        result, changed = c.frontend_margin(original)
        self.assertEqual(changed, ["R8"])
        self.assertEqual({p.ref for p in result.placements if p.part == c.OLD_GAIN}, {"R9"})
        self.assertEqual(original.nets,result.nets)
        original.nets[1].pins.pop()
        with self.assertRaises(DesignError):
            c.frontend_margin(original)

    def test_reference_input_not_local_reconstruction_cap(self):
        original = drawing({"U4": c.ADC,"C1": c.ONE,"C2": c.TEN,"C3": c.ONE},
            {"REF25":"U4.42 C1.1","REFCAP":"U4.44 U4.45 C2.1", "OTHER":"U4.36 C3.1",
             "GND":"U4.34 U4.43 U4.46 C1.2 C2.2 C3.2"}, shared=("REF25",))
        result, cap = c.adc_reference(original)
        self.assertEqual(cap, "C1")
        self.assertEqual(next(p.part for p in result.placements if p.ref=="C3"), c.ONE)
        original.nets[1].shared = True
        with self.assertRaises(DesignError):
            c.adc_reference(original)


    def test_interface_revalidated_from_current_template_not_historical_attempt(self):
        b = SimpleNamespace(shared=["ADC{copy}_CS"])
        d = drawing({"U1": c.ADC}, {"ADC{copy}_CS": "U1.23"}, shared=("ADC{copy}_CS",))
        c.confirm_saved_interface(b, d)
        d.nets[0].name = "ADC1_CS"
        with self.assertRaises(DesignError):
            c.confirm_saved_interface(b, d)
