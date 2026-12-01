import json
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event, Lock
from types import SimpleNamespace
from unittest.mock import patch

from pydantic import ValidationError

from eda_agent import sexp
from eda_agent.agent_backends import QoderCLI, extract_json_object, run_structured
from eda_agent.design_document_sections import ProposalDraft
from eda_agent.design_plan import ComponentSelection, IntentionalNoConnect, ManufacturerEvidence
from eda_agent.document_review import (FRAMEWORK_TEXT_LIMIT, DocumentRound, RequirementsDraft,
                                       _review_document, draft_and_review)
from eda_agent.proposal_batches import (ModuleScope, ModuleSelection, ModuleWiring, ProposalChapter, ProposalOutline,
                                        _apply_wiring_patch, _chapter_wiring_problems, _complete_manufacturer_evidence,
                                        _component_registry, _power_pin_problems, _select_module, _static_proposal_feedback,
                                        _verify_module_selection, _without_sibling_pins, draft_proposal)
from eda_agent.requirement_batches import RequirementOutline, draft_requirements
from eda_agent.run_runtime import RunRuntime, current_runtime
from eda_agent.spec import AgentError, AgentOutputLimit, AgentUnavailable, DesignError, MaterialSourceUnavailable
from eda_agent.word_template import WordSection


class DocumentBatchTests(unittest.TestCase):
    backend = QoderCLI(("qoder",), None, max_retries=10)

    def test_proposal_gate_preserves_reservations_and_requires_disposition_for_unresolved_rows(self):
        outcome = "reservation"
        stages = []

        def fake_review(backend, prompt, model, **kwargs):
            payload = json.loads(prompt.rsplit("\n\n", 1)[1])
            if "assigned_excerpt" in payload:
                stages.append("section")
                return model(verdict="approved", findings=[], reservations=[])
            stages.append("global")
            self.assertIn("REQ-09", payload["unresolved_coverage"])
            item = {"location": "coverage:REQ-09", "issue": "剩余核查", "correction": "补充验证"}
            if outcome == "blocking":
                return model(verdict="revise", findings=[item])
            return model(verdict="approved", findings=[], reservations=[
                {**item, "impact": "已有余量证据，待补充样机测量"},
            ] if outcome == "reservation" else [])

        with tempfile.TemporaryDirectory() as temporary, patch(
                "eda_agent.document_review.run_structured", side_effect=fake_review):
            root = Path(temporary)
            for value, expected in (("reservation", "approved"), ("omitted", "revise"), ("blocking", "revise")):
                outcome = value
                directory = root / value
                directory.mkdir()
                verdict = _review_document(DocumentRound(root, directory, "test", None, False, 1),
                                           self.backend, "criteria", {}, "proposal",
                                           lambda: [WordSection("方案", 1, ("正文",))],
                                           dependencies=lambda _: {}, unresolved_coverage={"REQ-09": {"status": "blocked"}})
                self.assertEqual(verdict.verdict, expected)
                self.assertEqual(len(verdict.reservations), int(value == "reservation"))
                if value == "omitted":
                    self.assertIn("缺少独立影响评估", verdict.findings[0].issue)
            self.assertEqual(stages.count("global"), 3)

    def test_proposal_review_retries_only_failed_or_changed_dependencies_and_checks_consistency(self):
        sections = lambda: [WordSection("甲", 1, ("record A",)), WordSection("乙", 1, ("record B",))]
        dependencies = {"A": 1, "B": 1}
        invoked = []
        fail = {"B"}

        def fake_review(backend, prompt, model, **kwargs):
            context = json.loads(prompt.rsplit("\n\n", 1)[1])
            key = context["assigned_excerpt"][-1] if "assigned_excerpt" in context else "consistency"
            invoked.append(key)
            if key in fail:
                raise DesignError("retry this segment")
            return model(verdict="approved", findings=[])

        with tempfile.TemporaryDirectory() as temporary, patch(
                "eda_agent.document_review.run_structured", side_effect=fake_review):
            root = Path(temporary)
            first, second = root / "first", root / "second"
            first.mkdir()
            second.mkdir()

            def review(directory, *, resume=False):
                return _review_document(DocumentRound(root, directory, "test", None, resume, 1),
                                        self.backend, "criteria", {}, "rendered", sections,
                                        dependencies=lambda excerpt: {"version": dependencies[excerpt[-1]]})

            with self.assertRaisesRegex(DesignError, "retry this segment"):
                review(first)
            fail.clear()
            self.assertEqual(review(first, resume=True).verdict, "approved")
            dependencies["B"] = 2
            self.assertEqual(review(second).verdict, "approved")
            self.assertEqual(invoked, ["A", "B", "B", "consistency", "B", "consistency"])

    def test_parallel_splits_keep_runtime_and_merge_in_input_order(self):
        both_started = Barrier(2)
        first_child_done = Event()
        active = peak = 0
        lock = Lock()
        runtime = RunRuntime(lambda *_: None, lambda: None, lambda: False, lambda *_: None)

        def run(items, key, _title):
            nonlocal active, peak
            self.assertIs(current_runtime.get(), runtime)
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                if key in {"a", "b"}:
                    both_started.wait(timeout=5)
                if key == "a":
                    raise AgentOutputLimit("上限")
                if key == "b":
                    self.assertTrue(first_child_done.wait(5))
                if key == "a-1":
                    first_child_done.set()
                return items[0]
            finally:
                with lock:
                    active -= 1

        calls = DocumentRound(Path("."), Path("."), "并行测试", None, False, max_parallel_agents=2)
        token = current_runtime.set(runtime)
        try:
            self.assertEqual(calls.run_batches([((1, 2), "a", "A"), ((3,), "b", "B"), ((4,), "c", "C")], run),
                             [1, 2, 3, 4])
        finally:
            current_runtime.reset(token)
        self.assertEqual(peak, 2)

    def test_unavailable_backend_stops_running_cli_and_does_not_start_queued_work(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            script = root / "agent.py"
            script.write_text("from pathlib import Path\nimport time\nPath('running').touch()\ntime.sleep(30)\n",
                              encoding="utf-8")
            backend = QoderCLI((sys.executable, "-u", str(script)), None, timeout=8, max_retries=0)
            calls = DocumentRound(root, root, "停止分段", None, False, max_parallel_agents=2)

            def run(_items, key, title):
                if key == "fail":
                    deadline = time.monotonic() + 5
                    while not (root / "running").is_file() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue((root / "running").is_file())
                    raise AgentUnavailable("后端不可用")
                self.assertEqual(key, "slow")
                return calls.call(backend, RequirementsDraft, "draft", "draft", {}, part=key, title=title)

            with self.assertRaisesRegex(AgentUnavailable, "后端不可用"):
                calls.run_batches([((1,), "fail", "失败"), ((2,), "slow", "等待"), ((3,), "queued", "排队")], run)
            log = (root / "draft-parts" / "slow.log").read_text(encoding="utf-8")
            self.assertIn("interrupted after a parallel part failed", log)
            self.assertFalse((root / "draft-parts" / "queued.log").exists())

    def test_local_batch_failure_preserves_running_and_queued_siblings(self):
        response = RequirementsDraft(purpose="采样", overview="说明", open_questions=[], items=[
            {"category": "功能需求", "name": "测量", "target": "16 路", "verification": "检查"},
        ])
        started = []

        def respond(_backend, _prompt, _model, **options):
            stem = options["response_file"].stem
            started.append(stem)
            if stem == "fault" and started.count(stem) == 1:
                raise DesignError("补写缺少字段")
            return response

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            first, second = root / "round-01", root / "round-02"
            first.mkdir()
            second.mkdir()
            batches = [((key,), key, key) for key in ("fault", "running", "queued")]

            def run(calls):
                return calls.run_batches(batches, lambda _, key, title: calls.call(
                    self.backend, RequirementsDraft, "draft", "draft", {"key": key}, part=key, title=title))

            with patch("eda_agent.document_review.run_structured", side_effect=respond):
                with self.assertRaisesRegex(DesignError, "补写缺少字段"):
                    run(DocumentRound(root, first, "首轮", None, False, max_parallel_agents=2))
                self.assertCountEqual(started, ["fault", "running", "queued"])
                self.assertEqual(run(DocumentRound(root, second, "次轮", None, False, max_parallel_agents=2,
                                                   draft_checkpoints=(first,))), [response] * 3)
            self.assertCountEqual(started, ["fault", "fault", "running", "queued"])

    def test_output_limit_stops_the_identical_backend_retries(self):
        envelope = json.dumps({"type": "result", "is_error": True, "stop_reason": "max_tokens",
                               "subtype": "error_during_execution"}).encode("utf-8")
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            completed = subprocess.CompletedProcess([], 1, envelope, b"")
            with patch("eda_agent.agent_backends.subprocess.run", return_value=completed) as run:
                with self.assertRaisesRegex(AgentOutputLimit, "输出上限"):
                    run_structured(self.backend, "task", RequirementsDraft, cwd=root,
                                   schema=root / "schema.json", response_file=root / "draft.json", log=root / "draft.log")
            self.assertEqual(run.call_count, 1)

    def test_literal_controls_are_escaped_only_for_a_complete_object(self):
        original = '{"target":"第一行\n第二行\t数值"}'
        self.assertEqual(json.loads(extract_json_object(original)), {"target": "第一行\n第二行\t数值"})
        broken = '{"target":"第一行\n第二行'
        self.assertEqual(extract_json_object(broken), broken)

    def test_qoder_uses_the_complete_final_message_after_a_truncated_turn(self):
        partial = '{"target":"未完成\n'
        final = '{"target":"完整结论"}'
        stream = "\n".join(json.dumps(event) for event in (
            {"type": "assistant", "message": {"stop_reason": "max_tokens", "content": [
                {"type": "text", "text": partial},
            ]}},
            {"type": "assistant", "message": {"stop_reason": "end_turn", "content": [
                {"type": "text", "text": final},
            ]}},
            {"type": "assistant", "parent_tool_use_id": "child", "message": {
                "stop_reason": "end_turn", "content": [{"type": "text", "text": '{"target":"子任务"}'}],
            }},
            {"type": "result", "subtype": "success", "stop_reason": "end_turn", "result": partial + final},
        )).encode("utf-8")
        self.assertEqual(json.loads(self.backend.response(stream, Path("unused.json"))), {"target": "完整结论"})

    def test_supplied_revision_still_requires_independent_approval(self):
        supplied = RequirementsDraft(purpose="采样", overview="工程修订", open_questions=[], items=[
            {"category": "功能需求", "name": "采集", "target": "16 路", "verification": "查看时序"},
        ])

        def render(candidate, path):
            self.assertEqual(candidate, supplied)
            path.write_text(candidate.overview, encoding="utf-8")
            return candidate.overview

        def reject(_backend, prompt, model, **kwargs):
            self.assertFalse(_backend.read_workspace)
            self.assertEqual(_backend.thinking_mode, "disabled")
            self.assertIn("独立审核", kwargs["label"])
            self.assertIn(supplied.overview, prompt)
            return model(verdict="revise", findings=[{"location": "REQ-01", "issue": "时序缺失", "correction": "补齐"}])

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch("eda_agent.document_review.run_structured", side_effect=reject) as reviewer:
                draft, report, _ = draft_and_review(root, "design_requirements.md", RequirementsDraft,
                                                     author=self.backend, reviewer=replace(self.backend, model="Fast"),
                                                     draft_instructions="草稿",
                                                     review_criteria="审核", context={}, render=render, max_rounds=1,
                                                     initial_draft=supplied)
            self.assertIsNone(draft)
            reviewer.assert_called_once()
            self.assertFalse((root / "design_requirements.md").exists())
            record = json.loads((root / report).read_text(encoding="utf-8"))
            structured = root / record["rounds"][0]["structured_draft"]
            self.assertEqual(RequirementsDraft.model_validate_json(structured.read_bytes()), supplied)

    def test_technical_draft_retry_reuses_completed_parts_and_independently_reviews(self):
        candidate = RequirementsDraft(purpose="采样", overview="两段需求", open_questions=[], items=[
            {"category": "功能需求", "name": "采集", "target": "16 路", "verification": "时序"},
        ])
        started, progress = [], []

        def respond(_backend, _prompt, model, **kwargs):
            started.append(kwargs["response_file"].name)
            if model is RequirementsDraft:
                return candidate
            return model(verdict="approved", findings=[])

        def compose(calls, author, instructions, context):
            calls.call(author, RequirementsDraft, "draft", instructions, context, part="completed", title="已完成章节",
                       reuse_previous=True)
            if calls.directory.name == "round-01":
                raise DesignError("另一个章节数据缺失")
            return calls.call(author, RequirementsDraft, "draft", instructions, context, part="missing", title="补写章节",
                              reuse_previous=True)

        def render(draft, path):
            path.write_text(draft.overview, encoding="utf-8")
            return draft.overview

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch("eda_agent.document_review.run_structured", side_effect=respond):
                approved, report, _ = draft_and_review(root, "design_requirements.md", RequirementsDraft,
                                                        author=self.backend, reviewer=self.backend, draft_instructions="draft",
                                                        review_criteria="review", context={}, render=render, compose=compose,
                                                        max_rounds=2, progress=progress.append)
            self.assertEqual(approved, candidate)
            self.assertEqual(started, ["completed.json", "missing.json", "review.json"])
            self.assertTrue(any("复用已完成分段 · 上一轮检查点" in message for message in progress))
            record = json.loads((root / report).read_text(encoding="utf-8"))
            self.assertEqual([entry["verdict"] for entry in record["rounds"]], ["error", "approved"])

    def test_local_requirement_review_rewrites_one_row_and_keeps_review_record(self):
        original = RequirementsDraft(purpose="采样", overview="概述", open_questions=[], items=[
            {"category": "功能需求", "name": "通道", "target": "16 路", "verification": "检查"},
            {"category": "功能需求", "name": "输入", "target": "100 nA", "verification": "旧判据"},
        ])
        finding = {"location": "REQ-02", "issue": "缺少容差", "correction": "补齐验收判据"}
        names = []
        backend = replace(self.backend, material_research=True, thinking_budget=4000)

        def respond(agent, prompt, model, **options):
            names.append(model.__name__)
            if model.__name__ == "RequirementContent":
                self.assertFalse(agent.material_research)
                self.assertFalse(agent.read_workspace)
                self.assertEqual(agent.thinking_budget, 2048)
                context = json.loads(prompt.rsplit("\n\n", 1)[1])
                self.assertEqual(context["revision_feedback"], [finding])
                self.assertEqual(context["requirement_id"], "REQ-02")
                return model(target="100 nA", verification="误差 ≤10 nA")
            if "文档第 1/2 轮" in options["label"]:
                return model(verdict="revise", findings=[finding])
            self.assertIn("误差 ≤10 nA", prompt)
            return model(verdict="approved", findings=[])

        def render(draft, path):
            text = "\n".join(item.verification for item in draft.items)
            path.write_text(text, encoding="utf-8")
            return text

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch("eda_agent.document_review.run_structured", side_effect=respond):
                approved, report, _ = draft_and_review(root, "design_requirements.md", RequirementsDraft,
                                                       author=backend, reviewer=backend, draft_instructions="draft",
                                                       review_criteria="review", context={}, render=render,
                                                       compose=draft_requirements, initial_draft=original, max_rounds=2)
            history = json.loads((root / report).read_bytes())
            self.assertEqual(history["rounds"][0]["findings"], [finding])
        self.assertEqual(names, ["DocumentVerdict", "RequirementContent", "DocumentVerdict"])
        self.assertEqual(approved.items[0], original.items[0])
        self.assertEqual(approved.items[1].verification, "误差 ≤10 nA")

    def test_review_retries_only_the_failed_excerpt(self):
        draft = RequirementsDraft(purpose="采样", overview="概述", open_questions=[], items=[
            {"category": "功能需求", "name": "通道", "target": "16 路", "verification": "检查"},
        ])
        chunks = ["A" * 3100, "B" * 3100]
        sections = [WordSection("章节", 1, tuple(chunks))]
        started = []

        def respond(_agent, _prompt, model, **options):
            called = options["response_file"].stem
            started.append(called)
            if called == "section-02" and started.count(called) == 1:
                raise DesignError("审核分段结构校验失败")
            return model(verdict="approved", findings=[])

        def render(_draft, path):
            text = "\n".join(chunks)
            path.write_text(text, encoding="utf-8")
            return text

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch("eda_agent.document_review.run_structured", side_effect=respond):
                approved, _, _ = draft_and_review(root, "design_requirements.md", RequirementsDraft,
                                                  author=self.backend, reviewer=self.backend, draft_instructions="draft",
                                                  review_criteria="review", context={}, render=render,
                                                  compose=lambda *_: draft, sections=lambda _: sections, max_rounds=1)
            self.assertEqual(approved, draft)
        self.assertCountEqual(started, ["section-01", "section-02", "section-02", "consistency"])

    def test_review_reuses_approved_segments_with_unchanged_text(self):
        draft = RequirementsDraft(purpose="采样", overview="概述", open_questions=[], items=[
            {"category": "功能需求", "name": "通道", "target": "16 路", "verification": "检查"},
        ])
        chunks = ["A" * 3100, "B" * 3100]
        sections = [WordSection("章节", 1, tuple(chunks))]
        started = []
        finding = {"location": "章节", "issue": "A 段需补测点", "correction": "补测点"}

        def respond(_agent, _prompt, model, **options):
            called = options["response_file"].stem
            started.append(called)
            if called == "section-01":
                return model(verdict="revise", findings=[finding])
            return model(verdict="approved", findings=[])

        def render(_draft, path):
            text = "\n".join(chunks)
            path.write_text(text, encoding="utf-8")
            return text

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch("eda_agent.document_review.run_structured", side_effect=respond):
                approved, _, _ = draft_and_review(root, "design_requirements.md", RequirementsDraft,
                                                  author=self.backend, reviewer=self.backend, draft_instructions="draft",
                                                  review_criteria="review", context={}, render=render,
                                                  compose=lambda *_: draft, sections=lambda _: sections, max_rounds=2)
            self.assertIsNone(approved)
            self.assertEqual(list(json.loads((root / "reports" / "design_requirements" / "review-cache.json")
                                             .read_text(encoding="utf-8")).values()),
                             [{"reviewed": True}])
        self.assertCountEqual(started, ["section-01", "section-02", "section-01"])

    def test_long_review_divides_a_failing_batch_and_checks_cross_section_findings(self):
        draft = RequirementsDraft(purpose="采样", overview="说明", open_questions=[], items=[
            {"category": "功能需求", "name": "测量", "target": "16 路", "verification": "时序检查"},
        ])
        rows = ["采样条款" + str(i) + "示" * 1900 for i in range(1, 5)]
        sections = [WordSection("功能需求", 1, tuple(rows))]
        labels = []

        def respond(_backend, prompt, model, **kwargs):
            label = kwargs["label"]
            labels.append(label)
            if "独立起草" in label:
                return draft
            if "文档分段 1/2" in label and "子段" not in label:
                raise AgentOutputLimit("上限")
            if "跨段一致性" in label:
                return model(verdict="revise", findings=[{
                    "location": "采样条款1、3", "issue": "采样率矛盾", "correction": "统一采样率与验收值",
                }])
            return model(verdict="approved", findings=[])

        def render(_draft, path):
            path.write_bytes(b"rendered")
            return "\n".join(rows)

        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            with patch("eda_agent.document_review.run_structured", side_effect=respond):
                result, report, _ = draft_and_review(
                    output, "design_requirements.docx", RequirementsDraft, author=self.backend, reviewer=self.backend,
                    draft_instructions="draft", review_criteria="review", context={}, render=render,
                    sections=lambda _: sections, max_rounds=1)
            self.assertIsNone(result)
            self.assertFalse((output / "design_requirements.docx").exists())
            self.assertTrue(all("文档第 1/1 轮" in label for label in labels))
            self.assertEqual(len([label for label in labels if "子段" in label]), 2)
            self.assertIn("跨段一致性", labels[-1])
            record = json.loads((output / report).read_text(encoding="utf-8"))
            self.assertEqual(record["rounds"][0]["verdict"], "revise")

    def test_requirements_framework_chapters_and_synthesis_are_ordered_and_resumable(self):
        labels = []
        both_chapters_running = Barrier(2)
        chapters = [{
            "title": title, "scope": "边界",
            "entries": [{"category": "性能需求", "name": f"指标{i}", "intent": "边界"} for i in numbers],
        } for title, numbers in (("采样", range(1, 5)), ("供电", range(5, 9)))]

        def respond(backend, prompt, model, **kwargs):
            labels.append(kwargs["label"])
            payload = json.loads(prompt.rsplit("\n\n", 1)[1])
            if model.__name__ == "RequirementOutline":
                self.assertEqual(backend.thinking_budget, 2048)
                self.assertEqual(payload["framework_max_chars"], FRAMEWORK_TEXT_LIMIT)
                return model(purpose="采样", overview="基线", open_questions=[], chapters=chapters)
            if model.__name__ == "RequirementsSynthesis":
                evidence = json.loads((root / payload["chapter_draft_file"]).read_text(encoding="utf-8"))
                self.assertEqual(list(evidence["chapters"]), ["采样", "供电"])
                self.assertEqual(list(evidence["requirements"]), [f"REQ-{i:02d}" for i in range(1, 9)])
                return model(purpose="采样", overview="已整合章节",
                             edits=[{"requirement_id": "REQ-08", "field": "verification",
                                     "before": "核对边界", "after": "统一后的验收"}])
            self.assertEqual(model.__name__, "RequirementDetails")
            self.assertEqual(payload["shared_baseline"]["overview"], "基线")
            self.assertNotIn("previous_draft", payload)
            both_chapters_running.wait(timeout=5)
            return model(items=[{"requirement_id": row["requirement_id"], "target": "设置目标",
                                 "verification": "核对边界", "function": payload["chapter"]}
                                for row in reversed(payload["assigned_requirements"])])

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            calls = DocumentRound(root, root, "文档第 1/10 轮", None, False)
            with patch("eda_agent.document_review.run_structured", side_effect=respond):
                draft = draft_requirements(calls, self.backend, "draft", {})
            resumed = DocumentRound(root, root, "文档第 1/10 轮", None, True)
            with patch("eda_agent.document_review.run_structured") as invoke:
                self.assertEqual(draft_requirements(resumed, self.backend, "draft", {}), draft)
                invoke.assert_not_called()
        self.assertEqual([item.name for item in draft.items], [f"指标{i}" for i in range(1, 9)])
        self.assertEqual(draft.items[-1].verification, "统一后的验收")
        self.assertEqual(len(labels), 4)
        self.assertIn("起草步骤 1/3", labels[0])
        self.assertTrue(all("起草步骤 2/3" in label for label in labels[1:3]))
        self.assertIn("起草步骤 3/3", labels[-1])

    def test_revision_keeps_previous_req_order_and_shifts_generated_bounds(self):
        previous = RequirementsDraft.model_validate({
            "purpose": "采样", "overview": "源电阻见 REQ-03", "open_questions": [],
            "items": [
                {"category": "功能需求", "name": "输入", "target": "目标", "verification": "旧判据"},
                {"category": "环境适应性需求", "name": "环境", "target": "保持", "verification": "核对"},
            ],
            "low_current_input": {"max_burden_mv": 1, "min_source_resistance_mohm": 1,
                                  "allocated_source_error_na": 1, "basis": "预算"},
        })
        feedback = [{"location": "REQ-01、REQ-03", "issue": "缺少安全性", "correction": "新增绝缘并修改判据"}]

        def respond(_backend, prompt, model, **kwargs):
            payload = json.loads(prompt.rsplit("\n\n", 1)[1])
            if model.__name__ == "RequirementOutline":
                self.assertEqual(list(payload["previous_requirements"]), ["REQ-01", "REQ-02"])
                return model(purpose="采样", overview="源电阻见 REQ-03", open_questions=[], chapters=[
                    {"title": "环境", "scope": "保持", "previous_ids": ["REQ-02"]},
                    {"title": "采样", "scope": "修订", "previous_ids": ["REQ-01"], "entries": [
                        {"category": "安全性需求", "name": "绝缘", "intent": "保护"},
                    ]},
                ])
            if model.__name__ == "RequirementsSynthesis":
                evidence = json.loads((root / payload["chapter_draft_file"]).read_text(encoding="utf-8"))
                self.assertEqual(evidence["generated_bound_ids"], {"low_current_input": "REQ-04"})
                return model(purpose="采样", overview=evidence["baseline"]["overview"], edits=[
                    {"requirement_id": "REQ-01", "field": "verification", "before": "旧判据", "after": "修改后的判据"},
                ])
            self.assertEqual(payload["generated_bound_ids"], {"low_current_input": "REQ-04"})
            self.assertEqual(payload["revision_feedback"][0]["location"], "REQ-01、REQ-04")
            return model(items=[
                {"requirement_id": row["requirement_id"],
                 "target": (prior or {}).get("target", "绝缘"),
                 "verification": (prior or {}).get("verification", "检查")}
                for row in payload["assigned_requirements"]
                for prior in [payload["previous_rows"].get(row["requirement_id"])]
            ])

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            calls = DocumentRound(root, root, "文档第 4/10 轮", None, False)
            with patch("eda_agent.document_review.run_structured", side_effect=respond):
                draft = draft_requirements(calls, self.backend, "draft", {
                    "previous_draft": previous.model_dump(mode="json"), "revision_feedback": feedback,
                })
        self.assertEqual([item.name for item in draft.items], ["输入", "环境", "绝缘"])
        self.assertEqual(draft.items[1], previous.items[1])
        self.assertEqual(draft.items[0].verification, "修改后的判据")
        self.assertEqual(draft.numbered_items()[-1][0], "REQ-04")
        self.assertEqual(draft.overview, "源电阻见 REQ-04")

    def test_synthesis_output_limit_reuses_completed_chapters_and_keeps_blockers(self):
        accepted_text = "完整条款" * 400
        labels = []

        def respond(_backend, prompt, model, **kwargs):
            labels.append(kwargs["label"])
            payload = json.loads(prompt.rsplit("\n\n", 1)[1])
            if model.__name__ == "RequirementOutline":
                return model(purpose="采样", overview="共用参数",
                             open_questions=["器件范围已核实", "源电阻待证实", "核对 ADC 封装尺寸"], chapters=[{
                    "title": "前端", "scope": "供电和采集", "entries": [
                        {"category": "功能需求", "name": "输入", "intent": "采样"},
                    ],
                }])
            if model.__name__ == "RequirementDetails":
                return model(items=[{"requirement_id": "REQ-01", "target": accepted_text, "verification": "检查"}])
            if model.__name__ == "RequirementsSynthesis":
                self.assertLessEqual(len(payload["chapter_digest"]["前端"][0]["target"]), 160)
                raise AgentOutputLimit("汇总输出上限")
            self.assertEqual(model.__name__, "RequirementsSummary")
            self.assertNotIn("chapter_draft_file", payload)
            return model(purpose="采样", overview="简要汇总", resolved_questions=[1], proposal_check_questions=[3],
                         proposal_checks=["核对复用引脚"])

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            calls = DocumentRound(root, root, "文档第 2/10 轮", None, False)
            with patch("eda_agent.document_review.run_structured", side_effect=respond):
                draft = draft_requirements(calls, self.backend, "draft", {})
            resume = DocumentRound(root, root, "文档第 2/10 轮", None, True)
            with patch("eda_agent.document_review.run_structured") as invoke:
                self.assertEqual(draft_requirements(resume, self.backend, "draft", {}), draft)
                invoke.assert_not_called()
        self.assertEqual(draft.items[0].target, accepted_text)
        self.assertEqual(draft.open_questions, ["源电阻待证实"])
        self.assertEqual(draft.proposal_checks, ["核对 ADC 封装尺寸", "核对复用引脚"])
        self.assertEqual(len(labels), 4)
        self.assertIn("简要汇总", labels[-1])

    def test_resume_uses_only_the_current_rounds_recorded_draft(self):
        old = RequirementsDraft(purpose="旧稿", overview="旧内容", open_questions=[], items=[{
            "category": "功能需求", "name": "采集", "target": "旧值", "verification": "检查",
        }])
        new = old.model_copy(update={"overview": "新汇总"})

        def render(draft, path):
            path.write_text(draft.overview, encoding="utf-8")
            return draft.overview

        for registered in (False, True):
            with self.subTest(registered=registered), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                review_folder = root / "reports" / "design_requirements"
                directory = review_folder / "round-01"
                directory.mkdir(parents=True)
                (directory / "draft.json").write_text(old.model_dump_json(), encoding="utf-8")
                (directory / "design_requirements.docx").write_bytes(b"old candidate")
                entry = {"round": 1, "verdict": "error", "findings": []}
                if registered:
                    entry["structured_draft"] = (directory / "draft.json").relative_to(root).as_posix()
                (review_folder / "review.json").write_text(json.dumps({
                    "attempt": 1, "status": "error", "rounds": [entry],
                }), encoding="utf-8")
                with patch("eda_agent.document_review.run_structured",
                           side_effect=lambda _backend, _prompt, model, **_kwargs: model(verdict="approved", findings=[])):
                    result, _, _ = draft_and_review(
                        root, "design_requirements.md", RequirementsDraft, author=self.backend, reviewer=self.backend,
                        draft_instructions="draft", review_criteria="review", context={}, render=render,
                        compose=lambda *_args: new, resume=True,
                    )
                self.assertEqual(result, old if registered else new)

    def test_frameworks_reject_overlong_prose(self):
        with self.assertRaisesRegex(ValidationError, f"最多 {FRAMEWORK_TEXT_LIMIT} 字"):
            RequirementOutline(purpose="采样", overview="长" * FRAMEWORK_TEXT_LIMIT, open_questions=[],
                               chapters=[{
                                   "title": "采样", "scope": "输入", "entries": [
                                       {"category": "性能需求", "name": "速率", "intent": "采样"},
                                   ],
                               }])
        with self.assertRaisesRegex(ValidationError, f"最多 {FRAMEWORK_TEXT_LIMIT} 字"):
            ProposalOutline(summary="采样", shared_nets=[], modules=[
                {"name": str(i), "scope": "长" * 150, "requirement_ids": ["REQ-01"]}
                for i in range(FRAMEWORK_TEXT_LIMIT // 150 + 1)
            ])

    def test_requirement_framework_checks_source_resistance_units_before_chapter_calls(self):
        frame = {
            "purpose": "采样", "overview": "采集电流", "open_questions": [],
            "chapters": [{"title": "输入", "scope": "采样和验收" * 30, "entries": [
                {"category": "性能需求", "name": "输入", "intent": "误差边界"},
            ]}],
        }
        bounds = {"max_burden_mv": 5, "allocated_source_error_na": 1}
        with self.assertRaisesRegex(ValidationError, "500 nA"):
            RequirementOutline(**frame, low_current_input={**bounds, "min_source_resistance_mohm": 1e7,
                                                           "basis": "取源内阻下限 10 kΩ"})
        with self.assertRaisesRegex(ValidationError, "500 nA，超过分配"):
            RequirementOutline(**frame, low_current_input={**bounds, "min_source_resistance_megohms": 0.01,
                                                           "basis": "取源内阻下限 10 kΩ"})
        valid = RequirementOutline(**frame, low_current_input={**bounds, "min_source_resistance_megohms": 5,
                                                               "basis": "取源内阻下限 5 MΩ"})
        self.assertEqual(valid.low_current_input.source_error_na, 1)

    def test_extra_chapter_rows_are_ignored_and_only_missing_ids_are_rewritten(self):
        repaired_ids = []
        logs = []

        def respond(_backend, prompt, model, **_options):
            context = json.loads(prompt.rsplit("\n\n", 1)[1])
            if model.__name__ == "RequirementOutline":
                return model(purpose="采样", overview="基线", open_questions=[], chapters=[{
                    "title": "采集", "scope": "输入与采样", "entries": [
                        {"category": "功能需求", "name": "输入", "intent": "采集"},
                        {"category": "性能需求", "name": "采样率", "intent": "速率"},
                    ],
                }])
            if model.__name__ == "RequirementDetails":
                return model(items=[
                    {"requirement_id": "req-1", "target": "16 路", "verification": "检查通道"},
                    {"requirement_id": "REQ-38", "target": "程序生成的条目", "verification": "忽略"},
                ])
            if model.__name__ == "RequirementContent":
                self.assertFalse(_backend.read_workspace)
                self.assertFalse(_backend.material_research)
                self.assertEqual(_backend.thinking_budget, 2048)
                repaired_ids.extend(row["requirement_id"] for row in context["assigned_requirements"])
                return model(target="1 kSPS", verification="测量速率")
            self.assertFalse(_backend.material_research)
            self.assertEqual(_backend.thinking_budget, 2048)
            return model(purpose="采样", overview="汇总")

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            calls = DocumentRound(root, root, "文档第 1/10 轮", logs.append, False)
            with patch("eda_agent.document_review.run_structured", side_effect=respond):
                draft = draft_requirements(calls, replace(self.backend, material_research=True), "draft", {})
        self.assertEqual(repaired_ids, ["REQ-02"])
        self.assertEqual([item.target for item in draft.items], ["16 路", "1 kSPS"])
        self.assertTrue(any("忽略未分配条款 REQ-38" in event for event in logs))


    def test_proposal_joins_declared_net_fragments_and_rejects_other_module_pins(self):
        context = {
            "layout_only": False,
            "approved_requirement_items": {"REQ-01": {"target": "采样"}},
        }
        overview = dict(summary="电路", block_diagram=["A → B"], power_tree=["24 V → A"],
                        power_sequence="序列", power_circuit="稳压", grounding="参考", pcb_layout="分区",
                        environment="室内", ancillary_design=dict.fromkeys((
                            "reliability", "emc", "testability", "manufacturability", "maintainability", "safety", "cost"
                        ), "说明"))
        labels = []
        wrong_ref = False
        reject_prepared_patch = False
        synthesis_limit = False
        selection_started = Barrier(2)
        wiring_started = Barrier(2)
        source = {"datasheet_url": "https://manufacturer.example/data/part.pdf", "package": "SMD",
                  "ratings_reference": "Table 1", "pinout_reference": "Figure 1", "package_reference": "Drawing 1"}

        def respond(backend, prompt, model, **kwargs):
            labels.append(kwargs["label"])
            payload = json.loads(prompt.rsplit("\n\n", 1)[1])
            if model.__name__ == "ProposalOutline":
                self.assertEqual(payload["framework_max_chars"], FRAMEWORK_TEXT_LIMIT)
                if "framework_issue" in payload:
                    self.assertIn("SIGNAL_CH1..CH16、CAN1_H/L、CAN1_TX_RX", payload["framework_issue"])
                    names = ["SIGNAL"]
                else:
                    names = ["SIGNAL_CH1..CH16", "CAN1_H/L", "CAN1_TX_RX"]
                return model(summary="电路框架", modules=[
                    {"name": scope, "scope": "功能", "requirement_ids": ["REQ-01"]} for scope in ("A", "B")
                ], shared_nets=[{"name": name, "purpose": "接口", "modules": ["A", "B"]} for name in names])
            if model.__name__ == "DraftModuleSelection":
                self.assertIn(1 if payload["assigned_module"]["name"] == "A" else 2,
                              payload["new_reference_numbers"]["examples"])
                selection_started.wait(timeout=5)
                ref = "R1" if payload["assigned_module"]["name"] == "A" else "C1"
                return model(circuit=f"{ref}用于接口", components=[
                    {"ref": ref, "part": ref, "value": ref, "lcsc_part": "C1234" if ref == "R1" else "C1235",
                     "reason": f"{ref}用于接口",
                     "evidence": None if backend.material_research and ref == "R1" else source}
                ])
            if model.__name__ == "DraftPartEvidenceBatch":
                self.assertEqual([part["lcsc_part"] for part in payload["assigned_parts"]], ["C1234"])
                return model(parts=[{"lcsc_part": "C1234", "evidence": source}])
            if model.__name__ == "PreparedChapterRepair":
                self.assertEqual(payload["assigned_module"]["name"], "A")
                self.assertEqual(payload["shared_interface_contracts"],
                                 [{"name": "SIGNAL", "purpose": "接口", "modules": ["A", "B"]}])
                self.assertIn("缺少跨模块网络 SIGNAL", payload["chapter_issues"][0])
                return model(circuit="R1用于接口", critical_connections=[{
                    "name": "SIGNAL", "purpose": "接口",
                    "endpoints": [{"ref": "R1", "pin": "99" if reject_prepared_patch else "1"}],
                }], intentional_no_connects=[], controller_pins=[], interface_pins=[])
            if model.__name__ in {"WiringDraft", "ModuleWiring"}:
                ref = payload["assigned_parts"][0]["ref"]
                self.assertEqual(payload["known_nets"], {"SIGNAL": "接口"})
                self.assertFalse(backend.read_workspace)
                self.assertEqual(backend.material_research, "pin_questions" in payload)
                self.assertNotIn("evidence", payload["assigned_parts"][0])
                self.assertEqual(len(payload["manufacturer_evidence"]), 1)
                if "pin_questions" in payload:
                    self.assertEqual(payload["pin_questions"], [{"ref": "C2", "pin": "1", "question": "接法"}])
                if "pin_issues" in payload:
                    self.assertEqual(ref, "R1")
                    self.assertEqual(payload["pin_issues"], ["缺少连接或 NC R1.1", "符号中没有这些引脚 R1.99"])
                elif "pin_questions" not in payload:
                    wiring_started.wait(timeout=5)
                pin = "1"
                if "imported_symbol_pins" in payload:
                    self.assertEqual(payload["imported_symbol_pins"][ref],
                                     [{"unit": 1, "number": "1", "name": "Signal", "type": "passive"}])
                    if ref == "R1" and "pin_issues" not in payload:
                        pin = "99"
                extra = {}
                if ref == "C2" and "imported_symbol_pins" in payload and model.__name__ == "WiringDraft":
                    extra["missing_evidence"] = [{"ref": "C2", "pin": "1", "question": "接法"},
                                                 {"ref": "C2", "pin": "1", "question": "重复"},
                                                 {"ref": "D9", "pin": "1", "question": "其他器件"},
                                                 {"ref": "C2", "pin": "99", "question": "不存在的脚号"}]
                return model(critical_connections=[{"name": "SIGNAL", "purpose": "接口", "endpoints": [
                    {"ref": "D1" if wrong_ref else ref, "pin": pin},
                ]}], intentional_no_connects=[], controller_pins=[], interface_pins=[], **extra)
            if model.__name__ == "ProposalSynthesis":
                if "简要汇总" in kwargs["label"]:
                    self.assertNotIn("chapter_draft_file", payload)
                    return model(**overview)
                evidence = json.loads((root / payload["chapter_draft_file"]).read_text(encoding="utf-8"))
                self.assertEqual([module["name"] for module in evidence["modules"]], ["A", "B"])
                self.assertEqual([pin["ref"] for pin in evidence["critical_connections"][0]["endpoints"]], ["R1", "C2"])
                self.assertEqual([row["requirement_id"] for row in evidence["coverage"]], ["REQ-01"])
                if synthesis_limit:
                    raise AgentOutputLimit("方案汇总输出上限")
                return model(**overview)
            return model(coverage=[{"requirement_id": "REQ-01", "design": "采样",
                                    "verification": "核对", "module_names": ["A", "B"]}])

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            calls = DocumentRound(root, root, "文档第 1/10 轮", None, False)
            with patch("eda_agent.document_review.run_structured", side_effect=respond):
                proposal = draft_proposal(calls, self.backend, "draft", context)
                self.assertEqual(len(labels), 8)
                self.assertIn("起草步骤 1/3", labels[0])
                self.assertIn("修正接口定义", labels[1])
                self.assertIn("需求覆盖", labels[-2])
                self.assertIn("起草步骤 3/3", labels[-1])
                self.assertEqual([pin.ref for pin in proposal.critical_connections[0].endpoints], ["R1", "C2"])
                self.assertEqual(proposal.modules[1].circuit, "C2用于接口")
                self.assertEqual(proposal.components[1].reason, "C2用于接口")
                self.assertEqual(proposal.components[1].part, "C1")
                wrong_ref = True
                with self.assertRaisesRegex(DesignError, "未分配"):
                    draft_proposal(calls, self.backend, "draft", context)
                wrong_ref, synthesis_limit = False, True
                self.assertEqual(draft_proposal(calls, self.backend, "draft", context), proposal)
                self.assertIn("简要汇总", labels[-1])
                synthesis_limit = False
                symbol = sexp.parse('(symbol "demo" (symbol "demo_1_1" '
                                    '(pin passive line (at 0 0 0) (length 2.54) (name "Signal") (number "1"))))')
                materials = SimpleNamespace(parts={item.lcsc_part: self.material(item.lcsc_part, item.part, symbol)
                                                   for item in proposal.components})
                with patch("eda_agent.proposal_batches.import_selected_part",
                           side_effect=lambda item, library: library.parts[item.lcsc_part]):
                    research = replace(self.backend, material_research=True)
                    self.assertEqual(draft_proposal(calls, research, "draft", context, materials=materials), proposal)
                self.assertTrue(any("修正引脚覆盖" in label for label in labels))
                self.assertTrue(any("定向查询" in label for label in labels))
                self.assertLess(next(i for i, label in enumerate(labels) if "厂家资料" in label),
                                next(i for i, label in enumerate(labels) if "修正引脚覆盖" in label))
                labels.clear()
                outline = ProposalOutline(summary="电路框架", modules=[
                    {"name": scope, "scope": "功能", "requirement_ids": ["REQ-01"]} for scope in ("A", "B")
                ], shared_nets=[{"name": "SIGNAL", "purpose": "接口", "modules": ["A", "B"]}])
                self.assertEqual(draft_proposal(calls, self.backend, "draft", context, initial_outline=outline), proposal)
                self.assertEqual(len(labels), 6)
                saved = root / "draft-parts" / "framework-engineering.json"
                self.assertEqual(ProposalOutline.model_validate_json(saved.read_bytes()), outline)
                chapters = [ProposalChapter(
                    name=module.name, selection=ModuleSelection(circuit=module.circuit, components=[component]),
                    wiring=ModuleWiring(critical_connections=[proposal.critical_connections[0].model_copy(
                        update={"endpoints": [pin for pin in proposal.critical_connections[0].endpoints
                                               if pin.ref == component.ref]})],
                        intentional_no_connects=[], controller_pins=[], interface_pins=[]),
                ) for module, component in zip(proposal.modules, proposal.components, strict=True)]
                labels.clear()
                with patch("eda_agent.proposal_batches.import_selected_part",
                           side_effect=lambda item, library: library.parts[item.lcsc_part]):
                    repaired = draft_proposal(calls, self.backend, "draft", context, materials=materials,
                                              initial_outline=outline, initial_chapters=chapters)
                    self.assertEqual(repaired, proposal)
                    self.assertEqual(len(labels), 2)
                    invalid = chapters[0].model_copy(update={"wiring": chapters[0].wiring.model_copy(
                        update={"critical_connections": []})})
                    with self.assertRaisesRegex(DesignError, "缺少连接或 NC"):
                        draft_proposal(calls, self.backend, "draft", context, materials=materials, initial_outline=outline,
                                       initial_chapters=[invalid, chapters[1]])
                    disconnected = invalid.model_copy(update={"wiring": invalid.wiring.model_copy(update={
                        "intentional_no_connects": [IntentionalNoConnect(ref="R1", pin="1", reason="旧稿未使用")],
                    })})
                    labels.clear()
                    repaired = draft_proposal(calls, self.backend, "draft", context, materials=materials,
                                              initial_outline=outline, initial_chapters=[disconnected, chapters[1]])
                    self.assertEqual(repaired, proposal)
                    self.assertEqual(sum("修正章节网络" in label for label in labels), 1)
                    self.assertFalse(any("器件选型" in label for label in labels))
                    reject_prepared_patch = True
                    labels.clear()
                    with self.assertRaisesRegex(AgentError, "局部接线修补仍未通过，可从本轮继续"):
                        draft_proposal(calls, self.backend, "draft", context, materials=materials,
                                       initial_outline=outline, initial_chapters=[disconnected, chapters[1]])
                    self.assertEqual(len(labels), 3)
                    labels.clear()

                    def compose_prepared(round_calls, backend, instructions, draft_context):
                        return draft_proposal(round_calls, backend, instructions, draft_context, materials=materials,
                                              initial_outline=outline, initial_chapters=[disconnected, chapters[1]])

                    with self.assertRaisesRegex(AgentError, "局部接线修补仍未通过"):
                        draft_and_review(root, "design_proposal.md", ProposalDraft, author=self.backend,
                                         reviewer=self.backend, draft_instructions="draft", review_criteria="review",
                                         context=context, render=lambda *_: self.fail("incomplete draft was rendered"),
                                         max_rounds=10, compose=compose_prepared)
                    report = json.loads((root / "reports/design_proposal/review.json").read_text(encoding="utf-8"))
                    self.assertEqual(report["status"], "error")
                    self.assertEqual([item["round"] for item in report["rounds"]], [1])
                    self.assertEqual(len(labels), 3)

    @staticmethod
    def material(code, model, symbol=None, geometry=None):
        return SimpleNamespace(code=code, mpn=model, symbol_id=f"{code}:Symbol", footprint_id=f"{code}:Footprint",
                               symbol=symbol or sexp.parse('(symbol "demo")'), footprint_geometry=geometry or Counter())

    def test_manufacturer_evidence_resumes_by_code_and_checks_imported_identity(self):
        datasheet = ManufacturerEvidence(datasheet_url="https://manufacturer.example/parts.pdf", package="SMD",
                                         ratings_reference="Table 1", pinout_reference="Figure 1", package_reference="Drawing 1")
        components = [ComponentSelection(ref=ref, part=model, value=model, lcsc_part=code, reason="用途")
                      for ref, model, code in (("R1", "P1", "C100"), ("R2", "P1", "C100"), ("R3", "P2", "C200"))]
        materials = SimpleNamespace(parts={"C100": self.material("C100", "P1"), "C200": self.material("C200", "P2")})
        requested = []

        def respond(agent, prompt, model, **_):
            context = json.loads(prompt.rsplit("\n\n", 1)[1])
            if model.__name__ == "DraftPartEvidenceBatch":
                codes = [part["lcsc_part"] for part in context["assigned_parts"]]
                requested.append(codes)
                rows = [{"lcsc_part": codes[0], "evidence": datasheet}]
                if len(codes) > 1:
                    rows.append({"lcsc_part": codes[1], "evidence": {**datasheet.model_dump(),
                                 "datasheet_url": "https://www.lcsc.com/product-detail/C200.html"}})
                return model(parts=rows)
            self.assertTrue(agent.material_research)
            self.assertEqual(agent.thinking_budget, 2048)
            requested.append([context["assigned_part"]["lcsc_part"]])
            raise DesignError("资料源暂不可用")

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            agent = replace(self.backend, material_research=True)
            first, second, third = [root / f"round-{number:02d}" for number in (1, 2, 3)]
            for path in (first, second, third):
                path.mkdir()
            with patch("eda_agent.document_review.run_structured", side_effect=respond):
                with self.assertRaisesRegex(DesignError, "资料源暂不可用"):
                    _complete_manufacturer_evidence(DocumentRound(root, first, "首轮", None, False), agent, components, materials)
                output = _complete_manufacturer_evidence(DocumentRound(root, second, "次轮", None, False), agent, components, materials)
                self.assertEqual([part.evidence for part in output], [datasheet] * 3)
                self.assertEqual(requested, [["C100", "C200"], ["C200"], ["C200"]])
                materials.parts["C100"] = self.material("C100", "P1", geometry=Counter({("pad", 1): 1}))
                _complete_manufacturer_evidence(DocumentRound(root, third, "三轮", None, False), agent, output, materials)
            self.assertEqual(requested[-1], ["C100"])

    def test_proposal_revision_preserves_other_chapter_and_repairs_one_coverage_row(self):
        outline = ProposalOutline(summary="双模块", modules=[
            {"name": name, "scope": "接口", "requirement_ids": [identifier]}
            for name, identifier in (("电源", "REQ-01"), ("通信", "REQ-02"))
        ], shared_nets=[{"name": "SUPPLY", "purpose": "供电", "modules": ["电源", "通信"]}])
        overview = dict(summary="双模块", block_diagram=["电源 → 通信"], power_tree=["电源"],
                        power_sequence="序列", power_circuit="稳压", grounding="参考", pcb_layout="分区",
                        environment="室内", ancillary_design=dict.fromkeys((
                            "reliability", "emc", "testability", "manufacturability", "maintainability", "safety", "cost"
                        ), "说明"))
        old = ProposalDraft(**overview, components=[
            {"ref": "R1", "part": "R", "value": "1k", "lcsc_part": "C100", "reason": "电源"},
            {"ref": "R2", "part": "R", "value": "1k", "lcsc_part": "C100", "reason": "通信"},
        ], modules=[{"name": "电源", "component_refs": ["R1"], "circuit": "旧电源"},
                    {"name": "通信", "component_refs": ["R2"], "circuit": "已完成通信"}],
            critical_connections=[{"name": "SUPPLY", "purpose": "供电", "endpoints": [
                {"ref": "R1", "pin": "1"}, {"ref": "R2", "pin": "1"},
            ]}], controller_pins=[], interface_pins=[], coverage=[
                {"requirement_id": identifier, "design": name, "verification": "核对", "module_names": [name]}
                for name, identifier in (("电源", "REQ-01"), ("通信", "REQ-02"))
            ])
        finding = {"location": "电源", "issue": "电源需要补充说明", "correction": "补充计算"}
        context = {"layout_only": False, "approved_requirement_items": {"REQ-01": {"name": "电源"},
                                                                       "REQ-02": {"name": "通信"}},
                   "previous_draft": old.model_dump(mode="json"), "revision_feedback": [finding]}
        started = []

        def respond(agent, prompt, model, **_):
            name = model.__name__
            started.append(name)
            data = json.loads(prompt.rsplit("\n\n", 1)[1])
            if name == "DraftModuleSelection":
                self.assertEqual(data["assigned_module"]["name"], "电源")
                self.assertEqual(data["revision_feedback"], [finding])
                return model(circuit="修订的电源计算", components=[old.components[0]])
            if name == "WiringDraft":
                return model(critical_connections=[{"name": "SUPPLY", "purpose": "供电", "endpoints": [
                    {"ref": "R1", "pin": "1"},
                ]}], intentional_no_connects=[], controller_pins=[], interface_pins=[])
            if name == "CoverageBatch":
                self.assertEqual(list(data["assigned_requirements"]), ["REQ-01"])
                return model(coverage=[old.coverage[1]])
            self.assertFalse(agent.material_research)
            self.assertEqual(agent.thinking_budget, 2048)
            if name == "CoverageContent":
                self.assertFalse(agent.read_workspace)
                self.assertEqual(list(data["assigned_requirement"]), ["REQ-01"])
                self.assertEqual([module["name"] for module in data["implemented_modules"]], ["电源"])
                self.assertEqual(data["registered_parts"]["distinct_orders"], [
                    {"value": "1k", "lcsc_part": "C100", "mpn": "R", "package": "", "refs": 2}])
                return model(design="修订的电源设计", verification="核对", status="addressed", module_names=["电源"])
            self.assertEqual(name, "ProposalSynthesis")
            return model(**overview)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            first, second = root / "round-01", root / "round-02"
            for path in (first, second):
                path.mkdir()
            (first / "chapter-draft.json").write_text(json.dumps({"framework": outline.model_dump(mode="json"),
                                                     "approved_requirements": context["approved_requirement_items"]}),
                                                     encoding="utf-8")
            with patch("eda_agent.document_review.run_structured", side_effect=respond):
                revised = draft_proposal(DocumentRound(root, second, "次轮", None, False, previous_draft_directory=first),
                                         replace(self.backend, material_research=True), "draft", context)
            third = root / "round-03"
            third.mkdir()
            followup = {"location": "coverage:REQ-02", "issue": "通信覆盖验收缺项", "correction": "补充回环验证"}

            def revise_coverage(agent, prompt, model, **_):
                self.assertEqual(model.__name__, "CoverageContent")
                self.assertFalse(agent.material_research)
                self.assertFalse(agent.read_workspace)
                payload = json.loads(prompt.rsplit("\n\n", 1)[1])
                self.assertEqual(payload["revision_feedback"], [followup])
                self.assertEqual([module["name"] for module in payload["implemented_modules"]], ["通信"])
                self.assertEqual(payload["registered_parts"]["part_count"], 2)
                self.assertFalse(payload["registered_parts"]["all_have_lcsc_and_manufacturer_evidence"])
                return model(design="通信", verification="回环验证", status="addressed", module_names=["通信"])

            with patch("eda_agent.document_review.run_structured", side_effect=revise_coverage) as invoke:
                following = draft_proposal(DocumentRound(root, third, "三轮", None, False, previous_draft_directory=second),
                                           replace(self.backend, material_research=True), "draft",
                                           {**context, "previous_draft": revised.model_dump(mode="json"),
                                            "revision_feedback": [followup]})
            invoke.assert_called_once()
            self.assertEqual((third / "proposal-framework.json").read_bytes(), (second / "proposal-framework.json").read_bytes())
            self.assertEqual(following.critical_connections, revised.critical_connections)
            self.assertEqual(following.modules, revised.modules)
            self.assertEqual(following.coverage[1].verification, "回环验证")
        self.assertEqual(started, ["DraftModuleSelection", "WiringDraft", "CoverageBatch", "CoverageContent", "ProposalSynthesis"])
        self.assertEqual(revised.modules[1], old.modules[1])
        self.assertEqual(revised.components[1], old.components[1])
        self.assertEqual(revised.critical_connections, old.critical_connections)
        self.assertEqual(revised.coverage[1], old.coverage[1])
        self.assertEqual(revised.coverage[0].design, "修订的电源设计")

    def test_each_chapter_receives_its_findings_when_none_is_retained(self):
        outline = ProposalOutline(summary="双模块", modules=[
            {"name": name, "scope": "接口", "requirement_ids": [identifier]}
            for name, identifier in (("电源", "REQ-01"), ("通信", "REQ-02"))
        ], shared_nets=[{"name": "SUPPLY", "purpose": "供电", "modules": ["电源", "通信"]}])
        overview = dict(summary="双模块", block_diagram=["电源 → 通信"], power_tree=["电源"],
                        power_sequence="序列", power_circuit="稳压", grounding="参考", pcb_layout="分区",
                        environment="室内", ancillary_design=dict.fromkeys((
                            "reliability", "emc", "testability", "manufacturability", "maintainability", "safety", "cost"
                        ), "说明"))
        old = ProposalDraft(**overview, components=[
            {"ref": "R1", "part": "R", "value": "1k", "lcsc_part": "C100", "reason": "电源"},
            {"ref": "R2", "part": "R", "value": "1k", "lcsc_part": "C100", "reason": "通信"},
        ], modules=[{"name": "电源", "component_refs": ["R1"], "circuit": "旧电源"},
                    {"name": "通信", "component_refs": ["R2"], "circuit": "旧通信"}],
            critical_connections=[{"name": "SUPPLY", "purpose": "供电", "endpoints": [
                {"ref": "R1", "pin": "1"}, {"ref": "R2", "pin": "1"},
            ]}], controller_pins=[], interface_pins=[], coverage=[
                {"requirement_id": identifier, "design": name, "verification": "核对", "module_names": [name]}
                for name, identifier in (("电源", "REQ-01"), ("通信", "REQ-02"))
            ])
        power = {"location": "电源", "issue": "电源需要补充热计算", "correction": "补算"}
        comm = {"location": "通信", "issue": "通信需要补充回环", "correction": "补回环"}
        context = {"layout_only": False, "approved_requirement_items": {"REQ-01": {"name": "电源"},
                                                                       "REQ-02": {"name": "通信"}},
                   "previous_draft": old.model_dump(mode="json"), "revision_feedback": [power, comm]}
        seen = {}

        def respond(_agent, prompt, model, **_):
            data = json.loads(prompt.rsplit("\n\n", 1)[1])
            if model.__name__ == "ProposalOutline":
                return model(**outline.model_dump(mode="json"))
            if model.__name__ == "DraftModuleSelection":
                name = data["assigned_module"]["name"]
                seen[name] = data["revision_feedback"]
                return model(circuit="修订章节", components=[old.components[0 if name == "电源" else 1]])
            if model.__name__ == "WiringDraft":
                ref = "R1" if data["assigned_module"]["name"] == "电源" else "R2"
                return model(critical_connections=[{"name": "SUPPLY", "purpose": "供电",
                                                    "endpoints": [{"ref": ref, "pin": "1"}]}],
                             intentional_no_connects=[], controller_pins=[], interface_pins=[])
            if model.__name__ == "CoverageBatch":
                return model(coverage=old.coverage)
            if model.__name__ == "CoverageContent":
                return model(design="修订", verification="核对", status="addressed", module_names=["电源"])
            return model(**overview)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            first, second = root / "round-01", root / "round-02"
            for path in (first, second):
                path.mkdir()
            (first / "chapter-draft.json").write_text(json.dumps({"framework": outline.model_dump(mode="json"),
                                                     "approved_requirements": context["approved_requirement_items"]}),
                                                     encoding="utf-8")
            with patch("eda_agent.document_review.run_structured", side_effect=respond):
                draft_proposal(DocumentRound(root, second, "次轮", None, False, previous_draft_directory=first),
                               self.backend, "draft", context)
        self.assertEqual(seen, {"电源": [power], "通信": [comm]})

    def test_overview_findings_rewrite_only_the_summary_sections(self):
        outline = ProposalOutline(summary="双模块", modules=[
            {"name": name, "scope": "接口", "requirement_ids": [identifier]}
            for name, identifier in (("电源", "REQ-01"), ("通信", "REQ-02"))
        ], shared_nets=[{"name": "SUPPLY", "purpose": "供电", "modules": ["电源", "通信"]}])
        overview = dict(summary="旧概述", block_diagram=["电源 → 通信"], power_tree=["电源"],
                        power_sequence="序列", power_circuit="稳压", grounding="参考", pcb_layout="分区",
                        environment="室内", ancillary_design=dict.fromkeys((
                            "reliability", "emc", "testability", "manufacturability", "maintainability", "safety", "cost"
                        ), "说明"))
        old = ProposalDraft(**overview, components=[
            {"ref": "R1", "part": "R", "value": "1k", "lcsc_part": "C100", "reason": "电源"},
            {"ref": "R2", "part": "R", "value": "1k", "lcsc_part": "C100", "reason": "通信"},
        ], modules=[{"name": "电源", "component_refs": ["R1"], "circuit": "旧电源"},
                    {"name": "通信", "component_refs": ["R2"], "circuit": "已完成通信"}],
            critical_connections=[{"name": "SUPPLY", "purpose": "供电", "endpoints": [
                {"ref": "R1", "pin": "1"}, {"ref": "R2", "pin": "1"},
            ]}], controller_pins=[], interface_pins=[], coverage=[
                {"requirement_id": identifier, "design": name, "verification": "核对", "module_names": [name]}
                for name, identifier in (("电源", "REQ-01"), ("通信", "REQ-02"))
            ])
        finding = {"location": "设计概述、电路板功能框图", "issue": "概述称回读通道尚未接入，与正文矛盾",
                   "correction": "按正文更新概述与框图"}
        context = {"layout_only": False, "approved_requirement_items": {"REQ-01": {"name": "电源"},
                                                                       "REQ-02": {"name": "通信"}},
                   "previous_draft": old.model_dump(mode="json"), "revision_feedback": [finding]}
        started = []

        def respond(_agent, prompt, model, **_):
            started.append(model.__name__)
            self.assertEqual(model.__name__, "ProposalSynthesis")
            payload = json.loads(prompt.rsplit("\n\n", 1)[1])
            self.assertEqual(payload["revision_feedback"], [finding])
            self.assertEqual(list(payload["module_digest"]), ["电源", "通信"])
            return model(**{**overview, "summary": "按正文更新的概述"})

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            first, second = root / "round-01", root / "round-02"
            for path in (first, second):
                path.mkdir()
            (first / "chapter-draft.json").write_text(json.dumps({"framework": outline.model_dump(mode="json"),
                                                     "approved_requirements": context["approved_requirement_items"]}),
                                                     encoding="utf-8")
            with patch("eda_agent.document_review.run_structured", side_effect=respond):
                revised = draft_proposal(DocumentRound(root, second, "次轮", None, False, previous_draft_directory=first),
                                         self.backend, "draft", context)
        self.assertEqual(started, ["ProposalSynthesis"])
        self.assertEqual(revised.summary, "按正文更新的概述")
        self.assertEqual(revised.coverage, old.coverage)
        self.assertEqual(revised.modules, old.modules)
        self.assertEqual(revised.critical_connections, old.critical_connections)

    def test_module_selection_limit_uses_numbered_bom_batches_on_resume(self):
        refs = [f"R{i}" for i in range(1, 7)]
        sizes = []

        def respond(_backend, prompt, model, **kwargs):
            if model.__name__ == "DraftModuleSelection":
                raise AgentOutputLimit("上限")
            if model.__name__ == "ModuleInventory":
                return model(circuit="电路", parts=[{"ref": ref, "specification": "阻值及封装"} for ref in refs])
            group = json.loads(prompt.rsplit("\n\n", 1)[1])["assigned_parts"]
            sizes.append(len(group))
            return model(components=[
                {"ref": item["ref"], "part": "测试料号", "value": "阻值", "lcsc_part": "C1234", "reason": "用途"}
                for item in reversed(group)
            ])

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            calls = DocumentRound(root, root, "文档第 1/10 轮", None, False)
            with patch("eda_agent.document_review.run_structured", side_effect=respond) as invoke:
                selected = _select_module(calls, self.backend, "draft", {}, "module-01-parts", "元件选型")
            self.assertEqual([part.ref for part in selected.components], refs)
            self.assertCountEqual(sizes, [5, 1])
            self.assertEqual(invoke.call_count, 4)

            resumed = DocumentRound(root, root, "文档第 1/10 轮", None, True)
            with patch("eda_agent.document_review.run_structured") as invoke:
                self.assertEqual(_select_module(resumed, self.backend, "draft", {}, "module-01-parts", "元件选型"),
                                 selected)
            invoke.assert_not_called()

    def test_malformed_designator_is_corrected_without_dropping_the_module(self):
        attempts = []

        def respond(_backend, prompt, model, **kwargs):
            attempts.append(model.__name__)
            if model.__name__ != "DraftModuleSelection":
                raise AssertionError(model.__name__)
            ref = "U8、U19" if len(attempts) == 1 else "U8"
            return model(circuit="电路", components=[
                {"ref": ref, "part": "运放", "value": "OPA", "lcsc_part": "C100", "reason": "放大"}])

        def validate_refs(refs):
            if any("、" in ref for ref in refs):
                raise DesignError(f"元件选型 的器件位号 {refs[0]} 格式无效")

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            calls = DocumentRound(root, root, "文档第 1/1 轮", None, False)
            with patch("eda_agent.document_review.run_structured", side_effect=respond):
                selected = _select_module(calls, self.backend, "draft", {}, "module-01-parts", "元件选型",
                                          validate_refs=validate_refs)
        self.assertEqual(attempts, ["DraftModuleSelection", "DraftModuleSelection"])
        self.assertEqual([part.ref for part in selected.components], ["U8"])

    def test_component_schema_repair_keeps_completed_rows_and_resumes_only_the_bad_row(self):
        rows = []
        broken = True

        def respond(backend, prompt, model, **_):
            rows.append(model.__name__)
            if model.__name__ == "DraftModuleSelection":
                return model(circuit="电路", components=[
                    {"reference": "R1", "mpn": "RC0603", "lcsc": "C100", "value": "10k", "rationale": "上拉",
                     "manufacturer": "Yageo", "placement": "靠近输入", "manufacturerEvidence": {
                         "datasheet_url": "https://www.lcsc.com/product-detail/C100.html", "package": "0603",
                         "ratings_reference": "Table 1", "pinout_reference": "Figure 1", "package_reference": "Table 2",
                     }},
                    {"ref": "R2", "part": "RC0603-A", "lcsc_part": "C101", "reason": "限流"},
                ])
            self.assertEqual(model, ComponentSelection)
            self.assertFalse(backend.read_workspace)
            payload = json.loads(prompt.rsplit("\n\n", 1)[1])
            self.assertEqual(payload["assigned_ref"], "R2")
            self.assertEqual(payload["other_designators"], ["R1"])
            if broken:
                raise AgentError("simulated interrupted row")
            return model(ref="R2", part="RC0603-A", value="100R", lcsc_part="C101", reason="限流")

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch("eda_agent.document_review.run_structured", side_effect=respond):
                with self.assertRaisesRegex(AgentError, "interrupted row"):
                    _select_module(DocumentRound(root, root, "首轮", None, False), self.backend, "draft", {},
                                   "parts", "器件选型")
                broken = False
                selection = _select_module(DocumentRound(root, root, "首轮", None, True), self.backend, "draft", {},
                                           "parts", "器件选型")
        self.assertEqual(rows, ["DraftModuleSelection", "ComponentSelection", "ComponentSelection"])
        first, second = selection.components
        self.assertEqual((first.ref, first.part, first.lcsc_part, first.reason), ("R1", "RC0603", "C100", "上拉。靠近输入"))
        self.assertIsNone(first.evidence)
        self.assertEqual(second.value, "100R")

    def test_chapter_checks_missing_connector_and_orphan_then_preserves_unaffected_pins(self):
        scope = ModuleScope(name="采样", scope="双通道", requirement_ids=["REQ-01"], external_ports=["CH09", "CH10"])
        parts = [ComponentSelection(ref=ref, part=ref, value="part", lcsc_part="C100", reason="接线")
                 for ref in ("U1", "J1", "R1")]

        def wiring(*nets, interfaces=()):
            return ModuleWiring(critical_connections=[
                {"name": name, "purpose": name, "endpoints": [{"ref": ref, "pin": pin} for ref, pin in endpoints]}
                for name, endpoints in nets
            ], intentional_no_connects=[], controller_pins=[], interface_pins=[
                {"ref": "J1", "pin": pin, "signal": signal, "direction": "input", "current": "1 mA", "voltage": "5 V"}
                for pin, signal in interfaces
            ])

        batches = [wiring(("CH09", [("U1", "1")]), ("MUX_OUT_CH16", [("U1", "2")]),
                          ("GND", [("U1", "3")])),
                   wiring(("CH09", [("J1", "1")]), ("GND", [("J1", "3"), ("R1", "1")]),
                          interfaces=[("1", "CH09")])]
        self.assertEqual(_chapter_wiring_problems(scope, parts, batches, {}), [
            "外部端口 CH10 未连接到已标注的实体连接器引脚", "MUX_OUT_CH16 仅连接 U1.2，缺少实际连接或单端点依据",
        ])
        patch = wiring(("CH10", [("U1", "2"), ("J1", "2")]),
                       ("CH09", [("U1", "1"), ("J1", "1")]), interfaces=[("2", "CH10")])
        merged = _apply_wiring_patch(batches, patch)
        self.assertEqual(_chapter_wiring_problems(scope, parts, [merged], {}), [])
        by_net = {net.name: {(pin.ref, pin.pin) for pin in net.endpoints} for net in merged.critical_connections}
        self.assertEqual(by_net, {"CH09": {("U1", "1"), ("J1", "1")}, "CH10": {("U1", "2"), ("J1", "2")},
                                  "GND": {("U1", "3"), ("J1", "3"), ("R1", "1")}})
        self.assertEqual([pin.signal for pin in merged.interface_pins], ["CH09", "CH10"])

    def test_disconnected_test_points_are_scoped_to_their_chapter_even_with_single_pin_notes(self):
        scope = ModuleScope(name="CAN1", scope="总线", requirement_ids=["REQ-01"])
        parts = [ComponentSelection(ref=ref, part=ref, value="part", lcsc_part="C100", reason="接线")
                 for ref in ("U1", "J1", "TP1")]
        draft = ModuleWiring(critical_connections=[
            {"name": "CAN_H", "purpose": "总线", "endpoints": [{"ref": "U1", "pin": "1"}, {"ref": "J1", "pin": "1"}]},
            {"name": "CAN_H_TEST", "purpose": "测试", "endpoints": [{"ref": "TP1", "pin": "1"}],
             "single_endpoint_reason": "此分段只输出测试点，CAN_H 由其他分段提供。"},
        ], intentional_no_connects=[], controller_pins=[], interface_pins=[])
        problems = _chapter_wiring_problems(scope, parts, [draft], {}, require_connected=True)
        self.assertEqual(problems, ["TP1 没有任何连接至另一实体器件的网络"])
        findings = [{"location": "draft", "issue": "此前未完成的分段"},
                    {"location": "validation", "issue": "设计方案缺少可落实内容：" + problems[0]}]
        modules = {"CAN1": {"component_refs": [part.ref for part in parts]}, "电源": {"component_refs": ["J2"]}}
        self.assertEqual(_static_proposal_feedback(findings, modules), {"CAN1": [{"location": "CAN1", "issue": problems[0]}]})
        findings[-1]["issue"] += "；其他未定位问题"
        self.assertEqual(_static_proposal_feedback(findings, modules), {})
        coverage = [{"requirement_id": "REQ-12", "design": "已说明测试点；上轮记录待更新", "status": "blocked"}]
        finding = "REQ-12 未落实：已说明测试点；上轮记录待更新"
        findings.append({"location": "validation", "issue": "设计方案缺少可落实内容：" + finding})
        self.assertEqual(_static_proposal_feedback(findings, modules, coverage),
                         {"coverage:REQ-12": [{"location": "coverage:REQ-12", "issue": finding}]})
        patch = draft.model_copy(update={"critical_connections": [draft.critical_connections[1].model_copy(
            update={"name": "CAN_H", "single_endpoint_reason": None})]})
        merged = _apply_wiring_patch([draft], patch)
        self.assertEqual(_chapter_wiring_problems(scope, parts, [merged], {}, require_connected=True), [])

    def test_strict_chapter_check_requires_shared_endpoints_and_real_counterparts(self):
        scope = ModuleScope(name="前端", scope="通道", requirement_ids=["REQ-01"])
        parts = [ComponentSelection(ref=ref, part=ref, value="part", lcsc_part="C100", reason="接线")
                 for ref in ("U1", "R1", "U2")]
        draft = ModuleWiring(critical_connections=[
            {"name": "A2", "purpose": "跨章", "endpoints": [{"ref": "U1", "pin": "1"}]},
            {"name": "内部", "purpose": "片段", "endpoints": [{"ref": "U1", "pin": "2"}],
             "single_endpoint_reason": "另一分段稍后提供"},
            {"name": "A1", "purpose": "跨章", "endpoints": [{"ref": "R1", "pin": "1"}, {"ref": "U2", "pin": "1"}]},
        ], intentional_no_connects=[], controller_pins=[], interface_pins=[])
        shared = {"A1": {"前端", "ADC"}, "A2": {"前端", "ADC"}}
        self.assertEqual(_chapter_wiring_problems(scope, parts, [draft], shared), [])
        self.assertEqual(_chapter_wiring_problems(scope, parts, [draft], shared, require_endpoints=True,
                                                 required_shared=["A1", "A2", "A3"]), [
            "内部 仅连接 U1.2，缺少实际连接或单端点依据",
            "缺少跨模块网络 A3，本章必须保留其物理端点并使用批准的准确网名",
        ])
        wiring = ModuleWiring(critical_connections=[
            {"name": "DOUT", "purpose": "串行", "endpoints": [
                {"ref": "R1", "pin": "1"}, {"ref": "R1", "pin": "2"}, {"ref": "U1", "pin": "1"}]},
        ], intentional_no_connects=[], controller_pins=[], interface_pins=[])
        self.assertEqual(_chapter_wiring_problems(scope, parts, [wiring], {}, two_pin_refs=["R1"]),
                         ["R1 的两个引脚同在 DOUT，串联器件被旁路"])

    def test_replayed_round_feeds_its_error_into_the_next_draft_attempt(self):
        seen = []

        def compose(calls, author, instructions, context):
            seen.append([item["issue"] for item in context["revision_feedback"]])
            raise DesignError("另一个章节数据缺失")

        def render(draft, path):
            raise AssertionError("an incomplete draft is never rendered")

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            approved, report, _ = draft_and_review(root, "design_requirements.md", RequirementsDraft,
                                                    author=self.backend, reviewer=self.backend, draft_instructions="draft",
                                                    review_criteria="review", context={}, render=render, compose=compose,
                                                    max_rounds=2, autonomous=True)
            self.assertIsNone(approved)
            self.assertEqual(json.loads((root / report).read_text(encoding="utf-8"))["status"], "failed")
        self.assertEqual(seen, [[], ["另一个章节数据缺失"]])

    def test_unimplemented_segment_still_locates_blocked_coverage_rows(self):
        issue = "设计方案缺少可落实内容：REQ-01 16 路同步采集 缺少实际实施模块；REQ-12 未落实：已说明测试点"
        findings = [{"location": "validation", "issue": issue, "correction": "修正"}]
        coverage = [{"requirement_id": "REQ-12", "design": "已说明测试点", "status": "blocked"}]
        self.assertEqual(_static_proposal_feedback(findings, {}, coverage), {
            "coverage:REQ-12": [{"location": "coverage:REQ-12", "issue": "REQ-12 未落实：已说明测试点",
                                 "correction": "修正"}],
        })

    def test_component_registry_reports_confirmed_orders_for_material_rows(self):
        evidence = ManufacturerEvidence(datasheet_url="https://www.ti.com/lit/ds/symlink/ads8588s.pdf",
                                        package="LQFP-64", ratings_reference="§6", pinout_reference="§6",
                                        package_reference="§7")
        parts = [
            ComponentSelection(ref="R1", part="RC0603", value="47kΩ", lcsc_part="C25833", reason="跨阻",
                               evidence=evidence),
            ComponentSelection(ref="R2", part="RC0603", value="47kΩ", lcsc_part="C25833", reason="跨阻",
                               evidence=evidence),
            ComponentSelection(ref="C1", part="CC0603", value="100nF", lcsc_part="C1591", reason="去耦"),
        ]
        registry = _component_registry(parts)
        self.assertEqual(registry["part_count"], 3)
        self.assertFalse(registry["all_have_lcsc_and_manufacturer_evidence"])
        self.assertEqual(registry["distinct_orders"], [
            {"value": "47kΩ", "lcsc_part": "C25833", "mpn": "RC0603", "package": "LQFP-64", "refs": 2},
            {"value": "100nF", "lcsc_part": "C1591", "mpn": "CC0603", "package": "", "refs": 1},
        ])

    def test_material_service_unavailable_does_not_trigger_reselection(self):
        selection = ModuleSelection(circuit="电路", components=[
            {"ref": "R1", "part": "R", "value": "1k", "lcsc_part": "C22810", "reason": "上拉"},
        ])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with (patch("eda_agent.proposal_batches.import_selected_part",
                        side_effect=MaterialSourceUnavailable("DNS")),
                  patch("eda_agent.document_review.run_structured") as invoke):
                with self.assertRaisesRegex(MaterialSourceUnavailable, "DNS"):
                    _verify_module_selection(DocumentRound(root, root, "首轮", None, False), self.backend, selection,
                                             SimpleNamespace(), {}, "module-01", "元件")
            invoke.assert_not_called()

    def test_proposal_repairs_only_the_material_selection_that_failed_import(self):
        selection = ModuleSelection(circuit="R1限流，2.54-1x6P为J2接口。", components=[
            {"ref": "R1", "part": "电阻", "value": "1k", "lcsc_part": "C1234", "reason": "限流"},
            {"ref": "J2", "part": "2.54-1x6P", "value": "1x6", "lcsc_part": "C37208", "reason": "接口"},
        ])
        symbol = sexp.parse('(symbol "demo" (symbol "demo_1_1" '
                            '(pin passive line (at 0 0 0) (name "Signal") (number "1"))))')
        checked = []

        def verify(part, _materials):
            checked.append((part.ref, part.part))
            if part.part == "2.54-1x6P":
                raise DesignError("C37208 对应型号 2.54-1x6P直针")
            return SimpleNamespace(symbol=symbol)

        def respond(_backend, prompt, model, **_options):
            context = json.loads(prompt.rsplit("\n\n", 1)[1])
            self.assertEqual(list(context["import_errors"]), ["J2"])
            self.assertEqual([item["ref"] for item in context["assigned_parts"]], ["J2"])
            return model(components=[{**context["assigned_parts"][0], "part": "2.54-1x6P直针", "evidence": {
                "datasheet_url": "https://www.lcsc.com/product-detail/C37208.html", "package": "TH",
                "ratings_reference": "ratings", "pinout_reference": "pins", "package_reference": "drawing",
            }}])

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            calls = DocumentRound(root, root, "方案", None, False)
            with (patch("eda_agent.proposal_batches.import_selected_part", side_effect=verify),
                  patch("eda_agent.document_review.run_structured", side_effect=respond)):
                repaired, pins = _verify_module_selection(calls, self.backend, selection, object(), {}, "module-01", "电源")
        self.assertEqual(checked, [("R1", "电阻"), ("J2", "2.54-1x6P"), ("J2", "2.54-1x6P直针")])
        self.assertEqual(set(pins), {"R1", "J2"})
        self.assertEqual(repaired.circuit, "R1限流，2.54-1x6P直针为J2接口。")
        self.assertIsNone(repaired.components[1].evidence)

    def test_proposal_wiring_drops_sibling_fragments_and_keeps_unknown_refs_for_validation(self):
        def endpoint(ref, pin="1"):
            return {"ref": ref, "pin": pin}

        wiring = ModuleWiring(
            critical_connections=[
                {"name": "GND", "endpoints": [endpoint("C112"), endpoint("U2")], "purpose": "地"},
                {"name": "POWER", "endpoints": [endpoint("C112", "2")], "purpose": "电源"},
                {"name": "UNKNOWN", "endpoints": [endpoint("D99")], "purpose": "待查"},
            ],
            intentional_no_connects=[{**endpoint("J79"), "reason": "保留"}],
            interface_pins=[], controller_pins=[],
        )
        local, ignored = _without_sibling_pins(wiring, {"C112", "J79"})
        self.assertEqual(ignored, {"C112", "J79"})
        self.assertEqual([(net.name, [pin.ref for pin in net.endpoints]) for net in local.critical_connections],
                         [("GND", ["U2"]), ("UNKNOWN", ["D99"])])
        self.assertEqual(local.intentional_no_connects, [])

    def test_proposal_power_wiring_checks_efuse_reference_and_24v_enable(self):
        parts = ModuleSelection(circuit="电源", components=[
            {"ref": "U1", "lcsc_part": "C2155767", "part": "TPS26600RHFR", "value": "eFuse", "reason": "反接"},
            {"ref": "U2", "lcsc_part": "C44377", "part": "TPS54360DDAR", "value": "Buck", "reason": "降压"},
        ]).components
        def wiring(nets):
            return ModuleWiring(
                critical_connections=[
                    {"name": name, "purpose": "电源", "endpoints": [{"ref": ref, "pin": pin} for ref, pin in pins]}
                    for name, pins in nets.items()
                ], intentional_no_connects=[], interface_pins=[], controller_pins=[],
            )

        wrong = wiring({
            "24V": [("U1", "8"), ("U1", "14"), ("U2", "2"), ("U2", "3")],
            "GND": [("U1", "15"), ("U1", "17")],
            "EP": [("U1", "25")],
        })
        problems = _power_pin_problems(wrong, parts, input_24v=True)
        self.assertEqual(len(problems), 4)
        self.assertTrue(any("8.4 V" in error for error in problems))
        self.assertEqual(len(_power_pin_problems(wrong, parts, input_24v=False)), 3)
        good = wiring({
            "24V": [("U1", "8"), ("U2", "2")],
            "RTN": [("U1", "15"), ("U1", "25")],
            "GND": [("U1", "17")],
        })
        self.assertEqual(_power_pin_problems(good, parts, input_24v=True), [])


if __name__ == "__main__":
    unittest.main()
