import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic import BaseModel

from eda_agent import workflow
from eda_agent.agent_backends import QoderCLI, run_structured
from eda_agent.agent_stream import AgentStream
from eda_agent.document_review import DocumentRound, RequirementsDraft
from eda_agent.run_runtime import RunRuntime, current_runtime
from eda_agent.spec import DesignError
from eda_agent.web import Job, JobManager, parse_run_request


class Answer(BaseModel):
    ok: bool


def wait_for(check, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(0.03)
    raise AssertionError("condition was not reached")


def request(output):
    return parse_run_request({"project": "demo", "output": str(output), "task": "检查项目", "autonomy": 3})


class AgentLogTests(unittest.TestCase):
    def test_tool_result_keeps_the_search_query_and_public_text(self):
        events = []
        runtime = RunRuntime(lambda *_: None, lambda: None, lambda: False, lambda *event: events.append(event))
        stream = AgentStream("qodercli", runtime)
        messages = [
            {"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Verifying the package"},
                {"type": "thinking", "thinking": "internal"},
                {"type": "tool_use", "id": "s1", "name": "WebSearch", "input": {"query": "STM32F103C8T6 LCSC"}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "s1", "content": [{"type": "text", "text": "LCSC C8734"}]},
                {"type": "text", "text": "input prompt"},
            ]}},
        ]
        for message in messages:
            stream.line("stdout", json.dumps(message).encode())
        self.assertEqual([event[0] for event in events], ["model", "tool", "tool_result"])
        self.assertIn("STM32F103C8T6 LCSC", events[-1][1])
        self.assertEqual(events[-1][2], "LCSC C8734")

    def test_heartbeat_reports_waiting_tools_and_visible_activity(self):
        events = []
        runtime = RunRuntime(lambda *_: None, lambda: None, lambda: False, lambda *event: events.append(event))
        stream = AgentStream("qodercli", runtime)

        def receive(event):
            stream.line("stdout", json.dumps(event).encode("utf-8"))

        stream.heartbeat(time.monotonic(), 30, 0)
        self.assertIn("等待 CLI 会话启动事件", events[-1][1])
        receive({"type": "system", "subtype": "init"})
        receive({"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "private"}]}})
        stream.heartbeat(time.monotonic(), 60, 100)
        self.assertIn("会话已启动，等待首条可见输出", events[-1][1])
        self.assertIn("近 30 秒无新可见事件", events[-1][1])
        self.assertIn("100 字节", events[-1][2])
        self.assertNotIn("private", str(events))

        receive({"type": "tool_use", "id": "s1", "name": "WebSearch", "input": {"query": "ADS8688"}})
        stream.heartbeat(time.monotonic(), 90, 40)
        self.assertIn("等待工具结果 · WebSearch · ADS8688", events[-1][1])
        self.assertIn("收到 1 条", events[-1][1])
        stream.heartbeat(time.monotonic(), 120, 0)
        self.assertIn("等待工具结果", events[-1][1])
        self.assertIn("无新可见事件", events[-1][1])

        receive({"type": "tool_result", "tool_use_id": "s1", "content": "datasheet"})
        stream.heartbeat(time.monotonic(), 150, 70)
        self.assertIn("最近活动 · WebSearch · ADS8688 · 结果", events[-1][1])
        self.assertNotIn("等待工具结果", events[-1][1])

    def test_qoder_visible_text_is_published_before_final_result(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            script = root / "agent.py"
            script.write_text("""
import json
import sys
import time
from pathlib import Path

assert '--include-partial-messages' in sys.argv
sys.stdin.read()

def emit(event):
    print(json.dumps({"type": "stream_event", "session_id": "demo", "event": event}), flush=True)

emit({"type": "message_start"})
emit({"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "hidden content"}})
for text in ('{"ok": ', 'true}'):
    emit({"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}})

deadline = time.monotonic() + 5
while not Path("preview-arrived").is_file() and time.monotonic() < deadline:
    time.sleep(0.02)
assert Path("preview-arrived").is_file()
emit({"type": "message_delta", "delta": {"stop_reason": "end_turn"}})
emit({"type": "message_stop"})
print(json.dumps({"type": "result", "subtype": "success", "session_id": "demo",
                  "result": '{"truncated": {"ok": true}'}), flush=True)
""", encoding="utf-8")
            events = []

            def event(kind, message, detail):
                events.append((kind, message, detail))
                if kind == "model_delta":
                    (root / "preview-arrived").touch()

            runtime = RunRuntime(lambda *_: None, lambda: None, lambda: False, event)
            token = current_runtime.set(runtime)
            try:
                backend = QoderCLI((sys.executable, "-u", str(script)), None, timeout=7, max_retries=0)
                answer = run_structured(backend, "prompt", Answer, cwd=root, schema=root / "schema.json",
                                        response_file=root / "answer.json", log=root / "agent.log")
            finally:
                current_runtime.reset(token)
            self.assertTrue(answer.ok)
            self.assertEqual([detail for kind, _, detail in events if kind == "model_delta"], ['{"ok": true}'])
            self.assertNotIn("hidden content", str(events))
            self.assertNotIn("hidden content", (root / "agent.log").read_text(encoding="utf-8"))

    def test_incremental_output_redacts_a_quoted_secret_across_batches(self):
        events = []
        runtime = RunRuntime(lambda *_: None, lambda: None, lambda: False, lambda *event: events.append(event))
        stream = AgentStream("qodercli", runtime)
        for text in ('{"authorization": "Bearer ', 'private ', 'credential', '", "ok": true}'):
            event = {"type": "stream_event", "event": {"type": "content_block_delta",
                     "delta": {"type": "text_delta", "text": text}}}
            stream.line("stdout", json.dumps(event).encode("utf-8"))
            stream.flush_model_output(time.monotonic(), force=True)
        shown = "".join(detail for kind, _, detail in events if kind == "model_delta")
        self.assertIn("[已隐藏]", shown)
        self.assertIn('"ok": true', shown)
        self.assertNotIn("private", shown)
        self.assertNotIn("credential", shown)

    def test_pause_stops_a_running_ai_call_and_resume_reuses_its_retry_slot(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            script = root / "agent.py"
            script.write_text("""
import json
import sys
import time
from pathlib import Path

sys.stdin.read()
print(json.dumps({"type": "assistant", "message": {"content": [
    {"type": "tool_use", "id": "s1", "name": "WebSearch",
     "input": {"query": "STM32F103C8T6 LCSC", "token": "private-value"}},
]}}), flush=True)
marker = Path("first-attempt")
if not marker.exists():
    marker.touch()
    time.sleep(30)
print(json.dumps({"type": "result", "subtype": "success", "result": {"ok": True}}), flush=True)
""", encoding="utf-8")

            def prepare_project(state):
                output = state["inputs"].output
                output.mkdir()
                return {"project_initialized": True, "artifacts": {}}

            def write_design_requirements(state):
                output = state["inputs"].output
                backend = QoderCLI((sys.executable, "-u", str(script)), None, timeout=12, max_retries=0)
                answer = run_structured(backend, "prompt", Answer, cwd=output, schema=output / "schema.json",
                                        response_file=output / "answer.json", log=output / "agent.log")
                return {"status": "passed" if answer.ok else "failed"}

            with (patch.object(workflow, "prepare_project", prepare_project),
                  patch.object(workflow, "write_design_requirements", write_design_requirements)):
                manager = JobManager()
                try:
                    job = manager.start(request(root / "project"))
                    logs = wait_for(lambda: [line for line in job.detailed_events(0, "write_design_requirements")["events"]
                                             if line["kind"] == "tool"])
                    self.assertIn("STM32F103C8T6 LCSC", logs[0]["message"])
                    self.assertNotIn("private-value", logs[0]["detail"])
                    self.assertFalse((job.output / "answer.json").exists())
                    wait_for((job.output / "first-attempt").exists)
                    manager.control(job.id, "pause")
                    wait_for(lambda: job.status == "paused")
                    with self.assertRaises(DesignError):
                        manager.delete(job.id)
                    manager.control(job.id, "resume")
                    self.assertTrue(job.completed.wait(12))
                    self.assertEqual(job.status, "passed", job.reason)
                    log = (job.output / "agent.log").read_text(encoding="utf-8")
                    self.assertIn("attempt 1/1: interrupted by run control", log)
                    self.assertIn("attempt 1/1: exit code 0", log)
                finally:
                    manager.close()

    def test_pause_drains_parallel_agents_before_resuming_queued_work(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            script = root / "agent.py"
            script.write_text("""
import json
import re
import sys
import time
from pathlib import Path

part = re.search(r"BATCH-(\\d+)", sys.stdin.read())[1]
marker = Path(f"started-{part}")
if part in {"2", "3"} and not marker.exists():
    marker.touch()
    time.sleep(30)
marker.touch()
print(json.dumps({"type": "assistant", "message": {"content": "segment complete"}}), flush=True)
print(json.dumps({"type": "result", "subtype": "success", "result": {"ok": True}}), flush=True)
""", encoding="utf-8")

            def prepare_project(state):
                state["inputs"].output.mkdir()
                return {"project_initialized": True, "artifacts": {}}

            def write_design_requirements(state):
                inputs = state["inputs"]
                calls = DocumentRound(inputs.output, inputs.output, "文档第 1/1 轮", inputs.review_progress, False,
                                      max_parallel_agents=2)
                backend = QoderCLI((sys.executable, "-u", str(script)), None, timeout=12, max_retries=0)

                def run(items, key, title):
                    return calls.call(backend, Answer, "draft", f"BATCH-{items[0]}", {}, part=key, title=title)

                answers = calls.run_batches([((i,), f"part-{i}", f"分段 {i}/4") for i in range(1, 5)], run)
                return {"status": "passed" if all(answer.ok for answer in answers) else "failed"}

            with (patch.object(workflow, "prepare_project", prepare_project),
                  patch.object(workflow, "write_design_requirements", write_design_requirements)):
                manager = JobManager()
                try:
                    job = manager.start(request(root / "project"))
                    wait_for(lambda: all((job.output / f"started-{i}").exists() for i in (2, 3)))
                    self.assertTrue((job.output / "draft-parts" / "part-1.sha256").exists())
                    manager.control(job.id, "pause")
                    wait_for(lambda: job.status == "paused")
                    self.assertEqual(job.active_ai_attempts, 0)
                    self.assertFalse((job.output / "started-4").exists())
                    manager.control(job.id, "resume")
                    self.assertTrue(job.completed.wait(12))
                    self.assertEqual(job.status, "passed", job.reason)
                    for i in range(1, 5):
                        log = (job.output / "draft-parts" / f"part-{i}.log").read_text(encoding="utf-8")
                        self.assertEqual(log.count("attempt 1/1: exit code 0"), 1)
                        self.assertEqual("interrupted by run control" in log, i in (2, 3))
                    messages = job.detailed_events(0, "write_design_requirements")["events"]
                    self.assertEqual({message["message"].split(" · ")[-2] for message in messages
                                      if message["kind"] == "model"}, {f"分段 {i}/4" for i in range(1, 5)})
                finally:
                    manager.close()


class RetryAndHistoryTests(unittest.TestCase):
    def test_stage_retry_restores_approved_state_and_files_after_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            history = root / "history.sqlite3"
            entries = []

            def prepare_project(state):
                entries.append("prepare")
                state["inputs"].output.mkdir()
                return {"project_initialized": True, "artifacts": {}, "attempts": []}

            def write_design_requirements(state):
                entries.append("requirements")
                (state["inputs"].output / "approved.txt").write_text("approved", encoding="utf-8")
                draft = RequirementsDraft(purpose="purpose", overview="overview", items=[
                    {"category": "功能需求", "name": "采样", "target": "要求", "verification": "验证"},
                ], open_questions=[])
                return {"requirements": draft, "reviewed_requirements_text": "accepted"}

            def load_schematic(state):
                entries.append("load")
                return {}

            def write_design_proposal(state):
                entries.append("proposal")
                output = state["inputs"].output
                self.assertEqual(state["requirements"].items[0].name, "采样")
                self.assertEqual(state["reviewed_requirements_text"], "accepted")
                self.assertEqual((output / "approved.txt").read_text(encoding="utf-8"), "approved")
                (output / "approved.txt").write_text("changed during proposal", encoding="utf-8")
                if not output.name.endswith("-retry"):
                    return {"status": "error", "failed_stage": "write_design_proposal", "reason": "timeout"}
                return {"status": "passed"}

            with (patch.object(workflow, "prepare_project", prepare_project),
                  patch.object(workflow, "write_design_requirements", write_design_requirements),
                  patch.object(workflow, "load_schematic", load_schematic),
                  patch.object(workflow, "write_design_proposal", write_design_proposal),
                  patch("eda_agent.workflow_checkpoints.find_tools", return_value=(Path(sys.executable), root)),
                  patch("eda_agent.workflow_checkpoints.configured_agents", return_value={})):
                first = JobManager(history_path=history)
                try:
                    old = first.start(request(root / "project"))
                    self.assertTrue(old.completed.wait(12))
                    self.assertEqual(old.status, "error")
                finally:
                    first.close()

                restored = JobManager(history_path=history)
                try:
                    prior = restored.get(old.id)
                    self.assertEqual(prior.reason, "timeout")
                    self.assertTrue(prior.snapshot()["events"])
                    retry = restored.retry(prior.id, "write_design_proposal")
                    self.assertTrue(retry.completed.wait(12))
                    self.assertEqual(retry.status, "passed", retry.reason)
                    self.assertEqual(entries, ["prepare", "requirements", "load", "proposal", "proposal"])
                    restored.delete(old.id)
                    self.assertTrue((old.output / "approved.txt").is_file())
                    self.assertTrue((retry.output / "summary.json").is_file())
                finally:
                    restored.close()

            after_delete = JobManager(history_path=history)
            try:
                self.assertEqual([job.id for job in after_delete.list()], [retry.id])
            finally:
                after_delete.close()

    def test_previous_service_active_record_is_recovered_as_interrupted(self):
        with tempfile.TemporaryDirectory() as temp:
            history = Path(temp) / "history.sqlite3"
            manager = JobManager(history_path=history)
            job = Job(request(Path(temp) / "project"), store=manager.store)
            job.status, job.started = "running", time.time()
            job.persist()
            inputs = job.request.to_inputs(job.add_event, job.set_stage)
            job.enter_stage("prepare_project", {"inputs": inputs})
            job.set_stage("write_design_requirements")
            manager.close()

            def finish(job, inputs):
                job.apply_state({"status": "passed"})

            recovered = JobManager(finish, history_path=history)
            try:
                snapshot = recovered.get(job.id).snapshot()
                self.assertEqual(snapshot["status"], "interrupted")
                self.assertEqual(snapshot["failed_stage"], "write_design_requirements")
                self.assertEqual(snapshot["resume_stage"], "prepare_project")
                self.assertTrue(snapshot["finished"])
                retry = recovered.control(job.id, "resume")
                self.assertTrue(retry.completed.wait(12))
                self.assertEqual(retry.retry_stage, "prepare_project")
                self.assertEqual(retry.status, "passed")
            finally:
                recovered.close()


if __name__ == "__main__":
    unittest.main()
