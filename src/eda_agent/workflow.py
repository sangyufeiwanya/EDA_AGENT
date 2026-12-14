import json
import re
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from typing import Callable, Literal, TypedDict
from uuid import uuid4

from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from .failure_control import RecoverableStageError, StageFinding, recovery_decision
from . import (assembly, catalog_identity, decoupling, decoupling_addition, schematic_visual_correction, design_revision, device_witness, feedback, final_bom, indicator_polarity, load_envelope, material_usage, pin_contracts, rail_revision, sexp,
               sourcing, spi_clock, strap_repair)
from .ads8588s import ads8588s_findings, repair_serial_plan, saved_ads8588s_findings
from .agent_backends import DESIGN_STAGES, MAX_SCHEMATIC_ROUNDS, AgentBackend, AgentStage, read_config, resolve_stage_backends
from .board import load_netlist_xml, SchematicNetlist, read_netlist, verify_board_netlist, verify_source_connectivity, write_board
from .compact_templates import expanded_template_error, recover_template_context, validate_placement_constraints
from .erc_reconcile import reconcile as reconcile_erc
from .kicad import KiCad, find_tools, write_project
from .layout import Placement, place
from .library import Library
from .materials import BOOMELE_HEADER_CODE, BOOMELE_HEADER_PDF, MaterialLibrary, instance_reference, properties
from .net_partition import exported_partition_findings
from .routing import STRATEGIES, route
from .run_runtime import RunInterrupted, RunRuntime, current_runtime
from .schematic_ai import DESIGN_REPORT, PartEvidence, apply_draft, draft_schematic, resolve_lcsc_datasheet
from .schematic_blocks import (BLOCK_LIMIT, BLOCK_REPORT, Block, BlockInterfaceMismatch, BlockPlan, BlockReply, InterfaceIssue, InterfaceRepair, InterfaceRepairReply, MaterialReply, RedrawOnly,
                               acquisition_findings, block_library, block_port_contract, commit_block, concrete_net,
                               draw_block, drawing_digest, drawing_report, plan_blocks,
                               review_block_drawings, revise_interface, shared_sheet_owners, source_block, write_block_report)
from .schematic_clearance import recover_clearance, replay_clearance_reply, verify_candidate_pages
from . import bus_straps, frozen_geometry, i2c_address_revision, reference_power, reference_power_application, reference_power_revision, resistor_order_revision, resistor_order_values, reviewed_led_repair
from .schematic_drawing import StubConflict, normalize_pin_edges
from .schematic_preview import render_and_inspect
from .schematic_project import SchematicProject, SchematicSnapshot, stage_schematic_project
from .schematic_replay import RENDERER_REVISION, replay_geometry
from .schematic_review import REVIEW_REPORT, native_page_endpoints, review_project
from .spec import AgentError, AgentUnavailable, BoardDesign, BoardRules, DesignError, Point


ROUTING_VIOLATIONS = {
    "clearance", "copper_edge_clearance", "hole_clearance", "hole_to_hole", "shorting_items",
    "track_dangling", "tracks_crossing", "unconnected_items", "via_dangling",
}
MAX_HUMAN_SCHEMATIC_RETRIES = 3


def default_run_output(project: str) -> Path:
    stem = re.sub(r"[^\w-]", "_", project)[:48]
    return Path("runs") / f"{stem}-{uuid4().hex[:8]}"


@dataclass(frozen=True)
class RunInputs:
    project: str
    output: Path
    schematic: Path | None = None
    task: str | None = None
    schematic_only: bool = False
    rules: BoardRules = field(default_factory=BoardRules)
    placement_overrides: dict[str, tuple[Point, int]] = field(default_factory=dict)
    executable: Path | None = None
    library_root: Path | None = None
    codex: Path | None = None
    model: str | None = None
    agent_config: Path | None = None
    review: bool = False
    review_progress: Callable[[str], None] | None = None
    stage_progress: Callable[[str], None] | None = None
    layout_only: bool = False
    autonomy: int = 2
    approval: Callable[[dict], dict] | None = None
    runtime: RunRuntime | None = None


class State(TypedDict, total=False):
    inputs: RunInputs
    project_initialized: bool
    spec: BoardDesign
    schematic_project: SchematicProject
    snapshot: SchematicSnapshot
    source_labels: list[str]
    source_sheets: dict[str, str]
    kicad: KiCad
    kicad_version: str
    agent_backends: dict[AgentStage, AgentBackend]
    max_schematic_rounds: int
    library: Library
    materials: MaterialLibrary
    netlist: SchematicNetlist
    placements: list[Placement]
    artifacts: dict[str, str]
    erc: dict | None
    schematic_draft: int
    edit_attempt: int
    review_attempt: int
    pending_address_revision: dict | None
    pending_power_topology_revision: dict | None
    pending_power_application_revision: dict | None
    pending_resistor_order_revision: dict | None
    review_retries: int
    review_retry: bool
    schematic_design: dict
    block_plan: dict
    block_queue: list[str]
    block_records: dict
    block_action: str
    planning_attempt: int
    planning_findings: list[str]
    schematic_feedback: list[str]
    revise_schematic: bool
    preview_attempts: list[dict]
    schematic_review: dict | None
    ai_summary: str
    attempts: list[dict]
    handoff: dict
    human_approvals: list[dict]
    human_stage: str | None
    human_feedback: str | None
    human_schematic_retries: int
    status: Literal["passed", "failed", "error", "needs_human_review"] | None
    failed_stage: str
    reason: str


REUSABLE_OUTPUT_ENTRIES = {"reports", "summary.json", ".kicad-config"}


def reserve_output_directory(output: Path) -> Path:
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    if any(path.name not in REUSABLE_OUTPUT_ENTRIES for path in output.iterdir()):
        raise DesignError(f"请选择新建或空的工程目录，避免覆盖文件：{output}")
    (output / "reports").mkdir(exist_ok=True)
    return output


def configured_agents(inputs: RunInputs) -> dict:
    if not (inputs.task or inputs.review):
        return {}
    stages = DESIGN_STAGES if inputs.task else ("schematic_review",)
    config, config_path = read_config(inputs.agent_config)
    result = {"agent_backends": resolve_stage_backends(config, config_path, stages, codex_override=inputs.codex,
                                                        model_override=inputs.model)}
    if inputs.task:
        result["max_schematic_rounds"] = config.max_schematic_rounds
    return result


def prepare_project(state: State) -> dict:
    inputs = state["inputs"]
    if not inputs.project or inputs.project in {".", ".."} or re.search(r"[/\\:]", inputs.project):
        raise DesignError("工程名称必须是一个文件名")
    if inputs.schematic is None and not inputs.task:
        raise DesignError("a new schematic requires an AI task")
    if inputs.layout_only and (inputs.schematic is None or not inputs.task):
        raise DesignError("layout-only mode requires an existing schematic and an AI task")
    if inputs.autonomy not in {1, 2, 3}:
        raise DesignError("AI 辅助程度必须是 1、2 或 3")
    if inputs.autonomy == 1 and inputs.approval is None:
        raise DesignError("1 档需要人工审核，但本次运行没有提供审批接口")
    if inputs.schematic is not None and not inputs.schematic.is_file():
        raise DesignError(f"找不到输入工程或原理图 {inputs.schematic}")
    inputs = replace(inputs, schematic=inputs.schematic.resolve() if inputs.schematic else None)
    result = configured_agents(inputs)
    executable, library_root = find_tools(inputs.executable, inputs.library_root)
    output = reserve_output_directory(inputs.output)
    inputs = replace(inputs, output=output)
    kicad = KiCad(executable, inputs.output, library_root)
    return {**result, "inputs": inputs, "kicad": kicad, "kicad_version": kicad.version(),
            "project_initialized": True, "artifacts": {}, "attempts": []}


def load_schematic(state: State) -> dict:
    inputs, kicad = state["inputs"], state["kicad"]
    library = Library(kicad.library_root, inputs.schematic.parent if inputs.schematic else None, kicad)
    project = stage_schematic_project(inputs.project, inputs.output, inputs.schematic)
    project_file = inputs.output / f"{inputs.project}.kicad_pro"
    write_project(project_file, inputs.rules, project.roots)
    artifacts = {**state["artifacts"], "project": project_file.name, "schematic": project.primary.as_posix(),
                 "rules": project_file.with_suffix(".kicad_dru").name}
    snapshot = project.snapshot()
    source_labels = []
    if inputs.layout_only:
        source_netlist = kicad.export_netlist(inputs.output / project.primary, name="source-netlist")
        artifacts["source_netlist"] = source_netlist.relative_to(inputs.output).as_posix()
        source_labels = sorted({label[1] for sheet in snapshot.files.values()
                                for kind in ("label", "global_label", "hierarchical_label")
                                for label in sexp.children(sexp.parse(sheet.source), kind)})
    source_sheets = ({path.as_posix(): sheet.source for path, sheet in snapshot.files.items()}
                     if inputs.task and inputs.schematic else {})
    return {"schematic_project": project, "snapshot": snapshot, "library": library,
            "kicad": kicad, "materials": MaterialLibrary(inputs.output, library, include_3d=not inputs.schematic_only),
            "artifacts": artifacts, "source_labels": source_labels, "source_sheets": source_sheets}


HANDOFF_TITLES = {
    "resolve_block_materials": "功能块物料核验未通过",
    "draw_function_block": "功能块原理图需要处理",
    "edit_schematic_with_ai": "原理图草图需要处理",
    "review_schematic": "原理图 AI 审核未通过",
    "verify_schematic": "原理图验证未通过",
    "preview_schematic": "原理图视觉检查未通过",
    "place_board": "PCB 自动布局前置检查未通过",
    "verify_board": "PCB 验证未通过",
}


def next_output_path(output: Path, suffix: str) -> str:
    stem = output.name
    if suffix == "retry":
        stem = re.sub(r"(?:-retry(?:-\d+)?)+$", "", stem) or stem
    base = output.with_name(f"{stem}-{suffix}")
    candidate, number = base, 2
    while candidate.exists():
        candidate = base.with_name(f"{base.name}-{number}")
        number += 1
    return candidate.as_posix()


def build_handoff(state: State) -> dict:
    inputs, artifacts = state["inputs"], state.get("artifacts") or {}
    stage = state.get("failed_stage") or ""
    output = inputs.output
    actions = []

    for key, label in (("schematic_blocks", "查看功能块进度与物料核验"),
                       ("schematic_design", "查看设计取值与剩余问题"), ("ai_edits", "查看最近一轮绘图结果"),
                       ("schematic_ai_log", "查看绘图日志"),
                       ("schematic_review", "查看逐页审核"), ("erc_report", "查看 ERC 报告"),
                       ("visual_review", "查看视觉检查"), ("drc_report", "查看 DRC 报告")):
        path = artifacts.get(key)
        if path and (output / path).is_file():
            actions.append({"kind": "open", "label": label, "path": path})
    if not artifacts.get("drc_report") and (attempts := state.get("attempts")):
        if drc := attempts[-1].get("drc"):
            actions.append({"kind": "open", "label": "查看 DRC 报告", "path": drc["report"]})

    steps = ["查看失败原因和相关报告，按页码、位号或网络定位问题。"]
    project = artifacts.get("project")
    if project and (output / project).is_file():
        actions.append({"kind": "open", "label": "查看 KiCad 工程文件", "path": project})
        if stage == "place_board":
            actions.append({"kind": "continue", "label": "仅验证并交付当前原理图", "source": project,
                            "output": next_output_path(output, "schematic-only"),
                            "review": False, "schematic_only": True})
        elif inputs.task and not inputs.layout_only:
            steps.append("可在 KiCad 中修复草图，或以此工程为源继续修改并保留原任务约束。")
            actions.append({"kind": "edit", "label": "从当前原理图继续修改", "source": project,
                            "output": next_output_path(output, "continue")})
        elif not inputs.task:
            actions.append({"kind": "continue", "label": "用修复后的工程继续验证", "source": project,
                            "output": next_output_path(output, "continue"),
                            "review": stage == "review_schematic" or inputs.review,
                            "schematic_only": inputs.schematic_only})
    if state.get("status") == "error":
        steps.insert(0, "本次运行因工具或后端错误中止，请先根据失败原因和日志修复环境，再继续。")
    actions.append({"kind": "rerun", "label": "修改输入后重新运行", "output": next_output_path(output, "rerun")})
    return {"stage": stage or None, "title": HANDOFF_TITLES.get(stage, "运行未完成，需要人工处理"),
            "steps": steps, "actions": actions}


def schematic_feedback(state: State, reason: str, findings: list[str], *, stage: str,
                       retry: bool = True) -> dict:
    inputs = state["inputs"]
    attempt = state.get("edit_attempt", state.get("schematic_draft", 0))
    if inputs.task and retry and attempt < state["max_schematic_rounds"]:
        return {"revise_schematic": True, "schematic_feedback": findings}
    status = "needs_human_review" if inputs.task and inputs.autonomy in {1, 2} else "failed"
    return {"status": status, "failed_stage": stage, "reason": reason,
            "revise_schematic": False, "schematic_feedback": findings}


def edit_repair_fallback(state: State, updates: dict, reason: str, findings: list[str], *, stage: str) -> dict:
    """Give the schematic editing agent findings that per-block repair could not take."""
    if not updates.get("status"):
        return updates
    if design_revision.locked(state) or any(row.get("rail_revision") for row in state.get("block_records", {}).values()):
        return {**updates, **design_revision.hold(stage, reason + "；局部修复未能排队，封签仍有效，不进入整图重绘。"
                                                 + "；".join(findings[:3])), "revise_schematic": False}
    fallback = schematic_feedback(state, reason, findings, stage=stage)
    if not fallback.get("revise_schematic"):
        return updates
    merged = {**updates, **fallback}
    for key in ("status", "failed_stage", "reason"):
        merged.pop(key, None)
    return merged


def unverified_artifacts(artifacts: dict) -> dict:
    return {key: value for key, value in artifacts.items()
            if key not in {"erc_report", "netlist", "schematic_review", "schematic_pdf", "schematic_previews",
                           "visual_review", "board", "drc_report", "net_partition", "feedback_review", "spi_clock_review",
                           "decoupling_review", "verified_bom", "verified_bom_audit"}}


def write_library_tables(state: State, snapshot: SchematicSnapshot) -> None:
    library, output = state["library"], state["inputs"].output
    pages = snapshot.files.values()
    library.write_symbol_table(output, tuple(dict.fromkeys(item for page in pages for item in page.library_ids)))
    library.write_footprint_references(output, tuple(dict.fromkeys(item for page in pages for item in page.footprint_ids)))


def is_blank_project(state: State) -> bool:
    snapshot = state.get("snapshot")
    project = state.get("schematic_project")
    if not snapshot or not project or len(snapshot.pages) != 1:
        return False
    page = snapshot.files[project.primary]
    metadata = {"version", "generator", "generator_version", "uuid", "paper", "title_block", "lib_symbols",
                "sheet_instances", "embedded_fonts", "embedded_files"}
    return all(isinstance(item, list) and item and str(item[0]) in metadata for item in sexp.parse(page.source)[1:])


def plan_schematic_blocks(state: State) -> dict:
    inputs = state["inputs"]
    evidence = state.get("schematic_design", {}).get("materials", {})
    saved_records = {key: record for key, record in state.get("block_records", {}).items() if record.get("sheets")}
    saved_blocks = ()
    if saved_records:
        prior = BlockPlan.model_validate(state["block_plan"])
        saved_blocks = tuple(prior.blocks[:len(saved_records)])
        if {item.id for item in saved_blocks} != saved_records.keys():
            raise DesignError("重新规划要求保留的图页位于功能块规划的开头")
    attempt = state.get("planning_attempt", 0) + 1
    try:
        plan = plan_blocks(state["agent_backends"]["schematic_design"], inputs.task, inputs.output, evidence,
                           saved_blocks=saved_blocks, retry_findings=state.get("planning_findings"))
    except AgentUnavailable:
        raise
    except (DesignError, ValidationError) as error:
        updates = {"planning_attempt": attempt, "planning_findings": [str(error)], "block_action": "plan"}
        if attempt >= state["max_schematic_rounds"]:
            updates.update(status="error", failed_stage="plan_schematic_blocks", reason=str(error))
        elif inputs.review_progress:
            inputs.review_progress(f"规划校验未通过，正在把问题发回 Agent · {error}")
        return updates
    data = plan.model_dump(mode="json")
    queue = [block.id for block in plan.blocks if block.id not in saved_records]
    write_block_report(inputs.output, data, saved_records, queue[0] if queue else None, evidence)
    return {"block_plan": data, "block_queue": queue, "block_records": saved_records,
            "planning_attempt": attempt, "planning_findings": [],
            "block_action": next_block_action(saved_records, queue),
            "schematic_design": {"materials": evidence, "decisions": data["decisions"]},
            "artifacts": {**state["artifacts"], "schematic_blocks": BLOCK_REPORT}}


def block_state(state: State, phase: str):
    inputs = state["inputs"]
    plan = BlockPlan.model_validate(state["block_plan"])
    block = next(block for block in plan.blocks if block.id == state["block_queue"][0])
    record = dict(state["block_records"].get(block.id, {}))
    attempt = record.get(f"{phase}_attempt", 0) + 1
    if inputs.review_progress:
        label = {"materials": "核验物料", "drawing": "绘制原理图", "interface": "修正跨块接口"}[phase]
        current = attempt - record.get(f"{phase}_revision_start", 0)
        inputs.review_progress(f"{block.title} · {label} · 本次第 {current}/{state['max_schematic_rounds']} 轮"
                               f"（历史累计第 {attempt} 次）")
    return inputs, plan, block, record, attempt, inputs.output / "reports" / "blocks" / block.id


def save_block(state: State, block_id: str, record: dict, *, action: str, **updates) -> dict:
    records = {**state["block_records"], block_id: record}
    queue = updates.get("block_queue", state["block_queue"])
    design = updates.get("schematic_design", state["schematic_design"])
    checked = pin_contracts.reviewed_design(design, state["materials"], state["inputs"].review_progress)
    if checked is not design:
        updates["schematic_design"] = checked
    evidence = checked["materials"]
    plan = updates.get("block_plan", state["block_plan"])
    if record.get("material_accessories") and record.get("sheets"):
        updates["artifacts"] = {**updates.get("artifacts", state.get("artifacts", {})),
                                **assembly.write_bom(state["inputs"].output, records)}
    write_block_report(state["inputs"].output, plan, records, queue[0] if queue else None, evidence)
    return {"block_records": records, "block_action": action, **updates}


def next_block_action(records: dict, queue: list[str]) -> str:
    if not queue:
        return "review"
    record = records.get(queue[0], {})
    return ("drawing" if record.get("codes") and not record.get("requested") and not record.get("pending_materials")
            else "materials")


def block_rounds(record: dict, phase: str) -> int:
    return record.get(f"{phase}_attempt", 0) - record.get(f"{phase}_revision_start", 0)


def retry_block(state: State, block_id: str, record: dict, phase: str, error: str, **updates) -> dict:
    record[f"{phase}_findings"] = [error]
    if block_rounds(record, phase) >= state["max_schematic_rounds"]:
        status = "failed" if state["inputs"].autonomy == 3 else "needs_human_review"
        stage = {"materials": "resolve_block_materials", "drawing": "draw_function_block",
                 "interface": "repair_block_interface"}[phase]
        prefix = f"接口修订次数已用尽（{block_rounds(record, phase)}/{state['max_schematic_rounds']}）：" if phase == "interface" else ""
        updates.update(status=status, failed_stage=stage, reason=f"{block_id}：{prefix}{error}")
    elif progress := state["inputs"].review_progress:
        progress(f"{block_id} · 已把校验问题发回 Agent（{block_rounds(record, phase)}/{state['max_schematic_rounds']}） · {error}")
    return save_block(state, block_id, record, action=phase, **updates)


def request_interface_repair(state: State, block_id: str, record: dict, issue: InterfaceIssue,
                             *, draft_mismatch: dict | None = None, **updates) -> dict:
    # A checkpoint may contain an earlier failed draft. Never attach it to a new material/agent issue.
    record.pop("draft_mismatch", None)
    record.pop("rejected_candidate", None)
    record.pop("last_interface_proposal", None)
    if draft_mismatch is not None:
        record["draft_mismatch"] = draft_mismatch
    record["interface_issue"] = issue.model_dump(mode="json")
    if progress := state["inputs"].review_progress:
        progress(f"{block_id} · 已将接口冲突交给 Agent 修正 · {issue.reason}")
    if block_rounds(record, "interface") >= state["max_schematic_rounds"]:
        return retry_block(state, block_id, record, "interface", issue.reason, **updates)
    return save_block(state, block_id, record, action="interface", **updates)


def resolve_block_materials(state: State) -> dict:
    if state["block_records"].get(state["block_queue"][0], {}).get("pending_branch_findings"):
        return design_revision.hold("draw_function_block", "供电支路设计问题不能通过普通补料解决")
    if state["block_records"].get(state["block_queue"][0], {}).get("rail_revision"):
        return rail_revision.hold("resolve_block_materials")
    if state["block_records"].get(state["block_queue"][0], {}).get("design_revision"):
        return design_revision.hold("resolve_block_materials")
    current = state["block_queue"][0]
    if state["block_records"].get(current, {}).get("pending_reviewed_symbol_revision"):
        inputs = state["inputs"]
        plan = BlockPlan.model_validate(state["block_plan"])
        block = next(item for item in plan.blocks if item.id == current)
        record = dict(state["block_records"][current])
        if claim := record.pop("pending_reviewed_symbol_revision", None):
            try:
                snapshot, report = reviewed_led_repair.complete(state, plan, block, record, claim)
            except (DesignError, OSError, ValueError, KeyError) as error:
                return save_block(state, block.id, record, action="materials", status="failed",
                                  failed_stage="resolve_block_materials", reason=f"{block.id}：{error}")
            artifacts = {**unverified_artifacts(state["artifacts"]), "reviewed_symbol_revision": report}
            record["superseded_material_request"] = {key: record.get(key) for key in ("requested", "pending_materials", "materials_findings")}
            # The full independent review reruns all remaining checks on the new source.
            record.update(status="saved", requested=[], pending_materials=[], materials_findings=[], drawing_findings=[])
            queue = state["block_queue"][1:]
            if inputs.review_progress:
                inputs.review_progress(f"{block.id} · 已校正符号物理脚号，整套原生网表端点未变，重新进入电气审核")
            return save_block(state, block.id, record, action=next_block_action(state["block_records"], queue),
                              block_queue=queue, snapshot=snapshot, erc=None, schematic_review=None,
                              revise_schematic=False, artifacts=artifacts)
    inputs, plan, block, record, attempt, folder = block_state(state, "materials")
    if record.get("pending_design_findings"):
        return save_block(state, block.id, record, action="drawing")
    record["materials_attempt"] = attempt
    if claim := record.pop("pending_usage", None):
        try:
            material_usage.complete(state, block, record, claim, attempt)
        except DesignError as error:
            return save_block(state, block.id, record, action="materials", status="failed",
                              failed_stage="resolve_block_materials", reason=f"{block.id}：{error}")
        if record.get("pending_design_findings"):
            return save_block(state, block.id, record, action="drawing", schematic_review=None, erc=None,
                              artifacts=unverified_artifacts(state.get("artifacts", {})))
        if record["pending_materials"] or record["materials_findings"] or record["requested"]:
            return save_block(state, block.id, record, action="materials")
        if record.get("pending_usage_redraw"):
            record.update(status="ready")
            return save_block(state, block.id, record, action="drawing")
        record.update(status="saved")
        queue = state["block_queue"][1:]
        return save_block(state, block.id, record, action=next_block_action(state["block_records"], queue),
                          block_queue=queue, erc=None, schematic_review=None, revise_schematic=False,
                          artifacts=unverified_artifacts(state.get("artifacts", {})))
    materials = state["materials"]
    design = {**state["schematic_design"], "materials": dict(state["schematic_design"]["materials"])}
    evidence = design["materials"]
    context = {"task": inputs.task, "interface": plan.interface, "block": block.model_dump(mode="json"),
               "port_contract": block_port_contract(plan, block),
               "verified_parts": evidence, "accepted_for_block": record.get("codes", []),
               "findings": record.get("materials_findings", []), "requested": record.get("requested", [])}
    if record.get("material_accessories"):
        context["material_accessories"] = record["material_accessories"]
    require_load_proof = load_envelope.needed(inputs.task, block)
    required_vin = load_envelope.nominal_input(inputs.task)
    require_led_anywhere = indicator_polarity.requested(inputs.task)
    require_led_proof = require_led_anywhere and indicator_polarity.owns_indicator(block)
    if require_led_proof:
        context["require_led_pad_note"] = True
        context["rejected_led_pad_sources"] = record.get("rejected_led_pad_sources", [])
    if require_load_proof:
        context["required_ldo_operating_conditions"] = {
            "minimum_possible_external_output_load_ma": 0, "specified_nominal_input_v": required_vin,
            "provenance": "engineering idle/startup floor, not an exact resistor value or named user part"}
        context["rejected_ldo_documents"] = record.get("ldo_document_rejections", [])
    catalog = sourcing.catalog(materials)
    preferred = load_envelope.operating_leads(f"{block.title} {block.scope}", required_vin) if require_load_proof else {}
    catalog = {**preferred, **catalog}
    context.update(sourcing.recovery_context(record, context, catalog))
    context["catalog_candidates"] = {**preferred, **context["catalog_candidates"]}
    stage_backend = state["agent_backends"]["schematic_design"]
    codes = list(record.get("codes", []))
    accepted = set(codes)
    before = {code: evidence[code] for code in codes if code in evidence}
    recheck = set(re.findall(r"\bC[0-9]+\b", " ".join(record.get("requested", [])), flags=re.ASCII))
    recheck.update(g["substitution"]["lcsc_part"] for g in context["pending_materials"] if g.get("substitution"))
    if claim := record.pop("pending_accessory", None):
        try:
            assembly.complete_accessory(record, context, claim, materials, attempt)
        except DesignError as error:
            return save_block(state, block.id, record, action="materials", status="failed",
                              failed_stage="resolve_block_materials", reason=f"{block.id}：{error}")
        if record["pending_materials"] or record["materials_findings"] or record.get("requested"):
            return save_block(state, block.id, record, action="materials")
        record.update(status="ready", requested=[])
        return save_block(state, block.id, record, action="drawing")
    confirmation = record.pop("pending_confirmation", None)
    try:
        if confirmation:
            # Use the normal evidence/import path once, without asking the agent to echo a known answer.
            reply = MaterialReply(reuse=[], materials=[PartEvidence.model_validate(confirmation["part"])], missing=[])
        else:
            source_context = dict(context)
            material_usage.project_context(source_context, "verified_parts", record.get("material_usages"))
            scoped = [g["substitution"] for g in context["pending_materials"]
                      if g.get("substitution", {}).get("refs") and g["substitution"]["lcsc_part"] in accepted]
            if len(scoped) == 1 and len(context["pending_materials"]) == 1 and block_rounds(record, "materials") == 1:
                sub = scoped[0]
                material = PartEvidence.model_validate(evidence.get(sub["lcsc_part"]))
                sourcing.check_substitution_claim(record, material)
                reply = MaterialReply(reuse=[], missing=[], materials=[material])
                if inputs.review_progress:
                    inputs.review_progress(f"{block.id} · 按已核准位号重验原候选 {material.lcsc_part}")
            else:
                reply = source_block(stage_backend, source_context, folder, inputs.output, attempt)
            # An eligible exact candidate is retried at most once per
            # allowance, without requiring the Agent to repeat it verbatim.
            # Ordinary document, CAD, identity and suitability checks follow.
            exact = sourcing.exact_recovery_candidates(context["pending_materials"],
                retry_import=record.get("materials_revision_start", 0) > 0)
            revision = record.get("materials_revision_start", 0)
            history = record.setdefault("exact_material_recovery", [])
            attempted = {row["code"] for row in history if row["revision"] == revision}
            submitted = {part.lcsc_part for part in reply.materials}
            exact = [part for part in exact if part.lcsc_part not in submitted | attempted]
            if exact:
                history.extend({"code": part.lcsc_part, "revision": revision, "attempt": attempt}
                               for part in exact)
                if inputs.review_progress:
                    inputs.review_progress(f"{block.id} · 复核原料而非擅自换型：" +
                                           "、".join(part.lcsc_part for part in exact))
                reply = reply.model_copy(update={"materials": [*exact, *reply.materials]})
        problems = []
        failed = []
        envelope_problems = []
        led_problems = []
        for candidate in reply.materials:
            try:
                candidate = sourcing.with_catalog_number(candidate, catalog)
            except DesignError as error:
                failed.append(sourcing.candidate_failure(candidate, str(error)))
                continue
            if repeated := sourcing.identity_echo(record, candidate, inputs.task):
                problems.append(repeated)
                continue
            try:
                sourcing.check_substitution_claim(record, candidate)
            except DesignError as error:
                problems.append(str(error))
                continue
            if candidate.lcsc_part in accepted and candidate.lcsc_part not in recheck:
                existing = materials.parts.get(candidate.lcsc_part)
                if not existing or not existing.matches_mpn(candidate.mpn):
                    failed.append(sourcing.MissingMaterial(mpn=candidate.mpn,
                        requirement=f"{candidate.lcsc_part} 已核验的型号与回执 {candidate.mpn} 不一致"))
                continue
            try:
                part = PartEvidence.model_validate({**candidate.model_dump(),
                                                    "datasheet_url": resolve_lcsc_datasheet(candidate)})
            except ValidationError as error:
                reason = error.errors(include_url=False, include_input=False, include_context=False)[0]["msg"]
                failed.append(sourcing.candidate_failure(candidate, f"{candidate.lcsc_part} · {reason}",
                              document_failure=any(item["loc"] == ("datasheet_url",)
                                                   for item in error.errors(include_url=False))))
                continue
            try:
                imported = materials.import_part(part.lcsc_part)
            except DesignError as error:
                # A recorded failed CAD import is distinct from a supplier lookup or
                # identity mismatch. Only deterministic validation errors populate errors.
                failed.append(sourcing.candidate_failure(part, str(error),
                              cad_failure=part.lcsc_part in getattr(materials, "errors", {})))
                continue
            try:
                if confirmation:
                    prefix = {"resistor": "R", "capacitor": "C"}.get(confirmation["kind"])
                    if (imported.code != part.lcsc_part or imported.mpn.casefold() != part.mpn.casefold()
                            or (prefix and properties(imported.symbol).get("Reference") != prefix)):
                        raise DesignError(f"补证的料号、型号或类型不一致：实际为 {imported.code} {imported.mpn}")
                if not imported.matches_mpn(part.mpn):
                    # Do not infer an alias from a prefix. Corroborate the source and CAD
                    # spellings against the same independently bound SKU/document.
                    scoped = [gap for gap in context["pending_materials"]
                              if sourcing._slot(gap) == sourcing._refs(part.refs)]
                    protected = (confirmation or record.get("material_substitutions")
                                 or any(sourcing._candidate_code(gap) not in {"", part.lcsc_part}
                                        or gap["mpn"].casefold() not in {part.mpn.casefold(), imported.mpn.casefold()}
                                        for gap in scoped))
                    alias = (None if protected else
                             catalog_identity.corroborate(part, imported, inputs.task or "", catalog))
                    if alias:
                        history = record.setdefault("catalog_identity_corrections", [])
                        if alias not in history:
                            history.append(alias)
                        if inputs.review_progress:
                            inputs.review_progress(f"{part.lcsc_part} · 同一目录料号补证完整 CAD 型号 {imported.mpn}")
                        part = part.model_copy(update={"mpn": imported.mpn})
                    else:
                        recovery = sourcing.identity_conflict(record, part, imported, catalog, inputs.task)
                        fixed = (recovery or sourcing.mentions(inputs.task or "", part.mpn) or
                                 sourcing.exact_codes(catalog, part.mpn))
                        target = part.mpn if fixed else imported.mpn
                        message = recovery or (f"{part.lcsc_part} 对应 {imported.mpn}，回执给出 {part.mpn}；"
                                               "须核对同一料号的完整型号和原始文档")
                        if not any(gap["mpn"].casefold() == part.mpn.casefold() for gap in context["pending_materials"]):
                            failed.append(sourcing.candidate_failure(part.model_copy(update={"mpn": target}), message))
                        else:
                            problems.append(message)
                        continue
                if part.lcsc_part == BOOMELE_HEADER_CODE:
                    part = part.model_copy(update={
                        "datasheet_url": BOOMELE_HEADER_PDF,
                        "pin_mapping": "同料号导入的符号和封装均为 1–32 脚。奇数焊盘 1、3、…、31 同排，偶数焊盘 2、4、…、32 同排。",
                        "package_and_pads": "BOOMELE 4PZ2542XXAW1491010。2×16 直角通孔，脚距和排距均为 2.54 mm，方针 0.64 mm，成品孔 Ø1.00 mm。",
                    })
                if require_load_proof and load_envelope.regulator_like(imported, part):
                    task = inputs.task or ""
                    if sourcing.mentions(task, part.mpn) or sourcing.mentions(task, part.lcsc_part):
                        record["ldo_user_locked_code"] = part.lcsc_part
                    if record.get("ldo_user_locked_code", part.lcsc_part) != part.lcsc_part:
                        problems.append(f"原始任务已固定 {record['ldo_user_locked_code']}，不得换稳压器")
                        continue
                    proof = next((claim for claim in reply.ldo_operating_evidence
                                  if claim.lcsc_part == part.lcsc_part), None)
                    # Resolve the same viewer link once for both representations.
                    claims = [claim.model_copy(update={"datasheet_url": part.datasheet_url})
                              if claim.datasheet_url == candidate.datasheet_url else claim
                              for claim in reply.ldo_operating_evidence]
                    if issue := load_envelope.validate(part, claims, required_vin):
                        envelope_problems.append(f"{part.lcsc_part} {part.mpn} · LDO 工况证据未通过：{issue}；"
                                        "这是器件工况，不是用户锁定的缺料或电阻值。")
                        continue
                    local_evidence = record.setdefault("ldo_operating_evidence", {})
                    witness = local_evidence.get(part.lcsc_part, {}).get("source_witness")
                    if witness is None:
                        key = {"lcsc_part": part.lcsc_part, "mpn": part.mpn,
                               "submitted_url": part.datasheet_url}
                        rejected = record.setdefault("ldo_document_rejections", [])
                        if key in rejected:
                            envelope_problems.append(f"{part.lcsc_part} {part.mpn} · 同一文档已核验且未证明所需工况；"
                                                     "须提供同料号的不同原厂版本或可验证的其他未锁定器件。")
                            continue
                        try:
                            witness = load_envelope.pdf_witness(part, resolve_lcsc_datasheet)
                        except DesignError as error:
                            if isinstance(error, load_envelope.NoAffirmativeEvidence):
                                rejected.append(key)
                            envelope_problems.append(f"{part.lcsc_part} {part.mpn} · {error}；"
                                                     "这不是用户锁定缺料，须补证或重新选择符合工况的未锁定器件。")
                            continue
                    local_evidence[part.lcsc_part] = {**proof.model_dump(mode="json"),
                        "datasheet_url": part.datasheet_url, "source_witness": witness}
                if require_led_anywhere and indicator_polarity.is_led(imported, part):
                    rejected = record.setdefault("rejected_led_pad_sources", [])
                    verified = record.setdefault("verified_led_pad_sources", {})
                    candidate_key = {"code": part.lcsc_part, "mpn": part.mpn, "url": part.datasheet_url}
                    if sourcing.mentions(inputs.task or "", part.mpn) or sourcing.mentions(inputs.task or "", part.lcsc_part):
                        record["led_pad_locked_code"] = part.lcsc_part
                    if record.get("led_pad_locked_code", part.lcsc_part) != part.lcsc_part:
                        problems.append(f"原始任务已固定 {record['led_pad_locked_code']}，不能换 LED 来绕过焊盘证据")
                        continue
                    try:
                        if candidate_key in rejected:
                            raise load_envelope.NoAffirmativeEvidence("同一料号文档已核对且缺数字焊盘极性")
                        check = verified.get(part.lcsc_part)
                        if check is None:
                            check = indicator_polarity.manufacturer_witness(part, resolve_lcsc_datasheet)
                        indicator_polarity.text_for(imported, check)
                        verified[part.lcsc_part] = check
                    except DesignError as error:
                        if isinstance(error, load_envelope.NoAffirmativeEvidence) and candidate_key not in rejected:
                            rejected.append(candidate_key)
                        led_problems.append(f"{part.lcsc_part} {part.mpn} · {error}；请提供可机器复核的准确数字引脚表，或选未锁定的可核验器件。")
                        continue
                materials.register(imported)
                evidence[part.lcsc_part] = part.model_copy(update={"mpn": imported.mpn}).model_dump(mode="json")
                codes.append(part.lcsc_part)
            except DesignError as error:
                failed.append(sourcing.candidate_failure(part, str(error)))
        reused = set()
        for entry in reply.reuse:
            exact = re.fullmatch(r"(C[0-9]+)(?:\s+\([^()]*\))?", entry.strip())
            code = exact[1] if exact else entry
            if code in evidence and code in materials.parts:
                if (require_led_anywhere and indicator_polarity.is_led(materials.parts[code], evidence[code])
                        and code not in record.get("verified_led_pad_sources", {})):
                    led_problems.append(f"{code} 已导入，但没有本块可复用的原厂数字焊盘证据，请重新提交同一准确料号和厂商文档。")
                    continue
                if require_load_proof and load_envelope.regulator_like(
                        materials.parts[code], PartEvidence.model_validate(evidence[code])):
                    local = record.get("ldo_operating_evidence", {})
                    if record.get("ldo_user_locked_code", code) != code or not local.get(code, {}).get("source_witness"):
                        problems.append(f"{code} 是已验收物料，但本块没有可复用的连续轻载证据；先补同型号工况")
                        continue
                reused.add(code)
                codes.append(code)
            elif all(code != candidate.lcsc_part for candidate in reply.materials):
                problems.append(f"{code} 尚未通过来源核验")
        if require_load_proof and not any(row.get("source_witness") for row in record.get("ldo_operating_evidence", {}).values()):
            problems.extend(envelope_problems)
        if (require_led_proof or led_problems) and not set(codes).intersection(record.get("verified_led_pad_sources", {})):
            problems.extend(led_problems or ["本页电源指示 LED 未取得原厂数字焊盘极性证据"])
        record["codes"] = list(dict.fromkeys(codes))
        fresh = {code for code in record["codes"] if evidence[code] != before.get(code)}
        if record.get("awaiting_drawing_materials") and fresh:
            # Reusing an unrelated project part is not evidence for an explicitly requested missing code.
            missing_codes = {item.strip() for item in context["requested"] if re.fullmatch(r"C[0-9]+", item.strip())}
            missing_codes.difference_update(record["codes"])
            if missing_codes:
                problems.append("补查仍缺少指定料号：" + ", ".join(sorted(missing_codes)))
            else:
                record["drawing_materials_updated"] = True
        if confirmation:
            part = reply.materials[0]
            if problems or failed or part.lcsc_part not in fresh:
                reason = "；".join([*problems, *(gap.requirement for gap in failed)]) or "补证未通过物料核验"
                record["materials_findings"] = [reason]
                # An invalid explicit claim cannot be retried as a different part or silently discarded.
                return save_block(state, block.id, record, action="materials", schematic_design=design,
                                  status="failed", failed_stage="resolve_block_materials", reason=f"{block.id}：{reason}")
            sourcing.complete_confirmation(record, context, confirmation, attempt)
            if record["pending_materials"] or record["materials_findings"] or record.get("requested"):
                return save_block(state, block.id, record, action="materials", schematic_design=design)
        else:
            problems.extend(sourcing.reconcile_gaps(record, context, reply, catalog, materials, failed, fresh))
        if rejected := record.get("material_resolution_rejections"):
            # Bounded by stable typed rejections, not by how often the model
            # rephrases its claim. Do not stop on new acceptance or live transport errors.
            stalled = RecoverableStageError("候选物料未验收", [
                StageFinding("material_resolution", "candidate_defect", f"{row['original']}:{row['refs']}",
                             f"{row['candidate']}:{row['reason']}")
                for row in rejected
            ])
            progress_key = sorted(record["codes"])
            prior = record.get("materials_recovery")
            decision = recovery_decision(stalled, prior if prior and prior.get("codes") == progress_key else None,
                revision=record.get("materials_revision_start", 0), attempt=attempt)
            record["materials_recovery"] = {**decision, "codes": progress_key}
            if not failed and not fresh and decision["route"] == "check_stalled_repair":
                reason = "同一已导入候选仍不满足缺件验收，停止重复选型：" + "；".join(dict.fromkeys(problems))
                record["materials_findings"] = [reason]
                return save_block(state, block.id, record, action="materials", schematic_design=design,
                                   status="failed" if inputs.autonomy == 3 else "needs_human_review",
                                   failed_stage="resolve_block_materials", reason=f"{block.id}：{reason}")
        else:
            record.pop("materials_recovery", None)
        if problems:
            raise DesignError("；".join(dict.fromkeys(problems)))
        if reply.interface_issue:
            return request_interface_repair(state, block.id, record, reply.interface_issue, schematic_design=design)
        if record.get("awaiting_drawing_materials"):
            if not record.pop("drawing_materials_updated", False):
                existing = sourcing.verified_drawing_reuse(context, reused, materials)
                if not existing:
                    raise DesignError(f"补查回执未提供新增或修正的物料证据：{', '.join(record['requested'])}")
                # A part type is not a count. Send a concrete correction without renewing either budget.
                request = record["requested"][0]
                record["drawing_reuse"] = {"lcsc_part": existing.lcsc_part, "request": request}
                record.pop("awaiting_drawing_materials")
                record.update(status="ready", requested=[], materials_findings=[])
                explanation = (f"{existing.lcsc_part}（{existing.mpn}）已在本块 parts 和 part_evidence 中核验。"
                               f"原补查：{request}。同一料号可以多次放置，每个实体用独立位号。仅画一份模板，"
                               f"按本份实际引脚需求放置，程序会展开 {block.copies} 份；不要把全板数量重复到每份。"
                               "若确实不匹配，请明确指出缺少的规格及与已验收物料的差异。")
                return retry_block(state, block.id, record, "drawing", explanation, schematic_design=design)
            record.pop("drawing_reuse", None)
            used = record.get("drawing_attempt", 0)
            record["drawing_revision_start"] = max(record.get("drawing_revision_start", 0),
                                                    used - state["max_schematic_rounds"] + 1)
            record.pop("awaiting_drawing_materials")
    except AgentUnavailable:
        raise
    except DesignError as error:
        return retry_block(state, block.id, record, "materials", str(error), schematic_design=design)
    record.update(status="ready", requested=[], materials_findings=[])
    return save_block(state, block.id, record, action="drawing", schematic_design=design)


def recheck_queued_review(state: State, key: str, record: dict) -> dict:
    """Historical free-text queue items contradicted by native proof go to review, never drawing."""
    if (state["block_queue"] != [key] or not record.get("drawing_digest")
            or not record.get("drawing_findings") or record.get("requested")
            or any(record.get(flag) for flag in ("pending_materials", "pending_usage_redraw",
                     "retry_drawing_feedback", "pending_strap_repair", "pin_repair_parts", "feedback_guard", "spi_clock_guard"))):
        return {}
    inputs, project, snapshot, materials = (state[k] for k in ("inputs", "schematic_project", "snapshot", "materials"))
    files = set(record["sheets"])
    if (not files or any(file not in record.get("sheet_digests", {}) or Path(file) not in snapshot.files
            or sha256(snapshot.files[Path(file)].source.encode()).hexdigest() != record["sheet_digests"][file]
            for file in files)):
        return {}
    try:
        prior = json.loads((inputs.output / REVIEW_REPORT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    from types import SimpleNamespace
    matched = []
    for message in record["drawing_findings"]:
        hits = [row for row in prior.get("results", []) if row.get("file") in files and row.get("verdict") in {"unresolved", "error"}
                and (base := f"第 {row['number']} 页 · {row['check_title']} · {row['finding']}")
                and (message == base or message.startswith(base + "（草稿位号 "))]
        if len(hits) != 1:
            return {}
        matched.append(SimpleNamespace(**hits[0]))
    netlist = state["kicad"].export_netlist(inputs.output / project.primary, name="queued-review-physical")
    proof = pin_contracts.supply_witnesses(pin_contracts.check_export(project, snapshot, materials, netlist))
    if not all(pin_contracts.review_supply_conflicts([row], proof.get(row.file, [])) for row in matched):
        return {}
    message = f"{key} · 旧审核与原厂及实际供电引脚相矛盾，保留原图，重新审核整套电路"
    if inputs.review_progress:
        inputs.review_progress(message)
    updated = dict(record, status="saved", drawing_findings=[], superseded_review_findings=record["drawing_findings"])
    return save_block(state, key, updated, action=next_block_action(state["block_records"], []),
                      block_queue=[], schematic_review=None, erc=None, revise_schematic=False,
                      artifacts=unverified_artifacts(state.get("artifacts", {})))


def draw_function_block(state: State) -> dict:
    key = state["block_queue"][0]
    current = state["block_records"].get(key, {})
    if current.get("pending_rail_revision"):
        result, audit = rail_revision.apply(state)
        records = result["block_records"]
        if result.get("status"):
            result["ai_summary"] = result["reason"]
            write_block_report(state["inputs"].output, state["block_plan"], records, key,
                               state["schematic_design"]["materials"])
        else:
            result.update(erc=None, schematic_review=None, revise_schematic=False,
                          ai_summary=rail_revision.SUMMARY)
        result["artifacts"] = {**unverified_artifacts(state["artifacts"]), "rail_revision": audit}
        action = "drawing" if result.get("status") else next_block_action(records, result["block_queue"])
        return {**result, "block_action": action}
    if current.get("rail_revision"):
        return rail_revision.hold("draw_function_block")
    if current.get("pending_design_findings") and current.get("pending_design_revision"):
        result, audit = design_revision.apply(state)
        records = result["block_records"]
        if result.get("status") and "snapshot" in result:
            result.update(erc=None, schematic_review=None, revise_schematic=False, ai_summary=result["reason"])
        elif not result.get("status"):
            result.update(erc=None, schematic_review=None, revise_schematic=False,
                          ai_summary="单路 24V 入口与降压两页已联合复核，继续处理原队列")
        else:
            result["ai_summary"] = result["reason"]
            write_block_report(state["inputs"].output, state["block_plan"], records, key,
                               state["schematic_design"]["materials"])
        result["artifacts"] = {**unverified_artifacts(state["artifacts"]), "power_revision": audit}
        queue = result.get("block_queue", state["block_queue"])
        action = "drawing" if queue and records[queue[0]].get("pending_branch_findings") else next_block_action(records, queue)
        return {**result, "block_action": action}
    if current.get("pending_branch_findings"):
        return design_revision.hold("draw_function_block", "供电支路尚未解决，须按原未决项核验新方案")
    if current.get("design_revision"):
        return design_revision.hold("draw_function_block")
    if current.get("pending_design_findings"):
        # A material lookup or generic retry cannot settle a deferred cross-block design decision.
        reason = material_usage.design_hold(current)
        return save_block(state, key, current, action="drawing", status="needs_human_review",
                          failed_stage="draw_function_block", reason=reason, ai_summary=reason)
    if state.get("materials") is not None and any(c.footprint_pattern and code in state["materials"].parts
            for code, c in pin_contracts.CONTRACTS.items()):
        if recheck := recheck_queued_review(state, key, current):
            return recheck
    inputs, plan, block, record, attempt, folder = block_state(state, "drawing")
    record["drawing_attempt"] = attempt
    project, materials = state["schematic_project"], state["materials"]
    design = pin_contracts.reviewed_design(state["schematic_design"], materials)
    previous_reply = None
    guard = record.get("feedback_guard") or record.get("spi_clock_guard", {})
    strap = record.pop("pending_strap_repair", None)
    usage = record.get("pending_usage_redraw")
    seal_record = record.get("frozen_geometry")
    if previous := guard.get("response") or record.get("drawing_response"):
        try:
            reply_path = folder / f"drawing-{previous:02d}.json"
            previous_reply = BlockReply.model_validate_json(reply_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    updates = {}
    try:
        saved = {key for key, entry in state["block_records"].items() if entry.get("sheets")}
        if revised_plan := repair_serial_plan(plan, block, record["codes"], saved):
            plan = revised_plan
            block = next(candidate for candidate in plan.blocks if candidate.id == state["block_queue"][0])
            updates = {"block_plan": plan.model_dump(mode="json")}
            state = {**state, **updates}
            record["drawing_findings"] = list(dict.fromkeys([*record.get("drawing_findings", []),
                "已移除 ADS8588S 串行模式不存在的 DIN；按已核验的实际端点绘图，不要臆定其他引脚。"]))
            if inputs.review_progress:
                inputs.review_progress("已修正 ADS8588S 与 STM32 的串行接口，保留已保存的图页")
        context = {"task": inputs.task, "interface": plan.interface, "block": block.model_dump(mode="json"),
                   "port_contract": block_port_contract(plan, block),
                   "parts": block_library(materials, record["codes"]),
                   "part_evidence": {code: design["materials"][code] for code in record["codes"]},
                   "findings": record.get("drawing_findings", []),
                   "material_accessories": record.get("material_accessories", []),
                   "material_substitutions": record.get("material_substitutions", []),
                   "material_confirmations": record.get("material_confirmations", [])}
        if operating := record.get("ldo_operating_evidence"):
            context["ldo_operating_evidence"] = operating
        if record.get("verified_led_pad_sources"):
            context["verified_led_pad_sources"] = record["verified_led_pad_sources"]
        material_usage.project_context(context, "part_evidence", record.get("material_usages"))
        if guard and guard["finding"] not in context["findings"]:
            context["findings"] = [guard["finding"], *context["findings"]]
        if not guard and previous_reply and previous_reply.drawing:
            recover_template_context(context, folder, block, record, previous_reply, materials)
        if previous_reply and previous_reply.drawing and "template_repair" not in context:
            try:
                prior = normalize_pin_edges(previous_reply.drawing, context["parts"], block.shared)
                context["previous_drawing"] = prior.model_dump(mode="json")
            except DesignError:
                pass  # Preserve the finding, not an ambiguous failed draft as an example to copy.
        if feedback_note := record.get("retry_drawing_feedback"):
            context["retry_drawing_feedback"] = feedback_note
        if usage:
            reply = material_usage.redraw(state, block, record, usage)
        elif strap:
            reply, audit = strap_repair.recover(state, plan, block, record, strap, context)
            if inputs.review_progress:
                inputs.review_progress(reply.summary)
        elif seal_record:
            sealed = frozen_geometry.read_frozen(folder, block, plan, context["parts"], seal_record)
            if inputs.review_progress:
                inputs.review_progress(f"{block.id} · 已冻结电路，只重排图元，并重新核验 KiCad 网表")
            locked = set(inputs.placement_overrides)
            locked.update(local for mapping in record.get("references", {}).values()
                          for local, actual in mapping.items() if actual in inputs.placement_overrides)
            reply = frozen_geometry.propose_geometry(state["agent_backends"]["schematic_design"], context,
                                                     folder, inputs.output, attempt, sealed, locked)
        elif (not updates and not record.get("retry_drawing_feedback")
               and inputs.schematic is None and not inputs.layout_only
              and (replayed := replay_clearance_reply(record, folder, attempt)) is not None):
            reply = replayed
            if inputs.review_progress:
                inputs.review_progress(f"{block.id} · 重放原始排版失败回执并重验其电气连接")
        else:
            reply = draw_block(state["agent_backends"]["schematic_design"], context, folder, inputs.output, attempt)
        if reply.drawing is not None and not (strap or usage):
            record["drawing_response"] = attempt
        if guard and (reply.interface_issue or reply.missing_materials):
            raise DesignError("仅可修复已指定的物理端点，不改共享接口或物料。")
        if reply.interface_issue:
            return {**updates, **request_interface_repair(state, block.id, record, reply.interface_issue)}
        if reply.missing_materials:
            prior_reuse = record.get("drawing_reuse")
            if prior_reuse and reply.missing_materials == [prior_reuse["request"]]:
                reason = (f"绘图重复索要已核验的 {prior_reuse['lcsc_part']}，已说明可按模板重复放置。"
                          "请核对实际所需位号和引脚，或明确指出规格差异。")
                record["drawing_findings"] = [reason, prior_reuse["request"]]
                return {**updates, **save_block(state, block.id, record, action="drawing",
                    status="failed" if inputs.autonomy == 3 else "needs_human_review",
                    failed_stage="draw_function_block", reason=f"{block.id}：{reason}")}
            record["requested"] = reply.missing_materials
            record["awaiting_drawing_materials"] = True
            if block_rounds(record, "materials") >= state["max_schematic_rounds"]:
                error = "物料核验轮数已用尽，需要补查 " + "、".join(reply.missing_materials)
                return {**updates, **retry_block(state, block.id, record, "materials", error)}
            return {**updates, **save_block(state, block.id, record, action="materials")}
        if reply.drawing is None:
            raise DesignError("功能块缺少绘图回执")
        if extra := {p.part for p in reply.drawing.placements} - set(record["codes"]):
            raise DesignError(f"功能块使用了未经核验的器件：{', '.join(sorted(extra))}")
        if problem := expanded_template_error(block, context["port_contract"], reply.drawing):
            raise DesignError(problem)
        source_digest = drawing_digest(reply.drawing)
        canonical = normalize_pin_edges(reply.drawing, context["parts"], block.shared)
        if canonical is not reply.drawing:
            reply = reply.model_copy(update={"drawing": canonical})
            record["normalized_pin_edges"] = attempt
        placements = {p.ref: p.part for p in reply.drawing.placements}
        if block.ldo_role == "none" and load_envelope.task_requires_proof(inputs.task):
            unexpected = sorted({code for code in placements.values()
                                 if load_envelope.LDO.search(design["materials"][code]["ratings"])
                                 and load_envelope.regulator_like(
                                     materials.parts[code], PartEvidence.model_validate(design["materials"][code]))})
            if unexpected:
                raise DesignError("本块未承担稳压器放置，不能把其他图页的稳压器接入本块：" + "、".join(unexpected)
                                  + "；如必须迁移实体器件，请提交跨页接口修订。")
        if load_envelope.needed(inputs.task, block):
            if issues := list(load_envelope.explicit_cap_conflicts(placements, [n.pins for n in reply.drawing.nets],
                    design["materials"], record.get("ldo_operating_evidence", {}), materials.parts,
                    [n.name for n in reply.drawing.nets])):
                repeated = record.get("ldo_output_conflicts") == issues
                record["ldo_output_conflicts"] = issues
                if repeated and not record.get("ldo_output_sourcing_requested") and (
                        block_rounds(record, "materials") < state["max_schematic_rounds"]):
                    # The same actual part/endpoint conflict survived redraw.
                    # Ask for capability evidence, not a fabricated exact MPN.
                    record["ldo_output_sourcing_requested"] = True
                    record["requested"] = [*issues, "这是器件电气条件，不是用户指定物料；请核实可用输出电容规格。"]
                    record["awaiting_drawing_materials"] = True
                    return {**updates, **save_block(state, block.id, record, action="materials")}
                raise DesignError("稳压器支持器件校核不通过：" + "；".join(issues))
            record.pop("ldo_output_conflicts", None)
            placed = set(placements.values())
            validated = record.get("ldo_operating_evidence", {})
            placed_regulators = {code for code in placed if load_envelope.regulator_like(
                materials.parts[code], PartEvidence.model_validate(design["materials"][code]))}
            witnessed = {code for code, row in validated.items() if row.get("source_witness")}
            if not placed_regulators or (placed_regulators - witnessed):
                raise DesignError("放置的稳压器没有本块已通过的连续轻载工况证据；须使用已验收料号，不能仅增加电容或上拉来代替")
        indicator_polarity.validate(reply.drawing, materials, record.get("verified_led_pad_sources", {}))
        led_note_requested = indicator_polarity.requested(inputs.task)
        if led_note_requested or reply.drawing.verified_pin_notes:
            actual_indicator = any(indicator_polarity.is_led(materials.parts.get(p.part),
                                   design["materials"].get(p.part)) for p in reply.drawing.placements)
            if led_note_requested and block.indicator_role == "none" and actual_indicator:
                raise DesignError("本页只消费其他图页的接口，不得重复放置 LED；如需迁移实体器件，先修订功能块归属。")
            drawing = indicator_polarity.annotate(reply.drawing, materials, record.get("verified_led_pad_sources", {}),
                        required=led_note_requested and (indicator_polarity.owns_indicator(block) or actual_indicator))
            reply = reply.model_copy(update={"drawing": drawing})
        for substitution in record.get("material_substitutions", []):
            if refs := substitution.get("refs"):
                approved = substitution["lcsc_part"]
                placements = {p.ref: p.part for p in reply.drawing.placements}
                if any(placements.get(ref) != approved for ref in refs):
                    raise DesignError(f"换型 {approved} 必须保留并覆盖已核准位号：" + "、".join(refs))
        assembly.validate_drawing(record, reply.drawing)
        material_usage.validate_retained(record, reply.drawing)
        if findings := ads8588s_findings(block, reply.drawing, context["parts"]):
            raise DesignError("；".join(findings))
        strap_repair.validate_retained_profile(record, block, reply.drawing, materials)
        spi_clock.validate_guard(record, reply.drawing)
        feedback.validate_drawing(record, reply.drawing, materials)
        validate_placement_constraints(record, reply.drawing)
        for net, ref, pin in record.get("redraw_ports", []):
            drawn = next((n for n in reply.drawing.nets if n.shared and n.name == net), None)
            if drawn is not None and (ref, pin) not in drawn.pins:
                raise DesignError(f"{net} 须连接修订确认的真实端点 {ref}.{pin}，不能仅添标签或换接其他引脚。")

        if seal_record and frozen_geometry.electrical_digest(reply.drawing) != seal_record["electrical"]:
            raise DesignError("排版改变了冻结电路的物料或引脚，未保存图页")
        fresh_seal = None
        if (not seal_record and not (strap or usage) and inputs.schematic is None and not inputs.layout_only
                and state.get("kicad") and frozen_geometry.electrical_ready(block, reply.drawing, materials)):
            # Lock the electrical input independently of the positions used for the first render.
            pin_contracts.validate_drawing(reply.drawing, materials)
            fresh_seal = frozen_geometry.seal(folder, block, plan, context["parts"], reply.drawing, attempt)
        changed = drawing_digest(reply.drawing) != source_digest

        def preflight(candidate, refs):
            if seal_record:
                if not state.get("kicad"):
                    raise DesignError("冻结电路排版须使用 KiCad 原生网表核验")
                verification = {"verified_sheets": []}
                verify_candidate_pages(state["kicad"], candidate, refs, block, reply.drawing, verification)
                record["frozen_geometry_verified"] = verification["verified_sheets"]
            if usage:
                material_usage.verify_redraw(state, block, record, usage, reply, candidate, refs)
            elif strap:
                strap_repair.verify_recovery(state, block, reply, audit, candidate, refs)
            if changed:
                # Compare the final model, after every normalization and verified
                # annotation, to the raw response. Preserve both artifacts.
                path = drawing_report(inputs.output, block, {**record, "drawing_response": attempt,
                                                             "canonical_drawing_response": attempt})
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(reply.model_dump_json(indent=2), encoding="utf-8")
                except OSError as error:
                    raise DesignError(f"最终规范化绘图回执无法保存：{path.name} · {error}") from error
                record["canonical_drawing_response"] = attempt

        try:
            snapshot, references = commit_block(project, state["snapshot"], plan, block, reply.drawing, materials,
                                                previous_refs=record.get("references"),
                                                instance_strap_moves=record.get("instance_strap_moves"),
                                                before_write=preflight if strap or usage or changed or seal_record else None)
        except StubConflict as conflict:
            if strap or usage:
                raise  # A selected historical draft does not authorize unrelated movement.
            # By the time the real renderer raises StubConflict, all physical pins
            # and NCs have been validated. Do not send the circuit to a new design call.
            if fresh_seal:
                record["frozen_geometry"] = fresh_seal
            reply, snapshot, references = recover_clearance(state, plan, block, reply, record, conflict)
        if strap:
            record.update(drawing_response=attempt, strap_repairs=[audit])
        if usage:
            record.update(drawing_response=attempt)
            record.pop("pending_usage_redraw")
        write_library_tables(state, snapshot)
    except AgentUnavailable:
        raise
    except BlockInterfaceMismatch as error:
        if usage:
            return save_block(state, block.id, record, action="drawing", status="failed",
                              failed_stage="draw_function_block", reason=f"{block.id}：{error}")
        # A local redraw cannot decide whether the plan or the draft is wrong. Give that
        # decision (and the actual rejected draft) to the interface agent on the first mismatch.
        disputed = {concrete_net(net, block, copy) for net in error.networks for copy in range(block.copies)}
        owners = {name: set() for name in sorted(disputed)}
        for peer in plan.blocks:
            for copy in range(peer.copies):
                for net in peer.shared:
                    name = concrete_net(net, peer, copy)
                    if name in owners:
                        owners[name].add(peer.id)
        mismatch = {
            "attempt": attempt, "missing": error.missing, "extra": error.extra,
            "declared": block.shared, "drawn": sorted(net.name for net in reply.drawing.nets if net.shared),
            "draft_parts": {p.ref: p.part for p in reply.drawing.placements},
            "draft_units": {ref: sorted({p.unit for p in reply.drawing.placements if p.ref == ref})
                            for ref in {p.ref for p in reply.drawing.placements}},
            "draft_nets": [net.model_dump(mode="json") for net in reply.drawing.nets],
            "no_connects": [list(pin) for pin in reply.drawing.no_connects],
            "owners": {name: sorted(ids) for name, ids in owners.items()},
        }
        issue = InterfaceIssue(reason=str(error), networks=error.networks)
        return {**updates, **request_interface_repair(state, block.id, record, issue, draft_mismatch=mismatch)}
    except RecoverableStageError as error:
        decision = recovery_decision(error, record.get("drawing_recovery"),
                                     revision=record.get("drawing_revision_start", 0), attempt=attempt)
        record["drawing_recovery"] = decision
        if decision["route"] == "repair_candidate" and not (strap or usage):
            return {**updates, **retry_block(state, block.id, record, "drawing", str(error))}
        explanation = {
            "verify_evidence": "电源角色证据待核实，停在绘图检查点，不重绘",
            "check_stalled_repair": "同一校验阻塞的端点与电气证据未变化，停止重复重绘",
            "repair_candidate": "显式修复未通过校验，保留原图",
        }[decision["route"]]
        record["drawing_findings"] = [str(error)]
        status = "failed" if inputs.autonomy == 3 or strap or usage else "needs_human_review"
        if progress := inputs.review_progress:
            progress(f"{block.id} · {explanation}")
        return {**updates, **save_block(state, block.id, record, action="drawing", status=status,
                    failed_stage="draw_function_block", reason=f"{block.id}：{explanation} · {error}")}
    except DesignError as error:
        if strap or usage:
            # Never fall through to an unrelated agent redraw after a rejected explicit operation.
            record["drawing_findings"] = [str(error)]
            return save_block(state, block.id, record, action="drawing", status="failed",
                              failed_stage="draw_function_block", reason=f"{block.id}：{error}")
        return {**updates, **retry_block(state, block.id, record, "drawing", str(error))}
    queue = state["block_queue"][1:]
    record.pop("redraw_ports", None)
    record.pop("pin_repair_parts", None)
    record.pop("feedback_guard", None)
    record.pop("spi_clock_guard", None)
    record.pop("drawing_reuse", None)
    if previous_seal := record.pop("frozen_geometry", None) or fresh_seal:
        record["geometry_contract"] = {**previous_seal, "sheets": list(references),
                                       "native_preflight": bool(seal_record or record.get("placement_preflight", {}).get("attempt") == attempt)}
    record.pop("retry_drawing_feedback", None)
    record.update(status="saved", sheets=list(references), references=references, renderer_revision=RENDERER_REVISION,
                  drawing_digest=drawing_digest(reply.drawing),
                  sheet_digests={file: sha256(snapshot.files[Path(file)].source.encode("utf-8")).hexdigest()
                                for file in references}, summary=reply.summary, drawing_findings=[])
    if inputs.review_progress:
        inputs.review_progress(f"{block.title} · 已保存 {len(references)} 张图页")
    return {**updates, **save_block(state, block.id, record, action=next_block_action(state["block_records"], queue),
                                 block_queue=queue, snapshot=snapshot, ai_summary=reply.summary, revise_schematic=False,
                                 erc=None, schematic_review=None, artifacts=unverified_artifacts(state.get("artifacts", {})))}


def unmatched_changes(plan: BlockPlan, proposed: list[Block]) -> dict:
    accepted, candidate = shared_sheet_owners(plan.blocks), shared_sheet_owners(proposed)
    def sheets(owners):
        return [{"block": block, "copy": copy} for block, copy in sorted(owners)]
    return {net: {"accepted_owners": sheets(accepted.get(net, set())), "candidate_owners": sheets(owners)}
            for net, owners in sorted(candidate.items()) if len(owners) < 2}


def repeated_port_review(plan: BlockPlan, block: Block, mismatch: dict) -> dict:
    # Literal names are replicated unchanged. Placeholder nets may instead designate different
    # controls on different copies. Do not guess which was intended from a name or part number.
    fixed = sorted({net for net in mismatch.get("missing", []) if net in block.shared and concrete_net(net, block, 0) == net})
    if block.copies < 2 or not fixed:
        return {}
    owners = shared_sheet_owners(plan.blocks)
    return {"copies": block.copies, "required_on_every_copy": fixed,
            "owners": {net: [{"block": bid, "copy": copy} for bid, copy in sorted(owners.get(net, set()))]
                       for net in fixed}}


def checked_redraw_ports(reply: RedrawOnly, review: dict, mismatch: dict, library: dict) -> list[list[str]]:
    required = set(review["required_on_every_copy"])
    bindings = sorted([item.net, item.ref, item.pin] for item in reply.shared_endpoints)
    if len(bindings) != len(required) or {net for net, _, _ in bindings} != required:
        raise DesignError("重复图页的固定共享网络必须逐网给出本模板上的真实位号和引脚（shared_endpoints）："
                          + ", ".join(sorted(required)) + "。悬空标签不能充当端点；若端点因副本而异请修订共享计划。")
    used: dict[tuple[str, str], set[str]] = {}
    for declared in mismatch.get("draft_nets", []):
        for ref, pin in declared["pins"]:
            used.setdefault((ref, pin), set()).add(declared["name"])
    observed = set(used) | {tuple(pin) for pin in mismatch.get("no_connects", [])}
    seen = set()
    for net, ref, pin in bindings:
        target = (ref, pin)
        code = mismatch.get("draft_parts", {}).get(ref)
        pins = library.get(code, {}).get("pins", [])
        units = mismatch.get("draft_units", {}).get(ref)
        valid_pin = any(str(p["number"]) == pin and p.get("style", 0) <= 1 and (
            not p.get("unit") or (p["unit"] in units if units is not None else target in observed)) for p in pins)
        if not valid_pin or target in seen or used.get(target, set()) - {net}:
            raise DesignError(f"{net}：{ref}.{pin} 不属于可用的已核验端点，不能占用另一个网络或复用同一引脚。")
        seen.add(target)
    return bindings


def repair_block_interface(state: State) -> dict:
    inputs, plan, block, record, attempt, folder = block_state(state, "interface")
    record["interface_attempt"] = attempt
    issue = InterfaceIssue.model_validate(record["interface_issue"])
    evidence = state["schematic_design"]["materials"]
    context = {"task": inputs.task, "current_block": block.id, "issue": issue.model_dump(mode="json"),
               "plan": plan.model_dump(mode="json"), "findings": record.get("interface_findings", []),
               "saved_blocks": [key for key, item in state["block_records"].items() if item.get("sheets")],
               "verified_parts": {code: evidence[code] for code in record.get("codes", [])},
               "physical_pins": block_library(state["materials"], record.get("codes", []))}
    if mismatch := record.get("draft_mismatch"):
        context["draft_mismatch"] = mismatch
        if port_review := repeated_port_review(plan, block, mismatch):
            context["endpoint_review"] = {**port_review, "last_redraw_endpoints": record.get("redraw_ports", [])}
    rejected = record.get("rejected_candidate")
    if rejected:
        context["rejected_candidate"] = rejected
    elif previous := record.get("last_interface_proposal"):
        context["previous_repair"] = previous
    try:
        reply = revise_interface(state["agent_backends"]["schematic_design"], context, folder, inputs.output, attempt)
        record["last_interface_proposal"] = reply.model_dump(mode="json")
        record.pop("rejected_candidate", None)
        if isinstance(reply, RedrawOnly):
            if not record.get("draft_mismatch"):
                raise DesignError("没有绘图校验记录，不能把物料或接口冲突改为仅重绘")
            # This branch has no plan-changing fields. No textual equality check
            # and no path to apply echoed interface prose or design decisions.
            if review := context.get("endpoint_review"):
                ports = checked_redraw_ports(reply, review, mismatch, context["physical_pins"])
                if ports == record.get("redraw_ports"):
                    raise DesignError("相同端点方案重绘后仍不符合接口，请诊断模板/对端声明，不能原样重放。")
                record["redraw_ports"] = ports
                # Do not forward arbitrary prose such as a request for floating label stubs.
                instruction = "按核验端点连接模板图；禁止空标签或虚拟负载：" + "，".join(
                    f"{net} → {ref}.{pin}" for net, ref, pin in ports)
            else:
                instruction = reply.drawing_feedback
            feedback = f"{issue.reason} · 接口保留，重绘要求：{instruction}"
            record["interface_findings"] = []
            record.pop("last_interface_proposal", None)
            record.pop("draft_mismatch", None)
            # No fresh drawing budget for an unchanged plan. Success still requires commit_block.
            return retry_block(state, block.id, record, "drawing", feedback)
        original = {item.id: item for item in plan.blocks}
        edits = {item.id: item for item in reply.blocks}
        if len(edits) != len(reply.blocks) or edits.keys() - original.keys():
            raise DesignError("接口修订只能引用已有功能块，每个功能块只返回一项修改")
        if reply.base == "rejected_candidate":
            if not rejected:
                raise DesignError("没有本轮接口冲突对应的被拒方案，请从 accepted_plan 提交完整修订")
            raw = rejected["proposal"]
            prior = InterfaceRepairReply.model_validate({"repair": raw} if "kind" in raw else raw).repair
            if not isinstance(prior, InterfaceRepair):
                raise DesignError("被拒候选必须是接口变更，而非重绘意见")
            edits = {**{item.id: item for item in prior.blocks}, **edits}
        proposed = plan.model_dump(mode="json")
        for item in proposed["blocks"]:
            if edit := edits.get(item["id"]):
                item.update(scope=edit.scope, shared=edit.shared)
        proposed.update(interface=reply.interface, decisions=[item.model_dump(mode="json") for item in reply.decisions])
        try:
            revised = BlockPlan.model_validate(proposed)
        except ValidationError as error:
            # Do not admit invalid candidates into block_plan or write any sheets. Keep a
            # complete normalized edit set scoped to this issue for the next bounded round.
            inspected = [Block.model_validate(item) for item in proposed["blocks"]]
            if unmatched := unmatched_changes(plan, inspected):
                candidate = reply.model_copy(update={"base": "accepted_plan", "blocks": list(edits.values())})
                record["rejected_candidate"] = {"proposal": candidate.model_dump(mode="json"),
                                                "unmatched_nets": unmatched}
                reason = f"unmatched: {', '.join(unmatched)}；共享网络缺少第二张图页，候选方案未应用"
                raise DesignError(reason) from error
            raise
        design_revision.guard_plan(state, revised)
        rail_revision.guard_plan(state, revised)
        changed = {item.id for item in revised.blocks if item != original[item.id]}
        if not changed:
            raise DesignError("接口修订未变更任何功能块的范围或共享网络")
        if mismatch:
            relevant_blocks = {block.id} | {owner for owners in mismatch["owners"].values() for owner in owners}
            if not changed.intersection(relevant_blocks):
                raise DesignError("接口修订未涉及报错的功能块或争议网络的端点")
        if findings := acquisition_findings(inputs.task, revised):
            raise DesignError(findings[0])
    except AgentUnavailable:
        raise
    except (DesignError, ValidationError) as error:
        return retry_block(state, block.id, record, "interface", str(error))

    records = {**state["block_records"], block.id: record}
    record["interface_findings"] = []
    record.pop("last_interface_proposal", None)
    record.pop("draft_mismatch", None)
    affected = changed | {block.id}
    for key in affected:
        item = dict(records.get(key, {}))
        item.pop("redraw_ports", None)
        used = item.get("drawing_attempt", 0)
        limit = state["max_schematic_rounds"]
        # A validated change of contract needs an initial draft AND a chance to
        # act on its validation result. Only give the minimum credit to changed
        # blocks, not a full reset; the interface attempt count remains bounded.
        minimum = min(limit, 2 if key in changed else 1)
        item["drawing_revision_start"] = max(item.get("drawing_revision_start", 0), used - limit + minimum)
        item.pop("frozen_geometry", None)  # An accepted interface change starts a new design.
        item.pop("retry_drawing_feedback", None)  # The underlying contract changed.
        item["drawing_findings"] = [f"共享接口已修订 · {issue.reason}"]
        if key in edits and edits[key].missing_materials:
            item["requested"] = list(dict.fromkeys([*item.get("requested", []), *edits[key].missing_materials]))
            item["materials_revision_start"] = item.get("materials_attempt", 0)
        records[key] = item
    pending = affected | set(state["block_queue"])
    queue = [item.id for item in revised.blocks if item.id in pending]
    design = {**state["schematic_design"], "decisions": proposed["decisions"]}
    write_block_report(inputs.output, proposed, records, queue[0], evidence)
    if inputs.review_progress:
        changed_blocks = ", ".join(key for key in queue if key in affected)
        inputs.review_progress(f"Agent 已修正共享接口，接下来更新 {len(affected)} 个相关功能块 · {changed_blocks}")
    return {"block_plan": proposed, "block_records": records, "block_queue": queue,
            "block_action": next_block_action(records, queue), "schematic_design": design,
            "erc": None, "schematic_review": None, "artifacts": unverified_artifacts(state.get("artifacts", {}))}


def repair_saved_blocks(state: State, stage: str, reason: str, findings: list[tuple[str, str, bool]],
                        *, pin_drawings: dict | None = None, template_messages: set[str] | None = None) -> dict:
    records = {key: dict(value) for key, value in state["block_records"].items()}
    owners = {file: key for key, record in records.items() for file in record.get("sheets", [])}
    affected = set()
    for file, message, material in findings:
        file = file.replace("\\", "/")
        key = owners.get(file)
        if key is None:
            continue
        record = records[key]
        hashes = record.get("sheet_digests", {})
        if hashes and any(Path(name) not in state["snapshot"].files or sha256(
                state["snapshot"].files[Path(name)].source.encode("utf-8")).hexdigest() != digest
                          for name, digest in hashes.items()):
            # A project-level edit changed at least one instance. Regenerating the
            # whole template here would overwrite that work; use the bounded edit fallback.
            continue
        phase = "materials" if material else "drawing"
        if block_rounds(record, phase) >= state["max_schematic_rounds"]:
            continue
        selected = set(re.findall(r"\b[A-Za-z]+[1-9][0-9]*\b", message, flags=re.ASCII))
        labels = [f"{placed} → {ref}" for ref, placed in record.get("references", {}).get(file, {}).items()
                  if placed != ref and placed in selected]
        if labels and message not in (template_messages or ()):
            message += f"（草稿位号 {', '.join(labels)}）"
        if pin_drawings and file in pin_drawings:
            inverse = {placed: ref for ref, placed in record["references"][file].items()}
            record["pin_repair_parts"] = {inverse[p["ref"]]: p["part"] for p in pin_drawings[file]["placements"]
                                          if p["part"] in pin_contracts.CONTRACTS}
            message += "；仅纠正接错的引脚，保留所有原器件、位号、布局及无关连线。"
        record["drawing_findings"] = list(dict.fromkeys([*record.get("drawing_findings", []), message]))
        if material:
            record["requested"] = list(dict.fromkeys([*record.get("requested", []), message]))
        affected.add(key)
    if not affected:
        status = "failed" if state["inputs"].autonomy == 3 else "needs_human_review"
        return {"status": status, "failed_stage": stage, "reason": reason}
    queue = [block.id for block in BlockPlan.model_validate(state["block_plan"]).blocks if block.id in affected]
    write_block_report(state["inputs"].output, state["block_plan"], records, queue[0],
                       state["schematic_design"]["materials"])
    return {"block_queue": queue, "block_records": records, "block_action": next_block_action(records, queue)}


def edit_schematic_with_ai(state: State) -> dict:
    if design_revision.locked(state):
        return design_revision.hold("edit_schematic_with_ai")
    inputs, project, materials = state["inputs"], state["schematic_project"], state["materials"]
    attempt = state.get("edit_attempt", state.get("schematic_draft", 0)) + 1
    max_rounds = state["max_schematic_rounds"]
    if attempt > max_rounds:
        return schematic_feedback(state, "原理图已达到修订上限", state.get("schematic_feedback", []),
                                  stage="edit_schematic_with_ai", retry=False)
    artifacts = state["artifacts"].copy()
    edits = f"reports/schematic-edits-{attempt:02d}.json"
    log = f"reports/schematic-ai-{attempt:02d}.log"
    result: State = {"artifacts": artifacts, "schematic_draft": attempt, "edit_attempt": attempt,
                     "revise_schematic": False}
    previous = state.get("schematic_design", {})
    evidence = previous.get("materials", {}).copy()
    available = set(materials.parts)
    design = None
    constraints = {"schematic_only": inputs.schematic_only}
    if "block_plan" in state:
        constraints["accepted_block_interfaces"] = [
            {field: item[field] for field in ("id", "copies", "channels_per_copy", "first_channel", "shared")}
            for item in state["block_plan"]["blocks"]]
    if not inputs.schematic_only:
        constraints.update(rules=inputs.rules.model_dump(), placements=inputs.placement_overrides)
    if inputs.review_progress:
        inputs.review_progress(f"原理图绘图 · 第 {attempt}/{max_rounds} 轮")
    try:
        response = draft_schematic(
            project, state["snapshot"], inputs.task, state["kicad"].reports, state["agent_backends"]["schematic_design"],
            materials=materials, board_constraints=constraints, previous_design=previous,
            feedback=state.get("schematic_feedback", []), layout_only=inputs.layout_only,
            autonomy=inputs.autonomy, attempt=attempt, max_rounds=max_rounds,
        )
        problems = []
        for item in response.materials:
            refs = ", ".join(item.refs)
            try:
                imported = materials.import_part(item.lcsc_part)
                if item.mpn.casefold() != imported.mpn.casefold():
                    raise DesignError(f"{item.lcsc_part} 对应 {imported.mpn}，绘图回执给出 {item.mpn}")
            except AgentUnavailable:
                raise
            except DesignError as error:
                problems.append(f"{refs} · {error}")
                continue
            materials.register(imported)
            evidence[item.lcsc_part] = item.model_dump(mode="json")
        summary = response.summary
        design = {"round": attempt, "summary": summary, "materials": evidence, "applied": False,
                  "decisions": [item.model_dump(mode="json") for item in response.decisions],
                  "remaining_work": response.remaining_work, "blocked_inputs": response.blocked_inputs,
                  "research_requests": response.research_requests}
        if problems:
            raise DesignError("；".join(problems))
        if response.drawing and any(item.part not in available for item in response.drawing.placements):
            # The next call will see the imported pin mapping, rather than committing guessed pin numbers.
            if missing := {item.part for item in response.drawing.placements} - materials.parts.keys():
                raise DesignError(f"绘图引用了未提供来源记录的料号：{', '.join(sorted(missing))}")
            todo = ["按已导入符号的真实引脚数据放置器件和连线。"]
            response = response.model_copy(update={"drawing": None, "remaining_work": todo})
            design.update(remaining_work=todo, summary="已导入器件，等待按工程库引脚绘制。")
            summary = design["summary"]
        snapshot = apply_draft(project, state["snapshot"], response, materials=materials, layout_only=inputs.layout_only)
        write_library_tables(state, snapshot)
        design["applied"] = True
        result.update(snapshot=snapshot, ai_summary=summary, erc=None, schematic_review=None, schematic_feedback=[])
        result["artifacts"] = artifacts = unverified_artifacts(artifacts)
        if response.blocked_inputs:
            result.update(schematic_feedback({**state, **result}, "原理图仍有待解决的设计输入，见绘图记录",
                                             response.blocked_inputs, stage="edit_schematic_with_ai",
                                             retry=inputs.autonomy == 3))
        elif response.remaining_work:
            result.update(schematic_feedback({**state, **result}, "原理图达到修订上限，见绘图记录",
                                             [*response.remaining_work, *response.research_requests],
                                             stage="edit_schematic_with_ai"))
        elif response.research_requests:
            result.update(schematic_feedback({**state, **result}, "原理图仍需核验新器件，见绘图记录",
                                             response.research_requests, stage="edit_schematic_with_ai"))
    except AgentUnavailable as error:
        result.update(status="error", failed_stage="edit_schematic_with_ai", reason=str(error))
    except AgentError as error:
        guidance = (f"上一次模型调用未完成（{type(error).__name__}）：{error}。"
                    "请在下一轮缩小单次改动范围，先完成一个可验证的部分，并返回完整 JSON 回执。")
        result.update(schematic_feedback({**state, **result}, f"模型调用失败：{error}", [guidance],
                                         stage="edit_schematic_with_ai"))
    except DesignError as error:
        result.update(schematic_feedback({**state, **result}, str(error), [str(error)], stage="edit_schematic_with_ai"))
    finally:
        if design:
            report = inputs.output / DESIGN_REPORT
            pending = report.with_suffix(".json.tmp")
            record = {"task": inputs.task, **design, "feedback": result.get("schematic_feedback", [])}
            pending.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            pending.replace(report)
            artifacts["schematic_design"] = DESIGN_REPORT
            result["schematic_design"] = design
        for key, path in (("ai_edits", edits), ("schematic_ai_log", log)):
            if (inputs.output / path).is_file():
                artifacts[key] = path
    return result


def _template_repairs(state: State, stage: str) -> dict:
    if "block_plan" not in state or not state.get("block_records"):
        return {}
    plan = BlockPlan.model_validate(state["block_plan"])
    inputs = state["inputs"]
    drawings = review_block_drawings(inputs.output, plan, state["block_records"], state["snapshot"])
    repairs = saved_ads8588s_findings(plan, state["block_records"], drawings, state["materials"])
    issues, guards = feedback.saved_findings(plan, state["block_records"], drawings, state["materials"])
    clock = spi_clock.saved_contract(plan, state["block_records"], drawings, state["materials"])
    if not repairs and not issues and not clock:
        return {}
    reasons = []
    if repairs:
        reasons.append("ADS8588S 采集模板违反器件数量、量程或独立物理端点约束")
    if issues:
        reasons.append("可编程增益模板存在未核实的直流反馈档位")
        repairs.extend(issues)
        state = {**state, "block_records": {key: {**row, "feedback_guard": guards[key]} if key in guards else row
                                           for key, row in state["block_records"].items()}}
    if "blocked" in clock and not repairs:
        return {"status": "failed" if inputs.autonomy == 3 else "needs_human_review",
                "failed_stage": stage, "reason": clock["blocked"]}
    if "repair" in clock:
        reasons.append("SPI2 接收端缺少共享时钟输入")
        key = clock["block"]
        row = {**state["block_records"][key], "spi_clock_guard": clock["guard"]}
        state = {**state, "block_records": {**state["block_records"], key: row}}
        repairs.append(clock["repair"])
        issues.append(clock["repair"])
    reason = "；".join(reasons)
    if inputs.review_progress:
        inputs.review_progress(reason + "；只将受影响的功能块送回绘图。")
    return repair_saved_blocks(state, stage, reason, repairs,
                               template_messages={message for _, message, _ in issues})


def review_schematic(state: State) -> dict:
    if proposal := state.get("pending_power_topology_revision"):
        try:
            snapshot, records, report = reference_power_revision.complete(state, proposal)
        except (DesignError, OSError, ValueError, KeyError) as error:
            return {"pending_power_topology_revision": None, "status": "needs_human_review",
                    "failed_stage": "review_schematic", "reason": f"功率回路修订未通过：{error}"}
        inputs = state["inputs"]
        progress = inputs.review_progress
        artifacts = unverified_artifacts(state["artifacts"])
        artifacts.pop("reference_power_topology", None)
        reason = "已验证功率开关回路修订；输入/输出电容、反馈补偿和整图尚未复核"
        if progress:
            progress(reason)
        write_block_report(inputs.output, state["block_plan"], records, None, state["schematic_design"]["materials"])
        return {"pending_power_topology_revision": None, "status": "needs_human_review",
                "failed_stage": "review_schematic", "reason": reason, "snapshot": snapshot, "block_records": records,
                "artifacts": {**artifacts, "reference_power_revision": report}, "erc": None, "schematic_review": None}
    address_update = {}
    if proposal := state.get("pending_resistor_order_revision"):
        try:
            snapshot, records, design, report = resistor_order_revision.complete(state, proposal)
        except (DesignError, OSError, ValueError, KeyError) as error:
            return {"pending_resistor_order_revision": None, "status": "needs_human_review",
                    "failed_stage": "review_schematic", "reason": f"订货码修订未通过：{error}"}
        address_update = {"pending_resistor_order_revision": None, "snapshot": snapshot, "block_records": records,
                          "schematic_design": design, "erc": None, "schematic_review": None,
                          "artifacts": {**unverified_artifacts(state["artifacts"]), "resistor_order_revision": report}}
        state = {**state, **address_update}
        inputs = state["inputs"]
        if inputs.review_progress:
            inputs.review_progress("原生网表核实订货码已修正，整套接线不变，开始复审")
        write_block_report(inputs.output, state["block_plan"], records, None, design["materials"])
    if proposal := state.get("pending_power_application_revision"):
        try:
            snapshot, records, report = reference_power_application.complete(state, proposal)
        except (DesignError, OSError, ValueError, KeyError) as error:
            return {"pending_power_application_revision": None, "status": "needs_human_review",
                    "failed_stage": "review_schematic", "reason": f"参考应用修订未通过：{error}"}
        address_update = {"pending_power_application_revision": None, "snapshot": snapshot, "block_records": records,
                          "artifacts": {**unverified_artifacts(state["artifacts"]), "reference_power_application": report},
                          "erc": None, "schematic_review": None}
        state = {**state, **address_update}
        inputs = state["inputs"]
        if inputs.review_progress:
            inputs.review_progress("参考反馈与电容支路已按原生网表局部核对，开始整图复审")
        write_block_report(inputs.output, state["block_plan"], records, None, state["schematic_design"]["materials"])
    if proposal := state.get("pending_address_revision"):
        try:
            snapshot, records, report = i2c_address_revision.complete(state, proposal)
        except (DesignError, OSError, ValueError, KeyError) as error:
            return {"pending_address_revision": None, "status": "needs_human_review",
                    "failed_stage": "review_schematic", "reason": f"I²C 实例地址修订未通过：{error}"}
        address_update = {"pending_address_revision": None, "snapshot": snapshot, "block_records": records,
                          "artifacts": {**unverified_artifacts(state["artifacts"]), "i2c_address_revision": report},
                          "erc": None, "schematic_review": None}
        state = {**state, **address_update}
        progress = state["inputs"].review_progress
        if progress:
            progress(f"{proposal['ref']} · 已按实际网表仅修订实例地址为 {proposal['address']}，重新审核整图")
        write_block_report(state["inputs"].output, state["block_plan"], records, None,
                           state["schematic_design"]["materials"])
    if hold := rail_revision.verify_seal(state, "review_schematic"):
        return {**address_update, **hold}
    if hold := design_revision.verify_seal(state, "review_schematic"):
        return {**address_update, **hold}
    if repairs := _template_repairs(state, "review_schematic"):
        return {**address_update, **repairs}
    try:
        replay = replay_geometry(state)
    except DesignError as error:
        return {**address_update, "failed_stage": "review_schematic", "reason": str(error),
                "status": "failed" if state["inputs"].autonomy == 3 else "needs_human_review"}
    if replay:
        if "snapshot" in replay:
            replay["artifacts"] = unverified_artifacts(state["artifacts"])
        state = {**state, **replay}
        write_block_report(state["inputs"].output, state["block_plan"], state["block_records"], None,
                           state["schematic_design"]["materials"])
    update = _erc_metadata(state, "review_schematic")
    if update.get("status"):
        return {**address_update, **replay, **update}
    return {**address_update, **replay, **update, **_review_current_schematic({**state, **update})}


def _erc_metadata(state: State, stage: str) -> dict:
    try:
        update = reconcile_erc(state)
    except (DesignError, OSError, ValueError, KeyError, TypeError, IndexError) as error:
        return {"status": "needs_human_review", "failed_stage": stage, "reason": f"ERC 元数据核验终止：{error}"}
    if update:
        update["artifacts"] = unverified_artifacts(update["artifacts"])
    return update


def _verified_board_review_routes(state, design):
    """Derive narrow review routing from the accepted, already seal-verified source page."""
    validation = design.get("power_validation", {})
    if not state["inputs"].schematic_only or validation.get("release_status") != "blocked":
        return {}
    carried = validation.get("unqualified_prior_findings", [])
    items = validation.get("validation_items", [])
    if (len(carried) != 1 or carried[0].get("id") != "pending" or carried[0].get("verdict") != "unresolved"
            or carried[0].get("pending_validation") != "pulse_coordination"
            or sum(x.get("id") == "pulse_coordination" for x in items) != 1 or not validation.get("audit")):
        return {}
    sources = []
    for key, record in state.get("block_records", {}).items():
        seal = record.get("design_revision", {})
        if (seal.get("status") == "reviewed" and seal.get("audit") == validation["audit"]
                and seal.get("finding", {}).get("block") == key and len(record.get("sheets", [])) == 1):
            sources.extend(record["sheets"])
    return {sources[0]: {"support_circuits": "pulse_coordination"}} if len(sources) == 1 else {}


def check_reference_power(state: State, netlist: Path, artifacts: dict, stage: str) -> dict:
    """Re-prove physical switching loops at release as well as before AI review."""
    inputs, project = state["inputs"], state["schematic_project"]
    topology = reference_power.inspect(load_netlist_xml(netlist), state["materials"],
                 decoupling.component_owners(state["snapshot"], project.name))
    witness = {"netlist_sha256": sha256(netlist.read_bytes()).hexdigest(), "branches": topology}
    (inputs.output / reference_power.REPORT).write_text(
        json.dumps(witness, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    artifacts["reference_power_topology"] = reference_power.REPORT
    blockers = [f"{r['ref']} · {i['reason']}" for r in topology for i in r["issues"]]
    if not blockers:
        return {}
    reason = "原生网表未通过原厂电源参考拓扑核查：" + "；".join(blockers)
    if inputs.review_progress:
        inputs.review_progress(reason)
    return {"status": "needs_human_review", "failed_stage": stage, "reason": reason,
            "artifacts": {k: v for k, v in artifacts.items() if k != "schematic_review"},
            "schematic_review": None}


def check_resistor_order_values(state: State, netlist: Path, artifacts: dict, stage: str) -> dict:
    inputs, project = state["inputs"], state["schematic_project"]
    native = load_netlist_xml(netlist)
    owners = decoupling.component_owners(state["snapshot"], project.name)
    findings = resistor_order_values.inspect(native, state["materials"].parts, owners)
    witness = {"netlist_sha256": sha256(netlist.read_bytes()).hexdigest(), "mismatches": findings}
    (inputs.output / resistor_order_values.REPORT).write_text(
        json.dumps(witness, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    artifacts["resistor_order_values"] = resistor_order_values.REPORT
    if not findings:
        return {}
    reason = "原生BOM与原厂订货码阻值不一致：" + "；".join(
        f"{a['ref']} {a['code']} 图示 {a['drawn']}、实际订货 {a['order_ohm']} Ω" for a in findings)
    if inputs.review_progress:
        inputs.review_progress(reason)
    return {"status": "needs_human_review", "failed_stage": stage, "reason": reason,
            "artifacts": {k: v for k, v in artifacts.items() if k != "schematic_review"}, "schematic_review": None}


def _review_current_schematic(state: State) -> dict:
    inputs, artifacts = state["inputs"], {**state["artifacts"], "schematic_review": REVIEW_REPORT}
    previous = state.get("schematic_design", {})
    design = pin_contracts.reviewed_design(previous, state["materials"], inputs.review_progress)
    if design is not previous:
        state = {**state, "schematic_design": design}
        if "block_plan" in state:
            write_block_report(inputs.output, state["block_plan"], state["block_records"], None, design["materials"])
    templates = {file: key for key, block in state.get("block_records", {}).items()
                 for file in block.get("sheets", [])}
    plan = BlockPlan.model_validate(state["block_plan"]) if templates else None
    drawings = review_block_drawings(inputs.output, plan, state["block_records"], state["snapshot"]) if plan else {}
    templates = {file: key for file, key in templates.items() if file in drawings}
    attempt = state.get("review_attempt", 0) + 1
    spi_witness, component_witness, led_witness, actual_endpoints = {}, {}, {}, {}
    records = state.get("block_records", {})
    led_proofs = {code: proof for row in records.values()
                  for code, proof in row.get("verified_led_pad_sources", {}).items()}
    has_ldo_proof = any(r.get("ldo_operating_evidence") for r in records.values())
    supply_facts = {}
    application_witness = {}
    has_supply_profile = bool(plan) and any(contract.footprint_pattern and code in state["materials"].parts
                             for code, contract in pin_contracts.CONTRACTS.items())
    bus_known = bool(plan and bus_straps.applicable(state["materials"]))
    reference_power_known = bool(plan and reference_power.applicable(state["materials"]))
    resistor_values_known = bool(plan and resistor_order_values.applicable(state["materials"]))
    if plan and (bus_known or led_proofs or has_ldo_proof or has_supply_profile or reference_power_known or resistor_values_known
                 or spi_clock.applicable(state["materials"])
                 or device_witness.applicable(state["materials"])):
        project = state["schematic_project"]
        netlist = state["kicad"].export_netlist(project.output / project.primary, name=f"review-physical-{attempt:02d}")
        if resistor_values_known and (failure := check_resistor_order_values(state, netlist, artifacts, "review_schematic")):
            return failure
        if reference_power_known and (failure := check_reference_power(state, netlist, artifacts, "review_schematic")):
            return failure
        if reference_power_known:
            try:
                application_witness = reference_power_application.witness(state, load_netlist_xml(netlist))
            except (DesignError, OSError, ValueError, KeyError) as error:
                return {"status": "needs_human_review", "failed_stage": "review_schematic",
                        "reason": f"参考应用回执核对失败：{error}"}
        if bus_known:
            checked = bus_straps.inspect(load_netlist_xml(netlist), state["materials"],
                                           decoupling.component_owners(state["snapshot"], project.name))
            bus_report = "reports/i2c-straps.json"
            (inputs.output / bus_report).write_text(json.dumps(checked, ensure_ascii=False, indent=2), encoding="utf-8")
            artifacts["i2c_straps"] = bus_report
            if collisions := checked["collisions"]:
                texts = [f'{", ".join(dev["ref"] for dev in hit["devices"])} 同接 '
                         f'{hit["scl"]}/{hit["sda"]} 且使用同一 7 位地址 {hit["address_7bit"]}'
                         for hit in collisions]
                reason = "I²C 跨页电气检查未通过：" + "；".join(texts) + "。须先修订地址分配，不能仅改排版。"
                if inputs.review_progress:
                    inputs.review_progress(reason)
                return {"status": "needs_human_review", "failed_stage": "review_schematic", "reason": reason,
                        "artifacts": {k: v for k, v in artifacts.items() if k != "schematic_review"},
                        "schematic_review": None}
        if has_supply_profile:
            supply_facts = pin_contracts.supply_witnesses(
                pin_contracts.check_export(project, state["snapshot"], state["materials"], netlist))
        spi_witness = spi_clock.review_witness(state, netlist, inputs.task)
        component_witness = device_witness.export_report(state, netlist)
        if bus_known:
            for device in checked["devices"]:
                component_witness.setdefault(device["sheet"], []).append({"kind": "i2c_address_straps", **device})
        if led_proofs or has_ldo_proof:
            owners = decoupling.component_owners(state["snapshot"], project.name)
            native = load_netlist_xml(netlist)
            actual_endpoints = native_page_endpoints(native, owners)
            if led_proofs:
                led_witness = indicator_polarity.review_witnesses(owners, native, state["materials"], led_proofs)
    report = review_project(
        state["schematic_project"], state["snapshot"], inputs.task,
        design={**design, "board_review_routes": _verified_board_review_routes(state, design),
                "verified_spi_review": spi_witness, "verified_device_review": component_witness,
                "verified_supply_review": supply_facts, "verified_power_application": application_witness,
                "verified_led_review": led_witness, "native_endpoint_review": actual_endpoints,
                "ldo_operating_review": {file: rec["ldo_operating_evidence"]
                    for rec in state.get("block_records", {}).values()
                    if rec.get("ldo_operating_evidence") for file in rec.get("sheets", [])},
                "assembly_accessories": assembly.assembly_bom(state.get("block_records", {})),
                "material_usage": material_usage.by_sheet(state["block_records"], plan) if plan else {}},
        source_sheets=state.get("source_sheets", {}),
        materials=state["materials"],
        backend=state.get("agent_backends", {}).get("schematic_review"),
        progress=inputs.review_progress, attempt=attempt, templates=templates,
        drawings=drawings, max_rounds=state.get("max_schematic_rounds", 1),
    )
    summary = {key: value for key, value in report.items() if key != "results"}
    result = {"schematic_review": summary, "artifacts": artifacts, "review_attempt": attempt,
              "review_retry": False, "review_retries": 0}
    if design is not previous:
        result["schematic_design"] = design
    if reason := report.get("error"):
        if report.get("error_type") == "AgentUnavailable":
            return {**result, "status": "error", "failed_stage": "review_schematic", "reason": reason}
        if report.get("error_type") == "ReviewWitnessConflict" or state.get("review_retries", 0) >= 1:
            status = "failed" if inputs.autonomy == 3 else "needs_human_review"
            return {**result, "status": status, "failed_stage": "review_schematic", "reason": reason}
        if inputs.review_progress:
            inputs.review_progress(f"逐页审核未完成，正在重试审核 Agent · {reason}")
        return {**result, "review_retry": True, "review_retries": state.get("review_retries", 0) + 1}
    blockers = [item for item in report["results"] if item["verdict"] in {"unresolved", "error"}]
    invalid_board = [item for item in blockers if item.get("rejected_board_disposition")]
    if invalid_board:
        # An invalid disposition is a review/evidence issue, not authority to rewire.
        # Repair other concrete circuit findings first; this item still blocks acceptance.
        blockers = [item for item in blockers if not item.get("rejected_board_disposition")]
        if not blockers:
            issues = "；".join(f"第 {item['number']} 页 · {item['check_title']} · {item['finding']}"
                              for item in invalid_board if not item.get("template_page"))
            return {**result, **design_revision.hold(
                "review_schematic", "实板验证回执未获本页证据支持，须复核绑定或工程裕量：" + issues)}
    if blockers:
        # Correct a proven draft mistake locally first. A renderer-only short may
        # propagate across many pages; never ask the agent to redesign all of them.
        if wrong := [item for item in blockers if item.get("pin_origin") == "drawing"]:
            blockers = wrong
        elif any(item.get("pin_origin") == "render" for item in blockers):
            return {**result, "status": "failed" if inputs.autonomy == 3 else "needs_human_review",
                    "failed_stage": "review_schematic", "reason": f"草稿与 KiCad 实际引脚连接不符，见 {REVIEW_REPORT}"}
        findings = [f"第 {item['number']} 页 · {item['check_title']} · {item['finding']}" for item in blockers]
        if "block_plan" in state:
            repairs = [(item.get("file", ""), finding, item["check_id"] in {"component_sources", "component_values"})
                       for item, finding in zip(blockers, findings, strict=True) if not item.get("template_page")]
            reason = f"逐页审核发现 {len(blockers)} 项问题，见 {REVIEW_REPORT}"
            records = state["block_records"]
            sealed = design_revision.locked(state)
            for key, rec in records.items():
                if seal := rec.get("rail_revision"):
                    sealed.add(key)
                    sealed.update(seal.get("owner_evidence", {}))
            sealed_files = {file for key in sealed for file in records.get(key, {}).get("sheets", [])}
            protected = [finding for file, finding, _ in repairs if file in sealed_files]
            if protected:
                return {**result, **design_revision.hold(
                    "review_schematic", "受保护页的原理图问题须走联合复核，不进入单页重绘：" + "；".join(protected))}
            updated = repair_saved_blocks(state, "review_schematic", reason, repairs,
                                          pin_drawings=drawings if wrong else None)
            if wrong:
                # Do not escalate a narrow pin correction to a whole-project rewrite.
                return {**result, **updated}
            return {**result, **edit_repair_fallback(state, updated, reason, findings,
                                                     stage="review_schematic")}
        result.update(schematic_feedback(state, f"逐页审核发现 {len(blockers)} 项问题，见 {REVIEW_REPORT}",
                                         findings, stage="review_schematic"))
        if result.get("revise_schematic"):
            material_findings = [item["finding"] for item in blockers
                                 if item.get("check_id") in {"component_sources", "component_values"}]
            if material_findings:
                result["schematic_design"] = {**state.get("schematic_design", {}),
                                              "research_requests": material_findings}
    return result


def exported_port_findings(state: State, netlist: Path) -> list[tuple[str, str, bool]]:
    """Check physical sheet ownership in the actual export, independent of compact AI drafts."""
    plan = BlockPlan.model_validate(state["block_plan"])
    snap, project = state["snapshot"], state["schematic_project"]
    xml = load_netlist_xml(netlist)
    parts = {c.get("ref") for c in xml.findall("./components/comp")}
    actual = {}
    for n in xml.findall("./nets/net"):
        pins = actual.setdefault(n.attrib["name"], set())
        pins.update((pin.attrib["ref"], pin.attrib["pin"]) for pin in n.findall("node")
                    if pin.attrib["ref"] in parts and not pin.attrib["ref"].startswith("#")
                    and "+no_connect" not in pin.get("pintype", ""))
    by_file = {}
    for page in snap.pages:
        by_file.setdefault(page.file.as_posix(), []).append(page)
    findings = []
    for block in plan.blocks:
        sheets = state["block_records"].get(block.id, {}).get("sheets", [])
        if len(sheets) != block.copies or len(set(sheets)) != block.copies:
            findings.append(("", f"{block.id} 缺少已保存的 {block.copies} 个独立功能块图页", False))
            continue
        for copy, file in enumerate(sheets):
            pages = by_file.get(file, [])
            if len(pages) != 1:
                findings.append((file, f"{block.id} 副本 {copy+1} 必须恰好对应一个现行图页：{file}", False))
                continue
            if not block.shared:
                continue
            page = pages[0]
            tree = sexp.parse(snap.files[page.file].source)
            on_page = set()
            for symbol in sexp.children(tree, "symbol"):
                ref = instance_reference(symbol, page, project.name)
                if ref and not ref.startswith("#"):
                    on_page.update((ref, str(pin[1])) for pin in sexp.children(symbol, "pin"))
            expected = {concrete_net(name, block, copy) for name in block.shared}
            missing = sorted(name for name in expected if not on_page.intersection(actual.get(name, set())))
            if missing:
                findings.append((file, f"{block.id} 副本 {copy+1} 导出网表缺少本页真实端点：{', '.join(missing)}", False))
    return findings


def verify_schematic(state: State) -> dict:
    if hold := rail_revision.verify_seal(state, "verify_schematic"):
        return hold
    if hold := design_revision.verify_seal(state, "verify_schematic"):
        return hold
    if repairs := _template_repairs(state, "verify_schematic"):
        return repairs
    if update := _erc_metadata(state, "verify_schematic"):
        return update if update.get("status") else {**update, "review_retry": True}
    inputs, kicad = state["inputs"], state["kicad"]
    artifacts = state["artifacts"].copy()
    path = inputs.output / artifacts["schematic"]
    write_library_tables(state, state["snapshot"])
    erc = kicad.check("erc", path)
    artifacts["erc_report"] = erc.report
    result = {"artifacts": artifacts, "erc": erc.summary()}
    if not erc.passed:
        warnings = erc.blocking_warnings if erc.blocking_warnings is not None else erc.warnings
        reason = f"ERC 发现 {erc.errors} 项错误和 {warnings} 项阻断警告，见 {erc.report}"
        if "block_plan" in state:
            details = json.loads((inputs.output / erc.report).read_text(encoding="utf-8-sig"))
            pages = state["snapshot"].pages
            repairs = [(page.file.as_posix(), f"{hit['type']} · {hit.get('description', '')}", False)
                       for sheet in details["sheets"] for page in pages
                       if sheet.get("uuid_path", sheet.get("path", "")).rstrip("/") == page.instance_path
                       for hit in sheet["violations"] if hit["severity"] in {"error", "warning"}]
            updated = repair_saved_blocks(state, "verify_schematic", reason, repairs)
            return {**result, **edit_repair_fallback(state, updated, reason,
                                                     [reason, *erc.blocking_details[:15]], stage="verify_schematic")}
        return {**result, **schematic_feedback(state, reason, [reason, *erc.blocking_details[:15]],
                                                stage="verify_schematic")}
    netlist = kicad.export_netlist(path)
    if "block_plan" in state and not inputs.layout_only and resistor_order_values.applicable(state["materials"]):
        if failure := check_resistor_order_values(state, netlist, artifacts, "verify_schematic"):
            return {**result, **failure}
    if "block_plan" in state and not inputs.layout_only and reference_power.applicable(state["materials"]):
        if failure := check_reference_power(state, netlist, artifacts, "verify_schematic"):
            return {**result, **failure}
    if "block_plan" in state and not inputs.layout_only:
        records = state["block_records"]
        power_scopes = {file: records[block.id].get("ldo_operating_evidence", {})
                        for block in BlockPlan.model_validate(state["block_plan"]).blocks
                        if load_envelope.needed(inputs.task, block) and block.id in records
                        for file in records[block.id].get("sheets", [])}
        if power_scopes:
            owners = decoupling.component_owners(state["snapshot"], state["schematic_project"].name)
            native = load_netlist_xml(netlist)
            if misses := load_envelope.export_missing(native, owners, power_scopes):
                return {**result, "status": "failed" if inputs.autonomy == 3 else "needs_human_review",
                        "failed_stage": "verify_schematic",
                        "reason": "最终 KiCad 网表未找到与连续轻载证据绑定的实际稳压器：" + "、".join(misses)}
            cap_evidence = []
            conflicts = list(load_envelope.exported_cap_conflicts(native, owners, power_scopes,
                    state.get("schematic_design", {}).get("materials", {}), state["materials"], cap_evidence))
            unverified = load_envelope.blocking_cap_evidence(cap_evidence)
            if cap_evidence or conflicts:
                report = "reports/regulator-cap-evidence.json"
                (inputs.output / report).write_text(json.dumps({
                    "netlist_sha256": sha256(netlist.read_bytes()).hexdigest(),
                    "evidence": cap_evidence, "conflicts": conflicts, "blocking_unverified": unverified,
                }, ensure_ascii=False, indent=2), encoding="utf-8")
                artifacts["regulator_cap_evidence"] = report
            if conflicts or unverified:
                reason = "最终 KiCad 网表电容与原厂窗口不符" if conflicts else "最终 KiCad 网表电容的有效值下限尚未核实"
                return {**result, "status": "failed" if inputs.autonomy == 3 else "needs_human_review",
                        "failed_stage": "verify_schematic",
                        "reason": reason + "：" + "；".join(conflicts or unverified)}
    verified_led = {code: proof for row in state.get("block_records", {}).values()
                    for code, proof in row.get("verified_led_pad_sources", {}).items()}
    if indicator_polarity.requested(inputs.task) and not inputs.layout_only and "block_plan" in state:
        try:
            indicator_polarity.check_visible(inputs.output,
                decoupling.component_owners(state["snapshot"], state["schematic_project"].name),
                load_netlist_xml(netlist), state["materials"], verified_led)
        except DesignError as error:
            return {**result, "status": "failed" if inputs.autonomy == 3 else "needs_human_review",
                    "failed_stage": "verify_schematic", "reason": str(error)}
    checks = pin_contracts.check_export(state["schematic_project"], state["snapshot"], state["materials"], netlist)
    if invalid := [pin_contracts.finding(check) for check in checks.values() if check["errors"]]:
        # A resumed verify stage may predate the reviewed pin tables. Do not
        # promote its artifacts or treat an ERC pass as proof of this topology.
        return {**result, "status": "failed" if inputs.autonomy == 3 else "needs_human_review",
                "failed_stage": "verify_schematic", "reason": "导出网表引脚校核未通过：" + "；".join(invalid)}
    if not inputs.layout_only and (verified_led or any(indicator_polarity.is_led(part)
                                                        for part in state["materials"].parts.values())):
        if reversed_leds := indicator_polarity.exported_issues(load_netlist_xml(netlist), state["materials"], verified_led):
            stage = "verify_schematic"
            reason = "导出网表电源指示支路校核未通过"
            messages = [message for _, message in reversed_leds]
            if "block_plan" in state and not design_revision.locked(state) and not any(
                    row.get("rail_revision") for row in state["block_records"].values()):
                owners = decoupling.component_owners(state["snapshot"], state["schematic_project"].name)
                if all(ref in owners for ref, _ in reversed_leds):
                    # Electrical endpoints, not component procurement. Do not trigger a full-project fallback.
                    repairs = [(owners[ref], message, False) for ref, message in reversed_leds]
                    return {**result, **repair_saved_blocks(state, stage, reason + "：" + "；".join(messages), repairs)}
            return {**result, "status": "failed" if inputs.autonomy == 3 else "needs_human_review",
                    "failed_stage": stage, "reason": reason + "：" + "；".join(messages)}
    if bypass := decoupling.export_report(state, netlist):
        report = "reports/decoupling-review.json"
        (inputs.output / report).write_text(json.dumps(bypass, ensure_ascii=False, indent=2), encoding="utf-8")
        artifacts["decoupling_review"] = report
        if issues := bypass["errors"]:
            stage = "verify_schematic"
            reason = f"厂家去耦器件核查未通过，见 {report}"
            messages = [entry["reason"] for entry in issues]
            if target := decoupling_addition.eligible(state, bypass):
                try:
                    snapshot, records, receipt = decoupling_addition.complete(state, netlist, erc.report, target)
                except (DesignError, OSError, KeyError, ValueError) as error:
                    return {**result, **design_revision.hold(stage,
                            f"{reason}；局部补料未获证明，未提交或重画：{error}")}
                next_state = {**state, "snapshot": snapshot, "block_records": records,
                              "artifacts": {**artifacts, "decoupling_addition": receipt}}
                if inputs.review_progress:
                    inputs.review_progress(f"去耦缺项已局部补齐并核对接线，重新运行发布前核查：{receipt}")
                return {"snapshot": snapshot, "block_records": records, **verify_schematic(next_state)}
            if ("block_plan" in state and not inputs.layout_only and all(e["file"] for e in issues)):
                return {**result, **repair_saved_blocks(state, stage, reason,
                        [(entry["file"], entry["reason"], False) for entry in issues])}
            return {**result, **design_revision.hold(stage, f"{reason}：" + "；".join(messages))}
    if "block_plan" in state and (divergences := exported_partition_findings(state, netlist)):
        report = "reports/schematic-net-partition.json"
        (inputs.output / report).write_text(json.dumps(divergences, ensure_ascii=False, indent=2), encoding="utf-8")
        artifacts["net_partition"] = report
        return {**result, "status": "failed" if inputs.autonomy == 3 else "needs_human_review",
                "failed_stage": "verify_schematic", "reason": f"导出网表与已核验的物理端点不符：{divergences[0][1]}，见 {report}"}
    if "block_plan" in state and (findings := exported_port_findings(state, netlist)):
        reason = "导出网表与已接受的功能块接口不符"
        updated = repair_saved_blocks(state, "verify_schematic", reason, findings)
        return {**result, **edit_repair_fallback(state, updated, reason, [f[1] for f in findings],
                                                 stage="verify_schematic")}
    if "block_plan" in state and (clock := spi_clock.export_report(state, netlist)):
        report = "reports/spi-clock.json"
        (inputs.output / report).write_text(json.dumps(clock, ensure_ascii=False, indent=2), encoding="utf-8")
        artifacts["spi_clock_review"] = report
        if not clock["receivers"]:
            return {**result, "status": "failed" if inputs.autonomy == 3 else "needs_human_review",
                    "failed_stage": "verify_schematic", "reason": f"导出网表 SPI2 接收端缺少共享时钟输入，见 {report}"}
        if inputs.review_progress:
            inputs.review_progress(clock["advisory"])
    if "block_plan" in state and (audit := feedback.export_report(state, netlist)):
        report = "reports/feedback-review.json"
        (inputs.output / report).write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
        artifacts["feedback_review"] = report
        if inputs.review_progress:
            for note in audit["advisories"]:
                inputs.review_progress(f"增益反馈提示 · {note}")
        if audit["errors"]:
            return {**result, "status": "failed" if inputs.autonomy == 3 else "needs_human_review",
                    "failed_stage": "verify_schematic", "reason": f"导出网表直流反馈检查未通过：{audit['errors'][0]}，见 {report}"}
    if "block_plan" in state and not inputs.layout_only:
        try:
            artifacts.update(final_bom.export(kicad, path, netlist))
        except (DesignError, OSError, ValueError) as error:
            artifacts.pop("verified_bom", None)
            artifacts.pop("verified_bom_audit", None)
            return {**result, "status": "needs_human_review", "failed_stage": "verify_schematic",
                    "reason": f"原理图的采购BOM未通过原生实例校对：{error}"}
    artifacts["netlist"] = netlist.relative_to(inputs.output).as_posix()
    if inputs.layout_only:
        try:
            verify_source_connectivity(inputs.output / artifacts["source_netlist"], netlist, state["source_labels"])
        except DesignError as error:
            return {**result, **schematic_feedback(state, str(error), [str(error)], stage="verify_schematic")}
    return result


def preview_schematic(state: State) -> dict:
    inputs = state["inputs"]
    number = max(1, state.get("schematic_draft", 0),
                 max((item["attempt"] for item in state.get("preview_attempts", [])), default=0) + 1)
    while (inputs.output / "preview" / f"attempt-{number:02d}").exists():
        number += 1  # Also retain partial directories from interrupted exports.
    preview = render_and_inspect(state["kicad"], state["schematic_project"], state["snapshot"], attempt=number)
    report_path = preview.report.relative_to(inputs.output).as_posix()
    artifacts = {**state["artifacts"], "schematic_pdf": preview.pdf.relative_to(inputs.output).as_posix(),
                 "schematic_previews": preview.pages[0].svg.parent.relative_to(inputs.output).as_posix(),
                 "visual_review": report_path}
    blockers = [f"{item.sheet} {item.location or ''} · {item.message}" for item in preview.findings if item.severity == "error"]
    report = {"attempt": number, "report": report_path, "pages": len(preview.pages),
              "errors": len(blockers), "warnings": len(preview.findings) - len(blockers)}
    result = {"artifacts": artifacts, "preview_attempts": [*state.get("preview_attempts", []), report]}
    if blockers:
        reason = f"视觉复核发现 {len(blockers)} 项错误，见 {report_path}"
        if ("block_plan" in state and state["artifacts"].get("netlist")
                and state["artifacts"].get("erc_report") and inputs.schematic_only and inputs.schematic is None
                and {item.check for item in preview.findings if item.severity == "error"} == {"text_overlap"}):
            try:
                final, records, more, accepted = schematic_visual_correction.complete(state, preview, number + 1)
            except (DesignError, OSError, ValueError, KeyError) as error:
                report["repair_route"] = "preserved_native_design"
                return {**result, **design_revision.hold("preview_schematic",
                        reason + f"；受控图面候选未通过，保留已验收电路：{error}")}
            accepted_result = {"snapshot": final, "block_records": records,
                "artifacts": {**artifacts, **more}, "preview_attempts": [*result["preview_attempts"], accepted],
                "erc": {**state["erc"], "report": more["erc_report"]}}
            if inputs.autonomy != 1:
                accepted_result["status"] = "passed"
            return accepted_result
        locked = design_revision.locked(state)
        for key, record in state.get("block_records", {}).items():
            if seal := record.get("rail_revision"):
                locked.add(key)
                locked.update(seal.get("owner_evidence", {}))
        if locked:
            # A visual failure is not authority to invalidate independently reviewed circuitry.
            # Keep the original handoff and render findings. Geometry must be checked separately.
            report["repair_route"] = "separate_geometry_candidate"
            return {**result, **design_revision.hold("preview_schematic", reason +
                    "；工程已有电气封签。只在独立副本修整图面，重新导出 KiCad 网表核对器件及全部引脚，"
                    "并复查 ERC 和渲染后再交付；不进入任何电气重绘。")}
        if "block_plan" in state:
            repairs = [(item.sheet, item.message, False) for item in preview.findings if item.severity == "error"]
            updated = repair_saved_blocks(state, "preview_schematic", reason, repairs)
            return {**result, **edit_repair_fallback(state, updated, reason, blockers, stage="preview_schematic")}
        return {**result, **schematic_feedback(state, reason, blockers, stage="preview_schematic")}
    if inputs.schematic_only and inputs.autonomy != 1:
        result["status"] = "passed"
    return result


def _gate_artifacts(state: State, mapping: dict[str, str]) -> dict[str, str]:
    artifacts = state.get("artifacts") or {}
    return {label: artifacts[key] for label, key in mapping.items() if artifacts.get(key)}


def _human_gate(state: State, stage: str, title: str, artifacts: dict[str, str]) -> dict:
    inputs = state["inputs"]
    if inputs.autonomy != 1 or state.get("status") in {"failed", "error", "needs_human_review"}:
        return {}
    if inputs.approval is None:
        raise DesignError("1 档需要人工审核，但本次运行没有提供审批接口")
    decision = inputs.approval({"stage": stage, "title": title, "artifacts": artifacts})
    if decision.get("cancel"):
        raise DesignError("人工取消运行")
    approved = bool(decision.get("approved"))
    audit = {"stage": stage, "decision": "approved" if approved else "rejected"}
    approvals = [*state.get("human_approvals", []), audit]
    if approved:
        return {"human_approvals": approvals, "human_stage": None, "human_feedback": None}
    feedback = str(decision.get("feedback") or "").strip()
    if not feedback:
        raise DesignError("人工打回时必须填写修改意见")
    audit["feedback"] = feedback
    updates: dict = {"human_approvals": approvals, "human_stage": stage, "human_feedback": feedback,
                     "status": None}
    if stage == "schematic":
        retries = state.get("human_schematic_retries", 0) + 1
        if (not inputs.task or retries > MAX_HUMAN_SCHEMATIC_RETRIES
                or ("block_plan" not in state and state["schematic_draft"] >= state["max_schematic_rounds"])):
            return {**updates, "status": "needs_human_review", "failed_stage": "edit_schematic_with_ai",
                    "reason": f"原理图需要人工处理：{feedback}"}
        updates["human_schematic_retries"] = retries
        updates["schematic_feedback"] = [feedback]
    elif len(state.get("attempts", [])) >= len(STRATEGIES):
        return {**updates, "status": "needs_human_review", "failed_stage": "route_board",
                "reason": "全部布线策略均已尝试，请人工检查 PCB 与板规后重新运行"}
    return updates


def gate_schematic(state: State) -> dict:
    if any(row.get("pending_branch_findings") for row in state.get("block_records", {}).values()):
        return design_revision.hold("draw_function_block", "供电支路设计未解决，禁止交付或转 PCB")
    artifacts = _gate_artifacts(state, {"原理图 PDF": "schematic_pdf", "预览目录": "schematic_previews",
                                        "视觉检查": "visual_review", "逐页审核": "schematic_review",
                                        "绘图记录": "schematic_design", "网表": "netlist"})
    if erc := (state.get("erc") or {}).get("report"):
        artifacts["ERC 报告"] = erc
    title = ("原理图已完成 ERC、渲染和视觉复核，请确认是否交付原理图" if state["inputs"].schematic_only
             else "原理图已完成 ERC、渲染和视觉复核，请确认是否进入 PCB 设计")
    result = _human_gate(state, "schematic", title, artifacts)
    if result.get("human_stage") == "schematic" and not result.get("status") and "block_plan" in state:
        feedback = result["human_feedback"]
        refs = set(re.findall(r"[A-Za-z]+[1-9][0-9]*", feedback, flags=re.ASCII))
        pages = {page.file.as_posix(): page for page in state["snapshot"].pages}
        matched = []
        for key, record in state["block_records"].items():
            for file, references in record.get("references", {}).items():
                if (file in feedback or key in feedback or pages[file].name in feedback
                        or re.search(rf"第\s*{re.escape(pages[file].number)}\s*页", feedback)
                        or refs.intersection(references.values())):
                    matched.append(file)
        if not matched and len(state["block_records"]) == 1:
            matched = next(iter(state["block_records"].values()))["sheets"]
        reason = f"请按页码、功能块或位号定位人工审核意见：{feedback}"
        updated = repair_saved_blocks(state, "draw_function_block", reason,
                                      [(file, feedback, False) for file in matched])
        return {**result, **edit_repair_fallback(state, updated, reason, [feedback], stage="gate_schematic")}
    if state["inputs"].schematic_only and not result.get("status") and result.get("human_stage") != "schematic":
        result = {**result, "status": "passed"}
    return result


def gate_board(state: State) -> dict:
    artifacts = _gate_artifacts(state, {"PCB": "board"})
    attempts = state.get("attempts") or []
    drc = attempts[-1].get("drc") if attempts else None
    if isinstance(drc, dict) and drc.get("report"):
        artifacts["DRC 报告"] = drc["report"]
    return _human_gate(state, "board", "PCB 已完成布线并通过 DRC，请确认是否交付", artifacts)


def place_board(state: State) -> dict:
    inputs, library = state["inputs"], state["library"]
    sheet_paths = state["schematic_project"].board_sheet_paths(state["snapshot"])
    spec, netlist = read_netlist(inputs.output / state["artifacts"]["netlist"], inputs.project, inputs.rules, library,
                                inputs.placement_overrides, sheet_paths)
    placements = place(spec, library)
    library.write_footprint_table(inputs.output)
    return {"spec": spec, "netlist": netlist, "placements": placements}


def route_board(state: State) -> dict:
    spec, netlist = state["spec"], state["netlist"]
    strategy = STRATEGIES[len(state["attempts"])]
    pin_nets = {pin: connection.net for pin, connection in netlist.connections.items()}
    result = route(state["placements"], pin_nets, spec.board, strategy)
    board = state["inputs"].output / f"{spec.name}.kicad_pcb"
    write_board(board, spec, state["placements"], netlist, result)
    attempt = {"number": len(state["attempts"]) + 1, "strategy": asdict(strategy), "segments": len(result.segments),
               "vias": len(result.vias), "unrouted": result.unrouted}
    return {"artifacts": {**state["artifacts"], "board": board.name}, "attempts": [*state["attempts"], attempt]}


def verify_board(state: State) -> dict:
    board = state["inputs"].output / state["artifacts"]["board"]
    latest = state["attempts"][-1]
    flat = len(state["schematic_project"].roots) > 1
    if flat:
        # KiCad 10's headless DRC parity reader only loads the principal flat sheet.
        try:
            verify_board_netlist(board, state["spec"], state["netlist"])
        except DesignError as error:
            result = {**latest, "schematic_parity": {"source": "kicad_xml", "passed": False}}
            return {"attempts": [*state["attempts"][:-1], result], "status": "failed",
                    "failed_stage": "verify_board", "reason": str(error)}
        latest = {**latest, "schematic_parity": {"source": "kicad_xml", "passed": True}}
    check = state["kicad"].check("drc", board, latest["number"], schematic_parity=not flat)
    updated = {"attempts": [*state["attempts"][:-1], {**latest, "drc": check.summary()}]}
    if check.passed and not latest["unrouted"]:
        return {**updated, "status": "passed"}
    if latest["number"] == len(STRATEGIES) or not (latest["unrouted"] or ROUTING_VIOLATIONS.intersection(check.types)):
        reason = (f"DRC reported {check.errors} errors and {check.warnings} warnings, "
                  f"{len(latest['unrouted'])} unrouted connections after {latest['number']} attempts")
        return {**updated, "status": "failed", "failed_stage": "verify_board", "reason": reason}
    return updated


def summarize(state: State) -> dict:
    if not state.get("project_initialized"):
        return {}
    inputs = state["inputs"]
    stage_backends = {stage: {"name": backend.name, "model": backend.model}
                      for stage, backend in state.get("agent_backends", {}).items()}
    common_backend = next(iter(stage_backends.values()), None)
    if any(backend != common_backend for backend in stage_backends.values()):
        common_backend = None
    artifacts = (state.get("artifacts") or {}).copy()
    artifacts.update(assembly.write_bom(inputs.output, state.get("block_records", {})))
    if attempts := state.get("attempts"):
        if drc := attempts[-1].get("drc"):
            artifacts["drc_report"] = drc["report"]
    handoff = build_handoff(state) if state.get("status") != "passed" and inputs.autonomy != 3 else None
    mode = "new" if inputs.schematic is None else ("edit" if inputs.task else "verify")
    request = {
        "mode": mode, "task": inputs.task, "source": str(inputs.schematic) if inputs.schematic else None,
        "rules": inputs.rules.model_dump(), "schematic_only": inputs.schematic_only,
        "layout_only": inputs.layout_only, "review": inputs.review,
        "placements": {ref: [point[0], point[1], angle] for ref, (point, angle) in inputs.placement_overrides.items()},
        "kicad_cli": str(inputs.executable) if inputs.executable else None,
        "library_root": str(inputs.library_root) if inputs.library_root else None,
        "agent_config": str(inputs.agent_config) if inputs.agent_config else None,
        "model": inputs.model, "autonomy": inputs.autonomy,
    }
    payload = {
        "status": state["status"], "failed_stage": state.get("failed_stage"), "reason": state.get("reason"),
        "design": inputs.project, "schematic_only": inputs.schematic_only, "ai_summary": state.get("ai_summary"),
        "mode": mode, "request": request, "handoff": handoff, "autonomy": inputs.autonomy,
        "human_approvals": state.get("human_approvals", []),
        "max_schematic_rounds": state.get("max_schematic_rounds"),
        "agent_backend": common_backend, "agent_backends": stage_backends,
        "layout_only": inputs.layout_only, "schematic_drafts": state.get("schematic_draft", 0),
        "schematic_feedback": state.get("schematic_feedback", []), "preview_attempts": state.get("preview_attempts", []),
        "schematic_pages": len(state["snapshot"].pages) if "snapshot" in state else None,
        "schematic_review": state.get("schematic_review"),
        "kicad_version": state.get("kicad_version"), "erc": state.get("erc"),
        "artifacts": artifacts, "routing_attempts": state.get("attempts", []),
        "placements": {p.part.ref: {"at": p.at, "rotation": p.part.rotation} for p in state.get("placements", [])},
    }
    if validation := state.get("schematic_design", {}).get("power_validation"):
        payload.update(release_status="blocked", power_validation=validation)
    (inputs.output / "summary.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"handoff": handoff} if handoff else {}


def guard(stage):
    def run(state: State) -> dict:
        inputs = state.get("inputs")
        runtime = inputs.runtime if inputs else None
        if runtime:
            runtime.enter_stage(stage.__name__, state)
        if inputs and (progress := inputs.stage_progress):
            progress(stage.__name__)
        token = current_runtime.set(runtime)
        try:
            updates = stage(state)
        except RunInterrupted:
            raise
        except Exception as error:
            # Node failures become a run status so summary.json is always written and the CLI
            # can map unexpected exceptions to the documented tool-error exit code.
            updates = {"status": "error", "failed_stage": stage.__name__,
                       "reason": f"{type(error).__name__}: {error}"}
        finally:
            current_runtime.reset(token)
        if runtime:
            artifacts = updates.get("artifacts", {})
            detail = updates.get("reason") or "\n".join(
                value for key, value in artifacts.items() if state.get("artifacts", {}).get(key) != value
            )
            runtime.event("status", "阶段处理完毕", detail or None)
        return updates
    return run


def build_workflow(start_stage: str = "prepare_project"):
    graph = StateGraph(State)
    stages = (prepare_project, load_schematic, plan_schematic_blocks, resolve_block_materials, draw_function_block,
              repair_block_interface,
              edit_schematic_with_ai, review_schematic, verify_schematic,
              preview_schematic, gate_schematic, place_board, route_board, verify_board, gate_board, summarize)
    for stage in stages:
        graph.add_node(stage.__name__, guard(stage))
    graph.add_edge(START, start_stage)

    def forward(state: State) -> str:
        return "finish" if state.get("status") else "continue"

    def after_load(state: State) -> str:
        if state.get("status"):
            return "finish"
        inputs = state["inputs"]
        if inputs.task and not inputs.layout_only and "snapshot" in state and (
            not inputs.schematic or is_blank_project(state)
        ):
            return "plan"
        return "edit" if state["inputs"].task else "review"

    def after_schematic_step(state: State) -> str:
        if state.get("status"):
            return "finish"
        if state.get("review_retry"):
            return "review_retry"
        if state.get("block_queue"):
            return state["block_action"]
        return "edit" if state.get("revise_schematic") else "continue"

    def after_gate_schematic(state: State) -> str:
        if state.get("status"):
            return "finish"
        if state.get("block_queue"):
            return state["block_action"]
        return "edit" if state.get("human_stage") == "schematic" else "continue"

    def after_verify_board(state: State) -> str:
        if state.get("status") == "passed":
            return "gate"
        return "finish" if state.get("status") else "retry"

    def after_gate_board(state: State) -> str:
        return "retry" if not state.get("status") and state.get("human_stage") == "board" else "finish"

    finish = {"finish": "summarize"}
    edit = {**finish, "edit": "edit_schematic_with_ai"}
    graph.add_conditional_edges("prepare_project", forward, {**finish, "continue": "load_schematic"})
    graph.add_conditional_edges("load_schematic", after_load,
                                {**edit, "review": "review_schematic", "plan": "plan_schematic_blocks"})
    def after_block(state: State) -> str:
        return "finish" if state.get("status") else state["block_action"]

    block_edges = {**finish, "plan": "plan_schematic_blocks", "materials": "resolve_block_materials",
                   "drawing": "draw_function_block", "interface": "repair_block_interface", "review": "review_schematic"}
    graph.add_conditional_edges("plan_schematic_blocks", after_block, block_edges)
    graph.add_conditional_edges("resolve_block_materials", after_block, block_edges)
    graph.add_conditional_edges("draw_function_block", after_block, block_edges)
    graph.add_conditional_edges("repair_block_interface", after_block, block_edges)
    for previous, following in ((edit_schematic_with_ai, review_schematic), (review_schematic, verify_schematic),
                                (verify_schematic, preview_schematic), (preview_schematic, gate_schematic)):
        graph.add_conditional_edges(previous.__name__, after_schematic_step, {
            **edit, "continue": following.__name__, "materials": "resolve_block_materials",
            "drawing": "draw_function_block", "review_retry": "review_schematic",
        })
    graph.add_conditional_edges("gate_schematic", after_gate_schematic,
                                {**block_edges, **edit, "continue": "place_board"})
    graph.add_conditional_edges("place_board", forward, {**finish, "continue": "route_board"})
    graph.add_conditional_edges("route_board", forward, {**finish, "continue": "verify_board"})
    graph.add_conditional_edges("verify_board", after_verify_board,
                                {**finish, "retry": "route_board", "gate": "gate_board"})
    graph.add_conditional_edges("gate_board", after_gate_board, {**finish, "retry": "route_board"})
    graph.add_edge("summarize", END)
    recursion_limit = len(stages) + (6 + BLOCK_LIMIT * (3 + BLOCK_LIMIT)) * MAX_SCHEMATIC_ROUNDS + 3 * len(STRATEGIES)
    return graph.compile().with_config(recursion_limit=recursion_limit)
