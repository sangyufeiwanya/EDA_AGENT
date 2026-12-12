"""A narrow, independently checkable TPS63700 prototype design, not a generic net editor."""

from collections import Counter
from math import ceil, floor

from . import erc_reconcile, sexp
from .schematic_blocks import review_block_drawings
from .schematic_drawing import symbol_pins
from .spec import DesignError


TI = "https://www.ti.com/lit/ds/symlink/tps63700.pdf"
PIN_NAMES = ("COMP", "GND", "VIN", "EN", "IN", "SW", "PS_GND", "OUT", "FB", "VREF", "PP")
OLD, NEW, OUTPUT, DIODE = "C11338", "C54792", "-VA5", "C490381"
SHARED = {"+5V", "+VA5", OUTPUT, "REF25", "GND"}
# TI SLVS530D §5, §6.5, Fig. 9, §8.2.2.3. R3 and the series feed-forward network set this variant.
SUPPORT = {
    "C109318": ("R", "+5V", "VIN"), "C14663": ("C", "VIN", "GND"),
    "C115052": ("C", "COMP", "GND"), "C107083": ("C", "VREF", "GND"),
    "C326755": ("R", "VREF", "FB"), "C719312": ("R", "FB", OUTPUT),
    "C780206": ("L", "SW", "GND"),
}
FEED_FORWARD = {"C342892": "C", "C855559": "R"}
BULK = "C424136"
MODELS = {NEW: "TPS63700DRCR", DIODE: "SL03-GS08", "C14663": "CC0603KRX7R9BB104",
          "C109318": "RC0603FR-0710RL", "C115052": "CC0603KRX7R0BB472", "C107083": "CC0603KRX7R9BB224",
          "C342892": "CGA3E2C0G1H100DT0Y0N", "C855559": "AT0603BRD07100KL", BULK: "GRM32ER71E226ME15L",
          "C780206": "SRN4018-4R7M", "C326755": "RT0603BRE07150KL", "C719312": "RT0603BRD07560KL"}


def require(ok, why):
    if not ok:
        raise DesignError(why)


def _connections(drawing):
    refs = {p.ref for p in drawing.placements}
    nets, pins = set(), {ref: {} for ref in refs}
    for net in drawing.nets:
        require(net.name not in nets and (net.shared or len(net.pins) >= 2), f"{net.name} 重名或局部网缺少真实端点")
        nets.add(net.name)
        for ref, pin in net.pins:
            require(ref in refs and pin not in pins[ref], f"{ref}.{pin} 未放置或接入多条网络")
            pins[ref][pin] = net.name
    require({n.name for n in drawing.nets if n.shared} == SHARED
            and len(set(drawing.power_flags)) == len(drawing.power_flags), "模拟电源共享接口或供电标记不一致")
    return pins


def _one(iterable, description):
    matches = list(iterable)
    require(len(matches) == 1, f"缺少唯一的{description}")
    return matches[0]


def _original_group(original, regulator):
    parts = {p.ref: p.part for p in original.placements}
    pins = _connections(original)
    unit = pins[regulator]
    require(parts[regulator] == OLD and set(unit) == set("12345") and
            (unit["1"], unit["2"], unit["4"]) == (OUTPUT, "+VA5", "GND"), "原逆变器实体端点不符合已核验的 TPS60403")
    fly = {unit["3"], unit["5"]}
    require(len(fly) == 2 and not fly & SHARED, "原飞跨两端未隔离")
    cap = _one((ref for ref, code in parts.items() if code == "C559769" and set(pins[ref].values()) == fly), "飞跨电容")
    require(all(r in {cap, regulator} for net in original.nets if net.name in fly for r, _ in net.pins),
            "原飞跨网络另有负载，不能替换")
    output = _one((ref for ref, code in parts.items() if code == "C45783"
                   and set(pins[ref].values()) == {OUTPUT, "GND"}), "原负轨储能电容")
    require(any(code == erc_reconcile.BEAD and pins[r] == {"1": "+5V", "2": "+VA5"} for r, code in parts.items())
            and {erc_reconcile.AMP, erc_reconcile.REF} <= set(parts.values()), "原页缺少隔离磁珠或基准支路")
    return {regulator, cap, output}, output, fly, pins


def compare(original, drawing, regulator):
    """Compare *all* retained units, coordinates, NC, and named edges before accepting a replacement."""
    replaced, output, fly, old_pins = _original_group(original, regulator)
    pins = _connections(drawing)
    fixed = {(p.ref, p.unit): p for p in original.placements if p.ref not in replaced}
    fixed_refs = {r for r, _ in fixed}
    kept = [p for p in drawing.placements if p.ref in fixed_refs]
    require(len(fixed) == len(kept) and all(fixed.get((p.ref, p.unit)) == p for p in kept)
            and len({(p.ref, p.unit) for p in kept}) == len(fixed)
            and all(old_pins[ref] == pins[ref] for ref in fixed_refs)
            and Counter(original.no_connects) == Counter(drawing.no_connects)
            and all(r in fixed_refs for r, _ in drawing.no_connects), "非逆变支路的位号、位置、连接或 NC 被改动")
    require(not fly & {n.name for n in drawing.nets}, "原飞跨局部网不得沿用")
    new = [p for p in drawing.placements if p.ref not in fixed_refs]
    refs = {p.ref: p.part for p in new}
    require(len(refs) == len(new) and all(p.unit == 1 for p in new)
            and refs.get(regulator) == NEW and refs.get(output) == BULK
            and Counter(refs.values()) == Counter([NEW, DIODE, BULK, BULK, *SUPPORT, *FEED_FORWARD]),
            "新支路限单个 TPS63700、指定二极管与完整支持件，须沿用逆变器和输出电容位号")
    device = pins[regulator]
    require(set(device) == {str(i) for i in range(1, 12)}, "TPS63700 必须接入 1–10 脚与裸露焊盘 11")
    node = {name: device[str(i)] for i, name in enumerate(PIN_NAMES, 1)}
    require(node["IN"] == "+5V" and node["OUT"] == OUTPUT and node["VIN"] == node["EN"]
            and node["PS_GND"] == node["PP"] == node["GND"] == "GND",
            "TPS63700 必须从磁珠前 +5V 取电，EN 接滤波 VIN，OUT 接负轨，两个地脚与 EP 接地")
    locals_ = {node[n] for n in ("VIN", "COMP", "VREF", "FB", "SW")}
    previous = {n.name for n in original.nets}
    require(len(locals_) == 5 and not locals_ & previous, "VIN、COMP、VREF、FB 和 SW 均需独立局部网")
    ff = []
    for ref, code in refs.items():
        if ref == regulator:
            continue
        physical = pins[ref]
        ends = set(physical.values())
        require(set(physical) == {"1", "2"} and len(ends) == 2, f"{ref} 两端缺失或同网")
        if code in SUPPORT:
            kind, a, b = SUPPORT[code]
            require(ref.startswith(kind) and ends == {node.get(a, a), node.get(b, b)}, f"{ref} {code} 未跨接 {a}/{b}")
        elif code == BULK:
            expected = OUTPUT if ref == output else "+5V"
            require(ref.startswith("C") and ends == {expected, "GND"}, f"{ref} 应为 {expected} 对地的 22 µF")
        elif code == DIODE:
            require(ref.startswith("D") and physical == {"1": node["SW"], "2": OUTPUT},
                    f"{ref} 肖特基须阴极接 SW，阳极接负轨")
        else:
            require(ref.startswith(FEED_FORWARD[code]), f"{ref} 前馈网络器件类型不符")
            ff.append(ends)
    series = ff[0] & ff[1]
    require(len(series) == 1 and not series & (previous | locals_) and
            (ff[0] ^ ff[1]) == {node["FB"], OUTPUT}, "10 pF 与 100 kΩ 须串联，独立跨接 560 kΩ 反馈电阻")
    old_flags, flags = set(original.power_flags), set(drawing.power_flags)
    require(flags == (old_flags - {"REF25"}) | {"+VA5", node["VIN"]} and OUTPUT in flags,
            "只允许按实证移除 REF25 标记、补 +VA5 和滤波 VIN；负轨须保留，SW 禁止添加标记")
    return refs


def imported(materials, refs, drawing, regulator):
    for ref, code in refs.items():
        part = materials.parts[code]
        names = symbol_pins(part)
        numbers = Counter(p["number"] for p in names)
        pads = Counter(str(p[1]) for p in sexp.children(materials.library.read_footprint(part.footprint_path), "pad")
                       if p[1] and str(p[2]) != "np_thru_hole")
        count = 11 if ref == regulator else 2
        require(part.code == code and part.mpn.upper() == MODELS[code].upper()
                and numbers == pads == Counter(str(i) for i in range(1, count + 1)),
                f"{ref} {code} 型号或实际引脚/焊盘未对应已核验的器件")
        role = {p["number"]: p for p in names}
        if ref == regulator:
            require([role[str(i)]["name"].upper() for i in range(1, 12)] == list(PIN_NAMES),
                    "TPS63700 导入引脚与 TI DRC 脚表不符")
            require((OUTPUT in drawing.power_flags) == (role["8"]["type"] != "power_out"),
                    "负轨供电标记必须符合 OUT 的真实导入属性")
        if code == DIODE:
            require((role["1"]["name"].upper(), role["2"]["name"].upper()) in {("K", "A"), ("C", "A")},
                    "整流器物理极性未经核实")


def prove_flags(state, plan, block, before, after, report):
    """Only the original exact powered path and original KiCad errors justify flag-only corrections."""
    pages = review_block_drawings(state["inputs"].output, plan, state["block_records"], state["snapshot"])
    circuit = erc_reconcile._Circuit(pages, state["materials"])
    proposals = circuit.proposals()
    issues = erc_reconcile._issues(state["snapshot"], report)
    confirmed, _ = erc_reconcile._match(state, proposals, issues)
    file, = state["block_records"][block.id]["sheets"]
    changes = set(before.power_flags) ^ set(after.power_flags)
    matches = [a for a in confirmed if a["file"] == file and a["network"] in changes
               and (a["action"], a["network"]) in {("remove_flag", "REF25"), ("filtered_supply", "+VA5")}]
    converter, = [p.ref for p in after.placements if p.part == NEW]
    vin = _connections(after)[converter]["3"]
    require({a["network"] for a in matches} == changes - {vin} and circuit.buck(("", "+5V")),
            "缺少原始 ERC 与真实驱动链的双重供电标记依据")
    matches.append({"action": "filtered_supply", "network": vin,
                    "evidence": f"{circuit.buck(('', '+5V'))} → 10 Ω → {converter}.3 VIN 与 .4 EN，100 nF 对地"})
    return matches


def envelope():
    # §6.5 excludes divider tolerance. Include IFB × R3 separately as an extra conservative estimate.
    nominal = 1.213 * 560 / 150
    bias = 2e-9 * 560000 * 1.001
    lo = floor(1000 * (nominal * 0.97 * 0.999 / 1.001 - bias)) / 1000
    hi = ceil(1000 * (nominal * 1.03 * 1.001 / 0.999 + bias)) / 1000
    return {"source": TI, "scope": "原理图原型、20–30 °C 规划，非保证值、非实测或放行",
            "vin_v": [4.8, 5.2], "r_vref_fb_ohm": 150000, "r_fb_out_ohm": 560000,
            "nominal_v": -nominal, "magnitude_v": [lo, hi], "tia_v": 50e-6 * 80600 * 1.001,
            "required_magnitude_v": 4.19, "swing_margin_v": lo - 4.19,
            "hct_span_v": 5.2 + hi, "hct_static_margin_v": 10 - 5.2 - hi,
            "estimated_load_ma": 58, "sizing_case_ma": 80, "efficiency_assumption": 0.75,
            "estimated_5v_ma": 58 * hi / (4.8 * 0.75), "sizing_5v_ma": 80 * hi / (4.8 * 0.75),
            "allocation_5v_ma": 90, "front_end_budget_ma": 170,
            "assumptions": "仅按 PWM ±3%、分压各 ±0.1% 与 2 nA × R3 筛查，轻载及 58 mA 可能断续导通，"
                           "不能把此范围当作 DCM 保证。80 mA 为额外校核点，不是 58 mA 常态。",
            "bench_acceptance": "验证负轨幅值 4.36–4.74 V、跨轨瞬时不大于 10 V、满量程所需幅值至少 4.19 V。",
            "requires_validation": ["模拟开关两电源跨度在启停、纹波、阶跃和最差负载下的裕量",
                                    "满量程跨阻摆幅、反馈精度、噪声和稳定性",
                                    "负轨效率、限流、启动时序、负载瞬变、纹波、热设计、电容偏压和磁件饱和"]}
