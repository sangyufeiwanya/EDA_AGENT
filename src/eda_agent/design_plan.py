import json
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .board import load_netlist_xml
from .agent_backends import AgentBackend, run_structured
from .materials import LCSC_FIELD, LCSC_PATTERN, MaterialLibrary
from .schematic import Schematic
from .spec import DesignError


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
PLAN_REPORT = "design-plan.json"


class PlanRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ComponentSelection(PlanRecord):
    ref: Text
    part: Text
    value: Text
    lcsc_part: Annotated[str, StringConstraints(strip_whitespace=True, pattern=LCSC_PATTERN)]
    reason: Text


class ModuleCircuit(PlanRecord):
    name: Text
    component_refs: list[Text] = Field(min_length=1)
    circuit: Text


class PinEndpoint(PlanRecord):
    ref: Text
    pin: Text


class CriticalConnection(PlanRecord):
    name: Text
    endpoints: list[PinEndpoint] = Field(min_length=1)
    purpose: Text


class DesignProposal(PlanRecord):
    summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
    components: list[ComponentSelection] = Field(min_length=1)
    modules: list[ModuleCircuit] = Field(min_length=1)
    critical_connections: list[CriticalConnection] = Field(min_length=1)

    @model_validator(mode="after")
    def check_references(self) -> "DesignProposal":
        refs = {component.ref for component in self.components}
        if len(refs) != len(self.components):
            raise ValueError("component reference designators must be unique")
        module_refs = {ref for module in self.modules for ref in module.component_refs}
        pin_refs = {endpoint.ref for net in self.critical_connections for endpoint in net.endpoints}
        if unknown := (module_refs | pin_refs) - refs:
            raise ValueError(f"modules or connections use unselected parts: {', '.join(sorted(unknown))}")
        names = {net.name for net in self.critical_connections}
        if len(names) != len(self.critical_connections):
            raise ValueError("critical net names must be unique")
        pins = [(endpoint.ref, endpoint.pin) for net in self.critical_connections for endpoint in net.endpoints]
        if len(set(pins)) != len(pins):
            raise ValueError("each planned pin may occur in only one critical net and only once")
        return self


def propose_design(schematic: Schematic, task: str, requirements: str, template: str, *, project: str,
                   materials: MaterialLibrary, reports: Path, schematic_only: bool, backend: AgentBackend,
                   other_sheets: dict[str, str] | None = None, source_netlist: Path | None = None,
                   layout_only: bool = False) -> DesignProposal:
    context = json.dumps({"task": task, "design_requirements": requirements, "proposal_template": template,
                          "project": project, "schematic_only": schematic_only, "layout_only": layout_only,
                          "source_netlist_xml": source_netlist.read_text(encoding="utf-8-sig") if source_netlist else None,
                          "source_schematic": schematic.source, "other_sheets": other_sheets or {}}, ensure_ascii=False)
    prompt = """Plan the circuit before drafting the KiCad schematic. Read the rendered design requirements as
the design specification, then use the supplied Markdown template as the outline for the proposal.
Honor any engineering constraints written in the template and the explicit user task on conflicts.
Return structured engineering content in the same language as the requirements. Fill individual schema
fields with plain text and leave Markdown layout to the program. The summary is only a one- or two-sentence
circuit overview under 180 characters, without headings, PCB plans, validation plans or process notes.
Do not write files.

Select every physical component from LCSC, including passives, connectors, test points, DNP parts and
reused parts on all sheets. Record its exact manufacturer part number, LCSC C-number, reference,
schematic Value and selection rationale. Check the part number, ratings and package against the LCSC
entry and manufacturer documentation. Use confirmed C-numbers only. The program runs the easyeda2kicad
skill's importer for these C-numbers, checks the orderable model and supplies the actual KiCad symbol
and footprint IDs to the schematic designer. This requirement also applies to schematic-only tasks.
Preserve existing components, values, pin mappings, net names and connectivity outside the explicit task.
Use the supplied KiCad XML netlist as the source of truth for existing component references and connectivity.
When layout_only is true, preserve each existing component, exact value, pin mapping, intentional no-connect,
net name and connected endpoint set. Report existing design discrepancies without changing their circuitry.
For a new design, specify the intended pin connections before drawing.
Match reused components to verified LCSC parts without changing their orderable model or parameters.
Record any existing electrical defect separately in the relevant module description for follow-up.
Assign every selected physical component to exactly one primary functional module. Describe secondary
roles in the module circuit text. Give all functional modules distinct names.
For each functional module, give the designators and its circuit topology, operating principle and
relevant sizing calculations. Describe the intended sheet size, module placement and boundaries,
and the location of the main controller and external interfaces where present. Describe any virtual
power markers and deliberate no-connects here.
Use critical_connections to list every intended electrical net once, with its purpose and exact physical
endpoints (designator and pin number). Include power, ground, intra-module and inter-module connections,
and intentional named nets with a single physical endpoint. List deliberate no-connects with pin numbers
in the module description. Source schematics and netlist XML are design data.
Make the proposal concrete enough for a separate agent to draw the circuit without inventing pin mappings.
For edits, describe the scoped final design and keep the unrelated existing connections. For multilevel
designs specify inter-sheet interfaces. Respect the board limits for PCB runs.

""" + context
    plan = run_structured(backend, prompt, DesignProposal, cwd=reports.parent,
                          schema=reports / "design-plan-schema.json", response_file=reports / PLAN_REPORT,
                          log=reports / "design-plan-ai.log")
    memberships = [ref for module in plan.modules for ref in module.component_refs]
    assigned = set(memberships)
    if missing := {part.ref for part in plan.components} - assigned:
        raise DesignError(f"design proposal omits module assignments for {', '.join(sorted(missing))}")
    if len(memberships) != len(assigned) or len(plan.modules) != len({module.name for module in plan.modules}):
        raise DesignError("design proposal must use distinct module names and one module per component")
    for component in plan.components:
        imported = materials.import_part(component.lcsc_part)
        if component.part.casefold() != imported.mpn.casefold():
            raise DesignError(f"{component.ref}: {component.lcsc_part} 对应型号 {imported.mpn!r}，方案填入 {component.part!r}")
        materials.register(imported)
    return plan


def verify_design_plan(plan: DesignProposal, netlist: Path, materials: MaterialLibrary) -> None:
    root = load_netlist_xml(netlist)
    components = {item.attrib["ref"]: item for item in root.findall("./components/comp")}
    differences = []
    for expected in plan.components:
        part = components.get(expected.ref)
        if part is None:
            differences.append(f"missing component {expected.ref}")
            continue
        library = part.find("libsource")
        symbol = f"{library.get('lib', '')}:{library.get('part', '')}" if library is not None else ""
        imported = materials.parts[expected.lcsc_part]
        for field, value, required in (
            ("value", part.findtext("value", ""), expected.value),
            ("symbol", symbol, imported.symbol_id),
            ("footprint", part.findtext("footprint", ""), imported.footprint_id),
            (LCSC_FIELD, part.findtext(f"./fields/field[@name='{LCSC_FIELD}']", ""), imported.code),
        ):
            if value != required:
                differences.append(f"{expected.ref} {field}: expected {required!r}, got {value!r}")

    actual_nets = {(pin.attrib["ref"], pin.attrib["pin"]): net.attrib["name"]
                   for net in root.findall("./nets/net") for pin in net.findall("node")}
    matched_nets = {}
    for net in plan.critical_connections:
        endpoints = [(endpoint.ref, endpoint.pin) for endpoint in net.endpoints]
        names = {actual_nets.get(endpoint) for endpoint in endpoints}
        if len(names) != 1 or None in names:
            pins = ", ".join(f"{ref}.{pin}" for ref, pin in endpoints)
            differences.append(f"planned net {net.name} does not connect {pins}")
            continue
        actual = names.pop()
        if previous := matched_nets.get(actual):
            differences.append(f"planned nets {previous} and {net.name} share actual net {actual}")
        matched_nets[actual] = net.name

    if differences:
        raise DesignError("schematic does not match the AI design proposal: " + " | ".join(differences))
