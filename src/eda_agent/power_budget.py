"""Bounded paper budget for a schematic prototype. Never a hardware qualification."""

from collections import Counter
from math import fsum
from typing import Annotated, Literal
from urllib.parse import parse_qsl, urlsplit

from pydantic import AfterValidator, Field

from .schematic_ai import Text, check_document_url
from .schematic_blocks import accepted_drawing, shared_sheet_owners
from .schematic_drawing import DrawingRecord
from .spec import DesignError


def _source(url):
    # A group may cite multiple distinct parts. No single C-number is prescribed for the group.
    codes = [v for k, v in parse_qsl(urlsplit(url).query) if k.casefold() == "productcode"]
    return check_document_url(url, codes[0] if codes else None)


Positive = Annotated[float, Field(strict=True, gt=0, le=10000, allow_inf_nan=False)]
Reference = Annotated[Text, Field(max_length=2048), AfterValidator(_source)]


class Basis(DrawingRecord):
    basis: Text = Field(max_length=4000)
    sources: list[Reference] = Field(min_length=1, max_length=24)


class Load(Basis):
    blocks: list[Text] = Field(min_length=1, max_length=24)
    current_ma: Positive  # Total equivalent at +5V, including all copies and conversion losses.


class Branch(Basis):
    ref: Text = Field(pattern=r"^[A-Za-z]+[1-9][0-9]*$")
    output_rail: Text
    group: int = Field(strict=True, ge=1, le=64)
    input_budget_ma: Positive
    load_ma: Positive


class Linear(Branch):
    kind: Literal["linear_regulator"]
    iq_ma: Positive
    theta_ja_c_per_w: Positive


class Pump(Branch):
    kind: Literal["inverting_pump"]
    source_min_v: Positive
    source_max_v: Positive
    running_light_ma: Positive
    effective_r_ohm: Positive
    required_magnitude_v: Positive


class Prototype(DrawingRecord):
    vout_min_v: Positive
    ambient_max_c: float = Field(strict=True, ge=20, le=85, allow_inf_nan=False)
    clamp_reference: Basis
    branches: list[Annotated[Linear | Pump, Field(discriminator="kind")]] = Field(min_length=1, max_length=24)


class SchematicAssumptions(DrawingRecord):
    prototype: Prototype | None = None
    operating_case: Text = Field(max_length=4000)
    vin_min_v: Positive
    input_drop_v: Positive
    efficiency_floor: float = Field(strict=True, gt=0, lt=1, allow_inf_nan=False)
    source_available_a: Positive
    vout_max_v: Positive
    buck_output_budget_a: Positive
    load_budget: list[Load] = Field(min_length=1, max_length=64)
    support_basis: list[Basis] = Field(default_factory=list, max_length=24)


def calculate(item, plan):
    ref = item.converter_vin[0]
    profiled = any(p.ref == ref and p.part == "C5219334"
                   for owner in item.owners.values() for p in owner.drawing.placements)
    case = item.schematic_assumptions
    if profiled and (not case or not case.support_basis):
        raise DesignError("LMR38020 原理图须提供负载预算及输出网络依据，不得将器件 2 A 额定值当成整板可用电流")
    if not case:
        return None  # Older generic proposals still require the independent buck_and_support verdict.
    actual = {b.id for b in plan.blocks}
    required = {key for key, _ in shared_sheet_owners(plan.blocks)["+5V"]} - item.owners.keys()
    listed = {key for group in case.load_budget for key in group.blocks}
    if (not required <= listed <= actual
            or any(len(set(group.blocks)) != len(group.blocks) for group in case.load_budget)):
        raise DesignError("负载预算必须列出所有 +5V 下游功能块，组内不得重复或引用未知功能块")
    head = case.vin_min_v - case.input_drop_v
    if not (case.vin_min_v <= 24 <= item.limits.vin_max_v and 5 <= case.vout_max_v < head):
        raise DesignError("输入范围须包含 24V，且扣除路径压降后仍高于 5V 输出上限")
    load_ma = fsum(group.current_ma for group in case.load_budget)
    budget = case.buck_output_budget_a
    if load_ma >= budget * 1000 or (profiled and budget > 2):
        raise DesignError("折算到 +5V 的总负载没有设计余量或预算超过器件额定值")
    at_budget = case.vout_max_v * budget / (head * case.efficiency_floor)
    if at_budget >= case.source_available_a:
        raise DesignError("按输入低限、压降、输出高限和效率下限估算，外部源连续供电余量不足")
    return {
        "assumptions": case.model_dump(mode="json"),
        "units": "Each group is an aggregate +5V input current in mA for all named loads and copies, not per IC.",
        "derived": {"effective_input_min_v": head, "estimated_5v_ma": load_ma,
                    "remaining_5v_ma": budget * 1000 - load_ma, "source_at_budget_a": at_budget,
                    "source_at_estimate_a": case.vout_max_v * load_ma / 1000 / (head * case.efficiency_floor)},
        "scope": "原理图阶段的估算及外供要求，不是实测、元件保证或用户要求。总余量不能任意转移到某一路。",
        "requires_validation": ["实际电流及各支路余量、输入浪涌、启动冲击和温升",
                                "电容偏压、温度、纹波、容差与老化下的有效容量",
                                "实板稳态、负载阶跃、环路增益/相位、布局与保护配合"],
    }


def downstream_inventory(candidate, item, plan):
    """Supply the independent reviewer with actual quantities, not the submitter's counts."""
    result = {}
    for block in plan.blocks:
        if block.id in item.owners:
            continue
        row = candidate["block_records"][block.id]
        drawing = accepted_drawing(candidate["inputs"].output, block, row)
        if not drawing or len(row["sheets"]) != block.copies:
            raise DesignError(f"{block.id} 缺少可与候选网表核对的负载图纸")
        # Do not count op-amp units as separate packages.
        counts = Counter({p.ref: p.part for p in drawing.placements}.values())
        result[block.id] = {"copies": block.copies, "packages_in_all_copies": {
            code: [candidate["materials"].parts[code].mpn, n * block.copies] for code, n in sorted(counts.items())},
            "shared_supply_pins_per_copy": {n.name: [list(pin) for pin in n.pins] for n in drawing.nets
                if n.shared and n.name.startswith(("+", "-", "VCC", "VDD", "REF"))}}
    return result
