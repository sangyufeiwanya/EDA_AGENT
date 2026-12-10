import re
import xml.etree.ElementTree as ET
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from . import sexp
from .layout import COPPER, Placement
from .library import Library
from .routing import RoutingResult
from .sexp import Symbol, child, children, mm, node, set_child, uid
from .spec import BoardDesign, BoardRules, Component, DesignError, Pin, Point


@dataclass(frozen=True)
class NetPin:
    net: str
    function: str | None
    pin_type: str | None


@dataclass(frozen=True)
class SchematicNetlist:
    connections: dict[Pin, NetPin]
    fields: dict[str, dict[str, str]]


def load_netlist_xml(path: Path) -> ET.Element:
    root = ET.parse(path).getroot()
    if root.tag != "export" or root.find("components") is None or root.find("nets") is None:
        raise DesignError("invalid KiCad XML netlist")
    return root


def verify_source_connectivity(source: Path, final: Path, source_labels: list[str]) -> None:
    def inventory(path: Path):
        root = load_netlist_xml(path)
        parts = {}
        for item in root.findall("./components/comp"):
            ref = item.attrib["ref"]
            if ref.startswith("#"):
                continue
            if ref in parts:
                raise DesignError(f"KiCad 网表含重复位号 {ref}")
            parts[ref] = (
                item.findtext("value", ""),
                item.findtext("./fields/field[@name='LCSC Part']", ""),
                item.findtext("./fields/field[@name='MPN']", ""),
                {pin.attrib["num"] for pin in item.findall("./units/unit/pins/pin")},
                {entry.get("name") for entry in item.findall("property")} & {"dnp", "exclude_from_board"},
            )
        connections, no_connects, seen = {}, set(), set()
        for net in root.findall("./nets/net"):
            name = net.attrib["name"]
            nodes = [node for node in net.findall("node") if node.attrib["ref"] in parts]
            pins = frozenset((node.attrib["ref"], node.attrib["pin"]) for node in nodes)
            if len(pins) != len(nodes) or seen & pins:
                raise DesignError(f"KiCad 网表含重复的引脚连接，见 {name}")
            seen.update(pins)
            generated = re.fullmatch(r"(?:[^/]*/)*((?:Net|unconnected)-\(.+\))", name)
            named = generated is None or name in source_labels or generated[1] in source_labels
            if pins and (len(pins) > 1 or named):
                for pin in pins:
                    connections[pin] = (pins, name if named else None)
            no_connects.update((node.attrib["ref"], node.attrib["pin"]) for node in nodes
                               if "+no_connect" in node.get("pintype", ""))
        return parts, connections, no_connects

    before, old_nets, old_nc = inventory(source)
    after, new_nets, new_nc = inventory(final)
    differences = [f"{ref} 位号新增或移除" for ref in sorted(before.keys() ^ after.keys())]
    for ref in sorted(before.keys() & after.keys()):
        value, code, mpn, pins, flags = before[ref]
        new_value, new_code, new_mpn, new_pins, new_flags = after[ref]
        if (value != new_value or (code and code != new_code) or (mpn and mpn.casefold() != new_mpn.casefold())
                or (pins and pins != new_pins) or flags != new_flags):
            differences.append(f"{ref} 的值、订货型号、料号、物理引脚或 DNP/PCB 标记发生变化")
    for ref, pin in sorted(old_nets.keys() | new_nets.keys()):
        old_pins, old_name = old_nets.get((ref, pin), (None, None))
        new_pins, new_name = new_nets.get((ref, pin), (None, None))
        if old_pins != new_pins or (old_name is not None and old_name != new_name):
            differences.append(f"{ref}.{pin} 网络或端点发生变化（{old_name!r} → {new_name!r}）")
    differences.extend(f"{ref}.{pin} 的明确未连接标记发生变化" for ref, pin in sorted(old_nc ^ new_nc))
    if differences:
        raise DesignError("仅整理版面时检测到电气变化：" + "；".join(differences[:20]))


def read_netlist(path: Path, project: str, rules: BoardRules, library: Library,
                 placements: dict[str, tuple[Point, int]],
                 sheet_paths: dict[tuple[str, str], tuple[str, str]]) -> tuple[BoardDesign, SchematicNetlist]:
    root = load_netlist_xml(path)
    parts = {}
    pin_numbers = {}
    fields = {}
    excluded = set()
    for item in root.findall("./components/comp"):
        ref = item.get("ref")
        if not ref or ref in parts or ref in excluded:
            raise DesignError(f"invalid or duplicate component reference {ref!r} in KiCad netlist")
        if ref.startswith("#") or item.find("property[@name='exclude_from_board']") is not None:
            excluded.add(ref)
            continue
        footprint_id = item.findtext("footprint")
        if not footprint_id:
            raise DesignError(f"{ref}: assign a footprint in the schematic or use --schematic-only")
        units = item.findall("./units/unit")
        sheet = item.find("sheetpath")
        if len(units) != 1:
            raise DesignError(f"{ref}: PCB generation requires a single-unit component")
        exported_path = sheet.get("tstamps", "").strip("/") if sheet is not None else ""
        names = sheet.get("names", "") if sheet is not None else ""
        root_name = names.strip("/").partition("/")[0]
        connection = sheet_paths.get((root_name, exported_path)) or sheet_paths.get(("", exported_path))
        if connection is None:
            raise DesignError(f"{ref}: unknown schematic sheet path {names!r} ({exported_path}) in netlist")
        instance_path, sheet_file = connection
        try:
            symbol_id = UUID(item.findtext("tstamps", ""))
        except ValueError as error:
            raise DesignError(f"{ref}: invalid schematic symbol UUID") from error
        numbers = {pin.attrib["num"] for pin in units[0].findall("./pins/pin")}
        footprint = library.load_footprint(footprint_id)
        pads = {pad.number for pad in footprint.pads if pad.number and pad.kind != "np_thru_hole"}
        if numbers != pads:
            raise DesignError(f"{ref}: schematic pins {sorted(numbers)} and footprint pads {sorted(pads)} differ")
        position, rotation = placements.get(ref, (None, 0))
        parts[ref] = Component(ref, footprint_id, item.findtext("value", ""), f"{instance_path}/{symbol_id}",
                               position, rotation, sheet_file)
        pin_numbers[ref] = numbers
        fields[ref] = {field.attrib["name"]: field.text or "" for field in item.findall("./fields/field")}

    if not 2 <= len(parts) <= 16:
        raise DesignError("PCB generation requires 2 to 16 on-board components")
    if unknown := placements.keys() - parts.keys():
        raise DesignError(f"placement references unknown on-board parts: {', '.join(sorted(unknown))}")

    connections = {}
    for net in root.findall("./nets/net"):
        name = net.attrib["name"]
        for item in net.findall("node"):
            pin = Pin(ref=item.attrib["ref"], pin=item.attrib["pin"])
            if pin.ref in excluded or pin.ref.startswith("#"):
                continue
            if pin.pin not in pin_numbers.get(pin.ref, ()):
                raise DesignError(f"unknown pin {pin} in schematic netlist")
            if pin in connections:
                raise DesignError(f"{pin} appears in multiple schematic netlist entries")
            connections[pin] = NetPin(name, item.get("pinfunction"), item.get("pintype"))
    return BoardDesign(project, rules, list(parts.values())), SchematicNetlist(connections, fields)


USER_LAYERS = ((9, "F.Adhes"), (11, "B.Adhes"), (13, "F.Paste"), (15, "B.Paste"),
               (5, "F.SilkS"), (7, "B.SilkS"), (1, "F.Mask"), (3, "B.Mask"),
               (17, "Dwgs.User"), (19, "Cmts.User"), (21, "Eco1.User"), (23, "Eco2.User"),
               (25, "Edge.Cuts"), (27, "Margin"), (31, "F.CrtYd"), (29, "B.CrtYd"),
               (35, "F.Fab"), (33, "B.Fab"))


def stamp_nested_items(item: list, project: str, ref: str, path: str = "") -> None:
    item[:] = [value for value in item if not isinstance(value, list) or value[0] != Symbol("tstamp")]
    if (child(item, "uuid") is not None or str(item[0]).startswith("fp_") or
            item[0] in {Symbol("pad"), Symbol("property")}):
        set_child(item, "uuid", uid(project, "footprint", ref, path))
    for index, value in enumerate(item):
        if isinstance(value, list):
            stamp_nested_items(value, project, ref, f"{path}/{index}")


def board_footprint(placement: Placement, spec: BoardDesign, netlist: SchematicNetlist) -> list:
    part = placement.part
    footprint = deepcopy(placement.footprint.tree)
    stamp_nested_items(footprint, spec.name, part.ref)
    footprint[1] = part.footprint
    replaced = {Symbol(name) for name in ("version", "generator", "generator_version", "at", "uuid")}
    footprint[:] = [item for item in footprint if not isinstance(item, list) or item[0] not in replaced]
    # KiCad applies the placement while it reads the footprint's child geometry.
    footprint[2:2] = [node("uuid", uid(spec.name, "footprint", part.ref)),
                      node("at", *map(mm, placement.at), part.rotation)]
    set_child(footprint, "path", part.symbol_path)
    set_child(footprint, "sheetfile", part.sheet_file or f"{spec.name}.kicad_sch")
    fields = {prop[1]: prop for prop in children(footprint, "property")}
    schematic_fields = {name: value for name, value in netlist.fields[part.ref].items() if name != "Footprint"}
    for name, value in {**schematic_fields, "Reference": part.ref, "Value": part.value}.items():
        if name in fields:
            fields[name][2] = value
        else:
            footprint.append(node("property", name, value, node("at", 0, 0, 0), node("hide", Symbol("yes")),
                                  node("layer", "F.Fab"), node("uuid", uid(spec.name, part.ref, name)),
                                  node("effects", node("font", node("size", 1, 1), node("thickness", 0.15)))))

    # Pads and text use local positions and absolute angles in a placed footprint.
    for item in [*children(footprint, "property"), *children(footprint, "fp_text"), *children(footprint, "pad")]:
        position = child(item, "at")
        if position is not None:
            _, px, py, *angles = position
            set_child(item, "at", px, py, ((angles[0] if angles else 0) + part.rotation) % 360)
    for pad, geometry in zip(children(footprint, "pad"), placement.pads, strict=True):
        connection = netlist.connections.get(geometry.pin)
        if connection is not None:
            set_child(pad, "net", connection.net)
            if connection.function is not None:
                set_child(pad, "pinfunction", connection.function)
            if connection.pin_type is not None:
                set_child(pad, "pintype", connection.pin_type)
    return footprint


def write_board(path: Path, spec: BoardDesign, placements: list[Placement],
                netlist: SchematicNetlist, route: RoutingResult) -> None:
    project = spec.name
    rules = spec.board
    signal, user = Symbol("signal"), Symbol("user")
    layers = node("layers", [0, "F.Cu", signal], [2, "B.Cu", signal],
                  *[[number, layer, user] for number, layer in USER_LAYERS])
    board = node("kicad_pcb", node("version", 20260206), node("generator", "eda_agent"),
                 node("generator_version", "0.1"), node("general", node("thickness", 1.6)),
                 node("paper", "A4"), layers, node("setup", node("pad_to_mask_clearance", 0)),
                 *[board_footprint(placement, spec, netlist) for placement in placements],
                 node("gr_rect", node("start", 0, 0), node("end", mm(rules.width), mm(rules.height)),
                      node("stroke", node("width", 0.05), node("type", Symbol("solid"))),
                      node("fill", Symbol("no")), node("layer", "Edge.Cuts"),
                      node("uuid", uid(project, "outline"))))
    for index, segment in enumerate(route.segments):
        board.append(node("segment", node("start", *segment.start), node("end", *segment.end),
                          node("width", mm(rules.track_width)), node("layer", COPPER[segment.layer]),
                          node("net", segment.net), node("uuid", uid(project, "track", index))))
    for index, via in enumerate(route.vias):
        board.append(node("via", node("at", *via.at), node("size", mm(rules.via_diameter)),
                          node("drill", mm(rules.via_drill)), node("layers", *COPPER),
                          node("net", via.net), node("uuid", uid(project, "via", index))))
    sexp.write(path, board)


def verify_board_netlist(path: Path, spec: BoardDesign, netlist: SchematicNetlist) -> None:
    footprints = children(sexp.read(path), "footprint")
    indexed = {}
    for footprint in footprints:
        fields = {item[1]: item[2] for item in children(footprint, "property")}
        ref = fields.get("Reference")
        if not ref or ref in indexed:
            raise DesignError(f"PCB has a missing or duplicate footprint reference {ref!r}")
        indexed[ref] = (footprint, fields)
    if set(indexed) != {part.ref for part in spec.components}:
        raise DesignError("PCB footprints do not match the components in the KiCad netlist")

    actual_nets = {}
    for part in spec.components:
        footprint, fields = indexed[part.ref]
        if (footprint[1] != part.footprint or fields.get("Value") != part.value or
                child(footprint, "path") != node("path", part.symbol_path)):
            raise DesignError(f"PCB footprint ID, value or sheet instance differs from the schematic for {part.ref}")
        for name, value in netlist.fields[part.ref].items():
            if name != "Footprint" and fields.get(name) != value:
                raise DesignError(f"PCB field {name!r} differs from the schematic for {part.ref}")
        for pad in children(footprint, "pad"):
            if (net := child(pad, "net")) is not None:
                actual_nets[Pin(part.ref, pad[1])] = net[1]
    expected_nets = {pin: connection.net for pin, connection in netlist.connections.items()}
    if actual_nets != expected_nets:
        wrong = sorted(str(pin) for pin in actual_nets.keys() | expected_nets.keys()
                       if actual_nets.get(pin) != expected_nets.get(pin))
        raise DesignError(f"PCB pad nets differ from the KiCad netlist for {', '.join(wrong)}")
