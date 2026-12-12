"""Reviewed physical pin contracts, independent of the agent's free-text pin mapping.

These are topology checks for conventional ground-referenced circuits, not a
simulation or an inference that an arbitrary net name has a particular voltage.
An ambiguous supply or unsupported topology needs review, never auto-rewiring.
"""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from . import sexp
from .board import load_netlist_xml
from .materials import LCSC_FIELD, MaterialLibrary, instance_reference, pin_signature, properties
from .schematic_drawing import CompactDrawing
from .schematic_project import SchematicProject, SchematicSnapshot
from .spec import DesignError


@dataclass(frozen=True)
class PinContract:
    mpn: str
    source: str
    reference: str
    pins: dict[str, tuple[str, str]]  # physical number -> (function, required connection)
    flying_caps: tuple[tuple[str, str], ...] = ()

    def mapping(self) -> str:
        rows = [f"{number} {name} ({role})" for number, (name, role) in self.pins.items()]
        rows.extend(f"同一只飞跨电容跨接 {a} 和 {b}，不得接电源或地" for a, b in self.flying_caps)
        return f"{self.reference}: " + "; ".join(rows)


CONTRACTS = {
    "C11338": PinContract(
        "TPS60403DBVR", "https://www.ti.com/lit/ds/symlink/tps60403.pdf",
        "TI SLVS324C, DBV, Table 6-1 and §9.2",
        {"1": ("OUT", "负电源"), "2": ("IN", "正电源"), "3": ("CFLY-", "飞跨负端"),
         "4": ("GND", "地"), "5": ("CFLY+", "飞跨正端")}, (("3", "5"),)),
    "C11341": PinContract(
        "REF5025AIDR", "https://www.ti.com/lit/ds/symlink/ref50.pdf",
        "TI SBOS410O, REF50xxAI, Figure 5-1 and Table 5-1",
        {"1": ("DNC", "禁止连接"), "2": ("VIN", "正电源"), "3": ("TEMP", "可选"),
         "4": ("GND", "地"), "5": ("TRIM/NR", "可选"), "6": ("VOUT", "基准输出"),
         "7": ("NC", "无内部连接"), "8": ("DNC", "禁止连接")}),
}


def reviewed_design(design: dict, materials: MaterialLibrary, progress=None) -> dict:
    """Replace only a known pin table for an exact imported identity, retaining the superseded evidence."""
    evidence = dict(design.get("materials", {}))
    changes = []
    for code, contract in CONTRACTS.items():
        if code not in evidence:
            continue
        row = evidence[code]
        part = materials.parts.get(code)
        if (not row or not part or part.code != code or row.get("lcsc_part") != code
                or part.mpn.casefold() != contract.mpn.casefold()
                or row.get("mpn", "").casefold() != contract.mpn.casefold()):
            continue
        updated = {**row, "pin_mapping": contract.mapping(), "datasheet_url": contract.source}
        if updated == row:
            continue
        changes.append({"lcsc_part": code, "mpn": part.mpn, "previous_pin_mapping": row.get("pin_mapping"),
                        "previous_datasheet_url": row.get("datasheet_url"), "pin_mapping": contract.mapping(),
                        "source": contract.source})
        evidence[code] = updated
        if progress:
            progress(f"{code} {part.mpn} · 按已复核的厂家引脚表更新证据 · {contract.mapping()}")
    if not changes:
        return design
    return {**design, "materials": evidence, "pin_mapping_revisions": [*design.get("pin_mapping_revisions", []), *changes]}


def _role(name: str) -> str | None:
    # Ignore KiCad's sheet path, but never merge separate same-named local nets.
    label = name.rsplit("/", 1)[-1].upper()
    if re.fullmatch(r"(?:[ADPS]?GND[ADP]?|0V|0)(?:_[A-Z0-9]+)?", label):
        return "地"
    if re.fullmatch(r"(?:[+-]?(?:V[AD]?\d+(?:[.V]\d+)?|\d+(?:\.\d+)?V\d*)|[+-]?(?:[AD]?VCC|[AD]?VDD|VIN|VOUT|VEE|VNEG))"
                    r"(?:_[A-Z0-9]+)*", label):
        return "负电源" if label.startswith("-") or label.partition("_")[0] in {"VEE", "VNEG"} else "正电源"
    if re.fullmatch(r"(?:C?FLY|CP|CAP)_?[PN+-]", label):
        return "飞跨正端" if label[-1] in "+P" else "飞跨负端"
    return None


def _checks(parts: dict, nets: list[tuple[str, list[tuple[str, str]]]]) -> dict:
    """Use the same physical-pin graph for a proposed drawing and a fresh KiCad XML export."""
    by_pin = defaultdict(list)
    by_net = defaultdict(list)
    for name, endpoints in nets:
        for ref, pin in endpoints:
            by_pin[ref, pin].append(name)
            by_net[name].append((ref, pin))
    checks = {}
    for ref, part in parts.items():
        contract = CONTRACTS.get(part.code)
        if not contract:
            continue
        errors, connected = [], {}
        numbers = Counter(key[-1] for key in pin_signature(part.symbol).elements())
        pads = Counter(k[1] for k in part.footprint_geometry.elements() if str(k[0]) == "pad" and k[1])
        if (part.mpn.casefold() != contract.mpn.casefold() or numbers != Counter(contract.pins.keys())
                or pads != numbers):
            errors.append("导入型号、符号引脚或实物焊盘与已核验引脚表不一致")
        for pin, (function, role) in contract.pins.items():
            names = by_pin[ref, pin]
            label = f"{ref}.{pin} {function}"
            if role == "禁止连接":
                if names:
                    errors.append(f"{label} 禁止接线，实际为 {', '.join(names)}")
                continue
            if role in {"可选", "无内部连接"}:
                continue
            if len(names) != 1:
                errors.append(f"{label} 应连接唯一的{role}网络，实际为 {', '.join(names) or '未连接'}")
                continue
            name = connected[pin] = names[0]
            actual = _role(name)
            if role in {"飞跨正端", "飞跨负端"}:
                matches = actual in {None, role}
            elif role == "基准输出":
                matches = actual not in {"负电源", "地", "飞跨正端", "飞跨负端"}
            else:
                matches = actual == role
            if not matches:
                errors.append(f"{label} 应接{role}，实际为 {name}")
        for name, count in Counter(connected.values()).items():
            if count > 1:
                labels = ", ".join(f"{ref}.{pin}" for pin, value in connected.items() if value == name)
                errors.append(f"{labels} 不得短接到同一网络 {name}")
        for a, b in contract.flying_caps:
            ends = [by_net[connected[p]] for p in (a, b) if p in connected]
            other = [(r, p) for nodes in ends for r, p in nodes if r != ref]
            cap = parts.get(other[0][0]) if other else None
            if not (len(ends) == 2 and all(len(nodes) == 2 for nodes in ends) and len(other) == 2
                    and other[0][0] == other[1][0] and other[0][1] != other[1][1]
                    and cap and properties(cap.symbol).get("Reference") == "C"
                    and Counter(key[-1] for key in pin_signature(cap.symbol).elements()) == Counter(p for _, p in other)):
                errors.append(f"{ref}.{a} 和 {ref}.{b} 应分别直连同一只真实两端飞跨电容，不得短接或另挂电源")
        checks[ref] = {"ref": ref, "lcsc_part": part.code, "mpn": part.mpn, "source": contract.source,
                       "mapping": contract.mapping(), "connections": connected, "errors": errors}
    return checks


def finding(check: dict) -> str:
    return (f"{check['ref']} {check['lcsc_part']} {check['mpn']}：" + "；".join(check["errors"])
            + f"。{check['mapping']} · {check['source']}")


def check_drawing(drawing: CompactDrawing, materials: MaterialLibrary) -> dict:
    if not any(p.part in CONTRACTS for p in drawing.placements):
        return {}
    parts = {p.ref: materials.parts[p.part] for p in drawing.placements if p.part in materials.parts}
    return _checks(parts, [(net.name, net.pins) for net in drawing.nets])


def validate_drawing(drawing: CompactDrawing, materials: MaterialLibrary) -> None:
    issues = [finding(check) for check in check_drawing(drawing, materials).values() if check["errors"]]
    if issues:
        raise DesignError("厂家引脚功能不符：" + "；".join(issues))


def check_export(project: SchematicProject, snapshot: SchematicSnapshot, materials: MaterialLibrary,
                 netlist: Path) -> dict:
    """Index by annotated physical instance, not by the agent's template ref or XML pinfunction string."""
    if not CONTRACTS.keys() & materials.parts.keys():
        return {}
    parts, owners = {}, {}
    for page in snapshot.pages:
        for placed in sexp.children(sexp.parse(snapshot.files[page.file].source), "symbol"):
            fields = properties(placed)
            code = fields.get(LCSC_FIELD)
            if code not in materials.parts:
                continue
            ref = instance_reference(placed, page, project.name) or fields.get("Reference")
            if ref in parts and parts[ref].code != code:
                raise DesignError(f"原理图同一物理位号 {ref} 对应不同料号")
            parts[ref] = materials.parts[code]
            owners[ref] = page.file.as_posix()
    xml = load_netlist_xml(netlist)
    components = defaultdict(list)
    for comp in xml.findall("./components/comp"):
        components[comp.attrib["ref"]].append(comp.findtext("./fields/field[@name='LCSC Part']"))
    nets = []
    for net in xml.findall("./nets/net"):
        nodes = [n for n in net.findall("node") if not n.attrib["ref"].startswith("#")]
        if (len(nodes) == 1 and "no_connect" in nodes[0].get("pintype", "").split("+")
                and re.search(r"(?:^|/)unconnected-\(", net.attrib["name"])):
            continue
        nets.append((net.attrib["name"], [(n.attrib["ref"], n.attrib["pin"]) for n in nodes]))
    checks = _checks(parts, nets)
    for ref, check in checks.items():
        check["file"] = owners[ref]
        if components[ref] != [check["lcsc_part"]]:
            check["errors"].append(f"{ref} 在导出网表中缺失、位号重复或料号不一致")
    return checks
