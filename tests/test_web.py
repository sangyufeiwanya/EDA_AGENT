import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from eda_agent import sexp
from eda_agent.schematic import parse_schematic
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.spec import DesignError
from eda_agent.web import JobManager, create_server, parse_run_request, safe_artifact


def fake_runner(job, inputs):
    job.set_stage("edit_schematic_with_ai")
    inputs.output.mkdir(parents=True, exist_ok=True)
    summary = {"status": "passed", "project": inputs.project, "artifacts": {"summary": "summary.json"}}
    (inputs.output / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    job.apply_state({"status": "passed"})
    job.add_event("完成")


def approval_runner(job, inputs):
    decision = job.wait_for_approval({"stage": "schematic", "title": "确认设计需求",
                                      "artifacts": {"设计需求": "design_requirements.docx"}})
    if decision["approved"]:
        job.apply_state({"status": "passed"})
    else:
        job.apply_state({"status": "failed", "failed_stage": "edit_schematic_with_ai",
                         "reason": decision["feedback"]})


class DecisionServerTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.manager = JobManager(runner=approval_runner)
        self.token = "test-token"
        self.server = create_server("127.0.0.1", 0, self.manager, self.token)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def request(self, method, path, body=None, token=True):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method)
        if token:
            request.add_header("X-EDA-Token", self.token)
        if data:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def wait_for(self, predicate, timeout=5):
        deadline = time.time() + timeout
        while time.time() < deadline:
            status, job = self.request("GET", f"/api/runs/{self.job_id}")
            value = predicate(job)
            if value:
                return job
            time.sleep(0.02)
        self.fail("condition was not reached")

    def test_pending_approval_can_be_rejected_or_approved(self):
        output = Path(self.folder.name) / "run"
        status, job = self.request("POST", "/api/runs", {
            "mode": "new", "project": "demo", "task": "设计指示灯", "output": str(output), "autonomy": 1,
        })
        self.assertEqual(status, 201)
        self.job_id = job["id"]
        pending = self.wait_for(lambda item: item.get("pending"))
        self.assertEqual(pending["pending"]["title"], "确认设计需求")
        self.assertEqual(pending["autonomy"], 1)

        status, error = self.request("POST", f"/api/runs/{self.job_id}/decision",
                                     {"approved": False, "feedback": ""})
        self.assertEqual(status, 400)
        self.assertIn("修改意见", error["error"])

        status, decided = self.request("POST", f"/api/runs/{self.job_id}/decision", {"approved": True})
        self.assertEqual(status, 200)
        self.assertIsNone(decided["pending"])
        finished = self.wait_for(lambda item: item["status"] in {"passed", "failed", "error"})
        self.assertEqual(finished["status"], "passed")

    def test_pending_approval_can_be_cancelled(self):
        output = Path(self.folder.name) / "run-cancel"
        status, job = self.request("POST", "/api/runs", {
            "mode": "new", "project": "demo", "task": "设计指示灯", "output": str(output), "autonomy": 1,
        })
        self.assertEqual(status, 201)
        self.job_id = job["id"]
        self.wait_for(lambda item: item.get("pending"))
        status, decided = self.request("POST", f"/api/runs/{self.job_id}/decision",
                                       {"approved": False, "feedback": "人工取消", "cancel": True})
        self.assertEqual(status, 200)
        self.assertIsNone(decided["pending"])
        finished = self.wait_for(lambda item: item["status"] in {"passed", "failed", "error"})
        self.assertEqual(finished["status"], "failed")


class ParseTests(unittest.TestCase):
    def test_new_design(self):
        request = parse_run_request({
            "mode": "new", "project": "demo", "task": "设计 LED 指示灯", "output": "runs/demo-web",
            "rules": {"width": "30", "height": 20},
            "placements": [{"ref": "R1", "x": "1.5", "y": "2", "angle": "90"}],
        })
        self.assertEqual(request.project, "demo")
        self.assertEqual(request.output.name, "demo-web")
        self.assertEqual(request.rules.width, 30.0)
        self.assertEqual(request.placements["R1"], ((1.5, 2.0), 90))
        self.assertTrue(request.output.is_absolute())

    def test_new_design_defaults_output(self):
        request = parse_run_request({"mode": "new", "project": "demo", "task": "x"})
        self.assertIn("runs", request.output.parts)

    def test_project_name_is_validated(self):
        with self.assertRaises(DesignError):
            parse_run_request({"mode": "new", "project": "9bad name", "task": "x"})

    def test_new_design_requires_task(self):
        with self.assertRaises(DesignError):
            parse_run_request({"mode": "new", "project": "demo", "task": " "})


    def test_edit_requires_existing_source_and_task(self):
        with self.assertRaises(DesignError):
            parse_run_request({"mode": "edit", "task": "x"})
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "demo.kicad_pro"
            source.write_text("{}", encoding="utf-8")
            with self.assertRaises(DesignError):
                parse_run_request({"mode": "edit", "source": str(source), "task": ""})
            request = parse_run_request({"mode": "edit", "source": str(source), "task": "改 R1"})
            self.assertEqual(request.project, "demo")
            self.assertEqual(request.schematic, source.resolve())

    def test_layout_only_requires_edit_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "demo.kicad_sch"
            source.write_text("", encoding="utf-8")
            with self.assertRaises(DesignError):
                parse_run_request({"mode": "verify", "source": str(source), "layout_only": True})

    def test_invalid_rules_are_rejected(self):
        with self.assertRaises(DesignError):
            parse_run_request({"mode": "new", "project": "demo", "task": "x", "rules": {"width": "1"}})
        with self.assertRaises(DesignError):
            parse_run_request({"mode": "new", "project": "demo", "task": "x", "rules": {"width": "abc"}})

    def test_placements_require_pcb_delivery(self):
        with self.assertRaises(DesignError):
            parse_run_request({"mode": "new", "project": "demo", "task": "x", "schematic_only": True,
                               "placements": [{"ref": "R1", "x": "1", "y": "1", "angle": "0"}]})
        with self.assertRaises(DesignError):
            parse_run_request({"mode": "new", "project": "demo", "task": "x",
                               "placements": [{"ref": "R1", "x": "1", "y": "1", "angle": "45"}]})

    def test_artifact_path_must_stay_inside_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "reports").mkdir()
            (root / "reports" / "a.json").write_text("{}", encoding="utf-8")
            self.assertTrue(safe_artifact(root, "reports/a.json").is_file())
            with self.assertRaises(DesignError):
                safe_artifact(root, "../secret.txt")
            with self.assertRaises(FileNotFoundError):
                safe_artifact(root, "missing.json")


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.manager = JobManager(runner=fake_runner)
        self.token = "test-token"
        self.server = create_server("127.0.0.1", 0, self.manager, self.token)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def request(self, method, path, body=None, token=True):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method)
        if token:
            request.add_header("X-EDA-Token", self.token)
        if data:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                payload = response.read()
                if "application/json" in response.headers.get("Content-Type", ""):
                    return response.status, json.loads(payload.decode("utf-8"))
                return response.status, payload
        except urllib.error.HTTPError as error:
            payload = error.read()
            try:
                return error.code, json.loads(payload.decode("utf-8"))
            except ValueError:
                return error.code, payload

    def test_index_embeds_token(self):
        status, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"EDA Agent", body)
        self.assertIn(self.token.encode(), body)

    def test_meta_reports_board_rules(self):
        status, payload = self.request("GET", "/api/meta")
        self.assertEqual(status, 200)
        self.assertIn("rules", payload)
        self.assertEqual(payload["rules"]["width"], 32.0)

    def test_post_requires_token(self):
        status, payload = self.request("POST", "/api/runs", {"mode": "new", "project": "demo", "task": "x"}, token=False)
        self.assertEqual(status, 400)
        self.assertIn("令牌", payload["error"])

    def test_host_header_is_restricted(self):
        request = urllib.request.Request(self.base + "/api/meta")
        request.add_header("Host", "evil.example")
        with self.assertRaises(urllib.error.HTTPError) as context:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(context.exception.code, 403)

    def test_invalid_payload_is_rejected(self):
        status, payload = self.request("POST", "/api/runs", {"mode": "new", "project": "9 bad", "task": "x"})
        self.assertEqual(status, 400)
        self.assertIn("error", payload)

    def test_retry_into_new_child_uses_the_saved_checkpoint_and_keeps_future_retries_inside(self):
        root = Path(self.folder.name).resolve() / "OPT_CAP"
        stage = "resolve_block_materials"

        def checkpoint(job, inputs):
            if job.retry_stage:
                job.store.restore(job.id, job.retry_stage, inputs.output)
            else:
                inputs.output.mkdir()
                (inputs.output / "first.kicad_sch").write_bytes(b"saved")
            job.enter_stage(stage, {"inputs": inputs, "project_initialized": True})
            job.apply_state({"status": "failed", "failed_stage": stage, "reason": "fixture"})

        with patch.object(self.manager, "_runner", checkpoint):
            old = self.manager.start(parse_run_request({"project": "OPT_CAP", "output": str(root), "task": "ADC"}))
            self.assertTrue(old.completed.wait(5))
            (root / "first.kicad_sch").write_bytes(b"changed after checkpoint")
            (root / "old").mkdir()
            endpoint = f"/api/runs/{old.id}/retry"
            for target in ("", ".", "..", str(root), str(root.parent / "escape"), "old", "first.kicad_sch",
                           "old/nested", "../escape", "bad:stream", "bad.", 123, ["run"]):
                with self.subTest(target=target):
                    status, error = self.request("POST", endpoint, {"stage": stage, "output": target})
                    self.assertEqual(status, 400, error)
            self.assertEqual(len(self.manager.list()), 1)

            for name, target in (("run-01", "run-01"), ("run-02", str(root / "run-02"))):
                status, child = self.request("POST", endpoint, {"stage": stage, "output": target})
                self.assertEqual(status, 201, child)
                self.assertEqual(child["parent_run"], old.id)
                self.assertEqual(Path(child["output"]), root / name)
                self.assertTrue(self.manager.get(child["id"]).completed.wait(5))
                self.assertEqual((root / name / "first.kicad_sch").read_bytes(), b"saved")
                self.assertEqual(list((root / name).iterdir()), [root / name / "first.kicad_sch"])
            later = self.manager.retry(child["id"], stage)
            self.assertTrue(later.completed.wait(5))
            self.assertEqual(later.output, root / "run-02-retry")
            self.assertEqual((later.output / "first.kicad_sch").read_bytes(), b"saved")
            self.assertEqual((root / "first.kicad_sch").read_bytes(), b"changed after checkpoint")

    def test_run_lifecycle_and_file_access(self):
        output = Path(self.folder.name) / "demo-run"
        status, job = self.request("POST", "/api/runs", {
            "mode": "new", "project": "demo", "task": "design", "output": str(output),
        })
        self.assertEqual(status, 201)
        job_id = job["id"]
        for _ in range(200):
            status, job = self.request("GET", f"/api/runs/{job_id}?since=0")
            self.assertEqual(status, 200)
            if job["status"] == "passed":
                break
            time.sleep(0.02)
        self.assertEqual(job["status"], "passed")
        self.assertTrue(job["events"])
        self.assertEqual(job["summary"]["status"], "passed")

        status, files = self.request("GET", f"/api/runs/{job_id}/files")
        self.assertEqual(status, 200)
        self.assertIn("summary.json", [item["path"] for item in files["files"]])

        status, summary = self.request("GET", f"/api/runs/{job_id}/file?path=summary.json")
        self.assertEqual(status, 200)
        self.assertEqual(summary["status"], "passed")

        status, payload = self.request("GET", f"/api/runs/{job_id}/file?path=../outside.json")
        self.assertEqual(status, 400)
        self.assertIn("error", payload)

    def test_saved_schematic_preview_is_available_before_summary(self):
        initialized, draw, saved, finish = (threading.Event() for _ in range(4))
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"/>'

        def active_runner(job, inputs):
            project = stage_schematic_project(inputs.project, inputs.output, None)
            initialized.set()
            if draw.wait(5):
                page = project.snapshot().files[project.primary]
                tree = sexp.parse(page.source)
                tree.append(sexp.parse("(wire (pts (xy 10 10) (xy 20 10)))"))
                project.write_schematic(project.primary, parse_schematic(sexp.dumps(tree)))
                saved.set()
                finish.wait(5)
            job.apply_state({"status": "failed", "failed_stage": "resolve_block_materials", "reason": "fixture"})

        output = Path(self.folder.name) / "design"
        with patch.object(self.manager, "_runner", active_runner), patch(
                "eda_agent.web_schematic.SavedSchematic.render", return_value=svg) as render:
            job = self.manager.start(parse_run_request({"project": "demo", "task": "circuit", "output": str(output)}))
            path = f"/api/runs/{job.id}"
            try:
                self.assertTrue(initialized.wait(5))
                status, payload = self.request("GET", path)
                self.assertEqual(status, 200)
                self.assertEqual(payload["schematic_progress"]["pages"], [])
                draw.set()
                self.assertTrue(saved.wait(5))
                status, payload = self.request("GET", path)
                self.assertEqual(status, 200)
                self.assertEqual(payload["status"], "running")
                self.assertIsNone(payload["summary"])
                [sheet] = payload["schematic_progress"]["pages"]
                self.assertEqual(sheet["file"], "demo.kicad_sch")
                query = urlencode({"page": sheet["id"]})
                self.assertEqual(self.request("GET", f"{path}/schematic-preview?{query}"), (200, svg))
                self.assertEqual(render.call_args.args[0].file, Path("demo.kicad_sch"))
            finally:
                finish.set()
                draw.set()
                self.assertTrue(job.completed.wait(5))
            status, payload = self.request("GET", path)
            self.assertEqual(status, 200)
            self.assertEqual(payload["status"], "failed")
            self.assertEqual(payload["schematic_progress"]["pages"], [sheet])

    def test_open_existing_run(self):
        output = Path(self.folder.name) / "existing"
        output.mkdir()
        (output / "summary.json").write_text(json.dumps({"status": "failed", "failed_stage": "verify_board"}),
                                             encoding="utf-8")
        status, job = self.request("POST", "/api/open", {"path": str(output)})
        self.assertEqual(status, 200)
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["output"], str(output))

    def test_open_autonomous_failure_has_no_manual_handoff(self):
        for summary_fields in ({}, {"handoff": None}):
            with self.subTest(summary_fields=summary_fields):
                output = Path(self.folder.name) / f"autonomous-{len(summary_fields)}"
                output.mkdir()
                (output / "board.kicad_pro").write_text("{}", encoding="utf-8")
                summary = {
                    "status": "failed", "failed_stage": "verify_schematic",
                    "request": {"autonomy": 3, "mode": "new", "task": "设计指示灯"},
                    "artifacts": {"project": "board.kicad_pro"}, **summary_fields,
                }
                (output / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
                status, job = self.request("POST", "/api/open", {"path": str(output)})
                self.assertEqual(status, 200)
                self.assertIsNone(job["summary"]["handoff"])

    def test_filesystem_listing_exposes_kicad_projects(self):
        folder = Path(self.folder.name) / "browse"
        folder.mkdir()
        (folder / "board.kicad_pro").write_text("{}", encoding="utf-8")
        (folder / "notes.txt").write_text("", encoding="utf-8")
        (folder / "sub").mkdir()
        status, payload = self.request("GET", f"/api/fs?path={folder.as_posix()}")
        self.assertEqual(status, 200)
        names = [entry["name"] for entry in payload["entries"]]
        self.assertIn("board.kicad_pro", names)
        self.assertIn("sub", names)
        self.assertNotIn("notes.txt", names)


if __name__ == "__main__":
    unittest.main()
