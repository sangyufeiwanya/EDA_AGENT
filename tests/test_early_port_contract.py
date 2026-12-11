import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pydantic import ValidationError

from eda_agent import workflow
from eda_agent.ads8588s import ADC_CODE, DIN, repair_serial_plan
from eda_agent.schematic_blocks import Block, BlockPlan, BlockReply, MaterialReply, block_port_contract


def block(key, shared, copies=1, scope=None):
    return Block(id=key, title=key, scope=scope or key, shared=shared,
                 copies=copies, first_channel=1, channels_per_copy=1)


class EarlyPortContractTests(unittest.TestCase):
    def test_first_source_and_drawing_calls_receive_copy_mapping_and_actual_declared_peers(self):
        adc = block("analog", ["GND", "GAIN{copy}", "IN{ch1}"], 2)
        plan = BlockPlan(blocks=[adc, block("driver", ["GND", "GAIN1", "GAIN2"]),
                                 block("input", ["IN1", "IN2"])], interface="fixture", decisions=[])
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            (dest / "reports").mkdir()
            state = dict(inputs=workflow.RunInputs("demo", dest, task="draw"), block_plan=plan.model_dump(),
                         block_records={"analog": {"codes": []}}, block_queue=["analog"],
                         materials=SimpleNamespace(parts={}), schematic_design={"materials": {}},
                         schematic_project=object(), agent_backends={"schematic_design": object()},
                         max_schematic_rounds=3)
            with patch.object(workflow, "source_block",
                              return_value=MaterialReply(reuse=[], materials=[], missing=["fixture"])) as source:
                workflow.resolve_block_materials(state)
            with patch.object(workflow, "draw_block",
                              return_value=BlockReply(drawing=None, missing_materials=["fixture"], summary="need part")) as draw:
                workflow.draw_function_block(state)
        for call in (source, draw):
            routing = call.call_args.args[1]["port_contract"]
            self.assertEqual(routing["fixed_on_every_copy"], ["GND"])
            self.assertEqual(routing["expanded_names_in_copy_order"],
                             {"GAIN{copy}": ["GAIN1", "GAIN2"], "IN{ch1}": ["IN1", "IN2"]})
            self.assertEqual(routing["declared_sheet_owners"]["GND"], {"analog": [1, 2], "driver": [1]})
            self.assertEqual(routing["declared_sheet_owners"]["GAIN2"], {"analog": [2], "driver": [1]})
            self.assertEqual(routing["declared_sheet_owners"]["IN1"], {"analog": [1], "input": [1]})
        fixed = block("gain", ["GA1", "GA2"], 2)
        dubious = BlockPlan(blocks=[fixed], interface="fixture", decisions=[])
        self.assertEqual(block_port_contract(dubious, fixed)["declared_sheet_owners"]["GA2"], {"gain": [1, 2]})

    def test_unknown_or_malformed_slot_cannot_become_a_fixed_net_across_copies(self):
        for name in ("GA{bank}", "GA{Copy}", "GA{ch0}", "{copy", "GAIN{group", "GAIN}"):
            with self.subTest(net=name), self.assertRaises(ValidationError):
                block("fixture", [name], 2)
        self.assertEqual(block("fixture", ["~{RESET}", "~{EN{copy}}"], 2).shared, ["~{RESET}", "~{EN{copy}}"])

    def test_known_din_repair_preserves_constraints_and_is_not_applied_to_ambiguous_ownership(self):
        # Existing reset originally caused duplicate names in the fast path.
        nets = [DIN, "ADC{copy}_DOUTB", "ADC{copy}_DOUTA", "SCLK{copy}", "ADC{copy}_CS", "BUSY{copy}",
                "CONVST_ALL", "ADC_RESET_ALL"]
        adc = block("adc", nets, 2, "ADS8588SIPM native serial; use both output lanes")
        ctrl = block("controller", list(dict.fromkeys(name.replace("{copy}", str(i)) for i in (1, 2) for name in nets)),
                     scope="STM32F103C8T6; PA2 reserved for approved fixture")
        decisions = [dict(decision="fixture-specific range", basis="signed specification", verification="fixture review")]
        plan = BlockPlan(blocks=[adc, ctrl], decisions=decisions, interface="read two output lanes")
        repaired = repair_serial_plan(plan, adc, [ADC_CODE], set())
        self.assertIsNotNone(repaired)
        self.assertEqual(repaired.blocks[0].shared, [n for n in nets if n != DIN])
        self.assertEqual(repaired.blocks[1].shared, [n for n in ctrl.shared if not n.endswith("_DIN")])
        self.assertIn(ctrl.scope, repaired.blocks[1].scope)
        self.assertNotIn("GA1", repaired.blocks[1].scope)
        self.assertEqual(repaired.decisions, plan.decisions)
        self.assertIsNone(repair_serial_plan(plan, adc, [ADC_CODE], {"controller"}))
        self.assertIsNone(repair_serial_plan(plan, adc, [], set()))
        third = BlockPlan(blocks=[adc, ctrl, block("other", ["ADC1_DIN"])],
                          decisions=decisions, interface=plan.interface)
        self.assertIsNone(repair_serial_plan(third, adc, [ADC_CODE], set()))
