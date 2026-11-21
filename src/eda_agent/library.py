from dataclasses import dataclass
from pathlib import Path
from shutil import copyfile
from uuid import uuid4

from . import sexp
from .kicad import KiCad
from .sexp import child, children, node
from .spec import DesignError, Point


@dataclass(frozen=True)
class FootprintPad:
    number: str
    kind: str
    shape: str
    at: Point
    angle: float
    size: Point


@dataclass(frozen=True)
class FootprintDefinition:
    tree: list
    path: Path
    pads: list[FootprintPad]


def library_parts(library_id: str) -> tuple[str, str]:
    nickname, _, name = library_id.partition(":")
    if any(not value or value.endswith((".", " ")) or any(ch in '/\\:*?"<>|' or ord(ch) < 32 for ch in value)
           for value in (nickname, name)):
        raise DesignError(f"invalid KiCad library identifier: {library_id}")
    return nickname, name


class Library:
    def __init__(self, root: Path, project_dir: Path | None, kicad: KiCad | None = None):
        self.root = root
        self.kicad = kicad
        self.footprints: dict[str, FootprintDefinition] = {}
        self.upgraded_footprints: dict[Path, tuple[str, list]] = {}
        self.symbol_paths = self.read_project_table(project_dir, "sym-lib-table")
        self.footprint_paths = self.read_project_table(project_dir, "fp-lib-table")

    def read_project_table(self, project_dir: Path | None, filename: str) -> dict[str, Path]:
        if project_dir is None or not (project_dir / filename).is_file():
            return {}
        paths = {}
        try:
            table = sexp.read(project_dir / filename)
            for entry in children(table, "lib"):
                if child(entry, "type")[1] != "KiCad" or child(entry, "disabled") is not None:
                    continue
                nickname = child(entry, "name")[1]
                uri = child(entry, "uri")[1].replace("${KIPRJMOD}", project_dir.as_posix())
                uri = uri.replace("${KICAD10_SYMBOL_DIR}", (self.root / "symbols").as_posix())
                uri = uri.replace("${KICAD10_FOOTPRINT_DIR}", (self.root / "footprints").as_posix())
                paths[nickname] = (project_dir / uri).resolve()
        except (ValueError, TypeError, IndexError, AttributeError, AssertionError) as error:
            raise DesignError(f"invalid project library table {filename}: {error}") from error
        return paths

    def write_symbol_table(self, output: Path, library_ids: tuple[str, ...]) -> None:
        table = node("sym_lib_table", node("version", 7))
        nicknames = dict.fromkeys(library_parts(item)[0] for item in library_ids)
        for nickname in nicknames:
            path = self.symbol_paths.get(nickname)
            if path is not None:
                uri = project_library_uri(output, path)
            else:
                folder = self.root / "symbols"
                candidates = (f"{nickname}.kicad_sym", f"{nickname}.kicad_symdir")
                filename = next((name for name in candidates if (folder / name).exists()), candidates[0])
                uri = f"${{KICAD10_SYMBOL_DIR}}/{filename}"
            table.append(table_entry(nickname, uri))
        sexp.write(output / "sym-lib-table", table)

    def write_footprint_references(self, output: Path, footprint_ids: tuple[str, ...]) -> None:
        table = node("fp_lib_table", node("version", 7))
        for nickname in dict.fromkeys(library_parts(item)[0] for item in footprint_ids):
            path = self.footprint_paths.get(nickname)
            uri = (project_library_uri(output, path) if path is not None
                   else f"${{KICAD10_FOOTPRINT_DIR}}/{nickname}.pretty")
            table.append(table_entry(nickname, uri))
        sexp.write(output / "fp-lib-table", table)

    def read_footprint(self, path: Path) -> list:
        source = path.read_text(encoding="utf-8-sig")
        tree = sexp.parse(source)
        if tree[0] != sexp.Symbol("module"):
            return tree
        if (cached := self.upgraded_footprints.get(path)) and cached[0] == source:
            return cached[1]
        if self.kicad is None:
            raise DesignError(f"KiCad is required to read the legacy footprint at {path}")
        # EasyEDA exports the legacy (module ...) format. Let KiCad convert a copy for PCB use.
        folder = self.kicad.output / ".kicad-footprints" / f"{uuid4().hex}.pretty"
        folder.mkdir(parents=True)
        staged = folder / path.name
        staged.write_text(source, encoding="utf-8")
        self.kicad.run(f"footprint-upgrade-{folder.stem}", ["fp", "upgrade", "--force", str(folder)])
        modern = sexp.read(staged)
        if modern[0] != sexp.Symbol("footprint"):
            raise DesignError(f"KiCad did not upgrade the footprint at {path}")
        self.upgraded_footprints[path] = (source, modern)
        return modern

    def load_footprint(self, library_id: str) -> FootprintDefinition:
        if library_id in self.footprints:
            return self.footprints[library_id]
        nickname, name = library_parts(library_id)
        folder = self.footprint_paths.get(nickname, self.root / "footprints" / f"{nickname}.pretty")
        path = folder / f"{name}.kicad_mod"
        if not path.is_file():
            raise DesignError(f"footprint {library_id} was not found at {path}")
        tree = self.read_footprint(path)
        if child(tree, "layer")[1] != "F.Cu":
            raise DesignError(f"{library_id}: footprints must be defined on F.Cu")
        for item in tree:
            if isinstance(item, list) and str(item[0]).startswith("fp_"):
                layer = child(item, "layer")
                if layer and layer[1].endswith(".Cu"):
                    raise DesignError(f"{library_id}: copper graphics inside a footprint are unsupported")
        if child(tree, "zone"):
            raise DesignError(f"{library_id}: footprint zones are unsupported")

        pads = []
        numbers = set()
        for pad in children(tree, "pad"):
            number, kind, shape = pad[1:4]
            kind, shape = str(kind), str(shape)
            layers = child(pad, "layers")[1:]
            valid_layers = ("F.Cu" in layers and "B.Cu" not in layers and "*.Cu" not in layers
                            if kind == "smd" else "*.Cu" in layers)
            if kind not in {"smd", "thru_hole", "np_thru_hole"} or not valid_layers:
                raise DesignError(f"{library_id}: unsupported type/layers on pad {number!r}")
            if shape not in {"rect", "circle", "oval", "roundrect"} or child(pad, "padstack"):
                raise DesignError(f"{library_id}: unsupported geometry on pad {number!r}")
            if kind != "np_thru_hole" and number:
                if number in numbers:
                    raise DesignError(f"{library_id}: duplicate electrical pad {number}")
                numbers.add(number)
            _, x, y, *angles = child(pad, "at")
            pad_size = tuple(child(pad, "size")[1:])
            pads.append(FootprintPad(number, kind, shape, (x, y), angles[0] if angles else 0, pad_size))
        if not numbers:
            raise DesignError(f"{library_id}: footprint has no numbered electrical pads")
        definition = FootprintDefinition(tree, path, pads)
        self.footprints[library_id] = definition
        return definition

    def write_footprint_table(self, output: Path) -> None:
        fp_table = node("fp_lib_table", node("version", 7))
        directory = output / "libraries"
        directory.mkdir(exist_ok=True)
        footprint_nicknames = set()
        for library_id, definition in self.footprints.items():
            nickname, _ = library_parts(library_id)
            folder = directory / f"{nickname}.pretty"
            folder.mkdir(exist_ok=True)
            target = folder / definition.path.name
            if definition.path.resolve() != target.resolve():
                copyfile(definition.path, target)
            if nickname not in footprint_nicknames:
                fp_table.append(table_entry(nickname, f"${{KIPRJMOD}}/libraries/{folder.name}"))
                footprint_nicknames.add(nickname)
        sexp.write(output / "fp-lib-table", fp_table)


def table_entry(nickname: str, uri: str) -> list:
    return node("lib", node("name", nickname), node("type", "KiCad"),
                node("uri", uri), node("options", ""), node("descr", ""))


def project_library_uri(output: Path, path: Path) -> str:
    if path.is_relative_to(output):
        return f"${{KIPRJMOD}}/{path.relative_to(output).as_posix()}"
    return path.as_posix()
