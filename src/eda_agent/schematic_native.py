"""Write KiCad sheets from the validated geometry of a new project."""

import json
from collections import defaultdict
from copy import deepcopy
from itertools import pairwise
from pathlib import Path

from . import sexp
from .agent_backends import AgentBackend, run_structured
from .design_plan import DesignProposal, PinEndpoint, PlanRecord, Text
from .document_review import compact_drafting_agent
from .materials import MaterialLibrary
from .schematic import blank_schematic, parse_schematic
from .schematic_analysis import CircuitAnalysis, CircuitComponent
from .schematic_layout import LayoutComponent, LayoutLabel, LayoutPlan, LayoutSheet, sheet_index_size
from .schematic_layout_check import pin_pose
from .schematic_project import SchematicProject, SchematicSnapshot
from .spec import DesignError


node = sexp.node
symbol = sexp.Symbol


class SupplyMarker(PinEndpoint):
    net: Text
    evidence: Text


class SupplyMarkers(PlanRecord):
    markers: list[SupplyMarker]


def plan_supply_markers(analysis: CircuitAnalysis, proposal: DesignProposal, backend: AgentBackend,
                        project: SchematicProject, report: Path) -> list[SupplyMarker]:
    by_net = defaultdict(dict)
    for part in analysis.components:
        for pin in part.pins:
            if pin.planned_net:
                by_net[pin.planned_net][part.ref, pin.number] = {
                    "ref": part.ref, "pin": pin.number, "name": pin.name, "type": pin.pin_type,
                    "lcsc_part": part.lcsc_part, "value": part.value,
                }
    candidates = {}
    for net, endpoints in by_net.items():
        types = {pin["type"] for pin in endpoints.values()}
        if "power_in" in types and "power_out" not in types:
            candidates[net] = endpoints
    if not candidates:
        return []
    active_refs = {ref for endpoints in candidates.values() for ref, _ in endpoints}
    context = {
        "power_nets": {net.name: {"purpose": net.purpose, "endpoints": list(candidates[net.name].values())}
                       for net in analysis.planned_nets if net.name in candidates},
        "modules": [module.model_dump(mode="json") for module in proposal.modules
                    if active_refs.intersection(module.component_refs)],
        "parts": [part.model_dump(mode="json") for part in proposal.components if part.ref in active_refs],
    }
    result = run_structured(compact_drafting_agent(backend), """Identify virtual KiCad PWR_FLAG annotations for the supplied nets.
These nets have a power-input pin but no library pin typed power_out. For each net include at most one marker,
at a specified physical source endpoint only when the approved module circuit establishes a real external supply,
active regulator output or grounded supply return. Cite the module and exact source pin in evidence. A load pin,
pulled-up signal or fictitious driver cannot supply such a net. Leave an unconfirmed net without a marker.
Return only the annotations. Preserve the approved physical parts, pins, and connections.

""" + json.dumps(context, ensure_ascii=False), SupplyMarkers, cwd=project.output,
                            schema=report.with_name("supply-markers-schema.json"), response_file=report,
                            log=report.with_suffix(".log"), label="核对原理图电源标志")
    checked = set()
    for marker in result.markers:
        pin = candidates.get(marker.net, {}).get((marker.ref, marker.pin))
        if marker.net in checked or pin is None or pin["type"] in {"power_in", "input", "no_connect"}:
            raise DesignError(f"电源标志缺少可用来源 {marker.net} {marker.ref}.{marker.pin}")
        checked.add(marker.net)
    return result.markers


def _effects(size: float, *justify: str, hidden: bool = False) -> list:
    effects = node("effects", node("font", node("size", size, size)))
    if justify:
        effects.append(node("justify", *map(symbol, justify)))
    if hidden:
        effects.append(node("hide", symbol("yes")))
    return effects


def _property(name: str, value: str, at: tuple[float, float], *, hidden: bool = False) -> list:
    return node("property", name, value, node("at", *at, 0), _effects(1.0, hidden=hidden))


def _stroke() -> list:
    return node("stroke", node("width", 0), node("type", symbol("default")))


def _sheet_link(project: SchematicProject, parent_uuid: str, page_uuid: str, sheet: LayoutSheet,
                number: int, at: tuple[float, float], width: float) -> list:
    x, y = at
    name = f"{number:02d} {sheet.blocks[0].name}"
    return node("sheet", node("at", x, y), node("size", width, 15.24), _stroke(),
                node("fill", node("color", 0, 0, 0, 0)), node("uuid", page_uuid),
                _property("Sheetname", name, (x + width / 2, y - 2.54)),
                _property("Sheetfile", sheet.file, (x + width / 2, y + 17.78), hidden=True),
                node("instances", node("project", project.name,
                                       node("path", f"/{parent_uuid}", node("page", str(number))))))


def _placement(project: str, path: str, item: CircuitComponent, pose: LayoutComponent) -> list:
    px, py = pose.at
    top = py - 3.81
    for pin in item.pins:
        (_, y), angle = pin_pose(pose, pin.x, pin.y, pin.angle)
        if pin.planned_net and angle == 90:
            y -= 8.89 + 0.85 * min(len(pin.planned_net), 60)
        top = min(top, y)
    identifier = sexp.uid(project, "placement", path, item.ref, item.unit)
    placement = node("symbol", node("lib_id", item.symbol_id), node("at", px, py, pose.rotation),
                     node("unit", pose.unit), node("in_bom", symbol("yes")), node("on_board", symbol("yes")),
                     node("dnp", symbol("no")), node("uuid", identifier),
                     _property("Reference", item.ref, (px, sexp.mm(top - 5.08))),
                     _property("Value", item.value, (px, sexp.mm(top - 2.54))),
                     _property("Footprint", item.footprint_id, (px, py), hidden=True),
                     _property("Datasheet", "", (px, py), hidden=True))
    if pose.mirror != "none":
        placement.append(node("mirror", symbol(pose.mirror)))
    placement.extend(node("pin", number, node("uuid", sexp.uid(project, identifier, number)))
                     for number in dict.fromkeys(pin.number for pin in item.pins))
    placement.append(node("instances", node("project", project, node("path", path,
                          node("reference", item.ref), node("unit", pose.unit)))))
    return placement


def _label(label: LayoutLabel, identifier: str) -> list:
    side = "right" if label.rotation in (180, 270) else "left"
    if label.kind == "global_label":
        return node("global_label", label.name, node("shape", symbol("passive")),
                    node("at", *label.at, label.rotation), _effects(0.9, side), node("uuid", identifier))
    return node("label", label.name, node("at", *label.at, label.rotation),
                _effects(0.9, side, "bottom"), node("uuid", identifier))


def _power_flag(project: str, path: str, ref: str, at: tuple[float, float], identifier: str) -> list:
    return node("symbol", node("lib_id", "power:PWR_FLAG"), node("at", *at, 0), node("unit", 1),
                node("in_bom", symbol("no")), node("on_board", symbol("no")), node("dnp", symbol("no")),
                node("uuid", identifier), _property("Reference", ref, at, hidden=True),
                _property("Value", "PWR_FLAG", at, hidden=True),
                node("pin", "1", node("uuid", sexp.uid(project, identifier, "1"))),
                node("instances", node("project", project, node("path", path,
                     node("reference", ref), node("unit", 1)))))


def render_native_schematic(project: SchematicProject, snapshot: SchematicSnapshot, layout: dict,
                            analysis: CircuitAnalysis, materials: MaterialLibrary, report: Path, *,
                            supply_markers: list[SupplyMarker] | None = None,
                            ) -> tuple[SchematicSnapshot, str]:
    plan = LayoutPlan.model_validate({key: value for key, value in layout.items()
                                      if key in LayoutPlan.model_fields})
    components = {(part.ref, part.unit): part for part in analysis.components}
    root_uuid = snapshot.files[project.primary].root_id
    root_plan = next(sheet for sheet in plan.sheets if sheet.file == project.primary.as_posix())
    children = [sheet for sheet in plan.sheets if sheet is not root_plan]
    child_ids = {sheet.file: sexp.uid(project.name, "sheet-link", sheet.file) for sheet in children}
    supply_markers = supply_markers or []
    remaining = {marker.net: (number, marker) for number, marker in enumerate(supply_markers, 1)}
    power_symbol = None
    if remaining:
        power_lib = materials.library.root / "symbols" / "power.kicad_sym"
        power_symbol = next((part for part in sexp.children(sexp.read(power_lib), "symbol")
                             if part[1] == "PWR_FLAG"), None)
        if power_symbol is None:
            raise DesignError("KiCad 标准库缺少 PWR_FLAG 符号")
        power_symbol[1] = "power:PWR_FLAG"
    documents = {}
    link_width = 73.66
    columns, max_rows = sheet_index_size(root_plan.paper)
    if len(children) > columns * max_rows:
        raise DesignError("主图幅面无法容纳全部功能页索引")
    for sheet in plan.sheets:
        tree = sexp.parse(blank_schematic(project.name).source)
        path = Path(sheet.file)
        is_root = path == project.primary
        header_uuid = root_uuid if is_root else sexp.uid(project.name, "sheet-page", sheet.file)
        sexp.set_child(tree, "uuid", header_uuid)
        sexp.set_child(tree, "paper", sheet.paper, *([symbol("portrait")] if sheet.orientation == "portrait" else []))
        if is_root:
            for index, child in enumerate(children):
                x = sexp.mm(20.32 + (index % columns) * 86.36)
                y = sexp.mm(22.86 + (index // columns) * 27.94)
                tree.append(_sheet_link(project, root_uuid, child_ids[child.file], child, index + 2, (x, y), link_width))
        else:
            tree.remove(sexp.child(tree, "sheet_instances"))
        instance_path = f"/{root_uuid}" if is_root else f"/{root_uuid}/{child_ids[sheet.file]}"

        def uid(*parts: object) -> str:
            return sexp.uid(project.name, sheet.file, *parts)

        places = {}
        for block in sheet.blocks:
            x0, y0, x1, y1 = block.bounds
            tree.append(node("rectangle", node("start", x0, y0), node("end", x1, y1),
                             _stroke(), node("fill", node("type", symbol("none"))), node("uuid", uid("block", block.name))))
            tree.append(node("text", block.name, node("at", *block.title_at, 0), _effects(1.7, "left"),
                             node("uuid", uid("title", block.name))))
            tree.extend(_placement(project.name, instance_path, components[pose.ref, pose.unit], pose)
                        for pose in block.components)
            places.update(((pose.ref, pin.number), pin_pose(pose, pin.x, pin.y, pin.angle)[0])
                          for pose in block.components for pin in components[pose.ref, pose.unit].pins)
        for wire in sheet.wires:
            for start, end in pairwise(wire.points):
                tree.append(node("wire", node("pts", node("xy", *start), node("xy", *end)),
                                 _stroke(), node("uuid", uid("wire", wire.net, start, end))))
        for label in sheet.labels:
            tree.append(_label(label, uid("label", label.net, label.at)))
        for mark in sheet.no_connects:
            tree.append(node("no_connect", node("at", *mark.at), node("uuid", uid("nc", mark.at))))
        attached = []
        for net, (number, marker) in remaining.items():
            if anchor := places.get((marker.ref, marker.pin)):
                at = next((wire.points[-1] for wire in sheet.wires if wire.net == net and wire.points[0] == anchor), anchor)
                tree.append(_power_flag(project.name, instance_path, f"#FLG{number:03d}", at, uid("power", net)))
                attached.append(net)
        if attached:
            sexp.child(tree, "lib_symbols").append(deepcopy(power_symbol))
            for net in attached:
                del remaining[net]
        documents[path] = materials.embed(parse_schematic(sexp.dumps(tree)))

    if remaining:
        raise DesignError(f"找不到电源标志的实体引脚位置 {', '.join(sorted(remaining))}")
    result = project.snapshot(documents)
    if result.files.keys() != documents.keys():
        raise DesignError("功能图纸和主图索引不一致")
    for path, page in documents.items():
        if path != project.primary:
            project.write_schematic(path, page)
    project.write_schematic(project.primary, documents[project.primary])
    summary = f"按核验后的引脚、器件和网络绘制 {len(components)} 个符号单元、{len(result.pages)} 页原理图。"
    report.write_text(json.dumps({"summary": summary, "files": [path.as_posix() for path in documents],
                                  "supply_markers": [marker.model_dump(mode="json") for marker in supply_markers]},
                                 ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result, summary
