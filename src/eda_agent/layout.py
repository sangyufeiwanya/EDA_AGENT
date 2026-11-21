from dataclasses import dataclass
from math import ceil, dist

from shapely import Point as GeoPoint, box
from shapely.affinity import rotate, translate
from shapely.geometry.base import BaseGeometry

from .library import FootprintDefinition, FootprintPad, Library
from .sexp import Symbol, child, mm
from .spec import BoardDesign, Component, DesignError, Pin, Point


COPPER = ("F.Cu", "B.Cu")
Bounds = tuple[float, float, float, float]


@dataclass(frozen=True)
class Pad:
    pin: Pin | None
    center: Point
    shape: BaseGeometry
    layers: tuple[int, ...]


@dataclass(frozen=True)
class Placement:
    part: Component
    footprint: FootprintDefinition
    at: Point
    pads: list[Pad]


def pad_shape(pad: FootprintPad) -> BaseGeometry:
    width, height = pad.size
    if pad.shape == "circle":
        return GeoPoint(0, 0).buffer(max(width, height) / 2, quad_segs=16)
    # Rectangular envelopes conservatively cover oval and roundrect pads.
    return rotate(box(-width / 2, -height / 2, width / 2, height / 2), -pad.angle, origin=(0, 0))


def footprint_bounds(footprint: FootprintDefinition, part: Component, include_silk: bool) -> Bounds:
    shapes = [translate(pad_shape(pad), *pad.at) for pad in footprint.pads]
    for graphic in footprint.tree:
        if not isinstance(graphic, list):
            continue
        layer = child(graphic, "layer")
        if layer is None or (layer[1] != "F.CrtYd" and not (include_silk and layer[1] == "F.SilkS")):
            continue
        kind = str(graphic[0])
        if kind == "fp_circle":
            center = child(graphic, "center")[1:]
            radius = dist(center, child(graphic, "end")[1:])
            x, y = center
            shapes.append(box(x - radius, y - radius, x + radius, y + radius))
            continue
        if kind in {"fp_text", "property"}:
            if child(graphic, "hide") == [Symbol("hide"), Symbol("yes")]:
                continue
            value = part.ref if graphic[2] in {"REF**", "${REFERENCE}"} else graphic[2]
            if kind == "property" and graphic[1] == "Value":
                value = part.value
            effects = child(graphic, "effects")
            font = child(effects, "font")
            _, width, height = child(font, "size")
            # Reserve room for the silkscreen glyphs, including their stroke.
            half_width = len(value) * width * 0.6 + 0.15
            half_height = height * 0.7 + 0.15
            _, x, y, *angles = child(graphic, "at")
            angle = angles[0] if angles else 0
            text_box = box(-half_width, -half_height, half_width, half_height)
            shapes.append(translate(rotate(text_box, -angle, origin=(0, 0)), x, y))
            continue
        for key in ("start", "end", "mid", "center"):
            position = child(graphic, key)
            if position is not None:
                shapes.append(GeoPoint(*position[1:]))
        if (points := child(graphic, "pts")) is not None:
            shapes.extend(GeoPoint(*xy[1:]) for xy in points[1:])
    bounds = [rotate(shape, -part.rotation, origin=(0, 0)).bounds for shape in shapes]
    return (min(b[0] for b in bounds), min(b[1] for b in bounds),
            max(b[2] for b in bounds), max(b[3] for b in bounds))


def place(spec: BoardDesign, library: Library) -> list[Placement]:
    occupied = []
    placements = {}
    margin = spec.board.edge_clearance
    # Keep explicit positions first so automatic placement works around them.
    parts = sorted(spec.components, key=lambda part: part.at is None)
    for part in parts:
        footprint = library.footprints[part.footprint]
        left, top, right, bottom = footprint_bounds(footprint, part, include_silk=part.at is None)

        def candidate_fits(x: float, y: float, spacing: float) -> bool:
            if (x + left < margin or y + top < margin or
                    x + right > spec.board.width - margin or y + bottom > spec.board.height - margin):
                return False
            return all(x + right + spacing <= a or x + left - spacing >= c or
                       y + bottom + spacing <= b or y + top - spacing >= d for a, b, c, d in occupied)

        if part.at is not None:
            at = part.at
            if not candidate_fits(*at, 0):
                raise DesignError(f"{part.ref}: placement overlaps a footprint or leaves the board area")
        else:
            at = next(((x / 2, y / 2)
                       for y in range(ceil(2 * (margin - top)), int(2 * (spec.board.height - margin - bottom)) + 1)
                       for x in range(ceil(2 * (margin - left)), int(2 * (spec.board.width - margin - right)) + 1)
                       if candidate_fits(x / 2, y / 2, 2)), None)
            if at is None:
                raise DesignError(f"{part.ref}: no room for automatic placement, increase board size or specify positions")
        x, y = at
        occupied.append((x + left, y + top, x + right, y + bottom))
        pads = []
        for pad in footprint.pads:
            center = rotate(GeoPoint(*pad.at), -part.rotation, origin=(0, 0))
            shape = translate(rotate(translate(pad_shape(pad), *pad.at), -part.rotation, origin=(0, 0)), x, y)
            pin = Pin(ref=part.ref, pin=pad.number) if pad.number and pad.kind != "np_thru_hole" else None
            layers = (0,) if pad.kind == "smd" else (0, 1)
            pads.append(Pad(pin, (mm(center.x + x), mm(center.y + y)), shape, layers))
        placements[part.ref] = Placement(part, footprint, at, pads)
    return [placements[part.ref] for part in spec.components]
