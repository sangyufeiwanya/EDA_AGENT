"""Local web interface for running and inspecting EDA Agent jobs."""

from __future__ import annotations

import json
import math
import mimetypes
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import traceback
import webbrowser
from concurrent.futures import CancelledError
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from time import monotonic
from typing import Any, Callable
from urllib.parse import parse_qs, quote, urlsplit

from pydantic import ValidationError

from . import i2c_address_revision, reference_power, reference_power_application, reference_power_revision, resistor_order_values, reviewed_led_repair
from . import resistor_order_revision as resistor_order_revision_module
from .agent_backends import read_config
from .agent_stream import redact_log
from .assembly import bind_accessory
from .design_revision import bind_revision
from .rail_revision import bind_rail_revision
from .materials import pin_signature
from .run_runtime import RunInterrupted, RunRuntime, current_batch_stop
from .schematic_ai import PartEvidence
from .schematic_blocks import BlockPlan, acquisition_findings
from .schematic_replay import legacy_blocks
from .sourcing import bind_confirmation, bind_substitution
from .spec import BoardRules, DesignError, Point
from .material_usage import bind_usage
from .strap_repair import StrapRepair, bind_repair
from .web_schematic import read_saved_schematic
from .web_store import RunStore, history_owner
from .workflow import RunInputs, State, build_handoff, build_workflow, default_run_output, is_blank_project, next_output_path
from .workflow_checkpoints import CHECKPOINT_VERSION, capture_state, restore_state

PROJECT_NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{0,47}")
TERMINAL_STATUSES = {"passed", "failed", "error", "needs_human_review"}
ACTIVE_STATUSES = {"queued", "running", "pausing", "paused"}
MAX_BODY = 2 * 1024 * 1024
MAX_SUMMARY = 8 * 1024 * 1024
MAX_EVENTS = 600
STAGE_LABELS = {
    "prepare_project": "预检与目录初始化",
    "load_schematic": "载入 KiCad 工程",
    "plan_schematic_blocks": "确定原理图功能块",
    "resolve_block_materials": "核验当前功能块物料",
    "draw_function_block": "绘制并保存当前功能块",
    "repair_block_interface": "修正功能块之间的接口",
    "edit_schematic_with_ai": "绘制与修订原理图",
    "review_schematic": "逐页审核",
    "verify_schematic": "ERC 与网表核对",
    "preview_schematic": "渲染与视觉复核",
    "gate_schematic": "等待确认原理图",
    "place_board": "封装布局",
    "route_board": "双层布线",
    "verify_board": "DRC 与一致性检查",
    "gate_board": "等待确认 PCB",
    "summarize": "汇总结果",
}
BLOCK_PHASES = {"resolve_block_materials": "materials", "draw_function_block": "drawing",
                "repair_block_interface": "interface"}
INLINE_SUFFIXES = {".json", ".md", ".txt", ".log", ".csv", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".pdf",
                   ".kicad_sch", ".kicad_pro", ".kicad_dru", ".kicad_pcb", ".toml", ".yaml", ".yml"}


@dataclass(frozen=True)
class RunRequest:
    project: str
    mode: str
    output: Path
    schematic: Path | None
    task: str | None
    schematic_only: bool
    layout_only: bool
    review: bool
    rules: BoardRules
    placements: dict[str, tuple[Point, int]] = field(default_factory=dict)
    executable: Path | None = None
    library_root: Path | None = None
    agent_config: Path | None = None
    model: str | None = None
    autonomy: int = 2

    def record(self) -> dict:
        values = asdict(self)
        values["rules"] = self.rules.model_dump(mode="json")
        return {key: str(value) if isinstance(value, Path) else value for key, value in values.items()}

    @classmethod
    def from_record(cls, values: dict) -> RunRequest:
        values = dict(values)
        for key in ("output", "schematic", "executable", "library_root", "agent_config"):
            if values.get(key):
                values[key] = Path(values[key])
        values["rules"] = BoardRules.model_validate(values["rules"])
        values["placements"] = {ref: (tuple(point), angle) for ref, (point, angle) in values["placements"].items()}
        return cls(**{key: value for key, value in values.items() if key in cls.__dataclass_fields__})

    def to_inputs(self, review_progress: Callable[[str], None],
                  stage_progress: Callable[[str], None]) -> RunInputs:
        return RunInputs(project=self.project, output=self.output, schematic=self.schematic, task=self.task,
                         schematic_only=self.schematic_only, layout_only=self.layout_only, rules=self.rules,
                         placement_overrides=self.placements, executable=self.executable,
                         library_root=self.library_root, model=self.model, agent_config=self.agent_config,
                         review=self.review, autonomy=self.autonomy,
                         review_progress=review_progress, stage_progress=stage_progress)


def _text(payload: dict, key: str) -> str:
    value = payload.get(key)
    return value.strip() if isinstance(value, str) else ""


def _optional_path(payload: dict, key: str, *, kind: str, label: str) -> Path | None:
    raw = _text(payload, key)
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    path = path.resolve()
    if kind == "file" and not path.is_file():
        raise DesignError(f"{label}不存在：{path}")
    if kind == "dir" and not path.is_dir():
        raise DesignError(f"{label}不存在：{path}")
    return path


def _windows_retry_budget(path: Path) -> bool:
    # Win32 subprocess cwd has a separate bound from Python filesystem APIs.
    # Leave headroom for temporary tool directories and UTF-16 surrogate pairs.
    return os.name != "nt" or len(str(path).encode("utf-16-le")) // 2 <= 220


def _retry_output(previous: Path, output: str | Path | None, *, lineage_root: Path | None = None,
                  parent_id: str = "") -> Path:
    """Keep explicit outputs within the current project or its verified lineage root."""
    default = Path(next_output_path(previous, "retry")) if output is None else None
    if default is not None and _windows_retry_budget(default):
        return default
    if output is None:
        if lineage_root is None:
            raise DesignError("续跑路径过长且原始任务目录不可验证，请在较短项目路径重试")
        base = f"r-{parent_id[:8]}" if re.fullmatch(r"[a-f0-9]{12}", parent_id) else "r"
        path = lineage_root / base
        i = 1
        while path.exists() or path.is_symlink() or path.is_junction():
            i += 1
            path = lineage_root / f"{base}-{i}"
    else:
        if not isinstance(output, (str, Path)):
            raise DesignError("重试输出目录必须是路径字符串")
        path = Path(output)
        if path.parent == Path("."):
            path = previous / path.name
    owners = {previous}
    if lineage_root is not None:
        owners.add(lineage_root)
    if (not re.fullmatch(r"[\w-][\w.-]{0,79}", path.name) or path.name.endswith(".")
            or path.is_reserved() or path.parent not in owners):
        raise DesignError("续跑输出须为当前工程或经验证的最初工程下的新一级子目录")
    if not _windows_retry_budget(path):
        raise DesignError("Windows 续跑路径过长；请使用原始工程下的短目录名，或将工程放到更短的位置")
    try:
        root = path.parent.resolve(strict=True)
        target = root / path.name
        if not root.is_dir() or root != path.parent or target.is_symlink() or target.is_junction() or target.exists():
            raise DesignError("重试输出目录已存在或原工程路径已改变")
    except (ValueError, OSError, RuntimeError) as error:
        raise DesignError("重试输出目录无效或不可访问") from error
    return target


def parse_run_request(payload: Any) -> RunRequest:
    if not isinstance(payload, dict):
        raise DesignError("请求必须是 JSON 对象")
    mode = _text(payload, "mode") or "new"
    if mode not in {"new", "edit", "verify"}:
        raise DesignError("mode 必须是 new、edit 或 verify")
    source = _optional_path(payload, "source", kind="file", label="源工程")
    if mode == "new":
        project = _text(payload, "project")
        if not PROJECT_NAME.fullmatch(project):
            raise DesignError("工程名称需以字母开头，只能包含字母、数字、- 和 _，最长 48 个字符")
        if source is not None:
            raise DesignError("新建工程不需要源原理图")
        task = _text(payload, "task")
        if not task:
            raise DesignError("新建工程需要填写设计任务")
    else:
        if source is None:
            raise DesignError("修改或验证工程需要选择源 .kicad_sch 或 .kicad_pro")
        if source.suffix.casefold() not in {".kicad_sch", ".kicad_pro"}:
            raise DesignError("源文件必须是 .kicad_sch 或 .kicad_pro")
        project = source.stem
        task = _text(payload, "task") if mode == "edit" else ""
        if mode == "edit" and not task:
            raise DesignError("修改工程需要填写设计任务")
    if len(task) > 20000:
        raise DesignError("设计任务过长，请精简到 20000 字符以内")
    task_value = task or None

    try:
        autonomy = int(payload.get("autonomy", 2))
    except (TypeError, ValueError) as error:
        raise DesignError("autonomy 必须是 1、2 或 3") from error
    if autonomy not in {1, 2, 3}:
        raise DesignError("autonomy 必须是 1、2 或 3")

    layout_only = bool(payload.get("layout_only"))
    if layout_only and mode != "edit":
        raise DesignError("仅调整版面需要在修改模式并填写设计任务")
    schematic_only = bool(payload.get("schematic_only"))
    review = mode == "verify" and bool(payload.get("review"))

    output_raw = _text(payload, "output")
    output = Path(output_raw).expanduser() if output_raw else default_run_output(project)
    if not output.is_absolute():
        output = Path.cwd() / output
    output = output.resolve()
    if output.exists() and not output.is_dir():
        raise DesignError(f"输出路径不是目录：{output}")

    raw_rules = payload.get("rules") or {}
    if not isinstance(raw_rules, dict):
        raise DesignError("rules 必须是对象")
    values: dict[str, float] = {}
    for name in BoardRules.model_fields:
        if name in raw_rules and raw_rules[name] not in (None, ""):
            try:
                values[name] = float(raw_rules[name])
            except (TypeError, ValueError) as error:
                raise DesignError(f"板规 {name} 必须是数字") from error
    try:
        rules = BoardRules(**values)
    except ValidationError as error:
        details = "；".join(f"{'.'.join(map(str, item['loc']))} {item['msg']}"
                           for item in error.errors(include_input=False, include_url=False))
        raise DesignError(f"板规无效：{details}") from error

    raw_places = payload.get("placements") or []
    if not isinstance(raw_places, list):
        raise DesignError("placements 必须是数组")
    placements: dict[str, tuple[Point, int]] = {}
    for item in raw_places:
        if not isinstance(item, dict) or not str(item.get("ref", "")).strip():
            continue
        ref = str(item["ref"]).strip()
        try:
            x, y = float(item["x"]), float(item["y"])
            angle = int(float(item.get("angle", 0)))
        except (KeyError, TypeError, ValueError) as error:
            raise DesignError(f"{ref}: 坐标或角度无效") from error
        if ref in placements or not all(map(math.isfinite, (x, y))) or angle not in {0, 90, 180, 270}:
            raise DesignError(f"{ref}: 位置重复或角度不是 0/90/180/270")
        placements[ref] = ((x, y), angle)
    if schematic_only and placements:
        raise DesignError("仅原理图交付时不能指定封装位置")

    return RunRequest(
        project=project, mode=mode, output=output, schematic=source, task=task_value,
        schematic_only=schematic_only, layout_only=layout_only, review=review, rules=rules,
        placements=placements,
        executable=_optional_path(payload, "kicad_cli", kind="file", label="KiCad CLI"),
        library_root=_optional_path(payload, "library_root", kind="dir", label="KiCad 库目录"),
        agent_config=_optional_path(payload, "agent_config", kind="file", label="后端配置文件"),
        model=_text(payload, "model") or None, autonomy=autonomy,
    )


def handoff_from_summary(summary: dict, output: Path) -> dict | None:
    """Derive guidance for runs whose summary.json predates the handoff field."""
    status = summary.get("status")
    if status not in {"failed", "error", "needs_human_review"}:
        return None
    request = summary.get("request")
    if not isinstance(request, dict):
        request = {}
    autonomy = request.get("autonomy") or summary.get("autonomy") or 2
    if autonomy == 3:
        return None
    inputs = RunInputs(project=summary.get("design") or output.name, output=output,
                       task=request.get("task"), autonomy=autonomy,
                       schematic_only=bool(summary.get("schematic_only")),
                       layout_only=bool(summary.get("layout_only")))
    state = {
        "inputs": inputs, "status": status, "failed_stage": summary.get("failed_stage"),
        "artifacts": summary.get("artifacts") or {}, "attempts": summary.get("routing_attempts") or [],
        "erc": summary.get("erc"),
    }
    try:
        return build_handoff(state)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


class Job:
    def __init__(self, request: RunRequest | None, *, output: Path | None = None, external: bool = False,
                 store: RunStore | None = None):
        self.id = secrets.token_hex(6)
        self.request = request
        self.store = store
        self.output = (request.output if request else output) or Path.cwd()
        self.mode = request.mode if request else "open"
        self.project = request.project if request else self.output.name
        self.source = str(request.schematic) if request and request.schematic else None
        self.task = request.task if request else None
        self.external = external
        self.created = time.time()
        self.started: float | None = None
        self.finished: float | None = time.time() if external else None
        self.status = "opened" if external else "queued"
        self.stage = "已载入" if external else "排队中"
        self.stage_key = ""
        self.log_stages: list[str] = []
        self.retry_stages: list[str] = []
        self.retry_stage: str | None = None
        self.parent_run: str | None = None
        self.failed_stage: str | None = None
        self.reason: str | None = None
        self.summary: dict | None = None
        self.pending: dict | None = None
        self.decision: dict | None = None
        self.stop_reason: str | None = None
        self.active_ai_attempts = 0
        self.completed = threading.Event()
        if external:
            self.completed.set()
        self.events: list[dict] = []
        self.seq = 0
        self.store_error = ""
        self.lock = threading.RLock()
        self.condition = threading.Condition(self.lock)

    @classmethod
    def from_record(cls, record: dict, store: RunStore) -> Job:
        request = RunRequest.from_record(record["request"]) if record.get("request") else None
        job = cls(request, output=Path(record["output"]), external=record["external"], store=store)
        for key in ("id", "project", "created", "started", "finished", "status", "stage", "stage_key",
                    "log_stages", "retry_stage", "parent_run", "failed_stage", "reason", "summary"):
            setattr(job, key, record[key])
        job.seq = store.last_sequence(job.id)
        job.retry_stages = store.stages(job.id, version=CHECKPOINT_VERSION)
        if job.status in ACTIVE_STATUSES or job.finished is None:
            summary = job.load_summary()
            if summary and summary.get("status") in TERMINAL_STATUSES:
                job.apply_state(summary)
                job.finished = time.time()
                job.add_event(f"恢复已完成的运行 · {job.status}")
            else:
                job.interrupt("Web 服务已重启，运行中断")
            job.persist()
        job.completed.set()
        return job

    def persist(self) -> None:
        if self.store:
            with self.lock:
                record = {key: getattr(self, key) for key in
                          ("id", "project", "external", "created", "started", "finished", "status", "stage",
                           "stage_key", "log_stages", "retry_stage", "parent_run", "failed_stage",
                           "reason", "summary")}
                try:
                    self.store.save({**record, "output": str(self.output),
                                     "request": self.request.record() if self.request else None})
                except sqlite3.OperationalError as error:
                    self._report_store_error(error)

    def _report_store_error(self, error: Exception) -> None:
        message = f"{type(error).__name__}: {error}"
        if message != self.store_error:
            self.store_error = message
            print(f"EDA Agent: 运行历史暂时无法写入，工作流继续：{message}", file=sys.stderr, flush=True)

    def add_event(self, message: str, *, kind: str = "progress", detail: str | None = None) -> None:
        text = " ".join(redact_log(str(message)).split())
        if not text:
            return
        if len(text) > 2000:
            text = text[:2000] + "…"
        if detail:
            detail = redact_log(detail)
            if len(detail) > 16000:
                detail = detail[:16000] + "\n…（其余内容见后端日志）"
        with self.lock:
            self.seq += 1
            event = {"seq": self.seq, "time": time.strftime("%H:%M:%S"), "message": text,
                     "stage": self.stage_key, "kind": kind}
            if detail:
                event["detail"] = detail
            if self.store:
                try:
                    self.store.add_event(self.id, event)
                    return
                except sqlite3.OperationalError as error:
                    # Losing run history must not abort hours of design work.
                    self._report_store_error(error)
            self.events.append(event)
            if len(self.events) > MAX_EVENTS:
                del self.events[:len(self.events) - MAX_EVENTS]

    def log_detail(self, kind: str, message: str, detail: str | None) -> None:
        self.add_event(message, kind=kind, detail=detail)

    def set_stage(self, name: str) -> None:
        with self.lock:
            self.stage_key = name
            self.stage = STAGE_LABELS.get(name, name)
            if name not in self.log_stages:
                self.log_stages.append(name)
            self.persist()
            self.add_event(f"阶段：{self.stage}")

    def enter_stage(self, name: str, state: State) -> None:
        self.set_stage(name)
        if self.store:
            try:
                self.store.capture(self.id, name, capture_state(state), self.output)
            except (sqlite3.OperationalError, OSError) as error:
                self._report_store_error(error)
                self.add_event("阶段检查点保存失败，继续运行", detail=f"{type(error).__name__}: {error}")
            else:
                with self.lock:
                    if name not in self.retry_stages:
                        self.retry_stages.append(name)
        self.wait_if_paused()

    def pause(self) -> None:
        with self.condition:
            if self.status not in {"queued", "running"}:
                raise DesignError("当前运行无法暂停")
            self.status = "paused" if self.pending else "pausing"
            self.persist()
            self.add_event("运行已暂停" if self.pending else "已请求暂停，等待当前工具或阶段到达暂停点")
            self.condition.notify_all()

    def resume(self) -> None:
        with self.condition:
            if self.status not in {"pausing", "paused"}:
                raise DesignError("当前运行没有暂停")
            self.status = "running"
            self.persist()
            self.add_event("继续运行")
            self.condition.notify_all()

    def interruption_requested(self) -> bool:
        with self.lock:
            return self.status in {"pausing", "paused"} or self.stop_reason is not None

    def wait_if_paused(self) -> None:
        batch_stop = current_batch_stop.get()
        with self.condition:
            while self.status in {"pausing", "paused"} and self.stop_reason is None:
                if batch_stop is not None and batch_stop.is_set():
                    raise CancelledError()
                if self.status == "pausing" and not self.active_ai_attempts:
                    self.status = "paused"
                    self.persist()
                    self.add_event("运行已暂停")
                self.condition.wait(0.2 if batch_stop is not None else None)
            if self.stop_reason is not None:
                raise RunInterrupted(self.stop_reason)

    @contextmanager
    def track_ai_attempt(self):
        with self.condition:
            self.wait_if_paused()
            self.active_ai_attempts += 1
        try:
            yield
        finally:
            with self.condition:
                self.active_ai_attempts -= 1
                if not self.active_ai_attempts:
                    self.condition.notify_all()

    def request_stop(self, reason: str) -> None:
        with self.condition:
            self.stop_reason = reason
            self.condition.notify_all()

    def recovery_stage(self) -> str | None:
        with self.lock:
            if self.status in {"failed", "needs_human_review"}:
                return self.failed_stage if (self.failed_stage in BLOCK_PHASES
                                             and self.failed_stage in self.retry_stages) else None
            if self.status == "error":
                return self.failed_stage if self.failed_stage in self.retry_stages else None
            if self.stage_key in self.retry_stages:
                return self.stage_key
            return self.retry_stages[-1] if self.retry_stages else None

    def interrupt(self, reason: str) -> None:
        with self.lock:
            self.status, self.reason = "interrupted", reason
            self.failed_stage = self.stage_key or None
            self.finished = time.time()
            self.add_event(reason)

    def apply_state(self, state: dict) -> None:
        with self.lock:
            if state.get("status"):
                self.status = state["status"]
            self.failed_stage = state.get("failed_stage") or self.failed_stage
            self.reason = state.get("reason") or self.reason

    def fail(self, message: str) -> None:
        with self.lock:
            self.status = "error"
            self.reason = message
            self.failed_stage = self.stage_key or self.failed_stage
        self.add_event(f"运行失败：{message}")

    def wait_for_approval(self, payload: dict) -> dict:
        with self.condition:
            self.pending = payload
            self.decision = None
            self.add_event(f"等待人工确认：{payload.get('title') or payload.get('stage', '')}")
            self.wait_if_paused()
            while self.decision is None:
                self.condition.wait()
                self.wait_if_paused()
            decision = self.decision
            self.pending = None
            self.decision = None
        if decision.get("cancel"):
            self.add_event("人工取消运行")
        else:
            self.add_event("人工确认：通过" if decision.get("approved") else "人工确认：打回重做")
        return decision

    def resolve(self, approved: bool, feedback: str, cancel: bool = False) -> dict:
        with self.condition:
            if self.pending is None:
                raise DesignError("当前运行没有等待人工确认")
            if self.interruption_requested():
                raise DesignError("请先继续运行，再提交确认")
            self.decision = {"approved": approved, "feedback": feedback, "cancel": cancel}
            payload = dict(self.pending)
            self.pending = None
            self.condition.notify_all()
        return payload

    def load_summary(self) -> dict | None:
        path = self.output / "summary.json"
        try:
            stat = path.stat()
            if stat.st_size > MAX_SUMMARY or not path.is_file():
                return self.summary
            if not self.external and self.started and stat.st_mtime < self.started:
                return self.summary
            summary = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, UnicodeError):
            return self.summary
        if not isinstance(summary, dict):
            return self.summary
        if "handoff" not in summary:
            summary["handoff"] = handoff_from_summary(summary, self.output)
        with self.lock:
            self.summary = summary
        return summary

    def snapshot(self, *, since: int = 0, events: bool = True, include_summary: bool = True) -> dict:
        if self.summary is None and self.status in TERMINAL_STATUSES:
            self.load_summary()  # close the window between the final status and summary.json
        with self.lock:
            summary = self.summary
            autonomy = self.request.autonomy if self.request else (summary or {}).get("autonomy")
            payload = {
                "id": self.id, "status": self.status, "stage": self.stage, "mode": self.mode,
                "project": self.project, "source": self.source, "task": self.task,
                "output": str(self.output), "created": self.created, "started": self.started,
                "finished": self.finished, "reason": self.reason, "failed_stage": self.failed_stage,
                "external": self.external, "summary": summary if include_summary else None, "event_seq": self.seq,
                "pending": self.pending, "autonomy": autonomy,
                "stage_key": self.stage_key, "log_stages": list(self.log_stages),
                "retry_stages": list(self.retry_stages), "parent_run": self.parent_run,
                "retry_stage": self.retry_stage, "resume_stage": self.recovery_stage(),
            }
            if events:
                if self.store:
                    rows, more = self.store.events(self.id, since, progress=True, limit=MAX_EVENTS)
                else:
                    rows = [item for item in self.events if item["seq"] > since and item["kind"] == "progress"]
                    more = False
                payload.update(events=rows, more_events=more, event_seq=rows[-1]["seq"] if more else self.seq)
        return payload

    def detailed_events(self, since: int, stage: str | None) -> dict:
        with self.lock:
            rows, more = self.store.events(self.id, since, stage=stage)
            return {"events": rows, "more": more, "event_seq": rows[-1]["seq"] if more else self.seq}

    def saved_schematic(self):
        artifact = (self.summary or {}).get("artifacts", {}).get("schematic")
        return read_saved_schematic(self.output, self.project, artifact or f"{self.project}.kicad_sch")

    def schematic_progress(self) -> dict:
        try:
            return self.saved_schematic().progress()
        except FileNotFoundError:
            return {"pages": []}
        except (DesignError, OSError, ValueError, KeyError, TypeError) as error:
            return {"pages": [], "error": str(error)}


def run_workflow_job(job: Job, inputs: RunInputs) -> None:
    runtime = RunRuntime(job.enter_stage, job.wait_if_paused, job.interruption_requested, job.log_detail,
                         track_ai_attempt=job.track_ai_attempt)
    inputs = replace(inputs, runtime=runtime, stage_progress=None)
    if inputs.autonomy == 1:
        inputs = replace(inputs, approval=job.wait_for_approval)
    job.add_event(f"输出目录：{inputs.output}")
    if inputs.schematic:
        job.add_event(f"源工程：{inputs.schematic}")
    job.wait_if_paused()
    state: State = {"inputs": inputs}
    stage = job.retry_stage or "prepare_project"
    if job.retry_stage:
        state = restore_state(job.store.restore(job.id, stage, inputs.output), inputs)
        if ((phase := BLOCK_PHASES.get(stage)) and state.get("status") in {"failed", "needs_human_review"}
                and state.get("failed_stage") == stage):
            record = state["block_records"][state["block_queue"][0]]
            used = record.get(f"{phase}_attempt", 0)
            # A manual retry starts a new allowance only for this failed block phase.
            # Keep attempt IDs, saved evidence and rejected candidates from the checkpoint.
            record[f"{phase}_revision_start"] = used
            job.add_event(f"手动重试 · {state['block_queue'][0]} · {STAGE_LABELS[stage]}："
                          f"本次 0/{state['max_schematic_rounds']} 轮，历史累计 {used} 次")
            for key in ("status", "failed_stage", "reason", "handoff"):
                state.pop(key, None)
            if inputs.task and state.get("block_plan"):
                plan = BlockPlan.model_validate(state["block_plan"])
                if acquisition_findings(inputs.task, plan):
                    stage = "plan_schematic_blocks"
                    job.add_event("数据手册核对发现 ADC 架构不支持并行采样，将保留已保存图页并修订后续功能块")
        elif stage == "review_schematic" and (state.get("pending_address_revision") or state.get("pending_power_topology_revision")
                                               or state.get("pending_power_application_revision")
                                               or state.get("pending_resistor_order_revision")):
            for key in ("status", "failed_stage", "reason", "handoff"):
                state.pop(key, None)
        elif stage == state.get("failed_stage") == "plan_schematic_blocks":
            for key in ("status", "failed_stage", "reason", "handoff"):
                state.pop(key, None)
            state["planning_attempt"] = 0
        if (stage == "edit_schematic_with_ai" and inputs.task and not inputs.layout_only
                and is_blank_project(state)):
            parts = state["materials"].parts
            for code, part in list(parts.items()):
                if not pin_signature(part.symbol):
                    del parts[code]
            evidence = {}
            for code, data in state.get("schematic_design", {}).get("materials", {}).items():
                if (part := parts.get(code)) is None:
                    continue
                try:
                    checked = PartEvidence.model_validate(data)
                except ValidationError:
                    continue
                if checked.lcsc_part == code and part.matches_mpn(checked.mpn):
                    evidence[code] = checked.model_copy(update={"mpn": part.mpn}).model_dump(mode="json")
            state["schematic_design"] = {"materials": evidence}
            stage = "plan_schematic_blocks"
        if stage in {"verify_schematic", "preview_schematic", "gate_schematic"} and legacy_blocks(state):
            stage = "review_schematic"
            job.add_event("旧图页需要重新核对引脚和实际网表，将保留草稿并从逐页审核继续")
        job.add_event(f"从阶段重试 · {STAGE_LABELS[stage]}")
    workflow = build_workflow(stage)
    state = workflow.invoke(state)
    job.apply_state(state)
    job.add_event(f"运行结束：{job.status}")


def bind_drawing_feedback(saved: dict, *, proposal: dict) -> None:
    if not isinstance(proposal, dict) or set(proposal) != {"block", "attempt", "notes"}:
        raise DesignError("绘图复核意见须指定功能块、失败回合和意见")
    block, attempt, notes = (proposal[k] for k in ("block", "attempt", "notes"))
    if (not isinstance(block, str) or type(attempt) is not int or attempt < 1
            or not isinstance(notes, str) or not notes.strip() or len(notes) > 2400):
        raise DesignError("绘图复核意见参数无效")
    queue = saved.get("block_queue") or []
    record = saved.get("block_records", {}).get(block, {})
    if (saved.get("status") != "failed" or saved.get("failed_stage") != "draw_function_block"
            or not queue or queue[0] != block or record.get("drawing_attempt") != attempt):
        raise DesignError("绘图复核意见与失败检查点不匹配")
    record["retry_drawing_feedback"] = {"attempt": attempt, "notes": notes.strip()}


class JobManager:
    def __init__(self, runner: Callable[[Job, RunInputs], None] | None = None, *, history_path: Path | None = None):
        self._jobs: dict[str, Job] = {}
        self._order: list[str] = []
        self._lock = threading.RLock()
        self._active: str | None = None
        self._runner = runner or run_workflow_job
        self.store = RunStore(history_path)
        for record in self.store.load():
            job = Job.from_record(record, self.store)
            self._jobs[job.id] = job
            self._order.append(job.id)

    def start(self, request: RunRequest) -> Job:
        with self._lock:
            if self._active is not None:
                raise DesignError("已有任务正在运行，请等待其结束")
            job = Job(request, store=self.store)
            job.persist()
            self._launch(job)
        return job

    def _launch(self, job: Job, predecessor: Job | None = None) -> None:
        self._jobs[job.id] = job
        self._order.insert(0, job.id)
        self._active = job.id
        threading.Thread(target=self._execute, args=(job, predecessor), daemon=True).start()

    def _execute(self, job: Job, predecessor: Job | None) -> None:
        try:
            if predecessor is not None:
                predecessor.completed.wait()
            with job.lock:
                job.started = time.time()
                if job.status == "queued":
                    job.status = "running"
                job.persist()
            inputs = job.request.to_inputs(job.add_event, job.set_stage)
            self._runner(job, inputs)
        except RunInterrupted as error:
            job.interrupt(str(error))
        except Exception as error:  # the workflow should not leak, but keep the server alive
            job.fail(f"{type(error).__name__}: {error}")
            job.add_event("异常调用栈", kind="diagnostic", detail=traceback.format_exc(limit=6))
        finally:
            try:
                if job.status != "interrupted":
                    job.load_summary()
                with job.lock:
                    job.finished = job.finished or time.time()
                    job.pending = None
                    if job.status in ACTIVE_STATUSES:
                        job.status = "error"
                        job.reason = job.reason or "工作流未返回最终状态"
                    job.persist()
            finally:
                with self._lock:
                    if self._active == job.id:
                        self._active = None
                job.completed.set()

    def control(self, job_id: str, action: str) -> Job:
        with self._lock:
            job = self.get(job_id)
            if action == "resume" and job.status in {"interrupted", "error", "failed", "needs_human_review"}:
                stage = job.recovery_stage()
                if stage is None:
                    raise DesignError("该运行没有可继续的阶段检查点")
                return self.retry(job_id, stage)
            if self._active != job_id:
                raise DesignError("该运行已经结束")
            if action == "pause":
                job.pause()
            elif action == "resume":
                job.resume()
            else:
                raise DesignError("action 必须是 pause 或 resume")
            return job

    def _retry_lineage_root(self, previous: Job) -> Path | None:
        """Walk recorded lineage, rejecting broken, cyclic, unrelated and aliased history."""
        active = previous
        seen = {active.id}
        try:
            if active.output.resolve(strict=True) != active.output or not active.output.is_dir():
                return None
            while active.parent_run is not None:
                parent = self._jobs.get(active.parent_run)
                if (parent is None or parent.id in seen or not parent.request
                        or parent.request.project != previous.request.project
                        or parent.output.resolve(strict=True) != parent.output or not parent.output.is_dir()):
                    return None
                if not active.output.is_relative_to(parent.output):
                    # Legacy default retries are siblings with a constrained name.
                    stem = re.sub(r"(?:-retry(?:-\d+)?)+$", "", parent.output.name) or parent.output.name
                    sibling = (active.output.parent == parent.output.parent and
                               re.fullmatch(re.escape(stem) + r"-retry(?:-\d+)?", active.output.name))
                    # A prior compact retry can belong directly to an older recorded ancestor.
                    ancestor, visited = parent, set(seen)
                    compact = False
                    while ancestor.parent_run and ancestor.id not in visited:
                        visited.add(ancestor.id)
                        ancestor = self._jobs.get(ancestor.parent_run)
                        if ancestor is None or not ancestor.request or ancestor.request.project != previous.request.project:
                            break
                        if active.output.parent == ancestor.output and active.output != ancestor.output:
                            compact = True
                            break
                    if not sibling and not compact:
                        return None
                if active.output == parent.output:
                    return None
                seen.add(parent.id)
                active = parent
        except (OSError, ValueError, RuntimeError):
            return None
        return active.output

    def retry(self, job_id: str, stage: str, *, agent_config: Path | None = None,
              output: str | Path | None = None, material_substitution: dict | None = None,
              material_confirmation: dict | None = None, material_accessory: dict | None = None,
              strap_repair: dict | None = None, material_usage: dict | None = None,
              design_revision: dict | None = None, rail_revision: dict | None = None,
              drawing_feedback: dict | None = None, reviewed_symbol_revision: dict | None = None,
              address_revision: dict | None = None,
              power_topology_revision: dict | None = None,
              power_application_revision: dict | None = None,
              resistor_order_revision: dict | None = None) -> Job:
        with self._lock:
            previous = self.get(job_id)
            if self._active not in {None, job_id}:
                raise DesignError("已有其他任务正在运行")
            active = self._active == job_id
            if active and previous.status != "paused":
                raise DesignError("请在运行到达暂停点后重试阶段")
            if not previous.request or stage not in previous.retry_stages:
                raise DesignError("该阶段没有可用的检查点")
            request = replace(previous.request, output=_retry_output(previous.output, output,
                              lineage_root=self._retry_lineage_root(previous), parent_id=previous.id))
            options = (material_substitution, material_confirmation, material_accessory, strap_repair,
                       material_usage, design_revision, rail_revision, drawing_feedback, reviewed_symbol_revision, address_revision,
                       power_topology_revision, power_application_revision, resistor_order_revision)
            if sum(item is not None for item in options) > 1:
                raise DesignError("换型、补证、附件、固定模式修复、双页修订和负轨修订只能提交一项")
            prepare = None
            if material_substitution is not None:
                prepare = partial(bind_substitution, proposal=material_substitution, task=request.task or "")
            elif material_confirmation is not None:
                prepare = partial(bind_confirmation, proposal=material_confirmation, task=request.task or "")
            elif material_accessory is not None:
                prepare = partial(bind_accessory, proposal=material_accessory, task=request.task or "")
            elif material_usage is not None:
                prepare = partial(bind_usage, proposal=material_usage, task=request.task or "")
            if prepare is not None and not (
                    stage == previous.failed_stage == "resolve_block_materials" and previous.status == "failed"
                    and request.mode == "new" and request.autonomy == 3 and "summarize" in previous.retry_stages):
                raise DesignError("仅支持自主度 3 新建工程在物料核验失败后补充证据或指定换型")
            required_file = None
            if design_revision is not None or rail_revision is not None:
                if not (stage == previous.failed_stage == "draw_function_block"
                        and previous.status == "needs_human_review" and request.mode == "new"
                        and request.autonomy == 3 and request.schematic_only and agent_config is None
                        and "summarize" in previous.retry_stages):
                    raise DesignError("仅允许在原理图电源设计暂停点使用原配置提交修订")
                prepare = (partial(bind_rail_revision, proposal=rail_revision, task=request.task or "")
                           if rail_revision is not None else partial(bind_revision, proposal=design_revision,
                                                                     task=request.task or ""))
            if strap_repair is not None:
                if not (stage == previous.failed_stage == "draw_function_block" and previous.status == "failed"
                        and request.mode == "new" and request.autonomy == 3 and "summarize" in previous.retry_stages):
                    raise DesignError("仅允许在自主度 3 新建工程的绘制失败检查点恢复固定模式")
                try:
                    proposal = StrapRepair.model_validate(strap_repair)
                except ValidationError as error:
                    raise DesignError("固定模式修复参数无效：" + error.errors(include_input=False)[0]["msg"]) from error
                prepare = partial(bind_repair, proposal=proposal, task=request.task or "")
                required_file = (proposal.source, proposal.sha256)
            if reviewed_symbol_revision is not None:
                if not (stage == previous.failed_stage == "resolve_block_materials" and previous.status == "failed"
                        and request.mode == "new" and request.schematic_only and agent_config is None
                        and "summarize" in previous.retry_stages):
                    raise DesignError("仅允许绑定原失败检查点内已验收的库修订")
                prepare = partial(reviewed_led_repair.bind_revision, proposal=reviewed_symbol_revision)
            if address_revision is not None:
                if not (stage == previous.failed_stage == "review_schematic" and previous.status == "needs_human_review"
                        and request.mode == "new" and request.schematic_only and agent_config is None
                        and "summarize" in previous.retry_stages):
                    raise DesignError("仅允许从原配置和实际地址冲突检查点修订一个器件实例")
                proposal = i2c_address_revision.normalize(address_revision)
                prepare = partial(i2c_address_revision.bind_revision, proposal=proposal)
                required_file = (i2c_address_revision.REPORT, proposal["report_sha256"])
            if power_topology_revision is not None:
                if not (stage == previous.failed_stage == "review_schematic" and previous.status == "needs_human_review"
                        and request.mode == "new" and request.schematic_only and agent_config is None
                        and "summarize" in previous.retry_stages):
                    raise DesignError("仅允许从原配置和实际功率回路停点执行电气回修")
                proposal = reference_power_revision.normalize(power_topology_revision)
                prepare = partial(reference_power_revision.bind_revision, proposal=proposal)
                required_file = (reference_power.REPORT, proposal["report_sha256"])
            if power_application_revision is not None:
                if not (stage == previous.failed_stage == "review_schematic" and previous.status == "needs_human_review"
                        and request.mode == "new" and request.schematic_only and agent_config is None
                        and "summarize" in previous.retry_stages):
                    raise DesignError("仅允许从原配置和已修订功率回路停点执行应用修订")
                proposal = reference_power_application.normalize(power_application_revision)
                prepare = partial(reference_power_application.bind_revision, proposal=proposal)
                required_file = (f"reports/reference-power-revision-{proposal['ref'].lower()}.json", proposal["report_sha256"])
            if resistor_order_revision is not None:
                if not (stage == previous.failed_stage == "review_schematic" and previous.status == "needs_human_review"
                        and request.mode == "new" and request.schematic_only and agent_config is None
                        and "summarize" in previous.retry_stages):
                    raise DesignError("仅允许从原生BOM审核停点替换订货代码")
                proposal = resistor_order_revision_module.normalize(resistor_order_revision)
                prepare = partial(resistor_order_revision_module.bind_revision, proposal=proposal)
                required_file = (resistor_order_values.REPORT, proposal["report_sha256"])
            if drawing_feedback is not None:
                if not (stage == previous.failed_stage == "draw_function_block" and previous.status == "failed"
                        and request.mode == "new" and request.schematic_only and agent_config is None
                        and "summarize" in previous.retry_stages):
                    raise DesignError("仅允许从原配置的原理图绘制失败检查点携带复核意见续跑")
                prepare = partial(bind_drawing_feedback, proposal=drawing_feedback)
            if agent_config is not None:
                read_config(agent_config)
                request = replace(request, agent_config=agent_config)
            job = Job(request, store=self.store)
            job.retry_stage, job.parent_run = stage, previous.id
            job.stage = f"等待重试：{STAGE_LABELS[stage]}"
            job.persist()
            try:
                plan_failed = previous.status == "error" and stage == "plan_schematic_blocks"
                block_failed = previous.status in {"failed", "needs_human_review"} and stage in BLOCK_PHASES
                copy_final = stage == previous.failed_stage and (plan_failed or block_failed or address_revision is not None
                                                                    or power_topology_revision is not None or power_application_revision is not None
                                                                    or resistor_order_revision is not None) and (
                    "summarize" in previous.retry_stages
                )
                self.store.copy_checkpoint(previous.id, job.id, stage,
                                          source_stage="summarize" if copy_final else None,
                                          prepare=prepare, required_file=required_file)
            except Exception:
                self.store.delete(job.id)
                raise
            job.retry_stages = [stage]
            if active:
                previous.request_stop(f"已从「{STAGE_LABELS[stage]}」建立新运行")
            self._launch(job, previous if active else None)
            return job

    def delete(self, job_id: str) -> None:
        with self._lock:
            job = self.get(job_id)
            if self._active == job_id or not job.completed.is_set():
                raise DesignError("运行结束后才能删除记录")
            self.store.delete(job_id)
            del self._jobs[job_id]
            self._order.remove(job_id)

    def open_existing(self, path: Path) -> Job:
        output = path.expanduser().resolve()
        if not output.is_dir():
            raise DesignError(f"目录不存在：{output}")
        if not (output / "summary.json").is_file():
            raise DesignError("该目录没有 summary.json，无法作为已有运行打开")
        with self._lock:
            for job in self.list():
                if job.output == output:
                    return job
        job = Job(None, output=output, external=True, store=self.store)
        summary = job.load_summary() or {}
        with job.lock:
            job.project = summary.get("design") or job.project
            job.status = summary.get("status") or "unknown"
            job.failed_stage = summary.get("failed_stage")
            job.reason = summary.get("reason")
            try:
                job.finished = (output / "summary.json").stat().st_mtime
                job.created = job.finished
            except OSError:
                pass
        with self._lock:
            for existing in self.list():
                if existing.output == output:
                    return existing
            job.persist()
            self._jobs[job.id] = job
            self._order.insert(0, job.id)
        return job

    def get(self, job_id: str) -> Job:
        with self._lock:
            try:
                return self._jobs[job_id]
            except KeyError as error:
                raise FileNotFoundError(f"未知任务 {job_id}") from error

    def decide(self, job_id: str, approved: bool, feedback: str, cancel: bool = False) -> dict:
        job = self.get(job_id)
        with self._lock:
            if self._active != job_id:
                raise DesignError("该运行没有等待人工确认")
        return job.resolve(approved, feedback, cancel)

    def list(self) -> list[Job]:
        with self._lock:
            return [self._jobs[job_id] for job_id in self._order if job_id in self._jobs]

    def close(self) -> None:
        with self._lock:
            job = self._jobs.get(self._active) if self._active else None
            if job is not None:
                job.request_stop("Web 服务已关闭，可从已保存的阶段继续")
        if job is not None:
            job.completed.wait()
        self.store.close()


def iter_files(root: Path, limit: int = 4000) -> list[dict]:
    entries = []
    for directory, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if not name.startswith(".") and name != "__pycache__")
        base = Path(directory)
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            path = base / name
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            entries.append({"path": path.relative_to(root).as_posix(), "size": size})
            if len(entries) >= limit:
                return entries
    return entries


def safe_artifact(root: Path, relative: str) -> Path:
    root = root.resolve()
    target = (root / relative).resolve()
    if not target.is_relative_to(root):
        raise DesignError("文件路径超出运行目录")
    if not target.is_file():
        raise FileNotFoundError(f"文件不存在：{relative}")
    return target


def content_type(path: Path) -> str:
    suffix = path.suffix.casefold()
    if suffix in {".json"}:
        return "application/json; charset=utf-8"
    if suffix in {".md", ".txt", ".log", ".csv", ".kicad_sch", ".kicad_pro", ".kicad_dru", ".kicad_pcb"}:
        return "text/plain; charset=utf-8"
    if suffix == ".svg":
        return "image/svg+xml"
    if suffix == ".docx":
        return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


class EDARequestHandler(BaseHTTPRequestHandler):
    server_version = "EDAAgentWeb/1.0"
    manager: JobManager
    token: str
    allowed_hosts: set[str] | None = None

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        pass

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    @staticmethod
    def _since(query: dict) -> int:
        try:
            return min(2**63 - 1, max(0, int((query.get("since") or ["0"])[0])))
        except ValueError as error:
            raise DesignError("since 必须是整数") from error

    def _dispatch(self, method: str) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        try:
            if self.allowed_hosts is not None and self.headers.get("Host", "") not in self.allowed_hosts:
                raise PermissionError(f"未授权的 Host：{self.headers.get('Host', '')}")
            if method == "GET" and path == "/":
                return self._index()
            if method == "GET" and path == "/api/meta":
                return self._json(self._meta())
            if method == "GET" and path == "/api/fs":
                return self._json(self._list_directory(query))
            if method == "GET" and path == "/api/runs":
                compact = query.get("compact") == ["1"]
                return self._json({"runs": [job.snapshot(events=False, include_summary=not compact)
                                            for job in self.manager.list()]})
            if method == "POST" and path == "/api/runs":
                request = parse_run_request(self._read_json())
                return self._json(self.manager.start(request).snapshot(), status=201)
            if method == "POST" and path == "/api/open":
                payload = self._read_json()
                if not isinstance(payload, dict):
                    raise DesignError("请求必须是 JSON 对象")
                raw = str(payload.get("path") or "").strip()
                if not raw:
                    raise DesignError("请提供运行目录")
                return self._json(self.manager.open_existing(Path(raw).expanduser()).snapshot())
            decision_match = re.fullmatch(r"/api/runs/([0-9a-f]{12})/decision", path)
            if decision_match and method == "POST":
                payload = self._read_json()
                if not isinstance(payload, dict):
                    raise DesignError("请求必须是 JSON 对象")
                approved = bool(payload.get("approved"))
                feedback = str(payload.get("feedback") or "").strip()
                cancel = bool(payload.get("cancel"))
                if not approved and not feedback and not cancel:
                    raise DesignError("打回时必须填写修改意见")
                self.manager.decide(decision_match[1], approved, feedback, cancel)
                return self._json(self.manager.get(decision_match[1]).snapshot())
            match = re.fullmatch(r"/api/runs/([0-9a-f]{12})(?:/(files|file|logs|control|retry|schematic-preview))?", path)
            if match:
                job = self.manager.get(match[1])
                if method == "GET" and match[2] is None:
                    details = job.snapshot(since=self._since(query))
                    return self._json({**details, "schematic_progress": job.schematic_progress()})
                if method == "GET" and match[2] == "schematic-preview":
                    schematic = job.saved_schematic()
                    requested = (query.get("page") or [""])[0]
                    page = next((page for page in schematic.drawn_pages() if page.instance_path == requested), None)
                    if page is None:
                        raise FileNotFoundError("该原理图页尚未保存")
                    request = job.request
                    svg = schematic.render(page, request.executable if request else None,
                                           request.library_root if request else None)
                    return self._send(svg, "image/svg+xml", extra={"Cache-Control": "no-store",
                                      "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"})
                if method == "GET" and match[2] == "logs":
                    self._require_token()
                    stage = (query.get("stage") or [""])[0]
                    if stage and stage not in STAGE_LABELS:
                        raise DesignError("未知日志阶段")
                    return self._json(job.detailed_events(self._since(query), stage or None))
                if method == "POST" and match[2] in {"control", "retry"}:
                    payload = self._read_json()
                    if not isinstance(payload, dict):
                        raise DesignError("请求必须是 JSON 对象")
                    if match[2] == "control":
                        updated = self.manager.control(job.id, _text(payload, "action"))
                    else:
                        updated = self.manager.retry(job.id, _text(payload, "stage"), output=payload.get("output"),
                                                     material_substitution=payload.get("material_substitution"),
                                                     material_confirmation=payload.get("material_confirmation"),
                                                     material_accessory=payload.get("material_accessory"),
                                                     material_usage=payload.get("material_usage"),
                                                     design_revision=payload.get("design_revision"),
                                                     rail_revision=payload.get("rail_revision"),
                                                     strap_repair=payload.get("strap_repair"),
                                                      drawing_feedback=payload.get("drawing_feedback"),
                                                      reviewed_symbol_revision=payload.get("reviewed_symbol_revision"),
                                                     address_revision=payload.get("address_revision"),
                                                     power_topology_revision=payload.get("power_topology_revision"),
                                                     power_application_revision=payload.get("power_application_revision"),
                                                     resistor_order_revision=payload.get("resistor_order_revision"),
                                                     agent_config=_optional_path(payload, "agent_config", kind="file",
                                                                                 label="后端配置文件"))
                    return self._json(updated.snapshot(events=False), status=201 if updated.id != job.id else 200)
                if method == "DELETE" and match[2] is None:
                    self._require_token()
                    self.manager.delete(job.id)
                    return self._json({"deleted": job.id})
                if method == "GET" and match[2] == "files":
                    return self._json({"output": str(job.output), "files": iter_files(job.output)})
                if method == "GET" and match[2] == "file":
                    relative = (query.get("path") or [""])[0]
                    download = (query.get("download") or [""])[0] in {"1", "true"}
                    return self._file(safe_artifact(job.output, relative), download=download)
            raise FileNotFoundError(f"未知接口：{path}")
        except DesignError as error:
            self._json({"error": str(error)}, status=400)
        except FileNotFoundError as error:
            self._json({"error": str(error)}, status=404)
        except PermissionError as error:
            self._json({"error": f"没有访问权限：{error}"}, status=403)
        except Exception as error:  # keep serving; report the failure to the browser
            traceback.print_exc()
            self._type(error, str(error))

    def _authorized(self) -> bool:
        return self.headers.get("X-EDA-Token") == self.token

    def _require_token(self) -> None:
        if not self._authorized():
            raise DesignError("页面令牌无效，请刷新页面")

    def _read_json(self) -> Any:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError as error:
            raise DesignError("请求体长度无效") from error
        if length <= 0 or length > MAX_BODY:
            raise DesignError("请求体为空或过大")
        if not self._authorized():
            # A valid-sized POST rejected with unread body bytes can be reset
            # on Windows before the client receives the error. Drain only
            # bounded bytes and time; never parse an unauthorized body.
            old_timeout = self.connection.gettimeout()
            try:
                deadline = monotonic() + 1.0
                left = length
                while left:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        break
                    self.connection.settimeout(remaining)
                    data = self.rfile.read1(min(left, 64 * 1024))
                    if not data:
                        break
                    left -= len(data)
            except OSError:
                pass
            finally:
                self.connection.settimeout(old_timeout)
            self._require_token()
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeError, ValueError) as error:
            raise DesignError("请求不是有效的 JSON") from error

    def _meta(self) -> dict:
        config_error = None
        config = None
        config_path = None
        try:
            loaded, path = read_config(None)
            config = loaded.model_dump()
            config_path = str(path) if path else None
        except DesignError as error:
            config_error = str(error)
        return {
            "cwd": str(Path.cwd()),
            "config": config,
            "config_path": config_path,
            "config_error": config_error,
            "stages": STAGE_LABELS,
            "rules": BoardRules().model_dump(),
            "default_output": default_run_output("design").as_posix(),
        }

    def _list_directory(self, query: dict) -> dict:
        raw = (query.get("path") or [""])[0]
        kind = (query.get("kind") or ["kicad"])[0]
        if kind not in {"dir", "file", "kicad"}:
            raise DesignError("kind 必须是 dir、file 或 kicad")
        path = Path(raw).expanduser() if raw else Path.cwd()
        if not path.is_absolute():
            path = Path.cwd() / path
        path = path.resolve()
        if not path.is_dir():
            raise DesignError(f"目录不存在：{path}")
        entries = []
        try:
            children = sorted(path.iterdir(), key=lambda item: (not item.is_dir(), item.name.casefold()))
        except OSError as error:
            raise DesignError(f"无法读取目录 {path}：{error}") from error
        for child in children:
            if child.name.startswith("."):
                continue
            if child.is_dir():
                entries.append({"name": child.name, "path": str(child), "dir": True})
            elif kind == "file" or (kind == "kicad" and child.suffix.casefold() in {".kicad_pro", ".kicad_sch"}):
                entries.append({"name": child.name, "path": str(child), "dir": False})
            if len(entries) >= 300:
                break
        return {"path": str(path), "parent": str(path.parent) if path.parent != path else None,
                "entries": entries}

    def _index(self) -> None:
        html = files("eda_agent").joinpath("web", "index.html").read_text(encoding="utf-8")
        html = html.replace("__EDA_TOKEN__", self.token)
        self._send(html.encode("utf-8"), "text/html; charset=utf-8", extra={
            "Cache-Control": "no-store",
            "Content-Security-Policy": ("default-src 'self'; img-src 'self' data:; style-src 'self' "
                                        "'unsafe-inline'; script-src 'self' 'unsafe-inline'; frame-src 'self'; "
                                        "object-src 'none'; base-uri 'none'; form-action 'none'"),
        })

    def _file(self, path: Path, *, download: bool) -> None:
        data = path.read_bytes()
        mime = content_type(path)
        attachment = download or path.suffix.casefold() not in INLINE_SUFFIXES
        disposition = "attachment" if attachment else "inline"
        extra = {
            "Cache-Control": "no-store",
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(path.name)}",
        }
        if path.suffix.casefold() == ".svg":
            extra["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'"
        self._send(data, mime, extra=extra)

    def _json(self, payload: Any, status: int = 200) -> None:
        self._send(json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", status=status)

    def _type(self, error: Exception, message: str) -> None:
        self._json({"error": f"{type(error).__name__}: {message}"}, status=500)

    def _send(self, body: bytes, mime: str, *, status: int = 200,
              extra: dict[str, str] | None = None) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


def create_server(host: str, port: int, manager: JobManager, token: str) -> ThreadingHTTPServer:
    handler = type("BoundEDAHandler", (EDARequestHandler,), {"manager": manager, "token": token})
    server = ThreadingHTTPServer((host, port), handler)
    if host in {"127.0.0.1", "localhost"}:
        handler.allowed_hosts = {f"{name}:{server.server_port}" for name in ("127.0.0.1", "localhost")}
    elif host not in {"0.0.0.0", "::"}:
        handler.allowed_hosts = {f"{host}:{server.server_port}"}
    return server


def serve(host: str = "127.0.0.1", port: int = 8420, *, open_browser: bool = False,
          runner: Callable[[Job, RunInputs], None] | None = None,
          pid_file: Path | None = None) -> int:
    history = Path.cwd() / ".local-run" / "history.sqlite3"
    try:
        with history_owner(history.with_suffix(".lock")):
            manager = JobManager(runner=runner, history_path=history)
            try:
                return _serve(host, port, open_browser, pid_file, manager)
            finally:
                manager.close()
    except (DesignError, OSError) as error:
        print(f"无法启动 Web 服务：{error}", file=sys.stderr)
        return 2


def _serve(host: str, port: int, open_browser: bool, pid_file: Path | None, manager: JobManager) -> int:
    token = secrets.token_urlsafe(24)
    try:
        server = create_server(host, port, manager, token)
    except OSError as error:
        print(f"无法监听 {host}:{port}：{error}", file=sys.stderr)
        return 2
    if pid_file is not None:
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text(f"{os.getpid()}\n", encoding="ascii")
    display_host = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
    url = f"http://{display_host}:{server.server_port}/"
    print(f"EDA Agent Web: {url}  (Ctrl+C 退出)")
    print(f"工作目录：{Path.cwd()}")
    if host not in {"127.0.0.1", "localhost", "::1"}:
        print("警告：监听地址可被其他机器访问，界面仅有启动令牌保护。", file=sys.stderr)
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        server.server_close()
        if pid_file is not None:
            pid_file.unlink(missing_ok=True)
    return 0
