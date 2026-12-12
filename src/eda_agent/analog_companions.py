"""Prepare tightly scoped excitation/range changes for a proven shared-rail deficit."""

from copy import deepcopy
from pathlib import Path
from typing import Annotated

from pydantic import Field

from .material_usage import Digest
from .schematic_ai import PartEvidence
from .schematic_blocks import accepted_drawing, drawing_digest, shared_sheet_owners
from .schematic_drawing import DrawingRecord
from .spec import DesignError


TIA, MUX, ADC = "C110074", "C3656802", "C575544"
REFERENCE, BUFFER = "C11341", "C24460"
OLD_GAIN, GAIN = "C861568", "C705793"
ONE, TEN, REF_CAP = "C559769", "C116808", "C162515"
BlockId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,24}$")]


class CompanionBinding(DrawingRecord):
    """Bind each dependent template and let the stage derive its exact allowed edit."""

    frontend: BlockId
    frontend_digest: Digest
    adc: BlockId
    adc_digest: Digest
    gain_part: PartEvidence | None = None


def require(ok, reason):
    if not ok:
        raise DesignError(reason)


def _index(drawing):
    return ({(p.ref, p.unit): p for p in drawing.placements},
            {n.name: n for n in drawing.nets},
            {p: n.name for n in drawing.nets for p in n.pins})


def _change(drawing, ref, code, value):
    return drawing.model_copy(update={"placements": [
        p.model_copy(update={"part": code, "value": value}) if p.ref == ref else p
        for p in drawing.placements]})


def frontend_margin(original):
    placements, nets, connections = _index(original)
    amps = sorted({p.ref for p in placements.values() if p.part == TIA})
    muxes = {p.ref for p in placements.values() if p.part == MUX}
    require(amps and len(muxes) == len(amps), "前端需要一一对应的跨阻放大与切档器件")
    contacts = set()
    drawing = original
    for amp in amps:
        i, o = connections.get((amp, "2")), connections.get((amp, "1"))
        require(i in nets and o in nets and nets[i].shared and not nets[o].shared
                and connections.get((amp, "4")) == "-VA5" and connections.get((amp, "8")) == "+VA5",
                "前端跨阻输入、输出或双电源不属于受审拓扑")
        matches = [ref for (ref, unit), p in placements.items() if unit == 1 and p.part == OLD_GAIN
                   and {connections.get((ref, "1")), connections.get((ref, "2"))} == {i, o}]
        require(len(matches) == 1 and matches[0] not in contacts, "TIA 反馈电阻身份不唯一")
        contacts.add(matches[0])
        drawing = _change(drawing, matches[0], GAIN, "68k")
    require(all(connections.get((r, "7")) == "-VA5" and connections.get((r, "16")) == "+VA5" for r in muxes),
            "切档器件正负电源未核对")
    return drawing, sorted(contacts)


def adc_reference(original):
    placements, nets, pins = _index(original)
    refs = [p.ref for p in placements.values() if p.part == ADC]
    require(len(refs) == 1 and nets["REF25"].shared, "每个 ADC 副本需要同一受审 REF25 输入")
    ref, = refs
    common = pins.get((ref, "43"))
    buffer = pins.get((ref, "44"))
    require(common == "GND" and pins.get((ref, "46")) == common and pins.get((ref, "34")) == common
            and pins.get((ref, "42")) == "REF25" and buffer == pins.get((ref, "45"))
            and buffer in nets and not nets[buffer].shared, "ADC 必须使用外部基准、保留各自局部 REFCAP")
    require(any(p.part == TEN and {pins.get((p.ref, "1")), pins.get((p.ref, "2"))} == {buffer, common}
                for p in placements.values()), "ADC 局部 REFCAP 缺少最低容值证据")
    matches = [p.ref for p in placements.values() if p.part == ONE
               and {pins.get((p.ref, "1")), pins.get((p.ref, "2"))} == {"REF25", common}]
    require(len(matches) == 1, "ADC 外部基准电容身份不唯一")
    return _change(original, matches[0], TEN, "10uF"), matches[0]


def direct_reference(original):
    """Only remove a redundant standalone buffer on a proven local REF5025 network."""
    placements, nets, pins = _index(original)
    refs = [p.ref for p in placements.values() if p.part == REFERENCE]
    buffers = {p.ref for p in placements.values() if p.part == BUFFER}
    require(len(refs) == len(buffers) == 1 and nets["REF25"].shared, "独立 ADC 基准或缓冲身份不唯一")
    source, = refs
    opamp, = buffers
    raw, spare = pins.get((source, "6")), pins.get((opamp, "7"))
    require(raw in nets and spare in nets and not nets[raw].shared and not nets[spare].shared
            and pins.get((source, "2")) == "+VA5" and pins.get((source, "4")) == "GND"
            and pins.get((opamp, "3")) == raw and pins.get((opamp, "4")) == "GND"
            and pins.get((opamp, "8")) == "+VA5" and set(nets[spare].pins) == {(opamp, "6"), (opamp, "7")}
            and {(opamp, str(i)) for i in ("1", "2", "5")} <= set(nets["REF25"].pins),
            "基准缓冲并非规定的独立双单元跟随器，不能撤销")
    def single_cap(network, devices):
        ends = [p for p in nets[network].pins if p[0] not in devices]
        require(len(ends) == 1, "基准网络有未识别的本地负载")
        ref, pin = ends[0]
        require(pin == "1" and (ref, 1) in placements and pins.get((ref, "2")) == "GND",
                "基准去耦电容的实物端点不符")
        return ref
    raw_cap = single_cap(raw, {source, opamp})
    out_cap = single_cap("REF25", {opamp})
    require(placements[raw_cap, 1].part == "C45783" and placements[out_cap, 1].part == ONE,
            "基准旧电容与替换范围不符")
    drawing = deepcopy(original)
    removed = {opamp, out_cap}
    drawing.placements = [p for p in drawing.placements if p.ref not in removed]
    drawing.no_connects = [p for p in drawing.no_connects if p[0] not in removed]
    drawing.nets = [n for n in drawing.nets if n.name not in {"REF25", spare}]
    for net in drawing.nets:
        net.pins = [p for p in net.pins if p[0] not in removed]
        if net.name == raw:
            net.name, net.shared = "REF25", True
    # The old buffer's local supply bypass remains on the valid +VA5 rail.
    drawing.power_flags = [n for n in drawing.power_flags if n != "REF25"]
    return _change(drawing, raw_cap, REF_CAP, "4.7uF")


def confirm_saved_interface(block, drawing):
    # A saved template can retain historical retry diagnostics. The current accepted
    # plan plus native partition export, not the presence of narrative, determines scope.
    shared = {n.name for n in drawing.nets if n.shared}
    require(shared == set(block.shared), "已保存的依赖页当前接口仍与接受的模板计划不一致")


def bind(state, binding, plan, rail_block, protected):
    rows = state["block_records"]
    by_id = {block.id: block for block in plan.blocks}
    front, adc = binding.frontend, binding.adc
    require(len({front, adc, rail_block}) == 3 and not {front, adc} & set(protected),
            "联合候选不能重叠占用其他责任页")
    ref_pages = {key for key, _ in shared_sheet_owners(plan.blocks)["REF25"]}
    neg_pages = {key for key, _ in shared_sheet_owners(plan.blocks)["-VA5"]}
    require(ref_pages == {rail_block, adc} and neg_pages == {rail_block, front},
            "基准和负轨跨页所有者并非已验证闭合范围")
    result = []
    for key, digest in ((front, binding.frontend_digest), (adc, binding.adc_digest)):
        row = rows[key]
        require(row["status"] == "saved" and row["drawing_digest"] == digest
                and not any(row.get(k) for k in ("pending_branch_findings", "pending_design_findings",
                    "rail_revision", "design_revision", "pending_materials", "pending_strap_repair",
                    "pending_usage_redraw", "feedback_guard", "spi_clock_guard",
                    "material_accessories", "awaiting_drawing_materials")),
                "候选依赖页已有未决约束或摘要已改变")
        drawing = accepted_drawing(state["inputs"].output, by_id[key], row)
        require(drawing is not None and drawing_digest(drawing) == digest,
                "候选依赖页旧回执不一致")
        confirm_saved_interface(by_id[key], drawing)
        result.append(drawing)
    adjusted, contacts = frontend_margin(result[0])
    bypass, cap = adc_reference(result[1])
    channels = len(contacts) * by_id[front].copies
    require(channels == 16 and by_id[adc].copies == 2, "偏置与量程回归需覆盖全部16路和两颗 ADC")
    return {front: adjusted, adc: bypass}, {"tia_refs": contacts, "adc_cap": cap, "channels": channels}


def verify_export(candidate, item, scope, xml):
    from .board import load_netlist_xml

    root = load_netlist_xml(xml)
    codes = {p.get("ref"): p.findtext("./fields/field[@name='LCSC Part']") for p in root.findall("./components/comp")}
    nets = {n.get("name"): {(p.get("ref"), p.get("pin")) for p in n.findall("node")} for n in root.findall("./nets/net")}
    pins = {p: k for k, ends in nets.items() for p in ends}
    binding = item.analog_companions
    rows = candidate["block_records"]
    r68 = [aliases[r] for aliases in rows[binding.frontend]["references"].values() for r in scope["tia_refs"]]
    require(len(set(r68)) == 16 and all(codes[r] == GAIN
            and any(name.startswith("SIG") and ({(r, "1"), (r, "2")} & group)
                    for name, group in nets.items()) for r in r68), "实图没有16个 68k TIA 物理反馈位号")
    cap_contacts = [(aliases[scope["adc_cap"]], "1") for aliases in rows[binding.adc]["references"].values()]
    ref_contacts = nets.get("REF25", set())
    adc = [(r, p) for r, p in ref_contacts if codes.get(r) == ADC]
    driver = [(r, p) for r, p in ref_contacts if codes.get(r) == REFERENCE]
    require(len(adc) == 2 and all(p == "42" and all(pins[r, g] == "GND" for g in ("34", "35", "43", "46"))
                                    and pins[r, "44"] == pins[r, "45"] for r, p in adc)
            and len({pins[r, "44"] for r, _ in adc}) == 2
            and len(driver) == 1 and driver[0][1] == "6"
            and all(p in ref_contacts and codes[p[0]] == TEN and pins[p[0], "2"] == "GND" for p in cap_contacts)
            and all(codes.get(r) not in {BUFFER, None} for r, _ in ref_contacts),
            "实图 ADC 参考驱动、选择、回流或局部 REFCAP 不匹配")
    return {"tia_feedback_refs": sorted(r68), "pga_frozen": "other feedback resistors unchanged by template contract",
            "full_scale_v_at_50ua": 3.4034, "precision_swing_min_v": 3.71,
            "adc_ref_driver": driver, "adc_ref_consumers": adc, "ref25_actual_contacts": sorted(ref_contacts),
            "adc_ref_caps": cap_contacts, "scope": "仅原理图与真实网表，实板须校准和核实范围、噪声与基准建立",
            "references": ["https://www.ti.com/lit/ds/symlink/ads8588s.pdf#page=31",
                           "https://www.ti.com/lit/ds/symlink/ref50.pdf#page=26",
                           "https://www.ti.com/lit/ds/symlink/opa2192.pdf#page=8"]}


def warning_witnesses(candidate, item, evidence):
    """Associate the narrow REF25/ERC advisories with verified physical pad UUIDs."""
    from . import sexp
    from .materials import properties

    records, snapshot = candidate["block_records"], candidate["snapshot"]

    def pad_ids(file):
        source = snapshot.files[Path(file)].source
        result = {}
        for sym in sexp.children(sexp.parse(source), "symbol"):
            ref = properties(sym).get("Reference")
            for pin in sexp.children(sym, "pin"):
                key = str(pin[1])
                if uid := sexp.child(pin, "uuid"):
                    result[ref, key] = str(uid[1])
        return result

    driver, = evidence["adc_ref_driver"]
    source, = records[item.block]["sheets"]
    driver_ids = pad_ids(source)
    # Reference IC source and return are manufacturer-verified and the complete
    # REF25 network has a sole source and two role-checked consumers.
    profiled = {driver_ids[driver], driver_ids[driver[0], "4"]}
    pairs = set()
    for file in records[item.analog_companions.adc]["sheets"]:
        ids = pad_ids(file)
        adc, = [ref for ref, _ in evidence["adc_ref_consumers"] if (ref, "35") in ids]
        cap, = [ref for ref, _ in evidence["adc_ref_caps"] if (ref, "2") in ids]
        # Both ends of the same verified bypass: ADC REFIN and analog ground.
        # ERC may choose either representative connection. No other pad
        # combinations on the device or capacitor inherit these witnesses.
        pairs.update(frozenset((ids[adc, a], ids[cap, c])) for a, c in (("35", "2"), ("42", "1")))
    return profiled, pairs
