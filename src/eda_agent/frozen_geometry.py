"""A layout response cannot modify a frozen electrical contract."""
import json
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path

from pydantic import Field

from .schematic_blocks import BlockReply, block_call
from .schematic_drawing import CompactDrawing, DrawingRecord, Placement, symbol_pins
from .spec import DesignError


def _digest(data) -> str:
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def electrical_digest(drawing: CompactDrawing) -> str:
    """Include exact ref/unit/part/value, named partitions, flags, NCs and pin notes."""
    return _digest({
        "placements": sorted((p.ref, p.unit, p.part, p.value) for p in drawing.placements),
        "nets": sorted((net.name, net.shared, sorted(net.pins)) for net in drawing.nets),
        "no_connects": sorted(drawing.no_connects),
        "power_flags": sorted(drawing.power_flags),
        "pin_notes": drawing.verified_pin_notes,
    })


def electrical_ready(block, drawing, materials) -> bool:
    """Recognize a physical topology without using any coordinate or raster rule."""
    declared = {net.name for net in drawing.nets if net.shared}
    names = {net.name for net in drawing.nets}
    if declared != set(block.shared) or len(names) != len(drawing.nets):
        return False
    if set(drawing.power_flags) - names or len(set(drawing.power_flags)) != len(drawing.power_flags):
        return False
    ref_units = defaultdict(set)
    parts_by_ref = {}
    expected = []
    for item in drawing.placements:
        if item.part not in materials.parts or parts_by_ref.setdefault(item.ref, item.part) != item.part:
            return False
        if item.unit in ref_units[item.ref]:
            return False
        ref_units[item.ref].add(item.unit)
        expected.extend((item.ref, p["number"]) for p in symbol_pins(materials.parts[item.part])
                        if p["style"] <= 1 and p["unit"] in {0, item.unit})
    for ref, units in ref_units.items():
        required = {p["unit"] for p in symbol_pins(materials.parts[parts_by_ref[ref]])
                    if p["style"] <= 1 and p["unit"]} or {1}
        if required != units:
            return False
    connected = [pin for net in drawing.nets for pin in net.pins] + drawing.no_connects
    return len(expected) == len(set(expected)) and Counter(expected) == Counter(connected)


def _contract_digest(block, plan, parts: dict, drawing: CompactDrawing) -> str:
    return _digest({
        "plan": plan.model_dump(mode="json"),
        "block": block.id,
        "parts": {code: parts[code] for code in sorted({item.part for item in drawing.placements})},
    })


class GeometryEdit(DrawingRecord):
    ref: str = Field(pattern=r"^[A-Za-z]+[1-9][0-9]*$")
    unit: int = Field(ge=1)
    x: float = Field(ge=20, le=270, allow_inf_nan=False)
    y: float = Field(ge=20, le=175, allow_inf_nan=False)
    rotation: int = Field(strict=True)


class GeometryReply(DrawingRecord):
    moves: list[GeometryEdit] = Field(min_length=1, max_length=24)


def apply_geometry(drawing: CompactDrawing, edits: GeometryReply, locked: set[str] | None = None) -> CompactDrawing:
    expected = {(item.ref, item.unit): item for item in drawing.placements}
    changes: dict[tuple[str, int], Placement] = {}
    for edit in edits.moves:
        key = (edit.ref, edit.unit)
        if key not in expected or key in changes or edit.ref in (locked or ()):
            raise DesignError(f"冻结电路排版不允许移动未知、重复或已锁定位号 {edit.ref}.{edit.unit}")
        if edit.rotation not in {0, 90, 180, 270}:
            raise DesignError("冻结电路排版只允许直角旋转")
        data = expected[key].model_dump()
        data.update(x=edit.x, y=edit.y, rotation=edit.rotation)
        changes[key] = Placement.model_validate(data)
    placements = [changes.get((item.ref, item.unit), item) for item in drawing.placements]
    if placements == drawing.placements:
        raise DesignError("冻结电路排版未提出实际位置变更")
    moved = drawing.model_copy(deep=True)
    moved.placements = [item.model_copy(deep=True) for item in placements]
    if electrical_digest(moved) != electrical_digest(drawing):
        raise DesignError("排版改变了冻结电路，不保存图页")
    return moved


def seal(folder: Path, block, plan, parts: dict, drawing: CompactDrawing, attempt: int) -> dict:
    """Seal the electrically checked inputs before rendering or geometry recovery."""
    data = drawing.model_dump_json(indent=2).encode("utf-8")
    path = folder / f"frozen-design-{attempt:02d}.json"
    folder.mkdir(parents=True, exist_ok=True)
    # A retry can revisit the same checkpoint but cannot repurpose its evidence.
    if path.exists():
        if path.is_symlink() or path.read_bytes() != data:
            raise DesignError("冻结电路文件与历史回合不一致")
    else:
        with path.open("xb") as file:
            file.write(data)
    return {"attempt": attempt, "sha256": sha256(data).hexdigest(), "electrical": electrical_digest(drawing),
            "contract": _contract_digest(block, plan, parts, drawing)}


def read_frozen(folder: Path, block, plan, parts: dict, seal_record: dict) -> CompactDrawing:
    try:
        attempt = seal_record["attempt"]
        if type(attempt) is not int or attempt < 1:
            raise ValueError("invalid attempt")
        path = folder / f"frozen-design-{attempt:02d}.json"
        if path.is_symlink() or not path.is_file():
            raise ValueError("missing frozen design")
        data = path.read_bytes()
        if sha256(data).hexdigest() != seal_record["sha256"]:
            raise ValueError("draft digest changed")
        drawing = CompactDrawing.model_validate_json(data)
        if electrical_digest(drawing) != seal_record["electrical"]:
            raise ValueError("electrical digest changed")
        if _contract_digest(block, plan, parts, drawing) != seal_record["contract"]:
            raise ValueError("approved plan or part evidence changed")
        return drawing
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise DesignError("冻结电路证据与当前物料或接口不匹配，拒绝自动重绘：" + str(error)) from error


def propose_geometry(backend, context, folder: Path, output: Path, attempt: int, drawing: CompactDrawing,
                     locked: set[str]) -> BlockReply:
    commands = block_call(backend, {"block": context["block"]["id"],
                           "findings": context["findings"], "locked_refs": sorted(locked),
                           "parts": {code: context["parts"][code] for code in {p.part for p in drawing.placements}},
                           "frozen_drawing": drawing.model_dump(mode="json")},
                          GeometryReply, folder, output, f"geometry-{attempt:02d}",
                          "Resolve geometric clearances only. Return moves containing existing ref/unit and coordinates "
                          "on the 1.27 mm grid (20..270 x, 20..175 y) and right-angle rotation. Never touch locked refs. "
                          "All parts, pins, nets and notes are read-only. Move only what is needed.")
    adjusted = apply_geometry(drawing, commands, locked)
    result = BlockReply(drawing=adjusted, missing_materials=[], summary="冻结接线后仅调整图元位置和旋转")
    # Keep exact model geometry payload separate from the derived full drawing.
    with (folder / f"drawing-{attempt:02d}.json").open("x", encoding="utf-8") as file:
        file.write(result.model_dump_json(indent=2))
    return result
