from collections import defaultdict
from dataclasses import dataclass, field
from functools import cache
from heapq import heappop, heappush
from math import dist, hypot, isclose

from shapely import LineString, Point as GeoPoint, STRtree

from .layout import Pad, Placement
from .sexp import mm
from .spec import BoardRules, Pin, Point


GridPoint = tuple[int, int, int]
MOVES = ((1, 0), (0, 1), (-1, 0), (0, -1), (1, 1), (-1, 1), (-1, -1), (1, -1))
SEARCH_LIMIT = 25000


@dataclass(frozen=True)
class Segment:
    net: str
    layer: int
    start: Point
    end: Point


@dataclass(frozen=True)
class Via:
    net: str
    at: Point


@dataclass
class RoutingResult:
    segments: list[Segment] = field(default_factory=list)
    vias: list[Via] = field(default_factory=list)
    unrouted: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Strategy:
    grid: float
    margin: float
    longest_first: bool = False


STRATEGIES = (Strategy(0.5, 0.06), Strategy(0.5, 0.12, True), Strategy(0.25, 0.08),
              Strategy(0.25, 0.02))


def route(placements: list[Placement], pin_nets: dict[Pin, str], rules: BoardRules,
          strategy: Strategy) -> RoutingResult:
    pads = [pad for placement in placements for pad in placement.pads]
    groups = defaultdict(list)
    for pad in pads:
        if pad.pin in pin_nets:
            groups[pin_nets[pad.pin]].append(pad)

    nets = sorted(groups, key=lambda name: (
        max(dist(a.center, b.center) for a in groups[name] for b in groups[name]), name,
    ), reverse=strategy.longest_first)
    result = RoutingResult()
    for net in nets:
        targets = groups[net].copy()
        connected = [targets.pop(0)]
        while targets:
            source, target = min(((a, b) for a in connected for b in targets),
                                 key=lambda pair: dist(pair[0].center, pair[1].center))
            targets.remove(target)
            path = find_path(source, target, net, pads, pin_nets, result, rules, strategy)
            if path is None:
                result.unrouted.append(f"{net}: {source.pin} -> {target.pin}")
                continue
            add_path(result, net, path)
            connected.append(target)
    return result


def find_path(source: Pad, target: Pad, net: str, pads: list[Pad], pin_nets: dict[Pin, str],
              result: RoutingResult, rules: BoardRules, strategy: Strategy) -> list[tuple[Point, int]] | None:
    clearance = rules.clearance + strategy.margin
    track_radius, via_radius = rules.track_width / 2, rules.via_diameter / 2
    obstacles = [[pad.shape for pad in pads if layer in pad.layers and pin_nets.get(pad.pin) != net]
                 for layer in (0, 1)]
    for segment in result.segments:
        if segment.net != net:
            obstacles[segment.layer].append(LineString([segment.start, segment.end]).buffer(track_radius))
    via_obstacles = [pad.shape for pad in pads]
    for via in result.vias:
        shape = GeoPoint(via.at).buffer(via_radius)
        via_obstacles.append(shape)
        if via.net != net:
            for layer in (0, 1):
                obstacles[layer].append(shape)
    tracks = [STRtree(layer) for layer in obstacles]
    vias = STRtree(via_obstacles)

    def inside(point: Point, radius: float) -> bool:
        margin = rules.edge_clearance + radius + strategy.margin
        x, y = point
        return margin <= x <= rules.width - margin and margin <= y <= rules.height - margin

    def allows_trace(start: Point, end: Point, layer: int) -> bool:
        if not inside(start, track_radius) or not inside(end, track_radius):
            return False
        line = GeoPoint(start) if start == end else LineString([start, end])
        return tracks[layer].query(line, predicate="dwithin", distance=track_radius + clearance).size == 0

    def allows_via(point: Point) -> bool:
        if not inside(point, via_radius):
            return False
        center = GeoPoint(point)
        distance = via_radius + clearance
        return (vias.query(center, predicate="dwithin", distance=distance).size == 0 and
                all(tree.query(center, predicate="dwithin", distance=distance).size == 0 for tree in tracks))

    dx, dy = (abs(a - b) for a, b in zip(source.center, target.center))
    if dx == 0 or dy == 0 or isclose(dx, dy):
        for layer in sorted(set(source.layers) & set(target.layers)):
            if allows_trace(source.center, target.center, layer):
                return [(source.center, layer), (target.center, layer)]

    grid = strategy.grid

    def position(point: GridPoint) -> Point:
        return point[0] * grid, point[1] * grid

    def entries(pad: Pad) -> dict[GridPoint, float]:
        cx, cy = (round(axis / grid) for axis in pad.center)
        candidates = ((cx + dx, cy + dy, layer) for layer in pad.layers
                      for dx in (-1, 0, 1) for dy in (-1, 0, 1))
        return {point: dist(pad.center, position(point)) for point in candidates
                if allows_trace(pad.center, position(point), point[2])}

    starts, goals = entries(source), entries(target)
    if not starts or not goals:
        return None

    @cache
    def node_is_free(point: GridPoint) -> bool:
        at = position(point)
        return allows_trace(at, at, point[2])

    def neighbors(point: GridPoint):
        x, y, layer = point
        at = position(point)
        for dx, dy in MOVES:
            neighbor = x + dx, y + dy, layer
            if node_is_free(neighbor) and allows_trace(at, position(neighbor), layer):
                yield neighbor, hypot(dx, dy) * grid
        if allows_via(at):
            yield (x, y, 1 - layer), 5.0

    parents: dict[GridPoint, GridPoint] = {}
    distances = dict(starts)
    queue = []
    for point, cost in starts.items():
        heappush(queue, (cost + dist(position(point), target.center), cost, point))

    expanded = 0
    while queue and expanded < SEARCH_LIMIT:
        _, cost, point = heappop(queue)
        if cost != distances[point]:
            continue
        if point in goals:
            path = [(target.center, point[2]), (position(point), point[2])]
            while point in parents:
                point = parents[point]
                path.append((position(point), point[2]))
            path.append((source.center, point[2]))
            return list(reversed(path))
        expanded += 1
        for neighbor, step_cost in neighbors(point):
            new_cost = cost + step_cost
            if new_cost < distances.get(neighbor, float("inf")):
                distances[neighbor] = new_cost
                parents[neighbor] = point
                estimate = dist(position(neighbor), target.center)
                heappush(queue, (new_cost + estimate, new_cost, neighbor))
    return None


def add_path(result: RoutingResult, net: str, path: list[tuple[Point, int]]) -> None:
    compact: list[tuple[Point, int]] = []
    for point, layer in path:
        point = mm(point[0]), mm(point[1])
        if compact and compact[-1] == (point, layer):
            continue
        if len(compact) >= 2 and compact[-2][1] == compact[-1][1] == layer:
            a, b = compact[-2][0], compact[-1][0]
            ab = b[0] - a[0], b[1] - a[1]
            bc = point[0] - b[0], point[1] - b[1]
            if abs(ab[0] * bc[1] - ab[1] * bc[0]) < 1e-9 and ab[0] * bc[0] + ab[1] * bc[1] > 0:
                compact.pop()
        compact.append((point, layer))

    for (start, first_layer), (end, second_layer) in zip(compact, compact[1:]):
        if first_layer == second_layer:
            segment = Segment(net, first_layer, start, end)
            reverse = Segment(net, first_layer, end, start)
            if segment not in result.segments and reverse not in result.segments:
                result.segments.append(segment)
        else:
            result.vias.append(Via(net, start))
