import os
import subprocess
import tempfile
import unittest
from copy import deepcopy
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from eda_agent import sexp
from eda_agent.library import Library
from eda_agent.materials import (BOOMELE_HEADER_CODE, ImportedPart, MaterialLibrary, STM32F103C8_PIN_NAMES, VERIFIED_PINOUTS,
                                 restore_hgsemi_opa2322,
                                 revise_passive_symbol, revise_stm32f103c8_library,
                                 revise_two_terminal_resistor, revise_verified_pinout)
from eda_agent.schematic import blank_schematic, parse_schematic
from eda_agent.spec import DesignError, MaterialSourceUnavailable


def pin(number: int, name: str, electrical_type: str = "unspecified") -> list:
    return sexp.node("pin", sexp.Symbol(electrical_type), sexp.Symbol("line"),
                     sexp.node("at", -5.08, number * 2.54, 0), sexp.node("length", 2.54),
                     sexp.node("name", name), sexp.node("number", str(number)))


class MaterialTests(unittest.TestCase):
    def setUp(self):
        public = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"EDA_KICAD_PARTS_DIR": public}))

    def test_boomele_catalog_alias_and_checkpoint_footprint(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "libraries/lcsc_C97095.pretty/header.kicad_mod"
            path.parent.mkdir(parents=True)
            field = sexp.node("property", "LCSC Part", BOOMELE_HEADER_CODE)
            symbol = sexp.node("symbol", "Header", field,
                               sexp.node("symbol", "Header_1_1", *(pin(i, str(i)) for i in range(1, 33))))
            footprint = sexp.node("footprint", "header", field, *(
                sexp.node("pad", str(i + 1), sexp.Symbol("thru_hole"), sexp.Symbol("circle"),
                          sexp.node("at", i // 2 * 2.54, i % 2 * 2.54), sexp.node("drill", 1.2))
                for i in range(32)))
            sexp.write(path, footprint)
            part = ImportedPart(BOOMELE_HEADER_CODE, "2.54-2*16P弯针", "lcsc_C97095:Header",
                                "lcsc_C97095:header", symbol, root / "unused", path, Counter())
            materials = MaterialLibrary(root, Library(root, None))
            materials.parts[part.code] = part

            checked = materials.import_part(part.code)
            self.assertTrue(checked.matches_mpn("2.54-2*16P"))
            self.assertFalse(checked.matches_mpn("2.54-2*16P直针"))
            raw = root / "libraries/raw/lcsc_C97095.pretty/header.kicad_mod"
            self.assertEqual(sexp.read(raw), footprint)
            pads = sexp.children(sexp.read(path), "pad")
            self.assertEqual({sexp.child(pad, "drill")[1] for pad in pads}, {1.0})
            self.assertEqual([sexp.child(pad, "at") for pad in pads],
                             [sexp.child(pad, "at") for pad in sexp.children(footprint, "pad")])
            report = (root / checked.revision_report).read_bytes()
            self.assertIs(materials.import_part(part.code), checked)
            self.assertEqual((root / checked.revision_report).read_bytes(), report)

    def test_hgsemi_pinless_symbol_repair_preserves_imported_footprint(self):
        symbol = sexp.node("symbol", "OPA2322MM_TR-HG",
                           sexp.node("property", "LCSC Part", "C54430055"))
        pads = [(number, -0.975 + 0.65 * i, y) for numbers, y in (("1234", 2.3), ("8765", -2.3))
                for i, number in enumerate(numbers)]
        footprint = sexp.node("footprint", "MSOP-8", *(sexp.node("pad", n, sexp.Symbol("smd"),
                           sexp.Symbol("rect"), sexp.node("at", x, y)) for n, x, y in pads))
        before = sexp.dumps(footprint)
        corrected = restore_hgsemi_opa2322(symbol, footprint)
        pins = sexp.children(sexp.child(corrected, "symbol"), "pin")
        self.assertEqual(
            [(sexp.child(p, "number")[1], sexp.child(p, "name")[1]) for p in pins],
            list(zip("12345678", ("OUTA", "-INA", "+INA", "-VS", "+INB", "-INB", "OUTB", "+VS"))),
        )
        self.assertEqual(sexp.dumps(footprint), before)
        self.assertIsNone(sexp.child(symbol, "symbol"))
        sexp.child(sexp.children(footprint, "pad")[1], "at")[1] += 0.2
        with self.assertRaisesRegex(DesignError, "0.65 mm"):
            restore_hgsemi_opa2322(symbol, footprint)

    def test_resistor_pin_role_revision_preserves_geometry_and_skips_nonresistors(self):
        part = sexp.node("symbol", "resistor", sexp.node("property", "Reference", "R"),
                         sexp.node("property", "ki_keywords", "Resistors"),
                         sexp.node("symbol", "resistor_1_1", pin(1, "1", "input"), pin(2, "2", "input")))
        package = sexp.node("footprint", "R0603", sexp.node("pad", "1"), sexp.node("pad", "2"))
        corrected = revise_two_terminal_resistor(part, package)
        source_pins = sexp.children(sexp.child(part, "symbol"), "pin")
        result_pins = sexp.children(sexp.child(corrected, "symbol"), "pin")
        self.assertEqual([str(item[1]) for item in source_pins], ["input", "input"])
        self.assertEqual([str(item[1]) for item in result_pins], ["passive", "passive"])
        self.assertEqual([item[2:] for item in result_pins], [item[2:] for item in source_pins])
        package.append(sexp.node("pad", "3"))
        self.assertIsNone(revise_two_terminal_resistor(part, package))

    def test_schematic_import_retries_transient_error_without_fetching_3d(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            (root / "reports").mkdir()
            cache = root / "cache"
            materials = MaterialLibrary(root, Library(root, None), include_3d=False, cache_dir=cache)
            commands = []

            def export(args, **kwargs):
                commands.append(args)
                base = Path(args[args.index("--output") + 1])
                sexp.write(base.with_suffix(".kicad_sym"), sexp.parse(
                    '(kicad_symbol_lib (symbol "part" (property "LCSC Part" "C1234") '
                    '(property "Value" "part") (property "Footprint" "lcsc_C1234:pkg") '
                    '(symbol "part_0_1" (pin passive line (at 0 0 0) (length 2.54) (name "1") (number "1")))))'))
                if len(commands) == 1:
                    return subprocess.CompletedProcess(args, 1, b"TimeoutError: The read operation timed out")
                if len(commands) == 2:
                    return subprocess.CompletedProcess(args, 1, b"[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred")
                footprint = base.with_suffix(".pretty") / "pkg.kicad_mod"
                footprint.parent.mkdir()
                sexp.write(footprint, sexp.parse('(footprint "pkg" (property "LCSC Part" "C1234"))'))
                return subprocess.CompletedProcess(args, 0, b"exported")

            with patch("eda_agent.materials.subprocess.run", side_effect=export), \
                    patch("eda_agent.materials.sleep"):
                self.assertEqual(materials.import_part("C1234").mpn, "part")
            self.assertEqual(len(commands), 3)
            for command in commands:
                self.assertIn("--symbol", command)
                self.assertIn("--footprint", command)
                self.assertNotIn("--full", command)
            self.assertNotIn("--overwrite", commands[0])
            self.assertIn("--overwrite", commands[1])
            self.assertIn("--overwrite", commands[2])
            self.assertIn("[Attempt 3: 退出码 0]",
                          (root / "reports/easyeda2kicad-C1234.log").read_text(encoding="utf-8"))
            resumed = root / "resumed"
            (resumed / "reports").mkdir(parents=True)
            reused = MaterialLibrary(resumed, Library(root, None), include_3d=False, cache_dir=cache)
            with patch("eda_agent.materials.subprocess.run") as download:
                self.assertEqual(reused.import_part("C1234").mpn, "part")
                download.assert_not_called()
            self.assertIn("Reuse verified easyeda2kicad export",
                          (resumed / "reports/easyeda2kicad-C1234.log").read_text(encoding="utf-8"))

    def test_import_distinguishes_dns_access_and_bad_catalog_results(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            (root / "reports").mkdir()
            materials = MaterialLibrary(root, Library(root, None), include_3d=False)

            def result(message):
                return subprocess.CompletedProcess([], 1, message)

            with (patch("eda_agent.materials.subprocess.run", side_effect=[
                *(result(b"[Errno 11001] getaddrinfo failed") for _ in range(9)),
                result(b"SSL: UNEXPECTED_EOF_WHILE_READING"),
                result(b"HTTP Error 403: Forbidden"), result(b"HTTP Error 404: Not Found"),
            ]) as download, patch("eda_agent.materials.sleep") as backoff):
                with self.assertRaisesRegex(MaterialSourceUnavailable, "C22810.*10 次"):
                    materials.import_part("C22810")
                self.assertEqual(download.call_count, 10)
                self.assertEqual([int(call.args[0]) for call in backoff.call_args_list],
                                 [1, 2, 3, 4, 6, 8, 10, 12, 15])
                self.assertNotIn("C22810", materials.errors)
                with self.assertRaisesRegex(MaterialSourceUnavailable, "C22810.*403"):
                    materials.import_part("C22810")
                self.assertEqual(download.call_count, 11)
                self.assertNotIn("C22810", materials.errors)
                with self.assertRaises(DesignError) as error:
                    materials.import_part("C22810")
                self.assertNotIsInstance(error.exception, MaterialSourceUnavailable)
                self.assertEqual(download.call_count, 12)
                with self.assertRaises(DesignError):
                    materials.import_part("C22810")
                self.assertEqual(download.call_count, 12)

    def test_stm32_revision_preserves_raw_mapping_and_copper(self):
        raw = sexp.node("symbol", "STM32F103C8T6", sexp.node("symbol", "STM32F103C8T6_0_1", *(
            pin(number, name) for number, name in enumerate(STM32F103C8_PIN_NAMES, 1))))
        footprint = sexp.node("footprint", "LQFP48")
        for index in range(12):
            offset = (index - 5.5) * 0.5
            centers = ((offset, 4.25), (4.25, -offset), (-offset, -4.25), (-4.25, offset))
            for side, center in enumerate(centers):
                size = (0.27, 1.5) if side % 2 == 0 else (1.5, 0.27)
                number = str(1 + index + 12 * side)
                footprint.append(sexp.node("pad", number, sexp.Symbol("smd"), sexp.Symbol("oval"),
                                           sexp.node("at", *center), sexp.node("size", *size),
                                           sexp.node("layers", "F.Cu", "F.Paste", "F.Mask")))
        footprint.append(sexp.node("fp_line", sexp.node("layer", "F.CrtYd")))

        symbol, revised_footprint = revise_stm32f103c8_library(raw, footprint)
        raw_pins = sexp.children(sexp.child(raw, "symbol"), "pin")
        revised_pins = sexp.children(sexp.child(symbol, "symbol"), "pin")
        self.assertEqual({str(item[1]) for item in raw_pins}, {"unspecified"})
        self.assertEqual(Counter(str(item[1]) for item in revised_pins),
                         {"bidirectional": 38, "power_in": 9, "input": 1})
        self.assertEqual([item[2:] for item in raw_pins], [item[2:] for item in revised_pins])
        self.assertEqual(sexp.children(revised_footprint, "pad"), sexp.children(footprint, "pad"))
        self.assertIsNone(sexp.child(revised_footprint, "fp_line"))
        self.assertEqual(sexp.child(sexp.child(revised_footprint, "fp_rect"), "end")[1:], [5.25, 5.25])
        sexp.set_child(raw_pins[0], "name", "WRONG")
        with self.assertRaisesRegex(DesignError, "DS5319"):
            revise_stm32f103c8_library(raw, footprint)

    def test_verified_lqfp64_pin_roles_preserve_symbols_and_require_matching_pads(self):
        cases = {
            "C8323": {"12": "power_in", "21": "bidirectional", "60": "input"},
            "C1543171": {"1": "power_in", "9": "input", "14": "output", "24": "tri_state",
                         "32": "bidirectional", "44": "passive", "45": "passive", "64": "input"},
        }
        for code, expected_roles in cases.items():
            with self.subTest(code=code):
                verified = VERIFIED_PINOUTS[code]
                symbol = sexp.node("symbol", verified.mpn, sexp.node("symbol", f"{verified.mpn}_1_1", *(
                    pin(number, name) for number, name in enumerate(verified.names, 1))))
                footprint = sexp.node("footprint", verified.footprint, *(
                    sexp.node("pad", str(number)) for number in range(1, 65)))
                corrected = revise_verified_pinout(symbol, footprint, verified)
                original = sexp.children(sexp.child(symbol, "symbol"), "pin")
                corrected_pins = sexp.children(sexp.child(corrected, "symbol"), "pin")
                roles = {sexp.child(item, "number")[1]: str(item[1]) for item in corrected_pins}
                self.assertEqual({number: roles[number] for number in expected_roles}, expected_roles)
                self.assertEqual([item[2:] for item in original], [item[2:] for item in corrected_pins])
                self.assertTrue(all(str(item[1]) == "unspecified" for item in original))
                footprint.pop()
                with self.assertRaisesRegex(DesignError, "焊盘"):
                    revise_verified_pinout(symbol, footprint, verified)

    def test_embed_enforces_verified_pins_and_migrates_legacy_copy(self):
        symbol_id = "lcsc_C8734:STM32F103C8T6"

        def symbol_definition(electrical_type: str, identifier: str = symbol_id) -> list:
            return sexp.node("symbol", identifier, sexp.node("property", "LCSC Part", "C8734"),
                             sexp.node("symbol", "STM32F103C8T6_0_1", pin(1, "VBAT", electrical_type)))

        def schematic(electrical_type: str | None = None):
            tree = sexp.parse(blank_schematic("test").source)
            if electrical_type:
                sexp.child(tree, "lib_symbols").append(symbol_definition(electrical_type))
            tree.append(sexp.node("symbol", sexp.node("lib_id", symbol_id), sexp.node("at", 10, 10, 0)))
            return parse_schematic(sexp.dumps(tree))

        materials = MaterialLibrary(Path.cwd(), Library(Path.cwd(), None))
        materials.parts["C8734"] = ImportedPart(
            "C8734", "STM32F103C8T6", symbol_id, "lcsc_C8734:LQFP48",
            symbol_definition("power_in", "STM32F103C8T6"), Path("symbol"), Path("footprint"), Counter(),
        )
        legacy = schematic("unspecified")
        migrated = materials.embed(legacy, previous=legacy)
        self.assertIn("(pin power_in line", migrated.source)
        self.assertEqual(migrated.source, materials.embed(schematic()).source)
        with self.assertRaisesRegex(DesignError, "工程库不一致"):
            materials.embed(schematic("output"), previous=legacy)

    def test_passive_symbol_revision_normalizes_capacitors_tvs_and_hides_redundant_pin_names(self):
        cap = sexp.node("symbol", "cap", sexp.node("property", "Reference", "C"),
                        sexp.node("property", "ki_keywords", "Multilayer Ceramic Capacitors MLCC - SMD/SMT"),
                        sexp.node("symbol", "cap_0_1", pin(1, "1", "input"), pin(2, "2", "input")))
        cap_pkg = sexp.node("footprint", "C0603", sexp.node("pad", "1"), sexp.node("pad", "2"))
        revised_cap, changes = revise_passive_symbol(cap, cap_pkg)
        self.assertIsNotNone(revised_cap)
        self.assertTrue(changes)
        self.assertEqual([str(item[1]) for item in sexp.children(sexp.child(revised_cap, "symbol"), "pin")],
                         ["passive", "passive"])
        self.assertEqual(sexp.child(revised_cap, "pin_names"), sexp.node("pin_names", sexp.node("hide", sexp.Symbol("yes"))))

        tvs = sexp.node("symbol", "NUP2105LT1G", sexp.node("property", "Reference", "D"),
                        sexp.node("property", "ki_keywords", "TVS"),
                        sexp.node("symbol", "tvs_0_1", pin(1, "1", "input"), pin(2, "2", "input"), pin(3, "3", "input")))
        tvs_pkg = sexp.node("footprint", "SOT23", sexp.node("pad", "1"), sexp.node("pad", "2"), sexp.node("pad", "3"))
        revised_tvs, _ = revise_passive_symbol(tvs, tvs_pkg)
        self.assertEqual([str(item[1]) for item in sexp.children(sexp.child(revised_tvs, "symbol"), "pin")],
                         ["passive", "passive", "passive"])

        ic = sexp.node("symbol", "opamp", sexp.node("property", "Reference", "U"),
                       sexp.node("property", "ki_keywords", "Operational Amplifier"),
                       sexp.node("symbol", "opamp_0_1", pin(1, "OUT", "unspecified"), pin(2, "IN+", "unspecified")))
        ic_pkg = sexp.node("footprint", "SOIC8", sexp.node("pad", "1"), sexp.node("pad", "2"))
        self.assertEqual(revise_passive_symbol(ic, ic_pkg), (None, []))

    @staticmethod
    def uncategorized_coil(code="C29758642", name="SRN8040HA-220M", vertical=False):
        asset = "IND-SMD_L8.2-W7.9"
        def xy(a, b):
            return (b, a) if vertical else (a, b)
        loops = [sexp.node("arc", sexp.node("start", *xy(a, .02)),
                           sexp.node("mid", *xy(a + 1.01, .9646)),
                           sexp.node("end", *xy(a + 2.02, .02)))
                 for a in (-4.29, -2.13, .02, 2.21)]
        pins = [pin(n, str(n)) for n in (1, 2)]
        for n, item in enumerate(pins):
            sexp.child(item, "at")[1:3] = xy((-5.08, 5.08)[n], 0)
        symbol = sexp.node("symbol", name, sexp.node("property", "Reference", "U"),
                           sexp.node("property", "Value", name), sexp.node("property", "MPN", name),
                           sexp.node("property", "LCSC Part", code),
                           sexp.node("property", "Footprint", f"lcsc_{code}:{asset}"),
                           sexp.node("symbol", name + "_0_1", *loops, *pins))
        footprint = sexp.node("footprint", asset, sexp.node("property", "LCSC Part", code), *(
            sexp.node("pad", str(n), sexp.Symbol("smd"), sexp.Symbol("rect"),
                      sexp.node("at", x, 0), sexp.node("size", 3.3, 8.5),
                      sexp.node("layers", "F.Cu", "F.Mask", "F.Paste"))
            for n, x in ((1, -3), (2, 3))))
        return symbol, footprint

    def test_default_u_inductor_requires_actual_coil_shape_and_passive_evidence(self):
        for code, name, vertical in (("C29758642", "SRN8040HA-220M", False), ("C678901", "EXAMPLE-100", True)):
            original, footprint = self.uncategorized_coil(code, name, vertical)
            corrected, reasons = revise_passive_symbol(original, footprint)
            self.assertIn("线圈图形", reasons[0])
            get_pins = lambda sym: sexp.children(sexp.child(sym, "symbol"), "pin")
            for before, after in zip(get_pins(original), get_pins(corrected), strict=True):
                self.assertEqual(str(before[1]), "unspecified")
                self.assertEqual(str(after[1]), "passive")
                self.assertEqual(before[2:], after[2:])
            self.assertEqual(revise_passive_symbol(corrected, footprint), (None, []))
        for case in ("wrong_shape", "wrong_name", "wrong_role", "wrong_package", "extra_pad", "altered_arc"):
            symbol, footprint = deepcopy(self.uncategorized_coil())
            unit = sexp.child(symbol, "symbol")
            if case == "wrong_shape":
                unit.append(sexp.node("rectangle"))
            elif case == "wrong_name":
                sexp.child(sexp.child(unit, "pin"), "name")[1] = "VOUT"
            elif case == "wrong_role":
                sexp.child(unit, "pin")[1] = sexp.Symbol("output")
            elif case == "wrong_package":
                footprint[1] = "SOT-23"
            elif case == "altered_arc":
                sexp.child(sexp.child(unit, "arc"), "mid")[2] = -1
            else:
                footprint.append(sexp.node("pad", "3", sexp.Symbol("smd")))
            with self.subTest(case=case):
                self.assertIsNone(revise_passive_symbol(symbol, footprint)[0])

    def test_new_project_normalizes_unmodified_raw_cache_with_audit(self):
        original, footprint = self.uncategorized_coil()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            def export(args, **kwargs):
                base = Path(args[args.index("--output") + 1])
                sexp.write(base.with_suffix(".kicad_sym"), sexp.node("kicad_symbol_lib", original))
                folder = base.with_suffix(".pretty")
                folder.mkdir()
                sexp.write(folder / f"{footprint[1]}.kicad_mod", footprint)
                return subprocess.CompletedProcess(args, 0, stdout=b"ok")
            with patch("eda_agent.materials.subprocess.run", side_effect=export) as supply:
                for idx in ("first", "second"):
                    out = root / idx
                    (out / "reports").mkdir(parents=True)
                    lib = MaterialLibrary(out, Library(out, None), include_3d=False)
                    part = lib.import_part("C29758642")
                    self.assertIn("线圈图形", (out / part.revision_report).read_text(encoding="utf-8"))
                    src = sexp.read(out / "libraries/raw/lcsc_C29758642.kicad_sym")
                    self.assertEqual(sexp.child(src, "symbol"), original)
                    self.assertEqual(sexp.read(part.footprint_path), footprint)
                self.assertEqual(supply.call_count, 1)

    def test_include_3d_reuses_cached_symbols_footprints_and_3dshapes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            (root / "reports").mkdir()
            cache = root / "cache"
            materials = MaterialLibrary(root, Library(root, None), include_3d=True, cache_dir=cache)

            def export(args, **kwargs):
                base = Path(args[args.index("--output") + 1])
                sexp.write(base.with_suffix(".kicad_sym"), sexp.parse(
                    '(kicad_symbol_lib (symbol "part" (property "LCSC Part" "C1234") '
                    '(property "Value" "part") (property "Footprint" "lcsc_C1234:pkg") '
                    '(symbol "part_0_1" (pin passive line (at 0 0 0) (length 2.54) (name "1") (number "1")))))'))
                footprint = base.with_suffix(".pretty") / "pkg.kicad_mod"
                footprint.parent.mkdir()
                sexp.write(footprint, sexp.parse('(footprint "pkg" (property "LCSC Part" "C1234"))'))
                shapes = base.with_suffix(".3dshapes")
                shapes.mkdir()
                (shapes / "pkg.step").write_text("ISO-10303-21;", encoding="utf-8")
                return subprocess.CompletedProcess(args, 0, b"exported")

            with patch("eda_agent.materials.subprocess.run", side_effect=export) as run:
                self.assertEqual(materials.import_part("C1234").mpn, "part")
                self.assertEqual(run.call_count, 1)
                self.assertIn("--full", run.call_args.args[0])
            resumed = root / "resumed"
            (resumed / "reports").mkdir(parents=True)
            reused = MaterialLibrary(resumed, Library(root, None), include_3d=True, cache_dir=cache)
            with patch("eda_agent.materials.subprocess.run") as download:
                self.assertEqual(reused.import_part("C1234").mpn, "part")
                download.assert_not_called()
            self.assertEqual((resumed / "libraries/lcsc_C1234.3dshapes/pkg.step").read_text(encoding="utf-8"),
                             "ISO-10303-21;")

    def test_export_alternates_to_official_lceda_cn_mirror_on_retry(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            (root / "reports").mkdir()
            materials = MaterialLibrary(root, Library(root, None), include_3d=False)
            commands = []

            def export(args, **kwargs):
                commands.append(args)
                if len(commands) == 1:
                    return subprocess.CompletedProcess(args, 1, b"[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred")
                base = Path(args[args.index("--output") + 1])
                sexp.write(base.with_suffix(".kicad_sym"), sexp.parse(
                    '(kicad_symbol_lib (symbol "part" (property "LCSC Part" "C25808") '
                    '(property "Value" "part") (property "Footprint" "lcsc_C25808:pkg") '
                    '(symbol "part_0_1" (pin passive line (at 0 0 0) (length 2.54) (name "1") (number "1")))))'))
                footprint = base.with_suffix(".pretty") / "pkg.kicad_mod"
                footprint.parent.mkdir()
                sexp.write(footprint, sexp.parse('(footprint "pkg" (property "LCSC Part" "C25808"))'))
                return subprocess.CompletedProcess(args, 0, b"exported")

            with patch("eda_agent.materials.subprocess.run", side_effect=export), \
                    patch("eda_agent.materials.sleep"):
                imported = materials.import_part("C25808")
            self.assertEqual(imported.mpn, "part")
            self.assertEqual(len(commands), 2)
            self.assertEqual(commands[0][commands[0].index("-m") + 1], "easyeda2kicad")
            self.assertEqual(commands[1][commands[1].index("-m") + 1], "eda_agent.easyeda_cn")
            for flag in ("--symbol", "--footprint", "--lcsc_id", "C25808", "--output", "--project-relative"):
                self.assertIn(flag, commands[0])
                self.assertIn(flag, commands[1])

    def test_easyeda_cn_wrapper_points_endpoints_to_lceda_cn_and_restores_originals(self):
        from easyeda2kicad import __main__ as easyeda_main
        from easyeda2kicad.easyeda import easyeda_api
        from eda_agent import easyeda_cn

        orig_endpoint = easyeda_api.API_ENDPOINT
        orig_3d = easyeda_api.ENDPOINT_3D_MODEL
        orig_v2 = easyeda_api.API_BASE_V2
        orig_referer = easyeda_api.EasyedaApi().headers["Referer"]
        captured = {}

        def fake_main(argv):
            captured["argv"] = list(argv)
            captured["endpoint"] = easyeda_api.API_ENDPOINT
            captured["model_3d"] = easyeda_api.ENDPOINT_3D_MODEL
            captured["api_v2"] = easyeda_api.API_BASE_V2
            captured["referer"] = easyeda_api.EasyedaApi().headers["Referer"]
            return 0

        with patch.object(easyeda_main, "main", side_effect=fake_main):
            rc = easyeda_cn.main(["--symbol", "--lcsc_id", "C25808"])

        self.assertEqual(rc, 0)
        self.assertEqual(captured["argv"], ["--symbol", "--lcsc_id", "C25808"])
        self.assertTrue(captured["endpoint"].startswith("https://lceda.cn/"))
        self.assertTrue(captured["model_3d"].startswith("https://modules.lceda.cn/"))
        self.assertEqual(captured["api_v2"], "https://pro.lceda.cn")
        self.assertEqual(captured["referer"], "https://lceda.cn/")
        self.assertEqual(easyeda_api.API_ENDPOINT, orig_endpoint)
        self.assertEqual(easyeda_api.ENDPOINT_3D_MODEL, orig_3d)
        self.assertEqual(easyeda_api.API_BASE_V2, orig_v2)
        self.assertEqual(easyeda_api.EasyedaApi().headers["Referer"], orig_referer)
