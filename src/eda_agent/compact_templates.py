"""Distinguish a pre-expanded reply from a genuine inter-sheet interface disagreement."""

from pathlib import Path

from . import assembly, feedback, pin_contracts
from .ads8588s import ads8588s_findings
from .materials import MaterialLibrary
from .schematic import blank_schematic
from .schematic_blocks import Block, BlockReply
from .schematic_drawing import CompactDrawing, StubConflict, normalize_pin_edges, render_drawing
from .spec import DesignError


def validate_placement_constraints(record: dict, drawing: CompactDrawing) -> None:
    """Do not reintroduce an obsolete part or an incomplete set of verified positions."""
    for ref, code in record.get("pin_repair_parts", {}).items():
        if not any(p.ref == ref and p.part == code for p in drawing.placements):
            raise DesignError(f"引脚修复须保留原器件 {ref} {code}，不得删除、换型或更换位号")
    for sub in record.get("material_substitutions", []):
        if not any(p.part == sub["lcsc_part"] for p in drawing.placements):
            raise DesignError(f"功能块缺少明确换型的物料 {sub['lcsc_part']} {sub['mpn']}")
    for confirmation in record.get("material_confirmations", []):
        part = confirmation["part"]
        placed = {p.ref for p in drawing.placements if p.part == part["lcsc_part"]}
        required = confirmation.get("minimum_placements", 1)
        if len(placed) < required:
            raise DesignError(f"功能块未使用已补证的全部物料 {part['lcsc_part']} {part['mpn']}："
                              f"每份模板至少需 {required} 个独立位号，实际 {len(placed)} 个")


def expanded_template_error(block: Block, contract: dict, drawing: CompactDrawing) -> str:
    """Classify only literal expansions proven by the accepted plan, never by matching a number."""
    if block.copies < 2:
        return ""
    expected = set(block.shared)
    drawn = {net.name for net in drawing.nets if net.shared}
    extra, missing = drawn - expected, expected - drawn
    if not extra:
        return ""
    expanded = contract["expanded_names_in_copy_order"]
    hits = {key: names for key, names in expanded.items() if extra.intersection(names)}
    # Missing fixed signals, undeclared nets and genuinely missing slots still need
    # the ordinary interface assessment. No implicit renaming or endpoint inference.
    if not missing <= hits.keys() or not extra <= {n for names in hits.values() for n in names}:
        return ""
    examples = list(hits.items())
    if len(examples) > 6:
        examples = examples[:4] + examples[-2:]
    mapping = "；".join(f"{key} → {', '.join(names[:3])}{'…' if len(names) > 3 else ''}" for key, names in examples)
    return (f"{block.id} 回执误用了副本展开名。只画 1 份 {block.channels_per_copy} 通道模板，"
            f"程序生成 {block.copies} 份并分配位号。shared=true 逐字填写 block.shared 原名。"
            f"示例（填左侧，右侧仅为展开结果）：{mapping}。"
            "不要同时放置其他副本的器件，不得合并多个输出、添加悬空标签或改动接口计划。")


def _compact_base(folder: Path, previous: int, block: Block, record: dict,
                  parts: dict, materials: MaterialLibrary) -> tuple[int, CompactDrawing] | None:
    """Find a usable draft, not an accepted drawing. Recheck against today's block and library."""
    for number in range(previous - 1, 0, -1):
        path = folder / f"drawing-{number:02d}.json"
        try:
            if not path.is_file() or path.is_symlink():
                continue
            reply = BlockReply.model_validate_json(path.read_text(encoding="utf-8-sig"))
            draft = reply.drawing
            if (draft is None or reply.interface_issue or reply.missing_materials
                    or {n.name for n in draft.nets if n.shared} != set(block.shared)
                    or any(p.part not in parts for p in draft.placements)):
                continue
            draft = normalize_pin_edges(draft, parts, block.shared)
            assembly.validate_drawing(record, draft)
            validate_placement_constraints(record, draft)
            shared = {n.name: n.pins for n in draft.nets if n.shared}
            if any((ref, pin) not in shared.get(net, ()) for net, ref, pin in record.get("redraw_ports", [])):
                continue
            if any(not net.shared and len(net.pins) < 2 and net.name not in draft.power_flags for net in draft.nets):
                continue
            # Use the real renderer in memory to validate all symbol units, physical
            # endpoints and NC assignments. A placement conflict can be repaired later.
            sheet = blank_schematic(block.id)
            try:
                render_drawing(sheet, block.id, draft, materials, instance=f"/{sheet.root_id}")
            except StubConflict:
                pass
        except (OSError, ValueError, DesignError):
            continue
        return number, draft
    return None


def recover_template_context(context: dict, folder: Path, block: Block, record: dict,
                             previous: BlockReply, materials: MaterialLibrary) -> None:
    """Never ask the drawing agent to copy an expanded circuit or repair its downstream artifacts."""
    if previous.drawing is None or previous.interface_issue or previous.missing_materials:
        return
    problem = expanded_template_error(block, context["port_contract"], previous.drawing)
    if not problem:
        return
    attempt = record["drawing_response"]
    source = _compact_base(folder, attempt, block, record, context["parts"], materials)
    repair = {"expanded_attempt": attempt, "base_attempt": None}
    context["template_repair"] = repair
    record["template_repair"] = repair
    findings = [problem]
    if source:
        number, draft = source
        repair["base_attempt"] = number
        context["previous_drawing"] = draft.model_dump(mode="json")
        # The last expanded reply can manufacture cross-copy short diagnostics.
        # Recompute electrical findings against the actual compact reference.
        checks = ads8588s_findings(block, draft, context["parts"])
        try:
            pin_contracts.validate_drawing(draft, materials)
            feedback.validate_drawing(record, draft, materials)
        except DesignError as error:
            checks.append(str(error))
        findings.extend(checks)
    context["findings"] = findings
