"""Read and render the KiCad sheets already saved by a Web run."""

import json
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from .kicad import KiCad, find_tools
from .schematic import Schematic, parse_schematic
from .schematic_blocks import BLOCK_REPORT
from .schematic_preview import match_page, rendered_page
from .schematic_project import SchematicProject, SchematicSnapshot, SheetPage, TopSheet, resolve_sheet
from .spec import DesignError


@lru_cache(maxsize=128)
def parsed_sheet(path: Path, revision: tuple[int, int, int]) -> Schematic:
    return parse_schematic(path.read_text(encoding="utf-8-sig"))


def read_sheet(path: Path) -> Schematic:
    stat = path.stat()
    return parsed_sheet(path, (stat.st_mtime_ns, stat.st_ino, stat.st_size))


@dataclass(frozen=True)
class SavedSchematic:
    project: SchematicProject
    snapshot: SchematicSnapshot
    project_file: Path
    settings: str

    def drawn_pages(self) -> list[SheetPage]:
        return [page for page in self.snapshot.pages if self.snapshot.files[page.file].has_content]

    def progress(self) -> dict:
        pages = []
        for page in self.drawn_pages():
            version = (self.project.output / page.file).stat().st_mtime_ns
            pages.append({"id": page.instance_path, "file": page.file.as_posix(), "name": page.name,
                          "number": page.number, "version": str(version)})
        planned = None
        active = None
        report = self.project.output / BLOCK_REPORT
        if report.is_file() and report.resolve().is_relative_to(self.project.output):
            try:
                data = json.loads(report.read_text(encoding="utf-8"))
                blocks = data["plan"]["blocks"]
                planned = sum(block["copies"] for block in blocks)
                active = next((block["title"] for block in blocks if block["id"] == data["current"]), None)
            except (OSError, ValueError, KeyError, TypeError):
                pass
        return {"pages": pages, "planned": planned, "active": active}

    def render(self, page: SheetPage, executable: Path | None, library_root: Path | None) -> bytes:
        executable, library_root = find_tools(executable, library_root)
        rendered = render_saved_sheets(self.project, self.project_file, self.settings, tuple(self.snapshot.files.items()),
                                       self.snapshot.pages, executable, library_root)
        return rendered[page.instance_path]


@lru_cache(maxsize=4)
def render_saved_sheets(project: SchematicProject, project_file: Path, settings: str,
                        schematics: tuple[tuple[Path, Schematic], ...], pages: tuple[SheetPage, ...],
                        executable: Path, library_root: Path) -> dict[str, bytes]:
    with TemporaryDirectory(prefix="eda-sheet-") as temporary:
        folder = Path(temporary)
        project = replace(project, output=folder)
        for file, schematic in schematics:
            project.write_schematic(file, schematic)
        if settings:
            (folder / project_file).write_text(settings, encoding="utf-8")
        plots = folder / "svg"
        plots.mkdir()
        files = KiCad(executable, folder, library_root).export_schematic_svg(folder / project.primary, plots,
                                                                            name="saved-sheets")
        previews = [rendered_page(file, extract_text=False) for file in files]
        indexed = {page.instance_path: page for page in pages}
        return {page.instance_path: match_page(page, previews, indexed, flat=len(project.roots) > 1).path.read_bytes()
                for page in pages}


def read_saved_schematic(output: Path, name: str, filename: str) -> SavedSchematic:
    output = output.resolve()
    primary = resolve_sheet(output, output, filename)
    project_file = primary.with_suffix(".kicad_pro")
    path = (output / project_file).resolve()
    settings = path.read_text(encoding="utf-8-sig") if path.is_relative_to(output) and path.is_file() else ""
    declared = json.loads(settings).get("schematic", {}).get("top_level_sheets", []) if settings else []
    entries = declared or [{"filename": primary.as_posix(), "name": name}]
    roots = []
    schematics = {}
    for item in entries:
        file = resolve_sheet(output, output, item["filename"])
        page = read_sheet(output / file)
        schematics[file] = page
        uid = UUID(item["uuid"]) if item.get("uuid") else None
        roots.append(TopSheet(file, item.get("name") or file.stem, str(uid) if uid and uid.int else page.root_id))
    project = SchematicProject(name, output, primary, tuple(roots))
    return SavedSchematic(project, project.snapshot(schematics, read=read_sheet), project_file, settings)
