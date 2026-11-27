import argparse
import math
import os
import re
import sys
from pathlib import Path

from .spec import BoardRules
from .workflow import RunInputs, build_workflow, default_run_output


def cli_approval(payload: dict) -> dict:
    print(f"\n[人工确认] {payload.get('title', '')}", file=sys.stderr, flush=True)
    for label, path in (payload.get("artifacts") or {}).items():
        print(f"  {label}: {path}", file=sys.stderr, flush=True)
    while True:
        answer = input("通过并继续？[Y] 通过 / [R] 打回: ").strip().lower()
        if answer in {"", "y", "yes"}:
            return {"approved": True}
        if answer in {"r", "n", "no"}:
            feedback = input("请输入修改意见: ").strip()
            if feedback:
                return {"approved": False, "feedback": feedback}
            print("打回必须填写修改意见。", file=sys.stderr)


def main() -> int:
    # Verified schematic-only exports are reusable across runs and rounds; without a cache every
    # resumed stage would hit the EasyEDA API again and inherit its outages.
    os.environ.setdefault("EDA_LCSC_CACHE", str((Path.cwd() / ".local-run" / "lcsc-cache").resolve()))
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
    run.add_argument("--approve", choices=("requirements", "proposal"),
                     help="accept the last draft of a document handoff in autonomy level 1 or 2")
    run.add_argument("--autonomy", type=int, choices=(1, 2, 3), default=2,
                     help="AI autonomy: 1=confirm every delivery, 2=ask when blocked, 3=revise automatically and stop if validation fails")
    run.add_argument("--codex-cli", type=Path, help="override the executable for stages that use Codex CLI")
    run.add_argument("--agent-config", type=Path, help="agent configuration file (default: agents.toml)")
    run.add_argument("--model", help="override the model for every AI stage in this run")
    run.add_argument("--project-dir", "--out", type=Path, help="new or empty project directory (required with --task)")
    run.add_argument("--templates-dir", type=Path,
                     help="optional directory with V04 source templates or Markdown templates for verification runs")
    run.add_argument("--kicad-cli", type=Path, help="path to the KiCad 10.0 or 10.99 CLI executable")
    run.add_argument("--library-root", type=Path, help="KiCad data directory containing symbols/ and footprints/")
    for name, field in BoardRules.model_fields.items():
        run.add_argument(f"--{name.replace('_', '-')}", type=float, metavar="MM",
                         help=f"PCB {name.replace('_', ' ')} in mm (default: {field.default})")
    run.add_argument("--place", action="append", nargs=4, metavar=("REF", "X", "Y", "ANGLE"),
                     help="fix a footprint at X, Y mm from the board origin with an orthogonal angle")
    commands.add_parser("graph", help="show the fixed workflow in Mermaid syntax")
    web = commands.add_parser("web", help="start the local web interface")
    web.add_argument("--host", default="127.0.0.1", help="listen address (default: 127.0.0.1)")
    web.add_argument("--port", type=int, default=8420, help="listen port (default: 8420)")
    web.add_argument("--open", action="store_true", help="open the browser after startup")
    web.add_argument("--pid-file", type=Path, help="write the server process ID for background launchers")
    args = parser.parse_args()

    if args.command == "web":
        from .web import serve
        return serve(args.host, args.port, open_browser=args.open, pid_file=args.pid_file)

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
    if args.task and args.project_dir is None:
        run.error("project development requires --project-dir")
    if args.approve and not args.task:
        run.error("--approve requires --task so the workflow can continue after the approved document")
    if args.approve and args.autonomy == 3:
        run.error("--approve requires --autonomy 1 or 2")
    approval = None
    if args.autonomy == 1:
        if not sys.stdin.isatty():
            run.error("--autonomy 1 requires an interactive terminal for approve/reject decisions")
        approval = cli_approval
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
    output = (args.project_dir or default_run_output(project)).expanduser().resolve()

    inputs = RunInputs(project=project, output=output, schematic=args.schematic.resolve() if args.schematic else None,
                       task=args.task, schematic_only=args.schematic_only, layout_only=args.layout_only, rules=rules,
                       placement_overrides=placements,
                       executable=args.kicad_cli, library_root=args.library_root, codex=args.codex_cli, model=args.model,
                       agent_config=args.agent_config,
                       templates_dir=args.templates_dir.resolve() if args.templates_dir else None, review=args.review,
                       approve=args.approve, autonomy=args.autonomy, approval=approval,
                       review_progress=lambda message: print(message, file=sys.stderr, flush=True))
    try:
        state = workflow.invoke({"inputs": inputs})
    except Exception as error:
        print(f"workflow failed: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    status = state["status"]
    if state.get("project_initialized"):
        print(f"{status.upper()} | {output / 'summary.json'}")
    if status != "passed":
        print(f"{state['failed_stage']}: {state['reason']}", file=sys.stderr)
        for step in (state.get("handoff") or {}).get("steps", []):
            print(f"  - {step}", file=sys.stderr)
    return {"passed": 0, "failed": 1, "error": 2, "needs_human_review": 3}[status]


if __name__ == "__main__":
    raise SystemExit(main())
