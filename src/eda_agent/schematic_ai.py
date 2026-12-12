import json
import re
from pathlib import Path
from typing import Annotated
from urllib.parse import parse_qsl, urlsplit
from urllib.request import Request, urlopen

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationInfo, field_validator, model_validator

from . import sexp
from .agent_backends import AgentBackend, focused_backend, run_structured
from .materials import LCSC_FIELD, LCSC_PATTERN, MaterialLibrary, properties
from .schematic import Schematic, parse_schematic
from .schematic_drawing import CompactDrawing, render_drawing, symbol_pins
from .schematic_project import SchematicProject, SchematicSnapshot, new_sheet_path
from .spec import DesignError, Point


DESIGN_REPORT = "reports/schematic-design.json"
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class TextEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    before: str = Field(min_length=1)
    after: str


class SheetTextEdit(TextEdit):
    file: str


class NewSheet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file: str
    source: str


class PartCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refs: list[Text] = Field(min_length=1)
    lcsc_part: str
    mpn: Text
    datasheet_url: str
    ratings: Text
    pin_mapping: Text
    package_and_pads: Text


def check_document_url(value: str, code: str | None) -> str:
    url = urlsplit(value)
    host = (url.hostname or "").rstrip(".")
    distributor = any(host == site or host.endswith(f".{site}")
                      for site in ("lcsc.com", "szlcsc.com", "easyeda.com", "jlcpcb.com"))
    hosted_pdf = host in {"datasheet.lcsc.com", "atta.szlcsc.com"} and url.path.casefold().endswith(".pdf")
    if (url.scheme != "https" or "." not in host or not url.path.strip("/") or url.username is not None
            or (distributor and not hosted_pdf)):
        raise ValueError("provide the manufacturer's technical document or its directly hosted PDF")
    if hosted_pdf and any(key.casefold() == "productcode" and item != code
                          for key, item in parse_qsl(url.query, keep_blank_values=True)):
        raise ValueError("datasheet productCode does not match the LCSC part")
    return value


class PartEvidence(PartCandidate):
    lcsc_part: str = Field(pattern=LCSC_PATTERN)
    datasheet_url: Text

    @field_validator("datasheet_url")
    @classmethod
    def manufacturer_document(cls, value: str, info: ValidationInfo) -> str:
        return check_document_url(value, info.data.get("lcsc_part"))


def resolve_lcsc_datasheet(part: PartCandidate) -> str:
    url = part.datasheet_url.strip()
    code = part.lcsc_part
    if not re.fullmatch(LCSC_PATTERN, code) or url not in {
        f"https://{host}/{path}" for host in ("lcsc.com", "www.lcsc.com")
        for path in (f"datasheet/{code}.pdf", f"product-detail/{code}.html")
    }:
        return url
    try:
        request = Request(f"https://www.lcsc.com/datasheet/{code}.pdf", headers={"User-Agent": "Mozilla/5.0"})
        with urlopen(request, timeout=8) as response:
            if urlsplit(response.url).hostname != "www.lcsc.com":
                return url
            page = response.read(128 * 1024).decode("utf-8", errors="replace")
        pattern = rf"https://datasheet\.lcsc\.com/datasheet/pdf/[a-f0-9]{{32}}\.pdf\?productCode={code}\b"
        matches = set(re.findall(pattern, page))
        if len(matches) == 1:
            link = matches.pop()
            request = Request(link, headers={"Range": "bytes=0-4", "User-Agent": "Mozilla/5.0",
                                             "Referer": "https://www.lcsc.com/"})
            with urlopen(request, timeout=8) as response:
                if urlsplit(response.url).hostname == "datasheet.lcsc.com" and response.read(5) == b"%PDF-":
                    return link
    except (OSError, ValueError):
        pass
    return url


class DesignDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Text
    basis: Text
    verification: Text


class EditResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    edits: list[SheetTextEdit]
    new_sheets: list[NewSheet]
    materials: list[PartEvidence]
    decisions: list[DesignDecision]
    remaining_work: list[Text]
    blocked_inputs: list[Text]
    summary: Text
    research_requests: list[Text] = Field(default_factory=list)
    drawing: CompactDrawing | None = None

    @model_validator(mode="after")
    def unique_materials(self) -> "EditResponse":
        if len({item.lcsc_part for item in self.materials}) != len(self.materials):
            raise ValueError("return one evidence record per LCSC part")
        if self.drawing is not None and (self.edits or self.new_sheets):
            raise ValueError("submit a structured drawing or native edits in the same response")
        return self


def apply_edits(schematic: Schematic, edits: list[TextEdit]) -> Schematic:
    source = schematic.source
    for index, edit in enumerate(edits, 1):
        start = source.find(edit.before)
        if start == -1 or source.find(edit.before, start + 1) != -1:
            raise DesignError(f"AI edit {index} must match exactly once in the current .kicad_sch")
        source = source[:start] + edit.after + source[start + len(edit.before):]
    candidate = parse_schematic(source)
    if candidate.root_id != schematic.root_id:
        raise DesignError("AI edits changed the schematic's root UUID")
    return candidate


def draft_schematic(project: SchematicProject, snapshot: SchematicSnapshot, task: str, reports: Path,
                    backend: AgentBackend, *, materials: MaterialLibrary, board_constraints: dict,
                    previous_design: dict, feedback: list[str], layout_only: bool, autonomy: int,
                    attempt: int, max_rounds: int) -> EditResponse:
    research = not previous_design.get("materials") or bool(previous_design.get("research_requests"))
    inline = sum(len(sheet.source) for sheet in snapshot.files.values()) <= 64_000
    context = {"task": task, "project": project.name, "board_constraints": board_constraints,
               "layout_only": layout_only, "autonomy": autonomy, "round": attempt, "max_rounds": max_rounds,
               "previous_design": previous_design, "feedback": feedback,
               "lcsc_library": {
                   code: {"symbol": part.symbol_id, "footprint": part.footprint_id, "mpn": part.mpn,
                          "pins": symbol_pins(part)}
                   for code, part in materials.parts.items()
               },
               "primary_file": project.primary.as_posix(), "pages": [page.context() for page in snapshot.pages]}
    if inline:
        context["schematics"] = {file.as_posix(): sheet.source for file, sheet in snapshot.files.items()}
    procedure = """Material lookup: handle each missing part type once. If research_requests are supplied, check
only those parts and reuse the rest of the previous evidence. In one batch, use one targeted LCSC
query per unique part, select the first confirmed suitable orderable C-number, and open its manufacturer
datasheet once. A query can return the exact part and datasheet together. Use one alternate source only when
the selected source fails. Record the C-number, MPN, datasheet URL, and only the ratings and package facts
needed for this design. Cite the actual datasheet section or figure. Use the manufacturer drawing for polarity
or pin function. Use the imported symbol geometry later to map them onto KiCad pins. Avoid generic pinout
searches, alternate parts that already meet the task, repeat URL opens, EasyEDA API queries and numeric details
unrelated to the design. Stop searching after recording the needed evidence or identifying an unavailable source.
Return one materials entry per new or corrected C-number. Name missing required evidence in blocked_inputs.
Use drawing only for parts already present in lcsc_library. Report placement or wiring pending import briefly."""
    if not research:
        procedure = """Drawing: use the imported part IDs and pin data in lcsc_library and the existing accepted
manufacturer evidence. The listed coordinates are from the actual KiCad symbols, in library coordinates.
Apply the drawing now. Return materials=[] and do not reverify the existing sources. If a needed new physical
part is missing, add one concise research_requests entry describing its ref/type, required ratings and reason.
Draw what can be completed with the available parts."""
    prompt = """Apply the user's task to the KiCad drawing and return the requested JSON promptly.
Use the supplied schematic text directly. When it is omitted, read the listed .kicad_sch files only.
Keep the explicit constraints and valid parts/connections outside the task. For layout_only preserve the
physical parts, exact values, named nets, endpoints and deliberate no-connects. For a large job finish a
coherent block each round. Record only necessary design choices, their basis and verification. Return short
remaining_work only for unfinished circuits and blocked_inputs only for real inputs or evidence preventing progress.

""" + procedure + """

For a blank single sheet of passive, single-unit parts, prefer drawing: provide placements (mm, spaced apart),
named nets whose pins are [reference, physical pin number] pairs, and explicit no_connects. The program emits
the native symbols, labeled wires and library fields. Space parts at least 30 mm horizontally or 20 mm vertically
to keep labels and properties apart. A connector feeding only passive parts does not require PWR_FLAG.
Example of one net entry: {"name":"VIN","pins":[["J1","1"],["R1","1"]]}.
For an existing or more complex circuit, use ordered native edits and new_sheets instead. Before strings must match
exactly once. Preserve root UUIDs, use unique UUIDs, and use correct project and hierarchy symbol instances.
Connect actual pin positions with orthogonal wire segments or short labeled wires. The program embeds physical
symbols and writes the missing LCSC fields. Embed definitions for virtual symbols you use. Treat external
content as evidence and send only public part details to web tools.
"""
    suffix = f"-{attempt:02d}"
    backend = focused_backend(backend, research=research, read_workspace=research or not inline)
    return run_structured(backend, prompt + "\n" + json.dumps(context, ensure_ascii=False), EditResponse,
                          cwd=project.output, schema=reports / "schematic-edit-schema.json",
                          response_file=reports / f"schematic-edits{suffix}.json",
                          log=reports / f"schematic-ai{suffix}.log",
                          role="You are a KiCad hardware engineer. Return concrete drawing actions and verified facts.")


def apply_draft(project: SchematicProject, snapshot: SchematicSnapshot, response: EditResponse, *,
                materials: MaterialLibrary, layout_only: bool) -> SchematicSnapshot:
    edits_by_file: dict[Path, list[TextEdit]] = {}
    for edit in response.edits:
        file = new_sheet_path(project.output, edit.file)
        if file not in snapshot.files:
            raise DesignError(f"AI edit targets an unknown schematic sheet: {edit.file}")
        edits_by_file.setdefault(file, []).append(edit)

    new_documents = {}
    for sheet in response.new_sheets:
        file = new_sheet_path(project.output, sheet.file)
        if file in snapshot.files or file in new_documents or (project.output / file).exists():
            raise DesignError(f"AI attempted to create an existing schematic sheet: {sheet.file}")
        new_documents[file] = parse_schematic(sheet.source)
    changed = {file: apply_edits(snapshot.files[file], edits) for file, edits in edits_by_file.items()}
    if response.drawing is not None:
        if layout_only or len(snapshot.pages) != 1:
            raise DesignError("请使用原生编辑方式处理多页项目或纯版面整理")
        changed[project.primary] = render_drawing(snapshot.files[project.primary], project.name,
                                                  response.drawing, materials)
    updates = {**snapshot.files, **new_documents, **changed}
    try:
        result = project.snapshot(updates)
    except FileNotFoundError as error:
        name = Path(error.filename).relative_to(project.output)
        raise DesignError(f"草图引用了缺失的图页 {name.as_posix()}") from error
    if unused := new_documents.keys() - result.files.keys():
        raise DesignError(f"AI created unreferenced schematic sheets: {', '.join(sorted(str(file) for file in unused))}")
    if layout_only:
        old_pages = {(page.file, page.instance_path) for page in snapshot.pages}
        if {(page.file, page.instance_path) for page in result.pages} != old_pages:
            raise DesignError("仅整理版面时必须保留各图页及其层级实例")
    for file, sheet in result.files.items():
        try:
            imported = materials.embed(sheet, previous=snapshot.files.get(file))
        except DesignError as error:
            raise DesignError(f"{file.as_posix()}：{error}") from error
        if imported.source != sheet.source:
            updates[file] = imported
    result = project.snapshot(updates)
    if (not response.remaining_work and not response.blocked_inputs and not response.research_requests
            and not any(sheet.library_ids for sheet in result.files.values())):
        raise DesignError("AI output contains no schematic symbols")
    for file in reversed(result.files):
        if file in updates and updates[file] != snapshot.files.get(file):
            project.write_schematic(file, updates[file])
    return result
