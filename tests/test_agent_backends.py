import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pydantic import BaseModel

from eda_agent.agent_backends import (AgentBackend, CodexCLI, DEFAULT_TIMEOUT, QoderCLI, extract_json_object,
                                      load_stage_backends, read_config, run_structured)
from eda_agent.document_review import RequirementsDraft, draft_and_review
from eda_agent.run_runtime import RunRuntime, current_runtime
from eda_agent.spec import AgentError, AgentResearchLoop, AgentUnavailable, DesignError


class Answer(BaseModel):
    ok: bool


class BackendResponseTests(unittest.TestCase):
    def test_codex_credit_exhaustion_does_not_consume_retries(self):
        stdout = (b'{"type":"error","message":"Your workspace is out of credits."}\n'
                  b'{"type":"turn.failed","error":{"message":"Your workspace is out of credits."}}\n')
        backend = CodexCLI(("codex",), None, max_retries=10)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = subprocess.CompletedProcess([], 1, stdout, b"")
            with patch("eda_agent.agent_backends.subprocess.run", return_value=result) as call:
                with self.assertRaisesRegex(AgentUnavailable, "工作区模型额度已耗尽"):
                    run_structured(backend, "validate", Answer, cwd=root, schema=root / "schema.json",
                                   response_file=root / "answer.json", log=root / "review.log")
            call.assert_called_once()
            self.assertIn(b"out of credits", (root / "review.log").read_bytes())

    def test_malformed_outer_json_is_never_replaced_with_a_child_object(self):
        malformed = '{"items": [{"category": "功能需求"}}, {"category": "性能需求"}]}'
        self.assertEqual(extract_json_object(malformed), malformed)

    def test_qoder_research_stream_ends_in_result(self):
        output = '\n'.join(json.dumps(event) for event in (
            {"type": "system", "subtype": "init"},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "WebFetch"}]}},
            {"type": "result", "subtype": "success", "result": {"answer": "source"}},
        ))
        backend = QoderCLI(("qoder",), None, material_research=True)
        self.assertEqual(json.loads(backend.response(output.encode(), Path("unused.json"))), {"answer": "source"})


class FakeBackend(AgentBackend):
    name = "fake"
    executable_env = "EDA_FAKE_CLI"
    windows_executables = ()
    unix_executables = ()
    npm_entry = Path("fake.js")

    def __init__(self, replies: list[str | Exception], timeout: float = 30.0, max_retries: int = 1):
        super().__init__(command=("fake",), model=None, timeout=timeout, max_retries=max_retries)
        self.replies = list(replies)
        self.prompts: list[str] = []

    def invocation(self, prompt: str, schema: Path, response_file: Path) -> tuple[list[str], str]:
        self.prompts.append(prompt)
        return ["fake"], "prompt"

    def response(self, stdout: bytes, response_file: Path) -> str:
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def completed(stdout: bytes = b"", returncode: int = 0) -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=b"")


class RunStructuredTests(unittest.TestCase):
    def test_old_qoder_cli_falls_back_to_message_stream_without_spending_a_retry(self):
        rejected = subprocess.CompletedProcess([], 1, b"", b"error: unknown option '--include-partial-messages'\n")
        success = subprocess.CompletedProcess([], 0,
            b'{"type":"result","subtype":"success","result":{"ok":true}}\n', b"")
        runtime = RunRuntime(lambda *_: None, lambda: None, lambda: False, lambda *_: None)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            token = current_runtime.set(runtime)
            try:
                with patch("eda_agent.agent_backends.run_streaming", side_effect=[rejected, success]) as run:
                    answer = run_structured(QoderCLI(("qoder",), None, max_retries=0), "prompt", Answer,
                                            cwd=root, schema=root / "schema.json",
                                            response_file=root / "answer.json", log=root / "agent.log")
            finally:
                current_runtime.reset(token)
            self.assertTrue(answer.ok)
            self.assertIn("--include-partial-messages", run.call_args_list[0].args[0])
            self.assertNotIn("--include-partial-messages", run.call_args_list[1].args[0])

    def run_backend(self, backend: FakeBackend, fake_run):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        with patch("eda_agent.agent_backends.subprocess.run", side_effect=fake_run) as run:
            result = run_structured(backend, "prompt", Answer, cwd=cwd, schema=cwd / "schema.json",
                                    response_file=cwd / "draft.json", log=cwd / "draft.log", role="role")
        return result, run, cwd

    def test_timeout_retries_once_then_succeeds(self):
        calls = []

        def fake_run(*args, **kwargs):
            calls.append(kwargs["timeout"])
            if len(calls) == 1:
                raise subprocess.TimeoutExpired("fake", kwargs["timeout"])
            return completed()

        result, run, cwd = self.run_backend(FakeBackend(['{"ok": true}'], timeout=42), fake_run)
        self.assertTrue(result.ok)
        self.assertEqual(calls, [42, 42])
        log = (cwd / "draft.log").read_text(encoding="utf-8")
        self.assertIn("attempt 1/2: timed out after 42s", log)
        self.assertIn("attempt 2/2: exit code 0", log)

    def test_repeated_timeout_raises_agent_error(self):
        def fake_run(*args, **kwargs):
            raise subprocess.TimeoutExpired("fake", kwargs["timeout"])

        with self.assertRaises(AgentError) as caught:
            self.run_backend(FakeBackend([]), fake_run)
        self.assertEqual(str(caught.exception), "fake timed out after 2 attempts of 30s, see draft.log")

    def test_timeout_log_records_both_attempts(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)

        def fake_run(*args, **kwargs):
            raise subprocess.TimeoutExpired("fake", kwargs["timeout"], output=b"partial")

        backend = FakeBackend([])
        with patch("eda_agent.agent_backends.subprocess.run", side_effect=fake_run):
            with self.assertRaises(AgentError):
                run_structured(backend, "prompt", Answer, cwd=cwd, schema=cwd / "schema.json",
                               response_file=cwd / "draft.json", log=cwd / "draft.log", role="role")
        log = (cwd / "draft.log").read_text(encoding="utf-8")
        self.assertEqual(log.count("timed out after 30s"), 2)
        self.assertIn("partial", log)

    def test_prose_before_json_is_extracted(self):
        reply = '我将根据用户需求补全方案。\r\n{"ok": true}\r\n以上为完整结论。'
        result, run, cwd = self.run_backend(FakeBackend([reply]), lambda *args, **kwargs: completed())
        self.assertTrue(result.ok)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(json.loads((cwd / "draft.json").read_text(encoding="utf-8")), {"ok": True})

    def test_invalid_json_retries_within_same_call(self):
        backend = FakeBackend(["not json", '```json\n{"ok": true}\n```'])
        result, run, cwd = self.run_backend(backend, lambda *args, **kwargs: completed())
        self.assertTrue(result.ok)
        self.assertEqual(run.call_count, 2)
        self.assertIn(b"$: Invalid JSON", run.call_args_list[1].kwargs["input"])
        self.assertEqual(backend.replies, [])
        self.assertEqual(json.loads((cwd / "draft.json").read_text(encoding="utf-8")), {"ok": True})

    def test_configured_retries_share_one_budget_across_failure_types(self):
        backend = FakeBackend(["not json", '{"ok": true}'], max_retries=3)
        result, run, cwd = self.run_backend(backend, [subprocess.TimeoutExpired("fake", 30),
                                                      completed(returncode=1), completed(), completed()])
        self.assertTrue(result.ok)
        self.assertEqual(run.call_count, 4)
        log = (cwd / "draft.log").read_text(encoding="utf-8")
        self.assertIn("attempt 2/4: exit code 1", log)
        self.assertIn("attempt 4/4: exit code 0", log)

    def test_nonzero_exit_honors_configured_retry_limit(self):
        for max_retries in (0, 10):
            with self.subTest(max_retries=max_retries):
                max_attempts = 1 + max_retries
                backend = FakeBackend([], max_retries=max_retries)
                fake_run = Mock(return_value=completed(stdout=b"backend error", returncode=1))
                with self.assertRaises(AgentError) as caught:
                    self.run_backend(backend, fake_run)
                self.assertEqual(fake_run.call_count, max_attempts)
                self.assertIn(f"exited with code 1 on attempt {max_attempts}/{max_attempts}", str(caught.exception))
                cwd = fake_run.call_args.kwargs["cwd"]
                log = (cwd / "draft.log").read_text(encoding="utf-8")
                self.assertEqual(log.count("backend error"), max_attempts)
                self.assertIn(f"attempt {max_attempts}/{max_attempts}: exit code 1", log)

    def test_qoder_changes_research_strategy_once_for_repeated_tool_calls(self):
        stdout = (b'{"type":"result","subtype":"error_during_execution","stop_reason":"tool_use",'
                  b'"errors":["Repeated tool execution was stopped. Change your prompt and continue."]}\n')
        backend = QoderCLI(("qoder",), "Fast", material_research=True, max_retries=10)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch("eda_agent.agent_backends.subprocess.run",
                       return_value=completed(stdout=stdout, returncode=1)) as run:
                with self.assertRaisesRegex(AgentResearchLoop, "重复工具调用"):
                    run_structured(backend, "prompt", Answer, cwd=root, schema=root / "schema.json",
                                   response_file=root / "draft.json", log=root / "draft.log")
            self.assertEqual(run.call_count, 2)
            self.assertNotIn(b"Use each distinct lookup at most once", run.call_args_list[0].kwargs["input"])
            self.assertIn(b"Use each distinct lookup at most once", run.call_args_list[1].kwargs["input"])

    def test_zero_retries_stops_after_the_first_failed_attempt(self):
        backend = FakeBackend(["not json", '{"ok": true}'], max_retries=0)
        with self.assertRaises(DesignError):
            self.run_backend(backend, [completed()])
        self.assertEqual(backend.replies, ['{"ok": true}'])

    def test_repeated_invalid_json_raises_design_error(self):
        with self.assertRaises(DesignError) as caught:
            self.run_backend(FakeBackend(["nope", "still nope"]), lambda *args, **kwargs: completed())
        self.assertIn("invalid fake response", str(caught.exception))


class DocumentReviewExtractionTests(unittest.TestCase):
    def test_reviewer_prose_does_not_consume_a_round(self):
        draft = json.dumps({
            "purpose": "采集", "overview": "说明",
            "items": [{"category": "功能需求", "name": "通道", "target": "16 路", "verification": "测试"}],
            "open_questions": [],
        }, ensure_ascii=False)
        review = json.dumps({"verdict": "approved", "findings": []}, ensure_ascii=False)
        backend = FakeBackend([f"已按需求完成草稿。\n{draft}", f"复核通过。\n{review}"])
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        output = Path(tmp.name) / "project"
        output.mkdir()

        def render(document, path):
            path.write_text("rendered", encoding="utf-8")
            return "rendered"

        with patch("eda_agent.agent_backends.subprocess.run", return_value=completed()):
            approved, report_path, text = draft_and_review(
                output, "design_requirements.docx", RequirementsDraft, author=backend, reviewer=backend,
                draft_instructions="draft", review_criteria="review", context={}, render=render)

        self.assertIsNotNone(approved)
        self.assertEqual(text, "rendered")
        report = json.loads((output / report_path).read_text(encoding="utf-8"))
        self.assertEqual(report["status"], "approved")
        self.assertEqual(report["approved_round"], 1)
        self.assertEqual(len(report["rounds"]), 1)


class ConfigurationTests(unittest.TestCase):
    def write_config(self, text: str) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "agents.toml"
        path.write_text(text, encoding="utf-8")
        return path

    def test_timeout_precedence(self):
        path = self.write_config(
            'backend = "codexcli"\ntimeout = 1200\n\n'
            '[backends.codexcli]\ntimeout = 600\n\n'
            '[stages.design_requirements]\n\n[stages.design_plan]\ntimeout = 900\n'
        )
        with patch("eda_agent.agent_backends.resolve_command", return_value=("codex",)):
            backends = load_stage_backends(path, ("design_requirements", "design_plan"))
        self.assertEqual(backends["design_requirements"].timeout, 600)
        self.assertEqual(backends["design_plan"].timeout, 900)

    def test_default_timeout_applies_without_configuration(self):
        path = self.write_config('backend = "codexcli"\n')
        with patch("eda_agent.agent_backends.resolve_command", return_value=("codex",)):
            backends = load_stage_backends(path, ("design_requirements",))
        self.assertEqual(backends["design_requirements"].timeout, DEFAULT_TIMEOUT)
        self.assertEqual(DEFAULT_TIMEOUT, 900)

    def test_retry_precedence_and_document_round_limit(self):
        path = self.write_config('max_document_rounds = 5\nmax_parallel_agents = 2\nmax_retries = 2\n\n'
                                 '[backends.qodercli]\nmax_retries = 4\n\n'
                                 '[stages.design_plan]\nbackend = "qodercli"\n\n'
                                 '[stages.proposal_review]\nbackend = "qodercli"\nmax_retries = 0\n')
        with patch("eda_agent.agent_backends.resolve_command", return_value=("fake",)):
            backends = load_stage_backends(path, ("design_requirements", "design_plan", "proposal_review"))
        self.assertEqual(read_config(path)[0].max_document_rounds, 5)
        self.assertEqual(read_config(path)[0].max_parallel_agents, 2)
        self.assertEqual([backend.max_retries for backend in backends.values()], [2, 4, 0])

    def test_rejects_invalid_retry_and_round_limits(self):
        for entry in ("max_document_rounds = 0", "max_document_rounds = true", "max_retries = -1",
                      "max_parallel_agents = 0", "max_parallel_agents = true",
                      "[stages.requirements_review]\nmax_retries = 1.5"):
            with self.subTest(entry=entry), self.assertRaises(DesignError):
                read_config(self.write_config(entry))

    def test_non_positive_timeout_is_rejected(self):
        path = self.write_config('backend = "codexcli"\ntimeout = 0\n')
        with self.assertRaises(DesignError):
            read_config(path)


if __name__ == "__main__":
    unittest.main()
