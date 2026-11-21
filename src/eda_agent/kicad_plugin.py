import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tkinter as tk
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Thread
from tkinter import filedialog, messagebox, ttk

from .agent_backends import CONFIG_FILE
from .kicad import find_tools
from .spec import BoardRules, DesignError
from .workflow import RunInputs, build_workflow, default_run_output


PLUGIN_ID = "local.eda-agent.workflow"
DESIGN, NEW, REVIEW, VERIFY = (
    "AI 修改原理图", "AI 新建工程", "逐页审核原理图", "KiCad 验证与 PCB 生成",
)
STAGES = {
    "load_schematic": "读取 KiCad 工程",
    "write_design_requirements": "生成设计需求",
    "write_design_proposal": "生成设计方案",
    "analyze_schematic_circuit": "分析电路和引脚网络",
    "partition_schematic_functions": "划分功能模块",
    "plan_schematic_geometry": "规划原理图布局和连线",
    "edit_schematic_with_ai": "按布局规划绘制原理图",
    "review_schematic": "逐页审核",
    "verify_schematic": "核对布局、运行 ERC 并核对网表",
    "preview_schematic": "导出 PDF 和逐页预览并检查版面",
    "place_board": "放置 PCB 封装",
    "route_board": "PCB 布线",
    "verify_board": "运行 DRC",
}


def register_plugin(plugins_dir: Path, workspace: Path, executable: Path | None = None) -> Path:
    uv = shutil.which("uv.exe")
    if uv is None:
        raise OSError("uv.exe is required to register the Windows KiCad plugin.")

    plugin_dir = plugins_dir / PLUGIN_ID
    plugin_dir.mkdir(parents=True, exist_ok=True)
    # KiCad rejects absolute action entrypoints. uv launches the workspace Python
    # across drives without requiring a shell, a second environment, or a sync.
    launcher = plugin_dir / "uv.exe"
    shutil.copyfile(uv, launcher)
    python = sys.executable
    args = [
        "--cache-dir", str(workspace / ".uv-cache"), "--offline", "--no-config",
        "run", "--no-project", "--python", python, "--",
        python, "-I", "-m", "eda_agent.kicad_plugin", "--workspace", str(workspace),
    ]
    if executable is not None:
        args.extend(("--kicad-cli", str(executable)))
    manifest = plugin_dir / "plugin.json"
    manifest.write_text(json.dumps({
        "$schema": "https://go.kicad.org/api/schemas/v1",
        "identifier": PLUGIN_ID,
        "name": "EDA Agent",
        "description": "Run the EDA Agent design and verification workflow.",
        "runtime": {"type": "exec"},
        "actions": [{
            "identifier": "open-workflow",
            "name": "EDA Agent",
            "description": "Run schematic design, review, ERC and PCB generation",
            "scopes": ["pcb"],
            "show-button": True,
            "entrypoint": launcher.name,
            "args": args,
        }],
    }, indent=2) + "\n", encoding="utf-8")
    if plugins_dir.parent.name != "10.99":
        menu_plugin = plugins_dir.parent / "scripting" / "plugins" / "eda_agent_workflow"
        menu_plugin.mkdir(parents=True, exist_ok=True)
        menu_entry = Path(__file__).with_name("templates") / "kicad_action.py"
        shutil.copyfile(menu_entry, menu_plugin / "__init__.py")
    return manifest


def project_source(directory: Path, project_name: str, board_name: str) -> Path | None:
    if not directory.is_absolute():
        return None
    if project_name:
        project = directory / f"{project_name}.kicad_pro"
        if project.is_file():
            return project
    if board_name:
        schematic = directory / Path(board_name).with_suffix(".kicad_sch")
        if schematic.is_file():
            return schematic
    return None


def current_source() -> tuple[Path | None, str]:
    if not os.environ.get("KICAD_API_SOCKET"):
        return None, "请选择一个已保存的 KiCad 工程或原理图。"

    from kipy import KiCad
    from kipy.errors import ApiError, ConnectionError as KiCadConnectionError
    from pynng import NNGException

    try:
        board = KiCad(client_name="EDA Agent").get_board()
    except (ApiError, KiCadConnectionError, NNGException) as error:
        return None, f"读取当前工程失败，请手动选择文件。{error}"

    project = board.get_project()
    source = project_source(Path(project.path), project.name, board.name)
    if source:
        return source, ""
    return None, "当前 PCB 没有关联到可读取的工程，请手动选择文件。"


class WorkflowWindow:
    def __init__(self, window: tk.Tk, workspace: Path, source: Path | None, source_message: str,
                 executable: Path | None = None):
        self.window = window
        self.workspace = workspace
        self.config = workspace / CONFIG_FILE
        self.executable = executable
        self.mode = tk.StringVar(value=DESIGN)
        self.source = tk.StringVar(value=str(source or ""))
        self.project = tk.StringVar()
        self.schematic_only = tk.BooleanVar()
        self.layout_only = tk.BooleanVar()
        board_defaults = BoardRules()
        self.width = tk.StringVar(value=f"{board_defaults.width:g}")
        self.height = tk.StringVar(value=f"{board_defaults.height:g}")
        self.status = tk.StringVar(value=source_message or "已载入当前 KiCad 工程路径。")
        self.events = SimpleQueue()
        self.running = False
        self.output: Path | None = None
        self.controls = []

        window.title("EDA Agent · KiCad")
        window.minsize(620, 530)
        window.geometry("760x660")
        window.protocol("WM_DELETE_WINDOW", self.close)
        style = ttk.Style(window)
        style.configure("Title.TLabel", font=("Segoe UI", 18, "bold"))

        body = ttk.Frame(window, padding=16)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(2, weight=1)
        ttk.Label(body, text="EDA Agent", style="Title.TLabel").grid(row=0, sticky="w", pady=(0, 10))

        form = ttk.LabelFrame(body, text="设计任务", padding=10)
        form.grid(row=1, sticky="ew")
        form.columnconfigure(1, weight=1)
        ttk.Label(form, text="操作").grid(row=0, column=0, sticky="w", padx=(0, 10), pady=4)
        selector = ttk.Combobox(form, textvariable=self.mode, values=(DESIGN, NEW, REVIEW, VERIFY), state="readonly")
        selector.grid(row=0, column=1, sticky="ew", pady=4)
        selector.bind("<<ComboboxSelected>>", self.update_form)
        self.controls.append((selector, "readonly"))
        config_button = ttk.Button(form, text="后端配置", command=self.open_config)
        config_button.grid(row=0, column=2, padx=(8, 0))
        self.controls.append((config_button, "normal"))

        self.source_label = ttk.Label(form, text="输入文件")
        self.source_label.grid(row=1, column=0, sticky="w", padx=(0, 10), pady=4)
        self.source_entry = ttk.Entry(form, textvariable=self.source)
        self.source_entry.grid(row=1, column=1, sticky="ew", pady=4)
        self.browse_button = ttk.Button(form, text="浏览…", command=self.choose_source)
        self.browse_button.grid(row=1, column=2, padx=(8, 0))
        self.project_entry = ttk.Entry(form, textvariable=self.project)
        self.project_entry.grid(row=1, column=1, sticky="ew", pady=4)
        ttk.Label(form, text="设计需求").grid(row=2, column=0, sticky="nw", padx=(0, 10), pady=(8, 0))
        self.task = tk.Text(form, height=5, width=30, wrap="word", font="TkDefaultFont", padx=6, pady=5)
        self.task.grid(row=2, column=1, columnspan=2, sticky="ew", pady=(6, 4))
        ttk.Label(form, text="读取已保存的原理图，结果写入工作区的新工程目录。").grid(
            row=3, column=1, columnspan=2, sticky="w",
        )
        board_options = ttk.Frame(form)
        board_options.grid(row=4, column=1, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Label(board_options, text="板宽 (mm)").pack(side="left")
        self.width_entry = ttk.Entry(board_options, textvariable=self.width, width=6)
        self.width_entry.pack(side="left", padx=(5, 12))
        ttk.Label(board_options, text="板高 (mm)").pack(side="left")
        self.height_entry = ttk.Entry(board_options, textvariable=self.height, width=6)
        self.height_entry.pack(side="left", padx=(5, 12))
        finish_at_schematic = ttk.Checkbutton(board_options, text="在原理图验证后结束",
                                              variable=self.schematic_only, command=self.update_form)
        finish_at_schematic.pack(side="left")
        self.controls.append((finish_at_schematic, "normal"))
        self.layout_only_check = ttk.Checkbutton(form, text="仅调整原理图版面并保留电气设计",
                                                 variable=self.layout_only)
        self.layout_only_check.grid(row=5, column=1, columnspan=2, sticky="w", pady=(4, 0))

        progress = ttk.LabelFrame(body, text="工作流进度", padding=10)
        progress.grid(row=2, sticky="nsew", pady=(10, 0))
        progress.columnconfigure(0, weight=1)
        progress.rowconfigure(2, weight=1)
        status = ttk.Label(progress, textvariable=self.status, wraplength=665)
        status.grid(row=0, column=0, columnspan=2, sticky="ew")
        progress.bind("<Configure>", lambda event: status.configure(wraplength=max(200, event.width - 24)))
        self.progress_bar = ttk.Progressbar(progress, mode="indeterminate")
        self.progress_bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=6)
        self.log = tk.Text(progress, height=6, width=30, state="disabled", wrap="word",
                           font="TkDefaultFont", padx=6, pady=5)
        self.log.grid(row=2, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(progress, command=self.log.yview)
        scrollbar.grid(row=2, column=1, sticky="ns")
        self.log.configure(yscrollcommand=scrollbar.set)

        actions = ttk.Frame(body)
        actions.grid(row=3, sticky="ew", pady=(10, 0))
        self.folder_button = ttk.Button(actions, text="打开输出目录", state="disabled",
                                        command=lambda: self.open_path(self.output))
        self.folder_button.pack(side="left")
        self.project_button = ttk.Button(actions, text="打开结果工程", state="disabled", command=self.open_project)
        self.project_button.pack(side="left", padx=8)
        self.run_button = ttk.Button(actions, text="运行工作流 (Ctrl+Enter)", command=self.start)
        self.run_button.pack(side="right")
        self.controls.append((self.run_button, "normal"))
        self.update_form()
        self.task.focus_set()
        window.bind("<Control-Return>", self.start_from_keyboard)

    def start_from_keyboard(self, _event):
        self.run_button.invoke()
        return "break"

    def update_form(self, _event=None):
        is_new = self.mode.get() == NEW
        self.source_label.configure(text="工程名称" if is_new else "输入文件")
        if is_new:
            self.source_entry.grid_remove()
            self.browse_button.grid_remove()
            self.project_entry.grid()
        else:
            self.project_entry.grid_remove()
            self.source_entry.grid()
            self.browse_button.grid()
        entry_state = "disabled" if self.running else "normal"
        for control in (self.source_entry, self.browse_button, self.project_entry):
            control.configure(state=entry_state)
        uses_task = self.mode.get() in (DESIGN, NEW)
        self.task.configure(state=entry_state if uses_task else "disabled")
        if self.mode.get() == DESIGN:
            self.layout_only_check.grid()
            self.layout_only_check.configure(state=entry_state)
        else:
            self.layout_only_check.grid_remove()
        for control in (self.width_entry, self.height_entry):
            control.configure(state="disabled" if self.schematic_only.get() else entry_state)

    def choose_source(self):
        selected = filedialog.askopenfilename(
            parent=self.window, title="选择 KiCad 工程或原理图",
            filetypes=[("KiCad 工程和原理图", ("*.kicad_pro", "*.kicad_sch"))],
        )
        if selected:
            self.source.set(selected)

    def append_log(self, text: str):
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def start(self):
        mode = self.mode.get()
        task = self.task.get("1.0", "end-1c").strip() if mode in (DESIGN, NEW) else None
        schematic_only = self.schematic_only.get()
        try:
            if task == "":
                raise ValueError("请输入设计需求。")
            source = None
            if mode == NEW:
                project = self.project.get().strip()
                if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,47}", project):
                    raise ValueError("工程名称须以字母开头，最多 48 个字母、数字、下划线或连字符。")
            else:
                source = Path(self.source.get().strip()).expanduser().resolve()
                if source.suffix.lower() not in (".kicad_sch", ".kicad_pro") or not source.is_file():
                    raise ValueError("请选择已保存的 .kicad_pro 或 .kicad_sch 文件。")
                project = source.stem
            rules = BoardRules() if schematic_only else BoardRules(width=self.width.get(), height=self.height.get())
            output = self.workspace / default_run_output(project)
            output.mkdir(parents=True, exist_ok=False)
        except (OSError, ValueError) as error:
            messagebox.showerror("无法启动工作流", str(error), parent=self.window)
            return

        self.output = output
        self.running = True
        self.status.set("正在启动工作流…")
        self.project_button.configure(state="disabled")
        self.folder_button.configure(state="normal")
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")
        self.append_log(f"输出目录  {output}")
        self.progress_bar.start()
        for control, _state in self.controls:
            control.configure(state="disabled")
        self.update_form()
        inputs = RunInputs(
            project=project, output=output, schematic=source, task=task,
            review=mode == REVIEW, schematic_only=schematic_only, rules=rules, agent_config=self.config,
            layout_only=mode == DESIGN and self.layout_only.get(),
            executable=self.executable,
            review_progress=lambda message: self.events.put(("progress", message)),
            stage_progress=lambda stage: self.events.put(("progress", STAGES.get(stage, stage))),
        )
        Thread(target=self.run_workflow, args=(inputs,), daemon=True).start()
        self.window.after(100, self.poll)

    def run_workflow(self, inputs: RunInputs):
        try:
            result = build_workflow().invoke({"inputs": inputs})
        except Exception as error:
            self.events.put(("done", f"工作流错误  {error}"))
            return
        status = result["status"]
        if status == "passed":
            message = "工作流通过。"
        else:
            stage = result.get("failed_stage", "")
            title = "验证未通过" if status == "failed" else "工作流错误"
            message = f"{title}  {STAGES.get(stage, stage)}  {result.get('reason', '')}"
        self.events.put(("done", message))

    def poll(self):
        while True:
            try:
                kind, text = self.events.get_nowait()
            except Empty:
                self.window.after(100, self.poll)
                return
            self.status.set(text)
            self.append_log(text)
            if kind == "done":
                self.running = False
                self.progress_bar.stop()
                for control, state in self.controls:
                    control.configure(state=state)
                self.update_form()
                if self.result_project() is not None:
                    self.project_button.configure(state="normal")
                return

    def result_project(self) -> Path | None:
        if self.output:
            return next(self.output.glob("*.kicad_pro"), None)
        return None

    def open_project(self):
        project = self.result_project()
        if project is None:
            return
        try:
            executable, _ = find_tools(self.executable, None)
            manager = executable.with_name("kicad.exe" if os.name == "nt" else "kicad")
            if manager.is_file():
                subprocess.Popen([str(manager), str(project)], cwd=project.parent)
                return
        except (OSError, DesignError):
            pass
        self.open_path(project)

    def open_config(self):
        if os.name == "nt":
            try:
                subprocess.Popen(["notepad.exe", str(self.config)])
            except OSError as error:
                messagebox.showerror("无法打开后端配置", str(error), parent=self.window)
        else:
            self.open_path(self.config)

    def open_path(self, path: Path | None):
        if path is None:
            return
        try:
            if os.name == "nt":
                os.startfile(path)
            else:
                opener = "open" if sys.platform == "darwin" else "xdg-open"
                subprocess.Popen([opener, str(path)])
        except OSError as error:
            messagebox.showerror("无法打开文件", str(error), parent=self.window)

    def close(self):
        if self.running:
            self.window.iconify()
        else:
            self.window.destroy()


def main() -> int:
    parser = argparse.ArgumentParser(description="EDA Agent for KiCad 10")
    parser.add_argument("--workspace", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--register", type=Path, metavar="PLUGINS_DIR")
    parser.add_argument("--kicad-cli", type=Path, help="KiCad CLI executable to use for workflow runs")
    parser.add_argument("--board", type=Path, help="current board passed by the KiCad action plugin")
    args = parser.parse_args()
    workspace = args.workspace.resolve()
    executable = args.kicad_cli.resolve() if args.kicad_cli is not None else None
    os.chdir(workspace)
    if args.register is not None:
        print(register_plugin(args.register.resolve(), workspace, executable))
        return 0

    if args.board is None:
        source, message = current_source()
    else:
        source = project_source(args.board.parent, args.board.stem, args.board.name)
        message = "" if source else "当前 PCB 没有关联到可读取的工程，请手动选择文件。"
    os.environ.pop("KICAD_API_SOCKET", None)
    os.environ.pop("KICAD_API_TOKEN", None)
    window = tk.Tk()
    WorkflowWindow(window, workspace, source, message, executable)
    window.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
