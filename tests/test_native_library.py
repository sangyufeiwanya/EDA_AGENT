"""Shared KiCad library regression tests; all supplier exports use local fixtures."""
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from eda_agent import public_parts, sexp
from eda_agent.library import Library
from eda_agent.materials import MaterialLibrary
from eda_agent.spec import DesignError, MaterialSourceUnavailable

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/stm32"
CODE = "C1234"
PACKAGE = "R_0603_1608Metric"


def supplier_export(*, identity=None, mpn="TEST-R0603", missing_model=False):
    """Return a subprocess replacement writing actual KiCad syntax for the requested part."""
    def export(args, *, cwd, **kwargs):
        code = args[args.index("--lcsc_id") + 1]
        base = Path(args[args.index("--output") + 1])
        symbol = next(item for item in sexp.children(
            sexp.child(sexp.read(EXAMPLE / "stm32f103_minimal.kicad_sch"), "lib_symbols"), "symbol"
        ) if item[1] == "Device:R")
        symbol[1] = "R"
        for field in sexp.children(symbol, "property"):
            if field[1] == "Footprint":
                field[2] = f"lcsc_{code}:{PACKAGE}"
        symbol.extend([sexp.node("property", "LCSC Part", identity or code),
                       sexp.node("property", "MPN", mpn)])
        sexp.write(base.with_suffix(".kicad_sym"), sexp.node(
            "kicad_symbol_lib", sexp.node("version", 20251024), sexp.node("generator", "test"), symbol))
        footprint = sexp.read(EXAMPLE / "libraries/Resistor_SMD.pretty" / f"{PACKAGE}.kicad_mod")
        footprint.append(sexp.node("property", "LCSC Part", identity or code))
        model = sexp.child(footprint, "model")
        if "--full" in args:
            models = base.with_suffix(".3dshapes")
            models.mkdir(exist_ok=True)
            filename = f"{PACKAGE}.step"
            if not missing_model:
                (models / filename).write_bytes(b"ISO-10303-21;\nEND-ISO-10303-21;\n")
            model[1] = "${KIPRJMOD}/" + (models / filename).relative_to(cwd).as_posix()
        else:
            footprint.remove(model)
        pretty = base.with_suffix(".pretty")
        pretty.mkdir(exist_ok=True)
        sexp.write(pretty / f"{PACKAGE}.kicad_mod", footprint)
        return subprocess.CompletedProcess(args, 0, b"fixture export")
    return export


class NativeLibraryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.public = self.root / "shared"
        environment = patch.dict(os.environ, {"EDA_LCSC_CACHE": ""})
        environment.start()
        self.addCleanup(environment.stop)

    def project(self, name, *, include_3d=False):
        folder = self.root / name
        (folder / "reports").mkdir(parents=True)
        return MaterialLibrary(folder, Library(self.root, None), include_3d=include_3d, public_dir=self.public)

    def test_legacy_json_migrates_to_native_without_network(self):
        project = self.project("legacy")
        cache = self.root / "old-cache"
        cache.mkdir()
        base = cache / f"lcsc_{CODE}"
        supplier_export()(["--lcsc_id", CODE, "--output", str(base)], cwd=cache)
        sym = base.with_suffix(".kicad_sym").read_text(encoding="utf-8")
        fp, = base.with_suffix(".pretty").glob("*.kicad_mod")
        footprint = fp.read_text(encoding="utf-8")
        record = {"lcsc_part": CODE, "symbol": sym, "footprint": footprint, "footprint_file": fp.name,
                  "symbol_sha256": hashlib.sha256(sym.encode()).hexdigest(),
                  "footprint_sha256": hashlib.sha256(footprint.encode()).hexdigest()}
        (cache / f"{CODE}.json").write_text(json.dumps(record), encoding="utf-8")
        project.cache_dir = cache
        with patch("eda_agent.materials.subprocess.run", side_effect=AssertionError("offline")):
            old = project.import_part(CODE)
            reused = self.project("after-migration").import_part(CODE)
        self.assertEqual(old.footprint_geometry, reused.footprint_geometry)
        self.assertTrue((self.public / CODE / "schematic").is_file())

    def test_second_project_reuses_only_exact_code_with_its_own_source_files(self):
        first = self.project("first")
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export()) as remote:
            original = first.import_part(CODE)
            remote.assert_called_once()
        shared_symbol, = (self.public / CODE).glob(f"*/lcsc_{CODE}.kicad_sym")
        shared_footprint = shared_symbol.parent / f"lcsc_{CODE}.pretty" / f"{PACKAGE}.kicad_mod"
        self.assertTrue(shared_footprint.is_file())

        second = self.project("second")
        with patch("eda_agent.materials.subprocess.run", side_effect=AssertionError("supplier is offline")):
            reused = second.import_part(CODE)
        self.assertEqual(reused.symbol_path.read_bytes(), original.symbol_path.read_bytes())
        self.assertEqual(reused.footprint_path.read_bytes(), original.footprint_path.read_bytes())
        self.assertTrue(reused.symbol_path.is_relative_to(second.output))
        self.assertTrue(reused.footprint_path.is_relative_to(second.output))
        self.assertNotEqual(reused.symbol_path, original.symbol_path)

        second.register(reused)
        second.library.write_symbol_table(second.output, (reused.symbol_id,))
        second.library.write_footprint_references(second.output, (reused.footprint_id,))
        for filename in ("sym-lib-table", "fp-lib-table"):
            table = (second.output / filename).read_text(encoding="utf-8")
            self.assertIn("${KIPRJMOD}/libraries/", table)
            self.assertNotIn(str(self.public), table)
        original.symbol_path.write_text("changed only inside first project", encoding="utf-8")
        self.assertNotEqual(shared_symbol.read_bytes(), original.symbol_path.read_bytes())
        self.assertNotEqual(reused.symbol_path.read_bytes(), original.symbol_path.read_bytes())

        def offline(args, **kwargs):
            self.assertEqual(args[args.index("--lcsc_id") + 1], "C1235")
            return subprocess.CompletedProcess(args, 1, b"HTTP Error 403: Forbidden")
        with patch("eda_agent.materials.subprocess.run", side_effect=offline) as remote:
            with self.assertRaises(MaterialSourceUnavailable):
                self.project("different-part").import_part("C1235")
            remote.assert_called_once()
        self.assertFalse(list((self.public / "C1235").glob("**/*.kicad_sym")))

    def test_wrong_identity_or_failed_electrical_validation_is_not_published(self):
        for index, (requested, identity) in enumerate(((CODE, "C1235"), ("C8734", None))):
            with self.subTest(requested=requested):
                with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export(identity=identity)):
                    with self.assertRaises(DesignError):
                        self.project(f"wrong-{index}").import_part(requested)
                self.assertFalse(list((self.public / requested).glob("**/*.kicad_sym")))

    def test_corrupt_native_snapshot_requires_a_validated_refill(self):
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export()):
            self.project("seed").import_part(CODE)
        shared_symbol, = (self.public / CODE).glob(f"*/lcsc_{CODE}.kicad_sym")
        shared_symbol.write_bytes(shared_symbol.read_bytes() + b"\n")  # Parseable, but no longer verified.
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export()) as remote:
            self.assertEqual(self.project("refill").import_part(CODE).mpn, "TEST-R0603")
            remote.assert_called_once()
        with patch("eda_agent.materials.subprocess.run", side_effect=AssertionError("supplier is offline")):
            self.assertEqual(self.project("reused-refill").import_part(CODE).mpn, "TEST-R0603")

    def test_schematic_hit_cannot_satisfy_first_full_import(self):
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export()) as remote:
            self.project("schematic").import_part(CODE)
            self.assertNotIn("--full", remote.call_args.args[0])
            self.project("full", include_3d=True).import_part(CODE)
            self.assertEqual(remote.call_count, 2)
            self.assertIn("--full", remote.call_args.args[0])

        full_copy = self.project("full-copy", include_3d=True)
        with patch("eda_agent.materials.subprocess.run", side_effect=AssertionError("supplier is offline")):
            part = full_copy.import_part(CODE)
            self.project("schematic-copy").import_part(CODE)
        model = sexp.child(sexp.read(part.footprint_path), "model")[1]
        self.assertTrue(model.startswith("${KIPRJMOD}/"), model)
        self.assertTrue((full_copy.output / model.removeprefix("${KIPRJMOD}/")).is_file())

    def test_incomplete_full_export_cannot_override_valid_schematic_snapshot(self):
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export()):
            self.project("schematic").import_part(CODE)
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export(missing_model=True)):
            with self.assertRaises(DesignError):
                self.project("bad-full", include_3d=True).import_part(CODE)
        self.assertFalse((self.public / CODE / "full").exists())
        with patch("eda_agent.materials.subprocess.run", side_effect=AssertionError("supplier is offline")):
            self.assertEqual(self.project("another-schematic").import_part(CODE).mpn, "TEST-R0603")

    def test_simultaneous_imports_publish_complete_snapshots(self):
        pending = Barrier(2)
        real_publish = public_parts.publish
        clients = [self.project("one"), self.project("two")]

        def synchronized_publish(*args, **kwargs):
            pending.wait(timeout=8)
            return real_publish(*args, **kwargs)

        with (
            ThreadPoolExecutor(max_workers=2) as pool,
            patch("eda_agent.materials.subprocess.run", side_effect=supplier_export()) as remote,
            patch.object(public_parts, "publish", side_effect=synchronized_publish),
        ):
            parts = list(pool.map(lambda client: client.import_part(CODE), clients))
            self.assertEqual(remote.call_count, 2)
        self.assertEqual({part.mpn for part in parts}, {"TEST-R0603"})
        with patch("eda_agent.materials.subprocess.run", side_effect=AssertionError("supplier is offline")):
            part = self.project("offline-after-race").import_part(CODE)
        self.assertEqual(part.footprint_path.read_bytes(), parts[0].footprint_path.read_bytes())

    @unittest.skipUnless(shutil.which("kicad-cli"), "native KiCad CLI is not installed")
    def test_kicad_can_open_shared_native_symbol_and_footprint(self):
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export()):
            self.project("native").import_part(CODE)
        symbol, = (self.public / CODE).glob(f"*/lcsc_{CODE}.kicad_sym")
        plots = self.root / "plots"
        plots.mkdir()
        for command, args, filename in (
            ("sym", ["--symbol", "R", str(symbol)], "R*.svg"),
            ("fp", ["--footprint", PACKAGE, str(symbol.parent / f"lcsc_{CODE}.pretty")], f"{PACKAGE}*.svg"),
        ):
            with self.subTest(command=command):
                result = subprocess.run(
                    ["kicad-cli", command, "export", "svg", "-o", str(plots), *args],
                    capture_output=True, text=True, timeout=45,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertTrue(list(plots.glob(filename)), result.stdout + result.stderr)
