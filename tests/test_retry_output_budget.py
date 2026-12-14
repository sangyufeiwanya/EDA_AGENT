import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from eda_agent.spec import DesignError
from eda_agent.web import JobManager, _retry_output


class CompactRetryTests(unittest.TestCase):
    def test_deep_default_and_ancestor_explicit_use_same_authorized_root(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            root = base / "origin"
            old = root / ("x" * 55) / ("y" * 55) / ("z" * 55)
            old.mkdir(parents=True)
            parent_id = "abcdef123456"
            def fits(path):
                return len(str(path)) < len(str(old))
            with patch("eda_agent.web._windows_retry_budget", side_effect=fits):
                first = _retry_output(old, None, lineage_root=root, parent_id=parent_id)
                self.assertEqual(first, root / "r-abcdef12")
                first.mkdir()
                self.assertEqual(_retry_output(old, None, lineage_root=root, parent_id=parent_id),
                                 root / "r-abcdef12-2")
                self.assertEqual(_retry_output(old, root / "safe", lineage_root=root), root / "safe")
                for attempt in (root / "occupied" / "unsafe", base / "external", old / "descendant", first):
                    with self.subTest(attempt=attempt), self.assertRaises(DesignError):
                        _retry_output(old, attempt, lineage_root=root)
                with self.assertRaisesRegex(DesignError, "无法|不可验证"):
                    _retry_output(old, None)

    def test_lineage_follows_nested_sibling_and_compact_but_rejects_unrelated(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            root = base / "origin"
            req = SimpleNamespace(project="case")
            def job(id, path, earlier=None, request=req):
                path.mkdir(parents=True, exist_ok=True)
                return SimpleNamespace(id=id, output=path, parent_run=earlier, request=request)
            a = job("a", root)
            b = job("b", root / "deep", "a")
            c = job("c", root / "deep-retry", "b")
            d = job("d", root / "r-c", "c")
            e = job("e", base / "unrelated", "d")
            f = job("f", root / "wrong-project", "b", SimpleNamespace(project="danger"))
            manager = object.__new__(JobManager)
            manager._jobs = {x.id:x for x in (a,b,c,d,e,f)}
            for row in (a,b,c,d):
                self.assertEqual(manager._retry_lineage_root(row), root)
            self.assertIsNone(manager._retry_lineage_root(e))
            self.assertIsNone(manager._retry_lineage_root(f))
            a.parent_run = "d"
            self.assertIsNone(manager._retry_lineage_root(d))
