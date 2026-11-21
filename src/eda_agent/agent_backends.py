import json
import os
import re
import shutil
import subprocess
import tomllib
from abc import ABC, abstractmethod
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import ClassVar, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .spec import DesignError


Response = TypeVar("Response", bound=BaseModel)
CONFIG_FILE = "agents.toml"
AgentStage = Literal["design_plan", "schematic_layout", "schematic_design", "schematic_review"]
DESIGN_STAGES: tuple[AgentStage, ...] = ("design_plan", "schematic_layout", "schematic_design", "schematic_review")


class BackendOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    executable: str | None = None
    model: str | None = None


class StageOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    backend: str | None = None
    model: str | None = None


class AgentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    backend: str = "codexcli"
    backends: dict[str, BackendOptions] = Field(default_factory=dict)
    stages: dict[AgentStage, StageOptions] = Field(default_factory=dict)


@dataclass(frozen=True)
class AgentBackend(ABC):
    command: tuple[str, ...]
    model: str | None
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
        if self.model:
            command.extend(["--model", self.model])
        return [*command, "-"], prompt

    def response(self, stdout: bytes, response_file: Path) -> str:
        if not response_file.is_file():
            raise DesignError("missing Codex response file")
        return response_file.read_text(encoding="utf-8-sig")


class QoderCLI(AgentBackend):
    name = "qodercli"
    executable_env = "EDA_QODER_CLI"
    windows_executables = ("qodercli.exe", "qoder.exe", "qodercli.cmd", "qoder.cmd")
    unix_executables = ("qodercli", "qoder")
    npm_entry = Path("@qoder-ai/qodercli/bundle/qodercli.js")

    def invocation(self, prompt: str, schema: Path, response_file: Path) -> tuple[list[str], str]:
        command = [*self.command, "--print", "--input-format", "text", "--output-format", "json",
                   "--no-session-persistence", "--permission-mode", "dont_ask", "--strict-mcp-config",
                   "--tools", "Read,Glob,Grep"]
        if self.model:
            command.extend(["--model", self.model])
        instructions = ("Return one JSON object that conforms to this JSON Schema. "
                        "Put only the JSON object in the final answer, without Markdown.\n"
                        + schema.read_text(encoding="utf-8"))
        return command, f"{instructions}\n\n{prompt}"

    def response(self, stdout: bytes, response_file: Path) -> str:
        try:
            envelope = json.loads(stdout.decode("utf-8-sig"))
        except (UnicodeError, json.JSONDecodeError) as error:
            raise DesignError("Qoder output is not a JSON result envelope") from error
        if not isinstance(envelope, dict) or envelope.get("type") != "result":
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
        return fence.group(1) if fence else payload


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
                 codex_override: Path | None, model_override: str | None) -> AgentBackend:
    options = config.backends.get(backend.name, BackendOptions())
    value = options.executable
    base = path.parent if path else Path.cwd()
    override = codex_override if backend is CodexCLI else None
    if override is not None or not value:
        value = str(override.resolve()) if override is not None else os.environ.get(backend.executable_env)
        base = Path.cwd()
    return backend(resolve_command(backend, value, base), model_override or options.model)


def load_backend(config_path: Path | None, *, codex_override: Path | None = None,
                 model_override: str | None = None) -> AgentBackend:
    config, path = read_config(config_path)
    backend = selected_backend(config.backend, path)
    if codex_override is not None and backend is not CodexCLI:
        raise DesignError(f"--codex-cli requires backend = 'codexcli' in {path or CONFIG_FILE}")
    return make_backend(backend, config, path, codex_override=codex_override, model_override=model_override)


def load_stage_backends(config_path: Path | None, stages: tuple[AgentStage, ...], *,
                       codex_override: Path | None = None,
                       model_override: str | None = None) -> dict[AgentStage, AgentBackend]:
    config, path = read_config(config_path)
    options = {stage: config.stages.get(stage, StageOptions()) for stage in stages}
    selected = {stage: selected_backend(option.backend or config.backend, path, stage)
                for stage, option in options.items()}
    if codex_override is not None and CodexCLI not in selected.values():
        raise DesignError("--codex-cli requires at least one active stage using codexcli")
    return {stage: make_backend(backend, config, path, codex_override=codex_override,
                                model_override=model_override or options[stage].model)
            for stage, backend in selected.items()}


def run_structured(backend: AgentBackend, prompt: str, response_type: type[Response], *, cwd: Path,
                   schema: Path, response_file: Path, log: Path) -> Response:
    log_name = log.relative_to(cwd).as_posix()
    result_name = response_file.relative_to(cwd).as_posix()
    role = files("eda_agent").joinpath("templates", "schematic_role.md").read_text(encoding="utf-8")
    schema.write_text(json.dumps(response_type.model_json_schema(), indent=2), encoding="utf-8")
    command, payload = backend.invocation(f"{role.rstrip()}\n\n---\n\n{prompt}", schema, response_file)
    try:
        result = subprocess.run(command, cwd=cwd, input=payload.encode("utf-8"), capture_output=True,
                                timeout=300, check=False)
    except subprocess.TimeoutExpired as error:
        log.write_bytes((error.stderr or b"") + b"\n" + (error.stdout or b""))
        raise DesignError(f"{backend.name} timed out, see {log_name}") from error
    log.write_bytes(result.stderr + b"\n" + result.stdout)
    if result.returncode:
        raise DesignError(f"{backend.name} exited with code {result.returncode}, see {log_name}")
    try:
        response = backend.response(result.stdout, response_file)
    except DesignError as error:
        raise DesignError(f"{backend.name} did not return a result, {error}, see {log_name}") from error
    response_file.write_text(response, encoding="utf-8")
    try:
        return response_type.model_validate_json(response)
    except ValidationError as error:
        details = " | ".join(item["msg"] for item in error.errors(include_input=False, include_url=False))
        raise DesignError(f"invalid {backend.name} response in {result_name}: {details}") from error
