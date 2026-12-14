"""Bounded clearance correction for fresh, electrically checked block replies only."""

from collections import Counter
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree.ElementTree import ParseError

from pydantic import ValidationError

from . import sexp
from .board import load_netlist_xml
from .kicad import KiCad
from .materials import MaterialLibrary, properties
from .net_partition import partition_findings
from .schematic_blocks import Block, BlockPlan, BlockReply, commit_block, drawing_report, instantiated_drawing
from .schematic_drawing import CompactDrawing, StubConflict, pin_anchor, placement_center, symbol_pins
from .schematic_project import SchematicSnapshot
from .spec import DesignError


_GRID = 1.27
_RADIUS = 20  # One inch from the original snapped centre, not a page-wide re-layout.
_MAX_MOVES = 8
_EXPANDED_RADIUS = 48  # 60.96 mm, bounded to the same drawing and its margins.


@lru_cache(maxsize=4)
def _offsets(radius: int, inner: int = 0):
    # Stable nearest-first order independent of placement order or Python hash seed.
    offsets = [(i, j) for i in range(-radius, radius + 1) for j in range(-radius, radius + 1)
               if inner**2 < i*i + j*j <= radius**2]
    return tuple(sorted(offsets, key=lambda v: (v[0]**2 + v[1]**2, abs(v[1]), v)))


def _envelope(center, anchors, length):
    """Keep the pin span, centre, reference/value rows and stubs of each unit clear."""
    x, y = center
    xs, ys = [x - 2.54, x + 2.54], [y - 6.35, y + 6.35]
    for (px, py), (dx, dy) in anchors:
        xs.extend((px, px + dx * length))
        ys.extend((py, py + dy * length))
    return min(xs), min(ys), max(xs), max(ys)


def move_passive(drawing: CompactDrawing, materials: MaterialLibrary, conflict: StubConflict,
                 locked: set[str], *, allow_expanded: bool = False) -> tuple[CompactDrawing, dict]:
    """Move one implicated, verified small two-terminal passive; never change a pin or orientation."""
    implicated = {ref for ref, _ in conflict.pins}
    counts = Counter(p.ref for p in drawing.placements)
    candidates, geometry = [], []
    for index, placed in enumerate(drawing.placements):
        part = materials.parts[placed.part]
        pins = [p for p in symbol_pins(part) if p["style"] <= 1 and p["unit"] in {0, placed.unit}]
        center = placement_center(placed)
        anchors = [pin_anchor(center, placed.rotation, pin) for pin in pins]
        geometry.append((center, anchors))
        if len(implicated) != 2 or placed.ref not in implicated or placed.ref in locked:
            continue
        prefix = properties(part.symbol).get("Reference", "").strip()
        if (prefix not in {"C", "R", "L"} or not placed.ref.startswith(prefix) or not placed.ref[1:].isdigit()
                or counts[placed.ref] != 1 or placed.unit != 1 or len(pins) != 2
                or {p["number"] for p in pins} != {"1", "2"} or any(p["type"] != "passive" for p in pins)):
            continue
        size = max(max(abs(p["x"]), abs(p["y"])) for p in pins)
        if size <= 7.62:
            candidates.append((size, placed.ref, index))
    if not candidates:
        raise DesignError(f"{conflict} 没有允许移动的已确认小型双脚无源器件。")
    # Exhaust the local radius before moving farther. Each candidate must
    # pass the unchanged renderer and the native KiCad endpoint comparison.
    regions = [(5.08, _RADIUS, 0), (_GRID, _RADIUS, 0)]
    if allow_expanded:
        regions += [(5.08, _EXPANDED_RADIUS, _RADIUS), (_GRID, _EXPANDED_RADIUS, _RADIUS)]
    for length, radius, inner in regions:
        offsets = _offsets(radius, inner)
        bounds = [_envelope(center, anchors, length) for center, anchors in geometry]
        for _, ref, index in sorted(candidates):
            item = drawing.placements[index]
            (x, y), _ = geometry[index]
            left, top, right, bottom = bounds[index]
            others = bounds[:index] + bounds[index + 1:]
            for i, j in offsets:
                dx, dy = _GRID*i, _GRID*j
                nx, ny = sexp.mm(x + dx), sexp.mm(y + dy)
                if not (20 <= nx <= 270 and 20 <= ny <= 175):
                    continue
                if inner and not (20 <= left+dx and right+dx <= 270 and 20 <= top+dy and bottom+dy <= 175):
                    continue
                if any(not (right+dx+_GRID <= x1 or x2+_GRID <= left+dx
                            or bottom+dy+_GRID <= y1 or y2+_GRID <= top+dy) for x1, y1, x2, y2 in others):
                    continue
                placements = list(drawing.placements)
                placements[index] = item.model_copy(update={"x": nx, "y": ny})
                return drawing.model_copy(update={"placements": placements}), {
                    "ref": ref, "part": item.part, "unit": item.unit, "rotation": item.rotation,
                    "from_mm": [item.x, item.y], "to_mm": [nx, ny],
                    "search": "expanded" if inner else "local"}
    limit = _EXPANDED_RADIUS if allow_expanded else _RADIUS
    raise DesignError(f"{conflict} 在原位周围 {limit * _GRID:g} mm 内无安全空位，未更改图页。")


def verify_candidate_pages(tool: KiCad, snapshot: SchematicSnapshot, references: dict, block: Block,
                 drawing: CompactDrawing, report: dict, moves: dict | None = None):
    """Verify each exact candidate page, isolated from stale or incomplete neighboring blocks."""
    with TemporaryDirectory(prefix=".placement-", dir=tool.output) as root:
        trial = KiCad(tool.executable, Path(root), tool.library_root)
        for copy, (file, refs) in enumerate(references.items()):
            page = trial.output / Path(file).name
            page.write_text(snapshot.files[Path(file)].source, encoding="utf-8")
            physical = instantiated_drawing(drawing, block, copy, refs, (moves or {}).get(file))
            xml = load_netlist_xml(trial.export_netlist(page, name=f"check-{copy + 1}"))
            issues = partition_findings({file: physical}, xml)
            if issues:
                raise DesignError(f"{file} 候选图页真实网表未通过：" + "；".join(msg for _, msg, _ in issues[:5]))
            report["verified_sheets"].append(file)


def replay_clearance_reply(record: dict, folder: Path, attempt: int) -> BlockReply | None:
    """Reuse the raw reply from a failed geometry-only checkpoint one time."""
    preflight = record.get("placement_preflight") or {}
    prior = record.get("drawing_revision_start")
    if (not prior or attempt != prior + 1 or preflight.get("attempt") != prior
            or record.get("drawing_response") != prior or preflight.get("status") != "failed"
            or not preflight.get("conflicts") or preflight.get("verified_sheets")
            or "无安全空位" not in preflight.get("reason", "")):
        return None
    try:
        content = (folder / f"drawing-{prior:02d}.json").read_bytes()
        reply = BlockReply.model_validate_json(content)
        if reply.drawing is None or reply.interface_issue or reply.missing_materials:
            return None
        # Preserve the source byte-for-byte. The workflow follows its usual
        # electrical/material gates and records any normalized proposal separately.
        with (folder / f"drawing-{attempt:02d}.json").open("xb") as target:
            target.write(content)
    except (OSError, ValidationError):
        return None
    return reply



def recover_clearance(state: dict, plan: BlockPlan, block: Block, reply: BlockReply, record: dict,
                      first: StubConflict) -> tuple[BlockReply, SchematicSnapshot, dict]:
    """Only a fresh draw can opt into correction. Pure rendering and replay always fail closed."""
    inputs = state["inputs"]
    tool = state.get("kicad")
    attempt = record["drawing_response"]
    report = record["placement_preflight"] = {"attempt": attempt, "status": "failed", "moves": [],
                                               "conflicts": [], "verified_sheets": []}
    locked = set(inputs.placement_overrides)
    locked.update(local for refs in record.get("references", {}).values()
                  for local, actual in refs.items() if actual in inputs.placement_overrides)
    conflict = first

    def check(snapshot, refs):
        verify_candidate_pages(tool, snapshot, refs, block, reply.drawing, report, record.get("instance_strap_moves"))
        path = drawing_report(inputs.output, block, {**record, "normalized_placements": attempt})
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(reply.model_dump_json(indent=2), encoding="utf-8")

    try:
        while True:
            report["conflicts"].append({"pins": [list(p) for p in conflict.pins], "reason": str(conflict)})
            if inputs.layout_only or inputs.schematic is not None or tool is None:
                raise DesignError(f"{conflict} 只允许对有 KiCad 实测条件的新绘图回执自动避让。")
            if len(report["moves"]) >= _MAX_MOVES:
                raise DesignError(f"{conflict} 已达到 {_MAX_MOVES} 个器件的局部避让上限。")
            adjusted, move = move_passive(reply.drawing, state["materials"], conflict, locked, allow_expanded=True)
            reply = reply.model_copy(update={"drawing": adjusted})
            locked.add(move["ref"])
            report["moves"].append(move)
            try:
                snapshot, refs = commit_block(state["schematic_project"], state["snapshot"], plan, block,
                                              adjusted, state["materials"], previous_refs=record.get("references"),
                                              before_write=check, instance_strap_moves=record.get("instance_strap_moves"))
            except StubConflict as following:
                conflict = following
                continue
            record["normalized_placements"] = attempt
            report["status"] = "passed"
            return reply, snapshot, refs
    except (OSError, ParseError) as error:
        report["reason"] = f"避让检查读写失败：{error}"
        raise DesignError(report["reason"]) from error
    except DesignError as error:
        report["reason"] = str(error)
        raise
