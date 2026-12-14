"""Offline graph replay. Mock AI and sourcing only; run native KiCad when installed."""
import json
import tempfile
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from eda_agent import sexp, workflow
from eda_agent.agent_backends import QoderCLI
from eda_agent.kicad import find_tools
from eda_agent.materials import ImportedPart, MaterialLibrary
from eda_agent.schematic_blocks import BlockPlan, BlockReply, InterfaceRepairReply, MaterialReply, review_block_drawings
from eda_agent.schematic_drawing import CompactDrawing
from eda_agent.schematic_preview import PreviewFinding
from eda_agent.schematic import parse_schematic
from eda_agent.schematic_ai import PartCandidate
from eda_agent.schematic_review import PageReview
from eda_agent.spec import DesignError


class BlockDeliveryTests(unittest.TestCase):
    def test_generated_sheet_names_are_safe_for_native_plot_filenames(self):
        from eda_agent.schematic_blocks import portable_plot_sheet_name

        self.assertEqual(portable_plot_sheet_name("电源转换 3.3V", Path("power-01.kicad_sch")),
                         "电源转换 3.3V")
        a = portable_plot_sheet_name("Power: 5V / 3.3V", Path("power-01.kicad_sch"))
        b = portable_plot_sheet_name("Power? 5V | 3.3V", Path("power-02.kicad_sch"))
        self.assertEqual(a, "Power 5V 3.3V (power-01)")
        self.assertEqual(b, "Power 5V 3.3V (power-02)")
        self.assertEqual(portable_plot_sheet_name('<:"/\\|?*>.', Path("fixture.kicad_sch")),
                         "Sheet (fixture)")

    def test_decorated_literal_is_still_a_required_physical_port(self):
        plan = BlockPlan.model_validate({"interface": "fixture", "decisions": [], "blocks": [
            dict(id=bid, title=bid, scope="fixture", shared=nets, copies=copies,
                 channels_per_copy=1, first_channel=1)
            for bid, nets, copies in [("source", ["~{RESET}", "GA{copy}"], 2),
                                      ("peer", ["GA1", "GA2"], 1)]]})
        review = workflow.repeated_port_review(plan, plan.blocks[0], {"missing": plan.blocks[0].shared})
        self.assertEqual(review["required_on_every_copy"], ["~{RESET}"])

    def test_missing_din_one_sided_gain_ports_mixed_redraw_and_floating_stubs_to_export(self):
        try:
            executable, root = find_tools(None, None)
        except DesignError as error:
            self.skipTest(str(error))
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory).resolve() / "run"
            source = Path(__file__).resolve().parents[1] / "examples/stm32/stm32f103_minimal.kicad_sch"
            embedded = sexp.child(sexp.read(source), "lib_symbols")
            symbol = next(x for x in sexp.children(embedded, "symbol") if x[1] == "Device:R")
            symbol[1] = "R"
            symbol_file = output / "fixture_parts.kicad_sym"
            footprint = "Resistor_SMD:R_0603_1608Metric"
            footprint_path = root / "footprints" / "Resistor_SMD.pretty/R_0603_1608Metric.kicad_mod"
            part = ImportedPart("C1", "test-fixture", "fixture_parts:R", footprint, symbol, symbol_file,
                                footprint_path, Counter())
            gains = [f"G{letter}{n}" for letter in "AB" for n in range(1, 5)]
            adc = ["ADC1_DIN", "ADC2_DIN"]
            ids = ["fixture_peer", "adc_bank", "gain_switch"]
            plan = BlockPlan.model_validate({"interface": "passive test nets", "decisions": [], "blocks": [
                dict(id=key, title=key, scope="passive fixture", shared=nets, copies=count,
                     channels_per_copy=1, first_channel=1)
                for key, nets, count in zip(ids, (adc, ["ADC{copy}_DIN"], gains), (1, 2, 4), strict=True)]})

            def pair_drawing(names):
                placements, nets, nc = [], [], []
                for i in range((len(names)+1)//2):
                    ref = f"R{i+1}"
                    placements.append(dict(ref=ref, part="C1", value="1k", x=48+36*i, y=74, rotation=90))
                    for j in range(2):
                        pos, endpoint = 2*i+j, [ref, str(j+1)]
                        if pos < len(names) and names[pos]:
                            nets.append(dict(name=names[pos], shared=True, pins=[endpoint]))
                        else:
                            nc.append(endpoint)
                return CompactDrawing.model_validate(dict(placements=placements, nets=nets, no_connects=nc))

            events = []
            def draw(_backend, context, folder, _cwd, attempt):
                key = context["block"]["id"]
                names = context["block"]["shared"]
                if key == "adc_bank" and attempt == 1:
                    names = [None]
                if key == "gain_switch" and attempt == 1:
                    names = ["GA1", "GB1"]
                reply = BlockReply(drawing=pair_drawing(names), missing_materials=[], summary="fixture")
                folder.mkdir(parents=True, exist_ok=True)
                (folder/f"drawing-{attempt:02}.json").write_text(reply.model_dump_json())
                return reply

            def fix(_backend, context, _folder, _cwd, attempt):
                key = context["current_block"]
                events.append((key, attempt))
                if key == "adc_bank":
                    return InterfaceRepairReply.model_validate(dict(blocks=[], interface="stale echo",
                        decisions=[], drawing_feedback="Use fixture pin R1.1 for ADC{copy}_DIN")).repair
                if attempt == 1:
                    return InterfaceRepairReply.model_validate({"repair":{"kind":"redraw",
                        "drawing_feedback":"use disconnected label stubs"}}).repair
                if attempt == 2:
                    self.assertIn("shared_endpoints", context["findings"][0])
                    edit = dict(id=key, scope="per-copy fixture pins", shared=["GA{copy}", "GB{copy}"],
                                missing_materials=[])
                else:
                    self.assertEqual(set(context["rejected_candidate"]["unmatched_nets"]), set(gains))
                    edit = dict(id="fixture_peer", scope="receiver fixture", shared=adc+gains, missing_materials=[])
                return InterfaceRepairReply.model_validate({"repair":{"kind":"change_plan","blocks":[edit],
                    "interface":"paired fixture", "decisions":[], "base":"accepted_plan" if attempt==2 else
                    "rejected_candidate"}}).repair

            def review(_backend, prompt, _schema, **_kw):
                page = json.loads(prompt.rsplit("\n",1)[1])
                return PageReview.model_validate({"checks":[dict(check_id=c["id"], verdict="pass", finding="fixture")
                                                            for c in page["checklist"]]})

            native_preview = workflow.render_and_inspect
            def preview(*args, **kw):
                result = native_preview(*args, **kw)
                # Controlled finding triggers a second full export against a corrected revision.
                if kw["attempt"] == 1:
                    result = replace(result, findings=(*result.findings, PreviewFinding(
                        "blocks/gain_switch-01.kicad_sch", "test", "recheck fixture placement", "error", (48,74))))
                return result

            def import_fixture(materials, code):
                self.assertEqual(code, "C1")
                sexp.write(symbol_file, sexp.node("kicad_symbol_lib", sexp.node("version", 20241209),
                                                 sexp.node("generator", "kicad_symbol_editor"), symbol))
                materials.parts[code] = part
                return part

            def source_materials(_backend, ctx, _folder, _cwd, _attempt):
                if "C1" in ctx["verified_parts"]:
                    return MaterialReply(reuse=["C1"], materials=[], missing=[])
                return MaterialReply(reuse=[], materials=[PartCandidate(refs=["R1"], lcsc_part="C1", mpn="test-fixture",
                    datasheet_url="https://example.invalid/fixture.pdf", ratings="fixture only",
                    pin_mapping="1 and 2", package_and_pads="fixture 0603")], missing=[])

            inputs = workflow.RunInputs("fixture", output, task="passive fixture", autonomy=3, schematic_only=True,
                                        executable=executable, library_root=root)
            with (patch.object(workflow, "configured_agents", return_value={"max_schematic_rounds": 5,
                       "agent_backends": {stage: QoderCLI(("fake",), None) for stage in workflow.DESIGN_STAGES}}),
                  patch.object(workflow, "plan_blocks", return_value=plan) as planner,
                  patch.object(workflow, "source_block", side_effect=source_materials) as catalog,
                  patch.object(MaterialLibrary, "import_part", autospec=True, side_effect=import_fixture),
                  patch.object(workflow, "draw_block", side_effect=draw), patch.object(workflow, "revise_interface", side_effect=fix),
                  patch.object(MaterialLibrary, "audit", return_value=[]), # offline fixture, not a live provenance audit
                  patch("eda_agent.schematic_review.run_structured", side_effect=review),
                  patch.object(workflow, "render_and_inspect", side_effect=preview)):
                final = workflow.build_workflow().invoke({"inputs":inputs})
            self.assertEqual(planner.call_count, 1)
            self.assertEqual(catalog.call_count, 3)
            self.assertEqual(final["status"], "passed", (final.get("reason"), final.get("schematic_feedback"),
                             final.get("erc"), final.get("block_records",{}).get("gain_switch",{}).get("drawing_findings")))
            summary = json.loads((output/"summary.json").read_text())
            self.assertEqual(events, [("adc_bank",1),("gain_switch",1),("gain_switch",2),("gain_switch",3)])
            self.assertEqual(summary["schematic_pages"], 8)
            self.assertTrue(summary["erc"]["passed"])
            self.assertEqual([p["attempt"] for p in summary["preview_attempts"]], [1,2])
            self.assertEqual((output/summary["artifacts"]["schematic_pdf"]).read_bytes()[:5],b"%PDF-")
            netlist = output/summary["artifacts"]["netlist"]
            self.assertEqual(workflow.exported_port_findings(final,netlist), [])
            xml = workflow.load_netlist_xml(netlist)
            for name in adc+gains:
                net = xml.find(f"./nets/net[@name='{name}']")
                self.assertIsNotNone(net, name)
                self.assertEqual(len(net.findall("node")), 2, name)
            # If the generic project editor touched one instance, its old structured
            # reply cannot substitute for this source in a fresh technical review.
            snap = final["snapshot"]
            plan = BlockPlan.model_validate(final["block_plan"])
            file = Path("blocks/gain_switch-01.kicad_sch")
            self.assertIn(file.as_posix(), review_block_drawings(output, plan, final["block_records"], snap))
            changed = final["schematic_project"].snapshot({file:parse_schematic(snap.files[file].source + "\n")})
            eligible = review_block_drawings(output, plan, final["block_records"], changed)
            self.assertNotIn(file.as_posix(), eligible)
            self.assertIn("blocks/gain_switch-02.kicad_sch", eligible)
            # The other endpoint alone, a matching label, or ERC pass is insufficient for release.
            net = xml.find("./nets/net[@name='GA2']")
            net.remove(net.findall("node")[0])
            from xml.etree import ElementTree as ET
            invalid = output/"one-sided.xml"
            ET.ElementTree(xml).write(invalid)
            failures = workflow.exported_port_findings(final, invalid)
            self.assertEqual(len(failures), 1)
            self.assertIn("GA2", failures[0][1])
