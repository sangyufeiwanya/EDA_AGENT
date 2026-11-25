"""Read the machine-readable progress emitted by AI CLI subprocesses."""

import json
import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path
from queue import Empty, Queue

from .run_runtime import RunRuntime
from .spec import AgentError


class AttemptInterrupted(Exception):
    def __init__(self, stdout: bytes, stderr: bytes):
        super().__init__("AI attempt interrupted")
        self.stdout, self.stderr = stdout, stderr


_SECRET_FIELD = re.compile(
    r"(?i)([\"']?(?:authorization|api[_-]?key|(?:(?:access|refresh|auth)[_-]?)?token|"
    r"cookie|password|client[_-]?secret|x-amz-signature|signature)[\"']?\s*[:=]\s*)"
    r"""(?:"(?:\\.|[^"\\\r\n])*(?:"|\\?$)|'(?:\\.|[^'\\\r\n])*(?:'|\\?$)|[^\s&,;<>]+)"""
)
_BEARER = re.compile(r"(?i)\bBearer\s+[\w.~+/=-]+")


def redact_log(text: str) -> str:
    return _SECRET_FIELD.sub(r"\1[已隐藏]", _BEARER.sub("Bearer [已隐藏]", text))


def _render_payload(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, list) and all(isinstance(item, dict) and "type" in item for item in value):
        return "\n\n".join(item["text"] for item in value
                           if item.get("type") == "text" and isinstance(item.get("text"), str)) or None
    return json.dumps(value, ensure_ascii=False, indent=2)


def _tool_title(name: str, data: object) -> str:
    if isinstance(data, dict):
        for field in ("query", "url", "file_path", "path", "pattern"):
            if isinstance(value := data.get(field), str) and value:
                return f"{name} · {value}"
        if isinstance(queries := data.get("queries"), list):
            return f"{name} · " + " / ".join(str(query) for query in queries)
    return name


class AgentStream:
    def __init__(self, backend: str, runtime: RunRuntime):
        self.backend = backend
        self._event = runtime.event
        self.tools: dict[str, str] = {}
        self.pending_tools: dict[str, str] = {}
        self.session_started = False
        self.last_activity: tuple[float, str] | None = None
        self.recent_events = 0
        self.model_text: list[str] = []
        self.published_model_text = ""
        self.model_output_due: float | None = None
        self.model_stop_reason: str | None = None

    def emit(self, kind: str, message: str, detail: str | None) -> None:
        if kind == "runtime":
            self.session_started = True
        else:
            self.last_activity = time.monotonic(), message
            self.recent_events += 1
        self._event(kind, message, detail)

    def heartbeat(self, now: float, elapsed: int, new_bytes: int) -> None:
        if self.pending_tools:
            status = "等待工具结果 · " + "、".join(self.pending_tools.values())
        elif self.last_activity:
            when, activity = self.last_activity
            status = f"最近活动 · {activity}（{int(now - when)} 秒前）"
        else:
            status = "会话已启动，等待首条可见输出" if self.session_started else "等待 CLI 会话启动事件"
        recent = f"近 30 秒收到 {self.recent_events} 条可见事件" if self.recent_events else "近 30 秒无新可见事件"
        self._event("runtime", f"{self.backend} · {status} · {recent} · 已耗时 {elapsed} 秒",
                    f"近 30 秒 CLI 输出新增 {new_bytes} 字节。")
        self.recent_events = 0

    def line(self, channel: str, line: bytes) -> bytes | None:
        """Return the output record to retain for final response parsing and logging."""
        text = line.decode("utf-8-sig", errors="replace").strip()
        if not text:
            return line
        if channel == "stderr":
            self.emit("diagnostic", f"{self.backend} stderr", text)
            return line
        try:
            event = json.loads(text)
        except ValueError:
            self.emit("diagnostic", f"{self.backend} 输出", text)
            return line
        if not isinstance(event, dict):
            return line
        if self.backend == "qodercli":
            if event.get("type") == "stream_event":
                return self.qoder_partial(event)
            self.flush_model_output(time.monotonic(), force=True)
            self.qoder_event(event)
        elif self.backend == "codexcli":
            self.codex_event(event)
        return line

    def qoder_partial(self, event: dict) -> bytes | None:
        part = event.get("event")
        if event.get("parent_tool_use_id") or not isinstance(part, dict):
            return
        kind = part.get("type")
        now = time.monotonic()
        if kind == "message_start":
            self.flush_model_output(now, force=True)
            self.model_text.clear()
            self.published_model_text = ""
            self.model_stop_reason = None
            return
        if kind == "message_delta":
            if isinstance(delta := part.get("delta"), dict) and isinstance(reason := delta.get("stop_reason"), str):
                self.model_stop_reason = reason
            return
        if kind == "message_stop":
            self.flush_model_output(now, force=True)
            if self.model_stop_reason == "end_turn" and self.model_text:
                # With partial messages enabled, Qoder can send completed blocks in place of a full reply.
                completed = {"type": "assistant", "session_id": event.get("session_id"),
                             "message": {"stop_reason": "end_turn", "content": "".join(self.model_text)},
                             "source": "qoder_stream"}
                return (json.dumps(completed, ensure_ascii=False) + "\n").encode("utf-8")
            return
        if kind == "content_block_start":
            block, text_kind = part.get("content_block"), "text"
        elif kind == "content_block_delta":
            block, text_kind = part.get("delta"), "text_delta"
        else:
            return
        if isinstance(block, dict) and block.get("type") == text_kind and isinstance(text := block.get("text"), str):
            self.model_text.append(text)
            if self.model_output_due is None:
                self.model_output_due = now + 0.6
        return None

    def flush_model_output(self, now: float, *, force: bool = False) -> None:
        if self.model_output_due is None or (not force and now < self.model_output_due):
            return
        # Redact across token boundaries before emitting the new suffix to the Web log.
        visible = redact_log("".join(self.model_text))
        previous = self.published_model_text
        addition = visible[len(previous):] if visible.startswith(previous) else visible
        self.published_model_text, self.model_output_due = visible, None
        for offset in range(0, len(addition), 8000):
            self.emit("model_delta", "模型输出 · 实时", addition[offset:offset + 8000])

    def qoder_event(self, event: dict) -> None:
        kind = event.get("type")
        message = event.get("message")
        if kind in ("assistant", "user") and isinstance(message, dict):
            content = message.get("content")
            if kind == "assistant" and isinstance(content, str):
                self.emit("model", "模型进度", content)
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict):
                        self.qoder_block(block, assistant=kind == "assistant", result=event.get("tool_use_result"))
        elif kind in ("tool_use", "tool_result", "reasoning_summary"):
            self.qoder_block(event, assistant=True)
        elif kind == "system" and event.get("subtype") == "init":
            self.emit("runtime", "Qoder 会话已启动", _render_payload(event.get("model")))
        elif kind == "result" and event.get("is_error"):
            self.emit("diagnostic", "Qoder 返回错误", _render_payload(event.get("errors") or event.get("result")))
        elif kind == "error":
            self.emit("diagnostic", "Qoder 返回错误", _render_payload(event.get("message")))

    def qoder_block(self, block: dict, *, assistant: bool, result: object = None) -> None:
        kind = block.get("type")
        if kind == "tool_use" and assistant:
            label = _tool_title(str(block.get("name") or "工具"), block.get("input"))
            if tool_id := block.get("id"):
                self.tools[str(tool_id)] = label
                self.pending_tools[str(tool_id)] = label
            self.emit("tool", label, _render_payload(block.get("input")))
        elif kind == "tool_result":
            tool_id = str(block.get("tool_use_id"))
            label = self.tools.get(tool_id, str(block.get("name") or "工具"))
            self.pending_tools.pop(tool_id, None)
            status = "失败" if block.get("is_error") else "结果"
            detail = _render_payload(block.get("content")) or _render_payload(result)
            self.emit("tool_result", f"{label} · {status}", detail)
        elif kind == "text" and assistant and isinstance(block.get("text"), str):
            self.emit("model", "模型进度", block["text"])
        elif kind == "reasoning_summary" and assistant:
            self.emit("model", "模型推理摘要", _render_payload(block.get("summary") or block.get("text")))

    def codex_event(self, event: dict) -> None:
        event_type = event.get("type")
        if event_type in ("error", "turn.failed"):
            self.emit("diagnostic", "Codex 返回错误", _render_payload(event.get("message") or event.get("error")))
            return
        if event_type == "turn.started":
            self.emit("runtime", "Codex 已开始处理请求", None)
            return
        item = event.get("item")
        if event_type not in ("item.started", "item.completed") or not isinstance(item, dict):
            return
        kind, finished = item.get("type"), event_type == "item.completed"
        if kind in ("web_search", "mcp_tool_call", "command_execution"):
            if kind == "web_search":
                action = item.get("action")
                data = action if isinstance(action, dict) else item
                title = _tool_title("网页检索", data if data.get("query") or not item.get("query") else item)
                result = item.get("result") or item.get("results")
            elif kind == "mcp_tool_call":
                title = _tool_title(f"{item.get('server', 'MCP')}.{item.get('tool', 'tool')}", item.get("arguments"))
                result = item.get("result") or item.get("error")
            else:
                title = str(item.get("command") or "命令")
                result = item.get("aggregated_output")
            if tool_id := item.get("id"):
                if finished:
                    self.pending_tools.pop(str(tool_id), None)
                else:
                    self.pending_tools[str(tool_id)] = title
            detail = _render_payload(result if finished else item.get("arguments") or item.get("action"))
            self.emit("tool_result" if finished else "tool", f"{title} · {'完成' if finished else '开始'}", detail)
        elif finished and kind == "agent_message":
            self.emit("model", "模型进度", _render_payload(item.get("text")))
        elif finished and kind == "reasoning":
            # Codex exec JSON labels its user-facing reasoning summaries as reasoning items.
            self.emit("model", "模型推理摘要", _render_payload(item.get("text")))


def _stop_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], timeout=5,
                           capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, check=False)
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    if process.poll() is None:
        process.kill()
    process.wait(timeout=5)


def run_streaming(command: list[str], payload: bytes, cwd: Path, timeout: float, backend: str,
                  runtime: RunRuntime | None, batch_stop: threading.Event | None = None) -> subprocess.CompletedProcess:
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    process = subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               **options)
    pending = Queue()
    output = {"stdout": bytearray(), "stderr": bytearray()}
    stream = AgentStream(backend, runtime) if runtime else None

    def read_pipe(channel, pipe):
        try:
            with pipe:
                for line in pipe:
                    pending.put((channel, line))
        finally:
            pending.put((channel, None))

    def send_prompt():
        try:
            with process.stdin:
                process.stdin.write(payload)
        except (BrokenPipeError, OSError):
            pass

    for channel in output:
        threading.Thread(target=read_pipe, args=(channel, getattr(process, channel)), daemon=True).start()
    threading.Thread(target=send_prompt, daemon=True).start()
    start = time.monotonic()
    heartbeat = start + 30
    output_size = 0
    last_output_size = 0
    stop_reason = None
    drain_until = None
    open_pipes = len(output)
    try:
        while open_pipes or process.poll() is None:
            now = time.monotonic()
            if stream:
                stream.flush_model_output(now)
            if process.poll() is None:
                if (batch_stop is not None and batch_stop.is_set()) or (runtime and runtime.interruption_requested()):
                    stop_reason = "interrupt"
                elif now >= start + timeout:
                    stop_reason = "timeout"
                if stop_reason:
                    _stop_process(process)
                elif stream and now >= heartbeat:
                    stream.heartbeat(now, int(now - start), output_size - last_output_size)
                    last_output_size = output_size
                    heartbeat = now + 30
            if process.poll() is not None:
                if drain_until is None:
                    drain_until = now + 5
                elif now >= drain_until:
                    raise AgentError(f"{backend} 已退出，但子进程仍占用输出管道")
            try:
                channel, line = pending.get(timeout=0.2)
            except Empty:
                continue
            if line is None:
                open_pipes -= 1
            else:
                output_size += len(line)
                record = stream.line(channel, line) if stream else line
                if record is not None:
                    output[channel].extend(record)
    finally:
        _stop_process(process)
    if stream:
        stream.flush_model_output(time.monotonic(), force=True)
    stdout, stderr = bytes(output["stdout"]), bytes(output["stderr"])
    if stop_reason == "interrupt":
        raise AttemptInterrupted(stdout, stderr)
    if stop_reason == "timeout":
        raise subprocess.TimeoutExpired(command, timeout, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
