import unittest
from types import SimpleNamespace
from xml.etree import ElementTree as ET

from eda_agent import reference_power_application as app
from eda_agent.schematic_drawing import CompactDrawing
from eda_agent.spec import DesignError


class ReferenceApplicationTest(unittest.TestCase):
    def setUp(self):
        self.parts={code:SimpleNamespace(code=code,mpn=mpn) for code,mpn,_ in app.PARTS.values()}
        self.proposal={"ref":"U2","input_ref":"C9","output_ref":"C11","feedforward_ref":"C98",
                       "report_sha256":"a"*64}
        self.refs={"U1":"U2","C1":"C9","C2":"C11","C3":"C98"}
        self.role={"IN":"power","OUT":"neg","PS_GND":"g","VIN":"/Power/filtered","FB":"/Power/feedback"}
        def placement(ref,code,value):
            return {"ref":ref,"part":code,"value":value,"x":40,"y":40,"rotation":0}
        self.drawing=CompactDrawing.model_validate({"placements":[placement("U1","C54792","inverter"),
            placement("C1","C19666","4.7uF"),placement("C2","C15850","10uF"),placement("C3","C1634","10pF")],
            "nets":[{"name":"power","shared":True,"pins":[["U1","5"],["C1","1"],["C3","1"]]},
                    {"name":"neg","shared":True,"pins":[["U1","8"],["C2","1"]]},
                    {"name":"g","shared":True,"pins":[["U1","7"],["C1","2"],["C2","2"]]},
                    {"name":"filtered","shared":False,"pins":[["U1","3"],["C3","2"]]},
                    {"name":"feedback","shared":False,"pins":[["U1","9"]]}], "no_connects":[]})

    def candidate(self):
        return app._candidate(self.drawing,self.refs,{"C9","C11","C98","R99","U2"},self.proposal,
                              self.role,"/Power/",self.parts,((65,80),(80,100)))

    def test_feedback_is_distinct_from_logic_input_and_other_pins_preserved(self):
        edited, refs, expected, fresh=self.candidate()
        self.assertEqual(len(edited.placements),len(self.drawing.placements)+2)
        self.assertEqual(expected["C98","1"],"/Power/feedback")
        self.assertEqual(expected["C98","2"],"/Power/FWD_U2")
        self.assertEqual(expected["R100","2"],"neg")
        self.assertEqual(fresh,{"R100":"C25803","C99":"C15850"})
        self.assertEqual(next(n for n in edited.nets if n.name=="filtered").pins,[("U1","3")])
        old=self.drawing.nets[0]
        self.assertIn(("C3","1"),old.pins)
        old.pins.remove(("C3","1"))
        with self.assertRaises(DesignError):
            self.candidate()

    def test_binding_rejects_unverified_and_collapsed_roles(self):
        with self.assertRaises(DesignError):
            app.normalize({**self.proposal,"output_ref":"C9"})
        with self.assertRaises(DesignError):
            app.bind_revision({"status":"needs_human_review","failed_stage":"review_schematic"},
                              proposal=self.proposal)
        valid={"status":"needs_human_review","failed_stage":"review_schematic",
               "artifacts":{"reference_power_revision":"reports/example.json"}}
        app.bind_revision(valid,proposal=self.proposal)
        self.assertEqual(valid["pending_power_application_revision"],self.proposal)
