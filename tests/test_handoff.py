import json
import tempfile
import unittest
from pathlib import Path

from eda_agent.workflow import RunInputs, next_output_path, summarize


def state_for(output: Path, *, status: str, stage: str, artifacts: dict | None = None, **extra) -> dict:
    output.mkdir(parents=True, exist_ok=True)
    return {
        "inputs": RunInputs(project="demo", output=output), "project_initialized": True,
        "status": status, "failed_stage": stage, "reason": "boom", "artifacts": artifacts or {}, **extra,
    }


def write(path: Path, text: str = "{}") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class HandoffTests(unittest.TestCase):

    def test_schematic_review_handoff_continues_from_project(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "run"
            write(output / "demo.kicad_pro")
            write(output / "reports/schematic-review.json")
            state = state_for(output, status="failed", stage="review_schematic",
                              artifacts={"project": "demo.kicad_pro",
                                         "schematic_review": "reports/schematic-review.json"})
            summarize(state)
            handoff = json.loads((output / "summary.json").read_text(encoding="utf-8"))["handoff"]
            follow = next(action for action in handoff["actions"] if action["kind"] == "continue")
            self.assertEqual(follow["source"], "demo.kicad_pro")
            self.assertTrue(follow["review"])
            self.assertTrue(follow["output"].endswith("-continue"))
            self.assertFalse(follow["schematic_only"])

    def test_board_failure_links_drc_report(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "run"
            write(output / "demo.kicad_pro")
            write(output / "reports/drc-1.json")
            state = state_for(output, status="failed", stage="verify_board",
                              artifacts={"project": "demo.kicad_pro"},
                              attempts=[{"number": 1, "drc": {"report": "reports/drc-1.json"}}])
            summarize(state)
            handoff = json.loads((output / "summary.json").read_text(encoding="utf-8"))["handoff"]
            self.assertIn("reports/drc-1.json",
                          [action["path"] for action in handoff["actions"] if action["kind"] == "open"])
            follow = next(action for action in handoff["actions"] if action["kind"] == "continue")
            self.assertFalse(follow["review"])

    def test_tool_error_prepends_environment_step(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "run"
            state = state_for(output, status="error", stage="verify_schematic")
            summarize(state)
            handoff = json.loads((output / "summary.json").read_text(encoding="utf-8"))["handoff"]
            self.assertIn("工具或后端错误", handoff["steps"][0])
            self.assertFalse(any(action["kind"] == "continue" for action in handoff["actions"]))

    def test_passed_run_has_no_handoff(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "run"
            state = state_for(output, status="passed", stage="")
            self.assertEqual(summarize(state), {})
            self.assertIsNone(json.loads((output / "summary.json").read_text(encoding="utf-8"))["handoff"])


    def test_next_output_path_avoids_existing_names(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "demo"
            (Path(folder) / "demo-run").mkdir()
            self.assertEqual(next_output_path(output, "run"), (Path(folder) / "demo-run-2").as_posix())
            first = Path(folder) / "demo-retry"
            first.mkdir()
            self.assertEqual(next_output_path(first, "retry"), (Path(folder) / "demo-retry-2").as_posix())
            legacy = Path(folder) / "demo-retry-retry-retry"
            legacy.mkdir()
            self.assertEqual(next_output_path(legacy, "retry"), (Path(folder) / "demo-retry-2").as_posix())


if __name__ == "__main__":
    unittest.main()
