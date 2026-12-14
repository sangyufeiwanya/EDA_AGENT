import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from eda_agent import evidence_cache as cache, load_envelope as envelope


class ManufacturerSnapshotTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.directory = Path(directory)
        self.enterContext(patch.dict(os.environ, {"EDA_KICAD_PARTS_DIR": directory}))

    def test_transport_failure_does_not_poison_future_requests_and_offline_replays(self):
        source = Mock(side_effect=[TimeoutError, TimeoutError, b"original"])
        parse = lambda data: data.decode() if data == b"original" else None
        self.assertIsNone(cache.source_snapshot("maker-rule", "SKU-A", parse, source))
        online = cache.source_snapshot("maker-rule", "SKU-A", parse, source)
        self.assertEqual(online[0], "original")
        self.assertEqual(source.call_count, 3)
        offline = Mock(side_effect=AssertionError("cache hit must not open network"))
        self.assertEqual(cache.source_snapshot("maker-rule", "SKU-A", parse, offline), online)
        other = Mock(side_effect=TimeoutError)
        self.assertIsNone(cache.source_snapshot("maker-rule", "SKU-B", parse, other))
        self.assertEqual(other.call_count, 2)

    def test_corrupt_mismatched_or_invalid_snapshots_cannot_satisfy_a_check(self):
        parse = lambda data: data == b"exact source"
        cache.source_snapshot("manufacturer", "EXACT", parse, lambda: b"exact source")
        path, = (self.directory / ".electrical-evidence").glob("*.snapshot")
        checksum, _ = path.read_bytes().split(b"\n", 1)
        path.write_bytes(checksum + b"\n" + b"wrong source")
        self.assertIsNone(cache.source_snapshot("manufacturer", "EXACT", parse, lambda: b"invalid response"))
        self.assertTrue(cache.source_snapshot("manufacturer", "EXACT", parse, lambda: b"exact source")[0])

    def test_exact_manufacturer_curve_is_retained_for_offline_and_voltage_is_recomputed(self):
        mpn = "CL10A225KA8NNNC"
        data = (mpn + ' <th scope="row">Capacitance</th> <td>2200nF</td> "graphType":"DCBias","dsDcFre":1000,"dsDcSign":1.0,'
                '"chartList":[{"asixYOption":"DeltaC","data":[{"x":"0","y":"0"},'
                '{"x":"3.3","y":"-20"},{"x":"5","y":"-50"}]}]}').encode()
        with patch.object(envelope, "build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = data
            first = envelope._typical_at_bias(mpn, 3.3)
            opener.reset_mock(side_effect=True)
            opener.side_effect = AssertionError("offline source must not be called")
            second = envelope._typical_at_bias(mpn, 5)
            self.assertAlmostEqual(first[0], 1.76)
            self.assertAlmostEqual(second[0], 1.1)
            self.assertEqual(first[1:], second[1:])
            self.assertIsNone(envelope._typical_at_bias(mpn, 6))
            opener.assert_not_called()
            self.assertEqual(first[3], 2.2)
            self.assertIsNone(envelope._samsung_cap_source(data.replace(b"Capacitance", b"Application"), mpn))
            self.assertIsNone(envelope._samsung_cap_source(
                data+b"<th>Capacitance</th><td>33pF</td>", mpn))

    def test_explicit_requirement_missing_evidence_blocks_but_typical_is_not_guaranteed(self):
        from test_indicator_polarity import part
        from types import SimpleNamespace
        from xml.etree import ElementTree as ET

        parts = {"C1": part("C1", "U", ["OUT", "GND"]), "C2": part("C2", "C", ["1", "2"])}
        floor = {"minimum_uf": 0.5, "explicit_effective": True, "pdf_page": 9}
        witness = {"C1": {"source_witness": {"capacitance_floors": {"output": floor}}}}
        xml = ET.fromstring('''<export><components>
            <comp ref="U4"><fields><field name="LCSC Part">C1</field></fields></comp>
            <comp ref="C7"><fields><field name="LCSC Part">C2</field></fields></comp></components>
            <nets><net name="/supply/3V3_OUT"><node ref="U4" pin="1"/><node ref="C7" pin="1"/></net>
            <net name="GND"><node ref="U4" pin="2"/><node ref="C7" pin="2"/></net></nets></export>''')
        owners = {"U4": "power", "C7": "power"}

        def evaluate():
            rows = []
            conflicts = list(envelope.exported_cap_conflicts(xml, owners, {"power": witness},
                {"C2": {"ratings": "1 uF X7R"}}, SimpleNamespace(parts=parts), rows))
            return rows[0], envelope.blocking_cap_evidence(rows), conflicts

        with patch.object(envelope, "_typical_at_bias", return_value=None) as lookup:
            row, blockers, conflicts = evaluate()
            lookup.assert_called_once_with(parts["C2"].mpn, 3.3)
            self.assertEqual(row["status"], "insufficient")
            self.assertTrue(blockers)
            self.assertEqual(conflicts, [])
            floor["explicit_effective"] = False
            self.assertFalse(evaluate()[1])
            floor["explicit_effective"] = True

        with patch.object(envelope, "_typical_at_bias", return_value=(0.65, "source", "a"*64, 1.0)):
            row, blockers, conflicts = evaluate()
            self.assertEqual(row["status"], "typical_only")
            self.assertFalse(blockers or conflicts)
            self.assertEqual(row["typical_total_uf"], 0.65)
            xml.find("./nets/net").set("name", "/supply/VANA")
            row, blockers, conflicts = evaluate()
            self.assertEqual(row["status"], "insufficient")
            self.assertTrue(blockers)
