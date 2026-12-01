from collections import Counter
import re
from typing import Callable, Literal

from pydantic import Field

from .design_plan import DesignProposal, PlanRecord, Text
from .document_review import RequirementItem, RequirementsDraft
from .materials import MaterialLibrary
from .schematic_analysis import CircuitAnalysis
from .spec import DesignError
from .word_template import WordSection, WordTable


REQUIREMENTS_OUTLINE = """
概述（本文档的写作目的及意义、需求概述），设计需求（功能、性能、结构、其它需求）。
其它需求包含环境适应性、可靠性、电磁兼容性、可测试性、可制造性、可维护性、安全性和成本。
性能表必须包括任务需要的供电条件。逐项给出目标值或边界、验证方法和判定标准。
对环境适应性明确工作条件与已知限制。确实阻止当前范围完成的缺失输入列为待确认，并写明影响。
只有确实超出交付范围的条目可标为不适用。不得从示例或器件经验推测产品要求。
"""
REQUIREMENTS_INSTRUCTIONS = """
Draft the circuit board design requirements from the original task and the specified board constraints.
Write in Chinese, using plain text fields. Put the purpose and scope in the overview sections and record
verifiable requirements in items. Include the project deliverables and engineering acceptance criteria.
Distinguish user facts, workflow defaults, explicitly selected assumptions and open questions. Never present
an assumption as a user specification. Preserve explicit timing semantics: parallel or synchronous sampling
requires a common acquisition event with a verifiable inter-channel timing bound. Serial readout after capture
is compatible with this requirement. Distinguish required board-level interfaces from peripherals built into
the named controller. Only assert the latter when supported by manufacturer data for the specified family or
variant. Allow external circuits to meet the board-level requirements where appropriate. Keep the channel
count, gain states, reset state and interface behavior consistent with the other chapters and shared framework.
Specify what the board must do and how to verify it. Keep exact component selections, pin assignments,
internal rails, protection circuits and gain-network topology in the design proposal unless explicitly fixed
by the task. When no value is specified, select the minimum set of defensible board-level assumptions needed
for acceptance. Give a concise measurable limit and test for each requirement. Avoid duplicating limits from
other rows or turning illustrative component data, topology or unverified electrical ratings into acceptance criteria.
Do not silently expand scope or write files. Supply an unnumbered
name for every item; the program assigns REQ numbers. For each performance item, supply a short functional
object in function, such as 供电, 输入量程, 精度 or 采样, and a specific parameter in name.
Leave specialized engineering-bound fields empty unless the workflow marks them as required.
If revision_feedback is supplied, address it within the drafting step and assigned scope. V04 template outline:
""" + REQUIREMENTS_OUTLINE
REQUIREMENTS_CRITERIA = """
Check that every requested function and constraint is covered, each requirement is unambiguous and verifiable,
and power, mechanical and environmental conditions are addressed at the level needed for the specific task.
Flag assumed or contradictory requirements, invented specifications and material gaps that would prevent
safe and correct design. Check that proposed sampling timing preserves requested parallel acquisition and that
interface counts do not depend on unverified integrated peripherals. An explicit open question can remain only
if it leaves the current scope verifiable. Check technical claims used to justify acceptance limits, including
part-specific timing values, against the supplied source evidence. Keep a follow-up check for the proposal when
the board-level obligation and its acceptance test are definite. A specified verification procedure is sufficient
at the requirements stage for selecting exact part models and pin assignments later.
Assess adequacy against this outline:
""" + REQUIREMENTS_OUTLINE

PROPOSAL_OUTLINE = """
设计概述，详细设计（电路板功能框图、电源框图和时序及原理、接地、功能模块和选型、
PCB LAYOUT、环境适应性及其它设计），附录（芯片及连接器管脚、需求对应与验证）。
功能框图和电源框图用带方向的模块关系（例如「电源输入 → 稳压 → 负载」）表达。
每个模块写明拓扑、关键计算、接口及适用的制造商资料。必要时说明布局或机械的待确认条件。
管脚和关键网络用位号加实体管脚号，交代外部接口的方向、电压和电流，未知参数须明确待确认。
"""
PROPOSAL_INSTRUCTIONS = """
Write the Word proposal fields in Chinese. Fill coverage once per approved REQ identifier
with how the design addresses it, which actual module names implement it and how it will be verified.
An addressed requirement has a concrete design and a planned verification procedure. It does not mean
the test has already passed. Mark genuinely out-of-scope requirements not_applicable and explain why;
mark unresolved requirements blocked and state the missing evidence or work. For a new design, map
each functional requirement to at least one actual implementation module. Include electrical interfaces
in interface_pins and MCU/FPGA assignments when applicable in controller_pins. Use plain text.
Relate ancillary_design to the approved requirements.
Complete the verification items in approved_requirement_overview.proposal_checks. Where applicable, describe
the supporting calculation, manufacturer's evidence or selected pin mapping in the relevant module and coverage.
If revision_feedback is supplied, address it within the drafting step and assigned scope. V04 template outline:
""" + PROPOSAL_OUTLINE
PROPOSAL_CRITERIA = """
This gate authorizes drawing the preliminary schematic. Judge each issue against the ORIGINAL user task,
the approved requirements, and whether the physical schematic can be drawn correctly from the proposal.
Put an issue in findings only when evidence shows a material risk to an original requirement, a major
electrical error, or ambiguity that prevents correct drawing. Wrong physical pins, broken essential nets,
unverified mandatory part identity/footprint, and a credible operating-limit or safety violation are blockers.
Use reservations for limited-impact details such as redundant prose, incomplete supporting calculations
where adequate operating margin is established, or measurements that require a later prototype. For each
reservation state the specific issue, intended follow-up and why it has little impact on the original
requirements and preliminary drawing. Use the actual structured pin and net records to resolve harmless
abbreviation or omitted duplicate detail in prose. Do not assume acceptable margin if the available evidence
suggests a real violation. Do not require the text to repeat a correct pin table or net list in every section.
An author-marked unresolved coverage row needs an independent disposition based on the same criteria.
The schematic review, material verification and ERC remain mandatory downstream.

Compare the proposal against the original task, approved requirements, source netlist when present and the
actual imported part data shown in the selection table. Use public web tools to independently check
the claimed manufacturer source, orderable identity, exact package and pinout for every part. Verify
numeric body dimensions and recommended land patterns only where the footprint is footprint-critical:
integrated circuits, connectors, crystals, transformers, power magnetics and modules, and any part whose
stated footprint differs from its series package. For catalogue passives with a standard package, the
manufacturer series datasheet plus the recorded package, value and voltage rating is sufficient evidence;
do not demand per-row body dimensions or land numbers for every passive. An imported
model alone does not verify those facts. For a distributor-hosted datasheet PDF, verify the manufacturer
and the covered ordering series in the document. Check complete REQ coverage, appropriate applicability decisions,
feasible topology, calculations, power/ground, layout constraints and a measurable
verification plan. Check that the drawing agent can implement the specified networks and that unrelated
existing circuitry is preserved. Check that the proposal completes the follow-up verification from the approved
requirements. Findings must cite the relevant requirement, section, part or pin.
Assess adequacy against this outline:
""" + PROPOSAL_OUTLINE


class RequirementCoverage(PlanRecord):
    requirement_id: Text
    design: Text
    verification: Text
    status: Literal["addressed", "not_applicable", "blocked"] = "addressed"
    module_names: list[Text] = Field(default_factory=list)


class InterfacePin(PlanRecord):
    ref: Text
    pin: Text
    signal: Text
    direction: Text
    current: Text
    voltage: Text


class ControllerPin(PlanRecord):
    ref: Text
    pin: Text
    name: Text
    signal: Text
    purpose: Text
    direction: Text


class AncillaryDesign(PlanRecord):
    reliability: Text
    emc: Text
    testability: Text
    manufacturability: Text
    maintainability: Text
    safety: Text
    cost: Text


class ProposalOverview(PlanRecord):
    summary: Text = Field(max_length=300)
    block_diagram: list[Text] = Field(min_length=1)
    power_tree: list[Text] = Field(min_length=1)
    power_sequence: Text
    power_circuit: Text
    grounding: Text
    pcb_layout: Text
    environment: Text
    ancillary_design: AncillaryDesign


class ProposalDraft(DesignProposal, ProposalOverview):
    controller_pins: list[ControllerPin]
    interface_pins: list[InterfacePin]
    coverage: list[RequirementCoverage] = Field(min_length=1)


def validate_proposal_completeness(draft: ProposalDraft, analysis: CircuitAnalysis,
                                   requirements: dict[str, RequirementItem], *,
                                   new_design: bool, layout_only: bool, assess_coverage_in_review: bool = False) -> None:
    coverage_ids = [item.requirement_id for item in draft.coverage]
    if len(coverage_ids) != len(requirements) or set(coverage_ids) != requirements.keys():
        raise DesignError("设计方案必须逐项且唯一对应全部需求编号")
    module_names = {module.name for module in draft.modules}
    problems = []
    for item in draft.coverage:
        if item.status == "blocked" and not assess_coverage_in_review:
            problems.append(f"{item.requirement_id} 未落实：{item.design}")
        if unknown := set(item.module_names) - module_names:
            problems.append(f"{item.requirement_id} 引用了未定义模块：{'、'.join(sorted(unknown))}")
        requirement = requirements[item.requirement_id]
        if (new_design and requirement.category == "功能需求" and
                (not item.module_names or item.status == "not_applicable"
                 or (item.status == "blocked" and not assess_coverage_in_review))):
            problems.append(f"{item.requirement_id} {requirement.name} 缺少实际实施模块")

    if layout_only:
        prior_nc = {(pin.ref, pin.pin) for pin in analysis.source_no_connects}
        if added := {(pin.ref, pin.pin) for pin in draft.intentional_no_connects} - prior_nc:
            pins = '、'.join(f"{ref}.{pin}" for ref, pin in sorted(added))
            problems.append(f"仅改版面时不能新增 NC 标注：{pins}")
    else:
        problems.extend(_part_completeness(draft, analysis, new_design=new_design))
    if problems:
        raise DesignError("设计方案缺少可落实内容：" + "；".join(problems))


ISOLATED_PART = " 没有任何连接至另一实体器件的网络"


def _part_completeness(draft: ProposalDraft, analysis: CircuitAnalysis, *, new_design: bool) -> list[str]:
    source_parts = {part.ref: part for part in analysis.source_components}
    managed_parts = {}
    for part in draft.components:
        original = source_parts.get(part.ref)
        if (new_design or original is None or original.value != part.value
                or (original.lcsc_part and original.lcsc_part != part.lcsc_part)
                or (original.mpn and original.mpn.casefold() != part.part.casefold())):
            managed_parts[part.ref] = part

    problems = [f"{part.ref}/{part.lcsc_part} 缺少厂家资料、具体封装及核对位置"
                for part in managed_parts.values() if part.evidence is None]
    for net in draft.critical_connections:
        if (len(net.endpoints) == 1 and net.endpoints[0].ref in managed_parts and not net.single_endpoint_reason):
            pin = net.endpoints[0]
            problems.append(f"{net.name} 仅连接 {pin.ref}.{pin.pin}，必须提供实际连接或说明保留单端点的依据")
    two_pin = {part.ref for part in analysis.components if len(part.pins) == 2}
    for net in draft.critical_connections:
        for ref, count in Counter(pin.ref for pin in net.endpoints).items():
            if count > 1 and ref in two_pin:
                problems.append(f"{ref} 的两个引脚同在网络 {net.name}，串联器件被旁路")

    pins_by_net: dict[tuple[str, str], set[str]] = {}
    missing_pins = set()
    for part in analysis.components:
        for pin in part.pins:
            if pin.no_connect:
                continue
            if pin.planned_net:
                pins_by_net.setdefault(("planned", pin.planned_net), set()).add(part.ref)
            elif pin.existing_net:
                pins_by_net.setdefault(("existing", pin.existing_net), set()).add(part.ref)
            elif part.ref in managed_parts:
                missing_pins.add((part.ref, pin.number))
    if missing_pins:
        pins = '、'.join(f"{ref}.{pin}" for ref, pin in sorted(missing_pins))
        problems.append(f"以下引脚缺少逐针连接或明确的 NC 依据：{pins}")
    joined_refs = {ref for refs in pins_by_net.values() if len(refs) > 1 for ref in refs}
    for ref in sorted(managed_parts.keys() - joined_refs):
        problems.append(ref + ISOLATED_PART)
    return problems


def requirement_sections(draft: RequirementsDraft, fields: dict[str, str]) -> list[WordSection]:
    items = draft.numbered_items()
    follow_up = [*draft.open_questions, *(f"设计方案须核验 {check}" for check in draft.proposal_checks)]

    def rows(category: str):
        return [(identifier, item.name, item.target, item.verification)
                for identifier, item in items if item.category == category]

    def items_as_text(category: str) -> tuple[str, ...]:
        return tuple(f"{identifier} {name}｜{target}\n验收方法及判定标准：{verification}"
                     for identifier, name, target, verification in rows(category)) or ("本次输入未指定。",)

    performance = WordTable(2, "表3-1 电路板性能需求",
                            ("编号", "功能", "参数项", "参数及限值", "验收方法及判定标准"),
                             [(identifier, item.function or item.name, item.name, item.target, item.verification)
                              for identifier, item in items if item.category == "性能需求"],
                            (12, 10, 17, 26, 35))
    environment = WordTable(3, "表3-2 环境适应性", ("项目", "环境条件及验收"),
                            [(f"{identifier} {name}", f"{target} 验收方法及判定标准：{verification}")
                             for identifier, name, target, verification in rows("环境适应性需求")]
                            or [("环境条件", "待确认")], (28, 72))
    ancillary = ("可靠性需求", "电磁兼容性需求", "可测试性需求", "可制造性需求", "可维护性需求", "安全性需求", "成本需求")
    return [
        WordSection("概述", 1),
        WordSection("本文档的写作目的及意义", 2, (draft.purpose,)),
        WordSection("需求概述", 2, (draft.overview, "交付范围：" + fields["scope"],
                                      "输入：" + fields["source_schematic"], "工程约束", fields["board_constraints"])),
        WordSection("设计需求", 1),
        WordSection("功能需求", 2, items_as_text("功能需求")),
        WordSection("性能需求", 2, (performance,)),
        WordSection("结构需求", 2, items_as_text("结构需求")),
        WordSection("其它需求", 2),
        WordSection("环境适应性需求", 3, (environment,)),
        *(WordSection(category, 3, items_as_text(category)) for category in ancillary),
        WordSection("工程验收与待确认事项", 2, (fields["acceptance"],
                                                   *(follow_up or ["当前无待确认事项。"]))),
    ]


def proposal_sections(draft: ProposalDraft, project: str, materials: MaterialLibrary) -> list[WordSection]:
    components = []
    for component in draft.components:
        part = materials.parts[component.lcsc_part]
        reason = component.reason
        if evidence := component.evidence:
            reason += (f"\n厂家资料 {evidence.datasheet_url}\n订货封装 {evidence.package}\n"
                       f"参数 {evidence.ratings_reference}\n管脚 {evidence.pinout_reference}\n"
                       f"机械尺寸 {evidence.package_reference}")
        components.append((component.ref, part.mpn, part.code, component.value, part.footprint_id, reason))
    nets = [f"{net.name}｜" + "、".join(f"{pin.ref}.{pin.pin}" for pin in net.endpoints) + f"｜{net.purpose}"
            + (f"｜单端点依据 {net.single_endpoint_reason}" if net.single_endpoint_reason else "")
            for net in draft.critical_connections]
    nets.extend(f"{pin.ref}.{pin.pin}｜NC｜{pin.reason}" for pin in draft.intentional_no_connects)
    interfaces = [
        (str(number), pin.ref, next((part.part for part in draft.components if part.ref == pin.ref), ""),
         pin.pin, pin.signal, pin.direction, pin.current, pin.voltage)
        for number, pin in enumerate(draft.interface_pins, 1)
    ]
    controllers = [
        (pin.ref, pin.pin, pin.name, pin.signal, pin.purpose, pin.direction, "")
        for pin in draft.controller_pins
    ]
    other = draft.ancillary_design
    coverage_status = {"addressed": "已有设计", "not_applicable": "超出范围", "blocked": "尚未落实"}
    coverage = []
    for item in draft.coverage:
        modules = f"｜{'、'.join(item.module_names)}" if item.module_names else ""
        coverage.append(f"{item.requirement_id}｜{coverage_status[item.status]}{modules}\n"
                        f"{item.design}\n计划验证方法 {item.verification}")
    return [
        WordSection("设计概述", 1, (draft.summary,)),
        WordSection("本文档的写作目的及意义", 2, (f"依据《{project}电路板设计需求》确定电路实现和验证方法。",)),
        WordSection("详细设计", 1),
        WordSection("电路板功能框图", 2, tuple(draft.block_diagram)),
        WordSection("电源设计", 2),
        WordSection("电源框图", 3, tuple(draft.power_tree)),
        WordSection("电源时序", 3, (draft.power_sequence,)),
        WordSection("电源原理图", 3, (draft.power_circuit,)),
        WordSection("接地设计", 2, (draft.grounding,)),
        WordSection("功能模块设计", 2, (
            WordTable(3, "表3-1 元器件选型", ("位号", "型号", "立创料号", "原理图值", "封装", "选型依据"),
                      components, (8, 17, 11, 12, 17, 35)),
        )),
        *(WordSection(module.name, 3, ("位号：" + "、".join(module.component_refs), module.circuit))
          for module in draft.modules),
        WordSection("PCB LAYOUT设计", 2, (draft.pcb_layout,)),
        WordSection("其它设计", 2),
        WordSection("环境适应性需求", 3, (draft.environment,)),
        WordSection("可靠性设计", 3, (other.reliability,)),
        WordSection("电磁兼容性设计", 3, (other.emc,)),
        WordSection("可测试性", 3, (other.testability,)),
        WordSection("可制造性", 3, (other.manufacturability,)),
        WordSection("可维护性", 3, (other.maintainability,)),
        WordSection("安全性", 3, (other.safety,)),
        WordSection("成本分析", 3, (other.cost,)),
        WordSection("附录", 1),
        WordSection("MCU/FPGA管脚定义", 2, (
            WordTable(11, "MCU/FPGA管脚定义", ("位号", "管脚号", "管脚名", "网络名", "功用描述", "输入输出", "备注"),
                      controllers),
        ) if controllers else ("本次方案无 MCU 或 FPGA。",)),
        WordSection("管脚定义与关键网络", 2, tuple(nets)),
        WordSection("连接器定义", 2, (
            WordTable(13, "表4-1 外部接口管脚定义",
                      ("序号", "位号", "型号", "管脚", "管脚定义", "输入输出", "电流", "电压"), interfaces),
        ) if interfaces else ("本次方案无独立的外部接口定义。",)),
        WordSection("需求对应与验证", 2, tuple(coverage)),
    ]


def proposal_review_dependencies(draft: ProposalDraft) -> Callable[[str], dict]:
    parts = {part.ref: part.model_dump(mode="json") for part in draft.components}
    nets = {net.name: net.model_dump(mode="json") for net in draft.critical_connections}
    modules = {module.name: module.model_dump(mode="json") for module in draft.modules}
    rows = {row.requirement_id: row.model_dump(mode="json") for row in draft.coverage}
    pin_rows = {}
    for pin in [*draft.controller_pins, *draft.interface_pins, *draft.intentional_no_connects]:
        pin_rows.setdefault((pin.ref, pin.pin), []).append(pin.model_dump(mode="json"))
    connected = {}
    for net in draft.critical_connections:
        for pin in net.endpoints:
            connected.setdefault(pin.ref, set()).add(net.name)
    token_pattern = re.compile(r"[A-Za-z0-9_+.-]+")

    def dependencies(excerpt: str) -> dict:
        heading = excerpt.split("\n", 1)[0]
        tokens = set(token_pattern.findall(excerpt))
        refs = {token.partition(".")[0] for token in tokens} & parts.keys()
        if heading == "功能模块设计 · 表3-1 元器件选型":
            # Part provenance and the CAD identity are local to the ordered part.
            return {"related_parts": [parts[ref] for ref in sorted(refs)]}
        selected_modules = {name for name in modules if name in excerpt}
        selected_rows = tokens & rows.keys()
        for key in selected_rows:
            selected_modules.update(rows[key]["module_names"])
        for name in selected_modules & modules.keys():
            refs.update(modules[name]["component_refs"])
        pin_refs = refs.copy()
        selected_nets = {name for token in tokens for name in (token, token.rstrip(".")) if name in nets}
        if heading != "管脚定义与关键网络" or not selected_nets:
            for ref in refs:
                selected_nets.update(connected.get(ref, ()))
        endpoints = {(pin["ref"], pin["pin"]) for name in selected_nets for pin in nets[name]["endpoints"]}
        refs.update(ref for ref, _ in endpoints)
        return {
            "related_parts": [parts[ref] for ref in sorted(refs & parts.keys())],
            "related_nets": [nets[name] for name in sorted(selected_nets)],
            "related_modules": [modules[name] for name in sorted(selected_modules & modules.keys())],
            "related_coverage": [rows[key] for key in sorted(selected_rows)],
            "related_pin_records": [row for key in sorted(pin_rows) if key[0] in pin_refs or key in endpoints
                                    for row in pin_rows[key]],
        }

    return dependencies
