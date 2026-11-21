import os
import re
import subprocess
import sys
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

from sexpdata import ExpectClosingBracket, ExpectNothing

from . import sexp
from .library import Library, library_parts
from .schematic import Schematic, parse_schematic
from .schematic_project import SheetPage
from .spec import DesignError


LCSC_FIELD = "LCSC Part"
LCSC_PATTERN = r"^C[0-9]+$"


def properties(tree: list) -> dict[str, str]:
    return {field[1]: field[2] for field in sexp.children(tree, "property") if len(field) >= 3}


@dataclass(frozen=True)
class ImportedPart:
    code: str
    mpn: str
    symbol_id: str
    footprint_id: str
    symbol: list
    symbol_path: Path
    footprint_path: Path
    footprint_geometry: Counter


class MaterialLibrary:
    def __init__(self, output: Path, library: Library):
        self.output = output
        self.library = library
        self.parts: dict[str, ImportedPart] = {}
        self.errors: dict[str, str] = {}

    def import_part(self, code: str) -> ImportedPart:
        if not re.fullmatch(LCSC_PATTERN, code):
            raise DesignError(f"无效的立创商城料号 {code!r}")
        if code in self.errors:
            raise DesignError(self.errors[code])
        if code not in self.parts:
            try:
                self.parts[code] = self.export_part(code)
            except (DesignError, OSError, ValueError, IndexError, TypeError, ExpectClosingBracket, ExpectNothing) as error:
                message = f"{code} 导入验证失败（见 reports/easyeda2kicad-{code}.log）：{error}"
                self.errors[code] = message
                raise DesignError(message) from error
        return self.parts[code]

    def export_part(self, code: str) -> ImportedPart:
        base = self.output / "libraries" / f"lcsc_{code}"
        base.parent.mkdir(exist_ok=True)
        log = self.output / "reports" / f"easyeda2kicad-{code}.log"
        command = [sys.executable, "-m", "easyeda2kicad", "--full", "--lcsc_id", code,
                   "--output", str(base), "--project-relative"]
        try:
            result = subprocess.run(command, cwd=self.output, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    timeout=120, check=False, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        except subprocess.TimeoutExpired as error:
            log.write_bytes(error.output or b"")
            raise DesignError("easyeda2kicad 执行超时") from error
        log.write_bytes(result.stdout)
        if result.returncode:
            raise DesignError(f"easyeda2kicad 退出码 {result.returncode}")
        symbol_path = base.with_suffix(".kicad_sym")
        symbols = [symbol for symbol in sexp.children(sexp.read(symbol_path), "symbol")
                   if properties(symbol).get(LCSC_FIELD) == code]
        if len(symbols) != 1:
            raise DesignError("符号库未包含唯一的对应立创商城料号")
        symbol = symbols[0]
        fields = properties(symbol)
        symbol_id = f"{base.name}:{symbol[1]}"
        library_parts(symbol_id)
        footprint_id = fields.get("Footprint", "")
        nickname, name = library_parts(footprint_id)
        footprint_path = base.with_suffix(".pretty") / f"{name}.kicad_mod"
        footprint = sexp.read(footprint_path)
        mpn = fields.get("MPN") or fields.get("Value")
        if nickname != base.name or properties(footprint).get(LCSC_FIELD) != code or not mpn:
            raise DesignError("导出符号、封装或型号与料号不一致")
        geometry = footprint_signature(self.library.read_footprint(footprint_path))
        return ImportedPart(code, mpn, symbol_id, footprint_id, symbol, symbol_path, footprint_path, geometry)

    def register(self, part: ImportedPart) -> None:
        nickname, _ = library_parts(part.symbol_id)
        self.library.symbol_paths[nickname] = part.symbol_path
        self.library.footprint_paths[nickname] = part.footprint_path.parent

    def embed(self, schematic: Schematic) -> Schematic:
        tree = sexp.parse(schematic.source)
        placements = sexp.children(tree, "symbol")
        used = {sexp.child(symbol, "lib_id")[1] for symbol in placements}
        imported = {part.symbol_id: part for part in self.parts.values() if part.symbol_id in used}
        if not imported:
            return schematic
        symbols = sexp.child(tree, "lib_symbols")
        symbols[:] = [symbols[0], *(symbol for symbol in symbols[1:] if symbol[1] not in imported)]
        for symbol_id, part in imported.items():
            definition = deepcopy(part.symbol)
            definition[1] = symbol_id
            for field in sexp.children(definition, "property"):
                if field_id := sexp.child(field, "id"):
                    field.remove(field_id)
                if (effects := sexp.child(field, "effects")) and sexp.Symbol("hide") in effects:
                    effects.remove(sexp.Symbol("hide"))
                    effects.append(sexp.node("hide", sexp.Symbol("yes")))
            symbols.append(definition)
        for symbol in placements:
            if (part := imported.get(sexp.child(symbol, "lib_id")[1])) and LCSC_FIELD not in properties(symbol):
                x, y = sexp.child(symbol, "at")[1:3]
                symbol.append(sexp.node("property", LCSC_FIELD, part.code, sexp.node("at", x, y, 0),
                                        sexp.node("effects", sexp.node("font", sexp.node("size", 1.27, 1.27)),
                                                  sexp.node("hide", sexp.Symbol("yes")))))
        return parse_schematic(sexp.dumps(tree))

    def audit(self, schematic: Schematic, page: SheetPage, project: str) -> list[dict]:
        tree = sexp.parse(schematic.source)
        embedded = {symbol[1]: symbol for symbol in sexp.children(sexp.child(tree, "lib_symbols"), "symbol")}
        results = []
        for placed in sexp.children(tree, "symbol"):
            fields = properties(placed)
            ref = instance_reference(placed, page, project) or fields.get("Reference", "?")
            symbol_id = sexp.child(placed, "lib_id")[1]
            footprint_id = fields.get("Footprint", "")
            definition = embedded.get(symbol_id, [])
            if (not footprint_id and symbol_id.startswith("power:") and ref.startswith(("#PWR", "#FLG"))
                    and sexp.child(definition, "power") is not None):
                continue
            code = fields.get(LCSC_FIELD, "")
            row = {"ref": ref, "lcsc_part": code, "symbol": symbol_id, "footprint": footprint_id}
            try:
                if not code:
                    raise DesignError(f"缺少 {LCSC_FIELD} 字段")
                if sum(field[1] == LCSC_FIELD for field in sexp.children(placed, "property")) != 1:
                    raise DesignError(f"{LCSC_FIELD} 字段重复")
                expected = self.import_part(code)
                self.verify_part(expected, symbol_id, footprint_id, definition, fields)
                row.update(mpn=expected.mpn, verdict="pass", import_log=f"reports/easyeda2kicad-{code}.log")
            except (DesignError, OSError, ValueError, IndexError, TypeError, ExpectClosingBracket, ExpectNothing) as error:
                row.update(verdict="unresolved", finding=str(error))
            results.append(row)
        return results

    def verify_part(self, part: ImportedPart, symbol_id: str, footprint_id: str, embedded: list,
                    placed_fields: dict[str, str]) -> None:
        symbol_lib, symbol_name = library_parts(symbol_id)
        footprint_lib, footprint_name = library_parts(footprint_id)
        _, expected_symbol = library_parts(part.symbol_id)
        _, expected_footprint = library_parts(part.footprint_id)
        if (symbol_name, footprint_name) != (expected_symbol, expected_footprint):
            raise DesignError(f"{part.code} 对应符号 {expected_symbol}、封装 {expected_footprint}")
        symbol_path = self.library.symbol_paths.get(symbol_lib)
        footprint_folder = self.library.footprint_paths.get(footprint_lib)
        if symbol_path is None or footprint_folder is None:
            raise DesignError("符号与封装必须通过工程库表引用 easyeda2kicad 导入库")
        library_symbol = next((symbol for symbol in sexp.children(sexp.read(symbol_path), "symbol")
                               if symbol[1] == symbol_name), [])
        pins = pin_signature(part.symbol)
        for definition in (library_symbol, embedded):
            if (properties(definition).get(LCSC_FIELD) != part.code or pin_signature(definition) != pins):
                raise DesignError(f"工程库或原理图中的符号引脚、来源与 {part.code} 的导入结果不一致")
        if properties(library_symbol).get("Footprint") != footprint_id:
            raise DesignError("库符号的封装引用与原理图分配不一致")
        if (mpn := placed_fields.get("MPN")) and mpn.casefold() != part.mpn.casefold():
            raise DesignError(f"原理图 MPN {mpn!r} 与立创商城型号 {part.mpn!r} 不一致")
        footprint = self.library.read_footprint(footprint_folder / f"{footprint_name}.kicad_mod")
        code = properties(footprint).get(LCSC_FIELD)
        if code and code != part.code:
            raise DesignError(f"封装记录的立创商城料号为 {code}")
        if footprint_signature(footprint) != part.footprint_geometry:
            raise DesignError(f"封装的图形或焊盘与 {part.code} 的导入结果不一致")


def instance_reference(symbol: list, page: SheetPage, project: str) -> str:
    instances = sexp.child(symbol, "instances") or []
    projects = sexp.children(instances, "project")
    projects.sort(key=lambda entry: entry[1] != project)
    for entry in projects:
        for path in sexp.children(entry, "path"):
            if path[1] == page.instance_path and (reference := sexp.child(path, "reference")):
                return reference[1]
    return ""


def pin_signature(symbol: list) -> Counter:
    return Counter((tuple(unit[1].rsplit("_", 2)[-2:]), *pin[1:3], *sexp.child(pin, "at")[1:],
                    *(sexp.child(pin, key)[1] for key in ("length", "name", "number")))
                   for unit in sexp.children(symbol, "symbol") for pin in sexp.children(unit, "pin"))


def footprint_signature(footprint: list) -> Counter:
    metadata = {"version", "generator", "generator_version", "descr", "tags", "property", "fp_text", "model",
                "uuid", "tstamp"}

    def without_ids(item):
        if not isinstance(item, list):
            return item
        return tuple(without_ids(value) for value in item
                     if not isinstance(value, list) or not value or str(value[0]) not in {"uuid", "tstamp"})

    return Counter(without_ids(item) for item in footprint[2:]
                   if isinstance(item, list) and item and str(item[0]) not in metadata)
