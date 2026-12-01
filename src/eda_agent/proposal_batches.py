"""Draft a proposal from a short architecture, independent modules and a lead synthesis."""

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, replace
from itertools import batched
from pathlib import Path
from typing import Annotated, Callable, Literal, Sequence
from uuid import uuid4
from xml.etree import ElementTree as ET

from pydantic import Field, ValidationError, model_validator

from .agent_backends import AgentBackend, QoderCLI
from .design_document_sections import (ISOLATED_PART, ControllerPin, InterfacePin, ProposalDraft, ProposalOverview,
                                       RequirementCoverage)
from .design_plan import (ComponentSelection, CriticalConnection, IntentionalNoConnect, ManufacturerEvidence,
                          ModuleCircuit, PlanRecord, Text,
                          import_selected_part)
from .document_review import (FRAMEWORK_TEXT_LIMIT, DocumentRound, check_framework_length, compact_drafting_agent,
                              synthesis_excerpt)
from .materials import ImportedPart, MaterialLibrary, pin_signature
from .schematic_analysis import imported_symbol_pins
from .spec import AgentError, AgentOutputLimit, AgentResearchLoop, DesignError, MaterialSourceUnavailable


class ModuleScope(PlanRecord):
    name: Text = Field(max_length=60)
    scope: Text = Field(max_length=150)
    requirement_ids: list[Text]
    source_refs: list[Text] = Field(default_factory=list)
    fixed_new_refs: list[Text] = Field(default_factory=list)
    external_ports: list[Text] = Field(default_factory=list)


class SharedNet(PlanRecord):
    name: Text
    purpose: Text = Field(max_length=100)
    modules: list[Text] = Field(min_length=2)


class ProposalOutline(PlanRecord):
    summary: Text = Field(max_length=300)
    modules: list[ModuleScope] = Field(min_length=1)
    shared_nets: list[SharedNet]

    @model_validator(mode="after")
    def check_length(self) -> "ProposalOutline":
        check_framework_length([self.summary, *(text for module in self.modules for text in (module.name, module.scope)),
                                *(net.purpose for net in self.shared_nets)])
        return self


PROPOSAL_SYNTHESIS_TEXT_LIMIT = 2500


class ProposalSynthesis(ProposalOverview):
    block_diagram: list[Annotated[Text, Field(max_length=120)]] = Field(min_length=1)
    power_tree: list[Annotated[Text, Field(max_length=120)]] = Field(min_length=1)
    power_sequence: Text = Field(max_length=240)
    power_circuit: Text = Field(max_length=240)
    grounding: Text = Field(max_length=240)
    pcb_layout: Text = Field(max_length=240)
    environment: Text = Field(max_length=180)

    @model_validator(mode="after")
    def check_length(self) -> "ProposalSynthesis":
        text = [self.summary, *self.block_diagram, *self.power_tree, self.power_sequence,
                self.power_circuit, self.grounding, self.pcb_layout, self.environment,
                *self.ancillary_design.model_dump().values()]
        if sum(map(len, text)) > PROPOSAL_SYNTHESIS_TEXT_LIMIT:
            raise ValueError(f"方案汇总正文最多 {PROPOSAL_SYNTHESIS_TEXT_LIMIT} 字")
        return self


class PartSelection(PlanRecord):
    components: list[ComponentSelection] = Field(min_length=1)


class PartEvidence(PlanRecord):
    lcsc_part: Text
    evidence: ManufacturerEvidence


class PartEvidenceBatch(PlanRecord):
    parts: list[PartEvidence] = Field(min_length=1)


def _usable_manufacturer_evidence(value: object) -> ManufacturerEvidence | None:
    if value is not None:
        try:
            return ManufacturerEvidence.model_validate(value)
        except ValidationError:
            pass
    return None


class DraftPartEvidence(PlanRecord):
    lcsc_part: Text
    evidence: ManufacturerEvidence | None = None

    @model_validator(mode="before")
    @classmethod
    def preserve_usable_evidence(cls, raw: object) -> object:
        if not isinstance(raw, dict):
            return raw
        return {**raw, "evidence": _usable_manufacturer_evidence(raw.get("evidence"))}


class DraftPartEvidenceBatch(PlanRecord):
    parts: list[DraftPartEvidence] = Field(min_length=1)


class VerifiedPartEvidence(PartEvidence):
    model: Text
    symbol: Text
    footprint: Text
    library_sha256: Text
    review_feedback_sha256: Text | None = None


def _evidence_identity(part: ImportedPart) -> dict[str, str]:
    signature = [sorted(pin_signature(part.symbol).items(), key=repr),
                 sorted(part.footprint_geometry.items(), key=repr)]
    return {"lcsc_part": part.code, "model": part.mpn, "symbol": part.symbol_id, "footprint": part.footprint_id,
            "library_sha256": hashlib.sha256(repr(signature).encode("utf-8")).hexdigest()}


class ModuleSelection(PartSelection):
    circuit: Text


class DraftComponent(PlanRecord):
    ref: str | None = None
    part: str | None = None
    value: str | None = None
    lcsc_part: str | None = None
    reason: str | None = None
    evidence: ManufacturerEvidence | None = None

    @model_validator(mode="before")
    @classmethod
    def preserve_usable_fields(cls, raw: object) -> dict:
        if isinstance(raw, ComponentSelection):
            return raw.model_dump()
        if not isinstance(raw, dict):
            return {}
        aliases = {"ref": ("reference",), "part": ("manufacturerPartNumber", "mpn"), "value": (),
                   "lcsc_part": ("lcscPartNumber", "lcsc"), "reason": ("rationale",)}
        row = {key: value.strip() for key, alternatives in aliases.items()
               for value in [next((raw[name] for name in (key, *alternatives) if name in raw), None)]
               if isinstance(value, str) and value.strip()}
        placement = raw.get("placement")
        if isinstance(placement, str) and placement.strip() and "reason" in row:
            row["reason"] = f"{row['reason']}。{placement.strip()}"
        row["evidence"] = _usable_manufacturer_evidence(raw.get("evidence", raw.get("manufacturerEvidence")))
        return row


class DraftPartSelection(PlanRecord):
    components: list[DraftComponent] = Field(min_length=1)


class DraftModuleSelection(DraftPartSelection):
    circuit: Text


class PartNeed(PlanRecord):
    ref: Text
    specification: Text


class ModuleInventory(PlanRecord):
    circuit: Text
    parts: list[PartNeed] = Field(min_length=1)


class ModuleWiring(PlanRecord):
    critical_connections: list[CriticalConnection]
    intentional_no_connects: list[IntentionalNoConnect]
    controller_pins: list[ControllerPin]
    interface_pins: list[InterfacePin]


class PinEvidenceRequest(PlanRecord):
    ref: Text
    pin: Text
    question: Text = Field(max_length=200)


class WiringDraft(ModuleWiring):
    missing_evidence: list[PinEvidenceRequest] = Field(default_factory=list, max_length=6)


class PreparedChapterRepair(WiringDraft):
    circuit: Text


class ProposalChapter(PlanRecord):
    name: Text
    selection: ModuleSelection
    wiring: ModuleWiring

@dataclass
class SelectedModule:
    selection: ModuleSelection
    pins: dict
    input_24v: bool
    prepared_wiring: ModuleWiring | None = None



class CoverageBatch(PlanRecord):
    coverage: list[RequirementCoverage] = Field(min_length=1)


class CoverageContent(PlanRecord):
    design: Text
    verification: Text
    status: Literal["addressed", "not_applicable", "blocked"]
    module_names: list[Text]


REFERENCE_NUMBER = re.compile(r"([A-Z]+)(\d+)")
REFERENCE_TOKEN = re.compile(r"(?<![A-Za-z0-9_])[A-Z]+\d+(?![A-Za-z0-9_])")
ADS8588S_PIN_GUIDANCE = (
    "TI SBAS642A §§6, 8.4: In serial mode, PAR/SER/BYTE SEL (6) is high and DB15/BYTE SEL (33) is low. "
    "Tie DB0–DB6 (16–22) and DB9–DB14 (27–32) to digital ground or logic low in this mode. "
    "DOUTA (24) can read all eight channels. DOUTB (25) and FRSTDATA (15) may be left open when unused. "
    "CONVSTA/B (9, 10) use a rising edge. RESET (11) is active high. Physically tie REFCAPA (44) "
    "to REFCAPB (45) and provide the specified decoupling. "
    "Source: https://www.ti.com/lit/ds/symlink/ads8588s.pdf"
)
PUBLISHED_PIN_GUIDANCE = {
    "C1543171": ADS8588S_PIN_GUIDANCE,
    "C2155767": (
        "TI SLVSDG2G §§6, 7.3, 9.3.5.5 and 10.4: Keep RTN (15) electrically separate from GND (17) "
        "for reverse polarity protection. Connect EP (25) to RTN, and use RTN for the ILIM resistor, dVdT "
        "capacitor and other programming components. SHDN (14) operates over 0–4 V and contains an internal "
        "pullup. The input and output bypass capacitors return to system GND. "
        "Source: https://www.ti.com/lit/ds/symlink/tps2660.pdf"
    ),
    "C44377": (
        "TI SLVSBB4G §§6.1, 7.1 and 8.2.2.6: EN (3) has an internal pullup for a default-on design and "
        "an 8.4 V absolute maximum. A 24 V rail exceeds that limit. Connect EN to a separately rated control "
        "or leave it open where the design uses default enable. At VIN (2) provide at least 3 µF effective "
        "ceramic capacitance after DC-bias and temperature derating. The DDA package has internal soft-start "
        "and has no SS/TR pin or external soft-start capacitor. "
        "Source: https://www.ti.com/lit/ds/symlink/tps54360.pdf"
    ),
    "C69527": (
        "TI SNVSA56B §8.2.2.3: after derating, LM2776 requires at least 0.7 µF at VIN, 0.2 µF flying, "
        "and 0.5 µF at VOUT. Use a 10 V or higher output capacitor and verify ripple at the planned load. "
        "Source: https://www.ti.com/lit/ds/symlink/lm2776.pdf"
    ),
}


def _new_designator_numbers(refs: Sequence[str], owned: dict[str, str | None], scope: ModuleScope,
                            title: str) -> dict[str, tuple[str, int]]:
    if len(set(refs)) != len(refs):
        raise DesignError(f"{title} 的器件位号重复")
    numbers = {}
    for ref in refs:
        if ref in owned:
            if owned[ref] != scope.name:
                raise DesignError(f"{title} 的器件位号 {ref} 不属于本章节")
        elif match := REFERENCE_NUMBER.fullmatch(ref):
            numbers[ref] = match[1], int(match[2])
        else:
            raise DesignError(f"{title} 的器件位号 {ref} 格式无效")
    return numbers


def _assign_designators(selection: ModuleSelection, owned: dict[str, str | None], scope: ModuleScope,
                        first: int, stride: int, title: str) -> tuple[ModuleSelection, dict[str, str]]:
    refs = [part.ref for part in selection.components]
    numbers = _new_designator_numbers(refs, owned, scope, title)
    occupied = set(owned) | set(refs)
    replacements = {}
    for ref, (prefix, index) in numbers.items():
        if index >= first and (index - first) % stride == 0:
            continue
        assigned = first
        while (new_ref := f"{prefix}{assigned}") in occupied:
            assigned += stride
        occupied.add(new_ref)
        replacements[ref] = new_ref
    if not replacements:
        return selection, replacements

    def update_text(value: str) -> str:
        return REFERENCE_TOKEN.sub(lambda match: replacements.get(match[0], match[0]), value)

    components = [part.model_copy(update={"ref": replacements.get(part.ref, part.ref), "reason": update_text(part.reason)})
                  for part in selection.components]
    return ModuleSelection(components=components, circuit=update_text(selection.circuit)), replacements


def _pin_assignments(wiring: ModuleWiring, expected: set[tuple[str, str]]) -> list[str]:
    endpoints = [pin for net in wiring.critical_connections for pin in net.endpoints]
    assigned = Counter((pin.ref, pin.pin) for pin in [*endpoints, *wiring.intentional_no_connects])
    annotations = {(pin.ref, pin.pin) for pin in [*wiring.controller_pins, *wiring.interface_pins]}
    problems = []
    for name, pins in (
        ("缺少连接或 NC", expected - assigned.keys()),
        ("符号中没有这些引脚", (assigned.keys() | annotations) - expected),
        ("同一引脚重复分配", {pin for pin, count in assigned.items() if count > 1}),
    ):
        if pins:
            problems.append(f"{name} {'、'.join(f'{ref}.{pin}' for ref, pin in sorted(pins))}")
    return problems


def _power_pin_problems(wiring: ModuleWiring, parts: Sequence[ComponentSelection], *, input_24v: bool) -> list[str]:
    nets = {(pin.ref, pin.pin): net.name for net in wiring.critical_connections for pin in net.endpoints}
    problems = []
    for part in parts:
        if part.lcsc_part == "C2155767":
            rtn = nets.get((part.ref, "15"))
            if rtn and rtn == nets.get((part.ref, "17")):
                problems.append(f"{part.ref}.15 RTN 与 .17 GND 必须分开以保留反接保护")
            if rtn is None or nets.get((part.ref, "25")) != rtn:
                problems.append(f"{part.ref}.25 EP 必须接到 .15 RTN")
            if (supply := nets.get((part.ref, "8"))) and nets.get((part.ref, "14")) == supply:
                problems.append(f"{part.ref}.14 SHDN 推荐范围为 0–4 V，须使用内部上拉或合规控制")
        if part.lcsc_part == "C44377" and input_24v:
            if (supply := nets.get((part.ref, "2"))) and nets.get((part.ref, "3")) == supply:
                problems.append(f"{part.ref}.3 EN 绝对最大值 8.4 V，24 V 输入使用内部上拉或合规控制")
    return problems


def _without_sibling_pins(wiring: ModuleWiring, sibling_refs: set[str]) -> tuple[ModuleWiring, set[str]]:
    ignored = set()

    def assigned(pin) -> bool:
        if pin.ref in sibling_refs:
            ignored.add(pin.ref)
            return False
        return True

    connections = []
    for net in wiring.critical_connections:
        if endpoints := [pin for pin in net.endpoints if assigned(pin)]:
            connections.append(net.model_copy(update={"endpoints": endpoints}))
    return wiring.model_copy(update={
        "critical_connections": connections,
        "intentional_no_connects": [pin for pin in wiring.intentional_no_connects if assigned(pin)],
        "controller_pins": [pin for pin in wiring.controller_pins if assigned(pin)],
        "interface_pins": [pin for pin in wiring.interface_pins if assigned(pin)],
    }), ignored


def _source_inventory(xml: str | None) -> tuple[set[str], dict[str, list[dict]]]:
    if not xml:
        return set(), {}
    try:
        root = ET.fromstring(xml)
        refs = {row.attrib["ref"] for row in root.findall("./components/comp") if not row.attrib["ref"].startswith("#")}
        nets = {net.attrib["name"]: [
            {"ref": node.attrib["ref"], "pin": node.attrib["pin"], "type": node.get("pintype")}
            for node in net.findall("node") if node.attrib["ref"] in refs
        ] for net in root.findall("./nets/net")}
    except (ET.ParseError, KeyError) as error:
        raise DesignError(f"无法读取分段设计的 KiCad 源网表：{error}") from error
    return refs, nets


def _validate_outline(outline: ProposalOutline, required: dict, source_refs: set[str], source_nets: dict,
                      layout_only: bool) -> None:
    modules = [scope.name for scope in outline.modules]
    assigned = [ref for scope in outline.modules for ref in scope.source_refs]
    nets = [net.name for net in outline.shared_nets]
    if len(set(modules)) != len(modules) or len(set(nets)) != len(nets):
        raise DesignError("方案提纲的模块名称和跨模块网名必须唯一")
    if len(set(assigned)) != len(assigned) or set(assigned) - source_refs:
        raise DesignError("方案提纲引用了不存在或重复分配的源器件位号")
    if layout_only and set(assigned) != source_refs:
        raise DesignError("仅调整版面时，方案提纲必须分配全部源器件位号")
    if any(set(scope.requirement_ids) - required.keys() for scope in outline.modules):
        raise DesignError("方案提纲引用了未批准的需求编号")
    if any(set(net.modules) - set(modules) or len(set(net.modules)) != len(net.modules) for net in outline.shared_nets):
        raise DesignError("跨模块网络必须使用已定义且不同的模块名称")
    for scope in outline.modules:
        if len(set(scope.external_ports)) != len(scope.external_ports):
            raise DesignError(f"方案提纲的章节 {scope.name} 重复列出外部端口")
    grouped = [name for name in [*nets, *(port for scope in outline.modules for port in scope.external_ports)]
               if name not in source_nets and
               re.search(r"\.\.|…|(?:^|_)(?:H/L|L/H|TX[/_]RX|RX[/_]TX)$", name, re.IGNORECASE)]
    if grouped:
        raise DesignError(f"跨模块网名必须逐根导体定义，不能合并范围、差分对或收发线：{'、'.join(grouped)}")


def _connector_refs(refs: Sequence[str]) -> set[str]:
    return {ref for ref in refs if re.fullmatch(r"(?:J|CN|CON|P|TB|X)\d+", ref, re.IGNORECASE)}


def _chapter_wiring_problems(scope: ModuleScope, parts: Sequence[ComponentSelection],
                             batches: Sequence[ModuleWiring], shared: dict[str, set[str]], *,
                             existing_single_ends: dict[str, tuple[str, str]] | None = None,
                             require_connected: bool = False, require_endpoints: bool = False,
                             required_shared: Sequence[str] = (),
                             two_pin_refs: Sequence[str] = ()) -> list[str]:
    endpoints = {}
    annotations = set()
    explained = set()
    for batch in batches:
        for net in batch.critical_connections:
            endpoints.setdefault(net.name, set()).update((pin.ref, pin.pin) for pin in net.endpoints)
            if net.single_endpoint_reason:
                explained.add(net.name)
        annotations.update((pin.ref, pin.pin) for pin in batch.interface_pins)
    connectors = _connector_refs([part.ref for part in parts])
    problems = []
    for port in scope.external_ports:
        port_pins = endpoints.get(port, set())
        if not any(ref in connectors and (ref, pin) in annotations for ref, pin in port_pins):
            problems.append(f"外部端口 {port} 未连接到已标注的实体连接器引脚")
    connected = set()
    for name, pins in endpoints.items():
        refs = {ref for ref, _ in pins}
        shared_between_chapters = scope.name in shared.get(name, ()) and len(shared[name]) > 1
        if len(refs) > 1 or shared_between_chapters:
            connected.update(refs)
        if len(pins) != 1:
            continue
        ref, pin = next(iter(pins))
        if existing_single_ends and existing_single_ends.get(name) == (ref, pin):
            continue
        if shared_between_chapters:
            continue
        # A drafting note is not an electrical counterpart: a one-pin net is only valid when the
        # remaining endpoints are declared in another chapter.
        if name not in shared and name not in explained or require_endpoints:
            problems.append(f"{name} 仅连接 {ref}.{pin}，缺少实际连接或单端点依据")
    for name in required_shared:
        if name not in endpoints:
            problems.append(f"缺少跨模块网络 {name}，本章必须保留其物理端点并使用批准的准确网名")
    two_pin = set(two_pin_refs)
    if two_pin:
        for name, pins in endpoints.items():
            for ref, count in Counter(ref for ref, _ in pins).items():
                if count > 1 and ref in two_pin:
                    problems.append(f"{ref} 的两个引脚同在 {name}，串联器件被旁路")
    if require_connected:
        problems.extend(part.ref + ISOLATED_PART for part in parts if part.ref not in connected)
    return problems


def _apply_wiring_patch(batches: Sequence[ModuleWiring], patch: ModuleWiring) -> ModuleWiring:
    previous = {net.name: net for batch in batches for net in batch.critical_connections}
    assigned = {(pin.ref, pin.pin): net.name for batch in batches for net in batch.critical_connections
                for pin in net.endpoints}
    updates = {(pin.ref, pin.pin): net.name for net in patch.critical_connections for pin in net.endpoints}
    changed = {endpoint for endpoint, name in updates.items() if assigned.get(endpoint) != name}
    disconnected = {(pin.ref, pin.pin) for pin in patch.intentional_no_connects}
    changed.update(disconnected & assigned.keys())
    replaced = updates.keys() | disconnected
    nets = {}
    for batch in [*batches, patch]:
        for net in batch.critical_connections:
            endpoints = [pin for pin in net.endpoints if batch is patch or (pin.ref, pin.pin) not in replaced]
            if endpoints:
                if earlier := nets.get(net.name):
                    endpoints = [*earlier.endpoints, *endpoints]
                nets[net.name] = net.model_copy(update={"endpoints": endpoints,
                                                        "purpose": previous.get(net.name, net).purpose,
                                                        "single_endpoint_reason": net.single_endpoint_reason
                                                        if len(endpoints) == 1 else None})

    def merge_annotations(field: str, affected: set[tuple[str, str]]) -> list:
        incoming = getattr(patch, field)
        updated = affected | {(pin.ref, pin.pin) for pin in incoming}
        return [pin for batch in batches for pin in getattr(batch, field)
                if (pin.ref, pin.pin) not in updated] + incoming

    return ModuleWiring(critical_connections=list(nets.values()),
                        intentional_no_connects=merge_annotations("intentional_no_connects", replaced),
                        controller_pins=merge_annotations("controller_pins", changed),
                        interface_pins=merge_annotations("interface_pins", changed))


def _resolve_selection_rows(calls: DocumentRound, author: AgentBackend, result: DraftPartSelection,
                            context: dict, key: str, title: str, *,
                            assigned: Sequence[PartNeed] = ()) -> list[ComponentSelection]:
    rows = [item.model_dump(exclude_none=True) for item in result.components]
    counts = Counter(row["ref"] for row in rows if "ref" in row)
    if assigned:
        unique = {row["ref"]: row for row in rows if "ref" in row and counts[row["ref"]] == 1}
        pending = [(need.ref, need.specification, unique.get(need.ref, {})) for need in assigned]
    else:
        pending = [(ref if counts[ref] == 1 else None, None, row)
                   for row in rows for ref in (row.get("ref"),)]
    occupied = {ref for ref, _, _ in pending if ref}
    checked = []
    for index, (ref, specification, row) in enumerate(pending, 1):
        try:
            if ref is None:
                raise DesignError("缺少唯一的位号")
            checked.append(ComponentSelection.model_validate(row))
            continue
        except (ValidationError, DesignError) as error:
            issue = str(error)
        forbidden = occupied - {ref}

        def validate(repaired: ComponentSelection) -> None:
            if (ref and repaired.ref != ref) or repaired.ref in forbidden:
                raise DesignError(f"{title} 的补写结果必须使用分配的唯一位号")

        correction = {**context, "assigned_ref": ref, "specification": specification, "record_issue": issue,
                      "existing_record": {name: value for name, value in row.items() if name != "evidence"},
                      "other_designators": sorted(forbidden)}
        backend = compact_drafting_agent(author)
        if isinstance(backend, QoderCLI):
            backend = replace(backend, read_workspace=False)
        if row.get("part") and row.get("lcsc_part") and row.get("value"):
            backend = replace(backend, material_research=False)
        repaired = calls.call(backend, ComponentSelection, "draft", """
Correct this one component record using its assigned designator, engineering role and known selection.
Keep the existing exact model and LCSC number if valid. Never invent an orderable part number or source.
Leave manufacturer evidence empty when it cannot be verified. Do not output any other component.
""", correction, part=f"{key}-row-{index:02d}", title=f"{title} · 补写器件 {ref or index}", validate=validate)
        checked.append(repaired)
        occupied.add(repaired.ref)
    return checked


def _select_module(calls: DocumentRound, author: AgentBackend, instructions: str, context: dict,
                   key: str, title: str, *, validate_refs: Callable[[list[str]], None] | None = None) -> ModuleSelection:
    select = ("\n\nSelect every physical part for the assigned module and describe the circuit, key calculations "
              "and placement needs. Use exact orderable models, LCSC numbers and applicable manufacturer evidence. "
              "Reuse researched parts when their complete specifications match. Respect designator ownership. "
              "For repeated identical parts, verify each orderable model only once and reuse its evidence. "
              "Do not enumerate nets, pin maps, or requirement coverage in this response.")
    def validate_selection(selection: DraftModuleSelection) -> None:
        refs = [part.ref for part in selection.components]
        if validate_refs is not None and all(refs) and len(set(refs)) == len(refs):
            validate_refs(refs)

    try:
        try:
            result = calls.call(author, DraftModuleSelection, "draft", instructions + select, context, part=key,
                                title=title, validate=validate_selection, checkpoint_model=ModuleSelection)
        except AgentError:
            raise
        except DesignError as error:
            # One malformed designator must not discard the whole module selection; ask for a corrected copy.
            calls.notify(f"{title} · 修正选型位号 · {error}")
            result = calls.call(
                author, DraftModuleSelection, "draft", instructions + select +
                "\nCorrect the reported designator problem. Every ref must be one plain designator such as R12, C7 or "
                "U8, and each component must list exactly one ref.\n",
                {**context, "selection_issue": str(error)}, part=f"{key}-ref-repair",
                title=f"{title} · 修正选型位号", validate=validate_selection, checkpoint_model=ModuleSelection)
    except AgentOutputLimit:
        calls.notify(f"{title} · 输出达到上限，改为先列位号再分批选型")
    except AgentResearchLoop:
        calls.notify(f"{title} · 检索重复，改为先列位号再分批选型")
    else:
        components = _resolve_selection_rows(calls, author, result, context, key, title)
        if validate_refs is not None:
            validate_refs([part.ref for part in components])
        return ModuleSelection(components=components, circuit=result.circuit)

    def validate_inventory(inventory: ModuleInventory) -> None:
        refs = [item.ref for item in inventory.parts]
        if len(set(refs)) != len(refs):
            raise DesignError(f"{title} 的位号清单重复")
        if validate_refs is not None:
            validate_refs(refs)

    inventory = calls.call(author, ModuleInventory, "draft", instructions + """

Identify every physical part needed in the assigned module. Give a concise circuit design and a list of unique
designators with the required role, nominal value, electrical ratings and footprint constraints. Respect scoped
existing parts and all designator assignments. Do not search or write manufacturer evidence in this response.
""", context, part=f"{key}-inventory", title=f"{title} · 位号清单", validate=validate_inventory)
    refs = [item.ref for item in inventory.parts]

    def select_parts(group: Sequence[PartNeed], part: str, label: str) -> PartSelection:
        selection_context = {**context, "module_circuit": inventory.circuit,
                             "assigned_parts": [item.model_dump() for item in group]}
        result = calls.call(author, DraftPartSelection, "draft", instructions + """

Select only the assigned designators. Provide one exact orderable part, LCSC number and applicable manufacturer
evidence per assigned designator. Match the specification and preserve existing parts outside the change scope.
Do not include other designators, circuit prose, nets or coverage.
""", selection_context, part=part, title=label, checkpoint_model=PartSelection)
        return PartSelection(components=_resolve_selection_rows(calls, author, result, selection_context,
                                                                 part, label, assigned=group))

    groups = list(batched(inventory.parts, 5))
    batches = calls.run_batches([
        (group, f"{key}-{index:02d}", f"{title} {index}/{len(groups)}") for index, group in enumerate(groups, 1)
    ], select_parts)
    selected = {part.ref: part for batch in batches for part in batch.components}
    return ModuleSelection(circuit=inventory.circuit, components=[selected[ref] for ref in refs])


def _verify_module_selection(calls: DocumentRound, author: AgentBackend, selection: ModuleSelection,
                             materials: MaterialLibrary, context: dict, key: str, title: str
                             ) -> tuple[ModuleSelection, dict]:
    pins = {}
    issues = {}
    for part in selection.components:
        try:
            imported = import_selected_part(part, materials)
            pins[part.ref] = imported_symbol_pins(imported.symbol)
        except MaterialSourceUnavailable:
            raise
        except DesignError as error:
            issues[part.ref] = str(error)
    if not issues:
        return selection, pins

    failed = [part for part in selection.components if part.ref in issues]
    calls.notify(f"{title} · 导入校验需修正 {'、'.join(issues)}")

    def repair_parts(parts: Sequence[ComponentSelection], part: str, label: str) -> tuple[PartSelection, dict]:
        repair_context = {**context, "module_circuit": selection.circuit,
                          "assigned_parts": [item.model_dump(mode="json") for item in parts],
                          "import_errors": {item.ref: issues[item.ref] for item in parts}}
        assigned = [PartNeed(ref=item.ref, specification=f"{item.value} · {item.reason}") for item in parts]
        verified: list[ComponentSelection] = []
        repaired_pins: dict = {}

        def verify_result(result: DraftPartSelection) -> None:
            rows = _resolve_selection_rows(calls, author, result, repair_context, part, label, assigned=assigned)
            checked = {item.ref: imported_symbol_pins(import_selected_part(item, materials).symbol) for item in rows}
            verified[:] = rows
            repaired_pins.update(checked)

        calls.call(author, DraftPartSelection, "draft", """
Repair the assigned proposal part selections from the exact catalog/import errors. Keep each assigned
designator, circuit role, nominal value, ratings and the approved requirements. A catalog abbreviation
can be corrected to the returned exact model after verifying the part and manufacturer's evidence.
When the model and C-number disagree or the part cannot be imported, verify an exact available LCSC
code and the matching manufacturer package, ratings and pinout. Preserve explicit user part choices.
Return only the corrected selections and their source evidence for the assigned designators.
""", repair_context, part=part, title=label, validate=verify_result, checkpoint_model=PartSelection)
        return PartSelection(components=verified), repaired_pins

    groups = list(batched(failed, 4))
    repaired = calls.run_batches([
        (parts, f"{key}-import-{index:02d}", f"{title} · 修正导入 {index}/{len(groups)}")
        for index, parts in enumerate(groups, 1)
    ], repair_parts)
    replacements = {part.ref: part for result, _ in repaired for part in result.components}
    for _, mapped_pins in repaired:
        pins.update(mapped_pins)
    selected = [replacements.get(part.ref, part) for part in selection.components]
    circuit = selection.circuit
    selected_names = {part.part for part in selected}
    selected_codes = {part.lcsc_part for part in selected}
    for part in failed:
        corrected = replacements[part.ref]
        if part.part not in selected_names:
            circuit = circuit.replace(part.part, corrected.part)
        if part.lcsc_part not in selected_codes:
            circuit = circuit.replace(part.lcsc_part, corrected.lcsc_part)
    return ModuleSelection(components=selected, circuit=circuit), pins


def _complete_manufacturer_evidence(calls: DocumentRound, author: AgentBackend, components: list[ComponentSelection],
                                    materials: MaterialLibrary, *, refresh: dict[str, list[dict]] | None = None
                                    ) -> list[ComponentSelection]:
    refresh = refresh or {}
    folder = calls.output / "reports" / "design_proposal" / "material-evidence"
    selected = {part.lcsc_part: part for part in components}
    identities = {code: _evidence_identity(materials.parts[code]) for code in selected}
    revision = (calls.previous_draft_directory or calls.directory).relative_to(calls.output).as_posix()
    review_hashes = {code: hashlib.sha256(json.dumps([revision, findings], ensure_ascii=False,
                                                   sort_keys=True).encode("utf-8")).hexdigest()
                     for code, findings in refresh.items()}
    evidence: dict[str, ManufacturerEvidence] = {}
    stale = set()

    def save(code: str, source: ManufacturerEvidence) -> None:
        record = VerifiedPartEvidence(**identities[code], evidence=source, review_feedback_sha256=review_hashes.get(code))
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{code}.json"
        temporary = path.with_suffix(f".{uuid4().hex}.tmp")
        try:
            temporary.write_text(record.model_dump_json(indent=2), encoding="utf-8")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    for code, identity in identities.items():
        try:
            saved = VerifiedPartEvidence.model_validate_json((folder / f"{code}.json").read_bytes())
            same_library = saved.model_dump(exclude={"evidence", "review_feedback_sha256"}) == identity
            if same_library and (code not in refresh or saved.review_feedback_sha256 == review_hashes[code]):
                evidence[code] = saved.evidence
            elif not same_library:
                stale.add(code)
        except (OSError, ValidationError):
            pass
    if evidence:
        calls.notify(f"起草步骤 2/3 · 复用 {len(evidence)} 个已核验料号的厂家资料")
    for part in components:
        code = part.lcsc_part
        if part.evidence is not None and code not in refresh and code not in stale and code not in evidence:
            evidence[code] = part.evidence
            save(code, part.evidence)

    unresolved = {code: part for code, part in selected.items() if code not in evidence}
    if unresolved:
        calls.notify(f"起草步骤 2/3 · 补充 {len(unresolved)} 个订货型号的厂家资料")

    def research(parts: Sequence[ComponentSelection], key: str, title: str) -> dict[str, ManufacturerEvidence]:
        assigned = {part.lcsc_part: {"lcsc_part": part.lcsc_part, "model": part.part, "value": part.value,
                                    "footprint": identities[part.lcsc_part]["footprint"]} for part in parts}
        context = {"assigned_parts": list(assigned.values())}
        if corrections := {code: refresh[code] for code in assigned if code in refresh}:
            context.update(reviewed_round=revision, revision_feedback=corrections)
        result = calls.call(author, DraftPartEvidenceBatch, "draft", """
Verify the exact orderable model, ratings, pin assignments and mechanical package from the manufacturer's
technical documents. Return one record of manufacturer evidence per assigned LCSC code. The verified CAD
footprint is included to identify the package. Use a manufacturer HTTPS technical document or a direct
manufacturer-authored PDF mirrored by LCSC. Keep the selected model and package unchanged. Use a single
lookup for an identical model family and include the relevant sections, tables or drawings. Quote the
numbers: package_reference gives the manufacturer's body length x width x height with tolerance, lead
pitch/span and the recommended land dimensions with their table or figure; ratings_reference gives the
numeric limits with their table; pinout_reference lists the verified pin numbers. A package code or
document title alone does not verify dimensions or ratings.
""", context, part=key, title=title, checkpoint_model=PartEvidenceBatch)
        counts = Counter(row.lcsc_part for row in result.parts)
        verified = {row.lcsc_part: row.evidence for row in result.parts
                    if row.evidence is not None and row.lcsc_part in assigned and counts[row.lcsc_part] == 1}
        for code, source in verified.items():
            save(code, source)
        for code in sorted(assigned.keys() - verified.keys()):
            single_context = {"assigned_part": assigned[code]}
            if code in refresh:
                single_context.update(reviewed_round=revision, revision_feedback=refresh[code])
            source = calls.call(compact_drafting_agent(author), ManufacturerEvidence, "draft", """
Verify the manufacturer's technical document for this one exact orderable part. The program assigns its
LCSC code. Use the provided package to locate its ratings, pinout and mechanical drawing.
Use a manufacturer HTTPS technical document or a direct manufacturer-authored PDF mirrored by LCSC.
Catalog and distributor product pages do not satisfy the datasheet requirement. Quote numeric body
dimensions, lead pitch/span, recommended lands, rating limits and pin numbers; a document title or
package code alone is insufficient.
""", single_context, part=f"part-evidence-{code.lower()}", title=f"{title} · 补写 {code}")
            save(code, source)
            verified[code] = source
        return verified

    groups = list(batched(unresolved.values(), 4))
    results = calls.run_batches([
        (group, f"part-evidence-{index:02d}", f"起草步骤 2/3 · 厂家资料 {index}/{len(groups)}")
        for index, group in enumerate(groups, 1)
    ], research)
    for result in results:
        evidence.update(result)
    return [part.model_copy(update={"evidence": evidence[part.lcsc_part]}) for part in components]


def _retain_chapter(draft: ProposalDraft, module: ModuleCircuit) -> ProposalChapter:
    refs = set(module.component_refs)
    connections = []
    for net in draft.critical_connections:
        if endpoints := [pin for pin in net.endpoints if pin.ref in refs]:
            connections.append(net.model_copy(update={"endpoints": endpoints}))
    return ProposalChapter(name=module.name, selection=ModuleSelection(circuit=module.circuit,
                           components=[part for part in draft.components if part.ref in refs]), wiring=ModuleWiring(
        critical_connections=connections, intentional_no_connects=[pin for pin in draft.intentional_no_connects if pin.ref in refs],
        controller_pins=[pin for pin in draft.controller_pins if pin.ref in refs],
        interface_pins=[pin for pin in draft.interface_pins if pin.ref in refs],
    ))


OVERVIEW_LOCATION = "synthesis"
OVERVIEW_SECTIONS = (
    "设计概述", "功能框图", "电源框图", "电源时序", "电源原理图", "接地设计", "PCB LAYOUT",
    "其它设计", "环境适应性", "可靠性设计", "电磁兼容性设计", "可测试性", "可制造性", "可维护性",
    "安全性", "成本分析", "附录", "MCU/FPGA管脚定义", "管脚定义与关键网络", "连接器定义",
)


def proposal_finding_locations(feedback: Sequence[dict], previous: dict, coverage_locations: set[str],
                               source_locations: set[str], *, unresolved: list[dict] | None = None
                               ) -> dict[str, list[dict]]:
    """Group review findings onto chapters, coverage rows and material evidence.

    Reviewers often cite a table row, designator or net instead of the chapter name. Resolve those references
    through the previous draft. Unmapped findings can be sent to a separate routing step.
    """
    modules = {module["name"]: set(module.get("component_refs") or []) for module in previous.get("modules", [])}
    sources = {key.split(":", 1)[1] for key in source_locations}
    ref_owner: dict[str, set[str]] = {}
    for name, refs in modules.items():
        for ref in refs:
            ref_owner.setdefault(ref, set()).add(name)
    net_owners: dict[str, set[str]] = {}
    for net in previous.get("critical_connections", []):
        net_name = net.get("name")
        owners = {owner for pin in (net.get("endpoints") or []) for owner in ref_owner.get(pin.get("ref"), ())}
        if net_name:
            net_owners.setdefault(net_name, set()).update(owners)
    grouped: dict[str, list[dict]] = {}
    for finding in feedback:
        location = finding.get("location", "")
        location = location if isinstance(location, str) else ""
        normalized = re.sub(r"(?<=[–-])CH(?=\d)", "", location)
        targets = {name for name in modules if name and (name in location or name in normalized)}
        if location == OVERVIEW_LOCATION or any(section in location for section in OVERVIEW_SECTIONS):
            targets.add(OVERVIEW_LOCATION)
        for key in coverage_locations:
            identifier = key.split(":", 1)[1]
            if re.search(rf"(?<![A-Za-z0-9]){re.escape(identifier)}(?![0-9])", location):
                targets.add(key)
        for code in sources:
            if re.search(rf"(?<![A-Za-z0-9]){re.escape(code)}(?![0-9])", location):
                targets.add(f"material:{code}")
        for match in re.finditer(r"(?<![A-Za-z0-9])([A-Z]{1,3}\d{1,4})(?![0-9])", location):
            targets.update(ref_owner.get(match.group(1), ()))
        if not targets:
            for name, owners in net_owners.items():
                if re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", location, flags=re.ASCII):
                    targets.update(owners)
        if not targets:
            if unresolved is None:
                return {}
            unresolved.append(finding)
            continue
        for target in targets:
            grouped.setdefault(target, []).append(finding)
    return grouped


class ProposalFindingRoute(PlanRecord):
    targets: list[Text] = Field(min_length=1)


class ChapterRevision(PlanRecord):
    action: Literal["prose", "wiring", "selection"]
    circuit: Text


def _route_proposal_findings(calls: DocumentRound, author: AgentBackend, feedback: Sequence[dict],
                             previous: dict, coverage_locations: set[str], source_locations: set[str]
                             ) -> tuple[dict[str, list[dict]], dict[str, list[dict]]]:
    unresolved: list[dict] = []
    localized = proposal_finding_locations(feedback, previous, coverage_locations, source_locations,
                                          unresolved=unresolved)
    modules = {module["name"]: module["component_refs"] for module in previous.get("modules", [])}
    validation = _static_proposal_feedback(unresolved, {name: {"component_refs": refs} for name, refs in modules.items()},
                                           previous.get("coverage", []))
    latest_validation = next((item for item in reversed(unresolved) if item.get("location") == "validation"), None)
    pending = [finding for finding in unresolved if not (validation and finding is latest_validation)]
    if not modules:
        return localized, validation
    allowed = {*modules, *coverage_locations, *source_locations, OVERVIEW_LOCATION}
    interface_rows = [{"row": number, **pin} for number, pin in enumerate(previous.get("interface_pins", []), 1)]

    def route(batch: Sequence[dict], key: str, title: str) -> ProposalFindingRoute:
        def validate(result: ProposalFindingRoute) -> None:
            if set(result.targets) - allowed:
                raise DesignError("审核意见定位必须使用已列出的目标")

        return calls.call(author, ProposalFindingRoute, "draft", """
Route this one independent review finding to every existing record that needs to change. Use only the exact
allowed target IDs. For a table row, use its actual physical pin and owning module. Use synthesis for
board-level prose or an unqualified consistency finding. Do not make corrections or judge the finding.
""", {"finding": batch[0], "allowed_targets": sorted(allowed), "module_refs": modules,
      "interface_rows": interface_rows}, part=key, title=title, validate=validate)

    routes = calls.run_batches([((finding,), f"finding-route-{index:03d}", f"单独定位审核意见 {index}/{len(pending)}")
                                for index, finding in enumerate(pending, 1)], route)
    for finding, result in zip(pending, routes):
        for target in dict.fromkeys(result.targets):
            localized.setdefault(target, []).append(finding)
    for target, items in validation.items():
        localized.setdefault(target, []).extend(items)
    return localized, validation


def _static_proposal_feedback(feedback: Sequence[dict], modules: dict[str, dict],
                              coverage: Sequence[dict] = ()) -> dict[str, list[dict]]:
    """Match the latest static findings to records in the complete draft that caused them."""
    feedback = [item for item in feedback if item.get("location") in {"draft", "validation"}]
    if not feedback:
        return {}
    finding = next((item for item in reversed(feedback) if item["location"] == "validation"), None)
    if finding is None:
        return {}
    prefix = "设计方案缺少可落实内容："
    issue = finding.get("issue", "")
    if not issue.startswith(prefix):
        return {}
    problems = {ref + ISOLATED_PART: name for name, module in modules.items() for ref in module["component_refs"]}
    problems.update({f"{row['requirement_id']} 未落实：{row['design']}": f"coverage:{row['requirement_id']}"
                     for row in coverage if row["status"] == "blocked"})
    locations = {}
    remaining = issue.removeprefix(prefix)
    # An unimplemented functional row also reports this status problem; it disappears once the row is
    # addressed, so it must not prevent locating the rest of the findings on their coverage rows.
    remaining = re.sub(r"REQ-\d+ [^；]*?缺少实际实施模块(?:；|$)", "", remaining)
    while remaining:
        problem = next((text for text in problems if remaining == text or remaining.startswith(text + "；")), None)
        if problem is None:
            return {}
        owner = problems[problem]
        locations.setdefault(owner, []).append({**finding, "location": owner, "issue": problem})
        remaining = remaining.removeprefix(problem).removeprefix("；")
    return locations


def _coverage_pin_evidence(row: RequirementCoverage, draft: ProposalDraft) -> dict:
    refs = set(re.findall(r"\b[A-Za-z]+\d+\b", f"{row.design}\n{row.verification}", re.ASCII))
    result = {}
    for net in draft.critical_connections:
        for pin in net.endpoints:
            if pin.ref in refs:
                others = [f"{other.ref}.{other.pin}" for other in net.endpoints if other.ref != pin.ref]
                result[f"{pin.ref}.{pin.pin}"] = {"net": net.name, "other_parts": others[:6],
                                                   "other_pin_count": len(others)}
    return result


def _read_proposal_outline(directory: Path | None, required: dict) -> ProposalOutline | None:
    if directory is None:
        return None
    for name in ("proposal-framework.json", "chapter-draft.json"):
        try:
            evidence = json.loads((directory / name).read_bytes())
            if evidence["approved_requirements"] == required:
                return ProposalOutline.model_validate(evidence["framework"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return None


def _save_proposal_outline(directory: Path, plan: ProposalOutline, required: dict) -> None:
    checkpoint = {"framework": plan.model_dump(mode="json"), "approved_requirements": required}
    (directory / "proposal-framework.json").write_text(json.dumps(checkpoint, ensure_ascii=False, indent=2), encoding="utf-8")


def _component_registry(components: Sequence[ComponentSelection]) -> dict:
    orders: dict[tuple[str, str, str], dict] = {}
    for part in components:
        entry = orders.setdefault(
            (part.value, part.lcsc_part, part.part),
            {"value": part.value, "lcsc_part": part.lcsc_part, "mpn": part.part,
             "package": part.evidence.package if part.evidence else "", "refs": 0})
        entry["refs"] += 1
    return {"part_count": len(components),
            "all_have_lcsc_and_manufacturer_evidence": all(part.evidence is not None for part in components),
            "distinct_orders": list(orders.values())}


def _write_coverage_row(calls: DocumentRound, author: AgentBackend, instructions: str, context: dict,
                        identifier: str, requirement: dict, key: str, title: str) -> RequirementCoverage:
    result = calls.call(author, CoverageContent, "draft", instructions + """

Supply the implementation and verification for just the assigned requirement. The program assigns its ID.
Use the supplied chapter evidence and address any assigned review findings. Mark unsupported implementation
blocked and genuine scope exclusions not_applicable. Do not propose new circuits or claim unperformed measurements.
When current_pin_connections is supplied, use it as the current source for these pins and update any outdated
connection claims from previous_coverage. Judge the row against the approved design and its recorded
critical_connections, not against the current source netlist: the drawing stage implements the planned wiring
later, so a schematic that still lacks those planned edits does not make the requirement blocked.
registered_parts is the confirmed part registry with LCSC ordering codes, order codes, packages and
manufacturer evidence; when it records complete registration, material-identity and procurement requirements
are addressed, not blocked. Reserve blocked for a missing design decision or a part identity that no approved
option resolves, and state exactly what work remains.
""", {**context, "assigned_requirement": {identifier: requirement}}, part=key, title=title)
    return RequirementCoverage(requirement_id=identifier, **result.model_dump())


def draft_proposal(calls: DocumentRound, author: AgentBackend, instructions: str, context: dict, *,
                   materials: MaterialLibrary | None = None, initial_outline: ProposalOutline | None = None,
                   initial_chapters: Sequence[ProposalChapter] = (),
                   ) -> ProposalDraft:
    previous = context.get("previous_draft") or {}
    required = context["approved_requirement_items"]
    source_refs, source_nets = _source_inventory(context.get("source_netlist_xml"))
    layout_only = bool(context["layout_only"])
    board = {key: value for key, value in context.items()
             if key not in {"previous_draft", "approved_requirement_items", "source_schematics",
                            "source_netlist_xml", "approved_requirements"}}
    prior_parts = {part["ref"]: part for part in previous.get("components", [])}
    prior_modules = {module["name"]: module for module in previous.get("modules", [])}
    compact = compact_drafting_agent(author)
    inline = compact_drafting_agent(author, read_workspace=False)
    local_wiring = replace(author, material_research=False)
    targeted_research = author
    if isinstance(author, QoderCLI):
        local_wiring = replace(local_wiring, read_workspace=False)
        targeted_research = replace(author, read_workspace=False)
    synthesis_agent = compact_drafting_agent(author, read_workspace=True)

    def write_summary(outline: ProposalOutline, module_list: Sequence[ModuleCircuit],
                      component_list: Sequence[ComponentSelection], wiring_list: Sequence[CriticalConnection],
                      no_connect_list: Sequence[IntentionalNoConnect], controller_list: Sequence[ControllerPin],
                      interface_list: Sequence[InterfacePin], coverage_map: dict[str, RequirementCoverage],
                      findings: list[dict], title: str) -> ProposalSynthesis:
        evidence = calls.synthesis_input({
            "framework": outline.model_dump(mode="json"),
            "approved_requirements": required,
            "components": [row.model_dump(mode="json") for row in component_list],
            "modules": [row.model_dump(mode="json") for row in module_list],
            "critical_connections": [net.model_dump(mode="json") for net in wiring_list],
            "intentional_no_connects": [pin.model_dump(mode="json") for pin in no_connect_list],
            "controller_pins": [pin.model_dump(mode="json") for pin in controller_list],
            "interface_pins": [pin.model_dump(mode="json") for pin in interface_list],
            "coverage": [coverage_map[identifier].model_dump(mode="json") for identifier in required],
        })
        summary_context = {key: board[key] for key in ("user_task", "autonomy", "deliverables", "board_constraints",
                                                       "engineering_acceptance") if key in board}
        summary_context.update(framework=outline.summary,
                               module_scopes={scope.name: scope.scope for scope in outline.modules},
                               shared_nets=[net.model_dump() for net in outline.shared_nets])
        if findings:
            summary_context["revision_feedback"] = findings
        summary_instructions = f"""
Step 3 of 3. Write only the integrated board-level sections in Chinese, with no more than
{PROPOSAL_SYNTHESIS_TEXT_LIMIT} characters in total. Cover the summary, functional diagram, power,
grounding, layout, environmental and other common design topics. Base your explanation on the supplied
module scopes and shared nets. The program retains the chapter component tables, wiring and coverage as
written. Do not reproduce them, invent connections or imply that unperformed checks passed.
"""
        try:
            return calls.call(synthesis_agent, ProposalSynthesis, "draft", summary_instructions + """
Use module_digest and requirement_coverage as your working evidence. Use chapter_draft_file only if
you need a specific detail, using offset and at most 30 lines. Do not read the whole file.
""", {**summary_context, **evidence, "module_digest": {
                module.name: synthesis_excerpt(module.circuit, 240) for module in module_list
            }, "requirement_coverage": [{"id": identifier, "status": coverage_map[identifier].status,
                                         "modules": coverage_map[identifier].module_names} for identifier in required]},
                           part="synthesis", title=title)
        except AgentOutputLimit:
            calls.notify(f"{title} · 输出达到上限，切换为简要汇总")
            return calls.call(inline, ProposalSynthesis, "draft", summary_instructions + """
Use the supplied framework and module scopes. Give one short sentence or diagram line per field and no
more than 1,200 characters overall. The module circuit text and tables will be merged unchanged.
""", summary_context, part="synthesis-brief", title=f"{title} · 简要汇总")

    feedback = context.get("revision_feedback") or []
    coverage_locations = {f"coverage:{identifier}" for identifier in required}
    source_locations = {f"material:{part['lcsc_part']}" for part in prior_parts.values()} if materials is not None else set()
    localized, validation_feedback = _route_proposal_findings(calls, compact, feedback, previous,
                                                              coverage_locations, source_locations)
    isolated_feedback = {name: items for name, items in validation_feedback.items()
                         if materials is not None and name in prior_modules and localized[name] == items}
    module_feedback = {name: items for name, items in localized.items() if name in prior_modules}
    coverage_feedback = {key: items for key, items in localized.items() if key in coverage_locations}
    source_feedback = {key.split(":", 1)[1]: items for key, items in localized.items() if key in source_locations}
    overview_feedback = localized.get(OVERVIEW_LOCATION, [])
    old_outline = _read_proposal_outline(calls.previous_draft_directory, required) if localized else None
    if old_outline is not None:
        try:
            _validate_outline(old_outline, required, source_refs, source_nets, layout_only)
        except DesignError:
            old_outline = None
    if overview_feedback and old_outline is None:
        overview_feedback = []

    if prior_modules and not module_feedback and (coverage_feedback or source_feedback or overview_feedback):
        old = ProposalDraft.model_validate(previous)
        if coverage_feedback and {row.requirement_id for row in old.coverage} == required.keys():
            calls.notify("按审核意见修订覆盖条款 · 沿用已完成的电路章节")

            def revise_coverage(group: Sequence[RequirementCoverage], key: str, title: str) -> RequirementCoverage:
                row = group[0]
                identifier = row.requirement_id
                related = set(row.module_names)
                if old_outline is not None:
                    related.update(scope.name for scope in old_outline.modules if identifier in scope.requirement_ids)
                revision_context = {**board, "framework": old.summary, "previous_coverage": row.model_dump(),
                                    "implemented_modules": [module.model_dump() for module in old.modules
                                                            if not related or module.name in related],
                                    "revision_feedback": coverage_feedback[f"coverage:{identifier}"],
                                    "critical_connections": [net.model_dump(mode="json")
                                                             for net in old.critical_connections],
                                    "controller_pins": [pin.model_dump(mode="json") for pin in old.controller_pins],
                                    "interface_pins": [pin.model_dump(mode="json") for pin in old.interface_pins],
                                    "registered_parts": _component_registry(old.components),
                                    "current_pin_connections": _coverage_pin_evidence(row, old)}
                return _write_coverage_row(calls, inline, instructions, revision_context, identifier,
                                           required[identifier], key, title)

            updates = calls.run_batches([
                ((row,), f"revision-coverage-{row.requirement_id.lower()}", f"单条修订覆盖 {row.requirement_id}")
                for row in old.coverage if f"coverage:{row.requirement_id}" in coverage_feedback
            ], revise_coverage)
            revised = {row.requirement_id: row for row in updates}
            old = old.model_copy(update={"coverage": [revised.get(row.requirement_id, row) for row in old.coverage]})
        if source_feedback and materials is not None:
            for part in old.components:
                import_selected_part(part, materials)
            parts = _complete_manufacturer_evidence(calls, author, old.components, materials, refresh=source_feedback)
            old = old.model_copy(update={"components": parts})
        if overview_feedback:
            synthesis = write_summary(old_outline, old.modules, old.components, old.critical_connections,
                                      old.intentional_no_connects, old.controller_pins, old.interface_pins,
                                      {row.requirement_id: row for row in old.coverage}, overview_feedback,
                                      "按审核意见修订设计概述与框图 · 沿用已完成的电路章节")
            old = old.model_copy(update=synthesis.model_dump())
        if {row.requirement_id for row in old.coverage} == required.keys():
            if old_outline is not None:
                _save_proposal_outline(calls.directory, old_outline, required)
            return old

    retained = {}
    wiring_revisions = {}
    prose_revisions = {}
    if (module_feedback and old_outline is not None and {scope.name for scope in old_outline.modules} == prior_modules.keys()
            and initial_outline in (None, old_outline) and (not initial_chapters or isolated_feedback)):
        old = ProposalDraft.model_validate(previous)
        retained = {module.name: _retain_chapter(old, module) for module in old.modules if module.name not in module_feedback}
        wiring_revisions = {module.name: _retain_chapter(old, module) for module in old.modules
                            if module.name in isolated_feedback}
        chapter_revisions = [(module,) for module in old.modules
                             if module.name in module_feedback and module.name not in wiring_revisions]

        def plan_revision(group: Sequence[ModuleCircuit], key: str, title: str) -> ChapterRevision:
            module = group[0]
            chapter = _retain_chapter(old, module)
            return calls.call(compact, ChapterRevision, "draft", """
Correct the assigned chapter's engineering prose using the review findings and existing chapter.
Return the corrected complete circuit prose. Choose prose if existing BOM and physical connections are
correct, wiring if existing parts suffice but pin assignments or interface annotations need edits, and
selection only if an actual part must be added, removed or replaced. Keep valid calculations and designs.
Part-source evidence and board-level prose are handled separately.
""", {"chapter": chapter.model_dump(mode="json"), "revision_feedback": module_feedback[module.name]},
                              part=key, title=title)

        if materials is not None:
            revisions = calls.run_batches([
                (group, f"chapter-revision-{index:02d}", f"确定章节修改范围 · {group[0].name}")
                for index, group in enumerate(chapter_revisions, 1)
            ], plan_revision)
            for group, revision in zip(chapter_revisions, revisions):
                module = group[0]
                if revision.action == "selection":
                    continue
                chapter = _retain_chapter(old, module)
                chapter.selection.circuit = revision.circuit
                target = wiring_revisions if revision.action == "wiring" else prose_revisions
                target[module.name] = chapter
        if wiring_revisions:
            calls.notify(f"按校验结果修补 {'、'.join(wiring_revisions)} 的连接 · 沿用现有器件选型")
        initial_outline = old_outline
        if retained:
            calls.notify(f"按审核意见修订 {'、'.join(module_feedback)} · 沿用 {len(retained)} 个已完成章节")

    framework_prompt = instructions + f"""

Step 1 of 3. Write only a concise proposal framework in Chinese. Use at most {FRAMEWORK_TEXT_LIMIT}
characters of prose across the summary, module names/scopes and shared-net purposes. Split the board into
coherent physical circuit chapters that different authors can design independently. Give each physical
function one owner and define the shared architecture of repeated channels before assigning their banks.
Library sourcing, document coverage and final checks are board-wide obligations handled by the relevant
circuit chapters and the final compilation. Create a circuit chapter only when it owns physical parts.
For each shared electrical conductor, declare one exact KiCad net name, its direction or electrical role,
and exactly the chapters that own a physical endpoint. Include power and ground. List each independent
channel separately (e.g. AIN_CH01, AIN_CH02), each bus clock/data/select/interrupt separately, and each
differential H and L conductor separately. Put each independent output on its own net unless the agreed
topology specifically allows them to share. Use a test point chapter as a participant only for an actual
test point component on that conductor. Use short net purposes. Preserve existing net names as supplied.
Preserve stable module names and scope of prior work where applicable. Assign approved requirement IDs as
relevant. Include fixed_new_refs only for new designators explicitly fixed by the input or approved
requirements. Do not select components, detail electrical calculations, enumerate pins or draft full sections.
In external_ports, list the exact net name for each required physical connector signal owned by the chapter,
one entry per channel or conductor. Do not include internal nets or test points in external_ports.
"""
    framework_context = {**board, "framework_max_chars": FRAMEWORK_TEXT_LIMIT,
                         "approved_requirement_items": required, "source_refs": sorted(source_refs),
                         "existing_shared_net_names": sorted(name for name, pins in source_nets.items()
                                                             if len({pin["ref"] for pin in pins}) > 1),
                         "previous_modules": {name: module["component_refs"] for name, module in prior_modules.items()}}
    framework_title = f"起草步骤 1/3 · 方案框架（正文最多 {FRAMEWORK_TEXT_LIMIT} 字）"
    saved_outline = _read_proposal_outline(calls.directory, required) if calls.resume and initial_outline is None else None
    if saved_outline is not None:
        plan = saved_outline
        calls.notify(f"{framework_title} · 复用已保存框架")
    elif initial_outline is None:
        plan = calls.call(compact, ProposalOutline, "draft", framework_prompt, framework_context,
                          part="framework", title=framework_title, reuse_previous=True)
    else:
        plan = initial_outline
        calls.notify(f"{framework_title} · 载入工程修订框架")
    try:
        _validate_outline(plan, required, source_refs, source_nets, layout_only)
    except DesignError as error:
        calls.notify(f"{framework_title} · 修正接口定义 · {error}")
        plan = calls.call(compact, ProposalOutline, "draft", framework_prompt +
                          "Correct the reported framework problem and preserve the verified content.\n",
                          {**framework_context, "framework_issue": str(error),
                           "previous_framework": plan.model_dump(mode="json")},
                          part="framework-repair", title=f"{framework_title} · 修正接口定义", reuse_previous=True,
                          validate=lambda outline: _validate_outline(outline, required, source_refs, source_nets, layout_only))
        _validate_outline(plan, required, source_refs, source_nets, layout_only)

    _save_proposal_outline(calls.directory, plan, required)

    if initial_outline is not None:
        directory = calls.directory / "draft-parts"
        directory.mkdir(exist_ok=True)
        (directory / "framework-engineering.json").write_text(plan.model_dump_json(indent=2), encoding="utf-8")

    scopes = plan.modules
    prepared = {chapter.name: chapter for chapter in initial_chapters}
    if len(prepared) != len(initial_chapters) or prepared.keys() - {scope.name for scope in scopes}:
        raise DesignError("方案工程章节名称必须唯一且存在于当前框架")
    prepared.update(retained)
    prepared.update(wiring_revisions)
    prepared.update(prose_revisions)
    shared_nets = {net.name: set(net.modules) for net in plan.shared_nets}
    source_owners = {ref: scope.name for scope in scopes for ref in scope.source_refs}
    allowed_shared = dict(shared_nets)
    for name, endpoints in source_nets.items():
        participants = {source_owners[pin["ref"]] for pin in endpoints if pin["ref"] in source_owners}
        if len(participants) > 1:
            allowed_shared.setdefault(name, participants)

    # Allocate disjoint numeric sequences for new parts before the module authors start.
    # Source and previously selected designators keep their explicit ownership.
    reserved = {ref: None for ref in source_refs | prior_parts.keys()}
    reserved.update((ref, name) for name, module in prior_modules.items() for ref in module["component_refs"]
                    if ref in prior_parts and ref not in source_refs)
    reserved.update(source_owners)
    fixed = set()
    for scope in scopes:
        for ref in scope.fixed_new_refs:
            if (ref in fixed or ref in source_refs or not REFERENCE_NUMBER.fullmatch(ref)
                    or (ref in reserved and reserved[ref] != scope.name)):
                raise DesignError(f"方案框架重复或错误分配固定位号 {ref}")
            fixed.add(ref)
            reserved[ref] = scope.name
    start = 1 + max((int(match[2]) for ref in reserved if (match := REFERENCE_NUMBER.fullmatch(ref.upper()))),
                    default=0)
    plan_context = {**board, "framework": plan.summary,
                    "module_plan": [scope.model_dump(exclude=set() if scope.external_ports else {"external_ports"})
                                    for scope in scopes],
                    "shared_nets": [net.model_dump() for net in plan.shared_nets]}

    def select_module(group: Sequence[tuple[int, ModuleScope]], key: str, title: str) -> SelectedModule:
        index, scope = group[0]
        local_previous = prior_modules.get(scope.name, {})
        candidate = prepared.get(scope.name)
        first = start + index
        stride = len(scopes)
        input_24v = bool(re.search(r"(?<![0-9])24\s*V(?![A-Za-z0-9])", scope.scope, re.IGNORECASE))
        module_context = {
            **plan_context, "assigned_module": plan_context["module_plan"][index],
            "approved_requirement_items": {identifier: required[identifier] for identifier in scope.requirement_ids},
            "owned_designators": sorted(ref for ref, owner in reserved.items() if owner == scope.name),
            "existing_designators": sorted(source_refs),
            "new_reference_numbers": {"first": first, "step": stride,
                                      "examples": list(range(first, first + 8 * stride, stride))},
            "previous_module": local_previous, "previous_module_parts": [
                prior_parts[ref] for ref in local_previous.get("component_refs", []) if ref in prior_parts
            ],
        }
        if scope.name in module_feedback:
            module_context["revision_feedback"] = module_feedback[scope.name]
        scope_notes = {code: notes for code, notes in PUBLISHED_PIN_GUIDANCE.items() if code in scope.scope}
        if scope_notes:
            module_context["manufacturer_pin_notes"] = (next(iter(scope_notes.values()))
                                                       if len(scope_notes) == 1 else scope_notes)

        def validate_refs(refs: list[str]) -> None:
            _new_designator_numbers(refs, reserved, scope, title)
            if layout_only and set(refs) != set(scope.source_refs):
                raise DesignError(f"{scope.name} 在仅调整版面时增删了器件")
            if missing := set(scope.fixed_new_refs) - set(refs):
                raise DesignError(f"{title} 缺少任务指定的固定位号：{'、'.join(sorted(missing))}")
            if scope.external_ports and not _connector_refs(refs):
                raise DesignError(f"{title} 缺少用于外部端口的实体连接器：{'、'.join(scope.external_ports)}")

        selection = candidate.selection if candidate else _select_module(calls, author, instructions + """

Step 2 of 3. Enrich only this module chapter. Use its owned designators for source, prior or explicitly fixed parts.
For other new designators, use the given numeric sequence with the correct KiCad prefix, such as R, C or U.
Do not take a designator from another chapter. If only adjusting layout, keep exactly the assigned source parts.
""", module_context, f"{key}-parts", f"{title} · 器件选型", validate_refs=validate_refs)
        if candidate:
            validate_refs([part.ref for part in selection.components])
        selection, renumbered = _assign_designators(selection, reserved, scope, first, stride, title)
        if renumbered:
            if candidate:
                raise DesignError(f"{title} 的工程章节位号必须使用本章分配序列")
            calls.notify(f"{title} · 分配新器件位号 · {'、'.join(f'{old}→{new}' for old, new in renumbered.items())}")
        imported_pins = {}
        if candidate:
            if materials is None and scope.name not in retained:
                raise DesignError(f"{title} 缺少用于核对工程章节的立创工程库")
            calls.notify(f"{title} · {'沿用并核对已完成章节' if scope.name in retained else '核对工程修订章节'}")
            problems = _power_pin_problems(candidate.wiring, selection.components, input_24v=input_24v)
            if materials is not None:
                imported_pins = {item.ref: imported_symbol_pins(import_selected_part(item, materials).symbol)
                                 for item in selection.components}
                expected = {(ref, pin["number"]) for ref, pins in imported_pins.items() for pin in pins}
                problems.extend(_pin_assignments(candidate.wiring, expected))
            for net in candidate.wiring.critical_connections:
                if net.name in allowed_shared and scope.name not in allowed_shared[net.name]:
                    problems.append(f"网络 {net.name} 不属于章节 {scope.name} 的跨模块接口")
            if problems and scope.name not in wiring_revisions:
                raise AgentError(f"{title} · 已保存章节的引脚校验失败，需修正该章节后继续：{'、'.join(problems)}")
            folder = calls.directory / "draft-parts"
            folder.mkdir(exist_ok=True)
            (folder / f"{key}-engineering.json").write_text(candidate.model_dump_json(indent=2), encoding="utf-8")
        elif materials is not None:
            selection, imported_pins = _verify_module_selection(calls, author, selection, materials, module_context,
                                                                key, title)
        return SelectedModule(selection, imported_pins, input_24v, candidate.wiring if candidate else None)

    module_batches = [
        (((index, scope),), f"module-{index + 1:02d}",
         f"起草步骤 2/3 · 方案章节 {index + 1}/{len(scopes)} · {scope.name}")
        for index, scope in enumerate(scopes)
    ]
    selected_modules = calls.run_batches(module_batches, select_module)
    parts = [item for chapter in selected_modules for item in chapter.selection.components]
    if materials is not None:
        parts = _complete_manufacturer_evidence(calls, author, parts, materials, refresh=source_feedback)
    parts_by_ref = {item.ref: item for item in parts}

    def write_module(group: Sequence[tuple[int, ModuleScope]], key: str, title: str
                     ) -> tuple[ModuleCircuit, list[ComponentSelection], list[ModuleWiring]]:
        index, scope = group[0]
        selected = selected_modules[index]
        selection, imported_pins = selected.selection, selected.pins
        refs = [part.ref for part in selection.components]
        components = [parts_by_ref[ref] for ref in refs]
        module = ModuleCircuit(name=scope.name, component_refs=refs, circuit=selection.circuit)
        pin_groups = list(batched(components, 6))
        local_source = {name: pins for name, pins in source_nets.items()
                        if any(pin["ref"] in refs for pin in pins)}
        existing_single_ends = {name: (pins[0]["ref"], pins[0]["pin"]) for name, pins in local_source.items()
                                if len(pins) == 1}
        known = {net.name: net.purpose for net in plan.shared_nets if module.name in net.modules}
        evidence = {item.lcsc_part: item.evidence.model_dump() for item in components if item.evidence is not None}
        shared_for_module = {name: sorted(owners) for name, owners in allowed_shared.items() if module.name in owners}
        wiring_context = {"framework": plan.summary, "assigned_module": module.model_dump(),
                          "assigned_requirements": {identifier: required[identifier] for identifier in scope.requirement_ids},
                          "external_ports": scope.external_ports, "layout_only": layout_only,
                          "module_part_designators": refs, "allowed_shared_nets": shared_for_module,
                          "source_nets_for_module": local_source}
        if module.name in module_feedback:
            wiring_context["revision_feedback"] = module_feedback[module.name]

        completed: list[ModuleWiring] = []

        def write_pins(parts: Sequence[ComponentSelection], part: str, label: str) -> ModuleWiring:
            local_refs = {component.ref for component in parts}
            sibling_refs = set(refs) - local_refs
            prompt = """
Develop the pin and network content for this module chapter. Use concise plain text in Chinese for notes.
Give external connector direction, current and voltage. Preserve source nets and NCs for layout-only runs.
Assign nets and intentional
no-connects only for the physical pins of the assigned parts. Each owned pin can appear once.
For nets spanning batches use the existing name and list only endpoints in this batch. For nets spanning
chapters use the exact shared net name. Keep existing names and connections outside the edit scope.
Include controller and external interface annotations only for the assigned parts. Treat other chapters'
parts as read-only. The program joins a local one-pin fragment of a shared net to its other endpoints.
Use the supplied part and manufacturer evidence, with no general catalog or web research in this pass.
If that evidence cannot resolve a specific physical pin, request only its ref, pin and exact technical
question in missing_evidence. Put each owned external port on the exact listed net and annotate its connector pin.
"""
            pin_context = {**wiring_context, "known_nets": dict(known),
                           "assigned_parts": [component.model_dump(exclude={"evidence"}) for component in parts],
                           "manufacturer_evidence": {code: evidence[code] for code in
                                                     dict.fromkeys(item.lcsc_part for item in parts) if code in evidence}}
            established: dict[str, dict] = {}
            for prior in completed:
                for net in prior.critical_connections:
                    row = established.setdefault(net.name, {"purpose": net.purpose, "endpoints": [],
                                                            "endpoint_count": 0})
                    row["endpoints"].extend(f"{pin.ref}.{pin.pin}" for pin in net.endpoints)
                    row["endpoint_count"] += len(net.endpoints)
            if established:
                prompt += ("Reuse the established_chapter_nets names for every conductor that already exists in this "
                           "chapter, including its power rails; never create a second name for the same electrical "
                           "node.\n")
                pin_context["established_chapter_nets"] = {
                    name: {"purpose": row["purpose"],
                           "endpoints": list(dict.fromkeys(row["endpoints"]))[:8],
                           "endpoint_count": row["endpoint_count"]}
                    for name, row in established.items()
                }
            expected_pins = set()
            if imported_pins:
                pinout = {component.ref: imported_pins[component.ref] for component in parts}
                pin_context["imported_symbol_pins"] = pinout
                expected_pins = {(ref, pin["number"]) for ref, pins in pinout.items() for pin in pins}
                prompt += ("Use imported_symbol_pins as the exact available physical pin numbers. Each distinct "
                           "(ref, number) must appear in one net or on the intentional NC list. Verify electrical "
                           "function and whether a pin may be left open against the manufacturer source.\n")
            lookup_pins = expected_pins or {(pin["ref"], pin["pin"]) for pins in local_source.values()
                                            for pin in pins if pin["ref"] in local_refs}
            notes = {component.lcsc_part: PUBLISHED_PIN_GUIDANCE[component.lcsc_part] for component in parts
                     if component.lcsc_part in PUBLISHED_PIN_GUIDANCE}
            if notes:
                pin_context["manufacturer_pin_notes"] = next(iter(notes.values())) if len(notes) == 1 else notes
            def keep_owned(wiring: ModuleWiring) -> ModuleWiring:
                wiring, ignored = _without_sibling_pins(wiring, sibling_refs)
                if ignored:
                    calls.notify(f"{label} · 由所属分段处理器件 {'、'.join(sorted(ignored))}")
                return wiring

            def wiring_problems(wiring: ModuleWiring) -> list[str]:
                problems = (_pin_assignments(wiring, expected_pins) +
                            _power_pin_problems(wiring, parts, input_24v=selected.input_24v)) if expected_pins else []
                problems.extend(f"网络 {net.name} 不属于章节 {module.name} 的跨模块接口"
                                for net in wiring.critical_connections
                                if net.name in allowed_shared and module.name not in allowed_shared[net.name])
                return problems

            def validate_references(wiring: ModuleWiring) -> None:
                used = {pin.ref for net in wiring.critical_connections for pin in net.endpoints}
                used.update(pin.ref for pin in [*wiring.intentional_no_connects, *wiring.controller_pins, *wiring.interface_pins])
                if used - set(refs):
                    raise DesignError(f"{label} 引用了本批未分配的器件位号：{'、'.join(sorted(used - set(refs)))}")

            def validate_repair(wiring: ModuleWiring) -> None:
                validate_references(wiring)
                local, _ = _without_sibling_pins(wiring, sibling_refs)
                if problems := wiring_problems(local):
                    raise DesignError(f"{label}：{'；'.join(problems)}")

            draft = calls.call(local_wiring, WiringDraft, "draft", prompt, pin_context, part=part, title=label,
                               validate=validate_references)
            requests = {}
            skipped = set()
            for request in draft.missing_evidence:
                endpoint = (request.ref, request.pin)
                if endpoint in lookup_pins:
                    requests.setdefault(endpoint, request)
                else:
                    skipped.add(f"{request.ref}.{request.pin}")
            if skipped:
                calls.notify(f"{label} · 跳过不属于当前分段物理引脚的补查 {'、'.join(sorted(skipped))}")
            if requests:
                requested = [request.model_dump() for request in requests.values()]
                calls.notify(f"{label} · 补查物理引脚 {'、'.join(f'{ref}.{pin}' for ref, pin in requests)}")
                try:
                    draft = calls.call(targeted_research, WiringDraft, "draft", """
Resolve only the listed physical pin questions using the selected exact orderable part's supplied manufacturer
document. Open that document first. If it does not answer the question, query only that exact model and pin
function at the manufacturer. Keep all unrelated assignments. Return the completed wiring for this batch after
checking every assigned physical pin. Keep connector annotations and the approved net names.
""", {**pin_context, "pin_questions": requested,
       "previous_wiring": draft.model_dump(exclude={"missing_evidence"})}, part=f"{part}-pin-evidence", title=f"{label} · 定向查询",
                                   validate=validate_repair)
                except DesignError as error:
                    # Keep the pin-complete draft and let the coverage repair below handle the leftovers
                    # instead of spending a whole document round on one incomplete research reply.
                    calls.notify(f"{label} · 定向查询未通过校验，转入修正引脚覆盖 · {error}")
            result = keep_owned(draft)
            problems = wiring_problems(result)
            for attempt in range(1, 3):
                if not problems:
                    break
                calls.notify(f"{label} · 修正引脚覆盖" + (f" · 第 {attempt} 次" if attempt > 1 else "") +
                             f" · {'；'.join(problems)}")
                try:
                    result = keep_owned(calls.call(
                        local_wiring, WiringDraft, "draft", prompt +
                        "Correct the listed pin assignments using the supplied evidence and keep other verified connections.\n",
                        {**pin_context, "pin_issues": problems, "previous_wiring": result.model_dump(mode="json")},
                        part=f"{part}-repair" if attempt == 1 else f"{part}-repair-{attempt}",
                        title=f"{label} · 修正引脚覆盖", validate=validate_repair,
                    ))
                except DesignError as error:
                    if attempt == 2:
                        raise
                    problems = [*problems, f"上一次回复未通过校验：{error}"]
                    continue
                problems = wiring_problems(result)
            for net in result.critical_connections:
                known.setdefault(net.name, net.purpose)
            completed.append(result)
            return result

        if selected.prepared_wiring is not None:
            wiring = [selected.prepared_wiring]
        else:
            wiring = [batch for j, parts in enumerate(pin_groups, 1) for batch in calls.subdivide(
                parts, f"{key}-pins-{j:02d}", f"{title} · 引脚与网络 {j}/{len(pin_groups)}", write_pins
            )]
        required_shared = list(shared_for_module) if materials is not None else []
        strict_endpoints = materials is not None
        two_pin_refs = [ref for ref, pins in imported_pins.items() if len(pins) == 2]
        problems = _chapter_wiring_problems(scope, components, wiring, allowed_shared,
                                               existing_single_ends=existing_single_ends,
                                               require_connected=materials is not None,
                                               require_endpoints=strict_endpoints,
                                               required_shared=required_shared,
                                               two_pin_refs=two_pin_refs)
        if problems or scope.name in wiring_revisions:
            if problems:
                calls.notify(f"{title} · 章节连线校验 · {'；'.join(problems)}")
            repair_prepared = selected.prepared_wiring is not None and scope.name not in wiring_revisions
            repair_context = {}
            repair_instructions = ""
            if repair_prepared:
                calls.notify(f"{title} · 局部修补已保存章节 · 保留器件选型和未受影响的连接")
                repair_context["shared_interface_contracts"] = [
                    net.model_dump(mode="json") for net in plan.shared_nets if net.name in required_shared
                ]
                repair_instructions = """
The saved chapter conflicts with the approved shared interface contracts. Preserve its existing parts and
correct only the conflicting connections. A pin marked NC can be moved onto a required shared net when the
manufacturer evidence supports it. Return the complete chapter circuit prose in circuit, updating any
claims contradicted by the patch and preserving its unrelated design details. Do not change the framework.
"""
            expected = {(ref, pin["number"]) for ref, pins in imported_pins.items() for pin in pins}

            def validate_chapter(patch: ModuleWiring) -> None:
                repaired = _apply_wiring_patch(wiring, patch)
                violations = _chapter_wiring_problems(scope, components, [repaired], allowed_shared,
                                                      existing_single_ends=existing_single_ends,
                                                      require_connected=materials is not None,
                                                      require_endpoints=strict_endpoints,
                                                      required_shared=required_shared,
                                                      two_pin_refs=two_pin_refs)
                foreign = {pin.ref for net in repaired.critical_connections for pin in net.endpoints} - set(refs)
                foreign.update(pin.ref for pin in [*repaired.intentional_no_connects, *repaired.controller_pins,
                                                   *repaired.interface_pins] if pin.ref not in refs)
                if foreign:
                    violations.append(f"引用未分配器件 {'、'.join(sorted(foreign))}")
                violations.extend(f"网络 {net.name} 不属于章节 {scope.name} 的跨模块接口"
                                  for net in repaired.critical_connections
                                  if net.name in allowed_shared and scope.name not in allowed_shared[net.name])
                if expected:
                    violations.extend(_pin_assignments(repaired, expected))
                    violations.extend(_power_pin_problems(repaired, components, input_24v=selected.input_24v))
                if violations:
                    raise DesignError(f"{title}：{'；'.join(violations)}")

            patch = None
            for attempt in range(1, 4):
                calls.notify(f"{title} · 修正章节网络" + (f" · 第 {attempt} 次" if attempt > 1 else "") +
                             f" · {'；'.join(problems)}")
                try:
                    patch = calls.call(local_wiring, PreparedChapterRepair if repair_prepared else WiringDraft, "draft", """
Correct the reported wiring issues and physical-pin review findings in this chapter. Return a patch containing only the
physical pins whose assignment must change and any interface/controller annotations for those pins. The program
will replace old assignments for output pins and keep all other assignments. To correct one annotation, include
only that annotation. Every listed one-pin net must join the exact net name of the same conductor already defined
in another batch, or a declared shared net; justifying a one-pin net does not resolve it, and two names for one
conductor are always wrong. Use the approved external port names, exact physical pin numbers and supplied
manufacturer evidence only. Give every listed pin or net exactly one assignment; do not list the same physical
pin in two nets. Connect decoupling pins to the approved shared rail nets instead of per-part nets.
""" + repair_instructions, {**wiring_context, **repair_context,
       "chapter_issues": problems, "imported_symbol_pins": imported_pins,
       "assigned_parts": [item.model_dump(exclude={"evidence"}) for item in components],
       "manufacturer_evidence": evidence, "existing_batches": [batch.model_dump() for batch in wiring]},
                                   part=f"{key}-connections-repair" if attempt == 1 else f"{key}-connections-repair-{attempt}",
                                   title=f"{title} · 修正章节网络", validate=validate_chapter)
                    wiring = [_apply_wiring_patch(wiring, patch)]
                    if isinstance(patch, PreparedChapterRepair):
                        module = module.model_copy(update={"circuit": patch.circuit})
                    break
                except AgentError:
                    raise
                except DesignError as error:
                    if attempt == 3:
                        if selected.prepared_wiring is not None:
                            raise AgentError(f"{title} · 局部接线修补仍未通过，可从本轮继续：{error}") from error
                        raise
                    problems = [*problems, f"上一次修复未通过校验：{error}"]
        return module, components, wiring

    chapters = calls.run_batches(module_batches, write_module)

    modules = [module for module, _, _ in chapters]
    components = [component for _, parts, _ in chapters for component in parts]
    wiring: dict[str, CriticalConnection] = {}
    wired_by: dict[str, set[str]] = {}
    no_connects = []
    controllers = []
    interfaces = []
    for module, _, batches in chapters:
        for pins in batches:
            no_connects.extend(pins.intentional_no_connects)
            controllers.extend(pins.controller_pins)
            interfaces.extend(pins.interface_pins)
            for net in pins.critical_connections:
                participants = wired_by.setdefault(net.name, set())
                participants.add(module.name)
                if len(participants) > 1 and net.name not in allowed_shared:
                    raise DesignError(f"网络 {net.name} 在多个章节中重复且未声明为共享网络")
                if earlier := wiring.get(net.name):
                    net = earlier.model_copy(update={"endpoints": [*earlier.endpoints, *net.endpoints],
                                                     "single_endpoint_reason": None})
                wiring[net.name] = net

    for net, expected in shared_nets.items():
        if wired_by.get(net) != expected:
            missing = sorted(expected - wired_by.get(net, set()))
            detail = f"（缺少 {'、'.join(missing)}）" if missing else ""
            raise DesignError(f"跨模块网络 {net} 缺少已声明模块的实际端点{detail}")
    def cover_rows(group: Sequence[str], key: str, title: str) -> CoverageBatch:
        coverage_context = {**board, "framework": plan.summary,
                            "implemented_modules": [module.model_dump() for module in modules],
                            "critical_connections": [net.model_dump(mode="json") for net in wiring.values()],
                            "intentional_no_connects": [pin.model_dump(mode="json") for pin in no_connects],
                            "controller_pins": [pin.model_dump(mode="json") for pin in controllers],
                            "interface_pins": [pin.model_dump(mode="json") for pin in interfaces],
                            "registered_parts": _component_registry(components)}
        local_feedback = {identifier: coverage_feedback[f"coverage:{identifier}"] for identifier in group
                          if f"coverage:{identifier}" in coverage_feedback}
        if local_feedback:
            coverage_context["revision_feedback"] = local_feedback
        result = calls.call(author, CoverageBatch, "draft", instructions + """

Step 2 of 3. Draft the assigned requirement-coverage rows. Output every assigned requirement exactly once
with a concrete implementation and verification backed by the completed modules. Mark genuinely out-of-scope
requirements not_applicable and unresolved ones blocked. Do not propose new circuits.
Judge each row against the approved design and recorded critical_connections, not the current source netlist;
the drawing stage implements the planned wiring later. registered_parts is the confirmed part registry with
LCSC ordering codes, order codes, packages and manufacturer evidence; when it records complete registration,
material-identity and procurement requirements are addressed. Cross-check module prose part claims against
registered_parts and state the confirmed orders as recorded there. Do not mark a requirement blocked merely
because the existing schematic still needs the planned edits.
""", {**coverage_context, "assigned_requirements": {identifier: required[identifier] for identifier in group}},
                            part=key, title=title, reuse_previous=True)
        counts = Counter(item.requirement_id for item in result.coverage)
        rows = {item.requirement_id: item for item in result.coverage if counts[item.requirement_id] == 1}
        for identifier in group:
            if identifier in rows:
                continue
            related = {scope.name for scope in scopes if identifier in scope.requirement_ids}
            row_context = {**coverage_context, "implemented_modules": [module.model_dump() for module in modules
                                                                       if not related or module.name in related]}
            rows[identifier] = _write_coverage_row(calls, inline, instructions, row_context, identifier,
                                                   required[identifier], f"{key}-{identifier.lower()}",
                                                   f"{title} · 补写 {identifier}")
        return CoverageBatch(coverage=[rows[identifier] for identifier in group])

    coverage = {}
    if retained:
        affected = {identifier for scope in scopes if scope.name in module_feedback for identifier in scope.requirement_ids}
        affected.update(key.split(":", 1)[1] for key in coverage_feedback)
        for row in old.coverage:
            if (row.requirement_id in required and row.requirement_id not in affected
                    and set(row.module_names) <= retained.keys()):
                coverage[row.requirement_id] = row
    groups = list(batched((identifier for identifier in required if identifier not in coverage), 7))
    results = calls.run_batches([
        (group, f"coverage-{i:02d}", f"起草步骤 2/3 · 需求覆盖分段 {i}/{len(groups)}")
        for i, group in enumerate(groups, 1)
    ], cover_rows)
    coverage.update((item.requirement_id, item) for result in results for item in result.coverage)

    sections = {"components": components, "modules": modules, "critical_connections": list(wiring.values()),
                "intentional_no_connects": no_connects, "controller_pins": controllers, "interface_pins": interfaces,
                "coverage": [coverage[identifier] for identifier in required]}
    synthesis = write_summary(plan, modules, components, list(wiring.values()), no_connects, controllers,
                              interfaces, coverage, feedback, "起草步骤 3/3 · 汇总全部方案章节")

    try:
        return ProposalDraft.model_validate({**synthesis.model_dump(mode="json"), **sections})
    except ValidationError as error:
        details = "；".join(item["msg"] for item in error.errors(include_input=False, include_url=False))
        raise DesignError(f"章节汇总后的方案结构无效：{details}") from error
