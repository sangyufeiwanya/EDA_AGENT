"""Translate a small, single-sheet circuit into native KiCad drawing objects."""

import re
from collections import Counter
from copy import deepcopy
from itertools import combinations
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from . import sexp
from .materials import LCSC_PATTERN, ImportedPart, MaterialLibrary
from .schematic import Schematic, parse_schematic, symbol_to_sheet
from .spec import DesignError


class DrawingRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Placement(DrawingRecord):
    ref: str = Field(pattern=r"^[A-Za-z]+[1-9][0-9]*$")
    part: str = Field(pattern=LCSC_PATTERN)
    value: str = Field(min_length=1)
    x: float = Field(ge=20, le=270)
    y: float = Field(ge=20, le=175)
    rotation: Literal[0, 90, 180, 270]
    unit: int = Field(default=1, ge=1)


class Net(DrawingRecord):
    name: str = Field(min_length=1, max_length=24)
    pins: list[tuple[str, str]] = Field(min_length=1)
    shared: bool = False


class CompactDrawing(DrawingRecord):
    placements: list[Placement] = Field(min_length=1)
    nets: list[Net]
    no_connects: list[tuple[str, str]]
    power_flags: list[str] = Field(default_factory=list)
    verified_pin_notes: dict[str, str] = Field(default_factory=dict)


def normalize_pin_edges(drawing: CompactDrawing, parts: dict, shared: list[str]) -> CompactDrawing:
    """Accept only unambiguous legacy edge lists; never guess a pin or a connection."""
    refs = {p.ref for p in drawing.placements}
    legacy = [i for i, net in enumerate(drawing.nets) if any(ref not in refs for ref, _ in net.pins)]
    if not legacy:
        return drawing
    # Build the exact vocabulary from the imported units, not by splitting endpoint strings.
    endpoints = {}
    for placed in drawing.placements:
        part = parts.get(placed.part)
        if not part or placed.unit not in part["required_units"]:
            continue
        for pin in part["pins"]:
            if pin["style"] <= 1 and pin["unit"] in {0, placed.unit}:
                pair = (placed.ref, pin["number"])
                token = "-".join(pair)
                endpoints[token] = pair if token not in endpoints else None
    nets = list(drawing.nets)
    for index in legacy:
        net = drawing.nets[index]
        pins = {}
        for edge in net.pins:
            physical = False
            for token in edge:
                if token == net.name and net.shared and net.name in shared and token not in endpoints and token not in refs:
                    continue
                if token == net.name or not (pair := endpoints.get(token)):
                    raise DesignError(f'网络 {net.name} 的端点 {token!r} 不明确；pins 必须逐个填写 ["位号","物理引脚号"]，'
                                      '不能混用连接边、网名或未知引脚')
                physical = True
                pins[pair] = None  # Ordered deduplication is local to this legacy net, not canonical lists or NCs.
            if not physical:
                raise DesignError(f"网络 {net.name} 的每条连接都须包含已放置器件的真实引脚")
        nets[index] = net.model_copy(update={"pins": list(pins)})
    return drawing.model_copy(update={"nets": nets})


def symbol_pins(part: ImportedPart) -> list[dict]:
    pins = []
    for unit in [part.symbol, *sexp.children(part.symbol, "symbol")]:
        suffix = re.search(r"_(\d+)_(\d+)$", unit[1]) if unit is not part.symbol else None
        unit_number, style = map(int, suffix.groups()) if suffix else (0, 0)
        for pin in sexp.children(unit, "pin"):
            x, y, angle = sexp.child(pin, "at")[1:4]
            pins.append({"number": sexp.child(pin, "number")[1], "name": sexp.child(pin, "name")[1],
                         "type": str(pin[1]), "x": x, "y": y, "angle": angle, "unit": unit_number, "style": style})
    return pins


_Pin = tuple[str, str]
_Point = tuple[float, float]
_SCH_UNITS_PER_MM = 10_000


def _sch_units(value: float) -> int:
    """KiCad resolves symbol offsets in schematic units before placing a pin."""
    scaled = value * _SCH_UNITS_PER_MM
    return int(scaled + (0.5 if scaled >= 0 else -0.5))


def placement_center(placement: Placement) -> _Point:
    return tuple(sexp.mm(round(v / 1.27) * 1.27) for v in (placement.x, placement.y))


def pin_anchor(center: _Point, rotation: int, pin: dict) -> tuple[_Point, _Point]:
    inward = {0: (1, 0), 90: (0, 1), 180: (-1, 0), 270: (0, -1)}
    dx, dy = symbol_to_sheet(_sch_units(pin["x"]), _sch_units(pin["y"]), rotation)
    ix, iy = symbol_to_sheet(*inward[pin["angle"]], rotation)
    x, y = center
    return ((sexp.mm(x + dx / _SCH_UNITS_PER_MM), sexp.mm(y + dy / _SCH_UNITS_PER_MM)), (-ix, -iy))


class StubConflict(DesignError):
    """The shortest legal stubs still touch. Pin identities are template-local."""
    def __init__(self, message: str, pins: tuple[_Pin, _Pin]):
        super().__init__(message)
        self.pins = pins


def _stub_ends(anchors: dict[_Pin, tuple[_Point, _Point]], drawing: CompactDrawing,
               reference_labels: dict[str, str], max_steps: int = 4) -> dict[_Pin, _Point]:
    """Route on the serialized, rotated pin geometry, not nominal symbol centres."""
    owners = {pin: net.name for net in drawing.nets for pin in net.pins}
    # NC pins reserve a point, not a common net. Connected pins reserve their
    # entire orthogonal segment, including the label and optional power flag.
    steps = {pin: max_steps if pin in owners else 0 for pin in anchors}

    def describe(pin: _Pin) -> str:
        ref, number = pin
        return f"{reference_labels.get(ref, ref)}.{number}（{owners.get(pin, '未连接')}，坐标 {anchors[pin][0]} mm）"

    while True:
        ends, bounds = {}, {}
        for pin, ((x, y), (dx, dy)) in anchors.items():
            length = 1.27 * steps[pin]
            ends[pin] = (sexp.mm(x + dx * length), sexp.mm(y + dy * length))
            sx, sy, ex, ey = map(_sch_units, (x, y, *ends[pin]))
            # KiCad 10 can merge contacts one schematic unit apart.
            bounds[pin] = (min(sx, ex), min(sy, ey), max(sx, ex) + 1, max(sy, ey) + 1)

        # Closed boxes are exact for axis-aligned segments, including collinear
        # overlaps, T contacts and coincident endpoints. Shortening both sides
        # together is order-independent and can only remove intersections.
        shorten = set()
        for (a, (x1, y1, x2, y2)), (b, (u1, v1, u2, v2)) in combinations(bounds.items(), 2):
            if x2 < u1 or u2 < x1 or y2 < v1 or v2 < y1:
                continue
            if a in owners and owners[a] == owners.get(b):
                continue
            if steps[a] <= 1 and steps[b] <= 1:
                message = (f"无法安全布置引线：{describe(a)} 与 {describe(b)} 冲突。"
                           "引线最短 1.27 mm，未连接引脚也必须独立。"
                           "请移动或旋转器件，保留原网络和未连接标记。")
                raise StubConflict(message, tuple((reference_labels.get(r, r), n) for r, n in (a, b)))
            shorten.update(pin for pin in (a, b) if steps[pin] > 1)
        if not shorten:
            return ends
        for pin in shorten:
            steps[pin] -= 1


def render_drawing(schematic: Schematic, project: str, drawing: CompactDrawing, materials: MaterialLibrary,
                   *, instance: str | None = None, reference_labels: dict[str, str] | None = None,
                   geometry_scale: float = 1, stub_steps: int = 4) -> Schematic:
    tree = sexp.parse(schematic.source)
    electrical = ("symbol", "wire", "label", "global_label", "hierarchical_label", "junction", "sheet",
                  "bus", "bus_entry", "no_connect")
    if any(sexp.children(tree, kind) for kind in electrical):
        raise DesignError("结构化绘图只用于尚未放置器件或接线的单张原理图")

    node, token, mm = sexp.node, sexp.Symbol, sexp.mm
    anchors = {}
    reference_labels = reference_labels or {}
    refs: dict[str, tuple[str, str, set[int]]] = {}
    if sexp.child(tree, "title_block") is None:
        tree.append(node("title_block", node("title", project)))

    def effects(hidden: bool = False, justify: tuple[str, ...] = ()) -> list:
        result = node("effects", node("font", node("size", 1.0, 1.0)))
        if justify:
            result.append(node("justify", *(token(value) for value in justify)))
        if hidden:
            result.append(node("hide", token("yes")))
        return result

    for placement in drawing.placements:
        ref = placement.ref
        designator = reference_labels.get(ref, ref)
        code, value, units = refs.setdefault(ref, (placement.part, placement.value, set()))
        if (code, value) != (placement.part, placement.value) or placement.unit in units:
            raise DesignError(f"{designator} 的单元重复或器件型号、标注值不一致")
        units.add(placement.unit)
        if (part := materials.parts.get(placement.part)) is None:
            raise DesignError(f"{designator} 使用了尚未导入的料号 {placement.part}")
        all_pins = symbol_pins(part)
        pins = [pin for pin in all_pins if pin["style"] <= 1 and pin["unit"] in {0, placement.unit}]
        if instance is None and any(pin["unit"] > 1 or pin["type"] != "passive" for pin in all_pins):
            raise DesignError(f"{designator} 需要原生图元编辑方式绘制，结构化绘图适用于单单元无源器件")
        valid_units = {pin["unit"] for pin in all_pins if pin["style"] <= 1 and pin["unit"]} or {1}
        if not pins or placement.unit not in valid_units:
            raise DesignError(f"{designator} 的单元 {placement.unit} 在工程库中没有可用引脚")
        if len({pin["number"] for pin in pins}) != len(pins):
            raise DesignError(f"{designator} 含重叠编号的引脚，请使用原生图元编辑方式")

        x, y = placement_center(placement)
        if geometry_scale != 1:
            x,y=(mm(round(v*geometry_scale/1.27)*1.27) for v in (x,y))
        rotation = placement.rotation
        ident = sexp.uid(project, schematic.root_id, ref, placement.unit)
        placed = node("symbol", node("lib_id", part.symbol_id), node("at", x, y, rotation), node("unit", placement.unit),
                      node("in_bom", token("yes")), node("on_board", token("yes")), node("dnp", token("no")),
                      node("uuid", ident))
        vertical = set()
        for pin in pins:
            number = pin["number"]
            anchor = pin_anchor((x, y), rotation, pin)
            if (ref, number) in anchors:
                raise DesignError(f"{designator}.{number} 在多个图元中重复显示，请使用只显示一次的库单元")
            anchors[ref, number] = anchor
            if anchor[1][1]:
                vertical.add(anchor[1][1])
            placed.append(node("pin", number, node("uuid", sexp.uid(project, ident, number))))
        reference_y, value_y = -6.35, 6.35
        if vertical == {1}:
            reference_y, value_y = -8.89, -6.35
        elif vertical == {-1}:
            reference_y, value_y = 6.35, 8.89
        for field, value, dy, hidden in (
            ("Reference", ref, reference_y, False), ("Value", placement.value, value_y, False),
            ("Footprint", part.footprint_id, 0, True), ("MPN", part.mpn, 0, True),
        ):
            placed.append(node("property", field, value, node("at", x, mm(y + dy), 0), effects(hidden)))
        if placement.unit == 1 and (note := drawing.verified_pin_notes.get(ref)):
            # A visible part-bound field, kept separate from Value/BOM.
            placed.append(node("property", "Physical pads", note, node("at", x, mm(y + value_y + 2.54), 0),
                               effects()))
        placed.append(node("instances", node("project", project, node("path", instance or f"/{schematic.root_id}",
                                                                     node("reference", ref), node("unit", placement.unit)))))
        tree.append(placed)

    for ref, (code, _, units) in refs.items():
        required = {pin["unit"] for pin in symbol_pins(materials.parts[code])
                    if pin["style"] <= 1 and pin["unit"]} or {1}
        if units != required:
            raise DesignError(f"{reference_labels.get(ref, ref)} 缺少库单元 {sorted(required - units)}")

    assigned = [pin for net in drawing.nets for pin in net.pins] + drawing.no_connects
    assignment_counts = Counter(assigned)
    if len(assigned) != len(assignment_counts) or assignment_counts.keys() != anchors.keys():
        missing = ", ".join(f"{reference_labels.get(ref, ref)}.{pin}"
                            for ref, pin in sorted(anchors.keys() - assignment_counts.keys()))
        extra = ", ".join(f"{reference_labels.get(ref, ref)}.{pin}"
                          for ref, pin in sorted(assignment_counts.keys() - anchors.keys()))
        duplicates = ", ".join(f"{reference_labels.get(ref, ref)}.{pin}"
                               for (ref, pin), count in sorted(assignment_counts.items()) if count > 1)
        raise DesignError(f"每个引脚只能进入一个网络或标记未连接。缺失 {missing or '-'}，未知 {extra or '-'}，"
                          f"重复 {duplicates or '-'}")
    if len({net.name for net in drawing.nets}) != len(drawing.nets):
        raise DesignError("结构化绘图网络名称必须唯一")

    flags = set(drawing.power_flags)
    if len(flags) != len(drawing.power_flags) or flags - {net.name for net in drawing.nets}:
        raise DesignError("电源标记须引用唯一的已连接网络")
    if flags:
        folder = materials.library.root / "symbols"
        path = folder / "power.kicad_sym"
        if not path.is_file():
            path = folder / "power.kicad_symdir" / "PWR_FLAG.kicad_sym"
        flag = next((symbol for symbol in sexp.children(sexp.read(path), "symbol")
                     if symbol[1] == "PWR_FLAG"), None)
        if flag is None:
            raise DesignError("KiCad 标准库没有 PWR_FLAG")
        definition = deepcopy(flag)
        definition[1] = "power:PWR_FLAG"
        sexp.child(tree, "lib_symbols").append(definition)

    ends = (_stub_ends(anchors, drawing, reference_labels) if stub_steps == 4
            else _stub_ends(anchors, drawing, reference_labels, stub_steps))
    for net in drawing.nets:
        if not net.shared and len(net.pins) < 2 and net.name not in flags:
            raise DesignError(f"局部网络 {net.name} 至少需要两个引脚，跨块网络请标记 shared")
        for ref, pin in net.pins:
            (x, y), (dx, dy) = anchors[ref, pin]
            end = ends[ref, pin]
            tree.append(node("wire", node("pts", node("xy", x, y), node("xy", *end)),
                             node("stroke", node("width", 0), node("type", token("default"))),
                             node("uuid", sexp.uid(project, schematic.root_id, ref, pin, "wire"))))
            angle = {(1, 0): 180, (-1, 0): 0, (0, -1): 270, (0, 1): 90}[dx, dy]
            kind = "global_label" if net.shared else "label"
            attributes = [node("shape", token("passive"))] if net.shared else []
            tree.append(node(kind, net.name, *attributes, node("at", *end, angle), effects(justify=("left", "bottom")),
                             node("uuid", sexp.uid(project, schematic.root_id, ref, pin, "label"))))
            if net.name in flags:
                flags.remove(net.name)
                flag_id = sexp.uid(project, schematic.root_id, net.name, "power-flag")
                flag_ref = f"#FLG{int(flag_id[:8], 16):010d}"
                flag_instance = node("path", instance or f"/{schematic.root_id}", node("reference", flag_ref),
                                     node("unit", 1))
                tree.append(node("symbol", node("lib_id", "power:PWR_FLAG"), node("at", *end, 0), node("unit", 1),
                                 node("in_bom", token("no")), node("on_board", token("yes")),
                                 node("uuid", flag_id), node("property", "Reference", flag_ref, node("at", *end, 0), effects(True)),
                                 node("property", "Value", "PWR_FLAG", node("at", end[0], mm(end[1] - 3.81), 0), effects(True)),
                                 node("instances", node("project", project, flag_instance))))
    for ref, pin in drawing.no_connects:
        position, _ = anchors[ref, pin]
        tree.append(node("no_connect", node("at", *position),
                         node("uuid", sexp.uid(project, schematic.root_id, ref, pin, "nc"))))
    return parse_schematic(sexp.dumps(tree))
