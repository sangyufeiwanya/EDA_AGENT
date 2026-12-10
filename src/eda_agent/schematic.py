from dataclasses import dataclass
from uuid import UUID

from sexpdata import ExpectClosingBracket, ExpectNothing

from . import sexp
from .sexp import Symbol, child, children
from .spec import DesignError


@dataclass(frozen=True)
class SheetReference:
    uuid: str
    filename: str
    name: str
    pins: tuple[str, ...]
    instances: tuple[tuple[str, str, str], ...]

    def page_number(self, project: str, parent_path: str) -> str:
        return next((page for name, path, page in self.instances if name == project and path == parent_path), "")


@dataclass(frozen=True)
class Schematic:
    source: str
    root_id: str
    library_ids: tuple[str, ...]
    footprint_ids: tuple[str, ...]
    sheet_refs: tuple[SheetReference, ...]
    page_number: str
    hierarchical_labels: tuple[str, ...]
    global_labels: tuple[str, ...] = ()
    has_content: bool = False


def sheet_properties(sheet: list) -> dict[str, list]:
    return {item[1].casefold(): item for item in children(sheet, "property")}


def parse_schematic(source: str) -> Schematic:
    try:
        tree = sexp.parse(source)
        if not isinstance(tree, list) or not tree or tree[0] != Symbol("kicad_sch"):
            raise ValueError("expected a kicad_sch root")
        root_id = str(UUID(child(tree, "uuid")[1]))
        if child(tree, "version") is None or child(tree, "lib_symbols") is None:
            raise ValueError("missing KiCad version or embedded symbol library")
        symbols = children(tree, "symbol")
        library_ids = tuple(dict.fromkeys(child(item, "lib_id")[1] for item in symbols))
        footprint_ids = tuple(dict.fromkeys(field[2] for item in symbols for field in children(item, "property")
                                           if field[1] == "Footprint" and field[2]))
        if any(not isinstance(item, str) for item in (*library_ids, *footprint_ids)):
            raise ValueError("symbol and footprint identifiers must be strings")
        sheet_refs = []
        for sheet in children(tree, "sheet"):
            properties = sheet_properties(sheet)
            filename = properties["sheetfile"][2]
            if not isinstance(filename, str) or not filename.strip():
                raise ValueError("invalid hierarchical sheet filename")
            name = properties.get("sheetname", [None, None, filename])[2]
            instances = tuple((project[1], path[1], child(path, "page")[1])
                              for project in children(child(sheet, "instances") or [], "project")
                              for path in children(project, "path") if child(path, "page") is not None)
            sheet_refs.append(SheetReference(str(UUID(child(sheet, "uuid")[1])), filename, name,
                                             tuple(pin[1] for pin in children(sheet, "pin")), instances))
        page_number = next((child(item, "page")[1] for item in children(child(tree, "sheet_instances") or [], "path")
                            if item[1] == "/" and child(item, "page") is not None), "")
        labels = tuple(item[1] for item in children(tree, "hierarchical_label"))
        global_labels = tuple(dict.fromkeys(
            item[1] for item in children(tree, "global_label") if len(item) >= 2 and isinstance(item[1], str)
        ))
        drawing_items = {"symbol", "wire", "bus", "bus_entry", "junction", "no_connect", "label", "global_label",
                         "hierarchical_label", "text", "text_box", "polyline", "rectangle", "circle", "arc", "image"}
        has_content = any(isinstance(item, list) and item and str(item[0]) in drawing_items for item in tree[1:])
    except (ValueError, TypeError, IndexError, AttributeError, AssertionError, RecursionError,
            ExpectClosingBracket, ExpectNothing, KeyError) as error:
        raise DesignError(f"invalid .kicad_sch: {error}") from error
    return Schematic(source, root_id, library_ids, footprint_ids, tuple(sheet_refs), page_number, labels,
                     global_labels, has_content)


def symbol_to_sheet(x: float, y: float, rotation: int, mirror: str = "") -> tuple[float, float]:
    # Library coordinates are y-up. Schematic coordinates are y-down.
    dx, dy = {0: (x, -y), 90: (-y, -x), 180: (-x, y), 270: (y, x)}[rotation]
    if mirror == "x":
        return dx, -dy
    if mirror == "y":
        return -dx, dy
    return dx, dy


def blank_schematic(project: str) -> Schematic:
    return parse_schematic(f'''(kicad_sch
  (version 20260306)
  (generator "eda_agent")
  (uuid "{sexp.uid(project, 'sheet')}")
  (paper "A4")
  (lib_symbols)
  (sheet_instances (path "/" (page "1")))
)
''')
