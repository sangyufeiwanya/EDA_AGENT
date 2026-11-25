"""Write KiCad sheets from the validated geometry of a new project."""

import json
from itertools import pairwise
from pathlib import Path

from . import sexp
from .materials import MaterialLibrary
from .schematic import blank_schematic, parse_schematic
from .schematic_analysis import CircuitAnalysis, CircuitComponent
from .schematic_layout import LayoutComponent, LayoutLabel, LayoutPlan, LayoutSheet, sheet_index_size
from .schematic_layout_check import pin_pose
from .schematic_project import SchematicProject, SchematicSnapshot
from .spec import DesignError


node = sexp.node
symbol = sexp.Symbol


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


def render_native_schematic(project: SchematicProject, snapshot: SchematicSnapshot, layout: dict,
                            analysis: CircuitAnalysis, materials: MaterialLibrary, report: Path
                            ) -> tuple[SchematicSnapshot, str]:
    plan = LayoutPlan.model_validate({key: value for key, value in layout.items()
                                      if key in LayoutPlan.model_fields})
    components = {(part.ref, part.unit): part for part in analysis.components}
    root_uuid = snapshot.files[project.primary].root_id
    root_plan = next(sheet for sheet in plan.sheets if sheet.file == project.primary.as_posix())
    children = [sheet for sheet in plan.sheets if sheet is not root_plan]
    child_ids = {sheet.file: sexp.uid(project.name, "sheet-link", sheet.file) for sheet in children}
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

        for block in sheet.blocks:
            x0, y0, x1, y1 = block.bounds
            tree.append(node("rectangle", node("start", x0, y0), node("end", x1, y1),
                             _stroke(), node("fill", node("type", symbol("none"))), node("uuid", uid("block", block.name))))
            tree.append(node("text", block.name, node("at", *block.title_at, 0), _effects(1.7, "left"),
                             node("uuid", uid("title", block.name))))
            tree.extend(_placement(project.name, instance_path, components[pose.ref, pose.unit], pose)
                        for pose in block.components)
        for wire in sheet.wires:
            for start, end in pairwise(wire.points):
                tree.append(node("wire", node("pts", node("xy", *start), node("xy", *end)),
                                 _stroke(), node("uuid", uid("wire", wire.net, start, end))))
        for label in sheet.labels:
            tree.append(_label(label, uid("label", label.net, label.at)))
        for mark in sheet.no_connects:
            tree.append(node("no_connect", node("at", *mark.at), node("uuid", uid("nc", mark.at))))
        documents[path] = materials.embed(parse_schematic(sexp.dumps(tree)))

    result = project.snapshot(documents)
    if result.files.keys() != documents.keys():
        raise DesignError("功能图纸和主图索引不一致")
    for path, page in documents.items():
        if path != project.primary:
            project.write_schematic(path, page)
    project.write_schematic(project.primary, documents[project.primary])
    summary = f"按核验后的引脚、器件和网络绘制 {len(components)} 个符号单元、{len(result.pages)} 页原理图。"
    report.write_text(json.dumps({"summary": summary, "files": [path.as_posix() for path in documents]},
                                 ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result, summary
