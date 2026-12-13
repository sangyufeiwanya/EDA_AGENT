from pathlib import Path
from types import SimpleNamespace

import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from eda_agent import indicator_polarity, sexp
from eda_agent.materials import ImportedPart, footprint_signature
from eda_agent.schematic import blank_schematic
from eda_agent.schematic_drawing import CompactDrawing, render_drawing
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


    def test_visible_pad_note_uses_real_footprint_pin_mapping(self):
        library = SimpleNamespace(parts={"C3": part("C3", "LED", ["K", "A"]),
                                         "C4": part("C4", "R", ["1", "2"])})
        base = drawing(led="C3").model_copy(update={"verified_pin_notes": {"D1": "fake claim"}})
        witness = {"lcsc_part": "C3", "mpn": "SYNTHETIC", "roles": {"A": "2", "K": "1"}}
        self.assertEqual(indicator_polarity.annotate(base, library, {}, required=False).verified_pin_notes, {})
        for bad in ({}, {"C3": {**witness, "roles": {"A": "1", "K": "2"}}},
                    {"C3": {**witness, "mpn": "OTHER"}}, {"C3": {**witness, "lcsc_part": "C44"}}):
            with self.assertRaises(DesignError):
                indicator_polarity.annotate(base, library, bad, required=True)
        d = indicator_polarity.annotate(base, library, {"C3": witness}, required=True)
        # Supply and ground become shared ports to keep the fixture compact.
        d = d.model_copy(update={"nets": [n.model_copy(update={"shared": len(n.pins) == 1}) for n in d.nets]})
        sheet = render_drawing(blank_schematic("fixture"), "fixture", d, library)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "fixture.kicad_sch"
        xml = ET.fromstring('<export><components><comp ref="D1"><fields>'
            '<field name="LCSC Part">C3</field><field name="MPN">SYNTHETIC</field></fields></comp>'
            '</components></export>')
        owners = {"D1": path.name}
        path.write_text(sheet.source, encoding="utf-8")
        indicator_polarity.check_visible(root, owners, xml, library, {"C3": witness})
        raw = sexp.parse(sheet.source)
        placed = next(s for s in sexp.children(raw, "symbol")
                      if any(p[1:3] == ["Reference", "D1"] for p in sexp.children(s, "property")))
        prop = next(p for p in sexp.children(placed, "property") if p[1] == "Physical pads")
        prop[2] = "PAD A=1 K=2"
        path.write_text(sexp.dumps(raw), encoding="utf-8")
        with self.assertRaises(DesignError):
            indicator_polarity.check_visible(root, owners, xml, library, {"C3": witness})
        prop[2] = "PAD A=2 K=1"
        sexp.child(prop, "effects").append(sexp.node("hide", sexp.Symbol("yes")))
        path.write_text(sexp.dumps(raw), encoding="utf-8")
        with self.assertRaises(DesignError):
            indicator_polarity.check_visible(root, owners, xml, library, {"C3": witness})

    def test_numbered_source_bound_to_exact_order_code(self):
        from eda_agent.schematic_ai import PartCandidate
        candidate = PartCandidate(refs=["D1"], mpn="ORDER-RED", lcsc_part="C77",
          datasheet_url="https://example.org/spec.pdf", ratings="red", pin_mapping="fixture", package_and_pads="fixture")
        linked = "https://datasheet.lcsc.com/datasheet/pdf/" + "cd"*16 + ".pdf?productCode=C77"
        for text, accepted in (
            ("ORDER-RED\nTerminal 1: Cathode   Terminal 2: Anode", True),
            ("ORDER-RED\n1.Cathode\n2.Anode", True),
            ("ORDER-RED\nTerminal 1: Cathode   Terminal 2: Anode\nPad 1: Anode", False),
            ("ORDER-RED-TR\nTerminal 1: Cathode   Terminal 2: Anode", False),
            ("ORDER-RED\nThe cathode side has a black mark.", False),
        ):
            with self.subTest(text=text), patch.object(indicator_polarity.load_envelope,"_download",return_value=b"%PDF-dummy"), \
                    patch.object(indicator_polarity.load_envelope,"_pages",return_value=[
                        SimpleNamespace(extract_text=lambda **kwargs: text)]):
                if accepted:
                    witness=indicator_polarity.manufacturer_witness(candidate,lambda _:linked)
                    self.assertEqual(witness["roles"],{"A":"2","K":"1"})
                    self.assertEqual(witness["page"],1)
                else:
                    with self.assertRaises(DesignError):
                        indicator_polarity.manufacturer_witness(candidate,lambda _:linked)


    def test_reviewed_figures_are_part_revision_and_cad_bound(self):
        from hashlib import sha256
        from eda_agent import reviewed_documents
        from eda_agent.schematic_ai import PartCandidate
        entries = reviewed_documents.leads("indicator_pad_polarity")
        self.assertGreaterEqual(len(entries), 2)
        for code, names, expected in (("C2286", ["A","K"], "PAD A=1 K=2"),
                                      ("C5875718", ["K","A"], "PAD A=2 K=1")):
            with self.subTest(code=code):
                candidate = PartCandidate(refs=["D1"], mpn=entries[code]["mpn"], lcsc_part=code,
                    datasheet_url="https://example.org/untrusted.pdf", ratings="red", pin_mapping="not admitted",
                    package_and_pads="fixture")
                record = reviewed_documents.lookup(candidate, "indicator_pad_polarity")
                self.assertIsNone(reviewed_documents.lookup(candidate.model_copy(update={"mpn": "OTHER"}),
                                                            "indicator_pad_polarity"))
                with patch.object(reviewed_documents.load_envelope, "_download", return_value=b"%PDF-altered"):
                    with self.assertRaisesRegex(DesignError, "版本发生变化"):
                        indicator_polarity.manufacturer_witness(candidate, lambda _: self.fail("wrong source"))
                digest_fixture = {**record, "sha256": sha256(b"%PDF-reviewed").hexdigest()}
                with patch.object(reviewed_documents, "lookup", return_value=digest_fixture), \
                     patch.object(reviewed_documents.load_envelope, "_download", return_value=b"%PDF-reviewed") as fetch:
                    proof = indicator_polarity.manufacturer_witness(candidate, lambda _: self.fail("wrong source"))
                fetch.assert_called_once_with(record["pdf"])
                self.assertEqual(proof["method"], "reviewed_figure")
                fixture = part(code, "LED", names)
                fixture = fixture.__class__(**{**fixture.__dict__, "mpn": candidate.mpn})
                self.assertEqual(indicator_polarity.text_for(fixture, proof), expected)
                with self.assertRaises(DesignError):
                    indicator_polarity.text_for(part(code, "LED", names[::-1]), proof)


    def test_catalog_symbol_can_be_default_u_but_signal_diode_is_not_led(self):
        from dataclasses import replace
        generic = part("C87", "U", ["K", "A"])
        witness = {"lcsc_part":"C87", "mpn":"SYNTHETIC", "roles":{"A":"2","K":"1"}}
        self.assertFalse(indicator_polarity.is_led(generic))
        self.assertFalse(indicator_polarity.is_led(generic, {"lcsc_part":"C87","mpn":"SYNTHETIC","ratings":"signal Schottky diode"}))
        self.assertFalse(indicator_polarity.is_led(generic, {"lcsc_part":"C88","mpn":"SYNTHETIC","ratings":"red LED"}))
        self.assertTrue(indicator_polarity.is_led(generic, {"lcsc_part":"C87","mpn":"SYNTHETIC","ratings":"red LED"}))
        reviewed=replace(part("C5875718","U",["K","A"]),mpn="KP-1608SURCK")
        self.assertTrue(indicator_polarity.is_led(reviewed))
        library=SimpleNamespace(parts={"C87":generic,"C4":part("C4","R",["1","2"])})
        d=indicator_polarity.annotate(drawing(led="C87"),library,{"C87":witness},required=True)
        self.assertEqual(d.verified_pin_notes,{"D1":"PAD A=2 K=1"})


    def test_chinese_adjacent_led_roles_and_numeric_named_rails(self):
        self.assertTrue(indicator_polarity.requested("红色LED接到供电，在原理图上写明物理焊盘极性。"))
        self.assertTrue(indicator_polarity.owns_indicator(SimpleNamespace(title="电源",scope="本页放置红色LED：阳极经电阻接电源")))
        self.assertFalse(indicator_polarity.owns_indicator(SimpleNamespace(title="控制器",scope="TLED0 GPIO only")))

    def test_explicit_owner_roles_do_not_copy_peer_components_or_waive_actual_proof(self):
        from eda_agent.schematic_blocks import BlockPlan, plan_findings
        task = "放置红色LED并在原理图标注焊盘极性"
        def page(key, text, role=None):
            return dict(id=key, title=key, scope=text, indicator_role=role, shared=["GND"], copies=1,
                        first_channel=1, channels_per_copy=1)
        def plan(owner="local", peer="none"):
            return BlockPlan.model_validate(dict(interface="GND", decisions=[], blocks=[
                page("supply", "places red LED", owner), page("consumer", "LED physically on peer", peer)]))
        good = plan()
        self.assertTrue(indicator_polarity.owns_indicator(good.blocks[0]))
        self.assertFalse(indicator_polarity.owns_indicator(good.blocks[1]))
        self.assertFalse(plan_findings(task, good))
        self.assertIn("indicator_role=local", plan_findings(task, plan("none", "none"))[0])
        self.assertIn("indicator_role=none", plan_findings(task, plan("local", None))[0])
        legacy_owner = plan(None, "none")
        self.assertFalse(plan_findings(task, legacy_owner, saved_blocks=(legacy_owner.blocks[0],)))
        lib=SimpleNamespace(parts={"C2":part("C2","LED",["C","A"]),"C4":part("C4","R",["1","2"])})
        witnessed={"lcsc_part":"C2","mpn":"SYNTHETIC","roles":{"A":"2","K":"1"}}
        self.assertEqual(indicator_polarity.text_for(lib.parts["C2"],witnessed),"PAD A=2 K=1")
        for rail in ("VDD_3V3", "VCC_3.3V", "V3V3"):
            with self.assertRaises(DesignError):
                indicator_polarity.validate(drawing(swapped=True,positive=rail),lib)
            indicator_polarity.validate(drawing(positive=rail),lib)
        indicator_polarity.validate(drawing(swapped=True,positive="VDD"),lib)
