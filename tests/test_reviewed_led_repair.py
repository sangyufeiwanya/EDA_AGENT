"""Curated physical LED pinout repair is a guarded semantic-only transformation."""
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from eda_agent import indicator_polarity, reviewed_led_repair, sexp
from eda_agent.materials import ImportedPart
from eda_agent.spec import DesignError


class ReviewedLedRevisionTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(TemporaryDirectory()))
        self.sym = self.dir / "led.kicad_sym"
        self.foot = self.dir / "led.kicad_mod"
        self.symbol = sexp.parse('''(symbol "demo" (property "Reference" "D")
              (symbol "demo_0_1"
                (pin passive line (at -2.54 0 0) (length 2.54) (name "K") (number "1"))
                (pin passive line (at 2.54 0 180) (length 2.54) (name "A") (number "2"))))''')
        self.sym.write_text(sexp.dumps(self.symbol), encoding="utf-8")
        self.foot.write_text("exact fixture marker and pads", encoding="utf-8")
        self.part = ImportedPart("C100", "Fixture-0603Y", "lib:demo", "lib:foot", self.symbol, self.sym, self.foot,
                                 Counter({("pad", "1"): 1, ("pad", "2"): 1}))
        self.proof = dict(lcsc_part="C100", mpn="Fixture-0603Y", roles={"A": "1", "K": "2"},
                          page=1, sha256="f"*64)
        self.row = dict(self.proof, symbol_number_repair={
            "old_roles":{"A": "2", "K": "1"}, "symbol_sha256":[sha256(self.sym.read_bytes()).hexdigest()],
            "footprint_sha256":sha256(self.foot.read_bytes()).hexdigest()})

    def test_bound_roles_are_renumbered_at_same_symbol_anchors_and_input_is_untouched(self):
        body = self.sym.read_bytes()
        fixed = reviewed_led_repair.corrected(self.part, self.row, self.proof)
        self.assertEqual(indicator_polarity.text_for(fixed,self.proof), "PAD A=1 K=2")
        self.assertEqual(indicator_polarity._pins(self.part), {"1":"K", "2":"A"})
        self.assertEqual(self.sym.read_bytes(),body)
        self.assertIs(fixed.footprint_geometry,self.part.footprint_geometry)
        self.assertIs(reviewed_led_repair.corrected(fixed,self.row,self.proof),fixed)
        left = sexp.children(sexp.child(self.part.symbol,"symbol"),"pin")[0]
        new_left = sexp.children(sexp.child(fixed.symbol,"symbol"),"pin")[0]
        self.assertEqual(sexp.child(new_left,"at"),sexp.child(left,"at"))

    def test_unknown_source_mpn_and_pad_orientation_rejected_without_writes(self):
        with self.assertRaises(DesignError):
            reviewed_led_repair.corrected(replace(self.part,mpn="Other"),self.row,self.proof)
        with self.assertRaises(DesignError):
            reviewed_led_repair.corrected(self.part,self.row,dict(self.proof,sha256="e"*64))
        self.foot.write_text("changed marker",encoding="utf-8")
        with self.assertRaisesRegex(DesignError,"封装"):
            reviewed_led_repair.corrected(self.part,self.row,self.proof)

    def test_unknown_symbol_and_swapped_nominal_proof_are_rejected(self):
        self.sym.write_text("(changed CAD)",encoding="utf-8")
        with self.assertRaisesRegex(DesignError,"旧符号"):
            reviewed_led_repair.corrected(self.part,self.row,self.proof)
        with self.assertRaises(DesignError):
            reviewed_led_repair.corrected(self.part,self.row,dict(self.proof,roles={"A":"2","K":"1"}))

    def test_resume_only_matches_current_saved_part_and_never_spends_slot_on_other_led(self):
        original = {"codes": ["C100"], "drawing_digest": "frozen",
                    "pending_materials": [{"already_accepted": ["C100"], "mpn": "Fixture-0603Y"}]}
        checkpoint={"status":"failed","failed_stage":"resolve_block_materials","block_queue":["power"],
                    "schematic_design":{"materials":{"C100":{"mpn":"Fixture-0603Y"}}},
                    "block_records":{"power":original,"different":{"codes":["C100"]}}}
        good={"block":"power","part":"C100"}
        with patch.object(reviewed_led_repair.reviewed_documents,"lookup",return_value=self.row):
            for bad in (dict(good,block="different"),dict(good,part="C101"),dict(good,notes="trust me")):
                with self.assertRaises(DesignError):
                    reviewed_led_repair.bind_revision(checkpoint,proposal=bad)
            self.assertNotIn("pending_reviewed_symbol_revision",original)
            reviewed_led_repair.bind_revision(checkpoint,proposal=good)
        self.assertEqual(original["pending_reviewed_symbol_revision"], {"part":"C100"})
