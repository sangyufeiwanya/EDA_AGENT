"""Compare the accepted physical endpoint partition to the native KiCad XML export."""

from collections import Counter, defaultdict
from pathlib import Path
from xml.etree import ElementTree as ET

from . import sexp
from .board import load_netlist_xml
from .materials import LCSC_FIELD, instance_reference, properties
from .schematic_blocks import BlockPlan, BlockReply, drawing_digest, instantiated_drawing
from .schematic_drawing import CompactDrawing


Pin = tuple[str, str]
Group = tuple[str, str]  # ("", shared name) or (physical sheet file, local name)
Finding = tuple[str, str, bool]


def _pin(pin: Pin) -> str:
    return ".".join(pin)


def _label(group: Group) -> str:
    return f"{group[0]}:{group[1]}" if group[0] else group[1]


def partition_findings(drawings: dict[str, CompactDrawing | dict], xml: ET.Element, *,
                       ignored_refs: set[str] | None = None) -> list[Finding]:
    """Inputs use physical (already expanded and annotated) refs, never template-local labels.

    A distinct XML net element is one electrical group. Its name alone cannot prove
    connectivity: one surviving +3V3 name may have swallowed a second rail, or two
    groups carrying the same label may have different pins. NC pins are singletons.
    """
    owners = {}
    expected: dict[Pin, Group | None] = {}
    findings = []
    for file, drawing in drawings.items():
        if isinstance(drawing, dict):  # Also accept review_block_drawings' expanded page records.
            drawing = CompactDrawing.model_validate({k: v for k, v in drawing.items() if k in CompactDrawing.model_fields})
        refs = {p.ref for p in drawing.placements}
        for ref in sorted(refs):
            if ref in owners:
                findings.append((file, f"位号 {ref} 同时出现在 {owners[ref]} 和 {file}", False))
            owners[ref] = file
        assignments = [(pin, ("" if net.shared else file, net.name)) for net in drawing.nets for pin in net.pins]
        assignments.extend((pin, None) for pin in drawing.no_connects)
        for pin, group in assignments:
            if pin[0] not in refs or pin in expected:
                findings.append((file, f"已接受图纸的物理端点 {_pin(pin)} 重复或没有对应器件", False))
            expected[pin] = group
    if not owners or findings:
        return findings

    components = defaultdict(list)
    for comp in xml.findall("./components/comp"):
        components[comp.get("ref")].append(comp)
    prefixes = {}
    for ref, file in owners.items():
        if len(components[ref]) != 1:
            findings.append((file, f"导出网表缺少器件 {ref} 或位号重复", False))
            continue
        sheet = components[ref][0].find("sheetpath")
        if sheet is not None and sheet.get("names"):
            prefixes[ref] = sheet.get("names").rstrip("/") + "/"

    # Keep one physical witness per group and XML net. This also detects a split
    # even when both fragments retained the intended label.
    groups = defaultdict(dict)
    seen = set()
    for index, net in enumerate(xml.findall("./nets/net")):
        name = net.get("name", "")
        nodes = [n for n in net.findall("node") if not n.get("ref", "").startswith("#")]
        joined = {}
        extras = []
        for node in nodes:
            ref = node.get("ref", "")
            pin = ref, node.get("pin", "")
            if pin not in expected:
                if ref in owners:
                    findings.append((owners[ref], f"导出网表含未声明的引脚 {_pin(pin)}（{name}）", False))
                elif ref not in (ignored_refs or ()):
                    extras.append(_pin(pin))
                continue
            file = owners[ref]
            if pin in seen:
                findings.append((file, f"导出网表重复使用 {_pin(pin)}（{name}）", False))
            seen.add(pin)
            group = expected[pin]
            nc = "no_connect" in node.get("pintype", "").split("+")
            if group is None:
                if not nc or len(nodes) != 1 or "/unconnected-(" not in "/" + name:
                    findings.append((file, f"{_pin(pin)} 应独立标记未连接，实际为 {name}（{len(nodes)} 个端点）", False))
                continue
            joined.setdefault(group, pin)
            groups[group].setdefault(index, pin)
            if nc:
                findings.append((file, f"{_pin(pin)} 应接 {_label(group)}，却标记未连接", False))
            elif name != (prefixes.get(ref, "/") if group[0] else "") + group[1]:
                findings.append((file, f"{_pin(pin)} 应接 {_label(group)}，实际导出为 {name}", False))
        if len(joined) > 1 or (joined and extras):
            evidence = [f"{_pin(pin)}={_label(group)}" for group, pin in joined.items()]
            if extras:
                evidence.append("未声明端点 " + "、".join(extras[:5]))
            for file in sorted({owners[pin[0]] for pin in joined.values()}):
                findings.append((file, f"导出网络 {name} 意外合并：" + "；".join(evidence), False))
    for pin in sorted(expected.keys() - seen):
        group = expected[pin]
        findings.append((owners[pin[0]], f"导出网表缺少 {_pin(pin)}（{_label(group) if group else '未连接'}）", False))
    for group, witnesses in groups.items():
        if len(witnesses) > 1:
            examples = "、".join(_pin(p) for p in witnesses.values())
            for file in sorted({owners[p[0]] for p in witnesses.values()}):
                findings.append((file, f"{_label(group)} 被拆为 {len(witnesses)} 个导出网络：{examples}", False))
    return findings


def exported_partition_findings(state: dict, netlist: Path) -> list[Finding]:
    """Bind each accepted template to the actual placed part, unit, sheet and exported component.

    A geometry-only edit need not have the original file hash. Its physical connections
    must still agree with the accepted template. Never use an unverified replacement
    draft as authority, or silently drop a digest-bearing block with missing evidence.
    """
    records = state["block_records"]
    if not any(r.get("drawing_digest") for r in records.values()):
        return []  # Legacy runs have no accepted template; retain the native port audit.
    project, snapshot = state["schematic_project"], state["snapshot"]
    xml = load_netlist_xml(netlist)
    components = {c.get("ref"): c for c in xml.findall("./components/comp")}
    pages = defaultdict(list)
    for page in snapshot.pages:
        pages[page.file.as_posix()].append(page)
    drawings, findings, ignored_refs = {}, [], set()
    for block in BlockPlan.model_validate(state["block_plan"]).blocks:
        record = records.get(block.id, {})
        sheets = record.get("sheets", [])
        if not record.get("drawing_digest"):
            for file in sheets:
                for page in pages[file]:
                    tree = sexp.parse(snapshot.files[page.file].source)
                    ignored_refs.update(instance_reference(s, page, project.name) for s in sexp.children(tree, "symbol"))
            continue
        if len(sheets) != block.copies or len(set(sheets)) != block.copies:
            findings.append(("", f"{block.id} 的副本图页数量与已接受模板不符", False))
            continue
        attempt = record.get("drawing_response") or record.get("drawing_attempt", 0)
        suffix = ".canonical.json" if record.get("normalized_pin_edges") == attempt else ".json"
        path = project.output / "reports" / "blocks" / block.id / f"drawing-{attempt:02d}{suffix}"
        try:
            drawing = BlockReply.model_validate_json(path.read_text(encoding="utf-8-sig")).drawing
        except (OSError, ValueError):
            drawing = None
        if not drawing or drawing_digest(drawing) != record["drawing_digest"]:
            findings.append((sheets[0], f"{block.id} 已接受的图纸回执缺失或摘要不符：{path.name}", False))
            continue
        for copy, file in enumerate(sheets):
            refs = record.get("references", {}).get(file, {})
            needed = {p.ref for p in drawing.placements}
            mapped = {refs[ref] for ref in needed if ref in refs}
            if len(pages[file]) != 1 or file in drawings or len(mapped) != len(needed):
                findings.append((file, f"{block.id} 副本 {copy+1} 图页或位号映射缺失、重复", False))
                continue
            page = pages[file][0]
            physical = instantiated_drawing(drawing, block, copy, refs)
            drawings[file] = physical
            tree = sexp.parse(snapshot.files[page.file].source)
            units, pins = Counter(), Counter()
            for symbol in sexp.children(tree, "symbol"):
                ref = instance_reference(symbol, page, project.name)
                if ref.startswith("#"):
                    continue
                units[ref, (sexp.child(symbol, "unit") or [None, 1])[1], properties(symbol).get(LCSC_FIELD)] += 1
                pins.update((ref, str(p[1])) for p in sexp.children(symbol, "pin"))
            declared = Counter((p.ref, p.unit, p.part) for p in physical.placements)
            expected = Counter(pin for net in physical.nets for pin in net.pins)
            expected.update(physical.no_connects)
            if units != declared or pins != expected:
                changed = {k[0] for k in (units - declared) + (declared - units)}
                changed.update(_pin(k) for k in (pins - expected) + (expected - pins))
                findings.append((file, f"{file} 位号、器件单元、料号或物理引脚不符：{', '.join(sorted(changed))}", False))
            instance = page.instance_path.strip("/").partition("/")[2]
            for ref, _, code in declared:
                comp = components.get(ref)
                if comp is None:
                    continue  # Missing component is diagnosed by partition_findings.
                sheet = comp.find("sheetpath")
                if (sheet is None or sheet.get("tstamps", "").strip("/") != instance
                        or comp.findtext("./fields/field[@name='LCSC Part']") != code):
                    findings.append((file, f"导出器件 {ref} 的实例路径或立创料号与 {file} 不符", False))
    return findings + partition_findings(drawings, xml, ignored_refs=ignored_refs)
