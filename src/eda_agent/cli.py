import argparse
import math
import re
import sys
from pathlib import Path

from .spec import BoardRules
from .workflow import RunInputs, build_workflow, default_run_output


def main() -> int:
    parser = argparse.ArgumentParser(prog="eda-agent", description="Design and verify a two-layer KiCad board")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="edit or verify a native KiCad schematic and optionally build its PCB")
    source = run.add_mutually_exclusive_group(required=True)
    source.add_argument("schematic", type=Path, nargs="?", help="source .kicad_sch or .kicad_pro")
    source.add_argument("--new", metavar="PROJECT", help="create a schematic from a natural-language task")
    run.add_argument("--task", help="natural-language instructions for the AI schematic editor")
    run.add_argument("--layout-only", action="store_true", help="require the existing schematic's electrical design to be preserved")
    run.add_argument("--review", action="store_true", help="also run AI checklist reviews on an existing schematic")
    run.add_argument("--schematic-only", action="store_true", help="stop after schematic verification and documentation")
    run.add_argument("--codex-cli", type=Path, help="override the executable for stages that use Codex CLI")
    run.add_argument("--agent-config", type=Path, help="agent configuration file (default: agents.toml)")
    run.add_argument("--model", help="override the model for every AI stage in this run")
    run.add_argument("--out", type=Path, help="new output directory (default: runs/<design>-<id>)")
    run.add_argument("--templates-dir", type=Path, help="directory with design_requirements.md and/or design_proposal.md")
    run.add_argument("--kicad-cli", type=Path, help="path to the KiCad 10.0 or 10.99 CLI executable")
    run.add_argument("--library-root", type=Path, help="KiCad data directory containing symbols/ and footprints/")
    for name, field in BoardRules.model_fields.items():
        run.add_argument(f"--{name.replace('_', '-')}", type=float, metavar="MM",
                         help=f"PCB {name.replace('_', ' ')} in mm (default: {field.default})")
    run.add_argument("--place", action="append", nargs=4, metavar=("REF", "X", "Y", "ANGLE"),
                     help="fix a footprint at X, Y mm from the board origin with an orthogonal angle")
    commands.add_parser("graph", help="show the fixed workflow in Mermaid syntax")
    args = parser.parse_args()

    workflow = build_workflow()
    if args.command == "graph":
        print(workflow.get_graph().draw_mermaid())
        return 0

    if args.schematic is not None and args.schematic.suffix.lower() not in {".kicad_sch", ".kicad_pro"}:
        run.error("supply a native .kicad_sch or .kicad_pro file")
    if args.new is not None and not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,47}", args.new):
        run.error("--new expects a project name using letters, digits, hyphens or underscores")
    if args.new is not None and not (args.task or "").strip():
        run.error("--new requires a non-empty --task")
    if args.task is not None and not args.task.strip():
        run.error("--task cannot be blank")
    if args.layout_only and (args.schematic is None or not args.task):
        run.error("--layout-only requires an existing schematic and --task")
    if args.schematic_only and args.place:
        run.error("--place requires PCB generation")
    try:
        rules = BoardRules(**{name: value for name in BoardRules.model_fields
                              if (value := getattr(args, name)) is not None})
        placements = {}
        for ref, x, y, angle in args.place or []:
            position = (float(x), float(y))
            rotation = int(angle)
            if not all(map(math.isfinite, position)) or rotation not in {0, 90, 180, 270} or ref in placements:
                raise ValueError(f"invalid or repeated --place for {ref}")
            placements[ref] = (position, rotation)
    except ValueError as error:
        run.error(str(error))

    project = args.new or args.schematic.stem
    if args.out is None:
        args.out = default_run_output(project)
    output = args.out.resolve()
    try:
        output.mkdir(parents=True, exist_ok=False)
    except OSError as error:
        print(f"cannot create output directory {output}: {error}", file=sys.stderr)
        return 2

    inputs = RunInputs(project=project, output=output, schematic=args.schematic.resolve() if args.schematic else None,
                       task=args.task, schematic_only=args.schematic_only, layout_only=args.layout_only, rules=rules,
                       placement_overrides=placements,
                       executable=args.kicad_cli, library_root=args.library_root, codex=args.codex_cli, model=args.model,
                       agent_config=args.agent_config,
                       templates_dir=args.templates_dir.resolve() if args.templates_dir else None, review=args.review,
                       review_progress=lambda message: print(message, file=sys.stderr, flush=True))
    state = workflow.invoke({"inputs": inputs})
    status = state["status"]
    print(f"{status.upper()} | {output / 'summary.json'}")
    if status != "passed":
        print(f"{state['failed_stage']}: {state['reason']}", file=sys.stderr)
    return {"passed": 0, "failed": 1, "error": 2}[status]


if __name__ == "__main__":
    raise SystemExit(main())
