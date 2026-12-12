"""Prototype-only electrical screens and explicit transfer of a separate, proven rail deficit."""

from collections import defaultdict
import re

from .board import load_netlist_xml
from .material_usage import owner_evidence
from .schematic_blocks import shared_sheet_owners
from .spec import DesignError


LDO, PUMP = "C6186", "C11338"
DEVICES = {LDO: ("AMS1117-3.3", "linear_regulator"), PUMP: ("TPS60403DBVR", "inverting_pump")}
AMP, MUX, BEAD = "C110074", "C3656802", "C14709"
PROFILES = {
    LDO: "https://datasheet.lcsc.com/datasheet/pdf/e6935943fc6b1bbf350a1a0f3e90dc4a.pdf?productCode=C6186#page=2",
    PUMP: "https://www.ti.com/lit/ds/symlink/tps60403.pdf#page=11",
    AMP: "https://www.ti.com/lit/ds/symlink/opa2192.pdf#page=9",
    MUX: "https://assets.nexperia.com/documents/data-sheet/74HC_HCT4051_Q100.pdf#page=6",
}
VALIDATION = {
    "pulse_coordination": "现场源阻抗、故障电流、TVS 分流、保险丝熔断/分断、二极管支路浪涌及热配合",
    "inrush_and_loop": "启动冲击、有效电容、负载阶跃、稳定性和环路裕量",
    "simultaneous_load": "同时采集、通信及满量程下总电流和各支路负载、压降",
    "thermal": "明确最高环境温度、铜面积、实际温升和结温余量",
    "negative_swing": "负轨轻重载及启动时压差、运放负摆幅和模拟开关跨电源电压",
}


def _require(ok, msg):
    if not ok:
        raise DesignError(msg)


def check_scope(task, case):
    if not case or not case.prototype:
        return
    # This route cannot turn a specified surge/qualification/environment into a future board test.
    _require(not re.search(r"浪涌|雷击|热插拔|涌流|高温|环境温度|全温|耐压试验|量产|认证|"
                           r"温度范围|℃|°\s*C|surge|inrush|qualification|\b(?:ESD|EFT|IEC)\b|IEC\s*\d", task, re.I),
             "明确的抗扰、环境或量产要求须按原任务完整复核，不能改为样机台架待验")
    p = case.prototype
    _require(p.vout_min_v <= 5 and len({b.ref for b in p.branches}) == len(p.branches), "分支位号重复或电源下限矛盾")
    totals = defaultdict(float)
    for branch in p.branches:
        _require(branch.group <= len(case.load_budget), f"{branch.ref} 负载分组不存在")
        totals[branch.group] += branch.input_budget_ma
        _require(totals[branch.group] <= case.load_budget[branch.group - 1].current_ma,
                 f"{branch.ref} 分配的输入电流超过分组预算")


def _linear(case, branch):
    p = case.prototype
    # C6186 pp. 2–3: 3.201–3.399 V; also screen the 10/25 mV line/load sensitivity.
    low, high = 3.201 - .035, 3.399 + .035
    _require(branch.iq_ma >= 11 and branch.load_ma + branch.iq_ma <= branch.input_budget_ma
             and branch.load_ma <= 800 and p.vout_min_v - high >= 1.3 and branch.theta_ja_c_per_w >= 90,
             f"{branch.ref} 静态电流、负载、压差或热阻假设不足")
    power = ((case.vout_max_v - low) * branch.load_ma + case.vout_max_v * branch.iq_ma) / 1000
    junction = p.ambient_max_c + power * branch.theta_ja_c_per_w
    _require(junction < 125, f"{branch.ref} 估算结温 {junction:.2f}°C 超出工作上限或无余量")
    return {"sensitivity_power_w": power, "estimated_tj_c": junction, "junction_limit_c": 125,
            "required_theta_below_c_per_w": (125 - p.ambient_max_c) / power, "dropout_margin_v": p.vout_min_v-high-1.3,
            "qualification": "SOT-223 结温估算依赖铜面积，90°C/W 不是保证上限。需按实际 PCB 复核。", "deficit": False}


def _pump(case, branch, codes, nets):
    rail = branch.output_rail
    supply = nets[branch.ref, "2"]
    links = [r for r, c in codes.items() if c == BEAD
             and {nets.get((r, "1")), nets.get((r, "2"))} == {"+5V", supply}]
    _require(supply not in {rail, "GND"} and (supply == "+5V" or len(links) == 1), "负压支路未由实际 +5V 供电")
    amps = [r for r, c in codes.items() if c == AMP and nets.get((r, "4")) == rail]
    mux = [r for r, c in codes.items() if c == MUX and nets.get((r, "7")) == rail]
    _require(amps and all(nets.get((r, "8")) == supply for r in amps)
             and all(nets.get((r, "16")) == supply for r in mux), "负轨负载及正轨对应关系未核实")
    _require(4.75 <= branch.source_min_v <= case.prototype.vout_min_v
             and case.vout_max_v <= branch.source_max_v <= 5.25
             and branch.effective_r_ohm >= 15 and branch.running_light_ma <= min(branch.load_ma, 2 * len(amps))
             and 3 * len(amps) <= branch.load_ma < 60 and branch.input_budget_ma > branch.load_ma,
             "泵的输入范围、负载、等效内阻或输入电流预算不成立")
    # TI SLVS324C §8.3.1, eq. 1: room-temperature approximation, not a regulated rail or guaranteed minimum.
    magnitude = branch.source_min_v - branch.effective_r_ohm * branch.load_ma / 1000
    span = 2 * branch.source_max_v - 15 * branch.running_light_ma / 1000
    _require(magnitude > 0, "负压泵模型已超出适用范围")
    return {"room_model_magnitude_v": magnitude, "required_magnitude_v": branch.required_magnitude_v,
            "deficit": magnitude < branch.required_magnitude_v or bool(mux and span > 10),
            "running_light_span_v": span, "unloaded_span_screen_v": 2 * branch.source_max_v,
            "mux_span_limit_v": 10 if mux else None, "op_amp_packages": amps, "mux_packages": mux,
            "qualification": "非稳压泵。室温模型仅作敏感性筛查，非保证值；启动、轻载、满载摆幅均需另核。"}


def evaluate(candidate, item, xml):
    """Called only after full native component, partition and owner checks."""
    case = item.schematic_assumptions
    root = load_netlist_xml(xml)
    parts = {c.get("ref"): c for c in root.findall("./components/comp")}
    codes = {r: c.findtext("./fields/field[@name='LCSC Part']") for r, c in parts.items()}
    nets = {(node.get("ref"), node.get("pin")): n.get("name")
            for n in root.findall("./nets/net") for node in n.findall("node")}
    actual = {r for r, code in codes.items() if code in DEVICES}
    _require(actual == {b.ref for b in case.prototype.branches}, "已知实际供电支路与预算责任位号不一致")
    result = {}
    for b in case.prototype.branches:
        ref, code = b.ref, codes[b.ref]
        order, kind = DEVICES[code]
        _require(parts[ref].findtext("./fields/field[@name='MPN']", "").upper() == order and kind == b.kind,
                 f"{ref} 在用物料与支路类型不一致")
        block, = [key for key, row in candidate["block_records"].items() if
                  any(ref in table.values() for table in row["references"].values())]
        _require(block not in item.owners and block in case.load_budget[b.group-1].blocks,
                 f"{ref} 功能块不属于已分配的负载组")
        expected = ({"1": "GND", "2": b.output_rail, "3": "+5V", "4": b.output_rail}
                    if code == LDO else {"1": b.output_rail, "4": "GND"})
        _require(all(nets.get((ref, pin)) == net for pin, net in expected.items()), f"{ref} 实际供电端点不符")
        calculation = _linear(case, b) if code == LDO else _pump(case, b, codes, nets)
        result[ref] = {"block": block, "lcsc_part": code, "branch": b.model_dump(mode="json"),
                       "calculation": calculation}
    return {"branches": result, "references": PROFILES, "validation_required": VALIDATION,
            "scope": "原理图样机。上游额定与工作范围、每个下游支路分别评定；未决支路禁止整机交付。"}


def record(candidate, item, plan, audit, review):
    """Only the independently confirmed, off-owner pump shortfall can transfer. Never a circuit pass."""
    data = audit["prototype_review"]
    required = data["validation_required"]
    _require(sorted(v.id for v in review.validation_items) == sorted(required)
             and len({v.measurement for v in review.validation_items}) == len(required),
             "缺少逐项、可区分的实板验收方法与判据")
    _require(sorted(c.id for c in review.branches) == sorted(data["branches"]), "独立审核未逐一核实真实供电支路")
    pending = []
    for result in review.branches:
        ref = result.id
        info = data["branches"][ref]
        deficit = info["calculation"]["deficit"]
        if not deficit:
            _require(result.verdict == "pass", f"{ref} 未决电源问题：{result.evidence}")
            continue
        _require(info["lcsc_part"] == PUMP and result.verdict == "unresolved",
                 f"{ref} 负轨计算不成立，不得以审查意见放行")
        block, rail = info["block"], info["branch"]["output_rail"]
        consumers = {key for key, _ in shared_sheet_owners(plan.blocks).get(rail, set())}
        _require(block in consumers and len(consumers) >= 2 and not (consumers & item.owners.keys()),
                 "负轨不是独立于两页电源的跨页设计问题")
        owners = sorted(consumers | item.owners.keys())
        pending.append({**info, "status": "pending", "kind": "inverting_pump", "ref": ref,
            "output_rail": rail, "owners": owners, "owner_evidence": owner_evidence(candidate, owners),
            "audit": audit["report"], "netlist_sha256": audit["netlist_sha256"], "review": result.model_dump(),
            "reason": result.evidence})
    _require(len(pending) <= 1, "多个独立负轨问题不能由单项移交处理")
    audit["power_validation"] = {"release_status": "blocked", "audit": audit["report"],
        "validation_items": [v.model_dump() for v in review.validation_items]}
    return pending


def stage_hold(candidate, audit, pending):
    candidate["schematic_design"]["power_validation"] = audit["power_validation"]
    if not pending:
        return {}
    issue, = pending
    block = issue["block"]
    row = candidate["block_records"][block]
    _require(not row.get("pending_branch_findings") and not row.get("pending_design_findings"),
             "下游已有设计事项，不能重复覆盖")
    candidate["block_records"][block] = {**row, "status": "branch_pending", "pending_branch_findings": pending}
    candidate["block_queue"] = [block] + [key for key in candidate["block_queue"] if key != block]
    audit["pending_branch_findings"] = pending
    reason = (f"仅上游两页通过原理图复核；{block} {issue['ref']} {issue['output_rail']} "
              f"存在未解决的支路设计问题，整图未通过：{issue['reason']}")
    return {"status": "needs_human_review", "failed_stage": "draw_function_block", "reason": reason}
