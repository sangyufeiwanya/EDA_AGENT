"""Evidence for removable parts. Never register a supplier's placeholder as a PCB footprint."""

import json
from dataclasses import asdict, dataclass
from hashlib import sha256
from math import dist
from pathlib import Path
from typing import Annotated

from pydantic import Field, ValidationError
from sexpdata import ExpectClosingBracket, ExpectNothing

from . import sexp, sourcing
from .materials import LCSC_FIELD, LCSC_PATTERN, MaterialLibrary, non_soldered_labels, pin_signature, properties
from .schematic_ai import PartEvidence, Text
from .schematic_blocks import Block, concrete_net
from .schematic_drawing import CompactDrawing, DrawingRecord
from .spec import DesignError


REPORT = "reports/assembly-accessories.json"
Ref = Annotated[str, Field(pattern=r"^[A-Za-z]+[1-9][0-9]*$", max_length=32)]


@dataclass(frozen=True)
class Shunt:
    """Reviewed ordering identity and mechanical pairing, not a user-controlled alias."""
    mpn: str
    source_mpn: str
    datasheet: str
    ratings: str
    header_code: str
    header_mpn: str
    header_datasheet: str
    pitch_mm: float
    footprint: str = "FL_001"


# LCSC C5305 and C49257: manufacturer dimension drawings, page 1 of each.
SHUNTS = {
    "C5305": Shunt(
        "2.54", "2.54短路帽开口",
        "https://datasheet.lcsc.com/datasheet/pdf/470ca915a7f249e69970377998dbd9bf.pdf?productCode=C5305",
        "BOOMELE 开口短路帽，1×2，2.54 mm，额定 3 A；配套直排针 1×3，方针 0.64 mm，插合端长 6 mm。",
        "C49257", "2.54-1*3P",
        "https://datasheet.lcsc.com/datasheet/pdf/d52c83a07830c4e9e9a614accc55f5cd.pdf?productCode=C49257", 2.54),
}
# Separate electrical profile: removable 120 Ω bus termination, not an arbitrary switch.
TERMINATOR = ("C114640", "RC0603FR-07120RL")
ASSEMBLY = ("非焊接附件，不画符号、不装焊盘、不永久短接。排针 1 脚接 line1，3 脚接 line3，"
            "2 脚只接 120 Ω 电阻的一端，电阻另一端接 3 脚。仅总线末端按需将跳帽插在 1–2 启用终端；"
            "2–3 停放时终端断开。出厂位置须按实际总线拓扑确认。")


class Mount(DrawingRecord):
    ref: Ref
    header: Ref
    resistor: Ref
    line1: Text
    line3: Text


class MaterialAccessory(DrawingRecord):
    block: str = Field(pattern=r"^[a-z][a-z0-9_]{0,24}$")
    lcsc_part: str = Field(pattern=LCSC_PATTERN, max_length=32)
    mpn: Text
    mounts: list[Mount] = Field(min_length=1, max_length=32)


def bind_accessory(saved: dict, proposal: dict, task: str = "") -> None:
    """Bind exactly one active failed candidate, before the authenticated retry starts."""
    try:
        item = MaterialAccessory.model_validate(proposal)
    except ValidationError as error:
        raise DesignError("附件安装关系无效：" + error.errors(include_input=False)[0]["msg"]) from error
    shunt = SHUNTS.get(item.lcsc_part)
    if not shunt or item.mpn != shunt.mpn:
        raise DesignError("未复核的附件料号、型号或机械配对")
    refs = [m.ref for m in item.mounts]
    headers, resistors = [m.header for m in item.mounts], [m.resistor for m in item.mounts]
    record, gap = sourcing._retry_gap(saved, item.block, item.mpn, refs)
    evidence = saved.get("schematic_design", {}).get("materials", {})
    if (not sourcing._refs(refs + headers + resistors) or gap.get("kind") != "other" or gap.get("substitution")
            or gap.get("candidate_code") != item.lcsc_part or gap.get("mpn") != item.mpn
            or sourcing._refs(gap.get("candidate_refs", [])) != frozenset(refs)
            or item.lcsc_part in evidence or item.lcsc_part in record.get("codes", [])
            or item.lcsc_part in gap.get("already_accepted", []) or record.get("pending_accessory")
            or any(set(refs) & sourcing._slot(other) for other in record["pending_materials"] if other is not gap)):
        raise DesignError("附件必须唯一对应原始失败候选的完整位号、料号和型号")
    block = next((b for b in saved["block_plan"]["blocks"] if b["id"] == item.block), None)
    lines = [name for m in item.mounts for name in (m.line1, m.line3)]
    if (not block or not set(lines) <= set(block["shared"]) or len(lines) != len(set(lines))
            or any(set(refs + headers + resistors) & {old["ref"], old["header"], old["resistor"]}
                   for a in record.get("material_accessories", []) for old in a["mounts"])):
        raise DesignError("每个附件必须绑定独立且已声明的两条线路和未占用的安装位")
    for code, required in [(shunt.header_code, headers), (TERMINATOR[0], resistors)]:
        if code not in record.get("codes", []) or not set(required) <= sourcing._refs(evidence.get(code, {}).get("refs", [])):
            raise DesignError(f"本块缺少已核验的安装器件 {code} 或指定的位号")
    template = Block.model_validate(block)
    routes = [{name: concrete_net(name, template, i) for name in lines} for i in range(template.copies)]
    record["pending_accessory"] = {**item.model_dump(), "original_requirement": gap["requirement"],
                                   "line_expansion": routes}


def _supplier_evidence(materials: MaterialLibrary, code: str, profile: Shunt) -> dict:
    base = materials.output / "libraries" / f"lcsc_{code}"
    sym_path = base.with_suffix(".kicad_sym")
    fp_path = base.with_suffix(".pretty") / (profile.footprint + ".kicad_mod")
    symbol, = sexp.children(sexp.read(sym_path), "symbol")
    fp = sexp.read(fp_path)  # Read the raw legacy record, never run a PCB upgrade on it.
    fields = properties(symbol)
    pad, = sexp.children(fp, "pad")
    for tree, keys in ((symbol, (LCSC_FIELD, "MPN", "Footprint")), (fp, (LCSC_FIELD,))):
        if any(sum(field[1] == name for field in sexp.children(tree, "property")) != 1 for name in keys):
            raise DesignError(f"{code} 供应商原始附件身份缺失或重复")
    if (code in materials.parts or base.name in materials.library.symbol_paths
            or base.name in materials.library.footprint_paths or fields.get(LCSC_FIELD) != code
            or fields.get("MPN") != profile.source_mpn or fields.get("Footprint") != f"{base.name}:{profile.footprint}"
            or str(fp[0]) not in {"module", "footprint"}
            or str(fp[1]) not in {profile.footprint, f"easyeda2kicad:{profile.footprint}"}
            or properties(fp).get(LCSC_FIELD) != code
            or str(pad[2]) != "smd" or len(non_soldered_labels(fp)) != 2):
        raise DesignError(f"{code} 未通过供应商非焊接附件的原始符号和占位封装检查")
    return {path.relative_to(materials.output).as_posix(): sha256(path.read_bytes()).hexdigest()
            for path in (sym_path, fp_path)}


def _installed(materials: MaterialLibrary, evidence: dict, code: str, mpn: str, count: int):
    item = PartEvidence.model_validate(evidence[code])
    part = materials.parts[code]
    if (item.lcsc_part != code or part.code != code or not part.matches_mpn(mpn)
            or not part.matches_mpn(item.mpn) or
            sorted(pin[-1] for pin in pin_signature(part.symbol).elements()) != [str(i + 1) for i in range(count)]):
        raise DesignError(f"安装器件 {code} 的料号、型号、引脚数或证据不符")
    materials.verify_part(part, part.symbol_id, part.footprint_id, part.symbol, properties(part.symbol))
    pads = sexp.children(materials.library.read_footprint(part.footprint_path), "pad")
    if sorted(str(p[1]) for p in pads) != [str(i + 1) for i in range(count)]:
        raise DesignError(f"安装器件 {code} 的实物焊盘与引脚不符")
    return sorted(pads, key=lambda p: str(p[1]))


def complete_accessory(record: dict, context: dict, claim: dict, materials: MaterialLibrary, attempt: int) -> None:
    """No mounted part is created; retain source witnesses separately from schematic materials."""
    code = claim["lcsc_part"]
    profile = SHUNTS[code]
    try:
        source = _supplier_evidence(materials, code, profile)
        evidence = context["verified_parts"]
        pads = _installed(materials, evidence, profile.header_code, profile.header_mpn, 3)
        _installed(materials, evidence, *TERMINATOR, 2)
        coords = [sexp.child(p, "at")[1:3] for p in pads]
        if (any(str(p[2]) != "thru_hole" for p in pads)
                or any(abs(dist(coords[a], coords[b]) - (b - a) * profile.pitch_mm) > 0.01
                       for a, b in ((0, 1), (1, 2), (0, 2)))):
            raise DesignError(f"{profile.header_code} 的实际焊盘不是已核验的 1×3 等间距通孔排针")
        pending = record["pending_materials"]
        index, = [i for i, gap in enumerate(pending) if gap.get("candidate_code") == code
                  and gap["mpn"] == claim["mpn"] and gap["requirement"] == claim["original_requirement"]
                  and sourcing._slot(gap) == {m["ref"] for m in claim["mounts"]}]
    except (OSError, KeyError, TypeError, IndexError, ValueError, AssertionError, ExpectClosingBracket, ExpectNothing) as error:
        raise DesignError(f"{code} 附件来源或已核验的安装器件不完整：{error}") from error
    sourcing.clear_findings(record, context, {claim["original_requirement"],
                              f"缺件 {index + 1} 未收到对应的新增或修正物料证据：{claim['mpn']}"})
    record["pending_materials"] = pending[:index] + pending[index + 1:]
    item = {**claim, "attempt": attempt, "source_sha256": source, "profile": asdict(profile),
            "resistor_code": TERMINATOR[0], "assembly": ASSEMBLY, "quantity_per_template": len(claim["mounts"])}
    record["material_accessories"] = [*record.get("material_accessories", []), item]


def validate_drawing(record: dict, drawing: CompactDrawing) -> None:
    if not record.get("material_accessories"):
        return
    codes = {p.ref: p.part for p in drawing.placements}
    nets = {pin: net for net in drawing.nets for pin in net.pins}
    for item in record["material_accessories"]:
        for mount in item["mounts"]:
            shunt, host, resistor = mount["ref"], mount["header"], mount["resistor"]
            if (shunt in codes or item["lcsc_part"] in codes.values()
                    or codes.get(host) != item["profile"]["header_code"] or codes.get(resistor) != item["resistor_code"]):
                raise DesignError(f"{shunt} 仅为可拆附件；必须保留已核验的排针 {host} 和终端电阻 {resistor}")
            a, b, c = (nets.get((host, pin)) for pin in ("1", "2", "3"))
            ends = [nets.get((resistor, pin)) for pin in ("1", "2")]
            if (not a or not b or not c or not a.shared or b.shared or not c.shared or len(b.pins) != 2
                    or a.name != mount["line1"] or c.name != mount["line3"] or len({a.name, b.name, c.name}) != 3
                    or not ((ends[0] is b and ends[1] is c) or (ends[1] is b and ends[0] is c))):
                raise DesignError(f"{host} / {resistor} 未实现可拆终端：{ASSEMBLY}")


def assembly_bom(records: dict) -> dict:
    """Translate only actual mounted template refs to annotated refs; keep loose item IDs scoped by sheet."""
    by_file = {}
    for record in records.values():
        for item in record.get("material_accessories", []):
            for index, file in enumerate(record.get("sheets", [])):
                refs = record["references"][file]
                lines = item["line_expansion"][index]
                mounts = [{**m, "header": refs[m["header"]], "resistor": refs[m["resistor"]],
                           "line1": lines[m["line1"]], "line3": lines[m["line3"]]} for m in item["mounts"]]
                by_file.setdefault(file, []).append({**item, "mounts": mounts, "quantity": len(mounts)})
    return by_file


def write_bom(output: Path, records: dict) -> dict:
    if not (pages := assembly_bom(records)):
        return {}
    path = output / REPORT
    pending = path.with_suffix(".json.tmp")
    pending.write_text(json.dumps(pages, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    pending.replace(path)
    return {"assembly_accessories": REPORT}
