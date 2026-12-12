"""Physical, page-local decoupling inventory for reviewed exact packages.

Count distinct, populated two-terminal bridges in the native netlist. This
does not prove physical placement, high-frequency performance or battery design.
"""
from collections import defaultdict
from dataclasses import dataclass
import re

from . import sexp
from .board import load_netlist_xml
from .materials import LCSC_FIELD, instance_reference, properties


@dataclass(frozen=True)
class SupplyProfile:
    vdd: tuple[str, ...]
    vss: str
    backup: str
    reference: str


PROFILES = {
    ("C28730", "STM32F407VET6"): SupplyProfile(
        ("11", "19", "28", "50", "75", "100"), "99", "6",
        "ST DS8626 Table 7, RM0090 §5.1.2 and AN4488 p.9"),
}
# Exact reviewed manufacturer ceramic part IDs, not free-text schematic values.
CERAMIC_100NF = {("C14663", "CC0603KRX7R9BB104")}
RM0090 = "https://www.st.com/resource/en/reference_manual/DM00031020.pdf#page=118"


def inventory(xml, owners, profiles=PROFILES, capacitors=CERAMIC_100NF):
    parts = defaultdict(list)
    for comp in xml.findall("./components/comp"):
        parts[comp.get("ref")].append((
            comp.findtext("./fields/field[@name='LCSC Part']"),
            comp.findtext("./fields/field[@name='MPN']"),
            any(p.get("name") in {"dnp", "exclude_from_board"} for p in comp.findall("property")),
        ))
    endpoints, pins_by_ref, names = defaultdict(list), defaultdict(set), {}
    for net_index, net in enumerate(xml.findall("./nets/net")):
        names[net_index] = net.get("name", "")
        for node in net.findall("node"):
            ref, pin = node.get("ref"), node.get("pin")
            if ref not in parts or not pin or "no_connect" in node.get("pintype", "").split("+"):
                continue
            endpoints[ref, pin].append(net_index)
            pins_by_ref[ref].add(pin)

    def net(ref, pin):
        ns = endpoints[ref, pin]
        return ns[0] if len(ns) == 1 else None

    needs, errors = defaultdict(list), []
    profiled_codes = {code for code, _ in profiles}
    for ref, entries in parts.items():
        matches = [profiles[(code, mpn)] for code, mpn, _ in entries if (code, mpn) in profiles]
        if not matches:
            if any(code in profiled_codes for code, _, _ in entries):
                errors.append({"file": "", "reason": f"{ref} 的订货型号不符，无法应用已复核的去耦规范。"})
            continue
        if len(entries) != 1 or ref not in owners:
            errors.append({"file": "", "reason": f"{ref} 重复或缺少唯一物理图页，无法核实去耦。"})
            continue
        if entries[0][2]:
            continue
        profile = matches[0]
        supply = [net(ref, pin) for pin in profile.vdd]
        ground = net(ref, profile.vss)
        backup = net(ref, profile.backup)
        if None in (*supply, ground, backup) or len(set(supply)) != 1 or ground in (*supply, backup):
            errors.append({"file": "", "reason": f"{ref} 的 VDD/VSS/VBAT 实际电源拓扑不明确；不自动改线。"})
            continue
        tied = backup == supply[0]
        needs[owners[ref], supply[0], ground].append({
            "ref": ref, "backup_pin": profile.backup, "backup_tied_to_vdd": tied,
            "required": len(supply) + int(tied), "reference": profile.reference,
        })

    groups = []
    for (file, supply, ground), devices in needs.items():
        observed = sorted(ref for ref, entries in parts.items()
                          if len(entries) == 1 and entries[0][:2] in capacitors and not entries[0][2]
                          and re.fullmatch(r"C[1-9][0-9]*", ref) and owners.get(ref) == file
                          and pins_by_ref[ref] == {"1", "2"}
                          and {net(ref, "1"), net(ref, "2")} == {supply, ground})
        required = sum(d["required"] for d in devices)
        groups.append({"file": file, "supply": names[supply], "ground": names[ground],
                       "devices": devices, "verified_capacitors": observed, "required": required})
        if len(observed) < required:
            refs = ", ".join(d["ref"] for d in devices)
            tied_pins = ", ".join(f"{d['ref']}.{d['backup_pin']}" for d in devices if d["backup_tied_to_vdd"])
            backup_note = f"；{tied_pins} VBAT 与 VDD 同电源，仍单独分配一颗" if tied_pins else ""
            errors.append({"file": file, "reason": (
                f"{refs} 实际 {names[supply]}→{names[ground]} 缺 {required - len(observed)} 颗可核实的 "
                f"100 nF 陶瓷去耦（已有 {len(observed)}，需 {required}{backup_note}）。"
                "仅在本页补齐独立 C14663（如已核验的选型），不改现有器件、网络、接口或 NC；布局时就近放置。"
                f" {RM0090}")})
    return {"groups": groups, "errors": errors,
            "scope": "原理图物理端点与器件数量，非 PCB 布局或电气实测。"} if groups or errors else {}


def component_owners(snapshot, project_name):
    """Collapse distinct units of one same-sheet package, not duplicate physical refs."""
    by_ref = defaultdict(list)
    for page in snapshot.pages:
        for placed in sexp.children(sexp.parse(snapshot.files[page.file].source), "symbol"):
            if not (ref := instance_reference(placed, page, project_name)):
                continue
            fields = properties(placed)
            lib_id = (sexp.child(placed, "lib_id") or [None, None])[1]
            unit = (sexp.child(placed, "unit") or [None, 1])[1]
            identity = (page.instance_path, page.file.as_posix(), lib_id, fields.get(LCSC_FIELD), fields.get("MPN"))
            by_ref[ref].append((identity, unit))

    owners = {}
    for ref, rows in by_ref.items():
        identities = {identity for identity, unit in rows}
        units = {unit for identity, unit in rows}
        if len(identities) == 1 and len(units) == len(rows):
            (_, file, lib_id, code, _), = identities
            if code and lib_id:
                owners[ref] = file
    return owners


def export_report(state, netlist):
    if not {code for code, _ in PROFILES}.intersection(state["materials"].parts):
        return {}
    owners = component_owners(state["snapshot"], state["schematic_project"].name)
    return inventory(load_netlist_xml(netlist), owners)
