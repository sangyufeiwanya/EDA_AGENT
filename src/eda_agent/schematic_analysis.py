from collections import defaultdict
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from . import sexp
from .board import load_netlist_xml
from .design_plan import DesignProposal, PinEndpoint
from .materials import LCSC_FIELD, MaterialLibrary, instance_reference, properties
from .schematic_project import SchematicProject, SchematicSnapshot
from .spec import DesignError


CIRCUIT_ANALYSIS_REPORT = "reports/circuit-analysis.json"
FUNCTIONAL_PARTITION_REPORT = "reports/functional-partition.json"


class AnalysisRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CircuitPin(AnalysisRecord):
    number: str
    name: str
    pin_type: str
    x: float
    y: float
    angle: int
    existing_net: str | None
    planned_net: str | None
    no_connect: bool


class CircuitComponent(AnalysisRecord):
    ref: str
    unit: int
    symbol_id: str
    footprint_id: str
    value: str
    lcsc_part: str
    pins: tuple[CircuitPin, ...]
    source_file: str | None = None
    source_uuid: str | None = None
    source_at: tuple[float, float] | None = None
    source_rotation: int = 0
    source_mirror: str | None = None
    convert: int = 1


class CircuitNet(AnalysisRecord):
    name: str
    endpoints: tuple[PinEndpoint, ...]
    purpose: str = ""
    named: bool = True


class SourceComponent(AnalysisRecord):
    ref: str
    value: str
    lcsc_part: str
    pins: tuple[str, ...]
    mpn: str = ""


class CircuitAnalysis(AnalysisRecord):
    sheets: tuple[dict, ...]
    components: tuple[CircuitComponent, ...]
    source_components: tuple[SourceComponent, ...]
    existing_nets: tuple[CircuitNet, ...]
    planned_nets: tuple[CircuitNet, ...]
    source_no_connects: tuple[PinEndpoint, ...]
    planned_no_connects: tuple[PinEndpoint, ...] = ()


class FunctionalBlock(AnalysisRecord):
    name: str
    component_refs: tuple[str, ...]
    circuit: str


class BlockConnection(AnalysisRecord):
    name: str
    blocks: tuple[str, ...]
    endpoints: tuple[PinEndpoint, ...]
    source: str


class FunctionalPartition(AnalysisRecord):
    blocks: tuple[FunctionalBlock, ...]
    connections: tuple[BlockConnection, ...]
    shared_memberships: dict[str, tuple[str, ...]]


def _source_inventory(path: Path, assigned_names: set[str]) -> tuple[
    tuple[SourceComponent, ...], tuple[CircuitNet, ...], tuple[PinEndpoint, ...]
]:
    root = load_netlist_xml(path)
    components = {}
    for item in root.findall("./components/comp"):
        ref = item.attrib["ref"]
        if ref.startswith("#"):
            continue
        if ref in components:
            raise DesignError(f"duplicate physical reference in KiCad source netlist: {ref}")
        components[ref] = SourceComponent(
            ref=ref, value=item.findtext("value", ""),
            lcsc_part=item.findtext(f"./fields/field[@name='{LCSC_FIELD}']", ""),
            pins=tuple(sorted({pin.attrib['num'] for pin in item.findall('./units/unit/pins/pin')})),
            mpn=item.findtext("./fields/field[@name='MPN']", ""),
        )
    nets = []
    explicit_nc = []
    seen = set()
    for item in root.findall("./nets/net"):
        name = item.attrib["name"]
        endpoints = []
        for node in item.findall("node"):
            ref, pin = node.attrib["ref"], node.attrib["pin"]
            if ref not in components:
                continue
            if (ref, pin) in seen:
                raise DesignError(f"{ref}.{pin} occurs more than once in KiCad source nets")
            seen.add((ref, pin))
            endpoint = PinEndpoint(ref=ref, pin=pin)
            endpoints.append(endpoint)
            if "+no_connect" in node.get("pintype", ""):
                explicit_nc.append(endpoint)
        if endpoints:
            last = name.rsplit("/", 1)[-1]
            generated = last.startswith(("Net-(", "unconnected-(")) and last.endswith(")")
            named = not generated or name in assigned_names or last in assigned_names
            nets.append(CircuitNet(name=name, endpoints=tuple(endpoints), named=named))
    return tuple(components.values()), tuple(nets), tuple(explicit_nc)


def _symbol_sections(symbol: list) -> list[tuple[int, int, list]]:
    sections = []
    for child in sexp.children(symbol, "symbol"):
        suffix = str(child[1]).rsplit("_", 2)[-2:]
        if len(suffix) == 2 and all(value.isdecimal() for value in suffix):
            sections.append((int(suffix[0]), int(suffix[1]), child))
    return sections


def _component_pins(symbol: list, unit: int, convert: int, ref: str,
                    existing: dict, planned: dict, confirmed_nc: set) -> tuple[CircuitPin, ...]:
    pins = {}
    # Unit zero and body style zero apply to every unit or body style, respectively.
    sections = [symbol, *(section for u, c, section in _symbol_sections(symbol)
                          if u in (0, unit) and c in (0, convert))]
    for section in sections:
        for item in sexp.children(section, "pin"):
            number = sexp.child(item, "number")[1]
            name = sexp.child(item, "name")[1]
            x, y, angle = sexp.child(item, "at")[1:4]
            key = ref, number
            pins[number, x, y, angle] = CircuitPin(
                number=number, name=name, pin_type=str(item[1]), x=x, y=y, angle=angle,
                existing_net=existing.get(key), planned_net=planned.get(key), no_connect=key in confirmed_nc,
            )
    return tuple(pins.values())


def _symbol_units(symbol: list) -> list[int]:
    return sorted({unit for unit, _, _ in _symbol_sections(symbol) if unit}) or [1]


def imported_symbol_pins(symbol: list) -> list[dict]:
    """Expose the same default body-style pins used by the new schematic analysis."""
    return [{"unit": unit, "number": pin.number, "name": pin.name, "type": pin.pin_type}
            for unit in _symbol_units(symbol) for pin in _component_pins(symbol, unit, 1, "", {}, {}, set())]


def analyze_circuit(project: SchematicProject, snapshot: SchematicSnapshot, proposal: DesignProposal,
                    materials: MaterialLibrary, *, source_netlist: Path | None = None) -> CircuitAnalysis:
    trees = {file: sexp.parse(page.source) for file, page in snapshot.files.items()}
    labels = {label[1] for tree in trees.values() for kind in ("label", "global_label", "hierarchical_label")
              for label in sexp.children(tree, kind)}
    if source_netlist is None:
        source_components, existing_nets, confirmed_nc = (), (), ()
    else:
        source_components, existing_nets, confirmed_nc = _source_inventory(source_netlist, labels)
    planned_nets = tuple(CircuitNet(name=net.name, endpoints=tuple(net.endpoints), purpose=net.purpose)
                         for net in proposal.critical_connections)
    planned_no_connects = tuple(PinEndpoint(ref=pin.ref, pin=pin.pin) for pin in proposal.intentional_no_connects)
    source_nc = {(pin.ref, pin.pin) for pin in confirmed_nc}
    planned_nc = {(pin.ref, pin.pin) for pin in planned_no_connects}
    existing = {(pin.ref, pin.pin): net.name for net in existing_nets if net.named or len(net.endpoints) > 1
                for pin in net.endpoints
                if (pin.ref, pin.pin) not in source_nc | planned_nc}
    planned = {(pin.ref, pin.pin): net.name for net in planned_nets for pin in net.endpoints}
    nc = (source_nc - planned.keys()) | planned_nc

    components = {}
    selections = {part.ref: part for part in proposal.components}
    for page in snapshot.pages:
        tree = trees[page.file]
        embedded = {item[1]: item for item in sexp.children(sexp.child(tree, "lib_symbols"), "symbol")}
        for item in sexp.children(tree, "symbol"):
            fields = properties(item)
            ref = instance_reference(item, page, project.name) or fields.get("Reference", "")
            if not ref:
                raise DesignError(f"missing component reference in {page.file}")
            symbol_id = sexp.child(item, "lib_id")[1]
            footprint_id = fields.get("Footprint", "")
            definition = embedded.get(symbol_id, [])
            if (not footprint_id and ref.startswith(("#PWR", "#FLG")) and symbol_id.startswith("power:")
                    and sexp.child(definition, "power") is not None):
                continue
            selection = selections.get(ref)
            value = fields.get("Value", "")
            lcsc = fields.get(LCSC_FIELD, "")
            if selection is not None:
                part = materials.parts[selection.lcsc_part]
                value, lcsc = selection.value, part.code
                definition = part.symbol
                symbol_id, footprint_id = part.symbol_id, part.footprint_id
            unit = (sexp.child(item, "unit") or [None, 1])[1] or 1
            convert = (sexp.child(item, "body_style") or sexp.child(item, "convert") or [None, 1])[1]
            x, y, rotation = sexp.child(item, "at")[1:4]
            if (ref, unit) in components:
                raise DesignError(f"duplicate physical symbol {ref} unit {unit} in {page.file}")
            components[ref, unit] = CircuitComponent(
                ref=ref, unit=unit, symbol_id=symbol_id, footprint_id=footprint_id, value=value, lcsc_part=lcsc,
                pins=_component_pins(definition, unit, convert, ref, existing, planned, nc),
                source_file=page.file.as_posix(), source_uuid=sexp.child(item, "uuid")[1],
                source_at=(x, y), source_rotation=rotation, convert=convert,
                source_mirror=str(mirror[1]) if (mirror := sexp.child(item, "mirror")) else None,
            )

    placed_refs = {ref for ref, _ in components}
    for selection in proposal.components:
        if selection.ref in placed_refs:
            continue
        part = materials.parts[selection.lcsc_part]
        for unit in _symbol_units(part.symbol):
            components[selection.ref, unit] = CircuitComponent(
                ref=selection.ref, unit=unit, symbol_id=part.symbol_id, footprint_id=part.footprint_id,
                value=selection.value, lcsc_part=part.code,
                pins=_component_pins(part.symbol, unit, 1, selection.ref, existing, planned, nc),
            )

    actual_pins = {(component.ref, pin.number) for component in components.values() for pin in component.pins}
    if unknown := (planned.keys() | planned_nc) - actual_pins:
        pins = ", ".join(f"{ref}.{pin}" for ref, pin in sorted(unknown))
        raise DesignError(f"design proposal references pins absent from the imported symbols: {pins}")
    return CircuitAnalysis(sheets=tuple(page.context() for page in snapshot.pages), components=tuple(components.values()),
                           source_components=source_components, existing_nets=existing_nets, planned_nets=planned_nets,
                           source_no_connects=confirmed_nc, planned_no_connects=planned_no_connects)


def partition_circuit(analysis: CircuitAnalysis, proposal: DesignProposal) -> FunctionalPartition:
    memberships = defaultdict(list)
    blocks = []
    for module in proposal.modules:
        owned = []
        for ref in dict.fromkeys(module.component_refs):
            if not memberships[ref]:
                owned.append(ref)
            memberships[ref].append(module.name)
        if owned:
            blocks.append(FunctionalBlock(name=module.name, component_refs=tuple(owned), circuit=module.circuit))

    if unassigned := sorted({component.ref for component in analysis.components} - memberships.keys()):
        name = "未分配"
        while any(block.name == name for block in blocks):
            name += "（原图）"
        blocks.append(FunctionalBlock(name=name, component_refs=tuple(unassigned), circuit="源原理图中仍需保留的器件。"))
        for ref in unassigned:
            memberships[ref].append(name)

    connections = []
    for source, nets in (("existing", analysis.existing_nets), ("planned", analysis.planned_nets)):
        for net in nets:
            involved = tuple(dict.fromkeys(memberships[pin.ref][0] for pin in net.endpoints if memberships.get(pin.ref)))
            if len(involved) > 1:
                connections.append(BlockConnection(name=net.name, blocks=involved, endpoints=net.endpoints, source=source))
    return FunctionalPartition(blocks=tuple(blocks), connections=tuple(connections),
                               shared_memberships={ref: tuple(names) for ref, names in memberships.items()
                                                   if len(names) > 1})


def _endpoint_set(net: CircuitNet) -> frozenset[tuple[str, str]]:
    return frozenset((pin.ref, pin.pin) for pin in net.endpoints)


def verify_planned_connectivity(analysis: CircuitAnalysis, final_netlist: Path) -> None:
    source_names = {net.name for net in analysis.existing_nets if net.named}
    _, nets, final_nc = _source_inventory(final_netlist, source_names)
    actual = {_endpoint_set(net): net for net in nets if net.named or len(net.endpoints) > 1}
    planned = {_endpoint_set(net): net for net in analysis.planned_nets}
    reassigned = {pin for endpoints in planned for pin in endpoints}
    expected_nc = {(pin.ref, pin.pin) for pin in analysis.source_no_connects} - reassigned
    planned_nc = {(pin.ref, pin.pin) for pin in analysis.planned_no_connects}
    expected_nc |= planned_nc
    reassigned |= planned_nc
    preserved = {}
    optional = set()
    for net in analysis.existing_nets:
        endpoints = _endpoint_set(net)
        remaining = endpoints - reassigned
        if len(remaining) > 1 or (remaining == endpoints and net.named):
            preserved[remaining] = net
        elif remaining and len(endpoints) > 1 and net.named:
            # A partially redrawn named net can legitimately retain its label on its last pin.
            optional.add(remaining)

    expected = preserved | planned
    by_pin = {pin: net for endpoints, net in actual.items() for pin in endpoints}
    differences = []
    for endpoints, net in expected.items():
        if endpoints not in actual:
            pins = ", ".join(f"{ref}.{pin}" for ref, pin in sorted(endpoints))
            observed = sorted({by_pin[pin].name for pin in endpoints if pin in by_pin})
            actual_description = ", ".join(observed) if observed else "no named or multi-pin net"
            differences.append(f"{net.name}: expected exactly {pins}; found {actual_description}")
    for endpoints in sorted(actual.keys() - expected.keys() - optional, key=lambda group: sorted(group)):
        pins = ", ".join(f"{ref}.{pin}" for ref, pin in sorted(endpoints))
        differences.append(f"unexpected net {actual[endpoints].name}: {pins}")
    actual_nc = {(pin.ref, pin.pin) for pin in final_nc}
    for ref, pin in sorted(expected_nc - actual_nc):
        differences.append(f"missing no-connect marker for {ref}.{pin}")
    for ref, pin in sorted(actual_nc - expected_nc):
        differences.append(f"unplanned no-connect marker for {ref}.{pin}")
    if differences:
        raise DesignError("schematic connectivity differs from the design and retained source nets: " + " | ".join(differences))


def verify_source_connectivity(analysis: CircuitAnalysis, final_netlist: Path) -> None:
    explicit_names = {net.name for net in analysis.existing_nets if net.named}
    components, nets, nc = _source_inventory(final_netlist, explicit_names)
    expected_parts = {part.ref: part for part in analysis.source_components}
    actual_parts = {part.ref: part for part in components}
    differences = []
    for ref in sorted(expected_parts.keys() | actual_parts.keys()):
        before, after = expected_parts.get(ref), actual_parts.get(ref)
        if before is None or after is None:
            differences.append(f"{ref} {'added' if before is None else 'removed'}")
        elif before.value != after.value or (before.lcsc_part and before.lcsc_part != after.lcsc_part) or (
                before.pins and before.pins != after.pins):
            differences.append(f"{ref} value, LCSC part or physical pins changed")

    def connected_by_pin(entries):
        result = {}
        for net in entries:
            pins = _endpoint_set(net)
            if len(pins) > 1 or net.named:
                for pin in pins:
                    result[pin] = (pins, net.name)
        return result

    before, after = connected_by_pin(analysis.existing_nets), connected_by_pin(nets)
    must_keep_name = {(pin.ref, pin.pin) for net in analysis.existing_nets if net.named for pin in net.endpoints}
    for pin in sorted(before.keys() | after.keys()):
        old_pins, old_name = before.get(pin, (None, None))
        new_pins, new_name = after.get(pin, (None, None))
        if old_pins != new_pins or (pin in must_keep_name and old_name != new_name):
            differences.append(f"{pin[0]}.{pin[1]} changed net or endpoints ({old_name!r} → {new_name!r})")
    before_nc = {(pin.ref, pin.pin) for pin in analysis.source_no_connects}
    after_nc = {(pin.ref, pin.pin) for pin in nc}
    differences.extend(f"{ref}.{pin} explicit no-connect removed" for ref, pin in sorted(before_nc - after_nc))
    differences.extend(f"{ref}.{pin} explicit no-connect added" for ref, pin in sorted(after_nc - before_nc))
    if differences:
        raise DesignError("layout changed source schematic electrical design: " + " | ".join(differences))
