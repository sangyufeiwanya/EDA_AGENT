"""Physical ADC pins, not draft prose, determine connectivity and capacity checks."""
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

from eda_agent.ads8588s import ads8588s_findings, saved_ads8588s_findings
from eda_agent.schematic_blocks import (Block, BlockPlan, BlockReply, concrete_net, drawing_digest,
                                        review_block_drawings)
from eda_agent.schematic_drawing import CompactDrawing, Net, Placement


PARTS = {"C575544": {"mpn": "ADS8588SIPMR"}, "C1543171": {"mpn": "ADS8588SIPM"},
         "C559769": {"mpn": "CC0603KRX7R9BB105"}}
SCOPE = ("每片 8 通道同时采样保持；量程设 ±5V，16 位；CONVST/SCLK/RST 为公共信号，每片引脚均有物理端点；"
         "每片独立 CS、DOUTA（读出专用）、BUSY；REF25 共享基准")


def template(channels=8, copies=2, devices=1, *, code="C575544", duplicate=False):
    # Keep the physical endpoints under test; not an electrical reference design.
    placements, nets = [], {}

    def place(ref, part, value):
        placements.append(Placement(ref=ref, part=part, value=value, x=50, y=80, rotation=0))

    def connect(name, endpoint):
        nets.setdefault(name, []).append(endpoint)

    for index in range(devices):
        ref = f"U{index + 1}"
        place(ref, code, "ADS8588S")
        for pin in ("2", "26", "35", "40", "41", "47"):
            connect("GND", (ref, pin))
        for pin in ("7", "23"):
            connect("+3V3", (ref, pin))
        connect("+3V3" if duplicate else "GND", (ref, "8"))
        for pin in ("9", "10"):
            connect("ADC_CONVST", (ref, pin))
        suffix = "" if duplicate or devices == 1 else f"_{index}"
        connect("BUSY{copy}" + suffix, (ref, "14"))
        connect("ADC{copy}_CS" + suffix, (ref, "13"))
        for pin in range(8):
            slot = (index * 8 + pin) % channels + 1
            if pin < channels:
                connect(f"IN{{ch{slot}}}", (ref, str(49 + pin * 2)))
        for n, pin in enumerate(("36", "39")):
            cap = f"C{15 + 2 * index + n}"
            place(cap, "C559769", "1µF")
            connect(f"{ref}_REG{pin}", (ref, pin))
            connect(f"{ref}_REG{pin}", (cap, "1"))
            connect("GND", (cap, "2"))
    drawing = CompactDrawing(placements=placements, no_connects=[],
                             nets=[Net(name=name, pins=pins, shared="_REG" not in name) for name, pins in nets.items()])
    block = Block(id="adc", title="ADC", scope=SCOPE, copies=copies, channels_per_copy=channels, first_channel=1,
                  shared=[n.name for n in drawing.nets if n.shared])
    return block, drawing


def node(drawing, name):
    return next(net for net in drawing.nets if net.name == name)


class ADCContractTests(unittest.TestCase):
    def test_opt_cap_two_units_per_template_expand_to_four_and_short_each_busy(self):
        block, drawing = template(devices=2, duplicate=True)
        before = drawing.model_dump()
        report = "\n".join(ads8588s_findings(block, drawing, PARTS))
        for marker in ("应放 1 片", "变成 4 片", "U1.14 BUSY", "U2.14 BUSY", "BUSY1", "BUSY2",
                       "U1.49", "U2.49", "RANGE", "+3V3"):
            self.assertIn(marker, report)
        self.assertEqual(drawing.model_dump(), before)

    def test_valid_repeated_one_and_two_chip_templates_and_partial_banks(self):
        for args in (dict(), dict(channels=16, copies=3, devices=2, code="C1543171"), dict(channels=4)):
            with self.subTest(args=args):
                block, drawing = template(**args)
                self.assertEqual(ads8588s_findings(block, drawing, PARTS), [])

    def test_single_page_short_and_global_collision_across_copies_not_local_reuse(self):
        block, drawing = template(channels=16, copies=1, devices=2)
        node(drawing, "BUSY{copy}_0").pins.extend(node(drawing, "BUSY{copy}_1").pins)
        drawing.nets.remove(node(drawing, "BUSY{copy}_1"))
        self.assertIn("U2.14 BUSY", " ".join(ads8588s_findings(block, drawing, PARTS)))
        block, drawing = template()
        busy = node(drawing, "BUSY{copy}")
        busy.name = "READY"
        self.assertIn("READY", " ".join(ads8588s_findings(block, drawing, PARTS)))
        busy.shared = False
        self.assertEqual(ads8588s_findings(block, drawing, PARTS), [])

    def test_regcap_pins_require_separate_caps_and_real_ground_not_a_label(self):
        block, drawing = template()
        node(drawing, "GND").pins.remove(("C16", "2"))
        node(drawing, "+3V3").pins.append(("C16", "2"))
        report = ads8588s_findings(block, drawing, PARTS)
        self.assertEqual(len(report), 1)
        self.assertIn("U1.39 REGCAP2", report[0])
        block, drawing = template()
        node(drawing, "U1_REG36").pins.extend(node(drawing, "U1_REG39").pins)
        drawing.nets.remove(node(drawing, "U1_REG39"))
        self.assertIn("U1.36 REGCAP1、U1.39 REGCAP2", " ".join(ads8588s_findings(block, drawing, PARTS)))

    def test_regcap_wrong_model_wrong_nominal_value_and_supply_short(self):
        block, drawing = template()
        cap = next(p for p in drawing.placements if p.ref == "C15")
        parts = {**PARTS, "C559769": {"mpn": "WRONG"}}
        self.assertIn("REGCAP1", " ".join(ads8588s_findings(block, drawing, parts)))
        cap.value = "100nF"
        self.assertIn("REGCAP1", " ".join(ads8588s_findings(block, drawing, PARTS)))
        cap.value = "1000 nF"
        self.assertEqual(ads8588s_findings(block, drawing, PARTS), [])
        node(drawing, "+3V3").pins.extend(node(drawing, "U1_REG36").pins)
        drawing.nets.remove(node(drawing, "U1_REG36"))
        self.assertIn("REGCAP1", " ".join(ads8588s_findings(block, drawing, PARTS)))

    def test_exact_identity_and_no_guesses_from_scope_or_gpio_names(self):
        block, drawing = template()
        parts = {**PARTS, "C575544": {"mpn": "ADS8588SIPMR-X"}}
        self.assertIn("型号", " ".join(ads8588s_findings(block, drawing, parts)))
        block.scope = "量程设 ±10 V"
        self.assertIn("RANGE", " ".join(ads8588s_findings(block, drawing, PARTS)))
        block.scope = "量程设 ±10 V；量程设 ±5 V"
        self.assertEqual(ads8588s_findings(block, drawing, PARTS), [])
        block.scope = SCOPE
        node(drawing, "GND").pins.remove(("U1", "8"))
        drawing.nets.append(Net(name="+5V", pins=[("U1", "8")], shared=True))
        self.assertEqual(ads8588s_findings(block, drawing, PARTS), [])
        drawing.placements[0].part = "C123"
        node(drawing, "BUSY{copy}").name = "READY"
        self.assertEqual(ads8588s_findings(block, drawing, PARTS), [])

    def test_saved_checked_pages_route_real_refs_back_to_drawing_and_ignore_stale_digest(self):
        block, drawing = template(devices=2, duplicate=True)
        peer = block.model_copy(update={"id": "peer", "copies": 1, "shared": list(dict.fromkeys(
            concrete_net(net, block, i) for i in range(block.copies) for net in block.shared))})
        plan = BlockPlan(blocks=[block, peer], interface="fixture", decisions=[])
        files = ["blocks/adc-01.kicad_sch", "blocks/adc-02.kicad_sch"]
        snap = SimpleNamespace(files={Path(k): SimpleNamespace(source=k) for k in files})
        records = {"adc": {"sheets": files, "drawing_digest": drawing_digest(drawing), "drawing_response": 2,
                           "references": {k: {p.ref: p.ref + str(i) for p in drawing.placements}
                                          for i, k in enumerate(files)},
                           "sheet_digests": {k: sha256(k.encode()).hexdigest() for k in files}}}
        materials = SimpleNamespace(parts={code: SimpleNamespace(**v) for code, v in PARTS.items()})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reports/blocks/adc/drawing-02.json"
            path.parent.mkdir(parents=True)
            path.write_text(BlockReply(drawing=drawing, summary="fixture", missing_materials=[]).model_dump_json(),
                            encoding="utf-8")
            pages = review_block_drawings(Path(tmp), plan, records, snap)
            issues = saved_ads8588s_findings(plan, records, pages, materials)
            self.assertEqual({file for file, _, _ in issues}, set(files))
            self.assertFalse(any(material for _, _, material in issues))
            self.assertTrue(any("U21.14 BUSY" in reason and "BUSY2" in reason for _, reason, _ in issues))
            snap.files[Path(files[0])].source = "manually edited"
            pages = review_block_drawings(Path(tmp), plan, records, snap)
            self.assertEqual({file for file, _, _ in saved_ads8588s_findings(plan, records, pages, materials)}, {files[1]})
