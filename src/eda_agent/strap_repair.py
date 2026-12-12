"""One-shot recovery of a specific hashed draft, not a generic net-edit API.

The profile is an explicit design choice. Do not infer serial mode, external
reference, pin states, or authorization to alter a project from model prose.
"""

import re
from collections import Counter
from hashlib import sha256
from pathlib import Path
from typing import Literal
from xml.etree.ElementTree import ParseError

from pydantic import Field, ValidationError

from .ads8588s import _fixed_span, ads8588s_findings
from .materials import pin_signature
from .schematic_blocks import Block, BlockPlan, BlockReply, concrete_net, drawing_digest
from .schematic_clearance import verify_candidate_pages
from .schematic_drawing import DrawingRecord
from .spec import DesignError


# TI SBAS642A §6, §§8.3.8, 8.4.1.1–4, 8.4.1.12–17, 8.4.2.3.
_TI = "https://www.ti.com/lit/ds/symlink/ads8588s.pdf"
_ADC = ("C575544", "ADS8588SIPMR")
_REF_CAP = ("C116808", "1210B106K500NT")  # FH 10 µF X7R; https://www.lcsc.com/product-detail/C116808.html
_DB_LOW = tuple(map(str, (*range(16, 23), *range(27, 34))))
_AGND = ("2", "26", "35", "40", "41", "47", "43", "46")
_AVDD = ("1", "37", "38", "48")


class StrapRepair(DrawingRecord):
    block: str = Field(pattern=r"^[a-z][a-z0-9_]{0,24}$")
    attempt: int = Field(strict=True, ge=1, le=999999)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    ref: str = Field(pattern=r"^[A-Za-z]+[1-9][0-9]*$", max_length=30)
    profile: Literal["ads8588s-5v-external-serial"]
    supply: str = Field(pattern=r"^(?:\+?3(?:V3|\.3V)|DVDD|VDDIO)$")
    ground: str = Field(pattern=r"^(?:GND|AGND|0V)$")
    reference: str = Field(min_length=1, max_length=24)
    serial_data: str = Field(min_length=1, max_length=24)
    join_refcaps: bool = Field(strict=True)

    @property
    def source(self):
        return f"reports/blocks/{self.block}/drawing-{self.attempt:02d}.json"


def _require(condition, reason):
    if not condition:
        raise DesignError("固定模式修复拒绝：" + reason)


def _scope(plan: BlockPlan, block: Block, request: StrapRepair, task: str):
    _require(block.id == request.block and block.channels_per_copy == 8 and _fixed_span(block.scope) == "5",
             "须有明确且唯一的每片 8 路、量程 ±5 V 约定")
    text = "；".join([task, block.scope, plan.interface, *(row.decision for row in plan.decisions)])
    _require(not re.search(r"±\s*10\s*V|(?:量程|\bRANGE\b)[^。;；,，\n]{0,20}(?:动态|切换|可调|GPIO|高电平|=\s*1)"
                           r"|内部(?:参考|基准)|internal ref|REFSEL\s*(?:=\s*1|高)|并口读|并行字节|parallel byte",
                           text, re.I), "任务或设计约定与固定量程、外部基准或串行读出存在歧义")
    _require("DOUTA" in block.scope.upper() and "DOUTA" in request.serial_data.upper()
             and request.reference in block.scope and re.search(r"共享基准|外部基准|external reference", block.scope, re.I)
             and {request.reference, request.serial_data, request.ground, request.supply} <= set(block.shared)
             and any(request.reference in other.shared for other in plan.blocks if other.id != block.id),
             "缺少已约定的 DOUTA 串行读出、共享外部基准或电源网络")


def bind_repair(saved: dict, proposal: StrapRepair, task: str):
    _require(saved.get("status") == "failed" and saved.get("failed_stage") == "draw_function_block"
             and saved.get("block_queue", [])[:1] == [proposal.block], "只能修复当前绘制失败的功能块")
    record = saved["block_records"][proposal.block]
    _require(proposal.attempt <= record.get("drawing_attempt", 0) and _ADC[0] in record.get("codes", [])
             and not any(record.get(key) for key in ("pending_strap_repair", "requested", "pending_materials",
                                                        "feedback_guard", "pin_repair_parts", "strap_repairs")),
             "原草稿不属于可恢复的 ADC 绘图轮次，或另有未完成的修复")
    plan = BlockPlan.model_validate(saved["block_plan"])
    block = next((item for item in plan.blocks if item.id == proposal.block), None)
    _require(block is not None, "功能块不在当前计划中")
    _scope(plan, block, proposal, task)
    record["pending_strap_repair"] = proposal.model_dump()


def _physical(part, identity, count):
    _require(part and (part.code, part.mpn.upper()) == identity, f"物料身份不符：{identity[0]} {identity[1]}")
    pins = Counter(row[-1] for row in pin_signature(part.symbol).elements())
    pads = Counter(row[1] for row in part.footprint_geometry.elements() if str(row[0]) == "pad" and row[1])
    _require(pins == pads == Counter(map(str, range(1, count + 1))), f"{part.code} 的实际引脚或焊盘数量、编号不符")


def _checked_profile(drawing, block: Block, request: StrapRepair, materials, *, apply: bool):
    """Modify only a private copy. Re-run on the candidate with apply=False as a postcondition."""
    ref, supply, ground = request.ref, request.supply, request.ground
    placements = {p.ref: p for p in drawing.placements}
    _require(len(placements) == len(drawing.placements) and [p.ref for p in drawing.placements
             if p.part in {_ADC[0], "C1543171"}] == [ref], "每份模板须恰有一个指定的 ADS8588S，不能修改展开图")
    _physical(materials.parts.get(placements[ref].part), _ADC, 64)
    nets = {net.name: net for net in drawing.nets}
    _require(len(nets) == len(drawing.nets) and {n.name for n in drawing.nets if n.shared} == set(block.shared),
             "网络重名或原模板接口不符")
    endpoints = [pin for n in drawing.nets for pin in n.pins] + drawing.no_connects
    _require(len(set(endpoints)) == len(endpoints) and {p for r, p in endpoints if r == ref} == set(map(str, range(1, 65))),
             "物理引脚缺失、重复或与 NC 冲突")
    names = {pin: net.name for net in drawing.nets for pin in net.pins}
    pin = {p: names.get((ref, p)) for p in map(str, range(1, 65))}
    _require(all(pin[n] == ground for n in (*_AGND, "3", "4", "5", *map(str, range(50, 65, 2))))
             and all(pin[n] == supply for n in ("6", "7", "23"))
             and all(pin[n] == pin["1"] for n in _AVDD) and pin["1"] in block.shared,
             "须有唯一 AGND/REFGND 和输入回地；DVDD、串行选择、STBY 必须均直接接数字电源")
    # A lone reference label is not a filter. Keep the documented external 2.5 V path;
    # don't infer or change capacitance from the text of the reply.
    _require(pin["42"] == request.reference and any(
        r in placements and placements[r].part == "C559769" and pad in {"1", "2"}
        and names.get((r, "2" if pad == "1" else "1")) == ground
        for r, pad in nets[request.reference].pins), "外部基准缺少原有滤波支路")
    roles = [ground, supply, pin["1"], request.reference, pin["9"], pin["11"], pin["12"], pin["13"], pin["14"],
             request.serial_data, *(pin[str(n)] for n in range(49, 64, 2))]
    _require(len(set(roles)) == len(roles) and set(roles) <= set(block.shared) and pin["9"] == pin["10"]
             and pin["24"] == request.serial_data and pin["42"] == request.reference and pin["15"] == pin["25"] is None,
             "共享输入、串行控制、外部基准、转换触发或未用输出不符合已审配置")
    for p in ("13", "14", "24"):
        _require(len({concrete_net(pin[p], block, i) for i in range(block.copies)}) == block.copies,
                 f"{ref}.{p} 的逐片端点不独立")
    changes = []
    for p in ("8", "34", *_DB_LOW):
        if pin[p] == ground:
            continue
        _require(apply and pin[p] == (supply if p in {"8", "34"} else None),
                 f"{ref}.{p} 不是允许的电源直连或显式 NC，不改动控制线、上拉或外部逻辑")
        old = drawing.no_connects if pin[p] is None else nets[supply].pins
        old.remove((ref, p))
        nets[ground].pins.append((ref, p))
        changes.append({"pin": p, "from": pin[p], "to": ground})

    a, b = pin["44"], pin["45"]
    _require(a in nets and b in nets and not nets[a].shared and not nets[b].shared,
             "REFCAPA/B 必须是片内专用局部网")
    for name in {a, b}:
        endpoints = [ep for ep in nets[name].pins if ep not in {(ref, "44"), (ref, "45")}]
        _require(len(endpoints) == (2 if a == b else 1), "REFCAP 存在额外负载或缺少已审旁路电容")
        for cap, pad in endpoints:
            _require(cap in placements and pad in {"1", "2"} and names.get((cap, "2" if pad == "1" else "1")) == ground,
                     "REFCAP 电容不是独立对地连接")
            _physical(materials.parts.get(placements[cap].part), _REF_CAP, 2)
    if a != b:
        _require(apply and request.join_refcaps, "未授权合并独立的 REFCAP 局部网")
        nets[a].pins.extend(nets[b].pins)
        drawing.nets.remove(nets[b])
        changes.append({"local_net": b, "to": a, "pins": nets[b].pins})
    return changes


def recover(state, plan, block, record, proposal, context):
    request = StrapRepair.model_validate(proposal)
    inputs = state["inputs"]
    _scope(plan, block, request, inputs.task or "")
    sheets = record.get("sheets", [])
    _require(not sheets or (len(sheets) == len(set(sheets)) == block.copies and all(
        Path(name) in state["snapshot"].files and sha256(state["snapshot"].files[Path(name)].source.encode()).hexdigest()
        == record.get("sheet_digests", {}).get(name) for name in sheets)), "已有图页摘要不一致，拒绝覆盖")
    try:
        data = (inputs.output / request.source).read_bytes()
        _require(sha256(data).hexdigest() == request.sha256, "草稿摘要不符")
        reply = BlockReply.model_validate_json(data.decode("utf-8-sig"))
    except (OSError, UnicodeError, ValidationError) as error:
        raise DesignError("不能读取已选 ADC 草稿") from error
    _require(reply.drawing and not reply.interface_issue and not reply.missing_materials, "原草稿有待解决的接口或物料问题")
    drawing = reply.drawing.model_copy(deep=True)
    changes = _checked_profile(drawing, block, request, state["materials"], apply=True)
    _require(changes, "无适用的固定模式修复")
    _checked_profile(drawing, block, request, state["materials"], apply=False)
    if errors := ads8588s_findings(block, drawing, context["parts"]):
        raise DesignError("；".join(errors))
    audit = {**proposal, "source": _TI, "attempt_used": record["drawing_attempt"], "changes": changes,
             "source_drawing_digest": drawing_digest(reply.drawing), "candidate_digest": drawing_digest(drawing),
             "verified_sheets": [], "notes": [
                 "量程由 RANGE 硬件绑低确定，无需也不能通过 SPI 写量程寄存器。",
                 "REFCAP 两只 10 µF X7R 名义并联；需独立核对直流偏压、容差下有效电容及稳定性。"]}
    summary = (f"{request.ref} 依 TI SBAS642A §6、§8.3.8、§8.4.1 修正第 {request.attempt} 轮模板："
               "量程 ±5 V、外部基准、串行 DOUTA 读出、REFCAP 局部闭环；其余连接和布局不变。")
    return reply.model_copy(update={"drawing": drawing, "summary": summary}), audit


def validate_retained_profile(record, block, drawing, materials):
    """The next unrelated redraw may not silently undo an explicitly selected hardware mode."""
    if history := record.get("strap_repairs"):
        request = StrapRepair.model_validate({k: history[-1][k] for k in StrapRepair.model_fields})
        _require(block.id == request.block and _fixed_span(block.scope) == "5", "既有固定量程约定已变更")
        _checked_profile(drawing, block, request, materials, apply=False)


def verify_recovery(state, block, reply, audit, snapshot, refs):
    """Run actual per-copy KiCad partition checks before touching any saved page."""
    try:
        verify_candidate_pages(state["kicad"], snapshot, refs, block, reply.drawing, audit)
        output = state["inputs"].output
        for name in refs:
            original = state["snapshot"].files.get(Path(name))
            target = output / name
            _require(not target.is_symlink() and (target.read_text(encoding="utf-8-sig") == original.source
                     if original else not target.exists()), f"{name} 已变更，拒绝覆盖")
        folder = output / "reports" / "blocks" / block.id
        with (folder / f"drawing-{audit['attempt_used']:02d}.json").open("x", encoding="utf-8") as stream:
            stream.write(reply.model_dump_json(indent=2))
    except (OSError, ParseError) as error:
        raise DesignError(f"固定模式修复预检失败：{error}") from error
