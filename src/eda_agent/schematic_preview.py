import json
import math
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal
from xml.etree import ElementTree as ET

from shapely.geometry import LineString, MultiLineString, box
from shapely.strtree import STRtree

from . import sexp
from .kicad import KiCad
from .materials import instance_reference, properties
from .schematic_project import SchematicProject, SchematicSnapshot, SheetPage
from .spec import DesignError


SVG = "{http://www.w3.org/2000/svg}"
COORDINATE = re.compile(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")
PAGE_ID = re.compile(r"Id:\s*(.+)/\d+")
Point = tuple[float, float]
Bounds = tuple[float, float, float, float]


@dataclass(frozen=True)
class PreviewPage:
    page: dict
    svg: Path
    size_mm: Point


@dataclass(frozen=True)
class PreviewFinding:
    sheet: str
    check: str
    message: str
    severity: Literal["warning", "error"]
    location: Point


@dataclass(frozen=True)
class PreviewResult:
    pdf: Path
    pages: tuple[PreviewPage, ...]
    findings: tuple[PreviewFinding, ...]
    report: Path


@dataclass(frozen=True)
class RenderedPage:
    path: Path
    number: str
    filename: str
    sheet_name: str
    bounds: Bounds
    text: tuple[tuple[str, MultiLineString], ...]


def rendered_page(path: Path) -> RenderedPage:
    try:
        root = ET.parse(path).getroot()
        x, y, width, height = map(float, root.attrib["viewBox"].split())
        if root.tag != SVG + "svg" or not all(map(math.isfinite, (x, y, width, height))) or min(width, height) <= 0:
            raise ValueError("invalid SVG dimensions")
    except (ET.ParseError, KeyError, ValueError) as error:
        raise DesignError(f"invalid KiCad preview {path.name}: {error}") from error

    page_number, filename, sheet_name = "", "", ""
    text_items = []
    # KiCad's stroke-font output places glyph paths in page coordinates. Its invisible text copies
    # enable selection and search, but only the stroked paths show the visible text positions.
    for group in root.iter(SVG + "g"):
        if group.get("class") != "stroked-text":
            continue
        content = group.findtext(SVG + "desc", "")
        if number := PAGE_ID.fullmatch(content):
            page_number = page_number or number[1]
        if content.startswith("File: "):
            filename = filename or content.removeprefix("File: ")
        if content.startswith("Sheet: "):
            sheet_name = sheet_name or content.removeprefix("Sheet: ")
        strokes = []
        for path_node in group.findall(SVG + "path"):
            for segment in path_node.get("d", "").split("M"):
                numbers = map(float, COORDINATE.findall(segment))
                coordinates = tuple(zip(numbers, numbers))
                if len(coordinates) >= 2:
                    strokes.append(coordinates)
        if strokes:
            text_items.append((content, MultiLineString(strokes)))
    return RenderedPage(path, page_number, filename, sheet_name, (x, y, x + width, y + height), tuple(text_items))


def match_page(page: SheetPage, remaining: list[RenderedPage], all_pages: dict[str, SheetPage], *,
               flat: bool) -> RenderedPage:
    ids = page.instance_path.strip("/").split("/")
    names = [all_pages["/" + "/".join(ids[:level])].name
             for level in range(1 if flat else 2, len(ids) + 1)]
    title_path = "/".join(["", *names, ""]) if names else "/"
    candidates = [item for item in remaining if Path(item.filename).name.casefold() == page.file.name.casefold()]
    for title in ([item for item in candidates if item.sheet_name == title_path and item.number == page.number],
                  [item for item in candidates if item.sheet_name == title_path],
                  [item for item in candidates if item.number == page.number], candidates):
        if len(title) == 1:
            return title[0]
    if len(all_pages) == 1 and len(remaining) == 1:
        return remaining[0]
    raise DesignError(f"could not identify SVG for schematic page {page.number} {page.name} ({page.file})")


def location(x: float, y: float) -> Point:
    return round(x, 3), round(y, 3)


def inspect_page(page: SheetPage, rendered: RenderedPage, source: str, project_name: str) -> list[PreviewFinding]:
    tree = sexp.parse(source)
    x1, y1, x2, y2 = rendered.bounds
    sheet_bounds = box(x1 - 0.2, y1 - 0.2, x2 + 0.2, y2 + 0.2)
    findings = []

    def record(check: str, message: str, severity: Literal["warning", "error"], x: float, y: float) -> None:
        findings.append(PreviewFinding(page.file.as_posix(), check, message, severity, location(x, y)))

    positions = {}
    for symbol in sexp.children(tree, "symbol"):
        at = sexp.child(symbol, "at")
        if at is None:
            continue
        ref = instance_reference(symbol, page, project_name) or properties(symbol).get("Reference", "?")
        x, y = at[1:3]
        if not (x1 <= x <= x2 and y1 <= y <= y2):
            record("symbol_off_page", f"Symbol {ref} is outside the sheet.", "error", x, y)
        if ref.startswith(("#PWR", "#FLG")):
            continue
        anchor = location(x, y)
        if previous := positions.get(anchor):
            record("symbol_overlap", f"Symbols {ref} and {previous} share a placement origin.", "error", x, y)
        positions[anchor] = ref
    if len(positions) >= 3:
        xs, ys = zip(*positions)
        span = ((max(xs) - min(xs)) / (x2 - x1), (max(ys) - min(ys)) / (y2 - y1))
        if max(span) > 0.45 and min(span) < 0.15:
            record("sparse_layout", "Components spread along one axis while occupying little of the other.", "warning",
                   (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)

    ink = [strokes.buffer(0.09) for _, strokes in rendered.text]
    ink_boxes = [box(*glyphs.bounds) for glyphs in ink]
    labels = STRtree(ink_boxes)
    for i, (content, strokes) in enumerate(rendered.text):
        mid = ink_boxes[i].centroid
        if not sheet_bounds.covers(strokes):
            record("text_off_page", f"Rendered text {content!r} extends outside the sheet.", "error", mid.x, mid.y)
        for j in labels.query(ink_boxes[i], predicate="intersects"):
            if j <= i:
                continue
            overlap = ink[i].intersection(ink[j])
            if overlap.area >= 0.16 and overlap.area >= 0.10 * min(ink[i].area, ink[j].area):
                point = overlap.centroid
                other = rendered.text[j][0]
                record("text_overlap", f"Rendered text {content!r} overlaps {other!r}.", "error", point.x, point.y)

    wires = []
    junctions = {location(*at[1:3]) for item in sexp.children(tree, "junction") if (at := sexp.child(item, "at"))}
    for wire in sexp.children(tree, "wire"):
        points = [tuple(xy[1:3]) for xy in sexp.children(sexp.child(wire, "pts") or [], "xy")]
        for start, end in zip(points, points[1:]):
            if start != end:
                wires.append(LineString([start, end]))
    wire_index = STRtree(wires)
    for i, wire in enumerate(wires):
        mid = wire.centroid
        if not sheet_bounds.covers(wire):
            record("wire_off_page", "Wire extends outside the sheet.", "error", mid.x, mid.y)
        if wire.length >= 0.45 * min(x2 - x1, y2 - y1):
            record("long_wire", f"Wire segment spans {wire.length:.1f} mm.", "warning", mid.x, mid.y)
        (start_x, start_y), (end_x, end_y) = wire.coords
        if not (math.isclose(start_x, end_x, abs_tol=1e-5) or math.isclose(start_y, end_y, abs_tol=1e-5)):
            record("diagonal_wire", "Wire segment is diagonal.", "warning", mid.x, mid.y)
        for j in wire_index.query(wire, predicate="crosses"):
            if j <= i:
                continue
            cross = wire.intersection(wires[j])
            if cross.geom_type == "Point" and location(cross.x, cross.y) not in junctions:
                record("wire_crossing", "Two wire segments cross without a junction.", "warning", cross.x, cross.y)
        for j in labels.query(wire, predicate="intersects"):
            hit = ink[j].intersection(wire)
            if hit.length >= 0.3:
                point = hit.centroid
                record("wire_text_overlap", f"Wire crosses rendered text {rendered.text[j][0]!r}.",
                       "warning", point.x, point.y)
    return findings


def render_and_inspect(kicad: KiCad, project: SchematicProject, snapshot: SchematicSnapshot, *,
                       attempt: int = 1) -> PreviewResult:
    directory = project.output / "preview" / f"attempt-{attempt:02d}"
    pdf, svgs = kicad.export_schematic_plots(project.output / project.primary, directory, attempt)
    if len(svgs) != len(snapshot.pages):
        raise DesignError(f"KiCad exported {len(svgs)} SVG previews for {len(snapshot.pages)} schematic pages")
    remaining = [rendered_page(svg) for svg in svgs]
    all_pages = {page.instance_path: page for page in snapshot.pages}
    previews, findings = [], []
    for page in snapshot.pages:
        rendered = match_page(page, remaining, all_pages, flat=len(project.roots) > 1)
        remaining.remove(rendered)
        x1, y1, x2, y2 = rendered.bounds
        previews.append(PreviewPage(page.context(), rendered.path, location(x2 - x1, y2 - y1)))
        findings.extend(inspect_page(page, rendered, snapshot.files[page.file].source, project.name))
    report = directory / "visual-review.json"
    payload = {
        "attempt": attempt,
        "pdf": pdf.relative_to(project.output).as_posix(),
        "pages": [{**asdict(entry), "svg": entry.svg.relative_to(project.output).as_posix()} for entry in previews],
        "findings": [asdict(finding) for finding in findings],
    }
    report.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return PreviewResult(pdf, tuple(previews), tuple(findings), report)
