import json
import os
import re
import shutil
import subprocess
import tomllib
from abc import ABC, abstractmethod
from concurrent.futures import CancelledError
from contextlib import nullcontext
from dataclasses import dataclass, replace
from importlib.resources import files
from pathlib import Path
from typing import ClassVar, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .agent_stream import AttemptInterrupted, run_streaming
from .run_runtime import current_batch_stop, current_runtime
from .spec import AgentError, AgentOutputLimit, AgentResearchLoop, AgentTimeout, AgentUnavailable, DesignError


Response = TypeVar("Response", bound=BaseModel)
CONFIG_FILE = "agents.toml"
DEFAULT_TIMEOUT = 900.0
DEFAULT_MAX_RETRIES = 1
DEFAULT_SCHEMATIC_ROUNDS = 5
MAX_SCHEMATIC_ROUNDS = 20
QODER_BACKEND = "qodercli"
QODER_MAX_MODEL = "auto"
QODER_FAST_MODEL = "Fast"
_DISALLOWED_QODER_MODELS = frozenset({"ultimate", "performance"})


def validate_qoder_model(model: str | None) -> None:
    """Reject Qoder model tiers above `auto` (such as `Ultimate` or `Performance`)."""
    normalized = (model or "").strip()
    if normalized.casefold() in _DISALLOWED_QODER_MODELS:
        raise DesignError(
            f"Qoder 后端禁止使用高于 {QODER_MAX_MODEL} 的模型（{normalized}），最高仅允许使用 {QODER_MAX_MODEL} 模型"
        )


QODER_PARTIAL_MESSAGES = "--include-partial-messages"
_QODER_NATIVE_CRASH_RETRIES = 2
_LIBUV_TEARDOWN_ASSERT = re.compile(rb"UV_HANDLE_CLOSING|Assertion failed:", re.IGNORECASE)
_UNKNOWN_QODER_PARTIAL = re.compile(rb"(?:unknown|unrecogni[sz]ed|unsupported)\s+(?:option|flag)[^\n]*"
                                    rb"--include-partial-messages", re.IGNORECASE)
AgentStage = Literal["schematic_design", "schematic_review"]
DESIGN_STAGES: tuple[AgentStage, ...] = ("schematic_design", "schematic_review")
MATERIAL_RESEARCH_STAGES = set(DESIGN_STAGES)


class BackendOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    executable: str | None = None
    model: str | None = None
    timeout: float | None = Field(default=None, gt=0)
    max_retries: int | None = Field(default=None, ge=0, strict=True)


class StageOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    backend: str | None = None
    model: str | None = None
    timeout: float | None = Field(default=None, gt=0)
    max_retries: int | None = Field(default=None, ge=0, strict=True)


class AgentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    backend: str = "codexcli"
    backends: dict[str, BackendOptions] = Field(default_factory=dict)
    stages: dict[AgentStage, StageOptions] = Field(default_factory=dict)
    timeout: float = Field(default=DEFAULT_TIMEOUT, gt=0)
    max_retries: int = Field(default=DEFAULT_MAX_RETRIES, ge=0, strict=True)
    max_schematic_rounds: int = Field(default=DEFAULT_SCHEMATIC_ROUNDS, ge=1, le=MAX_SCHEMATIC_ROUNDS, strict=True)

    @model_validator(mode="after")
    def _validate_qoder_models(self) -> "AgentConfig":
        try:
            if (qoder := self.backends.get(QODER_BACKEND)) is not None:
                validate_qoder_model(qoder.model)
            for option in self.stages.values():
                if (option.backend or self.backend) == QODER_BACKEND:
                    validate_qoder_model(option.model)
        except DesignError as error:
            raise ValueError(str(error)) from error
        return self


@dataclass(frozen=True)
class AgentBackend(ABC):
    command: tuple[str, ...]
    model: str | None
    timeout: float = DEFAULT_TIMEOUT
    material_research: bool = False
    max_retries: int = DEFAULT_MAX_RETRIES
    name: ClassVar[str]
    executable_env: ClassVar[str]
    windows_executables: ClassVar[tuple[str, ...]]
    unix_executables: ClassVar[tuple[str, ...]]
    npm_entry: ClassVar[Path]

    @abstractmethod
    def invocation(self, prompt: str, schema: Path, response_file: Path) -> tuple[list[str], str]:
        pass

    @abstractmethod
    def response(self, stdout: bytes, response_file: Path) -> str:
        pass

    def reached_output_limit(self, stdout: bytes, stderr: bytes) -> bool:
        return False

    def unavailable_reason(self, stdout: bytes, stderr: bytes) -> str | None:
        return None


def _json_events(lines):
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


_OUTPUT_LIMIT = re.compile(r"output token limit|max[_ ]output[_ ]tokens|max[_ ]tokens", re.IGNORECASE)
_RESEARCH_LOOP = "repeated tool execution was stopped"
_RESEARCH_RETRY_GUIDANCE = (
    "\n\nThe previous call was stopped for repeating tool requests. Use each distinct lookup at most once. "
    "Group identical parts by exact orderable model and share the verified source. If a source is unavailable, "
    "try a different source, then report any missing evidence honestly. Finish with the requested JSON."
)
_TIMEOUT_RETRY_GUIDANCE = (
    "\n\nThe previous call timed out. Use the supplied sheet and exact findings. Focus on the smallest coherent "
    "circuit block or assigned checks, and reuse its existing verified material evidence. Limit lookup to the exact "
    "orderable part, manufacturer ratings, pins and package. Report unresolved evidence honestly. "
    "Finish with the requested JSON."
)
_CREDITS_EXHAUSTED = re.compile(r"\bout of credits\b|\binsufficient_quota\b", re.IGNORECASE)
_QODER_QUOTA_ERROR = re.compile(r'"pricingUrl"\s*:|/pricing\?client=qoder|\binsufficient[_ ]credits\b', re.IGNORECASE)


class CodexCLI(AgentBackend):
    name = "codexcli"
    executable_env = "EDA_CODEX_CLI"
    windows_executables = ("codex.exe", "codex.cmd")
    unix_executables = ("codex",)
    npm_entry = Path("@openai/codex/bin/codex.js")

    def invocation(self, prompt: str, schema: Path, response_file: Path) -> tuple[list[str], str]:
        command = [*self.command, "-a", "never", "exec", "--sandbox", "read-only", "--ephemeral",
                   "--ignore-user-config", "--skip-git-repo-check", "--output-schema", str(schema),
                   "--output-last-message", str(response_file)]
        web_search = "live" if self.material_research else "disabled"
        command.extend(["--config", f'web_search="{web_search}"'])
        if self.material_research or current_runtime.get():
            command.append("--json")
        if self.model:
            command.extend(["--model", self.model])
        return [*command, "-"], prompt

    def response(self, stdout: bytes, response_file: Path) -> str:
        if not response_file.is_file():
            raise DesignError("missing Codex response file")
        return response_file.read_text(encoding="utf-8-sig")

    def reached_output_limit(self, stdout: bytes, stderr: bytes) -> bool:
        output = stdout.decode("utf-8-sig", errors="replace")
        return any(_OUTPUT_LIMIT.search(str(event.get("error") or event.get("message") or ""))
                   for event in _json_events(output.splitlines()) if event.get("type") in {"error", "turn.failed"})

    def unavailable_reason(self, stdout: bytes, stderr: bytes) -> str | None:
        output = stdout.decode("utf-8-sig", errors="replace")
        messages = (str(event.get("error") or event.get("message") or "")
                    for event in _json_events(output.splitlines()) if event.get("type") in {"error", "turn.failed"})
        if any(map(_CREDITS_EXHAUSTED.search, messages)) or _CREDITS_EXHAUSTED.search(stderr.decode("utf-8", "replace")):
            return "工作区模型额度已耗尽"
        return None


def _qoder_reasoning_effort_for_budget(budget: int) -> str:
    if budget <= 2048:
        return "low"
    if budget <= 8192:
        return "medium"
    return "high"


@dataclass(frozen=True)
class QoderCLI(AgentBackend):
    thinking_budget: int | None = None
    read_workspace: bool = True
    thinking_mode: Literal["disabled"] | None = None
    name = QODER_BACKEND
    executable_env = "EDA_QODER_CLI"
    windows_executables = ("qodercli.exe", "qoder.exe", "qodercli.cmd", "qoder.cmd")
    unix_executables = ("qodercli", "qoder")
    npm_entry = Path("@qoder-ai/qodercli/bundle/qodercli.js")

    def __post_init__(self) -> None:
        validate_qoder_model(self.model)

    def invocation(self, prompt: str, schema: Path, response_file: Path) -> tuple[list[str], str]:
        read_tools = ["Read", "Glob", "Grep"] if self.read_workspace else []
        live = current_runtime.get() is not None
        output_format = "stream-json" if self.material_research or live else "json"
        if self.material_research:
            read_tools.extend(("WebSearch", "WebFetch"))
        command = [*self.command, "--print", "--input-format", "text", "--output-format", output_format,
                   "--permission-mode", "dont_ask", "--strict-mcp-config",
                   "--tools", ",".join(read_tools)]
        if live:
            command.append(QODER_PARTIAL_MESSAGES)
        if self.material_research:
            command.extend(["--allowed-tools", "WebSearch,WebFetch"])
        model = (self.model or "").strip()
        resolved_model = QODER_MAX_MODEL if not model or model.casefold() == QODER_MAX_MODEL else model
        is_auto = resolved_model.casefold() == QODER_MAX_MODEL
        if self.thinking_mode is not None:
            if is_auto and self.thinking_mode == "disabled":
                # Qoder `auto` ignores `--thinking disabled` (`reasoning_effort="none"`) and falls back to settings default (`max`).
                command.extend(["--reasoning-effort", "low"])
            else:
                command.extend(["--thinking", self.thinking_mode])
        elif self.thinking_budget is not None:
            if is_auto:
                command.extend(["--reasoning-effort", _qoder_reasoning_effort_for_budget(self.thinking_budget)])
            else:
                command.extend(["--thinking-budget", str(self.thinking_budget)])
        command.extend(["--model", resolved_model])
        instructions = ("Return one JSON object that conforms to this JSON Schema. "
                        "Put only the JSON object in the final answer, without Markdown. "
                        "Escape line breaks and other control characters in JSON strings.\n"
                        + schema.read_text(encoding="utf-8"))
        return command, f"{instructions}\n\n{prompt}"

    def response(self, stdout: bytes, response_file: Path) -> str:
        try:
            output = stdout.decode("utf-8-sig")
        except UnicodeError as error:
            raise DesignError("Qoder output is not a JSON result envelope") from error
        envelope = self._result(output)
        if envelope is None:
            raise DesignError("Qoder output did not contain a final result")
        if envelope.get("is_error") or envelope.get("subtype") not in (None, "success"):
            raise DesignError(f"Qoder reported an unsuccessful session ({envelope.get('subtype', 'error')})")
        payload = envelope.get("result")
        if isinstance(payload, dict):
            return json.dumps(payload, ensure_ascii=False)
        if not isinstance(payload, str) or not payload.strip():
            raise DesignError("Qoder result did not contain a structured response")
        payload = payload.strip()
        fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", payload, re.IGNORECASE | re.DOTALL)
        payload = fence.group(1) if fence else payload
        try:
            json.loads(extract_json_object(payload))
        except ValueError:
            # A successful Qoder result can concatenate text from an earlier truncated turn.
            # Use the final standalone assistant response, never an object nested in the failed text.
            if final_text := self._final_assistant_text(output, envelope.get("session_id")):
                return final_text
        return payload

    @staticmethod
    def _final_assistant_text(output: str, session_id: str | None) -> str | None:
        for event in _json_events(reversed(output.split("\n"))):
            if (event.get("type") != "assistant" or event.get("parent_tool_use_id")
                    or (session_id and event.get("session_id") not in {None, session_id})):
                continue
            message = event.get("message")
            if not isinstance(message, dict) or message.get("stop_reason") != "end_turn":
                continue
            content = message.get("content")
            if isinstance(content, list):
                content = "".join(block["text"] for block in content if isinstance(block, dict)
                                  and block.get("type") == "text" and isinstance(block.get("text"), str))
            candidate = extract_json_object(content) if isinstance(content, str) else ""
            try:
                return candidate if isinstance(json.loads(candidate), dict) else None
            except ValueError:
                return None
        return None

    @staticmethod
    def _result(output: str) -> dict | None:
        try:
            envelope = json.loads(output)
        except ValueError:
            envelope = next((event for event in _json_events(reversed(output.split("\n")))
                             if event.get("type") == "result"), None)
        return envelope if isinstance(envelope, dict) and envelope.get("type") == "result" else None

    @classmethod
    def session_id(cls, stdout: bytes) -> str | None:
        output = stdout.decode("utf-8-sig", errors="replace")
        result = cls._result(output) or {}
        initial = next((event for event in _json_events(output.splitlines())
                        if event.get("type") == "system" and event.get("subtype") == "init"), {})
        for session in (result.get("session_id"), initial.get("session_id")):
            if isinstance(session, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", session):
                return session
        return None

    @staticmethod
    def is_native_crash(returncode: int, stderr: bytes) -> bool:
        """Detect Windows/Node/libuv teardown aborts such as STATUS_STACK_BUFFER_OVERRUN or UV_HANDLE_CLOSING."""
        return returncode < 0 or returncode >= 0xC0000000 or bool(_LIBUV_TEARDOWN_ASSERT.search(stderr))

    def has_successful_result(self, stdout: bytes) -> bool:
        """Return True when Qoder emitted a complete success envelope before crashing at process teardown."""
        envelope = self._result(stdout.decode("utf-8-sig", errors="replace"))
        return (
            envelope is not None
            and not envelope.get("is_error")
            and envelope.get("subtype") in (None, "success")
        )

    def reached_output_limit(self, stdout: bytes, stderr: bytes) -> bool:
        result = self._result(stdout.decode("utf-8-sig", errors="replace")) or {}
        if result.get("stop_reason") in {"max_tokens", "max_output_tokens"}:
            return True
        return bool(_OUTPUT_LIMIT.search(str(result.get("errors") or ""))
                    or _OUTPUT_LIMIT.search(stderr.decode("utf-8", errors="replace")))

    def stopped_repeated_tools(self, stdout: bytes, stderr: bytes) -> bool:
        result = self._result(stdout.decode("utf-8-sig", errors="replace")) or {}
        return (_RESEARCH_LOOP in str(result.get("errors") or "").casefold()
                or _RESEARCH_LOOP in stderr.decode("utf-8", errors="replace").casefold())

    def unavailable_reason(self, stdout: bytes, stderr: bytes) -> str | None:
        output = stdout.decode("utf-8-sig", errors="replace")
        result = self._result(output) or {}
        details = "\n".join((
            str(result.get("errors") or ""),
            str(result.get("error_message") or ""),
            stderr.decode("utf-8", errors="replace"),
        ))
        if (_CREDITS_EXHAUSTED.search(details)
                or _QODER_QUOTA_ERROR.search(details)
                or (result.get("is_error") and str(result.get("error_code") or "") == "112")):
            return "工作区模型额度已耗尽"
        return None


def focused_backend(backend: AgentBackend, *, research: bool, read_workspace: bool = False) -> AgentBackend:
    """Run a scoped task with a small Qoder reasoning budget and only the needed tools."""
    if isinstance(backend, QoderCLI):
        return replace(backend, material_research=research, read_workspace=read_workspace, thinking_mode="disabled")
    return replace(backend, material_research=research)


BACKENDS: dict[str, type[AgentBackend]] = {CodexCLI.name: CodexCLI, QoderCLI.name: QoderCLI}


def read_config(config_path: Path | None = None) -> tuple[AgentConfig, Path | None]:
    if config_path is None:
        candidates = (Path.cwd() / CONFIG_FILE, Path(__file__).resolve().parents[2] / CONFIG_FILE)
        config_path = next((candidate for candidate in candidates if candidate.is_file()), None)
    if config_path is None:
        return AgentConfig(), None
    config_path = config_path.resolve()
    try:
        config = AgentConfig.model_validate(tomllib.loads(config_path.read_text(encoding="utf-8-sig")))
    except ValidationError as error:
        details = " | ".join(f"{'.'.join(map(str, item['loc']))} {item['msg']}"
                             for item in error.errors(include_input=False, include_url=False))
        raise DesignError(f"invalid agent configuration {config_path} ({details})") from error
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise DesignError(f"cannot load agent configuration {config_path}: {error}") from error
    return config, config_path


def resolve_command(backend: type[AgentBackend], value: str | None, base: Path) -> tuple[str, ...]:
    if value:
        candidate = Path(value).expanduser()
        if candidate.is_absolute() or "/" in value or "\\" in value:
            path = (base / candidate).resolve()
        else:
            match = shutil.which(value)
            path = Path(match).resolve() if match else None
    else:
        names = backend.windows_executables if os.name == "nt" else backend.unix_executables
        match = next((found for name in names if (found := shutil.which(name)) is not None), None)
        path = Path(match).resolve() if match else None
    if path is None or not path.is_file():
        raise DesignError(f"{backend.name} executable not found, set backends.{backend.name}.executable in {CONFIG_FILE}")

    if os.name == "nt" and path.suffix.lower() in {".cmd", ".bat", ".ps1"}:
        entry = path.parent / "node_modules" / backend.npm_entry
        if not entry.is_file():
            raise DesignError(f"cannot resolve {backend.name} launcher {path}, configure its executable or npm JS entry")
        path = entry
    if path.suffix.lower() in {".js", ".cjs", ".mjs"}:
        node = shutil.which("node.exe" if os.name == "nt" else "node")
        if not node:
            raise DesignError(f"Node.js is required to run {backend.name} at {path}")
        return node, str(path)
    return (str(path),)


def selected_backend(name: str, path: Path | None, stage: AgentStage | None = None) -> type[AgentBackend]:
    backend = BACKENDS.get(name)
    if backend is None:
        scope = f" for {stage}" if stage else ""
        raise DesignError(f"unknown agent backend {name!r}{scope}, choose {', '.join(BACKENDS)} in {path or CONFIG_FILE}")
    return backend


def make_backend(backend: type[AgentBackend], config: AgentConfig, path: Path | None, *,
                 codex_override: Path | None, model_override: str | None,
                 stage_timeout: float | None = None, stage_max_retries: int | None = None,
                 material_research: bool = False) -> AgentBackend:
    options = config.backends.get(backend.name, BackendOptions())
    value = options.executable
    base = path.parent if path else Path.cwd()
    override = codex_override if backend is CodexCLI else None
    if override is not None or not value:
        value = str(override.resolve()) if override is not None else os.environ.get(backend.executable_env)
        base = Path.cwd()
    max_retries = next(retries for retries in (stage_max_retries, options.max_retries, config.max_retries)
                       if retries is not None)
    return backend(resolve_command(backend, value, base), model_override or options.model,
                   timeout=stage_timeout or options.timeout or config.timeout,
                   material_research=material_research, max_retries=max_retries)


def load_stage_backends(config_path: Path | None, stages: tuple[AgentStage, ...], *,
                       codex_override: Path | None = None,
                       model_override: str | None = None) -> dict[AgentStage, AgentBackend]:
    config, path = read_config(config_path)
    return resolve_stage_backends(config, path, stages, codex_override=codex_override, model_override=model_override)


def resolve_stage_backends(config: AgentConfig, path: Path | None, stages: tuple[AgentStage, ...], *,
                           codex_override: Path | None = None,
                           model_override: str | None = None) -> dict[AgentStage, AgentBackend]:
    options = {stage: config.stages.get(stage, StageOptions()) for stage in stages}
    selected = {stage: selected_backend(option.backend or config.backend, path, stage)
                for stage, option in options.items()}
    if codex_override is not None and CodexCLI not in selected.values():
        raise DesignError("--codex-cli requires at least one active stage using codexcli")
    return {stage: make_backend(backend, config, path, codex_override=codex_override,
                                model_override=model_override or options[stage].model,
                                stage_timeout=options[stage].timeout,
                                stage_max_retries=options[stage].max_retries,
                                material_research=stage in MATERIAL_RESEARCH_STAGES)
            for stage, backend in selected.items()}


def extract_json_object(text: str) -> str:
    text = text.strip().lstrip("\ufeff")
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.IGNORECASE | re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    decoder = json.JSONDecoder()
    index = text.find("{")
    if index < 0:
        return text
    try:
        value, end = decoder.raw_decode(text, index)
    except json.JSONDecodeError as error:
        if error.msg == "Invalid control character at":
            try:
                value, _ = json.JSONDecoder(strict=False).raw_decode(text, index)
                if isinstance(value, dict):
                    return json.dumps(value, ensure_ascii=False)
            except json.JSONDecodeError:
                pass
        return text[index:]
    return text[index:end] if isinstance(value, dict) else text


def run_structured(backend: AgentBackend, prompt: str, response_type: type[Response], *, cwd: Path,
                   schema: Path, response_file: Path, log: Path, role: str | None = None,
                   label: str | None = None) -> Response:
    log_name = log.relative_to(cwd).as_posix()
    result_name = response_file.relative_to(cwd).as_posix()
    if role is None:
        role = files("eda_agent").joinpath("templates", "schematic_role.md").read_text(encoding="utf-8")
    response_schema = response_type.model_json_schema()
    schema.write_text(json.dumps(response_schema, indent=2), encoding="utf-8")
    command, payload = backend.invocation(f"{role.rstrip()}\n\n---\n\n{prompt}", schema, response_file)
    runtime = current_runtime.get()
    if runtime and label:
        emit = runtime.event
        runtime = replace(runtime, event=lambda kind, message, detail: emit(kind, f"{label} · {message}", detail))
    batch_stop = current_batch_stop.get()
    timeout = backend.timeout
    max_attempts = 1 + backend.max_retries
    log.write_bytes(b"")

    def progress(message: str) -> None:
        if runtime:
            runtime.event("progress", message, log_name)

    def record(number: int, note: str, *streams: bytes | None) -> None:
        marker = f"=== attempt {number}/{max_attempts}: {note} ===\n".encode("utf-8")
        with log.open("ab") as stream:
            stream.write(marker + b"\n".join(output or b"" for output in streams) + b"\n")

    failure: Exception | None = None
    failure_kind = ""
    number = 1
    crash_retries = 0
    payload_bytes = payload.encode("utf-8")
    resume: tuple[str, bytes] | None = None
    tried_resume = False

    def reconnect(stdout: bytes, guidance: str, next_attempt: int) -> bool:
        nonlocal resume
        if (isinstance(backend, QoderCLI) and not tried_resume and next_attempt <= max_attempts
                and (session := backend.session_id(stdout))):
            resume = (session, ("Continue the previous task. Return one complete JSON object using this exact "
                                "schema and property names. Do not omit mandatory fields or use aliases. "
                                + guidance + "\n\nJSON Schema:\n"
                                + json.dumps(response_schema, ensure_ascii=False, separators=(",", ":"))).encode("utf-8"))
            return True
        return False

    while number <= max_attempts:
        if batch_stop is not None and batch_stop.is_set():
            raise CancelledError()
        call = "AI 首次调用" if number == 1 else f"AI 调用重试 {number - 1}/{backend.max_retries}"
        attempt = f"{backend.name} · {call}"
        arguments, stdin = command, payload_bytes
        if resume:
            session, stdin = resume
            arguments = [*command, "--resume", session]
        try:
            with runtime.ai_attempt() if runtime else nullcontext():
                if batch_stop is not None and batch_stop.is_set():
                    raise CancelledError()
                progress(f"{attempt}{'续接当前会话，' if resume else '开始，'}时限 {timeout:g} 秒")
                response_file.unlink(missing_ok=True)
                if runtime or batch_stop is not None:
                    result = run_streaming(arguments, stdin, cwd, timeout, backend.name, runtime, batch_stop)
                else:
                    result = subprocess.run(arguments, cwd=cwd, input=stdin, capture_output=True,
                                            timeout=timeout, check=False)
        except AttemptInterrupted as error:
            if batch_stop is not None and batch_stop.is_set():
                record(number, "interrupted after a parallel part failed", error.stderr, error.stdout)
                progress(f"{attempt}已中断，其他并行分段执行失败")
                raise CancelledError() from error
            record(number, "interrupted by run control", error.stderr, error.stdout)
            progress(f"{attempt}已中断，继续时重做本次调用")
            continue
        except subprocess.TimeoutExpired as error:
            tried_resume |= resume is not None
            resume = None
            record(number, f"timed out after {timeout:g}s", error.stderr, error.stdout)
            progress(f"{attempt}超过 {timeout:g} 秒")
            failure, failure_kind = error, "timeout"
            number += 1
            if number <= max_attempts and _TIMEOUT_RETRY_GUIDANCE not in payload:
                payload += _TIMEOUT_RETRY_GUIDANCE
                payload_bytes = payload.encode("utf-8")
            reconnect(error.stdout or b"", _TIMEOUT_RETRY_GUIDANCE, number)
            continue
        record(number, f"exit code {result.returncode}", result.stderr, result.stdout)
        if (result.returncode and QODER_PARTIAL_MESSAGES in command
                and _UNKNOWN_QODER_PARTIAL.search(result.stderr + b"\n" + result.stdout)):
            command = [argument for argument in command if argument != QODER_PARTIAL_MESSAGES]
            progress(f"{backend.name} 当前版本使用整段消息输出，继续本次调用")
            continue
        resumed = resume is not None
        tried_resume |= resumed
        resume = None
        if result.returncode and (unavailable := backend.unavailable_reason(result.stdout, result.stderr)):
            progress(f"{attempt}中止 · {unavailable}")
            raise AgentUnavailable(f"{backend.name} {unavailable}，见 {log_name}")
        if backend.reached_output_limit(result.stdout, result.stderr):
            progress(f"{attempt}触及模型输出上限")
            if reconnect(result.stdout, "Use only the information needed for this block and answer concisely.",
                         number + 1):
                number += 1
                continue
            raise AgentOutputLimit(f"{backend.name} 达到模型输出上限。详见 {log_name}")
        recovered_crash = False
        if result.returncode and isinstance(backend, QoderCLI) and backend.is_native_crash(result.returncode, result.stderr):
            if backend.has_successful_result(result.stdout):
                recovered_crash = True
                progress(f"{attempt}进程收尾异常（退出码 {result.returncode}），已提取完整有效结果")
            elif not resumed and crash_retries < _QODER_NATIVE_CRASH_RETRIES:
                crash_retries += 1
                progress(f"{attempt}进程异常退出（退出码 {result.returncode}），第 {crash_retries}/{_QODER_NATIVE_CRASH_RETRIES} 次自动重试")
                continue
        number += 1
        if result.returncode and not recovered_crash:
            if isinstance(backend, QoderCLI) and backend.stopped_repeated_tools(result.stdout, result.stderr):
                failure = AgentResearchLoop(f"{backend.name} 停止了重复工具调用，见 {log_name}")
                failure_kind = "exit"
                if _RESEARCH_RETRY_GUIDANCE in payload or number > max_attempts:
                    progress(f"{attempt}重复工具调用已终止")
                    raise failure
                payload += _RESEARCH_RETRY_GUIDANCE
                payload_bytes = payload.encode("utf-8")
                progress(f"{attempt}重复工具调用被停止，调整检索策略后重试")
                continue
            failure = AgentError(f"{backend.name} exited with code {result.returncode} on attempt "
                                 f"{number - 1}/{max_attempts}, see {log_name}")
            failure_kind = "exit"
            progress(f"{attempt}退出码 {result.returncode}")
            reconnect(result.stdout, "Finish only the unfinished work in this call.", number)
            continue
        try:
            response = backend.response(result.stdout, response_file)
        except DesignError as error:
            failure, failure_kind = error, "response"
            progress(f"{attempt}响应不可用 · {error}")
            reconnect(result.stdout, "Finish only the unfinished work in this call.", number)
            continue
        response = extract_json_object(response)
        response_file.write_text(response, encoding="utf-8")
        try:
            parsed = response_type.model_validate_json(response)
            progress(f"{attempt}已收到有效响应")
            return parsed
        except ValidationError as error:
            details = " | ".join(
                f"{'.'.join(map(str, item['loc'])) or '$'}: {item['msg']}"
                for item in error.errors(include_input=False, include_url=False)
            )
            failure = DesignError(f"invalid {backend.name} response in {result_name}: {details}")
            failure_kind = "validation"
            progress(f"{attempt}结构校验失败 · {details}")
            guidance = ("The last response failed schema validation. Correct the listed fields while preserving "
                        f"the requested engineering decisions. Validation errors: {details[:1800]}")
            payload_bytes = (payload + "\n\n" + guidance).encode("utf-8")
            reconnect(result.stdout, guidance, number)

    if failure_kind == "timeout":
        raise AgentTimeout(f"{backend.name} timed out after {max_attempts} attempts of {timeout:g}s, "
                           f"see {log_name}") from failure
    if failure_kind == "response":
        raise AgentError(f"{backend.name} did not return a result, {failure}, see {log_name}") from failure
    if failure_kind in {"exit", "validation"}:
        raise failure
    raise AgentError(f"{backend.name} did not return a result, see {log_name}")
