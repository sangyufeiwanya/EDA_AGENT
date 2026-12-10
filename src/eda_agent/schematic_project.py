import json
import os
import re
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Callable
from uuid import UUID

from . import sexp
from .schematic import Schematic, blank_schematic, parse_schematic, sheet_properties
from .spec import DesignError


@dataclass(frozen=True)
class TopSheet:
    file: Path
    name: str
    uuid: str


@dataclass(frozen=True)
class SheetPage:
    file: Path
    name: str
    number: str
    instance_path: str
    parent_pins: tuple[str, ...]

    def context(self) -> dict:
        return {"file": self.file.as_posix(), "name": self.name, "number": self.number,
                "instance_path": self.instance_path, "parent_pins": self.parent_pins}


@dataclass(frozen=True)
class SchematicSnapshot:
    files: dict[Path, Schematic]
    pages: tuple[SheetPage, ...]


@dataclass(frozen=True)
class SchematicProject:
    name: str
    output: Path
    primary: Path
    roots: tuple[TopSheet, ...]

    def snapshot(self, overrides: dict[Path, Schematic] | None = None, *,
                 read: Callable[[Path], Schematic] | None = None) -> SchematicSnapshot:
        overrides = overrides or {}
        files: dict[Path, Schematic] = {}
        pages = []
        instances = set()

        def visit(file: Path, name: str, number: str, path: str, parents: tuple[Path, ...], pins=()) -> None:
            if file in parents:
                raise DesignError(f"recursive schematic sheet reference: {file}")
            if path in instances:
                raise DesignError(f"duplicate schematic sheet instance: {path}")
            if file not in files:
                schematic = overrides.get(file)
                source = self.output / file
                files[file] = schematic or (read(source) if read else parse_schematic(source.read_text(encoding="utf-8-sig")))
            schematic = files[file]
            page_number = number or (schematic.page_number if not parents else "") or str(len(pages) + 1)
            pages.append(SheetPage(file, name, page_number, path, pins))
            instances.add(path)
            for child in schematic.sheet_refs:
                child_file = resolve_sheet(self.output, self.output / file.parent, child.filename)
                visit(child_file, child.name, child.page_number(self.name, path), f"{path}/{child.uuid}",
                      (*parents, file), child.pins)

        for root in self.roots:
            visit(root.file, root.name, "", f"/{root.uuid}", ())
        pages.sort(key=lambda page: tuple((0, int(part)) if part.isdecimal() else (1, part.casefold())
                                         for part in re.findall(r"\d+|\D+", page.number)))
        return SchematicSnapshot(files, tuple(pages))

    def write_schematic(self, file: Path, schematic: Schematic) -> None:
        target = self.output / file
        target.parent.mkdir(parents=True, exist_ok=True)
        candidate = target.with_suffix(".kicad_sch.tmp")
        candidate.write_text(schematic.source, encoding="utf-8")
        candidate.replace(target)

    def board_sheet_paths(self, snapshot: SchematicSnapshot) -> dict[tuple[str, str], tuple[str, str]]:
        paths = {}
        root_names = {root.uuid: root.name for root in self.roots} if len(self.roots) > 1 else {}
        for page in snapshot.pages:
            ids = page.instance_path.strip("/").split("/")
            # KiCad XML identifies flat roots by their displayed name, with no UUID for the root itself.
            exported = (root_names.get(ids[0], ""), "/".join(ids[1:]))
            if exported in paths:
                raise DesignError(f"ambiguous schematic sheet path for {page.name}: {page.instance_path}")
            paths[exported] = (page.instance_path, page.file.as_posix())
        return paths


def resolve_sheet(root: Path, base: Path, filename: str) -> Path:
    resolved = (base / filename.replace("\\", "/").replace("${KIPRJMOD}", root.as_posix())).resolve()
    if resolved.suffix.casefold() != ".kicad_sch" or not resolved.is_relative_to(root):
        raise DesignError(f"invalid schematic sheet reference in working project: {filename}")
    return resolved.relative_to(root)


def new_sheet_path(root: Path, filename: str) -> Path:
    portable = PureWindowsPath(filename)
    if portable.drive or portable.root or ":" in filename or ".." in portable.parts:
        raise DesignError(f"new schematic sheet requires a project-relative path: {filename}")
    return resolve_sheet(root, root, filename)


def stage_schematic_project(name: str, output: Path, source: Path | None) -> SchematicProject:
    primary = Path(f"{name}.kicad_sch")
    if source is None:
        draft = blank_schematic(name)
        project = SchematicProject(name, output, primary, (TopSheet(primary, name, draft.root_id),))
        project.write_schematic(primary, draft)
        return project

    source = source.resolve()
    source_dir = source.parent
    project_file = source if source.suffix.casefold() == ".kicad_pro" else source.with_suffix(".kicad_pro")
    data = json.loads(project_file.read_text(encoding="utf-8-sig")) if project_file.is_file() else {}
    declared = data.get("schematic", {}).get("top_level_sheets", [])
    variables = {"KIPRJMOD": source_dir.as_posix(), **data.get("text_variables", {})}

    def source_path(base: Path, value: str) -> Path:
        expanded = re.sub(r"\$\{([^}]+)\}", lambda match: str(variables.get(match.group(1), match.group(0))), value)
        path = (base / expanded.replace("\\", "/")).resolve()
        if path.suffix.casefold() != ".kicad_sch":
            raise DesignError(f"unsupported schematic sheet file: {path}")
        return path

    entries = [(source_path(source_dir, item["filename"]), item.get("name", ""), item.get("uuid", ""))
               for item in declared]
    if source.suffix.casefold() == ".kicad_sch":
        selected = source
        if not any(file == selected for file, _, _ in entries):
            entries = [(selected, name, "")]
    else:
        if not project_file.is_file():
            raise DesignError(f"KiCad project not found: {project_file}")
        if not entries:
            entries = [(source.with_suffix(".kicad_sch"), name, "")]
        selected = entries[0][0]

    locations = {selected: primary}
    documents: dict[Path, Schematic] = {}

    def location(file: Path) -> Path:
        if file not in locations:
            preferred = file.relative_to(source_dir) if file.is_relative_to(source_dir) else None
            if preferred is None or preferred in locations.values():
                preferred = Path("imported-sheets") / f"{len(locations):03d}-{file.name}"
                while preferred in locations.values():
                    preferred = preferred.with_name(f"extra-{preferred.name}")
            locations[file] = preferred
        return locations[file]

    def collect(file: Path, ancestors: tuple[Path, ...]) -> Schematic:
        if file in ancestors:
            raise DesignError(f"recursive schematic sheet reference: {file}")
        if file in documents:
            return documents[file]
        page = parse_schematic(file.read_text(encoding="utf-8-sig"))
        name_map = {}
        for child in page.sheet_refs:
            target = source_path(file.parent, child.filename)
            relative = os.path.relpath(location(target), location(file).parent).replace("\\", "/")
            if relative != child.filename:
                name_map[child.filename] = relative
            collect(target, (*ancestors, file))
        if name_map:
            tree = sexp.parse(page.source)
            for sheet in sexp.children(tree, "sheet"):
                field = sheet_properties(sheet)["sheetfile"]
                field[2] = name_map.get(field[2], field[2])
            page = parse_schematic(sexp.dumps(tree))
        documents[file] = page
        return page

    roots = []
    for file, label, declared_uuid in entries:
        staged = location(file)
        page = collect(file, ())
        effective = str(UUID(declared_uuid)) if declared_uuid else page.root_id
        roots.append(TopSheet(staged, label or file.stem, effective if UUID(effective).int else page.root_id))
    project = SchematicProject(name, output, primary, tuple(roots))
    for file, page in documents.items():
        project.write_schematic(locations[file], page)
    return project
