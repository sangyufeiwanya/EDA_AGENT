"""Replay EasyEDA's non-portable 2.54-2*10 key using a synthetic 20-pin export."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from easyeda2kicad.kicad.parameters_kicad_symbol import KiPinStyle, KiPinType, KiSymbol, KiSymbolInfo, KiSymbolPin

from eda_agent import public_parts, sexp
from eda_agent.kicad import KiCad
from eda_agent.library import Library, library_parts
from eda_agent.materials import MaterialLibrary, pin_signature, properties
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.spec import DesignError
from eda_agent.workflow import RunInputs
from eda_agent.workflow_checkpoints import capture_state, restore_state

CODE, MPN = "C5116480", "2.54-2*10"
PACKAGE = "HDR-TH_20P-P2.54-V-M-R2-C10-S2.54"
ID = f"lcsc_{CODE}:LCSC_{CODE}"


def export_header(base, *, kind=KiPinType.passive):
    info = KiSymbolInfo(MPN, "H", f"lcsc_{CODE}:{PACKAGE}", "ZHOURI",
                        f"https://www.lcsc.com/datasheet/{CODE}.pdf", CODE, mpn=MPN)
    pins = [KiSymbolPin(str(i), str(i), KiPinStyle.line, 2.54, kind, 0, 0, 2.54*i) for i in range(1, 21)]
    content = KiSymbol(info, pins).export(version=20211014)
    sym = base.with_suffix(".kicad_sym")
    sym.write_text(f"(kicad_symbol_lib (version 20211014) (generator test){content})", encoding="utf-8")
    fp = base.with_suffix(".pretty") / f"{PACKAGE}.kicad_mod"
    fp.parent.mkdir(exist_ok=True)
    sexp.write(fp, sexp.node("footprint", PACKAGE, sexp.node("property", "LCSC Part", CODE), *(
        sexp.node("pad", str(i), sexp.Symbol("thru_hole"), sexp.Symbol("circle"),
                  sexp.node("at", (i-1) % 2 * 2.54, (i-1) // 2 * 2.54), sexp.node("drill", 1))
        for i in range(1, 21))))
    return sym, fp


class PortableSymbolTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.public = self.root / "public"
        self.enterContext(patch.dict(os.environ, {"EDA_KICAD_PARTS_DIR": str(self.public), "EDA_LCSC_CACHE": ""}))

    def project(self, name):
        out = self.root / name
        project = stage_schematic_project("demo", out, None)
        (out / "reports").mkdir()
        return project, MaterialLibrary(out, Library(self.root, None), include_3d=False)

    def test_prior_failed_export_overwritten_then_public_library_and_checkpoint_restore(self):
        project, materials = self.project("first")
        base = project.output / "libraries" / f"lcsc_{CODE}"
        base.parent.mkdir(exist_ok=True)
        source, _ = export_header(base)
        raw = source.read_bytes()
        with self.assertRaises(DesignError):
            library_parts(f"lcsc_{CODE}:{MPN}")

        def supplier(args, **kw):
            self.assertIn("--overwrite", args)
            export_header(base)
            return subprocess.CompletedProcess(args, 0, b"ok")

        with patch("eda_agent.materials.subprocess.run", side_effect=supplier) as remote:
            part = materials.import_part(CODE)
            remote.assert_called_once()
        self.assertEqual((part.symbol_id, part.mpn, part.footprint_id), (ID, MPN, f"lcsc_{CODE}:{PACKAGE}"))
        self.assertEqual(properties(part.symbol), properties(sexp.child(sexp.parse(raw.decode()), "symbol")))
        self.assertEqual(pin_signature(part.symbol), pin_signature(sexp.child(sexp.parse(raw.decode()), "symbol")))
        self.assertEqual(sexp.child(part.symbol, "symbol")[1], f"LCSC_{CODE}_0_1")
        report = json.loads((project.output / part.revision_report).read_text(encoding="utf-8"))
        self.assertEqual((project.output / report["raw_symbol"]).read_bytes(), raw)
        self.assertIn(MPN, report["changes"][0])
        self.assertEqual(public_parts.catalog(self.public), {CODE: MPN})

        other, second = self.project("second")
        with patch("eda_agent.materials.subprocess.run", side_effect=AssertionError("offline")):
            copy = second.import_part(CODE)
        self.assertEqual(copy.symbol, part.symbol)
        second.register(copy)
        inputs = RunInputs("demo", other.output, task="fixture", schematic_only=True)
        saved = capture_state(dict(inputs=inputs, project_initialized=True, schematic_project=other,
                                   snapshot=other.snapshot(), library=second.library, materials=second))
        with (patch("eda_agent.workflow_checkpoints.configured_agents", return_value={}),
              patch("eda_agent.workflow_checkpoints.find_tools", return_value=(Path(sys.executable), self.root))):
            recovered = restore_state(saved, inputs)["materials"]
        restored = recovered.import_part(CODE)
        self.assertEqual((restored.symbol_id, restored.mpn), (ID, MPN))
        recovered.verify_part(restored, ID, restored.footprint_id, restored.symbol, {"MPN": MPN})

    def test_wrong_unit_or_unsafe_footprint_stays_rejected(self):
        for issue in ("unit", "footprint", "identity"):
            project, materials = self.project(issue)

            def supplier(args, **kwargs):
                sym, fp = export_header(Path(args[args.index("--output") + 1]))
                tree = sexp.read(sym)
                symbol = sexp.child(tree, "symbol")
                if issue == "unit":
                    sexp.child(symbol, "symbol")[1] = "unrelated_0_1"
                elif issue == "footprint":
                    next(p for p in sexp.children(symbol, "property") if p[1] == "Footprint")[2] = "lcsc_C5116480:../bad"
                else:
                    sexp.write(fp, sexp.node("footprint", PACKAGE, sexp.node("property", "LCSC Part", "C12")))
                sexp.write(sym, tree)
                return subprocess.CompletedProcess(args, 0, b"ok")

            with self.subTest(issue=issue), patch("eda_agent.materials.subprocess.run", side_effect=supplier):
                with self.assertRaises(DesignError):
                    materials.import_part(CODE)
                self.assertFalse((self.public / CODE).exists())

    @unittest.skipUnless(shutil.which("kicad-cli"), "native KiCad CLI is not installed")
    def test_offline_seed_upgrades_in_real_kicad_preserving_exact_properties_and_pin_revision(self):
        project, materials = self.project("seed")
        cache = self.root / "cache"
        cache.mkdir()
        sym, fp = export_header(cache / f"lcsc_{CODE}", kind=KiPinType._input)
        record = {"lcsc_part": CODE, "footprint_file": fp.name}
        for field, path in (("symbol", sym), ("footprint", fp)):
            record[field] = path.read_text(encoding="utf-8")
            record[field + "_sha256"] = hashlib.sha256(record[field].encode()).hexdigest()
        (cache / f"{CODE}.json").write_text(json.dumps(record), encoding="utf-8")
        materials.cache_dir = cache
        cli = KiCad(Path(shutil.which("kicad-cli")), project.output, self.root)
        materials.library.kicad = cli
        part = materials.import_part(CODE)
        self.assertEqual((part.symbol_id, part.mpn), (ID, MPN))
        self.assertEqual(properties(part.symbol)["Value"], MPN)
        self.assertEqual({str(pin[1]) for pin in pin_signature(part.symbol)}, {"passive"})
        self.assertEqual(sum(pin_signature(part.symbol).values()), 20)
        self.assertTrue((project.output / "reports" / f"symbol-upgrade-{CODE}.log").exists())
        plots = project.output / "plots"
        plots.mkdir()
        cli.run("plot", ["sym", "export", "svg", "-o", str(plots), "--symbol", f"LCSC_{CODE}", str(part.symbol_path)])
        self.assertTrue(list(plots.glob(f"LCSC_{CODE}*.svg")))
