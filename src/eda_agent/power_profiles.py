"""Manufacturer checks supplement, but never replace, independent power-stage review."""

import re

from . import sexp
from .schematic_drawing import symbol_pins
from .spec import DesignError


TVS = "https://www.st.com/resource/en/datasheet/smbj28ca.pdf#page=3"
DIODE = "https://www.st.com/resource/en/datasheet/stps3150.pdf#page=2"
CONVERTER = "https://www.ti.com/lit/ds/symlink/lmr38020.pdf#page=3"
PIN_NAMES = dict(enumerate(("GND", "EN", "VIN", "RT/SYNC", "FB", "PG", "BOOT", "SW", "EP"), 1))


def scope_notes(drawing, parts, task, *, reference_only=False):
    notes = ["用户原任务优先于原草案。24V 为标称输入；候选工作范围及脉冲均为设计假设，"
             "不代表整机负载、热设计、浪涌试验或 IEC 认证已通过。"]
    if reference_only:
        notes[0] = ("用户原任务优先。24V 为标称输入；正常工作范围属于样机设计假设。"
                    "TVS 曲线的脉冲电流仅为该分流器件的厂家钳位电压测试条件，不是整板规定脉冲，"
                    "更非保险丝、串联二极管支路电流或认证。")
    for p in drawing.placements:
        if (p.ref.startswith("F") and p.part == "C44669" and parts[p.part].mpn.upper() == "0452001.MRL"):
            if re.search(r"自恢复|可复位|PPTC|resettable", task, re.I):
                raise DesignError("原任务涉及可复位保护，不能以一次性保险丝覆盖，请单独核对约束")
            notes.append(f"{p.ref}（C44669，Littelfuse 0452001.MRL）为经本次联动修订的慢断一次性保险丝，"
                         "不是自动恢复；原草案自恢复叙述被此限定方案替代。")
    return notes


def validate(item, source, load, issue, parts):
    """Return the one converter ref with a complete, independently specified pin profile, if applicable."""
    def device(key, ref):
        return parts[next(p.part for p in item.owners[key].drawing.placements if p.ref == ref)]

    tvs = device(source, issue["ref"])
    diode = device(source, item.producer[0])
    v = item.limits
    if tvs.code in {"C133666", "C96335"} or tvs.mpn.upper() in {"SMBJ26A-TR", "SMBJ28A-TR"}:
        raise DesignError("保险后、串联防反之前须用双向 TVS，不允许沿用单向器件")
    if tvs.code == "C133664":
        # ST SMBJxxA/CA Table 2. Reference pulses, not hot derating or system surge compliance.
        if (tvs.mpn.upper() != "SMBJ28CA-TR" or v.tvs_standoff_v != 28
                or (v.waveform_us, v.pulse_a, v.tvs_clamp_v) not in {("8/20", 68, 59), ("10/1000", 13.8, 45.4)}):
            raise DesignError(f"C133664 工作电压或电流/脉冲/钳位组合不符：{TVS}")
    if diode.code == "C40041" and (diode.mpn.upper() != "STPS3150U" or item.producer[1] != "1"
                                    or 2 * v.tvs_clamp_v >= 150):
        raise DesignError(f"C40041 极性或反向耐压裕量不符：{DIODE}")

    ref, pin = item.converter_vin
    part = device(load, ref)
    if part.mpn.upper().startswith("TPS54331") and (v.converter_max_v > 28 or v.converter_abs_v > 30):
        raise DesignError("TPS54331 不能按高压降压器的额定值核验")
    if part.code != "C5219334":
        return None
    # TI SNVSC40E Table 6-1 and sections 7.1 / 7.3; the actual DDA symbol exposes EP as pad 9.
    names = {str(i): name for i, name in PIN_NAMES.items()}
    if (part.mpn.upper() != "LMR38020FSDDAR" or pin != "3"
            or (v.converter_max_v, v.converter_abs_v) != (80, 85)
            or {p["number"]: p["name"] for p in symbol_pins(part)} != names):
        raise DesignError(f"C5219334 的型号、额定值或实体引脚表不符：{CONVERTER}")
    drawing = item.owners[load].drawing
    nets = {(r, p): n.name for n in drawing.nets for r, p in n.pins}
    node = {name: nets.get((ref, pin)) for pin, name in names.items()}

    def bridge(prefix, a, b):
        return a and b and a != b and any(p.ref.startswith(prefix) and
            {net for (r, _), net in nets.items() if r == p.ref} == {a, b} for p in drawing.placements)

    local = {node[name] for name in ("BOOT", "SW", "FB", "RT/SYNC")}
    if not (node["GND"] == node["EP"] == "GND" and node["VIN"] == item.rail and node["EN"] not in {None, "GND"}
            and len(local) == 4 and not local.intersection({None, "GND", item.rail, "+5V"})
            and bridge("C", node["BOOT"], node["SW"]) and bridge("L", node["SW"], "+5V")
            and bridge("R", node["RT/SYNC"], "GND") and bridge("R", node["FB"], "+5V")
            and bridge("R", node["FB"], "GND") and bridge("C", "+5V", "GND")
            and (not node["PG"] or bridge("R", node["PG"], "+5V"))):
        raise DesignError(f"{ref} 需核对 GND/EP、使能、定时、反馈、PG、BOOT、SW 与输出网络：{CONVERTER}")
    return ref


def unspecified_pins(snapshot, record, ref):
    """Only the profiled, fully pin-checked physical unit can inherit the existing KiCad warning policy."""
    if not ref:
        return set()
    file, = record["sheets"]
    path = next(p.file for p in snapshot.pages if p.file.as_posix() == file)
    tree = sexp.parse(snapshot.files[path].source)
    physical = record["references"][file][ref]
    placed, = [s for s in sexp.children(tree, "symbol") if any(p[1:3] == ["Reference", physical]
                                                              for p in sexp.children(s, "property"))]
    return {str(sexp.child(p, "uuid")[1]) for p in sexp.children(placed, "pin")}
