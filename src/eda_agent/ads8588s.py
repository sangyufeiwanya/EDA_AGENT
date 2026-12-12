"""Check explicit ADS8588S contracts without synthesizing any connections."""

import re
from collections import defaultdict

from .materials import VERIFIED_PINOUTS, MaterialLibrary
from .schematic_blocks import CHANNEL_SLOT, Block, BlockPlan, concrete_net, shared_sheet_owners
from .schematic_drawing import CompactDrawing, Placement


ADC_CODE = "C1543171"
DIN = "ADC{copy}_DIN"


def repair_serial_plan(plan: BlockPlan, adc: Block, codes: list[str], saved: set[str]) -> BlockPlan | None:
    """Correct only the known, exclusive two-ended contract; ambiguous/saved endpoints need agent review."""
    serial_nets = {DIN, "ADC{copy}_DOUTA", "ADC{copy}_CS", "SCLK{copy}"}
    if (ADC_CODE not in codes or adc.id in saved or adc.copies != 2 or not serial_nets <= set(adc.shared)
            or "ADS8588S" not in f"{adc.title} {adc.scope}".upper()):
        return None
    removed = [concrete_net(DIN, adc, i) for i in range(adc.copies)]
    controllers = [b for b in plan.blocks if b.id != adc.id and b.copies == 1 and b.id not in saved
                   and set(removed) <= set(b.shared) and "STM32F103C8T6" in f"{b.title} {b.scope}".upper()]
    if len(controllers) != 1:
        return None
    controller = controllers[0]
    owners = shared_sheet_owners(plan.blocks)
    if any(owners[name] != {(adc.id, i), (controller.id, 1)} for i, name in enumerate(removed, 1)):
        return None

    # This pinout proves absence of an ADC data input, NOT a choice of SPI buses, MCU GPIOs,
    # gain controls, reset circuit, data-output lane count, bypass parts or measurement range.
    exclude = {adc.id: {DIN}, controller.id: set(removed)}
    correction = (f"ADS8588S native serial is read-only: {', '.join(removed)} have no ADC DIN/MOSI "
                  f"endpoint and must not be connected ({VERIFIED_PINOUTS[ADC_CODE].reference}).")
    blocks = [b.model_copy(update={"shared": [name for name in b.shared if name not in exclude[b.id]],
                                    "scope": f"{b.scope} Correction: {correction}"}) if b.id in exclude else b
              for b in plan.blocks]
    return BlockPlan(blocks=blocks, interface=f"{plan.interface} Correction: {correction}", decisions=plan.decisions)


# TI SBAS642A §§1, 6, 8.4 and 11.1. TI lists the PM tray and reel as the same
# physical device. Match the *imported* orderable MPN, not a draft value or scope.
# https://www.ti.com/product/ADS8588S/part-details/ADS8588SIPMR
_ADC_MPNS = {ADC_CODE: VERIFIED_PINOUTS[ADC_CODE].mpn, "C575544": "ADS8588SIPMR"}
_AIN_P = {str(pin) for pin in range(49, 64, 2)}
_AGND = ("2", "26", "35", "40", "41", "47")
_OUTPUTS = {"14": "BUSY", "36": "REGCAP1", "39": "REGCAP2"}


def _fixed_span(scope: str) -> str | None:
    """Only a single explicit fixed input-range clause; never infer from a supply name."""
    spans = set()
    for clause in re.split(r"[，,。;；\n]", scope):
        match = re.fullmatch(r"(?:(?:输入)?量程\s*(?:设置?为?|固定为|为)?|(?:input\s+)?range(?:\s+(?:set|fixed)\s+to)?)"
                             r"\s*[:：=]?\s*±\s*(5|10)\s*V", clause.strip(), re.I)
        if match:
            spans.add(match[1])
    return next(iter(spans)) if len(spans) == 1 else None


def _regcap_candidate(item: Placement, parts: dict) -> bool:
    # Do not confuse the order code prefix with the reference designator. Check a
    # stated capacitance for contradictions; general part ratings remain a review gate.
    if not re.fullmatch(r"C\d+", item.ref, re.I):
        return False
    if item.part == "C559769" and parts.get(item.part, {}).get("mpn", "").upper() != "CC0603KRX7R9BB105":
        return False
    value = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([pnumµμ])F\b", item.value, re.I)
    if value:
        return float(value[1]) == {"p": 1e6, "n": 1e3, "u": 1, "μ": 1, "m": .001}[value[2].casefold()]
    return True


def _sheet_findings(block: Block, drawing: CompactDrawing, parts: dict, outputs: dict,
                    file: str = "", copy: int | None = None) -> list[str]:
    findings = []
    refs = set()
    for placed in drawing.placements:
        if expected := _ADC_MPNS.get(placed.part):
            mpn = parts.get(placed.part, {}).get("mpn", "")
            if mpn.upper() != expected:
                findings.append(f"{placed.ref} 的 {placed.part} 应为 {expected}，工程库型号为 {mpn or '未知'}；"
                                "请先核对物料，不能套用 ADS8588S 引脚。")
            else:
                refs.add(placed.ref)
    if not refs:
        return findings

    nets = {endpoint: net for net in drawing.nets for endpoint in net.pins}
    slots = {(name if copy is None else concrete_net(name, block, copy)): slot[0] for name in block.shared
             if len(slot := CHANNEL_SLOT.findall(name)) == 1}
    inputs = defaultdict(list)
    for (ref, pin), net in nets.items():
        if ref in refs and pin in _AIN_P and net.shared and net.name in slots:
            inputs[net.name].append(f"{ref}.{pin}")
    # Full, directly connected banks only. No assumed channel order, series-component
    # traversal, or guessed allocation for mixed, sparse or partial-channel designs.
    channels = block.channels_per_copy
    if block.copies > 1 and len(inputs) == channels and len({slots[name] for name in inputs}) == channels:
        if channels % 8 == 0 and len(refs) * 8 != channels:
            findings.append(f"每份模板 {channels} 路，ADS8588S 每片 8 路，应放 {channels // 8} 片；"
                            f"当前每份 {len(refs)} 片，展开 {block.copies} 份会变成 {len(refs) * block.copies} 片。"
                            "只绘制一份模板，保留每片所需的独立去耦和控制端点。")
        if duplicates := [f"{name}: {', '.join(pins)}" for name, pins in inputs.items() if len(pins) > 1]:
            findings.append("同一通道重复接到多个 ADS8588S 正输入：" + "；".join(duplicates))

    span = _fixed_span(block.scope)
    caps = {p.ref for p in drawing.placements if _regcap_candidate(p, parts)}
    for ref in sorted(refs):
        grounds = {net.name for pin in _AGND if (net := nets.get((ref, pin)))}
        rails = grounds | {net.name for pin in ("1", "23", "37", "38", "48") if (net := nets.get((ref, pin)))}
        level = nets.get((ref, "8"))
        if span and level and level.shared and (
                (span == "5" and level is nets.get((ref, "23"))) or (span == "10" and level.name in grounds)):
            findings.append(f"{ref}.8 RANGE 直连 {level.name}，与约定量程 ±{span} V 冲突。"
                            "TI SBAS642A：RANGE 低电平为 ±5 V，高电平为 ±10 V。")
        for pin, role in _OUTPUTS.items():
            net = nets.get((ref, pin))
            if net:
                # In the drawing hook we have a single template. The review hook
                # instead supplies physically numbered, already expanded pages.
                copies = range(block.copies) if copy is None and net.shared else (None,)
                for index in copies:
                    name = concrete_net(net.name, block, index) if index is not None else net.name
                    label = f"副本{index + 1} " if index is not None and block.copies > 1 else ""
                    outputs[("" if net.shared else file or block.id, name)].append(
                        (file, f"{label}{ref}.{pin} {role}"))
            if pin == "14":
                continue
            if not net or net.name in rails or not any(
                    cap in caps and pad in {"1", "2"} and
                    (return_net := nets.get((cap, "2" if pad == "1" else "1"))) and return_net.name in grounds
                    for cap, pad in net.pins):
                findings.append(f"{ref}.{pin} {role} 未确认独立的 1 µF 对地去耦路径。"
                                "TI SBAS642A §6、§11.1：36、39 脚分别经独立的 1 µF X7R 0603 电容到本片 AGND。")
    return findings


def _output_conflicts(outputs):
    for (_, name), endpoints in outputs.items():
        if len(endpoints) > 1:
            reason = f"{name} 短接多个独立输出：" + "、".join(label for _, label in endpoints)
            for file in dict.fromkeys(file for file, _ in endpoints):
                yield file, reason + "。各 ADS8588S 的 BUSY 不得并联，REGCAP 必须各自独立。"


def ads8588s_findings(block: Block, drawing: CompactDrawing, parts: dict) -> list[str]:
    """Run on the normalized template, with the same block_library used by the drawing agent."""
    outputs = defaultdict(list)
    findings = _sheet_findings(block, drawing, parts, outputs)
    return findings + [reason for _, reason in _output_conflicts(outputs)]


def saved_ads8588s_findings(plan: BlockPlan, records: dict, drawings: dict,
                            materials: MaterialLibrary) -> list[tuple[str, str, bool]]:
    """Only use digest-matched pages returned by review_block_drawings; never replay stale drafts."""
    findings = []
    outputs = defaultdict(list)
    for block in plan.blocks:
        for copy, file in enumerate(records.get(block.id, {}).get("sheets", [])):
            page = drawings.get(file)
            if not page or not any(item["part"] in _ADC_MPNS for item in page["placements"]):
                continue
            drawing = CompactDrawing.model_validate({key: page[key] for key in CompactDrawing.model_fields if key in page})
            parts = {p.part: {"mpn": materials.parts[p.part].mpn}
                     for p in drawing.placements if p.part in materials.parts}
            for reason in _sheet_findings(block, drawing, parts, outputs, file, copy):
                findings.append((file, reason, False))
    return findings + [(file, reason, False) for file, reason in _output_conflicts(outputs)]
