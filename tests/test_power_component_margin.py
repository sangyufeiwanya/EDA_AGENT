"""The early electrical gate distinguishes peak, RMS, and evidence strength."""
from dataclasses import replace
import unittest

from eda_agent import negative_lt1931 as lt
from eda_agent.power_component_margin import InductorRating, screen_inductor
from eda_agent.spec import DesignError
import test_negative_lt1931 as fixture


class PowerComponentMarginTests(unittest.TestCase):
    def test_original_is_rejected_before_rendering_regardless_of_part_description(self):
        old = fixture.original()
        replacement = fixture.candidate(old)
        for placement in replacement.placements:
            if placement.part == lt.COIL:
                placement.part = "C780213"
        with self.assertRaisesRegex(DesignError, "SRN6045-220M.*余量不足"):
            lt.preflight(replacement)
        with self.assertRaisesRegex(DesignError, "SRN6045-220M.*余量不足"):
            lt.compare(old, replacement, "U3")
        witness = lt.preflight(fixture.candidate(old))
        self.assertEqual(sorted(witness), ["L1", "L2"])
        self.assertEqual(witness["L1"]["rating"]["isat_a"], 3.3)

    def test_other_profile_can_use_the_same_screen_without_an_exact_catalogue_code(self):
        sample = InductorRating("fixture-SM47", "https://example.test/p1", 4.3, 15, 1.5, 40, "guaranteed_min")
        operating = dict(peak_a=3.0, rms_a=1.0, max_drop_pct=20, margin_fraction=.2, require_guaranteed=True)
        data = screen_inductor(sample, **operating)
        self.assertAlmostEqual(data["minimum_isat_a"], 3.6)
        self.assertAlmostEqual(data["minimum_irms_a"], 1.2)
        for change, finding in [({"irms_a": 1.0}, "余量不足"), ({"isat_a": 3.4}, "余量不足"),
                                ({"drop_pct": 30}, "不能证明"), ({"basis": "typical"}, "保证下限"),
                                ({"source": ""}, "不完整"), ({"isat_a": float("nan")}, "不完整")]:
            with self.subTest(change=change), self.assertRaisesRegex(DesignError, finding):
                screen_inductor(replace(sample, **change), **operating)
