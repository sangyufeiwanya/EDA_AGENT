import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Literal, TypedDict
from uuid import uuid4
from xml.etree.ElementTree import ParseError

from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError
from sexpdata import ExpectClosingBracket, ExpectNothing

from .agent_backends import DESIGN_STAGES, AgentBackend, AgentStage, load_stage_backends
from .board import SchematicNetlist, read_netlist, verify_board_netlist, write_board
from .design_docs import (PROPOSAL, REQUIREMENTS, artifact_link, common_fields, complete_plan_template, load_templates,
                          markdown_text, plan_document_fields, quote_block, source_components, write_document)
from .design_plan import PLAN_REPORT, DesignProposal, propose_design, verify_design_plan
from .kicad import KiCad, find_tools, write_project
from .layout import Placement, place
from .library import Library
from .materials import MaterialLibrary
from .routing import STRATEGIES, route
from .schematic_ai import edit_schematic
from .schematic_analysis import (CIRCUIT_ANALYSIS_REPORT, FUNCTIONAL_PARTITION_REPORT, CircuitAnalysis,
                                 FunctionalPartition, analyze_circuit, partition_circuit, verify_planned_connectivity,
                                 verify_source_connectivity)
from .schematic_layout import LAYOUT_REPORT, LayoutPlan, plan_schematic_layout
from .schematic_layout_check import check_layout
from .schematic_preview import render_and_inspect
from .schematic_project import SchematicProject, SchematicSnapshot, stage_schematic_project
from .schematic_review import REVIEW_REPORT, review_project
from .spec import BoardDesign, BoardRules, DesignError, Point


ROUTING_VIOLATIONS = {
    "clearance", "copper_edge_clearance", "hole_clearance", "hole_to_hole", "shorting_items",
    "track_dangling", "tracks_crossing", "unconnected_items", "via_dangling",
}
MAX_SCHEMATIC_DRAFTS = 3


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
    templates_dir: Path | None = None
    review: bool = False
    review_progress: Callable[[str], None] | None = None
    stage_progress: Callable[[str], None] | None = None
    layout_only: bool = False


class State(TypedDict, total=False):
    inputs: RunInputs
    spec: BoardDesign
    schematic_project: SchematicProject
    snapshot: SchematicSnapshot
    kicad: KiCad
    kicad_version: str
    agent_backends: dict[AgentStage, AgentBackend]
    library: Library
    materials: MaterialLibrary
    netlist: SchematicNetlist
    placements: list[Placement]
    templates: dict[str, str]
    document_fields: dict[str, str]
    artifacts: dict[str, str]
    erc: dict | None
    design_plan: DesignProposal
    design_plan_verified: bool | None
    circuit_analysis: CircuitAnalysis
    functional_partition: FunctionalPartition
    schematic_layout: dict
    schematic_draft: int
    layout_feedback: list[str]
    layout_retry: Literal["redraw", "replan"] | None
    layout_audits: list[dict]
    preview_attempts: list[dict]
    schematic_review: dict
    ai_summary: str
    attempts: list[dict]
    status: Literal["passed", "failed", "error"]
    failed_stage: str
    reason: str


def load_schematic(state: State) -> dict:
    inputs = state["inputs"]
    if inputs.schematic is None and not inputs.task:
        raise DesignError("a new schematic requires an AI task")
    if inputs.layout_only and (inputs.schematic is None or not inputs.task):
        raise DesignError("layout-only mode requires an existing schematic and an AI task")
    agent: State = {}
    if inputs.task or inputs.review:
        stages = DESIGN_STAGES if inputs.task else ("schematic_review",)
        agent["agent_backends"] = load_stage_backends(inputs.agent_config, stages, codex_override=inputs.codex,
                                                      model_override=inputs.model)
    executable, library_root = find_tools(inputs.executable, inputs.library_root)
    kicad = KiCad(executable, inputs.output, library_root)
    version = kicad.version()
    library = Library(library_root, inputs.schematic.parent if inputs.schematic else None, kicad)
    project = stage_schematic_project(inputs.project, inputs.output, inputs.schematic)
    project_file = inputs.output / f"{inputs.project}.kicad_pro"
    write_project(project_file, inputs.rules, project.roots)
    artifacts = {"project": project_file.name, "schematic": project.primary.as_posix(),
                 "rules": project_file.with_suffix(".kicad_dru").name}
    return {**agent, "schematic_project": project, "snapshot": project.snapshot(), "library": library,
            "kicad": kicad, "kicad_version": version, "materials": MaterialLibrary(inputs.output, library),
            "artifacts": artifacts, "attempts": []}


def write_design_requirements(state: State) -> dict:
    inputs = state["inputs"]
    templates = load_templates(inputs.templates_dir)
    default_task = "复核所提供的 KiCad 原理图。"
    if not inputs.schematic_only:
        default_task += "根据网表完成 PCB 布局布线和验证。"
    values = common_fields(inputs.project, inputs.schematic_only, inputs.rules, inputs.placement_overrides)
    requested_work = quote_block(inputs.task) if inputs.task else default_task
    if inputs.layout_only:
        requested_work += "\n\n仅调整原理图版面，保留现有器件、参数、引脚映射、网名和连通关系。"
    values.update({
        "requested_work": requested_work,
        "source_schematic": markdown_text(inputs.schematic.name) if inputs.schematic else "从空白原理图新建。",
    })
    write_document(inputs.output / REQUIREMENTS, templates[REQUIREMENTS], values)
    return {"templates": templates, "document_fields": values,
            "artifacts": {**state["artifacts"], "design_requirements": REQUIREMENTS}}


def write_design_proposal(state: State) -> dict:
    inputs, artifacts = state["inputs"], state["artifacts"]
    template = state["templates"][PROPOSAL]
    proposal_artifacts = {**artifacts, "design_proposal": PROPOSAL}
    updates: State = {"artifacts": proposal_artifacts}
    snapshot, project = state["snapshot"], state["schematic_project"]
    if inputs.task:
        template = complete_plan_template(template)
        requirements = (inputs.output / artifacts["design_requirements"]).read_text(encoding="utf-8")
        other_sheets = {file.as_posix(): page.source for file, page in snapshot.files.items() if file != project.primary}
        source_netlist = None
        if inputs.schematic is not None:
            source_netlist = state["kicad"].export_netlist(inputs.output / project.primary, name="source-netlist")
            proposal_artifacts["source_netlist"] = source_netlist.relative_to(inputs.output).as_posix()
        plan = propose_design(snapshot.files[project.primary], inputs.task, requirements, template, project=inputs.project,
                              materials=state["materials"], reports=state["kicad"].reports,
                              schematic_only=inputs.schematic_only, backend=state["agent_backends"]["design_plan"],
                              other_sheets=other_sheets, source_netlist=source_netlist, layout_only=inputs.layout_only)
        sections = plan_document_fields(plan, state["materials"])
        updates["design_plan"] = plan
        proposal_artifacts["design_plan"] = f"reports/{PLAN_REPORT}"
    else:
        sections = {
            "schematic_plan": "复核输入的 KiCad 原理图，并核查现有器件和封装的立创商城来源。",
            "component_table": source_components([page.source for page in snapshot.files.values()]),
            "module_circuits": "复核输入原理图的现有电路。",
            "critical_connections": "沿用输入原理图的连接，实际引脚网络由 KiCad 导出。",
        }
    erc_plan = "原理图完成后运行 KiCad ERC，通过后导出网表。"
    values = {
        **state["document_fields"],
        **sections,
        "requirements_link": artifact_link("设计需求", artifacts["design_requirements"]),
        "pcb_plan": "本次交付原理图和网表。" if inputs.schematic_only else
                    "按照 ERC 通过后导出的网表放置封装并进行双层布线。布线后执行 DRC 和原理图一致性检查。",
        "erc_plan": erc_plan,
        # Older custom templates use these names for fields that used to be rendered after ERC.
        "schematic_link": artifact_link("KiCad 原理图", artifacts["schematic"]),
        "netlist_link": artifact_link("计划导出的 KiCad 网表", "reports/netlist.xml"),
        "design_changes": sections["schematic_plan"],
        "net_table": sections["critical_connections"],
        "erc_result": erc_plan,
    }
    write_document(inputs.output / PROPOSAL, template, values)
    return updates


def analyze_schematic_circuit(state: State) -> dict:
    output, artifacts = state["inputs"].output, state["artifacts"]
    source = artifacts.get("source_netlist")
    analysis = analyze_circuit(state["schematic_project"], state["snapshot"], state["design_plan"], state["materials"],
                               source_netlist=output / source if source else None)
    (output / CIRCUIT_ANALYSIS_REPORT).write_text(analysis.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return {"circuit_analysis": analysis, "artifacts": {**artifacts, "circuit_analysis": CIRCUIT_ANALYSIS_REPORT}}


def partition_schematic_functions(state: State) -> dict:
    partition = partition_circuit(state["circuit_analysis"], state["design_plan"])
    (state["inputs"].output / FUNCTIONAL_PARTITION_REPORT).write_text(partition.model_dump_json(indent=2) + "\n",
                                                                    encoding="utf-8")
    return {"functional_partition": partition,
            "artifacts": {**state["artifacts"], "functional_partition": FUNCTIONAL_PARTITION_REPORT}}


def plan_schematic_geometry(state: State) -> dict:
    inputs, artifacts = state["inputs"], state["artifacts"]
    layout = plan_schematic_layout(state["schematic_project"], state["circuit_analysis"], state["functional_partition"],
                                   backend=state["agent_backends"]["schematic_layout"], reports=state["kicad"].reports,
                                   task=inputs.task, layout_only=inputs.layout_only,
                                   requirements=(inputs.output / artifacts["design_requirements"]).read_text(encoding="utf-8"),
                                   proposal=(inputs.output / artifacts["design_proposal"]).read_text(encoding="utf-8"),
                                   round_number=state.get("schematic_draft", 0) + 1,
                                   feedback=state.get("layout_feedback", []), previous=state.get("schematic_layout"))
    return {"schematic_layout": layout, "layout_retry": None,
            "artifacts": {**artifacts, "schematic_layout": LAYOUT_REPORT}}


def edit_schematic_with_ai(state: State) -> dict:
    inputs, artifacts = state["inputs"], state["artifacts"]
    requirements = (inputs.output / artifacts["design_requirements"]).read_text(encoding="utf-8")
    proposal = (inputs.output / artifacts["design_proposal"]).read_text(encoding="utf-8")
    attempt = state.get("schematic_draft", 0) + 1
    snapshot, summary = edit_schematic(state["schematic_project"], state["snapshot"], inputs.task, state["library"].root,
                                       state["kicad"].reports, state["agent_backends"]["schematic_design"],
                                       materials=state["materials"], design_requirements=requirements, design_proposal=proposal,
                                       layout=state["schematic_layout"], feedback=state.get("layout_feedback"),
                                       layout_only=inputs.layout_only, attempt=attempt)
    artifacts = {key: value for key, value in artifacts.items() if key not in
                 {"layout_conformance", "netlist", "schematic_pdf", "schematic_previews", "visual_review"}}
    return {"snapshot": snapshot, "ai_summary": summary, "schematic_draft": attempt, "layout_retry": None,
            "erc": None, "design_plan_verified": None,
            "artifacts": {**artifacts, "ai_edits": f"reports/schematic-edits-{attempt:02d}.json"}}


def review_schematic(state: State) -> dict:
    inputs, artifacts = state["inputs"], state["artifacts"]
    requirements = (inputs.output / artifacts["design_requirements"]).read_text(encoding="utf-8")
    proposal = (inputs.output / artifacts["design_proposal"]).read_text(encoding="utf-8")
    snapshot, report = review_project(state["schematic_project"], state["snapshot"], requirements, proposal,
                                      materials=state["materials"],
                                      backend=state.get("agent_backends", {}).get("schematic_review"),
                                      progress=inputs.review_progress, layout_planned="schematic_layout" in state,
                                      attempt=state.get("schematic_draft", 1))
    summary = {key: value for key, value in report.items() if key != "results"}
    result = {"snapshot": snapshot, "schematic_review": summary,
              "artifacts": {**artifacts, "schematic_review": REVIEW_REPORT}}
    counts = report["counts"]
    if counts["unresolved"] or counts["error"]:
        reason = f"schematic review has {counts['unresolved']} unresolved findings and {counts['error']} errors"
        return {**result, "status": "error" if counts["error"] else "failed", "failed_stage": "review_schematic",
                "reason": f"{reason}, see {REVIEW_REPORT}"}
    return result


def verify_schematic(state: State) -> dict:
    inputs = state["inputs"]
    artifacts = state["artifacts"].copy()
    path = inputs.output / artifacts["schematic"]
    result: State = {"artifacts": artifacts}
    if layout := state.get("schematic_layout"):
        plan = LayoutPlan.model_validate({key: value for key, value in layout.items() if key != "pin_anchors"})
        findings = check_layout(plan, state["schematic_project"], state["snapshot"])
        number = state["schematic_draft"]
        report_path = f"reports/layout-conformance-{number:02d}.json"
        audit = {"attempt": number, "passed": not findings, "findings": findings, "report": report_path}
        (inputs.output / report_path).write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        artifacts["layout_conformance"] = report_path
        result["layout_audits"] = [*state.get("layout_audits", []), audit]
        if findings and number < MAX_SCHEMATIC_DRAFTS:
            return {**result, "layout_retry": "redraw", "layout_feedback": findings}
        if findings:
            return {**result, "status": "failed", "failed_stage": "verify_schematic",
                    "reason": f"原理图与布局规划存在 {len(findings)} 项不一致，见 {report_path}"}
    library = state["library"]
    pages = state["snapshot"].files.values()
    library.write_symbol_table(inputs.output, tuple(dict.fromkeys(item for page in pages for item in page.library_ids)))
    library.write_footprint_references(inputs.output, tuple(dict.fromkeys(item for page in pages for item in page.footprint_ids)))
    kicad = state["kicad"]
    erc = kicad.check("erc", path)
    if not erc.passed:
        return {**result, "erc": erc.summary(), "status": "failed", "failed_stage": "verify_schematic",
                "reason": f"ERC reported {erc.errors} errors and {erc.warnings} warnings"}
    netlist = kicad.export_netlist(path)
    artifacts["netlist"] = netlist.relative_to(inputs.output).as_posix()
    result["erc"] = erc.summary()
    if plan := state.get("design_plan"):
        try:
            verify_design_plan(plan, netlist, state["materials"])
            if inputs.layout_only:
                verify_source_connectivity(state["circuit_analysis"], netlist)
            else:
                verify_planned_connectivity(state["circuit_analysis"], netlist)
        except DesignError as error:
            return {**result, "design_plan_verified": False, "status": "failed", "failed_stage": "verify_schematic",
                    "reason": str(error)}
        result["design_plan_verified"] = True
    return result


def preview_schematic(state: State) -> dict:
    inputs = state["inputs"]
    number = state.get("schematic_draft", 1)
    preview = render_and_inspect(state["kicad"], state["schematic_project"], state["snapshot"], attempt=number)
    report_path = preview.report.relative_to(inputs.output).as_posix()
    artifacts = {**state["artifacts"], "schematic_pdf": preview.pdf.relative_to(inputs.output).as_posix(),
                 "schematic_previews": preview.pages[0].svg.parent.relative_to(inputs.output).as_posix(),
                 "visual_review": report_path}
    blockers = [f"{item.sheet} {item.location or ''} · {item.message}" for item in preview.findings if item.severity == "error"]
    report = {"attempt": number, "report": report_path, "pages": len(preview.pages),
              "errors": len(blockers), "warnings": len(preview.findings) - len(blockers)}
    result = {"artifacts": artifacts, "preview_attempts": [*state.get("preview_attempts", []), report]}
    if blockers and "schematic_layout" in state:
        if number < MAX_SCHEMATIC_DRAFTS:
            return {**result, "layout_retry": "replan", "layout_feedback": blockers}
        return {**result, "status": "failed", "failed_stage": "preview_schematic",
                "reason": f"视觉复核仍有 {len(blockers)} 项错误，见 {report_path}"}
    if inputs.schematic_only:
        result["status"] = "passed"
    return result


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
    inputs = state["inputs"]
    stage_backends = {stage: {"name": backend.name, "model": backend.model}
                      for stage, backend in state.get("agent_backends", {}).items()}
    common_backend = next(iter(stage_backends.values()), None)
    if any(backend != common_backend for backend in stage_backends.values()):
        common_backend = None
    payload = {
        "status": state["status"], "failed_stage": state.get("failed_stage"), "reason": state.get("reason"),
        "design": inputs.project, "schematic_only": inputs.schematic_only, "ai_summary": state.get("ai_summary"),
        "agent_backend": common_backend, "agent_backends": stage_backends,
        "design_plan_verified": state.get("design_plan_verified"),
        "layout_only": inputs.layout_only, "schematic_drafts": state.get("schematic_draft", 0),
        "layout_audits": state.get("layout_audits", []), "preview_attempts": state.get("preview_attempts", []),
        "schematic_pages": len(state["snapshot"].pages) if "snapshot" in state else None,
        "schematic_review": state.get("schematic_review"),
        "kicad_version": state.get("kicad_version"), "erc": state.get("erc"),
        "artifacts": state.get("artifacts", {}), "routing_attempts": state.get("attempts", []),
        "placements": {p.part.ref: {"at": p.at, "rotation": p.part.rotation} for p in state.get("placements", [])},
    }
    (inputs.output / "summary.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {}


def build_workflow():
    graph = StateGraph(State)
    stages = (load_schematic, write_design_requirements, write_design_proposal, analyze_schematic_circuit,
              partition_schematic_functions, plan_schematic_geometry, edit_schematic_with_ai, review_schematic,
              verify_schematic, preview_schematic, place_board, route_board, verify_board)

    def guarded(stage):
        def run(state: State) -> dict:
            if progress := state["inputs"].stage_progress:
                progress(stage.__name__)
            try:
                return stage(state)
            except (DesignError, OSError, ValidationError, ParseError, UnicodeError, json.JSONDecodeError,
                    ExpectClosingBracket, ExpectNothing, KeyError) as error:
                return {"status": "error", "failed_stage": stage.__name__, "reason": str(error)}
        return run

    for stage in stages:
        graph.add_node(stage.__name__, guarded(stage))
    graph.add_node("summarize", summarize)
    graph.add_edge(START, "load_schematic")

    def after_proposal(state: State) -> str:
        if state.get("status"):
            return "finish"
        if state["inputs"].task:
            return "continue"
        return "review"

    def forward(state: State) -> str:
        return "finish" if state.get("status") else "continue"

    def after_layout_check(state: State) -> str:
        return state.get("layout_retry") or forward(state)

    for previous, following in zip(stages, stages[1:]):
        destinations = {"finish": "summarize", "continue": following.__name__}
        if previous is write_design_proposal:
            graph.add_conditional_edges(previous.__name__, after_proposal,
                                        {**destinations, "review": "review_schematic"})
        elif previous is verify_schematic:
            graph.add_conditional_edges(previous.__name__, after_layout_check,
                                        {**destinations, "redraw": "edit_schematic_with_ai"})
        elif previous is preview_schematic:
            graph.add_conditional_edges(previous.__name__, after_layout_check,
                                        {**destinations, "replan": "plan_schematic_geometry"})
        else:
            graph.add_conditional_edges(previous.__name__, forward, destinations)
    graph.add_conditional_edges("verify_board", lambda state: "finish" if state.get("status") else "retry",
                                {"finish": "summarize", "retry": "route_board"})
    graph.add_edge("summarize", END)
    return graph.compile().with_config(recursion_limit=48)
