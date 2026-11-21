from collections import Counter, defaultdict
from collections.abc import Iterable
from itertools import pairwise
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING

from . import sexp
from .materials import instance_reference, properties
from .schematic_project import SchematicProject, SchematicSnapshot, SheetPage
from .spec import DesignError, Point

if TYPE_CHECKING:
    from .schematic_layout import LayoutComponent, LayoutPlan, LayoutSheet


Pose = tuple[Point, int, str]
Segment = tuple[Point, Point]
LABEL_KINDS = ("label", "global_label", "hierarchical_label")


def _transform(x: float, y: float, rotation: int, mirror: str) -> Point:
    # Library coordinates are y-up. Schematic coordinates are y-down.
    dx, dy = {0: (x, -y), 90: (-y, -x), 180: (-x, y), 270: (y, x)}[rotation]
    if mirror == "x":
        return dx, -dy
    if mirror == "y":
        return -dx, dy
    return dx, dy


def pin_pose(component: "LayoutComponent", x: float, y: float, angle: int) -> tuple[Point, int]:
    """Return the KiCad pin connection point and outward angle, with 90 degrees pointing up."""
    dx, dy = _transform(x, y, component.rotation, component.mirror)
    # The library pin angle points from the connection point toward the symbol body.
    outward = {0: (-1, 0), 90: (0, -1), 180: (1, 0), 270: (0, 1)}[angle]
    direction = _transform(*outward, component.rotation, component.mirror)
    degrees = {(1, 0): 0, (0, -1): 90, (-1, 0): 180, (0, 1): 270}[direction]
    return _point(component.at[0] + dx, component.at[1] + dy), degrees


def _point(x: float, y: float) -> Point:
    return sexp.mm(x), sexp.mm(y)


def _position(item: list, name: str = "at") -> Point:
    entry = sexp.child(item, name) or []
    if len(entry) < 3 or not all(isinstance(value, (int, float)) and isfinite(value) for value in entry[1:3]):
        raise DesignError(f"invalid {name} coordinates on schematic {item[0]}")
    return _point(entry[1], entry[2])


def _rotation(item: list) -> int:
    at = sexp.child(item, "at") or []
    if len(at) < 4 or not isinstance(at[3], (int, float)) or not isfinite(at[3]):
        raise DesignError(f"invalid rotation on schematic {item[0]}")
    return at[3] % 360


def _bounds(a: Point, b: Point) -> tuple[float, float, float, float]:
    return min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])


def _component_findings(sheet: "LayoutSheet", tree: list, pages: list[SheetPage], project: str) -> list[str]:
    components = []
    by_reference = defaultdict(list)
    for symbol in sexp.children(tree, "symbol"):
        fallback_ref = properties(symbol).get("Reference", "?")
        unit = (sexp.child(symbol, "unit") or [None, 1])[1] or 1
        refs = {instance_reference(symbol, page, project) or fallback_ref for page in pages}
        symbol_id = sexp.child(symbol, "lib_id")[1]
        if symbol_id.startswith("power:") and all(ref.startswith(("#PWR", "#FLG")) for ref in refs):
            continue
        mirror = sexp.child(symbol, "mirror")
        pose: Pose = (_position(symbol), _rotation(symbol), str(mirror[1]) if mirror else "none")
        for ref in refs:
            by_reference[ref, unit].append(len(components))
        components.append((refs, unit, pose))

    findings = []
    assigned = set()
    for block in sheet.blocks:
        for component in block.components:
            ref = f"{component.ref} unit {component.unit}"
            matching = by_reference[component.ref, component.unit]
            if not matching:
                findings.append(f"{ref} is missing from the sheet")
                continue
            if len(matching) > 1:
                findings.append(f"{ref} appears more than once on the sheet")
            assigned.update(matching)
            expected = (_point(*component.at), component.rotation, component.mirror)
            for index in matching:
                actual = components[index][2]
                if actual != expected:
                    findings.append(f"{ref} pose expected {expected}, found {actual} (point, rotation, mirror)")

    for index, (refs, unit, pose) in enumerate(components):
        if index not in assigned:
            findings.append(f"unplanned component {'/'.join(sorted(refs))} unit {unit} at {pose[0]}")
    return findings


def _merged_ranges(ranges: list[tuple[float, float]]) -> list[tuple[float, float]]:
    merged: list[tuple[float, float]] = []
    for low, high in sorted(ranges):
        if merged and low <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(high, merged[-1][1]))
        else:
            merged.append((low, high))
    return merged


def _wire_coverage(segments: Iterable[Segment]) -> tuple[dict, set[Segment]]:
    lines = defaultdict(list)
    invalid = set()
    for a, b in segments:
        if a == b:
            invalid.add((a, b))
        elif a[0] == b[0]:
            lines["x", a[0]].append((min(a[1], b[1]), max(a[1], b[1])))
        elif a[1] == b[1]:
            lines["y", a[1]].append((min(a[0], b[0]), max(a[0], b[0])))
        else:
            invalid.add(tuple(sorted((a, b))))
    return {line: _merged_ranges(ranges) for line, ranges in lines.items()}, invalid


def _wire_findings(sheet: "LayoutSheet", tree: list) -> list[str]:
    expected_segments = (pair for wire in sheet.wires for pair in pairwise(_point(*point) for point in wire.points))
    expected, _ = _wire_coverage(expected_segments)
    segments = []
    for wire in sexp.children(tree, "wire"):
        points = [_point(*xy[1:3]) for xy in sexp.children(sexp.child(wire, "pts") or [], "xy")]
        if len(points) != 2:
            raise DesignError("each native KiCad wire must have two endpoints; split longer paths into segments")
        segments.append((points[0], points[1]))
    actual, invalid = _wire_coverage(segments)
    findings = [f"invalid wire segment {a} to {b}" for a, b in sorted(invalid)]
    # Comparing collinear coverage permits KiCad to split a segment at a junction.
    for axis, fixed in sorted(expected.keys() | actual.keys()):
        wanted = expected.get((axis, fixed), [])
        drawn = actual.get((axis, fixed), [])
        if wanted != drawn:
            varying = "y" if axis == "x" else "x"
            findings.append(f"wire coverage at {axis}={fixed} mm along {varying}: expected {wanted}, found {drawn}")
    return findings


def _count_findings(expected: Counter, actual: Counter, noun: str) -> list[str]:
    findings = []
    for difference, action in ((expected - actual, "missing planned"), (actual - expected, "unplanned")):
        for item, count in sorted(difference.items()):
            suffix = f" ({count} occurrences)" if count > 1 else ""
            findings.append(f"{action} {noun} {item}{suffix}")
    return findings


def _check_sheet(sheet: "LayoutSheet", tree: list, pages: list[SheetPage], project: str) -> list[str]:
    findings = []
    paper = sexp.child(tree, "paper") or sexp.child(tree, "page") or [None, "A4"]
    orientation = "portrait" if any(str(item) == "portrait" for item in paper[2:]) else "landscape"
    if (paper[1], orientation) != (sheet.paper, sheet.orientation):
        findings.append(f"paper expected {sheet.paper} {sheet.orientation}, found {paper[1]} {orientation}")

    rectangles = {_bounds(_position(rectangle, "start"), _position(rectangle, "end"))
                  for rectangle in sexp.children(tree, "rectangle")}
    titles = {(text[1], _position(text)) for text in sexp.children(tree, "text") if _rotation(text) == 0}
    for block in sheet.blocks:
        bounds = _bounds(_point(*block.bounds[:2]), _point(*block.bounds[2:]))
        if bounds not in rectangles:
            findings.append(f"module {block.name!r} needs a rectangle with bounds {bounds}")
        title_at = _point(*block.title_at)
        if (block.name, title_at) not in titles:
            findings.append(f"module {block.name!r} needs a horizontal title at {title_at}")

    findings.extend(_component_findings(sheet, tree, pages, project))
    expected_labels = Counter((label.kind, label.name, _point(*label.at), label.rotation) for label in sheet.labels)
    actual_labels = Counter((kind, label[1], _position(label), _rotation(label))
                            for kind in LABEL_KINDS for label in sexp.children(tree, kind))
    findings.extend(_count_findings(expected_labels, actual_labels, "label"))
    expected_no_connects = Counter(_point(*marker.at) for marker in sheet.no_connects)
    actual_no_connects = Counter(_position(marker) for marker in sexp.children(tree, "no_connect"))
    findings.extend(_count_findings(expected_no_connects, actual_no_connects, "no-connect marker"))
    findings.extend(_wire_findings(sheet, tree))
    return findings


def check_layout(plan: "LayoutPlan", project: SchematicProject, snapshot: SchematicSnapshot) -> list[str]:
    """Compare the drawn KiCad geometry to the plan for all physical schematic sheets."""
    planned = {Path(sheet.file): sheet for sheet in plan.sheets}
    findings = [f"missing planned sheet {file.as_posix()}" for file in sorted(planned.keys() - snapshot.files.keys())]
    findings.extend(f"unplanned sheet {file.as_posix()}" for file in sorted(snapshot.files.keys() - planned.keys()))
    pages_by_file = defaultdict(list)
    for page in snapshot.pages:
        pages_by_file[page.file].append(page)
    for file in sorted(planned.keys() & snapshot.files.keys()):
        tree = sexp.parse(snapshot.files[file].source)
        try:
            issues = _check_sheet(planned[file], tree, pages_by_file[file], project.name)
        except DesignError as error:
            issues = [str(error)]
        findings.extend(f"{file.as_posix()}: {issue}" for issue in issues)
    return findings
