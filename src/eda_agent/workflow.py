import json
import re
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Callable, Literal, TypedDict
from uuid import uuid4

from langgraph.graph import END, START, StateGraph

from .agent_backends import (DEFAULT_DOCUMENT_ROUNDS, DEFAULT_MAX_PARALLEL_AGENTS, DESIGN_STAGES, AgentBackend, AgentStage,
                             read_config, resolve_stage_backends)
from .board import SchematicNetlist, read_netlist, verify_board_netlist, write_board
from .design_docs import (PROPOSAL, REQUIREMENTS, artifact_link, common_fields, load_templates, markdown_text,
                          quote_block, source_components, write_document)
from .design_document_sections import (PROPOSAL_CRITERIA, PROPOSAL_INSTRUCTIONS, PROPOSAL_OUTLINE,
                                       REQUIREMENTS_CRITERIA, REQUIREMENTS_INSTRUCTIONS, REQUIREMENTS_OUTLINE,
                                       ProposalDraft, proposal_review_dependencies, proposal_sections, requirement_sections,
                                       validate_proposal_completeness)
from .design_plan import PLAN_INSTRUCTIONS, PLAN_REPORT, DesignProposal, validate_plan_parts, verify_design_plan
from .document_review import RequirementsDraft, draft_and_review
from .kicad import KiCad, find_tools, write_project
from .layout import Placement, place
from .library import Library
from .materials import MaterialLibrary
from .proposal_batches import PUBLISHED_PIN_GUIDANCE, ProposalChapter, ProposalOutline, draft_proposal
from .requirement_batches import draft_requirements
from .routing import STRATEGIES, route
from .run_runtime import RunInterrupted, RunRuntime, current_runtime
from .schematic_ai import edit_schematic
from .schematic_analysis import (CIRCUIT_ANALYSIS_REPORT, FUNCTIONAL_PARTITION_REPORT, CircuitAnalysis,
                                 FunctionalPartition, analyze_circuit, partition_circuit, verify_planned_connectivity,
                                 verify_source_connectivity)
from .schematic_layout import LAYOUT_REPORT, LayoutPlan, plan_schematic_layout
from .schematic_layout_check import check_layout
from .schematic_native import plan_supply_markers, render_native_schematic
from .schematic_preview import render_and_inspect
from .schematic_project import SchematicProject, SchematicSnapshot, stage_schematic_project
from .schematic_review import REVIEW_REPORT, review_project
from .spec import AgentError, BoardDesign, BoardRules, DesignError, Point, TemplateError
from .word_template import PROPOSAL_DOCX, REQUIREMENTS_DOCX, TEMPLATE_NAMES, render_markdown, word_template


ROUTING_VIOLATIONS = {
    "clearance", "copper_edge_clearance", "hole_clearance", "hole_to_hole", "shorting_items",
    "track_dangling", "tracks_crossing", "unconnected_items", "via_dangling",
}
MAX_SCHEMATIC_DRAFTS = 3
MAX_AUTONOMY_DRAFTS = 5
MAX_AUTONOMOUS_PROPOSAL_REPLANS = 1
MAX_DOCUMENT_ATTEMPTS = 3
MAX_HUMAN_SCHEMATIC_RETRIES = 3
AUTONOMY_REQUIREMENTS = ("\n\nResolve unspecified design choices autonomously. For each consequential choice, "
                         "choose a feasible engineering assumption, identify it as an assumption, and record its "
                         "basis, measurable limits and verification in the corresponding requirement. Preserve "
                         "explicit user requirements. If an essential input cannot be resolved on a defensible "
                         "basis, record that blocker in open_questions. Reserve that list for blockers. Never "
                         "invent source evidence. Populate each field in required_engineering_bounds. The "
                         "program renders those bounds as separately numbered performance requirements. "
                         "For low_current_input choose the maximum burden voltage across operating conditions, "
                         "minimum DC source shunt resistance and an allocated current error; show how they fit "
                         "the minimum-current total error budget. Use megaohms for the source shunt resistance. "
                         "The error in nA is burden in mV divided by resistance in MΩ. For example, 5 mV and "
                         "10 kΩ (0.01 MΩ) yield 500 nA. A 1 nA allocation at 5 mV requires at least 5 MΩ. "
                         "Use the same bounds and units in the overview, rationale and rows. "
                         "For dc_power choose the maximum steady input "
                         "current and the peak and duration of startup inrush. Provide a design basis at the "
                         "specified input voltage range and worst-case load. Use consistent bounds in related "
                         "requirements, including protection and error budget.")
AUTONOMY_REQUIREMENTS_REVIEW = ("\n\nAccept a clearly identified engineering assumption for an unspecified "
                                "choice if its limits, rationale and acceptance test are defensible. Return a "
                                "concrete engineering correction for missing limits or unsupported assumptions, "
                                "including a defensible value or bounded alternative when possible. Examine all "
                                "applicable input and power limits on every round. A selected assumption with "
                                "a measurable acceptance test does not require user confirmation.")
AUTONOMY_PROPOSAL = ("\n\nResolve design choices autonomously within the approved requirements. Propose a "
                     "concrete alternative when a previous choice cannot be verified. Record the evidence and "
                     "trade-offs. Report any remaining blocker explicitly; never invent part numbers, pinouts or "
                     "verification evidence.")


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
    approve: str | None = None
    autonomy: int = 2
    approval: Callable[[dict], dict] | None = None
    runtime: RunRuntime | None = None
    resume_document: str | None = None
    requirements_candidate: RequirementsDraft | None = None
    proposal_framework: ProposalOutline | None = None
    proposal_chapters: tuple[ProposalChapter, ...] = ()


class State(TypedDict, total=False):
    inputs: RunInputs
    project_initialized: bool
    spec: BoardDesign
    schematic_project: SchematicProject
    snapshot: SchematicSnapshot
    source_snapshot: SchematicSnapshot
    kicad: KiCad
    kicad_version: str
    agent_backends: dict[AgentStage, AgentBackend]
    max_document_rounds: int
    max_parallel_agents: int
    library: Library
    materials: MaterialLibrary
    netlist: SchematicNetlist
    placements: list[Placement]
    templates: dict[str, str]
    document_fields: dict[str, str]
    requirements: RequirementsDraft
    reviewed_requirements_text: str
    reviewed_proposal_text: str
    artifacts: dict[str, str]
    erc: dict | None
    design_plan: DesignProposal
    design_plan_verified: bool | None
    circuit_analysis: CircuitAnalysis
    functional_partition: FunctionalPartition
    schematic_layout: dict
    schematic_draft: int
    layout_feedback: list[str]
    layout_retry: Literal["redraw", "replan", "revise_proposal"] | None
    layout_audits: list[dict]
    preview_attempts: list[dict]
    schematic_review: dict
    ai_summary: str
    attempts: list[dict]
    handoff: dict
    human_approvals: list[dict]
    human_stage: str | None
    human_feedback: str | None
    document_attempts: dict[str, int]
    proposal_replans: int
    proposal_rounds_used: int
    proposal_feedback: list[dict]
    human_schematic_retries: int
    autonomy_notes: list[str]
    auto_approved: list[str]
    status: Literal["passed", "failed", "error", "needs_human_review"] | None
    failed_stage: str
    reason: str


REUSABLE_OUTPUT_ENTRIES = {"reports", "summary.json", ".kicad-config"}
APPROVE_STAGES = {"requirements": "write_design_requirements", "proposal": "write_design_proposal"}


def reserve_output_directory(output: Path) -> Path:
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    if any(path.name not in REUSABLE_OUTPUT_ENTRIES for path in output.iterdir()):
        raise DesignError(f"请选择新建或空的工程目录，避免覆盖文件：{output}")
    (output / "reports").mkdir(exist_ok=True)
    return output


def resume_output_directory(output: Path, approve: str) -> Path:
    """Reopen the directory of a documented handoff so an approved draft can continue."""
    if approve not in APPROVE_STAGES:
        raise DesignError(f"不支持接受草稿的阶段：{approve}")
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    try:
        summary = json.loads((output / "summary.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError) as error:
        raise DesignError(f"无法继续：目录中没有可读取的 summary.json（{output}）") from error
    expected = APPROVE_STAGES[approve]
    if summary.get("failed_stage") != expected:
        found = summary.get("failed_stage") or "无失败阶段"
        raise DesignError(f"无法继续：上次运行停在 {found}，不是 {expected} 的人工审核交接")
    (output / "reports").mkdir(exist_ok=True)
    return output


def load_reviewed_draft(output: Path, document: str, model, *, approved: bool, attempt_number: int = 1):
    folder = output / "reports" / Path(document).stem
    if attempt_number > 1:
        folder = folder / f"attempt-{attempt_number:02d}"
    review = folder / "review.json"
    try:
        record = json.loads(review.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError) as error:
        raise DesignError(f"找不到可继续的审核记录：{review.relative_to(output).as_posix()}") from error
    rounds = [item for item in record.get("rounds") or [] if isinstance(item, dict)]
    if approved:
        number = record.get("approved_round")
        attempt = next((item for item in rounds if item.get("round") == number), None)
        role = "已通过的"
    else:
        attempt = next((item for item in reversed(rounds) if item.get("structured_draft")), None)
        role = "最后一轮"
    if attempt is None or not attempt.get("structured_draft"):
        raise DesignError(f"没有找到{role}结构化草稿：{review.relative_to(output).as_posix()}")
    path = output / attempt["structured_draft"]
    try:
        return model.model_validate_json(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError) as error:
        raise DesignError(f"草稿无法解析：{path.relative_to(output).as_posix()}（{error}）") from error


def latest_review_attempt(output: Path, document: str) -> int:
    folder = output / "reports" / Path(document).stem
    numbers = [1]
    for child in folder.glob("attempt-*"):
        suffix = child.name.removeprefix("attempt-")
        if suffix.isdigit():
            numbers.append(int(suffix))
    return max(numbers)


def configured_agents(inputs: RunInputs) -> dict:
    if not (inputs.task or inputs.review):
        return {}
    stages = DESIGN_STAGES if inputs.task else ("schematic_review",)
    config, config_path = read_config(inputs.agent_config)
    result = {"agent_backends": resolve_stage_backends(config, config_path, stages, codex_override=inputs.codex,
                                                        model_override=inputs.model)}
    if inputs.task:
        result["max_document_rounds"] = config.max_document_rounds
        result["max_parallel_agents"] = config.max_parallel_agents
    return result


def prepare_project(state: State) -> dict:
    inputs = state["inputs"]
    if not inputs.project or inputs.project in {".", ".."} or re.search(r"[/\\:]", inputs.project):
        raise DesignError("工程名称必须是一个文件名")
    if inputs.schematic is None and not inputs.task:
        raise DesignError("a new schematic requires an AI task")
    if inputs.layout_only and (inputs.schematic is None or not inputs.task):
        raise DesignError("layout-only mode requires an existing schematic and an AI task")
    if inputs.approve and not inputs.task:
        raise DesignError("接受文档草稿继续运行需要设计任务")
    if inputs.autonomy not in {1, 2, 3}:
        raise DesignError("AI 辅助程度必须是 1、2 或 3")
    if inputs.autonomy == 3 and inputs.approve:
        raise DesignError("3 档自动起草、修订和审核文档，手动接受草稿请选择 1 或 2 档")
    if inputs.autonomy == 1 and inputs.approval is None:
        raise DesignError("1 档需要人工审核，但本次运行没有提供审批接口")
    if inputs.schematic is not None and not inputs.schematic.is_file():
        raise DesignError(f"找不到输入工程或原理图 {inputs.schematic}")
    inputs = replace(inputs, schematic=inputs.schematic.resolve() if inputs.schematic else None)
    # Preflight templates, backends and KiCad before reserving the directory or calling any AI stage.
    # Tool and configuration errors then neither consume document rounds nor lock the output directory.
    result = configured_agents(inputs)
    directory = inputs.templates_dir
    has_word = inputs.task and directory is not None and any((directory / name).is_file()
                                                             for name in TEMPLATE_NAMES.values())
    result["templates"] = load_templates(directory, allow_word=bool(has_word))
    executable, library_root = find_tools(inputs.executable, inputs.library_root)
    output = resume_output_directory(inputs.output, inputs.approve) if inputs.approve else reserve_output_directory(inputs.output)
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
    return {"schematic_project": project, "snapshot": snapshot, "source_snapshot": snapshot, "library": library,
            "kicad": kicad, "materials": MaterialLibrary(inputs.output, library, include_3d=not inputs.schematic_only),
            "artifacts": artifacts}


def document_context(inputs: RunInputs, fields: dict[str, str]) -> dict:
    return {
        "project": inputs.project, "user_task": inputs.task,
        "input": inputs.schematic.name if inputs.schematic else "从空白原理图新建。",
        "deliverables": fields["scope"], "board_constraints": fields["board_constraints"],
        "engineering_acceptance": fields["acceptance"], "layout_only": inputs.layout_only,
    }


def document_handoff(stage: str, report: str, *, max_rounds: int, autonomous: bool = False) -> dict:
    detail = "自动修订已结束" if autonomous else "请人工接入并处理审核问题"
    return {"status": "failed" if autonomous else "needs_human_review", "failed_stage": stage,
            "reason": f"设计文档经过 {max_rounds} 轮仍未通过，{detail}。详见 {report}"}


HANDOFF_TITLES = {
    "write_design_requirements": "设计需求需要人工介入",
    "write_design_proposal": "设计方案需要人工介入",
    "review_schematic": "原理图 AI 审核未通过",
    "verify_schematic": "原理图验证未通过",
    "preview_schematic": "原理图视觉检查未通过",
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


def last_review_draft(output: Path, report: str | None, *, include_structured: bool = False) -> str | None:
    if not report:
        return None
    try:
        record = json.loads((output / report).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError):
        return None
    for attempt in reversed(record.get("rounds") or []):
        if isinstance(attempt, dict):
            draft = attempt.get("draft") or (attempt.get("structured_draft") if include_structured else None)
            if draft and (output / draft).is_file():
                return draft
    return None


def build_handoff(state: State) -> dict:
    """Describe how a human continues a run that stopped short of passing."""
    inputs, artifacts = state["inputs"], state.get("artifacts") or {}
    status, stage = state.get("status"), state.get("failed_stage") or ""
    output = inputs.output
    actions: list[dict] = []

    def add_open(label: str, path: str | None) -> None:
        if path and (output / path).is_file():
            actions.append({"kind": "open", "label": label, "path": path})

    def add_retry() -> None:
        actions.append({"kind": "rerun", "label": "修改输入后重新运行",
                        "output": next_output_path(output, "rerun")})

    if stage == "write_design_requirements":
        steps = [
            "打开审核记录，逐条核对最后一轮的阻断意见，并查看该轮草稿确认实际提交内容。",
            "判断问题来自任务描述或约束缺失、器件与封装选择不当，还是审核意见需要人工裁决。",
            "若判断最后一轮草稿可以接受，可直接“接受最后一轮草稿并继续”；否则修改输入后重新运行，"
            "重新运行会重新起草并由独立会话审核。",
        ]
        report = artifacts.get("requirements_review")
        draft = last_review_draft(output, report)
        add_open("查看审核记录", report)
        add_open("查看最后一轮草稿", draft)
        if status == "needs_human_review" and draft:
            actions.append({"kind": "approve", "label": "接受最后一轮草稿并继续",
                            "approve": "requirements", "output": output.as_posix()})
        add_retry()
    elif stage == "write_design_proposal":
        steps = [
            "打开方案审核记录，逐条核对最后一轮的阻断意见，并查看该轮草稿确认实际提交内容。",
            "判断问题来自需求覆盖、器件与封装选择、关键连接，还是审核意见需要人工裁决。",
            "若判断最后一轮草稿可以接受，可直接“接受最后一轮草稿并继续”，已通过审核的需求会沿用；"
            "否则修改输入后重新运行，需求和方案都会重新起草和审核。",
        ]
        report = artifacts.get("proposal_review")
        draft = last_review_draft(output, report)
        add_open("查看审核记录", report)
        add_open("查看最后一轮草稿", draft)
        if status == "needs_human_review" and draft:
            actions.append({"kind": "approve", "label": "接受最后一轮草稿并继续",
                            "approve": "proposal", "output": output.as_posix()})
        add_retry()
    else:
        if stage == "review_schematic":
            steps = [
                "打开原理图审核报告，按页码与位号核对未通过的检查项和模型建议。",
                "在 KiCad 中修正对应页的符号、LCSC 料号、封装或连接，保存工程。",
                "使用“用修复后的工程继续验证”，工作流会在新目录中重新执行 AI 审核、ERC 和后续 PCB 流程；"
                "如不需要再次 AI 审核，可在表单中取消“启用 AI 逐页审核”。",
            ]
            add_open("查看审核报告", artifacts.get("schematic_review") or REVIEW_REPORT)
        elif stage == "verify_schematic":
            steps = [
                "查看 ERC、布局一致性或网表报告，确认失败来自电气规则、版面对齐还是设计计划不一致。",
                "在 KiCad 中修正原理图；如果是板框或固定位置冲突，同时调整板规或封装位置。",
                "使用“用修复后的工程继续验证”；修复要落在原理图上，只改报告或输出文档不会生效。",
            ]
            add_open("查看布局一致性报告", artifacts.get("layout_conformance"))
            add_open("查看 ERC 报告", (state.get("erc") or {}).get("report"))
        elif stage == "preview_schematic":
            steps = [
                "打开视觉检查报告，按页核对重叠、越界、不可读标注等错误。",
                "在 KiCad 中调整符号和标注位置，保存工程。",
                "使用“用修复后的工程继续验证”，重新渲染并检查后进入 PCB 流程。",
            ]
            add_open("查看视觉检查报告", artifacts.get("visual_review"))
        elif stage == "verify_board":
            steps = [
                "查看最近一次 DRC 报告，确认剩余违规、未布线连接或与原理图不一致的项。",
                "优先修正原理图、板规或固定封装位置；工作流会重新生成 PCB，直接在 PCB 上改线不会被沿用。",
                "使用“用修复后的工程继续验证”，或调整板规后重新运行。",
            ]
            attempts = state.get("attempts") or []
            drc = attempts[-1].get("drc") if attempts else None
            add_open("查看 DRC 报告", drc.get("report") if isinstance(drc, dict) else None)
        else:
            steps = [
                "查看日志、错误信息和 reports/ 下的报告，确认中止原因。",
                "修正输入路径、后端配置、模板或 KiCad 环境后重新运行。",
                "如已生成可修复的 KiCad 工程，可打开工程修正后使用“用修复后的工程继续验证”。",
            ]
        project = artifacts.get("project")
        if inputs.task:
            steps = [steps[0], "按报告补齐需求、方案或物料证据，再使用原设计任务重新运行。"]
        elif project and (output / project).is_file():
            actions.append({
                "kind": "continue", "label": "用修复后的工程继续验证", "source": project,
                "output": next_output_path(output, "continue"),
                "review": stage == "review_schematic", "schematic_only": inputs.schematic_only,
            })
        add_retry()
        title = HANDOFF_TITLES.get(stage, "运行未完成，需要人工处理")
        if status == "error":
            steps.insert(0, "本次运行因工具或后端错误中止，请先根据失败原因和日志修复环境，再继续。")
        return {"stage": stage or None, "title": title, "steps": steps, "actions": actions}

    title = HANDOFF_TITLES.get(stage, "设计文档需要人工介入")
    if status == "error":
        steps.insert(0, "本次运行因工具或后端错误中止，请先根据失败原因和日志修复环境，再重新运行。")
    return {"stage": stage, "title": title, "steps": steps, "actions": actions}


def write_design_requirements(state: State) -> dict:
    inputs = state["inputs"]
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
    artifacts = {**state["artifacts"]}
    updates: State = {"document_fields": values, "artifacts": artifacts}
    if inputs.task:
        template = word_template(REQUIREMENTS_DOCX, inputs.templates_dir)
        backends = state["agent_backends"]
        context = document_context(inputs, values)
        fields = {**values, "source_schematic": context["input"]}
        autonomous = inputs.autonomy == 3
        max_rounds = state.get("max_document_rounds", DEFAULT_DOCUMENT_ROUNDS)
        required_bounds = []
        if autonomous and not inputs.layout_only:
            if re.search(r"[0-9]\s*(?:nA(?![a-z])|纳安)", inputs.task, re.IGNORECASE):
                required_bounds.append("low_current_input")
            if re.search(r"(?<![0-9.])24\s*(?:V(?![a-z])|伏)", inputs.task, re.IGNORECASE) and re.search(
                r"供电|电源|(?:supply|power)", inputs.task, re.IGNORECASE
            ):
                required_bounds.append("dc_power")

        def render_requirements(candidate: RequirementsDraft, path: Path) -> str:
            categories = {item.category for item in candidate.items}
            if missing := {"功能需求", "性能需求"} - categories:
                raise DesignError(f"需求缺少条目：{'、'.join(sorted(missing))}")
            if autonomous and candidate.open_questions:
                raise DesignError("需求仍有关键待确认事项：" + "；".join(candidate.open_questions))
            missing_bounds = []
            if "low_current_input" in required_bounds and candidate.low_current_input is None:
                missing_bounds.append("选择负担电压上限、最小源直流并联电阻和分配的误差")
            if "dc_power" in required_bounds and candidate.dc_power is None:
                missing_bounds.append("选择 24 V 输入稳态电流上限、启动浪涌峰值和持续时间")
            if missing_bounds:
                raise DesignError("请将带依据的自主设计边界写入结构化字段：" + "；".join(missing_bounds))
            if candidate.low_current_input and (issue := candidate.low_current_input.validation_issue(candidate.overview)):
                raise DesignError(issue)
            return render_markdown(template, path, inputs.project, requirement_sections(candidate, fields))

        review_path = (Path("reports") / Path(REQUIREMENTS).stem / "review.json").as_posix()
        attempt_number = (state.get("document_attempts", {}).get("requirements")
                          or latest_review_attempt(inputs.output, REQUIREMENTS))
        if attempt_number > 1:
            review_path = (Path("reports") / Path(REQUIREMENTS).stem /
                           f"attempt-{attempt_number:02d}" / "review.json").as_posix()
        revision = None
        prior = None
        if inputs.autonomy == 1 and state.get("human_stage") == "requirements":
            prior = state["requirements"].model_dump(mode="json") if "requirements" in state else None
            revision = [{"location": "人工审核", "issue": state.get("human_feedback") or "",
                         "correction": "按人工审核意见修改，并保持文档结构完整。"}]
        if inputs.approve in {"requirements", "proposal"}:
            if not (inputs.output / review_path).is_file():
                raise DesignError(f"找不到需求审核记录：{review_path}")
            draft = load_reviewed_draft(inputs.output, REQUIREMENTS, RequirementsDraft,
                                        approved=inputs.approve == "proposal", attempt_number=attempt_number)
            report = review_path
            artifacts["requirements_review"] = report
            text = render_requirements(draft, inputs.output / REQUIREMENTS)
        else:
            try:
                draft, report, text = draft_and_review(
                    inputs.output, REQUIREMENTS, RequirementsDraft, author=backends["design_requirements"],
                    reviewer=backends["requirements_review"],
                    draft_instructions=REQUIREMENTS_INSTRUCTIONS + (AUTONOMY_REQUIREMENTS if autonomous else ""),
                    review_criteria=REQUIREMENTS_CRITERIA + (AUTONOMY_REQUIREMENTS_REVIEW if autonomous else ""),
                    context={**context, "template": template.name, "outline": REQUIREMENTS_OUTLINE,
                              "autonomy": inputs.autonomy, "required_engineering_bounds": required_bounds},
                    render=render_requirements, progress=inputs.review_progress,
                    previous=prior, feedback=revision, attempt_number=attempt_number, autonomous=autonomous,
                    max_rounds=max_rounds, compose=draft_requirements,
                    max_parallel_agents=state.get("max_parallel_agents", DEFAULT_MAX_PARALLEL_AGENTS),
                    sections=lambda candidate: requirement_sections(candidate, fields),
                    resume=inputs.resume_document == "write_design_requirements",
                    initial_draft=inputs.requirements_candidate,
                )
            except (AgentError, TemplateError) as error:
                artifacts["requirements_review"] = review_path
                return {**updates, "status": "error", "failed_stage": "write_design_requirements",
                        "reason": f"{type(error).__name__}: {error}"}
            artifacts["requirements_review"] = report
            if draft is None:
                if last := last_review_draft(inputs.output, report, include_structured=True):
                    artifacts["requirements_draft"] = last
                return {**updates, **document_handoff("write_design_requirements", report, max_rounds=max_rounds,
                                                      autonomous=autonomous)}
        updates["requirements"] = draft
        updates["reviewed_requirements_text"] = text
        updates["human_stage"] = None
        updates["human_feedback"] = None
    else:
        write_document(inputs.output / REQUIREMENTS, state["templates"][REQUIREMENTS], values)
    artifacts["design_requirements"] = REQUIREMENTS
    return updates


def write_design_proposal(state: State) -> dict:
    inputs, artifacts = state["inputs"], state["artifacts"]
    proposal_artifacts = {**artifacts}
    updates: State = {"artifacts": proposal_artifacts}
    snapshot, project = state["snapshot"], state["schematic_project"]
    if inputs.task:
        requirements = state["requirements"].numbered_items()
        requirement_ids = {identifier for identifier, _ in requirements}
        autonomous = inputs.autonomy == 3
        max_rounds = state.get("max_document_rounds", DEFAULT_DOCUMENT_ROUNDS)
        source_snapshot = state.get("source_snapshot", snapshot)
        source_netlist = None
        if inputs.schematic is not None:
            if prior_netlist := artifacts.get("source_netlist"):
                source_netlist = inputs.output / prior_netlist
            else:
                source_netlist = state["kicad"].export_netlist(inputs.output / project.primary, name="source-netlist")
            proposal_artifacts["source_netlist"] = source_netlist.relative_to(inputs.output).as_posix()
        word = word_template(PROPOSAL_DOCX, inputs.templates_dir)
        backends, materials = state["agent_backends"], state["materials"]
        analysis = None
        context = {
            **document_context(inputs, state["document_fields"]), "template": word.name, "outline": PROPOSAL_OUTLINE,
            "approved_requirements": state["reviewed_requirements_text"],
            "approved_requirement_items": {identifier: item.model_dump(mode="json") for identifier, item in requirements},
            "approved_requirement_overview": state["requirements"].model_dump(mode="json", exclude={"items"}),
            "required_ids": sorted(requirement_ids), "autonomy": inputs.autonomy,
            "source_netlist_xml": source_netlist.read_text(encoding="utf-8-sig") if source_netlist else None,
            "source_netlist_file": proposal_artifacts.get("source_netlist"),
            "source_schematics": {file.as_posix(): page.source for file, page in source_snapshot.files.items()},
            "verified_pin_notes": PUBLISHED_PIN_GUIDANCE,
        }

        def render_proposal(candidate: ProposalDraft, path: Path) -> str:
            nonlocal analysis
            coverage = [item.requirement_id for item in candidate.coverage]
            if len(coverage) != len(requirement_ids) or set(coverage) != requirement_ids:
                raise DesignError(f"方案必须逐项且唯一对应已审核需求 {', '.join(sorted(requirement_ids))}")
            endpoints = {(pin.ref, pin.pin) for net in candidate.critical_connections for pin in net.endpoints}
            for pin in candidate.interface_pins:
                if (pin.ref, pin.pin) not in endpoints:
                    raise DesignError(f"接口管脚 {pin.ref}.{pin.pin} 未定义于方案网络")
            validate_plan_parts(candidate, materials)
            analysis = analyze_circuit(project, source_snapshot, candidate, materials, source_netlist=source_netlist)
            validate_proposal_completeness(candidate, analysis, dict(requirements),
                                           new_design=inputs.schematic is None, layout_only=inputs.layout_only,
                                           assess_coverage_in_review=inputs.approve != "proposal")
            physical_pins = {(part.ref, pin.number) for part in analysis.components for pin in part.pins}
            for pin in candidate.controller_pins:
                if (pin.ref, pin.pin) not in physical_pins:
                    raise DesignError(f"MCU/FPGA 管脚 {pin.ref}.{pin.pin} 不存在于导入符号")
            return render_markdown(word, path, inputs.project, proposal_sections(candidate, inputs.project, materials))

        review_path = (Path("reports") / Path(PROPOSAL).stem / "review.json").as_posix()
        attempt_number = (state.get("document_attempts", {}).get("proposal")
                          or latest_review_attempt(inputs.output, PROPOSAL))
        if attempt_number > 1:
            review_path = (Path("reports") / Path(PROPOSAL).stem /
                           f"attempt-{attempt_number:02d}" / "review.json").as_posix()
        revision = state.get("proposal_feedback")
        prior = state["design_plan"].model_dump(mode="json") if revision else None
        if inputs.autonomy == 1 and state.get("human_stage") == "proposal":
            prior = state["design_plan"].model_dump(mode="json") if "design_plan" in state else None
            revision = [{"location": "人工审核", "issue": state.get("human_feedback") or "",
                         "correction": "按人工审核意见修改方案，并保持需求覆盖和接口定义完整。"}]
        if inputs.approve == "proposal":
            if not (inputs.output / review_path).is_file():
                raise DesignError(f"找不到方案审核记录：{review_path}")
            plan = load_reviewed_draft(inputs.output, PROPOSAL, ProposalDraft, approved=False,
                                       attempt_number=attempt_number)
            report = review_path
            proposal_artifacts["proposal_review"] = report
            text = render_proposal(plan, inputs.output / PROPOSAL)
        else:
            try:
                plan, report, text = draft_and_review(
                    inputs.output, PROPOSAL, ProposalDraft, author=backends["design_plan"],
                    reviewer=backends["proposal_review"],
                    draft_instructions=PLAN_INSTRUCTIONS + PROPOSAL_INSTRUCTIONS +
                    (AUTONOMY_PROPOSAL if autonomous else ""),
                    review_criteria=PROPOSAL_CRITERIA, context=context, render=render_proposal,
                    progress=inputs.review_progress, previous=prior, feedback=revision,
                    attempt_number=attempt_number, autonomous=autonomous,
                    max_rounds=max_rounds - state.get("proposal_rounds_used", 0),
                    rounds_used=state.get("proposal_rounds_used", 0),
                    compose=lambda calls, author, instructions, context: draft_proposal(
                        calls, author, instructions, context, materials=materials if inputs.schematic is None else None,
                        initial_outline=inputs.proposal_framework,
                        initial_chapters=inputs.proposal_chapters if context["previous_draft"] is None else ()),
                    max_parallel_agents=state.get("max_parallel_agents", DEFAULT_MAX_PARALLEL_AGENTS),
                    sections=lambda candidate: proposal_sections(candidate, inputs.project, materials),
                    review_dependencies=proposal_review_dependencies,
                    review_unresolved_coverage=lambda candidate: {
                        row.requirement_id: {"original_requirement": context["approved_requirement_items"][row.requirement_id],
                                             "coverage": row.model_dump(mode="json")}
                        for row in candidate.coverage if row.status == "blocked"
                    },
                    resume=inputs.resume_document == "write_design_proposal",
                )
            except (AgentError, TemplateError) as error:
                proposal_artifacts["proposal_review"] = review_path
                return {**updates, "status": "error", "failed_stage": "write_design_proposal",
                        "reason": f"{type(error).__name__}: {error}"}
            proposal_artifacts["proposal_review"] = report
            if plan is None:
                if last := last_review_draft(inputs.output, report, include_structured=True):
                    proposal_artifacts["proposal_draft"] = last
                return {**updates, **document_handoff("write_design_proposal", report, max_rounds=max_rounds,
                                                      autonomous=autonomous)}
            if autonomous:
                review_record = json.loads((inputs.output / report).read_text(encoding="utf-8"))
                updates["proposal_rounds_used"] = state.get("proposal_rounds_used", 0) + review_record["approved_round"]
        for component in plan.components:
            imported = materials.parts[component.lcsc_part]
            materials.register(imported)
            if imported.revision_report:
                proposal_artifacts[f"library_revision_{imported.code}"] = imported.revision_report
        (state["kicad"].reports / PLAN_REPORT).write_text(plan.model_dump_json(indent=2) + "\n", encoding="utf-8")
        updates["design_plan"] = plan
        updates["circuit_analysis"] = analysis
        updates["reviewed_proposal_text"] = text
        updates["human_stage"] = None
        updates["human_feedback"] = None
        updates["proposal_feedback"] = []
        proposal_artifacts["design_proposal"] = PROPOSAL
        proposal_artifacts["design_plan"] = f"reports/{PLAN_REPORT}"
        return updates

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
    write_document(inputs.output / PROPOSAL, state["templates"][PROPOSAL], values)
    proposal_artifacts["design_proposal"] = PROPOSAL
    return updates


def analyze_schematic_circuit(state: State) -> dict:
    output, artifacts = state["inputs"].output, state["artifacts"]
    analysis = state["circuit_analysis"]
    (output / CIRCUIT_ANALYSIS_REPORT).write_text(analysis.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return {"artifacts": {**artifacts, "circuit_analysis": CIRCUIT_ANALYSIS_REPORT}}


def partition_schematic_functions(state: State) -> dict:
    partition = partition_circuit(state["circuit_analysis"], state["design_plan"])
    (state["inputs"].output / FUNCTIONAL_PARTITION_REPORT).write_text(partition.model_dump_json(indent=2) + "\n",
                                                                    encoding="utf-8")
    return {"functional_partition": partition,
            "artifacts": {**state["artifacts"], "functional_partition": FUNCTIONAL_PARTITION_REPORT}}


def design_document_texts(state: State) -> tuple[str, str]:
    if "reviewed_proposal_text" in state:
        return state["reviewed_requirements_text"], state["reviewed_proposal_text"]
    output = state["inputs"].output
    return ((output / REQUIREMENTS).read_text(encoding="utf-8"), (output / PROPOSAL).read_text(encoding="utf-8"))


def plan_schematic_geometry(state: State) -> dict:
    inputs, artifacts = state["inputs"], state["artifacts"]
    requirements, proposal = design_document_texts(state)
    layout = plan_schematic_layout(state["schematic_project"], state["circuit_analysis"], state["functional_partition"],
                                   backend=state["agent_backends"]["schematic_layout"], reports=state["kicad"].reports,
                                   task=inputs.task, layout_only=inputs.layout_only,
                                   requirements=requirements, proposal=proposal,
                                   round_number=state.get("schematic_draft", 0) + 1,
                                   feedback=state.get("layout_feedback", []),
                                   previous=state.get("schematic_layout") if state.get("layout_retry") != "revise_proposal" else None,
                                   new_design=inputs.schematic is None)
    return {"schematic_layout": layout, "layout_retry": None,
            "artifacts": {**artifacts, "schematic_layout": LAYOUT_REPORT}}


def edit_schematic_with_ai(state: State) -> dict:
    inputs, artifacts = state["inputs"], state["artifacts"]
    requirements, proposal = design_document_texts(state)
    attempt = state.get("schematic_draft", 0) + 1
    suffix = f"-{attempt:02d}" if state.get("schematic_layout") is not None else ""
    edit_report = f"reports/schematic-edits{suffix}.json"
    layout = state.get("schematic_layout")
    try:
        if layout and layout.get("native"):
            markers = plan_supply_markers(state["circuit_analysis"], state["design_plan"],
                                          state["agent_backends"]["schematic_design"], state["schematic_project"],
                                          state["kicad"].reports / f"supply-markers-{attempt:02d}.json")
            snapshot, summary = render_native_schematic(state["schematic_project"], state["snapshot"], layout,
                                                        state["circuit_analysis"], state["materials"],
                                                        inputs.output / edit_report, supply_markers=markers)
        else:
            snapshot, summary = edit_schematic(state["schematic_project"], state["snapshot"], inputs.task, state["library"].root,
                                               state["kicad"].reports, state["agent_backends"]["schematic_design"],
                                               materials=state["materials"], design_requirements=requirements, design_proposal=proposal,
                                               layout=layout, feedback=state.get("layout_feedback"),
                                               layout_only=inputs.layout_only, attempt=attempt)
    except AgentError:
        raise
    except DesignError as error:
        if inputs.autonomy != 3:
            raise
        result = {"schematic_draft": attempt, "artifacts": artifacts.copy()}
        if (inputs.output / edit_report).is_file():
            result["artifacts"]["ai_edits"] = edit_report
        if attempt < MAX_AUTONOMY_DRAFTS:
            return {**result, "layout_retry": "redraw", "layout_feedback": [str(error)]}
        return {**result, "status": "failed", "failed_stage": "edit_schematic_with_ai", "reason": str(error),
                "layout_retry": None}
    artifacts = {key: value for key, value in artifacts.items() if key not in
                 {"erc_report", "layout_conformance", "netlist", "schematic_pdf", "schematic_previews", "visual_review"}}
    return {"snapshot": snapshot, "ai_summary": summary, "schematic_draft": attempt, "layout_retry": None,
            "layout_feedback": [], "erc": None, "design_plan_verified": None,
            "artifacts": {**artifacts, "ai_edits": edit_report}}


def review_schematic(state: State) -> dict:
    inputs, artifacts = state["inputs"], state["artifacts"]
    requirements, proposal = design_document_texts(state)
    try:
        snapshot, report = review_project(state["schematic_project"], state["snapshot"], requirements, proposal,
                                          materials=state["materials"],
                                          backend=state.get("agent_backends", {}).get("schematic_review"),
                                          progress=inputs.review_progress, layout_planned="schematic_layout" in state,
                                          attempt=state.get("schematic_draft", 1),
                                          parallel_planned_review=(state.get("max_parallel_agents", DEFAULT_MAX_PARALLEL_AGENTS)
                                                                   if inputs.autonomy == 3 and inputs.schematic is None
                                                                   else None))
    except (AgentError, DesignError) as error:
        return {"artifacts": {**artifacts, "schematic_review": REVIEW_REPORT}, "status": "error",
                "failed_stage": "review_schematic", "reason": f"{type(error).__name__}: {error}"}
    summary = {key: value for key, value in report.items() if key != "results"}
    result = {"snapshot": snapshot, "schematic_review": summary,
              "artifacts": {**artifacts, "schematic_review": REVIEW_REPORT}}
    counts = report["counts"]
    if counts["unresolved"] or counts["error"]:
        if (inputs.autonomy == 3 and inputs.task and
                state.get("schematic_draft", 1) < MAX_AUTONOMY_DRAFTS):
            blockers = [item for item in report["results"] if item["verdict"] in {"unresolved", "error"}]
            findings = [f"第 {item['number']} 页 · {item['check_title']} · {item['finding']}" for item in blockers]
            replan = state.get("proposal_replans", 0)
            needs_proposal = any(item["verdict"] == "unresolved" and item.get("repair_scope") == "proposal"
                                 for item in blockers)
            if (needs_proposal and not inputs.layout_only and replan < MAX_AUTONOMOUS_PROPOSAL_REPLANS
                    and state.get("proposal_rounds_used", 0) < state.get("max_document_rounds", DEFAULT_DOCUMENT_ROUNDS)):
                for key in ("design_proposal", "design_proposal_context", "design_plan", "circuit_analysis",
                            "functional_partition", "schematic_layout"):
                    result["artifacts"].pop(key, None)
                return {**result, "layout_retry": "revise_proposal", "proposal_replans": replan + 1,
                        "proposal_feedback": [{"location": "原理图审核", "issue": finding,
                                               "correction": "从方案解决缺失的器件、电路或网络，并提交可核对的证据。"}
                                              for finding in findings],
                        "document_attempts": {**state.get("document_attempts", {}),
                                              "proposal": latest_review_attempt(inputs.output, PROPOSAL) + 1},
                        "autonomy_notes": [*state.get("autonomy_notes", []),
                                           "原理图审核确认方案有缺口，已自动回到方案修订和独立审核。"]}
            if not needs_proposal:
                return {**result, "layout_retry": "redraw", "layout_feedback": findings,
                        "autonomy_notes": [*state.get("autonomy_notes", []),
                                           f"根据原理图审核反馈启动第 {state.get('schematic_draft', 1) + 1} 稿。"]}
        reason = f"schematic review has {counts['unresolved']} unresolved findings and {counts['error']} errors"
        return {**result, "status": "error" if counts["error"] else "failed", "failed_stage": "review_schematic",
                "reason": f"{reason}, see {REVIEW_REPORT}"}
    return result


def verify_schematic(state: State) -> dict:
    inputs = state["inputs"]
    artifacts = state["artifacts"].copy()
    path = inputs.output / artifacts["schematic"]
    result: State = {"artifacts": artifacts}
    limit = MAX_AUTONOMY_DRAFTS if inputs.autonomy == 3 else MAX_SCHEMATIC_DRAFTS

    def retry_or_fail(findings: list[str], reason: str, *, layout: bool = False) -> dict:
        retry = layout or inputs.autonomy == 3
        if retry and inputs.task and state.get("schematic_draft", 1) < limit:
            return {**result, "layout_retry": "redraw", "layout_feedback": findings}
        return {**result, "status": "failed", "failed_stage": "verify_schematic", "reason": reason}

    if layout := state.get("schematic_layout"):
        plan = LayoutPlan.model_validate({key: value for key, value in layout.items() if key not in {"pin_anchors", "native"}})
        findings = check_layout(plan, state["schematic_project"], state["snapshot"])
        number = state["schematic_draft"]
        report_path = f"reports/layout-conformance-{number:02d}.json"
        audit = {"attempt": number, "passed": not findings, "findings": findings, "report": report_path}
        (inputs.output / report_path).write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        artifacts["layout_conformance"] = report_path
        result["layout_audits"] = [*state.get("layout_audits", []), audit]
        if findings:
            return retry_or_fail(findings, f"原理图与布局规划存在 {len(findings)} 项不一致，见 {report_path}",
                                 layout=True)
    library = state["library"]
    pages = state["snapshot"].files.values()
    library.write_symbol_table(inputs.output, tuple(dict.fromkeys(item for page in pages for item in page.library_ids)))
    library.write_footprint_references(inputs.output, tuple(dict.fromkeys(item for page in pages for item in page.footprint_ids)))
    kicad = state["kicad"]
    erc = kicad.check("erc", path)
    artifacts["erc_report"] = erc.report
    if not erc.passed:
        result["erc"] = erc.summary()
        return retry_or_fail([f"ERC 错误 {erc.errors} 项、警告 {erc.warnings} 项，见 {erc.report}"],
                             f"ERC reported {erc.errors} errors and {erc.warnings} warnings")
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
            return retry_or_fail([str(error)], str(error))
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
    if blockers:
        limit = MAX_AUTONOMY_DRAFTS if inputs.autonomy == 3 else MAX_SCHEMATIC_DRAFTS
        if "schematic_layout" in state and number < limit:
            return {**result, "layout_retry": "replan", "layout_feedback": blockers}
        return {**result, "status": "failed", "failed_stage": "preview_schematic",
                "reason": f"视觉复核发现 {len(blockers)} 项错误，见 {report_path}"}
    if inputs.schematic_only:
        result["status"] = "passed"
    return result


def _gate_artifacts(state: State, mapping: dict[str, str]) -> dict[str, str]:
    artifacts = state.get("artifacts") or {}
    return {label: artifacts[key] for label, key in mapping.items() if artifacts.get(key)}


def _human_gate(state: State, stage: str, title: str, artifacts: dict[str, str]) -> dict:
    inputs = state["inputs"]
    if inputs.autonomy != 1 or state.get("status") in {"failed", "error", "needs_human_review"}:
        return {}
    if stage in {"requirements", "proposal"} and not inputs.task:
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
    if stage in {"requirements", "proposal"}:
        attempts = dict(state.get("document_attempts", {}))
        attempts[stage] = attempts.get(stage, 1) + 1
        if attempts[stage] > MAX_DOCUMENT_ATTEMPTS:
            return {**updates, "status": "needs_human_review",
                    "failed_stage": f"write_design_{stage}",
                    "reason": f"人工已连续打回 {MAX_DOCUMENT_ATTEMPTS - 1} 次，请直接处理文档后重新运行"}
        updates["document_attempts"] = attempts
    elif stage == "schematic":
        retries = state.get("human_schematic_retries", 0) + 1
        if retries > MAX_HUMAN_SCHEMATIC_RETRIES:
            return {**updates, "status": "needs_human_review", "failed_stage": "edit_schematic_with_ai",
                    "reason": f"人工已连续打回原理图 {MAX_HUMAN_SCHEMATIC_RETRIES} 次，请人工处理后重新运行"}
        updates["human_schematic_retries"] = retries
        updates["layout_feedback"] = [feedback]
    elif len(state.get("attempts", [])) >= len(STRATEGIES):
        return {**updates, "status": "needs_human_review", "failed_stage": "route_board",
                "reason": "全部布线策略均已尝试，请人工检查 PCB 与板规后重新运行"}
    return updates


def gate_requirements(state: State) -> dict:
    return _human_gate(state, "requirements", "设计需求已通过 AI 审核，请确认是否进入方案设计",
                       _gate_artifacts(state, {"设计需求": "design_requirements", "审核记录": "requirements_review"}))


def gate_proposal(state: State) -> dict:
    return _human_gate(state, "proposal", "设计方案已通过 AI 审核，请确认是否开始原理图设计",
                       _gate_artifacts(state, {"设计方案": "design_proposal", "审核记录": "proposal_review",
                                               "设计计划": "design_plan"}))


def gate_schematic(state: State) -> dict:
    artifacts = _gate_artifacts(state, {"原理图 PDF": "schematic_pdf", "预览目录": "schematic_previews",
                                        "视觉检查": "visual_review", "逐页审核": "schematic_review",
                                        "网表": "netlist"})
    if erc := (state.get("erc") or {}).get("report"):
        artifacts["ERC 报告"] = erc
    return _human_gate(state, "schematic", "原理图已完成 ERC、渲染和视觉复核，请确认是否进入 PCB 设计", artifacts)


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
    handoff = build_handoff(state) if state.get("status") != "passed" and inputs.autonomy != 3 else None
    artifacts = (state.get("artifacts") or {}).copy()
    if attempts := state.get("attempts"):
        if drc := attempts[-1].get("drc"):
            artifacts["drc_report"] = drc["report"]
    mode = "new" if inputs.schematic is None else ("edit" if inputs.task else "verify")
    request = {
        "mode": mode, "task": inputs.task, "source": str(inputs.schematic) if inputs.schematic else None,
        "rules": inputs.rules.model_dump(), "schematic_only": inputs.schematic_only,
        "layout_only": inputs.layout_only, "review": inputs.review,
        "placements": {ref: [point[0], point[1], angle] for ref, (point, angle) in inputs.placement_overrides.items()},
        "kicad_cli": str(inputs.executable) if inputs.executable else None,
        "library_root": str(inputs.library_root) if inputs.library_root else None,
        "agent_config": str(inputs.agent_config) if inputs.agent_config else None,
        "templates_dir": str(inputs.templates_dir) if inputs.templates_dir else None,
        "model": inputs.model, "approve": inputs.approve, "autonomy": inputs.autonomy,
    }
    payload = {
        "status": state["status"], "failed_stage": state.get("failed_stage"), "reason": state.get("reason"),
        "design": inputs.project, "schematic_only": inputs.schematic_only, "ai_summary": state.get("ai_summary"),
        "mode": mode, "request": request, "handoff": handoff, "autonomy": inputs.autonomy,
        "human_approvals": state.get("human_approvals", []), "auto_approved": state.get("auto_approved", []),
        "autonomy_notes": state.get("autonomy_notes", []),
        "max_document_rounds": state.get("max_document_rounds"),
        "max_parallel_agents": state.get("max_parallel_agents"),
        "proposal_replans": state.get("proposal_replans", 0),
        "agent_backend": common_backend, "agent_backends": stage_backends,
        "design_plan_verified": state.get("design_plan_verified"),
        "layout_only": inputs.layout_only, "schematic_drafts": state.get("schematic_draft", 0),
        "layout_audits": state.get("layout_audits", []), "preview_attempts": state.get("preview_attempts", []),
        "schematic_pages": len(state["snapshot"].pages) if "snapshot" in state else None,
        "schematic_review": state.get("schematic_review"),
        "kicad_version": state.get("kicad_version"), "erc": state.get("erc"),
        "artifacts": artifacts, "routing_attempts": state.get("attempts", []),
        "placements": {p.part.ref: {"at": p.at, "rotation": p.part.rotation} for p in state.get("placements", [])},
    }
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
    stages = (prepare_project, write_design_requirements, gate_requirements, load_schematic,
              write_design_proposal, gate_proposal, analyze_schematic_circuit, partition_schematic_functions,
              plan_schematic_geometry, edit_schematic_with_ai, review_schematic, verify_schematic,
              preview_schematic, gate_schematic, place_board, route_board, verify_board, gate_board)

    for stage in stages:
        graph.add_node(stage.__name__, guard(stage))
    graph.add_node("summarize", guard(summarize))
    graph.add_edge(START, start_stage)

    stopped = {"failed", "error", "needs_human_review"}

    def forward(state: State) -> str:
        return "finish" if state.get("status") else "continue"

    def after_schematic_attempt(state: State) -> str:
        if state.get("status"):
            return "finish"
        return "redraw" if state.get("layout_retry") == "redraw" else "continue"

    def after_review_schematic(state: State) -> str:
        return "finish" if state.get("status") else state.get("layout_retry") or "continue"

    def after_preview(state: State) -> str:
        if not state.get("status") and state.get("layout_retry") == "replan":
            return "replan"
        return "finish" if state.get("status") else "gate"

    def after_gate_requirements(state: State) -> str:
        if state.get("status") in stopped:
            return "finish"
        return "redo" if state.get("human_stage") == "requirements" else "continue"

    def after_gate_proposal(state: State) -> str:
        if state.get("status") in stopped:
            return "finish"
        if state.get("human_stage") == "proposal":
            return "redo"
        return "continue" if state["inputs"].task else "review"

    def after_gate_schematic(state: State) -> str:
        if state.get("status") in stopped:
            return "finish"
        if state.get("human_stage") == "schematic":
            return "redo"
        return "finish" if state["inputs"].schematic_only else "continue"

    def after_verify_board(state: State) -> str:
        if state.get("status") == "passed":
            return "gate"
        return "finish" if state.get("status") else "retry"

    def after_gate_board(state: State) -> str:
        if state.get("status") in stopped:
            return "finish"
        return "redo" if state.get("human_stage") == "board" else "finish"

    finish = {"finish": "summarize"}
    graph.add_conditional_edges("prepare_project", forward,
                                {**finish, "continue": "write_design_requirements"})
    graph.add_conditional_edges("write_design_requirements", forward,
                                {**finish, "continue": "gate_requirements"})
    graph.add_conditional_edges("gate_requirements", after_gate_requirements,
                                {**finish, "continue": "load_schematic", "redo": "write_design_requirements"})
    graph.add_conditional_edges("load_schematic", forward,
                                {**finish, "continue": "write_design_proposal"})
    graph.add_conditional_edges("write_design_proposal", forward,
                                {**finish, "continue": "gate_proposal"})
    graph.add_conditional_edges("gate_proposal", after_gate_proposal,
                                {**finish, "continue": "analyze_schematic_circuit",
                                 "review": "review_schematic", "redo": "write_design_proposal"})
    for previous, following in ((analyze_schematic_circuit, partition_schematic_functions),
                                (partition_schematic_functions, plan_schematic_geometry),
                                (plan_schematic_geometry, edit_schematic_with_ai),
                                (place_board, route_board),
                                (route_board, verify_board)):
        graph.add_conditional_edges(previous.__name__, forward, {**finish, "continue": following.__name__})
    graph.add_conditional_edges("edit_schematic_with_ai", after_schematic_attempt,
                                 {**finish, "continue": "review_schematic", "redraw": "edit_schematic_with_ai"})
    graph.add_conditional_edges("review_schematic", after_review_schematic,
                                 {**finish, "continue": "verify_schematic", "redraw": "edit_schematic_with_ai",
                                  "revise_proposal": "write_design_proposal"})
    graph.add_conditional_edges("verify_schematic", after_schematic_attempt,
                                {**finish, "continue": "preview_schematic", "redraw": "edit_schematic_with_ai"})
    graph.add_conditional_edges("preview_schematic", after_preview,
                                {**finish, "gate": "gate_schematic", "replan": "plan_schematic_geometry"})
    graph.add_conditional_edges("gate_schematic", after_gate_schematic,
                                {**finish, "continue": "place_board", "redo": "edit_schematic_with_ai"})
    graph.add_conditional_edges("verify_board", after_verify_board,
                                {**finish, "retry": "route_board", "gate": "gate_board"})
    graph.add_conditional_edges("gate_board", after_gate_board,
                                {**finish, "redo": "route_board"})
    graph.add_edge("summarize", END)
    recursion_limit = (len(stages) + 6 * (MAX_AUTONOMY_DRAFTS + MAX_AUTONOMOUS_PROPOSAL_REPLANS +
                                          MAX_HUMAN_SCHEMATIC_RETRIES + MAX_DOCUMENT_ATTEMPTS)
                       + 3 * len(STRATEGIES) + 10)
    return graph.compile().with_config(recursion_limit=recursion_limit)
