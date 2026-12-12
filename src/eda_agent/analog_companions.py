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
    ref_totals = reference_bank_totals(nets, pins, codes, adc)
    return {"reference_bank_totals": ref_totals, "tia_feedback_refs": sorted(r68), "pga_frozen": "other feedback resistors unchanged by template contract",
            "full_scale_v_at_50ua": 3.4034, "precision_swing_min_v": 3.71,
            "adc_ref_driver": driver, "adc_ref_consumers": adc, "ref25_actual_contacts": sorted(ref_contacts),
            "adc_ref_caps": cap_contacts, "scope": "仅原理图与真实网表，实板须校准和核实范围、噪声与基准建立",
            "references": ["https://www.ti.com/lit/ds/symlink/ads8588s.pdf#page=31",
                           "https://www.ti.com/lit/ds/symlink/ref50.pdf#page=26",
                           "https://www.ti.com/lit/ds/symlink/opa2192.pdf#page=8"]}


def reference_bank_totals(nets, pins, codes, adc):
    """Capacitance belongs to a physical voltage node, not a part label or converter family."""
    values = {"C116808": 10.0, "C14663": 0.1, "C162515": 4.7}
    def bank(name):
        devices = {}
        for ref, pin in nets[name]:
            code = codes.get(ref)
            if code in {REFERENCE, ADC}:
                continue
            require(code in values and pin == "1" and pins.get((ref, "2")) == "GND",
                    f"{name} 参考网存在未知电容或非地回流")
            devices[ref] = [code, values[code]]
        return {"net": name, "caps": devices, "nominal_uf": round(sum(v[1] for v in devices.values()), 6)}
    shared = bank("REF25")
    local = {r: bank(pins[r, "44"]) for r, _ in adc}
    require(len(local) == 2 and all(v["net"] != shared["net"] for v in local.values())
            and len({v["net"] for v in local.values()}) == 2
            and 1 <= shared["nominal_uf"] <= 50 and all(v["nominal_uf"] >= 10 for v in local.values()),
            "共享参考和每颗 ADC 局部参考的电容值或物理归属不符")
    for value in local.values():
        require(not shared["caps"].keys() & value["caps"].keys(), "REF25 电容不能同时计为局部 REFCAP")
    return {"REF5025_output_only": shared, "independent_ADC_REFCAP_not_connected_to_REF25": local,
            "scope": "Schematic nominal capacitance only. Effective capacitance and ESR require validation.",
            "manufacturer_connections": "https://www.ti.com/lit/ds/symlink/ads8588s.pdf#page=33"}


def compact_review_materials(reports):
    """Deduplicate the source catalogue without removing or coalescing physical endpoints."""
    catalogue, compact = {}, {}
    for owner, sheets in reports.items():
        compact[owner] = {}
        for file, devices in sheets.items():
            payload = compact[owner][file] = {}
            for ref, row in devices.items():
                code = row["lcsc_part"]
                spec = {k: row[k] for k in ("mpn", "manufacturer_spec", "datasheet_url")}
                require(catalogue.setdefault(code, spec) == spec, f"{code} 审核目录资料冲突")
                payload[ref] = [code, row["actual_pin_nets"], row["nonconnected_pin_states"],
                                row.get("selector_11", "")]
    return {"row_fields": ["part_code", "connected_pin_numbers_to_nets", "other_pin_numbers_to_status",
                           "verified_selector_note"],
            "part_catalogue": catalogue, "devices_by_block_and_sheet": compact}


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


# Intrinsic manufacturer evidence only. The accepted catalogue and prior prose
# stay archived; no earlier board's node names are presented as pin properties.
INTRINSIC_REVIEW = {
    "C116808": ("1210B106K500NT", "10 µF ±10%, 50 V X7R 1210, Fenghua",
        "https://datasheet.lcsc.com/datasheet/pdf/09fe2daf22580a99fa7fea93ccb20fb7.pdf?productCode=C116808"),
    "C14663": ("CC0603KRX7R9BB104", "100 nF ±10%, 50 V X7R 0603, Yageo",
        "https://datasheet.lcsc.com/datasheet/pdf/23ccee80ee542e7cf156a772bb589942.pdf?productCode=C14663"),
    "C98220": ("RC0603FR-0710KL", "10 kΩ ±1%, 0.1 W 0603 thick film, Yageo",
        "https://datasheet.lcsc.com/datasheet/pdf/b426be3ce22c6de3e0c3a2248e49159e.pdf?productCode=C98220"),
    "C559769": ("CC0603KRX7R9BB105", "1 µF ±10%, 50 V X7R 0603, Yageo",
        "https://www.yageo.com/upload/media/product/products/datasheet/mlcc/UPY-GPHC_X7R_6.3V-to-50V_18.pdf"),
    MUX: ("74HCT4051PW-Q100118", "Nexperia 74HCT4051-Q100; pin 9 S2, 12 Y3, 13 Y0, 14 Y1, 15 Y2",
        "https://assets.nexperia.com/documents/data-sheet/74HC_HCT4051_Q100.pdf"),
    TIA: ("OPA2192IDR", "TI OPA2192; 25°C input bias 5 pA typical, 20 pA maximum under datasheet conditions",
        "https://www.ti.com/lit/ds/symlink/opa2192.pdf#page=8"),
    ADC: ("ADS8588SIPMR", "TI ADS8588S, 8 simultaneous channels; REFSEL pin 34 low selects external reference",
        "https://www.ti.com/lit/ds/symlink/ads8588s.pdf#page=6"),
    GAIN: ("RT0603BRD0768KL", "Yageo 68.0 kΩ ±0.1%, 0.1 W 0603, 25 ppm/°C",
        "https://yageogroup.com/content/datasheet/asset/file/PYU-RT_1-TO-0-01_ROHS_L"),
    REFERENCE: ("REF5025AIDR", "TI REF50xxAI standard grade: 2.5 V, initial accuracy ±0.1% max, drift 8 ppm/°C max",
        "https://www.ti.com/lit/ds/symlink/ref50.pdf#page=7"),
}


def native_pin_table(doc, physical_refs=None):
    """Inventory every physical pin, even when ERC exports no net for it."""
    definitions = {(d.get("lib"), d.get("part")): {
        p.get("num"): [p.get("name"), p.get("type")] for p in d.findall("./pins/pin")}
        for d in doc.findall("./libparts/libpart")}
    contacts = {(n.get("ref"), n.get("pin")): net.get("name")
                for net in doc.findall("./nets/net") for n in net.findall("node")}
    result = {}
    for comp in doc.findall("./components/comp"):
        physical, source = comp.get("ref"), comp.find("libsource")
        if physical_refs is not None and physical not in physical_refs:
            continue
        require(source is not None and (source.get("lib"), source.get("part")) in definitions,
                f"{physical} 导出缺少器件完整脚表，不能用选取的引脚代替")
        declared = definitions[source.get("lib"), source.get("part")]
        seen = {p: n for (r, p), n in contacts.items() if r == physical}
        require(declared and seen.keys() <= declared.keys(), f"{physical} 网表引脚与器件脚表不对应")
        table = {}
        for p, (name, kind) in declared.items():
            net = seen.get(p)
            table[p] = dict(name=name, type=kind, net=net,
                            state=("not_exported" if net is None else
                                   "no_connect" if net.startswith("unconnected-(") else "connected"))
        result[physical] = table
    return result


def review_materials(candidate, item, xml):
    """Supply source-backed role facts and the complete final pins on their exact copies."""
    from .board import load_netlist_xml

    doc = load_netlist_xml(xml)
    codes = {p.get("ref"): p.findtext("./fields/field[@name='LCSC Part']") for p in doc.findall("./components/comp")}
    rows = candidate["block_records"]
    owners = (item.block, item.analog_companions.adc, item.analog_companions.frontend)
    relevant = {r for key in owners for page in rows[key]["references"].values()
                for r in page.values() if codes.get(r) in INTRINSIC_REVIEW}
    table = native_pin_table(doc, relevant)
    results = {}
    for key in owners:
        entries = {}
        for sheet, refs in rows[key]["references"].items():
            devices = {}
            for physical in refs.values():
                code = codes.get(physical)
                if code not in INTRINSIC_REVIEW:
                    continue
                mpn, ratings, source = INTRINSIC_REVIEW[code]
                part = candidate["materials"].parts[code]
                require(part.matches_mpn(mpn), f"{physical} 器件身份不同，不能沿用厂家证据")
                contacts = {p: info["net"] for p, info in table[physical].items() if info["state"] == "connected"}
                inactive = {p: info["state"] for p, info in table[physical].items() if info["state"] != "connected"}
                devices[physical] = {"lcsc_part": code, "mpn": mpn, "manufacturer_spec": ratings,
                                     "datasheet_url": source, "actual_pin_nets": contacts,
                                     "nonconnected_pin_states": inactive, "physical_pin_count": len(table[physical])}
                if code == ADC:
                    require(all(contacts.get(n) == "GND" for n in ("34", "35", "43", "46"))
                            and contacts.get("42") == "REF25",
                            f"{physical} REFSEL/REFIO 或基准回流不符")
                if code == TIA:
                    require(all(contacts.get(n) == "GND" for n in ("3", "5")), f"{physical} 参考输入未接地")

                if code == MUX:
                    require(all(contacts.get(n) == "GND" for n in ("6", "8", "9")) and contacts.get("12") and contacts.get("12") == contacts.get("13"),
                            f"{physical} 的第四档不是和 Y0 同接的真实回退档")
                    devices[physical]["selector_11"] = "S2=0; Y3 and Y0 are physically the same gain path."
            if devices:
                entries[sheet] = devices
        results[key] = entries
    return results
