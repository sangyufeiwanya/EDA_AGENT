"""Save the inputs of a workflow stage without serializing live tools or callbacks."""

from pathlib import Path

from . import sexp
from .board import read_netlist
from .design_document_sections import ProposalDraft
from .document_review import RequirementsDraft
from .kicad import KiCad, find_tools
from .layout import place
from .library import Library, library_parts
from .materials import ImportedPart, LCSC_FIELD, MaterialLibrary, footprint_signature, properties
from .schematic import parse_schematic
from .schematic_analysis import CircuitAnalysis, FunctionalPartition
from .schematic_project import SchematicProject, TopSheet
from .spec import DesignError
from .workflow import RunInputs, State, configured_agents

_MODELS = {
    "requirements": RequirementsDraft,
    "design_plan": ProposalDraft,
    "circuit_analysis": CircuitAnalysis,
    "functional_partition": FunctionalPartition,
}
_LIVE_KEYS = {"inputs", "agent_backends", "kicad", "library", "materials", "spec", "netlist", "placements",
              "schematic_project", "snapshot", "source_snapshot"}


def capture_state(state: State) -> dict:
    saved = {key: value for key, value in state.items() if key not in _LIVE_KEYS}
    for key in _MODELS.keys() & saved.keys():
        saved[key] = saved[key].model_dump(mode="json")

    saved["_version"] = 1
    saved["_output"] = str(state["inputs"].output)
    if project := state.get("schematic_project"):
        saved["schematic_project"] = {"primary": str(project.primary),
                                      "roots": [[str(root.file), root.name, root.uuid] for root in project.roots]}
        for key in ("snapshot", "source_snapshot"):
            if key in state:
                saved[key] = {str(path): page.source for path, page in state[key].files.items()}
    if library := state.get("library"):
        saved["library"] = {
            "symbols": {key: str(path) for key, path in library.symbol_paths.items()},
            "footprints": {key: str(path) for key, path in library.footprint_paths.items()},
        }
    if materials := state.get("materials"):
        saved["materials"] = [
            [part.code, part.mpn, part.symbol_id, part.footprint_id, str(part.symbol_path),
             str(part.footprint_path), part.revision_report] for part in materials.parts.values()
        ]
    saved["_has_placement"] = "placements" in state
    return saved


def restore_state(saved: dict, inputs: RunInputs) -> State:
    if saved["_version"] != 1:
        raise DesignError("此版本无法读取该阶段检查点")
    if not saved.get("project_initialized"):
        return {"inputs": inputs}

    output, previous = inputs.output, Path(saved["_output"])
    state = {key: value for key, value in saved.items() if key not in _LIVE_KEYS and not key.startswith("_")}
    state.update(configured_agents(inputs))
    executable, library_root = find_tools(inputs.executable, inputs.library_root)
    kicad = KiCad(executable, output, library_root)
    state.update(inputs=inputs, kicad=kicad)
    for key, model in _MODELS.items():
        if key in state:
            state[key] = model.model_validate(state[key])
    if "schematic_project" not in saved:
        return state

    project_data = saved["schematic_project"]
    project = SchematicProject(inputs.project, output, Path(project_data["primary"]),
                               tuple(TopSheet(Path(path), name, uuid) for path, name, uuid in project_data["roots"]))
    state["schematic_project"] = project
    for key in ("snapshot", "source_snapshot"):
        if key in saved:
            state[key] = project.snapshot({Path(path): parse_schematic(source) for path, source in saved[key].items()})

    def rebase(path_text: str) -> Path:
        path = Path(path_text)
        return output / path.relative_to(previous) if path.is_relative_to(previous) else path

    library = Library(library_root, None, kicad)
    library.symbol_paths = {key: rebase(path) for key, path in saved["library"]["symbols"].items()}
    library.footprint_paths = {key: rebase(path) for key, path in saved["library"]["footprints"].items()}
    materials = MaterialLibrary(output, library, include_3d=not inputs.schematic_only)
    for code, mpn, symbol_id, footprint_id, symbol_file, footprint_file, report in saved["materials"]:
        symbol_path, footprint_path = rebase(symbol_file), rebase(footprint_file)
        _, symbol_name = library_parts(symbol_id)
        symbols = [item for item in sexp.children(sexp.read(symbol_path), "symbol")
                   if item[1] == symbol_name and properties(item).get(LCSC_FIELD) == code]
        if len(symbols) != 1 or properties(sexp.read(footprint_path)).get(LCSC_FIELD) != code:
            raise DesignError(f"检查点中的 {code} 与已核对的工程库不一致")
        footprint = library.read_footprint(footprint_path)
        materials.parts[code] = ImportedPart(code, mpn, symbol_id, footprint_id, symbols[0], symbol_path,
                                            footprint_path, footprint_signature(footprint), report)
    state.update(library=library, materials=materials)

    if saved["_has_placement"]:
        sheets = project.board_sheet_paths(state["snapshot"])
        spec, netlist = read_netlist(output / state["artifacts"]["netlist"], inputs.project, inputs.rules, library,
                                    inputs.placement_overrides, sheets)
        state.update(spec=spec, netlist=netlist, placements=place(spec, library))
    return state
