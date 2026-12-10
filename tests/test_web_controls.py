import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic import BaseModel

from eda_agent import sexp, workflow
from eda_agent.agent_backends import QoderCLI, run_structured
from eda_agent.agent_stream import AgentStream
from eda_agent.run_runtime import RunRuntime, current_runtime
from eda_agent.materials import ImportedPart, MaterialLibrary, footprint_signature
from eda_agent.schematic_ai import PartEvidence
from eda_agent.schematic_blocks import BlockPlan, BlockReply, MaterialReply
from eda_agent.schematic_drawing import CompactDrawing
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.spec import AgentOutputLimit, DesignError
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

            def load_schematic(state):
                return {}

            def edit_schematic_with_ai(state):
                output = state["inputs"].output
                backend = QoderCLI((sys.executable, "-u", str(script)), None, timeout=12, max_retries=0)
                answer = run_structured(backend, "prompt", Answer, cwd=output, schema=output / "schema.json",
                                        response_file=output / "answer.json", log=output / "agent.log")
                return {"status": "passed" if answer.ok else "failed"}

            with (patch.object(workflow, "prepare_project", prepare_project),
                  patch.object(workflow, "load_schematic", load_schematic),
                  patch.object(workflow, "edit_schematic_with_ai", edit_schematic_with_ai)):
                manager = JobManager()
                try:
                    job = manager.start(request(root / "project"))
                    logs = wait_for(lambda: [line for line in job.detailed_events(0, "edit_schematic_with_ai")["events"]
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


class RetryAndHistoryTests(unittest.TestCase):
    def test_legacy_blank_retry_enters_blocks_and_web_resume_keeps_completed_work(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            history = root / "history.sqlite3"
            output = root / "original"
            manager = JobManager(history_path=history)
            old = Job(request(output), store=manager.store)
            project = stage_schematic_project("demo", output, None)
            (output / "reports").mkdir()
            (output / "reports/schematic-design.json").write_text("{}", encoding="utf-8")
            symbol_path = output / "libraries" / "r.kicad_sym"
            footprint_path = output / "libraries" / "r.pretty" / "r.kicad_mod"
            footprint_path.parent.mkdir(parents=True)
            symbol = sexp.parse('(symbol "R" (property "LCSC Part" "C1") (symbol "R_0_1" '
                                '(pin passive line (at 0 0 0) (length 2.54) (name "~") (number "1"))))')
            footprint = sexp.parse('(footprint "R" (property "LCSC Part" "C1"))')
            sexp.write(symbol_path, sexp.node("kicad_symbol_lib", symbol))
            sexp.write(footprint_path, footprint)
            library = workflow.Library(root, None)
            materials = MaterialLibrary(output, library)
            part = ImportedPart("C1", "R", "lcsc_C1:R", "lcsc_C1:R0603", symbol, symbol_path,
                                footprint_path, footprint_signature(footprint))
            materials.parts[part.code] = part
            materials.register(part)
            evidence = PartEvidence(refs=["R1"], lcsc_part="C1", mpn="R", datasheet_url="https://maker.example/r.pdf",
                                    ratings="fixture", pin_mapping="fixture", package_and_pads="fixture").model_dump()
            old.enter_stage("edit_schematic_with_ai", {
                "inputs": old.request.to_inputs(old.add_event, old.set_stage), "project_initialized": True,
                "artifacts": {"schematic": project.primary.as_posix()}, "schematic_project": project,
                "snapshot": project.snapshot(), "library": library, "materials": materials,
                "schematic_design": {"materials": {"C1": evidence}},
            })
            old.status, old.failed_stage, old.finished = "error", "edit_schematic_with_ai", time.time()
            old.persist()
            manager.close()

            plan = BlockPlan.model_validate({"interface": "BUS", "decisions": [], "blocks": [
                {"id": name, "title": name, "scope": name, "shared": ["BUS"], "copies": 1,
                 "channels_per_copy": 1, "first_channel": 1} for name in ("source", "load")
            ]})
            drawing = CompactDrawing.model_validate({
                "placements": [{"ref": "R1", "part": "C1", "value": "1k", "x": 70, "y": 70, "rotation": 0}],
                "nets": [{"name": "BUS", "pins": [["R1", "1"]], "shared": True}], "no_connects": [],
            })
            failed_sheet = None

            def draw(_backend, context, _folder, destination, _attempt):
                nonlocal failed_sheet
                self.assertEqual(context["part_evidence"]["C1"], evidence)
                if context["block"]["id"] == "load":
                    saved = (destination / "blocks/source-01.kicad_sch").read_bytes()
                    if failed_sheet is None:
                        failed_sheet = saved
                        raise AgentOutputLimit("native Qoder output limit after resume failed")
                    self.assertEqual(saved, failed_sheet)
                    self.assertIn("native Qoder output limit", context["findings"][0])
                return BlockReply(drawing=drawing, missing_materials=[], summary="complete")

            def edit_schematic_with_ai(state):
                raise AssertionError("legacy edit")

            def review_schematic(state):
                return {"status": "passed"}

            manager = JobManager(history_path=history)
            try:
                with (patch("eda_agent.workflow_checkpoints.find_tools", return_value=(Path(sys.executable), root)),
                      patch("eda_agent.workflow_checkpoints.configured_agents", return_value={
                          "agent_backends": {"schematic_design": QoderCLI(("qoder",), "auto")}, "max_schematic_rounds": 1}),
                      patch.object(workflow, "plan_blocks", return_value=plan) as planned,
                      patch.object(workflow, "source_block", return_value=MaterialReply(reuse=["C1"], materials=[], missing=[])) as sourced,
                      patch.object(workflow, "draw_block", side_effect=draw),
                      patch.object(workflow, "edit_schematic_with_ai", edit_schematic_with_ai),
                      patch.object(workflow, "review_schematic", review_schematic)):
                    first = manager.control(old.id, "resume")
                    self.assertTrue(first.completed.wait(12))
                    self.assertEqual(first.status, "failed", first.reason)
                    self.assertIn("plan_schematic_blocks", first.log_stages)
                    resumed = manager.control(first.id, "resume")
                    self.assertTrue(resumed.completed.wait(12))
                    self.assertEqual(resumed.retry_stage, "draw_function_block")
                    self.assertEqual(resumed.status, "passed", resumed.reason)
                    self.assertEqual(sourced.call_count, 2)
                    self.assertEqual(planned.call_args.args[3], {"C1": evidence})
                    self.assertTrue((resumed.output / footprint_path.relative_to(output)).is_file())
            finally:
                manager.close()

    def test_plan_retry_restores_rejected_response(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            history = root / "history.sqlite3"
            manager = JobManager(history_path=history)
            old = Job(request(root / "original"), store=manager.store)
            state = {"inputs": old.request.to_inputs(old.add_event, old.set_stage),
                     "project_initialized": True, "artifacts": {}}
            plan_path = Path("reports/blocks/plan.json")
            draft = old.output / plan_path
            draft.parent.mkdir(parents=True)
            old.enter_stage("plan_schematic_blocks", state)
            draft.write_text('{"blocks": []}', encoding="utf-8")
            old.failed_stage = "plan_schematic_blocks"
            old.enter_stage("summarize", {**state, "status": "error", "failed_stage": old.failed_stage})
            old.status, old.finished = "error", time.time()
            old.persist()
            manager.close()

            def finish(restored):
                self.assertNotIn("status", restored)
                self.assertNotIn("failed_stage", restored)
                self.assertEqual((restored["inputs"].output / plan_path).read_bytes(), draft.read_bytes())
                return {"status": "passed"}

            manager = JobManager(history_path=history)
            try:
                with (patch("eda_agent.workflow_checkpoints.find_tools", return_value=(Path(sys.executable), root)),
                      patch("eda_agent.workflow_checkpoints.configured_agents", return_value={}),
                      patch("eda_agent.web.build_workflow") as build):
                    build.return_value.invoke.side_effect = finish
                    retry = manager.control(old.id, "resume")
                    self.assertTrue(retry.completed.wait(12))
                    self.assertEqual(retry.status, "passed", retry.reason)
                    build.assert_called_once_with("plan_schematic_blocks")
            finally:
                manager.close()

    def test_stage_retry_restores_draft_and_files_after_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            history = root / "history.sqlite3"
            entries = []

            def prepare_project(state):
                entries.append("prepare")
                state["inputs"].output.mkdir()
                return {"project_initialized": True, "artifacts": {}, "attempts": []}

            def load_schematic(state):
                entries.append("load")
                return {}

            def edit_schematic_with_ai(state):
                entries.append("edit")
                (state["inputs"].output / "draft.txt").write_text("drawing", encoding="utf-8")
                return {"schematic_design": {"summary": "first drawing"}, "schematic_draft": 1}

            def review_schematic(state):
                entries.append("review")
                output = state["inputs"].output
                self.assertEqual(state["schematic_design"]["summary"], "first drawing")
                self.assertEqual((output / "draft.txt").read_text(encoding="utf-8"), "drawing")
                (output / "draft.txt").write_text("changed during review", encoding="utf-8")
                if not output.name.endswith("-retry"):
                    return {"status": "error", "failed_stage": "review_schematic", "reason": "timeout"}
                return {"status": "passed"}

            with (patch.object(workflow, "prepare_project", prepare_project),
                  patch.object(workflow, "edit_schematic_with_ai", edit_schematic_with_ai),
                  patch.object(workflow, "load_schematic", load_schematic),
                  patch.object(workflow, "review_schematic", review_schematic),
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
                    retry = restored.retry(prior.id, "review_schematic")
                    self.assertTrue(retry.completed.wait(12))
                    self.assertEqual(retry.status, "passed", retry.reason)
                    self.assertEqual(entries, ["prepare", "load", "edit", "review", "review"])
                    restored.delete(old.id)
                    self.assertTrue((old.output / "draft.txt").is_file())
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
            job.set_stage("edit_schematic_with_ai")
            manager.close()

            def finish(job, inputs):
                job.apply_state({"status": "passed"})

            recovered = JobManager(finish, history_path=history)
            try:
                snapshot = recovered.get(job.id).snapshot()
                self.assertEqual(snapshot["status"], "interrupted")
                self.assertEqual(snapshot["failed_stage"], "edit_schematic_with_ai")
                self.assertEqual(snapshot["resume_stage"], "prepare_project")
                self.assertTrue(snapshot["finished"])
                retry = recovered.control(job.id, "resume")
                self.assertTrue(retry.completed.wait(12))
                self.assertEqual(retry.retry_stage, "prepare_project")
                self.assertEqual(retry.status, "passed")
            finally:
                recovered.close()

    def test_store_deduplicates_blobs_gcs_on_delete_and_restores_draft(self):
        from eda_agent.web_store import RunStore

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            history = root / "history.sqlite3"
            out1 = root / "run1"
            (out1 / "reports").mkdir(parents=True)
            (out1 / "reports/draft.json").write_text('{"round":1}', encoding="utf-8")
            (out1 / "reports/review.json").write_text(
                json.dumps({"status": "in_progress", "attempt": 1, "rounds": [{"round": 1}]}), encoding="utf-8"
            )
            store = RunStore(history)
            try:
                store.save({"id": "r1", "created": 1.0, "project": "demo", "external": False, "started": 1.0,
                            "finished": 2.0, "status": "interrupted", "stage": "s", "stage_key": "review_schematic",
                            "log_stages": [], "retry_stage": None, "parent_run": None,
                            "failed_stage": "review_schematic", "reason": "stop", "summary": None,
                            "output": str(out1), "request": None})
                store.capture("r1", "review_schematic", {"project_initialized": True}, out1)
                store.save({"id": "r2", "created": 2.0, "project": "demo", "external": False, "started": 2.0,
                            "finished": 3.0, "status": "interrupted", "stage": "s", "stage_key": "review_schematic",
                            "log_stages": [], "retry_stage": None, "parent_run": None,
                            "failed_stage": "review_schematic", "reason": "stop", "summary": None,
                            "output": str(out1), "request": None})
                store.capture("r2", "review_schematic", {"project_initialized": True}, out1)
                self.assertEqual(store.db.execute("SELECT COUNT(*) FROM blobs").fetchone()[0], 2)

                import shutil
                shutil.rmtree(out1)
                restored = root / "restored"
                store.restore("r2", "review_schematic", restored)
                self.assertEqual((restored / "reports/draft.json").read_text(encoding="utf-8"), '{"round":1}')

                # Deleting r1 keeps shared blobs referenced by r2; deleting r2 cleans orphaned blobs.
                store.delete("r1")
                self.assertEqual(store.db.execute("SELECT COUNT(*) FROM blobs").fetchone()[0], 2)
                store.delete("r2")
                self.assertEqual(store.db.execute("SELECT COUNT(*) FROM blobs").fetchone()[0], 0)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
