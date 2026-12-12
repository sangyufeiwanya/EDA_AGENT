"""Project-only TPS63700 switch role; the rail workflow proves the circuit separately."""

import re
from collections import Counter
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from . import sexp
from .materials import ImportedPart, LCSC_FIELD, MaterialLibrary, footprint_signature, properties
from .spec import DesignError


CODE, MPN = "C54792", "TPS63700DRCR"
FOOTPRINT = "VSON-10_L3.0-W3.0-P0.50-TL-EP"
# TI SLVS530D §5, DRC top view. PP denotes the exposed land in this exact import.
NAMES = ("COMP", "GND", "VIN", "EN", "IN", "SW", "PS_GND", "OUT", "FB", "VREF", "PP")
ORIGINAL = ("unspecified", "power_in", "power_in", "unspecified", "power_in", "power_in",
            "power_in", "unspecified", "unspecified", "output", "power_in")
SOURCE = "https://www.ti.com/lit/ds/symlink/tps63700.pdf#page=3"


def reviewed_switch(materials: MaterialLibrary, folder: Path, audit: dict) -> ImportedPart:
    """Register one new symbol in the caller's private staging library, never in the shared cache."""
    part = materials.parts.get(CODE)
    output = materials.output
    if (not part or (part.code, part.mpn, part.footprint_id) != (CODE, MPN, f"lcsc_{CODE}:{FOOTPRINT}")
            or part.footprint_path.name != f"{FOOTPRINT}.kicad_mod"):
        raise DesignError("C54792 的完整型号或 DRC 封装不符，不能修订 SW")
    target = folder / f"lcsc_{CODE}.kicad_sym"
    if (not re.fullmatch(r"rail-revision-[0-9]+", folder.name) or folder.parent != output / "reports"
            or any(p.is_symlink() or not p.resolve().is_relative_to(output.resolve())
                   for p in (folder, target, part.symbol_path, part.footprint_path))
            or target.exists() or "switch_symbol" in audit):
        raise DesignError("C54792 只能在本次负轨核验目录新建独立符号，不允许覆盖原件或既有证据")

    raw = part.symbol_path.read_bytes()
    library = sexp.parse(raw.decode("utf-8-sig"))
    symbols = sexp.children(library, "symbol")
    if len(symbols) != 1 or symbols[0] != part.symbol:
        raise DesignError("C54792 原始工程库与导入符号不一致")
    symbol = symbols[0]  # Parsed from bytes; never mutate the original ImportedPart.
    fields = properties(symbol)
    footprint = materials.library.read_footprint(part.footprint_path)
    pads = sexp.children(footprint, "pad")
    numbers = Counter(map(str, range(1, 12)))
    if (symbol[1] != "TPS63700" or fields.get(LCSC_FIELD) != CODE or fields.get("MPN") != MPN
            or fields.get("Footprint") != part.footprint_id or part.symbol_id != f"lcsc_{CODE}:{symbol[1]}"
            or properties(sexp.read(part.footprint_path)).get(LCSC_FIELD) != CODE
            or footprint_signature(footprint) != part.footprint_geometry
            or Counter(str(p[1]) for p in pads) != numbers or any(str(p[2]) != "smd" for p in pads)):
        raise DesignError("C54792 工程库身份、封装几何或 1–11 焊盘不匹配")

    pins = [p for unit in [symbol, *sexp.children(symbol, "symbol")] for p in sexp.children(unit, "pin")]
    if (len(pins) != 11 or any(len(sexp.children(p, field)) != 1 for p in pins for field in ("name", "number"))
            or Counter(sexp.child(p, "number")[1] for p in pins) != numbers):
        raise DesignError("C54792 须逐一核实 1–10 脚及 11 号裸露焊盘")
    by_number = {sexp.child(p, "number")[1]: p for p in pins}
    for i, (name, role) in enumerate(zip(NAMES, ORIGINAL, strict=True), 1):
        pin = by_number[str(i)]
        if (sexp.child(pin, "name")[1], str(pin[1])) != (name, role):
            raise DesignError(f"C54792 第 {i} 脚与原始 {name} / {role} 证据不符，不能套用修订")

    # SW drives the switching node. OUT (8) is a sense input, not the output driver.
    by_number["6"][1] = sexp.Symbol("power_out")
    reviewed = sexp.dumps(library).encode("utf-8")
    if sexp.parse(reviewed.decode()) != library or part.symbol_path.read_bytes() != raw:
        raise DesignError("C54792 原始符号或修订副本在核验过程中改变")
    report = (folder / "audit.json").relative_to(output).as_posix()
    corrected = replace(part, symbol=symbol, symbol_path=target, revision_report=report)
    revision = dict(lcsc_part=CODE, mpn=MPN, source=SOURCE, reference="TI SLVS530D §5 DRC, p.3",
                    pin="6", function="SW", before="power_in", after="power_out",
                    note="仅修正开关驱动输出类型；8 脚 OUT 为检测输入，未添加电源标志或修改连线。",
                    original=part.symbol_path.relative_to(output).as_posix(), original_sha256=sha256(raw).hexdigest(),
                    previous_revision=part.revision_report, reviewed=target.relative_to(output).as_posix(),
                    reviewed_sha256=sha256(reviewed).hexdigest(), footprint=part.footprint_path.relative_to(output).as_posix(),
                    footprint_sha256=sha256(part.footprint_path.read_bytes()).hexdigest())
    folder.mkdir(parents=True, exist_ok=True)
    with target.open("xb") as stream:
        stream.write(reviewed)
    # Detach shallow-copied mappings before registration. The caller owns the private Library.
    materials.parts = {**materials.parts, CODE: corrected}
    materials.library.symbol_paths = dict(materials.library.symbol_paths)
    materials.library.footprint_paths = dict(materials.library.footprint_paths)
    materials.register(corrected)
    audit["switch_symbol"] = revision
    return corrected
