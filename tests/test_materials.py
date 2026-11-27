import subprocess
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from eda_agent import sexp
from eda_agent.library import Library
from eda_agent.materials import (ImportedPart, MaterialLibrary, STM32F103C8_PIN_NAMES, VERIFIED_PINOUTS,
                                 revise_stm32f103c8_library, revise_two_terminal_resistor, revise_verified_pinout)
from eda_agent.schematic import blank_schematic, parse_schematic
from eda_agent.spec import DesignError, MaterialSourceUnavailable


def pin(number: int, name: str, electrical_type: str = "unspecified") -> list:
    return sexp.node("pin", sexp.Symbol(electrical_type), sexp.Symbol("line"),
                     sexp.node("at", -5.08, number * 2.54, 0), sexp.node("length", 2.54),
                     sexp.node("name", name), sexp.node("number", str(number)))


class MaterialTests(unittest.TestCase):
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
                    '(property "Value" "part") (property "Footprint" "lcsc_C1234:pkg")))'))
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
                *(result(b"[Errno 11001] getaddrinfo failed") for _ in range(5)),
                result(b"HTTP Error 403: Forbidden"), result(b"HTTP Error 404: Not Found"),
            ]) as download, patch("eda_agent.materials.sleep") as backoff):
                with self.assertRaisesRegex(MaterialSourceUnavailable, "C22810.*5 次"):
                    materials.import_part("C22810")
                self.assertEqual(download.call_count, 5)
                self.assertEqual([int(call.args[0]) for call in backoff.call_args_list], [2, 5, 10, 20])
                self.assertNotIn("C22810", materials.errors)
                with self.assertRaisesRegex(MaterialSourceUnavailable, "C22810.*403"):
                    materials.import_part("C22810")
                self.assertEqual(download.call_count, 6)
                self.assertNotIn("C22810", materials.errors)
                with self.assertRaises(DesignError) as error:
                    materials.import_part("C22810")
                self.assertNotIsInstance(error.exception, MaterialSourceUnavailable)
                self.assertEqual(download.call_count, 7)
                with self.assertRaises(DesignError):
                    materials.import_part("C22810")
                self.assertEqual(download.call_count, 7)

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
