import unittest
from xml.etree import ElementTree as ET

from eda_agent.decoupling import CERAMIC_100NF, PROFILES, SupplyProfile, inventory


def fixture(device, profile, *, capacitors=(), battery=False, split_vdd=False, two_mcus=False):
    root = ET.Element("export")
    parts, nets = ET.SubElement(root, "components"), ET.SubElement(root, "nets")
    rail = ET.SubElement(nets, "net", name="+3V3")
    gnd = ET.SubElement(nets, "net", name="GND")
    other = ET.SubElement(nets, "net", name="VBAT_RAW")
    owners = {}

    def part(ref, identity, page, dnp=False):
        comp = ET.SubElement(parts, "comp", ref=ref)
        fields = ET.SubElement(comp, "fields")
        for name, value in zip(("LCSC Part", "MPN"), identity, strict=True):
            ET.SubElement(fields, "field", name=name).text = value
        if dnp:
            ET.SubElement(comp, "property", name="dnp")
        owners[ref] = page

    for mcu in (("U8", "U18") if two_mcus else ("U8",)):
        part(mcu, device, "controller.kicad_sch")
        for i, pin in enumerate(profile.vdd):
            ET.SubElement(other if i == 0 and split_vdd else rail, "node", ref=mcu, pin=pin)
        ET.SubElement(gnd, "node", ref=mcu, pin=profile.vss)
        ET.SubElement(other if battery else rail, "node", ref=mcu, pin=profile.backup)
    for i, (identity, local, dnp, correct_endpoints) in enumerate(capacitors, 1):
        ref = f"C{i}"
        part(ref, identity, "controller.kicad_sch" if local else "supply.kicad_sch", dnp=dnp)
        ET.SubElement(rail, "node", ref=ref, pin="1")
        ET.SubElement(gnd if correct_endpoints else other, "node", ref=ref, pin="2")
    return root, owners


class DecouplingTests(unittest.TestCase):
    def test_real_profile_needs_one_more_cap_when_vbat_is_tied(self):
        device, profile = next(iter(PROFILES.items()))
        cap, = CERAMIC_100NF
        good = (cap, True, False, True)
        bad = [(cap, False, False, True), (cap, True, True, True),
               (cap, True, False, False), ((cap[0], "not-the-verified-part"), True, False, True)]
        xml, owners = fixture(device, profile, capacitors=[good] * 6 + bad)
        report = inventory(xml, owners)
        self.assertEqual(report["groups"][0]["required"], 7)
        self.assertEqual(len(report["groups"][0]["verified_capacitors"]), 6)
        self.assertEqual(report["errors"][0]["file"], "controller.kicad_sch")
        self.assertIn("U8.6 VBAT", report["errors"][0]["reason"])
        self.assertFalse(inventory(*fixture(device, profile, capacitors=[good] * 7))["errors"])
        battery = inventory(*fixture(device, profile, capacitors=[good] * 6, battery=True))
        self.assertFalse(battery["errors"])
        self.assertFalse(battery["groups"][0]["devices"][0]["backup_tied_to_vdd"])

    def test_other_package_profile_shares_no_implicit_bypass_credit(self):
        device = ("C987", "VALIDATED-FIXTURE")
        profile = SupplyProfile(("2", "3"), "4", "5", "Synthetic datasheet")
        cap = ("C222", "FIXTURE-100NF")
        good = (cap, True, False, True)
        for count in (3, 6):
            xml, owners = fixture(device, profile, capacitors=[good] * count, two_mcus=True)
            report = inventory(xml, owners, {device: profile}, {cap})
            self.assertEqual(report["groups"][0]["required"], 6)
            self.assertEqual(bool(report["errors"]), count < 6)
        xml, owners = fixture(device, profile, capacitors=[good] * 12, split_vdd=True)
        self.assertEqual(inventory(xml, owners, {device: profile}, {cap})["errors"][0]["file"], "")
