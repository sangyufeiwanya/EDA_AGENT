import json
import re
from dataclasses import replace
from importlib.resources import files
from typing import Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from . import indicator_polarity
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
    verdict: Literal["pass", "not_applicable", "unresolved", "board_validation_pending"]
    finding: str = Field(min_length=1)
    validation_id: str | None = None


class PageReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    checks: list[CheckResult]


def resolve_board_dispositions(checks, allowed):
    """Keep every finding; an invalid board binding stays blocking, never a pass."""
    reported = set()
    result, rejected = {}, {}
    for check in checks:
        identifier = check.validation_id
        if check.verdict == "board_validation_pending":
            if not identifier or allowed.get(check.check_id) != identifier or identifier in reported:
                rejected[check.check_id] = {"verdict": check.verdict, "validation_id": identifier,
                    "authorized_validation_id": allowed.get(check.check_id)}
            else:
                reported.add(identifier)
        elif identifier is not None:
            rejected[check.check_id] = {"verdict": check.verdict, "validation_id": identifier,
                "authorized_validation_id": allowed.get(check.check_id)}
        if check.check_id in rejected:
            check = check.model_copy(update={"verdict": "unresolved", "validation_id": None})
        result[check.check_id] = check
    return result, rejected


def scoped_decisions(design, witness):
    """Set aside only a generated assignment contradicted by the native input mode."""
    decisions = design.get("decisions", [])
    if not witness or not witness.get("historical_spi2_miso_assignment"):
        return decisions, []
    current, history = [], []
    for row in decisions:
        text = row.get("decision", "") if isinstance(row, dict) else str(row)
        if re.search(r"\bDOUTA\b", text, re.I) and re.search(r"\bSPI[12]\b", text, re.I) and re.search(r"\bMISO\b", text, re.I):
            # Keep other obligations in the prompt, with the exact single stale assertion
            # labelled; do not rewrite safety, timing, or user requirements.
            entry = row if isinstance(row, dict) else {"decision": text}
            current.append({**entry, "historical_clause": "Only the SPI2 MISO receive-pin assignment is stale; "
                            "read the actual verified_spi_link. Other clauses still need review."})
            history.append(text)
        else:
            current.append(row)
    return current, history


def observed_common_return(context):
    """Report a verified terminal assignment rather than trusting a stale passive-use example."""
    usage = context.get("project_usage", {})
    if len(usage) != 1:
        return None
    ref, row = next(iter(usage.items()))
    if not re.fullmatch(r"J[1-9][0-9]*", ref) or row.get("no_connects"):
        return None
    part = context.get("library_pins", {}).get(row["lcsc_part"], {})
    numbers = {pin["number"] for pin in part.get("pins", []) if pin["type"] == "passive"}
    pins = row["pins"]
    if len(pins) < 4 or len(numbers) != len(part.get("pins", [])) or numbers != set(pins):
        return None
    returns = [pin for pin, net in pins.items() if net == "GND"]
    signals = {}
    for pin, net in pins.items():
        if net == "GND":
            continue
        channel = re.fullmatch(r"SIG([1-9][0-9]*)", net)
        if not channel or int(channel[1]) in signals:
            return None
        signals[int(channel[1])] = pin
    if not returns or len(signals) < 2 or sorted(signals) != list(range(1, len(signals) + 1)):
        return None
    return {"physical_ref": row["physical_ref"], "lcsc_part": row["lcsc_part"],
            "total_contacts": len(pins), "signal_channel_to_contact": signals,
            "shared_return_contacts": sorted(returns, key=lambda p: (len(p), p)),
            "return_net": "GND", "dedicated_return_per_channel": False,
            "qualification": "Verify return impedance, crosstalk and error at minimum input on the assembled board."}


def native_page_endpoints(xml, owners):
    """Physical netlist is connectivity evidence; drawing coordinates alone are not."""
    pages = {}
    entries = {}
    for comp in xml.findall("./components/comp"):
        ref = comp.get("ref", "")
        if ref in owners:
            record = {"ref": ref, "mpn": comp.findtext("./fields/field[@name='MPN']"), "pins": {}}
            pages.setdefault(owners[ref], []).append(record)
            entries[ref] = record
    for net in xml.findall("./nets/net"):
        for node in net.findall("node"):
            if entry := entries.get(node.get("ref")):
                kind = node.get("pintype", "")
                entry["pins"].setdefault(node.get("pin"), []).append(
                    {"net": net.get("name"), "pinfunction": node.get("pinfunction"),
                     "no_connect": "no_connect" in kind.split("+")})
    return pages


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
    counts = dict.fromkeys(("pass", "not_applicable", "unresolved", "error", "board_validation_pending"), 0)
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
verified_supply_pins binds exact package, manufacturer pin functions and native rail endpoint. Do not use
a single- or dual-channel family pin table for the quad package, or vice versa.
verified_component_pin_facts carries an exact manufacturer source, checked physical pad assertions,
and the actual native KiCad nets for the named component only. Apply that numbered pinout before evaluating
the circuit; catalog suffixes, package conventions, and selection notes do not change it.
Use native_netlist_endpoints as the physical connectivity authority when present; pin functions and net
names there come from actual KiCad XML. Do not infer a swapped output or open from symbol geometry or
offsets if native confirms the intended endpoint. Report real missing/wrong native pins or power roles. Check the
actual rails and branch topology independently and report every real defect. If you have conflicting
manufacturer evidence cite the exact orderable identity, document and page, and do not recommend wiring
changes merely based on a common package rule.
project_usage is a record of verified physical connections for this page and ref only. It is not a
manufacturer rating or proof of suitability. Independently check the wiring and application limits.
Never infer this page's circuit from a different usage example in a reused part's ratings or references.
A historical application example naming another sheet, function, or reference is not an intrinsic part rating
or current page assignment. For current wire evidence use project_usage, verified library pin/pad numbers,
and the actual drawing. Continue to report genuine intrinsic rating, ordering-code, manufacturer pin function,
or current connectivity conflicts. If only internal plan/drawing-scope commentary was superseded, identify
it as documentation and do not block the electrical checklist or source a part from the stale example.
A misleading part number printed on the currently released drawing or BOM is still a documentation release issue;
distinguish it from commentary and cite the exact visible field before marking unresolved. Never ask for a
physical change only to bring verified circuitry into line with superseded planning text.
Use the manufacturer's table to review the actual physical endpoints. Design decisions supply engineering assumptions and need supporting evidence. Review
the actual circuit and whether this sheet fulfills its role in the provided inter-sheet interface.
When observed_connector_contract is present, compare its actual signal and return contacts directly with
the user's required channel count and any explicit return architecture. If only a generated plan note
assumed separate returns, but the task accepts a common return and the actual wiring and measurement
design permit it, report the superseded assumption and measured-validation needs as documentation, not an
instruction to rewire. Do not call independent return contacts present when the contract says common GND.
If the brief requires independent returns or the common return is electrically inadequate, remain unresolved. Open each unique manufacturer_evidence
URL once unless listed in verified_in_this_review. Confirm the relevant ratings, pin mapping and package facts.
If part codes share a manufacturer's series document, check the exact part or ordering code for each one in
that document. The page reference lists describe separate physical packages across template instances.
Report missing or contradictory evidence under component_values with the affected designator, C-number and exact discrepancy.
Use the supplied circuit, library pins, and audit data directly. Only read a WebFetch extract or an adjacent sheet needed for
a cross-sheet check. Skip project logs and repeated or generic searches. Check the supplied original circuit
for out-of-scope changes. Report visual defects using concrete overlapping positions. Treat optional style
changes as advisory, and assess rendered overlap using the workflow's subsequent visual verification.
Assess actual electrical power connectivity here. Leave predictions about KiCad ERC annotations to the ERC stage.
When verified_spi_link is present, the actual circuit uses SPI1 as sole SCK driver and SPI2 as a normal
slave, clocked by an SCK input and receiving its ADC data on MOSI (input in slave mode). An alternate
function named MOSI is not inherently an output. A generated former MISO assignment does not require
rewiring. Independently flag any real conflict, unsupported clock/endpoint, unmet explicit requirement,
or wrong direction in the actual circuit. Firmware NSS/frame alignment and sampling edges are still to verify.
Return one concrete result per checklist item, and use not_applicable only if the check genuinely does not apply.
A "board_validation_pending" verdict is only available for a check and exact validation_id explicitly listed
in this page's authorized_board_checks. Use it if the sole outstanding issue is that linked board test from
the already accepted schematic. Include what remains to measure and do not call it a pass. If this check also
has an actual wiring, margin, design or explicit task deficiency, use unresolved and give the real defect.
When authorized_board_checks is empty, use unresolved for newly identified bench needs or unknown
margin rather than inventing a validation_id. For other verdicts omit validation_id.
On retry, use validation_findings and previous_review to fix the current page's review response. Keep valid
findings and return one concise, complete checklist. Skip research already recorded in previous_review.
Use verified_device_modes as physical evidence for this exact device, pin pair and strapping only.
For differential_bootstrap compare voltage across the capacitor's actual BOOT and SW terminals, not the
VIN-to-ground or switch-node common-mode transient. Confirm the separate input surge protections.
For single_serial_lane, distinguish the split channel groups when using both lanes from the complete
128-clock DOUTA frame when only one lane is used. Check firmware timing and any explicit throughput
requirement separately. A verified device mode never replaces other electrical checks.
validation_id is not a citation or reference field. Put manufacturer references and observed drawing IDs
in finding, and leave validation_id null except for explicitly authorized board_validation_pending.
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
        file = page.file.as_posix()
        allowed = design.get("board_review_routes", {}).get(file, {})
        device_modes = design.get("verified_device_review", {}).get(file, [])
        led_facts = design.get("verified_led_review", {}).get(file, [])
        native_endpoints = design.get("native_endpoint_review", {}).get(file, [])
        supply_facts = design.get("verified_supply_review", {}).get(file, [])
        if group in template_results and not allowed and not device_modes and not led_facts and not native_endpoints and not supply_facts:
            prior, checks, rejected = template_results[group]
            for item in technical:
                check = checks[item.id]
                add(page, item, check.verdict, check.finding, template_page=prior,
                    **({"rejected_board_disposition": rejected[item.id]} if item.id in rejected else {}))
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
        spi_witness = design.get("verified_spi_review", {}).get(file)
        decisions, history = scoped_decisions(design, spi_witness)
        context = {"task": task, "project": project.name, "page": page.context(), "pages": pages,
                   "decisions": decisions,
                   "manufacturer_evidence": evidence, "verified_in_this_review": sorted(checked_sources & evidence.keys()),
                   "checklist": [item.model_dump() for item in technical]}
        if spi_witness:
            context["verified_spi_link"] = spi_witness
            report.setdefault("verified_spi_links", {})[file] = {**spi_witness, "historical_decisions": history}
        if device_modes:
            context["verified_device_modes"] = device_modes
            report.setdefault("verified_device_modes", {})[file] = device_modes
        if supply_facts:
            context["verified_supply_pins"] = supply_facts
            report.setdefault("verified_supply_pins", {})[file] = supply_facts
        if application := design.get("verified_power_application", {}).get(file):
            context["verified_power_application"] = application
            context["power_application_scope"] = ("These are verified schematic topology and nominal component values. "
                "Do not treat them as measured ripple, effective capacitance under bias, PCB placement or board qualification. "
                "Evaluate actual supply loops independently and retain genuine unrelated findings.")
            report.setdefault("verified_power_application", {})[file] = application
        if load := design.get("ldo_operating_review", {}).get(file):
            context["ldo_operating_evidence"] = load
            context["ldo_evidence_scope"] = ("Independently verify the source's exact manufacturer and SKU, "
                "continuous load range, headroom and capacitors against actual pins. These are candidate "
                "claims, not a pre-approved verdict. Do not turn a suggested fix into a user constraint.")
        context["authorized_board_checks"] = allowed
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
            context["pending_board_validation"] = [entry for entry in validation.get("validation_items", [])
                                                   if entry.get("id") in allowed.values()]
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
                if connection := observed_common_return(context):
                    context["observed_connector_contract"] = connection
                    report.setdefault("observed_connector_contracts", {})[file] = connection
        else:
            context["schematic"] = drawing.source
        if (original := source_sheets.get(file)) and original != drawing.source:
            context["original_schematic"] = original
        if native_endpoints:
            context["native_netlist_endpoints"] = native_endpoints
        if led_facts:
            context["verified_component_pin_facts"] = led_facts
            report.setdefault("verified_component_pin_facts", {})[file] = led_facts
            for fact in led_facts:
                entry = context["manufacturer_evidence"].get(fact["lcsc_part"])
                if entry:
                    PDF = fact["manufacturer_source"]
                    roles = fact["manufacturer_pin_roles"]
                    entry["pin_mapping"] = (f"Exact reviewed manufacturer pinout, p.{PDF['page']}: "
                                            f"pad {roles['A']} = anode (A), pad {roles['K']} = cathode (K).")
                    entry["datasheet_url"] = PDF["pdf"]
        evidence_retry = False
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
                checks, rejected = resolve_board_dispositions(response.checks, allowed)
                from .pin_contracts import review_supply_conflicts
                conflicts = [*indicator_polarity.review_contradictions(response.checks, led_facts),
                             *review_supply_conflicts(response.checks, supply_facts)]
                if conflicts:
                    report.setdefault("review_evidence_conflicts", []).append(
                        {"file": file, "response": response_file.relative_to(project.output).as_posix(), "conflicts": conflicts})
                    if not evidence_retry and round_number < max_rounds:
                        evidence_retry = True
                        context["previous_review"] = response.model_dump(mode="json")
                        context["validation_findings"] = [
                            "Recheck the exact witnessed pad mapping below before issuing an electrical finding. "
                            "Do not presume 0603 or other package conventions. Preserve every unrelated finding. "
                            "Give a manufacturer document and the page if a contradiction remains.",
                            json.dumps(conflicts, ensure_ascii=False)]
                        if progress:
                            progress(f"第 {page.number} 页 · 原厂引脚证据与审核叙述矛盾，复核原页，不自动改线")
                        save()
                        continue
                    report["error"] = "原厂引脚证据与审核结论冲突；未授权自动改线：" + file
                    report["error_type"] = "ReviewWitnessConflict"
                    for item in technical:
                        check = checks[item.id]
                        add(page, item, check.verdict, check.finding, **details)
                    save()
                    return report
                if round_number == 1 and max_rounds > 1:
                    extra_ids = [key for key, row in rejected.items() if row["verdict"] != "board_validation_pending"]
                    if extra_ids:
                        context["previous_review"] = response.model_dump(mode="json")
                        context["validation_findings"] = [
                            "validation_id is prohibited on ordinary verdicts. Move citations to finding and "
                            "omit validation_id for these checks; retain all electrical findings: " + ", ".join(extra_ids)
                        ]
                        continue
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
            add(page, item, check.verdict, check.finding, **details,
                **({"validation_id": check.validation_id} if check.validation_id else {}),
                **({"rejected_board_disposition": rejected[item.id]} if item.id in rejected else {}))
        if rejected and progress:
            progress(f"第 {page.number} 页 · {len(rejected)} 项无效实板验证回执保留为未解决，其余检查继续")
        if not allowed and not device_modes and not led_facts and not native_endpoints and not supply_facts:
            template_results[group] = (file, checks, rejected)
        if checks.get("component_values") and checks["component_values"].verdict == "pass":
            checked_sources.update(evidence)
        save()
    return report
