"""Exercise gain changes by connectivity instead of replacing same-code devices."""

from tempfile import TemporaryDirectory
from types import SimpleNamespace
from pathlib import Path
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


    def test_warning_witness_is_both_ends_of_each_cap_on_its_own_copy(self):
        def page(devices):
            return SimpleNamespace(source="(kicad_sch "+
                " ".join('(symbol (property "Reference" "' + ref + '") ' +
                         " ".join('(pin "' + pin + '" (uuid "' + ref + '-' + pin + '"))' for pin in pins) + ')'
                         for ref, pins in devices.items()) + ")")

        files = {Path("s"): page({"U2": ["4", "6"]}),
                 Path("a"): page({"U10": ["35", "42"], "C9": ["1", "2"]}),
                 Path("b"): page({"U20": ["35", "42"], "C10": ["1", "2"]})}
        candidate = {"snapshot": SimpleNamespace(files=files),
                     "block_records": {"source": {"sheets": ["s"]}, "adc": {"sheets": ["a", "b"]}}}
        item = SimpleNamespace(block="source", analog_companions=SimpleNamespace(adc="adc"))
        proof = {"adc_ref_driver": [("U2","6")], "adc_ref_consumers": [("U10","42"),("U20","42")],
                 "adc_ref_caps": [("C9", "1"),("C10", "1")]}
        actual, pairs = c.warning_witnesses(candidate, item, proof)
        self.assertEqual(actual, {"U2-4","U2-6"})
        self.assertEqual(pairs, {frozenset(pair) for pair in [
            ("U10-35","C9-2"), ("U10-42","C9-1"), ("U20-35","C10-2"), ("U20-42","C10-1")]})
        self.assertNotIn(frozenset(("U10-42","C10-1")), pairs)


    def test_prior_catalog_sentence_is_not_current_pga_or_cap_usage(self):
        with TemporaryDirectory() as root:
            f = Path(root)/"candidate.xml"
            def fixture(y3):
                f.write_text("""<export><components>
                   <comp ref="U5"><libsource lib="lcsc" part="mux"/><fields><field name="LCSC Part">C3656802</field></fields></comp>
                   <comp ref="C9"><libsource lib="lcsc" part="cap"/><fields><field name="LCSC Part">C116808</field></fields></comp>
                   </components><libparts>
                   <libpart lib="lcsc" part="mux"><pins><pin num="6"/><pin num="8"/><pin num="9"/>
                   <pin num="12"/><pin num="13"/><pin num="16"/></pins></libpart>
                   <libpart lib="lcsc" part="cap"><pins><pin num="1"/><pin num="2"/></pins></libpart>
                   </libparts><nets><net name="GND"><node ref="U5" pin="6"/><node ref="U5" pin="8"/>
                   <node ref="U5" pin="9"/><node ref="C9" pin="2"/></net>
                   <net name="REF25"><node ref="C9" pin="1"/></net>
                   <net name="TAP1"><node ref="U5" pin="13"/>""" + ("""<node ref="U5" pin="12"/>""" if y3 else "") +
                   """</net></nets></export>""", encoding="utf-8")
            state = {
                "block_records": {"s": {"references": {}},
                                  "a": {"references": {"adc-1": {"C4": "C9"}}},
                                  "f": {"references": {"pga-1": {"U5": "U5"}}}},
                "materials": SimpleNamespace(parts={n: SimpleNamespace(matches_mpn=lambda mpn: bool(mpn))
                                                   for n in ("C116808", c.MUX)}),
                "schematic_design": {"materials": {"C116808": {"pin_mapping": "Pad 1 to VIN_24V"}}},
            }
            role = SimpleNamespace(block="s", analog_companions=SimpleNamespace(adc="a", frontend="f"))
            fixture(True)
            values = c.review_materials(state, role, f)
            self.assertEqual(values["a"]["adc-1"]["C9"]["actual_pin_nets"], {"1": "REF25", "2": "GND"})
            self.assertIn("physically the same", values["f"]["pga-1"]["U5"]["selector_11"])
            part = values["f"]["pga-1"]["U5"]
            self.assertEqual(part["physical_pin_count"], 6)
            self.assertEqual([part["actual_pin_nets"][k] for k in ("6", "8", "9")], ["GND"]*3)
            self.assertEqual(part["nonconnected_pin_states"], {"16": "not_exported"})
            self.assertIn("VIN_24V", state["schematic_design"]["materials"]["C116808"]["pin_mapping"])
            fixture(False)
            with self.assertRaises(DesignError):
                c.review_materials(state, role, f)


    def test_separate_reference_banks_and_compact_evidence_lose_no_pin(self):
        codes = {"U1": c.REFERENCE, "U2": c.ADC, "U3": c.ADC,
                 "C1": "C162515", "C2": c.TEN, "C3": c.TEN,
                 "C4": "C14663", "C5": "C14663", "C6": c.TEN, "C7": c.TEN,
                 "C8": c.TEN, "C9": c.TEN}
        nets = {
            "REF25": {("U1","6"),("U2","42"),("U3","42"), *((f"C{i}","1") for i in range(1,6))},
            "LOCAL1": {("U2","44"),("U2","45"),("C6","1"),("C7","1")},
            "LOCAL2": {("U3","44"),("U3","45"),("C8","1"),("C9","1")},
            "GND": {(f"C{i}","2") for i in range(1,10)},
        }
        pins = {p: k for k, v in nets.items() for p in v}
        bank = c.reference_bank_totals(nets,pins,codes,[("U2","42"),("U3","42")])
        self.assertEqual(bank["REF5025_output_only"]["nominal_uf"],24.9)
        self.assertEqual([r["nominal_uf"] for r in bank["independent_ADC_REFCAP_not_connected_to_REF25"].values()],[20.0,20.0])
        pins["U3","44"]="LOCAL1"
        with self.assertRaises(DesignError):
            c.reference_bank_totals(nets,pins,codes,[("U2","42"),("U3","42")])
        row = dict(lcsc_part=c.ADC,mpn="device",manufacturer_spec="spec",datasheet_url="source",
                   actual_pin_nets={"34":"GND","42":"REF25"},nonconnected_pin_states={"15":"no_connect"})
        comp = c.compact_review_materials({"adc":{"one":{"U2":row},"two":{"U3":row}}})
        self.assertEqual(len(comp["part_catalogue"]),1)
        self.assertEqual(comp["devices_by_block_and_sheet"]["adc"]["two"]["U3"],
                         [c.ADC,row["actual_pin_nets"],row["nonconnected_pin_states"],""])
