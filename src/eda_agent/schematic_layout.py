import json
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from itertools import combinations
from math import dist, isclose
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, WithJsonSchema
from shapely.geometry import LineString, Point

from .agent_backends import AgentBackend, run_structured
from .schematic_analysis import CircuitAnalysis, FunctionalPartition
from .schematic_layout_check import pin_pose
from .schematic_project import SchematicProject, new_sheet_path
from .spec import DesignError


LAYOUT_REPORT = "reports/schematic-layout.json"
PAPER_MM = {"A0": (1189, 841), "A1": (841, 594), "A2": (594, 420), "A3": (420, 297),
            "A4": (297, 210), "A5": (210, 148)}
Coordinates = Annotated[tuple[float, float], WithJsonSchema({"type": "array", "items": {"type": "number"},
                                                            "minItems": 2, "maxItems": 2})]
Bounds = Annotated[tuple[float, float, float, float], WithJsonSchema({"type": "array", "items": {"type": "number"},
                                                                    "minItems": 4, "maxItems": 4})]
Rotation = Literal[0, 90, 180, 270]
EPSILON = 0.0001


class LayoutRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class LayoutComponent(LayoutRecord):
    ref: str = Field(min_length=1)
    unit: int = Field(ge=1)
    at: Coordinates
    rotation: Rotation
    mirror: Literal["none", "x", "y"]


class LayoutBlock(LayoutRecord):
    name: str = Field(min_length=1)
    bounds: Bounds
    title_at: Coordinates
    components: list[LayoutComponent] = Field(min_length=1)


class LayoutWire(LayoutRecord):
    net: str = Field(min_length=1)
    points: list[Coordinates] = Field(min_length=2)


class LayoutLabel(LayoutRecord):
    net: str = Field(min_length=1)
    name: str = Field(min_length=1)
    kind: Literal["label", "global_label", "hierarchical_label"]
    at: Coordinates
    rotation: Rotation


class LayoutNoConnect(LayoutRecord):
    at: Coordinates


class LayoutSheet(LayoutRecord):
    file: str = Field(min_length=1)
    paper: Literal["A0", "A1", "A2", "A3", "A4", "A5"]
    orientation: Literal["landscape", "portrait"]
    blocks: list[LayoutBlock]
    wires: list[LayoutWire]
    labels: list[LayoutLabel]
    no_connects: list[LayoutNoConnect]


class LayoutPlan(LayoutRecord):
    grid_mm: Literal[0.254, 0.635, 1.27, 2.54]
    min_clearance_mm: float = Field(ge=1.27, le=25.4)
    sheets: list[LayoutSheet] = Field(min_length=1)


@dataclass(frozen=True)
class PinAnchor:
    file: str
    ref: str
    unit: int
    pin: str
    at: Coordinates
    outward_angle: int
    net: str | None
    no_connect: bool


def validate_layout(plan: LayoutPlan, project: SchematicProject, analysis: CircuitAnalysis,
                    partition: FunctionalPartition, *, layout_only: bool) -> list[PinAnchor]:
    components = {(item.ref, item.unit): item for item in analysis.components}
    instance_counts = Counter((item.source_file, item.source_uuid) for item in analysis.components if item.source_uuid)
    membership = {ref: block.name for block in partition.blocks for ref in block.component_refs}
    nets = {net.name for net in (*analysis.existing_nets, *analysis.planned_nets)}
    seen_files: set[str] = set()
    seen_components: set[tuple[str, int]] = set()
    anchors: list[PinAnchor] = []
    problems: list[str] = []

    for sheet in plan.sheets:
        file = new_sheet_path(project.output, sheet.file).as_posix()
        if file != sheet.file or file.casefold() in seen_files:
            problems.append(f"invalid or repeated sheet path {sheet.file!r}")
        seen_files.add(file.casefold())
        width, height = PAPER_MM[sheet.paper]
        if sheet.orientation == "portrait":
            width, height = height, width
        positions = {}
        poses = {}
        shared_pin_nets: dict[tuple[str, str, Coordinates], set[str]] = defaultdict(set)
        sheet_anchors: list[PinAnchor] = []
        nc_positions = {mark.at for mark in sheet.no_connects}
        grid_points: list[Coordinates] = []
        for block in sheet.blocks:
            x0, y0, x1, y1 = block.bounds
            if x1 <= x0 or y1 <= y0:
                problems.append(f"{file}: invalid bounds for {block.name}")
            grid_points.extend(((x0, y0), (x1, y1), block.title_at))
            for name, at in [(block.name, block.title_at), *((item.ref, item.at) for item in block.components)]:
                if not (x0 <= at[0] <= x1 and y0 <= at[1] <= y1):
                    problems.append(f"{file}: {name} at {at} is outside block {block.name}")
            for pose in block.components:
                grid_points.append(pose.at)
                key = (pose.ref, pose.unit)
                if key in seen_components or key not in components or membership.get(pose.ref) != block.name:
                    problems.append(f"{file}: unexpected or out-of-block component {key} in {block.name}")
                    continue
                seen_components.add(key)
                part = components[key]
                identity = (part.source_file, part.source_uuid) if part.source_uuid else key
                if instance_counts[identity] > 1 and file != part.source_file:
                    problems.append(f"{pose.ref} unit {pose.unit} shares a symbol on {part.source_file}")
                physical_pose = (pose.at, pose.rotation, pose.mirror)
                if poses.setdefault(identity, physical_pose) != physical_pose:
                    problems.append(f"{file}: shared component {pose.ref} has conflicting poses")
                if prior := positions.get(pose.at):
                    if prior[0] != identity or prior[1].rotation != pose.rotation or prior[1].mirror != pose.mirror:
                        problems.append(f"{file}: components {prior[1].ref} and {pose.ref} overlap at {pose.at}")
                else:
                    positions[pose.at] = (identity, pose)
                for pin in part.pins:
                    at, angle = pin_pose(pose, pin.x, pin.y, pin.angle)
                    net = pin.existing_net if layout_only else pin.planned_net or pin.existing_net
                    sheet_anchors.append(PinAnchor(file, pose.ref, pose.unit, pin.number, at, angle, net,
                                                   net is None and (pin.no_connect or at in nc_positions)))
                    if part.source_uuid and net is not None:
                        shared_pin_nets[part.source_uuid, pin.number, at].add(net)
        for first, second in combinations(sheet.blocks, 2):
            left, top, right, bottom = first.bounds
            x0, y0, x1, y1 = second.bounds
            dx = max(left - x1, x0 - right, 0)
            dy = max(top - y1, y0 - bottom, 0)
            if dist((0, 0), (dx, dy)) + EPSILON < plan.min_clearance_mm:
                problems.append(f"{file}: blocks {first.name} and {second.name} need more space")
        for first, second in combinations(positions.values(), 2):
            if dist(first[1].at, second[1].at) + EPSILON < plan.min_clearance_mm:
                problems.append(f"{file}: placements {first[1].ref} and {second[1].ref} need more space")
        def on_grid(value: float) -> bool:
            return isclose(value, round(value / plan.grid_mm) * plan.grid_mm, abs_tol=EPSILON)

        for point in dict.fromkeys(grid_points):
            if not all(map(on_grid, point)):
                problems.append(f"{file}: {point} is off the {plan.grid_mm:g} mm grid")
        routing_points = [*(label.at for label in sheet.labels), *(point for wire in sheet.wires for point in wire.points)]
        pin_x = {pin.at[0] for pin in sheet_anchors}
        pin_y = {pin.at[1] for pin in sheet_anchors}
        for x, y in dict.fromkeys(routing_points):
            if (not on_grid(x) and x not in pin_x) or (not on_grid(y) and y not in pin_y):
                problems.append(f"{file}: route point {(x, y)} is off grid and does not align with a pin")
        all_points = [*grid_points, *routing_points, *(pin.at for pin in sheet_anchors),
                      *(mark.at for mark in sheet.no_connects)]
        for x, y in dict.fromkeys(all_points):
            if not (5 <= x <= width - 5 and 5 <= y <= height - 5):
                problems.append(f"{file}: {(x, y)} is outside the drawable page")
        aliases = {net: net for net in nets}
        for group in shared_pin_nets.values():
            if len(group) > 1:
                keys = {aliases[name] for name in group}
                canonical = min(keys)
                aliases = {name: canonical if current in keys else current for name, current in aliases.items()}
        problems.extend(check_routes(sheet, sheet_anchors, aliases))
        anchors.extend(sheet_anchors)

    supplied = {project.primary.as_posix(), *(page["file"] for page in analysis.sheets)}
    for missing in sorted(file for file in supplied if file.casefold() not in seen_files):
        problems.append(f"missing sheet {missing}")
    for ref, unit in sorted(components.keys() - seen_components):
        problems.append(f"missing component {ref} unit {unit}")
    if problems:
        raise DesignError("布局规划校验失败\n" + "\n".join(problems))
    return anchors


def check_routes(sheet: LayoutSheet, anchors: list[PinAnchor], aliases: dict[str, str]) -> list[str]:
    problems: list[str] = []
    routes: dict[str, list[LineString]] = defaultdict(list)
    terminals: dict[Coordinates, set[str]] = defaultdict(set)
    for wire in sheet.wires:
        if wire.net not in aliases:
            problems.append(f"unknown wire net {wire.net!r}")
        net = aliases.get(wire.net, wire.net)
        for first, second in zip(wire.points, wire.points[1:]):
            if first == second or (first[0] != second[0] and first[1] != second[1]):
                problems.append(f"{wire.net}: {first} to {second} must be orthogonal and nonzero")
                continue
            routes[net].append(LineString([first, second]))
            terminals[first].add(net)
            terminals[second].add(net)
    for label in sheet.labels:
        if label.net not in aliases:
            problems.append(f"unknown label net {label.net!r}")
        terminals[label.at].add(aliases.get(label.net, label.net))
    for pin in anchors:
        if pin.net is not None:
            terminals[pin.at].add(aliases[pin.net])

    def wired(at: Coordinates, net: str) -> bool:
        return any(line.distance(Point(at)) <= EPSILON for line in routes.get(net, ()))

    for at, touching in terminals.items():
        joined = touching | {net for net in routes if wired(at, net)}
        if len(joined) > 1:
            problems.append(f"different nets touch at {at}: {', '.join(sorted(joined))}")
    nc_positions = {mark.at for mark in sheet.no_connects}
    free_pin_anchors = {pin.at for pin in anchors if pin.net is None}
    positions_by_net = {(label.at, aliases.get(label.net, label.net)) for label in sheet.labels}
    for at in sorted(nc_positions - free_pin_anchors):
        problems.append(f"NC marker at {at} does not match a free pin")
    for at in sorted(nc_positions):
        if any(wired(at, net) for net in routes) or at in terminals:
            problems.append(f"NC marker at {at} touches a planned connection")
    for pin in anchors:
        if pin.no_connect and pin.at not in nc_positions:
            problems.append(f"{pin.ref}.{pin.pin} at {pin.at} needs its confirmed NC marker")
        if pin.net is None:
            if pin.at in terminals or any(wired(pin.at, route_net) for route_net in routes):
                problems.append(f"{pin.ref}.{pin.pin} at {pin.at} touches wiring without an assigned net")
            continue
        net = aliases[pin.net]
        if (pin.at, net) not in positions_by_net and not wired(pin.at, net):
            direct = any(other.at == pin.at and aliases.get(other.net) == net and (other.ref, other.pin) != (pin.ref, pin.pin)
                         for other in anchors)
            if not direct:
                problems.append(f"{pin.ref}.{pin.pin} at {pin.at} needs its planned connection to {pin.net}")
    return [f"{sheet.file}: {problem}" for problem in problems]


def plan_schematic_layout(project: SchematicProject, analysis: CircuitAnalysis, partition: FunctionalPartition, *,
                          backend: AgentBackend, reports: Path, task: str, requirements: str, proposal: str,
                          layout_only: bool, round_number: int, feedback: list[str], previous: dict | None) -> dict:
    calls = reports / "layout-plans"
    calls.mkdir(exist_ok=True)
    context = {"project": project.name, "primary_file": project.primary.as_posix(), "task": task,
               "layout_only": layout_only, "design_requirements": requirements, "design_proposal": proposal,
               "analysis": analysis.model_dump(mode="json"), "partition": partition.model_dump(mode="json"),
               "previous_layout": previous, "visual_feedback": feedback}
    prompt = """Produce the complete schematic layout plan, in millimeters in KiCad sheet coordinates.
The top-left origin has x right and y down. Use A4 landscape when it fits. Reserve the standard
frame margins and the bottom-right title block. Use multiple reachable sheets for larger projects.
Include every existing sheet file and the primary file, even sheets with no physical components.
Include every component (ref and unit) exactly once within its assigned functional block. Repeated
instances sharing a source_uuid stay on their source file and have identical poses
on the same physical file. Use the partition block names verbatim. Align block bounds, titles and
component origins to grid_mm and maintain the declared min_clearance_mm between blocks and origins.
Give each block a title position and rectangle, with room for the symbols, their fields and wires.

For each component, use the imported symbol's real pin offsets from analysis. Native library x is
right, y is up. Apply the proposed KiCad orthogonal rotation and mirror to get the pin anchors.
For rotation 0 and no mirror, anchor = (origin_x + pin.x, origin_y - pin.y). Rotation 90 without
mirror gives (origin_x - pin.y, origin_y - pin.x). Reserve room in the outward pin direction.
Place components so their pins line up at convenient coordinates for short local orthogonal routes.
Use the grid for wire vertices and label anchors except where alignment to an actual imported pin
requires an off-grid axis. Plan each wire as exact orthogonal points and give each branch junction
the same coordinates. Put wires and labels on a known electrical net, using its exact analysis net key
in `net` and the native KiCad text in label `name`. For changes, planned_net supersedes existing_net
for that pin. In layout_only mode use existing_net. Connect every known net pin by a wire, a label at
the pin or a direct same-net pin connection. Distinct nets may cross away from all pins and vertices
with no junction. Include confirmed NC markers on the exact pin anchors. Confirm any new NC against
the design intent. For cross-sheet nets use labels with the approved scope and matching sheet ports.
Virtual power symbols, flags and hierarchy sheet symbols can be drawn at the planned net geometry.
Keep the wire paths, components and labels clear of the module titles and worksheet text. Treat the
existing schematic data as the electrical source, and address the visual feedback if supplied.
Return the structured layout only. Do not write files or modify electrical design.

"""
    for attempt in range(1, 4):
        stem = f"round-{round_number:02d}-candidate-{attempt:02d}"
        plan = None
        try:
            plan = run_structured(backend, prompt + json.dumps(context, ensure_ascii=False), LayoutPlan,
                                  cwd=project.output, schema=calls / "schema.json",
                                  response_file=calls / f"{stem}.json", log=calls / f"{stem}.log")
            anchors = validate_layout(plan, project, analysis, partition, layout_only=layout_only)
        except (DesignError, ValidationError) as error:
            (calls / f"{stem}-validation.txt").write_text(str(error), encoding="utf-8")
            context.update(validation_feedback=str(error), rejected_candidate=plan.model_dump(mode="json") if plan else None)
            continue
        payload = plan.model_dump(mode="json")
        payload["pin_anchors"] = [asdict(pin) for pin in anchors]
        (project.output / LAYOUT_REPORT).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return payload
    raise DesignError(f"三次布局候选均未通过校验，见 {calls.relative_to(project.output).as_posix()}")
