"""Check the unambiguous form of a ground-referenced LED indicator.

The imported symbol and numbered pads are CAD evidence, not a manufacturer
pinout. This guard does not infer polarity for GPIO sinks, clamps, negative
rails, or general diode circuits, and never silently swaps an endpoint.
"""
import re
from collections import Counter, defaultdict
from types import SimpleNamespace

from .materials import properties
from .schematic_drawing import symbol_pins
from .spec import DesignError


def _pins(part):
    pins = [p for p in symbol_pins(part) if p["style"] <= 1]
    numbers = [str(p["number"]) for p in pins]
    pads = Counter(str(row[1]) for row in part.footprint_geometry.elements()
                   if str(row[0]) == "pad" and row[1])
    if len(set(numbers)) != 2 or len(numbers) != 2 or pads != Counter(numbers):
        return {}
    return {str(p["number"]): str(p["name"]).strip().upper() for p in pins}


def _rail(name):
    name = name.rsplit("/", 1)[-1].upper()
    if name in {"GND", "0V"}:
        return -1
    # Require an explicit positive, numeric supply; not arbitrary VCC/VOUT or LED net names.
    if re.fullmatch(r"\+(?:[1-9]V[0-9]|[1-9][0-9]*(?:\.[0-9]+)?V)(?:_[A-Z0-9]+)*", name):
        return 1
    return 0


def reversed_indicators(drawing, materials):
    by_ref = defaultdict(list)
    for placed in drawing.placements:
        by_ref[placed.ref].append(placed)
    owners = defaultdict(list)
    for index, net in enumerate(drawing.nets):
        for endpoint in net.pins:
            owners[endpoint].append(index)
    no_connects = set(drawing.no_connects)

    def network(endpoint):
        hits = owners[endpoint]
        return hits[0] if len(hits) == 1 and endpoint not in no_connects else None

    def through_resistor(index, endpoint):
        path = drawing.nets[index]
        if path.shared or _rail(path.name) or len(path.pins) != 2:
            return 0
        peer = next((other for other in path.pins if other != endpoint), None)
        if not peer or network(peer) != index or len(by_ref[peer[0]]) != 1:
            return 0
        resistor = materials.parts.get(by_ref[peer[0]][0].part)
        if resistor is None or properties(resistor.symbol).get("Reference", "").upper() != "R":
            return 0
        pins = _pins(resistor)
        if len(pins) != 2 or peer[1] not in pins:
            return 0
        far = network((peer[0], next(p for p in pins if p != peer[1])))
        return _rail(drawing.nets[far].name) if far is not None else 0

    for ref, placed in by_ref.items():
        if len(placed) != 1:
            continue
        part = materials.parts.get(placed[0].part)
        if part is None or properties(part.symbol).get("Reference", "").upper() != "LED":
            continue
        pins = _pins(part)
        anode = [p for p, name in pins.items() if name in {"A", "ANODE"}]
        cathode = [p for p, name in pins.items() if name in {"K", "CATHODE"}]
        if len(anode) != 1 or len(cathode) != 1:
            continue
        a, k = (ref, anode[0]), (ref, cathode[0])
        left, right = network(a), network(k)
        if left is None or right is None or left == right:
            continue
        lnet, rnet = drawing.nets[left], drawing.nets[right]
        if ((_rail(lnet.name), through_resistor(right, k)) == (-1, 1)
                or (through_resistor(left, a), _rail(rnet.name)) == (-1, 1)):
            yield ref, (f"{ref} {part.code} {part.mpn}：导入符号与封装的物理脚 {a[1]} (A) 接 {lnet.name}，"
                   f"脚 {k[1]} (K) 接 {rnet.name}；串联电阻路径使 A 在低侧、K 在正电源侧。"
                   "请先复核准确厂家型号的极性图与焊盘编号；若一致，只修正这两个端点以正向偏置，"
                   "不要改变共享接口、邻居或料号。若证据冲突，明确返回具体证据缺口，不得按通用脚序猜测。")


def validate(drawing, materials):
    if issues := [message for _, message in reversed_indicators(drawing, materials)]:
        raise DesignError("电源指示支路物理引脚不符：" + "；".join(issues))


def exported_issues(xml, materials):
    # Use XML instance references and physical endpoints, never the agent's report prose.
    components = defaultdict(list)
    for comp in xml.findall("./components/comp"):
        ref = comp.get("ref")
        code = comp.findtext("./fields/field[@name='LCSC Part']")
        mpn = comp.findtext("./fields/field[@name='MPN']")
        if ref:
            components[ref].append((code, mpn))
    placements = []
    for ref, rows in components.items():
        if len(rows) != 1:
            continue
        code, mpn = rows[0]
        part = materials.parts.get(code)
        if part is not None and part.mpn == mpn:
            placements.append(SimpleNamespace(ref=ref, part=code))
    # Virtual symbols are not series components. Unknown physical peers are still
    # in the graph, so they prevent identifying ambiguous intermediate branches.
    nets, no_connects = [], []
    for net in xml.findall("./nets/net"):
        name = net.get("name", "")
        nodes = []
        for node in net.findall("node"):
            ref, pin = node.get("ref", ""), node.get("pin", "")
            if not ref or not pin or ref.startswith("#"):
                continue
            endpoint = ref, pin
            if "no_connect" in node.get("pintype", "").split("+"):
                no_connects.append(endpoint)
            else:
                nodes.append(endpoint)
        nets.append(SimpleNamespace(name=name, pins=nodes, shared=not name.startswith("/")))
    drawing = SimpleNamespace(placements=placements, nets=nets, no_connects=no_connects)
    return list(reversed_indicators(drawing, materials))
