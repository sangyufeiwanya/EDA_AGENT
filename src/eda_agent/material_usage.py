"""Authenticated, page-local evidence for an already installed connector.

A usage is not a new orderable part, a manufacturer pinout or permission to
guess connections. A separate, explicit list can apply already reviewed,
same-pad substitutions while replaying the otherwise unchanged drawing.
"""

import json
import re
from collections import Counter
from hashlib import sha256
from pathlib import Path
from typing import Annotated
from xml.etree.ElementTree import ParseError

from pydantic import Field, ValidationError

from . import sexp, sourcing
from .materials import LCSC_PATTERN, pin_signature, properties
from .schematic_ai import PartEvidence, Text
from .schematic_blocks import Block, BlockReply, accepted_drawing, concrete_net, drawing_digest
from .schematic_clearance import verify_candidate_pages
from .schematic_drawing import DrawingRecord
from .spec import DesignError


Code = Annotated[str, Field(pattern=LCSC_PATTERN, max_length=32)]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Ref = Annotated[str, Field(pattern=r"^[A-Za-z]+[1-9][0-9]*$", max_length=32)]


class Candidate(DrawingRecord):
    ref: Ref
    from_lcsc: Code
    to_lcsc: Code
    mpn: Text


class DeferredDesign(Candidate):
    owners: list[Text] = Field(min_length=1, max_length=24)
    reason: Text = Field(max_length=2000)


class MaterialUsage(DrawingRecord):
    block: str = Field(pattern=r"^[a-z][a-z0-9_]{0,24}$")
    ref: str = Field(pattern=r"^(?:J|P|CN)[1-9][0-9]*$", max_length=32)
    lcsc_part: Code
    mpn: Text
    pending_sha256: Digest
    drawing_digest: Digest
    pins: dict[Text, Text] = Field(min_length=1, max_length=128)
    redraw: list[Candidate] = Field(default_factory=list, max_length=8)
    defer_design: list[DeferredDesign] = Field(default_factory=list, max_length=8)


def pending_digest(gap: dict) -> str:
    data = json.dumps(gap, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(data.encode("utf-8")).hexdigest()


def _require(condition, message):
    if not condition:
        raise DesignError(message)


def _evidence(state, record, code):
    data = state["schematic_design"]["materials"].get(code)
    _require(code in record.get("codes", []) and data, f"本块没有已核验的 {code}")
    part = PartEvidence.model_validate(data)
    _require(part.lcsc_part == code, f"{code} 物料证据错配")
    return part


def _pair(message, ref, code):
    return re.search(rf"(?<![A-Za-z0-9_]){ref}\s*/\s*{code}(?![A-Za-z0-9_])", message)


def _scope(state, record, item, task):
    _require(state.get("block_queue", [])[:1] == [item.block] and record.get("sheets")
             and record.get("drawing_digest") == item.drawing_digest and not record.get("awaiting_drawing_materials"),
             "接线补证必须对应当前功能块已保存的原图和摘要")
    matches = [(i, g) for i, g in enumerate(record.get("pending_materials", []), 1)
               if pending_digest(g) == item.pending_sha256]
    _require(len(matches) == 1, "接线补证缺件摘要不符或不唯一")
    index, gap = matches[0]
    # A narrowly identified legacy *withdrawal*, not a general 'resolved' substring.
    # Unknown prose and structured missing orders continue down the normal sourcing path.
    text = gap.get("requirement", "")
    _require(set(gap) == {"mpn", "requirement", "kind", "candidate_refs", "already_accepted"}
             and gap["mpn"] == "" and gap["kind"] == "other" and gap["candidate_refs"] == []
             and item.lcsc_part in gap["already_accepted"]
             and re.match(rf"Finding [0-9]+ \({item.ref} evidence contradiction\) resolved without a part change: ", text)
             and sourcing.mentions(text, item.lcsc_part) and sourcing.mentions(text, item.mpn)
             and "manufacturer_evidence pin_mapping" in text
             and f"Corrected mapping on {item.block}: {item.ref} " in text,
             "缺件不是本页该位号原型号的接线说明撤回，不可代替缺料或换型")
    requests = [msg for msg in record.get("requested", [])
                if "pin_mapping" in msg and _pair(msg, item.ref, item.lcsc_part)]
    _require(len(requests) == 1, "原审查未唯一指出该位号和料号的接线证据矛盾")
    request = requests[0]
    part = _evidence(state, record, item.lcsc_part)
    _require(part.mpn == item.mpn, "接线补证型号不符")
    _require(not (item.redraw and item.defer_design), "未决电气设计与已批准的原位替换不得同时提交")
    refs = {item.ref}
    for change in item.redraw or item.defer_design:
        old = _evidence(state, record, change.from_lcsc)
        new = _evidence(state, record, change.to_lcsc)
        _require(change.ref not in refs and old.lcsc_part != new.lcsc_part
                 and _pair(request, change.ref, old.lcsc_part)
                 and new.refs == [change.ref] and new.mpn == change.mpn,
                 f"{change.ref} 未与原审查及已核验的唯一候选料号、型号对应")
        if item.redraw:
            _require(not any(sourcing.mentions(task, name) for name in (old.lcsc_part, old.mpn)), "原选型已锁定")
        else:
            _require(item.block in change.owners and len(set(change.owners)) == len(change.owners)
                     and all(state["block_records"].get(key, {}).get("drawing_digest") for key in change.owners),
                     "未决设计须指定当前块与有已验收图页的相关责任块，不得重复")
        refs.add(change.ref)
    return index, gap, request


def bind_usage(saved: dict, proposal: dict, task: str = ""):
    """Bind to the failed child checkpoint; no parent evidence or design edits."""
    queue = saved.get("block_queue", [])
    record = saved.get("block_records", {}).get(queue[0]) if queue else None
    _require(saved.get("status") == "failed" and saved.get("failed_stage") == "resolve_block_materials"
             and record and not any(record.get(key) for key in ("pending_usage", "pending_usage_redraw",
                 "pending_accessory", "pending_confirmation", "pending_strap_repair", "pending_design_findings")),
             "非当前物料失败检查点或已有修复")
    try:
        item = MaterialUsage.model_validate(proposal)
        _scope(saved, record, item, task)
    except ValidationError as error:
        raise DesignError("接线补证参数无效：" + error.errors(include_input=False)[0]["msg"]) from error
    record["pending_usage"] = item.model_dump()


def _connections(drawing, ref, code):
    _require([p.part for p in drawing.placements if p.ref == ref] == [code], f"{ref} 在原图不是唯一的 {code}")
    pairs = [(pin, net.name) for net in drawing.nets for key, pin in net.pins if key == ref]
    _require(pairs and len(dict(pairs)) == len(pairs) and not any(key == ref for key, _ in drawing.no_connects)
             and all(net.shared or any(key != ref for key, _ in net.pins)
                     for net in drawing.nets if any(key == ref for key, _ in net.pins)),
             f"{ref} 实体引脚未完整接入唯一有效网络")
    return dict(pairs)


def _physical(materials, code, mpn, pins):
    part = materials.parts.get(code)
    _require(part and (part.code, part.mpn) == (code, mpn), f"{code} 导入型号不符")
    materials.verify_part(part, part.symbol_id, part.footprint_id, part.symbol, properties(part.symbol))
    signature = list(pin_signature(part.symbol).elements())
    pads = sexp.children(materials.library.read_footprint(part.footprint_path), "pad")
    _require(Counter(str(p[-1]) for p in signature) == Counter(pins.keys())
             == Counter(str(pad[1]) for pad in pads), f"{code} 实体引脚或焊盘与接线不一致")
    return part, signature, {str(pad[1]): (str(pad[2]), tuple(sexp.child(pad, "at")[1:]),
                                          tuple(sexp.child(pad, "size")[1:])) for pad in pads}


def _audit(state, block, record, drawing, codes, snapshot, report):
    materials = state["materials"]
    files = record["sheets"]
    references = {name: record["references"][name] for name in files}
    _require(len(references) == block.copies and references == record["references"], "图页与模板副本数量不符")
    for name, refs in references.items():
        pages = [page for page in snapshot.pages if page.file.as_posix() == name]
        _require(len(pages) == 1, f"{name} 缺少唯一实例")
        rows = materials.audit(snapshot.files[Path(name)], pages[0], state["schematic_project"].name)
        for ref, code in codes.items():
            part = materials.parts[code]
            found = [row for row in rows if row["ref"] == refs.get(ref)]
            _require(len(found) == 1 and found[0]["verdict"] == "pass" and found[0]["lcsc_part"] == code
                     and found[0]["symbol"] == part.symbol_id and found[0]["footprint"] == part.footprint_id,
                     f"{name} 的 {ref} 实物符号、封装或料号与原图不符")
    verify_candidate_pages(state["kicad"], snapshot, references, block, drawing, report)


def _original(state, block, record, item=None):
    output = state["inputs"].output
    drawing = accepted_drawing(output, block, record)
    _require(drawing and (item is None or (block.id == item.block and drawing_digest(drawing) == item.drawing_digest)),
             "原图回执或摘要已变更，拒绝补证")
    for name in record["sheets"]:
        source = state["snapshot"].files[Path(name)].source
        path = output / name
        _require(sha256(source.encode()).hexdigest() == record["sheet_digests"].get(name)
                 and not path.is_symlink() and path.read_text(encoding="utf-8-sig") == source,
                 f"{name} 图页已更改，拒绝补证")
    return drawing


def owner_evidence(state, owners):
    """Bind a later design decision to the original pages, not a presumed replacement."""
    plan = {b["id"]: b for b in state["block_plan"]["blocks"]}
    result = {}
    for key in owners:
        record = state["block_records"][key]
        block = Block.model_validate(plan[key])
        drawing = _original(state, block, record)
        ports = {}
        _require(len(record["sheets"]) == block.copies, f"{key} 缺少原始图页")
        for i, name in enumerate(record["sheets"]):
            refs = record["references"][name]
            ports[name] = {concrete_net(net.name, block, i): [[refs[ref], pin] for ref, pin in net.pins]
                           for net in drawing.nets if net.shared}
        result[key] = {"drawing_digest": record["drawing_digest"], "sheet_digests": record["sheet_digests"],
                       "references": record["references"], "shared_endpoints": ports}
    return result


def _check(state, block, record, item, request):
    drawing = _original(state, block, record, item)
    materials = state["materials"]
    _require(_connections(drawing, item.ref, item.lcsc_part) == item.pins, "补证与原图实体引脚网络不一致")
    part, pins, pads = _physical(materials, item.lcsc_part, item.mpn, item.pins)
    _require(all(str(pin[1]) == "passive" for pin in pins), "仅可为无源连接器补充项目接线用途")
    report = {**item.model_dump(), "verified_sheets": [], "manufacturer": {
        "pin_mapping": "导入符号脚号/名称：" + "，".join(sorted(f"{p[-1]}/{p[-2]}" for p in pins)),
        "package_and_pads": f"{part.footprint_id}，物理焊盘：" + "、".join(sorted(pads))}}
    old = {item.ref: item.lcsc_part}
    changed = {}
    used = {p.part for p in drawing.placements}
    for p in drawing.placements:
        if p.ref != item.ref and _pair(request, p.ref, p.part):
            for code in set(record["codes"]) - used:
                if state["schematic_design"]["materials"][code]["refs"] == [p.ref]:
                    _require(any((c.ref, c.from_lcsc, c.to_lcsc) == (p.ref, p.part, code)
                                 for c in item.redraw or item.defer_design),
                             f"同条审查另有 {p.ref} 候选物料 {code}，须保留设计问题或明确授权替换")
    pending = []
    for change in item.redraw or item.defer_design:
        ref, source, target = change.ref, change.from_lcsc, change.to_lcsc
        nets = _connections(drawing, ref, source)
        original = _evidence(state, record, source)
        _, _, before = _physical(materials, source, original.mpn, nets)
        if item.redraw:
            _, _, after = _physical(materials, target, change.mpn, nets)
            _require(before == after and len(before) == 2, f"{ref} 非原位同焊盘双端器件")
        else:
            part = materials.parts.get(target)
            _require(part and (part.code, part.mpn) == (target, change.mpn), f"{target} 候选导入型号不符")
            pending.append({"status": "pending", "owners": change.owners, "block": block.id, "ref": ref,
                            "owner_evidence": owner_evidence(state, change.owners),
                            "installed": {"lcsc_part": source, "mpn": original.mpn, "pins": nets},
                            "candidate": {"lcsc_part": target, "mpn": change.mpn, "approved": False},
                            "reason": change.reason, "requested": request, "pending_sha256": item.pending_sha256})
        old[ref], changed[ref] = source, nets
    report["retained_pins"] = changed
    _audit(state, block, record, drawing, old, state["snapshot"], report)
    return report, pending


def complete(state, block, record, claim, attempt):
    try:
        item = MaterialUsage.model_validate(claim)
        index, gap, request = _scope(state, record, item, state["inputs"].task or "")
        report, pending = _check(state, block, record, item, request)
    except (OSError, ParseError, KeyError, ValueError, IndexError, TypeError) as error:
        raise DesignError(f"原图接线证据不完整：{error}") from error
    report.update(attempt=attempt, requirement=gap["requirement"], requested=request,
                  sheet_digests=record["sheet_digests"])
    record["material_usages"] = [*record.get("material_usages", []), report]
    record["pending_materials"] = [g for g in record["pending_materials"] if g is not gap]
    record["requested"] = [msg for msg in record["requested"] if msg != request]
    sourcing.clear_findings(record, {"findings": record["materials_findings"]},
        {gap["requirement"], f"缺件 {index} 未收到对应的新增或修正物料证据：{gap['requirement']}"})
    if item.redraw:
        record["pending_usage_redraw"] = claim
        record["drawing_findings"] = [*record.get("drawing_findings", []), request]
    if pending:
        record["pending_design_findings"] = pending
        record["status"] = "design_pending"


def design_hold(record):
    reasons = []
    for item in record["pending_design_findings"]:
        pins = "、".join(f"{item['ref']}.{p}={name}" for p, name in item["installed"]["pins"].items())
        reasons.append(f"{' / '.join(item['owners'])}：{item['installed']['lcsc_part']} 保留（{pins}）；"
                       f"候选 {item['candidate']['lcsc_part']} 未批准，未换型。{item['reason']}")
    return "连接器接线已核验，电气设计仍待复核。" + "；".join(reasons)


def redraw(state, block, record, claim):
    """Apply only the separately authorized replacements, never generate an inferred circuit."""
    try:
        item = MaterialUsage.model_validate(claim)
        drawing = _original(state, block, record, item).model_copy(deep=True)
        for change in item.redraw:
            _connections(drawing, change.ref, change.from_lcsc)
            p = next(p for p in drawing.placements if p.ref == change.ref)
            p.part, p.value = change.to_lcsc, change.mpn
        return BlockReply(drawing=drawing, missing_materials=[], summary="原图接线及位号保留，仅按授权换型：" +
                          "，".join(f"{c.ref} {c.from_lcsc}→{c.to_lcsc}" for c in item.redraw))
    except (OSError, KeyError, ValueError) as error:
        raise DesignError(f"原图换型核对失败：{error}") from error


def verify_redraw(state, block, record, claim, reply, snapshot, refs):
    try:
        _require(refs == record["references"], "原位换型不得改变位号")
        _require(reply.drawing == redraw(state, block, record, claim).drawing, "原位换型不得改动其他连接或布局")
        audit = {**record["material_usages"][-1], "redraw_verified": {"verified_sheets": [],
                 "drawing_digest": drawing_digest(reply.drawing), "attempt": record["drawing_attempt"]}}
        codes = {claim["ref"]: claim["lcsc_part"], **{c["ref"]: c["to_lcsc"] for c in claim["redraw"]}}
        _audit(state, block, record, reply.drawing, codes, snapshot, audit["redraw_verified"])
        folder = state["inputs"].output / "reports" / "blocks" / block.id
        with (folder / f"drawing-{record['drawing_attempt']:02d}.json").open("x", encoding="utf-8") as stream:
            stream.write(reply.model_dump_json(indent=2))
        record["material_usages"] = [*record["material_usages"][:-1], audit]
    except (OSError, ParseError, KeyError, ValueError) as error:
        raise DesignError(f"原位换型预检失败：{error}") from error


def validate_retained(record, drawing):
    for item in record.get("material_usages", []):
        ref = item["ref"]
        _require(_connections(drawing, ref, item["lcsc_part"]) == item["pins"], f"{ref} 已复核的接线不能隐式变更")
        for change in item["redraw"]:
            ref = change["ref"]
            _require(_connections(drawing, ref, change["to_lcsc"]) == item["retained_pins"][ref],
                     f"{ref} 已复核的换型及接线不能隐式变更")


def by_sheet(records, plan):
    result = {}
    for block in plan.blocks:
        record = records.get(block.id, {})
        if not record.get("material_usages"):
            continue
        for i, name in enumerate(record["sheets"]):
            result[name] = [{**a, "ref": record["references"][name][a["ref"]],
                             "pins": {k: concrete_net(v, block, i) for k, v in a["pins"].items()}}
                            for a in record["material_usages"]]
    return result


def project_context(context, key, usages):
    """A shallow copy per part preserves global evidence and the other pages using that code."""
    if not usages:
        return
    evidence = dict(context[key])
    for a in usages:
        code, ref = a["lcsc_part"], a["ref"]
        _require(code in evidence and evidence[code]["mpn"] == a["mpn"], f"{ref} 接线证据与当前器件不符")
        refs = evidence[code]["refs"] if key == "manufacturer_evidence" else [u["ref"] for u in usages
                                                                         if u["lcsc_part"] == code]
        _require(ref in refs, f"当前页缺少接线证据位号 {ref}")
        evidence[code] = {**evidence[code], **a["manufacturer"], "refs": refs}
        context.setdefault("project_usage", {})[ref] = {"lcsc_part": code, "pins": a["pins"]}
    context[key] = evidence
