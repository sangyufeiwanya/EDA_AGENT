"""Validate a single LT1931 prototype branch. No in-place edits to drawings, symbols or flags."""

from collections import Counter
from math import ceil, floor, pi

from . import erc_reconcile, sexp
from .board import load_netlist_xml
from .materials import LCSC_FIELD, properties
from .power_component_margin import InductorRating, screen_inductor
from .regulated_rail import OLD, OUTPUT, SHARED, _connections, _one, require
from .schematic_drawing import symbol_pins


PROFILE = "lt1931-4v"
ADI = "https://www.analog.com/media/en/technical-documentation/data-sheets/1931fa.pdf"
ON = "https://www.onsemi.com/pdf/datasheet/mbr0520lt1-d.pdf"
NEW, DIODE, COIL, BULK = "C459870", "C23848", "C29758642", "C424136"
COILS = {
    "C780213": InductorRating("SRN6045-220M", "https://www.bourns.com/docs/product-datasheets/srn6045.pdf#page=1",
                              1.9, 30, 1.5, 40),
    COIL: InductorRating("SRN8040HA-220M", "https://www.bourns.com/docs/Product-Datasheets/SRN8040HA.pdf#page=1",
                        3.3, 30, 2.2, 40),
}
SOURCE = ADI
R1, R2, CFF, RSS, CSS = "C95204", "C513565", "C85979", "C114661", "C31658"
CIN, COUPLING = "C162515", "C559769"
PIN_NAMES = ("SW", "GND", "NFB", "~{SHDN}", "VIN")
MODELS = {
    NEW: "LT1931ES5#TRPBF", DIODE: "MBR0520LT1G", COIL: COILS[COIL].mpn, BULK: "GRM32ER71E226ME15L",
    R1: "RT0603BRD0710KL", R2: "RT0603BRD074K7L", CFF: "GRM1885C1H471JA01D",
    RSS: "RC0603FR-0715KL", CSS: "CL10B683KB8NNNC",
    CIN: "GRM32ER72A475KE14L", COUPLING: "CC0603KRX7R9BB105",
}


def _original(before, regulator):
    """Identify the two replaceable capacitors by endpoint proof, not by designator."""
    pins = _connections(before)
    parts = {p.ref: p.part for p in before.placements}
    unit = pins.get(regulator, {})
    require(parts.get(regulator) == OLD and set(unit) == set("12345")
            and (unit["1"], unit["2"], unit["4"]) == (OUTPUT, "+VA5", "GND"),
            "原负压泵不是已复核的 TPS60403 支路")
    fly = {unit["3"], unit["5"]}
    require(len(fly) == 2 and not fly & SHARED, "原飞跨端点未隔离")

    def capacitor(code, ends):
        return _one((r for r, c in parts.items() if c == code and set(pins[r]) == {"1", "2"}
                     and set(pins[r].values()) == ends), f"原 {code} 专用电容")

    cap = capacitor("C559769", fly)
    output = capacitor("C45783", {OUTPUT, "GND"})
    require(all(r in {cap, regulator} for n in before.nets if n.name in fly for r, _ in n.pins),
            "原飞跨局部网还连接其他器件，不能替换")
    require(any(c == erc_reconcile.BEAD and set(pins[r].values()) == {"+5V", "+VA5"}
                and set(pins[r]) == {"1", "2"} for r, c in parts.items())
            and any(c == erc_reconcile.REF and pins[r].get("2") == "+VA5" and pins[r].get("4") == "GND"
                    for r, c in parts.items()), "缺少原磁珠或 REF5025 供电支路")
    return pins, fly, cap, output


def preflight(drawing):
    """Check selected models before sourcing, rendering, or sending a request to the reviewer."""
    placements = [p for p in drawing.placements if p.ref.startswith("L")]
    require(len(placements) == 2 and all(p.part in COILS for p in placements),
            "LT1931 两只独立电感必须有可追溯的原厂额定证据")
    return {p.ref: coil_margin(p.part) for p in placements}


def coil_margin(code):
    # ADI 1931fa p.2: LT1931 switch limit max 2 A (not 2.5 A LT1931A).
    # p.5 suggests splitting for nominal selection; do not assume an equal share in startup.
    # 2 A is a conservative catalog peak screen for each winding, not a measured fault bound.
    # Re-use 2 A as a deliberately conservative RMS rating screen; no extra RMS derating
    # is claimed, and startup RMS, core loss, transient overshoot and heat must be measured.
    return screen_inductor(COILS[code], peak_a=2.0, rms_a=2.0, max_drop_pct=30.0,
                           margin_fraction=0.10)


def _inventory(refs, regulator):
    expected = Counter([NEW, DIODE, COIL, COIL, BULK, R1, R2, CFF, RSS, CSS, CIN, COUPLING])
    require(refs.get(regulator) == NEW and Counter(refs.values()) == expected,
            "LT1931 须有两只独立 22 µH 电感及完整的整流、耦合、反馈、旁路和软启动器件")


def compare(before, after, regulator):
    """The caller must verify any independent reference revision *before* supplying the baseline."""
    preflight(after)
    prior, fly, cap, output = _original(before, regulator)
    pins = _connections(after)
    replaced = {regulator, cap, output}
    fixed = {(p.ref, p.unit): p for p in before.placements if p.ref not in replaced}
    retained = {r for r, _ in fixed}
    kept = [p for p in after.placements if p.ref in retained]
    require(len(kept) == len(fixed) and {(p.ref, p.unit): p for p in kept} == fixed
            and all(prior[r] == pins[r] for r in retained) and Counter(before.no_connects) == Counter(after.no_connects)
            and all(r in retained for r, _ in after.no_connects), "负轨之外的器件、位置、网络或 NC 改动")
    fresh = [p for p in after.placements if p.ref not in retained]
    refs = {p.ref: p.part for p in fresh}
    _inventory(refs, regulator)
    require(len(refs) == len(fresh) and all(p.unit == 1 for p in fresh)
            and refs.get(output) == BULK and refs.get(cap) == COUPLING,
            "负轨器件位号或单元重复，或未保留原飞跨与输出储能电容位号")
    chip = pins[regulator]
    require(set(chip) == set("12345") and chip["5"] == "+5V" and chip["2"] == "GND",
            "LT1931 五脚必须完整，VIN5 接磁珠前 +5V，GND2 直接接地")
    sw, fb, ss = (chip[p] for p in "134")
    diode = next(r for r, c in refs.items() if c == DIODE)
    x = pins[diode].get("2")
    require(x and pins[diode] == {"1": "GND", "2": x} and diode.startswith("D"),
            "MBR0520LT1G 必须 1 脚 K 接地、2 脚 A 接耦合电容与输出电感公共端")
    nodes = {sw, fb, ss, x}
    old = {n.name for n in before.nets}
    require(len(nodes) == 4 and not old & nodes and {n.name for n in after.nets} == (old - fly) | nodes,
            "SW、NFB、SHDN、整流节点必须为互相隔离的新局部网，不能复用原飞跨网")
    # ADI 1931fa pp. 6–9: 470 pF is across R1, and CSS goes to VOUT, not GND.
    network = {
        R1: ("R", fb, OUTPUT), R2: ("R", fb, "GND"), CFF: ("C", fb, OUTPUT),
        RSS: ("R", ss, "+5V"), CSS: ("C", ss, OUTPUT), CIN: ("C", "+5V", "GND"),
        COUPLING: ("C", sw, x), BULK: ("C", OUTPUT, "GND"),
    }
    coils = set()
    for ref, code in refs.items():
        if code in {NEW, DIODE}:
            continue
        ends = frozenset(pins[ref].values())
        require(set(pins[ref]) == {"1", "2"} and len(ends) == 2, f"{ref} 两个端点不完整或同网")
        if code == COIL:
            require(ref.startswith("L"), f"{ref} 不是电感位号")
            coils.add(ends)
        else:
            kind, a, b = network[code]
            require(ref.startswith(kind) and ends == {a, b}, f"{ref} {code} 必须跨接 {a}/{b}")
    require(coils == {frozenset(("+5V", sw)), frozenset((x, OUTPUT))},
            "两只独立电感必须分别连接 +5V/SW 与整流节点/负轨")
    require(set(after.power_flags) == {"+5V", "+VA5", OUTPUT, "GND"}
            and set(before.power_flags) - {"REF25", "+VA5"} == {"+5V", OUTPUT, "GND"},
            "供电标记只能保留实证电源和地，不得为开关节点、反馈或软启动补标记")
    return refs


def imported(materials, refs, drawing, regulator):
    """Verify actual supplier model, single symbol pin, and physical pad for every branch contact."""
    _inventory(refs, regulator)
    require(Counter((p.ref, p.part) for p in drawing.placements if p.ref in refs) == Counter(refs.items()),
            "新负轨实物与图纸位号未一一对应")
    for ref, code in refs.items():
        part = materials.parts.get(code)
        require(part and part.code == code and properties(part.symbol).get(LCSC_FIELD) == code
                and part.mpn.casefold() == MODELS[code].casefold(), f"{ref} {code} 实物型号或立创料号不符")
        pins = symbol_pins(part)
        pads = sexp.children(materials.library.read_footprint(part.footprint_path), "pad")
        expected = Counter("12345" if ref == regulator else "12")
        require(Counter(p["number"] for p in pins) == expected == Counter(str(p[1]) for p in pads)
                and all(str(p[2]) == "smd" for p in pads), f"{ref} {code} 符号与实体焊盘不符")
        names = tuple(p["name"].upper() for p in sorted(pins, key=lambda p: p["number"]))
        if ref == regulator:
            require(names == PIN_NAMES and all(p["type"] == "unspecified" for p in pins),
                    "LT1931ES5 必须匹配原始五脚 SW/GND/NFB/SHDN/VIN，禁止改写供应商引脚属性")
        elif code == DIODE:
            require(names in {("K", "A"), ("C", "A")}, "MBR0520LT1G 的导入极性与 onsemi p.4 不符")
        elif code == COIL:
            require(all(p["type"] == "passive" for p in pins),
                    f"{ref} {code} 电感导入的引脚未确认为无源；不可通过屏蔽 ERC 放行")


def verify_export(xml, refs, drawing, regulator, references):
    """Verify the branch in actual physical coordinates; the project partition gate checks other loads."""
    _inventory(refs, regulator)
    root = load_netlist_xml(xml)
    require(all(references.get(ref) for ref in refs)
            and len({references[r] for r in refs}) == len(refs), "负轨缺少独立的物理位号")
    physical = {references[r]: code for r, code in refs.items()}
    parts = [c for c in root.findall("./components/comp") if c.get("ref") in physical]
    require(Counter(c.get("ref") for c in parts) == Counter(physical.keys()), "导出负轨器件重复或缺失")
    paths = set()
    for comp in parts:
        ref = comp.get("ref")
        code = physical[ref]
        require(comp.findtext("./fields/field[@name='LCSC Part']") == code
                and comp.findtext("./fields/field[@name='MPN']", "").casefold() == MODELS[code].casefold(),
                f"导出 {ref} 料号或 MPN 错误")
        sheet = comp.find("sheetpath")
        require(sheet is not None and sheet.get("names"), f"导出 {ref} 缺少物理页")
        paths.add((sheet.get("names"), sheet.get("tstamps")))
    require(len(paths) == 1, "负轨元件没有落在同一实体图页")
    prefix = next(iter(paths))[0].rstrip("/") + "/"
    expected = {}
    for net in drawing.nets:
        endpoints = {(references[r], pin) for r, pin in net.pins if r in refs}
        if endpoints:
            expected[net.name if net.shared else prefix + net.name] = endpoints
    seen = set()
    for net in root.findall("./nets/net"):
        nodes = [n for n in net.findall("node") if not n.get("ref", "").startswith("#")]
        target = [(n.get("ref"), n.get("pin")) for n in nodes if n.get("ref") in physical]
        name = net.get("name")
        if not target and name not in expected:
            continue
        require(name not in seen and name in expected and Counter(target) == Counter(expected[name])
                and (name in SHARED or len(target) == len(nodes)), f"导出负轨 {name} 缺脚、分裂或意外并网")
        seen.add(name)
    require(seen == expected.keys(), "导出网表缺失负轨网络")
    return {name: sorted(f"{ref}.{pin}" for ref, pin in pins) for name, pins in expected.items()}


def startup_figure():
    """Transcription of the drawn topology, not a graph result from this PCB."""
    return {
        "document": ADI + "#page=7", "page": 7, "figure": 7,
        "drawing_label": "1931 F07",
        "figure_endpoints": {
            "RSS": ["VSS shutdown drive", "SHDN"], "CSS": ["SHDN", "VOUT (negative output)"],
            "D2 optional": ["anode SHDN", "cathode VSS"], "C3": ["VOUT (negative output)", "GND"],
        },
        "visual_basis": "CSS's lower terminal has its own VOUT label below the plates. The long GND line "
                        "connects C1, R2 and C3; it does not connect to CSS. Figure 7 uses capacitive "
                        "feedback from the negative output to the shutdown ramp; Figure 9 is the example waveform.",
        "circuit_scope": "The proposed CSS connection matches those terminals, with optional D2 omitted per p.8. "
                         "A shared VIN/VSS ramp and independent windings are not the Fig.9 test conditions; "
                         "startup, initial negative charge, damping and fast restart still need bench tests.",
    }


def envelope():
    """ADI 1931fa pp. 2–3: bias current flows OUT. Line spec is relative to the 3 V test point."""
    vin_lo, vin_hi = 4.8, 5.2
    r1, r2 = 10000, 4700
    line = 0.0005 * (vin_hi - 3)

    def magnitude(vfb, bias, a, b):
        return vfb * (1 + a / b) + bias * a

    nominal = magnitude(1.255, 4e-6, r1, r2)
    lo = floor(1000 * magnitude(1.230 * (1 - line), 0, r1 * 0.999, r2 * 1.001)) / 1000
    hi = ceil(1000 * magnitude(1.280 * (1 + line), 8e-6, r1 * 1.001, r2 * 0.999)) / 1000
    target = 3.71
    efficiency = 0.60
    steady, sizing = 58, 80
    return {
        "profile": PROFILE, "source": ADI, "scope": "20–30 °C 样机原理图筛查；非实测、非保证值、禁止直接放行",
        "references": {"LT1931 pp.2–9, Figs.1,7,9": ADI, "MBR0520LT1G pp.2,4": ON,
                       COILS[COIL].mpn: COILS[COIL].source},
        "vin_v": [vin_lo, vin_hi], "r_fb_out_ohm": r1, "r_fb_gnd_ohm": r2,
        "nominal_v": -nominal, "magnitude_v": [lo, hi], "tia_v": 50e-6 * 68000 * 1.001,
        "required_magnitude_v": target, "swing_margin_v": lo - target,
        "hct_span_v": vin_hi + hi, "hct_static_margin_v": 10 - vin_hi - hi,
        "estimated_load_ma": steady, "sizing_case_ma": sizing, "efficiency_assumption": efficiency,
        "estimated_5v_ma": steady * hi / (vin_lo * efficiency), "sizing_5v_ma": sizing * hi / (vin_lo * efficiency),
        "allocation_5v_ma": 130, "front_end_budget_ma": 210,
        "phase_lead_zero_hz": 1 / (2 * pi * r1 * 470e-12), "max_ideal_duty": hi / (vin_lo + hi),
        "assumptions": "按负反馈幅值 1.230–1.280 V、两电阻各 ±0.1%、引脚流出偏置 0–8 µA、"
                       "3 V 测点外扩 0.05%/V 估算；零偏置是筛查假设，温漂、负载和纹波另测。"
                       "60% 为整级效率假设；80 mA 是稳态校核点，不是启动限流值。",
        "startup": "图 9 的 350 mA、1.6 ms 仅为 -5 V 示例波形，不适用于本板峰值担保。"
                   "15 kΩ/68 nF 按图 7，未装 D2，按 p.8 软停，须测断电及快速再上电。",
        "inductor_catalog_screen": coil_margin(COIL),
        "ratings": "两只独立 22 µH 铁氧体电感，Irms 2.2 A 对应温升 40 °C，Isat 3.3 A 对应感量下降 30%；"
                   "这些是样机目录筛查数据，不是全温强制下限。MBR0520LT1G 20 V、平均 0.5 A。"
                   "LT1931 开关绝对上限 36 V；2 A 限流表值仅用于选型筛查，不能据此声称故障安全。",
        "bench_acceptance": "68 kΩ 跨阻前端负轨幅值至少 3.71 V；正负电源瞬时跨度不超过 10 V。",
        "requires_validation": ["测 +5V 启动浪涌、反复断电残压、失电时序和上下游限流",
                                "测全负载跨阻摆幅、开关跨轨峰值、参考稳定性以及 ADC 噪声",
                                "测断续导通、环路相位裕量、负载阶跃、纹波、实际效率和热升",
                                "测电感峰值与饱和、二极管反压及 SW 尖峰、电容直流偏压降容和纹波电流"],
    }
