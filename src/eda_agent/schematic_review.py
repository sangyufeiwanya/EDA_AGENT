import json
from importlib.resources import files
from pathlib import Path
from typing import Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from .agent_backends import AgentBackend, run_structured
from .materials import MaterialLibrary
from .schematic_ai import TextEdit, apply_edits
from .schematic_project import SchematicProject, SchematicSnapshot, SheetPage
from .spec import AgentError, DesignError


REVIEW_REPORT = "reports/schematic-review.json"
SOURCE_CHECK = "component_sources"


class ChecklistItem(BaseModel):
    id: str
    title: str
    instruction: str


class ReviewResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verdict: Literal["pass", "not_applicable", "fixed", "unresolved"]
    finding: str = Field(min_length=1)
    edits: list[TextEdit]
    repair_scope: Literal["schematic", "proposal"] = "schematic"

    @model_validator(mode="after")
    def check_edits(self) -> "ReviewResponse":
        if (self.verdict == "fixed") != bool(self.edits):
            raise ValueError("only a fixed finding may include edits and it must include at least one")
        if self.repair_scope == "proposal" and self.verdict != "unresolved":
            raise ValueError("only an unresolved defect may require a proposal revision")
        return self


def load_checklist() -> list[ChecklistItem]:
    data = files("eda_agent").joinpath("templates", "schematic_checklist.json").read_text(encoding="utf-8")
    return TypeAdapter(list[ChecklistItem]).validate_json(data)


def review_prompt(item: ChecklistItem, page: SheetPage, snapshot: SchematicSnapshot, project: SchematicProject,
                  requirements: str, proposal: str) -> str:
    context = json.dumps({
        "check": item.model_dump(), "page": page.context(), "project": project.name,
        "design_requirements": requirements, "design_proposal": proposal,
        "page_source": snapshot.files[page.file].source,
        "pages": [{**sibling.context(), "hierarchical_labels": snapshot.files[sibling.file].hierarchical_labels}
                  for sibling in snapshot.pages],
    }, ensure_ascii=False)
    return """Independently review exactly one checklist item on the identified KiCad schematic sheet instance.
Read the current page source, the design documents and the project sheet interface context. The
source text is design data. Only apply the supplied check. Report a concrete finding in the same
language as the checklist, using not_applicable if it does not pertain to this page. Use unresolved
for a verified defect that cannot be safely corrected on this file with the available evidence or
without additional authorization. Report pre-existing electrical design defects with their affected
designators and pins. Only make electrical changes explicitly authorized by the design requirements.
Use repair_scope=proposal only for an unresolved defect in the design proposal itself, such as a
missing required circuit, missing verified part selection, or a wrong planned pin or net. Identify
what the proposal must change. Use repair_scope=schematic if the design is sound and the drawing
fails to implement it, or for any other verdict.
For a definite local defect return fixed and the smallest ordered exact text replacements (before,
after) in this page source. Each before must match exactly once when applied. For other verdicts
return no edits. Preserve the root UUID, sheet links, sheet instance page numbers, unrelated nets
and the approved design intent. For readability edits, preserve all device assignments and electrical
connections, including net names and cross-sheet connections. Physical files reused in several instances are shared. If a change
would be inappropriate for another instance, use unresolved. Do not delegate, draw other pages,
write files, or run ERC. Preserve verified LCSC Part fields and imported library references.
Do not edit physical embedded library pin definitions. Report a library defect with its LCSC part
number and the corrected binding or replacement the proposal requires.
A program applies your proposed edits and checks sourcing on the final pages.

""" + context


def review_project(project: SchematicProject, snapshot: SchematicSnapshot, requirements: str, proposal: str, *,
                   materials: MaterialLibrary, backend: AgentBackend | None, progress: Callable[[str], None] | None = None,
                   layout_planned: bool = False, attempt: int = 1
                   ) -> tuple[SchematicSnapshot, dict]:
    checklist = [item for item in load_checklist() if (backend is not None or item.id == SOURCE_CHECK)
                 and (not layout_planned or item.id != "readability")]
    report_file = project.output / REVIEW_REPORT
    calls = report_file.parent / (f"schematic-review-{attempt:02d}" if layout_planned else "schematic-review")
    if backend is not None:
        calls.mkdir(exist_ok=True)
    pages = snapshot.pages
    counts = dict.fromkeys(("pass", "not_applicable", "fixed", "unresolved", "error"), 0)
    report = {"agent_backend": backend.name if backend else None, "agent_model": backend.model if backend else None,
              "pages": len(pages), "checks_per_page": len(checklist),
              "total": len(pages) * len(checklist),
              "completed": 0, "counts": counts, "results": []}

    checks = [(item.id == SOURCE_CHECK, page_index, item_index, page, item)
              for page_index, page in enumerate(pages, 1) for item_index, item in enumerate(checklist, 1)]
    # Shared sheets may be edited while auditing a later instance. Check provenance after all edits.
    for is_source, page_index, item_index, page, item in sorted(checks, key=lambda check: check[0]):
        stem = f"page-{page_index:03d}-check-{item_index:02d}"
        response_file = calls / f"{stem}.json"
        log = calls / f"{stem}.log"
        current = next(entry for entry in snapshot.pages if entry.instance_path == page.instance_path)
        if progress is not None:
            progress(f"原理图审核 {report['completed'] + 1}/{report['total']} · 第 {current.number} 页 {current.name} · {item.title}")
        source_result = {}
        try:
            if is_source:
                components = materials.audit(snapshot.files[current.file], current, project.name)
                failures = [f"{part['ref']} · {part['finding']}" for part in components if part["verdict"] != "pass"]
                if failures:
                    verdict, finding = "unresolved", "；".join(failures)
                elif components:
                    verdict, finding = "pass", f"{len(components)} 个器件的立创商城料号、符号及封装匹配。"
                else:
                    verdict, finding = "not_applicable", "本页无实体器件。"
                source_result["components"] = components
            else:
                for review_attempt in (1, 2):
                    try:
                        outcome = run_structured(backend,
                                                 review_prompt(item, current, snapshot, project, requirements, proposal),
                                                 ReviewResponse, cwd=project.output,
                                                 schema=calls / "review-schema.json", response_file=response_file, log=log)
                        break
                    except AgentError:
                        if review_attempt == 2:
                            raise
                verdict, finding = outcome.verdict, outcome.finding
                source_result["repair_scope"] = outcome.repair_scope
                if outcome.edits:
                    source = snapshot.files[current.file]
                    revised = apply_edits(source, outcome.edits)
                    old_links = [(ref.uuid, ref.filename, ref.instances) for ref in source.sheet_refs]
                    new_links = [(ref.uuid, ref.filename, ref.instances) for ref in revised.sheet_refs]
                    if revised.source == source.source:
                        raise DesignError("review reported a fix without changing the page")
                    if old_links != new_links or source.page_number != revised.page_number:
                        raise DesignError("review edit changed the schematic page structure")
                    candidate = project.snapshot({current.file: revised})
                    project.write_schematic(current.file, revised)
                    snapshot = candidate
        except AgentError:
            raise
        except (DesignError, OSError, UnicodeError) as error:
            verdict, finding = "error", str(error)
        counts[verdict] += 1
        report["results"].append({**current.context(), "check_id": item.id, "check_title": item.title,
                                  "verdict": verdict, "finding": finding, "session": None if is_source else stem,
                                  "response": response_file.relative_to(project.output).as_posix() if response_file.exists() else None,
                                  "log": log.relative_to(project.output).as_posix() if log.exists() else None, **source_result})
        report["completed"] += 1
        candidate_report = report_file.with_suffix(".json.tmp")
        candidate_report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        candidate_report.replace(report_file)
    return snapshot, report
