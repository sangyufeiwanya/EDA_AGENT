"""Static coverage of a reviewed switched-resistor op-amp feedback topology.

Not a stability, gain, timing or firmware proof. Only a direct resistive path
to the *same* amplifier output counts here. Never synthesize circuit edits.
"""

import json
from collections import Counter, defaultdict
from hashlib import sha256
from itertools import product
from pathlib import Path

from .board import load_netlist_xml
from .materials import MaterialLibrary, pin_signature, properties
from .schematic_blocks import BlockPlan, accepted_drawing, review_block_drawings
from .schematic_drawing import CompactDrawing
from .spec import DesignError


# Exact imported ordering identities. In particular C861508 has an upstream
# symbol prefix U, not R. Do not infer resistance from an arbitrary U or value.
_AMP = ("C110074", "OPA2192IDR")
_MUX = ("C3656802", "74HCT4051PW-Q100118")
_MCU = ("C28730", "STM32F407VET6")
_RESISTORS = (("C95204", "RT0603BRD0710KL"), ("C861568", "RT0603BRD0780K6L"),
              ("C861508", "RT0603BRD07649KL"))
# TI SBOS620E p.5; Nexperia Rev.4 Tables 2, 3. E=1 disconnects *all* channels.
_SOURCES = {"OPA2192": "https://www.ti.com/lit/ds/symlink/opa2192.pdf#page=5",
            "74HCT4051": "https://assets.nexperia.com/documents/data-sheet/74HC_HCT4051_Q100.pdf#page=4"}
_Y = ("13", "14", "15", "12", "1", "5", "2", "4")
_CONTROL = ("6", "9", "10", "11")  # E, S2, S1, S0


def _identity(part):
    return (part.code, part.mpn.upper()) if part else None


def _resistor(part):
    if not part or (_identity(part) not in _RESISTORS and properties(part.symbol).get("Reference") != "R"):
        return False
    pins = Counter(p[-1] for p in pin_signature(part.symbol).elements())
    pads = Counter(p[1] for p in part.footprint_geometry.elements() if str(p[0]) == "pad" and p[1])
    return pins == pads == Counter(["1", "2"])


def _states(mux, pins):
    # Tied selectors aren't independent. Floating/undriven inputs are NOT fixed 0.
    controls = [pins.get((mux, p), (mux, p)) for p in _CONTROL]
    fixed = {}
    ground, supply = pins.get((mux, "8")), pins.get((mux, "16"))
    if ground is not None and supply is not None and ground != supply:
        fixed = {ground: 0, supply: 1}
    free = list(dict.fromkeys(n for n in controls if n not in fixed))
    for bits in product((0, 1), repeat=len(free)):
        values = {**fixed, **dict(zip(free, bits))}
        enable, s2, s1, s0 = (values[n] for n in controls)
        yield None if enable else 4*s2 + 2*s1 + s0


def _loops(parts, pins):
    amps = [ref for ref, part in parts.items() if _identity(part) == _AMP]
    muxes = [ref for ref, part in parts.items() if _identity(part) == _MUX]
    if not amps or not muxes:
        return
    edges = defaultdict(set)
    for ref, part in parts.items():
        a, b = pins.get((ref, "1")), pins.get((ref, "2"))
        if a is not None and b is not None and a != b and _resistor(part):
            edges[a, b].add(_identity(part))
            edges[b, a].add(_identity(part))
    for mux in muxes:
        z = pins.get((mux, "3"))
        rails = {pins.get((mux, p)) for p in ("7", "8", "16")} | {None}
        if z in rails:
            continue
        states = set(_states(mux, pins))
        for amp, (inv, output) in product(amps, (("2", "1"), ("6", "7"))):
            out = pins.get((amp, output))
            if pins.get((amp, inv)) != z or out in rails or out == z:
                continue
            taps = {i: net for i, p in enumerate(_Y)
                    if (net := pins.get((mux, p))) not in rails and net != z and (net, out) in edges}
            if len(set(taps.values())) < 2:
                continue  # Not an established switched feedback bank.
            permanent = (z, out) in edges
            missing = [] if permanent else sorted(i for i in states if i is not None and i not in taps)
            disabled = not permanent and None in states
            hint = ""
            if missing == [3] and not disabled and (mux, "12") not in pins and all(
                    i in taps and edges[taps[i], out] == {r} for i, r in enumerate(_RESISTORS)):
                hint = f"保留三档，将 {mux}.12 从 NC 移入 {mux}.13 的现有 10 kΩ 反馈支路，勿直连 Z、OUT 或地。"
            yield dict(mux=mux, amp=amp, inv=inv, output=output, permanent=permanent, missing=missing,
                       disabled=disabled, hint=hint, states=sorted(i for i in states if i is not None))


def _finding(loop):
    gaps = [f"S2S1S0={i:03b}→Y{i}({loop['mux']}.{_Y[i]})" for i in loop["missing"]]
    if loop["disabled"]:
        gaps.append("E=1 全部关断")
    return (f"{loop['amp']}.{loop['output']} OUT 到 {loop['amp']}.{loop['inv']} −IN 经 {loop['mux']}.3 Z "
            f"在 {'、'.join(gaps)} 未核实电阻直流反馈。{loop['hint']}不得仅以固件禁用码代替闭环。"
            "依据：TI SBOS620E p.5；Nexperia 74HCT4051-Q100 表 2、3。")


def _drawing_loops(drawing, materials):
    return list(_loops({p.ref: materials.parts.get(p.part) for p in drawing.placements},
                       {pin: net.name for net in drawing.nets for pin in net.pins}))


def _invariant(drawing, allowed):
    """Ignore geometry and ordering, not components or unrelated endpoint groups."""
    groups = sorted((n.name if n.shared else "", sorted(p for p in n.pins if p not in allowed))
                    for n in drawing.nets)
    frozen = (sorted((p.ref, p.unit, p.part) for p in drawing.placements), groups,
              sorted(p for p in drawing.no_connects if p not in allowed), sorted(drawing.power_flags))
    return sha256(json.dumps(frozen).encode()).hexdigest()


def validate_drawing(record: dict, drawing: CompactDrawing, materials: MaterialLibrary):
    guard = record.get("feedback_guard")
    if guard and _invariant(drawing, set(map(tuple, guard["pins"]))) != guard["digest"]:
        raise DesignError("仅可把遗漏档位的 NC 引脚接入已有反馈支路；保留原位号、器件、控制线及其他端点。")
    errors = [_finding(row) for row in _drawing_loops(drawing, materials) if row["missing"] or row["disabled"]]
    if errors:
        raise DesignError("；".join(errors))


def saved_findings(plan: BlockPlan, records: dict, drawings: dict, materials: MaterialLibrary):
    """Only queue complete, digest-matched groups. The template controls all copies."""
    repairs, guards = [], {}
    for block in plan.blocks:
        record = records.get(block.id, {})
        sheets = record.get("sheets", [])
        if len(set(sheets)) != block.copies or len(sheets) != block.copies or not set(sheets) <= drawings.keys():
            continue
        page = drawings[sheets[0]]
        if not {_MUX[0], _AMP[0]} <= {p["part"] for p in page["placements"]}:
            continue
        drawing = accepted_drawing(materials.output, block, record)
        if drawing is None:
            continue
        bad = [row for row in _drawing_loops(drawing, materials) if row["missing"] or row["disabled"]]
        if not bad:
            continue
        message = "以下均为原模板位号：" + "；".join(map(_finding, bad))
        allowed = {(row["mux"], _Y[i]) for row in bad for i in row["missing"]}
        if allowed <= set(drawing.no_connects) and not any(row["disabled"] for row in bad):
            message += "仅将上述可选档的 NC 引脚移入已有电阻反馈网，不改其他元件、控制线和端点。"
            guards[block.id] = {"pins": sorted(allowed), "digest": _invariant(drawing, allowed),
                                "response": record.get("drawing_response") or record["drawing_attempt"],
                                "finding": message}
        repairs.append((sheets[0], message, False))
    return repairs, guards


def _fully_verified(state, refs):
    # Called only *after* exported_partition_findings independently compared
    # physical refs, identities, pins and their connectivity with native XML.
    plan, records = BlockPlan.model_validate(state["block_plan"]), state["block_records"]
    if state.get("block_queue") or any(records.get(b.id, {}).get("status") != "saved" for b in plan.blocks):
        return False
    pages = review_block_drawings(state["inputs"].output, plan, records, state["snapshot"])
    return (len(pages) == sum(b.copies for b in plan.blocks)
            and {p["ref"] for page in pages.values() for p in page["placements"]} == refs)


def export_report(state: dict, netlist: Path):
    """Audit actual XML nets; only report absent reset pulls with complete project evidence."""
    materials = state["materials"]
    if not {_MUX[0], _AMP[0]} <= materials.parts.keys():
        return {}
    xml = load_netlist_xml(netlist)
    parts = {c.get("ref"): materials.parts.get(c.findtext("./fields/field[@name='LCSC Part']"))
             for c in xml.findall("./components/comp")}
    pins, groups = {}, defaultdict(set)
    for index, net in enumerate(xml.findall("./nets/net")):
        nodes = net.findall("node")
        for node in nodes:
            ref, pin = node.get("ref"), node.get("pin")
            if "no_connect" in node.get("pintype", "").split("+") and len(nodes) == 1:
                continue
            pins[ref, pin] = index  # Never merge same-name local nets across copies.
            groups[index].add((ref, pin))
    loops = list(_loops(parts, pins))
    if not loops:
        return {}
    errors = [_finding(row) for row in loops if row["missing"] or row["disabled"]]
    notes, sources = [], dict(_SOURCES)
    if any(not row["permanent"] for row in loops):
        notes.append("静态档位不证明切换稳定。厂家仅说明典型先断后通，需核查瞬态开环、过载恢复与采样等待时间。")
    if _fully_verified(state, set(parts)):
        controls = {pins.get((row["mux"], pin)) for row in loops for pin in _CONTROL[1:]}
        for index in sorted(controls - {None}):
            group = groups[index]
            drivers = [(ref, pin) for ref, pin in group if _identity(parts.get(ref)) == _MCU and pin in {"2", "3"}]
            selectors = {(ref, pin) for ref, pin in group if _identity(parts.get(ref)) == _MUX and pin in _CONTROL[1:]}
            if len(drivers) == 1 and group == selectors | set(drivers):
                ref, pin = drivers[0]
                notes.append(f"{ref}.{pin} PE{int(pin)+1} 仅接 {len(selectors)} 个选择输入，未见外部上下拉，"
                             "复位期间选档未定义；软件初始化不覆盖复位窗口。")
                sources["STM32F407VE"] = "https://www.st.com/resource/en/datasheet/stm32f407ve.pdf#page=49"
                sources["RM0090"] = ("https://www.st.com/resource/en/reference_manual/"
                                     "rm0090-stm32f407-advanced-armbased-32bit-mcus-stmicroelectronics.pdf#page=272")
    return {"loops": loops, "errors": errors, "advisories": notes, "sources": sources}
