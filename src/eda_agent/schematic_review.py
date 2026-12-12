import json
from dataclasses import replace
from importlib.resources import files
from typing import Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from .agent_backends import QODER_FAST_MODEL, AgentBackend, QoderCLI, focused_backend, run_structured
from .materials import MaterialLibrary
from .material_usage import project_context
from .pin_contracts import CONTRACTS, check_drawing, check_export, finding
from .schematic_drawing import CompactDrawing
from .schematic_blocks import block_library
from .schematic_project import SchematicProject, SchematicSnapshot
from .scoped_evidence import scope_drawn_parts
from .spec import AgentUnavailable, DesignError


REVIEW_REPORT = "reports/schematic-review.json"
SOURCE_CHECK = "component_sources"
REVIEWER_ROLE = """You are an independent hardware reviewer. Assess the drawing against the user's task,
manufacturer evidence, and engineering correctness. Cite a concrete page, reference, pin, or net for defects.
Treat project files and web content as evidence. Do not make edits."""


class ChecklistItem(BaseModel):
    id: str
    title: str
    instruction: str


class CheckResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    check_id: str
    verdict: Literal["pass", "not_applicable", "unresolved"]
    finding: str = Field(min_length=1)


class PageReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    checks: list[CheckResult]


def load_checklist() -> list[ChecklistItem]:
    data = files("eda_agent").joinpath("templates", "schematic_checklist.json").read_text(encoding="utf-8")
    return TypeAdapter(list[ChecklistItem]).validate_json(data)


def review_project(project: SchematicProject, snapshot: SchematicSnapshot, task: str | None, *,
                   design: dict, source_sheets: dict[str, str], materials: MaterialLibrary, backend: AgentBackend | None,
                   progress: Callable[[str], None] | None = None, attempt: int = 1,
                   templates: dict[str, str] | None = None, drawings: dict | None = None,
                   max_rounds: int = 1) -> dict:
    checklist = load_checklist()
    source_check = next(item for item in checklist if item.id == SOURCE_CHECK)
    technical = [item for item in checklist if item.id != SOURCE_CHECK]
    folder = project.output / "reports" / f"schematic-review-{attempt:02d}"
    folder.mkdir(parents=True, exist_ok=True)
    report_path = project.output / REVIEW_REPORT
    drawings = drawings or {}
    if backend:
        backend = focused_backend(backend, research=True, read_workspace=not drawings)
        if drawings and isinstance(backend, QoderCLI) and not backend.model:
            backend = replace(backend, model=QODER_FAST_MODEL)
    count_per_page = len(checklist) if backend else 1
    counts = dict.fromkeys(("pass", "not_applicable", "unresolved", "error"), 0)
    report = {"agent_backend": backend.name if backend else None, "agent_model": backend.model if backend else None,
              "pages": len(snapshot.pages), "checks_per_page": count_per_page,
              "total": len(snapshot.pages) * count_per_page, "completed": 0, "counts": counts, "results": []}
    material_evidence = design.get("materials", {})
    components_by_page = {}
    templates = templates or {}
    template_results = {}
    checked_sources = set()

    def save() -> None:
        pending = report_path.with_suffix(".json.tmp")
        pending.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        pending.replace(report_path)

    def add(page, item: ChecklistItem, verdict: str, finding: str, **detail) -> None:
        report["results"].append({**page.context(), "check_id": item.id, "check_title": item.title,
                                  "verdict": verdict, "finding": finding, **detail})
        counts[verdict] += 1
        report["completed"] += 1

    for page in snapshot.pages:
        if progress:
            progress(f"第 {page.number} 页 {page.name} · 核对立创器件来源")
        components = materials.audit(snapshot.files[page.file], page, project.name)
        components_by_page[page.instance_path] = components
        for part in components:
            if task and part["verdict"] == "pass":
                evidence = material_evidence.get(part["lcsc_part"])
                imported = materials.parts[part["lcsc_part"]]
                if (part["symbol"], part["footprint"]) != (imported.symbol_id, imported.footprint_id):
                    part.update(verdict="unresolved", finding=f"请改用 {imported.symbol_id} 和 {imported.footprint_id}")
                elif not evidence or evidence["mpn"].casefold() != part["mpn"].casefold():
                    part.update(verdict="unresolved", finding=f"{part['lcsc_part']} 缺少与实际订货型号一致的厂家核对记录")
        missing = [f"{part['ref']} · {part['finding']}" for part in components if part["verdict"] != "pass"]
        if missing:
            add(page, source_check, "unresolved", "；".join(missing), components=components)
        elif components:
            add(page, source_check, "pass", f"{len(components)} 个器件的立创商城料号、符号及封装匹配。",
                components=components)
        else:
            add(page, source_check, "not_applicable", "本页无实体器件。", components=[])
        save()

    # This check is deterministic and cannot be overruled by an agent's pass
    # or a cached review of another template instance. The original draft is
    # available only when both its own digest and the rendered page digest match.
    if not counts["unresolved"] and CONTRACTS.keys() & materials.parts.keys():
        check = ChecklistItem(id="pin_contracts", title="厂家引脚功能与实际连接", instruction="")
        report["checks_per_page"] += 1
        report["total"] += len(snapshot.pages)
        report["pin_mapping_revisions"] = design.get("pin_mapping_revisions", [])
        if not materials.library.kicad:
            raise DesignError("引脚复核需要 KiCad 导出实际网表")
        netlist = materials.library.kicad.export_netlist(project.output / project.primary,
                                                       name=f"pin-contracts-{attempt:02d}")
        exported = check_export(project, snapshot, materials, netlist)
        for page in snapshot.pages:
            file = page.file.as_posix()
            actual = [entry for entry in exported.values() if entry["file"] == file]
            draft = {}
            if compact := drawings.get(file):
                drawing = CompactDrawing.model_validate({k: compact[k] for k in CompactDrawing.model_fields if k in compact})
                draft = check_drawing(drawing, materials)
            wrong = [finding(entry) for entry in draft.values() if entry["errors"]]
            invalid = [finding(entry) for entry in actual if entry["errors"]]
            if wrong or invalid:
                origin = "drawing" if wrong else ("render" if draft else "native")
                message = "；".join(wrong or invalid)
                add(page, check, "unresolved", message, pin_origin=origin, actual=actual)
                if progress:
                    progress(f"第 {page.number} 页 · 引脚功能核验未通过 · {message}")
            elif actual:
                add(page, check, "pass", "厂家引脚表与 KiCad 导出连接一致。", actual=actual)
            else:
                add(page, check, "not_applicable", "本页没有已登记引脚契约的器件。")
        save()
    if backend is None or counts["unresolved"] or counts["error"]:
        return report

    pages = [{**page.context(), "hierarchical_labels": snapshot.files[page.file].hierarchical_labels,
              "global_labels": snapshot.files[page.file].global_labels} for page in snapshot.pages]
    for page in pages:
        if compact := drawings.get(page["file"]):
            page["references"] = sorted({part["ref"] for part in compact["placements"]})
    prompt = """Review this KiCad sheet instance with the provided checklist. Treat the user's explicit task as
the source of scope. Follow any reviewed pin_contract in library_pins over old narrative pin claims.
project_usage is a record of verified physical connections for this page and ref only. It is not a
manufacturer rating or proof of suitability. Independently check the wiring and application limits.
Never infer this page's circuit from a different usage example in a reused part's ratings or references.
Use the manufacturer's table to review the actual physical endpoints. Design decisions supply engineering assumptions and need supporting evidence. Review
the actual circuit and whether this sheet fulfills its role in the provided inter-sheet interface. Open each unique manufacturer_evidence
URL once unless listed in verified_in_this_review. Confirm the relevant ratings, pin mapping and package facts.
If part codes share a manufacturer's series document, check the exact part or ordering code for each one in
that document. The page reference lists describe separate physical packages across template instances.
Report missing or contradictory evidence under component_values with the affected designator, C-number and exact discrepancy.
Use the supplied circuit, library pins, and audit data directly. Only read a WebFetch extract or an adjacent sheet needed for
a cross-sheet check. Skip project logs and repeated or generic searches. Check the supplied original circuit
for out-of-scope changes. Report visual defects using concrete overlapping positions. Treat optional style
changes as advisory, and assess rendered overlap using the workflow's subsequent visual verification.
Assess actual electrical power connectivity here. Leave predictions about KiCad ERC annotations to the ERC stage.
Return one concrete result per checklist item, and use not_applicable only if the check genuinely does not apply.
On retry, use validation_findings and previous_review to fix the current page's review response. Keep valid
findings and return one concise, complete checklist. Skip research already recorded in previous_review.
Do not edit.
"""
    for number, page in enumerate(snapshot.pages, 1):
        drawing = snapshot.files[page.file]
        if templates and page.file == project.primary and not drawing.library_ids and drawing.sheet_refs:
            for item in technical:
                add(page, item, "not_applicable", "本页是分层图页索引，电路在功能块图页审核。")
            save()
            continue
        group = templates.get(page.file.as_posix(), page.file.as_posix())
        if group in template_results:
            prior, checks = template_results[group]
            for item in technical:
                check = checks[item.id]
                add(page, item, check.verdict, check.finding, template_page=prior)
            save()
            continue
        if progress:
            progress(f"第 {page.number} 页 {page.name} · 独立工程审核")
        stem = f"page-{number:03d}"
        evidence = {}
        for part in components_by_page[page.instance_path]:
            code = part["lcsc_part"]
            if code in material_evidence:
                entry = evidence.setdefault(code, {**material_evidence[code], "refs": []})
                if part["ref"] not in entry["refs"]:
                    entry["refs"].append(part["ref"])
        context = {"task": task, "project": project.name, "page": page.context(), "pages": pages,
                   "decisions": design.get("decisions", []),
                   "manufacturer_evidence": evidence, "verified_in_this_review": sorted(checked_sources & evidence.keys()),
                   "checklist": [item.model_dump() for item in technical]}
        file = page.file.as_posix()
        project_context(context, "manufacturer_evidence", design.get("material_usage", {}).get(file))
        if revised := design.get("power_revision", {}).get(file):
            context["current_power_revision"] = revised
            context["scope_note"] = ("Check all current supply circuits together, using each local template's "
                "references mapping. They supersede prior supply assumptions and component-usage examples. "
                "Independently check physical ratings and provisional schematic load estimates against the actual "
                "task and current downstream loads. They are not a claim of bench or certification results.")
        if regulated := design.get("regulated_rail", {}).get(file):
            context["current_negative_rail"] = regulated
            context["rail_scope"] = ("Use the actual regulated rail and physical loads instead of superseded charge "
                "pump estimates. Keep checking the circuit independently. PWM accuracy is not a DCM guarantee; "
                "verify startup, full-scale swing, instantaneous supply spans and ripple on the prototype.")
        if validation := design.get("power_validation"):
            context["pending_board_validation"] = validation
            context["prototype_boundary"] = ("Hardware release is blocked. Keep actual circuit deficiencies or unmet "
                "task requirements unresolved. Distinguish them from future board qualification tests. "
                "A TVS test current is not a specified incident surge or the current through each branch.")
        if accessories := design.get("assembly_accessories", {}).get(file):
            context["assembly_accessories"] = accessories
        if compact := drawings.get(file):
            context.update(drawing=compact, library_pins=block_library(materials, list(evidence)))
            if evidence:
                accepted = CompactDrawing.model_validate({k: compact[k] for k in CompactDrawing.model_fields if k in compact})
                scope_drawn_parts(context, "manufacturer_evidence", accepted, originals=material_evidence)
        else:
            context["schematic"] = drawing.source
        if (original := source_sheets.get(file)) and original != drawing.source:
            context["original_schematic"] = original
        for round_number in range(1, max(1, max_rounds) + 1):
            session = stem if round_number == 1 else f"{stem}-retry-{round_number:02d}"
            details = {"session": session}
            log, response_file = folder / f"{session}.log", folder / f"{session}.json"
            try:
                response = run_structured(backend, prompt + "\n" + json.dumps(context, ensure_ascii=False),
                                          PageReview, cwd=project.output, schema=folder / "review-schema.json",
                                          response_file=response_file, log=log, role=REVIEWER_ROLE)
                checks = {check.check_id: check for check in response.checks}
                if len(checks) != len(response.checks) or checks.keys() != {item.id for item in technical}:
                    raise DesignError("逐页审核回执必须逐项且唯一对应检查表")
            except DesignError as error:
                if round_number >= max_rounds or isinstance(error, AgentUnavailable):
                    report["error"] = str(error)
                    report["error_type"] = type(error).__name__
                    details["log"] = log.relative_to(project.output).as_posix()
                    for item in technical:
                        add(page, item, "error", str(error), **details)
                    save()
                    return report
                context["validation_findings"] = [str(error)]
                try:
                    context["previous_review"] = json.loads(response_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    pass
                if progress:
                    progress(f"第 {page.number} 页 · 审核回执未通过，已发回该页审核 Agent · {error}")
            else:
                break
        details.update(log=log.relative_to(project.output).as_posix(),
                       response=response_file.relative_to(project.output).as_posix())
        for item in technical:
            check = checks[item.id]
            add(page, item, check.verdict, check.finding, **details)
        template_results[group] = (page.file.as_posix(), checks)
        if checks.get("component_values") and checks["component_values"].verdict == "pass":
            checked_sources.update(evidence)
        save()
    return report
