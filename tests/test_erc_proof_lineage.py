import unittest
from eda_agent.erc_reconcile import _carry_proof


class ApprovedMetadataLineageTest(unittest.TestCase):
    def test_later_proof_keeps_earlier_markers_and_can_refresh_one(self):
        first={"action":"filtered_supply","ref":"U1","file":"power.kicad_sch",
               "pins":["2"],"network":"INPUT_AFTER_PROTECTION","evidence":"first"}
        later={"action":"filtered_supply","ref":"U2","file":"power.kicad_sch",
               "pins":["3"],"network":"VIN_RC","evidence":"second"}
        self.assertEqual(_carry_proof([first],[later]),[first,later])
        refresh={**first,"evidence":"same endpoint: proof refreshed"}
        self.assertEqual(_carry_proof([first,later],[refresh]),[refresh,later])
