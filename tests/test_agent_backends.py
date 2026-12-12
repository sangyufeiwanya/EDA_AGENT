import json
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pydantic import BaseModel

from eda_agent.agent_backends import (_TIMEOUT_RETRY_GUIDANCE, AgentBackend, CodexCLI, DEFAULT_TIMEOUT, QoderCLI,
                                      extract_json_object, load_stage_backends, read_config, run_structured)
from eda_agent.run_runtime import RunRuntime, current_runtime
from eda_agent.spec import AgentError, AgentResearchLoop, AgentTimeout, AgentUnavailable, DesignError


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

    def test_qoder_credit_exhaustion_does_not_consume_retries(self):
        quota_envelope = json.dumps({
            "type": "result",
            "subtype": "error_during_execution",
            "is_error": True,
            "error_code": "112",
            "errors": ['inference.remoteChat.stream failed (403): {"pricingUrl":"https://qoder.com/pricing?client=qoder"}'],
            "error_message": '{"pricingUrl":"https://qoder.com/pricing?client=qoder"}',
        }, ensure_ascii=False).encode("utf-8")
        backend = QoderCLI(("qoder",), "auto", max_retries=10)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = subprocess.CompletedProcess([], 1, quota_envelope, b"")
            with patch("eda_agent.agent_backends.subprocess.run", return_value=result) as call:
                with self.assertRaisesRegex(AgentUnavailable, "工作区模型额度已耗尽"):
                    run_structured(backend, "validate", Answer, cwd=root, schema=root / "schema.json",
                                   response_file=root / "answer.json", log=root / "review.log")
            call.assert_called_once()
            self.assertIn(b"pricingUrl", (root / "review.log").read_bytes())

        other_error = json.dumps({
            "type": "result",
            "subtype": "error_during_execution",
            "is_error": True,
            "error_code": "500",
            "errors": ["temporary failure"],
        }).encode("utf-8")
        self.assertIsNone(backend.unavailable_reason(other_error, b""))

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

    def test_timeout_retry_appends_timeout_guidance(self):
        calls = 0

        def fake_run(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls <= 2:
                raise subprocess.TimeoutExpired("fake", kwargs["timeout"])
            return completed()

        result, run, _cwd = self.run_backend(FakeBackend(['{"ok": true}'], timeout=30, max_retries=2), fake_run)
        self.assertTrue(result.ok)
        self.assertEqual(run.call_count, 3)
        guidance = _TIMEOUT_RETRY_GUIDANCE.encode("utf-8")
        self.assertNotIn(guidance, run.call_args_list[0].kwargs["input"])
        self.assertEqual(run.call_args_list[1].kwargs["input"].count(guidance), 1)
        self.assertEqual(run.call_args_list[2].kwargs["input"].count(guidance), 1)
        self.assertIn("smallest coherent", _TIMEOUT_RETRY_GUIDANCE)
        self.assertIn("Report unresolved evidence honestly", _TIMEOUT_RETRY_GUIDANCE)

    def test_repeated_timeout_raises_agent_error(self):
        def fake_run(*args, **kwargs):
            raise subprocess.TimeoutExpired("fake", kwargs["timeout"])

        with self.assertRaises(AgentTimeout) as caught:
            self.run_backend(FakeBackend([]), fake_run)
        self.assertIsInstance(caught.exception, AgentError)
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

    def test_qoder_retries_transient_native_crash_even_with_zero_retries(self):
        backend = QoderCLI(("qoder",), "auto", max_retries=0)
        success = completed(stdout=b'{"type":"result","subtype":"success","result":{"ok":true}}\n', returncode=0)
        crash = subprocess.CompletedProcess([], 3221226505, b"", b"")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch("eda_agent.agent_backends.subprocess.run", side_effect=[crash, crash, success]) as run:
                answer = run_structured(backend, "prompt", Answer, cwd=root, schema=root / "schema.json",
                                        response_file=root / "draft.json", log=root / "draft.log")
            self.assertTrue(answer.ok)
            self.assertEqual(run.call_count, 3)

            with patch("eda_agent.agent_backends.subprocess.run", side_effect=[crash, crash, crash]) as run:
                with self.assertRaisesRegex(AgentError, "3221226505"):
                    run_structured(backend, "prompt", Answer, cwd=root, schema=root / "schema.json",
                                   response_file=root / "draft2.json", log=root / "draft2.log")
            self.assertEqual(run.call_count, 3)

            normal_fail = completed(stdout=b"error", returncode=1)
            with patch("eda_agent.agent_backends.subprocess.run", return_value=normal_fail) as run:
                with self.assertRaisesRegex(AgentError, "code 1"):
                    run_structured(backend, "prompt", Answer, cwd=root, schema=root / "schema.json",
                                   response_file=root / "draft3.json", log=root / "draft3.log")
            self.assertEqual(run.call_count, 1)

    def test_qoder_recovers_valid_result_when_libuv_teardown_crashes(self):
        backend = QoderCLI(("qoder",), "auto", max_retries=0)
        envelope = b'{"type":"result","subtype":"success","result":{"ok":true}}\n'
        cases = (
            (3221226505, b""),
            (1, b"Assertion failed: !(handle->flags & UV_HANDLE_CLOSING), file src\\win\\async.c, line 76\n"),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for idx, (code, stderr) in enumerate(cases):
                with self.subTest(code=code):
                    proc = subprocess.CompletedProcess([], code, envelope, stderr)
                    with patch("eda_agent.agent_backends.subprocess.run", return_value=proc) as run:
                        answer = run_structured(backend, "prompt", Answer, cwd=root, schema=root / "schema.json",
                                                response_file=root / f"draft_{idx}.json", log=root / f"draft_{idx}.log")
                    self.assertTrue(answer.ok)
                    self.assertEqual(run.call_count, 1)

    def test_zero_retries_stops_after_the_first_failed_attempt(self):
        backend = FakeBackend(["not json", '{"ok": true}'], max_retries=0)
        with self.assertRaises(DesignError):
            self.run_backend(backend, [completed()])
        self.assertEqual(backend.replies, ['{"ok": true}'])

    def test_repeated_invalid_json_raises_design_error(self):
        with self.assertRaises(DesignError) as caught:
            self.run_backend(FakeBackend(["nope", "still nope"]), lambda *args, **kwargs: completed())
        self.assertIn("invalid fake response", str(caught.exception))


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
            '[stages.schematic_design]\n\n[stages.schematic_review]\ntimeout = 900\n'
        )
        with patch("eda_agent.agent_backends.resolve_command", return_value=("codex",)):
            backends = load_stage_backends(path, ("schematic_design", "schematic_review"))
        self.assertEqual(backends["schematic_design"].timeout, 600)
        self.assertEqual(backends["schematic_review"].timeout, 900)

    def test_default_timeout_applies_without_configuration(self):
        path = self.write_config('backend = "codexcli"\n')
        with patch("eda_agent.agent_backends.resolve_command", return_value=("codex",)):
            backends = load_stage_backends(path, ("schematic_design",))
        self.assertEqual(backends["schematic_design"].timeout, DEFAULT_TIMEOUT)
        self.assertEqual(DEFAULT_TIMEOUT, 900)


    def test_retry_precedence_and_schematic_round_limit(self):
        path = self.write_config(
            'backend = "qodercli"\nmax_schematic_rounds = 6\nmax_retries = 1\n'
            '[backends.qodercli]\nmax_retries = 2\n[stages.schematic_review]\nmax_retries = 0\n'
        )
        with patch("eda_agent.agent_backends.resolve_command", return_value=("qoder",)):
            backends = load_stage_backends(path, ("schematic_design", "schematic_review"))
        self.assertEqual(read_config(path)[0].max_schematic_rounds, 6)
        self.assertEqual([backend.max_retries for backend in backends.values()], [2, 0])

    def test_rejects_invalid_retry_and_round_limits(self):
        for entry in ("max_schematic_rounds = 0", "max_schematic_rounds = true", "max_retries = -1",
                      "max_schematic_rounds = 21",
                      "[stages.schematic_review]\nmax_retries = 1.5"):
            with self.subTest(entry=entry), self.assertRaises(DesignError):
                read_config(self.write_config(entry))

    def test_non_positive_timeout_is_rejected(self):
        path = self.write_config('backend = "codexcli"\ntimeout = 0\n')
        with self.assertRaises(DesignError):
            read_config(path)

    def test_qoder_caps_model_at_auto_and_rejects_ultimate(self):
        for disallowed in ("Ultimate", "ultimate", " Ultimate ", "Performance", "performance"):
            with self.subTest(disallowed=disallowed), self.assertRaises(DesignError):
                QoderCLI(("qoder",), disallowed)

        with self.assertRaises(DesignError):
            replace(QoderCLI(("qoder",), "auto"), model="Ultimate")

        for config_text in (
            'backend = "qodercli"\n[backends.qodercli]\nmodel = "Ultimate"\n',
            'backend = "codexcli"\n[backends.qodercli]\nmodel = "performance"\n',
            'backend = "codexcli"\n[stages.schematic_review]\nbackend = "qodercli"\nmodel = "ultimate"\n',
            'backend = "qodercli"\n[stages.schematic_review]\nmodel = "Ultimate"\n',
        ):
            with self.subTest(config_text=config_text), self.assertRaises(DesignError):
                read_config(self.write_config(config_text))

        override_path = self.write_config('backend = "qodercli"\n')
        with patch("eda_agent.agent_backends.resolve_command", return_value=("fake",)):
            with self.assertRaises(DesignError):
                load_stage_backends(override_path, ("schematic_design",), model_override="Ultimate")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            schema = root / "schema.json"
            schema.write_text("{}", encoding="utf-8")
            response = root / "out.json"
            for configured, expected in ((None, "auto"), ("auto", "auto"), ("Auto", "auto"),
                                         ("Efficient", "Efficient"), ("Fast", "Fast")):
                with self.subTest(configured=configured):
                    backend = QoderCLI(("qoder",), configured)
                    command, _ = backend.invocation("prompt", schema, response)
                    model_idx = command.index("--model")
                    self.assertEqual(command[model_idx + 1], expected)

        codex = CodexCLI(("codex",), "gpt-5")
        self.assertEqual(codex.model, "gpt-5")

    def test_qoder_maps_thinking_controls_to_reasoning_effort_for_auto_model(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            schema = root / "schema.json"
            schema.write_text("{}", encoding="utf-8")
            response = root / "out.json"

            for model in (None, "auto", "Auto"):
                with self.subTest(case="disabled", model=model):
                    cmd, _ = QoderCLI(("qoder",), model, thinking_mode="disabled").invocation("p", schema, response)
                    self.assertNotIn("--thinking", cmd)
                    self.assertNotIn("--thinking-budget", cmd)
                    self.assertEqual(cmd[cmd.index("--reasoning-effort") + 1], "low")

            for budget, expected_effort in ((512, "low"), (2048, "low"), (4096, "medium"), (8192, "medium"), (16384, "high")):
                with self.subTest(case="budget", budget=budget):
                    cmd, _ = QoderCLI(("qoder",), "auto", thinking_budget=budget).invocation("p", schema, response)
                    self.assertNotIn("--thinking-budget", cmd)
                    self.assertEqual(cmd[cmd.index("--reasoning-effort") + 1], expected_effort)

            cmd_plain, _ = QoderCLI(("qoder",), "auto").invocation("p", schema, response)
            self.assertNotIn("--thinking", cmd_plain)
            self.assertNotIn("--thinking-budget", cmd_plain)
            self.assertNotIn("--reasoning-effort", cmd_plain)

            for explicit in ("Efficient", "Fast"):
                with self.subTest(case="explicit", model=explicit):
                    cmd_dis, _ = QoderCLI(("qoder",), explicit, thinking_mode="disabled").invocation("p", schema, response)
                    self.assertEqual(cmd_dis[cmd_dis.index("--thinking") + 1], "disabled")
                    self.assertNotIn("--reasoning-effort", cmd_dis)

                    cmd_bgt, _ = QoderCLI(("qoder",), explicit, thinking_budget=2048).invocation("p", schema, response)
                    self.assertEqual(cmd_bgt[cmd_bgt.index("--thinking-budget") + 1], "2048")
                    self.assertNotIn("--reasoning-effort", cmd_bgt)

    def test_qoder_long_thinking_does_not_abort_native_session(self):
        from eda_agent.agent_stream import AgentStream

        events = []
        runtime = RunRuntime(lambda *_: None, lambda: None, lambda: False,
                             lambda kind, msg, detail: events.append((kind, msg, detail)))
        stream = AgentStream("qodercli", runtime)
        for part in (
            {"type": "message_start"},
            {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "x" * 150_750}},
            {"type": "message_stop"},
            {"type": "message_start"},
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": '{"ok":true}'}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        ):
            event = {"type": "stream_event", "event": part}
            visible = stream.line("stdout", (json.dumps(event) + "\n").encode())
        self.assertEqual(json.loads(visible)["message"]["content"], '{"ok":true}')
        self.assertFalse(any(kind == "diagnostic" for kind, _, _ in events))

    def test_qoder_native_limit_resumes_once_then_restarts_with_current_context(self):
        cap = b'{"type":"result","stop_reason":"max_tokens","session_id":"block-session"}'
        good = b'{"type":"result","subtype":"success","result":{"ok":true}}'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch("eda_agent.agent_backends.subprocess.run", side_effect=[
                subprocess.CompletedProcess([], 1, cap, b""),
                subprocess.CompletedProcess([], 1, b"", b"session not found"),
                subprocess.CompletedProcess([], 0, good, b""),
            ]) as cli:
                result = run_structured(QoderCLI(("qoder",), "auto", max_retries=2), "CURRENT_BLOCK_CONTEXT", Answer,
                                        cwd=root, schema=root / "schema.json",
                                        response_file=root / "answer.json", log=root / "out.log")
            self.assertTrue(result.ok)
            first, resumed, fresh = cli.call_args_list
            self.assertNotIn("--no-session-persistence", first.args[0])
            self.assertNotIn("--context-window", first.args[0])
            self.assertEqual(resumed.args[0][-2:], ["--resume", "block-session"])
            self.assertNotIn(b"CURRENT_BLOCK_CONTEXT", resumed.kwargs["input"])
            self.assertIn(b"JSON Schema:", resumed.kwargs["input"])
            self.assertIn(b'"properties"', resumed.kwargs["input"])
            self.assertIn(b"Do not omit mandatory fields", resumed.kwargs["input"])
            self.assertNotIn("--resume", fresh.args[0])
            self.assertIn(b"CURRENT_BLOCK_CONTEXT", fresh.kwargs["input"])


if __name__ == "__main__":
    unittest.main()
