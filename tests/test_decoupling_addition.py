import unittest
from xml.etree import ElementTree

from eda_agent.decoupling_addition import verify_delta
from eda_agent.spec import DesignError


def network(*, include=False, old_net="VDD", value="1k", wrong=False, dnp=False):
    added = ('<comp ref="C2"><value>100nF</value><fields><field name="LCSC Part">C14663</field>'
             '<field name="MPN">CC0603KRX7R9BB104</field></fields>'
             + ('<property name="dnp"/>' if dnp else '') + '</comp>') if include else ''
    cap_vdd = '<node ref="C2" pin="1" pintype="passive"/>' if include else ''
    cap_gnd = '<node ref="C2" pin="2" pintype="passive"/>' if include and not wrong else ''
    xml = f"""<export><components><comp ref="R1"><value>{value}</value></comp>{added}</components>
        <nets><net name="{old_net}"><node ref="R1" pin="1" pintype="passive"/>{cap_vdd}</net>
        <net name="GND"><node ref="R1" pin="2" pintype="passive"/>{cap_gnd}</net></nets></export>"""
    return ElementTree.fromstring(xml)


class DecouplingAdditionProof(unittest.TestCase):
    def verify(self, **changed):
        return verify_delta(network(), network(include=True, **changed), "C2", "VDD", "GND",
                            "C14663", "CC0603KRX7R9BB104")

    def test_exact_two_new_endpoints(self):
        self.assertEqual(self.verify(), 2)

    def test_does_not_accept_rewires_bom_changes_or_unfitted_capacitor(self):
        for change in ({"old_net": "VBAT"}, {"value": "10k"}, {"wrong": True}, {"dnp": True}):
            with self.subTest(change=change), self.assertRaises(DesignError):
                self.verify(**change)
