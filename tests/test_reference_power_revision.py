import unittest
from eda_agent import reference_power_revision as repair
from eda_agent.schematic_drawing import CompactDrawing
from eda_agent.spec import DesignError


class PowerTopologyRevisionTests(unittest.TestCase):
    def setUp(self):
        self.drawing = CompactDrawing.model_validate({"placements":[
            {"ref":"U1","part":"C54792","value":"TPS63700","x":40,"y":40,"rotation":0},
            {"ref":"D1","part":"C7428237","value":"SS36","x":80,"y":40,"rotation":0},
            {"ref":"L1","part":"C1","value":"4.7uH","x":80,"y":80,"rotation":0}],
            "nets":[{"name":"SW","pins":[["U1","6"],["D1","2"],["L1","2"]]},
                {"name":"in","shared":True,"pins":[["U1","5"],["L1","1"]]},
                {"name":"neg","shared":True,"pins":[["U1","8"],["D1","1"]]},
                {"name":"g","shared":True,"pins":[["U1","7"]]}],"no_connects":[]})
        self.refs={"U1":"U2","D1":"D26","L1":"L2"}
        self.moves=[{"endpoint":["L2","1"],"from":"in","to":"g"},
                    {"endpoint":["D26","1"],"from":"neg","to":"/Power/SW"},
                    {"endpoint":["D26","2"],"from":"/Power/SW","to":"neg"}]

    def test_moves_two_passives_only_not_switch_or_other_page(self):
        before=self.drawing.model_dump_json()
        fixed=repair.apply(self.drawing,self.refs,self.moves,"Power")
        self.assertEqual(fixed.placements,self.drawing.placements)
        self.assertIn(("D1","1"),fixed.nets[0].pins)
        self.assertIn(("L1","1"),fixed.nets[3].pins)
        self.assertEqual(before,self.drawing.model_dump_json())
        for trial, owner in (([*self.moves, self.moves[0]],"Power"),
                             (self.moves,"Other"),
                             ([{**self.moves[0],"endpoint":["L9","1"]}],"Power")):
            with self.subTest(trial=trial,owner=owner), self.assertRaises(DesignError):
                repair.apply(self.drawing,self.refs,trial,owner)

    def test_explicit_binding_rejects_unrelated_or_extra_instruction(self):
        good={"ref":"U2","report_sha256":"f"*64}
        with self.assertRaises(DesignError):
            repair.bind_revision({"status":"failed"},proposal=good)
        with self.assertRaises(DesignError):
            repair.normalize({**good,"move":"anything"})
