import json
import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

from .run_runtime import current_runtime
from .sexp import mm
from .schematic_project import TopSheet
from .spec import BoardRules, DesignError


def find_tools(executable: Path | None, library_root: Path | None) -> tuple[Path, Path]:
    if executable is None:
        override = os.environ.get("KICAD_CLI")
        if override:
            executable = Path(override)
        else:
            binary = "kicad-cli.exe" if os.name == "nt" else "kicad-cli"
            in_path = shutil.which(binary)
            candidates = [Path(".eda-tools/kicad/bin") / binary]
            if in_path:
                candidates.append(Path(in_path))
            if os.name == "nt":
                program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
                candidates.append(program_files / "KiCad" / "10.0" / "bin" / binary)
            executable = next((path for path in candidates if path.is_file()), None)
    if executable is None or not executable.is_file():
        raise DesignError("KiCad CLI not found, set --kicad-cli or KICAD_CLI")
    executable = executable.resolve()

    if library_root is None:
        override = os.environ.get("KICAD_LIBRARY_ROOT")
        if override:
            library_root = Path(override)
        else:
            candidates = [executable.parent.parent / "share" / "kicad",
                          executable.parent.parent / "Resources" / "share" / "kicad",
                          Path("/usr/share/kicad")]
            library_root = next((path for path in candidates if has_libraries(path)), None)
    if library_root is None or not has_libraries(library_root):
        raise DesignError("KiCad symbols/ and footprints/ not found, set --library-root or KICAD_LIBRARY_ROOT")
    return executable, library_root.resolve()


def has_libraries(path: Path) -> bool:
    return (path / "symbols").is_dir() and (path / "footprints").is_dir()


@dataclass(frozen=True)
class CheckResult:
    report: str
    errors: int
    warnings: int
    types: dict[str, int]
    blocking_warnings: int | None = None
    blocking_details: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        remaining = self.warnings if self.blocking_warnings is None else self.blocking_warnings
        return self.errors == 0 and remaining == 0

    def summary(self) -> dict:
        data = {key: value for key, value in asdict(self).items() if key != "blocking_details"}
        return {**data, "passed": self.passed}


class KiCad:
    def __init__(self, executable: Path, output: Path, library_root: Path):
        self.executable = executable
        self.output = output
        self.library_root = library_root
        self.reports = output / "reports"
        self.reports.mkdir(exist_ok=True)
        self.env = {**os.environ, "KICAD_CONFIG_HOME": str(output / ".kicad-config"),
                    "KICAD10_SYMBOL_DIR": str(library_root / "symbols"),
                    "KICAD10_FOOTPRINT_DIR": str(library_root / "footprints")}

    def run(self, log_name: str, args: list[str], allowed: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
        log = self.reports / f"{log_name}.log"
        runtime = current_runtime.get()
        if runtime:
            runtime.wait_if_paused()
            runtime.event("tool", f"KiCad · {log_name}", " ".join(args))
        try:
            result = subprocess.run([str(self.executable), *args], cwd=self.output, env=self.env,
                                    capture_output=True, timeout=120, check=False)
        except subprocess.TimeoutExpired as error:
            log.write_bytes((error.stdout or b"") + b"\n" + (error.stderr or b""))
            if runtime:
                runtime.event("tool_result", f"KiCad · {log_name} 超时", f"reports/{log.name}")
            raise DesignError(f"KiCad {log_name} timed out, see reports/{log.name}") from error
        log.write_bytes(result.stdout + b"\n" + result.stderr)
        if runtime:
            runtime.event("tool_result", f"KiCad · {log_name} 退出码 {result.returncode}",
                          f"reports/{log.name}\n" + (result.stdout + result.stderr).decode("utf-8", errors="replace"))
        if result.returncode not in allowed:
            raise DesignError(f"KiCad {log_name} exited with code {result.returncode}, see reports/{log.name}")
        return result

    def version(self) -> str:
        result = self.run("version", ["version"])
        version = result.stdout.decode("utf-8", errors="replace").strip()
        match = re.search(r"(?m)^10\.(?:0|99)\.\d+[^\r\n]*", version)
        if not match:
            raise DesignError(f"KiCad 10.0.x or 10.99.x is required, detected {version or 'unknown version'}")
        return match.group()

    def check(self, name: str, path: Path, attempt: int = 0, *, schematic_parity: bool = True) -> CheckResult:
        log_name = f"drc-{attempt}" if name == "drc" else name
        output = self.reports / f"{log_name}.json"
        scope = ["pcb", "drc"] if name == "drc" else ["sch", "erc"]
        if name == "drc" and schematic_parity:
            scope.append("--schematic-parity")
        process = self.run(log_name, [*scope, "--format", "json", "--severity-warning", "--severity-error",
                                      "--exit-code-violations", "--output", str(output), str(path)], (0, 5))
        try:
            report = json.loads(output.read_text(encoding="utf-8-sig"))
            if name == "erc":
                hits = [hit for sheet in report["sheets"] for hit in sheet["violations"]]
            else:
                hits = report["violations"] + report["unconnected_items"] + report["schematic_parity"]
            types: dict[str, int] = {}
            counts = {"error": 0, "warning": 0}
            blocking_warnings = 0
            blocking_details: list[str] = []
            for hit in hits:
                counts[hit["severity"]] += 1
                types[hit["type"]] = types.get(hit["type"], 0) + 1
                is_blocking = hit["severity"] == "error"
                if hit["severity"] == "warning":
                    is_easyeda_unspecified = (
                        name == "erc" and hit["type"] == "pin_to_pin"
                        and "unspecified" in hit.get("description", "").casefold()
                    )
                    is_pwr_flag_pin_warning = (
                        name == "erc" and hit["type"] == "pin_to_pin"
                        and any("#FLG" in str(item.get("description", "")) for item in hit.get("items", []))
                    )
                    if not (is_easyeda_unspecified or is_pwr_flag_pin_warning):
                        blocking_warnings += 1
                        is_blocking = True
                if is_blocking and len(blocking_details) < 20:
                    desc = str(hit.get("description", "")).strip()
                    detail = f"{hit['type']}: {desc}" if desc else str(hit["type"])
                    items = [str(item.get("description", "")).strip()
                             for item in hit.get("items", [])[:2] if item.get("description")]
                    if items:
                        detail += f" ({'; '.join(items)})"
                    blocking_details.append(detail)
            if (process.returncode == 0) != (not hits):
                raise ValueError("report count does not match the KiCad exit code")
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise DesignError(f"KiCad returned an invalid {name.upper()} report at reports/{output.name}: {error}") from error
        return CheckResult(f"reports/{output.name}", counts["error"], counts["warning"], types,
                           blocking_warnings=blocking_warnings, blocking_details=tuple(blocking_details))

    def export_netlist(self, schematic: Path, *, name: str = "netlist") -> Path:
        path = self.reports / f"{name}.xml"
        self.run(name, ["sch", "export", "netlist", "--format", "kicadxml", "--output", str(path), str(schematic)])
        return path

    def export_schematic_plots(self, schematic: Path, output: Path, attempt: int) -> tuple[Path, tuple[Path, ...]]:
        output.mkdir(parents=True, exist_ok=False)
        pdf = output / "schematic.pdf"
        svg_dir = output / "svg"
        svg_dir.mkdir()
        self.run(f"preview-{attempt:02d}-pdf", ["sch", "export", "pdf", "--no-background-color",
                                               "--output", str(pdf), str(schematic)])
        svgs = self.export_schematic_svg(schematic, svg_dir, name=f"preview-{attempt:02d}-svg")
        with pdf.open("rb") as stream:
            if stream.read(5) != b"%PDF-":
                raise DesignError(f"KiCad did not produce a valid schematic PDF at {pdf}")
        return pdf, svgs

    def export_schematic_svg(self, schematic: Path, output: Path, *, name: str) -> tuple[Path, ...]:
        self.run(name, ["sch", "export", "svg", "--no-background-color", "--output", str(output), str(schematic)])
        return tuple(sorted(output.glob("*.svg")))


def write_project(path: Path, rules: BoardRules, sheets: tuple[TopSheet, ...] = ()) -> None:
    settings = {"meta": {"filename": path.name, "version": 1}}
    if len(sheets) > 1:
        settings["schematic"] = {"top_level_sheets": [
            {"filename": sheet.file.as_posix(), "name": sheet.name, "uuid": sheet.uuid} for sheet in sheets
        ]}
    path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    path.with_suffix(".kicad_dru").write_text(
        f'''(version 1)
(rule "Copper clearance" (constraint clearance (min {mm(rules.clearance)}mm)))
(rule "Board edge clearance" (constraint edge_clearance (min {mm(rules.edge_clearance)}mm)))
(rule "Track width" (constraint track_width (min {mm(rules.track_width)}mm)))
(rule "Through via dimensions"
    (condition "A.Type == 'Via'")
    (constraint via_diameter (min {mm(rules.via_diameter)}mm))
    (constraint hole_size (min {mm(rules.via_drill)}mm))
    (constraint annular_width (min 0.15mm)))
''', encoding="utf-8",
    )
